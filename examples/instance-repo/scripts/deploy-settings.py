#!/usr/bin/env python3
"""Read deployment settings as data, refusing unsafe files and paths."""

import os
import re
import stat
import sys

ALLOWED = {
    "ENGINE_DIR",
    "PRIVATE_DIR",
    "CLOUDFLARE_ACCOUNT_ID",
    "PAGES_PROJECT",
    "D1_DATABASE_ID",
    "RATELIMIT_NAMESPACE_ID",
    "SITE_HOST",
    "ZONE_NAME",
    "DOPPLER_PROJECT",
    "DOPPLER_CONFIG",
    "BACKUP_EVIDENCE",
    "QUIET_CONFIRMED",
}


def main() -> None:
    path = os.path.abspath(sys.argv[1])
    parts = path.split("/")[1:]
    fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    root_uid = os.fstat(fd).st_uid
    try:
        for part in parts[:-1]:
            nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = nxt
            info = os.fstat(fd)
            if info.st_uid not in (root_uid, os.getuid()) or (
                info.st_mode & 0o022
                and not (info.st_uid == root_uid and info.st_mode & stat.S_ISVTX)
            ):
                raise ValueError("unsafe settings parent directory")
        file_fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd)
        with os.fdopen(file_fd, "r", encoding="utf-8") as source:
            info = os.fstat(source.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600
            ):
                raise ValueError("settings must be user-owned and mode 0600")
            data = source.read(65537)
        if len(data) > 65536:
            raise ValueError("settings too large")
        seen = set()
        for line in data.splitlines():
            if not line or line.startswith("#"):
                continue
            match = re.fullmatch(r"([A-Z][A-Z0-9_]*)=([A-Za-z0-9_./-]*)", line)
            if not match or match[1] not in ALLOWED or match[1] in seen:
                raise ValueError("invalid or duplicate setting")
            if match[1] == "QUIET_CONFIRMED" and match[2] != "true":
                raise ValueError("QUIET_CONFIRMED must be exactly true")
            seen.add(match[1])
            print(line)
    finally:
        os.close(fd)


if __name__ == "__main__":
    try:
        main()
    except (OSError, UnicodeError, ValueError, IndexError) as exc:
        print(f"error: invalid settings: {exc}", file=sys.stderr)
        sys.exit(1)
