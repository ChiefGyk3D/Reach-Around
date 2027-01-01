# SPDX-License-Identifier: Apache-2.0
"""CSV output for ``reach-around report --csv DIR``.

One file per section, written from the already floored report dictionary, so
a suppressed cell stays suppressed and no file can hold more than the text and
JSON output do. There is no per-visitor row: every row is an aggregate label
and a count.

Format: UTF-8 without a byte order mark, RFC 4180 (CRLF line ends, a field
holding a comma, a quote or a line break is quoted, a quote is doubled), a
header row, fixed column order. Metadata (``generated_at_utc``, the window,
the floor) goes into a separate ``metadata.csv`` so each section file stays a
clean table that a spreadsheet or a parser reads without special cases.

Formula injection: a text cell whose first character is ``=``, ``+``, ``-``,
``@``, a tab, a carriage return or a line feed is written with a leading
apostrophe, so a spreadsheet shows it as text and does not run it. Counts are
integers and ratios are non-negative numbers, written as numbers.
"""

from __future__ import annotations

import csv
import io
import os
import stat
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from reach_around.config.zones import format_instant
from reach_around.funnel.groups import csv_rows as group_csv_rows
from reach_around.funnel.owner import owner_view
from reach_around.funnel.private_analytics import CSV_HEADER as PRIVATE_HEADER
from reach_around.funnel.private_analytics import private_csv_rows
from reach_around.funnel.social import CSV_HEADER, social_csv_rows

_DANGEROUS = ("=", "+", "-", "@", "\t", "\r", "\n")
BELOW = "(rows below the floor)"


def safe_cell(value: Any) -> Any:
    """Neutralize a text cell that a spreadsheet could read as a formula."""
    if isinstance(value, str) and value.startswith(_DANGEROUS):
        return "'" + value
    if value is None:
        return ""
    return value


def render_csv(header: Sequence[str], rows: Sequence[Sequence[Any]]) -> bytes:
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, lineterminator="\r\n", quoting=csv.QUOTE_MINIMAL)
    writer.writerow([safe_cell(h) for h in header])
    for row in rows:
        writer.writerow([safe_cell(cell) for cell in row])
    return buf.getvalue().encode("utf-8")


def _table_rows(section: dict[str, Any]) -> list[list[Any]]:
    state = section["state"]
    if state in ("not_in_export", "withheld"):
        return [["", "", state]]
    rows: list[list[Any]] = [[r["label"], r["views"], "row"] for r in section["rows"]]
    if section["other_below_floor"]:
        rows.append([BELOW, section["other_below_floor"], "below_floor"])
    return rows


def _pair_rows(section: dict[str, Any], key: str) -> list[list[Any]]:
    """Cells of a label by destination section, whole destinations only."""
    state = section["state"]
    if state in ("not_in_export", "withheld", "period_required"):
        return [["", "", "", state]]
    return [[c[key], c["destination"], c["clicks"], "cell"] for c in section["cells"]]


def _flow_rows(section: dict[str, Any]) -> list[list[Any]]:
    state = section["state"]
    if state in ("not_in_export", "withheld", "period_required"):
        return [["", "", "", state]]
    rows: list[list[Any]] = [
        [r["label"], r["clicks"], r["share"], "row"] for r in section["ranked"]
    ]
    if section["ranked_other"]:
        rows.append(["other", section["ranked_other"], "", "other"])
    return rows


SPANS_GAP = "spans_collection_gap"


def _funnel_rows(report: dict[str, Any]) -> list[list[Any]]:
    funnel = report["funnel"]
    steps = [
        ("page_views", "view_daily"),
        ("clicks", "click_events"),
        ("kit_views", "kit_events"),
        ("kit_unlocks", "kit_events"),
    ]
    # A figure that spans a collection gap keeps its status and gets the label in
    # its own column, so it stays labeled when a row is copied out (#402).
    span = SPANS_GAP if funnel["spans_collection_gap"] else ""
    rows: list[list[Any]] = []
    for key, table in steps:
        if table in funnel["missing"]:
            rows.append([key, "", "not_in_export", ""])
        elif key in funnel["not_scoped"]:
            rows.append([key, "", "not_available", ""])
        elif funnel[key] is None:
            rows.append([key, "", "below_floor", span])
        else:
            rows.append([key, funnel[key], "ok", span])
    for key in ("clicks_per_100_views", "kit_views_per_100_views"):
        value = funnel[key]
        rows.append(
            [
                key,
                "" if value is None else value,
                "ok" if value is not None else "n/a",
                span if value is not None else "",
            ]
        )
    return rows


def _bot_rows(report: dict[str, Any]) -> list[list[Any]]:
    bots = report["bots"]
    if "view_daily" in report["funnel"]["missing"]:
        return [["", "", "", "", "not_in_export"]]
    rows: list[list[Any]] = [
        [c["class"], c["name"], c["views"], c["share"], "row"] for c in bots["classes"]
    ]
    if bots["other_below_floor"]:
        rows.append(["", BELOW, bots["other_below_floor"], "", "below_floor"])
    if not rows:
        rows.append(["", "", "", "", "withheld"])
    return rows


def _display_rows(report: dict[str, Any], generated_at: datetime) -> list[list[Any]]:
    """Zone and era rows; present only when a zone or a cutover was given."""
    rows: list[list[Any]] = []
    display = report.get("display")
    if display:
        rows.append(["display_timezone", display["zone"]])
        rows.append(
            ["generated_at_display", format_instant(generated_at, display["zone"])]
        )
        rows.append(["window_start_display", display["window_start"] or ""])
        rows.append(
            ["window_end_exclusive_display", display["window_end_exclusive"] or ""]
        )
    era = report.get("era")
    if era:
        rows.append(["cutover_utc", era["cutover_utc"]])
        rows.append(["window_era", era["window"]])
    return rows


def _meta_rows(
    report: dict[str, Any], generated_at: datetime, requested: dict[str, Any]
) -> list[list[Any]]:
    period = report["period"]
    stamp = generated_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return [
        ["generated_at_utc", stamp],
        ["window_since_utc", period["since"] or ""],
        ["window_until_utc", period["until"] or ""],
        *(
            [["days_with_data", period["days_with_data"]]]
            if "days_with_data" in period
            else []
        ),
        ["requested_since_utc", requested.get("since") or ""],
        ["requested_until_utc", requested.get("until") or ""],
        ["requested_days", requested.get("days") or ""],
        ["period", report["release"]["period"] or ""],
        ["period_start_utc", report["release"]["start"] or ""],
        ["period_end_utc", report["release"]["end"] or ""],
        ["counting_capacity", report["capacity"]["status"]],
        ["counting_capacity_warning", report["capacity"]["warning"]],
        ["coverage_status", report["coverage"]["status"]],
        ["coverage_gap_days", report["coverage"]["gap_days"]],
        ["coverage_partial_days", report["coverage"]["partial_days"]],
        ["timezone", "UTC"],
        *_display_rows(report, generated_at),
        ["site", report["site"]],
        ["privacy_floor_views", report["floor"]],
        ["counted_classes", " ".join(report["counted_classes"])],
        ["geography_level", report["geography"]["level"]],
        ["report_version", report["version"]],
    ]


_TABLE_HEADER = ["label", "views", "row_type"]
_SECTIONS: list[tuple[str, str]] = [
    ("pages", "pages.csv"),
    ("sources", "sources.csv"),
    ("geography", "geography.csv"),
    ("links", "links.csv"),
    ("devices", "devices.csv"),
    ("browsers", "browsers.csv"),
    ("systems", "systems.csv"),
]


def owner_csv_files(view: dict[str, Any]) -> dict[str, bytes]:
    """The owner report tables (#438), from the same view the HTML page uses."""
    tiles = view["tiles"]
    span = SPANS_GAP if view["coverage"]["spans_gap"] else ""
    tile_rows: list[list[Any]] = []
    for name in ("views", "clicks"):
        t = tiles[name]
        tile_rows.append(
            [name, t["state"], t["value"], t["previous"], t["change_percent"], "", span]
        )
    r = tiles["click_rate"]
    tile_rows.append(
        [
            "click_rate",
            r["state"],
            r["value"],
            r["previous"],
            r["change_points"],
            "capped" if r["capped"] else "",
            span,
        ]
    )

    daily_rows = [
        [
            d["day"],
            d["views"],
            d["views_status"],
            d["clicks"],
            d["clicks_status"],
            d["rate"],
            "capped" if d["rate_capped"] else "",
            d["collection"],
        ]
        for d in view["daily"]["days"]
    ]
    pattern_rows: list[list[Any]] = []
    for metric in ("views", "clicks"):
        section = view["patterns"][metric]
        if section["state"] != "ok":
            pattern_rows.append([metric, "", "", section["state"]])
            continue
        pattern_rows.extend(
            [metric, row["label"], row[metric], "row"] for row in section["rows"]
        )
        if section["below_floor"]:
            pattern_rows.append([metric, BELOW, section["below_floor"], "below_floor"])

    def destination_rows(name: str) -> list[list[Any]]:
        section = view[name]
        rows = [
            [
                x["label"],
                x["clicks"],
                x["rate"],
                "capped" if x["rate_capped"] else "",
                "row",
            ]
            for x in section["rows"]
        ]
        if section["below_floor"]:
            rows.append([BELOW, section["below_floor"], "", "", "below_floor"])
        if section["state"] != "ok":
            return [["", "", "", "", section["state"]]]
        return rows

    def views(name: str) -> list[list[Any]]:
        t = view[name]
        if t["state"] != "ok":
            return [["", "", t["state"]]]
        rows = [[x["label"], x["views"], "row"] for x in t["rows"]]
        if t["below_floor"]:
            rows.append([BELOW, t["below_floor"], "below_floor"])
        return rows

    def clicks(name: str) -> list[list[Any]]:
        t = view[name]
        if t["state"] != "ok":
            return [["", "", t["state"]]]
        return [[x["label"], x["clicks"], "row"] for x in t["rows"]]

    files = {
        "owner_tiles.csv": render_csv(
            [
                "tile",
                "status",
                "value",
                "previous_window",
                "change",
                "note",
                "coverage",
            ],
            tile_rows,
        ),
        "owner_daily.csv": render_csv(
            [
                "day_utc",
                "views",
                "views_status",
                "clicks",
                "clicks_status",
                "click_rate",
                "note",
                "collection",
            ],
            daily_rows,
        ),
        "owner_time_patterns.csv": render_csv(
            ["metric", "utc_weekday_and_display_hour", "count", "row_type"],
            pattern_rows,
        ),
        "owner_links.csv": render_csv(
            ["link", "clicks", "clicks_per_100_page_views", "note", "row_type"],
            destination_rows("links"),
        ),
        "owner_social_icons.csv": render_csv(
            ["social_icon", "clicks", "clicks_per_100_page_views", "note", "row_type"],
            destination_rows("social_icons"),
        ),
        "owner_sources.csv": render_csv(_TABLE_HEADER, views("sources")),
        "owner_devices.csv": render_csv(_TABLE_HEADER, views("devices")),
        "owner_countries.csv": render_csv(_TABLE_HEADER, views("countries")),
        "owner_clicks_by_source.csv": render_csv(
            ["label", "clicks", "row_type"], clicks("clicks_by_source")
        ),
        "owner_clicks_by_country.csv": render_csv(
            ["label", "clicks", "row_type"], clicks("clicks_by_country")
        ),
    }
    if "audience_overview" in view:
        overview = view["audience_overview"]
        audience_rows: list[list[Any]] = []
        for row in overview["platforms"]:
            audience_rows.append(
                [
                    "platform",
                    row["platform"],
                    row["metric"],
                    row["kind"],
                    "" if row["value"] is None else row["value"],
                    row["state"],
                    row["as_of_utc"] or "",
                    row["source_label"],
                    "yes" if row["stale"] else "no",
                    "" if row["stale_days"] is None else row["stale_days"],
                    "" if row["views_per_1000"] is None else row["views_per_1000"],
                    row["definition"] or "",
                ]
            )
        for key in ("combined_followers", "community_members"):
            item = overview[key]
            audience_rows.append(
                [
                    "summary",
                    "",
                    key,
                    "audience" if key == "combined_followers" else "community",
                    "" if item["value"] is None else item["value"],
                    item["state"],
                    "",
                    "",
                    "yes" if item["any_stale"] else "no",
                    "",
                    "",
                    "",
                ]
            )
        traffic = overview["traffic"]
        gap_note = SPANS_GAP if traffic["spans_collection_gap"] else ""
        for key in ("page_views", "clicks", "click_rate"):
            item = traffic[key]
            note_parts: list[str] = []
            if key == "click_rate" and item.get("capped"):
                note_parts.append("capped")
            if gap_note:
                note_parts.append(gap_note)
            audience_rows.append(
                [
                    "traffic",
                    "",
                    key,
                    "traffic",
                    "" if item["value"] is None else item["value"],
                    item["state"],
                    "",
                    "",
                    "",
                    "",
                    "",
                    "; ".join(note_parts),
                ]
            )
        for key in ("views_per_1000_followers", "clicks_per_1000_followers"):
            item = overview["ratios"][key]
            audience_rows.append(
                [
                    "ratio",
                    "",
                    key,
                    "ratio",
                    "" if item["value"] is None else item["value"],
                    item["state"],
                    "",
                    "",
                    "",
                    "",
                    "",
                    gap_note,
                ]
            )
        files["owner_audience_overview.csv"] = render_csv(
            [
                "section",
                "platform",
                "metric",
                "kind",
                "value",
                "status",
                "as_of_utc",
                "source",
                "stale",
                "stale_days",
                "views_per_1000",
                "note",
            ],
            audience_rows,
        )
    return files


def csv_files(
    report: dict[str, Any],
    *,
    generated_at: datetime,
    requested: dict[str, Any] | None = None,
) -> dict[str, bytes]:
    """File name to bytes, in a fixed order."""
    meta = _meta_rows(report, generated_at, requested or {})
    if "groups" in report:
        meta.append(["rollup_digest_v1", report["groups"]["rollup_digest"]])
    files: dict[str, bytes] = {
        "metadata.csv": render_csv(["key", "value"], meta),
        "funnel.csv": render_csv(
            ["step", "value", "status", "coverage"], _funnel_rows(report)
        ),
    }
    for key, name in _SECTIONS:
        files[name] = render_csv(_TABLE_HEADER, _table_rows(report[key]))
    files["click_matrix.csv"] = render_csv(
        ["source", "destination", "clicks", "row_type"],
        _pair_rows(report["click_matrix"], "source"),
    )
    files["click_flows.csv"] = render_csv(
        ["flow", "clicks", "share_of_shown_clicks_percent", "row_type"],
        _flow_rows(report["click_matrix"]),
    )
    files["click_countries.csv"] = render_csv(
        ["country", "destination", "clicks", "row_type"],
        _pair_rows(report["click_countries"], "country"),
    )
    files["bot_classes.csv"] = render_csv(
        ["class", "name", "views", "share_percent", "row_type"], _bot_rows(report)
    )
    files["bot_reasons.csv"] = render_csv(
        _TABLE_HEADER, _table_rows(report["bots"]["reasons"])
    )
    if "groups" in report:
        files["groups.csv"] = render_csv(
            ["group", "route_class", "clicks", "status"],
            group_csv_rows(report["groups"]),
        )
    cov = report["coverage"]
    if cov["gaps"] or cov["partial"]:
        # Days with no collection are rows here, never zero rows in another file.
        files["gaps.csv"] = render_csv(
            ["day", "status", "reason"],
            [[g["day"], "gap", g["reason"]] for g in cov["gaps"]]
            + [[p["day"], "partial", "+".join(p["reasons"])] for p in cov["partial"]],
        )
    if "social" in report:
        files["social.csv"] = render_csv(CSV_HEADER, social_csv_rows(report["social"]))
    if "private_analytics" in report:
        files["private_analytics.csv"] = render_csv(
            PRIVATE_HEADER, private_csv_rows(report["private_analytics"])
        )
    if "anonymous" in report:
        section = report["anonymous"]
        rows = [
            [
                "anonymous opted-out totals",
                "input status",
                section["status"],
                "",
                "status",
            ]
        ]
        for metric in ("views", "clicks"):
            rows.extend(
                [
                    "anonymous opted-out totals",
                    metric,
                    *row,
                ]
                for row in _table_rows(section[metric])
            )
        files["anonymous_opted_out.csv"] = render_csv(
            [
                "section",
                "metric",
                "target",
                "count",
                "row_type",
            ],
            rows,
        )
    files.update(owner_csv_files(owner_view(report)))
    return files


def _open_dir(out_dir: Path) -> int:
    """Open ``out_dir`` one component at a time, never following a link.

    Every step is an ``openat`` with ``O_DIRECTORY | O_NOFOLLOW`` relative to
    the descriptor of the step before, and a missing component is created with
    ``mkdirat`` (mode 0700) and then opened the same way, so there is no gap
    between a check and the open. The result must be a directory owned by the
    current user. Messages never repeat a path.
    """
    flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0)
    absolute = Path(os.path.abspath(out_dir))
    fd = os.open(absolute.anchor, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in absolute.parts[1:]:
            try:
                try:
                    nxt = os.open(part, flags, dir_fd=fd)
                except FileNotFoundError:
                    os.mkdir(part, 0o700, dir_fd=fd)
                    nxt = os.open(part, flags, dir_fd=fd)
            except OSError:
                raise ValueError(
                    "--csv path must be a real directory (no symlinks)"
                ) from None
            os.close(fd)
            fd = nxt
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
            raise ValueError("--csv directory must be a directory you own")
    except BaseException:
        os.close(fd)
        raise
    return fd


def write_csv_dir(out_dir: Path, files: dict[str, bytes]) -> list[str]:
    """Write the files into ``out_dir`` (created owner-only if missing).

    The directory is walked with no-follow opens (see ``_open_dir``) and every
    file is created relative to its descriptor with ``O_NOFOLLOW``: a link at
    any component or at a file name is refused. An existing regular file of
    the same name is replaced and set to mode 0600 (failing closed).
    """
    dir_fd = _open_dir(out_dir)
    written: list[str] = []
    try:
        for name, data in files.items():
            fd = os.open(
                name,
                os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0),
                0o600,
                dir_fd=dir_fd,
            )
            with os.fdopen(fd, "wb") as handle:
                os.fchmod(handle.fileno(), 0o600)
                handle.write(data)
            written.append(name)
    finally:
        os.close(dir_fd)
    return written


def utc_now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)
