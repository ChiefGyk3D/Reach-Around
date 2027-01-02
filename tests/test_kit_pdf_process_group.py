# SPDX-License-Identifier: Apache-2.0
"""The renderer runs in its own process group with bounded output (hardening)."""

from __future__ import annotations

import os
import resource
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from reach_around.kit import pdf

_TREE = """
import os, subprocess, sys, time
pids = sys.argv[1]
code = (
    "import signal, time\\n"
    "signal.signal(signal.SIGTERM, signal.SIG_IGN)\\n"
    "time.sleep(300)"
)
kid = subprocess.Popen([sys.executable, "-c", code])
with open(pids, "w") as handle:
    handle.write(str(kid.pid))
time.sleep(300)
"""

_NOISY = """
import sys
sys.stdout.write("o" * (3 * 1024 * 1024))
sys.stderr.write("e" * (3 * 1024 * 1024))
"""


def _alive(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat", encoding="ascii") as handle:
            return handle.read().rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return False


def _wait_gone(pid: int, seconds: float = 5.0) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if not _alive(pid):
            return True
        time.sleep(0.05)
    return not _alive(pid)


def _run(script: Path, *args: str, timeout: int) -> subprocess.CompletedProcess[bytes]:
    return pdf._run_browser(
        [sys.executable, str(script), *args],
        env={"PATH": "/usr/bin:/bin"},
        cwd=script.parent,
        timeout=timeout,
    )


def test_a_timeout_ends_every_descendant(tmp_path: Path) -> None:
    script = tmp_path / "tree.py"
    script.write_text(_TREE, encoding="utf-8")
    pids = tmp_path / "kid.pid"
    kid = 0
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            _run(script, str(pids), timeout=2)
        kid = int(pids.read_text(encoding="ascii"))
        assert _wait_gone(kid), "a descendant of the renderer survived the timeout"
    finally:
        if pids.exists() and not kid:
            kid = int(pids.read_text(encoding="ascii"))
        if kid and _alive(kid):
            os.kill(kid, signal.SIGKILL)


def test_a_clean_exit_still_ends_leftover_descendants(tmp_path: Path) -> None:
    script = tmp_path / "leave.py"
    script.write_text(
        "import subprocess, sys\n"
        "kid = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(300)'],"
        " stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        "open(sys.argv[1], 'w').write(str(kid.pid))\n",
        encoding="utf-8",
    )
    pids = tmp_path / "kid.pid"
    kid = 0
    try:
        done = _run(script, str(pids), timeout=10)
        kid = int(pids.read_text(encoding="ascii"))
        assert done.returncode == 0
        assert _wait_gone(kid), "a leftover descendant survived a clean exit"
    finally:
        if pids.exists() and not kid:
            kid = int(pids.read_text(encoding="ascii"))
        if kid and _alive(kid):
            os.kill(kid, signal.SIGKILL)


def test_captured_output_is_capped(tmp_path: Path) -> None:
    script = tmp_path / "noisy.py"
    script.write_text(_NOISY, encoding="utf-8")
    done = _run(script, timeout=20)
    assert done.returncode == 0
    assert 0 < len(done.stdout) <= pdf.MAX_BROWSER_OUTPUT
    assert 0 < len(done.stderr) <= pdf.MAX_BROWSER_OUTPUT


def test_the_browser_gets_its_own_session(tmp_path: Path) -> None:
    script = tmp_path / "sid.py"
    script.write_text(
        "import os\n"
        "print(os.getsid(0) == os.getpid(), "
        f"os.getsid(0) != {os.getsid(0)})\n",
        encoding="utf-8",
    )
    assert _run(script, timeout=10).stdout.split() == [b"True", b"True"]


def test_the_limit_function_does_no_import_work() -> None:
    import dis

    ops = {i.opname for i in dis.get_instructions(pdf._limit_browser)}
    assert "IMPORT_NAME" not in ops
    assert resource.RLIMIT_CPU is not None
    assert pdf._limit_browser.__globals__["resource"] is resource


def test_a_descendant_that_leaves_the_session_cannot_stall_the_run(
    tmp_path: Path,
) -> None:
    script = tmp_path / "escape.py"
    script.write_text(
        "import os, subprocess, sys\n"
        "code = 'import os, time\\nos.setsid()\\ntime.sleep(300)'\n"
        "kid = subprocess.Popen([sys.executable, '-c', code])\n"
        "open(sys.argv[1], 'w').write(str(kid.pid))\n",
        encoding="utf-8",
    )
    pids = tmp_path / "kid.pid"
    kid = 0
    try:
        start = time.monotonic()
        done = _run(script, str(pids), timeout=20)
        elapsed = time.monotonic() - start
        kid = int(pids.read_text(encoding="ascii"))
        assert done.returncode == 0
        assert elapsed < 8, f"the run was held up for {elapsed:.1f} seconds"
    finally:
        if pids.exists() and not kid:
            kid = int(pids.read_text(encoding="ascii"))
        if kid and _alive(kid):
            os.kill(kid, signal.SIGKILL)


def test_pid_namespace_ends_setsid_escaped_descendant(tmp_path: Path) -> None:
    try:
        unshare = pdf._find_unshare()
    except pdf.PdfError:
        pytest.skip("no trusted unshare binary available")
    probe = subprocess.run(  # noqa: S603 - fixed argv, trusted unshare
        [
            unshare,
            "--user",
            f"--map-user={os.getuid()}",
            "--net",
            "--pid",
            "--fork",
            "--kill-child",
            "--",
            "true",
        ],
        capture_output=True,
        timeout=10,
        check=False,
    )
    if probe.returncode != 0:
        pytest.skip("unprivileged PID namespaces are not available")
    marker = tmp_path / "still_alive"
    script = tmp_path / "escape_ns.py"
    script.write_text(
        "import os, subprocess, sys, time\n"
        f"marker = {str(marker)!r}\n"
        "code = (\n"
        "    'import os, time\\n'\n"
        "    'os.setsid()\\n'\n"
        "    'time.sleep(0.5)\\n'\n"
        '    f\'open({marker!r}, "w").write("alive")\\n\'\n'
        ")\n"
        "subprocess.Popen([sys.executable, '-c', code])\n"
        "time.sleep(0.1)\n",
        encoding="utf-8",
    )
    done = pdf._run_browser(
        [
            unshare,
            "--user",
            f"--map-user={os.getuid()}",
            "--net",
            "--pid",
            "--fork",
            "--kill-child",
            "--",
            sys.executable,
            str(script),
        ],
        env={"PATH": "/usr/bin:/bin"},
        cwd=tmp_path,
        timeout=10,
    )
    assert done.returncode == 0
    time.sleep(0.8)
    assert not marker.exists(), "setsid-escaped descendant survived PID namespace exit"
