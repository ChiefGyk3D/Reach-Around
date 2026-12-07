# SPDX-License-Identifier: Apache-2.0
"""Production deploy prerequisites and data-only settings."""

import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
INSTANCE = ROOT / "examples/instance-repo"
PARSER = INSTANCE / "scripts/deploy-settings.py"


@pytest.fixture
def tools_base() -> Iterator[Path]:
    base = Path(tempfile.mkdtemp(prefix=".pytest-tools-", dir=ROOT))
    base.chmod(0o755)
    try:
        yield base
    finally:
        shutil.rmtree(base)


def _engine_entry(engine: Path) -> None:
    src = engine / "worker" / "src"
    src.mkdir(parents=True)
    for directory in (engine, engine / "worker", src):
        directory.chmod(0o755)
    entry = src / "index.ts"
    entry.write_text("export {};\n", encoding="utf-8")
    entry.chmod(0o644)


def test_missing_worker_entry_reports_clear_error(tmp_path: Path) -> None:
    engine = tmp_path / "engine"
    _engine_entry(engine)
    (engine / "worker" / "src" / "index.ts").unlink()
    script = (INSTANCE / "scripts/deploy-local.sh").read_text()
    code = script.split("<<'PYCODE'\n", 1)[1].split("\nPYCODE", 1)[0]
    # Isolate engine validation from host ancestor ownership and permissions.
    code = code.replace(
        "mode, *args = sys.argv[1:]",
        "chain = lambda *a, **k: None\nmode, *args = sys.argv[1:]",
    )
    result = subprocess.run(  # noqa: S603 - fixed interpreter and repository script
        [sys.executable, "-c", code, "engine", str(engine)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "ENGINE_DIR worker entry component missing or invalid:" in result.stderr
    assert "worker/src/index.ts" in result.stderr


def parse(path: Path) -> subprocess.CompletedProcess[str]:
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
def test_settings_rejects_shell_and_unknown(tmp_path: Path, line: str) -> None:
    path = tmp_path / "settings"
    path.write_text(line + "\n")
    path.chmod(0o600)
    assert parse(path).returncode != 0


def test_settings_accepts_clean_and_rejects_modes_and_symlinks(tmp_path: Path) -> None:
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


@pytest.mark.parametrize(
    ("value", "accepted"),
    [("true", True), ("false", False), ("TRUE", False), ("", False)],
)
def test_settings_quiet_confirmation(
    tmp_path: Path, value: str, accepted: bool
) -> None:
    path = tmp_path / "settings"
    path.write_text(f"QUIET_CONFIRMED={value}\n")
    path.chmod(0o600)
    result = parse(path)
    assert (result.returncode == 0) is accepted
    if accepted:
        assert result.stdout == "QUIET_CONFIRMED=true\n"


@pytest.mark.parametrize(
    ("config", "quiet", "accepted"),
    [
        ("prd", "", False),
        ("prd", "false", False),
        ("prd", "TRUE", False),
        ("prd", "true", True),
        ("dev", "", True),
    ],
)
def test_local_quiet_gate(config: str, quiet: str, accepted: bool) -> None:
    script = (INSTANCE / "scripts/deploy-local.sh").read_text()
    gate = script[script.index('if [ "$DOPPLER_CONFIG" != dev ]; then') :]
    gate = gate[: gate.index("\nfi") + len("\nfi")]
    result = subprocess.run(  # noqa: S603 - fixed shell and extracted gate
        ["/bin/bash", "-c", 'fail() { echo "$*" >&2; exit 1; }\n' + gate],
        env={
            "DOPPLER_CONFIG": config,
            "BACKUP_EVIDENCE": "backup-123",
            "QUIET_CONFIRMED": quiet,
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert (result.returncode == 0) is accepted
    if not accepted:
        assert "request-handling kill switches" in result.stderr


def test_settings_rejects_wrong_owner(tmp_path: Path) -> None:
    import importlib.util

    spec = importlib.util.spec_from_file_location("deploy_settings", PARSER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    path = tmp_path / "settings"
    path.write_text("ENGINE_DIR=/safe\n")
    path.chmod(0o600)
    real_fstat = os.fstat

    def wrong_file_owner(fd: int) -> os.stat_result:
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


def test_private_dir_symlink_is_rejected(tmp_path: Path, tools_base: Path) -> None:
    engine = tmp_path / "engine"
    _engine_entry(engine)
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
        env={"PATH": f"{_trusted_tools(tools_base)}:/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "PRIVATE_DIR component" in result.stderr
    assert ": symlink" in result.stderr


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
def test_production_gate_behavior(evidence: str, quiet: str, expected: int) -> None:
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


def test_production_workflow_gates() -> None:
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


def test_non_dev_requires_backup_evidence(tmp_path: Path, tools_base: Path) -> None:
    engine = tmp_path / "engine"
    _engine_entry(engine)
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
        env={"PATH": f"{_trusted_tools(tools_base)}:/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert "non-dev deploy requires a valid backup" in result.stderr


def test_private_dir_rejects_writable_parent(tmp_path: Path) -> None:
    private = tmp_path / "writable" / "private"
    private.mkdir(parents=True)
    private.parent.chmod(0o777)
    script = (INSTANCE / "scripts/deploy-local.sh").read_text()
    validation = script[
        script.index('private_input="$PRIVATE_DIR"') : script.index(
            "# The Worker code must"
        )
    ]
    helper = script[
        script.index("check_trust() {") : script.index('operator_path="$(check_trust')
    ]
    result = subprocess.run(  # noqa: S603 - fixed shell and test fixture
        [
            "/bin/bash",
            "-c",
            'fail() { echo "$*" >&2; exit 1; }\n' + helper + validation,
        ],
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
    assert "world-writable" in result.stderr


def test_private_dir_detects_replacement(tmp_path: Path) -> None:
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


def _startup(script: str, path: str) -> subprocess.CompletedProcess[str]:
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
def test_deploy_rejects_unsafe_path(path: str) -> None:
    script = (INSTANCE / "scripts/deploy-local.sh").read_text()
    result = _startup(script, path)
    assert result.returncode != 0
    assert "PATH must contain only non-empty absolute entries" in result.stderr


def _trusted_tools(tools_base: Path) -> Path:
    tools = tools_base / "tools"
    tools.mkdir(mode=0o755)
    tools.chmod(0o755)
    for name in ("jq", "npx", "npm", "doppler", "node"):
        executable = tools / name
        executable.write_text("#!/bin/sh\nexit 0\n")
        executable.chmod(0o755)
    return tools


def test_deploy_resolves_tools_from_operator_path_and_pins_them(
    tools_base: Path,
) -> None:
    tools = _trusted_tools(tools_base)
    script = (INSTANCE / "scripts/deploy-local.sh").read_text()
    result = _startup(script, str(tools))
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[1:] == [
        str(tools / n) for n in ("jq", "npx", "npm", "doppler")
    ]
    assert 'PATH="$child_path" "$doppler_bin"' in script
    assert 'child_path="$child_path:/usr/bin:/bin"' in script


def test_writable_search_directories_rejected(tools_base: Path) -> None:
    tools = _trusted_tools(tools_base)
    script = (INSTANCE / "scripts/deploy-local.sh").read_text()
    for mode in (0o777, 0o757):
        tools.chmod(mode)
        result = _startup(script, str(tools))
        assert result.returncode != 0
        assert str(tools) in result.stderr


def test_symlinked_tool_in_writable_directory_rejected(tools_base: Path) -> None:
    tools = _trusted_tools(tools_base)
    target = tools_base / "writable"
    target.mkdir(mode=0o700)
    executable = target / "node"
    executable.write_text("#!/bin/sh\nexit 0\n")
    executable.chmod(0o700)
    target.chmod(0o777)
    (tools / "node").unlink()
    (tools / "node").symlink_to(executable)
    result = _startup((INSTANCE / "scripts/deploy-local.sh").read_text(), str(tools))
    assert result.returncode != 0
    assert str(target) in result.stderr


def test_system_commands_are_pinned() -> None:
    import re

    script = (INSTANCE / "scripts/deploy-local.sh").read_text()
    body = script[script.index("dry_run=0") :]
    assert not re.search(
        r"(?m)(?:^\s*|\|\s*|\$\(|< <\()"
        r"(?:git|rm|realpath|stat|sed|grep|readlink|python3)\s",
        body,
    )
    for variable in ("GIT", "REALPATH", "STAT", "SED", "GREP"):
        assert f'"${variable}"' in body


def test_deploy_skips_missing_and_non_directory_path_entries(tools_base: Path) -> None:
    tools = _trusted_tools(tools_base)
    missing = tools_base / "missing"
    ordinary_file = tools_base / "ordinary-file"
    ordinary_file.write_text("not a directory")
    script = (INSTANCE / "scripts/deploy-local.sh").read_text()
    result = _startup(script, f"{missing}:{ordinary_file}:{tools}")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[1:] == [
        str(tools / name) for name in ("jq", "npx", "npm", "doppler")
    ]


def test_private_sticky_ancestor_policy(tmp_path: Path) -> None:
    ancestor = tmp_path / "sticky"
    child = ancestor / "child"
    private = child / "private"
    private.mkdir(parents=True)
    for directory in (ancestor, child, private):
        directory.chmod(0o700)
    script = (INSTANCE / "scripts/deploy-local.sh").read_text()
    code = script.split("<<'PYCODE'\n", 1)[1].split("\nPYCODE", 1)[0]
    harness = """
import os, sys
real_lstat = os.lstat
root, ancestor, child, foreign = sys.argv[1:5]
def fake_lstat(path):
    info = real_lstat(path)
    fields = list(info)
    if not str(path).startswith(root) or str(path) == ancestor:
        fields[4] = 0
    if foreign == 'ancestor' and str(path) == ancestor:
        fields[4] = 123456789
    if foreign == 'yes' and str(path) == child:
        fields[4] = 123456789
    return os.stat_result(fields)
os.lstat = fake_lstat
sys.argv = ['check', 'private', root + '/sticky/child/private', '/', '/']
"""
    # Use disjoint existing directories for the overlap check.
    harness = harness.replace(
        "root + '/sticky/child/private', '/', '/'",
        "root + '/sticky/child/private', root + '/other', root + '/other'",
    )
    (tmp_path / "other").mkdir(mode=0o700)

    def run(foreign: str = "no") -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # noqa: S603 - fixed interpreter and test code
            [
                sys.executable,
                "-c",
                harness + code,
                str(tmp_path),
                str(ancestor),
                str(child),
                foreign,
            ],
            capture_output=True,
            text=True,
            check=False,
        )

    ancestor.chmod(0o1777)
    assert run().returncode == 0, run().stderr
    ancestor.chmod(0o777)
    assert run().returncode != 0
    ancestor.chmod(0o1777)
    assert run("ancestor").returncode != 0
    assert run("yes").returncode != 0
    child.chmod(0o777)
    assert run().returncode != 0
    child.chmod(0o700)
    # PATH entries remain strict, even for root-owned sticky directories.
    path_harness = """
import os, sys
real_stat = os.stat
def fake_stat(path, *args, **kwargs):
    info = real_stat(path, *args, **kwargs)
    fields = list(info)
    fields[4] = 0
    return os.stat_result(fields)
os.stat = fake_stat
sys.argv = ['check', 'path', sys.argv[1]]
"""
    result = subprocess.run(  # noqa: S603 - fixed interpreter and test code
        [sys.executable, "-c", path_harness + code, str(ancestor)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "world-writable" in result.stderr


@pytest.mark.parametrize("kind", ["path", "engine"])
@pytest.mark.parametrize("mode", [0o777, 0o1777, 0o757])
def test_strict_chain_rejects_writable_ancestor(
    tmp_path: Path, kind: str, mode: int
) -> None:
    ancestor = tmp_path / "ancestor"
    target = ancestor / "target"
    (target / "worker" / "src").mkdir(parents=True, mode=0o755)
    (target / "worker" / "src" / "index.ts").write_text("export {}")
    for item in (ancestor, target, target / "worker", target / "worker" / "src"):
        item.chmod(0o755)
    (target / "worker" / "src" / "index.ts").chmod(0o644)
    ancestor.chmod(mode)
    script = (INSTANCE / "scripts/deploy-local.sh").read_text()
    code = script.split("<<'PYCODE'\n", 1)[1].split("\nPYCODE", 1)[0]
    harness = """
import os, sys
real_lstat = os.lstat
root = sys.argv[1]
def fake_lstat(path):
    info = real_lstat(path)
    if not str(path).startswith(root):
        fields = list(info)
        fields[4] = 0
        return os.stat_result(fields)
    return info
os.lstat = fake_lstat
sys.argv = ['check', sys.argv[2], sys.argv[3]]
"""
    result = subprocess.run(  # noqa: S603 - fixed interpreter and fixture
        [sys.executable, "-c", harness + code, str(tmp_path), kind, str(target)],
        env={"PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert str(ancestor) in result.stderr
