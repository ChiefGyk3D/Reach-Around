# SPDX-License-Identifier: Apache-2.0
"""Compare an offer with a price range."""

from dataclasses import dataclass
from decimal import Decimal
from typing import Literal


@dataclass(frozen=True)
class OfferCheck:
    classification: Literal["below", "within", "above"]
    cpm: Decimal | None
    ccv_hour: Decimal | None


def check_offer(
    amount: Decimal,
    low: Decimal,
    high: Decimal,
    *,
    views: Decimal | None = None,
    ccv: Decimal | None = None,
    hours: Decimal | None = None,
) -> OfferCheck:
    values = [
        value for value in (amount, low, high, views, ccv, hours) if value is not None
    ]
    if any(not value.is_finite() or value < 0 for value in values) or low > high:
        raise ValueError("invalid offer inputs")
    if (ccv is None) != (hours is None):
        raise ValueError("CCV and hours must be supplied together")
    if views is None and ccv is None:
        raise ValueError("views or CCV and hours are required")
    classification: Literal["below", "within", "above"] = (
        "below" if amount < low else "above" if amount > high else "within"
    )
    return OfferCheck(
        classification,
        amount * 1000 / views if views else None,
        amount / (ccv * hours) if ccv and hours else None,
    )
