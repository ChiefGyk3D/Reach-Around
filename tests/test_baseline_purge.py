# SPDX-License-Identifier: Apache-2.0
"""Bounded counter purges must seek to old rows even when none are due (#1213)."""

import re
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

WORKER = Path(__file__).resolve().parents[1] / "worker"
BASELINE = WORKER / "migrations/0001_baseline.sql"
DAY = "2026-12-12"


def counter_deletes() -> dict[str, str]:
    """Expand the worker's actual purge template and read its hourly deletes."""
    limits = (WORKER / "src/kit/limits.ts").read_text()
    counters = limits.split("export const COUNTER_PURGE = [")[1].split("] as const")[0]
    template = limits.split("COUNTER_PURGE.map")[1].split("`")[1]
    deletes = {}
    for table, pk, age in re.findall(
        r'table: "([^"]+)", pk: "([^"]+)", age: "([^"]+)"', counters
    ):
        deletes[table] = (
            template.replace("${t.table}", table)
            .replace("${t.pk}", pk)
            .replace("${t.age}", age)
        )
    retention = (WORKER / "src/viewretention.ts").read_text()
    for sql in re.findall(r'"(DELETE FROM view_(?:budget|cap)[^"]+)"', retention):
        deletes[sql.split()[2]] = sql
    return deletes


@pytest.mark.parametrize(
    "table",
    [
        "budget_use",
        "token_claim",
        "mint_site_hour",
        "view_lane",
        "click_ceiling",
        "click_setup_flag",
        "view_budget",
        "view_budget_all",
        "view_cap",
        "view_cap_all",
    ],
)
def test_counter_purge_seeks_by_age(table: str) -> None:
    sql = counter_deletes()[table]
    hourly = table.startswith(("view_budget", "view_cap"))
    args = (DAY, 12, 500) if hourly else (DAY, 500)
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(BASELINE.read_text())
        plan = [row[3] for row in db.execute("EXPLAIN QUERY PLAN " + sql, args)]

    # The outer DELETE also searches by key. Require the inner range search.
    age = "(day,hour)" if hourly else "period" if table == "budget_use" else "day"
    assert not any(step.startswith("SCAN ") for step in plan), plan
    seek = f"SEARCH {table} USING PRIMARY KEY ({age}<"
    assert any(step.startswith(seek) for step in plan), plan


def test_budget_purge_keeps_the_cutoff_day_and_all_its_hours() -> None:
    periods = ["2026-12-11", "2026-12-11T23", DAY, DAY + "T00", DAY + "T23"]
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(BASELINE.read_text())
        db.executemany(
            "INSERT INTO budget_use (key, period, n) VALUES ('gate', ?, 1)",
            [(p,) for p in periods],
        )
        db.execute(counter_deletes()["budget_use"], (DAY, 500))
        rows = db.execute("SELECT period FROM budget_use ORDER BY period")
        assert [p for (p,) in rows] == periods[2:]
