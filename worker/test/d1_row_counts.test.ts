// SPDX-License-Identifier: Apache-2.0
// Issue #1212: the D1 cost of each handler, measured, and pinned. A change that adds a query or a row to
// any of these paths fails here and has to update the number on purpose (and docs/design/storage-measurements.md).
import { env as testEnv } from "cloudflare:workers";
import { afterAll, afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import worker from "../src/index";
import { handleClick, type Env as ClickEnv } from "../src/click";
import { normalizeAddress } from "../src/address";
import { BEACON_TTL_SECONDS, clientHashFor, handleMint, signBeacon, type MintEnv } from "../src/beacon";
import { pageViewWritesPerView } from "../src/pvlimits";
import { handleView } from "../src/view";
import { issueChallenge, proofEncoding } from "../src/pow";
import { beacon, makeEnv, IP4 } from "./views/helpers";
import { clearTables, countingDb, emptyTally, measure, printTable, record, traceLines, type Tally } from "./d1_measure";

const DB = testEnv.DB;
// A fixed instant makes every day and hour key, and so every figure, independent of when the suite runs.
const T0 = Date.parse("2027-03-14T12:00:30Z");
const UA = "Mozilla/5.0 (X11; Linux x86_64; rv:130.0) Gecko/20100101 Firefox/130.0";

function seen(label: string, cost: Tally): Tally {
  record(label, cost);
  return cost;
}
type Want = { queries: number; statements: number; rows_read: number; rows_written: number };
function pin(label: string, cost: Tally, want: Want): void {
  seen(label, cost);
  expect({ queries: cost.queries, statements: cost.statements, rows_read: cost.rows_read, rows_written: cost.rows_written, unmetered: cost.unmetered }, label).toEqual({ ...want, unmetered: 0 });
}

beforeEach(async () => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(T0);
  await clearTables();
  await clearTables(testEnv.LEADS_DB);
});
afterEach(() => vi.useRealTimers());
afterAll(() => console.log(`\n${printTable()}\n`));

describe("the local D1 reports row counts", () => {
  it("meta.rows_read and meta.rows_written are numbers and move with the work", async () => {
    const w = await DB.prepare("INSERT INTO view_meta (key, value) VALUES ('probe', '1')").run();
    expect(typeof w.meta.rows_written).toBe("number");
    expect(w.meta.rows_written).toBeGreaterThan(0);
    const r = await DB.prepare("SELECT value FROM view_meta WHERE key = 'probe'").all();
    expect(typeof r.meta.rows_read).toBe("number");
    expect(r.meta.rows_read).toBeGreaterThan(0);
  });
});

const SITES = JSON.stringify({
  links: {
    hosts: ["links.example.test"], mode: "beacon", pages: ["home"], link_ids: { twitch: "home", kick: "home" },
    sources: ["instagram", "bluesky"],
  },
  plain: { hosts: ["plain.example.test"], mode: "beacon", pages: ["home"], link_ids: { twitch: "home", kick: "home" } },
});
let n = 0;
const clickEnv = (over: Partial<ClickEnv> & Record<string, unknown> = {}): ClickEnv => ({
  DB, SITES, CLICK_LIMITER: { limit: async () => ({ success: true }) }, VIEW_HASH_SECRET: btoa("k".repeat(32)), ...over,
});
const click = (host: string, id: string, qs = "", extra: Record<string, string> = {}) =>
  new Request(`https://worker.example.test/e/c/${id}${qs}`, {
    method: "POST",
    headers: { "User-Agent": UA, "CF-Connecting-IP": `198.51.100.${++n % 250}`, "Ping-From": `https://${host}/`, ...extra },
  });

describe("page view (BEACON_MODE off, defaults)", () => {
  it("accepted: first human view, then a repeat by the same client in the same hour", async () => {
    const env = makeEnv();
    const first = await measure((db) => handleView(beacon(), { ...env, DB: db }, T0));
    pin("view accepted, first view of the visitor", first.cost, { queries: 1, statements: 6, rows_read: 5, rows_written: 9 });
    console.log(`first view, per statement:\n${traceLines(first.cost).join("\n")}`);
    expect(pageViewWritesPerView("off", false, false)).toBeGreaterThanOrEqual(first.cost.rows_written);
    const again = await measure((db) => handleView(beacon(), { ...env, DB: db }, T0 + 60_000));
    pin("view accepted, repeat (same client, same hour)", again.cost, { queries: 1, statements: 6, rows_read: 13, rows_written: 8 });
    console.log(`repeat view, per statement:\n${traceLines(again.cost).join("\n")}`);
    expect((await DB.prepare("SELECT COUNT(*) AS c FROM view_events").first<{ c: number }>())!.c).toBe(2);
  });

  it("refused: the hourly budget is spent", async () => {
    const env = makeEnv({ VIEWS_PER_HOUR: "1" });
    await handleView(beacon(), env, T0);
    const refused = await measure((db) => handleView(beacon({ headers: { "CF-Connecting-IP": "198.51.100.99" } }), { ...env, DB: db }, T0));
    pin("view refused (hourly budget spent)", refused.cost, { queries: 1, statements: 6, rows_read: 3, rows_written: 0 });
    expect((await DB.prepare("SELECT COUNT(*) AS c FROM view_events").first<{ c: number }>())!.c).toBe(1);
  });
});

describe("first view by beacon mode and geography", () => {
  it.each([
    ["off", "city", false, 10],
    ["observe", "region", false, 10],
    ["observe", "region", true, 10],
    ["observe", "city", false, 11],
    ["observe", "city", true, 11],
    ["enforce", "region", false, 10],
    ["enforce", "region", true, 11],
    ["enforce", "city", false, 11],
    ["enforce", "city", true, 12],
  ] as const)("%s, %s, token %s", async (mode, geo, verified, writes) => {
    const key = "k".repeat(32);
    const env = makeEnv({ BEACON_MODE: mode, GEO_LEVEL: geo, BEACON_HMAC_KEY: key,
      BEACON_BOT_CHECK: "pow", BEACON_POW_HMAC_KEY: "p".repeat(32) });
    const iat = Math.floor(T0 / 1000) - 5;
    const token = verified && await signBeacon(key, {
      sid: "links", ch: (await clientHashFor(key, normalizeAddress(IP4)))!, iat, exp: iat + BEACON_TTL_SECONDS,
    });
    const request = beacon({ path: token ? `/e/v/home?t=${encodeURIComponent(token)}` : undefined,
      cf: { country: "US", regionCode: "MA", city: "Boston" } });
    const { cost } = await measure((db) => handleView(request, { ...env, DB: db }, T0));
    seen(`view ${mode} ${geo}, ${verified ? "verified" : "no token"}`, cost);
    expect(cost.unmetered).toBe(0);
    expect(cost.queries).toBe(1);
    expect(await DB.prepare("SELECT COUNT(*) FROM view_events").first<number>("COUNT(*)")).toBe(1);
    expect(cost.rows_written).toBe(writes);
    expect(pageViewWritesPerView(mode, geo === "city", verified)).toBeGreaterThanOrEqual(cost.rows_written);
  });
});

describe("click", () => {
  it("accepted without sources: first click of a link of the day, then a later one", async () => {
    const first = await measure((db) => handleClick(click("plain.example.test", "twitch"), clickEnv({ DB: db })));
    pin("click accepted, no sources, first of link today", first.cost, { queries: 3, statements: 8, rows_read: 8, rows_written: 8 });
    console.log(`first click, per statement:\n${traceLines(first.cost).join("\n")}`);
    const later = await measure((db) => handleClick(click("plain.example.test", "twitch"), clickEnv({ DB: db })));
    pin("click accepted, no sources, later click of same link", later.cost, { queries: 3, statements: 8, rows_read: 17, rows_written: 6 });
    expect((await DB.prepare("SELECT COUNT(*) AS c FROM click_events").first<{ c: number }>())!.c).toBe(2);
  });

  it("accepted with sources configured (?s=instagram): first, then later", async () => {
    const first = await measure((db) => handleClick(click("links.example.test", "twitch", "?s=instagram"), clickEnv({ DB: db })));
    pin("click accepted, with sources, first of link today", first.cost, { queries: 3, statements: 9, rows_read: 11, rows_written: 9 });
    const later = await measure((db) => handleClick(click("links.example.test", "twitch", "?s=bluesky"), clickEnv({ DB: db })));
    pin("click accepted, with sources, later click of same link", later.cost, { queries: 3, statements: 9, rows_read: 25, rows_written: 8 });
    expect((await DB.prepare("SELECT COUNT(*) AS c FROM click_events").first<{ c: number }>())!.c).toBe(2);
  });

  it("opted out (Sec-GPC), defaults: nothing is stored", async () => {
    const r = await measure((db) => handleClick(click("plain.example.test", "twitch", "", { "Sec-GPC": "1" }), clickEnv({ DB: db })));
    pin("click opted out (GPC), defaults", r.cost, { queries: 0, statements: 0, rows_read: 0, rows_written: 0 });
    const dnt = await measure((db) => handleClick(click("plain.example.test", "twitch", "", { DNT: "1" }), clickEnv({ DB: db })));
    pin("click opted out (DNT), defaults", dnt.cost, { queries: 0, statements: 0, rows_read: 0, rows_written: 0 });
  });

  it("opted out with ANON_COUNTS=on and ?a=1: the anonymous counter lane", async () => {
    const env = (db: D1Database) => clickEnv({ DB: db, ANON_COUNTS: "on" });
    const a = await measure((db) => handleClick(click("plain.example.test", "twitch", "?a=1", { "Sec-GPC": "1" }), env(db)));
    pin("click opted out (GPC), ANON_COUNTS=on, first", a.cost, { queries: 1, statements: 3, rows_read: 1, rows_written: 6 });
    const b = await measure((db) => handleClick(click("plain.example.test", "twitch", "?a=1", { "Sec-GPC": "1" }), env(db)));
    pin("click opted out (GPC), ANON_COUNTS=on, later", b.cost, { queries: 1, statements: 3, rows_read: 2, rows_written: 3 });
  });
});

describe("beacon mint with proof of work", () => {
  const host = "links.example.test";
  const now = 1800000000;
  const base: MintEnv = {
    DB, SITES: JSON.stringify({ links: { hosts: [host], mode: "beacon", pages: ["home"] } }),
    BEACON_MODE: "observe", BEACON_BOT_CHECK: "pow", BEACON_HMAC_KEY: "k".repeat(32),
    BEACON_POW_HMAC_KEY: "p".repeat(32), VIEW_HASH_SECRET: btoa("s".repeat(32)),
    MINT_LIMITER: { limit: async () => ({ success: true }) },
  };
  async function solved() {
    const token = await issueChallenge(base, "links", host, now);
    expect(token).not.toBeNull();
    for (let i = 0; i < 200000; i++) {
      const hash = new Uint8Array(await crypto.subtle.digest("SHA-256", proofEncoding(token!, String(i))));
      if (hash[0] === 0 && (hash[1]! & 0xf0) === 0) return { pow_challenge: token!, pow_solution: String(i) };
    }
    throw new Error("no solution");
  }
  const req = (body: string) => new Request("https://worker.example.test/e/t", {
    method: "POST", headers: { Origin: `https://${host}`, "CF-Connecting-IP": "198.51.100.7" }, body,
  });
  it("one accepted mint (verified proof, claimed once)", async () => {
    const body = JSON.stringify(await solved());
    const m = await measure(async (db) => handleMint(req(body), { ...base, DB: db }, now * 1000));
    expect(m.value.status).toBe(200);
    pin("beacon mint with proof of work, accepted", m.cost, { queries: 2, statements: 4, rows_read: 1, rows_written: 3 });
    console.log(`mint, per statement:\n${traceLines(m.cost).join("\n")}`);
    const replay = await measure(async (db) => handleMint(req(body), { ...base, DB: db }, now * 1000));
    expect(replay.value.status).toBe(204);
    pin("beacon mint with proof of work, replayed proof refused", replay.cost, { queries: 1, statements: 1, rows_read: 1, rows_written: 0 });
  });
});

describe("hourly cron (scheduled handler)", () => {
  const DAY = 86_400_000;
  function ctx() {
    const waits: Promise<unknown>[] = [];
    return { c: { waitUntil: (p: Promise<unknown>) => void waits.push(p), passThroughOnException() {} } as unknown as ExecutionContext, waits };
  }
  const cronEnv = (db: D1Database, leads: D1Database) =>
    ({ ...testEnv, AE_EVENTS: "0", DB: db, LEADS_DB: leads, SITE_HOST: "links.example.test", PAGE_IDS: JSON.stringify(["home", "support"]), LINK_IDS: JSON.stringify(["example-one"]), CLICK_LIMITER: { limit: async () => ({ success: true }) }, VIEW_HASH_SECRET: btoa("a".repeat(32)) }) as never;
  async function run() {
    const leadsCost = emptyTally();
    const m = await measure(async (db) => {
      const { c, waits } = ctx();
      await worker.scheduled({ cron: "5 * * * *" } as ScheduledController, cronEnv(db, countingDb(testEnv.LEADS_DB, leadsCost)), c);
      await Promise.all(waits);
    });
    return { analytics: m.cost, leads: leadsCost };
  }

  it("idle database, then a small seeded closed day, then the same day again", async () => {
    // Issue #1132 adds the guaranteed shared token_claim purge batch (1 query, 4 statements, 12 rows_read when empty) to each hourly run.
    const idle = await run();
    pin("cron hourly, idle database (analytics DB)", idle.analytics, { queries: 15, statements: 71, rows_read: 279, rows_written: 9 });
    // Issue #642 adds the bounded quote_requests purge batch on LEADS_DB (+1 query, +2 statements, +4 rows_read, +1 rows_written).
    pin("cron hourly, idle database (leads DB)", idle.leads, { queries: 3, statements: 6, rows_read: 12, rows_written: 2 });
    console.log(`idle cron, per statement:\n${traceLines(idle.analytics).join("\n")}`);

    // A closed day three days back: 30 views from 30 clients, 10 clicks.
    const day = T0 - 3 * DAY;
    const venv = makeEnv();
    for (let i = 1; i <= 30; i++) await handleView(beacon({ headers: { "CF-Connecting-IP": `203.0.113.${i}` } }), venv, day + i * 60_000);
    vi.setSystemTime(day + 1000);
    for (let i = 0; i < 10; i++) await handleClick(click("links.example.test", "example-one"), cronEnv(DB, testEnv.LEADS_DB));
    vi.setSystemTime(T0);
    expect((await DB.prepare("SELECT COUNT(*) AS c FROM view_events").first<{ c: number }>())!.c).toBe(30);

    const seeded = await run();
    pin("cron hourly, seeded closed day 30 views 10 clicks (analytics DB)", seeded.analytics, { queries: 18, statements: 96, rows_read: 1609, rows_written: 116 });
    pin("cron hourly, seeded closed day (leads DB)", seeded.leads, { queries: 3, statements: 6, rows_read: 12, rows_written: 2 });
    console.log(`seeded cron, per statement:\n${traceLines(seeded.analytics).join("\n")}`);
    expect((await DB.prepare("SELECT COUNT(*) AS c FROM view_daily").first<{ c: number }>())!.c).toBeGreaterThan(0);

    const next = await run();
    pin("cron hourly, next run on the already rolled day (analytics DB)", next.analytics, { queries: 15, statements: 71, rows_read: 464, rows_written: 9 });
  });
});
