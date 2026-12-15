// SPDX-License-Identifier: Apache-2.0
//
// Daily rollup of page views (Plan 4 Task A5).
//
// For every UTC day that is closed (plus a grace period) and still has raw
// rows in view_events and no row in view_rollup_log, this job aggregates the
// day into the three marginal tables of migration 0006 and writes the day's
// view_rollup_log row.
//
//   view_daily      page x source x country x bot class        (open: capped)
//   view_dim_daily  ONE dimension at a time: browser, os, device, lang, vp,
//                   net, reason, each with the bot class
//   view_geo_daily  country / region / city x bot class         (never joined
//                   to browser, system or language)
//
// What is never aggregated: the address, the user agent, any referrer URL,
// the browser major number (a version number is a fingerprint bit), and the
// visitor hash (it is in a different table and has no column to join on).
// `uniques` is the sum of the raw `first` flags, which the view route set
// from the daily hash at write time; no hash is needed here.
//
// WHERE THE WORK HAPPENS. Ranking, top-N and every fold (small cells, hard
// row caps, UTM allowlist, geography level) run in SQL, in D1, with window
// functions. The Worker receives only the capped output rows (at most
// ROW_CAP_* per table, a few hundred in total) and does no sorting or
// grouping of raw-sized data. This matters because a Free Worker has 10 ms of
// CPU per cron invocation. Cloudflare documents that waiting on database
// queries does not count as CPU time, but also that D1 query execution and
// result serialization run within the Workers CPU and memory limits, so this
// design only keeps the Worker's own work small and does not claim D1 work is
// free. CPU cannot be measured in the test environment; see docs/deploy.md.
//
// Hostile or damaged raw rows must not fail a day: `uniques` counts only rows
// whose `first` is exactly 1 (a stored 1000000, -1 or text counts as 0), and
// bot_class / src_kind are closed sets enforced by CHECK constraints.
//
// Small cells (label suppression, NOT k-anonymity): every cell under MIN_CELL
// views (default 3) in a day folds into the 'other' value of its dimension
// (view_daily: source first, then country to 'ZZ'); geography folds city ->
// region -> country under max(5, MIN_CELL). Totals never change.
//
// QUERY BUDGET. Everything here goes through a metered database
// (src/d1budget.ts): a Free Worker may make 50 D1 queries per invocation and
// a db.batch() counts as ONE. A day therefore costs exactly 2 queries: one
// read batch (lease renewal, count, core, seven dimensions, geography) and one
// write batch that holds every delete, insert and the checkpoint. The write
// batch is a transaction, so a day is either completely written and sealed or
// not written at all; no stage marker is needed. Each day checks the budget
// before it starts, and the input size too (ROLLUP_MAX_ROWS_PER_DAY): what is
// left over waits for the next invocation.
//
// LEASE. A run takes a lease in view_meta ('rollup_lease' = token:expiry,
// 10 minutes) with an atomic upsert that only replaces an expired lease, and
// renews it in each day's read batch. Every write in the day's batch is
// guarded by "the lease token is mine AND its expiry has not passed" (a bound
// now, not SQL time) and by the day's state, so an overlapping run, or a run
// whose lease expired, writes nothing.
//
// GRACE AND LATE ROWS (full re-roll). A day is not rolled until now >= day end
// + GRACE (default 2 hours, ceiling 12). The log row records max_id, the
// highest raw id the aggregates count. A raw row of a sealed day with a larger
// id is a LATE row. Folding is not additive (a 3-view cell plus one late view,
// top-N order, caps), so late rows are never added as a delta: the whole day is
// RE-ROLLED from all its raw rows, and the day's aggregate rows and log row are
// replaced in one transaction (max_id advances, `rerolls` counts). Re-rolling
// is only safe while every originally counted raw row still exists; if the
// purge already took some (the day is older than the keep window), the late
// rows are DROPPED instead: max_id advances so they are not found again and
// they are counted in rollup_late_dropped, never in the aggregates.
//
// State is explicit: no log row = FRESH; a log row with raw rows above its
// max_id = RE-ROLL. Nothing keys off max_id being zero.
//
// RE-ROLL CLOSED (migration 0018). A day is re-rolled for a late row only while it is
// open: until its end + ROLLUP_GRACE_HOURS + 48 hours (SEAL_WINDOW_MS), and only while
// the log row's reroll_closed is 0. A dropped late batch, or a late row after the
// window, sets reroll_closed = 1 in the same statement that advances max_id, so no
// later batch can make the day look safe to re-roll over aggregates that are right.
// The hour table is written from the same rows as the daily tables (id <= max_id of
// the read), so a row that arrives between the read and the seal is in neither.
//
// SITES. Everything here is per (site, day) (docs/analytics-design.md 3.6): a day
// sealed for one site never seals it for another, each site has its own log row,
// checkpoint, max_id and re-roll counter, a late row re-rolls only its own
// (site, day), and a site's options (geo level, UTM allowlist, MIN_CELL) come
// from its entry in SITES with the global variables as the fallback. Sites that
// are in the data but not in the config (retired, or a broken SITES) are rolled
// with the global options, so a config mistake never freezes the rollup.
// The heartbeat keys that name a site are rolled_through:<site> and
// rollup_failed_day:<site>.
//
// Heartbeat (view_meta, no free text): rollup_last_ok (ms, success only),
// rollup_days, rollup_rows, rollup_late_rows (late rows re-rolled),
// rollup_late_dropped, rollup_reduced_days, rollup_err (closed class),
// rollup_failed_day:<site> (first failed day), rolled_through:<site> (last final day).

import { missingViewHours, missingViewHourSql } from "./viewcoverage";
import { BudgetExceeded, QueryMeter, meterOf, meteredDb, queryBudget } from "./d1budget";
import { configErrText, loadSites, type Site, type SitesEnv } from "./sites";

export const ROW_CAP_CORE = 500;
export const ROW_CAP_GEO = 300;
const CORE_RESERVE = 40;
const GEO_RESERVE = 8;
/** Days rolled per run at most; the query budget and the input size usually stop a run earlier. */
export const MAX_DAYS_PER_RUN = 14;
export const DEFAULT_TOP_SOURCES = 50;
export const REDUCED_TOP_SOURCES = 10;
export const DEFAULT_MIN_CELL = 3;
export const MAX_MIN_CELL = 50;
export const DEFAULT_GRACE_HOURS = 2;
export const MAX_GRACE_HOURS = 12;
/** A sealed day may be re-rolled for a late row until its end + ROLLUP_GRACE_HOURS + this window (owner decision, #759). */
export const SEAL_WINDOW_MS = 48 * 3_600_000;
export const DEFAULT_MAX_ROWS_PER_DAY = 3000;
export const MAX_MAX_ROWS_PER_DAY = 20000;
/** Input rows one invocation may roll in total, as a multiple of the per-day size. */
const INVOCATION_ROWS_FACTOR = 4;
export const LEASE_MS = 600_000;
const MAX_UTM_ALLOW = 40;
/** Values kept per dimension (ranked across all bot classes); the rest become 'other'. Closed enums fit entirely. */
export const DIM_TOP: Record<string, number> = {
  browser: 12,
  lang: 10,
  os: 10,
  device: 6,
  vp: 6,
  net: 10,
  reason: 20,
};
/**
 * The real maximum of view_dim_daily rows per day. It is not a cut-off applied
 * afterwards: it follows from DIM_TOP. Per bot class (4) every dimension keeps
 * at most its top values plus one 'other' row, so 4 x (74 + 7) = 324.
 */
export const ROW_CAP_DIM = 4 * (Object.values(DIM_TOP).reduce((a, b) => a + b, 0) + Object.keys(DIM_TOP).length);
/** A city or region with fewer views than this in a day folds upward (raised by MIN_CELL if larger). */
const MIN_GEO_VIEWS = 5;
const ROWS_PER_INSERT = 9; // 10 columns x 9 rows + 5 guard values = 95 bound parameters, under D1's 100
const DAY_MS = 86_400_000;
const HOUR_MS = 3_600_000;
/** Queries a day needs: one read batch and one write batch. */
const QUERIES_PER_DAY = 2;
/** Queries kept back for the final heartbeat batch. */
const RESERVE = 1;

export const ERROR_CLASSES = ["none", "mismatch", "db"] as const;
export type RollupError = (typeof ERROR_CLASSES)[number];

export interface RollupEnv extends SitesEnv {
  DB: D1Database;
  GEO_LEVEL?: string;
  TOP_SOURCES?: string;
  MIN_CELL?: string;
  ROLLUP_GRACE_HOURS?: string;
  ROLLUP_MAX_ROWS_PER_DAY?: string;
  UTM_ALLOWLIST?: string;
  QUERY_BUDGET?: string;
}

export interface RollupResult {
  days: number;
  rows: number;
  late: number;
  /** True when another run holds the lease and this one did nothing. */
  skipped?: boolean;
}

type Core = {
  page: string;
  src_kind: string;
  src: string;
  country: string;
  bot_class: string;
  views: number;
  uniques: number;
};
type Dim = { dim: string; value: string; bot_class: string; views: number; uniques: number };
type Geo = { country: string; region: string; city: string; bot_class: string; views: number; uniques: number };
type Hour = { hour: number; bot_class: string; views: number };

function utcDate(ms: number): string {
  return new Date(ms).toISOString().slice(0, 10);
}

function dayStartMs(day: string): number {
  return Date.parse(`${day}T00:00:00Z`);
}

function geoLevel(raw: string | undefined): "country" | "region" | "city" {
  const v = (raw ?? "").toLowerCase();
  return v === "country" || v === "city" ? v : "region"; // default region (#778): city only when configured
}

function topSources(raw: string | undefined): number {
  if (typeof raw !== "string" || !/^\d{1,4}$/.test(raw)) return DEFAULT_TOP_SOURCES;
  const n = Number(raw);
  return n >= 1 ? n : DEFAULT_TOP_SOURCES;
}

export function minCell(raw: string | undefined): number {
  if (typeof raw !== "string" || !/^\d{1,3}$/.test(raw)) return DEFAULT_MIN_CELL;
  const n = Number(raw);
  if (n < 1) return DEFAULT_MIN_CELL;
  return Math.min(n, MAX_MIN_CELL);
}

export function graceMs(raw: string | undefined): number {
  if (typeof raw !== "string" || !/^\d{1,3}$/.test(raw)) return DEFAULT_GRACE_HOURS * HOUR_MS;
  return Math.min(Number(raw), MAX_GRACE_HOURS) * HOUR_MS;
}

export function maxRowsPerDay(raw: string | undefined): number {
  if (typeof raw !== "string" || !/^\d{1,6}$/.test(raw)) return DEFAULT_MAX_ROWS_PER_DAY;
  const n = Number(raw);
  if (n < 1) return DEFAULT_MAX_ROWS_PER_DAY;
  return Math.min(n, MAX_MAX_ROWS_PER_DAY);
}

/** UTM_ALLOWLIST: comma-separated lower-case labels; returns null when unset or empty. */
export function utmAllowlist(raw: string | undefined): string[] | null {
  if (typeof raw !== "string") return null;
  const items = raw
    .split(",")
    .map((s) => s.trim().toLowerCase())
    .filter((s) => /^[a-z0-9-]{1,30}$/.test(s));
  return items.length === 0 ? null : [...new Set(items)].slice(0, MAX_UTM_ALLOW);
}

interface DayPlan {
  core: Core[];
  dim: Dim[];
  geo: Geo[];
  hours: Hour[];
  raw: number;
  views: number;
  uniques: number;
  /** Highest raw id in the day. */
  maxId: number;
  /** Raw rows of the day with id <= the logged max_id (re-roll only). */
  oldCount: number;
  reduced: boolean;
}

const DIM_COLUMNS = Object.keys(DIM_TOP);

class RollupMismatch extends Error {
  constructor() {
    super("mismatch");
  }
}
class LeaseLost extends Error {
  constructor() {
    super("lease lost");
  }
}

interface Work {
  site: string;
  day: string;
  /** Raw rows of the day (all ids). */
  n: number;
  /** Fresh day (no log row) or a re-roll of a sealed day that got late rows. */
  mode: "fresh" | "reroll";
  /** For a re-roll: the logged max_id and raw_views. */
  oldMax: number;
  oldViews: number;
  /** The log row says this day is never re-rolled again (a late row is only dropped). */
  closed: boolean;
}

interface Lease {
  token: string;
  /** Wall clock for guards: the run's start plus real elapsed time. */
  clock: () => number;
}

const SITE_KEY = /^[a-z0-9][a-z0-9-]{0,19}$/;
const tokenMatch = "substr(value, 1, instr(value, ':') - 1) = ?";
const expiryOk = "CAST(substr(value, instr(value, ':') + 1) AS INTEGER) >= ?";
/** The lease is mine and has not expired (needs the bound token and now). */
const LEASE_OK = `EXISTS (SELECT 1 FROM view_meta WHERE key = 'rollup_lease' AND ${tokenMatch} AND ${expiryOk})`;

/** SQL for one dimension: top-N per dimension, then small cells to 'other', all in D1. */
function dimSql(col: string, top: number): string {
  return (
    "WITH g AS (SELECT bot_class, " + col + " AS value, COUNT(*) AS v, SUM(CASE WHEN first = 1 THEN 1 ELSE 0 END) AS u FROM view_events " +
    "WHERE site = ?4 AND ts >= ?1 AND ts < ?2 GROUP BY bot_class, " + col + "), " +
    "r AS (SELECT value, ROW_NUMBER() OVER (ORDER BY SUM(v) DESC, value ASC) AS rn FROM g GROUP BY value), " +
    "t AS (SELECT g.bot_class AS bot_class, CASE WHEN r.rn <= " + top + " THEN g.value ELSE 'other' END AS value, g.v AS v, g.u AS u " +
    "FROM g JOIN r ON r.value = g.value), " +
    "m AS (SELECT bot_class, value, SUM(v) AS v, SUM(u) AS u FROM t GROUP BY bot_class, value) " +
    // CONTROL:small-count-fold
    "SELECT '" + col + "' AS dim, CASE WHEN v < ?3 AND value <> 'other' THEN 'other' ELSE value END AS value, bot_class, " +
    "SUM(v) AS views, SUM(u) AS uniques FROM m GROUP BY 2, bot_class"
  );
}

/** SQL for the core table; ?5 is the site; the UTM allowlist (when set) binds ?10 and up. */
function coreSql(allowN: number): string {
  const allow = Array.from({ length: allowN }, (_, i) => `?${10 + i}`).join(",");
  const sk = allowN > 0 ? `CASE WHEN src_kind = 'u' AND src NOT IN (${allow}) THEN 'o' ELSE src_kind END` : "src_kind";
  const sv = allowN > 0 ? `CASE WHEN src_kind = 'u' AND src NOT IN (${allow}) THEN 'other' ELSE src END` : "src";
  return (
    `WITH g AS (SELECT page, ${sk} AS src_kind, ${sv} AS src, country, bot_class, COUNT(*) AS v, SUM(CASE WHEN first = 1 THEN 1 ELSE 0 END) AS u ` +
    "FROM view_events WHERE site = ?5 AND ts >= ?1 AND ts < ?2 GROUP BY 1, 2, 3, country, bot_class), " +
    "r AS (SELECT src_kind, src, ROW_NUMBER() OVER (ORDER BY SUM(v) DESC, src_kind ASC, src ASC) AS rn FROM g " +
    "WHERE src_kind IN ('r','u') GROUP BY src_kind, src), " +
    "a AS (SELECT g.page AS page, CASE WHEN r.rn > ?4 THEN 'o' ELSE g.src_kind END AS src_kind, " +
    "CASE WHEN r.rn > ?4 THEN 'other' ELSE g.src END AS src, g.country AS country, g.bot_class AS bot_class, g.v AS v, g.u AS u " +
    "FROM g LEFT JOIN r ON r.src_kind = g.src_kind AND r.src = g.src), " +
    "am AS (SELECT page, src_kind, src, country, bot_class, SUM(v) AS v, SUM(u) AS u FROM a GROUP BY 1, 2, 3, 4, 5), " +
    // CONTROL:small-count-fold  a small source cell loses its label first, then its country.
    "b1 AS (SELECT page, CASE WHEN v < ?3 AND src_kind IN ('r','u') THEN 'o' ELSE src_kind END AS src_kind, " +
    "CASE WHEN v < ?3 AND src_kind IN ('r','u') THEN 'other' ELSE src END AS src, country, bot_class, v, u FROM am), " +
    "b1m AS (SELECT page, src_kind, src, country, bot_class, SUM(v) AS v, SUM(u) AS u FROM b1 GROUP BY 1, 2, 3, 4, 5), " +
    "b2 AS (SELECT page, src_kind, src, CASE WHEN v < ?3 AND country <> 'ZZ' THEN 'ZZ' ELSE country END AS country, bot_class, v, u FROM b1m), " +
    "b2m AS (SELECT page, src_kind, src, country, bot_class, SUM(v) AS v, SUM(u) AS u FROM b2 GROUP BY 1, 2, 3, 4, 5), " +
    "k AS (SELECT page, src_kind, src, country, bot_class, v, u, " +
    "ROW_NUMBER() OVER (ORDER BY v DESC, page, src_kind, src, country, bot_class) AS rn, (SELECT COUNT(*) FROM b2m) AS total FROM b2m) " +
    // The overflow rows lose their page too, so they collapse to one row per bot class and the cap is hard.
    `SELECT CASE WHEN total > ${ROW_CAP_CORE} AND rn > ${ROW_CAP_CORE - CORE_RESERVE} THEN 'other' ELSE page END AS page, ` +
    `CASE WHEN total > ${ROW_CAP_CORE} AND rn > ${ROW_CAP_CORE - CORE_RESERVE} THEN 'o' ELSE src_kind END AS src_kind, ` +
    `CASE WHEN total > ${ROW_CAP_CORE} AND rn > ${ROW_CAP_CORE - CORE_RESERVE} THEN 'other' ELSE src END AS src, ` +
    `CASE WHEN total > ${ROW_CAP_CORE} AND rn > ${ROW_CAP_CORE - CORE_RESERVE} THEN 'ZZ' ELSE country END AS country, bot_class, ` +
    "SUM(v) AS views, SUM(u) AS uniques FROM k GROUP BY 1, 2, 3, 4, 5"
  );
}

/**
 * SQL for geography at a level; ?3 is the site, ?4 the UTC day (for the city counters), ?5 the floor:
 * city under ?5 folds to region, region under ?5 to country. Raw rows never hold a city (#778), so at level
 * city the city rows come from view_city_daily and are taken OUT of their region's raw count. A (country,
 * region, bot class) whose city counters exceed its raw count (a raw row purged first) is left uncut: the
 * counters are ignored there, never subtracted below zero.
 */
function geoSql(level: "country" | "region" | "city"): string {
  const region = level === "country" ? "''" : "region";
  const rg =
    `rg AS (SELECT country, ${region} AS region, bot_class, COUNT(*) AS v, SUM(CASE WHEN first = 1 THEN 1 ELSE 0 END) AS u ` +
    "FROM view_events WHERE site = ?3 AND ts >= ?1 AND ts < ?2 GROUP BY country, 2, bot_class), ";
  const g =
    level === "city"
      ? rg +
        "cg AS (SELECT country, region, bot_class, SUM(views) AS cv, SUM(uniques) AS cu FROM view_city_daily " +
        "WHERE site = ?3 AND day = ?4 GROUP BY country, region, bot_class), " +
        "ok AS (SELECT rg.country, rg.region, rg.bot_class, cg.cv, cg.cu FROM rg JOIN cg ON cg.country = rg.country " +
        "AND cg.region = rg.region AND cg.bot_class = rg.bot_class WHERE cg.cv <= rg.v AND cg.cu <= rg.u), " +
        "g AS (SELECT rg.country, rg.region, '' AS city, rg.bot_class, rg.v - COALESCE(ok.cv, 0) AS v, rg.u - COALESCE(ok.cu, 0) AS u " +
        "FROM rg LEFT JOIN ok ON ok.country = rg.country AND ok.region = rg.region AND ok.bot_class = rg.bot_class " +
        "WHERE rg.v - COALESCE(ok.cv, 0) > 0 " +
        "UNION ALL SELECT c.country, c.region, c.city, c.bot_class, c.views, c.uniques FROM view_city_daily c " +
        "WHERE c.site = ?3 AND c.day = ?4 AND EXISTS (SELECT 1 FROM ok WHERE ok.country = c.country AND ok.region = c.region AND ok.bot_class = c.bot_class)), "
      : rg + "g AS (SELECT country, region, '' AS city, bot_class, v, u FROM rg), ";
  return (
    `WITH ${g}` +
    // CONTROL:small-count-fold
    "f1 AS (SELECT country, region, CASE WHEN city <> '' AND v < ?5 THEN '' ELSE city END AS city, bot_class, SUM(v) AS v, SUM(u) AS u " +
    "FROM g GROUP BY country, region, 3, bot_class), " +
    "f2 AS (SELECT country, CASE WHEN city = '' AND region <> '' AND v < ?5 THEN '' ELSE region END AS region, city, bot_class, " +
    "SUM(v) AS v, SUM(u) AS u FROM f1 GROUP BY country, 2, city, bot_class), " +
    "k AS (SELECT country, region, city, bot_class, v, u, ROW_NUMBER() OVER (ORDER BY v DESC, country, region, city, bot_class) AS rn, " +
    "(SELECT COUNT(*) FROM f2) AS total FROM f2) " +
    `SELECT CASE WHEN total > ${ROW_CAP_GEO} AND rn > ${ROW_CAP_GEO - GEO_RESERVE} THEN 'ZZ' ELSE country END AS country, ` +
    `CASE WHEN total > ${ROW_CAP_GEO} AND rn > ${ROW_CAP_GEO - GEO_RESERVE} THEN '' ELSE region END AS region, ` +
    `CASE WHEN total > ${ROW_CAP_GEO} AND rn > ${ROW_CAP_GEO - GEO_RESERVE} THEN '' ELSE city END AS city, bot_class, ` +
    "SUM(v) AS views, SUM(u) AS uniques FROM k GROUP BY 1, 2, 3, 4"
  );
}

/**
 * ONE read batch (one query) for a day: renew the lease, then count, core, the
 * seven dimensions, geography and hour buckets of ALL the day's raw rows. Ranking and folding
 * happen in D1; this function only checks that the capped output adds up.
 */
/** The options of one site: its own entry in SITES, else the global variables. */
interface Opts {
  geo: "country" | "region" | "city";
  min: number;
  allow: string[];
}
/** Never a valid label (labels are [a-z0-9-]), so it matches nothing. */
const NO_LABEL = "!";

/**
 * The labels kept as themselves in the aggregates: the utm list (the site's
 * own, else the global one unless the site declares sources) plus the site's `s` sources. A site that lists
 * sources therefore folds every other utm label to "other" too.
 */
export function allowFor(env: Pick<RollupEnv, "UTM_ALLOWLIST">, site: Site | undefined): string[] {
  // Fail closed: the site's config is gone (removed, or SITES unusable), so we
  // cannot know whether its events were stored under a closed list. Never fall
  // back to the global list; fold every utm label to "other".
  if (site === undefined) return [NO_LABEL];
  // A site that declares sources (even an empty list) never inherits the global list.
  const utm =
    site?.utmAllowlist !== undefined
      ? site.utmAllowlist
      : site?.sources !== undefined
        ? []
        : (utmAllowlist(env.UTM_ALLOWLIST) ?? []);
  if (site?.sources === undefined) return utm;
  const all = [...new Set([...utm, ...site.sources])];
  // A site that lists sources, even an empty list, is closed: an empty filter
  // would mean "no filter", so use one entry no stored label can equal.
  return all.length > 0 ? all : [NO_LABEL];
}

function optsFor(env: RollupEnv, site: Site | undefined): Opts {
  return {
    geo: geoLevel(site?.geo ?? env.GEO_LEVEL),
    min: site?.minCell !== undefined ? site.minCell : minCell(env.MIN_CELL),
    allow: allowFor(env, site),
  };
}

async function aggregateDay(env: RollupEnv, db: D1Database, w: Work, lease: Lease, meter: QueryMeter, o: Opts): Promise<DayPlan> {
  // The discovery count is only a first guess: rows can arrive before the read.
  // The read batch recounts, and if the recount puts the day on the other side
  // of ROLLUP_MAX_ROWS_PER_DAY the read is repeated once in the right mode.
  const limit = maxRowsPerDay(env.ROLLUP_MAX_ROWS_PER_DAY);
  let reduced = w.n > limit;
  for (let attempt = 0; ; attempt++) {
    const plan = await readDay(env, db, w, lease, reduced, o);
    const should = plan.raw > limit;
    if (should === reduced || attempt === 1) return plan;
    reduced = should;
    if (meter.remaining() < QUERIES_PER_DAY + RESERVE) throw new BudgetExceeded();
  }
}

async function readDay(env: RollupEnv, db: D1Database, w: Work, lease: Lease, reduced: boolean, o: Opts): Promise<DayPlan> {
  const lo = dayStartMs(w.day);
  const hi = lo + DAY_MS;
  const level = reduced ? "country" : o.geo;
  const top = reduced ? Math.min(REDUCED_TOP_SOURCES, topSources(env.TOP_SOURCES)) : topSources(env.TOP_SOURCES);
  const min = o.min;
  const allow = o.allow;
  const now = lease.clock();
  const geoMin = Math.max(MIN_GEO_VIEWS, min);
  const coreArgs = allow.length > 0 ? [lo, hi, min, top, w.site, 0, 0, 0, 0, ...allow] : [lo, hi, min, top, w.site];
  const res = await db.batch([
    db
      .prepare(
        "UPDATE view_meta SET value = ? WHERE key = 'rollup_lease' AND " +
          `${tokenMatch} AND ${expiryOk}`,
      )
      .bind(`${lease.token}:${now + LEASE_MS}`, lease.token, now),
    db
      .prepare(
        "SELECT COUNT(*) AS n, COALESCE(MAX(id), 0) AS max_id, COALESCE(SUM(CASE WHEN id <= ?3 THEN 1 ELSE 0 END), 0) AS old_n " +
          "FROM view_events WHERE site = ?4 AND ts >= ?1 AND ts < ?2",
      )
      .bind(lo, hi, w.oldMax, w.site),
    db.prepare(coreSql(allow.length)).bind(...coreArgs),
    ...DIM_COLUMNS.map((c) => db.prepare(dimSql(c, DIM_TOP[c] as number)).bind(lo, hi, min, w.site)),
    db.prepare(geoSql(level)).bind(lo, hi, w.site, w.day, geoMin),
    db
      .prepare(
        "SELECT CAST(strftime('%H', ts / 1000, 'unixepoch') AS INTEGER) AS hour, bot_class, COUNT(*) AS views " +
          "FROM view_events WHERE site = ?1 AND ts >= ?2 AND ts < ?3 GROUP BY 1, bot_class",
      )
      .bind(w.site, lo, hi),
  ]);
  if ((res[0]?.meta?.changes ?? 0) !== 1) throw new LeaseLost();
  const head = (res[1]?.results ?? [])[0] as { n: number; max_id: number; old_n: number } | undefined;
  const rawCount = head?.n ?? 0;
  const core = (res[2]?.results ?? []) as Core[];
  const dim: Dim[] = [];
  for (let i = 0; i < DIM_COLUMNS.length; i++) dim.push(...((res[3 + i]?.results ?? []) as Dim[]));
  const geo = (res[3 + DIM_COLUMNS.length]?.results ?? []) as Geo[];
  const hours = (res[4 + DIM_COLUMNS.length]?.results ?? []) as Hour[];

  const sum = (rows: Array<{ views: number; uniques: number }>) =>
    rows.reduce((a, r) => [a[0] + r.views, a[1] + r.uniques], [0, 0]);
  const [vc, uc] = sum(core);
  const [vg, ug] = sum(geo);
  // Every raw row must appear exactly once in each table.
  const dimOk = DIM_COLUMNS.every((c) => sum(dim.filter((r) => r.dim === c))[0] === rawCount);
  if (vc !== rawCount || vg !== rawCount || !dimOk || uc !== ug) throw new RollupMismatch();
  return { core, dim, geo, hours, raw: rawCount, views: vc, uniques: uc, maxId: head?.max_id ?? 0, oldCount: head?.old_n ?? 0, reduced };
}

/** The lease is mine and live, and the day is in the state this run read. */
interface Guard {
  sql: string;
  args: Array<string | number>;
}

function guardFor(lease: Lease, w: Work, now: number): Guard {
  return w.mode === "fresh"
    ? { sql: `${LEASE_OK} AND NOT EXISTS (SELECT 1 FROM view_rollup_log WHERE site = ? AND day = ?)`, args: [lease.token, now, w.site, w.day] }
    : {
        sql: `${LEASE_OK} AND EXISTS (SELECT 1 FROM view_rollup_log WHERE site = ? AND day = ? AND max_id = ?)`,
        args: [lease.token, now, w.site, w.day, w.oldMax],
      };
}

function insertStatements(
  db: D1Database,
  table: string,
  cols: string[],
  rows: Array<Array<string | number>>,
  guard: Guard,
): D1PreparedStatement[] {
  const out: D1PreparedStatement[] = [];
  for (let i = 0; i < rows.length; i += ROWS_PER_INSERT) {
    const chunk = rows.slice(i, i + ROWS_PER_INSERT);
    const ph = `(${cols.map(() => "?").join(",")})`;
    const sel = cols.map((_, k) => `column${k + 1}`).join(",");
    out.push(
      db
        .prepare(`INSERT INTO ${table} (${cols.join(",")}) SELECT ${sel} FROM (VALUES ${chunk.map(() => ph).join(",")}) WHERE ${guard.sql}`)
        .bind(...chunk.flat(), ...guard.args),
    );
  }
  return out;
}

/**
 * One transaction: for a fresh day, delete any leftovers, insert the
 * aggregates and the log row; for a re-roll, replace the day's aggregates and
 * update the log row; every statement guarded by the lease and the day's state.
 * `drop` skips the aggregates and only advances max_id (late rows that cannot
 * be re-rolled because the purge already took part of the day).
 */
async function writeDay(db: D1Database, w: Work, p: DayPlan, nowMs: number, lease: Lease, drop: boolean): Promise<number> {
  // ONE clock reading for every guard and the checkpoint of this batch: the
  // statements must all pass or all fail the lease-expiry test together, never
  // insert rows and then fail the checkpoint because time moved in between.
  const leaseNow = lease.clock();
  const guard = guardFor(lease, w, leaseNow);
  const stmts: D1PreparedStatement[] = [];
  if (!drop) {
    for (const t of ["view_daily", "view_dim_daily", "view_geo_daily"]) {
      stmts.push(db.prepare(`DELETE FROM ${t} WHERE site = ? AND day = ? AND ${guard.sql}`).bind(w.site, w.day, ...guard.args));
    }
    stmts.push(
      db
        .prepare(`DELETE FROM view_hour_daily WHERE site = ?1 AND day = ?2 AND clicks = 0 AND ${guard.sql}`)
        .bind(w.site, w.day, ...guard.args),
      db
        .prepare(`UPDATE view_hour_daily SET views = 0 WHERE site = ?1 AND day = ?2 AND ${guard.sql}`)
        .bind(w.site, w.day, ...guard.args),
      db
        .prepare(
          "INSERT INTO view_hour_daily (site, day, hour, bot_class, views, clicks) " +
            "SELECT ?1, ?2, CAST(strftime('%H', ts / 1000, 'unixepoch') AS INTEGER), bot_class, COUNT(*), 0 " +
            `FROM view_events WHERE site = ?1 AND ts >= ?3 AND ts < ?4 AND id <= ?5 AND ${guard.sql} GROUP BY 3, bot_class ` +
            "ON CONFLICT(site, day, hour, bot_class) DO UPDATE SET views = excluded.views",
        )
        .bind(w.site, w.day, dayStartMs(w.day), dayStartMs(w.day) + DAY_MS, p.maxId, ...guard.args),
      db
        .prepare(`DELETE FROM view_hour_daily WHERE site = ?1 AND day = ?2 AND views = 0 AND clicks = 0 AND ${guard.sql}`)
        .bind(w.site, w.day, ...guard.args),
    );
    stmts.push(
      ...insertStatements(
        db,
        "view_daily",
        ["site", "day", "page", "src_kind", "src", "country", "bot_class", "views", "uniques"],
        p.core.map((r) => [w.site, w.day, r.page, r.src_kind, r.src, r.country, r.bot_class, r.views, r.uniques]),
        guard,
      ),
      ...insertStatements(
        db,
        "view_dim_daily",
        ["site", "day", "dim", "value", "bot_class", "views", "uniques"],
        p.dim.map((r) => [w.site, w.day, r.dim, r.value, r.bot_class, r.views, r.uniques]),
        guard,
      ),
      ...insertStatements(
        db,
        "view_geo_daily",
        ["site", "day", "country", "region", "city", "bot_class", "views", "uniques"],
        p.geo.map((r) => [w.site, w.day, r.country, r.region, r.city, r.bot_class, r.views, r.uniques]),
        guard,
      ),
    );
  }
  // CONTROL:rollup-seal  the checkpoint is the last statement of the same transaction.
  if (w.mode === "fresh") {
    stmts.push(
      db
        .prepare(
          "INSERT INTO view_rollup_log (site, day, raw_views, views, uniques, rows_core, rows_dim, rows_geo, rolled_at, max_id, rerolls) " +
            `SELECT ?,?,?,?,?,?,?,?,?,?,0 WHERE ${guard.sql}`,
        )
        .bind(w.site, w.day, p.raw, p.views, p.uniques, p.core.length, p.dim.length, p.geo.length, nowMs, p.maxId, ...guard.args),
    );
  } else if (drop) {
    stmts.push(
      db
        .prepare(`UPDATE view_rollup_log SET max_id = ?, rolled_at = ?, reroll_closed = 1 WHERE site = ? AND day = ? AND max_id = ? AND ${LEASE_OK}`)
        .bind(p.maxId, nowMs, w.site, w.day, w.oldMax, lease.token, leaseNow),
    );
  } else {
    stmts.push(
      db
        .prepare(
          "UPDATE view_rollup_log SET raw_views = ?, views = ?, uniques = ?, rows_core = ?, rows_dim = ?, rows_geo = ?, " +
            `rolled_at = ?, max_id = ?, rerolls = rerolls + 1 WHERE site = ? AND day = ? AND max_id = ? AND ${LEASE_OK}`,
        )
        .bind(p.raw, p.views, p.uniques, p.core.length, p.dim.length, p.geo.length, nowMs, p.maxId, w.site, w.day, w.oldMax, lease.token, leaseNow),
    );
  }
  if (stmts.length > 2000) throw new RangeError("a day must fit one batch"); // caps keep it near 100
  const res = await db.batch(stmts);
  const sealed = res[res.length - 1]?.meta?.changes ?? 0;
  if (sealed !== 1) throw new LeaseLost();
  return drop ? 1 : p.core.length + p.dim.length + p.geo.length + p.hours.length + 1;
}

function heartbeatStatements(
  db: D1Database,
  entries: Record<string, string>,
  token: string | null,
  clearFailed: boolean,
  configErr: string,
) {
  const keys = Object.keys(entries);
  const stmts = [
    db
      .prepare(
        `INSERT INTO view_meta (key, value) VALUES ${keys.map(() => "(?,?)").join(",")} ` +
          "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
      )
      .bind(...keys.flatMap((k) => [k, entries[k] as string])),
  ];
  // The site config's closed-code summary rides in this batch (no extra query);
  // codes only, never text from the config.
  stmts.push(
    configErr === ""
      ? db.prepare("DELETE FROM view_meta WHERE key = 'config_err'")
      : db
          .prepare("INSERT INTO view_meta (key, value) VALUES ('config_err', ?1) ON CONFLICT(key) DO UPDATE SET value = excluded.value")
          .bind(configErr),
  );
  if (clearFailed) {
    stmts.push(db.prepare("DELETE FROM view_meta WHERE key LIKE 'rollup_failed_day:%' OR key = 'rollup_failed_day'"));
  }
  if (token !== null) {
    stmts.push(db.prepare(`DELETE FROM view_meta WHERE key = 'rollup_lease' AND ${tokenMatch}`).bind(token));
  }
  return stmts;
}

/**
 * Roll every closed UTC day (strictly before today, after the grace period)
 * that has raw rows and no log row, and re-roll sealed days that got late rows.
 * Records the heartbeat and rethrows a failure after recording its class.
 * Never makes more D1 queries than the invocation budget, and never takes on
 * more input rows than the per-invocation row budget.
 */
export async function rollupClosedDays(env: RollupEnv, nowMs: number): Promise<RollupResult> {
  if (!Number.isFinite(nowMs)) throw new RangeError("nowMs must be a finite number");
  const outer = meterOf(env.DB);
  const meter = outer ? outer : new QueryMeter(queryBudget(env.QUERY_BUDGET));
  const db = outer ? env.DB : meteredDb(env.DB, meter);
  const t0 = Date.now();
  const clock = () => nowMs + (Date.now() - t0);
  const eligibleEnd = nowMs - graceMs(env.ROLLUP_GRACE_HOURS);
  const todayStart = dayStartMs(utcDate(eligibleEnd));
  const rowBudget = maxRowsPerDay(env.ROLLUP_MAX_ROWS_PER_DAY) * INVOCATION_ROWS_FACTOR;
  let days = 0;
  let rows = 0;
  let late = 0;
  let dropped = 0;
  let reducedDays = 0;
  let inputRows = 0;
  let failure: unknown = null;
  let errClass: RollupError = "none";
  // Per site: the first failed day and the last good day of this run.
  const failedDay = new Map<string, string>();
  const lastGood = new Map<string, string>();
  let complete = false;
  let lost = false;
  let work: Work[] = [];

  // One read batch (one query): days to roll, and sealed days that got late rows.
  try {
    const found = await db.batch([
      db
        .prepare(
          "SELECT e.site AS s, strftime('%Y-%m-%d', e.ts / 1000, 'unixepoch') AS d, COUNT(*) AS n FROM view_events e WHERE e.ts < ?1 " +
            "AND NOT EXISTS (SELECT 1 FROM view_rollup_log l WHERE l.site = e.site AND l.day = strftime('%Y-%m-%d', e.ts / 1000, 'unixepoch')) " +
            "GROUP BY 1, 2 ORDER BY 2, 1 LIMIT ?2",
        )
        .bind(todayStart, MAX_DAYS_PER_RUN + 1),
      db
        .prepare(
          "SELECT l.site AS s, l.day AS d, l.max_id AS m, l.raw_views AS rv, l.reroll_closed AS cl, " +
            "(SELECT COUNT(*) FROM view_events x WHERE x.site = l.site AND x.ts >= (strftime('%s', l.day) * 1000) AND x.ts < (strftime('%s', l.day) * 1000 + 86400000)) AS n " +
            "FROM view_rollup_log l WHERE EXISTS (SELECT 1 FROM view_events e WHERE e.site = l.site AND e.ts >= (strftime('%s', l.day) * 1000) " +
            "AND e.ts < (strftime('%s', l.day) * 1000 + 86400000) AND e.id > l.max_id) ORDER BY l.day, l.site LIMIT ?1",
        )
        .bind(MAX_DAYS_PER_RUN),
      // Recheck before a fresh seal can hide a loss since the health tick.
      // The counters live for 48 hours, so at most two closed dates can contribute.
      missingViewHours(db, { day: utcDate(todayStart - 2 * DAY_MS), hour: 0 }, { day: utcDate(todayStart - DAY_MS), hour: 23 }),
    ]);
    // Persist gaps before any seal. If this batch fails, discovery can retry
    // while the day is still unsealed. Keep quota and kill-switch letters.
    const gaps = (found[2]?.results ?? []) as Array<{ day: string; hour: number }>;
    if (gaps.length > 0) {
      await db.batch(gaps.map(({ day, hour }) =>
        db.prepare(
          "UPDATE analytics_coverage SET hours = substr(hours, 1, ?2) || '-' || substr(hours, ?2 + 2) " +
            "WHERE day = ?1 AND substr(hours, ?2 + 1, 1) = 'o' AND " + missingViewHourSql,
        ).bind(day, hour),
      ));
    }
    const fresh: Work[] = ((found[0]?.results ?? []) as Array<{ s: string; d: string; n: number }>).map((r) => ({
      site: r.s,
      day: r.d,
      n: r.n,
      mode: "fresh",
      oldMax: 0,
      oldViews: 0,
      closed: false,
    }));
    const redo: Work[] = ((found[1]?.results ?? []) as Array<{ s: string; d: string; m: number; rv: number; cl: number; n: number }>).map((r) => ({
      site: r.s,
      day: r.d,
      n: r.n,
      mode: "reroll",
      oldMax: r.m,
      oldViews: r.rv,
      closed: r.cl === 1,
    }));
    const all = [...redo, ...fresh.slice(0, MAX_DAYS_PER_RUN)];
    work = all.slice(0, MAX_DAYS_PER_RUN);
    complete = fresh.length <= MAX_DAYS_PER_RUN && redo.length < MAX_DAYS_PER_RUN && all.length <= MAX_DAYS_PER_RUN;
  } catch (e) {
    failure = e;
    errClass = "db";
  }

  const sitesResult = loadSites(env);
  const configured = sitesResult.sites;
  const bySite = new Map<string, Site>(configured.map((x) => [x.id, x]));
  let lease: Lease | null = null;
  let skipped = false;
  if (failure === null && work.length > 0) {
    const token = crypto.randomUUID();
    try {
      const acq = await db
        .prepare(
          "INSERT INTO view_meta (key, value) VALUES ('rollup_lease', ?1) ON CONFLICT(key) DO UPDATE SET value = excluded.value " +
            "WHERE CAST(substr(value, instr(value, ':') + 1) AS INTEGER) < ?2",
        )
        .bind(`${token}:${nowMs + LEASE_MS}`, nowMs)
        .run();
      if (acq.meta.changes === 1) lease = { token, clock };
      else skipped = true;
    } catch (e) {
      failure = e;
      errClass = "db";
    }
  }
  if (skipped) return { days: 0, rows: 0, late: 0, skipped: true };

  if (lease !== null) {
    for (const w of work) {
      if (meter.remaining() < QUERIES_PER_DAY + RESERVE) {
        complete = false;
        break;
      }
      // The input-size budget: never start a day that would push this
      // invocation past it (an oversized first day still runs alone, reduced).
      if (inputRows > 0 && inputRows + w.n > rowBudget) {
        complete = false;
        break;
      }
      try {
        const plan = await aggregateDay(env, db, w, lease, meter, optsFor(env, bySite.get(w.site)));
        // The read batch recounted the day: budget on that count, not on the
        // pre-lease discovery count, which rows arriving in between can outgrow.
        if (inputRows > 0 && inputRows + plan.raw > rowBudget) {
          complete = false;
          break;
        }
        inputRows += plan.raw;
        if (w.mode === "reroll") {
          const lateRows = plan.raw - plan.oldCount;
          if (lateRows <= 0) continue;
          // Re-roll only while the day is open (never closed by an earlier drop, still inside the
          // seal window) and every originally counted raw row still exists.
          const open = !w.closed && nowMs < dayStartMs(w.day) + DAY_MS + graceMs(env.ROLLUP_GRACE_HOURS) + SEAL_WINDOW_MS;
          const safe = open && plan.oldCount === w.oldViews;
          rows += await writeDay(db, w, plan, nowMs, lease, !safe);
          if (safe) {
            late += lateRows;
            if (plan.reduced) reducedDays += 1;
          } else {
            dropped += lateRows;
          }
        } else {
          rows += await writeDay(db, w, plan, nowMs, lease, false);
          days += 1;
          if (plan.reduced) reducedDays += 1;
          if (!failedDay.has(w.site)) lastGood.set(w.site, w.day);
        }
      } catch (e) {
        if (e instanceof LeaseLost) {
          // Another run owns this work now, or the lease ran out, or the day
          // changed under us. Stop, but go through the cleanup below: the
          // token-guarded release is safe if the lease is no longer ours.
          lost = true;
          complete = false;
          break;
        }
        if (e instanceof BudgetExceeded) {
          complete = false;
          break;
        }
        failure ??= e;
        if (!failedDay.has(w.site)) {
          failedDay.set(w.site, w.day);
          errClass = e instanceof RollupMismatch ? "mismatch" : "db";
        }
      }
    }
  }

  if (lost && lease !== null) {
    // The heartbeat belongs to whoever owns the work now. Only release a lease
    // that is still ours (token-guarded, so a no-op if someone else holds it).
    try {
      await db.prepare(`DELETE FROM view_meta WHERE key = 'rollup_lease' AND ${tokenMatch}`).bind(lease.token).run();
    } catch (e) {
      failure ??= e;
    }
    if (failure !== null) throw failure;
    return { days, rows, late };
  }

  const entries: Record<string, string> = {
    rollup_days: String(days),
    rollup_rows: String(rows),
    rollup_late_rows: String(late),
    rollup_late_dropped: String(dropped),
    rollup_reduced_days: String(reducedDays),
    rollup_err: errClass,
  };
  // Per-site checkpoints. A site name from the data is used in a key only if it
  // is a valid slug (the Worker wrote it from the config, but the key is built
  // from stored text, so check anyway).
  const finalDay = utcDate(todayStart - DAY_MS);
  const names = new Set<string>([...configured.map((x) => x.id), ...work.map((x) => x.site)]);
  for (const name of names) {
    if (!SITE_KEY.test(name)) continue;
    const through = failure === null && complete ? finalDay : (lastGood.get(name) ?? "");
    if (through !== "") entries[`rolled_through:${name}`] = through;
    const failed = failedDay.get(name);
    if (failed !== undefined) entries[`rollup_failed_day:${name}`] = failed;
  }
  if (failure === null) entries.rollup_last_ok = String(Math.floor(nowMs));
  try {
    await db.batch(heartbeatStatements(db, entries, lease?.token ?? null, failure === null, configErrText(sitesResult.errors)));
  } catch (e) {
    failure ??= e;
  }
  if (failure !== null) throw failure;
  return { days, rows, late };
}
