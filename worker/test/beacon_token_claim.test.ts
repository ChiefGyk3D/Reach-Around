// SPDX-License-Identifier: Apache-2.0
import { env } from "cloudflare:workers";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { claimBeaconToken } from "../src/beaconclaim";

const db = env.DB;
const iat = Date.parse("2026-12-08T23:59:59Z") / 1000;
const budgetKey = "tokenclaimtest";
const bucket = "2026-12-08T23";
const claim = (jti: string, cap = 2, issued = iat) => claimBeaconToken(db, jti, issued, budgetKey, bucket, cap);
const rows = () => db.prepare("SELECT key, day, count FROM counters WHERE key LIKE 'jt-%' OR key = ?1 ORDER BY key, day")
  .bind(budgetKey).all<{ key: string; day: string; count: number }>();

beforeEach(async () => {
  await db.prepare("DELETE FROM counters WHERE key LIKE 'jt-%' OR key = ?1").bind(budgetKey).run();
});

describe("beacon token claims", () => {
  it("claims once and stores only the hashed identifier", async () => {
    const jti = "raw-token-identifier";
    expect(await claim(jti)).toBe(true);
    expect(await claim(jti)).toBe(false);
    const all = await db.prepare("SELECT key, day, count FROM counters").all();
    const stored = (await rows()).results.filter((row) => row.key.startsWith("jt-"));
    expect(stored).toHaveLength(1);
    expect(stored[0]!.key).toMatch(/^jt-[0-9a-f]{40}$/);
    expect(JSON.stringify(all.results)).not.toContain(jti);
  });
  it("admits exactly one parallel claim", async () => {
    expect((await Promise.all([claim("parallel"), claim("parallel")])).sort()).toEqual([false, true]);
    expect((await rows()).results.filter((row) => row.key.startsWith("jt-"))).toHaveLength(1);
  });
  it("enforces the cap and leaves rows unchanged on replay at the cap", async () => {
    expect(await claim("one")).toBe(true);
    expect(await claim("two")).toBe(true);
    expect(await claim("three")).toBe(false);
    const before = (await rows()).results;
    expect(before.filter((row) => row.key.startsWith("jt-"))).toHaveLength(2);
    expect(before.find((row) => row.key === budgetKey)).toEqual({ key: budgetKey, day: bucket, count: 2 });
    expect(await claim("one")).toBe(false);
    expect((await rows()).results).toEqual(before);
  });
  it("uses the issue day across midnight", async () => {
    expect(await claim("before-midnight")).toBe(true);
    expect(await claim("after-midnight", 2, iat + 2)).toBe(true);
    const days = (await rows()).results.filter((row) => row.key.startsWith("jt-")).map((row) => row.day).sort();
    expect(days).toEqual(["2026-12-08", "2026-12-09"]);
  });
  it("returns false when the database fails", async () => {
    const prepare = vi.fn(() => { throw new Error("database failure"); });
    const failing = new Proxy(db, { get(target, prop) {
      if (prop === "prepare") return prepare;
      return Reflect.get(target, prop, target);
    } });
    expect(await claimBeaconToken(failing, "failure", iat, budgetKey, bucket, 2)).toBe(false);
    expect(prepare).toHaveBeenCalledOnce();
  });
  it("returns false for a missing batch result or changes metadata", async () => {
    for (const result of [[], [{}], [{ meta: {} }]]) {
      const mocked = new Proxy(db, { get(target, prop) {
        if (prop === "batch") return vi.fn(async () => result);
        const value = Reflect.get(target, prop, target);
        return typeof value === "function" ? value.bind(target) : value;
      } });
      expect(await claimBeaconToken(mocked, "missing-meta", iat, budgetKey, bucket, 2)).toBe(false);
    }
  });
});
