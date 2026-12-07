# SPDX-License-Identifier: Apache-2.0
"""Validated owner-side deal records and deadlines."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from datetime import date as Date
from enum import StrEnum


class DealError(ValueError):
    """Invalid deal record or transition."""


class Stage(StrEnum):
    NEW = "new"
    DRAFTED = "drafted"
    SENT = "sent"
    REPLIED = "replied"
    QUOTED = "quoted"
    NEGOTIATING = "negotiating"
    ACCEPTED = "accepted"
    DECLINED = "declined"
    LOST = "lost"
    EXPIRED = "expired"


def _text(value: object, limit: int, name: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > limit
        or any(
            unicodedata.category(c) in ("Cc", "Cf")
            and not (name == "notes" and c == "\n")
            for c in value
        )
    ):
        raise DealError(f"invalid {name}")
    return value


def _id(value: object) -> str:
    if (
        isinstance(value, int)
        and not isinstance(value, bool)
        and 0 < value <= 2**63 - 1
    ):
        return str(value)
    if isinstance(value, str) and re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", value
    ):
        return value
    raise DealError("invalid id")


def _date(value: object) -> Date:
    if isinstance(value, Date) and not isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            parsed = Date.fromisoformat(value)
            if parsed.isoformat() == value:
                return parsed
        except ValueError:
            pass
    raise DealError("invalid date")


def _category(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-z0-9-]{1,40}", value):
        raise DealError("invalid category")
    return value


def _validate_lead(record: Lead) -> None:
    object.__setattr__(record, "id", _id(record.id))
    _text(record.brand, 200, "brand")
    _category(record.category)
    try:
        object.__setattr__(record, "stage", Stage(record.stage))
    except (ValueError, TypeError) as exc:
        raise DealError("invalid stage") from exc
    object.__setattr__(record, "last_touched", _date(record.last_touched))
    if record.stage_changed_at is not None:
        object.__setattr__(record, "stage_changed_at", _date(record.stage_changed_at))
    if type(record.stage_seq) is not int or record.stage_seq < 0:
        raise DealError("invalid stage sequence")
    if record.notes != "":
        _text(record.notes, 2000, "notes")
    for value in (record.contact_name, record.contact_email):
        if value:
            _text(value, 200, "contact")


def _validate_quote(record: QuoteRef) -> None:
    object.__setattr__(record, "id", _id(record.id))
    object.__setattr__(record, "lead_id", _id(record.lead_id))
    object.__setattr__(record, "sent", _date(record.sent))
    if record.valid_until is not None:
        object.__setattr__(record, "valid_until", _date(record.valid_until))
    if not isinstance(record.superseded, bool):
        raise DealError("invalid superseded")
    if type(record.expiry_seq) is not int or record.expiry_seq < 0:
        raise DealError("invalid expiry sequence")


def _validate_deal(record: Deal) -> None:
    object.__setattr__(record, "id", _id(record.id))
    object.__setattr__(record, "lead_id", _id(record.lead_id))
    _category(record.category)
    object.__setattr__(record, "starts", _date(record.starts))
    object.__setattr__(record, "ends", _date(record.ends))


FOLLOW_UP_DUE = "follow-up due"
DELIVERABLE_DUE = "deliverable due"
FLIGHT_DUE = "flight due"
REMINDER_TEXTS = (FOLLOW_UP_DUE, DELIVERABLE_DUE, FLIGHT_DUE)


def _validate_reminder(record: Reminder) -> None:
    object.__setattr__(record, "id", _id(record.id))
    object.__setattr__(record, "lead_id", _id(record.lead_id))
    if record.what not in REMINDER_TEXTS:
        raise DealError("invalid what")
    object.__setattr__(record, "date", _date(record.date))
    if type(record.followup_seq) is not int or record.followup_seq < 0:
        raise DealError("invalid follow-up sequence")
    if not isinstance(record.completed, bool):
        raise DealError("invalid completed")
    if record.completed_at is not None:
        object.__setattr__(record, "completed_at", _date(record.completed_at))


@dataclass(frozen=True, slots=True)
class Lead:
    id: str
    brand: str
    category: str
    stage: Stage
    last_touched: Date
    stage_changed_at: Date | None = None
    notes: str = ""
    contact_name: str = ""
    contact_email: str = ""
    stage_seq: int = 0

    def __post_init__(self) -> None:
        _validate_lead(self)


@dataclass(frozen=True, slots=True)
class QuoteRef:
    id: str
    lead_id: str
    sent: Date
    valid_until: Date | None = None
    expiry_seq: int = 0
    superseded: bool = False

    def __post_init__(self) -> None:
        _validate_quote(self)


@dataclass(frozen=True, slots=True)
class Deal:
    lead_id: str
    category: str
    starts: Date
    ends: Date
    id: str = "deal"
    deliverable_due: Date | None = None
    flight_date: Date | None = None

    def __post_init__(self) -> None:
        _validate_deal(self)
        for field in ("deliverable_due", "flight_date"):
            value = (
                self.deliverable_due if field == "deliverable_due" else self.flight_date
            )
            if value is not None:
                object.__setattr__(self, field, _date(value))
        if self.starts > self.ends:
            raise DealError("invalid exclusivity window")


@dataclass(frozen=True, slots=True)
class Reminder:
    lead_id: str
    what: str
    date: Date
    id: str = "reminder"
    completed: bool = False
    completed_at: Date | None = None
    followup_seq: int = 0

    def __post_init__(self) -> None:
        _validate_reminder(self)


def due(lead: Lead, today: Date) -> list[Reminder]:
    if lead.stage != Stage.QUOTED:
        return []
    return [
        Reminder(lead.id, FOLLOW_UP_DUE, deadline)
        for days in (3, 10)
        if (deadline := lead.last_touched + timedelta(days=days)) <= today
    ]


def conflict(deal: Deal, category: str, starts: Date, ends: Date) -> bool:
    _category(category)
    starts, ends = _date(starts), _date(ends)
    if starts > ends:
        raise DealError("invalid exclusivity window")
    return deal.category == category and starts <= deal.ends and deal.starts <= ends


def utc_day(now: Date | datetime) -> Date:
    """Use the UTC calendar day for datetime clocks; dates are already days."""
    if isinstance(now, datetime):
        if now.tzinfo is None:
            raise DealError("datetime must have a timezone")
        return now.astimezone(UTC).date()
    return _date(now)


def deadlines(deal: Deal, today: Date) -> list[Reminder]:
    """Return deterministic deal deadlines due on or before today."""
    result: list[Reminder] = []
    for label, text, target in (
        ("deliverable", DELIVERABLE_DUE, deal.deliverable_due),
        ("flight", FLIGHT_DUE, deal.flight_date),
    ):
        if target is not None:
            for days in (7, 1):
                deadline = target - timedelta(days=days)
                if deadline <= today:
                    result.append(
                        Reminder(
                            deal.lead_id,
                            text,
                            deadline,
                            f"{label}_{deal.id}_{days}",
                        )
                    )
    return result
