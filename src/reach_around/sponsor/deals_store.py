# SPDX-License-Identifier: Apache-2.0
"""Local, owner-only persistence for the sponsor pipeline."""

from __future__ import annotations

import csv
import io
import json
import re
from collections.abc import Callable
from dataclasses import asdict, fields, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from reach_around.config.loader import _read
from reach_around.kit.output import write_private
from reach_around.sponsor.deals import (
    Deal,
    Lead,
    QuoteRef,
    Reminder,
    Stage,
    conflict,
    deadlines,
    utc_day,
)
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


EXPORT_FIELDS = {
    "lead": ("id", "brand", "category", "stage", "last_touched", "stage_changed_at"),
    "quote": ("id", "lead_id", "sent", "valid_until"),
    "deal": (
        "id",
        "lead_id",
        "category",
        "starts",
        "ends",
        "deliverable_due",
        "flight_date",
    ),
    "reminder": ("id", "lead_id", "date", "completed", "completed_at"),
}


def _export_record(kind: str, record: Record) -> dict[str, object]:
    data = asdict(record)
    return {field: data[field] for field in EXPORT_FIELDS[kind]}


def _restore_record(kind: str, data: dict[str, Any]) -> Record:
    if set(data) != set(EXPORT_FIELDS[kind]):
        raise ValueError("invalid export fields")
    if kind == "reminder":
        data = {**data, "what": "follow-up due"}
    return _TYPES[kind](**data)


# Prefix formula characters and apostrophes; decode only those escaped prefixes.
_ESCAPE = ("=", "+", "-", "@", "\t", "\r", "'")


def _escape(cell: str) -> str:
    return "'" + cell if cell.startswith(_ESCAPE) else cell


def _unescape(cell: str) -> str:
    return cell[1:] if cell.startswith("'") and cell[1:].startswith(_ESCAPE) else cell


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
            {
                kind: [_export_record(kind, r) for r in self.records(kind)]
                for kind in KINDS
            },
            sort_keys=True,
            default=str,
        )

    def export_csv(self) -> str:
        output = io.StringIO(newline="")
        writer = csv.writer(output)
        writer.writerow(("kind", "id", "field", "value"))
        for kind in KINDS:
            for record in self.records(kind):
                for field, value in _export_record(kind, record).items():
                    if value is None:
                        cell = ""
                    elif isinstance(value, bool):
                        cell = "true" if value else "false"
                    else:
                        cell = str(value)
                    writer.writerow(
                        [_escape(cell) for cell in (kind, record.id, field, cell)]
                    )
        return output.getvalue()

    def import_json(self, data: str) -> None:
        records = json.loads(data)
        if set(records) != set(KINDS):
            raise ValueError("invalid export")
        with self.db.transaction(immediate=True):
            for kind in KINDS:
                for record in records[kind]:
                    self.put(kind, _restore_record(kind, record))

    def import_csv(self, data: str) -> None:
        reader = csv.reader(io.StringIO(data, newline=""))
        if next(reader, None) != ["kind", "id", "field", "value"]:
            raise ValueError("invalid export")
        records: dict[tuple[str, str], dict[str, object]] = {}
        for row in reader:
            if len(row) != 4:
                raise ValueError("invalid export row")
            kind, identifier, field, value = map(_unescape, row)
            if kind not in EXPORT_FIELDS or field not in EXPORT_FIELDS[kind]:
                raise ValueError("invalid export field")
            record = records.setdefault((kind, identifier), {})
            if field in record:
                raise ValueError("duplicate export field")
            if (
                field
                in (
                    "stage_changed_at",
                    "valid_until",
                    "completed_at",
                    "deliverable_due",
                    "flight_date",
                )
                and not value
            ):
                record[field] = None
            elif field == "completed":
                if value not in ("true", "false"):
                    raise ValueError("invalid completed")
                record[field] = value == "true"
            else:
                record[field] = value
        with self.db.transaction(immediate=True):
            for (kind, identifier), record in records.items():
                if record.get("id") != identifier:
                    raise ValueError("record id mismatch")
                self.put(kind, _restore_record(kind, record))

    def backup(self, directory: Path, name: str, *, overwrite: bool = False) -> Path:
        """Write a complete, owner-only JSON or CSV backup."""
        versions = self.db.query("SELECT version FROM deal_schema")
        if len(versions) != 1 or versions[0][0] != VERSION:
            raise ValueError("unsupported deal schema version")
        records = {kind: [asdict(r) for r in self.records(kind)] for kind in KINDS}
        if name.endswith(".json"):
            data = json.dumps({"version": VERSION, "records": records}, default=str)
        elif name.endswith(".csv"):
            output = io.StringIO(newline="")
            writer = csv.writer(output)
            writer.writerow(("kind", "id", "field", "value"))
            writer.writerow(("schema", "", "version", str(VERSION)))
            for kind in KINDS:
                for record in records[kind]:
                    for field, value in record.items():
                        cell = (
                            ""
                            if value is None
                            else str(value).lower()
                            if isinstance(value, bool)
                            else str(value)
                        )
                        writer.writerow(
                            [_escape(str(v)) for v in (kind, record["id"], field, cell)]
                        )
            data = output.getvalue()
        else:
            raise ValueError("backup must be JSON or CSV")
        return write_private(
            directory,
            name,
            data.encode("utf-8"),
            overwrite=overwrite,
            pattern=re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}\.(?:json|csv)"),
        )

    def restore(self, path: Path) -> None:
        """Restore a complete backup into an empty store atomically."""
        data = _read(path, 16 * 1024 * 1024).decode("utf-8")
        if path.suffix == ".json":
            payload = json.loads(data)
        elif path.suffix == ".csv":
            reader = csv.reader(io.StringIO(data, newline=""))
            if next(reader, None) != ["kind", "id", "field", "value"]:
                raise ValueError("invalid backup")
            version_row = next(reader, None)
            if (
                version_row is None
                or version_row[:3] != ["schema", "", "version"]
                or len(version_row) != 4
            ):
                raise ValueError("invalid backup version")
            grouped: dict[tuple[str, str], dict[str, Any]] = {}
            for row in reader:
                if len(row) != 4:
                    raise ValueError("invalid backup row")
                kind, identifier, field, value = map(_unescape, row)
                if kind not in _TYPES:
                    raise ValueError("invalid backup kind")
                record = grouped.setdefault((kind, identifier), {})
                if field in record:
                    raise ValueError("duplicate backup field")
                if (
                    field
                    in (
                        "stage_changed_at",
                        "valid_until",
                        "completed_at",
                        "deliverable_due",
                        "flight_date",
                    )
                    and not value
                ):
                    record[field] = None
                elif field == "completed":
                    if value not in ("true", "false"):
                        raise ValueError("invalid completed")
                    record[field] = value == "true"
                else:
                    record[field] = value
            payload = {
                "version": int(version_row[3]),
                "records": {kind: [] for kind in KINDS},
            }
            for (kind, identifier), record in grouped.items():
                if record.get("id") != identifier:
                    raise ValueError("record id mismatch")
                payload["records"][kind].append(record)
        else:
            raise ValueError("backup must be JSON or CSV")
        if (
            not isinstance(payload, dict)
            or set(payload) != {"version", "records"}
            or type(payload["version"]) is not int
            or payload["version"] != VERSION
        ):
            raise ValueError("unsupported backup version")
        records = payload["records"]
        if not isinstance(records, dict) or set(records) != set(KINDS):
            raise ValueError("invalid backup records")
        with self.db.transaction(immediate=True):
            if self.db.query("SELECT 1 FROM deal_records LIMIT 1"):
                raise ValueError("restore requires an empty store")
            for kind in KINDS:
                if not isinstance(records[kind], list):
                    raise ValueError("invalid backup records")
                seen: set[str] = set()
                for record in records[kind]:
                    if not isinstance(record, dict) or set(record) != {
                        f.name for f in fields(_TYPES[kind])
                    }:
                        raise ValueError("invalid backup fields")
                    restored = _TYPES[kind](**record)
                    if restored.id in seen:
                        raise ValueError("duplicate backup record")
                    seen.add(restored.id)
                    self.put(kind, restored)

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
        today = utc_day(self.clock())
        with self.db.transaction(immediate=True):
            leads = {r.id: r for r in self.records("lead") if isinstance(r, Lead)}
            existing = {r.id for r in self.records("reminder")}
            for quote in self.records("quote"):
                if not isinstance(quote, QuoteRef):
                    raise ValueError("invalid quote")
                lead = leads[quote.lead_id]
                expiry = quote.valid_until or quote.sent + timedelta(days=30)
                if (
                    lead.stage in (Stage.QUOTED, Stage.NEGOTIATING)
                    and today >= expiry
                    and (
                        lead.stage_changed_at is None or lead.stage_changed_at < expiry
                    )
                ):
                    self.put("lead", replace(lead, stage=Stage.EXPIRED))
                    continue
                if lead.stage not in (Stage.SENT, Stage.QUOTED):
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
            for deal in self.records("deal"):
                if isinstance(deal, Deal):
                    for reminder in deadlines(deal, today):
                        if reminder.id not in existing:
                            self.put("reminder", reminder)
                            existing.add(reminder.id)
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
            self.put(
                "reminder",
                replace(reminder, completed=True, completed_at=utc_day(self.clock())),
            )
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
                if lead.stage in (Stage.SENT, Stage.QUOTED) and (
                    lead.stage_changed_at is None
                    or lead.stage_changed_at < utc_day(self.clock())
                ):
                    self.put("lead", replace(lead, stage=Stage.LOST))

    def move_stage(self, lead_id: str, stage: Stage, now: date | datetime) -> None:
        """Record an owner stage move; automatic moves never change this date."""
        with self.db.transaction(immediate=True):
            lead = next(
                (
                    r
                    for r in self.records("lead")
                    if isinstance(r, Lead) and r.id == lead_id
                ),
                None,
            )
            if lead is None:
                raise ValueError("unknown lead")
            self.put(
                "lead", replace(lead, stage=Stage(stage), stage_changed_at=utc_day(now))
            )

    def due(self, now: date | datetime) -> list[str]:
        """Return at most one contact-free summary per UTC day."""
        today = utc_day(now)
        reminders = [r for r in self.records("reminder") if isinstance(r, Reminder)]
        if any(r.completed_at == today for r in reminders):
            return []
        count = sum(1 for r in reminders if not r.completed and r.date <= today)
        return [f"{count} deal reminder(s) due"] if count else []

    def mark_delivered(self, reminder_id: str, now: date | datetime) -> bool:
        """Mark a due reminder delivered, at most one delivery per UTC day."""
        today = utc_day(now)
        with self.db.transaction(immediate=True):
            reminders = [r for r in self.records("reminder") if isinstance(r, Reminder)]
            reminder = next((r for r in reminders if r.id == reminder_id), None)
            if reminder is None:
                raise ValueError("unknown reminder")
            if (
                reminder.completed
                or reminder.date > today
                or any(r.completed_at == today for r in reminders)
            ):
                return False
            self.put("reminder", replace(reminder, completed=True, completed_at=today))
            return True
