import { killSwitch } from "./sites";
// SPDX-License-Identifier: Apache-2.0
//
// The write-only page-view route: POST /e/v/:pageId (Plan 4 Task A4).
//
// Every outcome is the same empty 204. Nothing is ever returned.
//
// PRIVACY CONTRACT
//   - The connection address, the raw User-Agent and Accept-Language are read
//     transiently in memory and reduced to closed categories before the first
//     database call. They are never stored, logged, thrown or echoed.
//   - The only things taken from the request: referrer host, utm label and a
//     window-size letter from a tiny form body; Cloudflare's country, region
//     and, at GEO_LEVEL city only, city (the city goes to a daily counter, never
//     to a raw row; never coordinates, postal code, organization or ASN); derived
//     UA classes; a bot class; and a daily keyed hash of the address.
//   - The hash is HMAC-SHA-256 under a key derived from a secret and the UTC
//     date, cut to UV_BITS bits (default 32). It lives only in visitor_seen,
//     which has no column in common with view_events, and the daily job
//     deletes it. The same address hashes differently every day.
//   - Nothing here logs. There is no console call in this file.
//
// BEACON CONTRACT (as Plan 4 defines it, not invented here)
//   The click route never reads a body; this route must, because the plan
//   sends `r`, `u` and `w` in a tiny form-encoded body from
//   navigator.sendBeacon. The read is strictly bounded: Content-Length must be
//   present, plain digits, at most MAX_BODY (256) and no Transfer-Encoding;
//   the bytes are counted while reading and the read aborts past the cap. A
//   request refused before the body step has its stream cancelled unread.
//
// DEFAULTS RELIED ON (open decisions in the plan, none decided by anyone)
//   P-3 raw retention 7 days (applies to the rollup job, not this file)
//   P-5 hash width 64 bits (UV_BITS may raise it to at most 128, anything
//       lower falls back to 64), day boundary UTC
//   P-6 write budget 120 human views per hour and 30 bot views per hour,
//       counted in view_meta because Plan 3's reserveRoute is not on main yet.
//       VIEWS_PER_HOUR / BOT_VIEWS_PER_HOUR override. One client may use at
//       most half the human budget or a quarter of the bot budget (and at most
//       CLIENT_VIEWS_PER_HOUR, default 60), through ONE shared per-address
//       counter, so bot and human traffic from one address share the cap.
//
// ACCEPTING A VIEW IS ONE ATOMIC D1 BATCH
//   The client counter, the global counter, the event row and the
//   visitor_seen row are written by one batch whose statements each depend on
//   `changes()` of the one before, and the first depends on BOTH counters being
//   under their limits. When either is spent nothing is written at all (the
//   statements run and change zero rows); if any statement fails the whole
//   batch rolls back, so no counter is consumed without an event and no
//   visitor_seen row exists without one.
//
// FAIL CLOSED
//   Without a usable VIEW_HASH_SECRET or a parsable client address there is
//   no keyed client identity, so nothing is recorded (same 204, no limiter
//   call, no database call). The rate-limiter bindings are keyed by purpose-
//   separated HMACs of the address, never by the raw address. Those limiter
//   keys come from a stable key with no day component (see ratekey.ts), so a
//   client does not get a fresh allowance at midnight UTC.
//
// TIMING
//   Every response is byte-identical, but latency depends on how far a
//   request got (an early refusal is faster than an accepted view). That is
//   accepted and documented; the body read has a short fixed deadline.
//   GEO_LEVEL region, BOTS_MODE count, network class "unknown" for now.

import { beaconClaimsForRequest, beaconLane, beaconSetup, type BeaconEnv } from "./beacon";
import { CLAIM_INSERT, claimRow, claimSeen } from "./kit/limits";
import { BOT_REASONS, classifyBot, uaSignals, type BotClass } from "./botclass";
import { markClickSetupInvalid, type ClickLane } from "./clickceiling";
import { MAX_PATH_LENGTH, MAX_URL_LENGTH } from "./click";
import type { RateLimiter } from "./click";
import { anonymousLane, hasAnonymousMarker } from "./anonymous";
import { optedOut } from "./optout";
import { classifyUserAgent, primaryLanguage } from "./ua";
import { normalizeAddress } from "./address";
import { limiterKey, secretBytes } from "./ratekey";
import {
  DEFAULT_ACCOUNT_BOT_PER_HOUR,
  DEFAULT_ACCOUNT_HUMAN_PER_HOUR,
  DEFAULT_BOT_PER_HOUR,
  DEFAULT_HUMAN_PER_HOUR,
  positiveInt,
  unverifiedViewBudget,
} from "./pvlimits";
import { isSiteKilled, loadSites, siteForRequest } from "./sites";

export { normalizeAddress } from "./address";

export interface ViewEnv extends BeaconEnv {
  DB: D1Database;
  /**
   * The sites this collector serves (docs/analytics-design.md section 4): a
   * JSON object of site id to its settings. When unset, the one-site shorthand
   * below describes the site `links`.
   */
  SITES?: string;
  /** Shorthand for one site `links`: its host. */
  SITE_HOST?: string;
  /** Shorthand for one site `links`: JSON array of page (tab) ids from the build manifest. */
  PAGE_IDS?: string;
  /** Shorthand for one site `links`: JSON array of link ids (read by the click route). */
  LINK_IDS?: string;
  /** "1" or "true" (any case) turns the route off, read per request. */
  VIEWS_KILL?: string;
  /** Comma list of site ids whose page-view route is off, read per request. */
  VIEWS_KILL_SITES?: string;
  /** Account-wide hourly ceilings above the per-site budgets (defaults 480 human, 120 bot). */
  ACCOUNT_VIEWS_PER_HOUR?: string;
  ACCOUNT_BOT_VIEWS_PER_HOUR?: string;
  VIEW_LIMITER?: RateLimiter;
  /** Optional second limiter that only feeds the `rate` bot signal. */
  VIEW_SUSPECT_LIMITER?: RateLimiter;
  /** Secret, never in a committed file. Base64, at least 32 bytes decoded. */
  VIEW_HASH_SECRET?: string;
  /** "0" or "false" turns unique-visitor hashing off even with a secret. */
  UV_ENABLED?: string;
  UV_BITS?: string;
  GEO_LEVEL?: string;
  BOTS_MODE?: string;
  VIEWS_PER_HOUR?: string;
  BOT_VIEWS_PER_HOUR?: string;
  /** Per-client hourly cap (default 60, ceiling 1000), clamped below the class budget. */
  CLIENT_VIEWS_PER_HOUR?: string;
}

export const MAX_BODY = 256;
const MAX_ID_LENGTH = 40;
/** Width of the per-client cap hash. 64 bits keeps collisions between clients negligible. */
const CAP_HASH_BITS = 64;
const MAX_HOST_LENGTH = 80;
const MAX_CITY_LENGTH = 60;
const MAX_CITY_INPUT = 200;
/** The shared ceiling above the per-site budgets: the account's request quota is one resource (T-07). */
/**
 * One client may spend at most this many accepted views an hour, so a single
 * address cannot drain the global budget. The client is identified only by a
 * keyed hash (see capKey), never the address. CLIENT_VIEWS_PER_HOUR overrides
 * it up to the ceiling; a larger or malformed value falls back to the default.
 */
export const DEFAULT_CLIENT_VIEWS_PER_HOUR = 60;
export const MAX_CLIENT_VIEWS_PER_HOUR = 1000;
/** Visitor hash width in bits: default and minimum 64, at most 128. */
const DEFAULT_HASH_BITS = 64;
const MAX_HASH_BITS = 128;
/** The body must arrive within this long or the request is dropped (same 204). */
export const BODY_DEADLINE_MS = 2000;
const HOUR_MS = 3_600_000;

/** The page-view route prefix; the route pattern below is its one-segment form. */
export const VIEW_PREFIX = "/e/v/";
export const ROUTE = /^\/e\/v\/([a-z0-9][a-z0-9-]{0,39})$/;
const UTM = /^[a-z0-9-]{1,30}$/;
/** The same rule applied to the raw text, before lower-casing, so characters that only become ASCII when lowered (Kelvin sign, dotless i, long s) are refused. */
const UTM_RAW = /^[A-Za-z0-9-]{1,30}$/;
const LABEL = /^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$/;
const REGION = /^[A-Z0-9]{1,3}$/;
const COUNTRY = /^[A-Z]{2}$/;
const CITY = /^[\p{L}\p{M} .'-]+$/u;

export type SrcKind = "d" | "i" | "r" | "u";
export type Viewport = "s" | "m" | "l" | "x" | "";
export type GeoLevel = "country" | "region" | "city";

export interface Beacon {
  kind: SrcKind;
  src: string;
  vp: Viewport;
}

/** Closed value sets for the enumerated columns. */
export const BROWSERS = ["chrome", "edge", "firefox", "safari", "opera", "samsung", "brave", "other"];
export const OSES = ["windows", "macos", "linux", "android", "ios", "chromeos", "other"];
export const DEVICES = ["mobile", "tablet", "desktop", "other"];
export const NETS = ["residential", "mobile", "vpn-proxy", "hosting-datacenter", "tor", "unknown"];
const CLASS_LETTER: Record<BotClass, "h" | "v" | "a" | "s"> = {
  "human-likely": "h",
  "verified-crawler": "v",
  automated: "a",
  suspicious: "s",
};

// ---------------------------------------------------------------- helpers

/** The one response. Same status, same headers, no body, whatever happened. */
function noContent(): Response {
  return new Response(null, { status: 204 });
}

export function flagOn(v: string | undefined): boolean {
  return typeof v === "string" && (v.toLowerCase() === "1" || v.toLowerCase() === "true");
}

function oneOf(v: string, allowed: readonly string[], fallback: string): string {
  return allowed.includes(v) ? v : fallback;
}

async function discard(body: ReadableStream<Uint8Array> | null): Promise<void> {
  try {
    await body?.cancel();
  } catch {
    // The request is being ignored anyway.
  }
}

// ----------------------------------------------------------------- fields

/**
 * A referrer host the beacon may carry: lowercase, at most 80 characters,
 * dot-separated labels of [a-z0-9-] that neither start nor end with "-", at
 * least two labels, a final label with a letter (so IP literals, "localhost",
 * ports, userinfo, paths, queries and fragments all fail). A leading "www."
 * is removed. Returns null when it does not pass.
 */
export function parseHost(raw: string): string | null {
  if (raw.length === 0 || raw.length > MAX_HOST_LENGTH) return null; // CONTROL:pv-parse-host
  let host = raw.toLowerCase();
  if (host.startsWith("www.")) host = host.slice(4);
  const labels = host.split(".");
  if (labels.length < 2) return null;
  for (const label of labels) if (!LABEL.test(label)) return null;
  if (!/[a-z]/.test(labels[labels.length - 1] as string)) return null;
  return host;
}

/** A utm label: [a-z0-9-]{1,30} after lowercasing. */
export function parseUtm(raw: string): string | null {
  if (!UTM_RAW.test(raw)) return null;
  const v = raw.toLowerCase();
  return UTM.test(v) ? v : null;
}

/**
 * The form body: only keys r, u, w (and s, for a site that lists sources) are
 * read, the first value of each wins, unknown keys are ignored. A key that is
 * present but invalid drops the whole beacon (null). Precedence: `s`, then `u`,
 * then `r`, then direct. `s` is read only when the site has a `sources` list
 * (an empty list is still a closed list: every valid `s` is "other"); a label not on the list is kept as "other" and the text is
 * never stored. A host equal to the site's own is kind "i".
 */
export function parseBeacon(text: string, siteHosts: string | readonly string[], sources?: readonly string[]): Beacon | null {
  const own = (typeof siteHosts === "string" ? [siteHosts] : siteHosts).map((h) => h.toLowerCase());
  if (text.length > MAX_BODY) return null;
  let params: URLSearchParams;
  try {
    params = new URLSearchParams(text);
  } catch {
    return null;
  }
  const r = params.get("r");
  const u = params.get("u");
  const w = params.get("w");
  const s = sources !== undefined ? params.get("s") : null;

  let vp: Viewport = "";
  if (w !== null) {
    if (w !== "s" && w !== "m" && w !== "l" && w !== "x") return null;
    vp = w;
  }

  let host: string | null = null;
  if (r !== null) {
    host = parseHost(r);
    if (host === null) return null;
  }
  let utm: string | null = null;
  if (u !== null) {
    utm = parseUtm(u);
    if (utm === null) return null;
  }

  if (s !== null) {
    const label = parseUtm(s);
    if (label === null) return null;
    return { kind: "u", src: sources?.includes(label) ? label : "other", vp };
  }
  if (utm !== null) return { kind: "u", src: utm, vp };
  if (host !== null) {
    if (own.includes(host)) return { kind: "i", src: "", vp };
    return { kind: "r", src: host, vp };
  }
  return { kind: "d", src: "", vp };
}

// -------------------------------------------------------------------- geo

export interface Geo {
  country: string;
  region: string;
  city: string;
}

function readCountry(v: unknown): string {
  return typeof v === "string" && COUNTRY.test(v) && v !== "XX" && v !== "T1" ? v : "";
}

/**
 * Country always; region only at level region or city; city only at level
 * city. Reads only `CF-IPCountry`, `cf.country`, `cf.regionCode` and
 * `cf.city`. Nothing finer exists in this function.
 */
export function geoOf(request: Request, level: GeoLevel): Geo {
  const cf = (request as { cf?: Record<string, unknown> }).cf;
  let country = readCountry(request.headers.get("CF-IPCountry"));
  if (country === "" && cf) country = readCountry(cf.country);
  let region = "";
  let city = "";
  if (cf && (level === "region" || level === "city")) {
    const rc = cf.regionCode;
    if (typeof rc === "string" && REGION.test(rc)) region = rc;
  }
  if (cf && level === "city") {
    const c = cf.city;
    if (typeof c === "string" && c.length > 0 && c.length <= MAX_CITY_INPUT) {
      const n = c.normalize("NFC");
      if (n.length <= MAX_CITY_LENGTH && CITY.test(n)) city = n;
    }
  }
  return { country, region, city };
}

// ---------------------------------------------------------------- visitor

function utcDate(ms: number): string {
  return new Date(ms).toISOString().slice(0, 10);
}

let keyCache: { secret: string; keys: Map<string, CryptoKey> } | null = null;

/**
 * HMAC key for one UTC day AND one site: HMAC(secret, "RA-UV2|" + date + "|" +
 * site). The site is inside the derivation, so the same visitor has unrelated
 * codes on two sites and there is no cross-site unique count (decision D-A4,
 * threat A7). Cached per (date, site) for the current secret.
 */
export async function dayKey(secret: Uint8Array, secretText: string, date: string, site: string): Promise<CryptoKey> {
  if (!keyCache || keyCache.secret !== secretText || keyCache.keys.size >= 32) keyCache = { secret: secretText, keys: new Map() };
  const id = `${date}|${site}`;
  const hit = keyCache.keys.get(id);
  if (hit) return hit;
  const enc = new TextEncoder();
  const root = await crypto.subtle.importKey(
    "raw",
    secret,
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["sign"],
  );
  const derived = await crypto.subtle.sign("HMAC", root, enc.encode(`RA-UV2|${id}`));
  const key = await crypto.subtle.importKey(
    "raw",
    derived,
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["sign"],
  );
  keyCache.keys.set(id, key);
  return key;
}

/** The first `bits` bits of HMAC(dayKey, normalized address), as lowercase hex. */
export async function visitorHash(key: CryptoKey, normalized: string, bits: number): Promise<string> {
  const sig = new Uint8Array(
    await crypto.subtle.sign("HMAC", key, new TextEncoder().encode(normalized)),
  );
  const nbytes = Math.ceil(bits / 8);
  const out = sig.slice(0, nbytes);
  const extra = nbytes * 8 - bits;
  if (extra > 0) out[nbytes - 1] = (out[nbytes - 1] as number) & (0xff << extra) & 0xff;
  let hex = "";
  for (const b of out) hex += b.toString(16).padStart(2, "0");
  return hex.slice(0, Math.ceil(bits / 4));
}

export interface Identity {
  /** Key for VIEW_LIMITER (128-bit hex, purpose "lim"; stable, does not rotate daily). */
  lim: string;
  /** Key for VIEW_SUSPECT_LIMITER (purpose "sus"). */
  sus: string;
  /** Per-address cap key (purpose "cap", 64-bit hex), shared by bots and humans; scoped to the site. */
  cap: string;
  /**
   * The same cap key across ALL sites (hourly counter only, expires within two
   * hours, never stored beside an event), so a client cannot get a fresh cap on
   * each site. Derived under a key no site id can equal.
   */
  capAll: string;
  /** Daily unique-visitor hash, or null when uniques are off. */
  uv: string | null;
}

function uvBits(raw: string | undefined): number {
  const n = positiveInt(raw, DEFAULT_HASH_BITS, MAX_HASH_BITS);
  return n >= DEFAULT_HASH_BITS ? n : DEFAULT_HASH_BITS;
}

/**
 * The keyed identities of this request's address, or null when there is no
 * usable secret or the address does not parse (the caller then fails closed).
 * Each purpose has its own label so the values cannot be matched to one
 * another or to a stored visitor hash without the secret. The visitor hash
 * and the cap hash rotate with the UTC day; the limiter keys do not. The raw address is a local here and in normalizeAddress;
 * it is the only place the header is read.
 */
export async function identityFor(
  request: Request,
  env: ViewEnv,
  now: number,
  site: string,
): Promise<Identity | null> {
  const secret = secretBytes(env.VIEW_HASH_SECRET);
  if (secret === null || typeof env.VIEW_HASH_SECRET !== "string") return null;
  const addr = normalizeAddress(request.headers.get("CF-Connecting-IP")); // CONTROL:pv-no-raw
  if (addr === null) return null;
  const key = await dayKey(secret, env.VIEW_HASH_SECRET, utcDate(now), site); // CONTROL:pv-uv-key
  const flag = env.UV_ENABLED;
  const uvOn = !(typeof flag === "string" && !flagOn(flag));
  const allKey = await dayKey(secret, env.VIEW_HASH_SECRET, utcDate(now), "*"); // "*" is not a valid site id
  const [lim, sus, cap, capAll, uv] = await Promise.all([
    limiterKey(secret, env.VIEW_HASH_SECRET, "lim", addr), // CONTROL:pv-limiter-key
    limiterKey(secret, env.VIEW_HASH_SECRET, "sus", addr),
    visitorHash(key, `cap|${addr}`, CAP_HASH_BITS),
    visitorHash(allKey, `cap|${addr}`, CAP_HASH_BITS),
    uvOn ? visitorHash(key, addr, uvBits(env.UV_BITS)) : Promise.resolve(null),
  ]);
  return { lim, sus, cap, capAll, uv };
}

// ----------------------------------------------------------------- derive

interface Derived {
  cls: "h" | "v" | "a" | "s";
  reason: string;
  browser: string;
  bmajor: number;
  os: string;
  device: string;
  lang: string;
}

/** Reduce the user agent and language header to enums. Raw text stays local. */
async function derive(request: Request, env: ViewEnv, suspectKey: string): Promise<Derived> {
  const ua = request.headers.get("User-Agent"); // CONTROL:pv-no-raw
  const acceptLanguage = request.headers.get("Accept-Language");
  const uaClass = classifyUserAgent(ua);
  let rate = false;
  if (env.VIEW_SUSPECT_LIMITER) {
    try {
      rate = !(await env.VIEW_SUSPECT_LIMITER.limit({ key: suspectKey })).success;
    } catch {
      rate = false;
    }
  }
  const result = classifyBot({
    ...uaSignals(ua),
    acceptLanguagePresent: typeof acceptLanguage === "string" && acceptLanguage.length > 0,
    secFetchPresent: request.headers.has("Sec-Fetch-Site"),
    networkClass: "unknown",
    jsExecuted: true,
    clickWithoutView: false,
    rateFlag: rate,
  });
  const lang = primaryLanguage(acceptLanguage);
  return {
    cls: CLASS_LETTER[result.class],
    reason: oneOf(result.reason, BOT_REASONS, "none"),
    browser: oneOf(uaClass.browser, BROWSERS, "other"),
    bmajor: Math.min(Math.max(Math.trunc(uaClass.browserMajor ?? 0), 0), 999),
    os: oneOf(uaClass.os, OSES, "other"),
    device: oneOf(uaClass.device, DEVICES, "other"),
    lang: lang === "und" || !/^[a-z]{2,3}$/.test(lang) ? "" : lang,
  };
}

// ------------------------------------------------------------------- body

/**
 * Read at most `max` bytes, counting as we go, and give up after
 * `deadlineMs`. Null when the cap is passed or the deadline expires.
 */
async function readBounded(
  body: ReadableStream<Uint8Array> | null,
  max: number,
  deadlineMs: number,
): Promise<string | null> {
  if (body === null) return "";
  const reader = body.getReader();
  const chunks: Uint8Array[] = [];
  let total = 0;
  let timer: ReturnType<typeof setTimeout> | undefined;
  const expired = new Promise<"expired">((resolve) => {
    timer = setTimeout(() => resolve("expired"), deadlineMs); // CONTROL:pv-deadline
  });
  try {
    for (;;) {
      const r = await Promise.race([reader.read(), expired]);
      if (r === "expired") {
        void reader.cancel().catch(() => undefined);
        return null;
      }
      if (r.done) break;
      total += r.value.byteLength;
      if (total > max) {
        await reader.cancel().catch(() => undefined);
        return null;
      }
      chunks.push(r.value);
    }
  } finally {
    clearTimeout(timer);
  }
  const all = new Uint8Array(total);
  let at = 0;
  for (const c of chunks) {
    all.set(c, at);
    at += c.byteLength;
  }
  return new TextDecoder("utf-8", { fatal: false, ignoreBOM: false }).decode(all);
}

// ----------------------------------------------------------------- budget

/**
 * Effective per-client hourly cap for this class: the configured value
 * (default 60, ceiling 1000) clamped to half the human budget or a quarter of
 * the bot budget, never below 1 unless the budget or the setting is 0.
 */
export function clientLimit(env: ViewEnv, bot: boolean): number {
  const configured = positiveInt(env.CLIENT_VIEWS_PER_HOUR, DEFAULT_CLIENT_VIEWS_PER_HOUR, MAX_CLIENT_VIEWS_PER_HOUR);
  const global = bot
    ? positiveInt(env.BOT_VIEWS_PER_HOUR, DEFAULT_BOT_PER_HOUR, 100000)
    : positiveInt(env.VIEWS_PER_HOUR, DEFAULT_HUMAN_PER_HOUR, 100000);
  if (configured <= 0 || global <= 0) return 0;
  const share = bot ? Math.floor(global / 4) : Math.floor(global / 2);
  return Math.max(1, Math.min(configured, share)); // CONTROL:pv-client-clamp
}

/**
 * The admission test of the first statement of an accepted view, over the hourly counters (each its own
 * table: view_budget and view_budget_all per class, view_cap_all per client across every site).
 * ?1 site, ?2 UTC day, ?3 UTC hour (0 to 23), ?4 the client's cap key, ?5 its cap, ?6 the site limit,
 * ?7 the class (pv, pvbot, pvv, pvvbot), ?8 the account limit, ?9 the client's cap key across every site,
 * ?10 its cap there, and, for a verified view, ?11 the claim's kind, ?12 its day and ?13 its id.
 */
const BOTH =
  "COALESCE((SELECT n FROM view_budget WHERE site = ?1 AND day = ?2 AND hour = ?3 AND cls = ?7), 0) < ?6 AND " +
  "COALESCE((SELECT n FROM view_budget_all WHERE day = ?2 AND hour = ?3 AND cls = ?7), 0) < ?8 AND " +
  "COALESCE((SELECT n FROM view_cap_all WHERE day = ?2 AND hour = ?3 AND cap = ?9), 0) < ?10";
const CLAIM_FREE = " AND NOT EXISTS (SELECT 1 FROM token_claim WHERE day = ?12 AND kind = ?11 AND id = ?13)";

interface AcceptRow {
  ts: number;
  site: string;
  page: string;
  kind: SrcKind;
  src: string;
  geo: Geo;
  /** The city, only at level city: counted in view_city_daily, never written to the raw row. */
  city: string;
  d: Derived;
  vp: Viewport;
}

/**
 * Accept a view in ONE atomic batch. Statement 1 raises the client counter
 * (per site) only if the client is under its cap AND the site budget AND the
 * account-wide ceiling have room; statement 2 raises the site counter and
 * statement 3 the account counter, each only if the one before changed a row;
 * statement 4 the account-wide per-client counter, statement 5 inserts the event only if statement 4 did (`first` is computed
 * inside it, before the visitor row exists); statement 6 inserts the visitor
 * row only if statement 5 did. When anything is spent every statement changes
 * zero rows and nothing is written; if a statement throws, the batch rolls
 * back. Budgets are keyed by site, so one site's flood cannot spend another
 * site's allowance (threat A4); the account ceiling stays above them.
 */
export interface Admit {
  cls: "pv" | "pvbot" | "pvv" | "pvvbot";
  capTag: "" | "v";
  siteLimit: number;
  accountLimit: number;
  clientCap: number;
  lane: ClickLane | null;
  claim: { key: string; day: string } | null;
}

export function buildAcceptStatements(env: ViewEnv, id: Identity, row: AcceptRow, bot: boolean, a: Admit, now: number): { stmts: D1PreparedStatement[]; eventIdx: number } {
  const { cls, capTag, siteLimit, accountLimit, clientCap, lane, claim } = a;
  // The hourly counters are keyed by the UTC day and the hour of the day (0 to 23).
  const day = utcDate(now);
  const hour = new Date(now).getUTCHours();
  const capKey = `${id.cap}${capTag}`;
  const allCapKey = `${id.capAll}${capTag}`;
  // One client across every site gets at most this many views, a share of the account ceiling.
  const allClientCap = Math.max(1, Math.min(clientCap, Math.floor(accountLimit / 2)));
  const uvh = bot ? null : id.uv;
  const both = BOTH + (claim === null ? "" : CLAIM_FREE);
  const stmts = [
    env.DB.prepare(
      `INSERT INTO view_cap (site, day, hour, cap, n) SELECT ?1, ?2, ?3, ?4, 1 WHERE ${both} ` +
        `ON CONFLICT (site, day, hour, cap) DO UPDATE SET n = n + 1 WHERE n < ?5 AND ${both}`,
    ).bind(row.site, day, hour, capKey, clientCap, siteLimit, cls, accountLimit, allCapKey, allClientCap, ...(claim === null ? [] : [claim.key.slice(0, 2), claim.day, claim.key.slice(3)])), // CONTROL:pv-client-cap
    env.DB.prepare(
      "INSERT INTO view_budget (site, day, hour, cls, n) SELECT ?1, ?2, ?3, ?4, 1 WHERE changes() = 1 " +
        "ON CONFLICT (site, day, hour, cls) DO UPDATE SET n = n + 1 WHERE changes() = 1",
    ).bind(row.site, day, hour, cls), // CONTROL:pv-budget
    env.DB.prepare(
      "INSERT INTO view_budget_all (day, hour, cls, n) SELECT ?1, ?2, ?3, 1 WHERE changes() = 1 " +
        "ON CONFLICT (day, hour, cls) DO UPDATE SET n = n + 1 WHERE changes() = 1",
    ).bind(day, hour, cls), // CONTROL:pv-account-budget
    env.DB.prepare(
      "INSERT INTO view_cap_all (day, hour, cap, n) SELECT ?1, ?2, ?3, 1 WHERE changes() = 1 " +
        "ON CONFLICT (day, hour, cap) DO UPDATE SET n = n + 1 WHERE changes() = 1",
    ).bind(day, hour, allCapKey), // CONTROL:pv-account-client-cap
    env.DB.prepare(
      "INSERT INTO view_events (ts, page, src_kind, src, country, region, city, browser, bmajor, " +
        "os, device, lang, vp, net, bot_class, reason, first, site) " +
        "SELECT ?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12, ?13, ?14, ?15, ?16, " +
        "CASE WHEN ?18 IS NOT NULL AND NOT EXISTS (SELECT 1 FROM visitor_seen WHERE day = ?17 AND h = ?18) " +
        "THEN 1 ELSE 0 END, ?19 WHERE changes() = 1",
    ).bind(
      row.ts,
      row.page,
      row.kind,
      row.src,
      row.geo.country,
      row.geo.region,
      row.geo.city,
      row.d.browser,
      row.d.bmajor,
      row.d.os,
      row.d.device,
      row.d.lang,
      row.vp,
      "unknown", // network class: never kept in a raw row (D-A7); the dataset task classifies and drops it
      row.d.cls,
      row.d.reason,
      day,
      uvh,
      row.site,
    ),
  ];
  if (row.city !== "") {
    // Level city: one more row, written only when the event row was. It reads `first` back from that row, so the
    // counter holds views and uniques and no other fact about the view. The raw row has no city (#778).
    stmts.splice(
      5,
      0,
      env.DB.prepare(
        "INSERT INTO view_city_daily (site, day, country, region, city, bot_class, views, uniques) " +
          "SELECT ?1, ?2, ?3, ?4, ?5, ?6, 1, e.first FROM view_events e WHERE e.id = last_insert_rowid() AND changes() = 1 " +
          "ON CONFLICT (site, day, country, region, city, bot_class) DO UPDATE SET views = views + 1, " +
          "uniques = uniques + excluded.uniques WHERE changes() = 1",
      ).bind(row.site, day, row.geo.country, row.geo.region, row.city, row.d.cls), // CONTROL:pv-city-counter
    );
  }
  if (lane !== null) {
    // BEACON_MODE observe or enforce: one more row, written only when the event row was (it depends on
    // `changes()` of the insert before it), so the lane count equals the stored views. A label, not a filter.
    stmts.splice(
      row.city !== "" ? 6 : 5,
      0,
      env.DB.prepare(
        "INSERT INTO view_lane (site, day, lane, n) SELECT ?1, ?2, ?3, 1 WHERE changes() = 1 " +
          "ON CONFLICT (site, day, lane) DO UPDATE SET n = n + 1 WHERE changes() = 1",
      ).bind(row.site, day, lane), // CONTROL:pv-lane
    );
  }
  if (claim !== null) {
    stmts.push(env.DB.prepare(CLAIM_INSERT).bind(claim.day, claim.key.slice(0, 2), claim.key.slice(3)));
  }
  if (uvh !== null) {
    stmts.push(
      env.DB.prepare("INSERT OR IGNORE INTO visitor_seen (day, h) SELECT ?1, ?2 WHERE changes() = 1").bind(day, uvh),
    );
  }
  return { stmts, eventIdx: 4 };
}

async function accept(
  env: ViewEnv, id: Identity, row: AcceptRow, bot: boolean, globalLimit: number,
  accountLimit: number, now: number, lane: ClickLane | null,
): Promise<void> {
  const clientCap = clientLimit(env, bot);
  if (globalLimit <= 0 || accountLimit <= 0 || clientCap <= 0) return;
  const { stmts } = buildAcceptStatements(env, id, row, bot, {
    cls: bot ? "pvbot" : "pv", capTag: "", siteLimit: globalLimit, accountLimit, clientCap, lane, claim: null,
  }, now);
  await env.DB.batch(stmts);
}

/**
 * Outcome of the verified single-use batch. Only "invalid-token" (no usable token, so no batch ran) may go on to
 * the unverified lane. A replay, a refused verified budget and a failed verified batch are dropped with no further write.
 */
type VerifiedResult = "accepted" | "replay" | "budget" | "invalid-token" | "dropped";

async function acceptVerified(
  env: ViewEnv, id: Identity, row: AcceptRow, bot: boolean, siteLimit: number,
  accountLimit: number, now: number, claims: { jti: string; iat: number } | null,
): Promise<VerifiedResult> {
  const clientCap = clientLimit(env, bot);
  if (claims === null || siteLimit <= 0 || accountLimit <= 0 || clientCap <= 0) return "invalid-token";
  const claim = await claimRow(env.DB, claims.jti, claims.iat, "jt-");
  const verified = buildAcceptStatements(env, id, row, bot, {
    cls: bot ? "pvvbot" : "pvv", capTag: "v", siteLimit, accountLimit, clientCap,
    lane: "v", claim: { key: claim.claimKey, day: claim.day },
  }, now);
  try {
    const results = await env.DB.batch(verified.stmts);
    if (results[verified.eventIdx]?.meta?.changes === 1) return "accepted";
  } catch {
    // A thrown batch is always dropped. A claim row that exists proves nothing about this request (it may be a
    // replay's), so commit is never inferred from it. If the batch did commit and only the response failed, the
    // count is kept but this one is lost: an undercount, which is the safe direction.
    return "dropped";
  }
  // Nothing was stored. A claim that exists means this token was used; otherwise a verified budget refused it.
  try {
    return (await claimSeen(env.DB, claim.claimKey, claim.day)) ? "replay" : "budget";
  } catch {
    return "dropped";
  }
}

async function acceptEnforced(
  env: ViewEnv, id: Identity, row: AcceptRow, bot: boolean, siteLimit: number,
  accountLimit: number, now: number, claims: { jti: string; iat: number } | null,
): Promise<void> {
  const clientCap = clientLimit(env, bot);
  const outcome = await acceptVerified(env, id, row, bot, siteLimit, accountLimit, now, claims);
  if (outcome !== "invalid-token") return;
  const siteBudget = unverifiedViewBudget(siteLimit);
  const accountBudget = unverifiedViewBudget(accountLimit);
  const cap = unverifiedViewBudget(clientCap);
  if (siteBudget <= 0 || accountBudget <= 0 || cap <= 0) return;
  const unverified = buildAcceptStatements(env, id, row, bot, {
    cls: bot ? "pvbot" : "pv", capTag: "", siteLimit: siteBudget,
    accountLimit: accountBudget, clientCap: cap, lane: "u", claim: null,
  }, now);
  await env.DB.batch(unverified.stmts);
}

// ---------------------------------------------------------------- handler

/**
 * Handle `POST /e/v/:pageId`. Check order, cheapest first, nothing writes
 * before the budget step:
 *   kill switch, method, URL/path/id caps, Sec-GPC / DNT, site from Origin
 *   (or Ping-From, 256 header cap), per-site kill, that site's page allowlist, BEACON_MODE (an unusable
 *   value records nothing and sets the setup flag; a missing key with the mode on only sets the flag),
 *   Content-Length, rate limit, bounded body read and parse, derive, classify, bots mode, the token's
 *   lane (read from the URL, a label only), budget, the lane row, visitor_seen, view_events.
 * Always returns an empty 204.
 */
async function handleViewInternal(
  request: Request,
  env: ViewEnv,
  now: number = Date.now(),
  bodyDeadlineMs: number = BODY_DEADLINE_MS,
  seam?: { enforce?: boolean },
): Promise<Response> {
  let bodyTouched = false;
  try {
    if (killSwitch(env.VIEWS_KILL)) return noContent(); // CONTROL:pv-kill

    if (request.method !== "POST") return noContent();
    if (optedOut(request)) { // CONTROL:pv-gpc
      await anonymousLane(request, env, "view", (path) => ROUTE.exec(path)?.[1] ?? null, now);
      return noContent();
    }
    if (hasAnonymousMarker(request)) return noContent();
    if (request.url.length > MAX_URL_LENGTH) return noContent();
    const pathname = new URL(request.url).pathname;
    if (pathname.length > MAX_PATH_LENGTH) return noContent();
    const m = ROUTE.exec(pathname);
    if (!m) return noContent();
    const page = m[1] as string;
    if (page.length > MAX_ID_LENGTH) return noContent();


    // The site comes from the matched Origin / Ping-From host, never from the
    // body, path or any other claim of the client. Only beacon-mode sites
    // collect here; an unknown host, an edge-mode site or a page that is not on
    // THAT site's list records nothing.
    const site = siteForRequest(loadSites(env).sites, request); // CONTROL:pv-origin
    if (site === null || site.mode !== "beacon") return noContent();
    if (isSiteKilled(env.VIEWS_KILL_SITES, site.id)) return noContent(); // CONTROL:pv-kill-site
    if (site.pages === "html-200" || !site.pages.has(page)) return noContent();
    // BEACON_MODE: an unusable value records nothing (same 204) and sets the health flag; nothing is guessed.
    const tokens = beaconSetup(env, seam);
    if (tokens === null) {
      await markClickSetupInvalid(env.DB, now);
      return noContent();
    }
    if (tokens.mode !== "off" && tokens.keys.length === 0) await markClickSetupInvalid(env.DB, now);

    const declared = request.headers.get("Content-Length");
    if (declared === null || !/^\d{1,10}$/.test(declared) || Number(declared) > MAX_BODY) {
      return noContent(); // CONTROL:pv-cl
    }
    if (request.headers.get("Transfer-Encoding") !== null) return noContent();

    // No keyed identity (no secret, bad secret, unparsable address): fail
    // closed, before the limiter, the body and the database.
    const id = await identityFor(request, env, now, site.id);
    if (id === null) return noContent();

    if (!env.VIEW_LIMITER) return noContent();
    if (!(await env.VIEW_LIMITER.limit({ key: id.lim })).success) return noContent(); // CONTROL:pv-limiter

    bodyTouched = true;
    const text = await readBounded(request.body, MAX_BODY, bodyDeadlineMs);
    if (text === null) return noContent();
    const beacon = parseBeacon(text, site.hosts, site.sources);
    if (beacon === null) return noContent();

    // Default region (#778). A raw row holds at most the region; the city, only at level city, goes to the
    // daily city counter and nowhere else.
    const level = oneOf(site.geo ?? env.GEO_LEVEL ?? "", ["country", "region", "city"], "region") as GeoLevel;
    const full = geoOf(request, level);
    const geo: Geo = { country: full.country, region: full.region, city: "" };
    const city = full.city;
    const d = await derive(request, env, id.sus);

    const bot = d.cls !== "h";
    if (env.BOTS_MODE === "drop" && (d.cls === "a" || d.cls === "s")) return noContent();

    const globalLimit = bot
      ? positiveInt(env.BOT_VIEWS_PER_HOUR, DEFAULT_BOT_PER_HOUR, 100000)
      : positiveInt(env.VIEWS_PER_HOUR, DEFAULT_HUMAN_PER_HOUR, 100000);
    const accountLimit = bot
      ? positiveInt(env.ACCOUNT_BOT_VIEWS_PER_HOUR, DEFAULT_ACCOUNT_BOT_PER_HOUR, 100000)
      : positiveInt(env.ACCOUNT_VIEWS_PER_HOUR, DEFAULT_ACCOUNT_HUMAN_PER_HOUR, 100000);
    const row: AcceptRow = {
        // D-A1: the hour, not the minute. The dashboard needs a day; an hour is
        // enough for time of day and no longer lets a rare city plus a known
        // minute single out one visit.
        ts: Math.floor(now / HOUR_MS) * HOUR_MS,
        site: site.id,
        page,
        kind: beacon.kind,
        src: beacon.src,
        geo,
        city,
        d,
        vp: beacon.vp,
      };
    if (tokens.mode === "enforce") {
      const claims = await beaconClaimsForRequest(request, tokens.keys, site.id, now);
      await acceptEnforced(env, id, row, bot, globalLimit, accountLimit, now, claims);
    } else {
      const lane = tokens.mode === "off" ? null : await beaconLane(request, tokens.keys, site.id, now);
      await accept(env, id, row, bot, globalLimit, accountLimit, now, lane);
    }
  } catch {
    // A failure looks the same as success from the outside. Nothing is logged.
  } finally {
    if (!bodyTouched) await discard(request.body);
  }
  return noContent();
}

export function handleView(
  request: Request, env: ViewEnv, now: number = Date.now(), bodyDeadlineMs: number = BODY_DEADLINE_MS,
): Promise<Response> {
  return handleViewInternal(request, env, now, bodyDeadlineMs, undefined);
}

export function handleViewForTest(
  request: Request, env: ViewEnv, now: number, bodyDeadlineMs: number, seam: { enforce: true },
): Promise<Response> {
  return handleViewInternal(request, env, now, bodyDeadlineMs, seam);
}
