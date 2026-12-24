# SPDX-License-Identifier: Apache-2.0
"""Collected insight figures in the kit's analytics tabs (issue #1257).

A fake history store (a ``History`` built in memory) feeds the one reader. The
synthetic figures here are made up. The public page and the public PDF must
never show one of them.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import pytest

from conftest import fake_browser_path
from kitpdfharness import TODAY, build_instance, fake_renderer, kit_doc, make_config
from reach_around.config import SiteConfig
from reach_around.config.kit import (
    AgeSplit,
    AnalyticsStat,
    Demographic,
    public_projection,
)
from reach_around.counts import insights
from reach_around.counts.history import INSTAGRAM_INSIGHTS_PROVIDER, History, Record
from reach_around.counts.instagram_insights import ACTIVITY_METRICS
from reach_around.counts.kit_collected import (
    KIT_FIGURES,
    apply_collected,
    feed_collected,
    read_collected,
)
from reach_around.kit.pdf import build_kit_pdf, build_public_kit_pdf
from reach_around.kit.pdftext import extract_pages

CREATED = date(2027, 3, 10)


def rec(
    platform: str,
    metric: str,
    value: int,
    day: str,
    *,
    provider: str | None = None,
    source: str = "api",
) -> Record:
    return Record(
        platform=platform,
        metric=metric,
        value=value,
        as_of_utc=f"{day}T09:00:00Z",
        source=source,
        run_id="run-1",
        api_provider=provider,
    )


def ig(metric: str, value: int, day: str = "2027-03-08") -> Record:
    return rec("instagram", metric, value, day, provider=INSTAGRAM_INSIGHTS_PROVIDER)


def history(*records: Record) -> History:
    return History(tuple(records))


def kit_with_rows(
    pct: float | None = 5.0, followers: int = 1000, stats: list[Any] | None = None
) -> dict[str, Any]:
    doc = kit_doc()
    doc["analytics"] = [
        {
            "platform": "instagram",
            "synced_with": "Example Social API",
            "as_of": "2027-03-01",
            "followers": followers,
            "followers_30_day_percent": pct,
            "stats": stats
            if stats is not None
            else [
                {"label": "Reach", "value": 7777},
                {"label": "Profile visits", "value": 321},
            ],
        }
    ]
    return doc


def flat(path: Path) -> str:
    return "".join(" ".join(extract_pages(path.read_bytes())).split())


def gated_text(gated: Path) -> str:
    return "\n".join(p.read_text(encoding="utf-8") for p in gated.rglob("*.html"))


def public_text(site: Path) -> str:
    return (site / "kit" / "index.html").read_text(encoding="utf-8")


def kit_of(config: SiteConfig) -> Any:
    assert config.kit is not None
    return config.kit


FOLLOWERS = (
    rec("instagram", "followers", 1000, "2027-02-08"),
    rec("instagram", "followers", 1100, "2027-03-09"),
)


def collected_history() -> History:
    return history(
        ig("reach_7d", 4321),
        ig("views_7d", 9999),
        rec("tiktok", "video_views_28d", 55555, "2027-03-07"),
        rec("threads", "views_7d", 800, "2027-03-09"),
        *FOLLOWERS,
    )


def build(
    tmp_path: Path, doc: dict[str, Any], hist: History
) -> tuple[SiteConfig, Path, Path, list[str]]:
    config, warnings = apply_collected(make_config(doc), hist, TODAY)
    built, site, gated = build_instance(tmp_path, config)
    return built, site, gated, warnings


# --- the figures reach the gated tiles, with their window -------------------


def test_collected_figures_reach_the_gated_tiles_with_window_labels(
    tmp_path: Path,
) -> None:
    _, site, gated, _ = build(tmp_path, kit_with_rows(), collected_history())
    text = gated_text(gated)
    assert "Reach, last 7 days</span><strong>4.3k</strong>" in text
    assert "Views, last 7 days</span><strong>10.0k</strong>" in text
    assert "API, as of 2027-03-08" in text
    # a typed tile with no collected counterpart stays
    assert "Profile visits" in text
    # no window is relabeled: a 7-day figure never says 30 days
    assert "Reach, last 30 days" not in text
    assert "Views, last 30 days" not in text


def test_the_windows_are_the_stored_windows() -> None:
    labels = {
        (platform, f.metric): f.window
        for platform, figures in KIT_FIGURES.items()
        for f in figures
    }
    assert labels
    for (_, metric), window in labels.items():
        days = metric.rsplit("_", 1)[1]
        assert window == f"last {days[:-1]} days"
    # every figure the kit reads is one a collector writes
    stored = set(ACTIVITY_METRICS.values()) | insights.OWNER_REPORT_ONLY
    assert {m for _, m in labels} <= stored
    # the figures whose window the vendor defines are never read
    assert "views_vendor_window" not in {m for _, m in labels}
    assert ("threads", "engagement_7d") not in labels


def test_a_figure_is_read_only_when_a_collector_wrote_it() -> None:
    hist = history(
        rec("instagram", "reach_7d", 4000, "2027-03-08", source="import"),
        rec("instagram", "views_7d", 4000, "2027-03-08"),  # no provider tag
    )
    assert read_collected(hist, TODAY).stats == {}


def test_a_stale_or_future_figure_is_not_used() -> None:
    hist = history(ig("reach_7d", 4000, "2027-01-01"), ig("views_7d", 9, "2027-04-01"))
    found = read_collected(hist, TODAY)
    assert found.stats == {}
    assert len(found.notes) == 2


# --- a typed value is overridden, with a warning naming the field ----------


def test_a_typed_value_is_overridden_with_a_warning(tmp_path: Path) -> None:
    _, _, gated, warnings = build(tmp_path, kit_with_rows(), collected_history())
    text = gated_text(gated)
    assert "7777" not in text and "7.8k" not in text  # typed Reach is gone
    assert "+5.0%" not in text  # typed percent is gone
    joined = "\n".join(warnings)
    assert "kit.analytics[0] (instagram).stats: the typed tile 'Reach'" in joined
    assert "kit.analytics[0] (instagram).followers_30_day_percent" in joined
    assert "kit.demographics[0]" not in joined  # none collected here
    assert "+10.0% last 30 days" in text  # computed: 1000 to 1100


def test_a_typed_tile_with_no_collected_counterpart_is_kept_unwarned() -> None:
    config, warnings = apply_collected(
        make_config(kit_with_rows()), history(ig("views_7d", 50)), TODAY
    )
    assert not any("Profile visits" in w for w in warnings)
    assert not any("'Reach'" in w for w in warnings)
    labels = [s.label for s in kit_of(config).analytics[0].stats]
    assert "Reach" in labels and "Profile visits" in labels
    assert "Views, last 7 days" in labels


# --- the 30-day change comes from stored follower history -------------------


def test_the_change_is_computed_from_two_points_about_30_days_apart() -> None:
    config, _ = apply_collected(
        make_config(kit_with_rows(None)), history(*FOLLOWERS), TODAY
    )
    assert kit_of(config).analytics[0].followers_30_day_percent == 10.0


@pytest.mark.parametrize(
    "points",
    [
        (rec("instagram", "followers", 1100, "2027-03-09"),),  # one point
        (  # 10 days apart
            rec("instagram", "followers", 1000, "2027-02-27"),
            rec("instagram", "followers", 1100, "2027-03-09"),
        ),
        (  # the earlier count is under the floor
            rec("instagram", "followers", 4, "2027-02-08"),
            rec("instagram", "followers", 1100, "2027-03-09"),
        ),
        (  # the newest count is under the floor (the change would pin it)
            rec("instagram", "followers", 1000, "2027-02-08"),
            rec("instagram", "followers", 3, "2027-03-09"),
        ),
        (  # the newest point is old
            rec("instagram", "followers", 1000, "2027-01-01"),
            rec("instagram", "followers", 1100, "2027-01-31"),
        ),
    ],
)
def test_without_a_usable_pair_the_change_is_left_out_never_typed(
    points: tuple[Record, ...], tmp_path: Path
) -> None:
    config, warnings = apply_collected(
        make_config(kit_with_rows(5.0)), history(*points), TODAY
    )
    assert kit_of(config).analytics[0].followers_30_day_percent is None
    assert any("no two points about 30 days apart" in w for w in warnings)
    _, site, gated = build_instance(tmp_path, config)
    assert "+5.0%" not in public_text(site)
    assert "+5.0%" not in gated_text(gated)
    assert "30-day change not shown" in public_text(site)


# --- the privacy floor ------------------------------------------------------


def test_a_count_of_three_prints_under_five(tmp_path: Path) -> None:
    hist = history(ig("reach_7d", 3), *FOLLOWERS)
    _, _, gated, _ = build(tmp_path, kit_with_rows(), hist)
    text = gated_text(gated)
    assert "Reach, last 7 days</span><strong>Under 5</strong>" in text
    assert "Reach, last 7 days</span><strong>3</strong>" not in text


def test_a_demographic_cell_under_five_is_never_a_share() -> None:
    hist = history(
        ig("fdemo_age_18_24", 600),
        ig("fdemo_age_25_34", 3),  # a stored file that skipped the collector's fold
        ig("fdemo_gender_f", 600),
        ig("fdemo_gender_m", 2),
        ig("fdemo_country_us", 600),
        ig("fdemo_country_nz", 4),
    )
    # one gender side, the age "Other" (3) and the country "other" (4) are all
    # under the floor: every group is withheld, so there is no entry at all
    assert "instagram" not in read_collected(hist, TODAY).demographics


# --- demographics -----------------------------------------------------------


def demo_history() -> History:
    return history(
        ig("fdemo_gender_f", 600),
        ig("fdemo_gender_m", 380),
        ig("fdemo_gender_u", 20),
        ig("fdemo_age_18_24", 500),
        ig("fdemo_age_25_34", 300),
        ig("fdemo_age_other", 200),
        ig("fdemo_country_us", 700),
        ig("fdemo_country_other", 300),
    )


def test_collected_demographics_feed_the_gated_block_only_what_exists(
    tmp_path: Path,
) -> None:
    config, _, gated, warnings = build(tmp_path, kit_with_rows(), demo_history())
    demos = [d for d in kit_of(config).demographics if d.platform == "instagram"]
    assert len(demos) == 1
    demo = demos[0]
    assert demo.collected and demo.gender is not None
    assert (demo.gender.male, demo.gender.female) == (39, 61)
    assert [a.all for a in demo.ages] == [50, 30, 20]
    assert all(a.male is None and a.female is None for a in demo.ages)
    assert demo.cities == []
    assert [(c.name, c.percentage) for c in demo.countries] == [("US", 70)]
    assert any(
        w.startswith("kit.demographics[0] (instagram) is ignored") for w in warnings
    )
    text = gated_text(gated)
    assert "Top countries" in text and "<summary>All</summary>" in text
    # nothing was worked out for the split the collector does not have
    assert "<summary>Male</summary>" not in text
    assert "<summary>Female</summary>" not in text
    assert "Top cities" not in text
    assert "Shares typed by the owner" not in text
    assert "Follower shares collected from the platform API" in text


def test_demographics_never_reach_the_public_projection_page_or_pdf(
    tmp_path: Path,
) -> None:
    config, site, _, _ = build(tmp_path, kit_with_rows(), demo_history())
    assert "demographics" not in public_projection(kit_of(config), None)
    page = public_text(site)
    for needle in ("Top countries", "Audience details", "18-24", "25-34"):
        assert needle not in page
    out = build_public_kit_pdf(
        config,
        site_dir=site,
        out_dir=tmp_path / "private",
        name="kit-public.pdf",
        created=CREATED,
        renderer=fake_renderer,
    ).path
    text = flat(out)
    assert "Topcountries" not in text and "18-24" not in text


def test_the_public_page_and_public_pdf_hold_none_of_the_new_figures(
    tmp_path: Path,
) -> None:
    config, site, gated, _ = build(tmp_path, kit_with_rows(), collected_history())
    page = public_text(site)
    pdf = flat(
        build_public_kit_pdf(
            config,
            site_dir=site,
            out_dir=tmp_path / "private",
            name="kit-public.pdf",
            created=CREATED,
            renderer=fake_renderer,
        ).path
    )
    for needle in ("Reach, last 7 days", "4.3k", "10.0k", "as of 2027-03-08"):
        assert needle not in page
        assert needle.replace(" ", "") not in pdf
    # the gated page does hold them (the test would otherwise prove nothing)
    assert "Reach, last 7 days" in gated_text(gated)


def test_the_private_pdf_prints_the_collected_tiles(tmp_path: Path) -> None:
    config, site, gated, _ = build(tmp_path, kit_with_rows(), demo_history())
    result = build_kit_pdf(
        config,
        gated_dir=gated,
        site_dir=site,
        out_dir=tmp_path / "private",
        name="kit.pdf",
        created=CREATED,
        chromium=fake_browser_path(fake_renderer),
    )
    text = flat(result.path)
    assert "Followersharescollectedfromtheplatform" in text


def test_the_private_pdf_prints_the_collected_tiles_with_their_window(
    tmp_path: Path,
) -> None:
    config, site, gated, _ = build(tmp_path, kit_with_rows(), collected_history())
    result = build_kit_pdf(
        config,
        gated_dir=gated,
        site_dir=site,
        out_dir=tmp_path / "private",
        name="kit.pdf",
        created=CREATED,
        chromium=fake_browser_path(fake_renderer),
    )
    assert "Reach,last7days4.3kAPI,asof2027-03-08" in flat(result.path)


# --- the model keeps its strictness for typed values ------------------------


def test_a_typed_age_row_still_needs_all_three_columns() -> None:
    with pytest.raises(ValueError):
        AgeSplit.model_validate({"range": "18-24", "all": 100})
    with pytest.raises(ValueError):
        Demographic.model_validate({"platform": "instagram", "as_of": "2027-03-01"})


def test_a_typed_stat_cannot_claim_to_be_collected() -> None:
    with pytest.raises(ValueError):
        AnalyticsStat.model_validate({"label": "x", "value": 1, "collected": True})
    assert AnalyticsStat.model_validate({"label": "x", "value": 1}).collected is False


# --- the feed from a file ---------------------------------------------------


def test_feed_collected_without_a_history_file_changes_nothing(tmp_path: Path) -> None:
    config = make_config(kit_with_rows())
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text("x", encoding="utf-8")
    same, notes = feed_collected(config, cfg_path, TODAY)
    assert same is config and notes == []


def test_feed_collected_reads_the_configured_history_file(tmp_path: Path) -> None:
    from datetime import UTC, datetime

    from reach_around.config.numbers_sources import NumbersConfig
    from reach_around.counts.history import append_records

    day = date(2026, 12, 10)  # before the real clock: a stored file must not be future
    root = tmp_path / "inst"
    (root / "history").mkdir(parents=True)
    cfg_path = root / "site.yaml"
    cfg_path.write_text("x", encoding="utf-8")
    append_records(
        root / "history" / "social.jsonl",
        [
            ig("reach_7d", 4321, "2026-12-08"),
            rec("instagram", "followers", 1000, "2026-11-09"),
            rec("instagram", "followers", 1100, "2026-12-09"),
        ],
        now=datetime(2026, 12, 10, 12, 0, tzinfo=UTC),
    )
    config = make_config(kit_with_rows()).model_copy(
        update={"numbers": NumbersConfig(history_file="history/social.jsonl")}
    )
    fed, notes = feed_collected(config, cfg_path, day)
    labels = [s.label for s in kit_of(fed).analytics[0].stats]
    assert "Reach, last 7 days" in labels
    assert kit_of(fed).analytics[0].followers_30_day_percent == 10.0
    assert any("followers_30_day_percent" in n for n in notes)
    # a history file inside the published folder is never read
    same, quiet = feed_collected(config, cfg_path, day, published=root)
    assert same is config and quiet == []
    # an unreadable file leaves the typed values and says so, without detail
    (root / "history" / "social.jsonl").write_text("not json\n", encoding="utf-8")
    kept, said = feed_collected(config, cfg_path, day)
    assert kept is config and said and "typed analytics are kept" in said[0]


# --- round 1 security review (#1257) -----------------------------------------


def test_a_computed_change_never_reaches_the_public_page_projection_or_pdf(
    tmp_path: Path,
) -> None:
    """F1: the history-derived 30-day change is gated, like the tiles."""
    config, site, gated, _ = build(tmp_path, kit_with_rows(None), history(*FOLLOWERS))
    assert "+10.0%" in gated_text(gated)  # control: the gated page holds it
    assert "+10.0%" not in public_text(site)
    assert "30-day change not shown" in public_text(site)
    projected = public_projection(kit_of(config), None)
    shown = [m for m in projected["measures"] if m.key == "followers_change_30d"]
    assert shown == []
    pdf = flat(
        build_public_kit_pdf(
            config,
            site_dir=site,
            out_dir=tmp_path / "private",
            name="kit-public.pdf",
            created=CREATED,
            renderer=fake_renderer,
        ).path
    )
    assert "+10.0%" not in pdf


def test_the_public_projection_carries_no_collected_value(tmp_path: Path) -> None:
    """F2: the projection itself, and any JSON made from it."""
    config, _, _, _ = build(tmp_path, kit_with_rows(), collected_history())
    projected = public_projection(kit_of(config), None)
    rows = projected["analytics"]
    assert rows, "the typed row stays public"
    for row in rows:
        assert row.followers_30_day_percent is None
        assert all(not s.collected for s in row.stats)
        assert [s.label for s in row.stats] == ["Profile visits"]
    dumped = "".join(row.model_dump_json() for row in rows)
    for needle in ("4321", "9999", "last 7 days", "2027-03-08", "10.0"):
        assert needle not in dumped
    # control: the gated projection holds them
    from reach_around.config.kit import gated_projection

    gated = "".join(
        r.model_dump_json() for r in gated_projection(kit_of(config), None)["analytics"]
    )
    assert "4321" in gated


def _kit_args(root: Path, site_out: Path) -> Any:
    import argparse

    return argparse.Namespace(
        config=root / "site.yaml",
        numbers=None,
        site_out=site_out,
        gated_out=root / "gated",
        out_dir=root / "out",
        date=None,
        isolation=None,
        name=None,
        overwrite=False,
        chromium=None,
        public=False,
    )


@pytest.mark.parametrize("entry", ["_run_public", "_run", "_run_private_measures"])
def test_every_kit_command_refuses_a_history_file_inside_the_site_out(
    entry: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F3: ``kit pdf`` (both halves) and ``kit private-measures`` pass the
    published folder to the reader."""
    from datetime import UTC, datetime

    from reach_around.commands import kit as kit_command
    from reach_around.config.numbers_sources import NumbersConfig
    from reach_around.counts.history import append_records

    root = tmp_path / "inst"
    site_out = root / "public"
    site_out.mkdir(parents=True)
    (root / "site.yaml").write_text("x", encoding="utf-8")
    append_records(
        site_out / "social.jsonl",
        [
            ig("reach_7d", 4321, "2026-12-08"),
            rec("instagram", "followers", 1000, "2026-11-09"),
            rec("instagram", "followers", 1100, "2026-12-09"),
        ],
        now=datetime(2026, 12, 10, 12, 0, tzinfo=UTC),
    )
    config = make_config(kit_with_rows()).model_copy(
        update={"numbers": NumbersConfig(history_file="public/social.jsonl")}
    )
    seen: list[Any] = []
    real = feed_collected

    def spy(cfg: Any, path: Path, today: date, **kw: Any) -> Any:
        seen.append(kw.get("published"))
        return real(cfg, path, today, **kw)

    class Stop(Exception):
        pass

    def stop(*_a: Any, **_k: Any) -> Any:
        raise ValueError("stop here")

    monkeypatch.setattr(kit_command, "load_site_config", lambda _p: config)
    monkeypatch.setattr(kit_command, "feed_collected", spy)
    monkeypatch.setattr(kit_command, "_creation_date", stop)
    args = _kit_args(root, site_out)
    if entry == "_run_public":
        args.gated_out = None
    getattr(kit_command, entry)(args)
    assert seen == [site_out]
    fed = kit_command._config(args)
    assert [s.label for s in kit_of(fed).analytics[0].stats] == [
        "Reach",
        "Profile visits",
    ]


def test_a_small_cell_folded_into_other_withholds_the_whole_breakdown(
    tmp_path: Path,
) -> None:
    """F4: a displayed "Other" that stands for fewer than 5 people is never a
    share, whatever the follower count printed elsewhere is."""
    hist = history(
        ig("fdemo_age_18_24", 600),
        ig("fdemo_age_25_34", 1),  # one person: folds into other
        ig("fdemo_country_us", 600),
        ig("fdemo_country_other", 2),
        ig("fdemo_gender_f", 300),
        ig("fdemo_gender_m", 300),
    )
    demo = read_collected(hist, TODAY).demographics["instagram"]
    assert demo.ages == []  # the whole age breakdown is withheld
    assert demo.countries == []  # "other" is 2 people: withheld too
    assert demo.gender is not None
    # the page: a follower count far from the breakdown total changes nothing
    config, _, gated, _ = build(tmp_path, kit_with_rows(followers=100000), hist)
    text = gated_text(gated)
    assert "18-24" not in text and "Other" not in text


def test_a_correction_changes_a_demographic_cell(tmp_path: Path) -> None:
    """F5: cells come from corrected series points."""
    base = [
        ig("fdemo_age_18_24", 600),
        ig("fdemo_age_25_34", 3),
        ig("fdemo_age_other", 400),
    ]
    raised = Record(
        platform="instagram",
        metric="fdemo_age_25_34",
        value=300,
        as_of_utc="2027-03-08T09:00:00Z",
        source="api",
        run_id="run-2",
        note="vendor restated the cell",
        type="correction",
        api_provider=INSTAGRAM_INSIGHTS_PROVIDER,
    )
    demo = read_collected(history(*base, raised), TODAY).demographics["instagram"]
    assert [a.range for a in demo.ages] == ["18-24", "25-34", "Other"]
    lowered = Record(
        platform="instagram",
        metric="fdemo_age_18_24",
        value=2,
        as_of_utc="2027-03-08T09:00:00Z",
        source="api",
        run_id="run-3",
        note="vendor restated the cell",
        type="correction",
        api_provider=INSTAGRAM_INSIGHTS_PROVIDER,
    )
    cut = read_collected(history(*base, lowered), TODAY).demographics["instagram"]
    # 600 corrected to 2: it folds into other with the 3 (5 people), 25-34 folds too
    assert [a.range for a in cut.ages] == ["Other"]


def test_an_unresolvable_history_path_gives_the_fixed_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F6: a failure while checking containment is the fixed read message."""
    from datetime import UTC, datetime

    from reach_around.config.numbers_sources import NumbersConfig
    from reach_around.counts.history import append_records

    day = date(2026, 12, 10)
    root = tmp_path / "inst"
    (root / "history").mkdir(parents=True)
    cfg_path = root / "site.yaml"
    cfg_path.write_text("x", encoding="utf-8")
    append_records(
        root / "history" / "social.jsonl",
        [ig("reach_7d", 4321, "2026-12-08")],
        now=datetime(2026, 12, 10, 12, 0, tzinfo=UTC),
    )
    config = make_config(kit_with_rows()).model_copy(
        update={"numbers": NumbersConfig(history_file="history/social.jsonl")}
    )
    real = Path.resolve

    def broken(self: Path, strict: bool = False) -> Path:
        if self.name == "social.jsonl" and self.parent.name == "history":
            raise OSError("boom")
        return real(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", broken)
    same, notes = feed_collected(config, cfg_path, day, published=tmp_path / "pub")
    assert same is config
    assert notes == [
        "kit: numbers.history_file could not be used; typed analytics are kept"
    ]


# --- round 2 security review (#1257) -----------------------------------------


def test_a_small_other_country_cell_withholds_the_country_breakdown(
    tmp_path: Path,
) -> None:
    """R2-1: US 96 beside "other" 4 and 100 followers would print "US 96%" and
    give the 4 back. The breakdown is withheld on the page and in the private
    PDF."""
    hist = history(
        ig("fdemo_country_us", 96),
        ig("fdemo_country_other", 4),
        ig("fdemo_gender_f", 60),
        ig("fdemo_gender_m", 40),
    )
    assert read_collected(hist, TODAY).demographics["instagram"].countries == []
    config, site, gated, _ = build(tmp_path, kit_with_rows(followers=100), hist)
    text = gated_text(gated)
    assert "Top countries" not in text and "96%" not in text
    result = build_kit_pdf(
        config,
        gated_dir=gated,
        site_dir=site,
        out_dir=tmp_path / "private",
        name="kit.pdf",
        created=CREATED,
        chromium=fake_browser_path(fake_renderer),
    )
    assert "96%" not in flat(result.path)
    # an "other" cell of 5 or more people is not a small cell
    five = history(ig("fdemo_country_us", 95), ig("fdemo_country_other", 5))
    shown = read_collected(five, TODAY).demographics["instagram"].countries
    assert [c.name for c in shown] == ["US"]


def test_the_change_ignores_follower_points_that_a_collector_did_not_write() -> None:
    """R2-2: imported and hand-kept points never make an API-labeled change."""
    hand = (
        rec("instagram", "followers", 1000, "2027-02-08", source="hand_kept"),
        rec("instagram", "followers", 1100, "2027-03-09", source="hand_kept"),
    )
    assert "instagram" not in read_collected(history(*hand), TODAY).change
    tagged = (
        rec("instagram", "followers", 1000, "2027-02-08", provider="youtube_data_api"),
        rec("instagram", "followers", 1100, "2027-03-09", provider="youtube_data_api"),
    )
    assert "instagram" not in read_collected(history(*tagged), TODAY).change
    # a mixed history: the hand point 30 days back is skipped, the real pair used
    mixed = (
        rec("instagram", "followers", 5, "2027-02-08", source="hand_kept"),
        *FOLLOWERS,
    )
    assert read_collected(history(*mixed), TODAY).change["instagram"] == 10.0
    # and a hand point cannot be the latest point either
    late = (
        *FOLLOWERS,
        rec("instagram", "followers", 9000, "2027-03-10", source="hand_kept"),
    )
    assert read_collected(history(*late), TODAY).change["instagram"] == 10.0


# --- round 3 security review (#1257) -----------------------------------------


def test_the_computed_change_sits_beside_the_collected_follower_count(
    tmp_path: Path,
) -> None:
    """R3-1: typed 1,000 followers, history 1,000 -> 1,100: the page and the
    private PDF show 1,100 beside +10.0%, never the typed count."""
    config, site, gated, warnings = build(
        tmp_path, kit_with_rows(None, followers=1000), history(*FOLLOWERS)
    )
    text = gated_text(gated)
    assert (
        "<span>Followers</span><strong>1.1k</strong><small>+10.0% last 30 days" in text
    )
    assert "<strong>1.0k</strong>" not in text
    assert (
        'Synced with the instagram API on <time datetime="2027-03-09">2027-03-09'
        in text
    )
    assert any(".followers is ignored" in w for w in warnings)
    row = kit_of(config).analytics[0]
    assert (row.followers, row.as_of) == (1100, date(2027, 3, 9))
    result = build_kit_pdf(
        config,
        gated_dir=gated,
        site_dir=site,
        out_dir=tmp_path / "private",
        name="kit.pdf",
        created=CREATED,
        chromium=fake_browser_path(fake_renderer),
    )
    pdf = flat(result.path)
    assert "Followers1.1k+10.0%last30days" in pdf
    assert "Followers1.0k" not in pdf


def test_without_a_collected_follower_pair_the_typed_count_stays_and_no_change() -> (
    None
):
    one = (rec("instagram", "followers", 1100, "2027-03-09"),)
    config, _ = apply_collected(make_config(kit_with_rows(5.0)), history(*one), TODAY)
    row = kit_of(config).analytics[0]
    assert row.followers == 1000 and row.followers_30_day_percent is None


def test_the_row_is_validated_and_the_excess_is_omitted() -> None:
    """R3-2: 20 typed tiles plus collected ones never pass the model's cap."""
    typed = [{"label": f"Typed {i}", "value": i + 10} for i in range(20)]
    config, notes = apply_collected(
        make_config(kit_with_rows(None, stats=typed)), collected_history(), TODAY
    )
    row = kit_of(config).analytics[0]
    assert len(row.stats) == 20
    assert not any(s.collected for s in row.stats)  # typed first, excess omitted
    assert any("left out" in n and "tile" in n for n in notes)
    # a collected tile replaces a typed one of the same measure first
    typed[0] = {"label": "Reach", "value": 7}
    config, _ = apply_collected(
        make_config(kit_with_rows(None, stats=typed)), collected_history(), TODAY
    )
    labels = [s.label for s in kit_of(config).analytics[0].stats]
    assert len(labels) == 20 and "Reach, last 7 days" in labels
    assert "Reach" not in labels


def test_an_out_of_range_change_is_omitted_and_the_typed_count_kept() -> None:
    huge = (
        rec("instagram", "followers", 5, "2027-02-08"),
        rec("instagram", "followers", 10**12, "2027-03-09"),
    )
    config, notes = apply_collected(
        make_config(kit_with_rows(5.0)), history(*huge), TODAY
    )
    row = kit_of(config).analytics[0]
    assert row.followers_30_day_percent is None and row.followers == 1000
    assert not row.change_collected
    assert any("out of range" in n for n in notes)


def test_feed_collected_refuses_an_ancestor_swapped_for_a_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    import shutil
    from datetime import UTC, datetime

    import reach_around.commands.counts as counts_cmd
    from reach_around.config.numbers_sources import NumbersConfig
    from reach_around.counts.history import append_records

    day = date(2026, 12, 10)
    now = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    root = tmp_path / "inst"
    outside = tmp_path / "outside"
    (root / "data" / "history").mkdir(parents=True)
    (outside / "history").mkdir(parents=True)
    cfg_path = root / "site.yaml"
    cfg_path.write_text("x", encoding="utf-8")
    append_records(
        root / "data" / "history" / "social.jsonl",
        [ig("reach_7d", 4321, "2026-12-08")],
        now=now,
    )
    append_records(
        outside / "history" / "social.jsonl",
        [ig("reach_7d", 9999, "2026-12-08")],
        now=now,
    )
    config = make_config(kit_with_rows()).model_copy(
        update={"numbers": NumbersConfig(history_file="data/history/social.jsonl")}
    )
    honest = counts_cmd.history_path

    def swapped(*args: Any, **kwargs: Any) -> Path | None:
        found = honest(*args, **kwargs)
        shutil.rmtree(root / "data")
        os.symlink(outside, root / "data")
        return found

    monkeypatch.setattr(counts_cmd, "history_path", swapped)
    fed, notes = feed_collected(config, cfg_path, day)
    assert fed is config
    assert notes == [
        "kit: the history file could not be read; typed analytics are kept"
    ]


def test_feed_collected_refuses_a_root_swapped_for_a_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    from datetime import UTC, datetime

    import reach_around.commands.counts as counts_cmd
    from reach_around.config.numbers_sources import NumbersConfig
    from reach_around.counts.history import append_records

    day = date(2026, 12, 10)
    now = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    root = tmp_path / "inst"
    outside = tmp_path / "outside"
    for base, reach in ((root, 4321), (outside, 9999)):
        (base / "data" / "history").mkdir(parents=True)
        append_records(
            base / "data" / "history" / "social.jsonl",
            [ig("reach_7d", reach, "2026-12-08")],
            now=now,
        )
    cfg_path = root / "site.yaml"
    cfg_path.write_text("x", encoding="utf-8")
    config = make_config(kit_with_rows()).model_copy(
        update={"numbers": NumbersConfig(history_file="data/history/social.jsonl")}
    )
    honest = counts_cmd.history_path

    def swapped(*args: Any, **kwargs: Any) -> Path | None:
        found = honest(*args, **kwargs)
        root.rename(tmp_path / "moved")
        os.symlink(outside, root)
        return found

    monkeypatch.setattr(counts_cmd, "history_path", swapped)
    fed, notes = feed_collected(config, cfg_path, day)
    assert fed is config
    assert notes == [
        "kit: the history file could not be read; typed analytics are kept"
    ]
