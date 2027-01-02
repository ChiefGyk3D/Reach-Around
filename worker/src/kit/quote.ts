// SPDX-License-Identifier: Apache-2.0
//
// Sponsor quote routes behind the media kit (issue #642).
//
//   POST   /k/quote                  visitor quote submission (no client JS)
//   GET    /k/quote/sent             fixed result page
//   GET    /k/quote/error            fixed result page
//   GET    /k/quote/admin/pull       owner-authenticated export of stored rows
//   DELETE /k/quote/admin/<REF>      owner-authenticated delete of one row
//
// Totals are always recomputed server-side from package/deliverable IDs and
// SPONSOR_PRICE_TABLE; client-submitted price fields are ignored. Turnstile,
// per-client rate limiting, unlock cookie, session check, origin check, body
// size cap, honeypot, and daily alert budget all apply.

import { normalizeAddress } from "../address";
import { notifyOwner, type AlertsEnv, type DispatchDeps } from "../alerts/dispatcher";
import type { Ledger } from "../ledger";
import { limiterKey, secretBytes } from "../ratekey";
import { readBoundedText } from "./body";
import { loadKitLimits } from "./budgets";
import { isKitKilled, isLeadsDb, type KitEnv } from "./env";
import { guardRequest, originAllowList } from "./guard";
import { normalizeEmail } from "./input";
import { checkIpMinute, reserveBudget, utcDay, type MinuteLimiter } from "./limits";
import { forRequest } from "./log";
import { computeQuote, parsePriceTable, type QuoteSelection, type SelectedLine } from "./quotemath";
import {
  DEFAULT_MAX_QUOTES,
  QUOTE_LIST_DEFAULT,
  QUOTE_LIST_MAX,
  QUOTE_REF_RE,
  deleteQuoteRequest,
  insertQuoteRequest,
  listQuoteRequests,
  newQuoteRef,
} from "./quotestore";
import { assertLeadsSeparated } from "./separation";
import { authorizeSession } from "./session";
import { MIN_KEY_BYTES, readUnlockCookie, verifyToken } from "./token";
import { verifyTurnstile } from "./turnstile";

export const QUOTE_ROUTE = "/k/quote";
export const QUOTE_SENT_ROUTE = "/k/quote/sent";
export const QUOTE_ERROR_ROUTE = "/k/quote/error";
export const QUOTE_ADMIN_PULL_ROUTE = "/k/quote/admin/pull";
export const QUOTE_ADMIN_PREFIX = "/k/quote/admin/";
export const GATE_PAGE = "/kit/retry/";
export const KIT_PAGE = "/kit/";

export const QUOTE_LIMITS = {
  name: 80,
  brand: 80,
  budget: 40,
  notes: 800,
  maxBodyBytes: 16 * 1024,
} as const;

const CONTENT_TYPE = "application/x-www-form-urlencoded";
const BAD_PERCENT = /%(?![0-9a-fA-F]{2})/;
const BODY_DEADLINE_MS = 5000;
const BUDGET_KEY = "quote";

const SINGLE_FIELDS = new Set([
  "name",
  "email",
  "brand",
  "budget",
  "notes",
  "website",
  "cf-turnstile-response",
]);
const REPEATABLE_FIELDS = new Set(["line", "modifier"]);
// Client-submitted price/total fields are explicitly ignored so a tampered
// price in the request changes nothing; server-side price table always decides.
const IGNORED_CLIENT_PRICE_FIELDS = new Set([
  "price",
  "total",
  "total_low",
  "total_high",
  "subtotal",
  "amount",
  "low",
  "high",
]);

const LINE_SPEC_RE = /^([a-z0-9][a-z0-9_-]{0,63}):([1-9][0-9]{0,3})$/;
const MOD_ID_RE = /^[a-z0-9][a-z0-9_-]{0,63}$/;
const ONE_LINE_BAD = /[\p{Cc}\p{Cf}\p{Zl}\p{Zp}]/u;
const NOTES_BAD = /[\p{Cc}\p{Zl}\p{Zp}\p{Bidi_Control}]/u;
const REPLACEMENT = "\ufffd";
const LONE_SURROGATE = /[\ud800-\udbff](?![\udc00-\udfff])|(?<![\ud800-\udbff])[\udc00-\udfff]/;

export interface QuoteEnv
  extends AlertsEnv,
    Pick<KitEnv, "KIT_KILL" | "LEADS_DB" | "TOKEN_HMAC_KEY" | "TOKEN_HMAC_KEY_PREVIOUS" | "TURNSTILE_SECRET"> {
  ledger?: Ledger;
  QUOTE_LIMITER?: MinuteLimiter;
  VIEW_HASH_SECRET?: string;
  /** Plain JSON variable emitted at build time by sponsor/price_table.py. */
  SPONSOR_PRICE_TABLE?: string;
  /** SECRET (>= 32 bytes) authenticating owner pull/delete admin paths. */
  QUOTE_ADMIN_TOKEN?: string;
  QUOTE_RETENTION_DAYS?: string;
}

export interface QuoteDeps {
  fetchFn?: typeof fetch;
  nowMs?: number;
  notify?: typeof notifyOwner;
}

const BASE_HEADERS = {
  "Cache-Control": "private, no-store",
  "X-Content-Type-Options": "nosniff",
  "Referrer-Policy": "no-referrer",
} as const;

function redirect(path: string): Response {
  return new Response(null, { status: 303, headers: { ...BASE_HEADERS, Location: path } });
}

function plain(status: number, extra: Record<string, string> = {}): Response {
  return new Response(null, { status, headers: { ...BASE_HEADERS, ...extra } });
}

function jsonResponse(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { ...BASE_HEADERS, "Content-Type": "application/json; charset=utf-8" },
  });
}

function page(title: string, line: string): Response {
  const html =
    `<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">` +
    `<meta name="color-scheme" content="dark"><meta name="robots" content="noindex"><title>${title}</title>` +
    `<main><h1>${title}</h1><p>${line}</p><p><a href="${KIT_PAGE}">Back to the media kit</a></p></main>`;
  return new Response(html, {
    status: 200,
    headers: {
      ...BASE_HEADERS,
      "Content-Type": "text/html; charset=utf-8",
      "Content-Security-Policy": "default-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    },
  });
}

const charLen = (s: string): number => [...s].length;
const wellFormed = (s: string): boolean => !LONE_SURROGATE.test(s);

function oneLine(raw: string | undefined, max: number, required: boolean): string | null {
  const v = (raw ?? "").trim();
  if (v === "") return required ? null : "";
  if (charLen(v) > max || ONE_LINE_BAD.test(v) || !wellFormed(v) || v.includes(REPLACEMENT)) return null;
  return v;
}

export interface ParsedQuoteForm {
  readonly selection: QuoteSelection;
  readonly name: string;
  readonly email: string | null;
  readonly brand: string;
  readonly budget: string;
  readonly notes: string;
  readonly turnstileToken: string;
}

type ParseResult = { ok: true; honeypot: boolean; form: ParsedQuoteForm } | { ok: false };

/** Parse and validate a quote form body. Client-submitted price fields are ignored. */
export function parseQuoteSubmission(text: string): ParseResult {
  if (BAD_PERCENT.test(text)) return { ok: false };
  const single = new Map<string, string>();
  const lines: SelectedLine[] = [];
  const modifiers: string[] = [];

  for (const [k, v] of new URLSearchParams(text)) {
    if (IGNORED_CLIENT_PRICE_FIELDS.has(k)) continue;
    if (SINGLE_FIELDS.has(k)) {
      if (single.has(k)) return { ok: false };
      single.set(k, v);
      continue;
    }
    if (REPEATABLE_FIELDS.has(k)) {
      if (k === "line") {
        const m = LINE_SPEC_RE.exec(v);
        if (m === null) return { ok: false };
        lines.push({ id: m[1]!, quantity: Number(m[2]!) });
      } else {
        if (!MOD_ID_RE.test(v)) return { ok: false };
        modifiers.push(v);
      }
      continue;
    }
    return { ok: false };
  }

  if ((single.get("website") ?? "") !== "") {
    return {
      ok: true,
      honeypot: true,
      form: {
        selection: { lines: [], modifiers: [] },
        name: "",
        email: null,
        brand: "",
        budget: "",
        notes: "",
        turnstileToken: "",
      },
    };
  }

  const name = oneLine(single.get("name"), QUOTE_LIMITS.name, true);
  const brand = oneLine(single.get("brand"), QUOTE_LIMITS.brand, false);
  const budget = oneLine(single.get("budget"), QUOTE_LIMITS.budget, false);
  if (name === null || brand === null || budget === null) return { ok: false };

  const rawEmail = single.get("email") ?? "";
  let email: string | null = null;
  if (rawEmail !== "") {
    email = normalizeEmail(rawEmail);
    if (email === null) return { ok: false };
  }

  const notes = (single.get("notes") ?? "").replace(/\r\n?/g, "\n").trim();
  if (
    charLen(notes) > QUOTE_LIMITS.notes ||
    NOTES_BAD.test(notes.replace(/[\t\n]/g, "")) ||
    !wellFormed(notes) ||
    notes.includes(REPLACEMENT)
  ) {
    return { ok: false };
  }

  const turnstileToken = single.get("cf-turnstile-response") ?? "";
  if (lines.length === 0) return { ok: false };

  return {
    ok: true,
    honeypot: false,
    form: {
      selection: { lines, modifiers },
      name,
      email,
      brand,
      budget,
      notes,
      turnstileToken,
    },
  };
}

function signingKeys(env: QuoteEnv): string[] | null {
  const out: string[] = [];
  const enc = new TextEncoder();
  const cur = env.TOKEN_HMAC_KEY;
  if (typeof cur !== "string" || enc.encode(cur).length < MIN_KEY_BYTES) return null;
  out.push(cur);
  const prev = env.TOKEN_HMAC_KEY_PREVIOUS;
  if (typeof prev === "string" && prev !== "" && prev !== cur) {
    if (enc.encode(prev).length < MIN_KEY_BYTES) return null;
    out.push(prev);
  }
  return out;
}

function hasLimiter(l: unknown): l is MinuteLimiter {
  return typeof l === "object" && l !== null && typeof (l as { limit?: unknown }).limit === "function";
}

async function constantTimeSecretMatch(expected: string, provided: string): Promise<boolean> {
  const enc = new TextEncoder();
  const [a, b] = await Promise.all([
    crypto.subtle.digest("SHA-256", enc.encode(expected)),
    crypto.subtle.digest("SHA-256", enc.encode(provided)),
  ]);
  const av = new Uint8Array(a);
  const bv = new Uint8Array(b);
  let diff = 0;
  for (let i = 0; i < av.length; i++) diff |= av[i]! ^ bv[i]!;
  return diff === 0;
}

async function authenticateAdmin(request: Request, env: QuoteEnv): Promise<"ok" | "unconfigured" | "unauthorized"> {
  const expected = env.QUOTE_ADMIN_TOKEN;
  if (typeof expected !== "string" || new TextEncoder().encode(expected).length < MIN_KEY_BYTES) {
    return "unconfigured";
  }
  const auth = request.headers.get("authorization");
  if (auth === null || !auth.startsWith("Bearer ")) return "unauthorized";
  const provided = auth.slice("Bearer ".length);
  if (provided.length === 0 || provided.length > 512) return "unauthorized";
  return (await constantTimeSecretMatch(expected, provided)) ? "ok" : "unauthorized";
}

async function submitQuote(request: Request, env: QuoteEnv, deps: QuoteDeps): Promise<Response> {
  const log = forRequest();
  const now = deps.nowMs ?? Date.now();

  if (request.headers.get("content-type") !== CONTENT_TYPE) return plain(415);

  const keys = signingKeys(env);
  const limiterSecret = secretBytes(env.VIEW_HASH_SECRET);
  const table = parsePriceTable(env.SPONSOR_PRICE_TABLE);
  if (
    keys === null ||
    !hasLimiter(env.QUOTE_LIMITER) ||
    limiterSecret === null ||
    typeof env.VIEW_HASH_SECRET !== "string" ||
    typeof env.TURNSTILE_SECRET !== "string" ||
    env.TURNSTILE_SECRET === "" ||
    !isLeadsDb(env.LEADS_DB, env.DB) ||
    table === null
  ) {
    log.log("send", "closed", "binding");
    return plain(503);
  }
  const secretText = env.VIEW_HASH_SECRET;

  // Unlock cookie check before limiter or body read.
  const token = readUnlockCookie(request.headers.get("cookie"));
  const claims = token === null ? null : await verifyToken(keys, token, Math.floor(now / 1000));
  if (claims === null) {
    log.log("send", "rejected", "expired");
    return redirect(GATE_PAGE);
  }

  // Per-client rate limit keyed by a keyed hash of the client IP.
  const address = normalizeAddress(request.headers.get("cf-connecting-ip"));
  const key = address === null ? null : await limiterKey(limiterSecret, secretText, "qte", address);
  if (!(await checkIpMinute(env.QUOTE_LIMITER, key))) {
    log.log("send", "throttled", "ip_minute");
    return plain(429, { "Retry-After": "60" });
  }

  // Active session check against LEADS_DB / kit_meta.
  const verdict = await authorizeSession(env.LEADS_DB, env.DB, keys, claims);
  if (verdict !== "ok") {
    log.log("send", "rejected", verdict === "error" ? "other" : "expired");
    return verdict === "error" ? plain(503) : redirect(GATE_PAGE);
  }

  const read = await readBoundedText(request, QUOTE_LIMITS.maxBodyBytes, { deadlineMs: BODY_DEADLINE_MS });
  if (!read.ok) {
    log.log("send", "rejected", "size");
    return plain(read.status === 413 ? 413 : 400);
  }
  const parsed = parseQuoteSubmission(read.text);
  if (!parsed.ok) {
    log.log("send", "rejected", "email");
    return redirect(QUOTE_ERROR_ROUTE);
  }
  if (parsed.honeypot) {
    log.log("send", "dropped", "other");
    return redirect(QUOTE_SENT_ROUTE);
  }

  // Turnstile verification (fail closed, action "quote").
  const tsOk = await verifyTurnstile(env, parsed.form.turnstileToken, "quote", deps.fetchFn ?? fetch);
  if (!tsOk) {
    log.log("send", "rejected", "turnstile");
    return redirect(QUOTE_ERROR_ROUTE);
  }

  // Recompute quote strictly from server-side price table and validated IDs.
  const computed = computeQuote(table, parsed.form.selection, now);
  if (computed === null) {
    log.log("send", "rejected", "other");
    return redirect(QUOTE_ERROR_ROUTE);
  }

  // Prove LEADS_DB separation before spending budget or writing.
  try {
    await assertLeadsSeparated(env, { nowMs: now });
  } catch {
    log.log("send", "closed", "binding");
    return plain(503);
  }

  // Shared daily alert budget.
  let allowed = false;
  try {
    allowed = await reserveBudget(env.DB, BUDGET_KEY, utcDay(now), loadKitLimits(env).dailyAlertBudget, env.ledger);
  } catch {
    allowed = false;
  }
  if (!allowed) {
    log.log("send", "over_budget", "route_budget");
    return plain(503, { "Retry-After": "3600" });
  }

  const ref = newQuoteRef();
  const send = deps.notify ?? notifyOwner;
  const dispatch: DispatchDeps = { nowMs: now };
  if (deps.fetchFn !== undefined) dispatch.fetchFn = deps.fetchFn;

  // Fail closed per spec 4.3: if no channel took the alert, do not store the row.
  const receipt = await send(
    env,
    {
      kind: "quote_requested",
      atMs: now,
      ref,
      name: parsed.form.name,
      email: parsed.form.email,
      brand: parsed.form.brand,
      lineCount: computed.lines.length,
      currency: computed.currency,
      totalLowCents: computed.totalLowCents,
      totalHighCents: computed.totalHighCents,
    },
    dispatch,
  );
  if (!receipt.some((r) => r.ok)) {
    log.log("send", "failed", "provider");
    return redirect(QUOTE_ERROR_ROUTE);
  }

  try {
    const stored = await insertQuoteRequest(
      env.LEADS_DB,
      {
        ref,
        created_ts: Math.floor(now),
        currency: computed.currency,
        selection_json: JSON.stringify({
          lines: computed.lines,
          modifiers: computed.modifiers,
          bundled: computed.bundled,
        }),
        line_count: computed.lines.length,
        total_low_cents: computed.totalLowCents,
        total_high_cents: computed.totalHighCents,
        name: parsed.form.name,
        email: parsed.form.email,
        brand: parsed.form.brand,
        budget: parsed.form.budget,
        notes: parsed.form.notes,
        table_as_of: computed.tableAsOf,
      },
      DEFAULT_MAX_QUOTES,
    );
    if (!stored) {
      log.log("send", "over_budget", "other");
      return redirect(QUOTE_ERROR_ROUTE);
    }
  } catch {
    log.log("send", "failed", "other");
    return redirect(QUOTE_ERROR_ROUTE);
  }

  log.log("send", "ok");
  return redirect(QUOTE_SENT_ROUTE);
}

async function handleAdminPull(request: Request, env: QuoteEnv, now: number): Promise<Response> {
  if (request.method.toUpperCase() !== "GET") return plain(405, { Allow: "GET" });
  const auth = await authenticateAdmin(request, env);
  if (auth === "unconfigured") return plain(503);
  if (auth === "unauthorized") return plain(401, { "WWW-Authenticate": "Bearer" });

  try {
    await assertLeadsSeparated(env, { nowMs: now });
  } catch {
    return plain(503);
  }

  let url: URL;
  try {
    url = new URL(request.url);
  } catch {
    return plain(400);
  }
  const rawLimit = url.searchParams.get("limit");
  let limit = QUOTE_LIST_DEFAULT;
  if (rawLimit !== null) {
    if (!/^[1-9][0-9]{0,3}$/.test(rawLimit)) return plain(400);
    limit = Math.min(Number(rawLimit), QUOTE_LIST_MAX);
  }
  const rawAfterTs = url.searchParams.get("after_ts");
  let afterCreatedTs = -1;
  if (rawAfterTs !== null) {
    if (!/^[0-9]{1,15}$/.test(rawAfterTs)) return plain(400);
    afterCreatedTs = Number(rawAfterTs);
  }
  const afterRef = url.searchParams.get("after_ref") ?? "";
  if (afterRef !== "" && !QUOTE_REF_RE.test(afterRef)) return plain(400);

  try {
    const quotes = await listQuoteRequests(env.LEADS_DB, { limit, afterCreatedTs, afterRef });
    return jsonResponse(200, { quotes });
  } catch {
    return plain(503);
  }
}

async function handleAdminDelete(request: Request, env: QuoteEnv, ref: string, now: number): Promise<Response> {
  if (request.method.toUpperCase() !== "DELETE") return plain(405, { Allow: "DELETE" });
  const auth = await authenticateAdmin(request, env);
  if (auth === "unconfigured") return plain(503);
  if (auth === "unauthorized") return plain(401, { "WWW-Authenticate": "Bearer" });
  if (!QUOTE_REF_RE.test(ref)) return plain(400);

  try {
    await assertLeadsSeparated(env, { nowMs: now });
  } catch {
    return plain(503);
  }

  try {
    const deleted = await deleteQuoteRequest(env.LEADS_DB, ref);
    if (deleted === 0) return jsonResponse(404, { deleted: false });
    return jsonResponse(200, { deleted: true, ref });
  } catch {
    return plain(503);
  }
}

/** True for every path owned by the sponsor quote handler. */
export function isQuoteRoute(pathname: string): boolean {
  return (
    pathname === QUOTE_ROUTE ||
    pathname === QUOTE_SENT_ROUTE ||
    pathname === QUOTE_ERROR_ROUTE ||
    pathname === QUOTE_ADMIN_PULL_ROUTE ||
    pathname.startsWith(QUOTE_ADMIN_PREFIX)
  );
}

export async function handleQuote(request: Request, env: QuoteEnv, deps: QuoteDeps = {}): Promise<Response> {
  let path: string;
  try {
    path = new URL(request.url).pathname;
  } catch {
    return plain(404);
  }
  const now = deps.nowMs ?? Date.now();

  // Owner admin endpoints (pull and delete) are authenticated via Bearer token, not browser Origin/cookies.
  if (path === QUOTE_ADMIN_PULL_ROUTE) {
    if (isKitKilled(env)) return plain(503);
    return handleAdminPull(request, env, now);
  }
  if (path.startsWith(QUOTE_ADMIN_PREFIX)) {
    if (isKitKilled(env)) return plain(503);
    const ref = path.slice(QUOTE_ADMIN_PREFIX.length);
    return handleAdminDelete(request, env, ref, now);
  }

  let origins: string[] = [];
  if (typeof env.SITE_HOST === "string" && env.SITE_HOST !== "") origins = [`https://${env.SITE_HOST}`];
  const decision = guardRequest(request, env, { methods: ["GET", "HEAD", "POST"], originCheck: originAllowList(origins) });
  if (!decision.allow) return decision.response;
  if (isKitKilled(env)) return plain(503);

  const method = request.method.toUpperCase();
  if (path === QUOTE_ROUTE) return method === "POST" ? submitQuote(request, env, deps) : plain(405, { Allow: "POST" });
  if (method === "POST") return plain(405, { Allow: "GET, HEAD" });
  if (path === QUOTE_SENT_ROUTE) {
    return page("Quote Request Sent", "Thanks. Your quote request was sent to the owner, who will follow up by email.");
  }
  if (path === QUOTE_ERROR_ROUTE) {
    return page("Quote Request Not Sent", "Nothing was sent. Check your selection and fields and try again.");
  }
  return plain(404);
}
