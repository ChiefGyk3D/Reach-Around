# SPDX-License-Identifier: Apache-2.0
"""Local owner-only sponsor pricing commands."""

from __future__ import annotations

import argparse
import json
import os
import stat
import sys
from decimal import Decimal
from pathlib import Path

from reach_around.sponsor.calculator import RateCardV2, calculate

MAX_CARD_BYTES = 1024 * 1024


def _read_card(path: Path) -> bytes:
    flags = (
        os.O_RDONLY
        | os.O_NOFOLLOW
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_CARD_BYTES:
            raise ValueError("invalid rate card file")
        data = bytearray()
        while chunk := os.read(fd, MAX_CARD_BYTES + 1 - len(data)):
            data.extend(chunk)
            if len(data) > MAX_CARD_BYTES:
                raise ValueError("rate card too large")
        return bytes(data)
    finally:
        os.close(fd)


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate rate card key")
        result[key] = value
    return result


def register(parsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    rates = parsers.add_parser("rates", help="calculate private sponsor rates")
    sub = rates.add_subparsers(required=True)
    draft = sub.add_parser(
        "draft",
        help="print an OWNER-ONLY negotiation sheet as JSON",
        description=(
            "Print private pricing to stdout. Each rate card line represents one "
            "placement. Supply as_of, anchor_multiplier and a platforms object "
            "keyed by line platform. Each snapshot needs currency, followers, "
            "views, engagement_rate (0 to 1), engagement_weight, audience, "
            "audience_multiplier, trust, as_of and reference. Live lines also "
            "need average_ccv. Use YYYY-MM-DD dates. Check inputs before use."
        ),
    )
    draft.add_argument(
        "--card", required=True, type=Path, help="private JSON rate card"
    )
    draft.set_defaults(func=run)


def run(args: argparse.Namespace) -> int:
    try:
        data = json.loads(
            _read_card(args.card), parse_float=Decimal, object_pairs_hook=_unique_keys
        )
        sheet = calculate(RateCardV2.model_validate(data))
    except (OSError, ValueError, ArithmeticError, RecursionError):
        print("error: rate card unavailable or invalid", file=sys.stderr)
        return 1
    print(sheet.render_json())
    return 0
