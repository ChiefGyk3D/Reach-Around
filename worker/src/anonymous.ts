// SPDX-License-Identifier: Apache-2.0
// Part of #1085. Raw aggregate rows are restricted operational data. Any report
// must apply a minimum release threshold; slice 4 will enforce it. Admission
// has at-least-once semantics. Callers must not automatically retry an
// admission whose outcome is ambiguous.
import { utcDay, weekStart } from "./kit/limits";
import { meterOf } from "./d1budget";
import { MAX_SITES, type SitesResult } from "./sites";

export const ANONYMOUS_PER_SITE_CEILING = 1000;
export const ANONYMOUS_PURGE_BATCH = 100;
export const ANONYMOUS_DAILY_WRITES = MAX_SITES * ANONYMOUS_PER_SITE_CEILING * 2 + 24 * ANONYMOUS_PURGE_BATCH;
const DAY_MS = 86_400_000;
const SITE = /^[a-z0-9][a-z0-9-]{0,19}$/;
const TARGET = /^[a-z0-9][a-z0-9-]{0,39}$/;

export async function admitAnonymous(db: D1Database, registry: SitesResult, site: string, kind: "view" | "click", targetId: string, nowMs: number, perSiteDailyCeiling: number): Promise<{ admitted: boolean }> {
  if (typeof site !== "string" || !SITE.test(site) || (kind !== "view" && kind !== "click") || typeof targetId !== "string" || !TARGET.test(targetId) || !Number.isInteger(perSiteDailyCeiling) || perSiteDailyCeiling < 0 || perSiteDailyCeiling > ANONYMOUS_PER_SITE_CEILING) return { admitted: false };
  const configured = registry.sites.find((entry) => entry.id === site);
  if (!configured || (kind === "view" ? configured.pages === "html-200" || !configured.pages.has(targetId) : !configured.linkIds.has(targetId))) return { admitted: false };
  const day = utcDay(nowMs);
  const week = weekStart(nowMs);
  const [admission] = await db.batch([
    db.prepare(`INSERT INTO counters (key, day, count) SELECT ?1, ?2, 1 WHERE ?3 > 0
      ON CONFLICT (key, day) DO UPDATE SET count = count + 1 WHERE count < ?3`).bind(`aoa-${site}`, day, perSiteDailyCeiling),
    db.prepare(`INSERT INTO anonymous_weekly (site, week, kind, target_id, count) SELECT ?1, ?2, ?3, ?4, 1 WHERE changes() = 1
      ON CONFLICT (site, week, kind, target_id) DO UPDATE SET count = count + 1`).bind(site, week, kind, targetId),
  ]);
  return { admitted: admission!.meta.changes === 1 };
}

/** Delete at most one bounded batch per hourly invocation; reserve queries for later jobs. */
export async function purgeAnonymous(db: D1Database, nowMs: number, opts: { batch?: number; maxBatches?: number; enabled?: boolean } = {}): Promise<number> {
  const cutoff = weekStart(nowMs - 90 * DAY_MS);
  const batch = opts.batch ?? ANONYMOUS_PURGE_BATCH;
  const rounds = opts.maxBatches ?? 1;
  if (!Number.isInteger(batch) || batch < 1 || batch > ANONYMOUS_PURGE_BATCH || rounds !== 1) throw new RangeError("invalid purge bounds");
  const meter = meterOf(db);
  if (meter !== undefined && meter.remaining() <= 12) return 0;
  if (opts.enabled === false) {
    const row = await db.prepare("SELECT 1 AS present FROM anonymous_weekly LIMIT 1").first();
    if (!row || (meter !== undefined && meter.remaining() <= 12)) return 0;
  }
  const result = await db.prepare(`DELETE FROM anonymous_weekly WHERE (site, week, kind, target_id) IN
    (SELECT site, week, kind, target_id FROM anonymous_weekly WHERE week < ?1 LIMIT ?2)`).bind(cutoff, batch).run();
  return result.meta.changes;
}
