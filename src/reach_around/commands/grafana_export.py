# SPDX-License-Identifier: Apache-2.0
"""``reach-around grafana-export --input EXPORT --output STORE``.

Turns a local D1 export into the small SQLite file Grafana reads (see
docs/grafana.md). No network call and no token: the export is made by the owner
with a read-only query, and only floored daily aggregates reach the file.

Exit codes: 0 store written; 2 usage problem, a refused export, or an output
path that cannot be used.
"""

from __future__ import annotations

import argparse
import re
import sqlite3
import sys
from datetime import date
from pathlib import Path

from reach_around.config import ConfigError, load_site_config
from reach_around.config.cutover import utc_today
from reach_around.counts.history import HistoryError, read_history
from reach_around.funnel.archive import ArchiveError, load_archive
from reach_around.funnel.blog_adapter import DEFAULT_SITE as BLOG_SITE
from reach_around.funnel.blog_adapter import load_blog_exports
from reach_around.funnel.export import ExportError, load_exports
from reach_around.funnel.grafana import (
    GrafanaExportError,
    build_subset,
    write_store,
)
from reach_around.funnel.groups import group_map
from reach_around.funnel.report import FLOOR

EXIT_OK = 0
EXIT_USAGE = 2
_SITE = re.compile(r"[a-z0-9][a-z0-9-]{0,19}")
_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")


def _cutover(text: str | None) -> date | None:
    if text is None:
        return None
    if not _DAY.fullmatch(text):
        raise ValueError("--cutover must be a date like 2026-11-01")
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise ValueError("--cutover is not a real date") from None


def run_grafana_export(args: argparse.Namespace) -> int:
    try:
        if not _SITE.fullmatch(args.site):
            raise ValueError("--site must be a short lowercase slug")
        if args.floor < FLOOR:
            raise ValueError(f"--floor cannot be below {FLOOR}")
        if args.format == "blog-d1":
            if args.site != BLOG_SITE:
                raise ValueError("--format blog-d1 requires --site blog")
            export = load_blog_exports(list(args.input), site=args.site)
        else:
            export = load_exports(list(args.input))
        subset = build_subset(
            export,
            site=args.site,
            floor=args.floor,
            cutover=_cutover(args.cutover),
            today=utc_today(),
            groups=group_map(load_site_config(args.config)) if args.config else None,
        )
        if args.history is not None:
            subset.with_history(read_history(args.history))
        if args.archive is not None:
            subset.with_archive(
                load_archive(args.archive, site=args.site, today=utc_today())
            )
        write_store(args.output, subset)
    except (
        ExportError,
        GrafanaExportError,
        ArchiveError,
        HistoryError,
        ConfigError,
        ValueError,
    ) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except (OSError, sqlite3.Error):
        print("error: could not write the output file", file=sys.stderr)
        return EXIT_USAGE
    counts = subset.counts()
    detail = ", ".join(f"{name} {n}" for name, n in counts.items())
    print(
        f"wrote {args.output.name}: site {subset.site}, floor {subset.floor}, "
        f"{sum(counts.values())} rows ({detail})"
    )
    return EXIT_OK


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = subparsers.add_parser(
        "grafana-export",
        help="write the floored daily aggregates Grafana reads, from a local D1 export",
        description="Read an export of the Worker's aggregate tables (the same "
        "files `reach-around report` reads) and write one SQLite file with the "
        "documented Grafana subset: daily views by bot class, and human-likely "
        "views by page, source and country, plus link clicks per day. No row "
        f"under the privacy floor of {FLOOR} views is written alone. No network "
        "call, no token, no raw or per-visitor data. See docs/grafana.md. "
        "Exit 0 on success, 2 for a usage problem or a refused export.",
    )
    parser.add_argument(
        "--input",
        type=Path,
        action="append",
        required=True,
        metavar="PATH",
        help="export file, JSON or CSV (repeatable; one file per table for CSV)",
    )
    parser.add_argument(
        "--output",
        type=Path,
        required=True,
        metavar="PATH",
        help="SQLite file to write (replaced whole; only a file this job made)",
    )
    parser.add_argument("--site", default="links", help="site id (default links)")
    parser.add_argument(
        "--format",
        choices=("reach-around", "blog-d1"),
        default="reach-around",
        help="input export schema: reach-around (default) or blog-d1 for standalone "
        "no-php-no-cry D1 aggregate exports (requires --site blog)",
    )
    parser.add_argument(
        "--floor",
        type=int,
        default=FLOOR,
        help=f"privacy floor in views (default and minimum {FLOOR}); raise only",
    )
    parser.add_argument(
        "--cutover",
        metavar="YYYY-MM-DD",
        help="the cutover UTC day; adds metadata, a Grafana annotation marker, "
        "and the window era. Nothing is added when unset or still ahead",
    )
    parser.add_argument(
        "--archive",
        type=Path,
        metavar="DIR",
        help="the analytics-archive directory; adds the monthly series "
        "(25 closed months, floored). Daily data stays at 90 days",
    )
    parser.add_argument("--history", type=Path, help="numbers.history_file JSONL path")
    parser.add_argument(
        "--config", type=Path, help="site configuration for click groups"
    )
    parser.set_defaults(func=run_grafana_export)
