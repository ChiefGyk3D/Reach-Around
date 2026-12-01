# SPDX-License-Identifier: Apache-2.0
"""The ``theme`` section of the site config.

Every value is checked by the validators in ``reach_around.site.theme`` when
the config loads, so a hostile value is refused with its key path before any
CSS is written. The defaults match the packaged stylesheet exactly: a config
with no ``theme`` builds the same look as before.
"""

from __future__ import annotations

from typing import Literal

from pydantic import ConfigDict, Field, field_validator, model_validator

from reach_around.config.sanitized import SanitizedModel
from reach_around.site.theme import (
    COLOR_KEYS,
    DEFAULT_COLUMN_WIDTH,
    FONT_FILE_EXTENSIONS,
    MAX_BACKGROUND_DIM,
    MAX_MASCOT_OPACITY,
    check_background,
    check_color,
    check_font,
    check_image_path,
    check_length,
    check_license_path,
    check_mascot_opacity,
    check_mascot_position,
    check_mascot_size,
)


class _Model(SanitizedModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class FontStack(_Model):
    """System font stacks or font files that ship with the instance."""

    body: str | None = None
    heading: str | None = None
    # A license or notice text published beside the font files (for example
    # the OFL.txt that ships with the font).
    license: str | None = None

    @field_validator("body", "heading")
    @classmethod
    def _font_is_local(cls, value: str | None) -> str | None:
        return None if value is None else check_font(value)

    @field_validator("license")
    @classmethod
    def _license_is_local(cls, value: str | None) -> str | None:
        return None if value is None else check_license_path(value)

    @model_validator(mode="after")
    def _license_needs_a_font_file(self) -> FontStack:
        if self.license is not None and not any(
            font is not None and font.lower().endswith(FONT_FILE_EXTENSIONS)
            for font in (self.body, self.heading)
        ):
            raise ValueError(
                "fonts.license needs a custom font file in fonts.body or "
                "fonts.heading to travel with"
            )
        return self


FrameLevel = Literal["none", "minimal", "faithful"]


class FrameClasses(_Model):
    """Per-class frame level (theme.frame_classes). Unset keeps the default.

    featured: the featured link. cta: big primary buttons. link: ordinary
    links. platform: platform links. head: section headers. tab: tabs. hero:
    profile card and kit header. tile: platform chips. stat: the audience
    total. card: crypto and email cards and the audience table. ctl: header
    social icons. chip: small chips. field: inputs. foot: the footer. bar: the
    cookie notice.
    """

    featured: FrameLevel | None = None
    cta: FrameLevel | None = None
    link: FrameLevel | None = None
    platform: FrameLevel | None = None
    head: FrameLevel | None = None
    tab: FrameLevel | None = None
    hero: FrameLevel | None = None
    tile: FrameLevel | None = None
    stat: FrameLevel | None = None
    card: FrameLevel | None = None
    ctl: FrameLevel | None = None
    chip: FrameLevel | None = None
    field: FrameLevel | None = None
    foot: FrameLevel | None = None
    bar: FrameLevel | None = None


class Theme(_Model):
    colors: dict[str, str] = Field(default_factory=dict)
    fonts: FontStack = FontStack()
    background: str | None = None
    mascot: str | None = None
    background_dim: float = Field(
        default=0.0,
        ge=0.0,
        le=MAX_BACKGROUND_DIM,
        allow_inf_nan=False,
        strict=True,  # a plain number only: no "0.5" string, no true/false
    )
    # Optional tuning of the mascot layer; unset leaves the stylesheet's own
    # opacity, size and position. The opacity range is published in the schema;
    # size and position stay plain strings there because their rules (a numeric
    # 1rem to 200rem range, term order for two-term positions) cannot be
    # written as an exact pattern. The validators below enforce them.
    mascot_opacity: float | None = Field(
        default=None,
        ge=0.0,
        le=MAX_MASCOT_OPACITY,
        allow_inf_nan=False,
        strict=True,
    )
    mascot_size: str | None = None
    mascot_position: str | None = None
    column_width: str = DEFAULT_COLUMN_WIDTH
    radius: str = "0.5rem"
    button_style: Literal["pill", "rounded", "square"] = "rounded"
    mode: Literal["auto", "light", "dark"] = "auto"
    # Optional border frames (docs/customizing.md, "Border frames"): the
    # strongest level the build may use. "none" (the default) writes no frame
    # markup and does not load the frame stylesheet. l1 is an alias of minimal;
    # l2 and l3 are aliases of faithful.
    frame: Literal["none", "minimal", "faithful", "l1", "l2", "l3"] = "none"
    # Per-class override of the default placement (theme.frame must be on).
    frame_classes: FrameClasses | None = None
    # Deprecated and ignored: the frame art is static now (no light show, no
    # glow). Still accepted so an older config validates.
    frame_motion: Literal["none", "live"] = "none"
    frame_l3_max: int = Field(
        default=1,
        ge=1,
        le=64,
        description="Deprecated and ignored: there is no L3 glow frame any more.",
    )

    @field_validator("colors")
    @classmethod
    def _known_colors(cls, value: dict[str, str]) -> dict[str, str]:
        for key, color in value.items():
            if key not in COLOR_KEYS:
                raise ValueError(
                    f"unknown color {key[:40]!r}; use one of {', '.join(COLOR_KEYS)}"
                )
            try:
                check_color(color)
            except ValueError as exc:
                raise ValueError(f"{key}: {exc}") from None
        return value

    @field_validator("background")
    @classmethod
    def _background_is_safe(cls, value: str | None) -> str | None:
        return None if value is None else check_background(value)

    @field_validator("mascot")
    @classmethod
    def _mascot_is_local(cls, value: str | None) -> str | None:
        return None if value is None else check_image_path(value)

    @field_validator("mascot_opacity")
    @classmethod
    def _mascot_opacity_in_range(cls, value: float | None) -> float | None:
        return None if value is None else check_mascot_opacity(value)

    @field_validator("mascot_size")
    @classmethod
    def _mascot_size_is_safe(cls, value: str | None) -> str | None:
        return None if value is None else check_mascot_size(value)

    @field_validator("mascot_position")
    @classmethod
    def _mascot_position_is_safe(cls, value: str | None) -> str | None:
        return None if value is None else check_mascot_position(value)

    @field_validator("column_width", "radius")
    @classmethod
    def _is_a_length(cls, value: str) -> str:
        return check_length(value)
