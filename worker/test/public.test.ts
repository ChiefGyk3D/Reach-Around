// SPDX-License-Identifier: Apache-2.0
import { env } from "cloudflare:workers";
import { beforeEach, expect, expectTypeOf, it, vi } from "vitest";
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
  const base = { ...bindings(), PUB: { get, getWithMetadata: get } as unknown as KVNamespace };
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
  await sealMonth("2026-11");
  await renderStats(bindings(), now);
  const handler = vi.spyOn(routes, "handlePublic");
  const get = vi.fn().mockResolvedValue(null);
  const getWithMetadata = vi.fn().mockResolvedValue(await env.PUB.getWithMetadata(key));
  const PUB = { get, getWithMetadata } as unknown as KVNamespace;
  const config = { ...bindings(), PUB, STATS_KILL: "0" };
  try {
    vi.spyOn(Date, "now").mockReturnValue(Date.parse("2027-01-02"));
    const response = await worker.fetch(request("/e/stats/links?key=kit/v1"), config);
    expect(handler.mock.calls[0][0]).toStrictEqual({ PUB });
    expect(getWithMetadata).toHaveBeenCalledWith(key, { cacheTtl: 300 });
    expect(await response.json()).toMatchObject({ degraded: true });
    expect((await worker.fetch(request("/e/kit.json"), config)).status).toBe(204);
    expect(get).toHaveBeenCalledWith(kitKey, { cacheTtl: 300 });
  } finally {
    vi.restoreAllMocks();
  }
});

const now = Date.parse("2026-12-01T12:00:00Z");
const day = 86400000;
// Every test starts from empty tables and an empty PUB, so seeded months never collide.
beforeEach(async () => {
  for (const t of ["analytics_coverage", "click_seal", "view_budget", "view_events", "view_daily", "view_hour_daily", "view_rollup_log"]) {
    await env.DB.prepare(`DELETE FROM ${t}`).run();
  }
  await env.LEADS_DB.batch([env.LEADS_DB.prepare("DELETE FROM kit_events"), env.LEADS_DB.prepare("DELETE FROM leads")]);
  for (const k of (await env.PUB.list()).keys) await env.PUB.delete(k.name);
});

async function sealMonth(month: string, site = "links") {
  const statements: D1PreparedStatement[] = [];
  const start = Date.parse(month + "-01");
  for (let t = start; t < start + 31 * day; t += day) {
    const date = new Date(t).toISOString().slice(0, 10);
    if (!date.startsWith(month)) break;
    statements.push(
      env.DB.prepare("INSERT INTO analytics_coverage VALUES (?,?)").bind(date, "o".repeat(24)),
      env.DB.prepare("INSERT INTO click_seal VALUES (?,?,?)").bind(site, date, t + day),
    );
  }
  await env.DB.batch(statements);
}

const readStats = async () => JSON.parse((await env.PUB.get(key))!);

const sourceSite = { hosts: ["example.test"], mode: "edge", pages: "html-200" };

it.each([
  { name: "no list", site: {}, global: undefined, expected: [["other", 18]] },
  { name: "site UTM list", site: { utm_allowlist: ["alice-smith"] }, global: "news",
    expected: [["other", 10], ["utm:alice-smith", 8]] },
  { name: "sources only", site: { sources: ["news"] }, global: "alice-smith",
    expected: [["other", 12], ["utm:news", 6]] },
  { name: "global fallback", site: {}, global: "news",
    expected: [["other", 12], ["utm:news", 6]] },
])("applies public source privacy hardening before suppression with $name", async ({ site, global, expected }) => {
  await sealMonth("2026-11");
  await env.DB.prepare(`INSERT INTO view_daily VALUES
    ('links','2026-11-29','p','u','alice-smith','US','h',8,8),
    ('links','2026-11-29','p','u','news','US','h',6,6),
    ('links','2026-11-29','p','r','unlisted','US','h',2,2),
    ('links','2026-11-29','p','o','other','US','h',2,2),
    ('links','2026-11-29','p','i','','US','h',7,7),
    ('links','2026-11-29','p','d','','US','h',5,5)`).run();
  const SITES = JSON.stringify({ links: { ...sourceSite, ...site } });
  await renderStats({ ...bindings(), SITES, UTM_ALLOWLIST: global }, now);
  expect((await readStats()).sources).toEqual(
    [...expected, ["(internal)", 7], ["(direct)", 5]].sort((a, b) => Number(b[1]) - Number(a[1])),
  );
  if (!("utm_allowlist" in site)) expect(await env.PUB.get(key)).not.toContain("alice-smith");
});

it("treats a day with unrolled raw views as incomplete after its budget rows are purged", async () => {
  await sealMonth("2026-11");
  // No view_budget row survives (purged after 48 hours) and no rollup log exists for the day.
  await env.DB.prepare("INSERT INTO view_events (site, ts, page, src_kind, bot_class, reason) VALUES ('links', ?, 'home', 'd', 'h', 'none')")
    .bind(Date.parse("2026-11-20T12:00:00Z")).run();
  expect(await renderStats(bindings(), now)).toBe(0);
  expect(await env.PUB.get(key)).toBeNull();
  await env.DB.prepare("DELETE FROM view_events").run();
  expect(await renderStats(bindings(), now)).toBe(1);
});

it("stops serving a published month when the global source list changes", async () => {
  await sealMonth("2026-11");
  await env.DB.prepare("INSERT INTO view_daily VALUES ('links','2026-11-29','p','u','news','US','h',8,8)").run();
  const SITES = JSON.stringify({ links: sourceSite });
  const config = { ...bindings(), SITES, STATS_KILL: "0", UTM_ALLOWLIST: "news" };
  expect(await renderStats(config, now)).toBe(1);
  expect(await env.PUB.get(key)).toContain("utm:news");
  const get = (options: typeof config) => worker.fetch(request("/e/stats/links"), options);
  expect((await get(config)).status).toBe(200);
  const tightened = await get({ ...config, UTM_ALLOWLIST: "" });
  expect(tightened.status).toBe(204);
  expect(await tightened.text()).toBe("");
  expect((await get({ ...config, UTM_ALLOWLIST: "other-label" })).status).toBe(204);
});

it("publishes nothing for a missing site even with a global list", async () => {
  await sealMonth("2026-11");
  await env.DB.prepare("INSERT INTO view_daily VALUES ('links','2026-11-29','p','u','news','US','h',8,8)").run();
  const SITES = JSON.stringify({ blog: sourceSite });
  await renderStats({ ...bindings(), SITES, UTM_ALLOWLIST: "news" }, now);
  expect(await env.PUB.get(key)).toBeNull();
});

it("publishes one immutable closed month only after full coverage and sealing", async () => {
  const config = bindings();
  await sealMonth("2026-11");
  await env.DB.prepare("DELETE FROM analytics_coverage WHERE day='2026-11-29'").run();
  expect(await renderStats(config, now)).toBe(0);
  expect(await env.PUB.get(key)).toBeNull();
  await env.DB.prepare("INSERT INTO analytics_coverage VALUES ('2026-11-29',?)").bind("o".repeat(24)).run();
  await env.DB.prepare("INSERT INTO view_budget VALUES ('links','2026-11-29',0,'pv',1)").run();
  expect(await renderStats(config, now)).toBe(0);
  await env.DB.prepare("INSERT INTO view_rollup_log VALUES ('links','2026-11-29',1,1,1,1,1,1,?,1,0,0)").bind(now).run();
  expect(await renderStats(config, now)).toBe(1);
  const body = await env.PUB.get(key);
  expect(Object.keys(await readStats()).sort()).toEqual(["as_of", "clicks", "countries", "coverage", "kit_views", "period", "sampled", "sources", "views"]);
  expect((await readStats()).period).toBe("2026-11");
  await env.DB.prepare("INSERT INTO view_daily VALUES ('links','2026-11-29','p','d','','US','h',9,9)").run();
  await sealMonth("2026-12");
  expect(await renderStats(config, now + 30 * day)).toBe(0);
  expect(await env.PUB.get(key)).toBe(body);
  await env.DB.prepare("DELETE FROM click_seal WHERE day='2026-12-31'").run();
  expect(await renderStats(config, now + 31 * day)).toBe(0);
  expect(await env.PUB.get(key)).toBe(body);
  await env.DB.prepare("INSERT INTO click_seal VALUES ('links','2026-12-31',?)").bind(now + 31 * day).run();
  expect(await renderStats(config, now + 31 * day)).toBe(1);
  expect((await readStats()).period).toBe("2026-12");
});

it("withholds repeated visitors and clicks without a qualifying audience", async () => {
  await sealMonth("2026-11");
  await env.DB.batch([
    env.DB.prepare("INSERT INTO view_daily VALUES ('links','2026-11-20','p','d','','US','h',90,4),('links','2026-11-21','p','d','','US','h',90,4)"),
    env.DB.prepare("INSERT INTO view_hour_daily VALUES ('links','2026-11-20',1,'h',90,80)"),
  ]);
  await renderStats(bindings(), now);
  expect(await readStats()).toMatchObject({ views: null, clicks: null, countries: [], sources: [] });
});

it("checks the current floor and site configuration until a fresh month is available", async () => {
  await sealMonth("2026-11");
  const config = { ...bindings(), STATS_KILL: "0" };
  await renderStats(config, now);
  const get = (options: typeof config & { MIN_CELL?: string }) => worker.fetch(request("/e/stats/links"), options);
  expect((await get(config)).status).toBe(200);
  const raised = { ...config, MIN_CELL: "10" };
  const response = await get(raised);
  expect(response.status).toBe(204);
  expect(await response.text()).toBe("");
  expect((await get({ ...config, PAGE_IDS: '["other"]' })).status).toBe(204);
  expect(await renderStats(raised, now)).toBe(0);
  expect((await get(raised)).status).toBe(204);
  await sealMonth("2026-12");
  expect(await renderStats(raised, now + 31 * day)).toBe(1);
  expect((await get(raised)).status).toBe(200);
  expect((await get(config)).status).toBe(204);
  await env.PUB.put(key, (await env.PUB.get(key))!);
  expect((await get(raised)).status).toBe(204);
});

it("keeps the newer period when an older render finishes later", async () => {
  await sealMonth("2026-11");
  await sealMonth("2026-12");
  expect(await renderStats(bindings(), now + 31 * day)).toBe(1);
  const newer = await env.PUB.getWithMetadata(key);
  expect(await renderStats(bindings(), now)).toBe(0);
  expect(await env.PUB.getWithMetadata(key)).toEqual(newer);
});

it("publishes only safe projections, once per month, including while killed", async () => {
  const config = { ...bindings(), UTM_ALLOWLIST: "src0,src1,src2,src3,src4,src5" };
  const { DB, LEADS_DB, PUB, KIT } = config;
  await KIT.put("kit/v1", "gated-sentinel");
  const projection = { title: "Public", about: "About", metrics: [], unified_total: 8, analytics: {} };
  await PUB.put(kitKey, JSON.stringify(projection)); // supplied by the instance deploy
  const id = "a".repeat(32);
  await LEADS_DB.prepare("INSERT INTO leads(id,email,created_ts,last_seen_ts,source) VALUES (?, 'lead@example.test', ?, ?, 'gate')")
    .bind(id, now - day, now - day).run();
  await LEADS_DB.batch(Array.from({ length: 6 }, () =>
    LEADS_DB.prepare("INSERT INTO kit_events(ts,lead_id,kind) VALUES (?,?,'view')").bind(now - day, id)));
  await sealMonth("2026-11");
  await DB.batch([
    ...["US","CA","GB","DE","FR","IT"].map((country, i) =>
      DB.prepare("INSERT INTO view_daily VALUES ('links','2026-11-29','private-page','u',?,?,'h',?,?)")
        .bind("src" + i, country, 10 - i, 10 - i)),
    DB.prepare("INSERT INTO view_daily VALUES ('links','2026-11-20','p','d','','CA','h',7,7)"),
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
    for (const [index, body] of [await PUB.get(name), await response.text()].entries()) {
      expect(body).not.toMatch(/gated-sentinel|lead@example|private-page|robot|lead_id|link_id/);
      const json = JSON.parse(body!);
      if (name === kitKey) expect(json).toEqual(projection);
      else {
        if (index === 1) expect(typeof json.degraded).toBe("boolean");
        expect(json).toEqual({
          as_of: Date.parse("2026-12-01") / 1000, period: "2026-11", sampled: false,
          coverage: "complete", views: 52, clicks: 9, kit_views: null,
          countries: [["CA",16],["US",10],["GB",8],["DE",7],["FR",6]],
          sources: [["utm:src0",10],["utm:src1",9],["utm:src2",8],["(direct)",7],["utm:src3",7]],
          ...(index === 1 ? { degraded: json.degraded } : {}),
        });
      }
    }
  }
});

it("counts kit events at the distinct lead threshold and still floors small clicks", async () => {
  await sealMonth("2026-11");
  const { DB, LEADS_DB } = bindings();
  for (const digit of "12345") {
    const id = digit.repeat(32);
    await LEADS_DB.batch([
      LEADS_DB.prepare("INSERT INTO leads(id,email,created_ts,last_seen_ts,source) VALUES (?,?,?,?,'gate')")
        .bind(id, digit + "@example.test", now - day, now - day),
      LEADS_DB.prepare("INSERT INTO kit_events(ts,lead_id,kind) VALUES (?,?,'view')").bind(now - day, id),
    ]);
  }
  await LEADS_DB.prepare("INSERT INTO kit_events(ts,lead_id,kind) VALUES (?,?,'view')")
    .bind(now - day, "1".repeat(32)).run();
  await DB.batch([
    DB.prepare("INSERT INTO view_daily VALUES ('links','2026-11-20','p','d','','US','h',12,5)"),
    DB.prepare("INSERT INTO view_hour_daily VALUES ('links','2026-11-20',1,'h',12,4)"),
  ]);
  await renderStats(bindings(), now);
  expect(await readStats()).toMatchObject({ views: 12, clicks: null, kit_views: 6 });
});

it("applies the person floor per cell before complementary suppression", async () => {
  await sealMonth("2026-11");
  await env.DB.batch(["US", "CA", "GB"].map((country, i) =>
    env.DB.prepare("INSERT INTO view_daily VALUES ('links','2026-11-29','p','u',?,?,'h',?,?)")
      .bind("src" + i, country, 30 - i, [1, 10, 10][i])));
  await renderStats({ ...bindings(), MIN_CELL: "10", UTM_ALLOWLIST: "src0,src1,src2" }, now);
  expect(await readStats()).toMatchObject({ views: 87, countries: [["GB",28]], sources: [["utm:src2",28]] });
});

it("skips absent PUB and runs on the hourly schedule", async () => {
  const config = bindings();
  expect(await renderStats({ ...config, PUB: undefined, DB: {} as D1Database }, now)).toBe(0);
  await sealMonth("2026-11");
  const clock = vi.spyOn(Date, "now").mockReturnValue(now);
  const waits: Promise<unknown>[] = [];
  await worker.scheduled({ cron: "0 * * * *" } as ScheduledController, config,
    { waitUntil: (p: Promise<unknown>) => waits.push(p) } as unknown as ExecutionContext);
  await Promise.all(waits).finally(() => clock.mockRestore());
  expect(await env.PUB.get(key)).not.toBeNull();
});

it("uses the configured site floor and never attributes unscoped kit views to another site", async () => {
  const config = {
    ...bindings(), STATS_KILL: "0",
    SITES: JSON.stringify({ blog: { hosts: ["blog.example.test"], mode: "edge", pages: "html-200", min_cell: 9 } }),
  };
  await sealMonth("2026-11", "blog");
  await env.DB.batch([
    env.DB.prepare("INSERT INTO view_daily VALUES ('blog','2026-11-29','p','d','','US','h',8,8)"),
    env.DB.prepare("INSERT INTO view_daily VALUES ('links','2026-11-29','p','d','','US','h',99,99)"),
    env.DB.prepare("INSERT INTO view_daily VALUES ('blog','2026-12-01','p','d','','US','h',99,99)"),
  ]);
  expect(await renderStats(config, now)).toBe(1);
  expect((await worker.fetch(request("/e/stats/links"), config)).status).toBe(204);
  const response = await worker.fetch(request("/e/stats/blog"), config);
  expect(await response.json()).toMatchObject({
    views: null, kit_views: null, countries: [], sources: [],
  });
});
