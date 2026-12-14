# SPDX-License-Identifier: Apache-2.0
"""docs/design/baseline-reset-2026-12.md maps the old schema to the baseline (#1213).

The doc is the record of what the Worker baseline replaced. This guard keeps it
honest: each mapping row names a real column of
`worker/migrations/0001_baseline.sql` (or says "removed"), every old table named
in section 6 has rows, and every baseline table is a mapping target or listed as
new. The negative cases prove the check bites.
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOC = (ROOT / "docs" / "design" / "baseline-reset-2026-12.md").read_text(
    encoding="utf-8"
)
BASELINE = (ROOT / "worker" / "migrations" / "0001_baseline.sql").read_text(
    encoding="utf-8"
)
_ROW = re.compile(
    r"^\| `([a-z_0-9]+)\.([a-z_0-9]+)` \| (.+?) \| (.*?) \|$", re.MULTILINE
)
_REF = re.compile(r"`([a-z_0-9]+)\.([a-z_0-9]+)`")


def baseline_columns() -> dict[str, set[str]]:
    db = sqlite3.connect(":memory:")
    db.executescript(BASELINE)
    tables = [
        r[0]
        for r in db.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        )
    ]
    return {t: {r[1] for r in db.execute(f"PRAGMA table_info({t})")} for t in tables}


def section(text: str, start: str, end: str) -> str:
    a = text.index(start)
    return text[a : text.index(end, a)]


def problems(text: str) -> list[str]:
    cols = baseline_columns()
    out: list[str] = []
    mapping = section(text, "## 5. Column mapping", "## 6. Tables")
    rows = _ROW.findall(mapping)
    if len(rows) < 150:
        out.append(f"only {len(rows)} mapping rows were collected")
    targets: set[str] = set()
    old_tables: set[str] = set()
    for table, column, target, _note in rows:
        old_tables.add(table)
        if target.strip() == "removed":
            continue
        refs = _REF.findall(target)
        if not refs:
            out.append(f"{table}.{column}: target is neither a column nor 'removed'")
        for t, c in refs:
            targets.add(t)
            if c not in cols.get(t, set()):
                out.append(f"{table}.{column}: {t}.{c} is not in the baseline")
    sec6 = section(text, "## 6. Tables", "## 7. Constraint")
    kept = sec6[sec6.index("Old tables kept") : sec6.index("New tables")]
    named_old = set(re.findall(r"`([a-z_0-9]+)`", kept)) | {"counters"}
    for t in sorted(named_old - old_tables):
        out.append(f"old table {t} has no mapping rows")
    for t in sorted(old_tables - named_old):
        out.append(f"mapping row for {t}, not named as an old table in section 6")
    new_part = sec6[sec6.index("New tables") : sec6.index("Indexes")]
    new_named = set(re.findall(r"`([a-z_0-9]+)`", new_part))
    for t in sorted(set(cols) - targets - new_named):
        out.append(f"baseline table {t} is not a mapping target nor listed as new")
    for t in sorted(new_named - set(cols)):
        out.append(f"listed as new but not in the baseline: {t}")
    return out


def test_every_mapping_row_names_a_real_baseline_column() -> None:
    assert problems(DOC) == []


def test_the_old_chain_had_35_tables() -> None:
    mapping = section(DOC, "## 5. Column mapping", "## 6. Tables")
    assert len({r[0] for r in _ROW.findall(mapping)}) == 35


def test_the_check_bites_on_a_missing_column() -> None:
    bad = DOC.replace(
        "| `alert_quota.count` | `alert_quota.n` |",
        "| `alert_quota.count` | `alert_quota.nn` |",
    )
    assert bad != DOC
    assert any("alert_quota.nn" in p for p in problems(bad))


def test_the_check_bites_on_a_dropped_old_table() -> None:
    mapping_start = DOC.index("## 5. Column mapping")
    rows = [
        m for m in re.finditer(r"^\| `click_seal\.[a-z_]+` .*\n", DOC, re.MULTILINE)
    ]
    assert rows and rows[0].start() > mapping_start
    bad = DOC
    for m in reversed(rows):
        bad = bad[: m.start()] + bad[m.end() :]
    assert any("click_seal" in p for p in problems(bad))


def test_the_check_bites_on_a_new_table_the_baseline_does_not_have() -> None:
    bad = DOC.replace(
        "`click_setup_flag`, `meta_count`",
        "`click_setup_flag`, `ghost_table`, `meta_count`",
    )
    assert bad != DOC
    assert any("ghost_table" in p for p in problems(bad))


def test_the_check_bites_on_a_baseline_table_nothing_maps_to() -> None:
    # drop every view_lane mention from the mapping targets and the new list
    head, rest = DOC.split("## 6. Tables", 1)
    head = re.sub(r"`view_lane\.[a-z]+`(, )?", "", head)
    rest = rest.replace("`view_lane`,", "")
    bad = head + "## 6. Tables" + rest
    assert bad != DOC
    assert any("view_lane" in p for p in problems(bad))
