# SPDX-License-Identifier: Apache-2.0
"""Resolve and validate egress endpoints for the deploy-test counts job.

Used by the ``wheels`` job of ``.github/workflows/deploy-test.yml`` before any
secrets are fetched so the ``counts`` job can run ``step-security/harden-runner``
in ``egress-policy: block`` mode with both its fixed endpoints (GitHub, OIDC,
Doppler, fixed count-source APIs) and any validated dynamic or conditional
hosts (Mastodon, PeerTube, Owncast, Matrix, Instagram, Threads, TikTok)
declared in ``site.yaml``.

Fails closed (non-zero exit, fixed static error message, nothing written to
``GITHUB_OUTPUT``) on unreadable or oversized configs, symlinks, FIFOs or
non-regular files, malformed YAML, anchors, aliases, merge keys, deep nesting,
duplicate or unhashable YAML keys, invalid or non-public hostnames, wildcards,
or host count overflow.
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
from yaml.events import AliasEvent, MappingStartEvent, SequenceStartEvent
from yaml.nodes import MappingNode, Node

MAX_CONFIG_BYTES = 1_048_576
MAX_DYNAMIC_HOSTS = 50
MAX_YAML_DEPTH = 64

_MERGE_TAG = "tag:yaml.org,2002:merge"
_LABEL = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
_ENDPOINT = re.compile(r"^[a-z0-9][a-z0-9.-]*:443$")
_MATRIX_ALIAS = re.compile(r"^#[A-Za-z0-9._=/+-]{1,100}:([A-Za-z0-9.-]{3,253})$")
_LOCAL_SUFFIXES = (".localhost", ".local", ".internal", ".localdomain", ".home.arpa")
_HOSTED_KINDS = frozenset({"mastodon", "peertube", "owncast"})
_CONDITIONAL_KIND_ENDPOINTS: dict[str, str] = {
    "instagram": "graph.instagram.com:443",
    "threads": "graph.threads.com:443",
    "tiktok": "open.tiktokapis.com:443",
}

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
    "token.actions.githubusercontent.com:443",
    "www.googleapis.com:443",
)


class _ConfigRefusal(ValueError):
    """Controlled failure carrying only a fixed static reason string."""


class _StrictSafeLoader(yaml.SafeLoader):
    """Hardened YAML SafeLoader rejecting anchors, aliases, merges, deep
    nesting, duplicate keys, and unhashable keys."""

    max_depth = MAX_YAML_DEPTH

    def __init__(self, stream: str) -> None:
        super().__init__(stream)
        self._depth = 0

    def compose_node(self, parent: Node | None, index: Any) -> Node | None:
        if self.check_event(AliasEvent):
            raise _ConfigRefusal("YAML aliases are not allowed.")
        event = self.current_event
        if getattr(event, "anchor", None) is not None:
            raise _ConfigRefusal("YAML anchors are not allowed.")
        nested = isinstance(event, MappingStartEvent | SequenceStartEvent)
        if nested:
            self._depth += 1
            if self._depth > self.max_depth:
                raise _ConfigRefusal("YAML nesting depth exceeds maximum allowed.")
        try:
            return super().compose_node(parent, index)
        finally:
            if nested:
                self._depth -= 1

    def construct_mapping(
        self, node: MappingNode, deep: bool = False
    ) -> dict[Any, Any]:
        seen: set[Any] = set()
        for key_node, _ in node.value:
            if key_node.tag == _MERGE_TAG:
                raise _ConfigRefusal("YAML merge keys are not allowed.")
            key = self.construct_object(key_node, deep=True)
            try:
                duplicate = key in seen
            except TypeError:
                raise _ConfigRefusal("YAML mapping key is not hashable.") from None
            if duplicate:
                raise _ConfigRefusal("Duplicate key in YAML mapping.")
            seen.add(key)
        return super().construct_mapping(node, deep=deep)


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
        raise _ConfigRefusal("Invalid count-source hostname.")
    if any(ch.isspace() or not ch.isprintable() for ch in host) or any(
        ch in host for ch in "@:/\\?#%[]*"
    ):
        raise _ConfigRefusal("Invalid count-source hostname.")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise _ConfigRefusal("IP literals are not allowed as count-source hosts.")
    try:
        ascii_host = host.lower().encode("idna").decode("ascii")
    except UnicodeError:
        raise _ConfigRefusal("Invalid count-source hostname.") from None
    ascii_host = ascii_host.lower()
    labels = ascii_host.split(".")
    if len(ascii_host) > 253 or len(labels) < 2:
        raise _ConfigRefusal("Invalid count-source hostname.")
    if not all(_LABEL.match(label) for label in labels):
        raise _ConfigRefusal("Invalid count-source hostname.")
    tld = labels[-1]
    if tld.isdigit() or re.fullmatch(r"0x[0-9a-f]*", tld):
        raise _ConfigRefusal("Invalid count-source hostname.")
    if ascii_host == "localhost" or ascii_host.endswith(_LOCAL_SUFFIXES):
        raise _ConfigRefusal("Local hostnames are not allowed as count-source hosts.")
    return ascii_host


def _read_config_bytes(path: Path) -> bytes:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise _ConfigRefusal("Configuration path must be a regular file.")
        if st.st_size > MAX_CONFIG_BYTES:
            raise _ConfigRefusal("Configuration file exceeds maximum allowed size.")
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            data = handle.read(MAX_CONFIG_BYTES + 1)
    finally:
        if fd >= 0:
            os.close(fd)
    if len(data) > MAX_CONFIG_BYTES:
        raise _ConfigRefusal("Configuration file exceeds maximum allowed size.")
    return data


def extract_extra_endpoints(config_data: object) -> list[str]:
    """Extract validated dynamic and conditional count-source endpoints."""
    if config_data is None:
        return []
    if not isinstance(config_data, dict):
        raise _ConfigRefusal("Configuration root must be a YAML mapping.")
    numbers = config_data.get("numbers")
    if numbers is None:
        return []
    if not isinstance(numbers, dict):
        raise _ConfigRefusal("The numbers section must be a YAML mapping.")

    dynamic_hosts: set[str] = set()
    conditional_endpoints: set[str] = set()

    sources = numbers.get("sources")
    if sources is not None:
        if not isinstance(sources, list):
            raise _ConfigRefusal("numbers.sources must be a list.")
        for item in sources:
            if not isinstance(item, dict):
                raise _ConfigRefusal("Each numbers.sources entry must be a mapping.")
            kind = item.get("kind")
            if not isinstance(kind, str):
                raise _ConfigRefusal(
                    "Each numbers.sources entry must have a string kind."
                )
            if kind in _HOSTED_KINDS:
                dynamic_hosts.add(validate_hostname(item.get("host")))
            elif kind == "matrix":
                room = item.get("room")
                if not isinstance(room, str):
                    raise _ConfigRefusal("Matrix room must be a string.")
                match = _MATRIX_ALIAS.match(room)
                if not match:
                    raise _ConfigRefusal("Matrix room alias is malformed.")
                dynamic_hosts.add(validate_hostname(match.group(1)))
            elif kind in _CONDITIONAL_KIND_ENDPOINTS:
                conditional_endpoints.add(_CONDITIONAL_KIND_ENDPOINTS[kind])

    fediverse = numbers.get("fediverse")
    if fediverse is not None:
        if not isinstance(fediverse, list):
            raise _ConfigRefusal("numbers.fediverse must be a list.")
        for item in fediverse:
            if not isinstance(item, dict):
                raise _ConfigRefusal("Each numbers.fediverse entry must be a mapping.")
            fedi_kind = item.get("kind")
            if not isinstance(fedi_kind, str):
                raise _ConfigRefusal(
                    "Each numbers.fediverse entry must have a string kind."
                )
            if fedi_kind == "mastodon":
                dynamic_hosts.add(validate_hostname(item.get("host")))

    if len(dynamic_hosts) > MAX_DYNAMIC_HOSTS:
        raise _ConfigRefusal("Too many dynamic count-source hosts.")

    return sorted({f"{host}:443" for host in dynamic_hosts} | conditional_endpoints)


def build_allowed_endpoints(config_path: Path) -> list[str]:
    raw = _read_config_bytes(config_path)
    text = raw.decode("utf-8")
    data = yaml.load(text, Loader=_StrictSafeLoader)  # noqa: S506 - SafeLoader subclass
    extra = extract_extra_endpoints(data)
    endpoints = sorted(set(FIXED_ENDPOINTS) | set(extra))
    for endpoint in endpoints:
        if not _ENDPOINT.fullmatch(endpoint):
            raise _ConfigRefusal("Resolved endpoint failed validation.")
    return endpoints


def _write_github_output(output_path: Path, value: str) -> None:
    if "\n" in value or "\r" in value:
        raise _ConfigRefusal("Output value contains a line break.")
    flags = (
        os.O_WRONLY
        | os.O_APPEND
        | os.O_CREAT
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    fd = os.open(output_path, flags, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise _ConfigRefusal("GITHUB_OUTPUT must be a regular file.")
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
    except _ConfigRefusal as exc:
        return fail(f"Could not resolve counts egress hosts: {exc}")
    except OSError:
        return fail("Could not read the counts configuration file.")
    except UnicodeError:
        return fail("The counts configuration file is not valid UTF-8.")
    except yaml.YAMLError:
        return fail("The counts configuration file is not valid YAML.")
    except RecursionError:
        return fail("The counts configuration file exceeds maximum nesting depth.")
    except ValueError:
        return fail("The counts configuration contains an invalid value.")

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
