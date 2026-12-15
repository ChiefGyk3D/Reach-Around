// SPDX-License-Identifier: Apache-2.0
//
// #968: the daily click-ceiling alert reserve is spent by a confirmed send, not by a failed attempt. A dead
// channel must not use the reserve up before a working one can carry the signal, and a flood of failures
// must still make a bounded number of send attempts a UTC day.
import { env as testEnv } from "cloudflare:workers";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { CEILING_FAIL_REFUNDS, CEILING_RESERVE, createDispatcher } from "../../src/alerts/dispatcher";
import { EMAIL_PROVIDERS } from "../../src/alerts/email";
import type { AlertEvent } from "../../src/alerts/types";
import { QueryMeter, meteredDb } from "../../src/d1budget";

const DB = testEnv.DB;
const NOW = Date.UTC(2026, 10, 9, 14, 5, 0);
const HOOK = "https://discord.com/api/webhooks/123456789012345678/AbCdEfGhIjKlMnOpQrStUvWxYz0123456789";
const ENV = {
  DB,
  SITE_HOST: "links.example.test",
  ALERTS_CONFIG: JSON.stringify({ channels: ["discord"], events: ["analytics_health"], max_per_minute: 30 }),
  ALERT_DISCORD_WEBHOOK: HOOK,
  DAILY_ALERT_BUDGET: "50",
};

function ceilingEvent(i: number): AlertEvent {
  return { kind: "analytics_health", atMs: NOW + i, condition: "click_ceiling_reached", state: i % 2 === 0 ? "firing" : "cleared", count: 5 };
}
function net(status: number) {
  const fn = vi.fn(async () => new Response(null, { status }));
  return fn as unknown as typeof fetch;
}
async function attempt(i: number, status: number): Promise<number> {
  const f = net(status);
  await createDispatcher().notify(ENV as never, ceilingEvent(i), { fetchFn: f, nowMs: NOW + i * 60_000 });
  return (f as unknown as ReturnType<typeof vi.fn>).mock.calls.length;
}
const row = async (key: string) =>
  (await DB.prepare("SELECT n AS count FROM alert_quota WHERE channel = ?1 AND scope = 'day'").bind(key).first<{ count: number }>())?.count ?? 0;

beforeEach(async () => {
  await DB.prepare("DELETE FROM alert_quota").run();
  await DB.prepare("DELETE FROM alert_dedup").run();
});

describe("ceiling reserve spends on a confirmed send only (#968)", () => {
  it("a failed send leaves the reserve available, and a later success spends it", async () => {
    expect(await attempt(0, 500)).toBe(1);
    expect(await row("ceiling")).toBe(0); // refunded: nobody took the message
    expect(await attempt(1, 500)).toBe(1);
    expect(await row("ceiling")).toBe(0);
    // The channel recovers: the full reserve is still there, and each confirmed send spends one unit.
    expect(await attempt(2, 204)).toBe(1);
    expect(await row("ceiling")).toBe(1);
    expect(await attempt(3, 204)).toBe(1);
    expect(await row("ceiling")).toBe(CEILING_RESERVE);
    expect(await attempt(4, 204)).toBe(0); // reserve spent by two successes
  });

  it("a flood of failing sends makes a bounded number of attempts a day, and the general budget stays untouched", async () => {
    let attempts = 0;
    for (let i = 0; i < 40; i++) attempts += await attempt(i, 500);
    expect(attempts).toBe(CEILING_RESERVE + CEILING_FAIL_REFUNDS);
    expect(await row("ceiling")).toBe(CEILING_RESERVE);
    expect(await row("ceilfail")).toBe(CEILING_FAIL_REFUNDS);
    expect(await row("all")).toBe(0);
  });

  it("a flood of successes still stops at the reserve", async () => {
    let attempts = 0;
    for (let i = 0; i < 40; i++) attempts += await attempt(i, 204);
    expect(attempts).toBe(CEILING_RESERVE);
    expect(await row("ceilfail")).toBe(0);
  });

  it("a failed ordinary alert is not refunded (the general budget keeps its per-attempt bound)", async () => {
    const f = net(500);
    const ev: AlertEvent = { kind: "analytics_health", atMs: NOW, condition: "rollup_overdue", state: "firing", count: 5 };
    await createDispatcher().notify(ENV as never, ev, { fetchFn: f, nowMs: NOW });
    expect(await row("all")).toBe(1);
    expect(await row("ceilfail")).toBe(0);
  });
});

// R1-1 / R2: the bound is per SEND ATTEMPT. A refund of an event that sent to N channels takes N units of the
// "ceilfail" row, so outbound requests are at most CEILING_RESERVE * N + CEILING_FAIL_REFUNDS a UTC day
// (N = 1: 4, N = 2: 6, N = 3: 8). Events may target different channel subsets, so the worst case is reached
// by cheap refunded one-channel events followed by full-width events, not by N-wide events alone.
const MX_ENV = {
  ...ENV,
  ALERTS_CONFIG: JSON.stringify({ channels: ["discord", "matrix"], events: ["analytics_health"], max_per_minute: 30, matrix: { allowed_hosts: ["matrix.example.org"] } }),
  ALERT_MATRIX_SERVER: "https://matrix.example.org",
  ALERT_MATRIX_ROOM_ID: "!room123:example.org",
  ALERT_MATRIX_ACCESS_TOKEN: "syt_MATRIXSECRET_0123456789",
};
const bound = (channels: number) => CEILING_RESERVE * channels + CEILING_FAIL_REFUNDS;
const calls = (f: typeof fetch) => (f as unknown as ReturnType<typeof vi.fn>).mock.calls.length;

async function flood(env: Record<string, unknown>, n: number, status: number, base = NOW): Promise<number> {
  let sent = 0;
  for (let i = 0; i < n; i++) {
    const f = net(status);
    await createDispatcher().notify(env as never, ceilingEvent(i), { fetchFn: f, nowMs: base + i * 1000 });
    sent += calls(f);
  }
  return sent;
}
const dayRow = async (ws: number, key: string) =>
  (await DB.prepare("SELECT n AS count FROM alert_quota WHERE channel = ?1 AND scope = 'day' AND window_start = ?2").bind(key, ws).first<{ count: number }>())?.count ?? 0;

describe("the bound counts send attempts, not events", () => {
  it("two channels failing: exactly CEILING_RESERVE * 2 + CEILING_FAIL_REFUNDS requests a day", async () => {
    expect(await flood(MX_ENV, 40, 500)).toBe(bound(2));
    expect(await row("ceilfail")).toBe(CEILING_FAIL_REFUNDS);
  });

  it("three channels, mixed subsets: the true worst case is exactly 8 (1 + 1 + 3 + 3), and the flood stops there", async () => {
    const reg = EMAIL_PROVIDERS as Record<string, unknown>;
    let mail = 0;
    reg["testmail"] = () => ({ send: async () => (mail++, { ok: false, failure: "server" }) });
    try {
      const env3 = {
        ...MX_ENV,
        ALERTS_CONFIG: JSON.stringify({ channels: ["discord", "matrix", "email"], events: ["analytics_health"], max_per_minute: 30, matrix: { allowed_hosts: ["matrix.example.org"] } }),
        ALERT_EMAIL_TO: "owner@example.com",
        ALERT_EMAIL_PROVIDER: "testmail",
      };
      const f = net(500);
      let i = 0;
      const go = (only?: Array<"discord" | "matrix" | "email">) =>
        createDispatcher().notify(env3 as never, ceilingEvent(i), { fetchFn: f, nowMs: NOW + i++ * 1000, ...(only ? { only } : {}) });
      await go(["discord"]); // 1 attempt, 1 refund unit
      await go(["discord"]); // 1 attempt, 1 refund unit
      await go(); // 3 attempts, refund refused
      await go(); // 3 attempts, refund refused
      for (let k = 0; k < 20; k++) await go();
      expect(calls(f) + mail).toBe(1 + 1 + 3 + 3);
      expect(calls(f) + mail).toBe(bound(3));
    } finally {
      delete reg["testmail"];
    }
  });

  it("concurrent waves of events stay inside the per-attempt bound", async () => {
    // A wave admits at most CEILING_RESERVE events at once; per-event refunds would let a second wave in
    // (8 requests with two channels), per-attempt refunds do not.
    const f = net(500);
    let i = 0;
    for (let wave = 0; wave < 4; wave++) {
      await Promise.all(
        Array.from({ length: 6 }, () => createDispatcher().notify(MX_ENV as never, ceilingEvent(i), { fetchFn: f, nowMs: NOW + i++ })),
      );
    }
    expect(calls(f)).toBeLessThanOrEqual(bound(2));
    expect(await row("ceilfail")).toBeLessThanOrEqual(CEILING_FAIL_REFUNDS);
  });

  it("a refund does not cross the UTC day: each day has its own reserve and refund row (two channels)", async () => {
    const d1 = Date.UTC(2026, 10, 9, 23, 58, 0);
    const d2 = Date.UTC(2026, 10, 10, 0, 1, 0);
    const w1 = Math.floor(d1 / 86_400_000) * 86_400_000;
    const w2 = w1 + 86_400_000;
    expect(await flood(MX_ENV, 20, 500, d1)).toBe(bound(2));
    expect(await dayRow(w1, "ceiling")).toBe(CEILING_RESERVE);
    expect(await dayRow(w2, "ceiling")).toBe(0);
    expect(await dayRow(w2, "ceilfail")).toBe(0);
    expect(await flood(MX_ENV, 20, 500, d2)).toBe(bound(2));
    expect(await dayRow(w1, "ceilfail")).toBe(CEILING_FAIL_REFUNDS);
    expect(await dayRow(w2, "ceilfail")).toBe(CEILING_FAIL_REFUNDS);
  });

  // #1047: ONE wave that really straddles 00:00 UTC (events 1 s apart, starting 10 s before midnight), so the
  // day key flips mid-wave. Each UTC window gets its own allowance, so the wave may send up to the per-window
  // bound in EACH window (2 * bound in total), never more than the bound in either window.
  const WAVE_START = Date.UTC(2026, 10, 9, 23, 59, 50);
  const MIDNIGHT = Date.UTC(2026, 10, 10, 0, 0, 0);
  async function straddle(env: Record<string, unknown>, channels: number, extraMail?: () => number, cheapFirst = false) {
    const perWindow = [0, 0];
    for (let i = 0; i < 40; i++) {
      const at = WAVE_START + i * 1000;
      const f = net(500);
      const mailBefore = extraMail ? extraMail() : 0;
      // With three channels the worst case (1 + 1 + 3 + 3) needs two cheap one-channel events first in each window.
      const only = cheapFirst && (i === 0 || i === 1 || i === 10 || i === 11) ? { only: ["discord" as const] } : {};
      await createDispatcher().notify(env as never, ceilingEvent(i), { fetchFn: f, nowMs: at, ...only });
      perWindow[at < MIDNIGHT ? 0 : 1] += calls(f) + (extraMail ? extraMail() - mailBefore : 0);
    }
    // The wave must really have crossed midnight: events on both sides of it.
    expect(WAVE_START).toBeLessThan(MIDNIGHT);
    expect(WAVE_START + 39 * 1000).toBeGreaterThan(MIDNIGHT);
    const w1 = Math.floor(WAVE_START / 86_400_000) * 86_400_000;
    const w2 = w1 + 86_400_000;
    expect(MIDNIGHT).toBe(w2);
    expect(perWindow[0]).toBeLessThanOrEqual(bound(channels));
    expect(perWindow[1]).toBeLessThanOrEqual(bound(channels));
    // Both windows were used (the day key flipped mid-wave) and each hit its own full allowance.
    expect(perWindow[0]).toBe(bound(channels));
    expect(perWindow[1]).toBe(bound(channels));
    expect(await dayRow(w1, "ceilfail")).toBeGreaterThan(0);
    expect(await dayRow(w2, "ceilfail")).toBeGreaterThan(0);
    expect(await dayRow(w1, "ceilfail")).toBeLessThanOrEqual(CEILING_FAIL_REFUNDS);
    expect(await dayRow(w2, "ceilfail")).toBeLessThanOrEqual(CEILING_FAIL_REFUNDS);
    return perWindow[0] + perWindow[1];
  }

  it("one wave straddling 00:00 UTC: at most the per-window bound in each window (one channel: 4)", async () => {
    expect(bound(1)).toBe(4);
    expect(await straddle(ENV, 1)).toBe(2 * bound(1));
  });

  it("one wave straddling 00:00 UTC: at most the per-window bound in each window (two channels: 6)", async () => {
    expect(bound(2)).toBe(6);
    expect(await straddle(MX_ENV, 2)).toBe(2 * bound(2));
  });

  it("one wave straddling 00:00 UTC: at most the per-window bound in each window (three channels: 8)", async () => {
    const reg = EMAIL_PROVIDERS as Record<string, unknown>;
    let mail = 0;
    reg["testmail"] = () => ({ send: async () => (mail++, { ok: false, failure: "server" }) });
    try {
      const env3 = {
        ...MX_ENV,
        ALERTS_CONFIG: JSON.stringify({ channels: ["discord", "matrix", "email"], events: ["analytics_health"], max_per_minute: 30, matrix: { allowed_hosts: ["matrix.example.org"] } }),
        ALERT_EMAIL_TO: "owner@example.com",
        ALERT_EMAIL_PROVIDER: "testmail",
      };
      expect(bound(3)).toBe(8);
      expect(await straddle(env3, 3, () => mail, true)).toBe(2 * bound(3));
    } finally {
      delete reg["testmail"];
    }
  });
});

/** A D1 stand-in whose refund batch (the one that touches the "ceilfail" row) throws on the chosen call numbers. */
function breaking(when: (nthRefundBatch: number) => boolean): { db: D1Database; refundBatches: () => number } {
  let n = 0;
  const refundStmts = new WeakSet<object>();
  const db = {
    prepare(sql: string) {
      const st = DB.prepare(sql);
      return {
        bind: (...args: unknown[]) => {
          const b = st.bind(...args);
          if (args.includes("ceilfail")) refundStmts.add(b);
          return b;
        },
      };
    },
    batch: async (x: D1PreparedStatement[]) => {
      if (x.some((st) => refundStmts.has(st))) {
        n++;
        if (when(n)) throw new Error("injected");
      }
      return DB.batch(x);
    },
  } as unknown as D1Database;
  return { db, refundBatches: () => n };
}

describe("a state failure while refunding keeps the unit spent and sends nothing extra", () => {
  it("the refund batch always throws: nothing is refunded, no budget unit is taken, the reserve is spent", async () => {
    const b = breaking(() => true);
    const sent = await flood({ ...MX_ENV, DB: b.db }, 20, 500);
    expect(sent).toBe(CEILING_RESERVE * 2); // two events x two channels, no refund ever granted
    expect(await row("ceiling")).toBe(CEILING_RESERVE);
    expect(await row("ceilfail")).toBe(0); // the batch is all or nothing: no unit leaks
    expect(b.refundBatches()).toBe(2);
  });

  it("a later refund batch throws after a full refund: only the first event was given back", async () => {
    const b = breaking((n) => n === 2);
    const sent = await flood({ ...MX_ENV, DB: b.db }, 20, 500);
    // event 1: 2 attempts, refunded (both units taken); event 2: 2 attempts, batch throws, spent;
    // event 3: 2 attempts, budget full so no refund, spent; the reserve is then exhausted.
    expect(sent).toBe(6);
    expect(await row("ceiling")).toBe(CEILING_RESERVE);
    expect(await row("ceilfail")).toBe(2);
    expect(b.refundBatches()).toBe(3);
  });

  it("a slice with no query left for the refund batch fails closed: the unit stays spent", async () => {
    // claim (1) + two minute slots (2) + daily (1) = 4 queries; the refund batch would be the 5th.
    const f = net(500);
    await createDispatcher().notify({ ...MX_ENV, ALERT_DEDUP_KEY: "k".repeat(40), DB: meteredDb(DB, new QueryMeter(4)) } as never, ceilingEvent(0), { fetchFn: f, nowMs: NOW });
    expect(calls(f)).toBe(2);
    expect(await row("ceiling")).toBe(1);
    expect(await row("ceilfail")).toBe(0);
  });

  it("with exactly the queries the health path leaves, a two-channel failure is refunded", async () => {
    const f = net(500);
    await createDispatcher().notify({ ...MX_ENV, ALERT_DEDUP_KEY: "k".repeat(40), DB: meteredDb(DB, new QueryMeter(5)) } as never, ceilingEvent(0), { fetchFn: f, nowMs: NOW });
    expect(calls(f)).toBe(2);
    expect(await row("ceiling")).toBe(0);
    expect(await row("ceilfail")).toBe(2);
  });
});

describe("a refunded event can be retried (dedup claim released)", () => {
  const DEDUP_ENV = { ...ENV, ALERT_DEDUP_KEY: "k".repeat(40) };
  const claims = async () => (await DB.prepare("SELECT COUNT(*) AS n FROM alert_dedup").first<{ n: number }>())?.n ?? 0;

  it("the same event (same dispatcher) is delivered on the retry after a failed attempt, and the claim then stays", async () => {
    const d = createDispatcher();
    const bad = net(500);
    const good = net(204);
    await d.notify(DEDUP_ENV as never, ceilingEvent(0), { fetchFn: bad, nowMs: NOW });
    expect(calls(bad)).toBe(1);
    expect(await row("ceiling")).toBe(0);
    expect(await claims()).toBe(0);
    await d.notify(DEDUP_ENV as never, ceilingEvent(0), { fetchFn: good, nowMs: NOW + 1000 });
    expect(calls(good)).toBe(1); // not rejected as a duplicate
    expect(await row("ceiling")).toBe(1);
    expect(await claims()).toBe(1);
    await d.notify(DEDUP_ENV as never, ceilingEvent(0), { fetchFn: good, nowMs: NOW + 2000 });
    expect(calls(good)).toBe(1); // a delivered event is still deduplicated
  });

  it("a flood of identical failing events with dedup on stays inside the bound, across dispatchers", async () => {
    let sent = 0;
    for (let i = 0; i < 40; i++) {
      const f = net(500);
      await createDispatcher().notify(DEDUP_ENV as never, ceilingEvent(0), { fetchFn: f, nowMs: NOW + i * 1000 });
      sent += calls(f);
    }
    expect(sent).toBeGreaterThan(0);
    expect(sent).toBeLessThanOrEqual(bound(1));
    expect(await row("ceilfail")).toBeLessThanOrEqual(CEILING_FAIL_REFUNDS);
  });
});
