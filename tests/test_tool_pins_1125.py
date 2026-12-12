# SPDX-License-Identifier: Apache-2.0
"""Local deploy: tool shims are pinned by content digest (#1125)."""

import hashlib
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from unittest.mock import patch

import pytest

INSTANCE = Path(__file__).resolve().parents[1] / "examples/instance-repo"
PINS = INSTANCE / "scripts/tool-pins.py"
NAMES = ("jq", "npx")


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _tools(tmp_path: Path) -> dict[str, Path]:
    tools = {}
    for name in NAMES:
        path = tmp_path / name
        path.write_text(f"#!/bin/sh\necho {name}\n")
        path.chmod(0o755)
        tools[name] = path
    return tools


def _verify(pin_file: Path, tools: dict[str, Path]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed interpreter and repository script
        [
            sys.executable,
            "-I",
            str(PINS),
            "verify",
            str(pin_file),
            *[f"{n}={p}" for n, p in tools.items()],
        ],
        capture_output=True,
        text=True,
        check=False,
    )


def _pin_file(tmp_path: Path, tools: dict[str, Path], skip: str = "") -> Path:
    pin_file = tmp_path / "tool-pins.sha256"
    pin_file.write_text(
        "".join(f"{_digest(p)}  {n}\n" for n, p in tools.items() if n != skip)
    )
    pin_file.chmod(0o644)
    return pin_file


def test_matching_digests_pass(tmp_path: Path) -> None:
    tools = _tools(tmp_path)
    result = _verify(_pin_file(tmp_path, tools), tools)
    assert result.returncode == 0, result.stderr


def test_mismatch_fails_closed(tmp_path: Path) -> None:
    tools = _tools(tmp_path)
    pin_file = _pin_file(tmp_path, tools)
    pin_file.write_text(pin_file.read_text().replace(_digest(tools["jq"]), "0" * 64))
    result = _verify(pin_file, tools)
    assert result.returncode != 0
    assert "digest mismatch: jq" in result.stderr


def test_missing_pin_fails_closed(tmp_path: Path) -> None:
    tools = _tools(tmp_path)
    result = _verify(_pin_file(tmp_path, tools, skip="npx"), tools)
    assert result.returncode != 0
    assert "no pinned digest for npx" in result.stderr


def test_missing_pin_file_fails_closed(tmp_path: Path) -> None:
    tools = _tools(tmp_path)
    result = _verify(tmp_path / "absent.sha256", tools)
    assert result.returncode != 0
    assert "cannot read pin file" in result.stderr


def test_a_changed_shim_fails_closed(tmp_path: Path) -> None:
    tools = _tools(tmp_path)
    pin_file = _pin_file(tmp_path, tools)
    assert _verify(pin_file, tools).returncode == 0
    tools["npx"].write_text("#!/bin/sh\necho changed\n")
    result = _verify(pin_file, tools)
    assert result.returncode != 0
    assert "digest mismatch: npx" in result.stderr


def test_malformed_and_duplicate_pins_fail_closed(tmp_path: Path) -> None:
    tools = _tools(tmp_path)
    good = _pin_file(tmp_path, tools).read_text()
    for text in ("garbage\n", good + good, f"{'A' * 64}  jq\n" + good):
        pin_file = tmp_path / "bad.sha256"
        pin_file.write_text(text)
        pin_file.chmod(0o644)
        assert _verify(pin_file, tools).returncode != 0


def test_record_prints_pin_lines_that_then_verify(tmp_path: Path) -> None:
    tools = _tools(tmp_path)
    out = subprocess.run(  # noqa: S603 - fixed interpreter and repository script
        [
            sys.executable,
            "-I",
            str(PINS),
            "record",
            *[f"{n}={p}" for n, p in tools.items()],
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert out.returncode == 0
    pin_file = tmp_path / "recorded.sha256"
    pin_file.write_text(out.stdout)
    pin_file.chmod(0o644)
    assert _verify(pin_file, tools).returncode == 0


def test_deploy_local_runs_the_check_before_the_first_tool() -> None:
    script = (INSTANCE / "scripts/deploy-local.sh").read_text()
    call = script.index('tool-pins.py" verify')
    assert call < script.index('"$jq_bin" -er')
    assert "tool-pins.sha256" in script
    assert "||\n  fail" in script[call : call + 400]


def _pins_ok(tmp_path: Path) -> tuple[Path, dict[str, Path]]:
    tools = _tools(tmp_path)
    return _pin_file(tmp_path, tools), tools


def test_pin_file_symlink_is_refused(tmp_path: Path) -> None:
    pin_file, tools = _pins_ok(tmp_path)
    link = tmp_path / "link.sha256"
    link.symlink_to(pin_file)
    result = _verify(link, tools)
    assert result.returncode != 0
    assert "cannot read pin file" in result.stderr


def test_pin_file_fifo_is_refused_without_blocking(tmp_path: Path) -> None:
    _, tools = _pins_ok(tmp_path)
    fifo = tmp_path / "fifo.sha256"
    os.mkfifo(fifo)
    result = subprocess.run(  # noqa: S603 - fixed interpreter and repository script
        [sys.executable, "-I", str(PINS), "verify", str(fifo), f"jq={tools['jq']}"],
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )
    assert result.returncode != 0
    assert "not a regular file" in result.stderr


def test_pin_file_group_or_world_writable_is_refused(tmp_path: Path) -> None:
    pin_file, tools = _pins_ok(tmp_path)
    for mode in (0o664, 0o646):
        pin_file.chmod(mode)
        result = _verify(pin_file, tools)
        assert result.returncode != 0
        assert "writable" in result.stderr
    pin_file.chmod(0o644)
    assert _verify(pin_file, tools).returncode == 0


def test_pin_file_owned_by_another_user_is_refused(tmp_path: Path) -> None:
    pin_file, tools = _pins_ok(tmp_path)
    module = _load_module()
    with patch.object(module.os, "geteuid", return_value=os.geteuid() + 1):
        with pytest.raises(ValueError, match="owned by"):
            module.load(str(pin_file))
    assert tools


def _load_module() -> ModuleType:
    import importlib.util

    spec = importlib.util.spec_from_file_location("tool_pins", PINS)
    assert spec
    assert spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_oversize_pin_file_is_refused(tmp_path: Path) -> None:
    pin_file, tools = _pins_ok(tmp_path)
    pin_file.write_text("# " + "x" * (64 * 1024) + "\n" + pin_file.read_text())
    result = _verify(pin_file, tools)
    assert result.returncode != 0
    assert "too large" in result.stderr


def test_oversize_tool_file_is_refused(tmp_path: Path) -> None:
    pin_file, tools = _pins_ok(tmp_path)
    module = _load_module()
    with patch.object(module, "MAX_TOOL_BYTES", 8):
        with pytest.raises(ValueError, match="too large"):
            module.digest(str(tools["jq"]))
    assert pin_file


def test_tool_that_is_a_fifo_or_device_is_refused(tmp_path: Path) -> None:
    pin_file, tools = _pins_ok(tmp_path)
    for special in (tmp_path / "fifo", Path("/dev/zero")):
        if not special.exists():
            os.mkfifo(special)
        result = subprocess.run(  # noqa: S603 - fixed interpreter and repository script
            [sys.executable, "-I", str(PINS), "verify", str(pin_file), f"jq={special}"],
            capture_output=True,
            text=True,
            check=False,
            timeout=20,
        )
        assert result.returncode != 0
        assert "not a regular file" in result.stderr


def test_npm_runs_under_the_verified_node(tmp_path: Path) -> None:
    script = (INSTANCE / "scripts/deploy-local.sh").read_text()
    head = script[script.index('node_dir="${node_bin%/*}"') :]
    head = head[: head.index("\nunset NODE_OPTIONS")]
    call = next(
        line
        for line in script.splitlines()
        if line.endswith('"$npm_bin" ci --ignore-scripts')
    )
    verified = tmp_path / "verified"
    verified.mkdir()
    marker = tmp_path / "marker"
    node = verified / "node"
    node.write_text(f"#!/bin/sh\necho verified > {marker}\n")
    npm = verified / "npm"
    npm.write_text("#!/usr/bin/env node\n")
    for path in (node, npm):
        path.chmod(0o755)
    result = subprocess.run(  # noqa: S603 - fixed shell and extracted lines
        ["/bin/bash", "-c", head + "\n" + call],
        env={
            "PATH": "/usr/bin:/bin",
            "node_bin": str(node),
            "npx_bin": str(verified / "npx"),
            "npm_bin": str(npm),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert marker.read_text().strip() == "verified"


def _record(pin_file: Path, tools: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed interpreter and repository script
        [
            sys.executable,
            "-I",
            str(PINS),
            "record",
            str(pin_file),
            *[f"{n}={p}" for n, p in tools.items()],
        ],
        capture_output=True,
        text=True,
        check=False,
    )


def test_record_to_file_writes_atomically_with_mode_0644(tmp_path: Path) -> None:
    tools = _tools(tmp_path)
    pin_file = tmp_path / "out.sha256"
    old = os.umask(0o077)
    try:
        result = _record(pin_file, {n: str(p) for n, p in tools.items()})
    finally:
        os.umask(old)
    assert result.returncode == 0, result.stderr
    assert pin_file.stat().st_mode & 0o777 == 0o644
    assert _verify(pin_file, tools).returncode == 0
    assert sorted(p.name for p in tmp_path.iterdir() if "tmp" in p.name) == []


def test_record_failure_leaves_the_existing_pin_file_unchanged(
    tmp_path: Path,
) -> None:
    tools = _tools(tmp_path)
    pin_file = _pin_file(tmp_path, tools)
    before = pin_file.read_bytes()
    spec = {"jq": str(tools["jq"]), "npx": str(tmp_path / "absent")}
    result = _record(pin_file, spec)
    assert result.returncode != 0
    assert pin_file.read_bytes() == before
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".")] == []


def test_record_failure_prints_no_partial_output_to_stdout(tmp_path: Path) -> None:
    tools = _tools(tmp_path)
    out = subprocess.run(  # noqa: S603 - fixed interpreter and repository script
        [
            sys.executable,
            "-I",
            str(PINS),
            "record",
            f"jq={tools['jq']}",
            f"npx={tmp_path / 'absent'}",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert out.returncode != 0
    assert out.stdout == ""


def test_record_refuses_duplicate_and_bad_names(tmp_path: Path) -> None:
    tools = _tools(tmp_path)
    pin_file = tmp_path / "out.sha256"
    dup = subprocess.run(  # noqa: S603 - fixed interpreter and repository script
        [
            sys.executable,
            "-I",
            str(PINS),
            "record",
            str(pin_file),
            f"jq={tools['jq']}",
            f"jq={tools['npx']}",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert dup.returncode != 0
    assert "repeated tool name" in dup.stderr
    assert not pin_file.exists()
    bad = _record(pin_file, {"bad name": str(tools["jq"])})
    assert bad.returncode != 0
    assert not pin_file.exists()


def test_first_run_messages_name_the_record_command(tmp_path: Path) -> None:
    tools = _tools(tmp_path)
    missing = _verify(tmp_path / "absent.sha256", tools)
    assert "tool-pins.py record" in missing.stderr
    script = (INSTANCE / "scripts/deploy-local.sh").read_text()
    call = script[script.index('tool-pins.py" verify') :]
    call = call[: call.index("\nwant_tag=")]
    assert "tool-pins.py record" in call
    assert "scripts/tool-pins.sha256" in call


def test_the_template_ships_no_pin_file_and_the_docs_say_so() -> None:
    assert not (INSTANCE / "scripts/tool-pins.sha256").exists()
    assert not list(INSTANCE.rglob("tool-pins.sha256"))
    root = INSTANCE.parents[1]
    for doc in (root / "docs/deploy.md", INSTANCE / "README.md"):
        text = doc.read_text()
        assert "ships without" in text
        assert "tool-pins.sha256" in text
    assert (
        "committed to the instance repository"
        not in (root / "docs/deploy.md").read_text()
    )
