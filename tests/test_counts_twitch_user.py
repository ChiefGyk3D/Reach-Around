# SPDX-License-Identifier: Apache-2.0
# ruff: noqa: S105, S106
"""Twitch followers via a broadcaster user token. Mocked transport only.

Fixtures follow the documented response shapes (docs read 2026-11-09). No
network, no real token: every value below is a sentinel.
"""

from __future__ import annotations

import io
from functools import partial
from typing import Any

import pytest

from fakenet import FakeTransport, reply
from reach_around.config.numbers_sources import TwitchSource
from reach_around.counts import twitch_user
from reach_around.counts.providers import PROVIDERS, Context, SourceError
from reach_around.counts.twitch_user import (
    NoopSink,
    TokenNames,
    TokenPair,
    TwitchUserError,
)
from reach_around.net.egress import EgressBlocked
from reach_around.net.fetch import FetchError, fetch_json

SRC = TwitchSource.model_validate(
    {
        "platform": "tw",
        "kind": "twitch",
        "login": "some_user",
    }
)
SRC_AUTO = SRC.model_copy(update={"auto_refresh": True})
ENV = {
    "TWITCH_CLIENT_ID": "SENTINEL-CID",
    "TWITCH_CLIENT_SECRET": "SENTINEL-CSECRET",
    "TWITCH_USER_ACCESS_TOKEN": "SENTINEL-ACCESS-OLD",
    "TWITCH_USER_REFRESH_TOKEN": "SENTINEL-REFRESH-OLD",
}
SECRETS = [
    "SENTINEL-CID",
    "SENTINEL-CSECRET",
    "SENTINEL-ACCESS-OLD",
    "SENTINEL-REFRESH-OLD",
    "SENTINEL-ACCESS-NEW",
    "SENTINEL-REFRESH-NEW",
]
OAUTH_URL = "https://id.twitch.tv/oauth2/token"
USERS = "https://api.twitch.tv/helix/users?login=some_user"
FOLLOWERS = "https://api.twitch.tv/helix/channels/followers?broadcaster_id=4242&first=1"
USER_REPLY = reply({"data": [{"id": "4242", "login": "some_user"}]})
FOLLOW_REPLY = reply({"total": 321, "data": [], "pagination": {}})
REFRESH_REPLY = reply(
    {
        "access_token": "SENTINEL-ACCESS-NEW",
        "refresh_token": "SENTINEL-REFRESH-NEW",
        "expires_in": 14000,
        "scope": ["moderator:read:followers"],
        "token_type": "bearer",
    }
)


class Sink:
    def __init__(self, fail: bool = False) -> None:
        self.stored: list[tuple[TokenPair, TokenNames, str]] = []
        self.alerts: list[Any] = []
        self.fail = fail

    def store(self, pair: TokenPair, names: TokenNames, source: str) -> bool:
        if self.fail:
            raise RuntimeError(pair.access_token)
        self.stored.append((pair, names, source))
        return True

    def alert(self, alert: Any) -> None:
        self.alerts.append(alert)


def routes(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {USERS: USER_REPLY, FOLLOWERS: FOLLOW_REPLY}
    base.update(over)
    return base


def run(
    transport: FakeTransport, sink: Any = None, env: dict[str, str] | None = None
) -> int:
    fetch = partial(fetch_json, transport=transport, sleep=lambda s: None)
    ctx = Context(fetch=fetch, env=ENV if env is None else env, token_sink=sink)
    # refresh is opt-in and needs a real sink
    return PROVIDERS["twitch"](SRC_AUTO if sink is not None else SRC, ctx)


def kind(transport: FakeTransport, sink: Any = None, env: Any = None) -> str:
    with pytest.raises((SourceError, FetchError)) as caught:
        run(transport, sink, env)
    return str(caught.value)


def no_leak(*texts: str) -> None:
    for text in texts:
        for secret in SECRETS:
            assert secret not in text


def test_success_reads_total_with_user_token_and_never_uses_app_token() -> None:
    t = FakeTransport(routes())
    assert run(t) == 321
    assert OAUTH_URL not in t.urls
    assert t.calls[1].headers["Authorization"] == "Bearer SENTINEL-ACCESS-OLD"
    assert t.calls[1].headers["Client-Id"] == "SENTINEL-CID"
    assert all("SENTINEL" not in u for u in t.urls)


def test_missing_user_token_keeps_the_app_path_and_skip() -> None:
    env = {k: v for k, v in ENV.items() if k != "TWITCH_USER_ACCESS_TOKEN"}
    app_routes = {
        OAUTH_URL: reply({"access_token": "SENTINEL-APP"}),
        USERS: USER_REPLY,
        FOLLOWERS: reply({"message": "no"}, status=401),
    }
    from reach_around.counts.providers import SourceSkip

    with pytest.raises(SourceSkip) as caught:
        run(FakeTransport(app_routes), env=env)
    assert caught.value.reason == "needs_user_token"


def test_401_refreshes_once_hands_pair_to_sink_and_retries() -> None:
    seen: list[str] = []

    def followers(req: Any) -> Any:
        seen.append(req.headers["Authorization"])
        if len(seen) == 1:
            return reply({"message": "expired"}, status=401)
        return FOLLOW_REPLY

    t = FakeTransport(routes(**{FOLLOWERS: followers, OAUTH_URL: REFRESH_REPLY}))
    sink = Sink()
    assert run(t, sink) == 321
    assert seen == ["Bearer SENTINEL-ACCESS-OLD", "Bearer SENTINEL-ACCESS-NEW"]
    refresh_call = next(c for c in t.calls if c.host == "id.twitch.tv")
    assert refresh_call.method == "POST" and refresh_call.body is not None
    assert b"grant_type=refresh_token" in refresh_call.body
    assert b"refresh_token=SENTINEL-REFRESH-OLD" in refresh_call.body
    ((pair, names, source),) = sink.stored
    assert (pair.access_token, pair.refresh_token) == (
        "SENTINEL-ACCESS-NEW",
        "SENTINEL-REFRESH-NEW",
    )
    assert (
        names == TokenNames("TWITCH_USER_ACCESS_TOKEN", "TWITCH_USER_REFRESH_TOKEN")
        and source == "tw"
    )
    no_leak(repr(pair))


def test_only_one_refresh_even_if_still_401() -> None:
    t = FakeTransport(
        routes(
            **{FOLLOWERS: reply({}, status=401), USERS: reply({}, status=401)},
            **{OAUTH_URL: REFRESH_REPLY},
        )
    )
    assert kind(t, Sink()) == "token_rejected"
    assert sum(c.host == "id.twitch.tv" for c in t.calls) == 1


@pytest.mark.parametrize(
    "bad",
    [
        reply({"status": 400, "message": "Invalid refresh token"}, status=400),
        reply({"message": "x"}, status=401),
        reply({"access_token": "SENTINEL-ACCESS-NEW"}),
        reply({"access_token": 5, "refresh_token": "SENTINEL-REFRESH-NEW"}),
    ],
)
def test_refresh_failure_alerts_without_values(bad: Any) -> None:
    t = FakeTransport(routes(**{FOLLOWERS: reply({}, status=401), OAUTH_URL: bad}))
    sink = Sink()
    text = kind(t, sink)
    assert text == "refresh_failed"
    assert [a.kind for a in sink.alerts] == ["refresh_failed"]
    no_leak(text, *(a.line() for a in sink.alerts))
    assert sink.stored == []


def test_auto_refresh_without_a_refresh_token_value_alerts_only() -> None:
    env = {k: v for k, v in ENV.items() if k != "TWITCH_USER_REFRESH_TOKEN"}
    t = FakeTransport(routes(**{FOLLOWERS: reply({}, status=401)}))
    sink = Sink()
    assert kind(t, sink, env) == "token_expired"
    assert [a.kind for a in sink.alerts] == ["refresh_needed"]
    assert all(c.host != "id.twitch.tv" for c in t.calls)


def _chain_text(exc: BaseException | None) -> str:
    parts: list[str] = []
    seen = 0
    while exc is not None and seen < 10:
        parts += [repr(exc), str(exc), repr(exc.args)]
        exc = exc.__cause__ or exc.__context__
        seen += 1
    return " ".join(parts)


class HostileSink:
    """store() and alert() both raise errors that carry the new token."""

    def store(self, pair: TokenPair, names: TokenNames, source: str) -> bool:
        raise RuntimeError(pair.access_token + pair.refresh_token)

    def alert(self, alert: Any) -> None:
        raise ValueError("SENTINEL-ACCESS-NEW SENTINEL-REFRESH-NEW")


class DiscardSink:
    def store(self, pair: TokenPair, names: TokenNames, source: str) -> Any:
        pass

    def alert(self, alert: Any) -> None:
        pass


class TruthySink(DiscardSink):
    def store(self, pair: TokenPair, names: TokenNames, source: str) -> Any:
        return "stored"


def _expired_then_ok() -> FakeTransport:
    n = {"i": 0}

    def followers(req: Any) -> Any:
        n["i"] += 1
        return reply({}, status=401) if n["i"] == 1 else FOLLOW_REPLY

    return FakeTransport(routes(**{FOLLOWERS: followers, OAUTH_URL: REFRESH_REPLY}))


def test_hostile_sink_leaves_no_token_anywhere_in_the_chain() -> None:
    t = _expired_then_ok()
    with pytest.raises(SourceError) as caught:
        run(t, HostileSink())
    assert caught.value.kind == "refresh_store_failed"
    text = _chain_text(caught.value)
    no_leak(text)
    assert caught.value.__cause__ is None
    # the raise happens outside the except block: no context holds the sink error
    assert caught.value.__context__ is None or "Sink" not in _chain_text(
        caught.value.__context__
    )
    no_leak(_chain_text(caught.value.__context__))


def test_failed_persist_fails_the_collection_in_the_refresh_path() -> None:
    from reach_around.counts.refresh import refresh

    t = _expired_then_ok()
    _, outcomes = refresh(
        [SRC_AUTO],
        {},
        env=ENV,
        transport=t,
        sleep=lambda s: None,
        token_sink=HostileSink(),
    )
    (outcome,) = outcomes
    assert outcome.status == "error" and outcome.detail == "refresh_store_failed"
    no_leak(repr(outcome))
    # the fetch after the refresh was never made with the unstored token
    assert all(
        c.headers.get("Authorization") != "Bearer SENTINEL-ACCESS-NEW" for c in t.calls
    )


@pytest.mark.parametrize("sink", [DiscardSink(), TruthySink(), Sink(fail=True)])
def test_only_a_true_receipt_counts_as_stored(sink: Any) -> None:
    t = _expired_then_ok()
    assert kind(t, sink) == "refresh_store_failed"
    assert all(
        c.headers.get("Authorization") != "Bearer SENTINEL-ACCESS-NEW" for c in t.calls
    )


@pytest.mark.parametrize("bad", ["false", "true", 1, 0, [], None])
def test_auto_refresh_type_is_checked_at_use_time(bad: Any) -> None:
    t = FakeTransport(routes(**{FOLLOWERS: reply({}, status=401)}))
    fetch = partial(fetch_json, transport=t, sleep=lambda s: None)
    for src in (
        SRC.model_copy(update={"auto_refresh": bad}),
        SRC.model_construct(**{**SRC.model_dump(), "auto_refresh": bad}),
    ):
        with pytest.raises(SourceError) as caught:
            PROVIDERS["twitch"](src, Context(fetch=fetch, env=ENV, token_sink=Sink()))
        assert caught.value.kind == "bad_auto_refresh"
    assert t.calls == []


def test_noop_sink_prints_names_and_instruction_only() -> None:
    out = io.StringIO()
    NoopSink(out).store(
        TokenPair("SENTINEL-ACCESS-NEW", "SENTINEL-REFRESH-NEW"),
        TokenNames("TWITCH_USER_ACCESS_TOKEN", "TWITCH_USER_REFRESH_TOKEN"),
        "tw",
    )
    text = out.getvalue()
    assert "TWITCH_USER_ACCESS_TOKEN" in text and "TWITCH_USER_REFRESH_TOKEN" in text
    assert "secret manager" in text and "token-health:" in text
    no_leak(text)


@pytest.mark.parametrize("sink", [None, NoopSink(io.StringIO())])
def test_auto_refresh_is_refused_without_a_storing_sink(sink: Any) -> None:
    t = FakeTransport(routes(**{FOLLOWERS: reply({}, status=401)}))
    fetch = partial(fetch_json, transport=t, sleep=lambda s: None)
    with pytest.raises(SourceError) as caught:
        PROVIDERS["twitch"](SRC_AUTO, Context(fetch=fetch, env=ENV, token_sink=sink))
    assert caught.value.kind == "refresh_needs_sink"
    assert t.calls == []


def test_default_makes_no_refresh_request_on_401() -> None:
    out = io.StringIO()
    t = FakeTransport(
        routes(**{FOLLOWERS: reply({}, status=401), OAUTH_URL: REFRESH_REPLY})
    )
    fetch = partial(fetch_json, transport=t, sleep=lambda s: None)
    ctx = Context(fetch=fetch, env=ENV, token_sink=NoopSink(out))
    with pytest.raises(SourceError) as caught:
        PROVIDERS["twitch"](SRC, ctx)
    assert caught.value.kind == "token_expired"
    assert all(c.host != "id.twitch.tv" for c in t.calls)
    assert "kind=refresh_needed" in out.getvalue()
    no_leak(out.getvalue())


def test_default_sink_is_noop_writing_to_stderr(capsys: Any) -> None:
    t = FakeTransport(routes(**{FOLLOWERS: reply({}, status=401)}))
    kind(t, None)
    err = capsys.readouterr().err
    assert "kind=refresh_needed" in err
    no_leak(err)


def test_429_honors_retry_after_bounded() -> None:
    sleeps: list[float] = []
    n = {"i": 0}

    def followers(req: Any) -> Any:
        n["i"] += 1
        if n["i"] == 1:
            return reply({}, status=429, headers={"retry-after": "7"})
        return FOLLOW_REPLY

    t = FakeTransport(routes(**{FOLLOWERS: followers}))
    fetch = partial(fetch_json, transport=t, sleep=sleeps.append, jitter=lambda: 0.0)
    ctx = Context(fetch=fetch, env=ENV)
    assert PROVIDERS["twitch"](SRC, ctx) == 321
    assert sleeps == [7.0]


def test_429_with_huge_retry_after_fails_without_sleeping() -> None:
    sleeps: list[float] = []
    t = FakeTransport(
        routes(**{FOLLOWERS: reply({}, status=429, headers={"retry-after": "9999"})})
    )
    fetch = partial(fetch_json, transport=t, sleep=sleeps.append)
    with pytest.raises(FetchError) as caught:
        PROVIDERS["twitch"](SRC, Context(fetch=fetch, env=ENV))
    assert caught.value.kind == "rate_limited" and sleeps == []


def test_5xx_is_bounded_and_clean() -> None:
    t = FakeTransport(
        routes(**{FOLLOWERS: reply({"m": "SENTINEL-ACCESS-OLD"}, status=503)})
    )
    text = kind(t)
    assert text == "server_error"
    assert sum(c.path.startswith("/helix/channels") for c in t.calls) == 3
    no_leak(text)


def test_timeout_is_a_fixed_word() -> None:
    def boom(req: Any) -> Any:
        raise EgressBlocked("timeout", req.host)

    t = FakeTransport(routes(**{FOLLOWERS: boom}))
    text = kind(t)
    assert text == "egress_timeout"
    no_leak(text)


@pytest.mark.parametrize("status", [301, 302, 307])
def test_redirect_is_refused_even_on_same_host(status: int) -> None:
    t = FakeTransport(
        routes(
            **{FOLLOWERS: reply({}, status=status, headers={"location": "/helix/x"})}
        )
    )
    assert kind(t) == "redirect"
    assert len(t.calls) == 2  # users, followers; the location was never requested


def test_refresh_redirect_is_refused() -> None:
    t = FakeTransport(
        routes(
            **{
                FOLLOWERS: reply({}, status=401),
                OAUTH_URL: reply({}, status=307, headers={"location": "/oauth2/token"}),
            }
        )
    )
    assert kind(t, Sink()) == "refresh_failed"
    assert sum(c.host == "id.twitch.tv" for c in t.calls) == 1


@pytest.mark.parametrize(
    "url",
    [
        "https://evil.example/helix/users",
        "https://api.twitch.tv.evil.example/x",
        "http://api.twitch.tv/helix/users",
        "https://api.twitch.tv:8443/helix/users",
    ],
)
def test_wrong_host_is_refused(url: str) -> None:
    with pytest.raises(TwitchUserError) as caught:
        twitch_user._check_url(url)
    assert caught.value.kind == "bad_host"


@pytest.mark.parametrize(
    "body",
    [b"{not json", b"[1]", b'"x"', b""],
)
def test_malformed_json(body: bytes) -> None:
    t = FakeTransport(routes(**{FOLLOWERS: reply(body=body)}))
    assert kind(t) == "bad_json"


@pytest.mark.parametrize(
    "payload,expected",
    [
        ({"data": []}, "missing_field"),
        ({"total": -1}, "bad_count"),
        ({"total": 1.5}, "bad_count"),
        ({"total": 12.0}, "bad_count"),
        ({"total": "5"}, "bad_count"),
        ({"total": True}, "bad_count"),
        ({"total": 10**12}, "bad_count"),
    ],
)
def test_total_must_be_a_whole_non_negative_number(payload: Any, expected: str) -> None:
    t = FakeTransport(routes(**{FOLLOWERS: reply(payload)}))
    assert kind(t) == expected


@pytest.mark.parametrize(
    "users", [{"data": []}, {"data": [{"id": 4242}]}, {"data": [{"id": "4/../2"}]}]
)
def test_bad_user_lookup(users: Any) -> None:
    t = FakeTransport(routes(**{USERS: reply(users)}))
    assert kind(t) == "missing_field"


def test_huge_body_is_capped() -> None:
    t = FakeTransport(
        routes(**{FOLLOWERS: reply(body=b'{"total":1,"x":"' + b"a" * 300_000 + b'"}')})
    )
    assert kind(t) == "too_large"


def test_user_token_with_whitespace_is_refused_before_any_request() -> None:
    t = FakeTransport(routes())
    assert (
        kind(t, env={**ENV, "TWITCH_USER_ACCESS_TOKEN": "bad token"})
        == "invalid_credential"
    )
    assert t.calls == []


def test_config_rules() -> None:
    base = {"platform": "tw", "kind": "twitch", "login": "some_user"}
    d = TwitchSource.model_validate(base)
    assert d.client_id_env == "TWITCH_CLIENT_ID"
    assert d.client_secret_env == "TWITCH_CLIENT_SECRET"
    assert d.auto_refresh is False
    # the token names are not configurable at all
    for key in ("user_token_env", "refresh_token_env"):
        for value in ("TWITCH_USER_ACCESS_TOKEN", "TWITCH_CLIENT_SECRET", "X"):
            with pytest.raises(ValueError):
                TwitchSource.model_validate({**base, key: value})


BAD_NAMES = [
    "DATABASE_URL",
    "AWS_SECRET_ACCESS_KEY",
    "twitch_user_token",
    "TWITCH",
    "TWITCHX_TOKEN",
    "TWITCH_",
    "TWITCH_\x00X",
    "TWITCH_A\n",
    "TWITCH_A B",
    "TWITCH_" + "A" * 61,
    "",
]
FIELDS = ["client_id_env", "client_secret_env", "user_token_env", "refresh_token_env"]
UNRELATED = "SENTINEL-UNRELATED-VALUE"
FIELDS = ["client_id_env", "client_secret_env"]
EXTRA_BAD = ["TWITCH_CLIENT_SECRET", "TWITCH_USER_ACCESS_TOKEN_2", "TWITCH_CLIENT_ID_2"]


@pytest.mark.parametrize("field", FIELDS + ["user_token_env", "refresh_token_env"])
@pytest.mark.parametrize("name", BAD_NAMES + EXTRA_BAD)
def test_bad_credential_names_rejected_at_validation(field: str, name: str) -> None:
    if name == f"TWITCH_{field[:-4].upper()}":
        return  # the canonical name itself is the one accepted value
    base = {"platform": "tw", "kind": "twitch", "login": "some_user"}
    with pytest.raises(ValueError):
        TwitchSource.model_validate({**base, field: name})


def test_swapped_canonical_names_are_rejected() -> None:
    base = {"platform": "tw", "kind": "twitch", "login": "some_user"}
    with pytest.raises(ValueError):
        TwitchSource.model_validate({**base, "client_id_env": "TWITCH_CLIENT_SECRET"})


@pytest.mark.parametrize("field", FIELDS)
@pytest.mark.parametrize("name", [n for n in BAD_NAMES + EXTRA_BAD if n])
def test_bad_credential_names_rejected_at_runtime_and_never_sent(
    field: str, name: str
) -> None:
    if name == f"TWITCH_{field[:-4].upper()}":
        return
    # model_construct skips validation: the use-time check must still hold
    src = SRC.model_construct(**{**SRC.model_dump(), field: name})
    env = {**ENV, name: UNRELATED, "DATABASE_URL": UNRELATED}
    t = FakeTransport(routes(**{OAUTH_URL: REFRESH_REPLY}))
    fetch = partial(fetch_json, transport=t, sleep=lambda s: None)
    with pytest.raises(SourceError) as caught:
        PROVIDERS["twitch"](src, Context(fetch=fetch, env=env))
    assert caught.value.kind == "bad_env_name"
    assert UNRELATED not in str(caught.value)
    assert UNRELATED not in repr(t.calls)


def test_unrelated_env_values_never_leave_the_process() -> None:
    env = {
        **ENV,
        "DATABASE_URL": "SENTINEL-UNRELATED-DB",
        "AWS_SECRET_ACCESS_KEY": "SENTINEL-UNRELATED-AWS",
    }
    n = {"i": 0}

    def followers(req: Any) -> Any:
        n["i"] += 1
        return reply({}, status=401) if n["i"] == 1 else FOLLOW_REPLY

    t = FakeTransport(routes(**{FOLLOWERS: followers, OAUTH_URL: REFRESH_REPLY}))
    assert run(t, Sink(), env) == 321
    assert len(t.calls) >= 4
    assert "SENTINEL-UNRELATED" not in repr(t.calls)


def test_client_secret_is_never_sent_as_the_bearer_token() -> None:
    env = {k: v for k, v in ENV.items() if k != "TWITCH_USER_ACCESS_TOKEN"}
    t = FakeTransport(
        {
            OAUTH_URL: reply({"access_token": "SENTINEL-APP"}),
            USERS: USER_REPLY,
            FOLLOWERS: reply({}, status=401),
        }
    )
    fetch = partial(fetch_json, transport=t, sleep=lambda s: None)
    from reach_around.counts.providers import SourceSkip

    with pytest.raises(SourceSkip):
        PROVIDERS["twitch"](SRC, Context(fetch=fetch, env=env))
    for c in t.calls:
        assert c.headers.get("Authorization") != "Bearer SENTINEL-CSECRET"


def _reply_with(**over: Any) -> Any:
    body: dict[str, Any] = {
        "access_token": "SENTINEL-ACCESS-NEW",
        "refresh_token": "SENTINEL-REFRESH-NEW",
        "expires_in": 14000,
        "scope": ["moderator:read:followers"],
        "token_type": "bearer",
    }
    body.update(over)
    return reply({k: v for k, v in body.items() if v is not None})


@pytest.mark.parametrize(
    "bad",
    [
        _reply_with(token_type="mac"),
        _reply_with(token_type=None),
        _reply_with(expires_in=0),
        _reply_with(expires_in=-5),
        _reply_with(expires_in="14000"),
        _reply_with(expires_in=True),
        _reply_with(expires_in=10**12),
        _reply_with(expires_in=None),
        _reply_with(scope=["chat:read"]),
        _reply_with(scope="moderator:read:followers"),
        _reply_with(scope=[5]),
        _reply_with(scope=None),
    ],
)
def test_refresh_reply_metadata_is_checked_before_promotion(bad: Any) -> None:
    t = FakeTransport(routes(**{FOLLOWERS: reply({}, status=401), OAUTH_URL: bad}))
    sink = Sink()
    text = kind(t, sink)
    assert text == "refresh_failed"
    # A syntactically valid rotated pair is persisted before rejecting unusable
    # metadata so a retired refresh token cannot strand the next run.
    assert len(sink.stored) == 1
    assert (
        sink.stored[0][0].access_token,
        sink.stored[0][0].refresh_token,
    ) == ("SENTINEL-ACCESS-NEW", "SENTINEL-REFRESH-NEW")
    assert [a.kind for a in sink.alerts] == ["refresh_failed"]
    assert sum(c.host == "api.twitch.tv" for c in t.calls) == 2  # no retry with it
    no_leak(text, *(a.line() for a in sink.alerts))


def test_unusable_refresh_metadata_still_persists_rotated_pair_before_failing() -> None:
    t = FakeTransport(
        routes(
            **{
                FOLLOWERS: reply({}, status=401),
                OAUTH_URL: _reply_with(scope=["chat:read"]),
            }
        )
    )
    sink = Sink()
    assert kind(t, sink) == "refresh_failed"
    ((pair, names, source),) = sink.stored
    assert (pair.access_token, pair.refresh_token) == (
        "SENTINEL-ACCESS-NEW",
        "SENTINEL-REFRESH-NEW",
    )
    assert names == TokenNames("TWITCH_USER_ACCESS_TOKEN", "TWITCH_USER_REFRESH_TOKEN")
    assert source == "tw"
    assert all(
        c.headers.get("Authorization") != "Bearer SENTINEL-ACCESS-NEW" for c in t.calls
    )


def test_unusable_refresh_metadata_and_failed_store_report_both_alerts() -> None:
    t = FakeTransport(
        routes(
            **{
                FOLLOWERS: reply({}, status=401),
                OAUTH_URL: _reply_with(expires_in=0),
            }
        )
    )
    sink = Sink(fail=True)
    assert kind(t, sink) == "refresh_failed"
    assert [a.kind for a in sink.alerts] == ["rotated_unstored", "refresh_failed"]
    no_leak(*(a.line() for a in sink.alerts))


def _reach_around_frame_texts(exc: BaseException) -> list[str]:
    seen: list[str] = []
    pending: list[BaseException | None] = [exc]
    visited: set[int] = set()
    while pending:
        current = pending.pop()
        if current is None or id(current) in visited:
            continue
        visited.add(id(current))
        pending.extend([current.__cause__, current.__context__])
        tb = current.__traceback__
        while tb is not None:
            mod = str(tb.tb_frame.f_globals.get("__name__", ""))
            if mod.startswith("reach_around."):
                for name, value in tb.tb_frame.f_locals.items():
                    if isinstance(value, Context) or name == "env":
                        continue
                    seen.append(f"{mod}.{tb.tb_frame.f_code.co_name}:{name}={value!r}")
            tb = tb.tb_next
    return seen


@pytest.mark.parametrize(
    ("oauth_reply", "sink", "expected"),
    [
        (
            reply({"status": 400, "message": "bad"}, status=400),
            Sink(),
            "refresh_failed",
        ),
        (_reply_with(scope=["chat:read"]), Sink(), "refresh_failed"),
        (REFRESH_REPLY, Sink(fail=True), "refresh_store_failed"),
    ],
)
def test_refresh_failure_leaves_no_credential_in_frame_locals(
    oauth_reply: Any, sink: Any, expected: str
) -> None:
    t = FakeTransport(
        routes(**{FOLLOWERS: reply({}, status=401), OAUTH_URL: oauth_reply})
    )
    with pytest.raises(SourceError) as caught:
        run(t, sink)
    assert caught.value.kind == expected
    texts = _reach_around_frame_texts(caught.value)
    assert texts
    no_leak(*texts)


def test_refresh_reply_with_bearer_in_any_case_is_accepted() -> None:
    t = FakeTransport(
        routes(
            **{
                FOLLOWERS: reply({}, status=401),
                OAUTH_URL: _reply_with(token_type="Bearer"),
            }
        )
    )
    # the retry gets 401 again from the fake; reaching the store is the point
    sink = Sink()
    kind(t, sink)
    assert len(sink.stored) == 1


@pytest.mark.parametrize("size", [513, 100_000])
def test_oversized_refresh_token_env_is_refused_before_any_request(size: int) -> None:
    env = {**ENV, "TWITCH_USER_REFRESH_TOKEN": "R" * size}
    t = FakeTransport(routes())
    sink = Sink()
    assert kind(t, sink, env) == "invalid_credential"
    assert t.calls == []


def test_refresh_token_env_with_a_space_is_refused() -> None:
    env = {**ENV, "TWITCH_USER_REFRESH_TOKEN": "bad value"}
    assert kind(FakeTransport(routes()), Sink(), env) == "invalid_credential"


def test_unexpected_runtime_error_in_refresh_leaves_no_secret_in_frames() -> None:
    def flaky_fetch(url: str, **kw: Any) -> dict[str, object]:
        if url == OAUTH_URL:
            raise RuntimeError("SENTINEL-CSECRET SENTINEL-REFRESH-OLD")
        if url == USERS:
            return {"data": [{"id": "4242", "login": "some_user"}]}
        raise FetchError("http_401")

    sink = Sink()
    with pytest.raises(SourceError) as caught:
        PROVIDERS["twitch"](
            SRC_AUTO, Context(fetch=flaky_fetch, env=ENV, token_sink=sink)
        )
    assert caught.value.kind == "refresh_failed"
    assert caught.value.__cause__ is None
    assert "RuntimeError" not in _chain_text(caught.value)
    no_leak(_chain_text(caught.value))
    texts = _reach_around_frame_texts(caught.value)
    assert texts
    no_leak(*texts)
