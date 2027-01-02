# SPDX-License-Identifier: Apache-2.0
"""``kit pdf --public``: the public half of the kit, sealed the same way (#425).

The browser is a stand-in (``fake_renderer``); the real one is covered by
``test_kit_pdf_chromium.py`` with ``--run-visual``.
"""

from __future__ import annotations

import base64
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest

import reach_around.commands.kit as command
import reach_around.kit.pdf as pdf_module
from conftest import fake_browser_path
from kitpdfharness import (
    CANARY,
    SITE_KEY,
    TODAY,
    build_instance,
    fake_renderer,
    kit_doc,
    make_config,
    make_pdf,
)
from reach_around.cli import main
from reach_around.config import SiteConfig, load_site_config
from reach_around.config.numbers import Numbers, NumbersEntry
from reach_around.config.trust import LEGEND_HEADING, LEGEND_SENTENCES
from reach_around.kit.output import OutputError
from reach_around.kit.pdf import (
    PdfError,
    PdfLeakError,
    build_kit_pdf,
    build_public_kit_pdf,
    check_text,
    scrub_pdf,
)
from reach_around.kit.pdftext import extract_pages
from reach_around.kit.stage import StageError, stage_page
from reach_around.site.build import build_site

CREATED = date(2027, 3, 10)
# The audience summary sentences the page prints for the fixture's two numbers.
SUMMARY_TEXT = (
    "Largest single audience: 3,400 (YouTube). "
    "People who follow on more than one platform are counted more than once. "
    "Unique people are somewhere between 3,400 and 4,600. "
    "Follower counts include inactive and automated accounts, because platforms "
    "do not remove them from the counts. "
)


def public_run(
    tmp_path: Path,
    renderer: Any = fake_renderer,
    config: SiteConfig | None = None,
    **kw: Any,
) -> Path:
    built, site, _ = build_instance(tmp_path)
    return build_public_kit_pdf(
        config or built,
        site_dir=site,
        out_dir=tmp_path / "private",
        name="kit-public.pdf",
        created=CREATED,
        renderer=renderer,
        **kw,
    ).path


def flat_text(path: Path) -> str:
    return "".join(" ".join(extract_pages(path.read_bytes())).split())


# --- what is in it --------------------------------------------------------------


def test_the_public_pdf_has_the_public_text_and_the_valid_as_of_line(
    tmp_path: Path,
) -> None:
    flat = flat_text(public_run(tmp_path))
    for needle in (
        "Example Creator media kit",
        "A fake creator used in tests.",
        "Followers",
        "Subscribers",
        "3,400 to 4,600 Figures dated 2027-03-01 UTC",
        "Unique audience is between 3,400 and 4,600, depending on platform overlap.",
        "2027-03-01",
        "Valid as of 2027-03-10 (UTC)",
    ):
        assert "".join(needle.split()) in flat, needle


def test_the_public_pdf_has_no_gated_text_and_no_gate_form(tmp_path: Path) -> None:
    flat = flat_text(public_run(tmp_path))
    for banned in (
        CANARY,
        "2026 sponsor, fake",
        "Views12,345",
        "Likes678",
        "Comments90",
        "2027-02-01",
        "2027-02-28",
        "Sponsored video fake",
        "Exampleland 40%",
        SITE_KEY,
        "Turnstile",
        "Moredetails",
        "Emailaddress",
        "Preferences",
        "Skipto",
        "privacy",
    ):
        assert banned not in flat, banned


def test_the_staged_public_page_is_sealed_and_has_no_form_or_script(
    tmp_path: Path,
) -> None:
    _, site, gated = build_instance(tmp_path)
    page = stage_page(site, site, public=True).html
    for banned in (
        "<form",
        "<input",
        "<select",
        "<script",
        SITE_KEY,
        'class="kit-gate',
        "data-zone",
    ):
        assert banned not in page
    assert "default-src 'none'" in page
    # the relaxed rules are for the public flag only: the same file handed to
    # the private stager is still refused (gate form, script)
    as_gated = tmp_path / "as-gated"
    as_gated.mkdir(mode=0o700)
    (as_gated / "kit.html").write_bytes((site / "kit" / "index.html").read_bytes())
    with pytest.raises(StageError):
        stage_page(as_gated, site)
    stage_page(gated, site)  # the real gated page is unchanged by this work


def test_print_staging_omits_link_targets_and_nonempty_image_alt_text(
    tmp_path: Path,
) -> None:
    _, site, _ = build_instance(tmp_path)
    image = site / "static" / "portrait.png"
    image.write_bytes(
        base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR4nGNgYAAAAAMA"
            "ASsJTYQAAAAASUVORK5CYII="
        )
    )
    page = site / "kit" / "index.html"
    page.write_text(
        page.read_text(encoding="utf-8").replace(
            '<p class="kit-about">',
            '<p><a href="https://example.invalid/?key=hidden-key">Details</a>'
            '<img src="../static/portrait.png" alt="hidden description"></p>'
            '<p class="kit-about">',
            1,
        ),
        encoding="utf-8",
    )

    staged = stage_page(site, site, public=True).html

    assert "https://example.invalid" not in staged
    assert "hidden-key" not in staged
    assert "hidden description" not in staged
    assert "<a>Details</a>" in staged
    assert 'alt=""' in staged


def test_a_public_page_with_a_script_in_the_body_is_still_refused(
    tmp_path: Path,
) -> None:
    _, site, _ = build_instance(tmp_path)
    page = site / "kit" / "index.html"
    page.write_text(
        page.read_text(encoding="utf-8").replace(
            "<main", "<script>alert(1)</script><main", 1
        ),
        encoding="utf-8",
    )
    with pytest.raises(StageError, match="script"):
        stage_page(site, site, public=True)


def test_a_public_page_with_an_inline_head_script_is_refused(tmp_path: Path) -> None:
    _, site, _ = build_instance(tmp_path)
    page = site / "kit" / "index.html"
    page.write_text(
        page.read_text(encoding="utf-8").replace(
            "</head>", "<script>fetch('/x')</script></head>", 1
        ),
        encoding="utf-8",
    )
    with pytest.raises(StageError, match="script"):
        stage_page(site, site, public=True)


def test_a_form_outside_the_gate_box_is_still_refused(tmp_path: Path) -> None:
    _, site, _ = build_instance(tmp_path)
    page = site / "kit" / "index.html"
    page.write_text(
        page.read_text(encoding="utf-8").replace(
            '<p class="kit-about">', '<form action="/x"></form><p class="kit-about">', 1
        ),
        encoding="utf-8",
    )
    with pytest.raises(StageError, match="form"):
        stage_page(site, site, public=True)


# --- the leak check bites -------------------------------------------------------


def test_a_gated_value_in_the_public_pdf_text_fails_the_build(tmp_path: Path) -> None:
    def leaky(html: str, work: Path) -> bytes:
        return make_pdf(
            [
                [
                    "Example Creator media kit",
                    f"Acme Fake Co {CANARY}",
                ]
            ]
        )

    with pytest.raises(PdfLeakError, match=r"kit\.partners\[0\]\.name") as caught:
        public_run(tmp_path, leaky)
    assert CANARY not in str(caught.value)  # names the field, never the value
    assert not (tmp_path / "private" / "kit-public.pdf").exists()


def test_a_short_gated_value_in_the_public_pdf_text_fails() -> None:
    doc = kit_doc()
    doc["rates"] = [{"item": "Synthetic placement", "price_text": "VIP"}]
    config = make_config(doc)
    public_text = (
        "Example Creator media kit A fake creator used in tests. "
        "Streams games & talks. "
        "Twitch Followers 1,200 2027-03-01 YouTube Subscribers 3,400 2027-03-05 "
        "4,600 Price: VIP"
    )

    with pytest.raises(PdfLeakError, match=r"kit\.rates\[0\]\.price_text"):
        check_text(config.kit, public_text, public=True)  # type: ignore[arg-type]


def test_a_gated_value_equal_to_resolved_public_numbers_is_allowed() -> None:
    doc = kit_doc()
    doc["metrics"] = [{"platform": "twitch", "label": "Followers", "source": "counts"}]
    doc["rates"] = [{"item": "Synthetic placement", "price_text": "12,345"}]
    config = make_config(doc)
    numbers = Numbers(
        entries={
            "twitch": NumbersEntry(
                count=12345,
                as_of=datetime(2027, 3, 9, 12, 0, tzinfo=UTC),
            )
        }
    )
    public_text = (
        "Example Creator media kit A fake creator used in tests. "
        "Streams games & talks. Twitch Followers 12,345 2027-03-09 12,345 "
        "Figures dated 2027-03-09 UTC "
        "Follower counts include inactive and automated accounts, because platforms "
        "do not remove them from the counts."
    )

    check_text(config.kit, public_text, numbers, public=True)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "public_value",
    ["Example Social API", "Example views", "2027-03-08"],
)
def test_a_gated_value_equal_to_public_analytics_is_allowed(
    public_value: str,
) -> None:
    doc = kit_doc()
    doc["analytics"] = [
        {
            "platform": "instagram",
            "synced_with": "Example Social API",
            "as_of": "2027-03-08",
            "followers": 12_460,
            "followers_30_day_percent": 4.26,
            "stats": [{"label": "Example views", "value": 1_260_000}],
        }
    ]
    doc["partners"] = [{"name": public_value}]
    config = make_config(doc)
    public_text = (
        "Example Creator media kit A fake creator used in tests. "
        "Streams games & talks. "
        "Twitch Followers 1,200 2027-03-01 YouTube Subscribers 3,400 2027-03-05 "
        "Twitch analytics Synced with Example Social API on 2027-03-08 "
        "Followers 12.5k +4.3% last 30 days Example views 1.3M "
        "Unique audience is between 3,400 and 4,600, depending on platform overlap. "
        f"3,400 to 4,600 Figures dated 2027-03-01 UTC {SUMMARY_TEXT}{public_value}"
    )

    check_text(config.kit, public_text, public=True)  # type: ignore[arg-type]


def test_a_demographic_platform_name_is_public_vocabulary_in_the_pdf_guard() -> None:
    doc = kit_doc()
    doc["demographics"][0]["platform"] = "kick"
    doc["analytics"] = [
        {
            "platform": "twitch",
            "synced_with": "Example Social API",
            "as_of": "2027-03-08",
            "followers": 12_460,
            "followers_30_day_percent": 4.26,
        }
    ]
    config = make_config(doc)
    public_text = (
        "Example Creator media kit A fake creator used in tests. "
        "Streams games & talks. "
        "Twitch Followers 1,200 2027-03-01 YouTube Subscribers 3,400 2027-03-05 "
        "Unique audience is between 3,400 and 4,600, depending on platform overlap. "
        f"3,400 to 4,600 Figures dated 2027-03-01 UTC {SUMMARY_TEXT}"
        "Kick Followers 12,460 Twitch analytics "
        "Synced with Example Social API on 2027-03-08 "
        "Followers 12.5k +4.3% last 30 days"
    )

    check_text(config.kit, public_text, public=True)  # type: ignore[arg-type]


def test_the_gate_key_in_the_public_pdf_text_fails_the_build(tmp_path: Path) -> None:
    def leaky(html: str, work: Path) -> bytes:
        return make_pdf([[f"stray {SITE_KEY} value"]])

    with pytest.raises(PdfLeakError, match="turnstile_site_key"):
        public_run(tmp_path, leaky)


def test_owner_report_only_engagement_text_in_the_public_pdf_fails(
    tmp_path: Path,
) -> None:
    doc = kit_doc()
    doc["engagement"] = [
        {
            "platform": "twitch",
            "period_start": "2027-02-01",
            "period_end": "2027-02-28",
            "as_of": "2027-03-01",
            "views": 12000,
            "posts": 8,
            "interactions": 600,
            "counts": "Chat messages and follows",
        }
    ]
    config = make_config(doc)

    def leaky(html: str, work: Path) -> bytes:
        return make_pdf([["Chat messages and follows"]])

    _, site, _ = build_instance(tmp_path, config)
    with pytest.raises(PdfLeakError, match=r"kit\.engagement\[0\]\.counts"):
        build_public_kit_pdf(
            config,
            site_dir=site,
            out_dir=tmp_path / "private",
            name="kit-public.pdf",
            created=CREATED,
            renderer=leaky,
        )
    # and the real stand-in render of the real public page has none of it
    ok = build_public_kit_pdf(
        config,
        site_dir=site,
        out_dir=tmp_path / "private2",
        name="kit-public.pdf",
        created=CREATED,
        renderer=fake_renderer,
    )
    assert "Chatmessages" not in flat_text(ok.path)


@pytest.mark.parametrize(
    ("leak", "field"),
    [
        ("Owner analytics: 12000 views", "views"),
        ("Owner analytics: 8 posts", "posts"),
        ("Owner analytics: 600 interactions", "interactions"),
        ("Period start 2027-02-01", "period_start"),
        ("Period end 2027-02-28", "period_end"),
        ("As of 2027-03-01", "as_of"),
        ("Average views per post 1,500", "average_views"),
        ("Engagement rate 5.0%", "engagement_rate"),
    ],
)
def test_every_owner_engagement_value_is_a_public_leak_canary(
    tmp_path: Path, leak: str, field: str
) -> None:
    doc = kit_doc()
    doc["engagement"] = [
        {
            "platform": "twitch",
            "period_start": "2027-02-01",
            "period_end": "2027-02-28",
            "as_of": "2027-03-01",
            "views": 12000,
            "posts": 8,
            "interactions": 600,
            "counts": "Chat messages and follows",
        }
    ]
    config = make_config(doc)
    public_text = (
        "Example Creator media kit A fake creator used in tests. "
        "Streams games & talks. "
        "Twitch Followers 1,200 2027-03-01 YouTube Subscribers 3,400 2027-03-05 "
        f"4,600 {leak}"
    )
    with pytest.raises(PdfLeakError, match=field):
        check_text(config.kit, public_text, public=True)  # type: ignore[arg-type]


@pytest.mark.parametrize("bare", ["12000", "12,000"])
def test_bare_gated_engagement_count_in_public_pdf_fails(
    tmp_path: Path, bare: str
) -> None:
    doc = kit_doc()
    doc["engagement"] = [
        {
            "platform": "twitch",
            "period_start": "2027-02-01",
            "period_end": "2027-02-28",
            "as_of": "2027-03-01",
            "views": 12000,
            "posts": 8,
            "interactions": 600,
            "counts": "Chat messages and follows",
        }
    ]
    config = make_config(doc)
    _, site, _ = build_instance(tmp_path, config)

    def tampered(html: str, work: Path) -> bytes:
        assert "</body>" in html
        injected = html.replace("</body>", f"<p>Note: {bare}</p></body>", 1)
        return fake_renderer(injected, work)

    with pytest.raises(PdfLeakError, match=r"kit\.engagement\[0\]\.views"):
        build_public_kit_pdf(
            config,
            site_dir=site,
            out_dir=tmp_path / "private",
            name="kit-public.pdf",
            created=CREATED,
            renderer=tampered,
        )


def test_bare_gated_engagement_count_matching_public_metric_allows_expected_only(
    tmp_path: Path,
) -> None:
    doc = kit_doc()
    doc["metrics"] = [
        {
            "platform": "twitch",
            "label": "Followers",
            "value": 12000,
            "as_of": "2027-03-01",
        }
    ]
    doc["engagement"] = [
        {
            "platform": "twitch",
            "period_start": "2027-02-01",
            "period_end": "2027-02-28",
            "as_of": "2027-03-01",
            "views": 12000,
            "posts": 8,
            "interactions": 600,
            "counts": "Chat messages and follows",
        }
    ]
    config = make_config(doc)
    _, site, _ = build_instance(tmp_path, config)

    # Clean public page renders 12,000 legitimately as the public metric.
    result = build_public_kit_pdf(
        config,
        site_dir=site,
        out_dir=tmp_path / "clean",
        name="kit-public.pdf",
        created=CREATED,
        renderer=fake_renderer,
    )
    assert result.path.is_file()

    # An extra unaccounted 12,000 on the same page still triggers PdfLeakError.
    def extra_count(html: str, work: Path) -> bytes:
        assert "</body>" in html
        injected = html.replace("</body>", "<p>Extra 12,000</p></body>", 1)
        return fake_renderer(injected, work)

    with pytest.raises(PdfLeakError, match=r"kit\.engagement\[0\]\.views"):
        build_public_kit_pdf(
            config,
            site_dir=site,
            out_dir=tmp_path / "tampered",
            name="kit-public.pdf",
            created=CREATED,
            renderer=extra_count,
        )


def test_bare_engagement_count_equal_to_oldest_year_catches_extra_occurrence(
    tmp_path: Path,
) -> None:
    doc = kit_doc()
    doc["engagement"] = [
        {
            "platform": "twitch",
            "period_start": "2027-02-01",
            "period_end": "2027-02-28",
            "as_of": "2027-03-01",
            "views": 2027,
            "posts": 8,
            "interactions": 600,
            "counts": "Chat messages and follows",
        }
    ]
    config = make_config(doc)
    _, site, _ = build_instance(tmp_path, config)

    # Clean rendered public page passes (budget matches rendered occurrences 1-to-1).
    result = build_public_kit_pdf(
        config,
        site_dir=site,
        out_dir=tmp_path / "clean",
        name="kit-public.pdf",
        created=CREATED,
        renderer=fake_renderer,
    )
    assert result.path.is_file()

    # Injecting one extra 2027 into the rendered public page must raise PdfLeakError.
    def extra_year(html: str, work: Path) -> bytes:
        assert "</body>" in html
        return fake_renderer(
            html.replace("</body>", "<p>Extra 2027</p></body>", 1), work
        )

    with pytest.raises(PdfLeakError, match=r"kit\.engagement\[0\]\.views"):
        build_public_kit_pdf(
            config,
            site_dir=site,
            out_dir=tmp_path / "tampered",
            name="kit-public.pdf",
            created=CREATED,
            renderer=extra_year,
        )


def test_summary_phrase_in_public_text_does_not_inflate_engagement_budget(
    tmp_path: Path,
) -> None:
    doc = kit_doc()
    doc["about"] = "A fake creator; the oldest is dated clearly."
    doc["engagement"] = [
        {
            "platform": "twitch",
            "period_start": "2027-02-01",
            "period_end": "2027-02-28",
            "as_of": "2027-03-01",
            "views": 2027,
            "posts": 8,
            "interactions": 600,
            "counts": "Chat messages and follows",
        }
    ]
    config = make_config(doc)
    _, site, _ = build_instance(tmp_path, config)

    def tampered(html: str, work: Path) -> bytes:
        assert "</body>" in html
        injected = html.replace(
            "</body>", "<p>the oldest is dated Extra 2027</p></body>", 1
        )
        return fake_renderer(injected, work)

    with pytest.raises(PdfLeakError, match=r"kit\.engagement\[0\]\.views"):
        build_public_kit_pdf(
            config,
            site_dir=site,
            out_dir=tmp_path / "tampered",
            name="kit-public.pdf",
            created=CREATED,
            renderer=tampered,
        )


def test_alphanumeric_handle_digits_do_not_false_positive_on_engagement_count(
    tmp_path: Path,
) -> None:
    doc = kit_doc()
    doc["about"] = "Streams by Example3D in MP4 format."
    doc["engagement"] = [
        {
            "platform": "twitch",
            "period_start": "2027-02-01",
            "period_end": "2027-02-28",
            "as_of": "2027-03-01",
            "views": 12000,
            "posts": 3,
            "interactions": 4,
            "counts": "Chat messages and follows",
        }
    ]
    config = make_config(doc)
    _, site, _ = build_instance(tmp_path, config)

    result = build_public_kit_pdf(
        config,
        site_dir=site,
        out_dir=tmp_path / "clean",
        name="kit-public.pdf",
        created=CREATED,
        renderer=fake_renderer,
    )
    assert result.path.is_file()


def test_a_stale_staging_directory_is_caught(tmp_path: Path) -> None:
    _, site, _ = build_instance(tmp_path)
    doc = kit_doc()
    doc["title"] = "A newer title not built yet"
    with pytest.raises(PdfError, match="missing from the PDF text"):
        build_public_kit_pdf(
            make_config(doc),
            site_dir=site,
            out_dir=tmp_path / "private",
            name="kit-public.pdf",
            created=CREATED,
            renderer=fake_renderer,
        )


def test_a_renderer_that_drops_the_valid_as_of_line_fails(tmp_path: Path) -> None:
    def lossy(html: str, work: Path) -> bytes:
        return make_pdf(
            [
                [
                    "Example Creator media kit",
                    "A fake creator used in tests. Streams games & talks.",
                    "Twitch Followers 1,200 Hand-kept Typed by the owner 2027-03-01",
                    "YouTube Subscribers 3,400 Hand-kept Typed by the owner 2027-03-05",
                    "3,400 to 4,600 Figures dated 2027-03-01 UTC",
                    "Unique audience is between 3,400 and 4,600, "
                    "depending on platform overlap.",
                    SUMMARY_TEXT,
                    "Hand-kept Weakest label among the numbers added",
                    LEGEND_HEADING,
                    *LEGEND_SENTENCES,
                ]
            ]
        )

    with pytest.raises(PdfError, match="valid-as-of"):
        public_run(tmp_path, lossy)


# --- the same policy ------------------------------------------------------------


def test_collected_youtube_analytics_are_refused_in_the_public_pdf(
    tmp_path: Path,
) -> None:
    _, site, _ = build_instance(tmp_path)
    doc = kit_doc()
    doc["engagement"] = [
        {
            "platform": "youtube",
            "period_start": "2027-02-01",
            "period_end": "2027-02-28",
            "as_of": "2027-03-01",
            "views": 12000,
            "posts": 8,
            "interactions": 600,
            "counts": "Views",
        }
    ]
    with pytest.raises(ValueError, match=r"YouTube Analytics.*owner_supplied: true"):
        build_public_kit_pdf(
            make_config(doc),
            site_dir=site,
            out_dir=tmp_path / "private",
            name="kit-public.pdf",
            created=CREATED,
            renderer=fake_renderer,
        )


def test_a_kit_with_only_public_content_still_makes_a_public_pdf(
    tmp_path: Path,
) -> None:
    doc = {k: v for k, v in kit_doc().items() if k in ("title", "about", "metrics")}
    config = make_config(doc)
    private_root = tmp_path / "priv"
    _, site, gated = build_instance(private_root, config)
    with pytest.raises(PdfError, match="nothing private"):
        build_kit_pdf(
            config,
            gated_dir=gated,
            site_dir=site,
            out_dir=tmp_path / "o1",
            name="k.pdf",
            created=CREATED,
            chromium=fake_browser_path(fake_renderer),
        )
    result = build_public_kit_pdf(
        config,
        site_dir=site,
        out_dir=tmp_path / "o2",
        name="kit-public.pdf",
        created=CREATED,
        renderer=fake_renderer,
    )
    assert result.path.is_file()


def test_no_kit_is_an_error(tmp_path: Path) -> None:
    config = SiteConfig.model_validate(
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
                }
            ],
        }
    )
    with pytest.raises(PdfError, match="no media kit"):
        build_public_kit_pdf(
            config,
            site_dir=tmp_path,
            out_dir=tmp_path / "o",
            name="kit-public.pdf",
            created=CREATED,
            renderer=fake_renderer,
        )


# --- the same sealing -----------------------------------------------------------


def test_metadata_is_scrubbed_and_the_output_is_reproducible(tmp_path: Path) -> None:
    first = public_run(tmp_path / "a").read_bytes()
    second = public_run(tmp_path / "b").read_bytes()
    assert first == second
    for marker in (b"HeadlessChrome", b"Mozilla", b"/Creator", b"/ModDate", b"Skia"):
        assert marker not in first
    assert b"/Producer (Reach Around)" in first
    assert b"D:20270310000000Z" in first


def test_public_command_requires_network_namespace_isolation(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    fake_browser: Any,
) -> None:
    calls = fake_browser(fake_renderer)

    def confined(out: Path, forbidden: object) -> Path:
        out.mkdir(mode=0o700)
        return out

    monkeypatch.setattr(pdf_module, "confine_out_dir", confined)
    cfg, site, _, out = _setup(tmp_path)
    code = main(
        [
            "kit", "pdf", "--public", "--config", str(cfg),
            "--site-out", str(site), "--out-dir", str(out),
            "--date", "2027-03-10",
        ]
    )  # fmt: skip
    assert code == 0, capsys.readouterr().err
    assert len(calls) == 1
    assert "--net" in calls[0]


def test_public_command_rejects_explicitly_disabled_isolation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg, site, _, out = _setup(tmp_path)
    code = main(
        [
            "kit", "pdf", "--public", "--config", str(cfg),
            "--site-out", str(site), "--out-dir", str(out),
            "--isolation", "off",
        ]
    )  # fmt: skip

    assert code == 1
    assert "netns" in capsys.readouterr().err


@pytest.mark.parametrize("kind", ["annotation", "tagged"])
def test_scrub_refuses_non_page_semantic_pdf_structures(kind: str) -> None:
    data = make_pdf(
        [["safe visible text"]],
        annotation=kind == "annotation",
        tagged=kind == "tagged",
    )

    with pytest.raises(PdfError, match="annotations|tagged"):
        scrub_pdf(data, title="Kit", created=CREATED)


def test_the_workdir_is_gone_after_a_render_failure(tmp_path: Path) -> None:
    seen: list[Path] = []

    def failing(html: str, work: Path) -> bytes:
        seen.append(work)
        raise PdfError("boom")

    with pytest.raises(PdfError, match="boom"):
        public_run(tmp_path, failing)
    assert seen and not seen[0].exists()


def test_the_output_may_not_be_inside_a_git_work_tree(tmp_path: Path) -> None:
    config, site, _ = build_instance(tmp_path)
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    with pytest.raises(OutputError, match="git"):
        build_public_kit_pdf(
            config,
            site_dir=site,
            out_dir=repo / "out",
            name="kit-public.pdf",
            created=CREATED,
            renderer=fake_renderer,
        )


def test_the_output_may_not_be_inside_the_public_site(tmp_path: Path) -> None:
    config, site, _ = build_instance(tmp_path)
    with pytest.raises(OutputError):
        build_public_kit_pdf(
            config,
            site_dir=site,
            out_dir=site / "pdf",
            name="kit-public.pdf",
            created=CREATED,
            renderer=fake_renderer,
        )


# --- the command ----------------------------------------------------------------

CONFIG_YAML = (
    "version: 1\ncreator: {name: Example Creator}\n"
    "tabs:\n- id: start\n  title: Start\n  blocks:\n"
    "  - {id: one, title: One, url: 'https://example.com/1'}\n"
    "features: {kit_gate: true}\n"
    "privacy: {controller_name: Example Creator, contact: example.com/contact}\n"
    "kit:\n"
    "  title: Example Creator media kit\n  about: Fake.\n"
    "  rates:\n  - {item: Sponsored video fake, price_text: Ask me}\n"
)


def _setup(tmp_path: Path) -> tuple[Path, Path, Path, Path]:
    conf = tmp_path / "conf"
    conf.mkdir(mode=0o700)
    cfg = conf / "site.yaml"
    cfg.write_text(CONFIG_YAML, encoding="utf-8")
    site, gated, out = tmp_path / "site", tmp_path / "gated", tmp_path / "private"
    build_site(load_site_config(cfg), site, today=TODAY, gated_out=gated)
    return cfg, site, gated, out


def test_command_public_prints_the_path_and_a_dated_file_name(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_browser_path(fake_renderer)
    cfg, site, _, out = _setup(tmp_path)
    code = main(
        [
            "kit", "pdf", "--public", "--config", str(cfg),
            "--site-out", str(site), "--out-dir", str(out),
            "--date", "2027-03-10",
        ]
    )  # fmt: skip
    captured = capsys.readouterr()
    assert code == 0, captured.err
    assert captured.out == f"{out / 'kit-public-2027-03-10.pdf'}\n"
    assert (out / "kit-public-2027-03-10.pdf").is_file()
    # a public file may be shared: the private warning is not printed for it
    assert "do not publish" not in captured.err


def test_command_public_needs_no_gated_directory(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_browser_path(fake_renderer)
    cfg, site, gated, out = _setup(tmp_path)
    import shutil

    shutil.rmtree(gated)
    code = main(
        [
            "kit", "pdf", "--public", "--config", str(cfg),
            "--site-out", str(site), "--out-dir", str(out),
            "--date", "2027-03-10",
        ]
    )  # fmt: skip
    assert code == 0, capsys.readouterr().err


def test_command_public_refuses_a_gated_directory(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg, site, gated, out = _setup(tmp_path)
    code = main(
        [
            "kit", "pdf", "--public", "--config", str(cfg),
            "--site-out", str(site), "--gated-out", str(gated),
            "--out-dir", str(out),
        ]
    )  # fmt: skip
    err = capsys.readouterr().err
    assert code == 1 and "--gated-out" in err and "--public" in err
    assert not out.exists()


def test_command_private_still_needs_the_gated_directory(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg, site, _, out = _setup(tmp_path)
    code = main(
        [
            "kit", "pdf", "--config", str(cfg), "--site-out", str(site),
            "--out-dir", str(out),
        ]
    )  # fmt: skip
    err = capsys.readouterr().err
    assert code == 1 and "--gated-out" in err
    assert not out.exists()


def test_command_private_default_name_is_unchanged(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_browser_path(fake_renderer)
    cfg, site, gated, out = _setup(tmp_path)
    code = main(
        [
            "kit", "pdf", "--config", str(cfg), "--site-out", str(site),
            "--gated-out", str(gated), "--out-dir", str(out), "--date", "2027-03-10",
        ]
    )  # fmt: skip
    assert code == 0, capsys.readouterr().err
    assert (out / "kit.pdf").is_file()


def test_private_command_defaults_to_network_namespace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[Path | None] = []

    def build(config: object, **kwargs: Any) -> Any:
        seen.append(kwargs["chromium"])
        raise ValueError("browser sentinel")

    monkeypatch.setattr(command, "build_kit_pdf", build)
    monkeypatch.setattr(command, "_config", lambda args: None)
    monkeypatch.setattr(command, "_creation_date", lambda *args: TODAY)
    monkeypatch.setattr(command, "_deals_protect", lambda config: [])
    monkeypatch.setattr(command, "_numbers", lambda args: None)
    monkeypatch.setattr(command, "_imported", lambda *args: None)
    assert (
        main(
            [
                "kit",
                "pdf",
                "--config",
                str(tmp_path / "config"),
                "--site-out",
                str(tmp_path / "site"),
                "--gated-out",
                str(tmp_path / "gated"),
                "--out-dir",
                str(tmp_path / "out"),
                "--date",
                "2027-03-10",
            ]
        )
        == 1
    )
    assert seen == [None]
