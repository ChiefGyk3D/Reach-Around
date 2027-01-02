// SPDX-License-Identifier: Apache-2.0
//
// D1 storage and retention for sponsor quote requests (issue #642).
//
// Stored in LEADS_DB (table `quote_requests`, migration 0002_quote_requests.sql)
// so brand contact data stays isolated from the analytics database. Every
// retention purge proves LEADS_DB separation via assertLeadsSeparated first.
//
// Retention: QUOTE_RETENTION_DAYS defaults to 30, maximum 90 (spec section 4.4).
// Strict `<` at the boundary: a row at exactly retention age is kept; one
// millisecond older is purged in bounded batches.

import { BudgetExceeded, QueryMeter, meterOf, meteredDb } from "../d1budget";
import { logEvent } from "./log";
import { assertLeadsSeparated } from "./separation";

export const DEFAULT_QUOTE_RETENTION_DAYS = 30;
export const MAX_QUOTE_RETENTION_DAYS = 90;
export const QUOTE_PURGE_BATCH = 20;
export const QUOTE_PURGE_QUERIES = 1;
export const DEFAULT_MAX_QUOTES = 1000;
export const MAX_QUOTES_CEILING = 10_000;
export const QUOTE_LIST_DEFAULT = 50;
export const QUOTE_LIST_MAX = 200;
export const MAX_SELECTION_JSON_BYTES = 8192;

const DAY_MS = 86_400_000;
const DIGITS = /^[0-9]{1,9}$/;
const REF_ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ";
export const QUOTE_REF_RE = /^[0-9A-Z]{16}$/;

export interface QuoteRequestRow {
  ref: string;
  created_ts: number;
  currency: string;
  selection_json: string;
  line_count: number;
  total_low_cents: number;
  total_high_cents: number;
  name: string;
  email: string | null;
  brand: string;
  budget: string;
  notes: string;
  table_as_of: string;
}

export interface QuoteRetentionEnv {
  DB: D1Database;
  LEADS_DB: D1Database;
  QUOTE_RETENTION_DAYS?: string;
}

export interface QuotePurgeOptions {
  batch?: number;
  separationMeter?: QueryMeter;
  /** Set true ONLY by scheduled() immediately after purgeExpiredLeads succeeded in the same invocation. */
  separationAlreadyProven?: boolean;
}

/** Generate a 16-character non-sequential uppercase alphanumeric quote reference. */
export function newQuoteRef(): string {
  // 36 divides 252 evenly (7 * 36 = 252); reject bytes >= 252 for zero modulo bias.
  let out = "";
  const buf = new Uint8Array(32);
  while (out.length < 16) {
    crypto.getRandomValues(buf);
    for (let i = 0; i < buf.length && out.length < 16; i++) {
      const b = buf[i]!;
      if (b < 252) out += REF_ALPHABET[b % 36];
    }
  }
  return out;
}

/** Parse QUOTE_RETENTION_DAYS. Invalid values fall back to 30 and mark valid=false. */
export function quoteRetentionDays(raw: unknown): { days: number; valid: boolean } {
  if (raw === undefined || raw === "") return { days: DEFAULT_QUOTE_RETENTION_DAYS, valid: true };
  if (typeof raw === "string" && DIGITS.test(raw)) {
    const n = Number(raw);
    if (n >= 1 && n <= MAX_QUOTE_RETENTION_DAYS) return { days: n, valid: true };
  }
  return { days: DEFAULT_QUOTE_RETENTION_DAYS, valid: false };
}

function checkTs(n: unknown, what: string): asserts n is number {
  if (typeof n !== "number" || !Number.isFinite(n)) throw new RangeError(`${what} must be a finite number`);
}

function lower(requested: unknown, ceiling: number): number {
  if (typeof requested !== "number" || !Number.isInteger(requested) || requested < 1) return ceiling;
  return Math.min(requested, ceiling);
}

/**
 * Insert one quote request row if the table is under `maxQuotes`.
 * Returns true when inserted, false when the cap is reached.
 */
export async function insertQuoteRequest(
  db: D1Database,
  row: QuoteRequestRow,
  maxQuotes: number = DEFAULT_MAX_QUOTES,
): Promise<boolean> {
  if (!QUOTE_REF_RE.test(row.ref)) throw new RangeError("invalid quote ref");
  checkTs(row.created_ts, "created_ts");
  if (!Number.isInteger(maxQuotes) || maxQuotes < 1 || maxQuotes > MAX_QUOTES_CEILING) {
    throw new RangeError(`maxQuotes must be an integer from 1 to ${MAX_QUOTES_CEILING}`);
  }
  const res = await db
    .prepare(
      `INSERT INTO quote_requests (
         ref, created_ts, currency, selection_json, line_count,
         total_low_cents, total_high_cents, name, email, brand, budget, notes, table_as_of
       )
       SELECT ?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12, ?13
       WHERE (SELECT COUNT(*) FROM quote_requests) < ?14
       RETURNING ref`,
    )
    .bind(
      row.ref,
      Math.floor(row.created_ts),
      row.currency,
      row.selection_json,
      row.line_count,
      row.total_low_cents,
      row.total_high_cents,
      row.name,
      row.email,
      row.brand,
      row.budget,
      row.notes,
      row.table_as_of,
      maxQuotes,
    )
    .first<{ ref: string }>();
  return res !== null;
}

export async function getQuoteRequest(db: D1Database, ref: string): Promise<QuoteRequestRow | null> {
  if (typeof ref !== "string" || !QUOTE_REF_RE.test(ref)) return null;
  return db.prepare("SELECT * FROM quote_requests WHERE ref = ?").bind(ref).first<QuoteRequestRow>();
}

export async function listQuoteRequests(
  db: D1Database,
  opts: { limit?: number; afterCreatedTs?: number; afterRef?: string } = {},
): Promise<QuoteRequestRow[]> {
  const limit = opts.limit ?? QUOTE_LIST_DEFAULT;
  if (!Number.isInteger(limit) || limit < 1) throw new RangeError("limit must be a positive integer");
  const n = Math.min(limit, QUOTE_LIST_MAX);
  const afterTs = opts.afterCreatedTs ?? -1;
  const afterRef = opts.afterRef ?? "";
  checkTs(afterTs, "afterCreatedTs");
  if (typeof afterRef !== "string") throw new RangeError("afterRef must be a string");
  const res = await db
    .prepare(
      `SELECT * FROM quote_requests
       WHERE created_ts > ?1 OR (created_ts = ?1 AND ref > ?2)
       ORDER BY created_ts, ref LIMIT ?3`,
    )
    .bind(afterTs, afterRef, n)
    .all<QuoteRequestRow>();
  return res.results;
}

export async function deleteQuoteRequest(db: D1Database, ref: string): Promise<number> {
  if (typeof ref !== "string" || !QUOTE_REF_RE.test(ref)) return 0;
  const res = await db.prepare("DELETE FROM quote_requests WHERE ref = ? RETURNING ref").bind(ref).all();
  return res.results.length;
}

export async function countQuoteRequests(db: D1Database): Promise<number> {
  const r = await db.prepare("SELECT COUNT(*) AS n FROM quote_requests").first<{ n: number }>();
  return r?.n ?? 0;
}

/** Purge one bounded batch of expired quote requests. Returns count deleted. */
export async function purgeExpiredQuotes(
  env: QuoteRetentionEnv,
  nowMs: number,
  opts: QuotePurgeOptions = {},
): Promise<number> {
  checkTs(nowMs, "nowMs");
  if (!opts.separationAlreadyProven) {
    try {
      await assertLeadsSeparated(env, { meter: opts.separationMeter });
    } catch (e) {
      if (e instanceof BudgetExceeded) {
        logEvent("purge", "over_budget");
        return 0;
      }
      throw e;
    }
  }
  const outer = meterOf(env.LEADS_DB);
  const meter = outer ?? new QueryMeter(QUOTE_PURGE_QUERIES);
  const db = outer ? env.LEADS_DB : meteredDb(env.LEADS_DB, meter);
  const batch = lower(opts.batch, QUOTE_PURGE_BATCH);

  const { days, valid } = quoteRetentionDays(env.QUOTE_RETENTION_DAYS);
  if (!valid) logEvent("purge", "rejected", "other");
  if (meter.remaining() < QUOTE_PURGE_QUERIES) {
    logEvent("purge", "over_budget");
    return 0;
  }
  const cutoff = Math.floor(nowMs - days * DAY_MS);

  const res = await db.batch([
    db
      .prepare(
        "DELETE FROM quote_requests WHERE ref IN (" +
          "SELECT ref FROM quote_requests WHERE created_ts < ?1 ORDER BY created_ts, ref LIMIT ?2" +
          ") RETURNING ref",
      )
      .bind(cutoff, batch),
    db
      .prepare(
        "INSERT INTO kit_meta (key, value) VALUES ('last_quote_purge_ts', ?1) " +
          "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
      )
      .bind(Math.floor(nowMs)),
  ]);
  const deleted = res[0]?.results.length ?? 0;
  if (deleted > 0) logEvent("purge", "ok", undefined, deleted);
  return deleted;
}
