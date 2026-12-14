# SPDX-License-Identifier: Apache-2.0
"""Keep migration patterns within D1's stricter limit than local SQLite."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

WORKER = Path(__file__).resolve().parents[1] / "worker"
# https://developers.cloudflare.com/d1/platform/limits/ (2026-12-14)
MAX_PATTERN_BYTES = 50

# Skip comments and unrelated strings, including doubled SQL quotes.
TOKENS = re.compile(r"--[^\n]*|/\*.*?\*/|'(?:''|[^'])*'|\w+|\S", re.DOTALL)


def _oversized_patterns(sql: str) -> list[str]:
    errors = []
    operator = ""
    for match in TOKENS.finditer(sql):
        part = match.group()
        if part.startswith(("--", "/*")) or part == "(":
            continue
        if operator in {"LIKE", "GLOB"} and part.startswith("'"):
            size = len(part[1:-1].replace("''", "'").encode("utf-8"))
            if size > MAX_PATTERN_BYTES:
                line = sql.count("\n", 0, match.start()) + 1
                errors.append(f"line {line}: {operator} pattern is {size} bytes")
        operator = part.upper()
    return errors


@pytest.mark.parametrize("directory", ["migrations", "leads-migrations"])
def test_d1_migration_patterns(directory: str) -> None:
    migrations = sorted((WORKER / directory).glob("*.sql"))
    assert migrations, f"No migrations in {directory}"
    errors = [
        f"{directory}/{path.name}: {error}"
        for path in migrations
        for error in _oversized_patterns(path.read_text(encoding="utf-8"))
    ]
    assert not errors, "\n".join(errors)


@pytest.mark.parametrize("operator", ["like", "Glob"])
def test_pattern_limit_counts_decoded_utf8_bytes(operator: str) -> None:
    boundary = "é" * 24 + "''x"
    sql = (
        f"-- value LIKE '{boundary}x'\n"
        f"value {operator} '{boundary}' OR value NOT {operator} /* pattern */\n"
        f"('{boundary}x')"
    )
    assert _oversized_patterns(sql) == [
        f"line 3: {operator.upper()} pattern is 51 bytes"
    ]
