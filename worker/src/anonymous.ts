// SPDX-License-Identifier: Apache-2.0
// Part of #1085. Raw aggregate rows are restricted operational data. Any report
// must apply a minimum release threshold; slice 4 will enforce it. Ceiling state
// in anonymous_ceiling must never be exported or reported. Admission
// is per site per hour, limiting flood damage to one hourly share; counts are not tamper-proof. Admission
// has at-least-once semantics. Callers must not automatically retry an
// admission whose outcome is ambiguous.
import type { RateLimiter } from "./click";
import { normalizeAddress } from "./address";
import { limiterKey, secretBytes } from "./ratekey";
import { utcDay, weekStart } from "./kit/limits";
import { meterOf } from "./d1budget";
import { MAX_SITES, isSiteKilled, loadSites, siteForRequest, type SitesEnv } from "./sites";

export const ANONYMOUS_PER_SITE_HOURLY_CEILING = 50;
export const ANONYMOUS_PURGE_BATCH = 100;
export const ANONYMOUS_SHARDS = 8;
// Each hour creates at most 8 sites * (1 site counter + 8 shards) = 72 rows.
// 24 purges reserve 24 * (100 weekly + 72 ceiling) = 4,128 deletes;
// admissions reserve 8 * 24 * 50 * 3 = 28,800 writes, for 32,928 total.
export const ANONYMOUS_CEILING_PURGE_BATCH = MAX_SITES * (1 + ANONYMOUS_SHARDS);
export const ANONYMOUS_PURGE_DAILY_WRITES = 24 * (ANONYMOUS_PURGE_BATCH + ANONYMOUS_CEILING_PURGE_BATCH);
export const ANONYMOUS_DAILY_WRITES = MAX_SITES * 24 * ANONYMOUS_PER_SITE_HOURLY_CEILING * 3 + ANONYMOUS_PURGE_DAILY_WRITES;
const DAY_MS = 86_400_000;
const SITE = /^[a-z0-9][a-z0-9-]{0,19}$/;
const TARGET = /^[a-z0-9][a-z0-9-]{0,39}$/;

export function anonCountsMode(env: unknown): "off" | "on" | "cleanup" {
  try {
    if (typeof env !== "object" || env === null) return "off";
    const mode = (env as { ANON_COUNTS?: unknown }).ANON_COUNTS;
    return mode === "on" || mode === "cleanup" ? mode : "off";
  } catch {
    return "off";
  }
}

export async function admitAnonymous(db: D1Database, env: SitesEnv & { ANON_COUNTS?: string }, site: string, kind: "view" | "click", targetId: string, nowMs: number, perSiteHourlyCeiling: number): Promise<{ admitted: boolean }> {
  if (env.ANON_COUNTS !== "on") return { admitted: false };
  if (typeof site !== "string" || !SITE.test(site) || (kind !== "view" && kind !== "click") || typeof targetId !== "string" || !TARGET.test(targetId) || !Number.isInteger(perSiteHourlyCeiling) || perSiteHourlyCeiling < 0 || perSiteHourlyCeiling > ANONYMOUS_PER_SITE_HOURLY_CEILING) return { admitted: false };
  const registry = loadSites(env);
  if (registry.errors.length > 0) return { admitted: false };
  const configured = registry.sites.find((entry) => entry.id === site);
  if (!configured || (kind === "view" ? configured.pages === "html-200" || !configured.pages.has(targetId) : !configured.linkIds.has(targetId))) return { admitted: false };
  const day = utcDay(nowMs);
  const week = weekStart(nowMs);
  const bucket = `${site}~${new Date(nowMs).toISOString().slice(11, 13)}`;
  let hash = 2166136261;
  for (const char of `${kind}~${targetId}`) hash = Math.imul(hash ^ char.charCodeAt(0), 16777619);
  const shardBucket = `${bucket}~${(hash >>> 0) % ANONYMOUS_SHARDS}`;
  const shardCeiling = Math.ceil(perSiteHourlyCeiling / 4);
  const [admission] = await db.batch([
    db.prepare(`INSERT INTO anonymous_ceiling (site, day, count)
      SELECT ?1, ?2, 1 WHERE ?3 > 0 AND COALESCE((SELECT count FROM anonymous_ceiling WHERE site = ?4 AND day = ?2), 0) < ?5
      ON CONFLICT (site, day) DO UPDATE SET count = count + 1 WHERE count < ?3`).bind(bucket, day, perSiteHourlyCeiling, shardBucket, shardCeiling),
    db.prepare(`INSERT INTO anonymous_ceiling (site, day, count) SELECT ?1, ?2, 1 WHERE changes() = 1
      ON CONFLICT (site, day) DO UPDATE SET count = count + 1`).bind(shardBucket, day),
    db.prepare(`INSERT INTO anonymous_weekly (site, week, kind, target_id, count) SELECT ?1, ?2, ?3, ?4, 1 WHERE changes() = 1
      ON CONFLICT (site, week, kind, target_id) DO UPDATE SET count = count + 1`).bind(site, week, kind, targetId),
  ]);
  return { admitted: admission!.meta.changes === 1 };
}

/** Delete bounded batches per hourly invocation; reserve queries for later jobs. */
export async function purgeAnonymous(db: D1Database, nowMs: number, opts: { batch?: number; maxBatches?: number } = {}): Promise<number> {
  const cutoff = weekStart(nowMs - 90 * DAY_MS);
  const batch = opts.batch ?? ANONYMOUS_PURGE_BATCH;
  const rounds = opts.maxBatches ?? 1;
  if (!Number.isInteger(batch) || batch < 1 || batch > ANONYMOUS_PURGE_BATCH || rounds !== 1) throw new RangeError("invalid purge bounds");
  const meter = meterOf(db);
  if (meter === undefined || meter.remaining() <= 14) return 0;
  const ceilingCutoff = utcDay(nowMs - DAY_MS);
  await db.prepare(`DELETE FROM anonymous_ceiling WHERE (site, day) IN
    (SELECT site, day FROM anonymous_ceiling WHERE day < ?1 LIMIT ?2)`).bind(ceilingCutoff, ANONYMOUS_CEILING_PURGE_BATCH).run();
  if (meter.remaining() <= 12) return 0;
  const row = await db.prepare("SELECT 1 FROM anonymous_weekly WHERE week < ?1 LIMIT 1").bind(cutoff).first();
  if (!row || meter.remaining() <= 12) return 0;
  const result = await db.prepare(`DELETE FROM anonymous_weekly WHERE (site, week, kind, target_id) IN
    (SELECT site, week, kind, target_id FROM anonymous_weekly WHERE week < ?1 LIMIT ?2)`).bind(cutoff, batch).run();
  return result.meta.changes;
}

// Part of #1085. An overlong URL is dropped before parsing.
export function hasAnonymousMarker(request: Request): boolean {
  if (request.url.length > 2048) return true;
  return /(?:^|&)(?:a|%61)(?:=|&|$)/i.test(new URL(request.url).search.slice(1));
}

export async function anonymousLane(request: Request, env: SitesEnv & { DB: D1Database; ANON_COUNTS?: string; CLICKS_KILL_SITES?: string; VIEWS_KILL_SITES?: string; VIEW_HASH_SECRET?: string; CLICK_LIMITER?: RateLimiter; VIEW_LIMITER?: RateLimiter }, kind: "click" | "view", target: (pathname: string) => string | null, now: number): Promise<void> {
  if (request.url.length > 2048) return;
  const url = new URL(request.url);
  if (url.search !== "?a=1") return; // CONTROL:anonymous-marker
  if (anonCountsMode(env) !== "on") return; // CONTROL:anonymous-mode
  if (url.pathname.length > 128) return;
  const id = target(url.pathname);
  if (id === null) return;
  const site = siteForRequest(loadSites(env).sites, request);
  if (site === null || (kind === "view" && site.mode !== "beacon")) return; // CONTROL:anonymous-site
  if (isSiteKilled(kind === "click" ? env.CLICKS_KILL_SITES : env.VIEWS_KILL_SITES, site.id)) return; // CONTROL:anonymous-kill-site
  const secret = secretBytes(env.VIEW_HASH_SECRET);
  const limiter = kind === "click" ? env.CLICK_LIMITER : env.VIEW_LIMITER;
  if (!secret || typeof env.VIEW_HASH_SECRET !== "string" || !limiter) return;
  const address = normalizeAddress(request.headers.get("CF-Connecting-IP")) ?? "unknown";
  const key = await limiterKey(secret, env.VIEW_HASH_SECRET, `anon-${kind}`, address);
  if (!(await limiter.limit({ key })).success) return;
  await admitAnonymous(env.DB, env, site.id, kind, id, now, ANONYMOUS_PER_SITE_HOURLY_CEILING);
}
