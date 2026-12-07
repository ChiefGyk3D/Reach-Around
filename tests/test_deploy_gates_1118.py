# SPDX-License-Identifier: Apache-2.0
"""Production deploy prerequisites and data-only settings."""

import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
INSTANCE = ROOT / "examples/instance-repo"
PARSER = INSTANCE / "scripts/deploy-settings.py"


def parse(path):
    return subprocess.run(  # noqa: S603 - fixed executable, test fixture
        [sys.executable, str(PARSER), str(path)],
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
        script.index('private_input="$PRIVATE_DIR"') : script.index(
            "# The Worker code must"
        )
    ]
    result = subprocess.run(  # noqa: S603 - fixed shell and test fixture
        ["/bin/bash", "-c", 'fail() { echo "$*" >&2; exit 1; }\n' + validation],
        env={
            "PRIVATE_DIR": str(private),
            "python_bin": sys.executable,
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
        script.index("private_dir_still_valid() {") : script.index(
            "# The Worker code must"
        )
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


def _startup(script, path):
    startup = script[: script.index("dry_run=0")]
    return subprocess.run(  # noqa: S603 - fixed shell, controlled fixture
        [
            "/bin/bash",
            "-c",
            startup
            + '\nprintf "%s\\n" "$python_bin" "$jq_bin" '
            + '"$npx_bin" "$npm_bin" "$doppler_bin"',
        ],
        env={"PATH": path},
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize(
    "path",
    ["", ":/usr/bin", "/usr/bin:", "/usr/bin::/bin", ".:/usr/bin", "relative:/usr/bin"],
)
def test_deploy_rejects_unsafe_path(path):
    script = (INSTANCE / "scripts/deploy-local.sh").read_text()
    result = _startup(script, path)
    assert result.returncode != 0
    assert "PATH must contain only non-empty absolute entries" in result.stderr


def test_deploy_resolves_tools_from_operator_path_and_pins_them(tmp_path):
    tools = tmp_path / "tools"
    tools.mkdir()
    names = ("python3", "jq", "npx", "npm", "doppler")
    for name in names:
        executable = tools / name
        executable.write_text("#!/bin/sh\nexit 0\n")
        executable.chmod(0o755)
    script = (INSTANCE / "scripts/deploy-local.sh").read_text()
    result = _startup(script, str(tools))
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [str(tools / name) for name in names]
    for name in ("python", "jq", "npx", "npm", "doppler"):
        assert f'"${name}_bin"' in script[script.index("dry_run=0") :]
    assert "/usr/bin/python3" not in script
    assert "PATH=/usr/bin:/bin" not in script


def test_path_and_resolution_tests_catch_reverted_fixes(tmp_path):
    script = (INSTANCE / "scripts/deploy-local.sh").read_text()
    start = script.index("# Reject implicit current-directory")
    end = script.index("resolve_tool()")
    reverted = script[:start] + script[end:]
    assert _startup(reverted, "/usr/bin::/bin").returncode == 0
    reverted = script.replace(
        'python_bin="$(resolve_tool python3)"', "python_bin=/usr/bin/python3"
    )
    tools = tmp_path / "tools"
    tools.mkdir()
    for name in ("python3", "jq", "npx", "npm", "doppler"):
        executable = tools / name
        executable.write_text("#!/bin/sh\nexit 0\n")
        executable.chmod(0o755)
    assert _startup(reverted, str(tools)).stdout.splitlines()[0] != str(
        tools / "python3"
    )
