# SPDX-License-Identifier: Apache-2.0
"""A rejected config value never appears in a validation error (#999)."""

from __future__ import annotations

import gc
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


def import_whole_package() -> None:
    """Import every module of reach_around so each model class exists.

    Safe policy: only ``reach_around`` modules, never ``__main__`` modules; an
    import error is a test failure, not a skip.
    """
    for info in pkgutil.walk_packages(reach_around.__path__, "reach_around."):
        if info.name.endswith("__main__"):
            continue
        importlib.import_module(info.name)


def subclasses(base: type[BaseModel]) -> set[type[BaseModel]]:
    found: set[type[BaseModel]] = set()
    for sub in base.__subclasses__():
        found.add(sub)
        found |= subclasses(sub)
    return found


def all_models() -> list[type[BaseModel]]:
    import_whole_package()
    return sorted(
        (m for m in subclasses(BaseModel) if m.__module__.startswith("reach_around.")),
        key=lambda m: (m.__module__, m.__name__),
    )


# Reviewed exclusions: models that never receive configuration data. Each entry is
# "module.Class" and the one-line reason it is safe to leave the flag off.
EXCLUDED: dict[str, str] = {}


def unhidden(models: list[type[BaseModel]]) -> list[str]:
    return [
        f"{m.__module__}.{m.__name__}"
        for m in models
        if not m.model_config.get("hide_input_in_errors")
        and f"{m.__module__}.{m.__name__}" not in EXCLUDED
    ]


def test_every_model_in_the_package_hides_its_input_in_errors() -> None:
    models = all_models()
    assert len(models) > 15  # collect loosely, assert that something was found
    assert unhidden(models) == []
    assert all(isinstance(reason, str) and reason for reason in EXCLUDED.values())
    names = {f"{m.__module__}.{m.__name__}" for m in models}
    assert set(EXCLUDED) <= names, "stale exclusion"


def test_a_new_model_without_the_flag_in_site_report_fails_the_guard() -> None:
    class ReportConfig(BaseModel):
        destination: int

    ReportConfig.__module__ = "reach_around.site.report"
    try:
        assert "reach_around.site.report.ReportConfig" in unhidden(all_models())
    finally:
        del ReportConfig
        gc.collect()
    assert not any(n.endswith("ReportConfig") for n in unhidden(all_models()))


def test_the_guard_bites_on_a_model_that_shows_its_input() -> None:
    class Loud(BaseModel):
        value: int

    with pytest.raises(ValidationError) as caught:
        Loud.model_validate({"value": CANARY})
    assert CANARY in str(caught.value)
    assert not Loud.model_config.get("hide_input_in_errors")
