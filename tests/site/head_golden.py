# SPDX-License-Identifier: Apache-2.0
"""Fixture builds whose complete output must not change when no share key is set.

``render_all`` builds a classic, a sections and a stack (hub plus spoke) site
with every share-preview key unset and returns, per fixture, the SHA-256 of every
file the build wrote. The goldens in ``golden_empty_head/`` were captured by
running this module against ``origin/main`` before the share-preview change.

Regenerate them only from a build of the code they must match:
``python tests/site/head_golden.py OUTDIR`` (run it inside a checkout of that code).
"""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
from datetime import date
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_spoke_pages import raw as spoke_raw

from reach_around.config import SiteConfig
from reach_around.site.build import build_site

TODAY = date(2027, 3, 10)


def _classic(**extra: Any) -> SiteConfig:
    return SiteConfig.model_validate(
        {
            "version": 1,
            "creator": {"name": "Example Creator"},
            "tabs": [
                {
                    "id": "start",
                    "title": "Start",
                    "blocks": [
                        {"id": "one", "title": "One", "url": "https://example.com/1"}
                    ],
                },
                {"id": "more", "title": "More", "blocks": []},
            ],
            **extra,
        }
    )


def fixtures() -> dict[str, SiteConfig]:
    return {
        "classic": _classic(),
        "sections": _classic(page_layout="sections"),
        "stack": SiteConfig.model_validate(spoke_raw()),
    }


def hashes(out: Path) -> dict[str, str]:
    return {
        str(p.relative_to(out)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(out.rglob("*"))
        if p.is_file()
    }


def render_all(work: Path) -> dict[str, dict[str, str]]:
    result = {}
    for name, cfg in fixtures().items():
        out = work / name
        build_site(cfg, out, today=TODAY)
        result[name] = hashes(out)
    return result


if __name__ == "__main__":
    dest = Path(sys.argv[1])
    dest.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        for name, files in render_all(Path(tmp)).items():
            (dest / f"{name}.json").write_text(
                json.dumps(files, indent=1, sort_keys=True) + "\n", encoding="utf-8"
            )
