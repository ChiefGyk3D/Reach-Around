-- SPDX-License-Identifier: Apache-2.0
-- Part of #1085.
CREATE TABLE IF NOT EXISTS anonymous_weekly (
  site TEXT NOT NULL,
  week TEXT NOT NULL CHECK (length(week) = 10),
  kind TEXT NOT NULL CHECK (kind IN ('view', 'click')),
  target_id TEXT NOT NULL,
  count INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (site, week, kind, target_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS anonymous_weekly_week ON anonymous_weekly (week, site, kind, target_id);
CREATE TABLE IF NOT EXISTS anonymous_ceiling (
  site TEXT NOT NULL,
  day TEXT NOT NULL CHECK (length(day) = 10),
  count INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (site, day)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS anonymous_ceiling_day ON anonymous_ceiling (day, site);
