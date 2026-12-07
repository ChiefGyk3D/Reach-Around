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
