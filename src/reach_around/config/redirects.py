# SPDX-License-Identifier: Apache-2.0
"""The optional top-level ``redirects`` config.

``redirects.socials`` configures the old ``/socials`` cutover,
``redirects.tabs`` maps old tab slugs to current tab ids,
``redirects.paths`` maps root-relative paths to current tab ids, and
``redirects.kit_alias`` maps one old path to ``/kit/``. Each source is emitted
with and without a trailing slash. When no option has rules, no ``_redirects``
file is written. See ``reach_around.site.redirects``.
"""

from __future__ import annotations

import re
from typing import Annotated, Literal

from pydantic import (
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from reach_around.config.sanitized import SanitizedModel

# A root-relative target: a leading slash, then plain characters. No scheme, no
# host, no query or fragment, no whitespace or control character, no backslash.
TARGET = re.compile(r"/[A-Za-z0-9._~/-]*")
MAX_TARGET = 200
# The two paths this option owns. A target equal to either would redirect a
# path to itself (a loop).
SOCIALS_PATHS = ("/socials", "/socials/")
_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
_SOURCE = re.compile(r"^/[A-Za-z0-9._~-]+(?:/[A-Za-z0-9._~-]+)*$")
# The schema dialect pydantic emits has no look-ahead, so "." and ".." segments
# are excluded through a separate "not" in propertyNames.
_DOT_SEGMENT = r"(?:^|/)\.{1,2}(?:/|$)"
# Python's "$" (and so a Python JSON Schema validator) also matches before a
# final newline, which the runtime fullmatch refuses; the same "not" closes it.
_NOT_SOURCE = _DOT_SEGMENT + r"|\n$"
TabSlug = Annotated[str, StringConstraints(pattern=_SLUG.pattern)]
SourcePath = Annotated[
    str, StringConstraints(pattern=_SOURCE.pattern, max_length=MAX_TARGET)
]


def source_problem(value: object) -> str | None:
    """Return a fixed reason when ``value`` is not a normalized safe source."""
    if type(value) is not str:
        return "source must be a string"
    if len(value) > MAX_TARGET:
        return f"source must be at most {MAX_TARGET} characters"
    if not value.startswith("/"):
        return "source must be root-relative and start with '/'"
    if value.startswith("//"):
        return "source must not name a host or start with '//'"
    if "?" in value or "#" in value:
        return "source must not contain a query or fragment"
    if "//" in value:
        return "source must not contain a double slash"
    if value.endswith("/"):
        return "source must omit its trailing slash"
    if any(part in (".", "..") for part in value.split("/")):
        return "source must not contain '.' or '..' segments"
    if not _SOURCE.fullmatch(value):
        return "source must use only letters, digits, '.', '_', '~', '-' and '/'"
    return None


def target_problem(value: object) -> str | None:
    """Return why ``value`` is not a safe redirect target, or None if it is.

    One predicate shared by config validation and the renderer's defense in
    depth, so a model built without validation cannot emit a rule.
    """
    if type(value) is not str:
        return "target must be a string"
    if len(value) > MAX_TARGET or not TARGET.fullmatch(value):
        return (
            f"{value[:60]!r} is not a root-relative path: start with '/' and "
            "use letters, digits, '.', '_', '~', '-' and '/' only"
        )
    if value.startswith("//"):
        return "target must not start with '//' (a different host)"
    if any(part in (".", "..") for part in value.split("/")):
        return "target must not contain '.' or '..' segments"
    if value in SOCIALS_PATHS:
        return "target must not be /socials or /socials/ (a redirect loop)"
    return None


class SocialsRedirect(SanitizedModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    # 301 for production; 302 while testing, so a browser does not cache it.
    # The validator below also refuses True, "301" and 301.0.
    status: Literal[301, 302] = 301
    target: str = "/"

    @field_validator("status", mode="before")
    @classmethod
    def _status_is_a_real_int(cls, value: object) -> object:
        if type(value) is not int:
            raise ValueError("status must be the number 301 or 302")
        return value

    @field_validator("target")
    @classmethod
    def _target_is_root_relative(cls, value: str) -> str:
        problem = target_problem(value)
        if problem:
            raise ValueError(problem)
        return value


class BeaconsRedirects(SanitizedModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    status: Literal[301, 302] = 302
    paths: dict[SourcePath, TabSlug] = Field(
        default_factory=dict,
        max_length=1000,
        json_schema_extra={
            "additionalProperties": False,
            "propertyNames": {
                "pattern": _SOURCE.pattern,
                "maxLength": MAX_TARGET,
                "not": {"pattern": _NOT_SOURCE},
            },
        },
    )

    @field_validator("status", mode="before")
    @classmethod
    def _status_is_int(cls, value: object) -> object:
        if type(value) is not int:
            raise ValueError("status must be the number 301 or 302")
        return value

    @field_validator("paths", mode="before")
    @classmethod
    def _paths_are_safe(cls, value: object) -> object:
        if type(value) is not dict:
            raise ValueError("redirects.beacons.paths must be a mapping")
        for source in value:
            problem = source_problem(source)
            if problem:
                raise ValueError(f"redirects.beacons.paths {problem}")
        return value


class Redirects(SanitizedModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    beacons: BeaconsRedirects | None = None
    socials: SocialsRedirect | None = None
    tabs: dict[TabSlug, TabSlug] = Field(default_factory=dict, max_length=1000)
    paths: dict[SourcePath, TabSlug] = Field(
        default_factory=dict,
        max_length=1000,
        # patternProperties alone lets an unmatched key through; these two make
        # the schema refuse the keys source_problem refuses.
        json_schema_extra={
            "additionalProperties": False,
            "propertyNames": {
                "pattern": _SOURCE.pattern,
                "maxLength": MAX_TARGET,
                "not": {"pattern": _NOT_SOURCE},
            },
        },
    )
    kit_alias: SourcePath | None = Field(
        default=None, json_schema_extra={"not": {"pattern": _NOT_SOURCE}}
    )

    @field_validator("paths", mode="before")
    @classmethod
    def _path_sources_are_safe(cls, value: object) -> object:
        if type(value) is not dict:
            raise ValueError("redirects.paths must be a mapping")
        for source in value:
            problem = source_problem(source)
            if problem:
                raise ValueError(f"redirects.paths {problem}")
        return value

    @field_validator("kit_alias", mode="before")
    @classmethod
    def _kit_alias_is_safe(cls, value: object) -> object:
        if value is None:
            return value
        problem = source_problem(value)
        if problem:
            raise ValueError(f"redirects.kit_alias {problem}")
        return value

    @model_validator(mode="after")
    def _sources_do_not_conflict(self) -> Redirects:
        owners: dict[str, str] = {}
        sources = [
            *((f"/{slug}", "redirects.tabs") for slug in self.tabs),
            *((source, "redirects.paths") for source in self.paths),
        ]
        if self.beacons is not None:
            sources.extend(
                (source, "redirects.beacons.paths") for source in self.beacons.paths
            )
        if self.socials is not None:
            sources.append(("/socials", "redirects.socials"))
        if self.kit_alias is not None:
            sources.append((self.kit_alias, "redirects.kit_alias"))
        for source, owner in sources:
            previous = owners.get(source)
            if previous is not None:
                raise ValueError(f"{owner} conflicts with {previous}")
            owners[source] = owner
        return self
