// SPDX-License-Identifier: Apache-2.0
//
// Limits for the media kit: UTC day and hour labels, one atomic counter
// reservation, a per-client minute check, and the counter purge.
//
// COST RULE. The free plan is a hard stop: when a limit is reached the answer
// is a refusal (an outage), never a bill and never a fail-open. A reservation
// that is refused writes NOTHING: the statement is a conditional upsert whose
// update branch carries `WHERE count < limit`, so a flood over the limit costs
// reads only. Only a granted reservation writes one row.
//
// Every statement is a constant string with bound parameters. The key and day
// are validated here as well as by the table's CHECK constraints, so a bad
// value is a RangeError in the caller, not a database error.

/** The largest limit any caller may pass. */
export const MAX_RESERVE_LIMIT = 100_000;
/** Counters older than this many whole UTC days are purged. */
export const COUNTER_KEEP_DAYS = 2;

const DAY_MS = 86_400_000;
const MAX_TIME_MS = Date.UTC(9999, 11, 31, 23, 59, 59, 999);
const KEY_RE = /^[a-z0-9_-]{1,64}$/;
const DAY_RE = /^[0-9]{4}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12][0-9]|3[01])(?:T(?:[01][0-9]|2[0-3]))?$/;

/** The date part names a real calendar day (leap years included), from 1970 on. */
function isRealUtcDate(label: string): boolean {
  const y = Number(label.slice(0, 4));
  const m = Number(label.slice(5, 7));
  const d = Number(label.slice(8, 10));
  if (y < 1970) return false;
  const t = new Date(Date.UTC(y, m - 1, d));
  return t.getUTCFullYear() === y && t.getUTCMonth() === m - 1 && t.getUTCDate() === d;
}

function checkTime(nowMs: unknown): asserts nowMs is number {
  if (typeof nowMs !== "number" || !Number.isFinite(nowMs) || nowMs < 0 || nowMs > MAX_TIME_MS) {
    throw new RangeError("time must be a finite number of milliseconds since 1970 and before year 10000");
  }
}

/** Monday UTC date containing the given instant. */
export function weekStart(nowMs: number): string {
  checkTime(nowMs);
  const date = new Date(nowMs);
  const daysSinceMonday = (date.getUTCDay() + 6) % 7;
  date.setUTCHours(0, 0, 0, 0);
  date.setUTCDate(date.getUTCDate() - daysSinceMonday);
  return date.toISOString().slice(0, 10);
}

/** `YYYY-MM-DD` in UTC. */
export function utcDay(nowMs: number): string {
  checkTime(nowMs);
  return new Date(nowMs).toISOString().slice(0, 10);
}

/** `YYYY-MM-DDTHH` in UTC. */
export function utcHour(nowMs: number): string {
  checkTime(nowMs);
  return new Date(nowMs).toISOString().slice(0, 13);
}

/**
 * Take one unit from the counter `(key, day)` if it is below `limit`. Resolves
 * true when granted, false when the limit is reached (limit 0 always refuses
 * and stores no row). One statement, so concurrent callers cannot overshoot;
 * a refusal writes nothing. Throws RangeError on a bad key, day or limit and
 * lets a database error propagate (callers treat a throw as a refusal).
 */
export async function reserveBudget(db: D1Database, key: string, day: string, limit: number): Promise<boolean> {
  if (typeof key !== "string" || !KEY_RE.test(key)) throw new RangeError("budget key must be 1-64 of a-z 0-9 _ -");
  if (typeof day !== "string" || !DAY_RE.test(day) || !isRealUtcDate(day)) {
    throw new RangeError("budget day must be a real UTC date as YYYY-MM-DD or YYYY-MM-DDTHH");
  }
  const lim: unknown = limit;
  if (typeof lim !== "number" || !Number.isInteger(lim) || lim < 0 || lim > MAX_RESERVE_LIMIT) {
    throw new RangeError(`limit must be an integer from 0 to ${MAX_RESERVE_LIMIT}`);
  }
  const r = await db
    .prepare(
      `INSERT INTO counters (key, day, count) SELECT ?1, ?2, 1 WHERE ?3 > 0
       ON CONFLICT (key, day) DO UPDATE SET count = count + 1 WHERE count < ?3`, // CONTROL:budget
    )
    .bind(key, day, lim)
    .run();
  return r.meta.changes === 1;
}

/** Minimal shape of a Workers Rate Limiting binding. */
export interface MinuteLimiter {
  limit(options: { key: string }): Promise<{ success: boolean }>;
}

/**
 * Per-client burst check. `key` is an already-derived limiter key (never a raw
 * address; see ratekey.ts). A missing or empty key, a throw, or any verdict
 * other than `success: true` refuses.
 */
export async function checkIpMinute(limiter: MinuteLimiter, key: string | null): Promise<boolean> {
  if (typeof key !== "string" || key === "") return false; // CONTROL:ip-minute
  try {
    const v = await limiter.limit({ key });
    return v?.success === true;
  } catch {
    return false;
  }
}

/** Most counter rows one purge run deletes (one metered query); a backlog continues on the next run. */
export const COUNTER_PURGE_BATCH = 500;

export const CLAIM_PURGE_PREFIX = "jt-";
// A claim must outlive BEACON_TTL_SECONDS plus clock skew (about 16 minutes).
// Day D becomes deletable at D+2 00:00; its latest token verifies until D+1 00:15.
export const CLAIM_KEEP_DAYS = 1;
export const CLAIM_PURGE_BATCH = 1000;
export const CLAIM_PURGE_MAX_QUERIES = 2;
export const CLAIM_PURGE_CAPACITY_PER_DAY = 24 * CLAIM_PURGE_BATCH * CLAIM_PURGE_MAX_QUERIES;

/** Delete expired claim rows in bounded queries; database errors propagate. */
export async function purgeOldClaims(db: D1Database, nowMs: number, batch: number = CLAIM_PURGE_BATCH, maxQueries: number = CLAIM_PURGE_MAX_QUERIES): Promise<number> {
  checkTime(nowMs);
  if (!Number.isInteger(batch) || batch < 1 || batch > CLAIM_PURGE_BATCH) throw new RangeError("batch out of range");
  if (!Number.isInteger(maxQueries) || maxQueries < 1 || maxQueries > CLAIM_PURGE_MAX_QUERIES) throw new RangeError("maxQueries out of range");
  const cutoff = utcDay(Math.max(0, nowMs - CLAIM_KEEP_DAYS * DAY_MS));
  let total = 0;
  for (let i = 0; i < maxQueries; i++) {
    const r = await db.prepare("DELETE FROM counters WHERE (key, day) IN (SELECT key, day FROM counters WHERE key >= 'jt-' AND key < 'jt.' AND length(day) = 10 AND day < ?1 LIMIT ?2)")
      .bind(cutoff, batch).run();
    total += r.meta.changes;
    if (r.meta.changes < batch) break;
  }
  return total;
}

/**
 * Delete counters older than COUNTER_KEEP_DAYS UTC days (hour rows included), at most `batch` rows
 * per call. The hourly cron calls it once (src/index.ts), as one metered query.
 */
export async function purgeOldCounters(db: D1Database, nowMs: number, batch: number = COUNTER_PURGE_BATCH): Promise<number> {
  checkTime(nowMs);
  if (!Number.isInteger(batch) || batch < 1 || batch > COUNTER_PURGE_BATCH) throw new RangeError("batch out of range");
  const cutoff = utcDay(Math.max(0, nowMs - COUNTER_KEEP_DAYS * DAY_MS));
  const r = await db
    .prepare(
      "DELETE FROM counters WHERE (key, day) IN (SELECT key, day FROM counters WHERE substr(day, 1, 10) < ?1 LIMIT ?2) RETURNING key",
    )
    .bind(cutoff, batch)
    .all();
  return r.results.length;
}

async function claimIdentity(id: string, iat: number, prefix: "pw-" | "jt-"): Promise<{ claimKey: string; day: string }> {
  const digest = new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(id)));
  const claimKey = `${prefix}${Array.from(digest.slice(0, 20), (b) => b.toString(16).padStart(2, "0")).join("")}`;
  return { claimKey, day: utcDay(iat * 1000) };
}

export async function claimRow(db: D1Database, jti: string, iat: number, prefix: "pw-" | "jt-" = "pw-"): Promise<{ claimKey: string; day: string; insert: D1PreparedStatement }> {
  const { claimKey, day } = await claimIdentity(jti, iat, prefix);
  const insert = db.prepare("INSERT INTO counters (key,day,count) SELECT ?1,?2,1 WHERE changes()=1 ON CONFLICT (key,day) DO NOTHING").bind(claimKey, day);
  return { claimKey, day, insert };
}

type SiteBudget = { key: string; cap: number };

function validSite(site: SiteBudget, budgetKey: string): boolean {
  return site !== null && typeof site === "object" && typeof site.key === "string" &&
    site.key !== budgetKey && /^mp-[a-z0-9][a-z0-9-]{0,19}$/.test(site.key) && Number.isSafeInteger(site.cap) && site.cap > 0;
}

/** Prepare the claim and its budget reservation for use in one batch. */
export async function claimStatements(db: D1Database, id: string, iat: number, budgetKey: string, hour: string, cap: number, prefix: "pw-" | "jt-" = "pw-", site?: SiteBudget): Promise<{ claimKey: string; day: string; statements: [D1PreparedStatement, D1PreparedStatement] | [D1PreparedStatement, D1PreparedStatement, D1PreparedStatement] }> {
  if (site !== undefined && !validSite(site, budgetKey)) throw new RangeError("invalid site budget");
  const { claimKey, day } = await claimIdentity(id, iat, prefix);
  if (site !== undefined) {
    const statements: [D1PreparedStatement, D1PreparedStatement, D1PreparedStatement] = [
      db.prepare(`INSERT INTO counters (key, day, count) SELECT ?1, ?2, 1
        WHERE COALESCE((SELECT count FROM counters WHERE key = ?3 AND day = ?4), 0) < ?5
        AND COALESCE((SELECT count FROM counters WHERE key = ?6 AND day = ?4), 0) < ?7
        ON CONFLICT (key, day) DO NOTHING`).bind(claimKey, day, budgetKey, hour, cap, site.key, site.cap),
      db.prepare(`INSERT INTO counters (key, day, count) SELECT ?1, ?2, 1 WHERE changes() = 1
        ON CONFLICT (key, day) DO UPDATE SET count = count + 1`).bind(site.key, hour),
      db.prepare(`INSERT INTO counters (key, day, count) SELECT ?1, ?2, 1 WHERE changes() = 1
        ON CONFLICT (key, day) DO UPDATE SET count = count + 1`).bind(budgetKey, hour),
    ];
    return { claimKey, day, statements };
  }
  const statements: [D1PreparedStatement, D1PreparedStatement] = [
    db.prepare(`INSERT INTO counters (key, day, count) SELECT ?1, ?2, 1
      WHERE COALESCE((SELECT count FROM counters WHERE key = ?3 AND day = ?4), 0) < ?5
      ON CONFLICT (key, day) DO NOTHING`).bind(claimKey, day, budgetKey, hour, cap),
    db.prepare(`INSERT INTO counters (key, day, count) SELECT ?1, ?2, 1 WHERE changes() = 1
      ON CONFLICT (key, day) DO UPDATE SET count = count + 1`).bind(budgetKey, hour),
  ];
  return { claimKey, day, statements };
}

/** Check whether a claim row already exists. */
export async function claimSeen(db: D1Database, claimKey: string, day: string): Promise<boolean> {
  return (await db.prepare("SELECT 1 AS x FROM counters WHERE key = ?1 AND day = ?2").bind(claimKey, day).first()) !== null;
}

/** Read-only pre-check; claimOnce must still atomically recheck before granting. */
export async function claimable(db: D1Database, id: string, iat: number, budgetKey: string, hour: string, cap: number, prefix: "pw-" | "jt-" = "pw-", site?: SiteBudget): Promise<boolean> {
  if (site !== undefined && !validSite(site, budgetKey)) return false;
  const { claimKey, day } = await claimIdentity(id, iat, prefix);
  if (await claimSeen(db, claimKey, day)) return false;
  const counts = await db.prepare(`SELECT
    COALESCE((SELECT count FROM counters WHERE key = ?1 AND day = ?2), 0) AS account_count,
    COALESCE((SELECT count FROM counters WHERE key = ?3 AND day = ?2), 0) AS site_count`)
    .bind(budgetKey, hour, site?.key ?? budgetKey).first<{ account_count: number; site_count: number }>();
  return counts !== null && counts.account_count < cap && (site === undefined || counts.site_count < site.cap);
}

/** Claim an identifier and reserve one budget unit atomically. */
export async function claimOnce(db: D1Database, id: string, iat: number, budgetKey: string, hour: string, cap: number, prefix: "pw-" | "jt-" = "pw-", site?: SiteBudget): Promise<boolean> {
  if (site !== undefined && !validSite(site, budgetKey)) return false;
  const { claimKey, day, statements } = await claimStatements(db, id, iat, budgetKey, hour, cap, prefix, site);
  if (await claimSeen(db, claimKey, day)) return false;
  const [claim] = await db.batch(statements);
  return claim?.meta?.changes === 1;
}
