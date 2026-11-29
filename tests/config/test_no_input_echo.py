# SPDX-License-Identifier: Apache-2.0
"""A rejected config value never appears in a validation error (#999)."""

from __future__ import annotations

import importlib
import pkgutil
from typing import Any

import pytest
from pydantic import BaseModel, ValidationError

import reach_around.config
from reach_around.config import SiteConfig

CANARY = "canary-secret"


def build(creator: dict[str, Any], **link: Any) -> dict[str, Any]:
    return {
        "version": 1,
        "creator": {"name": "C", **creator},
        "tabs": [
            {
                "id": "a",
                "title": "A",
                "blocks": [
                    {
                        "id": "one",
                        "title": "One",
                        "url": "https://example.com/1",
                        **link,
                    }
                ],
            }
        ],
    }


BAD = [
    ("favicon", {"favicon": f"credentials/CON.{CANARY}.png"}, {}),
    ("favicon-reserved", {"favicon": f"static/{CANARY}.png"}, {}),
    ("avatar-userinfo", {"avatar": f"https://user:{CANARY}@example.test/a.png"}, {}),
    ("avatar-query", {"avatar": f"http://example.test/a.png?sig={CANARY}"}, {}),
    ("avatar-fragment", {"avatar": f"http://example.test/a.png#{CANARY}"}, {}),
    ("avatar-path", {"avatar": f"x://example.test/{CANARY}/../a.png"}, {}),
    ("nested-image", {}, {"image": f"credentials/CON.{CANARY}.png"}),
    ("nested-url", {}, {"url": f"https://user:{CANARY}@example.test/x?k={CANARY}"}),
]


@pytest.mark.parametrize(("name", "creator", "link"), BAD, ids=[b[0] for b in BAD])
def test_a_validation_error_never_shows_the_rejected_value(
    name: str, creator: dict[str, Any], link: dict[str, Any]
) -> None:
    with pytest.raises(ValidationError) as caught:
        SiteConfig.model_validate(build(creator, **link))
    text = str(caught.value)
    assert CANARY not in text, name
    assert "input_value" not in text, name
    # The location and the reason stay useful.
    assert "creator" in text or "tabs" in text


def all_models() -> list[type[BaseModel]]:
    found: set[type[BaseModel]] = set()
    for info in pkgutil.walk_packages(
        reach_around.config.__path__, "reach_around.config."
    ):
        module = importlib.import_module(info.name)
        for value in vars(module).values():
            if (
                isinstance(value, type)
                and issubclass(value, BaseModel)
                and value.__module__.startswith("reach_around.config")
            ):
                found.add(value)
    return sorted(found, key=lambda m: (m.__module__, m.__name__))


def test_every_config_model_hides_its_input_in_errors() -> None:
    models = all_models()
    assert len(models) > 15  # collect loosely, assert that something was found
    missing = [
        m.__name__ for m in models if not m.model_config.get("hide_input_in_errors")
    ]
    assert missing == []


def test_the_guard_bites_on_a_model_that_shows_its_input() -> None:
    class Loud(BaseModel):
        value: int

    with pytest.raises(ValidationError) as caught:
        Loud.model_validate({"value": CANARY})
    assert CANARY in str(caught.value)
    assert not Loud.model_config.get("hide_input_in_errors")
