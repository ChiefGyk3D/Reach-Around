// SPDX-License-Identifier: Apache-2.0
// Proves the legacy-key adapter in test/counters.ts: every old `counters` key family lands in the table the
// baseline gives it (docs/design/baseline-reset-2026-12.md), reads back as the same key and day, and the
// helpers fail loudly on a key they cannot place. Without this the adapter could hide a wrong table.
import { env } from "cloudflare:workers";
import { beforeEach, describe, expect, it } from "vitest";
import { COUNTER_PURGE } from "../src/kit/limits";
import {
  COUNTER_TABLES, clearCounters, clearHourly, counterGet, counterRows, counterSet, counterTotal, hourParts, hourlyGet, hourlyRows,
  hourlySet, hourlyTarget, target,
} from "./counters";

const DB = env.DB;
const HEX = "0123456789abcdef0123456789abcdef01234567";
const DAY = "2027-03-14";

beforeEach(async () => {
  await clearCounters(DB);
  await clearHourly(DB);
});

describe("counter key families map to one table each", () => {
  const cases: Array<[string, string, string]> = [
    ["cw-links", DAY, "click_ceiling"],
    ["cwh-links-05", DAY, "click_ceiling"],
    ["cwl-u-links", DAY, "click_ceiling"],
    ["cwl-v-links", DAY, "click_ceiling"],
    ["cd-links", DAY, "click_ceiling"],
    ["cf-links_twitch", DAY, "click_ceiling"],
    ["cs-bad", DAY, "click_setup_flag"],
    [`jt-${HEX}`, DAY, "token_claim"],
    [`pw-${HEX}`, DAY, "token_claim"],
    [`ts-${HEX}`, DAY, "token_claim"],
    ["mp-links", "2027-03-14T05", "mint_site_hour"],
    ["pvl-u-links", DAY, "view_lane"],
    ["pvl-v-links", DAY, "view_lane"],
    ["route-gate", "2027-03-14T05", "budget_use"],
    ["mail", DAY, "budget_use"],
    ["mintpow", "2027-03-14T05", "budget_use"],
    ["leadcap-alert", DAY, "budget_use"],
  ];
  it.each(cases)("%s on %s is a %s row, written and read back by its own key", async (key, day, table) => {
    expect(target(key, day).table).toBe(table);
    await counterSet(DB, key, day, 3);
    const stored = key.startsWith("jt-") || key.startsWith("pw-") || key.startsWith("ts-") ? 1 : 3; // a claim is only present
    expect(await counterGet(DB, key, day)).toBe(stored);
    expect(await counterRows(DB)).toEqual([{ key, day, count: stored }]);
    const own = (await DB.prepare(`SELECT COUNT(*) AS n FROM ${table}`).first<{ n: number }>())!.n;
    expect(own).toBe(1);
    expect(await counterTotal(DB)).toBe(1);
    expect(await counterGet(DB, key, "2027-03-15")).toBe(0);
  });

  it("every counter table is covered by the purge list, and the lists agree", () => {
    expect([...COUNTER_TABLES].sort()).toEqual(COUNTER_PURGE.map((t) => t.table).sort());
  });

  it("the guard bites: a key the families do not name goes to budget_use, a malformed claim id too", () => {
    expect(target("something_else", DAY).table).toBe("budget_use");
    expect(target("jt-short", DAY).table).toBe("budget_use");
    expect(target("cwh-links-5", DAY).table).toBe("budget_use");
  });
});

describe("hourly page-view counters", () => {
  const hour = 490_000;
  const pad = String(hour).padStart(8, "0");
  it("splits an hour number into the day and hour the tables are keyed by", () => {
    expect(hourParts(0)).toEqual({ day: "1970-01-01", hour: 0 });
    expect(hourParts(25)).toEqual({ day: "1970-01-02", hour: 1 });
  });
  it.each([
    [`bud:${pad}:links:pv`, "view_budget"],
    [`bud:${pad}:_all:pvv`, "view_budget_all"],
    [`cap:${pad}:links:ff20a7ae48b31048`, "view_cap"],
    [`cap:${pad}:_all:ff20a7ae48b31048v`, "view_cap_all"],
  ])("%s is a %s row and reads back by its own key", async (key, table) => {
    expect(hourlyTarget(key).table).toBe(table);
    await hourlySet(DB, key, 7);
    expect(await hourlyGet(DB, key)).toBe(7);
    expect(await hourlyRows(DB)).toEqual([{ key, n: 7 }]);
    expect(await hourlyGet(DB, key.replace(pad, String(hour + 1).padStart(8, "0")))).toBe(0);
  });
  it("the guard bites: a key that is not an hourly counter throws", () => {
    expect(() => hourlyTarget("rollup_last_ok")).toThrow();
    expect(() => hourlyTarget("bud:5:links:pv")).toThrow();
  });
});
