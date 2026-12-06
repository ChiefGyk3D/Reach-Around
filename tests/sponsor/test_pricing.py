# SPDX-License-Identifier: Apache-2.0
from datetime import date
from decimal import Decimal as D

import pytest
from pydantic import ValidationError

from reach_around.sponsor.formulas import Input, blend, cpm, flat, live
from reach_around.sponsor.offer import check_offer
from reach_around.sponsor.ratecard import RateCard


def metric(value):
    return Input(D(value), "typed", date(2026, 1, 1))


@pytest.mark.parametrize("value", ["0", "1", "1000000"])
def test_formulas(value):
    live_result = live(metric(value), D("2"), D("0.8"), D("1.5"))
    cpm_result = cpm(metric(value), D("30"), D("80"))
    assert live_result.low == D(value) * D("1.6")
    assert cpm_result.high == D(value) * D("0.08")
    for result in (live_result, cpm_result, flat(D("40"), D("120"), date(2026, 1, 1))):
        assert result.formula and result.source and result.inputs and result.as_of


def test_flat_label_and_bundle():
    a = flat(D("100"), D("200"), date(2026, 1, 1))
    assert "no market benchmark" in a.source.lower()
    result = blend([("twitch", "USD", a), ("kick", "USD", a)])
    assert (result.low, result.high) == (D("170"), D("360"))
    with pytest.raises(ValueError):
        blend([("twitch", "USD", a), ("kick", "EUR", a)])


def test_config_rejects_niche_and_bad_line():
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
def test_offer(amount, classification):
    result = check_offer(
        D(amount), D("100"), D("200"), views=D("1000"), ccv=D("10"), hours=D("2")
    )
    assert result.classification == classification
    assert result.cpm == D(amount)
    assert result.ccv_hour == D(amount) / 20
