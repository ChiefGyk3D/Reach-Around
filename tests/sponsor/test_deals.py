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
        assert "=lead" in csv_data
        with DealStore(tmp_path / "two.db") as restored:
            restored.import_csv(csv_data)
            assert restored.export_json() == store.export_json()
        with DealStore(tmp_path / "three.db") as restored:
            restored.import_json(store.export_json())
            assert restored.export_json() == store.export_json()


def test_store_expiry_and_permissions(tmp_path: Path) -> None:
    from reach_around.sponsor.deals_store import DealStore

    path = tmp_path / "store.db"
    with DealStore(path, clock=lambda: date(2026, 1, 31)) as store:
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


@pytest.mark.parametrize("version", [0, 2])
def test_store_refuses_unsupported_schema_versions(
    tmp_path: Path, version: int
) -> None:
    from reach_around.sponsor.deals_store import DealStore

    path = tmp_path / "version.db"
    with DealStore(path) as store:
        store.db.execute("UPDATE deal_schema SET version = ?", (version,))
    with pytest.raises(ValueError, match="unsupported deal schema version"):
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
        "\tformula",
        "\rformula",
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
            ("'brand", "=brand", "+brand", "-brand", "@brand", "\tbrand", "\rbrand")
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
        store.put("quote", QuoteRef("q", "0", date(2026, 1, 1), date(2026, 2, 1)))
        store.put(
            "deal", Deal("0", "software", date(2026, 1, 1), date(2026, 2, 1), "d")
        )
        store.put(
            "reminder",
            Reminder(
                "0", "private reminder", date(2026, 1, 3), "r", True, date(2026, 1, 4)
            ),
        )
        for output in (store.export_json(), store.export_csv()):
            for private in (
                "private note",
                "Contact Name",
                "contact@example.test",
                "private reminder",
                "contact_name",
                "contact_email",
                "what",
            ):
                assert private not in output
        path = store.backup(tmp_path, f"backup.{extension}")
        assert path.stat().st_mode & 0o777 == 0o600
        data = path.read_text()
        assert "BACKUP_TEST_ENV_NAME_729" not in data
        assert "BACKUP_TEST_ENV_VALUE_729" not in data
        with pytest.raises(ValueError):
            store.backup(tmp_path, f"backup.{extension}")
        with DealStore(tmp_path / "restored.db") as restored:
            restored.restore(path)
            assert all(restored.records(kind) == store.records(kind) for kind in KINDS)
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
        assert not store.mark_delivered("flight_d_7", today)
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
        today = date(2026, 1, 31)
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
