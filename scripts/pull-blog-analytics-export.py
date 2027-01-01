#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Pull aggregate blog inputs from standalone no-php-no-cry D1.

Run with ``python3 -I -B scripts/pull-blog-analytics-export.py``.
Uses a dedicated read-only Cloudflare D1 token (``BLOG_D1_TOKEN`` and
``BLOG_D1_ACCOUNT_ID``), never ``RA_D1_TOKEN`` or ``CLOUDFLARE_API_TOKEN``, and
refuses Reach-Around links/leads databases or any database containing leads or
visitor-code tables.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import selectors
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

SCRIPT = Path(__file__).resolve()
if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(SCRIPT.parents[1] / "src"))

from reach_around.funnel.blog_adapter import (  # noqa: E402
    DEFAULT_SITE,
    MAX_BLOG_EXPORT_BYTES,
    MAX_BLOG_REFERRERS_PER_DAY,
    MAX_BLOG_ROWS,
    _is_forbidden_name,
    load_blog_export,
)

SCHEMA_QUERY = (
    "SELECT name FROM sqlite_master WHERE type IN ('table', 'view') ORDER BY name"
)
# Only the six standalone no-php-no-cry aggregate tables are ever queried.
BLOG_COLUMNS: dict[str, str] = {
    "view_daily": "day page src_kind src country bot_class views",
    "view_dim_daily": "day dim value bot_class views",
    "view_geo_daily": "day country region city bot_class views",
    "click_domain_daily": "day domain clicks",
    "click_country_daily": "day country clicks",
    "click_domain_monthly": "month domain clicks",
}
REQUIRED_TABLES = frozenset({"view_daily"})
# Tables whose presence proves this is a Reach-Around, leads, or PII database.
FORBIDDEN_SCHEMA_TABLES = frozenset(
    {
        "db_identity",
        "leads",
        "leads_db",
        "kit_events",
        "anonymous_weekly",
        "click_src_daily",
        "click_src_monthly",
        "click_country_monthly",
        "click_seal",
        "click_month_log",
        "click_capacity",
        "analytics_coverage",
    }
)
FORBIDDEN_SCHEMA_RE = re.compile(
    r"(^|_)(lead|leads|leads_db|email|emails|visitor_code|visitor_codes|"
    r"daily_code|daily_codes|salt|user_agent|cookie|cookies|header|headers|"
    r"token|secret|inquiry|inquiries|subscriber|subscribers)(_|$)",
    re.IGNORECASE,
)
FORBIDDEN_DB_NAME_RE = re.compile(
    r"^(db|leads_db)$|(^|[-_])(lead|leads|links)([-_]|$)",
    re.IGNORECASE,
)
SAFE_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
TARGET = "blog-export.json"
WRANGLER_ALLOWED_ROOT = SCRIPT.parents[1] / "worker" / "node_modules"
WRANGLER = str(WRANGLER_ALLOWED_ROOT / "wrangler" / "bin" / "wrangler.js")
TRUSTED_PATH = "/usr/local/bin:/usr/bin:/bin"
TIMEOUT = 25
MAX_RESPONSE = 4 * MAX_BLOG_EXPORT_BYTES


def private_directory(path: Path) -> int:
    """Walk from the root without following links, including at Git markers."""
    if ".." in path.parts:
        raise ValueError
    fd = os.open("/", os.O_DIRECTORY)
    try:
        for part in path.absolute().parts[1:]:
            if part == ".git":
                raise ValueError
            child = os.open(part, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
            for marker in (".git", "HEAD"):
                try:
                    entry = os.stat(marker, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if (
                    marker == ".git"
                    and stat.S_ISDIR(entry.st_mode)
                    and not entry.st_mode & 0o222
                ):
                    git = os.open(marker, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                    try:
                        if not os.listdir(git):
                            continue
                    finally:
                        os.close(git)
                raise ValueError
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise ValueError
        try:
            old = os.stat(TARGET, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            return fd
        if not stat.S_ISREG(old.st_mode) or old.st_uid != os.getuid():
            raise ValueError
        return fd
    except BaseException:
        os.close(fd)
        raise


def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def invalid_number(_: str) -> None:
    raise ValueError


def _validate_db_binding(db: str) -> None:
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]{0,127}", db):
        raise ValueError
    if FORBIDDEN_DB_NAME_RE.search(db):
        raise ValueError
    ra_db = os.environ.get("RA_D1_DB")
    if ra_db and db == ra_db:
        raise ValueError


def _validate_wrangler(path_str: str) -> str:
    """Require an absolute, non-symlink executable inside worker/node_modules."""
    if not isinstance(path_str, str) or not path_str:
        raise ValueError
    target = Path(path_str)
    if not target.is_absolute() or ".." in target.parts:
        raise ValueError
    allowed_dirs = (
        WRANGLER_ALLOWED_ROOT / "wrangler",
        WRANGLER_ALLOWED_ROOT / ".bin",
    )
    if not any(target.is_relative_to(root) for root in allowed_dirs):
        raise ValueError
    uid = os.getuid()
    current = Path("/")
    for part in target.parent.parts[1:]:
        current = current / part
        st = os.lstat(current)
        if not stat.S_ISDIR(st.st_mode):
            raise ValueError
        if st.st_uid not in (0, uid):
            raise ValueError
        is_sticky_root = st.st_uid == 0 and bool(st.st_mode & stat.S_ISVTX)
        if (st.st_mode & 0o022) and (current == target.parent or not is_sticky_root):
            raise ValueError
    bin_st = os.lstat(target)
    if not stat.S_ISREG(bin_st.st_mode):
        raise ValueError
    if bin_st.st_uid not in (0, uid):
        raise ValueError
    if (bin_st.st_mode & 0o022) or not (bin_st.st_mode & 0o111):
        raise ValueError
    return str(target)


def execute(db: str, sql: str, wrangler: str | None = None) -> bytearray:
    wrangler_bin = _validate_wrangler(WRANGLER if wrangler is None else wrangler)
    token = os.environ.get("BLOG_D1_TOKEN")
    account = os.environ.get("BLOG_D1_ACCOUNT_ID")
    if (
        not token
        or not account
        or token == os.environ.get("CLOUDFLARE_API_TOKEN")
        or token == os.environ.get("RA_D1_TOKEN")
    ):
        raise ValueError
    env = {
        "PATH": TRUSTED_PATH,
        "CLOUDFLARE_API_TOKEN": token,
        "CLOUDFLARE_ACCOUNT_ID": account,
        "CI": "true",
        "WRANGLER_SEND_METRICS": "false",
    }
    argv = [wrangler_bin, "d1", "execute", db, "--remote", "--json", "--command", sql]
    deadline = time.monotonic() + TIMEOUT
    data = bytearray()
    with (
        subprocess.Popen(  # noqa: S603 - fixed command and validated binding
            argv,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        ) as proc,
        selectors.DefaultSelector() as selector,
    ):
        try:
            if proc.stdout is None:
                raise ValueError
            pipe = selector.register(proc.stdout, selectors.EVENT_READ)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    raise TimeoutError
                chunk = os.read(pipe.fd, 65536)
                if not chunk:
                    break
                data.extend(chunk)
                if len(data) > MAX_RESPONSE:
                    raise ValueError
            if proc.wait(timeout=deadline - time.monotonic()) != 0:
                raise ValueError
        finally:
            if proc.poll() is None:
                proc.kill()
    return data


def query(db: str, sql: str, wrangler: str | None = None) -> list[dict[str, Any]]:
    block = json.loads(
        execute(db, sql, wrangler=wrangler).decode("utf-8"),
        object_pairs_hook=unique,
        parse_constant=invalid_number,
    )
    if isinstance(block, list):
        (block,) = block
    if not isinstance(block, dict) or block.get("success") is not True:
        raise ValueError
    meta = block.get("meta")
    if (
        block.get("error")
        or block.get("errors")
        or not isinstance(meta, dict)
        or meta.get("changed_db") is not False
        or type(meta.get("rows_written")) is not int
        or meta["rows_written"] != 0
    ):
        raise ValueError
    rows = block.get("results")
    if not isinstance(rows, list) or len(rows) > MAX_BLOG_ROWS:
        raise ValueError
    if not all(isinstance(row, dict) for row in rows):
        raise ValueError
    return rows


def discover_allowed_tables(db: str, wrangler: str | None = None) -> list[str]:
    """Verify DB isolation via sqlite_master and return present aggregate tables."""
    rows = query(db, SCHEMA_QUERY, wrangler=wrangler)
    names: set[str] = set()
    for row in rows:
        if row.keys() != {"name"} or not isinstance(row["name"], str):
            raise ValueError
        name = row["name"]
        lower = name.lower()
        if lower in FORBIDDEN_SCHEMA_TABLES or FORBIDDEN_SCHEMA_RE.search(name):
            raise PermissionError("Refused database schema")
        names.add(name)
    if not REQUIRED_TABLES.issubset(names):
        raise PermissionError("Refused database schema")
    for name in sorted(names):
        if name.startswith("sqlite_"):
            continue
        if not SAFE_IDENT_RE.fullmatch(name):
            raise PermissionError("Refused database schema")
        col_rows = query(
            db,
            f"SELECT name FROM pragma_table_xinfo('{name}')",  # noqa: S608 - validated identifier
            wrangler=wrangler,
        )
        for col_row in col_rows:
            if col_row.keys() != {"name"} or not isinstance(col_row["name"], str):
                raise ValueError
            col_name = col_row["name"]
            if _is_forbidden_name(col_name) or FORBIDDEN_SCHEMA_RE.search(col_name):
                raise PermissionError("Refused database schema")
    return [table for table in BLOG_COLUMNS if table in names]


def _cap_view_daily_referrers(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep top 20 referrer hosts per day; fold remaining referrers into other."""
    ref_totals_by_day: dict[str, dict[str, int]] = {}
    for row in rows:
        if (
            row.get("src_kind") == "r"
            and isinstance(row.get("day"), str)
            and isinstance(row.get("src"), str)
            and type(row.get("views")) is int
        ):
            day_refs = ref_totals_by_day.setdefault(row["day"], {})
            day_refs[row["src"]] = day_refs.get(row["src"], 0) + row["views"]

    kept_by_day: dict[str, set[str]] = {}
    for day, day_refs in ref_totals_by_day.items():
        if len(day_refs) > MAX_BLOG_REFERRERS_PER_DAY:
            ranked = sorted(day_refs.items(), key=lambda item: (-item[1], item[0]))
            kept_by_day[day] = {host for host, _ in ranked[:MAX_BLOG_REFERRERS_PER_DAY]}
    if not kept_by_day:
        return rows

    merged: dict[tuple[str, str, str, str, str, str], int] = {}
    passthrough: list[dict[str, Any]] = []
    for row in rows:
        day = row.get("day")
        page = row.get("page")
        src_kind = row.get("src_kind")
        src = row.get("src")
        country = row.get("country")
        bot_class = row.get("bot_class")
        views = row.get("views")
        if (
            isinstance(day, str)
            and isinstance(page, str)
            and isinstance(src_kind, str)
            and isinstance(src, str)
            and isinstance(country, str)
            and isinstance(bot_class, str)
            and type(views) is int
            and day in kept_by_day
        ):
            if src_kind == "r" and src not in kept_by_day[day]:
                key = (day, page, "o", "other", country, bot_class)
            else:
                key = (day, page, src_kind, src, country, bot_class)
            merged[key] = merged.get(key, 0) + views
        else:
            passthrough.append(row)

    folded = [
        {
            "day": day,
            "page": page,
            "src_kind": src_kind,
            "src": src,
            "country": country,
            "bot_class": bot_class,
            "views": views,
        }
        for (day, page, src_kind, src, country, bot_class), views in sorted(
            merged.items()
        )
    ]
    return passthrough + folded


def assemble(db: str, present_tables: list[str], wrangler: str | None = None) -> bytes:
    tables: dict[str, list[dict[str, Any]]] = {}
    size = 0
    total_rows = 0
    for table in present_tables:
        columns = BLOG_COLUMNS[table].split()
        expected = set(columns)
        sql = f"SELECT {', '.join(columns)} FROM {table}"  # noqa: S608 - fixed allowlist
        rows = query(db, sql, wrangler=wrangler)
        total_rows += len(rows)
        if total_rows > MAX_BLOG_ROWS:
            raise ValueError
        for row in rows:
            if row.keys() != expected:
                raise ValueError
        if table == "view_daily":
            rows = _cap_view_daily_referrers(rows)
        size += len(json.dumps(rows, separators=(",", ":")))
        if size > MAX_BLOG_EXPORT_BYTES:
            raise ValueError
        tables[table] = rows
    return json.dumps({"version": 1, "tables": tables}, separators=(",", ":")).encode()


def publish(fd: int, data: bytes) -> None:
    name = f".blog-pull-{secrets.token_hex(16)}.json"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    tmp = os.open(name, flags, 0o600, dir_fd=fd)
    try:
        with os.fdopen(tmp, "wb") as out:
            os.fchmod(tmp, 0o600)
            out.write(data)
            out.flush()
            os.fsync(tmp)
        # Validate the exact staged bytes through the blog adapter before replacing.
        load_blog_export(Path(f"/proc/self/fd/{fd}") / name, site=DEFAULT_SITE)
        os.replace(name, TARGET, src_dir_fd=fd, dst_dir_fd=fd)
    finally:
        try:
            os.unlink(name, dir_fd=fd)
        except FileNotFoundError:
            pass
    os.fsync(fd)


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        self.exit(2, "Invalid arguments. See --help.\n")


def main(argv: list[str] | None = None) -> int:
    parser = Parser(description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "--db",
        required=True,
        help=(
            "standalone no-php-no-cry blog D1 binding or database name "
            "(never DB or LEADS_DB)"
        ),
    )
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument(
        "--wrangler",
        default=None,
        help="absolute path to a non-symlink wrangler executable",
    )
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    try:
        _validate_db_binding(args.db)
    except ValueError:
        print("Refused database binding.", file=sys.stderr)
        return 3
    if not args.apply:
        print(
            "Dry run: verify blog D1 schema isolation, then select",
            ", ".join(BLOG_COLUMNS),
        )
        print("Validate and atomically replace blog-export.json only with --apply.")
        return 0
    try:
        fd = private_directory(args.out_dir)
    except (OSError, ValueError):
        print("Refused unsafe output directory or target.", file=sys.stderr)
        return 3
    try:
        present_tables = discover_allowed_tables(args.db, wrangler=args.wrangler)
        publish(fd, assemble(args.db, present_tables, wrangler=args.wrangler))
    except PermissionError:
        print("Refused database schema isolation check.", file=sys.stderr)
        return 3
    except Exception:
        # Exceptions from the CLI, JSON and filesystem may include private data.
        print(
            "Blog analytics pull failed. Check credentials, schema and storage.",
            file=sys.stderr,
        )
        return 1
    finally:
        os.close(fd)
    print("Published blog-export.json.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
