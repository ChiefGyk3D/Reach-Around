-- SPDX-License-Identifier: Apache-2.0
-- Baseline for the PUBLIC snapshot database (issue #1219, docs/design/storage-architecture.md
-- sections 5.2 and 6). It holds only observations whose access is 'public'. The wall is the
-- binding, so this table has no `access` column and no `expires_on` column: a public row cannot
-- carry an expiry, and the owner-authorized rows live in a different database
-- (snapshots-owner-migrations). Every table is STRICT; composite keys are WITHOUT ROWID.
-- Not enabled by default: the owner creates the database (gate G6) and applies this folder.

CREATE TABLE db_identity (
  role TEXT NOT NULL PRIMARY KEY CHECK (role = 'snapshots_public')
) WITHOUT ROWID, STRICT;
INSERT INTO db_identity (role) VALUES ('snapshots_public');

CREATE TABLE series_kind (
  platform TEXT NOT NULL CHECK (length(platform) BETWEEN 1 AND 64 AND platform NOT GLOB '*[^a-z0-9._-]*'),
  account TEXT NOT NULL CHECK (length(account) BETWEEN 1 AND 64 AND account NOT GLOB '*[^a-z0-9._-]*'),
  metric TEXT NOT NULL CHECK (length(metric) BETWEEN 1 AND 64 AND metric NOT GLOB '*[^a-z0-9._-]*'),
  kind TEXT NOT NULL CHECK (kind IN ('snapshot', 'aggregate')),
  PRIMARY KEY (platform, account, metric)
) WITHOUT ROWID, STRICT;

CREATE TABLE observations (
  platform TEXT NOT NULL CHECK (length(platform) BETWEEN 1 AND 64 AND platform NOT GLOB '*[^a-z0-9._-]*'),
  account TEXT NOT NULL CHECK (length(account) BETWEEN 1 AND 64 AND account NOT GLOB '*[^a-z0-9._-]*'),
  metric TEXT NOT NULL CHECK (length(metric) BETWEEN 1 AND 64 AND metric NOT GLOB '*[^a-z0-9._-]*'),
  kind TEXT NOT NULL CHECK (kind IN ('snapshot', 'aggregate')),
  day TEXT NOT NULL CHECK (length(day) = 10),
  day_zone TEXT NOT NULL CHECK (length(day_zone) BETWEEN 1 AND 64),
  observed_at TEXT NOT NULL CHECK (length(observed_at) = 27),
  value REAL NOT NULL CHECK (value >= 0),
  source TEXT NOT NULL CHECK (source IN ('fetched', 'imported', 'typed')),
  coverage TEXT NOT NULL CHECK (coverage IN ('complete', 'partial')),
  coverage_note TEXT CHECK (coverage_note IS NULL OR length(coverage_note) <= 120),
  fetched_at TEXT NOT NULL CHECK (length(fetched_at) = 27),
  PRIMARY KEY (platform, account, metric, kind, day, source, observed_at)
) WITHOUT ROWID, STRICT;

CREATE TRIGGER observations_kind_guard
BEFORE INSERT ON observations
BEGIN
  SELECT RAISE(ABORT, 'kind_mismatch')
  WHERE NOT EXISTS (
    SELECT 1 FROM series_kind
    WHERE platform = NEW.platform AND account = NEW.account AND metric = NEW.metric AND kind = NEW.kind
  );
END;

-- The retention purge for platforms with a short API window (YouTube, 29 days) selects by
-- platform and fetch time.
CREATE INDEX observations_platform_fetched ON observations (platform, fetched_at);
CREATE INDEX observations_day ON observations (day DESC, platform, account, metric, observed_at DESC);

CREATE TABLE runs (
  platform TEXT NOT NULL CHECK (length(platform) BETWEEN 1 AND 64 AND platform NOT GLOB '*[^a-z0-9._-]*'),
  account TEXT NOT NULL CHECK (length(account) BETWEEN 1 AND 64 AND account NOT GLOB '*[^a-z0-9._-]*'),
  ts TEXT NOT NULL CHECK (length(ts) = 27),
  ok INTEGER NOT NULL CHECK (ok IN (0, 1)),
  reason TEXT CHECK (reason IS NULL OR length(reason) <= 200),
  partial INTEGER NOT NULL CHECK (partial IN (0, 1)),
  fetched_at TEXT NOT NULL CHECK (length(fetched_at) = 27),
  CHECK (partial = 0 OR ok = 1),
  PRIMARY KEY (platform, account, ts)
) WITHOUT ROWID, STRICT;

CREATE INDEX runs_platform_fetched ON runs (platform, fetched_at);

CREATE TABLE kv (
  key TEXT NOT NULL PRIMARY KEY CHECK (length(key) BETWEEN 1 AND 200),
  value TEXT NOT NULL
) WITHOUT ROWID, STRICT;

-- Manifest of raw files held in the private R2 bucket. The file is never stored here. The
-- object key is imports/public/<platform>/<sha256>; expires_on is the day the file and this row
-- are deleted (the hourly job, and the bucket lifecycle rule as a second layer).
CREATE TABLE import_files (
  sha256 TEXT NOT NULL CHECK (length(sha256) = 64 AND sha256 NOT GLOB '*[^0-9a-f]*'),
  platform TEXT NOT NULL CHECK (length(platform) BETWEEN 1 AND 64 AND platform NOT GLOB '*[^a-z0-9._-]*'),
  bytes INTEGER NOT NULL CHECK (bytes >= 0),
  rows_imported INTEGER NOT NULL CHECK (rows_imported >= 0),
  imported_at TEXT NOT NULL CHECK (length(imported_at) = 27),
  expires_on TEXT NOT NULL CHECK (length(expires_on) = 10),
  PRIMARY KEY (platform, sha256)
) WITHOUT ROWID, STRICT;

CREATE INDEX import_files_expires ON import_files (expires_on, platform, sha256);
CREATE INDEX import_files_platform_imported ON import_files (platform, imported_at, sha256);

-- Resume bounded R2 scans so a long prefix of retained objects cannot hide later orphans.
CREATE TABLE import_scan (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  cursor TEXT NOT NULL
) STRICT;
