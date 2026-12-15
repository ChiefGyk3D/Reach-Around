-- SPDX-License-Identifier: Apache-2.0
-- One hourly cursor and a daily cursor per site. Everything before ts, and every key through
-- last_cell at ts, has been claimed. An interrupted send leaves pending_from.
CREATE TABLE ae_cursor (
  slot TEXT PRIMARY KEY CHECK (slot = 'hour' OR (slot GLOB 'day/[a-z0-9]*' AND length(slot) <= 24 AND substr(slot, 5) NOT GLOB '*[^a-z0-9-]*')),
  ts INTEGER NOT NULL CHECK (ts % 3600000 = 0),
  last_cell TEXT NOT NULL,
  pending_from INTEGER CHECK (pending_from % 3600000 = 0),
  claimed_at INTEGER CHECK ((pending_from IS NULL) = (claimed_at IS NULL))
) WITHOUT ROWID, STRICT;
