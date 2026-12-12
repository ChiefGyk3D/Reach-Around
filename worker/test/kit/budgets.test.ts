// SPDX-License-Identifier: Apache-2.0
import { env as testEnv } from "cloudflare:workers";
import { beforeEach, describe, expect, it } from "vitest";
import {
  DEFAULTS,
  claimGateUnit,
  KitLimitsError,
  PURGE_RESERVE,
  PAGE_VIEW_DAILY_WRITES,
  CLICK_DAILY_WRITES,
  FUNNEL_DAILY_WRITES,
  COMBINED_MARGIN,
  combinedDailyWrites,
  resetEventCapCache,
  WRITES_PER_OP,
  loadKitLimits,
  recordKitEventCapped,
  reserveAlert,
  reserveRoute,
  reserveSend,
  worstCaseDailyWrites,
  worstCaseStorageBytes,
} from "../../src/kit/budgets";
import { upsertLead } from "../../src/kit/leads";
import { mintClaimDailyWrites, pageViewDailyWrites } from "../../src/pvlimits";

const DB = testEnv.DB;
// Leads and kit events live in their own database (issue #772); counters stay in DB.
const LEADS = testEnv.LEADS_DB;
const T0 = Date.UTC(2027, 2, 14, 5, 30);
const HOUR = 3_600_000;

beforeEach(async () => {
  resetEventCapCache();
  await DB.prepare("DELETE FROM counters").run();
  await LEADS.prepare("DELETE FROM kit_events").run();
  await LEADS.prepare("DELETE FROM leads").run();
});

const L = (e: Record<string, unknown> = {}) => loadKitLimits(e as never);

describe("loadKitLimits", () => {
  it("returns the cutover defaults", () => {
    const c = L();
    expect(c.routeGatePerHour).toBe(150);
    expect(c.routeViewPerHour).toBe(300);
    expect(c.maxLeads).toBe(5000);
    expect(c.dailySendBudget).toBe(0);
    expect(c.dailyAlertBudget).toBe(20);
    expect(c.warnings).toEqual([]);
    expect(DEFAULTS.maxLeads).toBe(5000);
  });
  it("treats empty and unset alike", () => {
    expect(L({ MAX_LEADS: "", ROUTE_BUDGET_GATE: undefined }).maxLeads).toBe(5000);
  });
  it("accepts in-range values and the boundaries", () => {
    const c = L({ ROUTE_BUDGET_GATE: "0", ROUTE_BUDGET_VIEW: "100000", MAX_LEADS: "1", MAX_KIT_EVENTS: "1", DAILY_ALERT_BUDGET: "0", DAILY_SEND_BUDGET: "0", D1_DAILY_WRITE_QUOTA: "10000000" });
    expect([c.routeGatePerHour, c.routeViewPerHour, c.maxLeads]).toEqual([0, 100_000, 1]);
  });
  it.each([
    ["ROUTE_BUDGET_GATE", "-1"],
    ["ROUTE_BUDGET_GATE", "100001"],
    ["ROUTE_BUDGET_VIEW", "999999999999999999999"],
    ["ROUTE_BUDGET_VIEW", "1e3"],
    ["ROUTE_BUDGET_VIEW", "0x10"],
    ["ROUTE_BUDGET_VIEW", " 5"],
    ["ROUTE_BUDGET_VIEW", "5 "],
    ["ROUTE_BUDGET_VIEW", "5.0"],
    ["ROUTE_BUDGET_VIEW", "+5"],
    ["ROUTE_BUDGET_VIEW", "NaN"],
    ["ROUTE_BUDGET_VIEW", "Infinity"],
    ["ROUTE_BUDGET_VIEW", "٥"],
    ["MAX_LEADS", "0"],
    ["MAX_LEADS", "50001"],
    ["MAX_KIT_EVENTS", "0"],
    ["MAX_KIT_EVENTS", "500001"],
    ["DAILY_ALERT_BUDGET", "1001"],
    ["DAILY_SEND_BUDGET", "-0"],
    ["D1_DAILY_WRITE_QUOTA", "999"],
    ["D1_DAILY_WRITE_QUOTA", "1000000000"],
    ["D1_DAILY_WRITE_QUOTA", "10000000000"],
  ])("rejects %s=%j and names only the variable", (name, value) => {
    try {
      L({ [name]: value });
      throw new Error("did not throw");
    } catch (e) {
      expect(e).toBeInstanceOf(KitLimitsError);
      expect((e as KitLimitsError).fields).toEqual([name]);
      expect((e as Error).message).not.toContain(value.trim() === "" ? "\u0000" : value);
    }
  });
  it.each([5, true, null, {}, [], ["5"], Symbol.for("x")])("rejects a non-string %s", (v) => {
    expect(() => L({ MAX_LEADS: v })).toThrow(KitLimitsError);
  });
  it("lists every bad variable at once", () => {
    try {
      L({ MAX_LEADS: "x", ROUTE_BUDGET_GATE: "y" });
    } catch (e) {
      expect((e as KitLimitsError).fields).toEqual(["ROUTE_BUDGET_GATE", "MAX_LEADS"]);
    }
  });
  it("the quota boundaries parse: 1000 is the minimum (too small to hold the defaults), 999999999 the maximum", () => {
    expect(() => L({ D1_DAILY_WRITE_QUOTA: "1000" })).toThrow(KitLimitsError);
    expect(L({ D1_DAILY_WRITE_QUOTA: "999999999" }).d1DailyWriteQuota).toBe(999_999_999);
  });
  it("refuses a configuration whose COMBINED worst case exceeds the quota, naming the quota", () => {
    expect(() => L({ ROUTE_BUDGET_GATE: "100000" })).toThrow(KitLimitsError);
    try {
      L({ ROUTE_BUDGET_VIEW: "100000" });
      throw new Error("did not throw");
    } catch (e) {
      expect((e as KitLimitsError).fields).toEqual(["D1_DAILY_WRITE_QUOTA"]);
    }
  });
  it("the default quota is the paid plan's included rows written a month over 31 days, rounded down", () => {
    expect(DEFAULTS.d1DailyWriteQuota).toBe(1_600_000);
    expect(Math.floor(50_000_000 / 31)).toBeGreaterThanOrEqual(DEFAULTS.d1DailyWriteQuota);
    expect(L().d1DailyWriteQuota).toBe(1_600_000);
  });
  it("the claim rows grow with the gate budget: one more row per unit, 24 hours", () => {
    const a = worstCaseDailyWrites(L({ ROUTE_BUDGET_GATE: "150" }));
    const b = worstCaseDailyWrites(L({ ROUTE_BUDGET_GATE: "151" }));
    expect(b - a).toBe(24 * (WRITES_PER_OP.gate + WRITES_PER_OP.claim + WRITES_PER_OP.claimDelete));
    expect(worstCaseDailyWrites(L({ ROUTE_BUDGET_GATE: "0" }))).toBe(49_640 - 24 * 150 * (WRITES_PER_OP.gate + WRITES_PER_OP.claim + WRITES_PER_OP.claimDelete));
  });
  it("the kit alone fits, but kit plus page views, clicks and margin does not: refused", () => {
    const configured = L({ ROUTE_BUDGET_GATE: "13000", D1_DAILY_WRITE_QUOTA: "999999999" });
    const kitOnly = worstCaseDailyWrites(configured);
    const combined = combinedDailyWrites(configured, pageViewDailyWrites({}) + mintClaimDailyWrites({}));
    const quota = Math.floor((kitOnly + combined) / 2);
    expect(kitOnly).toBeLessThan(quota);
    expect(combined).toBeGreaterThan(quota);
    expect(() => L({ ROUTE_BUDGET_GATE: "13000", D1_DAILY_WRITE_QUOTA: String(quota) })).toThrow(KitLimitsError);
    // exact boundary: the combined figure equal to the quota passes, one above fails
    const q = combinedDailyWrites(L(), pageViewDailyWrites({}) + mintClaimDailyWrites({}));
    expect(() => L({ D1_DAILY_WRITE_QUOTA: String(q) })).not.toThrow();
    expect(() => L({ D1_DAILY_WRITE_QUOTA: String(q - 1) })).toThrow(KitLimitsError);
  });
  it("a raised quota lets the same budgets pass", () => {
    expect(() => L({ ROUTE_BUDGET_GATE: "100000", D1_DAILY_WRITE_QUOTA: "999999999" })).not.toThrow();
  });
  it("the warnings contract says 80 percent, like the code and the docs", async () => {
    const src = (await import("../../src/kit/budgets.ts?raw")).default as string;
    expect(src).not.toContain("above 70 percent");
  });
  it("warns above 80 percent of the quota", () => {
    // gate 6000/h adds 24 x (6000 - 150) x (5 + 1 claim row + 1 claim delete) to the default figure: between 80 and 100 percent of 1600000
    const c = L({ ROUTE_BUDGET_GATE: "6000" });
    expect(combinedDailyWrites(c)).toBe(377_841 + 24 * 5850 * (WRITES_PER_OP.gate + WRITES_PER_OP.claim + WRITES_PER_OP.claimDelete) + FUNNEL_DAILY_WRITES);
    expect(c.warnings).toEqual(["combined worst-case daily D1 writes are above 80 percent of D1_DAILY_WRITE_QUOTA"]);
    expect(L().warnings).toEqual([]);
  });
});

describe("worstCaseDailyWrites", () => {
  it("spells out the default arithmetic", () => {
    const c = L();
    // Each solved challenge also writes one single-use claim row (#650), at most one per gate unit.
    const expected =
      24 * (150 * WRITES_PER_OP.gate + 300 * WRITES_PER_OP.view) + 24 * 150 * WRITES_PER_OP.claim + 24 * 150 * WRITES_PER_OP.claimDelete + 20 * 1 + 20 * WRITES_PER_OP.inquiry + 0 * 7 + PURGE_RESERVE;
    expect(worstCaseDailyWrites(c)).toBe(expected);
    expect(WRITES_PER_OP.claim).toBe(1);
    expect(WRITES_PER_OP.claimDelete).toBe(1);
    expect(expected).toBe(49_640);
    expect(expected).toBeLessThan(c.d1DailyWriteQuota);
  });
  it("combines kit, page views, clicks and a margin into one figure under the quota", () => {
    const c = L();
    expect(PAGE_VIEW_DAILY_WRITES).toBe(22_700);
    expect(combinedDailyWrites(c)).toBe(worstCaseDailyWrites(c) + 22_700 + CLICK_DAILY_WRITES + FUNNEL_DAILY_WRITES + COMBINED_MARGIN);
    // 49640 kit (with 3600 claim rows and their 3600 deletes, #1169) + 22700 page views + 300501 clicks (ceiling, dropped-count cap, setup flag) + 5000 margin
    expect(CLICK_DAILY_WRITES).toBe(300_501);
    expect(combinedDailyWrites(c)).toBe(377_841 + FUNNEL_DAILY_WRITES);
    expect(combinedDailyWrites(c)).toBeLessThan(c.d1DailyWriteQuota * 0.8);
  });
  it("storage worst case is far under the 500 MB database limit at the defaults", () => {
    expect(worstCaseStorageBytes(L())).toBeLessThan(100 * 1024 * 1024);
  });
});

describe("reserveRoute", () => {
  const env = (e: Record<string, unknown> = {}) => ({ DB, ...e }) as never;
  it("grants exactly the hourly limit then refuses", async () => {
    const e = env({ ROUTE_BUDGET_GATE: "3" });
    const r = [];
    for (let i = 0; i < 5; i++) r.push(await reserveRoute(e, "gate", T0));
    expect(r).toEqual([true, true, true, false, false]);
  });
  it("fifty concurrent requests with limit 5 grant exactly five", async () => {
    const e = env({ ROUTE_BUDGET_VIEW: "5" });
    const r = await Promise.all(Array.from({ length: 50 }, () => reserveRoute(e, "view", T0)));
    expect(r.filter(Boolean)).toHaveLength(5);
  });
  it("resets at the next UTC hour; routes do not share a count", async () => {
    const e = env({ ROUTE_BUDGET_GATE: "1", ROUTE_BUDGET_VIEW: "1" });
    expect(await reserveRoute(e, "gate", T0)).toBe(true);
    expect(await reserveRoute(e, "gate", T0 + 1000)).toBe(false);
    expect(await reserveRoute(e, "view", T0)).toBe(true);
    expect(await reserveRoute(e, "gate", T0 + HOUR)).toBe(true);
  });
  it("limit 0 refuses", async () => {
    expect(await reserveRoute(env({ ROUTE_BUDGET_GATE: "0" }), "gate", T0)).toBe(false);
  });
  it("fails closed on a bad env value, a bad route, a bad time and a broken database", async () => {
    expect(await reserveRoute(env({ ROUTE_BUDGET_GATE: "-5" }), "gate", T0)).toBe(false);
    expect(await reserveRoute(env({ ROUTE_BUDGET_GATE: "99999999999" }), "gate", T0)).toBe(false);
    expect(await reserveRoute(env(), "send" as never, T0)).toBe(false);
    expect(await reserveRoute(env(), "gate", NaN)).toBe(false);
    const broken = { prepare: () => { throw new Error("db down"); } };
    expect(await reserveRoute({ DB: broken } as never, "gate", T0)).toBe(false);
    const n = await DB.prepare("SELECT COUNT(*) AS n FROM counters").first<{ n: number }>();
    expect(n!.n).toBe(0);
  });
  it("a bad env value does not write a counter row", async () => {
    await reserveRoute(env({ MAX_LEADS: "0" }), "gate", T0);
    const n = await DB.prepare("SELECT COUNT(*) AS n FROM counters").first<{ n: number }>();
    expect(n!.n).toBe(0);
  });
});

describe("daily send and alert budgets", () => {
  const env = (e: Record<string, unknown> = {}) => ({ DB, ...e }) as never;
  it("send defaults to zero: always refused, nothing written", async () => {
    expect(await reserveSend(env(), T0)).toBe(false);
    const n = await DB.prepare("SELECT COUNT(*) AS n FROM counters").first<{ n: number }>();
    expect(n!.n).toBe(0);
  });
  it("send grants exactly the daily limit, concurrently, and resets next UTC day", async () => {
    const e = env({ DAILY_SEND_BUDGET: "4" });
    const r = await Promise.all(Array.from({ length: 12 }, () => reserveSend(e, T0)));
    expect(r.filter(Boolean)).toHaveLength(4);
    expect(await reserveSend(e, T0 + 24 * HOUR)).toBe(true);
  });
  it("the last second of the day is still the same day", async () => {
    const e = env({ DAILY_SEND_BUDGET: "1" });
    const end = Date.UTC(2027, 2, 14, 23, 59, 59, 999);
    expect(await reserveSend(e, end)).toBe(true);
    expect(await reserveSend(e, end - 5000)).toBe(false);
    expect(await reserveSend(e, end + 1)).toBe(true);
  });
  it("alerts are capped separately from sends", async () => {
    const e = env({ DAILY_ALERT_BUDGET: "2", DAILY_SEND_BUDGET: "1" });
    expect([await reserveAlert(e, T0), await reserveAlert(e, T0), await reserveAlert(e, T0)]).toEqual([true, true, false]);
    expect(await reserveSend(e, T0)).toBe(true);
  });
  it("both fail closed on invalid configuration", async () => {
    expect(await reserveAlert(env({ DAILY_ALERT_BUDGET: "-1" }), T0)).toBe(false);
    expect(await reserveSend(env({ DAILY_SEND_BUDGET: "1e9" }), T0)).toBe(false);
  });
});

describe("recordKitEventCapped", () => {
  const DB = LEADS; // the leads database, shadowing the analytics one on purpose
  async function lead(i: number): Promise<string> {
    const r = await upsertLead(DB, `u${i}@example.com`, "gate", null, T0, 5000);
    return r!.id;
  }
  const count = async () => (await DB.prepare("SELECT COUNT(*) AS n FROM kit_events").first<{ n: number }>())!.n;

  it("stores events up to the cap and refuses beyond it", async () => {
    const id = await lead(1);
    const r = [];
    for (let i = 0; i < 5; i++) r.push(await recordKitEventCapped(DB, id, "view", T0 + i * HOUR, 3));
    expect(r).toEqual([true, true, true, false, false]);
    expect(await count()).toBe(3);
  });
  it("cap boundary: cap-1 stored then one more fits, cap itself refuses", async () => {
    const id = await lead(1);
    for (let i = 0; i < 2; i++) expect(await recordKitEventCapped(DB, id, "view", T0, 3)).toBe(true);
    expect(await recordKitEventCapped(DB, id, "view", T0, 3)).toBe(true);
    expect(await recordKitEventCapped(DB, id, "view", T0, 3)).toBe(false);
  });
  it("twenty concurrent writers never overshoot the cap", async () => {
    const id = await lead(1);
    const r = await Promise.all(Array.from({ length: 20 }, () => recordKitEventCapped(DB, id, "unlock", T0, 7)));
    expect(r.filter(Boolean)).toHaveLength(7);
    expect(await count()).toBe(7);
  });
  it("room returns after the oldest events are purged", async () => {
    const id = await lead(1);
    for (let i = 0; i < 3; i++) await recordKitEventCapped(DB, id, "view", T0, 3);
    expect(await recordKitEventCapped(DB, id, "view", T0, 3)).toBe(false);
    await DB.prepare("DELETE FROM kit_events").run();
    resetEventCapCache();
    expect(await recordKitEventCapped(DB, id, "view", T0, 3)).toBe(true);
  });
  it("sparse table: a few endpoint rows left by retention do not block new events", async () => {
    const id = await lead(1);
    for (let i = 0; i < 6; i++) await recordKitEventCapped(DB, id, "view", T0, 6);
    expect(await recordKitEventCapped(DB, id, "view", T0, 6)).toBe(false);
    // retention removes the middle: ids 1 and 6 stay, span is still 6, live rows are 2
    await DB.prepare("DELETE FROM kit_events WHERE id NOT IN (1, 6)").run();
    resetEventCapCache();
    expect(await recordKitEventCapped(DB, id, "view", T0, 6)).toBe(true);
    expect(await count()).toBe(3);
  });
  it("cascade deletion of a lead frees its events and room returns", async () => {
    const a = await lead(1);
    const b = await lead(2);
    for (let i = 0; i < 2; i++) await recordKitEventCapped(DB, a, "view", T0, 4);
    for (let i = 0; i < 2; i++) await recordKitEventCapped(DB, b, "view", T0, 4);
    expect(await recordKitEventCapped(DB, b, "view", T0, 4)).toBe(false);
    await DB.prepare("DELETE FROM leads WHERE id = ?").bind(a).run();
    resetEventCapCache();
    expect(await recordKitEventCapped(DB, b, "view", T0, 4)).toBe(true);
    expect(await recordKitEventCapped(DB, b, "view", T0, 4)).toBe(true);
    expect(await recordKitEventCapped(DB, b, "view", T0, 4)).toBe(false);
    expect(await count()).toBe(4);
  });
  it("a refusal is remembered briefly so a flood at the cap does not rescan the table", async () => {
    const id = await lead(1);
    for (let i = 0; i < 3; i++) await recordKitEventCapped(DB, id, "view", T0, 3);
    expect(await recordKitEventCapped(DB, id, "view", T0, 3)).toBe(false);
    await DB.prepare("DELETE FROM kit_events").run();
    expect(await recordKitEventCapped(DB, id, "view", T0, 3)).toBe(false); // within the memory window
    resetEventCapCache();
    expect(await recordKitEventCapped(DB, id, "view", T0, 3)).toBe(true);
  });
  it("the refusal memory is scoped to the database: another database is still checked", async () => {
    const id = await lead(1);
    for (let i = 0; i < 3; i++) await recordKitEventCapped(DB, id, "view", T0, 3);
    expect(await recordKitEventCapped(DB, id, "view", T0, 3)).toBe(false);
    let ran = 0;
    const other = {
      prepare: () => ({ bind: () => ({ run: async () => (ran++, { meta: { changes: 1 } }) }) }),
    } as unknown as D1Database;
    expect(await recordKitEventCapped(other, id, "view", T0, 3)).toBe(true);
    expect(ran).toBe(1);
  });
  it("the refusal memory is scoped to the cap: a raised cap is checked at once", async () => {
    const id = await lead(1);
    for (let i = 0; i < 3; i++) await recordKitEventCapped(DB, id, "view", T0, 3);
    expect(await recordKitEventCapped(DB, id, "view", T0, 3)).toBe(false);
    expect(await recordKitEventCapped(DB, id, "view", T0, 4)).toBe(true);
    expect(await recordKitEventCapped(DB, id, "view", T0, 4)).toBe(false);
    expect(await count()).toBe(4);
  });
  it("floors the time to the hour like recordKitEvent", async () => {
    const id = await lead(1);
    await recordKitEventCapped(DB, id, "view", T0 + 12345, 3);
    const row = await DB.prepare("SELECT ts FROM kit_events").first<{ ts: number }>();
    expect(row!.ts % HOUR).toBe(0);
  });
  it.each([0, -1, 1.5, NaN, Infinity, 500_001, "3" as unknown as number])("rejects cap %s", async (cap) => {
    const id = await lead(1);
    await expect(recordKitEventCapped(DB, id, "view", T0, cap)).rejects.toThrow(RangeError);
    expect(await count()).toBe(0);
  });
  it("rejects an unknown kind and a non-finite time", async () => {
    const id = await lead(1);
    await expect(recordKitEventCapped(DB, id, "x" as never, T0, 3)).rejects.toThrow(RangeError);
    await expect(recordKitEventCapped(DB, id, "view", NaN, 3)).rejects.toThrow(RangeError);
  });
});

describe("lead cap at the boundary (existing upsertLead, new limits)", () => {
  const DB = LEADS;
  it("MAX_LEADS 5 with 20 concurrent distinct addresses leaves exactly five rows", async () => {
    const r = await Promise.all(
      Array.from({ length: 20 }, (_, i) => upsertLead(DB, `c${i}@example.com`, "gate", null, T0, loadKitLimits({ MAX_LEADS: "5" } as never).maxLeads)),
    );
    expect(r.filter((x) => x !== null)).toHaveLength(5);
  });
});

describe("claimGateUnit with a zero gate budget (#927)", () => {
  it("answers budget before reading, so an already claimed token is not reported as a replay", async () => {
    const key = `ts-${"a".repeat(40)}`;
    const day = "2027-03-14";
    await DB.prepare("INSERT INTO counters (key, day, count) VALUES (?1, ?2, 1)").bind(key, day).run();
    expect(await claimGateUnit({ DB, ROUTE_BUDGET_GATE: "0" } as never, key, day, T0)).toBe("budget");
    const fresh = `ts-${"b".repeat(40)}`;
    expect(await claimGateUnit({ DB, ROUTE_BUDGET_GATE: "0" } as never, fresh, day, T0)).toBe("budget");
    expect(await DB.prepare("SELECT COUNT(*) AS n FROM counters WHERE key = ?1").bind(fresh).first<{ n: number }>()).toEqual({ n: 0 });
  });
});
