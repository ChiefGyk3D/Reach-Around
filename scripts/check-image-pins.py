#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Inventory repository image pins and optionally check release age or local tags."""

import argparse
import os
import re
import stat
import subprocess
import sys
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from pathlib import Path

MAX_FILE_BYTES = 262_144
ROOT = Path(__file__).resolve().parents[1]
LOCAL = "localhost/reach-around:local"
DIGEST = r"sha256:[0-9a-f]{64}"
PIN = re.compile(
    r"(?P<repo>(?:[a-z0-9][a-z0-9.-]*(:[0-9]+)?/)?"
    r"[a-z0-9]+(?:[._/-][a-z0-9]+)*)"
    r":[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}@" + DIGEST
)


def _safe_label(text: str) -> str:
    return "".join(char if char.isprintable() else "?" for char in text)


def _read_regular_text(
    path: Path, max_bytes: int = MAX_FILE_BYTES, *, dir_fd: int | None = None
) -> str:
    flags = (
        os.O_RDONLY
        | os.O_NOFOLLOW
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    fd = os.open(path, flags, dir_fd=dir_fd)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"{path.name}: expected regular file")
        if info.st_size > max_bytes:
            raise ValueError(f"{path.name}: file too large")
        # Bound the read even if the file grows after fstat.
        raw = bytearray()
        while chunk := os.read(fd, max_bytes + 1 - len(raw)):
            raw.extend(chunk)
            if len(raw) > max_bytes:
                raise ValueError(f"{path.name}: file too large")
        return raw.decode("utf-8")
    finally:
        os.close(fd)


def build_images(path: Path) -> list[str]:
    """Resolve simple global ARG defaults in FROM, rejecting unsupported forms."""
    defaults: dict[str, str] = {}
    stages: set[str] = set()
    images: list[str] = []
    for line in _read_regular_text(path).splitlines():
        words = line.split()
        if not words:
            continue
        instruction = words[0].upper()
        if instruction == "ARG" and not images:
            if len(words) != 2:
                raise ValueError("unsupported global ARG")
            key, _, value = words[1].partition("=")
            defaults[key] = value
        if instruction != "FROM":
            continue
        args = words[1:]
        if args and args[0].startswith("--platform="):
            args = args[1:]
        alias = len(args) == 3 and args[1].upper() == "AS"
        if len(args) != 1 and not alias:
            raise ValueError("unsupported FROM")
        ref = args[0]
        variable = re.fullmatch(r"\$(?:\{(\w+)\}|(\w+))", ref)
        if variable:
            ref = defaults.get(variable[1] or variable[2], "")
        if ref not in stages:
            images.append(ref)
        if alias:
            if not re.fullmatch(r"[a-zA-Z][\w.-]*", args[2]):
                raise ValueError("invalid stage name")
            stages.add(args[2])
    if not images:
        raise ValueError("missing FROM")
    return images


def quadlet_image(path: Path, *, dir_fd: int | None = None) -> str:
    section = ""
    images: list[str] = []
    for line in _read_regular_text(path, dir_fd=dir_fd).splitlines():
        line = line.strip()
        if line.startswith("["):
            section = line
        key, _, value = line.partition("=")
        if section == "[Container]" and key.strip() == "Image":
            images.append(value.strip())
    if len(images) != 1:
        raise ValueError(f"{path.name}: expected one Container Image")
    return images[0]


def collect_pins(root: Path) -> set[str]:
    pins: set[str] = set()
    for ref in build_images(root / "Containerfile"):
        if ref != LOCAL:
            if not PIN.fullmatch(ref):
                raise ValueError("Containerfile: expected tag and sha256 digest")
            pins.add(ref)

    units: dict[str, str] = {}
    shared: dict[str, str] = {}
    for folder in ("deploy/podman", "examples/grafana/quadlet"):
        # Keep each lookup relative to an opened, non-symlink directory.
        with ExitStack() as stack:
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            directory = os.open(root, flags)
            stack.callback(os.close, directory)
            for part in Path(folder).parts:
                directory = os.open(part, flags, dir_fd=directory)
                stack.callback(os.close, directory)
            names = os.listdir(directory)
            if (
                folder == "examples/grafana/quadlet"
                and "reach-around-grafana.container" not in names
            ):
                raise ValueError(f"{folder}: missing Grafana unit")
            for name in names:
                path = Path(name)
                if path.suffix != ".container":
                    continue
                ref = quadlet_image(path, dir_fd=directory)
                if units.setdefault(path.name, ref) != ref:
                    raise ValueError(f"Quadlet pin drift for {path.name}")
                if ref == LOCAL and path.name != "reach-around-grafana.container":
                    continue
                match = PIN.fullmatch(ref)
                if not match:
                    raise ValueError(f"{path.name}: expected tag and sha256 digest")
                repo = match["repo"]
                if shared.setdefault(repo, ref) != ref:
                    raise ValueError(f"Quadlet pin drift for {repo}")
                pins.add(ref)
    return pins


def release_ready(value: str, now: datetime) -> bool:
    if not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
        r"(?:\.[0-9]{1,6})?(?:Z|\+00:00)",
        value,
    ):
        raise ValueError("expected ISO-8601 UTC release timestamp")
    released = datetime.fromisoformat(value)
    if released > now:
        raise ValueError("future release timestamp")
    return now - released >= timedelta(days=7)


def local_digest(tag: str) -> str | None:
    env = {"PATH": "/usr/bin:/bin"}
    for key in ("HOME", "XDG_RUNTIME_DIR", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
        if key in os.environ:
            env[key] = os.environ[key]
    try:
        result = subprocess.run(  # noqa: S603 - fixed binary and validated tag
            ["/usr/bin/podman", "image", "inspect", "--format", "{{.Digest}}", tag],
            env=env,
            timeout=10,
            check=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        digest = result.stdout.decode("ascii").removesuffix("\n")
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return None
    return digest if re.fullmatch(DIGEST, digest) else None


def main(
    argv: list[str] | None = None, *, root: Path = ROOT, now: datetime | None = None
) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument(
        "--released-at", action="append", help="candidate publication time in UTC"
    )
    parser.add_argument(
        "--check-local", action="store_true", help="inspect Podman tags"
    )
    args = parser.parse_args(argv)
    if args.released_at is not None:
        if len(args.released_at) != 1:
            parser.error("check one release timestamp at a time")
        try:
            ready = release_ready(args.released_at[0], now or datetime.now(UTC))
        except ValueError:
            print("Invalid or future UTC release timestamp", file=sys.stderr)
            return 2
        if not ready:
            print("HOLD: release younger than 168 hours", file=sys.stderr)
            return 1
    try:
        pins = collect_pins(root)
    except (OSError, ValueError) as exc:
        print(f"Image inventory failed: {_safe_label(str(exc))}", file=sys.stderr)
        return 1
    status = 0
    for pin in sorted(pins):
        if not args.check_local:
            print(pin)
            continue
        tag, expected = pin.split("@")
        actual = local_digest(tag)
        if actual is None:
            print(f"UNKNOWN {tag}", file=sys.stderr)
            status = 3
        elif actual != expected:
            print(f"DRIFT {pin} found {actual}", file=sys.stderr)
            status = max(status, 1)
        else:
            print(f"OK {pin}")
    return status


if __name__ == "__main__":
    sys.exit(main())
