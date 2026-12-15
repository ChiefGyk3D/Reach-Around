// SPDX-License-Identifier: Apache-2.0
import { env } from "cloudflare:workers";
import { beforeEach, expect, it, vi } from "vitest";
import worker from "../src/index";
import { writeHourlyEvents } from "../src/aewriter";

const sources = import.meta.glob<string>("../src/**/*.ts", { query: "?raw", import: "default", eager: true });
it("only scheduled code can reach the writer or the binding", () => {
  expect(Object.keys(sources)).toContain("../src/index.ts");
  for (const [path, source] of Object.entries(sources)) {
    if (path === "../src/aewriter.ts") continue;
    const request = path === "../src/index.ts" ? source.split("async scheduled(")[0] : source;
    expect(request, path).not.toMatch(/aewriter|AE_EVENTS_DATASET|writeDataPoint|writeHourlyEvents/);
  }
});

const H = 3600000;
const now = Date.parse("2026-12-14T13:00Z");
const DB = env.DB;
const SITES = JSON.stringify({
  links: { hosts: ["links.example.test"], mode: "beacon", pages: ["home"], link_ids: { blog: "home" },
    sources: ["news"], landings: ["home"], hops: ["blog"] },
});
const writeDataPoint = vi.fn<(point?: AnalyticsEngineDataPoint) => void>();
const config = { DB, SITES, AE_EVENTS_DATASET: { writeDataPoint } };
const points = () => writeDataPoint.mock.calls.map(([p]) => p);
const view = (bot: string, n: number, ts = now - H) => DB.prepare(
  "WITH RECURSIVE r(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM r WHERE i<?1) " +
  "INSERT INTO view_events(ts,page,src_kind,src,bot_class,reason) SELECT ?2,'private-page','r','private-ref',?3,'ok' FROM r",
).bind(n, ts, bot);
beforeEach(async () => {
  writeDataPoint.mockReset();
  await DB.batch(["click_country_daily", "click_landing_daily", "click_hop_daily", "click_seal", "ae_cursor", "view_events", "click_events", "analytics_coverage", "visitor_seen", "kit_events", "leads", "kit_meta"]
    .map(table => DB.prepare(`DELETE FROM ${table}`)));
});

it("publishes only the exact marginal fields, even alongside lead, client and kit data", async () => {
  const id = "abcdef01".repeat(4);
  const address = "private@example.test";
  const hash = "98765432".repeat(4);
  await DB.batch([
    DB.prepare("INSERT INTO visitor_seen VALUES ('2026-12-14',?)").bind(hash),
    DB.prepare("INSERT INTO leads(id,email,created_ts,last_seen_ts,source) VALUES (?,?,0,0,'gate')").bind(id, address),
    DB.prepare("INSERT INTO kit_events(ts,lead_id,kind) VALUES (?,?,'unlock')").bind(now - H,id),
    DB.prepare("INSERT INTO kit_meta VALUES ('kit_metric',98765)"),
    view("h", 3), view("v", 5, now),
    DB.prepare("INSERT INTO click_events(ts,link_id,src) VALUES (?1,?2,'news'),(?1,?2,'news'),(?1,?2,'news')").bind(now - H,id),
  ]);
  await writeHourlyEvents(config, now);
  const expected = ["bot_class", "source"].map((dim,i) =>
    ({ indexes: ["links"], blobs: [dim, i ? "news" : "h", "2026-12-14T12"], doubles: [3] }));
  const check = (actual: unknown) => expect(actual).toStrictEqual(expected);
  check(points());
  for (const secret of [id,address,hash,"kit_metric","98765","unlock","private-page","private-ref"]) {
    expect(JSON.stringify(points())).not.toContain(secret);
  }
  expect(() => check([{ ...expected[0], page: "extra" }, expected[1]])).toThrow();
  expect(() => check([{ ...expected[0], blobs: [...expected[0].blobs, "extra"] }, expected[1]])).toThrow();
});

it("folds only within an hour and dimension and applies the floor to other", async () => {
  await DB.batch([view("v", 2), view("a", 1), view("s", 2,now - 2 * H),
    DB.prepare("INSERT INTO click_events(ts,link_id,src) VALUES (?,'blog','news')").bind(now - 2 * H)]);
  await writeHourlyEvents(config, now);
  expect(points()).toStrictEqual([{ indexes: ["links"], blobs: ["bot_class","other","2026-12-14T12"], doubles: [3] }]);
});

it("caps a run at 250 and resumes inside the last hour without duplicates", async () => {
  await DB.batch(["h","v","a","s"].map(bot => DB.prepare(
    "WITH RECURSIVE r(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM r WHERE i<64) " +
    "INSERT INTO view_events(ts,page,src_kind,bot_class,reason) SELECT ?1-i*3600000,'home','d',?2,'ok' FROM r",
  ).bind(now, bot)));
  const opts = { ...config, MIN_CELL: "1" };
  await writeHourlyEvents(opts, now);
  expect(points()).toHaveLength(250);
  await writeHourlyEvents(opts, now);
  await writeHourlyEvents(opts, now);
  expect(points()).toHaveLength(256);
  expect(new Set(points().map(p => JSON.stringify(p))).size).toBe(256);
});

it("leaves a live claim untouched through the lease boundary, then records it once", async () => {
  await DB.batch([view("h", 3, now - 2 * H), view("v", 3),
    DB.prepare("INSERT INTO analytics_coverage VALUES ('2026-12-14','oooooooooooooooooooooooo')")]);
  writeDataPoint.mockImplementationOnce(() => { throw new Error("delivery"); });
  const started = now - 5 * 60000;
  await expect(writeHourlyEvents(config, started)).rejects.toThrow();
  writeDataPoint.mockClear();
  const boundary = started + 15 * 60000;
  const hours = () => DB.prepare("SELECT hours FROM analytics_coverage").first("hours");
  const claim = () => DB.prepare("SELECT * FROM ae_cursor WHERE slot='hour'").first();
  const pending = await claim();
  expect(pending).toMatchObject({ pending_from: now - 2 * H, claimed_at: started });
  await writeHourlyEvents(config, boundary);
  expect(await hours()).toBe("oooooooooooooooooooooooo");
  expect(await claim()).toEqual(pending);
  expect(points()).toHaveLength(0);
  const late = boundary + 1;
  await DB.prepare(`CREATE TRIGGER reject_repeat_gap BEFORE UPDATE ON analytics_coverage
    WHEN OLD.hours = NEW.hours BEGIN SELECT RAISE(ABORT, 'duplicate coverage update'); END`).run();
  try {
    await Promise.all([writeHourlyEvents(config, late), writeHourlyEvents(config, late)]);
  } finally {
    await DB.prepare("DROP TRIGGER reject_repeat_gap").run();
  }
  expect(await hours()).toBe("ooooooooooo-oooooooooooo");
  expect(points()).toStrictEqual([{ indexes: ["links"], blobs: ["bot_class", "v", "2026-12-14T12"], doubles: [3] }]);
  expect(await claim()).toMatchObject({ ts: now, pending_from: null, claimed_at: null });
  await DB.prepare("UPDATE analytics_coverage SET hours='oooooooooooooooooooooooo'").run();
  await writeHourlyEvents(config, late);
  expect(await hours()).toBe("oooooooooooooooooooooooo");
  expect(points()).toHaveLength(1);
});

it("never retries a claimed point when delivery throws", async () => {
  await view("h", 3).run();
  await DB.prepare("INSERT INTO analytics_coverage VALUES ('2026-12-14','oooooooooooooooooooooooo')").run();
  writeDataPoint.mockImplementationOnce(() => { throw new Error("delivery"); });
  await expect(writeHourlyEvents(config, now)).rejects.toThrow();
  await writeHourlyEvents(config, now + 16 * 60000);
  expect(points()).toHaveLength(1);
  expect(await DB.prepare("SELECT hours FROM analytics_coverage WHERE day='2026-12-14'").first("hours"))
    .toBe("oooooooooooo-ooooooooooo");
});

it("keeps a ten-day-old hour inside the configured 30-day window", async () => {
  await DB.batch([view("h", 3, now - 10 * 24 * H),
    DB.prepare("INSERT INTO analytics_coverage VALUES ('2026-12-04','oooooooooooooooooooooooo')")]);
  await writeHourlyEvents({ ...config, RAW_KEEP_DAYS: "30" }, now);
  expect(points()).toStrictEqual([{ indexes: ["links"], blobs: ["bot_class", "h", "2026-12-04T13"], doubles: [3] }]);
  expect(await DB.prepare("SELECT hours FROM analytics_coverage").first("hours")).toBe("oooooooooooooooooooooooo");
});

it("keeps a longer-retention site's hour when another site keeps fewer days", async () => {
  const sites = JSON.parse(SITES);
  sites.blog = { hosts: ["blog.example.test"], mode: "beacon", pages: ["home"], raw_keep_days: 7 };
  await DB.batch([view("h", 3, now - 10 * 24 * H),
    DB.prepare("INSERT INTO analytics_coverage VALUES ('2026-12-04','oooooooooooooooooooooooo')")]);
  await writeHourlyEvents({ ...config, SITES: JSON.stringify(sites), RAW_KEEP_DAYS: "30" }, now);
  expect(points()).toStrictEqual([{ indexes: ["links"], blobs: ["bot_class", "h", "2026-12-04T13"], doubles: [3] }]);
  expect(await DB.prepare("SELECT hours FROM analytics_coverage").first("hours")).toBe("oooooooooooooooooooooooo");
});

it.each([undefined, 7])("skips expired views and clicks with site keep %s", async raw_keep_days => {
  const ts = now - 8 * 24 * H;
  const sites = JSON.parse(SITES);
  sites.links.raw_keep_days = raw_keep_days;
  await DB.batch([view("h", 3, ts),
    DB.prepare("INSERT INTO click_events(ts,link_id,src) VALUES (?1,'blog','news'),(?1,'blog','news'),(?1,'blog','news')").bind(ts),
    DB.prepare("INSERT INTO analytics_coverage VALUES ('2026-12-06','oooooooooooooooooooooooo')")]);
  await writeHourlyEvents({ ...config, SITES: JSON.stringify(sites), RAW_KEEP_DAYS: raw_keep_days ? "30" : "7" }, now);
  expect(points()).toHaveLength(0);
  expect(await DB.prepare("SELECT hours FROM analytics_coverage").first("hours")).toBe("ooooooooooooo-----------");
  expect(await DB.prepare("SELECT ts FROM ae_cursor WHERE slot='hour'").first("ts")).toBe(now);
});

it("skips expired backlog and records the gap", async () => {
  await writeHourlyEvents(config, now - 9 * 24 * H);
  await DB.batch([view("h", 3,now - 8 * 24 * H), view("v", 3),
    DB.prepare("INSERT INTO analytics_coverage VALUES ('2026-12-06','oooooooooooooooooooooooo')")]);
  await writeHourlyEvents(config, now);
  expect(points()).toHaveLength(1);
  expect(await DB.prepare("SELECT hours FROM analytics_coverage WHERE day='2026-12-06'").first("hours"))
    .toBe("------------------------");
});

it("does no D1 work without the binding or with the switch off", async () => {
  const db = new Proxy(DB, { get() { throw new Error("unexpected D1 access"); } });
  await writeHourlyEvents({ DB: db, SITES }, now);
  await writeHourlyEvents({ ...config, DB: db, AE_EVENTS: "0" }, now);
  expect(points()).toHaveLength(0);
});

const seal = (day: string) => DB.prepare("INSERT INTO click_seal VALUES ('links',?,?)").bind(day, now);
const country = (day: string, code: string, n: number, link = "private-link") => DB.prepare(
  "INSERT INTO click_country_daily(site,day,link_id,country,clicks) VALUES ('links',?,?,?,?)",
).bind(day, link, code, n);

it("waits for a closed, sealed day and sums each axis across destinations exactly once", async () => {
  const day = "2026-12-13";
  await DB.batch([
    country(day, "US", 1), country(day, "US", 2, "second"),
    country("2026-12-14", "CA", 4), seal("2026-12-14"),
    DB.prepare("INSERT INTO click_landing_daily VALUES ('links',?,'private-link','link','home',4)").bind(day),
    DB.prepare("INSERT INTO click_hop_daily VALUES ('links',?,'private-link','link','blog',5)").bind(day),
  ]);
  await writeHourlyEvents(config, now);
  expect(points()).toHaveLength(0);
  await seal(day).run();
  await writeHourlyEvents(config, now);
  await writeHourlyEvents(config, now + H);
  expect(points()).toStrictEqual([
    { indexes: ["links"], blobs: ["country_day", "US", day], doubles: [3] },
    { indexes: ["links"], blobs: ["hop_day", "blog", day], doubles: [5] },
    { indexes: ["links"], blobs: ["landing_day", "home", day], doubles: [4] },
  ]);
});

it("folds small daily counts within a dimension and suppresses sparse totals", async () => {
  const day = "2026-12-13";
  await DB.batch([
    country(day, "US", 1), country(day, "CA", 2), seal(day),
    country("2026-12-12", "CA", 2), seal("2026-12-12"),
    DB.prepare("INSERT INTO click_hop_daily VALUES ('links',?,'blog','link','blog',2)").bind(day),
  ]);
  await writeHourlyEvents(config, now);
  expect(points()).toStrictEqual([{ indexes: ["links"], blobs: ["country_day", "other", day], doubles: [3] }]);
});

it("shares the cap with hourly cells and resumes inside the sealed day", async () => {
  const day = "2026-12-13";
  await DB.batch([
    view("h", 1), seal(day),
    DB.prepare(`WITH RECURSIVE r(i) AS (VALUES(0) UNION ALL SELECT i+1 FROM r WHERE i<249)
      INSERT INTO click_country_daily(site,day,link_id,country,clicks)
      SELECT 'links',?,'blog',char(65+i/26,65+i%26),1 FROM r`).bind(day),
  ]);
  const opts = { ...config, MIN_CELL: "1" };
  await writeHourlyEvents(opts, now);
  expect(points()).toHaveLength(250);
  expect(points()[0]?.blobs).toEqual(["bot_class", "h", "2026-12-14T12"]);
  await writeHourlyEvents(opts, now);
  await writeHourlyEvents(opts, now);
  expect(points()).toHaveLength(251);
  expect(new Set(points().map(p => JSON.stringify(p))).size).toBe(251);
});

it("marks a failed daily claim as a full-day gap without replay", async () => {
  const day = "2026-12-13";
  await DB.batch([country(day, "US", 3), seal(day),
    DB.prepare("INSERT INTO analytics_coverage VALUES (?,'oooooooooooooooooooooooo')").bind(day)]);
  writeDataPoint.mockImplementationOnce(() => { throw new Error("delivery"); });
  await expect(writeHourlyEvents(config, now)).rejects.toThrow();
  await writeHourlyEvents(config, now + 16 * 60000);
  expect(points()).toHaveLength(1);
  expect(await DB.prepare("SELECT hours FROM analytics_coverage WHERE day=?").bind(day).first("hours"))
    .toBe("------------------------");
});

it("reaches the writer through the hourly schedule", async () => {
  const waits: Promise<unknown>[] = [];
  const ctx = { waitUntil: (p: Promise<unknown>) => waits.push(p) } as unknown as ExecutionContext;
  const ts = Math.floor(Date.now() / H) * H - H;
  await view("h", 3, ts).run();
  await worker.scheduled({ cron: "5 * * * *" } as ScheduledController,
    { ...env, ...config, CLICK_LIMITER: { limit: async () => ({ success: true }) } }, ctx);
  await Promise.all(waits);
  expect(points()).toStrictEqual([{
    indexes: ["links"], blobs: ["bot_class", "h", new Date(ts).toISOString().slice(0, 13)], doubles: [3],
  }]);
});
