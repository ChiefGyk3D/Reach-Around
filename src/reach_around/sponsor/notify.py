# SPDX-License-Identifier: Apache-2.0
"""Contact-free local deal reminders."""

from __future__ import annotations

import json
import os
import socket
from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4

from reach_around.sponsor.deals import Reminder, utc_day
from reach_around.sponsor.deals_store import DealStore

PUSHOVER_URL = "https://api.pushover.net/1/messages.json"


@dataclass(frozen=True)
class Message:
    title: str
    body: str
    priority: int = 0


class Transport(Protocol):
    def send(self, message: Message) -> None: ...


def notify_due(store: DealStore, transport: Transport, now: date | datetime) -> None:
    """Send the daily summary and mark one due reminder after success."""
    summaries = store.due(now)
    if not summaries:
        return
    today = utc_day(now)
    reminders = [
        record
        for record in store.records("reminder")
        if isinstance(record, Reminder)
        and not record.completed
        and record.date <= today
    ]
    if not reminders:
        return
    claim_id = ":" + uuid4().hex
    if not store.claim_delivery(today, now, claim_id=claim_id):
        return
    message = Message(title="Deal reminder", body=f"{len(reminders)} items due")
    try:
        store.assert_claim(today, now.isoformat() + claim_id)
        transport.send(message)
    except KeyboardInterrupt:
        raise AmbiguousDelivery("Pushover delivery outcome unknown") from None
    except AmbiguousDelivery:
        raise
    except (DeliveryError, ValueError):
        store._release_after_definite_failure(today, now.isoformat() + claim_id)
        raise
    store.finish_delivery(today, now.isoformat() + claim_id)
    store.mark_delivered(reminders[0].id, now)


@dataclass(frozen=True)
class PushoverSettings:
    token_env: str
    user_env: str
    timeout: float = 10

    def __post_init__(self) -> None:
        if not 0 < self.timeout <= 30:
            raise ValueError("timeout must be greater than 0 and at most 30 seconds")


class AmbiguousDelivery(Exception):
    """The request may have reached Pushover; its outcome is unknown."""


class DeliveryError(Exception):
    """Pushover refused the request or returned an unexpected response."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        return None


class _Response(Protocol):
    status: int

    def read(self, size: int = -1) -> bytes: ...

    def close(self) -> None: ...


class _Opener(Protocol):
    def open(self, request: Request, timeout: float) -> _Response: ...


def classify_status(status: int) -> Literal["definite", "ambiguous"]:
    # 400-499 except 408/429: definite rejection; all other statuses: ambiguous.
    if 400 <= status < 500 and status not in (408, 429):
        return "definite"
    return "ambiguous"


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


class PushoverTransport:
    def __init__(self, settings: PushoverSettings, opener: _Opener | None = None):
        self.settings = settings
        self.opener = opener if opener is not None else build_opener(_NoRedirect())

    def send(self, message: Message) -> None:
        token = os.environ.get(self.settings.token_env)
        if not token:
            raise ValueError(f"Missing environment variable: {self.settings.token_env}")
        user = os.environ.get(self.settings.user_env)
        if not user:
            raise ValueError(f"Missing environment variable: {self.settings.user_env}")
        body = urlencode(
            {
                "token": token,
                "user": user,
                "title": message.title,
                "message": message.body,
                "priority": message.priority,
            }
        ).encode("utf-8")
        request = Request(PUSHOVER_URL, data=body, method="POST")
        try:
            response = self.opener.open(request, timeout=self.settings.timeout)
            try:
                if not 200 <= response.status < 300:
                    if classify_status(response.status) == "definite":
                        raise DeliveryError("Pushover rejected the request")
                    raise AmbiguousDelivery("Pushover delivery outcome unknown")
                try:
                    response_body = b""
                    for _ in range(64):
                        chunk = response.read(16 * 1024 + 1 - len(response_body))
                        if not chunk:
                            break
                        response_body += chunk
                        if len(response_body) > 16 * 1024:
                            raise AmbiguousDelivery("Pushover response ambiguous")
                    else:
                        raise AmbiguousDelivery("Pushover response ambiguous")
                    if not response_body:
                        raise AmbiguousDelivery("Pushover response ambiguous")
                    try:
                        headers = response.headers  # type: ignore[union-attr]
                    except AttributeError:
                        headers = None
                    if headers is not None:
                        length = headers.get("Content-Length")
                        if length is not None and int(length) != len(response_body):
                            raise AmbiguousDelivery("Pushover response ambiguous")
                    payload = json.loads(response_body, object_pairs_hook=_unique_pairs)
                except AmbiguousDelivery:
                    raise
                except Exception:
                    raise AmbiguousDelivery("Pushover response ambiguous") from None
                if not isinstance(payload, dict):
                    raise AmbiguousDelivery("Pushover response ambiguous")
                status = payload.get("status")
                if type(status) is not int or status not in (0, 1):
                    raise AmbiguousDelivery("Pushover response ambiguous")
                # Only an explicit rejection permits releasing the delivery claim.
                if status == 0:
                    raise DeliveryError("Pushover rejected the request")
                if "errors" in payload:
                    raise AmbiguousDelivery("Pushover response ambiguous")
            finally:
                response.close()
        except HTTPError as exc:
            if isinstance(exc.code, int) and classify_status(exc.code) == "definite":
                raise DeliveryError("Pushover rejected the request") from None
            raise AmbiguousDelivery("Pushover delivery outcome unknown") from None
        except URLError as exc:
            if isinstance(exc.reason, (socket.gaierror, ConnectionRefusedError)):
                raise DeliveryError("Pushover DNS lookup failed") from None
            raise AmbiguousDelivery("Pushover delivery outcome unknown") from None
        except ConnectionRefusedError:
            raise DeliveryError("Pushover connection refused") from None
        except (OSError, TimeoutError):
            raise AmbiguousDelivery("Pushover delivery outcome unknown") from None
