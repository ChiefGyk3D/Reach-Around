# SPDX-License-Identifier: Apache-2.0
"""Tests for owner-side quote pull and delete with read-back verification (#642)."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from reach_around.net.egress import RawResponse, TransportRequest
from reach_around.sponsor.deals_store import DealStore
from reach_around.sponsor.pull import PullError, PullSettings, pull_quotes

TOKEN = "a" * 40
NOW = datetime(2026, 11, 20, 14, 0, tzinfo=UTC)


def _sample_quote(ref: str, brand: str = "Acme Gear") -> dict[str, object]:
    return {
        "ref": ref,
        "created_ts": 1_795_096_800_000,
        "currency": "USD",
        "selection_json": '{"lines":[{"id":"live-twitch","quantity":2}]}',
        "line_count": 1,
        "total_low_cents": 51200,
        "total_high_cents": 96000,
        "name": "Pat Sponsor",
        "email": "pat@brand.example",
        "brand": brand,
        "budget": "1500 USD",
        "notes": "Interested in a Q4 stream.",
        "table_as_of": "2026-11-15",
    }


class FakeWorkerTransport:
    def __init__(
        self, quotes: list[dict[str, object]], *, sticky_delete: bool = False
    ) -> None:
        self.quotes = list(quotes)
        self.sticky_delete = sticky_delete
        self.calls: list[TransportRequest] = []

    def __call__(self, req: TransportRequest) -> RawResponse:
        self.calls.append(req)
        assert req.headers.get("Authorization") == f"Bearer {TOKEN}"
        if req.method == "GET" and req.path == "/k/quote/admin/pull":
            body = json.dumps({"quotes": self.quotes}).encode("utf-8")
            return RawResponse(200, {}, body)
        if req.method == "DELETE" and req.path.startswith("/k/quote/admin/"):
            ref = req.path.removeprefix("/k/quote/admin/")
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
            apply=False,
            transport=tx,
            now=NOW,
        )
        assert result.fetched == 1
        assert result.imported == 0
        assert result.deleted == 0
        assert result.refs == ("ABCDEF1234567890",)
        assert store.records("lead") == []
        assert [c.method for c in tx.calls] == ["GET"]


def test_pull_apply_imports_deletes_and_verifies_readback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("QUOTE_ADMIN_TOKEN", TOKEN)
    tx = FakeWorkerTransport(
        [
            _sample_quote("ABCDEF1234567890", "Acme Gear"),
            _sample_quote("1234567890ABCDEF", "Beta Labs"),
        ]
    )
    with DealStore(
        tmp_path / "deals.sqlite", clock=lambda: date(2026, 11, 20)
    ) as store:
        result = pull_quotes(
            store,
            PullSettings("https://links.example.test", "QUOTE_ADMIN_TOKEN"),
            apply=True,
            transport=tx,
            now=NOW,
        )
        assert result.fetched == 2
        assert result.imported == 2
        assert result.deleted == 2
        assert result.verified is True
        lead_ids = sorted(r.id for r in store.records("lead"))
        assert lead_ids == ["quote-1234567890abcdef", "quote-abcdef1234567890"]
        # GET (pull), DELETE x2, GET (read-back).
        assert [c.method for c in tx.calls] == ["GET", "DELETE", "DELETE", "GET"]
        assert tx.quotes == []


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
                apply=True,
                transport=tx,
                now=NOW,
            )


def test_pull_settings_and_token_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(ValueError):
        PullSettings("http://links.example.test", "QUOTE_ADMIN_TOKEN")
    with pytest.raises(ValueError):
        PullSettings("https://links.example.test?x=1", "QUOTE_ADMIN_TOKEN")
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
