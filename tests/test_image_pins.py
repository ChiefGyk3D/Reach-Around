# SPDX-License-Identifier: Apache-2.0
"""Offline checks for the standalone rootless image maintenance tool."""

import importlib.util
import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "image_pins", ROOT / "scripts/check-image-pins.py"
)
assert SPEC and SPEC.loader
pins = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(pins)

BASE = "registry.example/library/python:3@sha256:" + "a" * 64
DASH = "registry.example/grafana/grafana:12@sha256:" + "b" * 64
UNIT = "reach-around-grafana.container"
DEPLOY = Path("deploy/podman")
EXAMPLE = Path("examples/grafana/quadlet")
NOW = datetime(2026, 10, 8, tzinfo=UTC)


def unit(path: Path, image: str) -> None:
    path.write_text(f"[Container]\nImage={image}\n", encoding="utf-8")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / "Containerfile").write_text(
        f"# FROM ignore\nARG BASE={BASE}\nFROM ${{BASE}} AS build\nFROM $BASE\n"
    )
    for directory in (DEPLOY, EXAMPLE):
        (tmp_path / directory).mkdir(parents=True)
        unit(tmp_path / directory / UNIT, DASH)
    unit(tmp_path / DEPLOY / "build.container", "localhost/reach-around:local")
    return tmp_path


def test_repository() -> None:
    inventory = pins.collect_pins(ROOT)
    assert any(p.startswith("docker.io/library/python:") for p in inventory)
    assert any(p.startswith("docker.io/grafana/grafana:") for p in inventory)


def test_inventory(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert pins.main([], root=repo) == 0
    assert capsys.readouterr().out.splitlines() == sorted([BASE, DASH])
    (repo / "Containerfile").write_text(f"from --platform=linux/amd64 {BASE}\n")
    assert pins.collect_pins(repo) == {BASE, DASH}


@pytest.mark.parametrize(
    "value",
    [
        "image",
        "image:latest",
        "localhost/reach-around:other",
        "image@sha256:" + "a" * 64,
        BASE[:-1],
        BASE + "0",
        BASE + ";bad",
        "-" + BASE,
        "$UNDEFINED",
        "",
    ],
)
@pytest.mark.parametrize("build", [True, False])
def test_bad_reference(repo: Path, value: str, build: bool) -> None:
    if build:
        (repo / "Containerfile").write_text(f"FROM {BASE}\nFROM {value}\n")
    else:
        unit(repo / DEPLOY / "extra.container", value)
    assert pins.main([], root=repo) == 1


@pytest.mark.parametrize("changed", [DASH[:-1] + "c", DASH.replace(":12", ":13"), BASE])
def test_drift(repo: Path, changed: str) -> None:
    unit(repo / EXAMPLE / UNIT, changed)
    assert pins.main([], root=repo) == 1


def test_shared_image_under_other_name(repo: Path) -> None:
    unit(repo / DEPLOY / "extra.container", DASH[:-1] + "c")
    assert pins.main([], root=repo) == 1


@pytest.mark.parametrize(
    "relative", [Path("Containerfile"), EXAMPLE / UNIT, DEPLOY, EXAMPLE]
)
def test_symlink_rejected(repo: Path, relative: Path) -> None:
    path = repo / relative
    target = path.rename(repo / "valid-target")
    path.symlink_to(target)
    assert pins.main([], root=repo) == 1


def test_fifo_rejected(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    os.mkfifo(repo / DEPLOY / "pipe.container")
    assert pins.main([], root=repo) == 1
    assert "regular file" in capsys.readouterr().err


@pytest.mark.parametrize("relative", [Path("Containerfile"), EXAMPLE / UNIT])
def test_size_limit(repo: Path, relative: Path) -> None:
    path = repo / relative
    path.write_bytes(path.read_bytes().ljust(262_144, b" "))
    assert pins.main([], root=repo) == 0
    with path.open("ab") as stream:
        stream.write(b" ")
    assert pins.main([], root=repo) == 1


def test_growth_after_stat(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = repo / DEPLOY / "growing.container"
    path.write_bytes(b"abc")
    read = os.read
    requests: list[int] = []

    def short_read(fd: int, size: int) -> bytes:
        if not requests:
            with path.open("ab") as stream:
                stream.write(b"def")
        requests.append(size)
        return read(fd, min(size, 2))

    with monkeypatch.context() as patch:
        patch.setattr(os, "read", short_read)
        with pytest.raises(ValueError, match="file too large"):
            pins._read_regular_text(path, max_bytes=4)
    assert requests == [5, 3, 1]


def test_safe_filename(repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
    unit(repo / DEPLOY / "bad\n\r\x1b.container", "invalid")
    assert pins.main([], root=repo) == 1
    error = capsys.readouterr().err
    assert "bad???.container" in error
    assert error.endswith("\n") and error[:-1].isprintable()


def test_missing_or_ambiguous_unit(repo: Path) -> None:
    path = repo / EXAMPLE / UNIT
    path.unlink()
    assert pins.main([], root=repo) == 1
    unit(path, f"{DASH}\nImage={DASH}")
    assert pins.main([], root=repo) == 1


@pytest.mark.parametrize(
    ("stamp", "code"),
    [
        ("2026-10-01T01:00:00Z", 1),
        ("2026-10-01T00:00:00.000001Z", 1),
        ("2026-10-01T00:00:00Z", 0),
        ("2026-09-30T23:59:59+00:00", 0),
        ("2026-10-08T00:00:01Z", 2),
        ("2026-09-31T00:00:00Z", 2),
        ("2026-09-01T00:00:00", 2),
        ("2026-09-01T00:00:00+01:00", 2),
        ("", 2),
        ("yesterday", 2),
    ],
)
def test_hold(repo: Path, stamp: str, code: int) -> None:
    assert pins.main(["--released-at", stamp], root=repo, now=NOW) == code


@pytest.mark.parametrize(
    "args",
    [
        ["--released-at"],
        ["--released-at", "invalid", "--released-at", "2026-01-01T00:00:00Z"],
    ],
)
def test_missing_or_repeated_timestamp(args: list[str]) -> None:
    with pytest.raises(SystemExit) as error:
        pins.main(args)
    assert error.value.code == 2


@pytest.mark.parametrize(
    ("result", "code", "label"),
    [
        (DASH.split("@")[1].encode() + b"\n", 0, "OK"),
        (BASE.split("@")[1].encode(), 1, "DRIFT"),
        (b"", 3, "UNKNOWN"),
        (b"\xff", 3, "UNKNOWN"),
        (b"bad", 3, "UNKNOWN"),
        (FileNotFoundError(), 3, "UNKNOWN"),
        (subprocess.TimeoutExpired("podman", 10), 3, "UNKNOWN"),
        (subprocess.CalledProcessError(1, "podman"), 3, "UNKNOWN"),
    ],
)
def test_inspect(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    result: bytes | Exception,
    code: int,
    label: str,
) -> None:
    monkeypatch.setenv("CONTAINER_HOST", "ignored")
    monkeypatch.setenv("PATH", "ignored")
    first = (
        subprocess.CompletedProcess([], 0, result)
        if isinstance(result, bytes)
        else result
    )
    runner = Mock(
        side_effect=[
            first,
            subprocess.CompletedProcess([], 0, BASE.split("@")[1].encode()),
        ]
    )
    monkeypatch.setattr(subprocess, "run", runner)
    assert pins.main(["--check-local"], root=repo) == code
    output = capsys.readouterr()
    assert f"{label} {DASH.split('@')[0]}" in output.out + output.err
    assert runner.call_count == 2
    for call, pin in zip(runner.call_args_list, [DASH, BASE], strict=True):
        assert call.args[0] == [
            "/usr/bin/podman",
            "image",
            "inspect",
            "--format",
            "{{.Digest}}",
            pin.split("@")[0],
        ]
        assert 0 < call.kwargs["timeout"] <= 30
        assert not call.kwargs.get("shell")
        assert call.kwargs["check"]
        assert "CONTAINER_HOST" not in call.kwargs["env"]
        assert call.kwargs["env"]["PATH"] == "/usr/bin:/bin"


def test_maintenance_docs() -> None:
    containers, operations = [
        (ROOT / "docs" / name).read_text(encoding="utf-8").lower()
        for name in ("containers.md", "operations.md")
    ]
    assert "\u2014" not in containers + operations
    for term in (
        "monthly",
        "7-day",
        "168 hours",
        "--released-at",
        "--check-local",
        "backup",
        "health",
        "rollback",
        "exact digest",
    ):
        assert term in containers
    for term in (
        "linux host",
        "patch",
        "reboot",
        "runtime unverified",
        "systemctl --user",
    ):
        assert term in operations
