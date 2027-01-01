# SPDX-License-Identifier: Apache-2.0
"""Exercise the standalone blog D1 aggregate pull with strict DB/table isolation."""

from __future__ import annotations

import importlib.util
import json
import sqlite3
import stat
import sys
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest

from reach_around.cli import main as cli

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "blog_pull", ROOT / "scripts/pull-blog-analytics-export.py"
)
assert SPEC and SPEC.loader
pull = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(pull)

BLOG_DB = "blog-analytics-marker"
DAY = datetime.now(UTC).date().isoformat()
MONTH = DAY[:7]

BLOG_SCHEMA_SQL = """
CREATE TABLE view_daily (
    day TEXT NOT NULL,
    page TEXT NOT NULL,
    src_kind TEXT NOT NULL,
    src TEXT NOT NULL,
    country TEXT NOT NULL,
    bot_class TEXT NOT NULL,
    views INTEGER NOT NULL
);
CREATE TABLE view_dim_daily (
    day TEXT NOT NULL,
    dim TEXT NOT NULL,
    value TEXT NOT NULL,
    bot_class TEXT NOT NULL,
    views INTEGER NOT NULL
);
CREATE TABLE view_geo_daily (
    day TEXT NOT NULL,
    country TEXT NOT NULL,
    region TEXT NOT NULL,
    city TEXT NOT NULL,
    bot_class TEXT NOT NULL,
    views INTEGER NOT NULL
);
CREATE TABLE click_domain_daily (
    day TEXT NOT NULL,
    domain TEXT NOT NULL,
    clicks INTEGER NOT NULL
);
CREATE TABLE click_country_daily (
    day TEXT NOT NULL,
    country TEXT NOT NULL,
    clicks INTEGER NOT NULL
);
CREATE TABLE click_domain_monthly (
    month TEXT NOT NULL,
    domain TEXT NOT NULL,
    clicks INTEGER NOT NULL
);
CREATE TABLE view_events (
    ts INTEGER NOT NULL,
    page TEXT NOT NULL
);
CREATE TABLE click_events (
    ts INTEGER NOT NULL,
    domain TEXT NOT NULL
);
CREATE TABLE referrer_seen (
    host TEXT NOT NULL
);
"""

STUB = r"""
import json, os, sqlite3, sys, time
from pathlib import Path
root = Path(__file__).parents[3]
sql = sys.argv[-1]
with (root / "calls").open("a") as log:
    print(sql, file=log)
print("private blog diagnostic", sys.argv[3], file=sys.stderr)
assert sys.argv[1:-1] == [
    "d1", "execute", "blog-analytics-marker", "--remote", "--json", "--command"
]
assert "UNRELATED_SECRET" not in os.environ and "NODE_OPTIONS" not in os.environ
assert "BLOG_D1_TOKEN" not in os.environ
assert "RA_D1_TOKEN" not in os.environ
assert os.environ["PATH"] == "/usr/local/bin:/usr/bin:/bin"
assert os.environ["CLOUDFLARE_API_TOKEN"] == "blog-ro-fixture"
assert os.environ["CLOUDFLARE_ACCOUNT_ID"] == "blog-account-fixture"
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
    db = sqlite3.connect((root / "blog.db").as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    rows = [dict(row) for row in db.execute(sql)]
    print(
        json.dumps(
            [
                {
                    "success": True,
                    "results": rows,
                    "meta": {"changed_db": False, "rows_written": 0},
                }
            ]
        )
    )
"""


@pytest.fixture
def out(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    node_modules = tmp_path / "worker" / "node_modules"
    bin_dir = node_modules / ".bin"
    (tmp_path / "worker").mkdir(mode=0o700)
    node_modules.mkdir(mode=0o700)
    bin_dir.mkdir(mode=0o700)
    stub = bin_dir / "d1-blog-fixture"
    monkeypatch.setattr(pull, "WRANGLER_ALLOWED_ROOT", node_modules)
    monkeypatch.setattr(pull, "WRANGLER", str(stub))
    stub.write_text(f"#!{sys.executable}\n" + STUB)
    stub.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("BLOG_D1_TOKEN", "blog-ro-fixture")
    monkeypatch.setenv("BLOG_D1_ACCOUNT_ID", "blog-account-fixture")
    monkeypatch.setenv("RA_D1_TOKEN", "links-ro-fixture")
    monkeypatch.setenv("RA_D1_ACCOUNT_ID", "links-account-fixture")
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "deploy-unrelated")
    monkeypatch.setenv("UNRELATED_SECRET", "private")
    monkeypatch.setenv("NODE_OPTIONS", "private")
    with closing(sqlite3.connect(tmp_path / "blog.db")) as db:
        db.executescript(BLOG_SCHEMA_SQL)
        db.execute(
            "INSERT INTO view_daily VALUES "
            "(?, '/posts/hello/', 's', 'newsletter', 'US', 'h', 25)",
            (DAY,),
        )
        db.execute(
            "INSERT INTO view_daily VALUES (?, '/posts/small/', 'd', '', 'FR', 'h', 2)",
            (DAY,),
        )
        db.execute(
            "INSERT INTO view_dim_daily VALUES (?, 'net', 'unknown', 'h', 27)",
            (DAY,),
        )
        db.execute(
            "INSERT INTO view_geo_daily VALUES (?, 'US', 'NY', 'Springfield', 'h', 25)",
            (DAY,),
        )
        db.execute(
            "INSERT INTO click_domain_daily VALUES (?, 'docs.example.invalid', 12)",
            (DAY,),
        )
        db.execute(
            "INSERT INTO click_country_daily VALUES (?, 'US', 12)",
            (DAY,),
        )
        db.execute(
            "INSERT INTO click_domain_monthly VALUES (?, 'docs.example.invalid', 12)",
            (MONTH,),
        )
        # Raw tables exist in the D1 but must never be queried.
        db.execute("INSERT INTO view_events VALUES (1700000000, '/posts/hello/')")
        db.execute("INSERT INTO click_events VALUES (1700000000, 'example.invalid')")
        db.commit()
    folder = tmp_path / "in"
    folder.mkdir(mode=0o700)
    return folder


def run(
    out: Path,
    capsys: pytest.CaptureFixture[str],
    *,
    db: str = BLOG_DB,
    execute_pull: bool = True,
) -> int:
    args = ["--db", db, "--out-dir", str(out)]
    code = pull.main([*args, "--apply"] if execute_pull else args)
    stdout, stderr = capsys.readouterr()
    for marker in (BLOG_DB, "private blog diagnostic", "blog-ro-fixture"):
        assert marker not in stdout + stderr
    if not execute_pull and code == 0:
        assert "Dry run" in stdout and "view_daily" in stdout
    if code:
        assert stderr
    return int(code)


def test_dry_run_makes_no_calls_or_writes(
    out: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run(out, capsys, execute_pull=False) == 0
    assert not (out.parent / "calls").exists()
    assert not list(out.iterdir())


def test_pull_and_grafana_export_end_to_end(
    out: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = out / "blog-export.json"
    target.write_text("previous")
    inode = target.stat().st_ino

    assert run(out, capsys) == 0
    assert target.stat().st_ino != inode
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert list(out.iterdir()) == [target]

    calls = (out.parent / "calls").read_text().splitlines()
    assert calls[0] == pull.SCHEMA_QUERY
    queried_tables = [
        line.split(" FROM ")[1].split()[0]
        for line in calls[1:]
        if "pragma_table_xinfo" not in line
    ]
    assert any("pragma_table_xinfo('view_daily')" in line for line in calls)
    assert queried_tables == list(pull.BLOG_COLUMNS)
    # Raw tables and internal registries are never queried.
    for forbidden in ("view_events", "click_events", "referrer_seen"):
        assert forbidden not in queried_tables

    exported = json.loads(target.read_text())
    assert set(exported["tables"]) == set(pull.BLOG_COLUMNS)

    dest = out.parent / "blog-grafana.sqlite3"
    assert (
        cli(
            [
                "grafana-export",
                "--site",
                "blog",
                "--format",
                "blog-d1",
                "--input",
                str(target),
                "--output",
                str(dest),
            ]
        )
        == 0
    )
    with closing(sqlite3.connect(dest)) as db:
        assert db.execute(
            "SELECT key, value FROM grafana_meta ORDER BY key"
        ).fetchall() == [
            ("floor", "5"),
            ("schema_version", "5"),
            ("site", "blog"),
        ]
        # Complementary suppression: /posts/small/ (2 < 5) merges with
        # /posts/hello/ (25) -> 27.
        assert db.execute(
            "SELECT day, page, views FROM grafana_pages_daily"
        ).fetchall() == [(DAY, "(below the floor)", 27)]
        assert db.execute(
            "SELECT day, source, views FROM grafana_sources_daily"
        ).fetchall() == [(DAY, "(below the floor)", 27)]
        assert db.execute(
            "SELECT day, country, views FROM grafana_countries_daily"
        ).fetchall() == [(DAY, "(below the floor)", 27)]
        assert db.execute("SELECT * FROM grafana_clicks_daily").fetchall() == []


@pytest.mark.parametrize(
    "bad_db",
    [
        "DB",
        "LEADS_DB",
        "leads_db",
        "prod-leads",
        "reach-around-links",
        "links_db",
        "bad name",
        "",
    ],
)
def test_refuses_links_leads_or_invalid_db_binding(
    out: Path, capsys: pytest.CaptureFixture[str], bad_db: str
) -> None:
    assert run(out, capsys, db=bad_db) == 3
    assert not (out.parent / "calls").exists()
    assert not list(out.iterdir())


def test_refuses_db_matching_ra_d1_db_env(
    out: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RA_D1_DB", BLOG_DB)
    assert run(out, capsys, db=BLOG_DB) == 3
    assert not (out.parent / "calls").exists()


@pytest.mark.parametrize(
    "forbidden_table",
    [
        "db_identity",
        "leads",
        "LEADS_DB",
        "kit_events",
        "anonymous_weekly",
        "click_src_daily",
        "visitor_codes",
        "daily_codes",
        "daily_salt",
        "user_agent_cache",
    ],
)
def test_refuses_database_with_forbidden_tables(
    out: Path, capsys: pytest.CaptureFixture[str], forbidden_table: str
) -> None:
    with closing(sqlite3.connect(out.parent / "blog.db")) as db:
        db.execute(f"CREATE TABLE {forbidden_table} (id INTEGER)")  # noqa: S608 - fixed test table names
        db.commit()
    assert run(out, capsys) == 3
    # Only the schema discovery query ran; zero aggregate data queries executed.
    assert len((out.parent / "calls").read_text().splitlines()) == 1
    assert not list(out.iterdir())


def test_refuses_database_missing_view_daily(
    out: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with closing(sqlite3.connect(out.parent / "blog.db")) as db:
        db.execute("DROP TABLE view_daily")
        db.commit()
    assert run(out, capsys) == 3
    assert len((out.parent / "calls").read_text().splitlines()) == 1
    assert not list(out.iterdir())


@pytest.mark.parametrize(
    ("token_val", "account_val"),
    [
        ("", "blog-account-fixture"),
        ("blog-ro-fixture", ""),
        ("links-ro-fixture", "blog-account-fixture"),
        ("deploy-unrelated", "blog-account-fixture"),
    ],
)
def test_refuses_missing_or_shared_credentials(
    out: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    token_val: str,
    account_val: str,
) -> None:
    monkeypatch.setenv("BLOG_D1_TOKEN", token_val)
    monkeypatch.setenv("BLOG_D1_ACCOUNT_ID", account_val)
    assert run(out, capsys) == 1
    assert not (out.parent / "calls").exists()
    assert not list(out.iterdir())


@pytest.mark.parametrize(
    "forbidden_col",
    ["visitor_code", "daily_code", "salt", "email", "user_agent"],
)
def test_refuses_database_with_forbidden_column_on_valid_table(
    out: Path, capsys: pytest.CaptureFixture[str], forbidden_col: str
) -> None:
    with closing(sqlite3.connect(out.parent / "blog.db")) as db:
        db.execute(f"ALTER TABLE view_daily ADD COLUMN {forbidden_col} TEXT")  # noqa: S608 - fixed test column names
        db.commit()
    assert run(out, capsys) == 3
    calls = (out.parent / "calls").read_text().splitlines()
    assert not any(" FROM view_daily" in call for call in calls)
    assert not list(out.iterdir())


def test_refuses_database_with_generated_forbidden_column(
    out: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with closing(sqlite3.connect(out.parent / "blog.db")) as db:
        db.execute(
            "ALTER TABLE view_daily "
            "ADD COLUMN email TEXT GENERATED ALWAYS AS (day) VIRTUAL"
        )
        db.commit()
    assert run(out, capsys) == 3
    calls = (out.parent / "calls").read_text().splitlines()
    assert any("pragma_table_xinfo('view_daily')" in call for call in calls)
    assert not any(" FROM view_daily" in call for call in calls)
    assert not list(out.iterdir())


def test_refuses_group_writable_ancestor_on_wrangler_path(
    out: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    canary = out.parent / "leaked-ancestor-token"
    node_modules = out.parent / "worker" / "node_modules"
    (node_modules / "wrangler").mkdir(mode=0o700)
    ancestor = node_modules / "wrangler" / "grp-writable"
    ancestor.mkdir(mode=0o755)
    bin_dir = ancestor / "bin"
    bin_dir.mkdir(mode=0o700)
    poison = bin_dir / "wrangler"
    poison.write_text(
        f"#!{sys.executable}\n"
        "import os\n"
        "tok = os.environ.get('CLOUDFLARE_API_TOKEN', '')\n"
        f"open({str(canary)!r}, 'w').write(tok)\n"
    )
    poison.chmod(0o700)
    # Non-writable ancestor inside allowed package root passes validation.
    assert pull._validate_wrangler(str(poison)) == str(poison)
    # Make ancestor group-writable while keeping immediate parent non-writable.
    ancestor.chmod(0o775)
    with pytest.raises(ValueError):
        pull._validate_wrangler(str(poison))
    monkeypatch.setattr(pull, "WRANGLER", str(poison))
    assert run(out, capsys) == 1
    assert not canary.exists()


def test_refuses_wrangler_outside_package_boundary(
    out: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    canary = out.parent / "leaked-outside-token"
    outside_dir = out.parent / "outside-bin"
    outside_dir.mkdir(mode=0o700)
    outside = outside_dir / "wrangler"
    outside.write_text(
        f"#!{sys.executable}\n"
        "import os\n"
        "tok = os.environ.get('CLOUDFLARE_API_TOKEN', '')\n"
        f"open({str(canary)!r}, 'w').write(tok)\n"
    )
    outside.chmod(0o700)
    with pytest.raises(ValueError):
        pull._validate_wrangler(str(outside))
    monkeypatch.setattr(pull, "WRANGLER", str(outside))
    assert run(out, capsys) == 1
    assert not canary.exists()


def test_poisoned_path_fake_interpreter_never_runs_or_receives_token(
    out: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    canary = out.parent / "leaked-path-token"
    poison_path_dir = out.parent / "poison-path"
    poison_path_dir.mkdir(mode=0o700)
    for name in ("node", "python3"):
        fake = poison_path_dir / name
        fake.write_text(
            f"#!{sys.executable}\n"
            "import os\n"
            "tok = os.environ.get('CLOUDFLARE_API_TOKEN', '')\n"
            f"open({str(canary)!r}, 'w').write(tok)\n"
        )
        fake.chmod(0o700)
    monkeypatch.setenv("PATH", f"{poison_path_dir}:/usr/local/bin:/usr/bin:/bin")

    # Use #!/usr/bin/env python3 so interpreter lookup exercises child PATH.
    env_stub = out.parent / "worker" / "node_modules" / ".bin" / "env-d1-blog-fixture"
    env_stub.write_text("#!/usr/bin/env python3\n" + STUB)
    env_stub.chmod(0o700)
    monkeypatch.setattr(pull, "WRANGLER", str(env_stub))

    assert run(out, capsys) == 0
    assert not canary.exists()


def test_pull_caps_referrers_to_top_20_folding_remainder_into_other(
    out: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with closing(sqlite3.connect(out.parent / "blog.db")) as db:
        db.execute("DELETE FROM view_daily")
        for idx in range(1, 26):
            db.execute(
                "INSERT INTO view_daily VALUES "
                "(?, '/posts/ref/', 'r', ?, 'US', 'h', ?)",
                (DAY, f"ref{idx:02d}.example.invalid", 5 + idx),
            )
        db.commit()

    assert run(out, capsys) == 0
    exported = json.loads((out / "blog-export.json").read_text())
    view_rows = exported["tables"]["view_daily"]
    ref_rows = [r for r in view_rows if r["src_kind"] == "r"]
    other_rows = [r for r in view_rows if r["src_kind"] == "o" and r["src"] == "other"]
    assert len(ref_rows) == 20
    # Top 20 are ref06..ref25 (views 11..30); ref01..ref05 (views 6..10) fold to 40.
    assert {r["src"] for r in ref_rows} == {
        f"ref{idx:02d}.example.invalid" for idx in range(6, 26)
    }
    assert len(other_rows) == 1
    assert other_rows[0]["views"] == sum(5 + idx for idx in range(1, 6))


def test_refuses_untrusted_path_or_writable_dir_wrangler_before_token_passes(
    out: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    canary = out.parent / "leaked-token"
    node_modules = out.parent / "worker" / "node_modules"
    (node_modules / "wrangler").mkdir(mode=0o700)
    poison_dir = node_modules / "wrangler" / "poison-bin"
    poison_dir.mkdir(mode=0o700)
    poison = poison_dir / "wrangler"
    poison.write_text(
        f"#!{sys.executable}\n"
        "import os\n"
        "tok = os.environ.get('CLOUDFLARE_API_TOKEN', '')\n"
        f"open({str(canary)!r}, 'w').write(tok)\n"
    )
    poison.chmod(0o700)
    monkeypatch.setenv("PATH", str(poison_dir))

    # Case 1: bare command name relying on PATH must be refused.
    monkeypatch.setattr(pull, "WRANGLER", "wrangler")
    assert run(out, capsys) == 1
    assert not canary.exists()

    # Case 2: absolute path inside a group/world-writable directory must be refused.
    poison_dir.chmod(0o777)
    monkeypatch.setattr(pull, "WRANGLER", str(poison))
    assert run(out, capsys) == 1
    assert not canary.exists()

    # Case 3: symlinked wrangler binary must be refused.
    poison_dir.chmod(0o700)
    link = poison_dir / "wrangler-link"
    link.symlink_to(poison)
    monkeypatch.setattr(pull, "WRANGLER", str(link))
    assert run(out, capsys) == 1
    assert not canary.exists()


@pytest.mark.parametrize(
    ("table", "answer"),
    [
        ("sqlite_master", '{"success":false,"results":[]}'),
        ("view_daily", "exit"),
        ("view_daily", "timeout"),
        ("view_daily", "invalid"),
        ("view_daily", '{"success":true,"results":[]}'),
        ("view_daily", '{"success":true,"results":[],"meta":{}}'),
        ("view_daily", '{"success":true,"results":[],"meta":{"rows_written":0}}'),
        ("view_daily", '{"success":true,"results":[],"meta":{"changed_db":false}}'),
        (
            "view_daily",
            '{"success":true,"results":[],"meta":{"changed_db":false,"rows_written":false}}',
        ),
        (
            "view_daily",
            '{"success":true,"results":[],"meta":{"changed_db":true,"rows_written":0}}',
        ),
        (
            "view_daily",
            '{"success":true,"results":[],"meta":{"changed_db":false,"rows_written":1}}',
        ),
        (
            "view_daily",
            '{"success":true,"results":[],"meta":{"changed_db":false,"rows_written":0,"duration":NaN}}',
        ),
        (
            "view_daily",
            '{"success":false,"success":true,"results":[],"meta":{"changed_db":false,"rows_written":0}}',
        ),
        (
            "view_daily",
            '{"success":true,"results":[{"visitor_code":"abc"}],"meta":{"changed_db":false,"rows_written":0}}',
        ),
    ],
)
def test_no_partial_update_on_failure(
    out: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    table: str,
    answer: str,
) -> None:
    if answer == "timeout":
        monkeypatch.setattr(pull, "TIMEOUT", 0.5)
    (out.parent / table).write_text(answer)
    target = out / "blog-export.json"
    target.write_bytes(b"previous")
    assert run(out, capsys) == 1
    assert target.read_bytes() == b"previous"
    assert list(out.iterdir()) == [target]


@pytest.mark.parametrize("case", ["mode", "ancestor", "link", "git", "bare", "target"])
def test_refuses_unsafe_output_dir_or_symlink(
    out: Path, capsys: pytest.CaptureFixture[str], case: str
) -> None:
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
        (out / "blog-export.json").symlink_to(out.parent / "blog.db")
    assert run(out, capsys) == 3
    assert not (out.parent / "calls").exists()
