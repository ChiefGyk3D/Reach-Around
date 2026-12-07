import ast
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "examples/instance-repo/scripts/deploy-local.sh"
CLEAN = ROOT / "examples/instance-repo/scripts/private-clean.py"


def group_checker() -> Callable[..., bool]:
    source = SCRIPT.read_text().split("<<'PYCODE'\n", 1)[1].split("\nPYCODE", 1)[0]
    tree = ast.parse(source)
    node = next(
        n
        for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name == "private_group"
    )
    import grp
    import pwd

    scope = {"grp": grp, "pwd": pwd}
    exec(compile(ast.Module(body=[node], type_ignores=[]), "<trust>", "exec"), scope)  # noqa: S102 - extract the actual helper under test
    return cast(Callable[..., bool], scope["private_group"])


def test_private_group_database() -> None:
    check = group_checker()
    operator = SimpleNamespace(pw_name="operator", pw_uid=100, pw_gid=200)
    other = SimpleNamespace(pw_name="other", pw_uid=101, pw_gid=200)
    group = SimpleNamespace(gr_mem=[])

    def run(users: list[SimpleNamespace]) -> bool:
        return check(200, 100, lambda _: group, lambda _: operator, lambda: users)

    assert run([operator])
    assert not run([operator, other])
    group.gr_mem = ["other"]
    assert not run([operator])

    def broken() -> Any:
        raise OSError("database unavailable")

    assert not check(200, 100, lambda _: group, lambda _: operator, broken)


def invoke(path: Path, identity: str, *names: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed interpreter and test paths
        [sys.executable, str(CLEAN), str(path), identity, *names],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )


def identity(path: Path) -> str:
    info = path.stat()
    return f"{info.st_dev}:{info.st_ino}"


def test_cleanup_real_children(tmp_path: Path) -> None:
    (tmp_path / "site-out" / "nested").mkdir(parents=True)
    (tmp_path / "site-out" / "nested" / "file").write_text("x")
    (tmp_path / "site-manifest").write_text("x")
    result = invoke(tmp_path, identity(tmp_path), "site-out", "site-manifest")
    assert result.returncode == 0, result.stderr
    assert not (tmp_path / "site-out").exists()
    assert not (tmp_path / "site-manifest").exists()


def test_cleanup_refuses_symlink(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.mkdir()
    (target / "keep").write_text("x")
    (tmp_path / "site-out").symlink_to(target, target_is_directory=True)
    assert invoke(tmp_path, identity(tmp_path), "site-out").returncode != 0
    assert (target / "keep").exists()


def test_cleanup_refuses_identity(tmp_path: Path) -> None:
    (tmp_path / "site-out").write_text("x")
    assert invoke(tmp_path, "0:0", "site-out").returncode != 0
    assert (tmp_path / "site-out").exists()


@pytest.mark.parametrize("name", ["a/b", "..", "a..b"])
def test_cleanup_refuses_names(tmp_path: Path, name: str) -> None:
    assert invoke(tmp_path, identity(tmp_path), name).returncode != 0
