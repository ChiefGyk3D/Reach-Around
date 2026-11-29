# SPDX-License-Identifier: Apache-2.0
"""A spoke tab may not take a path the build or the Worker already owns (#991)."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError
from test_smart_stack_config import raw as stack_raw

from reach_around.config import SiteConfig
from reach_around.config.models import RESERVED_SPOKE_IDS


def spoke(tab_id: str) -> dict[str, Any]:
    data = stack_raw()
    data["page"]["url"] = "https://example.com"
    data["tabs"][1]["id"] = tab_id
    data["tabs"][1]["spoke"] = True
    return data


def test_worker_gate_and_engine_paths_are_reserved() -> None:
    # /k/ is the media kit gate, /e/ the engine beacon, /e-frame the embed frame.
    assert {"k", "e", "e-frame"} <= RESERVED_SPOKE_IDS


@pytest.mark.parametrize("reserved", ["k", "e", "e-frame"])
def test_a_spoke_with_a_worker_route_id_is_refused(reserved: str) -> None:
    with pytest.raises(ValidationError) as caught:
        SiteConfig.model_validate(spoke(reserved))
    text = " ".join(e["msg"] for e in caught.value.errors(include_url=False))
    assert f"tab {reserved!r}: that path is reserved" in text


def test_a_spoke_with_an_ordinary_id_is_accepted() -> None:
    # Negative case: the guard refuses reserved ids only.
    assert SiteConfig.model_validate(spoke("links")).tabs[1].id == "links"
