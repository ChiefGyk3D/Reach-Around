# SPDX-License-Identifier: Apache-2.0
"""Staging reads site files through held directory descriptors (hardening)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from reach_around.kit import stage
from reach_around.kit.stage import StageError, embed_image
from test_kit_pdf_stage import png


def _site(tmp_path: Path) -> Path:
    site = tmp_path / "site"
    (site / "img" / "deep").mkdir(parents=True)
    (site / "img" / "deep" / "a.png").write_bytes(png())
    (site / "static").mkdir()
    (site / "static" / "k.css").write_text("p{color:#123456}", encoding="utf-8")
    return site


def test_a_plain_nested_image_is_embedded(tmp_path: Path) -> None:
    out = embed_image(_site(tmp_path), "/img/deep/a.png")
    assert out.startswith("data:image/png;base64,")


def test_an_intermediate_directory_link_is_refused_for_images(tmp_path: Path) -> None:
    site = _site(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "b.png").write_bytes(png())
    os.symlink(elsewhere, site / "img" / "linked")
    with pytest.raises(StageError, match="symbolic link"):
        embed_image(site, "/img/linked/b.png")


def test_an_intermediate_directory_link_is_refused_for_stylesheets(
    tmp_path: Path,
) -> None:
    site = _site(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "x.css").write_text("p{}", encoding="utf-8")
    os.symlink(elsewhere, site / "static" / "linked")
    with pytest.raises(StageError, match="symbolic link"):
        stage._read_confined(
            site,
            stage._static_file("/static/linked/x.css", (".css",)),
            1000,
            "a stylesheet",
            link_words="a page asset path",
        )


def test_a_final_file_link_is_refused(tmp_path: Path) -> None:
    site = _site(tmp_path)
    os.symlink(site / "img" / "deep" / "a.png", site / "img" / "l.png")
    with pytest.raises(StageError, match="symbolic link"):
        embed_image(site, "/img/l.png")


def test_a_directory_in_place_of_a_file_is_refused(tmp_path: Path) -> None:
    site = _site(tmp_path)
    (site / "img" / "d.png").mkdir()
    with pytest.raises(StageError):
        embed_image(site, "/img/d.png")


def test_a_missing_file_and_the_size_cap_still_report(tmp_path: Path) -> None:
    site = _site(tmp_path)
    with pytest.raises(StageError, match="cannot be read"):
        embed_image(site, "/img/none.png")
    with pytest.raises(StageError, match="larger"):
        stage._read_confined(
            site, ["img", "deep", "a.png"], 3, "an image", link_words="x"
        )


def test_every_component_is_opened_relative_to_a_held_descriptor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = _site(tmp_path)
    calls: list[tuple[object, int, object]] = []
    real_open = os.open

    def spy(path: object, flags: int, *args: int, dir_fd: int | None = None) -> int:
        calls.append((path, flags, dir_fd))
        return real_open(path, flags, *args, dir_fd=dir_fd)  # type: ignore[arg-type]

    monkeypatch.setattr(stage.os, "open", spy)
    embed_image(site, "/img/deep/a.png")
    names = [c for c in calls if c[2] is not None]
    assert [c[0] for c in names] == ["img", "deep", "a.png"]
    assert all(c[1] & os.O_NOFOLLOW for c in calls)
    assert all(c[1] & os.O_DIRECTORY for c in names[:2])
    # only the root is opened by a full path
    assert [c[0] for c in calls if c[2] is None] == [site]


def _public_site(tmp_path: Path) -> Path:
    site = tmp_path / "psite"
    (site / "kit").mkdir(parents=True)
    (site / "kit" / "index.html").write_text("<p>x</p>", encoding="utf-8")
    return site


def test_the_public_page_is_read_through_held_descriptors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = _public_site(tmp_path)
    calls: list[tuple[object, int | None]] = []
    real_open = os.open

    def spy(path: object, flags: int, *args: int, dir_fd: int | None = None) -> int:
        calls.append((path, dir_fd))
        return real_open(path, flags, *args, dir_fd=dir_fd)  # type: ignore[arg-type]

    monkeypatch.setattr(stage.os, "open", spy)
    with pytest.raises(StageError):  # the stub page is not a whole kit page
        stage.stage_page(site, site, public=True)
    assert [c[0] for c in calls if c[1] is not None] == ["kit", "index.html"]
    assert not any(str(c[0]).endswith("index.html") and c[1] is None for c in calls)


def test_a_linked_public_kit_directory_or_page_is_refused(tmp_path: Path) -> None:
    site = _public_site(tmp_path)
    moved = tmp_path / "moved"
    (site / "kit").rename(moved)
    os.symlink(moved, site / "kit")
    with pytest.raises(StageError, match="symbolic link"):
        stage.stage_page(site, site, public=True)
    (site / "kit").unlink()
    (site / "kit").mkdir()
    os.symlink(moved / "index.html", site / "kit" / "index.html")
    with pytest.raises(StageError, match="symbolic link"):
        stage.stage_page(site, site, public=True)
