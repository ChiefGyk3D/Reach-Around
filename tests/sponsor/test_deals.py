# SPDX-License-Identifier: Apache-2.0
"""Owner-side deal deadlines and exclusivity."""

from datetime import date
from pathlib import Path
from typing import cast

import pytest

from reach_around.sponsor.deals import Deal, Lead, QuoteRef, Stage, conflict, due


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
