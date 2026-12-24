// SPDX-License-Identifier: Apache-2.0
//
// The Durable Object counter ledger (issue #1216, docs/design/storage-architecture.md section 13.1): inert
// by default, counters only in the object, every client hash in D1, fail closed when on.
import { env } from "cloudflare:workers";
import { runInDurableObject } from "cloudflare:test";
import { describe, expect, it, vi } from "vitest";
import * as worker from "../src/index";
import { claimGateUnit, reserveAlert, reserveRoute, reserveSend } from "../src/kit/budgets";
import { handleGate, type GateDeps } from "../src/kit/gate";
import { handleInquiry } from "../src/kit/inquiry";
import { claimOnce } from "../src/kit/limits";
import { ledgerFor } from "../src/ledger";
import { ACCOUNT_OBJECT, closedLedger, doCountersMode, doLedger, withCounterLedger } from "../src/doledger";
import { KEEP_MS, RESERVATION_MS, type CounterLedgerDO } from "../src/counter_do";
import { handleViewForTest, type AcceptRow, type Admit } from "../src/view";
import { normalizeAddress } from "../src/address";
import { BEACON_TTL_SECONDS, clientHashFor, handleMint, signBeacon } from "../src/beacon";
import { issueChallenge, proofEncoding, verifyProofClaims } from "../src/pow";
import { beacon, fakeLimiter, IP4, makeEnv, SITE } from "./views/helpers";

interface TestEnv {
  LEADS_DB: D1Database;
  KIT: KVNamespace;
  DB: D1Database;
  COUNTER_DO: DurableObjectNamespace;
}
const e = env as unknown as TestEnv;
const HOUR_MS = 3_600_000;
const SENT = "5e17e15e17e15"; // present in every sentinel value below, never in a legitimate counter field

/** A distinct UTC day per test (the account object is shared inside this file), at 10:30. */
function nowFor(i: number): number {
  return Date.UTC(2031, 0, 1 + i, 10, 30);
}
const dayOf = (now: number): string => new Date(now).toISOString().slice(0, 10);

function viewRow(site: string, now: number): AcceptRow {
  return {
    ts: now - (now % HOUR_MS), site, page: "home", kind: "d", src: "",
    geo: { country: "US", region: "", city: "" }, city: "",
    d: { cls: "h", reason: "none", browser: "chrome", bmajor: 100, os: "linux", device: "desktop", lang: "en" },
    vp: "m",
  };
}

function admit(siteLimit: number, over: Partial<Admit> = {}): Admit {
  return { cls: "pv", capTag: "", siteLimit, accountLimit: 1000, clientCap: 50, lane: null, claim: null, ...over };
}

const hex16 = (n: number): string => n.toString(16).padStart(16, "0");
const identity = (n: number) => ({ cap: hex16(n), capAll: hex16(n + 1000), uv: hex16(n + 2000) });
const LIM = { share: 1000, general: 800, reserved: 200, hourSlice: 83, unverified: 150 };

async function num(sql: string, ...args: (string | number)[]): Promise<number | null> {
  const row = await e.DB.prepare(sql).bind(...args).first<{ n: number }>();
  return row === null ? null : row.n;
}

async function rpc(object: string, body: unknown): Promise<{ status: number; json: Record<string, unknown> }> {
  const stub = e.COUNTER_DO.get(e.COUNTER_DO.idFromName(object));
  const res = await stub.fetch("https://counters.invalid/op", { method: "POST", body: JSON.stringify(body) });
  return { status: res.status, json: (await res.json()) as Record<string, unknown> };
}

function inside<R>(object: string, fn: (inst: CounterLedgerDO, state: DurableObjectState) => R | Promise<R>): Promise<R> {
  const stub = e.COUNTER_DO.get(e.COUNTER_DO.idFromName(object));
  return runInDurableObject(stub as never, fn as never) as Promise<R>;
}

function total(object: string, cell: string) {
  return inside(object, (_, s) => s.storage.sql.exec("SELECT COALESCE(SUM(total), 0) AS n FROM cell WHERE cell = ?", cell).one().n);
}

async function flush(...objects: string[]): Promise<void> {
  for (const o of objects) expect((await rpc(o, { op: "flush" })).json.ok).toBe(true);
}

function storedRows(state: DurableObjectState): string {
  const cells = state.storage.sql.exec("SELECT * FROM cell").toArray();
  const meta = state.storage.sql.exec("SELECT * FROM meta").toArray();
  const reservations = state.storage.sql.exec("SELECT * FROM reservations").toArray();
  return JSON.stringify([cells, meta, reservations]);
}

/** A namespace that records every object name and request body that goes through it. */
function recording(ns: DurableObjectNamespace): { ns: DurableObjectNamespace; seen: string[] } {
  const seen: string[] = [];
  const wrapped = {
    idFromName: (name: string) => {
      seen.push(`name:${name}`);
      return ns.idFromName(name);
    },
    get: (id: DurableObjectId) => {
      const stub = ns.get(id);
      return {
        fetch: (input: string, init?: RequestInit) => {
          seen.push(`url:${input}`);
          seen.push(JSON.stringify(init));
          if (typeof init?.body !== "string") throw new Error("expected JSON counter request");
          seen.push(init.body);
          return stub.fetch(input, init);
        },
      };
    },
  };
  return { ns: wrapped as unknown as DurableObjectNamespace, seen };
}

const failingDb = {
  prepare: (q: string) => e.DB.prepare(q),
  batch: async () => {
    throw new Error("d1 down");
  },
} as unknown as D1Database;

function brokenNamespace(fetchImpl: () => Promise<Response>): { ns: DurableObjectNamespace; calls: { n: number } } {
  const calls = { n: 0 };
  const ns = {
    idFromName: () => ({}),
    get: () => ({
      fetch: () => {
        calls.n++;
        return fetchImpl();
      },
    }),
  };
  return { ns: ns as unknown as DurableObjectNamespace, calls };
}

describe("DO_COUNTERS switch", () => {
  it("is off for unset, empty, 0 and false, on for 1 and true, invalid otherwise", () => {
    for (const v of [undefined, "", "0", "false", "FALSE"]) expect(doCountersMode(v)).toBe("off");
    for (const v of ["1", "true", "TRUE"]) expect(doCountersMode(v)).toBe("on");
    for (const v of ["yes", "on", "2", " 1", "0 ", "no", 1, null]) expect(doCountersMode(v)).toBe("invalid");
  });

  it("exports the object class from the Worker entry", () => {
    expect(typeof worker.CounterLedgerDO).toBe("function");
  });
});

describe("DO_COUNTERS off keeps the D1 ledger unchanged", () => {
  it("hands the handlers the same env and counts in D1 at once", async () => {
    const now = nowFor(1);
    for (const v of [undefined, "", "0", "false"]) {
      const base = { DB: e.DB, DO_COUNTERS: v, COUNTER_DO: e.COUNTER_DO };
      expect(withCounterLedger(base)).toBe(base);
      expect((base as { ledger?: unknown }).ledger).toBeUndefined();
    }
    const site = "offsite";
    const ledger = ledgerFor(e.DB, withCounterLedger({ DB: e.DB, DO_COUNTERS: "0", COUNTER_DO: e.COUNTER_DO } as { DB: D1Database; DO_COUNTERS: string; COUNTER_DO: DurableObjectNamespace; ledger?: never }).ledger);
    expect(await ledger.admitView({ id: identity(1), row: viewRow(site, now), bot: false, admit: admit(5), now })).toBe(true);
    expect(await num("SELECT n FROM view_budget WHERE site = ?1 AND day = ?2", site, dayOf(now))).toBe(1);
    expect(await num("SELECT n FROM view_budget_all WHERE day = ?1 AND hour = 10 AND cls = 'pv'", dayOf(now))).toBe(1);
    expect(await inside(site, (_i, s) => s.storage.sql.exec("SELECT COUNT(*) AS n FROM cell").one().n)).toBe(0);
  });
});

describe("DO_COUNTERS on routes counters to the object", () => {
  it.each(["1", "true"])("routes kit and mint reservations through the selected ledger for %s", async (flag) => {
    const now = nowFor(flag === "1" ? 15 : 16);
    const day = dayOf(now);
    const hour = `${day}T10`;
    const rec = recording(e.COUNTER_DO);
    const wired = withCounterLedger({ DB: e.DB, DO_COUNTERS: flag, COUNTER_DO: rec.ns });
    expect(await reserveRoute(wired, "view", now)).toBe(true);
    expect(await claimGateUnit(wired, `ts-${SENT}${"a".repeat(27)}`, day, now)).toBe("ok");
    expect(await claimOnce(e.DB, "mint", now / 1000, "mintpow", hour, 5, "pw-", undefined, wired.ledger)).toBe(true);
    expect(rec.seen.join(" ")).not.toContain(SENT);
    expect(await num("SELECT COUNT(*) AS n FROM budget_use WHERE period = ?1", hour)).toBe(0);
    await flush(ACCOUNT_OBJECT);
    expect(await num("SELECT COUNT(*) AS n FROM budget_use WHERE period = ?1", hour)).toBe(3);
  });

  it("refuses a repeated verified view before contacting either counter", async () => {
    const now = nowFor(17);
    const day = dayOf(now);
    const site = "replay1";
    const rec = recording(e.COUNTER_DO);
    const claim = { key: `jt-${"a2".repeat(20)}`, day: dayOf(now - 86_400_000) };
    const go = (n: number, db = e.DB) => doLedger(db, rec.ns).admitView({
      id: identity(n), row: viewRow(site, now), bot: false,
      admit: admit(5, { capTag: "v", cls: "pvv", claim, lane: "v" }), now,
    });
    expect(await go(1)).toBe(true);
    expect(rec.seen.length).toBeGreaterThan(0);
    rec.seen.length = 0;
    expect(await go(2)).toBe(false);
    expect(await go(3, failingDb)).toBe(false);
    expect(rec.seen).toEqual([]);
    expect(await total(site, `vb|${site}|${day}|10|pvv`)).toBe(1);
    expect(await total(ACCOUNT_OBJECT, `va|${day}|10|pvv`)).toBe(1);
    await flush(site, ACCOUNT_OBJECT);
    expect(await num("SELECT COUNT(*) AS n FROM view_events WHERE site = ?1", site)).toBe(1);
    expect(await num("SELECT n FROM view_budget WHERE site = ?1", site)).toBe(1);
    expect(await num("SELECT n FROM view_budget_all WHERE day = ?1", day)).toBe(1);
  });

  it("refunds both losing reservations when two first uses pass the pre-check", async () => {
    const now = nowFor(49);
    const day = dayOf(now);
    const site = "viewrace";
    const claim = { key: `jt-${"ab".repeat(20)}`, day };
    // Hold the first batch until both callers have reserved their counters.
    let release!: () => void;
    const ready = new Promise<void>((resolve) => { release = resolve; });
    let batches = 0;
    const db = {
      prepare: (sql: string) => e.DB.prepare(sql),
      async batch(statements: D1PreparedStatement[]) {
        if (++batches === 2) release();
        await ready;
        return e.DB.batch(statements);
      },
    } as D1Database;
    const ledger = doLedger(db, e.COUNTER_DO);
    const go = (n: number) => ledger.admitView({
      id: identity(n), row: viewRow(site, now), bot: false, now,
      admit: admit(5, { capTag: "v", cls: "pvv", claim, lane: "v" }),
    });
    expect((await Promise.all([go(1), go(2)])).sort()).toEqual([false, true]);
    expect(batches).toBe(2);
    expect(await num("SELECT COUNT(*) AS n FROM view_events WHERE site = ?1", site)).toBe(1);
    expect(await total(site, `vb|${site}|${day}|10|pvv`)).toBe(1);
    expect(await total(ACCOUNT_OBJECT, `va|${day}|10|pvv`)).toBe(1);
  });

  it("rejects a used proof before reserving either mint counter", async () => {
    const day = dayOf(nowFor(50));
    const hour = day + "T10";
    const rec = recording(e.COUNTER_DO);
    const ledger = doLedger(e.DB, rec.ns);
    const mint = () => ledger.claimMint({ claimKey: `pw-${"cd".repeat(20)}`, day, hour,
      budgetKey: "mintpow", cap: 5, site: { key: "mp-replay", cap: 5 } });
    expect(await mint()).toBe(true);
    rec.seen.length = 0;
    expect(await mint()).toBe(false);
    expect(rec.seen).toEqual([]);
    expect(await total(ACCOUNT_OBJECT, `bu|mintpow|${hour}`)).toBe(1);
    expect(await total("replay", `ms|replay|${day}|10`)).toBe(1);
  });

  it("drops a verified view replay without an unverified fallback or counter calls", async () => {
    const now = nowFor(51);
    const iat = now / 1000 - 5;
    const key = "k".repeat(32);
    const token = await signBeacon(key, { sid: "links", ch: (await clientHashFor(key, normalizeAddress(IP4)))!,
      iat, exp: iat + BEACON_TTL_SECONDS });
    const rec = recording(e.COUNTER_DO);
    const wired = withCounterLedger({ ...makeEnv(), DO_COUNTERS: "1", COUNTER_DO: rec.ns,
      BEACON_MODE: "enforce", BEACON_HMAC_KEY: key, BEACON_BOT_CHECK: "pow", BEACON_POW_HMAC_KEY: "p".repeat(32) });
    const send = () => handleViewForTest(beacon({ path: `/e/v/home?t=${encodeURIComponent(token)}` }), wired, now, 1000, { enforce: true });
    await send();
    expect(rec.seen.length).toBeGreaterThan(0);
    rec.seen.length = 0;
    await send();
    expect(rec.seen).toEqual([]);
    expect(await num("SELECT n FROM view_lane WHERE site = 'links' AND day = ?1 AND lane = 'v'", dayOf(now))).toBe(1);
    expect(await num("SELECT n FROM view_lane WHERE site = 'links' AND day = ?1 AND lane = 'u'", dayOf(now))).toBeNull();
  });

  it("drops a repeated proof in both mode before Turnstile or counter calls", async () => {
    const now = nowFor(52);
    const rec = recording(e.COUNTER_DO);
    const wired = withCounterLedger({ DB: e.DB, DO_COUNTERS: "1", COUNTER_DO: rec.ns,
      SITES: JSON.stringify({ links: { hosts: [SITE], mode: "beacon", pages: ["home"] } }),
      BEACON_MODE: "observe", BEACON_BOT_CHECK: "both", BEACON_HMAC_KEY: "k".repeat(32),
      BEACON_POW_HMAC_KEY: "p".repeat(32), TURNSTILE_BEACON_SECRET: "secret",
      VIEW_HASH_SECRET: btoa("s".repeat(32)), MINT_LIMITER: fakeLimiter() });
    const challenge = await issueChallenge(wired, "links", SITE, now / 1000);
    expect(challenge).not.toBeNull();
    // Use the same 12-bit proof fixture as the beacon mint tests.
    let solution = "";
    for (let i = 0; i < 100_000 && !solution; i++) {
      const hash = new Uint8Array(await crypto.subtle.digest("SHA-256", proofEncoding(challenge!, String(i))));
      if (hash[0] === 0 && (hash[1]! & 0xf0) === 0) solution = String(i);
    }
    expect(solution).not.toBe("");
    const deps = {
      verifyProof: vi.fn(verifyProofClaims),
      verifyTurnstile: vi.fn(async () => true),
    };
    const send = () => handleMint(new Request("https://worker.example.test/e/t", {
      method: "POST", headers: { Origin: `https://${SITE}`, "CF-Connecting-IP": IP4 },
      body: JSON.stringify({ pow_challenge: challenge, pow_solution: solution, cf_turnstile_response: "proof" }),
    }), wired, now, deps);
    expect((await send()).status).toBe(200);
    expect(rec.seen.length).toBeGreaterThan(0);
    rec.seen.length = 0;
    expect((await send()).status).toBe(204);
    expect(deps.verifyProof).toHaveBeenCalledTimes(2);
    expect(deps.verifyTurnstile).toHaveBeenCalledOnce();
    expect(rec.seen).toEqual([]);
  }, 30_000);

  it("enforces the site budget in the object and flushes additive upserts to D1", async () => {
    const now = nowFor(2);
    const site = "route1";
    const ledger = doLedger(e.DB, e.COUNTER_DO);
    const go = (n: number) => ledger.admitView({ id: identity(n), row: viewRow(site, now), bot: false, admit: admit(2), now });
    expect(await go(1)).toBe(true);
    expect(await go(2)).toBe(true);
    expect(await go(3)).toBe(false); // site budget 2 is spent
    expect(await num("SELECT COUNT(*) AS n FROM view_events WHERE site = ?1", site)).toBe(2);
    // The budget counters are not in D1 yet; the per-client caps are.
    expect(await num("SELECT COUNT(*) AS n FROM view_budget WHERE site = ?1", site)).toBe(0);
    expect(await num("SELECT COUNT(*) AS n FROM view_cap WHERE site = ?1", site)).toBe(2);
    await flush(site, ACCOUNT_OBJECT);
    expect(await num("SELECT n FROM view_budget WHERE site = ?1 AND day = ?2 AND hour = 10 AND cls = 'pv'", site, dayOf(now))).toBe(2);
    expect(await num("SELECT n FROM view_budget_all WHERE day = ?1 AND hour = 10 AND cls = 'pv'", dayOf(now))).toBe(2);
  });

  it("enforces the account budget across sites and refunds the site charge", async () => {
    const now = nowFor(3);
    const ledger = doLedger(e.DB, e.COUNTER_DO);
    const go = (site: string, n: number) => ledger.admitView({ id: identity(n), row: viewRow(site, now), bot: false, admit: admit(10, { accountLimit: 2, clientCap: 5 }), now });
    expect(await go("acct1", 1)).toBe(true);
    expect(await go("acct2", 2)).toBe(true);
    expect(await go("acct1", 3)).toBe(false); // the account ceiling of 2 is spent
    await flush("acct1", "acct2", ACCOUNT_OBJECT);
    // The refused view's site charge was given back, so acct1 holds exactly its one accepted view.
    expect(await num("SELECT n FROM view_budget WHERE site = 'acct1' AND day = ?1", dayOf(now))).toBe(1);
    expect(await num("SELECT n FROM view_budget_all WHERE day = ?1 AND hour = 10 AND cls = 'pv'", dayOf(now))).toBe(2);
  });

  it("refunds the counters when the per-client cap in D1 refuses", async () => {
    const now = nowFor(4);
    const site = "cap1";
    const ledger = doLedger(e.DB, e.COUNTER_DO);
    const go = () => ledger.admitView({ id: identity(7), row: viewRow(site, now), bot: false, admit: admit(10, { clientCap: 1 }), now });
    expect(await go()).toBe(true);
    expect(await go()).toBe(false); // same client, cap 1
    await flush(site, ACCOUNT_OBJECT);
    expect(await num("SELECT n FROM view_budget WHERE site = ?1 AND day = ?2", site, dayOf(now))).toBe(1);
  });

  it("applies the click ceilings: first-click reserve, hour slice and drop cap", async () => {
    const now = nowFor(5);
    const day = dayOf(now);
    const site = "click1";
    const ledger = doLedger(e.DB, e.COUNTER_DO);
    const click = (marker: string | null) =>
      ledger.admitClick({ site, day, cost: 10, marker, hourSlot: "10", laneSlot: "u", lim: LIM, laneCap: LIM.general });
    let admitted = 0;
    while (admitted < 9 && await click("home")) admitted++;
    expect(admitted).toBe(8); // 80 charged; the ninth would pass the hour slice of 83
    expect(await click("away")).toBe(true); // a link's first click ignores the hour slice
    for (let i = 0; i < 3; i++) await ledger.clickDrop(site, day, 2);
    await flush(site);
    expect(await num("SELECT n FROM click_ceiling WHERE site = ?1 AND day = ?2 AND kind = 'day' AND slot = ''", site, day)).toBe(90);
    expect(await num("SELECT n FROM click_ceiling WHERE site = ?1 AND day = ?2 AND kind = 'hour' AND slot = '10'", site, day)).toBe(90);
    expect(await num("SELECT n FROM click_ceiling WHERE site = ?1 AND day = ?2 AND kind = 'first' AND slot = 'away'", site, day)).toBe(1);
    expect(await num("SELECT n FROM click_ceiling WHERE site = ?1 AND day = ?2 AND kind = 'drop'", site, day)).toBe(2);
  });

  it("keeps the click claim in D1 and refuses a used claim", async () => {
    const now = nowFor(6);
    const day = dayOf(now);
    const site = "click2";
    const ledger = doLedger(e.DB, e.COUNTER_DO);
    const claimKey = `jt-${"ab".repeat(20)}`;
    const input = { site, day, cost: 10, marker: "home", hourSlot: "10", laneSlot: "v" as const, lim: LIM, laneCap: LIM.general, claim: { claimKey, day } };
    expect(await ledger.admitClick(input)).toBe(true);
    expect(await num("SELECT COUNT(*) AS n FROM token_claim WHERE day = ?1 AND id = ?2", day, "ab".repeat(20))).toBe(1);
    expect(await ledger.admitClick(input)).toBe(false); // replay: refused before any counter is charged
    await flush(site);
    expect(await num("SELECT n FROM click_ceiling WHERE site = ?1 AND day = ?2 AND kind = 'day'", site, day)).toBe(10);
  });

  it("keeps B's reference when A loses the D1 claim after B wins", async () => {
    const site = "race2";
    const day = dayOf(nowFor(25));
    const input = { site, day, cost: 10, marker: "home", hourSlot: "10", laneSlot: "v" as const, lim: LIM, laneCap: 20 };
    const claim = { claimKey: `jt-${"ce".repeat(20)}`, day };
    const ledger = doLedger(e.DB, e.COUNTER_DO);
    const racingDb = {
      prepare: (sql: string) => sql.startsWith("SELECT") ? e.DB.prepare(sql) : {
        bind: (...args: string[]) => ({
          async run() {
            expect(await ledger.admitClick({ ...input, claim })).toBe(true);
            return e.DB.prepare(sql).bind(...args).run();
          },
        }),
      },
    } as unknown as D1Database;
    expect(await doLedger(racingDb, e.COUNTER_DO).admitClick({ ...input, claim })).toBe(false);
    expect(await ledger.admitClick({ ...input, laneCap: 10 })).toBe(false);
    await flush(site);
    expect(await num("SELECT n FROM click_ceiling WHERE site = ?1 AND kind = 'first'", site)).toBe(1);
  });

  it("replays clicks once and restores first eligibility only after both rollbacks", async () => {
    const site = "race3";
    const a = { op: "click", site, day: dayOf(nowFor(26)), rid: crypto.randomUUID(), cost: 10, marker: "home",
      hourSlot: "10", laneSlot: "v", hourSlice: 20, laneCap: 20, share: 100, general: 80 };
    const b = { ...a, rid: crypto.randomUUID() };
    const c = { ...a, rid: crypto.randomUUID(), laneCap: 0 };
    expect((await rpc(site, a)).json).toEqual({ ok: true, markedFirst: true });
    expect((await rpc(site, b)).json).toEqual({ ok: true, markedFirst: false });
    expect((await rpc(site, a)).json).toEqual({ ok: true, markedFirst: true });
    expect((await rpc(site, { op: "rollback", rid: a.rid })).json.ok).toBe(true);
    expect((await rpc(site, a)).json.ok).toBe(false);
    expect((await rpc(site, c)).json.ok).toBe(false);
    expect((await rpc(site, { op: "rollback", rid: b.rid })).json.ok).toBe(true);
    expect(await inside(site, (_, s) => s.storage.sql.exec("SELECT SUM(total) AS n FROM cell").one().n)).toBe(0);
    expect((await rpc(site, c)).json).toEqual({ ok: true, markedFirst: true });
  });

  it("refunds one marker reference for each click that lost the claim race", async () => {
    const day = dayOf(nowFor(45));
    const site = "race1";
    const input = { site, day, cost: 10, marker: "home", hourSlot: "10", laneSlot: "v" as const, lim: LIM, laneCap: 0 };
    const ledger = doLedger(e.DB, e.COUNTER_DO);
    const racingDb = {
      prepare: (sql: string) => sql.startsWith("SELECT") ? e.DB.prepare(sql) : {
        bind: (...args: string[]) => ({
          async run() {
            const insert = e.DB.prepare(sql).bind(...args);
            expect((await insert.run()).meta.changes).toBe(1); // competing writer wins
            return insert.run();
          },
        }),
      },
    } as unknown as D1Database;
    const race = doLedger(racingDb, e.COUNTER_DO);
    const claim = (id: string) => ({ claimKey: `jt-${id.repeat(20)}`, day });
    expect(await race.admitClick({ ...input, claim: claim("a1") })).toBe(false);
    expect(await ledger.admitClick({ ...input, claim: claim("a2") })).toBe(true); // only a first click bypasses laneCap
    expect(await race.admitClick({ ...input, laneCap: LIM.general, claim: claim("a3") })).toBe(false);
    expect(await num("SELECT COUNT(*) AS n FROM token_claim WHERE day = ?1", day)).toBe(3);
    expect(await ledger.admitClick(input)).toBe(false);
    await flush(site);
    expect(await num("SELECT n FROM click_ceiling WHERE site = ?1 AND kind = 'day'", site)).toBe(10);
    expect(await num("SELECT n FROM click_ceiling WHERE site = ?1 AND kind = 'first'", site)).toBe(1);
  });

  it.each(["absent", "present", "unreadable"])("reconciles a thrown claim insert when the row is %s", async (outcome) => {
    const day = dayOf(nowFor(32 + ["absent", "present", "unreadable"].indexOf(outcome)));
    const hour = day + "T10";
    const site = "claim-" + outcome;
    const error = new Error("claim response lost");
    let inserting = false;
    const db = {
      prepare: (sql: string) => ({
        bind: (...args: string[]) => ({
          async first() {
            if (inserting && outcome === "unreadable") throw new Error("read failed");
            return e.DB.prepare(sql).bind(...args).first();
          },
          async run() {
            inserting = true;
            if (outcome === "present") await e.DB.prepare(sql).bind(...args).run();
            throw error;
          },
        }),
      }),
    } as unknown as D1Database;
    const ledger = doLedger(db, e.COUNTER_DO);
    const key = "af".repeat(20);
    // Each operation starts with readable storage. Only reconciliation can lose its read.
    await expect(ledger.admitClick({ site, day, cost: 10, marker: "home", hourSlot: "10", laneSlot: "v",
      lim: LIM, laneCap: 10, claim: { claimKey: "jt-" + key, day } })).rejects.toBe(error);
    inserting = false;
    await expect(ledger.claimGate("ts-" + key, day, hour, 1)).rejects.toBe(error);
    inserting = false;
    await expect(ledger.claimMint({ claimKey: "pw-" + key, day, hour, budgetKey: "mintpow", cap: 1,
      site: { key: "mp-" + site, cap: 1 } })).rejects.toBe(error);
    const kept = outcome === "absent" ? 0 : 1;
    expect(await total(ACCOUNT_OBJECT, "bu|route-gate|" + hour)).toBe(kept);
    expect(await total(ACCOUNT_OBJECT, "bu|mintpow|" + hour)).toBe(kept);
    expect(await total(site, `ms|${site}|${day}|10`)).toBe(kept);
    expect(await total(site, `cc|${site}|${day}|day|`)).toBe(10 * kept);
    expect(await total(site, `cc|${site}|${day}|first|home`)).toBe(kept);
  });

  it("rolls back a lost gate claim once and preserves the winning unit", async () => {
    const now = nowFor(31);
    const day = dayOf(now);
    const hour = day + "T10";
    const key = "ts-" + "ab".repeat(20);
    const ledger = doLedger(e.DB, e.COUNTER_DO);
    expect(await ledger.claimGate(key, day, hour, 2)).toEqual({ reserved: true, claimed: true });
    const db = { prepare: () => ({ bind: () => ({ first: async () => null }) }) } as unknown as D1Database;
    expect(await claimGateUnit({ DB: db, ledger }, key, day, now)).toBe("replay");
    await flush(ACCOUNT_OBJECT);
    expect(await num("SELECT n FROM budget_use WHERE key = 'route-gate' AND period = ?1", hour)).toBe(1);
  });

  it("serves the budget, gate and mint operations", async () => {
    const day = dayOf(nowFor(7));
    const ledger = doLedger(e.DB, e.COUNTER_DO);
    expect([await ledger.reserveBudget("gate-t", day, 2), await ledger.reserveBudget("gate-t", day, 2), await ledger.reserveBudget("gate-t", day, 2)]).toEqual([true, true, false]);
    await ledger.refundBudget("gate-t", day);
    expect(await ledger.reserveBudget("gate-t", day, 2)).toBe(true);
    expect(await ledger.reserveBudget("gate-zero", day, 0)).toBe(false);
    const hour = `${day}T10`;
    expect(await ledger.claimGate(`jt-${"c1".repeat(20)}`, day, hour, 1)).toEqual({ reserved: true, claimed: true });
    expect(await ledger.claimGate(`jt-${"c2".repeat(20)}`, day, hour, 1)).toEqual({ reserved: false, claimed: false });
    const mint = (id: string, budgetKey: string, site?: { key: string; cap: number }) =>
      ledger.claimMint({ claimKey: `pw-${id.repeat(20)}`, day, budgetKey, hour, cap: 5, ...(site === undefined ? {} : { site }) });
    expect(await mint("d1", "mintpow-t", { key: "mp-mintsite1", cap: 1 })).toBe(true);
    expect(await mint("d2", "mintpow-t", { key: "mp-mintsite1", cap: 1 })).toBe(false); // site cap
    expect(await mint("d3", "mintpow-r")).toBe(true);
    expect(await mint("d3", "mintpow-r")).toBe(false); // replay leaves the budget unchanged
    await flush("mintsite1", ACCOUNT_OBJECT);
    expect(await num("SELECT n FROM budget_use WHERE key = 'mintpow-t' AND period = ?1", hour)).toBe(1);
    expect(await num("SELECT n FROM budget_use WHERE key = 'mintpow-r' AND period = ?1", hour)).toBe(1);
    expect(await num("SELECT n FROM mint_site_hour WHERE site = 'mintsite1' AND day = ?1 AND hour = 10", day)).toBe(1);
    expect(await num("SELECT n FROM budget_use WHERE key = 'gate-t' AND period = ?1", day)).toBe(2);
    // A release after the flush brings the D1 row down to zero (a negative delta lowers an existing row only).
    await ledger.releaseBudget("gate-t", day);
    await flush(ACCOUNT_OBJECT);
    expect(await num("SELECT n FROM budget_use WHERE key = 'gate-t' AND period = ?1", day)).toBe(0);
  });
});

describe("gate and inquiry daily budgets", () => {
  it.each(["missing", "down", "working"] as const)("uses the selected ledger when COUNTER_DO is %s", async (mode) => {
    const nowMs = nowFor(mode === "missing" ? 46 : mode === "down" ? 47 : 48);
    const day = dayOf(nowMs);
    const host = "links.example.test";
    const limiter = { limit: async () => ({ success: true }) };
    const rec = recording(e.COUNTER_DO);
    const down = brokenNamespace(async () => new Response(null, { status: 503 }));
    const wired = withCounterLedger({
      DB: e.DB, KIT: e.KIT, LEADS_DB: e.LEADS_DB, SITE_HOST: host, DO_COUNTERS: "1",
      COUNTER_DO: mode === "working" ? rec.ns : mode === "down" ? down.ns : undefined,
      GATE_LIMITER: limiter, GATE_CHECK_LIMITER: limiter, INQUIRY_LIMITER: limiter,
      VIEW_HASH_SECRET: btoa("s".repeat(40)), TOKEN_HMAC_KEY: "k".repeat(40), TURNSTILE_SECRET: "test",
      MAX_LEADS: "1", DAILY_ALERT_BUDGET: "1",
    });
    if (mode === "working") {
      // Fill the storage cap so the gate must refund its reservation and send a health alert.
      await e.LEADS_DB.prepare("INSERT INTO leads (id, email, created_ts, last_seen_ts, source) VALUES (?, ?, 1, 1, 'gate')")
        .bind("e".repeat(32), "existing@example.com").run();
    } else {
      // Allow only the preceding hourly claim so the unavailable daily budgets are actually reached.
      wired.ledger = { ...wired.ledger!, claimGate: doLedger(e.DB, e.COUNTER_DO).claimGate };
    }
    const pending: Promise<unknown>[] = [];
    const events: string[] = [];
    const notify: NonNullable<GateDeps["notify"]> = async (_, event) => {
      events.push(event.kind);
      // Failed health delivery must release its daily reservation.
      return event.kind === "analytics_health" ? [] : [{ channel: "discord", ok: true }];
    };
    const headers = {
      origin: "https://" + host, "content-type": "application/x-www-form-urlencoded",
      "cf-connecting-ip": "203.0.113.9", "user-agent": "Mozilla/5.0 Firefox/130.0",
    };
    const gate = await handleGate(new Request(headers.origin + "/k/gate", {
      method: "POST", headers, body: "email=new@example.com&cf-turnstile-response=ok" + day,
    }), wired, {
      nowMs, notify, ctx: { waitUntil: (p) => pending.push(p) },
      fetchFn: async () => Response.json({ success: true, hostname: host, action: "gate", challenge_ts: new Date(nowMs).toISOString() }),
    });
    await Promise.all(pending);
    expect(gate.headers.get("location")).toBe("/k/view");
    expect(await e.LEADS_DB.prepare("SELECT 1 FROM leads WHERE email = 'new@example.com'").first()).toBeNull();
    const cookie = gate.headers.get("set-cookie")!.split(";")[0];
    const inquiry = await handleInquiry(new Request(headers.origin + "/k/inquiry", {
      method: "POST", headers: { ...headers, cookie }, body: "name=Pat&details=Hello",
    }), wired, { nowMs, notify });
    expect(await num("SELECT COUNT(*) AS n FROM budget_use WHERE period = ?1", day)).toBe(0);
    if (mode !== "working") {
      expect(events).toEqual(["kit_unlocked"]);
      expect(inquiry.status).toBe(503);
      expect(inquiry.headers.get("retry-after")).toBe("3600");
      return;
    }
    expect(inquiry.headers.get("location")).toBe("/k/inquiry/sent");
    expect(events).toEqual(["kit_unlocked", "analytics_health", "inquiry_received"]);
    const ops = rec.seen.filter((s) => s.startsWith('{"op":'));
    for (const [op, key] of [["charge", "newlead"], ["refund", "newlead"], ["charge", "leadcap-alert"],
      ["release", "leadcap-alert"], ["charge", "inquiry"]]) {
      expect(ops.some((s) => s.includes(`"op":"${op}"`) && s.includes(`bu|${key}|${day}`))).toBe(true);
    }
    expect(await total(ACCOUNT_OBJECT, `bu|inquiry|${day}`)).toBe(1);
  });
});

describe("coalescing and the hourly flush", () => {
  it("schedules cleanup after flushing and prunes idle cells without more traffic", async () => {
    const site = "idle1";
    const now = nowFor(17);
    let t = now;
    await inside(site, (inst) => {
      inst.clock = () => t;
    });
    await doLedger(e.DB, e.COUNTER_DO).clickDrop(site, dayOf(now), 1);
    t += HOUR_MS;
    await inside(site, (inst) => inst.alarm());
    expect(await inside(site, (_i, s) => s.storage.getAlarm())).toBe(now + KEEP_MS);
    t = now + KEEP_MS;
    await inside(site, (inst) => inst.alarm());
    expect(await inside(site, (_i, s) => s.storage.sql.exec("SELECT * FROM cell").toArray())).toEqual([]);
  });

  it("persists reservations immediately, coalesces bumps and flushes hourly", async () => {
    const now = nowFor(8);
    const site = "alarm1";
    let t = now;
    await inside(site, (inst) => {
      inst.clock = () => t;
    });
    const ledger = doLedger(e.DB, e.COUNTER_DO);
    expect(await ledger.admitView({ id: identity(1), row: viewRow(site, now), bot: false, admit: admit(5), now })).toBe(true);
    const rows = (): Promise<number> => inside(site, (_i, s) => s.storage.sql.exec("SELECT COUNT(*) AS n FROM cell").one().n as number);
    await ledger.clickDrop(site, dayOf(now), 1);
    expect(await rows()).toBe(1); // only the reserved view
    t = now + 61_000;
    await inside(site, (inst) => inst.alarm());
    expect(await rows()).toBe(2); // coalesced to object storage
    expect(await num("SELECT COUNT(*) AS n FROM view_budget WHERE site = ?1", site)).toBe(0); // not due to D1 yet
    t = now + HOUR_MS + 120_000;
    await inside(site, (inst) => inst.alarm());
    expect(await num("SELECT n FROM view_budget WHERE site = ?1 AND day = ?2", site, dayOf(now))).toBe(1);
    expect(await inside(site, (_i, s) => s.storage.sql.exec("SELECT SUM(ABS(pending)) AS n FROM cell").one().n)).toBe(0);
  });

  it("prunes expired reservations on an idle alarm while retaining the counters", async () => {
    const site = "expiry1";
    let t = nowFor(27);
    await inside(site, (inst) => { inst.clock = () => t; });
    const charge = { op: "charge", rid: crypto.randomUUID(), charges: [{ cell: `ms|${site}|${dayOf(t)}|10`, cost: 1, limit: 2 }] };
    const count = () => inside(site, (_, s) => s.storage.sql.exec("SELECT COUNT(*) AS n FROM reservations").one().n);
    expect((await rpc(site, charge)).json.ok).toBe(true);
    await flush(site);
    expect(await count()).toBe(1);
    expect(await inside(site, (_, s) => s.storage.getAlarm())).toBe(t + RESERVATION_MS);
    t += RESERVATION_MS;
    await inside(site, (inst) => inst.alarm());
    expect(await count()).toBe(0);
    expect((await rpc(site, { op: "rollback", rid: charge.rid })).json.ok).toBe(true);
    expect(await inside(site, (_, s) => s.storage.sql.exec("SELECT total FROM cell").one().total)).toBe(1);
  });

  it("blocks late charges and clicks until rollback tombstones expire", async () => {
    const site = "late1";
    let t = nowFor(35);
    const day = dayOf(t);
    await inside(site, (inst) => { inst.clock = () => t; });
    const charge = { op: "charge", rid: crypto.randomUUID(), charges: [{ cell: `ms|${site}|${day}|10`, cost: 1, limit: 2 }] };
    const click = { op: "click", rid: crypto.randomUUID(), site, day, cost: 10, marker: "home",
      hourSlot: "10", laneSlot: "v", hourSlice: 20, laneCap: 20, share: 100, general: 80 };
    for (const request of [charge, click]) {
      expect((await rpc(site, { op: "rollback", rid: request.rid })).json.ok).toBe(true);
      expect(await rpc(site, request)).toEqual({ status: 200, json: { ok: false } });
    }
    expect(await inside(site, (_, s) => s.storage.sql.exec("SELECT COUNT(*) AS n FROM cell").one().n)).toBe(0);
    expect(await inside(site, (_, s) => s.storage.getAlarm())).toBe(t + RESERVATION_MS);
    t += RESERVATION_MS;
    await inside(site, (inst) => inst.alarm());
    expect(await inside(site, (_, s) => s.storage.sql.exec("SELECT COUNT(*) AS n FROM reservations").one().n)).toBe(0);
  });

  it("tombstones missing and repeated rollbacks without refunding another reservation", async () => {
    const site = "repeat1";
    const charge = { op: "charge", rid: crypto.randomUUID(), charges: [{ cell: `ms|${site}|${dayOf(nowFor(28))}|10`, cost: 1, limit: 2 }] };
    for (const rid of [charge.rid, charge.rid, crypto.randomUUID()]) {
      expect((await rpc(site, { ...charge, rid })).json.ok).toBe(true);
    }
    for (const rid of [crypto.randomUUID(), charge.rid, charge.rid]) {
      expect((await rpc(site, { op: "rollback", rid })).json.ok).toBe(true);
    }
    expect((await rpc(site, charge)).json.ok).toBe(false);
    expect(await inside(site, (_, s) => s.storage.sql.exec("SELECT total FROM cell").one().total)).toBe(1);
  });

  it("keeps the deltas when D1 fails, retries, and never counts a delta twice", async () => {
    const now = nowFor(9);
    const site = "retry1";
    const ledger = doLedger(e.DB, e.COUNTER_DO);
    for (let n = 1; n <= 3; n++) expect(await ledger.admitView({ id: identity(n), row: viewRow(site, now), bot: false, admit: admit(9), now })).toBe(true);
    await inside(site, (inst) => {
      inst.d1 = () => failingDb;
    });
    const failed = await rpc(site, { op: "flush" });
    expect(failed.json).toEqual({ ok: false, pending: 1 });
    expect(await inside(site, (_i, s) => s.storage.sql.exec("SELECT SUM(ABS(pending)) AS n FROM cell").one().n)).toBe(3);
    expect(await num("SELECT COUNT(*) AS n FROM view_budget WHERE site = ?1", site)).toBe(0);
    await inside(site, (inst) => {
      inst.d1 = () => e.DB;
    });
    expect((await rpc(site, { op: "flush" })).json).toEqual({ ok: true, pending: 0 });
    expect(await num("SELECT n FROM view_budget WHERE site = ?1 AND day = ?2", site, dayOf(now))).toBe(3);
    expect((await rpc(site, { op: "flush" })).json).toEqual({ ok: true, pending: 0 });
    expect(await num("SELECT n FROM view_budget WHERE site = ?1 AND day = ?2", site, dayOf(now))).toBe(3);
    // A view after the flush adds only its own delta to the existing row.
    expect(await ledger.admitView({ id: identity(4), row: viewRow(site, now), bot: false, admit: admit(9), now })).toBe(true);
    await flush(site);
    expect(await num("SELECT n FROM view_budget WHERE site = ?1 AND day = ?2", site, dayOf(now))).toBe(4);
  });
});

describe("DO_COUNTERS on fails closed", () => {
  const input = (site: string, now: number) => ({ id: identity(1), row: viewRow(site, now), bot: false, admit: admit(5), now });

  it("refuses positive daily budgets without D1 writes when the binding is missing", async () => {
    const now = nowFor(36);
    const wired = withCounterLedger({ DB: e.DB, DO_COUNTERS: "1", DAILY_ALERT_BUDGET: "1", DAILY_SEND_BUDGET: "1" });
    expect(await reserveAlert(wired, now)).toBe(false);
    expect(await reserveSend(wired, now)).toBe(false);
    expect(await num("SELECT COUNT(*) AS n FROM budget_use WHERE period = ?1", dayOf(now))).toBe(0);
  });

  it.each(["refused", "lost"])("handles %s D1 batch responses for views and anonymous counts", async (outcome) => {
    const site = "batch-" + outcome;
    const now = nowFor(outcome === "lost" ? 37 : 38);
    const day = dayOf(now);
    const error = new Error("batch response lost");
    const db = {
      prepare: (sql: string) => e.DB.prepare(sql),
      async batch(stmts: D1PreparedStatement[]) {
        if (outcome === "refused") return stmts.map(() => ({ meta: { changes: 0 } }));
        await e.DB.batch(stmts);
        throw error;
      },
    } as unknown as D1Database;
    const ledger = doLedger(db, e.COUNTER_DO);
    const view = ledger.admitView(input(site, now));
    if (outcome === "lost") await expect(view).rejects.toBe(error);
    else expect(await view).toBe(false);
    const anonymous = ledger.anonymousCeilings({ site, day, bucket: site + "~10", perSiteHourlyCeiling: 1,
      shardBucket: site + "~10~0", shardCeiling: 1, week: day, kind: "view", targetId: "home" });
    if (outcome === "lost") await expect(anonymous).rejects.toBe(error);
    else expect(await anonymous).toBe(false);
    const kept = outcome === "lost" ? 1 : 0;
    expect(await total(site, `vb|${site}|${day}|10|pv`)).toBe(kept);
    expect(await total(ACCOUNT_OBJECT, `va|${day}|10|pv`)).toBe(kept);
    expect(await total(site, `ac|${site}|${day}|10`)).toBe(kept);
  });

  it("refuses everything when the binding is missing, and never falls back to D1", async () => {
    const now = nowFor(10);
    const wired = withCounterLedger({ DB: e.DB, DO_COUNTERS: "1" } as { DB: D1Database; DO_COUNTERS: string; COUNTER_DO?: DurableObjectNamespace; ledger?: never });
    const ledger = ledgerFor(e.DB, wired.ledger);
    expect(await ledger.admitView(input("nobind", now))).toBe(false);
    expect(await ledger.admitClick({ site: "nobind", day: dayOf(now), cost: 1, marker: null, hourSlot: "10", laneSlot: "u", lim: LIM, laneCap: 1 })).toBe(false);
    expect(await ledger.reserveBudget("gate-x", dayOf(now), 5)).toBe(false);
    expect(await num("SELECT COUNT(*) AS n FROM view_events WHERE site = 'nobind'")).toBe(0);
    expect(await num("SELECT COUNT(*) AS n FROM view_budget WHERE site = 'nobind'")).toBe(0);
    expect(await num("SELECT COUNT(*) AS n FROM click_ceiling WHERE site = 'nobind'")).toBe(0);
    expect(await num("SELECT COUNT(*) AS n FROM budget_use WHERE key = 'gate-x'")).toBe(0);
  });

  it.each(["1", "true", "invalid"])("closes every admission even with an injected D1 ledger for %s", async (flag) => {
    const now = nowFor(18);
    const day = dayOf(now);
    const wired = withCounterLedger({ DB: e.DB, DO_COUNTERS: flag, ledger: ledgerFor(e.DB) });
    expect(await reserveRoute(wired, "view", now)).toBe(false);
    expect(await claimGateUnit(wired, `ts-${"a3".repeat(20)}`, day, now)).toBe("budget");
    expect(await claimOnce(e.DB, "closed", now / 1000, "mintpow", `${day}T10`, 5, "pw-", undefined, wired.ledger)).toBe(false);
    expect(await wired.ledger.admitView(input("closed", now))).toBe(false);
    expect(await num("SELECT COUNT(*) AS n FROM token_claim WHERE day = ?1", day)).toBe(0);
  });

  it("refuses when the object throws or answers with an error, writing nothing to D1", async () => {
    const now = nowFor(11);
    for (const fetchImpl of [
      () => Promise.reject(new Error("object down")),
      () => Promise.resolve(new Response("{}", { status: 500 })),
      () => Promise.resolve(new Response("not json", { status: 200 })),
      () => Promise.resolve(new Response(JSON.stringify({ ok: "yes" }), { status: 200 })),
    ]) {
      const { ns, calls } = brokenNamespace(fetchImpl);
      const ledger = doLedger(e.DB, ns);
      expect(await ledger.admitView(input("broken", now))).toBe(false);
      expect(calls.n).toBeGreaterThan(0);
      expect(await ledger.admitClick({ site: "broken", day: dayOf(now), cost: 1, marker: null, hourSlot: "10", laneSlot: "u", lim: LIM, laneCap: 1 })).toBe(false);
      expect(await ledger.anonymousCeilings({
        bucket: "broken~10", day: dayOf(now), perSiteHourlyCeiling: 5, shardBucket: "broken~10~0",
        shardCeiling: 2, site: "broken", week: dayOf(now), kind: "view", targetId: "home",
      })).toBe(false);
      expect(await ledger.claimMint({ claimKey: `pw-${"a4".repeat(20)}`, day: dayOf(now), budgetKey: "mintpow", hour: `${dayOf(now)}T10`, cap: 5 })).toBe(false);
      expect(await ledger.reserveBudget("gate-y", dayOf(now), 5)).toBe(false);
      expect(await ledger.claimGate(`jt-${"e1".repeat(20)}`, dayOf(now), `${dayOf(now)}T10`, 5)).toEqual({ reserved: false, claimed: false });
    }
    expect(await num("SELECT COUNT(*) AS n FROM view_events WHERE site = 'broken'")).toBe(0);
    expect(await num("SELECT COUNT(*) AS n FROM view_cap WHERE site = 'broken'")).toBe(0);
    expect(await num("SELECT COUNT(*) AS n FROM token_claim WHERE id = ?1", "e1".repeat(20))).toBe(0);
  });

  it("requires a boolean first-marker result on successful clicks", async () => {
    for (const answer of [{ ok: true }, { ok: true, markedFirst: "false" }]) {
      const { ns } = brokenNamespace(async () => new Response(JSON.stringify(answer)));
      expect(await doLedger(e.DB, ns).admitClick({
        site: "badreply", day: dayOf(nowFor(19)), cost: 1, marker: "home", hourSlot: "10", laneSlot: "u", lim: LIM, laneCap: 1,
      })).toBe(false);
    }
  });

  it.each(["charge", "click"])("rolls back a committed %s whose reply times out", async (op) => {
    const site = "lost" + op;
    const now = nowFor(op === "charge" ? 29 : 30);
    const day = dayOf(now);
    const requests: { op: string; rid: string }[] = [];
    const ns = {
      idFromName: (name: string) => name,
      get: (name: string) => ({
        async fetch(_: string, init: { body: string }) {
          const body = JSON.parse(init.body);
          requests.push(body);
          const response = await rpc(name, body);
          if (body.op === op && name === (op === "charge" ? ACCOUNT_OBJECT : site) && response.json.ok) {
            return new Promise<Response>(() => undefined);
          }
          return Response.json(response.json, { status: response.status });
        },
      }),
    } as unknown as DurableObjectNamespace;
    const ledger = doLedger(e.DB, ns);
    const view = { ...input(site, now), admit: admit(1, { accountLimit: 1 }) };
    const click = { site, day, cost: 10, marker: "home", hourSlot: "10", laneSlot: "v" as const, lim: LIM, laneCap: 0 };
    expect(await (op === "charge" ? ledger.admitView(view) : ledger.admitClick(click))).toBe(false);
    const ids = requests.filter((r) => r.op === op).map((r) => r.rid);
    expect(new Set(ids).size).toBe(op === "charge" ? 2 : 1);
    expect(requests.filter((r) => r.op === "rollback").map((r) => r.rid).sort()).toEqual(ids.sort());
    const retry = doLedger(e.DB, e.COUNTER_DO);
    expect(await (op === "charge" ? retry.admitView(view) : retry.admitClick(click))).toBe(true);
  }, 10_000);

  it.each([1, 2])("retries rollback once with the original ID after %i transport failures", async (failures) => {
    const requests: { op: string; rid: string }[] = [];
    const ns = {
      idFromName: (name: string) => name,
      get: () => ({
        async fetch(_: string, init: { body: string }) {
          requests.push(JSON.parse(init.body));
          if (requests.length <= 1 + failures) throw new Error("transport failure");
          return Response.json({ ok: true });
        },
      }),
    } as unknown as DurableObjectNamespace;
    expect(await doLedger(e.DB, ns).reserveBudget("mail", dayOf(nowFor(39)), 1)).toBe(false);
    expect(requests.map((r) => r.op)).toEqual(["charge", "rollback", "rollback"]);
    expect(new Set(requests.map((r) => r.rid)).size).toBe(1);
  });

  it("refuses when the object does not answer in time", async () => {
    const now = nowFor(12);
    const { ns } = brokenNamespace(() => new Promise<Response>(() => undefined));
    expect(await doLedger(e.DB, ns).admitView(input("slow", now))).toBe(false);
    expect(await num("SELECT COUNT(*) AS n FROM view_events WHERE site = 'slow'")).toBe(0);
  }, 10_000);

  it("refuses everything for an invalid DO_COUNTERS value and never calls the object", async () => {
    const now = nowFor(13);
    for (const v of ["yes", "on", "2", " 1", "enabled"]) {
      const rec = recording(e.COUNTER_DO);
      const wired = withCounterLedger({ DB: e.DB, DO_COUNTERS: v, COUNTER_DO: rec.ns } as { DB: D1Database; DO_COUNTERS: string; COUNTER_DO: DurableObjectNamespace; ledger?: never });
      const ledger = ledgerFor(e.DB, wired.ledger);
      expect(await ledger.admitView(input("badval", now))).toBe(false);
      expect(await ledger.reserveBudget("gate-z", dayOf(now), 5)).toBe(false);
      expect(await ledger.claimMint({ claimKey: `pw-${"f1".repeat(20)}`, day: dayOf(now), budgetKey: "mintpow-z", hour: `${dayOf(now)}T10`, cap: 5 })).toBe(false);
      expect(rec.seen).toEqual([]);
    }
    expect(await num("SELECT COUNT(*) AS n FROM view_events WHERE site = 'badval'")).toBe(0);
    const closed = closedLedger();
    expect(await closed.admitView(input("badval", now))).toBe(false);
  });
});

describe("no client hash reaches the object", () => {
  it("keeps sentinels in cap, capAll, uv, claimKey and shardBucket out of every request and the object's storage", async () => {
    const now = nowFor(14);
    const day = dayOf(now);
    const site = "sent1";
    const CAP = `ca9${SENT}`;
    const CAP_ALL = `a11${SENT}`;
    const UV = `0b0${SENT}`;
    const CLAIM_VIEW = `jt-${SENT}${"1".repeat(27)}`;
    const CLAIM_CLICK = `jt-${SENT}${"2".repeat(27)}`;
    const CLAIM_GATE = `jt-${SENT}${"3".repeat(27)}`;
    const CLAIM_MINT = `pw-${SENT}${"4".repeat(27)}`;
    const SHARD = `${site}~10~${SENT}`;
    for (const v of [CAP, CAP_ALL, UV, CLAIM_VIEW, CLAIM_CLICK, CLAIM_GATE, CLAIM_MINT, SHARD]) expect(v).toContain(SENT);

    const rec = recording(e.COUNTER_DO);
    const ledger = doLedger(e.DB, rec.ns);
    expect(await ledger.admitView({
      id: { cap: CAP, capAll: CAP_ALL, uv: UV }, row: viewRow(site, now), bot: false,
      admit: admit(5, { capTag: "v", cls: "pvv", lane: "v", claim: { key: CLAIM_VIEW, day } }), now,
    })).toBe(true);
    expect(await ledger.admitClick({ site, day, cost: 10, marker: "home", hourSlot: "10", laneSlot: "v", lim: LIM, laneCap: LIM.general, claim: { claimKey: CLAIM_CLICK, day } })).toBe(true);
    expect(await ledger.claimGate(CLAIM_GATE, day, `${day}T10`, 5)).toEqual({ reserved: true, claimed: true });
    expect(await ledger.claimMint({ claimKey: CLAIM_MINT, day, budgetKey: "mintpow-s", hour: `${day}T10`, cap: 5, site: { key: `mp-${site}`, cap: 5 } })).toBe(true);
    expect(await ledger.anonymousCeilings({
      bucket: `${site}~10`, day, perSiteHourlyCeiling: 5, shardBucket: SHARD, shardCeiling: 5, site, week: day, kind: "view", targetId: "home",
    })).toBe(true);
    await ledger.clickDrop(site, day, 5);

    // Every object name and request body the adapter produced.
    expect(rec.seen.length).toBeGreaterThan(8);
    for (const part of rec.seen) expect(part).not.toContain(SENT);
    const wire = rec.seen.join("\n");
    for (const v of [CAP, CAP_ALL, UV, CLAIM_VIEW, CLAIM_CLICK, CLAIM_GATE, CLAIM_MINT, SHARD]) expect(wire).not.toContain(v);

    // The object's own SQLite storage, after a write, holds counters only.
    for (const object of [site, ACCOUNT_OBJECT]) {
      expect((await rpc(object, { op: "persist" })).json.ok).toBe(true);
      const dump = await inside(object, (_i, s) => storedRows(s));
      expect(dump).not.toContain(SENT);
      expect(dump).toContain(day);
    }

    expect(new Set(rec.seen.filter((v) => v.startsWith("name:")))).toEqual(new Set([`name:${site}`, `name:${ACCOUNT_OBJECT}`]));
    await flush(site, ACCOUNT_OBJECT);
    expect(await num("SELECT n FROM anonymous_ceiling WHERE site = ?1 AND day = ?2", `${site}~10`, day)).toBe(1);

    // The hash-bearing rows are in D1.
    expect(await num("SELECT COUNT(*) AS n FROM view_cap WHERE cap = ?1", `${CAP}v`)).toBe(1);
    expect(await num("SELECT COUNT(*) AS n FROM view_cap_all WHERE cap = ?1", `${CAP_ALL}v`)).toBe(1);
    expect(await num("SELECT COUNT(*) AS n FROM visitor_seen WHERE h = ?1", UV)).toBe(1);
    expect(await num("SELECT COUNT(*) AS n FROM token_claim WHERE id = ?1", CLAIM_VIEW.slice(3))).toBe(1);
    expect(await num("SELECT COUNT(*) AS n FROM token_claim WHERE id = ?1", CLAIM_CLICK.slice(3))).toBe(1);
    expect(await num("SELECT COUNT(*) AS n FROM token_claim WHERE id = ?1", CLAIM_GATE.slice(3))).toBe(1);
    expect(await num("SELECT COUNT(*) AS n FROM token_claim WHERE id = ?1", CLAIM_MINT.slice(3))).toBe(1);
    expect(await num("SELECT COUNT(*) AS n FROM anonymous_ceiling WHERE site = ?1", SHARD)).toBe(1);
  });

  it("refuses a request that carries a field the object does not know", async () => {
    const cell = "vb|strict1|2031-03-01|10|pv";
    const good = { op: "charge", rid: crypto.randomUUID(), charges: [{ cell, cost: 1, limit: 5 }] };
    expect((await rpc("strict1", good)).status).toBe(200);
    const bad: unknown[] = [
      { ...good, rid: undefined },
      { ...good, rid: "a".repeat(32) },
      { op: "rollback", rid: good.rid, uv: SENT },
      { op: "rollback", rid: "00000000-0000-0000-0000-000000000000" },
      { op: "release", cell, rid: good.rid },
      { op: "refund", cells: [{ cell, cost: 1 }], rid: good.rid },
      { op: "click", rid: good.rid, site: "strict1", day: "2031-03-01", cost: 1, marker: null,
        hourSlot: "10", laneSlot: "u", hourSlice: 1, laneCap: 1, share: 2, general: 1, claimKey: SENT },
      { op: "charge", rid: crypto.randomUUID(), charges: [{ cell, cost: 1, limit: 5, cap: `ca${SENT}` }] },
      { op: "charge", rid: crypto.randomUUID(), charges: [{ cell, cost: 1, limit: 5 }], uv: `0b${SENT}` },
      { op: "charge", rid: crypto.randomUUID(), charges: [{ cell: `zz|strict1|2031-03-01|10|pv`, cost: 1, limit: 5 }] },
      { op: "charge", rid: crypto.randomUUID(), charges: [{ cell: "vb|strict1|2031-03-01|10|pv|extra", cost: 1, limit: 5 }] },
      { op: "charge", rid: crypto.randomUUID(), charges: [{ cell: "vb|stri|ct1|2031-03-01|10|pv", cost: 1, limit: 5 }] },
      { op: "charge", rid: crypto.randomUUID(), charges: [{ cell: "vb|strict1|2031-03-01|ten|pv", cost: 1, limit: 5 }] },
      { op: "charge", rid: crypto.randomUUID(), charges: [{ cell, cost: 0, limit: 5 }] },
      { op: "refund", cells: [{ cell, cost: 1 }, { cell, cost: 2 }] },
      { op: "bump", cell, cap: 1, claimKey: "x" },
      { op: "other" },
      [],
      "text",
    ];
    for (const body of bad) expect((await rpc("strict1", body)).status).toBe(400);
    const stub = e.COUNTER_DO.get(e.COUNTER_DO.idFromName("strict1"));
    expect((await stub.fetch("https://counters.invalid/op")).status).toBe(405);
  });
});
