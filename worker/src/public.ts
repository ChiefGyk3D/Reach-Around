// SPDX-License-Identifier: Apache-2.0
import type { Site } from "./sites";
import { allowFor, MAX_GRACE_HOURS, minCell } from "./viewrollup";

export const STATS_PREFIX = "/e/stats/";
export const PUBLIC_KIT_ROUTE = "/e/kit.json";
export const PUBLIC_KIT_KEY = "v1/kit/public.json";
export const statsKey = (site: string) => `v1/stats/${site}.json` as const;

export interface PublicEnv {
  PUB?: KVNamespace;
}

const TTL = 300;
export interface StatsMetadata {
  period: string;
  digest: string;
}

/**
 * The disclosure policy a stored body was made under: floor, the site's config and the
 * effective public source list (site lists, else the global UTM_ALLOWLIST). A change to
 * any of them changes the digest, so the route stops serving a body made under the old one.
 */
export async function statsPolicy(site: Site, rawFloor?: string, rawUtmAllowlist?: string) {
  const floor = Math.max(5, site.minCell ?? minCell(rawFloor));
  const sources = allowFor({ UTM_ALLOWLIST: rawUtmAllowlist }, site);
  const config = JSON.stringify({ schema: 2, floor, sources, site }, (_, value) =>
    value instanceof Set || value instanceof Map ? [...value] : value);
  const bytes = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(config));
  const digest = [...new Uint8Array(bytes)].map(b => b.toString(16).padStart(2, "0")).join("");
  return { floor, digest };
}

export async function handlePublic(
  env: PublicEnv,
  key: ReturnType<typeof statsKey> | typeof PUBLIC_KIT_KEY,
  expectedDigest?: string,
): Promise<Response> {
  const empty = () => new Response(null, { status: 204 });
  if (!env.PUB) return empty();
  try {
    let body: string | null;
    let period: string | undefined;
    if (key === PUBLIC_KIT_KEY) {
      body = await env.PUB.get(key, { cacheTtl: TTL });
    } else {
      const stored = await env.PUB.getWithMetadata<StatsMetadata>(key, { cacheTtl: TTL });
      if (!expectedDigest || stored.metadata?.digest !== expectedDigest) return empty();
      period = stored.metadata.period;
      body = stored.value;
    }
    if (!body) return empty();
    const data = JSON.parse(body);
    if (!data || typeof data !== "object" || Array.isArray(data)) return empty();
    if (key !== PUBLIC_KIT_KEY) {
      if (!period || data.period !== period || !Number.isSafeInteger(data.as_of)) return empty();
      // Next monthly close plus maximum grace and three missed hourly runs.
      const end = new Date(data.as_of * 1000);
      const next = Date.UTC(end.getUTCFullYear(), end.getUTCMonth() + 1, 1);
      data.degraded = Date.now() > next + (MAX_GRACE_HOURS + 3) * 3600000;
    }
    return Response.json(data, { headers: {
      "Cache-Control": `public, max-age=${TTL}`,
      "X-Content-Type-Options": "nosniff",
    } });
  } catch {
    return empty();
  }
}
