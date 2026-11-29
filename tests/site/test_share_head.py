# SPDX-License-Identifier: Apache-2.0
"""Social preview and platform head metadata (#985)."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from assetpaths import asset, png
from reach_around.config import SiteConfig
from reach_around.site.build import build_site

TODAY = date(2027, 3, 10)


def config(creator: dict[str, Any], **extra: Any) -> SiteConfig:
    return SiteConfig.model_validate(
        {
            "version": 1,
            "creator": {"name": "Example Creator", **creator},
            "tabs": [
                {
                    "id": "start",
                    "title": "Start",
                    "blocks": [
                        {
                            "id": "one",
                            "title": "One",
                            "url": "https://example.com/1",
                        }
                    ],
                },
                {"id": "more", "title": "More", "blocks": []},
            ],
            **extra,
        }
    )


def head(out: Path, page: str = "index.html") -> str:
    html = (out / page).read_text(encoding="utf-8")
    return html.split("<head>\n", 1)[1].split("</head>", 1)[0]


def test_share_metadata_uses_absolute_fingerprinted_same_origin_image(
    tmp_path: Path,
) -> None:
    (tmp_path / "share.png").write_bytes(png("share"))
    (tmp_path / "touch.png").write_bytes(png("touch"))
    out = tmp_path / "out"
    build_site(
        config(
            {
                "title": "Example Site",
                "description": "A useful description.",
                "share_image": "share.png",
                "theme_color": "#1a2B3c",
                "apple_touch_icon": "touch.png",
            },
            page={"url": "https://example.com"},
        ),
        out,
        today=TODAY,
        assets_dir=tmp_path,
    )
    text = head(out)
    image = f"https://example.com/{asset(out, 'share.png')}"
    assert '<meta property="og:title" content="Example Site">' in text
    assert '<meta property="og:description" content="A useful description.">' in text
    assert '<meta property="og:type" content="website">' in text
    assert '<meta property="og:site_name" content="Example Site">' in text
    assert '<meta property="og:url" content="https://example.com/">' in text
    assert f'<meta property="og:image" content="{image}">' in text
    assert '<meta name="twitter:card" content="summary_large_image">' in text
    assert '<meta name="twitter:title" content="Example Site">' in text
    assert '<meta name="twitter:description" content="A useful description.">' in text
    assert f'<meta name="twitter:image" content="{image}">' in text
    assert '<meta name="theme-color" content="#1a2B3c">' in text
    touch = asset(out, "touch.png")
    assert f'<link rel="apple-touch-icon" href="{touch}">' in text


def test_share_metadata_escapes_hostile_attribute_text(tmp_path: Path) -> None:
    (tmp_path / "share.png").write_bytes(png("share"))
    out = tmp_path / "out"
    build_site(
        config(
            {
                "title": '"/><script>alert(1)</script><x a="',
                "share_image": "share.png",
            },
            page={"url": "https://example.com"},
        ),
        out,
        today=TODAY,
        assets_dir=tmp_path,
    )
    text = head(out)
    assert "<script>" not in text
    assert "<x " not in text
    escaped = "&#34;/&gt;&lt;script&gt;alert(1)&lt;/script&gt;&lt;x a=&#34;"
    assert escaped in text


def test_share_image_without_origin_uses_summary_and_no_absolute_tags(
    tmp_path: Path,
) -> None:
    (tmp_path / "share.png").write_bytes(png("share"))
    out = tmp_path / "out"
    build_site(
        config({"share_image": "share.png"}),
        out,
        today=TODAY,
        assets_dir=tmp_path,
    )
    text = head(out)
    assert '<meta name="twitter:card" content="summary">' in text
    assert 'property="og:image"' not in text
    assert 'property="og:url"' not in text
    assert 'name="twitter:image"' not in text


def test_canonical_works_for_classic_pages(tmp_path: Path) -> None:
    out = tmp_path / "out"
    build_site(config({}, page={"url": "https://example.com"}), out, today=TODAY)
    assert '<link rel="canonical" href="https://example.com/">' in head(out)
    assert '<link rel="canonical" href="https://example.com/more/">' in head(
        out, "more/index.html"
    )


def test_missing_head_image_stops_the_build_with_the_config_key(
    tmp_path: Path,
) -> None:
    with pytest.raises(ValueError, match=r"share_image.*missing\.png|missing\.png"):
        build_site(
            config({"share_image": "missing.png"}),
            tmp_path / "out",
            today=TODAY,
            assets_dir=tmp_path,
        )


@pytest.mark.parametrize("key", ["share_image", "apple_touch_icon"])
def test_head_images_refuse_a_bad_file_type(tmp_path: Path, key: str) -> None:
    (tmp_path / "image.txt").write_bytes(png(key))
    with pytest.raises(ValidationError, match=key):
        config({key: "image.txt"})


@pytest.mark.parametrize("value", ["red", "#12", "#12345g", "rgb(1 2 3)"])
def test_theme_color_refuses_non_hex_values(value: str) -> None:
    with pytest.raises(ValidationError, match="theme_color"):
        config({"theme_color": value})


def test_empty_head_options_keep_the_existing_head(tmp_path: Path) -> None:
    out = tmp_path / "out"
    build_site(config({}), out, today=TODAY)
    text = head(out)
    font = asset(out, "static/fonts/jost-latin-wght-normal.woff2")
    expected = "\n".join(
        [
            '<meta charset="utf-8">',
            (
                '<meta name="viewport" content="width=device-width, '
                'initial-scale=1, viewport-fit=cover">'
            ),
            "<title>Start - Example Creator</title>",
            (
                '<meta name="description" content="Links and socials from '
                'Example Creator.">'
            ),
            (
                f'<link rel="preload" href="{font}" as="font" '
                'type="font/woff2" crossorigin>'
            ),
            (
                f'<link rel="icon" href="{asset(out, "static/favicon.svg")}" '
                'type="image/svg+xml">'
            ),
            f'<link rel="stylesheet" href="{asset(out, "static/tokens.css")}">',
            f'<link rel="stylesheet" href="{asset(out, "static/site.css")}">',
            f'<link rel="stylesheet" href="{asset(out, "static/theme.css")}">',
            f'<script src="{asset(out, "static/click.js")}" defer></script>',
            "",
        ]
    )
    assert text == expected
