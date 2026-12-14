// SPDX-License-Identifier: Apache-2.0
import { expect, it } from "vitest";
import { buildAcceptStatements, type Admit } from "../../src/view";
import { NOW } from "./helpers";

const expected = [
  [
    {
      "sql": "INSERT INTO view_cap (site, day, hour, cap, n) SELECT ?1, ?2, ?3, ?4, 1 WHERE COALESCE((SELECT n FROM view_budget WHERE site = ?1 AND day = ?2 AND hour = ?3 AND cls = ?7), 0) < ?6 AND COALESCE((SELECT n FROM view_budget_all WHERE day = ?2 AND hour = ?3 AND cls = ?7), 0) < ?8 AND COALESCE((SELECT n FROM view_cap_all WHERE day = ?2 AND hour = ?3 AND cap = ?9), 0) < ?10 ON CONFLICT (site, day, hour, cap) DO UPDATE SET n = n + 1 WHERE n < ?5 AND COALESCE((SELECT n FROM view_budget WHERE site = ?1 AND day = ?2 AND hour = ?3 AND cls = ?7), 0) < ?6 AND COALESCE((SELECT n FROM view_budget_all WHERE day = ?2 AND hour = ?3 AND cls = ?7), 0) < ?8 AND COALESCE((SELECT n FROM view_cap_all WHERE day = ?2 AND hour = ?3 AND cap = ?9), 0) < ?10",
      "bindings": [
        "links",
        "2027-03-14",
        12,
        "ff20a7ae48b31048",
        60,
        120,
        "pv",
        480,
        "53338a5ec8b2f9c1",
        60
      ]
    },
    {
      "sql": "INSERT INTO view_budget (site, day, hour, cls, n) SELECT ?1, ?2, ?3, ?4, 1 WHERE changes() = 1 ON CONFLICT (site, day, hour, cls) DO UPDATE SET n = n + 1 WHERE changes() = 1",
      "bindings": [
        "links",
        "2027-03-14",
        12,
        "pv"
      ]
    },
    {
      "sql": "INSERT INTO view_budget_all (day, hour, cls, n) SELECT ?1, ?2, ?3, 1 WHERE changes() = 1 ON CONFLICT (day, hour, cls) DO UPDATE SET n = n + 1 WHERE changes() = 1",
      "bindings": [
        "2027-03-14",
        12,
        "pv"
      ]
    },
    {
      "sql": "INSERT INTO view_cap_all (day, hour, cap, n) SELECT ?1, ?2, ?3, 1 WHERE changes() = 1 ON CONFLICT (day, hour, cap) DO UPDATE SET n = n + 1 WHERE changes() = 1",
      "bindings": [
        "2027-03-14",
        12,
        "53338a5ec8b2f9c1"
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
      "sql": "INSERT INTO view_cap (site, day, hour, cap, n) SELECT ?1, ?2, ?3, ?4, 1 WHERE COALESCE((SELECT n FROM view_budget WHERE site = ?1 AND day = ?2 AND hour = ?3 AND cls = ?7), 0) < ?6 AND COALESCE((SELECT n FROM view_budget_all WHERE day = ?2 AND hour = ?3 AND cls = ?7), 0) < ?8 AND COALESCE((SELECT n FROM view_cap_all WHERE day = ?2 AND hour = ?3 AND cap = ?9), 0) < ?10 ON CONFLICT (site, day, hour, cap) DO UPDATE SET n = n + 1 WHERE n < ?5 AND COALESCE((SELECT n FROM view_budget WHERE site = ?1 AND day = ?2 AND hour = ?3 AND cls = ?7), 0) < ?6 AND COALESCE((SELECT n FROM view_budget_all WHERE day = ?2 AND hour = ?3 AND cls = ?7), 0) < ?8 AND COALESCE((SELECT n FROM view_cap_all WHERE day = ?2 AND hour = ?3 AND cap = ?9), 0) < ?10",
      "bindings": [
        "links",
        "2027-03-14",
        12,
        "ff20a7ae48b31048",
        7,
        30,
        "pvbot",
        120,
        "53338a5ec8b2f9c1",
        7
      ]
    },
    {
      "sql": "INSERT INTO view_budget (site, day, hour, cls, n) SELECT ?1, ?2, ?3, ?4, 1 WHERE changes() = 1 ON CONFLICT (site, day, hour, cls) DO UPDATE SET n = n + 1 WHERE changes() = 1",
      "bindings": [
        "links",
        "2027-03-14",
        12,
        "pvbot"
      ]
    },
    {
      "sql": "INSERT INTO view_budget_all (day, hour, cls, n) SELECT ?1, ?2, ?3, 1 WHERE changes() = 1 ON CONFLICT (day, hour, cls) DO UPDATE SET n = n + 1 WHERE changes() = 1",
      "bindings": [
        "2027-03-14",
        12,
        "pvbot"
      ]
    },
    {
      "sql": "INSERT INTO view_cap_all (day, hour, cap, n) SELECT ?1, ?2, ?3, 1 WHERE changes() = 1 ON CONFLICT (day, hour, cap) DO UPDATE SET n = n + 1 WHERE changes() = 1",
      "bindings": [
        "2027-03-14",
        12,
        "53338a5ec8b2f9c1"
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
  expect(records[0].sql.match(/NOT EXISTS \(SELECT 1 FROM token_claim WHERE day = \?12 AND kind = \?11 AND id = \?13\)/g)).toHaveLength(2);
  expect(records[0].bindings).toEqual(["links", "2027-03-14", 12, "ff20a7ae48b31048v", 60, 120, "pvv", 480, "53338a5ec8b2f9c1v", 60, "jt", "2027-03-14", "example"]);
  const seen = records.findIndex((record) => record.sql.startsWith("INSERT OR IGNORE INTO visitor_seen"));
  expect(records[seen - 2]!.bindings).toEqual(["links", "2027-03-14", "v"]);
  expect(records[seen - 1]).toEqual({ sql: "INSERT INTO token_claim (day, kind, id) SELECT ?1, ?2, ?3 WHERE changes() = 1 ON CONFLICT (day, kind, id) DO NOTHING", bindings: ["2027-03-14", "jt", "example"] });
});
