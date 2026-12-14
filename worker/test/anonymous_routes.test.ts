// SPDX-License-Identifier: Apache-2.0
// Part of #1085. Anonymous routing must never enter the identified lane.
import { env } from "cloudflare:workers";
import { beforeEach, describe, expect, it } from "vitest";
import { anonymousLane, ANONYMOUS_PER_SITE_HOURLY_CEILING } from "../src/anonymous";
import { handleClick, type Env } from "../src/click";
import { handleView, type ViewEnv } from "../src/view";
import { beacon, CHROME_UA, SECRET } from "./views/helpers";

const DB = env.DB;
const SITES = JSON.stringify({ site: { hosts: ["site.example.test"], mode: "beacon", pages: ["home"], link_ids: { link: "home" } } });
const limiter = { limit: async () => ({ success: true }) };
const config = { DB, SITES, ANON_COUNTS: "on", VIEW_HASH_SECRET: SECRET, BEACON_MODE: "off", CLICK_LIMITER: limiter, VIEW_LIMITER: limiter };
const identified = ["click_events", "view_events", "visitor_seen", "budget_use", "token_claim", "mint_site_hour", "view_lane", "click_ceiling", "click_setup_flag", "view_meta", "view_city_daily", "click_src_daily", "click_country_daily", "click_landing_daily", "click_hop_daily", "click_budget", "click_budget_lh", "click_capacity"];
const tables = ["anonymous_weekly", "anonymous_ceiling", ...identified];
const count = async (table: string) => (await DB.prepare(`SELECT COUNT(*) AS n FROM ${table}`).first<{ n: number }>())!.n;
const empty = async (names: string[]) => { for (const table of names) expect(await count(table), table).toBe(0); };
const tuple = async (response: Response) => ({ status: response.status, body: await response.text(), headers: [...response.headers.entries()].sort(([a, av], [b, bv]) => a.localeCompare(b) || av.localeCompare(bv)) });
const canonical = () => tuple(new Response(null, { status: 204 }));

beforeEach(async () => { for (const table of tables) await DB.prepare(`DELETE FROM ${table}`).run(); });

// Part of #1085. Observe every header-reading API on the Request passed to the lane.
function observeHeaders(request: Request, reads: string[]): Request {
  const headers = request.headers;
  const proxy = new Proxy(headers, { get(target, prop) {
    if (prop === "get" || prop === "has") return (name: string) => { reads.push(name.toLowerCase()); return target[prop](name); };
    const value = Reflect.get(target, prop, target);
    if (prop === "entries" || prop === "keys" || prop === "values" || prop === "forEach" || prop === Symbol.iterator) {
      return (...args: unknown[]) => { reads.push("ITERATED"); return Reflect.apply(value, target, args); };
    }
    return typeof value === "function" ? value.bind(target) : value;
  } });
  Object.defineProperty(request, "headers", { value: proxy });
  return request;
}

it("Part of #1085: observes header reads and iteration in the anonymous lane", async () => {
  const reads: string[] = [];
  const request = observeHeaders(new Request("https://worker.example.test/e/c/link?a=1", { headers: { Origin: "https://site.example.test", "CF-Connecting-IP": "198.51.100.7" } }), reads);
  await anonymousLane(request, config, "click", () => "link", Date.now());
  expect(reads.every((name) => name === "origin" || name === "ping-from" || name === "cf-connecting-ip")).toBe(true);
  expect(reads).not.toContain("ITERATED");
  expect(await count("anonymous_weekly")).toBe(1);
  const iterate = (headers: Headers) => Array.from(headers);
  iterate(request.headers);
  expect(reads).toContain("ITERATED");
});

describe.each(["click", "view"] as const)("Part of #1085: %s anonymous route", (kind) => {
  const path = kind === "click" ? "/e/c/link" : "/e/v/home";
  function request(query: string, signal: boolean, target = path, origin = "https://site.example.test"): Request {
    const headers = { Origin: origin, "User-Agent": CHROME_UA, "CF-Connecting-IP": "198.51.100.7", ...(signal ? { "Sec-GPC": "1" } : {}) };
    if (kind === "view") return beacon({ path: `${target}${query}`, headers });
    return new Request(`https://worker.example.test${target}${query}`, { method: "POST", headers });
  }
  async function send(query: string, signal = true, settings: Record<string, unknown> = {}, target = path, origin = "https://site.example.test") {
    const req = request(query, signal, target, origin);
    const response = kind === "click" ? await handleClick(req, { ...config, ...settings } as Env) : await handleView(req, { ...config, ...settings } as ViewEnv);
    expect(await tuple(response)).toEqual(await canonical());
  }
  it("admits a marked opt-out without identified writes", async () => {
    await send("?a=1");
    expect(await count("anonymous_weekly")).toBe(1);
    await empty(identified);
  });
  it("writes identified data for the same valid request without marker or signal", async () => {
    await send("", false);
    expect(await count(kind === "click" ? "click_events" : "view_events")).toBe(1);
    await empty(["anonymous_weekly", "anonymous_ceiling"]);
  });
  it("rejects each incomplete or malformed request without any writes", async () => {
    const cases: Array<[string, boolean, Record<string, unknown>?, string?, string?]> = [
      ["?a=1", false], ["?a=1&t=x", false], ["?%61=1", false], ["?A=1", false], ["?a=1&a=1", false], ["", true], ["?a=1&t=x", true], ["?%61=1", true], ["?a=1&l=home", true],
      ["?A=1", true], ["?a=1&a=1", true], ["?a=0", true],
      ["?a=1", true, { ANON_COUNTS: "off" }], ["?a=1", true, { ANON_COUNTS: "cleanup" }],
      ["?a=1", true, {}, path, "https://other.example.test"],
      ["?a=1", true, {}, kind === "click" ? "/e/c/missing" : "/e/v/missing"],
      ["?a=1", true, kind === "click" ? { CLICKS_KILL_SITES: "site" } : { VIEWS_KILL_SITES: "site" }],
      ["?a=1", true, kind === "click" ? { CLICKS_KILL: "1" } : { VIEWS_KILL: "1" }],
    ];
    for (const [query, signal, settings, target, origin] of cases) {
      await send(query, signal, settings, target, origin);
      await empty(tables);
    }
  });
  it("rejects an edge-mode view without writes", async () => {
    if (kind !== "view") return;
    const edge = JSON.stringify({ site: { hosts: ["site.example.test"], mode: "edge", pages: ["home"], link_ids: { link: "home" } } });
    await send("?a=1", true, { SITES: edge });
    await empty(tables);
  });
  it("returns the same response when the ceiling is exhausted", async () => {
    const now = new Date();
    await DB.prepare("INSERT INTO anonymous_ceiling (site, day, n) VALUES (?, ?, ?)")
      .bind(`site~${now.toISOString().slice(11, 13)}`, now.toISOString().slice(0, 10), ANONYMOUS_PER_SITE_HOURLY_CEILING).run();
    await send("?a=1");
    await empty(["anonymous_weekly", ...identified]);
    expect(await count("anonymous_ceiling")).toBe(1);
  });
  it("limits each client independently without storing its key", async () => {
    const calls = new Map<string, number>();
    const limited = { limit: async ({ key }: { key: string }) => {
      const n = (calls.get(key) ?? 0) + 1;
      calls.set(key, n);
      return { success: n <= 1 };
    } };
    const settings = kind === "click" ? { CLICK_LIMITER: limited } : { VIEW_LIMITER: limited };
    const sendClient = async (ip: string) => {
      const req = new Request(`https://worker.example.test${path}?a=1`, { method: "POST", headers: { Origin: "https://site.example.test", "Sec-GPC": "1", "CF-Connecting-IP": ip } });
      const response = kind === "click" ? await handleClick(req, { ...config, ...settings } as Env) : await handleView(req, { ...config, ...settings } as ViewEnv);
      expect(await tuple(response)).toEqual(await canonical());
    };
    await sendClient("198.51.100.7");
    await sendClient("198.51.100.7");
    await sendClient("198.51.100.8");
    expect((await DB.prepare("SELECT n FROM anonymous_weekly").first<{ n: number }>())!.n).toBe(2);
    expect([...calls.keys()].every((key) => !key.includes("198.51.100"))).toBe(true);
    await empty(identified);
  });
  it("accepts DNT and Ping-From for a registered target", async () => {
    const req = new Request(`https://worker.example.test${path}?a=1`, { method: "POST", headers: { DNT: "1", "Ping-From": "https://site.example.test/" } });
    const response = kind === "click" ? await handleClick(req, config as Env) : await handleView(req, config as ViewEnv);
    expect(await tuple(response)).toEqual(await canonical());
    expect(await count("anonymous_weekly")).toBe(1);
    await empty(identified);
  });
});

// Part of #1085. These early returns discard the unread view body.
it("Part of #1085: discards anonymous and dropped view bodies", async () => {
  for (const [query, signal] of [["?a=1", true], ["?a=1", false], ["?a=1&" + "x".repeat(2100), true]] as const) {
    let cancelled = false;
    const body = new ReadableStream({ cancel() { cancelled = true; } });
    const req = new Request(`https://worker.example.test/e/v/home${query}`, { method: "POST", headers: { Origin: "https://site.example.test", ...(signal ? { "Sec-GPC": "1" } : {}) }, body, duplex: "half" } as RequestInit);
    expect(await tuple(await handleView(req, config as ViewEnv))).toEqual(await canonical());
    expect(cancelled).toBe(true);
  }
});
