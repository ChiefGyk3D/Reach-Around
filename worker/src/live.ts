// SPDX-License-Identifier: Apache-2.0
//
// Live status for the Live tab (issue #297, slice 4). NOT deployed by default:
// nothing here runs until the owner adds the KV binding, the 2-minute cron and
// the platform credentials (all commented placeholders in wrangler.toml).
//
// Two halves:
//   * `GET /e/live` serves one tiny cached JSON document: booleans and
//     timestamps ONLY (no titles, viewer counts, thumbnails or platform text).
//     It is the single deliberate exception to "this Worker returns no stored
//     data". It takes no parameters; the query string is ignored.
//   * `runLivePoller` (the 2-minute cron) asks each enabled platform whether the
//     configured channels are live and writes the answer to KV, but only when
//     something changed, plus a heartbeat every 10 minutes.
//
// Rules that hold everywhere in this file:
//   * No console output at all. Platform responses (the Kick body carries a
//     stream key) are parsed by an explicit allowlist and the rest is dropped.
//   * Handles come from env, validated by the same patterns as the config
//     model, never from a request.
//   * Secrets are read from env bindings by name and never printed or stored
//     anywhere but the Authorization / form body of the call that needs them.

/** The slice of a KV namespace this module uses. */
export interface LiveKV {
  get(key: string): Promise<string | null>;
  put(key: string, value: string, options?: { expirationTtl?: number }): Promise<void>;
  delete(key: string): Promise<void>;
}

export interface LiveEnv {
  /** KV namespace binding (placeholder in wrangler.toml). Absent: the route serves the degraded body. */
  LIVE_KV?: LiveKV;
  /** Kill switch: exact true/false forms; anything else fails closed to the degraded body. */
  LIVE_KILL?: string;
  /** Twitch login (config model pattern). Unset or invalid: Twitch is never polled. */
  LIVE_TWITCH_HANDLE?: string;
  /** Kick slug (config model pattern). Unset or invalid: Kick is never polled. */
  LIVE_KICK_HANDLE?: string;
  /** Public, owner-configured endpoints. PeerTube requires both settings. */
  LIVE_PEERTUBE_HOST?: string;
  LIVE_PEERTUBE_CHANNEL?: string;
  LIVE_OWNCAST_HOST?: string;
  /** Secrets, by name only. */
  TWITCH_CLIENT_ID?: string;
  TWITCH_CLIENT_SECRET?: string;
  KICK_CLIENT_ID?: string;
  KICK_CLIENT_SECRET?: string;
}

/** The cron expression that runs ONLY the poller (must match wrangler.toml). */
export const LIVE_CRON = "*/2 * * * *";
export const LIVE_ROUTE = "/e/live";
export const POLL_INTERVAL_SECONDS = 120;
/** Max-Age of the served document and TTL field, seconds. */
export const SERVE_TTL_SECONDS = 30;
/** A KV write is forced at least this often while the daily cap allows. */
export const HEARTBEAT_SECONDS = 600;
/**
 * as_of older than this is served as unknown. Three heartbeats, not three poll
 * intervals: with writes only on change the stored as_of moves every 10
 * minutes, so 3 x 120 s would flap to unknown between heartbeats.
 */
export const STALE_AFTER_SECONDS = 3 * HEARTBEAT_SECONDS;
/** Past this many state writes in a UTC day the heartbeat is skipped (data goes stale: an outage, not a bill). */
export const DAILY_WRITE_CAP = 800;

const STATE_KEY = "live:state";
const TOKEN_KEY = { twitch: "live:token:twitch", kick: "live:token:kick" } as const;
/** Refresh a cached app token this long before it expires. */
const TOKEN_MARGIN_SECONDS = 300;
const FETCH_TIMEOUT_MS = 5000;
const MAX_BODY_BYTES = 65536;

// Same patterns as src/reach_around/config/blocks.py, anchored.
const TWITCH_HANDLE = /^[A-Za-z0-9_]{1,25}$/;
const KICK_HANDLE = /^[A-Za-z0-9_-]{1,40}$/;

export function validTwitchHandle(v: unknown): v is string {
  return typeof v === "string" && TWITCH_HANDLE.test(v);
}
export function validKickHandle(v: unknown): v is string {
  return typeof v === "string" && KICK_HANDLE.test(v);
}

const LOCAL_TLDS = new Set([
  "localhost", "local", "internal", "lan", "corp", "localdomain", "intranet", "private", "invalid", "arpa",
]);

/** Syntax only. The Worker fetch runtime handles DNS and connection setup. */
export function validPublicHost(v: unknown): v is string {
  if (typeof v !== "string" || v.length < 4 || v.length > 253) return false;
  const labels = v.split(".");
  if (labels.length < 2 || !labels.every((s) => /^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$/.test(s))) return false;
  const tld = labels[labels.length - 1];
  if (LOCAL_TLDS.has(tld) || !/^([a-z]{2,}|xn--[a-z0-9-]+)$/.test(tld)) return false;
  try {
    return new URL(`https://${v}/`).hostname === v;
  } catch {
    return false;
  }
}

export function validPeerTubeChannel(v: unknown): v is string {
  return typeof v === "string" && v !== "." && v !== ".." && /^[A-Za-z0-9_.-]{1,100}$/.test(v);
}

/**
 * The closed set of failure codes served per platform. Fixed strings only: the
 * poller maps what it observed to one of these and nothing else (no status
 * number, handle, URL, upstream text or error message ever becomes a code).
 * Read by operators looking at the JSON; the page ignores them.
 */
export const LIVE_CODES = [
  "ok",
  "not_configured",
  "auth_failed",
  "rate_limited",
  "upstream_error",
  "redirect",
  "too_large",
  "bad_record",
  "timeout",
] as const;
export type LiveCode = (typeof LIVE_CODES)[number];

function liveCodeOrNull(v: unknown): LiveCode | null {
  return typeof v === "string" && (LIVE_CODES as readonly string[]).includes(v) ? (v as LiveCode) : null;
}

/** What a parser reads out of an upstream record. */
export interface Parsed {
  live: boolean | null;
  since: number | null;
}

/** live: null means unknown. since: unix seconds, only when live. code: why, or null when not known. */
export interface Platform extends Parsed {
  code: LiveCode | null;
}

/** Internal only: carries a code out of the helpers. Its message is never read. */
class PollFailure extends Error {
  constructor(readonly code: LiveCode) {
    super(code);
  }
}

interface StoredState {
  v: 1;
  as_of: number;
  kick: Platform;
  twitch: Platform;
  peertube?: Platform;
  owncast?: Platform;
  day: string;
  writes: number;
}

const UNKNOWN: Platform = { live: null, since: null, code: null };

// ---------------------------------------------------------------- kill switch

const KILL_ON = new Set(["1", "true", "on", "yes"]);
const KILL_OFF = new Set(["0", "false", "off", "no"]);

/** Same strict parse as KIT_KILL: unset or "" is off; an exact form is on/off; anything else is invalid. */
function killState(v: unknown): "on" | "off" | "invalid" {
  if (v === undefined || v === "") return "off";
  if (typeof v !== "string") return "invalid";
  const s = v.toLowerCase();
  if (KILL_ON.has(s)) return "on";
  if (KILL_OFF.has(s)) return "off";
  return "invalid";
}

/** True when the route must serve the degraded body. Fails closed. */
export function isLiveKilled(env: Pick<LiveEnv, "LIVE_KILL">): boolean {
  return killState(env?.LIVE_KILL) !== "off";
}

// ------------------------------------------------------------------- serving

function publicPlatform({ live, since, code }: Platform): Platform {
  return { live, since, code };
}

interface Enabled {
  peertube: boolean;
  owncast: boolean;
}

function publicTargets(env: LiveEnv) {
  const { LIVE_PEERTUBE_HOST: host, LIVE_PEERTUBE_CHANNEL: channel, LIVE_OWNCAST_HOST: owncast } = env;
  return {
    peertube: validPublicHost(host) && validPeerTubeChannel(channel) ? { host, channel } : undefined,
    owncast: validPublicHost(owncast) ? owncast : undefined,
  };
}

function body(asOf: number | null, state: StoredState | null, enabled: Enabled): string {
  // Built field by field: stored extras can never reach the response.
  return JSON.stringify({
    v: 1,
    as_of: asOf,
    ttl: SERVE_TTL_SECONDS,
    kick: publicPlatform(state?.kick ?? UNKNOWN),
    twitch: publicPlatform(state?.twitch ?? UNKNOWN),
    peertube: enabled.peertube ? publicPlatform(state?.peertube ?? UNKNOWN) : undefined,
    owncast: enabled.owncast ? publicPlatform(state?.owncast ?? UNKNOWN) : undefined,
  });
}

function jsonResponse(text: string, maxAge: number = SERVE_TTL_SECONDS): Response {
  return new Response(text, {
    status: 200,
    headers: {
      "Content-Type": "application/json",
      "Cache-Control": `public, max-age=${maxAge}`,
      "X-Content-Type-Options": "nosniff",
    },
  });
}

function degraded(enabled: Enabled): Response {
  return jsonResponse(body(null, null, enabled));
}

function emptyNoContent(): Response {
  return new Response(null, { status: 204 });
}

function platformOrNull(v: unknown): Platform | null {
  if (typeof v !== "object" || v === null) return null;
  const o = v as Record<string, unknown>;
  const live = o.live;
  const since = o.since;
  if (live !== true && live !== false && live !== null) return null;
  if (since !== null && !(typeof since === "number" && Number.isFinite(since))) return null;
  // An absent or unrecognized stored code is null; free text can never come through.
  return { live, since: live === true ? (since as number | null) : null, code: liveCodeOrNull(o.code) };
}

function parseState(raw: string | null): StoredState | null {
  if (raw === null) return null;
  try {
    const o = JSON.parse(raw) as Record<string, unknown>;
    const kick = platformOrNull(o.kick);
    const twitch = platformOrNull(o.twitch);
    if (o.v !== 1 || !kick || !twitch) return null;
    if (typeof o.as_of !== "number" || !Number.isFinite(o.as_of)) return null;
    return {
      v: 1,
      as_of: o.as_of,
      kick,
      twitch,
      peertube: platformOrNull(o.peertube) ?? undefined,
      owncast: platformOrNull(o.owncast) ?? undefined,
      day: typeof o.day === "string" ? o.day : "",
      writes: typeof o.writes === "number" && Number.isFinite(o.writes) ? o.writes : 0,
    };
  } catch {
    return null;
  }
}

/** The body for the current stored state: stale or missing data is unknown. */
export function bodyFromState(
  state: StoredState | null,
  nowSeconds: number,
  enabled: Enabled = { peertube: !!state?.peertube, owncast: !!state?.owncast },
): string {
  const fresh = state !== null && nowSeconds - state.as_of <= STALE_AFTER_SECONDS;
  return body(state?.as_of ?? null, fresh ? state : null, enabled);
}

function cachedAsOf(text: string): number | null {
  try {
    const a = (JSON.parse(text) as { as_of?: unknown }).as_of;
    return typeof a === "number" && Number.isFinite(a) ? a : null;
  } catch {
    return null;
  }
}

export interface LiveDeps {
  cache?: Pick<Cache, "match" | "put">;
  now?: () => number;
}

/** Handle `GET /e/live`. Other methods get the Worker's usual empty 204. */
export async function handleLive(
  request: Request,
  env: LiveEnv,
  deps: LiveDeps = {},
): Promise<Response> {
  if (request.method !== "GET") return emptyNoContent();
  const targets = publicTargets(env);
  const enabled = { peertube: !!targets.peertube, owncast: !!targets.owncast };
  try {
    // Kill switch first, every request, before any cache or KV read.
    if (isLiveKilled(env)) return degraded(enabled);

    const url = new URL(request.url);
    url.search = ""; // the query string is ignored, and never part of the cache key
    url.hash = "";
    // Separate the four possible response shapes without keying on any owner or visitor text.
    if (enabled.peertube) url.searchParams.set("peertube", "1");
    if (enabled.owncast) url.searchParams.set("owncast", "1");
    const key = new Request(url.toString(), { method: "GET" });
    const cache = deps.cache ?? caches.default;

    const nowSeconds = Math.floor((deps.now ? deps.now() : Date.now()) / 1000);
    const hit = await cache.match(key);
    if (hit) {
      // A cached copy never outlives the freshness cutoff: re-check the as_of
      // it carries before serving it.
      const text = await hit.clone().text();
      const asOf = cachedAsOf(text);
      if (asOf !== null && nowSeconds - asOf > STALE_AFTER_SECONDS) {
        return jsonResponse(body(asOf, null, enabled));
      }
      return hit;
    }

    let state: StoredState | null = null;
    try {
      state = env.LIVE_KV ? parseState(await env.LIVE_KV.get(STATE_KEY)) : null;
    } catch {
      state = null;
    }
    const fresh = state !== null && nowSeconds - state.as_of <= STALE_AFTER_SECONDS;
    // A fresh state may be cached only until its cutoff.
    const maxAge = fresh
      ? Math.min(SERVE_TTL_SECONDS, Math.max(0, state!.as_of + STALE_AFTER_SECONDS - nowSeconds))
      : SERVE_TTL_SECONDS;
    const res = jsonResponse(bodyFromState(state, nowSeconds, enabled), maxAge);
    try {
      await cache.put(key, res.clone());
    } catch {
      // Serving without the edge copy is fine.
    }
    return res;
  } catch {
    return degraded(enabled);
  }
}

// -------------------------------------------------------------------- poller

type FetchFn = (input: string, init?: RequestInit) => Promise<Response>;

export interface PollDeps {
  fetch?: FetchFn;
}

/**
 * Read the upstream body incrementally and parse only a bounded buffer. The
 * Content-Length header is never trusted: bytes are counted as they arrive and
 * the stream is cancelled the moment the cap is passed.
 */
async function readLimited(res: Response): Promise<unknown> {
  const stream = res.body;
  if (stream === null) throw new PollFailure("bad_record");
  const reader = stream.getReader();
  const chunks: Uint8Array[] = [];
  let total = 0;
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      total += value.byteLength;
      if (total > MAX_BODY_BYTES) {
        await reader.cancel().catch(() => undefined);
        throw new PollFailure("too_large");
      }
      chunks.push(value);
    }
  } finally {
    reader.releaseLock();
  }
  const buf = new Uint8Array(total);
  let at = 0;
  for (const c of chunks) {
    buf.set(c, at);
    at += c.byteLength;
  }
  try {
    return JSON.parse(new TextDecoder().decode(buf));
  } catch {
    throw new PollFailure("bad_record");
  }
}

/** Map an error thrown by fetch or a helper to a fixed code. The message is inspected, never kept. */
function codeFromError(e: unknown): LiveCode {
  if (e instanceof PollFailure) return e.code;
  const name = typeof e === "object" && e !== null ? String((e as { name?: unknown }).name) : "";
  if (name === "TimeoutError" || name === "AbortError") return "timeout";
  const msg = e instanceof Error ? e.message : "";
  if (/redirect/i.test(msg)) return "redirect";
  return "upstream_error";
}

/** Map a non-ok upstream status to a fixed code. */
function codeFromStatus(status: number): LiveCode {
  if (status >= 300 && status < 400) return "redirect";
  if (status === 401 || status === 403) return "auth_failed";
  if (status === 429) return "rate_limited";
  return "upstream_error";
}

/** The token endpoints also answer 400 for a bad client id or secret. */
function tokenCodeFromStatus(status: number): LiveCode {
  return status === 400 ? "auth_failed" : codeFromStatus(status);
}

function toSeconds(iso: unknown): number | null {
  if (typeof iso !== "string") return null;
  const seconds = Math.floor(Date.parse(iso) / 1000);
  // Match live.js so a placeholder date cannot invalidate the other statuses.
  return seconds >= 1 && seconds <= 4102444800 ? seconds : null;
}

function asObject(v: unknown): Record<string, unknown> | null {
  return typeof v === "object" && v !== null && !Array.isArray(v) ? (v as Record<string, unknown>) : null;
}

// ---- Replaceable request builders and parsers. Each is small on purpose.

/** verify against the current Twitch docs before deploy: token endpoint, method, form fields. */
export function twitchTokenRequest(id: string, secret: string): { url: string; init: RequestInit } {
  return {
    url: "https://id.twitch.tv/oauth2/token",
    init: {
      method: "POST",
      headers: { "Content-Type": "application/x-www-form-urlencoded" },
      body: new URLSearchParams({
        client_id: id,
        client_secret: secret,
        grant_type: "client_credentials",
      }).toString(),
    },
  };
}

/** verify against the current Twitch docs before deploy: Get Streams URL, user_login parameter, headers. */
export function twitchStreamsRequest(
  handle: string,
  id: string,
  token: string,
): { url: string; init: RequestInit } {
  return {
    url: `https://api.twitch.tv/helix/streams?user_login=${encodeURIComponent(handle)}`,
    init: { method: "GET", headers: { Authorization: `Bearer ${token}`, "Client-Id": id } },
  };
}

/** verify against the current Twitch docs before deploy: response shape (data[], type, started_at). Allowlist only. */
export function parseTwitchStreams(json: unknown): Parsed | null {
  const root = asObject(json);
  if (!root || !Array.isArray(root.data)) return null;
  // Only an EMPTY array means offline; an invalid first record is unknown.
  if (root.data.length === 0) return { live: false, since: null };
  const first = asObject(root.data[0]);
  if (first === null || typeof first.type !== "string") return null;
  if (first.type !== "live") return { live: false, since: null };
  return { live: true, since: toSeconds(first.started_at) };
}

/** verify against the current Kick developer docs before deploy: token endpoint, method, form fields. */
export function kickTokenRequest(id: string, secret: string): { url: string; init: RequestInit } {
  return {
    url: "https://id.kick.com/oauth/token",
    init: {
      method: "POST",
      headers: { "Content-Type": "application/x-www-form-urlencoded" },
      body: new URLSearchParams({
        client_id: id,
        client_secret: secret,
        grant_type: "client_credentials",
      }).toString(),
    },
  };
}

/** verify against the current Kick developer docs before deploy: Channels URL and slug parameter. */
export function kickChannelRequest(handle: string, token: string): { url: string; init: RequestInit } {
  return {
    url: `https://api.kick.com/public/v1/channels?slug=${encodeURIComponent(handle)}`,
    init: { method: "GET", headers: { Authorization: `Bearer ${token}` } },
  };
}

/**
 * verify against the current Kick developer docs before deploy: response shape.
 * The channel's stream object carries a stream KEY. Only is_live and start_time
 * are read; every other field is discarded unread and never logged or stored.
 */
export function parseKickChannel(json: unknown): Parsed | null {
  const root = asObject(json);
  if (!root || !Array.isArray(root.data) || root.data.length === 0) return null;
  const channel = asObject(root.data[0]);
  const stream = channel ? asObject(channel.stream) : null;
  if (stream === null) return null;
  const isLive = stream.is_live;
  if (isLive !== true && isLive !== false) return null;
  return isLive ? { live: true, since: toSeconds(stream.start_time) } : { live: false, since: null };
}

export function peertubeLiveRequest(host: string, channel: string): { url: string; init: RequestInit } {
  return {
    url: `https://${host}/api/v1/video-channels/${encodeURIComponent(channel)}/videos?isLive=true&count=1`,
    init: { method: "GET" },
  };
}

export function parsePeerTubeLive(json: unknown): Parsed | null {
  const data = asObject(json)?.data;
  if (!Array.isArray(data)) return null;
  if (data.length === 0) return { live: false, since: null };
  const first = asObject(data[0]);
  if (!first || typeof first.isLive !== "boolean") return null;
  const state = asObject(first.state)?.id;
  // isLive includes streams waiting to start (4) and ended streams (5).
  if (!first.isLive || state === 4 || state === 5) return { live: false, since: null };
  if (state !== 1) return null;
  return { live: true, since: toSeconds(first.publishedAt ?? first.createdAt) };
}

export function owncastStatusRequest(host: string): { url: string; init: RequestInit } {
  return { url: `https://${host}/api/status`, init: { method: "GET" } };
}

export function parseOwncastStatus(json: unknown): Parsed | null {
  const root = asObject(json);
  if (!root || typeof root.online !== "boolean") return null;
  return { live: root.online, since: root.online ? toSeconds(root.lastConnectTime) : null };
}

async function pollPublic(
  req: { url: string; init: RequestInit },
  parse: (json: unknown) => Parsed | null,
  f: FetchFn,
): Promise<Platform> {
  try {
    const res = await f(req.url, { ...req.init, redirect: "error", signal: AbortSignal.timeout(FETCH_TIMEOUT_MS) });
    if (!res.ok) return { ...UNKNOWN, code: codeFromStatus(res.status) };
    const parsed = parse(await readLimited(res));
    return parsed === null ? { ...UNKNOWN, code: "bad_record" } : { ...parsed, code: "ok" };
  } catch (e) {
    return { ...UNKNOWN, code: codeFromError(e) };
  }
}

// ---- Token cache (KV, until near expiry)

async function appToken(
  kv: LiveKV,
  which: "twitch" | "kick",
  request: { url: string; init: RequestInit },
  nowSeconds: number,
  f: FetchFn,
): Promise<string> {
  try {
    const cached = JSON.parse((await kv.get(TOKEN_KEY[which])) ?? "null") as Record<string, unknown> | null;
    if (
      cached &&
      typeof cached.t === "string" &&
      typeof cached.exp === "number" &&
      cached.exp - TOKEN_MARGIN_SECONDS > nowSeconds
    ) {
      return cached.t;
    }
  } catch {
    // Unreadable cache entry: fetch a fresh token.
  }
  const res = await f(request.url, { ...request.init, redirect: "error", signal: AbortSignal.timeout(FETCH_TIMEOUT_MS) });
  if (!res.ok) throw new PollFailure(tokenCodeFromStatus(res.status));
  const json = asObject(await readLimited(res));
  const token = json?.access_token;
  const ttl = json?.expires_in;
  if (typeof token !== "string" || token.length === 0 || typeof ttl !== "number" || !(ttl > 0)) {
    throw new PollFailure("bad_record");
  }
  const exp = nowSeconds + Math.floor(ttl);
  // KV needs at least 60 s of TTL.
  await kv.put(TOKEN_KEY[which], JSON.stringify({ t: token, exp }), {
    expirationTtl: Math.max(60, Math.floor(ttl)),
  });
  return token;
}

async function pollTwitch(env: LiveEnv, kv: LiveKV, nowSeconds: number, f: FetchFn): Promise<Platform> {
  const handle = env.LIVE_TWITCH_HANDLE;
  const id = env.TWITCH_CLIENT_ID;
  const secret = env.TWITCH_CLIENT_SECRET;
  if (!validTwitchHandle(handle) || !id || !secret) return { ...UNKNOWN, code: "not_configured" };
  try {
    const token = await appToken(kv, "twitch", twitchTokenRequest(id, secret), nowSeconds, f);
    const req = twitchStreamsRequest(handle, id, token);
    const res = await f(req.url, { ...req.init, redirect: "error", signal: AbortSignal.timeout(FETCH_TIMEOUT_MS) });
    if (res.status === 401) {
      await kv.delete(TOKEN_KEY.twitch);
      return { ...UNKNOWN, code: "auth_failed" };
    }
    if (!res.ok) return { ...UNKNOWN, code: codeFromStatus(res.status) };
    const parsed = parseTwitchStreams(await readLimited(res));
    return parsed === null ? { ...UNKNOWN, code: "bad_record" } : { ...parsed, code: "ok" };
  } catch (e) {
    return { ...UNKNOWN, code: codeFromError(e) };
  }
}

async function pollKick(env: LiveEnv, kv: LiveKV, nowSeconds: number, f: FetchFn): Promise<Platform> {
  const handle = env.LIVE_KICK_HANDLE;
  const id = env.KICK_CLIENT_ID;
  const secret = env.KICK_CLIENT_SECRET;
  if (!validKickHandle(handle) || !id || !secret) return { ...UNKNOWN, code: "not_configured" };
  try {
    const token = await appToken(kv, "kick", kickTokenRequest(id, secret), nowSeconds, f);
    const req = kickChannelRequest(handle, token);
    const res = await f(req.url, { ...req.init, redirect: "error", signal: AbortSignal.timeout(FETCH_TIMEOUT_MS) });
    if (res.status === 401) {
      await kv.delete(TOKEN_KEY.kick);
      return { ...UNKNOWN, code: "auth_failed" };
    }
    if (!res.ok) return { ...UNKNOWN, code: codeFromStatus(res.status) };
    const parsed = parseKickChannel(await readLimited(res));
    return parsed === null ? { ...UNKNOWN, code: "bad_record" } : { ...parsed, code: "ok" };
  } catch (e) {
    return { ...UNKNOWN, code: codeFromError(e) };
  }
}

function same(a: Platform | undefined, b: Platform | undefined): boolean {
  if (!a || !b) return a === b;
  return a.live === b.live && a.since === b.since && a.code === b.code;
}

/**
 * One poll. Writes the state to KV only when a platform's state changed, or as
 * a heartbeat when 10 minutes have passed and today's write count is under the
 * cap. A failed lookup counts as "unknown" (written once, on the change). Never
 * throws and never logs.
 */
export async function runLivePoller(
  env: LiveEnv,
  nowMs: number,
  deps: PollDeps = {},
): Promise<void> {
  try {
    const kv = env.LIVE_KV;
    if (!kv || isLiveKilled(env)) return;
    const f: FetchFn = deps.fetch ?? ((input, init) => fetch(input, init));
    const nowSeconds = Math.floor(nowMs / 1000);

    let prev: StoredState | null = null;
    try {
      prev = parseState(await kv.get(STATE_KEY));
    } catch {
      prev = null;
    }

    const targets = publicTargets(env);
    const [kick, twitch, peertube, owncast] = await Promise.all([
      pollKick(env, kv, nowSeconds, f),
      pollTwitch(env, kv, nowSeconds, f),
      targets.peertube &&
        pollPublic(peertubeLiveRequest(targets.peertube.host, targets.peertube.channel), parsePeerTubeLive, f),
      targets.owncast ? pollPublic(owncastStatusRequest(targets.owncast), parseOwncastStatus, f) : undefined,
    ]);

    const day = new Date(nowMs).toISOString().slice(0, 10);
    const writesToday = prev !== null && prev.day === day ? prev.writes : 0;
    const changed = prev === null || !same(prev.kick, kick) || !same(prev.twitch, twitch)
      || !same(prev.peertube, peertube) || !same(prev.owncast, owncast);
    const heartbeatDue =
      prev !== null && nowSeconds - prev.as_of >= HEARTBEAT_SECONDS && writesToday < DAILY_WRITE_CAP;
    if (!changed && !heartbeatDue) return;

    const next: StoredState = { v: 1, as_of: nowSeconds, kick, twitch, peertube, owncast, day, writes: writesToday + 1 };
    await kv.put(STATE_KEY, JSON.stringify(next));
  } catch {
    // Next run retries; nothing here is safe to report.
  }
}
