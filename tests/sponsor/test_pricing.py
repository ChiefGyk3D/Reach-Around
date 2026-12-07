# SPDX-License-Identifier: Apache-2.0
from datetime import date
from decimal import Decimal as D

import pytest
from pydantic import ValidationError

from reach_around.sponsor.formulas import Input, blend, cpm, flat, live
from reach_around.sponsor.offer import check_offer
from reach_around.sponsor.ratecard import RateCard


def metric(value: str) -> Input:
    return Input(D(value), "typed", date(2026, 1, 1))


@pytest.mark.parametrize("value", ["0", "1", "1000000"])
def test_formulas(value: str) -> None:
    live_result = live(metric(value), D("2"), D("0.8"), D("1.5"))
    cpm_result = cpm(metric(value), D("30"), D("80"))
    assert live_result.low == D(value) * D("1.6")
    assert cpm_result.high == D(value) * D("0.08")
    for result in (live_result, cpm_result, flat(D("40"), D("120"), date(2026, 1, 1))):
        assert result.formula and result.source and result.inputs and result.as_of


def test_flat_label_and_bundle() -> None:
    a = flat(D("100"), D("200"), date(2026, 1, 1))
    assert "no market benchmark" in a.source.lower()
    result = blend([("twitch", "USD", a), ("kick", "USD", a)])
    assert (result.low, result.high) == (D("170"), D("360"))
    with pytest.raises(ValueError):
        blend([("twitch", "USD", a), ("kick", "EUR", a)])


def test_config_rejects_niche_and_bad_line() -> None:
    with pytest.raises(ValidationError):
        RateCard.model_validate({"niche": 1})
    with pytest.raises(ValidationError):
        RateCard.model_validate(
            {
                "lines": [
                    {
                        "id": "a",
                        "platform": "twitch",
                        "format": "live",
                        "unit": "flat",
                        "rate": {"low": 1, "high": 2},
                    }
                ]
            }
        )


@pytest.mark.parametrize(
    ("amount", "classification"), [("50", "below"), ("150", "within"), ("250", "above")]
)
def test_offer(amount: str, classification: str) -> None:
    result = check_offer(
        D(amount), D("100"), D("200"), views=D("1000"), ccv=D("10"), hours=D("2")
    )
    assert result.classification == classification
    assert result.cpm == D(amount)
    assert result.ccv_hour == D(amount) / 20


def test_criterion_1_range_provenance() -> None:
    from reach_around.sponsor.formulas import (
        MODIFIER_DEFAULTS,
        apply_modifiers,
        subscriber_fee,
    )
    from reach_around.sponsor.ratecard import Modifier

    base = cpm(metric("1000"), D("30"), D("80"))
    modifiers = [
        Modifier(
            id=name,  # type: ignore[arg-type]
            multiplier={"low": default.low, "high": default.high},  # type: ignore[arg-type]
            source=default.source,  # type: ignore[arg-type]
        )
        for name, default in MODIFIER_DEFAULTS.items()
    ]
    result, lines = apply_modifiers(base, modifiers)
    previous = base
    for modifier, line in zip(modifiers, lines, strict=True):
        assert line.low == previous.low * modifier.multiplier.low
        assert line.high == previous.high * modifier.multiplier.high
        assert modifier.id in line.formula
        assert modifier.source in line.source
        assert MODIFIER_DEFAULTS[modifier.id].reference in line.source
        assert line.inputs[f"{modifier.id}_multiplier_low"].trust == modifier.source
        previous = line
    assert result == lines[-1]
    for line in [
        base,
        result,
        *lines,
        subscriber_fee(metric("1")),
        blend([("a", "USD", base)]),
    ]:
        assert line.formula and line.source


def test_criterion_2_no_niche_key() -> None:
    from reach_around.sponsor.ratecard import Modifier

    with pytest.raises(ValidationError):
        RateCard.model_validate({"niche_premium": 1})
    with pytest.raises(ValidationError):
        Modifier.model_validate(
            {"id": "niche", "multiplier": {"low": 1, "high": 2}, "source": "Invented"}
        )


@pytest.mark.parametrize(
    "platform", ["mastodon", "bluesky", "lemmy", "pixelfed", "blog"]
)
def test_criterion_3_flat_written_and_fediverse(platform: str) -> None:
    from reach_around.sponsor.ratecard import Line

    line = Line(
        id="post",
        platform=platform,
        format="post",
        unit="flat",
        price={"low": 25, "high": 50},  # type: ignore[arg-type]
    )
    result = flat(line.price.low, line.price.high, date(2026, 1, 1))  # type: ignore[union-attr]
    assert (result.low, result.high) == (D(25), D(50))
    assert "no market benchmark" in result.source.lower()
    with pytest.raises(ValidationError):
        Line(
            id="post",
            platform=platform,
            format="post",
            unit="cpm",
            metric={"key": "views", "window": "30d"},  # type: ignore[arg-type]
            rate={"low": 1, "high": 2},  # type: ignore[arg-type]
        )


def test_criterion_4_editable_invented_bundle_discount() -> None:
    from reach_around.sponsor.formulas import DEFAULTS

    card = RateCard.model_validate({"bundle_discount": {"low": "0.20", "high": "0.25"}})
    assert DEFAULTS["bundle_discount"].source == "Invented"
    assert RateCard().bundle_discount.low == DEFAULTS["bundle_discount"].low
    line = flat(D(100), D(200), date(2026, 1, 1))
    result = blend([("a", "USD", line), ("b", "USD", line)], card.bundle_discount)
    assert (result.low, result.high) == (D(150), D(320))
    assert "Invented" in result.source


def test_criterion_5_mixed_currencies_rejected() -> None:
    from reach_around.sponsor.formulas import MixedCurrencyError

    line = flat(D(1), D(2), date(2026, 1, 1))
    with pytest.raises(MixedCurrencyError):
        blend([("a", "USD", line), ("b", "EUR", line)])


@pytest.mark.parametrize("value", ["0", "1", "1000000"])
def test_criterion_6_formula_boundaries(value: str) -> None:
    from reach_around.sponsor.formulas import subscriber_fee

    amount = D(value)
    assert (
        live(metric(value), D(2), D(3), D(4)).low,
        live(metric(value), D(2), D(3), D(4)).high,
    ) == (amount * 6, amount * 8)
    assert (
        cpm(metric(value), D(10), D(20), D(2)).low,
        cpm(metric(value), D(10), D(20), D(2)).high,
    ) == (amount * D("0.02"), amount * D("0.04"))
    result = subscriber_fee(metric(value))
    assert (result.low, result.high) == (amount * D("0.025"), amount * D("0.05"))
    assert (
        flat(amount, amount, date(2026, 1, 1)).low,
        flat(amount, amount, date(2026, 1, 1)).high,
    ) == (amount, amount)


@pytest.mark.parametrize(
    ("amount", "expected"),
    [(D(99), "below"), (D(100), "within"), (D(200), "within"), (D(201), "above")],
)
def test_criterion_7_offer_classification(amount: D, expected: str) -> None:
    assert check_offer(amount, D(100), D(200), views=D(1000)).classification == expected


@pytest.mark.parametrize(
    "formula", ["live_metric", "live_hours", "cpm_metric", "cpm_episodes", "subscriber"]
)
def test_reversed_rates_rejected_even_when_result_is_zero(formula: str) -> None:
    from reach_around.sponsor.formulas import subscriber_fee

    with pytest.raises(ValueError, match="low must not exceed high"):
        if formula == "live_metric":
            live(metric("0"), D(1), D(2), D(1))
        elif formula == "live_hours":
            live(metric("1"), D(0), D(2), D(1))
        elif formula == "cpm_metric":
            cpm(metric("0"), D(2), D(1))
        elif formula == "cpm_episodes":
            cpm(metric("1"), D(2), D(1), D(0))
        else:
            subscriber_fee(metric("0"), D(2), D(1))


def test_benchmark_references_and_creator_rates() -> None:
    from reach_around.sponsor.formulas import DEFAULTS, subscriber_fee

    live_rate = DEFAULTS["live"]
    cpm_rate = DEFAULTS["podcast"]
    assert live(
        metric("1"), D(1), live_rate.low, live_rate.high, reference=live_rate.reference
    ).references == (live_rate.reference,)
    assert cpm(
        metric("1"), cpm_rate.low, cpm_rate.high, reference=cpm_rate.reference
    ).references == (cpm_rate.reference,)
    assert subscriber_fee(metric("1")).references == (
        DEFAULTS["newsletter_subscribers"].reference,
    )
    assert subscriber_fee(metric("1"), D("0.1"), D("0.2")).references == ()
    assert cpm(metric("1"), D(1), D(2)).references == ()
    assert live(metric("1"), D(1), D(1), D(2)).references == ()


def test_duplicate_modifier_ids_rejected() -> None:
    modifier = {
        "id": "usage",
        "multiplier": {"low": 1, "high": 2},
        "source": "Convention",
    }
    with pytest.raises(ValidationError):
        RateCard.model_validate({"modifiers": [modifier, modifier]})
