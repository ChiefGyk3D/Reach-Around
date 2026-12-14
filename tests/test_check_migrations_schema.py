# SPDX-License-Identifier: Apache-2.0
"""Schema conventions lint (#1211): a negative fixture per rule, proven to bite."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures" / "migration_lint"
SCRIPT = ROOT / ".github" / "scripts" / "check-migrations.py"

_spec = importlib.util.spec_from_file_location("check_migrations", SCRIPT)
assert _spec is not None and _spec.loader is not None
lint = importlib.util.module_from_spec(_spec)
sys.modules["check_migrations"] = lint
_spec.loader.exec_module(lint)

# fixture directory -> the rule that must refuse it (and only that rule).
NEGATIVE = {
    "strict": "strict",
    "without_rowid": "without-rowid",
    "count_name": "count-name",
    "count_shape": "count-shape",
    "key_shape": "key-shape",
    "day_tz": "no-day-tz",
    "rebuild_guard": "rebuild-pattern",
    "rebuild_header": "rebuild-pattern",
    "numbering_gap": "numbering",
    "numbering_reuse": "numbering",
}


def _found(name: str) -> list[str]:
    found: list[str] = lint.schema_problems(FIXTURES / name, allow_through=-1)
    return found


def test_every_rule_has_a_negative_fixture() -> None:
    assert set(NEGATIVE.values()) == set(lint.RULES) | set(lint.DIR_RULES)
    on_disk = {p.name for p in FIXTURES.iterdir() if p.is_dir()}
    assert on_disk == set(NEGATIVE) | {"clean"}


def test_clean_fixture_passes() -> None:
    assert _found("clean") == []


@pytest.mark.parametrize("name", sorted(NEGATIVE))
def test_negative_fixture_is_refused_by_its_rule(name: str) -> None:
    found = _found(name)
    assert found, f"{name} was not refused"
    assert all(f"[{NEGATIVE[name]}]" in line for line in found), found


@pytest.mark.parametrize("name", sorted(NEGATIVE))
def test_removing_the_rule_lets_the_fixture_through(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    rule = NEGATIVE[name]
    if rule in lint.RULES:
        monkeypatch.setitem(lint.RULES, rule, lambda ctx: [])
    else:
        monkeypatch.setitem(lint.DIR_RULES, rule, lambda directory, files, start: [])
    assert _found(name) == []


@pytest.mark.parametrize(
    ("table", "key"),
    [
        ("view_budget", "site, day, hour, cls"),
        ("view_budget", "day, site, hour, cls"),
        ("other_rollup", "day, hour, site, cls"),
    ],
)
def test_age_first_keys_are_required_only_for_counters(
    tmp_path: Path, table: str, key: str
) -> None:
    (tmp_path / "0001_test.sql").write_text(
        f"CREATE TABLE {table} (site TEXT, day TEXT, hour INTEGER, cls TEXT, "
        f"PRIMARY KEY ({key})) WITHOUT ROWID, STRICT;"
    )
    found = lint.schema_problems(tmp_path, allow_through=-1)
    assert len(found) == 1 and "[key-shape]" in found[0]


def test_the_worker_baseline_has_no_allowlist_left() -> None:
    # #1213: nothing in worker/migrations is exempt, so the baseline is fully linted.
    assert lint.SCHEMA_ALLOWLIST["worker/migrations"] == -1
    assert lint.schema_problems(ROOT / "worker" / "migrations") == []


def test_current_chain_is_clean_under_the_allowlist() -> None:
    for relative in lint.SCHEMA_ALLOWLIST:
        directory = ROOT / relative
        assert directory.is_dir(), relative
        assert lint.schema_problems(directory) == [], relative


def test_a_new_file_past_the_allowlist_is_checked(tmp_path: Path) -> None:
    # Copy the real folder, add 0002 that breaks a rule: with the baseline allowed,
    # only the new file is refused; with nothing allowed (the real setting), the
    # baseline is clean too.
    src = ROOT / "worker" / "migrations"
    for p in src.glob("*.sql"):
        (tmp_path / p.name).write_text(p.read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "0002_bad.sql").write_text(
        "CREATE TABLE t (id INTEGER PRIMARY KEY);\n", encoding="utf-8"
    )
    found: list[str] = lint.schema_problems(tmp_path, allow_through=1)
    assert len(found) == 1 and found[0].startswith("0002_bad.sql")
    found = lint.schema_problems(tmp_path, allow_through=-1)
    assert len(found) == 1 and found[0].startswith("0002_bad.sql")


@pytest.mark.parametrize("relative", sorted(lint.SCHEMA_ALLOWLIST))
def test_main_passes_on_every_repository_migration_folder(relative: str) -> None:
    assert lint.main(["check-migrations.py", str(ROOT / relative)]) == 0


def test_main_schema_flag_refuses_a_bad_fixture() -> None:
    bad = str(FIXTURES / "strict")
    assert lint.main(["check-migrations.py", bad, "--schema"]) == 1
    # Outside the allowlist the additive rules alone apply.
    assert lint.main(["check-migrations.py", bad]) == 0
