# SPDX-License-Identifier: Apache-2.0
"""``reach-around parity``: built HTML against an owner-supplied link export.

Every fixture here is synthetic. Output must show counts and ids only, never a
URL or a label, so each test plants a sentinel host and checks it stays out.
"""

from __future__ import annotations

import csv
import json
import os
import re
from collections.abc import Sequence
from datetime import date
from pathlib import Path

import pytest
import yaml

from reach_around.cli import main
from reach_around.config.models import load_site_config
from reach_around.linkparity import Report, render
from reach_around.site.build import build_site

SENTINEL = "sentinel-7c1e.example"

Link = tuple[str, str]  # (url, label)


def anchor_social(url: str, label: str) -> str:
    return (
        f'<li><a class="social" href="{url}" rel="noopener noreferrer">'
        f'<span class="icon icon-x" aria-hidden="true"></span>'
        f'<span class="sr-only">{label}</span></a></li>'
    )


def anchor_link(
    url: str,
    label: str,
    ident: str | None = None,
    *,
    affiliate: bool = False,
) -> str:
    track = f' ping="/e/c/{ident}" data-link-id="{ident}"' if ident else ""
    rel = "sponsored noopener noreferrer" if affiliate else "noopener noreferrer"
    return (
        f'<li class="block block-link"><a class="link" href="{url}"{track} '
        f'rel="{rel}"><span class="link-text">'
        f'<span class="link-title">{label}</span>'
        f'<span class="link-subtitle">ignored subtitle</span></span></a></li>'
    )


def page(
    *,
    socials: Sequence[Link] = (),
    links: Sequence[Link] = (),
    profile: Link | None = None,
    ids: bool = False,
    affiliate_indices: Sequence[int] = (),
    disclosure: str | None = None,
    copyright_line: str | None = None,
    body_attrs: str = "",
) -> str:
    aff = set(affiliate_indices)
    soc = "".join(anchor_social(u, t) for u, t in socials)
    lnk = "".join(
        anchor_link(u, t, f"id{i}" if ids else None, affiliate=(i in aff))
        for i, (u, t) in enumerate(links)
    )
    prof = (
        f'<a class="profile-button" id="kit" href="{profile[0]}" '
        f'rel="noopener noreferrer">{profile[1]}</a>'
        if profile
        else ""
    )
    disc = f'<p class="disclosure">{disclosure}</p>' if disclosure is not None else ""
    copy = (
        f'<p class="disclosure copyright">{copyright_line}</p>'
        if copyright_line is not None
        else ""
    )
    return (
        f"<!DOCTYPE html><html><body{body_attrs}>"
        '<a class="skip-link" href="#content">Skip</a>'
        '<main id="content"><nav class="tabs"><ul>'
        '<li><a href="./" aria-current="page">Start</a></li>'
        '<li><a href="./more/">More</a></li></ul></nav>'
        f'<header><ul class="socials">{soc}</ul></header>'
        f'<ul class="blocks">{lnk}</ul>{prof}'
        f'<footer>{disc}{copy}<a href="privacy/">Privacy</a>'
        '<a href="https://credit.example/">Built with</a></footer>'
        "</main></body></html>"
    )


def write_site(
    root: Path,
    pages: dict[str, str] | None = None,
    *,
    socials: Sequence[Link] = (),
    links: Sequence[Link] = (),
    profile: Link | None = None,
    ids: bool = False,
) -> Path:
    site = root / "site"
    if pages is None:
        pages = {"": page(socials=socials, links=links, profile=profile, ids=ids)}
    for rel, html in pages.items():
        target = site / rel / "index.html"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(html, encoding="utf-8")
    return site


def write_json(root: Path, rows: list[Link], name: str = "export.json") -> Path:
    path = root / name
    data = [{"url": u, "label": t} for u, t in rows]
    path.write_text(json.dumps({"links": data}), encoding="utf-8")
    return path


def write_csv(root: Path, rows: list[Link], name: str = "export.csv") -> Path:
    path = root / name
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["url", "label"])
        w.writerows(rows)
    return path


def run(
    capsys: pytest.CaptureFixture[str], site: Path, export: Path, *extra: str
) -> tuple[int, str, str]:
    code = main(["parity", "--site", str(site), "--expected", str(export), *extra])
    out = capsys.readouterr()
    return code, out.out, out.err


A: Link = (f"https://{SENTINEL}/a", "Alpha")
B: Link = (f"https://{SENTINEL}/b", "Beta")
C: Link = (f"https://{SENTINEL}/c", "Gamma")
S: Link = (f"https://social.{SENTINEL}/me", "Social One")


def no_leak(*texts: str) -> None:
    for text in texts:
        assert SENTINEL not in text
        assert "Alpha" not in text and "Beta" not in text and "Gamma" not in text


def test_parity_exit_0(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    site = write_site(tmp_path, socials=[S], links=[A, B], profile=C)
    code, out, err = run(capsys, site, write_json(tmp_path, [S, A, B, C]))
    assert code == 0, out + err
    assert "parity" in out.lower()
    assert "matched: 4" in out
    no_leak(out, err)


def test_csv_input_works(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    site = write_site(tmp_path, links=[A, B])
    code, out, _ = run(capsys, site, write_csv(tmp_path, [A, B]))
    assert code == 0, out


def test_missing_link(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    site = write_site(tmp_path, links=[A])
    code, out, err = run(capsys, site, write_json(tmp_path, [A, B]))
    assert code == 1
    assert "missing: 1" in out
    assert "export#2" in out
    no_leak(out, err)


def test_extra_link(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    site = write_site(tmp_path, links=[A, B], ids=True)
    code, out, err = run(capsys, site, write_json(tmp_path, [A]))
    assert code == 1
    assert "extra: 1" in out
    assert "page#1:link#2" in out  # generated synthetic ref, never raw data-link-id
    assert "id1" not in out + err
    no_leak(out, err)


def test_changed_label(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    site = write_site(tmp_path, links=[(A[0], "Alpha Renamed")])
    code, out, err = run(capsys, site, write_json(tmp_path, [A]))
    assert code == 1
    assert "changed label: 1" in out
    assert "missing" not in out.replace("missing: 0", "")
    no_leak(out, err)


def test_changed_target(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    site = write_site(tmp_path, links=[(f"https://{SENTINEL}/new", "Alpha")])
    code, out, err = run(capsys, site, write_json(tmp_path, [A]))
    assert code == 1
    assert "changed target: 1" in out
    no_leak(out, err)


def test_redirect_only_match(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    new = (f"https://{SENTINEL}/new", "Alpha")
    site = write_site(tmp_path, links=[new])
    export = write_json(tmp_path, [A])
    redirects = tmp_path / "redirects.csv"
    redirects.write_text(f"from,to\n{A[0]},{new[0]}\n", encoding="utf-8")
    code, out, err = run(capsys, site, export, "--redirects", str(redirects))
    assert code == 1
    assert "redirect only: 1" in out
    assert "changed target" not in out.replace("changed target: 0", "")
    no_leak(out, err)
    code, out, _ = run(
        capsys, site, export, "--redirects", str(redirects), "--accept-redirects"
    )
    assert code == 0, out
    assert "redirect only: 1" in out


def test_redirect_map_works_in_either_direction(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    new = (f"https://{SENTINEL}/new", "Alpha")
    site = write_site(tmp_path, links=[A])
    redirects = tmp_path / "redirects.json"
    redirects.write_text(json.dumps([{"from": new[0], "to": A[0]}]), encoding="utf-8")
    code, out, _ = run(
        capsys,
        site,
        write_json(tmp_path, [new]),
        "--redirects",
        str(redirects),
        "--accept-redirects",
    )
    assert code == 0, out


def test_duplicate_in_built(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    site = write_site(tmp_path, links=[A, A])
    code, out, err = run(capsys, site, write_json(tmp_path, [A]))
    assert code == 1
    assert "duplicate in site: 1" in out
    assert "extra" not in out.replace("extra: 0", "")
    no_leak(out, err)


def test_duplicate_in_export(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    site = write_site(tmp_path, links=[A])
    code, out, err = run(capsys, site, write_json(tmp_path, [A, A]))
    assert code == 1
    assert "duplicate in export: 1" in out
    no_leak(out, err)


def test_matching_duplicates_are_parity(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    site = write_site(tmp_path, links=[A, A])
    code, out, _ = run(capsys, site, write_json(tmp_path, [A, A]))
    assert code == 0, out


def test_reordered(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    site = write_site(tmp_path, links=[B, A])
    export = write_json(tmp_path, [A, B])
    code, out, _ = run(capsys, site, export)
    assert code == 1
    assert "reordered: 1" in out
    code, out, _ = run(capsys, site, export, "--ignore-order")
    assert code == 0, out


def test_normalization_ignores_tracking_case_fragment(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    built = (f"https://{SENTINEL.upper()}:443/a?utm_source=x&keep=1#top", "Alpha")
    expected = (f"HTTPS://{SENTINEL}/a?keep=1&fbclid=zz", "  alpha ")
    site = write_site(tmp_path, links=[built])
    code, out, _ = run(capsys, site, write_json(tmp_path, [expected]))
    assert code == 0, out


def test_root_path_equivalence(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    site = write_site(tmp_path, links=[(f"https://{SENTINEL}", "Home")])
    code, out, _ = run(
        capsys, site, write_json(tmp_path, [(f"https://{SENTINEL}/", "Home")])
    )
    assert code == 0, out


def test_out_of_scope_anchors_are_ignored(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # skip link, tab bar, privacy link and credit link are in page() already
    site = write_site(tmp_path, links=[A])
    code, out, _ = run(capsys, site, write_json(tmp_path, [A]))
    assert code == 0, out
    assert "extra: 0" in out


def test_internal_tab_targets_are_resolved_and_matched(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    html = page(links=[A]).replace(
        '<ul class="blocks">',
        '<ul class="blocks"><li><a class="link" href="./more/"><span '
        'class="link-title">Contact</span></a></li>',
    )
    site = write_site(tmp_path, {"": html, "more": page(links=[B])})
    code, out, err = run(
        capsys, site, write_json(tmp_path, [("tab:more", "Contact"), A, B])
    )
    assert code == 0, out + err
    assert "internal targets: 1" in out
    assert "matched: 3" in out
    no_leak(out, err)


def test_internal_tab_target_omitted_from_export_is_not_skipped(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    html = page(links=[A]).replace(
        '<ul class="blocks">',
        '<ul class="blocks"><li><a class="link" href="./more/"><span '
        'class="link-title">Contact</span></a></li>',
    )
    site = write_site(tmp_path, {"": html, "more": page(links=[B])})
    code, out, err = run(capsys, site, write_json(tmp_path, [A, B]))
    assert code == 1
    assert "extra: 1" in out
    no_leak(out, err)


def test_repeated_header_and_card_counted_once_across_tabs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pages = {
        "": page(socials=[S], links=[A], profile=C),
        "more": page(socials=[S], links=[B], profile=C),
    }
    site = write_site(tmp_path, pages)
    code, out, err = run(capsys, site, write_json(tmp_path, [S, A, C, B]))
    assert code == 0, out + err


def test_icon_row_missing_on_a_later_tab_is_a_difference(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pages = {
        "": page(socials=[S], links=[A]),
        "more": page(socials=[], links=[B]),
    }
    site = write_site(tmp_path, pages)
    code, out, _ = run(capsys, site, write_json(tmp_path, [S, A, B]))
    assert code == 1
    assert "icon row differs on 1 page" in out


# ---- exit 2: cannot tell -------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "",
        "not json",
        "[]",
        '{"links": []}',
        '{"links": {"a": 1}}',
        '[{"url": "https://x.example/"}]',
        '[{"label": "x"}]',
        '[{"url": "ftp://x.example/", "label": "x"}]',
        '[{"url": "javascript:alert(1)", "label": "x"}]',
        '[{"url": "https://x.example/", "label": ""}]',
        '[{"url": 5, "label": "x"}]',
        '["https://x.example/"]',
        '[{"url": "https://a.example/", "url": "https://b.example/", "label": "x"}]',
        "[" * 5000,
    ],
)
def test_malformed_json_is_exit_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], text: str
) -> None:
    site = write_site(tmp_path, links=[A])
    export = tmp_path / "bad.json"
    export.write_text(text, encoding="utf-8")
    code, out, err = run(capsys, site, export)
    assert code == 2
    assert "error" in err.lower()
    assert "Traceback" not in err
    no_leak(out, err)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "url\nhttps://x.example/\n",
        "url,label\n",
        "url,label\nhttps://x.example/\n",
        "url,label\nnot a url,x\n",
        "url,label\n,x\n",
        "url,label\nhttps://x.example/,x,extra\n",
    ],
)
def test_malformed_csv_is_exit_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], text: str
) -> None:
    site = write_site(tmp_path, links=[A])
    export = tmp_path / "bad.csv"
    export.write_text(text, encoding="utf-8")
    code, _, err = run(capsys, site, export)
    assert code == 2
    assert "error" in err.lower()


def test_malformed_error_does_not_echo_values(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    site = write_site(tmp_path, links=[A])
    export = tmp_path / "bad.csv"
    export.write_text(f"url,label\nftp://{SENTINEL}/x,Alpha\n", encoding="utf-8")
    code, out, err = run(capsys, site, export)
    assert code == 2
    assert "row 2" in err
    no_leak(out, err)


def test_unknown_extension_and_missing_file_are_exit_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    site = write_site(tmp_path, links=[A])
    odd = tmp_path / "export.txt"
    odd.write_text("x", encoding="utf-8")
    assert run(capsys, site, odd)[0] == 2
    assert run(capsys, site, tmp_path / "nope.json")[0] == 2


def test_oversized_export_is_exit_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    site = write_site(tmp_path, links=[A])
    export = tmp_path / "big.json"
    export.write_text(" " * (6 * 1024 * 1024), encoding="utf-8")
    assert run(capsys, site, export)[0] == 2


def test_missing_site_dir_is_exit_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, err = run(capsys, tmp_path / "nope", write_json(tmp_path, [A]))
    assert code == 2
    assert "error" in err.lower()


def test_site_without_pages_or_anchors_is_exit_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()
    assert run(capsys, empty, write_json(tmp_path, [A]))[0] == 2
    site = write_site(tmp_path, {"": "<html><body><p>nothing</p></body></html>"})
    code, _, err = run(capsys, site, write_json(tmp_path, [A]))
    assert code == 2  # zero anchors found: the parser is probably stale
    assert "error" in err.lower()


def test_symlinked_page_is_not_followed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    site = write_site(tmp_path, links=[A])
    secret = tmp_path / "outside.html"
    secret.write_text(page(links=[B]), encoding="utf-8")
    (site / "linked").mkdir()
    (site / "linked" / "index.html").symlink_to(secret)
    code, out, err = run(capsys, site, write_json(tmp_path, [A]))
    assert code == 2
    assert "Traceback" not in err
    no_leak(out, err)


def test_symlinked_subdirectory_is_exit_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    site = write_site(tmp_path, links=[A])
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "index.html").write_text(page(links=[B]), encoding="utf-8")
    (site / "linked").symlink_to(outside, target_is_directory=True)
    code, out, err = run(capsys, site, write_json(tmp_path, [A]))
    assert code == 2
    assert "Traceback" not in err
    no_leak(out, err)


def test_bad_redirect_file_is_exit_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    site = write_site(tmp_path, links=[A])
    redirects = tmp_path / "r.csv"
    redirects.write_text("from,to\nhttps://a.example/\n", encoding="utf-8")
    code, _, _ = run(
        capsys, site, write_json(tmp_path, [A]), "--redirects", str(redirects)
    )
    assert code == 2


def test_parity_against_a_real_build(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The parser matches what the real templates emit."""
    config = {
        "version": 1,
        "disclosure": "Some links are affiliate links.",
        "creator": {
            "name": "Example Creator",
            "socials": [
                {
                    "name": "Example Video",
                    "url": "https://video.example.com/@x",
                    "icon": "video",
                }
            ],
        },
        "tabs": [
            {
                "id": "links",
                "title": "Links",
                "blocks": [
                    {"id": "home", "title": "Home", "url": "https://example.com/"},
                    {
                        "id": "gear",
                        "title": "Gear",
                        "links": [
                            {
                                "id": "mic",
                                "title": "Mic",
                                "url": "https://shop.example.com/mic?ref=x",
                                "affiliate": True,
                            }
                        ],
                    },
                ],
            },
            {
                "id": "more",
                "title": "More",
                "blocks": [
                    {"id": "extra", "title": "Extra", "url": "https://example.org/"}
                ],
            },
        ],
    }
    cfg = tmp_path / "site.yaml"
    cfg.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    out_dir = tmp_path / "out"
    assert main(["build", "--config", str(cfg), "--out", str(out_dir)]) == 0
    capsys.readouterr()
    rows: list[Link] = [
        ("https://video.example.com/@x", "Example Video"),
        ("https://example.com/", "Home"),
        ("https://shop.example.com/mic?ref=x", "Mic"),
        ("https://example.org/", "Extra"),
    ]
    code, out, err = run(capsys, out_dir, write_json(tmp_path, rows))
    assert code == 0, out + err
    assert "matched: 4" in out
    code, out, _ = run(capsys, out_dir, write_json(tmp_path, rows[:3]))
    assert code == 1
    assert "extra: 1" in out


# ---- review fixes (PR #353) -------------------------------------------------


def test_userinfo_in_export_is_exit_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    site = write_site(tmp_path, links=[A])
    export = write_json(tmp_path, [(f"https://user:pw@{SENTINEL}/a", "Alpha")])
    code, out, err = run(capsys, site, export)
    assert code == 2
    no_leak(out, err)


def test_userinfo_on_site_is_exit_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    site = write_site(tmp_path, links=[(f"https://u:pw@{SENTINEL}/a", "Alpha")])
    assert run(capsys, site, write_json(tmp_path, [A]))[0] == 2


def test_unreadable_nested_directory_is_exit_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import os

    pages = {"": page(links=[A]), "more": page(links=[B])}
    site = write_site(tmp_path, pages)
    (site / "more" / "deeper").mkdir()
    (site / "more" / "deeper").chmod(0)
    try:
        if os.access(site / "more" / "deeper", os.R_OK):
            pytest.skip("directory permissions are not enforced here")
        code, _, err = run(capsys, site, write_json(tmp_path, [A, B]))
    finally:
        (site / "more" / "deeper").chmod(0o755)
    assert code == 2
    assert "error" in err.lower()


def test_non_tab_pages_do_not_trigger_icon_row_drift(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    kit = (
        '<html><body><main id="content"><header><ul class="socials">'
        + anchor_social(*S)
        + '</ul></header><section class="kit"><h2>Kit</h2></section>'
        "</main></body></html>"
    )
    pages = {"": page(socials=[S], links=[A], profile=C), "kit": kit}
    site = write_site(tmp_path, pages)
    code, out, err = run(capsys, site, write_json(tmp_path, [S, A, C]))
    assert code == 0, out + err


def test_internal_social_target_is_page_independent(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def internal(href: str) -> str:
        return page(links=[A]).replace(
            '<ul class="socials">',
            f'<ul class="socials"><li><a class="social" href="{href}">'
            '<span class="sr-only">Contact</span></a></li>',
        )

    pages = {
        "": internal("contact/"),
        "more": internal("../contact/"),
        "contact": internal("../contact/"),
    }
    site = write_site(tmp_path, pages)
    code, out, err = run(
        capsys,
        site,
        write_json(tmp_path, [("tab:contact", "Contact"), A, A, A]),
    )
    assert code == 0, out + err
    assert "icon row differs" not in out


def test_internal_social_pointing_elsewhere_still_drifts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def internal(href: str) -> str:
        return page(links=[A]).replace(
            '<ul class="socials">',
            f'<ul class="socials"><li><a class="social" href="{href}">'
            '<span class="sr-only">Contact</span></a></li>',
        )

    pages = {
        "": internal("contact/"),
        "more": internal("../other/"),
        "contact": internal("../contact/"),
        "other": internal("../contact/"),
    }
    site = write_site(tmp_path, pages)
    code, out, _ = run(
        capsys,
        site,
        write_json(tmp_path, [("tab:contact", "Contact"), A, A, A, A]),
    )
    assert code == 1
    assert "icon row differs on 1 page" in out


# ---- cutover gate checks (issue #246) --------------------------------------


def _build_full_site(
    tmp_path: Path,
    *,
    click_tracking: bool = True,
    with_redirects: bool = True,
    with_platforms: bool = False,
    with_disclosure: bool = True,
) -> tuple[Path, Path, Path, Path]:
    """Build a realistic multi-tab site with internal tab:, affiliate, manifest."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    tabs: list[dict[str, object]] = [
        {
            "id": "links",
            "title": "Links",
            "blocks": [
                {"id": "home", "title": "Home", "url": f"https://{SENTINEL}/home"},
                {
                    "id": "gear",
                    "title": "Gear",
                    "links": [
                        {
                            "id": "mic",
                            "title": "Mic",
                            "url": f"https://{SENTINEL}/mic?ref=x",
                            "affiliate": True,
                        },
                        {
                            "id": "to-contact",
                            "title": "Reach Out",
                            "url": "tab:contact#email-spelled",
                        },
                    ],
                },
            ],
        },
        {
            "id": "more",
            "title": "More",
            "blocks": [
                {"id": "extra", "title": "Extra", "url": f"https://{SENTINEL}/extra"},
                *(
                    [
                        {
                            "id": "plats",
                            "title": "Platforms",
                            "items": [
                                {
                                    "platform": "youtube",
                                    "handle": "@example",
                                    "url": f"https://{SENTINEL}/yt",
                                }
                            ],
                        }
                    ]
                    if with_platforms
                    else []
                ),
            ],
        },
        {
            "id": "contact",
            "title": "Contact",
            "blocks": [
                {
                    "id": "email",
                    "title": "Email",
                    "address": f"hello@{SENTINEL}",
                }
            ],
        },
    ]
    config: dict[str, object] = {
        "version": 1,
        "features": {"click_tracking": click_tracking},
        "creator": {
            "name": "Example Creator",
            "socials": [
                {
                    "name": "Example Video",
                    "url": f"https://video.{SENTINEL}/@x",
                    "icon": "video",
                },
                {"name": "Mail", "url": "tab:contact", "icon": "email"},
            ],
        },
        "profile_card": {
            "tags": ["security"],
            "button": {"label": "Media Kit", "url": f"https://{SENTINEL}/kit"},
        },
        "tabs": tabs,
    }
    if with_disclosure:
        config["disclosure"] = "Some links on this page may be affiliate links."
    if with_redirects:
        config["redirects"] = {"socials": {"target": "/", "status": 302}}
    cfg = tmp_path / "site.yaml"
    cfg.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    out_dir = tmp_path / "out"
    manifest = tmp_path / "out.manifest.json"
    assert (
        main(
            [
                "build",
                "--config",
                str(cfg),
                "--out",
                str(out_dir),
                "--manifest",
                str(manifest),
            ]
        )
        == 0
    )
    export_data = {
        "tabs": ["Links", "More", "Contact"],
        "links": [
            {"url": f"https://video.{SENTINEL}/@x", "label": "Example Video"},
            {"url": "tab:contact", "label": "Mail"},
            {"url": f"https://{SENTINEL}/home", "label": "Home", "affiliate": False},
            {
                "url": f"https://{SENTINEL}/mic?ref=x",
                "label": "Mic",
                "affiliate": True,
            },
            {"url": "tab:contact#email-spelled", "label": "Reach Out"},
            {"url": f"https://{SENTINEL}/kit", "label": "Media Kit"},
            {"url": f"https://{SENTINEL}/extra", "label": "Extra", "affiliate": False},
        ],
    }
    export = tmp_path / "export.json"
    export.write_text(json.dumps(export_data), encoding="utf-8")
    return out_dir, export, cfg, manifest


def test_cutover_gate_full_parity_on_real_build(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out_dir, export, cfg, manifest = _build_full_site(tmp_path, with_platforms=True)
    capsys.readouterr()
    code, out, err = run(
        capsys,
        out_dir,
        export,
        "--config",
        str(cfg),
        "--manifest",
        str(manifest),
    )
    assert code == 0, out + err
    assert "matched: 7" in out
    assert "internal targets: 2" in out
    assert "tabs checked: ok" in out
    assert "manifest checked: ok" in out
    no_leak(out, err)


def test_config_tab_bar_detects_renamed_reordered_missing_and_aria_current(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out_dir, export, cfg, _ = _build_full_site(tmp_path)
    capsys.readouterr()

    # 1. Renamed tab label in rendered nav
    root_html = (out_dir / "index.html").read_text(encoding="utf-8")
    (out_dir / "index.html").write_text(
        root_html.replace(">More</a>", ">Renamed</a>"), encoding="utf-8"
    )
    code, out, err = run(capsys, out_dir, export, "--config", str(cfg))
    assert code == 1
    assert "tab bar issues:" in out
    assert "Renamed" not in out + err
    no_leak(out, err)

    # 2. Wrong aria-current on root page
    (out_dir / "index.html").write_text(
        root_html.replace('aria-current="page"', ""), encoding="utf-8"
    )
    code, out, err = run(capsys, out_dir, export, "--config", str(cfg))
    assert code == 1
    assert "tab bar issues:" in out
    no_leak(out, err)

    # 3. Missing nav bar entirely
    (out_dir / "index.html").write_text(
        root_html.replace('<nav class="tabs"', '<nav class="other"'), encoding="utf-8"
    )
    code, out, err = run(capsys, out_dir, export, "--config", str(cfg))
    assert code == 1
    assert "tab bar issues:" in out

    # 4. Missing built tab page
    (out_dir / "index.html").write_text(root_html, encoding="utf-8")
    (out_dir / "more" / "index.html").unlink()
    code, out, err = run(capsys, out_dir, export, "--config", str(cfg))
    assert code == 1
    assert "tab bar issues:" in out


def test_expected_json_tabs_mismatch_and_malformed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out_dir, _, _, _ = _build_full_site(tmp_path)
    capsys.readouterr()
    base_links = [
        {"url": f"https://video.{SENTINEL}/@x", "label": "Example Video"},
        {"url": "tab:contact", "label": "Mail"},
        {"url": f"https://{SENTINEL}/home", "label": "Home"},
        {"url": f"https://{SENTINEL}/mic?ref=x", "label": "Mic"},
        {"url": "tab:contact#email-spelled", "label": "Reach Out"},
        {"url": f"https://{SENTINEL}/kit", "label": "Media Kit"},
        {"url": f"https://{SENTINEL}/extra", "label": "Extra"},
    ]
    # Wrong tab order in export
    wrong_order = tmp_path / "wrong-tabs.json"
    wrong_order.write_text(
        json.dumps({"tabs": ["More", "Links", "Contact"], "links": base_links}),
        encoding="utf-8",
    )
    code, out, err = run(capsys, out_dir, wrong_order)
    assert code == 1
    assert "tab bar issues:" in out
    no_leak(out, err)

    # Malformed tabs field
    bad_tabs = tmp_path / "bad-tabs.json"
    bad_tabs.write_text(
        json.dumps({"tabs": [123], "links": base_links}), encoding="utf-8"
    )
    code, out, err = run(capsys, out_dir, bad_tabs)
    assert code == 2
    no_leak(out, err)


def test_tab_bar_ignores_live_badge_text(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out_dir, export, cfg, _ = _build_full_site(tmp_path)
    capsys.readouterr()
    for rel in ("index.html", "more/index.html", "contact/index.html"):
        p = out_dir / rel
        html = p.read_text(encoding="utf-8").replace(
            ">More</a>",
            '>More<span class="live-badge" data-live-badge hidden>'
            '<span class="live-dot" aria-hidden="true"></span>LIVE</span></a>',
        )
        p.write_text(html, encoding="utf-8")
    code, out, err = run(capsys, out_dir, export, "--config", str(cfg))
    assert code == 0, out + err


@pytest.mark.parametrize(
    "bad_href",
    [
        "./missing/",
        "./more/#nonexistent-anchor",
        "tab:more",
        "../../escape/",
        "mailto:test@example.com",
        "javascript:void(0)",
    ],
)
def test_broken_internal_tab_targets_fail(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], bad_href: str
) -> None:
    html = page(links=[A]).replace(
        '<ul class="blocks">',
        f'<ul class="blocks"><li><a class="link" href="{bad_href}"><span '
        'class="link-title">Broken</span></a></li>',
    )
    site = write_site(tmp_path, {"": html, "more": page(links=[B])})
    code, out, err = run(capsys, site, write_json(tmp_path, [A, B]))
    assert code == 1
    assert "broken internal: 1" in out
    assert bad_href not in out + err
    no_leak(out, err)


def test_skipped_config_internal_tab_target_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out_dir, export, cfg, _ = _build_full_site(tmp_path)
    capsys.readouterr()
    # Drop the internal tab:contact#email-spelled link from built HTML AND export
    root = out_dir / "index.html"
    root.write_text(
        root.read_text(encoding="utf-8").replace(
            'href="contact/#email-spelled"',
            f'href="https://{SENTINEL}/replaced"',
        ),
        encoding="utf-8",
    )
    data = json.loads(export.read_text(encoding="utf-8"))
    for row in data["links"]:
        if row["url"] == "tab:contact#email-spelled":
            row["url"] = f"https://{SENTINEL}/replaced"
    export.write_text(json.dumps(data), encoding="utf-8")
    code, out, err = run(capsys, out_dir, export, "--config", str(cfg))
    assert code == 1
    assert "skipped config internal: 1" in out
    no_leak(out, err)


@pytest.mark.parametrize("bad_tab", ["tab:", "tab:BadCase", "tab:../etc", "tab:a#Bad"])
def test_malformed_tab_ref_in_export_is_exit_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], bad_tab: str
) -> None:
    site = write_site(tmp_path, links=[A])
    code, out, err = run(capsys, site, write_json(tmp_path, [(bad_tab, "Alpha")]))
    assert code == 2
    no_leak(out, err)


def test_csv_supports_tab_ref_and_affiliate_column(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    html = page(
        links=[A],
        affiliate_indices=[0],
        disclosure="Affiliate links help support the channel.",
    ).replace(
        '<ul class="blocks">',
        '<ul class="blocks"><li><a class="link" href="./more/"><span '
        'class="link-title">Contact</span></a></li>',
    )
    site = write_site(tmp_path, {"": html, "more": page(links=[B])})
    csv_path = tmp_path / "export.csv"
    csv_path.write_text(
        f"url,label,affiliate\ntab:more,Contact,false\n{A[0]},{A[1]},true\n{B[0]},{B[1]},false\n",
        encoding="utf-8",
    )
    code, out, err = run(capsys, site, csv_path)
    assert code == 0, out + err
    no_leak(out, err)


def test_affiliate_missing_disclosure_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    site = write_site(
        tmp_path,
        {"": page(links=[A], affiliate_indices=[0], disclosure=None)},
    )
    code, out, err = run(capsys, site, write_json(tmp_path, [A]))
    assert code == 1
    assert "missing disclosure: 1" in out
    no_leak(out, err)

    # Also caught on a real build when site.yaml sets affiliate: true without disclosure
    out_dir, export, cfg, _ = _build_full_site(
        tmp_path / "nodisc", with_disclosure=False
    )
    capsys.readouterr()
    code, out, err = run(capsys, out_dir, export, "--config", str(cfg))
    assert code == 1
    assert "missing disclosure: 1 (page#1)" in out
    no_leak(out, err)


def test_copyright_or_blank_disclosure_does_not_satisfy_affiliate_check(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    site_copy = write_site(
        tmp_path / "c",
        {
            "": page(
                links=[A],
                affiliate_indices=[0],
                disclosure=None,
                copyright_line="Copyright 2027 Example",
            )
        },
    )
    code, out, err = run(capsys, site_copy, write_json(tmp_path / "c", [A]))
    assert code == 1
    assert "missing disclosure: 1" in out
    no_leak(out, err)

    site_blank = write_site(
        tmp_path / "b",
        {"": page(links=[A], affiliate_indices=[0], disclosure="   ")},
    )
    code, out, _ = run(capsys, site_blank, write_json(tmp_path / "b", [A]))
    assert code == 1
    assert "missing disclosure: 1" in out


def test_affiliate_rel_mismatch_against_export_and_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Export expects affiliate: true, built HTML lacks rel="sponsored"
    site = write_site(tmp_path, links=[A])
    exp = tmp_path / "exp.json"
    exp.write_text(
        json.dumps({"links": [{"url": A[0], "label": A[1], "affiliate": True}]}),
        encoding="utf-8",
    )
    code, out, err = run(capsys, site, exp)
    assert code == 1
    assert "affiliate rel mismatch: 1" in out
    no_leak(out, err)

    # Non-boolean affiliate value in export -> exit 2
    bad = tmp_path / "bad-aff.json"
    bad.write_text(
        json.dumps({"links": [{"url": A[0], "label": A[1], "affiliate": "yes"}]}),
        encoding="utf-8",
    )
    assert run(capsys, site, bad)[0] == 2

    # Config marks mic as affiliate: true, built HTML strips sponsored
    out_dir, export, cfg, _ = _build_full_site(tmp_path / "real")
    capsys.readouterr()
    root = out_dir / "index.html"
    root.write_text(
        root.read_text(encoding="utf-8").replace(
            'rel="sponsored noopener noreferrer"', 'rel="noopener noreferrer"'
        ),
        encoding="utf-8",
    )
    # Remove affiliate flags from export so config alone catches it
    data = json.loads(export.read_text(encoding="utf-8"))
    for row in data["links"]:
        row.pop("affiliate", None)
    export.write_text(json.dumps(data), encoding="utf-8")
    code, out, err = run(capsys, out_dir, export, "--config", str(cfg))
    assert code == 1
    assert "affiliate rel mismatch: 1" in out
    assert "page#1:link#" in out
    assert "mic" not in out + err
    no_leak(out, err)


def test_manifest_crosscheck_without_click_tracking(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out_dir, export, cfg, manifest = _build_full_site(
        tmp_path, click_tracking=False, with_platforms=True
    )
    capsys.readouterr()
    code, out, err = run(
        capsys,
        out_dir,
        export,
        "--config",
        str(cfg),
        "--manifest",
        str(manifest),
    )
    assert code == 0, out + err
    assert "manifest checked: ok" in out
    no_leak(out, err)


def test_manifest_detects_missing_extra_target_and_kind_mismatch(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out_dir, export, _, manifest = _build_full_site(tmp_path, with_platforms=True)
    capsys.readouterr()
    raw = json.loads(manifest.read_text(encoding="utf-8"))

    # 1. Extra id in manifest (missing from built site)
    m1 = tmp_path / "m-missing.json"
    d1 = json.loads(json.dumps(raw))
    d1["links"]["ghost"] = f"https://{SENTINEL}/ghost"
    d1["destination_kinds"]["ghost"] = "link"
    m1.write_text(json.dumps(d1), encoding="utf-8")
    code, out, err = run(capsys, out_dir, export, "--manifest", str(m1))
    assert code == 1
    assert "manifest missing: 1" in out
    assert "manifest:link#" in out
    assert "ghost" not in out + err
    no_leak(out, err)

    # 2. Missing id in manifest (extra in built site)
    m2 = tmp_path / "m-extra.json"
    d2 = json.loads(json.dumps(raw))
    del d2["links"]["home"]
    del d2["destination_kinds"]["home"]
    m2.write_text(json.dumps(d2), encoding="utf-8")
    code, out, err = run(capsys, out_dir, export, "--manifest", str(m2))
    assert code == 1
    assert "manifest extra: 1" in out
    assert "page#1:link#" in out
    assert "home" not in out + err
    no_leak(out, err)

    # 3. Target URL differs in manifest
    m3 = tmp_path / "m-target.json"
    d3 = json.loads(json.dumps(raw))
    d3["links"]["home"] = f"https://{SENTINEL}/tampered"
    m3.write_text(json.dumps(d3), encoding="utf-8")
    code, out, err = run(capsys, out_dir, export, "--manifest", str(m3))
    assert code == 1
    assert "manifest target mismatch: 1" in out
    assert "manifest:link#" in out
    assert "home" not in out + err
    no_leak(out, err)

    # 4. destination_kinds differs
    m4 = tmp_path / "m-kind.json"
    d4 = json.loads(json.dumps(raw))
    d4["destination_kinds"]["home"] = "social_icon"
    m4.write_text(json.dumps(d4), encoding="utf-8")
    code, out, err = run(capsys, out_dir, export, "--manifest", str(m4))
    assert code == 1
    assert "manifest target mismatch: 1" in out
    no_leak(out, err)


def test_manifest_pages_and_redirects_crosscheck(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out_dir, export, cfg, manifest = _build_full_site(tmp_path, with_redirects=True)
    capsys.readouterr()
    raw = json.loads(manifest.read_text(encoding="utf-8"))
    raw["pages"] = [
        "index.html",
        "more/index.html",
        "contact/index.html",
        "privacy/index.html",
        "404.html",
    ]
    raw["redirects"] = {"/socials": "/"}
    m_ok = tmp_path / "m-ok.json"
    m_ok.write_text(json.dumps(raw), encoding="utf-8")
    code, out, err = run(
        capsys, out_dir, export, "--config", str(cfg), "--manifest", str(m_ok)
    )
    assert code == 0, out + err

    # Extra expected page missing on disk
    raw_bad_page = json.loads(json.dumps(raw))
    raw_bad_page["pages"].append("missing/index.html")
    m_page = tmp_path / "m-page.json"
    m_page.write_text(json.dumps(raw_bad_page), encoding="utf-8")
    code, out, err = run(capsys, out_dir, export, "--manifest", str(m_page))
    assert code == 1
    assert "manifest page mismatch: 1" in out
    no_leak(out, err)

    # Tampered _redirects fails both manifest and config check
    (out_dir / "_redirects").write_text("/socials /wrong/ 302\n", encoding="utf-8")
    code, out, err = run(capsys, out_dir, export, "--manifest", str(m_ok))
    assert code == 1
    assert "manifest redirect mismatch:" in out
    no_leak(out, err)

    code, out, err = run(capsys, out_dir, export, "--config", str(cfg))
    assert code == 1
    assert "manifest redirect mismatch:" in out

    # Symlinked _redirects fails closed with exit 2
    outside = tmp_path / "outside-redirects"
    outside.write_text("/socials / 302\n", encoding="utf-8")
    (out_dir / "_redirects").unlink()
    (out_dir / "_redirects").symlink_to(outside)
    assert run(capsys, out_dir, export, "--manifest", str(m_ok))[0] == 2


def test_manifest_symlink_unreadable_and_malformed_are_exit_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out_dir, export, _, manifest = _build_full_site(tmp_path)
    capsys.readouterr()

    # Symlinked manifest -> exit 2
    link_m = tmp_path / "link.manifest.json"
    link_m.symlink_to(manifest)
    code, out, err = run(capsys, out_dir, export, "--manifest", str(link_m))
    assert code == 2
    no_leak(out, err)

    # Missing manifest -> exit 2
    missing_m = tmp_path / "nope.json"
    assert run(capsys, out_dir, export, "--manifest", str(missing_m))[0] == 2

    # Directory -> exit 2
    assert run(capsys, out_dir, export, "--manifest", str(tmp_path))[0] == 2

    # Malformed / duplicate key / unknown field / bad URL -> exit 2
    for idx, payload in enumerate(
        [
            "not json",
            "[]",
            "{}",
            '{"links": {"a": "https://a.example/", "a": "https://b.example/"}}',
            '{"links": {"a": "ftp://a.example/"}}',
            '{"links": {"a": "https://a.example/"}, "unknown": 1}',
            '{"links": {"a": "https://a.example/"}, '
            '"destination_kinds": {"b": "link"}}',
            '{"links": {"a": "https://a.example/"}, "lead_retention_days": "30"}',
        ]
    ):
        bad = tmp_path / f"bad-{idx}.json"
        bad.write_text(payload, encoding="utf-8")
        code, out, err = run(capsys, out_dir, export, "--manifest", str(bad))
        assert code == 2, f"case {idx} got {code}: {out}{err}"
        no_leak(out, err)


def test_config_symlink_and_hostile_yaml_are_exit_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out_dir, export, cfg, _ = _build_full_site(tmp_path)
    capsys.readouterr()

    sym = tmp_path / "sym.yaml"
    sym.symlink_to(cfg)
    assert run(capsys, out_dir, export, "--config", str(sym))[0] == 2

    for idx, text in enumerate(
        [
            "version: 1\nversion: 1\n",
            "a: &x\n  k: 1\nb: *x\n",
            "version: 99\n",
        ]
    ):
        bad = tmp_path / f"bad-cfg-{idx}.yaml"
        bad.write_text(text, encoding="utf-8")
        code, out, err = run(capsys, out_dir, export, "--config", str(bad))
        assert code == 2, f"cfg case {idx} got {code}"
        no_leak(out, err)


# ---- security review regression tests (issue #246) -------------------------


def test_symlinked_site_dir_is_exit_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    site = write_site(tmp_path, links=[A])
    sym_site = tmp_path / "site-link"
    sym_site.symlink_to(site)
    code, out, err = run(capsys, sym_site, write_json(tmp_path, [A]))
    assert code == 2
    assert "Traceback" not in err
    no_leak(out, err)


def test_fifo_inputs_are_refused_without_blocking(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    if not hasattr(os, "mkfifo"):
        pytest.skip("os.mkfifo is not available on this platform")
    out_dir, export, cfg, manifest = _build_full_site(tmp_path)
    capsys.readouterr()

    fifo_exp = tmp_path / "exp.json"
    os.mkfifo(fifo_exp)
    code, out, err = run(capsys, out_dir, fifo_exp)
    assert code == 2
    assert "Traceback" not in err
    no_leak(out, err)

    fifo_cfg = tmp_path / "cfg.yaml"
    os.mkfifo(fifo_cfg)
    code, out, err = run(capsys, out_dir, export, "--config", str(fifo_cfg))
    assert code == 2
    assert "Traceback" not in err
    no_leak(out, err)

    fifo_man = tmp_path / "man.json"
    os.mkfifo(fifo_man)
    code, out, err = run(capsys, out_dir, export, "--manifest", str(fifo_man))
    assert code == 2
    assert "Traceback" not in err
    no_leak(out, err)

    fifo_site = tmp_path / "site-fifo"
    os.mkfifo(fifo_site)
    code, out, err = run(capsys, fifo_site, export)
    assert code == 2
    assert "Traceback" not in err
    no_leak(out, err)

    redir = out_dir / "_redirects"
    if redir.exists():
        redir.unlink()
    os.mkfifo(redir)
    code, out, err = run(capsys, out_dir, export, "--manifest", str(manifest))
    assert code == 2
    assert "Traceback" not in err
    no_leak(out, err)


def test_bounded_read_rejects_oversized_when_fstat_size_zero(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from reach_around import linkparity

    site = write_site(tmp_path, links=[A])
    export = tmp_path / "big.json"
    export.write_text(" " * (linkparity.MAX_FILE_BYTES + 16), encoding="utf-8")

    real_fstat = os.fstat

    class _FakeStat:
        def __init__(self, inner: os.stat_result) -> None:
            self._inner = inner
            self.st_mode = inner.st_mode
            self.st_size = 0

        def __getattr__(self, name: str) -> object:
            return getattr(self._inner, name)

    with monkeypatch.context() as mp:
        mp.setattr(os, "fstat", lambda fd: _FakeStat(real_fstat(fd)))
        code, out, err = run(capsys, site, export)
    assert code == 2
    assert "Traceback" not in err
    no_leak(out, err)


@pytest.mark.parametrize("const", ["NaN", "Infinity", "-Infinity"])
def test_non_standard_json_constants_are_exit_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], const: str
) -> None:
    site = write_site(tmp_path, links=[A])
    valid_exp = write_json(tmp_path, [A])

    bad_exp = tmp_path / f"exp-{const}.json"
    bad_exp.write_text(
        f'{{"links": [{{"url": "{A[0]}", "label": "{A[1]}", "affiliate": {const}}}]}}',
        encoding="utf-8",
    )
    code, out, err = run(capsys, site, bad_exp)
    assert code == 2
    assert "Traceback" not in err
    no_leak(out, err)

    bad_man = tmp_path / f"man-{const}.json"
    bad_man.write_text(
        f'{{"links": {{"a": "{A[0]}"}}, "lead_retention_days": {const}}}',
        encoding="utf-8",
    )
    code, out, err = run(capsys, site, valid_exp, "--manifest", str(bad_man))
    assert code == 2
    assert "Traceback" not in err
    no_leak(out, err)

    bad_red = tmp_path / f"red-{const}.json"
    bad_red.write_text(
        f'[{{"from": "{A[0]}", "to": {const}}}]',
        encoding="utf-8",
    )
    code, out, err = run(capsys, site, valid_exp, "--redirects", str(bad_red))
    assert code == 2
    assert "Traceback" not in err
    no_leak(out, err)


def test_redirects_json_unknown_keys_and_non_objects_are_exit_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    site = write_site(tmp_path, links=[A])
    export = write_json(tmp_path, [A])

    unknown = tmp_path / "redir-unknown.json"
    unknown.write_text(
        json.dumps([{"from": A[0], "to": B[0], "extra": "nope"}]),
        encoding="utf-8",
    )
    code, out, err = run(capsys, site, export, "--redirects", str(unknown))
    assert code == 2
    assert "Traceback" not in err
    no_leak(out, err)

    non_obj = tmp_path / "redir-non-obj.json"
    non_obj.write_text(json.dumps(["not-an-object"]), encoding="utf-8")
    code, out, err = run(capsys, site, export, "--redirects", str(non_obj))
    assert code == 2
    assert "Traceback" not in err
    no_leak(out, err)


def test_bool_as_int_and_int_as_bool_are_exit_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    site = write_site(tmp_path, links=[A])
    valid_exp = write_json(tmp_path, [A])

    # Manifest lead_retention_days: true (bool is a subclass of int in Python)
    man_ret = tmp_path / "man-ret-bool.json"
    man_ret.write_text(
        json.dumps({"links": {"a": A[0]}, "lead_retention_days": True}),
        encoding="utf-8",
    )
    code, out, err = run(capsys, site, valid_exp, "--manifest", str(man_ret))
    assert code == 2
    assert "Traceback" not in err
    no_leak(out, err)

    # Manifest redirects[].status: true
    man_st = tmp_path / "man-status-bool.json"
    man_st.write_text(
        json.dumps(
            {
                "links": {"a": A[0]},
                "redirects": [{"from": "/old", "to": "/new", "status": True}],
            }
        ),
        encoding="utf-8",
    )
    code, out, err = run(capsys, site, valid_exp, "--manifest", str(man_st))
    assert code == 2
    assert "Traceback" not in err
    no_leak(out, err)

    # Export affiliate: 1 (int as bool)
    exp_int = tmp_path / "exp-aff-int.json"
    exp_int.write_text(
        json.dumps({"links": [{"url": A[0], "label": A[1], "affiliate": 1}]}),
        encoding="utf-8",
    )
    code, out, err = run(capsys, site, exp_int)
    assert code == 2
    assert "Traceback" not in err
    no_leak(out, err)


def test_config_delegates_to_load_site_config_hostile_yaml(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from reach_around.config.models import MAX_CONFIG_BYTES

    site = write_site(tmp_path, links=[A])
    export = write_json(tmp_path, [A])

    # YAML merge key (<<:)
    merge_cfg = tmp_path / "merge.yaml"
    merge_cfg.write_text("base:\n  k: 1\nchild:\n  <<: {k: 2}\n", encoding="utf-8")
    code, out, err = run(capsys, site, export, "--config", str(merge_cfg))
    assert code == 2
    assert "Traceback" not in err
    no_leak(out, err)

    # Deep YAML nesting (> 64)
    deep_cfg = tmp_path / "deep.yaml"
    deep_cfg.write_text("[" * 70 + "]" * 70, encoding="utf-8")
    code, out, err = run(capsys, site, export, "--config", str(deep_cfg))
    assert code == 2
    assert "Traceback" not in err
    no_leak(out, err)

    # Enforces load_site_config's MAX_CONFIG_BYTES (256 KiB), not 5 MiB
    big_cfg = tmp_path / "big.yaml"
    big_cfg.write_text(" " * (MAX_CONFIG_BYTES + 16), encoding="utf-8")
    code, out, err = run(capsys, site, export, "--config", str(big_cfg))
    assert code == 2
    assert "Traceback" not in err
    no_leak(out, err)


def test_invalid_utf8_bytes_are_exit_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    site = write_site(tmp_path, links=[A])
    valid_exp = write_json(tmp_path, [A])
    bad_bytes = b"\xff\xfe\x00invalid"

    for suffix in (".json", ".csv"):
        exp = tmp_path / f"bad-utf8{suffix}"
        exp.write_bytes(bad_bytes)
        code, out, err = run(capsys, site, exp)
        assert code == 2
        assert "Traceback" not in err
        no_leak(out, err)

    cfg = tmp_path / "bad-utf8.yaml"
    cfg.write_bytes(bad_bytes)
    code, out, err = run(capsys, site, valid_exp, "--config", str(cfg))
    assert code == 2
    assert "Traceback" not in err

    man = tmp_path / "bad-utf8-man.json"
    man.write_bytes(bad_bytes)
    code, out, err = run(capsys, site, valid_exp, "--manifest", str(man))
    assert code == 2
    assert "Traceback" not in err

    (site / "_redirects").write_bytes(bad_bytes)
    code, out, err = run(capsys, site, valid_exp)
    assert code == 2
    assert "Traceback" not in err


@pytest.mark.parametrize(
    "payload",
    [
        {"links": [{"url": ["https://a.example/"], "label": "Alpha"}]},
        {"links": [{"url": {"u": "https://a.example/"}, "label": "Alpha"}]},
        {"links": [{"url": "https://a.example/", "label": ["Alpha"]}]},
        {"links": [{"url": "https://a.example/", "label": {"l": "Alpha"}}]},
        {
            "tabs": [{"title": ["Start"], "id": "start"}],
            "links": [{"url": "https://a.example/", "label": "Alpha"}],
        },
        {
            "tabs": [{"title": "Start", "id": {"i": "start"}}],
            "links": [{"url": "https://a.example/", "label": "Alpha"}],
        },
    ],
)
def test_unhashable_json_fields_in_export_are_exit_2(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    payload: dict[str, object],
) -> None:
    site = write_site(tmp_path, links=[A])
    exp = tmp_path / "unhashable.json"
    exp.write_text(json.dumps(payload), encoding="utf-8")
    code, out, err = run(capsys, site, exp)
    assert code == 2
    assert "Traceback" not in err
    no_leak(out, err)


@pytest.mark.parametrize(
    "bad_href",
    [
        f"https://{SENTINEL}:99999/",
        "https://[::1",
    ],
)
def test_malformed_external_html_hrefs_exit_2_without_traceback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], bad_href: str
) -> None:
    export = write_json(tmp_path, [A])

    # 1. Malformed href on a.link
    site_link = write_site(tmp_path / "link", links=[(bad_href, "Alpha")])
    code, out, err = run(capsys, site_link, export)
    assert code == 2
    assert "Traceback" not in err
    no_leak(out, err)

    # 2. Malformed href on a.social on root page
    site_soc_root = write_site(
        tmp_path / "soc-root", socials=[(bad_href, "Social")], links=[A]
    )
    code, out, err = run(capsys, site_soc_root, export)
    assert code == 2
    assert "Traceback" not in err
    no_leak(out, err)

    # 3. Malformed href on a.social on subsequent page
    site_soc_sub = write_site(
        tmp_path / "soc-sub",
        {
            "": page(socials=[S], links=[A]),
            "more": page(socials=[(bad_href, "Social One")], links=[B]),
        },
    )
    code, out, err = run(capsys, site_soc_sub, export)
    assert code == 2
    assert "Traceback" not in err
    no_leak(out, err)

    # 4. Malformed href on a.profile-button on subsequent page
    site_prof_sub = write_site(
        tmp_path / "prof-sub",
        {
            "": page(links=[A], profile=C),
            "more": page(links=[B], profile=(bad_href, "Gamma")),
        },
    )
    code, out, err = run(capsys, site_prof_sub, export)
    assert code == 2
    assert "Traceback" not in err
    no_leak(out, err)


def test_malformed_relative_html_hrefs_do_not_raise_traceback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bad_rel = "//[bad"

    # 1. Malformed relative href on a.link -> broken internal (exit 1)
    site_link = write_site(tmp_path / "rel-link", links=[(bad_rel, "Broken")])
    code, out, err = run(capsys, site_link, write_json(tmp_path, [A]))
    assert code == 1
    assert "broken internal: 1" in out
    assert "Traceback" not in err
    no_leak(out, err)

    # 2. Malformed relative href on a.social on root -> broken internal (exit 1)
    site_soc = write_site(
        tmp_path / "rel-soc", socials=[(bad_rel, "Broken")], links=[A]
    )
    code, out, err = run(capsys, site_soc, write_json(tmp_path, [A]))
    assert code == 1
    assert "broken internal: 1" in out
    assert "Traceback" not in err
    no_leak(out, err)

    # 3. Malformed relative href in <nav class="tabs"> -> broken nav target (exit 1)
    nav_html = page(links=[A]).replace('href="./more/"', f'href="{bad_rel}"')
    site_nav = write_site(tmp_path / "rel-nav", {"": nav_html, "more": page(links=[B])})
    exp = tmp_path / "nav-exp.json"
    exp.write_text(
        json.dumps(
            {
                "tabs": ["Start", "More"],
                "links": [
                    {"url": A[0], "label": A[1]},
                    {"url": B[0], "label": B[1]},
                ],
            }
        ),
        encoding="utf-8",
    )
    code, out, err = run(capsys, site_nav, exp)
    assert code == 1
    assert "tab bar issues:" in out
    assert "Traceback" not in err
    no_leak(out, err)


def test_disclosure_outside_footer_is_rejected(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # <p class="disclosure"> inside <main> but outside <footer> must NOT pass
    body_disc_html = page(
        links=[A],
        affiliate_indices=[0],
        disclosure=None,
    ).replace(
        '<ul class="blocks">',
        '<p class="disclosure">Affiliate notice outside footer.</p><ul class="blocks">',
    )
    site_bad = write_site(tmp_path / "outside", {"": body_disc_html})
    code, out, err = run(capsys, site_bad, write_json(tmp_path, [A]))
    assert code == 1
    assert "missing disclosure: 1" in out
    no_leak(out, err)

    # Same notice inside <footer> passes
    site_ok = write_site(
        tmp_path / "inside",
        {
            "": page(
                links=[A],
                affiliate_indices=[0],
                disclosure="Affiliate notice inside footer.",
            )
        },
    )
    code, out, err = run(capsys, site_ok, write_json(tmp_path, [A]))
    assert code == 0, out + err
    no_leak(out, err)


def test_stack_layout_affiliate_disclosure_on_non_first_group(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def build_stack(subdir: Path, *, with_disclosure: bool) -> tuple[Path, Path, Path]:
        subdir.mkdir(parents=True, exist_ok=True)
        config: dict[str, object] = {
            "version": 1,
            "creator": {"name": "Example Creator"},
            "page": {
                "layout": "stack",
                "status": {"text": "Live Friday at 8 PM"},
                "watch": ["watch-one", "watch-two"],
            },
            "tabs": [
                {
                    "id": "watch",
                    "title": "Watch",
                    "intent": "watch",
                    "blocks": [
                        {
                            "id": "watch-one",
                            "title": "Watch One",
                            "url": f"https://{SENTINEL}/w1",
                            "icon": "twitch",
                        },
                        {
                            "id": "watch-two",
                            "title": "Watch Two",
                            "url": f"https://{SENTINEL}/w2",
                            "icon": "kick",
                        },
                    ],
                },
                {
                    "id": "gear",
                    "title": "Gear",
                    "intent": "gear",
                    "blocks": [
                        {
                            "id": "mic",
                            "title": "Mic",
                            "url": f"https://{SENTINEL}/mic",
                            "affiliate": True,
                        },
                        {
                            "id": "cam",
                            "title": "Cam",
                            "url": f"https://{SENTINEL}/cam",
                        },
                    ],
                },
            ],
        }
        if with_disclosure:
            config["disclosure"] = "Some links are affiliate links."
        cfg = subdir / "site.yaml"
        cfg.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
        out_dir = subdir / "out"
        assert main(["build", "--config", str(cfg), "--out", str(out_dir)]) == 0
        export = write_json(
            subdir,
            [
                (f"https://{SENTINEL}/w1", "Watch One"),
                (f"https://{SENTINEL}/w2", "Watch Two"),
                (f"https://{SENTINEL}/mic", "Mic"),
                (f"https://{SENTINEL}/cam", "Cam"),
            ],
        )
        return out_dir, export, cfg

    out_ok, exp_ok, cfg_ok = build_stack(tmp_path / "ok", with_disclosure=True)
    capsys.readouterr()
    code, out, err = run(capsys, out_ok, exp_ok, "--config", str(cfg_ok))
    assert code == 0, out + err
    assert "missing disclosure" not in out
    no_leak(out, err)

    out_no, exp_no, cfg_no = build_stack(tmp_path / "no", with_disclosure=False)
    capsys.readouterr()
    code, out, err = run(capsys, out_no, exp_no, "--config", str(cfg_no))
    assert code == 1
    assert "missing disclosure: 1 (page#1)" in out
    no_leak(out, err)


def test_expected_tabs_rejects_duplicate_and_non_tab_nav_targets(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # 1. Duplicate nav targets: both tab links point to "./"
    dup_html = page(links=[A]).replace('href="./more/"', 'href="./"')
    site_dup = write_site(tmp_path / "dup", {"": dup_html})
    exp_dup = tmp_path / "dup-exp.json"
    exp_dup.write_text(
        json.dumps(
            {
                "tabs": ["Start", "More"],
                "links": [{"url": A[0], "label": A[1]}],
            }
        ),
        encoding="utf-8",
    )
    code, out, err = run(capsys, site_dup, exp_dup)
    assert code == 1
    assert "tab bar issues:" in out
    assert "duplicate-nav-target" in out
    no_leak(out, err)

    # 2. Non-tab nav target: second tab link points to non-tab page "./privacy/"
    priv_html = "<html><body><main><h1>Privacy</h1></main></body></html>"
    nontab_html = page(links=[A]).replace('href="./more/"', 'href="./privacy/"')
    site_nontab = write_site(
        tmp_path / "nontab", {"": nontab_html, "privacy": priv_html}
    )
    code, out, err = run(capsys, site_nontab, exp_dup)
    assert code == 1
    assert "tab bar issues:" in out
    assert "non-tab-nav-target" in out
    no_leak(out, err)


@pytest.mark.parametrize("bad_status", ["²", "٣٠١", "301.0", "abc"])
def test_non_ascii_or_invalid_status_in_redirects_is_exit_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], bad_status: str
) -> None:
    site = write_site(tmp_path, links=[A])
    (site / "_redirects").write_text(f"/old /new {bad_status}\n", encoding="utf-8")
    code, out, err = run(capsys, site, write_json(tmp_path, [A]))
    assert code == 2
    assert "Traceback" not in err
    no_leak(out, err)


@pytest.mark.parametrize(
    "rule",
    [
        {"from": "/a", "source": "/b", "to": "/c"},
        {"from": "/a", "to": "/b", "target": "/c"},
    ],
)
def test_manifest_redirects_conflicting_keys_are_exit_2(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    rule: dict[str, object],
) -> None:
    site = write_site(tmp_path, links=[A])
    man = tmp_path / "man-conflict.json"
    man.write_text(
        json.dumps({"links": {"a": A[0]}, "redirects": [rule]}),
        encoding="utf-8",
    )
    code, out, err = run(
        capsys, site, write_json(tmp_path, [A]), "--manifest", str(man)
    )
    assert code == 2
    assert "Traceback" not in err
    no_leak(out, err)


def test_hop_param_stripping_with_manifest(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config: dict[str, object] = {
        "version": 1,
        "analytics": {
            "hop_label": "hub",
            "other_sites": [f"blog.{SENTINEL}"],
        },
        "creator": {"name": "Example Creator"},
        "tabs": [
            {
                "id": "links",
                "title": "Links",
                "blocks": [
                    {
                        "id": "blog",
                        "title": "Blog",
                        "url": f"https://blog.{SENTINEL}/posts",
                        "internal": True,
                    },
                    {
                        "id": "home",
                        "title": "Home",
                        "url": f"https://{SENTINEL}/home",
                    },
                ],
            }
        ],
    }
    cfg = tmp_path / "site.yaml"
    cfg.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    out_dir = tmp_path / "out"
    manifest = tmp_path / "out.manifest.json"
    assert (
        main(
            [
                "build",
                "--config",
                str(cfg),
                "--out",
                str(out_dir),
                "--manifest",
                str(manifest),
            ]
        )
        == 0
    )
    capsys.readouterr()
    assert "?h=hub" in (out_dir / "index.html").read_text(encoding="utf-8")
    export = write_json(
        tmp_path,
        [
            (f"https://blog.{SENTINEL}/posts", "Blog"),
            (f"https://{SENTINEL}/home", "Home"),
        ],
    )
    code, out, err = run(
        capsys,
        out_dir,
        export,
        "--config",
        str(cfg),
        "--manifest",
        str(manifest),
    )
    assert code == 0, out + err
    assert "manifest checked: ok" in out
    no_leak(out, err)


def test_expected_tabs_root_id_fallback_without_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # No --config and no <body data-page-id>: root_tab_id comes from tabs[0].id
    root_html = page(links=[A])
    more_html = (
        page(links=[B])
        .replace('aria-current="page">Start', ">Start")
        .replace('href="./more/">More', 'href="./more/" aria-current="page">More')
        .replace('href="./"', 'href="../"')
        .replace('href="./more/"', 'href="./"')
        .replace(
            '<ul class="blocks">',
            '<ul class="blocks"><li><a class="link" href="../">'
            '<span class="link-title">Back Home</span></a></li>',
        )
    )
    site = write_site(tmp_path, {"": root_html, "more": more_html})
    exp = tmp_path / "exp.json"
    exp.write_text(
        json.dumps(
            {
                "tabs": [
                    {"title": "Start", "id": "start"},
                    {"title": "More", "id": "more"},
                ],
                "links": [
                    {"url": A[0], "label": A[1]},
                    {"url": "tab:start", "label": "Back Home"},
                    {"url": B[0], "label": B[1]},
                ],
            }
        ),
        encoding="utf-8",
    )
    code, out, err = run(capsys, site, exp)
    assert code == 0, out + err
    assert "internal targets: 1" in out
    assert "tabs checked: ok" in out
    no_leak(out, err)


# ---- Daybreak Round 1 security regression tests (issue #246) ---------------


@pytest.mark.parametrize(
    "dup_anchor",
    [
        f'<a class="link" href="https://evil.{SENTINEL}/" '
        f'href="{A[0]}"><span class="link-title">{A[1]}</span></a>',
        f'<a class="link" HREF="https://evil.{SENTINEL}/" '
        f'href="{A[0]}"><span class="link-title">{A[1]}</span></a>',
        f'<a class="link" href="{A[0]}" rel="noopener" '
        f'rel="sponsored"><span class="link-title">{A[1]}</span></a>',
        f'<a class="link" href="{A[0]}" data-link-id="a" '
        f'data-link-id="b"><span class="link-title">{A[1]}</span></a>',
    ],
)
def test_duplicate_html_attributes_fail_closed_exit_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], dup_anchor: str
) -> None:
    html = page(links=[]).replace(
        '<ul class="blocks"></ul>',
        f'<ul class="blocks"><li>{dup_anchor}</li></ul>',
    )
    site = write_site(tmp_path, {"": html})
    code, out, err = run(capsys, site, write_json(tmp_path, [A]))
    assert code == 2
    assert "duplicate HTML attributes" in err
    assert "Traceback" not in err
    no_leak(out, err)


def test_private_url_in_data_link_id_and_page_names_never_leaks(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from reach_around.linkparity import Report, render

    secret_url = f"https://private.{SENTINEL}/secret-token"

    # 1. Extra link with private URL in data-link-id -> stdout must not leak it
    extra_anchor = (
        f'<li class="block block-link"><a class="link" href="{B[0]}" '
        f'data-link-id="{secret_url}" rel="noopener noreferrer">'
        f'<span class="link-title">{B[1]}</span></a></li>'
    )
    html_extra = page(links=[A]).replace(
        '<ul class="blocks">', f'<ul class="blocks">{extra_anchor}'
    )
    site_extra = write_site(tmp_path / "extra", {"": html_extra})
    code, out, err = run(capsys, site_extra, write_json(tmp_path / "extra", [A]))
    assert code == 1
    assert "extra: 1 (page#1:link#1)" in out
    assert secret_url not in out + err
    no_leak(out, err)

    # 2. Invalid anchor with private URL in data-link-id -> stderr must not leak it
    bad_anchor = (
        f'<li class="block block-link"><a class="link" href="https://[::1" '
        f'data-link-id="{secret_url}" rel="noopener noreferrer">'
        f'<span class="link-title">Broken</span></a></li>'
    )
    html_bad = page(links=[]).replace(
        '<ul class="blocks"></ul>', f'<ul class="blocks">{bad_anchor}</ul>'
    )
    site_bad = write_site(tmp_path / "bad", {"": html_bad})
    code, out, err = run(capsys, site_bad, write_json(tmp_path / "bad", [A]))
    assert code == 2
    assert "page#1:link#1" in err
    assert secret_url not in out + err
    assert "Traceback" not in err
    no_leak(out, err)

    # 3. Private domain in page directory name -> stdout/stderr must not leak it
    secret_dir = f"sub-{SENTINEL}"
    site_dir = write_site(
        tmp_path / "dir",
        {
            "": page(links=[A]),
            secret_dir: page(links=[B], affiliate_indices=[0], disclosure=None),
        },
    )
    man = tmp_path / "dir" / "manifest.json"
    man.write_text(
        json.dumps(
            {
                "links": {secret_url: A[0]},
                "pages": ["index.html", f"{secret_dir}/missing.html"],
            }
        ),
        encoding="utf-8",
    )
    code, out, err = run(
        capsys,
        site_dir,
        write_json(tmp_path / "dir", [A]),
        "--manifest",
        str(man),
    )
    assert code == 1
    assert secret_dir not in out + err
    assert secret_url not in out + err
    no_leak(out, err)

    # 4. Defense-in-depth: render() rejects non-synthetic refs even if passed directly
    rendered = render(Report(extra=[secret_url]), accept_redirects=False)
    assert "extra: 1 (ref#1)" in rendered
    assert secret_url not in rendered
    no_leak(rendered)


def test_stack_layout_smart_screens_nav_validated_against_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def build_compact_stack(
        subdir: Path, *, with_screens: bool = True
    ) -> tuple[Path, Path, Path]:
        subdir.mkdir(parents=True, exist_ok=True)
        tabs: list[dict[str, object]] = [
            {
                "id": "watch",
                "title": "Watch",
                "intent": "watch",
                "blocks": [
                    {
                        "id": "watch-one",
                        "title": "Watch One",
                        "url": f"https://{SENTINEL}/w1",
                        "icon": "twitch",
                    },
                    {
                        "id": "watch-two",
                        "title": "Watch Two",
                        "url": f"https://{SENTINEL}/w2",
                        "icon": "kick",
                    },
                ],
            },
            {
                "id": "work",
                "title": "Work",
                "intent": "work",
                "blocks": [
                    {
                        "id": "blog",
                        "title": "Blog",
                        "url": f"https://{SENTINEL}/blog",
                    },
                    {
                        "id": "notes",
                        "title": "Notes",
                        "url": f"https://{SENTINEL}/notes",
                    },
                ],
            },
        ]
        export_rows: list[Link] = [
            (f"https://{SENTINEL}/w1", "Watch One"),
            (f"https://{SENTINEL}/w2", "Watch Two"),
            (f"https://{SENTINEL}/blog", "Blog"),
            (f"https://{SENTINEL}/notes", "Notes"),
        ]
        if with_screens:
            tabs.extend(
                [
                    {
                        "id": "support-free",
                        "title": "Free Support",
                        "intent": "free",
                        "screen": "support",
                        "blocks": [
                            {
                                "id": "share",
                                "title": "Share",
                                "url": f"https://{SENTINEL}/share",
                            },
                            {
                                "id": "follow",
                                "title": "Follow",
                                "url": f"https://{SENTINEL}/follow",
                            },
                        ],
                    },
                    {
                        "id": "contact-me",
                        "title": "Contact",
                        "intent": "contact",
                        "screen": "contact",
                        "blocks": [
                            {
                                "id": "mail",
                                "title": "Mail",
                                "url": f"https://{SENTINEL}/mail",
                            },
                            {
                                "id": "form",
                                "title": "Form",
                                "url": f"https://{SENTINEL}/form",
                            },
                        ],
                    },
                ]
            )
            export_rows.extend(
                [
                    (f"https://{SENTINEL}/mail", "Mail"),
                    (f"https://{SENTINEL}/form", "Form"),
                    (f"https://{SENTINEL}/share", "Share"),
                    (f"https://{SENTINEL}/follow", "Follow"),
                ]
            )
        config: dict[str, object] = {
            "version": 1,
            "creator": {"name": "Example Creator"},
            "page": {
                "layout": "stack",
                "density": "compact",
                "status": {"text": "Live Friday at 8 PM"},
                "watch": ["watch-one", "watch-two"],
            },
            "tabs": tabs,
        }
        cfg = subdir / "site.yaml"
        cfg.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
        out_dir = subdir / "out"
        assert main(["build", "--config", str(cfg), "--out", str(out_dir)]) == 0
        export = write_json(subdir, export_rows)
        return out_dir, export, cfg

    out_dir, export, cfg = build_compact_stack(tmp_path / "screens")
    capsys.readouterr()

    # Baseline passes with tabs checked: ok
    code, out, err = run(capsys, out_dir, export, "--config", str(cfg))
    assert code == 0, out + err
    assert "tabs checked: ok" in out
    no_leak(out, err)

    root_path = out_dir / "index.html"
    orig_root = root_path.read_text(encoding="utf-8")
    support_path = out_dir / "support" / "index.html"
    orig_support = support_path.read_text(encoding="utf-8")

    # 1. Altered smart-screens label on root fails parity
    root_path.write_text(
        orig_root.replace(">Support</a>", ">Donate</a>"), encoding="utf-8"
    )
    code, out, err = run(capsys, out_dir, export, "--config", str(cfg))
    assert code == 1
    assert "tab bar issues: 1 (page#1:tabs-mismatch)" in out
    assert "Donate" not in out + err
    no_leak(out, err)

    # 2. Removed smart-screens nav on root fails parity
    root_path.write_text(
        orig_root.replace('class="smart-screens"', 'class="other-nav"'),
        encoding="utf-8",
    )
    code, out, err = run(capsys, out_dir, export, "--config", str(cfg))
    assert code == 1
    assert "tab bar issues: 1 (page#1:missing-nav)" in out
    no_leak(out, err)

    # 3. Altered smart-screens order on root fails parity
    reordered_root = orig_root.replace(
        '<li><a class="smart-screen-tab" href="support/">Support</a></li>\n'
        '<li><a class="smart-screen-tab" href="contact/">Contact</a></li>',
        '<li><a class="smart-screen-tab" href="contact/">Contact</a></li>\n'
        '<li><a class="smart-screen-tab" href="support/">Support</a></li>',
    )
    assert reordered_root != orig_root
    root_path.write_text(reordered_root, encoding="utf-8")
    code, out, err = run(capsys, out_dir, export, "--config", str(cfg))
    assert code == 1
    assert "tab bar issues: 1 (page#1:tabs-mismatch)" in out
    no_leak(out, err)

    # 4. Wrong aria-current on a screen page fails parity
    root_path.write_text(orig_root, encoding="utf-8")
    support_path.write_text(
        orig_support.replace(' aria-current="page"', ""), encoding="utf-8"
    )
    code, out, err = run(capsys, out_dir, export, "--config", str(cfg))
    assert code == 1
    assert "tab bar issues: 1" in out
    assert ":aria-current)" in out
    no_leak(out, err)

    # 5. Missing configured screen page fails parity
    support_path.unlink()
    code, out, err = run(capsys, out_dir, export, "--config", str(cfg))
    assert code == 1
    assert "tab bar issues:" in out
    assert "missing-page:screen#1" in out
    no_leak(out, err)

    # 6. Stack without configured screens rejects unexpected smart-screens nav
    out_noscr, exp_noscr, cfg_noscr = build_compact_stack(
        tmp_path / "noscreens", with_screens=False
    )
    capsys.readouterr()
    assert run(capsys, out_noscr, exp_noscr, "--config", str(cfg_noscr))[0] == 0
    ns_root = out_noscr / "index.html"
    ns_root.write_text(
        ns_root.read_text(encoding="utf-8").replace(
            '<div class="smart-groups">',
            '<nav class="smart-screens"><ul>'
            '<li><a href="./" aria-current="page">Links</a></li>'
            '</ul></nav><div class="smart-groups">',
        ),
        encoding="utf-8",
    )
    code, out, err = run(capsys, out_noscr, exp_noscr, "--config", str(cfg_noscr))
    assert code == 1
    assert "tab bar issues: 1 (page#1:unexpected-nav)" in out
    no_leak(out, err)


@pytest.mark.parametrize(
    "bad_rule",
    [
        "/old /new 999\n",
        "/old /new 200\n",
        "/old /new 307\n",
        "/old /new 0301\n",
        "old /new 301\n",
        "//evil.example/a /new 301\n",
        "/../secret /new 301\n",
        "/a//b /new 301\n",
        "/old?q=1 /new 301\n",
        "/old https://evil.example/ 301\n",
        "/old //evil.example/ 301\n",
        "/old /../escape 301\n",
        "/old /new?q=1 301\n",
        "/old /# 301\n",
        f"/old /new {'1' * 5000}\n",
    ],
)
def test_invalid_built_redirects_rules_exit_2_without_traceback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], bad_rule: str
) -> None:
    site = write_site(tmp_path, links=[A])
    (site / "_redirects").write_text(bad_rule, encoding="utf-8")
    code, out, err = run(capsys, site, write_json(tmp_path, [A]))
    assert code == 2
    assert "Traceback" not in err
    assert "ValueError" not in err
    no_leak(out, err)


def test_valid_built_redirects_rules_pass_without_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    site = write_site(tmp_path, links=[A])
    (site / "_redirects").write_text(
        "# comment\n/old / 301\n/legacy/ /support/#group-free 302\n",
        encoding="utf-8",
    )
    code, out, err = run(capsys, site, write_json(tmp_path, [A]))
    assert code == 0, out + err
    no_leak(out, err)


def test_duplicate_data_link_id_cannot_hide_missing_sponsored_rel(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out_dir, export, cfg, _ = _build_full_site(tmp_path)
    capsys.readouterr()
    data = json.loads(export.read_text(encoding="utf-8"))
    for row in data["links"]:
        row.pop("affiliate", None)
    export.write_text(json.dumps(data), encoding="utf-8")

    root = out_dir / "index.html"
    html = root.read_text(encoding="utf-8")
    tag = re.search(r'<a\b[^>]*\brel="sponsored[^"]*"[^>]*>', html)
    assert tag is not None
    ident = re.search(r'data-link-id="([^"]+)"', tag.group(0))
    assert ident is not None
    stripped = tag.group(0).replace("sponsored ", "")
    duplicate = anchor_link(
        f"https://{SENTINEL}/dup", "Duplicate", ident.group(1), affiliate=True
    )
    html = html.replace(tag.group(0), stripped, 1)
    root.write_text(html.replace("<footer", duplicate + "<footer", 1), encoding="utf-8")

    code, out, err = run(capsys, out_dir, export, "--config", str(cfg))
    assert code == 1
    assert "affiliate rel mismatch: 1" in out
    no_leak(out, err)


@pytest.mark.parametrize(
    "bad_rule",
    ["/old /new 301\x1c", "/old /new 301\x1d", "/old /new 301\u2028"],
)
def test_built_redirects_rejects_control_line_separators(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], bad_rule: str
) -> None:
    site = write_site(tmp_path, links=[A])
    (site / "_redirects").write_text(bad_rule + "\n", encoding="utf-8")
    code, out, err = run(capsys, site, write_json(tmp_path, [A]))
    assert code == 2
    assert "Traceback" not in err
    no_leak(out, err)


@pytest.mark.parametrize(
    ("source", "target"),
    [("\t/old", "/new"), ("/old", "\t/new")],
)
def test_manifest_redirects_rejects_leading_tab_or_control_chars(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    source: str,
    target: str,
) -> None:
    out_dir, export, _, manifest = _build_full_site(tmp_path, with_redirects=True)
    capsys.readouterr()
    raw = json.loads(manifest.read_text(encoding="utf-8"))
    raw["redirects"] = {source: target}
    bad = tmp_path / "m-control.json"
    bad.write_text(json.dumps(raw), encoding="utf-8")
    (out_dir / "_redirects").write_text("/old /new 301\n", encoding="utf-8")
    code, out, err = run(capsys, out_dir, export, "--manifest", str(bad))
    assert code == 2
    assert "Traceback" not in err
    no_leak(out, err)


def test_render_bounds_oversized_synthetic_reference() -> None:
    output = render(Report(extra=["page#" + "9" * 100000]), accept_redirects=False)
    assert "ref#1" in output
    assert "9" * 20 not in output
    assert len(output) < 500


def test_repeated_profile_button_sponsored_drift_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root_html = page(links=[A], profile=B, disclosure="Affiliate disclosure.").replace(
        'class="profile-button" id="kit" href="' + B[0] + '" rel="noopener noreferrer"',
        'class="profile-button" id="kit" href="'
        + B[0]
        + '" rel="sponsored noopener noreferrer"',
    )
    more_html = page(links=[C], profile=B)
    site = write_site(tmp_path, {"": root_html, "more": more_html})
    export = tmp_path / "export.json"
    export.write_text(
        json.dumps(
            {
                "links": [
                    {"url": A[0], "label": A[1]},
                    {"url": B[0], "label": B[1], "affiliate": True},
                    {"url": C[0], "label": C[1]},
                ]
            }
        ),
        encoding="utf-8",
    )
    code, out, err = run(capsys, site, export)
    assert code == 1
    assert "icon row differs on 1 page" in out
    no_leak(out, err)


def test_config_platform_tab_link_checked_for_target_and_omission(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config: dict[str, object] = {
        "version": 1,
        "creator": {"name": "Example Creator"},
        "tabs": [
            {
                "id": "links",
                "title": "Links",
                "blocks": [
                    {
                        "id": "plats",
                        "items": [
                            {
                                "platform": "youtube",
                                "handle": "@example",
                                "url": "tab:more",
                            }
                        ],
                    },
                    {"id": "a", "title": "Alpha", "url": A[0]},
                ],
            },
            {
                "id": "more",
                "title": "More",
                "blocks": [{"id": "b", "title": "Beta", "url": B[0]}],
            },
        ],
    }
    cfg = tmp_path / "site.yaml"
    cfg.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    out_dir = tmp_path / "out"
    build_site(load_site_config(cfg), out_dir, today=date(2026, 12, 25))
    export = write_json(tmp_path, [A, B])
    code, out, err = run(capsys, out_dir, export, "--config", str(cfg))
    assert code == 0, out + err
    index = out_dir / "index.html"
    html = index.read_text(encoding="utf-8")
    pattern = re.compile(
        r'(<a[^>]*class="[^"]*platform-link[^"]*"[^>]*?)href="(?:\./)?more/"'
    )
    broken, count = pattern.subn(r'\1href="./"', html)
    if count == 0:
        pattern = re.compile(
            r'(<a[^>]*?)href="(?:\./)?more/"([^>]*class="[^"]*platform-link)'
        )
        broken, count = pattern.subn(r'\1href="./"\2', html)
    assert count == 1
    index.write_text(broken, encoding="utf-8")
    code, out, err = run(capsys, out_dir, export, "--config", str(cfg))
    assert code == 1
    assert "skipped config internal: 2" in out
    assert "config:tab#1:platform#1" in out
    assert "page#1:platform#1" in out
    no_leak(out, err)


def test_sections_layout_expired_section_omitted_matches_redirects_and_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config: dict[str, object] = {
        "version": 1,
        "page_layout": "sections",
        "creator": {"name": "Example Creator"},
        "redirects": {"tabs": {"oldpromo": "promo", "oldalways": "always"}},
        "tabs": [
            {
                "id": "links",
                "title": "Links",
                "blocks": [{"id": "a", "title": "Alpha", "url": A[0]}],
            },
            {
                "id": "promo",
                "title": "Promo",
                "blocks": [
                    {
                        "id": "p",
                        "title": "Gamma",
                        "url": C[0],
                        "show_until": "2026-12-01",
                    }
                ],
            },
            {
                "id": "always",
                "title": "Always",
                "blocks": [{"id": "b", "title": "Beta", "url": B[0]}],
            },
        ],
    }
    cfg = tmp_path / "site.yaml"
    cfg.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    out_dir = tmp_path / "out"
    build_site(load_site_config(cfg), out_dir, today=date(2026, 12, 25))
    export = write_json(tmp_path, [A, B])
    code, out, err = run(capsys, out_dir, export, "--config", str(cfg))
    assert code == 0, out + err
    assert "tabs checked: ok" in out
    no_leak(out, err)
    index = out_dir / "index.html"
    html = index.read_text(encoding="utf-8")
    assert 'id="always"' in html
    index.write_text(html.replace('id="always"', 'id="removed"'), encoding="utf-8")
    code, out, err = run(capsys, out_dir, export, "--config", str(cfg))
    assert code == 1
    assert "missing-section:tab#3" in out
    no_leak(out, err)


def test_sections_layout_platform_tab_link_to_expired_section_passes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config: dict[str, object] = {
        "version": 1,
        "page_layout": "sections",
        "creator": {"name": "Example Creator"},
        "tabs": [
            {
                "id": "links",
                "title": "Links",
                "blocks": [
                    {
                        "id": "plats",
                        "items": [
                            {
                                "platform": "youtube",
                                "handle": "@example",
                                "url": "tab:promo",
                            }
                        ],
                    },
                    {"id": "a", "title": "Alpha", "url": A[0]},
                ],
            },
            {
                "id": "promo",
                "title": "Promo",
                "blocks": [
                    {
                        "id": "p",
                        "title": "Gamma",
                        "url": C[0],
                        "show_until": "2026-12-01",
                    }
                ],
            },
        ],
    }
    cfg = tmp_path / "site.yaml"
    cfg.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    out_dir = tmp_path / "out"
    build_site(load_site_config(cfg), out_dir, today=date(2026, 12, 25))
    export = write_json(tmp_path, [A])
    code, out, err = run(capsys, out_dir, export, "--config", str(cfg))
    assert code == 0, out + err
    assert "tabs checked: ok" in out
    no_leak(out, err)


def test_config_external_platform_replaced_with_internal_link_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ext_url = f"https://{SENTINEL}/yt"
    config: dict[str, object] = {
        "version": 1,
        "creator": {"name": "Example Creator"},
        "tabs": [
            {
                "id": "links",
                "title": "Links",
                "blocks": [
                    {
                        "id": "plats",
                        "items": [
                            {
                                "platform": "youtube",
                                "handle": "@example",
                                "url": ext_url,
                            }
                        ],
                    },
                    {"id": "a", "title": "Alpha", "url": A[0]},
                ],
            }
        ],
    }
    cfg = tmp_path / "site.yaml"
    cfg.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    out_dir = tmp_path / "out"
    build_site(load_site_config(cfg), out_dir, today=date(2026, 12, 25))
    export = write_json(tmp_path, [A])
    code, out, err = run(capsys, out_dir, export, "--config", str(cfg))
    assert code == 0, out + err
    index = out_dir / "index.html"
    html = index.read_text(encoding="utf-8")
    assert f'href="{ext_url}"' in html
    index.write_text(
        html.replace(f'href="{ext_url}"', 'href="./"', 1), encoding="utf-8"
    )
    code, out, err = run(capsys, out_dir, export, "--config", str(cfg))
    assert code == 1, out + err
    assert "skipped config internal:" in out
    no_leak(out, err)
