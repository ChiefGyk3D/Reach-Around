# SPDX-License-Identifier: Apache-2.0
"""Check remote release tag selection and failure behavior."""

import os
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / ".github/scripts/newest-release-tag.sh"


def git(repo: Path, *args: str) -> None:
    subprocess.run(  # noqa: S603 - fixed commands and synthetic test data
        [
            "/usr/bin/git",
            "-C",
            str(repo),
            # a machine that signs every tag or commit must not make this fixture fail
            "-c",
            "tag.gpgsign=false",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        check=True,
        capture_output=True,
        text=True,
    )


def resolve(repo: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed script and synthetic test data
        ["/bin/bash", str(SCRIPT)],
        env={**os.environ, "REPO_URL": str(repo), "GIT_ALLOW_PROTOCOL": "file"},
        capture_output=True,
        text=True,
        check=False,
    )


def test_semver_precedence_and_invalid_tags(tmp_path: Path) -> None:
    git(tmp_path, "init")
    git(
        tmp_path,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "--allow-empty",
        "-m",
        "initial",
    )
    for tag in ("v0.3.0-rc.9", "v0.3.0-rc.18", "v0.2.9"):
        git(tmp_path, "tag", tag)
    result = resolve(tmp_path)
    assert result.returncode == 0
    assert result.stdout == "v0.3.0-rc.18\n"

    git(tmp_path, "tag", "v0.3.0")
    assert resolve(tmp_path).stdout == "v0.3.0\n"
    for tag in ("v01.2.3", "v0.3.0+build", "v0.3.0-rc.0", "vX", "latest"):
        git(tmp_path, "tag", tag)
    result = resolve(tmp_path)
    assert result.returncode == 0
    assert result.stdout == "v0.3.0\n"


def test_empty_and_missing_repositories_fail(tmp_path: Path) -> None:
    git(tmp_path, "init")
    for repo in (tmp_path, tmp_path / "missing"):
        result = resolve(repo)
        assert result.returncode != 0
        assert result.stdout == ""
        assert result.stderr
