# SPDX-License-Identifier: Apache-2.0
"""Production deploy prerequisites and data-only settings."""

import os
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
INSTANCE = ROOT / "examples/instance-repo"
PARSER = INSTANCE / "scripts/deploy-settings.py"


def parse(path):
    return subprocess.run(  # noqa: S603 - fixed executable, test fixture
        ["/usr/bin/python3", str(PARSER), str(path)],
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize(
    "line",
    [
        "ENGINE_DIR=$(touch /tmp/nope)",
        "ENGINE_DIR=`id`",
        "ENGINE_DIR=$HOME",
        "UNKNOWN=value",
    ],
)
def test_settings_rejects_shell_and_unknown(tmp_path, line):
    path = tmp_path / "settings"
    path.write_text(line + "\n")
    path.chmod(0o600)
    assert parse(path).returncode != 0


def test_settings_accepts_clean_and_rejects_modes_and_symlinks(tmp_path):
    path = tmp_path / "settings"
    path.write_text("ENGINE_DIR=/safe/path\nBACKUP_EVIDENCE=backup-123\n")
    path.chmod(0o600)
    assert parse(path).returncode == 0
    for mode in (0o620, 0o602):
        path.chmod(mode)
        assert parse(path).returncode != 0
    path.chmod(0o600)
    link = tmp_path / "link"
    link.symlink_to(path)
    assert parse(link).returncode != 0


def test_settings_rejects_wrong_owner(tmp_path):
    import importlib.util

    spec = importlib.util.spec_from_file_location("deploy_settings", PARSER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    path = tmp_path / "settings"
    path.write_text("ENGINE_DIR=/safe\n")
    path.chmod(0o600)
    real_fstat = os.fstat

    def wrong_file_owner(fd):
        info = real_fstat(fd)
        if info.st_ino == path.stat().st_ino and info.st_dev == path.stat().st_dev:
            fields = list(info)
            fields[4] = os.getuid() + 1
            return os.stat_result(fields)
        return info

    with (
        patch.object(module.os, "fstat", side_effect=wrong_file_owner),
        patch.object(module.sys, "argv", [str(PARSER), str(path)]),
        pytest.raises(ValueError, match="user-owned"),
    ):
        module.main()


def test_private_dir_symlink_is_rejected(tmp_path):
    engine = tmp_path / "engine"
    (engine / "worker").mkdir(parents=True)
    link = tmp_path / "private"
    link.symlink_to(engine / "worker", target_is_directory=True)
    settings = tmp_path / "settings"
    settings.write_text(
        f"ENGINE_DIR={engine}\nPRIVATE_DIR={link}\n"
        f"CLOUDFLARE_ACCOUNT_ID={'0' * 32}\nPAGES_PROJECT=x\n"
        f"D1_DATABASE_ID={'0' * 36}\nRATELIMIT_NAMESPACE_ID=1\n"
        "SITE_HOST=example.test\nDOPPLER_PROJECT=x\n"
    )
    settings.chmod(0o600)
    result = subprocess.run(  # noqa: S603 - fixed executable, test fixture
        [
            "/bin/bash",
            str(INSTANCE / "scripts/deploy-local.sh"),
            "--dry-run",
            str(settings),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "PRIVATE_DIR contains a symlink" in result.stderr


@pytest.mark.parametrize(
    ("evidence", "quiet", "expected"),
    [
        ("backup-123", "true", 0),
        ("short", "true", 1),
        ("bad/value1", "true", 1),
        ("a" * 129, "true", 1),
        ("backup-123", "false", 1),
    ],
)
def test_production_gate_behavior(evidence, quiet, expected):
    workflow = yaml.safe_load((INSTANCE / ".github/workflows/deploy.yml").read_text())
    script = workflow["jobs"]["production-gate"]["steps"][0]["run"]
    result = subprocess.run(  # noqa: S603 - fixed executable and workflow script
        ["/bin/bash", "-c", script],
        env={"BACKUP_EVIDENCE": evidence, "QUIET_CONFIRMED": quiet},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == expected
    assert evidence not in result.stdout + result.stderr


def test_production_workflow_gates():
    workflow = yaml.safe_load((INSTANCE / ".github/workflows/deploy.yml").read_text())
    inputs = workflow.get("on", workflow.get(True))["workflow_dispatch"]["inputs"]
    assert inputs["backup_evidence"]["type"] == "string"
    assert inputs["quiet_confirmed"]["type"] == "boolean"
    jobs = workflow["jobs"]
    gate = jobs["production-gate"]
    step = gate["steps"][0]
    assert "^[A-Za-z0-9._-]{8,128}$" in step["run"]
    assert '"$QUIET_CONFIRMED" == true' in step["run"]
    for name, job in jobs.items():
        if name.endswith("-production"):
            assert "production-gate" in job["needs"]


def test_non_dev_requires_backup_evidence(tmp_path):
    engine = tmp_path / "engine"
    (engine / "worker").mkdir(parents=True)
    settings = tmp_path / "settings"
    settings.write_text(
        f"ENGINE_DIR={engine}\nPRIVATE_DIR={tmp_path / 'private'}\n"
        f"CLOUDFLARE_ACCOUNT_ID={'0' * 32}\nPAGES_PROJECT=x\n"
        f"D1_DATABASE_ID={'0' * 36}\nRATELIMIT_NAMESPACE_ID=1\n"
        "SITE_HOST=example.test\nDOPPLER_PROJECT=x\nDOPPLER_CONFIG=prod\n"
    )
    settings.chmod(0o600)
    result = subprocess.run(  # noqa: S603 - fixed shell and test fixture
        [
            "/bin/bash",
            str(INSTANCE / "scripts/deploy-local.sh"),
            "--dry-run",
            str(settings),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert "non-dev deploy requires a valid backup" in result.stderr


def test_private_dir_rejects_writable_parent(tmp_path):
    private = tmp_path / "writable" / "private"
    private.mkdir(parents=True)
    private.parent.chmod(0o777)
    script = (INSTANCE / "scripts/deploy-local.sh").read_text()
    validation = script[
        script.index('private_input="$PRIVATE_DIR"') : script.index("command -v jq")
    ]
    result = subprocess.run(  # noqa: S603 - fixed shell and test fixture
        ["/bin/bash", "-c", 'fail() { echo "$*" >&2; exit 1; }\n' + validation],
        env={
            "PRIVATE_DIR": str(private),
            "instance_dir": "/nonexistent",
            "ENGINE_DIR": "/nonexistent",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert "group- or world-writable" in result.stderr


def test_private_dir_detects_replacement(tmp_path):
    private = tmp_path / "private"
    private.mkdir()
    other = tmp_path / "other"
    other.mkdir()
    script = (INSTANCE / "scripts/deploy-local.sh").read_text()
    function = script[
        script.index("private_dir_still_valid() {") : script.index("command -v jq")
    ]
    result = subprocess.run(  # noqa: S603 - fixed shell and test fixture
        [
            "/bin/bash",
            "-c",
            'fail() { echo "$*" >&2; exit 1; }\n'
            + function
            + '\nmv "$private_input" "$private_input.old"\n'
            + 'ln -s "$other" "$private_input"\nprivate_dir_still_valid',
        ],
        env={
            "private_input": str(private),
            "PRIVATE_DIR": str(private),
            "private_identity": f"{private.stat().st_dev}:{private.stat().st_ino}",
            "other": str(other),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "PRIVATE_DIR changed" in result.stderr
