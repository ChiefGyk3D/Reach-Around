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
  (await DB.prepare("SELECT count FROM alert_quota WHERE channel = ?1 AND scope = 'day'").bind(key).first<{ count: number }>())?.count ?? 0;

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

// Round 2 (R1-1): the bound is per SEND ATTEMPT. A refund of an event that sent to N channels takes N units of
// the "ceilfail" row, so outbound requests are at most CEILING_RESERVE * N + CEILING_FAIL_REFUNDS a UTC day.
const MX_ENV = {
  ...ENV,
  ALERTS_CONFIG: JSON.stringify({ channels: ["discord", "matrix"], events: ["analytics_health"], max_per_minute: 30, matrix: { allowed_hosts: ["matrix.example.org"] } }),
  ALERT_MATRIX_SERVER: "https://matrix.example.org",
  ALERT_MATRIX_ROOM_ID: "!room123:example.org",
  ALERT_MATRIX_ACCESS_TOKEN: "syt_MATRIXSECRET_0123456789",
};
const bound = (channels: number) => CEILING_RESERVE * channels + CEILING_FAIL_REFUNDS;

async function flood(env: Record<string, unknown>, n: number, status: number, base = NOW): Promise<number> {
  let sent = 0;
  for (let i = 0; i < n; i++) {
    const f = net(status);
    await createDispatcher().notify(env as never, ceilingEvent(i), { fetchFn: f, nowMs: base + i * 1000 });
    sent += (f as unknown as ReturnType<typeof vi.fn>).mock.calls.length;
  }
  return sent;
}

describe("the bound counts send attempts, not events (R1-1)", () => {
  it("two channels both failing: at most CEILING_RESERVE * 2 + CEILING_FAIL_REFUNDS requests a day", async () => {
    const sent = await flood(MX_ENV, 40, 500);
    expect(sent).toBeGreaterThan(0);
    expect(sent).toBeLessThanOrEqual(bound(2));
    expect(sent).toBe(6);
    expect(await row("ceilfail")).toBeLessThanOrEqual(CEILING_FAIL_REFUNDS);
  });

  it("three channels all failing: at most CEILING_RESERVE * 3 + CEILING_FAIL_REFUNDS requests a day", async () => {
    const reg = EMAIL_PROVIDERS as Record<string, unknown>;
    reg["testmail"] = () => ({ send: async () => ({ ok: false, failure: "server" }) });
    try {
      const env3 = {
        ...MX_ENV,
        ALERTS_CONFIG: JSON.stringify({ channels: ["discord", "matrix", "email"], events: ["analytics_health"], max_per_minute: 30, matrix: { allowed_hosts: ["matrix.example.org"] } }),
        ALERT_EMAIL_TO: "owner@example.com",
        ALERT_EMAIL_PROVIDER: "testmail",
      };
      let sent = 0;
      let mail = 0;
      const orig = reg["testmail"] as () => { send: () => Promise<unknown> };
      reg["testmail"] = () => ({ send: async () => (mail++, orig().send()) });
      sent = await flood(env3, 40, 500);
      // Discord and Matrix go through fetch; email through the provider: every channel counts as one attempt.
      expect(sent + mail).toBeGreaterThan(0);
      expect(sent + mail).toBeLessThanOrEqual(bound(3));
    } finally {
      delete reg["testmail"];
    }
  });

  it("concurrent dispatches stay inside the bound", async () => {
    const f = net(500);
    await Promise.all(
      Array.from({ length: 12 }, (_, i) => createDispatcher().notify(MX_ENV as never, ceilingEvent(i), { fetchFn: f, nowMs: NOW + i })),
    );
    expect((f as unknown as ReturnType<typeof vi.fn>).mock.calls.length).toBeLessThanOrEqual(bound(2));
    expect(await row("ceilfail")).toBeLessThanOrEqual(CEILING_FAIL_REFUNDS);
  });

  it("a refund does not cross the UTC day: each day has its own reserve and refund row", async () => {
    const d1 = Date.UTC(2026, 10, 9, 23, 58, 0);
    const d2 = Date.UTC(2026, 10, 10, 0, 1, 0);
    const w1 = Math.floor(d1 / 86_400_000) * 86_400_000;
    expect(await flood(ENV, 20, 500, d1)).toBe(bound(1));
    const day = async (ws: number, key: string) =>
      (await DB.prepare("SELECT count FROM alert_quota WHERE channel = ?1 AND scope = 'day' AND window_start = ?2").bind(key, ws).first<{ count: number }>())?.count ?? 0;
    expect(await day(w1, "ceiling")).toBe(CEILING_RESERVE);
    expect(await day(w1 + 86_400_000, "ceiling")).toBe(0);
    expect(await day(w1 + 86_400_000, "ceilfail")).toBe(0);
    // The next day starts with its own full allowance, and day one's rows are not touched.
    expect(await flood(ENV, 20, 500, d2)).toBe(bound(1));
    expect(await day(w1, "ceilfail")).toBe(CEILING_FAIL_REFUNDS);
    expect(await day(w1 + 86_400_000, "ceilfail")).toBe(CEILING_FAIL_REFUNDS);
  });
});

/** A D1 stand-in that makes one kind of statement throw, and passes everything else to the real database. */
function breaking(when: (sql: string, args: unknown[]) => boolean): D1Database {
  return {
    prepare(sql: string) {
      const st = DB.prepare(sql);
      return {
        bind: (...args: unknown[]) =>
          when(sql, args)
            ? { first: async () => { throw new Error("injected"); }, run: async () => { throw new Error("injected"); } }
            : st.bind(...args),
      };
    },
    batch: (x: D1PreparedStatement[]) => DB.batch(x),
  } as unknown as D1Database;
}

describe("a state failure while refunding keeps the unit spent and sends nothing extra (R1-1)", () => {
  it("the ceilfail reservation throws", async () => {
    const env = { ...ENV, DB: breaking((_s, a) => a.includes("ceilfail")) };
    expect(await flood(env, 20, 500)).toBe(CEILING_RESERVE);
    expect(await row("ceiling")).toBe(CEILING_RESERVE);
  });

  it("the refund itself throws", async () => {
    const env = { ...ENV, DB: breaking((s) => s.startsWith("UPDATE alert_quota SET count = count - 1")) };
    expect(await flood(env, 20, 500)).toBe(CEILING_RESERVE);
    expect(await row("ceiling")).toBe(CEILING_RESERVE);
  });
});
