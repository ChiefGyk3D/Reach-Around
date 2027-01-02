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
    "as_select": "strict",
    "named_pk": "without-rowid",
    "named_key_shape": "key-shape",
    "rebuild_rows": "rebuild-pattern",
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
        ("VIEW_BUDGET", "site, day, hour, cls"),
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


def test_uppercase_counter_with_age_first_key_passes(tmp_path: Path) -> None:
    (tmp_path / "0001_test.sql").write_text(
        "CREATE TABLE VIEW_BUDGET (SITE TEXT, DAY TEXT, HOUR INTEGER, CLS TEXT, "
        "PRIMARY KEY (DAY, HOUR, SITE, CLS)) WITHOUT ROWID, STRICT;"
    )
    assert lint.schema_problems(tmp_path, allow_through=-1) == []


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
    # Add a migration that breaks a rule: with the baseline allowed,
    # only the new file is refused; with nothing allowed (the real setting), the
    # baseline is clean too.
    src = ROOT / "worker" / "migrations"
    for p in src.glob("*.sql"):
        (tmp_path / p.name).write_text(p.read_text(encoding="utf-8"), encoding="utf-8")
    number = max(int(p.name[:4]) for p in src.glob("*.sql")) + 1
    bad = f"{number:04d}_bad.sql"
    (tmp_path / bad).write_text(
        "CREATE TABLE t (id INTEGER PRIMARY KEY);\n", encoding="utf-8"
    )
    found: list[str] = lint.schema_problems(tmp_path, allow_through=1)
    assert len(found) == 1 and found[0].startswith(bad)
    found = lint.schema_problems(tmp_path, allow_through=-1)
    assert len(found) == 1 and found[0].startswith(bad)


@pytest.mark.parametrize("relative", sorted(lint.SCHEMA_ALLOWLIST))
def test_main_passes_on_every_repository_migration_folder(relative: str) -> None:
    assert lint.main(["check-migrations.py", str(ROOT / relative)]) == 0


def test_main_schema_flag_refuses_a_bad_fixture() -> None:
    bad = str(FIXTURES / "strict")
    assert lint.main(["check-migrations.py", bad, "--schema"]) == 1
    # Outside the allowlist the additive rules alone apply.
    assert lint.main(["check-migrations.py", bad]) == 0


@pytest.mark.parametrize("relative", lint.SCHEMA_FROM_START)
def test_reset_chains_are_fully_linted_and_clean(relative: str) -> None:
    directory = ROOT / relative
    files = sorted(p.name for p in directory.glob("*.sql"))
    assert files and files[0] == "0001_baseline.sql"
    assert relative not in lint.SCHEMA_ALLOWLIST
    assert lint.schema_problems(directory) == []
    assert lint.main(["check-migrations.py", str(directory)]) == 0


@pytest.mark.parametrize("relative", lint.SCHEMA_FROM_START)
def test_reset_chains_refuse_a_bad_file_without_a_flag(
    relative: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The guard bites: the same folder with a non-STRICT first file fails the plain run.
    folder = tmp_path / relative
    folder.mkdir(parents=True)
    (folder / "0001_baseline.sql").write_text(
        "CREATE TABLE t (id INTEGER PRIMARY KEY);\n", encoding="utf-8"
    )
    monkeypatch.setattr(lint, "REPO_ROOT", tmp_path)
    assert lint.main(["check-migrations.py", str(folder)]) == 1


def test_store_cutoff_refuses_drop_after_0002(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for number in ("0002", "0003"):
        (tmp_path / f"{number}_drop.sql").write_text(
            "DROP TABLE old;", encoding="utf-8"
        )
    assert lint.main([SCRIPT.name, str(tmp_path), "--legacy-through", "2"]) == 1
    output = capsys.readouterr().out
    assert "0003_drop.sql: DROP" in output
    assert "0002_drop.sql" not in output


def test_ci_checks_every_store_migration() -> None:
    # The store chain was reset to one baseline (#1214): no file is pre-convention, so a
    # later 0002 with a DROP must be checked, not skipped by a cutoff.
    workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert (
        "python3 -I .github/scripts/check-migrations.py "
        "src/reach_around/store/migrations --no-legacy"
    ) in {line.strip() for line in workflow.splitlines()}


def test_two_rebuild_targets_are_refused(tmp_path: Path) -> None:
    rebuild = (FIXTURES / "clean/0002_rebuild.sql").read_text(encoding="utf-8")
    (tmp_path / "0001_two.sql").write_text(
        rebuild + "\n" + rebuild.replace("view_daily", "other_daily"), encoding="utf-8"
    )
    found = lint.schema_problems(tmp_path)
    assert any("[rebuild-pattern]" in line and "one rebuild" in line for line in found)
