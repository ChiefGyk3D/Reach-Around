# SPDX-License-Identifier: Apache-2.0
"""Every model reach_around.config exports raises an input-free error (#1005).

The exported models are a supported boundary: a caller can validate a ``Link`` or
a ``Creator`` on its own. Each one is exercised through the four pydantic entry
points that validate external data, and every output path of the error is read.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from pydantic import BaseModel, ValidationError

import reach_around.config as config
from reach_around.config.sanitized import SanitizedValidationError

CANARY = "canary-secret"
PATHS = ("init", "model_validate", "model_validate_strings", "model_validate_json")


def exported_models() -> list[type[BaseModel]]:
    found = [
        obj
        for name in config.__all__
        if isinstance(obj := getattr(config, name), type) and issubclass(obj, BaseModel)
    ]
    return sorted(found, key=lambda m: m.__name__)


MODELS = exported_models()

# What fails on every model: an unknown key and an unknown value that both carry
# the canary, so the input, the location and a message could each leak it.
HOSTILE: dict[str, Any] = {f"zz-{CANARY}": CANARY, "zz_extra": f"https://u:{CANARY}@x"}

LINK_FROM_THE_REVIEW: dict[str, Any] = {
    "id": "one",
    "title": "One",
    "url": f"https://user:{CANARY}@example.test/x?token={CANARY}",
}


def run(model: type[BaseModel], path: str, data: dict[str, Any]) -> ValidationError:
    with pytest.raises(ValidationError) as caught:
        if path == "init":
            model(**data)
        elif path == "model_validate":
            model.model_validate(data)
        elif path == "model_validate_strings":
            model.model_validate_strings(data)
        elif path == "model_validate_json":
            model.model_validate_json(json.dumps(data))
        else:
            raise AssertionError(path)
    return caught.value


def surfaces(exc: ValidationError) -> list[str]:
    return [
        str(exc.errors(include_input=True, include_context=True, include_url=True)),
        exc.json(include_input=True, include_context=True),
        str(exc),
        repr(exc),
    ]


def check_clean(exc: ValidationError) -> None:
    assert isinstance(exc, SanitizedValidationError)
    assert exc.error_count() >= 1
    for text in surfaces(exc):
        assert CANARY not in text
    assert all("input" not in err for err in exc.errors(include_input=True))
    assert exc.__cause__ is None
    assert exc.__context__ is None


def test_the_exported_models_are_collected() -> None:
    names = {m.__name__ for m in MODELS}
    # Collected loosely, asserted strictly: the models named in the review.
    assert len(MODELS) >= 10
    assert {"Link", "Creator", "Social", "Tab", "StoreConfig", "SiteConfig"} <= names


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("model", MODELS, ids=lambda m: m.__name__)
def test_an_exported_model_error_carries_no_canary(
    model: type[BaseModel], path: str
) -> None:
    check_clean(run(model, path, dict(HOSTILE)))


@pytest.mark.parametrize("path", PATHS)
def test_the_link_from_the_review_carries_no_canary(path: str) -> None:
    exc = run(config.Link, path, dict(LINK_FROM_THE_REVIEW))
    check_clean(exc)
    [err] = exc.errors()
    assert err["loc"] == ("url",)


def test_the_guard_bites_on_a_model_that_shows_its_input() -> None:
    class Loud(BaseModel):
        value: int

    exc = run(Loud, "model_validate", {"value": CANARY})
    assert not isinstance(exc, SanitizedValidationError)
    assert any(CANARY in text for text in surfaces(exc))
