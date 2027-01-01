# SPDX-License-Identifier: Apache-2.0
"""Strict owner-side rate card configuration."""

from decimal import Decimal
from typing import Annotated, Literal

from pydantic import ConfigDict, Field, StrictInt, model_validator

from reach_around.config.sanitized import SanitizedModel

Number = Annotated[Decimal, Field(ge=0, allow_inf_nan=False)]
MAX_RATE_AMOUNT = Decimal("1000000000000")


class Model(SanitizedModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class Bounds(Model):
    low: Number
    high: Number

    @model_validator(mode="after")
    def ordered(self) -> "Bounds":
        if self.low > self.high:
            raise ValueError("low must not exceed high")
        if self.high > MAX_RATE_AMOUNT:
            raise ValueError("amount exceeds allowed maximum")
        return self


class Metric(Model):
    key: str = Field(min_length=1)
    window: str = Field(min_length=1)


class Hours(Model):
    default: Number
    max: Number

    @model_validator(mode="after")
    def ordered(self) -> "Hours":
        if self.default > self.max:
            raise ValueError("default hours must not exceed maximum")
        if self.max > MAX_RATE_AMOUNT:
            raise ValueError("hours exceed allowed maximum")
        return self


class Line(Model):
    id: str = Field(min_length=1)
    platform: str = Field(min_length=1)
    format: str = Field(min_length=1)
    unit: Literal["ccv_hour", "cpm", "flat"]
    metric: Metric | None = None
    rate: Bounds | None = None
    price: Bounds | None = None
    hours: Hours | None = None

    @model_validator(mode="after")
    def fields_match_unit(self) -> "Line":
        if (
            self.platform.lower()
            in {"mastodon", "bluesky", "lemmy", "pixelfed", "fediverse", "blog"}
            and self.unit != "flat"
        ):
            raise ValueError("written and fediverse lines require a flat price")
        if self.unit == "flat":
            valid = (
                self.price is not None
                and self.rate is None
                and self.hours is None
                and self.metric is None
            )
        elif self.unit == "cpm":
            valid = (
                self.metric is not None
                and self.rate is not None
                and self.price is None
                and self.hours is None
            )
        else:
            valid = (
                self.metric is not None
                and self.rate is not None
                and self.price is None
                and self.hours is not None
            )
        if not valid:
            raise ValueError("fields do not match unit")
        return self


class Modifier(Model):
    id: Literal[
        "usage", "clip_rights", "whitelisting", "exclusivity", "agency", "rush", "story"
    ]
    multiplier: Bounds
    source: Literal["Convention", "Invented"]
    reference: str | None = Field(default=None, min_length=1)


MAX_VALID_DAYS = 3650
MAX_TABLE_AGE_DAYS = 3650


class RateCard(Model):
    currency: str = Field(default="USD", pattern=r"^[A-Z]{3}$")
    valid_days: Annotated[StrictInt, Field(ge=1, le=MAX_VALID_DAYS)] = 30
    max_table_age_days: Annotated[StrictInt, Field(ge=1, le=MAX_TABLE_AGE_DAYS)] = 45
    min_booking: Number = Decimal("100")
    lines: list[Line] = Field(default_factory=list)
    modifiers: list[Modifier] = Field(default_factory=list)
    bundle_discount: Bounds = Field(
        default_factory=lambda: Bounds(low=Decimal("0.10"), high=Decimal("0.15"))
    )

    @model_validator(mode="after")
    def validate_card(self) -> "RateCard":
        if self.min_booking > MAX_RATE_AMOUNT:
            raise ValueError("min_booking exceeds allowed maximum")
        if self.bundle_discount.high > 1:
            raise ValueError("bundle discount cannot exceed one")
        if len({line.id for line in self.lines}) != len(self.lines):
            raise ValueError("line ids must be unique")
        if len({modifier.id for modifier in self.modifiers}) != len(self.modifiers):
            raise ValueError("modifier ids must be unique")
        return self
