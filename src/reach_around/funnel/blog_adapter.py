# SPDX-License-Identifier: Apache-2.0
"""Adapt a ``no-php-no-cry`` D1 aggregate export into a Reach-Around ``Export``.

The blog's Cloudflare Pages analytics database (``no-php-no-cry`` migrations
0001 through 0005) stores privacy-first daily aggregates without a ``site``
column, without unique-visitor counts, with listed-source kind ``'s'``, with
blank country strings for Tor/unknown traffic, and with region/city columns in
``view_geo_daily``.

This adapter fails closed on semi-trusted JSON exports from that database:

* Files are read through Reach-Around's reviewed bounded no-follow reader
  (``O_NOFOLLOW``, ``O_NONBLOCK``, regular file only, size cap).
* JSON must be strict UTF-8 (no BOM, no NUL bytes), with no duplicate keys, no
  ``NaN`` or ``Infinity`` constants, and bounded nesting depth.
* Only the six ``no-php-no-cry`` aggregate tables are accepted
  (``view_daily``, ``view_dim_daily``, ``view_geo_daily``,
  ``click_domain_daily``, ``click_country_daily``, ``click_domain_monthly``).
  Raw tables (``view_events``, ``click_events``), internal registries
  (``referrer_seen``, ``click_domain_seen``), report views, ``kit_events``,
  ``leads``, ``LEADS_DB``, daily visitor-code or salt fields, and any unknown
  table or extra/PII column are refused.
* Adapted ``Export`` rows carry ``site="blog"`` (or the validated site name),
  ``uniques=0``, mapped ``bot_class`` (``h`` or ``a``), ``src_kind='s'`` mapped
  to Reach-Around's closed-list source kind ``'u'``, blank country mapped to
  ``'ZZ'``, and country-only ``view_geo_daily`` with ``region`` and ``city``
  validated then dropped and rolled up so sub-country geo never reaches
  ``grafana-export``.
* Outbound click aggregate tables are strictly validated and omitted from
  ``Export`` because Reach-Around's ``Export`` expects ``link_id`` slugs and
  raw click rows are never fabricated.

Error messages never echo untrusted table names, column names, or field values.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterable
from datetime import date
from pathlib import Path
from typing import Any

from reach_around.config.loader import ConfigError, _read
from reach_around.funnel.export import (
    _CITY,
    _COUNTRY,
    _DAY,
    _FORBIDDEN_NAME,
    _HOST,
    _MONTH,
    _PATH,
    _REGION,
    _SITE,
    _SRC,
    _UTM,
    MAX_EXPORT_BYTES,
    MAX_INT,
    MAX_ROWS,
    Export,
    ExportError,
    _check_int,
    _check_text,
    _safe_name,
    screen_columns,
)

DEFAULT_SITE = "blog"
UNKNOWN_COUNTRY = "ZZ"
MAX_BLOG_EXPORT_BYTES = MAX_EXPORT_BYTES
MAX_BLOG_ROWS = MAX_ROWS
MAX_JSON_DEPTH = 16
MAX_BLOG_REFERRERS_PER_DAY = 20

BLOG_BOT_CLASS_MAP: dict[str, str] = {"h": "h", "a": "a"}
BLOG_SRC_KIND_MAP: dict[str, str] = {
    "d": "d",
    "i": "i",
    "r": "r",
    "s": "u",
    "o": "o",
}
BLOG_NET_VALUES = frozenset(
    {"unknown", "hosting-datacenter", "vpn-proxy", "tor", "other"}
)
BLOG_AGGREGATE_TABLES = frozenset(
    {
        "view_daily",
        "view_dim_daily",
        "view_geo_daily",
        "click_domain_daily",
        "click_country_daily",
        "click_domain_monthly",
    }
)
_BLOG_FORBIDDEN_NAME = re.compile(
    r"(^|_)(visitor_code|visitor_codes|daily_code|daily_codes|visitor|salt|"
    r"leads_db|view_events|click_events|raw_events|kit_events|token|secret|"
    r"phone|ssn)(_|$)|visitorcode|dailycode|leadsdb",
    re.IGNORECASE,
)
_DISALLOWED_COUNTRIES = frozenset({"T1", "XX"})
_CLICK_DOMAIN = re.compile(
    r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+"
)
_VIEW_DAILY_COLS = frozenset(
    {"day", "page", "src_kind", "src", "country", "bot_class", "views"}
)
_VIEW_DIM_COLS = frozenset({"day", "dim", "value", "bot_class", "views"})
_VIEW_GEO_COLS = frozenset({"day", "country", "region", "city", "bot_class", "views"})
_CLICK_DOMAIN_DAILY_COLS = frozenset({"day", "domain", "clicks"})
_CLICK_COUNTRY_DAILY_COLS = frozenset({"day", "country", "clicks"})
_CLICK_DOMAIN_MONTHLY_COLS = frozenset({"month", "domain", "clicks"})


class BlogAdapterError(ExportError):
    """A blog aggregate export could not be read or validated."""


def _is_forbidden_name(name: str) -> bool:
    return bool(_FORBIDDEN_NAME.search(name) or _BLOG_FORBIDDEN_NAME.search(name))


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise BlogAdapterError("duplicate key in the JSON")
        out[key] = value
    return out


def _bad_constant(_: str) -> Any:
    raise BlogAdapterError("NaN and Infinity are not allowed")


def _check_depth_and_floats(data: Any, where: str) -> None:
    """Enforce nesting depth and reject non-finite floats iteratively."""
    stack: list[tuple[Any, int]] = [(data, 1)]
    while stack:
        item, depth = stack.pop()
        if depth > MAX_JSON_DEPTH:
            raise BlogAdapterError(f"{where}: JSON nested too deeply")
        if isinstance(item, float):
            if not math.isfinite(item):
                raise BlogAdapterError(f"{where}: NaN and Infinity are not allowed")
        elif isinstance(item, dict):
            for key, value in item.items():
                if not isinstance(key, str):
                    raise BlogAdapterError(f"{where}: object key must be text")
                stack.append((value, depth + 1))
        elif isinstance(item, list):
            for entry in item:
                stack.append((entry, depth + 1))


def _check_site(site: Any, where: str) -> str:
    if not isinstance(site, str) or not _SITE.fullmatch(site):
        raise BlogAdapterError(f"{where}: site has the wrong form")
    return site


def _check_day(value: Any, where: str) -> str:
    if not isinstance(value, str) or not _DAY.fullmatch(value):
        raise BlogAdapterError(f"{where}: value has the wrong form")
    try:
        date.fromisoformat(value)
    except ValueError:
        raise BlogAdapterError(f"{where}: not a real date") from None
    return value


def _check_month(value: Any, where: str) -> str:
    if not isinstance(value, str) or not _MONTH.fullmatch(value):
        raise BlogAdapterError(f"{where}: value has the wrong form")
    return value


def _check_country(value: Any, where: str) -> str:
    if not isinstance(value, str):
        raise BlogAdapterError(f"{where}: text expected")
    if value == "":
        return UNKNOWN_COUNTRY
    if value in _DISALLOWED_COUNTRIES or not _COUNTRY.fullmatch(value):
        raise BlogAdapterError(f"{where}: value has the wrong form")
    return value


def _check_bot_class(value: Any, where: str) -> str:
    if not isinstance(value, str) or value not in BLOG_BOT_CLASS_MAP:
        raise BlogAdapterError(f"{where}: value is not an allowed blog bot class")
    return BLOG_BOT_CLASS_MAP[value]


def _check_pos_int(value: Any, where: str) -> int:
    try:
        return _check_int(value, low=1, high=MAX_INT, where=where)
    except ExportError as exc:
        raise BlogAdapterError(str(exc)) from None


def _check_screened_text(value: Any, *, pattern: re.Pattern[str], where: str) -> str:
    try:
        return _check_text(value, pattern=pattern, where=where)
    except ExportError as exc:
        raise BlogAdapterError(str(exc)) from None


def _check_page(value: Any, where: str) -> str:
    text = _check_screened_text(value, pattern=_PATH, where=where)
    if any(seg in (".", "..") for seg in text.split("/")):
        raise BlogAdapterError(f"{where}: dot path segments are not allowed")
    return text


def _check_domain(value: Any, where: str) -> str:
    if value == "other":
        return "other"
    if not isinstance(value, str) or not 3 <= len(value) <= 63:
        raise BlogAdapterError(f"{where}: domain has the wrong form")
    text = _check_screened_text(value, pattern=_CLICK_DOMAIN, where=where)
    if not re.search(r"[a-z]", text.rsplit(".", 1)[-1]):
        raise BlogAdapterError(f"{where}: domain must have a valid top-level label")
    return text


def _check_row_columns(
    row: Any, expected: frozenset[str], where: str
) -> dict[str, Any]:
    if not isinstance(row, dict):
        raise BlogAdapterError(f"{where}: a row must be an object")
    try:
        screen_columns(row.keys(), where)
    except ExportError as exc:
        raise BlogAdapterError(str(exc)) from None
    for name in row:
        if _BLOG_FORBIDDEN_NAME.search(name):
            raise BlogAdapterError(
                f"{where}: forbidden column {_safe_name(name)!r}: the export "
                "must not carry per-visitor identifiers, secrets, raw events "
                "or lead data"
            )
        if name not in expected:
            raise BlogAdapterError(f"{where}: unknown column {_safe_name(name)!r}")
    for name in sorted(expected):
        if name not in row:
            raise BlogAdapterError(f"{where}: missing column {name!r}")
    return row


def _adapt_view_daily(
    rows: list[Any], *, site: str, where: str
) -> list[dict[str, Any]]:
    raw_seen: set[tuple[str, str, str, str, str, str]] = set()
    merged: dict[tuple[str, str, str, str, str, str], int] = {}
    for index, raw_row in enumerate(rows, start=1):
        row_where = f"{where}, view_daily row {index}"
        row = _check_row_columns(raw_row, _VIEW_DAILY_COLS, row_where)
        day = _check_day(row["day"], f"{row_where}, column 'day'")
        page = _check_page(row["page"], f"{row_where}, column 'page'")
        src_kind = row["src_kind"]
        if not isinstance(src_kind, str) or src_kind not in BLOG_SRC_KIND_MAP:
            raise BlogAdapterError(
                f"{row_where}, column 'src_kind': value is not an allowed source kind"
            )
        src = _check_screened_text(
            row["src"], pattern=_SRC, where=f"{row_where}, column 'src'"
        )
        if src_kind in ("d", "i") and src:
            raise BlogAdapterError(
                f"{row_where}: a direct or internal view has no source"
            )
        if src_kind == "o" and src not in ("", "other"):
            raise BlogAdapterError(
                f"{row_where}: source of kind 'o' must be empty or 'other'"
            )
        if src_kind == "s" and not _UTM.fullmatch(src):
            raise BlogAdapterError(
                f"{row_where}: listed source label has the wrong form"
            )
        if src_kind == "r":
            if not _HOST.fullmatch(src) or not re.search(
                r"[a-z]", src.rsplit(".", 1)[-1]
            ):
                raise BlogAdapterError(f"{row_where}: referrer must be a host name")
        raw_country = row["country"]
        mapped_country = _check_country(raw_country, f"{row_where}, column 'country'")
        bot_class = _check_bot_class(
            row["bot_class"], f"{row_where}, column 'bot_class'"
        )
        views = _check_pos_int(row["views"], f"{row_where}, column 'views'")

        raw_key = (day, page, src_kind, src, raw_country, bot_class)
        if raw_key in raw_seen:
            raise BlogAdapterError(f"{row_where}: view_daily repeats an earlier key")
        raw_seen.add(raw_key)

        mapped_src_kind = BLOG_SRC_KIND_MAP[src_kind]
        out_key = (day, page, mapped_src_kind, src, mapped_country, bot_class)
        total = merged.get(out_key, 0) + views
        if total > MAX_INT:
            raise BlogAdapterError(f"{row_where}: merged view count out of range")
        merged[out_key] = total

    # Blog deployment contract: cap referrers to top 20 per day, folding the
    # remainder into src_kind='o', src='other' with deterministic tie-breaking.
    ref_totals_by_day: dict[str, dict[str, int]] = {}
    for (day, _page, src_kind, src, _country, _bot_class), views in merged.items():
        if src_kind == "r":
            day_refs = ref_totals_by_day.setdefault(day, {})
            day_refs[src] = day_refs.get(src, 0) + views

    kept_refs_by_day: dict[str, set[str]] = {}
    for day, day_refs in ref_totals_by_day.items():
        if len(day_refs) > MAX_BLOG_REFERRERS_PER_DAY:
            ranked = sorted(day_refs.items(), key=lambda item: (-item[1], item[0]))
            kept_refs_by_day[day] = {
                host for host, _ in ranked[:MAX_BLOG_REFERRERS_PER_DAY]
            }

    if kept_refs_by_day:
        capped: dict[tuple[str, str, str, str, str, str], int] = {}
        for (
            day,
            page,
            mapped_src_kind,
            src,
            mapped_country,
            bot_class,
        ), views in merged.items():
            kept = kept_refs_by_day.get(day)
            if mapped_src_kind == "r" and kept is not None and src not in kept:
                out_key = (day, page, "o", "other", mapped_country, bot_class)
            else:
                out_key = (day, page, mapped_src_kind, src, mapped_country, bot_class)
            total = capped.get(out_key, 0) + views
            if total > MAX_INT:
                raise BlogAdapterError(
                    f"{where}: folded referrer view count out of range"
                )
            capped[out_key] = total
        merged = capped

    return [
        {
            "site": site,
            "day": day,
            "page": page,
            "src_kind": mapped_src_kind,
            "src": src,
            "country": mapped_country,
            "bot_class": bot_class,
            "views": views,
            "uniques": 0,
        }
        for (
            day,
            page,
            mapped_src_kind,
            src,
            mapped_country,
            bot_class,
        ), views in sorted(merged.items())
    ]


def _adapt_view_dim_daily(
    rows: list[Any], *, site: str, where: str
) -> list[dict[str, Any]]:
    seen: set[tuple[str, str, str, str]] = set()
    cleaned: list[tuple[tuple[str, str, str, str], int]] = []
    for index, raw_row in enumerate(rows, start=1):
        row_where = f"{where}, view_dim_daily row {index}"
        row = _check_row_columns(raw_row, _VIEW_DIM_COLS, row_where)
        day = _check_day(row["day"], f"{row_where}, column 'day'")
        dim = row["dim"]
        if dim != "net":
            raise BlogAdapterError(
                f"{row_where}, column 'dim': only 'net' is allowed for blog exports"
            )
        value = row["value"]
        if not isinstance(value, str) or value not in BLOG_NET_VALUES:
            raise BlogAdapterError(
                f"{row_where}, column 'value': unknown network class"
            )
        bot_class = _check_bot_class(
            row["bot_class"], f"{row_where}, column 'bot_class'"
        )
        views = _check_pos_int(row["views"], f"{row_where}, column 'views'")
        key = (day, dim, value, bot_class)
        if key in seen:
            raise BlogAdapterError(
                f"{row_where}: view_dim_daily repeats an earlier key"
            )
        seen.add(key)
        cleaned.append((key, views))

    return [
        {
            "site": site,
            "day": day,
            "dim": dim,
            "value": value,
            "bot_class": bot_class,
            "views": views,
            "uniques": 0,
        }
        for (day, dim, value, bot_class), views in sorted(cleaned)
    ]


def _adapt_view_geo_daily(
    rows: list[Any], *, site: str, where: str
) -> list[dict[str, Any]]:
    raw_seen: set[tuple[str, str, str, str, str]] = set()
    rolled_up: dict[tuple[str, str, str], int] = {}
    for index, raw_row in enumerate(rows, start=1):
        row_where = f"{where}, view_geo_daily row {index}"
        row = _check_row_columns(raw_row, _VIEW_GEO_COLS, row_where)
        day = _check_day(row["day"], f"{row_where}, column 'day'")
        raw_country = row["country"]
        mapped_country = _check_country(raw_country, f"{row_where}, column 'country'")
        # Screen region and city before dropping them so hostile values fail closed.
        region = _check_screened_text(
            row["region"], pattern=_REGION, where=f"{row_where}, column 'region'"
        )
        city = _check_screened_text(
            row["city"], pattern=_CITY, where=f"{row_where}, column 'city'"
        )
        bot_class = _check_bot_class(
            row["bot_class"], f"{row_where}, column 'bot_class'"
        )
        views = _check_pos_int(row["views"], f"{row_where}, column 'views'")

        raw_key = (day, raw_country, region, city, bot_class)
        if raw_key in raw_seen:
            raise BlogAdapterError(
                f"{row_where}: view_geo_daily repeats an earlier key"
            )
        raw_seen.add(raw_key)

        out_key = (day, mapped_country, bot_class)
        total = rolled_up.get(out_key, 0) + views
        if total > MAX_INT:
            raise BlogAdapterError(f"{row_where}: merged geo view count out of range")
        rolled_up[out_key] = total

    return [
        {
            "site": site,
            "day": day,
            "country": mapped_country,
            "region": "",
            "city": "",
            "bot_class": bot_class,
            "views": views,
            "uniques": 0,
        }
        for (day, mapped_country, bot_class), views in sorted(rolled_up.items())
    ]


def _validate_click_domain_daily(rows: list[Any], *, where: str) -> None:
    seen: set[tuple[str, str]] = set()
    for index, raw_row in enumerate(rows, start=1):
        row_where = f"{where}, click_domain_daily row {index}"
        row = _check_row_columns(raw_row, _CLICK_DOMAIN_DAILY_COLS, row_where)
        day = _check_day(row["day"], f"{row_where}, column 'day'")
        domain = _check_domain(row["domain"], f"{row_where}, column 'domain'")
        _check_pos_int(row["clicks"], f"{row_where}, column 'clicks'")
        key = (day, domain)
        if key in seen:
            raise BlogAdapterError(
                f"{row_where}: click_domain_daily repeats an earlier key"
            )
        seen.add(key)


def _validate_click_country_daily(rows: list[Any], *, where: str) -> None:
    seen: set[tuple[str, str]] = set()
    for index, raw_row in enumerate(rows, start=1):
        row_where = f"{where}, click_country_daily row {index}"
        row = _check_row_columns(raw_row, _CLICK_COUNTRY_DAILY_COLS, row_where)
        day = _check_day(row["day"], f"{row_where}, column 'day'")
        raw_country = row["country"]
        _check_country(raw_country, f"{row_where}, column 'country'")
        _check_pos_int(row["clicks"], f"{row_where}, column 'clicks'")
        key = (day, raw_country)
        if key in seen:
            raise BlogAdapterError(
                f"{row_where}: click_country_daily repeats an earlier key"
            )
        seen.add(key)


def _validate_click_domain_monthly(rows: list[Any], *, where: str) -> None:
    seen: set[tuple[str, str]] = set()
    for index, raw_row in enumerate(rows, start=1):
        row_where = f"{where}, click_domain_monthly row {index}"
        row = _check_row_columns(raw_row, _CLICK_DOMAIN_MONTHLY_COLS, row_where)
        month = _check_month(row["month"], f"{row_where}, column 'month'")
        domain = _check_domain(row["domain"], f"{row_where}, column 'domain'")
        _check_pos_int(row["clicks"], f"{row_where}, column 'clicks'")
        key = (month, domain)
        if key in seen:
            raise BlogAdapterError(
                f"{row_where}: click_domain_monthly repeats an earlier key"
            )
        seen.add(key)


def adapt_blog_export(
    data: Any,
    *,
    site: str = DEFAULT_SITE,
    source_name: str = "blog-export",
) -> Export:
    """Validate and adapt a parsed ``no-php-no-cry`` aggregate dict into ``Export``."""
    where = source_name
    validated_site = _check_site(site, where)
    _check_depth_and_floats(data, where)
    if not isinstance(data, dict):
        raise BlogAdapterError(f"{where}: expected a JSON object")
    extra = set(data) - {"version", "tables"}
    if extra:
        raise BlogAdapterError(f"{where}: unexpected top-level key")
    if "version" in data:
        version = data["version"]
        if isinstance(version, bool) or version != 1:
            raise BlogAdapterError(f"{where}: unsupported export version")
    raw_tables = data.get("tables")
    if not isinstance(raw_tables, dict) or not raw_tables:
        raise BlogAdapterError(f"{where}: expected a non-empty 'tables' object")

    total_rows = 0
    validated_tables: dict[str, list[Any]] = {}
    for table_name, rows in raw_tables.items():
        if not isinstance(table_name, str):
            raise BlogAdapterError(f"{where}: table name must be text")
        if _is_forbidden_name(table_name):
            raise BlogAdapterError(
                f"{where}: forbidden table {_safe_name(table_name)!r}: the export "
                "must not carry addresses, user agents, headers, per-visitor "
                "identifiers, raw events or lead data"
            )
        if table_name not in BLOG_AGGREGATE_TABLES:
            raise BlogAdapterError(
                f"{where}: table {_safe_name(table_name)!r} is not an allowed blog "
                "aggregate table"
            )
        if not isinstance(rows, list):
            raise BlogAdapterError(
                f"{where}: table {table_name!r} must be a list of rows"
            )
        total_rows += len(rows)
        if total_rows > MAX_BLOG_ROWS:
            raise BlogAdapterError(f"{where}: more than {MAX_BLOG_ROWS} rows")
        validated_tables[table_name] = rows

    export = Export()
    if "view_daily" in validated_tables:
        export.view_daily = _adapt_view_daily(
            validated_tables["view_daily"], site=validated_site, where=where
        )
        export.present.add("view_daily")
    if "view_dim_daily" in validated_tables:
        export.view_dim_daily = _adapt_view_dim_daily(
            validated_tables["view_dim_daily"], site=validated_site, where=where
        )
        export.present.add("view_dim_daily")
    if "view_geo_daily" in validated_tables:
        export.view_geo_daily = _adapt_view_geo_daily(
            validated_tables["view_geo_daily"], site=validated_site, where=where
        )
        export.present.add("view_geo_daily")
    if "click_domain_daily" in validated_tables:
        _validate_click_domain_daily(
            validated_tables["click_domain_daily"], where=where
        )
    if "click_country_daily" in validated_tables:
        _validate_click_country_daily(
            validated_tables["click_country_daily"], where=where
        )
    if "click_domain_monthly" in validated_tables:
        _validate_click_domain_monthly(
            validated_tables["click_domain_monthly"], where=where
        )
    return export


def parse_blog_export(
    raw: bytes,
    *,
    site: str = DEFAULT_SITE,
    source_name: str = "blog-export",
) -> Export:
    """Parse strict UTF-8 JSON bytes from a ``no-php-no-cry`` export into ``Export``."""
    where = source_name
    if len(raw) > MAX_BLOG_EXPORT_BYTES:
        raise BlogAdapterError(
            f"{where}: file too large (limit {MAX_BLOG_EXPORT_BYTES} bytes)"
        )
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise BlogAdapterError(f"{where}: not valid UTF-8") from None
    if text.startswith("\ufeff"):
        raise BlogAdapterError(f"{where}: UTF-8 BOM is not allowed")
    if "\x00" in text:
        raise BlogAdapterError(f"{where}: NUL bytes are not allowed")
    try:
        data = json.loads(
            text,
            object_pairs_hook=_no_duplicates,
            parse_constant=_bad_constant,
        )
    except BlogAdapterError as exc:
        raise BlogAdapterError(f"{where}: {exc}") from None
    except RecursionError:
        raise BlogAdapterError(f"{where}: JSON nested too deeply") from None
    except ValueError:
        raise BlogAdapterError(f"{where}: not valid JSON") from None
    return adapt_blog_export(data, site=site, source_name=where)


def load_blog_export(
    path: Path,
    *,
    site: str = DEFAULT_SITE,
    max_bytes: int = MAX_BLOG_EXPORT_BYTES,
) -> Export:
    """Read and adapt a ``no-php-no-cry`` D1 aggregate JSON file into ``Export``."""
    where = path.name
    if (
        isinstance(max_bytes, bool)
        or not isinstance(max_bytes, int)
        or not 1 <= max_bytes <= MAX_BLOG_EXPORT_BYTES
    ):
        raise BlogAdapterError(f"{where}: invalid byte limit")
    try:
        raw = _read(path, max_bytes)
    except ConfigError as exc:
        raise BlogAdapterError(f"{where}: {exc.message}") from None
    return parse_blog_export(raw, site=site, source_name=where)


def load_blog_exports(
    paths: Iterable[Path],
    *,
    site: str = DEFAULT_SITE,
    max_bytes: int = MAX_BLOG_EXPORT_BYTES,
) -> Export:
    """Read one or more ``no-php-no-cry`` aggregate JSON files without overlap."""
    path_list = list(paths)
    if not path_list:
        raise BlogAdapterError("at least one blog export file is required")
    if len(path_list) == 1:
        return load_blog_export(path_list[0], site=site, max_bytes=max_bytes)

    combined = Export()
    total_rows = 0
    for path in path_list:
        part = load_blog_export(path, site=site, max_bytes=max_bytes)
        overlap = combined.present & part.present
        if overlap:
            raise BlogAdapterError(
                f"{path.name}: duplicate table in blog export inputs"
            )
        if "view_daily" in part.present:
            combined.view_daily = part.view_daily
            total_rows += len(part.view_daily)
        if "view_dim_daily" in part.present:
            combined.view_dim_daily = part.view_dim_daily
            total_rows += len(part.view_dim_daily)
        if "view_geo_daily" in part.present:
            combined.view_geo_daily = part.view_geo_daily
            total_rows += len(part.view_geo_daily)
        combined.present.update(part.present)
        if total_rows > MAX_BLOG_ROWS:
            raise BlogAdapterError(f"more than {MAX_BLOG_ROWS} rows across inputs")
    return combined
