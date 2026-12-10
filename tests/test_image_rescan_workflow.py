# SPDX-License-Identifier: Apache-2.0
"""Guard the scheduled, report-only published image rescan."""

from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"


def load(name: str) -> dict[Any, Any]:
    data = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def test_rescan_schedule_permissions_and_inputs() -> None:
    workflow = load("image-rescan.yml")
    triggers = workflow[True] if True in workflow else workflow["on"]
    assert set(triggers) == {"schedule", "workflow_dispatch"}
    assert triggers["schedule"] == [{"cron": "41 5 * * 1"}]
    assert workflow["permissions"] == {"contents": "read"}
    assert workflow["concurrency"] == {
        "group": "${{ github.workflow }}",
        "cancel-in-progress": False,
    }
    assert list(workflow["jobs"]) == ["rescan"]
    job = workflow["jobs"]["rescan"]
    assert job["permissions"] == {"contents": "read", "packages": "read"}
    assert "secrets" not in job
    inputs = job["with"]
    assert inputs["image"] == "ghcr.io/chiefgyk3d/reach-around:latest"
    assert inputs["rescan"] is True
    assert inputs["rescan-severity"] == "UNKNOWN,LOW,MEDIUM,HIGH,CRITICAL"
    assert inputs["rescan-exit-code"] == "0"
    assert "rescan-ignore-advisories" not in inputs
    release = load("release.yml")["jobs"]["verify"]
    assert inputs["identity-regexp"] == release["with"]["identity-regexp"]
    assert inputs["test-command"] == release["with"]["test-command"]
    assert job["uses"] == release["uses"]
