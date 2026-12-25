# SPDX-License-Identifier: Apache-2.0
"""``reach-around parity --site DIR --expected EXPORT``.

Compares the links in a built site with a link list the owner exported from the
old page, verifies internal ``tab:`` targets and affiliate disclosures, and
optionally checks the tab bar against ``--config`` and published outputs
against ``--manifest``. It makes no network call. Output is counts and
generated synthetic references only.

Exit codes: 0 parity; 1 differences; 2 cannot tell (bad input, empty site).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from reach_around.linkparity import (
    ParityError,
    compare,
    load_config,
    load_expected_export,
    load_manifest,
    load_redirects,
    read_site,
    render,
)

EXIT_PARITY = 0
EXIT_DIFFERENCES = 1
EXIT_CANNOT_TELL = 2


def run_parity(args: argparse.Namespace) -> int:
    try:
        expected_export = load_expected_export(args.expected)
        redirects = load_redirects(args.redirects) if args.redirects else None
        config = load_config(args.config) if args.config else None
        manifest = load_manifest(args.manifest) if args.manifest else None
        root_tab_id = (
            config.tabs[0].id
            if config and config.tabs
            else (expected_export.tabs[0].tab_id if expected_export.tabs else None)
        )
        site = read_site(args.site, root_tab_id=root_tab_id)
        report = compare(
            site,
            expected_export.entries,
            redirects,
            check_order=not args.ignore_order,
            config=config,
            expected_tabs=expected_export.tabs,
            manifest=manifest,
        )
    except ParityError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_CANNOT_TELL
    sys.stdout.write(render(report, accept_redirects=args.accept_redirects))
    diffs = report.differences(accept_redirects=args.accept_redirects)
    return EXIT_PARITY if diffs == 0 else EXIT_DIFFERENCES


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = subparsers.add_parser(
        "parity",
        help="compare the built site's links with an exported link list",
        description="Compare the links in a built site (the --out directory of "
        "'build') with a link list exported from the old page (CSV or JSON "
        "with url and label; see docs/parity.md). Verifies internal tab: "
        "targets, affiliate rel='sponsored' and disclosures, and optionally "
        "tab bars (--config) and the build manifest (--manifest). No network "
        "call. Output is counts and synthetic references only. Exit 0 parity, "
        "1 differences, 2 cannot tell.",
    )
    parser.add_argument("--site", type=Path, required=True, help="built site directory")
    parser.add_argument(
        "--expected", type=Path, required=True, help="export file, .csv or .json"
    )
    parser.add_argument(
        "--config",
        type=Path,
        help="site config YAML; verifies tab bar links, labels, order, "
        "aria-current, configured internal tab: links, affiliate flags, and "
        "_redirects against the built site",
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        help="build manifest JSON (from 'build --manifest'); cross-checks "
        "published links, destination kinds, and optional pages/redirects",
    )
    parser.add_argument(
        "--redirects",
        type=Path,
        help="owner-listed redirects (from,to) as .csv or .json; lets a link "
        "that only differs by a known redirect be named 'redirect only'",
    )
    parser.add_argument(
        "--accept-redirects",
        action="store_true",
        help="do not count a redirect-only match as a difference",
    )
    parser.add_argument(
        "--ignore-order",
        action="store_true",
        help="do not report links that are in a different order",
    )
    parser.set_defaults(func=run_parity)
