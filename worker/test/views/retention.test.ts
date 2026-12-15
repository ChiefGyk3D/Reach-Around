// SPDX-License-Identifier: Apache-2.0
import { env as testEnv } from "cloudflare:workers";
import { beforeEach, describe, expect, it } from "vitest";
import worker from "../../src/index";
import { MAX_RAW_KEEP } from "../../src/sites";
import { DEFAULT_RAW_KEEP_DAYS, HARD_CEILING_FACTOR, MAX_RAW_KEEP_DAYS, purgeViews } from "../../src/viewretention";
import { DB, budgets, clearAll, fakeLimiter, rows, seen } from "./helpers";
import { hourlySet, padHour } from "../counters";

const DAY = 86_400_000;
const HOUR = 3_600_000;
const NOW = Date.parse("2027-03-14T00:05:00Z");

/** Mark a UTC day as rolled up (the purge only deletes raw rows of rolled days). */
async function markRolled(day: string) {
  await DB.prepare("INSERT OR IGNORE INTO view_rollup_log (site, day, raw_views, views, uniques, rows_core, rows_dim, rows_geo, rolled_at, max_id, rerolls) VALUES ('links', ?, 0, 0, 0, 0, 0, 0, 0, 1000000000000000, 0)").bind(day).run();
}
async function addEvent(ts: number, rolled = true) {
  if (rolled) await markRolled(new Date(ts).toISOString().slice(0, 10));
  await DB.prepare(
    "INSERT INTO view_events (ts, page, src_kind, bot_class, reason) VALUES (?, 'home', 'd', 'h', 'none')",
  )
    .bind(ts)
    .run();
}
// An hourly page-view counter (`bud:<hour>:<class>` or `cap:<hour>:<hash>`, the account-wide row) goes to its
// integer table; any other key is a view_meta text row.
async function addMeta(key: string) {
  const m = /^(bud|cap):(\d{8}):(.+)$/.exec(key);
  if (m !== null) await hourlySet(DB, m[3]!.startsWith("_all:") ? key : `${m[1]}:${m[2]}:_all:${m[3]}`, 1);
  else await DB.prepare("INSERT INTO view_meta (key, value) VALUES (?, '1')").bind(key).run();
}
async function addSeen(day: string, h: string) {
  await DB.prepare("INSERT INTO visitor_seen (day, h) VALUES (?, ?)").bind(day, h).run();
}

const env = () => ({ DB, SITE_HOST: "x.example.test", LINK_IDS: "[]", CLICK_LIMITER: fakeLimiter() });

beforeEach(clearAll);

describe("view retention", () => {
  it("visitor_seen_before_today_utc_is_deleted_and_today_survives", async () => {
    await markRolled("2027-03-13");
    await addSeen("2027-03-13", "aaaaaaaa");
    await addSeen("2027-03-14", "bbbbbbbb");
    await purgeViews(env(), NOW);
    expect((await seen()).map((s) => s.day)).toEqual(["2027-03-14"]);
  });

  it("raw_rows_older_than_the_keep_window_are_deleted_and_newer_survive", async () => {
    expect(DEFAULT_RAW_KEEP_DAYS).toBe(7);
    expect(HARD_CEILING_FACTOR).toBe(3);
    expect(MAX_RAW_KEEP).toBe(MAX_RAW_KEEP_DAYS);
    await addEvent(NOW - 8 * DAY);
    await addEvent(NOW - 6 * DAY);
    await addEvent(NOW);
    await purgeViews(env(), NOW);
    expect((await rows()).map((r) => r.ts)).toEqual([NOW - 6 * DAY, NOW]);
  });

  it.each([[7, 21], [14, 42], [31, 90], [90, 90], [91, 90]])(
    "holds unrolled rows for a %i-day setting through exactly %i days",
    async (keep, cap) => {
      const edge = NOW - cap * DAY;
      await addEvent(edge - 1, false);
      await addEvent(edge, false);
      await purgeViews({ ...env(), RAW_KEEP_DAYS: String(keep) }, NOW);
      expect((await rows()).map((r) => r.ts)).toEqual([edge]);
    },
  );

  it("city_counters_follow_the_raw_window_per_site_and_an_unrolled_day_waits_for_the_ceiling", async () => {
    const add = (site: string, day: string) =>
      DB.prepare("INSERT INTO view_city_daily VALUES (?, ?, 'US', 'EX', 'Exampleton', 'h', 3, 1)").bind(site, day).run();
    const day = (ms: number) => new Date(ms).toISOString().slice(0, 10);
    await markRolled(day(NOW - 8 * DAY)); // rolled and past the keep: goes
    await add("links", day(NOW - 8 * DAY));
    await add("links", day(NOW - 10 * DAY)); // not rolled, before the 21 day ceiling: waits
    await add("links", day(NOW - 30 * DAY)); // past the ceiling: goes
    await add("links", day(NOW - 2 * DAY)); // inside the window: stays
    await purgeViews(env(), NOW);
    const left = await DB.prepare("SELECT day FROM view_city_daily ORDER BY day").all<{ day: string }>();
    expect(left.results.map((r) => r.day)).toEqual([day(NOW - 10 * DAY), day(NOW - 2 * DAY)]);
  });

  it("raw_keep_days_override_is_honored_and_capped", async () => {
    await addEvent(NOW - 2 * DAY);
    await purgeViews({ ...env(), RAW_KEEP_DAYS: "1" }, NOW);
    expect(await rows()).toEqual([]);

    await addEvent(NOW - 100 * DAY);
    await addEvent(NOW - 80 * DAY);
    // A huge setting is clamped to the ceiling, never "keep forever".
    await purgeViews({ ...env(), RAW_KEEP_DAYS: "100000" }, NOW);
    expect(MAX_RAW_KEEP_DAYS).toBe(90);
    expect((await rows()).map((r) => r.ts)).toEqual([NOW - 80 * DAY]);
  });

  it("junk_keep_days_falls_back_to_the_default", async () => {
    await addEvent(NOW - 8 * DAY);
    for (const bad of ["0", "-1", "abc", "", "1e9", "NaN"]) {
      await purgeViews({ ...env(), RAW_KEEP_DAYS: bad }, NOW);
    }
    expect(await rows()).toEqual([]);
    await addEvent(NOW - 6 * DAY);
    await purgeViews({ ...env(), RAW_KEEP_DAYS: "0" }, NOW);
    expect((await rows()).length).toBe(1); // zero did not wipe everything
  });

  it("old_budget_and_client_cap_keys_go_and_current_ones_stay", async () => {
    const hour = Math.floor(NOW / HOUR);
    const k = (prefix: string, h: number, tail: string) => `${prefix}:${padHour(h)}:_all:${tail}`;
    await addMeta(k("bud", hour - 49, "pv"));
    await addMeta(k("bud", hour - 60, "pvbot"));
    await addMeta(k("bud", hour - 10, "pv"));
    await addMeta(k("bud", hour, "pv"));
    await addMeta(k("cap", hour - 2, "abcd1234abcd1234"));
    await addMeta(k("cap", hour - 1, "abcd1234abcd1234"));
    await addMeta(k("cap", hour, "abcd1234abcd1234"));
    await addMeta("rolled_through"); // unrelated state is never touched
    await purgeViews(env(), NOW);
    expect((await budgets()).map((b) => b.key).sort()).toEqual(
      [k("bud", hour - 10, "pv"), k("bud", hour, "pv"), k("cap", hour - 1, "abcd1234abcd1234"), k("cap", hour, "abcd1234abcd1234"), "rolled_through"].sort(),
    );
  });

  it("a_backlog_beyond_the_batch_budget_is_recorded_and_the_next_run_finishes_it", async () => {
    const hour = Math.floor(NOW / HOUR);
    for (let i = 0; i < 25; i++) await addMeta(`bud:${padHour(hour - 100 - i)}:pv`);
    await purgeViews(env(), NOW, { batch: 5, maxBatches: 2 });
    const left = (await budgets()).filter((b) => b.key.startsWith("bud:")).length;
    expect(left).toBe(15);
    expect((await budgets()).some((b) => b.key === "purge_backlog")).toBe(true);
    await purgeViews(env(), NOW, { batch: 5, maxBatches: 2 });
    await purgeViews(env(), NOW, { batch: 5, maxBatches: 2 });
    await purgeViews(env(), NOW, { batch: 5, maxBatches: 2 });
    expect((await budgets()).filter((b) => b.key.startsWith("bud:")).length).toBe(0);
    expect((await budgets()).some((b) => b.key === "purge_backlog")).toBe(false);
  });

  it("a_run_that_finishes_leaves_no_backlog_marker", async () => {
    await addEvent(NOW - 30 * DAY);
    await purgeViews(env(), NOW);
    expect((await budgets()).some((b) => b.key === "purge_backlog")).toBe(false);
  });

  it("deletes_in_bounded_batches_and_clears_a_large_backlog", async () => {
    const stmts = [];
    for (let i = 0; i < 2500; i++) {
      stmts.push(
        DB.prepare(
          "INSERT INTO view_events (ts, page, src_kind, bot_class, reason) VALUES (?, 'home', 'd', 'h', 'none')",
        ).bind(NOW - 30 * DAY - i),
      );
    }
    await DB.batch(stmts);
    await purgeViews(env(), NOW);
    expect(await rows()).toEqual([]);
  });

  it("scheduled_runs_all_three_kinds_and_the_click_purge", async () => {
    await addEvent(NOW - 8 * DAY);
    await addEvent(NOW);
    await DB.prepare("DELETE FROM click_events").run();
    await DB.prepare("INSERT INTO click_events (ts, link_id) VALUES (?, 'example-one')")
      .bind(Date.now() - 200 * DAY)
      .run();
    const pending: Promise<unknown>[] = [];
    const ctx = { waitUntil: (p: Promise<unknown>) => void pending.push(p) } as unknown as ExecutionContext;
    // The handler uses the real clock; drive it with rows relative to it.
    await DB.prepare("DELETE FROM view_events").run();
    const now = Date.now();
    await addEvent(now - 8 * DAY);
    await addEvent(now);
    await markRolled(new Date(now - DAY).toISOString().slice(0, 10));
    await addSeen(new Date(now - DAY).toISOString().slice(0, 10), "aaaaaaaa");
    await addSeen(new Date(now).toISOString().slice(0, 10), "bbbbbbbb");
    await addMeta(`bud:${padHour(Math.floor(now / HOUR) - 100)}:pv`);
    await addMeta(`bud:${padHour(Math.floor(now / HOUR))}:pv`);
    await worker.scheduled({} as ScheduledController, env(), ctx);
    await Promise.all(pending);
    expect((await rows()).map((r) => r.ts)).toEqual([now]);
    expect((await seen()).map((x) => x.h)).toEqual(["bbbbbbbb"]);
    // Only the budget counters are expired; the rollup heartbeat keys are state.
    expect((await budgets()).map((b) => b.key).filter((k) => k.startsWith("bud:"))).toEqual([`bud:${padHour(Math.floor(now / HOUR))}:_all:pv`]);
    expect((await budgets()).some((b) => b.key === "rollup_last_ok")).toBe(true);
    const clicks = await DB.prepare("SELECT COUNT(*) AS n FROM click_events").first<{ n: number }>();
    expect(clicks?.n).toBe(0);
  });

  it("click_purge_still_runs_when_the_view_purge_fails_and_nothing_throws", async () => {
    await DB.prepare("DELETE FROM click_events").run();
    await DB.prepare("INSERT INTO click_events (ts, link_id) VALUES (?, 'example-one')")
      .bind(Date.now() - 200 * DAY)
      .run();
    // Break only the view tables: dropping would leak across tests, so fail
    // on the statement text instead.
    const failing = new Proxy(DB, {
      get(t, p) {
        if (p === "prepare") {
          return (q: string) => {
            if (/view_|visitor_seen/.test(q)) throw new Error("view tables unavailable");
            return t.prepare(q);
          };
        }
        const v = Reflect.get(t, p, t);
        return typeof v === "function" ? v.bind(t) : v;
      },
    });
    const pending: Promise<unknown>[] = [];
    const ctx = { waitUntil: (p: Promise<unknown>) => void pending.push(p) } as unknown as ExecutionContext;
    await worker.scheduled({} as ScheduledController, { ...env(), DB: failing as D1Database }, ctx);
    await expect(Promise.all(pending)).resolves.toBeDefined();
    const clicks = await DB.prepare("SELECT COUNT(*) AS n FROM click_events").first<{ n: number }>();
    expect(clicks?.n).toBe(0);
  });

  it("view_purge_still_runs_when_the_click_purge_fails", async () => {
    const now = Date.now();
    await addEvent(now - 8 * DAY);
    const failing = new Proxy(DB, {
      get(t, p) {
        if (p === "prepare") {
          return (q: string) => {
            if (/click_events/.test(q)) throw new Error("click table unavailable");
            return t.prepare(q);
          };
        }
        const v = Reflect.get(t, p, t);
        return typeof v === "function" ? v.bind(t) : v;
      },
    });
    const pending: Promise<unknown>[] = [];
    const ctx = { waitUntil: (p: Promise<unknown>) => void pending.push(p) } as unknown as ExecutionContext;
    await worker.scheduled({} as ScheduledController, { ...env(), DB: failing as D1Database }, ctx);
    await Promise.all(pending);
    expect(await rows()).toEqual([]);
  });
});

void testEnv;
