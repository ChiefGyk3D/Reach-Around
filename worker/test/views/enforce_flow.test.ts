// SPDX-License-Identifier: Apache-2.0
import { beforeEach, expect, it } from "vitest";
import { normalizeAddress } from "../../src/address";
import { BEACON_TTL_SECONDS, clientHashFor, signBeacon } from "../../src/beacon";
import { handleViewForTest } from "../../src/view";
import { DB, IP4, NOW, beacon, clearAll, dumpDatabase, makeEnv, rows } from "./helpers";

const key = "k".repeat(32);
const hour = String(Math.floor(NOW / 3600000)).padStart(8, "0");
const env = (over: Parameters<typeof makeEnv>[0] = {}) => makeEnv({
  BEACON_MODE: "enforce", BEACON_HMAC_KEY: key, BEACON_BOT_CHECK: "pow", BEACON_POW_HMAC_KEY: "p".repeat(32), ...over,
});
async function token(ip = IP4) {
  const iat = Math.floor(NOW / 1000) - 5;
  return signBeacon(key, { sid: "links", ch: (await clientHashFor(key, normalizeAddress(ip)))!, iat, exp: iat + BEACON_TTL_SECONDS });
}
async function send(t?: string, ip = IP4, e = env()) {
  return handleViewForTest(beacon({ path: t ? `/e/v/home?t=${encodeURIComponent(t)}` : undefined,
    headers: { "CF-Connecting-IP": ip } }), e, NOW, 1000, { enforce: true });
}
async function counters() {
  return (await DB.prepare("SELECT key, day, count FROM counters ORDER BY key").all<{ key: string; day: string; count: number }>()).results;
}
async function meta(keyName: string) {
  return Number((await DB.prepare("SELECT value FROM view_meta WHERE key = ?1").bind(keyName).first<{ value: string }>())?.value ?? 0);
}
const budget = (cls: string, site = "links") => `bud:${hour}:${site}:${cls}`;
async function claims() { return (await counters()).filter((r) => r.key.startsWith("jt-")); }
function batchFailure(which: number, afterCommit = false): { db: D1Database; attempts: () => number } {
  let n = 0;
  const db = new Proxy(DB, { get(target, prop) {
    if (prop === "batch") return async (stmts: D1PreparedStatement[]) => {
      n++;
      if (n === which) {
        if (afterCommit) await target.batch(stmts);
        throw new Error("synthetic batch failure");
      }
      return target.batch(stmts);
    };
    const value = Reflect.get(target, prop, target);
    return typeof value === "function" ? value.bind(target) : value;
  } });
  return { db, attempts: () => n };
}
beforeEach(async () => { await clearAll(); await DB.prepare("DELETE FROM counters").run(); });

function countingDb(): { db: D1Database; calls: () => number } {
  let n = 0;
  const db = new Proxy(DB, { get(target, prop) {
    if (prop === "batch") return async (stmts: D1PreparedStatement[]) => { n++; return target.batch(stmts); };
    const value = Reflect.get(target, prop, target);
    return typeof value === "function" ? value.bind(target) : value;
  } });
  return { db, calls: () => n };
}
async function snapshot() {
  return JSON.stringify([await counters(), (await DB.prepare("SELECT key, value FROM view_meta ORDER BY key").all()).results, await rows()]);
}

it("replay stores one verified view, one claim and nothing for the replay", async () => {
  const t = await token();
  await send(t);
  const before = await snapshot();
  const c = countingDb();
  await send(t, IP4, env({ DB: c.db }));
  expect(await snapshot()).toBe(before);
  expect(c.calls()).toBe(1); // the one verified batch, which writes nothing; no unverified batch follows
  expect(await rows()).toHaveLength(1);
  expect(await meta(budget("pvv"))).toBe(1);
  expect(await meta(budget("pv"))).toBe(0);
  expect(await claims()).toHaveLength(1);
  expect((await counters()).filter((r) => r.key.startsWith("pvl-"))).toEqual([
    expect.objectContaining({ key: "pvl-v-links", count: 1 }),
  ]);
});

it("missing token uses the unverified lane", async () => {
  await send();
  expect(await rows()).toHaveLength(1);
  expect(await meta(budget("pv"))).toBe(1);
  expect(await meta(budget("pvv"))).toBe(0);
  expect(await claims()).toHaveLength(0);
});

it("invalid token uses the unverified lane", async () => {
  const t = await token();
  await send(t.slice(0, -4) + "AAAA");
  await send("not-a-token");
  expect(await rows()).toHaveLength(2);
  expect(await meta(budget("pv"))).toBe(2);
  expect(await meta(budget("pvv"))).toBe(0);
  expect(await claims()).toHaveLength(0);
});

it("starvation of the unverified quarter leaves verified capacity", async () => {
  const e = env({ VIEWS_PER_HOUR: "8", ACCOUNT_VIEWS_PER_HOUR: "32" });
  await send(undefined, "198.51.100.1", e); await send(undefined, "198.51.101.1", e);
  await send(undefined, "198.51.102.1", e);
  await send(await token(), IP4, e);
  expect(await rows()).toHaveLength(3);
  expect(await meta(budget("pv"))).toBe(2);
  expect(await meta(budget("pvv"))).toBe(1);
  expect(await claims()).toHaveLength(1);
});

it.each([["site", "links"], ["account", "_all"]])("%s verified budget full drops the view with no further write", async (_label, site) => {
  await DB.prepare("INSERT INTO view_meta (key, value) VALUES (?1, '8')").bind(budget("pvv", site)).run();
  const before = await snapshot();
  const c = countingDb();
  await send(await token(), IP4, env({ DB: c.db, VIEWS_PER_HOUR: "8", ACCOUNT_VIEWS_PER_HOUR: "8" }));
  expect(c.calls()).toBe(1);
  expect(await snapshot()).toBe(before);
  expect(await rows()).toHaveLength(0);
  expect(await meta(budget("pv"))).toBe(0);
  expect(await claims()).toHaveLength(0);
});

it("concurrent replay admits exactly one verified view", async () => {
  const t = await token(); const e = env();
  await Promise.all([send(t, IP4, e), send(t, IP4, e)]);
  expect(await rows()).toHaveLength(1);
  expect(await meta(budget("pvv"))).toBe(1);
  expect(await meta(budget("pv"))).toBe(0);
  expect(await claims()).toHaveLength(1);
});

it.each([false, true])("batch error after commit=%s counts exactly once", async (afterCommit) => {
  const f = batchFailure(1, afterCommit);
  await send(await token(), IP4, env({ DB: f.db }));
  expect(f.attempts()).toBe(1);
  expect(await rows()).toHaveLength(afterCommit ? 1 : 0);
  expect(await meta(budget("pvv"))).toBe(afterCommit ? 1 : 0);
  expect(await meta(budget("pv"))).toBe(0);
  expect(await claims()).toHaveLength(afterCommit ? 1 : 0);
  expect((await counters()).filter((r) => r.key.startsWith("pvl-")).reduce((n, r) => n + r.count, 0)).toBe(afterCommit ? 1 : 0);
});

it("a thrown batch for an already claimed token drops the view", async () => {
  const t = await token();
  await send(t);
  const before = await snapshot();
  const f = batchFailure(1, false);
  await send(t, IP4, env({ DB: f.db }));
  expect(await snapshot()).toBe(before);
  expect(await rows()).toHaveLength(1);
});

it("does not spend a claim when the event insert is ignored", async () => {
  await DB.prepare("CREATE TRIGGER enforce_ignore_event BEFORE INSERT ON view_events BEGIN SELECT RAISE(IGNORE); END").run();
  try {
    await send(await token());
    expect(await rows()).toHaveLength(0);
    expect(await claims()).toHaveLength(0);
  } finally {
    await DB.prepare("DROP TRIGGER enforce_ignore_event").run();
  }
});

function failing(batchThrows: boolean): { db: D1Database; attempts: () => number; reads: () => number } {
  let n = 0, r = 0;
  const db = new Proxy(DB, { get(target, prop) {
    if (prop === "batch") return async (stmts: D1PreparedStatement[]) => {
      n++;
      if (batchThrows) throw new Error("synthetic batch failure");
      return target.batch(stmts);
    };
    if (prop === "prepare") return (sql: string) => {
      if (sql.startsWith("SELECT 1 AS x FROM counters")) {
        r++;
        return { bind: () => ({ first: async () => { throw new Error("synthetic claim read failure"); } }) };
      }
      return target.prepare(sql);
    };
    const value = Reflect.get(target, prop, target);
    return typeof value === "function" ? value.bind(target) : value;
  } });
  return { db, attempts: () => n, reads: () => r };
}

it("verified batch failure drops the view without a claim read, no unverified fall-through", async () => {
  const before = await snapshot();
  const f = failing(true);
  await send(await token(), IP4, env({ DB: f.db }));
  expect(f.attempts()).toBe(1);
  expect(f.reads()).toBe(0);
  expect(await snapshot()).toBe(before);
  expect(await rows()).toHaveLength(0);
  expect(await claims()).toHaveLength(0);
  expect(await meta(budget("pv"))).toBe(0);
  expect(await meta(budget("pvv"))).toBe(0);
});

it("refused verified batch then a failing claim read drops the view, no unverified fall-through", async () => {
  await DB.prepare("INSERT INTO view_meta (key, value) VALUES (?1, '8')").bind(budget("pvv")).run();
  const before = await snapshot();
  const f = failing(false);
  await send(await token(), IP4, env({ DB: f.db, VIEWS_PER_HOUR: "8", ACCOUNT_VIEWS_PER_HOUR: "8" }));
  expect(f.attempts()).toBe(1);
  expect(f.reads()).toBe(1);
  expect(await snapshot()).toBe(before);
  expect(await rows()).toHaveLength(0);
  expect(await claims()).toHaveLength(0);
  expect(await meta(budget("pv"))).toBe(0);
});

it("stored rows contain only approved counter keys and no raw address or jti", async () => {
  const t = await token();
  const jti = JSON.parse(atob(t.split(".")[1].replace(/-/g, "+").replace(/_/g, "/"))).jti as string;
  await send(t); await send();
  const all = await counters();
  expect(all.some((r) => /^jt-[0-9a-f]{40}$/.test(r.key))).toBe(true);
  for (const r of all) expect(r.key).toMatch(/^(?:pvl-[uv]-links|jt-[0-9a-f]{40})$/);
  const dump = await dumpDatabase();
  expect(dump).not.toContain(IP4);
  expect(dump).not.toContain(jti);
});

it("verified and unverified client caps are independent", async () => {
  const e = env({ VIEWS_PER_HOUR: "40", ACCOUNT_VIEWS_PER_HOUR: "80", CLIENT_VIEWS_PER_HOUR: "4" });
  await send(undefined, IP4, e); await send(undefined, IP4, e);
  await send(await token(), IP4, e); await send(await token(), IP4, e);
  expect(await rows()).toHaveLength(3);
  expect(await meta(budget("pv"))).toBe(1);
  expect(await meta(budget("pvv"))).toBe(2);
  expect(await claims()).toHaveLength(2);
});
