# SPDX-License-Identifier: Apache-2.0
"""A validation error that carries no rejected value (#1005).

A pydantic ``ValidationError`` holds the input that failed, the context of its
message and the raw message. ``SanitizedValidationError`` is only ever built by
``reach_around.config.models.sanitize_error``, which rebuilds every entry from a
fixed location, a fixed message and no context. This class then answers every
output path (``errors()``, ``json()``, ``str()``, ``repr()``) from those
entries alone, so the input and context cannot come back out.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Self

from pydantic import BaseModel, ConfigDict, ValidationError
from pydantic_core import ErrorDetails


class SanitizedValidationError(ValidationError):
    """A ``ValidationError`` with no input, no context and no raw message.

    ``input`` is never returned. ``ctx`` holds only the int schema limits that
    ``sanitize_error`` put there, so it is safe to return when asked for.
    """

    def errors(
        self,
        *,
        include_url: bool = True,
        include_context: bool = True,
        include_input: bool = False,
    ) -> list[ErrorDetails]:
        return super().errors(
            include_url=include_url,
            include_context=include_context,
            include_input=False,
        )

    def json(
        self,
        *,
        indent: int | None = None,
        include_url: bool = True,
        include_context: bool = True,
        include_input: bool = False,
    ) -> str:
        return super().json(
            indent=indent,
            include_url=include_url,
            include_context=include_context,
            include_input=False,
        )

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

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self.title!r}, {self.errors()!r})"


_BASE_INIT_MARK = "__pydantic_base_init__"


def base_init(func: Callable[..., None]) -> Callable[..., None]:
    """Mark ``func`` as pydantic's base ``__init__``.

    Pydantic reads this mark when the class is created. An overridden __init__
    without it is run during validate_python, and the sanitized error would then
    be wrapped in a second one that loses its count (#1005). The override still
    runs for ``Model(**data)``.
    """
    setattr(func, _BASE_INIT_MARK, True)
    return func


def _sanitized(exc: ValidationError) -> SanitizedValidationError:
    from reach_around.config.models import sanitize_error  # models imports this

    return sanitize_error(exc)


class SanitizedModel(BaseModel):
    """The base of every config model: no entry point returns a raw error (#1005).

    Every pydantic entry point that validates external data is overridden, and
    each one raises the sanitized error from OUTSIDE its except block, since
    raising inside the block would leave the raw error in ``__context__``.
    ``model_construct`` is exempt: it skips validation by design.
    """

    model_config = ConfigDict(hide_input_in_errors=True)

    @base_init
    def __init__(self, /, **data: Any) -> None:
        try:
            super().__init__(**data)
            return
        except ValidationError as exc:
            failure = _sanitized(exc)
        raise failure

    @classmethod
    def model_validate(cls, obj: Any, **kwargs: Any) -> Self:
        try:
            return super().model_validate(obj, **kwargs)
        except ValidationError as exc:
            failure = _sanitized(exc)
        raise failure

    @classmethod
    def model_validate_strings(cls, obj: Any, **kwargs: Any) -> Self:
        try:
            return super().model_validate_strings(obj, **kwargs)
        except ValidationError as exc:
            failure = _sanitized(exc)
        raise failure

    @classmethod
    def model_validate_json(
        cls, json_data: str | bytes | bytearray, **kwargs: Any
    ) -> Self:
        # A JSON syntax error is raised before any validator, so it is
        # sanitized here as well.
        try:
            return super().model_validate_json(json_data, **kwargs)
        except ValidationError as exc:
            failure = _sanitized(exc)
        raise failure
