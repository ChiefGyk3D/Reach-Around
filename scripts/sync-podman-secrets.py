#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Stage one Doppler slot under Grafana's stable Podman mount name."""

from __future__ import annotations

import argparse
import os
import re
import resource
import selectors
import subprocess
import sys
import time
from collections.abc import Sequence

# The operator selects a slot, never a command or an arbitrary secret name.
TARGET = "reach-around-grafana-admin"
SLOTS = {
    "a": {"GRAFANA_ADMIN_PASSWORD_A": TARGET},
    "b": {"GRAFANA_ADMIN_PASSWORD_B": TARGET},
}
TIMEOUT = 20
MAX_STDOUT_BYTES = 8192
MAX_PASSWORD_BYTES = 4096
UNCERTAIN = (
    "Uncertain state: Podman may have replaced the secret but the result could "
    "not be verified, and the previous value cannot be restored automatically. "
    "Do not restart Grafana. Re-run --apply with the intended slot, then verify."
)


class SyncError(Exception):
    """Only fixed, non-sensitive diagnostics may cross the CLI boundary."""


class UncertainStateError(SyncError):
    """Replace began; the Podman secret may or may not have changed."""


def run(
    argv: list[str],
    *,
    value: bytes | None = None,
    token: str | None = None,
    max_bytes: int = MAX_STDOUT_BYTES,
) -> bytes:
    keys = (
        ("PATH", "HOME") if token is not None else ("PATH", "HOME", "XDG_RUNTIME_DIR")
    )
    env = {key: os.environ[key] for key in keys if key in os.environ}
    if token is not None:
        env["DOPPLER_TOKEN"] = token
    deadline = time.monotonic() + TIMEOUT
    proc = subprocess.Popen(  # noqa: S603 - fixed commands, no shell
        argv,
        env=env,
        stdin=subprocess.DEVNULL if value is None else subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    chunks: list[bytes] = []
    total = 0
    try:
        if proc.stdin is not None and value is not None:
            try:
                # Callers bound value to MAX_PASSWORD_BYTES, below the pipe buffer.
                proc.stdin.write(value)
            except BrokenPipeError:
                pass
            finally:
                try:
                    proc.stdin.close()
                except BrokenPipeError:
                    pass
        if proc.stdout is None:
            raise SyncError("External command output unavailable.")
        fd = proc.stdout.fileno()
        with selectors.DefaultSelector() as selector:
            selector.register(fd, selectors.EVENT_READ)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(argv, TIMEOUT)
                if not selector.select(remaining):
                    continue
                chunk = os.read(fd, max_bytes + 1 - total)
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
                if total > max_bytes:
                    raise SyncError("External command output exceeded size limit.")
        try:
            proc.wait(timeout=max(deadline - time.monotonic(), 0))
        except subprocess.TimeoutExpired:
            raise subprocess.TimeoutExpired(argv, TIMEOUT) from None
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        if proc.stdout is not None:
            proc.stdout.close()
        if proc.stdin is not None and not proc.stdin.closed:
            proc.stdin.close()
    if proc.returncode != 0:
        raise subprocess.CalledProcessError(proc.returncode, argv)
    return b"".join(chunks)


def existing_id(target: str) -> bytes | None:
    try:
        run(["podman", "secret", "exists", target])
    except subprocess.CalledProcessError as exc:
        # Only "exists" reserves status 1 for an absent secret.
        if exc.returncode == 1:
            return None
        raise
    return inspect(target)


def check_storage() -> None:
    # Podman's default file driver persists data. Reject ordinary disk-backed
    # roots before fetching anything. Custom drivers/paths require host review.
    roots = run(
        ["podman", "info", "--format", "{{.Store.GraphRoot}}\n{{.Store.RunRoot}}"]
    ).splitlines()
    if len(roots) != 2 or not all(root.startswith(b"/") for root in roots):
        raise SyncError("Cannot determine local Podman storage.")
    filesystems = run(
        ["/usr/bin/stat", "-f", "-c", "%T", "--", *map(os.fsdecode, roots)]
    )
    if filesystems.splitlines() != [b"tmpfs", b"tmpfs"]:
        raise SyncError("Podman graph and run roots must be on tmpfs.")


def secret_id(output: bytes) -> bytes:
    identifier = output.strip()
    if not re.fullmatch(rb"[a-zA-Z0-9_-]+", identifier):
        raise SyncError("Missing or invalid Podman secret ID.")
    return identifier


def inspect(target: str) -> bytes:
    return secret_id(
        run(["podman", "secret", "inspect", "--format", "{{.ID}}", target])
    )


def sync(source: str, target: str, project: str, config: str) -> None:
    token = os.environ.get("DOPPLER_TOKEN")
    if not token or not token.strip():
        raise SyncError("Missing Doppler service token.")
    check_storage()
    previous = existing_id(target)
    value = run(
        [
            "doppler",
            "--no-check-version",
            "secrets",
            "get",
            source,
            "--project",
            project,
            "--config",
            config,
            "--plain",
        ],
        token=token,
        max_bytes=MAX_PASSWORD_BYTES,
    ).rstrip(b"\r\n")
    if len(value) > MAX_PASSWORD_BYTES:
        raise SyncError("External command output exceeded size limit.")
    if not value.strip() or any(c in value for c in (b"\0", b"\r", b"\n")):
        raise SyncError("Expected a nonempty single-line password.")

    # Everything above is pre-commit: a failure leaves the old secret untouched.
    # Never remove the old secret or change a running container. Once create
    # starts, even a timeout may mean the backend committed the replacement, and
    # the old payload is not held here, so there is no automatic rollback.
    try:
        created = secret_id(
            run(["podman", "secret", "create", "--replace", target, "-"], value=value)
        )
        verified = inspect(target)
    except (SyncError, OSError, subprocess.SubprocessError) as exc:
        raise UncertainStateError(UNCERTAIN) from exc
    if verified != created or created == previous:
        raise UncertainStateError(UNCERTAIN)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--project", required=True)
    parser.add_argument("--config", choices=("dev", "prd"), default="dev")
    parser.add_argument("--slot", choices=SLOTS, default="a")
    parser.add_argument("--confirm-production", action="store_true")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", args.project):
        parser.error("invalid project name")
    if args.config == "prd" and not args.confirm_production:
        parser.error("prd requires --confirm-production")

    for source, target in SLOTS[args.slot].items():
        if not args.apply:
            print(f"Dry run: {args.project}/{args.config} {source} -> {target}")
            continue
        try:
            sync(source, target, args.project, args.config)
        except (SyncError, OSError, subprocess.SubprocessError) as exc:
            if isinstance(exc, UncertainStateError):
                print(str(exc), file=sys.stderr)
                return 1
            reason = (
                str(exc)
                if isinstance(exc, SyncError)
                else "External command failed or timed out."
            )
            print(
                f"Failed before any change; previous secret untouched. {reason}",
                file=sys.stderr,
            )
            return 1
        print(f"Verified {target} from slot {args.slot}.")
    return 0


if __name__ == "__main__":
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    sys.exit(main())
