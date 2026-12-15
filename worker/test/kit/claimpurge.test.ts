// SPDX-License-Identifier: Apache-2.0
import { env as testEnv } from "cloudflare:workers";
import { beforeEach, describe, expect, it } from "vitest";
import { BEACON_CLOCK_SKEW_SECONDS, BEACON_TTL_SECONDS } from "../../src/beacon";
import { CLAIM_KEEP_DAYS, CLAIM_PURGE_BATCH, CLAIM_PURGE_MAX_QUERIES, purgeOldClaims, reserveBudget } from "../../src/kit/limits";
import { clearCounters, counterRows, counterSet } from "../counters";

const DB = testEnv.DB;
const DAY = 86_400_000;
const dayD = Date.UTC(2027, 2, 1);
const sql = "DELETE FROM token_claim WHERE (day, kind, id) IN (SELECT day, kind, id FROM token_claim WHERE kind = 'jt' AND day < ?1 LIMIT ?2)";

// A claim id is 40 hex characters; the tests write one letter repeated, and rows() shows it as one letter.
const id = (c: string) => c.repeat(40);
const claim = (kind: string, c: string, day: string) => counterSet(DB, `${kind}-${id(c)}`, day, 1);
async function rows(): Promise<string[]> {
  return (await counterRows(DB)).map((row) => `${row.key.replace(/[0-9a-f]{40}/, (m) => m[0]!)}@${row.day}`);
}

beforeEach(async () => { await clearCounters(DB); });

describe("claim purge", () => {
  it("deletes old claims and keeps today and yesterday", async () => {
    for (const day of ["2027-03-01", "2027-03-02", "2027-03-03"]) await claim("jt", "a", day);
    expect(await purgeOldClaims(DB, dayD + 2 * DAY)).toBe(1);
    expect(await rows()).toEqual(["jt-a@2027-03-02", "jt-a@2027-03-03"]);
  });

  it("never touches pw-, ts- or hour rows even when old", async () => {
    for (const kind of ["pw", "ts", "jt"]) await claim(kind, "a", "2027-03-01");
    await reserveBudget(DB, "jt-hour", "2027-03-01T23", 1);
    expect(await purgeOldClaims(DB, dayD + 3 * DAY)).toBe(1);
    expect(await rows()).toEqual(["jt-hour@2027-03-01T23", "pw-a@2027-03-01", "ts-a@2027-03-01"]);
  });

  it("keeps the last second of day D at D+1 00:15 and deletes it at D+2", async () => {
    await claim("jt", "c", "2027-03-01");
    expect(await purgeOldClaims(DB, dayD + DAY + 15 * 60_000)).toBe(0);
    expect(await rows()).toEqual(["jt-c@2027-03-01"]);
    expect(await purgeOldClaims(DB, dayD + 2 * DAY)).toBe(1);
  });

  it("retains claims more than an hour beyond token lifetime and skew", () => {
    expect(CLAIM_KEEP_DAYS * DAY / 1000 - BEACON_TTL_SECONDS - BEACON_CLOCK_SKEW_SECONDS).toBeGreaterThan(3600);
  });

  it("purges only after expiry for every token issued on the day", () => {
    const latestIat = (dayD + DAY) / 1000 - 1;
    const earliestPurge = (dayD + (CLAIM_KEEP_DAYS + 1) * DAY) / 1000;
    expect(earliestPurge).toBeGreaterThan(latestIat + BEACON_TTL_SECONDS);
  });

  it("bounds batch and query counts and validates time", async () => {
    for (const batch of [0, -1, 1.5, CLAIM_PURGE_BATCH + 1, NaN]) await expect(purgeOldClaims(DB, dayD, batch)).rejects.toThrow(RangeError);
    for (const count of [0, -1, 1.5, CLAIM_PURGE_MAX_QUERIES + 1, NaN]) await expect(purgeOldClaims(DB, dayD, 1, count)).rejects.toThrow(RangeError);
    await expect(purgeOldClaims(DB, -1)).rejects.toThrow(RangeError);
    expect(await purgeOldClaims(DB, dayD, 1, 1)).toBe(0);
  });

  it("stops on a short batch", async () => {
    await claim("jt", "a", "2027-03-01");
    let calls = 0;
    const db = { prepare: (query: string) => { calls++; return DB.prepare(query); } } as D1Database;
    expect(await purgeOldClaims(db, dayD + 2 * DAY, 2, 2)).toBe(1);
    expect(calls).toBe(1);
  });

  it("propagates a second query failure and keeps the first deletion", async () => {
    for (const c of ["a", "b"]) await claim("jt", c, "2027-03-01");
    let calls = 0;
    const db = { prepare: (query: string) => {
      calls++;
      if (calls === 2) return { bind: () => ({ run: async () => { throw new Error("budget exceeded"); } }) };
      return DB.prepare(query);
    } } as unknown as D1Database;
    await expect(purgeOldClaims(db, dayD + 2 * DAY, 1, 2)).rejects.toThrow("budget exceeded");
    expect(calls).toBe(2);
    expect(await rows()).toEqual(["jt-b@2027-03-01"]);
  });

  it("uses the primary key range", async () => {
    const result = await DB.prepare(`EXPLAIN QUERY PLAN ${sql}`).bind("2027-03-02", 10).all<{ detail: string }>();
    expect(result.results.some((row) => /SCAN token_claim/i.test(row.detail))).toBe(false);
    expect(result.results.some((row) => /SEARCH token_claim/i.test(row.detail))).toBe(true);
  });
});
