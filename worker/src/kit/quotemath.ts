// SPDX-License-Identifier: Apache-2.0
//
// Server-side sponsor quote arithmetic (issue #642).
//
// Parses the build-time precomputed price table (SPONSOR_PRICE_TABLE, emitted
// by src/reach_around/sponsor/price_table.py) with strict JSON validation and
// recomputes quote totals strictly from selected line/modifier IDs and
// quantities. Client-submitted prices are never accepted or read here.
//
// Exact BigInt rational arithmetic with ROUND_HALF_EVEN to integer cents
// prevents floating-point drift and matches Python Decimal rounding.

import { parseStrictJson } from "./turnstile";

export const PRICE_TABLE_SCHEMA_VERSION = 1;
export const PRICE_TABLE_KIND = "reach-around-sponsor-price-table";
export const MAX_TABLE_BYTES = 128 * 1024;
export const MAX_TABLE_LINES = 64;
export const MAX_TABLE_MODIFIERS = 32;
export const MAX_VALID_DAYS = 365;
export const MAX_TABLE_AGE_DAYS = 365;
/** Maximum monetary amount in cents ($10,000,000.00). */
export const MAX_CENTS = 1_000_000_000;

const CURRENCY_RE = /^[A-Z]{3}$/;
const DATE_RE = /^\d{4}-\d{2}-\d{2}$/;
const ID_RE = /^[a-z0-9][a-z0-9_-]{0,63}$/;
const DECIMAL_RE = /^\d+(?:\.\d{1,6})?$/;
const DAY_MS = 86_400_000;

/** Exact non-negative rational number (num / den, den > 0). */
interface Rat {
  readonly num: bigint;
  readonly den: bigint;
}

export interface TableLine {
  readonly id: string;
  readonly platform: string;
  readonly format: string;
  readonly unit: "ccv_hour" | "cpm" | "flat";
  readonly defaultQuantity: Rat;
  readonly maxQuantity: number;
  readonly low: Rat;
  readonly high: Rat;
  readonly asOf: string;
  readonly metricAsOf: string | null;
}

export interface TableModifier {
  readonly id: string;
  readonly label: string;
  readonly multiplierLow: Rat;
  readonly multiplierHigh: Rat;
}

export interface PriceTable {
  readonly currency: string;
  readonly generated: string;
  readonly asOf: string;
  readonly validUntil: string;
  readonly maxTableAgeDays: number;
  readonly bundleDiscountLow: Rat;
  readonly bundleDiscountHigh: Rat;
  readonly lines: ReadonlyMap<string, TableLine>;
  readonly modifiers: readonly TableModifier[];
  readonly modifierById: ReadonlyMap<string, TableModifier>;
}

export interface SelectedLine {
  readonly id: string;
  readonly quantity: number;
}

export interface QuoteSelection {
  readonly lines: readonly SelectedLine[];
  readonly modifiers: readonly string[];
}

export interface ComputedLine {
  readonly id: string;
  readonly platform: string;
  readonly quantity: number;
  readonly lowCents: number;
  readonly highCents: number;
}

export interface ComputedQuote {
  readonly currency: string;
  readonly tableAsOf: string;
  readonly validUntil: string;
  readonly lines: readonly ComputedLine[];
  readonly modifiers: readonly string[];
  readonly bundled: boolean;
  readonly totalLowCents: number;
  readonly totalHighCents: number;
}

function gcd(a: bigint, b: bigint): bigint {
  let x = a < 0n ? -a : a;
  let y = b < 0n ? -b : b;
  while (y !== 0n) {
    const t = x % y;
    x = y;
    y = t;
  }
  return x === 0n ? 1n : x;
}

function rat(num: bigint, den: bigint): Rat {
  const g = gcd(num, den);
  return { num: num / g, den: den / g };
}

function ratAdd(a: Rat, b: Rat): Rat {
  return rat(a.num * b.den + b.num * a.den, a.den * b.den);
}

function ratMul(a: Rat, b: Rat): Rat {
  return rat(a.num * b.num, a.den * b.den);
}

function ratDiv(a: Rat, b: Rat): Rat {
  return rat(a.num * b.den, a.den * b.num);
}

function ratSubOneMinus(r: Rat): Rat {
  return rat(r.den - r.num, r.den);
}

function ratLte(a: Rat, b: Rat): boolean {
  return a.num * b.den <= b.num * a.den;
}

function parseRat(raw: unknown): Rat | null {
  if (typeof raw !== "string" || raw.length > 32 || !DECIMAL_RE.test(raw)) return null;
  const dot = raw.indexOf(".");
  if (dot === -1) return { num: BigInt(raw), den: 1n };
  const whole = raw.slice(0, dot);
  const frac = raw.slice(dot + 1);
  const den = 10n ** BigInt(frac.length);
  const num = BigInt(whole) * den + BigInt(frac);
  return rat(num, den);
}

/** Round a non-negative rational dollar amount to integer cents using ROUND_HALF_EVEN. */
function toCentsHalfEven(r: Rat): number | null {
  if (r.num < 0n || r.den <= 0n) return null;
  const scaledNum = r.num * 100n;
  const q = scaledNum / r.den;
  const rem = scaledNum % r.den;
  const twiceRem = rem * 2n;
  let rounded = q;
  if (twiceRem > r.den) {
    rounded = q + 1n;
  } else if (twiceRem === r.den && q % 2n !== 0n) {
    rounded = q + 1n;
  }
  if (rounded > BigInt(MAX_CENTS)) return null;
  return Number(rounded);
}

function parseIsoDayMs(raw: unknown): { iso: string; ms: number } | null {
  if (typeof raw !== "string" || !DATE_RE.test(raw)) return null;
  const ms = Date.parse(`${raw}T00:00:00Z`);
  if (!Number.isFinite(ms)) return null;
  const roundTrip = new Date(ms).toISOString().slice(0, 10);
  if (roundTrip !== raw) return null;
  return { iso: raw, ms };
}

function utcDayMs(nowMs: number): number {
  return Math.floor(nowMs / DAY_MS) * DAY_MS;
}

function parsePositiveIntCeiling(raw: unknown): number | null {
  const r = parseRat(raw);
  if (r === null || r.den !== 1n || r.num < 1n || r.num > 1000n) return null;
  return Number(r.num);
}

/** Parse and strictly validate SPONSOR_PRICE_TABLE JSON. Returns null on any defect. */
export function parsePriceTable(raw: unknown): PriceTable | null {
  if (typeof raw !== "string" || raw.length === 0 || raw.length > MAX_TABLE_BYTES) return null;
  let parsed: unknown;
  try {
    parsed = parseStrictJson(raw);
  } catch {
    return null;
  }
  if (parsed === null || typeof parsed !== "object" || Array.isArray(parsed)) return null;
  const doc = parsed as Record<string, unknown>;
  if (doc.schema_version !== PRICE_TABLE_SCHEMA_VERSION || doc.kind !== PRICE_TABLE_KIND) return null;
  if (typeof doc.currency !== "string" || !CURRENCY_RE.test(doc.currency)) return null;

  const generated = parseIsoDayMs(doc.generated);
  const asOf = parseIsoDayMs(doc.as_of);
  const validUntil = parseIsoDayMs(doc.valid_until);
  if (generated === null || asOf === null || validUntil === null) return null;
  if (asOf.ms > generated.ms || validUntil.ms < generated.ms) return null;

  const maxAge = doc.max_table_age_days;
  if (typeof maxAge !== "number" || !Number.isInteger(maxAge) || maxAge < 1 || maxAge > MAX_TABLE_AGE_DAYS) {
    return null;
  }

  const bundle = doc.bundle_discount;
  if (bundle === null || typeof bundle !== "object" || Array.isArray(bundle)) return null;
  const bObj = bundle as Record<string, unknown>;
  const bLow = parseRat(bObj.low);
  const bHigh = parseRat(bObj.high);
  const one: Rat = { num: 1n, den: 1n };
  if (bLow === null || bHigh === null || !ratLte(bLow, bHigh) || !ratLte(bHigh, one)) return null;

  if (!Array.isArray(doc.lines) || doc.lines.length === 0 || doc.lines.length > MAX_TABLE_LINES) return null;
  const lines = new Map<string, TableLine>();
  for (const item of doc.lines) {
    if (item === null || typeof item !== "object" || Array.isArray(item)) return null;
    const o = item as Record<string, unknown>;
    if (typeof o.id !== "string" || !ID_RE.test(o.id) || lines.has(o.id)) return null;
    if (typeof o.platform !== "string" || !ID_RE.test(o.platform)) return null;
    if (typeof o.format !== "string" || !ID_RE.test(o.format)) return null;
    if (o.unit !== "ccv_hour" && o.unit !== "cpm" && o.unit !== "flat") return null;
    const defQty = parseRat(o.default_quantity);
    const maxQty = parsePositiveIntCeiling(o.max_quantity);
    const low = parseRat(o.low);
    const high = parseRat(o.high);
    const lineAsOf = parseIsoDayMs(o.as_of);
    if (defQty === null || defQty.num <= 0n || maxQty === null || low === null || high === null || lineAsOf === null) {
      return null;
    }
    if (!ratLte(defQty, { num: BigInt(maxQty), den: 1n }) || !ratLte(low, high)) return null;
    if (lineAsOf.ms > generated.ms) return null;
    let metricAsOf: string | null = null;
    if (o.metric !== null && o.metric !== undefined) {
      if (typeof o.metric !== "object" || Array.isArray(o.metric)) return null;
      const mObj = o.metric as Record<string, unknown>;
      const mAsOf = parseIsoDayMs(mObj.as_of);
      if (mAsOf === null || mAsOf.ms > generated.ms) return null;
      metricAsOf = mAsOf.iso;
    }
    lines.set(o.id, {
      id: o.id,
      platform: o.platform,
      format: o.format,
      unit: o.unit,
      defaultQuantity: defQty,
      maxQuantity: maxQty,
      low,
      high,
      asOf: lineAsOf.iso,
      metricAsOf,
    });
  }

  if (!Array.isArray(doc.modifiers) || doc.modifiers.length > MAX_TABLE_MODIFIERS) return null;
  const modifiers: TableModifier[] = [];
  const modifierById = new Map<string, TableModifier>();
  const maxMult: Rat = { num: 10n, den: 1n };
  for (const item of doc.modifiers) {
    if (item === null || typeof item !== "object" || Array.isArray(item)) return null;
    const o = item as Record<string, unknown>;
    if (typeof o.id !== "string" || !ID_RE.test(o.id) || modifierById.has(o.id)) return null;
    if (typeof o.label !== "string" || o.label.length === 0 || o.label.length > 120) return null;
    const mLow = parseRat(o.multiplier_low);
    const mHigh = parseRat(o.multiplier_high);
    if (mLow === null || mHigh === null || mLow.num <= 0n || !ratLte(mLow, mHigh) || !ratLte(mHigh, maxMult)) {
      return null;
    }
    const mod: TableModifier = { id: o.id, label: o.label, multiplierLow: mLow, multiplierHigh: mHigh };
    modifiers.push(mod);
    modifierById.set(mod.id, mod);
  }

  return {
    currency: doc.currency,
    generated: generated.iso,
    asOf: asOf.iso,
    validUntil: validUntil.iso,
    maxTableAgeDays: maxAge,
    bundleDiscountLow: bLow,
    bundleDiscountHigh: bHigh,
    lines,
    modifiers,
    modifierById,
  };
}

/** True when the price table is expired, too old, or has future dates relative to nowMs. */
export function isPriceTableStale(table: PriceTable, nowMs: number): boolean {
  if (!Number.isFinite(nowMs)) return true;
  const todayMs = utcDayMs(nowMs);
  const generatedMs = Date.parse(`${table.generated}T00:00:00Z`);
  const validUntilMs = Date.parse(`${table.validUntil}T00:00:00Z`);
  if (todayMs < generatedMs || todayMs > validUntilMs) return true;

  let oldestMs = Date.parse(`${table.asOf}T00:00:00Z`);
  for (const line of table.lines.values()) {
    const lm = Date.parse(`${line.asOf}T00:00:00Z`);
    if (lm > todayMs) return true;
    if (lm < oldestMs) oldestMs = lm;
    if (line.metricAsOf !== null) {
      const mm = Date.parse(`${line.metricAsOf}T00:00:00Z`);
      if (mm > todayMs) return true;
      if (mm < oldestMs) oldestMs = mm;
    }
  }
  const ageDays = Math.floor((todayMs - oldestMs) / DAY_MS);
  return ageDays < 0 || ageDays > table.maxTableAgeDays;
}

/**
 * Recompute quote totals strictly from selected IDs and quantities against the
 * server-side price table. Returns null on stale table, unknown/duplicate IDs,
 * out-of-bounds quantities, or arithmetic overflow.
 */
export function computeQuote(table: PriceTable, selection: QuoteSelection, nowMs: number): ComputedQuote | null {
  if (isPriceTableStale(table, nowMs)) return null;
  if (selection.lines.length === 0 || selection.lines.length > MAX_TABLE_LINES) return null;
  if (selection.modifiers.length > MAX_TABLE_MODIFIERS) return null;

  const seenLines = new Set<string>();
  const platforms = new Set<string>();
  const computedLines: ComputedLine[] = [];
  let sumLow: Rat = { num: 0n, den: 1n };
  let sumHigh: Rat = { num: 0n, den: 1n };

  for (const pick of selection.lines) {
    if (seenLines.has(pick.id)) return null;
    const def = table.lines.get(pick.id);
    if (def === undefined) return null;
    if (!Number.isInteger(pick.quantity) || pick.quantity < 1 || pick.quantity > def.maxQuantity) return null;
    seenLines.add(pick.id);
    platforms.add(def.platform);

    const scale = ratDiv({ num: BigInt(pick.quantity), den: 1n }, def.defaultQuantity);
    const lineLow = ratMul(def.low, scale);
    const lineHigh = ratMul(def.high, scale);
    const lowCents = toCentsHalfEven(lineLow);
    const highCents = toCentsHalfEven(lineHigh);
    if (lowCents === null || highCents === null || lowCents > highCents) return null;
    computedLines.push({ id: def.id, platform: def.platform, quantity: pick.quantity, lowCents, highCents });
    sumLow = ratAdd(sumLow, lineLow);
    sumHigh = ratAdd(sumHigh, lineHigh);
  }

  const seenMods = new Set<string>();
  for (const modId of selection.modifiers) {
    if (seenMods.has(modId) || !table.modifierById.has(modId)) return null;
    seenMods.add(modId);
  }

  const bundled = platforms.size >= 2;
  let totalLow = bundled ? ratMul(sumLow, ratSubOneMinus(table.bundleDiscountHigh)) : sumLow;
  let totalHigh = bundled ? ratMul(sumHigh, ratSubOneMinus(table.bundleDiscountLow)) : sumHigh;

  // Apply modifiers in canonical table order (multiplicative, matching formulas.py).
  const appliedModifiers: string[] = [];
  for (const mod of table.modifiers) {
    if (!seenMods.has(mod.id)) continue;
    appliedModifiers.push(mod.id);
    totalLow = ratMul(totalLow, mod.multiplierLow);
    totalHigh = ratMul(totalHigh, mod.multiplierHigh);
  }

  const totalLowCents = toCentsHalfEven(totalLow);
  const totalHighCents = toCentsHalfEven(totalHigh);
  if (totalLowCents === null || totalHighCents === null || totalLowCents > totalHighCents) return null;

  return {
    currency: table.currency,
    tableAsOf: table.asOf,
    validUntil: table.validUntil,
    lines: computedLines,
    modifiers: appliedModifiers,
    bundled,
    totalLowCents,
    totalHighCents,
  };
}
