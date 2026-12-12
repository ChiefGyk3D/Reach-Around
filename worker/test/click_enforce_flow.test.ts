// SPDX-License-Identifier: Apache-2.0
// Hardening (Part of #1143): single-use claim and replay drop on the click route, in enforce mode only.
// Enforce is selectable in production (ENFORCE_AVAILABLE) but never the default; most of these tests reach it through the test seam.
import { env as testEnv } from "cloudflare:workers";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { normalizeAddress } from "../src/address";
import { BEACON_TTL_SECONDS, clientHashFor, signBeacon } from "../src/beacon";
import { handleClick, handleClickForTest, type Env } from "../src/click";
import { CLICK_ADMIT_CEILING, clickClaimRowsPerDay, clickLimits, clickWriteCost, siteShare } from "../src/clickceiling";

const DB = testEnv.DB;
const KEY = "k".repeat(32);
const IP = "198.51.100.7";
const FIXED = Date.UTC(2027, 2, 14, 12, 0, 0);
const SITES = JSON.stringify({
  links: { hosts: ["links.example.test"], mode: "beacon", pages: ["home"], link_ids: { twitch: "home" } },
});
const UA = "Mozilla/5.0 (X11; Linux x86_64; rv:130.0) Gecko/20100101 Firefox/130.0";
const COST = clickWriteCost({});
const COST_V = clickWriteCost({ claim: true });
const day = new Date(FIXED).toISOString().slice(0, 10);

const env = (over: Partial<Env> = {}): Env => ({
  DB, SITES, CLICK_LIMITER: { limit: async () => ({ success: true }) }, VIEW_HASH_SECRET: btoa("k".repeat(32)),
  BEACON_MODE: "enforce", BEACON_HMAC_KEY: KEY, BEACON_BOT_CHECK: "pow", BEACON_POW_HMAC_KEY: "p".repeat(32), ...over,
});
async function token(ip = IP) {
  const iat = Math.floor(FIXED / 1000) - 5;
  return signBeacon(KEY, { sid: "links", ch: (await clientHashFor(KEY, normalizeAddress(ip)))!, iat, exp: iat + BEACON_TTL_SECONDS });
}
const req = (t?: string, ip = IP) =>
  new Request(`https://worker.example.test/e/c/twitch${t ? `?t=${encodeURIComponent(t)}` : ""}`, {
    method: "POST", headers: { "User-Agent": UA, "CF-Connecting-IP": ip, "Ping-From": "https://links.example.test/" },
  });
const send = (t?: string, e: Env = env(), ip = IP) => handleClickForTest(req(t, ip), e, { enforce: true });
const counters = async () =>
  (await DB.prepare("SELECT key, day, count FROM counters ORDER BY key").all<{ key: string; day: string; count: number }>()).results;
const count = async (key: string) => (await counters()).find((r) => r.key === key && r.day === day)?.count ?? 0;
const claims = async () => (await counters()).filter((r) => r.key.startsWith("jt-"));
const events = async () => (await DB.prepare("SELECT count(*) AS c FROM click_events").first<{ c: number }>())!.c;
const noDrops = (rows: Awaited<ReturnType<typeof counters>>) => rows.filter((r) => !r.key.startsWith("cd-"));
function batchFailure(which: number, afterCommit: boolean) {
  let n = 0;
  const db = new Proxy(DB, { get(target, prop) {
    if (prop === "batch") return async (stmts: D1PreparedStatement[]) => {
      n++;
      if (n === which) { if (afterCommit) await target.batch(stmts); throw new Error("synthetic batch failure"); }
      return target.batch(stmts);
    };
    const value = Reflect.get(target, prop, target);
    return typeof value === "function" ? value.bind(target) : value;
  } });
  return { db, attempts: () => n };
}

beforeEach(async () => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(FIXED);
  for (const t of ["click_src_daily", "click_country_daily", "click_landing_daily", "click_hop_daily", "click_seal", "click_budget", "click_budget_lh", "click_capacity", "click_events", "counters"]) {
    await DB.prepare(`DELETE FROM ${t}`).run();
  }
});
afterEach(() => vi.useRealTimers());

describe("enforce: a verified click is claimed once", () => {
  it("counts the claim write in the charge, in the lane and in the day total", async () => {
    await send(await token());
    expect(await events()).toBe(1);
    expect(await claims()).toHaveLength(1);
    expect(await count("cw-links")).toBe(COST_V);
    expect(await count("cwl-v-links")).toBe(COST_V);
    expect(COST_V).toBe(COST + 1);
  });

  it("drops a replay: nothing stored, no fall to the unverified lane", async () => {
    const t = await token();
    await send(t);
    const before = noDrops(await counters());
    await send(t);
    await send(t);
    expect(await events()).toBe(1);
    expect(noDrops(await counters())).toEqual(before);
    expect(await count("cwl-u-links")).toBe(0);
    expect(await claims()).toHaveLength(1);
  });

  it("admits exactly one of two concurrent uses of one token", async () => {
    const t = await token();
    await Promise.all([send(t), send(t)]);
    expect(await events()).toBe(1);
    expect(await claims()).toHaveLength(1);
    expect(await count("cwl-u-links")).toBe(0);
  });

  it("drops a click the verified budget refuses, with no claim and no unverified write", async () => {
    await DB.prepare("INSERT INTO counters (key, day, count) VALUES ('cw-links', ?1, ?2)").bind(day, clickLimits(siteShare(CLICK_ADMIT_CEILING, 1)).general).run();
    await DB.prepare("INSERT INTO counters (key, day, count) VALUES ('cf-links_twitch', ?1, 1)").bind(day).run();
    await send(await token());
    expect(await events()).toBe(0);
    expect(await claims()).toHaveLength(0);
    expect(await count("cwl-u-links")).toBe(0);
    expect(await count("cwl-v-links")).toBe(0);
  });

  it.each([false, true])("a failed verified batch (after commit=%s) never reaches the unverified lane", async (afterCommit) => {
    const f = batchFailure(1, afterCommit);
    await send(await token(), env({ DB: f.db }));
    expect(await count("cwl-u-links")).toBe(0);
    expect(await events()).toBe(0); // a thrown batch is dropped even if it committed: an undercount, never an extra count
    expect(await claims()).toHaveLength(afterCommit ? 1 : 0);
    expect(f.attempts()).toBeGreaterThanOrEqual(1);
  });

  it("a thrown batch for an already claimed token is dropped, not counted", async () => {
    const t = await token();
    await send(t);
    const before = noDrops(await counters());
    const f = batchFailure(1, false);
    await send(t, env({ DB: f.db }));
    expect(await events()).toBe(1);
    expect(noDrops(await counters())).toEqual(before);
  });

  it("sends a missing or invalid token to the unverified lane, with no claim", async () => {
    const t = await token();
    await send();
    await send("not-a-token");
    await send(t.slice(0, -4) + "AAAA");
    expect(await events()).toBe(3);
    expect(await claims()).toHaveLength(0);
    expect(await count("cwl-u-links")).toBe(3 * COST);
    expect(await count("cwl-v-links")).toBe(0);
  });

  it("a token for another network is invalid, not a replay", async () => {
    await send(await token("203.0.113.9"), env(), IP);
    expect(await events()).toBe(1);
    expect(await claims()).toHaveLength(0);
    expect(await count("cwl-u-links")).toBe(COST);
  });
});

describe("off and observe are unchanged", () => {
  it.each(["off", "observe"])("%s mode writes no claim and counts a repeated token each time", async (mode) => {
    const t = await token();
    const e = env({ BEACON_MODE: mode });
    await handleClick(req(t), e);
    await handleClick(req(t), e);
    expect(await claims()).toHaveLength(0);
    expect(await events()).toBe(2);
    expect(await count("cw-links")).toBe(2 * COST);
    expect(await count(mode === "off" ? "cwl-u-links" : "cwl-v-links")).toBe(2 * COST);
  });

  it("the public handler runs the enforce branch when BEACON_MODE is enforce: the claim is written, a replay is dropped", async () => {
    const t = await token();
    await handleClick(req(t), env());
    expect(await events()).toBe(1);
    expect(await claims()).toHaveLength(1);
    await handleClick(req(t), env());
    expect(await events()).toBe(1);
    expect(await claims()).toHaveLength(1);
  });

  it("the public handler writes no claim when BEACON_MODE is unset (the default is off)", async () => {
    await handleClick(req(await token()), env({ BEACON_MODE: undefined }));
    expect(await events()).toBe(1);
    expect(await claims()).toHaveLength(0);
  });

  it.each([[undefined], ["none"], ["turnstile"]])("enforce with bot check %s is unusable: refused, nothing verified, health flag set", async (bot) => {
    await handleClick(req(await token()), env({ BEACON_BOT_CHECK: bot }));
    expect(await events()).toBe(0);
    expect(await claims()).toHaveLength(0);
    expect(await count("cwl-v-links")).toBe(0);
    expect(await count("cs-bad")).toBe(1);
  });

  it.each([["pow"], ["both"]])("enforce with %s and no usable BEACON_POW_HMAC_KEY is unusable: refused, nothing verified, health flag set", async (bot) => {
    for (const k of [undefined, "short", ""]) {
      await DB.prepare("DELETE FROM counters").run();
      await DB.prepare("DELETE FROM click_events").run();
      await handleClick(req(await token()), env({ BEACON_BOT_CHECK: bot, BEACON_POW_HMAC_KEY: k }));
      expect(await events(), String(k)).toBe(0);
      expect(await claims(), String(k)).toHaveLength(0);
      expect(await count("cwl-v-links"), String(k)).toBe(0);
      expect(await count("cs-bad"), String(k)).toBe(1);
    }
  });

  it("enforce with pow and a usable BEACON_POW_HMAC_KEY is accepted, and observe never needs the pow key", async () => {
    await handleClick(req(await token()), env({ BEACON_BOT_CHECK: "pow", BEACON_POW_HMAC_KEY: "p".repeat(32) }));
    expect(await events()).toBe(1);
    expect(await count("cs-bad")).toBe(0);
    await DB.prepare("DELETE FROM counters").run();
    await handleClick(req(await token()), env({ BEACON_MODE: "observe", BEACON_BOT_CHECK: "pow", BEACON_POW_HMAC_KEY: undefined }));
    expect(await count("cs-bad")).toBe(0);
  });

  it("enforce with no usable beacon key counts nothing as verified and sets the health flag", async () => {
    await handleClick(req(await token()), env({ BEACON_HMAC_KEY: undefined }));
    expect(await claims()).toHaveLength(0);
    expect(await count("cwl-v-links")).toBe(0);
    expect(await count("cs-bad")).toBe(1);
  });
});

describe("claim rows in the budget model", () => {
  it("bounds click claim rows by the ceiling over the smallest verified charge", () => {
    expect(clickClaimRowsPerDay(300_000)).toBe(Math.floor(300_000 / COST_V));
    expect(clickClaimRowsPerDay(1_000)).toBe(Math.floor(1_000 / COST_V));
  });
});
