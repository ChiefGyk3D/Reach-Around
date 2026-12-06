// SPDX-License-Identifier: Apache-2.0
// Part of #783.
import { env as testEnv } from "cloudflare:workers";
import { afterEach, describe, expect, it, vi } from "vitest";
import { handleMint, type MintEnv } from "../src/beacon";
import { issueChallenge, proofEncoding, verifyProof } from "../src/pow";
import { verifyTurnstile } from "../src/kit/turnstile";
import { loadSites, siteForRequest } from "../src/sites";

vi.mock("../src/pow", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../src/pow")>();
  return { ...actual, verifyProof: vi.fn(actual.verifyProof) };
});
vi.mock("../src/kit/turnstile", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../src/kit/turnstile")>();
  return { ...actual, verifyTurnstile: vi.fn(actual.verifyTurnstile) };
});
vi.mock("../src/sites", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../src/sites")>();
  return { ...actual, siteForRequest: vi.fn(actual.siteForRequest) };
});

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
afterEach(() => { vi.unstubAllGlobals(); vi.clearAllMocks(); });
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
      vi.mocked(verifyProof).mockClear();
      await refused(JSON.stringify({ pow_challenge: value.pow_challenge, pow_solution: value.pow_solution }));
      // Kills mutations that bypass site or hostname binding inside proof verification.
      expect(verifyProof).toHaveBeenCalledOnce();
      expect(await vi.mocked(verifyProof).mock.results[0]!.value).toBe(false);
    }
    await refused(JSON.stringify(proof), { ...base, BEACON_POW_HMAC_KEY: undefined });
    await refused(JSON.stringify(proof), base, { "Ping-From": "https://other.example.test/page" });
  }, 30000);
  it("requires exactly the bounded proof fields", async () => {
    const { eleven: _eleven, ...proof } = await solved();
    for (const value of [{}, { pow_challenge: proof.pow_challenge }, { ...proof, extra: 1 },
      { ...proof, pow_challenge: "" }, { ...proof, pow_challenge: "é" }, { ...proof, pow_challenge: "x".repeat(601) },
      { ...proof, pow_solution: 1 }, { ...proof, pow_solution: "" }, { ...proof, pow_solution: "12345678901" },
      { ...proof, pow_solution: "1a" }, [], null]) {
      vi.mocked(verifyProof).mockClear();
      await refused(JSON.stringify(value)!);
      // Kills removal of the field-set check or either proof field regex.
      expect(verifyProof).not.toHaveBeenCalled();
    }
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
    // Kills removal of the both-mode field-set check for missing fields.
    expect(verifyProof).not.toHaveBeenCalled();
    vi.mocked(verifyProof).mockClear();
    vi.mocked(verifyTurnstile).mockClear();
    await refused(JSON.stringify({ ...proof, pow_solution: eleven, cf_turnstile_response: "proof" }), env);
    // Kills removal of the proof gate when Turnstile would succeed.
    expect(verifyProof).toHaveBeenCalledOnce();
    expect(await vi.mocked(verifyProof).mock.results[0]!.value).toBe(false);
    expect(verifyTurnstile).not.toHaveBeenCalled();
    const body = JSON.stringify({ ...proof, cf_turnstile_response: "proof" });
    expect((await handleMint(request(body), env, now * 1000)).status).toBe(200);
    vi.stubGlobal("fetch", vi.fn(async () => Response.json({ success: false, hostname: host, action: "beacon" })));
    vi.mocked(verifyProof).mockClear();
    vi.mocked(verifyTurnstile).mockClear();
    await refused(body, env);
    // Kills removal of both mode from the Turnstile condition.
    expect(verifyProof).toHaveBeenCalledOnce();
    expect(await vi.mocked(verifyProof).mock.results[0]!.value).toBe(true);
    expect(verifyTurnstile).toHaveBeenCalledOnce();
    expect(await vi.mocked(verifyTurnstile).mock.results[0]!.value).toBe(false);
  });
  it("rejects disagreeing claims and hosts outside the selected site before proof verification", async () => {
    const { eleven: _eleven, ...proof } = await solved();
    const body = JSON.stringify(proof);
    // Kills removal of the host claim agreement check.
    await refused(body, base, { "Ping-From": "https://other.example.test/page" });
    expect(verifyProof).not.toHaveBeenCalled();
    // Force the earlier lookup to select a site so the membership check itself is exercised.
    vi.mocked(siteForRequest).mockReturnValueOnce(loadSites(base).sites[0]!);
    await refused(body, base, { Origin: "https://other.example.test" });
    // Kills removal of the site-host membership check.
    expect(verifyProof).not.toHaveBeenCalled();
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
    // Kills moving proof verification above the limiter.
    expect(verifyProof).not.toHaveBeenCalled();
    const allowedEnv = { ...base, MINT_LIMITER: { limit } };
    expect((await handleMint(request(body), allowedEnv, now * 1000)).status).toBe(200);
    expect(verifyProof).toHaveBeenCalledOnce();
    expect(verifyProof).toHaveBeenCalledWith(allowedEnv, proof.pow_challenge, proof.pow_solution, "links", host, now);
    expect(Number.isInteger(vi.mocked(verifyProof).mock.calls[0]![5])).toBe(true);
  });
});
