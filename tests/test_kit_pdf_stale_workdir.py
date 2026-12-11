# SPDX-License-Identifier: Apache-2.0
"""A killed build leaves its private work directory behind (#1127). The next
build removes only the dead ones: ours, owner-only, named ra-pdf-*, unlocked."""

from __future__ import annotations

import fcntl
import os
import time
from pathlib import Path

import pytest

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
