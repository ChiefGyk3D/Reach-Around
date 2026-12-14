// SPDX-License-Identifier: Apache-2.0
// Test support for the split counter tables (issue #1213, docs/design/baseline-reset-2026-12.md).
//
// The old chain kept every counter in one table, `counters (key, day, count)`, and the page-view hourly
// counters in `view_meta` as `bud:<hour>:<site>:<class>` and `cap:<hour>:<site>:<hash>` text. Many tests
// speak that key vocabulary. These helpers translate a legacy key and day to the table that now holds the
// row, so a test still names "the click ceiling day row of site links" and reads or writes the real
// table. The translation is the documented mapping, and test/counters_adapter.test.ts proves it.
import type { D1Database } from "@cloudflare/workers-types";

const SITE = "[a-z0-9][a-z0-9-]{0,19}";
const HEX40 = "[0-9a-f]{40}";

/** A legacy counter key and day as the row of the table that holds it now. */
type Target =
  | { table: "click_ceiling"; site: string; day: string; kind: string; slot: string }
  | { table: "click_setup_flag"; day: string }
  | { table: "token_claim"; day: string; kind: string; id: string }
  | { table: "mint_site_hour"; site: string; day: string; hour: number }
  | { table: "view_lane"; site: string; day: string; lane: string }
  | { table: "budget_use"; key: string; period: string };

export function target(key: string, day: string): Target {
  let m: RegExpExecArray | null;
  if ((m = new RegExp(`^cwh-(${SITE})-(\\d\\d)$`).exec(key))) return { table: "click_ceiling", site: m[1]!, day, kind: "hour", slot: m[2]! };
  if ((m = new RegExp(`^cwl-([uv])-(${SITE})$`).exec(key))) return { table: "click_ceiling", site: m[2]!, day, kind: "lane", slot: m[1]! };
  if ((m = new RegExp(`^cw-(${SITE})$`).exec(key))) return { table: "click_ceiling", site: m[1]!, day, kind: "day", slot: "" };
  if ((m = new RegExp(`^cd-(${SITE})$`).exec(key))) return { table: "click_ceiling", site: m[1]!, day, kind: "drop", slot: "" };
  if ((m = new RegExp(`^cf-(${SITE})_(.{1,40})$`).exec(key))) return { table: "click_ceiling", site: m[1]!, day, kind: "first", slot: m[2]! };
  if (key === "cs-bad") return { table: "click_setup_flag", day };
  if ((m = new RegExp(`^(jt|pw|ts)-(${HEX40})$`).exec(key))) return { table: "token_claim", day, kind: m[1]!, id: m[2]! };
  if ((m = new RegExp(`^mp-(${SITE})$`).exec(key))) return { table: "mint_site_hour", site: m[1]!, day: day.slice(0, 10), hour: Number(day.slice(11, 13) || 0) };
  if ((m = new RegExp(`^pvl-([uv])-(${SITE})$`).exec(key))) return { table: "view_lane", site: m[2]!, day, lane: m[1]! };
  return { table: "budget_use", key, period: day };
}

/** The current count of a legacy counter key and day; 0 when there is no row. */
export async function counterGet(db: D1Database, key: string, day: string): Promise<number> {
  const t = target(key, day);
  let row: { n: number } | null;
  switch (t.table) {
    case "click_ceiling":
      row = await db.prepare("SELECT n FROM click_ceiling WHERE site = ?1 AND day = ?2 AND kind = ?3 AND slot = ?4").bind(t.site, t.day, t.kind, t.slot).first();
      break;
    case "click_setup_flag":
      row = await db.prepare("SELECT n FROM click_setup_flag WHERE day = ?1").bind(t.day).first();
      break;
    case "token_claim":
      row = await db.prepare("SELECT 1 AS n FROM token_claim WHERE day = ?1 AND kind = ?2 AND id = ?3").bind(t.day, t.kind, t.id).first();
      break;
    case "mint_site_hour":
      row = await db.prepare("SELECT n FROM mint_site_hour WHERE site = ?1 AND day = ?2 AND hour = ?3").bind(t.site, t.day, t.hour).first();
      break;
    case "view_lane":
      row = await db.prepare("SELECT n FROM view_lane WHERE site = ?1 AND day = ?2 AND lane = ?3").bind(t.site, t.day, t.lane).first();
      break;
    default:
      row = await db.prepare("SELECT n FROM budget_use WHERE key = ?1 AND period = ?2").bind(t.key, t.period).first();
  }
  return row?.n ?? 0;
}

/** Statement that sets a legacy counter key and day to `n` (a claim row has no count: it is just present). */
export function counterSetStatement(db: D1Database, key: string, day: string, n: number): D1PreparedStatement {
  const t = target(key, day);
  switch (t.table) {
    case "click_ceiling":
      return db.prepare("INSERT INTO click_ceiling (site, day, kind, slot, n) VALUES (?1, ?2, ?3, ?4, ?5) ON CONFLICT (site, day, kind, slot) DO UPDATE SET n = ?5").bind(t.site, t.day, t.kind, t.slot, n);
    case "click_setup_flag":
      return db.prepare("INSERT INTO click_setup_flag (day, n) VALUES (?1, ?2) ON CONFLICT (day) DO UPDATE SET n = ?2").bind(t.day, n);
    case "token_claim":
      return db.prepare("INSERT INTO token_claim (day, kind, id) VALUES (?1, ?2, ?3) ON CONFLICT (day, kind, id) DO NOTHING").bind(t.day, t.kind, t.id);
    case "mint_site_hour":
      return db.prepare("INSERT INTO mint_site_hour (site, day, hour, n) VALUES (?1, ?2, ?3, ?4) ON CONFLICT (site, day, hour) DO UPDATE SET n = ?4").bind(t.site, t.day, t.hour, n);
    case "view_lane":
      return db.prepare("INSERT INTO view_lane (site, day, lane, n) VALUES (?1, ?2, ?3, ?4) ON CONFLICT (site, day, lane) DO UPDATE SET n = ?4").bind(t.site, t.day, t.lane, n);
    default:
      return db.prepare("INSERT INTO budget_use (key, period, n) VALUES (?1, ?2, ?3) ON CONFLICT (key, period) DO UPDATE SET n = ?3").bind(t.key, t.period, n);
  }
}

export async function counterSet(db: D1Database, key: string, day: string, n: number): Promise<void> {
  await counterSetStatement(db, key, day, n).run();
}

/** Statement that deletes a legacy counter key and day. */
export function counterDeleteStatement(db: D1Database, key: string, day: string): D1PreparedStatement {
  const t = target(key, day);
  switch (t.table) {
    case "click_ceiling":
      return db.prepare("DELETE FROM click_ceiling WHERE site = ?1 AND day = ?2 AND kind = ?3 AND slot = ?4").bind(t.site, t.day, t.kind, t.slot);
    case "click_setup_flag":
      return db.prepare("DELETE FROM click_setup_flag WHERE day = ?1").bind(t.day);
    case "token_claim":
      return db.prepare("DELETE FROM token_claim WHERE day = ?1 AND kind = ?2 AND id = ?3").bind(t.day, t.kind, t.id);
    case "mint_site_hour":
      return db.prepare("DELETE FROM mint_site_hour WHERE site = ?1 AND day = ?2 AND hour = ?3").bind(t.site, t.day, t.hour);
    case "view_lane":
      return db.prepare("DELETE FROM view_lane WHERE site = ?1 AND day = ?2 AND lane = ?3").bind(t.site, t.day, t.lane);
    default:
      return db.prepare("DELETE FROM budget_use WHERE key = ?1 AND period = ?2").bind(t.key, t.period);
  }
}

/** Every table the old `counters` table became. */
export const COUNTER_TABLES = ["budget_use", "token_claim", "mint_site_hour", "view_lane", "click_ceiling", "click_setup_flag"] as const;

/** The statements that empty every table the old `counters` table became (for a db.batch list). */
export function clearCountersStatements(db: D1Database): D1PreparedStatement[] {
  return COUNTER_TABLES.map((t) => db.prepare(`DELETE FROM ${t}`));
}

/** The number of rows in every table the old `counters` table became, together. */
export async function counterTotal(db: D1Database): Promise<number> {
  const rows = await db.batch(COUNTER_TABLES.map((t) => db.prepare(`SELECT COUNT(*) AS n FROM ${t}`)));
  return rows.reduce((sum, r) => sum + ((r.results[0] as { n: number }).n ?? 0), 0);
}

/** Empty every table the old `counters` table became. */
export async function clearCounters(db: D1Database): Promise<void> {
  await db.batch(COUNTER_TABLES.map((t) => db.prepare(`DELETE FROM ${t}`)));
}

export interface CounterRow {
  key: string;
  day: string;
  count: number;
}

/** All counter rows in the old key vocabulary, sorted by key then day. A claim row has count 1. */
export async function counterRows(db: D1Database): Promise<CounterRow[]> {
  const q = async <T>(sql: string) => (await db.prepare(sql).all<T>()).results;
  const out: CounterRow[] = [];
  for (const r of await q<{ key: string; period: string; n: number }>("SELECT key, period, n FROM budget_use")) out.push({ key: r.key, day: r.period, count: r.n });
  for (const r of await q<{ day: string; kind: string; id: string }>("SELECT day, kind, id FROM token_claim")) out.push({ key: `${r.kind}-${r.id}`, day: r.day, count: 1 });
  for (const r of await q<{ site: string; day: string; hour: number; n: number }>("SELECT site, day, hour, n FROM mint_site_hour"))
    out.push({ key: `mp-${r.site}`, day: `${r.day}T${String(r.hour).padStart(2, "0")}`, count: r.n });
  for (const r of await q<{ site: string; day: string; lane: string; n: number }>("SELECT site, day, lane, n FROM view_lane")) out.push({ key: `pvl-${r.lane}-${r.site}`, day: r.day, count: r.n });
  for (const r of await q<{ site: string; day: string; kind: string; slot: string; n: number }>("SELECT site, day, kind, slot, n FROM click_ceiling")) {
    const key = r.kind === "day" ? `cw-${r.site}` : r.kind === "drop" ? `cd-${r.site}` : r.kind === "hour" ? `cwh-${r.site}-${r.slot}` : r.kind === "lane" ? `cwl-${r.slot}-${r.site}` : `cf-${r.site}_${r.slot}`;
    out.push({ key, day: r.day, count: r.n });
  }
  for (const r of await q<{ day: string; n: number }>("SELECT day, n FROM click_setup_flag")) out.push({ key: "cs-bad", day: r.day, count: r.n });
  return out.sort((a, b) => (a.key < b.key ? -1 : a.key > b.key ? 1 : a.day < b.day ? -1 : a.day > b.day ? 1 : 0));
}

/** Rows whose legacy key starts with `prefix`. */
export async function counterRowsLike(db: D1Database, prefix: string): Promise<CounterRow[]> {
  return (await counterRows(db)).filter((r) => r.key.startsWith(prefix));
}

// ---- the page-view hourly counters (they were view_meta text keys)

const HOUR_MS = 3_600_000;

/** Hour number as an eight-digit, zero-padded string: the hour part of a legacy `bud:`/`cap:` key. */
export function padHour(hour: number): string {
  return String(Math.max(0, Math.trunc(hour))).padStart(8, "0");
}

/** A UTC hour number (hours since 1970) as the (day, hour of the day) the hourly tables are keyed by. */
export function hourParts(hourNo: number): { day: string; hour: number } {
  const ms = hourNo * HOUR_MS;
  return { day: new Date(ms).toISOString().slice(0, 10), hour: new Date(ms).getUTCHours() };
}

/** The hour number of an eight-digit padded legacy hour. */
const fromPad = (pad: string): number => Number(pad);

/** The row a legacy `bud:<hour>:<site|_all>:<class>` or `cap:<hour>:<site|_all>:<hash>` key is now. */
export function hourlyTarget(key: string): { table: "view_budget" | "view_budget_all" | "view_cap" | "view_cap_all"; site: string | null; day: string; hour: number; col: string; value: string } {
  const m = /^(bud|cap):(\d{8}):(_all|[a-z0-9][a-z0-9-]{0,19}):(.+)$/.exec(key);
  if (m === null) throw new Error(`not an hourly counter key: ${key}`);
  const { day, hour } = hourParts(fromPad(m[2]!));
  const all = m[3] === "_all";
  const table = m[1] === "bud" ? (all ? "view_budget_all" : "view_budget") : all ? "view_cap_all" : "view_cap";
  return { table, site: all ? null : m[3]!, day, hour, col: m[1] === "bud" ? "cls" : "cap", value: m[4]! };
}

/** Statement that sets an hourly counter given by its legacy key. */
export function hourlySetStatement(db: D1Database, key: string, n: number): D1PreparedStatement {
  const t = hourlyTarget(key);
  if (t.site === null) {
    return db.prepare(`INSERT INTO ${t.table} (day, hour, ${t.col}, n) VALUES (?1, ?2, ?3, ?4) ON CONFLICT (day, hour, ${t.col}) DO UPDATE SET n = ?4`).bind(t.day, t.hour, t.value, n);
  }
  return db.prepare(`INSERT INTO ${t.table} (site, day, hour, ${t.col}, n) VALUES (?1, ?2, ?3, ?4, ?5) ON CONFLICT (site, day, hour, ${t.col}) DO UPDATE SET n = ?5`).bind(t.site, t.day, t.hour, t.value, n);
}

export async function hourlySet(db: D1Database, key: string, n: number): Promise<void> {
  await hourlySetStatement(db, key, n).run();
}

/** The count of an hourly counter given by its legacy key; 0 when absent. */
export async function hourlyGet(db: D1Database, key: string): Promise<number> {
  const t = hourlyTarget(key);
  const row =
    t.site === null
      ? await db.prepare(`SELECT n FROM ${t.table} WHERE day = ?1 AND hour = ?2 AND ${t.col} = ?3`).bind(t.day, t.hour, t.value).first<{ n: number }>()
      : await db.prepare(`SELECT n FROM ${t.table} WHERE site = ?1 AND day = ?2 AND hour = ?3 AND ${t.col} = ?4`).bind(t.site, t.day, t.hour, t.value).first<{ n: number }>();
  return row?.n ?? 0;
}

/** Every hourly counter in the old vocabulary, sorted by key. */
export async function hourlyRows(db: D1Database): Promise<Array<{ key: string; n: number }>> {
  const q = async <T>(sql: string) => (await db.prepare(sql).all<T>()).results;
  const pad = (day: string, hour: number) => String(Math.trunc(Date.parse(`${day}T00:00:00Z`) / HOUR_MS) + hour).padStart(8, "0");
  const out: Array<{ key: string; n: number }> = [];
  for (const r of await q<{ site: string; day: string; hour: number; cls: string; n: number }>("SELECT site, day, hour, cls, n FROM view_budget")) out.push({ key: `bud:${pad(r.day, r.hour)}:${r.site}:${r.cls}`, n: r.n });
  for (const r of await q<{ day: string; hour: number; cls: string; n: number }>("SELECT day, hour, cls, n FROM view_budget_all")) out.push({ key: `bud:${pad(r.day, r.hour)}:_all:${r.cls}`, n: r.n });
  for (const r of await q<{ site: string; day: string; hour: number; cap: string; n: number }>("SELECT site, day, hour, cap, n FROM view_cap")) out.push({ key: `cap:${pad(r.day, r.hour)}:${r.site}:${r.cap}`, n: r.n });
  for (const r of await q<{ day: string; hour: number; cap: string; n: number }>("SELECT day, hour, cap, n FROM view_cap_all")) out.push({ key: `cap:${pad(r.day, r.hour)}:_all:${r.cap}`, n: r.n });
  return out.sort((a, b) => (a.key < b.key ? -1 : a.key > b.key ? 1 : 0));
}

/** Empty the four hourly counter tables. */
export async function clearHourly(db: D1Database): Promise<void> {
  await db.batch(["view_budget", "view_budget_all", "view_cap", "view_cap_all"].map((t) => db.prepare(`DELETE FROM ${t}`)));
}
