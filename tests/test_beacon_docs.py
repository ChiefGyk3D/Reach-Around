# SPDX-License-Identifier: Apache-2.0
"""The beacon token docs match the per-day write figures the model computes (#610)."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = (ROOT / "docs" / "deploy.md").read_text(encoding="utf-8")
PVLIMITS = (ROOT / "worker" / "src" / "pvlimits.ts").read_text(encoding="utf-8")


def _perday(rows: int) -> int:
    # 24 hours x (120 human + 30 bot) views x `rows` per view, plus fixed rows.
    return 24 * 150 * rows + 2_540


def test_the_per_day_figures_in_the_docs_match_the_model() -> None:
    # The model: 9 rows a view, plus one lane row while BEACON_MODE is on.
    assert "PV_WRITES_PER_VIEW = 9;" in PVLIMITS
    assert "PV_LANE_ROWS_PER_VIEW = 1" in PVLIMITS
    off, on = _perday(9), _perday(9 + 1)
    assert (off, on) == (34_940, 38_540)
    section = DEPLOY[DEPLOY.index("## Beacon token") : DEPLOY.index("## Kit limits")]
    assert "38,540 a day instead of 34,940" in section
    assert "10 rows per accepted view instead of 9" in section


def test_the_check_is_not_vacuous() -> None:
    assert _perday(9) != _perday(10)
    assert "38,541" not in DEPLOY
