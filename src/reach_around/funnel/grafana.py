# SPDX-License-Identifier: Apache-2.0
"""The Grafana read subset: floored daily aggregates in a local SQLite file.

Grafana never gets a Cloudflare token, the Worker's database or a raw table.
The owner exports the Worker's aggregate tables with a read-only query (the same
export ``reach-around report`` reads), and this job turns that export into one
small SQLite file holding only the tables named in ``TABLES``. Grafana reads
that file and nothing else.

What the subset leaves out on purpose: unique-visitor counts (they do not add
up across cells), region and city, browser, system, language, window size and
network type, bot reasons, leads and every raw row. Click
rows are counted per day and link; no click row is copied.

The privacy floor is the report's: per day and per table, a cell under the floor
is never written alone. The small cells are merged into one ``OTHER`` row only
when the merge reaches the floor, using the same rule as the report (the
largest shown cell joins the merged row whenever something is hidden). It is
label suppression, not k-anonymity; a reader who holds two days or two tables
can still subtract. The output is deterministic: rows are sorted, nothing
carries a clock, and the file is built in one pass and moved into place whole.

Only the newest 90 days of daily data are kept, counted back from the export
reference date, so a long export cannot carry older data into the file. The
monthly series (``*_monthly``) comes only from the 25 month archive
(``reach_around.funnel.archive``), which is floored before it is written.
"""

from __future__ import annotations

import contextlib
import os
import sqlite3
import stat
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

from reach_around.config.era import UNKNOWN, classify_window
from reach_around.counts.history import History
from reach_around.funnel.export import Export
from reach_around.funnel.gaps import coverage_for_window
from reach_around.funnel.groups import rollup
from reach_around.funnel.report import (
    FLOOR,
    OVERFLOW_LINK,
    _geo_label,
    _source_label,
    _suppress,
    _utc_day,
)

SCHEMA_VERSION = 5
RETENTION_DAYS = 90  # the ceiling for local copies (analytics-design, threat B2)
OTHER = "(below the floor)"
APPLICATION_ID = 0x52410335  # marks a file this job made, so it never overwrites others

TABLES: dict[str, tuple[str, ...]] = {
    "grafana_counts_daily": ("day", "platform", "metric", "value"),
    "grafana_groups_daily": ("day", "group_id", "route_class", "clicks"),
    "grafana_kit_daily": ("day", "kind", "events"),
    "grafana_meta": ("key", "value"),
    "grafana_annotations": ("day", "text"),
    "grafana_views_daily": ("day", "bot_class", "views"),
    "grafana_pages_daily": ("day", "page", "views"),
    "grafana_sources_daily": ("day", "source", "views"),
    "grafana_countries_daily": ("day", "country", "views"),
    "grafana_clicks_daily": ("day", "link_id", "clicks"),
    # The monthly series (issue #399): from the 25 month archive, floored before
    # it was archived. Empty unless an archive directory is given. month is UTC
    # YYYY-MM; a label total is a sum of archived (already floored) cells.
    "grafana_clicks_monthly": ("month", "link_id", "clicks"),
    "grafana_sources_monthly": ("month", "source", "clicks"),
    "grafana_countries_monthly": ("month", "country", "clicks"),
    # Days with no or partial collection (issue #402). A day listed here has no row of
    # zeros in the tables above: draw it as a gap. status is gap or partial; reason is
    # outage, quota, kill_switch or site_kill_switch (joined with +).
    "grafana_gaps_daily": ("day", "status", "reason"),
}

_DDL = """
CREATE TABLE grafana_counts_daily (
    day TEXT NOT NULL, platform TEXT NOT NULL, metric TEXT NOT NULL,
    value INTEGER NOT NULL, PRIMARY KEY(day, platform, metric)
) WITHOUT ROWID;
CREATE TABLE grafana_groups_daily (
    day TEXT NOT NULL, group_id TEXT NOT NULL, route_class TEXT NOT NULL,
    clicks INTEGER NOT NULL, PRIMARY KEY(day, group_id, route_class)
) WITHOUT ROWID;
CREATE TABLE grafana_kit_daily (
    day TEXT NOT NULL, kind TEXT NOT NULL, events INTEGER NOT NULL,
    PRIMARY KEY(day, kind)
) WITHOUT ROWID;
CREATE TABLE grafana_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID;
CREATE TABLE grafana_annotations (
    day TEXT NOT NULL PRIMARY KEY, text TEXT NOT NULL
) WITHOUT ROWID;
CREATE TABLE grafana_views_daily (
    day TEXT NOT NULL, bot_class TEXT NOT NULL, views INTEGER NOT NULL,
    PRIMARY KEY (day, bot_class)
) WITHOUT ROWID;
CREATE TABLE grafana_pages_daily (
    day TEXT NOT NULL, page TEXT NOT NULL, views INTEGER NOT NULL,
    PRIMARY KEY (day, page)
) WITHOUT ROWID;
CREATE TABLE grafana_sources_daily (
    day TEXT NOT NULL, source TEXT NOT NULL, views INTEGER NOT NULL,
    PRIMARY KEY (day, source)
) WITHOUT ROWID;
CREATE TABLE grafana_countries_daily (
    day TEXT NOT NULL, country TEXT NOT NULL, views INTEGER NOT NULL,
    PRIMARY KEY (day, country)
) WITHOUT ROWID;
CREATE TABLE grafana_clicks_daily (
    day TEXT NOT NULL, link_id TEXT NOT NULL, clicks INTEGER NOT NULL,
    PRIMARY KEY (day, link_id)
) WITHOUT ROWID;
CREATE TABLE grafana_clicks_monthly (
    month TEXT NOT NULL, link_id TEXT NOT NULL, clicks INTEGER NOT NULL,
    PRIMARY KEY (month, link_id)
) WITHOUT ROWID;
CREATE TABLE grafana_sources_monthly (
    month TEXT NOT NULL, source TEXT NOT NULL, clicks INTEGER NOT NULL,
    PRIMARY KEY (month, source)
) WITHOUT ROWID;
CREATE TABLE grafana_countries_monthly (
    month TEXT NOT NULL, country TEXT NOT NULL, clicks INTEGER NOT NULL,
    PRIMARY KEY (month, country)
) WITHOUT ROWID;
CREATE TABLE grafana_gaps_daily (
    day TEXT NOT NULL, status TEXT NOT NULL, reason TEXT NOT NULL,
    PRIMARY KEY (day)
) WITHOUT ROWID;
"""


class GrafanaExportError(ValueError):
    """The store could not be written. The message never holds export data."""


@dataclass
class Subset:
    counts_daily: list[tuple[str, str, str, int]] = field(default_factory=list)
    groups_daily: list[tuple[str, str, str, int]] = field(default_factory=list)
    kit_daily: list[tuple[str, str, int]] = field(default_factory=list)
    site: str = "links"
    floor: int = FLOOR
    oldest: str = ""
    cutover_utc: str | None = None
    window_era: str | None = None
    annotations: list[tuple[str, str]] = field(default_factory=list)
    views: list[tuple[str, str, int]] = field(default_factory=list)
    pages: list[tuple[str, str, int]] = field(default_factory=list)
    sources: list[tuple[str, str, int]] = field(default_factory=list)
    countries: list[tuple[str, str, int]] = field(default_factory=list)
    clicks: list[tuple[str, str, int]] = field(default_factory=list)
    gaps: list[tuple[str, str, str]] = field(default_factory=list)
    clicks_monthly: list[tuple[str, str, int]] = field(default_factory=list)
    sources_monthly: list[tuple[str, str, int]] = field(default_factory=list)
    countries_monthly: list[tuple[str, str, int]] = field(default_factory=list)

    def with_archive(self, records: list[dict[str, Any]]) -> None:
        """Add the monthly series from validated archive records (already floored)."""
        annotations_by_day = dict(self.annotations)
        for rec in records:
            if rec["floor"] < self.floor:
                raise GrafanaExportError(
                    "the archive floor is below the requested Grafana floor"
                )
            month = rec["month"]
            if not rec["capacity_ok"]:
                month_day = f"{month}-01"
                note = (
                    f"Archive partial month ({month}): "
                    "counting capacity reached; totals may be incomplete"
                )
                existing = annotations_by_day.get(month_day)
                if existing is None:
                    annotations_by_day[month_day] = note
                elif note not in existing:
                    annotations_by_day[month_day] = f"{existing}; {note}"
            per_link: dict[str, int] = defaultdict(int)
            per_source: dict[str, int] = defaultdict(int)
            per_country: dict[str, int] = defaultdict(int)
            for r in rec["sources"]:
                per_link[r["link_id"]] += r["clicks"]
                per_source[r["label"]] += r["clicks"]
            for r in rec["countries"]:
                per_country[r["label"]] += r["clicks"]
            self.clicks_monthly += [(month, k, v) for k, v in sorted(per_link.items())]
            self.sources_monthly += [
                (month, k, v) for k, v in sorted(per_source.items())
            ]
            self.countries_monthly += [
                (month, k, v) for k, v in sorted(per_country.items())
            ]
        self.annotations = sorted(annotations_by_day.items())

    def with_history(self, history: History) -> None:
        public_metrics = {
            "twitch": {"followers", "subscribers"},
            "kick": {"followers", "subscribers"},
            "youtube": {"subscribers"},
        }
        public = History(
            tuple(
                r
                for r in history.records
                if r.metric in public_metrics.get(r.platform, set())
                and r.api_provider in {None, "youtube_data_api"}
                and (r.api_provider != "youtube_data_api" or r.platform == "youtube")
                and (
                    r.platform != "youtube"
                    or r.source != "api"
                    or r.api_provider == "youtube_data_api"
                )
                and r.source in {"api", "hand_kept"}
            )
        )
        pairs = {(r.platform, r.metric) for r in public.records}
        self.counts_daily = sorted(
            (day.isoformat(), platform, metric, point.value)
            for platform, metric in pairs
            for day, point in public.series(platform, metric).by_day().items()
            if point.value >= self.floor and day.isoformat() >= self.oldest
        )

    def counts(self) -> dict[str, int]:
        return {
            "grafana_counts_daily": len(self.counts_daily),
            "grafana_groups_daily": len(self.groups_daily),
            "grafana_kit_daily": len(self.kit_daily),
            "grafana_annotations": len(self.annotations),
            "grafana_views_daily": len(self.views),
            "grafana_pages_daily": len(self.pages),
            "grafana_sources_daily": len(self.sources),
            "grafana_countries_daily": len(self.countries),
            "grafana_clicks_daily": len(self.clicks),
            "grafana_gaps_daily": len(self.gaps),
            "grafana_clicks_monthly": len(self.clicks_monthly),
            "grafana_sources_monthly": len(self.sources_monthly),
            "grafana_countries_monthly": len(self.countries_monthly),
        }


def _floor_days(
    per_day: dict[str, dict[str, int]],
    floor: int,
    pinned: frozenset[str] = frozenset(),
) -> list[tuple[str, str, int]]:
    out: list[tuple[str, str, int]] = []
    for day in sorted(per_day):
        result = _suppress(per_day[day], floor, pinned)
        out.extend((day, label, views) for label, views in result.shown)
        if result.other:
            out.append((day, OTHER, result.other))
    return sorted(out)


def build_subset(
    export: Export,
    *,
    site: str = "links",
    floor: int = FLOOR,
    cutover: date | None = None,
    today: date | None = None,
    groups: dict[str, str] | None = None,
) -> Subset:
    """Reduce a validated export to the documented, floored daily subset."""
    if floor < FLOOR:
        raise ValueError(f"the floor cannot be below {FLOOR}")
    classes: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    pages: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    sources: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    countries: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    clicks: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    view_rows = [r for r in export.view_daily if r["site"] == site]
    has_clicks = False
    click_rows: list[dict[str, Any]] = []
    if "click_events" in export.present or export.click_events:
        has_clicks = True
        click_rows = [
            {
                "day": _utc_day(c["ts"]),
                "link_id": c["link_id"],
                "destination_kind": c.get("destination_kind", "link"),
                "clicks": 1,
            }
            for c in export.click_events
            if c.get("site", "links") == site
        ]
    elif "click_country_daily" in export.present or export.click_country_daily:
        has_clicks = True
        click_rows = [
            {
                "day": r["day"],
                "link_id": r["link_id"],
                "destination_kind": r.get("destination_kind", "link"),
                "clicks": r["clicks"],
            }
            for r in export.click_country_daily
            if r.get("site", "links") == site
        ]
    elif "click_src_daily" in export.present or export.click_src_daily:
        has_clicks = True
        click_rows = [
            {
                "day": r["day"],
                "link_id": r["link_id"],
                "destination_kind": r.get("destination_kind", "link"),
                "clicks": r["clicks"],
            }
            for r in export.click_src_daily
            if r.get("site", "links") == site
        ]
    current_day = today or datetime.now(UTC).date()
    oldest = (current_day - timedelta(days=RETENTION_DAYS - 1)).isoformat()
    newest = current_day.isoformat()
    days = (
        [r["day"] for r in view_rows]
        + [c["day"] for c in click_rows if c["day"] <= newest]
        + [
            _utc_day(e["ts"])
            for e in export.kit_events
            if e.get("site", "links") == site
        ]
    )
    for r in view_rows:
        if r["day"] < oldest:
            continue
        classes[r["day"]][r["bot_class"]] += r["views"]
        if r["bot_class"] == "h":
            pages[r["day"]][r["page"]] += r["views"]
            sources[r["day"]][_source_label(r["src_kind"], r["src"])] += r["views"]
            countries[r["day"]][_geo_label(r["country"], "", "", "country")] += r[
                "views"
            ]
    for c in click_rows:
        if oldest <= c["day"] <= newest:
            clicks[c["day"]][c["link_id"]] += c["clicks"]
    printed_clicks = _floor_days(clicks, floor)
    group_rows: list[tuple[str, str, str, int]] = []
    if groups is not None and has_clicks:
        kinds: dict[tuple[str, str], set[str]] = defaultdict(set)
        for c in click_rows:
            if oldest <= c["day"] <= newest:
                kinds[c["day"], c["link_id"]].add(c["destination_kind"])
        withheld_days = {day for day, label, _ in printed_clicks if label == OTHER}
        by_day: dict[str, dict[str, list[dict[str, Any]]]] = defaultdict(
            lambda: {"link": [], "social_icon": []}
        )
        for day, label, count in printed_clicks:
            if day in withheld_days or label == OVERFLOW_LINK:
                continue
            route_kinds = kinds[day, label]
            # A combined link row cannot safely be split into multiple kinds.
            if len(route_kinds) == 1:
                kind = next(iter(route_kinds))
                by_day[day][kind].append({"label": label, "views": count})
        for day, printed in sorted(by_day.items()):
            result = rollup(groups, printed, None)
            group_rows.extend(
                (day, r["group"], r["route_class"], r["clicks"]) for r in result["rows"]
            )
    kit_counts: dict[tuple[str, str], int] = defaultdict(int)
    unscoped = site != "links" and any("site" not in r for r in export.kit_events)
    if not unscoped:
        for event in export.kit_events:
            day = _utc_day(event["ts"])
            if (
                event.get("site", "links") == site
                and event["kind"] in ("view", "unlock")
                and day >= oldest
            ):
                kit_counts[day, event["kind"]] += 1
    kit_rows = sorted(
        (day, kind, count)
        for (day, kind), count in kit_counts.items()
        if count >= floor
    )
    cov = coverage_for_window(
        export.analytics_coverage,
        "analytics_coverage" in export.present,
        oldest,
        max([*days, *(r["day"] for r in export.analytics_coverage)], default=None),
        current_day,
    )
    gaps = sorted(
        [(g.day, "gap", g.reasons[0]) for g in cov.gaps]
        + [(p.day, "partial", "+".join(p.reasons)) for p in cov.partial]
    )
    retained_days = sorted(day for day in days if day >= oldest)
    since = date.fromisoformat(retained_days[0]) if retained_days else None
    until = date.fromisoformat(retained_days[-1]) if retained_days else None
    window_era = classify_window(since, until, cutover, current_day)
    # an arrived cutover is always marked; only the window era needs data
    active_cutover = cutover if cutover and cutover <= current_day else None
    return Subset(
        site=site,
        floor=floor,
        oldest=oldest,
        groups_daily=group_rows,
        kit_daily=kit_rows,
        cutover_utc=active_cutover.isoformat() if active_cutover else None,
        window_era=window_era if active_cutover and window_era != UNKNOWN else None,
        annotations=(
            [(active_cutover.isoformat(), "Reach Around cutover")]
            if active_cutover
            else []
        ),
        gaps=gaps,
        views=_floor_days(classes, floor, frozenset({"h"})),
        pages=_floor_days(pages, floor),
        sources=_floor_days(sources, floor),
        countries=_floor_days(countries, floor),
        clicks=printed_clicks,
    )


_SQLITE_MAGIC = b"SQLite format 3\x00"


def _is_ours(head: bytes) -> bool:
    """The SQLite header: magic string, and the application id at offset 68."""
    return (
        len(head) >= 72
        and head.startswith(_SQLITE_MAGIC)
        and int.from_bytes(head[68:72], "big") == APPLICATION_ID
    )


def _open_parent(path: Path) -> int:
    """Open the output directory without following a link in its last part."""
    try:
        return os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        raise GrafanaExportError(
            "the output directory does not exist or is a symbolic link"
        ) from None


def _check_target(dir_fd: int, name: str) -> None:
    try:
        st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    if not stat.S_ISREG(st.st_mode):
        raise GrafanaExportError("the output path is not a regular file")
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dir_fd)
    except OSError:
        raise GrafanaExportError("the output file cannot be read") from None
    try:
        head = os.read(fd, 100)
    finally:
        os.close(fd)
    if not _is_ours(head):
        raise GrafanaExportError(
            "the output file exists and is not a store made by this job; "
            "refusing to overwrite it"
        )


def _build_bytes(subset: Subset) -> bytes:
    con = sqlite3.connect(":memory:")
    try:
        con.execute(f"PRAGMA application_id = {APPLICATION_ID}")
        con.executescript(_DDL)
        data: dict[str, list[Any]] = {
            "grafana_counts_daily": subset.counts_daily,
            "grafana_groups_daily": subset.groups_daily,
            "grafana_kit_daily": subset.kit_daily,
            "grafana_meta": [
                *(
                    [("cutover_utc", subset.cutover_utc)]
                    if subset.cutover_utc is not None
                    else []
                ),
                ("floor", str(subset.floor)),
                ("schema_version", str(SCHEMA_VERSION)),
                ("site", subset.site),
                *(
                    [("window_era", subset.window_era)]
                    if subset.window_era is not None
                    else []
                ),
            ],
            "grafana_annotations": subset.annotations,
            "grafana_views_daily": subset.views,
            "grafana_pages_daily": subset.pages,
            "grafana_sources_daily": subset.sources,
            "grafana_countries_daily": subset.countries,
            "grafana_clicks_daily": subset.clicks,
            "grafana_gaps_daily": subset.gaps,
            "grafana_clicks_monthly": subset.clicks_monthly,
            "grafana_sources_monthly": subset.sources_monthly,
            "grafana_countries_monthly": subset.countries_monthly,
        }
        for table, rows in data.items():
            marks = ", ".join("?" for _ in TABLES[table])
            con.executemany(
                f"INSERT INTO {table} VALUES ({marks})",  # noqa: S608 - table names are the fixed TABLES keys, values are bound
                rows,
            )
        con.commit()
        con.execute("VACUUM")
        return con.serialize()
    finally:
        con.close()


def write_store(path: Path, subset: Subset) -> None:
    """Build the store in memory, write it beside ``path``, move it in whole.

    Every step is relative to a directory descriptor opened with no-follow, so a
    link in the output directory, or one swapped in later, is not followed.
    """
    payload = _build_bytes(subset)
    name = path.name
    if not name or name in (".", ".."):
        raise GrafanaExportError("the output path has no file name")
    dir_fd = _open_parent(path)
    tmp_name = f".grafana-{os.getpid()}-{os.urandom(4).hex()}.tmp"
    try:
        _check_target(dir_fd, name)
        fd = os.open(
            tmp_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o640,
            dir_fd=dir_fd,
        )
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name, dir_fd=dir_fd)
            raise
    finally:
        os.close(dir_fd)
