# SPDX-License-Identifier: Apache-2.0
"""Social preview and platform head metadata (#985)."""

from __future__ import annotations

import copy
import json
import os
import re
import shutil
import subprocess
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from head_golden import render_all
from pydantic import ValidationError
from test_kit_build import gated_doc
from test_spoke_pages import raw as spoke_raw

from assetpaths import asset, png
from reach_around.config import SiteConfig
from reach_around.config.pathlimits import MAX_LEAF_BYTES
from reach_around.schema import render_schema
from reach_around.site.build import build_site
from reach_around.site.kit import GATED_FILE
from reach_around.site.theme import (
    IMAGE_PATH_PATTERN,
    TRAILING_DOT_PATTERN,
    check_image_path,
    check_license_path,
    device_name_pattern,
    has_device_name_part,
    has_trailing_dot_part,
)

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
    # The message names the config key only, never the value (#999).
    with pytest.raises(ValueError, match=r"creator\.share_image") as caught:
        build_site(
            config({"share_image": "missing.png"}),
            tmp_path / "out",
            today=TODAY,
            assets_dir=tmp_path,
        )
    assert "missing.png" not in str(caught.value)


@pytest.mark.parametrize("key", ["share_image", "apple_touch_icon"])
def test_head_images_refuse_a_bad_file_type(tmp_path: Path, key: str) -> None:
    (tmp_path / "image.txt").write_bytes(png(key))
    with pytest.raises(ValidationError, match=key):
        config({key: "image.txt"})


@pytest.mark.parametrize("value", ["red", "#12", "#12345g", "rgb(1 2 3)"])
def test_theme_color_refuses_non_hex_values(value: str) -> None:
    with pytest.raises(ValidationError, match="theme_color"):
        config({"theme_color": value})


@pytest.mark.parametrize("name", ["classic", "sections", "stack"])
def test_unset_share_keys_leave_the_whole_output_identical_to_main(
    name: str, tmp_path: Path
) -> None:
    # Goldens were captured from origin/main (see head_golden.py): every file the
    # build writes, byte for byte, for the classic, sections and stack hub+spoke
    # fixtures with no share key set. A share block that leaks in changes a hash.
    # A page.url build gains one og:url line (#343): the stack golden's two pages
    # were re-captured for it; the diff was that line and nothing else.
    golden = json.loads(
        (Path(__file__).parent / "golden_empty_head" / f"{name}.json").read_text(
            encoding="utf-8"
        )
    )
    assert golden, name
    assert render_all(tmp_path)[name] == golden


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


# --- pages that must never carry a share card (#990 review) --------------------

ORIGIN = "https://example.com"
CARD = re.compile(r'property="og:|name="twitter:')
PRIVATE_NOTE = "Private Kit Description"


def kit_site(tmp_path: Path, **extra: Any) -> tuple[Path, Path]:
    (tmp_path / "share.png").write_bytes(png("share"))
    out, gated = tmp_path / "out", tmp_path / "gated"
    cfg = config(
        {"share_image": "share.png", "description": PRIVATE_NOTE},
        page={"url": ORIGIN},
        features={"kit_gate": True},
        privacy={"controller_name": "Example Creator", "contact": "example.com/c"},
        kit=gated_doc(),
        **extra,
    )
    build_site(cfg, out, today=TODAY, assets_dir=tmp_path, gated_out=gated)
    return out, gated


def test_the_kit_page_and_its_retry_page_carry_no_share_card(tmp_path: Path) -> None:
    out, _ = kit_site(tmp_path)
    for page in ("kit/index.html", "kit/retry/index.html"):
        text = head(out, page)
        assert "<title>" in text, page
        assert not CARD.search(text), page


def test_the_gated_kit_page_carries_no_share_card(tmp_path: Path) -> None:
    _, gated = kit_site(tmp_path)
    text = head(gated, str(GATED_FILE))
    assert 'content="noindex"' in text
    assert not CARD.search(text)


def test_the_404_page_carries_no_share_card(tmp_path: Path) -> None:
    out, _ = kit_site(tmp_path)
    text = head(out, "404.html")
    assert 'content="noindex"' in text
    assert not CARD.search(text)


def test_pin_the_beacon_frame_page_has_no_share_card_today(tmp_path: Path) -> None:
    """A pin, not a guard of base.html: the frame page does not extend base.html.

    It fails if the frame ever gains a card, but it passes with the base.html
    shareable guard removed. That guard is covered by the pages that do extend it.
    """
    (tmp_path / "share.png").write_bytes(png("share"))
    out = tmp_path / "out"
    cfg = config(
        {"share_image": "share.png"},
        page={"url": ORIGIN},
        analytics={
            "turnstile_beacon": True,
            "beacon_token": True,
            "turnstile_site_key": "1x00000000000000000000AA",
        },
    )
    build_site(cfg, out, today=TODAY, assets_dir=tmp_path)
    html = (out / "e-frame" / "index.html").read_text(encoding="utf-8")
    assert 'content="noindex, nofollow"' in html
    assert not CARD.search(html)


def test_any_page_that_is_not_marked_shareable_gets_no_card(tmp_path: Path) -> None:
    # The central rule: the tags need shareable=True, noindex or not. The support
    # and privacy pages do not pass it, so they carry no card either.
    (tmp_path / "share.png").write_bytes(png("share"))
    out = tmp_path / "out"
    cfg = config(
        {"share_image": "share.png"},
        page={"url": ORIGIN},
        support={
            "title": "Support",
            "blocks": [
                {
                    "id": "pay",
                    "coins": [
                        {
                            "coin": "btc",
                            "address": "bc1qexampleexampleexampleexampleexample",
                        }
                    ],
                }
            ],
        },
        privacy={"controller_name": "Example Creator", "contact": "example.com/c"},
    )
    build_site(cfg, out, today=TODAY, assets_dir=tmp_path)
    for page in ("support/index.html", "privacy/index.html"):
        assert not CARD.search(head(out, page)), page


def test_ordinary_pages_still_get_the_card(tmp_path: Path) -> None:
    (tmp_path / "share.png").write_bytes(png("share"))
    classic = tmp_path / "classic"
    cfg = config({"share_image": "share.png"}, page={"url": ORIGIN})
    build_site(cfg, classic, today=TODAY, assets_dir=tmp_path)
    sections = tmp_path / "sections"
    cfg = config(
        {"share_image": "share.png"}, page={"url": ORIGIN}, page_layout="sections"
    )
    build_site(cfg, sections, today=TODAY, assets_dir=tmp_path)
    stack = tmp_path / "stack"
    data = copy.deepcopy(spoke_raw())
    data["creator"]["share_image"] = "share.png"
    build_site(SiteConfig.model_validate(data), stack, today=TODAY, assets_dir=tmp_path)
    pages = [
        (classic, "index.html"),
        (classic, "more/index.html"),
        (sections, "index.html"),
        (stack, "index.html"),
        (stack, "gear/index.html"),
    ]
    for out, page in pages:
        text = head(out, page)
        assert 'property="og:title"' in text, (out.name, page)
        assert 'name="twitter:card"' in text, (out.name, page)


# --- schema and runtime agree on the local-image fields ------------------------

GOOD_IMAGES = ["a.png", "media/Share.PNG", "a/b-c_d.9/e.jpeg", "x.webp", "x.avif"]
BAD_IMAGES = [
    "https://evil.example/icon.png",
    "//evil.example/a.png",
    "../outside/secret.png",
    "/abs/a.png",
    "a/../b.png",
    "a\\b.png",
    "a.txt",
    "a",
    "",
    ".hidden.png",
    "a b.png",
    "a.png\n",
    "a/" * 600 + "a.png",
]


LONG_LEAF = "a" * 245 + ".png"
# The longest leaf the runtime takes is MAX_LEAF_BYTES; one byte more is refused. Both
# sides are pinned at the root (no folder), derived from the limit, so an off-by-one
# clause in the schema goes red on the accepted side and on the refused side.
_LEAF_SUFFIX = ".png"
LEAF_AT_LIMIT = "a" * (MAX_LEAF_BYTES - len(_LEAF_SUFFIX)) + _LEAF_SUFFIX
LEAF_JUST_OVER = "a" * (MAX_LEAF_BYTES + 1 - len(_LEAF_SUFFIX)) + _LEAF_SUFFIX
GOOD_IMAGES += [LEAF_AT_LIMIT]
BAD_IMAGES += [
    LEAF_JUST_OVER,
    "static/a.png",
    "STATIC/a.png",
    "Static/sub/a.PNG",
    "privacy/a.png",
    "PRIVACY/a.png",
    "Privacy/a.png",
    "static/sub/a.png",
    # Windows strips trailing dots and spaces from a part: these alias static/ and
    # privacy/, and a part that ends in a dot is refused anywhere in the path.
    "static./a.png",
    "static.../a.png",
    "privacy./a.png",
    "STATIC./a.png",
    "media/static./a.png",
    "media./a.png",
    "media/a./b.png",
    "media/a.png.",
    # Windows device names are reserved in any folder and with any extension.
    "CON.png",
    "media/NUL.jpg",
    "COM1/a.png",
    "media/LPT1/a.svg",
    "aux.jpeg",
    "Prn.png",
    "com9.png",
    "LPT9/a.png",
    "con.tar.png",
    "media/Con/x.png",
    LONG_LEAF,
]
# Values only the trailing-dot clause of the published schema refuses.
TRAILING_DOT_INPUTS = [
    "static./a.png",
    "static.../a.png",
    "privacy./a.png",
    "STATIC./a.png",
    "media/static./a.png",
    "media./a.png",
    "media/a./b.png",
]
# Values only the device-name clause of the published schema refuses.
DEVICE_INPUTS = [
    "CON.png",
    "media/NUL.jpg",
    "COM1/a.png",
    "media/LPT1/a.svg",
    "aux.jpeg",
    "Prn.png",
    "com9.png",
    "LPT9/a.png",
    "con.tar.png",
    "media/Con/x.png",
]
GOOD_IMAGES += [
    "media/" + "a" * 230 + ".png",
    "staticx/a.png",
    "media/static/a.png",
    "media/static-banner.png",
    "media/privacy.png",
    "privacy.png",
    "a.b.png",
    "media/a.b/c.png",
    "console.png",
    "nul-icon.png",
    "com10.png",
    "media/aux-banner.png",
    "a.con.png",
    "media/lpt.png",
    "comx/a.png",
    # Only COM1-COM9 and LPT1-LPT9 are reserved names.
    "com0.png",
    "media/LPT0/a.png",
]


@pytest.mark.parametrize("value", TRAILING_DOT_INPUTS + ["a /b.png", "a./b", "a. "])
def test_the_helper_flags_a_part_that_ends_in_a_dot_or_space(value: str) -> None:
    assert has_trailing_dot_part(value)


@pytest.mark.parametrize(
    "value", ["media/static/a.png", "a.b.png", "privacy.png", "media/a.b/c.png", "a"]
)
def test_the_helper_leaves_inner_dots_alone(value: str) -> None:
    assert not has_trailing_dot_part(value)


@pytest.mark.parametrize("value", TRAILING_DOT_INPUTS)
def test_the_path_checks_refuse_a_part_that_ends_in_a_dot(value: str) -> None:
    with pytest.raises(ValueError):
        check_image_path(value)
    with pytest.raises(ValueError):
        check_license_path(value.replace(".png", ".txt"))


@pytest.mark.parametrize("value", DEVICE_INPUTS + ["x/COM5", "a/prn.b/c"])
def test_the_helper_flags_a_device_name_part(value: str) -> None:
    assert has_device_name_part(value)


@pytest.mark.parametrize(
    "value", ["console.png", "nul-icon.png", "com10.png", "a.con.png", "media/com"]
)
def test_the_helper_leaves_similar_names_alone(value: str) -> None:
    assert not has_device_name_part(value)


@pytest.mark.parametrize("value", DEVICE_INPUTS)
def test_the_path_checks_refuse_a_device_name_part(value: str) -> None:
    with pytest.raises(ValueError, match="device name"):
        check_image_path(value)
    ext = value.rsplit(".", 1)[-1]
    with pytest.raises(ValueError, match="device name"):
        check_license_path(value[: -len(ext)] + "txt")


def test_the_device_pattern_is_built_from_the_one_list() -> None:
    pattern = device_name_pattern()
    assert "(?!" not in pattern and "(?<" not in pattern
    assert pattern.count("[cC][oO][mM]") == 9
    assert pattern.count("[lL][pP][tT]") == 9


AVATAR_BAD = [v for v in BAD_IMAGES if "://" not in v and not v.startswith("//")]


def avatar_branch() -> dict[str, Any]:
    return image_branch("avatar")


def avatar_runtime(value: str) -> bool:
    try:
        config({"avatar": value})
    except ValidationError:
        return False
    return True


def test_the_avatar_schema_matches_the_runtime_for_local_files() -> None:
    branch = avatar_branch()
    for value in GOOD_IMAGES:
        assert avatar_runtime(value) and schema_accepts(branch, value), value
    for value in AVATAR_BAD:
        assert not avatar_runtime(value), value
        assert not schema_accepts(branch, value), value
    assert {"static./a.png", "Static/sub/a.PNG", "CON.png"} <= set(AVATAR_BAD)


AVATAR_REMOTE_BAD = [
    "x://../static/a.png",
    "//static/a.png",
    "a://static./b.png",
    "https://example.test/a.png\n",
    "http://example.test/a.png",
    "https://user:secret@example.test/a.png",
    "https://public@secret@example.test/a.png",
    "https://example.test:99999/a.png",
    # Port rule: 1 to 65535, no empty port, no leading zero (schema == runtime).
    "https://example.test:",
    "https://example.test:/a.png",
    "https://example.test:0443/a.png",
    "https://example.test:00080",
    "https://example.test:000000/a.png",
    "https://example.test:0",
    "https://example.test:65536",
    "https://:443/a.png",
    "https:///a.png",
    "https://exa mple.test/a.png",
    "https://example.test/a\x00.png",
    "https://example.test/a\u00a0b.png",
    "ftp://example.test/a.png",
    # A bracketed IP literal is refused: a regex cannot check IPv6 syntax.
    "https://[::::]/a.png",
    "https://[127.0.0.1]/a.png",
    "https://[...]/a.png",
    "https://[::1]/a.png",
    "https://[::1]:8080/a.png",
]
AVATAR_REMOTE_GOOD = [
    "https://example.test/a.png",
    "https://example.test:1",
    "https://example.test:80",
    "https://example.test:443",
    "https://example.test:8443/a.png",
    "https://example.test:65535",
    "https://cdn.example.test:8443/a/b.jpg?x=1#frag",
    "HTTPS://Example.test/A.png",
    # A remote URL is not a local path: these parts are fine in a URL.
    "https://example.test/static./a.png",
    "https://example.test/CON.png",
    "https://example.test/a@b.png",
    "https://example.test",
]


def test_the_avatar_remote_branch_states_the_runtime_rule() -> None:
    branch = avatar_branch()
    for value in AVATAR_REMOTE_GOOD:
        assert avatar_runtime(value) and schema_accepts(branch, value), value
    for value in AVATAR_REMOTE_BAD:
        assert not avatar_runtime(value), value
        assert not schema_accepts(branch, value), value


def test_ecmascript_regexp_states_the_avatar_remote_rule() -> None:
    node = shutil.which("node")
    if node is None:
        if os.environ.get("CI"):
            pytest.fail("node is required in CI for the ECMAScript pattern check")
        pytest.skip("node is not installed; the ECMAScript dialect was not run")
    done = subprocess.run(  # noqa: S603 - fixed argv: node reading a fixed script
        [node, "-e", NODE_CHECK],
        input=json.dumps([avatar_branch(), AVATAR_REMOTE_BAD + AVATAR_REMOTE_GOOD]),
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    assert set(json.loads(done.stdout)) == set(AVATAR_REMOTE_GOOD)


def test_the_avatar_still_takes_a_remote_https_url() -> None:
    branch = avatar_branch()
    for value in ["https://example.com/me.png", "https://cdn.example.com/a/b.jpg?x=1"]:
        assert avatar_runtime(value) and schema_accepts(branch, value), value
    assert not avatar_runtime("http://example.com/me.png")


def test_the_avatar_parity_check_goes_red_when_its_clauses_are_removed() -> None:
    real = avatar_branch()
    local = next(b for b in real["anyOf"] if b["pattern"] == IMAGE_PATH_PATTERN)
    for name, marker in (
        ("trailing", TRAILING_DOT_PATTERN),
        ("device", device_name_pattern()),
    ):
        loose = copy.deepcopy(real)
        for b in loose["anyOf"]:
            if "anyOf" in b.get("not", {}):
                b["not"]["anyOf"] = [
                    n for n in b["not"]["anyOf"] if n["pattern"] != marker
                ]
        assert len(local["not"]["anyOf"]) == 5, name
        gaps = {v for v in AVATAR_BAD if schema_accepts(loose, v)}
        wanted = TRAILING_DOT_INPUTS if name == "trailing" else DEVICE_INPUTS
        assert gaps == set(wanted), name


def image_branch(key: str) -> dict[str, Any]:
    props = json.loads(render_schema())["$defs"]["Creator"]["properties"][key]
    found = next(b for b in props["anyOf"] if b.get("type") == "string")
    assert isinstance(found, dict)
    return found


def schema_accepts(branch: dict[str, Any], value: str) -> bool:
    """Evaluate the schema keywords the image fields use, patterns UNMODIFIED.

    Python's ``re`` is what a Python JSON Schema validator uses, so ``$`` here
    also matches before a final newline, as it does there. The published schema
    must reject such a value through its own ``not``, not through this helper.
    """

    def ok(node: dict[str, Any]) -> bool:
        if "maxLength" in node and len(value) > node["maxLength"]:
            return False
        if "pattern" in node and re.search(node["pattern"], value) is None:
            return False
        if "not" in node and ok(node["not"]):
            return False
        if "anyOf" in node and not any(ok(n) for n in node["anyOf"]):
            return False
        return True

    return ok(branch)


def schema_gaps(branch: dict[str, Any]) -> list[str]:
    """The BAD_IMAGES the schema accepts (empty when it matches the runtime)."""
    return [v for v in BAD_IMAGES if schema_accepts(branch, v)]


@pytest.mark.parametrize("key", ["favicon", "share_image", "apple_touch_icon"])
def test_schema_and_runtime_agree_on_the_head_images(key: str) -> None:
    branch = image_branch(key)
    assert branch["maxLength"] == 1024

    def runtime(value: str) -> bool:
        try:
            config({key: value})
        except ValidationError:
            return False
        return True

    for value in GOOD_IMAGES:
        assert runtime(value) and schema_accepts(branch, value), value
    for value in BAD_IMAGES:
        assert not runtime(value), value
    assert schema_gaps(branch) == []


NODE_CHECK = """
const [branch, values] = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const ok = (n, v) => {
  if ('maxLength' in n && [...v].length > n.maxLength) return false;
  if ('pattern' in n && !new RegExp(n.pattern, 'u').test(v)) return false;
  if ('not' in n && ok(n.not, v)) return false;
  if ('anyOf' in n && !n.anyOf.some((m) => ok(m, v))) return false;
  return true;
};
console.log(JSON.stringify(values.filter((v) => ok(branch, v))));
"""


@pytest.mark.parametrize("key", ["favicon", "share_image", "apple_touch_icon"])
def test_ecmascript_regexp_agrees_with_the_published_patterns(key: str) -> None:
    # A second, labelled check: the emitted patterns run through Node's RegExp
    # (the dialect JSON Schema specifies), unmodified.
    node = shutil.which("node")
    if node is None:
        if os.environ.get("CI"):
            pytest.fail("node is required in CI for the ECMAScript pattern check")
        pytest.skip("node is not installed; the ECMAScript dialect was not run")
    branch = image_branch(key)
    done = subprocess.run(  # noqa: S603 - fixed argv: node reading a fixed script
        [node, "-e", NODE_CHECK],
        input=json.dumps([branch, BAD_IMAGES + GOOD_IMAGES]),
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    accepted = set(json.loads(done.stdout))
    assert accepted == set(GOOD_IMAGES)


@pytest.mark.parametrize("key", ["favicon", "share_image", "apple_touch_icon"])
def test_ecmascript_regexp_refuses_every_trailing_dot_alias(key: str) -> None:
    check_node_refuses(image_branch(key), TRAILING_DOT_INPUTS + DEVICE_INPUTS)


def check_node_refuses(branch: dict[str, Any], bad: list[str]) -> None:
    """Run ``bad`` plus known-good values through Node's RegExp (CI: no skip)."""
    node = shutil.which("node")
    if node is None:
        if os.environ.get("CI"):
            pytest.fail("node is required in CI for the ECMAScript pattern check")
        pytest.skip("node is not installed; the ECMAScript dialect was not run")
    good = ["media/static/a.png", "a.b.png", "console.png", "a.con.png", "com10.png"]
    done = subprocess.run(  # noqa: S603 - fixed argv: node reading a fixed script
        [node, "-e", NODE_CHECK],
        input=json.dumps([branch, [*bad, "media/a.png.", *good]]),
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    assert set(json.loads(done.stdout)) == set(good)


@pytest.mark.parametrize("value", [*DEVICE_INPUTS, *TRAILING_DOT_INPUTS])
def test_ecmascript_regexp_refuses_the_avatar_aliases(value: str) -> None:
    check_node_refuses(avatar_branch(), [value])


def test_ecmascript_regexp_takes_a_remote_avatar() -> None:
    node = shutil.which("node")
    if node is None:
        if os.environ.get("CI"):
            pytest.fail("node is required in CI for the ECMAScript pattern check")
        pytest.skip("node is not installed; the ECMAScript dialect was not run")
    url = "https://example.com/me.png"
    done = subprocess.run(  # noqa: S603 - fixed argv: node reading a fixed script
        [node, "-e", NODE_CHECK],
        input=json.dumps([avatar_branch(), [url, "Static/a.png"]]),
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    assert json.loads(done.stdout) == [url]


@pytest.mark.parametrize("key", ["favicon", "share_image", "apple_touch_icon"])
def test_the_parity_check_goes_red_on_a_loosened_real_schema(key: str) -> None:
    # Mutate the REAL published schema; the same check must then find gaps.
    real = image_branch(key)
    assert schema_gaps(real) == []
    loose = copy.deepcopy(real)
    loose["pattern"] = ".*"
    assert schema_gaps(loose)
    no_reserved = copy.deepcopy(real)
    no_reserved["not"]["anyOf"] = [
        n for n in no_reserved["not"]["anyOf"] if not n["pattern"].startswith("^(?:")
    ]
    assert {
        "static/a.png",
        "STATIC/a.png",
        "Static/sub/a.PNG",
        "privacy/a.png",
        "PRIVACY/a.png",
        "Privacy/a.png",
    } <= set(schema_gaps(no_reserved))
    # Put back only the OLD case-sensitive pattern: exactly the mixed-case values
    # slip through, so this fails when the case fix is removed.
    lower_only = copy.deepcopy(real)
    for n in lower_only["not"]["anyOf"]:
        if n["pattern"].startswith("^(?:"):
            assert n["pattern"] != "^(?:privacy|static)/"
            n["pattern"] = "^(?:privacy|static)/"
    assert set(schema_gaps(lower_only)) == {
        "STATIC/a.png",
        "Static/sub/a.PNG",
        "PRIVACY/a.png",
        "Privacy/a.png",
    }
    no_leaf = copy.deepcopy(real)
    # Find the leaf clause by its shape, not by its digits, so a changed limit still
    # counts as the leaf clause and the boundary value below must be the one that fails.
    no_leaf["not"]["anyOf"] = [
        n
        for n in no_leaf["not"]["anyOf"]
        if re.fullmatch(r"\[\^/\]\{\d+\}\$", n["pattern"]) is None
    ]
    assert len(no_leaf["not"]["anyOf"]) == len(real["not"]["anyOf"]) - 1
    assert {LONG_LEAF, LEAF_JUST_OVER} <= set(schema_gaps(no_leaf))
    no_device = copy.deepcopy(real)
    no_device["not"]["anyOf"] = [
        n for n in no_device["not"]["anyOf"] if n["pattern"] != device_name_pattern()
    ]
    assert len(no_device["not"]["anyOf"]) == len(real["not"]["anyOf"]) - 1
    assert set(schema_gaps(no_device)) == set(DEVICE_INPUTS)
    no_dot = copy.deepcopy(real)
    no_dot["not"]["anyOf"] = [
        n for n in no_dot["not"]["anyOf"] if n["pattern"] != TRAILING_DOT_PATTERN
    ]
    assert len(no_dot["not"]["anyOf"]) == len(real["not"]["anyOf"]) - 1
    # Only the trailing-dot clause is gone: exactly its values slip through.
    assert set(schema_gaps(no_dot)) == set(TRAILING_DOT_INPUTS)
    no_newline = copy.deepcopy(real)
    no_newline["not"]["anyOf"] = [
        n for n in no_newline["not"]["anyOf"] if "\\n" not in n["pattern"]
    ]
    assert "a.png\n" in schema_gaps(no_newline)
    no_cap = copy.deepcopy(real)
    del no_cap["maxLength"]
    assert schema_gaps(no_cap)
