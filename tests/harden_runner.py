# SPDX-License-Identifier: Apache-2.0
"""Use the engine CI pin as the reference for both workflow trees."""

import re
from pathlib import Path

ACTION = "step-security/harden-runner"
CI = Path(__file__).resolve().parents[1] / ".github/workflows/ci.yml"
PIN_LINE = re.compile(
    rf"^[ \t]*(?:- )?uses: ({ACTION}@[0-9a-f]{{40}} # v[0-9]+\.[0-9]+\.[0-9]+)$",
    re.MULTILINE,
)


def reference_pin() -> str:
    match = PIN_LINE.search(CI.read_text(encoding="utf-8"))
    assert match, f"{CI}: expected a harden-runner commit and version comment"
    return match.group(1)


HARDEN_PIN = reference_pin()
HARDEN_RUNNER = HARDEN_PIN.split(" ")[0]
