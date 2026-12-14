# SPDX-License-Identifier: Apache-2.0
"""The analytics baseline retains the legacy leads table (#1213)."""

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

BASELINE = Path(__file__).resolve().parents[1] / "worker/migrations/0001_baseline.sql"


@pytest.mark.parametrize("label", ["a" * 63, "a9-" * 20 + "xyz"])
def test_lead_domain_label_length(label: str) -> None:
    insert = (
        "INSERT INTO leads (id, email, created_ts, last_seen_ts, source) "
        "VALUES (?, ?, 1, 1, 'gate')"
    )
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(BASELINE.read_text())
        db.execute(insert, ("a" * 32, f"a@sub.{label}.com"))
        with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
            db.execute(insert, ("b" * 32, f"a@sub.{label}a.com"))
