// SPDX-License-Identifier: Apache-2.0
// Part of #1085. Anonymous routing must never enter the identified lane.
import { env } from "cloudflare:workers";
import { beforeEach, describe, expect, it } from "vitest";
import { handleClick, type Env } from "../src/click";
import { handleView, type ViewEnv } from "../src/view";

const DB = env.DB;
const SITES = JSON.stringify({ site: { hosts: ["site.example.test"], mode: "beacon", pages: ["home"], link_ids: { link: "home" } } });
const config = { DB, SITES, ANON_COUNTS: "on", CLICK_LIMITER: { limit: async () => ({ success: true }) } };
const tables = ["anonymous_weekly", "anonymous_ceiling", "click_events", "view_events", "visitor_seen", "counters"];
const count = async (table: string) => (await DB.prepare(`SELECT COUNT(*) AS n FROM ${table}`).first<{ n: number }>())!.n;

beforeEach(async () => { for (const table of tables) await DB.prepare(`DELETE FROM ${table}`).run(); });

describe.each(["click", "view"] as const)("Part of #1085: %s anonymous route", (kind) => {
  const path = kind === "click" ? "/e/c/link" : "/e/v/home";
  async function send(query: string, signal = true, extra: Record<string, string> = {}, settings: Record<string, unknown> = {}) {
    const req = new Request(`https://worker.example.test${path}${query}`, { method: "POST", headers: { Origin: "https://site.example.test", ...(signal ? { "Sec-GPC": "1" } : {}), ...extra } });
    const reads: string[] = [];
    const headers = new Proxy(req.headers, { get(target, prop) {
      if (prop === "get") return (name: string) => { reads.push(name.toLowerCase()); return target.get(name); };
      const value = Reflect.get(target, prop, target);
      return typeof value === "function" ? value.bind(target) : value;
    } });
    const observed = new Proxy(req, { get(target, prop) { return prop === "headers" ? headers : Reflect.get(target, prop, target); } });
    const response = kind === "click" ? await handleClick(observed, { ...config, ...settings } as Env) : await handleView(observed, { ...config, ...settings } as ViewEnv);
    expect(response.status).toBe(204);
    expect(await response.text()).toBe("");
    return reads;
  }
  it("admits only the marked opt-out and reads no identifying headers", async () => {
    const reads = await send("?a=1");
    expect(reads.filter((h) => ["cf-connecting-ip", "user-agent", "referer", "cf-ipcountry"].includes(h))).toEqual([]);
    expect(await count("anonymous_weekly")).toBe(1);
    for (const table of ["click_events", "view_events", "visitor_seen", "counters"]) expect(await count(table)).toBe(0);
  });
  it("accepts DNT and Ping-From for a registered target", async () => {
    const req = new Request(`https://worker.example.test${path}?a=1`, { method: "POST", headers: { DNT: "1", "Ping-From": "https://site.example.test/" } });
    const response = kind === "click" ? await handleClick(req, config as Env) : await handleView(req, config as ViewEnv);
    expect(response.status).toBe(204);
    expect(await count("anonymous_weekly")).toBe(1);
  });
  it("rejects unknown targets and sites", async () => {
    for (const [target, origin] of [[kind === "click" ? "/e/c/missing" : "/e/v/missing", "https://site.example.test"], [path, "https://other.example.test"]]) {
      const req = new Request(`https://worker.example.test${target}?a=1`, { method: "POST", headers: { "Sec-GPC": "1", Origin: origin! } });
      const response = kind === "click" ? await handleClick(req, config as Env) : await handleView(req, config as ViewEnv);
      expect(response.status).toBe(204);
    }
    if (kind === "view") {
      const edge = JSON.stringify({ site: { hosts: ["site.example.test"], mode: "edge", pages: ["home"], link_ids: { link: "home" } } });
      await send("?a=1", true, {}, { SITES: edge });
    }
    expect(await count("anonymous_weekly")).toBe(0);
  });
  it("discards missing signals, malformed markers, modes, and kill switches", async () => {
    await send("?a=1", false);
    await send("?t=token");
    for (const q of ["?a=1&t=x", "?a=0", "?a=1&a=1"]) await send(q);
    for (const mode of ["off", "cleanup", ""]) await send("?a=1", true, {}, { ANON_COUNTS: mode });
    await send("?a=1", true, {}, kind === "click" ? { CLICKS_KILL: "1" } : { VIEWS_KILL: "1" });
    await send("?a=1", true, {}, kind === "click" ? { CLICKS_KILL_SITES: "site" } : { VIEWS_KILL_SITES: "site" });
    expect(await count("anonymous_weekly")).toBe(0);
    expect(await count("anonymous_ceiling")).toBe(0);
  });
});

// Part of #1085. These early returns discard the unread view body.
it("discards anonymous and dropped view bodies", async () => {
  for (const [query, signal] of [["?a=1", true], ["?a=1", false], ["?a=1&" + "x".repeat(2100), true]] as const) {
    let cancelled = false;
    const body = new ReadableStream({ cancel() { cancelled = true; } });
    const req = new Request(`https://worker.example.test/e/v/home${query}`, { method: "POST", headers: { Origin: "https://site.example.test", ...(signal ? { "Sec-GPC": "1" } : {}) }, body, duplex: "half" } as RequestInit);
    expect((await handleView(req, config as ViewEnv)).status).toBe(204);
    expect(cancelled).toBe(true);
  }
});
