# SPDX-License-Identifier: Apache-2.0
"""Render the static site and the build manifest.

``build_site`` is a short pipeline of small steps: choose what is visible,
gather the static and instance files and give each a content-hashed name (see
``fingerprint``), render every page in memory against those names, check the
output directory is safe, then stage and replace the complete public tree.
"""

from __future__ import annotations

import base64
import json
import os
import re
import secrets
import shutil
import stat
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date
from importlib import resources
from pathlib import Path
from typing import Any, Literal, NamedTuple

from jinja2 import Environment

from reach_around.config.alerts import worker_value as alerts_worker_value
from reach_around.config.blocks import (
    LIVE_PLAYER_ORIGINS,
    Crypto,
    Email,
    Live,
    Platforms,
    Text,
)
from reach_around.config.footer import CREDIT_URL
from reach_around.config.hoplabel import add_hop
from reach_around.config.imported_history import ImportedHistory
from reach_around.config.kit import (
    enforce_display_policy,
    gated_projection,
    policy_fingerprint,
)
from reach_around.config.models import (
    SCREEN_PATHS,
    Block,
    Link,
    Section,
    SiteConfig,
    Tab,
)
from reach_around.config.numbers import (
    Numbers,
    future_typed_dates,
    number_warnings,
    source_platforms,
)
from reach_around.config.page_title import DEFAULT_TEMPLATE, render_template
from reach_around.config.profile_card import MEDIA_KIT_ID
from reach_around.config.robots import Robots
from reach_around.config.tablinks import is_tab_ref, parse_tab_ref
from reach_around.kit.binding import binding_text, make_binding, rows_digest
from reach_around.kit.funnel import (
    FUNNEL_PAGE,
    KitFunnelView,
    check_funnel_page_html,
    load_kit_funnel,
)
from reach_around.site import privacy
from reach_around.site.assets import collect_assets, collect_private_kit_assets
from reach_around.site.beaconframe import (
    FRAME_PAGE as FRAME_PAGE_PATH,
)
from reach_around.site.beaconframe import (
    TURNSTILE_SCRIPT,
    frame_noindex_paths,
    frame_path_extras,
    frame_paths,
)
from reach_around.site.beaconframe import enabled as beacon_frame_on
from reach_around.site.cachepolicy import cache_patterns
from reach_around.site.engine_routes import engine_route_problem
from reach_around.site.fingerprint import AssetMap, fingerprint
from reach_around.site.frames import (
    AMBER_SLOTS,
    BARE_SLOTS,
    SLOT_ART,
    SLOT_SIZES,
    check_frames,
    frame_plan,
)
from reach_around.site.inventory import InventoryEntry, build_inventory
from reach_around.site.kit import (
    GATED_FILE,
    KIT_PAGE,
    POLICY_FILE,
    check_gated_requests,
    check_no_gated_assets,
    check_no_gated_text,
    check_private_root,
    check_roots,
    gate_path_extras,
    has_gated_site_kit,
    has_sponsor_section,
    public_paths,
    render_kit,
    share_url,
    stage_gated,
)
from reach_around.site.overrides import (
    load_custom_css,
    make_environment,
    render_headers,
    warn_about_javascript,
)
from reach_around.site.platforms import platform_rows
from reach_around.site.privacy import (
    collected_items,
    intro_text,
    notice_blocks,
    sets_cookies,
)
from reach_around.site.qr import BORDER as QR_BORDER
from reach_around.site.qr import qr_file_name, qr_matrix, qr_svg
from reach_around.site.redirects import check_rule_limit, render_redirects
from reach_around.site.robots import render_robots
from reach_around.site.supportcheck import (
    check_crypto_group_html,
    check_qr_svg,
    check_support_html,
)
from reach_around.site.theme import preload_fonts, theme_css
from reach_around.site.visibility import visible_blocks
from reach_around.sponsor.price_table import (
    PriceTable,
    build_price_table_for_build,
    build_price_table_from_measures_file,
)


@dataclass(frozen=True)
class BuildManifest:
    """What the build published: visible off-site link id -> destination URL.

    Internal ``tab:`` links are not listed: they are not click-counted.
    """

    links: dict[str, str]
    # Days the Worker keeps a lead: the same config value the privacy page
    # prints. The deploy writes it to the Worker as LEAD_RETENTION_DAYS.
    lead_retention_days: int
    destination_kinds: dict[str, Literal["link", "social_icon"]] = field(
        default_factory=dict
    )
    # The owner alerts choice rendered for the Worker's ALERTS_CONFIG, or None
    # when alerts are off (then the manifest has no such key).
    alerts_config: str | None = None
    # Every published file with its hash, size and cache class (see
    # ``reach_around.site.inventory``); filled in by ``build_site``.
    inventory: dict[str, InventoryEntry] = field(default_factory=dict)
    # Build warnings the caller should show (for example an old kit number).
    warnings: tuple[str, ...] = ()
    # The gated page written by this build, or None when none was (a kit with no
    # gated content removes any old one). Never part of the published site.
    gated_page: Path | None = None


def _links_in(blocks: Iterable[Block]) -> list[Link]:
    links: list[Link] = []
    for block in blocks:
        if isinstance(block, Link):
            links.append(block)
        elif isinstance(block, Section):
            links.extend(block.links)
    return links


def _check_screen_links(config: SiteConfig, shown: list[list[Block]]) -> None:
    """Refuse a visible ``tab:`` link whose screen group was not built (#873).

    A date window can leave a screen group with no visible link, and a screen
    with none is not written. A link to it would be dead, so the build stops.
    The reason is fixed text: no id or value from the config is printed.
    """
    if config.page.layout != "stack":
        return
    built = {
        tab.id
        for tab, blocks in zip(config.tabs, shown, strict=True)
        if tab.screen is not None and _links_in(blocks)
    }
    on_screen = {tab.id for tab in config.tabs if tab.screen is not None}
    urls = [social.url for social in config.creator.socials]
    for blocks in shown:
        for block in blocks:
            if isinstance(block, Platforms):
                urls.extend(entry.url for entry in block.items)
        urls.extend(link.url for link in _links_in(blocks))
    for url in urls:
        if is_tab_ref(url):
            target = parse_tab_ref(url)[0]
            if target in on_screen and target not in built:
                raise ValueError(
                    "a tab: link points at a screen group with no visible link "
                    "(its date windows have ended or not begun), so that screen "
                    "or group is not built; remove the link or widen the window"
                )


def _page_has_frames(config: SiteConfig, blocks: Iterable[Block]) -> bool:
    """Whether a link page has an element that can carry a frame."""
    return bool(_frame_plan(config))


def _has_crypto(blocks: Iterable[Block]) -> bool:
    return any(isinstance(block, Crypto) for block in blocks)


def _has_email(blocks: Iterable[Block]) -> bool:
    return any(isinstance(block, Email) for block in blocks)


def _has_email_script(blocks: Iterable[Block]) -> bool:
    """An email block needs the script unless it opted out of it."""
    return any(
        isinstance(block, Email) and block.reveal != "never_js" for block in blocks
    )


def _has_platforms(blocks: Iterable[Block]) -> bool:
    return any(isinstance(block, Platforms) for block in blocks)


def _has_live(blocks: Iterable[Block]) -> bool:
    return any(isinstance(block, Live) for block in blocks)


# Published only for a site with a crypto block on a page; see ``build_site``.
_CRYPTO_FILES = (Path("static") / "copy.js", Path("static") / "crypto.css")
_PLATFORMS_FILES = (Path("static") / "platforms.css",)
# Published only for a site with a live block; linked from the live page only.
_LIVE_STYLE = Path("static") / "live.css"
# The live script (status badge, click-to-load) goes on every page of such a site.
_LIVE_SCRIPT = Path("static") / "live.js"
# Published only for a site with a kit.
_KIT_STYLE = Path("static") / "kit.css"
_FRAME_STYLE = Path("static") / "frame.css"
_SMART_STACK_STYLE = Path("static") / "smart-stack.css"
# The compact tile grid (#873): published and linked only for page.density: compact.
_SMART_COMPACT_STYLE = Path("static") / "smart-compact.css"
_FRAME_ART_PREFIXES = ("frame-lite", "frame-fa-")


def _frame_plan(config: SiteConfig) -> dict[str, str]:
    theme = config.theme
    overrides = theme.frame_classes.model_dump() if theme.frame_classes else None
    return frame_plan(theme.frame, overrides)


# The display-zone script (#372): linked from the public kit page only.
_ZONE_SCRIPT = Path("static") / "zone.js"
# The copy-link script (#432): linked from the public kit page only, and only
# when that page prints a link.
_COPY_LINK_SCRIPT = Path("static") / "copy-link.js"


# Published only for a site with an email block; the script only if one uses it.
_EMAIL_STYLE = Path("static") / "email.css"
_EMAIL_SCRIPT = Path("static") / "email.js"


_SUPPORT_PATH = Path("support") / "index.html"


def _page_path(tab_index: int, tab: Tab) -> Path:
    if tab_index == 0:
        return Path("index.html")
    return Path(tab.id) / "index.html"


def _screens(config: SiteConfig, shown: list[list[Block]] | None = None) -> list[str]:
    """The extra compact screens that hold a group, in tab-bar order (#873).

    With ``shown`` (the blocks left after the date windows) a screen with no
    visible link is left out: no page, no tab in the bar.
    """
    used = {
        tab.screen
        for i, tab in enumerate(config.tabs)
        if tab.screen is not None and (shown is None or _links_in(shown[i]))
    }
    return [name for name in SCREEN_PATHS if name in used]


def _page_paths(
    config: SiteConfig,
    with_kit: bool = True,
    *,
    has_price_table: bool = False,
    has_funnel_page: bool = False,
) -> set[Path]:
    """Every HTML file the build writes (``with_kit`` adds the kit's pages)."""
    if config.page.layout == "stack":
        pages = {Path("index.html")}
        pages |= {Path(tab.id) / "index.html" for tab in config.tabs if tab.spoke}
        pages |= {Path(name) / "index.html" for name in _screens(config)}
    elif config.page_layout == "sections":
        pages = {Path("index.html")}
    else:
        pages = {_page_path(i, tab) for i, tab in enumerate(config.tabs)}
    pages |= {Path("privacy") / "index.html", Path("404.html")}
    helper = frame_paths(config)
    if pages & helper:
        raise ValueError(
            "a tab would take the path /e-frame/, which the bot check's helper "
            "page uses; rename the tab (its id must not be 'e-frame')"
        )
    pages |= helper
    return (
        pages
        | public_paths(
            config,
            has_price_table=has_price_table,
            has_funnel_page=has_funnel_page,
        )
        if with_kit
        else pages
    )


def _asset_url(assets: AssetMap) -> Callable[[str, str], str]:
    """``asset_url(value, root)``: a local file's hashed URL, a remote one as is.

    Config values such as an avatar may be an https URL or a path inside the
    instance; a template calls this and does not care which.
    """

    def asset_url(value: str, root: str) -> str:
        if ":" in value or value.startswith("//"):
            return value
        return root + assets(value)

    return asset_url


def _absolute_asset_url(
    config: SiteConfig, assets: AssetMap
) -> Callable[[str | None], str | None]:
    """Return an absolute same-origin URL for a configured local asset."""

    def asset_url(value: str | None) -> str | None:
        if value is None or config.page.url is None:
            return None
        return f"{config.page.url}/{assets(value)}"

    return asset_url


def _private_asset_url(files: Mapping[str, bytes]) -> Callable[[str], str]:
    """Return an embedded URL for an owner-only kit asset."""

    def asset_url(value: str) -> str:
        data = files[value]
        mime = "image/png" if value.lower().endswith(".png") else "image/jpeg"
        return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"

    return asset_url


def _font_preloads(
    config: SiteConfig, assets: AssetMap
) -> Callable[[str], list[dict[str, str]]]:
    """``font_preloads(root)``: the head preload links for this site's fonts."""
    fonts = preload_fonts(config.theme)

    def font_preloads(root: str) -> list[dict[str, str]]:
        return [{"href": root + assets(path), "type": mime} for path, mime in fonts]

    return font_preloads


def _nav(config: SiteConfig, current: int, root: str) -> list[dict[str, Any]]:
    if config.page.layout == "stack" or config.page_layout == "sections":
        return []  # one page: no tab bar, the sections are on the page
    return [
        {
            "title": tab.title,
            "href": root if i == 0 else f"{root}{tab.id}/",
            "current": i == current,
            "live": _has_live(tab.blocks),
        }
        for i, tab in enumerate(config.tabs)
    ]


def _link_href(config: SiteConfig) -> Callable[[Any], str]:
    """The address a link is written with: its url, plus ``h=<label>`` if internal.

    Only a link the owner marked ``internal`` gets the hop (#593); the config
    check has already tied it to a listed site of the owner's and refused an
    existing ``h``, and ``add_hop`` judges the label again at the point of use.
    """
    label = config.analytics.hop_label

    def href(link: Any) -> str:
        url = str(link.url)
        if getattr(link, "internal", False) is True and label is not None:
            return add_hop(url, label)
        return url

    return href


def _internal_href(
    config: SiteConfig, root: str, shown: list[list[Block]] | None = None
) -> Callable[[str], str]:
    """Resolve ``tab:<id>[#fragment]`` to the tab's path as seen from a page.

    ``root`` is what the nav uses for the first tab ("./" or "../"); the other
    tabs live at ``<prefix><id>/``. The config was validated at load, so every
    id is known.
    """
    if config.page.layout == "stack":
        base = "" if root == "./" else root
        spokes = {tab.id for tab in config.tabs if tab.spoke}
        homes = {
            tab.id: (
                f"{base}{tab.id}/"
                if tab.spoke
                else root
                if tab.intent == "watch"
                else f"{base}{tab.screen}/#group-{tab.intent}"
                if tab.screen
                else f"{base}#group-{tab.intent}"
            )
            for tab in config.tabs
        }

        def stack_href(url: str) -> str:
            tab_id, fragment = parse_tab_ref(url)
            if tab_id in spokes:
                return (
                    homes[tab_id] if fragment is None else f"{homes[tab_id]}#{fragment}"
                )
            if fragment is not None:
                return f"{base}#{fragment}"
            return homes[tab_id]

        return stack_href
    if config.page_layout == "sections":
        return _section_href(config, root, shown)
    prefix = "" if root == "./" else root
    homes = {
        tab.id: (root if i == 0 else f"{prefix}{tab.id}/")
        for i, tab in enumerate(config.tabs)
    }

    def href(url: str) -> str:
        tab_id, fragment = parse_tab_ref(url)
        return homes[tab_id] if fragment is None else f"{homes[tab_id]}#{fragment}"

    return href


def _section_href(
    config: SiteConfig, root: str, shown: list[list[Block]] | None
) -> Callable[[str], str]:
    """``tab:`` links on the single page: the first tab is the page, the rest are
    sections reached by fragment. A browser opens a closed ``<details>`` that
    holds the fragment's target, so the link works without script.

    ``root`` is the home page as seen from the current page ("./" on the page
    itself, "../" on the privacy page, "/" on the 404 page), so a fragment keeps
    that prefix off the home page. A tab with nothing to show has no section; a
    link to it goes to the page itself rather than to a missing id."""
    first = config.tabs[0].id
    omitted = (
        set()
        if shown is None
        else {
            t.id
            for t, blocks in zip(config.tabs[1:], shown[1:], strict=True)
            if not blocks
        }
    )
    prefix = "" if root == "./" else root

    def href(url: str) -> str:
        tab_id, fragment = parse_tab_ref(url)
        if fragment is not None:
            return f"{prefix}#{fragment}"
        if tab_id == first or tab_id in omitted:
            return root
        return f"{prefix}#{tab_id}"

    return href


def _sections(config: SiteConfig, shown: list[list[Block]]) -> list[dict[str, Any]]:
    """The collapsible sections of the single page: every tab after the first
    that still has something to show. The first of them is open unless a tab
    says otherwise with ``open``."""
    out: list[dict[str, Any]] = []
    for tab, blocks in zip(config.tabs[1:], shown[1:], strict=True):
        if not blocks:
            continue
        opened = tab.open if tab.open is not None else not out
        out.append({"tab": tab, "blocks": blocks, "open": opened})
    return out


def page_title(
    config: SiteConfig, tab_name: str, *, home: bool, own: str | None
) -> str:
    """Text for <title>: per-tab override, else the template, else the defaults."""
    if own is not None:
        return own
    creator = config.creator
    template = config.title_template
    if template is None:
        if creator.title is None:
            template = DEFAULT_TEMPLATE
        elif home:
            return creator.title
        else:
            template = "{tab} - {site}"
    return render_template(
        template,
        tab=tab_name,
        creator=creator.name,
        site=creator.title or creator.name,
    )


def _profile_card(config: SiteConfig) -> dict[str, Any] | None:
    card = config.profile_card
    if card is None:
        return None
    return {
        "title": card.title or config.creator.name,
        "tags": card.tags,
        "button": card.button,
        "button_id": MEDIA_KIT_ID,
    }


def _render_page(
    env: Environment,
    config: SiteConfig,
    index: int,
    blocks: Sequence[Block],
    custom_css: bool,
) -> str:
    tab = config.tabs[index]
    root = "" if index == 0 else "../"
    has_affiliate = any(link.affiliate for link in _links_in(blocks))
    return env.get_template("tab.html").render(
        shareable=True,
        creator=config.creator,
        tab=tab,
        blocks=blocks,
        nav=_nav(config, index, root or "./"),
        tab_href=_internal_href(config, root or "./"),
        root=root,
        page_title=page_title(config, tab.title, home=index == 0, own=tab.page_title),
        canonical=_canonical(config, "" if index == 0 else f"{tab.id}/"),
        disclosure=_disclosure_line(config),
        show_disclosure=_show_disclosure(config, has_affiliate),
        show_cookie_banner=sets_cookies(config),
        click_tracking=config.features.click_tracking,
        footer_credit=config.footer.credit,
        footer_credit_text=config.footer.text,
        footer_credit_url=CREDIT_URL,
        page_views=config.analytics.page_views,
        count_opted_out=config.analytics.count_opted_out,
        beacon_frame=beacon_frame_on(config),
        bot_check=config.analytics.bot_check,
        page_id=tab.id,
        view_route=config.analytics.route,
        beacon_token=config.analytics.beacon_token,
        has_crypto=_has_crypto(blocks),
        has_email=_has_email(blocks),
        has_email_script=_has_email_script(blocks),
        has_platforms=_has_platforms(blocks),
        has_live=_has_live(blocks),
        wide=_has_live(blocks),
        profile_card=_profile_card(config),
        cookie_text=intro_text(config),
        custom_css=custom_css,
        page_frames=_page_has_frames(config, blocks),
    )


def _disclosure_line(config: SiteConfig) -> str:
    return config.disclosure.line if config.disclosure else ""


def _show_disclosure(config: SiteConfig, has_affiliate: bool) -> bool:
    return config.disclosure is not None and config.disclosure.visible(has_affiliate)


def _render_sections_page(
    env: Environment,
    config: SiteConfig,
    shown: list[list[Block]],
    custom_css: bool,
) -> str:
    """The single page of ``page_layout: sections``."""
    tab = config.tabs[0]
    every = [block for blocks in shown for block in blocks]
    return env.get_template("sections.html").render(
        shareable=True,
        creator=config.creator,
        tab=tab,
        blocks=shown[0],
        sections=_sections(config, shown),
        nav=[],
        tab_href=_internal_href(config, "./", shown),
        root="",
        page_title=page_title(config, tab.title, home=True, own=tab.page_title),
        canonical=_canonical(config, ""),
        disclosure=_disclosure_line(config),
        show_disclosure=_show_disclosure(
            config, any(link.affiliate for link in _links_in(every))
        ),
        show_cookie_banner=sets_cookies(config),
        click_tracking=config.features.click_tracking,
        footer_credit=config.footer.credit,
        footer_credit_text=config.footer.text,
        footer_credit_url=CREDIT_URL,
        page_views=config.analytics.page_views,
        count_opted_out=config.analytics.count_opted_out,
        beacon_frame=beacon_frame_on(config),
        bot_check=config.analytics.bot_check,
        page_id=tab.id,
        view_route=config.analytics.route,
        beacon_token=config.analytics.beacon_token,
        has_crypto=_has_crypto(every),
        has_email=_has_email(every),
        has_email_script=_has_email_script(every),
        has_platforms=_has_platforms(every),
        profile_card=_profile_card(config),
        cookie_text=intro_text(config),
        custom_css=custom_css,
        page_frames=_page_has_frames(config, every),
    )


def _canonical(config: SiteConfig, path: str) -> str | None:
    """The canonical URL for ``path`` when the site origin is configured."""
    if config.page.url is None:
        return None
    return f"{config.page.url}/{path}"


def _render_spoke_page(
    env: Environment,
    config: SiteConfig,
    index: int,
    blocks: Sequence[Block],
    custom_css: bool,
) -> str:
    """A stack tab drawn as its own page at ``/<id>/``."""
    tab = config.tabs[index]
    has_affiliate = any(link.affiliate for link in _links_in(blocks))
    return env.get_template("spoke.html").render(
        shareable=True,
        creator=config.creator,
        tab=tab,
        blocks=blocks,
        nav=[],
        tab_href=_internal_href(config, "../"),
        root="../",
        page_title=page_title(config, tab.title, home=False, own=tab.page_title),
        canonical=_canonical(config, f"{tab.id}/"),
        disclosure=_disclosure_line(config),
        show_disclosure=_show_disclosure(config, has_affiliate),
        show_cookie_banner=sets_cookies(config),
        click_tracking=config.features.click_tracking,
        footer_credit=config.footer.credit,
        footer_credit_text=config.footer.text,
        footer_credit_url=CREDIT_URL,
        page_views=config.analytics.page_views,
        count_opted_out=config.analytics.count_opted_out,
        beacon_frame=beacon_frame_on(config),
        bot_check=config.analytics.bot_check,
        page_id=tab.id,
        view_route=config.analytics.route,
        beacon_token=config.analytics.beacon_token,
        has_crypto=False,
        has_email=False,
        has_email_script=False,
        has_platforms=False,
        has_live=False,
        has_live_script=False,
        profile_card=_profile_card(config),
        cookie_text=intro_text(config),
        custom_css=custom_css,
        page_frames=_page_has_frames(config, blocks),
    )


def _tile(link: Link) -> Link:
    """A link as a compact tile: no subtitle."""
    return link.model_copy(update={"subtitle": None})


def _render_smart_stack_page(
    env: Environment,
    config: SiteConfig,
    shown: list[list[Block]],
    custom_css: bool,
    today: date,
    screen: str | None = None,
) -> str:
    """Render the production smart stack: the home page, or one compact screen.

    ``screen`` is ``None`` for the home page. With ``page.density: compact`` a
    group may sit on its own screen (``/support/``, ``/contact/``, #873); the
    home page then holds the groups with no screen and a tab bar links them.
    """
    # The home page draws only the groups that are not spokes (those get one
    # card each), and a spoke's links cannot be featured (checked at load).
    # A screen page draws only its own groups; the home page leaves them out.
    every = [
        block
        for tab, blocks in zip(config.tabs, shown, strict=True)
        if not tab.spoke and tab.screen == screen
        for block in blocks
    ]
    links = {link.id: link for link in _links_in(every)}
    compact = config.page.density == "compact"

    def shape(blocks: list[Block]) -> list[Link]:
        # Tiles carry a mark and a label only (#873); a subtitle would not fit.
        return [_tile(link) if compact else link for link in _links_in(blocks)]

    groups = [
        {"tab": tab, "links": [] if tab.spoke else shape(blocks)}
        for tab, blocks in zip(config.tabs, shown, strict=True)
        if tab.intent != "watch" and tab.screen == screen
    ]
    if compact:
        # A group whose links are all outside their show_from / show_until window
        # today has nothing to show: drop it, heading and all (#873).
        groups = [item for item in groups if item["links"]]
    watch_all = (
        [
            link
            for tab, blocks in zip(config.tabs, shown, strict=True)
            if tab.intent == "watch"
            for link in shape(blocks)
        ]
        if compact and screen is None
        else []
    )
    tab = config.tabs[0]
    names = _screens(config, shown)
    screen_nav = (
        [
            {
                "title": title,
                "href": ("./" if screen is None else "../")
                if name is None
                else (f"{name}/" if screen is None else f"../{name}/"),
                "current": name == screen,
            }
            for name, title in [(None, "Links"), *((n, n.title()) for n in names)]
        ]
        if names
        else []
    )
    pick = config.page.featured
    featured = None
    if (
        pick is not None
        and pick.link in links
        and (pick.show_from is None or today >= pick.show_from)
        and (pick.show_until is None or today <= pick.show_until)
    ):
        featured = {"link": links[pick.link], "kicker": pick.kicker}
    root = "" if screen is None else "../"
    html = env.get_template("smart_stack.html").render(
        shareable=True,
        compact=compact,
        screen=screen,
        screen_nav=screen_nav,
        smart_compact=compact,
        watch_all=watch_all,
        watch_columns=next(t.columns for t in config.tabs if t.intent == "watch"),
        featured=featured,
        creator=config.creator,
        tab=tab,
        watch_title=next(t.title for t in config.tabs if t.intent == "watch"),
        blocks=every,
        groups=groups,
        watch=[links[ident] for ident in config.page.watch] if screen is None else [],
        page=config.page,
        nav=[],
        tab_href=_internal_href(config, "./" if screen is None else "../", shown),
        root=root,
        page_title=(
            page_title(config, tab.title, home=True, own=tab.page_title)
            if screen is None
            else page_title(config, screen.title(), home=False, own=None)
        ),
        disclosure=_disclosure_line(config),
        show_disclosure=_show_disclosure(
            config, any(link.affiliate for link in _links_in(every))
        ),
        show_cookie_banner=sets_cookies(config),
        click_tracking=config.features.click_tracking,
        footer_credit=config.footer.credit,
        footer_credit_text=config.footer.text,
        footer_credit_url=CREDIT_URL,
        page_views=config.analytics.page_views,
        count_opted_out=config.analytics.count_opted_out,
        beacon_frame=beacon_frame_on(config),
        bot_check=config.analytics.bot_check,
        page_id=tab.id if screen is None else screen,
        view_route=config.analytics.route,
        beacon_token=config.analytics.beacon_token,
        has_crypto=False,
        has_email=False,
        has_email_script=False,
        has_platforms=False,
        has_live=False,
        has_live_script=config.page.live_badges and screen is None,
        canonical=_canonical(config, "" if screen is None else f"{screen}/"),
        smart_stack=True,
        profile_card=_profile_card(config),
        cookie_text=intro_text(config),
        custom_css=custom_css,
        page_frames=_page_has_frames(config, every),
    )
    if screen == "support":
        check_crypto_group_html(html)
    return html


def _paragraphs(text: str) -> list[list[str]]:
    """Support text as paragraphs of lines: split on blank lines, nothing else read.

    The page escapes every line; no emphasis, link, code or list is interpreted.
    """
    return [
        [line for line in para.split("\n")]
        for para in re.split(r"\n[ ]*\n", text.strip("\n"))
        if para.strip()
    ]


def _support_path_extras(config: SiteConfig) -> dict[str, dict[str, list[str]]]:
    """A narrow policy for ``/support/``: images from this site only."""
    if config.support is None:
        return {}
    # The directory, its index file and everything under it, so no alias of the
    # page falls back to the site-wide image rule.
    policy = {"replace:img-src": ["'self'"]}
    return {
        path: dict(policy)
        for path in ("/support/", "/support/index.html", "/support/*")
    }


def _chrome_urls(config: SiteConfig) -> set[str]:
    """The outside URLs the page chrome may show, taken from the config."""
    urls = {social.url for social in config.creator.socials}
    for own in (
        config.creator.avatar,
        config.creator.favicon,
        config.creator.share_image,
        config.creator.apple_touch_icon,
    ):
        if own:
            urls.add(own)
    if config.site_nav is not None:
        urls.update(item.url for item in config.site_nav.items)
    if config.profile_card is not None and config.profile_card.button is not None:
        urls.add(config.profile_card.button.url)
    urls.add(CREDIT_URL)
    return urls


def _support_environment(env: Environment) -> Environment:
    """A template environment for the support page that loads packaged templates only.

    Owner template overrides are not read for this page or for anything it
    includes (the base page, header, footer and blocks): the page shows payment
    instructions, so what renders it is the engine's own code. The build
    globals (asset names, frames and so on) are carried over.
    """
    packaged = make_environment(None)
    packaged.globals.update(env.globals)
    return packaged


_QR_PIXELS = 4  # drawn pixels per module; the page CSS scales it to fit


class _QrFile(NamedTuple):
    name: str
    size: int
    svg: str


def _support_qr(config: SiteConfig, blocks: Sequence[Block]) -> dict[str, _QrFile]:
    """For each support coin: element id -> its QR file.

    Empty unless ``support.qr`` is on. The SVG is made from the validated
    address string alone, then checked against it, so a file can never carry
    a different payload than the address printed beside it.
    """
    if config.support is None or not config.support.qr:
        return {}
    found: dict[str, _QrFile] = {}
    n = 0
    for block in blocks:
        if not isinstance(block, Crypto):
            continue
        for i, coin in enumerate(block.coins, start=1):
            n += 1
            svg = qr_svg(coin.address)
            check_qr_svg(svg, coin.address)
            modules = len(qr_matrix(coin.address)) + 2 * QR_BORDER
            found[f"{block.id}-addr-{i}"] = _QrFile(
                qr_file_name(n, svg), modules * _QR_PIXELS, svg
            )
    return found


def _render_support(
    env: Environment,
    config: SiteConfig,
    shown: list[list[Block]],
    blocks: Sequence[Block],
    custom_css: bool,
) -> str:
    """The support page: the config's heading, intro and blocks at ``/support/``."""
    support = config.support
    # Fixed order whatever the config order: the one crypto block first, then
    # the other blocks, so no prose can come before the payment instruction.
    blocks = sorted(blocks, key=lambda block: not isinstance(block, Crypto))
    if support is None:
        raise ValueError("the config has no support page")
    qr = _support_qr(config, blocks)
    html = env.get_template("support.html").render(
        creator=config.creator,
        support=support,
        blocks=blocks,
        support_qr={ident: {"name": f.name, "size": f.size} for ident, f in qr.items()},
        support_text={
            block.id: _paragraphs(block.markdown)
            for block in blocks
            if isinstance(block, Text)
        },
        nav=_nav(config, -1, "../"),
        tab_href=_internal_href(config, "../", shown),
        root="../",
        page_title=page_title(config, support.title, home=False, own=None),
        disclosure=_disclosure_line(config),
        show_disclosure=_show_disclosure(config, False),
        show_cookie_banner=sets_cookies(config),
        click_tracking=config.features.click_tracking,
        footer_credit=config.footer.credit,
        footer_credit_text=config.footer.text,
        footer_credit_url=CREDIT_URL,
        page_views=False,
        count_opted_out=config.analytics.count_opted_out,
        has_crypto=_has_crypto(blocks),
        has_email=False,
        has_email_script=False,
        has_platforms=False,
        profile_card=_profile_card(config),
        single_page=config.page_layout == "sections" or config.page.layout == "stack",
        cookie_text=intro_text(config),
        # The owner's custom stylesheet is not loaded here: it could restyle
        # what the page shows as an address.
        custom_css=False,
        has_live=False,
        has_live_script=False,
        page_frames=_page_has_frames(config, blocks),
    )
    check_support_html(
        html,
        [
            coin.address
            for block in blocks
            if isinstance(block, Crypto)
            for coin in block.coins
        ],
        _chrome_urls(config),
        [
            qr[f"{block.id}-addr-{i}"].name if qr else None
            for block in blocks
            if isinstance(block, Crypto)
            for i, _ in enumerate(block.coins, start=1)
        ],
    )
    return html


def _render_privacy(
    env: Environment,
    config: SiteConfig,
    shown: list[list[Block]],
    custom_css: bool,
) -> str:
    return env.get_template("privacy.html").render(
        creator=config.creator,
        nav=_nav(config, -1, "../"),
        tab_href=_internal_href(config, "../", shown),
        root="../",
        page_title=page_title(config, "Privacy", home=False, own=None),
        disclosure=_disclosure_line(config),
        show_disclosure=_show_disclosure(config, False),
        show_cookie_banner=False,
        click_tracking=config.features.click_tracking,
        footer_credit=config.footer.credit,
        footer_credit_text=config.footer.text,
        footer_credit_url=CREDIT_URL,
        page_views=False,
        count_opted_out=config.analytics.count_opted_out,
        has_crypto=False,
        has_email=False,
        has_email_script=False,
        has_platforms=False,
        profile_card=_profile_card(config),
        single_page=config.page_layout == "sections",
        intro=intro_text(config),
        items=collected_items(config),
        notice=notice_blocks(config),
        contact=config.privacy.contact,
        custom_css=custom_css,
    )


def _render_not_found(
    env: Environment,
    config: SiteConfig,
    shown: list[list[Block]],
    custom_css: bool,
) -> str:
    """The 404 page.

    Hosts serve it at arbitrary depths (``/a/b/c``), so unlike every other page
    its asset and nav links are root-relative (``root="/"``). It never loads
    click.js and carries ``noindex``.
    """
    return env.get_template("404.html").render(
        creator=config.creator,
        nav=_nav(config, -1, "/"),
        tab_href=_internal_href(config, "/", shown),
        root="/",
        page_title=page_title(config, "Not found", home=False, own=None),
        disclosure=_disclosure_line(config),
        show_disclosure=_show_disclosure(config, False),
        show_cookie_banner=sets_cookies(config),
        click_tracking=False,
        footer_credit=config.footer.credit,
        footer_credit_text=config.footer.text,
        footer_credit_url=CREDIT_URL,
        page_views=False,
        count_opted_out=config.analytics.count_opted_out,
        has_crypto=False,
        has_email=False,
        has_email_script=False,
        has_live_script=False,
        has_platforms=False,
        noindex=True,
        profile_card=_profile_card(config),
        cookie_text=intro_text(config),
        custom_css=custom_css,
    )


def _is_remote(value: str) -> bool:
    return ":" in value or value.startswith("//")


def _kit_base(
    config: SiteConfig,
    shown: list[list[Block]],
    custom_css: bool,
    *,
    local_theme_css: bool = False,
) -> Callable[[str, str, bool], dict[str, Any]]:
    """The context shared by the kit pages: ``base(root, tab_name)``.

    ``root`` is ``../``, ``../../`` or (for the gated page, which the Worker
    serves at any depth) ``/``. No script, no click or view tracking and no
    profile card: the kit pages carry none of them.
    """

    def base(root: str, tab_name: str, gated: bool) -> dict[str, Any]:
        creator = config.creator
        if gated and creator.avatar is not None and _is_remote(creator.avatar):
            # The gated page makes no third-party request: a remote avatar is
            # left out there (the public pages keep it, like every other page).
            creator = creator.model_copy(update={"avatar": None})
        return {
            "creator": creator,
            "nav": _nav(config, -1, root),
            "tab_href": _internal_href(config, root, shown),
            "page_title": page_title(config, tab_name, home=False, own=None),
            "disclosure": config.disclosure,
            "show_disclosure": False,
            "show_cookie_banner": sets_cookies(config),
            "click_tracking": False,
            "footer_credit": config.footer.credit,
            "footer_credit_text": config.footer.text,
            "footer_credit_url": CREDIT_URL,
            "page_views": False,
            "has_crypto": False,
            "has_email": False,
            "has_email_script": False,
            "has_live_script": False,
            "has_platforms": False,
            "has_kit": True,
            "skip_label": "Skip to the kit",
            "profile_card": None,
            "cookie_text": intro_text(config),
            "custom_css": custom_css,
            "theme_stylesheet": (
                "static/theme-local.css"
                if gated and local_theme_css
                else "static/theme.css"
            ),
        }

    return base


def _live_path_extras(
    config: SiteConfig, shown: list[list[Block]]
) -> dict[str, dict[str, list[str]]]:
    """The CSP extra for the live page: ``frame-src`` for the two player origins.

    Only the path of a tab that shows a live block gets it, and only that one
    directive; every other page keeps the site-wide policy.
    """
    origins = [LIVE_PLAYER_ORIGINS[name] for name in sorted(LIVE_PLAYER_ORIGINS)]
    extras: dict[str, dict[str, list[str]]] = {}
    for i, (tab, blocks) in enumerate(zip(config.tabs, shown, strict=True)):
        if _has_live(blocks):
            extras["/" if i == 0 else f"/{tab.id}/"] = {"frame-src": origins}
    return extras


def _render_pages(
    env: Environment,
    config: SiteConfig,
    shown: list[list[Block]],
    support_blocks: Sequence[Block],
    custom_css: bool,
    today: date,
) -> dict[Path, str]:
    if config.page.layout == "stack":
        pages = {
            Path("index.html"): _render_smart_stack_page(
                env, config, shown, custom_css, today
            )
        }
        for i, tab in enumerate(config.tabs):
            if tab.spoke:
                pages[Path(tab.id) / "index.html"] = _render_spoke_page(
                    env, config, i, shown[i], custom_css
                )
        for name in _screens(config, shown):
            pages[Path(name) / "index.html"] = _render_smart_stack_page(
                env, config, shown, custom_css, today, screen=name
            )
    elif config.page_layout == "sections":
        pages = {
            Path("index.html"): _render_sections_page(env, config, shown, custom_css)
        }
    else:
        pages = {
            _page_path(i, tab): _render_page(env, config, i, shown[i], custom_css)
            for i, tab in enumerate(config.tabs)
        }
    pages[Path("privacy") / "index.html"] = _render_privacy(
        env, config, shown, custom_css
    )
    if config.support is not None:
        pages[_SUPPORT_PATH] = _render_support(
            _support_environment(env), config, shown, support_blocks, custom_css
        )
    pages[Path("404.html")] = _render_not_found(env, config, shown, custom_css)
    return pages


def _manifest(config: SiteConfig, shown: list[list[Block]]) -> BuildManifest:
    links = {
        link.id: link.url
        for blocks in shown
        for link in _links_in(blocks)
        if not is_tab_ref(link.url)
    }
    destination_kinds: dict[str, Literal["link", "social_icon"]] = {
        ident: "link" for ident in links
    }
    for blocks in shown:
        for block in blocks:
            if isinstance(block, Platforms):
                links.update(
                    (ident, entry.url)
                    for ident, entry in zip(block.item_ids, block.items, strict=True)
                    if not is_tab_ref(entry.url)
                )
                destination_kinds.update(
                    (ident, "social_icon")
                    for ident, entry in zip(block.item_ids, block.items, strict=True)
                    if not is_tab_ref(entry.url)
                )
    card = config.profile_card
    if card is not None and card.button is not None:
        links[MEDIA_KIT_ID] = card.button.url
        destination_kinds[MEDIA_KIT_ID] = "link"
    return BuildManifest(
        links=links,
        destination_kinds=destination_kinds,
        lead_retention_days=config.privacy.lead_retention_days,
        alerts_config=alerts_worker_value(config.alerts),
    )


def manifest_json(manifest: BuildManifest) -> str:
    """The manifest file text. It is never written into the published site."""
    destination_kinds = manifest.destination_kinds or {
        ident: "link" for ident in manifest.links
    }
    body: dict[str, object] = {
        "destination_kinds": destination_kinds,
        "links": manifest.links,
        "lead_retention_days": manifest.lead_retention_days,
    }
    if manifest.alerts_config is not None:
        body["alerts_config"] = manifest.alerts_config
    return json.dumps(body, sort_keys=True, indent=2) + "\n"


# Packaged subfolders of static/ and the file endings each one publishes.
_STATIC_FOLDERS: dict[str, tuple[str, ...]] = {
    "icons": (".svg",),
    "fonts": (".woff2", "OFL.txt"),
}


def _static_files() -> dict[Path, bytes]:
    root = resources.files("reach_around.site") / "static"
    files: dict[Path, bytes] = {}
    for item in sorted(root.iterdir(), key=lambda i: i.name):
        if item.is_file():
            files[Path("static") / item.name] = item.read_bytes()
        elif item.name in _STATIC_FOLDERS:
            wanted = _STATIC_FOLDERS[item.name]
            for child in sorted(item.iterdir(), key=lambda i: i.name):
                if child.is_file() and child.name.endswith(wanted):
                    files[Path("static") / item.name / child.name] = child.read_bytes()
    return files


def _check_out_dir(out_dir: Path, protect: Iterable[Path]) -> Path:
    """Return the resolved ``out_dir``, or raise if emptying it is unsafe."""
    if out_dir.is_symlink():
        raise ValueError(f"output path {out_dir} is a symlink")
    out = Path(os.path.abspath(out_dir))
    if out.exists() and not out.is_dir():
        raise ValueError(f"output path {out_dir} is not a directory")
    resolved_out = out.resolve()
    for path in protect:
        resolved = path.resolve()
        if resolved_out == resolved or resolved_out in resolved.parents:
            raise ValueError(
                f"output directory {out_dir} is the config directory or a parent "
                f"of the config file {path}; choose a separate directory"
            )
    if resolved_out == Path(out.anchor) or resolved_out in Path.cwd().resolve().parents:
        raise ValueError(
            f"output directory {out_dir} is the working directory or a parent of it"
        )
    return out


def _write(out: Path, files: dict[Path, bytes]) -> None:
    for rel, data in sorted(files.items()):
        target = out / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())


def _empty(directory: Path) -> None:
    for child in directory.iterdir():
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()


def _sync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _publish(
    out: Path, files: dict[Path, bytes], validate: Callable[[dict[Path, bytes]], None]
) -> None:
    parent = Path(os.path.abspath(out.parent))
    component = Path(parent.anchor)
    for part in ("", *parent.parts[1:]):
        if part:
            component /= part
        try:
            info = component.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode):
            raise ValueError(f"output parent component {component} is a symlink")
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"output parent component {component} is not a directory")
    parent.mkdir(parents=True, exist_ok=True)
    parent_fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        _publish_pinned(out, files, validate, parent, parent_fd)
    finally:
        os.close(parent_fd)


def _publish_pinned(
    out: Path,
    files: dict[Path, bytes],
    validate: Callable[[dict[Path, bytes]], None],
    parent: Path,
    parent_fd: int,
) -> None:
    def check_parent() -> None:
        try:
            current = parent.lstat()
            pinned = os.fstat(parent_fd)
            if not stat.S_ISDIR(current.st_mode) or (
                current.st_dev,
                current.st_ino,
            ) != (pinned.st_dev, pinned.st_ino):
                raise ValueError(f"output parent identity changed: {parent}")
        except OSError as exc:
            raise ValueError(f"output parent identity changed: {parent}") from exc

    parent_info = os.fstat(parent_fd)
    check_parent()
    mode = parent_info.st_mode
    if parent_info.st_uid not in (0, os.getuid()) or (
        mode & 0o022 and not (mode & stat.S_ISVTX and mode & stat.S_IWOTH)
    ):
        raise ValueError(f"unsafe output parent {parent}: ownership or permissions")
    pattern = re.compile(re.escape(f".{out.name}.staging-") + r"[a-z0-9_]{8}")
    backup_pattern = re.compile(re.escape(f".{out.name}.previous-") + r"[a-z0-9_]{8}")
    quarantine_pattern = re.compile(
        re.escape(f".{out.name}.quarantine-") + r"[0-9a-f]{8}"
    )

    def owner_path(item: Path) -> Path:
        return item.with_name(item.name + ".owner")

    def owned(item: Path, kind: int) -> bool:
        try:
            info = item.lstat()
        except FileNotFoundError:
            return False
        return stat.S_IFMT(info.st_mode) == kind and info.st_uid == os.getuid()

    def marker_data(item: Path) -> dict[str, Any] | None:
        if not owned(owner_path(item), stat.S_IFREG):
            return None
        try:
            marker = owner_path(item)
            fd = os.open(marker, os.O_RDONLY | os.O_NOFOLLOW)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                raw = stream.read(513)
            if (
                len(raw) > 512
                or not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_mode & 0o077
            ):
                return None

            def unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
                data = dict(pairs)
                if len(data) != len(pairs):
                    raise ValueError("duplicate marker key")
                return data

            data = json.loads(raw, object_pairs_hook=unique_pairs)
            if (
                not isinstance(data, dict)
                or set(data) != {"uid", "dev", "ino", "token"}
                or any(
                    type(data[k]) is not int or data[k] < 0
                    for k in ("uid", "dev", "ino")
                )
                or data["uid"] != os.getuid()
                or not isinstance(data["token"], str)
                or not re.fullmatch(r"[0-9a-f]{32}", data["token"])
            ):
                return None
            return data
        except (OSError, ValueError, TypeError, UnicodeDecodeError):
            return None

    def marked(item: Path, match: re.Pattern[str]) -> bool:
        data = marker_data(item) if match.fullmatch(item.name) else None
        if not data:
            return False
        try:
            info = item.lstat()
            return (
                stat.S_ISDIR(info.st_mode)
                and info.st_uid == os.getuid()
                and (info.st_dev, info.st_ino) == (data["dev"], data["ino"])
            )
        except (OSError, ValueError, TypeError, UnicodeDecodeError):
            return False

    def reserve(prefix: str, source: Path | None = None) -> Path:
        while True:
            item = parent / (prefix + secrets.token_hex(4))
            if source is None:
                try:
                    check_parent()
                    item.mkdir(mode=0o700)
                except FileExistsError:
                    continue
                observed = item.lstat()
            else:
                if item.exists() or item.is_symlink():
                    continue
                observed = source.lstat()
                if not stat.S_ISDIR(observed.st_mode) or observed.st_uid != os.getuid():
                    raise ValueError("unsafe previous output directory")
            try:
                fd = os.open(
                    owner_path(item),
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o600,
                )
            except FileExistsError:
                if source is None:
                    item.rmdir()
                continue
            with os.fdopen(fd, "w") as stream:
                json.dump(
                    {
                        "uid": os.getuid(),
                        "dev": observed.st_dev,
                        "ino": observed.st_ino,
                        "token": secrets.token_hex(16),
                    },
                    stream,
                )
            return item

    def remove_marked(item: Path, match: re.Pattern[str]) -> bool:
        if not marked(item, match):
            print(f"warning: untrusted build directory {item}", file=sys.stderr)
            return False
        try:
            fd = os.open(item, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                info = os.fstat(fd)
                current = item.lstat()
                if (info.st_dev, info.st_ino) != (
                    current.st_dev,
                    current.st_ino,
                ) or not marked(item, match):
                    raise ValueError("directory identity changed")
                data = marker_data(item)
                if data is None:
                    raise ValueError("missing directory identity")
                quarantine = parent / f".{out.name}.quarantine-{secrets.token_hex(4)}"
                # Link the marker first so a crash after the rename is recoverable.
                os.link(owner_path(item), owner_path(quarantine), follow_symlinks=False)
                try:
                    check_parent()
                    os.rename(item, quarantine)
                except Exception:
                    owner_path(quarantine).unlink(missing_ok=True)
                    raise
                moved = quarantine.lstat()
                if (moved.st_dev, moved.st_ino) != (data["dev"], data["ino"]):
                    if not item.exists() and not item.is_symlink():
                        check_parent()
                        quarantine.rename(item)
                    print(
                        f"warning: identity changed between {item} and {quarantine}",
                        file=sys.stderr,
                    )
                    owner_path(quarantine).unlink(missing_ok=True)
                    return False
                owner_path(item).unlink(missing_ok=True)
                cleanup_fd = os.open(
                    parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                )
                try:
                    shutil.rmtree(quarantine.name, dir_fd=cleanup_fd)
                finally:
                    os.close(cleanup_fd)
            finally:
                os.close(fd)
            owner_path(quarantine).unlink()
            return True
        except (OSError, ValueError) as exc:
            print(
                f"warning: unable to remove trusted build directory {item}: {exc}",
                file=sys.stderr,
            )
            return False

    for item in parent.iterdir():
        if item.name.endswith(".owner"):
            candidate = item.with_name(item.name[:-6])
            if (
                (
                    pattern.fullmatch(candidate.name)
                    or backup_pattern.fullmatch(candidate.name)
                    or quarantine_pattern.fullmatch(candidate.name)
                )
                and marker_data(candidate) is not None
                and not candidate.exists()
                and not candidate.is_symlink()
            ):
                item.unlink()
    for item in parent.iterdir():
        if quarantine_pattern.fullmatch(item.name):
            remove_marked(item, quarantine_pattern)
    backups = []
    for item in parent.iterdir():
        if backup_pattern.fullmatch(item.name):
            if marked(item, backup_pattern):
                backups.append(item)
            else:
                print(f"warning: untrusted build directory {item}", file=sys.stderr)
    backups.sort()
    if out.is_symlink() or (out.exists() and not out.is_dir()):
        raise ValueError(f"output path {out} is not a real directory")
    valid_out = out.is_dir() and any(out.iterdir())
    if not os.access(parent, os.W_OK) or not (parent.stat().st_mode & 0o222):
        if not out.is_dir() or backups:
            raise ValueError(f"output parent {parent} is not writable")
        validate(files)
        print(
            "warning: public build is not atomic because the output parent "
            "is read-only",
            file=sys.stderr,
        )
        _empty(out)
        _write(out, files)
        return

    def publish_checked(item: Path, match: re.Pattern[str]) -> None:
        data = marker_data(item)
        if data is None or not marked(item, match):
            raise ValueError(f"publication identity changed: {item}")
        check_parent()
        item.rename(out)
        info = out.lstat()
        if (info.st_dev, info.st_ino) != (data["dev"], data["ino"]):
            destination = item
            if destination.exists() or destination.is_symlink():
                destination = parent / f".{out.name}.quarantine-{secrets.token_hex(4)}"
            check_parent()
            out.rename(destination)
            raise ValueError(
                f"publication identity changed: {item} moved to {destination}"
            )

    if not valid_out and backups:
        if len(backups) != 1:
            names = ", ".join(map(str, backups))
            raise ValueError(f"multiple previous output trees: {names}")
        if out.exists():
            out.rmdir()
        if not marked(backups[0], backup_pattern):
            print(f"warning: untrusted build directory {backups[0]}", file=sys.stderr)
            raise ValueError("previous output identity changed") from None
        publish_checked(backups[0], backup_pattern)
        _sync_dir(parent)
        owner_path(backups[0]).unlink()
        _sync_dir(parent)
    elif valid_out:
        for backup in backups:
            remove_marked(backup, backup_pattern)
        if backups:
            _sync_dir(parent)
    stage = reserve(f".{out.name}.staging-")
    try:
        for item in parent.iterdir():
            if item != stage and pattern.fullmatch(item.name):
                remove_marked(item, pattern)
        _write(stage, files)
        stage.chmod(
            (out.stat().st_mode & 0o755)
            if out.exists() and not out.is_symlink()
            else 0o755
        )
        for entry in stage.rglob("*"):
            if entry.is_symlink():
                raise ValueError("symlink in staged public tree")
            entry.chmod(0o755 if entry.is_dir() else 0o644)
        for entry in (stage, *stage.rglob("*")):
            info = entry.lstat()
            if (
                info.st_uid != os.getuid()
                or info.st_mode & 0o022
                or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))
            ):
                raise ValueError(
                    "unsafe permissions or ownership in staged public tree"
                )
        actual = {
            p.relative_to(stage): p.read_bytes()
            for p in stage.rglob("*")
            if p.is_file()
        }
        if actual != files:
            raise ValueError("staged public inventory does not match expected files")
        validate(actual)
        for directory in sorted(
            (p for p in stage.rglob("*") if p.is_dir()),
            key=lambda p: len(p.parts),
            reverse=True,
        ):
            _sync_dir(directory)
        _sync_dir(stage)
        if out.is_symlink():
            raise ValueError(f"output path {out} is a symlink")
        had_old = out.exists()
        if had_old:
            previous = reserve(f".{out.name}.previous-", out)
            # The two renames leave out absent briefly; recovery restores previous.
            check_parent()
            out.rename(previous)
        try:
            check_parent()
            info = stage.lstat()
            if (
                not marked(stage, pattern)
                or not stat.S_ISDIR(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_mode & 0o022
            ):
                raise ValueError("unsafe staged public root before publication")
            publish_checked(stage, pattern)
        except Exception:
            if had_old:
                if not marked(previous, backup_pattern):
                    raise ValueError("previous output identity changed") from None
                publish_checked(previous, backup_pattern)
                owner_path(previous).unlink()
                _sync_dir(parent)
            raise
        try:
            _sync_dir(parent)
            owner_path(stage).unlink()
            if had_old:
                remove_marked(previous, backup_pattern)
                _sync_dir(parent)
        except OSError as exc:
            leftover = previous if had_old else out
            print(
                f"warning: publication cleanup failed for {leftover}: {exc}",
                file=sys.stderr,
            )
    except Exception:
        if stage.exists() or stage.is_symlink():
            remove_marked(stage, pattern)
        else:
            owner_path(stage).unlink(missing_ok=True)
        raise


def build_site(
    config: SiteConfig,
    out_dir: Path,
    *,
    today: date,
    protect: Iterable[Path] = (),
    overrides: Path | None = None,
    assets_dir: Path | None = None,
    numbers: Numbers | None = None,
    gated_out: Path | None = None,
    number_day: date | None = None,
    imported: ImportedHistory | None = None,
    price_table: PriceTable | None = None,
    measures_file: Path | None = None,
    funnel_report: Path | None = None,
    funnel_as_of: date | None = None,
) -> BuildManifest:
    """Write the site for ``today`` into ``out_dir`` and return the manifest.

    ``number_day`` is the day number ages are judged on (the stale marks and
    old-number warnings); callers pass the UTC day. It defaults to ``today``.

    The manifest is returned, never written into ``out_dir``: the caller
    decides where it goes (see ``manifest_json``). It also carries the
    inventory of published files (see ``reach_around.site.inventory``).

    Every file under ``static/`` and every instance file the config names is
    published under a content-hashed name; templates reach them through the
    ``asset`` and ``asset_url`` functions. Pages, ``404.html``, ``robots.txt``
    and ``_headers`` keep their names.

    The completed tree replaces ``out_dir``, so a removed tab never
    leaves a stale page behind. ``protect`` lists paths (the config file) that
    ``out_dir`` must not be or contain. ``overrides`` is an optional directory
    with ``templates/`` and ``custom.css`` (see ``reach_around.site.overrides``).
    ``assets_dir`` is the instance directory: the files the config names (avatar,
    favicon, theme images, font files, image blocks) are copied from it to the
    same relative path in ``out_dir``. It is required when the config names any.
    ``numbers`` is the loaded numbers file; its counts fill platform blocks and
    only the resulting text is published, never the file.
    ``imported`` is the loaded imported-history file (``kit.imported_history``):
    its numbers form the separate block "Before Reach Around" and are never
    added to a total; they are checked against the public files like any gated
    value unless the owner made the block public.

    ``gated_out`` is the directory for the gated kit page (see
    ``reach_around.site.kit``). It is a separate root from ``out_dir``, which is
    all that is published; it is required when the kit has gated content, may not
    be, contain or sit inside ``out_dir``, and the build touches only the one
    file it writes there. The gated page is never written into ``out_dir``.

    ``measures_file`` is an optional verified ``kit-measures.json``. When passed,
    ``build_site`` builds the sponsor price table strictly from it through
    ``build_price_table_from_measures_file`` (checked against the binding in
    ``gated_out``); it needs ``kit.rate_card`` and ``gated_out``, may not sit
    inside ``out_dir``, and excludes ``price_table``. When omitted on a normal
    build with ``kit.rate_card`` and ``features.kit_gate``, ``build_site`` emits
    a private bound ``kit-measures.json`` and reads it back through
    ``build_price_table_from_measures_file``.
    """
    if config.analytics.count_opted_out and not privacy.OPTED_OUT_NOTICE_APPROVED:
        raise ValueError("count_opted_out needs its privacy notice (not available yet)")
    if config.deals is not None and config.deals.enabled and config.deals.store_path:
        store_dir = Path(config.deals.store_path).parent.resolve()
        for destination in (out_dir, gated_out):
            if destination is not None:
                target = destination.resolve()
                if (
                    target == store_dir
                    or target in store_dir.parents
                    or store_dir in target.parents
                ):
                    raise ValueError("build output overlaps the deal store directory")
    kit = config.kit
    if funnel_as_of is not None and funnel_report is None:
        raise ValueError("funnel_as_of requires funnel_report")
    funnel_view: KitFunnelView | None = None
    if funnel_report is not None:
        if kit is None:
            raise ValueError("funnel_report requires a kit section in the site config")
        funnel_abs = funnel_report.resolve()
        out_abs = out_dir.resolve()
        if funnel_abs == out_abs or out_abs in funnel_abs.parents:
            raise ValueError("funnel_report may not be inside the output directory")
        funnel_view = load_kit_funnel(funnel_report, as_of=funnel_as_of)
    has_funnel_page = funnel_view is not None
    if price_table is not None and measures_file is not None:
        raise ValueError("pass either price_table or measures_file, not both")
    has_price_table = price_table is not None
    if gated_out is not None:
        check_roots(out_dir, gated_out)
        check_private_root(gated_out)
        gated_root = _check_out_dir(gated_out, protect)
    if measures_file is not None:
        if kit is None or kit.rate_card is None or gated_out is None:
            raise ValueError(
                "measures_file needs kit.rate_card and --gated-out DIR to build "
                "the sponsor price table"
            )
        measures_abs = measures_file.resolve()
        out_abs = out_dir.resolve()
        if measures_abs == out_abs or out_abs in measures_abs.parents:
            raise ValueError("measures_file may not be inside the output directory")
        enforce_display_policy(kit)
        expected_policy = policy_fingerprint()
        expected_measures_digest = rows_digest(
            gated_projection(kit, numbers, imported, source_platforms(config))[
                "measures"
            ]
        )
        price_table = build_price_table_from_measures_file(
            measures_file,
            gated_root,
            kit.rate_card,
            generated=number_day or today,
            expected_measures_digest=expected_measures_digest,
            expected_policy=expected_policy,
        )
        has_price_table = True
    if (
        kit is not None
        and has_gated_site_kit(config, has_price_table=has_price_table)
        and gated_out is None
    ):
        raise ValueError(
            "the kit has gated content, which is built into a separate directory "
            "that is never published: pass --gated-out DIR (a directory outside "
            "the output directory)"
        )
    future = future_typed_dates(config, today)
    if future:
        names = ", ".join(f"{n.block_id!r} {n.platform}" for n in future)
        raise ValueError(
            f"as_of is in the future (more than one day after {today}) for: {names}"
        )
    shown = [list(visible_blocks(tab.blocks, today)) for tab in config.tabs]
    _check_screen_links(config, shown)
    support_blocks = config.support.blocks if config.support is not None else []
    # Blocks that bring files (crypto script and style, email) count the
    # support page's too.
    every_shown = [*shown, list(support_blocks)]
    manifest = _manifest(config, shown)
    custom_css = load_custom_css(overrides)
    warn_about_javascript(overrides)
    # Static files first: pages name them by content hash, so the names must
    # exist before any page is rendered. Nothing is written yet.
    static = _static_files()
    pages_at = _page_paths(
        config, has_price_table=has_price_table, has_funnel_page=has_funnel_page
    )
    if config.kit is not None:
        taken = public_paths(
            config, has_price_table=has_price_table, has_funnel_page=has_funnel_page
        ) & _page_paths(config, with_kit=False)
        if taken:
            raise ValueError(
                f"{sorted(taken)[0]} is used by both the kit and a tab; the media "
                "kit page lives at /kit/, so rename the tab (its id must not be "
                "'kit')"
            )
    private_kit_assets = collect_private_kit_assets(config, assets_dir)
    public_assets = collect_assets(config, assets_dir)
    for rel, data in public_assets.items():
        if rel in static or rel in pages_at:
            raise ValueError(f"{rel} would overwrite a file the build writes itself")
        static[rel] = data
    if not config.features.click_tracking:
        static.pop(Path("static") / "click.js", None)
    if not config.analytics.count_opted_out:
        static.pop(Path("static") / "anon.js", None)
    if not config.analytics.page_views:
        static.pop(Path("static") / "view.js", None)
    if not beacon_frame_on(config):
        static.pop(Path("static") / "beacon.js", None)
        static.pop(Path("static") / "beacon-frame.js", None)
    if config.page.layout != "stack":
        static.pop(_SMART_STACK_STYLE, None)
    if config.page.density != "compact":
        static.pop(_SMART_COMPACT_STYLE, None)
    if not any(_has_crypto(blocks) for blocks in every_shown):
        for rel in _CRYPTO_FILES:
            static.pop(rel, None)
    if not any(_has_email(blocks) for blocks in every_shown):
        static.pop(_EMAIL_STYLE, None)
    if not any(_has_email_script(blocks) for blocks in every_shown):
        static.pop(_EMAIL_SCRIPT, None)
    if not any(_has_platforms(blocks) for blocks in every_shown):
        for rel in _PLATFORMS_FILES:
            static.pop(rel, None)
    if not any(_has_live(blocks) for blocks in every_shown):
        static.pop(_LIVE_STYLE, None)
        if not config.page.live_badges:
            static.pop(_LIVE_SCRIPT, None)
    if kit is None:
        static.pop(_KIT_STYLE, None)
        static.pop(_ZONE_SCRIPT, None)
    if share_url(config) is None:
        static.pop(_COPY_LINK_SCRIPT, None)
    plan = _frame_plan(config)
    if not plan:
        static.pop(_FRAME_STYLE, None)
        for rel in [r for r in static if r.name.startswith(_FRAME_ART_PREFIXES)]:
            static.pop(rel, None)
    has_remote_theme_bg = config.theme.background is not None and _is_remote(
        config.theme.background
    )
    local_theme_css = has_funnel_page and has_remote_theme_bg
    static[Path("static") / "theme.css"] = theme_css(config.theme).encode("utf-8")
    if local_theme_css:
        static[Path("static") / "theme-local.css"] = theme_css(
            config.theme, allow_remote=False
        ).encode("utf-8")
    if custom_css is not None:
        static[Path("static") / "custom.css"] = custom_css.encode("utf-8")
    named = fingerprint(static)
    env = make_environment(overrides)
    env.globals["link_href"] = _link_href(config)
    env.globals["platform_rows"] = lambda block: platform_rows(
        block, numbers, number_day or today, config
    )
    env.globals["asset"] = named.assets
    env.globals["footer_copyright"] = config.footer.copyright_line(today.year)
    env.globals["site_nav"] = config.site_nav
    env.globals["site_noindex"] = config.page.noindex
    # Every page with a tab bar carries the nav badge, so every such page gets the
    # live script; the 404 page and the kit pages say False for themselves.
    env.globals["has_live_script"] = any(_has_live(blocks) for blocks in shown)
    env.globals["asset_url"] = _asset_url(named.assets)
    env.globals["absolute_asset_url"] = _absolute_asset_url(config, named.assets)
    env.globals["font_preloads"] = _font_preloads(config, named.assets)
    env.globals["frame_plan"] = plan
    env.globals["frame_sizes"] = {slot: SLOT_SIZES[slot] for slot in plan}
    env.globals["frame_art"] = {slot: SLOT_ART[slot] for slot in plan}
    env.globals["frame_bare"] = BARE_SLOTS
    env.globals["frame_amber"] = AMBER_SLOTS
    files: dict[Path, bytes] = {
        page: html.encode("utf-8")
        for page, html in _render_pages(
            env, config, shown, support_blocks, custom_css is not None, today
        ).items()
    }
    for qr_file in _support_qr(config, support_blocks).values():
        files[Path("support") / qr_file.name] = qr_file.svg.encode("ascii")
    if beacon_frame_on(config):
        files[FRAME_PAGE_PATH] = (
            env.get_template("beacon_frame.html")
            .render(
                turnstile_script=TURNSTILE_SCRIPT,
                site_key=config.analytics.turnstile_site_key,
            )
            .encode("utf-8")
        )
    if price_table is None and kit is not None and has_sponsor_section(config):
        price_table = build_price_table_for_build(
            config,
            numbers=numbers,
            imported=imported,
            generated=number_day or today,
        )
    kit_render = render_kit(
        env,
        config,
        numbers,
        number_day or today,
        _kit_base(
            config,
            shown,
            custom_css is not None,
            local_theme_css=local_theme_css,
        ),
        imported,
        private_asset_url=_private_asset_url(private_kit_assets),
        price_table=price_table,
        funnel_view=funnel_view,
    )
    files.update(
        {page: html.encode("utf-8") for page, html in kit_render.public.items()}
    )
    if kit_render.policy:
        files[POLICY_FILE] = kit_render.policy.encode("ascii")
    files.update(named.files)
    if FUNNEL_PAGE in kit_render.public:
        check_funnel_page_html(kit_render.public[FUNNEL_PAGE], files=files)
    check_frames(
        {
            path.as_posix(): data.decode("utf-8")
            for path, data in files.items()
            if path.suffix == ".html"
        }
    )
    if kit_render.gated is not None:
        check_frames({"kit.html (gated)": kit_render.gated})
    robots = config.robots
    if config.page.noindex:
        # A non-production host is asked to stay out of search: disallow all, and
        # keep any user-agent blocks the config names.
        robots = (robots or Robots()).model_copy(update={"allow_all": False})
    if robots is not None:
        if Path("robots.txt") in files:
            raise ValueError(
                "robots.txt would overwrite a file the build writes itself"
            )
        files[Path("robots.txt")] = render_robots(robots).encode("ascii")
    published = {path.as_posix() for path in files}
    redirects = config.redirects
    socials = redirects.socials if redirects else None
    tab_redirects = redirects.tabs if redirects else {}
    path_redirects = redirects.paths if redirects else {}
    kit_alias = redirects.kit_alias if redirects else None
    beacons = redirects.beacons if redirects else None
    beacons_paths = beacons.paths if beacons else {}

    # Refuse an over-limit configuration before any sorting or shadow check:
    # the count is known from the config alone.
    check_rule_limit(
        len(tab_redirects)
        + len(path_redirects)
        + len(beacons_paths)
        + (socials is not None)
        + (kit_alias is not None)
    )
    published_paths = sorted(published)

    def hidden_page(source: str) -> str | None:
        relative = source.removeprefix("/")
        return next(
            (
                path
                for path in published_paths
                if path in (relative, f"{relative}.html", f"{relative}/index.html")
                or path.startswith(f"{relative}/")
            ),
            None,
        )

    configured_sources = {
        **{f"/{slug}": "redirects.tabs" for slug in tab_redirects},
        **{source: "redirects.paths" for source in path_redirects},
        **{source: "redirects.beacons.paths" for source in beacons_paths},
        **({kit_alias: "redirects.kit_alias"} if kit_alias is not None else {}),
    }
    if socials is not None:
        configured_sources["/socials"] = "redirects.socials"
    for source, key in configured_sources.items():
        engine_route = engine_route_problem(source, (config.analytics.route,))
        if engine_route is not None:
            raise ValueError(f"{key} source would hide the engine path {engine_route}")
        hidden = hidden_page(source)
        if hidden is not None:
            raise ValueError(f"{key} source would hide generated page {hidden}")

    current_routes = {
        tab.id: (
            f"/{tab.id}/"
            if tab.spoke
            else "/"
            if tab.intent == "watch"
            else f"/{tab.screen}/#group-{tab.intent}"
            if tab.screen
            else f"/#group-{tab.intent}"
        )
        if config.page.layout == "stack"
        else (
            "/"
            if i == 0 or (config.page_layout == "sections" and not shown[i])
            else f"/#{tab.id}"
            if config.page_layout == "sections"
            else f"/{tab.id}/"
        )
        for i, tab in enumerate(config.tabs)
    }
    for key, mappings in (
        ("redirects.tabs", tab_redirects),
        ("redirects.paths", path_redirects),
        ("redirects.beacons.paths", beacons_paths),
    ):
        missing = sorted(set(mappings.values()) - current_routes.keys())
        if missing:
            raise ValueError(f"{key} points to unknown tab id {missing[0]!r}")
    tab_routes = {
        old: current_routes[current] for old, current in tab_redirects.items()
    }
    path_routes = {
        source: current_routes[current] for source, current in path_redirects.items()
    }
    beacons_routes = {
        source: current_routes[current] for source, current in beacons_paths.items()
    }
    if (
        socials is not None
        or tab_routes
        or path_routes
        or kit_alias is not None
        or beacons_routes
    ):
        files[Path("_redirects")] = render_redirects(
            socials,
            tab_routes,
            path_routes,
            kit_alias,
            beacons_routes,
            beacons.status if beacons else 302,
        ).encode("ascii")
    # A QR file's name carries a digest of its address, so it is as safe to
    # cache forever as a fingerprinted asset; the support page revalidates.
    qr_published = {
        (Path("support") / f.name).as_posix()
        for f in _support_qr(config, support_blocks).values()
    }
    immutable, revalidate = cache_patterns(
        published, {path.as_posix() for path in named.hashed} | qr_published
    )
    files[Path("_headers")] = render_headers(
        path_extras={
            **_live_path_extras(config, shown),
            **gate_path_extras(config, has_price_table=has_price_table),
            **frame_path_extras(config),
            **_support_path_extras(config),
        },
        noindex_paths=(
            *(robots.noindex_paths if robots else ()),
            *frame_noindex_paths(config),
        ),
        immutable_paths=immutable,
        revalidate_paths=revalidate,
    ).encode("utf-8")
    # The wall: nothing gated may be in the public files. Checked on the finished
    # in-memory tree, before anything on disk is touched.
    if kit_render.price_table is None:
        check_no_gated_text(files, kit, imported)
    else:
        check_no_gated_text(files, kit, imported, kit_render.price_table)
    check_no_gated_assets(files, private_kit_assets, public_assets)
    if kit_render.gated is not None:
        check_gated_requests(kit_render.gated, files)
    out = _check_out_dir(out_dir, protect)
    staged = None
    if gated_out is not None:
        # Stage the gated page before the public tree is touched, so a failure
        # to write it leaves the public tree as it was; make the public root
        # exist and compare the two roots again by identity now that both do.
        out.mkdir(parents=True, exist_ok=True)
        check_roots(out, gated_root)
        record = None
        if kit_render.policy:
            record = binding_text(
                make_binding(
                    kit_render.policy,
                    kit_render.measures_digest,
                    kit_render.gated,
                    files[KIT_PAGE],
                )
            )
        staged = stage_gated(
            gated_root,
            kit_render.gated,
            kit_render.policy or None,
            record,
            kit_render.price_table.to_json()
            if kit_render.price_table is not None
            else None,
        )
    try:

        def validate_public(staged_files: dict[Path, bytes]) -> None:
            if kit_render.price_table is None:
                check_no_gated_text(staged_files, kit, imported)
            else:
                check_no_gated_text(staged_files, kit, imported, kit_render.price_table)
            check_no_gated_assets(staged_files, private_kit_assets, public_assets)
            if kit_render.gated is not None:
                check_gated_requests(kit_render.gated, staged_files)
            if FUNNEL_PAGE in staged_files:
                check_funnel_page_html(
                    staged_files[FUNNEL_PAGE].decode("utf-8"),
                    files=staged_files,
                )

        _publish(out, files, validate_public)
        if staged is not None:
            staged.commit()
    except BaseException:
        if staged is not None:
            staged.discard()
        raise
    return replace(
        manifest,
        gated_page=(
            gated_root / GATED_FILE
            if staged is not None and kit_render.gated is not None
            else None
        ),
        inventory=build_inventory(files, named.hashed),
        warnings=(
            *number_warnings(config, numbers, number_day or today),
            *kit_render.warnings,
        ),
    )
