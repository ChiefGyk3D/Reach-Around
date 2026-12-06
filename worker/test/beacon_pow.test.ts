// SPDX-License-Identifier: Apache-2.0
// Part of #783.
import { describe, expect, it } from "vitest";
import vectors from "./fixtures/pow-encoding.json";
import { issueChallenge, verifyProof, proofEncoding } from "../src/pow";

const env = { BEACON_POW_HMAC_KEY: "k".repeat(32) };
const host = "links.example.test";
const now = 1800000000;

describe("beacon proof of work", () => {
  it("requires a signed, current, host-bound challenge and twelve zero bits", async () => {
    const token = await issueChallenge(env, "links", host, now);
    expect(token).not.toBeNull();
    let eleven = "";
    let twelve = "";
    for (let i = 0; i < 100000 && (!eleven || !twelve); i++) {
      const solution = String(i);
      const hash = new Uint8Array(await crypto.subtle.digest("SHA-256", proofEncoding(token!, solution)));
      if (hash[0] === 0 && (hash[1]! & 0xe0) === 0 && (hash[1]! & 0x10) !== 0) eleven = solution;
      if (hash[0] === 0 && (hash[1]! & 0xf0) === 0) twelve = solution;
    }
    expect(eleven).not.toBe("");
    expect(twelve).not.toBe("");
    expect(await verifyProof(env, token!, eleven, "links", host, now)).toBe(false);
    expect(await verifyProof(env, token!, twelve, "links", host, now)).toBe(true);
    expect(await verifyProof(env, token!, twelve, "links", host, now)).toBe(true); // Stateless replay.
    const parts = token!.split(".");
    parts[2] = (parts[2]![0] === "A" ? "B" : "A") + parts[2]!.slice(1);
    const forged = parts.join(".");
    let forgedSolution = "";
    for (let i = 0; i < 100000 && !forgedSolution; i++) {
      const hash = new Uint8Array(await crypto.subtle.digest("SHA-256", proofEncoding(forged, String(i))));
      if (hash[0] === 0 && (hash[1]! & 0xf0) === 0) forgedSolution = String(i);
    }
    expect(forgedSolution).not.toBe("");
    expect(await verifyProof(env, forged, forgedSolution, "links", host, now)).toBe(false);
    expect(await verifyProof(env, token!, twelve, "links", "other.example.test", now)).toBe(false);
    expect(await verifyProof(env, token!, twelve, "links", host, now + 60)).toBe(false);
    expect(await verifyProof(env, token!, twelve, "links", host, now - 4)).toBe(false);
    for (const bad of ["", "-1", "1.0", "12345678901", "x".repeat(10000)]) {
      expect(await verifyProof(env, token!, bad, "links", host, now)).toBe(false);
    }
    expect(await verifyProof(env, "x".repeat(10000), twelve, "links", host, now)).toBe(false);
    expect(await verifyProof(env, token!, twelve, "other-site", host, now)).toBe(false);
  });
  it("matches the shared browser proof vectors", async () => {
    for (const vector of vectors) {
      const bytes = proofEncoding(vector.token, vector.solution);
      const hex = (data: Uint8Array) => Array.from(data, byte => byte.toString(16).padStart(2, "0")).join("");
      expect(hex(bytes)).toBe(vector.encoded);
      expect(hex(new Uint8Array(await crypto.subtle.digest("SHA-256", bytes)))).toBe(vector.sha256);
    }
  });
  it("encodes the domain and each input with four-byte lengths", async () => {
    expect(Array.from(proofEncoding("ab", "12"))).toEqual([
      0, 0, 0, 26, ...new TextEncoder().encode("reach-around-beacon-pow-v1"),
      0, 0, 0, 2, 97, 98, 0, 0, 0, 2, 49, 50,
    ]);
    const first = await crypto.subtle.digest("SHA-256", proofEncoding("a", "12"));
    const second = await crypto.subtle.digest("SHA-256", proofEncoding("a1", "2"));
    expect(Array.from(new Uint8Array(first))).not.toEqual(Array.from(new Uint8Array(second)));
  });
  it("refuses an unsafe expiry", async () => {
    expect(await issueChallenge(env, "links", host, Number.MAX_SAFE_INTEGER)).toBeNull();
  });
  it("fails closed without a usable secret", async () => {
    for (const key of [undefined, "short"]) {
      const bad = { BEACON_POW_HMAC_KEY: key };
      expect(await issueChallenge(bad, "links", host, now)).toBeNull();
      expect(await verifyProof(bad, "bad", "0", "links", host, now)).toBe(false);
    }
  });
});
