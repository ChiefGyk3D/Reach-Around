// SPDX-License-Identifier: Apache-2.0
import { beforeEach, describe, expect, it } from "vitest";
import { BEACON_CLOCK_SKEW_SECONDS, BEACON_TTL_SECONDS } from "../../src/beacon";
import { meteredDb, QueryMeter } from "../../src/d1budget";
import worker, { TOKEN_CLAIM_FIRST_MIN_BUDGET } from "../../src/index";
import {
  purgeOldTokenClaims, reserveBudget, TOKEN_CLAIM_KEEP_DAYS, TOKEN_CLAIM_PURGE_BATCH,
  TOKEN_CLAIM_PURGE_CAPACITY_PER_DAY, TOKEN_CLAIM_PURGE_MAX_QUERIES, TOKEN_CLAIM_PURGE_STATEMENTS_PER_QUERY,
} from "../../src/kit/limits";
import { POW_CLOCK_SKEW_SECONDS, POW_TTL_SECONDS } from "../../src/pow";
import { clearCounters, counterGet, counterSet } from "../counters";
import { clearAll, DB } from "../views/helpers";

const DAY = 86_400_000;
const dayD = Date.UTC(2027, 2, 1);
const cutoffTime = dayD + 2 * DAY;
const sql = "DELETE FROM token_claim WHERE (day, kind, id) IN (SELECT day, kind, id FROM token_claim WHERE day < ?1 ORDER BY day, kind, id LIMIT ?2)";

async function seed(kind: string, count: number, day: string) {
  await DB.prepare(
    "WITH RECURSIVE ids(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM ids WHERE i < ?1) " +
    "INSERT INTO token_claim(day, kind, id) SELECT ?2, ?3, printf('%040x', i) FROM ids",
  ).bind(count, day, kind).run();
}

beforeEach(async () => { await clearCounters(DB); });

describe("shared token claim purge", () => {
  it("keeps all three kinds until D+2 UTC and leaves hourly budgets alone", async () => {
    const keys = ["jt", "pw", "ts"].map((kind) => `${kind}-${"a".repeat(40)}`);
    for (const key of keys) {
      for (const day of ["2027-03-01", "2027-03-02", "2027-03-03"]) await counterSet(DB, key, day, 1);
    }
    await reserveBudget(DB, "pw-hour", "2027-03-01T23", 1);
    expect(await purgeOldTokenClaims(DB, cutoffTime - 1)).toBe(0);
    expect(await purgeOldTokenClaims(DB, cutoffTime)).toBe(3);
    for (const key of keys) {
      expect(await counterGet(DB, key, "2027-03-01")).toBe(0);
      expect(await counterGet(DB, key, "2027-03-02")).toBe(1);
      expect(await counterGet(DB, key, "2027-03-03")).toBe(1);
    }
    expect(await counterGet(DB, "pw-hour", "2027-03-01T23")).toBe(1);
  });

  it("retains even the last second of D beyond beacon, proof and Turnstile expiry", () => {
    expect(TOKEN_CLAIM_KEEP_DAYS).toBe(1);
    const latest = (dayD + DAY) / 1000 - 1;
    for (const lifetime of [BEACON_TTL_SECONDS + BEACON_CLOCK_SKEW_SECONDS, POW_TTL_SECONDS + POW_CLOCK_SKEW_SECONDS, 10 * 60]) {
      expect(cutoffTime / 1000 - latest - lifetime).toBeGreaterThan(23 * 3600);
    }
  });

  it("bounds work and validates time", async () => {
    for (const n of [0, -1, 1.5, NaN]) {
      await expect(purgeOldTokenClaims(DB, dayD, n)).rejects.toThrow(RangeError);
      await expect(purgeOldTokenClaims(DB, dayD, 1, n)).rejects.toThrow(RangeError);
      await expect(purgeOldTokenClaims(DB, dayD, 1, 1, n)).rejects.toThrow(RangeError);
    }
    await expect(purgeOldTokenClaims(DB, dayD, TOKEN_CLAIM_PURGE_BATCH + 1)).rejects.toThrow(RangeError);
    await expect(purgeOldTokenClaims(DB, dayD, 1, TOKEN_CLAIM_PURGE_MAX_QUERIES + 1)).rejects.toThrow(RangeError);
    await expect(purgeOldTokenClaims(DB, dayD, 1, 1, TOKEN_CLAIM_PURGE_STATEMENTS_PER_QUERY + 1)).rejects.toThrow(RangeError);
    for (const now of [-1, NaN, Infinity, Date.UTC(10000, 0)]) await expect(purgeOldTokenClaims(DB, now)).rejects.toThrow(RangeError);
  });

  it("drains a mixed backlog in bounded calls and stops on short and empty batches", async () => {
    await seed("pw", 501, "2027-02-27");
    await seed("jt", 6000, "2027-02-28");
    await seed("ts", 7000, "2027-03-01");
    const meter = new QueryMeter(5);
    const db = meteredDb(DB, meter);
    expect(await purgeOldTokenClaims(db, cutoffTime)).toBe(12_000);
    expect(meter.used).toBe(3);
    expect(await purgeOldTokenClaims(db, cutoffTime)).toBe(1501);
    expect(meter.used).toBe(4);
    expect(await purgeOldTokenClaims(db, cutoffTime)).toBe(0);
    expect(meter.used).toBe(5);
    expect(TOKEN_CLAIM_PURGE_CAPACITY_PER_DAY).toBeGreaterThanOrEqual(7347 * 24 + 28_800 + 24_000);
  });

  it("propagates a second batch failure and keeps the first deletion", async () => {
    await seed("pw", 2, "2027-03-01");
    const db = meteredDb(DB, new QueryMeter(1));
    await expect(purgeOldTokenClaims(db, cutoffTime, 1, 2, 1)).rejects.toThrow("query budget exceeded");
    expect(await purgeOldTokenClaims(DB, cutoffTime)).toBe(1);
  });

  it("uses the leading primary key range with no scan", async () => {
    const db = {
      prepare(query: string) {
        expect(query).toBe(sql);
        return DB.prepare(query);
      },
      batch: DB.batch.bind(DB),
    } as D1Database;
    await purgeOldTokenClaims(db, cutoffTime);
    const plan = await DB.prepare(`EXPLAIN QUERY PLAN ${sql}`).bind("2027-03-02", 10).all<{ detail: string }>();
    expect(plan.results.some(({ detail }) => /SCAN token_claim/i.test(detail))).toBe(false);
    expect(plan.results.some(({ detail }) => /TEMP B-TREE/i.test(detail))).toBe(false);
    expect(plan.results.some(({ detail }) => /SEARCH token_claim.*day<\?/i.test(detail))).toBe(true);
  });

  it("gets three batches on consecutive full-meter runs with a view backlog", async () => {
    expect(TOKEN_CLAIM_FIRST_MIN_BUDGET).toBe(15);
    await clearAll();
    await seed("pw", 24_000, "2020-01-01");
    const today = Math.floor(Date.now() / DAY) * DAY;
    await DB.prepare(
      "WITH RECURSIVE ids(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM ids WHERE i < 22000) " +
      "INSERT INTO view_events(ts,page,src_kind,bot_class,reason) " +
      "SELECT ?1 - (i % 60 + 30)*86400000,'home','d','h','ok' FROM ids",
    ).bind(today).run();
    let views = 22_000;
    for (const remaining of [12_000, 0]) {
      const meter = new QueryMeter(41);
      const pending: Promise<unknown>[] = [];
      const ctx = { waitUntil: (p: Promise<unknown>) => void pending.push(p) } as unknown as ExecutionContext;
      const env = { DB: meteredDb(DB, meter), QUERY_BUDGET: "40" };
      await worker.scheduled({} as ScheduledController, env as never, ctx);
      await Promise.all(pending);
      expect(meter.used).toBe(40);
      expect(await DB.prepare("SELECT COUNT(*) AS n FROM token_claim").first<number>("n")).toBe(remaining);
      const next = await DB.prepare("SELECT COUNT(*) AS n FROM view_events").first<number>("n");
      expect(next).toBeGreaterThan(0);
      expect(next).toBeLessThan(views);
      views = next!;
    }
  }, 30_000);
});
