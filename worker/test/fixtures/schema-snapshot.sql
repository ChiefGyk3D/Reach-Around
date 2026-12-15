-- index anonymous_ceiling_day (on anonymous_ceiling)
CREATE INDEX anonymous_ceiling_day ON anonymous_ceiling (day, site);

-- index anonymous_weekly_week (on anonymous_weekly)
CREATE INDEX anonymous_weekly_week ON anonymous_weekly (week, site, kind, target_id);

-- index idx_click_events_ts (on click_events)
CREATE INDEX idx_click_events_ts ON click_events (ts);

-- index idx_kit_events_lead (on kit_events)
CREATE INDEX idx_kit_events_lead ON kit_events (lead_id);

-- index idx_kit_events_ts (on kit_events)
CREATE INDEX idx_kit_events_ts ON kit_events (ts);

-- index idx_leads_created_ts (on leads)
CREATE INDEX idx_leads_created_ts ON leads (created_ts);

-- index idx_leads_verified_ts (on leads)
CREATE INDEX idx_leads_verified_ts ON leads (verified_ts);

-- index idx_view_events_site_ts (on view_events)
CREATE INDEX idx_view_events_site_ts ON view_events (site, ts);

-- index idx_view_events_ts (on view_events)
CREATE INDEX idx_view_events_ts ON view_events (ts);

-- table ae_cursor (on ae_cursor)
CREATE TABLE ae_cursor (
  slot TEXT PRIMARY KEY CHECK (slot = 'hour' OR (slot GLOB 'day/[a-z0-9]*' AND length(slot) <= 24 AND substr(slot, 5) NOT GLOB '*[^a-z0-9-]*')),
  ts INTEGER NOT NULL CHECK (ts % 3600000 = 0),
  last_cell TEXT NOT NULL,
  pending_from INTEGER CHECK (pending_from % 3600000 = 0),
  claimed_at INTEGER CHECK ((pending_from IS NULL) = (claimed_at IS NULL))
) WITHOUT ROWID, STRICT;

-- table alert_dedup (on alert_dedup)
CREATE TABLE alert_dedup (
  host TEXT NOT NULL CHECK (length(host) BETWEEN 1 AND 64),
  event_hash TEXT NOT NULL CHECK (length(event_hash) = 32),
  expires_at INTEGER NOT NULL CHECK (expires_at >= 0),
  PRIMARY KEY (host, event_hash)
) WITHOUT ROWID, STRICT;

-- table alert_quota (on alert_quota)
CREATE TABLE alert_quota (
  host TEXT NOT NULL CHECK (length(host) BETWEEN 1 AND 64),
  channel TEXT NOT NULL CHECK (length(channel) BETWEEN 1 AND 16),
  scope TEXT NOT NULL CHECK (scope IN ('minute', 'day')),
  window_start INTEGER NOT NULL CHECK (window_start >= 0),
  n INTEGER NOT NULL CHECK (n >= 0),
  PRIMARY KEY (host, channel, scope, window_start)
) WITHOUT ROWID, STRICT;

-- table analytics_coverage (on analytics_coverage)
CREATE TABLE analytics_coverage (
  day TEXT NOT NULL PRIMARY KEY CHECK (day GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
  hours TEXT NOT NULL CHECK (length(hours) = 24 AND hours NOT GLOB '*[^okpq-]*')
) WITHOUT ROWID, STRICT;

-- table anonymous_ceiling (on anonymous_ceiling)
CREATE TABLE anonymous_ceiling (
  site TEXT NOT NULL,
  day TEXT NOT NULL CHECK (length(day) = 10),
  n INTEGER NOT NULL CHECK (n >= 0),
  PRIMARY KEY (site, day)
) WITHOUT ROWID, STRICT;

-- table anonymous_weekly (on anonymous_weekly)
CREATE TABLE anonymous_weekly (
  site TEXT NOT NULL CHECK (length(site) BETWEEN 1 AND 20 AND site NOT GLOB '*[^a-z0-9-]*'),
  week TEXT NOT NULL CHECK (length(week) = 10),
  kind TEXT NOT NULL CHECK (kind IN ('view', 'click')),
  target_id TEXT NOT NULL,
  n INTEGER NOT NULL CHECK (n >= 0),
  PRIMARY KEY (site, week, kind, target_id)
) WITHOUT ROWID, STRICT;

-- table budget_use (on budget_use)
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

-- table click_budget (on click_budget)
CREATE TABLE click_budget (
  site TEXT NOT NULL CHECK (length(site) BETWEEN 1 AND 20 AND site NOT GLOB '*[^a-z0-9-]*'),
  day TEXT NOT NULL CHECK (length(day) = 10),
  hour INTEGER NOT NULL CHECK (hour BETWEEN 0 AND 23),
  clicks INTEGER NOT NULL CHECK (clicks >= 1),
  PRIMARY KEY (site, day, hour)
) WITHOUT ROWID, STRICT;

-- table click_budget_lh (on click_budget_lh)
CREATE TABLE click_budget_lh (
  site TEXT NOT NULL CHECK (length(site) BETWEEN 1 AND 20 AND site NOT GLOB '*[^a-z0-9-]*'),
  day TEXT NOT NULL CHECK (length(day) = 10),
  hour INTEGER NOT NULL CHECK (hour BETWEEN 0 AND 23),
  clicks INTEGER NOT NULL CHECK (clicks >= 1),
  PRIMARY KEY (site, day, hour)
) WITHOUT ROWID, STRICT;

-- table click_capacity (on click_capacity)
CREATE TABLE click_capacity (
  site TEXT NOT NULL CHECK (length(site) BETWEEN 1 AND 20 AND site NOT GLOB '*[^a-z0-9-]*'),
  day TEXT NOT NULL CHECK (length(day) = 10),
  marked_at INTEGER NOT NULL,
  first_hour INTEGER NOT NULL CHECK (first_hour BETWEEN 0 AND 23),
  folded INTEGER NOT NULL CHECK (folded >= 1),
  PRIMARY KEY (site, day)
) WITHOUT ROWID, STRICT;

-- table click_ceiling (on click_ceiling)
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

-- table click_country_daily (on click_country_daily)
CREATE TABLE click_country_daily (
  site TEXT NOT NULL CHECK (length(site) BETWEEN 1 AND 20 AND site NOT GLOB '*[^a-z0-9-]*'),
  day TEXT NOT NULL CHECK (length(day) = 10),
  link_id TEXT NOT NULL CHECK (length(link_id) BETWEEN 1 AND 40),
  country TEXT NOT NULL CHECK (length(country) = 2 AND country NOT GLOB '*[^A-Z]*'),
  clicks INTEGER NOT NULL CHECK (clicks >= 1),
  destination_kind TEXT NOT NULL DEFAULT 'link' CHECK (destination_kind IN ('link', 'social_icon')),
  PRIMARY KEY (site, day, link_id, destination_kind, country)
) WITHOUT ROWID, STRICT;

-- table click_country_monthly (on click_country_monthly)
CREATE TABLE click_country_monthly (
  site TEXT NOT NULL CHECK (length(site) BETWEEN 1 AND 20 AND site NOT GLOB '*[^a-z0-9-]*'),
  month TEXT NOT NULL CHECK (length(month) = 7),
  link_id TEXT NOT NULL CHECK (length(link_id) BETWEEN 1 AND 40),
  country TEXT NOT NULL CHECK (length(country) = 2 AND country NOT GLOB '*[^A-Z]*'),
  clicks INTEGER NOT NULL CHECK (clicks >= 1),
  destination_kind TEXT NOT NULL DEFAULT 'link' CHECK (destination_kind IN ('link', 'social_icon')),
  PRIMARY KEY (site, month, link_id, destination_kind, country)
) WITHOUT ROWID, STRICT;

-- table click_events (on click_events)
CREATE TABLE click_events (
  id INTEGER PRIMARY KEY,
  ts INTEGER NOT NULL,
  link_id TEXT NOT NULL,
  country TEXT,
  site TEXT NOT NULL DEFAULT 'links' CHECK (length(site) BETWEEN 1 AND 20 AND site GLOB '[a-z0-9]*' AND site NOT GLOB '*[^a-z0-9-]*'),
  src TEXT CHECK (src IS NULL OR (length(src) BETWEEN 1 AND 30 AND src NOT GLOB '*[^a-z0-9-]*' AND country IS NULL)),
  destination_kind TEXT NOT NULL DEFAULT 'link' CHECK (destination_kind IN ('link', 'social_icon'))
) STRICT;

-- table click_funnel_state (on click_funnel_state)
CREATE TABLE click_funnel_state (
  site TEXT NOT NULL PRIMARY KEY CHECK (length(site) BETWEEN 1 AND 20 AND site NOT GLOB '*[^a-z0-9-]*'),
  from_day TEXT NOT NULL CHECK (length(from_day) = 10)
) WITHOUT ROWID, STRICT;

-- table click_hop_daily (on click_hop_daily)
CREATE TABLE click_hop_daily (
  site TEXT NOT NULL CHECK (length(site) BETWEEN 1 AND 20 AND site NOT GLOB '*[^a-z0-9-]*'),
  day TEXT NOT NULL CHECK (length(day) = 10),
  link_id TEXT NOT NULL CHECK (length(link_id) BETWEEN 1 AND 40),
  destination_kind TEXT NOT NULL CHECK (destination_kind IN ('link', 'social_icon')),
  hop TEXT NOT NULL CHECK (length(hop) BETWEEN 1 AND 30 AND hop NOT GLOB '*[^a-z0-9-]*'),
  clicks INTEGER NOT NULL CHECK (clicks >= 1),
  PRIMARY KEY (site, day, link_id, destination_kind, hop)
) WITHOUT ROWID, STRICT;

-- table click_hop_monthly (on click_hop_monthly)
CREATE TABLE click_hop_monthly (
  site TEXT NOT NULL CHECK (length(site) BETWEEN 1 AND 20 AND site NOT GLOB '*[^a-z0-9-]*'),
  month TEXT NOT NULL CHECK (length(month) = 7),
  link_id TEXT NOT NULL CHECK (length(link_id) BETWEEN 1 AND 40),
  destination_kind TEXT NOT NULL CHECK (destination_kind IN ('link', 'social_icon')),
  hop TEXT NOT NULL CHECK (length(hop) BETWEEN 1 AND 30 AND hop NOT GLOB '*[^a-z0-9-]*'),
  clicks INTEGER NOT NULL CHECK (clicks >= 1),
  PRIMARY KEY (site, month, link_id, destination_kind, hop)
) WITHOUT ROWID, STRICT;

-- table click_landing_daily (on click_landing_daily)
CREATE TABLE click_landing_daily (
  site TEXT NOT NULL CHECK (length(site) BETWEEN 1 AND 20 AND site NOT GLOB '*[^a-z0-9-]*'),
  day TEXT NOT NULL CHECK (length(day) = 10),
  link_id TEXT NOT NULL CHECK (length(link_id) BETWEEN 1 AND 40),
  destination_kind TEXT NOT NULL CHECK (destination_kind IN ('link', 'social_icon')),
  landing TEXT NOT NULL CHECK (length(landing) BETWEEN 1 AND 30 AND landing NOT GLOB '*[^a-z0-9-]*'),
  clicks INTEGER NOT NULL CHECK (clicks >= 1),
  PRIMARY KEY (site, day, link_id, destination_kind, landing)
) WITHOUT ROWID, STRICT;

-- table click_landing_monthly (on click_landing_monthly)
CREATE TABLE click_landing_monthly (
  site TEXT NOT NULL CHECK (length(site) BETWEEN 1 AND 20 AND site NOT GLOB '*[^a-z0-9-]*'),
  month TEXT NOT NULL CHECK (length(month) = 7),
  link_id TEXT NOT NULL CHECK (length(link_id) BETWEEN 1 AND 40),
  destination_kind TEXT NOT NULL CHECK (destination_kind IN ('link', 'social_icon')),
  landing TEXT NOT NULL CHECK (length(landing) BETWEEN 1 AND 30 AND landing NOT GLOB '*[^a-z0-9-]*'),
  clicks INTEGER NOT NULL CHECK (clicks >= 1),
  PRIMARY KEY (site, month, link_id, destination_kind, landing)
) WITHOUT ROWID, STRICT;

-- table click_landing_state (on click_landing_state)
CREATE TABLE click_landing_state (
  site TEXT NOT NULL PRIMARY KEY CHECK (length(site) BETWEEN 1 AND 20 AND site NOT GLOB '*[^a-z0-9-]*'),
  from_day TEXT NOT NULL CHECK (length(from_day) = 10)
) WITHOUT ROWID, STRICT;

-- table click_month_log (on click_month_log)
CREATE TABLE click_month_log (
  site TEXT NOT NULL CHECK (length(site) BETWEEN 1 AND 20 AND site NOT GLOB '*[^a-z0-9-]*'),
  month TEXT NOT NULL CHECK (length(month) = 7),
  rolled_at INTEGER NOT NULL,
  exhausted_days INTEGER NOT NULL CHECK (exhausted_days >= 0),
  folded_clicks INTEGER NOT NULL CHECK (folded_clicks >= 0),
  PRIMARY KEY (site, month)
) WITHOUT ROWID, STRICT;

-- table click_seal (on click_seal)
CREATE TABLE click_seal (
  site TEXT NOT NULL CHECK (length(site) BETWEEN 1 AND 20 AND site NOT GLOB '*[^a-z0-9-]*'),
  day TEXT NOT NULL CHECK (length(day) = 10),
  sealed_at INTEGER NOT NULL,
  PRIMARY KEY (site, day)
) WITHOUT ROWID, STRICT;

-- table click_setup_flag (on click_setup_flag)
CREATE TABLE click_setup_flag (
  day TEXT NOT NULL PRIMARY KEY CHECK (length(day) = 10),
  n INTEGER NOT NULL CHECK (n >= 0)
) WITHOUT ROWID, STRICT;

-- table click_src_daily (on click_src_daily)
CREATE TABLE click_src_daily (
  site TEXT NOT NULL CHECK (length(site) BETWEEN 1 AND 20 AND site NOT GLOB '*[^a-z0-9-]*'),
  day TEXT NOT NULL CHECK (length(day) = 10),
  link_id TEXT NOT NULL CHECK (length(link_id) BETWEEN 1 AND 40),
  src TEXT NOT NULL CHECK (length(src) BETWEEN 1 AND 30 AND src NOT GLOB '*[^a-z0-9-]*'),
  clicks INTEGER NOT NULL CHECK (clicks >= 1),
  destination_kind TEXT NOT NULL DEFAULT 'link' CHECK (destination_kind IN ('link', 'social_icon')),
  PRIMARY KEY (site, day, link_id, destination_kind, src)
) WITHOUT ROWID, STRICT;

-- table click_src_monthly (on click_src_monthly)
CREATE TABLE click_src_monthly (
  site TEXT NOT NULL CHECK (length(site) BETWEEN 1 AND 20 AND site NOT GLOB '*[^a-z0-9-]*'),
  month TEXT NOT NULL CHECK (length(month) = 7),
  link_id TEXT NOT NULL CHECK (length(link_id) BETWEEN 1 AND 40),
  src TEXT NOT NULL CHECK (length(src) BETWEEN 1 AND 30 AND src NOT GLOB '*[^a-z0-9-]*'),
  clicks INTEGER NOT NULL CHECK (clicks >= 1),
  destination_kind TEXT NOT NULL DEFAULT 'link' CHECK (destination_kind IN ('link', 'social_icon')),
  PRIMARY KEY (site, month, link_id, destination_kind, src)
) WITHOUT ROWID, STRICT;

-- table db_identity (on db_identity)
CREATE TABLE db_identity (
  role TEXT NOT NULL PRIMARY KEY CHECK (role IN ('analytics', 'leads'))
) WITHOUT ROWID, STRICT;

-- table kit_events (on kit_events)
CREATE TABLE kit_events (
  id INTEGER PRIMARY KEY,
  ts INTEGER NOT NULL CHECK (ts >= 0 AND ts % 3600000 = 0),
  lead_id TEXT NOT NULL REFERENCES leads (id) ON DELETE CASCADE,
  kind TEXT NOT NULL CHECK (kind IN ('unlock', 'view', 'verify'))
) STRICT;

-- table kit_meta (on kit_meta)
CREATE TABLE kit_meta (
  key TEXT NOT NULL PRIMARY KEY CHECK (length(key) BETWEEN 1 AND 64 AND key NOT GLOB '*[^a-z0-9_]*'),
  value INTEGER NOT NULL
) WITHOUT ROWID, STRICT;

-- table leads (on leads)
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

-- table meta_count (on meta_count)
CREATE TABLE meta_count (
  key TEXT NOT NULL PRIMARY KEY CHECK (key IN ('rollup_overdue_rows', 'click_counter_err')),
  n INTEGER NOT NULL CHECK (n >= 0)
) WITHOUT ROWID, STRICT;

-- table mint_site_hour (on mint_site_hour)
CREATE TABLE mint_site_hour (
  site TEXT NOT NULL CHECK (length(site) BETWEEN 1 AND 20 AND site NOT GLOB '*[^a-z0-9-]*'),
  day TEXT NOT NULL CHECK (length(day) = 10),
  hour INTEGER NOT NULL CHECK (hour BETWEEN 0 AND 23),
  n INTEGER NOT NULL CHECK (n >= 0),
  PRIMARY KEY (day, site, hour)
) WITHOUT ROWID, STRICT;

-- table token_claim (on token_claim)
CREATE TABLE token_claim (
  day TEXT NOT NULL CHECK (length(day) = 10 AND day GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
  kind TEXT NOT NULL CHECK (kind IN ('jt', 'pw', 'ts')),
  id TEXT NOT NULL CHECK (length(id) = 40 AND id NOT GLOB '*[^0-9a-f]*'),
  PRIMARY KEY (day, kind, id)
) WITHOUT ROWID, STRICT;

-- table view_budget (on view_budget)
CREATE TABLE view_budget (
  site TEXT NOT NULL CHECK (length(site) BETWEEN 1 AND 20 AND site NOT GLOB '*[^a-z0-9-]*'),
  day TEXT NOT NULL CHECK (length(day) = 10),
  hour INTEGER NOT NULL CHECK (hour BETWEEN 0 AND 23),
  cls TEXT NOT NULL CHECK (cls IN ('pv', 'pvbot', 'pvv', 'pvvbot')),
  n INTEGER NOT NULL CHECK (n >= 0),
  PRIMARY KEY (day, hour, site, cls)
) WITHOUT ROWID, STRICT;

-- table view_budget_all (on view_budget_all)
CREATE TABLE view_budget_all (
  day TEXT NOT NULL CHECK (length(day) = 10),
  hour INTEGER NOT NULL CHECK (hour BETWEEN 0 AND 23),
  cls TEXT NOT NULL CHECK (cls IN ('pv', 'pvbot', 'pvv', 'pvvbot')),
  n INTEGER NOT NULL CHECK (n >= 0),
  PRIMARY KEY (day, hour, cls)
) WITHOUT ROWID, STRICT;

-- table view_cap (on view_cap)
CREATE TABLE view_cap (
  site TEXT NOT NULL CHECK (length(site) BETWEEN 1 AND 20 AND site NOT GLOB '*[^a-z0-9-]*'),
  day TEXT NOT NULL CHECK (length(day) = 10),
  hour INTEGER NOT NULL CHECK (hour BETWEEN 0 AND 23),
  cap TEXT NOT NULL CHECK (length(cap) BETWEEN 1 AND 40 AND cap NOT GLOB '*[^0-9a-fv]*'),
  n INTEGER NOT NULL CHECK (n >= 0),
  PRIMARY KEY (day, hour, site, cap)
) WITHOUT ROWID, STRICT;

-- table view_cap_all (on view_cap_all)
CREATE TABLE view_cap_all (
  day TEXT NOT NULL CHECK (length(day) = 10),
  hour INTEGER NOT NULL CHECK (hour BETWEEN 0 AND 23),
  cap TEXT NOT NULL CHECK (length(cap) BETWEEN 1 AND 40 AND cap NOT GLOB '*[^0-9a-fv]*'),
  n INTEGER NOT NULL CHECK (n >= 0),
  PRIMARY KEY (day, hour, cap)
) WITHOUT ROWID, STRICT;

-- table view_city_daily (on view_city_daily)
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

-- table view_daily (on view_daily)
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

-- table view_dim_daily (on view_dim_daily)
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

-- table view_events (on view_events)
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

-- table view_geo_daily (on view_geo_daily)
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

-- table view_hour_daily (on view_hour_daily)
CREATE TABLE view_hour_daily (
  site TEXT NOT NULL CHECK (length(site) BETWEEN 1 AND 20 AND site NOT GLOB '*[^a-z0-9-]*'),
  day TEXT NOT NULL CHECK (length(day) = 10),
  hour INTEGER NOT NULL CHECK (hour BETWEEN 0 AND 23),
  bot_class TEXT NOT NULL CHECK (bot_class IN ('h', 'v', 'a', 's')),
  views INTEGER NOT NULL CHECK (views >= 0),
  clicks INTEGER NOT NULL CHECK (clicks >= 0 AND (views > 0 OR clicks > 0)),
  PRIMARY KEY (site, day, hour, bot_class)
) WITHOUT ROWID, STRICT;

-- table view_lane (on view_lane)
CREATE TABLE view_lane (
  site TEXT NOT NULL CHECK (length(site) BETWEEN 1 AND 20 AND site NOT GLOB '*[^a-z0-9-]*'),
  day TEXT NOT NULL CHECK (length(day) = 10),
  lane TEXT NOT NULL CHECK (lane IN ('u', 'v')),
  n INTEGER NOT NULL CHECK (n >= 0),
  PRIMARY KEY (day, site, lane)
) WITHOUT ROWID, STRICT;

-- table view_meta (on view_meta)
CREATE TABLE view_meta (
  key TEXT NOT NULL PRIMARY KEY,
  value TEXT NOT NULL
) WITHOUT ROWID, STRICT;

-- table view_rollup_log (on view_rollup_log)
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

-- table visitor_seen (on visitor_seen)
CREATE TABLE visitor_seen (
  day TEXT NOT NULL,
  h TEXT NOT NULL,
  PRIMARY KEY (day, h)
) WITHOUT ROWID, STRICT;

-- trigger kit_meta_floor_insert (on kit_meta)
CREATE TRIGGER kit_meta_floor_insert BEFORE INSERT ON kit_meta
WHEN NEW.key = 'unstored_floor_ts' AND NEW.value < 0
BEGIN
  SELECT RAISE(ABORT, 'unstored_floor_ts must be >= 0');
END;

-- trigger kit_meta_floor_update (on kit_meta)
CREATE TRIGGER kit_meta_floor_update BEFORE UPDATE ON kit_meta
WHEN NEW.key = 'unstored_floor_ts' AND NEW.value < 0
BEGIN
  SELECT RAISE(ABORT, 'unstored_floor_ts must be >= 0');
END;
