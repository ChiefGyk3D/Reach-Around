// SPDX-License-Identifier: Apache-2.0
import { GRACE_HOURS, utcDay } from "./clickfunnel";
import { meterOf } from "./d1budget";
import { assertLeadsSeparated } from "./kit/separation";
import { statsKey, type PublicEnv } from "./public";
import { loadSites, type SitesEnv } from "./sites";
import { graceMs, minCell } from "./viewrollup";

const DAY = 86400000;
const WINDOWS = [7, 30] as const;

interface StatsEnv extends PublicEnv, SitesEnv {
  DB: D1Database;
  LEADS_DB?: D1Database;
  MIN_CELL?: string;
  ROLLUP_GRACE_HOURS?: string;
}

// Match funnel/floor.py _suppress, including the first movable row in
// descending order. All report labels here are ASCII and none are pinned.
export function floorCells(cells: Map<string, number>, floor: number) {
  const rows = [...cells].filter(([, n]) => n > 0)
    .sort(([a, x], [b, y]) => y - x || (a < b ? -1 : a > b ? 1 : 0));
  const shown = rows.filter(([, n]) => n >= floor);
  const hidden = rows.filter(([, n]) => n < floor);
  const dropped = hidden.length > 0 && !shown.length;
  if (hidden.length && shown.length) hidden.push(shown.shift()!);
  const other = dropped ? 0 : hidden.reduce((sum, [, n]) => sum + n, 0);
  return { shown, other, hidden_rows: hidden.length, dropped };
}

// One marginal at a time. No page, link, lead or joint country/source
// dimensions cross the D1 boundary. Match the report's _source_label.
const SOURCE = `CASE src_kind WHEN 'd' THEN '(direct)' WHEN 'i' THEN '(internal)'
  WHEN 'u' THEN 'utm:' || src WHEN 'o' THEN '(other)' ELSE coalesce(nullif(src,''),'(unknown)') END`;

// The report attributes unscoped kit events to links only. Prove separation
// immediately before the single aggregate read for both windows.
async function kitCounts(env: StatsEnv, end: number) {
  if (!env.LEADS_DB) return null;
  await assertLeadsSeparated(env, { meter: meterOf(env.DB) });
  return env.LEADS_DB.prepare(
    `SELECT count(CASE WHEN ts >= ?1 THEN 1 END) AS "7", count(*) AS "30"
     FROM kit_events WHERE kind = 'view' AND ts >= ?2 AND ts < ?3`,
  ).bind(end - 7 * DAY, end - 30 * DAY, end).first<Record<7 | 30, number>>();
}

async function windowStats(
  env: StatsEnv, site: string, end: number, days: number, floor: number, kit: number | undefined,
) {
  const start = end - days * DAY;
  const range = [site, utcDay(start), utcDay(end)];
  const query = (sql: string) => env.DB.prepare(sql).bind(...range);
  const where = "site = ?1 AND day >= ?2 AND day < ?3 AND bot_class = 'h'";
  const marginal = (label: string) => query(
    `SELECT ${label} AS label, sum(views) AS n FROM view_daily WHERE ${where} GROUP BY 1`,
  );
  const [status, hourly, countries, sources] = await env.DB.batch<Record<string, unknown>>([
    query(`SELECT count(*) AS days FROM analytics_coverage c
      JOIN click_seal s ON s.day = c.day AND s.site = ?1
      WHERE c.day >= ?2 AND c.day < ?3 AND c.hours = 'oooooooooooooooooooooooo'
      AND NOT EXISTS (SELECT 1 FROM view_budget b WHERE b.site = ?1 AND b.day = c.day
        AND NOT EXISTS (SELECT 1 FROM view_rollup_log l WHERE l.site = b.site AND l.day = b.day))`),
    query(`SELECT coalesce(sum(clicks),0) AS clicks FROM view_hour_daily WHERE ${where}`),
    marginal("country"), marginal(SOURCE),
  ]);
  const cells = (result: D1Result) => new Map(
    (result.results as { label: string; n: number }[]).map(({ label, n }) => [label, n]),
  );
  const byCountry = cells(countries);
  const views = [...byCountry.values()].reduce((sum, n) => sum + n, 0);
  const complete = status.results[0].days === days;
  const count = (n: number) => n >= floor || (complete && n === 0) ? n : null;
  return {
    coverage: complete ? "complete" : "partial",
    views: count(views),
    clicks: count(hourly.results[0].clicks as number),
    kit_views: kit === undefined ? null : count(kit),
    countries: floorCells(byCountry, floor).shown.slice(0, 5),
    sources: floorCells(cells(sources), floor).shown.slice(0, 5),
  };
}

/** Closed UTC days keep as_of stable on quiet runs. Store the digest on
 * the value itself so writes cannot leave behind a separate hash key. */
export async function renderStats(env: StatsEnv, now: number): Promise<number> {
  if (!env.PUB) return 0;
  const grace = Math.max(GRACE_HOURS * 3600000, graceMs(env.ROLLUP_GRACE_HOURS));
  const end = Math.floor((now - grace) / DAY) * DAY;
  let writes = 0;
  for (const site of loadSites(env).sites) {
    const floor = Math.max(5, site.minCell ?? minCell(env.MIN_CELL));
    const kit = site.id === "links" ? await kitCounts(env, end) : null;
    const windows: Record<string, Awaited<ReturnType<typeof windowStats>>> = {};
    for (const days of WINDOWS) windows[days] = await windowStats(env, site.id, end, days, floor, kit?.[days]);
    const body = JSON.stringify({ as_of: end / 1000, sampled: false, windows });
    const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(body));
    const hash = [...new Uint8Array(digest)].map(b => b.toString(16).padStart(2, "0")).join("");
    const key = statsKey(site.id);
    const old = await env.PUB.getWithMetadata<{ hash: string }>(key);
    if (old.metadata?.hash === hash) continue;
    await env.PUB.put(key, body, { metadata: { hash } });
    writes++;
  }
  return writes;
}
