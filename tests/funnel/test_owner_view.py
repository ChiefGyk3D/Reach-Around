# SPDX-License-Identifier: Apache-2.0
"""Aggregate Audience Overview block in the unified owner report (#411).

Synthetic data only. No network, no Cloudflare, no personal data, no secret.
"""

from __future__ import annotations

import csv
import io
import json
import re
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from reach_around.cli import main
from reach_around.counts.history import History, Record, append_records
from reach_around.funnel.csvout import csv_files, owner_csv_files
from reach_around.funnel.export import load_exports
from reach_around.funnel.htmlout import render_html
from reach_around.funnel.owner import (
    audience_overview,
    audience_overview_lines,
    owner_view,
    render_audience_overview_markdown,
)
from reach_around.funnel.report import build_report, render_text
from reach_around.funnel.social import build_social

TODAY = date(2026, 11, 10)
NOW = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)


def _ts(day: date) -> int:
    return int(
        datetime(day.year, day.month, day.day, 12, tzinfo=UTC).timestamp() * 1000
    )


def _rec(
    platform: str,
    day: date,
    value: int,
    *,
    metric: str = "followers",
    source: str = "api",
    era: str | None = None,
    note: str | None = None,
    api_provider: str | None = None,
) -> Record:
    return Record(
        platform=platform,
        metric=metric,
        value=value,
        as_of_utc=f"{day.isoformat()}T09:00:00Z",
        source=source,
        run_id="refresh-test",
        era=era,
        note=note,
        api_provider=api_provider,
    )


def _traffic_tables(
    views: int = 200,
    clicks: int = 40,
    *,
    include_views: bool = True,
    include_clicks: bool = True,
    coverage: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    tables: dict[str, Any] = {}
    if include_views:
        tables["view_daily"] = (
            [
                {
                    "site": "links",
                    "day": "2026-11-09",
                    "page": "home",
                    "src_kind": "d",
                    "src": "",
                    "country": "US",
                    "bot_class": "h",
                    "views": views,
                }
            ]
            if views > 0
            else []
        )
    if include_clicks:
        tables["click_events"] = [
            {"site": "links", "ts": _ts(date(2026, 11, 9)), "link_id": "twitch"}
            for _ in range(clicks)
        ]
    if coverage is not None:
        tables["analytics_coverage"] = coverage
    return tables


def _build_unified_report(
    tmp_path: Path,
    *,
    records: list[Record] | None = None,
    tables: dict[str, Any] | None = None,
    floor: int = 5,
    zone: str | None = None,
) -> dict[str, Any]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    export_path = tmp_path / "export.json"
    export_path.write_text(
        json.dumps({"tables": _traffic_tables() if tables is None else tables}),
        encoding="utf-8",
    )
    report = build_report(load_exports([export_path]), days=7, floor=floor)
    if records is not None:
        report["social"] = build_social(
            History(tuple(records)),
            cutover=None,
            today=TODAY,
            zone=zone,
        )
    return report


def test_audience_overview_combines_platforms_traffic_and_ratios(
    tmp_path: Path,
) -> None:
    records = [
        _rec("bluesky", TODAY, 1000, metric="followers", source="api"),
        _rec(
            "youtube",
            TODAY - timedelta(days=2),
            3000,
            metric="subscribers",
            source="api",
            api_provider="youtube_data_api",
        ),
        _rec(
            "linkedin",
            TODAY - timedelta(days=35),
            1000,
            metric="followers",
            source="hand_kept",
        ),
        _rec("discord", TODAY, 400, metric="members", source="api"),
    ]
    report = _build_unified_report(
        tmp_path,
        records=records,
        tables=_traffic_tables(views=250, clicks=50),
    )

    view = owner_view(report)
    overview = view["audience_overview"]

    assert overview["state"] == "ok"
    assert overview["floor"] == 5

    by_key = {(r["platform"], r["metric"]): r for r in overview["platforms"]}
    assert set(by_key) == {
        ("bluesky", "followers"),
        ("youtube", "subscribers"),
        ("linkedin", "followers"),
        ("discord", "members"),
    }

    assert by_key[("bluesky", "followers")]["value"] == 1000
    assert by_key[("bluesky", "followers")]["as_of_date"] == "2026-11-10"
    assert by_key[("bluesky", "followers")]["source_label"] == "API"
    assert by_key[("bluesky", "followers")]["stale"] is False
    assert by_key[("bluesky", "followers")]["views_per_1000"] == 250.0

    assert by_key[("youtube", "subscribers")]["value"] == 3000
    assert by_key[("youtube", "subscribers")]["as_of_date"] == "2026-11-08"
    assert by_key[("youtube", "subscribers")]["source_label"] == "API"
    assert by_key[("youtube", "subscribers")]["stale"] is False
    assert by_key[("youtube", "subscribers")]["views_per_1000"] == 83.3

    assert by_key[("linkedin", "followers")]["value"] == 1000
    assert by_key[("linkedin", "followers")]["source_label"] == "hand-kept"
    assert by_key[("linkedin", "followers")]["stale"] is True
    assert by_key[("linkedin", "followers")]["stale_days"] == 35

    # Discord members stay separate from the follower total.
    assert by_key[("discord", "members")]["kind"] == "community"
    assert by_key[("discord", "members")]["value"] == 400
    assert by_key[("discord", "members")]["views_per_1000"] is None

    # Combined follower base: 1000 + 3000 + 1000 = 5000 (Discord excluded).
    combined = overview["combined_followers"]
    assert combined["state"] == "ok"
    assert combined["value"] == 5000
    assert combined["platform_count"] == 3
    assert combined["largest_single"] == 3000
    assert combined["any_stale"] is True

    comm = overview["community_members"]
    assert comm["state"] == "ok"
    assert comm["value"] == 400
    assert comm["platform_count"] == 1

    # Floored link-page traffic beside audience counts.
    assert overview["traffic"]["page_views"]["value"] == 250
    assert overview["traffic"]["clicks"]["value"] == 50
    assert overview["traffic"]["click_rate"]["value"] == 20.0

    # Derived ratios: 250 * 1000 / 5000 = 50.0; 50 * 1000 / 5000 = 10.0.
    ratios = overview["ratios"]
    assert ratios["views_per_1000_followers"]["state"] == "ok"
    assert ratios["views_per_1000_followers"]["value"] == 50.0
    assert ratios["clicks_per_1000_followers"]["state"] == "ok"
    assert ratios["clicks_per_1000_followers"]["value"] == 10.0


def test_platform_with_both_followers_and_subscribers_is_not_double_counted(
    tmp_path: Path,
) -> None:
    records = [
        _rec("twitch", TODAY, 2000, metric="followers", source="api"),
        _rec("twitch", TODAY, 150, metric="subscribers", source="hand_kept"),
        _rec(
            "youtube",
            TODAY,
            3000,
            metric="subscribers",
            source="api",
            api_provider="youtube_data_api",
        ),
    ]
    report = _build_unified_report(tmp_path, records=records)
    overview = audience_overview(report)

    assert len(overview["platforms"]) == 3
    # Combined follower base counts Twitch followers (2000) + YouTube
    # subscribers (3000), not Twitch followers + Twitch subscribers together.
    assert overview["combined_followers"]["value"] == 5000
    assert overview["combined_followers"]["platform_count"] == 2


def test_missing_data_is_not_available_never_zero(tmp_path: Path) -> None:
    # No social history at all, and missing view_daily/click_events tables.
    report = _build_unified_report(
        tmp_path,
        records=None,
        tables={"kit_events": []},
    )
    overview = audience_overview(report)

    assert overview["state"] == "not_available"
    assert overview["platforms"] == []
    assert overview["combined_followers"]["state"] == "not_available"
    assert overview["combined_followers"]["value"] is None
    assert overview["combined_followers"]["display"] == "not available"
    assert overview["traffic"]["page_views"]["state"] == "not_in_export"
    assert overview["traffic"]["page_views"]["value"] is None
    assert overview["traffic"]["page_views"]["display"] == "not available"
    assert overview["ratios"]["views_per_1000_followers"]["state"] == "not_available"
    assert overview["ratios"]["views_per_1000_followers"]["value"] is None
    assert overview["ratios"]["views_per_1000_followers"]["display"] == "not available"

    md = render_audience_overview_markdown(overview)
    assert "not available" in md
    assert "0.0" not in md


def test_zero_followers_keeps_zero_and_ratios_stay_not_available(
    tmp_path: Path,
) -> None:
    records = [_rec("bluesky", TODAY, 0, metric="followers", source="api")]
    report = _build_unified_report(
        tmp_path,
        records=records,
        tables=_traffic_tables(views=100, clicks=20),
    )
    overview = audience_overview(report)

    row = overview["platforms"][0]
    assert row["state"] == "ok"
    assert row["value"] == 0
    assert row["display"] == "0"
    assert row["views_per_1000"] is None
    assert row["views_per_1000_state"] == "not_available"
    assert overview["combined_followers"]["state"] == "ok"
    assert overview["combined_followers"]["value"] == 0
    assert overview["ratios"]["views_per_1000_followers"]["state"] == "not_available"
    assert overview["ratios"]["views_per_1000_followers"]["value"] is None


def test_privacy_floor_hides_small_platform_and_withholds_combined_total(
    tmp_path: Path,
) -> None:
    records = [
        _rec("bluesky", TODAY, 1000, metric="followers", source="api"),
        _rec("mastodon", TODAY, 3, metric="followers", source="api"),
        _rec("matrix", TODAY, 4, metric="members", source="api"),
    ]
    report = _build_unified_report(
        tmp_path,
        records=records,
        tables=_traffic_tables(views=200, clicks=40),
    )
    overview = audience_overview(report)
    by_platform = {r["platform"]: r for r in overview["platforms"]}

    # Small counts are suppressed to "Under 5" and never appear as raw digits.
    assert by_platform["mastodon"]["state"] == "below_floor"
    assert by_platform["mastodon"]["value"] is None
    assert by_platform["mastodon"]["display"] == "Under 5"
    assert by_platform["mastodon"]["views_per_1000"] is None

    assert by_platform["matrix"]["state"] == "below_floor"
    assert by_platform["matrix"]["value"] is None
    assert by_platform["matrix"]["display"] == "Under 5"

    # Combined totals and combined ratios are withheld so subtraction cannot
    # isolate the hidden small cell.
    assert overview["combined_followers"]["state"] == "withheld"
    assert overview["combined_followers"]["value"] is None
    assert overview["community_members"]["state"] == "withheld"
    assert overview["community_members"]["value"] is None
    assert overview["ratios"]["views_per_1000_followers"]["state"] == "withheld"
    assert overview["ratios"]["views_per_1000_followers"]["value"] is None

    # Verify raw small counts do not appear in serialized HTML, Markdown, or text.
    page = render_html(owner_view(report), generated_at=NOW)
    md = render_audience_overview_markdown(overview)
    text = "\n".join(audience_overview_lines(overview))
    for rendered in (page, md, text):
        assert "Under 5" in rendered
        assert "1003" not in rendered
        assert "1,003" not in rendered


def test_raised_floor_applies_to_platform_counts_and_ratios(tmp_path: Path) -> None:
    records = [_rec("bluesky", TODAY, 8, metric="followers", source="api")]
    report = _build_unified_report(
        tmp_path,
        records=records,
        tables=_traffic_tables(views=50, clicks=20),
        floor=10,
    )
    overview = audience_overview(report)

    assert overview["floor"] == 10
    assert overview["platforms"][0]["state"] == "below_floor"
    assert overview["platforms"][0]["value"] is None
    assert overview["platforms"][0]["display"] == "Under 10"
    assert overview["combined_followers"]["state"] == "withheld"
    assert overview["ratios"]["views_per_1000_followers"]["value"] is None


def test_below_floor_traffic_withholds_derived_ratios(tmp_path: Path) -> None:
    records = [_rec("bluesky", TODAY, 1000, metric="followers", source="api")]
    report = _build_unified_report(
        tmp_path,
        records=records,
        tables=_traffic_tables(views=3, clicks=2),
    )
    overview = audience_overview(report)

    # When the only view row is under the floor, build_report withholds page views;
    # 2 clicks is directly below_floor ("Under 5"). Both withhold derived ratios.
    assert overview["traffic"]["page_views"]["state"] == "withheld"
    assert overview["traffic"]["page_views"]["value"] is None
    assert overview["traffic"]["clicks"]["state"] == "below_floor"
    assert overview["traffic"]["clicks"]["value"] is None
    assert overview["traffic"]["clicks"]["display"] == "Under 5"
    assert overview["ratios"]["views_per_1000_followers"]["state"] == "withheld"
    assert overview["ratios"]["views_per_1000_followers"]["value"] is None
    assert overview["ratios"]["clicks_per_1000_followers"]["state"] == "below_floor"
    assert overview["ratios"]["clicks_per_1000_followers"]["value"] is None
    assert overview["platforms"][0]["views_per_1000"] is None


def test_strict_privacy_excludes_imported_private_notes_and_personal_data(
    tmp_path: Path,
) -> None:
    private_note_url = "https://private.example.test/api?marker=redacted999"
    records = [
        _rec(
            "bluesky",
            TODAY,
            1200,
            metric="followers",
            source="api",
            note=f"fetched from {private_note_url}",
        ),
        _rec(
            "instagram",
            TODAY - timedelta(days=10),
            99999,
            metric="followers",
            source="imported",
        ),
        _rec(
            "youtube",
            TODAY,
            876543,
            metric="views_28d",
            source="api",
            api_provider="youtube_analytics",
        ),
        _rec(
            "instagram",
            TODAY,
            654321,
            metric="fdemo_age_25_34",
            source="api",
            api_provider="instagram_insights",
        ),
    ]
    report = _build_unified_report(
        tmp_path,
        records=records,
        tables=_traffic_tables(views=120, clicks=24),
    )
    overview = audience_overview(report)
    page = render_html(owner_view(report), generated_at=NOW)
    md = render_audience_overview_markdown(overview)
    text = "\n".join(audience_overview_lines(overview))
    csv_bytes = owner_csv_files(owner_view(report))["owner_audience_overview.csv"]
    bundle = "\n".join([json.dumps(overview), page, md, text, csv_bytes.decode()])

    # No imported Beacons numbers, no private analytics, no raw URL/note secrets.
    for forbidden in (
        "99999",
        "876543",
        "654321",
        "fdemo_age_25_34",
        "views_28d",
        "redacted999",
        "https://",
        "http://",
        "lead_id",
        "email",
    ):
        assert forbidden not in bundle, forbidden

    # Zero em dashes anywhere in rendered outputs.
    for rendered in (page, md, text, csv_bytes.decode()):
        assert "\u2014" not in rendered


def test_hostile_strings_are_escaped_in_html_markdown_and_csv(
    tmp_path: Path,
) -> None:
    report = _build_unified_report(
        tmp_path,
        records=[_rec("bluesky", TODAY, 500, metric="followers", source="api")],
    )
    view = owner_view(report)
    view["audience_overview"]["platforms"].append(
        {
            "platform": "=HYPERLINK(<script>alert(1)</script>|evil)",
            "metric": "followers",
            "kind": "audience",
            "value": 500,
            "state": "ok",
            "display": "500",
            "as_of_utc": "2026-11-10T09:00:00Z",
            "as_of_date": "2026-11-10",
            "as_of_display": None,
            "source": "hand_kept",
            "source_label": "hand-kept",
            "stale_days": 0,
            "stale": False,
            "stale_limit_days": 30,
            "corrected": False,
            "definition": "v1\ninjected|<img src=x onerror=1>",
            "era": None,
            "views_per_1000": 400.0,
            "views_per_1000_state": "ok",
        }
    )

    page = render_html(view, generated_at=NOW)
    assert "<script>" not in page
    assert "<img" not in page
    assert "&lt;script&gt;" in page
    assert "&lt;img" in page

    md = render_audience_overview_markdown(view["audience_overview"])
    table_lines = [line for line in md.splitlines() if line.startswith("|")]
    assert len(table_lines) >= 4
    # Every table row has the same unescaped pipe count (no newline/column break).
    col_counts = {len(re.findall(r"(?<!\\)\|", line)) for line in table_lines}
    assert col_counts == {8}
    assert r"\|evil" in md

    raw_csv = owner_csv_files(view)["owner_audience_overview.csv"].decode("utf-8")
    assert "'=HYPERLINK" in raw_csv
    assert "\n=HYPERLINK" not in raw_csv


def test_collection_gap_is_carried_into_audience_overview(tmp_path: Path) -> None:
    records = [_rec("bluesky", TODAY, 1000, metric="followers", source="api")]
    tables = _traffic_tables(
        views=100,
        clicks=20,
        coverage=[
            {"day": "2026-11-06", "hours": "o" * 24},
            {"day": "2026-11-07", "hours": "-" * 24},
            {"day": "2026-11-08", "hours": "o" * 24},
            {"day": "2026-11-09", "hours": "o" * 24},
        ],
    )
    report = _build_unified_report(tmp_path, records=records, tables=tables)
    overview = audience_overview(report)

    assert overview["traffic"]["spans_collection_gap"] is True
    assert any("collection gap" in n.lower() for n in overview["notes"])
    assert "collection gap" in render_audience_overview_markdown(overview).lower()
    assert "collection gap" in render_html(owner_view(report), generated_at=NOW).lower()


def test_html_layout_keeps_three_overview_tiles_and_is_self_contained(
    tmp_path: Path,
) -> None:
    records = [
        _rec("bluesky", TODAY, 1000, metric="followers", source="api"),
        _rec("discord", TODAY, 200, metric="members", source="hand_kept"),
    ]
    report = _build_unified_report(tmp_path, records=records)
    page = render_html(owner_view(report), generated_at=NOW)

    overview_start = page.index('<section class="report-overview')
    details_start = page.index('<div class="report-details')
    overview_html = page[overview_start:details_start]
    assert len(re.findall(r'class="[^"]*\bra-c-plate\b', overview_html)) == 3
    assert (
        '<h2 id="audience-overview-heading">Audience overview</h2>'
        in page[details_start:]
    )
    for forbidden in ("<script", "src=", "href=", "http:", "https:", "<img"):
        assert forbidden not in page, forbidden


def test_without_history_owner_view_and_csv_stay_unchanged(tmp_path: Path) -> None:
    report = _build_unified_report(tmp_path, records=None)
    view = owner_view(report)
    assert "audience_overview" not in view
    files = csv_files(report, generated_at=NOW)
    assert "owner_audience_overview.csv" not in files
    assert "Audience overview" not in render_text(report)
    assert "Audience overview" not in render_html(view, generated_at=NOW)


def test_cli_unified_report_writes_audience_overview_across_outputs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    export_path = tmp_path / "export.json"
    export_path.write_text(
        json.dumps({"tables": _traffic_tables(views=250, clicks=50)}),
        encoding="utf-8",
    )
    today = (datetime.now(UTC) - timedelta(hours=9)).date()
    hist_path = tmp_path / "social.jsonl"
    append_records(
        hist_path,
        [
            _rec("bluesky", today, 2000, metric="followers", source="api"),
            _rec("linkedin", today - timedelta(days=40), 500, source="hand_kept"),
            _rec("discord", today, 300, metric="members", source="api"),
            _rec(
                "youtube",
                today,
                500,
                metric="views_28d",
                source="api",
                api_provider="youtube_analytics",
            ),
        ],
    )

    html_path = tmp_path / "owner.html"
    csv_dir = tmp_path / "csv"
    code = main(
        [
            "report",
            "--input",
            str(export_path),
            "--history",
            str(hist_path),
            "--html",
            str(html_path),
            "--csv",
            str(csv_dir),
        ]
    )
    assert code == 0, capsys.readouterr().err
    capsys.readouterr()

    # JSON output carries audience_overview.
    code = main(
        [
            "report",
            "--input",
            str(export_path),
            "--history",
            str(hist_path),
            "--json",
        ]
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["audience_overview"]["combined_followers"]["value"] == 2500
    assert (
        payload["audience_overview"]["ratios"]["views_per_1000_followers"]["value"]
        == 100.0
    )

    # Text output carries Audience overview.
    code = main(
        [
            "report",
            "--input",
            str(export_path),
            "--history",
            str(hist_path),
        ]
    )
    assert code == 0
    text_out = capsys.readouterr().out
    assert "Audience overview" in text_out
    assert "bluesky" in text_out
    assert "stale" in text_out.lower()

    # HTML carries Audience overview and omits private analytics.
    html_text = html_path.read_text(encoding="utf-8")
    assert "Audience overview" in html_text
    assert "hand-kept" in html_text
    assert "views_28d" not in html_text

    # CSV writes owner_audience_overview.csv with matching values.
    rows = list(
        csv.DictReader(
            io.StringIO((csv_dir / "owner_audience_overview.csv").read_text())
        )
    )
    assert any(r["section"] == "platform" and r["platform"] == "bluesky" for r in rows)
    assert any(
        r["section"] == "ratio"
        and r["metric"] == "views_per_1000_followers"
        and r["value"] == "100.0"
        for r in rows
    )


def test_below_floor_click_rate_uses_privacy_floor_label_not_under_n(
    tmp_path: Path,
) -> None:
    records = [_rec("bluesky", TODAY, 1000, metric="followers", source="api")]
    report = _build_unified_report(
        tmp_path,
        records=records,
        tables=_traffic_tables(views=100, clicks=3),
        floor=5,
    )
    overview = audience_overview(report)

    assert overview["traffic"]["page_views"]["state"] == "ok"
    assert overview["traffic"]["page_views"]["value"] == 100
    assert overview["traffic"]["clicks"]["state"] == "below_floor"
    assert overview["traffic"]["clicks"]["display"] == "Under 5"
    assert overview["traffic"]["click_rate"]["state"] == "below_floor"
    assert overview["traffic"]["click_rate"]["value"] is None
    assert overview["traffic"]["click_rate"]["display"] == "below the privacy floor"

    text = "\n".join(audience_overview_lines(overview))
    md = render_audience_overview_markdown(overview)
    page = render_html(owner_view(report), generated_at=NOW)
    assert "Click rate: below the privacy floor" in text
    assert "Click rate: Under 5" not in text
    assert "- Click rate: below the privacy floor" in md
    assert '<td>Click rate</td><td class="n">below the privacy floor</td>' in page


def test_community_platform_with_members_and_followers_is_not_double_counted(
    tmp_path: Path,
) -> None:
    records = [
        _rec("discord", TODAY, 120, metric="followers", source="hand_kept"),
        _rec("discord", TODAY, 400, metric="members", source="api"),
        _rec("matrix", TODAY, 100, metric="members", source="api"),
        _rec("matrix", TODAY, 50, metric="subscribers", source="hand_kept"),
    ]
    report = _build_unified_report(tmp_path, records=records)
    overview = audience_overview(report)

    assert len(overview["platforms"]) == 4
    assert overview["community_members"]["state"] == "ok"
    assert overview["community_members"]["value"] == 500
    assert overview["community_members"]["platform_count"] == 2


def test_platform_ratio_cell_distinguishes_withheld_and_below_floor(
    tmp_path: Path,
) -> None:
    # Below floor platform count -> views_per_1000_state == "below_floor".
    below_report = _build_unified_report(
        tmp_path / "below",
        records=[
            _rec("bluesky", TODAY, 3, metric="followers", source="api"),
            _rec("discord", TODAY, 200, metric="members", source="api"),
        ],
        tables=_traffic_tables(views=100, clicks=20),
    )
    below_view = owner_view(below_report)
    below_overview = below_view["audience_overview"]
    below_md = render_audience_overview_markdown(below_overview)
    below_html = render_html(below_view, generated_at=NOW)

    bluesky_below_md = next(
        line for line in below_md.splitlines() if line.startswith("| bluesky |")
    )
    discord_below_md = next(
        line for line in below_md.splitlines() if line.startswith("| discord |")
    )
    assert bluesky_below_md.endswith("| below the privacy floor |")
    assert discord_below_md.endswith("| not available |")
    assert (
        '<tr><td>bluesky</td><td>followers</td><td class="n">Under 5</td>' in below_html
    )
    assert '<td class="n">below the privacy floor</td></tr>' in below_html

    # Withheld site page views -> views_per_1000_state == "withheld".
    withheld_report = _build_unified_report(
        tmp_path / "withheld",
        records=[_rec("bluesky", TODAY, 1000, metric="followers", source="api")],
        tables=_traffic_tables(views=3, clicks=2),
    )
    withheld_view = owner_view(withheld_report)
    withheld_overview = withheld_view["audience_overview"]
    withheld_md = render_audience_overview_markdown(withheld_overview)
    withheld_html = render_html(withheld_view, generated_at=NOW)

    bluesky_withheld_md = next(
        line for line in withheld_md.splitlines() if line.startswith("| bluesky |")
    )
    assert bluesky_withheld_md.endswith("| withheld |")
    assert '<td class="n">withheld</td></tr>' in withheld_html


def test_csv_preserves_capped_note_on_click_rate(tmp_path: Path) -> None:
    records = [_rec("bluesky", TODAY, 1000, metric="followers", source="api")]
    report = _build_unified_report(
        tmp_path / "plain",
        records=records,
        tables=_traffic_tables(views=20, clicks=30),
    )
    rows = list(
        csv.DictReader(
            io.StringIO(
                owner_csv_files(owner_view(report))[
                    "owner_audience_overview.csv"
                ].decode("utf-8")
            )
        )
    )
    rate_row = next(
        r for r in rows if r["section"] == "traffic" and r["metric"] == "click_rate"
    )
    assert rate_row["value"] == "100.0"
    assert rate_row["note"] == "capped"

    gap_tables = _traffic_tables(
        views=20,
        clicks=30,
        coverage=[
            {"day": "2026-11-06", "hours": "o" * 24},
            {"day": "2026-11-07", "hours": "-" * 24},
            {"day": "2026-11-08", "hours": "o" * 24},
            {"day": "2026-11-09", "hours": "o" * 24},
        ],
    )
    gap_report = _build_unified_report(
        tmp_path / "gap",
        records=records,
        tables=gap_tables,
    )
    gap_rows = list(
        csv.DictReader(
            io.StringIO(
                owner_csv_files(owner_view(gap_report))[
                    "owner_audience_overview.csv"
                ].decode("utf-8")
            )
        )
    )
    gap_rate_row = next(
        r for r in gap_rows if r["section"] == "traffic" and r["metric"] == "click_rate"
    )
    assert gap_rate_row["note"] == "capped; spans_collection_gap"


def test_audience_overview_lines_omits_utc_when_as_of_not_available(
    tmp_path: Path,
) -> None:
    report = _build_unified_report(
        tmp_path,
        records=[_rec("bluesky", TODAY, 1000, metric="followers", source="api")],
    )
    overview = audience_overview(report)
    overview["platforms"][0]["as_of_date"] = None
    overview["platforms"][0]["as_of_utc"] = None

    text = "\n".join(audience_overview_lines(overview))
    assert "not available UTC" not in text
    assert "(as of not available, API)" in text


def test_render_text_renders_prebuilt_audience_overview_without_social(
    tmp_path: Path,
) -> None:
    with_social = _build_unified_report(
        tmp_path / "src",
        records=[_rec("bluesky", TODAY, 1000, metric="followers", source="api")],
        tables=_traffic_tables(views=200, clicks=40),
    )
    prebuilt = audience_overview(with_social)

    report = _build_unified_report(
        tmp_path / "dst",
        records=None,
        tables=_traffic_tables(views=200, clicks=40),
    )
    assert "social" not in report
    report["audience_overview"] = prebuilt

    text = render_text(report)
    assert "Audience overview (aggregate, owner only)" in text
    assert "bluesky followers: 1000" in text
