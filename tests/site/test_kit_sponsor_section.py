# SPDX-License-Identifier: Apache-2.0
"""Gated sponsor section, staleness, zero-JS and public-leak tests (#641)."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from test_kit_build import Page, build, gated_doc, kit_doc, make_config, tree_bytes

from kitpdfharness import fake_renderer, make_pdf
from reach_around.kit.measures_file import build_measures_file
from reach_around.kit.pdf import PdfLeakError, build_public_kit_pdf
from reach_around.kit.stage import stage_page
from reach_around.site.build import build_site
from reach_around.site.kit import (
    GATED_FILE,
    KitLeakError,
    check_gated_requests,
    check_no_gated_text,
)
from reach_around.sponsor.price_table import (
    PRICE_TABLE_FILE,
    build_price_table_from_measures_file,
)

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
