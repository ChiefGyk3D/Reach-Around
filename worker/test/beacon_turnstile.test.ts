// SPDX-License-Identifier: Apache-2.0
// Part of #783: synthetic Turnstile proofs at the beacon mint.
import { env as testEnv } from "cloudflare:workers";
import { afterEach, describe, expect, it, vi } from "vitest";
import { handleMint, type MintEnv } from "../src/beacon";

const base: MintEnv = {
  DB: testEnv.DB, SITES: JSON.stringify({ links: { hosts: ["links.example.test"], mode: "beacon", pages: ["home"] } }),
  BEACON_MODE: "observe", BEACON_HMAC_KEY: "k".repeat(32), VIEW_HASH_SECRET: btoa("s".repeat(32)),
  MINT_LIMITER: { limit: async () => ({ success: true }) },
};
const req = (body?: string) => new Request("https://worker.example.test/e/t", {
  method: "POST", headers: { Origin: "https://links.example.test", "CF-Connecting-IP": "198.51.100.7", ...(body === undefined ? {} : { "Content-Length": String(new TextEncoder().encode(body).length) }) }, body,
});
const proof = JSON.stringify({ cf_turnstile_response: "proof" });
const enabled = { ...base, BEACON_BOT_CHECK: "turnstile", TURNSTILE_BEACON_SECRET: "beacon-secret" };
afterEach(() => vi.unstubAllGlobals());
describe("beacon Turnstile mint", () => {
  it.each([
    ["uppercase host", "https://LINKS.EXAMPLE.TEST", undefined, "links.example.test", true],
    ["default port", "https://links.example.test:443", undefined, "links.example.test", true],
    ["non-default port", "https://links.example.test:444", undefined, "links.example.test", false],
    ["trailing dot", "https://links.example.test.", undefined, "links.example.test", false],
    ["punycode IDN", "https://xn--bcher-kva.example", undefined, "xn--bcher-kva.example", true],
    ["Unicode IDN", "https://bücher.example", undefined, "xn--bcher-kva.example", true],
    ["Origin credentials", "https://user:pass@links.example.test", undefined, "links.example.test", false],
    ["Origin ftp", "ftp://links.example.test", undefined, "links.example.test", false],
    ["Origin path", "https://links.example.test/page", undefined, "links.example.test", false],
    ["Origin query", "https://links.example.test/?q=1", undefined, "links.example.test", false],
    ["Origin fragment", "https://links.example.test/#part", undefined, "links.example.test", false],
    ["Ping-From credentials", "https://links.example.test", "https://user:pass@links.example.test/page", "links.example.test", false],
    ["Ping-From ftp", "https://links.example.test", "ftp://links.example.test/page", "links.example.test", false],
  ])("validates %s before siteverify", async (_label, origin, from, host, accepted) => {
    const vendor = vi.fn(async () => Response.json({ success: true, hostname: host, action: "beacon" }));
    vi.stubGlobal("fetch", vendor);
    const request = req(proof);
    request.headers.set("Origin", origin);
    if (from !== undefined) request.headers.set("Ping-From", from);
    const response = await handleMint(request, { ...enabled, SITES: JSON.stringify({ links: { hosts: [host], mode: "beacon", pages: ["home"] } }) });
    expect(response.status).toBe(accepted ? 200 : 204);
    if (!accepted) expect(await response.text()).toBe("");
    expect(vendor).toHaveBeenCalledTimes(accepted ? 1 : 0);
  });
  it("refuses appended Origin values before siteverify", async () => {
    const vendor = vi.fn();
    vi.stubGlobal("fetch", vendor);
    const headers = new Headers({ "CF-Connecting-IP": "198.51.100.7", "Content-Length": String(new TextEncoder().encode(proof).length) });
    headers.append("Origin", "https://links.example.test");
    headers.append("Origin", "https://links.example.test");
    const response = await handleMint(new Request("https://worker.example.test/e/t", { method: "POST", headers, body: proof }), enabled);
    expect(response.status).toBe(204); expect(await response.text()).toBe("");
    expect(vendor).not.toHaveBeenCalled();
  });
  it("preserves the default behavior with none", async () => {
    const vendor = vi.fn();
    vi.stubGlobal("fetch", vendor);
    const a = await handleMint(req(), base);
    const extra = JSON.stringify({ cf_turnstile_response: "proof", extra: true });
    const b = await handleMint(req(extra), { ...base, BEACON_BOT_CHECK: "none" });
    const strict = await handleMint(req(extra), enabled);
    expect(strict.status).toBe(204);
    expect(vendor).not.toHaveBeenCalled();
    expect(a.status).toBe(200); expect(b.status).toBe(200); expect([...a.headers]).toEqual([...b.headers]);
    const aa = await a.json() as { ttl: number; t: string }; const bb = await b.json() as typeof aa;
    expect(aa.ttl).toBe(bb.ttl); expect(aa.t).toMatch(/^b1\./); expect(bb.t).toMatch(/^b1\./);
  });
  it("honors a siteverify rejection of a reused response and never sends the visitor address", async () => {
    let calls = 0;
    vi.stubGlobal("fetch", vi.fn(async (_url: unknown, init: RequestInit) => {
      expect([...((init.body as URLSearchParams).keys())].sort()).toEqual(["response", "secret"]);
      expect((init.body as URLSearchParams).get("secret")).toBe("beacon-secret");
      return Response.json({ success: ++calls === 1, hostname: "links.example.test", action: "beacon" });
    }));
    expect((await handleMint(req(proof), enabled)).status).toBe(200);
    const replay = await handleMint(req(proof), enabled); expect(replay.status).toBe(204); expect(await replay.text()).toBe("");
  });
  it.each([
    ["https://attacker.example", "https://links.example.test"],
    ["https://links.example.test", "https://attacker.example"],
    ["null", "https://links.example.test"],
    ["https://links.example.test", "not a URL"],
  ])("refuses conflicting or invalid Origin %s and Ping-From %s", async (origin, from) => {
    const vendor = vi.fn(async () => Response.json({ success: true, hostname: "links.example.test", action: "beacon" }));
    vi.stubGlobal("fetch", vendor);
    const request = req(proof);
    request.headers.set("Origin", origin); request.headers.set("Ping-From", from);
    const response = await handleMint(request, enabled);
    expect(response.status).toBe(204); expect(await response.text()).toBe("");
    expect(vendor).not.toHaveBeenCalled();
  });
  it("accepts agreeing Origin and Ping-From headers", async () => {
    const vendor = vi.fn(async () => Response.json({ success: true, hostname: "links.example.test", action: "beacon" }));
    vi.stubGlobal("fetch", vendor);
    const request = req(proof); request.headers.set("Ping-From", "https://links.example.test/page");
    expect((await handleMint(request, enabled)).status).toBe(200);
    expect(vendor).toHaveBeenCalledOnce();
  });
  it.each([
    ["invalid bot check", proof, { ...enabled, BEACON_BOT_CHECK: "Turnstile" }],
    ["missing secret", proof, { ...enabled, TURNSTILE_BEACON_SECRET: undefined }],
    ["missing body", undefined, enabled],
    ["malformed JSON", '{"cf_turnstile_response":', enabled],
    ["duplicate keys", '{"cf_turnstile_response":"a","cf_turnstile_response":"b"}', enabled],
    ["extra keys", JSON.stringify({ cf_turnstile_response: "proof", extra: true }), enabled],
    ["oversized body", JSON.stringify({ cf_turnstile_response: "x".repeat(5000) }), enabled],
    ["missing proof", "{}", enabled],
    ["oversized proof", JSON.stringify({ cf_turnstile_response: "x".repeat(2049) }), enabled],
  ])("refuses %s before siteverify", async (_label, body, env) => {
    const vendor = vi.fn(async () => Response.json({ success: true, hostname: "links.example.test", action: "beacon" }));
    vi.stubGlobal("fetch", vendor);
    const res = await handleMint(req(body), env);
    expect(res.status).toBe(204); expect(await res.text()).toBe("");
    expect(vendor).toHaveBeenCalledTimes(0);
  });
  it("refuses a siteverify exception", async () => {
    const vendor = vi.fn(async () => { throw new Error("vendor error"); });
    vi.stubGlobal("fetch", vendor);
    const res = await handleMint(req(proof), enabled);
    expect(res.status).toBe(204); expect(await res.text()).toBe("");
    expect(vendor).toHaveBeenCalledTimes(1);
  });
});
