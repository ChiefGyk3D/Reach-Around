# SPDX-License-Identifier: Apache-2.0
"""Exercise the Containerfile apt layer with controlled transient failures."""

import os
import subprocess
import tempfile
from pathlib import Path


def test_apt_retry(tmp_path: Path) -> None:
    containerfile = (Path(__file__).resolve().parents[1] / "Containerfile").read_text()
    layer = containerfile.split("# Retry transient apt failures.\nRUN ", 1)[1].split(
        "\nRUN ", 1
    )[0]
    script = layer.replace("\\\n", " ")
    commands = tmp_path / "bin"
    commands.mkdir()
    apt = commands / "apt-get"
    apt.write_text(
        '#!/bin/sh\necho "$1" >> "$LOG"\n'
        'if [ "$1" = update ]; then\n'
        '  n=$(cat "$COUNT" 2>/dev/null || echo 0)\n'
        '  n=$((n + 1)); echo "$n" > "$COUNT"\n'
        '  [ "$n" -ge "$SUCCEED_ON" ]\n'
        "fi\n"
    )
    apt.chmod(0o755)
    for command in ("sleep", "rm"):
        stub = commands / command
        stub.write_text(
            '#!/bin/sh\necho "'
            + command
            + (" $*" if command == "sleep" else "")
            + '" >> "$LOG"\n'
        )
        stub.chmod(0o755)
    for succeed_on, expected, code in (
        (1, ["update", "install", "rm"], 0),
        (2, ["update", "sleep 1", "update", "install", "rm"], 0),
        (9, ["update", "sleep 1", "update", "sleep 2", "update"], 1),
    ):
        log = tmp_path / "log"
        count = tmp_path / "count"
        log.unlink(missing_ok=True)
        count.unlink(missing_ok=True)
        result = subprocess.run(  # noqa: S603 - repository-owned Containerfile layer
            ["/bin/sh", "-c", script],
            env={
                **os.environ,
                "PATH": f"{commands}:{os.environ['PATH']}",
                "LOG": str(log),
                "COUNT": str(count),
                "SUCCEED_ON": str(succeed_on),
            },
            check=False,
        )
        assert result.returncode == code
        assert log.read_text().splitlines() == expected


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        test_apt_retry(Path(directory))
