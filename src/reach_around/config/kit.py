# SPDX-License-Identifier: Apache-2.0
"""The optional ``kit:`` section: media kit content and its display policy.

Only data and rules live here. No page, route or Worker code reads this module
yet; the kit builder (a later task) asks ``public_projection`` and
``gated_projection`` what it may render, so the rule about what is public sits in
one table, ``DISPLAY_POLICY``, and not in a template.

Display policy. Each field is ``public`` (any visitor), ``gated`` (a visitor who
passed the gate) or ``private`` (configuration only, never rendered). The public
half shows the header and the headline numbers and nothing else.

Numbers. A *manual* number is typed in the config and must carry an ``as_of``
date. A *counts* number is read at build time from the numbers file
(``reach_around.config.numbers``) and carries that file's date. A number older
than ``STALE_DAYS`` days is reported by ``kit_warnings``; it never fails the
build.

Unlock link. ``unlock_link: true`` is refused until the emailed link exists
(it is a v1.1 feature); the build never reads the switch.

Unified total. ``unified_total`` adds up the headline metrics that have a value
and are not marked ``in_total: false``. A metric with no value (a manual metric
left empty, or a counts metric the numbers file does not hold) is ignored and
counted in ``ignored``. With nothing to add the total is ``None``, never 0.
Community platforms (Discord, Matrix) are members of a room, not followers, so
they are never added (``COMMUNITY_PLATFORMS``); the kit prints them on their
own line (#627).

Measures. The renderer reads ``measures`` only (``reach_around.config.measures``):
``metrics``, ``analytics`` and ``engagement`` are compiled into them once, in the
projection, so the old fields are never read by a page. ``sections`` says which
platforms get a card and which registry keys the card shows (#628).
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    ConfigDict,
    Field,
    PrivateAttr,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
    ValidationInfo,
    field_validator,
    model_validator,
)

from reach_around.config.blocks import KIT_PLATFORM_SLUGS, MAX_COUNT
from reach_around.config.channels import ChannelEntry
from reach_around.config.channels import entries_problem as channels_problem
from reach_around.config.fediverse import FediverseEntry, entries_problem
from reach_around.config.imported_history import ImportedHistory
from reach_around.config.measures import (
    REGISTRY,
    Measure,
    compile_measures,
    default_keys,
    visible,
)
from reach_around.config.numbers import STALE_DAYS as STALE_DAYS
from reach_around.config.numbers import Numbers
from reach_around.config.sanitized import SanitizedModel
from reach_around.config.youtube_public import YoutubePublic
from reach_around.site.theme import check_image_path
from reach_around.sponsor.ratecard import RateCard

# A Turnstile site key is public by design (it ships in the page). Plain
# characters only, so it can sit in an attribute with no escaping surprises.
_SITE_KEY = re.compile(r"[0-9A-Za-z_-]{1,64}")

MAX_PERIOD_DAYS = 366
MAX_ENGAGEMENT_COUNT = 10**12

Visibility = Literal["public", "gated", "private"]


@dataclass(frozen=True)
class FieldPolicy:
    visibility: Visibility
    owner_report_only: bool = False


# The richer policy table records provenance requirements as well as audience.
# DISPLAY_POLICY remains the visibility-only view used by existing callers.
KIT_FIELD_POLICY: Mapping[str, FieldPolicy] = {
    "title": FieldPolicy("public"),
    "about": FieldPolicy("public"),
    "contact": FieldPolicy("public"),
    # The "Consulting instead?" link (#686): one https URL printed on both kit
    # pages beside the contact block. Public, since the line is on the public page.
    "consulting_url": FieldPolicy("public"),
    "tags": FieldPolicy("public"),
    # The copy-link control (#432): the switch and the address are configuration.
    # Neither is a kit content field and neither enters a projection; the address
    # (the public kit page's own) is printed only by the page's dedicated control.
    "copy_link": FieldPolicy("private"),
    "public_url": FieldPolicy("private"),
    "photo": FieldPolicy("public"),
    "metrics": FieldPolicy("public"),
    "analytics": FieldPolicy("public"),
    "recent_posts": FieldPolicy("public"),
    "unified_total": FieldPolicy("public"),
    "turnstile_site_key": FieldPolicy("public"),
    "public_pdf": FieldPolicy("public"),
    "audience_summary": FieldPolicy("public"),
    # The YouTube tab (#1258): a switch only. The numbers are the collected Data
    # API public statistics, never typed here, and print on the gated page and
    # the owner PDF (owner decision 2026-12-16). YouTube Analytics data is not
    # an input of this field at all (decision 2026-11-19).
    "youtube_stats": FieldPolicy("gated"),
    # Platform sections (#628): which platforms get a card, in what order, with
    # which registry keys. Only presentation; the numbers in a card come from the
    # measures, each of which carries its own visibility (never wider than the
    # field it was compiled from).
    "sections": FieldPolicy("public"),
    # The live block (#629): hand-kept figures for Twitch and Kick. Each compiles
    # to a measure that is never wider than this level.
    "live": FieldPolicy("public"),
    # The fediverse block (#630): public counts typed from a public profile, each
    # with its re-check link. Public by nature (spec 14.2, decision 6).
    "fediverse": FieldPolicy("public"),
    # The channel block (#633): PeerTube, Lemmy, podcast, newsletter and blog
    # figures typed by the owner. Public, each with its source named.
    "channels": FieldPolicy("public"),
    # The computed measure list the renderer reads. Not a config field.
    "measures": FieldPolicy("public"),
    "partners": FieldPolicy("gated"),
    "case_studies": FieldPolicy("gated"),
    "services": FieldPolicy("gated"),
    "rates": FieldPolicy("gated"),
    "engagement": FieldPolicy("gated", owner_report_only=True),
    "testimonials": FieldPolicy("gated"),
    "demographics": FieldPolicy("gated"),
    "inquiry": FieldPolicy("gated"),
    "disclosure": FieldPolicy("gated"),
    # The block "Before Reach Around" (#377): gated unless the owner sets
    # ``imported_history_public`` (see ``imported_level``). The path itself is
    # only the name of a file and never printed; the switch is configuration.
    "imported_history": FieldPolicy("gated"),
    "imported_history_public": FieldPolicy("private"),
    "unlock_link": FieldPolicy("private"),
    "rate_card": FieldPolicy("private"),
}

# Every KitConfig field, plus the computed ``unified_total``, has exactly one
# entry. A field with no entry is a bug (``policy_gaps`` and a test catch it),
# and ``visibility`` raises for it instead of guessing.
DISPLAY_POLICY: Mapping[str, Visibility] = {
    name: rule.visibility for name, rule in KIT_FIELD_POLICY.items()
}

# Fields that are never printed in the private PDF although their level is not
# ``private``. The Turnstile key belongs to the gate form, which the PDF does not
# have. The PDF build searches its text for every string value of a field here or
# marked ``private`` and fails if one is found (``reach_around.kit.pdf``).
PDF_EXCLUDED: frozenset[str] = frozenset({"turnstile_site_key"})


class _Model(SanitizedModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


def _plain(value: str) -> str:
    if value != value.strip():
        raise ValueError("must not start or end with whitespace")
    for ch in value:
        category = unicodedata.category(ch)
        if category[0] == "C" or (category[0] == "Z" and ch != " "):
            raise ValueError("must be plain text without control or hidden characters")
    if "<" in value or ">" in value:
        raise ValueError("html is not allowed: remove the < and > characters")
    return value


Text30 = Annotated[
    StrictStr, Field(min_length=1, max_length=30), AfterValidator(_plain)
]
Text60 = Annotated[
    StrictStr, Field(min_length=1, max_length=60), AfterValidator(_plain)
]
Text80 = Annotated[
    StrictStr, Field(min_length=1, max_length=80), AfterValidator(_plain)
]
Text100 = Annotated[
    StrictStr, Field(min_length=1, max_length=100), AfterValidator(_plain)
]
Text120 = Annotated[
    StrictStr, Field(min_length=1, max_length=120), AfterValidator(_plain)
]
Text200 = Annotated[
    StrictStr, Field(min_length=1, max_length=200), AfterValidator(_plain)
]
Text300 = Annotated[
    StrictStr, Field(min_length=1, max_length=300), AfterValidator(_plain)
]
Text500 = Annotated[
    StrictStr, Field(min_length=1, max_length=500), AfterValidator(_plain)
]
Text1000 = Annotated[
    StrictStr, Field(min_length=1, max_length=1000), AfterValidator(_plain)
]


def _https(value: str) -> str:
    from reach_around.config.models import check_https_url

    return check_https_url(value)


def _pdf_image(value: str) -> str:
    value = check_image_path(value)
    if not value.lower().endswith((".png", ".jpg", ".jpeg")):
        raise ValueError("must be a PNG or JPEG image so it can be included in PDFs")
    return value


def _iso_date(value: object) -> object:
    """A date or a quoted ``YYYY-MM-DD`` string. No datetimes, no timestamps."""
    if value is None or type(value) is date:
        return value
    if (
        isinstance(value, str)
        and value.isascii()
        and len(value) == 10
        and value[4] == "-"
        and value[7] == "-"
        and (value[:4] + value[5:7] + value[8:]).isdigit()
    ):
        return value
    raise ValueError("must be a date written YYYY-MM-DD")


class Partner(_Model):
    name: Text80
    note: Text200 | None = None
    url: Annotated[str, Field(max_length=2048)] | None = None
    logo: str | None = None

    @field_validator("url")
    @classmethod
    def _url_is_https(cls, value: str | None) -> str | None:
        return None if value is None else _https(value)

    @field_validator("logo")
    @classmethod
    def _logo_is_local(cls, value: str | None) -> str | None:
        return None if value is None else _pdf_image(value)


class CaseStudy(_Model):
    """Owner-entered aggregate results for a group of posts."""

    thumbnails: list[str] = Field(min_length=1, max_length=12)
    views: Annotated[StrictInt, Field(ge=0, le=MAX_ENGAGEMENT_COUNT)]
    likes: Annotated[StrictInt, Field(ge=0, le=MAX_ENGAGEMENT_COUNT)]
    comments: Annotated[StrictInt, Field(ge=0, le=MAX_ENGAGEMENT_COUNT)]
    period_start: date
    period_end: date

    @field_validator("thumbnails")
    @classmethod
    def _thumbnails_are_local_images(cls, value: list[str]) -> list[str]:
        return [_pdf_image(path) for path in value]

    @field_validator("period_start", "period_end", mode="before")
    @classmethod
    def _period_is_a_date(cls, value: object) -> object:
        return _iso_date(value)

    @model_validator(mode="after")
    def _period_is_ordered(self) -> CaseStudy:
        if self.period_end < self.period_start:
            raise ValueError("period_end must not be before period_start")
        return self


MAX_KIT_PDF_IMAGES = 51


class Testimonial(_Model):
    """One partner quote. The owner supplies the text and is responsible for
    having permission to quote it; nothing here checks that."""

    quote: Text300
    name: Text80
    brand: Text80 | None = None


class Rate(_Model):
    """One rates-card line. ``price_text`` is text, so ``Ask me!`` is fine."""

    item: Text80
    price_text: Text80


class ServicePackage(_Model):
    """One named package: a title, what is included, and a price as text.

    ``price_text`` is free text (``Ask me!`` is fine); nothing is computed from
    it. Both the list and the price are optional.
    """

    title: Text80
    included: list[Text120] = Field(default_factory=list, max_length=12)
    price_text: Text80 | None = None


Percentage = Annotated[StrictInt, Field(ge=0, le=100)]


def _collected_context(info: ValidationInfo) -> bool:
    """True only when the build itself validates a collected entry
    (``reach_around.counts.kit_collected``): a config file cannot pass a context."""
    context = info.context
    return isinstance(context, dict) and context.get("collected") is True


class GenderSplit(_Model):
    male: Percentage
    female: Percentage

    @model_validator(mode="after")
    def _totals_one_hundred(self) -> GenderSplit:
        if self.male + self.female != 100:
            raise ValueError("male and female gender percentages must total 100")
        return self


class AgeSplit(_Model):
    range: Text30
    all: Percentage
    # Typed rows give all three columns. A row built from collected figures
    # (#1257) has only ``all``: the collector has no age split by gender, and
    # the other two are left out, never worked out.
    male: Percentage | None = None
    female: Percentage | None = None

    @model_validator(mode="after")
    def _typed_rows_have_every_column(self, info: ValidationInfo) -> AgeSplit:
        if _collected_context(info):
            return self
        if self.male is None or self.female is None:
            raise ValueError("every age row needs all, male and female percentages")
        return self


class PlaceShare(_Model):
    name: Text80
    percentage: Percentage


class Demographic(_Model):
    platform: str
    as_of: date
    # Typed entries need gender, ages and countries. An entry built from
    # collected figures (#1257, ``collected_demographic``) holds only the groups
    # the collector has, so these three may be empty there.
    gender: GenderSplit | None = None
    ages: list[AgeSplit] = Field(default_factory=list, max_length=12)
    countries: list[PlaceShare] = Field(default_factory=list, max_length=10)
    cities: list[PlaceShare] = Field(default_factory=list, max_length=10)
    _collected: bool = PrivateAttr(default=False)

    @property
    def collected(self) -> bool:
        return self._collected

    @field_validator("platform")
    @classmethod
    def _known_platform(cls, value: str) -> str:
        if value == "youtube":
            raise ValueError(
                "YouTube Analytics demographics stay in the internal dashboard "
                "and are refused in the media kit"
            )
        if value not in KIT_PLATFORM_SLUGS:
            raise ValueError(
                "platform must be a platform name from the platforms block"
            )
        return value

    @field_validator("as_of", mode="before")
    @classmethod
    def _as_of_is_a_date(cls, value: object) -> object:
        return _iso_date(value)

    @model_validator(mode="after")
    def _chart_rules(self, info: ValidationInfo) -> Demographic:
        if _collected_context(info):
            return self
        if self.gender is None or not self.ages or not self.countries:
            raise ValueError("a demographics entry needs gender, ages and countries")
        for field in ("all", "male", "female"):
            if sum(getattr(row, field) for row in self.ages) != 100:
                raise ValueError(f"{field.title()} age percentages must total 100")
        if self.platform == "threads" and self.cities:
            raise ValueError("Threads demographics must not include cities")
        return self


# A plain address in the shape the Worker's form grammar accepts for visitors:
# ASCII, one @, dot-separated atoms, a dotted domain. Plain characters only, so
# it prints and sits in an attribute with no escaping surprises and can never
# carry a header break.
_OWNER_EMAIL = re.compile(
    r"[A-Za-z0-9_+-]+(?:\.[A-Za-z0-9_+-]+)*"
    r"@(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63}"
)
_FINGERPRINT_LENGTHS = (
    40,
    64,
)  # OpenPGP v4 (SHA-1) and v6 (SHA-256) fingerprints, in hex digits


class Inquiry(_Model):
    """The business inquiry form on the gated page and the owner details beside it.

    The address and the key fingerprint are the owner's own, taken from here and never
    hard-coded. The form posts to the Worker (``/k/inquiry``); where the message goes is
    the Worker's alert channels, not this block.
    """

    email: StrictStr
    pgp_fingerprint: StrictStr | None = None

    @field_validator("email")
    @classmethod
    def _email_is_plain(cls, value: str) -> str:
        if len(value) > 254 or not _OWNER_EMAIL.fullmatch(value):
            raise ValueError(
                "inquiry.email must be one plain address such as name@example.com "
                "(ASCII, no spaces, at most 254 characters)"
            )
        return value

    @field_validator("pgp_fingerprint")
    @classmethod
    def _fingerprint_is_hex(cls, value: str | None) -> str | None:
        if value is None:
            return None
        digits = value.replace(" ", "")
        if len(digits) not in _FINGERPRINT_LENGTHS or not re.fullmatch(
            r"[0-9A-Fa-f]+", digits
        ):
            raise ValueError(
                "inquiry.pgp_fingerprint must be 40 or 64 hexadecimal digits "
                "(spaces between groups are fine)"
            )
        digits = digits.upper()
        return " ".join(digits[i : i + 4] for i in range(0, len(digits), 4))


_ESTIMATE_OK = re.compile(r"[A-Za-z ,;'()-]+(?:\.(?![A-Za-z])[A-Za-z ,;'()-]*)*\.?")
_YEAR = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")


def _estimate_text(value: str) -> str:
    """The method line of an estimate: words and basic punctuation, a year at
    most. No digit run that could be a small count, no URL, no handle, no dash
    beyond a hyphen. The error never echoes the text."""
    if _ESTIMATE_OK.fullmatch(_YEAR.sub("", value).replace("  ", " ")) is None:
        raise ValueError(
            "an estimate line holds only words, spaces, basic punctuation and a year"
        )
    return value


class PlatformMetric(_Model):
    """One headline number for one platform.

    ``source: manual`` takes ``value`` and a required ``as_of`` from the config.
    ``source: counts`` takes both from the numbers file at build time, so the
    config must not carry them.
    """

    platform: str
    label: Text60
    source: Literal["manual", "counts"] = "manual"
    value: Annotated[StrictInt, Field(ge=0, le=MAX_COUNT)] | None = None
    as_of: date | None = None
    in_total: StrictBool = True
    # Optional and off by default: how the owner worked the number out. Setting
    # it prints the label "Estimate" with this text as the method (#626).
    estimate: Annotated[Text120, AfterValidator(_estimate_text)] | None = None

    @field_validator("platform")
    @classmethod
    def _known_platform(cls, value: str) -> str:
        if value not in KIT_PLATFORM_SLUGS:
            raise ValueError(
                "platform must be a platform name from the platforms block"
            )
        return value

    @field_validator("as_of", mode="before")
    @classmethod
    def _as_of_is_a_date(cls, value: object) -> object:
        return _iso_date(value)

    @model_validator(mode="after")
    def _source_rules(self) -> PlatformMetric:
        if self.source == "manual" and self.as_of is None:
            raise ValueError("a typed number needs an as_of date")
        if self.estimate is not None and self.source != "manual":
            raise ValueError("an estimate is typed by the owner: use source: manual")
        if self.source == "counts" and (
            self.value is not None or self.as_of is not None
        ):
            raise ValueError(
                "a number read from the counts file takes no value or as_of here"
            )
        return self


class AnalyticsStat(_Model):
    """One extensible count tile beside the required follower tile.

    A stat built from a collected figure (#1257) also carries its own UTC day
    (``as_of``) and a private flag the config can never set: it makes the tile
    gated and API-labeled (see ``reach_around.counts.kit_collected``).
    """

    label: Text60
    value: Annotated[StrictInt, Field(ge=0, le=MAX_ENGAGEMENT_COUNT)]
    as_of: date | None = None
    _collected: bool = PrivateAttr(default=False)

    @property
    def collected(self) -> bool:
        return self._collected

    @field_validator("as_of", mode="before")
    @classmethod
    def _as_of_is_a_date(cls, value: object) -> object:
        return _iso_date(value)


class PlatformAnalytics(_Model):
    """One explicitly sourced public analytics row for an allowed platform."""

    platform: Literal["instagram", "tiktok", "threads", "twitch"]
    synced_with: Text80
    as_of: date
    followers: Annotated[StrictInt, Field(ge=0, le=MAX_ENGAGEMENT_COUNT)]
    # Typed, or ``None`` when the build leaves it out (computed from the stored
    # follower history when it can be, #1257).
    followers_30_day_percent: Annotated[float, Field(ge=-100, le=1_000_000)] | None = (
        None
    )
    stats: list[AnalyticsStat] = Field(default_factory=list, max_length=20)
    # Set by the build (never from the config) when the change was computed from
    # stored follower history (#1257): such a change is gated.
    _change_collected: bool = PrivateAttr(default=False)

    @property
    def change_collected(self) -> bool:
        return self._change_collected

    @field_validator("as_of", mode="before")
    @classmethod
    def _as_of_is_a_date(cls, value: object) -> object:
        return _iso_date(value)

    @model_validator(mode="after")
    def _stats_are_unique(self) -> PlatformAnalytics:
        labels: set[str] = set()
        for stat in self.stats:
            key = unicodedata.normalize("NFKC", stat.label).casefold()
            if key in labels:
                raise ValueError(f"the stat {stat.label!r} is listed more than once")
            labels.add(key)
        return self


class EngagementRow(_Model):
    """Owner-kept inputs for one platform and one UTC period.

    The kit works out average views per post and the engagement rate from these
    (see ``reach_around.config.engagement``). A row with no figures is a platform
    with no source: it prints ``not available``. ``counts`` says what the
    platform counts as an interaction, because definitions differ.
    """

    platform: str
    period_start: date | None = None
    period_end: date | None = None
    as_of: date | None = None
    views: Annotated[StrictInt, Field(ge=0, le=MAX_ENGAGEMENT_COUNT)] | None = None
    posts: Annotated[StrictInt, Field(ge=1, le=1_000_000)] | None = None
    interactions: Annotated[StrictInt, Field(ge=0, le=MAX_ENGAGEMENT_COUNT)] | None = (
        None
    )
    counts: Text120 | None = None
    owner_supplied: StrictBool = False

    @field_validator("platform")
    @classmethod
    def _known_platform(cls, value: str) -> str:
        if value not in KIT_PLATFORM_SLUGS:
            raise ValueError(
                "platform must be a platform name from the platforms block"
            )
        return value

    @field_validator("period_start", "period_end", "as_of", mode="before")
    @classmethod
    def _is_a_date(cls, value: object) -> object:
        return _iso_date(value)

    @model_validator(mode="after")
    def _period_rules(self) -> EngagementRow:
        figures = (self.views, self.posts, self.interactions)
        if all(v is None for v in figures):
            return self
        if self.period_start is None or self.period_end is None or self.as_of is None:
            raise ValueError(
                "figures need a period (period_start and period_end, UTC days) "
                "and an as_of date"
            )
        if self.period_end < self.period_start:
            raise ValueError("period_end must not be before period_start")
        if (self.period_end - self.period_start).days + 1 > MAX_PERIOD_DAYS:
            raise ValueError(f"the period may be at most {MAX_PERIOD_DAYS} days")
        if self.as_of < self.period_end:
            raise ValueError("as_of must not be before the period ends")
        return self


LIVE_PLATFORMS: tuple[str, ...] = ("twitch", "kick")
MAX_WEEK_HOURS = 168


class LiveRow(_Model):
    """Hand-kept live figures for one live platform and one UTC period (#629).

    Typed from the platform's own dashboard, the same fields for Twitch and Kick.
    There is no source field: a figure beyond the follower count is never read
    from an API, so it is always labeled hand-kept. A figure left out is not
    shown as zero. The follower count is the platform's headline number.
    """

    platform: str
    period_start: date | None = None
    period_end: date | None = None
    as_of: date | None = None
    avg_ccv: Annotated[StrictInt, Field(ge=0, le=MAX_COUNT)] | None = None
    peak_ccv: Annotated[StrictInt, Field(ge=0, le=MAX_COUNT)] | None = None
    hours_watched: Annotated[StrictInt, Field(ge=0, le=MAX_ENGAGEMENT_COUNT)] | None = (
        None
    )
    unique_chatters: Annotated[StrictInt, Field(ge=0, le=MAX_COUNT)] | None = None
    followers_gained: Annotated[StrictInt, Field(ge=0, le=MAX_COUNT)] | None = None
    hours_streamed_per_week: (
        Annotated[StrictInt, Field(ge=0, le=MAX_WEEK_HOURS)] | None
    ) = None

    @field_validator("platform")
    @classmethod
    def _live_platform(cls, value: str) -> str:
        if value not in LIVE_PLATFORMS:
            raise ValueError("platform must be twitch or kick")
        return value

    @field_validator("period_start", "period_end", "as_of", mode="before")
    @classmethod
    def _is_a_date(cls, value: object) -> object:
        return _iso_date(value)

    @model_validator(mode="after")
    def _period_rules(self) -> LiveRow:
        figures = (
            self.avg_ccv,
            self.peak_ccv,
            self.hours_watched,
            self.unique_chatters,
            self.followers_gained,
            self.hours_streamed_per_week,
        )
        if all(v is None for v in figures):
            return self
        if self.period_start is None or self.period_end is None or self.as_of is None:
            raise ValueError(
                "figures need a period (period_start and period_end, UTC days) "
                "and an as_of date"
            )
        if self.period_end < self.period_start:
            raise ValueError("period_end must not be before period_start")
        if (self.period_end - self.period_start).days + 1 > MAX_PERIOD_DAYS:
            raise ValueError(f"the period may be at most {MAX_PERIOD_DAYS} days")
        if self.as_of < self.period_end:
            raise ValueError("as_of must not be before the period ends")
        if (
            self.avg_ccv is not None
            and self.peak_ccv is not None
            and self.peak_ccv < self.avg_ccv
        ):
            raise ValueError("peak_ccv must not be below avg_ccv")
        return self


class RecentPost(_Model):
    """Public figures for one recent post with an instance-local thumbnail."""

    platform: str
    thumbnail: StrictStr
    views: Annotated[StrictInt, Field(ge=0, le=MAX_ENGAGEMENT_COUNT)]
    likes: Annotated[StrictInt, Field(ge=0, le=MAX_ENGAGEMENT_COUNT)]
    comments: Annotated[StrictInt, Field(ge=0, le=MAX_ENGAGEMENT_COUNT)]
    reposts: Annotated[StrictInt, Field(ge=0, le=MAX_ENGAGEMENT_COUNT)] | None = None
    quotes: Annotated[StrictInt, Field(ge=0, le=MAX_ENGAGEMENT_COUNT)] | None = None

    @field_validator("platform")
    @classmethod
    def _known_non_youtube_platform(cls, value: str) -> str:
        if value not in KIT_PLATFORM_SLUGS:
            raise ValueError(
                "platform must be a platform name from the platforms block"
            )
        if value == "youtube":
            raise ValueError("YouTube recent post figures stay out of the public kit")
        return value

    @field_validator("thumbnail")
    @classmethod
    def _local_thumbnail(cls, value: str) -> str:
        value = check_image_path(value)
        if not value.lower().endswith((".png", ".jpg", ".jpeg")):
            raise ValueError("thumbnail must be a PNG or JPEG image")
        return value

    @model_validator(mode="after")
    def _threads_counts(self) -> RecentPost:
        if self.platform != "threads" and (
            self.reposts is not None or self.quotes is not None
        ):
            raise ValueError("reposts and quotes are only available for Threads")
        return self


# Community chat platforms: their count is members of a room, not followers, so
# it enters neither bound of the audience summary (spec 6.5, decision 7).
COMMUNITY_PLATFORMS: frozenset[str] = frozenset({"discord", "matrix"})


class AudiencePoll(_Model):
    """The owner's one-question poll ("where else do you follow me?"), typed by
    hand. Only used for the labeled estimate line, and only when
    ``show_estimate`` is true."""

    # At least the privacy floor: the page prints the number of respondents.
    respondents: Annotated[StrictInt, Field(ge=5, le=1_000_000)]
    as_of: date
    # Average number of OTHER platforms a respondent follows on.
    avg_other_platforms: Annotated[StrictInt | StrictFloat, Field(ge=0, le=100)]

    @field_validator("as_of", mode="before")
    @classmethod
    def _as_of_is_a_date(cls, value: object) -> object:
        return _iso_date(value)


class AudienceSummary(_Model):
    """Options for the audience summary block. The range itself needs no
    setting: it is computed from the headline numbers."""

    poll: AudiencePoll | None = None
    show_estimate: StrictBool = False

    @model_validator(mode="after")
    def _estimate_needs_a_poll(self) -> AudienceSummary:
        if self.show_estimate and self.poll is None:
            raise ValueError("show_estimate needs a poll block (audience_summary.poll)")
        return self


MAX_SECTIONS = 20
MAX_SECTION_KEYS = 12


class KitSection(_Model):
    """One platform card (kit v2 slice 3, #628).

    ``show`` is ``default`` (the default set of the platform's group, see
    ``reach_around.config.measures.DEFAULT_SETS``) or a list of registry keys, in
    print order. A card holds no numbers: they come from the measures. A
    configured platform with no number to show prints "No numbers yet", or
    nothing when ``hide_if_empty`` is true.
    """

    platform: str
    account: Text80 | None = None
    show: (
        Literal["default"]
        | Annotated[list[StrictStr], Field(min_length=1, max_length=MAX_SECTION_KEYS)]
    ) = "default"
    headline: StrictStr | None = None
    hide_if_empty: StrictBool = False

    @field_validator("platform")
    @classmethod
    def _known_platform(cls, value: str) -> str:
        if value not in KIT_PLATFORM_SLUGS:
            raise ValueError(
                "platform must be a platform name from the platforms block"
            )
        return value

    @model_validator(mode="after")
    def _keys_are_in_the_registry(self) -> KitSection:
        if self.show != "default":
            unknown = [key for key in self.show if key not in REGISTRY]
            if unknown or len(set(self.show)) != len(self.show):
                raise ValueError(
                    "show must list each registry key once; the registry keys are "
                    + ", ".join(sorted(REGISTRY))
                )
        shown = default_keys(self.platform) if self.show == "default" else self.show
        if self.headline is not None and self.headline not in shown:
            raise ValueError("headline must be one of the keys the section shows")
        return self


class KitConfig(_Model):
    rate_card: RateCard | None = None
    title: Text120
    about: Text1000
    # Optional local, wide photo at the top of both kit pages.
    photo: str | None = None
    # One plain-text line a brand can read to reach the owner. Never a link:
    # the page prints it escaped. The owner decides what goes here (an email
    # written as text is fine); no address or phone is required or checked.
    contact: Text200 | None = None
    # Where the "Consulting instead?" line points (#686): an https URL, checked
    # like ``public_pdf``. Left out: the line is not printed at all. The words of
    # the line are fixed in the template; only the target is the owner's.
    consulting_url: Annotated[str, Field(max_length=2048)] | None = None
    # A few content category chips for the header, public on every page.
    tags: list[Text30] = Field(default_factory=list, max_length=8)
    metrics: list[PlatformMetric] = Field(default_factory=list, max_length=30)
    analytics: list[PlatformAnalytics] = Field(default_factory=list, max_length=4)
    recent_posts: list[RecentPost] = Field(default_factory=list, max_length=30)
    # Owner-kept inputs for engagement and average views, per platform and UTC
    # period. Public: the figures are worked out in code, never typed.
    engagement: list[EngagementRow] = Field(default_factory=list, max_length=30)
    partners: list[Partner] = Field(default_factory=list, max_length=50)
    case_studies: list[CaseStudy] = Field(default_factory=list, max_length=20)
    services: list[ServicePackage] = Field(default_factory=list, max_length=20)
    rates: list[Rate] = Field(default_factory=list, max_length=30)
    testimonials: list[Testimonial] = Field(default_factory=list, max_length=10)
    demographics: list[Demographic] = Field(default_factory=list, max_length=30)
    # The inquiry form (gated page only) and the owner's address and key fingerprint
    # shown beside it. Left out: no form.
    inquiry: Inquiry | None = None
    # A short statement (a couple of sentences) on how paid relationships and
    # affiliate links are disclosed and what content a brand can expect to sit
    # next to. The owner words it; nothing is generated. Distinct from the
    # site-wide affiliate ``disclosure`` in the page footer.
    disclosure: Text500 | None = None
    # Public key of the Turnstile widget on the gate form. Optional: without it
    # the form renders an empty widget slot and the build warns.
    turnstile_site_key: StrictStr | None = None
    # Where the owner published the public PDF (an https URL). Public: it is a
    # link on the first screen of the public page, so the "Download Public PDF"
    # button appears only when this is set. The PDFs themselves never print it.
    public_pdf: Annotated[str, Field(max_length=2048)] | None = None
    # Platform cards (#628); empty means the page has none.
    sections: list[KitSection] = Field(default_factory=list, max_length=MAX_SECTIONS)
    # The live block (#629): hand-kept figures, Twitch and Kick, in config order.
    live: list[LiveRow] = Field(default_factory=list, max_length=len(LIVE_PLATFORMS))
    # The fediverse block (#630): Mastodon, Bluesky and Pixelfed counts typed from
    # the public profile, with its link and the per-post counts the medians use.
    fediverse: list[FediverseEntry] = Field(default_factory=list, max_length=3)
    # The channel block (#633): PeerTube, Lemmy, podcast, newsletter and blog
    # figures typed by the owner, one entry per platform.
    channels: list[ChannelEntry] = Field(default_factory=list, max_length=5)
    # Options for the audience summary (#627): the optional poll estimate line.
    audience_summary: AudienceSummary | None = None
    # Show the YouTube tab (#1258): the channel's public statistics and its recent
    # uploads, fed from the collected history of the ``youtube`` source with
    # ``public_stats: true``. Nothing is typed here.
    youtube_stats: StrictBool = False
    # The collected statistics, set after validation by the build (never read from
    # the config, so no value can be typed by hand).
    _collected_youtube: YoutubePublic | None = PrivateAttr(default=None)
    # A file of link-page numbers imported from the previous provider (see
    # ``reach_around.config.imported_history``), relative to the config's folder.
    # Shown as its own block "Before Reach Around", gated unless
    # ``imported_history_public``; never added to any total.
    imported_history: StrictStr | None = Field(
        default=None, min_length=1, max_length=300
    )
    imported_history_public: StrictBool = False
    # The "Copy link" control on the public kit page (#432): the page's own address
    # as plain text with a copy button that needs script. It needs ``page.url`` (the
    # site's https origin) and prints nothing without it. Set false to leave it off.
    copy_link: StrictBool = True
    # The https address the copy-link control prints: where the owner publishes the
    # public kit page. Left out, it is ``page.url`` plus ``/kit/`` (``page.url`` is
    # only set for the stack layout). No query string and no fragment: a link with
    # tracking parameters cannot be configured.
    public_url: Annotated[str, Field(max_length=2048)] | None = None
    # v1 has no emailed unlock link, so true is refused (see the validator).
    unlock_link: StrictBool = False

    @field_validator("imported_history")
    @classmethod
    def _imported_history_path(cls, value: str | None) -> str | None:
        if value is None:
            return value
        if (
            "\x00" in value
            or "\n" in value
            or "\\" in value
            or value.startswith("/")
            or any(part in ("", ".", "..") for part in value.split("/"))
        ):
            raise ValueError(
                "imported_history must be a relative file path inside the folder "
                "of the config, with no '..'"
            )
        return value

    @model_validator(mode="after")
    def _public_switch_needs_the_file(self) -> KitConfig:
        if self.imported_history_public and self.imported_history is None:
            raise ValueError("imported_history_public needs imported_history")
        return self

    @field_validator("photo")
    @classmethod
    def _photo_is_local(cls, value: str | None) -> str | None:
        return None if value is None else _pdf_image(value)

    @model_validator(mode="after")
    def _pdf_image_count_is_bounded(self) -> KitConfig:
        images = int(self.photo is not None)
        images += sum(partner.logo is not None for partner in self.partners)
        images += sum(len(study.thumbnails) for study in self.case_studies)
        if images > MAX_KIT_PDF_IMAGES:
            raise ValueError(
                f"the media kit may include at most {MAX_KIT_PDF_IMAGES} images "
                "across its photo, partner logos and case-study thumbnails"
            )
        return self

    @field_validator("public_pdf", "consulting_url")
    @classmethod
    def _kit_urls_are_https(cls, value: str | None) -> str | None:
        return None if value is None else _https(value)

    @field_validator("public_url")
    @classmethod
    def _public_url_is_plain(cls, value: str | None) -> str | None:
        if value is None:
            return None
        checked = _https(value)
        if "?" in checked or "#" in checked:
            raise ValueError("public_url must have no query string and no fragment")
        return checked

    @field_validator("turnstile_site_key")
    @classmethod
    def _site_key_is_plain(cls, value: str | None) -> str | None:
        if value is not None and not _SITE_KEY.fullmatch(value):
            raise ValueError(
                "turnstile_site_key must be 1 to 64 letters, digits, - or _"
            )
        return value

    @field_validator("unlock_link")
    @classmethod
    def _no_unlock_link_yet(cls, value: bool) -> bool:
        if value:
            raise ValueError(
                "unlock_link: true is not available yet: the emailed unlock link "
                "arrives in a later release. Leave it false or remove it."
            )
        return value

    @model_validator(mode="after")
    def _engagement_rows_are_unique(self) -> KitConfig:
        seen: set[tuple[str, date | None, date | None]] = set()
        for entry in self.engagement:
            key = (entry.platform, entry.period_start, entry.period_end)
            if key in seen:
                raise ValueError(
                    f"the engagement row for {entry.platform!r} and that period "
                    "is listed more than once"
                )
            seen.add(key)
        return self

    @model_validator(mode="after")
    def _sections_are_unique(self) -> KitConfig:
        seen: set[tuple[str, str | None]] = set()
        for section in self.sections:
            key = (section.platform, section.account)
            if key in seen:
                raise ValueError(
                    f"the section for {section.platform!r} is listed more than "
                    "once (give each an account to tell them apart)"
                )
            seen.add(key)
        return self

    @model_validator(mode="after")
    def _live_rows_are_unique(self) -> KitConfig:
        seen: set[str] = set()
        for row in self.live:
            if row.platform in seen:
                raise ValueError(
                    f"the live row for {row.platform!r} is listed more than once"
                )
            seen.add(row.platform)
        return self

    @model_validator(mode="after")
    def _fediverse_is_unique(self) -> KitConfig:
        problem = entries_problem(self.fediverse)
        if problem:
            raise ValueError(problem)
        return self

    @model_validator(mode="after")
    def _channels_are_unique(self) -> KitConfig:
        problem = channels_problem(self.channels)
        if problem:
            raise ValueError(problem)
        return self

    @model_validator(mode="after")
    def _tags_are_unique(self) -> KitConfig:
        seen: set[str] = set()
        for tag in self.tags:
            key = unicodedata.normalize("NFKC", tag).casefold()
            if key in seen:
                raise ValueError(f"the tag {tag!r} is listed more than once")
            seen.add(key)
        return self

    @model_validator(mode="after")
    def _metrics_are_unique(self) -> KitConfig:
        seen: set[tuple[str, str]] = set()
        counted: set[str] = set()
        for metric in self.metrics:
            if metric.source == "counts":
                # The numbers file holds one count per platform, so a second
                # counts metric would read the same number again.
                if metric.platform in counted:
                    raise ValueError(
                        "a platform has more than one counts metric; "
                        "use one counts metric per platform"
                    )
                counted.add(metric.platform)
            label = " ".join(unicodedata.normalize("NFKC", metric.label).split())
            key = (metric.platform, label.casefold())
            if key in seen:
                raise ValueError(
                    "a metric label is listed more than once for a platform "
                    "(ignoring case and spacing)"
                )
            seen.add(key)
        return self

    @model_validator(mode="after")
    def _analytics_platforms_are_unique(self) -> KitConfig:
        seen: set[str] = set()
        for row in self.analytics:
            if row.platform in seen:
                raise ValueError(
                    f"the analytics row for {row.platform!r} is listed more than once"
                )
            seen.add(row.platform)
        return self

    @property
    def collected_youtube(self) -> YoutubePublic | None:
        return self._collected_youtube

    def attach_collected_youtube(self, data: YoutubePublic | None) -> None:
        """Carry the collected statistics (see ``youtube_stats``). Call it on a
        copy (``model_copy``), as the config is shared."""
        self._collected_youtube = data

    @property
    def has_gated_content(self) -> bool:
        return any(
            getattr(self, name)
            for name, level in DISPLAY_POLICY.items()
            if level == "gated" and name != "imported_history"
        ) or (self.imported_history is not None and not self.imported_history_public)


# --- the policy --------------------------------------------------------------


def visibility(name: str) -> Visibility:
    """The visibility of ``name``; ``KeyError`` for a field with no rule."""
    return DISPLAY_POLICY[name]


def enforce_display_policy(kit: KitConfig) -> None:
    """Refuse private-scope platform data that did not come from the owner."""
    if not KIT_FIELD_POLICY["engagement"].owner_report_only:
        return
    for index, entry in enumerate(kit.engagement):
        has_figures = any(
            value is not None
            for value in (entry.views, entry.posts, entry.interactions)
        )
        if entry.platform == "youtube" and has_figures and not entry.owner_supplied:
            raise ValueError(
                "kit.engagement["
                f"{index}] contains YouTube Analytics figures. Collected YouTube "
                "Analytics values may not be used in a kit; enter the figures by "
                "hand and set owner_supplied: true to show them in the deeper kit."
            )


def policy_fingerprint() -> str:
    """A stable hash of everything that decides who may see a number: both policy
    tables (the rich one and the visibility-only view) and the registry's default
    audiences. A page records it when it is built; a PDF build refuses a page
    built under a different value (the policy changed after the page was made)."""
    import hashlib
    import json

    from reach_around.config import measures

    table = {
        "fields": {
            name: [rule.visibility, rule.owner_report_only]
            for name, rule in sorted(KIT_FIELD_POLICY.items())
        },
        "display": dict(sorted(DISPLAY_POLICY.items())),
        "registry": {k: e.visibility for k, e in sorted(measures.REGISTRY.items())},
    }
    return hashlib.sha256(
        json.dumps(table, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def imported_level(kit: KitConfig) -> Visibility:
    """Who may see the imported-history block: gated unless the owner says public."""
    return "public" if kit.imported_history_public else "gated"


def policy_gaps(
    fields: Iterable[str], policy: Mapping[str, Visibility] = DISPLAY_POLICY
) -> list[str]:
    """Field names that have no entry in ``policy`` (should be empty)."""
    return sorted(name for name in fields if name not in policy)


# --- resolving numbers -------------------------------------------------------


@dataclass(frozen=True)
class ResolvedMetric:
    platform: str
    label: str
    source: str
    value: int | None
    as_of: date | None
    in_total: bool
    estimate: str | None = None
    # What wrote the numbers-file entry: "api", "hand" or None (not recorded).
    origin: str | None = None


@dataclass(frozen=True)
class UnifiedTotal:
    total: int | None
    counted: int
    ignored: int


def resolve_metrics(kit: KitConfig, numbers: Numbers | None) -> list[ResolvedMetric]:
    """Each headline metric with its value and date. A manual metric uses the
    config; a counts metric uses the numbers file entry for its platform."""
    out: list[ResolvedMetric] = []
    for metric in kit.metrics:
        value, as_of = metric.value, metric.as_of
        origin: str | None = None
        if metric.source == "counts":
            entry = (
                numbers.lookup(metric.platform, metric.platform)
                if numbers is not None
                else None
            )
            value, as_of = (
                (entry.count, entry.as_of_date) if entry is not None else (None, None)
            )
            origin = entry.source if entry is not None else None
        out.append(
            ResolvedMetric(
                metric.platform,
                metric.label,
                metric.source,
                value,
                as_of,
                metric.in_total,
                metric.estimate,
                origin,
            )
        )
    return out


def counts_in_summary(metric: ResolvedMetric) -> bool:
    """Whether a headline number enters the audience range: counted, and a
    follower-style number (a community member count never is)."""
    return metric.in_total and metric.platform not in COMMUNITY_PLATFORMS


def unified_total(resolved: Sequence[ResolvedMetric]) -> UnifiedTotal:
    """Sum of the values that exist and count toward the total (see module doc)."""
    counting = [m for m in resolved if counts_in_summary(m)]
    valued = [m.value for m in counting if m.value is not None]
    return UnifiedTotal(
        total=sum(valued) if valued else None,
        counted=len(valued),
        ignored=len(counting) - len(valued),
    )


def summary_total(measures: Sequence[Measure]) -> UnifiedTotal:
    """``unified_total`` over measures: the headline numbers that count toward the
    audience range (the same rule, read from the measure, not the config)."""
    counting = [m for m in measures if m.block == "headline" and m.in_summary]
    valued = [m.value for m in counting if m.value is not None]
    return UnifiedTotal(
        total=sum(valued) if valued else None,
        counted=len(valued),
        ignored=len(counting) - len(valued),
    )


def _age_warning(
    what: str, as_of: date, today: date, limit: int = STALE_DAYS
) -> str | None:
    age = (today - as_of).days
    if age > limit:
        return (
            f"{what}: as_of {as_of.isoformat()} is {age} days old "
            f"(over {limit}); refresh it"
        )
    if age < 0:
        return f"{what}: as_of {as_of.isoformat()} is in the future; check the date"
    return None


def kit_warnings(
    kit: KitConfig,
    numbers: Numbers | None,
    today: date,
    limits: Mapping[str, int] | None = None,
) -> list[str]:
    """Build warnings: old or future dates, and counts metrics with no value."""
    found: list[str | None] = []
    for metric in resolve_metrics(kit, numbers):
        what = f"kit metric {metric.platform} {metric.label!r}"
        if metric.value is None and metric.source == "counts":
            found.append(f"{what}: no value in the numbers file; it is left out")
        elif metric.value is not None and metric.as_of is not None:
            limit = (limits or {}).get(metric.platform, STALE_DAYS)
            found.append(_age_warning(what, metric.as_of, today, limit))
    for entry in kit.engagement:
        if entry.as_of is not None:
            limit = (limits or {}).get(entry.platform, STALE_DAYS)
            found.append(
                _age_warning(
                    f"kit engagement {entry.platform}", entry.as_of, today, limit
                )
            )
    for demo in kit.demographics:
        found.append(
            _age_warning(
                f"kit demographic {demo.platform!r}",
                demo.as_of,
                today,
                (limits or {}).get(demo.platform, STALE_DAYS),
            )
        )
    return [w for w in found if w is not None]


# --- what each audience may see ---------------------------------------------


def _project(
    kit: KitConfig,
    numbers: Numbers | None,
    allowed: frozenset[str],
    imported: ImportedHistory | None = None,
    api: frozenset[str] | None = None,
) -> dict[str, Any]:
    resolved = resolve_metrics(kit, numbers)
    shown = visible(compile_measures(kit, numbers, api), allowed)
    values: dict[str, Any] = {
        # What the renderer reads: only the measures this audience may see.
        "measures": shown,
        "metrics": resolved,
        # An aggregate is derived from the visible measures only, never from the
        # unfiltered metrics, so a private or gated source adds nothing to it.
        "unified_total": summary_total(shown),
        "audience_summary": kit.audience_summary,
        # The loaded numbers, never the path. Kept out of every total.
        "imported_history": imported,
    }
    out: dict[str, Any] = {}
    if "gated" not in allowed:
        # A collected value is gated: a public audience gets the typed rows only.
        values["analytics"] = public_analytics(kit.analytics)
    for name, level in DISPLAY_POLICY.items():
        if name == "imported_history":
            level = imported_level(kit)
        rule = KIT_FIELD_POLICY.get(name)
        # An owner-report-only field is a hard audience restriction: it never
        # reaches the public projection, whatever level the table gives it.
        if rule is not None and rule.owner_report_only and "gated" not in allowed:
            continue
        if level in allowed:
            out[name] = values[name] if name in values else getattr(kit, name)
    return out


def public_analytics(rows: Sequence[PlatformAnalytics]) -> list[PlatformAnalytics]:
    """The analytics rows without any collected value (#1257): collected tiles and
    a computed 30-day change are gated, so a public audience never gets them."""
    return [
        row.model_copy(
            update={
                "stats": [s for s in row.stats if not s.collected],
                "followers_30_day_percent": (
                    None if row.change_collected else row.followers_30_day_percent
                ),
            }
        )
        for row in rows
    ]


def public_projection(
    kit: KitConfig,
    numbers: Numbers | None,
    imported: ImportedHistory | None = None,
    api: frozenset[str] | None = None,
) -> dict[str, Any]:
    """The fields any visitor may see: the header and the headline numbers.
    ``api`` is the set of platforms with a collector (it sets each measure's
    trust label); without it the measures carry no label."""
    return _project(kit, numbers, frozenset({"public"}), imported, api)


def gated_projection(
    kit: KitConfig,
    numbers: Numbers | None,
    imported: ImportedHistory | None = None,
    api: frozenset[str] | None = None,
) -> dict[str, Any]:
    """Public plus gated fields. Private fields are in neither."""
    return _project(kit, numbers, frozenset({"public", "gated"}), imported, api)


def pdf_excluded_values(kit: KitConfig) -> dict[str, str]:
    """Field name to string value, for every field that must not reach the PDF:
    those marked ``private`` and those in ``PDF_EXCLUDED``. Only strings can be
    searched for; a switch such as ``unlock_link`` has no text to find."""
    out: dict[str, str] = {}
    for name, level in DISPLAY_POLICY.items():
        if level == "private" or name in PDF_EXCLUDED:
            value = getattr(kit, name, None)
            if isinstance(value, str) and value:
                out[name] = value
    return out
