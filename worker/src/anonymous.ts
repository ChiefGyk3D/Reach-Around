// SPDX-License-Identifier: Apache-2.0
// Part of #1085. The caller must pass only sites from the site registry.
import { utcDay } from "./kit/limits";
import { meterOf } from "./d1budget";
import { MAX_SITES } from "./sites";

export const ANONYMOUS_PER_SITE_CEILING = 1000;
export const ANONYMOUS_PURGE_BATCH = 500;
export const ANONYMOUS_DAILY_WRITES = MAX_SITES * ANONYMOUS_PER_SITE_CEILING * 2 + 24 * ANONYMOUS_PURGE_BATCH;
const DAY_MS = 86_400_000;
const SITE = /^[a-z0-9][a-z0-9-]{0,19}$/;
const TARGET = /^[a-z0-9][a-z0-9-]{0,39}$/;

export async function admitAnonymous(db: D1Database, site: string, kind: "view" | "click", targetId: string, nowMs: number, perSiteDailyCeiling: number): Promise<{ admitted: boolean }> {
  if (typeof site !== "string" || !SITE.test(site) || (kind !== "view" && kind !== "click") || typeof targetId !== "string" || !TARGET.test(targetId) || !Number.isInteger(perSiteDailyCeiling) || perSiteDailyCeiling < 0 || perSiteDailyCeiling > ANONYMOUS_PER_SITE_CEILING) return { admitted: false };
  const day = utcDay(nowMs);
  const [admission] = await db.batch([
    db.prepare(`INSERT INTO counters (key, day, count) SELECT ?1, ?2, 1 WHERE ?3 > 0
      ON CONFLICT (key, day) DO UPDATE SET count = count + 1 WHERE count < ?3`).bind(`aoa-${site}`, day, perSiteDailyCeiling),
    db.prepare(`INSERT INTO anonymous_daily (site, day, kind, target_id, count) SELECT ?1, ?2, ?3, ?4, 1 WHERE changes() = 1
      ON CONFLICT (site, day, kind, target_id) DO UPDATE SET count = count + 1`).bind(site, day, kind, targetId),
  ]);
  return { admitted: admission!.meta.changes === 1 };
}

/** Delete at most one bounded batch per hourly invocation; reserve queries for later jobs. */
export async function purgeAnonymous(db: D1Database, nowMs: number, opts: { batch?: number; maxBatches?: number } = {}): Promise<number> {
  const cutoff = utcDay(nowMs - 90 * DAY_MS);
  const batch = opts.batch ?? ANONYMOUS_PURGE_BATCH;
  const rounds = opts.maxBatches ?? 1;
  if (!Number.isInteger(batch) || batch < 1 || batch > ANONYMOUS_PURGE_BATCH || rounds !== 1) throw new RangeError("invalid purge bounds");
  const meter = meterOf(db);
  if (meter !== undefined && meter.remaining() <= 12) return 0;
  const result = await db.prepare(`DELETE FROM anonymous_daily WHERE (site, day, kind, target_id) IN
    (SELECT site, day, kind, target_id FROM anonymous_daily WHERE day < ?1 LIMIT ?2)`).bind(cutoff, batch).run();
  return result.meta.changes;
}
