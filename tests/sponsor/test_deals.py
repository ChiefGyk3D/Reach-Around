# SPDX-License-Identifier: Apache-2.0
"""Owner-side deal deadlines and exclusivity."""

from datetime import UTC, date
from pathlib import Path
from typing import cast

import pytest

from reach_around.sponsor.deals import (
    Deal,
    Lead,
    QuoteRef,
    Reminder,
    Stage,
    conflict,
    due,
)


def test_follow_up_due_at_three_and_ten_days() -> None:
    lead = Lead("1", "Brand", "software", Stage.QUOTED, date(2026, 1, 1))
    assert not due(lead, date(2026, 1, 3))
    assert [r.what for r in due(lead, date(2026, 1, 4))] == ["follow-up due"]
    assert [r.what for r in due(lead, date(2026, 1, 11))] == [
        "follow-up due",
        "follow-up due",
    ]


def test_exclusivity_overlapping_windows() -> None:
    deal = Deal("1", "software", date(2026, 1, 1), date(2026, 1, 31))
    assert conflict(deal, "software", date(2026, 1, 31), date(2026, 2, 1))
    assert not conflict(deal, "hardware", date(2026, 1, 1), date(2026, 2, 1))
    assert not conflict(deal, "software", date(2026, 2, 1), date(2026, 2, 2))


def test_store_round_trip_and_deadlines(tmp_path: Path) -> None:
    from reach_around.sponsor.deals_store import DealStore

    with DealStore(tmp_path / "one.db", clock=lambda: date(2026, 1, 4)) as store:
        store.put(
            "lead", Lead("lead", "=lead", "software", Stage.QUOTED, date(2026, 1, 1))
        )
        store.put("quote", QuoteRef("q", "lead", date(2026, 1, 1)))
        assert len(store.refresh()) == 1
        store.clock = lambda: date(2026, 1, 11)
        assert len(store.refresh()) == 2
        for reminder in store.records("reminder"):
            store.complete_followup(reminder.id)
        assert cast(Lead, store.records("lead")[0]).stage == "lost"
        csv_data = store.export_csv()
        import csv
        import io

        assert ["lead", "lead", "brand", "'=lead"] in list(
            csv.reader(io.StringIO(csv_data))
        )
        with DealStore(tmp_path / "two.db") as restored:
            restored.import_csv(csv_data)
            assert restored.export_json() == store.export_json()
        with DealStore(tmp_path / "three.db") as restored:
            restored.import_json(store.export_json())
            assert restored.export_json() == store.export_json()


def test_store_expiry_and_permissions(tmp_path: Path) -> None:
    from reach_around.sponsor.deals_store import DealStore

    path = tmp_path / "store.db"
    with DealStore(path, clock=lambda: date(2026, 2, 1)) as store:
        store.put(
            "lead", Lead("l", "Brand", "software", Stage.QUOTED, date(2026, 1, 1))
        )
        store.put("quote", QuoteRef("q", "l", date(2026, 1, 1)))
        store.refresh()
        assert cast(Lead, store.records("lead")[0]).stage == "expired"
    assert path.stat().st_mode & 0o777 == 0o600
    (tmp_path / "link").symlink_to(path)
    with pytest.raises(OSError):
        DealStore(tmp_path / "link")


@pytest.mark.parametrize("version, label", [(0, "unsupported"), (5, "newer")])
def test_store_refuses_unsupported_schema_versions(
    tmp_path: Path, version: int, label: str
) -> None:
    from reach_around.sponsor.deals_store import DealStore

    path = tmp_path / "version.db"
    with DealStore(path) as store:
        store.db.execute("UPDATE deal_schema SET version = ?", (version,))
    with pytest.raises(ValueError, match=label):
        DealStore(path)


def test_store_exclusivity_includes_touching_boundaries(tmp_path: Path) -> None:
    from reach_around.sponsor.deals_store import DealStore

    with DealStore(tmp_path / "conflicts.db") as store:
        store.put(
            "lead", Lead("l", "Brand", "software", Stage.ACCEPTED, date(2026, 1, 1))
        )
        store.put(
            "deal",
            Deal("l", "software", date(2026, 1, 1), date(2026, 1, 31), "d"),
        )
        assert store.warnings("software", date(2026, 1, 31), date(2026, 2, 1))
        assert not store.warnings("hardware", date(2026, 1, 31), date(2026, 2, 1))
        assert not store.warnings("software", date(2026, 2, 1), date(2026, 2, 2))


@pytest.mark.parametrize(
    "record",
    [
        Lead("l", "Brand", "software", Stage.NEW, date(2026, 1, 1)),
        QuoteRef("q", "l", date(2026, 1, 1)),
        Deal("l", "software", date(2026, 1, 1), date(2026, 1, 2)),
        Reminder("l", "follow-up due", date(2026, 1, 1)),
    ],
)
def test_records_are_frozen(record: object) -> None:
    from dataclasses import FrozenInstanceError

    with pytest.raises(FrozenInstanceError):
        record.id = "changed"  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    "brand",
    [
        "=cmd|' /C calc'!A0",
        "+SUM(1)",
        "-2+3",
        "@x",
        "＝formula",
        "＋formula",
        "－formula",
        "＠formula",
        "−formula",
        " =formula",
        "'legitimate",
    ],
)
def test_csv_escapes_formula_cells_and_round_trips(tmp_path: Path, brand: str) -> None:
    import csv
    import io

    from reach_around.sponsor.deals_store import DealStore

    with DealStore(tmp_path / "source.db") as store:
        store.put("lead", Lead("l", brand, "software", Stage.NEW, date(2026, 1, 1)))
        exported = store.export_csv()
        rows = list(csv.DictReader(io.StringIO(exported, newline="")))
        cell = next(row["value"] for row in rows if row["field"] == "brand")
        assert cell == "'" + brand
        assert cell.startswith("'")
        with DealStore(tmp_path / "restored.db") as restored:
            restored.import_csv(exported)
            assert restored.records("lead") == store.records("lead")
            assert restored.export_csv() == exported


def test_export_omits_private_fields_and_round_trips(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from reach_around.sponsor.deals_store import DealStore

    monkeypatch.setenv("TEST_PRIVATE_EXPORT_ENV_NAME", "private-env-value")
    with DealStore(tmp_path / "source.db") as store:
        store.put(
            "lead",
            Lead(
                "l",
                "Brand",
                "software",
                Stage.NEW,
                date(2026, 1, 1),
                notes="TEST_PRIVATE_EXPORT_ENV_NAME private-env-value",
            ),
        )
        store.put("quote", QuoteRef("q", "l", date(2026, 1, 1)))
        store.put("deal", Deal("l", "software", date(2026, 1, 1), date(2026, 1, 2)))
        for output in (store.export_json(), store.export_csv()):
            assert "TEST_PRIVATE_EXPORT_ENV_NAME" not in output
            assert "private-env-value" not in output
            assert "notes" not in output
        with DealStore(tmp_path / "json.db") as restored:
            restored.import_json(store.export_json())
            assert restored.export_json() == store.export_json()
        with DealStore(tmp_path / "csv.db") as restored:
            restored.import_csv(store.export_csv())
            assert restored.export_csv() == store.export_csv()
            assert restored.export_json() == store.export_json()


@pytest.mark.parametrize("extension", ["json", "csv"])
def test_full_backup_round_trip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extension: str
) -> None:
    from reach_around.sponsor.deals_store import KINDS, DealStore

    monkeypatch.setenv("BACKUP_TEST_ENV_NAME_729", "BACKUP_TEST_ENV_VALUE_729")
    with DealStore(tmp_path / "source.db") as store:
        for index, brand in enumerate(
            (
                "'brand",
                "=brand",
                "+brand",
                "-brand",
                "@brand",
                "＝brand",
                "＋brand",
                "−brand",
                " =brand",
                'quote"',
                "comma,",
                "x" * 200,
                "日本語",
            )
        ):
            store.put(
                "lead",
                Lead(
                    str(index),
                    brand,
                    "software",
                    Stage.QUOTED,
                    date(2026, 1, 1),
                    date(2026, 1, 2),
                    "private note",
                    "Contact Name",
                    "contact@example.test",
                ),
            )
        store.put("quote", QuoteRef("old", "0", date(2025, 12, 1), superseded=True))
        store.put("quote", QuoteRef("q", "0", date(2026, 1, 1), date(2026, 2, 1)))
        store.put(
            "deal", Deal("0", "software", date(2026, 1, 1), date(2026, 2, 1), "d")
        )
        store.put(
            "reminder",
            Reminder(
                "0", "follow-up due", date(2026, 1, 3), "r", True, date(2026, 1, 4)
            ),
        )
        for output in (store.export_json(), store.export_csv()):
            for private in (
                "private note",
                "Contact Name",
                "contact@example.test",
                "contact_name",
                "contact_email",
            ):
                assert private not in output
        store.move_stage("0", Stage.QUOTED, date(2026, 1, 4))
        store.put(
            "reminder", Reminder("0", "follow-up due", date(2026, 1, 4), "followup_0_3")
        )
        store.complete_followup("followup_0_3")
        assert store.claim_delivery(date(2026, 1, 1), date(2026, 1, 1))
        path = store.backup(tmp_path, f"backup.{extension}")
        assert path.stat().st_mode & 0o777 == 0o600
        data = path.read_text()
        assert "BACKUP_TEST_ENV_NAME_729" not in data
        assert "BACKUP_TEST_ENV_VALUE_729" not in data
        with pytest.raises(ValueError):
            store.backup(tmp_path, f"backup.{extension}")
        with DealStore(tmp_path / "restored.db") as restored:
            restored.restore(path)
            assert restored.db.query("SELECT * FROM deliveries") == store.db.query(
                "SELECT * FROM deliveries"
            )
            assert all(restored.records(kind) == store.records(kind) for kind in KINDS)
            assert restored.db.query(
                "SELECT value FROM deal_sequence"
            ) == store.db.query("SELECT value FROM deal_sequence")
            with pytest.raises(ValueError, match="empty"):
                restored.restore(path)
        store.backup(tmp_path, f"backup.{extension}", overwrite=True)
        path.unlink()
        path.symlink_to(tmp_path / "source.db")
        with pytest.raises(ValueError):
            store.backup(tmp_path, f"backup.{extension}", overwrite=True)


@pytest.mark.parametrize("extension", ["json", "csv"])
def test_backup_rejects_newer_schema(tmp_path: Path, extension: str) -> None:
    import json

    from reach_around.sponsor.deals_store import VERSION, DealStore

    with DealStore(tmp_path / "source.db") as source:
        path = source.backup(tmp_path, f"newer.{extension}")
        data = path.read_text()
        if extension == "json":
            payload = json.loads(data)
            payload["version"] = VERSION + 1
            data = json.dumps(payload)
        else:
            data = data.replace(
                f"schema,,version,{VERSION}", f"schema,,version,{VERSION + 1}"
            )
        path.write_text(data)
        with DealStore(tmp_path / "target.db") as target:
            with pytest.raises(ValueError, match="version"):
                target.restore(path)
        source.db.execute("UPDATE deal_schema SET version = ?", (VERSION + 1,))
        with pytest.raises(ValueError, match="version"):
            source.backup(tmp_path, f"other.{extension}")


def test_lifecycle_owner_moves_and_deal_deadlines(tmp_path: Path) -> None:
    from datetime import datetime

    from reach_around.sponsor.deals_store import DealStore

    today = date(2026, 1, 1)
    with DealStore(tmp_path / "lifecycle.db", clock=lambda: today) as store:
        store.put(
            "lead",
            Lead(
                "l",
                "Brand",
                "software",
                Stage.SENT,
                today,
                contact_email="private@example.test",
            ),
        )
        store.put("quote", QuoteRef("q", "l", today))
        store.put(
            "deal",
            Deal(
                "l",
                "software",
                today,
                date(2026, 2, 1),
                "d",
                date(2026, 1, 20),
                date(2026, 1, 20),
            ),
        )
        today = date(2026, 1, 4)
        assert len(store.refresh()) == 1
        assert len(store.refresh()) == 1
        today = date(2026, 1, 11)
        assert len(store.refresh()) == 2
        store.move_stage("l", Stage.REPLIED, today)
        store.complete_followup("followup_l_3")
        store.complete_followup("followup_l_10")
        assert cast(Lead, store.records("lead")[0]).stage == Stage.REPLIED
        today = date(2026, 1, 13)
        assert len(store.refresh()) == 2
        summary = store.due(datetime(2026, 1, 13, tzinfo=UTC))
        assert len(summary) == 1 and "due" in summary[0]
        assert "send" not in summary[0] and "private@example.test" not in summary[0]
        assert store.mark_delivered("deliverable_d_7", today)
        assert store.mark_delivered("flight_d_7", today)
        assert store.due(today) == []
        today = date(2026, 1, 19)
        store.refresh()
        assert (
            len(
                [
                    r
                    for r in store.records("reminder")
                    if r.id.startswith(("deliverable_", "flight_"))
                ]
            )
            == 4
        )
        store.move_stage("l", Stage.QUOTED, today)
        today = date(2026, 2, 1)
        store.refresh()
        assert cast(Lead, store.records("lead")[0]).stage == Stage.EXPIRED
        store.move_stage("l", Stage.ACCEPTED, today)
        store.refresh()
        assert cast(Lead, store.records("lead")[0]).stage == Stage.ACCEPTED


@pytest.mark.parametrize(
    "stage",
    [
        Stage.NEW,
        Stage.DRAFTED,
        Stage.SENT,
        Stage.REPLIED,
        Stage.ACCEPTED,
        Stage.DECLINED,
        Stage.LOST,
        Stage.EXPIRED,
    ],
)
def test_other_stages_do_not_expire(tmp_path: Path, stage: Stage) -> None:
    from reach_around.sponsor.deals_store import DealStore

    with DealStore(tmp_path / "stages.db", clock=lambda: date(2026, 2, 1)) as store:
        store.put("lead", Lead("l", "Brand", "software", stage, date(2026, 1, 1)))
        store.put("quote", QuoteRef("q", "l", date(2026, 1, 1)))
        store.refresh()
        assert cast(Lead, store.records("lead")[0]).stage == stage


@pytest.mark.parametrize("move_after", [False, True])
def test_same_day_followup_order_and_idempotence(
    tmp_path: Path, move_after: bool
) -> None:
    from reach_around.sponsor.deals_store import DealStore

    today = date(2026, 1, 11)
    with DealStore(tmp_path / "order.db", clock=lambda: today) as store:
        store.put("lead", Lead("l", "Brand", "software", Stage.SENT, date(2026, 1, 1)))
        store.put("quote", QuoteRef("q", "l", date(2026, 1, 1)))
        store.refresh()
        store.complete_followup("followup_l_3")
        if not move_after:
            store.move_stage("l", Stage.QUOTED, today)
        store.complete_followup("followup_l_10")
        if move_after:
            store.move_stage("l", Stage.QUOTED, today)
        store.apply_automatic_transitions(today)
        assert cast(Lead, store.records("lead")[0]).stage == (
            Stage.QUOTED if move_after else Stage.LOST
        )
        before = store.db.query("SELECT value FROM deal_sequence")
        records = store.records("lead")
        store.apply_automatic_transitions(today)
        assert store.records("lead") == records
        assert store.db.query("SELECT value FROM deal_sequence") == before


def test_owner_move_after_expiry_wins(tmp_path: Path) -> None:
    from reach_around.sponsor.deals_store import DealStore

    today = date(2026, 2, 2)
    with DealStore(tmp_path / "expiry.db", clock=lambda: today) as store:
        store.put(
            "lead", Lead("l", "Brand", "software", Stage.QUOTED, date(2026, 1, 1))
        )
        store.put("quote", QuoteRef("q", "l", date(2026, 1, 1)))
        store.move_stage("l", Stage.NEGOTIATING, today)
        store.apply_automatic_transitions(today)
        assert cast(Lead, store.records("lead")[0]).stage == Stage.NEGOTIATING


def test_version_one_migrates_with_owner_move_preserved(tmp_path: Path) -> None:
    import json

    from reach_around.sponsor.deals_store import VERSION, DealStore

    path = tmp_path / "old.db"
    with DealStore(path) as store:
        store.put(
            "lead",
            Lead(
                "l",
                "Brand",
                "software",
                Stage.QUOTED,
                date(2026, 1, 1),
                date(2026, 1, 11),
            ),
        )
        for suffix in ("3", "10"):
            store.put(
                "reminder",
                Reminder(
                    "l",
                    "follow-up due",
                    date(2026, 1, 11),
                    f"followup_l_{suffix}",
                    True,
                    date(2026, 1, 11),
                ),
            )
        for kind in ("lead", "reminder"):
            for row in store.db.query(
                "SELECT id, data FROM deal_records WHERE kind = ?", (kind,)
            ):
                data = json.loads(str(row[1]))
                data.pop("stage_seq" if kind == "lead" else "followup_seq")
                store.db.execute(
                    "UPDATE deal_records SET data = ? WHERE kind = ? AND id = ?",
                    (json.dumps(data), kind, row[0]),
                )
        store.db.execute("DROP TABLE deal_sequence")
        store.db.execute("UPDATE deal_schema SET version = 1")
    with DealStore(path) as store:
        assert store.db.query("SELECT version FROM deal_schema")[0][0] == VERSION
        store.apply_automatic_transitions(date(2026, 1, 11))
        assert cast(Lead, store.records("lead")[0]).stage == Stage.QUOTED


@pytest.mark.parametrize(
    "value",
    [
        "=x",
        "+x",
        "-x",
        "@x",
        "\tx",
        "\rx",
        "＝x",
        "＋x",
        "－x",
        "＠x",
        "−x",
        " =x",
        "'brand",
    ],
)
def test_csv_escape_prefix_round_trip(value: str) -> None:
    from reach_around.sponsor.deals_store import _escape, _unescape

    escaped = _escape(value)
    assert escaped.startswith("'")
    assert _unescape(escaped) == value


def test_reject_format_character() -> None:
    from reach_around.sponsor.deals import DealError

    with pytest.raises(DealError):
        Lead("lead", "\ufeff=HYPERLINK()", "software", Stage.NEW, date(2026, 1, 1))


@pytest.mark.parametrize("value", ["a" * 30, "A" * 31, "BAD-NAME", "BAD NAME"])
def test_invalid_deal_environment_name(value: str) -> None:
    from pydantic import ValidationError

    from reach_around.config.deals import DealsConfig

    with pytest.raises(ValidationError):
        DealsConfig(pushover_token_env=value)


@pytest.mark.parametrize("value", ["PUSHOVER_APP_TOKEN", "PUSHOVER_USER_KEY"])
def test_valid_deal_environment_name(value: str) -> None:
    from reach_around.config.deals import DealsConfig

    assert DealsConfig(pushover_token_env=value).pushover_token_env == value


@pytest.mark.parametrize("brand", ["\tformula", "\rformula"])
def test_brand_rejects_control_characters(brand: str) -> None:
    from reach_around.sponsor.deals import DealError

    with pytest.raises(DealError, match="invalid brand"):
        Lead("l", brand, "software", Stage.NEW, date(2026, 1, 1))


@pytest.mark.parametrize("version", [1, 2, 3])
def test_populated_store_migrates_each_supported_version(
    tmp_path: Path, version: int
) -> None:
    from reach_around.sponsor.deals_store import VERSION, DealStore

    path = tmp_path / "migration.db"
    lead = Lead("l", "Brand", "software", Stage.NEW, date(2026, 1, 1))
    quote = QuoteRef("q", "l", date(2026, 1, 1))
    with DealStore(path) as store:
        store.put("lead", lead)
        store.put("quote", quote)
        store.db.execute("UPDATE deal_schema SET version = ?", (version,))
    with DealStore(path) as store:
        assert store.db.query("SELECT version FROM deal_schema")[0][0] == VERSION
        assert store.records("lead") == [lead]
        assert store.records("quote") == [quote]


@pytest.mark.parametrize("extension", ["json", "csv"])
@pytest.mark.parametrize("state", ["claimed", "delivered"])
@pytest.mark.parametrize("suffix", ["", ":abcdef12", ":" + "a" * 32])
def test_backup_delivery_formats_round_trip(
    tmp_path: Path, extension: str, state: str, suffix: str
) -> None:
    from reach_around.sponsor.deals_store import DealStore

    row = ("2026-01-01", state, "2026-01-01T12:34:56+00:00" + suffix)
    with DealStore(tmp_path / "source.db") as source:
        source.db.execute("INSERT INTO deliveries VALUES (?, ?, ?)", row)
        backup = source.backup(tmp_path, f"delivery.{extension}")
    with DealStore(tmp_path / "target.db") as target:
        target.restore(backup)
        assert target.db.query("SELECT * FROM deliveries") == [row]


def test_previous_schema_delivery_survives_migration_and_restore(
    tmp_path: Path,
) -> None:
    import sqlite3

    from reach_around.sponsor.deals_store import VERSION, DealStore

    path = tmp_path / "old.db"
    row = ("2026-01-01", "delivered", "2026-01-01T12:34:56+00:00")
    lead = Lead("old-lead", "Brand", "software", Stage.NEW, date(2026, 1, 1))
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE deal_schema (version INTEGER NOT NULL)")
        db.execute("INSERT INTO deal_schema VALUES (?)", (VERSION - 1,))
        db.execute(
            "CREATE TABLE deal_records (kind TEXT NOT NULL, id TEXT NOT NULL, "
            "data TEXT NOT NULL, PRIMARY KEY (kind, id))"
        )
        db.execute(
            "INSERT INTO deal_records VALUES (?, ?, ?)",
            (
                "lead",
                "old-lead",
                '{"id":"old-lead","brand":"Brand","category":"software",'
                '"stage":"new","last_touched":"2026-01-01"}',
            ),
        )
        db.execute(
            "CREATE TABLE deliveries (day TEXT PRIMARY KEY, state TEXT NOT NULL, "
            "claimed_at TEXT NOT NULL)"
        )
        db.execute("INSERT INTO deliveries VALUES (?, ?, ?)", row)
    path.chmod(0o600)
    with DealStore(path) as migrated:
        assert migrated.db.query("SELECT version FROM deal_schema") == [(VERSION,)]
        assert migrated.db.query("SELECT * FROM deliveries") == [row]
        assert migrated.records("lead") == [lead]
        backup = migrated.backup(tmp_path, "migrated.json")
    with DealStore(tmp_path / "restored.db") as restored:
        restored.restore(backup)
        assert restored.db.query("SELECT * FROM deliveries") == [row]
        assert restored.records("lead") == [lead]


@pytest.mark.parametrize(
    ("value", "needs_escape"),
    [
        ("\ufeff=HYPERLINK(...) ", True),
        ("\u200b+1", True),
        ("\u2060-2", True),
        (" \ufeff@x", True),
        ("\ufeff'quoted", True),
        ("＝formula", True),
        ("＋formula", True),
        ("−formula", True),
        (" =formula", True),
        ("benign\u200btext", False),
    ],
)
def test_csv_escape_format_characters(value: str, needs_escape: bool) -> None:
    from reach_around.sponsor.deals_store import _escape, _needs_escape, _unescape

    assert _needs_escape(value) is needs_escape
    escaped = _escape(value)
    assert escaped == ("'" + value if needs_escape else value)
    assert _unescape(escaped) == value


def test_new_quote_supersedes_only_same_lead_and_controls_expiry(
    tmp_path: Path,
) -> None:
    from reach_around.sponsor.deals_store import DealStore

    with DealStore(tmp_path / "quotes.db") as store:
        for lead_id in ("one", "two"):
            store.put(
                "lead",
                Lead(lead_id, "Brand", "software", Stage.QUOTED, date(2026, 1, 1)),
            )
        old = QuoteRef("old", "one", date(2026, 1, 1), date(2026, 1, 10))
        other = QuoteRef("other", "two", date(2026, 1, 1), date(2026, 3, 1))
        new = QuoteRef("new", "one", date(2026, 1, 11), date(2026, 2, 1))
        store.put("quote", old)
        store.put("quote", other)
        store.put("quote", new)
        quotes = {q.id: cast(QuoteRef, q) for q in store.records("quote")}
        assert quotes["old"].superseded is True
        assert quotes["new"] == new
        assert quotes["other"] == other
        historical = QuoteRef("historical", "one", date(2025, 1, 1), superseded=True)
        store.put("quote", historical)
        quotes = {q.id: cast(QuoteRef, q) for q in store.records("quote")}
        assert quotes["historical"] == historical
        assert quotes["new"] == new
        store.apply_automatic_transitions(date(2026, 1, 20))
        leads = {lead.id: cast(Lead, lead) for lead in store.records("lead")}
        assert leads["one"].stage == Stage.QUOTED
        store.apply_automatic_transitions(date(2026, 2, 2))
        leads = {lead.id: cast(Lead, lead) for lead in store.records("lead")}
        assert leads["one"].stage == Stage.EXPIRED
        assert leads["two"].stage == Stage.QUOTED


@pytest.mark.parametrize("extension", ["json", "csv"])
def test_superseded_quote_survives_backup_restore(
    tmp_path: Path, extension: str
) -> None:
    from reach_around.sponsor.deals_store import DealStore

    with DealStore(tmp_path / "source.db") as source:
        source.put(
            "lead", Lead("l", "Brand", "software", Stage.QUOTED, date(2026, 1, 1))
        )
        source.put("quote", QuoteRef("old", "l", date(2026, 1, 1)))
        source.put("quote", QuoteRef("new", "l", date(2026, 1, 2)))
        backup = source.backup(tmp_path, f"quotes.{extension}")
    with DealStore(tmp_path / "restored.db") as restored:
        restored.restore(backup)
        quotes = {q.id: cast(QuoteRef, q) for q in restored.records("quote")}
        assert quotes["old"].superseded is True
        assert quotes["new"].superseded is False


@pytest.mark.parametrize(
    "field", ["sequence", "stage_seq", "expiry_seq", "followup_seq"]
)
@pytest.mark.parametrize("value", [2**100, -1, True])
def test_restore_invalid_sequences(tmp_path: Path, field: str, value: object) -> None:
    import json

    from reach_around.sponsor.deals_store import DealSchemaError, DealStore

    with DealStore(tmp_path / "source.db") as source:
        source.put(
            "lead", Lead("l", "Brand", "software", Stage.NEGOTIATING, date(2026, 1, 1))
        )
        source.put("quote", QuoteRef("q", "l", date(2026, 1, 1)))
        source.put("reminder", Reminder("l", "follow-up due", date(2026, 1, 1), "r"))
        backup = source.backup(tmp_path, "backup.json")
    payload = json.loads(backup.read_text())
    if field == "sequence":
        payload[field] = value
    else:
        kind = {"stage_seq": "lead", "expiry_seq": "quote", "followup_seq": "reminder"}[
            field
        ]
        payload["records"][kind][0][field] = value
    backup.write_text(json.dumps(payload))
    with DealStore(tmp_path / "target.db") as target:
        with pytest.raises(DealSchemaError, match="sequence"):
            target.restore(backup)
        assert target.db.query("SELECT * FROM deal_records") == []
        assert target.db.query("SELECT * FROM deliveries") == []


@pytest.mark.parametrize(
    "kind,field", [("quote", "expiry_seq"), ("reminder", "followup_seq")]
)
def test_restore_rejects_colliding_sequences(
    tmp_path: Path, kind: str, field: str
) -> None:
    import json

    from reach_around.sponsor.deals_store import DealSchemaError, DealStore

    with DealStore(tmp_path / "source.db") as source:
        source.put(
            "lead", Lead("l", "Brand", "software", Stage.NEGOTIATING, date(2026, 1, 1))
        )
        source.put("quote", QuoteRef("q", "l", date(2026, 1, 1)))
        source.put("reminder", Reminder("l", "follow-up due", date(2026, 1, 1), "r"))
        backup = source.backup(tmp_path, "backup.json")
    payload = json.loads(backup.read_text())
    payload["sequence"] = 5
    payload["records"]["lead"][0]["stage_seq"] = 5
    payload["records"][kind][0][field] = 5
    backup.write_text(json.dumps(payload))
    with DealStore(tmp_path / "target.db") as target:
        with pytest.raises(DealSchemaError, match="colliding sequences"):
            target.restore(backup)
        assert target.db.query("SELECT * FROM deal_records") == []


@pytest.mark.parametrize("event", ["expiry", "followup"])
def test_refresh_owner_wins_hand_built_tie(tmp_path: Path, event: str) -> None:
    import json
    import sqlite3

    from reach_around.sponsor.deals_store import DealStore

    path = tmp_path / "store.db"
    today = date(2026, 3, 1)
    with DealStore(path, clock=lambda: today) as store:
        store.put(
            "lead", Lead("l", "Brand", "software", Stage.QUOTED, date(2026, 1, 1))
        )
        if event == "expiry":
            store.put("quote", QuoteRef("q", "l", date(2026, 1, 1)))
        else:
            for index in range(2):
                store.put(
                    "reminder",
                    Reminder(
                        "l",
                        "follow-up due",
                        date(2026, 1, 1),
                        f"followup_l_{index}",
                        True,
                        date(2026, 1, 2),
                    ),
                )
        with sqlite3.connect(path) as db:
            for kind, field in (
                ("lead", "stage_seq"),
                ("quote", "expiry_seq"),
                ("reminder", "followup_seq"),
            ):
                for identifier, data in db.execute(
                    "SELECT id, data FROM deal_records WHERE kind = ?", (kind,)
                ).fetchall():
                    record = json.loads(data)
                    record[field] = 5
                    db.execute(
                        "UPDATE deal_records SET data = ? WHERE kind = ? AND id = ?",
                        (json.dumps(record), kind, identifier),
                    )
            db.execute("UPDATE deal_sequence SET value = 5")
        store.refresh()
        assert cast(Lead, store.records("lead")[0]).stage == Stage.QUOTED


def test_restore_unique_sequences_counter_continues(tmp_path: Path) -> None:
    import json

    from reach_around.sponsor.deals_store import DealStore

    with DealStore(tmp_path / "source.db") as source:
        source.put(
            "lead", Lead("l", "Brand", "software", Stage.NEGOTIATING, date(2026, 1, 1))
        )
        source.put("quote", QuoteRef("q", "l", date(2026, 1, 1)))
        backup = source.backup(tmp_path, "backup.json")
    payload = json.loads(backup.read_text())
    payload["sequence"] = 5
    payload["records"]["lead"][0]["stage_seq"] = 4
    payload["records"]["quote"][0]["expiry_seq"] = 5
    backup.write_text(json.dumps(payload))
    with DealStore(tmp_path / "target.db") as target:
        target.restore(backup)
        target.move_stage("l", Stage.SENT, date(2026, 3, 1))
        assert cast(Lead, target.records("lead")[0]).stage_seq == 6


def test_sequence_restore_ceiling(tmp_path: Path) -> None:
    import json

    from reach_around.sponsor.deals_store import (
        DealSchemaError,
        DealStore,
        SequenceExhausted,
    )

    with DealStore(tmp_path / "source.db") as source:
        backup = source.backup(tmp_path, "ceiling.json")
    payload = json.loads(backup.read_text())
    with DealStore(tmp_path / "target.db") as target:
        for value in (2**63 - 2, 2**63 - 1):
            payload["sequence"] = value
            backup.write_text(json.dumps(payload))
            target.restore(backup)
            if value == 2**63 - 2:
                with target.db.transaction(immediate=True):
                    assert target._next_seq() == 2**63 - 1
            with pytest.raises(SequenceExhausted):
                with target.db.transaction(immediate=True):
                    target._next_seq()
            assert target.db.query("SELECT value FROM deal_sequence")[0][0] == 2**63 - 1
        payload["sequence"] = 2**63
        backup.write_text(json.dumps(payload))
        with pytest.raises(DealSchemaError, match="sequence"):
            target.restore(backup)


@pytest.mark.parametrize("operation", ["move", "followup", "expiry", "quote", "claim"])
def test_exhausted_operations_leave_store_unchanged(
    tmp_path: Path, operation: str
) -> None:
    from reach_around.sponsor.deals_store import DealStore, SequenceExhausted

    with DealStore(tmp_path / "store.db") as store:
        store.put("lead", Lead("l", "Brand", "software", Stage.SENT, date(2026, 1, 1)))
        store.put("quote", QuoteRef("q", "l", date(2026, 1, 1)))
        store.put(
            "reminder", Reminder("l", "follow-up due", date(2026, 1, 4), "followup_l_3")
        )
        store.db.execute("UPDATE deal_sequence SET value = ?", (2**63 - 1,))
        before = (
            store.db.query("SELECT * FROM deal_records ORDER BY kind, id"),
            store.db.query("SELECT * FROM deal_sequence"),
            store.db.query("SELECT * FROM deliveries"),
        )
        with pytest.raises(SequenceExhausted):
            if operation == "move":
                store.move_stage("l", Stage.SENT, date(2026, 1, 2))
            elif operation == "followup":
                store.complete_followup("followup_l_3")
            elif operation == "expiry":
                store.apply_automatic_transitions(date(2026, 3, 1))
            elif operation == "quote":
                store.put("quote", QuoteRef("q2", "l", date(2026, 1, 2)))
            else:
                store.claim_delivery(date(2026, 1, 2), date(2026, 1, 2))
        assert before == (
            store.db.query("SELECT * FROM deal_records ORDER BY kind, id"),
            store.db.query("SELECT * FROM deal_sequence"),
            store.db.query("SELECT * FROM deliveries"),
        )


@pytest.mark.parametrize("extension", ["json", "csv"])
def test_reminder_text_handoff_and_backup(tmp_path: Path, extension: str) -> None:
    from reach_around.sponsor.deals_store import DealStore

    texts = ("follow-up due", "deliverable due", "flight due")
    with DealStore(tmp_path / "source.db") as source:
        source.put("lead", Lead("l", "Brand", "software", Stage.NEW, date(2026, 1, 1)))
        for index, text in enumerate(texts):
            source.put("reminder", Reminder("l", text, date(2026, 1, 1), f"r{index}"))
        handoff = source.export_json() if extension == "json" else source.export_csv()
        backup = source.backup(tmp_path, f"backup.{extension}")
        expected = source.records("reminder")
    with DealStore(tmp_path / "handoff.db") as target:
        if extension == "json":
            target.import_json(handoff)
        else:
            target.import_csv(handoff)
        assert target.records("reminder") == expected
    with DealStore(tmp_path / "backup.db") as target:
        target.restore(backup)
        assert target.records("reminder") == expected


@pytest.mark.parametrize("extension", ["json", "csv"])
@pytest.mark.parametrize("legacy", [True, False])
def test_reminder_handoff_missing_or_invalid_text(
    tmp_path: Path, extension: str, legacy: bool
) -> None:
    import csv
    import io
    import json

    from reach_around.sponsor.deals_store import DealStore

    with DealStore(tmp_path / "source.db") as source:
        source.put("lead", Lead("l", "Brand", "software", Stage.NEW, date(2026, 1, 1)))
        source.put("reminder", Reminder("l", "flight due", date(2026, 1, 1), "r"))
        if extension == "json":
            payload = json.loads(source.export_json())
            if legacy:
                del payload["reminder"][0]["what"]
            else:
                payload["reminder"][0]["what"] = "unknown"
            handoff = json.dumps(payload)
        else:
            rows = list(csv.reader(io.StringIO(source.export_csv())))
            rows = [
                row
                for row in rows
                if not (legacy and row[0] == "reminder" and row[2] == "what")
            ]
            for row in rows:
                if row[0] == "reminder" and row[2] == "what":
                    row[3] = "unknown"
            output = io.StringIO(newline="")
            csv.writer(output).writerows(rows)
            handoff = output.getvalue()
    with DealStore(tmp_path / "target.db") as target:
        importer = target.import_json if extension == "json" else target.import_csv
        if legacy:
            importer(handoff)
            assert cast(Reminder, target.records("reminder")[0]).what == "follow-up due"
        else:
            with pytest.raises(ValueError, match="invalid what"):
                importer(handoff)
            assert target.records("reminder") == []


def test_completion_does_not_suppress_daily_delivery(tmp_path: Path) -> None:
    from reach_around.sponsor.deals_store import DealStore

    today = date(2026, 1, 4)
    tomorrow = date(2026, 1, 5)
    with DealStore(tmp_path / "store.db", clock=lambda: today) as store:
        store.put("lead", Lead("l", "Brand", "software", Stage.NEW, today))
        store.put("reminder", Reminder("l", "follow-up due", today, "followup_l_3"))
        store.put("reminder", Reminder("l", "flight due", today, "flight_d_7"))
        store.put(
            "reminder", Reminder("l", "deliverable due", today, "deliverable_d_7")
        )
        store.complete_followup("followup_l_3")
        assert store.due(today) == ["2 deal reminder(s) due"]
        assert store.mark_delivered("flight_d_7", today)
        assert store.due(today) == ["1 deal reminder(s) due"]
        assert store.claim_delivery(today, today)
        assert store.due(today) == [
            f"Stuck delivery claim for {today}; review and release explicitly"
        ]
        assert not store.mark_delivered("deliverable_d_7", today)
        store.finish_delivery(today, today.isoformat())
        assert store.due(today) == []
        assert store.due(tomorrow) == ["1 deal reminder(s) due"]
