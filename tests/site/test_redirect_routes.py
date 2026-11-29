# SPDX-License-Identifier: Apache-2.0
"""Engine-route reservation, bounded work and schema parity for redirect sources."""

from __future__ import annotations

import json
import re
import tomllib
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from reach_around.config import SiteConfig
from reach_around.config.redirects import SocialsRedirect
from reach_around.site import build as build_module
from reach_around.site.build import build_site
from reach_around.site.engine_routes import engine_route_problem
from reach_around.site.redirects import render_redirects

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


# Captured by running origin/main's render_redirects (not this branch's), so a
# change to the output of configs that use only the old options fails here.
_OLD_HEADER = (
    "# Generated by Reach Around from the redirects config.\n"
    "# The old /socials page goes to the link page.\n"
)
GOLDEN_SOCIALS_ONLY = _OLD_HEADER + "/socials /links/ 302\n/socials/ /links/ 302\n"
GOLDEN_TABS_ONLY = (
    _OLD_HEADER + "/a-b / 301\n/a-b/ / 301\n/old /s/ 301\n/old/ /s/ 301\n"
)
GOLDEN_SOCIALS_AND_TABS = (
    _OLD_HEADER
    + "/socials /links/ 302\n/socials/ /links/ 302\n/old /s/ 301\n/old/ /s/ 301\n"
)


def test_old_option_output_is_byte_identical_to_origin_main() -> None:
    socials = SocialsRedirect(target="/links/", status=302)
    assert render_redirects(socials) == GOLDEN_SOCIALS_ONLY
    assert render_redirects(None, {"old": "/s/", "a-b": "/"}) == GOLDEN_TABS_ONLY
    assert render_redirects(socials, {"old": "/s/"}) == GOLDEN_SOCIALS_AND_TABS


def test_new_options_use_the_new_header_and_keep_the_old_rules() -> None:
    # Negative case: the old header is not forced onto configs that use paths or
    # the kit alias.
    text = render_redirects(None, None, {"/old/a": "/s/"})
    assert "# Sources map to current pages on this site.\n" in text
    assert "The old /socials page" not in text
    assert "The old /socials page" not in render_redirects(None, None, None, "/mk")


# --- the deliberately broad second pass over every Worker source ----------------
# Every string literal that looks like a route must be reserved by the engine
# guard or sit on this short list. A new route form the first pass cannot parse
# therefore still fails here, loudly.
ROUTE_LITERAL_ALLOW = {
    "/": "the site root, used as a redirect base and default, not a Worker route",
    "//": "negative probe: protocol-relative path in a test",
    "//6": "negative probe: protocol-relative path in a test",
    "//evil.example.net": "negative probe: off-site redirect attempt in a test",
    "//k/view": "negative probe: doubled leading slash on a kit route",
    "/K/view": "negative probe: wrong-case kit route (the Worker is case-sensitive)",
    "/k/VIEW": "negative probe: wrong-case kit route (the Worker is case-sensitive)",
    "/anything": "test path the Worker must treat as not found",
    "/anything-else": "test path the Worker must treat as not found",
    "/elsewhere": "test redirect target outside the Worker",
    "/oauth": "test path of a third-party callback, not a Worker route",
    "/view.ts": "test file name inside a stack trace assertion",
}
_ROUTE_LITERAL = re.compile(r"""(["'`])(/[^"'`\n]*)\1""")
_ASSIGNED = re.compile(
    r"(?:const|let|var)\s+(\w*(?:ROUTE|PAGE|PREFIX))\b[^=\n]*=\s*([^\n;]*)"
)
_PLAIN_VALUE = re.compile(r"""(["'`])[^"'`$\n]*\1\s*|/.*/[a-z]*\s*""")
_TOML_ROUTE_KEYS = ("route", "routes")


def stray_route_literals(
    text: str, allow: dict[str, str] = ROUTE_LITERAL_ALLOW
) -> list[str]:
    """Route-like string literals that are neither reserved nor allow-listed.

    A literal with a ``${...}`` hole is judged by the text before the hole.
    """
    stray: list[str] = []
    for _quote, literal in _ROUTE_LITERAL.findall(text):
        static = literal.split("${", 1)[0]
        if static in allow or literal in allow:
            continue
        if not re.fullmatch(r"/[A-Za-z0-9/_.~-]*", static):
            if "${" not in literal:
                continue  # not a path (a sentence, a pattern): not route-like
        probe = static.rstrip("/") or static
        if engine_route_problem(probe) is None:
            stray.append(literal)
    return stray


def nonliteral_route_assignments(text: str) -> list[str]:
    """Names ending ROUTE, PAGE or PREFIX that are not set to one plain literal."""
    return [
        f"{name} = {value.strip()}"
        for name, value in _ASSIGNED.findall(text)
        if not _PLAIN_VALUE.fullmatch(value.strip())
    ]


def toml_worker_routes(text: str) -> tuple[set[str], list[str]]:
    """Route paths declared in a wrangler config: (reserved prefixes, unclassified)."""
    found: set[str] = set()
    flagged: list[str] = []

    def patterns(node: Any) -> list[str]:
        if isinstance(node, str):
            return [node]
        if isinstance(node, dict):
            return patterns(node.get("pattern", ""))
        if isinstance(node, list):
            return [p for item in node for p in patterns(item)]
        return []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key in _TOML_ROUTE_KEYS:
                    for pattern in patterns(value):
                        path = "/" + re.sub(r"^\w+://", "", pattern).partition("/")[2]
                        path = path.rstrip("*").rstrip("/") or "/"
                        if engine_route_problem(path) is None or "*" in path:
                            flagged.append(pattern)
                        else:
                            found.add(path)
                else:
                    walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(tomllib.loads(text))
    return found, flagged


def _worker_sources() -> list[Path]:
    root = ROOT / "worker"
    return [
        p
        for suffix in ("*.ts", "*.js")
        for p in root.rglob(suffix)
        if "node_modules" not in p.parts and ".wrangler" not in p.parts
    ]


def test_every_worker_source_literal_that_looks_like_a_route_is_reserved() -> None:
    sources = _worker_sources()
    assert len(sources) > 20
    stray: list[str] = []
    assignments: list[str] = []
    for path in sources:
        text = path.read_text("utf-8")
        stray += [f"{path.name}: {s}" for s in stray_route_literals(text)]
        assignments += [f"{path.name}: {a}" for a in nonliteral_route_assignments(text)]
    assert stray == []
    assert assignments == []


def test_wrangler_routes_are_reserved_or_flagged() -> None:
    config = ROOT / "worker" / "wrangler.toml"
    found, flagged = toml_worker_routes(config.read_text("utf-8"))
    assert flagged == []
    assert all(engine_route_problem(route) is not None for route in found)


def test_the_broad_pass_flags_every_form_the_first_pass_missed() -> None:
    # Negative cases from the round 3 review: each is flagged, none passes silently.
    assert nonliteral_route_assignments('const HEALTH_ROUTE = BASE + "/health";\n')
    assert stray_route_literals('if (url.pathname === "/health") return h();\n') == [
        "/health"
    ]
    assert stray_route_literals('router.get("/health", handle);\n') == ["/health"]
    assert stray_route_literals("x = `/health/${id}`;\n") == ["/health/${id}"]
    # Positive cases: reserved and allow-listed literals pass; a plain literal or
    # regex assignment is not flagged as nonliteral.
    assert stray_route_literals('if (p === "/e/t") x(); y("/");\n') == []
    assert (
        nonliteral_route_assignments('const A_ROUTE = "/e/t";\nconst ROUTE = /^x$/;\n')
        == []
    )


def test_toml_routes_are_parsed_and_flagged() -> None:
    found, flagged = toml_worker_routes(
        'routes = ["example.com/e/*", "example.com/*"]\n'
    )
    assert found == {"/e"} and flagged == ["example.com/*"]
    found, flagged = toml_worker_routes(
        '[[routes]]\npattern = "example.com/health"\n'
        '[env.x]\nroute = "example.com/k/*"\n'
    )
    assert found == {"/k"} and flagged == ["example.com/health"]
