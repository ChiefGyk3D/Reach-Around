// SPDX-License-Identifier: Apache-2.0
import { expect, it } from "vitest";
import { buildAcceptStatements, type Admit } from "../../src/view";
import { NOW } from "./helpers";

const expected = [
  [
    {
      "sql": "INSERT INTO view_meta (key, value) SELECT ?1, '1' WHERE COALESCE((SELECT CAST(value AS INTEGER) FROM view_meta WHERE key = ?2), 0) < ?3 AND COALESCE((SELECT CAST(value AS INTEGER) FROM view_meta WHERE key = ?5), 0) < ?6 AND COALESCE((SELECT CAST(value AS INTEGER) FROM view_meta WHERE key = ?7), 0) < ?8 ON CONFLICT(key) DO UPDATE SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT) WHERE CAST(value AS INTEGER) < ?4 AND COALESCE((SELECT CAST(value AS INTEGER) FROM view_meta WHERE key = ?2), 0) < ?3 AND COALESCE((SELECT CAST(value AS INTEGER) FROM view_meta WHERE key = ?5), 0) < ?6 AND COALESCE((SELECT CAST(value AS INTEGER) FROM view_meta WHERE key = ?7), 0) < ?8",
      "bindings": [
        "cap:00501396:links:ff20a7ae48b31048",
        "bud:00501396:links:pv",
        120,
        60,
        "bud:00501396:_all:pv",
        480,
        "cap:00501396:_all:53338a5ec8b2f9c1",
        60
      ]
    },
    {
      "sql": "INSERT INTO view_meta (key, value) SELECT ?1, '1' WHERE changes() = 1 ON CONFLICT(key) DO UPDATE SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT) WHERE changes() = 1",
      "bindings": [
        "bud:00501396:links:pv"
      ]
    },
    {
      "sql": "INSERT INTO view_meta (key, value) SELECT ?1, '1' WHERE changes() = 1 ON CONFLICT(key) DO UPDATE SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT) WHERE changes() = 1",
      "bindings": [
        "bud:00501396:_all:pv"
      ]
    },
    {
      "sql": "INSERT INTO view_meta (key, value) SELECT ?1, '1' WHERE changes() = 1 ON CONFLICT(key) DO UPDATE SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT) WHERE changes() = 1",
      "bindings": [
        "cap:00501396:_all:53338a5ec8b2f9c1"
      ]
    },
    {
      "sql": "INSERT INTO view_events (ts, page, src_kind, src, country, region, city, browser, bmajor, os, device, lang, vp, net, bot_class, reason, first, site) SELECT ?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12, ?13, ?14, ?15, ?16, CASE WHEN ?18 IS NOT NULL AND NOT EXISTS (SELECT 1 FROM visitor_seen WHERE day = ?17 AND h = ?18) THEN 1 ELSE 0 END, ?19 WHERE changes() = 1",
      "bindings": [
        1805025600000,
        "home",
        "u",
        "bluesky",
        "US",
        "",
        "",
        "chrome",
        128,
        "linux",
        "desktop",
        "en",
        "m",
        "unknown",
        "h",
        "none",
        "2027-03-14",
        "ec5c236b12a7fa3a",
        "links"
      ]
    },
    {
      "sql": "INSERT OR IGNORE INTO visitor_seen (day, h) SELECT ?1, ?2 WHERE changes() = 1",
      "bindings": [
        "2027-03-14",
        "ec5c236b12a7fa3a"
      ]
    }
  ],
  [
    {
      "sql": "INSERT INTO view_meta (key, value) SELECT ?1, '1' WHERE COALESCE((SELECT CAST(value AS INTEGER) FROM view_meta WHERE key = ?2), 0) < ?3 AND COALESCE((SELECT CAST(value AS INTEGER) FROM view_meta WHERE key = ?5), 0) < ?6 AND COALESCE((SELECT CAST(value AS INTEGER) FROM view_meta WHERE key = ?7), 0) < ?8 ON CONFLICT(key) DO UPDATE SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT) WHERE CAST(value AS INTEGER) < ?4 AND COALESCE((SELECT CAST(value AS INTEGER) FROM view_meta WHERE key = ?2), 0) < ?3 AND COALESCE((SELECT CAST(value AS INTEGER) FROM view_meta WHERE key = ?5), 0) < ?6 AND COALESCE((SELECT CAST(value AS INTEGER) FROM view_meta WHERE key = ?7), 0) < ?8",
      "bindings": [
        "cap:00501396:links:ff20a7ae48b31048",
        "bud:00501396:links:pvbot",
        30,
        7,
        "bud:00501396:_all:pvbot",
        120,
        "cap:00501396:_all:53338a5ec8b2f9c1",
        7
      ]
    },
    {
      "sql": "INSERT INTO view_meta (key, value) SELECT ?1, '1' WHERE changes() = 1 ON CONFLICT(key) DO UPDATE SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT) WHERE changes() = 1",
      "bindings": [
        "bud:00501396:links:pvbot"
      ]
    },
    {
      "sql": "INSERT INTO view_meta (key, value) SELECT ?1, '1' WHERE changes() = 1 ON CONFLICT(key) DO UPDATE SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT) WHERE changes() = 1",
      "bindings": [
        "bud:00501396:_all:pvbot"
      ]
    },
    {
      "sql": "INSERT INTO view_meta (key, value) SELECT ?1, '1' WHERE changes() = 1 ON CONFLICT(key) DO UPDATE SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT) WHERE changes() = 1",
      "bindings": [
        "cap:00501396:_all:53338a5ec8b2f9c1"
      ]
    },
    {
      "sql": "INSERT INTO view_events (ts, page, src_kind, src, country, region, city, browser, bmajor, os, device, lang, vp, net, bot_class, reason, first, site) SELECT ?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12, ?13, ?14, ?15, ?16, CASE WHEN ?18 IS NOT NULL AND NOT EXISTS (SELECT 1 FROM visitor_seen WHERE day = ?17 AND h = ?18) THEN 1 ELSE 0 END, ?19 WHERE changes() = 1",
      "bindings": [
        1805025600000,
        "home",
        "u",
        "bluesky",
        "US",
        "",
        "",
        "other",
        0,
        "other",
        "other",
        "en",
        "m",
        "unknown",
        "a",
        "ua-declared-bot",
        "2027-03-14",
        null,
        "links"
      ]
    }
  ]
];
function build(bot: boolean, verified = false) {
  const db = { prepare(sql: string) { return { bind(...bindings: unknown[]) { return { sql, bindings }; } }; } };
  const env = { DB: db } as unknown as Parameters<typeof buildAcceptStatements>[0];
  const id = { cap: "ff20a7ae48b31048", capAll: "53338a5ec8b2f9c1", uv: "ec5c236b12a7fa3a" } as Parameters<typeof buildAcceptStatements>[1];
  const row = { ts: Math.floor(NOW / 3_600_000) * 3_600_000, site: "links", page: "home", kind: "u", src: "bluesky", geo: { country: "US", region: "", city: "" }, city: "", d: bot ? { browser: "other", bmajor: 0, os: "other", device: "other", lang: "en", cls: "a", reason: "ua-declared-bot" } : { browser: "chrome", bmajor: 128, os: "linux", device: "desktop", lang: "en", cls: "h", reason: "none" }, vp: "m" } as Parameters<typeof buildAcceptStatements>[2];
  const admit: Admit = { cls: verified ? "pvv" : bot ? "pvbot" : "pv", capTag: verified ? "v" : "", siteLimit: bot ? 30 : 120, accountLimit: bot ? 120 : 480, clientCap: bot ? 7 : 60, lane: verified ? "v" : null, claim: verified ? { key: "jt-example", day: "2027-03-14" } : null };
  const result = buildAcceptStatements(env, id, row, bot, admit, NOW);
  return { ...result, records: result.stmts as unknown as Array<{ sql: string; bindings: unknown[] }> };
}

it.each([false, true])("matches the recorded admission for bot=%s", (bot) => {
  const { records, eventIdx } = build(bot);
  expect(records).toEqual(expected[bot ? 1 : 0]);
  expect(eventIdx).toBe(4);
});

it("gates and inserts a verified claim after the lane", () => {
  const { records, eventIdx } = build(false, true);
  expect(eventIdx).toBe(4);
  expect(records[0].sql.match(/NOT EXISTS \(SELECT 1 FROM counters WHERE key=\?9 AND day=\?10\)/g)).toHaveLength(2);
  expect(records[0].bindings).toEqual(["cap:00501396:links:ff20a7ae48b31048v", "bud:00501396:links:pvv", 120, 60, "bud:00501396:_all:pvv", 480, "cap:00501396:_all:53338a5ec8b2f9c1v", 60, "jt-example", "2027-03-14"]);
  const seen = records.findIndex((record) => record.sql.startsWith("INSERT OR IGNORE INTO visitor_seen"));
  expect(records[seen - 2].bindings[0]).toBe("pvl-v-links");
  expect(records[seen - 1]).toEqual({ sql: "INSERT INTO counters (key,day,count) SELECT ?1,?2,1 WHERE changes()=1 ON CONFLICT (key,day) DO NOTHING", bindings: ["jt-example", "2027-03-14"] });
});
