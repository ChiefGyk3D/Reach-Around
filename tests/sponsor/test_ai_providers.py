# SPDX-License-Identifier: Apache-2.0
import json
import threading
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

from reach_around.config.ai import AIProvider, AISettings, LocalAI, Prices
from reach_around.net.egress import RawResponse
from reach_around.sponsor.ai import InputData, Ledger, Refused
from reach_around.sponsor.outreach import NumberSource
from reach_around.sponsor.providers import model_draft


def test_local_server(tmp_path: Path) -> None:
    captured: list[bytes] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            captured.append(self.rfile.read(int(self.headers["Content-Length"])))
            data = json.dumps(
                {"choices": [{"message": {"content": "Hello 42"}}]}
            ).encode()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args: Any) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        settings = AISettings(
            enabled=True,
            local=LocalAI(
                enabled=True,
                endpoint=f"http://127.0.0.1:{server.server_port}/v1",
                model="local",
            ),
        )
        assert (
            model_draft(
                settings,
                InputData(public=("hello",)),
                (NumberSource("kit", "42"),),
                Ledger(tmp_path / "ledger"),
            )
            == "Hello 42"
        )
        assert b"hello" in captured[0]
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_hosted_reservation_and_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    provider = AIProvider(
        name="openai",
        enabled=True,
        endpoint="https://example.com/v1",
        model="example",
        key_env="TEST_AI_KEY",
        price_per_mtok=Prices(input=Decimal("1"), output=Decimal("1")),
    )
    settings = AISettings(enabled=True, providers=(provider,))
    ledger = Ledger(tmp_path / "ledger")
    monkeypatch.setenv("TEST_AI_KEY", "secret-value")

    def fake(request: Any) -> RawResponse:
        assert ledger.usage()["openai"][0] == 1
        assert request.headers["authorization"] == "Bearer secret-value"
        assert b"secret-value" not in request.body
        return RawResponse(
            200,
            {},
            json.dumps(
                {
                    "choices": [{"message": {"content": "Hello"}}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1},
                }
            ).encode(),
        )

    monkeypatch.setattr("reach_around.sponsor.providers.HttpsTransport", lambda: fake)
    assert model_draft(settings, InputData(), (), ledger, provider=provider) == "Hello"
    assert "secret-value" not in ledger.path.read_text()
    assert "secret-value" not in repr(provider)
    capped = provider.model_copy(update={"monthly_cap_usd": Decimal(0)})
    with pytest.raises(Refused):
        model_draft(
            settings.model_copy(update={"providers": (capped,)}),
            InputData(),
            (),
            ledger,
            provider=capped,
        )


def test_rejects_unsourced_number(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    settings = AISettings(enabled=True, local=LocalAI(enabled=True, model="local"))
    monkeypatch.setattr(
        "reach_around.sponsor.providers.local_http",
        lambda request: RawResponse(
            200, {}, b'{"choices":[{"message":{"content":"42"}}]}'
        ),
    )
    with pytest.raises(Refused, match="numbers"):
        model_draft(settings, InputData(), (), Ledger(tmp_path / "ledger"))


@pytest.mark.parametrize("kind", ["openai", "anthropic"])
def test_hosted_policy_and_error_secrecy(
    kind: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: Any
) -> None:
    import sys

    key = 'hostile-key-";$HOME'
    monkeypatch.setenv("TEST_AI_KEY", key)
    provider = AIProvider(
        name=kind,
        enabled=True,
        endpoint="https://example.com/v1",
        model="test",
        key_env="TEST_AI_KEY",
        price_per_mtok=Prices(input=Decimal(1), output=Decimal(1)),
    )
    settings = AISettings(enabled=True, providers=(provider,))
    ledger = Ledger(tmp_path / "ledger")
    requests: list[Any] = []

    def fake(request: Any) -> RawResponse:
        requests.append(request)
        assert ledger.usage()[kind][0] == 1
        if kind == "anthropic":
            assert request.path.endswith("/messages")
            assert request.headers["x-api-key"] == key
            payload = {
                "content": [{"text": "Hello"}],
                "usage": {"input_tokens": 1, "output_tokens": 1},
            }
        else:
            assert request.path.endswith("/chat/completions")
            assert request.headers["authorization"] == "Bearer " + key
            payload = {
                "choices": [{"message": {"content": "Hello"}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            }
        return RawResponse(200, {}, json.dumps(payload).encode())

    monkeypatch.setattr("reach_around.sponsor.providers.HttpsTransport", lambda: fake)
    disabled = provider.model_copy(update={"enabled": False})
    capped = provider.model_copy(update={"monthly_cap_usd": Decimal(0)})
    for blocked in (disabled, capped):
        with pytest.raises(Refused):
            model_draft(
                settings.model_copy(update={"providers": (blocked,)}),
                InputData(),
                (),
                ledger,
                provider=blocked,
            )
    assert not requests
    assert model_draft(settings, InputData(), (), ledger, provider=provider) == "Hello"
    assert key not in ledger.path.read_text() and key not in repr(provider)
    assert (
        key not in repr(settings)
        and key not in repr(sys.argv)
        and key not in caplog.text
    )

    def fail(request: Any) -> RawResponse:
        raise RuntimeError(key)

    monkeypatch.setattr("reach_around.sponsor.providers.HttpsTransport", lambda: fail)
    with pytest.raises(Refused) as error:
        model_draft(settings, InputData(), (), ledger, provider=provider)
    assert key not in str(error.value) and key not in repr(error.value)
    assert key not in ledger.path.read_text() and key not in caplog.text
    monkeypatch.delenv("TEST_AI_KEY")
    with pytest.raises(Refused, match="key unavailable"):
        model_draft(settings, InputData(), (), ledger, provider=provider)


def test_local_first_fallback_and_caps(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from reach_around.net.egress import EgressBlocked

    provider = AIProvider(
        name="openai",
        enabled=True,
        endpoint="https://example.com/v1",
        model="test",
        key_env="TEST_AI_KEY",
        price_per_mtok=Prices(input=Decimal(1), output=Decimal(1)),
    )
    settings = AISettings(
        enabled=True, local=LocalAI(enabled=True, model="local"), providers=(provider,)
    )
    monkeypatch.setenv("TEST_AI_KEY", "key")
    calls: list[str] = []

    def local(request: Any) -> RawResponse:
        calls.append("local")
        return RawResponse(200, {}, b'{"choices":[{"message":{"content":"Hello"}}]}')

    def hosted(request: Any) -> RawResponse:
        calls.append("hosted")
        assert b"hostile-notes-marker" not in request.body
        return RawResponse(
            200,
            {},
            b'{"choices":[{"message":{"content":"Hello"}}],"usage":{"prompt_tokens":1,"completion_tokens":1}}',
        )

    monkeypatch.setattr("reach_around.sponsor.providers.local_http", local)
    monkeypatch.setattr("reach_around.sponsor.providers.HttpsTransport", lambda: hosted)
    ledger = Ledger(tmp_path / "ledger")
    data = InputData(local_only=("hostile-notes-marker",))
    assert model_draft(settings, data, (), ledger, provider=provider) == "Hello"
    assert calls == ["local"]

    def unreachable(request: Any) -> RawResponse:
        calls.append("local")
        raise EgressBlocked("connect_failed")

    monkeypatch.setattr("reach_around.sponsor.providers.local_http", unreachable)
    assert model_draft(settings, data, (), ledger) == "Hello"
    assert calls[-2:] == ["local", "hosted"]
    assert model_draft(settings, data, (), ledger, hosted_required=True) == "Hello"
    assert calls[-1] == "hosted"
    for blocked in (
        provider.model_copy(update={"enabled": False}),
        provider.model_copy(update={"monthly_cap_usd": Decimal(0)}),
    ):
        before = calls.count("hosted")
        with pytest.raises(Refused):
            model_draft(
                settings.model_copy(update={"providers": (blocked,)}), data, (), ledger
            )
        assert calls.count("hosted") == before


def test_outreach_notes_never_reach_hosted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from types import SimpleNamespace

    from reach_around.sponsor.providers import outreach_model_draft

    provider = AIProvider(
        name="openai",
        enabled=True,
        endpoint="https://example.com/v1",
        model="test",
        key_env="TEST_AI_KEY",
        price_per_mtok=Prices(input=Decimal(1), output=Decimal(1)),
    )
    settings = AISettings(
        enabled=True, providers=(provider,), allow_gated_to_hosted=True
    )
    monkeypatch.setenv("TEST_AI_KEY", "key")
    bodies: list[bytes] = []

    def hosted(request: Any) -> RawResponse:
        bodies.append(request.body)
        return RawResponse(
            200,
            {},
            b'{"choices":[{"message":{"content":"Hello"}}],"usage":{"prompt_tokens":1,"completion_tokens":1}}',
        )

    monkeypatch.setattr("reach_around.sponsor.providers.HttpsTransport", lambda: hosted)
    monkeypatch.setattr(
        "reach_around.sponsor.providers.model_result", lambda template, text: template
    )
    template: Any = SimpleNamespace(
        brand="Brand", category="Category", notes="hostile-notes-marker", claims=()
    )
    outreach_model_draft(settings, template, Ledger(tmp_path / "ledger"))
    assert bodies and all(b"hostile-notes-marker" not in body for body in bodies)
