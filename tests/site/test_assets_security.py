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


# Every call in the modules that touch the instance directory that opens, reads,
# copies or writes a file, with the reviewed reason it is safe. A call that is not
# listed here fails the test, so a new unchecked read or copy has to be reviewed.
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
MODULES = ("site/build.py", "site/assets.py", "cli.py", "preview.py")
# Each key maps to (exact call count, reviewed reason). A count that moves fails the
# test, so a second unchecked call in a reviewed function is seen (#1002).
ALLOWED: dict[tuple[str, str, str], tuple[int, str]] = {
    ("site/assets.py", "_open_dir", "os.open"): (
        1,
        "O_NOFOLLOW walk, after _check_slot",
    ),
    ("site/assets.py", "_read", "os.open"): (1, "O_NOFOLLOW read, after _check_slot"),
    ("site/build.py", "_static_files", "read_bytes"): (2, "packaged static files"),
    ("site/build.py", "_empty", "unlink"): (1, "the checked output directory"),
    ("site/build.py", "_empty", "shutil.rmtree"): (1, "the checked output directory"),
    ("site/build.py", "_write", "write_bytes"): (
        1,
        "keys are checked or packaged paths",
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
    if dotted.startswith("reach_around.") and last in reachers:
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
    recorded as ``getattr``. ``reachers`` names the project functions that make a
    file call; importing one and calling it is recorded by its dotted name.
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


# Scope (#1002, decided B2): the read audit checks the instance modules and each
# module that imports from one of them. Other modules are out of scope here; a full
# scan of every counted call under src is a follow-up that the lead files.


def _package_targets(rel: str, tree: ast.AST) -> set[str]:
    """Absolute dotted names a module imports; relative imports are resolved."""
    package = ["reach_around", *rel[: -len(".py")].split("/")][:-1]
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            base = package[: len(package) - (node.level - 1)] if node.level else []
            prefix = ".".join(base) if node.level else ""
            name = ".".join(p for p in (prefix, node.module or "") if p)
            found.add(name)
            found.update(f"{name}.{alias.name}" for alias in node.names)
        elif isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
    return found


def instance_scope(texts: dict[str, str]) -> set[str]:
    """The instance modules, plus each module that imports from one of them."""
    dotted = {f"reach_around.{m[: -len('.py')].replace('/', '.')}" for m in MODULES}
    scope = {m for m in texts if m in MODULES}
    for rel, text in texts.items():
        targets = _package_targets(rel, ast.parse(text))
        if any(t == d or t.startswith(d + ".") for t in targets for d in dotted):
            scope.add(rel)
    return scope


def scan_tree(src: Path) -> list[tuple[str, str, str]]:
    """Filesystem calls in the instance scope under ``src``."""
    texts = {
        path.relative_to(src).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted(src.rglob("*.py"))
    }
    # Helpers are looked up across all modules: an import of a function that makes
    # a file call is a call, wherever the function is defined.
    direct = [call for mod, text in texts.items() for call in fs_calls(mod, text)]
    reachers = frozenset(fn for _mod, fn, _name in direct if fn)
    return [
        call
        for mod in sorted(instance_scope(texts))
        for call in fs_calls(mod, texts[mod], reachers)
    ]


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
    """A reviewed allow-list of filesystem calls; its known gaps are in #1002."""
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
    flagged = fs_calls("site/build.py", source, reachers=frozenset({"_read"}))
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
    flagged = fs_calls(module, source, reachers=frozenset({"_read"}))
    assert (module, "build", dotted) in flagged


def test_a_relative_import_of_a_plain_helper_is_not_flagged() -> None:
    # Control: a relative import resolves, but only a function that makes a file
    # call is a file call.
    source = "from .assets import _label as helper\n\ndef build(p):\n    helper(p)\n"
    assert fs_calls("site/build.py", source, reachers=frozenset({"_read"})) == []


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


def test_a_module_importing_the_instance_code_is_scanned(tmp_path: Path) -> None:
    (tmp_path / "store").mkdir()
    (tmp_path / "store" / "new.py").write_text(
        "from reach_around.site.build import build_site\n\n"
        "def load(p):\n    return open(p).read()\n",
        encoding="utf-8",
    )
    assert ("store/new.py", "load", "open") in scan_tree(tmp_path)


def test_a_module_that_does_not_import_the_instance_code_is_out_of_scope(
    tmp_path: Path,
) -> None:
    # Negative case: the scope boundary itself. Full-src scanning is a follow-up.
    (tmp_path / "store").mkdir()
    (tmp_path / "store" / "other.py").write_text(
        "def load(p):\n    return open(p).read()\n", encoding="utf-8"
    )
    assert scan_tree(tmp_path) == []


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
