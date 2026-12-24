// SPDX-License-Identifier: Apache-2.0
/**
 * Cloudflare Access service token check for the snapshot ingest routes (issue #1219).
 *
 * Access sits in front of the route and, for a valid service token, forwards a signed JWT in
 * the Cf-Access-Jwt-Assertion header. The Worker does not trust the header's presence: it
 * verifies the RS256 signature against the team's public keys, then the issuer, the audience
 * (this application), the validity window and the token's common_name (the service token's
 * client id). A user login carries no common_name, so it is refused. Every comparison of an
 * identity value is constant time. Any missing setting, malformed token or failed check closes
 * the route; nothing is ever read from a request to decide what to trust.
 *
 * Settings (placeholders only in worker/wrangler.toml, set by the owner at gate G8):
 *   ACCESS_ISSUER     the team URL, for example https://team.example.test
 *   ACCESS_AUD        the Access application audience tag
 *   ACCESS_CLIENT_ID  the service token's client id
 *   ACCESS_JWKS       the team's public keys as JSON, {"keys":[...]}; the owner refreshes it
 *                     when Access rotates its keys, and a stale copy fails closed
 */

export interface AccessEnv {
  ACCESS_ISSUER?: string;
  ACCESS_AUD?: string;
  ACCESS_CLIENT_ID?: string;
  ACCESS_JWKS?: string;
}

export const ACCESS_JWT_HEADER = "cf-access-jwt-assertion";
const MAX_JWT_CHARS = 4096;
const MAX_JWKS_CHARS = 32_768;

export type AccessVerdict = "ok" | "unconfigured" | "denied";

function fromBase64Url(text: string): Uint8Array {
  const padded = text.replace(/-/g, "+").replace(/_/g, "/").padEnd(Math.ceil(text.length / 4) * 4, "=");
  const binary = atob(padded);
  const out = new Uint8Array(binary.length);
  for (let i = 0; i < binary.length; i++) out[i] = binary.charCodeAt(i);
  return out;
}

const decodeJson = (text: string): unknown => JSON.parse(new TextDecoder("utf-8", { fatal: true, ignoreBOM: false }).decode(fromBase64Url(text)));

/** Constant-time equality: both sides are hashed to a fixed length, then compared in full. */
export async function sameSecret(a: string, b: string): Promise<boolean> {
  const encoder = new TextEncoder();
  const [x, y] = await Promise.all([
    crypto.subtle.digest("SHA-256", encoder.encode(a)),
    crypto.subtle.digest("SHA-256", encoder.encode(b)),
  ]);
  const left = new Uint8Array(x);
  const right = new Uint8Array(y);
  let difference = left.length ^ right.length;
  for (let i = 0; i < left.length; i++) difference |= left[i] ^ right[i];
  return difference === 0;
}

const isRecord = (v: unknown): v is Record<string, unknown> =>
  typeof v === "object" && v !== null && !Array.isArray(v);

function configured(env: AccessEnv): env is Required<AccessEnv> {
  return [env.ACCESS_ISSUER, env.ACCESS_AUD, env.ACCESS_CLIENT_ID, env.ACCESS_JWKS].every(
    v => typeof v === "string" && v.length > 0,
  );
}

async function signatureKey(jwks: string, kid: string): Promise<CryptoKey | null> {
  if (jwks.length > MAX_JWKS_CHARS) return null;
  const parsed: unknown = JSON.parse(jwks);
  if (!isRecord(parsed) || !Array.isArray(parsed.keys)) return null;
  const found: unknown = parsed.keys.find(k => isRecord(k) && k.kid === kid && k.kty === "RSA");
  if (!isRecord(found) || typeof found.n !== "string" || typeof found.e !== "string") return null;
  return crypto.subtle.importKey(
    "jwk",
    { kty: "RSA", n: found.n, e: found.e, alg: "RS256", ext: true },
    { name: "RSASSA-PKCS1-v1_5", hash: "SHA-256" },
    false,
    ["verify"],
  );
}

/** Verify the Access service token on a request. Never throws; a doubt is "denied". */
export async function verifyAccess(request: Request, env: AccessEnv, nowMs: number): Promise<AccessVerdict> {
  if (!configured(env)) return "unconfigured";
  try {
    const token = request.headers.get(ACCESS_JWT_HEADER);
    if (token === null || token.length === 0 || token.length > MAX_JWT_CHARS) return "denied";
    const parts = token.split(".");
    if (parts.length !== 3 || parts.some(p => !/^[A-Za-z0-9_-]+$/.test(p))) return "denied";
    const header = decodeJson(parts[0]);
    // The algorithm is fixed here, never taken from the token ("none" and HS256 are refused).
    if (!isRecord(header) || header.alg !== "RS256" || typeof header.kid !== "string") return "denied";
    const key = await signatureKey(env.ACCESS_JWKS, header.kid);
    if (key === null) return "denied";
    const signed = new TextEncoder().encode(`${parts[0]}.${parts[1]}`);
    const valid = await crypto.subtle.verify("RSASSA-PKCS1-v1_5", key, fromBase64Url(parts[2]), signed);
    if (!valid) return "denied";
    const claims = decodeJson(parts[1]);
    if (!isRecord(claims)) return "denied";
    const seconds = Math.floor(nowMs / 1000);
    if (typeof claims.exp !== "number" || claims.exp <= seconds) return "denied";
    if (claims.nbf !== undefined && (typeof claims.nbf !== "number" || claims.nbf > seconds)) return "denied";
    if (typeof claims.iss !== "string" || !(await sameSecret(claims.iss, env.ACCESS_ISSUER))) return "denied";
    const audiences = Array.isArray(claims.aud) ? claims.aud : [claims.aud];
    let audienceMatch = false;
    for (const aud of audiences) {
      if (typeof aud === "string" && (await sameSecret(aud, env.ACCESS_AUD))) audienceMatch = true;
    }
    if (!audienceMatch) return "denied";
    // Only a service token carries common_name; it must be the one token this route accepts.
    if (typeof claims.common_name !== "string" || !(await sameSecret(claims.common_name, env.ACCESS_CLIENT_ID))) {
      return "denied";
    }
    return "ok";
  } catch {
    return "denied";
  }
}
