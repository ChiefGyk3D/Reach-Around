# SPDX-License-Identifier: Apache-2.0
"""Instagram and Threads follower counts from a long-lived user token.

API facts (VERIFIED = read on the vendor page on 2026-11-09, no live call made;
INFERRED = not stated on a page this code could read):

* VERIFIED https://developers.facebook.com/docs/instagram-platform/instagram-api-with-instagram-login/get-started
  : ``GET https://graph.instagram.com/v27.0/me`` takes ``fields`` and an
  ``access_token`` query parameter; ``followers_count`` is a field of the app
  user's professional account ("number of followers of the app user's Instagram
  professional account"). The page shows no Authorization header and does not
  list the permission for this field (the research note names
  ``instagram_business_basic``: INFERRED for this field).
* VERIFIED https://developers.facebook.com/docs/threads/insights : ``GET
  https://graph.threads.com/v1.0/<THREADS_USER_ID>/threads_insights`` with a
  required ``metric``; ``followers_count`` is a total-value metric, so the answer
  holds ``total_value.value``; it takes no ``since`` or ``until``. The example
  sends the token as the ``access_token`` field. The numeric user id is
  therefore required in the config (no ``me`` shortcut: the page does not show
  one).
* VERIFIED https://developers.facebook.com/docs/instagram-platform/instagram-api-with-instagram-login/business-login
  : refresh is ``GET https://graph.instagram.com/refresh_access_token`` with
  ``grant_type=ig_refresh_token`` and ``access_token``; the long-lived token must
  be at least 24 hours old, unexpired, and ``instagram_business_basic`` granted;
  the answer holds ``access_token``, ``token_type`` and ``expires_in`` (seconds);
  an unrefreshed token expires after 60 days and can no longer be refreshed. The
  page documents no error body for refresh.
* VERIFIED https://developers.facebook.com/documentation/threads/get-started/long-lived-tokens
  : refresh is ``GET https://graph.threads.com/refresh_access_token`` with
  ``grant_type=th_refresh_token`` and ``access_token``; same 24 hour and 60 day
  rules; the answer holds ``access_token``, ``token_type``, ``expires_in``. The
  page uses only ``graph.threads.com`` (never ``graph.threads.net``).
* INFERRED (not stated on any page read): that an ``Authorization`` header is
  accepted in place of the query parameter. Both vendor pages show the token in
  the query string only, so this module does the same and relies on the fetch
  layer, whose errors carry a fixed word and never a URL, header or body.
* VERIFIED https://developers.facebook.com/docs/graph-api/overview/rate-limiting
  : calls in 24 hours = 4800 x impressions (Threads floors impressions at 10);
  throttling is signaled by error codes (for example 4, 17, 613, 80002) and the
  page mentions no Retry-After header. One run makes one or two calls. The fetch
  layer honors a Retry-After on a 429 up to its cap if one is ever sent.
* INFERRED: the answer's content type. Graph hosts have been seen to answer
  ``text/javascript`` for JSON, so that type is accepted for these two hosts only.

Rules: no secret is written to disk here. A refreshed token goes to a
``MetaTokenSink``; the shipped sink prints only the secret NAME, the new expiry
day (not a secret) and an instruction. No redirect is followed. Errors and alerts
carry fixed words and names, never a token, URL or response body.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import Protocol, TextIO
from urllib.parse import urlencode, urlsplit

from reach_around.config.numbers_sources import InstagramSource, ThreadsSource
from reach_around.counts.history import MAX_VALUE
from reach_around.net.fetch import FetchError

INSTAGRAM_HOST = "graph.instagram.com"
THREADS_HOST = "graph.threads.com"
INSTAGRAM_VERSION = "v27.0"
THREADS_VERSION = "v1.0"
MAX_TOKEN_LEN = 512
MAX_BODY = 65_536
FETCH_TIMEOUT = 10.0
MIN_EXPIRES_IN = 7 * 86_400
MAX_EXPIRES_IN = 120 * 86_400
MAX_EXPIRY_DAYS = 120
EXTRA_JSON_TYPES = frozenset({"text/javascript"})

Fetch = Callable[..., dict[str, object]]
MetaSource = InstagramSource | ThreadsSource


class MetaError(Exception):
    """Fixed-word failure; same ``kind`` contract as SourceError."""

    def __init__(self, kind: str) -> None:
        self.kind = kind
        super().__init__(kind)


@dataclass(frozen=True)
class NewToken:
    """A refreshed token. ``repr`` never shows the value."""

    value: str = field(repr=False)


@dataclass(frozen=True)
class HealthAlert:
    """Content-free token health alert (the shape issue 390 consumes).

    ``kind``: ``refresh_store_failed`` (the sink could not keep a new token; the
    old one is still in use), ``expiry_implausible`` (the recorded expiry day is
    far in the past or more than 120 days ahead), ``refresh_needed`` (inside the
    refresh window; refresh by hand, ``days_left`` says how long is left),
    ``refresh_refused`` (too young, expired, revoked or any refusal),
    ``token_expired`` (the recorded expiry day has passed) and
    ``token_rejected`` (the platform refused the token).
    """

    source: str
    kind: str
    names: tuple[str, ...]
    days_left: int | None = None

    def line(self) -> str:
        text = (
            f"token-health: source={self.source} kind={self.kind} "
            f"names={','.join(self.names)}"
        )
        if self.days_left is not None:
            text += f" days_left={self.days_left}"
        return text


class MetaTokenSink(Protocol):
    """Where a refreshed token goes.

    Future hook (NOT implemented): a sink that writes the token to the secret
    manager. Agents and this code never touch the secret store, so only the
    no-op sink ships. A sink must never log or print the value.
    """

    def store(self, token: NewToken, name: str, source: str, expires_on: date) -> bool:
        """Persist the token; return exactly ``True`` once it is kept.

        Any other result (None, False, a truthy object) or any exception counts
        as not persisted: the original token stays in use for this run.
        """
        ...

    def alert(self, alert: HealthAlert) -> None: ...


class NoopSink:
    """Prints the secret NAME and what the owner must do; keeps no value."""

    def __init__(self, stream: TextIO | None = None) -> None:
        self._stream = stream

    def _out(self) -> TextIO:
        return self._stream if self._stream is not None else sys.stderr

    def store(self, token: NewToken, name: str, source: str, expires_on: date) -> bool:
        self.alert(HealthAlert(source, "rotated_unstored", (name,)))
        print(
            f"  action needed: the token for {source} was refreshed. This run did "
            f"not store it. Store the new value under {name} in the secret manager "
            f"and set token_expires to {expires_on.isoformat()} in the config "
            "(docs/instagram-threads-sources.md).",
            file=self._out(),
        )
        return False  # nothing was kept

    def alert(self, alert: HealthAlert) -> None:
        print(alert.line(), file=self._out())


def check_url(url: str, host: str) -> None:
    """Refuse anything but plain https to exactly ``host``."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise MetaError("bad_host") from None
    if (
        parts.scheme != "https"
        or parts.hostname != host
        or port is not None
        or parts.username is not None
        or parts.password is not None
        or parts.fragment
    ):
        raise MetaError("bad_host")


_CREDENTIAL_NAMES = {
    "instagram": "INSTAGRAM_ACCESS_TOKEN",  # noqa: S105
    "threads": "THREADS_ACCESS_TOKEN",  # noqa: S105
}


def credential_name(source: MetaSource) -> str:
    """The one variable NAME this source may read, fixed by its kind.

    Nothing in the config can change it. Anything else is refused with the fixed
    word ``bad_credential_name`` before the environment is read.
    """
    name = _CREDENTIAL_NAMES.get(source.kind)
    if name is None or source.access_token_env != name:
        raise MetaError("bad_credential_name")
    return name


def token_configured(source: MetaSource, env: Mapping[str, str]) -> bool:
    return bool(env.get(credential_name(source)))


def _token_value(value: object, kind: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > MAX_TOKEN_LEN
        or not value.isascii()
        or any(not ch.isprintable() or ch.isspace() for ch in value)
    ):
        raise MetaError(kind)
    return value


_FETCH_WORDS = frozenset(
    {
        "bad_json",
        "bad_url",
        "content_encoding",
        "content_type",
        "headers",
        "redirect",
        "too_large",
        "rate_limited",
        "server_error",
        "transport_error",
        "egress_scheme",
        "egress_port",
        "egress_host_syntax",
        "egress_non_public_address",
        "egress_no_address",
        "egress_resolution_failed",
        "egress_resolution_timeout",
        "egress_resolution_busy",
        "egress_connect_failed",
        "egress_tls_failed",
        "egress_timeout",
    }
)
_HTTP_WORD = re.compile(r"http_[45][0-9]{2}", re.ASCII)
_META_WORDS = frozenset(
    {
        "bad_host",
        "bad_credential_name",
        "missing_credential",
        "invalid_credential",
        "token_expired",
        "token_rejected",
        "missing_field",
        "bad_source_setting",
        "refresh_sink_required",
        "window_mismatch",
        "bad_aggregate",
        "fetch_failed",
    }
)


def _host(source: MetaSource) -> str:
    return INSTAGRAM_HOST if isinstance(source, InstagramSource) else THREADS_HOST


class _Session:
    def __init__(
        self,
        source: MetaSource,
        env: Mapping[str, str],
        fetch: Fetch,
        sink: MetaTokenSink,
        today: date,
    ) -> None:
        self.source = source
        self.fetch = fetch
        self.sink = sink
        self.today = today
        self.host = _host(source)
        name = credential_name(source)
        self.token = _token_value(
            env.get(name, ""),
            "missing_credential" if not env.get(name) else "invalid_credential",
        )

    def _alert(self, kind: str, days_left: int | None = None) -> None:
        # Best effort: a failing alert sink must never block the count.
        try:
            self.sink.alert(
                HealthAlert(
                    self.source.platform,
                    kind,
                    (self.source.access_token_env,),
                    days_left,
                )
            )
        except Exception:  # noqa: S110
            pass

    def _get_sealed(
        self, path: str, params: Mapping[str, str], attempts: int
    ) -> tuple[str, object]:
        """Run the token-bearing GET and clear the URL before any return."""
        url: str | None = None
        try:
            url = f"https://{self.host}{path}?" + urlencode(
                {**params, "access_token": self.token}
            )
            check_url(url, self.host)
            return (
                "ok",
                self.fetch(
                    url,
                    follow_redirects=False,
                    max_bytes=MAX_BODY,
                    timeout=FETCH_TIMEOUT,
                    extra_json_types=EXTRA_JSON_TYPES,
                    max_attempts=attempts,
                ),
            )
        except MetaError as exc:
            found = exc.kind if type(exc.kind) is str else ""
            if found in _META_WORDS:
                return ("meta", found)
            return ("meta", "fetch_failed")
        except FetchError as exc:
            found = exc.kind if type(exc.kind) is str else ""
            if found in _FETCH_WORDS or _HTTP_WORD.fullmatch(found):
                return ("fetch", found)
            return ("meta", "fetch_failed")
        except Exception:
            return ("meta", "fetch_failed")
        finally:
            url = None

    def _get(
        self, path: str, params: Mapping[str, str], attempts: int = 3
    ) -> dict[str, object]:
        # The token is in the URL (the vendor pages show no header form).
        # The request runs inside ``_get_sealed``, which clears ``url`` in
        # ``finally`` and reduces every failure to a fixed word; the error is
        # raised here from a credential-free frame with no cause or context.
        tag, value = self._get_sealed(path, params, attempts)
        if tag == "ok" and isinstance(value, dict):
            return value
        word = value if type(value) is str else "fetch_failed"
        if tag == "fetch":
            raise FetchError(word)
        if word not in _META_WORDS:
            word = "fetch_failed"
        raise MetaError(word)

    def get(
        self, path: str, params: Mapping[str, str], attempts: int = 3
    ) -> dict[str, object]:
        """A read-only GET with the token added; for the insights collector."""
        return self._get(path, params, attempts)

    def maybe_refresh(self) -> None:
        s = self.source
        if s.token_expires is None:
            return
        days_left = (s.token_expires - self.today).days
        if days_left > MAX_EXPIRY_DAYS or days_left < -MAX_EXPIRY_DAYS:
            self._alert("expiry_implausible", days_left)
        if days_left < 0:
            self._alert("token_expired")
            raise MetaError("token_expired")
        if days_left > s.refresh_within_days:
            return
        if s.auto_refresh is not True:
            # No sink can store a new token, so asking for one would lose it.
            # Report; the owner refreshes by hand (docs/instagram-threads-sources.md).
            self._alert("refresh_needed", days_left)
            return
        grant = (
            "ig_refresh_token" if isinstance(s, InstagramSource) else "th_refresh_token"
        )
        try:
            # once per run: one request, no retry of a 429 or 5xx
            reply = self._get("/refresh_access_token", {"grant_type": grant}, 1)
            new = _token_value(reply.get("access_token"), "missing_field")
            seconds = reply.get("expires_in")
            if type(seconds) is not int or not (
                MIN_EXPIRES_IN <= seconds <= MAX_EXPIRES_IN
            ):
                raise MetaError("missing_field")
        except (FetchError, MetaError):
            # Too young (under 24 hours), expired, revoked, throttled: the old
            # token may still work today, so go on and read the count.
            self._alert("refresh_refused")
            return
        start = datetime.combine(self.today, time(0), tzinfo=UTC)
        expires_on = (start + timedelta(seconds=seconds)).date()
        # Store first. Only a token the sink kept replaces the one in use; a
        # failed store keeps the original (still valid) token for this run and
        # drops the new one, so nothing is half-rotated.
        stored = False
        try:
            stored = (
                self.sink.store(
                    NewToken(new), s.access_token_env, s.platform, expires_on
                )
                is True
            )
        except Exception:
            stored = False
        if not stored:
            self._alert("refresh_store_failed")
            return
        self.token = new

    def read(self, path: str, params: Mapping[str, str]) -> dict[str, object]:
        try:
            return self._get(path, params)
        except FetchError as exc:
            if exc.kind in ("http_400", "http_401"):
                self._alert("token_rejected")
                raise MetaError("token_rejected") from None
            raise


def check_source(source: MetaSource) -> None:
    """Use-time re-check of the settings, whatever way the model was built.

    ``model_copy`` and ``model_construct`` skip validation, so the types and
    ranges the config enforces are required again here. Fixed word, no value.
    """
    if (
        type(source.auto_refresh) is not bool
        or type(source.refresh_within_days) is not int
        or not 1 <= source.refresh_within_days <= 59
        or (
            source.token_expires is not None
            and (type(source.token_expires) is not date)
        )
    ):
        raise MetaError("bad_source_setting")
    if isinstance(source, ThreadsSource):
        uid = getattr(source, "user_id", None)
        if not isinstance(uid, str) or not (
            uid.isascii() and uid.isdigit() and len(uid) <= 24
        ):
            raise MetaError("bad_source_setting")


def follower_total(
    source: MetaSource,
    env: Mapping[str, str],
    fetch: Fetch,
    sink: MetaTokenSink | None,
    today: date,
) -> object:
    """The raw followers value; the caller validates it as a count."""
    credential_name(source)
    check_source(source)
    if source.auto_refresh is True and sink is None:
        # Automatic refresh only with a sink the caller supplies; the default
        # NoopSink cannot keep a token, so this setting is refused without one.
        raise MetaError("refresh_sink_required")
    session = _Session(
        source, env, fetch, sink if sink is not None else NoopSink(), today
    )
    session.maybe_refresh()
    if isinstance(source, InstagramSource):
        reply = session.read(f"/{INSTAGRAM_VERSION}/me", {"fields": "followers_count"})
        if "followers_count" not in reply:
            raise MetaError("missing_field")
        return reply["followers_count"]
    reply = session.read(
        f"/{THREADS_VERSION}/{source.user_id}/threads_insights",
        {"metric": "followers_count"},
    )
    data = reply.get("data")
    if isinstance(data, list):
        for item in data:
            if isinstance(item, dict) and item.get("name") == "followers_count":
                total = item.get("total_value")
                if isinstance(total, dict) and "value" in total:
                    return total["value"]
    raise MetaError("missing_field")


# ---------------------------------------------------------------------------
# Optional Threads insights (issue 394). Off unless ``insights`` is true.
#
# VERIFIED 2026-11-09 https://developers.facebook.com/docs/threads/insights :
#   GET https://graph.threads.com/v1.0/<id>/threads_insights with ``metric`` (a
#   comma separated list) and optional ``since`` / ``until`` (Unix time or date;
#   default yesterday to today; earliest 1712991600). ``views`` is a time series
#   (``values`` of ``value`` and ``end_time``, ``period: day``); ``likes``,
#   ``replies``, ``reposts``, ``quotes`` are total-value metrics
#   (``total_value.value``); all accept since and until. ``replies`` counts only
#   top-level replies. Permission ``threads_manage_insights``.
# The page contradicts itself once: one example shows ``views`` as a total value.
# This code accepts either shape for ``views`` (UNVERIFIED which one is live); the
# series shape is checked against the requested window, the total_value shape is
# stored under its own metric because its window is vendor-defined.
# UNVERIFIED: whether ``until`` is inclusive, the data delay, and that a day
# boundary is a UTC midnight (the documented example shows 08:00 UTC end times),
# so "7 UTC days" is the requested range, not a proven boundary.
# ``clicks`` is not collected: it is keyed by third-party link URLs.
# ---------------------------------------------------------------------------

INSIGHT_WINDOW_DAYS = 7
INSIGHT_ENGAGEMENT = ("likes", "replies", "reposts", "quotes")
MAX_INSIGHT_VALUE = 10**12


def _insight_int(value: object) -> int | None:
    if type(value) is not int or not 0 <= value <= MAX_INSIGHT_VALUE:
        return None
    return value


def _end_time(value: object) -> datetime | None:
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%S%z")
    except ValueError:
        return None
    return parsed.astimezone(UTC)


def _series_total(
    item: Mapping[str, object], since: datetime, until: datetime
) -> tuple[int, bool] | None:
    """(sum, window_verified). The series shape is bound to the request.

    ``period`` must be ``day``; there must be 6 or 7 points (one per requested
    day, at most one missing at either edge); every ``end_time`` must parse, lie
    in ``[since, until + 1 day)`` (exclusive upper bound; a day ending at 08:00
    UTC, as the docs example shows, can end after ``until``) and fall on its own
    UTC date. This is the strictest reading consistent with the documented
    example; the vendor's exact day boundary is UNVERIFIED.
    The ``total_value`` shape carries no time
    information, so its window is vendor-defined and ``window_verified`` is False.
    """
    values = item.get("values")
    if isinstance(values, list):
        if item.get("period") != "day":
            raise MetaError("window_mismatch")
        # one point per requested day; one missing leading or trailing point is
        # tolerated, nothing else
        if not INSIGHT_WINDOW_DAYS - 1 <= len(values) <= INSIGHT_WINDOW_DAYS:
            raise MetaError("window_mismatch")
        total = 0
        seen: set[date] = set()
        for point in values:
            if not isinstance(point, dict):
                return None
            number = _insight_int(point.get("value"))
            when = _end_time(point.get("end_time"))
            if number is None:
                return None
            if when is None or when.date() in seen:
                raise MetaError("window_mismatch")
            if not since <= when < until + timedelta(days=1):
                raise MetaError("window_mismatch")
            seen.add(when.date())
            total += number
        days = sorted(seen)
        if any((b - a).days != 1 for a, b in zip(days, days[1:], strict=False)):
            raise MetaError("window_mismatch")  # an interior day is missing
        return total, True
    box = item.get("total_value")
    number = _insight_int(box.get("value")) if isinstance(box, dict) else None
    return None if number is None else (number, False)


def threads_insights(
    source: ThreadsSource,
    env: Mapping[str, str],
    fetch: Fetch,
    today: date,
) -> dict[str, int]:
    """``views_7d`` and ``engagement_7d`` over the last seven whole UTC days.

    Window: ``since`` is 00:00 UTC seven days before ``today``, ``until`` is
    00:00 UTC of ``today``. ``views_7d`` is the sum of the daily ``views``.
    ``engagement_7d`` = likes + replies + reposts + quotes (each a total over the
    same window). A metric is left out, never zero, when its figures are absent
    or of the wrong type. Never refreshes the token.
    """
    credential_name(source)
    check_source(source)
    if type(source.insights) is not bool:
        raise MetaError("bad_source_setting")
    session = _Session(source, env, fetch, NoopSink(), today)
    if source.token_expires is not None and source.token_expires < today:
        raise MetaError("token_expired")
    until = datetime.combine(today, time(0), tzinfo=UTC)
    since = until - timedelta(days=INSIGHT_WINDOW_DAYS)
    reply = session.read(
        f"/{THREADS_VERSION}/{source.user_id}/threads_insights",
        {
            "metric": ",".join(("views", *INSIGHT_ENGAGEMENT)),
            "since": str(int(since.timestamp())),
            "until": str(int(until.timestamp())),
        },
    )
    data = reply.get("data")
    if not isinstance(data, list) or len(data) > 20:
        raise MetaError("missing_field")
    found: dict[str, tuple[int, bool] | None] = {}
    for item in data:
        name = item.get("name") if isinstance(item, dict) else None
        if isinstance(name, str) and name in ("views", *INSIGHT_ENGAGEMENT):
            found[name] = _series_total(item, since, until)
    out: dict[str, int] = {}
    views = found.get("views")
    if views is not None:
        out["views_7d" if views[1] else "views_vendor_window"] = views[0]
    parts = [found.get(name) for name in INSIGHT_ENGAGEMENT]
    if all(p is not None for p in parts):
        out["engagement_7d"] = sum(p[0] for p in parts if p is not None)
    if not out:
        raise MetaError("missing_field")
    if any(value > MAX_VALUE for value in out.values()):
        raise MetaError("bad_aggregate")
    return out
