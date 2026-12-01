# SPDX-License-Identifier: Apache-2.0
"""Every model reach_around.config exports raises an input-free error (#1005).

The exported models are a supported boundary: a caller can validate a ``Link`` or
a ``Creator`` on its own. Each one is exercised through the four pydantic entry
points that validate external data, and every output path of the error is read.
"""

from __future__ import annotations

import json
from types import GenericAlias
from typing import Any, cast

import pytest
from pydantic import BaseModel, GetCoreSchemaHandler, TypeAdapter, ValidationError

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


# TypeAdapter validates through the model's core schema, below the methods above.
# pydantic hands back its own error class here, so only the content is checked.
ADAPTER_PATHS = ("validate_python", "validate_json", "validate_strings")
SHAPES = ("model", "list")


def run_adapter(
    model: type[BaseModel], shape: str, path: str, data: dict[str, Any]
) -> ValidationError:
    kind: Any = model if shape == "model" else GenericAlias(list, (model,))
    adapter: TypeAdapter[Any] = TypeAdapter(kind)
    value: Any = data if shape == "model" else [data]
    with pytest.raises(ValidationError) as caught:
        if path == "validate_python":
            adapter.validate_python(value)
        elif path == "validate_json":
            adapter.validate_json(json.dumps(value))
        else:
            adapter.validate_strings(value)
    return caught.value


def check_input_free(exc: ValidationError) -> None:
    assert exc.error_count() >= 1
    for text in surfaces(exc):
        assert CANARY not in text
    assert all(err.get("input") is None for err in exc.errors(include_input=True))
    assert exc.__cause__ is None
    assert exc.__context__ is None


def adapter_cases() -> list[tuple[type[BaseModel], str, str]]:
    return [
        (model, shape, path)
        for model in MODELS
        for shape in SHAPES
        for path in ADAPTER_PATHS
        # pydantic's strings mode takes no list: the list shape has no such path.
        if not (shape == "list" and path == "validate_strings")
    ]


@pytest.mark.parametrize(
    ("model", "shape", "path"),
    adapter_cases(),
    ids=lambda v: v.__name__ if isinstance(v, type) else str(v),
)
def test_a_type_adapter_error_carries_no_canary(
    model: type[BaseModel], shape: str, path: str
) -> None:
    check_input_free(run_adapter(model, shape, path, dict(HOSTILE)))


@pytest.mark.parametrize(
    ("shape", "path"),
    [(shape, path) for model, shape, path in adapter_cases() if model is config.Link],
)
def test_the_link_from_the_review_through_a_type_adapter(shape: str, path: str) -> None:
    exc = run_adapter(config.Link, shape, path, dict(LINK_FROM_THE_REVIEW))
    check_input_free(exc)
    [err] = exc.errors()
    assert err["loc"][-1] == "url"


def test_type_adapter_cases_are_collected() -> None:
    assert len(adapter_cases()) >= 10 * 5


def test_the_adapter_guard_bites_on_a_model_that_shows_its_input() -> None:
    class Loud(BaseModel):
        value: int

    adapter = TypeAdapter(list[Loud])
    with pytest.raises(ValidationError) as caught:
        adapter.validate_python([{"value": CANARY}])
    assert any(CANARY in text for text in surfaces(caught.value))


def test_a_nested_hierarchy_builds_and_sanitizes() -> None:
    """The shape the config uses: base, shared config class, family class, leaf,
    and a parent holding ``list[leaf]``. Building it is what failed on pydantic
    2.10 when the schema wrapper edited pydantic's own schema in place."""
    from pydantic import ConfigDict

    from reach_around.config.sanitized import SanitizedModel

    class _Shared(SanitizedModel):
        model_config = ConfigDict(extra="forbid", frozen=True)

    class _Family(_Shared):
        pass

    class Leaf(_Family):
        url: str

    class Parent(_Shared):
        leaves: list[Leaf]

    for path in PATHS:
        check_clean(run(Parent, path, {"leaves": [{"url": CANARY, "zz": CANARY}]}))
    check_input_free(run_adapter(Leaf, "list", "validate_python", {"zz": CANARY}))


def test_the_schema_wrapper_leaves_the_handlers_schema_untouched() -> None:
    """pydantic owns the schema its handler returns; pydantic 2.10 asserts later
    if it is edited in place. Holds on every pydantic version, so it bites here."""
    import copy

    from pydantic_core import core_schema

    from reach_around.config.sanitized import SanitizedModel

    fields = core_schema.model_fields_schema({})
    owned = core_schema.model_schema(
        SanitizedModel, fields, ref="x.Model:1", metadata={"pydantic_js_functions": []}
    )
    before = copy.deepcopy(owned)

    class Handler:
        def __call__(self, source: Any) -> Any:
            return owned

    wrapped = SanitizedModel.__get_pydantic_core_schema__(
        SanitizedModel, cast("GetCoreSchemaHandler", Handler())
    )
    assert owned == before
    assert wrapped["type"] == "function-wrap"
    assert wrapped.get("ref") == "x.Model:1"
