# SPDX-License-Identifier: Apache-2.0
"""Typed, validated site config models.

Every model refuses unknown keys and is frozen. Later phases extend
``SiteConfig`` with new optional fields and new block types; the shared
``_Model`` base and the ``Block`` union are the extension points.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Iterator
from dataclasses import replace
from datetime import date
from pathlib import Path
from typing import Annotated, Any, Literal, Self
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from pydantic import (
    AfterValidator,
    ConfigDict,
    Discriminator,
    Field,
    StrictBool,
    StrictStr,
    StringConstraints,
    Tag,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_core import InitErrorDetails, PydanticCustomError

from reach_around.config.ai import AISettings
from reach_around.config.alerts import Alerts
from reach_around.config.analytics import Analytics
from reach_around.config.blocks import (
    Crypto,
    Divider,
    Email,
    Image,
    Live,
    Platforms,
    Text,
)
from reach_around.config.budget import (
    Budget,
    check_budget,
    json_over_limit,
)
from reach_around.config.cutover import check_cutover_day
from reach_around.config.deals import DealsConfig
from reach_around.config.disclosure import DisclosureField
from reach_around.config.footer import Footer
from reach_around.config.hoplabel import has_hop_param
from reach_around.config.imported_history import IMPORTED_BUDGET, MAX_IMPORTED_BYTES
from reach_around.config.kit import KitConfig, _iso_date
from reach_around.config.loader import ConfigError, load_yaml
from reach_around.config.numbers_sources import NumbersConfig
from reach_around.config.page_title import PageDescription, PageTitle, TitleTemplate
from reach_around.config.pathlimits import MAX_LEAF_BYTES, MAX_PATH_BYTES
from reach_around.config.privacy import Features, Privacy, missing_notice_fields
from reach_around.config.profile_card import (
    MAX_TAGS,
    MEDIA_KIT_ID,
    ButtonLabel,
    ProfileTag,
)
from reach_around.config.redirects import Redirects
from reach_around.config.robots import Robots
from reach_around.config.sanitized import SanitizedModel, SanitizedValidationError
from reach_around.config.site_nav import MAX_ITEMS as MAX_NAV_ITEMS
from reach_around.config.site_nav import NavTitle
from reach_around.config.support import check_no_address, check_no_markup, check_plain
from reach_around.config.tablinks import is_tab_ref, parse_tab_ref
from reach_around.config.theme import Theme
from reach_around.site.theme import (
    IMAGE_PATH_PATTERN,
    TRAILING_DOT_PATTERN,
    check_image_path,
    device_name_pattern,
    reserved_folder_pattern,
)

_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MAX_URL = 2048
# Size limits on the owner-written lists, so one file cannot grow without bound.
MAX_TABS = 50
MAX_BLOCKS_PER_TAB = 200
MAX_LINKS_PER_SECTION = 200
MAX_SOCIALS = 50
# At most this many problems are printed; the rest are only counted.
MAX_REPORTED_PROBLEMS = 20
# The per-list caps above multiply (50 tabs x 200 blocks x 200 links), so the
# whole document is also held to one budget. The file is refused before it is
# parsed when it is larger than MAX_CONFIG_BYTES; the parsed tree is refused
# before any model is built when it holds more than MAX_CONFIG_NODES values
# (every scalar, list, mapping and mapping key counts as one). A real site is a
# few hundred nodes.
MAX_CONFIG_BYTES = 262_144
MAX_CONFIG_NODES = 20_000
MAX_CONFIG_DEPTH = 64
# Error details are only built (pydantic has no lazy form) for a list this
# short. Counting the errors is cheap and builds nothing; a longer list is
# reported as a count only.
MAX_MATERIALIZED_PROBLEMS = 1_000
# Scalar size. The node budget counts a value once however large it is, so the
# text and numbers are also bounded: one scalar at most MAX_SCALAR_CHARS long,
# and all text, mapping keys and integer digits together at most
# MAX_CONFIG_SCALAR_CHARS (a value reached twice counts twice).
MAX_SCALAR_CHARS = 65_536
MAX_CONFIG_SCALAR_CHARS = 262_144
SITE_BUDGET = Budget(
    nodes=MAX_CONFIG_NODES,
    depth=MAX_CONFIG_DEPTH,
    scalar_chars=MAX_SCALAR_CHARS,
    total_chars=MAX_CONFIG_SCALAR_CHARS,
)
# Error locations: a path segment can be a key the file's author typed, so it is
# escaped and cut, and a long path shows only its first segments.
MAX_LOC_SEGMENT_CHARS = 40
MAX_LOC_SEGMENTS = 8


def _not_blank(value: str) -> str:
    # A title of only spaces draws an empty heading or an unlabeled tile (#873).
    if not value.strip():
        raise ValueError("must not be blank")
    return value


_HEX_COLOR = re.compile(r"^#(?:[0-9a-fA-F]{3,4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")


Title = Annotated[
    str,
    StringConstraints(min_length=1, max_length=200),
    AfterValidator(_not_blank),
]
Subtitle = Annotated[str, StringConstraints(min_length=1, max_length=500)]
Slug = Annotated[str, StringConstraints(pattern=_SLUG.pattern)]


# The pattern is Rust-regex safe (no lookaround), so the checks it cannot state go in
# the published schema as a standard ``not``: a reserved first folder (the runtime
# compares it case-insensitively), a part that ends in a dot or space (Windows
# drops it, so ``static./`` aliases ``static/``), a Windows device name part,
# a leaf too long to fingerprint,
# and a final newline (Python's ``$`` also matches before one; the runtime
# refuses it). The runtime validator (``check_image_path``) stays authoritative.
_RESERVED_FIRST = reserved_folder_pattern()
_LOCAL_IMAGE_NOT = {
    "anyOf": [
        {"pattern": _RESERVED_FIRST},
        {"pattern": f"[^/]{{{MAX_LEAF_BYTES + 1}}}$"},
        {"pattern": r"\n$"},
        {"pattern": TRAILING_DOT_PATTERN},
        {"pattern": device_name_pattern()},
    ]
}
ImageFile = Annotated[
    StrictStr,
    StringConstraints(pattern=IMAGE_PATH_PATTERN, max_length=MAX_PATH_BYTES),
    Field(json_schema_extra={"not": _LOCAL_IMAGE_NOT}),
]
# The avatar is an https URL or a local image. The remote branch states the runtime
# rule (``check_https_url`` plus the no-IP-literal rule of the avatar validator): an
# https URL with a DNS host name (a bracketed IP literal is refused, since a regex
# cannot check IPv6 syntax), an optional port up to 65535, no user info, no
# whitespace or control characters and no final newline. Every other value is held
# to the ImageFile rules.
# A port is 1 to 65535 written without a leading zero; ``check_https_url`` states
# the same rule, so the schema and the runtime agree on every port.
_PORT = (
    r"(?:[1-9][0-9]{0,3}|[1-5][0-9]{4}|6[0-4][0-9]{3}"
    r"|65[0-4][0-9]{2}|655[0-2][0-9]|6553[0-5])"
)
_HTTPS_URL_PATTERN = (
    r"^[hH][tT][tT][pP][sS]://"
    r"[^\s\x00-\x20\x7f-\x9f/?#@:\[\]\\]+"
    rf"(?::{_PORT})?"
    r"(?:[/?#][^\s\x00-\x20\x7f-\x9f]*)?$"
)
Avatar = Annotated[
    str,
    Field(
        max_length=_MAX_URL,
        json_schema_extra={
            "anyOf": [
                {"pattern": _HTTPS_URL_PATTERN, "not": {"pattern": r"\n$"}},
                {
                    "pattern": IMAGE_PATH_PATTERN,
                    "maxLength": MAX_PATH_BYTES,
                    "not": _LOCAL_IMAGE_NOT,
                },
            ]
        },
    ),
]
HexColor = Annotated[StrictStr, StringConstraints(pattern=_HEX_COLOR.pattern)]


def check_https_url(value: str) -> str:
    """Return ``value`` if it is a plain https URL, else raise ``ValueError``."""
    if len(value) > _MAX_URL:
        raise ValueError(f"url is longer than {_MAX_URL} characters")
    if any(ch.isspace() or not ch.isprintable() for ch in value):
        raise ValueError("url must not contain spaces or control characters")
    try:
        parts = urlsplit(value)
        host = parts.hostname
        _ = parts.port  # raises ValueError on a malformed port
    except ValueError:
        # Fixed text: the parser's own words can repeat the value (#1005).
        raise ValueError("url is not valid") from None
    if parts.scheme != "https":
        raise ValueError("url must start with https://")
    if not host:
        raise ValueError("url must include a host name")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise ValueError("url must not contain a user name or password")
    # Read the port from the text, not only from urlsplit: an empty port
    # (``host:``) and a port with a leading zero both parse to a number or None.
    netloc = parts.netloc
    after_host = netloc.split("]", 1)[1] if netloc.startswith("[") else netloc
    if ":" in after_host:
        port_text = after_host.rsplit(":", 1)[1]
        if not re.fullmatch(r"[1-9][0-9]{0,4}", port_text) or int(port_text) > 65535:
            raise ValueError("url port must be 1 to 65535 without a leading zero")
    return value


def check_link_url(value: str) -> str:
    """Return ``value`` if it is an https URL or a well-formed ``tab:`` link."""
    if is_tab_ref(value):
        parse_tab_ref(value)
        return value
    return check_https_url(value)


HttpsUrl = Annotated[str, Field(max_length=_MAX_URL)]


class _Model(SanitizedModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


def _day_only(value: object) -> object:
    # A date or a quoted YYYY-MM-DD string. No datetimes, no timestamps.
    if value is None:
        return value
    if type(value) is date:
        return value
    if isinstance(value, str) and _ISO_DATE.match(value):
        return value
    raise ValueError("must be a date written YYYY-MM-DD")


class Link(_Model):
    id: Slug
    title: Title
    url: HttpsUrl
    subtitle: Subtitle | None = None
    icon: Slug | None = None
    image: Annotated[str, Field(max_length=_MAX_URL)] | None = None
    image_alt: Annotated[str, StringConstraints(max_length=120)] = ""
    # Strict: "yes", 1 or "true" are refused, so a typo cannot silently turn a
    # paid link into an unflagged one (#873).
    affiliate: StrictBool = False
    featured: bool = False
    # A link to another site of the owner's, counted by the same collector
    # (#593). The build adds ``h=<analytics.hop_label>`` to it so the funnel can
    # tell where the visitor came from; never set it on an outside link.
    internal: StrictBool = False
    show_from: date | None = None
    show_until: date | None = None

    @field_validator("url")
    @classmethod
    def _url_is_https(cls, value: str) -> str:
        return check_link_url(value)

    @field_validator("image")
    @classmethod
    def _image_is_local(cls, value: str | None) -> str | None:
        return None if value is None else check_image_path(value)

    @model_validator(mode="after")
    def _alt_needs_image(self) -> Link:
        if self.image_alt and self.image is None:
            raise ValueError("image_alt needs an image")
        return self

    @field_validator("show_from", "show_until", mode="before")
    @classmethod
    def _iso_date_only(cls, value: object) -> object:
        return _day_only(value)

    @model_validator(mode="after")
    def _window_is_ordered(self) -> Link:
        if (
            self.show_from is not None
            and self.show_until is not None
            and self.show_until < self.show_from
        ):
            raise ValueError("show_until must not be before show_from")
        if self.affiliate and is_tab_ref(self.url):
            raise ValueError("an internal tab: link cannot be an affiliate link")
        if self.internal and self.affiliate:
            raise ValueError("an internal site link cannot be an affiliate link")
        if self.internal and is_tab_ref(self.url):
            raise ValueError(
                "internal: true is for a link to another site of yours; "
                "a tab: link already stays on this site"
            )
        return self


Layout = Literal["list", "grid", "cards"]
HeaderStyle = Literal["compact", "centered", "hero"]
PageLayout = Literal["tabs", "sections"]
_ORIGIN_HOST = re.compile(
    r"(?=.{1,253}\Z)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    r"(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*"
)
PageVariant = Literal["classic", "stack"]
# Paths the build already writes (or that the host serves) at the site root.
# "e" and "e-frame" are the engine beacon and embed frame; "k" is the Worker's media
# kit routes (/k/gate, /k/view, /k/inquiry), which would shadow a spoke page (#991).
RESERVED_SPOKE_IDS = frozenset(
    {"privacy", "static", "e", "e-frame", "k", "kit", "404", "socials", "support"}
)
GroupStyle = Literal["buttons", "rows", "icons"]
Intent = Literal[
    "watch",
    "videos",
    "follow",
    "community",
    "support",
    "work",
    "shop",
    "blog",
    "gear",
    "services",
    "more",
    "hire",
    "free",
    "paid",
    "crypto",
    "contact",
]
# The screens of ``page.density: compact`` besides the home screen (#873).
# Each is its own page at ``/<screen>/``, reached from a tab bar.
TabScreen = Literal["support", "contact"]
SCREEN_PATHS: tuple[TabScreen, ...] = ("support", "contact")
# The intents each screen takes, in the order they must appear on it (#873).
# ``None`` is the home screen: every other intent lives there, and the four
# screen-only intents (free, paid, crypto, contact) never do. ``hire`` is the
# one intent the home screen and the Contact screen both take.
SCREEN_INTENTS: dict[str | None, tuple[str, ...]] = {
    "support": ("free", "paid", "crypto"),
    "contact": ("contact", "hire"),
}
SCREEN_ONLY_INTENTS = frozenset({"free", "paid", "crypto", "contact"})
# ``compact`` draws every group as a grid of icon-over-label tiles (#873).
PageDensity = Literal["comfortable", "compact"]


class PageStatus(_Model):
    """Owner-written status copy for the smart stack."""

    text: Subtitle
    schedule: Subtitle | None = None


def _plain_kicker(value: str) -> str:
    if value != value.strip() or not value.isprintable():
        raise ValueError(
            "kicker must be plain text with no control characters or edge spaces"
        )
    return value


def _plain_note(value: str) -> str:
    if value != value.strip() or not value.isprintable():
        raise ValueError(
            "note must be plain text with no control characters or edge spaces"
        )
    return value


Note = Annotated[
    str,
    StringConstraints(min_length=1, max_length=160),
    AfterValidator(_plain_note),
]

Kicker = Annotated[
    str,
    StringConstraints(min_length=1, max_length=60),
    AfterValidator(_plain_kicker),
]


class PageFeatured(_Model):
    """One link promoted above the groups, optionally only between two days."""

    link: Slug
    kicker: Kicker
    show_from: date | None = None
    show_until: date | None = None

    @field_validator("show_from", "show_until", mode="before")
    @classmethod
    def _iso_date_only(cls, value: object) -> object:
        return _day_only(value)

    @model_validator(mode="after")
    def _window_is_ordered(self) -> PageFeatured:
        if (
            self.show_from is not None
            and self.show_until is not None
            and self.show_until < self.show_from
        ):
            raise ValueError("show_until must not be before show_from")
        return self


class Page(_Model):
    """Production link-page presentation choices."""

    layout: PageVariant = "classic"
    status: PageStatus | None = None
    watch: list[Slug] = Field(default_factory=list)
    featured: PageFeatured | None = None
    live_badges: StrictBool = False
    # Only read by ``page.layout: stack``. ``compact`` draws every group as a
    # labeled grid of icon-over-label tiles that fits a phone screen (#873).
    density: PageDensity = "comfortable"
    # The site's own https origin, with no path. It makes canonical links and,
    # when configured, absolute same-origin social-preview image URLs.
    url: HttpsUrl | None = None
    # Opt-in for a non-production host (staging, test): every ordinary page gets
    # ``<meta name="robots" content="noindex">`` and robots.txt disallows all.
    # Off by default, so a production build is indexable as before (#443, #343).
    noindex: StrictBool = False

    @field_validator("url")
    @classmethod
    def _url_is_an_origin(cls, value: str | None) -> str | None:
        if value is None:
            return value
        message = "page.url must be a bare https origin such as https://example.com"
        try:
            check_https_url(value)
            parts = urlsplit(value)
            port = parts.port
        except ValueError:
            raise ValueError(message) from None
        host = parts.hostname or ""
        if (
            parts.path not in ("", "/")
            or "?" in value
            or "#" in value
            or _ORIGIN_HOST.fullmatch(host) is None
            or (port is not None and not 1 <= port <= 65535)
        ):
            raise ValueError(message)
        suffix = "" if port in (None, 443) else f":{port}"
        return f"https://{host}{suffix}"

    @field_validator("featured", mode="before")
    @classmethod
    def _one_featured(cls, value: object) -> object:
        if isinstance(value, list):
            raise ValueError("page.featured accepts one link, not a list")
        return value


class Section(_Model):
    id: Slug
    title: Title
    subtitle: Subtitle | None = None
    collapsed: bool = True
    layout: Layout = "list"
    links: list[Link] = Field(max_length=MAX_LINKS_PER_SECTION)


_NEW_BLOCK_KEYS = {
    "markdown": "text",
    "src": "image",
    "coins": "crypto",
    "address": "email",
    "items": "platforms",
    "players": "live",
}


def _block_kind(value: Any) -> str | None:
    if isinstance(value, dict):
        if "links" in value:
            return "section"
        for key, kind in _NEW_BLOCK_KEYS.items():
            if key in value:
                return kind
        if "url" not in value and set(value) == {"id"}:
            return "divider"
        return "link"
    for model, kind in (
        (Section, "section"),
        (Link, "link"),
        (Text, "text"),
        (Image, "image"),
        (Crypto, "crypto"),
        (Email, "email"),
        (Platforms, "platforms"),
        (Live, "live"),
        (Divider, "divider"),
    ):
        if isinstance(value, model):
            return kind
    return None


# Later block types are added to this union with their own Tag.
Block = Annotated[
    Annotated[Link, Tag("link")]
    | Annotated[Section, Tag("section")]
    | Annotated[Text, Tag("text")]
    | Annotated[Image, Tag("image")]
    | Annotated[Crypto, Tag("crypto")]
    | Annotated[Email, Tag("email")]
    | Annotated[Platforms, Tag("platforms")]
    | Annotated[Live, Tag("live")]
    | Annotated[Divider, Tag("divider")],
    Discriminator(
        _block_kind,
        custom_error_type="block_type",
        custom_error_message="block must be a mapping",
    ),
]


class Tab(_Model):
    id: Slug
    title: Title
    intent: Intent | None = None
    layout: Layout = "list"
    page_title: PageTitle | None = None
    # Only read by ``page_layout: sections``: whether this tab's section starts
    # open. Unset means the first section on the page is open and the rest closed.
    open: bool | None = None
    # Only read by ``page.layout: stack``: show the group as a closed details.
    collapsed: bool = False
    # Only read by ``page.layout: stack``: how the group's links are drawn.
    # ``icons`` is an icon-only row fed from creator.socials (Follow only).
    style: GroupStyle = "buttons"
    # Only read by ``page.layout: stack``: render the group as its own page at
    # ``/<id>/`` with a single card on the home page that links to it.
    spoke: bool = False
    # Only read by ``page.density: compact``: tiles per row, 1 to 6. Unset, the
    # engine picks from the link count (a short last row is stretched).
    columns: Annotated[int, Field(strict=True, ge=1, le=6)] | None = None
    # Only read by ``page.density: compact``: draw the group on its own screen
    # (``/support/`` or ``/contact/``, reached from a tab bar) instead of the
    # home screen (#873).
    screen: TabScreen | None = None
    # Only read by ``page.density: compact``: one plain line under the heading
    # (an affiliate line, or the sentence of a hire block). Escaped, never markup.
    note: Note | None = None
    blocks: list[Block] = Field(max_length=MAX_BLOCKS_PER_TAB)


class Social(_Model):
    name: Title
    url: HttpsUrl
    icon: Slug
    rel_me: bool = False

    @field_validator("url")
    @classmethod
    def _url_is_https(cls, value: str) -> str:
        return check_link_url(value)


class Creator(_Model):
    name: Title
    title: PageTitle | None = None
    description: PageDescription | None = None
    avatar: Avatar | None = None
    favicon: ImageFile | None = None
    share_image: ImageFile | None = None
    theme_color: HexColor | None = None
    apple_touch_icon: ImageFile | None = None
    header: HeaderStyle = "compact"
    socials: list[Social] = Field(default_factory=list, max_length=MAX_SOCIALS)

    @field_validator("avatar")
    @classmethod
    def _avatar_is_local_or_https(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if "://" in value or value.startswith("//"):
            check_https_url(value)
            if "[" in urlsplit(value).netloc:
                raise ValueError(
                    "an avatar URL must use a host name, not a bracketed IP address"
                )
            return value
        try:
            return check_image_path(value)
        except ValueError as exc:
            raise ValueError(
                f"must be an https URL or a local image path: {exc}"
            ) from None

    @field_validator("favicon", "share_image", "apple_touch_icon")
    @classmethod
    def _head_image_is_local(cls, value: str | None) -> str | None:
        return None if value is None else check_image_path(value)


class StoreConfig(_Model):
    """Where the snapshot store lives. Never holds a DSN or a password."""

    kind: Literal["sqlite", "postgres", "d1_ingest"] = "sqlite"
    path: Annotated[str, StringConstraints(min_length=1, max_length=1024)] = (
        "data/reach-around.db"
    )
    dsn_env: Literal["REACH_AROUND_DSN"] | None = None

    @field_validator("dsn_env", mode="before")
    @classmethod
    def _canonical_dsn_env(cls, value: object) -> object:
        if value is not None and (
            type(value) is not str or value != "REACH_AROUND_DSN"
        ):
            raise ValueError("dsn_env must be REACH_AROUND_DSN")
        return value

    @model_validator(mode="after")
    def _postgres_needs_dsn_env(self) -> StoreConfig:
        if self.kind == "postgres" and self.dsn_env is None:
            raise ValueError("a postgres store requires dsn_env")
        return self


class ProfileButton(_Model):
    label: ButtonLabel
    url: HttpsUrl

    @field_validator("url")
    @classmethod
    def _url_is_https(cls, value: str) -> str:
        return check_https_url(value)


class ProfileCard(_Model):
    """Name, topic chips and a media-kit button shown after the content."""

    title: PageTitle | None = None
    tags: list[ProfileTag] = Field(default_factory=list, max_length=MAX_TAGS)
    button: ProfileButton | None = None

    @model_validator(mode="after")
    def _has_something_to_show(self) -> ProfileCard:
        if not self.tags and self.button is None:
            raise ValueError("a profile card needs tags or a button")
        return self


class SiteNavItem(_Model):
    title: NavTitle
    url: HttpsUrl
    current: StrictBool = False

    @field_validator("url")
    @classmethod
    def _url_is_https(cls, value: str) -> str:
        return check_https_url(value)


class SiteNav(_Model):
    """The property bar: the creator's own sites, in the header and the footer."""

    items: list[SiteNavItem] = Field(min_length=1, max_length=MAX_NAV_ITEMS)
    header: StrictBool = True
    footer: StrictBool = True

    @model_validator(mode="after")
    def _one_current_and_somewhere_to_show(self) -> SiteNav:
        if sum(item.current for item in self.items) > 1:
            raise ValueError("site_nav: only one item can be current")
        if not self.header and not self.footer:
            raise ValueError("site_nav needs header or footer turned on")
        return self


SUPPORT_PAGE_ID = "support"
_SUPPORT_KINDS = (Crypto, Text, Divider)


def _def_name(ref: str) -> str:
    """The model name in a pydantic ``$defs`` reference, in either schema mode.

    ``#/$defs/pkg__mod__Text-Input__1`` (validation) and the ``-Output`` or
    plain forms (serialization) all give ``Text``.
    """
    tail = ref.rsplit("/", 1)[-1]
    tail = re.sub(r"__\d+$", "", tail)
    tail = re.sub(r"-(?:Input|Output)$", "", tail)
    return tail.rsplit("__", 1)[-1]


def _narrow_support_blocks(schema: dict[str, Any]) -> None:
    """Keep only the support block kinds in the generated schema's item list."""
    names = {kind.__name__ for kind in _SUPPORT_KINDS}
    items = schema.get("items", {})
    items["oneOf"] = [
        ref for ref in items.get("oneOf", []) if _def_name(ref["$ref"]) in names
    ]


# Every string the support page shows, with its kind: ``text`` is plain text
# and ``markdown`` is a text block (shown as escaped plain text, blank lines
# between paragraphs allowed). A coin's address is the one thing not listed.
def _displayed_text(page: SupportPage) -> Iterator[tuple[str, str]]:
    """Every string the support page shows, except a coin's address."""
    yield page.title, "text"
    if page.intro is not None:
        yield page.intro, "text"
    for block in page.blocks:
        if isinstance(block, Text):
            yield block.markdown, "markdown"
        elif isinstance(block, Crypto):
            yield block.title or "", "text"
            yield block.shown_note, "text"
            for coin in block.coins:
                for value in (coin.label, coin.name, coin.network):
                    if value is not None:
                        yield value, "text"


class SupportPage(_Model):
    """The support page (#683): the one place the crypto addresses live.

    It renders at ``/support/`` as the heading, the optional intro, the one
    crypto block, then any other blocks (crypto, text, divider only).
    Text is plain: no links, images or HTML, and nothing address-like outside
    a coin's address. The hub keeps its own direct support links.
    """

    title: PageTitle
    intro: Subtitle | None = None
    # A QR code beside each coin's address, made by the build from the address
    # itself (#713). Off by default: it adds one small image per coin.
    qr: StrictBool = False
    # The validator below refuses the other kinds; the schema says so too.
    blocks: list[Block] = Field(
        min_length=1,
        max_length=MAX_BLOCKS_PER_TAB,
        json_schema_extra=lambda schema: _narrow_support_blocks(schema),
    )

    @model_validator(mode="after")
    def _only_support_blocks(self) -> SupportPage:
        if not all(isinstance(block, _SUPPORT_KINDS) for block in self.blocks):
            raise ValueError("support blocks can be crypto, text or divider")
        if sum(isinstance(block, Crypto) for block in self.blocks) > 1:
            raise ValueError("the support page takes at most one crypto block")
        for block in self.blocks:
            if isinstance(block, Crypto) and any(c.qr is not None for c in block.coins):
                raise ValueError("support coins take no QR image")
        for value, kind in _displayed_text(self):
            check_plain(value, allow_newline=kind == "markdown")
            if kind == "markdown":
                check_no_markup(value)
            check_no_address(value)
        return self


def check_config_budget(raw: object, limit: int = MAX_CONFIG_NODES) -> None:
    """The site config's budget (see ``reach_around.config.budget``)."""
    check_budget(raw, replace(SITE_BUDGET, nodes=limit))


class SiteConfig(_Model):
    # "always": an existing SiteConfig is revalidated, so it reaches the before
    # validator below, which refuses a model instance (a constructed one would
    # otherwise pass through unchecked). A valid config is never revalidated:
    # nothing in src passes an instance to the constructor or model_validate.
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        revalidate_instances="always",
        hide_input_in_errors=True,
    )

    version: Literal[1]
    creator: Creator
    tabs: list[Tab] = Field(min_length=1, max_length=MAX_TABS)
    page: Page = Page()
    page_layout: PageLayout = "tabs"
    disclosure: DisclosureField | None = None
    timezone: str = "America/New_York"
    title_template: TitleTemplate | None = None
    theme: Theme = Theme()
    features: Features = Features()
    privacy: Privacy = Privacy()
    footer: Footer = Footer()
    robots: Robots | None = None
    redirects: Redirects | None = None
    store: StoreConfig = StoreConfig()
    profile_card: ProfileCard | None = None
    site_nav: SiteNav | None = None
    support: SupportPage | None = None
    numbers: NumbersConfig | None = None
    analytics: Analytics = Analytics()
    ai: AISettings = AISettings()
    kit: KitConfig | None = None
    deals: DealsConfig | None = None
    # Owner alerts (issue #252), default off; see reach_around.config.alerts.
    alerts: Alerts = Alerts()
    # The UTC calendar day the site went live; see reach_around.config.cutover.
    cutover_date: date | None = None

    @model_validator(mode="before")
    @classmethod
    def _within_budget(cls, data: object) -> object:
        # Runs before any field is validated: an over-budget or odd-shaped
        # document never builds the models (or the error list that goes with them).
        check_config_budget(data)
        return data

    @classmethod
    def model_validate_json(
        cls, json_data: str | bytes | bytearray, **kwargs: Any
    ) -> Self:
        # Pydantic parses JSON before a before-validator runs, so the byte cap is
        # applied here, ahead of the parse; the node and depth budget then runs
        # on the parsed value as for every other way in. A JSON syntax error is
        # raised before any validator, so it is sanitized as well.
        if json_over_limit(json_data, MAX_CONFIG_BYTES):
            too_big = ValidationError.from_exception_data(
                cls.__name__,
                [
                    {
                        "type": "value_error",
                        "loc": (),
                        "input": None,
                        "ctx": {
                            "error": ValueError(
                                "the config file is larger than "
                                f"{MAX_CONFIG_BYTES} bytes"
                            )
                        },
                    }
                ],
            )
            raise sanitize_error(too_big)
        return super().model_validate_json(json_data, **kwargs)

    @field_validator("cutover_date", mode="before")
    @classmethod
    def _cutover_is_a_day(cls, value: object) -> object:
        return _iso_date(value)

    @field_validator("cutover_date")
    @classmethod
    def _cutover_in_range(cls, value: date | None) -> date | None:
        return check_cutover_day(value)

    @field_validator("timezone")
    @classmethod
    def _known_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (KeyError, ValueError, OSError):
            # Fixed text: the value is never echoed (#1005).
            raise ValueError("unknown time zone") from None
        return value

    @model_validator(mode="after")
    def _ids_are_unique(self) -> SiteConfig:
        seen: set[str] = set()
        for tab in self.tabs:
            ids = [tab.id]
            for block in tab.blocks:
                ids.append(block.id)
                if isinstance(block, Section):
                    ids.extend(link.id for link in block.links)
                elif isinstance(block, Platforms):
                    ids.extend(block.item_ids)
            for ident in ids:
                if ident in seen:
                    raise ValueError("duplicate id: ids must be unique")
                seen.add(ident)
        if self.support is not None:
            for block in self.support.blocks:
                if block.id in seen:
                    raise ValueError("duplicate id: ids must be unique")
                seen.add(block.id)
        if (
            self.profile_card is not None
            and self.profile_card.button is not None
            and MEDIA_KIT_ID in seen
        ):
            raise ValueError(
                f"id {MEDIA_KIT_ID!r} is reserved for the profile card button"
            )
        return self

    @model_validator(mode="after")
    def _crypto_lives_on_the_support_page(self) -> SiteConfig:
        if self.support is None:
            return self
        if any(isinstance(b, Crypto) for tab in self.tabs for b in tab.blocks):
            raise ValueError(
                "crypto addresses live on the support page only: remove the "
                "crypto block from the tabs"
            )
        if any(tab.id == SUPPORT_PAGE_ID for tab in self.tabs):
            raise ValueError(
                "a tab uses the id 'support', which the support page takes for "
                "its path /support/; rename the tab"
            )
        return self

    @model_validator(mode="after")
    def _smart_stack_is_complete(self) -> SiteConfig:
        """The smart stack uses tabs as ordered groups and links as its items."""
        page = self.page
        compact = page.density == "compact"
        if page.layout == "classic":
            if compact:
                raise ValueError("page.density needs page.layout: stack")
            if page.featured is not None:
                raise ValueError("page.featured needs page.layout: stack")
            if page.live_badges:
                raise ValueError("page.live_badges needs page.layout: stack")
            for position, tab in enumerate(self.tabs, 1):
                if tab.columns is not None:
                    raise ValueError(
                        f"tab {tab.id!r}: columns needs page.density: compact"
                    )
                if tab.screen is not None:
                    raise ValueError(
                        f"tab #{position}: screen needs page.density: compact"
                    )
                if tab.note is not None:
                    raise ValueError(
                        f"tab #{position}: note needs page.density: compact"
                    )
                if tab.spoke:
                    raise ValueError(f"tab {tab.id!r}: spoke needs page.layout: stack")
                if tab.collapsed:
                    raise ValueError(
                        f"tab {tab.id!r}: collapsed needs page.layout: stack"
                    )
                if tab.style != "buttons":
                    raise ValueError(f"tab {tab.id!r}: style needs page.layout: stack")
            return self
        if page.status is None:
            raise ValueError("page.status is required for page.layout: stack")
        if self.theme.mode == "light":
            raise ValueError("page.layout: stack requires the dark theme")
        if compact and page.featured is not None:
            raise ValueError(
                "page.featured is not available with page.density: compact"
            )
        if len(page.watch) != 2:
            raise ValueError("page.watch must contain exactly two link ids")
        watch_tabs = [tab for tab in self.tabs if tab.intent == "watch"]
        if len(watch_tabs) != 1:
            raise ValueError("page.layout: stack requires exactly one watch intent")

        links: dict[str, Link] = {}
        watch_links: dict[str, Link] = {}
        spoke_ids: set[str] = set()
        intents: set[tuple[str | None, str]] = set()
        screen_order: dict[str | None, int] = {}
        screens = {tab.screen for tab in self.tabs if tab.screen is not None}
        if screens and self.support is not None and "support" in screens:
            raise ValueError(
                "a support screen takes the path /support/, which the support "
                "page uses; remove support: or the screen"
            )
        route_root = self.analytics.route.strip("/").split("/")[0]
        if route_root in screens:
            raise ValueError(
                f"a {route_root} screen cannot take the path of analytics.route; "
                "rename the route"
            )
        for position, tab in enumerate(self.tabs, 1):
            if tab.intent is None:
                raise ValueError(f"tab {tab.id!r} needs intent for page.layout: stack")
            if (tab.screen, tab.intent) in intents:
                raise ValueError(f"tab intent {tab.intent!r} may appear only once")
            intents.add((tab.screen, tab.intent))
            if compact:
                _check_screen_intent(tab, position, screen_order)
            if not compact and tab.screen is not None:
                raise ValueError(f"tab #{position}: screen needs page.density: compact")
            if not compact and tab.note is not None:
                raise ValueError(f"tab #{position}: note needs page.density: compact")
            if compact and tab.intent == "watch" and (tab.screen or tab.note):
                raise ValueError(
                    f"tab #{position}: the Watch group stays on the home screen "
                    "and takes no note"
                )
            if tab.columns is not None and not compact:
                raise ValueError(f"tab {tab.id!r}: columns needs page.density: compact")
            if compact and tab.intent == "watch" and tab.columns is not None:
                raise ValueError(
                    f"tab {tab.id!r}: the Watch group sets no columns "
                    "(its column count is automatic)"
                )
            if compact and (tab.spoke or tab.collapsed or tab.style != "buttons"):
                raise ValueError(
                    f"tab {tab.id!r}: page.density: compact shows every link, so "
                    "it takes no spoke, collapsed or style"
                )
            if tab.spoke:
                if tab.intent == "watch":
                    raise ValueError("the Watch group cannot be a spoke page")
                if tab.collapsed or tab.style != "buttons":
                    raise ValueError(
                        f"tab {tab.id!r}: a spoke page has no collapsed or style"
                    )
                if tab.id in RESERVED_SPOKE_IDS:
                    raise ValueError(
                        f"tab {tab.id!r}: that path is reserved; rename the spoke "
                        "tab (its id is its address)"
                    )
                if page.url is None:
                    raise ValueError(
                        "a spoke page needs page.url for its canonical link"
                    )
                if tab.id == self.analytics.route.strip("/").split("/")[0]:
                    raise ValueError(
                        f"tab {tab.id!r}: a spoke page cannot take the path of "
                        "analytics.route; rename the tab or the route"
                    )
            if tab.collapsed and tab.intent == "watch":
                raise ValueError("the Watch group cannot be collapsed")
            if tab.intent == "watch" and tab.style != "buttons":
                raise ValueError("the Watch group has no style")
            if tab.style == "icons":
                if tab.intent != "follow":
                    raise ValueError("icons are only for the Follow group")
                if not self.creator.socials:
                    raise ValueError("icons need creator.socials")
                if tab.blocks:
                    raise ValueError("an icons group lists no links of its own")
            group_links: list[Link] = []
            for block in tab.blocks:
                if isinstance(block, Link):
                    links[block.id] = block
                    group_links.append(block)
                elif isinstance(block, Section):
                    links.update((link.id, link) for link in block.links)
                    group_links.extend(block.links)
                else:
                    raise ValueError(
                        "page.layout: stack groups support only links and link sections"
                    )
            if tab.spoke:
                spoke_ids.update(link.id for link in group_links)
            if tab.intent == "watch":
                watch_links.update((link.id, link) for link in group_links)
            if tab.spoke and not group_links:
                raise ValueError(
                    f"tab {tab.id!r}: a spoke page needs at least one link"
                )
            if compact and tab.intent == "crypto":
                if any(
                    not is_tab_ref(link.url) or link.image is not None
                    for link in group_links
                ):
                    raise ValueError(
                        f"tab #{position}: a crypto group links inside this site "
                        "only (tab: links, no image); payment instructions never "
                        "sit behind an outbound link"
                    )
            if compact and tab.intent == "hire":
                if len(group_links) != 1:
                    raise ValueError(
                        f"tab #{position}: a hire group takes exactly 1 link "
                        "for page.density: compact"
                    )
                if tab.columns is not None:
                    raise ValueError(f"tab #{position}: a hire group sets no columns")
            elif compact and not 2 <= len(group_links) <= 6:
                raise ValueError(
                    f"tab {tab.id!r} must contain 2 to 6 links "
                    "for page.density: compact"
                )
            if (
                tab.intent != "watch"
                and not (compact and tab.intent == "hire")
                and tab.style != "icons"
                and not tab.spoke
                and not 2 <= len(group_links) <= 6
            ):
                raise ValueError(
                    f"tab {tab.id!r} must contain 2 to 6 links for page.layout: stack"
                )

        missing = [ident for ident in page.watch if ident not in watch_links]
        if missing:
            location = (
                "missing" if missing[0] not in links else "not in the Watch group"
            )
            raise ValueError(f"page.watch link id {missing[0]!r} is {location}")
        selected = [watch_links[ident] for ident in page.watch]
        if any(
            link.show_from is not None or link.show_until is not None
            for link in selected
        ):
            raise ValueError("page.watch links cannot be scheduled")
        if page.featured is not None and page.featured.link not in links:
            raise ValueError(f"page.featured link id {page.featured.link!r} is missing")
        if page.featured is not None and page.featured.link in spoke_ids:
            raise ValueError(
                f"page.featured link id {page.featured.link!r} is on a spoke page; "
                "a spoke page's links cannot be featured"
            )
        icons = {link.icon for link in selected}
        if icons != {"twitch", "kick"}:
            raise ValueError("page.watch must name one Twitch and one Kick link")
        return self

    @model_validator(mode="after")
    def _live_block_fits_the_layout(self) -> SiteConfig:
        lives = [b for tab in self.tabs for b in tab.blocks if isinstance(b, Live)]
        if lives and self.page_layout == "sections":
            raise ValueError(
                "a live block needs page_layout: tabs; page_layout: sections "
                "cannot show it"
            )
        if len(lives) > 1:
            raise ValueError("a site may have only one live block")
        return self

    @model_validator(mode="after")
    def _tab_links_resolve(self) -> SiteConfig:
        known = [tab.id for tab in self.tabs]
        problems = [
            f"{where}: unknown tab {parse_tab_ref(url)[0]!r} in {url!r}; "
            f"valid tab ids: {', '.join(known)}"
            for where, url in _internal_urls(self)
            if parse_tab_ref(url)[0] not in known
        ]
        if problems:
            raise ValueError("; ".join(problems))
        return self

    @model_validator(mode="after")
    def _internal_links_can_carry_a_hop(self) -> SiteConfig:
        marked = [(where, link) for where, link in _all_links(self) if link.internal]
        if not marked:
            return self
        label = self.analytics.hop_label
        if label is None:
            raise ValueError(
                "a link has internal: true but analytics.hop_label is not set: "
                "name this site's hop label, or remove internal: true"
            )
        sites = set(self.analytics.other_sites)
        problems = []
        for where, link in marked:
            host = (urlsplit(link.url).hostname or "").lower()
            if host not in sites:
                problems.append(
                    f"{where}: internal: true needs the link's host to be listed "
                    "in analytics.other_sites (an outside link never gets a hop)"
                )
            elif has_hop_param(link.url):
                problems.append(
                    f"{where}: the url already has an h query parameter; "
                    "it is never overwritten"
                )
        if problems:
            raise ValueError("; ".join(problems))
        return self

    @model_validator(mode="after")
    def _count_opted_out_needs_measurement(self) -> SiteConfig:
        if (
            self.analytics.count_opted_out
            and not self.analytics.page_views
            and not self.features.click_tracking
        ):
            raise ValueError(
                "count_opted_out requires analytics.page_views or "
                "features.click_tracking"
            )
        return self

    @model_validator(mode="after")
    def _bot_check_needs_a_beacon(self) -> SiteConfig:
        if (
            self.analytics.bot_check != "none"
            and not self.analytics.page_views
            and not self.features.click_tracking
        ):
            raise ValueError(
                "bot_check requires analytics.page_views or features.click_tracking"
            )
        return self

    @model_validator(mode="after")
    def _notice_needs_a_controller_and_contact(self) -> SiteConfig:
        missing = missing_notice_fields(
            self.privacy,
            kit_gate=self.features.kit_gate,
            alerts_enabled=self.alerts.enabled,
        )
        if missing:
            raise ValueError(
                "the privacy notice needs "
                + " and ".join(missing)
                + " when features.kit_gate or alerts are on"
            )
        return self

    @model_validator(mode="after")
    def _gated_kit_content_needs_the_gate(self) -> SiteConfig:
        if self.kit is not None and self.kit.has_gated_content:
            if not self.features.kit_gate:
                raise ValueError(
                    "the kit has gated content (partners, case studies, packages, "
                    "rates, engagement, imported history, testimonials, "
                    "demographics, disclosure or the inquiry form): set "
                    "features.kit_gate to true, or remove it"
                )
        return self

    @model_validator(mode="after")
    def _number_sources_name_a_platform(self) -> SiteConfig:
        """Each ``numbers`` source key is a platform an item uses, or an item id.

        The build looks a count up by item id first, then by platform slug; a
        source that matches neither would write a number nothing shows.
        """
        if self.numbers is None:
            return self
        known: set[str] = set()
        item_ids: set[str] = set()
        slugs: set[str] = set()
        for tab in self.tabs:
            for block in tab.blocks:
                if isinstance(block, Platforms):
                    known.update(block.item_ids)
                    item_ids.update(block.item_ids)
                    slugs.update(item.platform for item in block.items)
                    known.update(item.platform for item in block.items)
        kit_counts = (
            {m.platform for m in self.kit.metrics if m.source == "counts"}
            if self.kit is not None
            else set()
        )
        problems = []
        for i, source in enumerate(self.numbers.sources):
            if source.show_on_hub:
                if source.platform not in known:
                    problems.append(
                        f"numbers.sources[{i}].platform: {source.platform!r} "
                        "matches no platforms item (use an item's platform, such "
                        "as 'github', or its id, such as 'socials-github')"
                    )
            elif source.platform in item_ids and source.platform not in slugs:
                # The kit reads a count by platform slug only, so a kit-only
                # source cannot be keyed by one item's id. Fixed words.
                problems.append(
                    f"numbers.sources[{i}].platform: show_on_hub: false must be "
                    "keyed by a platform, not an item id (the kit reads counts "
                    "by platform)"
                )
            elif source.platform not in kit_counts:
                # Fixed words, no value: a kit-only source feeds the kit alone.
                problems.append(
                    f"numbers.sources[{i}].platform: show_on_hub: false needs a "
                    "kit metric with source: counts for the same platform "
                    "(the source feeds only the kit)"
                )
        if problems:
            raise ValueError("; ".join(problems))
        return self


def _check_screen_intent(tab: Tab, position: int, last: dict[str | None, int]) -> None:
    """Refuse an intent on the wrong screen, or out of its screen's order (#873).

    ``position`` is the tab's 1-based place in the list. ``last`` holds the
    index of the latest intent seen on each screen. The reasons are fixed text:
    no value from the config is printed.
    """
    if tab.intent == "watch":
        return  # the Watch group has its own refusal
    allowed = SCREEN_INTENTS.get(tab.screen)
    if allowed is None:
        if tab.intent in SCREEN_ONLY_INTENTS:
            raise ValueError(
                f"tab #{position}: this intent belongs on a screen "
                "(free, paid and crypto on support; contact on contact)"
            )
        return
    if tab.intent not in allowed:
        raise ValueError(
            f"tab #{position}: this intent is not allowed on that screen "
            "(support takes free, paid, crypto; contact takes contact, hire)"
        )
    index = allowed.index(tab.intent)
    if index < last.get(tab.screen, -1):
        raise ValueError(
            f"tab #{position}: groups on a screen keep their order "
            "(support: free, paid, crypto; contact: contact, hire)"
        )
    last[tab.screen] = index


def _all_links(config: SiteConfig) -> list[tuple[str, Link]]:
    """Every ``Link`` of the tabs (bare blocks and section links), with its key."""
    found: list[tuple[str, Link]] = []
    for t, tab in enumerate(config.tabs):
        for b, block in enumerate(tab.blocks):
            base = f"tabs[{t}].blocks[{b}]"
            if isinstance(block, Link):
                found.append((base, block))
            elif isinstance(block, Section):
                found.extend(
                    (f"{base}.links[{k}]", link) for k, link in enumerate(block.links)
                )
    return found


def _internal_urls(config: SiteConfig) -> list[tuple[str, str]]:
    """Every ``tab:`` url in the config, with the key it was written under."""
    found: list[tuple[str, str]] = []
    for i, social in enumerate(config.creator.socials):
        if is_tab_ref(social.url):
            found.append((f"creator.socials[{i}].url", social.url))
    for t, tab in enumerate(config.tabs):
        for b, block in enumerate(tab.blocks):
            base = f"tabs[{t}].blocks[{b}]"
            if isinstance(block, Link) and is_tab_ref(block.url):
                found.append((f"{base}.url", block.url))
            elif isinstance(block, Platforms):
                found.extend(
                    (f"{base}.items[{k}].url", entry.url)
                    for k, entry in enumerate(block.items)
                    if is_tab_ref(entry.url)
                )
            elif isinstance(block, Section):
                found.extend(
                    (f"{base}.links[{k}].url", link.url)
                    for k, link in enumerate(block.links)
                    if is_tab_ref(link.url)
                )
    return found


_BLOCK_TAGS = {
    "link",
    "section",
    "text",
    "image",
    "crypto",
    "email",
    "platforms",
    "live",
    "divider",
}


def error_path(loc: tuple[int | str, ...]) -> tuple[int | str, ...]:
    """A pydantic error location without the union tag it inserts after a block."""
    out: list[int | str] = []
    previous: int | str | None = None
    for part in loc:
        if not (isinstance(previous, int) and part in _BLOCK_TAGS):
            out.append(part)
        previous = part
    return tuple(out)


UNKNOWN_KEY = "<key>"


@functools.cache
def schema_field_names() -> frozenset[str]:
    """Every setting name the config schema defines, anywhere in the config."""
    from reach_around.schema import build_schema  # schema imports this module

    names: set[str] = set()

    def walk(node: object) -> None:
        if isinstance(node, dict):
            props = node.get("properties")
            if isinstance(props, dict):
                names.update(key for key in props if isinstance(key, str))
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(build_schema())
    return frozenset(names)


_KEY_PLACEHOLDER = re.compile(r"^<key (\d{1,6})>$")


def key_ordinal(part: object) -> int | None:
    """N for the placeholder ``<key N>`` that ``sanitize_error`` writes, else None."""
    if isinstance(part, str):
        found = _KEY_PLACEHOLDER.match(part)
        if found:
            return int(found.group(1))
    return None


def _safe_segment(part: str) -> str:
    """One key of an error path.

    A name the schema defines is printed (escaped and cut, as a precaution). Any
    other text is a key the file's author typed (a mapping key, an unknown
    field), so it is replaced by a fixed marker and never echoed, at any length.
    """
    if key_ordinal(part) is not None:
        return part
    if part not in schema_field_names():
        return UNKNOWN_KEY
    text = part[: MAX_LOC_SEGMENT_CHARS + 1]
    out = text.encode("ascii", "backslashreplace").decode("ascii")
    out = "".join(c if c.isprintable() else f"\\x{ord(c):02x}" for c in out)
    if len(part) > MAX_LOC_SEGMENT_CHARS or len(out) > MAX_LOC_SEGMENT_CHARS:
        out = out[:MAX_LOC_SEGMENT_CHARS] + "..."
    return out


def _dotted(loc: tuple[int | str, ...], *, unknown_last: bool = False) -> str:
    """A safe, short rendering of an error location.

    An ``extra_forbidden`` error carries the file's own unknown key as the last
    segment; ``unknown_last`` prints a fixed marker instead of it. Every other
    text segment is escaped to ASCII and cut to ``MAX_LOC_SEGMENT_CHARS``, and
    only the first ``MAX_LOC_SEGMENTS`` segments are shown.
    """
    path = error_path(loc)
    shown = path[:MAX_LOC_SEGMENTS]
    out = ""
    for i, part in enumerate(shown):
        if isinstance(part, int):
            out += f"[{part}]"
            continue
        text = (
            "<unknown field>"
            if unknown_last and i == len(path) - 1
            else _safe_segment(part)
        )
        out += f".{text}" if out else text
    hidden = len(path) - len(shown)
    if hidden > 0:
        out += f" (+{hidden} more path segments)"
    return out


# What a printed problem says, by pydantic error type. The text of a problem is
# never taken from pydantic's own message (or a validator's ValueError), because
# those can repeat the value you wrote, at any length. An unknown type prints
# ``_UNKNOWN_PROBLEM``. ``reach-around check`` gives the specific reason.
_UNKNOWN_PROBLEM = "invalid value"
_ERROR_TEXT: dict[str, str] = {
    "missing": "this field is required",
    "extra_forbidden": "this field is not allowed",
    "value_error": "this value is not allowed; run reach-around check for the reason",
    "assertion_error": "this value is not allowed",
    "string_type": "must be text",
    "string_too_short": "is too short",
    "string_too_long": "is too long",
    "string_pattern_mismatch": "is not in the expected form",
    "too_short": "has too few items",
    "too_long": "has too many items",
    "list_type": "must be a list",
    "dict_type": "must be a mapping",
    "model_type": "must be a mapping",
    "model_attributes_type": "must be a mapping",
    "bool_type": "must be true or false",
    "bool_parsing": "must be true or false",
    "int_type": "must be a whole number",
    "int_parsing": "must be a whole number",
    "int_from_float": "must be a whole number",
    "float_type": "must be a number",
    "float_parsing": "must be a number",
    "finite_number": "must be a finite number",
    "greater_than": "is too small",
    "greater_than_equal": "is too small",
    "less_than": "is too large",
    "less_than_equal": "is too large",
    "literal_error": "is not one of the allowed choices",
    "enum": "is not one of the allowed choices",
    "union_tag_invalid": "is not one of the allowed kinds",
    "union_tag_not_found": "needs a kind",
    "block_type": "must be a mapping",
    "date_type": "must be a date",
    "date_parsing": "must be a date",
    "date_from_datetime_parsing": "must be a date",
    "date_from_datetime_inexact": "must be a date",
    "none_required": "must be empty",
    "url_type": "must be a URL",
    "url_parsing": "must be a URL",
    "json_invalid": "is not valid JSON",
}


# For a ``value_error`` (a validator's ValueError) the type alone says little, so
# the first MAX_REASON_SCAN characters of pydantic's message are only *matched*
# against these patterns, and the text printed is the fixed sentence beside the
# matching pattern. Nothing from the message is ever copied; a message that
# matches none (or one a hostile value spoofs into a different sentence) prints
# the generic ``value_error`` text. ``reach-around check`` has the full list.
MAX_REASON_SCAN = 200
_REASONS: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(pattern), text)
    for pattern, text in (
        (
            r"^bot_check requires analytics\.beacon_token: true$",
            "bot_check requires analytics.beacon_token: true",
        ),
        (
            r"file name is \d+ bytes; at most",
            f"file name is longer than the limit; at most "
            f"{MAX_LEAF_BYTES} bytes are allowed",
        ),
        (
            r"^the kit has gated content",
            "the kit has gated content: set features.kit_gate to true, or remove it",
        ),
        (
            r"a crypto group links inside this site only",
            "a crypto group links inside this site only",
        ),
        (
            r"a hire group takes exactly 1 link",
            "a hire group takes exactly 1 link for page.density: compact",
        ),
        (
            r"a hire group sets no columns",
            "a hire group sets no columns",
        ),
        (
            r"screen needs page\.density: compact",
            "screen needs page.density: compact",
        ),
        (
            r"note needs page\.density: compact",
            "note needs page.density: compact",
        ),
        (
            r"columns needs page\.density: compact",
            "columns needs page.density: compact",
        ),
        (
            r"the Watch group stays on the home screen",
            "the Watch group stays on the home screen and takes no note",
        ),
        (
            r"a support screen takes the path",
            "a support screen takes the path /support/, which the "
            "support page uses; remove support: or the screen",
        ),
        (
            r"a support screen cannot take the path of analytics\.route",
            "a support screen cannot take the path of analytics.route; "
            "rename the route",
        ),
        (
            r"a contact screen cannot take the path of analytics\.route",
            "a contact screen cannot take the path of analytics.route; "
            "rename the route",
        ),
        (
            r"style needs page\.layout: stack",
            "style needs page.layout: stack",
        ),
        (
            r"collapsed needs page\.layout: stack",
            "collapsed needs page.layout: stack",
        ),
        (
            r"page\.status is required for page\.layout: stack",
            "page.status is required for page.layout: stack",
        ),
        (
            r"page\.watch must contain exactly two link ids",
            "page.watch must contain exactly two link ids",
        ),
        (
            r"needs intent for page\.layout: stack",
            "needs intent for page.layout: stack",
        ),
        (
            r"page\.layout: stack groups support only links",
            "page.layout: stack groups support only links and link sections",
        ),
        (
            r"page\.layout: stack requires the dark theme",
            "page.layout: stack requires the dark theme",
        ),
        (
            r"page\.layout: stack requires exactly one watch intent",
            "page.layout: stack requires exactly one watch intent",
        ),
        (
            r"page\.watch link id .* is not in the Watch group",
            "a page.watch link id is not in the Watch group",
        ),
        (
            r"page\.featured link id .* is missing",
            "a page.featured link id is missing",
        ),
        (
            r"^must be a date written YYYY-MM-DD",
            "must be a date written YYYY-MM-DD",
        ),
        (
            r"page\.featured is not available with page\.density: compact",
            "page.featured is not available with page.density: compact",
        ),
        (
            r"the Watch group sets no columns",
            "the Watch group sets no columns (its column count is automatic)",
        ),
        (
            r"shows every link, so it takes no spoke",
            "page.density: compact shows every link, so it takes no "
            "spoke, collapsed or style",
        ),
        (
            r"must be plain text with no control characters or edge spaces",
            "must be plain text with no control characters or edge spaces",
        ),
        (
            r"page\.watch links cannot be scheduled",
            "page.watch links cannot be scheduled",
        ),
        (
            r"^the config file is larger than",
            f"the config file is larger than {MAX_CONFIG_BYTES} bytes",
        ),
        (
            r"^the config holds more than \d+ values",
            f"the config holds more than {MAX_CONFIG_NODES} values; "
            "split it or remove entries",
        ),
        (
            r"^the config is nested more than",
            f"the config is nested more than {MAX_CONFIG_DEPTH} levels deep",
        ),
        (
            r"^the config holds more than \d+ characters",
            f"the config holds more than {MAX_CONFIG_SCALAR_CHARS} characters "
            "of text and numbers",
        ),
        (
            r"^a value in the config is longer than",
            f"a value in the config is longer than {MAX_SCALAR_CHARS}",
        ),
        (r"^a mapping key in the config is not text", "a mapping key is not text"),
        (
            r"^the config holds a value of a type",
            "the config holds a value of a type that is not allowed",
        ),
        # The imported-history file (ImportedHistory), same budget wording (#1017).
        (
            r"^the file holds more than \d+ values",
            f"the file holds more than {IMPORTED_BUDGET.nodes} values; "
            "split it or remove entries",
        ),
        (
            r"^the file is larger than",
            f"the file is larger than {MAX_IMPORTED_BYTES} bytes",
        ),
        (
            r"^a value in the file is longer than",
            f"a value in the file is longer than {IMPORTED_BUDGET.scalar_chars}",
        ),
        (
            r"^the file is nested more than",
            f"the file is nested more than {IMPORTED_BUDGET.depth} levels deep",
        ),
        (
            r"^the file holds more than \d+ characters",
            f"the file holds more than {IMPORTED_BUDGET.total_chars} characters "
            "of text and numbers",
        ),
        (r"^a mapping key in the file is not text", "a mapping key is not text"),
        (
            r"^the file holds a value of a type",
            "the file holds a value of a type that is not allowed",
        ),
        (r"^url must start with https://", "url must start with https://"),
        (r"^url must include a host name", "url must include a host name"),
        (r"^url must not contain a user name", "url must not hold a user name"),
        (r"^url must not contain spaces", "url must not hold spaces"),
        (r"^url is (longer|not valid)", "url is not valid"),
        (r"^duplicate id", "an id is used more than once: ids must be unique"),
        (r"^show_until must not be before", "show_until must not be before show_from"),
        (r"^unknown time zone", "unknown time zone"),
        (r"only one live block", "a site may have only one live block"),
        (r"^a live block needs page_layout", "a live block needs page_layout: tabs"),
        (r"^players must list both", "players must list both twitch and kick"),
        (r"^set both channels and events", "set both channels and events, or neither"),
        (r"more than once", "an entry is listed more than once"),
        (
            r"^an internal tab: link cannot be an affiliate link",
            "an internal tab: link cannot be an affiliate link",
        ),
        (
            r"^internal links must use the lowercase scheme",
            "internal links must use the lowercase scheme tab:",
        ),
        (
            r"^internal link must look like",
            "internal link must look like tab:<tab-id> or tab:<tab-id>#<fragment>",
        ),
        (
            r"^a profile card needs tags or a button",
            "a profile card needs tags or a button",
        ),
        (r"^unknown tab ", "unknown tab: use the id of a tab in this file"),
        (r"matches no platforms item", "matches no platforms item"),
        (r"^platform .* has two sources", "a platform has two sources"),
        (
            r"^show_on_hub: false must be keyed by",
            "show_on_hub: false must be keyed by a platform, not an item id",
        ),
        (
            r"^show_on_hub: false needs a kit metric",
            "show_on_hub: false needs a kit metric with source: counts "
            "for the same platform",
        ),
        (
            r"this intent is not allowed on that screen",
            "this intent is not allowed on that screen",
        ),
        (
            r"this intent belongs on a screen",
            "this intent belongs on a screen",
        ),
        (
            r"groups on a screen keep their order",
            "groups on a screen keep their order",
        ),
        (
            r"may appear only once",
            "a tab intent may appear only once",
        ),
        (
            r"must contain 2 to 6 links",
            "a tab must contain 2 to 6 links",
        ),
        (
            r"the Watch group has no style",
            "the Watch group has no style",
        ),
        (
            r"the Watch group cannot be collapsed",
            "the Watch group cannot be collapsed",
        ),
        (
            r"page\.density needs page\.layout: stack",
            "page.density needs page.layout: stack",
        ),
        (
            r"page\.featured needs page\.layout: stack",
            "page.featured needs page.layout: stack",
        ),
        (
            r"page\.live_badges needs page\.layout: stack",
            "page.live_badges needs page.layout: stack",
        ),
        (
            r"spoke needs page\.layout: stack",
            "a spoke needs page.layout: stack",
        ),
        (
            r"page\.featured accepts one link",
            "page.featured accepts one link, not a list",
        ),
        (
            r"icons need creator\.socials",
            "icons need creator.socials",
        ),
        (
            r"an icons group lists no links",
            "an icons group lists no links of its own",
        ),
        (
            r"icons are only for the Follow group",
            "icons are only for the Follow group",
        ),
        (
            r"that path is reserved",
            "that path is reserved; rename the spoke",
        ),
    )
)

# A model-level validator names the setting it means at the front of its message
# (``tabs[0].blocks[0].url: ...``), built from list indexes and setting names by
# code. Such a prefix is printed only when it is made of index numbers and
# names the schema defines; the rest is matched, never copied.
# Validator message -> class code. Used by the sanitizer (the code is the error
# type) and by ``reach-around check``. The first match wins.
# A fixed class code for a validator message, by its fixed prefix. The code is
# the error type of the sanitized error (#1005): a name from the file is never
# carried, only the class.
VALUE_CLASSES_PREFIX: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"^duplicate id: "), "duplicate_id"),
    (re.compile(r"is reserved for the profile card button"), "reserved_id"),
    (re.compile(r"^unknown tab "), "tab_missing"),
)

# Reason classes (#1005). Each code is a literal string below; a validator message
# only selects the code, and no part of the message or the file is ever copied.
# They come before the generic table, so the first match wins.
_REASON_CLASSES: tuple[tuple[str, str], ...] = (
    (r"^hop_label must not be empty", "hop_label_empty"),
    (r"^hop_label must be at most", "hop_label_length"),
    (r"^hop_label must be lower case", "hop_label_case"),
    (r"^hop_label may use only a-z", "hop_label_chars"),
    (r"^hop_label .* is reserved by the collector", "hop_label_reserved"),
    (r"but analytics\.hop_label is not set", "hop_internal_needs_label"),
    (
        r"internal: true needs the link's host to be listed",
        "hop_internal_needs_other_site",
    ),
    (r"the url already has an h query parameter", "hop_h_query_present"),
    (r"an internal site link cannot be an affiliate link", "link_internal_affiliate"),
    (r"a tab: link already stays on this site", "link_internal_tab"),
    (r"an estimate line holds only words", "kit_estimate_chars"),
    (
        r"the analytics row for '[^']*' is listed more than once",
        "kit_analytics_duplicate",
    ),
    (r"source must be at most 200 characters", "redirect_source_length"),
    (r"source must be root-relative", "redirect_source_root"),
    (r"source must not contain a double slash", "redirect_source_double_slash"),
    (r"source must not contain a query or fragment", "redirect_source_query"),
    (
        r"source must not contain '\.' or '\.\.' segments",
        "redirect_source_dot_segments",
    ),
    (r"source must not name a host", "redirect_source_host"),
    (r"source must omit its trailing slash", "redirect_source_trailing_slash"),
    (r"source must use only letters, digits", "redirect_source_chars"),
    (
        r"target must not contain '\.' or '\.\.' segments",
        "redirect_target_dot_segments",
    ),
    (r"target must not start with '//'", "redirect_target_host"),
    (r"is not a root-relative path: start with", "redirect_target_path"),
    (r"conflicts with redirects\.", "redirect_conflict"),
    (
        r"needs privacy\.controller_name and privacy\.contact",
        "privacy_controller_and_contact_missing",
    ),
    (r"needs privacy\.contact when", "privacy_contact_missing"),
    (r"needs privacy\.controller_name when", "privacy_controller_missing"),
    (r"a spoke page needs page\.url for its canonical link", "spoke_page_url_missing"),
    (r"page\.url must be a bare https origin", "page_url_origin"),
    (r"a spoke page's links cannot be featured", "spoke_featured_link"),
    (r"cannot take the path of analytics\.route", "spoke_route_segment"),
    (r"a spoke page has no collapsed or style", "spoke_no_group_style"),
    (r"a spoke page needs at least one link", "spoke_link_count"),
    (r"spoke needs page\.layout: stack", "spoke_layout_stack"),
    (r"the Watch group cannot be a spoke page", "watch_group_spoke"),
    (r"the Watch group cannot be collapsed", "watch_group_collapsed"),
    (r"that path is reserved; rename the spoke tab", "spoke_path_reserved"),
    (
        r"turnstile_site_key requires bot_check to be turnstile or both",
        "turnstile_key_without_beacon",
    ),
    (r"bot_check requires analytics\.beacon_token: true", "bot_check_needs_token"),
    (r"turnstile_site_key must be 16 to 64", "turnstile_key_form"),
    (r"turnstile_beacon conflicts with bot_check", "bot_check_conflict"),
    (
        r"bot_check requires analytics\.page_views or features\.click_tracking",
        "turnstile_needs_protection",
    ),
    (
        r"count_opted_out requires analytics\.page_views or features\.click_tracking",
        "count_opted_out_needs_measurement",
    ),
    (r"fonts\.license needs a custom font file", "font_license_needs_font"),
    # Rules of a model's own validator (#1037): a channel entry, the numbers
    # block and an Instagram source.
    (r"^[a-z]+ does not take [a-z_0-9]+; it takes ", "channel_field_not_taken"),
    (r"^[a-z]+ has a public page: url is required", "channel_url_missing"),
    (r"^[a-z]+ needs at least one figure: ", "channel_no_figure"),
    (
        r"^analytics: true is allowed on at most one [a-z]+ source",
        "numbers_analytics_twice",
    ),
    (r"^fediverse must list at least one source", "numbers_fediverse_empty"),
    (r"^analytics: true needs user_id", "instagram_analytics_user_id"),
    # The kit models (#1044): each rule keeps its own code now that their errors
    # are sanitized.
    (
        r"^reposts and quotes are only available for Threads",
        "kit_recent_post_threads_only",
    ),
    (r"^YouTube recent post figures stay out", "kit_recent_post_youtube"),
    (r"PNG or JPEG image", "kit_pdf_image_format"),
    (r"^the media kit may include at most \d+ images", "kit_pdf_image_count"),
    (r"^male and female gender percentages must total", "kit_gender_total"),
    (r"^(All|Male|Female) age percentages must total", "kit_age_total"),
    (r"^Threads demographics must not include cities", "kit_threads_cities"),
    (r"^YouTube Analytics demographics stay", "kit_youtube_demographics"),
    (r"^figures need a period", "kit_period_needed"),
    (r"^period_end must not be before period_start", "kit_period_order"),
    (r"^the period may be at most", "kit_period_too_long"),
    (r"^as_of must not be before the period ends", "kit_as_of_before_period"),
    (r"^platform must be twitch or kick", "kit_live_platform"),
    (r"^the live row for .* is listed more than once", "kit_live_twice"),
    (r"^show must list each registry key once", "kit_section_keys"),
    (r"^headline must be one of the keys", "kit_section_headline"),
    (r"^the section for .* is listed more than once", "kit_section_twice"),
    (r"^a platform has more than one counts metric", "kit_counts_metric_twice"),
    (r"^show_estimate needs a poll block", "kit_estimate_needs_poll"),
    (r"^peak_ccv must not be below avg_ccv", "kit_peak_below_average"),
    (r"^a metric label is listed more than once", "kit_metric_label_twice"),
)

VALUE_CLASSES: tuple[tuple[re.Pattern[str], str], ...] = (
    VALUE_CLASSES_PREFIX
    + tuple((re.compile(pattern), code) for pattern, code in _REASON_CLASSES)
    + tuple(
        (re.compile(pattern), kind)
        for pattern, kind in (
            (r"^url must start with https://", "url_scheme"),
            (r"^url must include a host name", "url_host"),
            (r"^url must not contain a user name or password", "url_credentials"),
            (r"^url must not contain spaces", "url_chars"),
            (r"^url is (longer|not valid)", "url_invalid"),
            (r"^internal link", "tab_link_form"),
            (r"^an internal tab: link cannot be an affiliate", "tab_link_affiliate"),
            (r"^must be a date written", "date_form"),
            (r"^show_until must not be before", "date_order"),
            (r"^image_alt needs an image", "alt_without_image"),
            (r"^unknown time zone", "timezone"),
            (r"^cutover_date must be 2000", "cutover_early"),
            (r"^cutover_date is too far", "cutover_far"),
            (r"^must not be empty or only whitespace", "empty"),
            (r"^must not start or end with whitespace", "space_edge"),
            (r"^must be plain text", "hidden_chars"),
            (r"^(must be an https URL or|src must be)", "image_source"),
            (r"^(must be a .* path inside|must not be inside a folder)", "image_path"),
            (r"must be a hex color", "color"),
            (r"must be a length", "length"),
            (r"^(font family|third-party font hosts|a font stack)", "font"),
            (r"^html is not allowed", "no_html"),
            (r"^a typed number needs an as_of", "kit_manual_date"),
            (r"^a number read from the counts file", "kit_counts_value"),
            (r"^the kit has gated content", "kit_gate_off"),
            (r"^unlock_link: true is not available", "kit_unlock_link"),
            (r"^the metric .* is listed more than once", "kit_metric_twice"),
            (r"^platform must be a platform name", "kit_platform"),
            (r"show_on_hub: false needs a kit metric", "kit_only_source"),
            (r"show_on_hub: false must be keyed by a platform", "kit_only_item_id"),
            (r"^(must be at most|must not contain|background)", "style_value"),
            (r"^unknown color", "color_name"),
            (r"^(name is required when|name is only used when)", "name_for_kind"),
            (r"^as_of needs a count", "as_of_count"),
            (r"^a typed count needs an as_of", "count_needs_date"),
            (r"^as_of must be 2000-01-01", "as_of_early"),
            (r"^a profile card needs", "profile_card_empty"),
            (r"^site_nav: only one item", "site_nav_current"),
            (r"^site_nav needs header or footer", "site_nav_off"),
            (r"^crypto addresses live on the support page", "support_crypto_in_tab"),
            (r"^the support page takes at most one crypto", "support_crypto_twice"),
            (r"^support blocks can be", "support_blocks"),
            (r"^support coins take no QR", "support_qr"),
            (r"^support text must be plain text", "support_plain"),
            (r"^support text must not contain an address", "support_address_like"),
            (r"^support text takes no links", "support_markup"),
            (r"^a tab uses the id 'support'", "support_tab_id"),
            (r"^(dsn_env|a postgres store)", "db_setting"),
            (r"^address must be 20 to 128", "crypto_address"),
            (r"^address must be one plain", "email_address"),
            (r"^must be 1 to 20 characters", "spelled_address"),
            (r"^note must not contain", "note_address"),
            (r"^item ids are the block id", "platforms_id_long"),
            (r"^channel is not valid", "live_channel"),
            (r"^players must list both", "live_players"),
            (r"^also_on lists a platform", "live_also_on_twice"),
            (
                r"^url must (be on the|not name a port|not contain a backslash)",
                "live_host",
            ),
            (r"^fediverse_note must be", "live_note"),
            (r"^a live block needs page_layout", "live_layout"),
            (r"^a site may have only one live", "live_count"),
            (r"^only the placeholders", "placeholder"),
            (
                r"(sitemap generation|user-agent|allow_all|path prefix|segments|"
                r"^duplicate (path|user-agent))",
                "robots",
            ),
        )
    )
)


def classify_value(reason: str) -> str | None:
    """The class code of a validator message, or None when no class matches."""
    head = reason[:MAX_REASON_SCAN].removeprefix("Value error, ")
    for pattern, code in VALUE_CLASSES:
        if pattern.search(head):
            return code
    return None


_REASON_PATH = re.compile(r"^([a-z_]+(?:\[\d{1,4}\]|\.[a-z_]+)*): ")
MAX_LOCATED_REASONS = 20
MAX_LOCATED_SCAN = 4_000


def _located_reasons(reason: str) -> list[tuple[str, str, str]]:
    """The (path, fixed text, class code) triples of a message that names settings.

    Returns an empty list when the message does not start with a path made of
    schema names and indexes, so an unmatched message prints the generic text.
    """
    head = reason[:MAX_LOCATED_SCAN].removeprefix("Value error, ")
    found: list[tuple[str, str, str]] = []
    for piece in head.split("; ")[:MAX_LOCATED_REASONS]:
        hit = _REASON_PATH.match(piece)
        if hit is None:
            # A continuation (``valid tab ids: ...``) belongs to the piece before.
            continue
        path = hit.group(1)
        names = re.findall(r"[a-z_]+", path)
        if any(name not in schema_field_names() for name in names):
            return []
        setting = piece[hit.end() :]
        text = error_message("value_error", setting)
        if text == _ERROR_TEXT["value_error"]:
            return []
        code = classify_value(setting) or "value_error"
        found.append((path, text, code))
    return found


def error_message(error_type: str, reason: str = "") -> str:
    """The fixed, value-free text for a pydantic error type.

    ``reason`` (a ``value_error``'s message) is only matched, never printed."""
    if error_type == "value_error":
        head = reason[:MAX_REASON_SCAN].removeprefix("Value error, ")
        for pattern, text in _REASONS:
            if pattern.search(head):
                return text
    return _ERROR_TEXT.get(error_type, _UNKNOWN_PROBLEM)


def _where(err: Any) -> str:
    return _dotted(err["loc"], unknown_last=err.get("type") == "extra_forbidden")


def _safe_loc(
    loc: tuple[int | str, ...],
    names: frozenset[str],
    seen: dict[tuple[int | str, ...], list[str]],
) -> tuple[int | str, ...]:
    """A location with every key the schema does not define replaced by a
    placeholder, so a dict key from the file is never copied (#1005).

    The placeholder is ``<key N>``: N counts the different unknown keys met under
    the same parent, from 1, in the order the errors list them (the file's order).
    It tells two unknown keys apart without saying what either was called.
    ``seen`` is shared by every error of one failure.
    """
    out: list[int | str] = []
    for i, part in enumerate(loc):
        if isinstance(part, int) or part in names:
            out.append(part)
            continue
        keys = seen.setdefault(tuple(loc[:i]), [])
        if part not in keys:
            keys.append(part)
        out.append(f"<key {min(keys.index(part) + 1, 999999)}>")
    return tuple(out)


def _path_parts(path: str) -> tuple[int | str, ...]:
    """``tabs[0].url`` as ``("tabs", 0, "url")``; the names are schema names."""
    parts: list[int | str] = []
    for name, index in re.findall(r"([a-z_]+)|\[(\d+)\]", path):
        parts.append(int(index) if index else name)
    return tuple(parts)


REMAINDER_CODE = "unknown_remainder"
REMAINDER_TEXT = "and more problems"


def _fixed_entries(
    kind: str, reason: str
) -> list[tuple[tuple[int | str, ...], str, str]]:
    """The (extra location, fixed text, error type) triples for one pydantic error.

    A validator message that names settings yields one triple per setting; any
    other message yields one triple. The error type is the class code of the
    message when one matches (``VALUE_CLASSES``), else the pydantic type. The
    message is only matched, never copied.
    """
    if kind == "value_error":
        located = _located_reasons(reason)
        if located:
            rows = [(_path_parts(path), text, code) for path, text, code in located]
            pieces = reason[:MAX_LOCATED_SCAN].removeprefix("Value error, ").split("; ")
            if len(pieces) > MAX_LOCATED_REASONS:
                # More settings than the scan reads: the true count is not known.
                rows.append(((), REMAINDER_TEXT, REMAINDER_CODE))
            return rows
        code = classify_value(reason) or kind
        text = error_message("value_error", reason)
        # "tab #N: ..." keeps its position: N is the index of the tab in the list.
        place = re.match(r"^(?:Value error, )?tab #(\d{1,4}): ", reason)
        if place is not None and text != _ERROR_TEXT["value_error"]:
            text = f"tab #{place.group(1)}: {text}"
        return [((), text, code)]
    return [((), error_message(kind), kind)]


# A schema limit that may be printed: the key of an int the model definition sets
# (never a value from the file). Any other context key, and any string, is dropped.
_LIMIT_TEXT: dict[str, tuple[str, str]] = {
    "string_too_long": ("max_length", "is too long: at most {max_length} characters"),
    "string_too_short": (
        "min_length",
        "is too short: at least {min_length} characters",
    ),
    "too_long": ("max_length", "has too many items: at most {max_length}"),
    "too_short": ("min_length", "has too few items: at least {min_length}"),
    "greater_than": ("gt", "is too small: greater than {gt}"),
    "greater_than_equal": ("ge", "is too small: at least {ge}"),
    "less_than": ("lt", "is too large: less than {lt}"),
    "less_than_equal": ("le", "is too large: at most {le}"),
}


# The schema keyword that sets each limit, and the error type it raises.
_LIMIT_KEYWORDS: dict[str, str] = {
    "maxLength": "string_too_long",
    "minLength": "string_too_short",
    "maxItems": "too_long",
    "minItems": "too_short",
    "maximum": "less_than_equal",
    "minimum": "greater_than_equal",
    "exclusiveMaximum": "less_than",
    "exclusiveMinimum": "greater_than",
}


@functools.cache
def _schema_facts() -> tuple[
    dict[tuple[str, str, str], int], dict[tuple[str, str], str]
]:
    """The int limits and string patterns the schema sets, keyed by location.

    A limit is keyed by (error type, owning setting, setting). For the title of a
    tab, the owner is "tabs": the tabs list holds the object that has the title.
    The owner of a root setting is "".
    Read from the schema, never from a raised error. A key that two places give
    different values is left out, so its message prints no number.
    """
    from reach_around.schema import build_schema  # schema imports this module

    root = build_schema()
    defs = root.get("$defs", {}) if isinstance(root, dict) else {}
    limits: dict[tuple[str, str, str], set[int]] = {}
    patterns: dict[tuple[str, str], set[str]] = {}
    visited: set[tuple[str, str]] = set()

    def resolved(prop: dict[Any, Any]) -> dict[Any, Any]:
        """The property with a shared ``$ref`` definition merged in."""
        target = defs.get(str(prop.get("$ref", "")).rsplit("/", 1)[-1], {})
        return {**target, **prop} if isinstance(target, dict) else prop

    def record(prop: dict[Any, Any], owner: str, name: str) -> None:
        facts = resolved(prop)
        for keyword, kind in _LIMIT_KEYWORDS.items():
            value = facts.get(keyword)
            if type(value) is int:
                limits.setdefault((kind, owner, name), set()).add(value)
        pattern = facts.get("pattern")
        if isinstance(pattern, str):
            patterns.setdefault((owner, name), set()).add(pattern)

    def walk(node: object, owner: str) -> None:
        if isinstance(node, dict):
            props = node.get("properties")
            if isinstance(props, dict):
                for name, prop in props.items():
                    if isinstance(name, str) and isinstance(prop, dict):
                        record(prop, owner, name)
                        walk(prop, name)
            ref = node.get("$ref")
            if isinstance(ref, str):
                key = (ref, owner)
                if key not in visited:
                    visited.add(key)
                    target = defs.get(ref.rsplit("/", 1)[-1])
                    walk(target, owner)
            for key, value in node.items():
                if key not in ("properties", "$ref"):
                    walk(value, owner)
        elif isinstance(node, list):
            for value in node:
                walk(value, owner)

    walk(root, "")
    limit_table = {k: next(iter(v)) for k, v in limits.items() if len(v) == 1}
    pattern_table = {k: next(iter(v)) for k, v in patterns.items() if len(v) == 1}
    return limit_table, pattern_table


def _owners(where: tuple[int | str, ...]) -> list[tuple[str, str]]:
    """(owning setting, setting) pairs for a location, nearest owner first.

    A union tag (``section``) in the location is skipped by the search, so the
    setting it holds is still found under the list that holds the object.
    """
    names = [part for part in where if isinstance(part, str)]
    if not names:
        return []
    pairs = [(names[-2] if len(names) >= 2 else "", names[-1])]
    for index in range(len(names) - 2, -1, -1):
        pairs.append((names[index], names[-1]))
    return pairs


def schema_pattern(where: tuple[int | str, ...]) -> str | None:
    """The pattern the schema sets for the setting at ``where``, when it is unique."""
    facts = _schema_facts()[1]
    for pair in _owners(where):
        if pair in facts:
            return facts[pair]
    return None


def _schema_limit(kind: str, where: tuple[int | str, ...]) -> dict[str, int] | None:
    """The one int limit a fixed template for ``kind`` prints, from the schema."""
    spec = _LIMIT_TEXT.get(kind)
    if spec is None:
        return None
    facts = _schema_facts()[0]
    for owner, name in _owners(where):
        value = facts.get((kind, owner, name))
        if value is not None:
            return {spec[0]: value}
    return None


def sanitize_error(exc: ValidationError) -> SanitizedValidationError:
    """The same failure with no rejected value, no raw message and no raw context.

    Every entry keeps its type, a location made of schema names, list indexes and
    a fixed placeholder for any other key, and a fixed message: a constant per
    error type, the fixed sentence a validator message matches, or an int schema
    limit inside a fixed template. Nothing the file wrote is copied. A failure
    with more entries than ``MAX_MATERIALIZED_PROBLEMS`` becomes one entry that
    gives the count. An already sanitized error is returned unchanged.
    """
    if isinstance(exc, SanitizedValidationError):
        return exc
    names = schema_field_names() | _BLOCK_TAGS
    seen: dict[tuple[int | str, ...], list[str]] = {}
    total = exc.error_count()
    rows: list[tuple[tuple[int | str, ...], str, str, dict[str, int] | None]] = []
    if total > MAX_MATERIALIZED_PROBLEMS:
        rows.append(
            (
                (),
                "value_error",
                f"the config has {total} problems, too many to list; "
                "fix the first ones and run the check again",
                None,
            )
        )
    else:
        # No context is built: a limit comes from the schema, never the error.
        for err in exc.errors(
            include_url=False, include_input=False, include_context=False
        ):
            where = _safe_loc(tuple(err["loc"]), names, seen)
            kind = str(err["type"])
            limit = _schema_limit(kind, where)
            if limit is not None:
                rows.append((where, kind, _LIMIT_TEXT[kind][1], limit))
                continue
            if kind == "string_pattern_mismatch":
                # The pattern is a schema constant: it picks the class, never prints.
                shape = (
                    "id_shape"
                    if schema_pattern(where) == _SLUG.pattern
                    else "bad_shape"
                )
                rows.append(
                    (where, shape, error_message("string_pattern_mismatch"), None)
                )
                continue
            for extra, text, code in _fixed_entries(kind, str(err["msg"])):
                rows.append((where + extra, code, text, None))
    lines: list[InitErrorDetails] = []
    for where, kind, text, limit in rows:
        # Constant templates only: a text with a brace would be read as one.
        if limit is None:
            if "{" in text:
                raise ValueError(f"a fixed message has a brace: {kind}")
            error_type = PydanticCustomError(kind, text)
        else:
            error_type = PydanticCustomError(kind, text, limit)
        lines.append({"type": error_type, "loc": where, "input": None})
    return SanitizedValidationError.from_exception_data(exc.title, lines)


def problem_text(exc: ValidationError) -> str:
    """The capped, value-free problem list for a failed site config.

    Sanitizes first, so a raw error handed in here cannot print its own message
    or location. Only the first ``MAX_REPORTED_PROBLEMS`` problems are printed;
    the rest are counted. A ``REMAINDER_CODE`` row marks a message whose settings
    were not all read; it is not a problem, and it makes the tail unnumbered.
    """
    rows = sanitize_error(exc).errors(include_url=False)
    unread = any(err["type"] == REMAINDER_CODE for err in rows)
    problems = [err for err in rows if err["type"] != REMAINDER_CODE]
    printed: list[str] = []
    for err in problems[:MAX_REPORTED_PROBLEMS]:
        where = _dotted(
            tuple(err["loc"]), unknown_last=err["type"] == "extra_forbidden"
        )
        msg = str(err["msg"])
        printed.append(f"{where}: {msg}" if where else msg)
    text = "; ".join(printed)
    extra = len(problems) - len(printed)
    if unread:
        text += "; and more problems"
    elif extra > 0:
        text += f"; and {extra} more problems"
    return text


def validate_site_config(raw: object) -> SiteConfig:
    """The one way a parsed document becomes a ``SiteConfig``.

    Every loader (``load_site_config``, ``reach-around check``) calls this. The
    budget runs from the model's own before-validator, so it also runs for
    ``SiteConfig(**data)`` and ``SiteConfig.model_validate``, and an existing
    instance is refused there (``revalidate_instances="always"``).
    ``model_construct`` skips validation by design and is unsupported for
    external data; a test scans ``src`` for it.
    """
    return SiteConfig.model_validate(raw)


def load_site_config(path: Path) -> SiteConfig:
    """Load and validate ``path``; every failure is a ``ConfigError``."""
    raw = load_yaml(path, max_bytes=MAX_CONFIG_BYTES)
    try:
        return validate_site_config(raw)
    except ValidationError as exc:
        raise ConfigError(str(path), None, problem_text(exc)) from None
