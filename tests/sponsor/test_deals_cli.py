# SPDX-License-Identifier: Apache-2.0
"""CLI coverage for the local deal pipeline."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from reach_around.cli import main
from reach_around.config.deals import DealsConfig
from reach_around.sponsor.deals_store import StaleClaim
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


def test_stale_claim_cli(
    config: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def stale(*args: object, **kwargs: object) -> None:
        raise StaleClaim("private detail")

    monkeypatch.setattr("reach_around.commands.deals.notify_due", stale)
    assert run(config, "notify") == 3
    assert capsys.readouterr().err == "error: delivery outcome unknown; claim kept\n"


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


@pytest.mark.parametrize(
    "defect, label",
    [
        ("quote", "backup has an orphaned reference"),
        ("deal", "backup has an orphaned reference"),
        ("reminder", "backup has an orphaned reference"),
        ("active", "backup has more than one active quote"),
        ("delivery", "backup has an invalid delivery record"),
        ("sequence", "backup has an invalid sequence"),
        ("collision", "backup has colliding sequences"),
    ],
)
def test_restore_rejects_invalid_references_atomically(
    config: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    defect: str,
    label: str,
) -> None:
    import json
    from dataclasses import asdict
    from datetime import date

    from reach_around.sponsor.deals import Deal, Lead, QuoteRef, Reminder, Stage
    from reach_around.sponsor.deals_store import KINDS, DealStore

    today = date(2026, 1, 1)
    with DealStore(tmp_path / "source.db") as source:
        source.put("lead", Lead("l", "Brand", "software", Stage.NEW, today))
        source.put("quote", QuoteRef("q", "l", today))
        source.put("deal", Deal("l", "software", today, today, "d"))
        source.put("reminder", Reminder("l", "follow-up due", today, "r"))
        backup = source.backup(tmp_path, "tampered.json")
    payload = json.loads(backup.read_text())
    if defect in ("quote", "deal", "reminder"):
        payload["records"][defect][0]["lead_id"] = "missing"
    elif defect == "active":
        payload["records"]["quote"].append(asdict(QuoteRef("q2", "l", today)))
    elif defect == "sequence":
        payload["sequence"] = 2**100
    elif defect == "collision":
        payload["sequence"] = 5
        payload["records"]["lead"][0]["stage_seq"] = 5
        payload["records"]["quote"][0]["expiry_seq"] = 5
    else:
        payload["deliveries"] = [
            {"day": "2026-01-01", "state": "claimed", "claimed_at": "invalid"}
        ]
    backup.write_text(json.dumps(payload, default=str))
    assert run(config, "restore", "--input", str(backup)) == 2
    assert label in capsys.readouterr().err
    store_path = tmp_path.parent / (tmp_path.name + "-store") / "deals.db"
    with DealStore(store_path) as target:
        assert all(not target.records(kind) for kind in KINDS)
        assert not target.db.query("SELECT * FROM deliveries")
        assert target.db.query("SELECT value FROM deal_sequence")[0][0] == 0


@pytest.mark.parametrize("extension", ["json", "csv"])
@pytest.mark.parametrize(
    ("day", "state", "stamp"),
    [
        ("2026-01-01", "claimed", "not-iso"),
        ("2026-01-01", "claimed", "2026-01-01T12:00:00:xyz12345"),
        ("2026-01-01", "claimed", "2026-01-01T12:00:00:" + "a" * 33),
        ("2026-01-01", "claimed", "2026-01-01T12:00:00\x00"),
        ("2026-01-01", "claimed", "2026-01-01T12:00:00\n"),
        ("2026-01-01", "claimed", ""),
        ("2026-02-30", "claimed", "2026-01-01T12:00:00"),
        ("2026-01-01", "invalid", "2026-01-01T12:00:00"),
    ],
)
def test_restore_rejects_invalid_deliveries_atomically(
    config: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    extension: str,
    day: str,
    state: str,
    stamp: str,
) -> None:
    import csv
    import json
    from datetime import date

    from reach_around.sponsor.deals import Lead, Stage
    from reach_around.sponsor.deals_store import KINDS, DealStore

    with DealStore(tmp_path / "source.db") as source:
        source.put("lead", Lead("l", "Brand", "software", Stage.NEW, date(2026, 1, 1)))
        backup = source.backup(tmp_path, f"tampered.{extension}")
    if extension == "json":
        payload = json.loads(backup.read_text())
        payload["deliveries"] = [{"day": day, "state": state, "claimed_at": stamp}]
        backup.write_text(json.dumps(payload))
    else:
        with backup.open("a", newline="") as stream:
            writer = csv.writer(stream)
            for field, value in (("day", day), ("state", state), ("claimed_at", stamp)):
                writer.writerow(("delivery", day, field, value))
    assert run(config, "restore", "--input", str(backup)) == 2
    assert "backup has an invalid delivery record" in capsys.readouterr().err
    store_path = tmp_path.parent / (tmp_path.name + "-store") / "deals.db"
    with DealStore(store_path) as target:
        assert all(not target.records(kind) for kind in KINDS)
        assert not target.db.query("SELECT * FROM deliveries")
        assert target.db.query("SELECT value FROM deal_sequence")[0][0] == 0


def test_restore_overflow_has_fixed_label(
    config: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def fail(*args: object) -> None:
        raise OverflowError("private detail")

    monkeypatch.setattr("reach_around.commands.deals.DealStore.restore", fail)
    assert run(config, "restore", "--input", str(tmp_path / "backup.json")) == 2
    assert (
        capsys.readouterr().err
        == "error: deal store refused: backup could not be restored\n"
    )


def test_interrupt_cli(
    config: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    class InterruptedTransport:
        def __init__(self, settings: object) -> None:
            pass

        def send(self, message: object) -> None:
            raise KeyboardInterrupt

    monkeypatch.setattr(
        "reach_around.commands.deals.PushoverTransport", InterruptedTransport
    )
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
    capsys.readouterr()
    assert run(config, "notify") == 3
    assert capsys.readouterr().err == "error: delivery outcome unknown; claim kept\n"


@pytest.mark.parametrize("command", ["due", "export", "backup", "notify"])
def test_unreadable_database_label(
    config: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], command: str
) -> None:
    store = tmp_path.parent / (tmp_path.name + "-store") / "deals.db"
    store.parent.mkdir(mode=0o700)
    store.write_bytes(b"not a SQLite database")
    options = {
        "due": (),
        "export": ("--format", "json", "--out", str(tmp_path / "out.json")),
        "backup": ("--out", str(tmp_path / "backup.json")),
        "notify": ("--dry-run",),
    }
    assert run(config, command, *options[command]) == 2
    assert capsys.readouterr().err == (
        "error: deal store refused: store is not a readable database\n"
    )


def test_sequence_exhausted_cli(
    config: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import sqlite3

    assert (
        run(
            config, "add", "--id", "one", "--brand", "Example", "--category", "software"
        )
        == 0
    )
    store = tmp_path.parent / (tmp_path.name + "-store") / "deals.db"
    with sqlite3.connect(store) as db:
        db.execute("UPDATE deal_sequence SET value = ?", (2**63 - 1,))
    capsys.readouterr()
    assert run(config, "move", "--id", "one", "--stage", "sent") == 2
    assert (
        capsys.readouterr().err
        == "error: deal store refused: sequence counter is exhausted\n"
    )


@pytest.mark.parametrize("command", ["due", "export", "backup", "notify"])
@pytest.mark.parametrize(
    "failure", ["truncated", "missing_table", "integrity", "database"]
)
def test_database_failures_are_redacted(
    config: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    failure: str,
) -> None:
    import sqlite3

    assert (
        run(
            config, "add", "--id", "one", "--brand", "Example", "--category", "software"
        )
        == 0
    )
    store = tmp_path.parent / (tmp_path.name + "-store") / "deals.db"
    if failure == "truncated":
        store.write_bytes(store.read_bytes()[:100])
    elif failure == "missing_table":
        with sqlite3.connect(store) as db:
            db.execute("DROP TABLE deal_records")
    else:

        def fail(*args: object, **kwargs: object) -> None:
            if failure == "integrity":
                raise sqlite3.IntegrityError("private detail")
            raise sqlite3.DatabaseError("private detail")

        if command in ("due", "notify"):
            monkeypatch.setattr("reach_around.commands.deals.DealStore.refresh", fail)
        elif command == "export":
            monkeypatch.setattr(
                "reach_around.commands.deals.DealStore.export_json", fail
            )
        else:
            monkeypatch.setattr("reach_around.commands.deals.DealStore.backup", fail)
    options = {
        "due": (),
        "export": ("--format", "json", "--out", str(tmp_path / "out.json")),
        "backup": ("--out", str(tmp_path / "backup.json")),
        "notify": ("--dry-run",),
    }
    capsys.readouterr()
    assert run(config, command, *options[command]) == 2
    assert (
        capsys.readouterr().err
        == "error: deal store refused: store is not a readable database\n"
    )
