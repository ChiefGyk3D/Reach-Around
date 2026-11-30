# SPDX-License-Identifier: Apache-2.0
"""Indexing opt-in for non-production builds, and og:url without a share image (#343).

Default: every page stays indexable, as #443 decided, and nothing is added to the
output. ``page.noindex: true`` (for staging and test hosts, set in their private
config) adds ``<meta name="robots" content="noindex">`` to every ordinary page and
writes a disallow-all ``robots.txt``. ``og:url`` and ``rel=canonical`` come from
the same ``page.url`` value, with or without a share image.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from reach_around.config import SiteConfig
from reach_around.site.build import build_site

TODAY = date(2027, 3, 10)
ORIGIN = "https://example.com"
NOINDEX = '<meta name="robots" content="noindex">'


def config(**extra: Any) -> SiteConfig:
    return SiteConfig.model_validate(
        {
            "version": 1,
            "creator": {"name": "Example Creator"},
            "tabs": [
                {
                    "id": "start",
                    "title": "Start",
                    "blocks": [
                        {"id": "one", "title": "One", "url": "https://example.com/1"}
                    ],
                },
                {"id": "more", "title": "More", "blocks": []},
            ],
            **extra,
        }
    )


def page_html(out: Path, page: str = "index.html") -> str:
    return (out / page).read_text(encoding="utf-8")


def head(out: Path, page: str = "index.html") -> str:
    return page_html(out, page).split("<head>\n", 1)[1].split("</head>", 1)[0]


# --- og:url without a share image ---------------------------------------------


def test_og_url_is_written_with_page_url_and_no_share_image(tmp_path: Path) -> None:
    out = tmp_path / "out"
    build_site(config(page={"url": ORIGIN}), out, today=TODAY)
    text = head(out)
    assert '<meta property="og:url" content="https://example.com/">' in text
    assert 'property="og:image"' not in text
    assert 'name="twitter:card"' not in text


def test_og_url_matches_canonical_on_every_ordinary_page(tmp_path: Path) -> None:
    out = tmp_path / "out"
    build_site(config(page={"url": ORIGIN}), out, today=TODAY)
    for page, path in (("index.html", "/"), ("more/index.html", "/more/")):
        text = head(out, page)
        url = f'content="{ORIGIN}{path}"'
        assert f'<meta property="og:url" {url}>' in text, page
        assert f'<link rel="canonical" href="{ORIGIN}{path}">' in text, page


def test_og_url_absent_without_page_url(tmp_path: Path) -> None:
    out = tmp_path / "out"
    build_site(config(), out, today=TODAY)
    assert 'property="og:url"' not in head(out)
    assert 'rel="canonical"' not in head(out)


# --- the noindex opt-in ---------------------------------------------------------


def test_default_build_is_indexable_and_writes_no_robots_file(tmp_path: Path) -> None:
    out = tmp_path / "out"
    build_site(config(page={"url": ORIGIN}), out, today=TODAY)
    assert NOINDEX not in page_html(out, "index.html")
    assert NOINDEX not in page_html(out, "more/index.html")
    assert not (out / "robots.txt").exists()


def test_noindex_opt_in_marks_every_ordinary_page(tmp_path: Path) -> None:
    out = tmp_path / "out"
    build_site(config(page={"url": ORIGIN, "noindex": True}), out, today=TODAY)
    pages = sorted(str(p.relative_to(out)) for p in out.rglob("*.html"))
    assert "index.html" in pages and "more/index.html" in pages
    for page in pages:
        assert page_html(out, page).count(NOINDEX) == 1, page


def test_noindex_opt_in_writes_a_disallow_all_robots_file(tmp_path: Path) -> None:
    out = tmp_path / "out"
    build_site(config(page={"url": ORIGIN, "noindex": True}), out, today=TODAY)
    robots = (out / "robots.txt").read_text(encoding="ascii").splitlines()
    assert "User-agent: *" in robots
    assert "Disallow: /" in robots
    assert "Allow: /" not in robots


def test_noindex_opt_in_keeps_the_configured_block_list(tmp_path: Path) -> None:
    out = tmp_path / "out"
    build_site(
        config(
            page={"url": ORIGIN, "noindex": True},
            robots={"block": ["ExampleBot"]},
        ),
        out,
        today=TODAY,
    )
    text = (out / "robots.txt").read_text(encoding="ascii")
    assert "User-agent: ExampleBot\nDisallow: /" in text
    assert "User-agent: *\nDisallow: /" in text
    assert "Allow: /" not in text.replace("Disallow: /", "")


def test_noindex_flag_refuses_a_non_boolean(tmp_path: Path) -> None:
    with pytest.raises(
        ValidationError, match=r"must be true or false \[type=bool_type\]"
    ):
        config(page={"url": ORIGIN, "noindex": "yes"})


def test_noindex_flag_defaults_to_off() -> None:
    assert config().page.noindex is False
