// SPDX-License-Identifier: Apache-2.0
//
// Owner-authenticated admin endpoints for stored sponsor quote requests (#642):
//   GET    /k/quote/admin/pull      bounded export of stored rows
//   DELETE /k/quote/admin/<REF>     delete one row by 16-char ref

import {
  QUOTE_LIST_DEFAULT,
  QUOTE_LIST_MAX,
  QUOTE_REF_RE,
  deleteQuoteRequest,
  listQuoteRequests,
} from "./quotestore";
import { assertLeadsSeparated } from "./separation";
import { MIN_KEY_BYTES } from "./token";

export const QUOTE_ADMIN_PULL_ROUTE = "/k/quote/admin/pull";
export const QUOTE_ADMIN_PREFIX = "/k/quote/admin/";

export interface QuoteAdminEnv {
  DB: D1Database;
  LEADS_DB: D1Database;
  /** SECRET (>= 32 bytes) authenticating owner pull/delete admin paths. */
  QUOTE_ADMIN_TOKEN?: string;
}

const BASE_HEADERS = {
  "Cache-Control": "private, no-store",
  "X-Content-Type-Options": "nosniff",
  "Referrer-Policy": "no-referrer",
} as const;

function plain(status: number, extra: Record<string, string> = {}): Response {
  return new Response(null, { status, headers: { ...BASE_HEADERS, ...extra } });
}

function jsonResponse(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { ...BASE_HEADERS, "Content-Type": "application/json; charset=utf-8" },
  });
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

export async function authenticateAdmin(
  request: Request,
  env: Pick<QuoteAdminEnv, "QUOTE_ADMIN_TOKEN">,
): Promise<"ok" | "unconfigured" | "unauthorized"> {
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

export async function handleAdminPull(request: Request, env: QuoteAdminEnv, now: number): Promise<Response> {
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

export async function handleAdminDelete(
  request: Request,
  env: QuoteAdminEnv,
  ref: string,
  now: number,
): Promise<Response> {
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
