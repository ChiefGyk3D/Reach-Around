// SPDX-License-Identifier: Apache-2.0
import { env } from "cloudflare:workers";
import { beforeEach, describe, expect, it } from "vitest";
import { admitAnonymous, purgeAnonymous, ANONYMOUS_DAILY_WRITES, ANONYMOUS_PURGE_BATCH } from "../src/anonymous";
import { MAX_SITES } from "../src/sites";
import { purgeOldCounters } from "../src/kit/limits";
import { QueryMeter, meteredDb } from "../src/d1budget";

import migration from "../migrations/0023_anonymous_daily.sql?raw";

const DB = env.DB;
const NOW = Date.UTC(2026, 11, 6);
beforeEach(async () => {
  await DB.prepare("DELETE FROM anonymous_daily").run();
  await DB.prepare("DELETE FROM counters WHERE key LIKE 'aoa-%'").run();
});

describe("anonymous counts", () => {
  it("creates only the five allowed columns", () => {
    const body = migration.match(/CREATE TABLE IF NOT EXISTS anonymous_daily \(([\s\S]*?)\n\)/)![1]!;
    const columns = body.split("\n").map((line) => line.trim()).filter((line) => line && !line.startsWith("PRIMARY KEY"));
    expect(columns.map((line) => line.split(/\s+/)[0])).toEqual(["site", "day", "kind", "target_id", "count"]);
  });
  it("shares one ceiling across kinds and writes exactly two rows per admission", async () => {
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
    expect((await admitAnonymous(observed, "site", "view", "home", NOW, 1)).admitted).toBe(true);
    expect((await admitAnonymous(observed, "site", "click", "link", NOW, 1)).admitted).toBe(false);
    expect(writes).toEqual([[1, 1], [0, 0]]);
    const rows = await DB.prepare("SELECT count FROM anonymous_daily").all<{ count: number }>();
    const counters = await DB.prepare("SELECT count FROM counters WHERE key = 'aoa-site'").all<{ count: number }>();
    expect(rows.results).toEqual([{ count: 1 }]);
    expect(counters.results).toEqual([{ count: 1 }]);
  });
  it("never exceeds the shared ceiling concurrently", async () => {
    const results = await Promise.all(Array.from({ length: 20 }, (_, i) => admitAnonymous(DB, "site", i % 2 ? "view" : "click", "home", NOW, 3)));
    expect(results.filter((r) => r.admitted)).toHaveLength(3);
    const row = await DB.prepare("SELECT SUM(count) AS n FROM anonymous_daily").first<{ n: number }>();
    expect(row!.n).toBe(3);
  });
  it("rolls back the admission if the aggregate fails", async () => {
    await DB.prepare("CREATE TRIGGER anonymous_test_fail BEFORE INSERT ON anonymous_daily BEGIN SELECT RAISE(ABORT, 'test'); END").run();
    try { await expect(admitAnonymous(DB, "site", "view", "home", NOW, 1)).rejects.toThrow(); }
    finally { await DB.prepare("DROP TRIGGER anonymous_test_fail").run(); }
    expect(await DB.prepare("SELECT count FROM counters WHERE key = 'aoa-site'").first()).toBeNull();
  });
  it("refuses invalid identifiers before writes", async () => {
    for (const [site, kind, target] of [["BAD", "view", "home"], ["site", "other", "home"], ["site", "view", "../x"]]) {
      expect((await admitAnonymous(DB, site!, kind as "view", target!, NOW, 2)).admitted).toBe(false);
    }
    expect((await DB.prepare("SELECT key FROM counters WHERE key LIKE 'aoa-%'").all()).results).toEqual([]);
    expect((await DB.prepare("SELECT * FROM anonymous_daily").all()).results).toEqual([]);
  });
  it("keeps the cutoff day and honors the purge bound and query reserve", async () => {
    const old = new Date(NOW - 91 * 86400000).toISOString().slice(0, 10);
    const edge = new Date(NOW - 90 * 86400000).toISOString().slice(0, 10);
    for (let i = 0; i < 3; i++) await DB.prepare("INSERT INTO anonymous_daily VALUES ('site', ?, 'view', ?, 1)").bind(old, `p${i}`).run();
    await DB.prepare("INSERT INTO anonymous_daily VALUES ('site', ?, 'view', 'edge', 1)").bind(edge).run();
    expect(await purgeAnonymous(meteredDb(DB, new QueryMeter(12)), NOW)).toBe(0);
    expect(await purgeAnonymous(DB, NOW, { batch: 2, maxBatches: 1 })).toBe(2);
    expect(await purgeAnonymous(DB, NOW)).toBe(1);
    expect((await DB.prepare("SELECT target_id FROM anonymous_daily").all()).results).toEqual([{ target_id: "edge" }]);
  });
  it("expires admission counters using the existing counter retention", async () => {
    await admitAnonymous(DB, "site", "view", "home", NOW - 4 * 86400000, 1);
    await admitAnonymous(DB, "site", "view", "home", NOW, 1);
    await purgeOldCounters(DB, NOW);
    const rows = await DB.prepare("SELECT day FROM counters WHERE key = 'aoa-site'").all<{ day: string }>();
    expect(rows.results).toEqual([{ day: new Date(NOW).toISOString().slice(0, 10) }]);
  });
  it("reserves the maximum event writes and bounded hourly deletes", () => {
    expect(ANONYMOUS_DAILY_WRITES).toBe(MAX_SITES * 1000 * 2 + 24 * ANONYMOUS_PURGE_BATCH);
  });
});
