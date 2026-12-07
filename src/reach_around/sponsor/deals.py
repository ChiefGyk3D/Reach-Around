# SPDX-License-Identifier: Apache-2.0
"""Pure owner-side deal deadlines and exclusivity checks."""

from dataclasses import dataclass
from datetime import date, timedelta
from enum import StrEnum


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


@dataclass(frozen=True)
class Lead:
    id: str
    brand: str
    category: str
    stage: Stage
    last_touched: date


@dataclass(frozen=True)
class Deal:
    lead_id: str
    category: str
    starts: date
    ends: date


@dataclass(frozen=True)
class Reminder:
    lead_id: str
    what: str
    date: date


def due(lead: Lead, today: date) -> list[Reminder]:
    """List follow-up deadlines for an unanswered quote."""
    if lead.stage != Stage.QUOTED:
        return []
    return [
        Reminder(lead.id, "follow-up due", deadline)
        for days in (3, 10)
        if (deadline := lead.last_touched + timedelta(days=days)) <= today
    ]


def conflict(deal: Deal, category: str, starts: date, ends: date) -> bool:
    """Check inclusive exclusivity windows for the same category."""
    if starts > ends or deal.starts > deal.ends:
        raise ValueError("invalid exclusivity window")
    return deal.category == category and starts <= deal.ends and deal.starts <= ends


# The persistence layer is deliberately separate from the pure calculations above.
