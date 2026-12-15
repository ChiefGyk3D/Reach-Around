// SPDX-License-Identifier: Apache-2.0
// Analytics health and collection coverage (issues #401, #402). Mocked fetch only: no network, no secret.
import { env as testEnv } from "cloudflare:workers";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { CEILING_FAIL_REFUNDS, CEILING_RESERVE, createDispatcher } from "../src/alerts/dispatcher";
import { formatAlert } from "../src/alerts/format";
import { HEALTH_CONDITIONS } from "../src/alerts/types";
import {
  coverageLetter,
  HEALTH_QUERIES,
  HOUR_MS,
  MAX_DELIVERIES_PER_TICK,
  runHealth,
  type HealthEnv,
} from "../src/health";
import { QueryMeter, meteredDb } from "../src/d1budget";
import { CLICK_ADMIT_CEILING, clickLimits, clickWriteCost } from "../src/clickceiling";
import { clearHourly, counterGet, counterSet, hourParts, hourlySet, padHour } from "./counters";
import { spyDb } from "./views/helpers";

const DB = testEnv.DB;
/** One site's general daily click budget (the share less the first-click reserve). */
const GENERAL = clickLimits(CLICK_ADMIT_CEILING).general;
const NOW = Date.UTC(2026, 10, 9, 14, 5, 0); // 2026-11-09 14:05 UTC
const HOUR = Math.floor(NOW / HOUR_MS);
const DISCORD = "https://discord.com/api/webhooks/123456789012345678/AbCdEfGhIjKlMnOpQrStUvWxYz0123456789";
const KEY = "k".repeat(40);

function env(over: Partial<HealthEnv> = {}): HealthEnv {
  return {
    DB,
    SITE_HOST: "links.example.test",
    ALERTS_CONFIG: JSON.stringify({ channels: ["discord"], events: ["analytics_health"], max_per_minute: 30 }),
    ALERT_DISCORD_WEBHOOK: DISCORD,
    ALERT_DEDUP_KEY: KEY,
    DAILY_ALERT_BUDGET: "50",
    ...over,
  };
}

function mockFetch(status = 204) {
  const bodies: string[] = [];
  const fn = vi.fn(async (_url: string | URL | Request, init?: RequestInit) => {
    bodies.push(String(init?.body ?? ""));
    return new Response(null, { status });
  });
  return { fn: fn as unknown as typeof fetch, bodies, calls: fn };
}

async function meta(key: string, value: string) {
  // The hourly page-view counters are integer tables now: `bud:` keys are written there.
  if (key.startsWith("bud:")) {
    await hourlySet(DB, key, Number(value));
    return;
  }
  await DB.prepare("INSERT INTO view_meta (key, value) VALUES (?1, ?2) ON CONFLICT(key) DO UPDATE SET value = excluded.value")
    .bind(key, value)
    .run();
}
const bud = async (hour: number, n: number) => {
  await meta(`bud:${padHour(hour)}:_all:pv`, String(n));
  await meta(`bud:${padHour(hour)}:links:pv`, String(n));
};
const budSite = (site: string, hour: number, n: number) => meta(`bud:${padHour(hour)}:${site}:pv`, String(n));
const stateOf = async (c: string) =>
  (await DB.prepare("SELECT value FROM view_meta WHERE key = ?1").bind(`health:${c}`).first<{ value: string }>())?.value ?? null;
const coverage = async (day: string) =>
  (await DB.prepare("SELECT hours FROM analytics_coverage WHERE day = ?1").bind(day).first<{ hours: string }>())?.hours ?? null;

/** A healthy baseline: heartbeat fresh, checkpoint yesterday-ish, views flowing. */
async function healthy() {
  await meta("rollup_last_ok", String(NOW - 20 * 60_000));
  await meta("rolled_through:links", "2026-11-08");
  await bud(HOUR - 1, 10);
  await bud(HOUR - 30, 10);
}

async function tick(e: HealthEnv, d = createDispatcher(), f = mockFetch(), now = NOW) {
  const res = await runHealth(e, DB, now, { dispatcher: d, fetchFn: f.fn });
  return { res, f, d };
}

beforeEach(async () => {
  await DB.batch([
    DB.prepare("DELETE FROM view_meta"),
    DB.prepare("DELETE FROM view_events"),
    DB.prepare("DELETE FROM view_rollup_log"),
    DB.prepare("DELETE FROM analytics_coverage"),
    DB.prepare("DELETE FROM alert_quota"),
    DB.prepare("DELETE FROM alert_dedup"),
    DB.prepare("DELETE FROM click_ceiling"),
    DB.prepare("DELETE FROM click_setup_flag"),
    ...["view_budget", "view_budget_all"].map((t) => DB.prepare(`DELETE FROM ${t}`)),
  ]);
});

describe("quiet by default", () => {
  it("a healthy site sends nothing and records no state", async () => {
    await healthy();
    const { res, f } = await tick(env());
    expect(res.active).toEqual([]);
    expect(f.calls).not.toHaveBeenCalled();
    for (const c of HEALTH_CONDITIONS) expect(await stateOf(c)).toBeNull();
  });

  it("alerts off (no config, or the event not enabled) sends nothing but still records coverage", async () => {
    await meta("rollup_last_ok", String(NOW - 9 * HOUR_MS));
    for (const cfg of [undefined, JSON.stringify({ channels: ["discord"], events: ["kit_unlocked"] }), "not json"]) {
      const { res, f } = await tick(env({ ALERTS_CONFIG: cfg }));
      expect(f.calls).not.toHaveBeenCalled();
      expect(res.coverage).toBe("o");
    }
    expect(await coverage("2026-11-09")).toBe("-".repeat(13) + "o" + "-".repeat(10));
  });

  it("a fresh install (no heartbeat, no counters) is unknown, not a failure", async () => {
    const { res, f } = await tick(env());
    expect(res.active).toEqual([]);
    expect(f.calls).not.toHaveBeenCalled();
  });
});

describe("each condition fires once and clears", () => {
  it("rollup_overdue", async () => {
    await healthy();
    await meta("rollup_last_ok", String(NOW - 5 * HOUR_MS));
    const d = createDispatcher();
    const a = await tick(env(), d);
    expect(a.res.active).toContain("rollup_overdue");
    expect(a.res.notified).toBe(1);
    expect(a.f.bodies[0]).toContain("the daily rollup has not finished in over 3 hours (about 5 hours)");
    expect(await stateOf("rollup_overdue")).toBe(`${NOW}:firing:discord`);
    // Still failing next hour: quiet.
    const b = await tick(env(), d, mockFetch(), NOW + HOUR_MS);
    expect(b.f.calls).not.toHaveBeenCalled();
    // Recovers: one cleared notice, state removed.
    await meta("rollup_last_ok", String(NOW + HOUR_MS * 2 - 60_000));
    const c = await tick(env(), d, mockFetch(), NOW + 2 * HOUR_MS);
    expect(c.res.notified).toBe(1);
    expect(c.f.bodies[0]).toContain("the daily rollup is running again");
    expect(await stateOf("rollup_overdue")).toBeNull();
    const e2 = await tick(env(), d, mockFetch(), NOW + 3 * HOUR_MS);
    expect(e2.f.calls).not.toHaveBeenCalled();
  });

  it("rollup_stale", async () => {
    await healthy();
    await meta("rolled_through:links", "2026-11-05"); // 4 days behind
    const d = createDispatcher();
    const a = await tick(env(), d);
    expect(a.res.active).toContain("rollup_stale");
    expect(a.f.bodies[0]).toContain("the rollup checkpoint is more than 2 days behind (about 4 days)");
    await meta("rolled_through:links", "2026-11-08");
    const c = await tick(env(), d, mockFetch(), NOW + HOUR_MS);
    expect(c.f.bodies[0]).toContain("the rollup checkpoint has caught up");
    expect(await stateOf("rollup_stale")).toBeNull();
  });

  it("rollup_stale is not raised for the normal two-day lag just after midnight", async () => {
    await meta("rolled_through:links", "2026-11-07");
    const { res } = await tick(env()); // today is 11-09: lag 2, normal
    expect(res.active).not.toContain("rollup_stale");
  });

  it("zero_views needs earlier traffic, and a kill switch is not an alert", async () => {
    await meta("rollup_last_ok", String(NOW - 600_000));
    await bud(HOUR - 30, 12); // views 24 to 48 hours ago, none since
    const quiet = await tick(env({ VIEWS_KILL: "1" }));
    expect(quiet.res.active).not.toContain("zero_views");
    expect(quiet.res.coverage).toBe("k");
    const d = createDispatcher();
    const a = await tick(env(), d);
    expect(a.res.active).toContain("zero_views");
    expect(a.f.bodies[0]).toContain("no page views were counted in the last 24 hours");
    await bud(HOUR, 3);
    const c = await tick(env(), d, mockFetch(), NOW + 60_000);
    // Dedup window: the cleared notice is a different event (state differs), so it sends.
    expect(c.f.bodies[0]).toContain("page views are being counted again");
    expect(await stateOf("zero_views")).toBeNull();
  });

  it("zero_views stays quiet for a site that never had views", async () => {
    await meta("rollup_last_ok", String(NOW - 600_000));
    const { res } = await tick(env());
    expect(res.active).not.toContain("zero_views");
  });

  it("view_budget_hit", async () => {
    await healthy();
    await bud(HOUR - 1, 480); // the default account ceiling
    const d = createDispatcher();
    const a = await tick(env(), d);
    expect(a.res.active).toContain("view_budget_hit");
    expect(a.res.coverage).toBe("q");
    expect(a.f.bodies[0]).toContain("the hourly page-view budget was reached");
    // Four hours later the window has moved on.
    const c = await tick(env({}), d, mockFetch(), NOW + 4 * HOUR_MS);
    expect(c.f.bodies.join("")).toContain("the page-view budget has room again");
    expect(await stateOf("view_budget_hit")).toBeNull();
  });

  it("alert_budget_near", async () => {
    await healthy();
    const day = Date.UTC(2026, 10, 9);
    await DB.prepare("INSERT INTO alert_quota (host, channel, scope, window_start, n) VALUES ('links.example.test','all','day',?1,?2)")
      .bind(day, 8)
      .run();
    const e = env({ DAILY_ALERT_BUDGET: "10" });
    const d = createDispatcher();
    const a = await tick(e, d);
    expect(a.res.active).toContain("alert_budget_near");
    expect(a.f.bodies[0]).toContain("today's alert budget is almost used up");
    // Next UTC day the counter row is for another window: it clears.
    await meta("rollup_last_ok", String(NOW + 12 * HOUR_MS - 60_000));
    await meta("rolled_through:links", "2026-11-09");
    await bud(HOUR + 11, 10);
    const c = await tick(e, d, mockFetch(), NOW + 12 * HOUR_MS);
    expect(c.f.bodies.join("")).toContain("the alert budget has room again");
  });
});

describe("click ceiling (hardening, Refs #566)", () => {
  const day = "2026-11-09";
  const counter = (key: string, d: string, n: number) =>
    counterSet(DB, key, d, n);
  beforeEach(async () => {
    await DB.prepare("DELETE FROM click_ceiling WHERE kind IN ('day', 'drop')").run();
  });

  it("quiet while the day's click charge is under the ceiling", async () => {
    await healthy();
    await counter("cw-links", day, 100);
    const a = await tick(env());
    expect(a.res.active).not.toContain("click_ceiling_reached");
  });

  it.each([
    ["one write short of room for the cheapest click", GENERAL - clickWriteCost({}) + 1, true],
    ["exactly room for the cheapest click", GENERAL - clickWriteCost({}), false],
  ])("the general budget of the day: %s", async (_d, charged, fires) => {
    await healthy();
    await counter("cw-links", day, charged);
    const a = await tick(env());
    expect(a.res.active.includes("click_ceiling_reached")).toBe(fires);
  });

  it("fires when the charge leaves no room for a click, and says dropped clicks are at least N", async () => {
    await healthy();
    await counter("cw-links", day, GENERAL - 2);
    await counter("cd-links", day, 500);
    const a = await tick(env());
    expect(a.res.active).toContain("click_ceiling_reached");
    const body = a.f.bodies.join("");
    expect(body).toContain("click ceiling was reached today");
    expect(body).toContain("dropped clicks today: at least 500");
    expect(body).not.toContain("links");
    expect(await stateOf("click_ceiling_reached")).not.toBeNull();
  });

  const spendGeneral = (n: number) =>
    DB.prepare("INSERT INTO alert_quota (host, channel, scope, window_start, n) VALUES ('links.example.test','all','day',?1,?2)")
      .bind(Date.UTC(2026, 10, 9), n)
      .run();

  it("with the general alert budget spent, the owner still gets exactly one ceiling notification (reserved unit)", async () => {
    await healthy();
    await DB.prepare("DELETE FROM alert_quota").run();
    await spendGeneral(50);
    await counter("cd-links", day, 5);
    const d = createDispatcher();
    const a = await tick(env(), d);
    expect(a.res.active).toContain("click_ceiling_reached");
    expect(a.f.bodies.filter((b) => b.includes("click ceiling was reached today"))).toHaveLength(1);
    expect(await stateOf("click_ceiling_reached")).not.toBeNull();
    // Later hours of the same day: state dedupe, nothing more is sent.
    const b = await tick(env(), d, mockFetch(), NOW + HOUR_MS);
    expect(b.f.bodies.filter((x) => x.includes("click ceiling"))).toHaveLength(0);
  });

  it("the reservation is bounded: no more than CEILING_RESERVE ceiling messages a UTC day, and the general budget is untouched", async () => {
    await healthy();
    await DB.prepare("DELETE FROM alert_quota").run();
    await spendGeneral(50);
    const e = env();
    const d = createDispatcher();
    const sent: number[] = [];
    for (let i = 0; i < 6; i++) {
      // Flap the condition each hour so every tick wants to send a transition.
      await counter("cd-links", day, i % 2 === 0 ? 5 : 0);
      await DB.prepare("DELETE FROM click_ceiling WHERE kind = 'drop' AND n = 0").run();
      const t = await tick(e, d, mockFetch(), NOW + i * 10 * 60_000);
      sent.push(t.f.bodies.filter((b) => b.includes("click")).length);
    }
    expect(sent.reduce((a, b) => a + b, 0)).toBeLessThanOrEqual(CEILING_RESERVE);
    const row = await DB.prepare("SELECT n AS count FROM alert_quota WHERE channel = 'all' AND scope = 'day'").first<{ count: number }>();
    expect(row?.count).toBe(50);
    const r = await DB.prepare("SELECT n AS count FROM alert_quota WHERE channel = 'ceiling' AND scope = 'day'").first<{ count: number }>();
    expect(r?.count).toBeLessThanOrEqual(CEILING_RESERVE);
  });

  it("consecutive ticks whose channel send fails spend only the reserve, never the general budget, and record no state", async () => {
    await healthy();
    await DB.prepare("DELETE FROM alert_quota").run();
    await spendGeneral(50); // other conditions (a stale heartbeat in later hours) cannot spend anything
    await counter("cd-links", day, 5);
    const e = env();
    const d = createDispatcher();
    const f = mockFetch(500); // the channel refuses every send
    let attempts = 0;
    for (let i = 0; i < 5; i++) {
      const t = await tick(e, d, f, NOW + i * HOUR_MS);
      attempts = f.bodies.filter((b) => b.includes("click ceiling")).length;
      // Nobody took it: nothing is recorded as sent, so the next hour retries.
      expect(t.res.notified).toBe(0);
      expect(await stateOf("click_ceiling_reached")).toBeNull();
    }
    // A failed send is refunded (#968), at most CEILING_FAIL_REFUNDS times a day, so the bound is the reserve plus those.
    expect(attempts).toBeLessThanOrEqual(CEILING_RESERVE + CEILING_FAIL_REFUNDS);
    expect(attempts).toBeGreaterThan(0);
    const r = await DB.prepare("SELECT n AS count FROM alert_quota WHERE channel = 'ceiling' AND scope = 'day'").first<{ count: number }>();
    expect(r?.count).toBe(CEILING_RESERVE);
    const g = await DB.prepare("SELECT n AS count FROM alert_quota WHERE channel = 'all' AND scope = 'day'").first<{ count: number }>();
    expect(g?.count).toBe(50);
  });

  it("the reserve does not exist when the owner set the alert budget to 0", async () => {
    await healthy();
    await counter("cd-links", day, 5);
    const a = await tick(env({ DAILY_ALERT_BUDGET: "0" }));
    expect(a.f.calls).not.toHaveBeenCalled();
  });

  it("fires on a dropped click alone, sums across sites, and ignores other days", async () => {
    await healthy();
    await counter("cd-links", day, 3);
    await counter("cd-blog", day, 4);
    await counter("cd-links", "2026-11-08", 400);
    const a = await tick(env());
    expect(a.res.active).toContain("click_ceiling_reached");
    expect(a.f.bodies.join("")).toContain("dropped clicks today: at least 7");
  });

  it("yesterday's saturation does not fire today, and it clears the next UTC day", async () => {
    await healthy();
    await counter("cw-links", "2026-11-08", CLICK_ADMIT_CEILING);
    await counter("cd-links", "2026-11-08", 500);
    expect((await tick(env())).res.active).not.toContain("click_ceiling_reached");
    await counter("cd-links", day, 1);
    const d = createDispatcher();
    expect((await tick(env(), d)).res.active).toContain("click_ceiling_reached");
    await meta("rollup_last_ok", String(NOW + 12 * HOUR_MS - 60_000));
    await meta("rolled_through:links", "2026-11-09");
    await bud(HOUR + 11, 10);
    const c = await tick(env(), d, mockFetch(), NOW + 12 * HOUR_MS);
    expect(c.f.bodies.join("")).toContain("clicks are being counted again");
  });

  it("reads only: the counters are unchanged by the health step", async () => {
    await healthy();
    await counter("cw-links", day, CLICK_ADMIT_CEILING);
    await tick(env());
    expect(await counterGet(DB, "cw-links", day)).toBe(CLICK_ADMIT_CEILING);
  });
});

describe("click setup refused (hardening, Refs #610)", () => {
  const day = "2026-11-09";
  const flag = (n = 1) =>
    counterSet(DB, "cs-bad", day, n);

  it("is in the closed vocabulary", () => {
    expect(HEALTH_CONDITIONS).toContain("click_setup_invalid");
  });
  it("quiet when clicks are not being refused for setup", async () => {
    await healthy();
    expect((await tick(env())).res.active).not.toContain("click_setup_invalid");
  });
  it("fires once when today's flag is set, in neutral words that name no variable, and stays deduplicated", async () => {
    await healthy();
    await flag();
    const d = createDispatcher();
    const a = await tick(env(), d);
    expect(a.res.active).toContain("click_setup_invalid");
    const body = a.f.bodies.join("");
    expect(body).toContain("clicks are being refused because the hashing key or a click setting is missing or unusable");
    expect(body).not.toMatch(/VIEW_HASH_SECRET|CLICK_DAILY_WRITE_CEILING|BEACON_LANE/);
    expect(await stateOf("click_setup_invalid")).not.toBeNull();
    const b = await tick(env(), d, mockFetch(), NOW + HOUR_MS);
    expect(b.f.bodies.filter((x) => x.includes("hashing key"))).toHaveLength(0);
  });
  it("ignores a flag from another day", async () => {
    await healthy();
    await counterSet(DB, "cs-bad", "2026-11-08", 1);
    expect((await tick(env())).res.active).not.toContain("click_setup_invalid");
  });
  it("uses the configured click ceiling for the 'no room' test", async () => {
    await healthy();
    await counterSet(DB, 'cw-links', day, 6_000 - 5);
    // default ceiling 300000: plenty of room
    expect((await tick(env())).res.active).not.toContain("click_ceiling_reached");
    // a 7500 ceiling: the general budget is 6000, so 5995 + 9 no longer fits
    expect((await tick(env({ CLICK_DAILY_WRITE_CEILING: "7500" }))).res.active).toContain("click_ceiling_reached");
  });
});

describe("dedup, quota and failure", () => {
  it("a lost state write does not repeat the message inside the dedup window", async () => {
    await healthy();
    await meta("rollup_last_ok", String(NOW - 5 * HOUR_MS));
    const d = createDispatcher();
    const a = await tick(env(), d);
    expect(a.res.notified).toBe(1);
    await DB.prepare("DELETE FROM view_meta WHERE key LIKE 'health:%'").run(); // pretend the state write was lost
    const b = await tick(env(), d, mockFetch(), NOW + 60_000);
    expect(b.f.calls).not.toHaveBeenCalled();
    expect(d.status().deduped).toBeGreaterThan(0);
  });

  it("the daily alert budget limits messages; a refused one is not marked as sent and is retried later", async () => {
    await healthy();
    await meta("rollup_last_ok", String(NOW - 5 * HOUR_MS));
    await meta("rolled_through:links", "2026-11-01");
    const d = createDispatcher();
    const e = env({ DAILY_ALERT_BUDGET: "1" });
    const a = await tick(e, d);
    expect(a.res.notified).toBe(1);
    expect(d.status().dailyRefused).toBe(1);
    const states = [await stateOf("rollup_overdue"), await stateOf("rollup_stale")];
    expect(states.filter((s) => s !== null)).toHaveLength(1);
    // Next UTC day the budget is fresh and the other one goes out.
    const tomorrow = NOW + 24 * HOUR_MS;
    await meta("rollup_last_ok", String(tomorrow - 5 * HOUR_MS));
    const b = await tick(e, d, mockFetch(), tomorrow);
    expect(b.res.notified).toBe(1);
  });

  it("at most MAX_DELIVERIES_PER_TICK messages in one tick", async () => {
    await meta("rollup_last_ok", String(NOW - 9 * HOUR_MS));
    await meta("rolled_through:links", "2026-10-01");
    await bud(HOUR - 30, 5);
    await DB.prepare("INSERT INTO alert_quota (host, channel, scope, window_start, n) VALUES ('links.example.test','all','day',?1,45)")
      .bind(Date.UTC(2026, 10, 9))
      .run();
    // overdue, stale, zero_views and alert_budget_near are active; only three are sent in one tick.
    const { res, f } = await tick(env({ DAILY_ALERT_BUDGET: "50" }));
    expect(res.active.length).toBe(4);
    expect(f.calls.mock.calls.length).toBe(MAX_DELIVERIES_PER_TICK);
  });

  it("a channel failure never throws and leaves the condition to be retried", async () => {
    await healthy();
    await meta("rollup_last_ok", String(NOW - 5 * HOUR_MS));
    const d = createDispatcher();
    const a = await tick(env(), d, mockFetch(500));
    expect(a.res.notified).toBe(0);
    expect(await stateOf("rollup_overdue")).toBeNull();
    expect(d.status().channels.discord?.failed.server).toBe(1);
    // Coverage was still written.
    expect(await coverage("2026-11-09")).not.toBeNull();
  });

  it("a database that fails writes nothing, sends nothing and does not throw", async () => {
    const broken = new Proxy(DB, {
      get(t, p) {
        if (p === "batch" || p === "prepare") {
          return () => {
            throw new Error("down");
          };
        }
        return Reflect.get(t, p, t);
      },
    }) as D1Database;
    const f = mockFetch();
    const res = await runHealth(env(), broken, NOW, { dispatcher: createDispatcher(), fetchFn: f.fn });
    expect(res).toEqual({ coverage: "", active: [], notified: 0 });
    expect(f.calls).not.toHaveBeenCalled();
  });

  it("garbage in the counters is unknown, not an alert", async () => {
    await meta("rollup_last_ok", "not-a-number");
    await meta("rolled_through:links", "yesterday");
    const { res, f } = await tick(env());
    expect(res.active).toEqual([]);
    expect(f.calls).not.toHaveBeenCalled();
  });
});

/** The baseline's own statement that creates analytics_coverage. */
function coverageDdl(): string {
  const q = testEnv.TEST_MIGRATIONS.flatMap((m) => m.queries).find((s) => /CREATE TABLE analytics_coverage\b/.test(s));
  if (q === undefined) throw new Error("the baseline has no analytics_coverage table");
  return q;
}
async function reinstallTable() {
  await DB.prepare("DROP TABLE IF EXISTS analytics_coverage").run();
  await DB.prepare(coverageDdl()).run();
}

describe("review findings (Daybreak, PR 480)", () => {
  async function threeActive() {
    await meta("rollup_last_ok", String(NOW - 9 * HOUR_MS));
    await meta("rolled_through:links", "2026-10-01");
    await bud(HOUR - 30, 5);
  }
  const texts = (f: ReturnType<typeof mockFetch>) => f.bodies.map((b) => String((JSON.parse(b) as { content: string }).content));

  it("HIGH: with the real eight-query slice a delivered alert is recorded at once, so later hours never repeat it", async () => {
    await threeActive();
    const d = createDispatcher();
    const f = mockFetch();
    const e = env({ DAILY_ALERT_BUDGET: "50" });
    for (let i = 0; i < 4; i++) {
      const db = meteredDb(DB, new QueryMeter(8));
      await runHealth(e, db, NOW + i * HOUR_MS, { dispatcher: d, fetchFn: f.fn });
    }
    const all = texts(f);
    // overdue, stale and zero_views each went out exactly once across the hours.
    expect(all.filter((t) => t.includes("daily rollup has not finished")).length).toBe(1);
    expect(all.filter((t) => t.includes("checkpoint is more than 2 days")).length).toBe(1);
    expect(all.filter((t) => t.includes("no page views were counted")).length).toBe(1);
    for (const c of ["rollup_overdue", "rollup_stale", "zero_views"]) expect(await stateOf(c)).not.toBeNull();
  });

  it("HIGH: a state write that fails stops further sends in that run", async () => {
    await threeActive();
    const failing = new Proxy(DB, {
      get(t, p) {
        if (p === "prepare") {
          return (q: string) => {
            if (q.startsWith("INSERT INTO view_meta (key, value) VALUES (?1, ?2) ON CONFLICT")) throw new Error("down");
            return t.prepare(q);
          };
        }
        const v = Reflect.get(t, p, t);
        return typeof v === "function" ? v.bind(t) : v;
      },
    }) as D1Database;
    const f = mockFetch();
    await runHealth(env(), failing, NOW, { dispatcher: createDispatcher(), fetchFn: f.fn });
    expect(f.bodies.length).toBe(1);
  });

  it("MEDIUM: the bound counts channel deliveries, not events (discord + matrix + email)", async () => {
    await threeActive();
    const e = env({
      ALERTS_CONFIG: JSON.stringify({
        channels: ["discord", "matrix", "email"],
        events: ["analytics_health"],
        max_per_minute: 30,
        matrix: { allowed_hosts: ["matrix.example.org"] },
      }),
      ALERT_MATRIX_SERVER: "https://matrix.example.org",
      ALERT_MATRIX_ROOM_ID: "!room:example.org",
      ALERT_MATRIX_ACCESS_TOKEN: "syt_MATRIXSECRET_0123456789",
      ALERT_EMAIL_PROVIDER: "none",
      DAILY_ALERT_BUDGET: "50",
    });
    const f = mockFetch();
    const res = await runHealth(e, DB, NOW, { dispatcher: createDispatcher(), fetchFn: f.fn });
    // Two real channels: one event (2 deliveries) fits in 3; a second would be 4.
    expect(f.calls.mock.calls.length).toBe(2);
    expect(res.notified).toBe(2); // one condition, two channels
    expect(f.calls.mock.calls.length).toBeLessThanOrEqual(MAX_DELIVERIES_PER_TICK);
  });

  it("LOW: a wrong analytics_coverage table puts the step in degraded mode: no write, no alert", async () => {
    await meta("rollup_last_ok", String(NOW - 9 * HOUR_MS));
    await DB.prepare("DROP TABLE analytics_coverage").run();
    await DB.prepare("CREATE TABLE analytics_coverage (day TEXT PRIMARY KEY, hours TEXT)").run();
    try {
      const f = mockFetch();
      const res = await runHealth(env(), DB, NOW, { dispatcher: createDispatcher(), fetchFn: f.fn });
      expect(res.degraded).toBe("coverage_schema");
      expect(res.coverage).toBe("");
      expect(f.calls).not.toHaveBeenCalled();
      expect(await coverage("2026-11-09")).toBeNull();
    } finally {
      await reinstallTable();
    }
    const ok = await runHealth(env({ ALERTS_CONFIG: undefined }), DB, NOW);
    expect(ok.degraded).toBeUndefined();
    expect(ok.coverage).toBe("o");
  });

  it("LOW: the baseline refuses a pre-existing table of that name and a second application", async () => {
    const ddl = coverageDdl();
    await expect(DB.prepare(ddl).run()).rejects.toThrow();
    await DB.prepare("DROP TABLE analytics_coverage").run();
    await DB.prepare("CREATE TABLE analytics_coverage (day TEXT PRIMARY KEY, hours TEXT)").run();
    try {
      await expect(DB.prepare(ddl).run()).rejects.toThrow();
    } finally {
      await reinstallTable();
    }
  });
});

describe("review findings (Copilot, PR 480)", () => {
  const E = (over: Partial<HealthEnv> = {}) =>
    env({ SITES: JSON.stringify({ links: { hosts: ["links.example.test"], mode: "beacon", pages: ["home"], link_ids: {} }, blog: { hosts: ["blog.example.test"], mode: "beacon", pages: ["home"], link_ids: {} } }), ...over });
  const fresh = () => meta("rollup_last_ok", String(NOW - 600_000));

  it("zero_views is per site: one site going quiet fires even while another has views", async () => {
    await fresh();
    await budSite("links", HOUR - 30, 5);
    await budSite("links", HOUR - 1, 5);
    await budSite("blog", HOUR - 30, 5); // blog had views before, none since
    await meta(`bud:${padHour(HOUR - 1)}:_all:pv`, "5");
    const { res, f } = await tick(E());
    expect(res.active).toContain("zero_views");
    expect(f.bodies.join("")).not.toMatch(/blog|links/);
  });

  it("zero_views ignores a site named in VIEWS_KILL_SITES, and all of them when VIEWS_KILL is on", async () => {
    await fresh();
    await budSite("blog", HOUR - 30, 5);
    await budSite("links", HOUR - 1, 5);
    expect((await tick(E({ VIEWS_KILL_SITES: "blog" }))).res.active).not.toContain("zero_views");
    expect((await tick(E({ VIEWS_KILL: "true" }))).res.active).not.toContain("zero_views");
    expect((await tick(E())).res.active).toContain("zero_views");
  });

  it("coverage letter: k when every configured site is named, p when only some are", async () => {
    await runHealth(E({ ALERTS_CONFIG: undefined, VIEWS_KILL_SITES: "blog" }), DB, NOW);
    await runHealth(E({ ALERTS_CONFIG: undefined, VIEWS_KILL_SITES: "blog,links" }), DB, NOW + HOUR_MS);
    expect(await coverage("2026-11-09")).toBe("-".repeat(13) + "pk" + "-".repeat(9));
  });

  it("no counters left (purged) does not clear an active zero_views until the maximum age", async () => {
    await fresh();
    await meta("health:zero_views", String(NOW - 2 * HOUR_MS));
    const d = createDispatcher();
    const a = await tick(E(), d);
    expect(a.f.calls).not.toHaveBeenCalled();
    expect(await stateOf("zero_views")).not.toBeNull();
    // Real traffic observed: it clears.
    await budSite("links", HOUR, 3);
    const b = await tick(E(), d, mockFetch(), NOW + 60_000);
    expect(b.f.bodies.join("")).toContain("page views are being counted again");
    expect(await stateOf("zero_views")).toBeNull();
    // Or after the fixed maximum age with still no data.
    await meta("health:zero_views", String(NOW - 8 * 24 * HOUR_MS));
    await clearHourly(DB);
    await meta("rollup_last_ok", String(NOW + 2 * HOUR_MS - 60_000));
    const c = await tick(E(), createDispatcher(), mockFetch(), NOW + 2 * HOUR_MS);
    expect(c.f.bodies.join("")).toContain("page views are being counted again");
  });
});

describe("review findings round 3 (Daybreak, PR 480)", () => {
  const MX = {
    ALERTS_CONFIG: JSON.stringify({
      channels: ["discord", "matrix"],
      events: ["analytics_health", "kit_unlocked"],
      max_per_minute: 30,
      matrix: { allowed_hosts: ["matrix.example.org"] },
    }),
    ALERT_MATRIX_SERVER: "https://matrix.example.org",
    ALERT_MATRIX_ROOM_ID: "!room:example.org",
    ALERT_MATRIX_ACCESS_TOKEN: "syt_MATRIXSECRET_0123456789",
    DAILY_ALERT_BUDGET: "50",
  };
  function routed(matrixStatus: () => number) {
    const hits: string[] = [];
    const fn = vi.fn(async (url: string | URL | Request) => {
      const u = String(url);
      hits.push(u.includes("matrix") ? "matrix" : "discord");
      return new Response(null, { status: u.includes("matrix") ? matrixStatus() : 204 });
    });
    return { fn: fn as unknown as typeof fetch, hits };
  }

  it("MEDIUM: Discord ok and Matrix failing: the next hour retries Matrix only, once", async () => {
    await meta("rollup_last_ok", String(NOW - 9 * HOUR_MS));
    const d = createDispatcher();
    const e = env(MX);
    let mx = 500;
    const f = routed(() => mx);
    const a = await runHealth(e, DB, NOW, { dispatcher: d, fetchFn: f.fn });
    expect(a.notified).toBe(1);
    expect(f.hits.sort()).toEqual(["discord", "matrix"]);
    expect(await stateOf("rollup_overdue")).toBe(`${NOW}:firing:discord`);
    f.hits.length = 0;
    mx = 204;
    await meta("rollup_last_ok", String(NOW - 9 * HOUR_MS));
    await runHealth(e, DB, NOW + HOUR_MS, { dispatcher: d, fetchFn: f.fn });
    expect(f.hits).toEqual(["matrix"]);
    expect(await stateOf("rollup_overdue")).toBe(`${NOW}:firing:discord,matrix`);
    // Complete now: nothing more is sent.
    f.hits.length = 0;
    await runHealth(e, DB, NOW + 2 * HOUR_MS, { dispatcher: d, fetchFn: f.fn });
    expect(f.hits).toEqual([]);
  });

  it("MEDIUM: a channel that never takes it is given up on after the retry maximum age", async () => {
    await meta("rollup_last_ok", String(NOW - 9 * HOUR_MS));
    const d = createDispatcher();
    const e = env(MX);
    const f = routed(() => 500);
    await runHealth(e, DB, NOW, { dispatcher: d, fetchFn: f.fn });
    f.hits.length = 0;
    await runHealth(e, DB, NOW + 25 * HOUR_MS, { dispatcher: d, fetchFn: f.fn });
    expect(f.hits).not.toContain("matrix");
  });

  it("MEDIUM: the cleared notice also reaches each channel once", async () => {
    await meta("rollup_last_ok", String(NOW - 9 * HOUR_MS));
    const d = createDispatcher();
    const e = env(MX);
    let mx = 204;
    const f = routed(() => mx);
    await runHealth(e, DB, NOW, { dispatcher: d, fetchFn: f.fn });
    expect(await stateOf("rollup_overdue")).toBe(`${NOW}:firing:discord,matrix`);
    await meta("rollup_last_ok", String(NOW + HOUR_MS - 60_000));
    mx = 500;
    f.hits.length = 0;
    await runHealth(e, DB, NOW + HOUR_MS, { dispatcher: d, fetchFn: f.fn });
    expect(await stateOf("rollup_overdue")).toBe(`${NOW + HOUR_MS}:clearing:discord`);
    mx = 204;
    f.hits.length = 0;
    await runHealth(e, DB, NOW + 2 * HOUR_MS, { dispatcher: d, fetchFn: f.fn });
    expect(f.hits).toEqual(["matrix"]);
    expect(await stateOf("rollup_overdue")).toBeNull();
  });

  it("MEDIUM: a concurrent visitor alert that succeeds does not make a failed health alert count as delivered", async () => {
    await meta("rollup_last_ok", String(NOW - 9 * HOUR_MS));
    const d = createDispatcher();
    const e = env({ ...MX, ALERTS_CONFIG: JSON.stringify({ channels: ["discord"], events: ["analytics_health", "kit_unlocked"], max_per_minute: 30 }) });
    const failing = mockFetch(500);
    const ok = mockFetch(204);
    const slow = (async (...a: Parameters<typeof fetch>) => {
      await new Promise((r) => setTimeout(r, 20));
      return failing.fn(...a);
    }) as typeof fetch;
    const [res] = await Promise.all([
      runHealth(e, DB, NOW, { dispatcher: d, fetchFn: slow }),
      d.notify(e, { kind: "kit_unlocked", atMs: NOW, email: "visitor@example.com" }, { fetchFn: ok.fn, nowMs: NOW }),
    ]);
    expect(res.notified).toBe(0);
    expect(await stateOf("rollup_overdue")).toBeNull();
  });
});

describe("no content in alerts", () => {
  it("every message is fixed words, a UTC time and one count; site ids and labels never appear", async () => {
    await meta("rollup_last_ok", String(NOW - 9 * HOUR_MS));
    await meta("rolled_through:secretsite", "2026-10-01");
    await bud(HOUR - 30, 5);
    await meta("rollup_err", "https://leak.example.test/path?token=abc");
    const f = mockFetch();
    await tick(env({ SITE_HOST: "links.example.test" }), createDispatcher(), f);
    expect(f.bodies.length).toBeGreaterThan(0);
    for (const b of f.bodies) {
      const text = String((JSON.parse(b) as { content: string }).content);
      expect(text).not.toMatch(/secretsite|leak|token|https?:|links\.example|@|\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}/);
      expect(text).toMatch(/^Reach Around health: [a-z0-9 ,'()-]+ \(as of \d{4}-\d{2}-\d{2} \d{2}:\d{2} UTC\)\./);
    }
  });

  it("an unknown condition or hostile fields are never echoed", () => {
    const m = formatAlert(
      { kind: "analytics_health", atMs: NOW, condition: "https://x.test/<b>" as never, state: "firing", count: 1e99 },
      "full",
      "plain",
    );
    expect(m.text).toBe("Reach Around health: an unknown condition changed (as of 2026-11-09 14:05 UTC).");
    const n = formatAlert({ kind: "analytics_health", atMs: NOW, condition: "rollup_overdue", state: "firing", count: 1e99 }, "full", "plain");
    expect(n.text).toContain("(about 99999 hours)");
  });
});

describe("coverage (gaps)", () => {
  it("records and returns coverage when a view arrives after the health probe", async () => {
    await bud(HOUR - 1, 1);
    const late = DB.prepare(
      "INSERT INTO view_events (site, ts, page, src_kind, bot_class, reason) VALUES ('links', ?, 'home', 'd', 'h', 'none')",
    ).bind((HOUR - 1) * HOUR_MS);
    const spy = spyDb((stmts) => spy.calls.batch === 1 ? [...stmts, late] : stmts);
    expect((await runHealth(env({ ALERTS_CONFIG: undefined }), spy.DB, NOW)).coverage).toBe("o");
    expect(await coverage("2026-11-09")).toBe("-".repeat(13) + "o" + "-".repeat(10));
  });

  it("flags accepted views missing both raw rows and a seal, even beside another site's traffic", async () => {
    await bud(HOUR - 1, 1);
    const start = (HOUR - 1) * HOUR_MS;
    const raw = (site: string, ts: number) =>
      DB.prepare("INSERT INTO view_events (site, ts, page, src_kind, bot_class, reason) VALUES (?, ?, 'home', 'd', 'h', 'none')")
        .bind(site, ts).run();
    await raw("other", start);
    await raw("links", start + HOUR_MS);
    const e = env({ ALERTS_CONFIG: undefined });
    expect((await runHealth(e, DB, NOW)).coverage).toBe("-");
    expect(await coverage("2026-11-09")).toBe("-".repeat(24));
    await raw("links", start);
    expect((await runHealth(e, DB, NOW)).coverage).toBe("o");
  });

  it("a sealed hour with zero traffic is covered even without raw rows", async () => {
    await bud(HOUR - 1, 0);
    expect((await runHealth(env({ ALERTS_CONFIG: undefined }), DB, NOW)).coverage).toBe("-");
    await DB.prepare(
      "INSERT INTO view_rollup_log (site, day, raw_views, views, uniques, rows_core, rows_dim, rows_geo, rolled_at) " +
        "VALUES ('links', '2026-11-09', 0, 0, 0, 0, 0, 0, ?)",
    ).bind(NOW).run();
    expect((await runHealth(env({ ALERTS_CONFIG: undefined }), DB, NOW)).coverage).toBe("o");
    expect(await coverage("2026-11-09")).toBe("-".repeat(13) + "o" + "-".repeat(10));
  });

  it("records one letter per hour, without overwriting other hours", async () => {
    await runHealth(env({ ALERTS_CONFIG: undefined }), DB, NOW);
    await runHealth(env({ ALERTS_CONFIG: undefined, VIEWS_KILL: "true" }), DB, NOW + HOUR_MS);
    await bud(HOUR + 1, 480);
    await runHealth(env({ ALERTS_CONFIG: undefined }), DB, NOW + 2 * HOUR_MS);
    expect(await coverage("2026-11-09")).toBe("-".repeat(13) + "okq" + "-".repeat(8));
  });

  it("an hour with no tick stays '-' (an outage), a quiet hour is 'o' (a zero, not a gap)", async () => {
    await runHealth(env({ ALERTS_CONFIG: undefined }), DB, NOW);
    await runHealth(env({ ALERTS_CONFIG: undefined }), DB, NOW + 3 * HOUR_MS);
    expect(await coverage("2026-11-09")).toBe("-".repeat(13) + "o--o" + "-".repeat(7));
  });

  it("the first tick of a UTC day fills the last hour of the day before", async () => {
    await runHealth(env({ ALERTS_CONFIG: undefined }), DB, Date.UTC(2026, 10, 10, 0, 5));
    expect(await coverage("2026-11-09")).toBe("-".repeat(23) + "o");
  });

  it("rows older than the keep window are deleted", async () => {
    await DB.prepare("INSERT INTO analytics_coverage (day, hours) VALUES ('2025-01-01', ?1)").bind("o".repeat(24)).run();
    await runHealth(env({ ALERTS_CONFIG: undefined }), DB, NOW);
    expect(await coverage("2025-01-01")).toBeNull();
  });

  it("the table refuses a bad row", async () => {
    await expect(DB.prepare("INSERT INTO analytics_coverage (day, hours) VALUES ('x', ?1)").bind("o".repeat(24)).run()).rejects.toThrow();
    await expect(DB.prepare("INSERT INTO analytics_coverage (day, hours) VALUES ('2026-11-09', 'ooo')").run()).rejects.toThrow();
    await expect(DB.prepare("INSERT INTO analytics_coverage (day, hours) VALUES ('2026-11-09', ?1)").bind("z".repeat(24)).run()).rejects.toThrow();
  });

  it("coverageLetter prefers the kill switch, then the budget", () => {
    const inp = { meta: new Map(), views: new Map([[HOUR - 1, 480]]), alertToday: 0, clickDropped: 0, clickChargedMax: 0, clickSetupBad: false, schemaOk: true, siteViews: new Map() };
    expect(coverageLetter(inp, HOUR, { killed: true, accountLimit: 480 })).toBe("k");
    expect(coverageLetter(inp, HOUR, { killed: false, accountLimit: 480 })).toBe("q");
    expect(coverageLetter(inp, HOUR, { killed: false, accountLimit: 0 })).toBe("o");
  });
});

describe("the metered health path refunds a failed two-channel ceiling alert (#968)", () => {
  const day = "2026-11-09";
  const counter = (key: string, d: string, n: number) =>
    counterSet(DB, key, d, n);
  const MX = {
    ALERTS_CONFIG: JSON.stringify({ channels: ["discord", "matrix"], events: ["analytics_health"], max_per_minute: 30, matrix: { allowed_hosts: ["matrix.example.org"] } }),
    ALERT_MATRIX_SERVER: "https://matrix.example.org",
    ALERT_MATRIX_ROOM_ID: "!room123:example.org",
    ALERT_MATRIX_ACCESS_TOKEN: "syt_MATRIXSECRET_0123456789",
  };
  const reserve = async (key: string) =>
    (await DB.prepare("SELECT n AS count FROM alert_quota WHERE channel = ?1 AND scope = 'day'").bind(key).first<{ count: number }>())?.count ?? 0;

  it("with the real eight-query slice both channels fail and the ceiling unit is given back, then the next hour retries", async () => {
    await healthy();
    await counter("cd-links", day, 5);
    const e = env(MX);
    const f = mockFetch(500);
    const run = (at: number) => runHealth(e, meteredDb(DB, new QueryMeter(HEALTH_QUERIES)), at, { dispatcher: createDispatcher(), fetchFn: f.fn });
    const a = await run(NOW);
    expect(a.notified).toBe(0);
    expect(f.bodies.filter((b) => b.includes("click ceiling")).length).toBe(2);
    expect(await reserve("ceiling")).toBe(0); // refunded: not burned by the failed sends
    expect(await reserve("ceilfail")).toBe(2);
    expect(await stateOf("click_ceiling_reached")).toBeNull();
    // The same identity is retried the next hour (the dedup claim was released), now delivered.
    const g = mockFetch(204);
    const b = await runHealth(e, meteredDb(DB, new QueryMeter(HEALTH_QUERIES)), NOW + HOUR_MS, { dispatcher: createDispatcher(), fetchFn: g.fn });
    expect(b.notified).toBe(2);
    expect(await reserve("ceiling")).toBe(1);
  });
});


it("reports current verified budget counts separately without raw data", async () => {
  await healthy();
  // Missing verified rows read as zero when enforce is not in use.
  let result = (await tick(env())).res;
  expect([result.verifiedViews, result.verifiedNonHumanViews]).toEqual([0, 0]);
  for (const [cls, count] of [["pv", 11], ["pvbot", 12], ["pvv", 13], ["pvvbot", 14]] as const) {
    await meta(`bud:${padHour(HOUR)}:_all:${cls}`, String(count));
    await meta(`bud:${padHour(HOUR)}:links:${cls}`, String(count + 10));
  }
  result = (await tick(env())).res;
  expect([result.verifiedViews, result.verifiedNonHumanViews]).toEqual([13, 14]);
  expect(JSON.stringify(result)).not.toContain("links");
});

it("the verified budget counts are integers: the table refuses anything else, and health reads a stored count", async () => {
  await healthy();
  const { day, hour } = hourParts(HOUR);
  // The counters used to be text in view_meta, so health had to parse and distrust them. They are STRICT
  // INTEGER columns now: a value that is not a non-negative integer never reaches health.
  for (const value of ["x", "", "abc", "12.5", -1, 1.5]) {
    await expect(
      DB.prepare("INSERT INTO view_budget_all (day, hour, cls, n) VALUES (?1, ?2, 'pvv', ?3)").bind(day, hour, value).run(),
      `value: ${JSON.stringify(value)}`,
    ).rejects.toThrow();
  }
  expect((await tick(env())).res.verifiedViews).toBe(0);
  for (const value of [0, 42]) {
    await meta(`bud:${padHour(HOUR)}:_all:pvv`, String(value));
    await meta(`bud:${padHour(HOUR)}:_all:pvvbot`, String(value));
    const result = (await tick(env())).res;
    expect([result.verifiedViews, result.verifiedNonHumanViews], `value: ${value}`).toEqual([value, value]);
  }
});
