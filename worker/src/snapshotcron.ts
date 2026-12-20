// SPDX-License-Identifier: Apache-2.0
/**
 * The hourly snapshot jobs (issue #1219): retention first, then the public JSON.
 *
 * Purge (runs whenever a snapshot database is bound, whether or not ingest is switched on,
 * because retention is a duty and not a feature):
 *  - owner rows past their expires_on;
 *  - YouTube rows (either database) fetched more than 29 days ago, until the owner holds
 *    YouTube Analytics and Reporting approval (owner decision, issue #1219);
 *  - import manifests past their expires_on, and the R2 object they name, removed before the
 *    manifest row so a failed delete is retried and never orphaned.
 *
 * Render (only with SNAPSHOTS_INGEST_ENABLED exactly "1"): v1/snapshots/public.json into PUB,
 * from the PUBLIC database alone. renderPublicSnapshots takes an env type that holds exactly
 * SNAPSHOTS_PUBLIC_DB and PUB: the owner database and every gated namespace are not in its type,
 * and publicRenderEnv builds that object from only those two bindings. The key is written
 * only when the content digest changed.
 */

import { DEFAULT_QUERY_BUDGET, meteredDb, meterOf, QueryMeter } from "./d1budget";
import { logEvent } from "./kit/log";
import { proveRole, type Destination } from "./snapshotdest";
import { ingestEnabled, type SnapshotsEnv } from "./snapshots";
import { addDays, DAY_MS, fmtStamp, SHA256, SLUG, utcDay, YOUTUBE_MAX_RETENTION_DAYS, YOUTUBE_PLATFORM } from "./snapshotspec";

export const SNAPSHOTS_KEY = "v1/snapshots/public.json";
export const RENDER_WINDOW_DAYS = 30;
export const MAX_SCAN_ROWS = 20_000;
export const MAX_RENDER_ROWS = 5000;
const MANIFEST_BATCH = 50; // Two bound parameters per pair, at most 100 per statement.
const MAX_MANIFEST_BATCHES = 100;
const MAX_RECONCILE_PAGES = 20;
const ORPHAN_GRACE_MS = 10 * 60_000;
const platformPattern = new RegExp(SLUG);
const hashPattern = new RegExp(SHA256);

/** All the public renderer can see. No owner database, no gated namespace, no bucket. */
export interface PublicSnapshotsEnv {
  SNAPSHOTS_PUBLIC_DB: D1Database;
  PUB: KVNamespace;
}

export interface SnapshotsCronEnv extends SnapshotsEnv {
  PUB?: KVNamespace;
}

interface Point {
  platform: string;
  account: string;
  metric: string;
  kind: string;
  day: string;
  value: number;
  source: "typed" | "imported" | "fetched";
  observed_at: string;
  coverage: string;
  fetched_at: string;
}

const RENDER_SQL =
  "SELECT platform, account, metric, kind, day, value, source, coverage, fetched_at, observed_at " +
  "FROM observations WHERE day >= ?1 AND (platform <> ?3 OR fetched_at > ?4) " +
  "ORDER BY day DESC, platform, account, metric, observed_at DESC LIMIT ?2";

const priority = { typed: 3, imported: 2, fetched: 1 };

function dailyWinners(rows: Point[]): Point[] {
  const best = new Map<string, Point>();
  for (const row of rows.slice(0, MAX_SCAN_ROWS)) {
    const key = `${row.platform}|${row.account}|${row.metric}|${row.day}`;
    const current = best.get(key);
    if (!current || priority[row.source] > priority[current.source] ||
        (row.source === current.source && row.observed_at > current.observed_at)) {
      best.set(key, row);
    }
  }
  return [...best.values()].sort((a, b) => {
    for (const field of ["platform", "account", "metric", "day"] as const) {
      if (a[field] !== b[field]) return a[field] < b[field] ? -1 : 1;
    }
    return 0;
  });
}

const hex = (bytes: ArrayBuffer): string => [...new Uint8Array(bytes)].map(b => b.toString(16).padStart(2, "0")).join("");

/** The env the renderer gets, or null when it must not run. Built from two bindings only. */
export function publicRenderEnv(env: SnapshotsCronEnv): PublicSnapshotsEnv | null {
  if (!ingestEnabled(env) || !env.SNAPSHOTS_PUBLIC_DB || !env.PUB) return null;
  return { SNAPSHOTS_PUBLIC_DB: env.SNAPSHOTS_PUBLIC_DB, PUB: env.PUB };
}

/** Render the public snapshots JSON. Returns 1 when PUB was written, else 0. */
export async function renderPublicSnapshots(
  env: PublicSnapshotsEnv, nowMs: number, meter = new QueryMeter(DEFAULT_QUERY_BUDGET),
): Promise<number> {
  if (meter.remaining() < 2) return 0;
  const db = meteredDb(env.SNAPSHOTS_PUBLIC_DB, meter);
  if (!(await proveRole(db, "snapshots_public"))) return 0;
  const since = addDays(utcDay(nowMs), -RENDER_WINDOW_DAYS);
  const capMs = YOUTUBE_MAX_RETENTION_DAYS * DAY_MS;
  const scan = await db.prepare(RENDER_SQL)
    .bind(since, MAX_SCAN_ROWS + 1, YOUTUBE_PLATFORM, fmtStamp(nowMs - capMs + 60_000)).all<Point>();
  const winners = dailyWinners(scan.results);
  const truncated = scan.results.length > MAX_SCAN_ROWS || winners.length > MAX_RENDER_ROWS;
  if (truncated) logEvent("stats", "truncated", "other");
  const series: { platform: string; account: string; metric: string; kind: string; points: (string | number)[][] }[] = [];
  let newest = "";
  let expires = Infinity;
  for (const row of winners.slice(0, MAX_RENDER_ROWS)) {
    if (row.platform === YOUTUBE_PLATFORM) {
      expires = Math.min(expires, Date.parse(row.fetched_at) + capMs);
    }
    const last = series[series.length - 1];
    const point = [row.day, row.value, row.source, row.coverage];
    if (last && last.platform === row.platform && last.account === row.account && last.metric === row.metric) {
      last.points.push(point);
    } else {
      series.push({ platform: row.platform, account: row.account, metric: row.metric, kind: row.kind, points: [point] });
    }
    if (row.fetched_at > newest) newest = row.fetched_at;
  }
  const asOf = newest === "" ? 0 : Math.floor(Date.parse(`${newest.slice(0, 19)}Z`) / 1000);
  // The body is a pure function of the stored rows, so an unchanged database renders the same digest.
  const body = JSON.stringify({ schema: 1, as_of: asOf, window_days: RENDER_WINDOW_DAYS, truncated, series });
  const digest = hex(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(body)));
  const old = await env.PUB.getWithMetadata<{ digest?: string }>(SNAPSHOTS_KEY);
  if (old.value !== null && old.metadata?.digest === digest) return 0;
  // Expire the entire projection at the first YouTube deadline, even if cron stops.
  // The SQL cutoff reserves the 60 seconds KV requires.
  const ttl = Math.floor((expires - nowMs) / 1000);
  await env.PUB.put(SNAPSHOTS_KEY, body, {
    metadata: { digest },
    ...(Number.isFinite(ttl) ? { expirationTtl: ttl } : {}),
  });
  return 1;
}

export interface PurgeEnv {
  SNAPSHOTS_PUBLIC_DB?: D1Database;
  SNAPSHOTS_OWNER_DB?: D1Database;
  IMPORTS_R2?: R2Bucket;
}

export interface PurgeCounts {
  runs: number;
  observations: number;
  manifests: number;
  failed: number;
  orphans: number;
  hasMore: boolean;
}

/** Every bound database, each proven by its own identity row. Retention never needs the wall check. */
function bound(env: PurgeEnv): Destination[] {
  const found: Destination[] = [];
  if (env.SNAPSHOTS_PUBLIC_DB) found.push({ access: "public", db: env.SNAPSHOTS_PUBLIC_DB, role: "snapshots_public" });
  if (env.SNAPSHOTS_OWNER_DB) found.push({ access: "owner_authorized", db: env.SNAPSHOTS_OWNER_DB, role: "snapshots_owner" });
  return found;
}

interface Manifest {
  platform: string;
  sha256: string;
}

// Keep each hash paired with its platform in both the delete and the reconciliation lookup.
function manifestPairs(db: D1Database, sql: string, rows: Manifest[]): D1PreparedStatement {
  const values = rows.map(() => "(?, ?)").join(",");
  return db.prepare(`${sql} WHERE (platform, sha256) IN (VALUES ${values})`)
    .bind(...rows.flatMap(row => [row.platform, row.sha256]));
}

function partial(counts: PurgeCounts): void {
  if (!counts.hasMore) logEvent("purge", "partial", "other");
  counts.hasMore = true;
}

async function drainManifests(
  db: D1Database, bucket: R2Bucket, prefix: string, today: string, cutoff: string, counts: PurgeCounts,
): Promise<void> {
  const meter = meterOf(db);
  const queries = [
    db.prepare(
      `SELECT sha256, platform FROM import_files WHERE platform = ?1 AND imported_at <= ?2
       ORDER BY imported_at, sha256 LIMIT ?3`,
    ).bind(YOUTUBE_PLATFORM, cutoff, MANIFEST_BATCH),
    db.prepare(
      `SELECT sha256, platform FROM import_files WHERE expires_on < ?1
       ORDER BY expires_on, platform, sha256 LIMIT ?2`,
    ).bind(today, MANIFEST_BATCH),
  ];
  let remaining = MAX_MANIFEST_BATCHES;
  for (const query of queries) {
    for (;;) {
      // Reserve the manifest DELETE before touching R2.
      if (!meter || !remaining || meter.remaining() < 2) return partial(counts);
      const { results } = await query.all<Manifest>();
      if (!results.length) break;
      remaining--;
      await bucket.delete(results.map(row => `${prefix}${row.platform}/${row.sha256}`));
      const removed = await manifestPairs(db, "DELETE FROM import_files", results).run();
      counts.manifests += removed.meta.changes;
      if (!removed.meta.changes) return partial(counts);
      if (results.length < MANIFEST_BATCH) break;
    }
  }
}

async function reconcileImports(
  db: D1Database, bucket: R2Bucket, prefix: string, today: string, nowMs: number, counts: PurgeCounts,
): Promise<void> {
  const meter = meterOf(db);
  // Read the cursor, look up one page and checkpoint or clear the cursor.
  if (!meter || meter.remaining() < 3) return partial(counts);
  const saved = await db.prepare("SELECT cursor FROM import_scan WHERE id = 1").first<string>("cursor");
  let cursor = saved ?? undefined;
  const cutoff = nowMs - YOUTUBE_MAX_RETENTION_DAYS * DAY_MS;
  for (let page = 0; page < MAX_RECONCILE_PAGES; page++) {
    if (meter.remaining() < 2) {
      partial(counts);
      break;
    }
    const listed: R2Objects = await bucket.list({ prefix, cursor, limit: MANIFEST_BATCH, include: ["customMetadata"] });
    const remove: string[] = [];
    const candidates: (Manifest & { obj: R2Object })[] = [];
    for (const obj of listed.objects) {
      if (!obj.key.startsWith(prefix)) continue;
      const parts = obj.key.slice(prefix.length).split("/");
      const [platform, sha256] = parts;
      if (parts.length !== 2 || !platformPattern.test(platform) || !hashPattern.test(sha256)) {
        remove.push(obj.key);
      } else {
        candidates.push({ platform, sha256, obj });
      }
    }
    if (candidates.length) {
      // A concurrent uploader can overwrite R2 metadata. Only the drain owns manifested objects.
      const present = await manifestPairs(
        db, "SELECT platform, sha256, expires_on, imported_at FROM import_files", candidates,
      ).all<Manifest>();
      const known = new Set(present.results.map(row => `${row.platform}/${row.sha256}`));
      for (const { platform, sha256, obj } of candidates) {
        if (known.has(`${platform}/${sha256}`)) continue;
        const uploaded = obj.uploaded.getTime();
        const expires = obj.customMetadata?.expires_on;
        if (uploaded <= nowMs - ORPHAN_GRACE_MS || (expires !== undefined && expires < today) ||
            (platform === YOUTUBE_PLATFORM && uploaded <= cutoff)) {
          remove.push(obj.key);
        }
      }
    }
    if (remove.length) {
      await bucket.delete(remove);
      counts.orphans += remove.length;
    }
    if (!listed.truncated) {
      if (saved) await db.prepare("DELETE FROM import_scan WHERE id = 1").run();
      return;
    }
    cursor = listed.cursor;
  }
  await db.prepare("INSERT OR REPLACE INTO import_scan (id, cursor) VALUES (1, ?)").bind(cursor).run();
}

export async function purgeSnapshots(
  env: PurgeEnv, nowMs: number, meter = new QueryMeter(DEFAULT_QUERY_BUDGET),
): Promise<PurgeCounts> {
  const counts: PurgeCounts = { runs: 0, observations: 0, manifests: 0, failed: 0, orphans: 0, hasMore: false };
  const today = utcDay(nowMs);
  const cutoff = fmtStamp(nowMs - YOUTUBE_MAX_RETENTION_DAYS * DAY_MS);
  async function isolate(step: () => Promise<void>): Promise<void> {
    try {
      await step();
    } catch {
      counts.failed++;
      logEvent("purge", "failed", "other");
    }
  }
  // Purge observations in both databases before a large import backlog can spend the budget.
  const verified: Destination[] = [];
  for (const dest of bound(env)) {
    if (meter.remaining() < 2) {
      partial(counts);
      break;
    }
    dest.db = meteredDb(dest.db, meter);
    await isolate(async () => {
      if (!(await proveRole(dest.db, dest.role))) throw new Error("Snapshot database identity unavailable");
      verified.push(dest);
      const statements = [
        dest.db.prepare("DELETE FROM runs WHERE platform = ?1 AND fetched_at <= ?2").bind(YOUTUBE_PLATFORM, cutoff),
        dest.db.prepare("DELETE FROM observations WHERE platform = ?1 AND fetched_at <= ?2").bind(YOUTUBE_PLATFORM, cutoff),
      ];
      if (dest.access === "owner_authorized") {
        statements.push(dest.db.prepare("DELETE FROM observations WHERE expires_on < ?1").bind(today));
      }
      const [runs, ...observations] = await dest.db.batch(statements);
      counts.runs += runs.meta.changes;
      for (const result of observations) counts.observations += result.meta.changes;
    });
  }
  const bucket = env.IMPORTS_R2;
  if (!bucket) return counts; // Never drop a manifest while its object might remain.
  for (const dest of verified) {
    const prefix = dest.access === "public" ? "imports/public/" : "imports/owner/";
    await isolate(() => drainManifests(dest.db, bucket, prefix, today, cutoff, counts));
    await isolate(() => reconcileImports(dest.db, bucket, prefix, today, nowMs, counts));
  }
  return counts;
}

/** The hourly entry. Each step is isolated and nothing here throws. */
export async function runSnapshotsCron(
  env: SnapshotsCronEnv, nowMs: number, meter = new QueryMeter(DEFAULT_QUERY_BUDGET),
): Promise<void> {
  if (env.SNAPSHOTS_PUBLIC_DB || env.SNAPSHOTS_OWNER_DB) {
    try {
      await purgeSnapshots(
        { SNAPSHOTS_PUBLIC_DB: env.SNAPSHOTS_PUBLIC_DB, SNAPSHOTS_OWNER_DB: env.SNAPSHOTS_OWNER_DB, IMPORTS_R2: env.IMPORTS_R2 },
        nowMs, meter,
      );
    } catch {
      logEvent("purge", "failed", "other");
    }
  }
  const pub = publicRenderEnv(env);
  if (!pub) return;
  try {
    await renderPublicSnapshots(pub, nowMs, meter);
  } catch {
    logEvent("stats", "failed", "other");
  }
}
