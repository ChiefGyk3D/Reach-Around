# SPDX-License-Identifier: Apache-2.0
# ruff: noqa: S105
"""TikTok video stats (#395) and Threads insights (#394). Mocked transport only.

Every fixture is SYNTHETIC: built by hand from the response shapes the vendor
docs describe (read 2026-11-09). Nothing is recorded from a live call. Values
and tokens are sentinels.
"""

from __future__ import annotations

import json
import time
from datetime import UTC, date, datetime
from functools import partial
from pathlib import Path
from typing import Any

import pytest

import reach_around.commands.counts as counts_cmd
from fakenet import FakeTransport, reply
from reach_around.cli import main
from reach_around.config.numbers_sources import ThreadsSource, TiktokSource
from reach_around.counts.history import read_history
from reach_around.counts.insights import OWNER_REPORT_ONLY, collect
from reach_around.counts.meta_user import MetaError, threads_insights
from reach_around.counts.tiktok_user import TiktokError, video_stats
from reach_around.net.fetch import FetchError, fetch_json

NOW = datetime(2026, 11, 9, 12, 0, tzinfo=UTC)
NOW_S = int(NOW.timestamp())
DAY = 86_400
TT_ENV = {"TIKTOK_ACCESS_TOKEN": "SENTINEL-TT-ACCESS"}
TH_ENV = {"THREADS_ACCESS_TOKEN": "SENTINEL-TH-TOKEN"}
SECRETS = [*TT_ENV.values(), *TH_ENV.values()]
TT = TiktokSource.model_validate(
    {"platform": "tiktok", "kind": "tiktok", "insights": True}
)
TH = ThreadsSource.model_validate(
    {"platform": "threads", "kind": "threads", "user_id": "42", "insights": True}
)
VIDEO = "https://open.tiktokapis.com/v2/video/list/"
INSIGHTS = "https://graph.threads.com/v1.0/42/threads_insights"


def video(
    age_days: float, views: Any = 100, likes: Any = 10, **kw: Any
) -> dict[str, Any]:
    out = {
        "id": "7000000000000000001",
        "create_time": NOW_S - int(age_days * DAY),
        "view_count": views,
        "like_count": likes,
        "comment_count": 2,
        "share_count": 3,
    }
    out.update(kw)
    return {k: v for k, v in out.items() if v is not ...}


def page(videos: list[Any], more: bool = False, cursor: int = 1_700_000_000_000) -> Any:
    return reply(
        {
            "data": {"videos": videos, "cursor": cursor, "has_more": more},
            "error": {"code": "ok", "message": "", "log_id": "x"},
        }
    )


def tt_fetch(*pages: Any) -> tuple[Any, FakeTransport]:
    queue = list(pages)
    transport = FakeTransport({VIDEO: lambda request: queue.pop(0)})
    return partial(fetch_json, transport=transport, sleep=lambda s: None), transport


def series(name: str, values: list[int]) -> dict[str, Any]:
    values = values + [0] * (7 - len(values)) if len(values) < 6 else values
    return {
        "name": name,
        "period": "day",
        "values": [
            {"value": v, "end_time": f"2026-11-{i + 3:02d}T08:00:00+0000"}
            for i, v in enumerate(values)
        ],
    }


def total(name: str, value: Any) -> dict[str, Any]:
    return {"name": name, "total_value": {"value": value}}


def th_ok() -> Any:
    return reply(
        {
            "data": [
                series("views", [10, 20, 30]),
                total("likes", 5),
                total("replies", 4),
                total("reposts", 3),
                total("quotes", 2),
            ]
        }
    )


def th_fetch(answer: Any) -> tuple[Any, FakeTransport]:
    transport = FakeTransport({INSIGHTS: answer})
    return partial(fetch_json, transport=transport, sleep=lambda s: None), transport


# ---- TikTok parsing, windows ----


def test_tiktok_sums_only_videos_inside_the_28_day_window() -> None:
    fetch, transport = tt_fetch(
        page([video(1, 100), video(27, 50), video(29, 9999, 9999)])
    )
    out = video_stats(TT, TT_ENV, fetch, NOW_S)
    assert out == {
        "videos_28d": 2,
        "video_views_28d": 150,
        "video_engagement_28d": (10 + 2 + 3) * 2,
    }
    call = transport.calls[0]
    assert call.method == "POST"
    assert json.loads(call.body or b"") == {"max_count": 20}
    assert call.headers["Authorization"] == "Bearer SENTINEL-TT-ACCESS"
    assert call.headers["Content-Type"] == "application/json"
    assert "SENTINEL" not in call.path


def test_tiktok_pages_with_cursor_until_the_window_ends() -> None:
    fetch, transport = tt_fetch(
        page([video(1, 1)], more=True, cursor=2_000), page([video(40, 7)], cursor=1_000)
    )
    assert video_stats(TT, TT_ENV, fetch, NOW_S)["video_views_28d"] == 1
    assert json.loads(transport.calls[1].body or b"") == {
        "max_count": 20,
        "cursor": 2_000,
    }


def test_tiktok_no_videos_is_a_real_zero() -> None:
    fetch, _ = tt_fetch(page([]))
    out = video_stats(TT, TT_ENV, fetch, NOW_S)
    assert out["video_views_28d"] == 0 and out["videos_28d"] == 0


def test_tiktok_page_limit_before_window_end_is_incomplete_not_a_number() -> None:
    pages = [page([video(1, 1)], more=True, cursor=10_000 - i) for i in range(5)]
    fetch, _ = tt_fetch(*pages)
    with pytest.raises(TiktokError) as err:
        video_stats(TT, TT_ENV, fetch, NOW_S)
    assert err.value.kind == "window_incomplete"


def test_tiktok_missing_engagement_fields_drop_only_that_metric() -> None:
    fetch, _ = tt_fetch(page([video(1, 5), video(2, 5, likes=...)]))
    out = video_stats(TT, TT_ENV, fetch, NOW_S)
    assert out["video_views_28d"] == 10
    assert "video_engagement_28d" not in out


def test_tiktok_missing_views_drop_views_but_keep_engagement() -> None:
    fetch, _ = tt_fetch(page([video(1, views=...)]))
    out = video_stats(TT, TT_ENV, fetch, NOW_S)
    assert "video_views_28d" not in out and out["video_engagement_28d"] == 15


def test_tiktok_missing_create_time_is_refused() -> None:
    fetch, _ = tt_fetch(page([video(1, create_time=...)]))
    with pytest.raises(TiktokError) as err:
        video_stats(TT, TT_ENV, fetch, NOW_S)
    assert err.value.kind == "missing_field"


@pytest.mark.parametrize("bad", ["100", 1.5, True, -1, [1], None, 10**13], ids=repr)
def test_tiktok_wrong_typed_view_count_is_never_summed(bad: Any) -> None:
    fetch, _ = tt_fetch(page([video(1, views=bad), video(2, 5)]))
    out = video_stats(TT, TT_ENV, fetch, NOW_S)
    assert "video_views_28d" not in out


@pytest.mark.parametrize(
    "payload",
    [
        {"data": {"videos": "x", "has_more": False}},
        {"data": {"videos": [1, 2], "has_more": False}},
        {"data": {"videos": [video(1)] * 81, "has_more": False}},
        {"data": [], "error": {"code": "ok"}},
        {"data": {"videos": [], "has_more": True, "cursor": "x"}},
        {"data": {"videos": [], "has_more": True}},
        {"data": {"videos": [video(1)]}, "error": {"code": "internal_error"}},
    ],
)
def test_tiktok_hostile_shapes_fail_with_a_fixed_word(payload: dict[str, Any]) -> None:
    fetch, _ = tt_fetch(reply(payload))
    with pytest.raises(TiktokError) as err:
        video_stats(TT, TT_ENV, fetch, NOW_S)
    assert err.value.kind in ("missing_field", "api_error")


def test_tiktok_cursor_that_does_not_go_back_is_refused() -> None:
    fetch, _ = tt_fetch(
        page([video(1)], more=True, cursor=5), page([video(2)], more=True, cursor=5)
    )
    with pytest.raises(TiktokError) as err:
        video_stats(TT, TT_ENV, fetch, NOW_S)
    assert err.value.kind == "missing_field"


def test_tiktok_huge_body_redirect_and_401_use_fixed_words() -> None:
    for answer, word in (
        (reply(body=b"{" + b" " * 70_000 + b"}"), "too_large"),
        (
            reply({}, status=302, headers={"location": "https://evil.example/x"}),
            "redirect",
        ),
        (
            reply({"error": {"code": "access_token_invalid"}}, status=401),
            "token_expired",
        ),
        (
            reply({"error": {"code": "scope_not_authorized"}}, status=401),
            "scope_missing",
        ),
    ):
        fetch, _ = tt_fetch(answer)
        with pytest.raises((FetchError, TiktokError)) as err:
            video_stats(TT, TT_ENV, fetch, NOW_S)
        assert err.value.kind == word  # type: ignore[attr-defined]


def test_tiktok_never_refreshes_in_the_insights_path() -> None:
    src = TT.model_copy(update={"auto_refresh": True})
    env = {
        **TT_ENV,
        "TIKTOK_REFRESH_TOKEN": "SENTINEL-R",
        "TIKTOK_CLIENT_KEY": "k",
        "TIKTOK_CLIENT_SECRET": "s",
    }
    fetch, transport = tt_fetch(
        reply({"error": {"code": "access_token_invalid"}}, status=401)
    )
    with pytest.raises(TiktokError) as err:
        video_stats(src, env, fetch, NOW_S)
    assert err.value.kind == "token_expired"
    assert len(transport.calls) == 1


def test_tiktok_names_and_missing_token_checked_at_use() -> None:
    fetch, transport = tt_fetch(page([]))
    bad = TT.model_copy(update={"access_token_env": "OTHER_TOKEN"})
    with pytest.raises(TiktokError) as err:
        video_stats(bad, {"OTHER_TOKEN": "x"}, fetch, NOW_S)
    assert err.value.kind == "bad_credential_name"
    with pytest.raises(TiktokError) as err2:
        video_stats(TT, {}, fetch, NOW_S)
    assert err2.value.kind == "missing_credential"
    assert not transport.calls


def test_tiktok_unexpected_fetch_exception_becomes_a_fixed_word() -> None:
    def boom(url: str, **kw: Any) -> dict[str, Any]:
        raise RuntimeError("SENTINEL-TT-ACCESS leaked in text")

    with pytest.raises(TiktokError) as err:
        video_stats(TT, TT_ENV, boom, NOW_S)
    assert err.value.kind == "fetch_failed"
    assert "SENTINEL" not in repr(err.value) and err.value.__cause__ is None
    assert err.value.__context__ is None


# ---- Threads ----


def test_threads_window_formula_and_request() -> None:
    fetch, transport = th_fetch(th_ok())
    out = threads_insights(TH, TH_ENV, fetch, date(2026, 11, 9))
    assert out == {"views_7d": 60, "engagement_7d": 14}
    path = transport.calls[0].path
    assert "metric=views%2Clikes%2Creplies%2Creposts%2Cquotes" in path
    until = int(datetime(2026, 11, 9, tzinfo=UTC).timestamp())
    assert f"until={until}" in path and f"since={until - 7 * DAY}" in path
    assert "clicks" not in path


def test_threads_views_as_total_value_shape_is_accepted() -> None:
    fetch, _ = th_fetch(reply({"data": [total("views", 77)]}))
    assert threads_insights(TH, TH_ENV, fetch, date(2026, 11, 9)) == {
        "views_vendor_window": 77
    }


def test_threads_missing_one_engagement_part_drops_engagement() -> None:
    answer = reply(
        {"data": [series("views", [1]), total("likes", 1), total("replies", 1)]}
    )
    fetch, _ = th_fetch(answer)
    assert threads_insights(TH, TH_ENV, fetch, date(2026, 11, 9)) == {"views_7d": 1}


@pytest.mark.parametrize(
    "data",
    [
        [],
        "x",
        [total("views", "5")],
        [total("views", True)],
        [total("views", -1)],
        [{"name": "views", "values": []}],
        [{"name": "views", "values": [{"value": 1.5}]}],
        [{"name": "views", "values": [{"value": 1}] * 40}],
        [{"name": "views", "total_value": []}],
        [1, None, "views"],
    ],
    ids=repr,
)
def test_threads_hostile_shapes_store_nothing(data: Any) -> None:
    fetch, _ = th_fetch(reply({"data": data}))
    with pytest.raises(MetaError) as err:
        threads_insights(TH, TH_ENV, fetch, date(2026, 11, 9))
    assert err.value.kind in ("missing_field", "window_mismatch")


def test_threads_failures_are_fixed_words() -> None:
    for answer, word in (
        (
            reply({}, status=302, headers={"location": "https://evil.example/"}),
            "redirect",
        ),
        (reply(body=b"[" + b"1," * 40_000 + b"1]"), "too_large"),
        (reply({}, status=401), "token_rejected"),
        (reply({}, status=500), "server_error"),
    ):
        fetch, _ = th_fetch(answer)
        with pytest.raises((FetchError, MetaError)) as err:
            threads_insights(TH, TH_ENV, fetch, date(2026, 11, 9))
        assert err.value.kind == word  # type: ignore[attr-defined]


def test_threads_expired_token_day_makes_no_request() -> None:
    src = TH.model_copy(update={"token_expires": date(2026, 11, 1)})
    fetch, transport = th_fetch(th_ok())
    with pytest.raises(MetaError) as err:
        threads_insights(src, TH_ENV, fetch, date(2026, 11, 9))
    assert err.value.kind == "token_expired"
    assert not transport.calls


def test_threads_credential_name_and_setting_type_checked_at_use() -> None:
    fetch, transport = th_fetch(th_ok())
    forged = TH.model_copy(update={"user_id": "../x"})
    with pytest.raises(MetaError):
        threads_insights(forged, TH_ENV, fetch, date(2026, 11, 9))
    forged = TH.model_copy(update={"insights": "yes"})
    with pytest.raises(MetaError):
        threads_insights(forged, TH_ENV, fetch, date(2026, 11, 9))
    assert not transport.calls


def test_threads_unexpected_exception_has_no_url_in_it() -> None:
    def boom(url: str, **kw: Any) -> dict[str, Any]:
        raise RuntimeError(url)

    with pytest.raises(MetaError) as err:
        threads_insights(TH, TH_ENV, boom, date(2026, 11, 9))
    assert err.value.kind == "fetch_failed"
    assert err.value.__cause__ is None and err.value.__context__ is None


# ---- collect: opt-in, gating, no leak ----


def test_collect_is_off_by_default_and_needs_a_good_follower_read() -> None:
    plain = TiktokSource.model_validate({"platform": "tiktok", "kind": "tiktok"})
    assert plain.insights is False
    fetch, transport = tt_fetch(page([video(1)]))
    assert collect([plain], frozenset({"tiktok"}), TT_ENV, fetch, NOW) == ([], [])
    assert collect([TT], frozenset(), TT_ENV, fetch, NOW) == ([], [])
    assert not transport.calls


def test_collect_reports_a_failure_word_and_keeps_other_sources_going() -> None:
    fetch_t, _ = tt_fetch(
        reply({}, status=302, headers={"location": "https://x.example/"})
    )
    figures, failures = collect([TT], frozenset({"tiktok"}), TT_ENV, fetch_t, NOW)
    assert figures == [] and [(f.platform, f.word) for f in failures] == [
        ("tiktok", "redirect")
    ]


def test_collect_figures_carry_a_note_naming_window_and_formula() -> None:
    fetch, _ = th_fetch(th_ok())
    figures, failures = collect([TH], frozenset({"threads"}), TH_ENV, fetch, NOW)
    assert not failures
    assert {f.metric for f in figures} == {"views_7d", "engagement_7d"}
    assert all("UTC" in f.note or "vendor-defined" in f.note for f in figures)
    assert {f.metric for f in figures} <= OWNER_REPORT_ONLY


SRC_ROOT = Path(__file__).resolve().parents[1] / "src"
BANNED = frozenset(
    {
        "reach_around.counts.history",
        "reach_around.counts.insights",
        "reach_around.counts.instagram_insights",
        "reach_around.counts.youtube_analytics",
        "reach_around.funnel.private_analytics",
    }
)
PUBLIC_SIDE = ("site", "kit", "editor", "preview", "config", "editing")


def _module_names(root: Path) -> dict[str, Path]:
    found: dict[str, Path] = {}
    for path in sorted((root / "reach_around").rglob("*.py")):
        parts = list(path.relative_to(root).with_suffix("").parts)
        if parts[-1] == "__init__":
            parts.pop()
        found[".".join(parts)] = path
    return found


def import_graph(root: Path) -> tuple[dict[str, set[str]], dict[str, str]]:
    """Edges module -> modules it can import, from the AST of every module.

    Counts: ``import``, ``from ... import`` (relative ones resolved), any call to
    ``importlib.import_module`` or ``__import__`` with a string constant (edge to
    that module), and importing a module executes its parent packages. Imports
    under ``if TYPE_CHECKING`` are NOT ignored: the strictest reading, so a
    typing-only bridge is also refused. A dynamic import whose argument is not a
    string constant is returned in the second mapping (module -> reason) and fails
    the check, since it cannot be followed.
    """
    import ast

    modules = _module_names(root)
    graph: dict[str, set[str]] = {m: set() for m in modules}
    opaque: dict[str, str] = {}

    def add(owner: str, target: str) -> None:
        # the longest known module that is a prefix of ``target``
        parts = target.split(".")
        for end in range(len(parts), 0, -1):
            name = ".".join(parts[:end])
            if name in modules:
                graph[owner].add(name)
                return

    for name, path in modules.items():
        is_pkg = path.name == "__init__.py"
        base = name.split(".") if is_pkg else name.split(".")[:-1]
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    add(name, alias.name)
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    keep = base[: len(base) - (node.level - 1)]
                    head = ".".join([*keep, *([node.module] if node.module else [])])
                else:
                    head = node.module or ""
                add(name, head)
                for alias in node.names:
                    add(name, f"{head}.{alias.name}")
            elif isinstance(node, ast.Call):
                func = node.func
                called = (
                    func.attr
                    if isinstance(func, ast.Attribute)
                    else func.id
                    if isinstance(func, ast.Name)
                    else ""
                )
                if called in ("import_module", "__import__"):
                    arg = node.args[0] if node.args else None
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                        add(name, arg.value)
                    else:
                        opaque[name] = called
    # importing a module also imports its parent packages
    for name in list(graph):
        parts = name.split(".")
        for end in range(1, len(parts)):
            parent = ".".join(parts[:end])
            if parent in modules:
                graph[name].add(parent)
    return graph, opaque


def reaches(graph: dict[str, set[str]], start: str, targets: frozenset[str]) -> bool:
    seen: set[str] = set()
    stack = [start]
    while stack:
        node = stack.pop()
        if node in seen:
            continue
        seen.add(node)
        if node in targets and node != start:
            return True
        stack.extend(graph.get(node, ()))
    return False


def violations(root: Path) -> list[str]:
    graph, opaque = import_graph(root)
    bad: list[str] = []
    for name in graph:
        top = name.split(".")[1] if "." in name else ""
        if top not in PUBLIC_SIDE and name not in PUBLIC_SIDE:
            continue
        if name in opaque:
            bad.append(f"{name}: dynamic import that cannot be followed")
        if name in BANNED or reaches(graph, name, BANNED):
            bad.append(f"{name}: can reach the history or insights modules")
    return bad


def test_owner_report_only_metrics_never_reach_the_build_or_kit() -> None:
    """Boundary: public-side code cannot reach the history store, even through a
    chain of other modules or a dynamic import. The figures live only there.

    This check is STATIC (it reads imports from the source text). It is defense
    in depth; the runtime proof is the differential build test in
    tests/test_youtube_analytics.py, which compares whole public output trees."""
    assert violations(SRC_ROOT) == []


def _tree(tmp_path: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        target = tmp_path / "reach_around" / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    return tmp_path


BASE = {
    "__init__.py": "",
    "counts/__init__.py": "",
    "counts/history.py": "X = 1\n",
    "site/__init__.py": "",
}


def test_boundary_check_rejects_a_direct_import(tmp_path: Path) -> None:
    root = _tree(
        tmp_path, {**BASE, "site/a.py": "from reach_around.counts import history\n"}
    )
    assert violations(root)


def test_boundary_check_rejects_a_dynamic_importlib_import(tmp_path: Path) -> None:
    text = 'import importlib\nimportlib.import_module("reach_around.counts.history")\n'
    assert violations(_tree(tmp_path, {**BASE, "site/a.py": text}))
    text = '__import__("reach_around.counts.history")\n'
    assert violations(_tree(tmp_path / "b", {**BASE, "site/a.py": text}))


def test_boundary_check_rejects_an_unfollowable_dynamic_import(tmp_path: Path) -> None:
    text = "import importlib\nimportlib.import_module(NAME)\n"
    assert violations(_tree(tmp_path, {**BASE, "site/a.py": text}))


def test_boundary_check_rejects_a_bridge_module(tmp_path: Path) -> None:
    files = {
        **BASE,
        "bridge.py": "from reach_around.counts.history import X\n",
        "middle.py": "from . import bridge\n",
        "site/a.py": "from reach_around.middle import something\n",
    }
    assert any("site.a" in v for v in violations(_tree(tmp_path, files)))


def test_boundary_check_accepts_an_unrelated_site_module(tmp_path: Path) -> None:
    files = {
        **BASE,
        "other.py": "Y = 2\n",
        "site/a.py": "from reach_around import other\n",
    }
    assert violations(_tree(tmp_path, files)) == []


# ---- review findings (Daybreak, PR 478) ----


@pytest.mark.parametrize("flag", ["true", 1, None, "false", 0, [True]], ids=repr)
def test_tiktok_has_more_must_be_a_real_boolean(flag: Any) -> None:
    payload = {
        "data": {"videos": [video(1)], "has_more": flag, "cursor": 5},
        "error": {"code": "ok"},
    }
    fetch, _ = tt_fetch(reply(payload))
    with pytest.raises(TiktokError) as err:
        video_stats(TT, TT_ENV, fetch, NOW_S)
    assert err.value.kind == "missing_field"


def test_tiktok_has_more_absent_is_refused() -> None:
    fetch, _ = tt_fetch(
        reply({"data": {"videos": [video(1)]}, "error": {"code": "ok"}})
    )
    with pytest.raises(TiktokError) as err:
        video_stats(TT, TT_ENV, fetch, NOW_S)
    assert err.value.kind == "missing_field"


def test_tiktok_page_over_the_documented_size_is_refused() -> None:
    fetch, _ = tt_fetch(page([video(1, 1)] * 21))
    with pytest.raises(TiktokError) as err:
        video_stats(TT, TT_ENV, fetch, NOW_S)
    assert err.value.kind == "missing_field"
    fetch, _ = tt_fetch(page([video(1, 1)] * 20))
    assert video_stats(TT, TT_ENV, fetch, NOW_S)["videos_28d"] == 20


def test_tiktok_final_aggregate_over_the_history_maximum_is_refused() -> None:
    big = 10**12  # each value is individually allowed
    fetch, _ = tt_fetch(page([video(1, big), video(2, big)]))
    with pytest.raises(TiktokError) as err:
        video_stats(TT, TT_ENV, fetch, NOW_S)
    assert err.value.kind == "bad_aggregate"


def test_tiktok_engagement_aggregate_over_the_maximum_is_refused() -> None:
    big = 10**12
    fetch, _ = tt_fetch(page([video(1, 1, likes=big), video(2, 1, likes=big)]))
    with pytest.raises(TiktokError) as err:
        video_stats(TT, TT_ENV, fetch, NOW_S)
    assert err.value.kind == "bad_aggregate"


def test_threads_views_sum_over_the_maximum_is_refused() -> None:
    values = [10**12, 10**12]
    fetch, _ = th_fetch(reply({"data": [series("views", values)]}))
    with pytest.raises(MetaError) as err:
        threads_insights(TH, TH_ENV, fetch, date(2026, 11, 9))
    assert err.value.kind == "bad_aggregate"


def test_threads_engagement_sum_over_the_maximum_is_refused() -> None:
    data = [total(n, 10**12) for n in ("likes", "replies", "reposts", "quotes")]
    fetch, _ = th_fetch(reply({"data": data}))
    with pytest.raises(MetaError) as err:
        threads_insights(TH, TH_ENV, fetch, date(2026, 11, 9))
    assert err.value.kind == "bad_aggregate"


def _views(period: str, points: list[tuple[int, Any]]) -> Any:
    return reply(
        {
            "data": [
                {
                    "name": "views",
                    "period": period,
                    "values": [{"value": v, "end_time": t} for v, t in points],
                }
            ]
        }
    )


@pytest.mark.parametrize(
    "answer",
    [
        _views("lifetime", [(100, "2026-11-03T08:00:00+0000")]),
        _views(
            "day",
            [(100, "2020-01-01T00:00:00+0000"), (200, "2035-01-01T00:00:00+0000")],
        ),
        _views("day", [(1, "2026-11-03T08:00:00+0000")] * 2),
        _views("day", [(1, "not a time")]),
        _views("day", [(1, "2026-11-01T08:00:00+0000")]),
        _views("day", [(1, "2026-11-12T08:00:00+0000")]),
        _views("day", [(1, f"2026-11-{d:02d}T08:00:00+0000") for d in range(2, 12)]),
        _views("day", [(1, 5)]),
        _views("day", [(1, "2026-11-03T08:00:00+0000")]),  # one sparse point
        _views("day", [(1, f"2026-11-{d:02d}T08:00:00+0000") for d in range(3, 8)]),
        _views("day", [(1, "2026-11-10T00:00:00+0000")] * 1),  # == until + 1 day
        _views(
            "day",
            [(1, f"2026-11-{d:02d}T08:00:00+0000") for d in range(3, 9)]
            + [(1, "2026-11-10T00:00:00+0000")],
        ),
        _views(
            "day",
            [(1, f"2026-11-{d:02d}T08:00:00+0000") for d in range(3, 9)]
            + [(1, "2026-11-08T20:00:00+0000")],
        ),  # two points on one UTC date
    ],
    ids=range(13),
)
def test_threads_views_series_must_match_the_requested_window(answer: Any) -> None:
    fetch, _ = th_fetch(answer)
    with pytest.raises(MetaError) as err:
        threads_insights(TH, TH_ENV, fetch, date(2026, 11, 9))
    assert err.value.kind == "window_mismatch"


def test_threads_views_series_one_missing_edge_point_is_tolerated() -> None:
    points = [(1, f"2026-11-{d:02d}T08:00:00+0000") for d in range(4, 10)]
    fetch, _ = th_fetch(_views("day", points))
    assert threads_insights(TH, TH_ENV, fetch, date(2026, 11, 9)) == {"views_7d": 6}


@pytest.mark.parametrize(
    "days",
    [(3, 4, 5, 7, 8, 9), (2, 3, 4, 6, 7, 8, 9), (3, 5, 6, 7, 8, 9)],
    ids=["six_with_a_hole", "seven_with_a_hole", "hole_next_to_an_edge"],
)
def test_threads_views_series_with_an_interior_gap_is_not_verified(
    days: tuple[int, ...],
) -> None:
    points = [(1, f"2026-11-{d:02d}T08:00:00+0000") for d in days]
    fetch, _ = th_fetch(_views("day", points))
    with pytest.raises(MetaError) as err:
        threads_insights(TH, TH_ENV, fetch, date(2026, 11, 9))
    assert err.value.kind == "window_mismatch"


def _threads_sources(count: int) -> list[ThreadsSource]:
    return [
        ThreadsSource.model_validate(
            {
                "platform": f"threads{i}",
                "kind": "threads",
                "user_id": "42",
                "insights": True,
            }
        )
        for i in range(count)
    ]


def test_collect_stops_at_the_request_budget_and_names_what_was_left() -> None:
    calls: list[int] = []

    def fetch(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append(1)
        return {"data": []}

    sources = _threads_sources(6)
    ok = frozenset(s.platform for s in sources)
    _, failures = collect(sources, ok, TH_ENV, fetch, NOW, max_requests=2)
    assert len(calls) == 2
    words = [f.word for f in failures]
    assert words.count("budget_exhausted") >= 1
    assert {f.platform for f in failures if f.word == "budget_exhausted"} >= {
        "threads3",
        "threads5",
    }


def test_a_spent_budget_is_reported_once_and_never_as_a_fetch_failure() -> None:
    def fetch(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise AssertionError("no request may be sent")

    sources = _threads_sources(3)
    ok = frozenset(s.platform for s in sources)
    _, failures = collect(sources, ok, TH_ENV, fetch, NOW, max_requests=0)
    assert [(f.platform, f.word) for f in failures] == [
        ("threads0", "budget_exhausted"),
        ("threads1", "budget_exhausted"),
        ("threads2", "budget_exhausted"),
    ]


def test_a_budget_spent_inside_a_collector_passes_every_generic_handler() -> None:
    """The budget signal is raised from inside the collector's own fetch calls,
    where broad ``except Exception`` handlers turn failures into fixed words.
    It must get through them, run cleanup, and be reported once."""
    from reach_around.counts.insights import _BudgetSpent

    cleaned: list[int] = []

    def fetch(*args: Any, **kwargs: Any) -> dict[str, Any]:
        try:
            raise _BudgetSpent
        finally:
            cleaned.append(1)  # unwinding ran the cleanup

    sources = _threads_sources(3)
    ok = frozenset(s.platform for s in sources)
    _, failures = collect(sources, ok, TH_ENV, fetch, NOW)
    assert cleaned == [1]
    assert [(f.platform, f.word) for f in failures] == [
        ("threads0", "budget_exhausted"),
        ("threads1", "budget_exhausted"),
        ("threads2", "budget_exhausted"),
    ]
    assert not issubclass(_BudgetSpent, Exception)


def test_every_request_is_given_no_more_time_than_the_run_has_left() -> None:
    now = [0.0]
    seen: list[float] = []

    def fetch(*args: Any, **kwargs: Any) -> dict[str, Any]:
        seen.append(kwargs["timeout"])
        now[0] += 3.0
        return {"data": []}

    sources = _threads_sources(3)
    ok = frozenset(s.platform for s in sources)
    collect(
        sources,
        ok,
        TH_ENV,
        fetch,
        NOW,
        deadline_seconds=8.0,
        clock=lambda: now[0],
    )
    assert seen == [8.0, 5.0, 2.0]  # the remaining time, never the full 10 s


def test_collect_looks_at_no_more_sources_than_the_cap() -> None:
    calls: list[int] = []

    def fetch(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append(1)
        return {"data": []}

    sources = _threads_sources(5)
    ok = frozenset(s.platform for s in sources)
    _, failures = collect(sources, ok, TH_ENV, fetch, NOW, max_sources=2)
    assert len(calls) == 2
    assert [f.platform for f in failures if f.word == "budget_exhausted"] == [
        "threads2",
        "threads3",
        "threads4",
    ]


def test_ineligible_sources_do_not_use_up_the_cap() -> None:
    """Sources whose follower read did not succeed take no place in the cap, so
    a valid source after them still gets its insights (and costs no request)."""
    calls: list[str] = []

    def fetch(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append("x")
        return {"data": []}

    sources = _threads_sources(4)
    ok = frozenset({sources[3].platform})  # the first three failed their read
    _, failures = collect(sources, ok, TH_ENV, fetch, NOW, max_sources=1)
    assert len(calls) >= 1  # the valid source was collected, not starved
    assert {f.platform for f in failures} <= {sources[3].platform}
    assert "budget_exhausted" not in [f.word for f in failures]


def test_failed_reads_ahead_of_a_valid_source_still_leave_it_collected() -> None:
    sources = _threads_sources(6)
    ok = frozenset({sources[5].platform})
    seen: list[Any] = []

    def fetch(*args: Any, **kwargs: Any) -> dict[str, Any]:
        seen.append(args)
        return {"data": []}

    _, failures = collect(sources, ok, TH_ENV, fetch, NOW, max_sources=2)
    assert seen  # reached the sixth source despite max_sources=2
    assert "budget_exhausted" not in [f.word for f in failures]


def test_total_work_stays_bounded_when_every_source_is_ineligible() -> None:
    touched = [0]
    template = _threads_sources(1)[0]

    class Many:
        def __iter__(self) -> Any:
            while touched[0] < 5_000_000:
                touched[0] += 1
                yield template

        def __len__(self) -> int:
            return 5_000_000

    calls: list[int] = []

    def fetch(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append(1)
        return {"data": []}

    _, failures = collect(Many(), frozenset(), TH_ENV, fetch, NOW, max_sources=1)  # type: ignore[arg-type]
    assert calls == []
    assert failures == []
    assert touched[0] <= 1 + 50 + 50


def test_collect_does_not_walk_an_unbounded_source_list() -> None:
    """A list built without model validation costs bounded work: only a
    window of it is touched and the report stays bounded."""
    touched = [0]
    template = _threads_sources(1)[0]

    class Many:
        def __iter__(self) -> Any:
            while touched[0] < 5_000_000:
                touched[0] += 1
                yield template

        def __len__(self) -> int:
            return 5_000_000

    fetch_calls: list[int] = []

    def fetch(*args: Any, **kwargs: Any) -> dict[str, Any]:
        fetch_calls.append(1)
        return {"data": []}

    ok = frozenset({template.platform})
    _, failures = collect(Many(), ok, TH_ENV, fetch, NOW, max_sources=1)  # type: ignore[arg-type]
    assert len(fetch_calls) == 1
    assert touched[0] <= 1 + 50 + 50
    assert len(failures) <= 100


def test_a_request_is_never_sent_with_time_the_run_does_not_have() -> None:
    """The time left is read once, right before the request: a clock that moves
    between two reads must not turn a spent deadline into one more request."""
    from reach_around.counts.insights import _Budget, _BudgetSpent

    reads = [0.0]

    def clock() -> float:
        value = reads[0]
        reads[0] += 0.6  # every read finds the clock further on
        return value

    sent: list[float] = []

    def fetch(*args: Any, **kwargs: Any) -> dict[str, Any]:
        sent.append(kwargs["timeout"])
        return {}

    budget = _Budget(5, 1.0, clock)
    counted = budget.wrap(fetch)
    counted()
    assert sent == [pytest.approx(0.4)]  # one read: 0.6 into a 1.0 s run
    with pytest.raises(_BudgetSpent):
        counted()  # read at 1.2 s: spent, nothing is sent
    assert len(sent) == 1
    assert budget.spent


def test_collect_stops_at_the_deadline() -> None:
    now = [0.0]
    calls: list[int] = []

    def fetch(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append(1)
        now[0] += 100.0  # every request takes a long time
        return {"data": []}

    sources = _threads_sources(5)
    ok = frozenset(s.platform for s in sources)
    _, failures = collect(
        sources, ok, TH_ENV, fetch, NOW, deadline_seconds=150.0, clock=lambda: now[0]
    )
    assert len(calls) == 2
    assert any(f.word == "budget_exhausted" for f in failures)


@pytest.mark.parametrize("cursor", [2**100, 2**63, 0, -5, True, 1.5, "7"], ids=repr)
def test_tiktok_cursor_must_be_a_positive_int64(cursor: Any) -> None:
    first = page([video(1)], more=True, cursor=cursor)
    fetch, transport = tt_fetch(first, page([]))
    with pytest.raises(TiktokError) as err:
        video_stats(TT, TT_ENV, fetch, NOW_S)
    assert err.value.kind == "missing_field"
    assert len(transport.calls) == 1  # the hostile cursor is never sent on


def test_tiktok_cursor_at_the_int64_maximum_is_sent() -> None:
    fetch, transport = tt_fetch(
        page([video(1)], more=True, cursor=2**63 - 1), page([video(40)])
    )
    video_stats(TT, TT_ENV, fetch, NOW_S)
    assert json.loads(transport.calls[1].body or b"")["cursor"] == 2**63 - 1


def test_threads_views_series_inside_the_window_is_accepted() -> None:
    points = [(1, f"2026-11-{d:02d}T08:00:00+0000") for d in range(3, 10)]
    fetch, _ = th_fetch(_views("day", points))
    assert threads_insights(TH, TH_ENV, fetch, date(2026, 11, 9)) == {"views_7d": 7}


def test_threads_total_value_views_is_stored_as_vendor_defined_window() -> None:
    fetch, _ = th_fetch(reply({"data": [total("views", 77)]}))
    out = threads_insights(TH, TH_ENV, fetch, date(2026, 11, 9))
    assert out == {"views_vendor_window": 77}
    figures, _ = collect(
        [TH],
        frozenset({"threads"}),
        TH_ENV,
        lambda u, **k: {"data": [total("views", 77)]},
        NOW,
    )
    note = figures[0].note
    assert "vendor-defined" in note and figures[0].metric in OWNER_REPORT_ONLY


# ---- end to end through counts refresh ----

CONFIG = """\
version: 1
creator: {name: Test Creator}
tabs:
  - id: home
    title: Home
    blocks:
      - id: socials
        items:
          - {platform: tiktok, handle: "@example", url: "https://example.com/t"}
numbers:
  history_file: history/social.jsonl
  sources:
    - {platform: tiktok, kind: tiktok, insights: true}
"""


def run(root: Path, monkeypatch: pytest.MonkeyPatch, routes: dict[str, Any]) -> int:
    (root / "history").mkdir(exist_ok=True)
    (root / "site.yaml").write_text(CONFIG, encoding="utf-8")
    monkeypatch.setattr(counts_cmd, "default_sleep", lambda s: None)
    transport = FakeTransport(routes)
    monkeypatch.setattr(counts_cmd, "default_transport", lambda: transport)
    monkeypatch.setenv("TIKTOK_ACCESS_TOKEN", TT_ENV["TIKTOK_ACCESS_TOKEN"])
    return main(["counts", "refresh", "--config", str(root / "site.yaml")])


INFO = "https://open.tiktokapis.com/v2/user/info/"


def info_ok() -> Any:
    return reply({"data": {"user": {"follower_count": 9}}, "error": {"code": "ok"}})


def test_refresh_stores_insight_numbers_with_notes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    now = int(time.time())
    vids = page([video(1, 10), video(3, 20)])
    vids2 = reply(
        {
            "data": {
                "videos": [
                    {**v, "create_time": now - DAY * (i + 1)}
                    for i, v in enumerate(json.loads(vids.body)["data"]["videos"])
                ],
                "has_more": False,
                "cursor": 1,
            },
            "error": {"code": "ok"},
        }
    )
    assert run(tmp_path, monkeypatch, {INFO: info_ok(), VIDEO: vids2}) == 0
    records = read_history(tmp_path / "history" / "social.jsonl").records
    got = {r.metric: (r.value, r.source, r.note) for r in records}
    assert got["followers"][0] == 9
    assert got["video_views_28d"][0] == 30
    assert got["video_views_28d"][2] and "28 UTC days" in got["video_views_28d"][2]
    out = capsys.readouterr()
    assert not any(s in out.out + out.err for s in SECRETS)


def test_insight_failure_keeps_followers_and_exits_nonzero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    routes = {
        INFO: info_ok(),
        VIDEO: reply({}, status=302, headers={"location": "https://x.example/"}),
    }
    assert run(tmp_path, monkeypatch, routes) == counts_cmd.EXIT_SOURCE_FAILED
    records = read_history(tmp_path / "history" / "social.jsonl").records
    assert [r.metric for r in records] == ["followers"]
    err = capsys.readouterr().err
    assert "tiktok: insights error (redirect)" in err
    assert "SENTINEL" not in err and "x.example" not in err


def test_tiktok_insights_flag_type_is_checked_at_use_before_the_environment() -> None:
    fetch, transport = tt_fetch(page([]))
    forged = TT.model_copy(update={"insights": "yes"})
    with pytest.raises(TiktokError) as err:
        video_stats(forged, TT_ENV, fetch, NOW_S)
    assert err.value.kind == "bad_source_setting"
    assert not transport.calls


def test_request_budget_counts_each_transport_retry_attempt() -> None:
    answers = iter([reply({}, status=503), th_ok()])
    sleeps: list[float] = []
    transport = FakeTransport({INSIGHTS: lambda req: next(answers)})
    fetch = partial(
        fetch_json, transport=transport, sleep=sleeps.append, jitter=lambda: 0.0
    )
    figures, failures = collect(
        [TH], frozenset({"threads"}), TH_ENV, fetch, NOW, max_requests=1
    )
    assert len(transport.calls) == 1
    assert sleeps == []
    assert figures == []
    assert [(f.platform, f.word) for f in failures] == [("threads", "budget_exhausted")]


def test_request_budget_counts_retries_across_multiple_sources() -> None:
    answers = iter([reply({}, status=503), th_ok(), th_ok()])
    transport = FakeTransport({INSIGHTS: lambda req: next(answers)})
    fetch = partial(
        fetch_json, transport=transport, sleep=lambda s: None, jitter=lambda: 0.0
    )
    sources = _threads_sources(2)
    ok = frozenset(s.platform for s in sources)
    figures, failures = collect(sources, ok, TH_ENV, fetch, NOW, max_requests=2)
    assert len(transport.calls) == 2
    assert {f.platform for f in figures} == {"threads0"}
    assert [(f.platform, f.word) for f in failures] == [
        ("threads1", "budget_exhausted")
    ]


def test_run_deadline_bounds_retry_waits_and_subsequent_attempt_deadlines() -> None:
    now = [0.0]
    sleeps: list[float] = []

    def clock() -> float:
        return now[0]

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    n = {"i": 0}

    def handler(req: Any) -> Any:
        n["i"] += 1
        if n["i"] == 1:
            now[0] += 1.5
            return reply({}, status=429, headers={"retry-after": "2"})
        now[0] += 0.5
        return reply({}, status=429, headers={"retry-after": "2"})

    transport = FakeTransport({INSIGHTS: handler})
    fetch = partial(
        fetch_json, transport=transport, sleep=fake_sleep, jitter=lambda: 0.0
    )
    figures, failures = collect(
        [TH],
        frozenset({"threads"}),
        TH_ENV,
        fetch,
        NOW,
        max_requests=5,
        deadline_seconds=5.0,
        clock=clock,
    )
    assert figures == []
    assert [(f.platform, f.word) for f in failures] == [("threads", "rate_limited")]
    assert len(transport.calls) == 2
    assert [c.deadline for c in transport.calls] == [
        pytest.approx(5.0),
        pytest.approx(5.0),
    ]
    assert sleeps == [2.0]
    assert now[0] <= 5.0


@pytest.mark.parametrize("forward_kwargs", [True, False])
def test_custom_fetch_wrapper_around_fetch_json_respects_request_budget(
    forward_kwargs: bool,
) -> None:
    answers = iter([reply({}, status=503), th_ok()])
    sleeps: list[float] = []
    transport = FakeTransport({INSIGHTS: lambda req: next(answers)})

    def custom_fetch(url: str, **kwargs: Any) -> dict[str, object]:
        if forward_kwargs:
            return fetch_json(
                url,
                transport=transport,
                sleep=sleeps.append,
                jitter=lambda: 0.0,
                **kwargs,
            )
        return fetch_json(
            url, transport=transport, sleep=sleeps.append, jitter=lambda: 0.0
        )

    figures, failures = collect(
        [TH], frozenset({"threads"}), TH_ENV, custom_fetch, NOW, max_requests=1
    )
    assert len(transport.calls) == 1
    assert sleeps == []
    assert figures == []
    assert [(f.platform, f.word) for f in failures] == [("threads", "budget_exhausted")]


@pytest.mark.parametrize("forward_kwargs", [True, False])
def test_custom_fetch_wrapper_around_fetch_json_respects_run_deadline(
    forward_kwargs: bool,
) -> None:
    now = [0.0]
    sleeps: list[float] = []

    def clock() -> float:
        return now[0]

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    n = {"i": 0}

    def handler(req: Any) -> Any:
        n["i"] += 1
        if n["i"] == 1:
            now[0] += 1.5
            return reply({}, status=429, headers={"retry-after": "2"})
        now[0] += 0.5
        return reply({}, status=429, headers={"retry-after": "2"})

    transport = FakeTransport({INSIGHTS: handler})

    def custom_fetch(url: str, **kwargs: Any) -> dict[str, object]:
        if forward_kwargs:
            return fetch_json(
                url,
                transport=transport,
                sleep=fake_sleep,
                jitter=lambda: 0.0,
                **kwargs,
            )
        return fetch_json(
            url,
            transport=transport,
            sleep=fake_sleep,
            jitter=lambda: 0.0,
            clock=lambda: 0.0,
            deadline=9999.0,
        )

    figures, failures = collect(
        [TH],
        frozenset({"threads"}),
        TH_ENV,
        custom_fetch,
        NOW,
        max_requests=5,
        deadline_seconds=5.0,
        clock=clock,
    )
    assert figures == []
    assert [(f.platform, f.word) for f in failures] == [("threads", "rate_limited")]
    assert len(transport.calls) == 2
    assert [c.deadline for c in transport.calls] == [
        pytest.approx(5.0),
        pytest.approx(5.0),
    ]
    assert sleeps == [2.0]
    assert now[0] <= 5.0


def test_budget_wrapper_clears_args_and_kwargs_locals_on_error() -> None:
    from reach_around.counts.insights import _Budget

    url_secret = "SENTINEL-URL-TOKEN"
    hdr_secret = "SENTINEL-HDR-TOKEN"

    def boom(*args: Any, **kwargs: Any) -> dict[str, object]:
        raise FetchError("server_error")

    for target in (
        boom,
        partial(
            fetch_json,
            transport=FakeTransport(
                {f"{INSIGHTS}?access_token={url_secret}": reply({}, status=503)}
            ),
            sleep=lambda s: None,
            max_attempts=1,
        ),
    ):
        wrapped = _Budget(5, 60.0, lambda: 0.0).wrap(target)
        with pytest.raises(FetchError) as caught:
            wrapped(
                f"{INSIGHTS}?access_token={url_secret}",
                headers={"Authorization": f"Bearer {hdr_secret}"},
            )
        tb = caught.value.__traceback__
        texts: list[str] = []
        while tb is not None:
            mod = str(tb.tb_frame.f_globals.get("__name__", ""))
            if mod == "reach_around.counts.insights":
                for name, value in tb.tb_frame.f_locals.items():
                    texts.append(f"{tb.tb_frame.f_code.co_name}:{name}={value!r}")
            tb = tb.tb_next
        assert texts
        for text in texts:
            assert url_secret not in text
            assert hdr_secret not in text


def test_budget_wrapper_does_not_retain_partial_headers_in_closure_or_frames() -> None:
    from reach_around.counts.insights import _Budget

    hdr_secret = "SENTINEL-PARTIAL-AUTH-TOKEN"
    before_calls: list[float] = []

    def custom_wrapper(
        url: str,
        *,
        deadline: float | None = None,
        before_attempt: Any = None,
        **kwargs: Any,
    ) -> dict[str, object]:
        raise FetchError("server_error")

    targets: list[Any] = [
        partial(
            fetch_json,
            transport=FakeTransport({INSIGHTS: reply({}, status=503)}),
            headers={"Authorization": f"Bearer {hdr_secret}"},
            sleep=lambda s: None,
            max_attempts=1,
        ),
        partial(
            partial(
                fetch_json,
                transport=FakeTransport({INSIGHTS: reply({}, status=503)}),
                headers={"Authorization": f"Bearer {hdr_secret}"},
            ),
            sleep=lambda s: None,
            max_attempts=1,
        ),
        partial(
            custom_wrapper,
            headers={"Authorization": f"Bearer {hdr_secret}"},
            deadline=99.0,
            before_attempt=before_calls.append,
        ),
    ]

    for target in targets:
        wrapped = _Budget(5, 60.0, lambda: 0.0).wrap(target)
        for cell in wrapped.__closure__ or ():
            assert hdr_secret not in repr(cell.cell_contents)
        with pytest.raises(FetchError) as caught:
            wrapped(INSIGHTS)
        tb = caught.value.__traceback__
        texts: list[str] = []
        while tb is not None:
            mod = str(tb.tb_frame.f_globals.get("__name__", ""))
            if mod.startswith("reach_around."):
                for name, value in tb.tb_frame.f_locals.items():
                    texts.append(f"{mod}.{tb.tb_frame.f_code.co_name}:{name}={value!r}")
            tb = tb.tb_next
        assert texts
        for text in texts:
            assert hdr_secret not in text

    # Partial kwargs binding (Authorization header, before_attempt, deadline)
    # still works on normal calls.
    ok_transport = FakeTransport({INSIGHTS: th_ok()})
    seen_before: list[float] = []
    ok_partial = partial(
        fetch_json,
        transport=ok_transport,
        headers={"Authorization": f"Bearer {hdr_secret}"},
        before_attempt=seen_before.append,
        deadline=14.0,
        sleep=lambda s: None,
    )
    ok_wrapped = _Budget(5, 100.0, lambda: 10.0).wrap(ok_partial)
    assert ok_wrapped(INSIGHTS)["data"]
    assert ok_transport.calls[0].headers["Authorization"] == f"Bearer {hdr_secret}"
    assert ok_transport.calls[0].deadline == pytest.approx(14.0)
    assert seen_before == [10.0]


def test_expired_explicit_deadline_does_not_consume_budget_slot() -> None:
    from reach_around.counts.insights import _Budget, _BudgetSpent

    transport = FakeTransport({INSIGHTS: th_ok()})
    hook_calls: list[float] = []

    def custom_wrapper(url: str, **kwargs: Any) -> dict[str, object]:
        return fetch_json(
            url,
            transport=transport,
            sleep=lambda s: None,
            deadline=40.0,
            before_attempt=hook_calls.append,
        )

    # 1. Direct partial(fetch_json) with expired explicit deadline (run budget alive).
    budget_direct = _Budget(3, 100.0, lambda: 50.0)
    wrapped_direct = budget_direct.wrap(
        partial(fetch_json, transport=transport, sleep=lambda s: None)
    )
    with pytest.raises(FetchError) as err_direct:
        wrapped_direct(INSIGHTS, deadline=40.0, before_attempt=hook_calls.append)
    assert err_direct.value.kind == "egress_timeout"
    assert budget_direct.left == 3
    assert budget_direct.spent is False
    assert hook_calls == []
    assert transport.calls == []

    # 2. Custom wrapper calling fetch_json with expired explicit deadline.
    budget_custom = _Budget(3, 100.0, lambda: 50.0)
    wrapped_custom = budget_custom.wrap(custom_wrapper)
    with pytest.raises(FetchError) as err_custom:
        wrapped_custom(INSIGHTS)
    assert err_custom.value.kind == "egress_timeout"
    assert budget_custom.left == 3
    assert budget_custom.spent is False
    assert hook_calls == []
    assert transport.calls == []

    # 3. Already-expired run budget still raises _BudgetSpent without consuming a slot.
    now = [0.0]
    budget_expired = _Budget(3, 10.0, lambda: now[0])
    wrapped_expired = budget_expired.wrap(
        partial(fetch_json, transport=transport, sleep=lambda s: None)
    )
    now[0] = 15.0
    with pytest.raises(_BudgetSpent):
        wrapped_expired(INSIGHTS, before_attempt=hook_calls.append)
    assert budget_expired.left == 3
    assert budget_expired.spent is True
    assert hook_calls == []
    assert transport.calls == []


def test_custom_wrapper_accepting_budget_params_enforces_budget_across_threads() -> (
    None
):
    """A wrapper that explicitly accepts clock/deadline/before_attempt gets them
    bound directly, enforcing budget and deadline even on a worker thread, and
    never double-charges when called on the caller thread."""
    import threading
    from collections.abc import Callable

    now = [0.0]

    def clock() -> float:
        return now[0]

    def run_in_thread(
        url: str,
        *,
        clock: Callable[[], float] = time.monotonic,
        deadline: float | None = None,
        before_attempt: Callable[[float], object] | None = None,
        **kwargs: Any,
    ) -> dict[str, object]:
        result: list[dict[str, object]] = []
        err: list[BaseException] = []

        def worker() -> None:
            try:
                result.append(
                    fetch_json(
                        url,
                        transport=transport,
                        sleep=lambda s: None,
                        jitter=lambda: 0.0,
                        clock=clock,
                        deadline=deadline,
                        before_attempt=before_attempt,
                        **kwargs,
                    )
                )
            except BaseException as exc:  # noqa: BLE001
                err.append(exc)

        thread = threading.Thread(target=worker)
        thread.start()
        thread.join()
        if err:
            raise err[0]
        return result[0]

    # Worker thread: max_requests=1 allows attempt 1 (503) and blocks retry 2.
    answers = iter([reply({}, status=503), th_ok()])
    transport = FakeTransport({INSIGHTS: lambda req: next(answers)})
    figures, failures = collect(
        [TH],
        frozenset({"threads"}),
        TH_ENV,
        run_in_thread,
        NOW,
        max_requests=1,
        deadline_seconds=5.0,
        clock=clock,
    )
    assert len(transport.calls) == 1
    assert transport.calls[0].deadline == pytest.approx(5.0)
    assert figures == []
    assert [(f.platform, f.word) for f in failures] == [("threads", "budget_exhausted")]

    # Caller thread with explicit params: 2 attempts under max_requests=2 must
    # NOT double-charge (both attempt 1 retry + attempt 2 succeed).
    answers2 = iter([reply({}, status=503), th_ok()])
    transport2 = FakeTransport({INSIGHTS: lambda req: next(answers2)})
    seen_direct: list[tuple[bool, float | None, bool]] = []

    def same_thread_wrapper(
        url: str,
        *,
        clock: Callable[[], float] = time.monotonic,
        deadline: float | None = None,
        before_attempt: Callable[[float], object] | None = None,
        **kwargs: Any,
    ) -> dict[str, object]:
        seen_direct.append(
            (clock is not time.monotonic, deadline, before_attempt is not None)
        )
        return fetch_json(
            url,
            transport=transport2,
            sleep=lambda s: None,
            jitter=lambda: 0.0,
            clock=clock,
            deadline=deadline,
            before_attempt=before_attempt,
            **kwargs,
        )

    figures2, failures2 = collect(
        [TH],
        frozenset({"threads"}),
        TH_ENV,
        same_thread_wrapper,
        NOW,
        max_requests=2,
        deadline_seconds=5.0,
        clock=clock,
    )
    assert len(seen_direct) == 1
    assert seen_direct[0][0] is True
    assert seen_direct[0][1] == pytest.approx(5.0)
    assert seen_direct[0][2] is True
    assert len(transport2.calls) == 2
    assert failures2 == []
    assert {f.metric for f in figures2} == {"views_7d", "engagement_7d"}


def test_worker_thread_run_budget_expiry_before_first_attempt_raises_budget_spent() -> (
    None
):
    """Run-budget expiry before attempt 1 on a worker thread (no _ACTIVE_BUDGET)
    must raise _BudgetSpent / budget_exhausted without charging a slot."""
    import threading
    from collections.abc import Callable

    from reach_around.counts.insights import _Budget, _BudgetSpent

    now = [0.0]

    def clock() -> float:
        return now[0]

    def make_worker_fetch(transport: FakeTransport, advance_to: float) -> Any:
        def worker_fetch(
            url: str,
            *,
            clock: Callable[[], float] = time.monotonic,
            deadline: float | None = None,
            before_attempt: Callable[[float], object] | None = None,
            **kwargs: Any,
        ) -> dict[str, object]:
            result: list[dict[str, object]] = []
            err: list[BaseException] = []

            def worker() -> None:
                now[0] = advance_to
                try:
                    result.append(
                        fetch_json(
                            url,
                            transport=transport,
                            sleep=lambda s: None,
                            jitter=lambda: 0.0,
                            clock=clock,
                            deadline=deadline,
                            before_attempt=before_attempt,
                            **kwargs,
                        )
                    )
                except BaseException as exc:  # noqa: BLE001
                    err.append(exc)

            thread = threading.Thread(target=worker)
            thread.start()
            thread.join()
            if err:
                raise err[0]
            return result[0]

        return worker_fetch

    # Direct _Budget verification: raises _BudgetSpent, sets spent=True, no slot charge.
    transport = FakeTransport({INSIGHTS: th_ok()})
    budget = _Budget(3, 5.0, clock)
    wrapped = budget.wrap(make_worker_fetch(transport, advance_to=6.0))
    with pytest.raises(_BudgetSpent):
        wrapped(INSIGHTS)
    assert budget.spent is True
    assert budget.left == 3
    assert transport.calls == []

    # End-to-end collect verification: reported as budget_exhausted, not timeout.
    now[0] = 0.0
    transport2 = FakeTransport({INSIGHTS: th_ok()})
    figures, failures = collect(
        [TH],
        frozenset({"threads"}),
        TH_ENV,
        make_worker_fetch(transport2, advance_to=6.0),
        NOW,
        max_requests=3,
        deadline_seconds=5.0,
        clock=clock,
    )
    assert figures == []
    assert [(f.platform, f.word) for f in failures] == [("threads", "budget_exhausted")]
    assert transport2.calls == []

    # Explicit deadline expiry (while run budget is alive) on a worker thread
    # still raises FetchError("egress_timeout") without consuming a slot.
    now[0] = 0.0
    transport3 = FakeTransport({INSIGHTS: th_ok()})
    budget3 = _Budget(3, 50.0, clock)
    wrapped3 = budget3.wrap(make_worker_fetch(transport3, advance_to=6.0))
    with pytest.raises(FetchError) as caught:
        wrapped3(INSIGHTS, deadline=5.0)
    assert caught.value.kind == "egress_timeout"
    assert budget3.spent is False
    assert budget3.left == 3
    assert transport3.calls == []


def test_worker_thread_run_budget_expiry_before_retry_raises_budget_spent() -> None:
    """Run-budget expiry before retry attempt 2 on a worker thread (charged=True)
    must set budget.spent=True and raise _BudgetSpent / budget_exhausted."""
    import threading
    from collections.abc import Callable

    from reach_around.counts.insights import _Budget, _BudgetSpent

    now = [0.0]

    def clock() -> float:
        return now[0]

    def make_retry_worker_fetch(transport: FakeTransport) -> Any:
        def slow_sleep(seconds: float) -> None:
            now[0] = 6.0  # overshoots the 5.0 s run deadline before attempt 2

        def worker_fetch(
            url: str,
            *,
            clock: Callable[[], float] = time.monotonic,
            deadline: float | None = None,
            before_attempt: Callable[[float], object] | None = None,
            **kwargs: Any,
        ) -> dict[str, object]:
            result: list[dict[str, object]] = []
            err: list[BaseException] = []

            def worker() -> None:
                try:
                    result.append(
                        fetch_json(
                            url,
                            transport=transport,
                            sleep=slow_sleep,
                            jitter=lambda: 0.0,
                            clock=clock,
                            deadline=deadline,
                            before_attempt=before_attempt,
                            **kwargs,
                        )
                    )
                except BaseException as exc:  # noqa: BLE001
                    err.append(exc)

            thread = threading.Thread(target=worker)
            thread.start()
            thread.join()
            if err:
                raise err[0]
            return result[0]

        return worker_fetch

    # Direct _Budget verification: attempt 1 charges 1 slot, attempt 2 hits expiry.
    answers = iter([reply({}, status=503), th_ok()])
    transport = FakeTransport({INSIGHTS: lambda req: next(answers)})
    budget = _Budget(5, 5.0, clock)
    wrapped = budget.wrap(make_retry_worker_fetch(transport))
    with pytest.raises(_BudgetSpent):
        wrapped(INSIGHTS)
    assert budget.spent is True
    assert budget.left == 4
    assert len(transport.calls) == 1

    # End-to-end collect verification: reported as budget_exhausted.
    now[0] = 0.0
    answers2 = iter([reply({}, status=503), th_ok()])
    transport2 = FakeTransport({INSIGHTS: lambda req: next(answers2)})
    figures, failures = collect(
        [TH],
        frozenset({"threads"}),
        TH_ENV,
        make_retry_worker_fetch(transport2),
        NOW,
        max_requests=5,
        deadline_seconds=5.0,
        clock=clock,
    )
    assert figures == []
    assert [(f.platform, f.word) for f in failures] == [("threads", "budget_exhausted")]
    assert len(transport2.calls) == 1


def test_nested_budget_outer_expiry_does_not_charge_inner_budget_slot() -> None:
    """When an outer _Budget expires while an inner _Budget is still alive,
    outer.on_expired raises _BudgetSpent and inner.on_expired still runs so
    the inner _Budget does not lose a request slot."""
    from reach_around.counts.insights import _Budget, _BudgetSpent

    now = [0.0]

    def clock() -> float:
        return now[0]

    transport = FakeTransport({INSIGHTS: th_ok()})
    outer = _Budget(3, 10.0, clock)
    inner = _Budget(3, 20.0, clock)

    def delayed_fetch(url: str, **kwargs: Any) -> dict[str, object]:
        now[0] = 12.0  # past outer deadline (10.0), before inner deadline (20.0)
        return fetch_json(
            url,
            transport=transport,
            sleep=lambda s: None,
            **kwargs,
        )

    nested = outer.wrap(inner.wrap(delayed_fetch))
    with pytest.raises(_BudgetSpent):
        nested(INSIGHTS)
    assert outer.spent is True
    assert outer.left == 3
    assert inner.spent is False
    assert inner.left == 3
    assert transport.calls == []
