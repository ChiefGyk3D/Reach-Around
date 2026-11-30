# SPDX-License-Identifier: Apache-2.0
"""Structured validation errors never carry the rejected input (#1005).

``errors()`` and ``json()`` of a pydantic ``ValidationError`` hold the value
that failed. ``hide_input_in_errors`` only changes the text, so the project's
``SanitizedValidationError`` drops the ``input`` key everywhere it appears.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from pydantic import BaseModel, ValidationError

from reach_around.config import SiteConfig
from reach_around.config.sanitized import SanitizedValidationError, strip_input

CANARY = "canary-secret"


def build(creator: dict[str, Any], tab: dict[str, Any], **link: Any) -> dict[str, Any]:
    return {
        "version": 1,
        "creator": {"name": "C", **creator},
        "tabs": [
            {
                "id": "a",
                "title": "A",
                **tab,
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
    ("favicon", {"favicon": f"credentials/CON.{CANARY}.png"}, {}, {}),
    (
        "avatar-userinfo",
        {"avatar": f"https://user:{CANARY}@example.test/a.png"},
        {},
        {},
    ),
    ("extra-field", {"nickname": CANARY}, {}, {}),
    ("nested-url", {}, {}, {"url": f"https://user:{CANARY}@example.test/x?k={CANARY}"}),
    ("extra-nested", {}, {"extra": {"deep": {"k": [CANARY]}}}, {}),
]


def fail(
    creator: dict[str, Any], tab: dict[str, Any], link: dict[str, Any]
) -> ValidationError:
    with pytest.raises(ValidationError) as caught:
        SiteConfig.model_validate(build(creator, tab, **link))
    return caught.value


def has_input_key(node: Any) -> bool:
    if isinstance(node, dict):
        return "input" in node or any(has_input_key(v) for v in node.values())
    if isinstance(node, list | tuple):
        return any(has_input_key(v) for v in node)
    return False


def leaks(exc: ValidationError) -> bool:
    """True when the error still holds the canary or an ``input`` key."""
    return (
        CANARY in repr(exc.errors(include_input=True))
        or CANARY in exc.json(include_input=True)
        or has_input_key(exc.errors(include_input=True))
    )


@pytest.mark.parametrize(
    ("name", "creator", "tab", "link"), BAD, ids=[b[0] for b in BAD]
)
def test_errors_and_json_never_hold_the_input(
    name: str, creator: dict[str, Any], tab: dict[str, Any], link: dict[str, Any]
) -> None:
    exc = fail(creator, tab, link)
    assert isinstance(exc, SanitizedValidationError), name
    errors = exc.errors()
    assert errors, name
    assert not has_input_key(errors), name
    assert CANARY not in repr(errors), name
    # The location and the message stay.
    assert all(err["loc"] for err in errors), name
    assert all(err["msg"] for err in errors), name
    assert not leaks(exc), name
    rendered = exc.json()
    assert CANARY not in rendered, name
    assert not has_input_key(json.loads(rendered)), name
    assert "creator" in rendered or "tabs" in rendered, name


def test_the_location_and_message_are_kept() -> None:
    exc = fail({"nickname": CANARY}, {}, {})
    [err] = [e for e in exc.errors() if e["loc"][-1] == "nickname"]
    assert err["type"] == "extra_forbidden"
    assert err["loc"][:1] == ("creator",)
    assert "Extra inputs are not permitted" in err["msg"]


def test_the_guard_bites_on_an_error_that_shows_its_input() -> None:
    class Loud(BaseModel):
        value: int

    with pytest.raises(ValidationError) as caught:
        Loud.model_validate({"value": CANARY})
    assert leaks(caught.value)


def test_strip_input_removes_every_nested_input_key() -> None:
    raw = [
        {"type": "x", "loc": ("a",), "input": CANARY, "ctx": {"input": {"k": CANARY}}},
        {"type": "y", "loc": ("b",), "ctx": {"n": 1, "inner": [{"input": CANARY}]}},
    ]
    stripped = strip_input(raw)
    assert not has_input_key(stripped)
    assert CANARY not in repr(stripped)
    assert stripped[0]["loc"] == ("a",)
    assert stripped[1]["ctx"]["n"] == 1


def test_a_project_error_type_keeps_its_type_message_and_context() -> None:
    # A project's own error type (such as block_type) is not a pydantic built-in:
    # sanitizing it must keep the type string, the message and the context.
    from pydantic_core import InitErrorDetails, PydanticCustomError

    from reach_around.config.sanitized import sanitized

    line: InitErrorDetails = {
        "type": PydanticCustomError("block_type", "block must be a mapping", None),
        "loc": ("tabs", 0),
        "input": CANARY,
    }
    original = ValidationError.from_exception_data("Probe", [line])
    assert leaks(original)
    exc = sanitized(original)
    [err] = exc.errors()
    assert err["type"] == "block_type"
    assert err["msg"] == "block must be a mapping"
    assert err["loc"] == ("tabs", 0)
    assert not leaks(exc)
    assert CANARY not in exc.json()
