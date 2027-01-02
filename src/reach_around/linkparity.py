# SPDX-License-Identifier: Apache-2.0
"""Compare the links in a built site with an owner-supplied export.

Nothing here touches the network: a redirect is known only if the owner lists
it in a redirect map. Results carry counts and generated synthetic references,
never an input-derived id, page name, URL, label, tab title, or disclosure
string, because the output is pasted into a public pull request.

The scope of the link comparison is a fixed list (see ``SCOPE``). In addition,
the cutover gate checks:
- internal ``tab:`` target resolution and matching (no broken or skipped
  internal targets),
- affiliate ``rel="sponsored"`` attributes and non-empty footer disclosures,
- tab bar and stack screen navigation links, labels, order, and
  ``aria-current`` against ``--config`` and/or ``tabs`` in the JSON export,
- optional ``--manifest`` cross-checks against the built ``BuildManifest``
  (links, destination kinds, and optional published pages and redirects).
"""

from __future__ import annotations

import csv
import errno
import io
import json
import os
import posixpath
import re
import stat
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from reach_around.config.blocks import Platforms
from reach_around.config.hoplabel import HOP_PARAM, check_hop_label
from reach_around.config.loader import ConfigError
from reach_around.config.models import (
    SCREEN_PATHS,
    Link,
    Section,
    SiteConfig,
    load_site_config,
)
from reach_around.config.tablinks import is_tab_ref, parse_tab_ref
from reach_around.site.redirects import render_redirects

MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_ROWS = 10_000
MAX_PAGES = 500
MAX_TABS = 50

# The anchor classes the link comparison covers, with where each is collected.
# "once" kinds repeat on every tab, so they are read from the root page only.
SCOPE: dict[str, bool] = {"social": True, "link": False, "profile-button": True}

_TRACKING_EXACT = {"fbclid", "gclid", "dclid", "msclkid", "igshid", "mc_cid", "mc_eid"}
_DEFAULT_PORTS = {"http": 80, "https": 443}
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
_SAFE_PAGE_RE = re.compile(r"^[A-Za-z0-9._~-]+(?:/[A-Za-z0-9._~-]+)*$")
_DEST_KINDS = frozenset({"link", "social_icon"})
_MANIFEST_KEYS = frozenset(
    {
        "links",
        "destination_kinds",
        "lead_retention_days",
        "quote_retention_days",
        "alerts_config",
        "pages",
        "redirects",
    }
)
_EXPORT_LINK_KEYS = frozenset({"url", "label", "affiliate"})
_EXPORT_TOP_KEYS = frozenset({"links", "tabs"})
_EXPORT_TAB_KEYS = frozenset({"title", "id"})
_REDIRECT_STATUSES = frozenset({301, 302})
_MAX_REDIRECT_PATH = 201
_REDIRECT_SOURCE_RE = re.compile(r"^/[A-Za-z0-9._~-]+(?:/[A-Za-z0-9._~-]+)*/?$")
_REDIRECT_TARGET_RE = re.compile(
    r"^/(?:[A-Za-z0-9._~-]+(?:/[A-Za-z0-9._~-]+)*/?)?(?:#[A-Za-z0-9._~-]+)?$"
)
_SYNTHETIC_REF_RE = re.compile(
    r"^(?:"
    r"(?:export|site|rule|extra|ref)#\d{1,9}"
    r"|page#\d{1,9}(?::(?:(?:social|link|profile-button|platform)#\d{1,9}"
    r"|missing-nav|unexpected-nav|tabs-mismatch|aria-current"
    r"|broken-nav-target|duplicate-nav-target|non-tab-nav-target))?"
    r"|missing-page:(?:page|tab|screen)#\d{1,9}"
    r"|missing-section:tab#\d{1,9}"
    r"|config:(?:social#\d{1,9}|tab#\d{1,9}(?::(?:link|platform)#\d{1,9})?)"
    r"|manifest:(?:link|page)#\d{1,9}"
    r"|(?:missing|extra):(?:manifest|site):page#\d{1,9}"
    r"|(?:missing|unexpected):_redirects"
    r")$"
)


def _safe_report_ref(ref: str, fallback: str) -> str:
    """Allow only generated synthetic references to reach Report/render output."""
    if len(ref) <= 64 and _SYNTHETIC_REF_RE.fullmatch(ref):
        return ref
    return fallback


class ParityError(Exception):
    """The comparison cannot be made (exit 2). The message never holds a value."""


@dataclass(frozen=True)
class Entry:
    ref: str  # validated slug or synthetic position; render() uses report_ref only
    url: str  # normalized http(s) URL or canonical tab:<id>[#<fragment>]
    label: str  # normalized
    affiliate: bool | None = None
    page: str = ""
    kind: str = ""
    ident: str = ""
    internal: bool = False
    report_ref: str = ""  # generated bounded synthetic ref for Report / render()


@dataclass(frozen=True)
class ExpectedTab:
    label: str  # normalized
    tab_id: str | None = None


@dataclass(frozen=True)
class ExpectedExport:
    entries: list[Entry]
    tabs: list[ExpectedTab] | None = None


@dataclass(frozen=True)
class SiteTabNav:
    target: str | None  # normalized page dir ("" for root) or None if broken
    label: str  # normalized
    current: bool
    broken: bool = False


@dataclass(frozen=True)
class ManifestAnchor:
    ref: str
    url: str  # normalized
    dest_kind: str  # "link" or "social_icon"
    ident: str  # data-link-id or ""
    page: str


@dataclass(frozen=True)
class RedirectRule:
    source: str
    target: str
    status: int | None = None


@dataclass(frozen=True)
class ManifestData:
    links: dict[str, str]  # id -> normalized URL
    destination_kinds: dict[str, str] | None = None
    lead_retention_days: int | None = None
    quote_retention_days: int | None = None
    alerts_config: str | None = None
    pages: set[str] | None = None  # relative POSIX .html paths
    redirects: tuple[RedirectRule, ...] | None = None
    redirects_expand_slash: bool = False


@dataclass
class SiteLinks:
    entries: list[Entry] = field(default_factory=list)
    internal: int = 0
    pages: int = 0
    icon_row_differs: int = 0
    broken_internal: list[str] = field(default_factory=list)
    affiliate_mismatch: list[str] = field(default_factory=list)
    missing_disclosure: list[str] = field(default_factory=list)
    page_disclosures: dict[str, bool] = field(default_factory=dict)
    tab_pages: list[str] = field(default_factory=list)
    page_refs: dict[str, str] = field(default_factory=dict)
    tab_nav_by_page: dict[str, list[SiteTabNav]] = field(default_factory=dict)
    section_ids: set[str] = field(default_factory=set)
    published_pages: set[str] = field(default_factory=set)
    published_page_refs: dict[str, str] = field(default_factory=dict)
    manifest_anchors: list[ManifestAnchor] = field(default_factory=list)
    built_redirects: list[RedirectRule] | None = None
    root_tab_id: str | None = None
    internal_platform_targets: list[tuple[str, str, str]] = field(default_factory=list)
    external_platform_targets: list[tuple[str, str, str]] = field(default_factory=list)


def normalize_url(url: str) -> str:
    parts = urlsplit(url.strip())
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    host_part = f"[{host}]" if ":" in host else host
    port = parts.port
    netloc = (
        host_part
        if port is None or port == _DEFAULT_PORTS.get(scheme)
        else (f"{host_part}:{port}")
    )
    query = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if not (k.lower().startswith("utm_") or k.lower() in _TRACKING_EXACT)
    ]
    return urlunsplit((scheme, netloc, parts.path or "/", urlencode(query), ""))


def strip_hop(url: str) -> str:
    """Drop the one ``h=<label>`` the build writes on an internal link (#593).

    Only a built page can carry it, so only the built side is stripped; the
    export is compared as the owner wrote it. A repeated or malformed ``h`` is
    left alone (the writer never produces one), so it still shows as a diff.
    """
    parts = urlsplit(url.strip())
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    ours = [i for i, (k, v) in enumerate(pairs) if k == HOP_PARAM]
    if len(ours) != 1:
        return url
    try:
        check_hop_label(pairs[ours[0]][1])
    except ValueError:
        return url
    kept = [p for i, p in enumerate(parts.query.split("&")) if i != ours[0]]
    if len(kept) != len(pairs) - 1:
        return url  # the query did not split the way it parsed: do not guess
    return urlunsplit(parts._replace(query="&".join(kept)))


def normalize_label(label: str) -> str:
    return " ".join(label.split()).casefold()


def _is_external(url: str) -> bool:
    return url.strip().lower().startswith(("http://", "https://"))


def _valid_url(url: object) -> bool:
    if not isinstance(url, str) or not _is_external(url):
        return False
    try:
        parts = urlsplit(url.strip())
        if parts.username is not None or parts.password is not None:
            return False  # userinfo would be dropped by normalization
        return bool(parts.hostname) and parts.port != 0
    except ValueError:  # a bad port or bracketed host
        return False


def _canonical_tab_ref(url: str) -> str:
    tab_id, fragment = parse_tab_ref(url)
    return f"tab:{tab_id}" if fragment is None else f"tab:{tab_id}#{fragment}"


def _dedupe(items: list[str]) -> list[str]:
    return list(dict.fromkeys(items))


# ---- reading files ---------------------------------------------------------


def _read_fd(fd: int, what: str) -> str:
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ParityError(f"{what} is not a regular file")
        if info.st_size > MAX_FILE_BYTES:
            raise ParityError(f"{what} is larger than {MAX_FILE_BYTES // 1024} KiB")
        with os.fdopen(fd, "rb", closefd=False) as handle:
            data = handle.read(MAX_FILE_BYTES + 1)
    except OSError:
        raise ParityError(f"{what} cannot be read") from None
    finally:
        os.close(fd)
    if len(data) > MAX_FILE_BYTES:
        raise ParityError(f"{what} is larger than {MAX_FILE_BYTES // 1024} KiB")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ParityError(f"{what} is not UTF-8 text") from None


def _read_text(path: Path, what: str) -> str:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ParityError(f"{what} is not a regular file") from None
        raise ParityError(f"{what} cannot be read") from None
    return _read_fd(fd, what)


def _read_optional_text(path: Path, what: str) -> str | None:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ParityError(f"{what} is not a regular file") from None
        raise ParityError(f"{what} cannot be read") from None
    return _read_fd(fd, what)


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    seen: dict[str, Any] = {}
    for key, value in pairs:
        if key in seen:
            raise ValueError("duplicate key")
        seen[key] = value
    return seen


def _reject_json_constant(_value: str) -> Any:
    raise ValueError("non-standard JSON constant")


def _load_json(text: str, what: str) -> Any:
    try:
        return json.loads(
            text,
            object_pairs_hook=_no_duplicate_keys,
            parse_constant=_reject_json_constant,
        )
    except (ValueError, RecursionError):
        raise ParityError(f"{what} is not valid JSON (or repeats a key)") from None


def load_config(path: Path) -> SiteConfig:
    """Load and validate a site YAML config without leaking values."""
    try:
        return load_site_config(path)
    except ConfigError:
        raise ParityError("the site config is not valid") from None


def _parse_bool_cell(value: str, row: int) -> bool:
    folded = value.strip().lower()
    if folded == "true":
        return True
    if folded == "false":
        return False
    raise ParityError(f"export row {row}: affiliate must be true or false")


def _rows_from_csv(text: str, what: str, columns: tuple[str, ...]) -> list[list[str]]:
    reader = csv.reader(io.StringIO(text))
    try:
        rows = list(reader)
    except csv.Error:
        raise ParityError(f"{what} is not valid CSV") from None
    if not rows:
        raise ParityError(f"{what} is empty")
    header = [c.strip().lower() for c in rows[0]]
    if header != list(columns):
        raise ParityError(f"{what} needs the header row: {','.join(columns)}")
    return rows[1:]


def _parse_expected_tabs(raw_tabs: Any) -> list[ExpectedTab]:
    if not isinstance(raw_tabs, list) or not raw_tabs:
        raise ParityError("the export tabs field must be a non-empty list")
    if len(raw_tabs) > MAX_TABS:
        raise ParityError(f"the export tabs list has more than {MAX_TABS} entries")
    tabs: list[ExpectedTab] = []
    for index, item in enumerate(raw_tabs, start=1):
        if isinstance(item, str):
            if not item.strip():
                raise ParityError(f"export tab {index}: title must be non-empty text")
            tabs.append(ExpectedTab(label=normalize_label(item)))
        elif isinstance(item, dict):
            if not set(item).issubset(_EXPORT_TAB_KEYS):
                raise ParityError(f"export tab {index}: unknown field")
            title = item.get("title")
            if not isinstance(title, str) or not title.strip():
                raise ParityError(f"export tab {index}: title must be non-empty text")
            tab_id = item.get("id")
            if tab_id is not None and (
                not isinstance(tab_id, str) or not _SLUG_RE.fullmatch(tab_id)
            ):
                raise ParityError(f"export tab {index}: id must be a valid tab slug")
            tabs.append(ExpectedTab(label=normalize_label(title), tab_id=tab_id))
        else:
            raise ParityError(f"export tab {index}: must be a string or object")
    return tabs


def _parse_export_entry(
    number: int,
    row: int,
    url: object,
    label: object,
    affiliate: object,
    *,
    has_affiliate: bool,
) -> Entry:
    internal = False
    if isinstance(url, str) and is_tab_ref(url.strip()):
        try:
            normalized_url = _canonical_tab_ref(url.strip())
        except ValueError:
            raise ParityError(
                f"export row {row}: url must be a valid http, https or tab: URL"
            ) from None
        internal = True
    elif _valid_url(url):
        normalized_url = normalize_url(str(url))
    else:
        raise ParityError(f"export row {row}: url must be an http, https or tab: URL")
    if not isinstance(label, str) or not label.strip():
        raise ParityError(f"export row {row}: label must be non-empty text")
    aff_value: bool | None = None
    if has_affiliate:
        if type(affiliate) is not bool:
            raise ParityError(f"export row {row}: affiliate must be true or false")
        aff_value = affiliate
    return Entry(
        f"export#{number}",
        normalized_url,
        normalize_label(label),
        affiliate=aff_value,
        internal=internal,
        report_ref=f"export#{number}",
    )


def load_expected_export(path: Path) -> ExpectedExport:
    """Read the owner's export: links (``url``, ``label``, optional ``affiliate``)
    and optional JSON ``tabs`` list (see docs/parity.md).
    """
    text = _read_text(path, "the export")
    suffix = path.suffix.lower()
    tabs: list[ExpectedTab] | None = None
    entries: list[Entry] = []

    if suffix == ".csv":
        reader = csv.reader(io.StringIO(text))
        try:
            rows = list(reader)
        except csv.Error:
            raise ParityError("the export is not valid CSV") from None
        if not rows:
            raise ParityError("the export is empty")
        header = [c.strip().lower() for c in rows[0]]
        if header == ["url", "label"]:
            width = 2
        elif header == ["url", "label", "affiliate"]:
            width = 3
        else:
            raise ParityError(
                "the export needs the header row: url,label (or url,label,affiliate)"
            )
        data_rows = [r for r in rows[1:] if r]
        if not data_rows:
            raise ParityError("the export has no links")
        if len(data_rows) > MAX_ROWS:
            raise ParityError(f"the export has more than {MAX_ROWS} rows")
        for number, raw_row in enumerate(data_rows, start=1):
            row_no = number + 1
            if len(raw_row) != width:
                raise ParityError(f"export row {row_no}: wrong number of columns")
            aff: bool | None = (
                _parse_bool_cell(raw_row[2], row_no) if width == 3 else None
            )
            entries.append(
                _parse_export_entry(
                    number,
                    row_no,
                    raw_row[0],
                    raw_row[1],
                    aff,
                    has_affiliate=(width == 3),
                )
            )
        return ExpectedExport(entries=entries, tabs=None)

    if suffix == ".json":
        data = _load_json(text, "the export")
        if isinstance(data, dict):
            if not set(data).issubset(_EXPORT_TOP_KEYS):
                raise ParityError("the export has an unknown top-level field")
            if "tabs" in data:
                tabs = _parse_expected_tabs(data["tabs"])
            raw_links = data.get("links")
        else:
            raw_links = data
        if not isinstance(raw_links, list):
            raise ParityError("the export must be a list of objects")
        if not raw_links:
            raise ParityError("the export has no links")
        if len(raw_links) > MAX_ROWS:
            raise ParityError(f"the export has more than {MAX_ROWS} rows")
        for number, item in enumerate(raw_links, start=1):
            if not isinstance(item, dict):
                raise ParityError(f"export row {number}: must be an object")
            if not set(item).issubset(_EXPORT_LINK_KEYS):
                raise ParityError(f"export row {number}: unknown field")
            has_aff = "affiliate" in item
            entries.append(
                _parse_export_entry(
                    number,
                    number,
                    item.get("url"),
                    item.get("label"),
                    item.get("affiliate"),
                    has_affiliate=has_aff,
                )
            )
        return ExpectedExport(entries=entries, tabs=tabs)

    raise ParityError("the export must be a .csv or .json file")


def load_expected(path: Path) -> list[Entry]:
    """The owner's export: rows of ``url`` and ``label`` (see docs/parity.md)."""
    return load_expected_export(path).entries


def _pairs_from_json(data: Any, what: str, keys: tuple[str, str]) -> list[list[Any]]:
    if not isinstance(data, list):
        raise ParityError(f"{what} must be a list of objects")
    allowed = set(keys)
    out: list[list[Any]] = []
    for idx, item in enumerate(data, start=1):
        if not isinstance(item, dict):
            raise ParityError(f"{what} row {idx}: must be an object")
        if not set(item).issubset(allowed):
            raise ParityError(f"{what} row {idx}: unknown field")
        out.append([item.get(keys[0]), item.get(keys[1])])
    return out


def _load_pairs(path: Path, what: str, keys: tuple[str, str]) -> list[list[Any]]:
    text = _read_text(path, what)
    suffix = path.suffix.lower()
    if suffix == ".csv":
        rows = _rows_from_csv(text, what, keys)
        out: list[list[Any]] = []
        for row in rows:
            if not row:
                continue
            out.append(row if len(row) == 2 else [None, None])
        return out
    if suffix == ".json":
        return _pairs_from_json(_load_json(text, what), what, keys)
    raise ParityError(f"{what} must be a .csv or .json file")


def load_redirects(path: Path) -> dict[str, set[str]]:
    """Owner-listed redirects (``from``, ``to``), made two-way for matching."""
    pairs = _load_pairs(path, "the redirect map", ("from", "to"))
    if len(pairs) > MAX_ROWS:
        raise ParityError(f"the redirect map has more than {MAX_ROWS} rows")
    graph: dict[str, set[str]] = {}
    for number, (src, dst) in enumerate(pairs, start=1):
        if not _valid_url(src) or not _valid_url(dst):
            raise ParityError(f"redirect row {number}: both must be http(s) URLs")
        a, b = normalize_url(str(src)), normalize_url(str(dst))
        graph.setdefault(a, set()).add(b)
        graph.setdefault(b, set()).add(a)
    return graph


def _normalize_manifest_page(raw: object) -> str:
    if not isinstance(raw, str):
        raise ParityError("the manifest pages list contains a non-string entry")
    value = raw.strip()
    if not value or any(ch.isspace() or not ch.isprintable() for ch in value):
        raise ParityError("the manifest pages list contains an invalid page path")
    if value == "/":
        return "index.html"
    if value.startswith("/"):
        value = value.lstrip("/")
    if value.endswith("/"):
        value = value + "index.html"
    elif not value.endswith(".html"):
        value = value + "/index.html"
    parts = value.split("/")
    if (
        not _SAFE_PAGE_RE.fullmatch(value)
        or any(p in (".", "..") for p in parts)
        or "\\" in value
    ):
        raise ParityError("the manifest pages list contains an unsafe page path")
    return value


def _has_raw_redirect_junk(value: str) -> bool:
    """True for surrounding whitespace or any control/non-printable character."""
    return value != value.strip() or any(
        ch.isspace() or not ch.isprintable() for ch in value
    )


def _check_redirect_source(value: object, what: str) -> str:
    if not isinstance(value, str):
        raise ParityError(f"{what} must be a string path")
    if _has_raw_redirect_junk(value):
        raise ParityError(f"{what} must be a valid root-relative path")
    text = value
    if (
        not text
        or len(text) > _MAX_REDIRECT_PATH
        or not _REDIRECT_SOURCE_RE.fullmatch(text)
        or any(part in (".", "..") for part in text.split("/"))
    ):
        raise ParityError(f"{what} must be a valid root-relative path")
    return text


def _check_redirect_target(value: object, what: str) -> str:
    if not isinstance(value, str):
        raise ParityError(f"{what} must be a string path")
    if _has_raw_redirect_junk(value):
        raise ParityError(f"{what} must be a valid root-relative target path")
    text = value
    path_only = text.split("#", 1)[0]
    if (
        not text
        or len(text) > _MAX_REDIRECT_PATH
        or not _REDIRECT_TARGET_RE.fullmatch(text)
        or any(part in (".", "..") for part in path_only.split("/"))
    ):
        raise ParityError(f"{what} must be a valid root-relative target path")
    return text


def _parse_manifest_redirects(
    raw: object,
) -> tuple[tuple[RedirectRule, ...], bool]:
    rules: list[RedirectRule] = []
    if isinstance(raw, dict):
        if len(raw) > MAX_ROWS:
            raise ParityError(f"the manifest has more than {MAX_ROWS} redirects")
        for src, dst in raw.items():
            rules.append(
                RedirectRule(
                    _check_redirect_source(src, "manifest redirect source"),
                    _check_redirect_target(dst, "manifest redirect target"),
                    None,
                )
            )
        return tuple(rules), True
    if isinstance(raw, list):
        if len(raw) > MAX_ROWS:
            raise ParityError(f"the manifest has more than {MAX_ROWS} redirects")
        for idx, item in enumerate(raw, start=1):
            if not isinstance(item, dict):
                raise ParityError(f"manifest redirect {idx}: must be an object")
            allowed = {"from", "to", "source", "target", "status"}
            if not set(item).issubset(allowed):
                raise ParityError(f"manifest redirect {idx}: unknown field")
            if "from" in item and "source" in item:
                raise ParityError(
                    f"manifest redirect {idx}: cannot set both from and source"
                )
            if "to" in item and "target" in item:
                raise ParityError(
                    f"manifest redirect {idx}: cannot set both to and target"
                )
            src = item.get("from", item.get("source"))
            dst = item.get("to", item.get("target"))
            status = item.get("status")
            if status is not None and (
                type(status) is not int or status not in _REDIRECT_STATUSES
            ):
                raise ParityError(f"manifest redirect {idx}: status must be 301 or 302")
            rules.append(
                RedirectRule(
                    _check_redirect_source(src, f"manifest redirect {idx} source"),
                    _check_redirect_target(dst, f"manifest redirect {idx} target"),
                    status,
                )
            )
        return tuple(rules), False
    raise ParityError("the manifest redirects field must be an object or list")


def load_manifest(path: Path) -> ManifestData:
    """Load and validate a build manifest JSON file (fail-closed)."""
    text = _read_text(path, "the manifest")
    data = _load_json(text, "the manifest")
    if not isinstance(data, dict):
        raise ParityError("the manifest must be a JSON object")
    if not set(data).issubset(_MANIFEST_KEYS):
        raise ParityError("the manifest has an unknown field")
    raw_links = data.get("links")
    if not isinstance(raw_links, dict):
        raise ParityError("the manifest must contain a links mapping")
    if len(raw_links) > MAX_ROWS:
        raise ParityError(f"the manifest has more than {MAX_ROWS} links")
    links: dict[str, str] = {}
    for ident, url in raw_links.items():
        if (
            not isinstance(ident, str)
            or not ident
            or any(ch.isspace() or not ch.isprintable() for ch in ident)
        ):
            raise ParityError("the manifest contains an invalid link id")
        if not _valid_url(url):
            raise ParityError("the manifest contains an invalid link URL")
        links[ident] = normalize_url(str(url))

    dest_kinds: dict[str, str] | None = None
    if "destination_kinds" in data:
        raw_kinds = data["destination_kinds"]
        if not isinstance(raw_kinds, dict) or set(raw_kinds) != set(links):
            raise ParityError("the manifest destination_kinds must match links")
        dest_kinds = {}
        for ident, kind in raw_kinds.items():
            if not isinstance(kind, str) or kind not in _DEST_KINDS:
                raise ParityError("the manifest destination_kinds has an unknown kind")
            dest_kinds[ident] = kind

    retention: int | None = None
    if "lead_retention_days" in data:
        val = data["lead_retention_days"]
        if type(val) is not int or val < 0:
            raise ParityError(
                "the manifest lead_retention_days must be a non-negative integer"
            )
        retention = val

    quote_retention: int | None = None
    if "quote_retention_days" in data:
        val = data["quote_retention_days"]
        if type(val) is not int or val < 0:
            raise ParityError(
                "the manifest quote_retention_days must be a non-negative integer"
            )
        quote_retention = val

    alerts: str | None = None
    if "alerts_config" in data:
        val = data["alerts_config"]
        if val is not None and not isinstance(val, str):
            raise ParityError("the manifest alerts_config must be a string or null")
        alerts = val

    pages: set[str] | None = None
    if "pages" in data:
        raw_pages = data["pages"]
        if not isinstance(raw_pages, list):
            raise ParityError("the manifest pages field must be a list")
        if len(raw_pages) > MAX_PAGES:
            raise ParityError(f"the manifest has more than {MAX_PAGES} pages")
        pages = {_normalize_manifest_page(item) for item in raw_pages}

    redirects: tuple[RedirectRule, ...] | None = None
    expand_slash = False
    if "redirects" in data:
        redirects, expand_slash = _parse_manifest_redirects(data["redirects"])

    return ManifestData(
        links=links,
        destination_kinds=dest_kinds,
        lead_retention_days=retention,
        quote_retention_days=quote_retention,
        alerts_config=alerts,
        pages=pages,
        redirects=redirects,
        redirects_expand_slash=expand_slash,
    )


# ---- reading the built site -------------------------------------------------


@dataclass
class _Raw:
    kind: str
    href: str
    ident: str
    text: str
    rel: frozenset[str] = frozenset()


@dataclass
class _RawNav:
    href: str
    text: str
    current: bool


@dataclass
class _ParsedPage:
    found: list[_Raw]
    platform_links: list[_Raw]
    tab_nav: list[_RawNav]
    is_tab: bool
    is_support: bool
    page_id: str
    ids: set[str]
    section_ids: list[str]
    has_disclosure: bool


class _Collector(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.found: list[_Raw] = []
        self.platform_links: list[_Raw] = []
        self.tab_nav: list[_RawNav] = []
        self.is_tab = False
        self.is_support = False
        self.page_id = ""
        self.ids: set[str] = set()
        self.section_ids: list[str] = []
        self.has_disclosure = False

        self._cur: _Raw | None = None
        self._cur_is_platform = False
        self._span: list[bool] = []  # per open span: is it a link-title
        self._title_text: list[str] = []
        self._all_text: list[str] = []

        self._nav_depth = 0
        self._cur_nav: _RawNav | None = None
        self._nav_text: list[str] = []
        self._nav_skip_span: list[bool] = []  # skip text inside live-badge

        self._footer_depth = 0
        self._in_disclosure = False
        self._disclosure_text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a: dict[str, str] = {}
        for k, v in attrs:
            key = k.lower()
            if key in a:
                raise ParityError("a built page has duplicate HTML attributes")
            a[key] = v or ""
        classes = a.get("class", "").split()
        elem_id = a.get("id", "")
        if elem_id:
            self.ids.add(elem_id)

        if tag == "body" and not self.page_id:
            self.page_id = a.get("data-page-id") or a.get("data-landing") or ""

        if (
            (tag == "ul" and "blocks" in classes)
            or (tag == "p" and "empty" in classes)
            or (tag == "div" and "smart-stack" in classes)
        ):
            self.is_tab = True  # tab.html, sections.html, spoke.html, smart_stack.html
        if tag == "section" and "support" in classes:
            self.is_support = True
        if tag == "details" and "tab-section" in classes and elem_id:
            self.section_ids.append(elem_id)

        if tag == "footer":
            self._footer_depth += 1

        if (
            self._footer_depth > 0
            and tag == "p"
            and "disclosure" in classes
            and "copyright" not in classes
        ):
            self._in_disclosure = True
            self._disclosure_text = []

        if tag == "nav":
            if self._nav_depth > 0:
                self._nav_depth += 1
            elif "tabs" in classes or "smart-screens" in classes:
                self._nav_depth = 1

        if self._nav_depth > 0:
            if tag == "a" and self._cur_nav is None:
                self._cur_nav = _RawNav(
                    a.get("href", ""),
                    "",
                    a.get("aria-current", "").strip().lower() == "page",
                )
                self._nav_text = []
                self._nav_skip_span = []
            elif tag == "span" and self._cur_nav is not None:
                self._nav_skip_span.append("live-badge" in classes)

        if tag == "a" and self._cur is None and self._nav_depth == 0:
            kind = next((k for k in SCOPE if k in classes), "")
            rel = frozenset(t.lower() for t in a.get("rel", "").split())
            if kind:
                self._cur = _Raw(
                    kind,
                    a.get("href", ""),
                    a.get("data-link-id", ""),
                    "",
                    rel,
                )
                self._cur_is_platform = False
                self._title_text, self._all_text = [], []
            elif "platform-link" in classes:
                self._cur = _Raw(
                    "platform-link",
                    a.get("href", ""),
                    a.get("data-link-id", ""),
                    "",
                    rel,
                )
                self._cur_is_platform = True
                self._title_text, self._all_text = [], []
        elif tag == "span" and self._cur is not None:
            self._span.append("link-title" in classes)

    def handle_endtag(self, tag: str) -> None:
        if tag == "p" and self._in_disclosure:
            if self._footer_depth > 0 and "".join(self._disclosure_text).strip():
                self.has_disclosure = True
            self._in_disclosure = False
            self._disclosure_text = []
        elif tag == "footer" and self._footer_depth > 0:
            self._footer_depth -= 1
            if self._footer_depth == 0:
                self._in_disclosure = False
                self._disclosure_text = []

        if self._nav_depth > 0:
            if tag == "span" and self._nav_skip_span:
                self._nav_skip_span.pop()
            elif tag == "a" and self._cur_nav is not None:
                self._cur_nav.text = " ".join("".join(self._nav_text).split())
                self.tab_nav.append(self._cur_nav)
                self._cur_nav = None
                self._nav_skip_span = []
            elif tag == "nav":
                self._nav_depth -= 1

        if tag == "span" and self._span:
            self._span.pop()
        elif tag == "a" and self._cur is not None:
            parts = self._title_text if self._cur.kind == "link" else self._all_text
            self._cur.text = " ".join("".join(parts).split())
            if self._cur_is_platform:
                self.platform_links.append(self._cur)
            else:
                self.found.append(self._cur)
            self._cur = None
            self._cur_is_platform = False
            self._span = []

    def handle_data(self, data: str) -> None:
        if self._in_disclosure:
            self._disclosure_text.append(data)
        if self._cur_nav is not None and not any(self._nav_skip_span):
            self._nav_text.append(data)
        if self._cur is None:
            return
        self._all_text.append(data)
        if any(self._span):
            self._title_text.append(data)


def _parse_page(path: Path) -> _ParsedPage:
    collector = _Collector()
    collector.feed(_read_text(path, "a built page"))
    collector.close()
    return _ParsedPage(
        found=collector.found,
        platform_links=collector.platform_links,
        tab_nav=collector.tab_nav,
        is_tab=collector.is_tab,
        is_support=collector.is_support,
        page_id=collector.page_id,
        ids=collector.ids,
        section_ids=collector.section_ids,
        has_disclosure=collector.has_disclosure,
    )


def _unreadable(_: OSError) -> None:
    raise ParityError("a directory in the site cannot be read")


def _target_key(page: str, href: str) -> str:
    """A page-independent form of a repeated anchor's target."""
    if _is_external(href):
        if not _valid_url(href):
            raise ParityError("an anchor has an invalid external URL")
        return normalize_url(strip_hop(href))
    try:
        parts = urlsplit(href.strip())
    except ValueError:
        return f"invalid:{href}"
    if parts.scheme or parts.netloc:
        return href
    path = parts.path
    norm = posixpath.normpath(posixpath.join(page, path))
    frag = f"#{parts.fragment}" if parts.fragment else ""
    return f"internal:{norm}{frag}"


def _resolve_relative_page(page: str, href: str) -> tuple[str | None, str | None]:
    """Resolve a site-relative href from ``page`` to ``(target_dir, fragment)``.

    Returns ``(None, None)`` if the href is empty, malformed, carries a scheme
    or netloc, uses a query string, or escapes the site root via ``..``.
    """
    raw = href.strip()
    if not raw:
        return None, None
    try:
        parts = urlsplit(raw)
    except ValueError:
        return None, None
    if parts.scheme or parts.netloc or parts.query:
        return None, None
    frag = parts.fragment or None
    path = parts.path
    if not path:
        return page, frag
    if path.startswith("/"):
        joined = posixpath.normpath(path.lstrip("/"))
    else:
        joined = posixpath.normpath(posixpath.join(page, path))
    if joined == ".":
        return "", frag
    if joined == ".." or joined.startswith("../"):
        return None, None
    if joined.endswith("/index.html"):
        joined = joined[: -len("/index.html")]
    elif joined == "index.html":
        joined = ""
    return joined, frag


def _resolve_internal_target(
    page: str,
    href: str,
    page_ids: dict[str, set[str]],
    root_tab_id: str | None,
    section_ids: set[str],
) -> str | None:
    """Resolve an internal anchor href to canonical ``tab:<id>[#<frag>]`` or None."""
    target_dir, frag = _resolve_relative_page(page, href)
    if target_dir is None or target_dir not in page_ids:
        return None
    if frag is not None and frag not in page_ids[target_dir]:
        return None
    if target_dir == "":
        if frag is not None and frag in section_ids:
            return f"tab:{frag}"
        if root_tab_id:
            return f"tab:{root_tab_id}" if frag is None else f"tab:{root_tab_id}#{frag}"
        return "internal:/" if frag is None else f"internal:/#{frag}"
    return f"tab:{target_dir}" if frag is None else f"tab:{target_dir}#{frag}"


def _walk_site(site: Path) -> tuple[list[tuple[str, Path]], set[str]]:
    try:
        dir_fd = os.open(site, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ParityError("the site directory must not be a symlink") from None
        raise ParityError("the site directory does not exist") from None
    try:
        info = os.fstat(dir_fd)
        if not stat.S_ISDIR(info.st_mode):
            raise ParityError("the site directory does not exist")
    finally:
        os.close(dir_fd)
    index_pages: list[tuple[str, Path]] = []
    published_html: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(
        site, followlinks=False, onerror=_unreadable
    ):
        dirnames.sort()
        for dname in dirnames:
            if (Path(dirpath) / dname).is_symlink():
                raise ParityError("the site directory must not contain symlinks")
        rel_dir = Path(dirpath).relative_to(site)
        for fname in sorted(filenames):
            if not fname.endswith(".html"):
                continue
            path = Path(dirpath) / fname
            if path.is_symlink():
                raise ParityError("the site directory must not contain symlinks")
            rel_posix = (rel_dir / fname).as_posix()
            if rel_posix.startswith("./"):
                rel_posix = rel_posix[2:]
            published_html.add(rel_posix)
            if fname == "index.html":
                dir_str = "" if rel_dir == Path(".") else rel_dir.as_posix()
                index_pages.append((dir_str, path))
            if len(published_html) > MAX_PAGES:
                raise ParityError(f"the site has more than {MAX_PAGES} pages")
    if not index_pages:
        raise ParityError("the site directory has no index.html pages")
    index_pages.sort(key=lambda item: (item[0] != "", item[0]))  # root page first
    return index_pages, published_html


def _parse_redirects_text(text: str, what: str) -> list[RedirectRule]:
    rules: list[RedirectRule] = []
    if any(
        (ord(ch) < 0x20 and ch not in ("\n", "\r", "\t"))
        or ch in ("\x7f", "\x85", "\u2028", "\u2029")
        for ch in text
    ):
        raise ParityError(f"{what} contains invalid characters")
    for line_no, raw_line in enumerate(text.split("\n"), start=1):
        if raw_line.endswith("\r"):
            raw_line = raw_line[:-1]
        if any(
            (ch.isspace() and ch not in (" ", "\t"))
            or (not ch.isprintable() and ch != "\t")
            for ch in raw_line
        ):
            raise ParityError(f"{what} line {line_no}: contains invalid characters")
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = stripped.split()
        if len(parts) != 3:
            raise ParityError(f"{what} line {line_no}: expected 3 fields")
        source, target, status_text = parts
        source = _check_redirect_source(source, f"{what} line {line_no} source")
        target = _check_redirect_target(target, f"{what} line {line_no} target")
        if len(status_text) != 3 or not (
            status_text.isascii() and status_text.isdigit()
        ):
            raise ParityError(f"{what} line {line_no}: status must be 301 or 302")
        status = int(status_text)
        if status not in _REDIRECT_STATUSES:
            raise ParityError(f"{what} line {line_no}: status must be 301 or 302")
        rules.append(RedirectRule(source, target, status))
        if len(rules) > MAX_ROWS:
            raise ParityError(f"{what} has more than {MAX_ROWS} rules")
    return rules


def read_site(site: Path, *, root_tab_id: str | None = None) -> SiteLinks:
    result = SiteLinks()
    index_pages, published_html = _walk_site(site)
    result.published_pages = published_html
    result.published_page_refs = {
        rel_posix: f"site:page#{idx}"
        for idx, rel_posix in enumerate(sorted(published_html), start=1)
    }

    redirects_text = _read_optional_text(
        site / "_redirects", "the built _redirects file"
    )
    if redirects_text is not None:
        result.built_redirects = _parse_redirects_text(
            redirects_text, "the built _redirects file"
        )

    parsed_pages: list[tuple[str, _ParsedPage]] = [
        (rel, _parse_page(path)) for rel, path in index_pages
    ]
    page_ids: dict[str, set[str]] = {rel: p.ids for rel, p in parsed_pages}
    root_parsed = next((p for rel, p in parsed_pages if rel == ""), None)
    detected_root_id = (
        root_tab_id or (root_parsed.page_id if root_parsed else "") or None
    )
    result.root_tab_id = detected_root_id
    section_ids = set(root_parsed.section_ids) if root_parsed else set()
    result.section_ids = section_ids

    root_once: list[tuple[str, str, str, bool, str]] | None = None
    for rel, parsed in parsed_pages:
        if not parsed.is_tab or parsed.is_support:
            continue  # kit, privacy, support and other pages are not tab pages
        name = rel or "/"
        result.pages += 1
        page_ref = f"page#{result.pages}"
        result.tab_pages.append(rel)
        result.page_refs[rel] = page_ref
        result.page_disclosures[name] = parsed.has_disclosure

        nav_items: list[SiteTabNav] = []
        for nav in parsed.tab_nav:
            target_dir, frag = _resolve_relative_page(rel, nav.href)
            broken = (
                target_dir is None or frag is not None or target_dir not in page_ids
            )
            nav_items.append(
                SiteTabNav(
                    target=None if broken else target_dir,
                    label=normalize_label(nav.text),
                    current=nav.current,
                    broken=broken,
                )
            )
        result.tab_nav_by_page[rel] = nav_items

        once_here: list[tuple[str, str, str, bool, str]] = []
        once_idx = 0
        position = 0
        page_has_sponsored = False

        for raw in parsed.found:
            if "sponsored" in raw.rel:
                page_has_sponsored = True
            if SCOPE[raw.kind]:
                once_idx += 1
                if _is_external(raw.href) and not _valid_url(raw.href):
                    raise ParityError(
                        f"anchor {page_ref}:{raw.kind}#{once_idx} has no usable "
                        "target or label"
                    )
                once_here.append(
                    (
                        raw.kind,
                        _target_key(rel, raw.href),
                        raw.text,
                        "sponsored" in raw.rel,
                        raw.ident,
                    )
                )
                if root_once is not None:
                    continue
            position += 1
            report_ref = f"{page_ref}:{raw.kind}#{position}"
            entry_ref = raw.ident if _SLUG_RE.fullmatch(raw.ident) else report_ref
            if not _is_external(raw.href):
                result.internal += 1
                if not raw.text:
                    raise ParityError(
                        f"anchor {report_ref} has no usable target or label"
                    )
                if "sponsored" in raw.rel:
                    result.affiliate_mismatch.append(report_ref)
                canonical = _resolve_internal_target(
                    rel, raw.href, page_ids, detected_root_id, section_ids
                )
                if canonical is None:
                    result.broken_internal.append(report_ref)
                    continue
                result.entries.append(
                    Entry(
                        entry_ref,
                        canonical,
                        normalize_label(raw.text),
                        affiliate=False,
                        page=name,
                        kind=raw.kind,
                        ident=raw.ident,
                        internal=True,
                        report_ref=report_ref,
                    )
                )
                continue
            if not _valid_url(raw.href) or not raw.text:
                raise ParityError(f"anchor {report_ref} has no usable target or label")
            norm_url = normalize_url(strip_hop(raw.href))
            result.entries.append(
                Entry(
                    entry_ref,
                    norm_url,
                    normalize_label(raw.text),
                    affiliate=("sponsored" in raw.rel),
                    page=name,
                    kind=raw.kind,
                    ident=raw.ident,
                    internal=False,
                    report_ref=report_ref,
                )
            )
            if raw.kind in ("link", "profile-button"):
                result.manifest_anchors.append(
                    ManifestAnchor(
                        ref=report_ref,
                        url=norm_url,
                        dest_kind="link",
                        ident=raw.ident,
                        page=name,
                    )
                )

        for p_idx, raw in enumerate(parsed.platform_links, start=1):
            if "sponsored" in raw.rel:
                page_has_sponsored = True
            pref = f"{page_ref}:platform#{p_idx}"
            if not _is_external(raw.href):
                if "sponsored" in raw.rel:
                    result.affiliate_mismatch.append(pref)
                canonical = _resolve_internal_target(
                    rel, raw.href, page_ids, detected_root_id, section_ids
                )
                if canonical is None:
                    result.broken_internal.append(pref)
                else:
                    result.internal_platform_targets.append((name, canonical, pref))
                continue
            if not _valid_url(raw.href):
                raise ParityError(f"anchor {pref} has no usable target or label")
            norm_url = normalize_url(strip_hop(raw.href))
            result.external_platform_targets.append((name, norm_url, pref))
            result.manifest_anchors.append(
                ManifestAnchor(
                    ref=pref,
                    url=norm_url,
                    dest_kind="social_icon",
                    ident=raw.ident,
                    page=name,
                )
            )

        if page_has_sponsored and not parsed.has_disclosure:
            result.missing_disclosure.append(page_ref)

        if root_once is None:
            root_once = once_here
        elif once_here != root_once:
            result.icon_row_differs += 1

    if result.pages == 0 or (
        not result.entries and not result.internal and not result.broken_internal
    ):
        raise ParityError(
            "no tab pages or anchors found in the built site; the parser may be stale"
        )
    return result


# ---- cutover gate checks --------------------------------------------------


def _config_links_in(blocks: list[Any]) -> list[Link]:
    out: list[Link] = []
    for block in blocks:
        if isinstance(block, Link):
            out.append(block)
        elif isinstance(block, Section):
            out.extend(block.links)
    return out


def _tab_has_undated_block(blocks: Sequence[Any]) -> bool:
    """Whether ``blocks`` always has at least one visible block regardless of date.

    Without a build timestamp on the site or manifest, a tab whose only blocks
    are date-windowed cannot be proven active from config alone; active
    date-windowed links are still covered by export parity and ``--manifest``.
    """
    for block in blocks:
        if isinstance(block, Link):
            if block.show_from is None and block.show_until is None:
                return True
        elif isinstance(block, Section):
            if any(
                link.show_from is None and link.show_until is None
                for link in block.links
            ):
                return True
        else:
            return True
    return False


def _expected_config_tab_target(url: str, config: SiteConfig, site: SiteLinks) -> str:
    """Canonical internal target for a config ``tab:`` reference."""
    tab_id, fragment = parse_tab_ref(url)
    if config.page_layout == "sections" and fragment is None:
        target_tab = next((t for t in config.tabs if t.id == tab_id), None)
        if (
            target_tab is not None
            and tab_id != config.tabs[0].id
            and tab_id not in site.section_ids
            and not _tab_has_undated_block(target_tab.blocks)
        ):
            return f"tab:{config.tabs[0].id}"
    return _canonical_tab_ref(url)


def _check_tabs_against_config(site: SiteLinks, config: SiteConfig) -> list[str]:
    issues: list[str] = []
    built_tabs = set(site.tab_pages)
    if config.page.layout == "stack":
        if "" not in built_tabs:
            issues.append("missing-page:page#1")
        for tab_idx, tab in enumerate(config.tabs, start=1):
            if tab.spoke:
                if tab.id not in built_tabs:
                    issues.append(f"missing-page:tab#{tab_idx}")
                elif site.tab_nav_by_page.get(tab.id):
                    pref = site.page_refs.get(tab.id, f"config:tab#{tab_idx}")
                    issues.append(f"{pref}:unexpected-nav")

        configured_screens = [
            name
            for name in SCREEN_PATHS
            if any(tab.screen == name for tab in config.tabs)
        ]
        expected_screens: list[str] = []
        for screen_idx, name in enumerate(configured_screens, start=1):
            screen_links = [
                link
                for tab in config.tabs
                if tab.screen == name
                for link in _config_links_in(list(tab.blocks))
            ]
            has_undated = any(
                link.show_from is None and link.show_until is None
                for link in screen_links
            )
            if has_undated:
                expected_screens.append(name)
                if name not in built_tabs:
                    issues.append(f"missing-page:screen#{screen_idx}")
            elif name in built_tabs:
                expected_screens.append(name)

        if not expected_screens:
            if "" in built_tabs and site.tab_nav_by_page.get(""):
                pref = site.page_refs.get("", "page#1")
                issues.append(f"{pref}:unexpected-nav")
            return issues

        expected_nav = [("", normalize_label("Links"))] + [
            (name, normalize_label(name.title())) for name in expected_screens
        ]
        for rel in ["", *expected_screens]:
            if rel not in built_tabs:
                continue
            pref = site.page_refs.get(rel, "page#1")
            rendered = site.tab_nav_by_page.get(rel, [])
            if not rendered:
                issues.append(f"{pref}:missing-nav")
                continue
            if (
                any(item.broken for item in rendered)
                or [(item.target, item.label) for item in rendered] != expected_nav
            ):
                issues.append(f"{pref}:tabs-mismatch")
                continue
            current_targets = [item.target for item in rendered if item.current]
            if current_targets != [rel]:
                issues.append(f"{pref}:aria-current")
        return issues

    if config.page_layout == "sections":
        if "" not in built_tabs:
            issues.append("missing-page:page#1")
        if "" in built_tabs and site.tab_nav_by_page.get(""):
            pref = site.page_refs.get("", "page#1")
            issues.append(f"{pref}:unexpected-nav")
        for tab_idx, tab in enumerate(config.tabs[1:], start=2):
            if _tab_has_undated_block(tab.blocks) and tab.id not in site.section_ids:
                issues.append(f"missing-section:tab#{tab_idx}")
        return issues

    expected_pages = [
        (i + 1, "" if i == 0 else tab.id, normalize_label(tab.title))
        for i, tab in enumerate(config.tabs)
    ]
    for tab_idx, rel, _ in expected_pages:
        if rel not in built_tabs:
            issues.append(f"missing-page:tab#{tab_idx}")

    if len(expected_pages) == 1:
        if "" in built_tabs and site.tab_nav_by_page.get(""):
            pref = site.page_refs.get("", "page#1")
            issues.append(f"{pref}:unexpected-nav")
        return issues

    expected_nav = [(rel, label) for _, rel, label in expected_pages]
    for _, rel, _ in expected_pages:
        if rel not in built_tabs:
            continue
        pref = site.page_refs.get(rel, "page#1")
        rendered = site.tab_nav_by_page.get(rel, [])
        if not rendered:
            issues.append(f"{pref}:missing-nav")
            continue
        if (
            any(item.broken for item in rendered)
            or [(item.target, item.label) for item in rendered] != expected_nav
        ):
            issues.append(f"{pref}:tabs-mismatch")
            continue
        current_targets = [item.target for item in rendered if item.current]
        if current_targets != [rel]:
            issues.append(f"{pref}:aria-current")
    return issues


def _check_tabs_against_export(
    site: SiteLinks, expected_tabs: list[ExpectedTab]
) -> list[str]:
    issues: list[str] = []
    root_pref = site.page_refs.get("", "page#1")
    if len(expected_tabs) == 1:
        if "" not in site.tab_pages:
            issues.append("missing-page:page#1")
        if site.tab_nav_by_page.get(""):
            issues.append(f"{root_pref}:unexpected-nav")
        return issues

    expected_labels = [t.label for t in expected_tabs]
    expected_targets: list[str | None] = [
        ("" if i == 0 else t.tab_id) if t.tab_id is not None else None
        for i, t in enumerate(expected_tabs)
    ]
    root_nav = site.tab_nav_by_page.get("", [])
    if not root_nav:
        return [f"{root_pref}:missing-nav"]

    tab_page_set = set(site.tab_pages)
    root_targets = [item.target for item in root_nav if item.target is not None]
    if len(set(root_targets)) != len(root_targets):
        issues.append(f"{root_pref}:duplicate-nav-target")
    if any(target not in tab_page_set for target in root_targets):
        issues.append(f"{root_pref}:non-tab-nav-target")

    for rel in site.tab_pages:
        pref = site.page_refs.get(rel, "page#1")
        rendered = site.tab_nav_by_page.get(rel, [])
        if not rendered:
            issues.append(f"{pref}:missing-nav")
            continue
        if any(item.broken for item in rendered):
            issues.append(f"{pref}:broken-nav-target")
            continue
        if [item.label for item in rendered] != expected_labels:
            issues.append(f"{pref}:tabs-mismatch")
            continue
        for idx, want_target in enumerate(expected_targets):
            if want_target is not None and rendered[idx].target != want_target:
                issues.append(f"{pref}:tabs-mismatch")
                break
        else:
            if [(i.target, i.label) for i in rendered] != [
                (i.target, i.label) for i in root_nav
            ]:
                issues.append(f"{pref}:tabs-mismatch")
                continue
            current_targets = [item.target for item in rendered if item.current]
            if current_targets != [rel]:
                issues.append(f"{pref}:aria-current")
    return issues


def _check_config_links_and_affiliates(
    site: SiteLinks, config: SiteConfig
) -> tuple[list[str], list[str], list[str]]:
    """Verify config internal ``tab:`` targets and affiliate flags/disclosures."""
    skipped_internal: list[str] = []
    affiliate_mismatch: list[str] = []
    missing_disclosure: list[str] = []

    site_internal_counts: Counter[tuple[str, str]] = Counter(
        (entry.url, entry.label) for entry in site.entries if entry.internal
    )
    site_by_ident: dict[str, list[Entry]] = {}
    for site_entry in site.entries:
        if site_entry.ident:
            site_by_ident.setdefault(site_entry.ident, []).append(site_entry)
    site_by_page_url_label: dict[tuple[str, str, str], list[Entry]] = {}
    for site_entry in site.entries:
        if not site_entry.internal:
            site_by_page_url_label.setdefault(
                (site_entry.page, site_entry.url, site_entry.label), []
            ).append(site_entry)

    remaining_internal_platforms: dict[tuple[str, str], list[str]] = {}
    for p_page, p_target, p_ref in site.internal_platform_targets:
        remaining_internal_platforms.setdefault((p_page, p_target), []).append(p_ref)
    remaining_external_platforms: dict[tuple[str, str], list[str]] = {}
    for p_page, p_url, p_ref in site.external_platform_targets:
        remaining_external_platforms.setdefault((p_page, p_url), []).append(p_ref)

    # 1. Social icon internal tab: links (repeated once on root)
    for idx, social in enumerate(config.creator.socials, start=1):
        if is_tab_ref(social.url):
            key = (
                _expected_config_tab_target(social.url, config, site),
                normalize_label(social.name),
            )
            if site_internal_counts[key] > 0:
                site_internal_counts[key] -= 1
            else:
                skipped_internal.append(f"config:social#{idx}")

    # 2. Tab links and section links (skip date-windowed links)
    for tab_idx, tab in enumerate(config.tabs, start=1):
        if config.page.layout == "stack":
            if tab.spoke:
                page_rel = tab.id
            elif tab.screen:
                page_rel = tab.screen
            else:
                page_rel = ""
        else:
            page_rel = (
                "" if (tab_idx == 1 or config.page_layout == "sections") else tab.id
            )
        page_name = page_rel or "/"
        page_ref = site.page_refs.get(page_rel, f"config:tab#{tab_idx}")
        platform_idx = 0
        for block in tab.blocks:
            if isinstance(block, Platforms):
                for item in block.items:
                    platform_idx += 1
                    if is_tab_ref(item.url):
                        pkey = (
                            page_name,
                            _expected_config_tab_target(item.url, config, site),
                        )
                        if remaining_internal_platforms.get(pkey):
                            remaining_internal_platforms[pkey].pop(0)
                        else:
                            skipped_internal.append(
                                f"config:tab#{tab_idx}:platform#{platform_idx}"
                            )
                    else:
                        ekey = (page_name, normalize_url(item.url))
                        if remaining_external_platforms.get(ekey):
                            remaining_external_platforms[ekey].pop(0)
                        else:
                            skipped_internal.append(
                                f"config:tab#{tab_idx}:platform#{platform_idx}"
                            )
        for link_idx, link in enumerate(_config_links_in(list(tab.blocks)), start=1):
            if link.show_from is not None or link.show_until is not None:
                continue
            cfg_ref = f"config:tab#{tab_idx}:link#{link_idx}"
            if is_tab_ref(link.url):
                key = (
                    _expected_config_tab_target(link.url, config, site),
                    normalize_label(link.title),
                )
                if site_internal_counts[key] > 0:
                    site_internal_counts[key] -= 1
                else:
                    skipped_internal.append(cfg_ref)
                continue
            matched = list(site_by_ident.get(link.id, []))
            if not matched:
                matched = list(
                    site_by_page_url_label.get(
                        (
                            page_name,
                            normalize_url(link.url),
                            normalize_label(link.title),
                        ),
                        [],
                    )
                )
            for entry in matched:
                if bool(entry.affiliate) != link.affiliate:
                    affiliate_mismatch.append(entry.report_ref or cfg_ref)
            if link.affiliate and not site.page_disclosures.get(page_name, False):
                missing_disclosure.append(page_ref)

    for prefs in remaining_internal_platforms.values():
        skipped_internal.extend(prefs)
    for prefs in remaining_external_platforms.values():
        skipped_internal.extend(prefs)

    return skipped_internal, affiliate_mismatch, missing_disclosure


def _expected_config_redirects(
    config: SiteConfig, site: SiteLinks
) -> list[RedirectRule] | None:
    redirects = config.redirects
    if redirects is None:
        return None
    socials = redirects.socials
    tab_redirects = redirects.tabs
    path_redirects = redirects.paths
    kit_alias = redirects.kit_alias
    beacons = redirects.beacons
    beacons_paths = beacons.paths if beacons else {}
    if not (
        socials is not None
        or tab_redirects
        or path_redirects
        or kit_alias is not None
        or beacons_paths
    ):
        return None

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
            if i == 0
            or (
                config.page_layout == "sections"
                and tab.id not in site.section_ids
                and not _tab_has_undated_block(tab.blocks)
            )
            else f"/#{tab.id}"
            if config.page_layout == "sections"
            else f"/{tab.id}/"
        )
        for i, tab in enumerate(config.tabs)
    }
    try:
        rendered = render_redirects(
            socials,
            {old: current_routes[cur] for old, cur in tab_redirects.items()},
            {src: current_routes[cur] for src, cur in path_redirects.items()},
            kit_alias,
            {src: current_routes[cur] for src, cur in beacons_paths.items()},
            beacons.status if beacons else 302,
        )
    except (KeyError, ValueError):
        raise ParityError("the site config redirects are not valid") from None
    return _parse_redirects_text(rendered, "config redirects")


def _compare_redirect_rules(
    expected: tuple[RedirectRule, ...] | list[RedirectRule] | None,
    built: list[RedirectRule] | None,
    *,
    expand_slash: bool = False,
) -> list[str]:
    if expected is None:
        if built is not None and built:
            return ["unexpected:_redirects"]
        return []
    if not expected:
        if built:
            return ["unexpected:_redirects"]
        return []
    if built is None:
        return ["missing:_redirects"]

    expanded: list[RedirectRule] = []
    for rule in expected:
        expanded.append(rule)
        if expand_slash and not rule.source.endswith("/"):
            expanded.append(RedirectRule(f"{rule.source}/", rule.target, rule.status))

    remaining = list(built)
    mismatches: list[str] = []
    for idx, want in enumerate(expanded, start=1):
        match_i = next(
            (
                i
                for i, got in enumerate(remaining)
                if got.source == want.source
                and got.target == want.target
                and (want.status is None or got.status == want.status)
            ),
            None,
        )
        if match_i is None:
            mismatches.append(f"rule#{idx}")
        else:
            remaining.pop(match_i)
    for idx in range(len(remaining)):
        mismatches.append(f"extra#{idx + 1}")
    return mismatches


def _cross_check_manifest(
    site: SiteLinks, manifest: ManifestData
) -> tuple[list[str], list[str], list[str], list[str], list[str]]:
    missing: list[str] = []
    extra: list[str] = []
    mismatched: list[str] = []
    page_mismatch: list[str] = []
    redirect_mismatch: list[str] = []

    manifest_refs = {
        ident: f"manifest:link#{idx}"
        for idx, ident in enumerate(sorted(manifest.links), start=1)
    }

    has_ids = any(anchor.ident for anchor in site.manifest_anchors)
    if has_ids:
        site_by_id: dict[str, tuple[str, str]] = {}
        site_id_ref: dict[str, str] = {}
        for anchor in site.manifest_anchors:
            if not anchor.ident:
                extra.append(anchor.ref)
                continue
            site_id_ref.setdefault(anchor.ident, anchor.ref)
            prev = site_by_id.get(anchor.ident)
            cur = (anchor.url, anchor.dest_kind)
            if prev is not None and prev != cur:
                mismatched.append(
                    manifest_refs.get(anchor.ident, site_id_ref[anchor.ident])
                )
            else:
                site_by_id[anchor.ident] = cur
        for ident in sorted(set(manifest.links) - set(site_by_id)):
            missing.append(manifest_refs[ident])
        for ident in sorted(set(site_by_id) - set(manifest.links)):
            extra.append(site_id_ref[ident])
        for ident in sorted(set(manifest.links) & set(site_by_id)):
            got_url, got_kind = site_by_id[ident]
            if got_url != manifest.links[ident]:
                mismatched.append(manifest_refs[ident])
            elif (
                manifest.destination_kinds is not None
                and got_kind != manifest.destination_kinds[ident]
            ):
                mismatched.append(manifest_refs[ident])
    else:
        pool = list(site.manifest_anchors)
        for ident, want_url in sorted(manifest.links.items()):
            want_kind = (
                manifest.destination_kinds[ident]
                if manifest.destination_kinds is not None
                else None
            )
            match_i = next(
                (
                    i
                    for i, anchor in enumerate(pool)
                    if anchor.url == want_url
                    and (want_kind is None or anchor.dest_kind == want_kind)
                ),
                None,
            )
            if match_i is None:
                missing.append(manifest_refs[ident])
            else:
                pool.pop(match_i)
        for anchor in pool:
            extra.append(anchor.ref)

    if manifest.pages is not None:
        manifest_page_refs = {
            rel: f"manifest:page#{idx}"
            for idx, rel in enumerate(sorted(manifest.pages), start=1)
        }
        for rel in sorted(manifest.pages - site.published_pages):
            page_mismatch.append(f"missing:{manifest_page_refs[rel]}")
        for idx, rel in enumerate(
            sorted(site.published_pages - manifest.pages), start=1
        ):
            site_page_ref = site.published_page_refs.get(rel, f"site:page#{idx}")
            page_mismatch.append(f"extra:{site_page_ref}")

    if manifest.redirects is not None:
        redirect_mismatch.extend(
            _compare_redirect_rules(
                manifest.redirects,
                site.built_redirects,
                expand_slash=manifest.redirects_expand_slash,
            )
        )

    return missing, extra, mismatched, page_mismatch, redirect_mismatch


# ---- comparison -----------------------------------------------------------


@dataclass
class Report:
    matched: int = 0
    missing: list[str] = field(default_factory=list)
    extra: list[str] = field(default_factory=list)
    changed_label: list[str] = field(default_factory=list)
    changed_target: list[str] = field(default_factory=list)
    redirect_only: list[str] = field(default_factory=list)
    duplicate_site: list[str] = field(default_factory=list)
    duplicate_export: list[str] = field(default_factory=list)
    reordered: int = 0
    icon_row_differs: int = 0
    internal: int = 0
    site_total: int = 0
    export_total: int = 0
    broken_internal: list[str] = field(default_factory=list)
    missing_config_internal: list[str] = field(default_factory=list)
    tab_bar_issues: list[str] = field(default_factory=list)
    affiliate_mismatch: list[str] = field(default_factory=list)
    missing_disclosure: list[str] = field(default_factory=list)
    manifest_missing: list[str] = field(default_factory=list)
    manifest_extra: list[str] = field(default_factory=list)
    manifest_mismatched: list[str] = field(default_factory=list)
    manifest_page_mismatch: list[str] = field(default_factory=list)
    manifest_redirect_mismatch: list[str] = field(default_factory=list)
    tabs_checked: bool = False
    manifest_checked: bool = False

    def differences(self, *, accept_redirects: bool) -> int:
        n = (
            len(self.missing)
            + len(self.extra)
            + len(self.changed_label)
            + len(self.changed_target)
            + len(self.duplicate_site)
            + len(self.duplicate_export)
            + self.reordered
            + self.icon_row_differs
            + len(self.broken_internal)
            + len(self.missing_config_internal)
            + len(self.tab_bar_issues)
            + len(self.affiliate_mismatch)
            + len(self.missing_disclosure)
            + len(self.manifest_missing)
            + len(self.manifest_extra)
            + len(self.manifest_mismatched)
            + len(self.manifest_page_mismatch)
            + len(self.manifest_redirect_mismatch)
        )
        return n if accept_redirects else n + len(self.redirect_only)


def _take(pool: list[tuple[int, Entry]], pred: Any) -> tuple[int, Entry] | None:
    for i, item in enumerate(pool):
        if pred(item[1]):
            return pool.pop(i)
    return None


def _longest_increasing(seq: list[int]) -> int:
    best: list[int] = []
    for i, value in enumerate(seq):
        best.append(1 + max((best[j] for j in range(i) if seq[j] < value), default=0))
    return max(best, default=0)


def compare(
    site: SiteLinks,
    expected: list[Entry],
    redirects: dict[str, set[str]] | None = None,
    *,
    check_order: bool = True,
    config: SiteConfig | None = None,
    expected_tabs: list[ExpectedTab] | None = None,
    manifest: ManifestData | None = None,
) -> Report:
    redirects = redirects or {}
    built = list(enumerate(site.entries))
    want = list(enumerate(expected))
    report = Report(
        internal=site.internal,
        icon_row_differs=site.icon_row_differs,
        site_total=len(built),
        export_total=len(want),
        broken_internal=list(site.broken_internal),
        affiliate_mismatch=list(site.affiliate_mismatch),
        missing_disclosure=list(site.missing_disclosure),
    )
    pairs: list[tuple[int, int]] = []  # (site index, export index)

    def site_ref(b: tuple[int, Entry]) -> str:
        return _safe_report_ref(b[1].report_ref, f"site#{b[0] + 1}")

    def export_ref(e: tuple[int, Entry]) -> str:
        return f"export#{e[0] + 1}"

    def pair(b: tuple[int, Entry], e: tuple[int, Entry]) -> None:
        pairs.append((b[0], e[0]))
        if e[1].affiliate is not None and bool(b[1].affiliate) != e[1].affiliate:
            report.affiliate_mismatch.append(site_ref(b))

    for step in ("exact", "label", "redirect", "target"):
        for b in list(built):
            if step == "exact":
                e = _take(
                    want, lambda x, b=b: (x.url, x.label) == (b[1].url, b[1].label)
                )
            elif step == "label":
                e = _take(want, lambda x, b=b: x.url == b[1].url)
            elif step == "redirect":
                near = redirects.get(b[1].url, set())
                e = _take(
                    want, lambda x, b=b, n=near: x.url in n and x.label == b[1].label
                )
            else:
                e = _take(want, lambda x, b=b: x.label == b[1].label)
            if e is None:
                continue
            built.remove(b)
            pair(b, e)
            if step == "exact":
                report.matched += 1
            elif step == "label":
                report.changed_label.append(site_ref(b))
            elif step == "redirect":
                report.redirect_only.append(site_ref(b))
            else:
                report.changed_target.append(site_ref(b))

    # What is left: copies of a link that did pair, or links with no partner.
    paired_urls = {site.entries[i].url for i, _ in pairs} | {
        expected[j].url for _, j in pairs
    }
    for b in built:
        if b[1].url in paired_urls:
            report.duplicate_site.append(site_ref(b))
        else:
            report.extra.append(site_ref(b))
    for e in want:
        if e[1].url in paired_urls:
            report.duplicate_export.append(export_ref(e))
        else:
            report.missing.append(export_ref(e))

    if check_order and pairs:
        ordered = [j for _, j in sorted(pairs)]
        report.reordered = len(ordered) - _longest_increasing(ordered)

    if config is not None:
        report.tabs_checked = True
        report.tab_bar_issues.extend(_check_tabs_against_config(site, config))
        skipped_int, cfg_aff, cfg_disc = _check_config_links_and_affiliates(
            site, config
        )
        report.missing_config_internal.extend(skipped_int)
        report.affiliate_mismatch.extend(cfg_aff)
        report.missing_disclosure.extend(cfg_disc)
        cfg_redirects = _expected_config_redirects(config, site)
        report.manifest_redirect_mismatch.extend(
            _compare_redirect_rules(cfg_redirects, site.built_redirects)
        )

    if expected_tabs is not None:
        report.tabs_checked = True
        report.tab_bar_issues.extend(_check_tabs_against_export(site, expected_tabs))

    if manifest is not None:
        report.manifest_checked = True
        m_miss, m_extra, m_bad, m_pages, m_redir = _cross_check_manifest(site, manifest)
        report.manifest_missing.extend(m_miss)
        report.manifest_extra.extend(m_extra)
        report.manifest_mismatched.extend(m_bad)
        report.manifest_page_mismatch.extend(m_pages)
        report.manifest_redirect_mismatch.extend(m_redir)

    report.broken_internal = _dedupe(report.broken_internal)
    report.missing_config_internal = _dedupe(report.missing_config_internal)
    report.tab_bar_issues = _dedupe(report.tab_bar_issues)
    report.affiliate_mismatch = _dedupe(report.affiliate_mismatch)
    report.missing_disclosure = _dedupe(report.missing_disclosure)
    report.manifest_missing = _dedupe(report.manifest_missing)
    report.manifest_extra = _dedupe(report.manifest_extra)
    report.manifest_mismatched = _dedupe(report.manifest_mismatched)
    report.manifest_page_mismatch = _dedupe(report.manifest_page_mismatch)
    report.manifest_redirect_mismatch = _dedupe(report.manifest_redirect_mismatch)
    return report


def render(report: Report, *, accept_redirects: bool) -> str:
    def line(name: str, refs: list[str]) -> str:
        safe = [
            _safe_report_ref(ref, f"ref#{idx}")
            for idx, ref in enumerate(refs[:20], start=1)
        ]
        shown = ", ".join(safe) + (", ..." if len(refs) > 20 else "")
        return f"{name}: {len(refs)}" + (f" ({shown})" if refs else "")

    lines = [
        f"site links: {report.site_total}; export links: {report.export_total}",
        f"matched: {report.matched}",
        line("missing", report.missing),
        line("extra", report.extra),
        line("changed label", report.changed_label),
        line("changed target", report.changed_target),
        line("redirect only", report.redirect_only)
        + ("" if accept_redirects else " [counts as a difference]"),
        line("duplicate in site", report.duplicate_site),
        line("duplicate in export", report.duplicate_export),
        f"reordered: {report.reordered}",
    ]
    if report.icon_row_differs:
        n = report.icon_row_differs
        lines.append(f"icon row differs on {n} page{'s' if n != 1 else ''}")
    lines.append(f"internal targets: {report.internal}")
    if report.broken_internal:
        lines.append(line("broken internal", report.broken_internal))
    if report.missing_config_internal:
        lines.append(line("skipped config internal", report.missing_config_internal))
    if report.tabs_checked:
        if report.tab_bar_issues:
            lines.append(line("tab bar issues", report.tab_bar_issues))
        else:
            lines.append("tabs checked: ok")
    if report.affiliate_mismatch:
        lines.append(line("affiliate rel mismatch", report.affiliate_mismatch))
    if report.missing_disclosure:
        lines.append(line("missing disclosure", report.missing_disclosure))
    if report.manifest_checked:
        m_issues = (
            len(report.manifest_missing)
            + len(report.manifest_extra)
            + len(report.manifest_mismatched)
            + len(report.manifest_page_mismatch)
            + len(report.manifest_redirect_mismatch)
        )
        if m_issues == 0:
            lines.append("manifest checked: ok")
    if report.manifest_missing:
        lines.append(line("manifest missing", report.manifest_missing))
    if report.manifest_extra:
        lines.append(line("manifest extra", report.manifest_extra))
    if report.manifest_mismatched:
        lines.append(line("manifest target mismatch", report.manifest_mismatched))
    if report.manifest_page_mismatch:
        lines.append(line("manifest page mismatch", report.manifest_page_mismatch))
    if report.manifest_redirect_mismatch:
        lines.append(
            line("manifest redirect mismatch", report.manifest_redirect_mismatch)
        )
    diffs = report.differences(accept_redirects=accept_redirects)
    lines.append("parity: yes" if diffs == 0 else f"parity: NO ({diffs} differences)")
    return "\n".join(lines) + "\n"
