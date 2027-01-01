# SPDX-License-Identifier: Apache-2.0
"""Exercise the local pull through a Wrangler stand-in backed by Worker SQL."""

from __future__ import annotations

import importlib.util
import json
import re
import sqlite3
import stat
import sys
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest

from reach_around.cli import main as cli
from reach_around.funnel.export import SPECS

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "local_pull", ROOT / "scripts/pull-analytics-export.py"
)
assert SPEC and SPEC.loader
pull = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(pull)

DB = "private-database-marker"
DAY = datetime.now(UTC).date().isoformat()
STUB = r"""
import json, os, sqlite3, sys, time
from pathlib import Path
root = Path(__file__).parent
sql = sys.argv[-1]
with (root / "calls").open("a") as log:
    print(sql, file=log)
print("private diagnostic", sys.argv[3], file=sys.stderr)
assert sys.argv[1:-1] == [
    "d1", "execute", "private-database-marker", "--remote", "--json", "--command"
]
assert "UNRELATED_SECRET" not in os.environ and "NODE_OPTIONS" not in os.environ
assert os.environ["CLOUDFLARE_API_TOKEN"] == "fixture"
assert os.environ["CLOUDFLARE_ACCOUNT_ID"] == "account-fixture"
assert "RA_D1_TOKEN" not in os.environ
table = sql.split(" FROM ")[1].split()[0]
override = root / table
if override.exists():
    answer = override.read_text()
    if answer == "timeout":
        time.sleep(4)
    if answer == "exit":
        sys.exit(7)
    print(answer)
else:
    db = sqlite3.connect((root / "worker.db").as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    rows = [dict(row) for row in db.execute(sql)]
    print(json.dumps([{"success": True, "results": rows, "meta": {"rows_written": 0}}]))
"""


@pytest.fixture
def out(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    stub = tmp_path / "d1-fixture"
    monkeypatch.setattr(pull, "WRANGLER", str(stub))
    stub.write_text(f"#!{sys.executable}\n" + STUB)
    stub.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("RA_D1_TOKEN", "fixture")
    monkeypatch.setenv("RA_D1_ACCOUNT_ID", "account-fixture")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "unrelated")
    monkeypatch.setenv("UNRELATED_SECRET", "private")
    monkeypatch.setenv("NODE_OPTIONS", "private")
    with closing(sqlite3.connect(tmp_path / "worker.db")) as db:
        for migration in sorted((ROOT / "worker/migrations").glob("*.sql")):
            db.executescript(migration.read_text())
        db.execute(
            "INSERT INTO view_daily "
            "VALUES ('links', ?, 'home', 'd', '', 'US', 'h', 9, 7)",
            (DAY,),
        )
        db.commit()
    folder = tmp_path / "in"
    folder.mkdir(mode=0o700)
    return folder


def run(out: Path, capsys: pytest.CaptureFixture[str], *, apply: bool = True) -> int:
    args = ["--db", DB, "--out-dir", str(out)]
    code = pull.main([*args, "--apply"] if apply else args)
    stdout, stderr = capsys.readouterr()
    for marker in (DB, "private diagnostic", "fixture"):
        assert marker not in stdout + stderr
    if not apply:
        assert "Dry run" in stdout and "view_daily" in stdout
    if code:
        assert stderr
    return int(code)


def test_unit_timeout_covers_all_queries() -> None:
    unit = (ROOT / "deploy/systemd/reach-around-pull.service").read_text()
    match = re.search(r"^TimeoutStartSec=(\d+)min$", unit, re.MULTILINE)
    assert match
    budget = int(match.group(1)) * 60
    queries = 1 + len(pull.COLUMNS)  # identity check plus one read per table
    assert queries == 14
    assert budget >= queries * pull.TIMEOUT + 240


def test_plan(out: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(out, capsys, apply=False) == 0
    assert not (out.parent / "calls").exists()
    assert not list(out.iterdir())


def test_pull(out: Path, capsys: pytest.CaptureFixture[str]) -> None:
    target = out / "export.json"
    target.write_text("previous")
    inode = target.stat().st_ino
    assert run(out, capsys) == 0
    assert target.stat().st_ino != inode
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert list(out.iterdir()) == [target]
    calls = (out.parent / "calls").read_text().splitlines()
    assert calls.pop(0) == "SELECT role FROM db_identity ORDER BY role"
    tables = set(SPECS) - {"kit_events", "click_events"}
    assert sorted(calls) == sorted(
        f"SELECT {', '.join(SPECS[t].columns)} FROM {t}"  # noqa: S608
        for t in tables
    )
    export = json.loads(target.read_text())
    assert set(export["tables"]) == tables
    assert export["tables"]["anonymous_weekly"] == []
    dest = out.parent / "grafana.sqlite3"
    assert cli(["grafana-export", "--input", str(target), "--output", str(dest)]) == 0
    with closing(sqlite3.connect(dest)) as db:
        assert db.execute("SELECT day, views FROM grafana_pages_daily").fetchall() == [
            (DAY, 9)
        ]
    assert cli(["report", "--input", str(target), "--json"]) == 0


def test_pull_to_grafana_export_aggregate_clicks(
    out: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with closing(sqlite3.connect(out.parent / "worker.db")) as db:
        db.executemany(
            "INSERT INTO click_country_daily "
            "(site, day, link_id, country, clicks, destination_kind) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [
                ("links", DAY, "home-page", "US", 6, "link"),
                ("links", DAY, "home-page", "DE", 4, "link"),
                ("links", DAY, "youtube", "US", 7, "social_icon"),
                ("links", DAY, "twitch", "US", 8, "link"),
                ("links", DAY, "kick", "US", 6, "link"),
                ("links", DAY, "overflow-all", "US", 5, "link"),
                ("links", DAY, "overflow-all", "US", 3, "social_icon"),
            ],
        )
        db.executemany(
            "INSERT INTO click_src_daily "
            "(site, day, link_id, src, clicks, destination_kind) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [
                ("links", DAY, "home-page", "direct", 10, "link"),
                ("links", DAY, "youtube", "direct", 7, "social_icon"),
                ("links", DAY, "twitch", "direct", 8, "link"),
                ("links", DAY, "kick", "direct", 6, "link"),
                ("links", DAY, "overflow-all", "direct", 5, "link"),
                ("links", DAY, "overflow-all", "direct", 3, "social_icon"),
            ],
        )
        db.commit()
    assert run(out, capsys) == 0
    target = out / "export.json"
    dest = out.parent / "grafana.sqlite3"
    cfg = ROOT / "examples" / "instance" / "site.yaml"
    assert (
        cli(
            [
                "grafana-export",
                "--input",
                str(target),
                "--output",
                str(dest),
                "--config",
                str(cfg),
            ]
        )
        == 0
    )
    now_ms = int(datetime.now(UTC).timestamp() * 1000)
    window_start = str(now_ms - 7 * 86_400_000)
    window_end = str(now_ms + 86_400_000)
    with closing(sqlite3.connect(dest)) as db:
        assert db.execute(
            "SELECT day, link_id, clicks FROM grafana_clicks_daily ORDER BY link_id"
        ).fetchall() == [
            (DAY, "home-page", 10),
            (DAY, "kick", 6),
            (DAY, "overflow-all", 8),
            (DAY, "twitch", 8),
            (DAY, "youtube", 7),
        ]
        assert db.execute(
            "SELECT day, group_id, route_class, clicks FROM grafana_groups_daily "
            "ORDER BY group_id, route_class"
        ).fetchall() == [
            (DAY, "(no group)", "link", 14),
            (DAY, "(no group)", "social_icon", 7),
            (DAY, "start-here", "link", 10),
        ]
        assert db.execute("SELECT * FROM grafana_kit_daily").fetchall() == []
        for dash_name in ("clicks.json", "watch.json"):
            dash = json.loads(
                (ROOT / "examples/grafana/dashboards" / dash_name).read_text(
                    encoding="utf-8"
                )
            )
            for panel in dash["panels"]:
                for tgt in panel.get("targets", []):
                    sql = (
                        tgt["rawQueryText"]
                        .replace("$__from", window_start)
                        .replace("$__to", window_end)
                    )
                    rows = db.execute(sql).fetchall()
                    assert rows, f"{dash_name} / {panel['title']} returned no rows"
                    assert all(val is not None for row in rows for val in row), (
                        f"{dash_name} / {panel['title']} returned NULL: {rows}"
                    )


@pytest.mark.parametrize("roles", [["leads"], [], ["analytics", "leads"], ["other"]])
def test_identity(
    out: Path, capsys: pytest.CaptureFixture[str], roles: list[str]
) -> None:
    (out.parent / "db_identity").write_text(
        json.dumps({"success": True, "results": [{"role": role} for role in roles]})
    )
    assert run(out, capsys) == 3
    assert len((out.parent / "calls").read_text().splitlines()) == 1
    assert not list(out.iterdir())


@pytest.mark.parametrize(
    ("table", "answer"),
    [
        ("db_identity", '{"success":false,"results":[{"role":"analytics"}]}'),
        ("view_daily", "exit"),
        ("view_daily", "timeout"),
        ("view_daily", "invalid"),
        ("view_daily", "[]"),
        ("view_daily", '[{"success":true,"results":[]},{}]'),
        ("view_daily", '{"success":1,"results":[]}'),
        ("view_daily", '{"success":false,"success":true,"results":[]}'),
        ("view_daily", '{"success":true,"results":{} }'),
        ("view_daily", '{"success":true,"results":[null]}'),
        ("view_daily", '{"success":true,"results":[],"meta":{"changed_db":true}}'),
        ("view_daily", '{"success":true,"results":[],"meta":{"rows_written":1}}'),
        ("view_daily", '{"success":true,"results":[],"meta":{"duration":NaN}}'),
        ("view_daily", '{"success":true,"results":[{"lead_id":"private"}]}'),
        ("anonymous_weekly", '{"success":false,"results":[]}'),
        (
            "analytics_coverage",
            '{"success":true,"results":[{"day":"bad","hours":"o"}]}',
        ),
    ],
)
def test_no_partial_update(
    out: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    table: str,
    answer: str,
) -> None:
    if answer == "timeout":
        monkeypatch.setattr(pull, "TIMEOUT", 0.5)
    (out.parent / table).write_text(answer)
    target = out / "export.json"
    target.write_bytes(b"previous")
    assert run(out, capsys) == 1
    calls = (out.parent / "calls").read_text().splitlines()
    assert any(f" FROM {table}" in sql for sql in calls)
    if table == "analytics_coverage":
        # The report loader rejects the staged file after all queries.
        assert " FROM anonymous_weekly" in calls[-1]
    assert target.read_bytes() == b"previous"
    assert list(out.iterdir()) == [target]


@pytest.mark.parametrize("page", ["deadbeef", "192.0.2.1", "private@example.invalid"])
def test_privacy(out: Path, capsys: pytest.CaptureFixture[str], page: str) -> None:
    with closing(sqlite3.connect(out.parent / "worker.db")) as db:
        db.execute("UPDATE view_daily SET page=?", (page,))
        db.commit()
    assert run(out, capsys) == 1
    assert not list(out.iterdir())


@pytest.mark.parametrize("case", ["mode", "ancestor", "link", "git", "bare", "target"])
def test_unsafe(out: Path, capsys: pytest.CaptureFixture[str], case: str) -> None:
    if case == "mode":
        out.chmod(0o750)
    elif case == "ancestor":
        alias = out.parent / "alias"
        alias.symlink_to(out.parent)
        out = alias / "in"
    elif case == "link":
        alias = out.parent / "alias"
        alias.symlink_to(out)
        out = alias
    elif case == "git":
        (out.parent / ".git").touch()
    elif case == "bare":
        (out / "HEAD").touch()
    else:
        (out / "export.json").symlink_to(out.parent / "worker.db")
    assert run(out, capsys) == 3
    assert not (out.parent / "calls").exists()


@pytest.mark.parametrize("credential", ["", "unrelated"])
def test_no_credentials_or_deploy_token(
    out: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    credential: str,
) -> None:
    monkeypatch.setenv("RA_D1_TOKEN", credential)
    assert run(out, capsys) == 1
    assert not (out.parent / "calls").exists()
    assert not list(out.iterdir())
