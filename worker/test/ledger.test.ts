// SPDX-License-Identifier: Apache-2.0
import { describe, expect, expectTypeOf, it, vi } from "vitest";
import { handleClick } from "../src/click";
import { clickLimits } from "../src/clickceiling";
import { ledgerFor, type Ledger } from "../src/ledger";
import { handleView } from "../src/view";
import { beacon, CHROME_UA, DB, fakeLimiter, IP4, makeEnv, NOW, SECRET, SITE } from "./views/helpers";

const day = "2027-03-14";
const hour = day + "T12";
const click = {
  site: "links", ts: NOW, linkId: "home", src: "news",
  listsSources: true, country: "US", landing: "front", hop: "bio",
};

// Check nested inputs too, including optional claims. A statement or database
// carries methods, and can never satisfy this data-only contract.
type DataOnly<T> = T extends string | number | boolean | null | undefined | void ? T
  : T extends Function | D1Database | D1PreparedStatement | D1Result | D1Meta ? never : { [K in keyof T]: DataOnly<T[K]> };
type Operations = {
  [K in keyof Ledger]: [Parameters<Ledger[K]>, Awaited<ReturnType<Ledger[K]>>];
};

it("accepts and returns only data across the ledger boundary", () => {
  expectTypeOf<Operations>().toEqualTypeOf<DataOnly<Operations>>();
});

it("uses in-memory admission for both handlers while events still reach D1", async () => {
  let views = 0;
  let clicks = 0;
  const unused = async (): Promise<never> => { throw new Error("unexpected ledger operation"); };
  const fake: Ledger = {
    async admitView({ row }) {
      if (++views > 1) return false;
      await DB.prepare("INSERT INTO view_events (ts, page, src_kind, bot_class, reason, site) VALUES (?, ?, ?, ?, ?, ?)")
        .bind(row.ts, row.page, row.kind, row.d.cls, row.d.reason, row.site).run();
      return true;
    },
    async admitClick() { return ++clicks === 1; },
    clickDrop: vi.fn(async () => {}),
    clickFunnel: vi.fn(async () => {}),
    clickFailure: unused, anonymousCeilings: unused, reserveBudget: unused, claimGate: unused,
    claimMint: unused, refundBudget: unused, releaseBudget: unused, reserveQuota: unused,
    refundQuota: unused, attemptBudget: unused,
  };
  const env = {
    ledger: fake, DB, CLICK_LIMITER: fakeLimiter(), VIEW_HASH_SECRET: SECRET,
    SITES: JSON.stringify({ links: { hosts: [SITE], mode: "beacon", pages: ["home"], link_ids: { twitch: "home" } } }),
  };
  for (let i = 0; i < 2; i++) {
    await handleView(beacon(), makeEnv({ ledger: fake }), NOW);
    await handleClick(new Request("https://worker.example.test/e/c/twitch", {
      method: "POST", headers: { "User-Agent": CHROME_UA, "CF-Connecting-IP": IP4, "Ping-From": `https://${SITE}/` },
    }), env);
  }
  expect([views, clicks]).toEqual([2, 2]);
  expect(fake.clickDrop).toHaveBeenCalledTimes(1);
  expect(fake.clickFunnel).toHaveBeenCalledTimes(1);
  expect(await DB.prepare("SELECT COUNT(*) AS n FROM view_events").first("n")).toBe(1);
  expect(await DB.prepare("SELECT COUNT(*) AS n FROM click_events").first("n")).toBe(1);
});

// Record actual submissions, including their boundaries, rather than preparations.
function recordLedger() {
  const calls: string[][] = [];
  const result = { meta: { changes: 1 }, results: [{ n: 3 }] };
  const db = {
    prepare(sql: string) {
      const target = /\b(INSERT (?:OR IGNORE )?INTO|UPDATE|DELETE FROM) (\w+)/.exec(sql);
      if (!target) throw new Error("expected a write");
      const table = target[2];
      return {
        table, bind() { return this; },
        async run() { calls.push([table]); return result; },
        async first() { calls.push([table]); return { n: 3 }; },
      };
    },
    async batch(statements: { table: string }[]) {
      calls.push(statements.map((s) => s.table));
      return statements.map(() => result);
    },
  } as unknown as D1Database;
  return { ledger: ledgerFor(db), calls };
}

describe("D1 ledger", () => {
  it("submits each operation once with the original write order", async () => {
    const { ledger, calls } = recordLedger();
    const cases = {
      admitView: [() => ledger.admitView({
        id: { cap: "a", capAll: "b", uv: "c" }, now: NOW, bot: false,
        row: {
          ts: NOW, site: "links", page: "home", kind: "u", src: "news", vp: "m",
          geo: { country: "US", region: "MA", city: "" }, city: "Boston",
          d: { cls: "h", browser: "other", bmajor: 0, os: "other", device: "other", lang: "en", reason: "none" },
        },
        admit: { cls: "pvv", capTag: "v", siteLimit: 10, accountLimit: 20, clientCap: 3, lane: "v", claim: { key: "jt-test", day } },
      }), ["view_cap", "view_budget", "view_budget_all", "view_cap_all", "view_events", "view_city_daily", "view_lane", "token_claim", "visitor_seen"]],
      admitClick: [() => ledger.admitClick({
        site: "links", day, cost: 10, marker: "home", hourSlot: "12", laneSlot: "v",
        lim: clickLimits(1000), laneCap: 900, claim: { claimKey: "jt-test", day },
      }), ["click_ceiling", "token_claim", "click_ceiling", "click_ceiling", "click_ceiling"]],
      clickDrop: [() => ledger.clickDrop("links", day, 10), ["click_ceiling"]],
      clickFunnel: [() => ledger.clickFunnel(click), [
        "click_capacity", "click_src_daily", "click_country_daily", "click_landing_daily", "click_hop_daily", "click_budget", "click_budget_lh",
      ]],
      clickFailure: [() => ledger.clickFailure(), ["meta_count"]],
      anonymousCeilings: [() => ledger.anonymousCeilings({
        bucket: "links~12", day, perSiteHourlyCeiling: 40, shardBucket: "links~12~0", shardCeiling: 10,
        site: "links", week: day, kind: "view", targetId: "home",
      }), ["anonymous_ceiling", "anonymous_ceiling", "anonymous_weekly"]],
      reserveBudget: [() => ledger.reserveBudget("route-gate", hour, 10), ["budget_use"]],
      claimGate: [() => ledger.claimGate("ts-test", day, hour, 10), ["budget_use", "token_claim"]],
      claimMint: [() => ledger.claimMint({ claimKey: "pw-test", day, hour, budgetKey: "mintpow", cap: 10, site: { key: "mp-links", cap: 5 } }),
        ["token_claim", "mint_site_hour", "budget_use"]],
      refundBudget: [() => ledger.refundBudget("route-gate", hour), ["budget_use"]],
      releaseBudget: [() => ledger.releaseBudget("alert", day), ["budget_use"]],
      reserveQuota: [() => ledger.reserveQuota("links", "mail", "day", 0, 10, 100), ["alert_quota"]],
      refundQuota: [() => ledger.refundQuota("links", "mail", "day", 0), ["alert_quota"]],
      attemptBudget: [() => ledger.attemptBudget("links", "mail", "attempt", 0, 1, 10, 100, null),
        ["alert_dedup", "alert_quota", "alert_quota"]],
    } satisfies Record<keyof Ledger, [() => Promise<unknown>, string[]]>;
    for (const [name, [run, expected]] of Object.entries(cases)) {
      await run();
      expect(calls.splice(0), name).toEqual([expected]);
    }
  });

  it("omits optional funnel cells and their separate budget when disabled", async () => {
    const { ledger, calls } = recordLedger();
    await ledger.clickFunnel({ ...click, listsSources: false, src: null, landing: undefined, hop: undefined });
    expect(calls).toEqual([["click_capacity", "click_country_daily", "click_budget"]]);
  });
});
