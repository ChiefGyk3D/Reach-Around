# SPDX-License-Identifier: Apache-2.0
"""Local deploy: tool shims are pinned by content digest (#1125)."""

import hashlib
import subprocess
import sys
from pathlib import Path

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
    assert _verify(pin_file, tools).returncode == 0


def test_deploy_local_runs_the_check_before_the_first_tool() -> None:
    script = (INSTANCE / "scripts/deploy-local.sh").read_text()
    call = script.index('tool-pins.py" verify')
    assert call < script.index('"$jq_bin" -er')
    assert "tool-pins.sha256" in script
    assert "||\n  fail" in script[call : call + 400]
