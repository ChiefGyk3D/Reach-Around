# SPDX-License-Identifier: Apache-2.0
"""The baseline carries the kit_meta floor guard triggers with exact bodies (#877).

The old migrations 0021 and 0022 created the two triggers (0022 dropped and
recreated them with exact bodies, because 0021 used IF NOT EXISTS and kept a
same-named weak trigger). The baseline (#1213) replaced the chain and holds the
final bodies once, so this test pins them against the dump allowlist and proves
the bodies refuse a negative floor. The repair statements of 0021/0022 are gone:
a fresh table has no negative floor to repair
(docs/design/baseline-reset-2026-12.md).
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
BASELINE = (ROOT / "worker" / "migrations" / "0001_baseline.sql").read_text()
SCHEMA_JSON = (ROOT / "scripts" / "dump-schema.json").read_text()
NAMES = ("kit_meta_floor_insert", "kit_meta_floor_update")


def baseline_db() -> sqlite3.Connection:
    db = sqlite3.connect(":memory:")
    db.executescript(BASELINE)
    return db


def bodies(db: sqlite3.Connection) -> dict[str, str]:
    rows = db.execute(
        "SELECT name, sql FROM sqlite_master "
        "WHERE type = 'trigger' AND name LIKE 'kit_meta_floor_%'"
    ).fetchall()
    return {n: " ".join(s.split()) for n, s in rows}


def intended() -> dict[str, str]:
    out = {}
    for name in NAMES:
        m = re.search(rf'"{name}": "(CREATE TRIGGER {name}[^"]*)"', SCHEMA_JSON)
        assert m, name
        out[name] = m.group(1)
    return out


def test_the_baseline_triggers_equal_the_dump_allowlist() -> None:
    assert bodies(baseline_db()) == intended()


def test_a_negative_floor_is_refused_on_insert_and_update() -> None:
    db = baseline_db()
    with pytest.raises(sqlite3.DatabaseError):
        db.execute("INSERT INTO kit_meta VALUES ('unstored_floor_ts', -1)")
    db.execute("INSERT INTO kit_meta VALUES ('unstored_floor_ts', 5)")
    with pytest.raises(sqlite3.DatabaseError):
        db.execute("UPDATE kit_meta SET value = -1 WHERE key = 'unstored_floor_ts'")


def test_other_keys_are_not_guarded() -> None:
    db = baseline_db()
    db.execute("INSERT INTO kit_meta VALUES ('last_purge_ts', -9)")
    row = db.execute("SELECT value FROM kit_meta WHERE key = 'last_purge_ts'")
    assert row.fetchone() == (-9,)


def test_the_guard_bites_a_weak_trigger_is_detected() -> None:
    db = baseline_db()
    for name in NAMES:
        db.execute(f"DROP TRIGGER {name}")
        event = "INSERT" if name.endswith("insert") else "UPDATE"
        db.execute(
            f"CREATE TRIGGER {name} BEFORE {event} ON kit_meta "
            "WHEN 0 BEGIN SELECT 1; END"
        )
    assert bodies(db) != intended()
    # the weak guard allows a negative floor
    db.execute("INSERT INTO kit_meta VALUES ('unstored_floor_ts', -1)")


def test_no_if_not_exists_guard_in_the_baseline_triggers() -> None:
    # 0021's defect: IF NOT EXISTS keeps a same-named trigger with a different body.
    for name in NAMES:
        assert f"CREATE TRIGGER {name}" in BASELINE
        assert f"CREATE TRIGGER IF NOT EXISTS {name}" not in BASELINE
