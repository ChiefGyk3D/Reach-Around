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
    # Concurrent runs would wipe each other's directory; TMPDIR is used instead.
    assert all("--basetemp" not in option for option in addopts)


def test_gate_defaults_tmpdir() -> None:
    gate = (Path(__file__).resolve().parents[1] / "scripts" / "gate.sh").read_text()
    assert '[ -z "${TMPDIR:-}" ]' in gate
    assert '[ -d "${HOME:-}/.local/share/reach-around-dev" ]' in gate
    assert 'if mkdir -p "${HOME:-}/.local/share/reach-around-dev/tmp"; then' in gate
    assert 'export TMPDIR="${HOME:-}/.local/share/reach-around-dev/tmp"' in gate
