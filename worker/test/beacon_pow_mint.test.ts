// SPDX-License-Identifier: Apache-2.0
// Part of #783.
import { env as testEnv } from "cloudflare:workers";
import { afterEach, describe, expect, it, vi } from "vitest";
import { handleMint, type MintEnv } from "../src/beacon";
import { issueChallenge, proofEncoding } from "../src/pow";

const now = 1800000000;
const host = "links.example.test";
const base: MintEnv = {
  DB: testEnv.DB, SITES: JSON.stringify({ links: { hosts: [host], mode: "beacon", pages: ["home"] } }),
  BEACON_MODE: "observe", BEACON_BOT_CHECK: "pow", BEACON_HMAC_KEY: "k".repeat(32),
  BEACON_POW_HMAC_KEY: "p".repeat(32), VIEW_HASH_SECRET: btoa("s".repeat(32)),
  MINT_LIMITER: { limit: async () => ({ success: true }) },
};
const request = (body: string, headers: Record<string, string> = {}) => new Request("https://worker.example.test/e/t", {
  method: "POST", headers: { Origin: `https://${host}`, "CF-Connecting-IP": "198.51.100.7", ...headers }, body,
});
async function solved(site = "links", hostname = host, issued = now) {
  const token = await issueChallenge(base, site, hostname, issued);
  expect(token).not.toBeNull();
  let twelve = "", eleven = "";
  for (let i = 0; i < 100000 && (!twelve || !eleven); i++) {
    const hash = new Uint8Array(await crypto.subtle.digest("SHA-256", proofEncoding(token!, String(i))));
    if (hash[0] === 0 && (hash[1]! & 0xf0) === 0) twelve = String(i);
    if (hash[0] === 0 && (hash[1]! & 0xf0) === 0x10) eleven = String(i);
  }
  expect(twelve).not.toBe(""); expect(eleven).not.toBe("");
  return { pow_challenge: token!, pow_solution: twelve, eleven };
}
async function refused(body: string, env: MintEnv = base, headers: Record<string, string> = {}) {
  const res = await handleMint(request(body, headers), env, now * 1000);
  expect(res.status).toBe(204); expect(await res.text()).toBe("");
  expect(res.headers.has("Cache-Control")).toBe(false);
}
afterEach(() => vi.unstubAllGlobals());
describe("proof at beacon mint", () => {
  it("mints and permits replay during the challenge lifetime", async () => {
    const { eleven: _eleven, ...proof } = await solved();
    for (let i = 0; i < 2; i++) {
      const res = await handleMint(request(JSON.stringify(proof)), base, now * 1000);
      expect(res.status).toBe(200);
      const data = await res.json() as { t: string; ttl: number };
      expect(data.t).toMatch(/^b1\./); expect(data.ttl).toBe(900);
    }
  });
  it("refuses invalid bindings, tampering, expiry, and eleven bits", async () => {
    const { eleven, ...proof } = await solved();
    await refused(JSON.stringify({ ...proof, pow_solution: eleven }));
    await refused(JSON.stringify({ ...proof, pow_challenge: proof.pow_challenge + "A" }));
    for (const value of [await solved("other"), await solved("links", "other.example.test"), await solved("links", host, now - 60)]) {
      await refused(JSON.stringify({ pow_challenge: value.pow_challenge, pow_solution: value.pow_solution }));
    }
    await refused(JSON.stringify(proof), { ...base, BEACON_POW_HMAC_KEY: undefined });
    await refused(JSON.stringify(proof), base, { "Ping-From": "https://other.example.test/page" });
  }, 30000);
  it("requires exactly the bounded proof fields", async () => {
    const { eleven: _eleven, ...proof } = await solved();
    for (const value of [{}, { pow_challenge: proof.pow_challenge }, { ...proof, extra: 1 },
      { ...proof, pow_challenge: "" }, { ...proof, pow_challenge: "é" }, { ...proof, pow_challenge: "x".repeat(601) },
      { ...proof, pow_solution: 1 }, { ...proof, pow_solution: "" }, { ...proof, pow_solution: "12345678901" },
      { ...proof, pow_solution: "1a" }, [], null]) await refused(JSON.stringify(value)!);
    await refused('{"pow_challenge":"a","pow_challenge":"b","pow_solution":"1"}');
    await refused("x".repeat(4097));
  });
  it("requires both Turnstile and the proof in both mode", async () => {
    const { eleven, ...proof } = await solved();
    const env = { ...base, BEACON_BOT_CHECK: "both", TURNSTILE_BEACON_SECRET: "beacon-secret" };
    const vendor = vi.fn(async () => Response.json({ success: true, hostname: host, action: "beacon" }));
    vi.stubGlobal("fetch", vendor);
    await refused(JSON.stringify(proof), env);
    await refused(JSON.stringify({ cf_turnstile_response: "proof" }), env);
    await refused(JSON.stringify({ ...proof, pow_solution: eleven, cf_turnstile_response: "proof" }), env);
    const body = JSON.stringify({ ...proof, cf_turnstile_response: "proof" });
    expect((await handleMint(request(body), env, now * 1000)).status).toBe(200);
    vi.stubGlobal("fetch", vi.fn(async () => Response.json({ success: false, hostname: host, action: "beacon" })));
    await refused(body, env);
  });
  it("refuses opt-out, kill switches, and limiter before proof verification", async () => {
    const { eleven: _eleven, ...proof } = await solved();
    const body = JSON.stringify(proof);
    const limit = vi.fn(async () => ({ success: true }));
    await refused(body, { ...base, MINT_LIMITER: { limit } }, { DNT: "1" });
    await refused(body, { ...base, MINT_LIMITER: { limit }, CLICKS_KILL: "1", VIEWS_KILL: "1" });
    expect(limit).not.toHaveBeenCalled();
    const denied = vi.fn(async () => ({ success: false }));
    await refused(body, { ...base, MINT_LIMITER: { limit: denied } });
    expect(denied).toHaveBeenCalledOnce();
  });
});
