# SPDX-License-Identifier: Apache-2.0
"""Structured validation errors that never carry the rejected input (#1005).

``hide_input_in_errors`` changes only the text of a pydantic error. The
structured ``errors()`` and ``json()`` still hold the value that failed, which
can be a credential-bearing URL or a whole block. ``SanitizedValidationError``
keeps the location, the error type, the message and the context, and drops the
``input`` key at every depth. Use ``sanitized`` to convert a pydantic error at
a project's validation boundary.
"""

from __future__ import annotations

import json
from typing import Any

from pydantic import ValidationError
from pydantic_core import ErrorDetails, InitErrorDetails, PydanticCustomError


def strip_input(node: Any) -> Any:
    """A copy of ``node`` with every ``input`` key removed, at any depth."""
    if isinstance(node, dict):
        return {
            key: strip_input(value) for key, value in node.items() if key != "input"
        }
    if isinstance(node, list):
        return [strip_input(value) for value in node]
    if isinstance(node, tuple):
        return tuple(strip_input(value) for value in node)
    return node


class SanitizedValidationError(ValidationError):
    """A ``ValidationError`` whose ``errors()`` and ``json()`` drop the input.

    ``include_input`` is accepted for signature compatibility and ignored: the
    input is never returned.
    """

    def errors(
        self,
        *,
        include_url: bool = True,
        include_context: bool = True,
        include_input: bool = False,
    ) -> list[ErrorDetails]:
        found: list[ErrorDetails] = super().errors(
            include_url=include_url,
            include_context=include_context,
            include_input=False,
        )
        cleaned: list[ErrorDetails] = strip_input(found)
        return cleaned

    def __str__(self) -> str:
        # The layout of a pydantic error without its input_value field: location,
        # message, type and the documentation link.
        count = self.error_count()
        noun = "error" if count == 1 else "errors"
        lines = [f"{count} validation {noun} for {self.title}"]
        for err in self.errors():
            lines.append(".".join(str(part) for part in err["loc"]))
            lines.append(f"  {err['msg']} [type={err['type']}]")
            if err.get("url"):
                lines.append(f"    For further information visit {err['url']}")
        return "\n".join(lines)

    def json(
        self,
        *,
        indent: int | None = None,
        include_url: bool = True,
        include_context: bool = True,
        include_input: bool = False,
    ) -> str:
        found = self.errors(include_url=include_url, include_context=include_context)
        return json.dumps(found, indent=indent, default=str)


def sanitized(exc: ValidationError) -> SanitizedValidationError:
    """The same errors (location, type, message, context) with no input."""
    if isinstance(exc, SanitizedValidationError):
        return exc
    # pydantic's from_exception_data knows only its built-in error types, so a
    # project's own type (such as block_type) would be refused. Every entry is
    # rebuilt as a custom error that keeps the type string, the rendered message
    # (already formatted, so it is the template) and the context.
    line_errors: list[InitErrorDetails] = []
    for err in exc.errors(include_url=False, include_input=False):
        error_type = PydanticCustomError(err["type"], err["msg"], err.get("ctx"))
        line_errors.append(
            {"type": error_type, "loc": tuple(err["loc"]), "input": None}
        )
    return SanitizedValidationError.from_exception_data(exc.title, line_errors)
