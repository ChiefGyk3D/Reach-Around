# SPDX-License-Identifier: Apache-2.0
"""A killed build leaves its private work directory behind (#1127). The next
build removes only the dead ones: ours, owner-only, named ra-pdf-*, unlocked."""

from __future__ import annotations

import fcntl
import os
import shutil
import time
from pathlib import Path
from typing import Any

import pytest

from reach_around.kit import pdf
from reach_around.kit.pdf import private_workdir


@pytest.fixture
def runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "run"
    root.mkdir(mode=0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(root))
    return root


def _leftover(root: Path, name: str = "ra-pdf-dead1234", age: int = 3600) -> Path:
    path = root / name
    path.mkdir(mode=0o700)
    (path / "out.pdf").write_bytes(b"%PDF unscrubbed")
    old = time.time() - age
    os.utime(path, (old, old))
    return path


def test_a_dead_builds_directory_is_removed_by_the_next_build(runtime: Path) -> None:
    dead = _leftover(runtime)
    with private_workdir() as work:
        assert work.is_dir()
    assert not dead.exists()


def test_a_live_builds_directory_is_kept(runtime: Path) -> None:
    live = _leftover(runtime, "ra-pdf-live5678")
    fd = os.open(live, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        with private_workdir():
            pass
        assert live.is_dir()
    finally:
        os.close(fd)


def test_a_fresh_directory_is_kept_even_if_unlocked(runtime: Path) -> None:
    fresh = _leftover(runtime, "ra-pdf-fresh000", age=1)
    with private_workdir():
        pass
    assert fresh.is_dir()


def test_other_names_links_and_open_modes_are_kept(
    runtime: Path, tmp_path: Path
) -> None:
    other = _leftover(runtime, "keep-me")
    loose = _leftover(runtime, "ra-pdf-loose000")
    loose.chmod(0o755)
    target = tmp_path / "elsewhere"
    target.mkdir()
    (target / "x").write_text("x")
    target.chmod(0o700)  # an owner-only, owned, old target: only the link check refuses
    old = time.time() - 3600
    os.utime(target, (old, old))
    link = runtime / "ra-pdf-link0000"
    link.symlink_to(target)
    plain = runtime / "ra-pdf-plainfile"
    plain.write_text("x")
    with private_workdir():
        pass
    assert other.is_dir() and loose.is_dir() and link.is_symlink()
    assert (target / "x").is_file() and plain.is_file()


def test_the_running_directory_holds_a_lock_while_it_lives(runtime: Path) -> None:
    with private_workdir() as work:
        fd = os.open(work, os.O_RDONLY | os.O_DIRECTORY)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)


def test_a_directory_owned_by_someone_else_is_kept(
    runtime: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dead = _leftover(runtime)
    # the sweep believes it runs as another user, so the entry is not ours
    monkeypatch.setattr(os, "geteuid", lambda: os.getuid() + 1)
    pdf._remove_dead_workdirs(str(runtime), keep=runtime / "none")
    assert dead.is_dir()


def _change(real: os.stat_result, index: int, value: int) -> os.stat_result:
    fields = list(real)
    fields[index] = value
    return os.stat_result(fields)


def test_a_mount_point_is_not_entered(
    runtime: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dead = _leftover(runtime)
    parent = os.stat(runtime)
    real = os.fstat

    def other_device(fd: int) -> os.stat_result:
        info = real(fd)
        if info.st_ino == parent.st_ino and info.st_dev == parent.st_dev:
            return _change(info, 2, info.st_dev + 1)  # st_dev: the parent looks mounted
        return info

    monkeypatch.setattr(os, "fstat", other_device)
    pdf._remove_dead_workdirs(str(runtime), keep=runtime / "none")
    assert dead.is_dir()


def test_a_swap_after_the_lock_never_deletes_the_replacement(
    runtime: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dead = _leftover(runtime)
    moved = runtime / "moved-away"

    def swap(name: str) -> None:
        # same-user race: the locked directory goes away, a live one takes its name
        dead.rename(moved)
        dead.mkdir(mode=0o700)
        (dead / "out.pdf").write_bytes(b"live build")
        old = time.time() - 3600
        os.utime(dead, (old, old))

    monkeypatch.setattr(pdf, "_after_workdir_lock", swap)
    pdf._remove_dead_workdirs(str(runtime), keep=runtime / "none")
    assert (dead / "out.pdf").read_bytes() == b"live build"
    assert moved.is_dir()


def test_the_sweep_inspects_and_removes_a_bounded_number(
    runtime: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for number in range(8):
        _leftover(runtime, f"ra-pdf-dead{number:04d}")
    monkeypatch.setattr(pdf, "SWEEP_REMOVE_LIMIT", 3)
    pdf._remove_dead_workdirs(str(runtime), keep=runtime / "none")
    assert len(list(runtime.iterdir())) == 5
    monkeypatch.setattr(pdf, "SWEEP_REMOVE_LIMIT", 100)
    monkeypatch.setattr(pdf, "SWEEP_INSPECT_LIMIT", 2)
    pdf._remove_dead_workdirs(str(runtime), keep=runtime / "none")
    assert len(list(runtime.iterdir())) == 3


def test_an_error_in_the_removal_is_contained(
    runtime: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dead = _leftover(runtime)

    real = shutil.rmtree

    def boom(path: str | Path, **kwargs: Any) -> None:
        if "dir_fd" in kwargs:  # the sweep only; the build's own cleanup works
            raise RuntimeError("audit hook refused")
        real(path, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", boom)
    with private_workdir() as work:
        assert work.is_dir()
    # quarantined under a private name, left for the next build to remove
    assert not dead.exists()
    assert any(e.name.startswith("ra-pdf-gone-") for e in runtime.iterdir())


def test_an_interrupt_in_the_sweep_is_not_swallowed(
    runtime: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _leftover(runtime)

    def stop(*args: object, **kwargs: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(shutil, "rmtree", stop)
    with pytest.raises(KeyboardInterrupt), private_workdir():
        pass
