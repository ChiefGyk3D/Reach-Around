# SPDX-License-Identifier: Apache-2.0
"""Build destinations must stay separate from the private deal store."""

from datetime import date
from pathlib import Path
from unittest.mock import patch

import pytest

from kitpdfharness import fake_renderer
from reach_around.cli import main
from reach_around.config import load_site_config
from reach_around.site.build import build_site
from test_kit_pdf_pipeline import CONFIG_YAML, command_args


@pytest.mark.parametrize("relation", ["equal", "inside", "around", "beside"])
def test_kit_output_does_not_overlap_store(
    tmp_path: Path, relation: str, capsys: pytest.CaptureFixture[str]
) -> None:
    store = tmp_path / "private" / "store"
    store.mkdir(parents=True, mode=0o700)
    (store / "keep").write_text("untouched", encoding="utf-8")
    conf = tmp_path / "conf"
    conf.mkdir(mode=0o700)
    cfg = conf / "site.yaml"
    cfg.write_text(
        CONFIG_YAML + f"deals:\n  enabled: true\n  store_path: {store / 'deals.db'}\n",
        encoding="utf-8",
    )
    site, gated = tmp_path / "site", tmp_path / "gated"
    build_site(load_site_config(cfg), site, today=date(2027, 3, 10), gated_out=gated)
    destination = {
        "equal": store,
        "inside": store / "output",
        "around": store.parent,
        "beside": store.parent / "output",
    }[relation]
    before = sorted(store.rglob("*"))
    with patch(
        "reach_around.commands.kit.chromium_renderer", return_value=fake_renderer
    ):
        code = main(command_args(cfg, gated, site, destination))
    captured = capsys.readouterr()
    if relation == "beside":
        assert code == 0, captured.err
        assert (destination / "kit.pdf").is_file()
    else:
        assert code == 1
        assert captured.err == (
            "error: the output directory is the same as, inside or around a "
            "protected directory; choose a separate private directory\n"
        )
    assert sorted(store.rglob("*")) == before
    assert (store / "keep").read_text(encoding="utf-8") == "untouched"


@pytest.mark.parametrize("relation", ["equal", "inside", "around", "beside"])
def test_site_output_does_not_overlap_store(tmp_path: Path, relation: str) -> None:
    store = tmp_path / "private" / "store"
    store.mkdir(parents=True, mode=0o700)
    (store / "keep").write_text("untouched", encoding="utf-8")
    cfg = tmp_path / "site.yaml"
    cfg.write_text(
        "version: 1\ncreator: {name: Example}\ntabs:\n"
        "- {id: home, title: Home, blocks: []}\n"
        f"deals:\n  enabled: true\n  store_path: {store / 'deals.db'}\n",
        encoding="utf-8",
    )
    config = load_site_config(cfg)
    destination = {
        "equal": store,
        "inside": store / "output",
        "around": store.parent,
        "beside": store.parent / "output",
    }[relation]
    before = sorted(store.rglob("*"))
    if relation == "beside":
        build_site(config, destination, today=date(2027, 3, 10))
        assert (destination / "index.html").is_file()
    else:
        with pytest.raises(ValueError) as exc:
            build_site(config, destination, today=date(2027, 3, 10))
        assert str(exc.value) == "build output overlaps the deal store directory"
    assert sorted(store.rglob("*")) == before
    assert (store / "keep").read_text(encoding="utf-8") == "untouched"
