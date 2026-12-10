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
    assert list(workflow["jobs"]) == ["resolve", "rescan"]
    resolve = workflow["jobs"]["resolve"]
    assert resolve["name"] == "Newest release image"
    assert resolve["runs-on"] == "ubuntu-24.04"
    assert resolve["timeout-minutes"] == 5
    assert resolve["permissions"] == {"contents": "read"}
    assert resolve["outputs"] == {"image": "${{ steps.newest.outputs.image }}"}
    checkout, newest = resolve["steps"]
    assert checkout == load("release.yml")["jobs"]["check-version"]["steps"][0]
    assert newest["id"] == "newest"
    assert newest["env"] == {
        "REPO_URL": "${{ github.server_url }}/${{ github.repository }}"
    }
    assert "${{" not in newest["run"]
    assert all(
        value != "write"
        for item in [workflow, *workflow["jobs"].values()]
        for value in item.get("permissions", {}).values()
    )
    job = workflow["jobs"]["rescan"]
    assert job["needs"] == ["resolve"]
    assert job["permissions"] == {"contents": "read", "packages": "read"}
    assert "secrets" not in job
    inputs = job["with"]
    assert inputs["image"] == "${{ needs.resolve.outputs.image }}"
    assert inputs["rescan"] is True
    assert inputs["rescan-severity"] == "UNKNOWN,LOW,MEDIUM,HIGH,CRITICAL"
    assert inputs["rescan-exit-code"] == "0"
    assert "rescan-ignore-advisories" not in inputs
    release = load("release.yml")["jobs"]["verify"]
    assert inputs["identity-regexp"] == release["with"]["identity-regexp"]
    assert inputs["test-command"] == release["with"]["test-command"]
    assert job["uses"] == release["uses"]
