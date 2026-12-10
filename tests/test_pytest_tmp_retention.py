# SPDX-License-Identifier: Apache-2.0
import tomllib
from pathlib import Path


def test_pytest_tmp_retention_config() -> None:
    path = Path(__file__).resolve().parents[1] / "pyproject.toml"
    with path.open("rb") as config_file:
        options = tomllib.load(config_file)["tool"]["pytest"]["ini_options"]

    assert options["tmp_path_retention_policy"] == "failed"
    assert options["tmp_path_retention_count"] == 1
    addopts = options.get("addopts", "")
    if isinstance(addopts, str):
        addopts = [addopts]
    assert all("--basetemp" not in option for option in addopts)
