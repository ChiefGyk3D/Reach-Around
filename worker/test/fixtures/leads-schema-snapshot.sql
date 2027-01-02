-- index idx_kit_events_lead (on kit_events)
CREATE INDEX idx_kit_events_lead ON kit_events (lead_id);

-- index idx_kit_events_ts (on kit_events)
CREATE INDEX idx_kit_events_ts ON kit_events (ts);

-- index idx_leads_created_ts (on leads)
CREATE INDEX idx_leads_created_ts ON leads (created_ts);

-- index idx_leads_verified_ts (on leads)
CREATE INDEX idx_leads_verified_ts ON leads (verified_ts);

-- index idx_quote_requests_created_ts (on quote_requests)
CREATE INDEX idx_quote_requests_created_ts ON quote_requests (created_ts);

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
      AND replace(replace(replace(replace(replace(replace(replace(replace(replace(replace(replace(replace(replace(replace(replace(replace(replace(replace(replace(replace(replace(replace(replace(replace(replace(replace(replace(replace(replace(replace(replace(replace(replace(replace(replace(replace(replace(replace(substr(email, instr(email, '@') + 1), 'a', 'x'), 'b', 'x'), 'c', 'x'), 'd', 'x'), 'e', 'x'), 'f', 'x'), 'g', 'x'), 'h', 'x'), 'i', 'x'), 'j', 'x'), 'k', 'x'), 'l', 'x'), 'm', 'x'), 'n', 'x'), 'o', 'x'), 'p', 'x'), 'q', 'x'), 'r', 'x'), 's', 'x'), 't', 'x'), 'u', 'x'), 'v', 'x'), 'w', 'x'), 'x', 'x'), 'y', 'x'), 'z', 'x'), '0', 'x'), '1', 'x'), '2', 'x'), '3', 'x'), '4', 'x'), '5', 'x'), '6', 'x'), '7', 'x'), '8', 'x'), '9', 'x'), '-', 'x'), 'xxxxxxxx', 'y') NOT GLOB '*yyyyyyyy*'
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
  session_floor_ts INTEGER CHECK (session_floor_ts IS NULL OR session_floor_ts >= 0)
) WITHOUT ROWID, STRICT;

-- table quote_requests (on quote_requests)
CREATE TABLE quote_requests (
  ref TEXT NOT NULL PRIMARY KEY
    CHECK (length(ref) = 16 AND ref NOT GLOB '*[^0-9A-Z]*'),
  created_ts INTEGER NOT NULL CHECK (created_ts >= 0),
  currency TEXT NOT NULL CHECK (length(currency) = 3 AND currency NOT GLOB '*[^A-Z]*'),
  selection_json TEXT NOT NULL CHECK (length(selection_json) BETWEEN 2 AND 8192),
  line_count INTEGER NOT NULL CHECK (line_count >= 1 AND line_count <= 64),
  total_low_cents INTEGER NOT NULL CHECK (total_low_cents >= 0),
  total_high_cents INTEGER NOT NULL CHECK (total_high_cents >= total_low_cents),
  name TEXT NOT NULL CHECK (length(name) BETWEEN 1 AND 80),
  email TEXT CHECK (
    email IS NULL OR (
      length(email) BETWEEN 6 AND 254
      AND email = lower(email)
      AND email NOT GLOB '*[^a-z0-9@._+-]*'
    )
  ),
  brand TEXT NOT NULL CHECK (length(brand) <= 80),
  budget TEXT NOT NULL CHECK (length(budget) <= 40),
  notes TEXT NOT NULL CHECK (length(notes) <= 800),
  table_as_of TEXT NOT NULL CHECK (length(table_as_of) = 10)
) WITHOUT ROWID, STRICT;
