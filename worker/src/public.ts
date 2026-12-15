// SPDX-License-Identifier: Apache-2.0
export const STATS_PREFIX = "/e/stats/";
export const PUBLIC_KIT_ROUTE = "/e/kit.json";
export const PUBLIC_KIT_KEY = "v1/kit/public.json";
export const statsKey = (site: string) => `v1/stats/${site}.json` as const;

export interface PublicEnv {
  PUB?: KVNamespace;
}

const TTL = 300;
// as_of is the exclusive UTC window end. Allow one day plus the maximum
// rollup grace (12 hours) and three missed hourly runs.
const STALE_SECONDS = 39 * 3600;

export async function handlePublic(
  env: PublicEnv,
  key: ReturnType<typeof statsKey> | typeof PUBLIC_KIT_KEY,
): Promise<Response> {
  const empty = () => new Response(null, { status: 204 });
  if (!env.PUB) return empty();
  try {
    const body = await env.PUB.get(key, { cacheTtl: TTL });
    if (!body) return empty();
    const data = JSON.parse(body);
    if (!data || typeof data !== "object" || Array.isArray(data)) return empty();
    if (key !== PUBLIC_KIT_KEY) {
      if (!Number.isSafeInteger(data.as_of)) return empty();
      data.degraded = Date.now() / 1000 - data.as_of > STALE_SECONDS;
    }
    return Response.json(data, { headers: {
      "Cache-Control": `public, max-age=${TTL}`,
      "X-Content-Type-Options": "nosniff",
    } });
  } catch {
    return empty();
  }
}
