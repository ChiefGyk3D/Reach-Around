# SPDX-License-Identifier: Apache-2.0
"""Owner-side deal pipeline configuration, without credentials."""

import re
from pathlib import PurePosixPath

from pydantic import ConfigDict, field_validator

from reach_around.config.pathlimits import check_path_bytes
from reach_around.config.sanitized import SanitizedModel


class DealsConfig(SanitizedModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    enabled: bool = False
    store_path: str = ".deals/deals.sqlite3"
    pushover_token_env: str = "PUSHOVER_TOKEN"  # noqa: S105  # Environment variable name, not a secret.
    pushover_user_env: str = "PUSHOVER_USER"

    @field_validator("store_path")
    @classmethod
    def _path(cls, value: str) -> str:
        check_path_bytes(value, "store_path")
        path = PurePosixPath(value)
        if (
            not value
            or path.is_absolute()
            or ".." in path.parts
            or "\\" in value
            or any(
                part in {"public", "dist", "site", "assets", "gated"}
                for part in path.parts
            )
        ):
            raise ValueError("invalid deal store path")
        return value

    @field_validator("pushover_token_env", "pushover_user_env")
    @classmethod
    def _environment_name(cls, value: str) -> str:
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", value) or re.fullmatch(
            r"[A-Za-z0-9]{30}", value
        ):
            raise ValueError("invalid environment variable name")
        return value
