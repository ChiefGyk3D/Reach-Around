# SPDX-License-Identifier: Apache-2.0
"""Local, owner-only persistence for the sponsor pipeline."""

from __future__ import annotations

import csv
import io
import json
import re
import sqlite3
import unicodedata
from collections.abc import Callable
from dataclasses import asdict, fields, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from reach_around.config.loader import _read
from reach_around.kit.output import confine_out_dir, write_private
from reach_around.sponsor.deals import (
    FOLLOW_UP_DUE,
    Deal,
    DealError,
    Lead,
    QuoteRef,
    Reminder,
    Stage,
    conflict,
    deadlines,
    utc_day,
)
from reach_around.store.sqlite import SqliteDb

VERSION = 4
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
    # The controlled vocabulary contains no free text or contact data.
    "reminder": ("id", "lead_id", "what", "date", "completed", "completed_at"),
}


def _export_record(kind: str, record: Record) -> dict[str, object]:
    data = asdict(record)
    return {field: data[field] for field in EXPORT_FIELDS[kind]}


def _restore_record(kind: str, data: dict[str, Any]) -> Record:
    # Older hand-offs omitted what; only an absent field gets the legacy default.
    if kind == "reminder" and "what" not in data:
        data = {**data, "what": FOLLOW_UP_DUE}
    if set(data) != set(EXPORT_FIELDS[kind]):
        raise ValueError("invalid export fields")
    return _TYPES[kind](**data)


# Prefix formula characters and apostrophes; decode only those escaped prefixes.
_ESCAPE = "=+-@\t\r'＝＋－＠−"


def _needs_escape(cell: str) -> bool:
    if cell.startswith(("\t", "\r", "'")):
        return True
    return next(
        (c for c in cell if not c.isspace() and unicodedata.category(c) != "Cf"),
        "",
    ) in _ESCAPE and bool(cell.strip())


def _escape(cell: str) -> str:
    return "'" + cell if _needs_escape(cell) else cell


def _unescape(cell: str) -> str:
    return cell[1:] if cell.startswith("'") and _needs_escape(cell[1:]) else cell


class DealSchemaError(ValueError):
    """The deal store schema is unsupported."""


class SequenceExhausted(DealError):
    """The ordering counter has no remaining safe values."""


class StaleClaim(DealError):
    """The delivery claim no longer belongs to this attempt."""


class DealStore:
    """A local store of validated owner-entered records."""

    def __init__(self, path: Path, *, clock: Callable[[], date] = date.today) -> None:
        confine_out_dir(path.parent, ())
        self.path = path
        self.clock = clock
        self.db = SqliteDb(path)
        try:
            with self.db.transaction(immediate=True):
                self.db.execute(
                    "CREATE TABLE IF NOT EXISTS deal_schema (version INTEGER NOT NULL)"
                )
                rows = self.db.query("SELECT version FROM deal_schema")
                if rows and (len(rows) != 1 or rows[0][0] not in (1, 2, 3, VERSION)):
                    raise DealSchemaError(
                        "newer"
                        if len(rows) == 1
                        and isinstance(rows[0][0], int)
                        and rows[0][0] > VERSION
                        else "unsupported"
                    )
                if not rows:
                    self.db.execute("INSERT INTO deal_schema VALUES (?)", (VERSION,))
                if rows and not self.db.query(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' "
                    "AND name = 'deal_records'"
                ):
                    raise sqlite3.DatabaseError("missing deal records")
                self.db.execute(
                    "CREATE TABLE IF NOT EXISTS deal_records (kind TEXT NOT NULL, "
                    "id TEXT NOT NULL, data TEXT NOT NULL, PRIMARY KEY (kind, id))"
                )
                self.db.execute(
                    "CREATE TABLE IF NOT EXISTS deal_sequence "
                    "(id INTEGER PRIMARY KEY CHECK (id = 1), value INTEGER NOT NULL)"
                )
                self.db.execute("INSERT OR IGNORE INTO deal_sequence VALUES (1, 0)")
                self.db.execute(
                    "CREATE TABLE IF NOT EXISTS deliveries (day TEXT PRIMARY KEY, "
                    "state TEXT NOT NULL CHECK (state IN ('claimed', 'delivered')), "
                    "claimed_at TEXT NOT NULL)"
                )
                if rows and rows[0][0] == 1:
                    # Historical same-day ordering is unknowable: preserve owner moves.
                    for reminder in self.records("reminder"):
                        if (
                            isinstance(reminder, Reminder)
                            and reminder.completed
                            and reminder.id.startswith("followup_")
                        ):
                            self.put(
                                "reminder",
                                replace(reminder, followup_seq=self._next_seq()),
                            )
                    for lead in self.records("lead"):
                        if isinstance(lead, Lead) and lead.stage_changed_at is not None:
                            self.put("lead", replace(lead, stage_seq=self._next_seq()))
                if rows and rows[0][0] in (1, 2, 3):
                    # Older schemas did not record quote order. Preserve one
                    # deterministic active quote per lead during migration.
                    quotes = [
                        q for q in self.records("quote") if isinstance(q, QuoteRef)
                    ]
                    latest: dict[str, QuoteRef] = {}
                    for quote in quotes:
                        previous = latest.get(quote.lead_id)
                        if previous is None or (quote.sent, quote.id) > (
                            previous.sent,
                            previous.id,
                        ):
                            latest[quote.lead_id] = quote
                    for quote in quotes:
                        if latest[quote.lead_id].id != quote.id:
                            self.put("quote", replace(quote, superseded=True))
                    self.db.execute("UPDATE deal_schema SET version = ?", (VERSION,))
        except BaseException:
            self.db.close()
            raise

    def __enter__(self) -> DealStore:
        return self

    def __exit__(self, *args: object) -> None:
        self.db.close()

    def _check_sequence(self) -> int:
        value = self.db.query("SELECT value FROM deal_sequence WHERE id = 1")[0][0]
        if not isinstance(value, int) or value >= 2**63 - 1:
            raise SequenceExhausted("sequence counter is exhausted")
        return value

    def _next_seq(self) -> int:
        value = self._check_sequence()
        self.db.execute("UPDATE deal_sequence SET value = value + 1 WHERE id = 1")
        return value + 1

    def put(self, kind: str, record: Record) -> None:
        if kind not in _TYPES or not isinstance(record, _TYPES[kind]):
            raise ValueError("invalid record")
        if kind == "quote" and isinstance(record, QuoteRef) and not record.superseded:
            self._check_sequence()
            for previous in self.records("quote"):
                if (
                    isinstance(previous, QuoteRef)
                    and previous.id != record.id
                    and previous.lead_id == record.lead_id
                    and not previous.superseded
                ):
                    self.put("quote", replace(previous, superseded=True))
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
        deliveries = [
            dict(zip(("day", "state", "claimed_at"), row, strict=True))
            for row in self.db.query(
                "SELECT day, state, claimed_at FROM deliveries ORDER BY day"
            )
        ]
        if name.endswith(".json"):
            data = json.dumps(
                {
                    "version": VERSION,
                    "sequence": self.db.query("SELECT value FROM deal_sequence")[0][0],
                    "records": records,
                    "deliveries": deliveries,
                },
                default=str,
            )
        elif name.endswith(".csv"):
            output = io.StringIO(newline="")
            writer = csv.writer(output)
            writer.writerow(("kind", "id", "field", "value"))
            writer.writerow(("schema", "", "version", str(VERSION)))
            writer.writerow(
                (
                    "schema",
                    "",
                    "sequence",
                    str(self.db.query("SELECT value FROM deal_sequence")[0][0]),
                )
            )
            for delivery in deliveries:
                for field, value in delivery.items():
                    writer.writerow(("delivery", delivery["day"], field, value))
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
            sequence_row = next(reader, None)
            if (
                sequence_row is None
                or len(sequence_row) != 4
                or sequence_row[:3] != ["schema", "", "sequence"]
            ):
                raise ValueError("invalid backup sequence")
            grouped: dict[tuple[str, str], dict[str, Any]] = {}
            for row in reader:
                if len(row) != 4:
                    raise ValueError("invalid backup row")
                kind, identifier, field, value = map(_unescape, row)
                if kind not in _TYPES and kind != "delivery":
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
                elif field in ("completed", "superseded"):
                    if value not in ("true", "false"):
                        raise ValueError("invalid completed")
                    record[field] = value == "true"
                elif field in ("stage_seq", "followup_seq", "expiry_seq"):
                    try:
                        record[field] = int(value)
                    except ValueError:
                        raise DealSchemaError("sequence") from None
                else:
                    record[field] = value
            try:
                sequence_value = int(sequence_row[3])
            except ValueError:
                raise DealSchemaError("sequence") from None
            payload = {
                "version": int(version_row[3]),
                "sequence": sequence_value,
                "records": {kind: [] for kind in KINDS},
                "deliveries": [],
            }
            for (kind, identifier), record in grouped.items():
                if kind == "delivery":
                    if record.get("day") != identifier:
                        raise ValueError("delivery day mismatch")
                    payload["deliveries"].append(record)
                else:
                    if record.get("id") != identifier:
                        raise ValueError("record id mismatch")
                    payload["records"][kind].append(record)
        else:
            raise ValueError("backup must be JSON or CSV")
        if (
            not isinstance(payload, dict)
            or set(payload) != {"version", "records", "sequence", "deliveries"}
            or type(payload["version"]) is not int
            or payload["version"] != VERSION
        ):
            raise ValueError("unsupported backup version")
        if (
            type(payload["sequence"]) is not int
            or not 0 <= payload["sequence"] <= 2**63 - 1
        ):
            raise DealSchemaError("sequence")
        records = payload["records"]
        if not isinstance(records, dict) or set(records) != set(KINDS):
            raise ValueError("invalid backup records")
        if not isinstance(records["lead"], list):
            raise ValueError("invalid backup records")
        lead_ids = {r.get("id") for r in records["lead"] if isinstance(r, dict)}
        active: set[object] = set()
        for kind in ("quote", "deal", "reminder"):
            if not isinstance(records[kind], list):
                raise ValueError("invalid backup records")
            for record in records[kind]:
                if isinstance(record, dict) and record.get("lead_id") not in lead_ids:
                    raise DealSchemaError("orphan")
                if (
                    kind == "quote"
                    and isinstance(record, dict)
                    and record.get("superseded") is False
                ):
                    lead_id = record.get("lead_id")
                    if lead_id in active:
                        raise DealSchemaError("active quotes")
                    active.add(lead_id)
        ordering: set[int] = set()
        for kind, field in (
            ("lead", "stage_seq"),
            ("reminder", "followup_seq"),
            ("quote", "expiry_seq"),
        ):
            for record in records[kind]:
                if not isinstance(record, dict) or field not in record:
                    raise ValueError("invalid backup fields")
                sequence = record[field]
                if type(sequence) is not int or not 0 <= sequence <= 2**63 - 1:
                    raise DealSchemaError("sequence")
                if sequence > payload["sequence"]:
                    raise DealSchemaError("sequence")
                if sequence and sequence in ordering:
                    raise DealSchemaError("colliding sequences")
                if sequence:
                    ordering.add(sequence)
        with self.db.transaction(immediate=True):
            if self.db.query("SELECT 1 FROM deal_records LIMIT 1") or self.db.query(
                "SELECT 1 FROM deliveries LIMIT 1"
            ):
                raise ValueError("restore requires an empty store")
            # Restore records before installing their saved counter.
            self.db.execute("UPDATE deal_sequence SET value = 0 WHERE id = 1")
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
            deliveries = payload["deliveries"]
            if not isinstance(deliveries, list):
                raise ValueError("invalid backup deliveries")
            seen_days: set[str] = set()
            for delivery in deliveries:
                if (
                    not isinstance(delivery, dict)
                    or set(delivery) != {"day", "state", "claimed_at"}
                    or not all(isinstance(delivery[k], str) for k in delivery)
                    or delivery["state"] not in ("claimed", "delivered")
                    or delivery["day"] in seen_days
                ):
                    raise DealSchemaError("delivery")
                try:
                    day = date.fromisoformat(delivery["day"])
                    match = re.fullmatch(
                        r"(?P<instant>\d{4}-\d{2}-\d{2}"
                        r"(?:[T ]\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?"
                        r"(?:Z|[+-]\d{2}:\d{2})?)?)"
                        r"(?::[0-9a-f]{8,32})?",
                        delivery["claimed_at"],
                        flags=re.ASCII,
                    )
                    if day.isoformat() != delivery["day"] or match is None:
                        raise ValueError
                    datetime.fromisoformat(match.group("instant"))
                except ValueError as exc:
                    raise DealSchemaError("delivery") from exc
                seen_days.add(delivery["day"])
                self.db.execute(
                    "INSERT INTO deliveries VALUES (?, ?, ?)",
                    (delivery["day"], delivery["state"], delivery["claimed_at"]),
                )
            self.db.execute(
                "UPDATE deal_sequence SET value = ?", (payload["sequence"],)
            )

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

    def _stamp_expiries(self, today: date) -> None:
        for quote in self.records("quote"):
            if (
                isinstance(quote, QuoteRef)
                and not quote.superseded
                and not quote.expiry_seq
                and today > (quote.valid_until or quote.sent + timedelta(days=30))
            ):
                self.put("quote", replace(quote, expiry_seq=self._next_seq()))

    def apply_automatic_transitions(self, now: date | datetime) -> None:
        """Apply due transitions without overwriting a later owner move."""
        today = utc_day(now)
        with self.db.transaction(immediate=True):
            self._stamp_expiries(today)
            leads = {r.id: r for r in self.records("lead") if isinstance(r, Lead)}
            for quote in self.records("quote"):
                if not isinstance(quote, QuoteRef):
                    continue
                lead = leads.get(quote.lead_id)
                if lead is None:
                    print("corrupt reference skipped")
                    continue
                if quote.superseded:
                    continue
                if (
                    lead.stage in (Stage.QUOTED, Stage.NEGOTIATING)
                    and quote.expiry_seq
                    and lead.stage_seq < quote.expiry_seq
                ):
                    lead = replace(lead, stage=Stage.EXPIRED)
                    self.put("lead", lead)
                    leads[lead.id] = lead
            reminders = [r for r in self.records("reminder") if isinstance(r, Reminder)]
            for lead in leads.values():
                completed = [
                    r.followup_seq
                    for r in reminders
                    if r.lead_id == lead.id
                    and r.id.startswith("followup_")
                    and r.completed
                    and r.followup_seq
                ]
                if (
                    len(completed) >= 2
                    and lead.stage in (Stage.SENT, Stage.QUOTED)
                    and lead.stage_seq < max(completed)
                ):
                    self.put("lead", replace(lead, stage=Stage.LOST))

    def refresh(self) -> list[Reminder]:
        """Create due reminders and apply automatic transitions."""
        today = utc_day(self.clock())
        self.apply_automatic_transitions(today)
        with self.db.transaction(immediate=True):
            leads = {r.id: r for r in self.records("lead") if isinstance(r, Lead)}
            existing = {r.id for r in self.records("reminder")}
            for quote in self.records("quote"):
                if not isinstance(quote, QuoteRef):
                    raise ValueError("invalid quote")
                lead = leads.get(quote.lead_id)
                if lead is None:
                    print("corrupt reference skipped")
                    continue
                if quote.superseded:
                    continue
                if lead.stage not in (Stage.SENT, Stage.QUOTED):
                    continue
                for days in (3, 10):
                    identifier = f"followup_{lead.id}_{days}"
                    deadline = quote.sent + timedelta(days=days)
                    if deadline <= today and identifier not in existing:
                        self.put(
                            "reminder",
                            Reminder(lead.id, FOLLOW_UP_DUE, deadline, identifier),
                        )
                        existing.add(identifier)
            for deal in self.records("deal"):
                if isinstance(deal, Deal):
                    if deal.lead_id not in leads:
                        print("corrupt reference skipped")
                        continue
                    for reminder in deadlines(deal, today):
                        if reminder.id not in existing:
                            self.put("reminder", reminder)
                            existing.add(reminder.id)
        return [
            r
            for r in self.records("reminder")
            if isinstance(r, Reminder) and not r.completed and r.lead_id in leads
        ]

    def complete_followup(self, reminder_id: str) -> None:
        with self.db.transaction(immediate=True):
            reminder = next(
                r
                for r in self.records("reminder")
                if isinstance(r, Reminder) and r.id == reminder_id
            )
            if not reminder_id.startswith("followup_"):
                raise ValueError("not a follow-up")
            if not reminder.completed:
                self.put(
                    "reminder",
                    replace(
                        reminder,
                        completed=True,
                        completed_at=utc_day(self.clock()),
                        followup_seq=self._next_seq(),
                    ),
                )
        self.apply_automatic_transitions(self.clock())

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
            self._stamp_expiries(utc_day(now))
            self.put(
                "lead",
                replace(
                    lead,
                    stage=Stage(stage),
                    stage_changed_at=utc_day(now),
                    stage_seq=self._next_seq(),
                ),
            )

    def claim_delivery(
        self, day: date, now: date | datetime, *, claim_id: str = ""
    ) -> bool:
        with self.db.transaction(immediate=True):
            self._check_sequence()
            if self.db.query("SELECT 1 FROM deliveries WHERE day = ?", (str(day),)):
                return False
            self.db.execute(
                "INSERT INTO deliveries VALUES (?, ?, ?)",
                (str(day), "claimed", now.isoformat() + claim_id),
            )
            return True

    def release_claim(self, day: date, *, force: bool = False) -> None:
        with self.db.transaction(immediate=True):
            if force is not True:
                raise DealSchemaError("force is required to release a claim")
            self.db.execute(
                "DELETE FROM deliveries WHERE day = ? AND state = ?",
                (str(day), "claimed"),
            )

    def _release_after_definite_failure(self, day: date, claimed_at: str) -> None:
        with self.db.transaction(immediate=True):
            self.db.execute(
                "DELETE FROM deliveries WHERE day = ? AND state = ? AND claimed_at = ?",
                (str(day), "claimed", claimed_at),
            )

    def assert_claim(self, day: date, claimed_at: str) -> None:
        with self.db.transaction(immediate=True):
            rows = self.db.query(
                "SELECT 1 FROM deliveries WHERE day = ? AND state = ? "
                "AND claimed_at = ?",
                (str(day), "claimed", claimed_at),
            )
            if not rows:
                raise StaleClaim("delivery claim changed; outcome unknown")

    def finish_delivery(self, day: date, claimed_at: str) -> None:
        with self.db.transaction(immediate=True):
            count = self.db.execute(
                "UPDATE deliveries SET state = ? WHERE day = ? AND state = ? "
                "AND claimed_at = ?",
                ("delivered", str(day), "claimed", claimed_at),
            )
            if count != 1:
                raise StaleClaim("delivery claim changed; outcome unknown")

    def due(self, now: date | datetime) -> list[str]:
        """Return at most one contact-free summary per UTC day."""
        today = utc_day(now)
        stuck = self.db.query(
            "SELECT day FROM deliveries WHERE state = ? AND day <= ? ORDER BY day",
            ("claimed", str(today)),
        )
        notices = [
            f"Stuck delivery claim for {row[0]}; review and release explicitly"
            for row in stuck
        ]
        leads = {r.id for r in self.records("lead")}
        reminders = []
        for record in self.records("reminder"):
            if isinstance(record, Reminder):
                if record.lead_id not in leads:
                    notices.append("corrupt reference skipped")
                else:
                    reminders.append(record)
        if self.db.query("SELECT 1 FROM deliveries WHERE day = ?", (str(today),)):
            return notices
        count = sum(1 for r in reminders if not r.completed and r.date <= today)
        return notices + ([f"{count} deal reminder(s) due"] if count else [])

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
                or bool(
                    self.db.query(
                        "SELECT 1 FROM deliveries WHERE day = ?", (str(today),)
                    )
                )
            ):
                return False
            self.put("reminder", replace(reminder, completed=True, completed_at=today))
            return True
