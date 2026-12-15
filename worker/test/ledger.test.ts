// SPDX-License-Identifier: Apache-2.0
import { describe, expect, it } from "vitest";
import { clickLimits } from "../src/clickceiling";
import { ledgerFor, type Ledger } from "../src/ledger";

const day = "2027-03-14";
const hour = day + "T12";
const click = {
  site: "links", ts: Date.parse(hour + ":00:00Z"), linkId: "home", src: "news",
  listsSources: true, country: "US", landing: "front", hop: "bio",
};

// A prepare-only DB makes an accidental run or batch fail. Match write targets, since
// admission can read token_claim and the city increment reads the event's first flag.
function recordLedger() {
  const writes = new Map<object, string>();
  const db = {
    prepare(sql: string) {
      const target = /\b(INSERT INTO|UPDATE|DELETE FROM) (\w+)/.exec(sql);
      if (!target) throw new Error("expected a counter write");
      const stmt = { bind() { return this; } };
      writes.set(stmt, target[1] + " " + target[2]);
      return stmt;
    },
  } as unknown as D1Database;
  return { ledger: ledgerFor(db), writes };
}

describe("D1 ledger", () => {
  it("prepares only the listed counter writes, in order, for every method", () => {
    const { ledger, writes } = recordLedger();
    const cases = {
      viewBudgets: [ledger.viewBudgets("links", day, 12, "pv"), ["INSERT INTO view_budget", "INSERT INTO view_budget_all"]],
      city: [ledger.city("links", day, "US", "MA", "Boston", "h"), ["INSERT INTO view_city_daily"]],
      viewLane: [ledger.viewLane("links", day, "v"), ["INSERT INTO view_lane"]],
      clickDay: [ledger.clickDay({
        site: "links", day, cost: 10, marker: "home", hourSlot: "12", laneSlot: "v",
        lim: clickLimits(1000), laneCap: 900, claimKey: "jt-test", claimDay: day,
      }), ["INSERT INTO click_ceiling"]],
      clickCharge: [ledger.clickCharge("links", day, "hour", "12", 10), ["INSERT INTO click_ceiling"]],
      clickFirst: [ledger.clickFirst("links", day, "home"), ["INSERT INTO click_ceiling"]],
      clickDrop: [ledger.clickDrop("links", day, 10), ["INSERT INTO click_ceiling"]],
      clickFunnel: [ledger.clickFunnel(click), [
        "INSERT INTO click_capacity", "INSERT INTO click_src_daily", "INSERT INTO click_country_daily",
        "INSERT INTO click_landing_daily", "INSERT INTO click_hop_daily", "INSERT INTO click_budget", "INSERT INTO click_budget_lh",
      ]],
      clickFailure: [ledger.clickFailure(), ["INSERT INTO meta_count"]],
      overdueRows: [ledger.overdueRows("SELECT 1 AS n LIMIT ?", [], 1), ["INSERT INTO meta_count"]],
      anonymousCeilings: [ledger.anonymousCeilings("links~12", day, 40, "links~12~0", 10),
        ["INSERT INTO anonymous_ceiling", "INSERT INTO anonymous_ceiling"]],
      reserveBudget: [ledger.reserveBudget("route-gate", hour, 10), ["INSERT INTO budget_use"]],
      mintSite: [ledger.mintSite("links", hour), ["INSERT INTO mint_site_hour"]],
      claimBudget: [ledger.claimBudget("mintpow", hour), ["INSERT INTO budget_use"]],
      refundBudget: [ledger.refundBudget("route-gate", hour), ["UPDATE budget_use"]],
      releaseBudget: [ledger.releaseBudget("alert", day), ["DELETE FROM budget_use"]],
      reserveQuota: [ledger.reserveQuota("links", "mail", "day", 0, 10, 100), ["INSERT INTO alert_quota"]],
      refundQuota: [ledger.refundQuota("links", "mail", "day", 0), ["UPDATE alert_quota"]],
      attemptBudget: [ledger.attemptBudget("links", "mail", "attempt", 0, 1, 10, 100, "1"),
        ["UPDATE alert_quota", "INSERT INTO alert_quota"]],
    } satisfies Record<keyof Ledger, [D1PreparedStatement | D1PreparedStatement[], string[]]>;
    for (const [name, [statements, expected]] of Object.entries(cases)) {
      const batch = [statements].flat();
      expect(batch.map((stmt) => writes.get(stmt)), name).toEqual(expected);
      for (const stmt of batch) writes.delete(stmt);
    }
    expect(writes.size).toBe(0);
  });

  it("omits optional funnel cells and their separate budget when disabled", () => {
    const { ledger, writes } = recordLedger();
    ledger.clickFunnel({ ...click, listsSources: false, src: null, landing: undefined, hop: undefined });
    expect([...writes.values()]).toEqual(["INSERT INTO click_capacity", "INSERT INTO click_country_daily", "INSERT INTO click_budget"]);
  });
});
