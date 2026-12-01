// SPDX-License-Identifier: Apache-2.0
//
// #968: the daily click-ceiling alert reserve is spent by a confirmed send, not by a failed attempt. A dead
// channel must not use the reserve up before a working one can carry the signal, and a flood of failures
// must still make a bounded number of send attempts a UTC day.
import { env as testEnv } from "cloudflare:workers";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { CEILING_FAIL_REFUNDS, CEILING_RESERVE, createDispatcher } from "../../src/alerts/dispatcher";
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
