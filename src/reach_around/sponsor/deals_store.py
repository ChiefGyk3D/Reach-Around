# SPDX-License-Identifier: Apache-2.0
"""Local, owner-only persistence for the sponsor pipeline."""

from __future__ import annotations

import csv
import io
import json
from collections.abc import Callable
from dataclasses import asdict, replace
from datetime import date, timedelta
from pathlib import Path

from reach_around.sponsor.deals import Deal, Lead, QuoteRef, Reminder, Stage, conflict
from reach_around.store.sqlite import SqliteDb

VERSION = 1
KINDS = ("lead", "quote", "deal", "reminder")
Record = Lead | QuoteRef | Deal | Reminder
_TYPES: dict[str, type[Lead] | type[QuoteRef] | type[Deal] | type[Reminder]] = {
    "lead": Lead,
    "quote": QuoteRef,
    "deal": Deal,
    "reminder": Reminder,
}


class DealStore:
    """A local store of validated owner-entered records."""

    def __init__(self, path: Path, *, clock: Callable[[], date] = date.today) -> None:
        self.clock = clock
        self.db = SqliteDb(path)
        try:
            with self.db.transaction(immediate=True):
                self.db.execute(
                    "CREATE TABLE IF NOT EXISTS deal_schema (version INTEGER NOT NULL)"
                )
                rows = self.db.query("SELECT version FROM deal_schema")
                if rows and (len(rows) != 1 or rows[0][0] != VERSION):
                    raise ValueError(
                        f"unsupported deal schema version; expected {VERSION} "
                        "(older versions require migration)"
                    )
                if not rows:
                    self.db.execute("INSERT INTO deal_schema VALUES (?)", (VERSION,))
                self.db.execute(
                    "CREATE TABLE IF NOT EXISTS deal_records (kind TEXT NOT NULL, "
                    "id TEXT NOT NULL, data TEXT NOT NULL, PRIMARY KEY (kind, id))"
                )
        except BaseException:
            self.db.close()
            raise

    def __enter__(self) -> DealStore:
        return self

    def __exit__(self, *args: object) -> None:
        self.db.close()

    def put(self, kind: str, record: Record) -> None:
        if kind not in _TYPES or not isinstance(record, _TYPES[kind]):
            raise ValueError("invalid record")
        self.db.execute(
            "INSERT OR REPLACE INTO deal_records VALUES (?, ?, ?)",
            (kind, record.id, json.dumps(asdict(record), sort_keys=True, default=str)),
        )

    def records(self, kind: str) -> list[Record]:
        if kind not in _TYPES:
            raise ValueError("invalid record kind")
        return [
            _TYPES[kind](**json.loads(str(row[0])))
            for row in self.db.query(
                "SELECT data FROM deal_records WHERE kind = ? ORDER BY id", (kind,)
            )
        ]

    def export_json(self) -> str:
        return json.dumps(
            {kind: [asdict(r) for r in self.records(kind)] for kind in KINDS},
            sort_keys=True,
            default=str,
        )

    def export_csv(self) -> str:
        output = io.StringIO(newline="")
        writer = csv.writer(output)
        writer.writerow(("kind", "id", "data"))
        for kind in KINDS:
            for record in self.records(kind):
                cells = (
                    kind,
                    record.id,
                    json.dumps(asdict(record), sort_keys=True, default=str),
                )
                writer.writerow(
                    [
                        "'" + cell
                        if cell.startswith(("=", "+", "-", "@", "\t", "\r", "'"))
                        else cell
                        for cell in cells
                    ]
                )
        return output.getvalue()

    def import_json(self, data: str) -> None:
        records = json.loads(data)
        if set(records) != set(KINDS):
            raise ValueError("invalid export")
        with self.db.transaction(immediate=True):
            for kind in KINDS:
                for record in records[kind]:
                    self.put(kind, _TYPES[kind](**record))

    def import_csv(self, data: str) -> None:
        with self.db.transaction(immediate=True):
            reader = csv.DictReader(io.StringIO(data, newline=""))
            if reader.fieldnames != ["kind", "id", "data"]:
                raise ValueError("invalid export")
            for row in reader:
                cells = [row[key] for key in ("kind", "id", "data")]
                cells = [
                    cell[1:]
                    if cell.startswith("'")
                    and cell[1:].startswith(("=", "+", "-", "@", "\t", "\r", "'"))
                    else cell
                    for cell in cells
                ]
                record = json.loads(cells[2])
                if record.get("id") != cells[1]:
                    raise ValueError("record id mismatch")
                if cells[0] not in _TYPES:
                    raise ValueError("invalid record kind")
                self.put(cells[0], _TYPES[cells[0]](**record))

    def warnings(self, category: str, starts: date, ends: date) -> list[Deal]:
        leads = {r.id: r for r in self.records("lead") if isinstance(r, Lead)}
        return [
            r
            for r in self.records("deal")
            if isinstance(r, Deal)
            and r.lead_id in leads
            and leads[r.lead_id].stage == Stage.ACCEPTED
            and conflict(r, category, starts, ends)
        ]

    def refresh(self) -> list[Reminder]:
        """Create due reminders and expire quotes using the injected date."""
        today = self.clock()
        with self.db.transaction(immediate=True):
            leads = {r.id: r for r in self.records("lead") if isinstance(r, Lead)}
            existing = {r.id for r in self.records("reminder")}
            for quote in self.records("quote"):
                if not isinstance(quote, QuoteRef):
                    raise ValueError("invalid quote")
                lead = leads[quote.lead_id]
                if lead.stage not in (Stage.SENT, Stage.QUOTED):
                    continue
                expiry = quote.valid_until or quote.sent + timedelta(days=30)
                if today >= expiry:
                    self.put("lead", replace(lead, stage=Stage.EXPIRED))
                    continue
                for days in (3, 10):
                    identifier = f"followup_{lead.id}_{days}"
                    deadline = quote.sent + timedelta(days=days)
                    if deadline <= today and identifier not in existing:
                        self.put(
                            "reminder",
                            Reminder(lead.id, "follow-up due", deadline, identifier),
                        )
                        existing.add(identifier)
        return [
            r
            for r in self.records("reminder")
            if isinstance(r, Reminder) and not r.completed
        ]

    def complete_followup(self, reminder_id: str) -> None:
        with self.db.transaction(immediate=True):
            reminders = [r for r in self.records("reminder") if isinstance(r, Reminder)]
            reminder = next(r for r in reminders if r.id == reminder_id)
            if not reminder_id.startswith("followup_"):
                raise ValueError("not a follow-up")
            self.put("reminder", replace(reminder, completed=True))
            if (
                sum(
                    1
                    for r in reminders
                    if r.lead_id == reminder.lead_id
                    and r.id.startswith("followup_")
                    and (r.completed or r.id == reminder_id)
                )
                >= 2
            ):
                lead = next(
                    r
                    for r in self.records("lead")
                    if isinstance(r, Lead) and r.id == reminder.lead_id
                )
                if not isinstance(lead, Lead):
                    raise ValueError("invalid lead")
                if lead.stage in (Stage.SENT, Stage.QUOTED):
                    self.put("lead", replace(lead, stage=Stage.LOST))
