# SPDX-License-Identifier: Apache-2.0
"""``check --staging`` refuses a config that leaves page.noindex off (#1030).

page.noindex defaults to off (#443), so a staging host stays indexable until its
own config sets it. Every name here is synthetic (fake brand, example.com).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from reach_around.cli import main


def doc(noindex: Any = None) -> dict[str, Any]:
    data: dict[str, Any] = {
        "version": 1,
        "creator": {"name": "Example Creator"},
        "tabs": [
            {
                "id": "start",
                "title": "Start",
                "blocks": [
                    {"id": "one", "title": "One", "url": "https://example.com/"}
                ],
            }
        ],
    }
    if noindex is not None:
        data["page"] = {"url": "https://staging.example.com", "noindex": noindex}
    return data


def run_check(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, data: Any, *extra: str
) -> tuple[int, dict[str, Any]]:
    path = tmp_path / "site.yaml"
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    code = main(["check", "--config", str(path), "--format", "json", *extra])
    return code, json.loads(capsys.readouterr().out)


def error_kinds(report: dict[str, Any]) -> list[str]:
    return [e["kind"] for e in report["errors"]]


def test_staging_fails_when_noindex_is_unset(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    code, report = run_check(capsys, tmp_path, doc(), "--staging")
    assert code == 2
    assert error_kinds(report) == ["staging_indexable"]
    assert report["errors"][0]["field"] == "page.noindex"


def test_staging_fails_when_noindex_is_false(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    code, report = run_check(capsys, tmp_path, doc(False), "--staging")
    assert code == 2 and error_kinds(report) == ["staging_indexable"]


def test_staging_passes_when_noindex_is_true(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    code, report = run_check(capsys, tmp_path, doc(True), "--staging")
    assert code == 0 and report["errors"] == []


def test_without_the_flag_an_indexable_config_is_fine(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    code, report = run_check(capsys, tmp_path, doc())
    assert code == 0 and report["errors"] == []


def test_staging_and_production_cannot_be_combined(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    path = tmp_path / "site.yaml"
    path.write_text(yaml.safe_dump(doc(True), sort_keys=False), encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        main(["check", "--config", str(path), "--staging", "--production"])
    assert exc.value.code == 2
    capsys.readouterr()


def test_the_plain_sentence_names_a_fix(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    path = tmp_path / "site.yaml"
    path.write_text(yaml.safe_dump(doc(), sort_keys=False), encoding="utf-8")
    code = main(["check", "--config", str(path), "--staging"])
    out = capsys.readouterr().out
    assert code == 2 and "noindex: true" in out
