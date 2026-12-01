# SPDX-License-Identifier: Apache-2.0
"""The models that live outside config.models are sanitized too (#1017).

ImportedHistory and the kit models are validated on their own (a file loader, a
caller). They must derive from SanitizedModel, so no entry point returns an
error that holds the rejected input. Collected loosely by walking the modules,
asserted strictly.
"""

from __future__ import annotations

import inspect
import json
from typing import Any

import pytest
from pydantic import BaseModel, ValidationError

import reach_around.config.imported_history as imported_history
import reach_around.config.kit as kit
from reach_around.config.sanitized import SanitizedModel, SanitizedValidationError

CANARY = "canary-secret"
HOSTILE: dict[str, Any] = {f"zz-{CANARY}": CANARY, "zz_extra": f"https://u:{CANARY}@x"}
PATHS = ("init", "model_validate", "model_validate_strings", "model_validate_json")


def standalone_models() -> list[type[BaseModel]]:
    found: dict[str, type[BaseModel]] = {}
    for module in (imported_history, kit):
        for name, obj in inspect.getmembers(module, inspect.isclass):
            if issubclass(obj, BaseModel) and obj.__module__ == module.__name__:
                found[f"{module.__name__}.{name}"] = obj
    return [found[key] for key in sorted(found)]


MODELS = standalone_models()


def run(model: type[BaseModel], path: str) -> ValidationError:
    with pytest.raises(ValidationError) as caught:
        if path == "init":
            model(**HOSTILE)
        elif path == "model_validate":
            model.model_validate(dict(HOSTILE))
        elif path == "model_validate_strings":
            model.model_validate_strings(dict(HOSTILE))
        else:
            model.model_validate_json(json.dumps(HOSTILE))
    return caught.value


def test_the_standalone_models_are_collected() -> None:
    names = {m.__name__ for m in MODELS}
    assert len(MODELS) >= 20
    assert {"ImportedHistory", "ImportedPeriod", "KitConfig", "Partner"} <= names


@pytest.mark.parametrize("model", MODELS, ids=lambda m: m.__name__)
def test_a_standalone_model_is_a_sanitized_model(model: type[BaseModel]) -> None:
    assert issubclass(model, SanitizedModel)


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("model", MODELS, ids=lambda m: m.__name__)
def test_a_standalone_model_error_carries_no_canary(
    model: type[BaseModel], path: str
) -> None:
    exc = run(model, path)
    assert isinstance(exc, SanitizedValidationError)
    for text in (
        str(exc.errors(include_input=True, include_context=True)),
        exc.json(include_input=True),
        str(exc),
        repr(exc),
    ):
        assert CANARY not in text
    assert exc.__cause__ is None
    assert exc.__context__ is None


def test_the_guard_bites_on_a_plain_base_model() -> None:
    class Loud(BaseModel):
        value: int

    with pytest.raises(ValidationError) as caught:
        Loud.model_validate({"value": CANARY})
    assert not isinstance(caught.value, SanitizedValidationError)
    assert CANARY in str(caught.value.errors(include_input=True))


def test_the_imported_history_byte_cap_error_is_sanitized() -> None:
    big = '{"version":1,"x":"' + CANARY * (imported_history.MAX_IMPORTED_BYTES) + '"}'
    with pytest.raises(ValidationError) as caught:
        imported_history.ImportedHistory.model_validate_json(big)
    exc = caught.value
    assert isinstance(exc, SanitizedValidationError)
    assert "larger than" in str(exc)
    assert CANARY not in str(exc) + repr(exc) + exc.json(include_input=True)


def test_an_imported_history_long_value_has_its_own_message() -> None:
    data = {"version": 1, "source": CANARY * 100}
    with pytest.raises(ValidationError) as caught:
        imported_history.ImportedHistory.model_validate(data)
    exc = caught.value
    assert isinstance(exc, SanitizedValidationError)
    assert "is longer than 256" in str(exc)
    assert CANARY not in str(exc) + repr(exc)
