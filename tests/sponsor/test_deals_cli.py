# SPDX-License-Identifier: Apache-2.0
"""CLI coverage for the local deal pipeline."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from reach_around.cli import main
from reach_around.config.deals import DealsConfig
from reach_around.sponsor.notify import AmbiguousDelivery


@pytest.fixture
def config(tmp_path: Path) -> Path:
    path = tmp_path / "site.yaml"
    store = tmp_path.parent / (tmp_path.name + "-store") / "deals.db"
    path.write_text(
        "version: 1\ncreator:\n  name: Example\ntabs:\n"
        "  - id: home\n    title: Home\n    blocks: []\n"
        f"deals:\n  enabled: true\n  store_path: {store}\n",
        encoding="utf-8",
    )
    return path


def run(config: Path, command: str, *args: str) -> int:
    return main(["deals", command, "--config", str(config), *args])


def test_commands(config: Path, tmp_path: Path) -> None:
    assert (
        run(
            config, "add", "--id", "one", "--brand", "Example", "--category", "software"
        )
        == 0
    )
    assert run(config, "move", "--id", "one", "--stage", "sent") == 0
    sent = (datetime.now(UTC).date() - timedelta(days=4)).isoformat()
    assert (
        run(config, "quote-sent", "--id", "quote", "--lead-id", "one", "--date", sent)
        == 0
    )
    assert run(config, "due") == 0
    assert run(config, "notify", "--dry-run") == 0
    assert (
        run(
            config, "export", "--format", "json", "--out", str(tmp_path / "export.json")
        )
        == 0
    )
    backup = tmp_path / "backup.json"
    assert run(config, "backup", "--out", str(backup)) == 0
    assert run(config, "backup", "--out", str(backup)) == 2
    assert run(config, "restore", "--input", str(backup)) == 2
    assert run(config, "release", "--date", sent) == 2
    assert run(config, "release", "--date", sent, "--force") == 0


def test_notify(config: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    messages: list[object] = []

    class FakeTransport:
        def __init__(self, settings: object) -> None:
            pass

        def send(self, message: object) -> None:
            messages.append(message)

    monkeypatch.setattr("reach_around.commands.deals.PushoverTransport", FakeTransport)
    assert (
        run(
            config, "add", "--id", "one", "--brand", "Example", "--category", "software"
        )
        == 0
    )
    sent = (datetime.now(UTC).date() - timedelta(days=4)).isoformat()
    assert (
        run(config, "quote-sent", "--id", "quote", "--lead-id", "one", "--date", sent)
        == 0
    )
    assert run(config, "notify", "--dry-run") == 0
    assert not messages
    assert run(config, "notify") == 0
    assert len(messages) == 1


def test_ambiguous(config: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeTransport:
        def __init__(self, settings: object) -> None:
            pass

        def send(self, message: object) -> None:
            raise AmbiguousDelivery()

    monkeypatch.setattr("reach_around.commands.deals.PushoverTransport", FakeTransport)
    assert (
        run(
            config, "add", "--id", "one", "--brand", "Example", "--category", "software"
        )
        == 0
    )
    sent = (datetime.now(UTC).date() - timedelta(days=4)).isoformat()
    assert (
        run(config, "quote-sent", "--id", "quote", "--lead-id", "one", "--date", sent)
        == 0
    )
    assert run(config, "notify") == 3


@pytest.mark.parametrize(
    "kwargs", [{"store_path": "../deals.db"}, {"pushover_token_env": "a" * 30}]
)
def test_config_refuses_unsafe_values(kwargs: dict[str, str]) -> None:
    with pytest.raises(ValidationError):
        DealsConfig.model_validate(kwargs)


@pytest.mark.parametrize(
    "path",
    ["relative.db", "/example/../deals.db", "/example/bad\nname", "/example/store/"],
)
def test_store_path_requires_safe_absolute_file(path: str) -> None:
    with pytest.raises(ValidationError):
        DealsConfig(enabled=True, store_path=path)


def test_enabled_store_requires_path() -> None:
    with pytest.raises(ValidationError):
        DealsConfig(enabled=True)


def test_site_directory_name_is_allowed() -> None:
    assert DealsConfig(enabled=True, store_path="/example/site/deals.db").store_path


def test_store_inside_config_directory_refused(
    config: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    text = config.read_text(encoding="utf-8")
    old = next(line for line in text.splitlines() if "store_path:" in line)
    config.write_text(
        text.replace(old, f"  store_path: {config.parent / 'private' / 'deals.db'}"),
        encoding="utf-8",
    )
    assert run(config, "due") == 2
    error = capsys.readouterr().err
    assert "config directory" in error
    assert str(config.parent) not in error


def test_store_inside_git_work_tree_refused(
    config: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path.parent / (tmp_path.name + "-repo")
    repo.mkdir(mode=0o700)
    (repo / ".git").mkdir()
    text = config.read_text(encoding="utf-8")
    old = next(line for line in text.splitlines() if "store_path:" in line)
    config.write_text(
        text.replace(old, f"  store_path: {repo / 'private' / 'deals.db'}"),
        encoding="utf-8",
    )
    assert run(config, "due") == 2
    assert "inside a git work tree" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("version", "label"),
    [
        (0, "store schema version is not supported"),
        (999, "store schema is newer than this version"),
    ],
)
def test_schema_refusal_label(
    config: Path, version: int, label: str, capsys: pytest.CaptureFixture[str]
) -> None:
    import sqlite3

    line = next(
        line for line in config.read_text().splitlines() if "store_path:" in line
    )
    store_path = Path(line.split(": ", 1)[1])
    store_path.parent.mkdir(mode=0o700)
    with sqlite3.connect(store_path) as db:
        db.execute("CREATE TABLE deal_schema (version INTEGER NOT NULL)")
        db.execute("INSERT INTO deal_schema VALUES (?)", (version,))
    assert run(config, "due") == 2
    assert capsys.readouterr().err == f"error: deal store refused: {label}\n"
