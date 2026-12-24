# SPDX-License-Identifier: Apache-2.0
"""Build-time sponsor price table tests (#641)."""

from __future__ import annotations

import json
import os
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from reach_around.config import SiteConfig
from reach_around.config.measures import Measure
from reach_around.config.trust import Trust
from reach_around.kit.measures_file import MeasuresFileError, build_measures_file
from reach_around.site.build import build_site
from reach_around.sponsor.price_table import (
    DEFAULT_MAX_TABLE_AGE_DAYS,
    KIND,
    NOTICE,
    PRICE_TABLE_FILE,
    SCHEMA_VERSION,
    PriceTableError,
    build_price_table,
    build_price_table_from_measures_file,
    load_price_table,
    sponsor_section_view,
    write_price_table,
)
from reach_around.sponsor.ratecard import RateCard

GENERATED = date(2027, 3, 10)
MEASURE_DAY = date(2027, 3, 1)


def sample_rate_card(**overrides: Any) -> RateCard:
    data: dict[str, Any] = {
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
                "id": "video-dedicated",
                "platform": "youtube",
                "format": "dedicated_video",
                "unit": "cpm",
                "metric": {"key": "views", "window": "30d"},
                "rate": {"low": "30", "high": "80"},
            },
            {
                "id": "fedi-post",
                "platform": "mastodon",
                "format": "written_post",
                "unit": "flat",
                "price": {"low": "40", "high": "120"},
            },
        ],
        "modifiers": [
            {
                "id": "usage",
                "multiplier": {"low": "1.20", "high": "1.50"},
                "source": "Convention",
            },
            {
                "id": "rush",
                "multiplier": {"low": "1.25", "high": "1.50"},
                "source": "Invented",
            },
        ],
    }
    data.update(overrides)
    return RateCard.model_validate(data)


def sample_measures(as_of: date = MEASURE_DAY) -> list[Measure]:
    return [
        Measure(
            platform="twitch",
            key="avg_ccv",
            label="Average concurrent viewers",
            unit="viewers",
            value=320,
            as_of=as_of,
            visibility="public",
            trust=Trust("hand-kept", "Typed by the owner from Twitch dashboard."),
            block="live",
        ),
        Measure(
            platform="kick",
            key="avg_ccv",
            label="Average concurrent viewers",
            unit="viewers",
            value=140,
            as_of=as_of,
            visibility="public",
            trust=Trust("hand-kept", "Typed by the owner from Kick dashboard."),
            block="live",
        ),
        Measure(
            platform="youtube",
            key="views",
            label="Views",
            unit="views",
            value=14200,
            as_of=as_of,
            visibility="gated",
            trust=Trust("api", "Read from the platform API."),
            block="derived",
        ),
    ]


def test_rate_card_max_table_age_days_default_and_validation() -> None:
    card = RateCard()
    assert card.max_table_age_days == DEFAULT_MAX_TABLE_AGE_DAYS == 45
    assert RateCard.model_validate({"max_table_age_days": 14}).max_table_age_days == 14
    for bad in (0, -1, 1.5, True, "45"):
        with pytest.raises(ValidationError):
            RateCard.model_validate({"max_table_age_days": bad})


def test_build_price_table_computes_ranges_modifiers_and_provenance() -> None:
    card = sample_rate_card()
    table = build_price_table(card, sample_measures(), generated=GENERATED)

    assert table.schema_version == SCHEMA_VERSION
    assert table.kind == KIND
    assert table.notice == NOTICE
    assert table.currency == "USD"
    assert table.generated == GENERATED
    assert table.as_of == MEASURE_DAY
    assert table.valid_days == 30
    assert table.valid_until == date(2027, 4, 9)
    assert table.max_table_age_days == 45
    assert table.missing_lines == ()

    # Preserves config order with Twitch and Kick side by side.
    assert [line.id for line in table.lines] == [
        "live-twitch",
        "live-kick",
        "video-dedicated",
        "fedi-post",
    ]
    twitch, kick, youtube, fedi = table.lines

    assert (twitch.unit_low, twitch.unit_high) == (Decimal("256.00"), Decimal("480.00"))
    assert (twitch.low, twitch.high) == (Decimal("512.00"), Decimal("960.00"))
    assert twitch.default_quantity == Decimal("2")
    assert twitch.max_quantity == Decimal("8")
    assert twitch.metric is not None
    assert twitch.metric.value == Decimal("320")
    assert twitch.metric.trust_label == "hand-kept"
    assert twitch.metric.as_of == MEASURE_DAY

    assert (kick.unit_low, kick.unit_high) == (Decimal("112.00"), Decimal("210.00"))
    assert (kick.low, kick.high) == (Decimal("224.00"), Decimal("420.00"))
    assert kick.formula == twitch.formula
    assert kick.unit == twitch.unit

    assert (youtube.low, youtube.high) == (Decimal("426.00"), Decimal("1136.00"))
    assert youtube.metric is not None
    assert youtube.metric.trust_label == "api"

    # min_booking=100 floor is applied internally to flat 40..120 without leaking floor.
    assert (fedi.low, fedi.high) == (Decimal("100.00"), Decimal("120.00"))
    assert "no market benchmark" in fedi.source.lower()
    assert fedi.metric is None

    assert [mod.id for mod in table.modifiers] == ["usage", "rush"]
    assert table.modifiers[0].multiplier_low == Decimal("1.20")
    assert table.modifiers[0].reference
    assert table.bundle_discount_low == Decimal("0.10")
    assert table.bundle_discount_high == Decimal("0.15")
    assert table.bundle_discount_source == "Invented"

    # Brand-facing serialized JSON must not leak internal floor or creator raw rates.
    serialized = table.to_json()
    assert "min_booking" not in serialized
    assert '"rate"' not in serialized


def test_missing_metric_is_never_invented_or_zeroed() -> None:
    card = sample_rate_card()
    only_twitch = [m for m in sample_measures() if m.platform == "twitch"]
    table = build_price_table(card, only_twitch, generated=GENERATED)
    assert [line.id for line in table.lines] == ["live-twitch", "fedi-post"]
    assert table.missing_lines == ("live-kick", "video-dedicated")


def test_private_measure_is_rejected_fail_closed() -> None:
    card = sample_rate_card()
    private_row = Measure(
        platform="twitch",
        key="avg_ccv",
        label="Average concurrent viewers",
        unit="viewers",
        value=320,
        as_of=MEASURE_DAY,
        visibility="private",
        trust=Trust("hand-kept", "Private."),
        block="live",
    )
    with pytest.raises(PriceTableError, match="private"):
        build_price_table(card, [private_row], generated=GENERATED)


def test_stale_clock_boundary_and_section_view_fallback() -> None:
    card = sample_rate_card(max_table_age_days=45)
    table = build_price_table(
        card, sample_measures(date(2027, 3, 1)), generated=GENERATED
    )

    # Exactly 45 days after 2027-03-01 is 2027-04-15 -> fresh.
    fresh_clock = date(2027, 4, 15)
    assert table.age_days(fresh_clock) == 45
    assert not table.is_stale(fresh_clock)
    fresh_view = sponsor_section_view(
        table, today=fresh_clock, contact="sponsors@example.com", has_inquiry=True
    )
    assert fresh_view["stale"] is False
    assert len(fresh_view["lines"]) == 4
    assert len(fresh_view["modifiers"]) == 2
    assert fresh_view["bundle_discount"] is not None

    # Day 46 (2027-04-16) -> stale; ranges and modifiers are withheld.
    stale_clock = date(2027, 4, 16)
    assert table.age_days(stale_clock) == 46
    assert table.is_stale(stale_clock)
    stale_view = sponsor_section_view(
        table, today=stale_clock, contact="sponsors@example.com", has_inquiry=True
    )
    assert stale_view["stale"] is True
    assert stale_view["lines"] == []
    assert stale_view["modifiers"] == []
    assert stale_view["bundle_discount"] is None
    assert stale_view["contact"] == "sponsors@example.com"


def test_write_and_load_price_table_roundtrip_and_strict_checks(tmp_path: Path) -> None:
    table = build_price_table(
        sample_rate_card(), sample_measures(), generated=GENERATED
    )
    out = tmp_path / "private"
    written = write_price_table(table, out)
    assert written == out / PRICE_TABLE_FILE
    assert written.stat().st_mode & 0o777 == 0o600
    loaded = load_price_table(written)
    assert loaded == table

    # Duplicate keys rejected.
    bad_dup = out / "dup.json"
    bad_dup.write_text('{"schema_version": 1, "schema_version": 1}', encoding="utf-8")
    os.chmod(bad_dup, 0o600)
    with pytest.raises(PriceTableError):
        load_price_table(bad_dup)

    # Symlink rejected.
    link = out / "link.json"
    link.symlink_to(written)
    with pytest.raises(PriceTableError):
        load_price_table(link)


def test_build_price_table_from_measures_file_verifies_binding(tmp_path: Path) -> None:
    card = sample_rate_card(min_booking="0")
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
            "features": {"kit_gate": True},
            "privacy": {
                "controller_name": "Example Creator",
                "contact": "example.com/contact",
            },
            "kit": {
                "title": "Example Creator media kit",
                "about": "Synthetic creator.",
                "live": [
                    {
                        "platform": "twitch",
                        "period_start": "2027-02-01",
                        "period_end": "2027-02-28",
                        "as_of": "2027-03-01",
                        "avg_ccv": 320,
                    },
                    {
                        "platform": "kick",
                        "period_start": "2027-02-01",
                        "period_end": "2027-02-28",
                        "as_of": "2027-03-01",
                        "avg_ccv": 140,
                    },
                ],
                "rate_card": card.model_dump(mode="json"),
            },
        }
    )
    site_out = tmp_path / "public"
    gated_out = tmp_path / "gated"
    private_out = tmp_path / "private"
    build_site(config, site_out, today=GENERATED, gated_out=gated_out)
    measures_path = build_measures_file(
        config,
        site_dir=site_out,
        gated_dir=gated_out,
        out_dir=private_out,
        generated=GENERATED,
    )
    table = build_price_table_from_measures_file(measures_path, gated_out, card)
    assert [line.id for line in table.lines] == [
        "live-twitch",
        "live-kick",
        "fedi-post",
    ]
    assert table.missing_lines == ("video-dedicated",)
    assert table.lines[0].low == Decimal("512.00")
    assert table.lines[1].low == Decimal("224.00")
    assert table.lines[2].low == Decimal("40.00")

    # Tampering with measures file must fail closed.
    raw = json.loads(measures_path.read_text(encoding="utf-8"))
    raw["measures"][0]["value"] = 999999
    measures_path.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(MeasuresFileError):
        build_price_table_from_measures_file(measures_path, gated_out, card)
