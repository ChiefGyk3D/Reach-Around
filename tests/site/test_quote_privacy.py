# SPDX-License-Identifier: Apache-2.0
"""Tests for sponsor quote retention config and privacy page disclosure (#642)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from reach_around.config.models import SiteConfig
from reach_around.config.privacy import (
    DEFAULT_QUOTE_RETENTION_DAYS,
    MAX_QUOTE_RETENTION_DAYS,
    Privacy,
)
from reach_around.site.privacy import collected_items

ROOT = Path(__file__).resolve().parents[2]
QUOTESTORE_TS = ROOT / "worker" / "src" / "kit" / "quotestore.ts"


def test_quote_retention_constants_match_worker() -> None:
    src = QUOTESTORE_TS.read_text(encoding="utf-8")
    m_def = re.search(r"DEFAULT_QUOTE_RETENTION_DAYS\s*=\s*(\d+)", src)
    m_max = re.search(r"MAX_QUOTE_RETENTION_DAYS\s*=\s*(\d+)", src)
    assert m_def is not None and int(m_def.group(1)) == DEFAULT_QUOTE_RETENTION_DAYS
    assert m_max is not None and int(m_max.group(1)) == MAX_QUOTE_RETENTION_DAYS


def test_quote_retention_days_bounds() -> None:
    assert Privacy().quote_retention_days == 30
    assert Privacy(quote_retention_days=1).quote_retention_days == 1
    assert Privacy(quote_retention_days=90).quote_retention_days == 90
    for bad in (0, -1, 91, "30", True):
        with pytest.raises(ValidationError):
            Privacy.model_validate({"quote_retention_days": bad})


def _base_config(*, with_rate_card: bool, quote_days: int = 30) -> SiteConfig:
    data: dict[str, object] = {
        "version": 1,
        "creator": {"name": "Example Creator"},
        "tabs": [{"id": "home", "title": "Home", "blocks": []}],
        "features": {"kit_gate": True},
        "privacy": {
            "controller_name": "Example Creator",
            "contact": "owner@example.invalid",
            "quote_retention_days": quote_days,
        },
    }
    if with_rate_card:
        data["kit"] = {
            "title": "Media Kit",
            "about": "About me.",
            "rate_card": {
                "currency": "USD",
                "lines": [
                    {
                        "id": "fedi-post",
                        "platform": "mastodon",
                        "format": "written_post",
                        "unit": "flat",
                        "price": {"low": 100, "high": 200},
                    }
                ],
            },
        }
    return SiteConfig.model_validate(data)


def test_privacy_discloses_quote_fields_when_rate_card_set() -> None:
    without = collected_items(_base_config(with_rate_card=False))
    assert not any("sponsor quote form" in d.what for d in without)

    with_default = collected_items(_base_config(with_rate_card=True, quote_days=30))
    quote_items = [d for d in with_default if "sponsor quote form" in d.what]
    assert len(quote_items) == 1
    item = quote_items[0]
    for field in (
        "quote reference",
        "deliverable and modifier IDs",
        "price range",
        "name",
        "email address",
        "brand",
        "budget",
        "notes",
        "timestamp",
    ):
        assert field in item.what
    assert "30 days" in item.kept
    assert "without your notes" in item.kept

    with_custom = collected_items(_base_config(with_rate_card=True, quote_days=45))
    custom_item = [d for d in with_custom if "sponsor quote form" in d.what][0]
    assert "45 days" in custom_item.kept
