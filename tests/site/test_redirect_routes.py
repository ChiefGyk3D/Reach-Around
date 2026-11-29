# SPDX-License-Identifier: Apache-2.0
"""Engine-route reservation, bounded work and schema parity for redirect sources."""

from __future__ import annotations

import json
import re
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from reach_around.config import SiteConfig
from reach_around.site import build as build_module
from reach_around.site.build import build_site
from reach_around.site.engine_routes import engine_route_problem

TODAY = date(2027, 3, 10)
ROOT = Path(__file__).resolve().parents[2]


def cfg(redirects: object) -> SiteConfig:
    data: dict[str, Any] = {
        "version": 1,
        "creator": {"name": "Example Creator"},
        "tabs": [
            {
                "id": "home",
                "title": "Home",
                "blocks": [{"id": "a", "title": "A", "url": "https://example.com/"}],
            },
            {
                "id": "s",
                "title": "S",
                "blocks": [{"id": "b", "title": "B", "url": "https://example.org/"}],
            },
        ],
        "redirects": redirects,
    }
    return SiteConfig.model_validate(data)


# Every route the engine, the Worker or the host serves, as a source that would
# hide it, with the route a refusal names.
ENGINE_SOURCES = [
    ("/e", "/e/"),
    ("/e/v/home", "/e/"),
    ("/e/t", "/e/"),
    ("/e/live", "/e/"),
    ("/e/c/some-link", "/e/"),
    ("/e-frame", "/e-frame/"),
    ("/e-frame/embed", "/e-frame/"),
    ("/k", "/k/"),
    ("/k/item", "/k/"),
    ("/k/gate", "/k/"),
    ("/k/view", "/k/"),
    ("/k/inquiry", "/k/"),
    ("/k/inquiry/sent", "/k/"),
    ("/k/inquiry/error", "/k/"),
    ("/kit", "/kit/"),
    ("/kit/old", "/kit/"),
    ("/kit/retry", "/kit/"),
    ("/_redirects", "/_redirects"),
    ("/_headers", "/_headers"),
    ("/_routes.json", "/_routes.json"),
]


@pytest.mark.parametrize(("source", "route"), ENGINE_SOURCES)
@pytest.mark.parametrize("key", ["paths", "kit_alias"])
def test_sources_cannot_hide_engine_routes(
    source: str, route: str, key: str, tmp_path: Path
) -> None:
    redirects = {"paths": {source: "home"}} if key == "paths" else {"kit_alias": source}
    with pytest.raises(ValueError, match=rf"redirects\.{key} source would hide") as err:
        build_site(cfg(redirects), tmp_path / "out", today=TODAY)
    assert str(err.value).endswith(f"the engine path {route}")


@pytest.mark.parametrize("source", ["/404", "/404.html"])
def test_the_error_page_cannot_be_hidden(source: str, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match=r"would hide generated page 404\.html"):
        build_site(cfg({"paths": {source: "home"}}), tmp_path / "out", today=TODAY)


@pytest.mark.parametrize("slug", ["e", "e-frame", "k", "kit"])
def test_old_tab_slugs_cannot_hide_engine_routes(slug: str, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match=r"redirects\.tabs source would hide"):
        build_site(cfg({"tabs": {slug: "s"}}), tmp_path / "out", today=TODAY)


@pytest.mark.parametrize(
    "source",
    ["/kitchen", "/events", "/e-frames", "/ke", "/kit-old", "/key/x", "/404x", "/old"],
)
def test_engine_guard_matches_whole_segments_only(source: str) -> None:
    # Negative case: a near miss is not an engine route, so the guard is not a
    # blanket refusal.
    assert engine_route_problem(source) is None


_ROUTE_SUFFIXES = ("_ROUTE", "_PAGE", "_PREFIX")
_STRING_ROUTE = re.compile(r"""(?:const|let|var)\s+(\w+)\s*=\s*(["'`])(/[^"'`\n]*)\2""")
_REGEX_ROUTE = re.compile(
    r"(?:const|let|var)\s+(\w+)\s*=\s*/\^?(\\/(?:\\/|\[(?:\\.|[^\]\n])*\]|[^/\n])*)/[a-z]*;"
)


def collect_worker_routes(text: str) -> tuple[set[str], list[str]]:
    """Return (route prefixes, route-like declarations left unclassified).

    Any quote style counts. A string constant must carry a route suffix; a route
    regex contributes its literal prefix. Anything else route-like is reported.
    """
    found: set[str] = set()
    unclassified: list[str] = []
    for name, _quote, route in _STRING_ROUTE.findall(text):
        if name.endswith(_ROUTE_SUFFIXES):
            found.add(route)
        else:
            unclassified.append(f"{name} = {route!r}")
    for name, body in _REGEX_ROUTE.findall(text):
        prefix = re.split(r"[(\\.*+?{|$\[]", body.replace("\\/", "/"), maxsplit=1)[0]
        if len(prefix) > 1 and prefix.startswith("/"):
            found.add(prefix)
        else:
            unclassified.append(f"{name} = regex {body!r}")
    return found, unclassified


def test_every_worker_route_constant_is_reserved() -> None:
    # Derived from the Worker source, so a route added there and not reserved
    # fails here. Collect loosely, assert strictly (including that it found some
    # and that nothing route-like was left unclassified).
    found: set[str] = set()
    unclassified: list[str] = []
    for ts in (ROOT / "worker" / "src").rglob("*.ts"):
        f, u = collect_worker_routes(ts.read_text("utf-8"))
        found |= f
        unclassified += u
    assert unclassified == []
    assert {"/e/t", "/e/live", "/e/v/", "/e/c/", "/k/gate", "/kit/retry/"} <= found
    for route in found:
        assert engine_route_problem(route.rstrip("/")) is not None, route


def test_the_route_collector_collects_or_flags_every_declaration_form() -> None:
    # Negative case: the three forms the first version silently ignored.
    found, bad = collect_worker_routes('export const HEALTH_PATH = "/health";\n')
    assert found == set() and bad == ["HEALTH_PATH = '/health'"]
    found, bad = collect_worker_routes("export const HEALTH_ROUTE = '/health';\n")
    assert found == {"/health"} and bad == []
    found, bad = collect_worker_routes("const ROUTE = /^\\/health$/;\n")
    assert found == {"/health"} and bad == []
    # A regex with no literal prefix cannot be classified, so it is reported.
    found, bad = collect_worker_routes("const ROUTE = /^\\/(a|b)$/;\n")
    assert found == set() and len(bad) == 1


def _counting_guard(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    def counted(source: str) -> str | None:
        calls.append(source)
        return None

    monkeypatch.setattr(build_module, "engine_route_problem", counted)
    return calls


def test_max_sized_invalid_config_is_refused_before_any_shadow_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _counting_guard(monkeypatch)
    config = cfg(
        {
            "tabs": {f"old-{i}": "s" for i in range(1000)},
            "paths": {f"/old/p{i}": "s" for i in range(1000)},
        }
    )
    with pytest.raises(ValueError, match=r"4,000.*2,000"):
        build_site(config, tmp_path / "out", today=TODAY)
    assert calls == []


def test_the_counting_guard_sees_calls_for_a_valid_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Negative case for the test above: an empty list there means "refused first".
    calls = _counting_guard(monkeypatch)
    build_site(cfg({"paths": {"/old/a": "s"}}), tmp_path / "out", today=TODAY)
    assert calls == ["/old/a"]


def test_path_sources_count_toward_the_static_rule_limit(tmp_path: Path) -> None:
    paths = {f"/old/p{i}": "s" for i in range(999)}
    ok = cfg({"paths": paths, "tabs": {"old": "s"}})
    build_site(ok, tmp_path / "allowed", today=TODAY)
    assert (tmp_path / "allowed" / "_redirects").is_file()
    over = cfg({"paths": {**paths, "/old/p999": "s"}, "tabs": {"old": "s"}})
    with pytest.raises(ValueError, match=r"2,002.*2,000"):
        build_site(over, tmp_path / "refused", today=TODAY)


def test_kit_alias_counts_toward_the_static_rule_limit(tmp_path: Path) -> None:
    paths = {f"/old/p{i}": "s" for i in range(1000)}
    build_site(cfg({"paths": paths}), tmp_path / "allowed", today=TODAY)
    assert (tmp_path / "allowed" / "_redirects").is_file()
    over = cfg({"paths": paths, "kit_alias": "/mediakit"})
    with pytest.raises(ValueError, match=r"2,002.*2,000"):
        build_site(over, tmp_path / "refused", today=TODAY)


SCHEMA = json.loads((ROOT / "docs" / "site.schema.json").read_text("utf-8"))
REDIRECTS = SCHEMA["$defs"]["Redirects"]["properties"]
GOOD = ["/a", "/old/name", "/a.b/c_d~e-f", "/a..b", "/.well", "/x/.y", "/" + "a" * 199]
BAD = [
    "a",
    "//a",
    "/a/",
    "/a//b",
    "/a/./b",
    "/a/../b",
    "/..",
    "/.",
    "/a/..",
    "/a b",
    "/a?b",
    "/a#b",
    "/a%2eb",
    "/a\nb",
    "/a\n",
    "/a\r",
    "/a ",
    "/a ",
    "/a\\b",
    "/é",
    "/" + "a" * 200,
    "",
    "/",
]


def schema_accepts_key(schema: dict[str, Any], key: str) -> bool:
    """The slice of JSON Schema the paths mapping uses: names, patterns, extras."""
    names = schema.get("propertyNames")
    if names is not None and (
        re.search(names["pattern"], key) is None
        or len(key) > names["maxLength"]
        or re.search(names["not"]["pattern"], key) is not None
    ):
        return False
    matched = any(re.search(p, key) for p in schema.get("patternProperties", {}))
    return matched or schema.get("additionalProperties") is not False


@pytest.mark.parametrize("key", GOOD + BAD)
def test_schema_and_runtime_agree_on_path_source_keys(key: str) -> None:
    try:
        cfg({"paths": {key: "s"}})
        in_runtime = True
    except ValidationError:
        in_runtime = False
    assert in_runtime is (key in GOOD)
    assert schema_accepts_key(REDIRECTS["paths"], key) is (key in GOOD)


@pytest.mark.parametrize("key", GOOD + BAD)
def test_schema_and_runtime_agree_on_kit_alias(key: str) -> None:
    alias = REDIRECTS["kit_alias"]
    option = alias["anyOf"][0]
    in_schema = (
        re.search(option["pattern"], key) is not None
        and len(key) <= option["maxLength"]
        and re.search(alias["not"]["pattern"], key) is None
    )
    try:
        cfg({"kit_alias": key})
        in_runtime = True
    except ValidationError:
        in_runtime = False
    assert in_schema is in_runtime is (key in GOOD)


def test_parity_check_bites_on_a_loose_schema() -> None:
    loose = {
        k: v
        for k, v in REDIRECTS["paths"].items()
        if k not in ("additionalProperties", "propertyNames")
    }
    assert schema_accepts_key(loose, "/bad path")
    assert not schema_accepts_key(REDIRECTS["paths"], "/bad path")
