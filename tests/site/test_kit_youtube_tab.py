# SPDX-License-Identifier: Apache-2.0
"""The kit's YouTube tab (#1258): public Data API statistics only.

Owner decision 2026-12-16: the kit shows YouTube public numbers (subscribers,
total views, video count, recent videos with views, likes and comments).
Owner decision 2026-11-19, still in force: YouTube Analytics data (watch time,
Shorts and live splits, demographics, a Studio export) never reaches a kit page
or a PDF. Synthetic data only.
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest
from test_kit_build import build, kit_doc, make_config, tree_bytes

from conftest import fake_browser_path
from kitpdfharness import fake_renderer
from reach_around.cli import main
from reach_around.config import load_site_config
from reach_around.config.handkept import HandKeptEntry, to_measure
from reach_around.config.kit import (
    DISPLAY_POLICY,
    KitConfig,
    gated_projection,
    public_projection,
)
from reach_around.config.measures import visible
from reach_around.config.youtube_public import YoutubePublic, YoutubeVideo
from reach_around.counts.history import Record, append_records
from reach_around.counts.youtube_feed import feed_youtube
from reach_around.counts.youtube_public import PROVIDER
from reach_around.kit.pdf import build_kit_pdf
from reach_around.kit.pdftext import extract_pages
from reach_around.site import kit_youtube
from reach_around.site.kit import GATED_FILE
from reach_around.site.kit_youtube import (
    RECENT_KEYS,
    ROW_KEYS,
    TAB_KEYS,
    TILE_LABELS,
    youtube_tab,
)

TODAY = date(2027, 3, 10)
CHANNEL = "UC" + "c" * 22
TITLE = "Launch day <b>recap</b> & more"


def video(n: int, **extra: Any) -> YoutubeVideo:
    base: dict[str, Any] = {
        "video_id": f"v{n:010d}"[:11],
        "title": f"Episode {n}",
        "published": date(2027, 2, n + 1),
        "views": 12_000 + n,
        "likes": 900 + n,
        "comments": 40 + n,
    }
    base.update(extra)
    return YoutubeVideo(**base)


def stats(**extra: Any) -> YoutubePublic:
    base: dict[str, Any] = {
        "channel_id": CHANNEL,
        "as_of": date(2027, 3, 8),
        "subscribers": 34_567,
        "views": 9_876_543,
        "videos": 120,
        "recent_as_of": date(2027, 3, 8),
        "recent": (video(1), video(2)),
    }
    base.update(extra)
    return YoutubePublic(**base)


def with_data(config: Any, data: YoutubePublic | None) -> Any:
    kit = config.kit.model_copy()
    kit.attach_collected_youtube(data)
    return config.model_copy(update={"kit": kit})


def built(tmp_path: Path, data: YoutubePublic | None, **doc: Any) -> tuple[str, str]:
    """The public tree text and the gated page of one build."""
    config = with_data(make_config(kit_doc(youtube_stats=True, **doc)), data)
    out, gated = build(tmp_path, config)
    return tree_bytes(out).decode("utf-8", "replace"), (gated / GATED_FILE).read_text(
        encoding="utf-8"
    )


def text_of(page: str) -> str:
    return " ".join(re.sub(r"<[^>]+>", " ", page).split())


# ---- the tab dict ----


def test_the_tab_names_youtube_links_the_channel_and_dates_the_numbers() -> None:
    tab = youtube_tab(stats(), TODAY)
    assert tab["attribution"].startswith("Source: YouTube.")
    assert "Data API" in tab["attribution"]
    assert tab["channel_url"] == f"https://www.youtube.com/channel/{CHANNEL}"
    assert tab["as_of"] == "2027-03-08" and tab["stale"] is False
    assert [(t["label"], t["value"]) for t in tab["tiles"]] == [
        ("Subscribers", "34,567"),
        ("Total views", "9,876,543"),
        ("Videos", "120"),
    ]
    row = tab["recent"]["rows"][0]
    assert row["title"] == "Episode 1"
    assert row["url"] == "https://www.youtube.com/watch?v=v0000000001"
    assert (row["published"], row["views"], row["likes"], row["comments"]) == (
        "2027-02-02",
        "12,001",
        "901",
        "41",
    )


def test_counts_of_one_to_four_print_under_5_and_zero_and_five_print_as_is() -> None:
    small = stats(
        subscribers=3,
        views=4,
        videos=1,
        recent=(
            video(1, views=2, likes=4, comments=1),
            video(2, views=0, likes=5, comments=1_000),
        ),
    )
    tab = youtube_tab(small, TODAY)
    assert [t["value"] for t in tab["tiles"]] == ["Under 5", "Under 5", "Under 5"]
    first, second = tab["recent"]["rows"]
    assert (first["views"], first["likes"], first["comments"]) == (
        "Under 5",
        "Under 5",
        "Under 5",
    )
    assert (second["views"], second["likes"], second["comments"]) == ("0", "5", "1,000")


def test_a_hidden_like_or_comment_count_prints_not_public_never_zero() -> None:
    tab = youtube_tab(stats(recent=(video(1, likes=None, comments=None),)), TODAY)
    row = tab["recent"]["rows"][0]
    assert (row["likes"], row["comments"]) == ("Not public", "Not public")


@pytest.mark.parametrize(
    ("age", "stale"), [(0, False), (29, False), (30, False), (31, True), (400, True)]
)
def test_statistics_older_than_30_days_are_marked_out_of_date(
    age: int, stale: bool
) -> None:
    day = date.fromordinal(TODAY.toordinal() - age)
    tab = youtube_tab(stats(as_of=day, recent_as_of=day), TODAY)
    assert tab["stale"] is stale
    assert tab["recent"]["stale"] is stale


def test_a_channel_with_no_recent_videos_has_no_recent_block() -> None:
    tab = youtube_tab(stats(recent=(), recent_as_of=None), TODAY)
    assert tab["recent"] is None


def test_the_tab_has_only_the_public_keys() -> None:
    """The structural guard: a new key (an Analytics field would be one) fails
    here until someone decides it is public data."""
    tab = youtube_tab(stats(), TODAY)
    assert set(tab) == TAB_KEYS
    assert set(tab["recent"]) == RECENT_KEYS
    assert all(set(row) == ROW_KEYS for row in tab["recent"]["rows"])
    assert {t["label"] for t in tab["tiles"]} <= set(TILE_LABELS)
    printed = [tab["heading"], tab["attribution"], tab["channel_link"]]
    printed += [t["label"] for t in tab["tiles"]]
    words = set(re.findall(r"[a-z]+", " ".join(printed).lower()))
    assert not words & {"watch", "minutes", "demographics", "shorts", "geography"}


def test_the_tab_guard_bites_when_an_analytics_key_is_added() -> None:
    tab = youtube_tab(stats(), TODAY)
    tab["watch_minutes"] = "1,000"
    assert set(tab) != TAB_KEYS


# ---- the pages ----


def test_the_gated_page_shows_the_tab_and_the_public_tree_does_not(
    tmp_path: Path,
) -> None:
    public, gated = built(tmp_path, stats())
    text = text_of(gated)
    assert "YouTube public statistics" in text
    assert "Source: YouTube." in text
    assert f'href="https://www.youtube.com/channel/{CHANNEL}"' in gated
    assert "View the channel on YouTube" in text
    assert "Subscribers 34,567" in text and "Total views 9,876,543" in text
    assert 'href="https://www.youtube.com/watch?v=v0000000001"' in gated
    assert "2027-03-08" in text
    assert "(out of date)" not in text
    for needle in ("YouTube public statistics", "34,567", "Episode 1", CHANNEL):
        assert needle not in public, needle


def test_a_stale_tab_says_out_of_date_on_the_page(tmp_path: Path) -> None:
    old = date(2027, 1, 1)
    _, gated = built(tmp_path, stats(as_of=old, recent_as_of=old))
    assert text_of(gated).count("(out of date)") == 2


def test_a_title_is_escaped_on_the_page(tmp_path: Path) -> None:
    data = stats(recent=(video(1, title=TITLE),))
    _, gated = built(tmp_path, data)
    assert "Launch day &lt;b&gt;recap&lt;/b&gt; &amp; more" in gated
    assert "<b>recap</b>" not in gated


def test_the_switch_off_prints_nothing_even_with_data(tmp_path: Path) -> None:
    config = with_data(make_config(kit_doc(partners=[{"name": "Acme"}])), stats())
    out, gated = build(tmp_path, config)
    page = (gated / GATED_FILE).read_text(encoding="utf-8")
    assert "YouTube public statistics" not in page
    assert "34,567" not in page and "34,567" not in tree_bytes(out).decode(
        "utf-8", "replace"
    )


def test_the_switch_on_with_no_collected_data_warns_and_prints_no_tab(
    tmp_path: Path,
) -> None:
    config = make_config(kit_doc(youtube_stats=True))
    out, gated = tmp_path / "public", tmp_path / "gated"
    from reach_around.site.build import build_site

    manifest = build_site(config, out, today=TODAY, gated_out=gated)
    assert any("kit.youtube_stats is on" in w for w in manifest.warnings)
    assert "YouTube public statistics" not in (gated / GATED_FILE).read_text("utf-8")


def test_the_value_cannot_be_typed_in_the_config() -> None:
    with pytest.raises(ValueError, match="not allowed"):
        make_config(kit_doc(youtube_stats=True, collected_youtube={"views": 1}))
    with pytest.raises(ValueError, match="youtube_stats"):
        make_config(kit_doc(youtube_stats="yes"))


def test_the_switch_is_a_gated_field_and_stays_out_of_the_public_projection() -> None:
    assert DISPLAY_POLICY["youtube_stats"] == "gated"
    kit = KitConfig.model_validate({**kit_doc(youtube_stats=True)})
    assert "youtube_stats" not in public_projection(kit, None)
    assert gated_projection(kit, None)["youtube_stats"] is True
    assert kit.has_gated_content


# ---- the history is read only when the tab is on, and only the public tag ----

NUMBERS = f"""\
numbers:
  history_file: history/social.jsonl
  sources:
    - {{platform: youtube, kind: youtube, channel_id: {CHANNEL}, public_stats: true}}
"""
SITE = """\
version: 1
creator: {name: Example Creator}
tabs:
  - id: start
    title: Start
    blocks:
      - id: socials
        items:
          - {platform: youtube, handle: "@example", url: "https://example.com/yt"}
features: {kit_gate: true}
privacy:
  controller_name: Example Creator
  contact: example.com/contact
kit:
  title: Example Creator media kit
  about: A fake creator used in tests.
  youtube_stats: SWITCH
NUMBERS"""

STAMP = "2026-12-05T06:00:00Z"
NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
# Values an Analytics collector or a Studio export would hold; each is distinct
# from every public number above and prints in more than one form.
ANALYTICS = {
    "views_1d": 642_817,
    "watch_minutes_1d": 1_234_567_890,
    "demo_a18_24_f": 4_025,
    "geo_us_views": 765_432,
}
ANALYTICS_FORMS = (
    "642,817",
    "642817",
    "642.8k",
    "1,234,567,890",
    "1234567890",
    "1.2B",
    "4,025",
    "4025",
    "765,432",
    "765432",
    "765.4k",
)


def public_records() -> list[Record]:
    note = '{"v":"v0000000001","p":"2026-12-01","t":"Episode One"}'
    return [
        Record(
            "youtube", "subscribers", 34_567, STAMP, "api", "r", api_provider=PROVIDER
        ),
        Record(
            "youtube",
            "channel_views",
            9_876_543,
            STAMP,
            "api",
            "r",
            note=f'{{"c":"{CHANNEL}"}}',
            api_provider=PROVIDER,
        ),
        Record(
            "youtube",
            "channel_videos",
            120,
            STAMP,
            "api",
            "r",
            note="n",
            api_provider=PROVIDER,
        ),
        Record(
            "youtube",
            "video_01_views",
            12_001,
            STAMP,
            "api",
            "r",
            note=note,
            api_provider=PROVIDER,
        ),
        Record(
            "youtube",
            "video_01_likes",
            901,
            STAMP,
            "api",
            "r",
            note="n",
            api_provider=PROVIDER,
        ),
    ]


def analytics_records(stamp: str = "2026-12-06T01:00:00Z") -> list[Record]:
    """Analytics rows, one day AFTER the public snapshot and some named like a
    public metric, so a reader that picks 'the newest' would take them."""
    rows = [
        Record(
            "youtube",
            m,
            v,
            stamp,
            "api",
            "r",
            note="n",
            api_provider="youtube_analytics",
        )
        for m, v in ANALYTICS.items()
    ]
    rows += [
        Record(
            "youtube",
            "subscribers",
            642_817,
            stamp,
            "api",
            "r",
            api_provider="youtube_analytics",
        ),
        Record(
            "youtube",
            "channel_views",
            1_234_567_890,
            stamp,
            "api",
            "r",
            note='{"c":"UCzzzzzzzzzzzzzzzzzzzzzz"}',
            api_provider="youtube_analytics",
        ),
        Record(
            "youtube",
            "video_01_views",
            765_432,
            stamp,
            "api",
            "r",
            note='{"v":"v9999999999x","p":"2026-12-04","t":"Analytics title"}',
            api_provider="youtube_analytics",
        ),
    ]
    return rows


def instance(
    root: Path, switch: str = "true", history: list[Record] | None = None
) -> Path:
    root.mkdir(parents=True)
    (root / "history").mkdir()
    config = root / "site.yaml"
    config.write_text(
        SITE.replace("SWITCH", switch).replace("NUMBERS", NUMBERS), encoding="utf-8"
    )
    if history:
        append_records(root / "history" / "social.jsonl", history, now=NOW)
    return config


def all_text(root: Path) -> str:
    return "\n".join(
        p.read_bytes().decode("utf-8", "replace")
        for p in sorted(root.rglob("*"))
        if p.is_file()
    )


def test_feed_attaches_the_public_snapshot_and_nothing_else(tmp_path: Path) -> None:
    config_path = instance(
        tmp_path / "a", history=public_records() + analytics_records()
    )
    fed = feed_youtube(load_site_config(config_path), config_path)
    assert fed.kit is not None
    data = fed.kit.collected_youtube
    assert data is not None
    assert (data.subscribers, data.views, data.videos) == (34_567, 9_876_543, 120)
    assert data.channel_id == CHANNEL
    assert [v.title for v in data.recent] == ["Episode One"]
    assert "Analytics" not in repr(data)
    assert all(str(v) not in repr(data) for v in ANALYTICS.values())


def test_feed_leaves_the_config_alone_when_the_switch_is_off(tmp_path: Path) -> None:
    config_path = instance(tmp_path / "a", "false", public_records())
    config = load_site_config(config_path)
    assert feed_youtube(config, config_path) is config


def test_the_history_file_is_not_opened_unless_the_tab_is_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import builtins
    import io
    import os

    off = instance(tmp_path / "off", "false", public_records() + analytics_records())
    on = instance(tmp_path / "on", "true", public_records())
    opened: list[str] = []

    def spy(real: Any) -> Any:
        def inner(path: Any, *a: Any, **kw: Any) -> Any:
            if isinstance(path, str | os.PathLike) and str(path).endswith(
                "social.jsonl"
            ):
                opened.append(str(path))
            return real(path, *a, **kw)

        return inner

    monkeypatch.setattr(builtins, "open", spy(builtins.open))
    monkeypatch.setattr(io, "open", spy(io.open))
    monkeypatch.setattr(os, "open", spy(os.open))
    out, gated = tmp_path / "out-off", tmp_path / "gated-off"
    args = ["build", "--config", str(off), "--out", str(out), "--gated-out", str(gated)]
    assert main(args) == 0
    assert opened == []
    # negative case: the spy sees a real read once the tab is on
    out, gated = tmp_path / "out-on", tmp_path / "gated-on"
    args = ["build", "--config", str(on), "--out", str(out), "--gated-out", str(gated)]
    assert main(args) == 0
    assert opened


def test_no_analytics_value_reaches_any_page_or_pdf(tmp_path: Path) -> None:
    """End to end through the CLI build and the private PDF: a history file full
    of YouTube Analytics records (some named like public metrics and newer than
    the public snapshot) changes no byte of any output, and no value or form of
    one is printed."""
    with_analytics = instance(
        tmp_path / "a", history=public_records() + analytics_records()
    )
    clean = instance(tmp_path / "b", history=public_records())
    trees: dict[str, dict[str, bytes]] = {}
    for name, config_path in (("a", with_analytics), ("b", clean)):
        out, gated = tmp_path / f"out-{name}", tmp_path / f"gated-{name}"
        args = ["build", "--config", str(config_path), "--out", str(out)]
        assert main([*args, "--gated-out", str(gated)]) == 0
        trees[name] = {
            f"{root.name.split('-')[0]}/{p.relative_to(root)}": p.read_bytes()
            for root in (out, gated)
            for p in sorted(root.rglob("*"))
            if p.is_file()
        }
    assert trees["a"] == trees["b"]
    page = (tmp_path / "gated-a" / GATED_FILE).read_text(encoding="utf-8")
    assert "34,567" in page and "Episode One" in page  # the public tab is there
    for root in ("out-a", "gated-a"):
        text = all_text(tmp_path / root)
        for form in ANALYTICS_FORMS:
            assert form not in text, (root, form)
        assert "Analytics title" not in text and "UCzzzz" not in text
    config = feed_youtube(load_site_config(with_analytics), with_analytics)
    result = build_kit_pdf(
        config,
        gated_dir=tmp_path / "gated-a",
        site_dir=tmp_path / "out-a",
        out_dir=tmp_path / "private",
        name="kit.pdf",
        created=date(2027, 3, 10),
        chromium=fake_browser_path(fake_renderer),
    )
    pdf_text = " ".join(extract_pages(result.path.read_bytes()))
    flat = "".join(pdf_text.split())
    assert "34,567" in flat and "EpisodeOne" in flat  # the tab is in the PDF
    for form in ANALYTICS_FORMS:
        assert form not in flat, form
    assert "Analyticstitle" not in flat


def test_the_leak_check_in_this_test_bites(tmp_path: Path) -> None:
    """Negative case: a tree with an Analytics value planted in it is caught by
    the same comparison."""
    config_path = instance(tmp_path / "a", history=public_records())
    out, gated = tmp_path / "out", tmp_path / "gated"
    assert (
        main(
            [
                "build",
                "--config",
                str(config_path),
                "--out",
                str(out),
                "--gated-out",
                str(gated),
            ]
        )
        == 0
    )
    page = gated / GATED_FILE
    page.write_text(page.read_text("utf-8") + "<p>642.8k</p>", encoding="utf-8")
    assert any(form in all_text(gated) for form in ANALYTICS_FORMS)


def test_a_studio_export_value_is_private_at_the_measure_level() -> None:
    """The export importer's measures carry the private floor: no audience that a
    kit page or PDF is built for may see one."""
    entry = HandKeptEntry(
        platform="youtube",
        key="views",
        value=642_817,
        as_of=date(2027, 3, 1),
        export="youtube-analytics",
        field="analytics",
    )
    measure = to_measure(entry)
    assert measure.visibility == "private"
    everyone = frozenset({"public", "gated", "private"})
    assert visible([measure], everyone) == []
    assert visible([measure], frozenset({"public", "gated"})) == []


def test_kit_youtube_never_imports_the_analytics_modules() -> None:
    import ast
    import inspect

    from reach_around.config import youtube_public
    from reach_around.counts import youtube_public as collector

    for module in (kit_youtube, youtube_public, collector):
        tree = ast.parse(inspect.getsource(module))
        names = {
            alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.Import | ast.ImportFrom)
            for alias in node.names
        } | {
            node.module or ""
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom)
        }
        assert not any("youtube_analytics" in n or "youtube_export" in n for n in names)
