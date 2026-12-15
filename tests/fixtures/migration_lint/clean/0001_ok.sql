-- Fixture: conforms to every rule (docs/design/schema-conventions.md).
CREATE TABLE view_daily (
  site TEXT NOT NULL,
  day TEXT NOT NULL,
  page TEXT NOT NULL,
  n INTEGER NOT NULL CHECK (n >= 0),
  uniques INTEGER NOT NULL CHECK (uniques >= 0),
  PRIMARY KEY (site, day, page)
) WITHOUT ROWID, STRICT;
CREATE TABLE note (
  id INTEGER PRIMARY KEY,
  body TEXT NOT NULL
) STRICT;
-- The explicit week shape (#1213): the UTC Monday of the week.
CREATE TABLE view_weekly (
  site TEXT NOT NULL,
  week TEXT NOT NULL,
  n INTEGER NOT NULL CHECK (n >= 0),
  PRIMARY KEY (site, week)
) WITHOUT ROWID, STRICT;
