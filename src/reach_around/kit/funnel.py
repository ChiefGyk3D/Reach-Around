# SPDX-License-Identifier: Apache-2.0
"""Media kit funnel page (#336): validated view from floored funnel JSON.

Reads the same floored JSON produced by ``reach-around report --json`` and
builds the read-only view rendered at ``kit/funnel/index.html``. Every privacy
and input constraint fails closed before any HTML is rendered:

* Fixed window of at least 30 days (30 to 366 UTC days); unbounded or shorter
  windows are refused.
* No per-day series under 7 days in the source report, and no per-day series is
  rendered on the page.
* Country-level geography only: city/region levels, multi-level labels
  (``country / region / city``), and any city keys are refused.
* No cross-property unique counts anywhere in the input or output.
* Floored values only: ``floor >= 5``, and every printed count or merged
  remainder must be ``0`` or ``>= floor`` (never ``1..floor-1``).
* Zero third-party scripts or subresource requests on the rendered page.
"""

from __future__ import annotations

import errno
import json
import math
import os
import posixpath
import re
import stat
import urllib.parse
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, TypeGuard

from reach_around.funnel.floor import FLOOR

FUNNEL_PAGE = Path("kit") / "funnel" / "index.html"
MIN_WINDOW_DAYS = 30
MAX_WINDOW_DAYS = 366
MIN_DAILY_SERIES_DAYS = 7
MAX_FUNNEL_REPORT_BYTES = 1024 * 1024
MAX_FUNNEL_JSON_DEPTH = 16
MAX_COUNT = 10**12
RATE_CAP = 100.0
_VALID_STATES = frozenset({"ok", "withheld", "not_in_export"})
_FORBIDDEN_KEYS = frozenset(
    {
        "cities",
        "city",
        "cross_property_uniques",
        "unique_visitors",
        "uniques",
        "deduplicated_uniques",
        "unique_people",
    }
)
_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_COUNTRY_LABEL = re.compile(r"[A-Z]{2}")
_SPECIAL_COUNTRY_LABELS = frozenset({"other", "unknown"})
_REMOTE_SCHEME = re.compile(r"^(?:https?:|//|javascript:|vbscript:|data:)", re.I)
_ACTIVE_SCHEME = re.compile(r"^(?:javascript:|vbscript:|data:)", re.I)
_FORBIDDEN_TAGS = frozenset({"script", "style", "iframe", "object", "embed", "base"})
_CSS_COMMENT = re.compile(r"/\*.*?\*/", re.S)
_CSS_LINE_CONT = re.compile(r"\\(?:\r\n|[\n\r\f])")
_CSS_HEX_ESC = re.compile(r"\\([0-9a-fA-F]{1,6})[ \t\n\r\f]?")
_CSS_CHAR_ESC = re.compile(r"\\([^\r\n\f0-9a-fA-F])")
_CSS_REMOTE_URL = re.compile(
    r"url\(\s*[\"']?\s*(?:https?:|//|javascript:|vbscript:|data:)"
    r"|[\"']\s*(?:https?:)?//[^\s\"']",
    re.I,
)


class KitFunnelError(ValueError):
    """The floored funnel JSON failed validation for the media kit funnel page."""


@dataclass(frozen=True)
class FunnelRow:
    label: str
    views: int
    share_percent: float | None


@dataclass(frozen=True)
class FunnelBreakdown:
    state: str
    rows: tuple[FunnelRow, ...]
    other_below_floor: int
    other_share_percent: float | None
    more_rows: int


@dataclass(frozen=True)
class KitFunnelView:
    site: str
    floor: int
    window_since: str
    window_until: str
    window_days: int
    as_of: str
    spans_collection_gap: bool
    page_views: int | None
    page_views_state: str
    clicks: int | None
    clicks_state: str
    clicks_per_100_views: float | None
    clicks_per_100_capped: bool
    sources: FunnelBreakdown
    landings: FunnelBreakdown
    countries: FunnelBreakdown


def _is_plain_int(value: Any) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _check_clean_label(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise KitFunnelError(f"{field_name} must be a non-empty string")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise KitFunnelError(f"{field_name} contains control characters")
    if len(value) > 256:
        raise KitFunnelError(f"{field_name} exceeds maximum length")
    return value


def _parse_iso_date(value: Any, field_name: str) -> date:
    if not isinstance(value, str) or not _ISO_DATE.fullmatch(value):
        raise KitFunnelError(f"{field_name} must be an ISO date YYYY-MM-DD")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise KitFunnelError(f"{field_name} is not a valid calendar date") from exc


def _check_depth_and_forbidden_keys(node: Any, depth: int = 0) -> None:
    if depth > MAX_FUNNEL_JSON_DEPTH:
        raise KitFunnelError("funnel report JSON nesting depth exceeds limit")
    if isinstance(node, Mapping):
        for key, value in node.items():
            if not isinstance(key, str):
                raise KitFunnelError("funnel report JSON keys must be strings")
            if key.lower() in _FORBIDDEN_KEYS:
                raise KitFunnelError(
                    f"field {key!r} is not allowed on the media kit funnel page"
                )
            _check_depth_and_forbidden_keys(value, depth + 1)
    elif isinstance(node, list):
        for item in node:
            _check_depth_and_forbidden_keys(item, depth + 1)


def _check_floored_int(
    value: Any, floor: int, field_name: str, *, allow_none: bool = False
) -> int | None:
    if value is None:
        if allow_none:
            return None
        raise KitFunnelError(f"{field_name} must be an integer, not null")
    if not _is_plain_int(value):
        raise KitFunnelError(f"{field_name} must be an integer")
    if value < 0:
        raise KitFunnelError(f"{field_name} cannot be negative")
    if value > MAX_COUNT:
        raise KitFunnelError(
            f"{field_name} exceeds maximum allowed count ({MAX_COUNT})"
        )
    if 0 < value < floor:
        raise KitFunnelError(
            f"{field_name} is below the privacy floor ({floor}): unfloored counts "
            "are not allowed"
        )
    return value


def _require_floored_int(value: Any, floor: int, field_name: str) -> int:
    checked = _check_floored_int(value, floor, field_name, allow_none=False)
    if checked is None:
        raise KitFunnelError(f"{field_name} must be an integer, not null")
    return checked


def _extract_fixed_window(report: Mapping[str, Any]) -> tuple[date, date]:
    release = report.get("release")
    period = report.get("period")
    window = report.get("window")

    since_raw: Any = None
    until_raw: Any = None
    if isinstance(release, Mapping) and release.get("period") is not None:
        since_raw = release.get("start")
        until_raw = release.get("end")
        if isinstance(period, Mapping):
            if period.get("since") not in (None, since_raw) or period.get(
                "until"
            ) not in (None, until_raw):
                raise KitFunnelError("release bounds do not match period bounds")
    elif "window" in report:
        if not isinstance(window, Mapping):
            raise KitFunnelError("window must be an object with fixed since/until")
        since_raw = window.get("since")
        until_raw = window.get("until")
        if since_raw is None or until_raw is None:
            raise KitFunnelError(
                "media kit funnel page requires a fixed window (since and until)"
            )
    elif isinstance(period, Mapping):
        since_raw = period.get("since")
        until_raw = period.get("until")
    else:
        raise KitFunnelError("funnel report must include a fixed window")

    since_d = _parse_iso_date(since_raw, "window.since")
    until_d = _parse_iso_date(until_raw, "window.until")
    if since_d > until_d:
        raise KitFunnelError("window.since cannot be after window.until")
    days = (until_d - since_d).days + 1
    if days < MIN_WINDOW_DAYS:
        raise KitFunnelError(
            f"fixed window must be at least {MIN_WINDOW_DAYS} days (got {days})"
        )
    if days > MAX_WINDOW_DAYS:
        raise KitFunnelError(
            f"fixed window cannot exceed {MAX_WINDOW_DAYS} days (got {days})"
        )
    return since_d, until_d


def _check_daily_constraint(report: Mapping[str, Any]) -> None:
    daily = report.get("daily")
    if daily is None:
        return
    if not isinstance(daily, Mapping):
        raise KitFunnelError("daily section must be an object")
    days = daily.get("days")
    if days is None:
        return
    if not isinstance(days, list):
        raise KitFunnelError("daily.days must be a list")
    if 0 < len(days) < MIN_DAILY_SERIES_DAYS:
        raise KitFunnelError(
            f"per-day series under {MIN_DAILY_SERIES_DAYS} days is not allowed "
            f"(got {len(days)})"
        )


def _metric_state(
    report: Mapping[str, Any], funnel: Mapping[str, Any], table: str, key: str
) -> str:
    missing = funnel.get("missing")
    if isinstance(missing, list) and table in missing:
        return "not_in_export"
    if funnel.get(key) is None:
        bots = report.get("bots")
        if (
            key == "page_views"
            and isinstance(bots, Mapping)
            and bots.get("views_withheld")
        ):
            return "withheld"
        return "below_floor"
    return "ok"


def _parse_breakdown(
    section: Any,
    name: str,
    floor: int,
    total_views: int | None,
    *,
    country_only: bool = False,
) -> FunnelBreakdown:
    if not isinstance(section, Mapping):
        raise KitFunnelError(f"{name} section is missing or invalid")
    if country_only:
        level = section.get("level")
        if level != "country":
            raise KitFunnelError(
                "geography must be country level only (city/region data is refused)"
            )
    state = section.get("state")
    if not isinstance(state, str) or state not in _VALID_STATES:
        raise KitFunnelError(f"{name}.state is invalid")
    raw_rows = section.get("rows")
    if not isinstance(raw_rows, list):
        raise KitFunnelError(f"{name}.rows must be a list")
    other = _require_floored_int(
        section.get("other_below_floor", 0), floor, f"{name}.other_below_floor"
    )
    more_rows = section.get("more_rows", 0)
    if not _is_plain_int(more_rows) or more_rows < 0 or more_rows > MAX_COUNT:
        raise KitFunnelError(f"{name}.more_rows must be a non-negative integer")

    if state != "ok":
        return FunnelBreakdown(
            state=state,
            rows=(),
            other_below_floor=0,
            other_share_percent=None,
            more_rows=0,
        )

    if total_views is None:
        raise KitFunnelError(
            f"{name}.state cannot be 'ok' when funnel.page_views is withheld"
        )

    parsed_rows: list[tuple[str, int]] = []
    for idx, row in enumerate(raw_rows):
        if not isinstance(row, Mapping):
            raise KitFunnelError(f"{name}.rows[{idx}] must be an object")
        label = _check_clean_label(row.get("label"), f"{name}.rows[{idx}].label")
        if country_only and not (
            _COUNTRY_LABEL.fullmatch(label) or label in _SPECIAL_COUNTRY_LABELS
        ):
            raise KitFunnelError(
                "geography must be country level only (invalid country label refused)"
            )
        views = _require_floored_int(
            row.get("views"), floor, f"{name}.rows[{idx}].views"
        )
        if views == 0:
            raise KitFunnelError(f"{name}.rows[{idx}].views must be at least {floor}")
        parsed_rows.append((label, views))

    shown_sum = sum(v for _, v in parsed_rows) + other
    if shown_sum > total_views:
        raise KitFunnelError(f"{name} rows exceed funnel.page_views")
    remainder = total_views - shown_sum
    if 0 < remainder < floor:
        raise KitFunnelError(
            f"{name} residual remainder ({remainder}) is below the privacy "
            f"floor ({floor})"
        )
    denom: int | None = total_views if total_views >= floor else None

    rows = tuple(
        FunnelRow(
            label=label,
            views=views,
            share_percent=(round(views * 100 / denom, 1) if denom else None),
        )
        for label, views in parsed_rows
    )
    other_share = (
        round(other * 100 / denom, 1) if (other > 0 and denom is not None) else None
    )
    return FunnelBreakdown(
        state="ok",
        rows=rows,
        other_below_floor=other,
        other_share_percent=other_share,
        more_rows=more_rows,
    )


def build_kit_funnel_view(
    report: Mapping[str, Any], *, as_of: date | None = None
) -> KitFunnelView:
    """Validate floored funnel report JSON and build the kit funnel page view."""
    if not isinstance(report, Mapping):
        raise KitFunnelError("funnel report must be a JSON object")
    _check_depth_and_forbidden_keys(report)

    version = report.get("version")
    if not _is_plain_int(version) or version != 1:
        raise KitFunnelError("funnel report version must be 1")
    site = _check_clean_label(report.get("site"), "site")
    floor = report.get("floor")
    if not _is_plain_int(floor) or floor < FLOOR or floor > MAX_COUNT:
        raise KitFunnelError(f"funnel report floor must be at least {FLOOR}")

    _check_daily_constraint(report)
    counted_classes = report.get("counted_classes")
    if not isinstance(counted_classes, list) or counted_classes != ["h"]:
        raise KitFunnelError(
            "counted_classes must be ['h'] (bot-included or untagged reports "
            "are not allowed)"
        )
    since_d, until_d = _extract_fixed_window(report)
    window_days = (until_d - since_d).days + 1

    if as_of is not None:
        if isinstance(as_of, datetime) or not isinstance(as_of, date):
            raise KitFunnelError("as_of must be a date, not a datetime")
        as_of_d = as_of
    elif "as_of" in report and report["as_of"] is not None:
        as_of_d = _parse_iso_date(report["as_of"], "as_of")
    else:
        as_of_d = until_d
    if as_of_d < until_d:
        raise KitFunnelError("as_of date cannot be earlier than window.until")

    funnel = report.get("funnel")
    if not isinstance(funnel, Mapping):
        raise KitFunnelError("funnel section is missing or invalid")
    page_views = _check_floored_int(
        funnel.get("page_views"), floor, "funnel.page_views", allow_none=True
    )
    clicks = _check_floored_int(
        funnel.get("clicks"), floor, "funnel.clicks", allow_none=True
    )
    for extra in ("kit_views", "kit_unlocks"):
        if extra in funnel:
            _check_floored_int(
                funnel.get(extra), floor, f"funnel.{extra}", allow_none=True
            )

    raw_ratio = funnel.get("clicks_per_100_views")
    if raw_ratio is not None:
        if isinstance(raw_ratio, bool) or not isinstance(raw_ratio, (int, float)):
            raise KitFunnelError("funnel.clicks_per_100_views must be a number or null")
        if isinstance(raw_ratio, float) and not math.isfinite(raw_ratio):
            raise KitFunnelError("funnel.clicks_per_100_views must be finite")
        if raw_ratio < 0:
            raise KitFunnelError("funnel.clicks_per_100_views must be non-negative")
        if raw_ratio > MAX_COUNT:
            raise KitFunnelError(
                "funnel.clicks_per_100_views exceeds maximum allowed value"
            )
        if page_views is None or clicks is None:
            raise KitFunnelError(
                "funnel.clicks_per_100_views must be null when page_views or clicks "
                "is withheld"
            )

    ratio_val: float | None = None
    ratio_capped = False
    if page_views is not None and clicks is not None and page_views > 0:
        computed = clicks * 100 / page_views
        if computed > RATE_CAP:
            ratio_val = RATE_CAP
            ratio_capped = True
        else:
            ratio_val = round(computed, 1)

    sources = _parse_breakdown(report.get("sources"), "sources", floor, page_views)
    landings = _parse_breakdown(report.get("pages"), "pages", floor, page_views)
    countries = _parse_breakdown(
        report.get("geography"), "geography", floor, page_views, country_only=True
    )

    return KitFunnelView(
        site=site,
        floor=floor,
        window_since=since_d.isoformat(),
        window_until=until_d.isoformat(),
        window_days=window_days,
        as_of=as_of_d.isoformat(),
        spans_collection_gap=bool(funnel.get("spans_collection_gap", False)),
        page_views=page_views,
        page_views_state=_metric_state(report, funnel, "view_daily", "page_views"),
        clicks=clicks,
        clicks_state=_metric_state(report, funnel, "click_events", "clicks"),
        clicks_per_100_views=ratio_val,
        clicks_per_100_capped=ratio_capped,
        sources=sources,
        landings=landings,
        countries=countries,
    )


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise KitFunnelError(f"duplicate JSON key: {key!r}")
        out[key] = value
    return out


def _reject_constant(token: str) -> Any:
    raise KitFunnelError(f"invalid JSON constant: {token!r}")


def load_kit_funnel(path: Path, *, as_of: date | None = None) -> KitFunnelView:
    """Safely open, parse, and validate a floored funnel JSON file."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise KitFunnelError(
                "funnel report path may not be a symbolic link"
            ) from exc
        raise KitFunnelError(f"cannot open funnel report: {exc.strerror}") from exc
    try:
        try:
            info = os.fstat(fd)
        except OSError as exc:
            raise KitFunnelError(f"cannot stat funnel report: {exc.strerror}") from exc
        if not stat.S_ISREG(info.st_mode):
            raise KitFunnelError("funnel report path must be a regular file")
        if info.st_size > MAX_FUNNEL_REPORT_BYTES:
            raise KitFunnelError(
                f"funnel report file is too large "
                f"(limit {MAX_FUNNEL_REPORT_BYTES} bytes)"
            )
        try:
            with os.fdopen(fd, "rb") as handle:
                fd = -1
                raw = handle.read(MAX_FUNNEL_REPORT_BYTES + 1)
        except OSError as exc:
            raise KitFunnelError(f"cannot read funnel report: {exc.strerror}") from exc
    finally:
        if fd >= 0:
            os.close(fd)
    if len(raw) > MAX_FUNNEL_REPORT_BYTES:
        raise KitFunnelError(
            f"funnel report file is too large (limit {MAX_FUNNEL_REPORT_BYTES} bytes)"
        )
    try:
        text = raw.decode("utf-8")
        data = json.loads(
            text,
            object_pairs_hook=_no_duplicate_keys,
            parse_constant=_reject_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise KitFunnelError(f"funnel report is not valid UTF-8 JSON: {exc}") from exc
    return build_kit_funnel_view(data, as_of=as_of)


def _srcset_urls(value: str) -> list[str]:
    """Extract every candidate URL from an HTML srcset or imagesrcset attribute."""
    urls: list[str] = []
    for candidate in value.split(","):
        stripped = candidate.strip()
        if not stripped:
            continue
        url = stripped.split(None, 1)[0]
        if url:
            urls.append(url)
    return urls


def _decode_css_code_point(match: re.Match[str]) -> str:
    value = int(match.group(1), 16)
    return chr(value) if 0 < value <= 0x10FFFF else "\ufffd"


def _css_has_remote_url(css: str) -> bool:
    """True if CSS contains @import or any remote/active url(...) reference."""
    text = _CSS_COMMENT.sub("", css)
    for _ in range(10):
        decoded = _CSS_LINE_CONT.sub("", text)
        decoded = _CSS_HEX_ESC.sub(_decode_css_code_point, decoded)
        decoded = _CSS_CHAR_ESC.sub(r"\1", decoded)
        if decoded == text:
            break
        text = decoded
    return "@import" in text.lower() or bool(_CSS_REMOTE_URL.search(text))


def _resolve_local_href(href: str, page_path: Path = FUNNEL_PAGE) -> Path | None:
    """Resolve a same-origin HTML href relative to ``page_path``."""
    stripped = href.strip()
    if not stripped:
        return None
    raw_path = stripped.split("#", 1)[0].split("?", 1)[0]
    if not raw_path:
        return None
    unquoted = urllib.parse.unquote(raw_path)
    if "\\" in unquoted or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in unquoted):
        return None
    if unquoted.startswith("/"):
        joined = unquoted
    else:
        joined = "/" + posixpath.join(page_path.parent.as_posix(), unquoted)
    normalized = posixpath.normpath(joined).lstrip("/")
    if not normalized or normalized == ".":
        return None
    return Path(normalized)


def _check_safe_url(
    url: str, label: str, problems: list[str], *, allow_http: bool = False
) -> None:
    if "\\" in url:
        problems.append(f"backslash in {label} URL is not allowed on kit funnel page")
        return
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in url):
        problems.append(
            f"control character in {label} URL is not allowed on kit funnel page"
        )
        return
    stripped = url.strip()
    pattern = _ACTIVE_SCHEME if allow_http else _REMOTE_SCHEME
    if pattern.match(stripped):
        problems.append(
            f"remote or active {label} URL is not allowed on kit funnel page"
        )


class _FunnelHtmlGuard(HTMLParser):
    """Verify the rendered funnel page has zero scripts, styles, or remote fetches."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.problems: list[str] = []
        self.stylesheets: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower_tag = tag.lower()
        if lower_tag in _FORBIDDEN_TAGS:
            self.problems.append(
                f"<{lower_tag}> tag is not allowed on the kit funnel page"
            )
            return
        if lower_tag == "meta":
            for name, value in attrs:
                if (
                    name.lower() == "http-equiv"
                    and value is not None
                    and value.strip().lower() == "refresh"
                ):
                    self.problems.append(
                        "<meta http-equiv=refresh> is not allowed on kit funnel page"
                    )
                    return
        link_rel: set[str] = set()
        link_as = ""
        link_hrefs: list[str] = []
        for name, value in attrs:
            attr = name.lower()
            if attr.startswith("on"):
                self.problems.append(f"inline event handler {attr} is not allowed")
            elif attr == "style":
                self.problems.append("inline style attribute is not allowed")
            elif attr == "srcdoc":
                self.problems.append("srcdoc attribute is not allowed")
            elif value is not None:
                if lower_tag == "link":
                    if attr == "rel":
                        link_rel.update(value.lower().split())
                    elif attr == "as":
                        link_as = value.strip().lower()
                    elif attr == "href":
                        link_hrefs.append(value)
                if attr in ("srcset", "imagesrcset"):
                    for candidate in _srcset_urls(value):
                        _check_safe_url(candidate, attr, self.problems)
                elif attr in ("ping", "attributionsrc", "archive"):
                    for token in value.split():
                        _check_safe_url(token, attr, self.problems)
                elif attr in (
                    "src",
                    "poster",
                    "formaction",
                    "action",
                    "data",
                    "background",
                ):
                    _check_safe_url(value, attr, self.problems)
                elif attr in ("href", "xlink:href"):
                    _check_safe_url(
                        value,
                        f"<{lower_tag} {attr}>",
                        self.problems,
                        allow_http=(lower_tag == "a" and attr == "href"),
                    )
        if lower_tag == "link" and link_hrefs:
            is_stylesheet = "stylesheet" in link_rel or (
                "preload" in link_rel and link_as == "style"
            )
            for href in link_hrefs:
                path_part = href.strip().split("#", 1)[0].split("?", 1)[0].lower()
                if is_stylesheet or path_part.endswith(".css"):
                    self.stylesheets.append(href)


def check_funnel_page_html(
    html_text: str,
    *,
    files: Mapping[Path, bytes] | None = None,
    page_path: Path = FUNNEL_PAGE,
) -> None:
    """Refuse the build if the funnel page loads scripts or remote resources."""
    guard = _FunnelHtmlGuard()
    guard.feed(html_text)
    guard.close()
    problems = list(guard.problems)
    if files is not None:
        for href in guard.stylesheets:
            rel = _resolve_local_href(href, page_path=page_path)
            if rel is None:
                continue
            data = files.get(rel)
            if data is not None and _css_has_remote_url(
                data.decode("utf-8", errors="ignore")
            ):
                problems.append(
                    f"linked stylesheet {rel.as_posix()} imports or loads a remote "
                    "URL, which is not allowed on kit funnel page"
                )
    if problems:
        raise KitFunnelError("; ".join(problems))
