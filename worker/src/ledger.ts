// SPDX-License-Identifier: Apache-2.0
import type { QuotaScope } from "./alerts/quota";
import type { ClickLane, ClickLimits } from "./clickceiling";
import { clickCounterStatements } from "./clickfunnel";
import type { Admit } from "./view";

interface ClickDay {
  site: string;
  day: string;
  cost: number;
  marker: string | null;
  hourSlot: string;
  laneSlot: ClickLane;
  lim: ClickLimits;
  laneCap: number;
  claimKey?: string;
  claimDay?: string;
}

/** Prepare only. The caller owns execution, including every changes() dependency and batch boundary. */
export interface Ledger {
  viewBudgets(site: string, day: string, hour: number, cls: Admit["cls"]): D1PreparedStatement[];
  city(site: string, day: string, country: string, region: string, city: string, bot: "h" | "v" | "a" | "s"): D1PreparedStatement;
  viewLane(site: string, day: string, lane: ClickLane): D1PreparedStatement;
  clickFunnel(click: Parameters<typeof clickCounterStatements>[1]): D1PreparedStatement[];
  clickFailure(): D1PreparedStatement;
  overdueRows(countSql: string, args: readonly (string | number)[], batch: number): D1PreparedStatement;
  clickDay(input: ClickDay): D1PreparedStatement;
  clickCharge(site: string, day: string, kind: "hour" | "lane", slot: string, cost: number): D1PreparedStatement;
  clickFirst(site: string, day: string, marker: string): D1PreparedStatement;
  clickDrop(site: string, day: string, cap: number): D1PreparedStatement;
  anonymousCeilings(bucket: string, day: string, perSiteHourlyCeiling: number, shardBucket: string, shardCeiling: number): D1PreparedStatement[];
  reserveBudget(key: string, day: string, lim: number): D1PreparedStatement;
  mintSite(site: string, hour: string): D1PreparedStatement;
  claimBudget(budgetKey: string, hour: string): D1PreparedStatement;
  refundBudget(key: string, period: string): D1PreparedStatement;
  releaseBudget(key: string, period: string): D1PreparedStatement;
  reserveQuota(site: string, channel: string, scope: QuotaScope, windowStartMs: number, lim: number, rowCap: number): D1PreparedStatement;
  refundQuota(site: string, channel: string, scope: QuotaScope, windowStartMs: number): D1PreparedStatement;
  attemptBudget(site: string, channel: string, budgetChannel: string, windowStartMs: number, units: number, budget: number, rowCap: number, room: string): D1PreparedStatement[];
}

// The admission test for one value of the day row's n (`cur`: 0 for a new row, `n` for an existing one).
// ?1 site, ?2 day, ?3 cost, ?4 the link of the first-click marker, ?5 1 when there is a marker to look up,
// ?6 the hour slot (HH), ?7 the lane slot, ?8 hour slice, ?9 lane cap, ?10 whole share, ?11 general budget,
// ?12 the beacon token's claim kind (empty when the click has none), ?13 the claim's day, ?14 the claim's id:
// a click whose claim row already exists is refused.
const FIRST = "(?5 = 1 AND NOT EXISTS (SELECT 1 FROM click_ceiling f WHERE f.site = ?1 AND f.day = ?2 AND f.kind = 'first' AND f.slot = ?4))";
const admits = (cur: string): string =>
  `((?12 = '' OR NOT EXISTS (SELECT 1 FROM token_claim t WHERE t.day = ?13 AND t.kind = ?12 AND t.id = ?14)) AND ${cur} + ?3 <= CASE WHEN ${FIRST} THEN ?10 ELSE ?11 END AND (${FIRST} OR (` +
  "COALESCE((SELECT h.n FROM click_ceiling h WHERE h.site = ?1 AND h.day = ?2 AND h.kind = 'hour' AND h.slot = ?6), 0) + ?3 <= ?8 AND " +
  "COALESCE((SELECT l.n FROM click_ceiling l WHERE l.site = ?1 AND l.day = ?2 AND l.kind = 'lane' AND l.slot = ?7), 0) + ?3 <= ?9)))";

// A charge to one more row (?3 kind, ?4 slot, ?5 cost), only if the statement before it changed a row (the admission).
const CHARGE =
  "INSERT INTO click_ceiling (site, day, kind, slot, n) SELECT ?1, ?2, ?3, ?4, ?5 WHERE changes() = 1 " +
  "ON CONFLICT (site, day, kind, slot) DO UPDATE SET n = n + ?5";
const MARK =
  "INSERT INTO click_ceiling (site, day, kind, slot, n) SELECT ?1, ?2, 'first', ?3, 1 WHERE changes() = 1 ON CONFLICT (site, day, kind, slot) DO NOTHING";

/** D1 implementation. No statement runs until the caller submits it. */
export function ledgerFor(db: D1Database): Ledger {
  return {
    viewBudgets(site, day, hour, cls) {
      return [
        db.prepare(
          "INSERT INTO view_budget (site, day, hour, cls, n) SELECT ?1, ?2, ?3, ?4, 1 WHERE changes() = 1 " +
            "ON CONFLICT (site, day, hour, cls) DO UPDATE SET n = n + 1 WHERE changes() = 1",
        ).bind(site, day, hour, cls), // CONTROL:pv-budget
        db.prepare(
          "INSERT INTO view_budget_all (day, hour, cls, n) SELECT ?1, ?2, ?3, 1 WHERE changes() = 1 " +
            "ON CONFLICT (day, hour, cls) DO UPDATE SET n = n + 1 WHERE changes() = 1",
        ).bind(day, hour, cls), // CONTROL:pv-account-budget
      ];
    },
    city(site, day, country, region, city, bot) {
      return db.prepare(
        "INSERT INTO view_city_daily (site, day, country, region, city, bot_class, views, uniques) " +
          "SELECT ?1, ?2, ?3, ?4, ?5, ?6, 1, e.first FROM view_events e WHERE e.id = last_insert_rowid() AND changes() = 1 " +
          "ON CONFLICT (site, day, country, region, city, bot_class) DO UPDATE SET views = views + 1, " +
          "uniques = uniques + excluded.uniques WHERE changes() = 1",
      ).bind(site, day, country, region, city, bot); // CONTROL:pv-city-counter
    },
    viewLane(site, day, lane) {
      return db.prepare(
        "INSERT INTO view_lane (site, day, lane, n) SELECT ?1, ?2, ?3, 1 WHERE changes() = 1 " +
          "ON CONFLICT (site, day, lane) DO UPDATE SET n = n + 1 WHERE changes() = 1",
      ).bind(site, day, lane); // CONTROL:pv-lane
    },
    clickFunnel(click) {
      return clickCounterStatements(db, click);
    },
    clickFailure() {
      return db.prepare(
        "INSERT INTO meta_count (key, n) VALUES ('click_counter_err', 1) " +
          "ON CONFLICT (key) DO UPDATE SET n = n + 1",
      );
    },
    overdueRows(countSql, args, batch) {
      return db
        .prepare(
          `INSERT INTO meta_count (key, n) SELECT 'rollup_overdue_rows', c.n FROM (${countSql}) c WHERE c.n > 0 ` +
            "ON CONFLICT(key) DO UPDATE SET n = meta_count.n + excluded.n",
        )
        .bind(...args, batch);
    },
    clickDay(input) {
      const { site, day, cost, marker, hourSlot, laneSlot, lim, laneCap, claimKey, claimDay } = input;
      return db
        .prepare(
          `INSERT INTO click_ceiling (site, day, kind, slot, n) SELECT ?1, ?2, 'day', '', ?3 WHERE ${admits("0")} ` +
            `ON CONFLICT (site, day, kind, slot) DO UPDATE SET n = n + ?3 WHERE ${admits("n")}`, // CONTROL:click-write-ceiling
        )
        .bind(site, day, cost, marker ?? "", marker === null ? 0 : 1, hourSlot, laneSlot, lim.hourSlice, laneCap, lim.share, lim.general, claimKey?.slice(0, 2) ?? "", claimDay ?? "", claimKey?.slice(3) ?? "");
    },
    clickCharge(site, day, kind, slot, cost) {
      return db.prepare(CHARGE).bind(site, day, kind, slot, cost);
    },
    clickFirst(site, day, marker) {
      return db.prepare(MARK).bind(site, day, marker);
    },
    clickDrop(site, day, cap) {
      return db.prepare(
        "INSERT INTO click_ceiling (site, day, kind, slot, n) VALUES (?1, ?2, 'drop', '', 1) " +
          "ON CONFLICT (site, day, kind, slot) DO UPDATE SET n = n + 1 WHERE n < ?3",
      ).bind(site, day, cap);
    },
    anonymousCeilings(bucket, day, perSiteHourlyCeiling, shardBucket, shardCeiling) {
      return [
        db.prepare(`INSERT INTO anonymous_ceiling (site, day, n)
      SELECT ?1, ?2, 1 WHERE ?3 > 0 AND COALESCE((SELECT n FROM anonymous_ceiling WHERE site = ?4 AND day = ?2), 0) < ?5
      ON CONFLICT (site, day) DO UPDATE SET n = n + 1 WHERE n < ?3`).bind(bucket, day, perSiteHourlyCeiling, shardBucket, shardCeiling),
        db.prepare(`INSERT INTO anonymous_ceiling (site, day, n) SELECT ?1, ?2, 1 WHERE changes() = 1
      ON CONFLICT (site, day) DO UPDATE SET n = n + 1`).bind(shardBucket, day),
      ];
    },
    reserveBudget(key, day, lim) {
      return db
        .prepare(
          `INSERT INTO budget_use (key, period, n) SELECT ?1, ?2, 1 WHERE ?3 > 0
       ON CONFLICT (key, period) DO UPDATE SET n = n + 1 WHERE n < ?3`, // CONTROL:budget
        )
        .bind(key, day, lim);
    },
    mintSite(site, hour) {
      return db.prepare(`INSERT INTO mint_site_hour (site, day, hour, n) SELECT ?1, substr(?2, 1, 10), CAST(substr(?2, 12, 2) AS INTEGER), 1 WHERE changes() = 1
        ON CONFLICT (site, day, hour) DO UPDATE SET n = n + 1`).bind(site, hour);
    },
    claimBudget(budgetKey, hour) {
      const BUMP_ACCOUNT = `INSERT INTO budget_use (key, period, n) SELECT ?1, ?2, 1 WHERE changes() = 1
      ON CONFLICT (key, period) DO UPDATE SET n = n + 1`;
      return db.prepare(BUMP_ACCOUNT).bind(budgetKey, hour);
    },
    refundBudget(key, period) {
      return db.prepare("UPDATE budget_use SET n = n - 1 WHERE key = ?1 AND period = ?2 AND n > 0").bind(key, period);
    },
    releaseBudget(key, period) {
      return db.prepare("DELETE FROM budget_use WHERE key = ?1 AND period = ?2").bind(key, period);
    },
    reserveQuota(site, channel, scope, windowStartMs, lim, rowCap) {
      return db.prepare(
        `INSERT INTO alert_quota (host, channel, scope, window_start, n)
       SELECT ?1, ?2, ?3, ?4, 1
       WHERE ?5 > 0
         AND ((SELECT COUNT(*) FROM alert_quota) < ?6
              OR EXISTS (SELECT 1 FROM alert_quota WHERE host = ?1 AND channel = ?2 AND scope = ?3 AND window_start = ?4))
       ON CONFLICT (host, channel, scope, window_start) DO UPDATE SET n = n + 1 WHERE n < ?5
       RETURNING n`, // CONTROL:alert-quota
      ).bind(site, channel, scope, windowStartMs, lim, rowCap);
    },
    refundQuota(site, channel, scope, windowStartMs) {
      return db.prepare(
        "UPDATE alert_quota SET n = n - 1 WHERE host = ?1 AND channel = ?2 AND scope = ?3 AND window_start = ?4 AND n > 0",
      ).bind(site, channel, scope, windowStartMs);
    },
    attemptBudget(site, channel, budgetChannel, windowStartMs, units, budget, rowCap, room) {
      return [
        db.prepare(
          `UPDATE alert_quota SET n = n - 1
         WHERE host = ?1 AND channel = ?2 AND scope = 'day' AND window_start = ?4 AND n > 0 AND ${room}
         RETURNING n`, // CONTROL:alert-quota
        ).bind(site, channel, budgetChannel, windowStartMs, units, budget, rowCap),
        db.prepare(
          `INSERT INTO alert_quota (host, channel, scope, window_start, n)
         SELECT ?1, ?3, 'day', ?4, ?5
         WHERE ${room}
         ON CONFLICT (host, channel, scope, window_start) DO UPDATE SET n = n + ?5 WHERE n + ?5 <= ?6`, // CONTROL:alert-quota
        ).bind(site, channel, budgetChannel, windowStartMs, units, budget, rowCap),
      ];
    },
  };
}
