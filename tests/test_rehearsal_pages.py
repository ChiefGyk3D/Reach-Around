# SPDX-License-Identifier: Apache-2.0
"""Keep the rollback rehearsal pages isolated and easy to distinguish."""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1] / "examples" / "rehearsal"


@pytest.mark.parametrize(
    ("page", "marker", "other"), [("old", "OLD", "NEW"), ("new", "NEW", "OLD")]
)
def test_rehearsal_page(page: str, marker: str, other: str) -> None:
    html = (ROOT / page / "index.html").read_text(encoding="utf-8")
    assert html.count(marker) == 1
    assert other not in html
    assert re.search(
        r'<meta\s+name=["\']robots["\']\s+content=["\']noindex["\']\s*/?>', html, re.I
    )
    assert not re.search(r"<\s*script\b", html, re.I)
    assert not re.search(r"https?://", html, re.I)
