# SPDX-License-Identifier: Apache-2.0
"""Owner-side AI configuration. Provider prices are supplied by the owner."""

from decimal import Decimal
from typing import Annotated

from pydantic import ConfigDict, Field, StrictBool, StringConstraints

from reach_around.config.sanitized import SanitizedModel
from reach_around.sponsor.ai import AIConfig, Provider

Name = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_-]{1,64}$")]
Money = Annotated[Decimal, Field(ge=0, allow_inf_nan=False)]


class Prices(SanitizedModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    input: Money = Decimal("0")
    output: Money = Decimal("0")


class AIProvider(SanitizedModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    name: Name
    enabled: StrictBool = False
    endpoint: str = ""
    key_env: str = ""
    model: str = ""
    monthly_cap_usd: Money = Decimal("5")
    per_call_cap_usd: Money = Decimal("0.10")
    price_per_mtok: Prices = Prices()

    def policy(self) -> Provider:
        return Provider(
            self.name,
            self.price_per_mtok.input,
            self.price_per_mtok.output,
            self.monthly_cap_usd,
            self.per_call_cap_usd,
        )


class LocalAI(SanitizedModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    enabled: StrictBool = False
    endpoint: str = "http://localhost:11434/v1"
    model: str = ""


class AISettings(SanitizedModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    enabled: StrictBool = False
    allow_gated_to_hosted: StrictBool = False
    local: LocalAI = LocalAI()
    max_output_tokens: int = Field(default=512, ge=1, le=4096)
    providers: tuple[AIProvider, ...] = ()

    def policy(self) -> AIConfig:
        return AIConfig(
            enabled=self.enabled, allow_gated_to_hosted=self.allow_gated_to_hosted
        )
