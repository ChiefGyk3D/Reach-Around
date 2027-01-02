# SPDX-License-Identifier: Apache-2.0
import json
import os
import re
from datetime import date
from importlib import resources
from pathlib import Path
from typing import Any

import pytest

from reach_around.config import SiteConfig, load_site_config
from reach_around.site.build import BuildManifest, build_site, manifest_json

TODAY = date(2027, 3, 10)
ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = ROOT / "examples" / "instance" / "site.yaml"
GOLDEN = Path(__file__).parent / "golden"


def make_config(tabs: list[dict[str, Any]] | None = None, **extra: Any) -> SiteConfig:
    data: dict[str, Any] = {
        "version": 1,
        "creator": {"name": "Example Creator"},
        "tabs": tabs
        or [
            {
                "id": "start",
                "title": "Start",
                "blocks": [
                    {"id": "one", "title": "One", "url": "https://example.com/1"}
                ],
            }
        ],
    }
    data.update(extra)
    return SiteConfig.model_validate(data)


def pages(out: Path) -> list[Path]:
    # 404.html is root-relative and untracked by design; tests/site/test_not_found.py
    # covers it, so the tab and privacy page checks here leave it out.
    return sorted(p for p in out.rglob("*.html") if p != out / "404.html")


def read_all(out: Path) -> str:
    return "\n".join(p.read_text(encoding="utf-8") for p in pages(out))


def snapshot(out: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(out)): p.read_bytes()
        for p in sorted(out.rglob("*"))
        if p.is_file()
    }


def two_tabs() -> list[dict[str, Any]]:
    return [
        {
            "id": "start",
            "title": "Start",
            "blocks": [{"id": "a", "title": "A", "url": "https://example.com/a"}],
        },
        {
            "id": "socials",
            "title": "Socials",
            "blocks": [{"id": "b", "title": "B", "url": "https://example.com/b"}],
        },
    ]


def test_each_tab_has_its_own_page(tmp_path: Path) -> None:
    out = tmp_path / "out"
    build_site(make_config(two_tabs()), out, today=TODAY, assets_dir=EXAMPLE.parent)
    assert (out / "index.html").is_file()
    assert (out / "socials" / "index.html").is_file()
    assert "https://example.com/a" in (out / "index.html").read_text()
    assert "https://example.com/b" in (out / "socials" / "index.html").read_text()
    assert "https://example.com/b" not in (out / "index.html").read_text()


def test_html_in_titles_is_escaped(tmp_path: Path) -> None:
    evil = "<script>alert(1)</script>"
    config = make_config(
        [
            {
                "id": "start",
                "title": evil,
                "blocks": [
                    {
                        "id": "one",
                        "title": evil,
                        "subtitle": evil + '"quote"',
                        "url": "https://example.com/1",
                        "affiliate": True,
                    },
                    {
                        "id": "sec",
                        "title": evil,
                        "subtitle": evil,
                        "links": [
                            {"id": "two", "title": evil, "url": "https://example.com/2"}
                        ],
                    },
                ],
            }
        ],
        creator={"name": evil},
        disclosure=evil,
    )
    build_site(config, tmp_path, today=TODAY, assets_dir=EXAMPLE.parent)
    text = read_all(tmp_path)
    assert "&lt;script&gt;" in text
    # The only script tag is the external click.js; none comes from the config.
    assert text.lower().count("<script") == len(pages(tmp_path))


def test_no_script_in_any_page(tmp_path: Path) -> None:
    build_site(
        load_site_config(EXAMPLE), tmp_path, today=TODAY, assets_dir=EXAMPLE.parent
    )
    assert pages(tmp_path)
    for page in pages(tmp_path):
        # Exactly one script tag per page: the external, deferred click.js.
        text = page.read_text().lower()
        assert text.count("<script") == 1
        assert re.search(
            r'<script src="[^"]*static/click\.[0-9a-f]{20}\.js" defer></script>', text
        )
        assert 'href=""' not in page.read_text()


def test_affiliate_links_get_rel_sponsored_noopener_and_the_disclosure_is_shown(
    tmp_path: Path,
) -> None:
    config = make_config(
        [
            {
                "id": "start",
                "title": "Start",
                "blocks": [
                    {
                        "id": "aff",
                        "title": "Aff",
                        "url": "https://example.com/aff",
                        "affiliate": True,
                    }
                ],
            },
            {
                "id": "plain",
                "title": "Plain",
                "blocks": [{"id": "p", "title": "P", "url": "https://example.com/p"}],
            },
        ],
        disclosure="We may earn a commission.",
    )
    build_site(config, tmp_path, today=TODAY, assets_dir=EXAMPLE.parent)
    first = (tmp_path / "index.html").read_text()
    assert 'rel="sponsored noopener noreferrer"' in first
    assert "We may earn a commission." in first
    other = (tmp_path / "plain" / "index.html").read_text()
    assert "sponsored" not in other
    assert "We may earn a commission." not in other


def test_social_rel_me_is_emitted_only_when_enabled(tmp_path: Path) -> None:
    config = make_config(
        creator={
            "name": "Example Creator",
            "socials": [
                {
                    "name": "Verified Profile",
                    "url": "https://social.example.invalid/@creator",
                    "icon": "mastodon",
                    "rel_me": True,
                },
                {
                    "name": "Other Profile",
                    "url": "https://profile.example.invalid/creator",
                    "icon": "link",
                },
            ],
        }
    )

    build_site(config, tmp_path, today=TODAY, assets_dir=EXAMPLE.parent)

    html = (tmp_path / "index.html").read_text(encoding="utf-8")
    assert (
        'href="https://social.example.invalid/@creator" '
        'rel="me noopener noreferrer"' in html
    )
    assert (
        'href="https://profile.example.invalid/creator" '
        'rel="noopener noreferrer"' in html
    )


def test_hidden_affiliate_link_does_not_trigger_the_disclosure(
    tmp_path: Path,
) -> None:
    config = make_config(
        [
            {
                "id": "start",
                "title": "Start",
                "blocks": [
                    {
                        "id": "aff",
                        "title": "Aff",
                        "url": "https://example.com/aff",
                        "affiliate": True,
                        "show_until": "2027-03-01",
                    }
                ],
            }
        ],
        disclosure="We may earn a commission.",
    )
    build_site(config, tmp_path, today=TODAY, assets_dir=EXAMPLE.parent)
    assert "commission" not in (tmp_path / "index.html").read_text()


def test_sections_use_details_summary(tmp_path: Path) -> None:
    def section(sid: str, collapsed: bool) -> dict[str, Any]:
        return {
            "id": sid,
            "title": f"Title {sid}",
            "collapsed": collapsed,
            "links": [{"id": sid + "-l", "title": "L", "url": "https://example.com/l"}],
        }

    config = make_config(
        [
            {
                "id": "start",
                "title": "Start",
                "blocks": [section("closed", True), section("opened", False)],
            }
        ]
    )
    build_site(config, tmp_path, today=TODAY, assets_dir=EXAMPLE.parent)
    text = (tmp_path / "index.html").read_text()
    details = re.findall(r"<details[^>]*>", text)
    assert len(details) == 2
    assert sum(" open" in d for d in details) == 1
    assert text.count("<summary") == 2
    assert re.search(r"<details[^>]* open>\s*<summary[^>]*>\s*Title opened", text)


def test_scheduled_link_hidden_by_today(tmp_path: Path) -> None:
    config = load_site_config(EXAMPLE)
    build_site(
        config, tmp_path / "before", today=date(2027, 2, 28), assets_dir=EXAMPLE.parent
    )
    build_site(
        config, tmp_path / "during", today=date(2027, 3, 1), assets_dir=EXAMPLE.parent
    )
    assert "tickets.example.invalid" not in read_all(tmp_path / "before")
    assert "tickets.example.invalid" in read_all(tmp_path / "during")


def test_manifest_lists_only_visible_links(tmp_path: Path) -> None:
    config = load_site_config(EXAMPLE)
    manifest = build_site(
        config, tmp_path / "a", today=date(2027, 2, 28), assets_dir=EXAMPLE.parent
    )
    assert isinstance(manifest, BuildManifest)
    assert "spring-meetup" not in manifest.links
    assert manifest.links["example-mic"] == "https://shop.example.com/mic?ref=example"
    assert "gear-picks" not in manifest.links  # sections are not links
    assert manifest.destination_kinds["example-mic"] == "link"
    assert set(manifest.destination_kinds) == set(manifest.links)
    assert json.loads(manifest_json(manifest)) == {
        "destination_kinds": manifest.destination_kinds,
        "links": manifest.links,
        "lead_retention_days": 30,
        "quote_retention_days": 30,
    }
    later = build_site(
        config, tmp_path / "b", today=date(2027, 3, 1), assets_dir=EXAMPLE.parent
    )
    assert "spring-meetup" in later.links


def test_build_never_publishes_a_manifest(tmp_path: Path) -> None:
    build_site(
        load_site_config(EXAMPLE), tmp_path, today=TODAY, assets_dir=EXAMPLE.parent
    )
    names = [p.name for p in tmp_path.rglob("*")]
    assert "index.html" in names  # something was collected
    assert not [n for n in names if "manifest" in n.lower()]
    assert "manifest" not in (tmp_path / "_headers").read_text().lower()


def test_manifest_json_has_sorted_keys(tmp_path: Path) -> None:
    manifest = build_site(
        load_site_config(EXAMPLE), tmp_path, today=TODAY, assets_dir=EXAMPLE.parent
    )
    raw = manifest_json(manifest)
    ids = list(json.loads(raw)["links"])
    assert ids == sorted(ids)
    assert raw == json.dumps(json.loads(raw), sort_keys=True, indent=2) + "\n"


def test_output_directory_is_cleaned_of_stale_files(tmp_path: Path) -> None:
    out = tmp_path / "out"
    build_site(make_config(two_tabs()), out, today=TODAY, assets_dir=EXAMPLE.parent)
    assert (out / "socials" / "index.html").is_file()
    (out / "junk.txt").write_text("old")
    build_site(make_config(two_tabs()[:1]), out, today=TODAY, assets_dir=EXAMPLE.parent)
    assert not (out / "socials").exists()
    assert not (out / "junk.txt").exists()
    assert (out / "index.html").is_file()


def test_build_refuses_an_out_dir_that_is_the_config_directory_or_a_parent(
    tmp_path: Path,
) -> None:
    conf_dir = tmp_path / "project" / "conf"
    conf_dir.mkdir(parents=True)
    conf_dir.parent.chmod(0o700)
    config_file = conf_dir / "site.yaml"
    config_file.write_text("keep me")
    for bad in (conf_dir, conf_dir.parent, tmp_path, conf_dir / ".." / "conf"):
        with pytest.raises(ValueError, match="config"):
            build_site(
                make_config(),
                bad,
                today=TODAY,
                protect=[config_file],
                assets_dir=EXAMPLE.parent,
            )
    assert config_file.read_text() == "keep me"
    # A sibling directory is fine.
    build_site(
        make_config(), conf_dir.parent / "dist", today=TODAY, protect=[config_file]
    )


def test_build_refuses_an_out_dir_that_is_a_file(tmp_path: Path) -> None:
    target = tmp_path / "file"
    target.write_text("x")
    with pytest.raises(ValueError, match="not a directory"):
        build_site(make_config(), target, today=TODAY, assets_dir=EXAMPLE.parent)


def test_every_external_link_has_rel_noopener(tmp_path: Path) -> None:
    build_site(
        load_site_config(EXAMPLE), tmp_path, today=TODAY, assets_dir=EXAMPLE.parent
    )
    seen = 0
    for page in pages(tmp_path):
        for tag in re.findall(r"<a\b[^>]*>", page.read_text()):
            href = re.search(r'href="([^"]*)"', tag)
            assert href, tag
            if href.group(1).startswith("https://"):
                seen += 1
                assert "noopener" in tag and "noreferrer" in tag, tag
    assert seen >= 4


def test_pages_declare_lang_and_viewport_and_a_title(tmp_path: Path) -> None:
    build_site(
        make_config(two_tabs()), tmp_path, today=TODAY, assets_dir=EXAMPLE.parent
    )
    assert len(pages(tmp_path)) == 3  # two tabs plus the privacy page
    for page in pages(tmp_path):
        text = page.read_text()
        assert text.startswith("<!DOCTYPE html>")
        assert '<html lang="en">' in text
        assert 'name="viewport"' in text
        assert (
            '<meta name="viewport" content="width=device-width, initial-scale=1,'
            ' viewport-fit=cover">'
        ) in text
        assert re.search(r"<title>[^<]+</title>", text)
        assert '<meta charset="utf-8">' in text


def test_stylesheet_path_resolves_from_every_page(tmp_path: Path) -> None:
    build_site(
        make_config(two_tabs()), tmp_path, today=TODAY, assets_dir=EXAMPLE.parent
    )
    for page in pages(tmp_path):
        href = re.search(r'<link rel="stylesheet" href="([^"]+)"', page.read_text())
        assert href
        assert (page.parent / href.group(1)).resolve().is_file()


def test_build_is_deterministic(tmp_path: Path) -> None:
    config = load_site_config(EXAMPLE)
    build_site(config, tmp_path / "a", today=TODAY, assets_dir=EXAMPLE.parent)
    build_site(config, tmp_path / "b", today=TODAY, assets_dir=EXAMPLE.parent)
    first = snapshot(tmp_path / "a")
    assert first
    assert first == snapshot(tmp_path / "b")


def test_package_data_is_found_by_importlib_resources() -> None:
    base = resources.files("reach_around.site")
    assert (base / "static" / "site.css").is_file()
    names = {p.name for p in (base / "templates").iterdir()}
    assert {"base.html", "tab.html"} <= names


def test_package_data_patterns_cover_templates_and_static() -> None:
    text = (ROOT / "pyproject.toml").read_text()
    assert "site/templates/*" in text and "site/static/*" in text


def test_golden_output_for_example_config(tmp_path: Path, update_golden: bool) -> None:
    out = tmp_path / "out"
    build_site(load_site_config(EXAMPLE), out, today=TODAY, assets_dir=EXAMPLE.parent)
    built = snapshot(out)
    if update_golden:
        for old in sorted(GOLDEN.rglob("*"), reverse=True):
            if old.is_file():
                old.unlink()
            else:
                old.rmdir()
        for name, data in built.items():
            target = GOLDEN / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
    expected = {
        str(p.relative_to(GOLDEN)): p.read_bytes()
        for p in sorted(GOLDEN.rglob("*"))
        if p.is_file()
    }
    assert expected, "no golden files; run pytest --update-golden"
    assert built == expected


def test_count_opted_out_notice_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from reach_around.site import privacy

    config = make_config(analytics={"count_opted_out": True})
    monkeypatch.setattr(privacy, "OPTED_OUT_NOTICE_APPROVED", False)
    with pytest.raises(ValueError, match="count_opted_out needs its privacy notice"):
        build_site(config, tmp_path / "blocked", today=TODAY, assets_dir=EXAMPLE.parent)
    assert not (tmp_path / "blocked").exists()
    monkeypatch.setattr(privacy, "OPTED_OUT_NOTICE_APPROVED", True)
    build_site(config, tmp_path / "allowed", today=TODAY, assets_dir=EXAMPLE.parent)


@pytest.mark.parametrize(
    ("views", "clicks", "event"),
    [
        (True, False, "page viewed in a separate anonymous weekly total"),
        (False, True, "link clicked in a separate anonymous weekly total"),
        (True, True, "page viewed or link clicked in separate anonymous weekly totals"),
    ],
)
def test_count_opted_out_build_uses_approved_notice(
    tmp_path: Path, views: bool, clicks: bool, event: str
) -> None:
    build_site(
        make_config(
            features={"click_tracking": clicks},
            analytics={"count_opted_out": True, "page_views": views},
        ),
        tmp_path,
        today=TODAY,
        assets_dir=EXAMPLE.parent,
    )
    html = (tmp_path / "privacy" / "index.html").read_text()
    sentence = (
        "If your browser sends Global Privacy Control or Do Not Track, the "
        "site may count the "
        + event
        + ". It does not create a visitor code or record location or referral "
        "labels for those counts."
    )
    block = html.split(
        "<li>If your browser sends Global Privacy Control or Do Not Track,", 1
    )[1].split("<p>Raw records store location", 1)[0]
    assert (
        block
        == sentence.removeprefix(
            "If your browser sends Global Privacy Control or Do Not Track,"
        )
        + "</li>\n</ul>\n"
    )
    assert "Anonymous weekly totals are eligible for deletion after 90 days." in html


def test_count_opted_out_false_keeps_output(tmp_path: Path) -> None:
    build_site(
        make_config(), tmp_path / "default", today=TODAY, assets_dir=EXAMPLE.parent
    )
    build_site(
        make_config(analytics={"count_opted_out": False}),
        tmp_path / "explicit",
        today=TODAY,
        assets_dir=EXAMPLE.parent,
    )
    assert snapshot(tmp_path / "default") == snapshot(tmp_path / "explicit")
    assert not list((tmp_path / "default" / "static").glob("anon*.js"))


def test_count_opted_out_adds_script(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from reach_around.site import privacy

    monkeypatch.setattr(privacy, "OPTED_OUT_NOTICE_APPROVED", True)
    manifest = build_site(
        make_config(analytics={"count_opted_out": True, "page_views": True}),
        tmp_path,
        today=TODAY,
        assets_dir=EXAMPLE.parent,
    )
    html = (tmp_path / "index.html").read_text()
    assert 'data-anon-counts="1"' in html
    assert "static/anon." in html
    files = list((tmp_path / "static").glob("anon.*.js"))
    assert len(files) == 1
    assert "static/" + files[0].name in manifest.inventory


def test_count_opted_out_script_tag_after_links_without_defer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from reach_around.site import privacy

    monkeypatch.setattr(privacy, "OPTED_OUT_NOTICE_APPROVED", True)
    build_site(
        make_config(analytics={"count_opted_out": True, "page_views": True}),
        tmp_path,
        today=TODAY,
        assets_dir=EXAMPLE.parent,
    )
    html = (tmp_path / "index.html").read_text()
    scripts = list(
        re.finditer(
            r'<script\b[^>]*\bsrc="[^"]*static/anon\.[^"]+"[^>]*></script>', html
        )
    )
    assert len(scripts) == 1
    tag = scripts[0]
    assert not re.search(r"\s(?:defer|async)(?:\s|=|>)", tag.group())
    assert html.rfind("</a>") < tag.start() < tag.end() < html.index("</body>")


def test_read_only_parent_falls_back_with_warning(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "out"
    out.mkdir()
    (out / "old").write_text("old")
    tmp_path.chmod(0o555)
    try:
        build_site(make_config(), out, today=TODAY)
        assert (out / "index.html").is_file()
        assert not (out / "old").exists()
        err = capsys.readouterr().err
        assert "not atomic because the output parent is read-only" in err
    finally:
        tmp_path.chmod(0o700)


def test_public_build_write_failure_preserves_old_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from reach_around.site import build as module

    tmp_path.chmod(0o700)
    out = tmp_path / "out"
    build_site(make_config(), out, today=TODAY)
    before = snapshot(out)
    writer = module._write

    def fail_after_first(stage: Path, files: dict[Path, bytes]) -> None:
        first = next(iter(files))
        writer(stage, {first: files[first]})
        raise OSError("injected write failure")

    monkeypatch.setattr(module, "_write", fail_after_first)
    with pytest.raises(OSError, match="injected"):
        build_site(make_config(two_tabs()), out, today=TODAY)
    assert snapshot(out) == before
    assert not list(tmp_path.glob(".out.staging-*"))


def test_public_build_replaces_and_cleans_stale_stage(tmp_path: Path) -> None:
    tmp_path.chmod(0o700)
    out = tmp_path / "out"
    build_site(make_config(), out, today=TODAY)
    (out / "old").write_text("old")
    stale = tmp_path / ".out.staging-12345678"
    stale.mkdir(mode=0o700)
    stale.chmod(0o700)
    _build_marker(stale)
    (stale / "partial").write_text("partial")
    untouched = tmp_path / ".out.staging-abcdefgh"
    untouched.mkdir(mode=0o700)
    untouched.chmod(0o700)
    link = tmp_path / ".out.staging-87654321"
    link.symlink_to(stale, target_is_directory=True)
    build_site(make_config(two_tabs()), out, today=TODAY)
    assert not (out / "old").exists()
    assert (out / "socials" / "index.html").is_file()
    assert not stale.exists()
    assert untouched.exists()
    assert link.is_symlink()


def test_stage_keeps_owner_marker_during_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from reach_around.site import build as module

    tmp_path.chmod(0o700)
    original = module._write

    def check_marker(stage: Path, files: dict[Path, bytes]) -> None:
        assert stage.with_name(stage.name + ".owner").is_file()
        assert not (stage / ".reach-around-stage-owner").exists()
        original(stage, files)

    monkeypatch.setattr(module, "_write", check_marker)
    build_site(make_config(), tmp_path / "out", today=TODAY)


def test_public_build_swap_failure_restores_old_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tmp_path.chmod(0o700)
    out = tmp_path / "out"
    build_site(make_config(), out, today=TODAY)
    before = snapshot(out)
    rename = Path.rename

    def fail_stage(self: Path, target: Path) -> Path:
        if self.name.startswith(".out.staging-"):
            raise OSError("injected swap failure")
        return rename(self, target)

    monkeypatch.setattr(Path, "rename", fail_stage)
    with pytest.raises(OSError, match="injected"):
        build_site(make_config(two_tabs()), out, today=TODAY)
    assert snapshot(out) == before
    assert not (tmp_path / ".out.previous").exists()
    assert not list(tmp_path.glob(".out.staging-*"))


def test_crashed_swap_recovers_previous_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from reach_around.site import build as module

    out = tmp_path / "out"
    build_site(make_config(), out, today=TODAY)
    before = snapshot(out)
    rename = Path.rename

    def crash(self: Path, target: Path) -> Path:
        result = rename(self, target)
        if self == out:
            raise SystemExit("injected crash")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rename", crash)
        with pytest.raises(SystemExit, match="injected crash"):
            build_site(make_config(two_tabs()), out, today=TODAY)
    assert not out.exists()

    def stop_after_recovery(*args: object, **kwargs: object) -> None:
        raise OSError("recovery observed")

    with monkeypatch.context() as patch:
        patch.setattr(module, "_write", stop_after_recovery)
        with pytest.raises(OSError, match="recovery observed"):
            build_site(make_config(two_tabs()), out, today=TODAY)
    assert snapshot(out) == before
    build_site(make_config(two_tabs()), out, today=TODAY)
    assert (out / "socials" / "index.html").is_file()


def test_ambiguous_previous_trees_fail_closed(tmp_path: Path) -> None:
    out = tmp_path / "out"
    for name in (".out.previous-12345678", ".out.previous-abcdefgh"):
        backup = tmp_path / name
        backup.mkdir()
        _build_marker(backup)
    foreign = tmp_path / ".out.previous-foreign-name"
    foreign.mkdir()
    (tmp_path / (foreign.name + ".owner")).write_text("owner")
    with pytest.raises(ValueError, match="multiple previous output trees") as error:
        build_site(make_config(), out, today=TODAY)
    assert "12345678" in str(error.value) and "abcdefgh" in str(error.value)
    assert not out.exists()
    assert foreign.exists()
    assert len([p for p in tmp_path.glob(".out.previous-*") if p.is_dir()]) == 3


def test_publish_restricts_existing_output_mode(tmp_path: Path) -> None:
    from reach_around.site.build import _publish

    out = tmp_path / "out"
    out.mkdir()
    (out / "old").write_text("old")
    out.chmod(0o777)
    _publish(out, {Path("sub/file"): b"new"}, lambda _: None)
    assert all(not (p.stat().st_mode & 0o022) for p in (out, *out.rglob("*")))


def test_publish_refuses_root_widened_after_validation(tmp_path: Path) -> None:
    from reach_around.site.build import _publish

    out = tmp_path / "out"
    out.mkdir()
    (out / "old").write_text("old")

    def widen(_: dict[Path, bytes]) -> None:
        stage = next(p for p in tmp_path.glob(".out.staging-*") if p.is_dir())
        stage.chmod(0o777)

    with pytest.raises(ValueError, match="unsafe staged public root"):
        _publish(out, {Path("file"): b"new"}, widen)
    assert (out / "old").read_text() == "old"


def test_interrupted_stage_is_cleaned_on_next_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from reach_around.site.build import _publish

    out = tmp_path / "out"
    rename = Path.rename

    def crash(self: Path, target: Path) -> Path:
        if self.name.startswith(".out.staging-"):
            raise SystemExit("interrupted")
        return rename(self, target)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rename", crash)
        with pytest.raises(SystemExit):
            _publish(out, {Path("file"): b"new"}, lambda _: None)
    stage = next(p for p in tmp_path.glob(".out.staging-*") if p.is_dir())
    marker = stage.with_name(stage.name + ".owner")
    assert marker.is_file()
    _publish(out, {Path("file"): b"new"}, lambda _: None)
    assert not stage.exists() and not marker.exists()
    assert not (out / ".reach-around-stage-owner").exists()


def test_interrupted_after_rename_cleans_orphan_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from reach_around.site.build import _publish

    out = tmp_path / "out"
    rename = Path.rename

    def crash(self: Path, target: Path) -> Path:
        result = rename(self, target)
        if self.name.startswith(".out.staging-"):
            raise SystemExit("interrupted")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rename", crash)
        with pytest.raises(SystemExit):
            _publish(out, {Path("file"): b"new"}, lambda _: None)
    marker = next(tmp_path.glob(".out.staging-*.owner"))
    _publish(out, {Path("file"): b"new"}, lambda _: None)
    assert not marker.exists()


def test_stage_with_symlink_or_foreign_marker_is_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from reach_around.site.build import _publish

    link_stage = tmp_path / ".out.staging-12345678"
    link_stage.mkdir()
    target = tmp_path / "target"
    target.write_text("owner")
    link_stage.with_name(link_stage.name + ".owner").symlink_to(target)
    foreign_stage = tmp_path / ".out.staging-abcdefgh"
    foreign_stage.mkdir()
    foreign_marker = foreign_stage.with_name(foreign_stage.name + ".owner")
    foreign_marker.write_text("owner")
    lstat = Path.lstat

    def foreign(self: Path, *args: object, **kwargs: object) -> os.stat_result:
        result = lstat(self, *args, **kwargs)
        if self == foreign_marker:
            values = list(result)
            values[4] = os.getuid() + 1
            return os.stat_result(values)
        return result

    monkeypatch.setattr(Path, "lstat", foreign)
    _publish(tmp_path / "out", {Path("file"): b"new"}, lambda _: None)
    assert link_stage.is_dir() and foreign_stage.is_dir()
    assert foreign_marker.exists()


def _build_marker(directory: Path) -> None:
    info = directory.lstat()
    marker = directory.with_name(directory.name + ".owner")
    marker.write_text(
        json.dumps(
            {
                "uid": os.getuid(),
                "dev": info.st_dev,
                "ino": info.st_ino,
                "token": "a" * 32,
            }
        )
    )
    marker.chmod(0o600)


def test_substituted_stage_is_not_deleted(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from reach_around.site.build import _publish

    tmp_path.chmod(0o700)
    stage = tmp_path / ".out.staging-12345678"
    stage.mkdir()
    _build_marker(stage)
    stage.rename(tmp_path / "original")
    stage.mkdir()
    (stage / "keep").write_text("keep")
    _publish(tmp_path / "out", {Path("file"): b"new"}, lambda _: None)
    assert (stage / "keep").read_text() == "keep"
    assert "warning: untrusted" in capsys.readouterr().err


def test_substituted_backup_is_not_restored(tmp_path: Path) -> None:
    from reach_around.site.build import _publish

    tmp_path.chmod(0o700)
    backup = tmp_path / ".out.previous-12345678"
    backup.mkdir()
    _build_marker(backup)
    backup.rename(tmp_path / "original")
    backup.mkdir()
    (backup / "attacker").write_text("keep")
    _publish(tmp_path / "out", {Path("file"): b"new"}, lambda _: None)
    assert (backup / "attacker").exists()
    assert not (tmp_path / "out" / "attacker").exists()


def test_malformed_marker_is_ignored(tmp_path: Path) -> None:
    from reach_around.site.build import _publish

    tmp_path.chmod(0o700)
    stage = tmp_path / ".out.staging-12345678"
    stage.mkdir()
    marker = stage.with_name(stage.name + ".owner")
    marker.write_text('{"uid": true}')
    marker.chmod(0o600)
    _publish(tmp_path / "out", {Path("file"): b"new"}, lambda _: None)
    assert stage.is_dir() and marker.exists()


def test_unsafe_parent_fails_before_touching_entries(tmp_path: Path) -> None:
    from reach_around.site.build import _publish

    tmp_path.chmod(0o770)
    sentinel = tmp_path / ".out.staging-12345678.owner"
    sentinel.write_text("keep")
    with pytest.raises(ValueError, match="unsafe output parent"):
        _publish(tmp_path / "out", {Path("file"): b"new"}, lambda _: None)
    assert sentinel.read_text() == "keep"
    assert not (tmp_path / "out").exists()


def test_world_writable_sticky_parent_is_accepted(tmp_path: Path) -> None:
    from reach_around.site.build import _publish

    tmp_path.chmod(0o1777)
    _publish(tmp_path / "out", {Path("file"): b"new"}, lambda _: None)
    assert (tmp_path / "out" / "file").read_bytes() == b"new"


@pytest.mark.parametrize("kind", ["staging", "previous"])
def test_cleanup_substitution_survives(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    kind: str,
) -> None:
    from reach_around.site.build import _publish

    out = tmp_path / "out"
    out.mkdir()
    (out / "old").write_text("old")
    target = tmp_path / f".out.{kind}-12345678"
    target.mkdir()
    _build_marker(target)
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "attacker").write_text("safe")
    original = os.rename
    swapped = False

    def swap(self: Path, destination: Path) -> None:
        nonlocal swapped
        if self == target and not swapped:
            swapped = True
            original(self, tmp_path / "saved")
            original(victim, self)
        return original(self, destination)

    monkeypatch.setattr(os, "rename", swap)
    _publish(out, {Path("file"): b"new"}, lambda _: None)
    assert swapped and (target / "attacker").read_text() == "safe"
    assert "identity changed" in capsys.readouterr().err


@pytest.mark.parametrize("kind", ["staging", "previous"])
def test_publication_substitution_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    from reach_around.site.build import _publish

    out = tmp_path / "out"
    if kind == "staging":
        out.mkdir()
        (out / "old").write_text("old")
    else:
        backup = tmp_path / ".out.previous-12345678"
        backup.mkdir()
        (backup / "old").write_text("old")
        _build_marker(backup)
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "attacker").write_text("attack")
    original = Path.rename
    swapped = False

    def swap(self: Path, destination: Path) -> Path:
        nonlocal swapped
        if self.name.startswith(f".out.{kind}-") and destination == out and not swapped:
            swapped = True
            original(self, tmp_path / "saved")
            original(victim, self)
        return original(self, destination)

    monkeypatch.setattr(Path, "rename", swap)
    with pytest.raises(ValueError, match="identity changed"):
        _publish(out, {Path("file"): b"new"}, lambda _: None)
    assert swapped and not (out / "attacker").exists()
    if kind == "staging":
        assert (out / "old").read_text() == "old"


def test_quarantine_recovered_and_foreign_quarantine_preserved(tmp_path: Path) -> None:
    from reach_around.site.build import _publish

    trusted = tmp_path / ".out.quarantine-12345678"
    trusted.mkdir()
    _build_marker(trusted)
    foreign = tmp_path / ".out.quarantine-abcdef12"
    foreign.mkdir()
    (foreign / "keep").write_text("safe")
    _publish(tmp_path / "out", {Path("file"): b"new"}, lambda _: None)
    assert not trusted.exists()
    assert not trusted.with_name(trusted.name + ".owner").exists()
    assert (foreign / "keep").read_text() == "safe"


@pytest.mark.parametrize("ancestor", [False, True])
def test_publication_refuses_symlink_in_parent_chain(
    tmp_path: Path, ancestor: bool
) -> None:
    from reach_around.site.build import _publish

    real = tmp_path / "real"
    real.mkdir()
    (real / "child").mkdir()
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    parent = link / "child" if ancestor else link
    with pytest.raises(ValueError, match="link.*symlink"):
        _publish(parent / "out", {Path("file"): b"new"}, lambda _: None)
    assert not (real / ("child/out" if ancestor else "out")).exists()


def test_publication_refuses_changed_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from reach_around.site import build
    from reach_around.site.build import _publish

    parent = tmp_path / "parent"
    parent.mkdir(mode=0o700)
    replacement = tmp_path / "replacement"
    replacement.mkdir()

    original_sync = build._sync_dir

    def swap(path: Path) -> None:
        original_sync(path)
        if path.name.startswith(".out.staging-"):
            parent.rename(tmp_path / "saved")
            replacement.rename(parent)

    monkeypatch.setattr(build, "_sync_dir", swap)
    with pytest.raises(ValueError, match="identity changed"):
        _publish(parent / "out", {Path("file"): b"new"}, lambda _: None)
    assert not (parent / "out").exists()
    assert not (tmp_path / "saved" / "out").exists()
