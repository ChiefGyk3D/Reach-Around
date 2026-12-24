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
// STORAGE (docs/design/baseline-reset-2026-12.md). The old `counters` table is split by purpose: the generic
// budgets here are `budget_use (key, period, n)`, single-use claims are `token_claim`, the per-site mint
// budget is `mint_site_hour`, and the click ceiling and page-view counters have their own tables.
//
// Every statement is a constant string with bound parameters. The key and day
// are validated here as well as by the table's CHECK constraints, so a bad
// value is a RangeError in the caller, not a database error.

import { CLAIM_INSERT, ledgerFor, mintStatements, type Ledger } from "../ledger";
export { CLAIM_INSERT } from "../ledger";

/** The largest limit any caller may pass. */
export const MAX_RESERVE_LIMIT = 100_000;
/** Counter rows (every table in COUNTER_PURGE) older than this many whole UTC days are purged. */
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
 * Take one unit from the budget `(key, day)` if it is below `limit`. Resolves
 * true when granted, false when the limit is reached (limit 0 always refuses
 * and stores no row). One statement, so concurrent callers cannot overshoot;
 * a refusal writes nothing. Throws RangeError on a bad key, day or limit and
 * lets a database error propagate (callers treat a throw as a refusal).
 */
export async function reserveBudget(db: D1Database, key: string, day: string, limit: number, ledger?: Ledger): Promise<boolean> {
  if (typeof key !== "string" || !KEY_RE.test(key)) throw new RangeError("budget key must be 1-64 of a-z 0-9 _ -");
  if (typeof day !== "string" || !DAY_RE.test(day) || !isRealUtcDate(day)) {
    throw new RangeError("budget day must be a real UTC date as YYYY-MM-DD or YYYY-MM-DDTHH");
  }
  const lim: unknown = limit;
  if (typeof lim !== "number" || !Number.isInteger(lim) || lim < 0 || lim > MAX_RESERVE_LIMIT) {
    throw new RangeError(`limit must be an integer from 0 to ${MAX_RESERVE_LIMIT}`);
  }
  return ledgerFor(db, ledger).reserveBudget(key, day, lim); // CONTROL:budget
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

/** Most rows of ONE counter table a purge run deletes; a backlog continues on the next run. */
export const COUNTER_PURGE_BATCH = 500;

/**
 * Every counter table the generic purge ages out, with its primary key and the column compared with the UTC
 * cutoff day. One purge predicate per table (a purge never reads a key's spelling to decide what a row is). The
 * statements are built here from these constants only, never from input.
 */
export const COUNTER_PURGE = [
  // YYYY-MM-DDTHH sorts after its own day and before the next. Keep the range on the key.
  { table: "budget_use", pk: "period, key", age: "period" },
  { table: "token_claim", pk: "day, kind, id", age: "day" },
  { table: "mint_site_hour", pk: "day, site, hour", age: "day" },
  { table: "view_lane", pk: "day, site, lane", age: "day" },
  { table: "click_ceiling", pk: "day, site, kind, slot", age: "day" },
  { table: "click_setup_flag", pk: "day", age: "day" },
] as const;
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
    const r = await db.prepare("DELETE FROM token_claim WHERE (day, kind, id) IN (SELECT day, kind, id FROM token_claim WHERE kind = 'jt' AND day < ?1 LIMIT ?2)")
      .bind(cutoff, batch).run();
    total += r.meta.changes;
    if (r.meta.changes < batch) break;
  }
  return total;
}

// At D+2 UTC even claims issued in the last second of D are over a day old.
// Beacon, Turnstile and proof-of-work claims all expire within an hour.
export const TOKEN_CLAIM_KEEP_DAYS = 1;
export const TOKEN_CLAIM_PURGE_BATCH = 1000;
export const TOKEN_CLAIM_PURGE_STATEMENTS_PER_QUERY = 4;
export const TOKEN_CLAIM_PURGE_MAX_QUERIES = 3;
export const TOKEN_CLAIM_PURGE_CAPACITY_PER_DAY = 24 * TOKEN_CLAIM_PURGE_BATCH * TOKEN_CLAIM_PURGE_STATEMENTS_PER_QUERY * TOKEN_CLAIM_PURGE_MAX_QUERIES;
// Budget only this share of the shared purge for mint proofs.
export const MINT_CLAIM_PURGE_CAPACITY_PER_DAY = 72_000;

/** Range over the leading day key across all kinds. Each batch costs one metered query. */
export async function purgeOldTokenClaims(
  db: D1Database,
  nowMs: number,
  batch = TOKEN_CLAIM_PURGE_BATCH,
  maxQueries = TOKEN_CLAIM_PURGE_MAX_QUERIES,
  statementsPerQuery = TOKEN_CLAIM_PURGE_STATEMENTS_PER_QUERY,
): Promise<number> {
  checkTime(nowMs);
  if (!Number.isInteger(batch) || batch < 1 || batch > TOKEN_CLAIM_PURGE_BATCH) throw new RangeError("batch out of range");
  if (!Number.isInteger(maxQueries) || maxQueries < 1 || maxQueries > TOKEN_CLAIM_PURGE_MAX_QUERIES) throw new RangeError("maxQueries out of range");
  if (!Number.isInteger(statementsPerQuery) || statementsPerQuery < 1 || statementsPerQuery > TOKEN_CLAIM_PURGE_STATEMENTS_PER_QUERY) throw new RangeError("statementsPerQuery out of range");
  const cutoff = utcDay(Math.max(0, nowMs - TOKEN_CLAIM_KEEP_DAYS * DAY_MS));
  const sql = "DELETE FROM token_claim WHERE (day, kind, id) IN (SELECT day, kind, id FROM token_claim WHERE day < ?1 ORDER BY day, kind, id LIMIT ?2)";
  let total = 0;
  for (let i = 0; i < maxQueries; i++) {
    const results = await db.batch(Array.from({ length: statementsPerQuery }, () => db.prepare(sql).bind(cutoff, batch)));
    for (const r of results) total += r.meta.changes;
    if (results.some((r) => r.meta.changes < batch)) break;
  }
  return total;
}

/**
 * Delete counter rows older than COUNTER_KEEP_DAYS UTC days (hour rows included) from every table in
 * COUNTER_PURGE, at most `batch` rows per table per call. The statements run as ONE batch, so the hourly
 * cron (src/index.ts) meters it as one query. Resolves the number of rows deleted.
 */
export async function purgeOldCounters(db: D1Database, nowMs: number, batch: number = COUNTER_PURGE_BATCH): Promise<number> {
  checkTime(nowMs);
  if (!Number.isInteger(batch) || batch < 1 || batch > COUNTER_PURGE_BATCH) throw new RangeError("batch out of range");
  const cutoff = utcDay(Math.max(0, nowMs - COUNTER_KEEP_DAYS * DAY_MS));
  const results = await db.batch(
    COUNTER_PURGE.map((t) =>
      db.prepare(`DELETE FROM ${t.table} WHERE (${t.pk}) IN (SELECT ${t.pk} FROM ${t.table} WHERE ${t.age} < ?1 LIMIT ?2)`).bind(cutoff, batch),
    ),
  );
  return results.reduce((n, r) => n + (r.meta.changes ?? 0), 0);
}

export async function claimIdentity(id: string, iat: number, prefix: "pw-" | "jt-"): Promise<{ claimKey: string; day: string }> {
  const digest = new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(id)));
  const claimKey = `${prefix}${Array.from(digest.slice(0, 20), (b) => b.toString(16).padStart(2, "0")).join("")}`;
  return { claimKey, day: utcDay(iat * 1000) };
}

/** A claim key `jt-<40 hex>` as the token_claim columns it is stored in: kind `jt`, id the 40 hex digits. */
function claimParts(claimKey: string): { kind: string; id: string } {
  return { kind: claimKey.slice(0, 2), id: claimKey.slice(3) };
}

export async function claimRow(db: D1Database, jti: string, iat: number, prefix: "pw-" | "jt-" = "pw-"): Promise<{ claimKey: string; day: string; insert: D1PreparedStatement }> {
  const { claimKey, day } = await claimIdentity(jti, iat, prefix);
  const { kind, id } = claimParts(claimKey);
  const insert = db.prepare(CLAIM_INSERT).bind(day, kind, id);
  return { claimKey, day, insert };
}

type SiteBudget = { key: string; cap: number };

function validSite(site: SiteBudget, budgetKey: string): boolean {
  return site !== null && typeof site === "object" && typeof site.key === "string" &&
    site.key !== budgetKey && /^mp-[a-z0-9][a-z0-9-]{0,19}$/.test(site.key) && Number.isSafeInteger(site.cap) && site.cap > 0;
}

/** Prepare the claim and its budget reservation for use in one batch. */
export async function claimStatements(db: D1Database, id: string, iat: number, budgetKey: string, hour: string, cap: number, prefix: "pw-" | "jt-" = "pw-", site?: SiteBudget): Promise<{ claimKey: string; day: string; statements: ReturnType<typeof mintStatements> }> {
  if (site !== undefined && !validSite(site, budgetKey)) throw new RangeError("invalid site budget");
  const { claimKey, day } = await claimIdentity(id, iat, prefix);
  return { claimKey, day, statements: mintStatements(db, { claimKey, day, budgetKey, hour, cap, site }) };
}

/** Check whether a claim row already exists. */
export async function claimSeen(db: D1Database, claimKey: string, day: string): Promise<boolean> {
  const { kind, id } = claimParts(claimKey);
  return (await db.prepare("SELECT 1 AS x FROM token_claim WHERE day = ?1 AND kind = ?2 AND id = ?3").bind(day, kind, id).first()) !== null;
}

/** Read-only pre-check; claimOnce must still atomically recheck before granting. */
export async function claimable(db: D1Database, id: string, iat: number, budgetKey: string, hour: string, cap: number, prefix: "pw-" | "jt-" = "pw-", site?: SiteBudget, ledger?: Ledger): Promise<boolean> {
  if (site !== undefined && !validSite(site, budgetKey)) return false;
  const { claimKey, day } = await claimIdentity(id, iat, prefix);
  if (await claimSeen(db, claimKey, day)) return false;
  // The object has the current counts. Its final reservation is authoritative.
  if (ledger !== undefined) return true;
  const counts = await db.prepare(`SELECT
    COALESCE((SELECT n FROM budget_use WHERE key = ?1 AND period = ?2), 0) AS account_count,
    COALESCE((SELECT n FROM mint_site_hour WHERE site = ?3 AND day = substr(?2, 1, 10) AND hour = CAST(substr(?2, 12, 2) AS INTEGER)), 0) AS site_count`)
    .bind(budgetKey, hour, site?.key.slice(3) ?? "").first<{ account_count: number; site_count: number }>();
  return counts !== null && counts.account_count < cap && (site === undefined || counts.site_count < site.cap);
}

/** Reserve a budget unit and claim an identifier once. */
export async function claimOnce(db: D1Database, id: string, iat: number, budgetKey: string, hour: string, cap: number, prefix: "pw-" | "jt-" = "pw-", site?: SiteBudget, ledger?: Ledger): Promise<boolean> {
  if (site !== undefined && !validSite(site, budgetKey)) return false;
  const { claimKey, day } = await claimIdentity(id, iat, prefix);
  if (await claimSeen(db, claimKey, day)) return false;
  return ledgerFor(db, ledger).claimMint({ claimKey, day, budgetKey, hour, cap, site });
}
