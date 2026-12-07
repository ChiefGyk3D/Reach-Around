# SPDX-License-Identifier: Apache-2.0
"""Pricing arithmetic and its provenance, without I/O."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal

from reach_around.sponsor.ratecard import Bounds, Modifier


@dataclass(frozen=True)
class Input:
    value: Decimal
    trust: str
    as_of: date

    def __post_init__(self) -> None:
        if not self.value.is_finite() or self.value < 0 or not self.trust:
            raise ValueError("invalid input")


@dataclass(frozen=True)
class Range:
    low: Decimal
    high: Decimal
    formula: str
    inputs: Mapping[str, Input]
    as_of: date
    source: str
    references: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if (
            not self.low.is_finite()
            or not self.high.is_finite()
            or self.low < 0
            or self.low > self.high
            or not self.formula
            or not self.inputs
            or not self.source
        ):
            raise ValueError("invalid range")

    def rounded(self) -> "Range":
        return Range(
            self.low.quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN),
            self.high.quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN),
            self.formula,
            self.inputs,
            self.as_of,
            self.source,
            self.references,
        )


def _owner(value: Decimal, as_of: date) -> Input:
    return Input(value, "creator-set", as_of)


def _validate_rates(low: Decimal, high: Decimal) -> None:
    if low > high:
        raise ValueError("low must not exceed high")


def live(
    metric: Input, hours: Decimal, low: Decimal, high: Decimal, *, reference: str = ""
) -> Range:
    _validate_rates(low, high)
    inputs = {
        "average_ccv": metric,
        "hours": _owner(hours, metric.as_of),
        "rate_low": _owner(low, metric.as_of),
        "rate_high": _owner(high, metric.as_of),
    }
    return Range(
        metric.value * hours * low,
        metric.value * hours * high,
        "average CCV x hours x rate per CCV-hour",
        inputs,
        metric.as_of,
        "Convention",
        (reference,) if reference else (),
    )


def cpm(
    metric: Input,
    low: Decimal,
    high: Decimal,
    episodes: Decimal = Decimal(1),
    *,
    reference: str = "",
) -> Range:
    _validate_rates(low, high)
    inputs = {
        "views_or_downloads": metric,
        "rate_low": _owner(low, metric.as_of),
        "rate_high": _owner(high, metric.as_of),
        "episodes": _owner(episodes, metric.as_of),
    }
    return Range(
        metric.value / 1000 * low * episodes,
        metric.value / 1000 * high * episodes,
        "views or downloads / 1000 x CPM x episodes",
        inputs,
        metric.as_of,
        "Convention",
        (reference,) if reference else (),
    )


def flat(low: Decimal, high: Decimal, as_of: date) -> Range:
    return Range(
        low,
        high,
        "creator-set flat fee",
        {"price_low": _owner(low, as_of), "price_high": _owner(high, as_of)},
        as_of,
        "Invented: No market benchmark; creator-set",
    )


class MixedCurrencyError(ValueError):
    """A quote cannot mix currencies."""


def blend(
    lines: Sequence[tuple[str, str, Range]], discount: Bounds | None = None
) -> Range:
    if not lines:
        raise ValueError("at least one line is required")
    if len({currency for _, currency, _ in lines}) != 1:
        raise MixedCurrencyError("mixed currencies")
    discount = discount or Bounds(low=Decimal("0.10"), high=Decimal("0.15"))
    if discount.high > 1:
        raise ValueError("discount cannot exceed one")
    as_of = min(line.as_of for _, _, line in lines)
    inputs = {
        f"line_{i}_{key}": value
        for i, (_, _, line) in enumerate(lines)
        for key, value in line.inputs.items()
    }
    inputs.update(
        {
            "discount_low": _owner(discount.low, as_of),
            "discount_high": _owner(discount.high, as_of),
        }
    )
    low = sum((line.low for _, _, line in lines), Decimal(0))
    high = sum((line.high for _, _, line in lines), Decimal(0))
    bundled = len({platform for platform, _, _ in lines}) >= 2
    return Range(
        low * (1 - discount.high) if bundled else low,
        high * (1 - discount.low) if bundled else high,
        "sum of line ranges; bundle discount for two or more platforms",
        inputs,
        as_of,
        "Invented",
        tuple(dict.fromkeys(ref for _, _, line in lines for ref in line.references)),
    )


def apply_modifiers(
    base: Range, modifiers: Sequence[Modifier]
) -> tuple[Range, list[Range]]:
    current = base
    additions = []
    for modifier in modifiers:
        low, high = modifier.multiplier.low, modifier.multiplier.high
        reference = modifier.reference or MODIFIER_DEFAULTS[modifier.id].reference
        inputs = dict(current.inputs)
        inputs.update(
            {
                f"{modifier.id}_multiplier_low": Input(
                    low, modifier.source, base.as_of
                ),
                f"{modifier.id}_multiplier_high": Input(
                    high, modifier.source, base.as_of
                ),
            }
        )
        updated = Range(
            current.low * low,
            current.high * high,
            f"{modifier.id}: previous low x {low}; previous high x {high}",
            inputs,
            base.as_of,
            f"{modifier.source}: {reference}",
            tuple(dict.fromkeys((*current.references, reference))),
        )
        additions.append(updated)
        current = updated
    return current, additions


@dataclass(frozen=True)
class Default:
    low: Decimal
    high: Decimal
    source: str
    reference: str


DEFAULTS: Mapping[str, Default] = {
    "live": Default(
        Decimal("0.80"),
        Decimal("1.50"),
        "Convention",
        "https://www.streamscheme.com/twitch-sponsorship-rate-card/",
    ),
    "live_segment": Default(
        Decimal("0.4"),
        Decimal("0.6"),
        "Convention",
        "weak, inferred from one search summary",
    ),
    "dedicated_video": Default(
        Decimal("30"),
        Decimal("80"),
        "Convention",
        "https://www.trykarat.com/post/how-much-to-charge-for-a-brand-deal",
    ),
    "integrated_video": Default(
        Decimal("20"),
        Decimal("50"),
        "Convention",
        "https://www.trykarat.com/post/how-much-to-charge-for-a-brand-deal",
    ),
    "tiktok_integrated": Default(
        Decimal("15"),
        Decimal("40"),
        "Convention",
        "https://www.trykarat.com/post/how-much-to-charge-for-a-brand-deal",
    ),
    "tiktok_dedicated": Default(
        Decimal("25"),
        Decimal("60"),
        "Convention",
        "https://www.trykarat.com/post/how-much-to-charge-for-a-brand-deal",
    ),
    "reel": Default(
        Decimal("15"),
        Decimal("35"),
        "Convention",
        "https://www.trykarat.com/post/how-much-to-charge-for-a-brand-deal",
    ),
    "instagram_feed": Default(
        Decimal("10"),
        Decimal("30"),
        "Convention",
        "https://www.trykarat.com/post/how-much-to-charge-for-a-brand-deal",
    ),
    "instagram_story": Default(
        Decimal("5"),
        Decimal("15"),
        "Convention",
        "https://www.trykarat.com/post/how-much-to-charge-for-a-brand-deal",
    ),
    "podcast": Default(
        Decimal("25"),
        Decimal("40"),
        "Convention",
        "https://www.acast.com/en/news-and-insights/how-much-does-podcast-advertising-cost",
    ),
    "newsletter": Default(
        Decimal("10"),
        Decimal("30"),
        "Convention",
        "https://www.beehiiv.com/blog/newsletter-cpm",
    ),
    "newsletter_subscribers": Default(
        Decimal("0.025"),
        Decimal("0.05"),
        "Convention",
        "https://www.paved.com/blog/newsletter-sponsorship-rates/",
    ),
    "bundle_discount": Default(
        Decimal("0.10"), Decimal("0.15"), "Invented", "creator-editable"
    ),
}


def subscriber_fee(
    subscribers: Input,
    low: Decimal | None = None,
    high: Decimal | None = None,
    *,
    reference: str = "",
) -> Range:
    default = DEFAULTS["newsletter_subscribers"]
    if low is None and high is None:
        reference = reference or default.reference
    low = default.low if low is None else low
    high = default.high if high is None else high
    _validate_rates(low, high)
    inputs = {
        "subscribers": subscribers,
        "rate_low": _owner(low, subscribers.as_of),
        "rate_high": _owner(high, subscribers.as_of),
    }
    return Range(
        subscribers.value * low,
        subscribers.value * high,
        "subscribers x rate",
        inputs,
        subscribers.as_of,
        "Convention",
        (reference,) if reference else (),
    )


MODIFIER_DEFAULTS: Mapping[str, Default] = {
    "usage": Default(
        Decimal("1.20"),
        Decimal("1.50"),
        "Convention",
        "https://www.trykarat.com/post/how-much-to-charge-for-a-brand-deal",
    ),
    "clip_rights": Default(
        Decimal("1.30"),
        Decimal("1.80"),
        "Convention",
        "weak, inferred from one search summary",
    ),
    "whitelisting": Default(
        Decimal("1.30"),
        Decimal("1.50"),
        "Convention",
        "https://later.com/blog/influencer-pricing-benchmarks-the-complete-2026-guide/",
    ),
    "exclusivity": Default(
        Decimal("1.20"),
        Decimal("1.50"),
        "Convention",
        "https://www.trykarat.com/post/how-much-to-charge-for-a-brand-deal",
    ),
    "agency": Default(
        Decimal("1.10"),
        Decimal("1.20"),
        "Convention",
        "https://later.com/blog/influencer-pricing-benchmarks-the-complete-2026-guide/",
    ),
    "rush": Default(Decimal("1.25"), Decimal("1.50"), "Invented", "no source found"),
    "story": Default(
        Decimal("0.5"),
        Decimal("0.5"),
        "Convention",
        "https://later.com/blog/influencer-pricing-benchmarks-the-complete-2026-guide/",
    ),
}
