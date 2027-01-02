# SPDX-License-Identifier: Apache-2.0
"""Owner-side pull and delete for remote Worker sponsor quote requests (#642).

Fetches pending quote requests from ``GET /k/quote/admin/pull`` across bounded
pages, durably persists every full quote record to an owner-only (0o600) local
archive beside ``DealStore`` and verifies it on disk BEFORE deleting confirmed
rows via ``DELETE /k/quote/admin/<REF>`` and confirming removal by read-back.
Dry-run by default so nothing is modified or deleted unless ``apply=True``.
"""

from __future__ import annotations

import errno
import fcntl
import json
import os
import re
import stat
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from reach_around.net.egress import EgressBlocked, HttpsTransport, TransportRequest
from reach_around.net.egress import Transport as EgressTransport
from reach_around.sponsor.deals import Lead, Stage, utc_day
from reach_around.sponsor.deals_store import DealStore

MAX_PULL_BYTES = 512 * 1024
MAX_DELETE_BYTES = 16 * 1024
MAX_ARCHIVE_BYTES = 8 * 1024 * 1024
MAX_PULL_PAGES = 20
DEFAULT_PULL_LIMIT = 50
QUOTE_PULL_PATH = "/k/quote/admin/pull"
QUOTE_DELETE_PREFIX = "/k/quote/admin/"
_REF_RE = re.compile(r"^[0-9A-Z]{16}$")
_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
_ENV_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")


class PullError(RuntimeError):
    """Raised when remote quote pull, delete, or read-back verification fails."""


@dataclass(frozen=True)
class PullSettings:
    endpoint_url: str
    token_env: str
    timeout: float = 10.0

    def __post_init__(self) -> None:
        if not 0 < self.timeout <= 30:
            raise ValueError("timeout must be greater than 0 and at most 30 seconds")
        if not _ENV_NAME_RE.fullmatch(self.token_env):
            raise ValueError("token_env must be a valid environment variable name")
        parts = urlsplit(self.endpoint_url)
        if (
            parts.scheme != "https"
            or not parts.hostname
            or parts.path not in ("", "/")
            or parts.username
            or parts.password
            or parts.query
            or parts.fragment
        ):
            raise ValueError("endpoint_url must be a plain https://host origin")

    @property
    def host(self) -> str:
        host = urlsplit(self.endpoint_url).hostname
        if not host:
            raise ValueError("endpoint_url missing host")
        return host


@dataclass(frozen=True)
class PulledQuote:
    ref: str
    created_ts: int
    currency: str
    selection_json: str
    line_count: int
    total_low_cents: int
    total_high_cents: int
    name: str
    email: str | None
    brand: str
    budget: str
    notes: str
    table_as_of: str
    valid_until: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "ref": self.ref,
            "created_ts": self.created_ts,
            "currency": self.currency,
            "selection_json": self.selection_json,
            "line_count": self.line_count,
            "total_low_cents": self.total_low_cents,
            "total_high_cents": self.total_high_cents,
            "name": self.name,
            "email": self.email,
            "brand": self.brand,
            "budget": self.budget,
            "notes": self.notes,
            "table_as_of": self.table_as_of,
            "valid_until": self.valid_until,
        }


@dataclass(frozen=True)
class PullResult:
    fetched: int
    imported: int
    deleted: int
    verified: bool
    refs: tuple[str, ...]
    has_more: bool = False
    archive_path: Path | None = None


def quotes_archive_path(store: DealStore) -> Path:
    """Owner-only local archive path for full pulled quote records beside DealStore."""
    return store.path.parent / f"{store.path.stem}.quotes.json"


def quotes_lock_path(archive_path: Path) -> Path:
    """Exclusive lock file path guarding concurrent pull --apply runs."""
    return Path(f"{archive_path}.lock")


@contextmanager
def _archive_lock(archive_path: Path) -> Iterator[None]:
    lock_path = quotes_lock_path(archive_path)
    flags = (
        os.O_CREAT
        | os.O_RDWR
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        fd = os.open(lock_path, flags, 0o600)
    except OSError as exc:
        raise PullError("unable to open pull lock file") from exc
    locked = False
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise PullError("refusing non-regular pull lock file")
        os.fchmod(fd, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EWOULDBLOCK, errno.EAGAIN):
                raise PullError("another pull is already running") from None
            raise PullError("unable to acquire pull lock") from exc
        locked = True
        yield
    finally:
        if locked:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    out: dict[str, object] = {}
    for key, value in pairs:
        if key in out:
            raise PullError("duplicate JSON key in remote response")
        out[key] = value
    return out


def _req_str(obj: dict[str, object], key: str, *, allow_empty: bool = False) -> str:
    val = obj.get(key)
    if not isinstance(val, str) or (not allow_empty and not val):
        raise PullError(f"invalid quote field: {key}")
    return val


def _req_int(obj: dict[str, object], key: str, *, minimum: int = 0) -> int:
    val = obj.get(key)
    if type(val) is not int or val < minimum:
        raise PullError(f"invalid quote integer field: {key}")
    return val


def parse_pulled_quotes(body: bytes) -> list[PulledQuote]:
    if not body or len(body) > MAX_PULL_BYTES:
        raise PullError("invalid pull response size")
    try:
        payload = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_pairs)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PullError("pull response is not valid JSON") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("quotes"), list):
        raise PullError("pull response missing quotes list")
    out: list[PulledQuote] = []
    seen: set[str] = set()
    for item in payload["quotes"]:
        if not isinstance(item, dict):
            raise PullError("quote entry must be an object")
        ref = _req_str(item, "ref")
        if not _REF_RE.fullmatch(ref) or ref in seen:
            raise PullError("invalid or duplicate quote ref")
        seen.add(ref)
        currency = _req_str(item, "currency")
        if not _CURRENCY_RE.fullmatch(currency):
            raise PullError("invalid quote currency")
        low = _req_int(item, "total_low_cents")
        high = _req_int(item, "total_high_cents", minimum=low)
        email_raw = item.get("email")
        if email_raw is not None and not isinstance(email_raw, str):
            raise PullError("invalid quote email field")
        valid_until_raw = item.get("valid_until")
        if valid_until_raw is not None and not isinstance(valid_until_raw, str):
            raise PullError("invalid quote valid_until field")
        out.append(
            PulledQuote(
                ref=ref,
                created_ts=_req_int(item, "created_ts"),
                currency=currency,
                selection_json=_req_str(item, "selection_json"),
                line_count=_req_int(item, "line_count", minimum=1),
                total_low_cents=low,
                total_high_cents=high,
                name=_req_str(item, "name"),
                email=email_raw,
                brand=_req_str(item, "brand", allow_empty=True),
                budget=_req_str(item, "budget", allow_empty=True),
                notes=_req_str(item, "notes", allow_empty=True),
                table_as_of=_req_str(item, "table_as_of"),
                valid_until=valid_until_raw,
            )
        )
    return out


def _read_archive(archive_path: Path) -> dict[str, dict[str, object]]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(archive_path, flags)
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise PullError("refusing unsafe quotes archive") from exc
    try:
        mode = os.fstat(fd).st_mode
        if not stat.S_ISREG(mode):
            os.close(fd)
            raise PullError("refusing non-regular quotes archive")
        with os.fdopen(fd, "rb") as handle:
            raw = handle.read(MAX_ARCHIVE_BYTES + 1)
    except PullError:
        raise
    except OSError as exc:
        raise PullError("unable to read local quotes archive") from exc
    if len(raw) > MAX_ARCHIVE_BYTES:
        raise PullError("local quotes archive exceeds size cap")
    try:
        doc = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_pairs)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PullError("local quotes archive is not valid JSON") from exc
    if not isinstance(doc, dict) or not isinstance(doc.get("quotes"), dict):
        raise PullError("local quotes archive has invalid structure")
    records: dict[str, dict[str, object]] = {}
    for ref, entry in doc["quotes"].items():
        if not isinstance(ref, str) or not isinstance(entry, dict):
            raise PullError("local quotes archive contains invalid entry")
        records[ref] = entry
    return records


def _fsync_dir(directory: Path) -> None:
    dir_fd = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _persist_and_verify_archive(archive_path: Path, quotes: list[PulledQuote]) -> None:
    """Atomically persist full quote records (0o600), fsync dir, and verify on disk."""
    existing = _read_archive(archive_path)
    for q in quotes:
        existing[q.ref] = q.to_dict()
    encoded = (
        json.dumps({"version": 1, "quotes": existing}, sort_keys=True, indent=2) + "\n"
    ).encode("utf-8")
    if len(encoded) > MAX_ARCHIVE_BYTES:
        raise PullError("local quotes archive exceeds size cap")

    tmp_fd, tmp_name = tempfile.mkstemp(
        prefix=".quotes-", suffix=".tmp", dir=str(archive_path.parent)
    )
    tmp_path = Path(tmp_name)
    fd_open = True
    try:
        os.fchmod(tmp_fd, 0o600)
        fd_open = False
        with os.fdopen(tmp_fd, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, archive_path)
    except BaseException:
        if fd_open:
            os.close(tmp_fd)
        if tmp_path.exists():
            tmp_path.unlink()
        raise

    # Make the replaced directory entry crash-durable before any remote DELETE.
    _fsync_dir(archive_path.parent)

    # Read-back verification on disk before any remote DELETE is allowed.
    verified = _read_archive(archive_path)
    for q in quotes:
        if verified.get(q.ref) != q.to_dict():
            raise PullError(f"local archive verification failed for {q.ref}")


def _read_token(token_env: str) -> str:
    token = os.environ.get(token_env, "")
    if len(token.encode("utf-8")) < 32:
        raise PullError(f"missing or short token in environment variable {token_env}")
    return token


def _fetch_quotes(
    settings: PullSettings, token: str, transport: EgressTransport
) -> list[PulledQuote]:
    req = TransportRequest(
        host=settings.host,
        path=QUOTE_PULL_PATH,
        method="GET",
        headers={"Authorization": f"Bearer {token}"},
        body=b"",
        max_bytes=MAX_PULL_BYTES,
    )
    try:
        res = transport(req)
    except EgressBlocked as exc:
        raise PullError(f"pull request blocked: {exc.reason}") from None
    if res.status != 200:
        raise PullError(f"pull request failed with HTTP {res.status}")
    return parse_pulled_quotes(res.body)


def _delete_quote(
    settings: PullSettings, token: str, ref: str, transport: EgressTransport
) -> None:
    if not _REF_RE.fullmatch(ref):
        raise PullError("refusing to delete invalid quote ref")
    req = TransportRequest(
        host=settings.host,
        path=f"{QUOTE_DELETE_PREFIX}{ref}",
        method="DELETE",
        headers={"Authorization": f"Bearer {token}"},
        body=b"",
        max_bytes=MAX_DELETE_BYTES,
    )
    try:
        res = transport(req)
    except EgressBlocked as exc:
        raise PullError(f"delete request blocked: {exc.reason}") from None
    if res.status != 200:
        raise PullError(f"delete request for {ref} failed with HTTP {res.status}")
    if not res.body or len(res.body) > MAX_DELETE_BYTES:
        raise PullError("invalid delete response size")
    try:
        payload = json.loads(res.body.decode("utf-8"), object_pairs_hook=_unique_pairs)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PullError("delete response is not valid JSON") from exc
    if (
        not isinstance(payload, dict)
        or payload.get("deleted") is not True
        or payload.get("ref") != ref
    ):
        raise PullError(f"delete response did not confirm removal of {ref}")


def pull_quotes(
    store: DealStore,
    settings: PullSettings,
    *,
    apply: bool = False,
    transport: EgressTransport | None = None,
    now: datetime | None = None,
    max_pages: int = MAX_PULL_PAGES,
) -> PullResult:
    """Pull remote quotes into local archive + DealStore and delete with read-back.

    Dry-run by default (``apply=False``): fetches the first page without writing
    to ``store``, writing any archive, or issuing any DELETE request.
    """
    if type(max_pages) is not int or not 1 <= max_pages <= MAX_PULL_PAGES:
        raise ValueError(f"max_pages must be between 1 and {MAX_PULL_PAGES}")
    token = _read_token(settings.token_env)
    tx = (
        transport
        if transport is not None
        else HttpsTransport(total_timeout=settings.timeout)
    )
    if not apply:
        page = _fetch_quotes(settings, token, tx)
        return PullResult(
            fetched=len(page),
            imported=0,
            deleted=0,
            verified=True,
            refs=tuple(q.ref for q in page),
            has_more=len(page) >= DEFAULT_PULL_LIMIT,
            archive_path=None,
        )

    archive_path = quotes_archive_path(store)
    with _archive_lock(archive_path):
        page = _fetch_quotes(settings, token, tx)
        if not page:
            return PullResult(
                fetched=0,
                imported=0,
                deleted=0,
                verified=True,
                refs=(),
                has_more=False,
                archive_path=None,
            )

        today = utc_day(now if now is not None else datetime.now(UTC))
        existing_ids = {record.id for record in store.records("lead")}
        all_refs: list[str] = []
        imported = 0
        deleted = 0
        has_more = False

        for _ in range(max_pages):
            if not page:
                break
            page_refs = [q.ref for q in page]
            # Persist full quote details locally and verify on disk BEFORE any DELETE.
            _persist_and_verify_archive(archive_path, page)

            for q in page:
                lead_id = f"quote-{q.ref.lower()}"
                if lead_id not in existing_ids:
                    label = (q.brand or q.name).strip()[:80] or "Inbound Sponsor"
                    store.put(
                        "lead",
                        Lead(lead_id, label, "inbound-quote", Stage.NEW, today),
                    )
                    existing_ids.add(lead_id)
                    imported += 1

            for q in page:
                _delete_quote(settings, token, q.ref, tx)
                deleted += 1
                all_refs.append(q.ref)

            # Read-back verification: confirm none of this page's deleted refs remain.
            next_page = _fetch_quotes(settings, token, tx)
            remaining = {q.ref for q in next_page}
            if any(ref in remaining for ref in page_refs):
                raise PullError(
                    "read-back verification failed: "
                    "deleted quote requests still present"
                )
            page = next_page
        else:
            if page:
                has_more = True

        return PullResult(
            fetched=len(all_refs),
            imported=imported,
            deleted=deleted,
            verified=not has_more,
            refs=tuple(all_refs),
            has_more=has_more,
            archive_path=archive_path,
        )
