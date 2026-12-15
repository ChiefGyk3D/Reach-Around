// SPDX-License-Identifier: Apache-2.0
//
// Analytics health (issues #401, #402). One bounded step in the hourly cron that
//
//   1. records collection COVERAGE for the hour that just ended
//      (analytics_coverage, migration 0014), so a missing stretch is a gap with
//      a reason and never a zero, and
//   2. when the owner turned the `analytics_health` alert on, compares a few
//      counters with fixed limits and tells the owner once when a condition
//      starts and once when it clears.
//
// CONDITIONS (closed set, types.ts HEALTH_CONDITIONS):
//   rollup_overdue     rollup_last_ok (the heartbeat) is older than 3 hours
//   rollup_stale       a site's rolled_through checkpoint is more than 2 UTC days behind
//   zero_views         no human view counted in the last 24 hours on a site that had
//                      views in the 24 hours before, and the kill switch is off
//   view_budget_hit    the account hourly view budget was reached in the last 3 hours
//   alert_budget_near  today's alert budget is at least 80 percent used
//   click_ceiling_reached  a click was refused today, or a site's click write charge (cw-<site>) leaves
//                      no room for another click (clickceiling.ts); the count is the dropped clicks
//                      today (cd-<site>, saturates at its cap: "at least")
//   click_setup_invalid    clicks were refused today because the hashing key, the click ceiling or the lane
//                      switch is missing or unusable (the `cs-bad` flag, clickceiling.ts); no count
//
// RULES.
// - Reads counters, heartbeat and health state, the coverage schema and rollup seals.
//   For the hour that just ended, the gap probe checks whether raw view_events
//   rows exist per site and returns only the UTC day and hour key. A candidate
//   gap is checked again in the write. No click events or leads are read.
// - Content-free: an alert names a condition word and at most one count. No
//   site id, page, link, URL or label.
// - UTC days and hours only.
// - Quiet: nothing is sent unless alerts are configured, the event is enabled,
//   and a condition changes state. A state is remembered in view_meta
//   (`health:<condition>`) ONLY after at least one channel took the message, so a
//   message nobody received is tried again next hour (bounded by the shared
//   dedup, per-minute and daily alert budgets).
// - Bounded: at most MAX_DELIVERIES_PER_TICK channel deliveries (a message goes to every channel), and every query goes through
//   the invocation's meter (two queries when idle, one more per state change
//   plus what the dispatcher uses). Out of budget means the step stops.
// - Fail closed: nothing here throws into the cron. An alert failure never
//   blocks collection, the rollup or the purges.
// - A condition whose input cannot be read or parsed is unknown and changes no state.

import { alertStatus as sharedStatus, notifyOwner, parseAlertsConfig } from "./alerts";
import { buildChannels } from "./alerts/dispatcher";
import { QueryMeter, meterOf, meteredDb } from "./d1budget";
import { logEvent } from "./kit/log";
import type { AlertEvent, AlertStatus, AlertsEnv, DispatchDeps, NotifyReceipt } from "./alerts";
import { siteKey, windowStart } from "./alerts/quota";
import { missingViewHours, missingViewHourSql } from "./viewcoverage";
import { hourParts } from "./viewretention";
import { DEFAULT_ACCOUNT_HUMAN_PER_HOUR, MAX_VIEWS_PER_HOUR, positiveInt } from "./pvlimits";
import { loadKitLimits } from "./kit/budgets";
import { CHANNEL_IDS, HEALTH_CONDITIONS, type ChannelId, type HealthCondition } from "./alerts/types";
import { CLICK_ADMIT_CEILING, clickLimits, clickWriteCost, parseClickCeiling, siteShare } from "./clickceiling";
import { killedSites, killSwitch, loadSites } from "./sites";

export const HOUR_MS = 3_600_000;
export const DAY_MS = 86_400_000;
export const ROLLUP_OVERDUE_MS = 3 * HOUR_MS;
/** A checkpoint older than this many UTC days before today is stale (2 is normal just after midnight). */
export const STALE_DAYS = 2;
export const VIEW_BUDGET_WINDOW_HOURS = 3;
export const ALERT_BUDGET_NEAR_PERCENT = 80;
/** An active zero_views with no counters left is kept this long, then cleared. */
/** A message that some channel never took is retried for this long, then given up on. */
export const RETRY_MAX_AGE_MS = DAY_MS;
export const ZERO_VIEWS_MAX_AGE_MS = 7 * DAY_MS;
/** Channel deliveries (one per channel per message) one cron run may attempt. */
export const MAX_DELIVERIES_PER_TICK = 3;
export const COVERAGE_KEEP_DAYS = 400;
/** Metered D1 queries the cron sets aside for this step, and the smallest QUERY_BUDGET that runs it. */
export const HEALTH_QUERIES = 8;
export const HEALTH_MIN_BUDGET = 12;

export interface HealthEnv extends AlertsEnv {
  VIEWS_KILL?: string;
  VIEWS_KILL_SITES?: string;
  SITES?: string;
  ACCOUNT_VIEWS_PER_HOUR?: string;
  /** The daily click write ceiling (clickceiling.ts); read here for the "no room left" test. */
  CLICK_DAILY_WRITE_CEILING?: string;
}

export interface HealthDeps {
  /** Test seam: a dispatcher instance. Defaults to the shared one. */
  dispatcher?: { notify(env: AlertsEnv, event: AlertEvent, deps?: DispatchDeps): Promise<NotifyReceipt>; status(): AlertStatus };
  fetchFn?: typeof fetch;
}

export interface HealthResult {
  /** The coverage letter written for the hour that ended, or "" when the write failed. */
  coverage: "o" | "k" | "p" | "q" | "-" | "";
  /** Current account-wide verified human and bot counts, absent if the read failed. */
  verifiedViews?: number;
  verifiedNonHumanViews?: number;
  /** Conditions found active (unknown ones are left out). */
  active: HealthCondition[];
  /** Messages a channel took (firing or cleared). */
  notified: number;
  /** Set to a fixed word when the step runs in degraded mode (no coverage, no alerts). */
  degraded?: "coverage_schema";
}

function utcDate(ms: number): string {
  return new Date(ms).toISOString().slice(0, 10);
}

const EMPTY_DAY = "-".repeat(24);

/**
 * The remembered state of one condition (view_meta `health:<condition>`):
 * `<since ms>:<phase>:<channels>`, phase `firing` or `clearing`, channels the comma list of channels that
 * have taken the CURRENT message. A bare number is the first format (all channels took it).
 */
export interface HealthState {
  since: number;
  phase: "firing" | "clearing";
  taken: Set<ChannelId>;
  /** True for the bare-number first format: every channel is read as having taken it. */
  legacy: boolean;
}

export function parseHealthState(raw: string | undefined): HealthState | null {
  if (raw === undefined) return null;
  if (/^\d{1,15}$/.test(raw)) return { since: Number(raw), phase: "firing", taken: new Set(), legacy: true };
  const m = /^(\d{1,15}):(firing|clearing):([a-z,]{0,40})$/.exec(raw);
  if (m === null) return null;
  const taken = new Set<ChannelId>();
  for (const c of m[3]!.split(",")) if ((CHANNEL_IDS as readonly string[]).includes(c)) taken.add(c as ChannelId);
  return { since: Number(m[1]), phase: m[2] as "firing" | "clearing", taken, legacy: false };
}

function stateValue(since: number, phase: "firing" | "clearing", taken: ReadonlySet<ChannelId>): string {
  return `${Math.floor(since)}:${phase}:${[...taken].sort().join(",")}`;
}

interface Inputs {
  meta: Map<string, string>;
  /** hour number -> accepted human views, account-wide, from view_budget_all (class pv) */
  views: Map<number, number>;
  /** site id -> hour number -> accepted human views, from view_budget (class pv) */
  siteViews: Map<string, Map<number, number>>;
  verifiedViews?: number;
  verifiedNonHumanViews?: number;
  alertToday: number;
  /** Today's click ceiling counters: total dropped (click_ceiling kind drop) and the largest charged (kind day) of any site. Counts only, no site. */
  clickDropped: number;
  clickChargedMax: number;
  /** True when today's `click_setup_flag` row is set: clicks were refused for a missing or unusable setting. */
  clickSetupBad: boolean;
  /** False when analytics_coverage is not the table the baseline migration creates. */
  schemaOk: boolean;
  missingViews?: boolean;
}

/** What the table definition must contain (the baseline migration): strict, keyed by day, 24 closed letters. */
const SCHEMA_MARKS = ["STRICT", "WITHOUT ROWID", "length(hours) = 24", "[^okpq-]", "GLOB '[0-9]"];

/** The hour number of a (day, hour of the day) pair; NaN when the day is not a date. */
function hourNumber(day: string, hour: number): number {
  return Date.parse(`${day}T00:00:00Z`) / HOUR_MS + hour;
}

/** One metered read batch. Throws on a database error (the caller treats that as "unknown"). */
async function readInputs(db: D1Database, env: HealthEnv, hour: number, nowMs: number): Promise<Inputs> {
  const lo = hourParts(hour - 47);
  const hi = hourParts(hour);
  const cur = hourParts(hour);
  const ended = hourParts(hour - 1);
  const res = await db.batch([
    db
      .prepare(
        "SELECT key, value FROM view_meta WHERE key IN ('rollup_last_ok', 'rollup_err') " +
          "OR key GLOB 'rolled_through:*' OR key GLOB 'health:*' LIMIT 64",
      ),
    db
      .prepare(
        "SELECT site, day, hour, n FROM view_budget WHERE cls = 'pv' AND (day, hour) >= (?1, ?2) AND (day, hour) <= (?3, ?4) LIMIT 600",
      )
      .bind(lo.day, lo.hour, hi.day, hi.hour),
    db
      .prepare(
        "SELECT day, hour, n FROM view_budget_all WHERE cls = 'pv' AND (day, hour) >= (?1, ?2) AND (day, hour) <= (?3, ?4) LIMIT 100",
      )
      .bind(lo.day, lo.hour, hi.day, hi.hour),
    db
      .prepare(
        "SELECT n FROM alert_quota WHERE host = ?1 AND channel = 'all' AND scope = 'day' AND window_start = ?2",
      )
      .bind(siteKey(env.SITE_HOST), windowStart("day", nowMs)),
    db.prepare("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'analytics_coverage'"),
    // Read only. Today's click ceiling counters (clickceiling.ts); one batch unit, no write.
    db
      .prepare("SELECT kind, n FROM click_ceiling WHERE day = ?1 AND kind IN ('day', 'drop') LIMIT 32")
      .bind(utcDate(nowMs)),
    db.prepare("SELECT n FROM click_setup_flag WHERE day = ?1").bind(utcDate(nowMs)),
    db
      .prepare("SELECT cls, n FROM view_budget_all WHERE day = ?1 AND hour = ?2 AND cls IN ('pvv', 'pvvbot')")
      .bind(cur.day, cur.hour),
    missingViewHours(db, ended, ended),
  ]);
  const ddl = String(((res[4]?.results ?? [])[0] as { sql?: string } | undefined)?.sql ?? "");
  const schemaOk = SCHEMA_MARKS.every((m) => ddl.includes(m));
  const meta = new Map<string, string>();
  for (const r of (res[0]?.results ?? []) as Array<{ key: string; value: string }>) {
    if (typeof r.key === "string" && typeof r.value === "string") meta.set(r.key, r.value);
  }
  const views = new Map<number, number>();
  const siteViews = new Map<string, Map<number, number>>();
  for (const r of (res[1]?.results ?? []) as Array<{ site: string; day: string; hour: number; n: number }>) {
    const at = hourNumber(String(r.day), Number(r.hour));
    if (!Number.isInteger(at) || !Number.isInteger(r.n) || r.n < 0 || typeof r.site !== "string") continue;
    const per = siteViews.get(r.site) ?? new Map<number, number>();
    per.set(at, r.n);
    siteViews.set(r.site, per);
  }
  for (const r of (res[2]?.results ?? []) as Array<{ day: string; hour: number; n: number }>) {
    const at = hourNumber(String(r.day), Number(r.hour));
    if (!Number.isInteger(at) || !Number.isInteger(r.n) || r.n < 0) continue;
    views.set(at, r.n);
  }
  const row = (res[3]?.results ?? [])[0] as { n?: number } | undefined;
  const alertToday = typeof row?.n === "number" && Number.isInteger(row.n) && row.n >= 0 ? row.n : 0;
  let clickDropped = 0;
  let clickChargedMax = 0;
  for (const r of (res[5]?.results ?? []) as Array<{ kind: string; n: number }>) {
    const n = r.n;
    if (typeof r.kind !== "string" || !Number.isInteger(n) || n < 0) continue;
    if (r.kind === "drop") clickDropped += n;
    else if (r.kind === "day") clickChargedMax = Math.max(clickChargedMax, n);
  }
  const flag = (res[6]?.results ?? [])[0] as { n?: number } | undefined;
  const clickSetupBad = typeof flag?.n === "number" && Number.isInteger(flag.n) && flag.n > 0;
  let verifiedViews = 0;
  let verifiedNonHumanViews = 0;
  for (const r of (res[7]?.results ?? []) as Array<{ cls: string; n: number }>) {
    const n = r.n;
    if (!Number.isSafeInteger(n) || n < 0) continue;
    if (r.cls === "pvv") verifiedViews = n;
    else if (r.cls === "pvvbot") verifiedNonHumanViews = n;
  }
  const missingViews = (res[8]?.results ?? []).length > 0;
  return { meta, views, siteViews, missingViews, verifiedViews, verifiedNonHumanViews, alertToday, clickDropped, clickChargedMax, clickSetupBad, schemaOk };
}

interface Verdict {
  active: boolean;
  count: number;
}

/** Pure: each condition is active, inactive or unknown (absent). */
export function evaluate(
  inp: Inputs,
  nowMs: number,
  opts: { killed: boolean; killedSites?: ReadonlySet<string>; accountLimit: number; alertBudget: number; clickSites?: number; clickCeiling?: number },
): Map<HealthCondition, Verdict> {
  const out = new Map<HealthCondition, Verdict>();
  const hour = Math.floor(nowMs / HOUR_MS);

  // rollup_overdue: a missing heartbeat is unknown (a fresh install), a malformed one is unknown.
  const lastOkRaw = inp.meta.get("rollup_last_ok");
  if (lastOkRaw !== undefined && /^\d{1,15}$/.test(lastOkRaw)) {
    const age = nowMs - Number(lastOkRaw);
    out.set("rollup_overdue", { active: age > ROLLUP_OVERDUE_MS, count: Math.max(0, Math.floor(age / HOUR_MS)) });
  }

  // rollup_stale: any site's checkpoint more than STALE_DAYS UTC days before today.
  let worst = -1;
  let seen = false;
  const today = Date.parse(`${utcDate(nowMs)}T00:00:00Z`);
  for (const [k, v] of inp.meta) {
    if (!k.startsWith("rolled_through:") || !/^\d{4}-\d{2}-\d{2}$/.test(v)) continue;
    const t = Date.parse(`${v}T00:00:00Z`);
    if (!Number.isFinite(t)) continue;
    seen = true;
    worst = Math.max(worst, Math.round((today - t) / DAY_MS));
  }
  if (seen) out.set("rollup_stale", { active: worst > STALE_DAYS, count: Math.max(0, worst) });

  // zero_views, per site: a site that had views in the 24 hours before and none in the last 24 is quiet,
  // unless its route is switched off (VIEWS_KILL, or its id in VIEWS_KILL_SITES). The alert names no site.
  // No counters at all in the window (the 48 hour purge, or a new database) is NO DATA: it neither raises
  // the alert nor clears an active one, until ZERO_VIEWS_MAX_AGE_MS has passed since it started.
  const killedSites = opts.killedSites ?? new Set<string>();
  const windows = [...inp.siteViews.entries()].map(([site, per]) => {
    let recent = 0;
    let before = 0;
    for (const [h, n] of per) {
      if (h > hour - 24 && h <= hour) recent += n;
      else if (h > hour - 48 && h <= hour - 24) before += n;
    }
    return { site, recent, before };
  });
  const quiet = windows.some((w) => !opts.killed && !killedSites.has(w.site) && w.recent === 0 && w.before > 0);
  const anyData = windows.some((w) => w.recent > 0 || w.before > 0);
  const sinceRaw = parseHealthState(inp.meta.get("health:zero_views"))?.since;
  if (quiet) out.set("zero_views", { active: true, count: 0 });
  else if (anyData || sinceRaw === undefined) out.set("zero_views", { active: false, count: 0 });
  else {
    if (nowMs - sinceRaw > ZERO_VIEWS_MAX_AGE_MS) out.set("zero_views", { active: false, count: 0 });
    // else: no data, keep the state (no verdict)
  }

  // view_budget_hit: the account ceiling was reached in a recent hour.
  if (opts.accountLimit > 0) {
    let hit = false;
    for (const [h, n] of inp.views) if (h > hour - VIEW_BUDGET_WINDOW_HOURS && h <= hour && n >= opts.accountLimit) hit = true;
    out.set("view_budget_hit", { active: hit, count: 0 });
  }

  // alert_budget_near: today's alert units against the daily budget.
  if (opts.alertBudget > 0) {
    out.set("alert_budget_near", {
      active: inp.alertToday * 100 >= opts.alertBudget * ALERT_BUDGET_NEAR_PERCENT,
      count: 0,
    });
  }

  // click_ceiling_reached: a refused click, or no room left under a site's general daily budget (its share
  // less the first-click reserve) for even the cheapest click.
  const general = clickLimits(siteShare(opts.clickCeiling ?? CLICK_ADMIT_CEILING, opts.clickSites ?? 1)).general;
  const full = inp.clickChargedMax + clickWriteCost({}) > general;
  out.set("click_ceiling_reached", { active: inp.clickDropped > 0 || full, count: inp.clickDropped });
  // click_setup_invalid: clicks were refused today for a missing or unusable setting (the hashing key, the
  // click ceiling or the lane switch). Never silent; the message names no variable and no value.
  out.set("click_setup_invalid", { active: inp.clickSetupBad, count: 0 });
  return out;
}

/** The coverage letter for the hour that ended, from what is known now. */
export function coverageLetter(
  inp: Inputs,
  hour: number,
  opts: { killed: boolean; someSitesKilled?: boolean; accountLimit: number },
): "o" | "k" | "p" | "q" | "-" {
  if (opts.killed) return "k";
  if (opts.someSitesKilled === true) return "p";
  const n = inp.views.get(hour - 1) ?? 0;
  if (opts.accountLimit > 0 && n >= opts.accountLimit) return "q";
  return inp.missingViews ? "-" : "o";
}

/**
 * Run the step. `db` is the invocation's metered database. Never throws.
 */
export async function runHealth(env: HealthEnv, db: D1Database, nowMs: number, deps: HealthDeps = {}): Promise<HealthResult> {
  const result: HealthResult = { coverage: "", active: [], notified: 0 };
  try {
    if (!Number.isFinite(nowMs)) return result;
    const hour = Math.floor(nowMs / HOUR_MS);
    // The page-view kill switches: VIEWS_KILL (all), VIEWS_KILL_SITES (the sites named). All configured
    // sites named counts as all; some named is the letter "p" (coverage is account-wide, not per site).
    const killSites = killedSites(env.VIEWS_KILL_SITES);
    const configured = loadSites(env).sites.map((x) => x.id);
    const allSitesKilled = configured.length > 0 && configured.every((id) => killSites.has("*") || killSites.has(id));
    const killed = killSwitch(env.VIEWS_KILL) || allSitesKilled;
    const someSitesKilled = !killed && killSites.size > 0;
    const accountLimit = positiveInt(env.ACCOUNT_VIEWS_PER_HOUR, DEFAULT_ACCOUNT_HUMAN_PER_HOUR, MAX_VIEWS_PER_HOUR);
    let inp: Inputs;
    try {
      inp = await readInputs(db, env, hour, nowMs);
    } catch {
      return result; // no read, no claim: a hole in coverage is shown as a gap, never guessed
    }

    result.verifiedViews = inp.verifiedViews;
    result.verifiedNonHumanViews = inp.verifiedNonHumanViews;

    // 0. The table must be the one the migration made. Otherwise: degraded, no coverage write, no alert.
    if (!inp.schemaOk) {
      result.degraded = "coverage_schema";
      logEvent("log", "failed", "other");
      return result;
    }

    // 1. Coverage for the hour that just ended.
    const letter = coverageLetter(inp, hour, { killed, someSitesKilled, accountLimit });
    const ended = (hour - 1) * HOUR_MS;
    const idx = new Date(ended).getUTCHours();
    try {
      // A view or seal can arrive between batches. Only candidate gaps need
      // a second check, and the caller needs the letter the upsert actually wrote.
      const value = letter === "-" ? `CASE WHEN ${missingViewHourSql} THEN ?3 ELSE 'o' END` : "?3";
      const [written] = await db.batch<{ letter: HealthResult["coverage"] }>([
        db
          .prepare(
            `INSERT INTO analytics_coverage (day, hours) VALUES (?1, substr(?4, 1, ?2) || ${value} || substr(?4, ?2 + 2)) ` +
              "ON CONFLICT(day) DO UPDATE SET hours = substr(hours, 1, ?2) || substr(excluded.hours, ?2 + 1, 1) || substr(hours, ?2 + 2) " +
              (letter === "-" ? "RETURNING substr(hours, ?2 + 1, 1) AS letter" : ""),
          )
          .bind(utcDate(ended), idx, letter, EMPTY_DAY),
        db.prepare("DELETE FROM analytics_coverage WHERE day < ?1").bind(utcDate(nowMs - COVERAGE_KEEP_DAYS * DAY_MS)),
      ]);
      result.coverage = letter === "-" ? (written.results[0]?.letter ?? "") : letter;
    } catch {
      // Collection is unaffected; the hour stays "-" and shows as an outage.
    }

    // 2. Alerts, only when the owner switched them on.
    const cfg = parseAlertsConfig(env.ALERTS_CONFIG);
    if (cfg === null || !cfg.events.has("analytics_health")) return result;
    let alertBudget = 0; // unusable limits: that one condition is unknown, the others still run
    try {
      alertBudget = loadKitLimits(env).dailyAlertBudget;
    } catch {
      alertBudget = 0;
    }
    const verdicts = evaluate(inp, nowMs, { killed, killedSites: killSites, accountLimit, alertBudget, clickSites: configured.length, clickCeiling: parseClickCeiling(env.CLICK_DAILY_WRITE_CEILING) ?? CLICK_ADMIT_CEILING });
    for (const [c, v] of verdicts) if (v.active) result.active.push(c);

    const disp = deps.dispatcher ?? { notify: notifyOwner };
    const meter = meterOf(db);
    const usable = buildChannels(env, cfg.channels, cfg.matrixAllowedHosts).channels.map((c) => c.id);
    let deliveries = MAX_DELIVERIES_PER_TICK;
    for (const cond of HEALTH_CONDITIONS) {
      const v = verdicts.get(cond);
      if (v === undefined) continue;
      const key = `health:${cond}`;
      const st = parseHealthState(inp.meta.get(key));
      const raw = inp.meta.get(key);
      if (raw !== undefined && st === null) continue; // unreadable state: leave it alone
      // What to send now, and to whom. A channel that took the current message is never sent it again.
      let phase: "firing" | "cleared";
      let targets: ChannelId[];
      let base: Set<ChannelId>; // channels that already took this phase's message
      if (v.active) {
        if (st === null || st.phase === "clearing") {
          phase = "firing";
          targets = usable;
          base = new Set();
        } else {
          if (st.legacy || nowMs - st.since > RETRY_MAX_AGE_MS) continue; // complete, or given up on
          phase = "firing";
          base = st.taken;
          targets = usable.filter((c) => !base.has(c));
        }
      } else {
        if (st === null) continue;
        phase = "cleared";
        // The cleared notice goes to every usable channel once; a channel that took it is not sent it again.
        base = st.phase === "clearing" ? st.taken : new Set();
        targets = usable.filter((c) => !base.has(c));
        if (nowMs - st.since > RETRY_MAX_AGE_MS && st.phase === "clearing") targets = [];
      }
      if (targets.length === 0) {
        // Nothing left to send: finish the record.
        if (!v.active) {
          try {
            await db.prepare("DELETE FROM view_meta WHERE key = ?1").bind(key).run();
          } catch {
            break;
          }
        }
        continue;
      }
      // Bound the channel deliveries (each message goes to every target channel).
      if (targets.length > deliveries) break;
      // Keep one query for this transition's state write: the dispatcher may use the rest, never that one.
      let notifyDb = db;
      if (meter !== undefined) {
        const rem = meter.remaining();
        if (rem < 2) break;
        // An independent cap on top of db (db itself still counts each query once against the run's meter).
        notifyDb = meteredDb(db, new QueryMeter(rem - 1));
      }
      deliveries -= targets.length;
      // Only this call's own per-channel receipt decides what is recorded.
      const receipt = await disp.notify(
        { ...env, DB: notifyDb },
        { kind: "analytics_health", atMs: nowMs, condition: cond, state: v.active ? "firing" : "cleared", count: v.count },
        { fetchFn: deps.fetchFn, nowMs, only: targets },
      );
      const took = new Set<ChannelId>(base);
      for (const r of Array.isArray(receipt) ? receipt : []) if (r.ok && targets.includes(r.channel)) took.add(r.channel);
      if (took.size === base.size) continue; // nobody took it: nothing recorded, retried next hour
      result.notified += took.size - base.size;
      // Persist right away, before anything else can use the allowance.
      const since = v.active ? (st !== null && st.phase === "firing" ? st.since : nowMs) : (st?.phase === "clearing" ? st.since : nowMs);
      const done = phase === "cleared" && usable.every((c) => took.has(c));
      try {
        await (done
          ? db.prepare("DELETE FROM view_meta WHERE key = ?1").bind(key).run()
          : db
              .prepare("INSERT INTO view_meta (key, value) VALUES (?1, ?2) ON CONFLICT(key) DO UPDATE SET value = excluded.value")
              .bind(key, stateValue(since, phase === "firing" ? "firing" : "clearing", took))
              .run());
      } catch {
        // Cannot be recorded; the dispatcher's dedup covers ten minutes only. Stop sending this run.
        break;
      }
    }
  } catch {
    // Fail closed: health must never break the cron.
  }
  return result;
}
