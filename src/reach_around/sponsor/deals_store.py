# SPDX-License-Identifier: Apache-2.0
"""Local, owner-only persistence for the sponsor pipeline."""

from __future__ import annotations

import csv
import io
import json
from collections.abc import Callable
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from reach_around.sponsor.deals import Deal, Stage, conflict
from reach_around.store.sqlite import SqliteDb

VERSION = 1
KINDS = ("lead", "quote", "deal", "reminder")


class DealStore:
    """A local store. Records are plain JSON-compatible owner-entered data."""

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

    def put(self, kind: str, record: dict[str, Any]) -> None:
        if (
            kind not in KINDS
            or not isinstance(record.get("id"), str)
            or not record["id"]
        ):
            raise ValueError("invalid record")
        self.db.execute(
            "INSERT OR REPLACE INTO deal_records VALUES (?, ?, ?)",
            (kind, record["id"], json.dumps(record, sort_keys=True)),
        )

    def records(self, kind: str) -> list[dict[str, Any]]:
        if kind not in KINDS:
            raise ValueError("invalid record kind")
        return [
            json.loads(str(row[0]))
            for row in self.db.query(
                "SELECT data FROM deal_records WHERE kind = ? ORDER BY id", (kind,)
            )
        ]

    def export_json(self) -> str:
        return json.dumps({kind: self.records(kind) for kind in KINDS}, sort_keys=True)

    def export_csv(self) -> str:
        output = io.StringIO(newline="")
        writer = csv.writer(output)
        writer.writerow(("kind", "id", "data"))
        for kind in KINDS:
            for record in self.records(kind):
                cells = (kind, record["id"], json.dumps(record, sort_keys=True))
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
                    self.put(kind, record)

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
                self.put(cells[0], record)

    def warnings(self, category: str, starts: date, ends: date) -> list[dict[str, Any]]:
        leads = {item["id"]: item for item in self.records("lead")}
        return [
            item
            for item in self.records("deal")
            if leads.get(item["lead_id"], {}).get("stage") == Stage.ACCEPTED
            and conflict(
                Deal(
                    item["lead_id"],
                    item["category"],
                    date.fromisoformat(item["starts"]),
                    date.fromisoformat(item["ends"]),
                ),
                category,
                starts,
                ends,
            )
        ]

    def refresh(self) -> list[dict[str, Any]]:
        """Create due reminders and expire quotes using the injected date."""
        today = self.clock()
        with self.db.transaction(immediate=True):
            leads = {item["id"]: item for item in self.records("lead")}
            existing = {item["id"] for item in self.records("reminder")}

            def add(identifier: str, lead_id: str, what: str, deadline: date) -> None:
                if deadline <= today and identifier not in existing:
                    self.put(
                        "reminder",
                        {
                            "id": identifier,
                            "lead_id": lead_id,
                            "what": what,
                            "date": deadline.isoformat(),
                            "completed": False,
                        },
                    )
                    existing.add(identifier)

            for quote in self.records("quote"):
                lead = leads[quote["lead_id"]]
                if lead["stage"] not in (Stage.SENT, Stage.QUOTED):
                    continue
                sent = date.fromisoformat(quote["sent"])
                expiry = date.fromisoformat(
                    quote.get("valid_until", (sent + timedelta(days=30)).isoformat())
                )
                if today >= expiry:
                    lead["stage"] = Stage.EXPIRED
                    self.put("lead", lead)
                    continue
                for days in (3, 10):
                    add(
                        f"followup:{lead['id']}:{days}",
                        lead["id"],
                        "follow-up due",
                        sent + timedelta(days=days),
                    )
            for deal in self.records("deal"):
                for name in ("deliverables", "flight_dates"):
                    for index, deadline in enumerate(deal.get(name, [])):
                        target = date.fromisoformat(
                            deadline["date"] if isinstance(deadline, dict) else deadline
                        )
                        for days in (7, 1):
                            add(
                                f"{deal['id']}:{name}:{index}:{days}",
                                deal["lead_id"],
                                f"{name.replace('_', ' ')} due",
                                target - timedelta(days=days),
                            )
        return [item for item in self.records("reminder") if not item.get("completed")]

    def complete_followup(self, reminder_id: str) -> None:
        with self.db.transaction(immediate=True):
            reminders = self.records("reminder")
            reminder = next(item for item in reminders if item["id"] == reminder_id)
            if not reminder_id.startswith("followup:"):
                raise ValueError("not a follow-up")
            reminder["completed"] = True
            self.put("reminder", reminder)
            if (
                sum(
                    1
                    for item in reminders
                    if item["lead_id"] == reminder["lead_id"]
                    and item["id"].startswith("followup:")
                    and item.get("completed")
                )
                >= 2
            ):
                lead = next(
                    item
                    for item in self.records("lead")
                    if item["id"] == reminder["lead_id"]
                )
                if lead["stage"] in (Stage.SENT, Stage.QUOTED):
                    lead["stage"] = Stage.LOST
                    self.put("lead", lead)
