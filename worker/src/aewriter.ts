// SPDX-License-Identifier: Apache-2.0
import { DAY_KEEP_DAYS, DIRECT, NONE, OTHER, utcDay } from "./clickfunnel";
import { meterOf } from "./d1budget";
import { DEFAULT_KEEP_DAYS } from "./retention";
import { loadSites, type Site, type SitesEnv } from "./sites";
import { effectiveKeepDays, keepDays } from "./viewretention";
import { minCell } from "./viewrollup";

export interface HourlyEnv extends SitesEnv {
  DB: D1Database;
  AE_EVENTS_DATASET?: AnalyticsEngineDataset;
  AE_EVENTS?: string;
  MIN_CELL?: string;
  RAW_KEEP_DAYS?: string;
}

const HOUR = 3600000;
const DAY = 24 * HOUR;
const LIMIT = 250;
const LEASE_MS = 15 * 60_000;
const BLOBS = ["dimension", "value", "time"] as const;
type Dimension = "bot_class" | "source" | "country" | "landing" | "hop";
interface Row {
  ts: number;
  site: string;
  dimension: Dimension;
  value: string;
  n: number;
}
interface Cursor {
  slot: string;
  closed: number;
  ts: number;
  last_cell: string;
  pending_from: number | null;
  claimed_at: number | null;
}

// Raw event timestamps are already UTC hours. No link or page participates
// in grouping, and each click axis has its own marginal, never a join.
const readCells = `
  SELECT ts, site, 'bot_class' AS dimension, bot_class AS value, count(*) AS n
    FROM view_events WHERE ts >= ?1 AND ts < ?2 GROUP BY ts, site, bot_class
  UNION ALL
  SELECT ts, site, 'source', coalesce(src, 'direct'), count(*)
    FROM click_events WHERE ts >= ?1 AND ts < ?2 GROUP BY ts, site, coalesce(src, 'direct')`;

// Sum across destinations before applying the floor. Each axis is an
// independent marginal, and a seal is required for this exact site and day.
const readDaily = (["country", "landing", "hop"] as const).map(axis => `
  SELECT unixepoch(day)*1000 AS ts, site, '${axis}' AS dimension, ${axis} AS value, sum(clicks) AS n
    FROM click_${axis}_daily JOIN click_seal USING (site, day)
    WHERE site = ?1 AND day >= ?2 AND day < ?3 GROUP BY day, site, ${axis}`).join(" UNION ALL ");

function allowed(site: Site, { dimension, value }: Row): boolean {
  switch (dimension) {
    case "bot_class": return ["h", "v", "a", "s"].includes(value);
    case "country": return /^[A-Z]{2}$/.test(value);
    case "source": return !!site.sources && (value === DIRECT || site.sources.includes(value));
    case "landing": return !!site.landings && (value === NONE || site.landings.includes(value));
    case "hop": return !!site.hops && (value === NONE || site.hops.includes(value));
    default: return false;
  }
}

function fold(rows: Row[], sites: Map<string, Site>, env: HourlyEnv, now: number) {
  const keep = keepDays(env.RAW_KEEP_DAYS);
  const cells = new Map<string, Row>();
  const floor = minCell(env.MIN_CELL);
  for (const row of rows) {
    const site = sites.get(row.site);
    if (!site || row.ts % HOUR !== 0) continue;
    if ((row.dimension === "bot_class" || row.dimension === "source") &&
        row.ts < now - effectiveKeepDays(keep, site.rawKeepDays) * DAY) continue;
    if (row.dimension === "source" && !site.sources) continue;
    if (row.dimension === "landing" && !site.landings) continue;
    if (row.dimension === "hop" && !site.hops) continue;
    const value = row.n >= (site.minCell ?? floor) && allowed(site, row) ? row.value : OTHER;
    const key = [row.ts, row.site, row.dimension, value].join("/");
    const prior = cells.get(key);
    if (prior) prior.n += row.n;
    else cells.set(key, { ...row, value });
  }
  return [...cells.values()].filter(row => row.n >= (sites.get(row.site)?.minCell ?? floor));
}

function cellKey(row: Row) {
  return [row.site, row.dimension, row.value].join("/");
}

// A missing coverage day already means no samples. Replace only the
// affected hours on existing days, including partial first and last days.
async function recordGap(db: D1Database, cursor: Cursor, start: number, end: number, ts: number, key: string) {
  const matches = "slot=?3 AND ts=?4 AND last_cell=?5 AND pending_from IS ?6 AND claimed_at IS ?7";
  const args = [cursor.slot, cursor.ts, cursor.last_cell, cursor.pending_from, cursor.claimed_at];
  const [, moved] = await db.batch([
    db.prepare(`
    WITH bounds AS (
      SELECT day, max(0, ?1 - unixepoch(day)/3600) AS lo,
             min(24, ?2 - unixepoch(day)/3600) AS hi
      FROM analytics_coverage WHERE day BETWEEN date(?1*3600,'unixepoch') AND date((?2-1)*3600,'unixepoch')
    )
    UPDATE analytics_coverage AS c SET hours = substr(hours,1,lo) ||
      substr('------------------------',1,hi-lo) || substr(hours,hi+1)
    FROM bounds AS b WHERE c.day=b.day AND EXISTS (SELECT 1 FROM ae_cursor WHERE ${matches})`)
      .bind(start / HOUR, end / HOUR, ...args),
    db.prepare(`UPDATE ae_cursor SET ts=?1, last_cell=?2, pending_from=NULL, claimed_at=NULL WHERE ${matches} RETURNING ts`)
      .bind(ts, key, ...args),
  ]);
  if (!moved.results.length) return false;
  cursor.ts = ts;
  cursor.last_cell = key;
  cursor.pending_from = null;
  cursor.claimed_at = null;
  return true;
}

export async function writeHourlyEvents(env: HourlyEnv, now: number): Promise<void> {
  if (env.AE_EVENTS === "0") return;
  const dataset = env.AE_EVENTS_DATASET;
  if (!dataset) return;
  const db = env.DB;
  const sites = new Map(loadSites(env).sites.map(site => [site.id, site]));
  if (!sites.size) return;
  const closed = Math.floor(now / HOUR) * HOUR;
  const oldest = Math.ceil((now - DEFAULT_KEEP_DAYS * DAY) / HOUR) * HOUR;
  const keep = keepDays(env.RAW_KEEP_DAYS);
  // One hourly cursor and coverage record serve all sites and both raw streams.
  // The cursor may skip an hour only once every site's purge window has passed
  // it, so the cutoff follows the LONGEST effective window. Rows of a site with
  // a shorter window are removed by its own purge and simply absent here.
  const longest = Math.max(...[...sites.values()].map(s => effectiveKeepDays(keep, s.rawKeepDays)));
  const hourlyCutoff = Math.ceil((now - longest * DAY) / HOUR) * HOUR;
  // Start at the first retained row. Once initialized, the cursor also
  // advances over empty hours, so an outage is visible even after purges.
  const today = Math.floor(now / DAY) * DAY;
  const firstDay = today - (DAY_KEEP_DAYS - 1) * DAY;
  const leaseStart = now - LEASE_MS;
  const idle = "NOT EXISTS (SELECT 1 FROM ae_cursor WHERE claimed_at >= ?3)";
  const [, , state] = await db.batch<Cursor>([
    db.prepare(`INSERT OR IGNORE INTO ae_cursor(slot, ts, last_cell)
      SELECT 'hour', (SELECT min(t) FROM (
        SELECT ?1 AS t UNION ALL SELECT min(ts) FROM view_events WHERE ts >= ?2
        UNION ALL SELECT min(ts) FROM click_events WHERE ts >= ?2
      )), '' WHERE NOT EXISTS (SELECT 1 FROM ae_cursor WHERE slot='hour') AND ${idle}`).bind(closed, oldest, leaseStart),
    // The funnel seals days in order per site. Never advance to today's
    // midnight just because yesterday's seal is still pending.
    db.prepare(`INSERT OR IGNORE INTO ae_cursor(slot, ts, last_cell)
      SELECT 'day/' || site, unixepoch(min(day))*1000, '' FROM click_seal
      WHERE day >= ?1 AND day < ?2 AND ${idle} GROUP BY site`).bind(utcDay(firstDay), utcDay(today), leaseStart),
    db.prepare(`SELECT slot, ts, last_cell, pending_from, claimed_at,
      CASE WHEN slot='hour' THEN ?1 ELSE
        (SELECT unixepoch(max(day))*1000 + ?2 FROM click_seal
         WHERE site=substr(slot,5) AND day < ?3) END AS closed
      FROM ae_cursor ORDER BY slot='hour' DESC, ts, slot`).bind(closed, DAY, utcDay(today)),
  ]);
  if (state.results.some(c => c.claimed_at !== null && c.claimed_at >= leaseStart)) return;
  let remaining = LIMIT;
  for (const cursor of state.results) {
    const { slot } = cursor;
    const daily = slot !== "hour";
    const site = slot.slice(4);
    if (daily && !sites.has(site)) continue;
    if (cursor.pending_from !== null) {
      const end = cursor.ts + (cursor.last_cell ? (daily ? DAY : HOUR) : 0);
      if (!await recordGap(db, cursor, cursor.pending_from, end, cursor.ts, cursor.last_cell)) return;
    }
    const cutoff = daily ? firstDay : hourlyCutoff;
    if (cursor.ts < cutoff && !await recordGap(db, cursor, cursor.ts, cutoff, cutoff, "")) return;

    // Bound each scan and leave the cursor at the first unfinished period.
    for (let page = 0; page < 10 && cursor.ts < cursor.closed && remaining > 0; page++) {
      if ((meterOf(db)?.remaining() ?? Infinity) < 3) return;
      const from = cursor.ts;
      const end = Math.min(from + (daily ? 7 : 1) * DAY, cursor.closed);
      const query = daily
        ? db.prepare(readDaily).bind(site, utcDay(from), utcDay(end))
        : db.prepare(readCells).bind(from, end);
      const { results } = await query.all<Row>();
      const cells = fold(results, sites, env, now)
        .filter(row => row.ts > cursor.ts || cellKey(row) > cursor.last_cell)
        .sort((a, b) => a.ts - b.ts || (cellKey(a) < cellKey(b) ? -1 : 1));
      const send = cells.slice(0, remaining);
      const last = send[send.length - 1];
      const partial = cells.length > remaining;
      const ts = partial ? last.ts : end;
      const key = partial ? cellKey(last) : "";
      // Claim a contiguous prefix atomically before any sends. A concurrent
      // invocation that read the same cursor loses this compare-and-swap.
      const claim = await db.prepare(
        "UPDATE ae_cursor SET ts=?, last_cell=?, pending_from=?, claimed_at=? " +
        "WHERE slot=? AND ts=? AND last_cell=? AND pending_from IS NULL RETURNING ts",
      ).bind(ts, key, send[0]?.ts ?? null, send.length ? now : null, slot, cursor.ts, cursor.last_cell).first();
      if (!claim) return;
      // A synchronous rejection must not prevent the rest of the claimed
      // prefix from being attempted. Leave the pending marker on any failure.
      let failed = false;
      for (const row of send) {
        const fields = {
          dimension: daily ? `${row.dimension}_day` : row.dimension,
          value: row.value,
          time: daily ? utcDay(row.ts) : new Date(row.ts).toISOString().slice(0, 13),
        };
        try {
          dataset.writeDataPoint({ indexes: [row.site], blobs: BLOBS.map(k => fields[k]), doubles: [row.n] });
        } catch {
          failed = true;
        }
      }
      if (failed) throw new Error("hourly analytics delivery failed");
      if (send.length) {
        await db.prepare(`UPDATE ae_cursor SET pending_from=NULL, claimed_at=NULL
          WHERE slot=? AND ts=? AND last_cell=? AND claimed_at=?`).bind(slot, ts, key, now).run();
      }
      cursor.ts = ts;
      cursor.last_cell = key;
      remaining -= send.length;
    }
  }
}
