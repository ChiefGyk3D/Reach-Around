# SPDX-License-Identifier: Apache-2.0
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from email.message import Message as EmailMessage
from pathlib import Path
from threading import Barrier
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs
from urllib.request import Request

import pytest

from reach_around.sponsor.deals import Lead, Reminder, Stage
from reach_around.sponsor.deals_store import DealSchemaError, DealStore, StaleClaim
from reach_around.sponsor.notify import (
    AmbiguousDelivery,
    DeliveryError,
    Message,
    PushoverSettings,
    PushoverTransport,
    classify_status,
    notify_due,
)


class FakeTransport:
    def __init__(self, error: Exception | None = None) -> None:
        self.messages: list[Message] = []
        self.error = error

    def send(self, message: Message) -> None:
        self.messages.append(message)
        if self.error:
            raise self.error


class Response:
    def __init__(
        self,
        status: int = 200,
        body: bytes = b'{"status":1,"request":"id"}',
        read_error: bool = False,
    ) -> None:
        self.status = status
        self.body = body
        self.read_error = read_error

    def read(self, size: int = -1) -> bytes:
        if self.read_error:
            raise RuntimeError("secret response body")
        chunk, self.body = self.body[:size], self.body[size:]
        return chunk

    def close(self) -> None:
        pass


class Opener:
    def __init__(
        self,
        status: int = 200,
        error: Exception | None = None,
        body: bytes = b'{"status":1,"request":"id"}',
        read_error: bool = False,
    ) -> None:
        self.status = status
        self.error = error
        self.body = body
        self.read_error = read_error
        self.calls: list[tuple[Request, float]] = []

    def open(self, request: Request, timeout: float) -> Response:
        self.calls.append((request, timeout))
        if self.error:
            raise self.error
        return Response(self.status, self.body, self.read_error)


def test_daily_summary(tmp_path: Path) -> None:
    today = date(2026, 1, 4)
    with DealStore(tmp_path / "deals.db") as store:
        store.put(
            "lead",
            Lead(
                "l",
                "Private brand",
                "software",
                Stage.NEW,
                today,
                contact_email="distinctive-contact@example.test",
            ),
        )
        for ident in ("r1", "r2"):
            store.put("reminder", Reminder("l", "follow-up due", today, ident))
        transport = FakeTransport()
        notify_due(store, transport, today)
        notify_due(store, transport, today)
        assert transport.messages == [Message("Deal reminder", "2 items due")]
        assert "distinctive-contact" not in transport.messages[0].body
        notify_due(store, transport, today + timedelta(days=1))
        assert transport.messages[-1].body == "2 items due"
        assert len(transport.messages) == 2


@pytest.mark.parametrize(
    "error", [DeliveryError("failed"), AmbiguousDelivery("unknown")]
)
def test_failure_does_not_mark_or_retry(tmp_path: Path, error: Exception) -> None:
    today = date(2026, 1, 4)
    with DealStore(tmp_path / "deals.db") as store:
        store.put("reminder", Reminder("l", "follow-up due", today, "r"))
        transport = FakeTransport(error)
        with pytest.raises(type(error)):
            notify_due(store, transport, today)
        assert len(transport.messages) == 1
        assert store.due(today)


def test_pushover_fake_and_secrets(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("TOKEN_NAME", "secret-token")
    monkeypatch.setenv("USER_NAME", "secret-user")
    monkeypatch.setattr("socket.socket", lambda *a, **kw: pytest.fail("network"))
    opener = Opener()
    transport = PushoverTransport(PushoverSettings("TOKEN_NAME", "USER_NAME"), opener)
    transport.send(Message("Deal reminder", "2 items due"))
    request, timeout = opener.calls[0]
    assert request.full_url == "https://api.pushover.net/1/messages.json"
    assert timeout == 10
    assert isinstance(request.data, bytes)
    assert parse_qs(request.data.decode())["token"] == ["secret-token"]
    assert parse_qs(request.data.decode())["user"] == ["secret-user"]
    for secret in ("secret-token", "secret-user"):
        assert secret not in repr(transport)
        assert secret not in request.full_url
        assert secret not in str(capsys.readouterr())


def test_status_classification_exhaustive() -> None:
    for status in range(100, 600):
        expected = (
            "definite"
            if 400 <= status <= 499 and status not in (408, 429)
            else "ambiguous"
        )
        assert classify_status(status) == expected


@pytest.mark.parametrize(
    "status", [301, 302, 307, 308, 408, 429, 500, 502, 503, 504, 400, 401, 403, 404]
)
@pytest.mark.parametrize("http_error", [False, True])
def test_rejected_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: int, http_error: bool
) -> None:
    monkeypatch.setenv("TOKEN_NAME", "secret-token")
    monkeypatch.setenv("USER_NAME", "secret-user")
    today = date(2026, 1, 4)
    error = (
        HTTPError("https://example.test", status, "secret", EmailMessage(), None)
        if http_error
        else None
    )
    opener = Opener(status, error)
    transport = PushoverTransport(PushoverSettings("TOKEN_NAME", "USER_NAME"), opener)
    ambiguous = classify_status(status) == "ambiguous"
    with DealStore(tmp_path / "deals.db") as store:
        store.put("reminder", Reminder("l", "follow-up due", today, "r"))
        with pytest.raises(AmbiguousDelivery if ambiguous else DeliveryError) as caught:
            notify_due(store, transport, today)
        assert "secret" not in str(caught.value)
        retry = FakeTransport()
        notify_due(store, retry, today)
        if ambiguous:
            assert not retry.messages
            assert any("Stuck delivery" in line for line in store.due(today))
            store.release_claim(today, force=True)
            notify_due(store, retry, today)
        assert len(retry.messages) == 1


def test_force_and_claim_identity(tmp_path: Path) -> None:
    today = date(2026, 1, 4)
    with DealStore(tmp_path / "deals.db") as store:
        assert store.claim_delivery(today, today, claim_id=":first")
        with pytest.raises(DealSchemaError, match="force is required"):
            store.release_claim(today)
        assert not store.claim_delivery(today, today, claim_id=":second")
        store.release_claim(today, force=True)
        assert store.claim_delivery(today, today, claim_id=":second")
        store._release_after_definite_failure(today, today.isoformat() + ":first")
        assert not store.claim_delivery(today, today)
        store._release_after_definite_failure(today, today.isoformat() + ":second")
        assert store.claim_delivery(today, today)


@pytest.mark.parametrize(
    ("body", "read_error", "definite"),
    [
        (b'{"status":0,"errors":["secret body"]}', False, True),
        (b'{"status":1,"errors":[]}', False, False),
        (b'{"status":1,"errors":["x"]}', False, False),
        (b"", False, False),
        (b"<html>secret body</html>", False, False),
        (b"{bad secret body}", False, False),
        (b'{"status":1', False, False),
        (b"secret body", True, False),
        (b"x" * (16 * 1024 + 1), False, False),
        (b'{"status":true}', False, False),
        (b'{"status":"1"}', False, False),
        (b"[1]", False, False),
        (b"{}", False, False),
    ],
)
def test_pushover_response_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    body: bytes,
    read_error: bool,
    definite: bool,
) -> None:
    monkeypatch.setenv("TOKEN_NAME", "secret-token")
    monkeypatch.setenv("USER_NAME", "secret-user")
    today = date(2026, 1, 4)
    opener = Opener(body=body, read_error=read_error)
    with DealStore(tmp_path / "deals.db") as store:
        store.put("reminder", Reminder("l", "follow-up due", today, "r"))
        with pytest.raises(DeliveryError if definite else AmbiguousDelivery) as caught:
            notify_due(
                store,
                PushoverTransport(PushoverSettings("TOKEN_NAME", "USER_NAME"), opener),
                today,
            )
        for secret in ("secret-token", "secret-user", "secret body"):
            assert secret not in str(caught.value)
            assert secret not in repr(caught.value)
        retry = FakeTransport()
        notify_due(store, retry, today)
        if not definite:
            assert not retry.messages
            assert store.db.query("SELECT state FROM deliveries") == [("claimed",)]
            store.release_claim(today, force=True)
            notify_due(store, retry, today)
        assert len(retry.messages) == 1


def test_stale_sender_cannot_finish_new_claim(tmp_path: Path) -> None:
    today = date(2026, 1, 4)
    with DealStore(tmp_path / "deals.db") as store:
        store.put("reminder", Reminder("l", "follow-up due", today, "r"))

        class InterleavedTransport:
            def send(self, message: Message) -> None:
                store.release_claim(today, force=True)
                assert store.claim_delivery(today, today, claim_id=":second")

        with pytest.raises(StaleClaim):
            notify_due(store, InterleavedTransport(), today)
        assert store.db.query("SELECT state, claimed_at FROM deliveries") == [
            ("claimed", today.isoformat() + ":second")
        ]
        assert all(
            not r.completed
            for r in store.records("reminder")
            if isinstance(r, Reminder)
        )


def test_ambiguous_network_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TOKEN_NAME", "secret-token")
    monkeypatch.setenv("USER_NAME", "secret-user")
    opener = Opener(error=URLError("secret-token secret-user"))
    with pytest.raises(AmbiguousDelivery) as error:
        PushoverTransport(PushoverSettings("TOKEN_NAME", "USER_NAME"), opener).send(
            Message("t", "b")
        )
    assert "secret" not in str(error.value)
    assert len(opener.calls) == 1


def test_missing_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TOKEN_NAME", raising=False)
    monkeypatch.setenv("USER_NAME", "secret-user")
    with pytest.raises(ValueError, match="TOKEN_NAME") as error:
        PushoverTransport(PushoverSettings("TOKEN_NAME", "USER_NAME"), Opener()).send(
            Message("t", "b")
        )
    assert "secret-user" not in str(error.value)


def test_redirect_handler_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from reach_around.sponsor.notify import _NoRedirect

    assert (
        _NoRedirect().redirect_request(None, None, 302, "", {}, "https://other.example")  # type: ignore[no-untyped-call]
        is None
    )
    monkeypatch.setenv("TOKEN_NAME", "token")
    monkeypatch.setenv("USER_NAME", "user")
    today = date(2026, 1, 4)
    error = HTTPError("https://example.test", 302, "redirect", EmailMessage(), None)
    with DealStore(tmp_path / "deals.db") as store:
        store.put("reminder", Reminder("l", "follow-up due", today, "r"))
        with pytest.raises(AmbiguousDelivery):
            notify_due(
                store,
                PushoverTransport(
                    PushoverSettings("TOKEN_NAME", "USER_NAME"), Opener(error=error)
                ),
                today,
            )
        assert any("Stuck delivery" in line for line in store.due(today))


@pytest.mark.parametrize("timeout", [0, -1, 31, float("nan")])
def test_timeout_bounds(timeout: float) -> None:
    with pytest.raises(ValueError):
        PushoverSettings("TOKEN_NAME", "USER_NAME", timeout)


def test_due_reaches_pushover(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TOKEN_NAME", "secret-token")
    monkeypatch.setenv("USER_NAME", "secret-user")
    today = date(2026, 1, 4)
    opener = Opener()
    with DealStore(tmp_path / "deals.db") as store:
        store.put("lead", Lead("l", "Brand", "software", Stage.NEW, today))
        store.put("reminder", Reminder("l", "follow-up due", today, "r"))
        notify_due(
            store,
            PushoverTransport(PushoverSettings("TOKEN_NAME", "USER_NAME"), opener),
            today,
        )
        assert not store.due(today)
    request, _ = opener.calls[0]
    assert isinstance(request.data, bytes)
    assert parse_qs(request.data.decode())["message"] == ["1 items due"]
    assert len(opener.calls) == 1


def test_claim_failures_and_force_release(tmp_path: Path) -> None:
    today = date(2026, 1, 4)
    with DealStore(tmp_path / "deals.db") as store:
        store.put("reminder", Reminder("l", "follow-up due", today, "r"))
        with pytest.raises(DeliveryError):
            notify_due(store, FakeTransport(DeliveryError("refused")), today)
        with pytest.raises(AmbiguousDelivery):
            notify_due(store, FakeTransport(AmbiguousDelivery("unknown")), today)
        assert any("Stuck delivery" in line for line in store.due(today))
        transport = FakeTransport()
        notify_due(store, transport, today)
        assert not transport.messages
        store.release_claim(today, force=True)
        notify_due(store, transport, today)
        assert len(transport.messages) == 1


def test_concurrent_notifications(tmp_path: Path) -> None:
    today = date(2026, 1, 4)
    for iteration in range(20):
        path = tmp_path / f"race-{iteration}.db"
        with DealStore(path) as store:
            store.put("reminder", Reminder("l", "follow-up due", today, "r"))
        barrier = Barrier(2)
        transport = FakeTransport()

        def run(path: Path, barrier: Barrier, transport: FakeTransport) -> None:
            with DealStore(path) as store:
                barrier.wait(timeout=10)
                notify_due(store, transport, today)

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(run, path, barrier, transport) for _ in range(2)]
            for future in futures:
                future.result()
        assert len(transport.messages) == 1


def test_due_reference_integrity(tmp_path: Path) -> None:
    import json
    import sqlite3
    from dataclasses import asdict

    from reach_around.sponsor.deals import Deal, QuoteRef

    today = date(2026, 1, 4)
    path = tmp_path / "references.db"
    with DealStore(path) as store:
        store.put("lead", Lead("l", "Brand", "software", Stage.NEW, today))
        store.put("quote", QuoteRef("q", "l", today))
        store.put("deal", Deal("l", "software", today, today, "d"))
        store.put("reminder", Reminder("l", "follow-up due", today, "r"))
        assert store.due(today) == ["1 deal reminder(s) due"]
        orphan = Reminder("missing", "follow-up due", today, "orphan")
        with sqlite3.connect(path) as db:
            db.execute(
                "INSERT INTO deal_records VALUES (?, ?, ?)",
                ("reminder", orphan.id, json.dumps(asdict(orphan), default=str)),
            )
        notices = store.due(today)
        assert notices.count("corrupt reference skipped") == 1
        assert "1 deal reminder(s) due" in notices


@pytest.mark.parametrize(
    "body",
    [
        b'{"status":0,"status":1}',
        b'{"status":1,"status":0}',
        b'{"status":1,"errors":[],"errors":[]}',
        b'{"status":1,"nested":{"a":1,"a":2}}',
    ],
)
def test_duplicate_response_keys_are_ambiguous(
    monkeypatch: pytest.MonkeyPatch, body: bytes
) -> None:
    monkeypatch.setenv("TOKEN_NAME", "token")
    monkeypatch.setenv("USER_NAME", "user")
    with pytest.raises(AmbiguousDelivery):
        PushoverTransport(
            PushoverSettings("TOKEN_NAME", "USER_NAME"), Opener(body=body)
        ).send(Message("t", "b"))


@pytest.mark.parametrize(
    ("fragments", "length", "success"),
    [
        ([b'{"status":1}', b"trailing"], None, False),
        ([b'{"sta', b'tus":', b"1}"], None, True),
        ([b"x"] * 65, None, False),
        ([b'{"status":', None], None, False),
        ([b'{"status":1}'], "99", False),
    ],
)
def test_fragmented_responses(
    monkeypatch: pytest.MonkeyPatch,
    fragments: list[bytes | None],
    length: str | None,
    success: bool,
) -> None:
    monkeypatch.setenv("TOKEN_NAME", "token")
    monkeypatch.setenv("USER_NAME", "user")

    class FragmentedResponse:
        status = 200

        def __init__(self) -> None:
            self.fragments = iter(fragments)
            self.headers = {} if length is None else {"Content-Length": length}
            self.calls = 0

        def read(self, size: int = -1) -> bytes:
            self.calls += 1
            fragment = next(self.fragments, b"")
            if fragment is None:
                raise OSError("read failed")
            return fragment

        def close(self) -> None:
            pass

    response = FragmentedResponse()

    class FragmentedOpener:
        def open(self, request: Request, timeout: float) -> FragmentedResponse:
            return response

    transport = PushoverTransport(
        PushoverSettings("TOKEN_NAME", "USER_NAME"), FragmentedOpener()
    )
    if success:
        transport.send(Message("t", "b"))
    else:
        with pytest.raises(AmbiguousDelivery):
            transport.send(Message("t", "b"))
    assert response.calls <= 64


def test_stale_claim_before_send(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    today = date(2026, 1, 4)
    monkeypatch.setenv("TOKEN_NAME", "token")
    monkeypatch.setenv("USER_NAME", "user")
    opener = Opener()
    with DealStore(tmp_path / "deals.db") as store:
        store.put("reminder", Reminder("l", "follow-up due", today, "r"))
        original = store.assert_claim

        def replace_claim(day: date, claimed_at: str) -> None:
            store.release_claim(day, force=True)
            assert store.claim_delivery(day, today, claim_id=":second")
            original(day, claimed_at)

        monkeypatch.setattr(store, "assert_claim", replace_claim)
        with pytest.raises(StaleClaim):
            notify_due(
                store,
                PushoverTransport(PushoverSettings("TOKEN_NAME", "USER_NAME"), opener),
                today,
            )
        assert len(opener.calls) == 0
        assert store.db.query("SELECT state, claimed_at FROM deliveries") == [
            ("claimed", today.isoformat() + ":second")
        ]
        PushoverTransport(PushoverSettings("TOKEN_NAME", "USER_NAME"), opener).send(
            Message("t", "b")
        )
        assert len(opener.calls) == 1


def test_interrupt_keeps_claim(tmp_path: Path) -> None:
    today = date(2026, 1, 4)

    class InterruptedTransport:
        def send(self, message: Message) -> None:
            raise KeyboardInterrupt

    with DealStore(tmp_path / "deals.db") as store:
        store.put("reminder", Reminder("l", "follow-up due", today, "r"))
        with pytest.raises(AmbiguousDelivery) as caught:
            notify_due(store, InterruptedTransport(), today)
        assert caught.value.__cause__ is None
        assert store.db.query("SELECT state FROM deliveries") == [("claimed",)]
