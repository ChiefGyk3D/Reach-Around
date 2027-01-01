# SPDX-License-Identifier: Apache-2.0
"""Build-time sponsor price table tests (#641)."""

from __future__ import annotations

import json
import os
from datetime import date, datetime, timedelta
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
    MAX_TABLE_BYTES,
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

    assert (twitch.low, twitch.high) == (Decimal("512.00"), Decimal("960.00"))
    assert twitch.default_quantity == Decimal("2")
    assert twitch.max_quantity == Decimal("8")
    assert twitch.metric is not None
    assert twitch.metric.value == Decimal("320")
    assert twitch.metric.trust_label == "hand-kept"
    assert twitch.metric.as_of == MEASURE_DAY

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
    card = sample_rate_card(valid_days=60, max_table_age_days=45)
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


def test_serialized_price_table_omits_unit_bounds_and_prefloor_prices() -> None:
    """Finding 1: unit_low/unit_high and pre-floor bounds never appear in JSON."""
    table = build_price_table(
        sample_rate_card(), sample_measures(), generated=GENERATED
    )
    for line in table.lines:
        assert not hasattr(line, "unit_low")
        assert not hasattr(line, "unit_high")
    serialized = table.to_json()
    assert "unit_low" not in serialized
    assert "unit_high" not in serialized
    # Pre-floor fedi-post bound (40.00) and pre-quantity 1h Twitch bounds (256/480).
    assert "40.00" not in serialized
    assert "256.00" not in serialized
    assert "480.00" not in serialized


def test_negative_age_days_and_future_as_of_fail_closed() -> None:
    """Finding 2: negative age_days / future as_of fail closed with clock_skew flag."""
    table = build_price_table(
        sample_rate_card(max_table_age_days=45),
        sample_measures(date(2027, 3, 1)),
        generated=GENERATED,
    )
    # age_days == -1 (one day before table as_of)
    before_day = date(2027, 2, 28)
    assert table.age_days(before_day) == -1
    assert table.is_stale(before_day) is True
    skew_view = sponsor_section_view(
        table, today=before_day, contact="sponsors@example.com", has_inquiry=True
    )
    assert skew_view["stale"] is True
    assert skew_view["clock_skew"] is True
    assert skew_view["age_days"] == -1
    assert skew_view["lines"] == []
    assert skew_view["modifiers"] == []
    assert skew_view["bundle_discount"] is None

    # Future as_of table evaluated on an earlier date.
    future_table = build_price_table(
        sample_rate_card(max_table_age_days=45),
        sample_measures(date(2027, 3, 20)),
        generated=date(2027, 3, 20),
    )
    assert future_table.age_days(date(2027, 3, 10)) == -10
    assert future_table.is_stale(date(2027, 3, 10)) is True
    future_view = sponsor_section_view(future_table, today=date(2027, 3, 10))
    assert future_view["stale"] is True
    assert future_view["clock_skew"] is True
    assert future_view["lines"] == []
    assert future_view["modifiers"] == []


def _write_json(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    os.chmod(path, 0o600)
    return path


def test_load_price_table_rejects_strict_schema_and_domain_violations(
    tmp_path: Path,
) -> None:
    """Finding 4: strict schema, bounds, date consistency, enums, decimals, size."""
    table = build_price_table(
        sample_rate_card(), sample_measures(), generated=GENERATED
    )
    base_doc = table.to_dict()

    def check_doc(mutator: Any, name: str) -> None:
        doc = json.loads(json.dumps(base_doc))
        mutator(doc)
        path = _write_json(tmp_path / f"{name}.json", json.dumps(doc))
        with pytest.raises(PriceTableError):
            load_price_table(path)

    # JSON non-finite constants (NaN / Infinity).
    for const in ("NaN", "Infinity", "-Infinity"):
        raw = json.dumps(base_doc).replace('"512.00"', const, 1)
        path = _write_json(tmp_path / f"const_{const}.json", raw)
        with pytest.raises(PriceTableError):
            load_price_table(path)

    # Oversized file (> 1 MiB).
    big = tmp_path / "oversized.json"
    big.write_bytes(b" " * (MAX_TABLE_BYTES + 1))
    os.chmod(big, 0o600)
    with pytest.raises(PriceTableError):
        load_price_table(big)

    # Extra smuggled keys in nested objects.
    check_doc(lambda d: d["lines"][0].__setitem__("min_booking", "100"), "line_min")
    check_doc(lambda d: d["lines"][0].__setitem__("rate", "1.00"), "line_rate")
    check_doc(lambda d: d["lines"][0].__setitem__("unit_low", "40.00"), "line_ulow")
    check_doc(lambda d: d["lines"][0]["metric"].__setitem__("extra", "x"), "metric_ex")
    check_doc(lambda d: d["modifiers"][0].__setitem__("extra", "x"), "mod_ex")

    # Reversed / out-of-range bounds.
    check_doc(
        lambda d: d["lines"][0].update({"low": "999.00", "high": "100.00"}),
        "rev_line",
    )
    check_doc(
        lambda d: d["lines"][0].update({"default_quantity": "9", "max_quantity": "8"}),
        "rev_qty",
    )
    check_doc(
        lambda d: d["modifiers"][0].update(
            {"multiplier_low": "1.60", "multiplier_high": "1.20"}
        ),
        "rev_mod",
    )
    check_doc(
        lambda d: d["bundle_discount"].update({"low": "0.20", "high": "0.10"}),
        "rev_bundle",
    )
    check_doc(
        lambda d: d["bundle_discount"].update({"high": "1.01"}),
        "bundle_over_one",
    )

    # Bad currency, trust_label, modifier source.
    for bad_curr in ("usd", "US", "USDD", "123"):
        check_doc(lambda d, c=bad_curr: d.__setitem__("currency", c), f"cur_{bad_curr}")
    check_doc(
        lambda d: d["lines"][0]["metric"].__setitem__("trust_label", "made-up"),
        "bad_trust",
    )
    check_doc(
        lambda d: d["modifiers"][0].__setitem__("source", "Blog"),
        "bad_mod_source",
    )

    # Date consistency: as_of > generated, valid_until mismatch.
    check_doc(
        lambda d: d.__setitem__("as_of", (GENERATED + timedelta(days=1)).isoformat()),
        "as_of_after_generated",
    )
    check_doc(
        lambda d: d.__setitem__(
            "valid_until", (GENERATED + timedelta(days=31)).isoformat()
        ),
        "valid_until_mismatch",
    )

    # Duplicate line.id and modifier.id.
    check_doc(
        lambda d: d["lines"][1].__setitem__("id", d["lines"][0]["id"]),
        "dup_line_id",
    )
    check_doc(
        lambda d: d["modifiers"][1].__setitem__("id", d["modifiers"][0]["id"]),
        "dup_mod_id",
    )

    # Unit vs metric consistency.
    check_doc(
        lambda d: d["lines"][3].__setitem__("metric", d["lines"][0]["metric"]),
        "flat_with_metric",
    )
    check_doc(
        lambda d: d["lines"][0].__setitem__("metric", None),
        "metered_without_metric",
    )

    # Whitespace-padded, signed zero, and non-finite string decimals.
    for idx, bad_dec in enumerate((" 512.00", "512.00 ", "-0", "-0.00", "NaN", "Inf")):
        check_doc(
            lambda d, v=bad_dec: d["lines"][0].__setitem__("low", v),
            f"bad_dec_{idx}",
        )


def test_row_day_rejects_datetime_and_non_iso_dates() -> None:
    """Finding 7: _row_day rejects datetime instances and non-YYYY-MM-DD strings."""
    card = sample_rate_card()
    for bad_as_of in (datetime(2027, 3, 1, 12, 0), "20270301", "2027-W09-1"):
        row = {
            "platform": "twitch",
            "key": "avg_ccv",
            "label": "Average concurrent viewers",
            "unit": "viewers",
            "value": 320,
            "as_of": bad_as_of,
            "visibility": "public",
            "trust": {"label": "hand-kept", "method": "Typed."},
        }
        with pytest.raises(PriceTableError):
            build_price_table(card, [row], generated=GENERATED)


def _load_doc(tmp_path: Path, doc: dict[str, Any], name: str) -> None:
    path = tmp_path / f"{name}.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    os.chmod(path, 0o600)
    load_price_table(path)


def test_count_below_privacy_floor_is_withheld_and_rejected_on_load(
    tmp_path: Path,
) -> None:
    """A raw count of 1..4 never enters the table; load rejects it too."""
    measures = [
        Measure(
            platform="twitch",
            key="avg_ccv",
            label="Average concurrent viewers",
            unit="viewers",
            value=3,
            as_of=MEASURE_DAY,
            visibility="public",
            trust=Trust("hand-kept", "Typed by the owner."),
            block="live",
        )
    ]
    table = build_price_table(sample_rate_card(), measures, generated=GENERATED)
    assert "live-twitch" in table.missing_lines
    assert all(line.id != "live-twitch" for line in table.lines)
    assert '"value": "3"' not in table.to_json()

    good = build_price_table(
        sample_rate_card(), sample_measures(), generated=GENERATED
    ).to_dict()
    good["lines"][0]["metric"]["value"] = "3"
    with pytest.raises(PriceTableError, match="privacy floor"):
        _load_doc(tmp_path, good, "below_floor")


def test_table_is_stale_after_valid_until() -> None:
    card = sample_rate_card()
    assert card.valid_days == 30 and card.max_table_age_days == 45
    table = build_price_table(card, sample_measures(), generated=GENERATED)
    assert not table.is_stale(GENERATED + timedelta(days=30))
    assert table.is_stale(GENERATED + timedelta(days=31))


def test_future_dated_measure_is_rejected_on_build_and_load(
    tmp_path: Path,
) -> None:
    future = GENERATED + timedelta(days=1)
    with pytest.raises(PriceTableError, match="future"):
        build_price_table(
            sample_rate_card(), sample_measures(as_of=future), generated=GENERATED
        )

    doc = build_price_table(
        sample_rate_card(), sample_measures(), generated=GENERATED
    ).to_dict()
    doc["lines"][0]["metric"]["as_of"] = future.isoformat()
    with pytest.raises(PriceTableError, match="after generated"):
        _load_doc(tmp_path, doc, "future_metric")


def test_table_is_stale_before_its_generated_date() -> None:
    generated = date(2026, 12, 25)
    table = build_price_table(
        sample_rate_card(),
        sample_measures(as_of=date(2026, 12, 23)),
        generated=generated,
    )
    assert table.is_stale(date(2026, 12, 24)) is True
    assert table.is_stale(generated) is False
    skewed = sponsor_section_view(table, today=date(2026, 12, 24))
    assert skewed["clock_skew"] is True


def test_stale_line_as_of_mismatch_is_rejected_and_caught_in_is_stale(
    tmp_path: Path,
) -> None:
    """F01: loader rejects as_of mismatch; is_stale checks line and metric dates."""
    table = build_price_table(
        sample_rate_card(), sample_measures(), generated=GENERATED
    )
    doc = table.to_dict()
    doc["as_of"] = GENERATED.isoformat()
    with pytest.raises(PriceTableError, match="oldest line date"):
        _load_doc(tmp_path, doc, "newer_top_as_of")

    doc2 = table.to_dict()
    doc2["lines"][0]["metric"]["as_of"] = (MEASURE_DAY - timedelta(days=5)).isoformat()
    with pytest.raises(PriceTableError, match="must match metric.as_of"):
        _load_doc(tmp_path, doc2, "metric_line_mismatch")

    # Even when constructed with a mismatched table as_of, is_stale fails closed.
    from dataclasses import replace

    tampered = replace(table, as_of=GENERATED)
    assert tampered.is_stale(MEASURE_DAY + timedelta(days=46)) is True


def test_excessive_valid_days_is_rejected_by_model_and_loader(
    tmp_path: Path,
) -> None:
    """F05: extreme valid_days / max_table_age_days cannot trigger OverflowError."""
    with pytest.raises(ValidationError):
        sample_rate_card(valid_days=1_000_000_000)
    with pytest.raises(ValidationError):
        sample_rate_card(max_table_age_days=1_000_000_000)

    doc = build_price_table(
        sample_rate_card(), sample_measures(), generated=GENERATED
    ).to_dict()
    doc["valid_days"] = 1_000_000_000
    with pytest.raises(PriceTableError, match="maximum"):
        _load_doc(tmp_path, doc, "overflow_valid_days")


@pytest.mark.parametrize(
    "line",
    [
        {
            "id": "live-huge",
            "platform": "twitch",
            "format": "live_integration",
            "unit": "ccv_hour",
            "metric": {"key": "avg_ccv", "window": "30d"},
            "rate": {"low": str(10**12), "high": str(10**12)},
            "hours": {"default": str(10**12), "max": str(10**12)},
        },
        {
            "id": "video-huge",
            "platform": "youtube",
            "format": "dedicated_video",
            "unit": "cpm",
            "metric": {"key": "views", "window": "30d"},
            "rate": {"low": str(10**12), "high": str(10**12)},
        },
    ],
)
def test_oversized_computed_line_fails_closed_with_price_table_error(
    line: dict[str, Any],
) -> None:
    """Huge valid inputs raise PriceTableError, never decimal.InvalidOperation."""
    card = sample_rate_card(lines=[line])
    measures = [
        {
            "platform": line["platform"],
            "key": line["metric"]["key"],
            "label": "Huge measure",
            "unit": "count",
            "value": 10**15,
            "as_of": MEASURE_DAY.isoformat(),
            "visibility": "public",
            "trust": {"label": "hand-kept", "method": "Typed."},
        }
    ]
    with pytest.raises(PriceTableError, match="maximum"):
        build_price_table(card, measures, generated=GENERATED)


def test_huge_decimal_quantity_is_rejected_before_rendering(tmp_path: Path) -> None:
    """R06: 5000-digit decimal string fails load_price_table and RateCard cleanly."""
    huge = "9" * 5000
    with pytest.raises(ValidationError):
        sample_rate_card(min_booking=huge)

    doc = build_price_table(
        sample_rate_card(), sample_measures(), generated=GENERATED
    ).to_dict()
    doc["lines"][0]["max_quantity"] = huge
    with pytest.raises(PriceTableError, match="plain decimal"):
        _load_doc(tmp_path, doc, "huge_decimal")

    doc2 = build_price_table(
        sample_rate_card(), sample_measures(), generated=GENERATED
    ).to_dict()
    thirty_two_nines = "9" * 32
    doc2["lines"][0]["low"] = thirty_two_nines
    doc2["lines"][0]["high"] = thirty_two_nines
    with pytest.raises(PriceTableError, match="maximum"):
        _load_doc(tmp_path, doc2, "quantize_overflow_decimal")
