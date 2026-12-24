// SPDX-License-Identifier: Apache-2.0
/**
 * The authenticated ingest routes for collector snapshots (issue #1219,
 * docs/design/storage-architecture.md section 5):
 *
 *   POST /i/snapshots   a JSON batch of observations (and runs), routed by access to the public
 *                       or the owner database
 *   POST /i/imports     one raw file into the private R2 bucket, with a manifest row
 *
 * INERT BY DEFAULT. The switch SNAPSHOTS_INGEST_ENABLED must be exactly "1"; anything else
 * (unset, "0", empty, a typo) answers the usual empty 204 before the body is read, before the
 * Access check and before any database or bucket is touched. Switched on, the route fails closed:
 * a missing Access setting is a 503, a missing or invalid service token a 403, a missing or
 * mismatched binding a 503. The body is bounded while it is read, not after. Every write is
 * idempotent (ON CONFLICT DO NOTHING on the key; the import manifest is keyed by platform and content hash).
 *
 * Responses carry closed codes and counts. A row value is never echoed.
 */

import { verifyAccess, type AccessEnv } from "./snapshotaccess";
import { destinations, kindClash, observationInsert, proveRole, seriesKindInsert, type Destination, type SnapshotDbEnv } from "./snapshotdest";
import {
  checkImport, checkRow, checkRun, DAY_MS, fmtStamp, MAX_BODY_BYTES, MAX_IMPORT_BYTES, MAX_ROWS, refusal,
  utcDay, YOUTUBE_MAX_RETENTION_DAYS, YOUTUBE_PLATFORM,
  type Access, type Refusal, type Row, type RunRow,
} from "./snapshotspec";

export const SNAPSHOTS_ROUTE = "/i/snapshots";
export const IMPORTS_ROUTE = "/i/imports";
const MAX_URL_CHARS = 2048;

export interface SnapshotsEnv extends AccessEnv, SnapshotDbEnv {
  SNAPSHOTS_INGEST_ENABLED?: string;
  SNAPSHOTS_OWNER_PLATFORMS?: string;
  IMPORTS_R2?: R2Bucket;
}

export type IngestKind = "snapshots" | "imports";

/** Strict: only the exact string "1" turns ingest on. */
export const ingestEnabled = (env: { SNAPSHOTS_INGEST_ENABLED?: string }): boolean =>
  env.SNAPSHOTS_INGEST_ENABLED === "1";

export function ingestKind(request: Request): IngestKind | null {
  if (request.url.length > MAX_URL_CHARS) return null;
  try {
    const path = new URL(request.url).pathname;
    if (path === SNAPSHOTS_ROUTE) return "snapshots";
    if (path === IMPORTS_ROUTE) return "imports";
    return null;
  } catch {
    return null;
  }
}

const empty = (status: number): Response => new Response(null, { status });
const reply = (status: number, body: Record<string, unknown>): Response =>
  Response.json(body, { status, headers: { "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff" } });

/** Read at most `cap` bytes; null when the body is bigger (the rest is never read). */
export async function readBounded(request: Request, cap: number): Promise<Uint8Array | null> {
  const declared = request.headers.get("content-length");
  if (declared !== null && (!/^[0-9]{1,12}$/.test(declared) || Number(declared) > cap)) return null;
  if (!request.body) return new Uint8Array(0);
  const reader = request.body.getReader();
  const chunks: Uint8Array[] = [];
  let total = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    total += value.byteLength;
    if (total > cap) {
      await reader.cancel();
      return null;
    }
    chunks.push(value);
  }
  const out = new Uint8Array(total);
  let at = 0;
  for (const chunk of chunks) {
    out.set(chunk, at);
    at += chunk.byteLength;
  }
  return out;
}

export async function handleIngest(request: Request, env: SnapshotsEnv, kind: IngestKind, nowMs: number): Promise<Response> {
  if (request.method !== "POST") return empty(204);
  // The kill switch comes first: off means no body read, no Access check, no database, no bucket.
  if (!ingestEnabled(env)) return empty(204);
  const access = await verifyAccess(request, env, nowMs);
  if (access === "unconfigured") return empty(503);
  if (access !== "ok") return empty(403);
  try {
    return kind === "snapshots" ? await ingestSnapshots(request, env, nowMs) : await ingestImport(request, env, nowMs);
  } catch {
    return reply(500, { error: "store" });
  }
}

const isRecord = (v: unknown): v is Record<string, unknown> =>
  typeof v === "object" && v !== null && !Array.isArray(v);

// Cloud storage of owner data requires per-platform approval, independent of Access.
function allowed(env: SnapshotsEnv, row: { access: Access; platform: string }): boolean {
  return row.access === "public" || (env.SNAPSHOTS_OWNER_PLATFORMS ?? "").split(",").includes(row.platform);
}

async function ingestSnapshots(request: Request, env: SnapshotsEnv, nowMs: number): Promise<Response> {
  const bytes = await readBounded(request, MAX_BODY_BYTES);
  if (bytes === null) return empty(413);
  let payload: unknown;
  try {
    payload = JSON.parse(new TextDecoder("utf-8", { fatal: true, ignoreBOM: false }).decode(bytes));
  } catch {
    return reply(400, { error: "bad_json" });
  }
  if (!isRecord(payload)) return reply(400, { error: "bad_row" });
  if (Object.keys(payload).some(k => k !== "observations" && k !== "runs")) return reply(400, { error: "bad_field" });
  const rawRows = payload.observations ?? [];
  const rawRuns = payload.runs ?? [];
  if (!Array.isArray(rawRows) || !Array.isArray(rawRuns)) return reply(400, { error: "bad_field" });
  if (rawRows.length > MAX_ROWS || rawRuns.length > MAX_ROWS) return empty(413);
  if (rawRows.length + rawRuns.length === 0) return reply(400, { error: "empty" });

  const rows: Row[] = [];
  for (const [index, item] of rawRows.entries()) {
    const checked = checkRow(item, nowMs);
    if (!checked.ok) return reply(400, { error: checked.error, index });
    if (!allowed(env, checked.value)) return empty(403);
    rows.push(checked.value);
  }
  const runs: RunRow[] = [];
  for (const [index, item] of rawRuns.entries()) {
    const checked = checkRun(item, nowMs);
    if (!checked.ok) return reply(400, { error: checked.error, index });
    if (!allowed(env, checked.value)) return empty(403);
    runs.push(checked.value);
  }

  const refused: { index: number; reason: Refusal }[] = [];
  const accepted: Row[] = [];
  for (const [index, row] of rows.entries()) {
    const reason = refusal(row, nowMs);
    if (reason === null) accepted.push(row);
    else refused.push({ index, reason });
  }
  // A metric cannot change kind (same rule as SqlStore.write). Inside this batch first.
  const seriesRows = new Map<string, Row>();
  for (const row of accepted) {
    const series = `${row.access}|${row.platform}|${row.account}|${row.metric}`;
    const seen = seriesRows.get(series);
    if (seen !== undefined && seen.kind !== row.kind) return reply(409, { error: "kind_mismatch" });
    seriesRows.set(series, row);
  }

  const need = new Set<Access>(accepted.map(r => r.access));
  for (const run of runs) need.add(run.access);
  const dests = destinations(env, need);
  if (dests === null) return reply(503, { error: "binding" });
  for (const dest of dests.values()) {
    if (!(await proveRole(dest.db, dest.role))) return reply(503, { error: "binding" });
  }

  // Against what is already stored, one read batch per database.
  const series = [...seriesRows.values()];
  const batches = [...dests.values()].map(dest => ({
    dest,
    distinct: series.filter(row => row.access === dest.access),
    mine: accepted.filter(row => row.access === dest.access),
  }));
  for (const { dest, distinct } of batches) {
    if (!distinct.length) continue;
    const found = await dest.db.batch(distinct.map(row => kindClash(dest, row)));
    if (found.some(result => result.results.length > 0)) return reply(409, { error: "kind_mismatch" });
  }

  const fetchedAt = fmtStamp(nowMs);
  let inserted = 0;
  let unchanged = 0;
  for (const { dest, distinct, mine } of batches) {
    const statements = [
      ...distinct.map(row => seriesKindInsert(dest, row)),
      ...mine.map(row => observationInsert(dest, row, fetchedAt)),
    ];
    for (const run of runs.filter(r => r.access === dest.access)) {
      statements.push(
        dest.db
          .prepare("INSERT INTO runs (platform, account, ts, ok, reason, partial, fetched_at) VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING")
          .bind(run.platform, run.account, run.ts, run.ok ? 1 : 0, run.reason, run.partial ? 1 : 0, fetchedAt),
      );
    }
    if (statements.length === 0) continue;
    let results;
    try {
      results = await dest.db.batch(statements);
    } catch (error) {
      if (String(error).includes("kind_mismatch")) return reply(409, { error: "kind_mismatch" });
      throw error;
    }
    results.slice(distinct.length, distinct.length + mine.length).forEach(result => {
      if (result.meta.changes > 0) inserted += 1;
      else unchanged += 1;
    });
  }
  return reply(200, { inserted, unchanged, refused, runs: runs.length });
}

const IMPORT_PARAMS = new Set(["platform", "access", "sha256", "rows", "expires_on"]);

async function ingestImport(request: Request, env: SnapshotsEnv, nowMs: number): Promise<Response> {
  const query = new URL(request.url).searchParams;
  for (const name of query.keys()) {
    if (!IMPORT_PARAMS.has(name) || query.getAll(name).length !== 1) return reply(400, { error: "bad_field" });
  }
  const rowsText = query.get("rows") ?? "";
  const checked = checkImport(
    query.get("platform"), query.get("access"), query.get("sha256"),
    /^[0-9]{1,10}$/.test(rowsText) ? Number(rowsText) : Number.NaN, query.get("expires_on"), nowMs,
  );
  if (!checked.ok) return reply(400, { error: checked.error });
  const params = checked.value;
  if (!allowed(env, params)) return empty(403);
  const bucket = env.IMPORTS_R2;
  const dests = destinations(env, new Set<Access>([params.access]));
  const dest: Destination | undefined = dests?.get(params.access);
  if (!bucket || !dest) return reply(503, { error: "binding" });
  if (!(await proveRole(dest.db, dest.role))) return reply(503, { error: "binding" });

  const bytes = await readBounded(request, MAX_IMPORT_BYTES);
  if (bytes === null) return empty(413);
  if (bytes.byteLength === 0) return reply(400, { error: "bad_size" });
  const digest = [...new Uint8Array(await crypto.subtle.digest("SHA-256", bytes))]
    .map(b => b.toString(16).padStart(2, "0")).join("");
  if (digest !== params.sha256) return reply(400, { error: "hash_mismatch" });

  // Match the platform and digest in the object key within this access database.
  const known = await dest.db
    .prepare("SELECT expires_on, imported_at FROM import_files WHERE platform = ?1 AND sha256 = ?2")
    .bind(params.platform, digest)
    .first<{ expires_on: string; imported_at: string }>();
  if (known) {
    // Reserve one hourly cron cycle before the YouTube deadline.
    const cutoff = fmtStamp(nowMs - YOUTUBE_MAX_RETENTION_DAYS * DAY_MS + 3_600_000);
    if (known.expires_on <= utcDay(nowMs) || (params.platform === YOUTUBE_PLATFORM && known.imported_at <= cutoff)) {
      return reply(409, { error: "expiring" });
    }
    return reply(200, { status: "duplicate" });
  }
  const key = `imports/${dest.access === "public" ? "public" : "owner"}/${params.platform}/${digest}`;
  await bucket.put(key, bytes, { customMetadata: { platform: params.platform, expires_on: params.expires_on } });
  // A concurrent upload may already own this key. Reconciliation removes orphans after grace.
  await dest.db
    .prepare("INSERT INTO import_files (sha256, platform, bytes, rows_imported, imported_at, expires_on) VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING")
    .bind(digest, params.platform, bytes.byteLength, params.rows, fmtStamp(nowMs), params.expires_on)
    .run();
  return reply(200, { status: "stored" });
}
