// SPDX-License-Identifier: Apache-2.0

/** Probe each site's hourly acceptance counters before the day is sealed.
 * A missing counter is not a sample: leave the hourly health letter alone.
 * A seal allows raw rows to expire. Until then, even one surviving row rules
 * out total loss of that site's hour. Use the (site, ts) index for the probe.
 */
export function missingViewHours(
  db: D1Database,
  first: { day: string; hour: number },
  last: { day: string; hour: number },
): D1PreparedStatement {
  return db.prepare(
    "SELECT DISTINCT b.day, b.hour FROM view_budget b " +
      "WHERE (b.day, b.hour) >= (?1, ?2) AND (b.day, b.hour) <= (?3, ?4) " +
      "AND NOT EXISTS (SELECT 1 FROM view_rollup_log l WHERE l.site = b.site AND l.day = b.day) " +
      "AND NOT EXISTS (SELECT 1 FROM view_events e WHERE e.site = b.site " +
      "AND e.ts >= (unixepoch(b.day) + b.hour * 3600) * 1000 " +
      "AND e.ts < (unixepoch(b.day) + (b.hour + 1) * 3600) * 1000)",
  ).bind(first.day, first.hour, last.day, last.hour);
}
