# SPDX-License-Identifier: Apache-2.0
"""Copy the instance files the config names into the built site.

The config can point at files that live next to it: the avatar, the favicon,
the theme's background and mascot, theme font files and image blocks. Each is
a relative path under the instance directory. This module finds those paths,
reads each file safely and returns it under the same relative path, so the
page reaches it on its own origin and the policy never needs a new host.

Only files the config names are published. Anything else in the instance
directory (notes, drafts, the config itself) stays where it is.
"""

from __future__ import annotations

import errno
import os
import stat
from collections.abc import Iterator
from pathlib import Path

from reach_around.config.models import Link, Section, SiteConfig
from reach_around.config.pathlimits import check_path_bytes
from reach_around.kit.stage import StageError, _scrub_jpeg, _scrub_png
from reach_around.site.assetcheck import check_content
from reach_around.site.theme import (
    IMAGE_EXTENSIONS,
    LICENSE_EXTENSIONS,
    has_device_name_part,
    has_trailing_dot_part,
    is_reserved_folder_path,
)

MAX_ASSET_BYTES = 8 * 1024 * 1024
# A link thumbnail is drawn at 44 px; the build does not resize, so it caps.
MAX_THUMBNAIL_BYTES = 256 * 1024
# A license text (the OFL is about 4 KiB) is plain text and never large.
MAX_LICENSE_BYTES = 256 * 1024
FONT_EXTENSIONS = (".woff2", ".woff", ".ttf", ".otf")

_KINDS: dict[str, tuple[str, ...]] = {
    "image": IMAGE_EXTENSIONS,
    "recent_thumbnail": (".png", ".jpg", ".jpeg"),
    "thumbnail": IMAGE_EXTENSIONS,
    "font": FONT_EXTENSIONS,
    "license": LICENSE_EXTENSIONS,
}


def _is_local(value: str) -> bool:
    return ":" not in value and not value.startswith("//")


def _thumb(where: str, link: Link) -> Iterator[tuple[str, str, str]]:
    if link.image is not None:
        yield f"{where}.image", link.image, "thumbnail"


def _slots(config: SiteConfig) -> Iterator[tuple[str, str, str]]:
    """Yield (config key, relative path, kind) for every local file named."""
    creator, theme = config.creator, config.theme
    for key, value in (
        ("creator.avatar", creator.avatar),
        ("creator.favicon", creator.favicon),
        ("creator.share_image", creator.share_image),
        ("creator.apple_touch_icon", creator.apple_touch_icon),
        ("theme.background", theme.background),
        ("theme.mascot", theme.mascot),
    ):
        if value is not None and _is_local(value):
            yield key, value, "image"
    for key, font in (
        ("theme.fonts.body", theme.fonts.body),
        ("theme.fonts.heading", theme.fonts.heading),
    ):
        if font is not None and font.lower().endswith(FONT_EXTENSIONS):
            yield key, font, "font"
    if theme.fonts.license is not None:
        yield "theme.fonts.license", theme.fonts.license, "license"
    if config.kit is not None:
        for index, post in enumerate(config.kit.recent_posts):
            yield (
                f"kit.recent_posts[{index}].thumbnail",
                post.thumbnail,
                "recent_thumbnail",
            )
    for t, tab in enumerate(config.tabs):
        for b, block in enumerate(tab.blocks):
            src = getattr(block, "src", None)
            if isinstance(src, str) and _is_local(src):
                yield f"tabs[{t}].blocks[{b}].src", src, "image"
            for c, entry in enumerate(getattr(block, "coins", ())):
                if entry.qr is not None:
                    yield f"tabs[{t}].blocks[{b}].coins[{c}].qr", entry.qr, "image"
            shown = f"tabs[{t}].blocks[{b}]"
            if isinstance(block, Link):
                yield from _thumb(shown, block)
            elif isinstance(block, Section):
                for n, item in enumerate(block.links):
                    yield from _thumb(f"{shown}.links[{n}]", item)
    if config.kit is not None:
        if config.kit.photo is not None:
            yield "kit.photo", config.kit.photo, "image"
        for index, partner in enumerate(config.kit.partners):
            if partner.logo is not None:
                yield f"kit.partners[{index}].logo", partner.logo, "image"
        for case_index, case_study in enumerate(config.kit.case_studies):
            for image_index, thumbnail in enumerate(case_study.thumbnails):
                yield (
                    f"kit.case_studies[{case_index}].thumbnails[{image_index}]",
                    thumbnail,
                    "image",
                )


def _public_slots(config: SiteConfig) -> Iterator[tuple[str, str, str]]:
    private_paths = {rel for _key, rel, _kind in _private_kit_slots(config)}
    for slot in _slots(config):
        if (
            not slot[0].startswith(("kit.partners[", "kit.case_studies["))
            and slot[1] not in private_paths
        ):
            yield slot


def _private_kit_slots(config: SiteConfig) -> Iterator[tuple[str, str, str]]:
    for slot in _slots(config):
        if slot[0].startswith(("kit.partners[", "kit.case_studies[")):
            yield slot


def referenced_assets(config: SiteConfig) -> list[str]:
    """Return the relative paths the config names, sorted and unique."""
    return sorted({rel for _key, rel, _kind in _slots(config)})


_SHOWN_CHARS = 40
_URL_MARKER = "<a value that is not a plain path; not shown>"
_PLAIN_PATH = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-/"
)


def _shown(rel: str) -> str:
    """The text an error may show for a config value.

    Only a value made of the path characters (letters, digits, dot, underscore,
    hyphen and slash) is shown, as its first 40 characters. Any other value (a
    URL, user info, a query, a fragment, a colon, a backslash, a space, a control
    character) is replaced by a fixed marker and none of it is printed. A plain
    path can still carry a name the owner typed, so it is cut at 40 characters.
    """
    if rel and all(ch in _PLAIN_PATH for ch in rel):
        return repr(rel[:_SHOWN_CHARS])
    return _URL_MARKER if rel else repr(rel)


def _check_slot(key: str, rel: str, kind: str) -> None:
    """The one place every slot is checked before a file is touched."""
    allowed = _KINDS[kind]
    shown = _shown(rel)
    if not rel.lower().endswith(allowed):
        article = "an" if kind == "image" else "a"
        raise ValueError(
            f"{key}: {shown} must be {article} {kind} file "
            f"ending in {', '.join(allowed)}"
        )
    parts = rel.split("/")
    if rel.startswith("/") or any(p in ("", ".", "..") for p in parts):
        raise ValueError(f"{key}: {shown} must be a plain relative path")
    if has_trailing_dot_part(rel):
        raise ValueError(
            f"{key}: {shown} has a path part that ends in a dot or a space"
        )
    if has_device_name_part(rel):
        raise ValueError(
            f"{key}: {shown} has a path part that is a Windows device name"
        )
    if is_reserved_folder_path(rel):
        raise ValueError(f"{key}: {shown} is inside a folder the build writes itself")
    check_path_bytes(rel, key)


def _open_dir(name: str, dir_fd: int | None, shown: str) -> int:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY | os.O_CLOEXEC
    try:
        return os.open(name, flags, dir_fd=dir_fd)
    except OSError as exc:
        try:
            is_link = stat.S_ISLNK(
                os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode
            )
        except OSError:
            is_link = False
        if exc.errno == errno.ELOOP or is_link:
            raise ValueError(
                f"{shown} is or passes through a symlink, which is not allowed"
            ) from exc
        raise ValueError(
            f"cannot read {shown}: {exc.strerror or 'unavailable'}"
        ) from exc


def _read(
    root: Path,
    rel: str,
    limit: int | None = None,
    too_big: str | None = None,
) -> bytes:
    """Read ``rel`` below ``root`` one component at a time.

    Every directory and the file are opened relative to the previous
    descriptor with ``O_NOFOLLOW``, so no component, root included, can be a
    symlink and nothing depends on ``/proc``. The result is capped by counting
    the bytes actually read, not by trusting a size.
    """
    fds: list[int] = []
    try:
        cur = _open_dir(os.fspath(root), None, str(root))
        fds.append(cur)
        *folders, leaf = rel.split("/")
        for part in folders:
            cur = _open_dir(part, cur, rel)
            fds.append(cur)
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
        try:
            fd = os.open(leaf, flags, dir_fd=cur)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ValueError(
                    f"{rel} is a symlink, which is not allowed for instance files"
                ) from exc
            raise ValueError(
                f"cannot read {rel} from {root}: {exc.strerror or 'unavailable'}"
            ) from exc
        fds.append(fd)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"{rel} must be a regular file")
        if limit is None:
            limit = MAX_ASSET_BYTES  # read at call time, so it can be patched
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                if too_big is not None:
                    raise ValueError(too_big)
                raise ValueError(
                    f"{rel} is larger than {limit // 2**20} MiB"
                    if limit >= 2**20
                    else f"{rel} is larger than {limit} bytes"
                )
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        for fd in reversed(fds):
            os.close(fd)


def _check_license_text(key: str, rel: str, data: bytes) -> None:
    """A license is non-empty UTF-8 text with no control characters but \\n \\r \\t."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{key}: {rel!r} is not UTF-8 text") from exc
    if not text.strip():
        raise ValueError(f"{key}: {rel!r} is empty")
    if any(ch < " " and ch not in "\n\r\t" for ch in text):
        raise ValueError(
            f"{key}: {rel!r} is not plain text (it has control characters)"
        )


def _collect(
    slots: list[tuple[str, str, str]], assets_dir: Path | None
) -> dict[Path, bytes]:
    if not slots:
        return {}
    if assets_dir is None:
        names = ", ".join(sorted({rel for _k, rel, _t in slots})[:3])
        raise ValueError(
            f"the config names local files ({names}) but no assets_dir was given "
            "to find them in"
        )
    files: dict[Path, bytes] = {}
    for key, rel, kind in slots:
        _check_slot(key, rel, kind)
        if kind in ("thumbnail", "recent_thumbnail"):
            kib = MAX_THUMBNAIL_BYTES // 1024
            advice = (
                "resize it and try again"
                if kind == "recent_thumbnail"
                else "a thumbnail is drawn at 44 px, so resize it "
                "(for example 128 px wide) and try again"
            )
            data = _read(
                assets_dir,
                rel,
                MAX_THUMBNAIL_BYTES,
                f"{key}: {rel!r} is larger than {kib} KiB; {advice}",
            )
            if kind == "recent_thumbnail":
                check_content(key, rel, data)
                try:
                    data = (
                        _scrub_png(data)
                        if rel.lower().endswith(".png")
                        else _scrub_jpeg(data)
                    )
                except StageError as exc:
                    raise ValueError(
                        f"{key}: {rel!r} cannot be scrubbed: {exc}"
                    ) from exc
                files[Path(rel)] = data
                continue
        if Path(rel) not in files:
            if kind == "license":
                data = _read(
                    assets_dir,
                    rel,
                    MAX_LICENSE_BYTES,
                    f"{key}: {rel!r} is larger than {MAX_LICENSE_BYTES // 1024} KiB",
                )
                _check_license_text(key, rel, data)
            else:
                data = _read(assets_dir, rel)
                check_content(key, rel, data)
            files[Path(rel)] = data
    return files


def collect_assets(config: SiteConfig, assets_dir: Path | None) -> dict[Path, bytes]:
    """Read publishable files; paths used by gated kit images are excluded."""
    return _collect(list(_public_slots(config)), assets_dir)


def collect_private_kit_assets(
    config: SiteConfig, assets_dir: Path | None
) -> dict[str, bytes]:
    """Read gated kit images without adding them to the public asset map."""
    found = _collect(list(_private_kit_slots(config)), assets_dir)
    return {path.as_posix(): data for path, data in found.items()}
