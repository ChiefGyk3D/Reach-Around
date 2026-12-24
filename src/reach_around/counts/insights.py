# SPDX-License-Identifier: Apache-2.0
"""Optional aggregate views and engagement numbers (issues 394 and 395).

Runs only for a source whose ``insights`` setting is exactly ``True`` (off by
default; the vendor behavior is partly UNVERIFIED, see docs/engagement-sources.md)
and only when the follower read of the same source succeeded in this run.

Every figure is a whole number over a stated window with a stated formula, stored
as a number in the history file and nowhere else. These metrics are OWNER REPORT
ONLY (``OWNER_REPORT_ONLY``): no link page or public file may show them. The kit
may read the specific figures named in ``kit_collected.KIT_FIGURES`` (and the
Instagram follower demographic counts), through that one reader only (#1257), into
gated analytics tiles with their window in the label; nothing else in the build
reads these figures and no visibility of any other path changes.
Failures are fixed words; no token, URL or response text reaches a log.
"""

from __future__ import annotations

import inspect
import re
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from itertools import islice
from typing import Any

from reach_around.config.numbers_sources import (
    MAX_SOURCES,
    InstagramSource,
    ThreadsSource,
    TiktokSource,
    YoutubeSource,
)
from reach_around.counts.history import (
    ANALYTICS_PROVIDER,
    INSTAGRAM_INSIGHTS_PROVIDER,
    MAX_VALUE,
)
from reach_around.counts.instagram_insights import (
    InstagramInsightsError,
    collect_instagram,
)
from reach_around.counts.meta_user import MetaError, threads_insights
from reach_around.counts.tiktok_user import TiktokError, video_stats
from reach_around.counts.youtube_analytics import (
    YoutubeAnalyticsError,
    collect_youtube,
)
from reach_around.counts.youtube_public import (
    PROVIDER as PUBLIC_PROVIDER,
)
from reach_around.counts.youtube_public import (
    YoutubePublicError,
    collect_public,
)
from reach_around.net.fetch import TIMEOUT as FETCH_TIMEOUT
from reach_around.net.fetch import FetchError, _budget_scope, fetch_json

Fetch = Callable[..., dict[str, object]]

# Per-run caps, checked where the work happens (a source built without model
# validation must not widen them): sources looked at, requests sent, seconds.
MAX_REQUESTS = 300
DEADLINE_SECONDS = 600.0

# metric -> (what it adds up, window); the text goes into the history note
METRICS: dict[tuple[str, str], str] = {
    ("tiktok", "videos_28d"): "count of public videos posted in the last 28 UTC days",
    (
        "tiktok",
        "video_views_28d",
    ): "sum of lifetime view_count of public videos posted in the last 28 UTC days",
    (
        "tiktok",
        "video_engagement_28d",
    ): "sum of lifetime likes+comments+shares, videos posted in last 28 UTC days",
    (
        "threads",
        "views_7d",
    ): "sum of daily views, end_time checked within 7 UTC days before the run day",
    (
        "threads",
        "views_vendor_window",
    ): "views total_value; window vendor-defined (since/until sent, unverified)",
    (
        "threads",
        "engagement_7d",
    ): "likes+replies+reposts+quotes totals; since/until sent, window vendor-defined",
}
OWNER_REPORT_ONLY = frozenset(name for _, name in METRICS)
# YouTube Analytics (#391) is the owner's authorized data: private, never shown
# publicly. Its figure names (views_1d, watch_minutes_1d, demo_*, geo_*) are
# produced by youtube_analytics.py; its notes state each window and the folding
# (which reduces noise and does not stop differencing across stored windows).
# Instagram insights (#393) are private in the same way: figures from
# instagram_insights.py carry the provider tag ``instagram_insights``.


_WORDS = frozenset(
    {
        "bad_credential_name",
        "bad_auto_refresh",
        "bad_source_setting",
        "missing_credential",
        "invalid_credential",
        "token_expired",
        "token_rejected",
        "scope_missing",
        "api_error",
        "missing_field",
        "window_incomplete",
        "window_mismatch",
        "bad_aggregate",
        "refresh_failed",
        "redirect",
        "too_large",
        "bad_json",
        "content_type",
        "rate_limited",
        "server_error",
        "bad_host",
        "no_data",
        "bad_report",
        "bad_row",
        "refresh_pending",
        "budget_exhausted",
    }
)

_HTTP_WORD = re.compile(r"http_[45][0-9]{2}", re.ASCII)


@dataclass(frozen=True)
class Figure:
    platform: str
    metric: str
    value: int
    note: str
    # A figure about a past UTC day carries that day; None means the run time.
    as_of_utc: str | None = None
    # Provenance, set by the collector that made the figure. It is never inferred
    # from ``platform``, which is a display slug the owner may rename.
    api_provider: str | None = None


@dataclass(frozen=True)
class InsightFailure:
    platform: str
    word: str


def _word(exc: Exception) -> str:
    kind = getattr(exc, "kind", "")
    if type(kind) is str and (kind in _WORDS or _HTTP_WORD.fullmatch(kind)):
        return kind
    return "fetch_failed"


def _youtube(
    source: YoutubeSource,
    ok_platforms: frozenset[str],
    env: Mapping[str, str],
    fetch: Fetch,
    stamp: datetime,
    figures: list[Figure],
    failures: list[InsightFailure],
) -> None:
    """Private YouTube Analytics figures; opt-in by ``analytics: true``."""
    if source.analytics is not True or source.platform not in ok_platforms:
        return
    try:
        measures, words = collect_youtube(source, env, fetch, stamp.date())
    except YoutubeAnalyticsError as exc:
        failures.append(InsightFailure(source.platform, _word(exc)))
        return
    except Exception:
        failures.append(InsightFailure(source.platform, "fetch_failed"))
        return
    failures.extend(InsightFailure(source.platform, word) for word in words)
    figures.extend(
        Figure(
            source.platform,
            m.metric,
            m.value,
            m.note,
            m.as_of_utc,
            ANALYTICS_PROVIDER,  # always, whatever the platform slug is
        )
        for m in measures
    )


def _youtube_public(
    source: YoutubeSource,
    env: Mapping[str, str],
    fetch: Fetch,
    figures: list[Figure],
    failures: list[InsightFailure],
) -> None:
    """Public YouTube Data API statistics; opt-in by ``public_stats: true``.

    Tagged ``youtube_data_api`` (public data, never the Analytics tag), so the
    kit may show them (owner decision 2026-12-16, #1258)."""
    if source.public_stats is not True:
        return
    try:
        found = collect_public(source, env, fetch)
    except YoutubePublicError as exc:
        failures.append(InsightFailure(source.platform, _word(exc)))
        return
    except Exception:
        failures.append(InsightFailure(source.platform, "fetch_failed"))
        return
    figures.extend(
        Figure(source.platform, f.metric, f.value, f.note, None, PUBLIC_PROVIDER)
        for f in found
    )


def _instagram(
    source: InstagramSource,
    ok_platforms: frozenset[str],
    env: Mapping[str, str],
    fetch: Fetch,
    stamp: datetime,
    figures: list[Figure],
    failures: list[InsightFailure],
) -> None:
    """Private Instagram insights; opt-in by ``analytics: true`` (#393)."""
    if source.analytics is not True or source.platform not in ok_platforms:
        return
    try:
        measures, words = collect_instagram(source, env, fetch, stamp.date())
    except InstagramInsightsError as exc:
        failures.append(InsightFailure(source.platform, _word(exc)))
        return
    except Exception:
        failures.append(InsightFailure(source.platform, "fetch_failed"))
        return
    failures.extend(InsightFailure(source.platform, word) for word in words)
    figures.extend(
        Figure(
            source.platform,
            m.metric,
            m.value,
            m.note,
            m.as_of_utc,
            INSTAGRAM_INSIGHTS_PROVIDER,  # always, whatever the platform slug is
        )
        for m in measures
    )


class _BudgetSpent(BaseException):  # noqa: N818
    """The run's request count or time is used up; fixed word, no detail.

    A BaseException on purpose: the collectors turn every ``Exception`` into a
    fixed failure word (to keep tokens out of messages), which would report a
    spent budget as ``fetch_failed``. ``collect`` is the only place that catches
    this and reports it once.
    """

    kind = "budget_exhausted"


def _is_fetch_json(fetch: object) -> bool:
    """True when ``fetch`` is ``fetch_json`` or a ``functools.partial`` of it."""
    current: object = fetch
    while isinstance(current, partial):
        current = current.func
    return current is fetch_json


def _bound_budget_keywords(
    fetch: object,
) -> tuple[Callable[[float], object] | None, float | None]:
    """Extract only ``before_attempt`` and ``deadline`` across ``partial`` layers."""
    before_attempt: Callable[[float], object] | None = None
    deadline: float | None = None
    layers: list[Mapping[str, Any]] = []
    current: object = fetch
    while isinstance(current, partial):
        layers.append(current.keywords)
        current = current.func
    for keywords in reversed(layers):
        if "before_attempt" in keywords:
            before_attempt = keywords["before_attempt"]
        if "deadline" in keywords:
            deadline = keywords["deadline"]
    return before_attempt, deadline


class _SealedFetch:
    """Hold a fetch callable without exposing bound partial kwargs in repr."""

    __slots__ = ("_fn",)

    def __init__(self, fn: Fetch) -> None:
        self._fn = fn

    def __call__(self, *args: Any, **kwargs: Any) -> dict[str, object]:
        try:
            return self._fn(*args, **kwargs)
        finally:
            args = ()
            kwargs.clear()

    def __repr__(self) -> str:
        return "<fetch>"


def _direct_budget_params(fetch: Fetch) -> frozenset[str]:
    """Which of ``clock``, ``deadline``, ``before_attempt`` can be bound directly.

    Returns all three for ``fetch_json`` (or partials of it), and the accepted
    subset for any custom wrapper whose signature explicitly declares
    ``deadline`` or ``before_attempt``.
    """
    if _is_fetch_json(fetch):
        return frozenset({"clock", "deadline", "before_attempt"})
    try:
        params = inspect.signature(fetch).parameters
    except (TypeError, ValueError):
        return frozenset()
    kw_kinds = (
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
        inspect.Parameter.KEYWORD_ONLY,
    )
    has_explicit_budget = any(
        name in params and params[name].kind in kw_kinds
        for name in ("deadline", "before_attempt")
    )
    if not has_explicit_budget:
        return frozenset()
    has_var_kw = any(
        param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values()
    )
    accepted: set[str] = set()
    for name in ("clock", "deadline", "before_attempt"):
        param = params.get(name)
        if has_var_kw or (param is not None and param.kind in kw_kinds):
            accepted.add(name)
    return frozenset(accepted)


class _Budget:
    """Caps for one run, checked at use time (a built model may skip validation)."""

    def __init__(
        self, requests: int, seconds: float, clock: Callable[[], float]
    ) -> None:
        self.left = requests
        self.clock = clock
        self.deadline = clock() + seconds
        self.spent = False
        self._lock = threading.RLock()

    def _peek(self) -> float:
        """Time left measured once, without spending a request yet."""
        with self._lock:
            remaining = self.deadline - self.clock()
            if self.left <= 0 or remaining <= 0:
                self.spent = True
                raise _BudgetSpent
            return remaining

    def take(self, now: float | None = None) -> float:
        """Spend one request; the time left, measured once, just before it."""
        with self._lock:
            current = self.clock() if now is None else now
            remaining = self.deadline - current
            if self.left <= 0 or remaining <= 0:
                self.spent = True
                raise _BudgetSpent
            self.left -= 1
            return remaining

    def _before_sleep(self, seconds: float) -> None:
        with self._lock:
            remaining = self.deadline - self.clock()
            if self.left <= 0 or remaining <= 0 or seconds >= remaining:
                self.spent = True
                raise _BudgetSpent

    def _charge_if_unused(self, charged: bool, *, skip: bool = False) -> None:
        with self._lock:
            if not charged and not skip and not self.spent:
                self.left -= 1

    def wrap(self, fetch: Fetch) -> Fetch:
        is_fetch_json = _is_fetch_json(fetch)
        bound_before, bound_deadline = _bound_budget_keywords(fetch)
        direct_params = _direct_budget_params(fetch)
        target = _SealedFetch(fetch)
        if is_fetch_json:

            def counted_fetch(*args: Any, **kwargs: Any) -> dict[str, object]:
                # Charge every transport attempt (including retries and
                # redirects) and bind the whole call to one absolute run
                # deadline across retries and retry waits. Direct kwargs also
                # bind clock/deadline/before_attempt on the call alongside
                # ``_budget_scope`` (deduplicated in ``_fetch_raw``).
                charged = False
                expired_before_attempt = False
                existing_before = kwargs.get("before_attempt", bound_before)
                existing_deadline = kwargs.get("deadline", bound_deadline)
                try:
                    with self._lock:
                        if self.left <= 0:
                            self.spent = True
                            raise _BudgetSpent

                    def on_attempt(now_mono: float) -> float:
                        nonlocal charged
                        charged = True
                        remaining = self.take(now_mono)
                        if existing_before is not None:
                            existing_before(now_mono)
                        return remaining

                    def on_expired(now_mono: float) -> None:
                        nonlocal expired_before_attempt
                        expired_before_attempt = True
                        with self._lock:
                            if now_mono >= self.deadline:
                                self.spent = True
                                raise _BudgetSpent

                    call_deadline = (
                        self.deadline
                        if existing_deadline is None
                        else min(existing_deadline, self.deadline)
                    )
                    kwargs["clock"] = self.clock
                    kwargs["deadline"] = call_deadline
                    kwargs["before_attempt"] = on_attempt

                    with _budget_scope(
                        clock=self.clock,
                        deadline=call_deadline,
                        before_attempt=on_attempt,
                        before_sleep=self._before_sleep,
                        on_expired=on_expired,
                    ):
                        return target(*args, **kwargs)
                finally:
                    self._charge_if_unused(charged, skip=expired_before_attempt)
                    existing_before = None
                    existing_deadline = None
                    args = ()
                    kwargs.clear()

            return counted_fetch

        def counted(*args: Any, **kwargs: Any) -> dict[str, object]:
            # A request may not run past the run's deadline: its own time limit
            # is cut to what is left, and any nested ``fetch_json`` call inside
            # a custom wrapper is still metered per transport attempt and bound
            # to this run's clock, absolute deadline and sleep check via
            # ``_budget_scope`` (plus direct kwargs when the wrapper's
            # signature explicitly accepts ``deadline`` or ``before_attempt``,
            # deduplicated in ``_fetch_raw``). Single-call stubs that never
            # enter ``_fetch_raw`` or call ``before_attempt`` are charged once
            # on exit.
            charged = False
            expired_before_attempt = False
            existing_before = (
                kwargs.get("before_attempt", bound_before)
                if "before_attempt" in direct_params
                else None
            )
            existing_deadline = (
                kwargs.get("deadline", bound_deadline)
                if "deadline" in direct_params
                else None
            )
            try:
                remaining = self._peek()
                own = kwargs.get("timeout", FETCH_TIMEOUT)
                kwargs["timeout"] = min(own, remaining)

                def on_attempt(now_mono: float) -> float:
                    nonlocal charged
                    charged = True
                    left_time = self.take(now_mono)
                    if existing_before is not None:
                        existing_before(now_mono)
                    return left_time

                def on_expired(now_mono: float) -> None:
                    nonlocal expired_before_attempt
                    expired_before_attempt = True
                    with self._lock:
                        if now_mono >= self.deadline:
                            self.spent = True
                            raise _BudgetSpent

                call_deadline = (
                    self.deadline
                    if existing_deadline is None
                    else min(existing_deadline, self.deadline)
                )
                if "clock" in direct_params:
                    kwargs["clock"] = self.clock
                if "deadline" in direct_params:
                    kwargs["deadline"] = call_deadline
                if "before_attempt" in direct_params:
                    kwargs["before_attempt"] = on_attempt

                with _budget_scope(
                    clock=self.clock,
                    deadline=call_deadline,
                    before_attempt=on_attempt,
                    before_sleep=self._before_sleep,
                    on_expired=on_expired,
                ):
                    return target(*args, **kwargs)
            except FetchError as exc:
                if exc.kind == "egress_timeout":
                    now_mono = self.clock()
                    with self._lock:
                        if now_mono >= self.deadline:
                            self.spent = True
                            expired_before_attempt = True
                            raise _BudgetSpent from None
                    if (
                        not charged
                        and existing_deadline is not None
                        and now_mono >= existing_deadline
                    ):
                        expired_before_attempt = True
                raise
            finally:
                self._charge_if_unused(charged, skip=expired_before_attempt)
                existing_before = None
                existing_deadline = None
                args = ()
                kwargs.clear()

        return counted


def collect(
    sources: list[Any],
    ok_platforms: frozenset[str],
    env: Mapping[str, str],
    fetch: Fetch,
    now: datetime,
    *,
    max_sources: int = MAX_SOURCES,
    max_requests: int = MAX_REQUESTS,
    deadline_seconds: float = DEADLINE_SECONDS,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[list[Figure], list[InsightFailure]]:
    """Figures for each opted-in source whose follower read succeeded.

    At most ``max_sources`` sources are looked at, at most ``max_requests``
    requests are sent and the run stops at the deadline; whatever is left out is
    reported as ``budget_exhausted``, and the figures already gathered are kept.

    An injected ``fetch`` callable that wraps ``fetch_json`` without accepting
    and forwarding ``deadline`` and ``before_attempt`` must run on the caller
    thread so the thread-local budget scope applies to nested retries and
    redirects.
    """
    figures: list[Figure] = []
    failures: list[InsightFailure] = []
    stamp = now.astimezone(UTC)
    budget = _Budget(max_requests, deadline_seconds, clock)
    fetch = budget.wrap(fetch)
    # Walk the list lazily and look at no more than a bounded window of it, so a
    # list built without model validation (which limits it to MAX_SOURCES) costs
    # a bounded amount of work and memory; entries past the window are neither
    # looked at nor named.
    done = 0
    for source in islice(sources, max_sources + MAX_SOURCES):
        # A source with no opt-in, or whose follower read did not succeed, costs
        # nothing and takes no place in the cap, so it cannot starve a valid one
        # later in the list; the window above still bounds the walk.
        if not _opted_in(source) or source.platform not in ok_platforms:
            continue
        if done >= max_sources or budget.spent or clock() >= budget.deadline:
            failures.append(InsightFailure(source.platform, "budget_exhausted"))
            continue
        done += 1
        try:
            _collect_one(source, ok_platforms, env, fetch, stamp, figures, failures)
        except _BudgetSpent:
            budget.spent = True  # reported once just below
        if budget.spent:
            failures.append(InsightFailure(source.platform, "budget_exhausted"))
    return figures, failures


def _opted_in(source: Any) -> bool:
    """True for a source type this layer collects for, with its opt-in set."""
    if isinstance(source, YoutubeSource):
        return (
            getattr(source, "analytics", False) is True
            or getattr(source, "public_stats", False) is True
        )
    if isinstance(source, InstagramSource):
        return getattr(source, "analytics", False) is True
    if isinstance(source, TiktokSource | ThreadsSource):
        return getattr(source, "insights", False) is True
    return False


def _collect_one(
    source: Any,
    ok_platforms: frozenset[str],
    env: Mapping[str, str],
    fetch: Fetch,
    stamp: datetime,
    figures: list[Figure],
    failures: list[InsightFailure],
) -> None:
    if isinstance(source, YoutubeSource):
        _youtube(source, ok_platforms, env, fetch, stamp, figures, failures)
        _youtube_public(source, env, fetch, figures, failures)
        return
    if isinstance(source, InstagramSource):
        _instagram(source, ok_platforms, env, fetch, stamp, figures, failures)
        return
    if not _opted_in(source) or source.platform not in ok_platforms:
        return
    try:
        if isinstance(source, TiktokSource):
            numbers = video_stats(source, env, fetch, int(stamp.timestamp()))
        else:
            numbers = threads_insights(source, env, fetch, stamp.date())
    except (FetchError, TiktokError, MetaError) as exc:
        failures.append(InsightFailure(source.platform, _word(exc)))
        return
    except Exception:
        failures.append(InsightFailure(source.platform, "fetch_failed"))
        return
    for metric, value in sorted(numbers.items()):
        if type(value) is not int or not 0 <= value <= MAX_VALUE:
            failures.append(InsightFailure(source.platform, "bad_aggregate"))
            continue
        note = METRICS.get((source.kind, metric))
        if note is not None:
            figures.append(Figure(source.platform, metric, value, note))


__all__ = ["OWNER_REPORT_ONLY", "Figure", "InsightFailure", "collect"]
