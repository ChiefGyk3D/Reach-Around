# SPDX-License-Identifier: Apache-2.0
"""Exercise anonymous browser requests in a minimal Node browser."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest


def test_anon_browser() -> None:
    node = shutil.which("node")
    if not node:
        if os.environ.get("CI") is not None:
            pytest.fail("node is required in CI")
        pytest.skip("node is not installed")
    subprocess.run([node, str(Path(__file__).with_name("anon_logic.mjs"))], check=True)  # noqa: S603
