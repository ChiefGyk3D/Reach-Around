// SPDX-License-Identifier: Apache-2.0
/**
 * The wall between the public and the owner snapshot database (issue #1219).
 *
 * The wall is a binding, not a WHERE clause: public rows go to SNAPSHOTS_PUBLIC_DB, owner
 * rows to SNAPSHOTS_OWNER_DB, chosen by the row's access and nothing else. A Destination
 * carries the access it serves, every statement builder checks the row against it, and a
 * database is used only after its db_identity row proves it is the one the binding names (so
 * two bindings pointed at the same database cannot mix the two kinds of row). Nothing here
 * reads a request.
 */

import type { Access, Row } from "./snapshotspec";

export interface SnapshotDbEnv {
  SNAPSHOTS_PUBLIC_DB?: D1Database;
  SNAPSHOTS_OWNER_DB?: D1Database;
}

export interface Destination {
  access: Access;
  db: D1Database;
  /** What its db_identity row must say. */
  role: "snapshots_public" | "snapshots_owner";
}

export class WallError extends Error {}

/** The databases a request needs. A kind not asked for is never looked at. */
export function destinations(env: SnapshotDbEnv, need: ReadonlySet<Access>): Map<Access, Destination> | null {
  const found = new Map<Access, Destination>();
  if (need.has("public")) {
    if (!env.SNAPSHOTS_PUBLIC_DB) return null;
    found.set("public", { access: "public", db: env.SNAPSHOTS_PUBLIC_DB, role: "snapshots_public" });
  }
  if (need.has("owner_authorized")) {
    if (!env.SNAPSHOTS_OWNER_DB) return null;
    found.set("owner_authorized", { access: "owner_authorized", db: env.SNAPSHOTS_OWNER_DB, role: "snapshots_owner" });
  }
  // Both bindings naming one database would let owner rows land beside public ones.
  if (env.SNAPSHOTS_PUBLIC_DB && env.SNAPSHOTS_OWNER_DB && env.SNAPSHOTS_PUBLIC_DB === env.SNAPSHOTS_OWNER_DB) return null;
  return found;
}

/** One query: the database must carry the identity its binding claims. */
export async function proveRole(db: D1Database, role: Destination["role"]): Promise<boolean> {
  try {
    const rows = await db.prepare("SELECT role FROM db_identity").all<{ role: string }>();
    return rows.results.length === 1 && rows.results[0].role === role;
  } catch {
    return false;
  }
}

/** Refuse any row whose access and destination disagree. */
export function assertDestination(row: Pick<Row, "access">, dest: Destination): void {
  if (row.access !== dest.access) throw new WallError("access and destination disagree");
}

const PUBLIC_INSERT =
  "INSERT INTO observations (platform, account, metric, kind, day, day_zone, observed_at, value, source, " +
  "coverage, coverage_note, fetched_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING";
const OWNER_INSERT =
  "INSERT INTO observations (platform, account, metric, kind, day, day_zone, observed_at, value, source, " +
  "coverage, coverage_note, fetched_at, expires_on) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING";

/** The insert for one row. The public table has no access or expires_on column. */
export function observationInsert(dest: Destination, row: Row, fetchedAt: string): D1PreparedStatement {
  assertDestination(row, dest);
  const common = [
    row.platform, row.account, row.metric, row.kind, row.day, row.day_tz, row.observed_at,
    row.value, row.source, row.coverage, row.coverage_note, fetchedAt,
  ];
  if (dest.access === "public") return dest.db.prepare(PUBLIC_INSERT).bind(...common);
  if (row.expires_on === null) throw new WallError("owner row without an expiry");
  return dest.db.prepare(OWNER_INSERT).bind(...common, row.expires_on);
}

/** Claim a series in the same transaction as the guarded observation inserts. */
export function seriesKindInsert(dest: Destination, row: Row): D1PreparedStatement {
  assertDestination(row, dest);
  return dest.db
    .prepare("INSERT INTO series_kind (platform, account, metric, kind) VALUES (?1, ?2, ?3, ?4) ON CONFLICT DO NOTHING")
    .bind(row.platform, row.account, row.metric, row.kind);
}

/** Does this series already exist here with a different kind? One statement per series. */
export function kindClash(dest: Destination, row: Row): D1PreparedStatement {
  assertDestination(row, dest);
  return dest.db
    .prepare("SELECT 1 AS clash FROM observations WHERE platform = ?1 AND account = ?2 AND metric = ?3 AND kind <> ?4 LIMIT 1")
    .bind(row.platform, row.account, row.metric, row.kind);
}
