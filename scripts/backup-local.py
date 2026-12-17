#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Owner-run CLI entry point for local observations and export backups (#1230)."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from reach_around.ops.local_backup import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
