// SPDX-License-Identifier: Apache-2.0
// Part of #783. Signed challenges are claimed once when used for minting.
import { fromB64url, keyUsable, toB64url } from "./kit/token";

export const POW_DIFFICULTY_BITS = 12;
export const POW_TTL_SECONDS = 60;
export const POW_CLOCK_SKEW_SECONDS = 3;
export const MAX_POW_TOKEN_LENGTH = 640;
const enc = new TextEncoder();
const VERSION = "p1";
const DOMAIN = enc.encode("reach-around-beacon-pow-v1");
const SID = /^[a-z0-9][a-z0-9-]{0,19}$/;
const HOST = /^(?=.{1,253}$)[a-z0-9.-]+(?::[0-9]{1,5})?$/;
export interface PowEnv { BEACON_POW_HMAC_KEY?: string }

async function key(secret: string, usage: "sign" | "verify"): Promise<CryptoKey> {
  return crypto.subtle.importKey("raw", enc.encode(secret), { name: "HMAC", hash: "SHA-256" }, false, [usage]);
}

/** Length-prefixed UTF-8 bytes, with a fixed protocol domain. */
export function proofEncoding(token: string, solution: string): Uint8Array {
  const parts = [DOMAIN, enc.encode(token), enc.encode(solution)];
  const result = new Uint8Array(parts.reduce((n, p) => n + 4 + p.length, 0));
  const view = new DataView(result.buffer);
  let offset = 0;
  for (const part of parts) {
    view.setUint32(offset, part.length);
    offset += 4;
    result.set(part, offset);
    offset += part.length;
  }
  return result;
}

export async function issueChallenge(env: PowEnv, site: string, host: string, now: number): Promise<string | null> {
  try {
    if (!keyUsable(env.BEACON_POW_HMAC_KEY) || !SID.test(site) || !HOST.test(host) || !Number.isSafeInteger(now) || !Number.isSafeInteger(now + POW_TTL_SECONDS) || now < 0) return null;
    const nonce = toB64url(crypto.getRandomValues(new Uint8Array(16)));
    const payload = toB64url(enc.encode(JSON.stringify([site, host, nonce, now, now + POW_TTL_SECONDS])));
    const body = `${VERSION}.${payload}`;
    const signature = await crypto.subtle.sign("HMAC", await key(env.BEACON_POW_HMAC_KEY, "sign"), enc.encode(body));
    const token = `${body}.${toB64url(new Uint8Array(signature))}`;
    return token.length <= MAX_POW_TOKEN_LENGTH ? token : null;
  } catch { return null; }
}

export async function verifyProofClaims(env: PowEnv, token: string, solution: string, expectedSite: string, host: string, now: number): Promise<{ nonce: string; iat: number } | null> {
  try {
    if (!keyUsable(env.BEACON_POW_HMAC_KEY) || typeof token !== "string" || token.length > MAX_POW_TOKEN_LENGTH ||
        typeof solution !== "string" || !/^[0-9]{1,10}$/.test(solution) || typeof host !== "string" ||
        !HOST.test(host) || !Number.isSafeInteger(now)) return null;
    const parts = token.split(".");
    if (parts.length !== 3 || parts[0] !== VERSION) return null;
    const payload = fromB64url(parts[1]!);
    const sig = fromB64url(parts[2]!);
    if (payload === null || sig === null || sig.length !== 32) return null;
    if (!(await crypto.subtle.verify("HMAC", await key(env.BEACON_POW_HMAC_KEY, "verify"), sig, enc.encode(`${VERSION}.${parts[1]}`)))) return null;
    const raw = new TextDecoder("utf-8", { fatal: true, ignoreBOM: false }).decode(payload);
    const claims: unknown = JSON.parse(raw);
    if (!Array.isArray(claims) || claims.length !== 5) return null;
    const [sid, claimHost, nonce, iat, exp] = claims as unknown[];
    if (typeof sid !== "string" || !SID.test(sid) || sid !== expectedSite || claimHost !== host || typeof nonce !== "string" ||
        fromB64url(nonce)?.length !== 16 || !Number.isSafeInteger(iat) || !Number.isSafeInteger(exp) ||
        typeof iat !== "number" || typeof exp !== "number" || iat < 0 || exp - iat !== POW_TTL_SECONDS ||
        now >= exp || iat > now + POW_CLOCK_SKEW_SECONDS || JSON.stringify(claims) !== raw) return null;
    const digest = new Uint8Array(await crypto.subtle.digest("SHA-256", proofEncoding(token, solution)));
    return digest[0] === 0 && (digest[1]! & 0xf0) === 0 ? { nonce, iat } : null;
  } catch { return null; }
}

export async function verifyProof(env: PowEnv, token: string, solution: string, expectedSite: string, host: string, now: number): Promise<boolean> {
  return (await verifyProofClaims(env, token, solution, expectedSite, host, now)) !== null;
}
