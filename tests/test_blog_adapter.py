# SPDX-License-Identifier: Apache-2.0
"""Fail-closed adapter from no-php-no-cry D1 aggregates to Reach-Around Export."""

from __future__ import annotations

import json
import os
import re
import socket
import sqlite3
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from reach_around.cli import main as cli_main
from reach_around.funnel import grafana
from reach_around.funnel.blog_adapter import (
    MAX_BLOG_EXPORT_BYTES,
    BlogAdapterError,
    adapt_blog_export,
    load_blog_export,
    load_blog_exports,
    parse_blog_export,
)
from reach_around.funnel.export import Export, ExportError, load_exports

DAY1 = "2026-11-01"
DAY2 = "2026-11-02"
MONTH1 = "2026-11"


def blog_view_row(
    page: str = "/posts/hello/",
    src_kind: str = "d",
    src: str = "",
    country: str = "US",
    bot_class: str = "h",
    views: int = 10,
    day: str = DAY1,
) -> dict[str, Any]:
    return {
        "day": day,
        "page": page,
        "src_kind": src_kind,
        "src": src,
        "country": country,
        "bot_class": bot_class,
        "views": views,
    }


def blog_geo_row(
    country: str = "US",
    region: str = "NY",
    city: str = "Springfield",
    bot_class: str = "h",
    views: int = 20,
    day: str = DAY1,
) -> dict[str, Any]:
    return {
        "day": day,
        "country": country,
        "region": region,
        "city": city,
        "bot_class": bot_class,
        "views": views,
    }


def blog_dim_row(
    value: str = "unknown",
    bot_class: str = "h",
    views: int = 25,
    day: str = DAY1,
    dim: str = "net",
) -> dict[str, Any]:
    return {
        "day": day,
        "dim": dim,
        "value": value,
        "bot_class": bot_class,
        "views": views,
    }


def sample_blog_export() -> dict[str, Any]:
    return {
        "version": 1,
        "tables": {
            "view_daily": [
                blog_view_row(
                    page="/posts/hello/",
                    src_kind="r",
                    src="news.example.invalid",
                    country="US",
                    bot_class="h",
                    views=120,
                    day=DAY1,
                ),
                blog_view_row(
                    page="/posts/rare/",
                    src_kind="o",
                    src="other",
                    country="FR",
                    bot_class="h",
                    views=3,
                    day=DAY1,
                ),
                blog_view_row(
                    page="/posts/hello/",
                    src_kind="d",
                    src="",
                    country="US",
                    bot_class="a",
                    views=30,
                    day=DAY1,
                ),
                blog_view_row(
                    page="/posts/hello/",
                    src_kind="s",
                    src="newsletter",
                    country="US",
                    bot_class="h",
                    views=40,
                    day=DAY2,
                ),
                blog_view_row(
                    page="/about/",
                    src_kind="d",
                    src="",
                    country="DE",
                    bot_class="h",
                    views=60,
                    day=DAY2,
                ),
                blog_view_row(
                    page="/posts/tor-reader/",
                    src_kind="i",
                    src="",
                    country="",
                    bot_class="h",
                    views=12,
                    day=DAY2,
                ),
            ],
            "view_dim_daily": [
                blog_dim_row(value="unknown", bot_class="h", views=100, day=DAY1),
                blog_dim_row(
                    value="hosting-datacenter", bot_class="a", views=30, day=DAY1
                ),
                blog_dim_row(value="tor", bot_class="h", views=12, day=DAY2),
            ],
            "view_geo_daily": [
                blog_geo_row(
                    country="US", region="NY", city="Springfield", views=80, day=DAY1
                ),
                blog_geo_row(
                    country="US", region="CA", city="Metropolis", views=40, day=DAY1
                ),
                blog_geo_row(country="", region="", city="", views=12, day=DAY2),
            ],
            "click_domain_daily": [
                {"day": DAY1, "domain": "docs.example.invalid", "clicks": 18},
                {"day": DAY1, "domain": "other", "clicks": 6},
            ],
            "click_country_daily": [
                {"day": DAY1, "country": "US", "clicks": 19},
                {"day": DAY1, "country": "", "clicks": 5},
            ],
            "click_domain_monthly": [
                {"month": MONTH1, "domain": "docs.example.invalid", "clicks": 18},
                {"month": MONTH1, "domain": "other", "clicks": 6},
            ],
        },
    }


def write_json(tmp_path: Path, data: Any, name: str = "blog-export.json") -> Path:
    path = tmp_path / name
    text = data if isinstance(data, str) else json.dumps(data)
    path.write_text(text, encoding="utf-8")
    return path


def db_rows(db: Path, table: str) -> list[tuple[Any, ...]]:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return con.execute(f"SELECT * FROM {table} ORDER BY 1, 2").fetchall()  # noqa: S608 - fixed test names
    finally:
        con.close()


def db_tables(db: Path) -> set[str]:
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return {
            r[0]
            for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table', 'view')"
            )
        }
    finally:
        con.close()


# ---- adaptation contract ---------------------------------------------------


def test_adapt_blog_export_produces_valid_reach_around_export(tmp_path: Path) -> None:
    export = load_blog_export(write_json(tmp_path, sample_blog_export()))
    assert isinstance(export, Export)
    assert export.present == {"view_daily", "view_dim_daily", "view_geo_daily"}
    assert export.click_events == []
    assert export.kit_events == []

    # All view_daily rows carry site="blog" and uniques=0.
    assert len(export.view_daily) == 6
    assert all(r["site"] == "blog" for r in export.view_daily)
    assert all(r["uniques"] == 0 for r in export.view_daily)
    assert {r["bot_class"] for r in export.view_daily} == {"h", "a"}

    # Listed source kind 's' maps to Reach-Around's closed-list source kind 'u'.
    newsletter = [r for r in export.view_daily if r["src"] == "newsletter"]
    assert len(newsletter) == 1
    assert newsletter[0]["src_kind"] == "u"

    # Empty country (no-php-no-cry unknown/Tor) maps to Reach-Around's ZZ code.
    tor_rows = [r for r in export.view_daily if r["page"] == "/posts/tor-reader/"]
    assert len(tor_rows) == 1
    assert tor_rows[0]["country"] == "ZZ"

    # view_geo_daily drops region and city and rolls up to country-only.
    assert export.view_geo_daily == [
        {
            "site": "blog",
            "day": DAY1,
            "country": "US",
            "region": "",
            "city": "",
            "bot_class": "h",
            "views": 120,
            "uniques": 0,
        },
        {
            "site": "blog",
            "day": DAY2,
            "country": "ZZ",
            "region": "",
            "city": "",
            "bot_class": "h",
            "views": 12,
            "uniques": 0,
        },
    ]

    # view_dim_daily keeps net dimension with site="blog" and uniques=0.
    assert all(
        r["site"] == "blog" and r["uniques"] == 0 and r["dim"] == "net"
        for r in export.view_dim_daily
    )

    # Adapted rows round-trip through Reach-Around's own Export validator.
    roundtrip_file = write_json(
        tmp_path,
        {
            "version": 1,
            "tables": {
                "view_daily": export.view_daily,
                "view_dim_daily": export.view_dim_daily,
                "view_geo_daily": export.view_geo_daily,
            },
        },
        name="roundtrip.json",
    )
    reloaded = load_exports([roundtrip_file])
    assert reloaded.view_daily == export.view_daily
    assert reloaded.view_dim_daily == export.view_dim_daily
    assert reloaded.view_geo_daily == export.view_geo_daily


def test_adapt_merges_blank_country_and_zz_deterministically() -> None:
    data = {
        "version": 1,
        "tables": {
            "view_daily": [
                blog_view_row(country="", views=7),
                blog_view_row(country="ZZ", views=5),
            ]
        },
    }
    export = adapt_blog_export(data)
    assert len(export.view_daily) == 1
    assert export.view_daily[0]["country"] == "ZZ"
    assert export.view_daily[0]["views"] == 12


def test_adapt_caps_referrers_to_top_20_and_folds_remainder_into_other(
    tmp_path: Path,
) -> None:
    rows = [
        blog_view_row(
            page="/posts/popular/",
            src_kind="r",
            src=f"ref{idx:02d}.example.invalid",
            country="US",
            bot_class="h",
            views=10 if idx <= 20 else 7,
            day=DAY1,
        )
        for idx in range(1, 26)
    ]
    export = adapt_blog_export({"version": 1, "tables": {"view_daily": rows}})
    ref_rows = [r for r in export.view_daily if r["src_kind"] == "r"]
    other_rows = [
        r for r in export.view_daily if r["src_kind"] == "o" and r["src"] == "other"
    ]
    assert len(ref_rows) == 20
    assert {r["src"] for r in ref_rows} == {
        f"ref{idx:02d}.example.invalid" for idx in range(1, 21)
    }
    assert len(other_rows) == 1
    assert other_rows[0]["views"] == 35

    subset = grafana.build_subset(export, site="blog", today=date(2026, 11, 1))
    out = tmp_path / "blog-refs.sqlite3"
    grafana.write_store(out, subset)
    sources = db_rows(out, "grafana_sources_daily")
    assert len(sources) == 21
    assert (DAY1, "(other)", 35) in sources
    assert sum(row[2] for row in sources) == 20 * 10 + 5 * 7


def test_custom_site_name_and_empty_tables() -> None:
    export = adapt_blog_export(
        {"version": 1, "tables": {"view_daily": []}}, site="blog-eu"
    )
    assert export.present == {"view_daily"}
    assert export.view_daily == []


def test_load_blog_exports_merges_disjoint_files_and_refuses_overlap(
    tmp_path: Path,
) -> None:
    a = write_json(
        tmp_path,
        {"version": 1, "tables": {"view_daily": [blog_view_row(views=15)]}},
        "a.json",
    )
    b = write_json(
        tmp_path,
        {"version": 1, "tables": {"view_dim_daily": [blog_dim_row(views=15)]}},
        "b.json",
    )
    merged = load_blog_exports([a, b])
    assert merged.present == {"view_daily", "view_dim_daily"}
    assert len(merged.view_daily) == 1
    assert len(merged.view_dim_daily) == 1

    with pytest.raises(BlogAdapterError, match="duplicate table"):
        load_blog_exports([a, a])

    with pytest.raises(BlogAdapterError, match="at least one"):
        load_blog_exports([])


@pytest.mark.parametrize("bad_site", ["", "Blog", "blog_1", "a" * 21, "-blog", 123])
def test_invalid_site_name_is_refused(bad_site: Any) -> None:
    with pytest.raises(BlogAdapterError):
        adapt_blog_export({"version": 1, "tables": {"view_daily": []}}, site=bad_site)


# ---- end-to-end Grafana store & CLI verification ---------------------------


def test_end_to_end_grafana_subset_and_sqlite_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("network used")

    monkeypatch.setattr(socket, "socket", boom)
    monkeypatch.setattr(socket, "create_connection", boom)

    export = load_blog_export(write_json(tmp_path, sample_blog_export()))
    subset = grafana.build_subset(export, site="blog", today=date(2026, 11, 2))
    out = tmp_path / "blog-grafana.sqlite3"
    grafana.write_store(out, subset)

    assert db_rows(out, "grafana_meta") == [
        ("floor", "5"),
        ("schema_version", "5"),
        ("site", "blog"),
    ]
    assert db_rows(out, "grafana_views_daily") == [
        (DAY1, "a", 30),
        (DAY1, "h", 123),
        (DAY2, "h", 112),
    ]
    # Complementary suppression on DAY1: /posts/rare/ (3 < 5) merges with
    # largest shown page /posts/hello/ (120) -> 123 under (below the floor).
    assert db_rows(out, "grafana_pages_daily") == [
        (DAY1, "(below the floor)", 123),
        (DAY2, "/about/", 60),
        (DAY2, "/posts/hello/", 40),
        (DAY2, "/posts/tor-reader/", 12),
    ]
    assert db_rows(out, "grafana_sources_daily") == [
        (DAY1, "(below the floor)", 123),
        (DAY2, "(direct)", 60),
        (DAY2, "(internal)", 12),
        (DAY2, "utm:newsletter", 40),
    ]
    assert db_rows(out, "grafana_countries_daily") == [
        (DAY1, "(below the floor)", 123),
        (DAY2, "DE", 60),
        (DAY2, "US", 40),
        (DAY2, "ZZ", 12),
    ]
    assert db_rows(out, "grafana_clicks_daily") == []
    assert db_rows(out, "grafana_kit_daily") == []

    # Every count row is at or above the privacy floor of 5.
    for table in (
        "grafana_views_daily",
        "grafana_pages_daily",
        "grafana_sources_daily",
        "grafana_countries_daily",
    ):
        for row in db_rows(out, table):
            assert row[-1] >= 5, (table, row)

    # Zero city/region/dimension/PII leakage and zero raw or leads tables.
    existing_tables = db_tables(out)
    for forbidden in (
        "leads",
        "kit_events",
        "view_events",
        "view_geo_daily",
        "view_dim_daily",
        "click_events",
        "referrer_seen",
        "click_domain_seen",
    ):
        assert forbidden not in existing_tables

    blob = "\n".join(str(r) for t in sorted(existing_tables) for r in db_rows(out, t))
    for leak in ("Springfield", "Metropolis", "NY", "CA", "hosting-datacenter"):
        assert leak not in blob
    assert not re.search(r"\d+\.\d+\.\d+\.\d+", blob)


def test_complementary_suppression_merges_largest_donor_and_drops_isolated_small_cells(
    tmp_path: Path,
) -> None:
    data = {
        "version": 1,
        "tables": {
            "view_daily": [
                # Day 1: 3 pages (50, 20, 2). Small cell (2) pulls largest shown
                # cell (50) into (below the floor) = 52; medium cell (20) stays visible.
                blog_view_row(page="/posts/a/", country="US", views=50, day=DAY1),
                blog_view_row(page="/posts/b/", country="DE", views=20, day=DAY1),
                blog_view_row(page="/posts/c/", country="FR", views=2, day=DAY1),
                # Day 2: all cells under floor (2 + 2 = 4) -> dropped completely.
                blog_view_row(page="/posts/x/", country="US", views=2, day=DAY2),
                blog_view_row(page="/posts/y/", country="DE", views=2, day=DAY2),
                # Day 2: automated views (3 < 5) with human pinned under floor
                blog_view_row(
                    page="/posts/x/", country="US", bot_class="a", views=3, day=DAY2
                ),
            ]
        },
    }
    export = adapt_blog_export(data)
    subset = grafana.build_subset(export, site="blog", today=date(2026, 11, 2))
    out = tmp_path / "suppression.sqlite3"
    grafana.write_store(out, subset)

    assert db_rows(out, "grafana_pages_daily") == [
        (DAY1, "(below the floor)", 52),
        (DAY1, "/posts/b/", 20),
    ]
    assert db_rows(out, "grafana_countries_daily") == [
        (DAY1, "(below the floor)", 52),
        (DAY1, "DE", 20),
    ]
    # Day 2 has no visible cells in pages/countries because no donor >= 5 exists.
    assert all(row[0] != DAY2 for row in db_rows(out, "grafana_pages_daily"))
    assert all(row[0] != DAY2 for row in db_rows(out, "grafana_countries_daily"))
    # Every single written count across all tables is >= 5.
    for table in (
        "grafana_views_daily",
        "grafana_pages_daily",
        "grafana_sources_daily",
        "grafana_countries_daily",
    ):
        for row in db_rows(out, table):
            assert row[-1] >= 5, (table, row)


def test_cli_grafana_export_blog_d1_format_deterministic_and_isolated(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("network used")

    monkeypatch.setattr(socket, "socket", boom)
    monkeypatch.setattr(socket, "create_connection", boom)
    monkeypatch.setattr(
        "reach_around.commands.grafana_export.utc_today", lambda: date(2026, 11, 2)
    )

    data = sample_blog_export()
    shuffled = json.loads(json.dumps(data))
    for rows in shuffled["tables"].values():
        rows.reverse()

    a_in = write_json(tmp_path, data, "a.json")
    b_in = write_json(tmp_path, shuffled, "b.json")
    a_out = tmp_path / "a.sqlite3"
    b_out = tmp_path / "b.sqlite3"

    code_a = cli_main(
        [
            "grafana-export",
            "--site",
            "blog",
            "--format",
            "blog-d1",
            "--input",
            str(a_in),
            "--output",
            str(a_out),
        ]
    )
    out_a = capsys.readouterr()
    assert code_a == 0, out_a.err
    assert "site blog" in out_a.out

    code_b = cli_main(
        [
            "grafana-export",
            "--site",
            "blog",
            "--format",
            "blog-d1",
            "--input",
            str(b_in),
            "--output",
            str(b_out),
        ]
    )
    out_b = capsys.readouterr()
    assert code_b == 0, out_b.err
    assert a_out.read_bytes() == b_out.read_bytes()
    assert ("site", "blog") in db_rows(a_out, "grafana_meta")

    # Refuses --format blog-d1 when --site is links (default) or non-blog.
    bad_out = tmp_path / "bad.sqlite3"
    code_bad = cli_main(
        [
            "grafana-export",
            "--format",
            "blog-d1",
            "--input",
            str(a_in),
            "--output",
            str(bad_out),
        ]
    )
    err_bad = capsys.readouterr().err
    assert code_bad == 2
    assert "--format blog-d1 requires --site blog" in err_bad
    assert not bad_out.exists()


def test_end_to_end_output_is_deterministic_across_row_orders(tmp_path: Path) -> None:
    data = sample_blog_export()
    shuffled = json.loads(json.dumps(data))
    for rows in shuffled["tables"].values():
        rows.reverse()

    a_export = load_blog_export(write_json(tmp_path, data, "a.json"))
    b_export = load_blog_export(write_json(tmp_path, shuffled, "b.json"))
    assert a_export == b_export

    a_db = tmp_path / "a.sqlite3"
    b_db = tmp_path / "b.sqlite3"
    grafana.write_store(
        a_db, grafana.build_subset(a_export, site="blog", today=date(2026, 11, 2))
    )
    grafana.write_store(
        b_db, grafana.build_subset(b_export, site="blog", today=date(2026, 11, 2))
    )
    assert a_db.read_bytes() == b_db.read_bytes()


# ---- bounded file reading & strict JSON parsing ----------------------------


def test_symlink_is_refused(tmp_path: Path) -> None:
    real = write_json(tmp_path, sample_blog_export(), "real.json")
    link = tmp_path / "link.json"
    link.symlink_to(real)
    with pytest.raises(BlogAdapterError, match="symlink"):
        load_blog_export(link)


def test_directory_is_refused(tmp_path: Path) -> None:
    folder = tmp_path / "dir.json"
    folder.mkdir()
    with pytest.raises(BlogAdapterError, match="regular file"):
        load_blog_export(folder)


def test_fifo_is_refused_without_blocking(tmp_path: Path) -> None:
    pipe = tmp_path / "export.fifo"
    os.mkfifo(pipe)
    with pytest.raises(BlogAdapterError, match="regular file"):
        load_blog_export(pipe)


def test_missing_file_raises_adapter_error(tmp_path: Path) -> None:
    with pytest.raises(BlogAdapterError):
        load_blog_export(tmp_path / "missing.json")


def test_oversized_file_is_refused(tmp_path: Path) -> None:
    path = write_json(tmp_path, sample_blog_export())
    with pytest.raises(BlogAdapterError, match="too large"):
        load_blog_export(path, max_bytes=32)


@pytest.mark.parametrize("bad_limit", [0, -1, True, MAX_BLOG_EXPORT_BYTES + 1])
def test_invalid_max_bytes_is_refused(tmp_path: Path, bad_limit: Any) -> None:
    path = write_json(tmp_path, sample_blog_export())
    with pytest.raises(BlogAdapterError):
        load_blog_export(path, max_bytes=bad_limit)


def test_invalid_utf8_and_bom_and_nul_are_refused(tmp_path: Path) -> None:
    bad_utf8 = tmp_path / "bad-utf8.json"
    bad_utf8.write_bytes(b"\xff\xfe\x00")
    with pytest.raises(BlogAdapterError, match="UTF-8"):
        load_blog_export(bad_utf8)

    bom = tmp_path / "bom.json"
    bom.write_bytes(b"\xef\xbb\xbf" + json.dumps(sample_blog_export()).encode("utf-8"))
    with pytest.raises(BlogAdapterError):
        load_blog_export(bom)

    with pytest.raises(BlogAdapterError):
        parse_blog_export(b'{"version": 1, "tables": {"view_daily": []}}\x00')


@pytest.mark.parametrize(
    "raw",
    [
        b'{"version": 1, "version": 1, "tables": {"view_daily": []}}',
        b'{"version": 1, "tables": {"view_daily": [], "view_daily": []}}',
        (
            b'{"version": 1, "tables": {"view_daily": [{'
            b'"day": "2026-11-01", "page": "/", "src_kind": "d", "src": "", '
            b'"country": "US", "bot_class": "h", "views": 5, "views": 6}]}}'
        ),
    ],
)
def test_duplicate_json_keys_are_refused(raw: bytes) -> None:
    with pytest.raises(BlogAdapterError, match="duplicate"):
        parse_blog_export(raw)


@pytest.mark.parametrize("token", [b"NaN", b"Infinity", b"-Infinity"])
def test_non_finite_json_constants_are_refused(token: bytes) -> None:
    raw = (
        b'{"version": 1, "tables": {"view_daily": [{'
        b'"day": "2026-11-01", "page": "/", "src_kind": "d", "src": "", '
        b'"country": "US", "bot_class": "h", "views": ' + token + b"}]}}"
    )
    with pytest.raises(BlogAdapterError, match="NaN|Infinity"):
        parse_blog_export(raw)


def test_non_finite_python_floats_are_refused() -> None:
    bad = {
        "version": 1,
        "tables": {"view_daily": [{**blog_view_row(), "views": float("nan")}]},
    }
    with pytest.raises(BlogAdapterError):
        adapt_blog_export(bad)


def test_deeply_nested_json_is_refused() -> None:
    deep_list = b"[" * 400 + b"]" * 400
    with pytest.raises(BlogAdapterError):
        parse_blog_export(deep_list)

    nested: Any = {}
    cur = nested
    for _ in range(25):
        nxt: dict[str, Any] = {}
        cur["a"] = nxt
        cur = nxt
    with pytest.raises(BlogAdapterError, match="deep"):
        adapt_blog_export({"version": 1, "tables": {"view_daily": [nested]}})


# ---- schema, PII, visitor codes, and fail-closed validation ----------------


@pytest.mark.parametrize(
    "bad_table",
    [
        "LEADS_DB",
        "leads",
        "kit_events",
        "view_events",
        "click_events",
        "raw_events",
        "visitor_codes",
        "daily_codes",
        "daily_salt",
        "referrer_seen",
        "click_domain_seen",
        "report_view_daily",
        "secret_canary_table",
    ],
)
def test_forbidden_or_raw_tables_are_refused_without_echo(bad_table: str) -> None:
    payload = {"version": 1, "tables": {bad_table: []}}
    with pytest.raises(BlogAdapterError) as caught:
        adapt_blog_export(payload)
    assert isinstance(caught.value, ExportError)
    assert bad_table not in str(caught.value)


@pytest.mark.parametrize(
    "bad_col,bad_val",
    [
        ("ip", "203.0.113.7"),
        ("user_agent", "Mozilla/5.0"),
        ("ua", "curl/8.0"),
        ("email", "canary@example.invalid"),
        ("lead_id", "lead-123"),
        ("LEADS_DB", "leads-canary"),
        ("visitor_code", "vcode-abcdef123456"),
        ("daily_code", "dcode-abcdef123456"),
        ("salt", "salt-abcdef123456"),
        ("referer", "https://secret.example.invalid/private"),
        ("url", "https://secret.example.invalid/token"),
        ("cookie", "sid=canary"),
        ("asn", 64512),
        ("site", "links"),
        ("uniques", 5),
        ("secret_canary_col", "canary-val"),
    ],
)
def test_forbidden_or_extra_columns_are_refused_without_echo(
    bad_col: str, bad_val: Any
) -> None:
    row = {**blog_view_row(), bad_col: bad_val}
    with pytest.raises(BlogAdapterError) as caught:
        adapt_blog_export({"version": 1, "tables": {"view_daily": [row]}})
    msg = str(caught.value)
    assert bad_col not in msg
    assert str(bad_val) not in msg


@pytest.mark.parametrize(
    "payload",
    [
        [],
        "not-a-dict",
        {"version": 2, "tables": {"view_daily": []}},
        {"version": True, "tables": {"view_daily": []}},
        {"version": 1, "tables": {}},
        {"version": 1, "tables": {"view_daily": []}, "extra": 1},
        {"version": 1, "tables": {"view_daily": "not-a-list"}},
        {"version": 1, "tables": {"view_daily": ["not-a-row"]}},
        {"version": 1, "tables": {"view_daily": [blog_view_row(bot_class="v")]}},
        {"version": 1, "tables": {"view_daily": [blog_view_row(bot_class="s")]}},
        {"version": 1, "tables": {"view_daily": [blog_view_row(bot_class="human")]}},
        {
            "version": 1,
            "tables": {"view_daily": [blog_view_row(src_kind="u", src="x")]},
        },
        {
            "version": 1,
            "tables": {"view_daily": [blog_view_row(src_kind="d", src="x")]},
        },
        {
            "version": 1,
            "tables": {"view_daily": [blog_view_row(src_kind="i", src="x")]},
        },
        {
            "version": 1,
            "tables": {"view_daily": [blog_view_row(src_kind="o", src="bad")]},
        },
        {"version": 1, "tables": {"view_daily": [blog_view_row(src_kind="s", src="")]}},
        {
            "version": 1,
            "tables": {"view_daily": [blog_view_row(src_kind="s", src="bad.dot")]},
        },
        {
            "version": 1,
            "tables": {"view_daily": [blog_view_row(src_kind="r", src="203.0.113.7")]},
        },
        {
            "version": 1,
            "tables": {"view_daily": [blog_view_row(src_kind="r", src="Mozilla/5.0")]},
        },
        {
            "version": 1,
            "tables": {"view_daily": [blog_view_row(country="T1")]},
        },
        {
            "version": 1,
            "tables": {"view_daily": [blog_view_row(country="XX")]},
        },
        {
            "version": 1,
            "tables": {"view_daily": [blog_view_row(country="us")]},
        },
        {
            "version": 1,
            "tables": {"view_daily": [blog_view_row(page="/posts/../secret")]},
        },
        {
            "version": 1,
            "tables": {"view_daily": [blog_view_row(page="/a\nb")]},
        },
        {
            "version": 1,
            "tables": {"view_daily": [blog_view_row(views=0)]},
        },
        {
            "version": 1,
            "tables": {"view_daily": [blog_view_row(views=-5)]},
        },
        {
            "version": 1,
            "tables": {"view_daily": [blog_view_row(views=True)]},
        },
        {
            "version": 1,
            "tables": {"view_daily": [blog_view_row(day="2026-02-30")]},
        },
        {
            "version": 1,
            "tables": {
                "view_dim_daily": [blog_dim_row(dim="browser", value="firefox")]
            },
        },
        {
            "version": 1,
            "tables": {"view_dim_daily": [blog_dim_row(value="residential")]},
        },
        {
            "version": 1,
            "tables": {"view_geo_daily": [blog_geo_row(city="203.0.113.7")]},
        },
        {
            "version": 1,
            "tables": {"view_geo_daily": [blog_geo_row(city="Mozilla/5.0")]},
        },
        {
            "version": 1,
            "tables": {"view_geo_daily": [blog_geo_row(city="u@example.invalid")]},
        },
        {
            "version": 1,
            "tables": {"view_geo_daily": [blog_geo_row(city="NYC\n")]},
        },
        {
            "version": 1,
            "tables": {"view_geo_daily": [blog_geo_row(region="TOO_LONG")]},
        },
        {
            "version": 1,
            "tables": {
                "click_domain_daily": [
                    {"day": DAY1, "domain": "203.0.113.7", "clicks": 5}
                ]
            },
        },
        {
            "version": 1,
            "tables": {
                "click_domain_daily": [
                    {"day": DAY1, "domain": "https://example.invalid/a", "clicks": 5}
                ]
            },
        },
        {
            "version": 1,
            "tables": {
                "click_domain_daily": [
                    {"day": DAY1, "domain": "localhost", "clicks": 5}
                ]
            },
        },
        {
            "version": 1,
            "tables": {
                "click_country_daily": [{"day": DAY1, "country": "T1", "clicks": 5}]
            },
        },
        {
            "version": 1,
            "tables": {
                "click_domain_monthly": [
                    {"month": "2026-13", "domain": "example.invalid", "clicks": 5}
                ]
            },
        },
    ],
)
def test_invalid_payloads_are_refused(payload: Any) -> None:
    with pytest.raises(BlogAdapterError) as caught:
        adapt_blog_export(payload)
    msg = str(caught.value)
    for sensitive in ("203.0.113.7", "Mozilla/5.0", "u@example.invalid"):
        assert sensitive not in msg


def test_missing_required_column_is_refused() -> None:
    row = blog_view_row()
    del row["views"]
    with pytest.raises(BlogAdapterError, match="missing column"):
        adapt_blog_export({"version": 1, "tables": {"view_daily": [row]}})


def test_duplicate_primary_keys_are_refused() -> None:
    for table, rows in (
        ("view_daily", [blog_view_row(), blog_view_row()]),
        ("view_dim_daily", [blog_dim_row(), blog_dim_row()]),
        ("view_geo_daily", [blog_geo_row(), blog_geo_row()]),
        (
            "click_domain_daily",
            [
                {"day": DAY1, "domain": "example.invalid", "clicks": 5},
                {"day": DAY1, "domain": "example.invalid", "clicks": 6},
            ],
        ),
        (
            "click_country_daily",
            [
                {"day": DAY1, "country": "US", "clicks": 5},
                {"day": DAY1, "country": "US", "clicks": 6},
            ],
        ),
        (
            "click_domain_monthly",
            [
                {"month": MONTH1, "domain": "example.invalid", "clicks": 5},
                {"month": MONTH1, "domain": "example.invalid", "clicks": 6},
            ],
        ),
    ):
        with pytest.raises(BlogAdapterError, match="repeats an earlier key"):
            adapt_blog_export({"version": 1, "tables": {table: rows}})


def test_row_cap_and_merged_sum_overflow_are_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from reach_around.funnel import blog_adapter
    from reach_around.funnel.export import MAX_INT

    monkeypatch.setattr(blog_adapter, "MAX_BLOG_ROWS", 2)
    with pytest.raises(BlogAdapterError, match="more than 2 rows"):
        adapt_blog_export(
            {
                "version": 1,
                "tables": {
                    "view_daily": [
                        blog_view_row(page="/a/"),
                        blog_view_row(page="/b/"),
                    ],
                    "view_dim_daily": [blog_dim_row()],
                },
            }
        )

    with pytest.raises(BlogAdapterError, match="out of range"):
        adapt_blog_export(
            {
                "version": 1,
                "tables": {
                    "view_daily": [
                        blog_view_row(country="", views=MAX_INT),
                        blog_view_row(country="ZZ", views=1),
                    ]
                },
            }
        )
