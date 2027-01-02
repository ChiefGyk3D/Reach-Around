# SPDX-License-Identifier: Apache-2.0
"""The instance-file copy path: one allowlist for every slot, and fail closed."""

from __future__ import annotations

import ast
import os
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from assetpaths import asset_file, png
from reach_around.config import SiteConfig
from reach_around.site import assets
from reach_around.site.assets import collect_assets
from reach_around.site.build import build_site
from reach_around.site.fingerprint import hashed_name

TODAY = date(2027, 3, 10)
IEND = b"\x00\x00\x00\x00IEND\xaeB`\x82"
PNG = b"\x89PNG\r\n\x1a\nsynthetic" + IEND


def make(**parts: Any) -> SiteConfig:
    data: dict[str, Any] = {
        "version": 1,
        "creator": {"name": "C", **parts.pop("creator", {})},
        "tabs": [
            {
                "id": "a",
                "title": "A",
                "blocks": parts.pop("blocks", [])
                or [{"id": "one", "title": "One", "url": "https://example.com/1"}],
            }
        ],
    }
    if parts:
        data["theme"] = parts
    return SiteConfig.model_validate(data)


def avatar_config() -> SiteConfig:
    return make(creator={"avatar": "media/a.png"})


def run(cfg: SiteConfig, work: Path, out: Path) -> None:
    build_site(cfg, out, today=TODAY, assets_dir=work)


# --- one allowlist for every slot ----------------------------------------------


@pytest.mark.parametrize("name", ["site.yaml", "notes.txt", "key.pem", "a"])
def test_image_block_cannot_publish_a_non_image_file(tmp_path: Path, name: str) -> None:
    work = tmp_path / "inst"
    work.mkdir()
    (work / name).write_text("SECRET=1")
    cfg = make(blocks=[{"id": "pic", "src": name, "alt": "x"}])
    with pytest.raises(ValueError, match=r"tabs\[0\]\.blocks\[0\]\.src.*image"):
        run(cfg, work, tmp_path / "out")
    assert not (tmp_path / "out" / name).exists()


def test_an_image_block_with_an_image_extension_still_works(tmp_path: Path) -> None:
    work = tmp_path / "inst"
    work.mkdir()
    (work / "p.png").write_bytes(PNG)
    cfg = make(blocks=[{"id": "pic", "src": "p.png", "alt": "x"}])
    run(cfg, work, tmp_path / "out")
    assert asset_file(tmp_path / "out", "p.png").read_bytes() == PNG


def _forge(cfg: SiteConfig, key: str, value: str) -> SiteConfig:
    """Return ``cfg`` with one slot set past validation, as a bug could."""
    if key.startswith("creator."):
        creator = cfg.creator.model_copy(update={key.split(".")[1]: value})
        return cfg.model_copy(update={"creator": creator})
    if key.startswith("theme.fonts."):
        fonts = cfg.theme.fonts.model_copy(update={key.split(".")[2]: value})
        theme = cfg.theme.model_copy(update={"fonts": fonts})
        return cfg.model_copy(update={"theme": theme})
    theme = cfg.theme.model_copy(update={key.split(".")[1]: value})
    return cfg.model_copy(update={"theme": theme})


@pytest.mark.parametrize(
    ("key", "bad"),
    [
        ("creator.avatar", "secret.yaml"),
        ("creator.favicon", "secret.yaml"),
        ("theme.mascot", "secret.yaml"),
        ("theme.background", "secret.yaml"),
        ("theme.fonts.body", "secret.yaml"),
        ("theme.fonts.heading", "a.png"),
        ("creator.avatar", "font.woff2"),
    ],
)
def test_every_slot_goes_through_the_same_check(
    tmp_path: Path, key: str, bad: str
) -> None:
    work = tmp_path / "inst"
    work.mkdir()
    for name in ("secret.yaml", "a.png", "font.woff2"):
        (work / name).write_bytes(PNG)
    cfg = _forge(make(), key, bad)
    # Fonts are found by their own extension, so a non-font name there is
    # simply not a local file; every other slot must be refused by name.
    if key.startswith("theme.fonts.") and not bad.endswith(".woff2"):
        assert collect_assets(cfg, work) == {}
        return
    with pytest.raises(ValueError, match=key.replace(".", r"\.")):
        collect_assets(cfg, work)


@pytest.mark.parametrize(
    "path",
    [
        "static/a.png",
        "STATIC/a.png",
        "Static/a.png",
        "privacy/a.png",
        "PRIVACY/a.png",
        "Privacy/a.png",
    ],
)
def test_copy_path_refuses_reserved_folders_in_every_case(
    tmp_path: Path, path: str
) -> None:
    cfg = _forge(make(), "creator.favicon", path)
    with pytest.raises(ValueError, match="folder the build writes itself"):
        collect_assets(cfg, tmp_path)


# Windows strips trailing dots and spaces from a path part, so ``static./a.png``
# names the build-owned ``static/`` folder there (#999).
TRAILING_DOT_PATHS = [
    "static./a.png",
    "static.../a.png",
    "privacy./a.png",
    "STATIC./a.png",
    "media/static./a.png",
    "media./a.png",
    "media/a./b.png",
]


@pytest.mark.parametrize("path", TRAILING_DOT_PATHS)
def test_copy_path_refuses_a_part_that_ends_in_a_dot(tmp_path: Path, path: str) -> None:
    cfg = _forge(make(), "creator.favicon", path)
    with pytest.raises(ValueError, match="ends in a dot or a space"):
        collect_assets(cfg, tmp_path)


DEVICE_NAME_PATHS = [
    "CON.png",
    "media/NUL.jpg",
    "COM1/a.png",
    "media/LPT1/a.svg",
    "aux.jpeg",
    "prn.png",
    "media/com9.png",
]


@pytest.mark.parametrize("path", DEVICE_NAME_PATHS)
def test_copy_path_refuses_a_windows_device_name(tmp_path: Path, path: str) -> None:
    cfg = _forge(make(), "creator.favicon", path)
    with pytest.raises(ValueError, match="Windows device name"):
        collect_assets(cfg, tmp_path)


@pytest.mark.parametrize(
    "path", ["media/console.png", "nul-icon.png", "com10.png", "a.con.png"]
)
def test_similar_names_are_still_collected(tmp_path: Path, path: str) -> None:
    work = tmp_path / "inst"
    (work / "media").mkdir(parents=True)
    (work / path).write_bytes(PNG)
    cfg = _forge(make(), "creator.favicon", path)
    assert list(collect_assets(cfg, work)) == [Path(path)]


CANARY = "canary-secret"
ECHOES = [
    "https://user:secret@example.test/a.png.",
    "https://user:secret@example.test/a/b/c/d/e/f/g/h.txt?sig=secret",
    "https://public@secret@example.test/a.txt",
    "https://example.test/token-secret/a.txt",
    "//user:secret@example.test/a.txt",
    "mailto:user@secret.example",
    "https://example.test/a.png#secret-fragment",
    "https://user:secret@example.test/static/a.png",
    "https://user:secret@example.test/CON.png",
    "token?sig=secret",
    "a.png?X-Amz-Signature=secret",
    "a\\b?key=secret",
    "x.png?",
    "x#",
    "a b.txt",
    "k:secret.txt",
    "line\n.txt",
    # Plain names are not shown either (#999 round 4).
    f"{CANARY}-api-key.txt",
    f"token/production-{CANARY}.txt",
    f"{CANARY}/static/a.png",
    f"{CANARY}./a.png",
    f"{CANARY}/CON.png",
    f"{CANARY}/../a.png",
]


@pytest.mark.parametrize("value", ECHOES)
def test_a_refused_slot_shows_only_its_key(tmp_path: Path, value: str) -> None:
    # A forged value that is not a local file is not a slot, so feed it straight
    # to the collector the way a bug that yields it would.
    with pytest.raises(ValueError) as caught:
        assets._collect([("creator.avatar", value, "image")], tmp_path)
    text = str(caught.value)
    assert text.startswith("creator.avatar: ")
    for part in ("secret", "user", "token", "sig", "a.png", ".txt'", "x#"):
        assert part not in text.replace("image file ending in", ""), part
    assert not any(ch in text for ch in "?#\\\n'")
    assert len(text) < 200


def test_errors_after_the_slot_check_show_only_the_key(tmp_path: Path) -> None:
    work = tmp_path / "inst"
    work.mkdir()
    name = f"{CANARY}-api-key"
    (work / f"{name}.png").write_bytes(b"not a png")
    (work / f"{name}.txt").write_bytes(b"")
    (work / f"{name}-dir.png").mkdir()
    (work / f"{name}-link.png").symlink_to(work / f"{name}.png")
    for kind, rel in (
        ("image", f"{name}.png"),
        ("license", f"{name}.txt"),
        ("image", f"{name}-dir.png"),
        ("image", f"{name}-link.png"),
        ("image", f"{name}-missing.png"),
        ("image", f"{CANARY}/sub/missing.png"),
    ):
        with pytest.raises(ValueError) as caught:
            assets._collect([("creator.favicon", rel, kind)], work)
        text = str(caught.value)
        assert text.startswith("creator.favicon: ") or "instance directory" in text
        assert CANARY not in text, rel
        assert str(work) not in text, rel


def test_no_slot_message_formats_a_value() -> None:
    # The guard: a message in assets.py that formats the path itself, not a key.
    source = Path(assets.__file__).read_text(encoding="utf-8")
    assert "_shown" not in source
    for formatted in ("{rel}", "{rel!r}", "{root}"):
        assert formatted not in source


def test_a_part_with_an_inner_dot_is_still_collected(tmp_path: Path) -> None:
    work = tmp_path / "inst"
    (work / "media").mkdir(parents=True)
    (work / "media" / "a.b.png").write_bytes(PNG)
    cfg = _forge(make(), "creator.favicon", "media/a.b.png")
    assert list(collect_assets(cfg, work)) == [Path("media/a.b.png")]


def rich_config() -> SiteConfig:
    """A config that names a file in every slot the copy path knows."""
    post = {
        "platform": "tiktok",
        "thumbnail": "media/post.png",
        "views": 1,
        "likes": 1,
        "comments": 1,
    }
    study = {
        "thumbnails": ["media/study.png"],
        "views": 1,
        "likes": 1,
        "comments": 1,
        "period_start": "2027-02-01",
        "period_end": "2027-02-28",
    }
    kit = {
        "title": "Kit",
        "about": "About",
        "turnstile_site_key": "0x4AAAAAAAexampleKey",
        "metrics": [
            {
                "platform": "twitch",
                "label": "Followers",
                "value": 1,
                "as_of": "2027-03-01",
            }
        ],
        "photo": "media/photo.png",
        "recent_posts": [post],
        "partners": [{"name": "Acme", "logo": "media/logo.png"}],
        "case_studies": [study],
    }
    link = {"id": "one", "title": "One", "url": "https://example.com/1"}
    return SiteConfig.model_validate(
        {
            "version": 1,
            "creator": {
                "name": "C",
                "avatar": "media/avatar.png",
                "favicon": "media/favicon.png",
                "share_image": "media/share.png",
                "apple_touch_icon": "media/touch.png",
            },
            "theme": {
                "background": "media/bg.png",
                "mascot": "media/mascot.png",
                "fonts": {
                    "body": "fonts/body.woff2",
                    "heading": "fonts/head.woff2",
                    "license": "fonts/OFL.txt",
                },
            },
            "kit": kit,
            "features": {"kit_gate": True},
            "privacy": {
                "controller_name": "C",
                "contact": "example.com/contact",
            },
            "tabs": [
                {
                    "id": "a",
                    "title": "A",
                    "blocks": [
                        {**link, "image": "media/thumb.png"},
                        {"id": "pic", "src": "media/pic.png", "alt": "x"},
                        {
                            "id": "sec",
                            "title": "Sec",
                            "links": [{**link, "id": "two", "image": "media/t2.png"}],
                        },
                        {
                            "id": "pay",
                            "coins": [
                                {
                                    "coin": "btc",
                                    "address": "bc1qexampleexampleexampleexample",
                                    "qr": "media/qr.png",
                                }
                            ],
                        },
                    ],
                }
            ],
        }
    )


EXPECTED_SLOT_KEYS = {
    "creator.avatar",
    "creator.favicon",
    "creator.share_image",
    "creator.apple_touch_icon",
    "theme.background",
    "theme.mascot",
    "theme.fonts.body",
    "theme.fonts.heading",
    "theme.fonts.license",
    "kit.recent_posts[0].thumbnail",
    "kit.photo",
    "kit.partners[0].logo",
    "kit.case_studies[0].thumbnails[0]",
    "tabs[0].blocks[0].image",
    "tabs[0].blocks[1].src",
    "tabs[0].blocks[2].links[0].image",
    "tabs[0].blocks[3].coins[0].qr",
}


def test_every_config_derived_copy_goes_through_the_central_helper(
    tmp_path: Path,
) -> None:
    slots = list(assets._slots(rich_config()))
    keys = {key for key, _rel, _kind in slots}
    # Collect loosely, assert strictly: every named slot is enumerated, and the
    # public and private groups together are exactly the slot list.
    assert keys >= EXPECTED_SLOT_KEYS, EXPECTED_SLOT_KEYS - keys
    assert {kind for _k, _r, kind in slots} == set(assets._KINDS)
    cfg = rich_config()
    grouped = list(assets._public_slots(cfg)) + list(assets._private_kit_slots(cfg))
    assert sorted(grouped) == sorted(slots)
    for key, _rel, kind in slots:
        ext = assets._KINDS[kind][0]
        for bad, why in (
            (f"static./a{ext}", "ends in a dot or a space"),
            (f"STATIC/a{ext}", "folder the build writes itself"),
            (f"Privacy/a{ext}", "folder the build writes itself"),
            (f"media/CON{ext}", "Windows device name"),
        ):
            with pytest.raises(ValueError, match=why):
                assets._collect([(key, bad, kind)], tmp_path)


# Every call anywhere under src that opens, reads, copies, writes or removes a file,
# with the reviewed reason it is safe (#1033, after #1002 for the instance modules).
# A call that is not listed here fails the test, so a new unchecked read or copy has
# to be reviewed.
_FS_CALLS = {
    "open",
    "read_bytes",
    "read_text",
    "write_bytes",
    "write_text",
    "copy",
    "copy2",
    "copyfile",
    "copytree",
    "unlink",
}
# Each key maps to (exact call count, reviewed reason). A count that moves fails the
# test, so a second unchecked call in a reviewed function is seen (#1002).
ALLOWED: dict[tuple[str, str, str], tuple[int, str]] = {
    (
        "sponsor/outreach.py",
        "_sources",
        "reach_around.kit.measures_file.load_measures_for_build",
    ): (1, "loads verified measures through the reviewed anchored reader"),
    (
        "sponsor/outreach.py",
        "write_draft",
        "reach_around.kit.output.write_private",
    ): (1, "writes the draft through the reviewed private writer"),
    (
        "sponsor/price_table.py",
        "build_price_table_from_measures_file",
        "reach_around.kit.measures_file.load_measures_for_build",
    ): (1, "loads verified measures through the reviewed anchored reader"),
    (
        "sponsor/price_table.py",
        "build_price_table_for_build",
        "reach_around.kit.output.write_private",
    ): (
        2,
        (
            "writes temporary kit-binding.json and kit-measures.json in a mode "
            "0700 tempdir"
        ),
    ),
    (
        "sponsor/price_table.py",
        "build_price_table_for_build",
        "reach_around.kit.measures_file.private_scalars",
    ): (
        1,
        "builds private-value inventory in memory for check_no_private_values",
    ),
    (
        "sponsor/price_table.py",
        "write_price_table",
        "reach_around.kit.output.write_private",
    ): (1, "writes the price table through the reviewed private writer"),
    (
        "sponsor/price_table.py",
        "load_price_table",
        "reach_around.kit.binding.read_anchored",
    ): (1, "reads the price table through the reviewed anchored reader"),
    ("sponsor/ai.py", "_lock", "os.open"): (
        2,
        (
            "ledger parent opened without following its final symlink and "
            "checked for ownership and write permissions; lock opened relative "
            "to it without following symlinks and checked regular"
        ),
    ),
    ("sponsor/ai.py", "_read", "os.open"): (
        1,
        (
            "owner-specified ledger opened without following its final symlink "
            "and checked regular, under the ledger lock"
        ),
    ),
    ("sponsor/ai.py", "_write", "os.open"): (
        1,
        (
            "owner-specified ledger parent opened for fsync after atomic "
            "replacement, under the ledger lock"
        ),
    ),
    ("sponsor/ai.py", "_write", "unlink"): (
        1,
        "cleanup of the temporary ledger file from mkstemp, under the ledger lock",
    ),
    ("site/assets.py", "_open_dir", "os.open"): (
        1,
        "O_NOFOLLOW walk, after _check_slot",
    ),
    ("site/assets.py", "_read", "os.open"): (1, "O_NOFOLLOW read, after _check_slot"),
    ("site/build.py", "_static_files", "read_bytes"): (2, "packaged static files"),
    ("site/build.py", "_empty", "unlink"): (1, "the checked output directory"),
    ("site/build.py", "_empty", "shutil.rmtree"): (1, "the checked output directory"),
    ("site/build.py", "_write", "open"): (
        1,
        "writes checked or packaged paths in the private stage or checked output",
    ),
    ("site/build.py", "_sync_dir", "os.open"): (1, "syncs build output directories"),
    ("site/build.py", "marker_data", "os.open"): (
        1,
        "opens private marker without following symlinks and checks its identity",
    ),
    ("site/build.py", "remove_marked", "os.open"): (
        2,
        "opens the checked directory and its parent without following symlinks",
    ),
    ("site/build.py", "remove_marked", "shutil.rmtree"): (
        1,
        "removes the identity-checked directory relative to its parent fd",
    ),
    ("site/build.py", "remove_marked", "unlink"): (
        4,
        "removes private marker links during quarantine cleanup",
    ),
    ("site/build.py", "reserve", "os.open"): (
        1,
        "exclusively creates the private sibling owner marker",
    ),
    ("site/build.py", "_publish", "os.open"): (
        1,
        "opens the output parent without following symlinks for validation",
    ),
    ("site/build.py", "_publish_pinned", "read_bytes"): (
        1,
        "verifies private staged files",
    ),
    ("site/build.py", "_publish_pinned", "unlink"): (
        5,
        "removes checked sibling owner markers after cleanup or publication",
    ),
    ("cli.py", "_write_inventory", "write_text"): (
        1,
        "report output, not an instance file",
    ),
    ("cli.py", "_build", "write_text"): (1, "manifest output, not an instance file"),
    ("cli.py", "_check_gated_record", "read_text"): (1, "own state record"),
    ("cli.py", "_update_gated_record", "write_text"): (1, "own state record"),
    ("cli.py", "_update_gated_record", "unlink"): (1, "own state record"),
    ("preview.py", "_serve", "read_bytes"): (2, "packaged assets or the built output"),
    # Multi-hop helpers, found by the fixed-point scan (#1033).
    ("cli.py", "_build", "reach_around.config.imported_history.load_imported"): (
        1,
        "calls load_imported, reviewed in its own entry",
    ),
    ("cli.py", "_build", "reach_around.counts.youtube_feed.feed_youtube"): (
        1,
        "calls feed_youtube, reviewed in its own entry",
    ),
    ("cli.py", "_build", "reach_around.counts.kit_collected.feed_collected"): (
        1,
        "calls feed_collected, reviewed in its own entry (read_history, confined)",
    ),
    ("cli.py", "_build", "reach_around.config.numbers.load_numbers"): (
        1,
        "calls load_numbers, reviewed in its own entry",
    ),
    ("cli.py", "_build", "reach_around.site.build.build_site"): (
        1,
        "calls build_site, reviewed in its own entry",
    ),
    ("cli.py", "_main", "reach_around.edit_cli.run"): (
        1,
        "calls edit_cli.run, reviewed in its own entry",
    ),
    ("preview.py", "_rebuild", "reach_around.site.build.build_site"): (
        1,
        "calls build_site, reviewed in its own entry",
    ),
    ("site/build.py", "build_site", "reach_around.site.kit.stage_gated"): (
        1,
        "calls stage_gated, reviewed in its own entry",
    ),
    ("preview.py", "close", "shutil.rmtree"): (1, "own temporary directory"),
    ("preview.py", "_rebuild", "shutil.rmtree"): (2, "own temporary directory"),
    ("preview.py", "__init__", "shutil.rmtree"): (1, "own temporary directory"),
    # editor/server.py imports the instance code, so it is in scope (#1002).
    ("editor/server.py", "read_config_bytes", "os.open"): (
        1,
        "O_NOFOLLOW read of the config file, after open_config_dir's walk",
    ),
    ("editor/server.py", "read_config_bytes", "reach_around.editing.open_config_dir"): (
        1,
        "the verified config-folder walk that the read above depends on",
    ),
    ("editor/server.py", "check_private_build_dir", "os.open"): (
        1,
        "directory stat of the private build folder; no file content is read",
    ),
    ("editor/server.py", "_open_site_file", "os.open"): (
        2,
        "descriptor walk of the built site under the private build root",
    ),
    ("editor/server.py", "start", "read_bytes"): (1, "packaged editor assets"),
    # Every other module under src (#1033).
    # commands/analytics_archive.py
    (
        "commands/analytics_archive.py",
        "run_analytics_archive",
        "reach_around.funnel.archive.write_records",
    ): (
        1,
        ("calls write_records, reviewed in its own entry"),
    ),
    (
        "commands/analytics_archive.py",
        "run_analytics_archive",
        "reach_around.funnel.export.load_exports",
    ): (
        1,
        ("reads through export._read_file, reviewed in its own entry"),
    ),
    # commands/check.py
    (
        "commands/check.py",
        "_number_findings",
        "reach_around.config.numbers.load_numbers",
    ): (
        1,
        ("calls load_numbers, reviewed in its own entry"),
    ),
    # commands/counts.py
    ("commands/counts.py", "_cycle", "reach_around.config.numbers.load_numbers"): (
        1,
        ("calls load_numbers, reviewed in its own entry"),
    ),
    (
        "commands/counts.py",
        "_cycle",
        "reach_around.counts.fediverse_commit.discard_unit",
    ): (
        1,
        ("calls discard_unit, reviewed in its own entry"),
    ),
    (
        "commands/counts.py",
        "_cycle",
        "reach_around.counts.fediverse_commit.mark_landed",
    ): (
        1,
        ("calls mark_landed, reviewed in its own entry"),
    ),
    (
        "commands/counts.py",
        "_cycle",
        "reach_around.counts.fediverse_commit.status_committed",
    ): (
        1,
        ("calls status_committed, reviewed in its own entry"),
    ),
    (
        "commands/counts.py",
        "_cycle",
        "reach_around.counts.fediverse_commit.write_unit",
    ): (
        1,
        ("calls write_unit, reviewed in its own entry"),
    ),
    (
        "commands/counts.py",
        "_cycle",
        "reach_around.counts.fediverse_store.load_snapshots",
    ): (
        2,
        ("calls load_snapshots, reviewed in its own entry"),
    ),
    ("commands/counts.py", "_cycle", "reach_around.counts.files.write_atomic"): (
        4,
        ("calls write_atomic, reviewed in its own entry"),
    ),
    ("commands/counts.py", "_cycle", "reach_around.counts.refresh.load_status"): (
        1,
        ("calls load_status, reviewed in its own entry"),
    ),
    (
        "commands/counts.py",
        "_cycle",
        "reach_around.counts.refresh.load_status_history",
    ): (
        1,
        ("calls load_status_history, reviewed in its own entry"),
    ),
    (
        "commands/counts.py",
        "_cycle",
        "reach_around.counts.token_health.load_health_history",
    ): (
        1,
        ("calls load_health_history, reviewed in its own entry"),
    ),
    ("commands/counts.py", "_cycle", "unlink"): (
        1,
        ("removes its own staged file at the end of a cycle"),
    ),
    (
        "commands/counts.py",
        "_pending_live",
        "reach_around.counts.fediverse_commit.unit_pending",
    ): (
        1,
        ("calls unit_pending, reviewed in its own entry"),
    ),
    ("commands/counts.py", "_pending_live", "reach_around.counts.pending.read_note"): (
        1,
        ("calls read_note, reviewed in its own entry"),
    ),
    (
        "commands/counts.py",
        "_recover",
        "reach_around.counts.fediverse_commit.abandon_unit",
    ): (
        1,
        ("calls abandon_unit, reviewed in its own entry"),
    ),
    (
        "commands/counts.py",
        "_recover",
        "reach_around.counts.fediverse_commit.remove_stale",
    ): (
        1,
        ("calls remove_stale, reviewed in its own entry"),
    ),
    (
        "commands/counts.py",
        "_recover",
        "reach_around.counts.fediverse_commit.status_committed",
    ): (
        1,
        ("calls status_committed, reviewed in its own entry"),
    ),
    ("commands/counts.py", "_recover", "reach_around.counts.files.write_atomic"): (
        1,
        ("calls write_atomic, reviewed in its own entry"),
    ),
    ("commands/counts.py", "_recover", "reach_around.counts.refresh.load_status"): (
        1,
        ("calls load_status, reviewed in its own entry"),
    ),
    (
        "commands/counts.py",
        "_recover",
        "reach_around.counts.refresh.load_status_history",
    ): (
        1,
        ("calls load_status_history, reviewed in its own entry"),
    ),
    (
        "commands/counts.py",
        "_retention_checks",
        "reach_around.counts.history.read_history",
    ): (
        1,
        ("calls read_history, reviewed in its own entry"),
    ),
    (
        "commands/counts.py",
        "_retention_notice",
        "reach_around.counts.history.read_history",
    ): (
        1,
        ("calls read_history, reviewed in its own entry"),
    ),
    (
        "counts/kit_collected.py",
        "feed_collected",
        "reach_around.counts.history.read_history",
    ): (
        1,
        (
            "reads numbers.history_file through read_history (no-follow, size cap, "
            "shared lock); the path is confined by history_path and refused inside "
            "the published folder (#1257)"
        ),
    ),
    ("commands/counts.py", "_same_day", "reach_around.counts.history.read_history"): (
        1,
        ("calls read_history, reviewed in its own entry"),
    ),
    (
        "commands/counts.py",
        "_settle_history",
        "reach_around.counts.pending.clear_pending",
    ): (
        1,
        ("calls clear_pending, reviewed in its own entry"),
    ),
    (
        "commands/counts.py",
        "_stage_history",
        "reach_around.counts.history.read_history",
    ): (
        1,
        ("calls read_history, reviewed in its own entry"),
    ),
    (
        "commands/counts.py",
        "_stage_history",
        "reach_around.counts.pending.mark_pending",
    ): (
        1,
        ("calls mark_pending, reviewed in its own entry"),
    ),
    ("commands/counts.py", "_stage_history", "reach_around.counts.pending.read_note"): (
        1,
        ("calls read_note, reviewed in its own entry"),
    ),
    ("commands/counts.py", "_stage_manifest", "os.open"): (
        2,
        (
            "redaction manifest: O_NOFOLLOW folder and O_EXCL file, through a "
            "held directory"
        ),
    ),
    (
        "commands/counts.py",
        "_stage_manifest",
        "reach_around.counts.history._open_parent",
    ): (
        1,
        ("calls _open_parent, reviewed in its own entry"),
    ),
    ("commands/counts.py", "_stage_manifest", "unlink"): (
        1,
        ("removes its own temp manifest on failure"),
    ),
    (
        "commands/counts.py",
        "_unit_state",
        "reach_around.counts.fediverse_store.load_snapshots",
    ): (
        1,
        ("calls load_snapshots, reviewed in its own entry"),
    ),
    ("commands/counts.py", "_unit_state", "reach_around.counts.history.read_history"): (
        1,
        ("calls read_history, reviewed in its own entry"),
    ),
    (
        "commands/counts.py",
        "_withdraw",
        "reach_around.counts.pending.withdraw_pending",
    ): (
        1,
        ("calls withdraw_pending, reviewed in its own entry"),
    ),
    (
        "commands/counts.py",
        "_writer_scope",
        "reach_around.counts.secret_sink.scope_lock",
    ): (
        1,
        ("calls scope_lock, reviewed in its own entry"),
    ),
    ("commands/counts.py", "discard", "unlink"): (
        1,
        ("removes its own staged manifest"),
    ),
    ("commands/counts.py", "install", "unlink"): (
        1,
        ("removes its own staged manifest"),
    ),
    ("commands/counts.py", "run_beacons_import", "reach_around.config.loader._read"): (
        1,
        ("reads through config.loader._read: O_NOFOLLOW, regular file only, size cap"),
    ),
    (
        "commands/counts.py",
        "run_beacons_import",
        "reach_around.counts.files.write_atomic",
    ): (
        1,
        ("calls write_atomic, reviewed in its own entry"),
    ),
    ("commands/counts.py", "run_egress_check", "reach_around.config.loader._read"): (
        1,
        ("reads through config.loader._read: O_NOFOLLOW, regular file only, size cap"),
    ),
    (
        "commands/counts.py",
        "run_export_imported",
        "reach_around.counts.files.write_new_atomic",
    ): (
        1,
        ("calls write_new_atomic, reviewed in its own entry"),
    ),
    (
        "commands/counts.py",
        "run_export_imported",
        "reach_around.counts.history.read_history",
    ): (
        1,
        ("calls read_history, reviewed in its own entry"),
    ),
    (
        "commands/counts.py",
        "run_history_add",
        "reach_around.counts.history.read_history",
    ): (
        1,
        ("calls read_history, reviewed in its own entry"),
    ),
    (
        "commands/counts.py",
        "run_history_compare",
        "reach_around.counts.history_compare.read_regular",
    ): (
        5,
        ("calls read_regular, reviewed in its own entry"),
    ),
    (
        "commands/counts.py",
        "run_history_redact",
        "reach_around.counts.history.read_history",
    ): (
        1,
        ("calls read_history, reviewed in its own entry"),
    ),
    (
        "commands/counts.py",
        "run_history_redact",
        "reach_around.counts.history.remove_stale_redaction_temps",
    ): (
        1,
        ("calls remove_stale_redaction_temps, reviewed in its own entry"),
    ),
    (
        "commands/counts.py",
        "run_history_verify",
        "reach_around.counts.history.read_history",
    ): (
        1,
        ("calls read_history, reviewed in its own entry"),
    ),
    ("commands/counts.py", "run_import", "reach_around.config.loader._read"): (
        1,
        ("reads through config.loader._read: O_NOFOLLOW, regular file only, size cap"),
    ),
    ("commands/counts.py", "run_import", "reach_around.config.numbers.load_numbers"): (
        1,
        ("calls load_numbers, reviewed in its own entry"),
    ),
    ("commands/counts.py", "run_import", "reach_around.counts.files.write_atomic"): (
        1,
        ("calls write_atomic, reviewed in its own entry"),
    ),
    ("commands/counts.py", "run_stale", "reach_around.config.numbers.load_numbers"): (
        1,
        ("calls load_numbers, reviewed in its own entry"),
    ),
    (
        "commands/counts.py",
        "run_tokens",
        "reach_around.counts.refresh.load_status_strict",
    ): (
        1,
        ("calls load_status_strict, reviewed in its own entry"),
    ),
    (
        "commands/counts.py",
        "run_tokens",
        "reach_around.counts.token_health.load_health_history",
    ): (
        1,
        ("calls load_health_history, reviewed in its own entry"),
    ),
    # commands/grafana_export.py
    (
        "commands/grafana_export.py",
        "run_grafana_export",
        "reach_around.funnel.export.load_exports",
    ): (
        1,
        ("reads through export._read_file, reviewed in its own entry"),
    ),
    (
        "commands/grafana_export.py",
        "run_grafana_export",
        "reach_around.funnel.grafana.write_store",
    ): (
        1,
        ("calls write_store, reviewed in its own entry"),
    ),
    (
        "commands/grafana_export.py",
        "run_grafana_export",
        "reach_around.counts.history.read_history",
    ): (
        1,
        (
            "reads the owner-named history file read-only through read_history, "
            "which opens it with O_NOFOLLOW, takes a shared lock and bounds the size"
        ),
    ),
    # commands/kit.py
    (
        "commands/kit.py",
        "_imported",
        "reach_around.config.imported_history.load_imported",
    ): (
        1,
        ("calls load_imported, reviewed in its own entry"),
    ),
    ("commands/kit.py", "_config", "reach_around.counts.youtube_feed.feed_youtube"): (
        1,
        "calls feed_youtube, reviewed in its own entry",
    ),
    (
        "commands/kit.py",
        "_config",
        "reach_around.counts.kit_collected.feed_collected",
    ): (
        1,
        "calls feed_collected, reviewed in its own entry (read_history, confined)",
    ),
    ("commands/kit.py", "_numbers", "reach_around.config.numbers.load_numbers"): (
        1,
        ("calls load_numbers, reviewed in its own entry"),
    ),
    ("commands/kit.py", "_run_public", "reach_around.kit.pdf.chromium_renderer"): (
        1,
        ("creates the renderer, whose browser lookup is reviewed in its own entry"),
    ),
    (
        "commands/kit.py",
        "_run_private_measures",
        "reach_around.kit.measures_file.build_measures_file",
    ): (
        1,
        ("calls build_measures_file, reviewed in its own entry"),
    ),
    # commands/kit_measure.py
    (
        "commands/kit_measure.py",
        "_run_add",
        "reach_around.config.handkept.write_entries",
    ): (
        1,
        ("calls write_entries, reviewed in its own entry"),
    ),
    (
        "commands/kit_measure.py",
        "_run_import_youtube",
        "reach_around.config.handkept.write_entries",
    ): (
        1,
        ("calls write_entries, reviewed in its own entry"),
    ),
    (
        "commands/kit_measure.py",
        "_run_import_youtube",
        "reach_around.config.youtube_export.import_youtube",
    ): (
        1,
        ("calls import_youtube, reviewed in its own entry"),
    ),
    ("commands/deals.py", "_run", "reach_around.kit.output.write_private"): (
        1,
        "writes the hand-off export through the owner-only output helper",
    ),
    # commands/leads.py
    ("commands/leads.py", "_address_from_file", "reach_around.config.loader._read"): (
        1,
        ("reads through config.loader._read: O_NOFOLLOW, regular file only, size cap"),
    ),
    (
        "commands/leads.py",
        "_check_install_record",
        "reach_around.config.loader._read",
    ): (
        1,
        ("reads through config.loader._read: O_NOFOLLOW, regular file only, size cap"),
    ),
    ("commands/leads.py", "_dependency_names", "reach_around.config.loader._read"): (
        1,
        ("reads through config.loader._read: O_NOFOLLOW, regular file only, size cap"),
    ),
    ("commands/leads.py", "_load_blocks", "reach_around.config.loader._read"): (
        1,
        ("reads through config.loader._read: O_NOFOLLOW, regular file only, size cap"),
    ),
    ("commands/leads.py", "_pinned_entry", "reach_around.config.loader._read"): (
        1,
        ("reads through config.loader._read: O_NOFOLLOW, regular file only, size cap"),
    ),
    ("commands/leads.py", "_read_nsswitch", "open"): (
        1,
        (
            "reads the system name-service switch file, capped at 64 KiB, never "
            "user input"
        ),
    ),
    ("commands/leads.py", "_remove", "unlink"): (
        1,
        ("removes the SQL file this command just created, on a failed write"),
    ),
    ("commands/leads.py", "_write_private", "os.open"): (
        1,
        ("O_EXCL | O_NOFOLLOW create, mode 0600, of the SQL file the owner names"),
    ),
    # commands/rates.py
    ("commands/rates.py", "_read_card", "os.open"): (
        1,
        "nonblocking O_NOFOLLOW open of the owner-specified card, checked by "
        "fstat for a regular file and bounded to 1 MiB",
    ),
    # commands/report.py
    (
        "commands/report.py",
        "run_ledger_init",
        "reach_around.funnel.ledger.init_ledger",
    ): (
        1,
        ("calls init_ledger, reviewed in its own entry"),
    ),
    ("commands/report.py", "run_report", "reach_around.counts.history.read_history"): (
        1,
        ("calls read_history, reviewed in its own entry"),
    ),
    ("commands/report.py", "run_report", "reach_around.funnel.csvout.write_csv_dir"): (
        1,
        ("calls write_csv_dir, reviewed in its own entry"),
    ),
    ("commands/report.py", "run_report", "reach_around.funnel.export.load_exports"): (
        1,
        ("reads through export._read_file, reviewed in its own entry"),
    ),
    ("commands/report.py", "write_html", "os.open"): (
        1,
        ("O_EXCL | O_NOFOLLOW create, mode 0600, of the report temp file"),
    ),
    ("commands/report.py", "write_html", "unlink"): (
        1,
        ("removes its own temp file on a failed write"),
    ),
    # config/blocks.py
    ("config/blocks.py", "_urls_on_own_hosts", "getattr"): (
        1,
        ("attribute lookup by field name on a model or args object, not a file call"),
    ),
    # config/channels.py
    ("config/channels.py", "channel_measures", "getattr"): (
        1,
        ("attribute lookup by field name on a model or args object, not a file call"),
    ),
    ("config/channels.py", "model_post_init", "getattr"): (
        2,
        ("attribute lookup by field name on a model or args object, not a file call"),
    ),
    # config/fediverse.py
    ("config/fediverse.py", "fediverse_measures", "getattr"): (
        1,
        ("attribute lookup by field name on a model or args object, not a file call"),
    ),
    # config/handkept.py
    ("config/handkept.py", "read_regular", "os.open"): (
        1,
        ("O_NOFOLLOW read of the hand-kept file, regular file only"),
    ),
    ("config/handkept.py", "write_entries", "unlink"): (
        1,
        ("removes its own temp file"),
    ),
    # config/imported_history.py
    (
        "config/imported_history.py",
        "load_imported",
        "reach_around.config.loader._read",
    ): (
        1,
        ("reads through config.loader._read: O_NOFOLLOW, regular file only, size cap"),
    ),
    # config/kit.py
    ("config/kit.py", "_chart_rules", "getattr"): (
        1,
        ("attribute lookup by field name on a model or args object, not a file call"),
    ),
    ("config/kit.py", "_project", "getattr"): (
        1,
        ("attribute lookup by field name on a model or args object, not a file call"),
    ),
    ("config/kit.py", "_project", "reach_around.config.measures.compile_measures"): (
        1,
        ("calls compile_measures, which only does getattr field lookups, no file call"),
    ),
    ("config/kit.py", "has_gated_content", "getattr"): (
        1,
        ("attribute lookup by field name on a model or args object, not a file call"),
    ),
    ("config/kit.py", "pdf_excluded_values", "getattr"): (
        1,
        ("attribute lookup by field name on a model or args object, not a file call"),
    ),
    # config/loader.py
    ("config/loader.py", "_read", "os.open"): (
        1,
        ("the shared read: O_NOFOLLOW, regular file only, size cap"),
    ),
    # config/measures.py
    (
        "config/measures.py",
        "compile_measures",
        "reach_around.config.channels.channel_measures",
    ): (
        1,
        ("calls channel_measures, which only does getattr field lookups, no file call"),
    ),
    (
        "config/measures.py",
        "compile_measures",
        "reach_around.config.fediverse.fediverse_measures",
    ): (
        1,
        (
            "calls fediverse_measures, which only does getattr field lookups, no "
            "file call"
        ),
    ),
    ("config/measures.py", "live_measures", "getattr"): (
        1,
        ("attribute lookup by field name on a model or args object, not a file call"),
    ),
    # config/numbers.py
    ("config/numbers.py", "load_numbers", "reach_around.config.loader._read"): (
        1,
        ("reads through config.loader._read: O_NOFOLLOW, regular file only, size cap"),
    ),
    # config/sanitized.py
    ("config/sanitized.py", "_is_guarded", "getattr"): (
        1,
        ("attribute lookup by field name on a model or args object, not a file call"),
    ),
    # config/youtube_export.py
    (
        "config/youtube_export.py",
        "import_youtube",
        "reach_around.config.handkept.read_regular",
    ): (
        1,
        ("calls read_regular, reviewed in its own entry"),
    ),
    # counts/fediverse_commit.py
    ("counts/fediverse_commit.py", "abandon_unit", "unlink"): (
        1,
        (
            "fediverse commit unit: removes a file this module created (temp, "
            "lock or state)"
        ),
    ),
    ("counts/fediverse_commit.py", "discard_unit", "unlink"): (
        1,
        (
            "fediverse commit unit: removes a file this module created (temp, "
            "lock or state)"
        ),
    ),
    ("counts/fediverse_commit.py", "file_digest", "os.open"): (
        1,
        (
            "streams a sha256 of a unit file; regular file and size limit "
            "checked, read only"
        ),
    ),
    (
        "counts/fediverse_commit.py",
        "mark_landed",
        "reach_around.counts.files.write_atomic",
    ): (
        1,
        ("calls write_atomic, reviewed in its own entry"),
    ),
    ("counts/fediverse_commit.py", "read_unit", "reach_around.config.loader._read"): (
        1,
        ("reads through config.loader._read: O_NOFOLLOW, regular file only, size cap"),
    ),
    ("counts/fediverse_commit.py", "remove_stale", "unlink"): (
        1,
        (
            "fediverse commit unit: removes a file this module created (temp, "
            "lock or state)"
        ),
    ),
    (
        "counts/fediverse_commit.py",
        "status_committed",
        "reach_around.config.loader._read",
    ): (
        1,
        ("reads through config.loader._read: O_NOFOLLOW, regular file only, size cap"),
    ),
    ("counts/fediverse_commit.py", "unit_pending", "unlink"): (
        1,
        (
            "fediverse commit unit: removes a file this module created (temp, "
            "lock or state)"
        ),
    ),
    (
        "counts/fediverse_commit.py",
        "write_unit",
        "reach_around.counts.files.write_atomic",
    ): (
        1,
        ("calls write_atomic, reviewed in its own entry"),
    ),
    # counts/fediverse_store.py
    (
        "counts/fediverse_store.py",
        "load_snapshots",
        "reach_around.config.loader._read",
    ): (
        1,
        ("reads through config.loader._read: O_NOFOLLOW, regular file only, size cap"),
    ),
    # counts/files.py
    ("counts/files.py", "__enter__", "os.open"): (
        2,
        (
            "counts output files: descriptor open of its own state, temp or "
            "directory, read or write"
        ),
    ),
    ("counts/files.py", "commit", "os.open"): (
        1,
        (
            "counts output files: descriptor open of its own state, temp or "
            "directory, read or write"
        ),
    ),
    ("counts/files.py", "discard", "unlink"): (
        1,
        (
            "counts output files: removes a file this module created (temp, lock "
            "or state)"
        ),
    ),
    ("counts/files.py", "write_atomic", "os.open"): (
        2,
        (
            "counts output files: descriptor open of its own state, temp or "
            "directory, read or write"
        ),
    ),
    ("counts/files.py", "write_atomic", "unlink"): (
        1,
        (
            "counts output files: removes a file this module created (temp, lock "
            "or state)"
        ),
    ),
    ("counts/files.py", "write_new_atomic", "os.open"): (
        2,
        (
            "counts output files: descriptor open of its own state, temp or "
            "directory, read or write"
        ),
    ),
    ("counts/files.py", "write_new_atomic", "unlink"): (
        1,
        (
            "counts output files: removes a file this module created (temp, lock "
            "or state)"
        ),
    ),
    # counts/history.py
    ("counts/history.py", "_append_locked", "os.open"): (
        2,
        (
            "social history file: descriptor open of its own state, temp or "
            "directory, read or write"
        ),
    ),
    ("counts/history.py", "_confirm_installed", "os.open"): (
        1,
        (
            "social history file: descriptor open of its own state, temp or "
            "directory, read or write"
        ),
    ),
    ("counts/history.py", "_hold_existing", "os.open"): (
        1,
        (
            "social history file: descriptor open of its own state, temp or "
            "directory, read or write"
        ),
    ),
    ("counts/history.py", "_install", "unlink"): (
        1,
        (
            "social history file: removes a file this module created (temp, lock "
            "or state)"
        ),
    ),
    ("counts/history.py", "_open_own_regular", "os.open"): (
        1,
        (
            "social history file: descriptor open of its own state, temp or "
            "directory, read or write"
        ),
    ),
    ("counts/history.py", "_open_parent", "os.open"): (
        3,
        (
            "social history file: descriptor open of its own state, temp or "
            "directory, read or write"
        ),
    ),
    ("counts/history.py", "_open_sidecar", "os.open"): (
        1,
        (
            "social history file: descriptor open of its own state, temp or "
            "directory, read or write"
        ),
    ),
    ("counts/history.py", "_redact", "os.open"): (
        1,
        (
            "social history file: descriptor open of its own state, temp or "
            "directory, read or write"
        ),
    ),
    ("counts/history.py", "_remove_created", "unlink"): (
        1,
        (
            "social history file: removes a file this module created (temp, lock "
            "or state)"
        ),
    ),
    ("counts/history.py", "_replace_file", "os.open"): (
        1,
        (
            "social history file: descriptor open of its own state, temp or "
            "directory, read or write"
        ),
    ),
    ("counts/history.py", "_unlink_quietly", "unlink"): (
        1,
        (
            "social history file: removes a file this module created (temp, lock "
            "or state)"
        ),
    ),
    ("counts/history.py", "_write_marker", "os.open"): (
        1,
        (
            "social history file: descriptor open of its own state, temp or "
            "directory, read or write"
        ),
    ),
    ("counts/history.py", "read_history", "os.open"): (
        1,
        (
            "social history file: descriptor open of its own state, temp or "
            "directory, read or write"
        ),
    ),
    ("counts/history.py", "remove_stale_redaction_temps", "unlink"): (
        1,
        (
            "social history file: removes a file this module created (temp, lock "
            "or state)"
        ),
    ),
    ("counts/history.py", "validate", "getattr"): (
        1,
        ("attribute lookup by field name on a model or args object, not a file call"),
    ),
    ("counts/history.py", "validate_tombstone", "getattr"): (
        1,
        ("attribute lookup by field name on a model or args object, not a file call"),
    ),
    ("counts/history.py", "_open_within", "os.open"): (
        2,
        (
            "opens the confined folder once, then each folder below it with "
            "O_NOFOLLOW relative to the one before (read bound to a folder, #1258)"
        ),
    ),
    # counts/history_compare.py
    ("counts/history_compare.py", "read_regular", "os.open"): (
        1,
        ("O_NOFOLLOW read of a history file, regular file only"),
    ),
    # counts/youtube_feed.py
    (
        "counts/youtube_feed.py",
        "feed_youtube",
        "reach_around.counts.history.read_history",
    ): (
        1,
        (
            "reads the history only when kit.youtube_stats is on, bound to the "
            "config folder with within= and then reduced to public-tagged YouTube "
            "records by select (#1258)"
        ),
    ),
    # counts/pending.py
    ("counts/pending.py", "_numbers_state", "os.open"): (
        1,
        (
            "pending note: descriptor open of its own state, temp or directory, "
            "read or write"
        ),
    ),
    (
        "counts/pending.py",
        "_replace_taken",
        "reach_around.counts.files.write_atomic",
    ): (
        1,
        ("calls write_atomic, reviewed in its own entry"),
    ),
    ("counts/pending.py", "_replace_taken", "unlink"): (
        4,
        ("pending note: removes a file this module created (temp, lock or state)"),
    ),
    ("counts/pending.py", "_take", "unlink"): (
        1,
        ("pending note: removes a file this module created (temp, lock or state)"),
    ),
    ("counts/pending.py", "clear_pending", "unlink"): (
        1,
        ("pending note: removes a file this module created (temp, lock or state)"),
    ),
    ("counts/pending.py", "mark_pending", "reach_around.counts.files.write_atomic"): (
        1,
        ("calls write_atomic, reviewed in its own entry"),
    ),
    ("counts/pending.py", "read_note", "os.open"): (
        1,
        (
            "pending note: descriptor open of its own state, temp or directory, "
            "read or write"
        ),
    ),
    ("counts/pending.py", "withdraw_pending", "unlink"): (
        1,
        ("pending note: removes a file this module created (temp, lock or state)"),
    ),
    # counts/refresh.py
    ("counts/refresh.py", "load_status", "reach_around.config.loader._read"): (
        1,
        ("reads through config.loader._read: O_NOFOLLOW, regular file only, size cap"),
    ),
    ("counts/refresh.py", "load_status_history", "reach_around.config.loader._read"): (
        1,
        ("reads through config.loader._read: O_NOFOLLOW, regular file only, size cap"),
    ),
    ("counts/refresh.py", "load_status_strict", "reach_around.config.loader._read"): (
        1,
        ("reads through config.loader._read: O_NOFOLLOW, regular file only, size cap"),
    ),
    # counts/token_health.py
    (
        "counts/token_health.py",
        "load_health_history",
        "reach_around.config.loader._read",
    ): (
        1,
        ("reads through config.loader._read: O_NOFOLLOW, regular file only, size cap"),
    ),
    # counts/secret_sink.py
    ("counts/secret_sink.py", "_open_state_dir", "os.open"): (
        1,
        (
            "secret sink state folder: descriptor open of its own state, temp or "
            "directory, read or write"
        ),
    ),
    ("counts/secret_sink.py", "scope_lock", "os.open"): (
        1,
        (
            "secret sink state folder: descriptor open of its own state, temp or "
            "directory, read or write"
        ),
    ),
    # edit_cli.py
    ("edit_cli.py", "_add_link_args", "getattr"): (
        1,
        ("attribute lookup by field name on a model or args object, not a file call"),
    ),
    ("edit_cli.py", "_write_schema", "unlink"): (
        1,
        ("removes its own schema output on failure"),
    ),
    ("edit_cli.py", "run", "reach_around.editing.apply"): (
        1,
        ("calls apply, reviewed in its own entry"),
    ),
    # editing.py
    ("editing.py", "_check_candidate", "unlink"): (
        1,
        ("config editing: removes a file this module created (temp, lock or state)"),
    ),
    ("editing.py", "_copy_aside", "os.open"): (
        2,
        (
            "config editing: descriptor open of its own state, temp or directory, "
            "read or write"
        ),
    ),
    ("editing.py", "_fsync_dir", "os.open"): (
        1,
        (
            "config editing: descriptor open of its own state, temp or directory, "
            "read or write"
        ),
    ),
    ("editing.py", "_fsync_dirfd", "os.open"): (
        1,
        (
            "config editing: descriptor open of its own state, temp or directory, "
            "read or write"
        ),
    ),
    ("editing.py", "_load_private", "write_bytes"): (
        1,
        ("writes the candidate to its own staging file"),
    ),
    ("editing.py", "_open_dir", "os.open"): (
        1,
        (
            "config editing: descriptor open of its own state, temp or directory, "
            "read or write"
        ),
    ),
    ("editing.py", "_open_locked", "os.open"): (
        1,
        (
            "config editing: descriptor open of its own state, temp or directory, "
            "read or write"
        ),
    ),
    ("editing.py", "_pin", "os.open"): (
        1,
        (
            "config editing: descriptor open of its own state, temp or directory, "
            "read or write"
        ),
    ),
    ("editing.py", "_stage", "os.open"): (
        1,
        (
            "config editing: descriptor open of its own state, temp or directory, "
            "read or write"
        ),
    ),
    ("editing.py", "_unlink", "unlink"): (
        1,
        ("config editing: removes a file this module created (temp, lock or state)"),
    ),
    ("editing.py", "_verify_unchanged", "os.open"): (
        1,
        (
            "config editing: descriptor open of its own state, temp or directory, "
            "read or write"
        ),
    ),
    ("editing.py", "apply", "shutil.rmtree"): (
        1,
        ("removes its own staging folder"),
    ),
    ("editing.py", "open_config_dir", "os.open"): (
        1,
        (
            "config editing: descriptor open of its own state, temp or directory, "
            "read or write"
        ),
    ),
    # editor/service.py
    ("editor/service.py", "_apply", "reach_around.editing.apply"): (
        1,
        ("calls apply, reviewed in its own entry"),
    ),
    ("editor/service.py", "_history", "reach_around.editing.open_config_dir"): (
        1,
        ("calls open_config_dir, reviewed in its own entry"),
    ),
    ("editor/service.py", "_mtime", "reach_around.editing.open_config_dir"): (
        1,
        ("calls open_config_dir, reviewed in its own entry"),
    ),
    ("editor/service.py", "_parse", "shutil.rmtree"): (
        1,
        ("removes its own scratch copy of the config"),
    ),
    ("editor/service.py", "_parse", "unlink"): (
        1,
        ("removes its own scratch file"),
    ),
    ("editor/service.py", "write", "reach_around.editing.apply"): (
        2,
        ("calls apply, reviewed in its own entry"),
    ),
    # editor_history.py
    ("editor_history.py", "_lock", "os.open"): (
        1,
        (
            "editor history folder: descriptor open of its own state, temp or "
            "directory, read or write"
        ),
    ),
    ("editor_history.py", "_open_dir", "os.open"): (
        2,
        (
            "editor history folder: descriptor open of its own state, temp or "
            "directory, read or write"
        ),
    ),
    ("editor_history.py", "_read_limited", "os.open"): (
        1,
        (
            "editor history folder: descriptor open of its own state, temp or "
            "directory, read or write"
        ),
    ),
    ("editor_history.py", "_unlink", "unlink"): (
        1,
        (
            "editor history folder: removes a file this module created (temp, "
            "lock or state)"
        ),
    ),
    ("editor_history.py", "_write_atomic", "os.open"): (
        1,
        (
            "editor history folder: descriptor open of its own state, temp or "
            "directory, read or write"
        ),
    ),
    ("editor_history.py", "_write_atomic", "unlink"): (
        1,
        (
            "editor history folder: removes a file this module created (temp, "
            "lock or state)"
        ),
    ),
    ("editor_history.py", "ensure_gitignore", "os.open"): (
        3,
        (
            "editor history folder: descriptor open of its own state, temp or "
            "directory, read or write"
        ),
    ),
    # funnel/archive.py
    ("funnel/archive.py", "_create", "os.open"): (
        1,
        (
            "funnel archive: descriptor open of its own state, temp or directory, "
            "read or write"
        ),
    ),
    ("funnel/archive.py", "_create", "unlink"): (
        1,
        ("funnel archive: removes a file this module created (temp, lock or state)"),
    ),
    ("funnel/archive.py", "_open_dir", "os.open"): (
        1,
        (
            "funnel archive: descriptor open of its own state, temp or directory, "
            "read or write"
        ),
    ),
    ("funnel/archive.py", "_read_file", "os.open"): (
        1,
        (
            "funnel archive: descriptor open of its own state, temp or directory, "
            "read or write"
        ),
    ),
    ("funnel/archive.py", "write_records", "unlink"): (
        1,
        ("funnel archive: removes a file this module created (temp, lock or state)"),
    ),
    # funnel/blog_adapter.py
    (
        "funnel/blog_adapter.py",
        "load_blog_export",
        "reach_around.config.loader._read",
    ): (
        1,
        ("reads through config.loader._read: O_NOFOLLOW, regular file only, size cap"),
    ),
    # funnel/csvout.py
    ("funnel/csvout.py", "_open_dir", "os.open"): (
        3,
        (
            "funnel CSV output: descriptor open of its own state, temp or "
            "directory, read or write"
        ),
    ),
    ("funnel/csvout.py", "write_csv_dir", "os.open"): (
        1,
        (
            "funnel CSV output: descriptor open of its own state, temp or "
            "directory, read or write"
        ),
    ),
    # funnel/export.py
    ("funnel/export.py", "_read_file", "reach_around.config.loader._read"): (
        1,
        ("reads through config.loader._read: O_NOFOLLOW, regular file only, size cap"),
    ),
    ("funnel/export.py", "load_exports", "getattr"): (
        1,
        ("attribute lookup by field name on a model or args object, not a file call"),
    ),
    # funnel/grafana.py
    ("funnel/grafana.py", "_check_target", "os.open"): (
        1,
        (
            "Grafana store: descriptor open of its own state, temp or directory, "
            "read or write"
        ),
    ),
    ("funnel/grafana.py", "_open_parent", "os.open"): (
        1,
        (
            "Grafana store: descriptor open of its own state, temp or directory, "
            "read or write"
        ),
    ),
    ("funnel/grafana.py", "write_store", "os.open"): (
        1,
        (
            "Grafana store: descriptor open of its own state, temp or directory, "
            "read or write"
        ),
    ),
    ("funnel/grafana.py", "write_store", "unlink"): (
        1,
        ("Grafana store: removes a file this module created (temp, lock or state)"),
    ),
    # funnel/ledger.py
    ("funnel/ledger.py", "_open_ledger", "os.open"): (
        1,
        (
            "funnel ledger: descriptor open of its own state, temp or directory, "
            "read or write"
        ),
    ),
    ("funnel/ledger.py", "_open_ledger", "reach_around.counts.history._open_parent"): (
        1,
        ("calls _open_parent, reviewed in its own entry"),
    ),
    ("funnel/ledger.py", "_read_head", "os.open"): (
        1,
        (
            "funnel ledger: descriptor open of its own state, temp or directory, "
            "read or write"
        ),
    ),
    ("funnel/ledger.py", "_write_head", "os.open"): (
        1,
        (
            "funnel ledger: descriptor open of its own state, temp or directory, "
            "read or write"
        ),
    ),
    ("funnel/ledger.py", "init_ledger", "os.open"): (
        1,
        (
            "funnel ledger: descriptor open of its own state, temp or directory, "
            "read or write"
        ),
    ),
    ("funnel/ledger.py", "init_ledger", "reach_around.counts.history._open_parent"): (
        1,
        ("calls _open_parent, reviewed in its own entry"),
    ),
    # kit/binding.py
    ("kit/binding.py", "_walk_parents", "os.open"): (
        2,
        ("O_NOFOLLOW walk of parent folders by descriptor"),
    ),
    ("kit/binding.py", "acquire_gated_lock", "os.open"): (
        2,
        ("opens and locks the gated directory by descriptor, O_NOFOLLOW"),
    ),
    ("kit/binding.py", "read_anchored", "os.open"): (
        1,
        ("read through the held gated directory, O_NOFOLLOW"),
    ),
    # kit/measures_file.py
    (
        "kit/measures_file.py",
        "_build_locked",
        "reach_around.kit.output.write_private",
    ): (
        1,
        ("calls write_private, reviewed in its own entry"),
    ),
    (
        "kit/measures_file.py",
        "_digest_file",
        "reach_around.kit.binding.read_anchored",
    ): (
        1,
        ("calls read_anchored, reviewed in its own entry"),
    ),
    (
        "kit/measures_file.py",
        "build_measures_file",
        "reach_around.kit.binding.acquire_gated_lock",
    ): (
        1,
        ("calls acquire_gated_lock, reviewed in its own entry"),
    ),
    (
        "kit/measures_file.py",
        "load_measures_file",
        "reach_around.kit.binding.read_anchored",
    ): (
        1,
        ("calls read_anchored, reviewed in its own entry"),
    ),
    (
        "kit/measures_file.py",
        "load_measures_for_build",
        "reach_around.kit.binding.acquire_gated_lock",
    ): (
        1,
        ("calls acquire_gated_lock, reviewed in its own entry"),
    ),
    ("kit/measures_file.py", "private_scalars", "getattr"): (
        3,
        ("attribute lookup by field name on a model or args object, not a file call"),
    ),
    (
        "kit/measures_file.py",
        "private_scalars",
        "reach_around.config.measures.compile_measures",
    ): (
        1,
        ("calls compile_measures, which only does getattr field lookups, no file call"),
    ),
    # kit/output.py
    ("kit/output.py", "_open_dir", "os.open"): (
        1,
        ("O_NOFOLLOW directory open"),
    ),
    ("kit/output.py", "open_private_dir", "os.open"): (
        1,
        ("O_NOFOLLOW directory open, mode 0700"),
    ),
    ("kit/output.py", "write_private", "os.open"): (
        1,
        ("O_EXCL | O_NOFOLLOW create under a held directory"),
    ),
    ("kit/output.py", "write_private", "unlink"): (
        3,
        ("removes its own temp output on failure"),
    ),
    # Invoice rendering and PDF output reuse the reviewed quote pipeline.
    (
        "sponsor/invoice.py",
        "render_invoice",
        "reach_around.sponsor.quote.render_quote",
    ): (
        1,
        "uses the reviewed quote staging path",
    ),
    (
        "sponsor/invoice.py",
        "build_invoice_pdf",
        "reach_around.sponsor.quote.build_quote_pdf",
    ): (
        1,
        "uses the reviewed quote PDF pipeline",
    ),
    # sponsor/quote.py
    ("sponsor/quote.py", "render_quote", "write_text"): (
        2,
        "writes fixed names inside a private_workdir cleaned on exit",
    ),
    (
        "sponsor/quote.py",
        "build_quote_pdf",
        "reach_around.config.kit.pdf_excluded_values",
    ): (
        1,
        "reads configured model fields for the leak check, not the instance directory",
    ),
    (
        "sponsor/quote.py",
        "build_quote_pdf",
        "reach_around.kit.pdf.private_measure_strings",
    ): (
        1,
        "reads configured model fields for the leak check, not the instance directory",
    ),
    ("sponsor/quote.py", "build_quote_pdf", "reach_around.site.kit._gated_strings"): (
        1,
        "reads configured model fields for the leak check, not the instance directory",
    ),
    (
        "sponsor/quote.py",
        "build_quote_pdf",
        "reach_around.kit.pdf._short_gated_strings",
    ): (
        1,
        "reads configured model fields for the leak check, not the instance directory",
    ),
    ("sponsor/quote.py", "build_quote_pdf", "reach_around.kit.pdf._print"): (
        1,
        "prints through the confined PDF pipeline to the checked output directory",
    ),
    # kit/pdf.py
    ("kit/pdf.py", "_expected_text", "getattr"): (
        2,
        ("attribute lookup by field name on a model or args object, not a file call"),
    ),
    ("kit/pdf.py", "_expected_text", "reach_around.site.kit.demographic_withheld"): (
        1,
        (
            "calls demographic_withheld, which only does getattr field lookups, "
            "no file call"
        ),
    ),
    ("kit/pdf.py", "_measures", "reach_around.config.measures.compile_measures"): (
        1,
        ("calls compile_measures, which only does getattr field lookups, no file call"),
    ),
    ("kit/pdf.py", "_print", "reach_around.kit.output.write_private"): (
        1,
        ("calls write_private, reviewed in its own entry"),
    ),
    ("kit/pdf.py", "_empty_dir", "os.open"): (
        1,
        (
            "stale work folder sweep: O_NOFOLLOW | O_DIRECTORY open of a child "
            "relative to the locked directory descriptor, device and inode checked"
        ),
    ),
    ("kit/pdf.py", "_empty_dir", "unlink"): (
        1,
        (
            "stale work folder sweep: unlink relative to the locked directory "
            "descriptor (dir_fd); a link is removed as a link, never followed"
        ),
    ),
    ("kit/pdf.py", "_hold_workdir", "os.open"): (
        1,
        "O_NOFOLLOW directory open of the build's own new work folder, for its lock",
    ),
    ("kit/pdf.py", "_hold_workdir", "shutil.rmtree"): (
        1,
        "removes the build's own new work folder when its lock cannot be taken",
    ),
    ("kit/pdf.py", "_remove_one", "os.open"): (
        1,
        (
            "stale work folder sweep: O_NOFOLLOW | O_DIRECTORY open, relative to "
            "the private parent descriptor, of a ra-pdf-* folder that is ours, "
            "owner-only and old, then locked and checked against its lstat"
        ),
    ),
    ("kit/pdf.py", "_sweep", "os.open"): (
        1,
        (
            "stale work folder sweep: O_NOFOLLOW directory open of the work "
            "folder's parent; nothing is swept unless it is ours with no group or "
            "other access"
        ),
    ),
    ("kit/pdf.py", "_remove", "shutil.rmtree"): (
        1,
        ("removes its own work folder"),
    ),
    ("kit/pdf.py", "_short_gated_strings", "getattr"): (
        1,
        ("attribute lookup by field name on a model or args object, not a file call"),
    ),
    ("kit/pdf.py", "check_policy_record", "reach_around.kit.binding.read_anchored"): (
        1,
        ("calls read_anchored, reviewed in its own entry"),
    ),
    (
        "kit/pdf.py",
        "_check_sponsor_table",
        "reach_around.sponsor.price_table.load_price_table",
    ): (
        1,
        ("loads the staged sponsor price table through the reviewed anchored reader"),
    ),
    (
        "kit/pdf.py",
        "_check_sponsor_table",
        "reach_around.kit.binding.read_anchored",
    ): (
        1,
        ("reads kit.html under the locked gated directory to verify its binding"),
    ),
    ("kit/pdf.py", "check_policy_record", "read_bytes"): (
        1,
        (
            "reads the policy record after the is_symlink and is_file checks, "
            "first 256 bytes used"
        ),
    ),
    ("kit/pdf.py", "check_text", "reach_around.config.kit.pdf_excluded_values"): (
        1,
        (
            "calls pdf_excluded_values, which only does getattr field lookups, no "
            "file call"
        ),
    ),
    ("kit/pdf.py", "check_text", "reach_around.site.kit._gated_strings"): (
        1,
        ("calls _gated_strings, which only does getattr field lookups, no file call"),
    ),
    ("kit/pdf.py", "chromium_renderer", "shutil.which"): (
        1,
        ("resolves a browser name via PATH and converts it to an absolute path"),
    ),
    ("kit/pdf.py", "find_chromium", "shutil.which"): (
        1,
        ("PATH lookup of the browser, not a file read or write"),
    ),
    (
        "kit/pdf.py",
        "private_measure_strings",
        "reach_around.config.measures.compile_measures",
    ): (
        1,
        ("calls compile_measures, which only does getattr field lookups, no file call"),
    ),
    ("kit/pdf.py", "render", "read_bytes"): (
        1,
        (
            "reads the PDF the browser just wrote in its own work folder, size "
            "checked first"
        ),
    ),
    ("kit/pdf.py", "render", "write_text"): (
        1,
        ("writes the page to its own mode 0700 work folder"),
    ),
    # kit/stage.py
    ("kit/stage.py", "_read_regular", "os.open"): (
        1,
        ("O_NOFOLLOW read of a staged file, regular file only"),
    ),
    ("kit/stage.py", "_read_confined", "os.open"): (
        2,
        (
            "descriptor-relative walk: each component opened with O_NOFOLLOW "
            "under its held parent, regular file only"
        ),
    ),
    # linkparity.py
    ("linkparity.py", "_read_optional_text", "os.open"): (
        1,
        ("O_NOFOLLOW | O_NONBLOCK read of an optional regular file, size-capped"),
    ),
    ("linkparity.py", "_read_text", "os.open"): (
        1,
        ("O_NOFOLLOW | O_NONBLOCK read of a regular file, size-capped"),
    ),
    ("linkparity.py", "_walk_site", "os.open"): (
        1,
        ("O_NOFOLLOW | O_NONBLOCK check that the site root is a real directory"),
    ),
    # site/build.py
    (
        "site/build.py",
        "build_site",
        "reach_around.sponsor.price_table.build_price_table_from_measures_file",
    ): (
        1,
        ("builds the staged sponsor price table through the reviewed measures loader"),
    ),
    (
        "site/build.py",
        "build_site",
        "reach_around.sponsor.price_table.build_price_table_for_build",
    ): (
        1,
        (
            "builds the default sponsor price table via a verified temporary "
            "kit-measures.json"
        ),
    ),
    # site/engine_routes.py
    ("site/engine_routes.py", "worker_routes", "read_text"): (
        1,
        ("packaged route manifest, not an instance file"),
    ),
    # site/inventory.py
    ("site/inventory.py", "_read_regular", "os.open"): (
        1,
        ("O_NOFOLLOW read of a built file, regular file only"),
    ),
    # site/kit.py
    ("site/kit.py", "_commit", "unlink"): (
        3,
        ("kit pages staging: removes a file this module created (temp, lock or state)"),
    ),
    ("site/kit.py", "_gated_strings", "getattr"): (
        2,
        ("attribute lookup by field name on a model or args object, not a file call"),
    ),
    ("site/kit.py", "_remove_stale_staging", "unlink"): (
        1,
        ("kit pages staging: removes a file this module created (temp, lock or state)"),
    ),
    ("site/kit.py", "_rollback", "unlink"): (
        3,
        ("kit pages staging: removes a file this module created (temp, lock or state)"),
    ),
    ("site/kit.py", "_stage_text", "os.open"): (
        1,
        ("O_EXCL | O_NOFOLLOW create of its own staging file"),
    ),
    ("site/kit.py", "_stage_text", "unlink"): (
        1,
        ("kit pages staging: removes a file this module created (temp, lock or state)"),
    ),
    ("site/kit.py", "_sync_dir", "os.open"): (
        1,
        ("directory open only to fsync it; no content is read"),
    ),
    ("site/kit.py", "_write_private_file", "unlink"): (
        1,
        ("kit pages staging: removes a file this module created (temp, lock or state)"),
    ),
    ("site/kit.py", "demographic_withheld", "getattr"): (
        2,
        ("attribute lookup by field name on a model or args object, not a file call"),
    ),
    ("site/kit.py", "discard", "unlink"): (
        1,
        ("kit pages staging: removes a file this module created (temp, lock or state)"),
    ),
    ("site/kit.py", "stage_gated", "reach_around.kit.binding.acquire_gated_lock"): (
        1,
        ("calls acquire_gated_lock, reviewed in its own entry"),
    ),
    # site/overrides.py
    ("site/overrides.py", "_read_confined", "os.open"): (
        1,
        ("O_NOFOLLOW read confined to the overrides folder"),
    ),
    # site/robots.py
    ("site/robots.py", "ai_crawler_tokens", "read_text"): (
        1,
        ("packaged crawler list, not an instance file"),
    ),
    # sponsor/deals_store.py
    ("sponsor/deals_store.py", "backup", "reach_around.kit.output.write_private"): (
        1,
        "writes the complete backup through the owner-only output helper",
    ),
    ("sponsor/deals_store.py", "restore", "reach_around.config.loader._read"): (
        1,
        "reads a bounded regular backup without following a final symlink",
    ),
    # sponsor/invoice.py
    ("sponsor/invoice.py", "_read_head", "os.open"): (
        1,
        "opens the invoice head without following a symlink for a bounded read",
    ),
    ("sponsor/invoice.py", "_write_head", "os.open"): (
        1,
        "opens the parent directory to sync the replaced invoice head",
    ),
    ("sponsor/invoice.py", "_write_head", "unlink"): (
        1,
        "removes the temporary invoice head if it remains after replacement",
    ),
    # sponsor/pull.py
    ("sponsor/pull.py", "_archive_lock", "os.open"): (
        1,
        "creates/opens the owner-only pull lock next to the deal store with O_NOFOLLOW",
    ),
    ("sponsor/pull.py", "_read_archive", "os.open"): (
        1,
        "opens the local quotes archive next to the deal store with O_NOFOLLOW",
    ),
    ("sponsor/pull.py", "_fsync_dir", "os.open"): (
        1,
        "opens the local quotes archive parent directory to fsync atomic replacement",
    ),
    ("sponsor/pull.py", "_persist_and_verify_archive", "unlink"): (
        1,
        "removes the temporary quotes archive file on error before replacement",
    ),
    # store/base.py
    ("store/base.py", "__init__", "reach_around.store.migrate.load_migrations"): (
        1,
        ("calls load_migrations, reviewed in its own entry"),
    ),
    # store/migrate.py
    ("store/migrate.py", "load_migrations", "read_bytes"): (
        1,
        ("packaged migration files, not an instance file"),
    ),
    # store/models.py
    ("store/models.py", "__post_init__", "getattr"): (
        1,
        ("attribute lookup by field name on a model or args object, not a file call"),
    ),
    # store/sqlite.py
    ("store/sqlite.py", "_ensure_parent", "os.open"): (
        2,
        (
            "SQLite store: descriptor open of its own state, temp or directory, "
            "read or write"
        ),
    ),
    ("store/sqlite.py", "_prepare_file", "os.open"): (
        3,
        (
            "SQLite store: descriptor open of its own state, temp or directory, "
            "read or write"
        ),
    ),
    ("store/sqlite.py", "_prune_backups", "unlink"): (
        1,
        ("SQLite store: removes a file this module created (temp, lock or state)"),
    ),
    ("store/sqlite.py", "pre_migration_backup", "os.open"): (
        1,
        (
            "SQLite store: descriptor open of its own state, temp or directory, "
            "read or write"
        ),
    ),
    ("store/sqlite.py", "pre_migration_backup", "unlink"): (
        1,
        ("SQLite store: removes a file this module created (temp, lock or state)"),
    ),
}


def _dotted(expr: ast.expr, origins: dict[str, str]) -> str:
    """The dotted name an expression refers to, through the module's imports."""
    if isinstance(expr, ast.Name):
        return origins.get(expr.id, expr.id)
    if isinstance(expr, ast.Attribute):
        base = _dotted(expr.value, origins)
        return f"{base}.{expr.attr}" if base else ""
    return ""


def _recorded(dotted: str, reachers: frozenset[str]) -> str:
    """The name a filesystem call is recorded under, or "" when it is not one."""
    if dotted in ("open", "os.open") or dotted.startswith("shutil."):
        return dotted
    last = dotted.rsplit(".", 1)[-1]
    if last in _FS_CALLS:
        return last
    # An imported project function that itself makes a file call (#1002).
    if dotted in reachers:
        return dotted
    return ""


# The builtin, as it resolves through ``import builtins`` and ``from builtins import``.
_GETATTR = ("getattr", "builtins.getattr")


def _import_base(module: str, node: ast.ImportFrom) -> str:
    """The absolute dotted module a ``from`` import takes its names from.

    ``module`` is the importing file relative to ``reach_around`` (``site/build.py``).
    A relative import is resolved against that file's package, as
    ``_package_targets`` does; a level that climbs above the top stays at the top.
    """
    if not node.level:
        return node.module or ""
    parts = ["reach_around", *module[: -len(".py")].split("/")]
    package = parts[:-1]  # for an __init__.py this is the package it defines
    keep = max(len(package) - (node.level - 1), 1)
    return ".".join([*package[:keep], *([node.module] if node.module else [])])


def fs_calls(
    module: str, source: str, reachers: frozenset[str] = frozenset()
) -> list[tuple[str, str, str]]:
    """(module, enclosing function, call) for every filesystem call in ``source``.

    Names are resolved through the module's imports and plain assignments, so
    ``from os import open as o`` and ``f = open`` are seen as the call they make.
    ``getattr`` with a constant name is resolved, and with a computed name it is
    recorded as ``getattr``. ``reachers`` holds the dotted names of the project
    functions that make a file call (a fixed point, see scan_tree); calling one is
    recorded by that name.
    """
    tree = ast.parse(source)
    origins: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or node.level):
            # A relative import is resolved against the module's own package.
            base = _import_base(module, node)
            for alias in node.names:
                origins[alias.asname or alias.name] = f"{base}.{alias.name}"
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    origins[alias.asname] = alias.name
                else:
                    head = alias.name.split(".")[0]
                    origins[head] = head
    assigns = [n for n in ast.walk(tree) if isinstance(n, ast.Assign)]
    for node in sorted(assigns, key=lambda n: n.lineno):
        if len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            dotted = _dotted(node.value, origins)
            if dotted:
                origins[node.targets[0].id] = dotted
    found: list[tuple[str, str, str]] = []

    class Visit(ast.NodeVisitor):
        stack: list[str] = []

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            self.stack.append(node.name)
            self.generic_visit(node)
            self.stack.pop()

        def visit_Call(self, node: ast.Call) -> None:
            fn = node.func
            name = ""
            if _dotted(fn, origins) in _GETATTR:
                args = node.args
                if len(args) >= 2 and isinstance(args[1], ast.Constant):
                    attr = str(args[1].value)
                    target = _dotted(args[0], origins)
                    full = f"{target}.{attr}" if target else attr
                    name = _recorded(full, reachers) or _recorded(attr, reachers)
                else:
                    name = "getattr"
            elif isinstance(fn, (ast.Name, ast.Attribute)):
                dotted = _dotted(fn, origins)
                if not dotted and isinstance(fn, ast.Attribute):
                    dotted = fn.attr  # a call on an unnamed object, e.g. Path(x).open
                name = _recorded(dotted, reachers)
            if name:
                found.append((module, self.stack[-1] if self.stack else "", name))
            self.generic_visit(node)

    Visit.stack = []
    Visit().visit(tree)
    return found


def _qualified(module: str, function: str) -> str:
    """The dotted name another module imports a function under."""
    parts = ["reach_around", *module[: -len(".py")].split("/")]
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join([*parts, function])


def scan_tree(src: Path) -> list[tuple[str, str, str]]:
    """Filesystem calls in every module under ``src`` (#1033)."""
    texts = {
        path.relative_to(src).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted(src.rglob("*.py"))
    }
    # Helpers are looked up across all modules: an import of a function that makes
    # a file call is a call, wherever the function is defined.
    # A helper that only calls another helper reaches a file too, so the set grows
    # until a pass adds nothing: a fixed point, however long the chain.
    reachers: frozenset[str] = frozenset()
    while True:
        calls = [
            call
            for mod, text in texts.items()
            for call in fs_calls(mod, text, reachers)
        ]
        grown = reachers | {_qualified(mod, fn) for mod, fn, _name in calls if fn}
        if grown == reachers:
            return calls
        reachers = grown


def audit(calls: list[tuple[str, str, str]]) -> list[str]:
    """Problems with ``calls``: an unreviewed call, or a count that moved."""
    counts = Counter(calls)
    problems = [
        f"unreviewed filesystem call: {key}" for key in counts if key not in ALLOWED
    ]
    for key, count in counts.items():
        if key in ALLOWED and count != ALLOWED[key][0]:
            problems.append(f"{key}: {count} calls, reviewed {ALLOWED[key][0]}")
    return problems


def test_no_other_module_reads_the_instance_directory() -> None:
    """A reviewed allow-list of every filesystem call under src, with its count."""
    src = Path(assets.__file__).resolve().parents[1]
    users = {
        path.relative_to(src).as_posix()
        for path in src.rglob("*.py")
        if "assets_dir" in path.read_text(encoding="utf-8")
    }
    # The CLI and preview only pass the directory on; the build hands it to the
    # collectors; assets.py is the only reader (every read follows _check_slot).
    assert users == {"cli.py", "preview.py", "site/assets.py", "site/build.py"}
    found = scan_tree(src)
    assert audit(found) == []
    assert set(ALLOWED) - set(found) == set(), "stale allow-list entry"
    tree = ast.parse(Path(assets.__file__).read_text(encoding="utf-8"))
    owner = {
        id(node): fn.name
        for fn in ast.walk(tree)
        if isinstance(fn, ast.FunctionDef)
        for node in ast.walk(fn)
    }

    def calls(name: str) -> list[ast.Call]:
        return [
            n
            for n in ast.walk(tree)
            if isinstance(n, ast.Call)
            and isinstance(n.func, ast.Name)
            and n.func.id == name
        ]

    reads, checks = calls("_read"), calls("_check_slot")
    assert reads and len(checks) == 1
    # Every read of an instance file sits in _collect, after its slot check.
    assert {owner[id(c)] for c in reads} == {"_collect"}
    assert all(checks[0].lineno < c.lineno for c in reads)


@pytest.mark.parametrize(
    "line",
    [
        "(assets_dir / cfg.creator.avatar).read_bytes()",
        "open(assets_dir / cfg.creator.avatar, 'rb')",
        "(assets_dir / cfg.creator.avatar).open()",
        "shutil.copyfile(assets_dir / cfg.creator.avatar, out)",
        "shutil.copytree(assets_dir, out)",
        "(assets_dir / rel).read_text()",
    ],
)
def test_the_read_checker_flags_an_unreviewed_read(line: str) -> None:
    source = f"def build(cfg, assets_dir, out, rel):\n    {line}\n"
    flagged = fs_calls("site/build.py", source)
    assert flagged and set(flagged) - set(ALLOWED) == set(flagged)


# Bypasses of the read audit (#1002). Each fixture is one shape the checker missed.


def test_a_from_import_alias_of_a_file_call_is_flagged() -> None:
    source = "from os import open as o\n\ndef build(p):\n    o(p, 0)\n"
    assert ("site/build.py", "build", "os.open") in fs_calls("site/build.py", source)


def test_a_bound_alias_of_a_file_call_is_flagged() -> None:
    source = "f = open\n\ndef build(p):\n    f(p)\n"
    assert ("site/build.py", "build", "open") in fs_calls("site/build.py", source)


def test_a_constant_string_getattr_of_a_file_call_is_flagged() -> None:
    source = "def build(p):\n    getattr(p, 'read_bytes')()\n"
    assert ("site/build.py", "build", "read_bytes") in fs_calls("site/build.py", source)


def test_a_dynamic_getattr_is_flagged() -> None:
    source = "def build(p, name):\n    getattr(p, name)()\n"
    assert ("site/build.py", "build", "getattr") in fs_calls("site/build.py", source)


def test_an_imported_helper_that_reaches_a_file_call_is_flagged() -> None:
    source = (
        "from reach_around.site.assets import _read\n\ndef build(p):\n    _read(p)\n"
    )
    flagged = fs_calls(
        "site/build.py", source, reachers=frozenset({"reach_around.site.assets._read"})
    )
    assert ("site/build.py", "build", "reach_around.site.assets._read") in flagged


@pytest.mark.parametrize(
    ("module", "import_line", "call", "dotted"),
    [
        (
            "site/build.py",
            "from .assets import _read as helper",
            "helper(p)",
            "reach_around.site.assets._read",
        ),
        (
            "site/build.py",
            "from ..site.assets import _read",
            "_read(p)",
            "reach_around.site.assets._read",
        ),
        (
            "cli.py",
            "from .site.assets import _read as helper",
            "helper(p)",
            "reach_around.site.assets._read",
        ),
        (
            "site/build.py",
            "from . import assets",
            "assets._read(p)",
            "reach_around.site.assets._read",
        ),
    ],
)
def test_a_relative_import_of_a_helper_that_reaches_a_file_call_is_flagged(
    module: str, import_line: str, call: str, dotted: str
) -> None:
    source = f"{import_line}\n\ndef build(p):\n    {call}\n"
    flagged = fs_calls(
        module, source, reachers=frozenset({"reach_around.site.assets._read"})
    )
    assert (module, "build", dotted) in flagged


def test_a_relative_import_of_a_plain_helper_is_not_flagged() -> None:
    # Control: a relative import resolves, but only a function that makes a file
    # call is a file call.
    source = "from .assets import _label as helper\n\ndef build(p):\n    helper(p)\n"
    assert (
        fs_calls(
            "site/build.py",
            source,
            reachers=frozenset({"reach_around.site.assets._read"}),
        )
        == []
    )


@pytest.mark.parametrize(
    "prelude",
    [
        "import builtins",
        "import builtins as b",
        "from builtins import getattr as g",
        "import builtins\ng = builtins.getattr",
    ],
)
def test_a_qualified_or_imported_getattr_of_a_file_call_is_flagged(
    prelude: str,
) -> None:
    caller = {
        "import builtins as b": "b.getattr",
        "import builtins": "builtins.getattr",
    }
    fn = caller.get(prelude, "g")
    source = f"{prelude}\n\ndef build(p):\n    {fn}(p, 'read_bytes')()\n"
    assert ("site/build.py", "build", "read_bytes") in fs_calls("site/build.py", source)


def test_a_qualified_getattr_with_a_computed_name_is_flagged() -> None:
    source = "import builtins\n\ndef build(p, n):\n    builtins.getattr(p, n)()\n"
    assert ("site/build.py", "build", "getattr") in fs_calls("site/build.py", source)


def test_a_getattr_of_another_object_or_a_harmless_name_is_not_flagged() -> None:
    # Controls: only the builtin counts, and only a file call is recorded.
    other = "def build(p, o):\n    o.getattr(p, 'read_bytes')\n"
    assert fs_calls("site/build.py", other) == []
    harmless = "import builtins\n\ndef build(p):\n    builtins.getattr(p, 'name')\n"
    assert fs_calls("site/build.py", harmless) == []


def test_plain_path_helpers_are_not_flagged() -> None:
    source = (
        "import os\nfrom pathlib import Path\n\n"
        "def build(p):\n    os.path.join(p, 'a')\n    Path(p).name\n"
    )
    assert fs_calls("site/build.py", source) == []


def test_a_second_call_in_an_allowed_function_is_refused() -> None:
    source = "import os\n\ndef _read(p):\n    os.open(p, 0)\n    os.open(p, 0)\n"
    problems = audit(fs_calls("site/assets.py", source))
    assert any("site/assets.py" in p and "_read" in p for p in problems), problems


def test_one_call_in_an_allowed_function_is_accepted() -> None:
    source = "import os\n\ndef _read(p):\n    os.open(p, 0)\n"
    assert audit(fs_calls("site/assets.py", source)) == []


def test_a_module_that_imports_nothing_from_the_instance_code_is_scanned(
    tmp_path: Path,
) -> None:
    (tmp_path / "store").mkdir()
    (tmp_path / "store" / "other.py").write_text(
        "def load(p):\n    return open(p).read()\n", encoding="utf-8"
    )
    found = scan_tree(tmp_path)
    assert ("store/other.py", "load", "open") in found
    assert audit(found) != []


def test_a_three_hop_helper_chain_is_seen_at_the_outer_caller(tmp_path: Path) -> None:
    chain = {
        "a.py": "def h1(p):\n    return open(p).read()\n",
        "b.py": "from reach_around.a import h1\n\ndef h2(p):\n    return h1(p)\n",
        "c.py": "from reach_around.b import h2\n\ndef h3(p):\n    return h2(p)\n",
        "d.py": "from reach_around.c import h3\n\ndef outer(p):\n    return h3(p)\n",
    }
    for name, text in chain.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    found = scan_tree(tmp_path)
    assert ("d.py", "outer", "reach_around.c.h3") in found
    # Control: a chain that never reaches a file is not flagged.
    (tmp_path / "a.py").write_text("def h1(p):\n    return p\n", encoding="utf-8")
    assert scan_tree(tmp_path) == []


def test_every_allow_list_entry_has_a_count_and_a_reason() -> None:
    assert ALLOWED
    for key, (count, reason) in ALLOWED.items():
        assert count >= 1, key
        assert len(reason.split()) >= 3, key


def test_a_module_importing_the_instance_code_is_scanned(tmp_path: Path) -> None:
    (tmp_path / "store").mkdir()
    (tmp_path / "store" / "new.py").write_text(
        "from reach_around.site.build import build_site\n\n"
        "def load(p):\n    return open(p).read()\n",
        encoding="utf-8",
    )
    assert ("store/new.py", "load", "open") in scan_tree(tmp_path)


def test_fingerprinted_and_kit_output_names_come_only_from_checked_paths(
    tmp_path: Path,
) -> None:
    work, out, gated = tmp_path / "inst", tmp_path / "out", tmp_path / "gated"
    (work / "media").mkdir(parents=True)
    names = {
        "media/avatar.png": png("a"),
        "media/fav.png": png("f"),
        "media/logo.png": png("l"),
        "media/study.png": png("s"),
    }
    for rel, data in names.items():
        (work / rel).write_bytes(data)
    cfg = SiteConfig.model_validate(
        {
            "version": 1,
            "creator": {
                "name": "C",
                "avatar": "media/avatar.png",
                "favicon": "media/fav.png",
            },
            "features": {"kit_gate": True},
            "privacy": {"controller_name": "C", "contact": "example.com/contact"},
            "kit": {
                "title": "Kit",
                "about": "About",
                "turnstile_site_key": "0x4AAAAAAAexampleKey",
                "metrics": [
                    {
                        "platform": "twitch",
                        "label": "Followers",
                        "value": 1,
                        "as_of": "2027-03-01",
                    }
                ],
                "partners": [{"name": "Acme", "logo": "media/logo.png"}],
                "case_studies": [
                    {
                        "thumbnails": ["media/study.png"],
                        "views": 1,
                        "likes": 1,
                        "comments": 1,
                        "period_start": "2027-02-01",
                        "period_end": "2027-02-28",
                    }
                ],
            },
            "tabs": [
                {
                    "id": "a",
                    "title": "A",
                    "blocks": [
                        {"id": "one", "title": "One", "url": "https://example.com/1"}
                    ],
                }
            ],
        }
    )
    build_site(cfg, out, today=TODAY, assets_dir=work, gated_out=gated)
    public = {p for p in assets.collect_assets(cfg, work)}
    private = set(assets.collect_private_kit_assets(cfg, work))
    assert public == {Path("media/avatar.png"), Path("media/fav.png")}
    assert private == {"media/logo.png", "media/study.png"}
    written = {p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file()}
    media = {p for p in written if p.startswith("media/")}
    # Every published instance file is the hashed form of a checked, collected path.
    assert media == {
        hashed_name(rel.as_posix(), data)
        for rel, data in assets.collect_assets(cfg, work).items()
    }
    # The gated kit images are embedded in the gated page, never written by name.
    assert not [p for p in written if "logo" in p or "study" in p]
    assert not [p for p in gated.rglob("*") if p.is_file() and p.suffix == ".png"]


# --- fail closed ---------------------------------------------------------------


def test_intermediate_directory_symlink_is_refused(tmp_path: Path) -> None:
    work = tmp_path / "inst"
    work.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "a.png").write_bytes(PNG)
    (work / "media").symlink_to(elsewhere, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        run(avatar_config(), work, tmp_path / "out")


def test_final_component_symlink_is_refused(tmp_path: Path) -> None:
    work = tmp_path / "inst"
    (work / "media").mkdir(parents=True)
    (tmp_path / "x.png").write_bytes(PNG)
    (work / "media" / "a.png").symlink_to(tmp_path / "x.png")
    with pytest.raises(ValueError, match="symlink"):
        run(avatar_config(), work, tmp_path / "out")


def test_a_symlinked_instance_root_is_refused(tmp_path: Path) -> None:
    real = tmp_path / "real"
    (real / "media").mkdir(parents=True)
    (real / "media" / "a.png").write_bytes(PNG)
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        run(avatar_config(), link, tmp_path / "out")


def test_confinement_does_not_depend_on_proc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_exists = os.path.exists
    monkeypatch.setattr(
        os.path,
        "exists",
        lambda p: False if str(p).startswith("/proc") else real_exists(p),
    )
    work = tmp_path / "inst"
    work.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "a.png").write_bytes(PNG)
    (work / "media").symlink_to(elsewhere, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        run(avatar_config(), work, tmp_path / "out")
    (work / "media").unlink()
    (work / "media").mkdir()
    (work / "media" / "a.png").write_bytes(PNG)
    run(avatar_config(), work, tmp_path / "out2")
    assert asset_file(tmp_path / "out2", "media/a.png").read_bytes() == PNG


def test_a_fifo_is_refused_without_hanging(tmp_path: Path) -> None:
    work = tmp_path / "inst"
    (work / "media").mkdir(parents=True)
    os.mkfifo(work / "media" / "a.png")
    with pytest.raises(ValueError, match="regular file"):
        run(avatar_config(), work, tmp_path / "out")


def test_the_size_cap_is_enforced_on_bytes_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work = tmp_path / "inst"
    (work / "media").mkdir(parents=True)
    (work / "media" / "a.png").write_bytes(PNG[:8] + b"x" * 2048 + IEND)
    monkeypatch.setattr(assets, "MAX_ASSET_BYTES", 1024)
    with pytest.raises(ValueError, match="larger than"):
        run(avatar_config(), work, tmp_path / "out")
    (work / "media" / "a.png").write_bytes(PNG[:8] + b"x" * (1024 - len(PNG)) + IEND)
    run(avatar_config(), work, tmp_path / "out2")


def test_a_file_just_over_8_mib_is_refused(tmp_path: Path) -> None:
    work = tmp_path / "inst"
    (work / "media").mkdir(parents=True)
    (work / "media" / "a.png").write_bytes(PNG[:8] + b"x" * (8 * 1024 * 1024) + IEND)
    with pytest.raises(ValueError, match="8 MiB"):
        run(avatar_config(), work, tmp_path / "out")
