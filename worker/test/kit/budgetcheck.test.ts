import { ANONYMOUS_DAILY_WRITES, ANONYMOUS_PURGE_DAILY_WRITES } from "../../src/anonymous";
// SPDX-License-Identifier: Apache-2.0
import { describe, expect, it, vi } from "vitest";
import {
  COMBINED_MARGIN,
  CLICK_DAILY_WRITES,
  FUNNEL_DAILY_WRITES,
  PAGE_VIEW_DAILY_WRITES,
  assessDailyBudget,
  clickClaimPurgeWrites,
  combinedDailyWrites,
  loadKitLimits,
  KitLimitsError,
  worstCaseDailyWrites,
} from "../../src/kit/budgets";
import { runBudgetCheck } from "../../src/kit/budgetcheck";
import { pageViewDailyWrites, pageViewDailyWritesForMode, pageViewClaimRowsPerDay, pageViewSiteCount, PV_CLAIM_ROWS_PER_VIEW, unverifiedViewBudget } from "../../src/pvlimits";
import * as beaconMode from "../../src/beaconmode";
import { parseBeaconMode } from "../../src/beaconmode";
import { CLAIM_PURGE_CAPACITY_PER_DAY } from "../../src/kit/limits";
import { MAX_SITES } from "../../src/sites";
import { FUNNEL_CAPS, funnelDailyWrites } from "../../src/funnelcaps";
import { clickClaimRowsPerDay, clickWriteCost, parseClickCeiling } from "../../src/clickceiling";

describe("enforce lane budget model", () => {
  it.each([[0, 0], [1, 1], [3, 1], [4, 1], [120, 30], [480, 120]])("quarters %i to %i", (input, expected) => {
    expect(unverifiedViewBudget(input)).toBe(expected);
  });
  it("counts both independent lanes and the verified claim row", () => {
    expect(PV_CLAIM_ROWS_PER_VIEW).toBe(1);
    // One site: verified 150/h, unverified 30+7/h; all write a lane row.
    expect(pageViewDailyWritesForMode({ BEACON_MODE: "enforce" }, "enforce", 1)).toBe(54_620);
    // Eight sites: account ceilings bind both lanes, including the rounded bot quarter.
    expect(pageViewDailyWritesForMode({ BEACON_MODE: "enforce" }, "enforce", 8)).toBe(211_340);
    expect(parseBeaconMode("enforce")).toBe("enforce");
    expect(parseBeaconMode("enforce", false)).toBeNull();
  });
  it("covers every verified and fall-open batch row at city level", () => {
    // Four counter upserts, event with three indexes, city, lane, claim and visitor_seen.
    const verifiedRows = 4 + 4 + 1 + 1 + PV_CLAIM_ROWS_PER_VIEW + 1;
    // The fall-open batch has the same rows except the claim.
    const unverifiedRows = 4 + 4 + 1 + 1 + 1;
    const verified = 24 * 150;
    const unverified = 24 * 37;
    const daily = pageViewDailyWritesForMode({ GEO_LEVEL: "city" }, "enforce", 1);
    expect(daily).toBe(59_108);
    expect(daily - 2540)
      .toBeGreaterThanOrEqual(verified * verifiedRows + unverified * unverifiedRows);
  });
  it("pins the combined figures at the measured first-view cost", () => {
    const mint = 0; // the beacon is off in these configs, so no mint writes are reserved (#1196)
    const configs = [
      [{}, 89_640 + 300_501 + FUNNEL_DAILY_WRITES + mint],
      [{ D1_DAILY_WRITE_QUOTA: "100000", CLICK_DAILY_WRITE_CEILING: "7500" }, 97_641 + FUNNEL_DAILY_WRITES],
      ...[1000, 7500, 300000, 5000000].map((c) => [{ CLICK_DAILY_WRITE_CEILING: String(c), D1_DAILY_WRITE_QUOTA: "999999999" }, 89_640 + c + 501 + FUNNEL_DAILY_WRITES + mint] as const),
    ] as const;
    for (const [env, expected] of configs) expect(assessDailyBudget(env).combined).toBe(expected);
  });
});

describe("claim purge capacity", () => {
  it("has at least twice the default claim production capacity", () => {
    expect(pageViewClaimRowsPerDay({}, "enforce", 8)).toBe(14_400);
    expect(pageViewClaimRowsPerDay({}, "enforce", 8) * 2).toBeLessThanOrEqual(CLAIM_PURGE_CAPACITY_PER_DAY);
    expect(pageViewClaimRowsPerDay({}, "off", 8)).toBe(0);
  });
  it("refuses excess production by variable name only and leaves off mode unchanged", () => {
    const original = beaconMode.parseBeaconMode;
    const spy = vi.spyOn(beaconMode, "parseBeaconMode").mockImplementation((value, available) =>
      original(value, value === "enforce" ? true : available));
    try {
      const env = { BEACON_MODE: "enforce", VIEWS_PER_HOUR: "20000", ACCOUNT_VIEWS_PER_HOUR: "20000", D1_DAILY_WRITE_QUOTA: "999999999" };
      const assessment = assessDailyBudget(env);
      expect(assessment.claimPurgeShort).toBe(true);
      expect(assessment.level).toBe("fail");
      try {
        loadKitLimits(env);
        expect.fail("expected capacity refusal");
      } catch (error) {
        expect(error).toBeInstanceOf(KitLimitsError);
        expect(String(error)).toContain("ACCOUNT_VIEWS_PER_HOUR");
        expect(String(error)).toContain("ACCOUNT_BOT_VIEWS_PER_HOUR");
        expect(String(error)).not.toContain("20000");
      }
      const off = { ...env, BEACON_MODE: "off" };
      expect(assessDailyBudget(off).claimPurgeShort).toBe(false);
      expect(assessDailyBudget(off).level).not.toBe("fail");
      expect(() => loadKitLimits(off)).not.toThrow();
    } finally {
      spy.mockRestore();
    }
  });
});

describe("pageViewDailyWrites", () => {
  it("is exactly the documented 34,940 at the default budgets (120 human + 30 bot per hour)", () => {
    expect(pageViewDailyWrites({})).toBe(34_940);
    expect(PAGE_VIEW_DAILY_WRITES).toBe(34_940);
    // 24 x 150 = 3,600 views x 9 = 32,400 per-view rows, plus 2,540 fixed
    expect(24 * 150 * 9).toBe(32_400);
  });
  it("grows with each hourly budget, bots included", () => {
    const base = pageViewDailyWrites({});
    expect(pageViewDailyWrites({ VIEWS_PER_HOUR: "121" })).toBeGreaterThan(base);
    expect(pageViewDailyWrites({ BOT_VIEWS_PER_HOUR: "31" })).toBeGreaterThan(base);
    expect(pageViewDailyWrites({ VIEWS_PER_HOUR: "0", BOT_VIEWS_PER_HOUR: "0" })).toBe(2_540);
  });
  it("reads a bad value as the Worker does: the default", () => {
    for (const bad of ["abc", "-1", "1e3", " 5", "1000000000"]) {
      expect(pageViewDailyWrites({ VIEWS_PER_HOUR: bad })).toBe(34_940);
    }
  });
});

describe("the beacon lane row (one more row per accepted view while BEACON_MODE is on)", () => {
  const off = 34_940;
  const on = 24 * 150 * 10 + 2_540; // 10 rows per view
  it("uses the resolved mode for the lane row", () => {
    expect(pageViewDailyWritesForMode({}, "enforce", 1)).toBe(54_620);
    expect(pageViewDailyWritesForMode({ BEACON_MODE: "observe" }, "off", 1)).toBe(off);
    expect(pageViewDailyWritesForMode({}, "observe", 1)).toBe(on);
    expect(pageViewDailyWritesForMode({}, null, 1)).toBe(on);
  });
  it("is unchanged while the mode is off, unset or empty", () => {
    for (const m of [undefined, "", "off"]) expect(pageViewDailyWrites({ BEACON_MODE: m }), String(m)).toBe(off);
  });
  it("is one row per view higher in observe, and for a value it cannot read (the worst case); enforce models its own larger figure", () => {
    for (const m of ["observe", "Observe", "junk"]) expect(pageViewDailyWrites({ BEACON_MODE: m }), m).toBe(on);
    expect(pageViewDailyWrites({ BEACON_MODE: "enforce" })).toBe(pageViewDailyWritesForMode({ BEACON_MODE: "enforce" }, "enforce"));
    expect(pageViewDailyWrites({ BEACON_MODE: "enforce" })).toBeGreaterThan(on);
    expect(on).toBeGreaterThan(off);
  });
  it("the deploy gate reads BEACON_MODE, and refuses a value the Worker cannot use", () => {
    expect(runBudgetCheck({ BEACON_MODE: "observe" }).lines.join(" ")).toContain(`page views ${on + 0}`);
    expect(runBudgetCheck({ BEACON_MODE: "observe" }).code).toBe(0);
    for (const m of ["Observe", "on", "1", "enforced"]) {
      const r = runBudgetCheck({ BEACON_MODE: m });
      expect(r.code, m).toBe(1);
      expect(r.lines.join(" ")).toContain("BEACON_MODE");
    }
    expect(runBudgetCheck({ BEACON_MODE: "off" }).code).toBe(0);
  });
});

describe("the city counter row (one more row per accepted view while a site's level is city, #778)", () => {
  const off = 34_940;
  const city = 24 * 150 * 10 + 2_540; // 10 rows per view
  const both = 24 * 150 * 11 + 2_540; // 11 rows per view
  it("is unchanged at the default level (region) and for country and for a value the Worker cannot use", () => {
    for (const g of [undefined, "", "region", "country", "junk"]) {
      expect(pageViewDailyWrites({ GEO_LEVEL: g }), String(g)).toBe(off);
    }
  });
  it("adds one row per view for the global level city and for any site at city", () => {
    expect(pageViewDailyWrites({ GEO_LEVEL: "city" })).toBe(city);
    const sites = JSON.stringify({ links: { hosts: ["links.example.test"], mode: "beacon", pages: ["home"], geo: "city" } });
    expect(pageViewDailyWrites({ SITES: sites })).toBe(city);
    expect(pageViewDailyWrites({ GEO_LEVEL: "city", BEACON_MODE: "observe" })).toBe(both);
  });
});

describe("the page-view budget in the kit's combined check", () => {
  it("uses the configured budgets, not the fixed default", () => {
    const e = { VIEWS_PER_HOUR: "1000", BOT_VIEWS_PER_HOUR: "200" };
    const c = loadKitLimits({ ...e, D1_DAILY_WRITE_QUOTA: "999999999" });
    expect(combinedDailyWrites(c, pageViewDailyWrites(e))).toBeGreaterThan(combinedDailyWrites(c));
    // 1000+200 per hour: one site is held to the account ceilings (480 and 120), so this still fits
    expect(() => loadKitLimits(e)).not.toThrow();
    // 10000+2000 per hour with ceilings raised to match: 24*12000*9 = 2,592,000 rows a day alone, over the default quota
    const big = { VIEWS_PER_HOUR: "10000", BOT_VIEWS_PER_HOUR: "2000", ACCOUNT_VIEWS_PER_HOUR: "10000", ACCOUNT_BOT_VIEWS_PER_HOUR: "2000" };
    expect(() => loadKitLimits(big)).toThrow(KitLimitsError);
    expect(() => loadKitLimits({ ...big, D1_DAILY_WRITE_QUOTA: "999999999" })).not.toThrow();
    expect(() => loadKitLimits({})).not.toThrow();
  });
  it("matches the arithmetic exactly at the quota boundary", () => {
    const kit = worstCaseDailyWrites(loadKitLimits({}));
    // choose the quota to equal the combined figure at pv=500, pvbot=100
    const e = { VIEWS_PER_HOUR: "500", BOT_VIEWS_PER_HOUR: "100" };
    const need = kit + pageViewDailyWrites(e) + CLICK_DAILY_WRITES + FUNNEL_DAILY_WRITES + COMBINED_MARGIN + 0;
    expect(() => loadKitLimits({ ...e, D1_DAILY_WRITE_QUOTA: String(need) })).not.toThrow();
    expect(() => loadKitLimits({ ...e, D1_DAILY_WRITE_QUOTA: String(need - 1) })).toThrow(KitLimitsError);
  });
});

/** The default figure without the funnel: kit 49700 (claim rows, their deletes, and quote writes included) + page views 34940 + clicks 300501 + margin 5000, plus mint claims. */
const BASE = 89_640 + CLICK_DAILY_WRITES + 0;

describe("assessDailyBudget agrees with loadKitLimits", () => {
  const cases: Record<string, string>[] = [
    {},
    { VIEWS_PER_HOUR: "200" },
    { VIEWS_PER_HOUR: "300", BOT_VIEWS_PER_HOUR: "60" },
    { VIEWS_PER_HOUR: "700" },
    { ROUTE_BUDGET_GATE: "200" },
    { D1_DAILY_WRITE_QUOTA: "abc" },
    { D1_DAILY_WRITE_QUOTA: String(BASE + FUNNEL_DAILY_WRITES) },
    { D1_DAILY_WRITE_QUOTA: String(BASE - 21 + FUNNEL_DAILY_WRITES) },
    { ROUTE_BUDGET_GATE: "6000" },
    { ROUTE_BUDGET_GATE: "20000" },
  ];
  for (const e of cases) {
    it(`verdict for ${JSON.stringify(e)}`, () => {
      const a = assessDailyBudget(e);
      let threw = false;
      let warned = false;
      try {
        warned = loadKitLimits(e).warnings.length > 0;
      } catch {
        threw = true;
      }
      expect(a.level === "fail").toBe(threw);
      expect(a.level === "warn").toBe(warned);
    });
  }
});

describe("runBudgetCheck (the deploy-time gate)", () => {
  it("passes quietly at the defaults and says ok", () => {
    const r = runBudgetCheck({});
    expect(r.code).toBe(0);
    const total = BASE + FUNNEL_DAILY_WRITES;
    expect(r.lines).toEqual([`combined worst-case daily D1 writes ${total} of 1600000 (${((100 * total) / 1_600_000).toFixed(1)} percent; page views 34940; funnel ${FUNNEL_DAILY_WRITES}): ok`]);
  });
  it("warns, exit 0, above 80 percent, and not at exactly 80", () => {
    // gate 6000/h: combined = 1,373,639 on the default funnel, 85.9 percent of 1600000
    const r = runBudgetCheck({ ROUTE_BUDGET_GATE: "6000" });
    expect(r.code).toBe(0);
    expect(r.lines[0]).toMatch(/^::warning::.*above 80 percent$/);
    const total = BASE + FUNNEL_DAILY_WRITES;
    const at80 = Math.ceil((total * 10) / 8); // the smallest quota at which total is still at most 80 percent
    expect(runBudgetCheck({ D1_DAILY_WRITE_QUOTA: String(at80) }).lines[0]).toMatch(/^combined .*: ok$/);
    expect(runBudgetCheck({ D1_DAILY_WRITE_QUOTA: String(at80 - 1) }).lines[0]).toMatch(/^::warning::/);
  });
  it("fails, exit 1, over the quota and names no value", () => {
    const r = runBudgetCheck({ ROUTE_BUDGET_GATE: "20000" });
    expect(r.code).toBe(1);
    expect(r.lines[0]).toMatch(/^::error::.*is over the quota$/);
    expect(runBudgetCheck({ D1_DAILY_WRITE_QUOTA: String(BASE - 21 + FUNNEL_DAILY_WRITES) }).code).toBe(1);
    expect(runBudgetCheck({ D1_DAILY_WRITE_QUOTA: String(BASE + FUNNEL_DAILY_WRITES) }).code).toBe(0);
  });
  it("a free-plan quota (100000 rows a day) no longer fits the click ceiling, so the check refuses it", () => {
    const r = runBudgetCheck({ D1_DAILY_WRITE_QUOTA: "100000" });
    expect(r.code).toBe(1);
    expect(r.lines[0]).toMatch(/is over the quota$/);
  });
  it("fails on an unusable value, by name only", () => {
    for (const bad of ["abc", "1e3", "-5", "100001", "1.5", "007x", "9999999"]) {
      const r = runBudgetCheck({ BOT_VIEWS_PER_HOUR: bad });
      expect(r.code).toBe(1);
      expect(r.lines).toEqual(["::error::unusable budget settings: BOT_VIEWS_PER_HOUR"]);
    }
    const q = runBudgetCheck({ D1_DAILY_WRITE_QUOTA: "12x" });
    expect(q.code).toBe(1);
    expect(q.lines[0]).toContain("D1_DAILY_WRITE_QUOTA");
    expect(q.lines[0]).not.toContain("12x");
  });
  it("treats an empty variable as unset (the workflow passes empty strings)", () => {
    expect(runBudgetCheck({ VIEWS_PER_HOUR: "", BOT_VIEWS_PER_HOUR: "" })).toEqual(runBudgetCheck({}));
  });
  it("ignores variables it does not own", () => {
    expect(runBudgetCheck({ PATH: "x", VIEWS_KILL: "1" })).toEqual(runBudgetCheck({}));
  });
});

// ---- the binding ceilings (account-wide ceiling and the number of sites) ----

const siteList = (n: number) =>
  JSON.stringify(
    Object.fromEntries(
      Array.from({ length: n }, (_, i) => [
        `s${i}`,
        { hosts: [`s${i}.example.test`], mode: "beacon", pages: ["home"], link_ids: {} },
      ]),
    ),
  );
/** Rows per day for a given accepted views per hour (humans + bots). */
const rows = (perHour: number) => 24 * perHour * 9 + 2_540;

describe("pageViewDailyWrites uses the binding ceiling per class", () => {
  it("one site: the per-site budget binds below the account ceiling", () => {
    expect(pageViewDailyWrites({ SITE_HOST: "links.example.test", PAGE_IDS: '["home"]' })).toBe(rows(150));
    expect(pageViewDailyWrites({}, 1)).toBe(rows(150));
  });
  it("one site: an account ceiling below the per-site budget binds", () => {
    expect(pageViewDailyWrites({ VIEWS_PER_HOUR: "400", ACCOUNT_VIEWS_PER_HOUR: "100" }, 1)).toBe(rows(100 + 30));
    // the default account ceiling (480 / 120) binds a single site that asks for more
    expect(pageViewDailyWrites({ VIEWS_PER_HOUR: "1000", BOT_VIEWS_PER_HOUR: "500" }, 1)).toBe(rows(480 + 120));
  });
  it("many sites where the per-site budgets bind: the sum of the sites", () => {
    // 3 x 120 = 360 < 480 humans; 3 x 30 = 90 < 120 bots
    expect(pageViewDailyWrites({}, 3)).toBe(rows(360 + 90));
  });
  it("many sites where the account ceiling binds", () => {
    // 8 x 120 = 960 > 480, 8 x 30 = 240 > 120
    expect(pageViewDailyWrites({}, 8)).toBe(rows(480 + 120));
    expect(pageViewDailyWrites({ ACCOUNT_VIEWS_PER_HOUR: "200", ACCOUNT_BOT_VIEWS_PER_HOUR: "50" }, 4)).toBe(rows(200 + 50));
  });
  it("humans and bots are bound separately", () => {
    // humans: 2 x 120 = 240 (sum binds); bots: 2 x 30 = 60 but ceiling 40 binds
    expect(pageViewDailyWrites({ ACCOUNT_BOT_VIEWS_PER_HOUR: "40" }, 2)).toBe(rows(240 + 40));
    // humans: ceiling 100 binds; bots: 2 x 30 = 60 (sum binds)
    expect(pageViewDailyWrites({ ACCOUNT_VIEWS_PER_HOUR: "100" }, 2)).toBe(rows(100 + 60));
  });
  it("counts the sites from the SITES text with the Worker's own loader", () => {
    expect(pageViewSiteCount({ SITES: siteList(4) })).toBe(4);
    expect(pageViewDailyWrites({ SITES: siteList(4) })).toBe(rows(480 + 120));
    expect(pageViewSiteCount({})).toBe(1);
  });
  it("fails closed: a site list that does not load, or a bad count, is the worst case", () => {
    const worst = pageViewDailyWrites({}, MAX_SITES);
    expect(pageViewSiteCount({ SITES: "{not json" })).toBe(MAX_SITES);
    // A list that does not load might serve a city-level site, so it counts the city counter row too.
    expect(pageViewDailyWrites({ SITES: "{not json" })).toBe(pageViewDailyWrites({ GEO_LEVEL: "city" }, MAX_SITES));
    expect(pageViewDailyWrites({ SITES: "{not json" })).toBeGreaterThan(worst);
    for (const bad of [0, -1, 1.5, Number.NaN, MAX_SITES + 1]) {
      expect(pageViewDailyWrites({}, bad)).toBe(worst);
    }
  });
  it("REGRESSION: N sites at the per-site cap project the account ceiling, never just one site's budget", () => {
    const e = { VIEWS_PER_HOUR: "200", BOT_VIEWS_PER_HOUR: "50" };
    // old projection: one site only = rows(250). Real worst case with 8 sites: ceilings 480 + 120.
    expect(pageViewDailyWrites(e, 8)).toBe(rows(600));
    expect(pageViewDailyWrites(e, 8)).toBeGreaterThan(rows(250));
    // the eight-site total is the larger one, through the kit's own function (the refusal at a quota
    // between the two is the next test)
    const sites = siteList(8);
    expect(assessDailyBudget({ ...e, SITES: sites }).combined).toBeGreaterThan(assessDailyBudget(e).combined);
    // one site at the same budgets is within the quota
    expect(assessDailyBudget(e).level).not.toBe("fail");
  });
  it("the same refusal holds at a quota between one site and eight sites", () => {
    const e = { VIEWS_PER_HOUR: "200", BOT_VIEWS_PER_HOUR: "50" };
    const eight = assessDailyBudget({ ...e, SITES: siteList(8) }).combined;
    const one = assessDailyBudget(e).combined;
    expect(eight).toBeGreaterThan(one);
    const quota = String(eight - 1);
    expect(() => loadKitLimits({ ...e, SITES: siteList(8), D1_DAILY_WRITE_QUOTA: quota })).toThrow(KitLimitsError);
    expect(assessDailyBudget({ ...e, SITES: siteList(8), D1_DAILY_WRITE_QUOTA: quota }).level).toBe("fail");
    expect(assessDailyBudget({ ...e, D1_DAILY_WRITE_QUOTA: quota }).level).not.toBe("fail");
  });
});

describe("the deploy check counts sites and ceilings", () => {
  const one = { SITE_HOST: "links.example.test", PAGE_IDS: '["home"]', LINK_IDS: '["a"]' };
  it("the one-site shorthand from the workflow is one site", () => {
    // One link id adds reserved funnel cells, so compare the site-count part (page views) and the funnel at one site.
    expect(assessDailyBudget(one).pageViews).toBe(assessDailyBudget({}).pageViews);
    expect(assessDailyBudget(one).funnel).toBe(funnelDailyWrites(FUNNEL_CAPS, [{ links: 1 }]));
  });
  it("refuses a SITES text that makes the total pass the quota", () => {
    const eight = assessDailyBudget({ SITES: siteList(8) }).combined;
    const r = runBudgetCheck({ SITES: siteList(8), D1_DAILY_WRITE_QUOTA: String(eight - 1) });
    expect(r.code).toBe(1);
    expect(r.lines[0]).toMatch(/is over the quota$/);
    expect(runBudgetCheck({ SITES: siteList(8), D1_DAILY_WRITE_QUOTA: String(eight) }).code).toBe(0);
  });
  it("fails closed when the site list does not load", () => {
    for (const bad of [{ SITES: "{not json" }, { SITE_HOST: "NOT A HOST", PAGE_IDS: '["home"]' }, { SITE_HOST: "links.example.test", PAGE_IDS: "x" }]) {
      const r = runBudgetCheck(bad);
      expect(r.code).toBe(1);
      expect(r.lines[0]).toContain("site list does not load");
    }
  });
  it("fails closed on an unusable account ceiling, by name", () => {
    for (const n of ["ACCOUNT_VIEWS_PER_HOUR", "ACCOUNT_BOT_VIEWS_PER_HOUR"]) {
      const r = runBudgetCheck({ [n]: "12x" });
      expect(r).toEqual({ code: 1, lines: [`::error::unusable budget settings: ${n}`] });
    }
  });
  it("a lower account ceiling lowers the projection", () => {
    const hi = assessDailyBudget({});
    const lo = assessDailyBudget({ ACCOUNT_VIEWS_PER_HOUR: "50" });
    expect(lo.pageViews).toBeLessThan(hi.pageViews);
  });
});

// ---- the gate sees the same environment the Worker's loader reads ----

import budgetsSrc from "../../src/kit/budgets.ts?raw";
import pvSrc from "../../src/pvlimits.ts?raw";
import { KIT_LIMIT_VARS } from "../../src/kit/budgets";
import { DEFAULT_ACCOUNT_BOT_PER_HOUR, DEFAULT_ACCOUNT_HUMAN_PER_HOUR, DEFAULT_BOT_PER_HOUR, DEFAULT_HUMAN_PER_HOUR, DEFAULT_MINT_CLAIMS_PER_HOUR, DEFAULT_MINT_CLAIMS_PER_SITE_HOUR, MINT_CLAIM_VARS, mintClaimDailyWrites, mintClaimsPerSiteHour, PAGE_VIEW_MODE_VARS, PAGE_VIEW_VARS } from "../../src/pvlimits";
import { BUDGET_ENV_VARS } from "../../src/kit/budgetcheck";

describe("the deploy gate reads every variable the Worker's loader reads", () => {
  it("KIT_LIMIT_VARS is exactly the set parseKitLimits reads (enumerated from the source)", () => {
    const read = [...budgetsSrc.matchAll(/\bget\("([A-Z0-9_]+)"/g)].map((m) => m[1]);
    expect(read.length).toBeGreaterThan(0);
    expect([...read].sort()).toEqual([...KIT_LIMIT_VARS].sort());
  });
  it("PAGE_VIEW_VARS is exactly the set pageViewDailyWrites reads", () => {
    const read = [...pvSrc.matchAll(/\be\.([A-Z_]+)/g)].map((m) => m[1]);
    const modeReads = [...pvSrc.matchAll(/parseBeaconMode\(env\?\.([A-Z_]+)\)/g)].map((m) => m[1]);
    expect(read.length).toBeGreaterThan(0);
    expect([...new Set([...read, ...modeReads])].sort()).toEqual([...PAGE_VIEW_VARS, ...PAGE_VIEW_MODE_VARS].sort());
  });
  it("MINT_CLAIM_VARS names the variable the Worker reads", () => {
    expect([...MINT_CLAIM_VARS]).toEqual(["MINT_CLAIMS_PER_HOUR", "MINT_CLAIMS_PER_SITE_HOUR"]);
    expect(pvSrc).toContain("env.MINT_CLAIMS_PER_HOUR");
  });
  it("the gate passes on all of them", () => {
    for (const n of [...KIT_LIMIT_VARS, ...PAGE_VIEW_VARS, ...PAGE_VIEW_MODE_VARS, ...MINT_CLAIM_VARS, "SITES", "SITE_HOST", "PAGE_IDS", "LINK_IDS"]) {
      expect(BUDGET_ENV_VARS).toContain(n);
    }
  });
  it("an override of each kit limit reaches the verdict (a value the Worker refuses fails the gate)", () => {
    const bad: Record<string, string> = {
      ROUTE_BUDGET_GATE: "100001",
      ROUTE_BUDGET_VIEW: "100001",
      MAX_LEADS: "0",
      MAX_KIT_EVENTS: "0",
      DAILY_ALERT_BUDGET: "1001",
      DAILY_SEND_BUDGET: "1001",
      D1_DAILY_WRITE_QUOTA: "999",
      CLICK_DAILY_WRITE_CEILING: "999",
    };
    for (const n of KIT_LIMIT_VARS) {
      expect(bad[n], n).toBeDefined();
      const r = runBudgetCheck({ [n]: bad[n] });
      expect(r.code, n).toBe(1);
      expect(r.lines[0], n).toContain(n);
    }
  });
  it("a kit limit override changes the verdict, not just the validation", () => {
    expect(runBudgetCheck({}).code).toBe(0);
    const warn = runBudgetCheck({ ROUTE_BUDGET_GATE: "6000" });
    expect(warn.lines[0]).toMatch(/^::warning::/);
    expect(runBudgetCheck({ ROUTE_BUDGET_GATE: "20000" }).code).toBe(1);
    expect(runBudgetCheck({ D1_DAILY_WRITE_QUOTA: "50000" }).code).toBe(1);
    expect(runBudgetCheck({ D1_DAILY_WRITE_QUOTA: "2000000" }).lines[0]).toMatch(/: ok$/);
  });
});

describe("the first-click reserve is checked against the number of links", () => {
  // One site, no optional lists: a click is charged 9. At a 1000 ceiling the site's reserve is 200 (20 percent),
  // which holds 22 first clicks (22 x 9 = 198), not 23.
  const ids = (n: number) => JSON.stringify(Array.from({ length: n }, (_, i) => `l${i}`));
  const one = (n: number, extra: Record<string, string> = {}) => ({
    SITE_HOST: "links.example.test",
    PAGE_IDS: '["home"]',
    LINK_IDS: ids(n),
    CLICK_DAILY_WRITE_CEILING: "1000",
    D1_DAILY_WRITE_QUOTA: "999999999",
    ...extra,
  });
  it.each([
    [22, 0],
    [23, 1],
  ])("%i links at a 1000 ceiling: exit %i", (n, code) => {
    const r = runBudgetCheck(one(n));
    expect(r.code).toBe(code);
    if (code === 1) {
      expect(r.lines).toEqual(["::error::CLICK_DAILY_WRITE_CEILING is too small to keep a first click for every link: raise it"]);
    }
  });
  it("the model reports it and the level is fail, whatever the quota", () => {
    expect(assessDailyBudget(one(23)).reserveShort).toBe(true);
    expect(assessDailyBudget(one(23)).level).toBe("fail");
    expect(assessDailyBudget(one(22)).reserveShort).toBe(false);
    expect(assessDailyBudget(one(22)).level).not.toBe("fail");
  });
  it("uses each site's own maximum charge (a site that lists everything is charged 13)", () => {
    const sites = (n: number) =>
      JSON.stringify({
        a: {
          hosts: ["a.example.test"], mode: "beacon", pages: ["home"],
          link_ids: Object.fromEntries(Array.from({ length: n }, (_, i) => [`l${i}`, "home"])),
          sources: ["x"], landings: ["home"], hops: ["blog"],
        },
      });
    // 200 / 13 = 15 first clicks
    expect(assessDailyBudget({ SITES: sites(15), CLICK_DAILY_WRITE_CEILING: "1000", D1_DAILY_WRITE_QUOTA: "999999999" }).reserveShort).toBe(false);
    expect(assessDailyBudget({ SITES: sites(16), CLICK_DAILY_WRITE_CEILING: "1000", D1_DAILY_WRITE_QUOTA: "999999999" }).reserveShort).toBe(true);
  });
  it("more sites share the ceiling, so each site's reserve is smaller", () => {
    const two = JSON.stringify({
      a: { hosts: ["a.example.test"], mode: "beacon", pages: ["home"], link_ids: Object.fromEntries(Array.from({ length: 12 }, (_, i) => [`l${i}`, "home"])) },
      b: { hosts: ["b.example.test"], mode: "beacon", pages: ["home"], link_ids: {} },
    });
    // share 500, reserve 100: 11 first clicks at 9, so 12 links is short
    expect(assessDailyBudget({ SITES: two, CLICK_DAILY_WRITE_CEILING: "1000", D1_DAILY_WRITE_QUOTA: "999999999" }).reserveShort).toBe(true);
    expect(assessDailyBudget({ SITES: two, CLICK_DAILY_WRITE_CEILING: "2000", D1_DAILY_WRITE_QUOTA: "999999999" }).reserveShort).toBe(false);
  });
  it("the defaults and the documented Free-plan pair keep every link a first click up to a large site", () => {
    expect(assessDailyBudget({ SITE_HOST: "links.example.test", PAGE_IDS: '["home"]', LINK_IDS: ids(200) }).reserveShort).toBe(false);
    expect(assessDailyBudget({ SITE_HOST: "links.example.test", PAGE_IDS: '["home"]', LINK_IDS: ids(115), D1_DAILY_WRITE_QUOTA: "100000", CLICK_DAILY_WRITE_CEILING: "7500" }).reserveShort).toBe(false);
  });
});

describe("a click-only deployment (page views off) is checked with the same function", () => {
  it("passes the Free-plan pair and refuses the default ceiling on a Free quota", () => {
    const base = { SITE_HOST: "links.example.test", PAGE_IDS: '["home"]', LINK_IDS: '["alpha"]' };
    expect(runBudgetCheck({ ...base, D1_DAILY_WRITE_QUOTA: "100000", CLICK_DAILY_WRITE_CEILING: "7500" }).code).toBe(0);
    expect(runBudgetCheck({ ...base, D1_DAILY_WRITE_QUOTA: "100000" }).code).toBe(1);
  });
});

describe("the click ceiling setting in the budget check (Free-plan deployment)", () => {
  const free = { D1_DAILY_WRITE_QUOTA: "100000", CLICK_DAILY_WRITE_CEILING: "7500" };
  it("the documented Free-plan pair passes with a warning (98.3 percent, #1223)", () => {
    const r = runBudgetCheck(free);
    expect(r.code).toBe(0);
    expect(r.lines[0]).toMatch(/^::warning::.*above 80 percent$/);
    expect(r.lines[0]).toContain(`${97_641 + FUNNEL_DAILY_WRITES} of 100000`);
    expect(assessDailyBudget(free).combined).toBe(98_399);
  });
  it("refuses the Free-plan pair with observe and 60 proof-of-work mints per hour", () => {
    expect(assessDailyBudget({ ...free, BEACON_MODE: "observe" }).combined).toBe(101_999);
    const env = { ...free, BEACON_MODE: "observe", BEACON_BOT_CHECK: "pow", MINT_CLAIMS_PER_HOUR: "60" };
    expect(assessDailyBudget(env).combined).toBe(107_759);
    expect(runBudgetCheck(env).code).toBe(1);
  });
  it("the Free-plan quota alone (default ceiling) is refused, and so is the ceiling alone on a too-small quota", () => {
    expect(runBudgetCheck({ D1_DAILY_WRITE_QUOTA: "100000" }).code).toBe(1);
    // The beacon is off at the Free-plan ceiling boundary.
    expect(runBudgetCheck({ D1_DAILY_WRITE_QUOTA: "100000", CLICK_DAILY_WRITE_CEILING: String(9_101) }).code).toBe(0);
    expect(runBudgetCheck({ D1_DAILY_WRITE_QUOTA: "100000", CLICK_DAILY_WRITE_CEILING: String(9_102) }).code).toBe(1);
  });
  it("the verdict follows the configured ceiling exactly (the Worker and the check read one value)", () => {
    for (const c of ["1000", "7500", "300000", "5000000"]) {
      const a = assessDailyBudget({ CLICK_DAILY_WRITE_CEILING: c, D1_DAILY_WRITE_QUOTA: "999999999" });
      expect(a.combined).toBe(89_640 + Number(c) + 501 + FUNNEL_DAILY_WRITES);
      expect(combinedDailyWrites(loadKitLimits({ CLICK_DAILY_WRITE_CEILING: c, D1_DAILY_WRITE_QUOTA: "999999999" }), a.pageViews, a.funnel)).toBe(a.combined);
    }
  });
  it("an unusable ceiling fails the deploy check by name, but does not take the kit's own limits down", () => {
    for (const bad of ["999", "10000001", "1e5", "abc", "-1"]) {
      expect(runBudgetCheck({ CLICK_DAILY_WRITE_CEILING: bad })).toEqual({ code: 1, lines: ["::error::unusable budget settings: CLICK_DAILY_WRITE_CEILING"] });
      // the click route refuses and flags it; the kit routes and the owner alerts keep their own limits
      expect(() => loadKitLimits({ CLICK_DAILY_WRITE_CEILING: bad })).not.toThrow();
      expect(assessDailyBudget({ CLICK_DAILY_WRITE_CEILING: bad }).invalid).toEqual(["CLICK_DAILY_WRITE_CEILING"]);
    }
    // another bad variable still refuses the kit, whatever the ceiling says
    expect(() => loadKitLimits({ CLICK_DAILY_WRITE_CEILING: "abc", MAX_LEADS: "0" })).toThrow(KitLimitsError);
  });
  it("the Worker's click parser and the budget loader agree on every usable value", () => {
    for (const v of [undefined, "", "300000", "1000", "10000000", "007500"]) {
      const worker = parseClickCeiling(v);
      expect(worker, String(v)).not.toBeNull();
      expect(loadKitLimits({ CLICK_DAILY_WRITE_CEILING: v, D1_DAILY_WRITE_QUOTA: "999999999" }).clickCeiling, String(v)).toBe(worker);
    }
    for (const v of ["999", "10000001", "12x", "-1", "0"]) {
      expect(parseClickCeiling(v), v).toBeNull();
      expect(assessDailyBudget({ CLICK_DAILY_WRITE_CEILING: v }).invalid, v).toEqual(["CLICK_DAILY_WRITE_CEILING"]);
    }
  });
});

// Part of #1085.
describe("anonymous count reserve", () => {
  const free = { D1_DAILY_WRITE_QUOTA: "100000", CLICK_DAILY_WRITE_CEILING: "7500" };
  it("leaves the default unchanged and reserves the enabled maximum", () => {
    const base = assessDailyBudget(free).combined;
    expect(ANONYMOUS_DAILY_WRITES).toBe(32928);
    expect(ANONYMOUS_PURGE_DAILY_WRITES).toBe(4128);
    for (const flag of [undefined, "", "off"]) expect(assessDailyBudget({ ...free, ANON_COUNTS: flag }).combined).toBe(base);
    expect(assessDailyBudget({ ...free, ANON_COUNTS: "on" }).combined).toBe(base + ANONYMOUS_DAILY_WRITES);
    expect(assessDailyBudget({ ...free, ANON_COUNTS: "cleanup" }).combined).toBe(base + ANONYMOUS_PURGE_DAILY_WRITES);
    expect(runBudgetCheck({ ...free, ANON_COUNTS: "invalid" }).code).toBe(1);
    const result = runBudgetCheck({ ...free, ANON_COUNTS: "on" });
    expect(result.code).toBe(assessDailyBudget({ ...free, ANON_COUNTS: "on" }).level === "fail" ? 1 : 0);
    expect(result.lines.join(" ")).toContain(`anonymous counts ${ANONYMOUS_DAILY_WRITES}`);
  });
});

describe("mint claim budget", () => {
  it("defaults invalid site caps and clamps to the account cap", () => {
    for (const value of [undefined, "0", "-1", "abc", "100001"]) {
      expect(mintClaimsPerSiteHour(value, 1200)).toBe(300);
    }
    expect(mintClaimsPerSiteHour("20", 1200)).toBe(20);
    expect(mintClaimsPerSiteHour("20", 10)).toBe(10);
  });
  it("counts three rows and uses the runtime fallback", () => {
    expect(mintClaimDailyWrites({ MINT_CLAIMS_PER_HOUR: "2" })).toBe(192);
    expect(mintClaimDailyWrites({ MINT_CLAIMS_PER_HOUR: "0" })).toBe(24 * 1200 * 4);
  });
  it("defaults cover the verified view budgets plus one click per view, one token per event (#1196)", () => {
    // Verified views per hour: account ceilings 480 human + 120 bot, per site 120 + 30.
    // Every token is single use, so each view and each click needs its own mint.
    expect(DEFAULT_MINT_CLAIMS_PER_HOUR).toBe(2 * (DEFAULT_ACCOUNT_HUMAN_PER_HOUR + DEFAULT_ACCOUNT_BOT_PER_HOUR));
    expect(DEFAULT_MINT_CLAIMS_PER_SITE_HOUR).toBe(2 * (DEFAULT_HUMAN_PER_HOUR + DEFAULT_BOT_PER_HOUR));
    expect(DEFAULT_MINT_CLAIMS_PER_HOUR).toBe(1200);
    expect(DEFAULT_MINT_CLAIMS_PER_SITE_HOUR).toBe(300);
    expect(mintClaimDailyWrites({})).toBe(115_200);
  });
});

describe("enforce needs the proof of work bot check (#1196)", () => {
  const big = { D1_DAILY_WRITE_QUOTA: "999999999" };
  const enforce = { BEACON_MODE: "enforce", ...big };
  const run = (env: Record<string, string>) => runBudgetCheck(env, { enforceAvailable: true });
  it.each([[undefined], ["none"], ["turnstile"]])("refuses enforce with BEACON_BOT_CHECK %s, naming the variable", (v) => {
    const r = run(v === undefined ? enforce : { ...enforce, BEACON_BOT_CHECK: v });
    expect(r.code).toBe(1);
    expect(r.lines.join(" ")).toContain("BEACON_BOT_CHECK");
    expect(r.lines.join(" ")).toContain("pow");
    expect(r.lines.join(" ")).not.toContain("turnstile");
  });
  it.each([["pow"], ["both"]])("accepts enforce with BEACON_BOT_CHECK %s", (v) => {
    expect(run({ ...enforce, BEACON_BOT_CHECK: v, CLICK_DAILY_WRITE_CEILING: "20000" }).code).toBe(0);
  });
  it("leaves off and observe alone whatever the bot check is", () => {
    for (const m of ["off", "observe"]) for (const v of [undefined, "none", "turnstile", "pow", "both"]) {
      expect(run({ ...big, BEACON_MODE: m, ...(v ? { BEACON_BOT_CHECK: v } : {}) }).code, `${m} ${v}`).toBe(0);
    }
  });
  it("accepts enforce in production at a lowered click ceiling, and refuses it when the Worker would not accept the word", () => {
    expect(runBudgetCheck({ ...enforce, BEACON_BOT_CHECK: "pow", CLICK_DAILY_WRITE_CEILING: "20000" }).code).toBe(0);
    // and at the default quota too, with only the ceiling lowered
    expect(runBudgetCheck({ BEACON_MODE: "enforce", BEACON_BOT_CHECK: "both", CLICK_DAILY_WRITE_CEILING: "20000" }).code).toBe(0);
    const r = runBudgetCheck({ ...enforce, BEACON_BOT_CHECK: "pow", CLICK_DAILY_WRITE_CEILING: "20000" }, { enforceAvailable: false });
    expect(r.code).toBe(1);
    expect(r.lines.join(" ")).toContain("BEACON_MODE");
  });
  it("in production the default click ceiling is refused for enforce, naming CLICK_DAILY_WRITE_CEILING", () => {
    const r = runBudgetCheck({ ...enforce, BEACON_BOT_CHECK: "pow" });
    expect(r.code).toBe(1);
    expect(r.lines.join(" ")).toContain("CLICK_DAILY_WRITE_CEILING");
  });
  it("at the default click ceiling enforce is refused, naming the variables to lower", () => {
    const r = run({ ...enforce, BEACON_BOT_CHECK: "pow" });
    expect(r.code).toBe(1);
    const text = r.lines.join(" ");
    expect(text).toContain("CLICK_DAILY_WRITE_CEILING");
    expect(text).toContain("ACCOUNT_VIEWS_PER_HOUR");
    expect(text).not.toContain("over the quota");
    // a lowered ceiling clears it
    expect(run({ ...enforce, BEACON_BOT_CHECK: "pow", CLICK_DAILY_WRITE_CEILING: "20000" }).code).toBe(0);
  });
  it("the gate reads BEACON_BOT_CHECK", () => {
    expect(BUDGET_ENV_VARS).toContain("BEACON_BOT_CHECK");
  });
});

describe("click claim rows in the budget model (Part of #1143)", () => {
  const withEnforce = <T>(fn: () => T): T => {
    const original = beaconMode.parseBeaconMode;
    const spy = vi.spyOn(beaconMode, "parseBeaconMode").mockImplementation((value, available) =>
      original(value, value === "enforce" ? true : available));
    try { return fn(); } finally { spy.mockRestore(); }
  };
  const quota = { D1_DAILY_WRITE_QUOTA: "999999999" };
  it("adds only the purge delete of each possible click claim row, and only in enforce mode", () => {
    const e = { ...quota, CLICK_DAILY_WRITE_CEILING: "20000" };
    const off = assessDailyBudget(e).combined;
    expect(assessDailyBudget({ ...e, BEACON_MODE: "observe" }).combined - off).toBe(pageViewDailyWrites({ BEACON_MODE: "observe" }) - pageViewDailyWrites({}));
    withEnforce(() => {
      const enforced = assessDailyBudget({ ...e, BEACON_MODE: "enforce" });
      const views = pageViewDailyWritesForMode({}, "enforce") - pageViewDailyWrites({});
      expect(enforced.combined - off - views).toBe(clickClaimRowsPerDay(20_000));
    });
  });
  it("counts click and page-view claim rows together against half the purge capacity, at the boundary", () => {
    withEnforce(() => {
      const viewRows = pageViewClaimRowsPerDay({}, "enforce");
      const half = CLAIM_PURGE_CAPACITY_PER_DAY / 2;
      const per = clickWriteCost({ claim: true });
      const fits = per * (half - viewRows);
      expect(clickClaimRowsPerDay(fits)).toBe(half - viewRows);
      expect(assessDailyBudget({ ...quota, BEACON_MODE: "enforce", CLICK_DAILY_WRITE_CEILING: String(fits) }).claimPurgeShort).toBe(false);
      expect(assessDailyBudget({ ...quota, BEACON_MODE: "enforce", CLICK_DAILY_WRITE_CEILING: String(fits + per) }).claimPurgeShort).toBe(true);
      expect(assessDailyBudget({ ...quota, BEACON_MODE: "off", CLICK_DAILY_WRITE_CEILING: String(fits + per) }).claimPurgeShort).toBe(false);
    });
  });
});

describe("mint claim writes count only where minting is reachable (#1196)", () => {
  const big = { D1_DAILY_WRITE_QUOTA: "999999999" };
  const mint = 24 * 1200 * 4;
  const base = assessDailyBudget(big).combined;
  const withMode = (BEACON_MODE?: string, BEACON_BOT_CHECK?: string) =>
    assessDailyBudget({ ...big, ...(BEACON_MODE ? { BEACON_MODE } : {}), ...(BEACON_BOT_CHECK ? { BEACON_BOT_CHECK } : {}) });
  it("off, and any mode without a proof of work check, reserve no mint writes", () => {
    for (const bot of [undefined, "none", "turnstile"]) {
      expect(withMode(undefined, bot).combined, `off ${bot}`).toBe(base);
      expect(withMode("off", bot).combined, `off ${bot}`).toBe(base);
    }
    const observe = pageViewDailyWrites({ BEACON_MODE: "observe" }) - pageViewDailyWrites({});
    for (const bot of [undefined, "none", "turnstile"]) expect(withMode("observe", bot).combined - base, `observe ${bot}`).toBe(observe);
    expect(base).toBe(89_640 + 300_501 + FUNNEL_DAILY_WRITES);
  });
  it("off with pow still reserves none, because the mint is off", () => {
    expect(withMode("off", "pow").combined).toBe(base);
  });
  it("observe with pow or both includes the mint writes", () => {
    const observe = pageViewDailyWrites({ BEACON_MODE: "observe" }) - pageViewDailyWrites({});
    for (const bot of ["pow", "both"]) expect(withMode("observe", bot).combined - base, bot).toBe(observe + mint);
  });
  it("the Free-plan cap of 60 an hour reserves 5,760 when the mint is on", () => {
    const on = { ...big, BEACON_MODE: "observe", BEACON_BOT_CHECK: "pow" };
    expect(assessDailyBudget({ ...on, MINT_CLAIMS_PER_HOUR: "60" }).combined - assessDailyBudget({ ...on, BEACON_BOT_CHECK: "none" }).combined).toBe(5_760);
  });
  it("an unusable mode with pow is the worst case (counts the mint)", () => {
    expect(withMode("junk", "pow").pageViews - withMode("junk", "none").pageViews).toBe(mint);
  });
  it("the Worker loader and the deploy check agree", () => {
    const e = { ...big, BEACON_MODE: "observe", BEACON_BOT_CHECK: "pow" };
    expect(runBudgetCheck(e).lines[0]).toContain(`page views ${pageViewDailyWrites(e) + mint}`);
    expect(runBudgetCheck({ ...big, BEACON_MODE: "observe" }).lines[0]).toContain(`page views ${pageViewDailyWrites({ BEACON_MODE: "observe" })};`);
  });
});

describe("the enforce override reaches the page-view projection (#1196)", () => {
  const env = { BEACON_MODE: "enforce", CLICK_DAILY_WRITE_CEILING: "20000" };
  it("models the enforce page-view writes, not the unavailable fallback", () => {
    const a = assessDailyBudget({ ...env, D1_DAILY_WRITE_QUOTA: "999999999" }, undefined, true);
    expect(a.pageViews).toBe(pageViewDailyWritesForMode(env, "enforce"));
    expect(a.pageViews).toBe(54_620);
    // production now reads enforce as usable: the same figure as the override
    expect(assessDailyBudget({ ...env, D1_DAILY_WRITE_QUOTA: "999999999" }).pageViews).toBe(54_620);
    // with enforce marked unavailable the mode is unusable and keeps the smaller figure
    expect(assessDailyBudget({ ...env, D1_DAILY_WRITE_QUOTA: "999999999" }, undefined, false).pageViews).toBe(38_540);
  });
  it("refuses a quota that sits inside the gap", () => {
    const big = { ...env, D1_DAILY_WRITE_QUOTA: "999999999" };
    // independent of the override: production figure, swap the page views, add the claim purge deletes
    const expected = assessDailyBudget(big, undefined, false).combined - assessDailyBudget(big, undefined, false).pageViews + pageViewDailyWritesForMode(env, "enforce") + clickClaimPurgeWrites(20_000, "enforce");
    expect(assessDailyBudget(big, undefined, true).combined).toBe(expected);
    expect(assessDailyBudget({ ...env, D1_DAILY_WRITE_QUOTA: String(expected) }, undefined, true).level).not.toBe("fail");
    expect(assessDailyBudget({ ...env, D1_DAILY_WRITE_QUOTA: String(expected - 1) }, undefined, true).level).toBe("fail");
    expect(assessDailyBudget({ ...env, D1_DAILY_WRITE_QUOTA: String(expected - 16_080) }, undefined, true).level).toBe("fail");
  });
});

import { mintClaimRowsPerDay } from "../../src/pvlimits";
import { env as testEnv } from "cloudflare:workers";
import { handleMint, MINT_ROUTE, POW_ROUTE } from "../../src/beacon";
import { counterGet } from "../counters";
import { MINT_CLAIM_PURGE_CAPACITY_PER_DAY, TOKEN_CLAIM_PURGE_CAPACITY_PER_DAY } from "../../src/kit/limits";

describe("mint proof claim purge capacity", () => {
  const env = { BEACON_MODE: "observe", BEACON_BOT_CHECK: "pow", D1_DAILY_WRITE_QUOTA: "999999999" };
  it("covers twice the default production and accepts the exact capacity boundary", () => {
    expect(MINT_CLAIM_PURGE_CAPACITY_PER_DAY).toBe(72_000);
    expect(mintClaimRowsPerDay(env) * 2).toBe(57_600);
    for (const config of [env, { ...env, MINT_CLAIMS_PER_HOUR: "1500" }]) {
      expect(mintClaimRowsPerDay(config) * 2).toBeLessThanOrEqual(MINT_CLAIM_PURGE_CAPACITY_PER_DAY);
      expect(assessDailyBudget(config).mintClaimPurgeShort).toBe(false);
      expect(runBudgetCheck(config).code).toBe(0);
      expect(() => loadKitLimits(config)).not.toThrow();
    }
  });
  it.each([...MINT_CLAIM_VARS])("rejects invalid %s by name alone", (name) => {
    for (const value of ["0", "-1", "abc", "100001"]) {
      expect(runBudgetCheck({ [name]: value })).toEqual({
        code: 1, lines: [`::error::unusable budget settings: ${name}`],
      });
    }
  });
  it.each(["observe", "off"])("rejects invalid bot checks in %s by name alone", (BEACON_MODE) => {
    for (const BEACON_BOT_CHECK of ["captcha", "POW"]) {
      expect(runBudgetCheck({ BEACON_MODE, BEACON_BOT_CHECK })).toEqual({
        code: 1, lines: ["::error::unusable budget settings: BEACON_BOT_CHECK"],
      });
    }
  });
  it("covers the maximum gate traffic under the default write quota", () => {
    expect(runBudgetCheck({ ROUTE_BUDGET_GATE: "7347" }).code).toBe(0);
    const over = runBudgetCheck({ ROUTE_BUDGET_GATE: "7348" });
    expect(over.code).toBe(1);
    expect(over.lines.join(" ")).toContain("over the quota");
    expect(TOKEN_CLAIM_PURGE_CAPACITY_PER_DAY).toBe(288_000);
    expect(TOKEN_CLAIM_PURGE_CAPACITY_PER_DAY - MINT_CLAIM_PURGE_CAPACITY_PER_DAY).toBeGreaterThanOrEqual(7347 * 24 + 24_000);
  });
  it("refuses the next unit at deployment while keeping kit routes available", () => {
    const over = { ...env, BEACON_BOT_CHECK: "both", MINT_CLAIMS_PER_HOUR: "1501" };
    expect(assessDailyBudget(over)).toMatchObject({ level: "fail", mintClaimPurgeShort: true });
    expect(runBudgetCheck(over)).toEqual({
      code: 1, lines: ["::error::mint proof claim rows would outrun the daily mint claim purge: lower MINT_CLAIMS_PER_HOUR"],
    });
    expect(() => loadKitLimits(over)).not.toThrow();
  });
  it.each(["pow", "both"])("flags click_setup_invalid before %s challenges or minting", async (BEACON_BOT_CHECK) => {
    const DB = testEnv.DB;
    const limit = vi.fn(async () => ({ success: true }));
    const config = {
      VIEW_HASH_SECRET: btoa("s".repeat(32)), MINT_LIMITER: { limit },
      ...env, DB, BEACON_BOT_CHECK, MINT_CLAIMS_PER_HOUR: "1501",
      BEACON_HMAC_KEY: "k".repeat(32), BEACON_POW_HMAC_KEY: "p".repeat(32),
      SITES: JSON.stringify({ links: { hosts: ["links.example.test"], mode: "beacon", pages: ["home"] } }),
    };
    const request = (path: string) => new Request(`https://worker.example.test${path}`, {
      method: "POST", headers: { Origin: "https://links.example.test", "CF-Connecting-IP": "198.51.100.7" },
    });
    const now = Date.UTC(2027, 2, 1);
    const allowed = await handleMint(request(POW_ROUTE), { ...config, MINT_CLAIMS_PER_HOUR: "1500" }, now);
    expect(allowed.status).toBe(200);
    limit.mockClear();
    for (const path of [POW_ROUTE, MINT_ROUTE]) {
      await DB.prepare("DELETE FROM click_setup_flag WHERE day = '2027-03-01'").run();
      const response = await handleMint(request(path), config, now);
      expect(limit).not.toHaveBeenCalled();
      expect(response.status).toBe(204);
      expect(await counterGet(DB, "cs-bad", "2027-03-01")).toBe(1);
    }
  });
  it.each([{ BEACON_MODE: "off" }, { BEACON_BOT_CHECK: "none" }, { BEACON_BOT_CHECK: "turnstile" }])(
    "ignores unreachable mint claims with %o", (mode) => {
      const config = { ...env, MINT_CLAIMS_PER_HOUR: "1501", ...mode };
      expect(mintClaimRowsPerDay(config)).toBe(0);
      expect(assessDailyBudget(config).mintClaimPurgeShort).toBe(false);
      expect(() => loadKitLimits(config)).not.toThrow();
    },
  );
});
