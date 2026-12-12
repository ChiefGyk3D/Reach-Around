#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Pin the local deploy's tool shims by content digest.

  tool-pins.py verify PIN_FILE NAME=PATH ...   exit 0 only if every digest matches
  tool-pins.py record NAME=PATH ...            print pin lines for a pin file

A pin file holds one `<64 lowercase hex sha256>  <name>` line per tool. There is no
fallback: a missing or unreadable file, a malformed or repeated line, a tool with no
pin, or a digest that differs stops with a message and a non-zero exit.
"""

import hashlib
import re
import sys

LINE = re.compile(r"([0-9a-f]{64})  ([A-Za-z0-9._-]+)")


def digest(path: str) -> str:
    try:
        with open(path, "rb") as handle:
            return hashlib.file_digest(handle, "sha256").hexdigest()
    except OSError as exc:
        raise ValueError(f"cannot read tool {path}: {exc.strerror}") from exc


def pairs(args: list[str]) -> list[tuple[str, str]]:
    out = []
    for arg in args:
        name, sep, path = arg.partition("=")
        if not sep or not name or not path:
            raise ValueError(f"expected NAME=PATH, got {arg!r}")
        out.append((name, path))
    if not out:
        raise ValueError("no tools given")
    return out


def load(pin_file: str) -> dict[str, str]:
    try:
        with open(pin_file, encoding="utf-8") as handle:
            text = handle.read()
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"cannot read pin file {pin_file}") from exc
    pins: dict[str, str] = {}
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.startswith("#"):
            continue
        match = LINE.fullmatch(line)
        if not match:
            raise ValueError(f"{pin_file} line {number}: expected '<sha256>  <name>'")
        if match.group(2) in pins:
            raise ValueError(
                f"{pin_file} line {number}: repeated pin for {match.group(2)}"
            )
        pins[match.group(2)] = match.group(1)
    return pins


def main(argv: list[str]) -> None:
    if len(argv) >= 2 and argv[0] == "record":
        for name, path in pairs(argv[1:]):
            print(f"{digest(path)}  {name}")
        return
    if len(argv) >= 3 and argv[0] == "verify":
        pins = load(argv[1])
        for name, path in pairs(argv[2:]):
            if name not in pins:
                raise ValueError(f"no pinned digest for {name} in {argv[1]}")
            if digest(path) != pins[name]:
                raise ValueError(
                    f"digest mismatch: {name} ({path}) differs from its pin"
                )
        return
    raise ValueError(
        "usage: tool-pins.py verify PIN_FILE NAME=PATH ... | record NAME=PATH ..."
    )


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(1)
