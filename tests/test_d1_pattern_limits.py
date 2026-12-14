# SPDX-License-Identifier: Apache-2.0
"""Keep migration patterns within D1's stricter limit than local SQLite."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

WORKER = Path(__file__).resolve().parents[1] / "worker"
# https://developers.cloudflare.com/d1/platform/limits/ (2026-12-14)
MAX_PATTERN_BYTES = 50
PATTERN_END = {")", ",", ";", "AND", "OR", "ESCAPE", "THEN"}

# Skip comments and unrelated strings, including doubled SQL quotes.
TOKENS = re.compile(r"--[^\n]*|/\*.*?\*/|'(?:''|[^'])*'|\|\||\w+|\S", re.DOTALL)


def _pattern_size(tokens: list[re.Match[str]], start: int) -> int | None:
    """Count a literal concatenation, tracking parentheses inside the pattern."""
    size = depth = 0
    need_literal = True
    for i in range(start, len(tokens)):
        part = tokens[i].group()
        if need_literal:
            if part == "(":
                depth += 1
                continue
            if not part.startswith("'") or len(part) < 2:
                return None
            size += len(part[1:-1].replace("''", "'").encode("utf-8"))
            need_literal = False
        elif part == "||":
            need_literal = True
        elif part == ")" and depth:
            depth -= 1
        elif not depth and part.upper() in PATTERN_END:
            break
        else:
            return None
    return None if need_literal or depth else size


def _oversized_patterns(sql: str) -> list[str]:
    errors = []
    tokens = [m for m in TOKENS.finditer(sql) if not m.group().startswith(("--", "/*"))]
    for i, match in enumerate(tokens):
        operator = match.group().upper()
        if operator not in {"LIKE", "GLOB"}:
            continue
        size = _pattern_size(tokens, i + 1)
        if size is not None and size <= MAX_PATTERN_BYTES:
            continue
        first = next((t for t in tokens[i + 1 :] if t.group() != "("), match)
        line = sql.count("\n", 0, first.start()) + 1
        reason = (
            "must use only string literals joined by ||"
            if size is None
            else f"is {size} bytes"
        )
        errors.append(f"line {line}: {operator} pattern {reason}")
    return errors


@pytest.mark.parametrize("operator", ["LIKE", "GLOB"])
def test_concatenated_pattern_limit(operator: str) -> None:
    sql = f"value {operator} '{'x' * 50}' || 'y'"
    assert _oversized_patterns(sql) == [f"line 1: {operator} pattern is 51 bytes"]
    grouped = f"value {operator} ('{'é' * 24}' || /* split */ '''') || ('x')"
    assert _oversized_patterns(grouped) == []
    assert _oversized_patterns(grouped + " || 'y'") == [
        f"line 1: {operator} pattern is 51 bytes"
    ]


@pytest.mark.parametrize("pattern", ["col", "lower('x')", "'x' || col", "'x' + 1"])
def test_dynamic_pattern_is_refused(pattern: str) -> None:
    assert _oversized_patterns(f"value LIKE {pattern}") == [
        "line 1: LIKE pattern must use only string literals joined by ||"
    ]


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
