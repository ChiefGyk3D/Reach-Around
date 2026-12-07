# SPDX-License-Identifier: Apache-2.0
"""Owner-side deal pipeline configuration, without credentials."""

import re
from pathlib import PurePosixPath

from pydantic import ConfigDict, field_validator, model_validator

from reach_around.config.pathlimits import check_path_bytes
from reach_around.config.sanitized import SanitizedModel


class DealsConfig(SanitizedModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    enabled: bool = False
    store_path: str | None = None
    pushover_token_env: str = "PUSHOVER_TOKEN"  # noqa: S105  # Environment variable name, not a secret.
    pushover_user_env: str = "PUSHOVER_USER"

    @field_validator("store_path")
    @classmethod
    def _path(cls, value: str | None) -> str | None:
        if value is None:
            return None
        check_path_bytes(value, "store_path")
        path = PurePosixPath(value)
        if (
            not value
            or not path.is_absolute()
            or ".." in path.parts
            or "\\" in value
            or value.endswith("/")
            or any(ord(char) < 32 or ord(char) == 127 for char in value)
        ):
            raise ValueError("invalid deal store path")
        return value

    @model_validator(mode="after")
    def _enabled_path(self) -> "DealsConfig":
        if self.enabled and self.store_path is None:
            raise ValueError("enabled deals requires store_path")
        return self

    @field_validator("pushover_token_env", "pushover_user_env")
    @classmethod
    def _environment_name(cls, value: str) -> str:
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", value) or re.fullmatch(
            r"[A-Za-z0-9]{30}", value
        ):
            raise ValueError("invalid environment variable name")
        return value
