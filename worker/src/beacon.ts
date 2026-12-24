import { killSwitch } from "./sites";
// SPDX-License-Identifier: Apache-2.0
//
// The short-lived signed beacon token (Refs #610). The page asks the Worker for a token once per page
// load; the click and view routes read it and charge the event to the verified lane (a valid token) or the
// unverified lane (anything else). The token is stateless: nothing is stored, no cookie is set, and the
// page keeps it in memory only. Nothing here logs, and no error text carries a key, a token or a claim.
//
// FORMAT  `b1.<payload>.<signature>`, both parts base64url without padding. The signature is HMAC-SHA256
//   over the ASCII text `b1.<payload>` under BEACON_HMAC_KEY, its own secret (never the media-kit key),
//   with its own version label, so a token of one kind cannot be read as the other.
// CLAIMS  sid (the site the request came from), ch (a short keyed hash of the client's coarse network
//   prefix, a /24 for IPv4 and a /48 for IPv6), iat and exp (at most BEACON_TTL_SECONDS apart), jti (16
//   random bytes). `ch` is recomputed on every check and never stored.
// MODES   BEACON_MODE is off (the default: no token is minted or read), observe (tokens are minted and
//   read, the lane is recorded, and nothing is ever refused or counted differently). A third mode, enforce
//   (the unverified lane's cap binds, clickceiling.ts), is selectable (ENFORCE_AVAILABLE is true) but never
//   the default: the owner sets BEACON_MODE=enforce per deployment, with the pow or both bot check.
// A token proves only that the page asked the Worker for one, recently, from the same network and site. The
// site comes from the Origin or Ping-From header, which the caller chooses, so observe records data only.

import { claimable, claimOnce, MINT_CLAIM_PURGE_CAPACITY_PER_DAY, utcHour } from "./kit/limits";
import { mintClaimRowsPerDay, mintClaimsPerHour, mintClaimsPerSiteHour } from "./pvlimits";
import { issueChallenge, POW_TTL_SECONDS, verifyProofClaims } from "./pow";
import { normalizeAddress } from "./address";
import { bodyAcceptable, MAX_URL_LENGTH, type RateLimiter } from "./click";
import { optedOut } from "./optout";
import { parseBeaconMode, type BeaconMode } from "./beaconmode";
import { markClickSetupInvalid, type ClickLane } from "./clickceiling";
import { readBoundedText } from "./kit/body";
import { parseStrictJson, verifyTurnstile } from "./kit/turnstile";
import { fromB64url, keyUsable, toB64url } from "./kit/token";
import { limiterKey, secretBytes } from "./ratekey";
import { isSiteKilled, loadSites, siteForRequest, type SitesEnv } from "./sites";

/** How long a token lives: 15 minutes, whatever a signer put in it. */
export const BEACON_TTL_SECONDS = 900;
/** How far an issued-at may sit in the future before the token is refused. */
export const BEACON_CLOCK_SKEW_SECONDS = 60;
/** The longest token text the verifier will look at. A real token is about 190 characters. */
export const MAX_BEACON_TOKEN_LENGTH = 320;
/** The mint route: exactly this path. */
export const MINT_ROUTE = "/e/t";
export const POW_ROUTE = "/e/p";
/** The query parameter that carries the token on a click ping or a view beacon. */
export const TOKEN_PARAM = "t";

const VERSION = "b1";
const ORIGIN_ROOT_PATH = "/";
const HASH_LEN = 32;
const SID_RE = /^[a-z0-9][a-z0-9-]{0,19}$/;
const CH_RE = /^[0-9a-f]{8}$/;
const JTI_RE = /^[A-Za-z0-9_-]{22}$/;
const CLAIM_KEYS = ["ch", "exp", "iat", "jti", "sid"];
const enc = new TextEncoder();

export interface BeaconEnv {
  /** "off" (default), "observe" or "enforce"; exact words only, read per request. Anything else is unusable. */
  BEACON_MODE?: string;
  /** Optional mint bot check, exact values only. */
  BEACON_BOT_CHECK?: string;
  BEACON_POW_HMAC_KEY?: string;
  /** Dedicated Turnstile secret for beacon minting. */
  TURNSTILE_BEACON_SECRET?: string;
  /** Secret, at least 32 bytes. Signs and checks beacon tokens. Never the media-kit key. */
  BEACON_HMAC_KEY?: string;
  /** Optional: the previous key during a rotation, accepted for checking only. */
  BEACON_HMAC_KEY_PREVIOUS?: string;
  /** Rate limiter for the mint route (per client). Without it the mint issues nothing. */
  MINT_LIMITER?: RateLimiter;
  MINT_CLAIMS_PER_HOUR?: string;
  MINT_CLAIMS_PER_SITE_HOUR?: string;
}

export interface BeaconClaims {
  sid: string;
  ch: string;
  iat: number;
  exp: number;
}

export { ENFORCE_AVAILABLE, parseBeaconMode, type BeaconMode } from "./beaconmode";

/** The mode and the usable keys (current first), or null when the mode is unusable. */
export function beaconSetup(env: BeaconEnv, seam?: { enforce?: boolean }): { mode: BeaconMode; keys: string[] } | null {
  const mode = parseBeaconMode(env.BEACON_MODE, seam?.enforce);
  if (mode === null) return null;
  // Enforce needs the proof of work bot check (pow or both) and its key: without the check a token would be
  // minted with no proof, and without the key no challenge can be issued, every mint is refused and all
  // traffic would fall silently to the unverified lane. Unusable instead, so the callers refuse and set the
  // health flag (click_setup_invalid). Observe is unchanged.
  if (mode === "enforce" && ((env.BEACON_BOT_CHECK !== "pow" && env.BEACON_BOT_CHECK !== "both") || !keyUsable(env.BEACON_POW_HMAC_KEY))) return null;
  return { mode, keys: [env.BEACON_HMAC_KEY, env.BEACON_HMAC_KEY_PREVIOUS].filter(keyUsable) };
}

// ---------------------------------------------------------- client hash

/** A /24 for IPv4 and a /48 for IPv6, from the canonical text normalizeAddress gives; null for anything else. */
export function coarsePrefix(normalized: string | null): string | null {
  if (normalized === null) return null;
  if (normalized.startsWith("v6:")) {
    const hex = normalized.slice(3);
    return /^[0-9a-f]{16}$/.test(hex) ? `v6:${hex.slice(0, 12)}` : null;
  }
  const m = /^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.\d{1,3}$/.exec(normalized);
  return m ? `v4:${m[1]}.${m[2]}.${m[3]}` : null;
}

async function hmac(key: string, usage: "sign" | "verify"): Promise<CryptoKey> {
  return crypto.subtle.importKey("raw", enc.encode(key), { name: "HMAC", hash: "SHA-256" }, false, [usage]);
}

/** The first 32 bits of HMAC(key, "bt1|" + prefix), as 8 hex digits; null when there is no usable prefix. */
export async function clientHashFor(key: string, normalizedAddress: string | null): Promise<string | null> {
  const prefix = coarsePrefix(normalizedAddress);
  if (prefix === null || !keyUsable(key)) return null;
  const mac = new Uint8Array(await crypto.subtle.sign("HMAC", await hmac(key, "sign"), enc.encode(`bt1|${prefix}`)));
  let out = "";
  for (const b of mac.slice(0, 4)) out += b.toString(16).padStart(2, "0");
  return out;
}

// --------------------------------------------------------------- tokens

function isInt(n: unknown): n is number {
  return typeof n === "number" && Number.isSafeInteger(n);
}

function claimsOk(c: { sid?: unknown; ch?: unknown; iat?: unknown; exp?: unknown }): boolean {
  return (
    typeof c.sid === "string" &&
    SID_RE.test(c.sid) &&
    typeof c.ch === "string" &&
    CH_RE.test(c.ch) &&
    isInt(c.iat) &&
    isInt(c.exp) &&
    c.exp > c.iat &&
    c.exp - c.iat <= BEACON_TTL_SECONDS
  );
}

/** Sign claims with `key`. Throws a generic error on a short key or bad claims. */
export async function signBeacon(key: string, claims: BeaconClaims): Promise<string> {
  if (!keyUsable(key)) throw new Error("beacon signing key is missing or too short");
  if (!claimsOk(claims)) throw new Error("beacon claims are invalid");
  const jti = toB64url(crypto.getRandomValues(new Uint8Array(16)));
  const payload = toB64url(
    enc.encode(JSON.stringify({ sid: claims.sid, ch: claims.ch, iat: claims.iat, exp: claims.exp, jti })),
  );
  const body = `${VERSION}.${payload}`;
  const mac = new Uint8Array(await crypto.subtle.sign("HMAC", await hmac(key, "sign"), enc.encode(body)));
  return `${body}.${toB64url(mac)}`;
}

/**
 * Verify a token. `keys` is the current key, or `[current, previous]` during a rotation. Returns the claims
 * and the key that matched (the client hash is recomputed under it), or null for anything that is not a
 * currently valid token. Never throws.
 */
export async function verifyBeacon(
  keys: string | readonly string[],
  token: string,
  nowSec: number,
): Promise<(BeaconClaims & { key: string; jti: string }) | null> {
  try {
    if (typeof token !== "string" || token.length === 0 || token.length > MAX_BEACON_TOKEN_LENGTH) return null;
    if (!isInt(nowSec)) return null;
    const parts = token.split(".");
    if (parts.length !== 3 || parts[0] !== VERSION) return null;
    const [, payloadB64, sigB64] = parts as [string, string, string];
    const sig = fromB64url(sigB64);
    if (sig === null || sig.length !== HASH_LEN) return null;
    const payloadBytes = fromB64url(payloadB64);
    if (payloadBytes === null || payloadBytes.length === 0) return null;

    const list = (typeof keys === "string" ? [keys] : [...keys]).filter(keyUsable);
    if (list.length === 0) return null;
    const body = enc.encode(`${VERSION}.${payloadB64}`);
    // Check every key, so the work does not depend on which one matched.
    let matched: string | null = null;
    for (const k of list) {
      const ok = await crypto.subtle.verify("HMAC", await hmac(k, "verify"), sig, body); // CONTROL:beacon-signature
      if (ok && matched === null) matched = k;
    }
    if (matched === null) return null;

    const parsed: unknown = JSON.parse(new TextDecoder("utf-8", { fatal: true, ignoreBOM: false }).decode(payloadBytes));
    if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) return null;
    const c = parsed as { sid?: unknown; ch?: unknown; iat?: unknown; exp?: unknown; jti?: unknown };
    if (Object.keys(c).sort().join(",") !== CLAIM_KEYS.join(",")) return null;
    if (typeof c.jti !== "string" || !JTI_RE.test(c.jti)) return null;
    if (!claimsOk(c)) return null;
    const out = c as unknown as BeaconClaims;
    if (nowSec >= out.exp) return null; // CONTROL:beacon-expiry
    if (out.iat > nowSec + BEACON_CLOCK_SKEW_SECONDS) return null;
    return { sid: out.sid, ch: out.ch, iat: out.iat, exp: out.exp, key: matched, jti: c.jti };
  } catch {
    return null;
  }
}

// ----------------------------------------------------------------- lane

/** The token text on a request URL: exactly one `t` value, else null (a repeated or missing one earns nothing). */
function tokenOf(request: Request): string | null {
  if (request.url.length > MAX_URL_LENGTH) return null;
  const all = new URL(request.url).searchParams.getAll(TOKEN_PARAM);
  return all.length === 1 && all[0] !== undefined && all[0].length > 0 ? all[0] : null;
}

/**
 * The lane a request earns: verified (v) only for a currently valid token that was signed for THIS site and
 * minted for this client's network prefix; unverified (u) for everything else, always, with no error and no
 * difference in the response. The token is read from the URL only, never a header or a body.
 */
export async function beaconClaimsForRequest(
  request: Request,
  keys: readonly string[],
  siteId: string,
  nowMs: number,
): Promise<{ jti: string; iat: number } | null> {
  try {
    const t = tokenOf(request);
    if (t === null || keys.length === 0) return null;
    const claims = await verifyBeacon(keys, t, Math.floor(nowMs / 1000));
    if (claims === null || claims.sid !== siteId) return null; // CONTROL:beacon-site
    const ch = await clientHashFor(claims.key, normalizeAddress(request.headers.get("CF-Connecting-IP"))); // CONTROL:beacon-client
    return ch !== null && ch === claims.ch ? { jti: claims.jti, iat: claims.iat } : null;
  } catch {
    return null;
  }
}

export async function beaconLane(
  request: Request,
  keys: readonly string[],
  siteId: string,
  nowMs: number,
): Promise<ClickLane> {
  return await beaconClaimsForRequest(request, keys, siteId, nowMs) === null ? "u" : "v";
}

// ----------------------------------------------------------------- mint

export interface MintEnv extends SitesEnv, BeaconEnv {
  ledger?: import("./ledger").Ledger;
  DB: D1Database;
  /** Same secret the click and view routes hash with; the mint limiter key comes from it. */
  VIEW_HASH_SECRET?: string;
  /** The same kill switches the click and view routes read, so a route that is off has no use for a token. */
  CLICKS_KILL?: string;
  CLICKS_KILL_SITES?: string;
  VIEWS_KILL?: string;
  VIEWS_KILL_SITES?: string;
}

function switchOn(v: string | undefined): boolean {
  return killSwitch(v);
}

/** Every refusal is this exact response: an empty 204. */
function noContent(): Response {
  return new Response(null, { status: 204 });
}

/** Validate all supplied host claims and require agreement with the selected site. */
function agreedHost(request: Request, hosts: readonly string[]): string | undefined {
  let hostname: string | undefined;
  for (const name of ["Ping-From", "Origin"]) {
    const value = request.headers.get(name);
    if (value === null) continue;
    try {
      const url = new URL(value);
      const host = url.host.toLowerCase();
      if ((url.protocol !== "http:" && url.protocol !== "https:") || url.username || url.password ||
          (name === "Origin" && (url.pathname !== ORIGIN_ROOT_PATH || url.search || url.hash)) ||
          !host || (hostname !== undefined && hostname !== host)) return undefined;
      hostname = host;
    } catch { return undefined; }
  }
  return hostname !== undefined && hosts.includes(hostname) ? hostname : undefined;
}

export interface MintDeps {
  verifyProof: typeof verifyProofClaims;
  verifyTurnstile: typeof verifyTurnstile;
}

/**
 * Handle `POST /e/t`: mint one token for the site whose host matches Origin or Ping-From, bound to the
 * caller's coarse network prefix. Check order: mode, method, URL, path, opt-out signals, site, kill switches, body, keys,
 * client address, per-client limiter. Success is the only answer with a body (the token and its life in
 * seconds); every other outcome is the empty 204 the other routes give. Proof claims and their budget
 * are stored as counters; no cookie is set.
 */
// deps exists so tests can observe which verification ran; production uses the defaults
export async function handleMint(request: Request, env: MintEnv, nowMs: number = Date.now(), deps: MintDeps = { verifyProof: verifyProofClaims, verifyTurnstile }): Promise<Response> {
  const challenge = new URL(request.url).pathname === POW_ROUTE;
  const refuse = (): Response => challenge ? new Response(null, { status: 204, headers: { "Cache-Control": "no-store" } }) : noContent();
  try {
    if (challenge && env.BEACON_BOT_CHECK !== "pow" && env.BEACON_BOT_CHECK !== "both") return noContent();
    const setup = beaconSetup(env);
    if (setup === null) {
      await markClickSetupInvalid(env.DB, nowMs);
      return refuse();
    }
    if (env.BEACON_BOT_CHECK !== undefined && env.BEACON_BOT_CHECK !== "none" && env.BEACON_BOT_CHECK !== "turnstile" && env.BEACON_BOT_CHECK !== "pow" && env.BEACON_BOT_CHECK !== "both") return refuse();
    if (setup.mode === "off") return refuse();
    if (request.method !== "POST") return refuse();
    if (request.url.length > MAX_URL_LENGTH) return refuse();
    if (new URL(request.url).pathname !== (challenge ? POW_ROUTE : MINT_ROUTE)) return refuse();
    // A visitor who signals Global Privacy Control or Do Not Track is issued nothing.
    // Same rule as the click route (one shared parser): any comma-separated token equal to 1 counts.
    if (optedOut(request)) return refuse();
    const site = siteForRequest(loadSites(env).sites, request);
    if (site === null) return refuse();
    // A token is only useful to a route that is on for this site. The click route counts every listed site
    // (a click-only `edge` site included, so it still gets a token); the view route counts only `beacon`
    // sites. When neither is on, nothing is issued and no limiter allowance is spent.
    const clicksOn = !switchOn(env.CLICKS_KILL) && !isSiteKilled(env.CLICKS_KILL_SITES, site.id);
    const viewsOn = site.mode === "beacon" && !switchOn(env.VIEWS_KILL) && !isSiteKilled(env.VIEWS_KILL_SITES, site.id);
    if (!clicksOn && !viewsOn) return refuse(); // CONTROL:beacon-mint-kill
    let proof: unknown;
    let powChallenge: string | undefined;
    let powSolution: string | undefined;
    let hostname: string | undefined;
    const botCheck = env.BEACON_BOT_CHECK;
    if ((botCheck === "pow" || botCheck === "both") && mintClaimRowsPerDay(env) * 2 > MINT_CLAIM_PURGE_CAPACITY_PER_DAY) {
      await markClickSetupInvalid(env.DB, nowMs);
      return refuse();
    }
    if (!challenge && (botCheck === "turnstile" || botCheck === "pow" || botCheck === "both")) {
      const body = await readBoundedText(request, 4096);
      if (!body.ok) return refuse();
      const parsed = parseStrictJson(body.text);
      if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) return refuse();
      const fields = parsed as Record<string, unknown>;
      if (botCheck === "turnstile") {
        if (Object.keys(fields).length !== 1) return refuse();
      } else {
        const expected = botCheck === "both" ? "cf_turnstile_response,pow_challenge,pow_solution" : "pow_challenge,pow_solution";
        if (Object.keys(fields).sort().join(",") !== expected) return refuse();
        if (typeof fields.pow_challenge !== "string" || !/^[\x20-\x7e]{1,600}$/.test(fields.pow_challenge) ||
            typeof fields.pow_solution !== "string" || !/^[0-9]{1,10}$/.test(fields.pow_solution)) return refuse();
        powChallenge = fields.pow_challenge;
        powSolution = fields.pow_solution;
      }
      proof = fields.cf_turnstile_response;
      hostname = agreedHost(request, site.hosts);
      if (hostname === undefined) return refuse();
    } else if (!(await bodyAcceptable(request))) return refuse();

    if (challenge) {
      hostname = agreedHost(request, site.hosts);
      if (hostname === undefined) return refuse();
    }

    const key = env.BEACON_HMAC_KEY;
    if (!keyUsable(key)) {
      await markClickSetupInvalid(env.DB, nowMs);
      return refuse();
    }
    const secret = secretBytes(env.VIEW_HASH_SECRET);
    const addr = normalizeAddress(request.headers.get("CF-Connecting-IP"));
    if (secret === null || typeof env.VIEW_HASH_SECRET !== "string" || addr === null || !env.MINT_LIMITER) return refuse();
    const ch = await clientHashFor(key, addr);
    if (ch === null) return refuse();
    const limiter = await limiterKey(secret, env.VIEW_HASH_SECRET, "mnt", addr);
    if (!(await env.MINT_LIMITER.limit({ key: limiter })).success) return refuse(); // CONTROL:beacon-mint-limiter

    if (challenge) {
      const token = await issueChallenge(env, site.id, hostname!, Math.floor(nowMs / 1000));
      if (token === null) return refuse();
      return new Response(JSON.stringify({ t: token, ttl: POW_TTL_SECONDS }), {
        status: 200, headers: { "Content-Type": "application/json", "Cache-Control": "no-store" },
      });
    }

    let claimArgs: Parameters<typeof claimOnce> | undefined;
    if (botCheck === "pow" || botCheck === "both") {
      // A verified challenge is claimed once against the hourly mint budget.
      const claims = await deps.verifyProof(env, powChallenge!, powSolution!, site.id, hostname!, Math.floor(nowMs / 1000));
      if (claims === null) return refuse(); // CONTROL:beacon-mint-pow
      claimArgs = [env.DB, claims.nonce, claims.iat, "mintpow", utcHour(nowMs), mintClaimsPerHour(env.MINT_CLAIMS_PER_HOUR), "pw-", {
        key: `mp-${site.id}`, cap: mintClaimsPerSiteHour(env.MINT_CLAIMS_PER_SITE_HOUR, mintClaimsPerHour(env.MINT_CLAIMS_PER_HOUR)),
      }, env.ledger];
      if (botCheck === "both" && !(await claimable(...claimArgs))) return refuse();
    }

    // Replay protection relies on siteverify enforcing single-use responses; this repo cannot test that guarantee.
    if ((botCheck === "turnstile" || botCheck === "both") &&
        !(await deps.verifyTurnstile({ TURNSTILE_SECRET: env.TURNSTILE_BEACON_SECRET ?? "" }, proof, "beacon", fetch, { hostname }))) return refuse();

    if (claimArgs && !(await claimOnce(...claimArgs))) return refuse();

    const iat = Math.floor(nowMs / 1000);
    const t = await signBeacon(key, { sid: site.id, ch, iat, exp: iat + BEACON_TTL_SECONDS });
    return new Response(JSON.stringify({ t, ttl: BEACON_TTL_SECONDS }), {
      status: 200,
      headers: { "Content-Type": "application/json", "Cache-Control": "no-store" },
    });
  } catch {
    return refuse();
  }
}
