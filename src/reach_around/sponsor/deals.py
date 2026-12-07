# SPDX-License-Identifier: Apache-2.0
"""Validated owner-side deal records and deadlines."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, fields
from datetime import date as Date
from datetime import datetime, timedelta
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
        or any(unicodedata.category(c) == "Cc" for c in value)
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


def _validate(record: Lead | QuoteRef | Deal | Reminder) -> None:
    for field in fields(record):
        name = field.name
        value = getattr(record, name)
        if value is None:
            continue
        if name in ("id", "lead_id"):
            object.__setattr__(record, name, _id(value))
        elif name in (
            "last_touched",
            "stage_changed_at",
            "sent",
            "valid_until",
            "starts",
            "ends",
            "date",
            "completed_at",
        ):
            object.__setattr__(record, name, _date(value))
        elif name == "category":
            _category(value)
        elif name == "stage":
            try:
                object.__setattr__(record, name, Stage(value))
            except (ValueError, TypeError) as exc:
                raise DealError("invalid stage") from exc
        elif name in ("brand", "notes", "what"):
            if name == "notes" and value == "":
                continue
            _text(value, 200 if name == "brand" else 2000, name)
        elif name == "completed" and not isinstance(value, bool):
            raise DealError("invalid completed")


@dataclass(frozen=True)
class Lead:
    id: str
    brand: str
    category: str
    stage: Stage
    last_touched: Date
    stage_changed_at: Date | None = None
    notes: str = ""

    def __post_init__(self) -> None:
        _validate(self)


@dataclass(frozen=True)
class QuoteRef:
    id: str
    lead_id: str
    sent: Date
    valid_until: Date | None = None

    def __post_init__(self) -> None:
        _validate(self)


@dataclass(frozen=True)
class Deal:
    lead_id: str
    category: str
    starts: Date
    ends: Date
    id: str = "deal"

    def __post_init__(self) -> None:
        _validate(self)
        if self.starts > self.ends:
            raise DealError("invalid exclusivity window")


@dataclass(frozen=True)
class Reminder:
    lead_id: str
    what: str
    date: Date
    id: str = "reminder"
    completed: bool = False
    completed_at: Date | None = None

    def __post_init__(self) -> None:
        _validate(self)


def due(lead: Lead, today: Date) -> list[Reminder]:
    if lead.stage != Stage.QUOTED:
        return []
    return [
        Reminder(lead.id, "follow-up due", deadline)
        for days in (3, 10)
        if (deadline := lead.last_touched + timedelta(days=days)) <= today
    ]


def conflict(deal: Deal, category: str, starts: Date, ends: Date) -> bool:
    _category(category)
    starts, ends = _date(starts), _date(ends)
    if starts > ends:
        raise DealError("invalid exclusivity window")
    return deal.category == category and starts <= deal.ends and deal.starts <= ends
