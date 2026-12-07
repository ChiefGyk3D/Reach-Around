# SPDX-License-Identifier: Apache-2.0
"""AI usage summary."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from reach_around.sponsor.ai import Ledger


def register(
    parsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    ai = parsers.add_parser("ai", help="AI usage")
    sub = ai.add_subparsers(required=True)
    usage = sub.add_parser("usage", help="show current month totals")
    usage.add_argument("--ledger", type=Path, required=True)
    usage.set_defaults(func=run)


def run(args: argparse.Namespace) -> int:
    try:
        totals = Ledger(args.ledger).usage()
    except (OSError, ValueError, KeyError, TypeError, ArithmeticError):
        print("error: ledger unavailable or invalid", file=sys.stderr)
        return 1
    for provider, (count, total) in sorted(totals.items()):
        print(f"{provider}: {count} calls, USD {total}")
    return 0
