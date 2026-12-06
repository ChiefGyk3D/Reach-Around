// SPDX-License-Identifier: Apache-2.0
// Part of #783.
import { env as testEnv } from "cloudflare:workers";
import { afterEach, describe, expect, it, vi } from "vitest";
import { handleMint, type MintEnv } from "../src/beacon";
import { issueChallenge, proofEncoding, verifyProof } from "../src/pow";
import { verifyTurnstile } from "../src/kit/turnstile";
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
const makeDeps = () => ({ verifyProof: vi.fn(verifyProof), verifyTurnstile: vi.fn(verifyTurnstile) });
async function refused(deps: ReturnType<typeof makeDeps>, body: string, env: MintEnv = base, headers: Record<string, string> = {}) {
  const res = await handleMint(request(body, headers), env, now * 1000, deps);
  expect(res.status).toBe(204); expect(await res.text()).toBe("");
  expect(res.headers.has("Cache-Control")).toBe(false);
}
afterEach(() => { vi.unstubAllGlobals(); vi.clearAllMocks(); });
describe("proof at beacon mint", () => {
  it("mints and permits replay during the challenge lifetime", async () => {
    const deps = makeDeps();
    const { eleven: _eleven, ...proof } = await solved();
    for (let i = 0; i < 2; i++) {
      const res = await handleMint(request(JSON.stringify(proof)), base, now * 1000, deps);
      expect(res.status).toBe(200);
      const data = await res.json() as { t: string; ttl: number };
      expect(data.t).toMatch(/^b1\./); expect(data.ttl).toBe(900);
    }
  });
  it("refuses invalid bindings, tampering, expiry, and eleven bits", async () => {
    const deps = makeDeps();
    const { eleven, ...proof } = await solved();
    await refused(deps, JSON.stringify({ ...proof, pow_solution: eleven }));
    await refused(deps, JSON.stringify({ ...proof, pow_challenge: proof.pow_challenge + "A" }));
    for (const value of [await solved("other"), await solved("links", "other.example.test"), await solved("links", host, now - 60)]) {
      deps.verifyProof.mockClear();
      await refused(deps, JSON.stringify({ pow_challenge: value.pow_challenge, pow_solution: value.pow_solution }));
      // Kills mutations that bypass site or hostname binding inside proof verification.
      expect(deps.verifyProof).toHaveBeenCalledOnce();
      expect(await deps.verifyProof.mock.results[0]!.value).toBe(false);
    }
    await refused(deps, JSON.stringify(proof), { ...base, BEACON_POW_HMAC_KEY: undefined });
    await refused(deps, JSON.stringify(proof), base, { "Ping-From": "https://other.example.test/page" });
  }, 30000);
  it("requires exactly the bounded proof fields", async () => {
    const deps = makeDeps();
    const { eleven: _eleven, ...proof } = await solved();
    for (const value of [{}, { pow_challenge: proof.pow_challenge }, { ...proof, extra: 1 },
      { ...proof, pow_challenge: "" }, { ...proof, pow_challenge: "é" }, { ...proof, pow_challenge: "x".repeat(601) },
      { ...proof, pow_solution: 1 }, { ...proof, pow_solution: "" }, { ...proof, pow_solution: "12345678901" },
      { ...proof, pow_solution: "1a" }, [], null]) {
      deps.verifyProof.mockClear();
      await refused(deps, JSON.stringify(value)!);
      // Kills removal of the field-set check or either proof field regex.
      expect(deps.verifyProof).not.toHaveBeenCalled();
    }
    await refused(deps, '{"pow_challenge":"a","pow_challenge":"b","pow_solution":"1"}');
    await refused(deps, "x".repeat(4097));
  });
  it("requires both Turnstile and the proof in both mode", async () => {
    const deps = makeDeps();
    const { eleven, ...proof } = await solved();
    const env = { ...base, BEACON_BOT_CHECK: "both", TURNSTILE_BEACON_SECRET: "beacon-secret" };
    const vendor = vi.fn(async () => Response.json({ success: true, hostname: host, action: "beacon" }));
    vi.stubGlobal("fetch", vendor);
    await refused(deps, JSON.stringify(proof), env);
    await refused(deps, JSON.stringify({ cf_turnstile_response: "proof" }), env);
    // Kills removal of the both-mode field-set check for missing fields.
    expect(deps.verifyProof).not.toHaveBeenCalled();
    deps.verifyProof.mockClear();
    deps.verifyTurnstile.mockClear();
    await refused(deps, JSON.stringify({ ...proof, pow_solution: eleven, cf_turnstile_response: "proof" }), env);
    // Kills removal of the proof gate when Turnstile would succeed.
    expect(deps.verifyProof).toHaveBeenCalledOnce();
    expect(await deps.verifyProof.mock.results[0]!.value).toBe(false);
    expect(deps.verifyTurnstile).not.toHaveBeenCalled();
    const body = JSON.stringify({ ...proof, cf_turnstile_response: "proof" });
    expect((await handleMint(request(body), env, now * 1000, deps)).status).toBe(200);
    expect(deps.verifyTurnstile).toHaveBeenCalledOnce();
    expect(await deps.verifyTurnstile.mock.results[0]!.value).toBe(true);
    deps.verifyTurnstile.mockResolvedValueOnce(false);
    deps.verifyProof.mockClear();
    deps.verifyTurnstile.mockClear();
    await refused(deps, body, env);
    // Kills removal of both mode from the Turnstile condition.
    expect(deps.verifyProof).toHaveBeenCalledOnce();
    expect(await deps.verifyProof.mock.results[0]!.value).toBe(true);
    expect(deps.verifyTurnstile).toHaveBeenCalledOnce();
    expect(await deps.verifyTurnstile.mock.results[0]!.value).toBe(false);
  });
  it("rejects disagreeing claims and hosts outside the selected site before proof verification", async () => {
    const deps = makeDeps();
    const { eleven: _eleven, ...proof } = await solved();
    const body = JSON.stringify(proof);
    // Kills removal of the host claim agreement check.
    await refused(deps, body, base, { "Ping-From": "https://other.example.test/page" });
    expect(deps.verifyProof).not.toHaveBeenCalled();
    await refused(deps, body, base, { Origin: "https://other.example.test" });
    // A host outside the configured site is refused before proof verification.
    expect(deps.verifyProof).not.toHaveBeenCalled();
  });
  it("refuses opt-out, kill switches, and limiter before proof verification", async () => {
    const deps = makeDeps();
    const { eleven: _eleven, ...proof } = await solved();
    const body = JSON.stringify(proof);
    const limit = vi.fn(async () => ({ success: true }));
    await refused(deps, body, { ...base, MINT_LIMITER: { limit } }, { DNT: "1" });
    await refused(deps, body, { ...base, MINT_LIMITER: { limit }, CLICKS_KILL: "1", VIEWS_KILL: "1" });
    expect(limit).not.toHaveBeenCalled();
    const denied = vi.fn(async () => ({ success: false }));
    await refused(deps, body, { ...base, MINT_LIMITER: { limit: denied } });
    expect(denied).toHaveBeenCalledOnce();
    // Kills moving proof verification above the limiter.
    expect(deps.verifyProof).not.toHaveBeenCalled();
    const allowedEnv = { ...base, MINT_LIMITER: { limit } };
    expect((await handleMint(request(body), allowedEnv, now * 1000, deps)).status).toBe(200);
    expect(deps.verifyProof).toHaveBeenCalledOnce();
    expect(deps.verifyProof).toHaveBeenCalledWith(allowedEnv, proof.pow_challenge, proof.pow_solution, "links", host, now);
    expect(Number.isInteger(deps.verifyProof.mock.calls[0]![5])).toBe(true);
  });
});
