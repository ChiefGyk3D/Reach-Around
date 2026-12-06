# SPDX-License-Identifier: Apache-2.0
"""Build and render the owner report from a validated export.

The privacy floor is label suppression, like the Worker's small-cell fold: a
row under ``floor`` views is never printed (default and minimum 5), and the
rows under it are merged into one "below the floor" line only when together
they reach the floor. It is not k-anonymity. A reader who has two tables can
still subtract one total from another, so share the report, not the export.
"""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from collections.abc import Iterable, Mapping
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from reach_around.funnel.export import CLASSES, Export
from reach_around.funnel.floor import FLOOR as FLOOR
from reach_around.funnel.floor import Floored as Floored
from reach_around.funnel.floor import _suppress as _suppress
from reach_around.funnel.floor import floor_cells as floor_cells
from reach_around.funnel.gaps import coverage_for_window
from reach_around.funnel.groups import assignments as group_assignments
from reach_around.funnel.groups import rollup as group_rollup
from reach_around.funnel.groups import rollup_digest as group_rollup_digest
from reach_around.funnel.groups import text_lines as group_text_lines
from reach_around.funnel.private_analytics import private_lines
from reach_around.funnel.social import social_lines

# Report section -> the ``dim`` value in view_dim_daily it is built from.
DEVICE_SECTIONS = {"devices": "device", "browsers": "browser", "systems": "os"}
REPORT_VERSION = 1
CLASS_NAMES = {
    "h": "likely human",
    "v": "verified crawler (claimed)",
    "a": "automated",
    "s": "suspicious",
}


def _floor_classes(cells: Mapping[str, int], floor: int) -> Floored:
    """``floor_cells`` for the four bot classes. The human class is printed on
    its own in the funnel, so it never joins the merged line (or the funnel
    figure would undo the merge). When the remainder cannot be made safe without
    it, the class total and shares are withheld."""
    return _suppress(cells, floor, frozenset({"h"}))


def _count(n: int, floor: int) -> int | None:
    """A count that may be printed: zero, or at least the floor."""
    return n if n == 0 or n >= floor else None


def _utc_day(ts_ms: int) -> str:
    return datetime.fromtimestamp(ts_ms / 1000, UTC).date().isoformat()


def _in_window(day: str, since: str | None, until: str | None) -> bool:
    return (since is None or day >= since) and (until is None or day <= until)


MAX_DAILY_DAYS = 366


def _calendar(since: str | None, until: str | None) -> list[str]:
    """Every UTC day from ``since`` to ``until``, capped at a year."""
    if since is None or until is None:
        return []
    first, last = date.fromisoformat(since), date.fromisoformat(until)
    count = min((last - first).days + 1, MAX_DAILY_DAYS)
    return [(first + timedelta(days=n)).isoformat() for n in range(max(count, 0))]


def _daily_series(
    by_day: Mapping[str, int], present: bool, floor: int
) -> tuple[str, dict[str, int | None]]:
    """One floored series: (state, day -> printable count or None).

    A day under the floor prints nothing. When any day is under the floor the
    smallest printed day is hidden too (the rule of ``_suppress``), so the hidden
    days together reach the floor and the printed total minus the printed days
    cannot isolate one small day. When no day can join them the series is
    withheld whole.
    """
    if not present:
        return "not_in_export", {}
    cells = {d: n for d, n in by_day.items() if n > 0}
    result = floor_cells(cells, floor)
    if result.dropped:
        return "withheld", {d: None for d in cells}
    printed = dict(result.shown)
    return "ok", {d: printed.get(d) if d in printed else None for d in cells}


def _released_daily() -> dict[str, Any]:
    return {
        "timezone": "UTC",
        "views_state": "not_released",
        "clicks_state": "not_released",
        "days": [],
    }


def _daily_section(
    days: list[str],
    seen: set[str],
    views_by_day: Mapping[str, int],
    clicks_by_day: Mapping[str, int],
    present: Mapping[str, bool],
    floor: int,
) -> dict[str, Any]:
    v_state, v_cells = _daily_series(views_by_day, present["views"], floor)
    c_state, c_cells = _daily_series(clicks_by_day, present["clicks"], floor)
    rows = []
    for day in days:
        if day not in seen:
            # no rows for this day in any exported table: a gap, never a zero
            rows.append({"day": day, "gap": True, "views": None, "clicks": None})
            continue
        rows.append(
            {
                "day": day,
                "gap": False,
                "views": v_cells.get(day, 0) if v_state == "ok" else None,
                "clicks": c_cells.get(day, 0) if c_state == "ok" else None,
            }
        )
    return {
        "timezone": "UTC",
        "views_state": v_state,
        "clicks_state": c_state,
        "days": rows,
    }


def _withhold_views(report: dict[str, Any]) -> None:
    """Withhold every figure derived from the page-view population.

    Used when a table over those views had a small remainder that no merge could
    make safe. The views are printed as a total in the funnel, the class table
    and every other cut, so a remainder left unsafe in one cut can be recovered
    from another. Clicks, the kit and the bot reasons stay.
    """
    funnel = report["funnel"]
    funnel["page_views"] = None
    funnel["clicks_per_100_views"] = None
    funnel["kit_views_per_100_views"] = None
    if "view_daily" not in funnel["missing"] and "page_views" not in funnel["withheld"]:
        funnel["withheld"].append("page_views")
    for key in ("pages", "sources", "geography", *DEVICE_SECTIONS):
        if report[key]["state"] != "not_in_export":
            report[key].update(
                state="withheld", rows=[], other_below_floor=0, more_rows=0
            )
    pattern_views = report["patterns"]["views"]
    if pattern_views["state"] != "not_in_export":
        pattern_views.update(
            state="withheld", rows=[], other_below_floor=0, more_rows=0
        )
    bots = report["bots"]
    bots.update(classes=[], other_below_floor=0, total_views=None, views_withheld=True)
    daily = report["daily"]
    if daily["views_state"] not in ("not_in_export", "not_released"):
        daily["views_state"] = "withheld"
        for row in daily["days"]:
            row["views"] = None
    report["previous"]["page_views"] = None


def _section(
    cells: Mapping[str, int], floor: int, top: int, present: bool
) -> dict[str, Any]:
    if not present:
        return {
            "state": "not_in_export",
            "rows": [],
            "other_below_floor": 0,
            "more_rows": 0,
        }
    result = floor_cells(cells, floor)
    return {
        "state": "withheld" if result.withheld and cells else "ok",
        "rows": [
            {"label": label, "views": views} for label, views in result.shown[:top]
        ],
        "other_below_floor": result.other,
        "more_rows": max(0, len(result.shown) - top),
    }


def _joint_click_sources(
    by_link: Mapping[str, Mapping[str, int]],
    links_section: Mapping[str, Any],
    floor: int,
    top: int,
    present: bool,
) -> dict[str, Any]:
    """Source -> link cells, suppressed jointly with the per-link section.

    The two sections share a population (the clicks), so a cell hidden in one
    must not be recoverable from the other. A link's whole breakdown is printed
    or none of it: it is printed only when every one of its cells is at least
    the floor and the link's own total is a printed row of the links section.
    A link with any small cell prints its total (or its place in the merged
    line) there and no breakdown here. Truncation by ``top`` also drops whole
    links, never single cells.
    """
    if not present:
        return {
            "state": "not_in_export",
            "rows": [],
            "other_below_floor": 0,
            "more_rows": 0,
            "links_withheld": 0,
        }
    printed = [row["label"] for row in links_section["rows"]]
    rows: list[dict[str, Any]] = []
    shown_links = 0
    more = 0
    for link in printed:
        cells = by_link.get(link, {})
        if not cells or any(n < floor for n in cells.values()):
            continue
        if shown_links >= top:
            more += len(cells)
            continue
        shown_links += 1
        rows += [
            {"label": f"{src} -> {link}", "views": n}
            for src, n in sorted(cells.items(), key=lambda kv: (-kv[1], kv[0]))
        ]
    printable = {
        link
        for link in printed
        if by_link.get(link) and all(n >= floor for n in by_link[link].values())
    }
    withheld = sum(1 for link, cells in by_link.items() if cells) - len(printable)
    return {
        "state": "withheld" if by_link and not rows and not more else "ok",
        "rows": rows,
        "other_below_floor": 0,
        "more_rows": more,
        "links_withheld": withheld,
    }


DIRECT = "direct"
FOLDED = "other"
UNKNOWN_COUNTRY = "ZZ"  # the Worker's label for an unknown or folded country
# A cell release is refused when more than this percent of the period's clicks went into
# the Worker's overflow row (counting capacity ran out); below it the report only warns.
MAX_FOLDED_SHARE_PERCENT = 5.0
# Coarse, non-numeric code carried by JSON and CSV when any capacity ran out.
CAPACITY_WARNING = "cell_tables_may_be_incomplete_or_biased"
HIGH_DIRECT_SHARE = 50.0  # percent of shown clicks that carry no source label


DAILY_KEEP_DAYS = 90  # the Worker keeps day cells this many whole UTC days


def period_bounds(period: str, offset: int, as_of: date) -> tuple[date, date]:
    """First and last UTC day of a complete calendar week (Monday start) or month.

    The kind never depends on ``as_of``: weeks are read from day cells and
    months from monthly rollup rows whatever the run date, so the same period
    gives the same cells on any day. ``as_of`` only says which periods are
    complete (the period containing it never is) and which weeks still have all
    their day cells: a week reaching back past the day-cell range is refused.
    Offset 0 is the latest complete period of the kind. Whether a month may be
    released at all, and never with a week over the same day, is the release
    ledger's rule (``reach_around.funnel.ledger``).
    """
    if offset < 0:
        raise ValueError("--offset cannot be negative")
    if period == "week":
        monday = as_of - timedelta(days=as_of.weekday())
        start = monday - timedelta(days=7 * (offset + 1))
        if start < as_of - timedelta(days=DAILY_KEEP_DAYS - 1):
            raise ValueError(
                "no releasable week that far back: day cells exist for the "
                f"last {DAILY_KEEP_DAYS} days only, and a week that crosses "
                "that edge is withheld"
            )
        return start, start + timedelta(days=6)
    if period == "month":
        index = as_of.year * 12 + as_of.month - 1 - (offset + 1)
        if index < 0:
            raise ValueError("--offset is too large")
        start = date(index // 12, index % 12 + 1, 1)
        return start, _next_month(start) - timedelta(days=1)
    raise ValueError("--period must be week or month")


def _next_month(first: date) -> date:
    return date(first.year + (first.month == 12), first.month % 12 + 1, 1)


def _month_in_window(month: str, since: str | None, until: str | None) -> bool:
    first, last = _month_span(month)
    return (since is None or last >= since) and (until is None or first <= until)


def _inputs_digest(
    src: Mapping[str, Mapping[str, int]],
    country: Mapping[str, Mapping[str, int]],
    printed: list[str] | None,
    floor: int,
    top: int,
) -> str:
    """SHA-256 of the exact input cells and the suppression parameters.

    Two releases of one period are the same release only if this matches. It is
    a hash of private counts: it goes into the (private) ledger, never into a
    report.
    """

    def flat(cells: Mapping[str, Mapping[str, int]]) -> list[list[Any]]:
        return sorted(
            [link, label, n] for link, row in cells.items() for label, n in row.items()
        )

    blob = json.dumps(
        {
            "src": flat(src),
            "country": flat(country),
            "printed": None if printed is None else sorted(printed),
            "floor": floor,
            "top": top,
            "rule": ["fold-largest-until-bound", REMAINDER, OVERFLOW_LINK, FOLDED],
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _month_span(month: str) -> tuple[str, str]:
    year, mon = int(month[:4]), int(month[5:])
    first = date(year, mon, 1)
    nxt = date(year + (mon == 12), mon % 12 + 1, 1)
    return first.isoformat(), (nxt - timedelta(days=1)).isoformat()


def _funnel_cells(
    daily: Iterable[dict[str, Any]],
    monthly: Iterable[dict[str, Any]],
    label_key: str,
    site: str,
    since: str | None,
    until: str | None,
    kind: str | None = None,
) -> tuple[dict[str, dict[str, int]], list[str]]:
    """Link -> label -> clicks from the funnel counters in the window.

    A month that lies wholly inside the window and has a monthly row is read
    from the monthly table (the day cells of a month go 90 days after it
    closes, so the monthly rows are the complete record). Every other day is
    read from the day cells. A month is never read both ways, so nothing is
    counted twice. The floor is applied by the caller, after this sum.
    """
    monthly_rows = [r for r in monthly if r["site"] == site]
    if kind == "week":
        monthly_rows = []  # a week is day cells only
    if kind == "month":
        daily = []  # a month is its monthly rollup row only, whatever the run date
    use: set[str] = set()
    for month in {r["month"] for r in monthly_rows}:
        first, last = _month_span(month)
        if (since is None or first >= since) and (until is None or last <= until):
            use.add(month)
    cells: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for r in monthly_rows:
        if r["month"] in use:
            cells[r["link_id"]][r[label_key]] += r["clicks"]
    for r in daily:
        if r["site"] != site or r["day"][:7] in use:
            continue
        if _in_window(r["day"], since, until):
            cells[r["link_id"]][r[label_key]] += r["clicks"]
    return cells, sorted(use)


REMAINDER = "(below the floor)"
OVERFLOW_LINK = "overflow-all"  # the Worker's one overflow destination per day


def _fold(cells: Mapping[str, int], floor: int) -> Floored:
    """Cells at the floor print; the rest merge into one remainder that bounds nothing.

    Cells under the floor go into the remainder. Printed cells are listed in
    order, and the remainder is R = (hidden cells) + (moved cells). A reader
    knows every moved cell is at least the largest printed cell (and at least
    the floor), so the hidden sum is at most R minus that number. At least one
    printed cell always moves (the reader cannot rule a move out); then the
    rule is to move more of the largest printed cells until

        R - max(largest printed cell left, floor) >= floor - 1

    i.e. until that bound is no tighter than "each hidden cell is under the
    floor", which a reader knows anyway. With nothing left to move and the
    condition still false, nothing of the destination prints (``dropped``).
    """
    items = sorted(
        ((label, n) for label, n in cells.items() if n > 0),
        key=lambda item: (-item[1], item[0]),
    )
    shown = [item for item in items if item[1] >= floor]
    hidden = sum(n for _, n in items if n < floor)
    if not hidden:
        return Floored(shown, 0, 0)
    remainder = hidden
    hidden_rows = sum(1 for _, n in items if n < floor)
    if shown:  # a printed cell always joins, so a reader cannot rule a move out
        remainder += shown.pop(0)[1]
        hidden_rows += 1
    while True:
        biggest = max([n for _, n in shown] + [floor])
        if remainder - biggest >= floor - 1:
            break
        if not shown:
            return Floored([], 0, hidden_rows, dropped=True)
        _, n = shown.pop(0)
        remainder += n
        hidden_rows += 1
    return Floored(shown, remainder, hidden_rows)


def _fold_matrix(
    cells: Mapping[tuple[str, str], int], floor: int
) -> dict[str, Floored]:
    """Apply complementary suppression independently to every matrix column."""
    by_column: dict[str, dict[str, int]] = defaultdict(dict)
    for (row, column), value in cells.items():
        by_column[column][row] = value
    return {
        column: folded
        for column, column_cells in by_column.items()
        if not (folded := _fold(column_cells, floor)).dropped
        and (folded.shown or folded.other)
    }


def _release_matrix(
    cells: Mapping[tuple[str, str], int], floor: int
) -> dict[str, list[dict[str, str | int]]]:
    """Return cells and margins computed only from cells safe to print."""
    released = _fold_matrix(cells, floor)
    printed: list[dict[str, str | int]] = []
    row_totals: dict[str, int] = defaultdict(int)
    column_totals: dict[str, int] = defaultdict(int)
    for column in sorted(released):
        folded = released[column]
        rows = [*folded.shown]
        if folded.other:
            rows.append((REMAINDER, folded.other))
        for row, value in rows:
            printed.append({"row": row, "column": column, "value": value})
            row_totals[row] += value
            column_totals[column] += value
    return {
        "cells": printed,
        "row_totals": [
            {"row": row, "value": value} for row, value in sorted(row_totals.items())
        ],
        "column_totals": [
            {"column": column, "value": value}
            for column, value in sorted(column_totals.items())
        ],
    }


def _link_breakdown(
    by_link: Mapping[str, Mapping[str, int]],
    printed: list[str] | None,
    floor: int,
    top: int,
    present: bool,
    months: list[str],
    released: bool = True,
) -> dict[str, Any]:
    """Per-destination breakdowns for a marginal pair (label x destination).

    Within a destination, every cell under the floor goes into one protected
    remainder line, and a visitor who creates one tiny cell cannot hide the
    rest. The remainder is printed only when it reaches the floor; when any cell
    is under the floor the smallest printed cell joins it, so the remainder
    always reaches the floor or nothing of it is printed (``_suppress``). A
    destination with only small cells prints nothing. If a per-link table is
    printed beside it (``printed``), a destination prints only when it is one of
    its printed rows (the overflow destination, a sum over links, is exempt).
    Totals are sums of printed cells and the remainder only, so no withheld cell
    can be recovered from a printed number. Truncation by ``top`` drops whole
    destinations, never single cells.
    """
    empty: dict[str, Any] = {
        "months_used": months,
        "destinations": [],
        "cells": [],
        "label_totals": [],
        "links_withheld": 0,
        "more_links": 0,
    }
    if not present:
        return {"state": "not_in_export", **empty}
    if not released:
        return {"state": "period_required", **empty}
    matrix_cells: dict[tuple[str, str], int] = {}
    for link, cells in by_link.items():
        if not cells or (
            printed is not None and link not in printed and link != OVERFLOW_LINK
        ):
            continue
        matrix_cells.update({(label, link): value for label, value in cells.items()})
    matrix_release = _release_matrix(matrix_cells, floor)
    results: dict[str, list[tuple[str, int]]] = defaultdict(list)
    for cell in matrix_release["cells"]:
        results[str(cell["column"])].append((str(cell["row"]), int(cell["value"])))

    def total(link: str) -> int:
        return sum(n for _, n in results[link])

    order = sorted(results, key=lambda link: (-total(link), link))
    shown = order[:top]
    label_totals: dict[str, int] = defaultdict(int)
    cell_rows: list[dict[str, Any]] = []
    for link in shown:
        for label, n in results[link]:
            cell_rows.append({"label": label, "destination": link, "clicks": n})
            if label != REMAINDER:
                label_totals[label] += n
    withheld = sum(1 for cells in by_link.values() if cells) - len(results)
    state = "ok"
    if any(by_link.values()) and not cell_rows and not len(order) > top:
        state = "withheld"
    return {
        "state": state,
        "months_used": months,
        "destinations": [
            {"destination": link, "clicks": total(link)} for link in shown
        ],
        "cells": cell_rows,
        "label_totals": [
            {"label": label, "clicks": n}
            for label, n in sorted(label_totals.items(), key=lambda kv: (-kv[1], kv[0]))
        ],
        "links_withheld": withheld,
        "more_links": max(0, len(order) - top),
    }


def _shown_total(section: Mapping[str, Any]) -> int:
    return sum(cell["clicks"] for cell in section["cells"])


def _matrix_section(section: dict[str, Any], top: int) -> dict[str, Any]:
    """The source by destination matrix plus the ranked flow list."""
    shown = _shown_total(section)
    cells = [
        {"source": c["label"], "destination": c["destination"], "clicks": c["clicks"]}
        for c in section["cells"]
    ]
    flows = [c for c in cells if c["source"] != REMAINDER]
    ranked = sorted(flows, key=lambda c: (-c["clicks"], c["source"], c["destination"]))
    ranked_rows = [
        {
            "label": f"{c['source']} -> {c['destination']}",
            "clicks": c["clicks"],
            "share": round(c["clicks"] * 100 / shown, 1),
        }
        for c in ranked[:top]
    ]
    rest = sum(c["clicks"] for c in ranked[top:])
    direct = sum(c["clicks"] for c in flows if c["source"] == DIRECT)
    direct_share = round(direct * 100 / shown, 1) if shown else None
    out = {k: v for k, v in section.items() if k not in ("cells", "label_totals")}
    out.update(
        sources=[
            {"source": t["label"], "clicks": t["clicks"]}
            for t in section["label_totals"]
        ]
        + (
            [{"source": REMAINDER, "clicks": rem}]
            if (rem := sum(c["clicks"] for c in cells if c["source"] == REMAINDER))
            else []
        ),
        cells=cells,
        ranked=ranked_rows,
        ranked_other=rest,
        ranked_more_rows=max(0, len(ranked) - top),
        shown_clicks=shown,
        direct_share_percent=direct_share,
        direct_share_high=bool(
            direct_share is not None and direct_share >= HIGH_DIRECT_SHARE
        ),
    )
    return out


def _country_section(section: dict[str, Any], top: int) -> dict[str, Any]:
    """Country by destination: the top countries, the rest folded per destination."""
    totals = section["label_totals"]
    keep = [t["label"] for t in totals if t["label"] != UNKNOWN_COUNTRY][:top]
    folded: dict[str, int] = defaultdict(int)
    cells: list[dict[str, Any]] = []
    remainder = 0
    for c in section["cells"]:
        if c["label"] == REMAINDER:
            cells.append(
                {
                    "country": REMAINDER,
                    "destination": c["destination"],
                    "clicks": c["clicks"],
                }
            )
            remainder += c["clicks"]
        elif c["label"] in keep:
            cells.append(
                {
                    "country": c["label"],
                    "destination": c["destination"],
                    "clicks": c["clicks"],
                }
            )
        else:
            folded[c["destination"]] += c["clicks"]
    for link in section["destinations"]:
        if folded.get(link["destination"]):
            cells.append(
                {
                    "country": FOLDED,
                    "destination": link["destination"],
                    "clicks": folded[link["destination"]],
                }
            )
    out = {k: v for k, v in section.items() if k not in ("cells", "label_totals")}
    out.update(
        countries=[
            {
                "country": t["label"] if t["label"] != UNKNOWN_COUNTRY else FOLDED,
                "clicks": t["clicks"],
            }
            for t in totals
            if t["label"] in keep
        ]
        + ([{"country": FOLDED, "clicks": sum(folded.values())}] if folded else [])
        + ([{"country": REMAINDER, "clicks": remainder}] if remainder else []),
        cells=cells,
        more_countries=max(
            0,
            len(totals)
            - len(keep)
            - sum(1 for t in totals if t["label"] == UNKNOWN_COUNTRY),
        ),
        shown_clicks=_shown_total(section),
    )
    return out


def _source_label(src_kind: str, src: str) -> str:
    if src_kind == "d":
        return "(direct)"
    if src_kind == "i":
        return "(internal)"
    if src_kind == "u":
        return f"utm:{src}"
    if src_kind == "o":
        return "(other)"
    return src or "(unknown)"


def _geo_label(country: str, region: str, city: str, level: str) -> str:
    parts = [country]
    if level in ("region", "city"):
        parts.append(region)
    if level == "city":
        parts.append(city)
    out: list[str] = []
    for part in parts:
        if part:
            out.append(part)
        else:
            out.append("other")
            break
    return " / ".join(out)


def _ratio(num: int | None, den: int | None) -> float | None:
    if num is None or den is None or den == 0:
        return None
    return round(num * 100 / den, 1)


def build_report(
    export: Export, diagnostics: dict[str, Any] | None = None, **kw: Any
) -> dict[str, Any]:
    """The report with every section but the released cell tables.

    The source and country by destination tables are released for a fixed
    period only through ``reach_around.funnel.release.release_report``, which
    records the period in the release ledger first; this function refuses a
    period.
    """
    if kw.get("period") is not None:
        raise ValueError(
            "the source and country tables are released through "
            "reach_around.funnel.release.release_report (release ledger first)"
        )
    return _build_report(export, diagnostics=diagnostics, **kw)[0]


def _build_report(
    export: Export,
    *,
    site: str = "links",
    since: str | None = None,
    until: str | None = None,
    days: int | None = None,
    geo: str = "country",
    include_bots: bool = False,
    top: int = 10,
    floor: int = FLOOR,
    period: str | None = None,
    offset: int = 0,
    as_of: date | None = None,
    diagnostics: dict[str, Any] | None = None,
    display_zone: str | None = None,
    groups: Mapping[str, str] | None = None,
) -> tuple[dict[str, Any], str]:
    """The report and the digest of the exact inputs behind its cell tables."""
    if floor < FLOOR:
        raise ValueError(f"the floor cannot be below {FLOOR}")
    release: dict[str, Any] = {
        "period": None,
        "offset": offset,
        "start": None,
        "end": None,
    }
    if period is not None:
        if since is not None or until is not None or days is not None:
            raise ValueError(
                "--period cannot be combined with --since, --until or --days: "
                "the source and country tables are released for one fixed "
                "calendar week or month only"
            )
        start, end = period_bounds(period, offset, as_of or datetime.now(UTC).date())
        since, until = start.isoformat(), end.isoformat()
        release = {
            "period": period,
            "offset": offset,
            "start": since,
            "end": until,
        }
    view_rows = [r for r in export.view_daily if r["site"] == site]
    dim_rows = [r for r in export.view_dim_daily if r["site"] == site]
    geo_rows = [r for r in export.view_geo_daily if r["site"] == site]
    hour_rows = [r for r in export.view_hour_daily if r["site"] == site]
    click_rows = [
        {**r, "day": _utc_day(r["ts"])}
        for r in export.click_events
        if r.get("site", "links") == site
    ]
    # Kit rows with a site belong to it. Rows without one (the database has no
    # kit site) are counted for the default site only; see ``not_scoped``.
    kit_rows = [
        {**r, "day": _utc_day(r["ts"])}
        for r in export.kit_events
        if r.get("site") == site or ("site" not in r and site == "links")
    ]
    kit_unscoped = site != "links" and any("site" not in r for r in export.kit_events)

    counter_days = [
        r["day"]
        for r in (*export.click_src_daily, *export.click_country_daily)
        if r["site"] == site
    ]
    # A monthly-only export (day cells are gone after 90 days) still has data: the
    # last day of each month with a monthly row stands for it, for the period line
    # and for --days.
    counter_days += [
        _month_span(r["month"])[1]
        for r in (*export.click_src_monthly, *export.click_country_monthly)
        if r["site"] == site
    ]
    if days is not None:
        every = [
            r["day"]
            for r in view_rows + dim_rows + geo_rows + hour_rows + click_rows + kit_rows
        ] + counter_days
        if every:
            end = date.fromisoformat(until) if until else date.fromisoformat(max(every))
            since = (end - timedelta(days=days - 1)).isoformat()
            until = end.isoformat()

    if (
        since is not None
        and until is not None
        and (date.fromisoformat(until) - date.fromisoformat(since)).days + 1
        > MAX_DAILY_DAYS
    ):
        raise ValueError(f"the window cannot be longer than {MAX_DAILY_DAYS} days")

    def window(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
        return [r for r in rows if _in_window(r["day"], since, until)]

    # The previous window of the same length, for the overview tiles. Totals
    # only, each floored on its own like the current ones.
    previous: dict[str, Any] = {
        "since": None,
        "until": None,
        "page_views": None,
        "clicks": None,
    }
    # A released period carries NO previous window and NO daily series: two
    # releases (or a release and a window around it) could otherwise be
    # differenced to recover a small day, and a day with no rows would differ
    # from a day under the floor. Only the ad-hoc owner report has them.
    if period is None and since is not None and until is not None:
        length = (date.fromisoformat(until) - date.fromisoformat(since)).days + 1
        prev_until = date.fromisoformat(since) - timedelta(days=1)
        prev_since = prev_until - timedelta(days=length - 1)
        p_since, p_until = prev_since.isoformat(), prev_until.isoformat()
        previous.update(since=p_since, until=p_until)
        prev_views = [r for r in view_rows if _in_window(r["day"], p_since, p_until)]
        prev_clicks = [r for r in click_rows if _in_window(r["day"], p_since, p_until)]
        prev_seen = (
            prev_views
            or prev_clicks
            or [
                r
                for r in (*dim_rows, *geo_rows, *kit_rows)
                if _in_window(r["day"], p_since, p_until)
            ]
        )
        if prev_seen:
            if "view_daily" in export.present:
                human_prev = sum(
                    r["views"] for r in prev_views if r["bot_class"] == "h"
                )
                previous["page_views"] = _count(human_prev, floor)
            if "click_events" in export.present:
                previous["clicks"] = _count(len(prev_clicks), floor)

    view_rows, dim_rows, geo_rows, hour_rows = (
        window(view_rows),
        window(dim_rows),
        window(geo_rows),
        window(hour_rows),
    )
    click_rows, kit_rows = window(click_rows), window(kit_rows)
    seen_days = sorted(
        {
            r["day"]
            for r in view_rows + dim_rows + geo_rows + hour_rows + click_rows + kit_rows
        }
        | {d for d in counter_days if _in_window(d, since, until)}
    )
    wanted = set(CLASSES) if include_bots else {"h"}
    # Gaps (issue #402): compare the coverage log with the calendar over this window.
    window_end = until or max(
        [*seen_days, *(r["day"] for r in export.analytics_coverage)], default=None
    )
    coverage = coverage_for_window(
        export.analytics_coverage,
        "analytics_coverage" in export.present,
        since,
        window_end,
        as_of or datetime.now(UTC).date(),
    )

    # bot share: every class, regardless of the page tables' class filter
    by_class: dict[str, int] = defaultdict(int)
    for r in view_rows:
        by_class[r["bot_class"]] += r["views"]
    total_views = sum(by_class.values())
    classes = _floor_classes({c: by_class[c] for c in CLASSES if by_class[c]}, floor)
    total_printable = not classes.hidden_rows or classes.other > 0
    reasons: dict[str, int] = defaultdict(int)
    for r in dim_rows:
        if r["dim"] == "reason" and r["bot_class"] != "h":
            reasons[r["value"]] += r["views"]

    cuts: dict[str, dict[str, int]] = {
        name: defaultdict(int) for name in DEVICE_SECTIONS
    }
    for r in dim_rows:
        for name, dim_name in DEVICE_SECTIONS.items():
            if r["dim"] == dim_name and r["bot_class"] in wanted:
                cuts[name][r["value"]] += r["views"]

    pages: dict[str, int] = defaultdict(int)
    sources: dict[str, int] = defaultdict(int)
    for r in view_rows:
        if r["bot_class"] in wanted:
            pages[r["page"]] += r["views"]
            sources[_source_label(r["src_kind"], r["src"])] += r["views"]
    places: dict[str, int] = defaultdict(int)
    for r in geo_rows:
        if r["bot_class"] in wanted:
            places[_geo_label(r["country"], r["region"], r["city"], geo)] += r["views"]
    links: dict[str, int] = defaultdict(int)
    social_icons: dict[str, int] = defaultdict(int)
    click_sources: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for r in click_rows:
        destination = social_icons if r["destination_kind"] == "social_icon" else links
        destination[r["link_id"]] += 1
        click_sources[r["link_id"]][r.get("src") or "none"] += 1
    kit: dict[str, int] = defaultdict(int)
    for r in kit_rows:
        kit[r["kind"]] += 1

    daily_views: dict[str, int] = defaultdict(int)
    for r in view_rows:
        if r["bot_class"] == "h":
            daily_views[r["day"]] += r["views"]
    daily_clicks: dict[str, int] = defaultdict(int)
    for r in click_rows:
        daily_clicks[r["day"]] += 1

    pattern_views: dict[str, int] = defaultdict(int)
    pattern_clicks: dict[str, int] = defaultdict(int)
    hour_zone = ZoneInfo(display_zone) if display_zone is not None else UTC
    for r in hour_rows:
        utc_instant = datetime.fromisoformat(f"{r['day']}T{r['hour']:02d}:00:00+00:00")
        shown_hour = utc_instant.astimezone(hour_zone).hour
        weekday = date.fromisoformat(r["day"]).strftime("%A")
        label = f"{weekday} {shown_hour:02d}:00"
        if r["bot_class"] in wanted:
            pattern_views[label] += r["views"]
        if r["bot_class"] == "h":
            pattern_clicks[label] += r["clicks"]

    human = by_class["h"]
    missing = [
        t
        for t in (
            "view_daily",
            "view_geo_daily",
            "view_dim_daily",
            "click_events",
            "kit_events",
        )
        if t not in export.present
    ]
    page_views = _count(human, floor) if "view_daily" in export.present else None
    click_total = (
        _count(len(click_rows), floor) if "click_events" in export.present else None
    )
    kit_views = _count(kit["view"], floor) if "kit_events" in export.present else None
    kit_unlocks = (
        _count(kit["unlock"], floor) if "kit_events" in export.present else None
    )
    not_scoped: list[str] = []
    if kit_unscoped and "kit_events" in export.present:
        kit_views = kit_unlocks = None
        not_scoped = ["kit_views", "kit_unlocks"]
    withheld = []
    if "view_daily" in export.present and page_views is None and human:
        withheld.append("page_views")
    if "click_events" in export.present and click_total is None:
        withheld.append("clicks")
    if "kit_events" in export.present and not not_scoped:
        if kit_views is None:
            withheld.append("kit_views")
        if kit_unlocks is None:
            withheld.append("kit_unlocks")

    links_section = _section(links, floor, top, "click_events" in export.present)
    social_icons_section = _section(
        social_icons, floor, top, "click_events" in export.present
    )
    printed_links = (
        [
            row["label"]
            for section in (links_section, social_icons_section)
            for row in section["rows"]
        ]
        if "click_events" in export.present
        else None
    )
    src_cells, src_months = _funnel_cells(
        export.click_src_daily,
        export.click_src_monthly,
        "src",
        site,
        since,
        until,
        period,
    )
    country_cells, country_months = _funnel_cells(
        export.click_country_daily,
        export.click_country_monthly,
        "country",
        site,
        since,
        until,
        period,
    )
    cap_rows = [
        r
        for r in export.click_capacity
        if r["site"] == site and _in_window(r["day"], since, until)
    ]
    capacity_days = sorted(r["day"] for r in cap_rows)
    seen_months = {d[:7] for d in capacity_days}
    month_rows = [
        r
        for r in export.click_month_log
        if r["site"] == site
        and r["exhausted_days"] > 0
        and r["month"] not in seen_months
        and _month_in_window(r["month"], since, until)
    ]
    capacity_months = sorted(r["month"] for r in month_rows)
    folded_clicks = sum(r["folded"] for r in cap_rows) + sum(
        r["folded_clicks"] for r in month_rows
    )
    period_clicks = sum(sum(row.values()) for row in country_cells.values())
    share = round(folded_clicks * 100 / period_clicks, 1) if period_clicks else None
    if not cap_rows and not month_rows:
        capacity_status = "none"
    elif share is None or share > MAX_FOLDED_SHARE_PERCENT:
        capacity_status = "over_5_percent"
    else:
        capacity_status = "exhausted"
    if diagnostics is not None:  # operator-only: never part of the report
        diagnostics.update(
            days=capacity_days,
            months=capacity_months,
            folded_clicks=folded_clicks,
            clicks=period_clicks,
            share_percent=share,
        )
    matrix = _matrix_section(
        _link_breakdown(
            src_cells,
            printed_links,
            floor,
            top,
            bool({"click_src_daily", "click_src_monthly"} & export.present),
            src_months,
            released=period is not None,
        ),
        top,
    )
    countries = _country_section(
        _link_breakdown(
            country_cells,
            printed_links,
            floor,
            top,
            bool({"click_country_daily", "click_country_monthly"} & export.present),
            country_months,
            released=period is not None,
        ),
        top,
    )
    report: dict[str, Any] = {
        "version": REPORT_VERSION,
        "site": site,
        "floor": floor,
        # A released period prints its FIXED bounds and no count of days with
        # rows: the first and last seen day and that count would tell a day
        # with no rows from a day under the floor.
        "period": (
            {"since": since, "until": until}
            if period is not None
            else {
                "since": seen_days[0] if seen_days else None,
                "until": seen_days[-1] if seen_days else None,
                "days_with_data": len(seen_days),
            }
        ),
        # The requested window (ad-hoc only), which can be wider than the span
        # of days that have rows. A released period uses the fixed bounds above.
        **({} if period is not None else {"window": {"since": since, "until": until}}),
        "counted_classes": sorted(wanted),
        "coverage": coverage.as_dict(),
        "funnel": {
            "spans_collection_gap": coverage.spans_gap,
            "page_views": page_views,
            "clicks": click_total,
            "kit_views": kit_views,
            "kit_unlocks": kit_unlocks,
            "clicks_per_100_views": _ratio(click_total, page_views),
            "kit_views_per_100_views": _ratio(kit_views, page_views),
            "withheld": withheld,
            "not_scoped": not_scoped,
            "missing": missing,
        },
        "pages": _section(pages, floor, top, "view_daily" in export.present),
        "sources": _section(sources, floor, top, "view_daily" in export.present),
        "geography": {
            "level": geo,
            **_section(places, floor, top, "view_geo_daily" in export.present),
        },
        "links": links_section,
        "social_icons": social_icons_section,
        "click_sources": {},  # joint suppression with "links", filled below
        "release": release,
        "capacity": {
            "status": capacity_status,
            "warning": CAPACITY_WARNING if capacity_status != "none" else "",
        },
        "click_matrix": matrix,
        "click_countries": countries,
        "daily": _released_daily()
        if period is not None
        else _daily_section(
            _calendar(since, until)
            if since and until
            else _calendar(
                seen_days[0] if seen_days else None,
                seen_days[-1] if seen_days else None,
            ),
            set(seen_days),
            daily_views,
            daily_clicks,
            {
                "views": "view_daily" in export.present,
                "clicks": "click_events" in export.present,
            },
            floor,
        ),
        "patterns": {
            "day_timezone": "UTC",
            "hour_timezone": display_zone or "UTC",
            "views": _section(
                pattern_views, floor, 168, "view_hour_daily" in export.present
            ),
            "clicks": _section(
                pattern_clicks, floor, 168, "view_hour_daily" in export.present
            ),
        },
        "previous": previous,
        **{
            name: _section(cuts[name], floor, top, "view_dim_daily" in export.present)
            for name in DEVICE_SECTIONS
        },
        "bots": {
            "total_views": (_count(total_views, floor) if total_printable else None),
            "classes": [
                {
                    "class": label,
                    "name": CLASS_NAMES[label],
                    "views": views,
                    "share": (
                        round(views * 100 / total_views, 1) if total_printable else None
                    ),
                }
                for label, views in classes.shown
            ],
            "other_below_floor": classes.other,
            "reasons": _section(
                reasons, floor, top, "view_dim_daily" in export.present
            ),
            "human_views_seen": bool(human),
        },
    }
    if "anonymous_weekly" in export.present:
        # Weekly cells can only be included whole in the requested window.
        anonymous_rows = [
            row
            for row in export.anonymous_weekly
            if row["site"] == site
            and (since is None or row["week"] >= since)
            and (
                until is None
                or (date.fromisoformat(row["week"]) + timedelta(days=6)).isoformat()
                <= until
            )
        ]
        weeks = sorted(row["week"] for row in anonymous_rows)
        sections = {}
        for kind, name in (("view", "views"), ("click", "clicks")):
            cells: dict[str, int] = defaultdict(int)
            for row in anonymous_rows:
                if row["kind"] == kind:
                    cells[row["target_id"]] += row["count"]
            sections[name] = _section(cells, floor, top, True)
        report["anonymous"] = {
            "status": "supplied_with_rows"
            if export.anonymous_weekly
            else "supplied_empty",
            "first_week": weeks[0] if weeks else None,
            "last_week": weeks[-1] if weeks else None,
            **sections,
        }
    all_destinations_section = {
        "rows": [*links_section["rows"], *social_icons_section["rows"]]
    }
    report["click_sources"] = _joint_click_sources(
        click_sources,
        all_destinations_section,
        floor,
        top,
        "click_events" in export.present,
    )
    group_unavailable = (
        "not_in_export"
        if "click_events" not in export.present
        else "withheld"
        if "withheld" in (links_section["state"], social_icons_section["state"])
        else None
    )
    group_printed = {
        "link": links_section["rows"],
        "social_icon": social_icons_section["rows"],
    }
    group_section = (
        None
        if groups is None
        else group_rollup(groups, group_printed, group_unavailable)
    )
    unsafe = any(
        _suppress(cells, floor).dropped
        for cells in (pages, sources, places, *cuts.values())
    ) or (include_bots and classes.dropped)
    if unsafe:
        _withhold_views(report)
    inputs = _inputs_digest(src_cells, country_cells, printed_links, floor, top)
    # The ledger entry binds the COMPLETE public projection too (every number
    # and field of the finished report, before the display and era blocks and
    # any generated timestamp are added), so a repeat of one period whose page
    # views, totals or any section differ is refused like changed cells.
    blob = json.dumps(
        {"inputs": inputs, "public": report}, sort_keys=True, separators=(",", ":")
    )
    digest = hashlib.sha256(blob.encode("utf-8")).hexdigest()
    if group_section is not None:
        # After the core digest, which stays the legacy value: a release recorded
        # without groups stays repeatable. The rollup digest is derived from
        # printed material only and never touches the private core digest.
        group_section["rollup_digest"] = group_rollup_digest(
            group_assignments(groups or {}, group_printed),
            group_section,
            {
                "floor": floor,
                "top": top,
                "period": report["period"],
                "offset": offset,
                "kind": period,
            },
        )
        report["groups"] = group_section
    return report, digest


# ---- text -----------------------------------------------------------------


def _fmt(value: int | float | None, state: str = "below the privacy floor") -> str:
    return state if value is None else str(value)


def _table(title: str, section: dict[str, Any], lines: list[str]) -> None:
    lines.append("")
    lines.append(title)
    state = section["state"]
    if state == "not_in_export":
        lines.append("  not in this export")
        return
    if state == "withheld":
        lines.append("  every row is below the privacy floor; nothing shown")
        return
    if not section["rows"] and not section["other_below_floor"]:
        lines.append("  no data in this period")
        return
    width = max([len(r["label"]) for r in section["rows"]] + [8])
    for row in section["rows"]:
        lines.append(f"  {row['label']:<{width}}  {row['views']:>8}")
    if section["more_rows"]:
        lines.append(f"  ... {section['more_rows']} more rows (raise --top)")
    if section["other_below_floor"]:
        lines.append(
            f"  {'(rows below the floor)':<{width}}  {section['other_below_floor']:>8}"
        )


def _grid(header: list[str], rows: list[list[str]], lines: list[str]) -> None:
    widths = [max(len(r[i]) for r in [header, *rows]) for i in range(len(header))]
    for n, row in enumerate([header, *rows]):
        cells = [row[0].ljust(widths[0])] + [
            row[i].rjust(widths[i]) for i in range(1, len(row))
        ]
        lines.append("  " + "  ".join(cells))
        if n == 0:
            lines.append("  " + "  ".join("-" * w for w in widths))


def _funnel_notes(section: dict[str, Any], lines: list[str]) -> None:
    if section["months_used"]:
        lines.append(
            "  Whole months read from the monthly rollup: "
            + ", ".join(section["months_used"])
            + "."
        )
    if section["links_withheld"]:
        lines.append(
            "  A destination with nothing at or above the floor is not shown "
            f"({section['links_withheld']}). Cells under the floor are merged "
            "into one line per destination only when together they reach it."
        )
    if section["more_links"]:
        lines.append(f"  ... {section['more_links']} more destinations (raise --top)")


def _funnel_sections(report: dict[str, Any], lines: list[str]) -> None:
    """The marginal-pair sections: source -> destination and country -> destination."""
    matrix = report["click_matrix"]
    lines.append("")
    rel = report["release"]
    if rel["period"] is not None:
        lines.append(
            f"Released period for the source and country tables: {rel['period']} "
            f"{rel['start']} to {rel['end']} UTC"
        )
    status = report["capacity"]["status"]
    if status == "exhausted":
        lines.append(
            "Warning: counting capacity ran out during this period. Individual "
            "cells may be missing or biased even though the share of clicks "
            "affected is small (under 5 percent); the cell tables may be "
            "incomplete or biased."
        )
    elif status == "over_5_percent":
        lines.append(
            "Warning: counting capacity ran out in this period and more than 5 "
            "percent of its clicks were counted in overflow; the cell tables are "
            "incomplete and may be biased. You decide whether to publish them."
        )
    lines.append("Clicks by source and destination")
    if matrix["state"] == "period_required":
        lines.append(
            "  not released for a free window; use --period week|month "
            "(whole UTC calendar periods only)"
        )
    elif matrix["state"] == "not_in_export":
        lines.append("  not in this export")
    elif matrix["state"] == "withheld" or not matrix["cells"]:
        lines.append(
            "  every cell is below the privacy floor; nothing shown"
            if matrix["state"] == "withheld"
            else "  no data in this period"
        )
    else:
        dests = [d["destination"] for d in matrix["destinations"]]
        by = {(c["source"], c["destination"]): c["clicks"] for c in matrix["cells"]}
        rows = [
            [t["source"]]
            + [str(by.get((t["source"], d), 0)) for d in dests]
            + [str(t["clicks"])]
            for t in matrix["sources"]
        ]
        rows.append(
            ["total (shown)"]
            + [str(d["clicks"]) for d in matrix["destinations"]]
            + [str(matrix["shown_clicks"])]
        )
        _grid(["source", *dests, "total"], rows, lines)
        _funnel_notes(matrix, lines)
        if matrix["direct_share_high"]:
            lines.append(
                f"  Note: {matrix['direct_share_percent']}% of the clicks shown carry "
                "no source label (direct); label the links you share to see more."
            )
        lines.append("")
        lines.append("Top flows (share of the clicks shown above, never a conversion)")
        for row in matrix["ranked"]:
            lines.append(f"  {row['label']:<40} {row['clicks']:>8}  ({row['share']}%)")
        if matrix["ranked_other"]:
            lines.append(f"  {'other':<40} {matrix['ranked_other']:>8}")
    lines.append(
        "  Counts clicks, not people. A source is the label on the link the "
        "visitor came in on; no click is tied to a view or a person."
    )
    countries = report["click_countries"]
    lines.append("")
    lines.append("Clicks by country and destination")
    if countries["state"] == "period_required":
        lines.append(
            "  not released for a free window; use --period week|month "
            "(whole UTC calendar periods only)"
        )
    elif countries["state"] == "not_in_export":
        lines.append("  not in this export")
    elif countries["state"] == "withheld" or not countries["cells"]:
        lines.append(
            "  every cell is below the privacy floor; nothing shown"
            if countries["state"] == "withheld"
            else "  no data in this period"
        )
    else:
        dests = [d["destination"] for d in countries["destinations"]]
        by = {(c["country"], c["destination"]): c["clicks"] for c in countries["cells"]}
        rows = [
            [t["country"]]
            + [str(by.get((t["country"], d), 0)) for d in dests]
            + [str(t["clicks"])]
            for t in countries["countries"]
        ]
        rows.append(
            ["total (shown)"]
            + [str(d["clicks"]) for d in countries["destinations"]]
            + [str(countries["shown_clicks"])]
        )
        _grid(["country", *dests, "total"], rows, lines)
        _funnel_notes(countries, lines)
        if countries["more_countries"]:
            lines.append(
                f"  ... {countries['more_countries']} more countries folded into other "
                "(raise --top)"
            )
    lines.append(
        "  Counts clicks, not people. Country codes only, from the click request, "
        "for every click whether or not it carried a source; other is unknown "
        "or folded."
    )


def _coverage_lines(cov: dict[str, Any], lines: list[str]) -> None:
    """Say it before any figure: a gap is labeled, and a gap is not a zero."""
    if cov["status"] != "gaps":
        return
    lines.append(
        f"Collection gaps: {cov['gap_days']} full-day gaps, {cov['partial_days']} "
        "partial days in this window (UTC)."
    )
    lines.append(f"  {cov['note']}")
    for g in cov["gaps"]:
        lines.append(f"  {g['day']}  gap ({g['reason'].replace('_', ' ')})")
    for p in cov["partial"]:
        reasons = ", ".join(r.replace("_", " ") for r in p["reasons"])
        lines.append(f"  {p['day']}  partial ({reasons})")
    listed = len(cov["gaps"]) + len(cov["partial"])
    total = cov["gap_days"] + cov["partial_days"]
    if total > listed:
        lines.append(f"  and {total - listed} more")


def _daily_text(report: dict[str, Any], lines: list[str]) -> None:
    """Day, views, clicks, click rate for each UTC day; a gap is not a zero."""
    daily = report["daily"]
    prev = report["previous"]
    lines.append("")
    if daily["views_state"] == "not_released":
        lines.append("Daily series and previous window")
        lines.append(
            "  not part of a released period: a day-level table could be "
            "differenced against another release"
        )
        return
    lines.append("Daily (UTC days; gap = no rows exported, never zero)")
    lines.append(
        "  owner-private: ad-hoc figures for one requested window; they can be "
        "differenced against another window, so do not publish them"
    )
    if prev["since"]:
        lines.append(
            f"  Previous window {prev['since']} to {prev['until']}: page views "
            f"{_fmt(prev['page_views'], 'n/a')}, clicks {_fmt(prev['clicks'], 'n/a')}"
        )
    if not daily["days"]:
        lines.append("  no days in this window")
        return
    rows: list[list[str]] = []
    for d in daily["days"]:
        if d["gap"]:
            rows.append([d["day"], "gap", "gap", "gap"])
            continue
        views, clicks = d["views"], d["clicks"]
        per = _ratio(clicks, views)
        rate = (
            "n/a"
            if per is None
            else f"{min(per, 100.0)}" + (" (capped)" if per > 100 else "")
        )
        rows.append([d["day"], _fmt(views, "<floor"), _fmt(clicks, "<floor"), rate])
    _grid(["day", "views", "clicks", "rate"], rows, lines)
    lines.append(
        "  rate = clicks per 100 page views of the day, capped at 100; <floor = "
        "under the privacy floor"
    )


def _patterns_text(report: dict[str, Any], lines: list[str]) -> None:
    patterns = report["patterns"]
    lines.append("")
    lines.append(
        f"Time patterns ({patterns['day_timezone']} days; "
        f"{patterns['hour_timezone']} hours)"
    )
    _table("Views by weekday and hour", patterns["views"], lines)
    _table("Clicks by weekday and hour", patterns["clicks"], lines)
    lines.append(
        "  New versus returning visitors is not available. The privacy model "
        "keeps no identifier across UTC days; the within-day first flag cannot "
        "answer that question."
    )


def render_text(report: dict[str, Any]) -> str:
    period = report["period"]
    funnel = report["funnel"]
    floor = report["floor"]
    lines: list[str] = []
    if period["since"] is None:
        span = "no data in this period"
    else:
        span = f"{period['since']} to {period['until']} UTC"
        if "days_with_data" in period:
            span += f", {period['days_with_data']} days with data"
    lines.append(f"Reach Around report: site {report['site']}, {span}")
    era = report.get("era")
    if era:
        verb = "" if era["window"] == "spans" else "is "
        lines.append(
            f"Cutover: {era['cutover_utc']} UTC; this window {verb}{era['text']}."
        )
    display = report.get("display")
    if display:
        if display["window_start"]:
            window = (
                f"window runs from {display['window_start']} "
                f"to {display['window_end_exclusive']} (end excluded)"
            )
        else:
            window = "no data in this period, so there is no window to show"
        lines.append(f"Display zone {display['zone']}: {window}. {display['note']}")
    lines.append(
        f"Privacy floor: no row under {floor} views is shown (see docs/report.md)."
    )
    _coverage_lines(report["coverage"], lines)
    lines.append("")
    if "anonymous" in report:
        anonymous = report["anonymous"]
        lines.append("Anonymous opted-out totals")
        lines.append(
            "  Input: "
            + (
                "supplied with rows"
                if anonymous["status"] == "supplied_with_rows"
                else "supplied, zero rows"
            )
        )
        lines.append(
            f"  Weeks: {anonymous['first_week'] or 'none'} to "
            f"{anonymous['last_week'] or 'none'} (UTC)"
        )
        _table("Page views", anonymous["views"], lines)
        _table("Link clicks", anonymous["clicks"], lines)
        lines.append("")
    else:
        lines.append("Anonymous opted-out totals: input not supplied")
        lines.append("")
    lines.append("Funnel")
    steps = [
        ("Page views (likely human)", "page_views", "view_daily"),
        ("Link clicks", "clicks", "click_events"),
        ("Kit views", "kit_views", "kit_events"),
        ("Kit unlocks", "kit_unlocks", "kit_events"),
    ]
    for label, key, table in steps:
        if funnel["spans_collection_gap"]:
            label += " (spans collection gap)"
        if table in funnel["missing"]:
            text = "not in this export"
        else:
            text = _fmt(funnel[key])
        if key in funnel["not_scoped"]:
            text = "not available for this site"
        lines.append(f"  {label:<28} {text}")
    per = funnel["clicks_per_100_views"]
    if per is not None:
        gap_label = " (spans collection gap)" if funnel["spans_collection_gap"] else ""
        lines.append(
            f"  Clicks per 100 views{gap_label}: {per} (a ratio, not a conversion rate)"
        )
        if per > 100:
            lines.append(
                "  Note: more than 100 per 100 views; some visitors click without "
                "the page-view script running."
            )
    kper = funnel["kit_views_per_100_views"]
    if kper is not None:
        gap_label = " (spans collection gap)" if funnel["spans_collection_gap"] else ""
        lines.append(f"  Kit views per 100 page views{gap_label}: {kper}")
    if report["bots"].get("views_withheld"):
        lines.append(
            "  Page-view figures are withheld: a small remainder could be "
            "recovered from them."
        )
    if funnel["not_scoped"]:
        lines.append(
            "  Kit figures cannot be scoped by site: the kit has no site column "
            "in the export. Add a site column to kit_events to see them."
        )
    if funnel["withheld"]:
        lines.append("  A figure marked below the privacy floor is not printed.")
    lines.append(
        "  Clicks are counts, not people; a click's source is the label on the "
        "link it came in on."
    )

    _daily_text(report, lines)
    _patterns_text(report, lines)

    classes = ", ".join(report["counted_classes"])
    _table(f"Pages (classes: {classes})", report["pages"], lines)
    _table(f"Sources (classes: {classes})", report["sources"], lines)
    geo = report["geography"]
    _table(f"Geography by {geo['level']} (classes: {classes})", geo, lines)
    _table("Link clicks by link", report["links"], lines)
    _table("Social icon clicks by icon", report["social_icons"], lines)
    _table("Link clicks by source -> link", report["click_sources"], lines)
    if "groups" in report:
        lines.extend(group_text_lines(report["groups"]))
    if report["click_sources"].get("links_withheld"):
        lines.append(
            "  A link's breakdown is shown only when every part is at or above the "
            "floor; other links show their total above."
        )
    _funnel_sections(report, lines)
    _table(f"Device classes (classes: {classes})", report["devices"], lines)
    _table(f"Browsers (classes: {classes})", report["browsers"], lines)
    _table(f"Operating systems (classes: {classes})", report["systems"], lines)

    bots = report["bots"]
    lines.append("")
    lines.append("Bots (share of all recorded page views)")
    if "view_daily" in funnel["missing"]:
        lines.append("  not in this export")
    elif not bots["classes"] and not bots["other_below_floor"]:
        lines.append("  no data or every class is below the privacy floor")
    else:
        for row in bots["classes"]:
            share = "" if row["share"] is None else f"  {row['share']:>5}%"
            lines.append(f"  {row['name']:<28} {row['views']:>8}{share}")
        if bots["other_below_floor"]:
            lines.append(
                f"  {'(classes below the floor)':<28} {bots['other_below_floor']:>8}"
            )
    _table("Bot reasons (not human-likely)", bots["reasons"], lines)
    if "social" in report:
        lines.extend(social_lines(report["social"]))
    if "private_analytics" in report:
        lines.extend(private_lines(report["private_analytics"]))
    lines.append("")
    lines.append(
        "Human-likely is an estimate; crawlers that never run the script are "
        "invisible to page views."
    )
    return "\n".join(lines) + "\n"
