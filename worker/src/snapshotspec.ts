// SPDX-License-Identifier: Apache-2.0
/**
 * The validation rules of the collector snapshot ingest route (issue #1219). Pure: no binding,
 * no storage, no network. src/reach_around/store/ingest_wire.py is the Python reference and
 * tests/fixtures/snapshots_ingest.json drives both, so the two cannot drift.
 *
 * A row fails in one of two ways, matching SqlStore.write:
 *  - an error code (checkRow): the row is malformed or breaks a retention rule, so the whole
 *    batch is refused and nothing is stored;
 *  - a refusal reason (refusal): a well formed row whose day is closed, in the future,
 *    incomplete or sealed is skipped and the rest of the batch is stored.
 * Codes and reasons are closed lists. No row value is ever put in one.
 */

export const FIELDS = [
  "platform", "account", "metric", "kind", "day", "day_tz", "observed_at",
  "value", "source", "access", "expires_on", "coverage", "coverage_note",
] as const;
export const RUN_FIELDS = ["platform", "account", "ts", "ok", "reason", "partial", "access"] as const;

export const MAX_ROWS = 100;
export const MAX_BODY_BYTES = 262_144;
export const MAX_IMPORT_BYTES = 26_214_400;
export const MAX_NOTE_CHARS = 120;
export const MAX_RUN_REASON_CHARS = 200;
/**
 * Until the owner holds YouTube Analytics and Reporting approval nothing taken from the YouTube
 * API may be kept for 30 days. The cap is 29 (owner decision, issue #1219).
 */
export const YOUTUBE_PLATFORM = "youtube";
export const YOUTUBE_MAX_RETENTION_DAYS = 29;
export const IMPORT_MAX_RETENTION_DAYS = 365;
export const SETTLE_DAYS = 3;
export const MIN_YEAR = 2000;

export const SLUG = "^[a-z0-9][a-z0-9._-]{0,63}$";
export const ZONE = "^[A-Za-z0-9_+-]+(/[A-Za-z0-9_+-]+){0,2}$";
export const DATE = "^[0-9]{4}-[0-9]{2}-[0-9]{2}$";
export const TIMESTAMP = "^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\\.[0-9]{6}Z$";
export const SHA256 = "^[0-9a-f]{64}$";
const SLUG_RE = new RegExp(SLUG);
const ZONE_RE = new RegExp(ZONE);
const DATE_RE = new RegExp(DATE);
const TIMESTAMP_RE = new RegExp(TIMESTAMP);
const SHA256_RE = new RegExp(SHA256);

export const KINDS = ["snapshot", "aggregate"] as const;
export const SOURCES = ["fetched", "imported", "typed"] as const;
export const ACCESSES = ["public", "owner_authorized"] as const;
export const COVERAGES = ["complete", "partial"] as const;

export type Kind = (typeof KINDS)[number];
export type Source = (typeof SOURCES)[number];
export type Access = (typeof ACCESSES)[number];
export type Coverage = (typeof COVERAGES)[number];
export type Refusal = "day_closed" | "future_day" | "day_incomplete" | "day_sealed";

export interface Row {
  platform: string;
  account: string;
  metric: string;
  kind: Kind;
  day: string;
  day_tz: string;
  observed_at: string;
  value: number;
  source: Source;
  access: Access;
  expires_on: string | null;
  coverage: Coverage;
  coverage_note: string | null;
}

export interface RunRow {
  access: Access;
  platform: string;
  account: string;
  ts: string;
  ok: boolean;
  reason: string | null;
  partial: boolean;
}

export type Checked<T> = { ok: true; value: T } | { ok: false; error: string };

export const DAY_MS = 86_400_000;

const isRecord = (v: unknown): v is Record<string, unknown> =>
  typeof v === "object" && v !== null && !Array.isArray(v);
const isSlug = (v: unknown): v is string => typeof v === "string" && SLUG_RE.test(v);
const isAsciiPrintable = (s: string): boolean => /^[\x20-\x7e]*$/.test(s);
const oneOf = <T extends string>(list: readonly T[], v: unknown): v is T =>
  typeof v === "string" && (list as readonly string[]).includes(v);

/** A real calendar day, YYYY-MM-DD, from MIN_YEAR on. */
export function isDate(v: unknown): v is string {
  if (typeof v !== "string" || !DATE_RE.test(v)) return false;
  const t = Date.parse(`${v}T00:00:00Z`);
  if (Number.isNaN(t) || new Date(t).toISOString().slice(0, 10) !== v) return false;
  return Number(v.slice(0, 4)) >= MIN_YEAR;
}

/** Fixed-width UTC text with six fractional digits, as the store writes it. */
export function parseStamp(v: unknown): number | null {
  if (typeof v !== "string" || !TIMESTAMP_RE.test(v)) return null;
  const t = Date.parse(`${v.slice(0, 19)}Z`);
  if (Number.isNaN(t) || new Date(t).toISOString().slice(0, 19) !== v.slice(0, 19)) return null;
  return t;
}

export function fmtStamp(ms: number): string {
  return `${new Date(ms).toISOString().slice(0, 19)}.${String(Math.floor(ms % 1000)).padStart(3, "0")}000Z`;
}

export const utcDay = (ms: number): string => new Date(ms).toISOString().slice(0, 10);

export function addDays(day: string, days: number): string {
  return utcDay(Date.parse(`${day}T00:00:00Z`) + days * DAY_MS);
}

/** True for a zone name Intl knows. Names are matched by the plain-name pattern first. */
export function isZone(v: unknown): v is string {
  if (typeof v !== "string" || !ZONE_RE.test(v)) return false;
  try {
    new Intl.DateTimeFormat("en-US", { timeZone: v });
    return true;
  } catch {
    return false;
  }
}

/** The calendar day of an instant in a zone. The zone must already pass isZone. */
export function localDay(ms: number, zone: string): string {
  const parts = new Intl.DateTimeFormat("en-US", {
    timeZone: zone, year: "numeric", month: "2-digit", day: "2-digit",
  }).formatToParts(new Date(ms));
  const part = (type: string) => parts.find(p => p.type === type)?.value ?? "";
  return `${part("year")}-${part("month")}-${part("day")}`;
}

/** The error code for a malformed or retention-breaking wire row, else the typed row. */
export function checkRow(raw: unknown, nowMs: number): Checked<Row> {
  if (!isRecord(raw)) return { ok: false, error: "bad_row" };
  const keys = Object.keys(raw);
  if (keys.length !== FIELDS.length || !FIELDS.every(f => Object.hasOwn(raw, f))) {
    return { ok: false, error: "bad_field" };
  }
  const fail = (error: string): Checked<Row> => ({ ok: false, error });
  if (!isSlug(raw.platform) || !isSlug(raw.account) || !isSlug(raw.metric)) return fail("bad_slug");
  if (!oneOf(KINDS, raw.kind)) return fail("bad_kind");
  if (!oneOf(SOURCES, raw.source)) return fail("bad_source");
  if (!oneOf(ACCESSES, raw.access)) return fail("bad_access");
  if (!oneOf(COVERAGES, raw.coverage)) return fail("bad_coverage");
  if (!isDate(raw.day)) return fail("bad_day");
  if (!isZone(raw.day_tz)) return fail("bad_zone");
  const observed = parseStamp(raw.observed_at);
  if (observed === null) return fail("bad_observed_at");
  const value = raw.value;
  if (typeof value !== "number" || !Number.isFinite(value) || value < 0) return fail("bad_value");
  const note = raw.coverage_note;
  if (note !== null && (typeof note !== "string" || note.length > MAX_NOTE_CHARS || !isAsciiPrintable(note))) {
    return fail("bad_note");
  }
  const expires = raw.expires_on;
  if (raw.access === "public") {
    if (expires !== null) return fail("bad_expiry");
  } else {
    if (expires === null) return fail("owner_no_expiry");
    const today = utcDay(nowMs);
    if (!isDate(expires) || expires < today) return fail("bad_expiry");
    if (raw.platform === YOUTUBE_PLATFORM && expires > addDays(today, YOUTUBE_MAX_RETENTION_DAYS)) {
      return fail("youtube_retention");
    }
  }
  if (raw.kind === "snapshot" && raw.source === "fetched" && localDay(observed, raw.day_tz) !== raw.day) {
    return fail("bad_day_match");
  }
  return {
    ok: true,
    value: {
      platform: raw.platform, account: raw.account, metric: raw.metric, kind: raw.kind,
      day: raw.day, day_tz: raw.day_tz, observed_at: raw.observed_at as string, value,
      source: raw.source, access: raw.access, expires_on: expires as string | null,
      coverage: raw.coverage, coverage_note: note as string | null,
    },
  };
}

/** Why a valid row is skipped (the same rules as SqlStore.write), else null. */
export function refusal(row: Row, nowMs: number, settleDays = SETTLE_DAYS): Refusal | null {
  const today = localDay(nowMs, row.day_tz);
  const fetched = row.source === "fetched";
  if (row.kind === "snapshot") {
    if (row.day > today) return "future_day";
    if (fetched && row.day < today) return "day_closed";
    return null;
  }
  if (row.day > today) return "future_day";
  if (row.day === today) return "day_incomplete";
  const age = (Date.parse(`${today}T00:00:00Z`) - Date.parse(`${row.day}T00:00:00Z`)) / DAY_MS;
  if (fetched && age > settleDays) return "day_sealed";
  return null;
}

export function checkRun(raw: unknown, nowMs: number): Checked<RunRow> {
  const fail = (error: string): Checked<RunRow> => ({ ok: false, error });
  if (!isRecord(raw)) return fail("bad_row");
  if (Object.keys(raw).length !== RUN_FIELDS.length || !RUN_FIELDS.every(f => Object.hasOwn(raw, f))) {
    return fail("bad_field");
  }
  if (!isSlug(raw.platform) || !isSlug(raw.account)) return fail("bad_slug");
  if (!oneOf(ACCESSES, raw.access)) return fail("bad_access");
  if (typeof raw.ts !== "string" || parseStamp(raw.ts) === null) return fail("bad_observed_at");
  // Fixed-width UTC comparison preserves the wire's microseconds at the skew boundary.
  if (raw.ts > fmtStamp(nowMs + 300_000)) return fail("future_ts");
  const { ok, partial, reason } = raw;
  if (typeof ok !== "boolean" || typeof partial !== "boolean") return fail("bad_run");
  if (partial && !ok) return fail("bad_run");
  if (reason !== null && (typeof reason !== "string" || reason.length > MAX_RUN_REASON_CHARS || !isAsciiPrintable(reason))) {
    return fail("bad_run");
  }
  return {
    ok: true,
    value: { access: raw.access, platform: raw.platform, account: raw.account, ts: raw.ts, ok, reason: reason as string | null, partial },
  };
}

export interface ImportParams {
  platform: string;
  access: Access;
  sha256: string;
  rows: number;
  expires_on: string;
}

/** The error code for a bad import request, else the typed parameters. */
export function checkImport(
  platform: unknown, access: unknown, sha256: unknown, rows: unknown, expiresOn: unknown, nowMs: number,
): Checked<ImportParams> {
  const fail = (error: string): Checked<ImportParams> => ({ ok: false, error });
  if (!isSlug(platform)) return fail("bad_slug");
  if (!oneOf(ACCESSES, access)) return fail("bad_access");
  if (typeof sha256 !== "string" || !SHA256_RE.test(sha256)) return fail("bad_hash");
  if (typeof rows !== "number" || !Number.isInteger(rows) || rows < 0 || rows > 1_000_000_000) return fail("bad_rows");
  const today = utcDay(nowMs);
  if (!isDate(expiresOn) || expiresOn < today || expiresOn > addDays(today, IMPORT_MAX_RETENTION_DAYS)) {
    return fail("bad_expiry");
  }
  if (platform === YOUTUBE_PLATFORM && expiresOn > addDays(today, YOUTUBE_MAX_RETENTION_DAYS)) {
    return fail("youtube_retention");
  }
  return { ok: true, value: { platform, access, sha256, rows, expires_on: expiresOn } };
}
