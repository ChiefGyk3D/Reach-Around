#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Small, tokenless helpers for the Worker deploy workflows (issue #768).

Run as `python3 -I .github/scripts/deploy-guard.py <command> ...`. They read
JSON that `wrangler ... --json` printed to a file and print one fixed-shape
value. Nothing here touches the network or a secret, and no input is echoed
back into a workflow command (every refusal is a fixed message).

  active-version FILE        print the version id that holds the most traffic in
                             `wrangler deployments status --json` output, or
                             nothing when the output has none (a first deploy).
  link-ids FILE              print the LINK_IDS plain-text binding found in
                             `wrangler versions view <id> --json` output as a
                             compact JSON array, or nothing when it has none.
  union OLD_JSON NEW_JSON    print the compact JSON array holding every id of
                             both lists (old ones first), or exit 3 when the
                             union would pass the Worker's cap of 200 ids.
  owner-check FILE REPO [--adopt]
                             exit 4 when a recent deployment message names a
                             different repository as the Worker's owner. With
                             --adopt (dispatch only, see adopt-check) a Worker
                             with no owner tag or only truncated legacy tags
                             is accepted; a foreign owner is still refused.
  adopt-check EVENT ADOPT FIRST_DEPLOY
                             exit 0 only for a workflow_dispatch run with
                             adopt exactly "true" and first_deploy not "true".

The shape of wrangler's JSON is INFERRED, not documented
(https://developers.cloudflare.com/workers/wrangler/commands/workers/ , read
2026-11-24, lists the flags but not the fields). The readers therefore search
the whole document for the field they need and print nothing when it is not
there; the workflow treats "nothing" as "unknown" and says so in the log.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import tomllib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
LINK_ID = re.compile(r"[a-z0-9-]{1,40}")
MAX_LINK_IDS = (
    200  # worker/src/sites.ts MAX_LINKS, the grammar deploy-test.yml enforces
)
OWNER = re.compile(r"ra-owner=|reach-around-owner=")
REPO = re.compile(r"[A-Za-z0-9._-]{1,100}/[A-Za-z0-9._-]{1,100}")
MAX_BYTES = 2_000_000


def load(path: str) -> Any:
    file = Path(path)
    if file.is_symlink() or not file.is_file() or file.stat().st_size > MAX_BYTES:
        return None
    try:
        return json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def walk(node: Any) -> Iterator[Any]:
    """Every value in the document, depth first, in document order."""
    yield node
    if isinstance(node, dict):
        for value in node.values():
            yield from walk(value)
    elif isinstance(node, list):
        for value in node:
            yield from walk(value)


def active_version(doc: Any) -> str:
    best = ""
    best_pct = -1.0
    for node in walk(doc):
        if not isinstance(node, dict):
            continue
        version = node.get("version_id", node.get("versionId"))
        if not isinstance(version, str) or not UUID.fullmatch(version):
            continue
        pct = node.get("percentage", 100)
        pct = (
            float(pct)
            if isinstance(pct, (int, float)) and not isinstance(pct, bool)
            else 0.0
        )
        if pct > best_pct:
            best, best_pct = version, pct
    return best


def parse_ids(text: object) -> list[str] | None:
    if not isinstance(text, str):
        return None
    try:
        value = json.loads(text)
    except ValueError:
        return None
    if not isinstance(value, list) or len(value) > MAX_LINK_IDS:
        return None
    if not all(isinstance(item, str) and LINK_ID.fullmatch(item) for item in value):
        return None
    return list(value)


def link_ids(doc: Any) -> list[str] | None:
    for node in walk(doc):
        if isinstance(node, dict) and node.get("name") == "LINK_IDS":
            ids = parse_ids(node.get("text"))
            if ids is not None:
                return ids
    return None


def union(old: list[str], new: list[str]) -> list[str] | None:
    merged = list(dict.fromkeys([*old, *new]))
    return merged if len(merged) <= MAX_LINK_IDS else None


def compact(ids: list[str]) -> str:
    return json.dumps(ids, separators=(",", ":"))


TRUNCATED = re.compile(
    r"reach-around-owner=[A-Za-z0-9._-]{1,100}(?:/[A-Za-z0-9._-]{0,100})?\.\.\."
)


FULL_TAG = re.compile(
    r"(?:ra-owner=[0-9a-f]{16}|reach-around-owner=[A-Za-z0-9._-]{1,100}/[A-Za-z0-9._-]{1,100})"
)


def has_matching_full_tag(doc: Any, repo: str) -> bool:
    """True when any message carries a full tag for this repository.

    Order independent: wrangler lists deployments oldest first, the API newest
    first, and the guard must not care which one it was given.
    """
    for node in walk(doc):
        if not isinstance(node, str):
            continue
        markers = list(OWNER.finditer(node))
        if len(markers) != 1:
            continue
        start = markers[0].start()
        if start and not node[start - 1].isspace():
            continue
        tag = node[start:].split(maxsplit=1)[0]
        if (
            FULL_TAG.fullmatch(tag)
            and not tag.endswith("...")
            and owner_matches(tag, repo)
        ):
            return True
    return False


def owner_tags(doc: Any, repo: str, adopt: bool = False) -> list[str] | None:
    tags = []
    matched = has_matching_full_tag(doc, repo)
    for node in walk(doc):
        if not isinstance(node, str):
            continue
        markers = list(OWNER.finditer(node))
        if len(markers) > 1:
            return None
        if markers:
            start = markers[0].start()
            if start and not node[start - 1].isspace():
                return None
            tag = node[start:].split(maxsplit=1)[0]
            if (matched or adopt) and tag == node[start:] and TRUNCATED.fullmatch(tag):
                prefix = tag.removeprefix("reach-around-owner=").removesuffix("...")
                if repo.startswith(prefix):
                    continue
                # A truncated tag of another repository stays a tag, so the
                # owner mismatch refuses.
                tags.append(tag)
                continue
            if not FULL_TAG.fullmatch(tag) or tag.endswith("..."):
                return None
            tags.append(tag)
    return tags


def owner_matches(tag: str, repo: str) -> bool:
    if tag.startswith("ra-owner="):
        value = tag.removeprefix("ra-owner=")
        return value == hashlib.sha256(repo.encode("utf-8")).hexdigest()[:16]
    return tag.removeprefix("reach-around-owner=") == repo


def first_deploy_check(status: str, doc: Any) -> bool:
    return (
        status == "404"
        and isinstance(doc, dict)
        and doc.get("success") is False
        and isinstance(doc.get("errors"), list)
        and any(
            isinstance(error, dict) and error.get("code") == 10007
            for error in doc["errors"]
        )
    )


def route_covers_probe(pattern: str, host: str) -> bool:
    expression = re.escape(pattern).replace(r"\*", ".*")
    return re.fullmatch(expression, f"{host}/e/deploy-probe") is not None


def regular(path: Path) -> bool:
    return (
        not path.is_symlink()
        and path.is_file()
        and path.stat().st_nlink == 1
        and path.stat().st_size > 0
    )


def kit_target() -> bool:
    env = os.environ
    tier = env.get("ENVIRONMENT")
    if tier not in ("staging", "production"):
        return False
    namespace = env.get("KIT_KV_ID", "")
    worker = env.get("WORKER_NAME", "")
    account = env.get("CLOUDFLARE_ACCOUNT_ID", "")
    prefix = tier.upper()
    public = env.get("PUB_KV_ID", "")
    ids = [
        env.get("STAGING_KIT_KV_ID", ""),
        env.get("PRODUCTION_KIT_KV_ID", ""),
        public,
    ]
    return (
        namespace == env.get("KIT_KV_NAMESPACE_ID") == env.get(prefix + "_KIT_KV_ID")
        and env.get("PUB_KV_INPUT", "") in ("", public)
        and all(
            re.fullmatch("[0-9a-f]{32}", value) and value != "0" * 32 for value in ids
        )
        and len(ids) == len(set(ids))
        and not set(ids).intersection(
            env.get(name, "").lower()
            for name in ("LIVE_KV_ID", "STAGING_LIVE_KV_ID", "PRODUCTION_LIVE_KV_ID")
        )
        and bool(re.fullmatch("[a-z0-9][a-z0-9-]{0,62}", worker))
        and worker == env.get(prefix + "_WORKER_NAME")
        and worker
        != env.get(
            "PRODUCTION_WORKER_NAME" if tier == "staging" else "STAGING_WORKER_NAME"
        )
        and bool(re.fullmatch("[0-9a-f]{32}", account))
        and account != "0" * 32
        and account == env.get("TRUSTED_ACCOUNT_ID")
        and env.get("DOPPLER_CONFIG")
        in (("dev", "stg") if tier == "staging" else ("prd",))
    )


def kit_check(mode: str) -> bool:
    if not kit_target():
        return False
    if mode == "kit-target":
        return True
    config = Path("wrangler.deploy.toml")
    if not regular(config):
        return False
    raw = config.read_bytes()
    data = tomllib.loads(raw.decode())
    expected = [{"binding": "KIT", "id": os.environ["KIT_KV_ID"]}]
    if live := os.environ.get("LIVE_KV_ID"):
        if os.environ.get("LIVE_TWITCH_HANDLE") or os.environ.get("LIVE_KICK_HANDLE"):
            expected.insert(0, {"binding": "LIVE_KV", "id": live})
    bindings = data.get("kv_namespaces")
    if not isinstance(bindings, list) or "env" in data or "account_id" in data:
        return False
    public = {"binding": "PUB", "id": os.environ["PUB_KV_ID"]}
    if public in bindings:
        bindings.remove(public)
    if bindings != expected:
        return False
    if mode == "kit-config":
        return True
    if mode == "kit-upload":
        directory = Path(os.environ["GITHUB_WORKSPACE"]) / "kit-in"
        return not directory.is_symlink() and regular(directory / "kit.html")

    # Bind the recovery record to this run's target, config and exact previous bytes.
    temp = Path(os.environ["RUNNER_TEMP"])
    state = temp / "kit-state"
    previous = temp / "kit-previous.html"
    seal = temp / "kit-snapshot.sha256"
    if not regular(state):
        return False
    status = state.read_bytes()
    digest = hashlib.sha256(raw)
    digest.update(status)
    for key in (
        "ENVIRONMENT",
        "WORKER_NAME",
        "CLOUDFLARE_ACCOUNT_ID",
        "DOPPLER_CONFIG",
        "GITHUB_RUN_ID",
        "GITHUB_RUN_ATTEMPT",
    ):
        digest.update(b"\0" + os.environ.get(key, "").encode())
    if status == b"present\n" and regular(previous):
        digest.update(previous.read_bytes())
    elif status != b"absent\n" or previous.exists() or previous.is_symlink():
        return False
    if mode == "kit-snapshot":
        with seal.open("x") as stream:
            stream.write(digest.hexdigest())
        return True
    return regular(seal) and seal.read_text() == digest.hexdigest()


def main(argv: list[str]) -> int:
    cmd = argv[1] if len(argv) > 1 else ""
    if cmd in {"kit-target", "kit-config", "kit-upload", "kit-snapshot", "kit-restore"}:
        try:
            if kit_check(cmd):
                return 0
        except (KeyError, OSError, ValueError):
            pass
        print("::error::kit target, binding, artifact or snapshot check failed")
        return 4
    if cmd == "active-version" and len(argv) == 3:
        print(active_version(load(argv[2])))
        return 0
    if cmd == "link-ids" and len(argv) == 3:
        ids = link_ids(load(argv[2]))
        print("" if ids is None else compact(ids))
        return 0
    if cmd == "union" and len(argv) == 4:
        old, new = parse_ids(argv[2]), parse_ids(argv[3])
        if old is None or new is None:
            print("::error::union needs two JSON arrays of valid link ids")
            return 2
        merged = union(old, new)
        if merged is None:
            print(
                "::notice::old and new link ids together pass the cap of 200; "
                "deploying the new list only"
            )
            return 3
        print(compact(merged))
        return 0
    if cmd == "adopt-check" and len(argv) == 5:
        if argv[2] == "workflow_dispatch" and argv[3] == "true" and argv[4] != "true":
            return 0
        return 4
    adopt = cmd == "owner-check" and len(argv) == 5 and argv[4] == "--adopt"
    if cmd == "owner-check" and (len(argv) == 4 or adopt):
        if not REPO.fullmatch(argv[3]):
            print("::error::owner-check needs an owner/name repository")
            return 2
        tags = owner_tags(load(argv[2]), argv[3], adopt)
        if tags is not None and not tags and adopt:
            return 0
        if not tags:
            print(
                "::error::Worker was not deployed by this workflow; "
                "adoption is a deliberate manual step"
            )
            return 4
        if any(not owner_matches(tag, argv[3]) for tag in tags):
            print(
                "::error::a recent deployment of this Worker was made for a "
                "different repository. One Worker has one deploying repository "
                "(docs/deploy.md, Single owner)."
            )
            return 4
        return 0
    if cmd == "first-deploy-check" and len(argv) == 4:
        if first_deploy_check(argv[2], load(argv[3])):
            return 0
        if argv[2] == "200":
            print("::error::first_deploy refused: Worker exists (status 200)")
            return 4
        status = argv[2] if re.fullmatch(r"[0-9]{3}", argv[2]) else "unknown"
        print(f"::error::first_deploy refused: Worker existence check status {status}")
        return 4
    if cmd == "route-check" and len(argv) == 4:
        if route_covers_probe(argv[2], argv[3]):
            return 0
        print("::error::route_pattern must cover /e/deploy-probe")
        return 4
    print(
        "usage: deploy-guard.py active-version|link-ids|union|owner-check ...",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
