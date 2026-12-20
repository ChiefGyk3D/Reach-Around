# SPDX-License-Identifier: Apache-2.0
"""Private negotiation estimates for one placement per configured rate card line.

Each platform supplies a dated snapshot. Views are the expected impressions
(or deliveries/downloads) for one CPM placement. Live lines use average CCV
and configured default hours. Followers describe reach only. Engagement is a
fraction in [0, 1]. Set engagement_weight to zero or audience_multiplier to
one to disable the corresponding adjustment. The audience label describes
the segment the owner chose that multiplier for.

The owner dates prices and policy separately from the platform observations.
The card's modifier catalog is optional and no rights or extras are selected
by a draft. Apply the booking minimum per line and protect the combined
minimum after any bundle discount. Round each line before summing.
Only metered lines use engagement and audience adjustments.
"""

import json
from dataclasses import asdict, dataclass, field, replace
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Annotated, Self

from pydantic import BeforeValidator, Field, StringConstraints, model_validator

from reach_around.config.kit import _iso_date
from reach_around.sponsor.formulas import (
    Input,
    MixedCurrencyError,
    Range,
    blend,
    cpm,
    flat,
    live,
)
from reach_around.sponsor.ratecard import Line, Model, Number, RateCard

Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class PlatformInputs(Model):
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    followers: Number = Field(multiple_of=1)
    views: Number
    average_ccv: Number | None = None
    engagement_rate: Number = Field(le=1)
    engagement_weight: Number
    audience: Label
    audience_multiplier: Number = Field(gt=0)
    trust: Label
    as_of: Annotated[date, BeforeValidator(_iso_date)]
    reference: Label


class RateCardV2(RateCard):
    as_of: Annotated[date, BeforeValidator(_iso_date)]
    platforms: dict[Label, PlatformInputs]
    anchor_multiplier: Decimal = Field(ge=1, allow_inf_nan=False)

    @model_validator(mode="after")
    def check_platforms(self) -> Self:
        if not self.lines or any(
            line.platform not in self.platforms for line in self.lines
        ):
            raise ValueError("each deliverable needs a configured platform")
        return self


@dataclass(frozen=True)
class DraftLine:
    id: str
    platform: str
    format: str
    audience: str
    amount: Range


@dataclass(frozen=True)
class NegotiationSheet:
    notice: str = field(
        init=False,
        default=(
            "Non-binding estimate for negotiation only. "
            "This estimate makes no quote commitment or performance promise."
        ),
    )
    currency: str
    lines: tuple[DraftLine, ...]
    target: Range
    negotiation: Range

    @property
    def walk_away_floor(self) -> Decimal:
        return self.negotiation.low

    @property
    def anchor_high(self) -> Decimal:
        return self.negotiation.high

    def render_json(self) -> str:
        data = asdict(self)
        data.update(walk_away_floor=self.walk_away_floor, anchor_high=self.anchor_high)
        return json.dumps(data, default=str, indent=2)


def _price(card: RateCardV2, line: Line) -> DraftLine:
    platform = card.platforms[line.platform]
    if platform.currency != card.currency:
        raise MixedCurrencyError("mixed currencies")

    def observed(value: Decimal) -> Input:
        return Input(value, platform.trust, platform.as_of)

    def policy(value: Decimal) -> Input:
        return Input(value, "creator-set", card.as_of)

    if line.price is not None:
        base = flat(line.price.low, line.price.high, card.as_of)
        basis = "creator-set flat fee (no market benchmark)"
        inputs = dict(base.inputs)
        low, high = base.low, base.high
    else:
        if line.rate is None or line.metric is None:
            raise ValueError("metered lines require a rate and metric")
        if line.hours is not None:
            if platform.average_ccv is None:
                raise ValueError("live placements require average CCV")
            base = live(
                observed(platform.average_ccv),
                line.hours.default,
                line.rate.low,
                line.rate.high,
            )
        else:
            base = cpm(observed(platform.views), line.rate.low, line.rate.high)
        basis = f"{base.formula} ({line.metric.key}, {line.metric.window})"

        inputs = {
            key: item
            if key in {"average_ccv", "views_or_downloads"}
            else policy(item.value)
            for key, item in base.inputs.items()
        }
        inputs.update(
            followers=observed(platform.followers),
            views=observed(platform.views),
            engagement_rate=observed(platform.engagement_rate),
            engagement_weight=policy(platform.engagement_weight),
            audience_multiplier=policy(platform.audience_multiplier),
        )
        factor = (
            1 + platform.engagement_rate * platform.engagement_weight
        ) * platform.audience_multiplier
        low, high = base.low * factor, base.high * factor
        basis = (
            f"({basis}) x (1 + engagement_rate x engagement_weight) "
            "x audience_multiplier"
        )

    inputs["min_booking"] = policy(card.min_booking)
    amount = Range(
        max(card.min_booking, low),
        max(card.min_booking, high),
        f"max(min_booking, {basis})",
        inputs,
        min(platform.as_of, card.as_of),
        "Invented",
        (platform.reference, "Owner rate card and weighting policy"),
    )
    return DraftLine(
        line.id, line.platform, line.format, platform.audience, amount.rounded()
    )


def calculate(card: RateCardV2) -> NegotiationSheet:
    """Combine monetary amounts only, retaining each observation's original date."""
    lines = tuple(_price(card, line) for line in card.lines)
    package = blend(
        [(line.platform, card.currency, line.amount) for line in lines],
        card.bundle_discount,
    )
    inputs = dict(package.inputs)
    for index, line in enumerate(lines):
        amount = line.amount
        inputs[f"line_{index}_low"] = Input(amount.low, amount.source, amount.as_of)
        inputs[f"line_{index}_high"] = Input(amount.high, amount.source, amount.as_of)
    for key in ("discount_low", "discount_high"):
        inputs[key] = replace(inputs[key], as_of=card.as_of)
    minimum = card.min_booking.quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN)
    floor = minimum * len(lines)
    inputs["booking_floor"] = Input(floor, "creator-set", card.as_of)
    formula = "sum of line amounts"
    if len({line.platform for line in lines}) > 1:
        formula += " x (1 - discount_high for low, 1 - discount_low for high)"
    target = replace(
        package,
        low=max(floor, package.low),
        high=max(floor, package.high),
        inputs=inputs,
        formula=f"max(sum of line minimums, {formula})",
    )
    negotiation = replace(
        target,
        low=floor,
        high=target.high * card.anchor_multiplier,
        formula="sum of line minimums to target high x anchor_multiplier",
        inputs={
            **inputs,
            "target_high": Input(target.high, target.source, target.as_of),
            "anchor_multiplier": Input(
                card.anchor_multiplier, "creator-set", card.as_of
            ),
        },
    )
    return NegotiationSheet(
        card.currency, lines, target.rounded(), negotiation.rounded()
    )
