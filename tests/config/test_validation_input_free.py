# SPDX-License-Identifier: Apache-2.0
"""A rejected config value never reaches a validation error (#1005).

Every pydantic entry point that validates external data is exercised, and every
output path (errors, json, str, repr) is checked. The raw pydantic error is never
reachable: ``__cause__`` and ``__context__`` are None.
"""

from __future__ import annotations

import copy
import json
import pickle
import sys
from typing import Any

import pytest
from pydantic import BaseModel, ValidationError
from pydantic_core import PydanticCustomError

from reach_around.config import SiteConfig
from reach_around.config.models import sanitize_error
from reach_around.config.sanitized import SanitizedValidationError

CANARY = "canary-secret"
PATHS = ("init", "model_validate", "model_validate_strings", "model_validate_json")


def build(
    creator: dict[str, Any] | None = None,
    tab: dict[str, Any] | None = None,
    link: dict[str, Any] | None = None,
    **top: Any,
) -> dict[str, Any]:
    block = {
        "id": "one",
        "title": "One",
        "url": "https://example.com/1",
        **(link or {}),
    }
    data: dict[str, Any] = {
        "version": 1,
        "creator": {"name": "C", **(creator or {})},
        "tabs": [{"id": "a", "title": "A", **(tab or {}), "blocks": [block]}],
    }
    data.update(top)
    return data


CASES: dict[str, dict[str, Any]] = {
    "hostile-key": build(creator={f"key-{CANARY}": "x"}),
    "favicon": build(creator={"favicon": f"credentials/CON.{CANARY}.png"}),
    "avatar-userinfo": build(
        creator={"avatar": f"https://user:{CANARY}@example.test/a.png"}
    ),
    "interpolated-timezone": build(timezone=CANARY),
    "nested-extra": build(tab={"extra": {"deep": {"k": [CANARY]}}}),
    "nested-url": build(
        link={"url": f"https://user:{CANARY}@example.test/x?k={CANARY}"}
    ),
}


def fail(path: str, data: dict[str, Any]) -> ValidationError:
    """Run one construction path on ``data`` and return the error it raises."""

    def run() -> None:
        if path == "init":
            SiteConfig(**data)
        elif path == "model_validate":
            SiteConfig.model_validate(data)
        elif path == "model_validate_strings":
            SiteConfig.model_validate_strings(data)
        elif path == "model_validate_json":
            SiteConfig.model_validate_json(json.dumps(data))
        else:
            raise AssertionError(path)

    with pytest.raises(ValidationError) as caught:
        run()
    return caught.value


def surfaces(exc: ValidationError) -> list[str]:
    """Every text an error can print or return, with the flags that ask for more."""
    return [
        str(exc),
        repr(exc),
        exc.json(),
        exc.json(indent=2, include_url=True, include_context=True),
        repr(exc.errors(include_input=True, include_context=True)),
        str(exc.errors(include_input=True)),
    ]


def leaks(exc: ValidationError) -> bool:
    return any(CANARY in text for text in surfaces(exc))


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("name", sorted(CASES))
def test_no_output_path_carries_the_rejected_value(path: str, name: str) -> None:
    exc = fail(path, CASES[name])
    assert isinstance(exc, SanitizedValidationError), (path, name)
    assert not leaks(exc), (path, name)
    for err in exc.errors(include_input=True, include_context=True):
        assert "input" not in err, (path, name)
        # Context holds only int schema limits, never a string from the file.
        assert all(type(v) is int for v in err.get("ctx", {}).values()), (path, name)


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("name", sorted(CASES))
def test_the_raw_error_is_not_reachable(path: str, name: str) -> None:
    exc = fail(path, CASES[name])
    assert exc.__cause__ is None, (path, name)
    assert exc.__context__ is None, (path, name)


@pytest.mark.parametrize("path", PATHS)
def test_a_hostile_key_becomes_a_fixed_placeholder(path: str) -> None:
    exc = fail(path, CASES["hostile-key"])
    locs = [err["loc"] for err in exc.errors()]
    assert any(loc[:1] == ("creator",) for loc in locs), path
    assert all(CANARY not in str(part) for loc in locs for part in loc), path
    assert any(part == "<key 1>" for loc in locs for part in loc), path


@pytest.mark.parametrize("path", PATHS)
def test_a_validator_message_is_the_fixed_text(path: str) -> None:
    exc = fail(path, CASES["interpolated-timezone"])
    [err] = [e for e in exc.errors() if e["loc"][-1] == "timezone"]
    assert err["msg"] == "unknown time zone", path
    assert err["type"] == "timezone", path


def test_a_malformed_json_document_echoes_no_fragment() -> None:
    text = '{"version": 1, "creator": {"name": "' + CANARY + '"'
    with pytest.raises(ValidationError) as caught:
        SiteConfig.model_validate_json(text)
    exc = caught.value
    assert isinstance(exc, SanitizedValidationError)
    assert not leaks(exc)
    assert exc.__cause__ is None
    assert exc.__context__ is None
    assert [err["type"] for err in exc.errors()] == ["json_invalid"]


def test_a_deep_document_gives_a_sanitized_error_not_a_recursion_error() -> None:
    # json.dumps is recursive (on Python 3.11 its C encoder stops at 1000 levels),
    # so the 2,000-level JSON text is written by a loop, never by the encoder.
    # The document is the same: 2,000 levels of {"k": ...} around CANARY.
    nested_text = json.dumps(CANARY)
    for _ in range(2_000):
        nested_text = '{"k": ' + nested_text + "}"
    nested: Any = CANARY
    for _ in range(2_000):
        nested = {"k": nested}
    data = build(creator={"extra": nested})
    text = json.dumps(build(creator={"extra": "x"})).replace(
        '"extra": "x"', '"extra": ' + nested_text, 1
    )
    for path in PATHS:
        if path == "model_validate_json":
            with pytest.raises(ValidationError) as caught:
                SiteConfig.model_validate_json(text)
            exc = caught.value
        else:
            exc = fail(path, data)
        assert isinstance(exc, SanitizedValidationError), path
        assert not leaks(exc), path


class SubConfig(SiteConfig):
    """A subclass inherits every entry point; its errors are sanitized too."""


def test_a_subclass_is_sanitized_the_same_way() -> None:
    with pytest.raises(ValidationError) as caught:
        SubConfig.model_validate(CASES["favicon"])
    assert isinstance(caught.value, SanitizedValidationError)
    assert not leaks(caught.value)


def test_a_pickle_round_trip_keeps_the_error_clean() -> None:
    exc = fail("model_validate", CASES["favicon"])
    # Pickle is used only on this process's own error object, never on data
    # from a file or the network; the test checks that the copy stays clean.
    back = pickle.loads(pickle.dumps(exc))  # noqa: S301 - own in-process error only, never file or network data
    assert str(back) == str(exc)
    assert not leaks(back)
    # copy and deepcopy must keep the error as clean as the original (R2 review).
    for clone in (copy.copy(exc), copy.deepcopy(exc)):
        assert str(clone) == str(exc)
        assert not leaks(clone)


def test_a_rendered_message_is_never_read_as_a_template() -> None:
    # The validator text has braces; the sanitized text must be the fixed one,
    # not a copy that a second formatting pass has changed.
    raw = ValidationError.from_exception_data(
        "Probe",
        [
            {
                "type": "value_error",
                "loc": ("value",),
                "input": CANARY,
                "ctx": {"error": ValueError("unknown time zone {error} {max_length}")},
            }
        ],
    )
    [err] = sanitize_error(raw).errors()
    assert err["msg"] == "unknown time zone"
    assert "{" not in err["msg"]


def test_the_guard_bites_on_an_error_that_shows_its_input() -> None:
    class Loud(BaseModel):
        value: int

    with pytest.raises(ValidationError) as caught:
        Loud.model_validate({"value": CANARY})
    assert leaks(caught.value)
    assert not leaks(sanitize_error(caught.value))


@pytest.mark.parametrize(
    ("kind", "key"),
    [
        ("string_too_long", "max_length"),
        ("greater_than", "gt"),
        ("too_short", "min_length"),
    ],
)
def test_a_string_limit_is_dropped_and_an_int_limit_is_kept(
    kind: str, key: str
) -> None:
    # A limit is an int from the model definition. Anything else in the context,
    # such as a string a validator put there, is never carried (#1005).
    def probe(value: object) -> list[Any]:
        error_type = PydanticCustomError(kind, "is out of range", {key: value})
        raw = ValidationError.from_exception_data(
            "Probe",
            [{"type": error_type, "loc": ("value",), "input": CANARY}],
        )
        return sanitize_error(raw).errors(include_context=True)

    [dropped] = probe(CANARY)
    assert "ctx" not in dropped, kind
    assert CANARY not in repr(dropped), kind
    # An int from the error is not kept either: the schema supplies any number.
    [kept] = probe(7)
    assert "ctx" not in kept, kind


class _IntSub(int):
    """An int subclass: a value a validator could hand over in an error context."""


@pytest.mark.parametrize(
    "raw",
    [True, 10**1_000_000, _IntSub(5), 37],
    ids=["bool", "huge-int", "int-subclass", "int-from-input"],
)
def test_a_limit_is_the_schema_value_whatever_the_error_context_holds(
    raw: object,
) -> None:
    # pydantic formats a context value while it builds the error, and a 10**1000000
    # int is over the interpreter's default digit limit. Lift it for this test only.
    previous = sys.get_int_max_str_digits()
    sys.set_int_max_str_digits(0)
    try:
        _assert_schema_limit(raw)
    finally:
        sys.set_int_max_str_digits(previous)


def _assert_schema_limit(raw: object) -> None:
    # The number in "at most N" comes from the schema (tabs allow 50 items). A
    # context value is never read, so True, a huge int, an int subclass and an
    # ordinary int taken from the file (37) all leave the message unchanged (R2-1).
    error_type = PydanticCustomError("too_long", "raw", {"max_length": raw})
    exc = ValidationError.from_exception_data(
        "Probe",
        [{"type": error_type, "loc": ("tabs",), "input": CANARY}],
    )
    [err] = sanitize_error(exc).errors(include_context=True)
    assert err["ctx"] == {"max_length": 50}
    assert err["msg"] == "has too many items: at most 50"
    assert CANARY not in repr(err)


# A validator reason has a fixed class code (#1005). The code is one of a closed
# set of literal strings in the source; a hostile value must never reach it.
CODED_CASES: dict[str, tuple[dict[str, Any], str]] = {
    "hop-label-chars": (
        build(analytics={"hop_label": CANARY + "!"}),
        "hop_label_chars",
    ),
    "redirect-source-chars": (
        build(redirects={"paths": {f"/{CANARY} x": "s"}}),
        "redirect_source_chars",
    ),
}


@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("name", sorted(CODED_CASES))
def test_a_reason_code_is_fixed_and_never_carries_the_value(
    path: str, name: str
) -> None:
    data, code = CODED_CASES[name]
    exc = fail(path, data)
    assert isinstance(exc, SanitizedValidationError), (path, name)
    types = [err["type"] for err in exc.errors()]
    assert code in types, (path, name, types)
    assert not leaks(exc), (path, name)


@pytest.mark.parametrize("path", PATHS)
def test_distinct_unknown_keys_keep_distinct_placeholders(path: str) -> None:
    token = "ghp_" + "Z9y8X7w6" * 5
    keys = ("passwd_field", "tilte", token)
    exc = fail(path, build(creator={key: CANARY for key in keys}))
    locs = [err["loc"] for err in exc.errors()]
    assert sorted(locs) == [("creator", f"<key {n}>") for n in (1, 2, 3)], path
    for key in keys:
        assert not any(key in str(part) for loc in locs for part in loc), path
