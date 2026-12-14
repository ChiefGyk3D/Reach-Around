// SPDX-License-Identifier: Apache-2.0
import { beforeEach, expect, it } from "vitest";
import { normalizeAddress } from "../../src/address";
import { BEACON_TTL_SECONDS, clientHashFor, signBeacon } from "../../src/beacon";
import { handleView } from "../../src/view";
import { DB, IP4, NOW, beacon, clearAll, makeEnv } from "./helpers";
import { clearCounters } from "../counters";

beforeEach(async () => {
  await clearAll();
  await clearCounters(DB);
});

it("preserves each admission batch", async () => {
  const batches: Array<Array<{ sql: string; bindings: unknown[] }>> = [];
  const records = new WeakMap<D1PreparedStatement, { sql: string; bindings: unknown[] }>();
  const db = new Proxy(DB, {
    get(target, prop) {
      if (prop === "prepare") return (sql: string) => {
        const stmt = target.prepare(sql);
        const record = { sql, bindings: [] as unknown[] };
        const wrapped = new Proxy(stmt, { get(s, key) {
          if (key === "bind") return (...values: unknown[]) => {
            const bound = s.bind(...values);
            records.set(bound, { sql, bindings: values });
            return bound;
          };
          const value = Reflect.get(s, key, s);
          return typeof value === "function" ? value.bind(s) : value;
        } });
        records.set(wrapped, record);
        return wrapped;
      };
      if (prop === "batch") return async (stmts: D1PreparedStatement[]) => {
        batches.push(stmts.map((s) => records.get(s)!));
        return target.batch(stmts);
      };
      const value = Reflect.get(target, prop, target);
      return typeof value === "function" ? value.bind(target) : value;
    },
  });
  const key = "k".repeat(32);
  const iat = Math.floor(NOW / 1000) - 5;
  const token = await signBeacon(key, { sid: "links", ch: (await clientHashFor(key, normalizeAddress(IP4)))!, iat, exp: iat + BEACON_TTL_SECONDS });
  const scenarios = [
    { req: beacon(), env: {} },
    { req: beacon({ headers: { "User-Agent": "curl/8.5.0" } }), env: {} },
    { req: beacon({ cf: { regionCode: "EX", city: "Exampleton" } }), env: { GEO_LEVEL: "city" } },
    { req: beacon({ path: `/e/v/home?t=${encodeURIComponent(token)}` }), env: { BEACON_MODE: "observe", BEACON_HMAC_KEY: key } },
    { req: beacon(), env: {} },
    { req: beacon(), env: { BEACON_MODE: "off" } },
  ];
  for (const scenario of scenarios) {
    await clearAll();
    await clearCounters(DB);
    await handleView(scenario.req, makeEnv({ ...scenario.env, DB: db }), NOW);
  }
  expect(batches).toEqual(EXPECTED_BATCHES);
});

// Recorded from the unchanged handler before the accept() refactor (1141 slice 1); the refactor must not change a byte.
// Re-recorded for the schema baseline (#1213): the same statements in the same order with the same decisions,
// retargeted from view_meta and counters text keys to the integer tables (docs/design/baseline-reset-2026-12.md).
const EXPECTED_BATCHES = [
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
  ],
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
        "EX",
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
      "sql": "INSERT INTO view_city_daily (site, day, country, region, city, bot_class, views, uniques) SELECT ?1, ?2, ?3, ?4, ?5, ?6, 1, e.first FROM view_events e WHERE e.id = last_insert_rowid() AND changes() = 1 ON CONFLICT (site, day, country, region, city, bot_class) DO UPDATE SET views = views + 1, uniques = uniques + excluded.uniques WHERE changes() = 1",
      "bindings": [
        "links",
        "2027-03-14",
        "US",
        "EX",
        "Exampleton",
        "h"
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
      "sql": "INSERT INTO view_lane (site, day, lane, n) SELECT ?1, ?2, ?3, 1 WHERE changes() = 1 ON CONFLICT (site, day, lane) DO UPDATE SET n = n + 1 WHERE changes() = 1",
      "bindings": [
        "links",
        "2027-03-14",
        "v"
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
  ]
];
