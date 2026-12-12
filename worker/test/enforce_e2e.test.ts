// SPDX-License-Identifier: Apache-2.0
// Hardening (Part of #1142): the view route and the click route together in enforce mode, one token per event.
// Enforce is not available in production (ENFORCE_AVAILABLE), so both routes are reached through their test seams.
import { env as testEnv } from "cloudflare:workers";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { normalizeAddress } from "../src/address";
import { BEACON_TTL_SECONDS, clientHashFor, signBeacon } from "../src/beacon";
import { handleClick, handleClickForTest, type Env as ClickEnv } from "../src/click";
import { CLICK_ADMIT_CEILING, clickLimits, clickWriteCost, siteShare } from "../src/clickceiling";
import { handleView, handleViewForTest } from "../src/view";
import { IP4, NOW, beacon, clearAll, makeEnv, rows } from "./views/helpers";

const DB = testEnv.DB;
const KEY = "k".repeat(32);
const SITES = JSON.stringify({
  links: { hosts: ["links.example.test"], mode: "beacon", pages: ["home"], link_ids: { twitch: "home" } },
});
const UA = "Mozilla/5.0 (X11; Linux x86_64; rv:130.0) Gecko/20100101 Firefox/130.0";
const COST = clickWriteCost({});
const COST_V = clickWriteCost({ claim: true });
const day = new Date(NOW).toISOString().slice(0, 10);
const hour = String(Math.floor(NOW / 3600000)).padStart(8, "0");
const budget = (cls: string) => `bud:${hour}:links:${cls}`;

// Enforce needs the pow bot check and its key (beaconSetup); observe and off do not.
const ENFORCE_BOT = { BEACON_BOT_CHECK: "pow", BEACON_POW_HMAC_KEY: "p".repeat(32) };
const viewEnv = (over: Parameters<typeof makeEnv>[0] = {}) => makeEnv({ BEACON_MODE: "enforce", BEACON_HMAC_KEY: KEY, ...ENFORCE_BOT, ...over });
const clickEnv = (over: Partial<ClickEnv> = {}): ClickEnv => ({
  DB, SITES, CLICK_LIMITER: { limit: async () => ({ success: true }) }, VIEW_HASH_SECRET: btoa(KEY),
  BEACON_MODE: "enforce", BEACON_HMAC_KEY: KEY, ...ENFORCE_BOT, ...over,
});
async function token() {
  const iat = Math.floor(NOW / 1000) - 5;
  return signBeacon(KEY, { sid: "links", ch: (await clientHashFor(KEY, normalizeAddress(IP4)))!, iat, exp: iat + BEACON_TTL_SECONDS });
}
const viewReq = (t?: string, ip = IP4) =>
  beacon({ path: t ? `/e/v/home?t=${encodeURIComponent(t)}` : undefined, headers: { "CF-Connecting-IP": ip } });
const clickReq = (t?: string) =>
  new Request(`https://worker.example.test/e/c/twitch${t ? `?t=${encodeURIComponent(t)}` : ""}`, {
    method: "POST", headers: { "User-Agent": UA, "CF-Connecting-IP": IP4, "Ping-From": "https://links.example.test/" },
  });
const view = (t?: string, e = viewEnv(), ip = IP4) => handleViewForTest(viewReq(t, ip), e, NOW, 1000, { enforce: true });
const click = (t?: string, e = clickEnv()) => handleClickForTest(clickReq(t), e, { enforce: true });

const counters = async () =>
  (await DB.prepare("SELECT key, day, count FROM counters ORDER BY key").all<{ key: string; day: string; count: number }>()).results;
const count = async (key: string) => (await counters()).find((r) => r.key === key && r.day === day)?.count ?? 0;
const claims = async () => (await counters()).filter((r) => r.key.startsWith("jt-"));
const events = async () => (await DB.prepare("SELECT count(*) AS c FROM click_events").first<{ c: number }>())!.c;
const meta = async (k: string) =>
  Number((await DB.prepare("SELECT value FROM view_meta WHERE key = ?1").bind(k).first<{ value: string }>())?.value ?? 0);
const noDrops = (r: Awaited<ReturnType<typeof counters>>) => r.filter((x) => !x.key.startsWith("cd-"));
async function snapshot() {
  return JSON.stringify([noDrops(await counters()), (await DB.prepare("SELECT key, value FROM view_meta ORDER BY key").all()).results, await rows(), await events()]);
}
function throwingBatch(): { db: D1Database; attempts: () => number } {
  let n = 0;
  const db = new Proxy(DB, { get(target, prop) {
    if (prop === "batch") return async () => { n++; throw new Error("synthetic batch failure"); };
    const value = Reflect.get(target, prop, target);
    return typeof value === "function" ? value.bind(target) : value;
  } });
  return { db, attempts: () => n };
}

beforeEach(async () => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(NOW);
  await clearAll();
  for (const t of ["click_src_daily", "click_country_daily", "click_landing_daily", "click_hop_daily", "click_seal", "click_budget", "click_budget_lh", "click_capacity", "click_events", "counters"]) {
    await DB.prepare(`DELETE FROM ${t}`).run();
  }
});
afterEach(() => vi.useRealTimers());

describe("enforce end to end: one token per event", () => {
  it("a view with token A then a click with token B are both accepted, with two claims", async () => {
    await view(await token());
    await click(await token());
    expect(await rows()).toHaveLength(1);
    expect(await events()).toBe(1);
    expect(await claims()).toHaveLength(2);
    expect(await meta(budget("pvv"))).toBe(1);
    expect(await meta(budget("pv"))).toBe(0);
    expect(await count("pvl-v-links")).toBe(1);
    expect(await count("cw-links")).toBe(COST_V);
    expect(await count("cwl-v-links")).toBe(COST_V);
    expect(await count("cwl-u-links")).toBe(0);
  });

  it("the same token used for a view then a click drops the click as a replay", async () => {
    const t = await token();
    await view(t);
    const before = await snapshot();
    await click(t);
    expect(await snapshot()).toBe(before);
    expect(await events()).toBe(0);
    expect(await claims()).toHaveLength(1);
    expect(await count("cwl-u-links")).toBe(0);
  });

  it("the same token used for a click then a view drops the view as a replay", async () => {
    const t = await token();
    await click(t);
    const before = await snapshot();
    await view(t);
    expect(await snapshot()).toBe(before);
    expect(await rows()).toHaveLength(0);
    expect(await claims()).toHaveLength(1);
    expect(await meta(budget("pv"))).toBe(0);
  });

  it("tokenless events use the unverified lane at its reduced budget and leave verified budgets alone", async () => {
    const e = viewEnv({ VIEWS_PER_HOUR: "8", ACCOUNT_VIEWS_PER_HOUR: "32" });
    for (const ip of ["198.51.100.1", "198.51.101.1", "198.51.102.1"]) await view(undefined, e, ip);
    expect(await rows()).toHaveLength(2); // a quarter of the site budget, not all of it
    expect(await meta(budget("pv"))).toBe(2);
    expect(await meta(budget("pvv"))).toBe(0);
    await click();
    expect(await events()).toBe(1);
    expect(await count("cwl-u-links")).toBe(COST);
    expect(await count("cwl-v-links")).toBe(0);
    expect(await count("pvl-v-links")).toBe(0);
    expect(await claims()).toHaveLength(0);
  });

  it.each([["verified", true], ["tokenless", false]])("a thrown admission batch drops a %s event on both routes", async (_l, withToken) => {
    const before = await snapshot();
    const v = throwingBatch();
    await view(withToken ? await token() : undefined, viewEnv({ DB: v.db }));
    const c = throwingBatch();
    await click(withToken ? await token() : undefined, clickEnv({ DB: c.db }));
    expect(v.attempts()).toBeGreaterThanOrEqual(1);
    expect(c.attempts()).toBeGreaterThanOrEqual(1);
    expect(await snapshot()).toBe(before);
    expect(await rows()).toHaveLength(0);
    expect(await events()).toBe(0);
    expect(await claims()).toHaveLength(0);
  });

  it("at the verified budget limit the next verified event is dropped, not downgraded", async () => {
    await DB.prepare("INSERT INTO view_meta (key, value) VALUES (?1, '8')").bind(budget("pvv")).run();
    await DB.prepare("INSERT INTO counters (key, day, count) VALUES ('cw-links', ?1, ?2)").bind(day, clickLimits(siteShare(CLICK_ADMIT_CEILING, 1)).general).run();
    await DB.prepare("INSERT INTO counters (key, day, count) VALUES ('cf-links_twitch', ?1, 1)").bind(day).run();
    const before = await snapshot();
    await view(await token(), viewEnv({ VIEWS_PER_HOUR: "8", ACCOUNT_VIEWS_PER_HOUR: "8" }));
    await click(await token());
    expect(await snapshot()).toBe(before);
    expect(await rows()).toHaveLength(0);
    expect(await events()).toBe(0);
    expect(await claims()).toHaveLength(0);
    expect(await meta(budget("pv"))).toBe(0);
    expect(await count("cwl-u-links")).toBe(0);
  });
});

describe("enforce without the pow bot check is unusable end to end", () => {
  it.each([[undefined], ["none"], ["turnstile"]])("bot check %s: no accepted view or click, no claim, health flag set", async (bot) => {
    const t = await token();
    await handleView(viewReq(t), viewEnv({ BEACON_BOT_CHECK: bot }), NOW);
    await handleClick(clickReq(t), clickEnv({ BEACON_BOT_CHECK: bot }));
    expect(await rows()).toHaveLength(0);
    expect(await events()).toBe(0);
    expect(await claims()).toHaveLength(0);
    expect(await count("cs-bad")).toBe(1);
  });
});

describe("off and observe are unchanged end to end", () => {
  it.each(["off", "observe"])("%s mode writes no claim rows for views or clicks", async (mode) => {
    const t = await token();
    const ve = viewEnv({ BEACON_MODE: mode });
    const ce = clickEnv({ BEACON_MODE: mode });
    await handleView(viewReq(t), ve, NOW);
    await handleView(viewReq(t), ve, NOW);
    await handleClick(clickReq(t), ce);
    await handleClick(clickReq(t), ce);
    expect(await claims()).toHaveLength(0);
    expect(await rows()).toHaveLength(2);
    expect(await events()).toBe(2);
    expect(await meta(budget("pvv"))).toBe(0);
    expect(await count("cw-links")).toBe(2 * COST);
  });
});
