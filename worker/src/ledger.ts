// SPDX-License-Identifier: Apache-2.0
import type { QuotaScope } from "./alerts/quota";
import type { ClickLane, ClickLimits } from "./clickceiling";
import { clickCounterStatements, type FunnelClick } from "./clickfunnel";
import type { AcceptRow, Admit, Identity } from "./view";

interface ClickDay {
  site: string;
  day: string;
  cost: number;
  marker: string | null;
  hourSlot: string;
  laneSlot: ClickLane;
  lim: ClickLimits;
  laneCap: number;
  claim?: { claimKey: string; day: string };
}

interface MintClaim {
  claimKey: string;
  day: string;
  budgetKey: string;
  hour: string;
  cap: number;
  site?: { key: string; cap: number };
}

interface AnonymousCount {
  bucket: string;
  day: string;
  perSiteHourlyCeiling: number;
  shardBucket: string;
  shardCeiling: number;
  site: string;
  week: string;
  kind: "view" | "click";
  targetId: string;
}

/** Worker-side operations. Only counter fields belong in a remote store.
 * The adapter keeps client caps, events, visitor hashes and claims local. */
export interface Ledger {
  admitView(input: { id: Pick<Identity, "cap" | "capAll" | "uv">; row: AcceptRow; bot: boolean; admit: Admit; now: number }): Promise<boolean>;
  admitClick(input: ClickDay): Promise<boolean>;
  clickDrop(site: string, day: string, cap: number): Promise<void>;
  clickFunnel(click: FunnelClick): Promise<void>;
  clickFailure(): Promise<void>;
  anonymousCeilings(input: AnonymousCount): Promise<boolean>;
  reserveBudget(key: string, day: string, lim: number): Promise<boolean>;
  claimGate(claimKey: string, claimDay: string, hour: string, limit: number): Promise<{ reserved: boolean; claimed: boolean }>;
  claimMint(input: MintClaim): Promise<boolean>;
  refundBudget(key: string, period: string): Promise<void>;
  releaseBudget(key: string, period: string): Promise<void>;
  reserveQuota(site: string, channel: string, scope: QuotaScope, windowStartMs: number, lim: number, rowCap: number): Promise<number | null>;
  refundQuota(site: string, channel: string, scope: QuotaScope, windowStartMs: number): Promise<void>;
  attemptBudget(site: string, channel: string, budgetChannel: string, windowStartMs: number, units: number, budget: number, rowCap: number, hash: string | null): Promise<boolean>;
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

// The hourly retention job stays in D1. Its counter must use the same
// snapshot and picker as the emergency delete in the caller's batch.
export function d1OverdueRows(db: D1Database, countSql: string, args: readonly (string | number)[], batch: number) {
  return db
    .prepare(
      `INSERT INTO meta_count (key, n) SELECT 'rollup_overdue_rows', c.n FROM (${countSql}) c WHERE c.n > 0 ` +
        "ON CONFLICT(key) DO UPDATE SET n = meta_count.n + excluded.n",
    )
    .bind(...args, batch);
}

function d1Statements(db: D1Database) {
  return {
    viewBudgets(site: string, day: string, hour: number, cls: Admit["cls"]) {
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
    city(site: string, day: string, country: string, region: string, city: string, bot: "h" | "v" | "a" | "s") {
      return db.prepare(
        "INSERT INTO view_city_daily (site, day, country, region, city, bot_class, views, uniques) " +
          "SELECT ?1, ?2, ?3, ?4, ?5, ?6, 1, e.first FROM view_events e WHERE e.id = last_insert_rowid() AND changes() = 1 " +
          "ON CONFLICT (site, day, country, region, city, bot_class) DO UPDATE SET views = views + 1, " +
          "uniques = uniques + excluded.uniques WHERE changes() = 1",
      ).bind(site, day, country, region, city, bot); // CONTROL:pv-city-counter
    },
    viewLane(site: string, day: string, lane: ClickLane) {
      return db.prepare(
        "INSERT INTO view_lane (site, day, lane, n) SELECT ?1, ?2, ?3, 1 WHERE changes() = 1 " +
          "ON CONFLICT (site, day, lane) DO UPDATE SET n = n + 1 WHERE changes() = 1",
      ).bind(site, day, lane); // CONTROL:pv-lane
    },
    clickFunnel(click: FunnelClick) {
      return clickCounterStatements(db, click);
    },
    clickFailure() {
      return db.prepare(
        "INSERT INTO meta_count (key, n) VALUES ('click_counter_err', 1) " +
          "ON CONFLICT (key) DO UPDATE SET n = n + 1",
      );
    },
    clickDay(input: ClickDay) {
      const { site, day, cost, marker, hourSlot, laneSlot, lim, laneCap, claim } = input;
      return db
        .prepare(
          `INSERT INTO click_ceiling (site, day, kind, slot, n) SELECT ?1, ?2, 'day', '', ?3 WHERE ${admits("0")} ` +
            `ON CONFLICT (site, day, kind, slot) DO UPDATE SET n = n + ?3 WHERE ${admits("n")}`, // CONTROL:click-write-ceiling
        )
        .bind(site, day, cost, marker ?? "", marker === null ? 0 : 1, hourSlot, laneSlot, lim.hourSlice, laneCap, lim.share, lim.general, claim?.claimKey.slice(0, 2) ?? "", claim?.day ?? "", claim?.claimKey.slice(3) ?? "");
    },
    clickCharge(site: string, day: string, kind: "hour" | "lane", slot: string, cost: number) {
      return db.prepare(CHARGE).bind(site, day, kind, slot, cost);
    },
    clickFirst(site: string, day: string, marker: string) {
      return db.prepare(MARK).bind(site, day, marker);
    },
    clickDrop(site: string, day: string, cap: number) {
      return db.prepare(
        "INSERT INTO click_ceiling (site, day, kind, slot, n) VALUES (?1, ?2, 'drop', '', 1) " +
          "ON CONFLICT (site, day, kind, slot) DO UPDATE SET n = n + 1 WHERE n < ?3",
      ).bind(site, day, cap);
    },
    anonymousCeilings(bucket: string, day: string, perSiteHourlyCeiling: number, shardBucket: string, shardCeiling: number) {
      return [
        db.prepare(`INSERT INTO anonymous_ceiling (site, day, n)
      SELECT ?1, ?2, 1 WHERE ?3 > 0 AND COALESCE((SELECT n FROM anonymous_ceiling WHERE site = ?4 AND day = ?2), 0) < ?5
      ON CONFLICT (site, day) DO UPDATE SET n = n + 1 WHERE n < ?3`).bind(bucket, day, perSiteHourlyCeiling, shardBucket, shardCeiling),
        db.prepare(`INSERT INTO anonymous_ceiling (site, day, n) SELECT ?1, ?2, 1 WHERE changes() = 1
      ON CONFLICT (site, day) DO UPDATE SET n = n + 1`).bind(shardBucket, day),
      ];
    },
    reserveBudget(key: string, day: string, lim: number) {
      return db
        .prepare(
          `INSERT INTO budget_use (key, period, n) SELECT ?1, ?2, 1 WHERE ?3 > 0
       ON CONFLICT (key, period) DO UPDATE SET n = n + 1 WHERE n < ?3`, // CONTROL:budget
        )
        .bind(key, day, lim);
    },
    mintSite(site: string, hour: string) {
      return db.prepare(`INSERT INTO mint_site_hour (site, day, hour, n) SELECT ?1, substr(?2, 1, 10), CAST(substr(?2, 12, 2) AS INTEGER), 1 WHERE changes() = 1
        ON CONFLICT (site, day, hour) DO UPDATE SET n = n + 1`).bind(site, hour);
    },
    claimBudget(budgetKey: string, hour: string) {
      const BUMP_ACCOUNT = `INSERT INTO budget_use (key, period, n) SELECT ?1, ?2, 1 WHERE changes() = 1
      ON CONFLICT (key, period) DO UPDATE SET n = n + 1`;
      return db.prepare(BUMP_ACCOUNT).bind(budgetKey, hour);
    },
    refundBudget(key: string, period: string) {
      return db.prepare("UPDATE budget_use SET n = n - 1 WHERE key = ?1 AND period = ?2 AND n > 0").bind(key, period);
    },
    releaseBudget(key: string, period: string) {
      return db.prepare("DELETE FROM budget_use WHERE key = ?1 AND period = ?2").bind(key, period);
    },
    reserveQuota(site: string, channel: string, scope: QuotaScope, windowStartMs: number, lim: number, rowCap: number) {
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
    refundQuota(site: string, channel: string, scope: QuotaScope, windowStartMs: number) {
      return db.prepare(
        "UPDATE alert_quota SET n = n - 1 WHERE host = ?1 AND channel = ?2 AND scope = ?3 AND window_start = ?4 AND n > 0",
      ).bind(site, channel, scope, windowStartMs);
    },
    attemptBudget(site: string, channel: string, budgetChannel: string, windowStartMs: number, units: number, budget: number, rowCap: number, room: string) {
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

/** The claim row, written only if the statement before it changed a row. */
export const CLAIM_INSERT = "INSERT INTO token_claim (day, kind, id) SELECT ?1, ?2, ?3 WHERE changes() = 1 ON CONFLICT (day, kind, id) DO NOTHING";

/**
 * The admission test of the first statement of an accepted view, over the hourly counters (each its own
 * table: view_budget and view_budget_all per class, view_cap_all per client across every site).
 * ?1 site, ?2 UTC day, ?3 UTC hour (0 to 23), ?4 the client's cap key, ?5 its cap, ?6 the site limit,
 * ?7 the class (pv, pvbot, pvv, pvvbot), ?8 the account limit, ?9 the client's cap key across every site,
 * ?10 its cap there, and, for a verified view, ?11 the claim's kind, ?12 its day and ?13 its id.
 */
const BOTH =
  "COALESCE((SELECT n FROM view_budget WHERE site = ?1 AND day = ?2 AND hour = ?3 AND cls = ?7), 0) < ?6 AND " +
  "COALESCE((SELECT n FROM view_budget_all WHERE day = ?2 AND hour = ?3 AND cls = ?7), 0) < ?8 AND " +
  "COALESCE((SELECT n FROM view_cap_all WHERE day = ?2 AND hour = ?3 AND cap = ?9), 0) < ?10";
const CLAIM_FREE = " AND NOT EXISTS (SELECT 1 FROM token_claim WHERE day = ?12 AND kind = ?11 AND id = ?13)";

export function buildAcceptStatements(env: { DB: D1Database }, id: Pick<Identity, "cap" | "capAll" | "uv">, row: AcceptRow, bot: boolean, a: Admit, now: number): { stmts: D1PreparedStatement[]; eventIdx: number } {
  const { cls, capTag, siteLimit, accountLimit, clientCap, lane, claim } = a;
  // The hourly counters are keyed by the UTC day and the hour of the day (0 to 23).
  const day = new Date(now).toISOString().slice(0, 10);
  const hour = new Date(now).getUTCHours();
  const capKey = `${id.cap}${capTag}`;
  const allCapKey = `${id.capAll}${capTag}`;
  // One client across every site gets at most this many views, a share of the account ceiling.
  const allClientCap = Math.max(1, Math.min(clientCap, Math.floor(accountLimit / 2)));
  const uvh = bot ? null : id.uv;
  const ledger = d1Statements(env.DB);
  const both = BOTH + (claim === null ? "" : CLAIM_FREE);
  const stmts = [
    env.DB.prepare(
      `INSERT INTO view_cap (site, day, hour, cap, n) SELECT ?1, ?2, ?3, ?4, 1 WHERE ${both} ` +
        `ON CONFLICT (site, day, hour, cap) DO UPDATE SET n = n + 1 WHERE n < ?5 AND ${both}`,
    ).bind(row.site, day, hour, capKey, clientCap, siteLimit, cls, accountLimit, allCapKey, allClientCap, ...(claim === null ? [] : [claim.key.slice(0, 2), claim.day, claim.key.slice(3)])), // CONTROL:pv-client-cap
    ...ledger.viewBudgets(row.site, day, hour, cls),
    env.DB.prepare(
      "INSERT INTO view_cap_all (day, hour, cap, n) SELECT ?1, ?2, ?3, 1 WHERE changes() = 1 " +
        "ON CONFLICT (day, hour, cap) DO UPDATE SET n = n + 1 WHERE changes() = 1",
    ).bind(day, hour, allCapKey), // CONTROL:pv-account-client-cap
    env.DB.prepare(
      "INSERT INTO view_events (ts, page, src_kind, src, country, region, city, browser, bmajor, " +
        "os, device, lang, vp, net, bot_class, reason, first, site) " +
        "SELECT ?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12, ?13, ?14, ?15, ?16, " +
        "CASE WHEN ?18 IS NOT NULL AND NOT EXISTS (SELECT 1 FROM visitor_seen WHERE day = ?17 AND h = ?18) " +
        "THEN 1 ELSE 0 END, ?19 WHERE changes() = 1",
    ).bind(
      row.ts,
      row.page,
      row.kind,
      row.src,
      row.geo.country,
      row.geo.region,
      row.geo.city,
      row.d.browser,
      row.d.bmajor,
      row.d.os,
      row.d.device,
      row.d.lang,
      row.vp,
      "unknown", // network class: never kept in a raw row (D-A7); the dataset task classifies and drops it
      row.d.cls,
      row.d.reason,
      day,
      uvh,
      row.site,
    ),
  ];
  if (row.city !== "") {
    // Level city: one more row, written only when the event row was. It reads `first` back from that row, so the
    // counter holds views and uniques and no other fact about the view. The raw row has no city (#778).
    stmts.splice(
      5,
      0,
      ledger.city(row.site, day, row.geo.country, row.geo.region, row.city, row.d.cls),
    );
  }
  if (lane !== null) {
    // BEACON_MODE observe or enforce: one more row, written only when the event row was (it depends on
    // `changes()` of the insert before it), so the lane count equals the stored views. A label, not a filter.
    stmts.splice(
      row.city !== "" ? 6 : 5,
      0,
      ledger.viewLane(row.site, day, lane),
    );
  }
  if (claim !== null) {
    stmts.push(env.DB.prepare(CLAIM_INSERT).bind(claim.day, claim.key.slice(0, 2), claim.key.slice(3)));
  }
  if (uvh !== null) {
    stmts.push(
      env.DB.prepare("INSERT OR IGNORE INTO visitor_seen (day, h) SELECT ?1, ?2 WHERE changes() = 1").bind(day, uvh),
    );
  }
  return { stmts, eventIdx: 4 };
}

type MintStatements = [D1PreparedStatement, D1PreparedStatement] | [D1PreparedStatement, D1PreparedStatement, D1PreparedStatement];

export function mintStatements(db: D1Database, input: MintClaim): MintStatements {
  const { claimKey, day, budgetKey, hour, cap, site } = input;
  const kind = claimKey.slice(0, 2);
  const tokenId = claimKey.slice(3);
  const ledger = d1Statements(db);
  if (site !== undefined) {
    return [
      db.prepare(`INSERT INTO token_claim (day, kind, id) SELECT ?1, ?2, ?3
        WHERE COALESCE((SELECT n FROM budget_use WHERE key = ?4 AND period = ?5), 0) < ?6
        AND COALESCE((SELECT n FROM mint_site_hour WHERE site = ?7 AND day = substr(?5, 1, 10) AND hour = CAST(substr(?5, 12, 2) AS INTEGER)), 0) < ?8
        ON CONFLICT (day, kind, id) DO NOTHING`).bind(day, kind, tokenId, budgetKey, hour, cap, site.key.slice(3), site.cap),
      ledger.mintSite(site.key.slice(3), hour),
      ledger.claimBudget(budgetKey, hour),
    ];
  }
  return [
    db.prepare(`INSERT INTO token_claim (day, kind, id) SELECT ?1, ?2, ?3
      WHERE COALESCE((SELECT n FROM budget_use WHERE key = ?4 AND period = ?5), 0) < ?6
      ON CONFLICT (day, kind, id) DO NOTHING`).bind(day, kind, tokenId, budgetKey, hour, cap),
    ledger.claimBudget(budgetKey, hour),
  ];
}

/** Each operation owns its transaction, including all changes() dependencies. */
export function ledgerFor(db: D1Database, injected?: Ledger): Ledger {
  if (injected !== undefined) return injected;
  const sql = d1Statements(db);
  return {
    async admitView({ id, row, bot, admit, now }) {
      const { stmts, eventIdx } = buildAcceptStatements({ DB: db }, id, row, bot, admit, now);
      const results = await db.batch(stmts);
      return results[eventIdx]?.meta?.changes === 1;
    },
    async admitClick(input) {
      const { site, day, cost, marker, hourSlot, laneSlot, claim } = input;
      const batch = [sql.clickDay(input)];
      if (claim !== undefined) {
        batch.push(db.prepare(CLAIM_INSERT).bind(claim.day, claim.claimKey.slice(0, 2), claim.claimKey.slice(3)));
      }
      batch.push(sql.clickCharge(site, day, "hour", hourSlot, cost), sql.clickCharge(site, day, "lane", laneSlot, cost));
      if (marker !== null) batch.push(sql.clickFirst(site, day, marker));
      const [gate] = await db.batch(batch);
      return gate.meta.changes === 1;
    },
    async clickDrop(site, day, cap) {
      await sql.clickDrop(site, day, cap).run();
    },
    async clickFunnel(click) {
      await db.batch(sql.clickFunnel(click));
    },
    async clickFailure() {
      await sql.clickFailure().run();
    },
    async anonymousCeilings(input) {
      const { bucket, day, perSiteHourlyCeiling, shardBucket, shardCeiling, site, week, kind, targetId } = input;
      const [admission] = await db.batch([
        ...sql.anonymousCeilings(bucket, day, perSiteHourlyCeiling, shardBucket, shardCeiling),
        db.prepare(`INSERT INTO anonymous_weekly (site, week, kind, target_id, n) SELECT ?1, ?2, ?3, ?4, 1 WHERE changes() = 1
      ON CONFLICT (site, week, kind, target_id) DO UPDATE SET n = n + 1`).bind(site, week, kind, targetId),
      ]);
      return admission!.meta.changes === 1;
    },
    async reserveBudget(key, day, lim) {
      const result = await sql.reserveBudget(key, day, lim).run();
      return result.meta.changes === 1;
    },
    async claimGate(claimKey, claimDay, hour, limit) {
      const [reserved, claimed] = await db.batch([
        sql.reserveBudget("route-gate", hour, limit),
        db.prepare(
          `INSERT INTO token_claim (day, kind, id) SELECT ?1, ?2, ?3 WHERE changes() = 1
       ON CONFLICT (day, kind, id) DO NOTHING`, // CONTROL:turnstile-single-use
        ).bind(claimDay, claimKey.slice(0, 2), claimKey.slice(3)),
      ]);
      const taken = reserved!.meta.changes === 1;
      return { reserved: taken, claimed: taken && claimed!.meta.changes === 1 };
    },
    async claimMint(input) {
      const [claim] = await db.batch(mintStatements(db, input));
      return claim?.meta?.changes === 1;
    },
    async refundBudget(key, period) {
      await sql.refundBudget(key, period).run();
    },
    async releaseBudget(key, period) {
      await sql.releaseBudget(key, period).run();
    },
    async reserveQuota(site, channel, scope, windowStartMs, lim, rowCap) {
      const row = await sql.reserveQuota(site, channel, scope, windowStartMs, lim, rowCap).first<{ n: number }>();
      return row === null ? null : row.n;
    },
    async refundQuota(site, channel, scope, windowStartMs) {
      await sql.refundQuota(site, channel, scope, windowStartMs).run();
    },
    async attemptBudget(site, channel, budgetChannel, windowStartMs, units, budget, rowCap, hash) {
      // ?1 site, ?2 channel, ?3 budget channel, ?4 window, ?5 units, ?6 budget, ?7 row cap, ?8 hash
      const room = `?5 <= ?6
    AND COALESCE((SELECT n FROM alert_quota WHERE host = ?1 AND channel = ?3 AND scope = 'day' AND window_start = ?4), 0) + ?5 <= ?6
    AND ((SELECT COUNT(*) FROM alert_quota) < ?7
         OR EXISTS (SELECT 1 FROM alert_quota WHERE host = ?1 AND channel = ?3 AND scope = 'day' AND window_start = ?4))`;
      const held = "EXISTS (SELECT 1 FROM alert_quota WHERE host = ?1 AND channel = ?2 AND scope = 'day' AND window_start = ?4 AND n > 0)";
      const outcome = await db.batch([
        db
          .prepare(`DELETE FROM alert_dedup WHERE ?8 IS NOT NULL AND host = ?1 AND event_hash = ?8 AND ${held} AND ${room}`)
          .bind(site, channel, budgetChannel, windowStartMs, units, budget, rowCap, hash),
        ...sql.attemptBudget(site, channel, budgetChannel, windowStartMs, units, budget, rowCap, room),
      ]);
      return (outcome[1]?.results?.length ?? 0) === 1;
    },
  };
}
