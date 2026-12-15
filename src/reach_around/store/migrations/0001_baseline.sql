-- Baseline for the snapshot store (issue #1214, storage redesign #753).
-- Schema conventions: docs/design/schema-conventions.md. Old to new mapping:
-- docs/design/baseline-reset-2026-12-leads-store.md.
--
-- Never edit this file once released. ONE-TIME RESET: the owner approved replacing the
-- former 0001_core.sql and 0002_click_daily_integer.sql with this file on 2026-12-14
-- (issue #753), because no release ever shipped them and no production data exists
-- (ADR 0008). A local store file made by the old chain is refused by the checksum
-- check; delete it and run `reach-around store migrate` again.
--
-- Changes against the old chain: every table STRICT; composite and text primary keys are
-- WITHOUT ROWID; observations.day_tz is stored as day_zone (the zone `day` was computed
-- in; the schema lint refuses the name day_tz); the four click pull tables (click_daily,
-- click_cursor, click_batches, click_dead_letters) are gone because the store no longer
-- pulls raw click events (storage-architecture section 5.3).
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    checksum TEXT NOT NULL,
    applied_at TEXT NOT NULL
) STRICT;
CREATE TABLE observations (
    platform TEXT NOT NULL,
    account TEXT NOT NULL,
    metric TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('snapshot', 'aggregate')),
    day TEXT NOT NULL,
    day_zone TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    value REAL NOT NULL CHECK (value >= 0),
    source TEXT NOT NULL CHECK (source IN ('fetched', 'imported', 'typed')),
    access TEXT NOT NULL CHECK (access IN ('public', 'owner_authorized')),
    expires_at TEXT,
    coverage TEXT NOT NULL CHECK (coverage IN ('complete', 'partial')),
    coverage_note TEXT,
    fetched_at TEXT NOT NULL,
    CHECK (access = 'owner_authorized' OR expires_at IS NULL),
    PRIMARY KEY (platform, account, metric, kind, day, source, observed_at)
) WITHOUT ROWID, STRICT;
CREATE INDEX observations_expires_at ON observations (expires_at);
CREATE INDEX observations_series ON observations (platform, account, metric, day);
CREATE TABLE runs (
    platform TEXT NOT NULL,
    account TEXT NOT NULL,
    ts TEXT NOT NULL,
    ok INTEGER NOT NULL CHECK (ok IN (0, 1)),
    reason TEXT,
    partial INTEGER NOT NULL DEFAULT 0 CHECK (partial IN (0, 1)),
    PRIMARY KEY (platform, account, ts)
) WITHOUT ROWID, STRICT;
CREATE TABLE kv (
    key TEXT NOT NULL PRIMARY KEY,
    value TEXT NOT NULL
) WITHOUT ROWID, STRICT;
