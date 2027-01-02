# SPDX-License-Identifier: Apache-2.0
"""Media kit funnel page (#336): 30-day minimum window, privacy constraints, zero JS.

Everything here is synthetic: fake creator, synthetic D1 export rows, and fake
countries/sources. Tests verify both the floored JSON validator/view builder and
the rendered ``kit/funnel/index.html`` page built by ``build_site`` and the CLI.
"""

from __future__ import annotations

import json
import os
import re
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from test_kit_build import gated_doc, kit_doc, make_config

from reach_around.cli import main as cli_main
from reach_around.funnel.export import Export
from reach_around.funnel.report import FLOOR, build_report
from reach_around.kit.funnel import (
    FUNNEL_PAGE,
    MAX_COUNT,
    MAX_FUNNEL_REPORT_BYTES,
    MIN_WINDOW_DAYS,
    KitFunnelError,
    build_kit_funnel_view,
    check_funnel_page_html,
    load_kit_funnel,
)
from reach_around.site.build import build_site
from reach_around.site.kit import public_paths


def _make_export(days: int = 30, start: date = date(2026, 10, 1)) -> Export:
    """Build a synthetic D1 export spanning ``days`` UTC days."""
    view_daily: list[dict[str, Any]] = []
    view_geo_daily: list[dict[str, Any]] = []
    click_events: list[dict[str, Any]] = []
    for offset in range(days):
        day_d = start + timedelta(days=offset)
        day = day_d.isoformat()
        ts = int(
            datetime(day_d.year, day_d.month, day_d.day, 12, 0, tzinfo=UTC).timestamp()
            * 1000
        )
        view_daily.append(
            {
                "day": day,
                "site": "links",
                "page": "/",
                "src_kind": "r",
                "src": "youtube",
                "bot_class": "h",
                "views": 10,
            }
        )
        view_daily.append(
            {
                "day": day,
                "site": "links",
                "page": "/support/",
                "src_kind": "d",
                "src": "",
                "bot_class": "h",
                "views": 5,
            }
        )
        view_geo_daily.append(
            {
                "day": day,
                "site": "links",
                "country": "US",
                "region": "ExampleState",
                "city": "ExampleCity",
                "bot_class": "h",
                "views": 10,
            }
        )
        view_geo_daily.append(
            {
                "day": day,
                "site": "links",
                "country": "CA",
                "region": "ExampleProvince",
                "city": "SampleTown",
                "bot_class": "h",
                "views": 5,
            }
        )
        for _ in range(3):
            click_events.append(
                {
                    "ts": ts,
                    "site": "links",
                    "link_id": "main-link",
                    "destination_kind": "link",
                    "src": "youtube",
                }
            )
    # Add one small source (3 views total) to exercise other_below_floor,
    # with matching geography views so view_geo_daily matches view_daily (453).
    view_daily.append(
        {
            "day": start.isoformat(),
            "site": "links",
            "page": "/",
            "src_kind": "r",
            "src": "tiny-ref",
            "bot_class": "h",
            "views": 3,
        }
    )
    view_geo_daily.append(
        {
            "day": start.isoformat(),
            "site": "links",
            "country": "US",
            "region": "ExampleState",
            "city": "ExampleCity",
            "bot_class": "h",
            "views": 3,
        }
    )
    return Export(
        present={"view_daily", "view_geo_daily", "click_events"},
        view_daily=view_daily,
        view_geo_daily=view_geo_daily,
        click_events=click_events,
    )


def _sample_report(days: int = 30, geo: str = "country") -> dict[str, Any]:
    export = _make_export(days=days)
    start = date(2026, 10, 1)
    end = start + timedelta(days=days - 1)
    return build_report(
        export,
        site="links",
        since=start.isoformat(),
        until=end.isoformat(),
        geo=geo,
    )


def _write_json(path: Path, payload: dict[str, Any]) -> Path:
    path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    return path


def test_build_funnel_view_from_30_day_floored_report() -> None:
    report = _sample_report(days=30)
    view = build_kit_funnel_view(report, as_of=date(2026, 11, 1))
    assert view.window_days == 30
    assert view.window_since == "2026-10-01"
    assert view.window_until == "2026-10-30"
    assert view.as_of == "2026-11-01"
    assert view.floor == FLOOR
    assert view.page_views == 453
    assert view.clicks == 90
    assert view.clicks_per_100_views == round(90 * 100 / 453, 1)
    assert view.clicks_per_100_capped is False
    # Sources: youtube (300) was folded with tiny-ref (3) by complementary suppression,
    # leaving (direct) (150) shown and other_below_floor=303.
    assert view.sources.state == "ok"
    assert any(
        row.label == "(direct)" and row.views == 150 for row in view.sources.rows
    )
    assert view.sources.other_below_floor == 303
    assert view.sources.other_share_percent is not None
    # Top landings
    assert view.landings.state == "ok"
    assert [row.label for row in view.landings.rows] == ["/", "/support/"]
    # Country level only
    assert view.countries.state == "ok"
    assert [row.label for row in view.countries.rows] == ["US", "CA"]


def test_as_of_defaults_to_window_until() -> None:
    report = _sample_report(days=30)
    view = build_kit_funnel_view(report)
    assert view.as_of == "2026-10-30"


def test_refuses_window_under_30_days() -> None:
    report = _sample_report(days=MIN_WINDOW_DAYS - 1)
    with pytest.raises(KitFunnelError, match="at least 30 days"):
        build_kit_funnel_view(report)


def test_refuses_7_day_and_unbounded_windows() -> None:
    short = _sample_report(days=7)
    with pytest.raises(KitFunnelError, match="at least 30 days"):
        build_kit_funnel_view(short)

    unbounded = _sample_report(days=30)
    unbounded["window"] = {"since": None, "until": None}
    with pytest.raises(KitFunnelError, match="fixed window"):
        build_kit_funnel_view(unbounded)


def test_refuses_as_of_before_window_end() -> None:
    report = _sample_report(days=30)
    with pytest.raises(KitFunnelError, match="as_of"):
        build_kit_funnel_view(report, as_of=date(2026, 10, 29))


def test_refuses_per_day_series_under_7_days() -> None:
    report = _sample_report(days=30)
    report["daily"]["days"] = report["daily"]["days"][:6]
    with pytest.raises(KitFunnelError, match="per-day series under 7 days"):
        build_kit_funnel_view(report)


def test_allows_empty_daily_series_from_released_month() -> None:
    report = _sample_report(days=31)
    report["release"] = {
        "period": "month",
        "offset": 0,
        "start": "2026-10-01",
        "end": "2026-10-31",
    }
    report.pop("window", None)
    report["period"] = {"since": "2026-10-01", "until": "2026-10-31"}
    report["daily"] = {
        "timezone": "UTC",
        "views_state": "not_released",
        "clicks_state": "not_released",
        "days": [],
    }
    view = build_kit_funnel_view(report)
    assert view.window_days == 31


def test_refuses_february_released_month_under_30_days() -> None:
    report = _sample_report(days=30)
    report["release"] = {
        "period": "month",
        "offset": 0,
        "start": "2026-02-01",
        "end": "2026-02-28",
    }
    report.pop("window", None)
    report["period"] = {"since": "2026-02-01", "until": "2026-02-28"}
    report["daily"]["days"] = []
    with pytest.raises(KitFunnelError, match="at least 30 days"):
        build_kit_funnel_view(report)


@pytest.mark.parametrize("level", ["city", "region", "postal"])
def test_refuses_non_country_geography_level(level: str) -> None:
    report = _sample_report(days=30)
    report["geography"]["level"] = level
    with pytest.raises(KitFunnelError, match="country level only"):
        build_kit_funnel_view(report)


def test_refuses_city_label_smuggled_under_country_level() -> None:
    report = _sample_report(days=30)
    report["geography"]["level"] = "country"
    report["geography"]["rows"] = [
        {"label": "US / ExampleState / ExampleCity", "views": 50}
    ]
    with pytest.raises(KitFunnelError, match="country level only"):
        build_kit_funnel_view(report)


@pytest.mark.parametrize(
    "bad_key",
    [
        "cities",
        "city",
        "cross_property_uniques",
        "unique_visitors",
        "uniques",
        "deduplicated_uniques",
        "unique_people",
    ],
)
def test_refuses_forbidden_city_and_cross_property_unique_keys(bad_key: str) -> None:
    report = _sample_report(days=30)
    report["funnel"][bad_key] = 42
    with pytest.raises(KitFunnelError, match="not allowed"):
        build_kit_funnel_view(report)


def test_refuses_unfloored_values_everywhere() -> None:
    base = _sample_report(days=30)

    bad_floor = json.loads(json.dumps(base))
    bad_floor["floor"] = 4
    with pytest.raises(KitFunnelError, match="floor"):
        build_kit_funnel_view(bad_floor)

    bad_views = json.loads(json.dumps(base))
    bad_views["funnel"]["page_views"] = 4
    with pytest.raises(KitFunnelError, match="below the privacy floor"):
        build_kit_funnel_view(bad_views)

    bad_clicks = json.loads(json.dumps(base))
    bad_clicks["funnel"]["clicks"] = 1
    with pytest.raises(KitFunnelError, match="below the privacy floor"):
        build_kit_funnel_view(bad_clicks)

    bad_row = json.loads(json.dumps(base))
    bad_row["sources"]["rows"].append({"label": "small", "views": 3})
    with pytest.raises(KitFunnelError, match="below the privacy floor"):
        build_kit_funnel_view(bad_row)

    bad_other = json.loads(json.dumps(base))
    bad_other["pages"]["other_below_floor"] = 2
    with pytest.raises(KitFunnelError, match="below the privacy floor"):
        build_kit_funnel_view(bad_other)

    bad_ratio = json.loads(json.dumps(base))
    bad_ratio["funnel"]["clicks"] = None
    bad_ratio["funnel"]["clicks_per_100_views"] = 12.5
    with pytest.raises(KitFunnelError, match="clicks_per_100_views"):
        build_kit_funnel_view(bad_ratio)

    bad_bool = json.loads(json.dumps(base))
    bad_bool["funnel"]["clicks"] = True
    with pytest.raises(KitFunnelError, match="integer"):
        build_kit_funnel_view(bad_bool)


def test_clicks_per_100_views_caps_at_100() -> None:
    report = _sample_report(days=30)
    report["funnel"]["clicks"] = 600
    report["funnel"]["clicks_per_100_views"] = 132.5
    view = build_kit_funnel_view(report)
    assert view.clicks_per_100_views == 100.0
    assert view.clicks_per_100_capped is True


def test_file_loader_refuses_symlink_duplicate_keys_and_oversized(
    tmp_path: Path,
) -> None:
    report = _sample_report(days=30)
    real = _write_json(tmp_path / "real.json", report)
    link = tmp_path / "link.json"
    os.symlink(real, link)
    with pytest.raises(KitFunnelError, match="symbolic link"):
        load_kit_funnel(link)

    dup = tmp_path / "dup.json"
    dup.write_text('{"version": 1, "version": 1}', encoding="utf-8")
    with pytest.raises(KitFunnelError, match="duplicate"):
        load_kit_funnel(dup)

    big = tmp_path / "big.json"
    big.write_bytes(b" " * (MAX_FUNNEL_REPORT_BYTES + 1))
    with pytest.raises(KitFunnelError, match="too large"):
        load_kit_funnel(big)


def test_build_site_renders_accessible_zero_script_funnel_page(tmp_path: Path) -> None:
    report_path = _write_json(tmp_path / "funnel.json", _sample_report(days=30))
    config = make_config(
        gated_doc(),
        creator={"name": "Example Creator", "avatar": "https://cdn.example/avatar.png"},
    )
    out = tmp_path / "out"
    gated = tmp_path / "gated"
    assert FUNNEL_PAGE in public_paths(config, has_funnel_page=True)
    assert FUNNEL_PAGE not in public_paths(config, has_funnel_page=False)

    build_site(
        config,
        out,
        today=date(2026, 11, 2),
        gated_out=gated,
        funnel_report=report_path,
        funnel_as_of=date(2026, 11, 1),
    )

    funnel_html = (out / FUNNEL_PAGE).read_text(encoding="utf-8")
    kit_html = (out / "kit" / "index.html").read_text(encoding="utf-8")

    # Kit index links to funnel page
    assert 'href="funnel/"' in kit_html

    # Required content present
    assert '<time datetime="2026-11-01">2026-11-01</time>' in funnel_html
    assert "2026-10-01" in funnel_html
    assert "2026-10-30" in funnel_html
    assert "30 days" in funnel_html
    assert "Source share" in funnel_html
    assert "Top landings" in funnel_html
    assert "Click-through per 100 views" in funnel_html
    assert "Top countries" in funnel_html
    assert "(direct)" in funnel_html
    assert "/support/" in funnel_html
    assert "US" in funnel_html
    assert "CA" in funnel_html
    assert "No cross-property unique counts" in funnel_html
    assert "not unique people" in funnel_html

    # Privacy checks on rendered output: no city, no daily series, no em dash
    assert "ExampleCity" not in funnel_html
    assert "SampleTown" not in funnel_html
    assert "2026-10-15" not in funnel_html  # mid-window day never printed as series
    assert "\u2014" not in funnel_html

    # Zero third-party scripts/requests, zero inline styles, strict CSP
    check_funnel_page_html(funnel_html)
    assert "<script" not in funnel_html.lower()
    assert "challenges.cloudflare.com" not in funnel_html
    assert "cdn.example" not in funnel_html
    assert 'style="' not in funnel_html.lower()

    # Accessible landmarks & semantics (decorative progress bar + single percentage)
    assert '<main id="content"' in funnel_html
    assert '<caption class="sr-only">' in funnel_html
    assert 'scope="col"' in funnel_html
    assert "<progress " in funnel_html
    assert 'aria-hidden="true"' in funnel_html
    assert 'class="kit-share-bar"' in funnel_html
    assert "kit-bar-row" not in funnel_html

    # _headers does not relax CSP for /kit/funnel/ (only revalidate Cache-Control)
    blocks: dict[str, dict[str, str]] = {}
    current: dict[str, str] | None = None
    for line in (out / "_headers").read_text(encoding="utf-8").splitlines():
        if not line:
            current = None
        elif not line.startswith(" "):
            current = blocks.setdefault(line, {})
        elif current is not None and ":" in line:
            name, _, value = line.strip().partition(":")
            current[name] = value.strip()
    assert "Content-Security-Policy" not in blocks.get("/kit/funnel/", {})
    assert "challenges.cloudflare.com" not in str(blocks.get("/kit/funnel/", {}))


def test_html_escaping_of_untrusted_labels(tmp_path: Path) -> None:
    report = _sample_report(days=30)
    report["sources"]["rows"] = [{"label": "<script>alert(1)</script>", "views": 100}]
    report["sources"]["other_below_floor"] = 0
    report_path = _write_json(tmp_path / "funnel.json", report)
    config = make_config(kit_doc(), features={})
    out = tmp_path / "out"
    build_site(config, out, today=date(2026, 11, 2), funnel_report=report_path)
    funnel_html = (out / FUNNEL_PAGE).read_text(encoding="utf-8")
    assert "<script>alert(1)</script>" not in funnel_html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in funnel_html
    check_funnel_page_html(funnel_html)


def test_cli_build_with_funnel_report_and_refusals(tmp_path: Path) -> None:
    cfg = tmp_path / "site.yaml"
    cfg.write_text(
        """version: 1
creator:
  name: Example Creator
tabs:
  - id: main
    title: Main
    blocks:
      - id: o
        title: Example
        url: https://example.com/
kit:
  title: Example Media Kit
  about: Synthetic creator kit.
  metrics:
    - platform: youtube
      label: Subscribers
      value: 1000
      as_of: 2026-10-30
""",
        encoding="utf-8",
    )
    report_path = _write_json(tmp_path / "funnel.json", _sample_report(days=30))
    out = tmp_path / "out"
    rc = cli_main(
        [
            "build",
            "--config",
            str(cfg),
            "--out",
            str(out),
            "--funnel-report",
            str(report_path),
            "--funnel-as-of",
            "2026-11-01",
        ]
    )
    assert rc == 0
    assert (out / FUNNEL_PAGE).is_file()
    assert "2026-11-01" in (out / FUNNEL_PAGE).read_text(encoding="utf-8")

    # Refuses --funnel-report inside --out
    inside = out / "funnel.json"
    _write_json(inside, _sample_report(days=30))
    rc_bad = cli_main(
        [
            "build",
            "--config",
            str(cfg),
            "--out",
            str(out),
            "--funnel-report",
            str(inside),
        ]
    )
    assert rc_bad == 1

    # Refuses --funnel-as-of without --funnel-report
    rc_orphan = cli_main(
        [
            "build",
            "--config",
            str(cfg),
            "--out",
            str(tmp_path / "out2"),
            "--funnel-as-of",
            "2026-11-01",
        ]
    )
    assert rc_orphan == 1


def test_file_loader_refuses_fifo_without_blocking(tmp_path: Path) -> None:
    fifo = tmp_path / "pipe.json"
    os.mkfifo(fifo)
    with pytest.raises(KitFunnelError, match="regular file"):
        load_kit_funnel(fifo)


def test_refuses_arbitrary_city_name_under_country_level() -> None:
    report = _sample_report(days=30)
    report["geography"]["level"] = "country"
    report["geography"]["rows"] = [{"label": "Seattle", "views": 10}]
    with pytest.raises(KitFunnelError, match="country level only"):
        build_kit_funnel_view(report)


def test_file_loader_refuses_deep_recursion_and_nan_constants(tmp_path: Path) -> None:
    deep_list = tmp_path / "deep-list.json"
    deep_list.write_text("[" * 5000 + "]" * 5000, encoding="utf-8")
    with pytest.raises(KitFunnelError):
        load_kit_funnel(deep_list)

    deep_obj = tmp_path / "deep-obj.json"
    deep_obj.write_text('{"a":' * 2000 + "1" + "}" * 2000, encoding="utf-8")
    with pytest.raises(KitFunnelError):
        load_kit_funnel(deep_obj)

    nan_file = tmp_path / "nan.json"
    base = json.dumps(_sample_report(days=30))
    nan_text = base[:-1] + ', "unused_metric": NaN}'
    nan_file.write_text(nan_text, encoding="utf-8")
    with pytest.raises(KitFunnelError, match="invalid JSON constant"):
        load_kit_funnel(nan_file)


@pytest.mark.parametrize(
    "snippet",
    [
        '<img srcset="local.png 1x, https://example.com/track 2x" alt="">',
        '<img srcset="local.png 1x, //example.com/track 2x" alt="">',
        '<img srcset="local.png 1x, data:image/png;base64,AAAA 2x" alt="">',
        "<style>body{color:red}</style>",
        '<iframe src="/other/"></iframe>',
        '<object data="/other/"></object>',
        '<embed src="/other/">',
        '<base href="https://example.com/">',
    ],
)
def test_funnel_html_guard_refuses_multi_srcset_and_forbidden_tags(
    snippet: str,
) -> None:
    with pytest.raises(KitFunnelError):
        check_funnel_page_html(f"<html><body>{snippet}</body></html>")


def test_refuses_bot_included_counted_classes() -> None:
    report = _sample_report(days=30)
    report["counted_classes"] = ["a", "h", "s", "v"]
    with pytest.raises(KitFunnelError, match="counted_classes"):
        build_kit_funnel_view(report)


def test_refuses_datetime_as_of() -> None:
    report = _sample_report(days=30)
    with pytest.raises(KitFunnelError, match="date, not a datetime"):
        build_kit_funnel_view(report, as_of=datetime(2026, 11, 1, 12, 0, tzinfo=UTC))


@pytest.mark.parametrize(
    ("section", "row_label"),
    [
        ("sources", "(direct)"),
        ("pages", "/"),
        ("geography", "US"),
    ],
)
def test_refuses_residual_remainder_below_floor(section: str, row_label: str) -> None:
    report = _sample_report(days=30)
    report["funnel"]["page_views"] = 6
    report["funnel"]["clicks"] = 0
    report["funnel"]["clicks_per_100_views"] = 0.0
    for key, label in (("sources", "(direct)"), ("pages", "/"), ("geography", "US")):
        report[key]["rows"] = [{"label": label, "views": 6}]
        report[key]["other_below_floor"] = 0
    # Subtracting single row of 5 from page_views=6 exposes a remainder of 1 < floor.
    report[section]["rows"] = [{"label": row_label, "views": 5}]
    with pytest.raises(KitFunnelError, match="residual remainder"):
        build_kit_funnel_view(report)


def test_refuses_breakdown_sum_exceeding_page_views() -> None:
    report = _sample_report(days=30)
    report["sources"]["rows"] = [{"label": "(direct)", "views": 999}]
    report["sources"]["other_below_floor"] = 0
    with pytest.raises(KitFunnelError, match="exceed funnel.page_views"):
        build_kit_funnel_view(report)


@pytest.mark.parametrize(
    "snippet",
    [
        '<img src="\\\\example.com/pixel" alt="">',
        '<img srcset="local.png 1x, \\\\example.com/p 2x" alt="">',
        '<img src="ht\ttp://example.com/pixel" alt="">',
        '<form action="https://example.com/post"></form>',
    ],
)
def test_funnel_html_guard_refuses_backslash_and_control_char_urls(
    snippet: str,
) -> None:
    with pytest.raises(KitFunnelError):
        check_funnel_page_html(f"<html><body>{snippet}</body></html>")


def test_refuses_missing_counted_classes() -> None:
    report = _sample_report(days=30)
    report.pop("counted_classes", None)
    with pytest.raises(KitFunnelError, match="counted_classes"):
        build_kit_funnel_view(report)


def test_refuses_oversized_400_digit_integer_count(tmp_path: Path) -> None:
    report = _sample_report(days=30)
    report["funnel"]["clicks"] = 10**400
    report_path = _write_json(tmp_path / "huge.json", report)
    with pytest.raises(KitFunnelError, match="maximum allowed count"):
        load_kit_funnel(report_path)

    huge_ratio = _sample_report(days=30)
    huge_ratio["funnel"]["clicks_per_100_views"] = 10**400
    ratio_path = _write_json(tmp_path / "huge-ratio.json", huge_ratio)
    with pytest.raises(KitFunnelError, match="maximum allowed value"):
        load_kit_funnel(ratio_path)


@pytest.mark.parametrize(
    "snippet",
    [
        '<svg><image href="https://example.com/pixel"></image></svg>',
        '<svg><use xlink:href="https://example.com/sprite.svg#a"></use></svg>',
        '<meta http-equiv="refresh" content="0;url=https://example.com/">',
    ],
)
def test_funnel_html_guard_refuses_svg_remote_href_and_meta_refresh(
    snippet: str,
) -> None:
    with pytest.raises(KitFunnelError):
        check_funnel_page_html(f"<html><head>{snippet}</head><body></body></html>")


@pytest.mark.parametrize("section", ["sources", "pages", "geography"])
def test_refuses_ok_breakdown_when_page_views_withheld(section: str) -> None:
    report = _sample_report(days=30)
    report["funnel"]["page_views"] = None
    report["funnel"]["clicks_per_100_views"] = None
    for key in ("sources", "pages", "geography"):
        if key != section:
            report[key]["state"] = "withheld"
            report[key]["rows"] = []
            report[key]["other_below_floor"] = 0
            report[key]["more_rows"] = 0
    with pytest.raises(
        KitFunnelError, match="cannot be 'ok' when funnel.page_views is withheld"
    ):
        build_kit_funnel_view(report)


def test_allows_non_ok_breakdowns_when_page_views_withheld() -> None:
    report = _sample_report(days=30)
    report["funnel"]["page_views"] = None
    report["funnel"]["clicks_per_100_views"] = None
    report["sources"].update(
        state="withheld", rows=[], other_below_floor=0, more_rows=0
    )
    report["pages"].update(
        state="not_in_export", rows=[], other_below_floor=0, more_rows=0
    )
    report["geography"].update(
        state="withheld", rows=[], other_below_floor=0, more_rows=0
    )
    view = build_kit_funnel_view(report)
    assert view.page_views is None
    assert view.sources.state == "withheld"
    assert view.sources.rows == ()
    assert view.landings.state == "not_in_export"
    assert view.landings.rows == ()
    assert view.countries.state == "withheld"
    assert view.countries.rows == ()


@pytest.mark.parametrize(
    ("bad_ratio", "match"),
    [
        (1e300, "maximum allowed value"),
        (float(MAX_COUNT) + 1.0, "maximum allowed value"),
        (float("inf"), "finite"),
        (float("nan"), "finite"),
        (-0.5, "non-negative"),
    ],
)
def test_refuses_oversized_and_non_finite_float_clicks_per_100_views(
    bad_ratio: float, match: str
) -> None:
    report = _sample_report(days=30)
    report["funnel"]["clicks_per_100_views"] = bad_ratio
    with pytest.raises(KitFunnelError, match=match):
        build_kit_funnel_view(report)


def test_funnel_page_omits_remote_theme_background_url(tmp_path: Path) -> None:
    report_path = _write_json(tmp_path / "funnel.json", _sample_report(days=30))
    config = make_config(
        kit_doc(),
        features={},
        theme={
            "background": "https://cdn.example/bg.jpg",
            "colors": {"accent": "#ff0000"},
        },
    )
    out = tmp_path / "out"
    build_site(config, out, today=date(2026, 11, 2), funnel_report=report_path)

    kit_html = (out / "kit" / "index.html").read_text(encoding="utf-8")
    funnel_html = (out / FUNNEL_PAGE).read_text(encoding="utf-8")
    check_funnel_page_html(funnel_html)
    assert "cdn.example" not in funnel_html

    kit_theme_match = re.search(r'href="\.\./(static/theme\.[0-9a-f]+\.css)"', kit_html)
    assert kit_theme_match is not None
    kit_theme_css = (out / kit_theme_match.group(1)).read_text(encoding="utf-8")
    assert "https://cdn.example/bg.jpg" in kit_theme_css

    funnel_theme_match = re.search(
        r'href="\.\./\.\./(static/theme-local\.[0-9a-f]+\.css)"', funnel_html
    )
    assert funnel_theme_match is not None
    assert kit_theme_match.group(1) not in funnel_html
    funnel_theme_css = (out / funnel_theme_match.group(1)).read_text(encoding="utf-8")
    assert "https://" not in funnel_theme_css
    assert "cdn.example" not in funnel_theme_css
    assert "--ra-color-accent: #ff0000;" in funnel_theme_css


@pytest.mark.parametrize(
    "snippet",
    [
        '<link rel="preload" as="image" imagesrcset="https://tracker.example/p 1x">',
        (
            '<link rel="preload" as="image" '
            'imagesrcset="local.png 1x, https://tracker.example/p 2x">'
        ),
        '<link rel="preload" as="image" imagesrcset="//tracker.example/p 1x">',
        '<img src="local.png" attributionsrc="https://tracker.example/r" alt="">',
        '<a href="/kit/" attributionsrc="local https://tracker.example/r">Kit</a>',
        '<table background="https://tracker.example/bg.png"></table>',
    ],
)
def test_funnel_html_guard_refuses_imagesrcset_and_url_list_attributes(
    snippet: str,
) -> None:
    with pytest.raises(KitFunnelError):
        check_funnel_page_html(f"<html><head></head><body>{snippet}</body></html>")


@pytest.mark.parametrize(
    "css_body",
    [
        ':root { --ra-bg-image: url("https://cdn.example/bg.jpg"); }',
        "@import url('/static/other.css');",
        ':root { --ra-bg-image: \\75 rl("https://cdn.example/bg.jpg"); }',
        ':root { --ra-bg-image: url("//cdn.example/bg.jpg"); }',
        'body { background:url("ht\\\ntps://tracker.example/pixel"); }',
        'body { background:url("ht\\\r\ntps://tracker.example/pixel"); }',
        'body { background:url("ht\\\rtps://tracker.example/pixel"); }',
        'body { background:url("ht\\\ftps://tracker.example/pixel"); }',
    ],
)
def test_funnel_html_guard_refuses_linked_stylesheet_with_remote_url(
    css_body: str,
) -> None:
    html_text = (
        '<html><head><link rel="stylesheet" href="../../static/theme.abc.css">'
        "</head><body></body></html>"
    )
    files = {Path("static/theme.abc.css"): css_body.encode("utf-8")}
    with pytest.raises(KitFunnelError, match="linked stylesheet"):
        check_funnel_page_html(html_text, files=files)


def test_build_site_refuses_override_funnel_template_linking_remote_theme_css(
    tmp_path: Path,
) -> None:
    report_path = _write_json(tmp_path / "funnel.json", _sample_report(days=30))
    overrides = tmp_path / "overrides"
    (overrides / "templates").mkdir(parents=True)
    (overrides / "templates" / "kit_funnel.html").write_text(
        '<!doctype html><html lang="en"><head>'
        '<link rel="stylesheet" href="{{ root }}{{ asset(\'static/theme.css\') }}">'
        '</head><body><main id="content"><h1>Funnel</h1></main></body></html>',
        encoding="utf-8",
    )
    config = make_config(
        kit_doc(),
        features={},
        theme={
            "background": "https://cdn.example/bg.jpg",
            "colors": {"accent": "#ff0000"},
        },
    )
    out = tmp_path / "out"
    with pytest.raises(KitFunnelError, match="linked stylesheet"):
        build_site(
            config,
            out,
            today=date(2026, 11, 2),
            overrides=overrides,
            funnel_report=report_path,
        )
