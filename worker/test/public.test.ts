// SPDX-License-Identifier: Apache-2.0
import { env } from "cloudflare:workers";
import { expect, expectTypeOf, it, vi } from "vitest";
import vectors from "../../tests/fixtures/public_floor.json";
import worker from "../src/index";
import * as routes from "../src/public";
import { floorCells, renderStats } from "../src/stats";

const key = "v1/stats/links.json";
const kitKey = "v1/kit/public.json";
const bindings = () => ({
  DB: env.DB, LEADS_DB: env.LEADS_DB, PUB: env.PUB, KIT: env.KIT, LIVE_KV: env.LIVE_KV,
  SITE_HOST: "example.test", LINK_IDS: '["link"]', PAGE_IDS: '["home"]',
  CLICK_LIMITER: { limit: async () => ({ success: true }) },
});
const request = (path: string, method = "GET") =>
  new Request("https://example.test" + path, { method, headers: { Cookie: "unlock=ignored" } });

it("matches Python suppression before truncation", () => {
  for (const { cells, floor, ...expected } of vectors) {
    expect(floorCells(new Map(Object.entries(cells)), floor)).toEqual(expected);
  }
});

it("does no KV reads on rejected requests and defaults to killed", async () => {
  const get = vi.fn();
  const base = { ...bindings(), PUB: { get } as unknown as KVNamespace };
  for (const path of ["/e/stats/links", "/e/kit.json"]) {
    for (const response of await Promise.all([
      worker.fetch(request(path), base),
      worker.fetch(request(path), { ...base, STATS_KILL: "1" }),
      worker.fetch(request(path), { ...base, STATS_KILL: "bad" }),
      worker.fetch(request(path), { ...base, STATS_KILL: "0", PUB: undefined }),
      worker.fetch(request(path, "POST"), { ...base, STATS_KILL: "0" }),
      worker.fetch(request(path + "?" + "x".repeat(2050)), { ...base, STATS_KILL: "0" }),
      worker.fetch(request("/e/stats/unknown"), { ...base, STATS_KILL: "0" }),
      worker.fetch(request(path + "/extra"), { ...base, STATS_KILL: "0" }),
    ])) {
      expect(response.status).toBe(204);
      expect(await response.text()).toBe("");
    }
  }
  expect(get).not.toHaveBeenCalled();
});

it("passes only PUB, uses a fixed key and degrades stale stats", async () => {
  expectTypeOf<keyof Parameters<typeof routes.handlePublic>[0]>().toEqualTypeOf<"PUB">();
  const handler = vi.spyOn(routes, "handlePublic");
  const get = vi.fn().mockResolvedValueOnce(JSON.stringify({ as_of: 1 })).mockResolvedValueOnce(null);
  const PUB = { get } as unknown as KVNamespace;
  const config = { ...bindings(), PUB, STATS_KILL: "0" };
  try {
    const response = await worker.fetch(request("/e/stats/links?key=kit/v1"), config);
    expect(handler.mock.calls[0][0]).toStrictEqual({ PUB });
    expect(get).toHaveBeenCalledWith(key, { cacheTtl: 300 });
    expect(await response.json()).toMatchObject({ degraded: true });
    expect((await worker.fetch(request("/e/kit.json"), config)).status).toBe(204);
    expect(get).toHaveBeenCalledWith(kitKey, { cacheTtl: 300 });
  } finally {
    handler.mockRestore();
  }
});

const now = Date.parse("2026-11-30T12:00:00Z");
const day = 86400000;
it("publishes only safe projections, once per change, including while killed", async () => {
  const config = bindings();
  const { DB, LEADS_DB, PUB, KIT } = config;
  await KIT.put("kit/v1", "gated-sentinel");
  const projection = { title: "Public", about: "About", metrics: [], unified_total: 8, analytics: {} };
  await PUB.put(kitKey, JSON.stringify(projection)); // supplied by the instance deploy
  const id = "a".repeat(32);
  await LEADS_DB.prepare("INSERT INTO leads(id,email,created_ts,last_seen_ts,source) VALUES (?, 'lead@example.test', ?, ?, 'gate')")
    .bind(id, now - day, now - day).run();
  await LEADS_DB.batch(Array.from({ length: 6 }, () =>
    LEADS_DB.prepare("INSERT INTO kit_events(ts,lead_id,kind) VALUES (?,?,'view')").bind(now - day, id)));
  for (let i = 1; i <= 30; i++) {
    const date = new Date(now - i * day).toISOString().slice(0, 10);
    await DB.batch([
      DB.prepare("INSERT INTO analytics_coverage VALUES (?,?)").bind(date, "o".repeat(24)),
      DB.prepare("INSERT INTO click_seal VALUES ('links',?,?)").bind(date, now),
    ]);
  }
  await DB.batch([
    ...["US","CA","GB","DE","FR","IT"].map((country, i) =>
      DB.prepare("INSERT INTO view_daily VALUES ('links','2026-11-29','private-page','u',?,?,'h',?,0)")
        .bind("src" + i, country, 10 - i)),
    DB.prepare("INSERT INTO view_daily VALUES ('links','2026-11-20','p','d','','CA','h',7,0)"),
    DB.prepare("INSERT INTO view_daily VALUES ('links','2026-11-29','p','r','robot','ZZ','a',99,0)"),
    DB.prepare("INSERT INTO view_hour_daily VALUES ('links','2026-11-29',1,'h',45,4),('links','2026-11-20',1,'h',7,5),('links','2026-11-29',1,'a',99,99)"),
  ]);
  expect(await renderStats(config, now)).toBe(1);
  expect(await renderStats(config, now + 3600000)).toBe(0);
  expect((await PUB.list()).keys.map(k => k.name)).toEqual([kitKey, key]);
  expect((await KIT.list()).keys.map(k => k.name)).toEqual(["kit/v1"]);
  for (const [path, name] of [["/e/stats/links", key], ["/e/kit.json", kitKey]]) {
    const response = await worker.fetch(request(path), { ...config, STATS_KILL: "0" });
    expect(response.status).toBe(200);
    expect(response.headers.get("Cache-Control")).toBe("public, max-age=300");
    expect(response.headers.get("X-Content-Type-Options")).toBe("nosniff");
    expect(response.headers.has("Access-Control-Allow-Origin")).toBe(false);
    expect(response.headers.has("Set-Cookie")).toBe(false);
    for (const body of [await PUB.get(name), await response.text()]) {
      expect(body).not.toMatch(/gated-sentinel|lead@example|private-page|robot|lead_id|link_id/);
      const json = JSON.parse(body!);
      if (name === kitKey) expect(json).toEqual(projection);
      else {
        expect(json.as_of).toBe(Date.parse("2026-11-30") / 1000);
        expect(json.sampled).toBe(false);
        expect(json.windows["7"]).toMatchObject({ views: 45, clicks: null, kit_views: 6, coverage: "complete" });
        expect(json.windows["30"]).toMatchObject({ views: 52, clicks: 9, kit_views: 6 });
        expect(json.windows["7"].countries).toEqual([["US",10],["CA",9],["GB",8],["DE",7],["FR",6]]);
        expect(json.windows["7"].sources).toHaveLength(5);
        expect(json.windows["7"].sources[0]).toEqual(["utm:src0",10]);
      }
    }
  }
  expect(await renderStats({ ...config, MIN_CELL: "10" }, now)).toBe(1);
  const raised = JSON.parse((await PUB.get(key))!);
  expect(raised.windows["7"]).toMatchObject({ countries: [], sources: [], kit_views: null });
  await DB.prepare("DELETE FROM view_daily").run();
  await DB.prepare("DELETE FROM analytics_coverage WHERE day='2026-11-29'").run();
  expect(await renderStats(config, now)).toBe(1);
  expect(JSON.parse((await PUB.get(key))!).windows["7"]).toMatchObject({ coverage: "partial", views: null });
});

it("skips absent PUB and runs on the hourly schedule", async () => {
  const config = bindings();
  expect(await renderStats({ ...config, PUB: undefined, DB: {} as D1Database }, now)).toBe(0);
  const waits: Promise<unknown>[] = [];
  await worker.scheduled({ cron: "0 * * * *" } as ScheduledController, config,
    { waitUntil: (p: Promise<unknown>) => waits.push(p) } as unknown as ExecutionContext);
  await Promise.all(waits);
  expect(await env.PUB.get(key)).not.toBeNull();
});

it("uses the configured site floor and never attributes unscoped kit views to another site", async () => {
  const config = {
    ...bindings(), STATS_KILL: "0",
    SITES: JSON.stringify({ blog: { hosts: ["blog.example.test"], mode: "edge", pages: "html-200", min_cell: 9 } }),
  };
  await env.DB.batch([
    env.DB.prepare("INSERT INTO view_daily VALUES ('blog','2026-11-29','p','d','','US','h',8,0)"),
    env.DB.prepare("INSERT INTO view_daily VALUES ('links','2026-11-29','p','d','','US','h',99,0)"),
    env.DB.prepare("INSERT INTO view_daily VALUES ('blog','2026-11-30','p','d','','US','h',99,0)"),
  ]);
  expect(await renderStats(config, now)).toBe(1);
  expect((await worker.fetch(request("/e/stats/links"), config)).status).toBe(204);
  const response = await worker.fetch(request("/e/stats/blog"), config);
  expect(await response.json()).toMatchObject({
    windows: { "7": { views: null, kit_views: null, countries: [], sources: [] } },
  });
});
