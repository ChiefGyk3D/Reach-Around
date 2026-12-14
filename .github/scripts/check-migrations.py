#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Expand, migrate, contract: keep D1 migrations safe to deploy ahead of the Worker.

Issue #768.

Run as `python3 -I .github/scripts/check-migrations.py [MIGRATIONS_DIR] [--schema]`
(default worker/migrations). The deploy applies migrations first and the Worker
second, so for a moment the OLD Worker runs against the NEW schema, and after a failed
deploy or an automatic rollback it stays there. A migration is therefore only
safe to ship with the Worker when the old code still works on it.

Rule: every migration is ADDITIVE (create table, create index, add column, insert)
unless its file carries the annotation line

    -- migration-phase: contract

which says a person decided the previous release no longer reads what is being
removed. A contract migration ships in a LATER release than the Worker that stopped
using the column or table, never in the same one. Statements refused without the
annotation: DROP (table, column, index, view, trigger), RENAME (table or column,
including ALTER ... RENAME) and DELETE FROM. ADD COLUMN, CREATE and INSERT pass.

Migrations 0001 to 0017 of the OLD worker chain were written before this rule
(0007 and 0008 contain a DELETE and a DROP TABLE). That chain was replaced by one
baseline (#1213), so CI checks worker/migrations and leads with `--no-legacy`; the
store keeps `--legacy-through 2` until its own baseline reset (#1214).
LEGACY_THROUGH remains the default for a folder run without a flag.

Second rule set (issue #1211, docs/design/schema-conventions.md): every NEW migration
must follow the schema conventions. "New" means numbered above the directory's entry
in SCHEMA_ALLOWLIST; worker/migrations has none left (-1: every file is checked, the
baseline of #1213 included), and the leads and store chains are checked from file 0001
on (SCHEMA_FROM_START, #1214). Rules (names in square brackets appear in each error
line): [strict] every table STRICT; [without-rowid] a composite key means WITHOUT
ROWID; [count-name] no count, cnt or *_count column (name it n); [count-shape] a
column named n is INTEGER NOT NULL CHECK (n >= 0); [key-shape] purge counters have exact
age-first keys. Other composite keys with site start (site, day, ...),
(site, month, ...) or (site, week, ...);
[no-day-tz] no day_tz column; [rebuild-pattern] a file that renames a table over
another follows the one rebuild pattern; [numbering] numbers above the allowlist are
unique and gapless.
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

LEGACY_THROUGH = 17
REPO_ROOT = Path(__file__).resolve().parents[2]
# Highest migration number per directory that predates the schema conventions. The leads
# and store chains left it when #1214 replaced them with one baseline each.
SCHEMA_ALLOWLIST = {
    # the baseline of #1213 replaced the old chain: nothing is exempt
    "worker/migrations": -1,
}
# Folders that were reset to one baseline (#1214) and have no pre-rule history left: the
# schema conventions apply to every file in them.
SCHEMA_FROM_START = (
    "worker/leads-migrations",
    "src/reach_around/store/migrations",
)
NO_LEGACY = -1  # below every migration number, 0000 included
ANNOTATION = re.compile(r"^\s*--\s*migration-phase:\s*contract\s*$", re.MULTILINE)
NAME = re.compile(r"^(\d{4})_[A-Za-z0-9_]+\.sql$")
BREAKING = (
    (
        re.compile(r"\bDROP\s+(TABLE|COLUMN|INDEX|VIEW|TRIGGER)\b", re.IGNORECASE),
        "DROP",
    ),
    (re.compile(r"\bRENAME\s+(TO|COLUMN)\b", re.IGNORECASE), "RENAME"),
    (re.compile(r"\bDELETE\s+FROM\b", re.IGNORECASE), "DELETE FROM"),
)


def strip_comments(sql: str) -> str:
    sql = re.sub(r"/\*.*?\*/", " ", sql, flags=re.DOTALL)
    return re.sub(r"--[^\n]*", " ", sql)


def problems(directory: Path, legacy_through: int = LEGACY_THROUGH) -> list[str]:
    found: list[str] = []
    for path in sorted(directory.glob("*.sql")):
        match = NAME.match(path.name)
        if match is None:
            found.append(f"{path.name}: the name must be NNNN_name.sql")
            continue
        if int(match.group(1)) <= legacy_through:
            continue
        text = path.read_text(encoding="utf-8")
        if ANNOTATION.search(text):
            continue
        body = strip_comments(text)
        for pattern, label in BREAKING:
            if pattern.search(body):
                found.append(
                    f"{path.name}: {label} breaks the previous Worker. Ship it "
                    "additive, or add the line '-- migration-phase: contract' in a "
                    "release AFTER the Worker stopped using it"
                )
    return found


# ---- schema conventions (#1211) ----------------------------------------

_IDENTIFIER = r'(?:"[^"]+"|`[^`]+`|\[[^\]]+\]|\w+)'
_CREATE = re.compile(
    r"\bCREATE\s+(?:TEMP(?:ORARY)?\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?"
    rf"(?:{_IDENTIFIER}\s*\.\s*)?({_IDENTIFIER})\s*"
    r"(?:\(|(?P<as_select>AS\b))",
    re.IGNORECASE,
)
_CONSTRAINT_NAME = re.compile(rf"^CONSTRAINT\s+{_IDENTIFIER}\s+", re.IGNORECASE)
_TABLE_ONLY = re.compile(r"^(PRIMARY|UNIQUE|CHECK|FOREIGN|CONSTRAINT)\b", re.IGNORECASE)
_BAD_COUNT = re.compile(r"^(count|cnt|\w+_count)$", re.IGNORECASE)
_N_SHAPE = re.compile(
    r"^n\s+INTEGER\s+NOT\s+NULL\s+CHECK\s*\(\s*n\s*>=\s*0\s*\)", re.IGNORECASE
)
# week is the UTC Monday, YYYY-MM-DD (anonymous_weekly)
_PERIODS = ("day", "month", "week")


@dataclass
class Table:
    name: str
    columns: list[tuple[str, str]]  # (name, definition)
    pk: list[str]
    options: str
    as_select: bool = False


@dataclass
class Ctx:
    name: str
    text: str  # raw, comments included
    body: str  # comments stripped
    tables: list[Table] = field(default_factory=list)


def _split_top(text: str) -> list[str]:
    parts, depth, quote, start = [], 0, "", 0
    for i, ch in enumerate(text):
        if quote:
            quote = "" if ch == quote else quote
        elif ch in "'\"":
            quote = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append(text[start:i].strip())
            start = i + 1
    parts.append(text[start:].strip())
    return [p for p in parts if p]


def parse_tables(body: str) -> list[Table]:
    tables: list[Table] = []
    for match in _CREATE.finditer(body):
        name = match.group(1).strip('"`[]')
        if match.group("as_select"):
            tables.append(Table(name, [], [], "", as_select=True))
            continue
        depth, quote, end = 1, "", None
        for i in range(match.end(), len(body)):
            ch = body[i]
            if quote:
                quote = "" if ch == quote else quote
            elif ch in "'\"":
                quote = ch
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    end = i
                    break
        if end is None:
            continue
        tail = body[end + 1 :].split(";", 1)[0]
        columns: list[tuple[str, str]] = []
        pk: list[str] = []
        for item in _split_top(body[match.end() : end]):
            item = _CONSTRAINT_NAME.sub("", item)
            if _TABLE_ONLY.match(item):
                found = re.match(r"PRIMARY\s+KEY\s*\(([^)]*)\)", item, re.IGNORECASE)
                if found:
                    pk = [
                        c.strip().strip('"`[]').lower()
                        for c in found.group(1).split(",")
                    ]
                continue
            word = item.split(None, 1)
            col = word[0].strip('"`[]').lower()
            columns.append((col, item))
            if re.search(r"\bPRIMARY\s+KEY\b", item, re.IGNORECASE):
                pk = [col]
        tables.append(Table(name, columns, pk, tail))
    return tables


def _strict(ctx: Ctx) -> list[str]:
    return [
        f"{ctx.name}: [strict] table {t.name} must be STRICT"
        + ("; CREATE TABLE AS SELECT cannot declare STRICT" if t.as_select else "")
        for t in ctx.tables
        if not re.search(r"\bSTRICT\b", t.options, re.IGNORECASE)
    ]


def _without_rowid(ctx: Ctx) -> list[str]:
    return [
        f"{ctx.name}: [without-rowid] table {t.name} has a composite key "
        "and must be WITHOUT ROWID"
        for t in ctx.tables
        if len(t.pk) > 1
        and not re.search(r"\bWITHOUT\s+ROWID\b", t.options, re.IGNORECASE)
    ]


def _count_name(ctx: Ctx) -> list[str]:
    return [
        f"{ctx.name}: [count-name] {t.name}.{col} is a count column and must be named n"
        for t in ctx.tables
        for col, _ in t.columns
        if _BAD_COUNT.match(col)
    ]


def _count_shape(ctx: Ctx) -> list[str]:
    return [
        f"{ctx.name}: [count-shape] {t.name}.n must be INTEGER NOT NULL CHECK (n >= 0)"
        for t in ctx.tables
        for col, definition in t.columns
        if col == "n" and not _N_SHAPE.match(definition)
    ]


# These counters expire across all sites. Require the range on the primary key
# so even a purge with no expired rows can seek without a secondary index.
_COUNTER_KEYS = {
    name.casefold(): [col.casefold() for col in key]
    for name, key in {
        "budget_use": ["period", "key"],
        "mint_site_hour": ["day", "site", "hour"],
        "view_lane": ["day", "site", "lane"],
        "click_ceiling": ["day", "site", "kind", "slot"],
        "view_budget": ["day", "hour", "site", "cls"],
        "view_cap": ["day", "hour", "site", "cap"],
    }.items()
}


def _key_shape(ctx: Ctx) -> list[str]:
    found = []
    for t in ctx.tables:
        expected = _COUNTER_KEYS.get(t.name.casefold())
        if expected is not None:
            if [c.casefold() for c in t.pk] != expected:
                found.append(
                    f"{ctx.name}: [key-shape] table {t.name} key must be "
                    f"({', '.join(expected)})"
                )
            continue
        has_site = any(col == "site" for col, _ in t.columns)
        if (
            has_site
            and len(t.pk) > 1
            and (t.pk[0] != "site" or t.pk[1] not in _PERIODS)
        ):
            found.append(
                f"{ctx.name}: [key-shape] table {t.name} key must start "
                "(site, day, ...), (site, month, ...) or (site, week, ...)"
            )
    return found


def _no_day_tz(ctx: Ctx) -> list[str]:
    return [
        f"{ctx.name}: [no-day-tz] {t.name}.day_tz is dropped; periods are UTC"
        for t in ctx.tables
        for col, _ in t.columns
        if col == "day_tz"
    ]


def _rebuild_pattern(ctx: Ctx) -> list[str]:
    renames = re.findall(
        r"\bALTER\s+TABLE\s+(\w+)_new\s+RENAME\s+TO\s+(\w+)", ctx.body, re.IGNORECASE
    )
    creates_new = re.findall(
        r"\bCREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(\w+)_new\b",
        ctx.body,
        re.IGNORECASE,
    )
    if not renames and not creates_new:
        return []
    problems = []
    targets = {name.lower() for name, _ in renames}
    targets.update(name.lower() for name in creates_new)
    if len(targets) > 1:
        problems.append("only one rebuild target is allowed per file")
    target = renames[0][0] if renames else creates_new[0]
    header = re.search(
        rf"^--[ \t]*rebuild:[ \t]*{re.escape(target)}[ \t]+reason:[ \t]*"
        r"\S[^\r\n]*?[ \t]+rows expected:[ \t]*same[ \t]*\r?$",
        ctx.text,
        re.MULTILINE,
    )
    if header is None:
        problems.append(
            "the header '-- rebuild: <table>   reason: <why>   rows expected: same' "
            "is missing"
        )
    # Each step, in the order of docs/design/schema-conventions.md section 4.
    steps = [
        (
            "PRAGMA defer_foreign_keys = true",
            r"\bPRAGMA\s+defer_foreign_keys\s*=\s*true\b",
        ),
        ("CREATE TABLE <table>_new", rf"\bCREATE\s+TABLE\s+{target}_new\b"),
        (
            "INSERT INTO <table>_new (explicit columns) SELECT",
            rf"\bINSERT\s+INTO\s+{target}_new\s*\([^)]+\)\s*SELECT\b",
        ),
        ("guard table creation", r"\bCREATE\s+TABLE\s+_rebuild_guard\b"),
        ("guard count check", r"\bINSERT\s+INTO\s+_rebuild_guard\b"),
        ("DROP TABLE _rebuild_guard", r"\bDROP\s+TABLE\s+_rebuild_guard\b"),
        ("DROP TABLE <table>", rf"\bDROP\s+TABLE\s+{target}\s*;"),
        (
            "ALTER TABLE <table>_new RENAME TO <table>",
            rf"\bALTER\s+TABLE\s+{target}_new\s+RENAME\s+TO\s+{target}\b",
        ),
    ]
    position = -1
    for label, pattern in steps:
        found = re.search(pattern, ctx.body, re.IGNORECASE)
        if found is None:
            problems.append(f"step missing: {label}")
        elif found.start() < position:
            problems.append(f"step out of order: {label}")
        else:
            position = found.start()
    return [f"{ctx.name}: [rebuild-pattern] {p}" for p in problems]


RULES: dict[str, Callable[[Ctx], list[str]]] = {
    "strict": _strict,
    "without-rowid": _without_rowid,
    "count-name": _count_name,
    "count-shape": _count_shape,
    "key-shape": _key_shape,
    "no-day-tz": _no_day_tz,
    "rebuild-pattern": _rebuild_pattern,
}


def _numbering(directory: Path, files: list[tuple[int, Path]], start: int) -> list[str]:
    found: list[str] = []
    seen: dict[int, str] = {}
    for number, path in files:
        if number in seen:
            found.append(
                f"{directory.name}: [numbering] {path.name} reuses number "
                f"{number:04d} of {seen[number]}"
            )
        seen[number] = path.name
    expected = start
    for number in sorted(seen):
        if number > expected:
            found.append(
                f"{directory.name}: [numbering] gap: {expected:04d} to "
                f"{number - 1:04d} missing before {seen[number]}"
            )
        expected = number + 1
    return found


# Directory-level rules take (directory, NEW files as (number, path), first number).
DIR_RULES: dict[str, Callable[[Path, list[tuple[int, Path]], int], list[str]]] = {
    "numbering": _numbering,
}


def _relative(directory: Path) -> str | None:
    try:
        return directory.resolve().relative_to(REPO_ROOT).as_posix()
    except ValueError:
        return None


def _allow_through(directory: Path) -> int:
    return SCHEMA_ALLOWLIST.get(_relative(directory) or "", -1)


def schema_problems(directory: Path, allow_through: int | None = None) -> list[str]:
    through = _allow_through(directory) if allow_through is None else allow_through
    found: list[str] = []
    new_files: list[tuple[int, Path]] = []
    for path in sorted(directory.glob("*.sql")):
        match = NAME.match(path.name)
        if match is None or int(match.group(1)) <= through:
            continue  # a bad name is reported by problems()
        new_files.append((int(match.group(1)), path))
        text = path.read_text(encoding="utf-8")
        body = strip_comments(text)
        ctx = Ctx(path.name, text, body, parse_tables(body))
        for rule in RULES.values():
            found.extend(rule(ctx))
    for directory_rule in DIR_RULES.values():
        found.extend(directory_rule(directory, new_files, max(through + 1, 1)))
    return found


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument(
        "directory", nargs="?", type=Path, default=Path("worker/migrations")
    )
    parser.add_argument(
        "--schema", action="store_true", help="also check unlisted folders"
    )
    cutoff = parser.add_mutually_exclusive_group()
    cutoff.add_argument(
        "--legacy-through",
        type=int,
        default=LEGACY_THROUGH,
        help="last migration exempt from additive checks (default: %(default)s)",
    )
    cutoff.add_argument(
        "--no-legacy", action="store_true", help="check even migration 0000"
    )
    args = parser.parse_args(argv[1:])
    directory = args.directory
    if not directory.is_dir():
        print(f"error: {directory} is not a directory", file=sys.stderr)
        return 2
    found = problems(directory, NO_LEGACY if args.no_legacy else args.legacy_through)
    relative = _relative(directory)
    if args.schema or relative in SCHEMA_ALLOWLIST or relative in SCHEMA_FROM_START:
        found += schema_problems(directory)
    for line in found:
        print(f"error: {line}")
    if not found:
        print(
            "migrations: all additive, or annotated as contract; schema conventions met"
        )
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
