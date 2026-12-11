# SPDX-License-Identifier: Apache-2.0
"""A killed build leaves its private work directory behind (#1127). The next
build removes only the dead ones: ours, owner-only, named ra-pdf-*, unlocked."""

from __future__ import annotations

import fcntl
import os
import sys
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


def _age(path: Path, seconds: int = 3600) -> None:
    """Make the directory look old again after files were added to it."""
    old = time.time() - seconds
    os.utime(path, (old, old))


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


WARNING = (
    "kit pdf: stale work directory could not be removed; "
    "it is kept and retried by the next build\n"
)


def _sweep(runtime: Path) -> None:
    pdf._remove_dead_workdirs(str(runtime), keep=runtime / "none")


def test_a_directory_owned_by_someone_else_is_kept(
    runtime: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dead = _leftover(runtime)
    # the sweep believes it runs as another user, so the entry is not ours
    monkeypatch.setattr(os, "geteuid", lambda: os.getuid() + 1)
    _sweep(runtime)
    assert dead.is_dir()


def _change(real: os.stat_result, index: int, value: int) -> os.stat_result:
    fields = list(real)
    fields[index] = value
    return os.stat_result(fields)


def test_a_mount_point_root_is_not_entered(
    runtime: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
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
    _sweep(runtime)
    assert (dead / "out.pdf").is_file()
    assert capsys.readouterr().err == WARNING


def test_a_nested_mount_point_keeps_the_directory(
    runtime: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    dead = _leftover(runtime)
    (dead / "sub").mkdir()
    (dead / "sub" / "inner.bin").write_bytes(b"x")
    _age(dead)
    real = os.lstat

    def mounted_sub(path: str | Path, *, dir_fd: int | None = None) -> os.stat_result:
        info = real(path, dir_fd=dir_fd)
        if path == "sub":
            return _change(info, 2, info.st_dev + 1)  # st_dev of a descendant
        return info

    monkeypatch.setattr(os, "lstat", mounted_sub)
    _sweep(runtime)
    assert (dead / "sub" / "inner.bin").is_file()
    assert dead.is_dir()
    assert capsys.readouterr().err == WARNING


def test_a_nested_tree_is_removed_without_following_links(
    runtime: Path, tmp_path: Path
) -> None:
    dead = _leftover(runtime)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep")
    (dead / "a" / "b").mkdir(parents=True)
    (dead / "a" / "b" / "f").write_bytes(b"x")
    (dead / "a" / "link").symlink_to(outside)
    _age(dead)
    _sweep(runtime)
    assert not dead.exists()
    assert (outside / "keep.txt").read_text() == "keep"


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
    _sweep(runtime)
    assert (dead / "out.pdf").read_bytes() == b"live build"


def test_no_quarantine_names_are_ever_made(runtime: Path) -> None:
    _leftover(runtime)
    names: list[str] = []
    real = os.rename

    def spy(src: str, dst: str, **kwargs: Any) -> None:
        names.append(str(dst))
        real(src, dst, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(os, "rename", spy)
        _sweep(runtime)
    assert names == []


def test_the_sweep_removes_a_bounded_number(
    runtime: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for number in range(8):
        _leftover(runtime, f"ra-pdf-dead{number:04d}")
    monkeypatch.setattr(pdf, "SWEEP_REMOVE_LIMIT", 3)
    _sweep(runtime)
    assert len(list(runtime.iterdir())) == 5


def test_the_sweep_inspects_a_bounded_number(
    runtime: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for number in range(8):
        _leftover(runtime, f"ra-pdf-dead{number:04d}")
    monkeypatch.setattr(pdf, "SWEEP_INSPECT_LIMIT", 2)
    _sweep(runtime)
    assert len(list(runtime.iterdir())) == 6


def test_a_directory_over_the_entry_budget_is_kept(
    runtime: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    wide = _leftover(runtime, "ra-pdf-wide0000")
    for number in range(5):
        (wide / f"f{number}").write_bytes(b"x")
    _age(wide)
    monkeypatch.setattr(pdf, "SWEEP_ENTRY_LIMIT", 3)
    _sweep(runtime)
    assert wide.is_dir()
    assert capsys.readouterr().err == WARNING


def test_a_directory_over_the_depth_budget_is_kept(
    runtime: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    deep = _leftover(runtime, "ra-pdf-deep0000")
    (deep / "a" / "b" / "c").mkdir(parents=True)
    _age(deep)
    monkeypatch.setattr(pdf, "SWEEP_DEPTH_LIMIT", 2)
    _sweep(runtime)
    assert (deep / "a" / "b" / "c").is_dir()
    assert capsys.readouterr().err == WARNING


def test_many_ineligible_entries_cannot_starve_a_stale_directory(
    runtime: Path,
) -> None:
    fresh = [_leftover(runtime, f"ra-pdf-fresh{n:04d}", age=1) for n in range(300)]
    stale = _leftover(runtime, "ra-pdf-stale000")
    _sweep(runtime)
    assert not stale.exists()
    assert all(path.is_dir() for path in fresh)


def test_locked_directories_cannot_starve_an_older_stale_one(
    runtime: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pdf, "SWEEP_INSPECT_LIMIT", 1)
    fds = []
    stale = _leftover(runtime, "ra-pdf-stale000", age=7200)
    try:
        for number in range(30):
            live = _leftover(runtime, f"ra-pdf-live{number:04d}", age=120)
            fd = os.open(live, os.O_RDONLY | os.O_DIRECTORY)
            fcntl.flock(fd, fcntl.LOCK_EX)
            fds.append(fd)
        _sweep(runtime)
        assert not stale.exists()
    finally:
        for fd in fds:
            os.close(fd)


def test_old_locked_blockers_at_the_inspection_limit_hide_a_younger_stale_one(
    runtime: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # KNOWN RESIDUAL (#1127, R4-1): the window is oldest first, so old directories
    # that cannot be removed (locked here) fill it and a younger stale directory
    # is not reached this build. Accepted: the parent is private to the user, and
    # the cap hit is always reported. This test pins that behavior on purpose.
    monkeypatch.setattr(pdf, "SWEEP_INSPECT_LIMIT", 2)
    fds = []
    try:
        for number in range(2):
            live = _leftover(runtime, f"ra-pdf-block{number:03d}", age=7200 + number)
            fd = os.open(live, os.O_RDONLY | os.O_DIRECTORY)
            fcntl.flock(fd, fcntl.LOCK_EX)
            fds.append(fd)
        younger = _leftover(runtime, "ra-pdf-young999", age=120)
        _sweep(runtime)
        assert younger.is_dir()
        assert capsys.readouterr().err == LIMIT_WARNING
    finally:
        for fd in fds:
            os.close(fd)


def _failing_removal(monkeypatch: pytest.MonkeyPatch, error: BaseException) -> None:
    def boom(*args: Any, **kwargs: Any) -> bool:
        raise error

    monkeypatch.setattr(pdf, "_empty_dir", boom)


LIMIT_WARNING = (
    "kit pdf: stale work directory sweep stopped at its limit; "
    "kept and retried by the next build\n"
)


def test_the_sweep_runs_in_an_owner_private_parent(runtime: Path) -> None:
    dead = _leftover(runtime)
    _sweep(runtime)
    assert not dead.exists()


@pytest.mark.parametrize("mode", [0o1777, 0o770, 0o707, 0o750])
def test_the_sweep_is_skipped_in_a_shared_parent(
    runtime: Path, mode: int, capsys: pytest.CaptureFixture[str]
) -> None:
    dead = _leftover(runtime)
    runtime.chmod(mode)
    _sweep(runtime)
    assert dead.is_dir()
    assert capsys.readouterr().err == ""


def test_the_sweep_is_skipped_when_the_parent_is_a_link(
    runtime: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    dead = _leftover(runtime)
    link = tmp_path / "link"
    link.symlink_to(runtime)
    pdf._remove_dead_workdirs(str(link), keep=runtime / "none")
    assert dead.is_dir()
    assert capsys.readouterr().err == ""  # skipped quietly, not refused by an error


def test_the_sweep_is_skipped_when_the_parent_is_not_ours(
    runtime: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dead = _leftover(runtime)
    monkeypatch.setattr(os, "geteuid", lambda: os.getuid() + 1)
    _sweep(runtime)
    assert dead.is_dir()


def test_an_empty_replacement_at_the_name_survives(
    runtime: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    dead = _leftover(runtime)
    moved = runtime / "moved-away"

    def swap(name: str) -> None:
        dead.rename(moved)
        dead.mkdir(mode=0o700)  # empty: rmdir alone would remove it

    monkeypatch.setattr(pdf, "_after_workdir_lock", swap)
    _sweep(runtime)
    assert dead.is_dir()
    assert capsys.readouterr().err == WARNING


def test_a_swap_in_the_last_step_cannot_delete_a_full_replacement(
    runtime: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dead = _leftover(runtime)

    def swap(name: str) -> None:
        dead.rename(runtime / "moved-away")
        dead.mkdir(mode=0o700)
        (dead / "out.pdf").write_bytes(b"live build")

    monkeypatch.setattr(pdf, "_before_final_rmdir", swap)
    _sweep(runtime)
    assert (dead / "out.pdf").read_bytes() == b"live build"


def test_a_descendant_on_another_device_than_its_listing_is_refused(
    runtime: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    dead = _leftover(runtime)
    (dead / "sub").mkdir()
    (dead / "sub" / "inner.bin").write_bytes(b"x")
    _age(dead)
    sub_ino = os.stat(dead / "sub").st_ino
    real = os.fstat

    def other_device(fd: int) -> os.stat_result:
        info = real(fd)
        if info.st_ino == sub_ino:
            return _change(info, 2, info.st_dev + 1)
        return info

    monkeypatch.setattr(os, "fstat", other_device)
    _sweep(runtime)
    assert (dead / "sub" / "inner.bin").is_file()
    assert capsys.readouterr().err == WARNING


def test_the_listing_cap_stops_the_scan_with_one_warning(
    runtime: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for number in range(6):
        (runtime / f"other{number}").write_text("x")
    monkeypatch.setattr(pdf, "SWEEP_LIST_LIMIT", 3)
    _sweep(runtime)
    assert capsys.readouterr().err == LIMIT_WARNING


def test_the_candidate_cap_stops_the_scan_with_one_warning(
    runtime: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for number in range(5):
        _leftover(runtime, f"ra-pdf-dead{number:04d}")
    monkeypatch.setattr(pdf, "SWEEP_CANDIDATE_LIMIT", 2)
    _sweep(runtime)
    assert capsys.readouterr().err == LIMIT_WARNING


class _BrokenStderr:
    def write(self, text: str) -> int:
        raise OSError("closed")

    def flush(self) -> None:
        raise OSError("closed")


def test_a_failing_stderr_cannot_fail_the_build(
    runtime: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dead = _leftover(runtime)
    (dead / "a").write_bytes(b"x")
    _age(dead)
    monkeypatch.setattr(pdf, "SWEEP_ENTRY_LIMIT", 1)
    monkeypatch.setattr(sys, "stderr", _BrokenStderr())
    with private_workdir() as work:
        assert work.is_dir()
    assert dead.is_dir()


def test_an_error_in_the_sweep_warns_once_and_the_build_proceeds(
    runtime: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    dead = _leftover(runtime)
    _leftover(runtime, "ra-pdf-dead9999")
    _failing_removal(monkeypatch, RuntimeError("audit hook refused"))
    with private_workdir() as work:
        assert work.is_dir()
    assert dead.is_dir()
    assert capsys.readouterr().err == WARNING


def test_a_quiet_sweep_prints_nothing(
    runtime: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _leftover(runtime)
    _leftover(runtime, "ra-pdf-young000", age=1)
    with private_workdir():
        pass
    assert capsys.readouterr().err == ""


def test_an_interrupt_in_the_sweep_is_not_swallowed(
    runtime: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _leftover(runtime)
    _failing_removal(monkeypatch, KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt), private_workdir():
        pass
