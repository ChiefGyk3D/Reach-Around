// SPDX-License-Identifier: Apache-2.0
import { env as testEnv } from "cloudflare:workers";
import { beforeEach, describe, expect, it } from "vitest";
import worker from "../../src/index";
import { CLAIM_PURGE_MAX_QUERIES, COUNTER_PURGE_BATCH, purgeOldCounters, reserveBudget, utcDay, utcHour } from "../../src/kit/limits";

const DB = testEnv.DB;
const DAY = 86_400_000;

async function rows(): Promise<string[]> {
  const r = await DB.prepare("SELECT key || '@' || day AS k FROM counters ORDER BY key, day").all<{ k: string }>();
  return r.results.map((x) => x.k);
}

beforeEach(async () => {
  await DB.prepare("DELETE FROM counters").run();
});

describe("counter purge", () => {
  it("is bounded: one run deletes at most the batch size", async () => {
    const now = Date.UTC(2027, 2, 14, 12);
    for (let i = 0; i < 5; i++) await reserveBudget(DB, `ts-${"a".repeat(39)}${i}`, "2027-03-01", 1);
    expect(await purgeOldCounters(DB, now, 2)).toBe(2);
    expect(await purgeOldCounters(DB, now, 2)).toBe(2);
    expect(await purgeOldCounters(DB, now, 2)).toBe(1);
    expect(await purgeOldCounters(DB, now, 2)).toBe(0);
  });
  it("the default batch is a positive bound", () => {
    expect(COUNTER_PURGE_BATCH).toBeGreaterThan(0);
    expect(COUNTER_PURGE_BATCH).toBeLessThanOrEqual(1000);
  });
});

describe("scheduled wiring", () => {
  function ctx() {
    const waits: Promise<unknown>[] = [];
    return { c: { waitUntil: (p: Promise<unknown>) => void waits.push(p), passThroughOnException() {} } as unknown as ExecutionContext, waits };
  }
  const limiter = { limit: async () => ({ success: true }) };
  const full = (extra: object = {}) => ({ DB, SITE_HOST: "x.example.test", LINK_IDS: "[]", CLICK_LIMITER: limiter, ...extra }) as never;

  it("the hourly cron purges single-use claims and route counters older than two days and keeps newer ones", async () => {
    const now = Date.now();
    const old = now - 5 * DAY;
    await reserveBudget(DB, `ts-${"b".repeat(40)}`, utcDay(old), 1);
    await reserveBudget(DB, "route-gate", utcHour(old), 10);
    await reserveBudget(DB, "route-view", utcHour(old), 10);
    await reserveBudget(DB, `ts-${"c".repeat(40)}`, utcDay(now), 1);
    await reserveBudget(DB, "route-gate", utcHour(now), 10);
    const { c, waits } = ctx();
    await worker.scheduled({ cron: "5 * * * *" } as ScheduledController, full(), c);
    await Promise.all(waits);
    const left = await rows();
    expect(left).toContain(`ts-${"c".repeat(40)}@${utcDay(now)}`);
    expect(left).toContain(`route-gate@${utcHour(now)}`);
    expect(left.some((k) => k.includes(utcDay(old)))).toBe(false);
  });

  it("purges two-day-old jt claims while keeping newer claims and other prefixes", async () => {
    const now = Date.now();
    const claim = `jt-${"d".repeat(40)}`;
    const gate = `ts-${"e".repeat(40)}`;
    const pow = `pw-${"f".repeat(40)}`;
    for (const age of [0, 1, 2]) await reserveBudget(DB, claim, utcDay(now - age * DAY), 1);
    for (const key of [gate, pow]) await reserveBudget(DB, key, utcDay(now - DAY), 1);
    const { c, waits } = ctx();
    await worker.scheduled({ cron: "5 * * * *" } as ScheduledController, full(), c);
    await Promise.all(waits);
    const left = await rows();
    expect(left).not.toContain(`${claim}@${utcDay(now - 2 * DAY)}`);
    for (const age of [0, 1]) expect(left).toContain(`${claim}@${utcDay(now - age * DAY)}`);
    for (const key of [gate, pow]) expect(left).toContain(`${key}@${utcDay(now - DAY)}`);
  });

  it("a failing claim purge does not stop the generic purge", async () => {
    const old = utcHour(Date.now() - 5 * DAY);
    await reserveBudget(DB, "route-gate", old, 10);
    const failing = new Proxy(DB, {
      get(target, prop) {
        if (prop === "prepare") return (sql: string) => {
          const statement = target.prepare(sql);
          if (!sql.includes("key >= 'jt-'")) return statement;
          const wrap = (st: D1PreparedStatement): D1PreparedStatement => new Proxy(st, {
            get(t, p) {
              if (p === "bind") return (...args: unknown[]) => wrap(t.bind(...args));
              if (p === "run") return async () => { throw new Error("claim purge failed"); };
              const value = Reflect.get(t, p, t);
              return typeof value === "function" ? value.bind(t) : value;
            },
          });
          return wrap(statement);
        };
        const value = Reflect.get(target, prop, target);
        return typeof value === "function" ? value.bind(target) : value;
      },
    });
    const { c, waits } = ctx();
    await worker.scheduled({ cron: "5 * * * *" } as ScheduledController, full({ DB: failing }), c);
    await expect(Promise.all(waits)).resolves.toBeDefined();
    expect(await rows()).not.toContain(`route-gate@${old}`);
  });

  it("reserves the last query for generic counters and caps claim queries", async () => {
    const now = Date.now();
    const generic = "route-reserved";
    const claim = `jt-${"a".repeat(40)}`;
    const genericDay = utcDay(now - 5 * DAY);
    const claimDay = utcDay(now - 2 * DAY);
    let sawOneRemaining = false;
    let sawSpareCapacity = false;

    for (let budget = 5; budget <= 40; budget++) {
      await DB.prepare("DELETE FROM counters").run();
      await reserveBudget(DB, generic, genericDay, 1);
      await reserveBudget(DB, claim, claimDay, 1);
      let used = 0;
      let beforePurges: number | undefined;
      let claimRuns = 0;
      const db = new Proxy(DB, {
        get(target, prop) {
          if (prop === "prepare") return (sql: string) => {
            const isClaim = sql.includes("key >= 'jt-'");
            const isGeneric = sql.includes("substr(day, 1, 10) < ?1");
            if ((isClaim || isGeneric) && beforePurges === undefined) beforePurges = used;
            const wrap = (st: D1PreparedStatement): D1PreparedStatement => new Proxy(st, {
              get(t, p) {
                if (p === "bind") return (...args: unknown[]) => wrap(t.bind(...args));
                if (p === "run" || p === "all" || p === "first" || p === "raw") return (...args: unknown[]) => {
                  used++;
                  if (isClaim) claimRuns++;
                  return (t[p] as (...a: unknown[]) => unknown).apply(t, args);
                };
                const value = Reflect.get(t, p, t);
                return typeof value === "function" ? value.bind(t) : value;
              },
            });
            return wrap(target.prepare(sql));
          };
          if (prop === "batch" || prop === "exec") return (...args: unknown[]) => {
            used++;
            return (target[prop] as (...a: unknown[]) => unknown).apply(target, args);
          };
          const value = Reflect.get(target, prop, target);
          return typeof value === "function" ? value.bind(target) : value;
        },
      });
      const { c, waits } = ctx();
      await worker.scheduled({ cron: "5 * * * *" } as ScheduledController, full({ DB: db, QUERY_BUDGET: String(budget) }), c);
      await Promise.all(waits);
      const remaining = budget - (beforePurges ?? budget);
      if (remaining === 1) {
        sawOneRemaining = true;
        expect(await rows()).not.toContain(`${generic}@${genericDay}`);
        expect(await rows()).toContain(`${claim}@${claimDay}`);
        expect(claimRuns).toBe(0);
      }
      if (remaining >= 3) {
        sawSpareCapacity = true;
        expect(claimRuns).toBeGreaterThan(0);
        expect(claimRuns).toBeLessThanOrEqual(CLAIM_PURGE_MAX_QUERIES);
      }
    }
    expect(sawOneRemaining).toBe(true);
    expect(sawSpareCapacity).toBe(true);
  });

  it("a tiny QUERY_BUDGET never throws", async () => {
    await reserveBudget(DB, "route-gate", utcHour(Date.now() - 5 * DAY), 10);
    const { c, waits } = ctx();
    await worker.scheduled({ cron: "5 * * * *" } as ScheduledController, full({ QUERY_BUDGET: "5" }), c);
    await expect(Promise.all(waits)).resolves.toBeDefined();
  });

  it("the live-poller cron never touches counters", async () => {
    await reserveBudget(DB, "route-gate", utcHour(Date.now() - 5 * DAY), 10);
    const { c, waits } = ctx();
    const db = { prepare: () => { throw new Error("DB must not be touched"); }, batch: () => { throw new Error("DB must not be touched"); } };
    await worker.scheduled({ cron: "*/2 * * * *" } as ScheduledController, full({ DB: db }), c);
    await Promise.all(waits);
    expect((await rows()).length).toBe(1);
  });
});
