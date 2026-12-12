# SPDX-License-Identifier: Apache-2.0
"""Both deploy workflows give the budget check every variable it reads (#1196).

The check refuses enforce without a proof of work bot check and counts mint
writes only where minting is reachable, so every invocation of check-budget.ts
must receive BEACON_MODE and BEACON_BOT_CHECK, and the two mint caps. The mint
caps must also be validated and written to the deploy config in both files.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
FILES = ("deploy-worker.yml", "deploy-test.yml")
BUDGET_VARS = (
    "BEACON_MODE",
    "BEACON_BOT_CHECK",
    "MINT_CLAIMS_PER_HOUR",
    "MINT_CLAIMS_PER_SITE_HOUR",
)
CAPS = ("MINT_CLAIMS_PER_HOUR", "MINT_CLAIMS_PER_SITE_HOUR")


def _steps(name: str) -> list[dict[str, Any]]:
    data = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    return [s for job in data["jobs"].values() for s in job.get("steps", [])]


def _budget_steps(steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [s for s in steps if "check-budget.mjs" in str(s.get("run", ""))]


@pytest.mark.parametrize("name", FILES)
def test_every_budget_check_receives_the_variables_it_reads(name: str) -> None:
    found = _budget_steps(_steps(name))
    # the page-view branch and the click-only branch
    assert len(found) == 2, name
    for step in found:
        env = step.get("env", {})
        for var in BUDGET_VARS:
            assert var in env, (name, step["name"], var)


@pytest.mark.parametrize("name", FILES)
@pytest.mark.parametrize("var", CAPS)
def test_mint_caps_are_validated_and_written_to_the_deploy_config(
    name: str, var: str
) -> None:
    steps = [s for s in _steps(name) if var in s.get("env", {})]
    runs = [str(s.get("run", "")) for s in steps]
    msg = f"{var} must be a whole number from 1 to 100000"
    # once in the early configuration check, once when the deploy config is written
    assert sum(msg in r for r in runs) >= 2, name
    assert any(f'a {var} = \\"${var}\\"' in r for r in runs), name


def test_the_guard_bites_on_a_step_missing_a_variable() -> None:
    step = {"name": "x", "run": "node check-budget.mjs", "env": {"BEACON_MODE": "x"}}
    assert [s for s in _budget_steps([step]) if "BEACON_BOT_CHECK" not in s["env"]]
