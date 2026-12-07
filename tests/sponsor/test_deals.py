# SPDX-License-Identifier: Apache-2.0
"""Owner-side deal deadlines and exclusivity."""

from datetime import date

from reach_around.sponsor.deals import Deal, Lead, Stage, conflict, due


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
