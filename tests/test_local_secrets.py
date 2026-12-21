# SPDX-License-Identifier: Apache-2.0
"""Exercise the standalone sync with real pipes and disposable CLI doubles."""

import importlib.util
import json
import sys
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "sync-podman-secrets.py"
TARGET = "reach-around-grafana-admin"
ARGS = ["--project", "example-project"]
APPLY = [*ARGS, "--apply"]
INSPECT = ["podman", "secret", "inspect", "--format", "{{.ID}}", TARGET]
CREATE = ["podman", "secret", "create", "--replace", TARGET, "-"]
STUB = r"""
import json, os, sys, time
from pathlib import Path

tool = Path(sys.argv[0]).name
args = sys.argv[1:]
with open("calls", "a") as log:
    print(json.dumps([tool, *args]), file=log)
mode = Path("mode").read_text()
state = Path("id")
sentinel = "private" + "-sentinel"
assert "UNRELATED" not in os.environ
assert "CONTAINER_HOST" not in os.environ
if tool == "doppler":
    assert os.environ["DOPPLER_TOKEN"] == "test" + "-credential"
    assert sys.stdin.buffer.read() == b""
    print(sentinel, file=sys.stderr)
    if mode == "big-doppler":
        sys.stdout.write((sentinel + "x" * 1000) * 64)
        sys.exit(0)
    if mode == "timeout":
        time.sleep(2)
    print({"empty": "", "spaces": "  ", "multi": "x\ny", "nul": "x\0y"}.get(
        mode, sentinel + args[3][-1] + " \r"))
    sys.exit(2 if mode == "fetch" else 0)

assert "DOPPLER_TOKEN" not in os.environ
print(sentinel, file=sys.stderr)
if mode == "big-podman" and args[0] in ("info", "inspect") or (
    mode == "big-podman" and args[1] in ("exists", "inspect")
):
    if args[1] == "exists":
        sys.exit(0)
    sys.stdout.write((sentinel + "x" * 1000) * 64)
    sys.exit(0)
if args[0] == "info":
    print("/proc" if mode == "disk" else "/dev/shm")
    print("/dev/shm")
elif args[1] == "exists":
    sys.exit(125 if mode == "exists" else int(not state.exists()))
elif args[1] == "inspect":
    old = state.read_text() == "old"
    if mode == ("before" if old else "after"):
        print(sentinel)
        sys.exit(1)
    if mode == "missing-id":
        sys.exit(0)
    print("wrong" if mode == "mismatch" and not old else state.read_text())
elif args[1] == "create":
    data = sys.stdin.buffer.read()
    slot = { (sentinel + s + " ").encode(): s for s in "AB" }[data]
    if mode == "create":
        print(sentinel)
        sys.exit(1)
    if mode != "unchanged":
        state.write_text(slot)
    print(state.read_text())
else:
    sys.exit(2)
"""


@pytest.fixture
def sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> Iterator[ModuleType]:
    spec = importlib.util.spec_from_file_location("sync_under_test", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.chdir(tmp_path)
    for name in ("doppler", "podman"):
        binary = tmp_path / name
        binary.write_text(f"#!{sys.executable}\n{STUB}")
        binary.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setenv("DOPPLER_TOKEN", "test-credential")
    monkeypatch.setenv("UNRELATED", "drop")
    monkeypatch.setenv("CONTAINER_HOST", "drop")
    Path("mode").write_text("normal")
    Path("id").write_text("old")
    yield module
    out, err = capfd.readouterr()
    for marker in ("private-sentinel", "test-credential"):
        assert marker not in out + err
        for path in tmp_path.rglob("*"):
            if path.is_file():
                assert marker.encode() not in path.read_bytes()


def calls() -> list[list[str]]:
    return [json.loads(line) for line in Path("calls").read_text().splitlines()]


def test_plan(
    sync: ModuleType, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("DOPPLER_TOKEN")
    assert sync.main(ARGS) == 0
    out, err = capfd.readouterr()
    assert out == f"Dry run: example-project/dev GRAFANA_ADMIN_PASSWORD_A -> {TARGET}\n"
    assert not err
    assert sync.main(APPLY) == 1
    assert not Path("calls").exists()


@pytest.mark.parametrize(
    "options",
    [
        ["--config", "prd"],
        ["--config", "prd", "--confirm-prod"],
        ["--config", "prd_other"],
        ["--project", "../bad"],
        ["--project", "x;echo"],
        ["--slot", "c"],
        ["--slot", "a;id"],
        ["--secret", "OTHER"],
        ["--target", "--showsecret"],
        ["--app"],
    ],
)
def test_reject(sync: ModuleType, options: list[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        sync.main([*APPLY, *options])
    assert exc.value.code == 2
    assert not Path("calls").exists()


def test_rotate_and_restore(sync: ModuleType) -> None:
    for slot in ("b", "a"):
        assert sync.main([*APPLY, "--slot", slot]) == 0
        assert Path("id").read_text() == slot.upper()
        assert calls()[-5:] == [
            ["podman", "secret", "exists", TARGET],
            INSPECT,
            [
                "doppler",
                "--no-check-version",
                "secrets",
                "get",
                f"GRAFANA_ADMIN_PASSWORD_{slot.upper()}",
                *ARGS,
                "--config",
                "dev",
                "--plain",
            ],
            CREATE,
            INSPECT,
        ]


def test_first_boot(sync: ModuleType) -> None:
    Path("id").unlink()
    assert sync.main([*APPLY, "--config", "prd", "--confirm-production"]) == 0
    assert calls().count(INSPECT) == 1
    assert calls()[-3][-3:] == ["--config", "prd", "--plain"]
    assert Path("id").read_text() == "A"


@pytest.mark.parametrize(
    "mode",
    [
        "disk",
        "exists",
        "before",
        "missing-id",
        "fetch",
        "empty",
        "spaces",
        "multi",
        "nul",
        "create",
        "unchanged",
        "timeout",
        "big-doppler",
        "big-podman",
    ],
)
def test_failure_preserves_old_secret(
    sync: ModuleType, mode: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    Path("mode").write_text(mode)
    if mode == "timeout":
        monkeypatch.setattr(sync, "TIMEOUT", 0.5)
    assert sync.main(APPLY) == 1
    assert Path("id").read_text() == "old"
    if mode not in ("create", "unchanged"):
        assert CREATE not in calls()
    if mode == "timeout":
        assert calls()[-1][0] == "doppler"


@pytest.mark.parametrize("mode", ["after", "mismatch"])
def test_uncertain_commit(
    sync: ModuleType, mode: str, capfd: pytest.CaptureFixture[str]
) -> None:
    Path("mode").write_text(mode)
    assert sync.main(APPLY) == 1
    err = capfd.readouterr().err
    assert err.startswith("Uncertain state:")
    assert "before any change" not in err
    assert "sentinel" not in err
    assert calls()[-2:] == [CREATE, INSPECT]
    assert Path("id").read_text() == "A"
    Path("mode").write_text("normal")
    assert sync.main([*APPLY, "--slot", "b"]) == 0
    assert Path("id").read_text() == "B"


@pytest.mark.parametrize(
    "mode", ["disk", "fetch", "empty", "before", "big-doppler", "big-podman"]
)
def test_pre_commit_diagnostic(
    sync: ModuleType, mode: str, capfd: pytest.CaptureFixture[str]
) -> None:
    Path("mode").write_text(mode)
    assert sync.main(APPLY) == 1
    err = capfd.readouterr().err
    assert err.startswith("Failed before any change; previous secret untouched.")
    assert "Uncertain" not in err
    assert CREATE not in calls()
    assert Path("id").read_text() == "old"


@pytest.mark.parametrize("mode", ["big-doppler", "big-podman"])
def test_oversized_output_rejected(
    sync: ModuleType, mode: str, capfd: pytest.CaptureFixture[str]
) -> None:
    Path("mode").write_text(mode)
    assert sync.main(APPLY) == 1
    err = capfd.readouterr().err
    assert "size limit" in err
    assert "sentinel" not in err
    assert CREATE not in calls()
    assert Path("id").read_text() == "old"


def test_boot_and_reload_contract() -> None:
    unit = SCRIPT.parents[1] / "deploy/systemd/reach-around-secrets-sync.service"
    lines = unit.read_text().splitlines()
    assert {
        "After=network-online.target",
        "Wants=network-online.target",
        "Before=reach-around-grafana.service",
        "RequiredBy=reach-around-grafana.service",
        "Type=oneshot",
        "RemainAfterExit=yes",
        "UMask=0077",
        "NoNewPrivileges=yes",
        "EnvironmentFile=%t/reach-around/doppler.env",
    }.issubset(lines)
    start = next(
        line.removeprefix("ExecStart=")
        for line in lines
        if line.startswith("ExecStart=")
    )
    assert f"ExecReload={start}" in lines
    assert "--config dev --slot ${SYNC_SLOT} --apply" in start
    assert "DOPPLER_TOKEN" not in unit.read_text()
