#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Pull aggregate report inputs from D1. Run with Python -I -B from worker/."""

from __future__ import annotations

import argparse
import importlib.util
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

from reach_around.funnel.export import MAX_EXPORT_BYTES, MAX_ROWS, load_exports  # noqa: E402

IDENTITY = "SELECT role FROM db_identity ORDER BY role"
# Keep SQL independent of future additions to either validator.
COLUMNS = {
    "view_daily": "site day page src_kind src country bot_class views uniques",
    "view_dim_daily": "site day dim value bot_class views uniques",
    "view_geo_daily": "site day country region city bot_class views uniques",
    "view_hour_daily": "site day hour bot_class views clicks",
    "click_src_daily": "site day link_id destination_kind src clicks",
    "click_country_daily": "site day link_id destination_kind country clicks",
    "click_src_monthly": "site month link_id destination_kind src clicks",
    "click_country_monthly": "site month link_id destination_kind country clicks",
    "click_seal": "site day sealed_at",
    "click_month_log": "site month rolled_at exhausted_days folded_clicks",
    "click_capacity": "site day marked_at first_hour folded",
    "analytics_coverage": "day hours",
    "anonymous_weekly": "site week kind target_id n",
}
TARGET = "export.json"
WRANGLER = "wrangler"
TIMEOUT = 25
MAX_RESPONSE = 4 * MAX_EXPORT_BYTES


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
                # A read-only, empty .git mount (sandbox placeholder)
                # contains no repository. Reject links and Git files.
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
                # HEAD also covers bare repos and custom Git directories.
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


def execute(db: str, sql: str) -> bytearray:
    token = os.environ.get("RA_D1_TOKEN")
    account = os.environ.get("RA_D1_ACCOUNT_ID")
    if not token or not account or token == os.environ.get("CLOUDFLARE_API_TOKEN"):
        raise ValueError
    env = {
        "PATH": os.environ["PATH"],
        "CLOUDFLARE_API_TOKEN": token,
        "CLOUDFLARE_ACCOUNT_ID": account,
        "CI": "true",
        "WRANGLER_SEND_METRICS": "false",
    }
    argv = [WRANGLER, "d1", "execute", db, "--remote", "--json", "--command", sql]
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


def query(db: str, sql: str) -> list[dict[str, Any]]:
    block = json.loads(
        execute(db, sql).decode("utf-8"),
        object_pairs_hook=unique,
        parse_constant=invalid_number,
    )
    if isinstance(block, list):
        (block,) = block
    if not isinstance(block, dict) or block.get("success") is not True:
        raise ValueError
    meta = block.get("meta", {})
    if (
        block.get("error")
        or block.get("errors")
        or not isinstance(meta, dict)
        or meta.get("changed_db", False) is not False
        or meta.get("rows_written", 0) != 0
    ):
        raise ValueError
    rows = block.get("results")
    if not isinstance(rows, list) or len(rows) > MAX_ROWS:
        raise ValueError
    if not all(isinstance(row, dict) for row in rows):
        raise ValueError
    return rows


def assemble(db: str) -> bytes:
    spec = importlib.util.spec_from_file_location(
        "check_dump", SCRIPT.with_name("check-dump.py")
    )
    if spec is None or spec.loader is None:
        raise ImportError("Cannot load the dump validator")
    dump = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(dump)
    cfg = dump.load_cfg(dump.DEFAULT_SCHEMA)
    tables = {}
    size = 0
    for table, projection in COLUMNS.items():
        columns = projection.split()
        expected = set(columns)
        if expected != set(cfg["tables"][table]):
            raise ValueError
        sql = f"SELECT {', '.join(columns)} FROM {table}"  # noqa: S608
        rows = query(db, sql)
        for row in rows:
            if row.keys() != expected:
                raise ValueError
            for col, value in row.items():
                numeric = f"{table}.{col}" in cfg["numeric"]
                if type(value) is not (int if numeric else str):
                    raise ValueError
                val = dump.Val("num" if numeric else "str", str(value))
                if dump.value_kinds(val, table, col, cfg, []):
                    raise ValueError
        size += len(json.dumps(rows, separators=(",", ":")))
        if size > MAX_EXPORT_BYTES:
            raise ValueError
        tables[table] = rows
    return json.dumps({"version": 1, "tables": tables}, separators=(",", ":")).encode()


def publish(fd: int, data: bytes) -> None:
    name = f".pull-{secrets.token_hex(16)}.json"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    tmp = os.open(name, flags, 0o600, dir_fd=fd)
    try:
        with os.fdopen(tmp, "wb") as out:
            os.fchmod(tmp, 0o600)
            out.write(data)
            out.flush()
            os.fsync(tmp)
        # Validate exactly the staged bytes through the same loader as Grafana.
        load_exports([Path(f"/proc/self/fd/{fd}") / name])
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
    parser.add_argument("--db", default="DB")
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]{0,127}", args.db):
        parser.error("invalid binding")
    if not args.apply:
        print("Dry run: verify db_identity, then select", ", ".join(COLUMNS))
        print("Validate and atomically replace export.json only with --apply.")
        return 0
    try:
        fd = private_directory(args.out_dir)
    except (OSError, ValueError):
        print("Refused unsafe output directory or target.", file=sys.stderr)
        return 3
    try:
        if query(args.db, IDENTITY) != [{"role": "analytics"}]:
            print("Refused database identity.", file=sys.stderr)
            return 3
        publish(fd, assemble(args.db))
    except Exception:
        # Exceptions from the CLI, JSON and filesystem may include private data.
        print(
            "Analytics pull failed. Check credentials, schema and storage.",
            file=sys.stderr,
        )
        return 1
    finally:
        os.close(fd)
    print("Published export.json.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
