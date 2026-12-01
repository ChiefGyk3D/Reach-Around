# SPDX-License-Identifier: Apache-2.0
"""A validation error that carries no rejected value (#1005).

A pydantic ``ValidationError`` holds the input that failed, the context of its
message and the raw message. ``SanitizedValidationError`` is only ever built by
``reach_around.config.models.sanitize_error``, which rebuilds every entry from a
fixed location, a fixed message and no context. This class then answers every
output path (``errors()``, ``json()``, ``str()``, ``repr()``) from those
entries alone, so the input and context cannot come back out.

Documented limits. Every config model also sanitizes at its own schema, so
``TypeAdapter(Model)``, ``TypeAdapter(list[Model])`` and a model nested in
another type are covered. Errors that pydantic raises outside a model's schema
still carry the input: ``TypeAdapter(Model).validate_json`` on malformed JSON
(the syntax error comes before any schema runs) and the container errors of
non-model types such as ``list[int]``. Project code never uses ``TypeAdapter``
and ``tests/config/test_config_entry_guard.py`` forbids it in ``src``.
"""

from __future__ import annotations

import contextlib
import contextvars
from collections.abc import Callable, Iterator
from typing import Any, Self, cast

from pydantic import BaseModel, ConfigDict, GetCoreSchemaHandler, ValidationError
from pydantic_core import (
    ErrorDetails,
    InitErrorDetails,
    PydanticCustomError,
    core_schema,
)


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

    def __reduce__(self) -> tuple[Callable[..., SanitizedValidationError], Any]:
        # Rebuilt from the sanitized entries only. pydantic's own reduce replays
        # a ``value_error`` entry as the built-in type, which needs a context
        # that a sanitized entry does not carry (pydantic 2.10 refuses it).
        rows = [
            (tuple(e["loc"]), str(e["type"]), str(e["msg"]))
            for e in self.errors(include_url=False, include_context=False)
        ]
        return (_rebuild, (self.title, rows))


def _rebuild(
    title: str, rows: list[tuple[tuple[int | str, ...], str, str]]
) -> SanitizedValidationError:
    lines: list[InitErrorDetails] = [
        {"type": PydanticCustomError(kind, text), "loc": loc, "input": None}
        for loc, kind, text in rows
    ]
    return SanitizedValidationError.from_exception_data(title, lines)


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


# How many sanitizing frames are open. The schema-level wrapper sanitizes only
# at depth 0 (the outermost place a model is validated, e.g. TypeAdapter); an
# entry-point method or an enclosing model already sanitizes, so inside one the
# wrapper steps aside and the failure is sanitized once, whole.
_DEPTH: contextvars.ContextVar[int] = contextvars.ContextVar(
    "sanitized_model_depth", default=0
)


@contextlib.contextmanager
def _frame() -> Iterator[None]:
    token = _DEPTH.set(_DEPTH.get() + 1)
    try:
        yield
    finally:
        _DEPTH.reset(token)


_GUARD_MARK = "__sanitizing_guard__"


def _is_guarded(schema: Any) -> bool:
    """True for a schema this module has already wrapped (never wrap twice)."""
    if not isinstance(schema, dict) or schema.get("type") != "function-wrap":
        return False
    func = schema.get("function", {}).get("function")
    return bool(getattr(func, _GUARD_MARK, False))


class SanitizedModel(BaseModel):
    """The base of every config model: no entry point returns a raw error (#1005).

    Every pydantic entry point that validates external data is overridden, and
    each one raises the sanitized error from OUTSIDE its except block, since
    raising inside the block would leave the raw error in ``__context__``.
    ``model_construct`` is exempt: it skips validation by design.
    """

    model_config = ConfigDict(hide_input_in_errors=True)

    @classmethod
    def __get_pydantic_core_schema__(
        cls, source: Any, handler: GetCoreSchemaHandler
    ) -> core_schema.CoreSchema:
        # Wherever pydantic validates this model without going through the
        # methods below (TypeAdapter(Model), TypeAdapter(list[Model]), a model
        # nested in someone else's type), a failure is sanitized here, at the
        # schema, so the rejected input is never in the error that comes out.
        inner = handler(source)
        if _is_guarded(inner):
            return inner

        def guard(value: Any, step: core_schema.ValidatorFunctionWrapHandler) -> Any:
            if _DEPTH.get() > 0:
                return step(value)
            failure: SanitizedValidationError
            with _frame():
                try:
                    return step(value)
                except ValidationError as exc:
                    failure = _sanitized(exc)
            raise failure

        setattr(guard, _GUARD_MARK, True)
        # The reference and the JSON-schema hooks move to the wrapper, so the
        # generated schema still names this model where other schemas point at
        # it (a schema with those hooks is never inlined).
        # A copy: the schema the handler returned is pydantic's own, and pydantic
        # 2.10 asserts on it later if it is changed in place.
        fields: dict[str, Any] = dict(inner)
        ref = fields.pop("ref", None)
        meta = fields.pop("metadata", None)
        wrapped = core_schema.no_info_wrap_validator_function(
            guard, cast("core_schema.CoreSchema", fields), ref=ref, metadata=meta
        )
        return wrapped

    @base_init
    def __init__(self, /, **data: Any) -> None:
        with _frame():
            try:
                super().__init__(**data)
                return
            except ValidationError as exc:
                failure = _sanitized(exc)
        raise failure

    @classmethod
    def model_validate(cls, obj: Any, **kwargs: Any) -> Self:
        with _frame():
            try:
                return super().model_validate(obj, **kwargs)
            except ValidationError as exc:
                failure = _sanitized(exc)
        raise failure

    @classmethod
    def model_validate_strings(cls, obj: Any, **kwargs: Any) -> Self:
        with _frame():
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
        with _frame():
            try:
                return super().model_validate_json(json_data, **kwargs)
            except ValidationError as exc:
                failure = _sanitized(exc)
        raise failure
