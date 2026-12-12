// SPDX-License-Identifier: Apache-2.0
// Part of #783.
import { env as testEnv } from "cloudflare:workers";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { handleMint, type MintEnv } from "../src/beacon";
import { issueChallenge, proofEncoding, verifyProofClaims } from "../src/pow";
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
const makeDeps = () => ({ verifyProof: vi.fn(verifyProofClaims), verifyTurnstile: vi.fn(verifyTurnstile) });
async function refused(deps: ReturnType<typeof makeDeps>, body: string, env: MintEnv = base, headers: Record<string, string> = {}) {
  const res = await handleMint(request(body, headers), env, now * 1000, deps);
  expect(res.status).toBe(204); expect(await res.text()).toBe("");
  expect(res.headers.has("Cache-Control")).toBe(false);
}
beforeEach(async () => { await base.DB.prepare("DELETE FROM counters WHERE key LIKE 'pw-%' OR key LIKE 'mp-%' OR key = 'mintpow'").run(); });
afterEach(() => { vi.unstubAllGlobals(); vi.clearAllMocks(); });
describe("proof at beacon mint", () => {
  it("claims a solved challenge once", async () => {
    const deps = makeDeps();
    const { eleven: _eleven, ...proof } = await solved();
    const body = JSON.stringify(proof);
    expect((await handleMint(request(body), base, now * 1000, deps)).status).toBe(200);
    expect((await handleMint(request(body), base, now * 1000, deps)).status).toBe(204);
    const rows = await base.DB.prepare("SELECT key FROM counters WHERE key LIKE 'pw-%'").all<{ key: string }>();
    expect(rows.results).toHaveLength(1);
    expect(rows.results[0]!.key).toMatch(/^pw-[0-9a-f]{40}$/);
  });
  it("admits one concurrent use", async () => {
    const { eleven: _eleven, ...proof } = await solved();
    const body = JSON.stringify(proof);
    const results = await Promise.all([handleMint(request(body), base, now * 1000), handleMint(request(body), base, now * 1000)]);
    expect(results.map((r) => r.status).sort()).toEqual([200, 204]);
  });
  it("uses the issue day across midnight", async () => {
    const issued = Math.floor(now / 86400) * 86400 + 86390;
    const { eleven: _eleven, ...proof } = await solved("links", host, issued);
    const body = JSON.stringify(proof);
    expect((await handleMint(request(body), base, issued * 1000)).status).toBe(200);
    expect((await handleMint(request(body), base, (issued + 20) * 1000)).status).toBe(204);
    const rows = await base.DB.prepare("SELECT day FROM counters WHERE key LIKE 'pw-%'").all<{ day: string }>();
    expect(rows.results).toEqual([{ day: new Date(issued * 1000).toISOString().slice(0, 10) }]);
  });
  it("caps distinct claims without writing a third", async () => {
    const time = now + 7200;
    const env = { ...base, MINT_CLAIMS_PER_HOUR: "2" };
    const proofs = await Promise.all([solved("links", host, time), solved("links", host, time), solved("links", host, time)]);
    for (let i = 0; i < 3; i++) {
      const { eleven: _eleven, ...proof } = proofs[i]!;
      expect((await handleMint(request(JSON.stringify(proof)), env, time * 1000)).status).toBe(i < 2 ? 200 : 204);
    }
    const claims = await base.DB.prepare("SELECT key FROM counters WHERE key LIKE 'pw-%'").all<{ key: string }>();
    expect(claims.results).toHaveLength(2);
    expect(claims.results.every((row) => /^pw-[0-9a-f]{40}$/.test(row.key))).toBe(true);
    const budget = await base.DB.prepare("SELECT count FROM counters WHERE key = 'mintpow' AND day = ?1")
      .bind(new Date(time * 1000).toISOString().slice(0, 13)).first<{ count: number }>();
    expect(budget).toEqual({ count: 2 });
    const before = (await base.DB.prepare("SELECT key, day, count FROM counters ORDER BY key, day").all()).results;
    const { eleven: _eleven, ...proof } = proofs[0]!;
    expect((await handleMint(request(JSON.stringify(proof)), env, time * 1000)).status).toBe(204);
    expect((await base.DB.prepare("SELECT key, day, count FROM counters ORDER BY key, day").all()).results).toEqual(before);
  }, 30000);
  it("isolates site budgets and leaves no writes on refusal", async () => {
    const otherHost = "other.example.test";
    const env = { ...base, MINT_CLAIMS_PER_HOUR: "10", MINT_CLAIMS_PER_SITE_HOUR: "2",
      SITES: JSON.stringify({ links: { hosts: [host], mode: "beacon", pages: ["home"] },
        other: { hosts: [otherHost], mode: "beacon", pages: ["home"] } }) };
    const proofs = await Promise.all([solved(), solved(), solved(), solved("other", otherHost)]);
    for (const proof of proofs.slice(0, 2)) {
      expect((await handleMint(request(JSON.stringify({ pow_challenge: proof.pow_challenge, pow_solution: proof.pow_solution })), env, now * 1000)).status).toBe(200);
    }
    const before = (await base.DB.prepare("SELECT key, day, count FROM counters ORDER BY key, day").all()).results;
    const third = proofs[2]!;
    expect((await handleMint(request(JSON.stringify({ pow_challenge: third.pow_challenge, pow_solution: third.pow_solution })), env, now * 1000)).status).toBe(204);
    expect((await base.DB.prepare("SELECT key, day, count FROM counters ORDER BY key, day").all()).results).toEqual(before);
    const other = proofs[3]!;
    expect((await handleMint(request(JSON.stringify({ pow_challenge: other.pow_challenge, pow_solution: other.pow_solution }), { Origin: `https://${otherHost}` }), env, now * 1000)).status).toBe(200);
    const rows = await base.DB.prepare("SELECT key, count FROM counters WHERE key LIKE 'mp-%' ORDER BY key").all<{ key: string; count: number }>();
    expect(rows.results).toEqual([{ key: "mp-links", count: 2 }, { key: "mp-other", count: 1 }]);
    expect(rows.results.every((row) => /^mp-[a-z0-9][a-z0-9-]{0,19}$/.test(row.key))).toBe(true);
    expect((await base.DB.prepare("SELECT key FROM counters WHERE key LIKE 'pw-%'").all()).results).toHaveLength(3);
  }, 30000);
  it("enforces the account ceiling across sites", async () => {
    const otherHost = "other.example.test";
    const env = { ...base, MINT_CLAIMS_PER_HOUR: "3", MINT_CLAIMS_PER_SITE_HOUR: "2",
      SITES: JSON.stringify({ links: { hosts: [host], mode: "beacon", pages: ["home"] },
        other: { hosts: [otherHost], mode: "beacon", pages: ["home"] } }) };
    const proofs = await Promise.all([solved(), solved(), solved("other", otherHost), solved("other", otherHost)]);
    for (let i = 0; i < proofs.length; i++) {
      const proof = proofs[i]!;
      const headers: Record<string, string> = i < 2 ? {} : { Origin: `https://${otherHost}` };
      expect((await handleMint(request(JSON.stringify({ pow_challenge: proof.pow_challenge, pow_solution: proof.pow_solution }), headers), env, now * 1000)).status).toBe(i < 3 ? 200 : 204);
    }
    expect((await base.DB.prepare("SELECT key FROM counters WHERE key LIKE 'pw-%'").all()).results).toHaveLength(3);
    expect(await base.DB.prepare("SELECT count FROM counters WHERE key = 'mintpow'").first()).toEqual({ count: 3 });
  }, 30000);
  it.each([undefined, "junk"])("defaults the site cap to 300 for %s", async (siteCap) => {
    const env = { ...base, MINT_CLAIMS_PER_HOUR: "1200", MINT_CLAIMS_PER_SITE_HOUR: siteCap };
    let nonce = 0;
    const deps = { ...makeDeps(), verifyProof: vi.fn(async () => ({ nonce: `nonce-${nonce++}`, iat: now })) };
    const body = JSON.stringify({ pow_challenge: "x", pow_solution: "1" });
    for (let i = 0; i < 301; i++) {
      expect((await handleMint(request(body), env, now * 1000, deps)).status).toBe(i < 300 ? 200 : 204);
    }
    expect(await base.DB.prepare("SELECT count FROM counters WHERE key = 'mp-links'").first()).toEqual({ count: 300 });
  }, 60000);
  it("fails closed when the claim database throws", async () => {
    const { eleven: _eleven, ...proof } = await solved();
    const db = new Proxy(base.DB, { get(target, prop) {
      if (prop === "prepare") return () => { throw new Error("claim failed"); };
      const value = Reflect.get(target, prop, target);
      return typeof value === "function" ? value.bind(target) : value;
    } });
    await refused(makeDeps(), JSON.stringify(proof), { ...base, DB: db });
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
      expect(await deps.verifyProof.mock.results[0]!.value).toBeNull();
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
    expect(await deps.verifyProof.mock.results[0]!.value).toBeNull();
    expect(deps.verifyTurnstile).not.toHaveBeenCalled();
    const body = JSON.stringify({ ...proof, cf_turnstile_response: "proof" });
    expect((await handleMint(request(body), env, now * 1000, deps)).status).toBe(200);
    expect(deps.verifyTurnstile).toHaveBeenCalledOnce();
    expect(await deps.verifyTurnstile.mock.results[0]!.value).toBe(true);
    const fresh = await solved();
    const freshBody = JSON.stringify({ pow_challenge: fresh.pow_challenge, pow_solution: fresh.pow_solution, cf_turnstile_response: "proof" });
    deps.verifyTurnstile.mockResolvedValueOnce(false);
    deps.verifyProof.mockClear();
    deps.verifyTurnstile.mockClear();
    await refused(deps, freshBody, env);
    // Kills removal of both mode from the Turnstile condition.
    expect(deps.verifyProof).toHaveBeenCalledOnce();
    expect(await deps.verifyProof.mock.results[0]!.value).not.toBeNull();
    expect(deps.verifyTurnstile).toHaveBeenCalledOnce();
    expect(await deps.verifyTurnstile.mock.results[0]!.value).toBe(false);
  });
  it.each(["false", "throw"])("does not burn a proof when Turnstile returns %s", async (failure) => {
    const deps = makeDeps();
    const { eleven: _eleven, ...proof } = await solved();
    const body = JSON.stringify({ ...proof, cf_turnstile_response: "proof" });
    const env = { ...base, BEACON_BOT_CHECK: "both", TURNSTILE_BEACON_SECRET: "secret" };
    if (failure === "throw") deps.verifyTurnstile.mockRejectedValueOnce(new Error("unavailable"));
    else deps.verifyTurnstile.mockResolvedValueOnce(false);
    await refused(deps, body, env);
    expect((await base.DB.prepare("SELECT key FROM counters WHERE key LIKE 'pw-%' OR key LIKE 'mp-%' OR key = 'mintpow'").all()).results).toEqual([]);
    deps.verifyTurnstile.mockResolvedValueOnce(true);
    expect((await handleMint(request(body), env, now * 1000, deps)).status).toBe(200);
    const rows = (await base.DB.prepare("SELECT key, count FROM counters WHERE key LIKE 'pw-%' OR key LIKE 'mp-%' OR key = 'mintpow' ORDER BY key").all<{ key: string; count: number }>()).results;
    expect(rows).toHaveLength(3);
    expect(rows[0]).toEqual({ key: "mintpow", count: 1 });
    expect(rows[1]).toEqual({ key: "mp-links", count: 1 });
    expect(rows[2]!.key).toMatch(/^pw-[0-9a-f]{40}$/);
    expect(rows[2]!.count).toBe(1);
    deps.verifyTurnstile.mockClear();
    await refused(deps, body, env);
    expect(deps.verifyTurnstile).not.toHaveBeenCalled();
  });
  it.each(["mintpow", "mp-links"])("does not call Turnstile when %s is full", async (key) => {
    const deps = makeDeps();
    const { eleven: _eleven, ...proof } = await solved();
    const env = { ...base, BEACON_BOT_CHECK: "both", TURNSTILE_BEACON_SECRET: "secret", MINT_CLAIMS_PER_HOUR: "1", MINT_CLAIMS_PER_SITE_HOUR: "1" };
    await base.DB.prepare("INSERT INTO counters (key, day, count) VALUES (?1, ?2, 1)").bind(key, new Date(now * 1000).toISOString().slice(0, 13)).run();
    await refused(deps, JSON.stringify({ ...proof, cf_turnstile_response: "proof" }), env);
    expect(deps.verifyTurnstile).not.toHaveBeenCalled();
  });
  it("does not call Turnstile if the read-only claim check fails", async () => {
    const deps = makeDeps();
    const { eleven: _eleven, ...proof } = await solved();
    const db = new Proxy(base.DB, { get(target, prop) {
      if (prop === "prepare") return () => { throw new Error("read failed"); };
      const value = Reflect.get(target, prop, target);
      return typeof value === "function" ? value.bind(target) : value;
    } });
    await refused(deps, JSON.stringify({ ...proof, cf_turnstile_response: "proof" }), { ...base, DB: db, BEACON_BOT_CHECK: "both", TURNSTILE_BEACON_SECRET: "secret" });
    expect(deps.verifyTurnstile).not.toHaveBeenCalled();
  });
  it("claims before signing in pow mode without Turnstile", async () => {
    const deps = makeDeps();
    const { eleven: _eleven, ...proof } = await solved();
    const body = JSON.stringify(proof);
    expect((await handleMint(request(body), base, now * 1000, deps)).status).toBe(200);
    expect((await base.DB.prepare("SELECT key FROM counters WHERE key LIKE 'pw-%'").all()).results).toHaveLength(1);
    await refused(deps, body);
    expect(deps.verifyTurnstile).not.toHaveBeenCalled();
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
