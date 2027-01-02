-- SPDX-License-Identifier: Apache-2.0
-- Sponsor quote requests (issue #642). Lives in LEADS_DB alongside leads so
-- visitor contact details stay separated from the analytics database.
-- Retained for QUOTE_RETENTION_DAYS (default 30, maximum 90) from created_ts,
-- or deleted earlier when the owner pulls them into the local pipeline.
-- Deliberately holds no IP address, user agent, cookie, or device identifier.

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
CREATE INDEX idx_quote_requests_created_ts ON quote_requests (created_ts);
