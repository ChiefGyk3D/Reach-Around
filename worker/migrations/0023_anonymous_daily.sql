-- SPDX-License-Identifier: Apache-2.0
-- Part of #1085.
CREATE TABLE IF NOT EXISTS anonymous_daily (
  site TEXT NOT NULL,
  day TEXT NOT NULL CHECK (length(day) = 10),
  kind TEXT NOT NULL CHECK (kind IN ('view', 'click')),
  target_id TEXT NOT NULL,
  count INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (site, day, kind, target_id)
) WITHOUT ROWID;
