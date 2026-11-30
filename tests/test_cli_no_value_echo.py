# SPDX-License-Identifier: Apache-2.0
"""The real commands never print a rejected config value (#999).

Text and JSON renderers alike. The structured pydantic errors (``errors()``,
``json()``) are covered in ``tests/config/test_validation_input_free.py`` (#1005).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from reach_around.cli import main
from reach_around.preview import Preview, _error_page

CANARY = "canary-secret"

CASES = {
    "favicon": {"creator": {"favicon": f"credentials/CON.{CANARY}.png"}},
    "favicon-name": {"creator": {"favicon": f"{CANARY}-api-key.txt"}},
    "avatar": {
        "creator": {"avatar": f"http://user:{CANARY}@example.test/a.png?sig={CANARY}"}
    },
    "link-image": {"link": {"image": f"credentials/CON.{CANARY}.png"}},
}


def write(tmp_path: Path, case: dict[str, Any]) -> Path:
    link = {"id": "one", "title": "One", "url": "https://example.com/1"}
    link.update(case.get("link", {}))
    data = {
        "version": 1,
        "creator": {"name": "C", **case.get("creator", {})},
        "tabs": [{"id": "a", "title": "A", "blocks": [link]}],
    }
    path = tmp_path / "site.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


@pytest.mark.parametrize("name", sorted(CASES))
def test_check_and_build_never_print_the_value(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    config = write(tmp_path, CASES[name])
    out = tmp_path / "out"
    # check exits 2 on a config problem, build exits 1; both are non-zero.
    for argv, expected in (
        (["check", "--config", str(config)], 2),
        (["check", "--config", str(config), "--format", "json"], 2),
        (["build", "--config", str(config), "--out", str(out)], 1),
    ):
        code = main(argv)
        captured = capsys.readouterr()
        assert code == expected, argv
        assert CANARY not in captured.out + captured.err, argv
        assert "Traceback" not in captured.out + captured.err, argv
    assert not out.exists()


@pytest.mark.parametrize("name", sorted(CASES))
def test_the_preview_error_page_never_shows_the_value(
    tmp_path: Path, name: str
) -> None:
    config = write(tmp_path, CASES[name])
    preview = Preview(config, "127.0.0.1", 0, None)
    try:
        assert preview.error is not None
        assert CANARY not in preview.error
        assert CANARY.encode() not in _error_page(preview.error)
    finally:
        preview.close()
