# SPDX-License-Identifier: Apache-2.0
"""Resolve and validate egress endpoints for the deploy-test counts job.

Used by the ``wheels`` job of ``.github/workflows/deploy-test.yml`` before any
secrets are fetched so the ``counts`` job can run ``step-security/harden-runner``
in ``egress-policy: block`` mode with both its fixed endpoints (GitHub,
Doppler, fixed count-source APIs) and any validated dynamic hosts (Mastodon,
PeerTube, Owncast, Matrix) declared in ``site.yaml``.

Fails closed (non-zero exit, nothing written to ``GITHUB_OUTPUT``) on unreadable
or oversized configs, symlinks, non-regular files, malformed YAML, duplicate
YAML keys, invalid or non-public hostnames, wildcards, or host count overflow.
"""

from __future__ import annotations

import argparse
import ipaddress
import os
import re
import stat
import sys
from pathlib import Path
from typing import Any

import yaml

MAX_CONFIG_BYTES = 1_048_576
MAX_DYNAMIC_HOSTS = 50

_LABEL = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
_ENDPOINT = re.compile(r"^[a-z0-9][a-z0-9.-]*:443$")
_MATRIX_ALIAS = re.compile(r"^#[A-Za-z0-9._=/+-]{1,100}:([A-Za-z0-9.-]{3,253})$")
_LOCAL_SUFFIXES = (".localhost", ".local", ".internal", ".localdomain", ".home.arpa")
_HOSTED_KINDS = frozenset({"mastodon", "peertube", "owncast"})

# Fixed endpoints required by the `counts` job in deploy-test.yml:
# GitHub + Actions artifact/OIDC endpoints, Doppler OIDC API, and fixed
# count-source APIs. PyPI is intentionally excluded (wheels-only install).
FIXED_ENDPOINTS: tuple[str, ...] = (
    "api.doppler.com:443",
    "api.github.com:443",
    "api.twitch.tv:443",
    "discord.com:443",
    "github.com:443",
    "id.twitch.tv:443",
    "objects.githubusercontent.com:443",
    "public.api.bsky.app:443",
    "raw.githubusercontent.com:443",
    "release-assets.githubusercontent.com:443",
    "results-receiver.actions.githubusercontent.com:443",
    "www.googleapis.com:443",
)


class _StrictSafeLoader(yaml.SafeLoader):
    """YAML SafeLoader that rejects duplicate mapping keys."""


def _construct_mapping_no_dups(
    loader: _StrictSafeLoader, node: yaml.MappingNode, deep: bool = False
) -> dict[Any, Any]:
    mapping: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in mapping:
            raise ValueError("duplicate key in YAML mapping")
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_StrictSafeLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping_no_dups
)


def fail(message: str) -> int:
    print(f"::error::{message}")
    return 1


def validate_hostname(host: object) -> str:
    """Return the lowercase ASCII (IDNA) form of a public-looking hostname.

    Mirrors ``reach_around.net.egress.validate_hostname``: refuses IP literals,
    single-label names, ``localhost`` and local suffixes, wildcards, userinfo,
    ports, paths, whitespace, control characters, empty labels, and trailing
    dots.
    """
    if not isinstance(host, str) or not host or len(host) > 253 * 4:
        raise ValueError("invalid hostname")
    if any(ch.isspace() or not ch.isprintable() for ch in host) or any(
        ch in host for ch in "@:/\\?#%[]*"
    ):
        raise ValueError("invalid hostname")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise ValueError("IP literals are not allowed")
    try:
        ascii_host = host.lower().encode("idna").decode("ascii")
    except UnicodeError:
        raise ValueError("invalid hostname") from None
    ascii_host = ascii_host.lower()
    labels = ascii_host.split(".")
    if len(ascii_host) > 253 or len(labels) < 2:
        raise ValueError("invalid hostname")
    if not all(_LABEL.match(label) for label in labels):
        raise ValueError("invalid hostname")
    tld = labels[-1]
    if tld.isdigit() or re.fullmatch(r"0x[0-9a-f]*", tld):
        raise ValueError("invalid hostname")
    if ascii_host == "localhost" or ascii_host.endswith(_LOCAL_SUFFIXES):
        raise ValueError("local hostnames are not allowed")
    return ascii_host


def _read_config_bytes(path: Path) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("config must be a regular file")
        if st.st_size > MAX_CONFIG_BYTES:
            raise ValueError("config exceeds maximum allowed size")
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            data = handle.read(MAX_CONFIG_BYTES + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(data) > MAX_CONFIG_BYTES:
        raise ValueError("config exceeds maximum allowed size")
    return data


def extract_dynamic_hosts(config_data: object) -> list[str]:
    """Extract and validate dynamic count-source hostnames from parsed config."""
    if config_data is None:
        return []
    if not isinstance(config_data, dict):
        raise ValueError("config root must be a mapping")
    numbers = config_data.get("numbers")
    if numbers is None:
        return []
    if not isinstance(numbers, dict):
        raise ValueError("numbers must be a mapping")

    hosts: set[str] = set()

    sources = numbers.get("sources")
    if sources is not None:
        if not isinstance(sources, list):
            raise ValueError("numbers.sources must be a list")
        for item in sources:
            if not isinstance(item, dict):
                raise ValueError("each numbers.sources entry must be a mapping")
            kind = item.get("kind")
            if kind in _HOSTED_KINDS:
                hosts.add(validate_hostname(item.get("host")))
            elif kind == "matrix":
                room = item.get("room")
                if not isinstance(room, str):
                    raise ValueError("matrix room must be a string")
                match = _MATRIX_ALIAS.match(room)
                if not match:
                    raise ValueError("matrix room alias is malformed")
                hosts.add(validate_hostname(match.group(1)))

    fediverse = numbers.get("fediverse")
    if fediverse is not None:
        if not isinstance(fediverse, list):
            raise ValueError("numbers.fediverse must be a list")
        for item in fediverse:
            if not isinstance(item, dict):
                raise ValueError("each numbers.fediverse entry must be a mapping")
            if item.get("kind") == "mastodon":
                hosts.add(validate_hostname(item.get("host")))

    if len(hosts) > MAX_DYNAMIC_HOSTS:
        raise ValueError("too many dynamic count-source hosts")
    return sorted(hosts)


def build_allowed_endpoints(config_path: Path) -> list[str]:
    raw = _read_config_bytes(config_path)
    text = raw.decode("utf-8")
    data = yaml.load(text, Loader=_StrictSafeLoader)  # noqa: S506 - SafeLoader subclass
    dynamic_hosts = extract_dynamic_hosts(data)
    endpoints = sorted(set(FIXED_ENDPOINTS) | {f"{host}:443" for host in dynamic_hosts})
    for endpoint in endpoints:
        if not _ENDPOINT.fullmatch(endpoint):
            raise ValueError("resolved endpoint failed validation")
    return endpoints


def _write_github_output(output_path: Path, value: str) -> None:
    if "\n" in value or "\r" in value:
        raise ValueError("output value contains line break")
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(output_path, flags, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("GITHUB_OUTPUT must be a regular file")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd = -1
            handle.write(f"allowed_endpoints={value}\n")
    finally:
        if fd >= 0:
            os.close(fd)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Resolve validated harden-runner endpoints for counts refresh."
    )
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args(argv)

    try:
        endpoints = build_allowed_endpoints(args.config)
    except (OSError, UnicodeError, yaml.YAMLError, ValueError, RecursionError) as exc:
        # Never echo raw untrusted host strings into workflow commands.
        reason = str(exc).splitlines()[0][:120] if str(exc) else "invalid config"
        if "::" in reason:
            reason = "invalid config"
        return fail(f"Could not resolve counts egress hosts: {reason}")

    joined = " ".join(endpoints)
    gh_output = os.environ.get("GITHUB_OUTPUT", "")
    if gh_output:
        try:
            _write_github_output(Path(gh_output), joined)
        except (OSError, ValueError):
            return fail("Could not write allowed_endpoints to GITHUB_OUTPUT.")
    print(f"Resolved {len(endpoints)} validated egress endpoints for counts refresh.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
