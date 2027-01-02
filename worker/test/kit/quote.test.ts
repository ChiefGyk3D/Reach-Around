// SPDX-License-Identifier: Apache-2.0
import { env as testEnv } from "cloudflare:workers";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createDispatcher } from "../../src/alerts/dispatcher";
import { formatAlert } from "../../src/alerts/format";
import { PUSHOVER_URL } from "../../src/alerts/pushover";
import { QueryMeter } from "../../src/d1budget";
import worker from "../../src/index";
import { purgeExpiredLeads } from "../../src/kit/leadretention";
import {
  QUOTE_ERROR_ROUTE,
  QUOTE_LIMITS,
  QUOTE_ROUTE,
  QUOTE_SENT_ROUTE,
  handleQuote,
  type QuoteEnv,
} from "../../src/kit/quote";
import { QUOTE_ADMIN_PREFIX, QUOTE_ADMIN_PULL_ROUTE } from "../../src/kit/quoteadmin";
import { WRITES_PER_OP, worstCaseDailyWrites } from "../../src/kit/budgets";
import { createPushoverChannel } from "../../src/alerts/pushover";
import { computeQuote, parsePriceTable } from "../../src/kit/quotemath";
import {
  DEFAULT_QUOTE_RETENTION_DAYS,
  MAX_QUOTE_RETENTION_DAYS,
  countQuoteRequests,
  insertQuoteRequest,
  purgeExpiredQuotes,
  quoteRetentionDays,
} from "../../src/kit/quotestore";
import { resetSeparationCache } from "../../src/kit/separation";
import { COOKIE_NAME, signToken } from "../../src/kit/token";
import { SITEVERIFY_URL } from "../../src/kit/turnstile";
import { clearCountersStatements } from "../counters";

const HOST = "links.example.test";
const ORIGIN = `https://${HOST}`;
const KEY = "k".repeat(40);
const ADMIN_TOKEN = "a".repeat(40);
const PUSHOVER_TOKEN = "t".repeat(30);
const PUSHOVER_USER = "u".repeat(30);
const DISCORD_HOOK = "https://discord.com/api/webhooks/123456789012345678/SECRETtokenSECRETtokenSECRET0123456789";
const DAY_MS = 86_400_000;
const T0 = Date.UTC(2026, 10, 20, 14, 0, 0);
const NOW_SEC = Math.floor(T0 / 1000);
const LEAD_ID = "a".repeat(32);

const SAMPLE_TABLE_OBJ = {
  schema_version: 1,
  kind: "reach-around-sponsor-price-table",
  notice: "gated: sponsor price table, never publish to the public site",
  currency: "USD",
  generated: "2026-11-20",
  as_of: "2026-11-15",
  valid_days: 30,
  valid_until: "2026-12-20",
  max_table_age_days: 45,
  bundle_discount: { low: "0.10", high: "0.15", source: "Invented" },
  missing_lines: [],
  lines: [
    {
      id: "live-twitch",
      platform: "twitch",
      format: "live_integration",
      unit: "ccv_hour",
      default_quantity: "2",
      max_quantity: "8",
      low: "512.00",
      high: "960.00",
      formula: "avg_ccv x hours x rate",
      source: "Convention",
      as_of: "2026-11-15",
      references: [],
      metric: null,
    },
    {
      id: "live-kick",
      platform: "kick",
      format: "live_integration",
      unit: "ccv_hour",
      default_quantity: "2",
      max_quantity: "8",
      low: "224.00",
      high: "420.00",
      formula: "avg_ccv x hours x rate",
      source: "Convention",
      as_of: "2026-11-15",
      references: [],
      metric: null,
    },
    {
      id: "fedi-post",
      platform: "mastodon",
      format: "written_post",
      unit: "flat",
      default_quantity: "1",
      max_quantity: "10",
      low: "100.00",
      high: "200.00",
      formula: "creator-set flat fee",
      source: "Invented",
      as_of: "2026-11-20",
      references: [],
      metric: null,
    },
  ],
  modifiers: [
    {
      id: "usage",
      label: "Usage rights",
      multiplier_low: "1.20",
      multiplier_high: "1.50",
      source: "Convention",
      reference: "https://example.invalid/ref",
    },
    {
      id: "rush",
      label: "Rush turnaround (under 7 days)",
      multiplier_low: "1.25",
      multiplier_high: "1.50",
      source: "Invented",
      reference: "",
    },
  ],
};
const SAMPLE_TABLE = JSON.stringify(SAMPLE_TABLE_OBJ);

type Call = { url: string; body: string; method: string };

interface FakeTransportOpts {
  turnstileOk?: boolean;
  turnstileAction?: string;
  turnstileHost?: string;
  turnstileStatus?: number;
  pushoverStatus?: number;
  discordStatus?: number;
}

function fakeTransport(opts: FakeTransportOpts = {}) {
  const calls: Call[] = [];
  const fn = vi.fn(async (url: string | URL | Request, init?: RequestInit) => {
    const u = String(url);
    const body = String(init?.body ?? "");
    const method = init?.method ?? "GET";
    calls.push({ url: u, body, method });

    if (u === SITEVERIFY_URL) {
      const status = opts.turnstileStatus ?? 200;
      if (status !== 200) return new Response("err", { status });
      return Response.json({
        success: opts.turnstileOk ?? true,
        action: opts.turnstileAction ?? "quote",
        hostname: opts.turnstileHost ?? HOST,
      });
    }
    if (u === PUSHOVER_URL) {
      const status = opts.pushoverStatus ?? 200;
      return Response.json({ status: status === 200 ? 1 : 0 }, { status });
    }
    if (u === DISCORD_HOOK) {
      return new Response(null, { status: opts.discordStatus ?? 204 });
    }
    return new Response(null, { status: 404 });
  });
  return { fn: fn as unknown as typeof fetch, calls };
}

function limiter(success = true) {
  const keys: string[] = [];
  return {
    keys,
    async limit(o: { key: string }) {
      keys.push(o.key);
      return { success };
    },
  };
}

function baseEnv(over: Partial<QuoteEnv> = {}): QuoteEnv {
  return {
    DB: testEnv.DB,
    LEADS_DB: testEnv.LEADS_DB,
    SITE_HOST: HOST,
    TOKEN_HMAC_KEY: KEY,
    TURNSTILE_SECRET: "ts-secret",
    VIEW_HASH_SECRET: btoa("s".repeat(40)),
    QUOTE_LIMITER: limiter(),
    SPONSOR_PRICE_TABLE: SAMPLE_TABLE,
    QUOTE_ADMIN_TOKEN: ADMIN_TOKEN,
    ALERT_DEDUP_KEY: "d".repeat(40),
    ALERTS_CONFIG: JSON.stringify({ channels: ["pushover"], events: ["quote_requested"] }),
    ALERT_PUSHOVER_TOKEN: PUSHOVER_TOKEN,
    ALERT_PUSHOVER_USER: PUSHOVER_USER,
    ALERT_DISCORD_WEBHOOK: DISCORD_HOOK,
    ...over,
  } as QuoteEnv;
}

async function cookie(over: { iat?: number; exp?: number; key?: string; lid?: string } = {}): Promise<string> {
  const iat = over.iat ?? NOW_SEC - 60;
  const exp = over.exp ?? iat + 3600;
  return `${COOKIE_NAME}=${await signToken(over.key ?? KEY, { lid: over.lid ?? LEAD_ID, iat, exp, cc: "" })}`;
}

function goodParams(extra: Array<[string, string]> = []): string {
  const p = new URLSearchParams();
  p.append("line", "live-twitch:2");
  p.append("name", "Pat Sponsor");
  p.append("email", "pat@brand.example");
  p.append("brand", "Acme Gear");
  p.append("budget", "1500 USD");
  p.append("notes", "PRIVATE_VISITOR_NOTE_DO_NOT_LEAK_TO_ALERT");
  p.append("cf-turnstile-response", "valid-turnstile-token");
  for (const [k, v] of extra) p.append(k, v);
  return p.toString();
}

async function makeReq(
  body: string,
  opts: {
    headers?: Record<string, string | null>;
    method?: string;
    path?: string;
    cookie?: string | null;
  } = {},
): Promise<Request> {
  const headers: Record<string, string> = {
    "content-type": "application/x-www-form-urlencoded",
    origin: ORIGIN,
    "cf-connecting-ip": "203.0.113.42",
  };
  const ck = opts.cookie === undefined ? await cookie() : opts.cookie;
  if (ck !== null) headers.cookie = ck;
  for (const [k, v] of Object.entries(opts.headers ?? {})) {
    if (v === null) delete headers[k];
    else headers[k] = v;
  }
  const method = opts.method ?? "POST";
  return new Request(`${ORIGIN}${opts.path ?? QUOTE_ROUTE}`, {
    method,
    headers,
    body: method === "POST" ? body : undefined,
  });
}

async function submit(body = goodParams(), e: QuoteEnv = baseEnv(), f = fakeTransport(), nowMs = T0) {
  const res = await handleQuote(await makeReq(body), e, {
    fetchFn: f.fn,
    nowMs,
    notify: createDispatcher().notify,
  });
  return { res, f };
}

beforeEach(async () => {
  resetSeparationCache();
  await testEnv.DB.batch([
    testEnv.DB.prepare("DELETE FROM alert_quota"),
    testEnv.DB.prepare("DELETE FROM alert_dedup"),
    ...clearCountersStatements(testEnv.DB),
    testEnv.DB.prepare("DELETE FROM leads"),
    testEnv.DB.prepare("DELETE FROM kit_meta"),
  ]);
  await testEnv.LEADS_DB.batch([
    testEnv.LEADS_DB.prepare("DELETE FROM quote_requests"),
    testEnv.LEADS_DB.prepare("DELETE FROM kit_events"),
    testEnv.LEADS_DB.prepare("DELETE FROM leads"),
    testEnv.LEADS_DB.prepare("DELETE FROM kit_meta"),
    testEnv.LEADS_DB.prepare(
      "INSERT INTO leads (id, email, created_ts, last_seen_ts, source) VALUES (?1, 'pat@brand.example', ?2, ?2, 'gate')",
    ).bind(LEAD_ID, T0 - DAY_MS),
  ]);
});

afterEach(() => vi.restoreAllMocks());

describe("server-side quote recomputation and tamper resistance", () => {
  it("recomputes totals strictly from server-side price table and ignores tampered client prices", async () => {
    const tampered = goodParams([
      ["line", "live-kick:4"], // 4h = 2x default(2h) => 448.00 to 840.00
      ["modifier", "usage"], // 1.20x to 1.50x
      ["price", "1.00"],
      ["total", "0.01"],
      ["total_low", "0"],
      ["total_high", "5"],
      ["subtotal", "1"],
      ["amount", "2"],
    ]);
    const { res, f } = await submit(tampered);
    expect(res.status).toBe(303);
    expect(res.headers.get("location")).toBe(QUOTE_SENT_ROUTE);

    // Expected math:
    // live-twitch:2 => 512.00 to 960.00
    // live-kick:4   => 448.00 to 840.00
    // sum           => 960.00 to 1800.00
    // 2 platforms (twitch + kick) => bundle discount: low * (1 - 0.15) = 816.00, high * (1 - 0.10) = 1620.00
    // usage modifier (1.20 / 1.50): low = 816.00 * 1.20 = 979.20, high = 1620.00 * 1.50 = 2430.00
    const row = await testEnv.LEADS_DB.prepare("SELECT * FROM quote_requests").first<{
      ref: string;
      total_low_cents: number;
      total_high_cents: number;
      n: number;
      currency: string;
      notes: string;
      table_as_of: string;
    }>();
    expect(row).not.toBeNull();
    expect(row!.ref).toMatch(/^[0-9A-Z]{16}$/);
    expect(row!.currency).toBe("USD");
    expect(row!.n).toBe(2);
    expect(row!.total_low_cents).toBe(97920);
    expect(row!.total_high_cents).toBe(243000);
    expect(row!.table_as_of).toBe("2026-11-15");
    expect(row!.notes).toBe("PRIVATE_VISITOR_NOTE_DO_NOT_LEAK_TO_ALERT");

    // Alert carries the server-computed range, never the tampered client price.
    const pushoverCall = f.calls.find((c) => c.url === PUSHOVER_URL);
    expect(pushoverCall).toBeDefined();
    const sent = new URLSearchParams(pushoverCall!.body);
    expect(sent.get("message")).toContain("USD 979.20 to 2430.00");
    expect(sent.get("message")).toContain("Lines: 2");
  });

  it("rejects unknown deliverable IDs, duplicate IDs, out-of-bounds quantities, and stale tables", async () => {
    const table = parsePriceTable(SAMPLE_TABLE)!;
    expect(computeQuote(table, { lines: [{ id: "unknown-line", quantity: 1 }], modifiers: [] }, T0)).toBeNull();
    expect(
      computeQuote(
        table,
        {
          lines: [
            { id: "live-twitch", quantity: 1 },
            { id: "live-twitch", quantity: 2 },
          ],
          modifiers: [],
        },
        T0,
      ),
    ).toBeNull();
    expect(computeQuote(table, { lines: [{ id: "live-twitch", quantity: 9 }], modifiers: [] }, T0)).toBeNull();
    expect(computeQuote(table, { lines: [{ id: "live-twitch", quantity: 0 }], modifiers: [] }, T0)).toBeNull();
    expect(
      computeQuote(table, { lines: [{ id: "live-twitch", quantity: 2 }], modifiers: ["unknown-mod"] }, T0),
    ).toBeNull();
    // Stale table (after valid_until 2026-12-20).
    expect(
      computeQuote(table, { lines: [{ id: "live-twitch", quantity: 2 }], modifiers: [] }, Date.UTC(2026, 11, 21)),
    ).toBeNull();

    // Route-level check for unknown line ID: redirects to error, stores nothing, sends no alert.
    const bad = new URLSearchParams({
      line: "bogus-line:1",
      name: "Pat",
      email: "pat@brand.example",
      "cf-turnstile-response": "tok",
    }).toString();
    const { res, f } = await submit(bad);
    expect(res.headers.get("location")).toBe(QUOTE_ERROR_ROUTE);
    expect(await countQuoteRequests(testEnv.LEADS_DB)).toBe(0);
    expect(f.calls.filter((c) => c.url === PUSHOVER_URL)).toHaveLength(0);
  });
});

describe("quote_requested alert including Pushover (content-free / summary only)", () => {
  it("delivers quote_requested to Pushover and Discord without leaking visitor notes, IP, or cookie", async () => {
    const env = baseEnv({
      ALERTS_CONFIG: JSON.stringify({
        channels: ["pushover", "discord"],
        events: ["quote_requested"],
        visitor_email: "masked",
      }),
    });
    const { res, f } = await submit(goodParams(), env);
    expect(res.headers.get("location")).toBe(QUOTE_SENT_ROUTE);

    const pushover = f.calls.find((c) => c.url === PUSHOVER_URL);
    const discord = f.calls.find((c) => c.url === DISCORD_HOOK);
    expect(pushover).toBeDefined();
    expect(discord).toBeDefined();

    const pForm = new URLSearchParams(pushover!.body);
    expect(pForm.get("token")).toBe(PUSHOVER_TOKEN);
    expect(pForm.get("user")).toBe(PUSHOVER_USER);
    expect(pForm.get("title")).toBe("Reach Around: new quote request");
    const msg = pForm.get("message")!;
    expect(msg).toContain("Acme Gear");
    expect(msg).toContain("Pat Sponsor");
    expect(msg).toContain("p***(at)brand(dot)example");
    expect(msg).toContain("USD 512.00 to 960.00");
    expect(msg).toContain("Details on file.");
    // Free-text visitor notes and transport metadata must never appear in the alert.
    expect(msg).not.toContain("PRIVATE_VISITOR_NOTE_DO_NOT_LEAK_TO_ALERT");
    expect(msg).not.toContain("203.0.113.42");
    expect(msg).not.toContain(COOKIE_NAME);
  });

  it("fails closed when alert delivery fails: redirects to error and writes no D1 row", async () => {
    const { res } = await submit(goodParams(), baseEnv(), fakeTransport({ pushoverStatus: 500 }));
    expect(res.headers.get("location")).toBe(QUOTE_ERROR_ROUTE);
    expect(await countQuoteRequests(testEnv.LEADS_DB)).toBe(0);
  });

  it("rejects a quote when max_per_minute only sends a generic rate-limit notice (not the quote_requested event)", async () => {
    // With max_per_minute: 2, slot 1 delivers the real event, slot 2 sends only a generic rate-limit notice.
    const env = baseEnv({
      ALERTS_CONFIG: JSON.stringify({
        channels: ["pushover"],
        events: ["quote_requested"],
        max_per_minute: 2,
      }),
    });
    const sharedNotify = createDispatcher().notify;
    const f = fakeTransport();
    const first = await handleQuote(await makeReq(goodParams()), env, {
      fetchFn: f.fn,
      nowMs: T0,
      notify: sharedNotify,
    });
    expect(first.headers.get("location")).toBe(QUOTE_SENT_ROUTE);
    expect(await countQuoteRequests(testEnv.LEADS_DB)).toBe(1);

    const second = await handleQuote(await makeReq(goodParams([["line", "fedi-post:1"]])), env, {
      fetchFn: f.fn,
      nowMs: T0 + 1000,
      notify: sharedNotify,
    });
    expect(second.headers.get("location")).toBe(QUOTE_ERROR_ROUTE);
    // Compensating delete removed the second row; only the first delivered quote remains.
    expect(await countQuoteRequests(testEnv.LEADS_DB)).toBe(1);
    const pushoverBodies = f.calls
      .filter((c) => c.url === PUSHOVER_URL)
      .map((c) => new URLSearchParams(c.body).get("message") ?? "");
    expect(pushoverBodies).toHaveLength(2);
    expect(pushoverBodies[1]).toContain("per-minute limit");
  });

  it("never sends a phantom alert when D1 quote cap is full", async () => {
    const f = fakeTransport();
    const first = await handleQuote(await makeReq(goodParams()), baseEnv(), {
      fetchFn: f.fn,
      nowMs: T0,
      notify: createDispatcher().notify,
      maxQuotes: 1,
    });
    expect(first.headers.get("location")).toBe(QUOTE_SENT_ROUTE);
    const f2 = fakeTransport();
    const second = await handleQuote(await makeReq(goodParams()), baseEnv(), {
      fetchFn: f2.fn,
      nowMs: T0 + 1000,
      notify: createDispatcher().notify,
      maxQuotes: 1,
    });
    expect(second.headers.get("location")).toBe(QUOTE_ERROR_ROUTE);
    expect(await countQuoteRequests(testEnv.LEADS_DB)).toBe(1);
    expect(f2.calls.filter((c) => c.url === PUSHOVER_URL)).toHaveLength(0);
  });

  it("rejects oversized selection_json (>8192 bytes) before D1 write or alert", async () => {
    const bigLines = Array.from({ length: 64 }, (_, i) => ({
      id: `${"a".repeat(58)}-${String(i).padStart(2, "0")}`,
      platform: `${"p".repeat(58)}-${String(i).padStart(2, "0")}`,
      format: "written_post",
      unit: "flat",
      default_quantity: "1",
      max_quantity: "10",
      low: "100.00",
      high: "200.00",
      formula: "flat",
      source: "Invented",
      as_of: "2026-11-20",
      references: [],
      metric: null,
    }));
    const bigTable = JSON.stringify({ ...SAMPLE_TABLE_OBJ, lines: bigLines });
    const p = new URLSearchParams();
    for (const l of bigLines) p.append("line", `${l.id}:1`);
    p.append("name", "Pat");
    p.append("email", "pat@brand.example");
    p.append("cf-turnstile-response", "tok");
    const f = fakeTransport();
    const { res } = await submit(p.toString(), baseEnv({ SPONSOR_PRICE_TABLE: bigTable }), f);
    expect(res.headers.get("location")).toBe(QUOTE_ERROR_ROUTE);
    expect(await countQuoteRequests(testEnv.LEADS_DB)).toBe(0);
    expect(f.calls.filter((c) => c.url === PUSHOVER_URL)).toHaveLength(0);
  });

  it("settles Pushover delivery promptly even when response.body.cancel() never settles", async () => {
    const ch = createPushoverChannel(PUSHOVER_TOKEN, PUSHOVER_USER)!;
    const stuckBody = {
      cancel: () => new Promise<void>(() => {}),
    } as unknown as ReadableStream<Uint8Array>;
    const fakeRes = { status: 200, body: stuckBody } as unknown as Response;
    const started = Date.now();
    const res = await ch.send(
      { subject: "Test", text: "Hello" },
      { fetchFn: (async () => fakeRes) as unknown as typeof fetch, timeoutMs: 2000 },
    );
    expect(res).toEqual({ ok: true });
    expect(Date.now() - started).toBeLessThan(1500);
  });

  it("treats a stale line.metric.as_of as stale and accounts for quote D1 writes in budgets", () => {
    const withStaleMetric = JSON.stringify({
      ...SAMPLE_TABLE_OBJ,
      lines: [
        {
          ...SAMPLE_TABLE_OBJ.lines[0],
          metric: {
            key: "avg_ccv",
            label: "Average CCV",
            value: "320",
            unit: "viewers",
            window: "30d",
            as_of: "2026-09-01",
            trust_label: "api",
            trust_method: "",
          },
        },
      ],
    });
    const table = parsePriceTable(withStaleMetric)!;
    expect(computeQuote(table, { lines: [{ id: "live-twitch", quantity: 2 }], modifiers: [] }, T0)).toBeNull();

    const base = { routeGatePerHour: 10, routeViewPerHour: 10, dailyAlertBudget: 20, dailySendBudget: 0 };
    const zero = { ...base, dailyAlertBudget: 0 };
    expect(worstCaseDailyWrites(base) - worstCaseDailyWrites(zero)).toBe(
      20 * (WRITES_PER_OP.alert + WRITES_PER_OP.inquiry + WRITES_PER_OP.quote),
    );
  });

  it("neutralizes markup and respects visitor_email=none in formatAlert", () => {
    const m = formatAlert(
      {
        kind: "quote_requested",
        atMs: T0,
        ref: "ABCDEF1234567890",
        name: "<b>Pat</b>",
        email: "pat@brand.example",
        brand: "@everyone",
        lineCount: 2,
        currency: "USD",
        totalLowCents: 10000,
        totalHighCents: 20000,
      },
      "none",
      "plain",
    );
    expect(m.text).not.toContain("pat@brand.example");
    expect(m.text).toContain("Email: a visitor.");
    expect(m.text).not.toMatch(/[<>]/);
    expect(m.text).not.toContain("@everyone");
    expect(m.text).toContain("Details on file.");
  });
});

describe("Turnstile and rate limits", () => {
  it("rejects failed Turnstile check, wrong action, or missing token without storing or alerting", async () => {
    const fail1 = await submit(goodParams(), baseEnv(), fakeTransport({ turnstileOk: false }));
    expect(fail1.res.headers.get("location")).toBe(QUOTE_ERROR_ROUTE);
    expect(await countQuoteRequests(testEnv.LEADS_DB)).toBe(0);
    expect(fail1.f.calls.filter((c) => c.url === PUSHOVER_URL)).toHaveLength(0);

    const wrongAction = await submit(goodParams(), baseEnv(), fakeTransport({ turnstileAction: "gate" }));
    expect(wrongAction.res.headers.get("location")).toBe(QUOTE_ERROR_ROUTE);
    expect(await countQuoteRequests(testEnv.LEADS_DB)).toBe(0);

    const noTok = new URLSearchParams({
      line: "live-twitch:2",
      name: "Pat",
      email: "pat@brand.example",
    }).toString();
    const failNoTok = await submit(noTok);
    expect(failNoTok.res.headers.get("location")).toBe(QUOTE_ERROR_ROUTE);
    expect(await countQuoteRequests(testEnv.LEADS_DB)).toBe(0);
  });

  it("requires a valid non-empty contact email (rejects missing, empty, or malformed email)", async () => {
    for (const emailVal of [undefined, "", "not-an-email"]) {
      const p = new URLSearchParams();
      p.append("line", "live-twitch:2");
      p.append("name", "Pat Sponsor");
      if (emailVal !== undefined) p.append("email", emailVal);
      p.append("cf-turnstile-response", "valid-turnstile-token");
      const f = fakeTransport();
      const { res } = await submit(p.toString(), baseEnv(), f);
      expect(res.headers.get("location")).toBe(QUOTE_ERROR_ROUTE);
      expect(await countQuoteRequests(testEnv.LEADS_DB)).toBe(0);
      expect(f.calls.filter((c) => c.url === PUSHOVER_URL)).toHaveLength(0);
    }
  });

  it("enforces per-client rate limiter with hashed IP key and daily budget", async () => {
    const lim = limiter(false);
    const blocked = await submit(goodParams(), baseEnv({ QUOTE_LIMITER: lim }));
    expect(blocked.res.status).toBe(429);
    expect(blocked.res.headers.get("retry-after")).toBe("60");
    expect(lim.keys).toHaveLength(1);
    expect(lim.keys[0]).toMatch(/^[0-9a-f]{32}$/);
    expect(lim.keys[0]).not.toContain("203.0.113");
    expect(await countQuoteRequests(testEnv.LEADS_DB)).toBe(0);

    // Daily budget cap.
    const budgeted = baseEnv({ DAILY_ALERT_BUDGET: "1" });
    const first = await submit(goodParams(), budgeted);
    expect(first.res.headers.get("location")).toBe(QUOTE_SENT_ROUTE);
    const second = await submit(goodParams(), budgeted);
    expect(second.res.status).toBe(503);
    expect(second.res.headers.get("retry-after")).toBe("3600");
    expect(await countQuoteRequests(testEnv.LEADS_DB)).toBe(1);
  });

  it("silently drops honeypot submissions without storing, alerting, or spending budget", async () => {
    const { res, f } = await submit(goodParams([["website", "https://spam.example"]]));
    expect(res.headers.get("location")).toBe(QUOTE_SENT_ROUTE);
    expect(await countQuoteRequests(testEnv.LEADS_DB)).toBe(0);
    expect(f.calls).toHaveLength(0);
  });

  it("enforces unlock cookie, origin, body size cap, and kill switch", async () => {
    const noCookie = await handleQuote(await makeReq(goodParams(), { cookie: null }), baseEnv(), {
      fetchFn: fakeTransport().fn,
      nowMs: T0,
    });
    expect(noCookie.status).toBe(303);
    expect(noCookie.headers.get("location")).toBe("/kit/retry/");

    const badOrigin = await handleQuote(
      await makeReq(goodParams(), { headers: { origin: "https://evil.example" } }),
      baseEnv(),
      { fetchFn: fakeTransport().fn, nowMs: T0 },
    );
    expect(badOrigin.status).toBe(403);

    const bigBody = `line=live-twitch:2&name=Pat&notes=${"x".repeat(QUOTE_LIMITS.maxBodyBytes + 1)}`;
    const tooBig = await submit(bigBody);
    expect(tooBig.res.status).toBe(413);

    const killed = await submit(goodParams(), baseEnv({ KIT_KILL: "1" }));
    expect(killed.res.status).toBe(503);
    expect(await countQuoteRequests(testEnv.LEADS_DB)).toBe(0);
    expect(killed.f.calls).toHaveLength(0);

    const killedSent = await handleQuote(
      await makeReq("", { method: "GET", path: QUOTE_SENT_ROUTE }),
      baseEnv({ KIT_KILL: "1" }),
      { fetchFn: fakeTransport().fn, nowMs: T0 },
    );
    expect(killedSent.status).toBe(503);
  });
});

describe("30-day D1 retention purge (clock-injected)", () => {
  const seedQuote = (ref: string, createdTs: number) =>
    insertQuoteRequest(testEnv.LEADS_DB, {
      ref,
      created_ts: createdTs,
      currency: "USD",
      selection_json: '{"lines":[{"id":"live-twitch","quantity":2}],"modifiers":[],"bundled":false}',
      n: 1,
      total_low_cents: 51200,
      total_high_cents: 96000,
      name: "Pat",
      email: "pat@brand.example",
      brand: "Acme",
      budget: "",
      notes: "hello",
      table_as_of: "2026-11-15",
    });

  it("validates QUOTE_RETENTION_DAYS with default 30 and hard max 90", () => {
    expect(DEFAULT_QUOTE_RETENTION_DAYS).toBe(30);
    expect(MAX_QUOTE_RETENTION_DAYS).toBe(90);
    expect(quoteRetentionDays(undefined)).toEqual({ days: 30, valid: true });
    expect(quoteRetentionDays("90")).toEqual({ days: 90, valid: true });
    expect(quoteRetentionDays("91")).toEqual({ days: 30, valid: false });
    expect(quoteRetentionDays("0")).toEqual({ days: 30, valid: false });
    expect(quoteRetentionDays("abc")).toEqual({ days: 30, valid: false });
  });

  it("keeps a row at exactly 30 days and purges one 1 ms older when clock advances", async () => {
    const tCreated = T0;
    await seedQuote("REF0000000000001", tCreated);
    await seedQuote("REF0000000000002", tCreated + 1);

    // At exactly 30 days after tCreated: both kept (strict <).
    const atExact30 = tCreated + 30 * DAY_MS;
    expect(await purgeExpiredQuotes({ DB: testEnv.DB, LEADS_DB: testEnv.LEADS_DB }, atExact30)).toBe(0);
    expect(await countQuoteRequests(testEnv.LEADS_DB)).toBe(2);

    // 1 ms past 30 days: REF1 is purged, REF2 (created 1 ms later) is still kept.
    expect(await purgeExpiredQuotes({ DB: testEnv.DB, LEADS_DB: testEnv.LEADS_DB }, atExact30 + 1)).toBe(1);
    const remaining = await testEnv.LEADS_DB.prepare("SELECT ref FROM quote_requests").all<{ ref: string }>();
    expect(remaining.results.map((r) => r.ref)).toEqual(["REF0000000000002"]);

    // Heartbeat written to kit_meta.
    const hb = await testEnv.LEADS_DB.prepare("SELECT value FROM kit_meta WHERE key = 'last_quote_purge_ts'").first<{
      value: number;
    }>();
    expect(hb?.value).toBe(atExact30 + 1);
  });

  it("hourly scheduled cron purges expired quote requests", async () => {
    const now = Date.now();
    await seedQuote("OLD0000000000001", now - 31 * DAY_MS);
    await seedQuote("NEW0000000000002", now - DAY_MS);
    const waits: Promise<unknown>[] = [];
    const ctx = { waitUntil: (p: Promise<unknown>) => void waits.push(p), passThroughOnException() {} } as never;
    await worker.scheduled(
      { cron: "5 * * * *" } as ScheduledController,
      {
        DB: testEnv.DB,
        LEADS_DB: testEnv.LEADS_DB,
        SITE_HOST: HOST,
        LINK_IDS: "[]",
        CLICK_LIMITER: limiter(),
      } as never,
      ctx,
    );
    await Promise.all(waits);
    const rows = await testEnv.LEADS_DB.prepare("SELECT ref FROM quote_requests").all<{ ref: string }>();
    expect(rows.results.map((r) => r.ref)).toEqual(["NEW0000000000002"]);
  });

  it("reserves hourly quote purge before variable-cost jobs under tight QUERY_BUDGET=13", async () => {
    const now = Date.now();
    await seedQuote("OLD0000000000009", now - 31 * DAY_MS);
    const stmts = [];
    for (let i = 0; i < 600; i++) {
      stmts.push(
        testEnv.DB.prepare("INSERT INTO click_events (ts, link_id) VALUES (?, 'example-one')").bind(now - 200 * DAY_MS - i),
      );
    }
    await testEnv.DB.batch(stmts);
    const waits: Promise<unknown>[] = [];
    const ctx = { waitUntil: (p: Promise<unknown>) => void waits.push(p), passThroughOnException() {} } as never;
    await worker.scheduled(
      { cron: "5 * * * *" } as ScheduledController,
      {
        DB: testEnv.DB,
        LEADS_DB: testEnv.LEADS_DB,
        SITE_HOST: HOST,
        LINK_IDS: "[]",
        CLICK_LIMITER: limiter(),
        QUERY_BUDGET: "13",
      } as never,
      ctx,
    );
    await Promise.all(waits);
    expect(await countQuoteRequests(testEnv.LEADS_DB)).toBe(0);
    const hb = await testEnv.LEADS_DB.prepare("SELECT value FROM kit_meta WHERE key = 'last_quote_purge_ts'").first<{
      value: number;
    }>();
    expect(hb?.value).toBeGreaterThan(0);
  });

  it("does not skip separation proof for quotes when lead purge exhausts the query meter", async () => {
    // Direct check: purgeExpiredLeads must NOT invoke onSeparationProven when separationMeter is exhausted.
    let proven = false;
    const purged = await purgeExpiredLeads(
      { DB: testEnv.DB, LEADS_DB: testEnv.LEADS_DB },
      T0,
      {
        separationMeter: new QueryMeter(0),
        onSeparationProven: () => {
          proven = true;
        },
      },
    );
    expect(purged).toBe(0);
    expect(proven).toBe(false);

    // Scheduled check: under QUERY_BUDGET=5 (below LEAD_FIRST_MIN_BUDGET), earlier jobs leave
    // fewer than SEPARATION_QUERIES (3) queries when purgeLeads runs. Because separation was NOT
    // proven, purgeQuotes must NOT set separationAlreadyProven=true and must NOT purge without proof.
    const now = Date.now();
    await seedQuote("EXHAUST000000001", now - 31 * DAY_MS);
    await testEnv.DB.prepare("INSERT INTO click_events (ts, link_id) VALUES (?, 'example-one')")
      .bind(now - 200 * DAY_MS)
      .run();
    const waits: Promise<unknown>[] = [];
    const ctx = { waitUntil: (p: Promise<unknown>) => void waits.push(p), passThroughOnException() {} } as never;
    await worker.scheduled(
      { cron: "5 * * * *" } as ScheduledController,
      {
        DB: testEnv.DB,
        LEADS_DB: testEnv.LEADS_DB,
        SITE_HOST: HOST,
        LINK_IDS: "[]",
        CLICK_LIMITER: limiter(),
        QUERY_BUDGET: "5",
      } as never,
      ctx,
    );
    await Promise.all(waits);
    expect(await countQuoteRequests(testEnv.LEADS_DB)).toBe(1);
  });
});

describe("owner pull (export) and delete paths with read-back verification", () => {
  it("authenticates pull and delete, exports stored quotes, and proves deletion by read-back", async () => {
    // Store two quote requests via the public route.
    const r1 = await submit(goodParams());
    expect(r1.res.headers.get("location")).toBe(QUOTE_SENT_ROUTE);
    const r2 = await submit(goodParams([["line", "fedi-post:1"]]));
    expect(r2.res.headers.get("location")).toBe(QUOTE_SENT_ROUTE);

    // Unauthenticated pull/delete refused (401); unconfigured token fails closed (503).
    const unauth = await handleQuote(new Request(`${ORIGIN}${QUOTE_ADMIN_PULL_ROUTE}`), baseEnv(), { nowMs: T0 });
    expect(unauth.status).toBe(401);
    const uncfg = await handleQuote(
      new Request(`${ORIGIN}${QUOTE_ADMIN_PULL_ROUTE}`, { headers: { authorization: `Bearer ${ADMIN_TOKEN}` } }),
      baseEnv({ QUOTE_ADMIN_TOKEN: undefined }),
      { nowMs: T0 },
    );
    expect(uncfg.status).toBe(503);

    // Pull returns both stored quotes.
    const pullRes = await handleQuote(
      new Request(`${ORIGIN}${QUOTE_ADMIN_PULL_ROUTE}`, { headers: { authorization: `Bearer ${ADMIN_TOKEN}` } }),
      baseEnv(),
      { nowMs: T0 },
    );
    expect(pullRes.status).toBe(200);
    const pulled = (await pullRes.json()) as { quotes: Array<{ ref: string; total_low_cents: number }> };
    expect(pulled.quotes).toHaveLength(2);
    const firstRef = pulled.quotes[0]!.ref;

    // Delete the first quote by ref.
    const delRes = await handleQuote(
      new Request(`${ORIGIN}${QUOTE_ADMIN_PREFIX}${firstRef}`, {
        method: "DELETE",
        headers: { authorization: `Bearer ${ADMIN_TOKEN}` },
      }),
      baseEnv(),
      { nowMs: T0 },
    );
    expect(delRes.status).toBe(200);
    expect(await delRes.json()).toEqual({ deleted: true, ref: firstRef });

    // Read-back via pull confirms the deleted quote is gone and only the second remains.
    const readBackRes = await handleQuote(
      new Request(`${ORIGIN}${QUOTE_ADMIN_PULL_ROUTE}`, { headers: { authorization: `Bearer ${ADMIN_TOKEN}` } }),
      baseEnv(),
      { nowMs: T0 },
    );
    const after = (await readBackRes.json()) as { quotes: Array<{ ref: string }> };
    expect(after.quotes).toHaveLength(1);
    expect(after.quotes[0]!.ref).not.toBe(firstRef);

    // Deleting the same ref again returns 404.
    const delAgain = await handleQuote(
      new Request(`${ORIGIN}${QUOTE_ADMIN_PREFIX}${firstRef}`, {
        method: "DELETE",
        headers: { authorization: `Bearer ${ADMIN_TOKEN}` },
      }),
      baseEnv(),
      { nowMs: T0 },
    );
    expect(delAgain.status).toBe(404);
  });
});
