// SPDX-License-Identifier: Apache-2.0
import { GRACE_HOURS, utcDay } from "./clickfunnel";
import { meterOf } from "./d1budget";
import { assertLeadsSeparated } from "./kit/separation";
import { statsKey, statsPolicy, type StatsMetadata, type PublicEnv } from "./public";
import { loadSites, type Site, type SitesEnv } from "./sites";
import { allowFor, graceMs } from "./viewrollup";

const DAY = 86400000;

interface StatsEnv extends PublicEnv, SitesEnv {
  DB: D1Database;
  LEADS_DB?: D1Database;
  MIN_CELL?: string;
  UTM_ALLOWLIST?: string;
  ROLLUP_GRACE_HOURS?: string;
}

// Match funnel/floor.py _suppress, including the first movable row in
// descending order. All report labels here are ASCII and none are pinned.
export function floorCells(cells: Map<string, number>, floor: number, people = cells) {
  const rows = [...cells].filter(([, n]) => n > 0)
    .sort(([a, x], [b, y]) => y - x || (a < b ? -1 : a > b ? 1 : 0));
  const eligible = ([label, n]: [string, number]) => n >= floor && (people.get(label) ?? 0) >= floor;
  const shown = rows.filter(eligible);
  const hidden = rows.filter(row => !eligible(row));
  const dropped = hidden.length > 0 && !shown.length;
  if (hidden.length && shown.length) hidden.push(shown.shift()!);
  const other = dropped ? 0 : hidden.reduce((sum, [, n]) => sum + n, 0);
  return { shown, other, hidden_rows: hidden.length, dropped };
}

// One marginal at a time. No page, link, lead or joint country/source
// dimensions cross the D1 boundary. Fold before grouping daily audiences.
const SOURCE = `CASE WHEN src_kind = 'd' THEN '(direct)' WHEN src_kind = 'i' THEN '(internal)'
  WHEN src_kind IN ('u','r') AND src IN (SELECT value FROM json_each(?4))
    THEN CASE WHEN src_kind = 'u' THEN 'utm:' || src ELSE src END
  ELSE 'other' END`;

// The report attributes unscoped kit events to links only. Prove separation
// immediately before the aggregate read.
async function kitViews(env: StatsEnv, start: number, end: number, floor: number) {
  if (!env.LEADS_DB) return null;
  await assertLeadsSeparated(env, { meter: meterOf(env.DB) });
  const row = await env.LEADS_DB.prepare(
    `SELECT count(*) AS views FROM kit_events WHERE kind = 'view' AND ts >= ?1 AND ts < ?2
     HAVING count(DISTINCT lead_id) >= ?3`,
  ).bind(start, end, floor).first<{ views: number }>();
  return row?.views ?? null;
}

async function monthStats(env: StatsEnv, site: Site, start: number, end: number, floor: number) {
  const range = [site.id, utcDay(start), utcDay(end)];
  const query = (sql: string, ...args: string[]) => env.DB.prepare(sql).bind(...range, ...args);
  const where = "site = ?1 AND day >= ?2 AND day < ?3 AND bot_class = 'h'";
  // Uniques reset daily. The largest daily audience is a lower bound for
  // the month, whereas adding daily audiences can count return visits.
  const aggregate = (label: string, ...args: string[]) => query(
    `SELECT label, sum(n) AS views, max(u) AS people FROM (
       SELECT ${label} AS label, day, sum(views) AS n, sum(uniques) AS u
       FROM view_daily WHERE ${where} GROUP BY 1, 2
     ) GROUP BY label`, ...args,
  );
  const [status, hourly, totals, countries, sources] = await env.DB.batch<Record<string, unknown>>([
    query(`SELECT count(*) AS days FROM analytics_coverage c
      JOIN click_seal s ON s.day = c.day AND s.site = ?1
      WHERE c.day >= ?2 AND c.day < ?3 AND c.hours = 'oooooooooooooooooooooooo'
      AND NOT EXISTS (SELECT 1 FROM view_budget b WHERE b.site = ?1 AND b.day = c.day
        AND NOT EXISTS (SELECT 1 FROM view_rollup_log l WHERE l.site = b.site AND l.day = b.day))
      AND NOT EXISTS (SELECT 1 FROM view_events e WHERE e.site = ?1
        AND e.ts >= unixepoch(c.day) * 1000 AND e.ts < (unixepoch(c.day) + 86400) * 1000
        AND NOT EXISTS (SELECT 1 FROM view_rollup_log l WHERE l.site = ?1 AND l.day = c.day))`),
    query(`SELECT coalesce(sum(clicks),0) AS clicks FROM view_hour_daily WHERE ${where}`),
    aggregate("'total'"), aggregate("country"), aggregate(SOURCE, JSON.stringify(allowFor(env, site))),
  ]);
  if (status.results[0].days !== (end - start) / DAY) return null;
  const top = (result: D1Result) => {
    const rows = result.results as { label: string; views: number; people: number }[];
    const views = new Map(rows.map(row => [row.label, row.views]));
    const people = new Map(rows.map(row => [row.label, row.people]));
    return floorCells(views, floor, people).shown.slice(0, 5);
  };
  const total = totals.results[0] as { views: number; people: number } | undefined;
  const views = total && total.people >= floor && total.views >= floor ? total.views : null;
  // The hourly click rollup has no distinct clickers. Require both the
  // same month's view audience and the existing click count floor.
  const clicks = hourly.results[0].clicks as number;
  return {
    coverage: "complete",
    views,
    clicks: views !== null && clicks >= floor ? clicks : null,
    kit_views: site.id === "links" ? await kitViews(env, start, end, floor) : null,
    countries: top(countries),
    sources: top(sources),
  };
}

export async function renderStats(env: StatsEnv, now: number): Promise<number> {
  const pub = env.PUB;
  if (!pub) return 0;
  const date = new Date(now);
  const end = Date.UTC(date.getUTCFullYear(), date.getUTCMonth(), 1);
  const grace = Math.max(GRACE_HOURS * 3600000, graceMs(env.ROLLUP_GRACE_HOURS));
  if (now < end + grace) return 0;
  const start = Date.UTC(date.getUTCFullYear(), date.getUTCMonth() - 1, 1);
  const period = utcDay(start).slice(0, 7);
  let writes = 0;
  for (const site of loadSites(env).sites) {
    const key = statsKey(site.id);
    const published = async () => {
      const old = await pub.getWithMetadata<StatsMetadata>(key);
      return old.value !== null && (old.metadata?.period ?? "") >= period;
    };
    if (await published()) continue;
    const { floor, digest } = await statsPolicy(site, env.MIN_CELL, env.UTM_ALLOWLIST);
    const stats = await monthStats(env, site, start, end, floor);
    if (!stats) continue;
    const body = JSON.stringify({ period, as_of: end / 1000, sampled: false, ...stats });
    // Recheck after D1. KV has no compare-and-set, so a narrow race
    // remains between read and put, accepted as Low with hourly cron.
    if (await published()) continue;
    await pub.put(key, body, { metadata: { period, digest } });
    writes++;
  }
  return writes;
}
