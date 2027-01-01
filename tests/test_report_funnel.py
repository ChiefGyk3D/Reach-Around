# SPDX-License-Identifier: Apache-2.0
"""Funnel sections of ``reach-around report``: source by destination matrix,
ranked flows and country by destination (issues #331 and #409).

Synthetic exports only. The privacy property under test: a cell under the floor
cannot be recovered from any number the report prints."""

from __future__ import annotations

import csv
import hashlib
import io
import itertools
import json
import random
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from reach_around.cli import main
from reach_around.funnel.csvout import csv_files
from reach_around.funnel.export import ExportError, load_exports
from reach_around.funnel.htmlout import render_html
from reach_around.funnel.ledger import init_ledger
from reach_around.funnel.owner import owner_view
from reach_around.funnel.release import release_report
from reach_around.funnel.report import (
    REMAINDER,
    build_report,
    period_bounds,
    render_text,
)

DAY = "2026-11-02"  # a Monday
# the latest complete week is 2026-11-02 to 2026-11-08
AS_OF = date(2026, 11, 10)
TS = 1_793_577_600_000  # 2026-11-02 00:00 UTC


def src_rows(spec: dict[str, dict[str, int]], day: str = DAY) -> list[dict[str, Any]]:
    return [
        {"site": "links", "day": day, "link_id": link, "src": src, "clicks": n}
        for link, cells in spec.items()
        for src, n in cells.items()
    ]


def cc_rows(spec: dict[str, dict[str, int]], day: str = DAY) -> list[dict[str, Any]]:
    return [
        {"site": "links", "day": day, "link_id": link, "country": cc, "clicks": n}
        for link, cells in spec.items()
        for cc, n in cells.items()
    ]


def write(tmp_path: Path, tables: dict[str, Any]) -> Path:
    path = tmp_path / "export.json"
    path.write_text(json.dumps({"tables": tables}), encoding="utf-8")
    return path


_LEDGERS = itertools.count()


def add_evidence(
    export: Any, period: str, offset: int, as_of: date, site: str = "links"
) -> None:
    """Add what the Worker's seal and month log would show for a complete period."""
    start, end = period_bounds(period, offset, as_of)
    if period == "week":
        export.click_seal.extend(
            {
                "site": site,
                "day": (start + timedelta(days=n)).isoformat(),
                "sealed_at": 1,
            }
            for n in range(7)
        )
        export.present.add("click_seal")
    else:
        export.click_month_log.append(
            {
                "site": site,
                "month": start.isoformat()[:7],
                "rolled_at": 1,
                "exhausted_days": 0,
            }
        )
        export.present.add("click_month_log")


def released(
    tmp_path: Path, export: Any, *, period: str, offset: int = 0, **kw: Any
) -> dict[str, Any]:
    as_of = kw.pop("as_of")
    start, _ = period_bounds(period, offset, as_of)
    add_evidence(export, period, offset, as_of, kw.get("site", "links"))
    ledger = tmp_path / f"ledger-{period}-{start}-{next(_LEDGERS)}.jsonl"
    init_ledger(ledger)
    report, _status = release_report(
        export, ledger, period=period, offset=offset, as_of=as_of, **kw
    )
    return report


def report_of(
    tmp_path: Path,
    tables: dict[str, Any],
    period: str | None = "week",
    offset: int = 0,
    as_of: date = AS_OF,
    **kw: Any,
) -> dict[str, Any]:
    export = load_exports([write(tmp_path, tables)])
    if period is None:
        return build_report(export, as_of=as_of, **kw)
    return released(tmp_path, export, period=period, offset=offset, as_of=as_of, **kw)


def raw_clicks(spec: dict[str, int]) -> list[dict[str, Any]]:
    return [{"ts": TS, "link_id": link} for link, n in spec.items() for _ in range(n)]


def totals(spec: dict[str, dict[str, int]]) -> dict[str, int]:
    return {link: sum(cells.values()) for link, cells in spec.items()}


def test_matrix_and_country_table_print_whole_clean_destinations(
    tmp_path: Path,
) -> None:
    src = {
        "twitch": {"instagram": 12, "direct": 8},
        "kick": {"instagram": 9, "bluesky": 6},
    }
    cc = {"twitch": {"US": 14, "DE": 6}, "kick": {"US": 10, "ZZ": 5}}
    r = report_of(
        tmp_path,
        {
            "click_src_daily": src_rows(src),
            "click_country_daily": cc_rows(cc),
        },
    )
    m = r["click_matrix"]
    assert m["state"] == "ok"
    cells = {(c["source"], c["destination"]): c["clicks"] for c in m["cells"]}
    assert cells == {
        ("instagram", "twitch"): 12,
        ("direct", "twitch"): 8,
        ("instagram", "kick"): 9,
        ("bluesky", "kick"): 6,
    }
    assert m["ranked"][0] == {
        "label": "instagram -> twitch",
        "clicks": 12,
        "share": round(12 * 100 / 35, 1),
    }
    c = r["click_countries"]
    got = {(x["country"], x["destination"]): x["clicks"] for x in c["cells"]}
    # ZZ is printed as "other"
    assert got[("other", "kick")] == 5 and got[("US", "twitch")] == 14
    text = render_text(r)
    assert "Clicks by source and destination" in text
    assert "instagram -> twitch" in text
    assert "Clicks by country and destination" in text
    assert "not people" in text


def test_owner_funnel_ratios_use_only_printed_destination_clicks(
    tmp_path: Path,
) -> None:
    src = {
        "twitch": {"instagram": 12, "direct": 8},
        "kick": {"instagram": 9, "bluesky": 6},
    }
    report = report_of(tmp_path, {"click_src_daily": src_rows(src)})

    rows = owner_view(report)["source_by_destination"]["rows"]

    assert {
        (row["label"], row["destination"]): (row["clicks"], row["ratio"])
        for row in rows
    } == {
        ("bluesky", "kick"): (6, 40.0),
        ("instagram", "kick"): (9, 60.0),
        ("direct", "twitch"): (8, 40.0),
        ("instagram", "twitch"): (12, 60.0),
    }


def test_owner_html_has_a_count_only_funnel_section_with_ratios_not_rates(
    tmp_path: Path,
) -> None:
    report = report_of(
        tmp_path,
        {
            "click_src_daily": src_rows({"twitch": {"instagram": 12, "direct": 8}}),
            "click_country_daily": cc_rows({"twitch": {"US": 14, "DE": 6}}),
        },
    )

    page = render_html(
        owner_view(report), generated_at=datetime(2026, 11, 10, tzinfo=UTC)
    )
    start = page.index('<section class="funnel')
    funnel = page[start : page.index("</section><!-- funnel -->", start)]

    assert '<h2 id="funnel-heading">Funnel</h2>' in funnel
    assert "Source to destination" in funnel
    assert "Country to destination" in funnel
    assert "Ratio of shown destination clicks" in funnel
    assert "60.0%" in funnel and "70.0%" in funnel
    assert funnel.lower().count("rate") == 1
    assert "never rates" in funnel.lower()
    assert "Landing and hop attribution are not collected." in funnel


def test_a_small_cell_is_merged_into_one_remainder_not_a_reason_to_hide_the_rest(
    tmp_path: Path,
) -> None:
    # twitch: 20 and 9 are printable, 3 is not. The largest printed cell (20)
    # joins the 3: the remainder (23) reaches the floor and, having no upper
    # bound from the printed cells, pins nothing under the floor.
    src = {"twitch": {"instagram": 20, "bluesky": 9, "direct": 3}, "kick": {"a": 9}}
    m = report_of(tmp_path, {"click_src_daily": src_rows(src)})["click_matrix"]
    cells = {(c["source"], c["destination"]): c["clicks"] for c in m["cells"]}
    assert cells == {
        ("bluesky", "twitch"): 9,
        (REMAINDER, "twitch"): 23,
        ("a", "kick"): 9,
    }
    assert "instagram" not in json.dumps(m) and '"source": "direct"' not in json.dumps(
        m
    )
    assert {d["destination"]: d["clicks"] for d in m["destinations"]} == {
        "twitch": 32,
        "kick": 9,
    }


def test_everything_small_is_withheld(tmp_path: Path) -> None:
    r = report_of(tmp_path, {"click_src_daily": src_rows({"twitch": {"a": 2, "b": 4}})})
    assert r["click_matrix"]["state"] == "withheld"
    assert "nothing shown" in render_text(r)


def test_tables_missing_from_the_export_say_so(tmp_path: Path) -> None:
    r = report_of(tmp_path, {"kit_events": [{"ts": TS, "kind": "view"}] * 6})
    assert r["click_matrix"]["state"] == "not_in_export"
    assert r["click_countries"]["state"] == "not_in_export"
    assert "not in this export" in render_text(r)


def test_without_a_period_the_cell_sections_are_not_released(tmp_path: Path) -> None:
    r = report_of(
        tmp_path,
        {"click_src_daily": src_rows({"twitch": {"a": 9}})},
        period=None,
    )
    assert r["click_matrix"]["state"] == "period_required"
    assert r["click_matrix"]["cells"] == []
    assert "--period" in render_text(r)


def test_a_free_window_cannot_be_combined_with_a_period(tmp_path: Path) -> None:
    path = write(tmp_path, {"click_src_daily": src_rows({"twitch": {"a": 9}})})
    for extra in ({"since": DAY}, {"until": DAY}, {"days": 3}):
        with pytest.raises(ValueError, match="fixed calendar week or month"):
            release_report(
                load_exports([path]),
                tmp_path / "unused.jsonl",
                period="month",
                as_of=AS_OF,
                **extra,
            )


def test_a_free_window_still_gives_the_aggregate_sections(tmp_path: Path) -> None:
    r = build_report(
        load_exports(
            [
                write(
                    tmp_path,
                    {
                        "click_events": raw_clicks({"twitch": 12}),
                        "click_src_daily": src_rows({"twitch": {"a": 12}}),
                    },
                )
            ]
        ),
        since=DAY,
        until=DAY,
    )
    assert r["funnel"]["clicks"] == 12 and r["links"]["rows"]
    assert r["click_matrix"]["state"] == "period_required"


def test_country_by_destination_counts_clicks_the_raw_rows_do_not(
    tmp_path: Path,
) -> None:
    cc = {"twitch": {"US": 11, "DE": 9}}
    r = report_of(
        tmp_path,
        {
            "click_events": [{"ts": TS, "link_id": "twitch", "src": "instagram"}] * 12
            + [{"ts": TS, "link_id": "twitch"}] * 8,
            "click_country_daily": cc_rows(cc),
        },
    )
    assert sum(x["clicks"] for x in r["click_countries"]["cells"]) == 20


def test_destinations_follow_the_links_section_when_raw_clicks_are_present(
    tmp_path: Path,
) -> None:
    src = {"twitch": {"a": 20, "b": 10}, "kick": {"a": 6}}
    r = report_of(
        tmp_path,
        {
            "click_events": raw_clicks({"twitch": 30, "kick": 6}),
            "click_src_daily": src_rows(src),
        },
    )
    shown_links = {row["label"] for row in r["links"]["rows"]}
    assert {c["destination"] for c in r["click_matrix"]["cells"]} <= shown_links


# ---- recoverability --------------------------------------------------------


def expected_release(cells: dict[str, int], floor: int) -> tuple[dict[str, int], int]:
    """What may be printed for one destination: exact cells and one remainder.

    Written from the rule, not from the code: the largest printed cells join
    the remainder until the bound a reader can derive from it (R minus the
    larger of the floor and the largest cell still printed) is no tighter than
    "each hidden cell is under the floor"."""
    shown = sorted((v, k) for k, v in cells.items() if v >= floor)[::-1]
    rem = sum(v for v in cells.values() if v < floor)
    if not rem:
        return {k: v for v, k in shown}, 0
    if shown:
        rem += shown.pop(0)[0]  # a printed cell always joins
    while True:
        if rem - max([v for v, _ in shown] + [floor]) >= floor - 1:
            return {k: v for v, k in shown}, rem
        if not shown:
            return {}, 0
        rem += shown.pop(0)[0]


def _check_nothing_recoverable(
    report: dict[str, Any], key: str, label_key: str, spec: dict[str, dict[str, int]]
) -> None:
    floor = report["floor"]
    section = report[key]
    printed: dict[str, dict[str, int]] = {}
    for c in section["cells"]:
        printed.setdefault(c["destination"], {})[c[label_key]] = c["clicks"]
        # No printed cell, remainder included, is under the floor.
        assert c["clicks"] >= floor
    dest_totals = {d["destination"]: d["clicks"] for d in section["destinations"]}
    for link, cells in spec.items():
        big, remainder = expected_release(cells, floor)
        if not big and not remainder:
            assert link not in printed  # nothing safe to print: nothing printed
            continue
        if link not in printed:
            continue  # cut by the per-link table or --top: whole destination
        got = dict(printed[link])
        rem = got.pop(REMAINDER, 0)
        # (the country table prints ZZ as "other"; compare by value)
        assert sorted(got.values()) == sorted(big.values())
        assert rem == remainder
        assert sum(printed[link].values()) == dest_totals[link]
    # Margins are sums of printed cells only.
    assert sum(c["clicks"] for c in section["cells"]) == sum(dest_totals.values())
    if key == "click_matrix":
        by_label: dict[str, int] = {}
        for c in section["cells"]:
            by_label[c["source"]] = by_label.get(c["source"], 0) + c["clicks"]
        assert {s["source"]: s["clicks"] for s in section["sources"]} == by_label


@pytest.mark.parametrize(
    "spec",
    [
        {"twitch": {"instagram": 9, "bluesky": 3}},
        {
            "twitch": {"instagram": 9, "bluesky": 2, "tiktok": 3},
            "kick": {"instagram": 8, "direct": 7},
        },
        {"twitch": {"direct": 4}, "kick": {"direct": 8}},
        {"twitch": {"a": 5, "b": 5}, "kick": {"a": 4, "b": 4, "c": 4}},
        {"twitch": {"a": 7, "b": 6, "c": 1}, "kick": {"other": 5, "direct": 5}},
        {"twitch": {"a": 40, "b": 1}},
    ],
)
def test_matrix_never_lets_a_small_cell_be_recovered(
    tmp_path: Path, spec: dict[str, dict[str, int]]
) -> None:
    r = report_of(tmp_path, {"click_src_daily": src_rows(spec)})
    _check_nothing_recoverable(r, "click_matrix", "source", spec)


def test_the_largest_printed_cell_always_joins_the_remainder(tmp_path: Path) -> None:
    """A lone sub-floor cell is never isolated: the remainder is that cell plus
    the largest printed one (which no printed cell bounds from above), so
    printed numbers pin nothing under the floor."""
    for small in range(1, 5):
        spec = {"twitch": {"a": 30, "b": 9, "c": small}}
        m = report_of(tmp_path, {"click_src_daily": src_rows(spec)})["click_matrix"]
        got = {c["source"]: c["clicks"] for c in m["cells"]}
        assert got == {"b": 9, REMAINDER: 30 + small}
        assert got[REMAINDER] >= 5


def test_random_data_with_every_table_present(tmp_path: Path) -> None:
    rng = random.Random(409)  # noqa: S311 - test data
    labels = ["direct", "instagram", "bluesky", "other", "tiktok"]
    codes = ["US", "DE", "FR", "ZZ", "BR"]
    for _ in range(60):
        links = [f"l{i}" for i in range(rng.randint(1, 4))]
        src = {
            link: {s: rng.randint(1, 12) for s in rng.sample(labels, rng.randint(1, 4))}
            for link in links
        }
        cc = {
            link: {c: rng.randint(1, 12) for c in rng.sample(codes, rng.randint(1, 4))}
            for link in links
        }
        raw = {link: rng.randint(1, 40) for link in links}
        tables: dict[str, Any] = {
            "click_src_daily": src_rows(src),
            "click_country_daily": cc_rows(cc),
        }
        if rng.random() < 0.6:
            tables["click_events"] = raw_clicks(raw)
        r = report_of(tmp_path, tables)
        _check_nothing_recoverable(r, "click_matrix", "source", src)
        section = r["click_countries"]
        for c in section["cells"]:
            assert c["clicks"] >= r["floor"]
        dest = {d["destination"]: d["clicks"] for d in section["destinations"]}
        by_dest: dict[str, int] = {}
        for c in section["cells"]:
            by_dest[c["destination"]] = by_dest.get(c["destination"], 0) + c["clicks"]
        assert by_dest == dest
        if "click_events" in tables:
            rows = {row["label"] for row in r["links"]["rows"]}
            assert set(dest) <= rows
            assert {d["destination"] for d in r["click_matrix"]["destinations"]} <= rows


def test_the_folded_other_country_is_a_sum_of_shown_cells_only(tmp_path: Path) -> None:
    cc = {"twitch": {"US": 30, "DE": 8, "FR": 7, "BR": 6, "ZZ": 5}}
    r = report_of(tmp_path, {"click_country_daily": cc_rows(cc)}, top=2)
    got = {
        (c["country"], c["destination"]): c["clicks"]
        for c in r["click_countries"]["cells"]
    }
    assert got == {("US", "twitch"): 30, ("DE", "twitch"): 8, ("other", "twitch"): 18}
    assert r["click_countries"]["more_countries"] == 2


# ---- abuse: a visitor cannot hide a destination or pin a cell ---------------


@pytest.mark.parametrize(
    "poison",
    [
        {"unused-listed-source": 1},
        {"other": 1},  # an unlisted s value
        {"direct": 1},  # a repeated s value
        {"unused-listed-source": 1, "other": 1, "direct": 1},
    ],
)
def test_one_poisoned_source_cell_does_not_suppress_a_destination(
    tmp_path: Path, poison: dict[str, int]
) -> None:
    spec = {
        "twitch": {
            "instagram": 40,
            "bluesky": 25,
            "tiktok": 15,
            **{"x" + k: v for k, v in poison.items()},
        }
    }
    m = report_of(tmp_path, {"click_src_daily": src_rows(spec)})["click_matrix"]
    got = {c["source"]: c["clicks"] for c in m["cells"]}
    assert got["bluesky"] == 25 and got["tiktok"] == 15
    assert m["state"] == "ok"
    # The poison is inside a remainder that reaches the floor; nothing pins it.
    for k in poison:
        assert "x" + k not in got
    assert got[REMAINDER] >= 5


def test_one_new_country_does_not_suppress_a_destination(tmp_path: Path) -> None:
    cc = {"twitch": {"US": 30, "DE": 12, "QQ": 1}}
    c = report_of(tmp_path, {"click_country_daily": cc_rows(cc)})["click_countries"]
    got = {x["country"]: x["clicks"] for x in c["cells"]}
    assert got["DE"] == 12 and got[REMAINDER] == 31
    assert "QQ" not in json.dumps(c)


# ---- fixed periods: no differencing across windows -------------------------


def day_src(day: str, n: int, label: str = "a") -> list[dict[str, Any]]:
    return src_rows({"twitch": {label: n}}, day)


def test_overlapping_windows_cannot_be_asked_for(tmp_path: Path) -> None:
    """daily 3, 3, 3 with floor 6: free windows over days 1-2 and 2-3 would print
    6 and 6 and give every day away. The tool refuses a free window for these
    tables, and a fixed period prints one sum for the whole period."""
    rows = (
        day_src("2026-11-02", 3) + day_src("2026-11-03", 3) + day_src("2026-11-04", 3)
    )
    path = write(tmp_path, {"click_src_daily": rows})
    export = load_exports([path])
    for since, until in (("2026-11-02", "2026-11-03"), ("2026-11-03", "2026-11-04")):
        r = build_report(export, since=since, until=until, floor=6)
        assert r["click_matrix"]["state"] == "period_required"
        assert r["click_matrix"]["cells"] == []
    week = released(tmp_path, export, period="week", as_of=AS_OF, floor=6)
    assert [c["clicks"] for c in week["click_matrix"]["cells"]] == [9]


def test_a_period_counts_only_its_own_days(tmp_path: Path) -> None:
    rows = (
        day_src("2026-11-02", 7)  # Monday of week 2026-11-02
        + day_src("2026-11-08", 5)  # Sunday, same week
        + day_src("2026-11-09", 100)  # next week
        + day_src("2026-10-31", 200)  # previous month
    )
    export = load_exports([write(tmp_path, {"click_src_daily": rows})])
    week = released(tmp_path, export, period="week", offset=1, as_of=date(2026, 11, 16))
    assert week["release"] == {
        "period": "week",
        "offset": 1,
        "start": "2026-11-02",
        "end": "2026-11-08",
    }
    assert [c["clicks"] for c in week["click_matrix"]["cells"]] == [12]
    # A month is its monthly rollup row only, whatever day cells are in the export.
    both = load_exports(
        [
            write(
                tmp_path,
                {
                    "click_src_daily": rows,
                    "click_src_monthly": month_rows({"twitch": {"a": 112}}, "2026-11"),
                },
            )
        ]
    )
    month = released(tmp_path, both, period="month", as_of=date(2026, 12, 5))
    assert [c["clicks"] for c in month["click_matrix"]["cells"]] == [112]
    assert month["release"]["start"] == "2026-11-01"
    assert month["release"]["end"] == "2026-11-30"


def test_the_current_week_is_never_released(tmp_path: Path) -> None:
    rows = day_src("2026-12-01", 50)
    export = load_exports([write(tmp_path, {"click_src_daily": rows})])
    r = released(tmp_path, export, period="week", as_of=date(2026, 12, 2))
    assert r["release"]["end"] == "2026-11-29"
    assert r["click_matrix"]["cells"] == []


# ---- boundary weeks and the run date ---------------------------------------


def test_weeks_stop_at_the_edge_of_the_day_cell_range() -> None:
    as_of = date(2027, 3, 10)  # day cells exist from 2026-12-11 (a Friday)
    weeks = []
    for offset in range(40):
        try:
            weeks.append(period_bounds("week", offset, as_of))
        except ValueError:
            break
    assert weeks[0] == (date(2027, 3, 1), date(2027, 3, 7))
    assert weeks[-1] == (date(2026, 12, 14), date(2026, 12, 20))  # Dec 7-13 crosses
    with pytest.raises(ValueError, match="crosses that edge"):
        period_bounds("week", len(weeks), as_of)


def test_a_month_never_depends_on_how_old_it_is(tmp_path: Path) -> None:
    """The same month gives the same cells on any run date, with or without
    day cells in the export, because a month is its monthly row."""
    monthly = month_rows({"twitch": {"a": 12, "b": 7, "c": 2}}, "2026-11")
    daily = day_src("2026-11-03", 4)
    seen = set()
    for tables, as_of in (
        ({"click_src_monthly": monthly}, date(2026, 12, 2)),
        ({"click_src_monthly": monthly, "click_src_daily": daily}, date(2026, 12, 20)),
        ({"click_src_monthly": monthly}, date(2027, 6, 1)),
    ):
        offset = (as_of.year * 12 + as_of.month) - (2026 * 12 + 12)
        export = load_exports([write(tmp_path, tables)])
        r = released(tmp_path, export, period="month", offset=offset, as_of=as_of)
        assert r["release"]["start"] == "2026-11-01"
        seen.add(json.dumps(r["click_matrix"], sort_keys=True))
    assert len(seen) == 1


def test_consecutive_days_give_the_same_cells_for_the_same_period(
    tmp_path: Path,
) -> None:
    rows = (
        day_src("2026-11-03", 4) + day_src("2026-11-04", 3) + day_src("2026-11-05", 9)
    )
    export = load_exports([write(tmp_path, {"click_src_daily": rows})])
    seen = set()
    for n in range(
        7
    ):  # Monday 2026-11-16 .. Sunday 2026-11-22: same latest-but-one week
        as_of = date(2026, 11, 16) + timedelta(days=n)
        r = released(tmp_path, export, period="week", offset=1, as_of=as_of)
        assert r["release"]["start"] == "2026-11-02"
        seen.add(json.dumps(r["click_matrix"], sort_keys=True))
    assert len(seen) == 1


def test_offset_and_period_validation() -> None:
    with pytest.raises(ValueError):
        period_bounds("week", -1, date(2026, 11, 20))
    with pytest.raises(ValueError):
        period_bounds("year", 0, date(2026, 11, 20))
    with pytest.raises(ValueError):
        period_bounds("month", 30000, date(2026, 11, 20))
    assert period_bounds("week", 0, date(2026, 11, 9)) == (  # a Monday
        date(2026, 11, 2),
        date(2026, 11, 8),
    )
    assert period_bounds("month", 0, date(2027, 3, 10)) == (
        date(2027, 2, 1),
        date(2027, 2, 28),
    )


# ---- the remainder bounds nothing ------------------------------------------


def test_the_remainder_and_the_sort_order_never_bound_the_hidden_cells(
    tmp_path: Path,
) -> None:
    """Adversarial generator. A reader sees the printed cells (largest first)
    and the remainder R. Every cell moved into R is at least the largest cell
    still printed (and at least the floor), so the hidden sum is at most
    R - max(floor, largest printed). That bound must be no tighter than the
    floor - 1 a reader already knows for a single hidden cell; otherwise a hidden
    cell is pinned to a small range."""
    rng = random.Random(7)  # noqa: S311 - test data
    floor = 5
    for _ in range(3000):
        n = rng.randint(1, 7)
        cells = {
            f"s{i}": rng.choice([1, 1, 2, 3, 4, 5, 5, 6, 7, 9, 12, 30, 80])
            for i in range(n)
        }
        r = report_of(tmp_path, {"click_src_daily": src_rows({"d": cells})})
        got = {c["source"]: c["clicks"] for c in r["click_matrix"]["cells"]}
        rem = got.pop(REMAINDER, None)
        hidden = sum(v for v in cells.values() if v < floor)
        if rem is None:
            assert hidden == 0 or not got  # nothing is hidden, or nothing prints
            continue
        if got:
            assert hidden < rem  # a printed cell always joins the remainder
        bound = rem - max([floor, *got.values()])
        assert bound >= floor - 1
        if got:
            assert hidden <= bound  # the bound is true
        assert rem >= 2 * floor - 1
        assert all(v >= floor for v in got.values())
        # printed cells are exact true values
        assert all(cells[k] == v for k, v in got.items())


def test_a_remainder_that_cannot_be_made_safe_prints_nothing(tmp_path: Path) -> None:
    # one hidden cell of 3 and one printed 5: moving the 5 gives 8 < 2 * 5 - 1.
    r = report_of(tmp_path, {"click_src_daily": src_rows({"d": {"a": 5, "b": 3}})})
    assert r["click_matrix"]["cells"] == []
    assert r["click_matrix"]["state"] == "withheld"


# ---- months ----------------------------------------------------------------


def month_rows(spec: dict[str, dict[str, int]], month: str) -> list[dict[str, Any]]:
    return [
        {"site": "links", "month": month, "link_id": link, "src": s, "clicks": n}
        for link, cells in spec.items()
        for s, n in cells.items()
    ]


def test_a_whole_month_is_read_from_the_monthly_rows_and_never_twice(
    tmp_path: Path,
) -> None:
    daily = src_rows({"twitch": {"a": 6}}, day="2026-10-15")
    monthly = month_rows({"twitch": {"a": 40}}, "2026-10")
    r = report_of(
        tmp_path,
        {"click_src_daily": daily, "click_src_monthly": monthly},
        period="month",
        as_of=date(2026, 11, 9),
    )
    assert r["click_matrix"]["cells"][0]["clicks"] == 40
    assert r["click_matrix"]["months_used"] == ["2026-10"]


def test_a_week_inside_a_month_uses_day_cells_not_the_monthly_row(
    tmp_path: Path,
) -> None:
    daily = src_rows({"twitch": {"a": 6}}, day="2026-10-15")
    monthly = month_rows({"twitch": {"a": 40}}, "2026-10")
    r = report_of(
        tmp_path,
        {"click_src_daily": daily, "click_src_monthly": monthly},
        period="week",
        as_of=date(2026, 10, 21),
    )
    assert r["click_matrix"]["cells"][0]["clicks"] == 6
    assert r["click_matrix"]["months_used"] == []


def test_the_floor_is_applied_after_summing_days_of_the_period(tmp_path: Path) -> None:
    rows = src_rows({"twitch": {"a": 3}}, "2026-11-02") + src_rows(
        {"twitch": {"a": 3}}, "2026-11-03"
    )
    r = report_of(tmp_path, {"click_src_daily": rows})
    assert r["click_matrix"]["cells"][0]["clicks"] == 6


def test_monthly_only_export_is_accepted(tmp_path: Path) -> None:
    r = report_of(
        tmp_path,
        {
            "click_country_monthly": [
                {
                    "site": "links",
                    "month": "2026-11",
                    "link_id": "twitch",
                    "country": "US",
                    "clicks": 9,
                }
            ]
        },
        period="month",
        as_of=date(2026, 12, 5),
    )
    assert r["click_countries"]["state"] == "ok"


# ---- output formats --------------------------------------------------------


def _files(tmp_path: Path, tables: dict[str, Any]) -> dict[str, list[list[str]]]:
    r = report_of(tmp_path, tables)
    files = csv_files(r, generated_at=datetime(2026, 11, 9, tzinfo=UTC))
    return {
        name: list(csv.reader(io.StringIO(data.decode())))
        for name, data in files.items()
    }


def test_csv_files_hold_only_printed_cells(tmp_path: Path) -> None:
    files = _files(
        tmp_path,
        {
            "click_src_daily": src_rows(
                {"twitch": {"a": 8, "b": 7}, "kick": {"a": 8, "b": 2}}
            ),
            "click_country_daily": cc_rows({"twitch": {"US": 15}}),
        },
    )
    assert files["click_matrix.csv"][0] == [
        "source",
        "destination",
        "clicks",
        "row_type",
    ]
    body = files["click_matrix.csv"][1:]
    assert sorted(body) == [
        ["(below the floor)", "kick", "10", "cell"],
        ["a", "twitch", "8", "cell"],
        ["b", "twitch", "7", "cell"],
    ]
    assert files["click_flows.csv"][1][0] == "a -> twitch"
    assert files["click_countries.csv"][1] == ["US", "twitch", "15", "cell"]


def test_csv_state_rows_when_not_in_export(tmp_path: Path) -> None:
    files = _files(tmp_path, {"kit_events": [{"ts": TS, "kind": "view"}] * 5})
    assert files["click_matrix.csv"][1] == ["", "", "", "not_in_export"]
    assert files["click_countries.csv"][1] == ["", "", "", "not_in_export"]
    assert files["click_flows.csv"][1] == ["", "", "", "not_in_export"]


def test_csv_neutralizes_a_formula_label(tmp_path: Path) -> None:
    files = _files(
        tmp_path,
        {"click_src_daily": src_rows({"twitch": {"-1": 9}})},
    )
    assert files["click_matrix.csv"][1][0] == "'-1"


def test_cli_json_and_text(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    today = datetime.now(UTC).date()
    monday = today - timedelta(days=today.weekday() + 7)  # the latest complete week
    day = (monday + timedelta(days=2)).isoformat()
    path = write(
        tmp_path,
        {
            "click_src_daily": src_rows(
                {"twitch": {"instagram": 9, "direct": 40}}, day
            ),
            "click_country_daily": cc_rows({"twitch": {"US": 49}}, day),
            "click_seal": [
                {
                    "site": "links",
                    "day": (monday + timedelta(days=n)).isoformat(),
                    "sealed_at": 1,
                }
                for n in range(7)
            ],
        },
    )
    ledger = tmp_path / "ledger.jsonl"
    assert main(["funnel-ledger-init", str(ledger)]) == 0
    capsys.readouterr()
    base = ["report", "--input", str(path), "--ledger", str(ledger)]
    assert main([*base, "--period", "week", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["click_matrix"]["direct_share_high"] is True
    assert data["release"]["period"] == "week"
    assert main([*base, "--period", "week"]) == 0
    out = capsys.readouterr().out
    assert "no source label (direct)" in out and "Released period" in out
    out_dir = tmp_path / "csv"
    assert main([*base, "--period", "week", "--csv", str(out_dir)]) == 0
    capsys.readouterr()
    assert oct((out_dir / "click_matrix.csv").stat().st_mode & 0o777) == "0o600"
    meta = dict(csv.reader(io.StringIO((out_dir / "metadata.csv").read_text())))
    assert meta["period"] == "week"
    assert meta["period_start_utc"] == monday.isoformat()
    assert meta["period_end_utc"] == (monday + timedelta(days=6)).isoformat()
    # a week this far back has no day cells: refused with a pointer to months
    assert main([*base, "--period", "week", "--offset", "30"]) == 2
    assert "crosses that edge" in capsys.readouterr().err


def test_cli_checks_history_before_recording_period_release(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    today = datetime.now(UTC).date()
    monday = today - timedelta(days=today.weekday() + 7)
    day = (monday + timedelta(days=2)).isoformat()
    path = write(
        tmp_path,
        {
            "click_src_daily": src_rows({"twitch": {"direct": 40}}, day),
            "click_seal": [
                {
                    "site": "links",
                    "day": (monday + timedelta(days=n)).isoformat(),
                    "sealed_at": 1,
                }
                for n in range(7)
            ],
        },
    )
    history = tmp_path / "damaged-history.jsonl"
    history.write_text('{"truncated":', encoding="utf-8")
    ledger = tmp_path / "ledger.jsonl"
    init_ledger(ledger)
    capsys.readouterr()

    code = main(
        [
            "report",
            "--input",
            str(path),
            "--period",
            "week",
            "--ledger",
            str(ledger),
            "--history",
            str(history),
        ]
    )

    assert code == 2
    assert capsys.readouterr().err.startswith("error:")
    assert ledger.read_bytes() == b""


def test_cli_refuses_a_free_window_with_a_period(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = write(tmp_path, {"click_src_daily": src_rows({"twitch": {"a": 9}})})
    for extra in (["--since", DAY], ["--until", DAY], ["--days", "5"]):
        code = main(["report", "--input", str(path), "--period", "week", *extra])
        err = capsys.readouterr().err
        assert code == 2 and "fixed calendar week or month" in err
    assert main(["report", "--input", str(path), "--offset", "2"]) == 2
    capsys.readouterr()
    # Without a period the free window still works for the aggregate sections.
    assert main(["report", "--input", str(path), "--since", DAY, "--json"]) == 0
    assert (
        json.loads(capsys.readouterr().out)["click_matrix"]["state"]
        == "period_required"
    )


# ---- export loader ---------------------------------------------------------


@pytest.mark.parametrize(
    "table,row",
    [
        (
            "click_src_daily",
            {"day": DAY, "link_id": "a", "src": "Instagram", "clicks": 1},
        ),
        (
            "click_src_daily",
            {"day": DAY, "link_id": "a", "src": "198.51.100.7", "clicks": 1},
        ),
        ("click_src_daily", {"day": DAY, "link_id": "a", "src": "", "clicks": 1}),
        ("click_src_daily", {"day": DAY, "link_id": "a", "src": "x", "clicks": 0}),
        (
            "click_src_daily",
            {"day": DAY, "link_id": "a", "src": "x", "clicks": 1, "ip": "x"},
        ),
        (
            "click_country_daily",
            {"day": DAY, "link_id": "a", "country": "usa", "clicks": 1},
        ),
        (
            "click_country_daily",
            {"day": DAY, "link_id": "a@b.test", "country": "US", "clicks": 1},
        ),
        (
            "click_country_monthly",
            {"month": "2026-13", "link_id": "a", "country": "US", "clicks": 1},
        ),
        (
            "click_src_monthly",
            {"month": "2026-1", "link_id": "a", "src": "x", "clicks": 1},
        ),
        ("click_src_monthly", {"day": DAY, "link_id": "a", "src": "x", "clicks": 1}),
    ],
)
def test_hostile_counter_rows_are_refused(
    tmp_path: Path, table: str, row: dict[str, Any]
) -> None:
    with pytest.raises(ExportError):
        load_exports([write(tmp_path, {table: [row]})])


def test_a_repeated_counter_key_is_refused(tmp_path: Path) -> None:
    row = {"day": DAY, "link_id": "a", "src": "x", "clicks": 5}
    with pytest.raises(ExportError, match="repeats an earlier key"):
        load_exports([write(tmp_path, {"click_src_daily": [row, row]})])
    same_kind = [
        {
            "day": DAY,
            "link_id": "overflow-all",
            "destination_kind": "social_icon",
            "country": "US",
            "clicks": 3,
        },
        {
            "day": DAY,
            "link_id": "overflow-all",
            "destination_kind": "social_icon",
            "country": "US",
            "clicks": 4,
        },
    ]
    with pytest.raises(ExportError, match="repeats an earlier key"):
        load_exports([write(tmp_path, {"click_country_daily": same_kind})])


@pytest.mark.parametrize(
    ("table", "period_col", "period_val", "label_col", "label_val"),
    [
        ("click_src_daily", "day", DAY, "src", "direct"),
        ("click_country_daily", "day", DAY, "country", "US"),
        ("click_src_monthly", "month", "2026-10", "src", "direct"),
        ("click_country_monthly", "month", "2026-10", "country", "US"),
    ],
)
def test_multi_destination_kind_same_key_loads_cleanly(
    tmp_path: Path,
    table: str,
    period_col: str,
    period_val: str,
    label_col: str,
    label_val: str,
) -> None:
    rows = [
        {
            "site": "links",
            period_col: period_val,
            "link_id": "overflow-all",
            "destination_kind": "link",
            label_col: label_val,
            "clicks": 7,
        },
        {
            "site": "links",
            period_col: period_val,
            "link_id": "overflow-all",
            "destination_kind": "social_icon",
            label_col: label_val,
            "clicks": 5,
        },
    ]
    ex = load_exports([write(tmp_path, {table: rows})])
    loaded = getattr(ex, table)
    assert len(loaded) == 2
    assert {r["destination_kind"] for r in loaded} == {"link", "social_icon"}


def test_wrangler_blocks_and_csv_infer_the_counter_tables(tmp_path: Path) -> None:
    block = [
        {
            "results": [
                {
                    "site": "links",
                    "day": DAY,
                    "link_id": "a",
                    "country": "US",
                    "clicks": 7,
                }
            ]
        }
    ]
    path = tmp_path / "w.json"
    path.write_text(json.dumps(block), encoding="utf-8")
    assert load_exports([path]).click_country_daily[0]["clicks"] == 7
    csv_path = tmp_path / "m.csv"
    csv_path.write_text(
        "site,month,link_id,src,clicks\nlinks,2026-10,a,x,9\n", encoding="utf-8"
    )
    assert load_exports([csv_path]).click_src_monthly[0]["clicks"] == 9


def test_click_events_and_the_counters_are_told_apart(tmp_path: Path) -> None:
    ex = load_exports(
        [
            write(
                tmp_path,
                {
                    "click_events": [{"ts": TS, "link_id": "a"}],
                    "click_src_daily": [
                        {"day": DAY, "link_id": "a", "src": "x", "clicks": 5}
                    ],
                },
            )
        ]
    )
    assert len(ex.click_events) == 1 and len(ex.click_src_daily) == 1


def test_evidence_tables_load_and_are_told_apart(tmp_path: Path) -> None:
    ex = load_exports(
        [
            write(
                tmp_path,
                {
                    "click_seal": [{"site": "links", "day": DAY, "sealed_at": 1}],
                    "click_month_log": [
                        {
                            "month": "2026-10",
                            "rolled_at": 1,
                            "exhausted_days": 0,
                            "folded_clicks": 0,
                        }
                    ],
                    "click_capacity": [
                        {"day": DAY, "marked_at": 1, "first_hour": 3, "folded": 4}
                    ],
                },
            )
        ]
    )
    assert len(ex.click_seal) == len(ex.click_month_log) == len(ex.click_capacity) == 1


@pytest.mark.parametrize(
    "table,row",
    [
        ("click_seal", {"day": "2026-13-01", "sealed_at": 1}),
        ("click_seal", {"day": DAY, "sealed_at": 1, "ip": "x"}),
        (
            "click_month_log",
            {
                "month": "2026-10",
                "rolled_at": 1,
                "exhausted_days": -1,
                "folded_clicks": 0,
            },
        ),
        (
            "click_capacity",
            {"day": DAY, "marked_at": "now", "first_hour": 3, "folded": 1},
        ),
        ("click_capacity", {"day": DAY, "marked_at": 1, "first_hour": 3, "folded": 0}),
    ],
)
def test_hostile_evidence_rows_are_refused(
    tmp_path: Path, table: str, row: dict[str, Any]
) -> None:
    with pytest.raises(ExportError):
        load_exports([write(tmp_path, {table: [row]})])


def test_a_monthly_only_export_has_a_period_and_works_with_days(tmp_path: Path) -> None:
    export = load_exports(
        [
            write(
                tmp_path,
                {
                    "click_country_monthly": [
                        {
                            "site": "links",
                            "month": "2026-09",
                            "link_id": "twitch",
                            "country": "US",
                            "clicks": 9,
                        }
                    ]
                },
            )
        ]
    )
    report = build_report(export)
    assert report["period"]["until"] == "2026-09-30"
    assert report["period"]["days_with_data"] == 1
    assert "no data in this period" not in render_text(report)
    windowed = build_report(export, days=10)
    assert windowed["period"]["until"] == "2026-09-30"


def test_anonymous_sections_are_separate_and_safe(tmp_path: Path) -> None:
    """Part of #1085: anonymous totals stay separate in every format."""
    base = {"click_events": raw_clicks({"known": 8})}
    rows = [
        {
            "site": "links",
            "week": week,
            "kind": kind,
            "target_id": target,
            "n": count,
        }
        for week, kind, target, count in [
            ("2026-11-02", "view", "home", 3),
            ("2026-11-09", "view", "home", 4),
            ("2026-11-02", "click", "link", 6),
            ("2026-11-09", "click", "small", 2),
        ]
    ]
    before = report_of(tmp_path, base, period=None)
    export = load_exports([write(tmp_path, {**base, "anonymous_weekly": rows})])
    after = build_report(export)
    assert {k: v for k, v in after.items() if k != "anonymous"} == before
    section = after["anonymous"]
    assert "first_week" not in section and "last_week" not in section
    assert section["views"]["rows"] == [{"label": "home", "views": 7}]
    assert section["clicks"]["other_below_floor"] == 8
    text = render_text(after)
    assert "Anonymous opted-out totals" in text and "home" in text
    page = render_html(
        owner_view(after), generated_at=datetime(2026, 12, 1, tzinfo=UTC)
    )
    assert "Anonymous opted-out totals" in page and "home" in page
    assert "<script>" not in page
    files = csv_files(after, generated_at=datetime(2026, 12, 1, tzinfo=UTC))
    assert b"anonymous" in files["anonymous_opted_out.csv"]
    csv_text = files["anonymous_opted_out.csv"].decode("utf-8")
    csv_rows = list(csv.reader(io.StringIO(csv_text)))
    assert all(len(row) == len(csv_rows[0]) for row in csv_rows[1:])
    status_row = next(csv.DictReader(io.StringIO(csv_text)))
    assert status_row == {
        "section": "anonymous opted-out totals",
        "metric": "input status",
        "target": section["status"],
        "count": "",
        "row_type": "status",
    }
    # A releasable click appears after removing the below-floor row.
    report = build_report(
        load_exports([write(tmp_path, {**base, "anonymous_weekly": rows[:-1]})])
    )
    files = csv_files(report, generated_at=datetime(2026, 12, 1, tzinfo=UTC))
    assert b"link" in files["anonymous_opted_out.csv"]


def test_absent_anonymous_matches_pre_feature_outputs(tmp_path: Path) -> None:
    """Part of #1085: absent input preserves every pre-feature output byte."""
    report = build_report(load_exports([write(tmp_path, {"click_events": []})]))
    stamp = datetime(2026, 12, 1, tzinfo=UTC)
    outputs = {
        "report.txt": render_text(report).encode(),
        "report.html": render_html(owner_view(report), generated_at=stamp).encode(),
        **csv_files(report, generated_at=stamp),
    }
    # Part of #1085: generated before this feature from origin/main commit
    # d59eb0bdb88932dff328f0cddb995f4e184e13d0.
    # A deliberate legacy renderer change requires regenerating this baseline.
    baseline = Path(__file__).parent / "fixtures/report_without_anonymous_sha256.json"
    assert all(b"anonymous" not in value.lower() for value in outputs.values())
    assert {
        name: hashlib.sha256(value).hexdigest() for name, value in outputs.items()
    } == json.loads(baseline.read_text(encoding="utf-8"))


def test_anonymous_input_status_and_ledger(tmp_path: Path) -> None:
    """Part of #1085: supplied empty data cannot repeat a missing-data release."""
    from reach_around.funnel.ledger import LedgerError

    missing = load_exports([write(tmp_path, {"click_events": []})])
    empty = load_exports([write(tmp_path, {"anonymous_weekly": []})])
    assert "anonymous" not in build_report(missing)
    assert build_report(empty)["anonymous"]["status"] == "supplied_empty"
    assert "supplied, zero rows" in render_text(build_report(empty))
    assert "supplied, zero rows" in render_html(
        owner_view(build_report(empty)), generated_at=datetime(2026, 12, 1, tzinfo=UTC)
    )
    ledger = tmp_path / "status-ledger.jsonl"
    init_ledger(ledger)
    for export in (missing, empty):
        add_evidence(export, "week", 0, AS_OF)
    release_report(missing, ledger, period="week", as_of=AS_OF)
    with pytest.raises(LedgerError, match="different data"):
        release_report(empty, ledger, period="week", as_of=AS_OF)


def test_anonymous_supplied_rows_status(tmp_path: Path) -> None:
    """Part of #1085: a populated input is distinct from an empty input."""
    rows = [{"site": "links", "week": DAY, "kind": "view", "target_id": "home", "n": 5}]
    report = report_of(tmp_path, {"anonymous_weekly": rows}, period=None)
    assert report["anonymous"]["status"] == "supplied_with_rows"
    assert "supplied with rows" in render_text(report)


def test_anonymous_status_is_site_scoped_and_window_independent(tmp_path: Path) -> None:
    """Part of #1085: status and the ledger bind rows for the requested site."""
    from reach_around.funnel.ledger import LedgerError

    row = {
        "site": "other",
        "week": DAY,
        "kind": "view",
        "target_id": "home",
        "n": 5,
    }
    other = load_exports([write(tmp_path, {"anonymous_weekly": [row]})])
    empty = load_exports([write(tmp_path, {"anonymous_weekly": []})])
    own = load_exports(
        [
            write(
                tmp_path,
                {"anonymous_weekly": [{**row, "site": "links", "week": "2026-10-26"}]},
            )
        ]
    )
    report = build_report(other)
    assert report["anonymous"]["status"] == "supplied_empty"
    assert "supplied, zero rows" in render_text(report)
    assert "supplied with rows" not in render_text(report)
    assert (
        build_report(own, days=1, as_of=AS_OF)["anonymous"]["status"]
        == "supplied_with_rows"
    )

    ledger = tmp_path / "site-status-ledger.jsonl"
    init_ledger(ledger)
    for export in (other, empty, own):
        add_evidence(export, "week", 0, AS_OF)
    release_report(empty, ledger, period="week", as_of=AS_OF)
    assert release_report(other, ledger, period="week", as_of=AS_OF)[1] == "repeat"
    with pytest.raises(LedgerError, match="different data"):
        release_report(own, ledger, period="week", as_of=AS_OF)


def test_anonymous_suppressed_week_never_appears_in_outputs(tmp_path: Path) -> None:
    """Part of #1085: suppressed activity does not disclose its week."""
    row = {
        "site": "links",
        "week": "2026-11-09",
        "kind": "view",
        "target_id": "hidden",
        "n": 1,
    }
    export = load_exports([write(tmp_path, {"anonymous_weekly": [row]})])
    stamp = datetime(2026, 12, 1, tzinfo=UTC)
    sections = []
    windows: list[dict[str, Any]] = [
        {},
        {"since": "2026-11-01", "until": "2026-11-22"},
        {"since": "2026-11-02", "until": "2026-11-23"},
    ]
    for bounds in windows:
        report = build_report(export, **bounds)
        sections.append(report["anonymous"])
        outputs = [
            json.dumps(report),
            json.dumps(owner_view(report)),
            render_text(report),
            render_html(owner_view(report), generated_at=stamp),
        ]
        outputs.extend(
            value.decode() for value in csv_files(report, generated_at=stamp).values()
        )
        if not bounds:
            assert all("2026-11-09" not in output for output in outputs)
    assert sections[0] == sections[1] == sections[2]
