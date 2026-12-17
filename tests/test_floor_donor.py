# SPDX-License-Identifier: Apache-2.0
"""Which shown row joins the merged line when a row is under the floor (#1245).

The largest movable row moves, on purpose: the smallest-row rule lets a reader
recover a small cell from the printed sums (tests/test_report_inference.py).
"""

from __future__ import annotations

from reach_around.funnel.floor import _suppress, floor_cells


def test_the_largest_shown_row_joins_the_merged_line() -> None:
    out = floor_cells({"a": 20, "b": 9, "c": 6, "d": 2}, 5)
    assert out.shown == [("b", 9), ("c", 6)]
    assert out.other == 22
    assert out.hidden_rows == 2


def test_ties_move_the_first_label_in_sort_order() -> None:
    out = floor_cells({"x": 9, "a": 9, "d": 2}, 5)
    assert out.shown == [("x", 9)]
    assert out.other == 11


def test_a_pinned_row_never_moves() -> None:
    out = _suppress({"h": 50, "b": 9, "d": 2}, 5, frozenset({"h"}))
    assert out.shown == [("h", 50)]
    assert out.other == 11


def test_no_small_row_means_nothing_moves() -> None:
    out = floor_cells({"a": 20, "b": 9}, 5)
    assert out.shown == [("a", 20), ("b", 9)]
    assert out.other == 0
