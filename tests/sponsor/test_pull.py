# SPDX-License-Identifier: Apache-2.0
"""Tests for owner-side quote pull and delete with read-back verification (#642)."""

from __future__ import annotations

import fcntl
import json
import os
import stat
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from reach_around.net.egress import RawResponse, TransportRequest
from reach_around.sponsor.deals_store import DealStore
from reach_around.sponsor.pull import (
    PullError,
    PullSettings,
    pull_quotes,
    quotes_archive_path,
    quotes_lock_path,
)

TOKEN = "a" * 40
NOW = datetime(2026, 11, 20, 14, 0, tzinfo=UTC)


def _sample_quote(ref: str, brand: str = "Acme Gear") -> dict[str, object]:
    return {
        "ref": ref,
        "created_ts": 1_795_096_800_000,
        "currency": "USD",
        "selection_json": (
            '{"lines":[{"id":"live-twitch","quantity":2}],'
            '"modifiers":[],"bundled":false}'
        ),
        "n": 1,
        "total_low_cents": 51200,
        "total_high_cents": 96000,
        "name": "Pat Sponsor",
        "email": "pat@brand.example",
        "brand": brand,
        "budget": "1500 USD",
        "notes": "Interested in a Q4 stream.",
        "table_as_of": "2026-11-15",
        "valid_until": "2026-12-20",
    }


class FakeWorkerTransport:
    def __init__(
        self,
        quotes: list[dict[str, object]],
        *,
        sticky_delete: bool = False,
        page_size: int = 50,
        bad_delete_body: bytes | None = None,
    ) -> None:
        self.quotes = list(quotes)
        self.sticky_delete = sticky_delete
        self.page_size = page_size
        self.bad_delete_body = bad_delete_body
        self.calls: list[TransportRequest] = []

    def __call__(self, req: TransportRequest) -> RawResponse:
        self.calls.append(req)
        assert req.headers.get("Authorization") == f"Bearer {TOKEN}"
        if req.method == "GET" and req.path == "/k/quote/admin/pull":
            body = json.dumps({"quotes": self.quotes[: self.page_size]}).encode("utf-8")
            return RawResponse(200, {}, body)
        if req.method == "DELETE" and req.path.startswith("/k/quote/admin/"):
            ref = req.path.removeprefix("/k/quote/admin/")
            if self.bad_delete_body is not None:
                return RawResponse(200, {}, self.bad_delete_body)
            if not self.sticky_delete:
                self.quotes = [q for q in self.quotes if q["ref"] != ref]
            body = json.dumps({"deleted": True, "ref": ref}).encode("utf-8")
            return RawResponse(200, {}, body)
        return RawResponse(404, {}, b"{}")


def test_pull_dry_run_makes_no_writes_or_deletes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("QUOTE_ADMIN_TOKEN", TOKEN)
    tx = FakeWorkerTransport([_sample_quote("ABCDEF1234567890")])
    with DealStore(
        tmp_path / "deals.sqlite", clock=lambda: date(2026, 11, 20)
    ) as store:
        result = pull_quotes(
            store,
            PullSettings("https://links.example.test", "QUOTE_ADMIN_TOKEN"),
            execute=False,
            transport=tx,
            now=NOW,
        )
        assert result.fetched == 1
        assert result.imported == 0
        assert result.deleted == 0
        assert result.refs == ("ABCDEF1234567890",)
        assert store.records("lead") == []
        assert not quotes_archive_path(store).exists()
        assert [c.method for c in tx.calls] == ["GET"]


def test_pull_apply_persists_full_quote_locally_before_delete_and_readback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("QUOTE_ADMIN_TOKEN", TOKEN)
    q1 = _sample_quote("ABCDEF1234567890", "Acme Gear")
    q2 = _sample_quote("1234567890ABCDEF", "Beta Labs")
    tx = FakeWorkerTransport([q1, q2])
    with DealStore(
        tmp_path / "deals.sqlite", clock=lambda: date(2026, 11, 20)
    ) as store:
        result = pull_quotes(
            store,
            PullSettings("https://links.example.test", "QUOTE_ADMIN_TOKEN"),
            execute=True,
            transport=tx,
            now=NOW,
        )
        assert result.fetched == 2
        assert result.imported == 2
        assert result.deleted == 2
        assert result.verified is True
        assert result.has_more is False
        lead_ids = sorted(r.id for r in store.records("lead"))
        assert lead_ids == ["quote-1234567890abcdef", "quote-abcdef1234567890"]
        assert [c.method for c in tx.calls] == ["GET", "DELETE", "DELETE", "GET"]
        assert tx.quotes == []

        # Full quote fields must be durably persisted owner-only (0o600) locally.
        archive = quotes_archive_path(store)
        assert result.archive_path == archive
        assert stat.S_IMODE(archive.stat().st_mode) == 0o600
        saved = json.loads(archive.read_text(encoding="utf-8"))
        assert saved["quotes"]["ABCDEF1234567890"] == q1
        assert saved["quotes"]["1234567890ABCDEF"] == q2


def test_pull_apply_paginates_51_quotes_and_reports_has_more_on_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("QUOTE_ADMIN_TOKEN", TOKEN)
    fifty_one = [_sample_quote(f"QUOTE{i:011d}", f"Brand {i}") for i in range(51)]
    tx = FakeWorkerTransport(fifty_one, page_size=50)
    with DealStore(
        tmp_path / "deals.sqlite", clock=lambda: date(2026, 11, 20)
    ) as store:
        result = pull_quotes(
            store,
            PullSettings("https://links.example.test", "QUOTE_ADMIN_TOKEN"),
            execute=True,
            transport=tx,
            now=NOW,
        )
        assert result.fetched == 51
        assert result.imported == 51
        assert result.deleted == 51
        assert result.verified is True
        assert result.has_more is False
        assert tx.quotes == []
        saved = json.loads(quotes_archive_path(store).read_text(encoding="utf-8"))
        assert len(saved["quotes"]) == 51
        assert saved["quotes"]["QUOTE00000000050"]["brand"] == "Brand 50"

    # Bounded max_pages=1 stops after page 1 and reports has_more=True, verified=False.
    tx2 = FakeWorkerTransport(fifty_one, page_size=50)
    with DealStore(
        tmp_path / "deals2.sqlite", clock=lambda: date(2026, 11, 20)
    ) as store2:
        capped = pull_quotes(
            store2,
            PullSettings("https://links.example.test", "QUOTE_ADMIN_TOKEN"),
            execute=True,
            transport=tx2,
            now=NOW,
            max_pages=1,
        )
        assert capped.fetched == 50
        assert capped.deleted == 50
        assert capped.has_more is True
        assert capped.verified is False
        assert len(tx2.quotes) == 1


def test_pull_apply_fails_closed_when_readback_still_sees_deleted_ref(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("QUOTE_ADMIN_TOKEN", TOKEN)
    tx = FakeWorkerTransport([_sample_quote("ABCDEF1234567890")], sticky_delete=True)
    with DealStore(
        tmp_path / "deals.sqlite", clock=lambda: date(2026, 11, 20)
    ) as store:
        with pytest.raises(PullError, match="read-back verification failed"):
            pull_quotes(
                store,
                PullSettings("https://links.example.test", "QUOTE_ADMIN_TOKEN"),
                execute=True,
                transport=tx,
                now=NOW,
            )


def test_pull_settings_token_and_delete_response_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(ValueError):
        PullSettings("http://links.example.test", "QUOTE_ADMIN_TOKEN")
    with pytest.raises(ValueError):
        PullSettings("https://links.example.test?x=1", "QUOTE_ADMIN_TOKEN")
    with pytest.raises(ValueError):
        PullSettings("https://links.example.test/unexpected", "QUOTE_ADMIN_TOKEN")

    monkeypatch.delenv("QUOTE_ADMIN_TOKEN", raising=False)
    with DealStore(
        tmp_path / "deals.sqlite", clock=lambda: date(2026, 11, 20)
    ) as store:
        with pytest.raises(PullError, match="missing or short token"):
            pull_quotes(
                store,
                PullSettings("https://links.example.test", "QUOTE_ADMIN_TOKEN"),
                transport=FakeWorkerTransport([]),
            )

    monkeypatch.setenv("QUOTE_ADMIN_TOKEN", TOKEN)
    for bad_body in (b"[]", b"x" * (16 * 1024 + 1)):
        tx = FakeWorkerTransport(
            [_sample_quote("ABCDEF1234567890")], bad_delete_body=bad_body
        )
        with DealStore(
            tmp_path / "deals_bad.sqlite", clock=lambda: date(2026, 11, 20)
        ) as store_bad:
            with pytest.raises(PullError):
                pull_quotes(
                    store_bad,
                    PullSettings("https://links.example.test", "QUOTE_ADMIN_TOKEN"),
                    execute=True,
                    transport=tx,
                    now=NOW,
                )


def test_pull_apply_fsyncs_parent_dir_before_remote_delete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("QUOTE_ADMIN_TOKEN", TOKEN)
    events: list[str] = []
    real_fsync = os.fsync

    def spy_fsync(fd: int) -> None:
        st = os.fstat(fd)
        if stat.S_ISDIR(st.st_mode):
            events.append("dir_fsync")
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", spy_fsync)
    base_tx = FakeWorkerTransport([_sample_quote("ABCDEF1234567890")])

    def recording_tx(req: TransportRequest) -> RawResponse:
        if req.method == "DELETE":
            events.append("delete")
        return base_tx(req)

    with DealStore(
        tmp_path / "deals.sqlite", clock=lambda: date(2026, 11, 20)
    ) as store:
        pull_quotes(
            store,
            PullSettings("https://links.example.test", "QUOTE_ADMIN_TOKEN"),
            execute=True,
            transport=recording_tx,
            now=NOW,
        )
    assert "dir_fsync" in events
    assert "delete" in events
    assert events.index("dir_fsync") < events.index("delete")


def test_pull_rejects_fifo_and_symlink_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("QUOTE_ADMIN_TOKEN", TOKEN)
    tx = FakeWorkerTransport([_sample_quote("ABCDEF1234567890")])

    with DealStore(
        tmp_path / "fifo_deals.sqlite", clock=lambda: date(2026, 11, 20)
    ) as store_fifo:
        fifo_path = quotes_archive_path(store_fifo)
        os.mkfifo(fifo_path, 0o600)
        with pytest.raises(PullError, match="non-regular"):
            pull_quotes(
                store_fifo,
                PullSettings("https://links.example.test", "QUOTE_ADMIN_TOKEN"),
                execute=True,
                transport=tx,
                now=NOW,
            )

    with DealStore(
        tmp_path / "sym_deals.sqlite", clock=lambda: date(2026, 11, 20)
    ) as store_sym:
        target = tmp_path / "real.json"
        target.write_text('{"version":1,"quotes":{}}', encoding="utf-8")
        quotes_archive_path(store_sym).symlink_to(target)
        with pytest.raises(PullError, match="unsafe"):
            pull_quotes(
                store_sym,
                PullSettings("https://links.example.test", "QUOTE_ADMIN_TOKEN"),
                execute=True,
                transport=tx,
                now=NOW,
            )


def test_pull_dry_run_sets_has_more_when_full_page_returned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("QUOTE_ADMIN_TOKEN", TOKEN)
    fifty = [_sample_quote(f"QUOTE{i:011d}", f"Brand {i}") for i in range(50)]
    tx = FakeWorkerTransport(fifty, page_size=50)
    with DealStore(
        tmp_path / "deals.sqlite", clock=lambda: date(2026, 11, 20)
    ) as store:
        result = pull_quotes(
            store,
            PullSettings("https://links.example.test", "QUOTE_ADMIN_TOKEN"),
            execute=False,
            transport=tx,
            now=NOW,
        )
        assert result.fetched == 50
        assert result.has_more is True
        assert [c.method for c in tx.calls] == ["GET"]


def test_pull_apply_fails_closed_when_archive_lock_is_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("QUOTE_ADMIN_TOKEN", TOKEN)
    tx = FakeWorkerTransport([_sample_quote("ABCDEF1234567890")])
    with DealStore(
        tmp_path / "deals.sqlite", clock=lambda: date(2026, 11, 20)
    ) as store:
        lock_file = quotes_lock_path(quotes_archive_path(store))
        fd = os.open(lock_file, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with pytest.raises(PullError, match="another pull is already running"):
                pull_quotes(
                    store,
                    PullSettings("https://links.example.test", "QUOTE_ADMIN_TOKEN"),
                    execute=True,
                    transport=tx,
                    now=NOW,
                )
            assert tx.calls == []
            assert not quotes_archive_path(store).exists()
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
