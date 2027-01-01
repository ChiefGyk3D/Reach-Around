# SPDX-License-Identifier: Apache-2.0
"""Gated sponsor section, staleness, zero-JS and public-leak tests (#641)."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from test_kit_build import Page, build, gated_doc, kit_doc, make_config, tree_bytes

import reach_around.kit.pdf as pdf_module
import reach_around.site.kit as site_kit
from kitpdfharness import fake_renderer, make_pdf
from reach_around.kit.binding import LOCK_FILE, PENDING_FILE
from reach_around.kit.measures_file import build_measures_file
from reach_around.kit.pdf import (
    PdfError,
    PdfLeakError,
    build_kit_pdf,
    build_public_kit_pdf,
    check_text,
)
from reach_around.kit.pdftext import extract_pages
from reach_around.kit.stage import stage_page
from reach_around.site.build import build_site
from reach_around.site.kit import (
    GATED_FILE,
    RETRY_PAGE,
    KitLeakError,
    KitRemoteRequestError,
    check_gated_requests,
    check_no_gated_text,
    gate_path_extras,
    has_gated_site_kit,
    plan_warnings,
    public_paths,
)
from reach_around.sponsor.price_table import (
    PRICE_TABLE_FILE,
    PriceTableError,
    build_price_table,
    build_price_table_from_measures_file,
)
from reach_around.sponsor.ratecard import RateCard

TODAY = date(2027, 3, 10)
CANARY_LINE_ID = "sponsor-canary-line-9x4k"
CANARY_FORMAT = "dedicated_canary_format"
CANARY_REF = "https://canary-bench.example/rates-7q2m"


def sponsor_rate_card(**overrides: Any) -> dict[str, Any]:
    card: dict[str, Any] = {
        "currency": "USD",
        "valid_days": 30,
        "max_table_age_days": 45,
        "min_booking": "100",
        "lines": [
            {
                "id": "live-twitch",
                "platform": "twitch",
                "format": "live_integration",
                "unit": "ccv_hour",
                "metric": {"key": "avg_ccv", "window": "30d"},
                "rate": {"low": "0.80", "high": "1.50"},
                "hours": {"default": "2", "max": "8"},
            },
            {
                "id": "live-kick",
                "platform": "kick",
                "format": "live_integration",
                "unit": "ccv_hour",
                "metric": {"key": "avg_ccv", "window": "30d"},
                "rate": {"low": "0.80", "high": "1.50"},
                "hours": {"default": "2", "max": "8"},
            },
            {
                "id": CANARY_LINE_ID,
                "platform": "mastodon",
                "format": CANARY_FORMAT,
                "unit": "flat",
                "price": {"low": "417", "high": "823"},
            },
        ],
        "modifiers": [
            {
                "id": "usage",
                "multiplier": {"low": "1.20", "high": "1.50"},
                "source": "Convention",
                "reference": CANARY_REF,
            },
            {
                "id": "rush",
                "multiplier": {"low": "1.25", "high": "1.50"},
                "source": "Invented",
            },
        ],
    }
    card.update(overrides)
    return card


def sponsor_kit_doc(
    *,
    measure_as_of: str = "2027-03-01",
    rate_card: dict[str, Any] | None = None,
    include_other_gated: bool = True,
    **extra: Any,
) -> dict[str, Any]:
    base = gated_doc() if include_other_gated else kit_doc()
    base["contact"] = "sponsors@example.com"
    base["live"] = [
        {
            "platform": "twitch",
            "period_start": "2027-02-01",
            "period_end": "2027-02-28",
            "as_of": measure_as_of,
            "avg_ccv": 320,
        },
        {
            "platform": "kick",
            "period_start": "2027-02-01",
            "period_end": "2027-02-28",
            "as_of": measure_as_of,
            "avg_ccv": 140,
        },
    ]
    base["rate_card"] = sponsor_rate_card() if rate_card is None else rate_card
    base.update(extra)
    return base


def test_gated_sponsor_section_renders_and_emits_price_table(tmp_path: Path) -> None:
    cfg = make_config(sponsor_kit_doc())
    out, gated = build(tmp_path, cfg)

    gated_html = (gated / GATED_FILE).read_text(encoding="utf-8")
    assert 'class="kit-sponsor"' in gated_html
    assert "Sponsorship pricing" in gated_html
    # Twitch and Kick appear side by side in config order with identical unit wording.
    twitch_pos = gated_html.index('data-sponsor-line="live-twitch"')
    kick_pos = gated_html.index('data-sponsor-line="live-kick"')
    assert twitch_pos < kick_pos
    assert gated_html.count("per sponsored live hour") == 2
    assert "USD 512.00 to 960.00" in gated_html
    assert "USD 224.00 to 420.00" in gated_html
    assert "USD 417.00 to 823.00" in gated_html
    assert "No market benchmark; creator-set" in gated_html
    assert "Multi-platform package" in gated_html
    assert "Usage rights" in gated_html
    assert "Rush turnaround" in gated_html
    assert "kit-sponsor-stale" not in gated_html
    # Internal floor is never printed to brands.
    assert "min_booking" not in gated_html

    # Build-time price table JSON emitted beside kit.html in gated_out, owner-only.
    table_path = gated / PRICE_TABLE_FILE
    assert table_path.is_file()
    assert table_path.stat().st_mode & 0o777 == 0o600
    doc = json.loads(table_path.read_text(encoding="utf-8"))
    assert doc["currency"] == "USD"
    assert doc["as_of"] == "2027-03-01"
    assert doc["max_table_age_days"] == 45
    assert [line["id"] for line in doc["lines"]] == [
        "live-twitch",
        "live-kick",
        CANARY_LINE_ID,
    ]
    assert "min_booking" not in json.dumps(doc)


def test_gated_sponsor_section_renders_from_measures_file(tmp_path: Path) -> None:
    cfg = make_config(sponsor_kit_doc())
    initial = tmp_path / "initial"
    initial.mkdir(mode=0o700)
    out, gated = build(initial, cfg)
    measures_path = build_measures_file(
        cfg,
        site_dir=out,
        gated_dir=gated,
        out_dir=tmp_path / "private",
        generated=TODAY,
    )
    assert cfg.kit is not None and cfg.kit.rate_card is not None
    table = build_price_table_from_measures_file(
        measures_path, gated, cfg.kit.rate_card
    )
    out2, gated2 = tmp_path / "public2", tmp_path / "gated2"
    build_site(cfg, out2, today=TODAY, gated_out=gated2, price_table=table)
    gated_html = (gated2 / GATED_FILE).read_text(encoding="utf-8")
    assert "USD 512.00 to 960.00" in gated_html
    assert "USD 224.00 to 420.00" in gated_html
    assert "USD 417.00 to 823.00" in gated_html


def test_build_site_consumes_verified_measures_file_and_rejects_tampered(
    tmp_path: Path,
) -> None:
    cfg = make_config(sponsor_kit_doc())
    initial = tmp_path / "initial"
    initial.mkdir(mode=0o700)
    out, gated = build(initial, cfg)
    measures_path = build_measures_file(
        cfg,
        site_dir=out,
        gated_dir=gated,
        out_dir=tmp_path / "private",
        generated=TODAY,
    )
    with pytest.raises(ValueError, match="not both"):
        build_site(
            cfg,
            out,
            today=TODAY,
            gated_out=gated,
            price_table=build_price_table(
                RateCard.model_validate(sponsor_rate_card()), [], generated=TODAY
            ),
            measures_file=measures_path,
        )
    with pytest.raises(ValueError, match="inside the output directory"):
        build_site(
            cfg,
            measures_path.parent,
            today=TODAY,
            gated_out=gated,
            measures_file=measures_path,
        )

    build_site(cfg, out, today=TODAY, gated_out=gated, measures_file=measures_path)
    gated_html = (gated / GATED_FILE).read_text(encoding="utf-8")
    assert "USD 512.00 to 960.00" in gated_html
    assert "USD 224.00 to 420.00" in gated_html

    doc = json.loads(measures_path.read_text(encoding="utf-8"))
    doc["measures"][0]["value"] = doc["measures"][0]["value"] + 1
    measures_path.write_text(json.dumps(doc, indent=2), encoding="utf-8")
    with pytest.raises(ValueError):
        build_site(cfg, out, today=TODAY, gated_out=gated, measures_file=measures_path)


def test_build_site_rejects_stale_measures_file_after_config_change(
    tmp_path: Path,
) -> None:
    cfg = make_config(sponsor_kit_doc())
    initial = tmp_path / "initial"
    initial.mkdir(mode=0o700)
    out, gated = build(initial, cfg)
    measures_path = build_measures_file(
        cfg,
        site_dir=out,
        gated_dir=gated,
        out_dir=tmp_path / "private",
        generated=TODAY,
    )
    doc = sponsor_kit_doc()
    doc["live"][0]["avg_ccv"] = 640
    changed = make_config(doc)
    with pytest.raises(PriceTableError):
        build_site(
            changed, out, today=TODAY, gated_out=gated, measures_file=measures_path
        )


def test_rate_card_alone_with_kit_gate_builds_gated_sponsor_page(
    tmp_path: Path,
) -> None:
    cfg = make_config(sponsor_kit_doc(include_other_gated=False))
    out, gated = build(tmp_path, cfg)
    assert (gated / GATED_FILE).is_file()
    assert (gated / PRICE_TABLE_FILE).is_file()
    assert "USD 512.00 to 960.00" in (gated / GATED_FILE).read_text(encoding="utf-8")
    assert (out / "kit" / "retry" / "index.html").is_file()


def test_rate_card_without_kit_gate_stays_owner_only(tmp_path: Path) -> None:
    cfg = make_config(
        sponsor_kit_doc(include_other_gated=False), features={"kit_gate": False}
    )
    out, gated = build(tmp_path, cfg, gated=False)
    assert not gated.exists()
    public_text = tree_bytes(out).decode("utf-8", "replace")
    assert CANARY_LINE_ID not in public_text
    assert "USD 417.00 to 823.00" not in public_text


def test_stale_table_shows_visible_notice_and_hides_ranges_with_clock(
    tmp_path: Path,
) -> None:
    cfg = make_config(sponsor_kit_doc(measure_as_of="2027-03-01"))

    # Day 45 after 2027-03-01 -> still fresh.
    out_fresh, gated_fresh = tmp_path / "p-fresh", tmp_path / "g-fresh"
    build_site(cfg, out_fresh, today=date(2027, 4, 15), gated_out=gated_fresh)
    fresh_html = (gated_fresh / GATED_FILE).read_text(encoding="utf-8")
    assert "kit-sponsor-stale" not in fresh_html
    assert "USD 512.00 to 960.00" in fresh_html

    # Day 46 after 2027-03-01 -> stale notice shown, ranges withheld.
    out_stale, gated_stale = tmp_path / "p-stale", tmp_path / "g-stale"
    build_site(cfg, out_stale, today=date(2027, 4, 16), gated_out=gated_stale)
    stale_html = (gated_stale / GATED_FILE).read_text(encoding="utf-8")
    assert 'class="kit-sponsor-stale" role="status"' in stale_html
    assert "out of date" in stale_html.lower()
    assert "contact me" in stale_html.lower()
    assert "sponsors@example.com" in stale_html
    assert "kit-sponsor-table" not in stale_html
    for forbidden in (
        "USD 512.00 to 960.00",
        "USD 224.00 to 420.00",
        "USD 417.00 to 823.00",
    ):
        assert forbidden not in stale_html


def test_gated_page_with_sponsor_section_has_no_script_or_third_party_request(
    tmp_path: Path,
) -> None:
    cfg = make_config(sponsor_kit_doc())
    out, gated = build(tmp_path, cfg)
    gated_html = (gated / GATED_FILE).read_text(encoding="utf-8")

    page = Page(gated_html)
    assert page.scripts == 0
    assert "<script" not in gated_html.lower()
    assert "style=" not in gated_html.lower()
    for tag, attrs in page.tags:
        for name in attrs:
            assert not name.lower().startswith("on"), (tag, name)
        for attr in ("src", "srcset", "data", "action"):
            val = attrs.get(attr) or ""
            assert not val.startswith(("http://", "https://", "//")), (tag, attr, val)

    public_files = {
        p.relative_to(out): p.read_bytes() for p in out.rglob("*") if p.is_file()
    }
    check_gated_requests(gated_html, public_files)
    # Offline PDF staging allowlist must accept the gated page cleanly.
    staged = stage_page(gated, out)
    assert "Sponsorship pricing" in staged.html


def test_public_tree_html_json_css_never_leaks_rate_card_or_sponsor_pricing(
    tmp_path: Path,
) -> None:
    cfg = make_config(sponsor_kit_doc())
    out, _ = build(tmp_path, cfg)

    assert not list(out.rglob(PRICE_TABLE_FILE.name))
    for path in sorted(out.rglob("*")):
        if not path.is_file():
            continue
        text = path.read_bytes().decode("utf-8", "replace")
        for needle in (
            CANARY_LINE_ID,
            CANARY_FORMAT,
            CANARY_REF,
            "USD 512.00 to 960.00",
            "USD 224.00 to 420.00",
            "USD 417.00 to 823.00",
            "kit-sponsor",
            "Sponsorship pricing",
            PRICE_TABLE_FILE.name,
        ):
            assert needle not in text, (path.relative_to(out), needle)


@pytest.mark.parametrize(
    ("rel", "payload"),
    [
        (
            "templates/kit.html",
            '{% extends "base.html" %}{% block content %}'
            f"<p>{CANARY_LINE_ID}</p>{{% endblock %}}",
        ),
        (
            "templates/kit.html",
            '{% extends "base.html" %}{% block content %}'
            "<p>USD 417.00 to 823.00</p>{% endblock %}",
        ),
        (
            "custom.css",
            f'.x::after {{ content: "{CANARY_LINE_ID}"; }}',
        ),
    ],
)
def test_leak_guard_refuses_public_override_with_sponsor_rate_card(
    tmp_path: Path, rel: str, payload: str
) -> None:
    overrides = tmp_path / "overrides"
    target = overrides / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(payload, encoding="utf-8")
    cfg = make_config(sponsor_kit_doc())
    with pytest.raises(KitLeakError):
        build(tmp_path, cfg, overrides=overrides)
    assert not (tmp_path / "public").exists()
    assert not (tmp_path / "gated").exists()


def test_leak_guard_refuses_public_json_and_price_table_filename() -> None:
    cfg = make_config(sponsor_kit_doc())
    assert cfg.kit is not None
    with pytest.raises(KitLeakError):
        check_no_gated_text(
            {Path("public.json"): json.dumps({"ref": CANARY_REF}).encode("utf-8")},
            cfg.kit,
        )
    with pytest.raises(KitLeakError):
        check_no_gated_text(
            {PRICE_TABLE_FILE: b"{}"},
            cfg.kit,
        )


def test_public_kit_pdf_excludes_sponsor_section_and_rejects_rate_card_leak(
    tmp_path: Path,
) -> None:
    cfg = make_config(sponsor_kit_doc())
    out, _ = build(tmp_path, cfg)
    captured_html: list[str] = []

    def capture_renderer(html: str, work: Path) -> bytes:
        captured_html.append(html)
        return fake_renderer(html, work)

    result = build_public_kit_pdf(
        cfg,
        site_dir=out,
        out_dir=tmp_path / "pdf-out",
        name="kit-public.pdf",
        created=TODAY,
        renderer=capture_renderer,
    )
    assert result.path.is_file()
    assert len(captured_html) == 1
    for needle in (
        CANARY_LINE_ID,
        CANARY_FORMAT,
        CANARY_REF,
        "USD 512.00 to 960.00",
        "USD 417.00 to 823.00",
        "kit-sponsor",
        "Sponsorship pricing",
    ):
        assert needle not in captured_html[0], needle

    # A renderer that injects a private rate-card canary into the public PDF is refused.
    def leaky_renderer(html: str, work: Path) -> bytes:
        return make_pdf([[f"Public kit {CANARY_LINE_ID}"]])

    with pytest.raises(PdfLeakError):
        build_public_kit_pdf(
            cfg,
            site_dir=out,
            out_dir=tmp_path / "pdf-leak",
            name="kit-public.pdf",
            created=TODAY,
            renderer=leaky_renderer,
        )
    assert not (tmp_path / "pdf-leak" / "kit-public.pdf").exists()


def test_future_as_of_renders_clock_skew_fallback_and_hides_ranges(
    tmp_path: Path,
) -> None:
    """Finding 2: negative age_days renders clock-skew fallback, not age-ago text."""
    cfg = make_config(sponsor_kit_doc(measure_as_of="2027-03-11"))
    assert cfg.kit is not None and cfg.kit.rate_card is not None
    # Build table on 2027-03-11 (as_of=2027-03-11), then render on 2027-03-10 (-1 day).
    future_day = date(2027, 3, 11)
    future_table = build_price_table(
        cfg.kit.rate_card,
        [
            {
                "platform": "twitch",
                "key": "avg_ccv",
                "label": "Average concurrent viewers",
                "unit": "viewers",
                "value": 320,
                "as_of": future_day.isoformat(),
                "visibility": "public",
                "trust": {"label": "hand-kept", "method": "Typed."},
            },
            {
                "platform": "kick",
                "key": "avg_ccv",
                "label": "Average concurrent viewers",
                "unit": "viewers",
                "value": 140,
                "as_of": future_day.isoformat(),
                "visibility": "public",
                "trust": {"label": "hand-kept", "method": "Typed."},
            },
        ],
        generated=future_day,
    )
    assert future_table.age_days(date(2027, 3, 10)) == -1

    out, gated = tmp_path / "public", tmp_path / "gated"
    build_site(
        cfg, out, today=date(2027, 3, 10), gated_out=gated, price_table=future_table
    )
    gated_html = (gated / GATED_FILE).read_text(encoding="utf-8")
    assert 'class="kit-sponsor-stale" role="status"' in gated_html
    sponsor_start = gated_html.index('<section class="kit-sponsor"')
    sponsor_end = gated_html.index("</section>", sponsor_start)
    sponsor_html = gated_html[sponsor_start:sponsor_end]
    assert "more than" not in sponsor_html.lower()
    assert "days ago" not in sponsor_html.lower()
    assert "ahead of" in sponsor_html.lower()
    assert "2027-03-11" in sponsor_html
    assert "kit-sponsor-table" not in gated_html
    for forbidden in (
        "USD 512.00 to 960.00",
        "USD 224.00 to 420.00",
        "USD 417.00 to 823.00",
        "Usage rights",
        "Rush turnaround",
    ):
        assert forbidden not in gated_html


@pytest.mark.parametrize(
    "leaked_text",
    [
        "Public kit USD 417.00 to 823.00",
        "Public kit USD 512.00 to 960.00",
        "Public kit Dedicated canary format",
    ],
)
def test_public_kit_pdf_rejects_leaked_price_range_and_rendered_format_label(
    tmp_path: Path, leaked_text: str
) -> None:
    """Finding 3: public PDF rejects leaked ranges and space-separated labels."""
    cfg = make_config(sponsor_kit_doc())
    out, _ = build(tmp_path, cfg)

    def leaky_renderer(html: str, work: Path) -> bytes:
        return make_pdf([[leaked_text]])

    with pytest.raises(PdfLeakError):
        build_public_kit_pdf(
            cfg,
            site_dir=out,
            out_dir=tmp_path / "pdf-leak",
            name="kit-public.pdf",
            created=TODAY,
            renderer=leaky_renderer,
        )
    assert not (tmp_path / "pdf-leak" / "kit-public.pdf").exists()


def test_leak_guard_without_table_rejects_flat_range_and_format_label() -> None:
    """Finding 3: leak guard catches flat ranges and labels with price_table=None."""
    cfg = make_config(sponsor_kit_doc())
    assert cfg.kit is not None
    with pytest.raises(KitLeakError):
        check_no_gated_text(
            {Path("public.html"): b"<p>USD 417.00 to 823.00</p>"},
            cfg.kit,
        )
    with pytest.raises(KitLeakError):
        check_no_gated_text(
            {Path("public.html"): b"<p>Dedicated canary format</p>"},
            cfg.kit,
        )


def test_stage_gated_refuses_price_table_symlink_before_publishing_public_tree(
    tmp_path: Path,
) -> None:
    """Finding 5: symlink at price table path fails before _publish()."""
    out = tmp_path / "public"
    out.mkdir(mode=0o755)
    marker = out / "index.html"
    marker.write_text("PRIOR-PUBLIC-TREE", encoding="utf-8")

    gated = tmp_path / "gated"
    gated.mkdir(mode=0o700)
    victim = tmp_path / "victim.json"
    victim.write_text("UNTOUCHED", encoding="utf-8")
    (gated / PRICE_TABLE_FILE).symlink_to(victim)

    cfg = make_config(sponsor_kit_doc())
    with pytest.raises(ValueError, match="symbolic link"):
        build_site(cfg, out, today=TODAY, gated_out=gated)
    assert marker.read_text(encoding="utf-8") == "PRIOR-PUBLIC-TREE"
    assert victim.read_text(encoding="utf-8") == "UNTOUCHED"


@pytest.mark.parametrize("fail_step", [PRICE_TABLE_FILE.name, "kit-binding.json"])
def test_staged_gated_rollback_restores_price_table_on_commit_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_step: str
) -> None:
    """Finding 5: commit failure rolls back sponsor-price-table.json cleanly."""
    cfg1 = make_config(sponsor_kit_doc())
    out, gated = build(tmp_path, cfg1)
    before = {
        p.name: p.read_bytes()
        for p in sorted(gated.iterdir())
        if p.is_file() and p.name != LOCK_FILE.name
    }
    assert PRICE_TABLE_FILE.name in before

    cfg2 = make_config(
        sponsor_kit_doc(
            rate_card=sponsor_rate_card(min_booking="250"),
        )
    )

    def boom(name: str) -> None:
        if name == fail_step:
            raise OSError(f"injected failure at {name}")

    monkeypatch.setattr(site_kit, "_after_commit_step", boom)
    with pytest.raises(OSError, match="injected"):
        build_site(cfg2, out, today=TODAY, gated_out=gated)
    monkeypatch.setattr(site_kit, "_after_commit_step", None)

    after = {
        p.name: p.read_bytes()
        for p in sorted(gated.iterdir())
        if p.is_file() and p.name != LOCK_FILE.name
    }
    assert after == before
    assert not (gated / PENDING_FILE).exists()


def test_removing_rate_card_deletes_stale_price_table_json(tmp_path: Path) -> None:
    """Finding 5: removing kit.rate_card removes stale sponsor-price-table.json."""
    out, gated = build(tmp_path, make_config(sponsor_kit_doc()))
    assert (gated / PRICE_TABLE_FILE).is_file()

    build_site(make_config(gated_doc()), out, today=TODAY, gated_out=gated)
    assert not (gated / PRICE_TABLE_FILE).exists()
    assert (gated / GATED_FILE).is_file()
    assert "kit-sponsor" not in (gated / GATED_FILE).read_text(encoding="utf-8")


def test_explicit_price_table_parity_for_paths_csp_and_no_kit(tmp_path: Path) -> None:
    """Finding 6: explicit price_table threads into paths, CSP, warnings, kit=None."""
    card = RateCard.model_validate(sponsor_rate_card())
    table = build_price_table(card, [], generated=TODAY)

    cfg = make_config(kit_doc(), features={"kit_gate": True})
    assert has_gated_site_kit(cfg) is False
    assert has_gated_site_kit(cfg, has_price_table=True) is True
    assert RETRY_PAGE not in public_paths(cfg)
    assert RETRY_PAGE in public_paths(cfg, has_price_table=True)
    assert gate_path_extras(cfg) == {}
    extras = gate_path_extras(cfg, has_price_table=True)
    assert "/kit/" in extras and "/kit/retry/" in extras

    with pytest.raises(ValueError, match="--gated-out"):
        build_site(cfg, tmp_path / "missing-gated", today=TODAY, price_table=table)

    out, gated = tmp_path / "public", tmp_path / "gated"
    manifest = build_site(cfg, out, today=TODAY, gated_out=gated, price_table=table)
    assert (out / "kit" / "retry" / "index.html").is_file()
    headers = (out / "_headers").read_text(encoding="utf-8")
    assert "challenges.cloudflare.com" in headers
    assert not any(
        "no gate form or gated page is built" in w for w in manifest.warnings
    )
    assert (gated / PRICE_TABLE_FILE).is_file()

    # kit=None with kit_gate=True and explicit price_table must NOT demand --gated-out.
    no_kit_cfg = make_config(features={"kit_gate": True}).model_copy(
        update={"kit": None}
    )
    build_site(no_kit_cfg, tmp_path / "no-kit", today=TODAY, price_table=table)
    assert (tmp_path / "no-kit" / "index.html").is_file()


def test_plan_warnings_mentions_rate_card() -> None:
    """Finding 8: plan_warnings names sponsorship pricing / rate_card."""
    cfg = make_config(kit_doc(), features={"kit_gate": True})
    warnings = plan_warnings(cfg, None, TODAY)
    assert any("rate_card" in w and "sponsorship pricing" in w for w in warnings)


def test_private_kit_pdf_accepts_rate_card_only_gated_kit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Finding 8: build_kit_pdf accepts a gated kit whose only gate is rate_card."""
    cfg = make_config(sponsor_kit_doc(include_other_gated=False))
    out, gated = build(tmp_path, cfg)
    monkeypatch.setattr(
        pdf_module, "chromium_renderer", lambda *args, **kwargs: fake_renderer
    )
    result = build_kit_pdf(
        cfg,
        gated_dir=gated,
        site_dir=out,
        out_dir=tmp_path / "pdf-private",
        name="kit-private.pdf",
        created=TODAY,
    )
    assert result.path.is_file()


def test_unset_rate_card_keeps_gated_html_unchanged_and_omits_price_table(
    tmp_path: Path,
) -> None:
    """Finding 8: gated HTML is byte-for-byte identical when rate_card is unset."""
    _, gated_omitted = build(tmp_path / "omitted", make_config(gated_doc()))
    _, gated_none = build(tmp_path / "none", make_config(gated_doc(rate_card=None)))
    _, gated_empty = build(
        tmp_path / "empty", make_config(gated_doc(rate_card={"lines": []}))
    )

    bytes_omitted = (gated_omitted / GATED_FILE).read_bytes()
    bytes_none = (gated_none / GATED_FILE).read_bytes()
    bytes_empty = (gated_empty / GATED_FILE).read_bytes()
    assert bytes_omitted == bytes_none == bytes_empty
    assert b"kit-sponsor" not in bytes_omitted
    assert not (gated_omitted / PRICE_TABLE_FILE).exists()
    assert not (gated_none / PRICE_TABLE_FILE).exists()
    assert not (gated_empty / PRICE_TABLE_FILE).exists()


@pytest.mark.parametrize(
    "markup",
    [
        '<script src="/static/zone.js"></script>',
        '<button onclick="x()">go</button>',
        '<a href="javascript:alert(1)">Open</a>',
        '<a href="  java&#x09;script:alert(1)">Open</a>',
        '<iframe src="data:text/html,&lt;script&gt;alert(1)&lt;/script&gt;"></iframe>',
        '<object data="data:text/html,hi"></object>',
        '<img src="data:image/svg+xml;base64,PHN2Zz48L3N2Zz4=">',
        '<img src="data:image/png;base64,SGVsbG8=">',
        '<img src="data:image/png;base64,====">',
        '<meta http-equiv="refresh" content="0;url=javascript:alert(1)">',
    ],
)
def test_gated_page_with_javascript_is_refused(markup: str) -> None:
    page = f"<html><body>{markup}</body></html>"
    with pytest.raises(KitRemoteRequestError, match="no JavaScript"):
        check_gated_requests(page, {})


def test_gated_page_allows_inline_raster_image_data_url() -> None:
    page = (
        '<html><body><img src="data:image/png;base64,iVBORw0KGgo=" '
        'srcset="data:image/png;base64,iVBORw0KGgo= 1x, '
        'data:image/jpeg;base64,/9j/AA== 2x">'
        "</body></html>"
    )
    check_gated_requests(page, {})


def test_gated_page_with_iframe_srcdoc_is_refused() -> None:
    page = (
        '<iframe srcdoc="&lt;img src=&quot;https://example.com/p&quot;&gt;"></iframe>'
    )
    with pytest.raises(KitRemoteRequestError, match="srcdoc"):
        check_gated_requests(page, {})


@pytest.mark.parametrize(
    "leaked_fragment",
    [
        "USD 417.00",
        "USD 823.00",
        "+20% to +50%",
    ],
)
def test_leak_guard_catches_single_price_endpoint_and_modifier_effect(
    leaked_fragment: str,
) -> None:
    """F03: leak guard catches single price endpoints and modifier effect strings."""
    cfg = make_config(sponsor_kit_doc())
    assert cfg.kit is not None
    with pytest.raises(KitLeakError):
        check_no_gated_text(
            {Path("public.html"): f"<p>{leaked_fragment}</p>".encode()},
            cfg.kit,
        )


def test_leak_guard_catches_loaded_price_table_modifier_differing_from_rate_card() -> (
    None
):
    """R01: loaded table modifier effect is guarded even when rate_card differs."""
    from dataclasses import replace
    from decimal import Decimal

    cfg = make_config(sponsor_kit_doc())
    assert cfg.kit is not None and cfg.kit.rate_card is not None
    table = build_price_table(cfg.kit.rate_card, [], generated=TODAY)
    custom_mod = replace(
        table.modifiers[0],
        multiplier_low=Decimal("1.70"),
        multiplier_high=Decimal("1.90"),
    )
    custom_table = replace(table, modifiers=(custom_mod, *table.modifiers[1:]))
    with pytest.raises(KitLeakError):
        check_no_gated_text(
            {Path("public.html"): b"<p>+70% to +90%</p>"},
            cfg.kit,
            price_table=custom_table,
        )


def test_stage_gated_refuses_policy_symlink_before_publishing_public_tree(
    tmp_path: Path,
) -> None:
    """F04: symlink at kit-policy.txt fails in stage_gated before _publish()."""
    out = tmp_path / "public"
    out.mkdir(mode=0o755)
    marker = out / "index.html"
    marker.write_text("PRIOR-PUBLIC-TREE", encoding="utf-8")

    gated = tmp_path / "gated"
    gated.mkdir(mode=0o700)
    victim = tmp_path / "victim.txt"
    victim.write_text("UNTOUCHED", encoding="utf-8")
    (gated / "kit-policy.txt").symlink_to(victim)

    cfg = make_config(sponsor_kit_doc())
    with pytest.raises(ValueError, match="symbolic link"):
        build_site(cfg, out, today=TODAY, gated_out=gated)
    assert marker.read_text(encoding="utf-8") == "PRIOR-PUBLIC-TREE"
    assert victim.read_text(encoding="utf-8") == "UNTOUCHED"


def test_stage_gated_refuses_policy_directory_before_publishing_public_tree(
    tmp_path: Path,
) -> None:
    """R02: directory at kit-policy.txt fails in stage_gated before _publish()."""
    out = tmp_path / "public"
    out.mkdir(mode=0o755)
    marker = out / "index.html"
    marker.write_text("PRIOR-PUBLIC-TREE", encoding="utf-8")

    gated = tmp_path / "gated"
    gated.mkdir(mode=0o700)
    (gated / "kit-policy.txt").mkdir()

    cfg = make_config(sponsor_kit_doc())
    with pytest.raises(ValueError, match="not a regular file"):
        build_site(cfg, out, today=TODAY, gated_out=gated)
    assert marker.read_text(encoding="utf-8") == "PRIOR-PUBLIC-TREE"


@pytest.mark.parametrize(
    "markup",
    [
        '<img src="h&#10;ttps://example.invalid/x">',
        '<img src="ht&#x09;tps://example.invalid/x">',
        '<meta http-equiv="refresh" content="0;url=h&#10;ttps://example.invalid/x">',
        '<button formaction="https://example.invalid/collect">Send</button>',
        '<input type="submit" formaction="https://example.invalid/collect">',
        '<a href="/kit/" ping="https://example.invalid/beacon">Open</a>',
    ],
)
def test_gated_page_rejects_control_char_obfuscated_remote_urls(markup: str) -> None:
    """R04: newline/tab inside scheme still triggers KitRemoteRequestError."""
    page = f"<html><body>{markup}</body></html>"
    with pytest.raises(KitRemoteRequestError, match="another host"):
        check_gated_requests(page, {})


def test_leak_guard_catches_raw_clamped_price_and_loaded_metric_canaries() -> None:
    """R05: raw rate below min_booking and loaded metric label/value are guarded."""
    card = sponsor_rate_card(
        min_booking="100",
        lines=[
            {
                "id": "clamped-flat",
                "platform": "mastodon",
                "format": "written_post",
                "unit": "flat",
                "price": {"low": "57.13", "high": "59.13"},
            }
        ],
    )
    cfg = make_config(sponsor_kit_doc(rate_card=card))
    assert cfg.kit is not None and cfg.kit.rate_card is not None
    table = build_price_table(cfg.kit.rate_card, [], generated=TODAY)
    for raw_needle in ("USD 57.13", "USD 59.13", "USD 100.00"):
        with pytest.raises(KitLeakError):
            check_no_gated_text(
                {Path("public.html"): f"<p>{raw_needle}</p>".encode()},
                cfg.kit,
                price_table=table,
            )

    # Loaded table with a gated-only metric label and rendered value is caught.
    cfg_full = make_config(sponsor_kit_doc())
    assert cfg_full.kit is not None and cfg_full.kit.rate_card is not None
    full_table = build_price_table(
        cfg_full.kit.rate_card,
        [
            {
                "platform": "twitch",
                "key": "avg_ccv",
                "label": "Gated private cohort",
                "unit": "viewers",
                "value": 4321,
                "as_of": "2027-03-01",
                "visibility": "public",
                "trust": {"label": "hand-kept", "method": "Typed."},
            }
        ],
        generated=TODAY,
    )
    for metric_needle in (
        "Gated private cohort",
        "Gated private cohort: 4,321 viewers",
    ):
        with pytest.raises(KitLeakError):
            check_no_gated_text(
                {Path("public.html"): f"<p>{metric_needle}</p>".encode()},
                cfg_full.kit,
                price_table=full_table,
            )


def test_private_kit_pdf_refuses_stale_rate_card_until_rebuilt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """O1/T1: editing rate_card without rebuilding fails closed on private PDF."""
    cfg_a = make_config(sponsor_kit_doc())
    out, gated = build(tmp_path, cfg_a)
    monkeypatch.setattr(
        pdf_module, "chromium_renderer", lambda *args, **kwargs: fake_renderer
    )

    pdf_dir = tmp_path / "pdf-private"
    res_a = build_kit_pdf(
        cfg_a,
        gated_dir=gated,
        site_dir=out,
        out_dir=pdf_dir,
        name="kit-a.pdf",
        created=TODAY,
    )
    text_a = "\n".join(extract_pages(res_a.path.read_bytes()))
    assert "USD 417.00 to 823.00" in text_a
    assert "USD 512.00 to 960.00" in text_a

    # Edit rate_card to B (changed flat price + changed live rate) without rebuilding.
    card_b = sponsor_rate_card()
    card_b["lines"][0]["rate"] = {"low": "1.25", "high": "2.00"}
    card_b["lines"][2]["price"] = {"low": "900", "high": "1500"}
    cfg_b = make_config(sponsor_kit_doc(rate_card=card_b))

    stale_out = tmp_path / "pdf-stale"
    with pytest.raises(PdfError, match="Rebuild the site first"):
        build_kit_pdf(
            cfg_b,
            gated_dir=gated,
            site_dir=out,
            out_dir=stale_out,
            name="kit-b.pdf",
            created=TODAY,
        )
    assert not (stale_out / "kit-b.pdf").exists()

    # Direct text check against old PDF text also fails closed in _expected_text.
    assert cfg_b.kit is not None
    with pytest.raises(PdfError, match="sponsor pricing row"):
        check_text(
            cfg_b.kit,
            text_a,
            public=False,
            config=cfg_b,
            check_days=(TODAY,),
        )

    # Removing rate_card without rebuilding also fails closed.
    cfg_no_card = make_config(gated_doc())
    with pytest.raises(PdfError, match="Rebuild the site first"):
        build_kit_pdf(
            cfg_no_card,
            gated_dir=gated,
            site_dir=out,
            out_dir=stale_out,
            name="kit-no-card.pdf",
            created=TODAY,
        )
    assert not (stale_out / "kit-no-card.pdf").exists()

    # Rebuilding with rate_card B makes private PDF printing succeed with new ranges.
    build_site(cfg_b, out, today=TODAY, gated_out=gated)
    res_b = build_kit_pdf(
        cfg_b,
        gated_dir=gated,
        site_dir=out,
        out_dir=pdf_dir,
        name="kit-b.pdf",
        created=TODAY,
    )
    text_b = "\n".join(extract_pages(res_b.path.read_bytes()))
    assert "USD 900.00 to 1500.00" in text_b
    assert "USD 800.00 to 1280.00" in text_b
    assert "USD 417.00 to 823.00" not in text_b

    # Tampering kit.html back to an old range while sponsor-price-table.json matches B
    # is rejected by the locked build binding before rendering, and direct check_text
    # also rejects the altered text via _expected_text.
    gated_html = (gated / GATED_FILE).read_text(encoding="utf-8")
    (gated / GATED_FILE).write_text(
        gated_html.replace("USD 900.00 to 1500.00", "USD 417.00 to 823.00"),
        encoding="utf-8",
    )
    with pytest.raises(PdfError, match="build binding"):
        build_kit_pdf(
            cfg_b,
            gated_dir=gated,
            site_dir=out,
            out_dir=stale_out,
            name="kit-tampered.pdf",
            created=TODAY,
        )
    assert not (stale_out / "kit-tampered.pdf").exists()
    with pytest.raises(PdfError, match="sponsor pricing row"):
        check_text(
            cfg_b.kit,
            text_b.replace("USD 900.00 to 1500.00", "USD 417.00 to 823.00"),
            public=False,
            config=cfg_b,
            check_days=(TODAY,),
        )


def test_private_kit_pdf_refuses_aged_sponsor_table_and_accepts_stale_rebuild(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """O1/T1: printing after max_table_age_days without rebuilding fails closed."""
    cfg = make_config(sponsor_kit_doc(measure_as_of="2027-03-01"))
    out, gated = build(tmp_path, cfg)
    monkeypatch.setattr(
        pdf_module, "chromium_renderer", lambda *args, **kwargs: fake_renderer
    )

    # Built fresh on day 9 (2027-03-10); printing on day 46 (2027-04-16) without rebuild
    # must fail closed instead of printing expired/out-of-date ranges.
    stale_day = date(2027, 4, 16)
    stale_out = tmp_path / "pdf-aged"
    with pytest.raises(PdfError, match="staleness changed"):
        build_kit_pdf(
            cfg,
            gated_dir=gated,
            site_dir=out,
            out_dir=stale_out,
            name="kit-aged.pdf",
            created=stale_day,
        )
    assert not (stale_out / "kit-aged.pdf").exists()

    # Rebuilding on day 46 renders the stale notice with ranges withheld; PDF passes.
    build_site(cfg, out, today=stale_day, gated_out=gated)
    res_stale = build_kit_pdf(
        cfg,
        gated_dir=gated,
        site_dir=out,
        out_dir=stale_out,
        name="kit-stale.pdf",
        created=stale_day,
    )
    text_stale = "\n".join(extract_pages(res_stale.path.read_bytes()))
    assert "out of date" in text_stale.lower()
    assert "USD 417.00 to 823.00" not in text_stale
    assert "USD 512.00 to 960.00" not in text_stale

    # O1-1 / O1-3: tampering an aged kit.html to inject a withheld range (including
    # integer/alternate renderings like "USD 417 to 823") beside the intact stale
    # notice fails closed via the locked build binding in build_kit_pdf and via
    # withheld-range checks in direct check_text.
    stale_html = (gated / GATED_FILE).read_text(encoding="utf-8")
    tampered_html = stale_html.replace(
        "for current sponsorship rates.</p>",
        "for current sponsorship rates.</p><p>USD 417 to 823</p>",
        1,
    )
    assert tampered_html != stale_html
    (gated / GATED_FILE).write_text(tampered_html, encoding="utf-8")
    tampered_out = tmp_path / "pdf-stale-tampered"
    with pytest.raises(PdfError, match="build binding"):
        build_kit_pdf(
            cfg,
            gated_dir=gated,
            site_dir=out,
            out_dir=tampered_out,
            name="kit-stale-tampered.pdf",
            created=stale_day,
        )
    assert not (tampered_out / "kit-stale-tampered.pdf").exists()

    assert cfg.kit is not None
    check_text(cfg.kit, text_stale, public=False, config=cfg, check_days=(stale_day,))
    for withheld in (
        "USD 417 to 823",
        "USD 417.00 to 823.00",
        "USD 512.00 to 960.00",
        "$417 to $823",
        "USD 512-960",
    ):
        with pytest.raises(PdfError, match="withheld sponsorship pricing"):
            check_text(
                cfg.kit,
                f"{text_stale}\n{withheld}\n",
                public=False,
                config=cfg,
                check_days=(stale_day,),
            )


def test_private_kit_pdf_refuses_backdated_created_after_expiry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """O1-2: backdating created to build day after expiry fails closed."""
    cfg = make_config(sponsor_kit_doc(measure_as_of="2027-03-01"))
    out, gated = build(tmp_path, cfg)
    monkeypatch.setattr(
        pdf_module, "chromium_renderer", lambda *args, **kwargs: fake_renderer
    )

    # Actual wall-clock day advances past valid_until (2027-04-09), while caller
    # backdates created to the original build date (TODAY = 2027-03-10).
    monkeypatch.setattr(pdf_module, "utc_today", lambda: date(2027, 4, 10))
    backdated_out = tmp_path / "pdf-backdated"
    with pytest.raises(PdfError, match="staleness changed"):
        build_kit_pdf(
            cfg,
            gated_dir=gated,
            site_dir=out,
            out_dir=backdated_out,
            name="kit-backdated.pdf",
            created=TODAY,
        )
    assert not (backdated_out / "kit-backdated.pdf").exists()


def test_normal_build_site_consumes_verified_measures_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Normal build_site path routes sponsor pricing through kit-measures.json."""
    import reach_around.sponsor.price_table as pt_module

    calls: list[dict[str, Any]] = []
    real_loader = pt_module.build_price_table_from_measures_file

    def spy_loader(
        measures_path: Path,
        gated_dir: Path,
        card: Any,
        **kwargs: Any,
    ) -> Any:
        calls.append(
            {
                "name": measures_path.name,
                "exists": measures_path.is_file(),
                "mode": measures_path.stat().st_mode & 0o777,
                "expected_measures_digest": kwargs.get("expected_measures_digest"),
                "expected_policy": kwargs.get("expected_policy"),
            }
        )
        return real_loader(measures_path, gated_dir, card, **kwargs)

    monkeypatch.setattr(pt_module, "build_price_table_from_measures_file", spy_loader)

    cfg = make_config(sponsor_kit_doc())
    out, gated = build(tmp_path, cfg)

    assert len(calls) == 1
    assert calls[0]["name"] == "kit-measures.json"
    assert calls[0]["exists"] is True
    assert calls[0]["mode"] == 0o600
    assert calls[0]["expected_measures_digest"]
    assert calls[0]["expected_policy"]
    gated_html = (gated / GATED_FILE).read_text(encoding="utf-8")
    assert "USD 512.00 to 960.00" in gated_html
    assert "USD 224.00 to 420.00" in gated_html
    assert (gated / PRICE_TABLE_FILE).is_file()


def test_cli_build_measures_file_flag_consumes_and_verifies(
    tmp_path: Path,
) -> None:
    """CLI `reach-around build --measures-file` verifies kit-measures.json."""
    from datetime import UTC, datetime, timedelta

    import yaml

    from reach_around.cli import main as cli_main

    now_day = datetime.now(UTC).date()
    measure_day = (now_day - timedelta(days=5)).isoformat()
    period_start = (now_day - timedelta(days=35)).isoformat()
    period_end = (now_day - timedelta(days=6)).isoformat()
    kit_payload = sponsor_kit_doc(measure_as_of=measure_day)
    for live_entry in kit_payload["live"]:
        live_entry["period_start"] = period_start
        live_entry["period_end"] = period_end
    cfg = make_config(kit_payload)
    cfg_path = tmp_path / "site.yaml"
    cfg_path.write_text(
        yaml.safe_dump(cfg.model_dump(mode="json", exclude_none=True)),
        encoding="utf-8",
    )
    out = tmp_path / "public"
    gated = tmp_path / "gated"
    manifest = tmp_path / "manifest.json"
    inventory = tmp_path / "inventory.json"

    # Initial CLI build produces site + gated binding.
    rc1 = cli_main(
        [
            "build",
            "--config",
            str(cfg_path),
            "--out",
            str(out),
            "--gated-out",
            str(gated),
            "--manifest",
            str(manifest),
            "--assets-inventory",
            str(inventory),
        ]
    )
    assert rc1 == 0
    assert (gated / PRICE_TABLE_FILE).is_file()

    measures_path = build_measures_file(
        cfg,
        site_dir=out,
        gated_dir=gated,
        out_dir=tmp_path / "private",
        generated=now_day,
    )

    # Rebuild via CLI with explicit --measures-file succeeds.
    rc2 = cli_main(
        [
            "build",
            "--config",
            str(cfg_path),
            "--out",
            str(out),
            "--gated-out",
            str(gated),
            "--manifest",
            str(manifest),
            "--assets-inventory",
            str(inventory),
            "--measures-file",
            str(measures_path),
        ]
    )
    assert rc2 == 0
    assert "USD 512.00 to 960.00" in (gated / GATED_FILE).read_text(encoding="utf-8")

    # Tampered kit-measures.json fails closed with non-zero CLI exit.
    doc = json.loads(measures_path.read_text(encoding="utf-8"))
    doc["measures"][0]["value"] = doc["measures"][0]["value"] + 1
    measures_path.write_text(json.dumps(doc, indent=2), encoding="utf-8")
    rc3 = cli_main(
        [
            "build",
            "--config",
            str(cfg_path),
            "--out",
            str(out),
            "--gated-out",
            str(gated),
            "--manifest",
            str(manifest),
            "--assets-inventory",
            str(inventory),
            "--measures-file",
            str(measures_path),
        ]
    )
    assert rc3 == 1


def test_render_kit_fails_closed_without_precomputed_price_table() -> None:
    """render_kit refuses to compute sponsor pricing directly from data['measures']."""
    from reach_around.site.build import _kit_base
    from reach_around.site.kit import render_kit
    from reach_around.site.overrides import make_environment

    cfg = make_config(sponsor_kit_doc())
    env = make_environment(None)
    env.globals["asset"] = lambda p: p
    env.globals["asset_url"] = lambda v, r: v
    env.globals["absolute_asset_url"] = lambda v: v
    env.globals["font_preloads"] = lambda r: []
    env.globals["footer_copyright"] = ""
    env.globals["site_nav"] = None
    env.globals["site_noindex"] = False
    env.globals["has_live_script"] = False
    env.globals["frame_plan"] = {}
    env.globals["frame_sizes"] = {}
    env.globals["frame_art"] = {}
    env.globals["frame_bare"] = frozenset()
    env.globals["frame_amber"] = frozenset()
    with pytest.raises(PriceTableError, match="verified measures"):
        render_kit(
            env,
            cfg,
            None,
            TODAY,
            _kit_base(cfg, [[]], False),
            price_table=None,
        )
