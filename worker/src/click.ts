import { killSwitch } from "./sites";
// SPDX-License-Identifier: Apache-2.0
import { normalizeAddress } from "./address";
import { beaconClaimsForRequest, beaconSetup, type BeaconEnv } from "./beacon";
import { claimRow, claimSeen } from "./kit/limits";
import { limiterKey, secretBytes } from "./ratekey";
import { admitClick, clickWriteCost, type ClickLane, markClickSetupInvalid, parseClickCeiling, parseLaneCapFlag } from "./clickceiling";
import { NONE, clickCounterStatements } from "./clickfunnel";
import { anonymousLane, hasAnonymousMarker } from "./anonymous";
import { optedOut } from "./optout";
import { isSiteKilled, loadSites, siteForRequest } from "./sites";

/** Workers Rate Limiting binding (the subset we use). */
export interface RateLimiter {
  limit(options: { key: string }): Promise<{ success: boolean }>;
}

export interface Env extends BeaconEnv {
  DB: D1Database;
  /**
   * The sites this collector serves (docs/analytics-design.md section 4). When
   * unset, SITE_HOST and LINK_IDS describe the one site `links`.
   */
  SITES?: string;
  /** Shorthand for one site `links`: its host, the only origin whose clicks are counted. */
  SITE_HOST?: string;
  /** Shorthand for one site `links`: JSON array of link ids from the build manifest. */
  LINK_IDS?: string;
  /** Shorthand for one site `links`: JSON array of tab ids (read by the view route). */
  PAGE_IDS?: string;
  /** Comma list of site ids whose click route is off, read per request. */
  CLICKS_KILL_SITES?: string;
  CLICK_LIMITER: RateLimiter;
  /**
   * Required for counting clicks. The limiter key is a stable keyed hash of the client address under
   * it; when it is missing or unusable the click is refused (the same empty 204) and nothing is
   * recorded. The raw address never reaches the limiter.
   */
  VIEW_HASH_SECRET?: string;
  /**
   * Optional. The daily click write ceiling, all sites together: digits only, 1000 to 10000000, default
   * 300000 (clickceiling.ts). An unusable value refuses clicks and sets the health flag.
   */
  CLICK_DAILY_WRITE_CEILING?: string;
  /**
   * Optional. "1" or "true" makes the unverified lane cap bind; unset, "", "0" or "false" leave it off (the
   * default, until tokens are enforced). BEACON_MODE enforce binds it too, and observe never does. Anything else refuses clicks and sets the health flag.
   */
  BEACON_LANE_CAP_ENFORCED?: string;
  /**
   * Optional kill switch. "1" or "true" (any case) turns click recording off;
   * unset, empty, "0" or "false" leaves it on. Any other non-empty value fails closed and turns it off.
   * Read on every request.
   */
  CLICKS_KILL?: string;
}

/** Largest request body we will look at, in bytes. The route never needs one. */
export const MAX_BODY_BYTES = 1024;
/** Longest URL path we will decode or match, in characters. */
export const MAX_PATH_LENGTH = 128;
/** Longest link id, matching the slug limit in the build config. */
export const MAX_ID_LENGTH = 40;
/** Longest Origin or Ping-From header we will parse, in characters. */
export { MAX_ORIGIN_HEADER } from "./sites";
/** Longest full request URL we will parse, in characters. */
export const MAX_URL_LENGTH = 2048;

/** The click route prefix; the route pattern below is its one-segment form. */
export const CLICK_PREFIX = "/e/c/";
export const ROUTE = /^\/e\/c\/([^/]+)$/;
const MAX_UA_LENGTH = 512;
const COUNTRY = /^[A-Z]{2}$/;
/** A source label as the page sends it: judged raw, before any lowercasing. */
const SRC_RAW = /^[A-Za-z0-9-]{1,30}$/;
const SRC = /^[a-z0-9-]{1,30}$/;
const HOUR_MS = 3_600_000;
/**
 * Known crawlers, link previewers, HTTP clients, headless browsers and
 * monitors, plus generic words (bot, crawler, spider, ...). Case-insensitive.
 *
 * This is a speed bump, not a guarantee. A user-agent string is whatever the
 * sender says it is, so this cannot stop automation that sends a browser user
 * agent. It only keeps honest tools out of the counts.
 */
const BOT_UA = new RegExp(
  [
    // Link-preview and social crawlers.
    "facebookexternalhit", "facebot", "twitterbot", "slackbot", "slack-imgproxy",
    "whatsapp", "telegrambot", "discordbot", "linkedinbot", "pinterest", "applebot",
    // Search and ad crawlers.
    "googlebot", "adsbot", "mediapartners", "bingbot", "yandexbot", "baiduspider",
    "duckduckbot", "ia_archiver",
    // HTTP clients and scripts.
    "curl", "wget", "python", "aiohttp", "httpx", "axios", "node-fetch", "undici",
    "\\bgot\\b", "go-http", "okhttp", "java/", "libwww", "httpclient",
    // Headless browsers and monitors.
    "headless", "phantomjs", "lighthouse", "pingdom", "uptimerobot", "statuscake",
    // Generic words.
    "bot", "crawl", "spider", "slurp", "preview", "monitor", "scan", "fetch", "check",
  ].join("|"),
  "i",
);

/** True when a user agent is missing, too long or looks like a tool, crawler or monitor. Shared with the kit gate. */
export function isBotUserAgent(ua: string | null | undefined): boolean {
  return !ua || ua.length > MAX_UA_LENGTH || BOT_UA.test(ua);
}

/**
 * Every outcome, accepted or ignored, is this exact response: an empty 204.
 * The caller learns nothing about which check, if any, rejected it.
 */
function noContent(): Response {
  return new Response(null, { status: 204 });
}

/** Kill switch: read per request, never cached at module load. */
function killed(env: Env): boolean {
  return killSwitch(env.CLICKS_KILL);
}

/**
 * The click route never needs a body, so a body is never read. Returns false
 * (ignore the request) when a body is present and cannot be shown small from
 * headers alone: Content-Length missing, not plain digits, over the cap, or
 * Transfer-Encoding set. A body that passes is cancelled unread.
 */
export async function bodyAcceptable(request: Request): Promise<boolean> {
  const body = request.body;
  const declared = request.headers.get("Content-Length");
  if (declared !== null && (!/^\d{1,10}$/.test(declared) || Number(declared) > MAX_BODY_BYTES)) {
    await discard(body);
    return false; // CONTROL:body-cap
  }
  if (body === null) return true;
  await discard(body);
  return declared !== null && request.headers.get("Transfer-Encoding") === null;
}

async function discard(body: ReadableStream<Uint8Array> | null): Promise<void> {
  try {
    await body?.cancel();
  } catch {
    // Nothing to do: the request is being ignored anyway.
  }
}

function linkIdFromPath(pathname: string): string | null {
  const m = ROUTE.exec(pathname);
  if (!m) return null;
  try {
    const id = decodeURIComponent(m[1]);
    return id.length > 0 ? id : null;
  } catch {
    return null;
  }
}

/**
 * The closed-set label of one query parameter (`s` source, `h` hop, `l` landing; issues #329 and
 * #566). One parser for all three, so they cannot drift. Read only for a site that has the list (an
 * empty list is still a closed list: every valid label is "other"). One value, judged raw (the Kelvin
 * sign and dotless i lowercase into ASCII, so they are refused first). The value is read through
 * URLSearchParams, so a percent escape that decodes to a valid label is that label; one that decodes to
 * anything else is refused. A label not on the list is returned as the fixed "other" and its text is never
 * kept. A missing, repeated or malformed value is null. Nothing else on the URL is read.
 */
export function closedLabel(url: URL, param: string, list: readonly string[] | undefined): string | null {
  if (list === undefined) return null;
  const all = url.searchParams.getAll(param);
  if (all.length !== 1 || !SRC_RAW.test(all[0])) return null;
  const label = all[0].toLowerCase();
  if (!SRC.test(label)) return null;
  return list.includes(label) ? label : "other";
}

/** The closed-set source label of a click (issue #329); null is no source. */
export function clickSource(url: URL, sources: readonly string[] | undefined): string | null {
  return closedLabel(url, "s", sources);
}

function countryOf(request: Request): string | null {
  const c = request.headers.get("CF-IPCountry");
  return c !== null && COUNTRY.test(c) && c !== "XX" ? c : null;
}

/** Count one counter failure: a number only, never content. */
async function countFailure(db: D1Database): Promise<void> {
  try {
    await db
      .prepare(
        "INSERT INTO view_meta (key, value) VALUES ('click_counter_err', '1') " +
          "ON CONFLICT (key) DO UPDATE SET value = CAST(value AS INTEGER) + 1",
      )
      .run();
  } catch {
    // Nothing more can be done.
  }
}

/**
 * Handle `POST /e/c/:linkId`. Check order: kill switch, method, GPC/DNT opt-out, URL/path/id length caps, site (from
 * Origin / Ping-From), per-site kill switch, that site's id allowlist, body (never read),
 * user agent, rate limit, insert. Always returns an empty 204.
 * No IP address is stored; the client address is used only as a rate-limit
 * key and is never written anywhere.
 */
export function handleClick(request: Request, env: Env): Promise<Response> {
  return handleClickInternal(request, env, undefined);
}

/** Test seam: reaches the enforce branch while ENFORCE_AVAILABLE is false. Not used by the Worker. */
export function handleClickForTest(request: Request, env: Env, seam: { enforce: true }): Promise<Response> {
  return handleClickInternal(request, env, seam);
}

/**
 * Outcome of the verified single-use admission. Only "invalid-token" (no usable token, so nothing ran) may go on
 * to the unverified lane. A replay, a refused verified budget and a failed verified batch are dropped.
 */
type VerifiedResult = "accepted" | "replay" | "budget" | "invalid-token" | "dropped";

async function admitVerified(
  env: Env, siteId: string, now: number, cost: number, sites: number, linkId: string, ceiling: number,
  claims: { jti: string; iat: number } | null,
): Promise<VerifiedResult> {
  if (claims === null) return "invalid-token";
  const claim = await claimRow(env.DB, claims.jti, claims.iat, "jt-");
  try {
    if (await admitClick(env.DB, siteId, now, cost, sites, { linkId, lane: "v", ceiling, claim })) return "accepted";
  } catch {
    // A thrown batch is always dropped. A claim row that exists proves nothing about this request (it may be a
    // replay's), so commit is never inferred from it. If the batch did commit and only the response failed, the
    // count is kept but this one is lost: an undercount, which is the safe direction.
    return "dropped";
  }
  // Nothing was charged. A claim that exists means this token was used; otherwise a verified budget refused it.
  try {
    return (await claimSeen(env.DB, claim.claimKey, claim.day)) ? "replay" : "budget";
  } catch {
    return "dropped";
  }
}

async function handleClickInternal(request: Request, env: Env, seam: { enforce: true } | undefined): Promise<Response> {
  try {
    // 0. Cost guards, cheapest first, before anything is parsed or read.
    if (killed(env)) return noContent(); // CONTROL:kill-switch

    // 1. Method, then URL, path and id length caps, all before decoding.
    if (request.method !== "POST") return noContent();
    if (optedOut(request)) { // CONTROL:click-optout
      await anonymousLane(request, env, "click", (path) => { const id = linkIdFromPath(path); return id !== null && id.length <= MAX_ID_LENGTH ? id : null; }, Date.now());
      return noContent();
    }
    if (hasAnonymousMarker(request)) return noContent();
    if (request.url.length > MAX_URL_LENGTH) return noContent();
    const pathname = new URL(request.url).pathname;
    if (pathname.length > MAX_PATH_LENGTH) return noContent();
    const linkId = linkIdFromPath(pathname);
    if (linkId === null || linkId.length > MAX_ID_LENGTH) return noContent();

    // 2. The site is the one whose host matches Ping-From or Origin (never a
    // client claim; a noise filter only, threat A1), then the id must be on
    // THAT site's list (a Map of exact strings: no prototype lookups). An id
    // listed for another site records nothing.
    const site = siteForRequest(loadSites(env).sites, request); // CONTROL:click-site
    if (site === null) return noContent();
    if (isSiteKilled(env.CLICKS_KILL_SITES, site.id)) return noContent(); // CONTROL:click-kill-site
    if (!site.linkIds.has(linkId)) return noContent();
    const destinationKind = site.linkKinds.get(linkId) ?? "link";

    // 2b. Body: never read; ignored when it cannot be shown small.
    if (!(await bodyAcceptable(request))) return noContent();

    // 3. User agent: missing, empty or bot-like records nothing.
    const ua = request.headers.get("User-Agent");
    if (!ua || ua.length > MAX_UA_LENGTH || BOT_UA.test(ua)) return noContent();

    // 5. Rate limit per client. The key is a keyed hash, never the address,
    // and is never stored.
    // No usable secret, no key: the click is refused (same empty 204), like the view route. The same goes for
    // an unusable ceiling or lane switch: nothing is guessed. The refusal is never silent: it sets one
    // content-free flag for the day that the hourly health check reports (click_setup_invalid).
    const secret = secretBytes(env.VIEW_HASH_SECRET);
    const ceiling = parseClickCeiling(env.CLICK_DAILY_WRITE_CEILING);
    const laneCap = parseLaneCapFlag(env.BEACON_LANE_CAP_ENFORCED);
    const beacon = beaconSetup(env, seam);
    if (secret === null || typeof env.VIEW_HASH_SECRET !== "string" || ceiling === null || laneCap === null || beacon === null) {
      await markClickSetupInvalid(env.DB, Date.now());
      return noContent(); // CONTROL:click-limiter-secret
    }
    // Tokens on, but no usable key to check them with: every click is then unverified. Not a refusal (the
    // click still counts), but never silent: the same health flag.
    if (beacon.mode !== "off" && beacon.keys.length === 0) await markClickSetupInvalid(env.DB, Date.now());
    const key = await limiterKey(
      secret,
      env.VIEW_HASH_SECRET,
      "clk",
      // Canonical form, so equivalent spellings share one allowance. An absent
      // or malformed address becomes the literal "unknown" (one shared bucket).
      normalizeAddress(request.headers.get("CF-Connecting-IP")) ?? "unknown",
    ); // CONTROL:click-limiter-key
    const { success } = await env.CLICK_LIMITER.limit({ key });
    if (!success) return noContent();

    // 6. Insert: hour-rounded timestamp, link id, optional country and optional
    // closed-set source label only.
    // A raw row carries at most a source label, never a country: country lives only
    // in the aggregate counter below, so the two stores cannot be differenced (#408).
    const now = Date.now();
    const src = clickSource(new URL(request.url), site.sources);
    const country = countryOf(request);
    // Landing (`l`) and hop (`h`): only for a site that lists them; a missing or malformed value is "none".
    const reqUrl = new URL(request.url);
    const landing = site.landings === undefined ? undefined : (closedLabel(reqUrl, "l", site.landings) ?? NONE);
    const hop = site.hops === undefined ? undefined : (closedLabel(reqUrl, "h", site.hops) ?? NONE);
    // Write ceiling: charged at the rows this click writes, before ANY click write. Past it the answer is
    // the same empty 204 and only the counting stops (clickceiling.ts).
    const axes = { sources: site.sources !== undefined, landings: landing !== undefined, hops: hop !== undefined };
    const sites = loadSites(env).sites.length;
    // The lane: with BEACON_MODE off every click is unverified. In observe and enforce a currently valid token
    // for this site and network earns the verified lane. Observe only records the lane (the cap never binds);
    // enforce binds the unverified lane's cap; off leaves the BEACON_LANE_CAP_ENFORCED switch as it was.
    // NOTE: the enforce branch below is unreachable while ENFORCE_AVAILABLE is false (beaconmode.ts), because
    // parseBeaconMode refuses "enforce" and the route returns before this line; the tests reach it through
    // handleClickForTest.
    const claims = beacon.mode === "off" ? null : await beaconClaimsForRequest(request, beacon.keys, site.id, now);
    if (beacon.mode === "enforce") {
      // Enforce: a valid token is single use. Its claim row is written in the admission batch, and a replay, a
      // refused verified budget or a failed verified batch drops the click. Only a missing or invalid token
      // is counted in the unverified lane.
      const outcome = await admitVerified(env, site.id, now, clickWriteCost({ ...axes, claim: true }), sites, linkId, ceiling, claims);
      if (outcome !== "invalid-token" && outcome !== "accepted") return noContent();
      if (outcome === "invalid-token" && !(await admitClick(env.DB, site.id, now, clickWriteCost(axes), sites, { linkId, lane: "u", ceiling, enforceLaneCap: true }))) {
        return noContent(); // CONTROL:click-write-ceiling
      }
    } else {
      const lane: ClickLane = claims === null ? "u" : "v";
      const admitted = await admitClick(env.DB, site.id, now, clickWriteCost(axes), sites, {
        linkId,
        lane,
        ceiling,
        enforceLaneCap: beacon.mode === "observe" ? false : laneCap,
      }); // CONTROL:click-write-ceiling
      if (!admitted) return noContent();
    }
    await env.DB.prepare("INSERT INTO click_events (ts, link_id, destination_kind, country, site, src) VALUES (?, ?, ?, ?, ?, ?)")
      .bind(now - (now % HOUR_MS), linkId, destinationKind, null, site.id, src) // country lives only in the aggregate counter
      .run();
    // The marginal funnel counters (#331): a count per (day, link, label), no row per click. They run
    // apart from the raw row, so a missing table or a failure here never drops the raw click; a failure
    // is only counted (a number in view_meta, no content).
    try {
      await env.DB.batch(
        clickCounterStatements(env.DB, {
          site: site.id,
          ts: now,
          linkId,
          destinationKind,
          src,
          listsSources: site.sources !== undefined,
          country,
          landing,
          hop,
        }),
      );
    } catch {
      await countFailure(env.DB);
    }
  } catch {
    // A failure must look the same as success from the outside.
  }
  return noContent();
}
