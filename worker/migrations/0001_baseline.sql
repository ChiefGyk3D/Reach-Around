-- SPDX-License-Identifier: Apache-2.0
-- Analytics database baseline (issue #1213, epic #753, docs/design/storage-architecture.md 13.5).
--
-- One file replaces the old chain (0001, 0005 to 0023). It was written before the first production
-- deploy, the only time a reset is possible (ADR 0008). It follows docs/design/schema-conventions.md:
-- every table STRICT; an integer count column named n; rollup tables keyed (site, day, ...),
-- (site, month, ...) or (site, week, ...); no day_tz (periods are UTC); WITHOUT ROWID on every composite
-- key. docs/design/baseline-reset-2026-12.md maps every old table and column to this file.
--
-- What is deliberately not here:
--   * There is no column for an address, user agent, referrer URL, coordinates, postal code or ASN: what
--     is not stored cannot leak. Only small closed categories exist (worker/test/views/schema.test.ts).
--   * leads, kit_events and kit_meta are the empty legacy slot of the lead tables (section 8): the Worker
--     keeps lead data only in the leads database (worker/leads-migrations) and refuses to serve while this
--     database holds a lead row (src/kit/separation.ts). They stay until the leads baseline (#1214) lands.
--   * The old `counters` table, which mixed seven purposes under one text key, is split by purpose
--     (section 4), and counters that lived as text in view_meta are integers (section 5).
--
-- CHECK clauses are small on purpose (CI's SQLite has a parser stack limit). `site` is one definition:
-- length 1 to 20 and only a-z, 0-9 and hyphen (the leading-character rule stays in sites.ts).

-- ---------------------------------------------------------------- 1. clicks (raw)

-- One row per accepted click. There is deliberately no column for an IP address, user agent or referrer.
-- A row holds a source or a country, never both (the Worker writes only one). Raw timestamps are whole
-- hours. `site` defaults to 'links', the site this database served before there were several (as 0008 did);
-- every writer sets it. clickfunnel.ts reads this table (site discovery and the hourly click fill), so it stays, and
-- retention.ts purges it at 90 days.
CREATE TABLE click_events (
  id INTEGER PRIMARY KEY,
  ts INTEGER NOT NULL,
  link_id TEXT NOT NULL,
  country TEXT,
  site TEXT NOT NULL DEFAULT 'links' CHECK (length(site) BETWEEN 1 AND 20 AND site GLOB '[a-z0-9]*' AND site NOT GLOB '*[^a-z0-9-]*'),
  src TEXT CHECK (src IS NULL OR (length(src) BETWEEN 1 AND 30 AND src NOT GLOB '*[^a-z0-9-]*' AND country IS NULL)),
  destination_kind TEXT NOT NULL DEFAULT 'link' CHECK (destination_kind IN ('link', 'social_icon'))
) STRICT;
CREATE INDEX idx_click_events_ts ON click_events (ts);

-- ---------------------------------------------------------------- 2. page views (raw, short lived)

-- One row per accepted view. Source kinds: d direct, i internal (another tab of this site), r referrer
-- host, u utm label, o other (rollup only). Bot classes: h human-likely, v verified-crawler (claims only),
-- a automated, s suspicious. `reason` is a value from the closed list in botclass.ts.
CREATE TABLE view_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts INTEGER NOT NULL,
  page TEXT NOT NULL,
  src_kind TEXT NOT NULL CHECK (src_kind IN ('d', 'i', 'r', 'u', 'o')),
  src TEXT NOT NULL DEFAULT '',
  country TEXT NOT NULL DEFAULT '',
  region TEXT NOT NULL DEFAULT '',
  city TEXT NOT NULL DEFAULT '',
  browser TEXT NOT NULL DEFAULT 'other',
  bmajor INTEGER NOT NULL DEFAULT 0,
  os TEXT NOT NULL DEFAULT 'other',
  device TEXT NOT NULL DEFAULT 'other',
  lang TEXT NOT NULL DEFAULT '',
  vp TEXT NOT NULL DEFAULT '',
  net TEXT NOT NULL DEFAULT 'unknown',
  bot_class TEXT NOT NULL CHECK (bot_class IN ('h', 'v', 'a', 's')),
  reason TEXT NOT NULL,
  first INTEGER NOT NULL DEFAULT 0,
  site TEXT NOT NULL DEFAULT 'links' CHECK (length(site) BETWEEN 1 AND 20 AND site GLOB '[a-z0-9]*' AND site NOT GLOB '*[^a-z0-9-]*')
) STRICT;
CREATE INDEX idx_view_events_ts ON view_events (ts);
CREATE INDEX idx_view_events_site_ts ON view_events (site, ts);

-- The daily keyed hash of the connection address, humans only, current UTC day. No other column and no
-- key shared with view_events, so a hash cannot be joined to a row. The daily job deletes every row
-- before today.
CREATE TABLE visitor_seen (
  day TEXT NOT NULL,
  h TEXT NOT NULL,
  PRIMARY KEY (day, h)
) WITHOUT ROWID, STRICT;

-- Text state only: rolled_through:<site>, rollup_last_ok, rollup_lease, config_err, health:<condition>,
-- the backlog day markers and similar. Never request data, and no numeric counter (see meta_count).
CREATE TABLE view_meta (
  key TEXT NOT NULL PRIMARY KEY,
  value TEXT NOT NULL
) WITHOUT ROWID, STRICT;

-- The two integer bookkeeping counters that used to be text in view_meta. rollup_overdue_rows: raw rows
-- dropped at the retention ceiling before they were counted (viewretention.ts). click_counter_err:
-- click counter failures, a number only, never content (click.ts).
CREATE TABLE meta_count (
  key TEXT NOT NULL PRIMARY KEY CHECK (key IN ('rollup_overdue_rows', 'click_counter_err')),
  n INTEGER NOT NULL CHECK (n >= 0)
) WITHOUT ROWID, STRICT;

-- ---------------------------------------------------------------- 3. page view rollups and funnel

-- Three separate marginal tables, one kind of fact each, so a day's browsers, systems, languages and
-- cities can never be recombined into a per-visitor profile.

-- Source and page by country. src_kind as in view_events.
CREATE TABLE view_daily (
  site TEXT NOT NULL CHECK (length(site) BETWEEN 1 AND 20 AND site GLOB '[a-z0-9]*' AND site NOT GLOB '*[^a-z0-9-]*'),
  day TEXT NOT NULL,
  page TEXT NOT NULL,
  src_kind TEXT NOT NULL CHECK (src_kind IN ('d', 'i', 'r', 'u', 'o')),
  src TEXT NOT NULL,
  country TEXT NOT NULL,
  bot_class TEXT NOT NULL CHECK (bot_class IN ('h', 'v', 'a', 's')),
  views INTEGER NOT NULL CHECK (views >= 1),
  uniques INTEGER NOT NULL CHECK (uniques >= 0),
  PRIMARY KEY (site, day, page, src_kind, src, country, bot_class)
) WITHOUT ROWID, STRICT;

-- One dimension at a time: (dim, value) is a single pair per row.
CREATE TABLE view_dim_daily (
  site TEXT NOT NULL CHECK (length(site) BETWEEN 1 AND 20 AND site GLOB '[a-z0-9]*' AND site NOT GLOB '*[^a-z0-9-]*'),
  day TEXT NOT NULL,
  dim TEXT NOT NULL CHECK (dim IN ('browser', 'os', 'device', 'lang', 'vp', 'net', 'reason')),
  value TEXT NOT NULL,
  bot_class TEXT NOT NULL CHECK (bot_class IN ('h', 'v', 'a', 's')),
  views INTEGER NOT NULL CHECK (views >= 1),
  uniques INTEGER NOT NULL CHECK (uniques >= 0),
  PRIMARY KEY (site, day, dim, value, bot_class)
) WITHOUT ROWID, STRICT;

-- Geography only; never joined to browser, system or language.
CREATE TABLE view_geo_daily (
  site TEXT NOT NULL CHECK (length(site) BETWEEN 1 AND 20 AND site GLOB '[a-z0-9]*' AND site NOT GLOB '*[^a-z0-9-]*'),
  day TEXT NOT NULL,
  country TEXT NOT NULL,
  region TEXT NOT NULL,
  city TEXT NOT NULL,
  bot_class TEXT NOT NULL CHECK (bot_class IN ('h', 'v', 'a', 's')),
  views INTEGER NOT NULL CHECK (views >= 1),
  uniques INTEGER NOT NULL CHECK (uniques >= 0),
  PRIMARY KEY (site, day, country, region, city, bot_class)
) WITHOUT ROWID, STRICT;

-- City counters for page views (#778). A raw row never carries a city. When a site's geography level is
-- `city`, the Worker adds one to this counter in the same batch that stores the view; the daily rollup
-- reads it, applies the small-count floor and folds a city under the floor into its region.
CREATE TABLE view_city_daily (
  site TEXT NOT NULL CHECK (length(site) BETWEEN 1 AND 20 AND site NOT GLOB '*[^a-z0-9-]*'),
  day TEXT NOT NULL CHECK (length(day) = 10),
  country TEXT NOT NULL,
  region TEXT NOT NULL,
  city TEXT NOT NULL CHECK (length(city) BETWEEN 1 AND 60),
  bot_class TEXT NOT NULL CHECK (bot_class IN ('h', 'v', 'a', 's')),
  views INTEGER NOT NULL CHECK (views >= 1),
  uniques INTEGER NOT NULL CHECK (uniques >= 0),
  PRIMARY KEY (site, day, country, region, city, bot_class)
) WITHOUT ROWID, STRICT;

-- Per (site, day) totals so the tables can be reconciled against each other, and the state that makes
-- late rows and re-rolls safe: max_id is the highest raw row id the day's aggregates count, rerolls how
-- many times the day was re-rolled, reroll_closed 1 once the day will never be re-rolled again.
CREATE TABLE view_rollup_log (
  site TEXT NOT NULL CHECK (length(site) BETWEEN 1 AND 20 AND site GLOB '[a-z0-9]*' AND site NOT GLOB '*[^a-z0-9-]*'),
  day TEXT NOT NULL,
  raw_views INTEGER NOT NULL,
  views INTEGER NOT NULL,
  uniques INTEGER NOT NULL,
  rows_core INTEGER NOT NULL,
  rows_dim INTEGER NOT NULL,
  rows_geo INTEGER NOT NULL,
  rolled_at INTEGER NOT NULL,
  max_id INTEGER NOT NULL DEFAULT 0,
  rerolls INTEGER NOT NULL DEFAULT 0,
  reroll_closed INTEGER NOT NULL DEFAULT 0 CHECK (reroll_closed IN (0, 1)),
  PRIMARY KEY (site, day)
) WITHOUT ROWID, STRICT;

-- Hour-of-day and UTC-weekday owner-report aggregate (#410). One row per site, UTC day, UTC hour and
-- closed bot class. It carries counts only, so it cannot pair time with source, country, device or a
-- person.
CREATE TABLE view_hour_daily (
  site TEXT NOT NULL CHECK (length(site) BETWEEN 1 AND 20 AND site NOT GLOB '*[^a-z0-9-]*'),
  day TEXT NOT NULL CHECK (length(day) = 10),
  hour INTEGER NOT NULL CHECK (hour BETWEEN 0 AND 23),
  bot_class TEXT NOT NULL CHECK (bot_class IN ('h', 'v', 'a', 's')),
  views INTEGER NOT NULL CHECK (views >= 0),
  clicks INTEGER NOT NULL CHECK (clicks >= 0 AND (views > 0 OR clicks > 0)),
  PRIMARY KEY (site, day, hour, bot_class)
) WITHOUT ROWID, STRICT;

-- Funnel rollups, aggregate only (#331, #409, #566). Four marginal counters, one closed label each, never
-- a joined cell; the monthly twins hold the sum of a closed month with a fold cap. A day is sealed by
-- the hourly job after it closes (click_seal), and the Worker never increments a sealed day.
-- destination_kind is part of a cell's identity (#438) and of the key; it stays the last column, as in the
-- old chain. Row bounds are set in clickfunnel.ts.
CREATE TABLE click_src_daily (
  site TEXT NOT NULL CHECK (length(site) BETWEEN 1 AND 20 AND site NOT GLOB '*[^a-z0-9-]*'),
  day TEXT NOT NULL CHECK (length(day) = 10),
  link_id TEXT NOT NULL CHECK (length(link_id) BETWEEN 1 AND 40),
  src TEXT NOT NULL CHECK (length(src) BETWEEN 1 AND 30 AND src NOT GLOB '*[^a-z0-9-]*'),
  clicks INTEGER NOT NULL CHECK (clicks >= 1),
  destination_kind TEXT NOT NULL DEFAULT 'link' CHECK (destination_kind IN ('link', 'social_icon')),
  PRIMARY KEY (site, day, link_id, destination_kind, src)
) WITHOUT ROWID, STRICT;

CREATE TABLE click_country_daily (
  site TEXT NOT NULL CHECK (length(site) BETWEEN 1 AND 20 AND site NOT GLOB '*[^a-z0-9-]*'),
  day TEXT NOT NULL CHECK (length(day) = 10),
  link_id TEXT NOT NULL CHECK (length(link_id) BETWEEN 1 AND 40),
  country TEXT NOT NULL CHECK (length(country) = 2 AND country NOT GLOB '*[^A-Z]*'),
  clicks INTEGER NOT NULL CHECK (clicks >= 1),
  destination_kind TEXT NOT NULL DEFAULT 'link' CHECK (destination_kind IN ('link', 'social_icon')),
  PRIMARY KEY (site, day, link_id, destination_kind, country)
) WITHOUT ROWID, STRICT;

CREATE TABLE click_landing_daily (
  site TEXT NOT NULL CHECK (length(site) BETWEEN 1 AND 20 AND site NOT GLOB '*[^a-z0-9-]*'),
  day TEXT NOT NULL CHECK (length(day) = 10),
  link_id TEXT NOT NULL CHECK (length(link_id) BETWEEN 1 AND 40),
  destination_kind TEXT NOT NULL CHECK (destination_kind IN ('link', 'social_icon')),
  landing TEXT NOT NULL CHECK (length(landing) BETWEEN 1 AND 30 AND landing NOT GLOB '*[^a-z0-9-]*'),
  clicks INTEGER NOT NULL CHECK (clicks >= 1),
  PRIMARY KEY (site, day, link_id, destination_kind, landing)
) WITHOUT ROWID, STRICT;

CREATE TABLE click_hop_daily (
  site TEXT NOT NULL CHECK (length(site) BETWEEN 1 AND 20 AND site NOT GLOB '*[^a-z0-9-]*'),
  day TEXT NOT NULL CHECK (length(day) = 10),
  link_id TEXT NOT NULL CHECK (length(link_id) BETWEEN 1 AND 40),
  destination_kind TEXT NOT NULL CHECK (destination_kind IN ('link', 'social_icon')),
  hop TEXT NOT NULL CHECK (length(hop) BETWEEN 1 AND 30 AND hop NOT GLOB '*[^a-z0-9-]*'),
  clicks INTEGER NOT NULL CHECK (clicks >= 1),
  PRIMARY KEY (site, day, link_id, destination_kind, hop)
) WITHOUT ROWID, STRICT;

CREATE TABLE click_src_monthly (
  site TEXT NOT NULL CHECK (length(site) BETWEEN 1 AND 20 AND site NOT GLOB '*[^a-z0-9-]*'),
  month TEXT NOT NULL CHECK (length(month) = 7),
  link_id TEXT NOT NULL CHECK (length(link_id) BETWEEN 1 AND 40),
  src TEXT NOT NULL CHECK (length(src) BETWEEN 1 AND 30 AND src NOT GLOB '*[^a-z0-9-]*'),
  clicks INTEGER NOT NULL CHECK (clicks >= 1),
  destination_kind TEXT NOT NULL DEFAULT 'link' CHECK (destination_kind IN ('link', 'social_icon')),
  PRIMARY KEY (site, month, link_id, destination_kind, src)
) WITHOUT ROWID, STRICT;

CREATE TABLE click_country_monthly (
  site TEXT NOT NULL CHECK (length(site) BETWEEN 1 AND 20 AND site NOT GLOB '*[^a-z0-9-]*'),
  month TEXT NOT NULL CHECK (length(month) = 7),
  link_id TEXT NOT NULL CHECK (length(link_id) BETWEEN 1 AND 40),
  country TEXT NOT NULL CHECK (length(country) = 2 AND country NOT GLOB '*[^A-Z]*'),
  clicks INTEGER NOT NULL CHECK (clicks >= 1),
  destination_kind TEXT NOT NULL DEFAULT 'link' CHECK (destination_kind IN ('link', 'social_icon')),
  PRIMARY KEY (site, month, link_id, destination_kind, country)
) WITHOUT ROWID, STRICT;

CREATE TABLE click_landing_monthly (
  site TEXT NOT NULL CHECK (length(site) BETWEEN 1 AND 20 AND site NOT GLOB '*[^a-z0-9-]*'),
  month TEXT NOT NULL CHECK (length(month) = 7),
  link_id TEXT NOT NULL CHECK (length(link_id) BETWEEN 1 AND 40),
  destination_kind TEXT NOT NULL CHECK (destination_kind IN ('link', 'social_icon')),
  landing TEXT NOT NULL CHECK (length(landing) BETWEEN 1 AND 30 AND landing NOT GLOB '*[^a-z0-9-]*'),
  clicks INTEGER NOT NULL CHECK (clicks >= 1),
  PRIMARY KEY (site, month, link_id, destination_kind, landing)
) WITHOUT ROWID, STRICT;

CREATE TABLE click_hop_monthly (
  site TEXT NOT NULL CHECK (length(site) BETWEEN 1 AND 20 AND site NOT GLOB '*[^a-z0-9-]*'),
  month TEXT NOT NULL CHECK (length(month) = 7),
  link_id TEXT NOT NULL CHECK (length(link_id) BETWEEN 1 AND 40),
  destination_kind TEXT NOT NULL CHECK (destination_kind IN ('link', 'social_icon')),
  hop TEXT NOT NULL CHECK (length(hop) BETWEEN 1 AND 30 AND hop NOT GLOB '*[^a-z0-9-]*'),
  clicks INTEGER NOT NULL CHECK (clicks >= 1),
  PRIMARY KEY (site, month, link_id, destination_kind, hop)
) WITHOUT ROWID, STRICT;

-- A sealed (site, day): the Worker adds nothing to it any more.
CREATE TABLE click_seal (
  site TEXT NOT NULL CHECK (length(site) BETWEEN 1 AND 20 AND site NOT GLOB '*[^a-z0-9-]*'),
  day TEXT NOT NULL CHECK (length(day) = 10),
  sealed_at INTEGER NOT NULL,
  PRIMARY KEY (site, day)
) WITHOUT ROWID, STRICT;

-- The new-cell budget of a (site, day, UTC hour): NEW CELLS created so far in that hour (clicks on
-- existing cells never count). Each hour has its own slice, so flooding in one hour cannot stop new cells
-- for the rest of the day. click_budget_lh is a separate slice for the landing and hop tables.
CREATE TABLE click_budget (
  site TEXT NOT NULL CHECK (length(site) BETWEEN 1 AND 20 AND site NOT GLOB '*[^a-z0-9-]*'),
  day TEXT NOT NULL CHECK (length(day) = 10),
  hour INTEGER NOT NULL CHECK (hour BETWEEN 0 AND 23),
  clicks INTEGER NOT NULL CHECK (clicks >= 1),
  PRIMARY KEY (site, day, hour)
) WITHOUT ROWID, STRICT;

CREATE TABLE click_budget_lh (
  site TEXT NOT NULL CHECK (length(site) BETWEEN 1 AND 20 AND site NOT GLOB '*[^a-z0-9-]*'),
  day TEXT NOT NULL CHECK (length(day) = 10),
  hour INTEGER NOT NULL CHECK (hour BETWEEN 0 AND 23),
  clicks INTEGER NOT NULL CHECK (clicks >= 1),
  PRIMARY KEY (site, day, hour)
) WITHOUT ROWID, STRICT;

-- A capacity counter: counting capacity ran out on this (site, day). first_hour is the UTC hour it began
-- and folded the clicks that went into the overflow row (an upper bound).
CREATE TABLE click_capacity (
  site TEXT NOT NULL CHECK (length(site) BETWEEN 1 AND 20 AND site NOT GLOB '*[^a-z0-9-]*'),
  day TEXT NOT NULL CHECK (length(day) = 10),
  marked_at INTEGER NOT NULL,
  first_hour INTEGER NOT NULL CHECK (first_hour BETWEEN 0 AND 23),
  folded INTEGER NOT NULL CHECK (folded >= 1),
  PRIMARY KEY (site, day)
) WITHOUT ROWID, STRICT;

-- The first day the funnel knew a site, so the hourly job can seal quiet days from then on, and the
-- first day the landing and hop tables had cells for a site (a period before it is "not collected").
CREATE TABLE click_funnel_state (
  site TEXT NOT NULL PRIMARY KEY CHECK (length(site) BETWEEN 1 AND 20 AND site NOT GLOB '*[^a-z0-9-]*'),
  from_day TEXT NOT NULL CHECK (length(from_day) = 10)
) WITHOUT ROWID, STRICT;

CREATE TABLE click_landing_state (
  site TEXT NOT NULL PRIMARY KEY CHECK (length(site) BETWEEN 1 AND 20 AND site NOT GLOB '*[^a-z0-9-]*'),
  from_day TEXT NOT NULL CHECK (length(from_day) = 10)
) WITHOUT ROWID, STRICT;

-- A month that was rolled up (even when it had no cells to add).
CREATE TABLE click_month_log (
  site TEXT NOT NULL CHECK (length(site) BETWEEN 1 AND 20 AND site NOT GLOB '*[^a-z0-9-]*'),
  month TEXT NOT NULL CHECK (length(month) = 7),
  rolled_at INTEGER NOT NULL,
  exhausted_days INTEGER NOT NULL CHECK (exhausted_days >= 0),
  folded_clicks INTEGER NOT NULL CHECK (folded_clicks >= 0),
  PRIMARY KEY (site, month)
) WITHOUT ROWID, STRICT;

-- ---------------------------------------------------------------- 4. counters, split by purpose
-- Each table has one closed key shape and its own purge predicate. A purge never has to read a key's
-- spelling to decide what a row is.

-- Account-wide budgets: the kit route budgets (route-gate, route-view), the daily send, alert and
-- inquiry budgets, the new-lead and once-a-day alert claims, and the account mint-claim budget. `period`
-- is a UTC day (YYYY-MM-DD) or a UTC hour (YYYY-MM-DDTHH). Purge: older than COUNTER_KEEP_DAYS (limits.ts).
CREATE TABLE budget_use (
  key TEXT NOT NULL CHECK (length(key) BETWEEN 1 AND 64 AND key NOT GLOB '*[^a-z0-9_-]*'),
  -- D1 caps a GLOB pattern at 50 bytes, so the date and the hour are checked apart.
  period TEXT NOT NULL CHECK (
    length(period) IN (10, 13)
    AND period GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]*'
    AND (length(period) = 10 OR substr(period, 11) GLOB 'T[0-9][0-9]')
    -- A real calendar day: month 01-12, day 01-31, short months, and February at most 29 (leap years
    -- are not checked), hour 00-23.
    AND substr(period, 6, 2) BETWEEN '01' AND '12'
    AND substr(period, 9, 2) BETWEEN '01' AND '31'
    AND NOT (substr(period, 6, 2) = '02' AND substr(period, 9, 2) > '29')
    AND NOT (substr(period, 6, 2) IN ('04', '06', '09', '11') AND substr(period, 9, 2) = '31')
    AND (length(period) = 10 OR substr(period, 12, 2) <= '23')
  ),
  n INTEGER NOT NULL CHECK (n >= 0),
  PRIMARY KEY (period, key)
) WITHOUT ROWID, STRICT;

-- Single-use token claims: a beacon token the click or view route accepted (jt), a mint proof of work
-- (pw) and a Turnstile response (ts). `id` is the first 20 bytes of the SHA-256 of the token id, in hex;
-- `day` is the UTC day the token was issued. A row's existence is the whole fact. Purge: kind jt after
-- CLAIM_KEEP_DAYS (a claim must outlive the token's lifetime), every kind after COUNTER_KEEP_DAYS.
CREATE TABLE token_claim (
  day TEXT NOT NULL CHECK (length(day) = 10 AND day GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
  kind TEXT NOT NULL CHECK (kind IN ('jt', 'pw', 'ts')),
  id TEXT NOT NULL CHECK (length(id) = 40 AND id NOT GLOB '*[^0-9a-f]*'),
  PRIMARY KEY (day, kind, id)
) WITHOUT ROWID, STRICT;

-- The per-site hourly mint budget (clients asking for a beacon token). Purge: older than COUNTER_KEEP_DAYS.
CREATE TABLE mint_site_hour (
  site TEXT NOT NULL CHECK (length(site) BETWEEN 1 AND 20 AND site NOT GLOB '*[^a-z0-9-]*'),
  day TEXT NOT NULL CHECK (length(day) = 10),
  hour INTEGER NOT NULL CHECK (hour BETWEEN 0 AND 23),
  n INTEGER NOT NULL CHECK (n >= 0),
  PRIMARY KEY (day, site, hour)
) WITHOUT ROWID, STRICT;

-- Page views accepted per site and UTC day in each lane (u unverified, v verified): a label, not a filter.
-- Purge: older than COUNTER_KEEP_DAYS.
CREATE TABLE view_lane (
  site TEXT NOT NULL CHECK (length(site) BETWEEN 1 AND 20 AND site NOT GLOB '*[^a-z0-9-]*'),
  day TEXT NOT NULL CHECK (length(day) = 10),
  lane TEXT NOT NULL CHECK (lane IN ('u', 'v')),
  n INTEGER NOT NULL CHECK (n >= 0),
  PRIMARY KEY (day, site, lane)
) WITHOUT ROWID, STRICT;

-- The click write ceiling (clickceiling.ts), per site and UTC day. kind and slot:
--   day   ''      the writes charged today, all lanes (the health check reads it)
--   hour  HH      the writes charged in one UTC hour
--   lane  u or v  the writes charged to one lane
--   first <link>  marks that the link has had its first click today
--   drop  ''      clicks dropped past the limits, capped at CLICK_DROP_COUNT_CAP
-- Purge: older than COUNTER_KEEP_DAYS.
CREATE TABLE click_ceiling (
  site TEXT NOT NULL CHECK (length(site) BETWEEN 1 AND 20 AND site NOT GLOB '*[^a-z0-9-]*'),
  day TEXT NOT NULL CHECK (length(day) = 10),
  kind TEXT NOT NULL CHECK (kind IN ('day', 'hour', 'lane', 'first', 'drop')),
  slot TEXT NOT NULL CHECK (
    (kind IN ('day', 'drop') AND slot = '')
    OR (kind = 'hour' AND length(slot) = 2 AND slot NOT GLOB '*[^0-9]*')
    OR (kind = 'lane' AND slot IN ('u', 'v'))
    OR (kind = 'first' AND length(slot) BETWEEN 1 AND 40)
  ),
  n INTEGER NOT NULL CHECK (n >= 0),
  PRIMARY KEY (day, site, kind, slot)
) WITHOUT ROWID, STRICT;

-- Set once a day while clicks are refused for an unusable setting (no content, no site). The hourly
-- health check reads it. Purge: older than COUNTER_KEEP_DAYS.
CREATE TABLE click_setup_flag (
  day TEXT NOT NULL PRIMARY KEY CHECK (length(day) = 10),
  n INTEGER NOT NULL CHECK (n >= 0)
) WITHOUT ROWID, STRICT;

-- ---------------------------------------------------------------- 5. page view hourly counters
-- These were text values in view_meta (`bud:<hour>:<site>:<class>` and `cap:<hour>:<site>:<hash>`). The
-- hour is a UTC day and an hour 0 to 23. `_all` was a pseudo-site; the account-wide rows are their own
-- tables because `_all` is not a valid site. Purge (viewretention.ts): budgets after 48 hours, per-client
-- caps after the previous hour.

-- Accepted views per site and class (pv, pvbot, pvv, pvvbot) in one UTC hour.
CREATE TABLE view_budget (
  site TEXT NOT NULL CHECK (length(site) BETWEEN 1 AND 20 AND site NOT GLOB '*[^a-z0-9-]*'),
  day TEXT NOT NULL CHECK (length(day) = 10),
  hour INTEGER NOT NULL CHECK (hour BETWEEN 0 AND 23),
  cls TEXT NOT NULL CHECK (cls IN ('pv', 'pvbot', 'pvv', 'pvvbot')),
  n INTEGER NOT NULL CHECK (n >= 0),
  PRIMARY KEY (day, hour, site, cls)
) WITHOUT ROWID, STRICT;

-- The same, account-wide.
CREATE TABLE view_budget_all (
  day TEXT NOT NULL CHECK (length(day) = 10),
  hour INTEGER NOT NULL CHECK (hour BETWEEN 0 AND 23),
  cls TEXT NOT NULL CHECK (cls IN ('pv', 'pvbot', 'pvv', 'pvvbot')),
  n INTEGER NOT NULL CHECK (n >= 0),
  PRIMARY KEY (day, hour, cls)
) WITHOUT ROWID, STRICT;

-- Views one client (a 64-bit keyed hash, plus a trailing v in the verified lane) may add to a site in one
-- UTC hour, and the same across every site. Never stored beside an event; expires within two hours.
CREATE TABLE view_cap (
  site TEXT NOT NULL CHECK (length(site) BETWEEN 1 AND 20 AND site NOT GLOB '*[^a-z0-9-]*'),
  day TEXT NOT NULL CHECK (length(day) = 10),
  hour INTEGER NOT NULL CHECK (hour BETWEEN 0 AND 23),
  cap TEXT NOT NULL CHECK (length(cap) BETWEEN 1 AND 40 AND cap NOT GLOB '*[^0-9a-fv]*'),
  n INTEGER NOT NULL CHECK (n >= 0),
  PRIMARY KEY (day, hour, site, cap)
) WITHOUT ROWID, STRICT;

CREATE TABLE view_cap_all (
  day TEXT NOT NULL CHECK (length(day) = 10),
  hour INTEGER NOT NULL CHECK (hour BETWEEN 0 AND 23),
  cap TEXT NOT NULL CHECK (length(cap) BETWEEN 1 AND 40 AND cap NOT GLOB '*[^0-9a-fv]*'),
  n INTEGER NOT NULL CHECK (n >= 0),
  PRIMARY KEY (day, hour, cap)
) WITHOUT ROWID, STRICT;

-- ---------------------------------------------------------------- 6. owner alerts, coverage, anonymous

-- Owner alert quotas and dedup (#252): shared durable state, so the per-minute limit, the daily budget and
-- the dedup hold across Worker isolates. `host` is the lowercase SITE_HOST of the Worker itself (it may
-- hold dots), not a site id, so these tables do not take the (site, day, ...) key shape.
--   alert_quota  one row per (host, channel, scope, window). `scope` is 'minute' (window_start = the UTC
--                minute in ms) or 'day' (the UTC day in ms; channel 'all' counts alerts, not sends).
--   alert_dedup  one row per (host, event_hash): a salted SHA-256 prefix of the event kind and address,
--                kept at most ten minutes (expires_at, ms) and pruned on every write. No address.
-- Both are bounded: expired rows are deleted on each write, and the Worker refuses a new row at a hard
-- cap (2000 quota rows, 500 dedup rows).
CREATE TABLE alert_quota (
  host TEXT NOT NULL CHECK (length(host) BETWEEN 1 AND 64),
  channel TEXT NOT NULL CHECK (length(channel) BETWEEN 1 AND 16),
  scope TEXT NOT NULL CHECK (scope IN ('minute', 'day')),
  window_start INTEGER NOT NULL CHECK (window_start >= 0),
  n INTEGER NOT NULL CHECK (n >= 0),
  PRIMARY KEY (host, channel, scope, window_start)
) WITHOUT ROWID, STRICT;

CREATE TABLE alert_dedup (
  host TEXT NOT NULL CHECK (length(host) BETWEEN 1 AND 64),
  event_hash TEXT NOT NULL CHECK (length(event_hash) = 32),
  expires_at INTEGER NOT NULL CHECK (expires_at >= 0),
  PRIMARY KEY (host, event_hash)
) WITHOUT ROWID, STRICT;

-- Collection coverage (#401, #402). One row per UTC day: 24 letters, one per UTC hour, written by the
-- hourly health step for the hour that just ended.
--   o  the Worker was collecting normally
--   k  the page-view kill switch was on for every site when sampled
--   p  the kill switch named some sites but not all (the row is account-wide and cannot say which)
--   q  the account-wide hourly view budget was reached (views were dropped)
--   -  no sample for that hour (the Worker did not run: an outage)
-- It holds no visitor data and no counts. Rows older than 400 days are deleted by the same step. The
-- health step also checks the table shape and degrades if it is wrong.
CREATE TABLE analytics_coverage (
  day TEXT NOT NULL PRIMARY KEY CHECK (day GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
  hours TEXT NOT NULL CHECK (length(hours) = 24 AND hours NOT GLOB '*[^okpq-]*')
) WITHOUT ROWID, STRICT;

-- Anonymous aggregate counts (#1085). Raw aggregate rows are restricted operational data; a report must
-- apply a minimum release threshold. `week` is the UTC Monday of the week (YYYY-MM-DD).
CREATE TABLE anonymous_weekly (
  site TEXT NOT NULL CHECK (length(site) BETWEEN 1 AND 20 AND site NOT GLOB '*[^a-z0-9-]*'),
  week TEXT NOT NULL CHECK (length(week) = 10),
  kind TEXT NOT NULL CHECK (kind IN ('view', 'click')),
  target_id TEXT NOT NULL,
  n INTEGER NOT NULL CHECK (n >= 0),
  PRIMARY KEY (site, week, kind, target_id)
) WITHOUT ROWID, STRICT;
CREATE INDEX anonymous_weekly_week ON anonymous_weekly (week, site, kind, target_id);

-- Admission state for the anonymous lane: never exported or reported. `site` holds a bucket label
-- (<site>~<hour>, and <site>~<hour>~<shard>), not a site id.
CREATE TABLE anonymous_ceiling (
  site TEXT NOT NULL,
  day TEXT NOT NULL CHECK (length(day) = 10),
  n INTEGER NOT NULL CHECK (n >= 0),
  PRIMARY KEY (site, day)
) WITHOUT ROWID, STRICT;
CREATE INDEX anonymous_ceiling_day ON anonymous_ceiling (day, site);

-- ---------------------------------------------------------------- 7. identity

-- Issue #772: the database states which database it is. The Worker (src/kit/separation.ts) reads the row
-- through each binding and refuses to touch leads unless LEADS_DB answers "leads" and DB answers
-- "analytics".
CREATE TABLE db_identity (
  role TEXT NOT NULL PRIMARY KEY CHECK (role IN ('analytics', 'leads'))
) WITHOUT ROWID, STRICT;
INSERT INTO db_identity (role) VALUES ('analytics');

-- ---------------------------------------------------------------- 8. legacy lead tables (kept empty)
-- An older release stored leads and kit events in this database (issue #772). The Worker no longer writes
-- them here; separation.ts proves they are empty before it serves any lead path, and
-- scripts/move-legacy-leads.py moves rows out of an old database. Stored columns are unchanged from the old chain.

CREATE TABLE leads (
  id TEXT NOT NULL PRIMARY KEY
    CHECK (length(id) = 32 AND id NOT GLOB '*[^0-9a-f]*'),
  email TEXT NOT NULL UNIQUE
    CHECK (
      length(email) BETWEEN 6 AND 254
      AND email = lower(email)
      AND email NOT GLOB '*[^a-z0-9@._+-]*'
      AND length(email) - length(replace(email, '@', '')) = 1
      AND instr(email, '@') BETWEEN 2 AND 65
      AND substr(email, instr(email, '@') + 1) GLOB '*.*'
      AND substr(email, instr(email, '@') + 1) NOT GLOB '*[^a-z0-9.-]*'
      -- No label over 63 characters. Split the mapping to fit SQLite 3.45's parser
      -- depth and fold eight x into one y to stay under D1's 50-byte pattern cap.
      AND replace(replace(replace(replace(replace(replace(replace(replace(replace(replace(replace(replace(replace(replace(replace(replace(replace(replace(replace(
        email_label_stage, 't', 'x'), 'u', 'x'), 'v', 'x'), 'w', 'x'), 'x', 'x'), 'y', 'x'),
        'z', 'x'), '0', 'x'), '1', 'x'), '2', 'x'), '3', 'x'), '4', 'x'), '5', 'x'),
        '6', 'x'), '7', 'x'), '8', 'x'), '9', 'x'), '-', 'x'),
        'xxxxxxxx', 'y') NOT GLOB '*yyyyyyyy*'
      AND email NOT GLOB '*..*'
      AND email NOT GLOB '.*' AND email NOT GLOB '*.@*'
      AND email NOT GLOB '*@.*' AND email NOT GLOB '*.'
      AND email NOT GLOB '*@-*' AND email NOT GLOB '*-.*' AND email NOT GLOB '*.-*' AND email NOT GLOB '*-'
      AND (email GLOB '*[a-z][a-z]' OR email GLOB '*.xn--*')
    ),
  created_ts INTEGER NOT NULL CHECK (created_ts >= 0),
  last_seen_ts INTEGER NOT NULL CHECK (last_seen_ts >= 0),
  verified_ts INTEGER CHECK (verified_ts IS NULL OR verified_ts >= 0),
  source TEXT NOT NULL CHECK (source IN ('gate', 'email')),
  country TEXT CHECK (country IS NULL OR (length(country) = 2 AND country NOT GLOB '*[^A-Z]*')),
  last_view_alert_ts INTEGER CHECK (last_view_alert_ts IS NULL OR last_view_alert_ts >= 0),
  last_view_event_ts INTEGER CHECK (last_view_event_ts IS NULL OR last_view_event_ts >= 0),
  last_cc_alert_ts INTEGER CHECK (last_cc_alert_ts IS NULL OR last_cc_alert_ts >= 0),
  session_floor_ts INTEGER CHECK (session_floor_ts IS NULL OR session_floor_ts >= 0),
  email_label_stage TEXT GENERATED ALWAYS AS (
    replace(replace(replace(replace(replace(replace(replace(replace(replace(replace(replace(replace(replace(replace(replace(replace(replace(replace(replace(
      substr(email, instr(email, '@') + 1), 'a', 'x'), 'b', 'x'), 'c', 'x'), 'd', 'x'), 'e', 'x'),
      'f', 'x'), 'g', 'x'), 'h', 'x'), 'i', 'x'), 'j', 'x'), 'k', 'x'), 'l', 'x'),
      'm', 'x'), 'n', 'x'), 'o', 'x'), 'p', 'x'), 'q', 'x'), 'r', 'x'), 's', 'x')
  ) VIRTUAL
) STRICT;
CREATE INDEX idx_leads_created_ts ON leads (created_ts);
CREATE INDEX idx_leads_verified_ts ON leads (verified_ts);

CREATE TABLE kit_events (
  id INTEGER PRIMARY KEY,
  ts INTEGER NOT NULL CHECK (ts >= 0 AND ts % 3600000 = 0),
  lead_id TEXT NOT NULL REFERENCES leads (id) ON DELETE CASCADE,
  kind TEXT NOT NULL CHECK (kind IN ('unlock', 'view', 'verify'))
) STRICT;
CREATE INDEX idx_kit_events_ts ON kit_events (ts);
CREATE INDEX idx_kit_events_lead ON kit_events (lead_id);

-- Heartbeats such as last_purge_ts: a short lowercase key and an integer.
CREATE TABLE kit_meta (
  key TEXT NOT NULL PRIMARY KEY CHECK (length(key) BETWEEN 1 AND 64 AND key NOT GLOB '*[^a-z0-9_]*'),
  value INTEGER NOT NULL
) WITHOUT ROWID, STRICT;

-- The unstored-session floor (kit_meta 'unstored_floor_ts', milliseconds) is a revocation time. kit_meta is
-- STRICT INTEGER but has no sign check, and the key is shared with other heartbeats, so a negative floor is
-- refused for that one key. These are the final bodies of the old migrations 0021 and 0022; the fresh table
-- has no negative floor to repair.
CREATE TRIGGER kit_meta_floor_insert BEFORE INSERT ON kit_meta
WHEN NEW.key = 'unstored_floor_ts' AND NEW.value < 0
BEGIN
  SELECT RAISE(ABORT, 'unstored_floor_ts must be >= 0');
END;

CREATE TRIGGER kit_meta_floor_update BEFORE UPDATE ON kit_meta
WHEN NEW.key = 'unstored_floor_ts' AND NEW.value < 0
BEGIN
  SELECT RAISE(ABORT, 'unstored_floor_ts must be >= 0');
END;
