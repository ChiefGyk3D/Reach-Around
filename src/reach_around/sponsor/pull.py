# SPDX-License-Identifier: Apache-2.0
"""Owner-side pull and delete for remote Worker sponsor quote requests (#642).

Fetches pending quote requests from ``GET /k/quote/admin/pull``, optionally
imports them into the local ``DealStore``, deletes confirmed rows via
``DELETE /k/quote/admin/<REF>``, and verifies deletion with a read-back pull.
Dry-run by default so nothing is modified or deleted unless ``apply=True``.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import urlsplit

from reach_around.net.egress import EgressBlocked, HttpsTransport, TransportRequest
from reach_around.net.egress import Transport as EgressTransport
from reach_around.sponsor.deals import Lead, Stage, utc_day
from reach_around.sponsor.deals_store import DealStore

MAX_PULL_BYTES = 512 * 1024
MAX_DELETE_BYTES = 16 * 1024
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
    line_count: int
    total_low_cents: int
    total_high_cents: int
    name: str
    email: str | None
    brand: str
    budget: str
    notes: str
    table_as_of: str


@dataclass(frozen=True)
class PullResult:
    fetched: int
    imported: int
    deleted: int
    verified: bool
    refs: tuple[str, ...]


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
        out.append(
            PulledQuote(
                ref=ref,
                created_ts=_req_int(item, "created_ts"),
                currency=currency,
                line_count=_req_int(item, "line_count", minimum=1),
                total_low_cents=low,
                total_high_cents=high,
                name=_req_str(item, "name"),
                email=email_raw,
                brand=_req_str(item, "brand", allow_empty=True),
                budget=_req_str(item, "budget", allow_empty=True),
                notes=_req_str(item, "notes", allow_empty=True),
                table_as_of=_req_str(item, "table_as_of"),
            )
        )
    return out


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
    try:
        payload = json.loads(res.body.decode("utf-8"), object_pairs_hook=_unique_pairs)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PullError("delete response is not valid JSON") from exc
    if payload.get("deleted") is not True or payload.get("ref") != ref:
        raise PullError(f"delete response did not confirm removal of {ref}")


def pull_quotes(
    store: DealStore,
    settings: PullSettings,
    *,
    apply: bool = False,
    transport: EgressTransport | None = None,
    now: datetime | None = None,
) -> PullResult:
    """Pull remote quotes into DealStore and delete confirmed rows with read-back.

    Dry-run by default (``apply=False``): fetches remote rows without writing
    to ``store`` or issuing any DELETE request.
    """
    token = _read_token(settings.token_env)
    tx = (
        transport
        if transport is not None
        else HttpsTransport(total_timeout=settings.timeout)
    )
    quotes = _fetch_quotes(settings, token, tx)
    refs = tuple(q.ref for q in quotes)
    if not apply or not quotes:
        return PullResult(
            fetched=len(quotes),
            imported=0,
            deleted=0,
            verified=not apply or len(quotes) == 0,
            refs=refs,
        )

    today = utc_day(now if now is not None else datetime.now(UTC))
    existing_ids = {record.id for record in store.records("lead")}
    imported = 0
    for q in quotes:
        lead_id = f"quote-{q.ref.lower()}"
        if lead_id not in existing_ids:
            label = (q.brand or q.name).strip()[:80] or "Inbound Sponsor"
            store.put(
                "lead",
                Lead(lead_id, label, "inbound-quote", Stage.NEW, today),
            )
            existing_ids.add(lead_id)
            imported += 1

    deleted = 0
    for q in quotes:
        _delete_quote(settings, token, q.ref, tx)
        deleted += 1

    # Read-back verification: confirm none of the deleted refs remain remotely.
    remaining = {q.ref for q in _fetch_quotes(settings, token, tx)}
    still_present = [ref for ref in refs if ref in remaining]
    if still_present:
        raise PullError(
            "read-back verification failed: deleted quote requests still present"
        )

    return PullResult(
        fetched=len(quotes),
        imported=imported,
        deleted=deleted,
        verified=True,
        refs=refs,
    )
