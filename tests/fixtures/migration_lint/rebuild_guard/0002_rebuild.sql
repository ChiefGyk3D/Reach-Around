-- rebuild: view_daily   reason: add dimension   rows expected: same
PRAGMA defer_foreign_keys = true;
CREATE TABLE view_daily_new (
  site TEXT NOT NULL,
  day TEXT NOT NULL,
  page TEXT NOT NULL,
  n INTEGER NOT NULL CHECK (n >= 0),
  PRIMARY KEY (site, day, page)
) WITHOUT ROWID, STRICT;
INSERT INTO view_daily_new (site, day, page, n) SELECT site, day, page, n FROM view_daily;
DROP TABLE view_daily;
ALTER TABLE view_daily_new RENAME TO view_daily;
