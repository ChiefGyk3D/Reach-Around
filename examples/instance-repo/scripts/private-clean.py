#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Remove deployment outputs through a verified directory descriptor."""

import os
import stat
import sys


def open_private(path: str, identity: str) -> int:
    if not os.path.isabs(path) or ".." in path.split("/"):
        raise ValueError("invalid private directory")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open("/", flags)
    try:
        for component in path.split("/"):
            if not component or component == ".":
                continue
            child = os.open(component, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        info = os.fstat(fd)
        if f"{info.st_dev}:{info.st_ino}" != identity:
            raise ValueError("PRIVATE_DIR changed")
        return fd
    except BaseException:
        os.close(fd)
        raise


def remove_child(fd: int, name: str) -> None:
    if not name or "/" in name or ".." in name:
        raise ValueError("invalid child name")
    try:
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(info.st_mode):
        raise ValueError("symlink in deployment output")
    if stat.S_ISDIR(info.st_mode):
        child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
        try:
            with os.scandir(child) as entries:
                for entry in entries:
                    remove_child(child, entry.name)
        finally:
            os.close(child)
        os.rmdir(name, dir_fd=fd)
    elif stat.S_ISREG(info.st_mode):
        os.unlink(name, dir_fd=fd)
    else:
        raise ValueError("unexpected deployment output type")


def main() -> None:
    if len(sys.argv) < 4:
        raise ValueError("expected directory, identity and child names")
    if sys.argv[3:] == ["--write-config"]:
        fd = open_private(sys.argv[1], sys.argv[2])
        try:
            out = os.open(
                "wrangler.deploy.toml",
                os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW,
                0o600,
                dir_fd=fd,
            )
            with os.fdopen(out, "wb") as stream:
                stream.write(sys.stdin.buffer.read())
        finally:
            os.close(fd)
        return
    names = sys.argv[3:]
    if any(not name or "/" in name or ".." in name for name in names):
        raise ValueError("invalid child name")
    fd = open_private(sys.argv[1], sys.argv[2])
    try:
        for name in names:
            remove_child(fd, name)
    finally:
        os.close(fd)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(1)
