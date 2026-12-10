// SPDX-License-Identifier: Apache-2.0
import { env } from "cloudflare:workers";
import { beforeEach, describe, expect, it } from "vitest";
import { admitAnonymous, anonCountsMode, purgeAnonymous, ANONYMOUS_DAILY_WRITES, ANONYMOUS_PURGE_BATCH, ANONYMOUS_PURGE_DAILY_WRITES, ANONYMOUS_CEILING_PURGE_BATCH } from "../src/anonymous";
import { MAX_SITES } from "../src/sites";
import { weekStart } from "../src/kit/limits";
import { QueryMeter, meteredDb } from "../src/d1budget";

import migration from "../migrations/0023_anonymous_daily.sql?raw";

const DB = env.DB;
const registry = { ANON_COUNTS: "on", SITES: JSON.stringify({ site: { hosts: ["site.example.test"], mode: "beacon", pages: ["home"], link_ids: { link: "home", home: "home" } } }) };
const NOW = Date.UTC(2026, 11, 6);
beforeEach(async () => {
  await DB.prepare("DELETE FROM anonymous_weekly").run();
  await DB.prepare("DELETE FROM anonymous_ceiling").run();
  await DB.prepare("DELETE FROM counters WHERE key LIKE 'aoa-%'").run();
});

describe("anonymous counts", () => {
  it("reads only exact anonymous counts modes safely", () => {
    expect(anonCountsMode({ ANON_COUNTS: "on" })).toBe("on");
    expect(anonCountsMode({ ANON_COUNTS: "cleanup" })).toBe("cleanup");
    for (const value of ["off", "ON", "Cleanup", 1, true, null, undefined]) {
      expect(anonCountsMode({ ANON_COUNTS: value })).toBe("off");
    }
    expect(anonCountsMode({})).toBe("off");
    expect(anonCountsMode(null)).toBe("off");
    expect(anonCountsMode({ get ANON_COUNTS(): never { throw new Error("hostile getter"); } })).toBe("off");
  });
  it("creates only the five allowed columns", () => {
    const body = migration.match(/CREATE TABLE IF NOT EXISTS anonymous_weekly \(([\s\S]*?)\n\)/)![1]!;
    const columns = body.split("\n").map((line) => line.trim()).filter((line) => line && !line.startsWith("PRIMARY KEY"));
    expect(columns.map((line) => line.split(/\s+/)[0])).toEqual(["site", "week", "kind", "target_id", "count"]);
  });
  it("indexes the purge bucket and uses it in the query plan", async () => {
    expect(migration).toContain("CREATE INDEX IF NOT EXISTS anonymous_weekly_week ON anonymous_weekly (week, site, kind, target_id)");
    const plan = await DB.prepare("EXPLAIN QUERY PLAN SELECT site, week, kind, target_id FROM anonymous_weekly WHERE week < ?1 LIMIT ?2").bind("2026-01-01", 100).all<{ detail: string }>();
    expect(plan.results.some((row) => row.detail.includes("anonymous_weekly_week"))).toBe(true);
  });
  it("finds Monday across week and year boundaries", () => {
    expect(weekStart(Date.UTC(2026, 11, 7))).toBe("2026-12-07");
    expect(weekStart(Date.UTC(2026, 11, 6))).toBe("2026-11-30");
    expect(weekStart(Date.UTC(2027, 0, 1))).toBe("2026-12-28");
    expect(weekStart(Date.UTC(2027, 0, 4))).toBe("2027-01-04");
  });
  it("shares one ceiling across kinds and writes three rows per admission", async () => {
    const writes: number[][] = [];
    const observed = new Proxy(DB, { get(target, prop) {
      if (prop === "batch") return async (statements: D1PreparedStatement[]) => {
        const result = await target.batch(statements);
        writes.push(result.map((r) => r.meta.changes));
        return result;
      };
      const value = Reflect.get(target, prop, target);
      return typeof value === "function" ? value.bind(target) : value;
    } });
    expect((await admitAnonymous(observed, registry, "site", "view", "home", NOW, 1)).admitted).toBe(true);
    expect((await admitAnonymous(observed, registry, "site", "click", "link", NOW, 1)).admitted).toBe(false);
    expect(writes).toEqual([[1, 1, 1], [0, 0, 0]]);
    const rows = await DB.prepare("SELECT count FROM anonymous_weekly").all<{ count: number }>();
    const counters = await DB.prepare("SELECT count FROM counters WHERE key = 'aoa-site'").all<{ count: number }>();
    expect(rows.results).toEqual([{ count: 1 }]);
    expect(counters.results).toEqual([]);
    expect((await DB.prepare("SELECT count FROM anonymous_ceiling").all()).results).toEqual([{ count: 1 }, { count: 1 }]);
  });
  it("limits a burst per site and hour", async () => {
    const twoSites = { ...registry, SITES: JSON.stringify({ site: { hosts: ["site.example.test"], mode: "beacon", pages: ["home"], link_ids: { link: "home" } }, other: { hosts: ["other.example.test"], mode: "beacon", pages: ["home"], link_ids: { link: "home" } } }) };
    const results = [];
    for (let i = 0; i < 60; i++) results.push(await admitAnonymous(DB, twoSites, "site", "view", "home", NOW, 50));
    expect(results.filter((r) => r.admitted)).toHaveLength(13);
    expect(results.filter((r) => !r.admitted)).toHaveLength(47);
    expect((await admitAnonymous(DB, twoSites, "site", "view", "home", NOW + 3600000, 50)).admitted).toBe(true);
    expect((await admitAnonymous(DB, twoSites, "other", "view", "home", NOW, 50)).admitted).toBe(true);
  });
  it("reserves room in other shards after one shard reaches its cap", async () => {
    for (let i = 0; i < 15; i++) await admitAnonymous(DB, registry, "site", "click", "link", NOW, 50);
    expect((await admitAnonymous(DB, registry, "site", "click", "home", NOW, 50)).admitted).toBe(true);
    const rows = await DB.prepare("SELECT target_id, count FROM anonymous_weekly ORDER BY target_id").all();
    expect(rows.results).toEqual([{ target_id: "home", count: 1 }, { target_id: "link", count: 13 }]);
  });
  it("never exceeds the shared ceiling concurrently", async () => {
    const results = await Promise.all(Array.from({ length: 20 }, (_, i) => admitAnonymous(DB, registry, "site", i % 2 ? "view" : "click", "home", NOW, 3)));
    expect(results.filter((r) => r.admitted)).toHaveLength(2);
    const row = await DB.prepare("SELECT SUM(count) AS n FROM anonymous_weekly").first<{ n: number }>();
    expect(row!.n).toBe(2);
  });
  it("rolls back the admission if the aggregate fails", async () => {
    await DB.prepare("CREATE TRIGGER anonymous_test_fail BEFORE INSERT ON anonymous_weekly BEGIN SELECT RAISE(ABORT, 'test'); END").run();
    try { await expect(admitAnonymous(DB, registry, "site", "view", "home", NOW, 1)).rejects.toThrow(); }
    finally { await DB.prepare("DROP TRIGGER anonymous_test_fail").run(); }
    expect(await DB.prepare("SELECT count FROM anonymous_ceiling WHERE site = 'site~00'").first()).toBeNull();
  });
  it("refuses invalid identifiers before writes", async () => {
    for (const [site, kind, target] of [["BAD", "view", "home"], ["site", "other", "home"], ["site", "view", "../x"], ["unknown", "view", "home"], ["site", "view", "missing"], ["site", "click", "user-01hzzzzzzzzzzzzzzzzzzzzzzzzzzzzzz"], ["site", "view", "link"]]) {
      expect((await admitAnonymous(DB, registry, site!, kind as "view", target!, NOW, 2)).admitted).toBe(false);
    }
    expect((await DB.prepare("SELECT key FROM counters WHERE key LIKE 'aoa-%'").all()).results).toEqual([]);
    expect((await DB.prepare("SELECT * FROM anonymous_weekly").all()).results).toEqual([]);
  });
  it("keeps the cutoff day and honors the purge bound and query reserve", async () => {
    const old = weekStart(NOW - 98 * 86400000);
    const edge = weekStart(NOW - 90 * 86400000);
    for (let i = 0; i < 3; i++) await DB.prepare("INSERT INTO anonymous_weekly VALUES ('site', ?, 'view', ?, 1)").bind(old, `p${i}`).run();
    await DB.prepare("INSERT INTO anonymous_weekly VALUES ('site', ?, 'view', 'edge', 1)").bind(edge).run();
    expect(await purgeAnonymous(meteredDb(DB, new QueryMeter(12)), NOW)).toBe(0);
    expect(await purgeAnonymous(meteredDb(DB, new QueryMeter(100)), NOW, { batch: 2, maxBatches: 1 })).toBe(2);
    expect(await purgeAnonymous(meteredDb(DB, new QueryMeter(100)), NOW)).toBe(1);
    expect((await DB.prepare("SELECT target_id FROM anonymous_weekly").all()).results).toEqual([{ target_id: "edge" }]);
  });
  it("requires a meter and skips the weekly delete when no rows are expired", async () => {
    let deletes = 0;
    const observed = new Proxy(DB, { get(target, prop) {
      if (prop === "prepare") return (sql: string) => {
        if (sql.startsWith("DELETE FROM anonymous_weekly")) deletes++;
        return target.prepare(sql);
      };
      const value = Reflect.get(target, prop, target);
      return typeof value === "function" ? value.bind(target) : value;
    } });
    await DB.prepare("INSERT INTO anonymous_weekly VALUES ('site', '2020-01-06', 'view', 'old', 1)").run();
    expect(await purgeAnonymous(observed, NOW)).toBe(0);
    expect(deletes).toBe(0);
    expect(await purgeAnonymous(meteredDb(observed, new QueryMeter(100)), NOW)).toBe(1);
    await DB.prepare("INSERT INTO anonymous_weekly VALUES ('site', ?, 'view', 'recent', 1)").bind(weekStart(NOW)).run();
    expect(await purgeAnonymous(meteredDb(observed, new QueryMeter(100)), NOW)).toBe(0);
    expect(deletes).toBe(1);
  });
  it("retains only the current and previous day of ceiling state", async () => {
    for (const days of [2, 1, 0]) await admitAnonymous(DB, registry, "site", "view", "home", NOW - days * 86400000, 1);
    await purgeAnonymous(meteredDb(DB, new QueryMeter(100)), NOW);
    const rows = await DB.prepare("SELECT day FROM anonymous_ceiling ORDER BY day").all<{ day: string }>();
    expect(rows.results.map((row) => row.day)).toEqual([new Date(NOW - 86400000).toISOString().slice(0, 10), new Date(NOW - 86400000).toISOString().slice(0, 10), new Date(NOW).toISOString().slice(0, 10), new Date(NOW).toISOString().slice(0, 10)]);
    expect((await DB.prepare("SELECT key FROM counters WHERE key LIKE 'aoa-%'").all()).results).toEqual([]);
  });
  it("purges a full day of hourly ceiling rows while retaining recent days", async () => {
    for (let site = 0; site < MAX_SITES; site++) {
      for (let hour = 0; hour < 24; hour++) {
        for (let row = 0; row < 9; row++) {
          await DB.prepare("INSERT INTO anonymous_ceiling VALUES (?, '2026-12-04', 1)").bind(`s${site}~${hour}~${row}`).run();
        }
      }
    }
    await DB.prepare("INSERT INTO anonymous_ceiling VALUES ('site~00', '2026-12-05', 1)").run();
    await DB.prepare("INSERT INTO anonymous_ceiling VALUES ('site~00', '2026-12-06', 1)").run();
    for (let hour = 0; hour < 24; hour++) await purgeAnonymous(meteredDb(DB, new QueryMeter(100)), NOW);
    const rows = await DB.prepare("SELECT day FROM anonymous_ceiling ORDER BY day").all<{ day: string }>();
    expect(rows.results.map((row) => row.day)).toEqual(["2026-12-05", "2026-12-06"]);
  }, 30000);
  it("refuses collection outside on mode", async () => {
    for (const flag of [undefined, "", "off", "cleanup"]) {
      expect((await admitAnonymous(DB, { ...registry, ANON_COUNTS: flag }, "site", "view", "home", NOW, 1)).admitted).toBe(false);
    }
    expect((await DB.prepare("SELECT * FROM anonymous_ceiling").all()).results).toEqual([]);
  });
  it("reserves the maximum event writes and bounded hourly deletes", () => {
    expect(ANONYMOUS_CEILING_PURGE_BATCH).toBe(MAX_SITES * 9);
    expect(ANONYMOUS_PURGE_DAILY_WRITES).toBe(24 * (ANONYMOUS_PURGE_BATCH + ANONYMOUS_CEILING_PURGE_BATCH));
    expect(ANONYMOUS_DAILY_WRITES).toBe(MAX_SITES * 24 * 50 * 3 + ANONYMOUS_PURGE_DAILY_WRITES);
  });
});
