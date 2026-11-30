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
from reach_around.site import engine_routes
from reach_around.site.build import build_site
from reach_around.site.engine_routes import engine_route_problem
from reach_around.site.redirects import render_redirects

TODAY = date(2027, 3, 10)
ROOT = Path(__file__).resolve().parents[2]


def cfg(redirects: object, analytics: object = None) -> SiteConfig:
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
    if analytics is not None:
        data["analytics"] = analytics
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


# --- the Worker route manifest (issue #996) --------------------------------------
# worker/route-manifest.json is the checked-in copy of the Worker's route list
# (worker/src/routes.ts). It is packaged data the build guard loads, and
# worker/test/route_manifest.test.ts keeps it in step with the typed list.
# Collection stays loose: a missing or malformed file yields no parameters, and the
# presence test below then fails strictly.
MANIFEST_PATH = ROOT / "src" / "reach_around" / "site" / "data" / "route-manifest.json"


def _manifest_doc() -> Any:
    try:
        return json.loads(MANIFEST_PATH.read_text("utf-8"))
    except (OSError, ValueError):
        return None


def _manifest_routes() -> list[tuple[str, str]]:
    doc = _manifest_doc()
    routes = doc.get("routes") if isinstance(doc, dict) else None
    if not isinstance(routes, list):
        return []
    return [
        (r["path"], r["kind"])
        for r in routes
        if isinstance(r, dict)
        and isinstance(r.get("path"), str)
        and isinstance(r.get("kind"), str)
    ]


def missing_from_guard(paths: list[str]) -> list[str]:
    """The paths the engine guard does not reserve; empty when all are reserved."""
    return [p for p in paths if engine_route_problem(p) is None]


def test_the_worker_route_manifest_is_present_and_complete() -> None:
    doc = _manifest_doc()
    assert isinstance(doc, dict) and doc.get("version") == 1
    routes = _manifest_routes()
    assert len(routes) == len(doc["routes"]) >= 11
    paths = {path for path, _kind in routes}
    assert {"/e/t", "/e/live", "/e/v/", "/e/c/", "/k/gate", "/k/view"} <= paths
    assert {"/k/inquiry", "/kit/retry/", "/kit/"} <= paths
    assert {kind for _path, kind in routes} <= {"exact", "prefix", "page"}


def test_the_manifest_file_is_the_canonical_json_the_worker_writes() -> None:
    # The Worker drift test compares parsed JSON. This pins the bytes too, so a hand
    # edit that reorders or reformats the file fails here as well.
    text = MANIFEST_PATH.read_text("utf-8")
    doc = _manifest_doc()
    assert text == json.dumps(doc, indent=2) + "\n"
    # Negative case: the same routes with reordered keys are a different file.
    reordered = {
        "version": 1,
        "routes": [
            {"owner": r["owner"], "kind": r["kind"], "path": r["path"]}
            for r in doc["routes"]
        ],
    }
    assert json.dumps(reordered, indent=2) + "\n" != text


@pytest.mark.parametrize(("path", "kind"), _manifest_routes())
def test_every_manifest_route_is_reserved_by_the_engine_guard(
    path: str, kind: str
) -> None:
    assert missing_from_guard([path]) == []


@pytest.mark.parametrize("key", ["paths", "kit_alias"])
@pytest.mark.parametrize(("path", "kind"), _manifest_routes())
def test_a_redirect_source_cannot_hide_a_manifest_route(
    path: str, kind: str, key: str, tmp_path: Path
) -> None:
    # A prefix is hidden by any path under it; an exact route by itself.
    source = path if kind == "exact" else f"{path}x"
    redirects = {"paths": {source: "home"}} if key == "paths" else {"kit_alias": source}
    with pytest.raises(ValueError, match=rf"redirects\.{key} source would hide"):
        build_site(cfg(redirects), tmp_path / "out", today=TODAY)


@pytest.mark.parametrize("alias", ["/mediakit", "/mediakit-old", "/press/kit"])
def test_a_media_kit_alias_outside_the_manifest_is_accepted(
    alias: str, tmp_path: Path
) -> None:
    # Negative case: the manifest is not a blanket refusal of kit-shaped aliases.
    build_site(cfg({"kit_alias": alias}), tmp_path / "out", today=TODAY)
    assert (tmp_path / "out" / "_redirects").is_file()


@pytest.mark.parametrize("source", ["/status", "/status/x"])
def test_a_manifest_route_outside_the_old_reservations_is_refused(
    source: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The build guard reads the packaged manifest, so a route the old hard-coded
    # reservations never named is refused as a redirect source.
    monkeypatch.setattr(
        engine_routes,
        "worker_routes",
        lambda: (
            (("/status", "prefix"),)
            if source.startswith("/status/")
            else (("/status", "exact"),)
        ),
    )
    with pytest.raises(ValueError, match=r"redirects\.paths source would hide"):
        build_site(cfg({"paths": {source: "home"}}), tmp_path / "out", today=TODAY)


def test_the_same_source_is_accepted_when_the_manifest_does_not_name_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Negative case: without the manifest entry the source is an ordinary redirect.
    monkeypatch.setattr(engine_routes, "worker_routes", lambda: ())
    build_site(cfg({"paths": {"/status": "home"}}), tmp_path / "out", today=TODAY)
    assert (tmp_path / "out" / "_redirects").is_file()


def test_an_unreadable_manifest_fails_the_build_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fail closed: a manifest that cannot be read stops the build, it does not
    # quietly reserve nothing.
    def broken() -> tuple[tuple[str, str], ...]:
        raise OSError("manifest missing")

    monkeypatch.setattr(engine_routes, "worker_routes", broken)
    with pytest.raises(OSError, match="manifest missing"):
        build_site(cfg({"paths": {"/old/a": "home"}}), tmp_path / "out", today=TODAY)


@pytest.mark.parametrize(
    "text",
    [
        "not json",
        '{"version": 2, "routes": [{"path": "/x", "kind": "exact", "owner": "o"}]}',
        '{"version": 1, "routes": []}',
        '{"version": 1, "routes": [{"path": "x", "kind": "exact", "owner": "o"}]}',
        '{"version": 1, "routes": [{"path": "/x", "kind": "glob", "owner": "o"}]}',
        '{"version": 1, "routes": [{"path": "/x", "kind": "prefix", "owner": "o"}]}',
        '{"version": 1, "routes": ["/x"]}',
    ],
)
def test_a_malformed_manifest_is_refused(text: str) -> None:
    # Negative cases: each shape the loader must not accept.
    with pytest.raises(ValueError):
        engine_routes.parse_worker_routes(text)


def test_the_packaged_manifest_parses_with_the_loader() -> None:
    assert ("/e/t", "exact") in engine_routes.parse_worker_routes(
        MANIFEST_PATH.read_text("utf-8")
    )


def test_the_manifest_reservation_check_bites_on_an_unreserved_path() -> None:
    # Negative case: a manifest route the guard missed would be reported.
    assert missing_from_guard(["/e/t", "/health", "/k/gate"]) == ["/health"]


_ROUTE_SUFFIXES = ("_ROUTE", "_PAGE", "_PREFIX")
# An optional TypeScript annotation (``: string``) may sit between the name and "=".
_STRING_ROUTE = re.compile(
    r"""(?:const|let|var)\s+(\w+)(?:\s*:[^=\n]+)?\s*=\s*(["'`])(/[^"'`\n]*)\2"""
)
_REGEX_ROUTE = re.compile(
    r"(?:const|let|var)\s+(\w+)(?:\s*:[^=\n]+)?\s*=\s*/\^?"
    r"(\\/(?:\\/|\[(?:\\.|[^\]\n])*\]|[^/\n])*)/[a-z]*;"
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
    # A TypeScript annotation was silently skipped before; now it is collected too.
    found, bad = collect_worker_routes('export const LIVE_ROUTE: string = "/e/live";\n')
    assert found == {"/e/live"} and bad == []
    found, bad = collect_worker_routes("const ROUTE: RegExp = /^\\/e\\/q$/;\n")
    assert found == {"/e/q"} and bad == []
    found, bad = collect_worker_routes('const HEALTH_PATH: string = "/health";\n')
    assert found == set() and bad == ["HEALTH_PATH = '/health'"]


def _counting_guard(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    def counted(source: str, extra: object = ()) -> str | None:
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
# Allowances are keyed by repository-relative file and literal, so a production
# file can never inherit a test allowance. Only the site root "/" is allowed in
# production files (a redirect base or default, not a Worker route).
_TEST_ONLY = "worker/test/"
ROUTE_LITERAL_ALLOW: dict[tuple[str, str], str] = {
    ("worker/src/sites.ts", "/"): "the site root as a default base, not a route",
    ("worker/src/kit/token.ts", "/"): "the site root as a default base, not a route",
    ("worker/src/kit/turnstile.ts", "/"): "the site root as a default base",
    ("worker/test/abuse/ab4-token.test.ts", "/"): "test of the site root base",
    ("worker/test/kit/gate.test.ts", "/"): "test of the site root base",
    ("worker/test/kit/token.test.ts", "/"): "test of the site root base",
    ("worker/test/live/live.test.ts", "/"): "test of the site root base",
    ("worker/test/alerts/hardening.test.ts", "//"): "negative probe: bare //",
    ("worker/test/alerts/hardening.test.ts", "//evil.example.net"): (
        "negative probe: off-site redirect attempt"
    ),
    ("worker/test/views/rollup.test.ts", "//6"): "negative probe: // path",
    ("worker/test/abuse/ab3-gate-bypass.test.ts", "//k/view"): (
        "negative probe: doubled leading slash on a kit route"
    ),
    ("worker/test/abuse/ab3-gate-bypass.test.ts", "/K/view"): (
        "negative probe: wrong-case kit route (the Worker is case-sensitive)"
    ),
    ("worker/test/abuse/ab3-gate-bypass.test.ts", "/k/VIEW"): (
        "negative probe: wrong-case kit route (the Worker is case-sensitive)"
    ),
    ("worker/test/click.test.ts", "/anything"): "path the Worker must not find",
    ("worker/test/click.test.ts", "/anything-else"): "path the Worker must not find",
    ("worker/test/click.test.ts", "/elsewhere"): "redirect target outside the Worker",
    ("worker/test/live/live.test.ts", "/oauth"): "third-party callback in a test",
    ("worker/test/views/privacy.test.ts", "/view.ts"): "file name in a stack trace",
}
_ROUTE_LITERAL = re.compile(r"""(["'`])(/[^"'`\n]*)\1""")
_ASSIGNED = re.compile(
    r"(?:const|let|var)\s+(\w*(?:ROUTE|PAGE|PREFIX|PATH))\b[^=\n]*=\s*([^\n;]*)"
)
# One plain string literal, or one regex literal: nothing concatenated or computed.
_PLAIN_VALUE = re.compile(
    r"""(["'`])[^"'`$\n]*\1\s*"""
    r"|/(?:\\.|\[(?:\\.|[^\]\n])*\]|[^/\n\\\[])+/[a-z]*\s*"
)
_TOML_ROUTE_KEYS = ("route", "routes")
# What wrangler's bundler accepts as module source.
WORKER_SUFFIXES = ("ts", "tsx", "js", "jsx", "mjs", "cjs", "mts", "cts")


def stray_route_literals(
    text: str,
    rel: str = "",
    allow: dict[tuple[str, str], str] = ROUTE_LITERAL_ALLOW,
) -> list[str]:
    """Route-like string literals that are neither reserved nor allow-listed.

    ``rel`` is the repository-relative file name the allowance is keyed on. A
    literal with a ``${...}`` hole is judged by the text before the hole.
    """
    stray: list[str] = []
    for _quote, literal in _ROUTE_LITERAL.findall(text):
        static = literal.split("${", 1)[0]
        if (rel, literal) in allow or (rel, static) in allow:
            continue
        if not re.fullmatch(r"/[A-Za-z0-9/_.~-]*", static):
            if "${" not in literal:
                continue  # not a path (a sentence, a pattern): not route-like
        probe = static.rstrip("/") or static
        if engine_route_problem(probe) is None:
            stray.append(literal)
    return stray


def nonliteral_route_assignments(text: str) -> list[str]:
    """Route-named assignments that are not one plain literal or regex."""
    return [
        f"{name} = {value.strip()}"
        for name, value in _ASSIGNED.findall(text)
        if not _PLAIN_VALUE.fullmatch(value.strip())
    ]


def toml_worker_routes(text: str) -> tuple[set[str], list[str]]:
    """Route paths declared in a wrangler config: (reserved prefixes, unclassified).

    Every value that is not a pattern string, a table with a string ``pattern`` or
    a list of those is reported, never skipped.
    """
    found: set[str] = set()
    flagged: list[str] = []

    def patterns(node: Any) -> list[str]:
        if isinstance(node, str) and node:
            return [node]
        if isinstance(node, dict) and isinstance(node.get("pattern"), str):
            return patterns(node["pattern"])
        if isinstance(node, list) and node:
            return [p for item in node for p in patterns(item)]
        flagged.append(f"unsupported route entry: {node!r}")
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


def _worker_sources(root: Path | None = None) -> list[Path]:
    root = root or ROOT / "worker"
    return [
        p
        for suffix in WORKER_SUFFIXES
        for p in root.rglob(f"*.{suffix}")
        if "node_modules" not in p.parts and ".wrangler" not in p.parts
    ]


def scan_worker_tree(root: Path) -> tuple[list[str], list[str]]:
    """Return (stray route literals, nonliteral route assignments) under ``root``."""
    stray: list[str] = []
    assignments: list[str] = []
    for path in _worker_sources(root):
        rel = path.relative_to(root.parent).as_posix()
        text = path.read_text("utf-8")
        stray += [f"{rel}: {s}" for s in stray_route_literals(text, rel)]
        assignments += [f"{rel}: {a}" for a in nonliteral_route_assignments(text)]
    return stray, assignments


def test_every_worker_source_literal_that_looks_like_a_route_is_reserved() -> None:
    root = ROOT / "worker"
    assert len(_worker_sources(root)) > 20
    stray, assignments = scan_worker_tree(root)
    assert stray == []
    assert assignments == []


def test_the_wrangler_entry_point_is_a_scanned_kind_of_file() -> None:
    config = tomllib.loads((ROOT / "worker" / "wrangler.toml").read_text("utf-8"))
    main = ROOT / "worker" / config["main"]
    assert main.is_file()
    assert main.suffix.lstrip(".") in WORKER_SUFFIXES
    assert main in _worker_sources()


def test_only_the_site_root_is_allowed_in_production_files() -> None:
    for (rel, literal), reason in ROUTE_LITERAL_ALLOW.items():
        assert reason
        assert (ROOT / rel).is_file(), rel
        if not rel.startswith(_TEST_ONLY):
            assert literal == "/", (rel, literal)


@pytest.mark.parametrize(
    "suffix", ["ts", "tsx", "js", "jsx", "mjs", "cjs", "mts", "cts"]
)
def test_a_route_in_any_worker_module_extension_is_flagged(
    suffix: str, tmp_path: Path
) -> None:
    src = tmp_path / "worker" / "src"
    src.mkdir(parents=True)
    (src / f"health.{suffix}").write_text('router.get("/health", handle);\n')
    stray, _ = scan_worker_tree(tmp_path / "worker")
    assert stray == [f"worker/src/health.{suffix}: /health"]


def test_a_test_allowance_does_not_cover_a_production_file(tmp_path: Path) -> None:
    prod = 'router.get("/oauth", handle);\n'
    assert stray_route_literals(prod, "worker/src/auth.ts") == ["/oauth"]
    assert stray_route_literals(prod, "worker/test/live/live.test.ts") == []
    src = tmp_path / "worker" / "src"
    src.mkdir(parents=True)
    (src / "live.ts").write_text(prod)
    assert scan_worker_tree(tmp_path / "worker")[0] == ["worker/src/live.ts: /oauth"]


def test_wrangler_routes_are_reserved_or_flagged() -> None:
    config = ROOT / "worker" / "wrangler.toml"
    found, flagged = toml_worker_routes(config.read_text("utf-8"))
    assert flagged == []
    assert all(engine_route_problem(route) is not None for route in found)


def test_the_broad_pass_flags_every_form_the_first_pass_missed() -> None:
    # Negative cases from the round 3 and 4 reviews: each is flagged.
    assert nonliteral_route_assignments('const HEALTH_ROUTE = BASE + "/health";\n')
    assert nonliteral_route_assignments('const HEALTH_PATH = "/" + "health";\n')
    assert nonliteral_route_assignments("const A_PAGE = `/a/${x}`;\n")
    assert stray_route_literals('if (url.pathname === "/health") return h();\n') == [
        "/health"
    ]
    assert stray_route_literals('router.get("/health", handle);\n') == ["/health"]
    assert stray_route_literals("x = `/health/${id}`;\n") == ["/health/${id}"]
    # Positive cases: reserved literals pass; one plain literal or regex is fine.
    assert (
        stray_route_literals('if (p === "/e/t") x(); y("/");\n', "worker/src/sites.ts")
        == []
    )
    assert (
        nonliteral_route_assignments(
            'const A_ROUTE = "/e/t";\nconst ROUTE = /^x$/;\nconst B_PATH = "x";\n'
        )
        == []
    )
    # A regex plus a concatenation is not one regex.
    assert nonliteral_route_assignments("const A_ROUTE = /^a/ + /b$/;\n")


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


@pytest.mark.parametrize(
    "toml",
    [
        'routes = [{ pattern = 123, zone_name = "example.com" }]\n',
        "routes = [{ pattern = true }]\n",
        'routes = [{ zone_name = "example.com" }]\n',
        "routes = 7\n",
        "route = false\n",
        "routes = []\n",
        'routes = ["example.com/e/*", 5]\n',
        '[[routes]]\nzone_name = "example.com"\n',
    ],
)
def test_toml_routes_with_an_unsupported_shape_are_flagged(toml: str) -> None:
    _, flagged = toml_worker_routes(toml)
    assert flagged, toml
    assert all(isinstance(f, str) for f in flagged)


def test_a_mixed_toml_list_keeps_the_valid_route_and_flags_the_rest() -> None:
    found, flagged = toml_worker_routes('routes = ["example.com/e/*", 5]\n')
    assert found == {"/e"}
    assert flagged == ["unsupported route entry: 5"]


CUSTOM = {"route": "/stats/pv/"}


@pytest.mark.parametrize(
    ("source", "named"),
    [
        ("/stats/pv", "/stats/pv/"),
        ("/stats/pv/home", "/stats/pv/"),
        ("/stats/pv/a/b", "/stats/pv/"),
    ],
)
@pytest.mark.parametrize("key", ["paths", "kit_alias", "tabs"])
def test_a_configured_analytics_route_cannot_be_claimed(
    source: str, named: str, key: str, tmp_path: Path
) -> None:
    if key == "tabs":
        if source != "/stats/pv":
            pytest.skip("a tab source is one segment")
        redirects: dict[str, Any] = {"tabs": {"stats": "s"}}
        analytics: dict[str, Any] = {"route": "/stats/"}
        named = "/stats/"
    else:
        redirects = (
            {"paths": {source: "home"}} if key == "paths" else {"kit_alias": source}
        )
        analytics = CUSTOM
    with pytest.raises(ValueError, match=rf"redirects\.{key} source would hide") as err:
        build_site(cfg(redirects, analytics), tmp_path / "out", today=TODAY)
    assert str(err.value).endswith(f"the engine path {named}")


def test_a_custom_analytics_route_leaves_near_misses_and_the_default_alone(
    tmp_path: Path,
) -> None:
    # Negative cases: only the configured route is added, and with analytics unset
    # the same source is an ordinary redirect.
    near = {"paths": {"/stats/pvx": "home", "/stats": "home", "/stats/other": "home"}}
    build_site(cfg(near, CUSTOM), tmp_path / "near", today=TODAY)
    build_site(
        cfg({"paths": {"/stats/pv/home": "home"}}), tmp_path / "unset", today=TODAY
    )
    with pytest.raises(ValueError, match="would hide the engine path /e/"):
        build_site(
            cfg({"paths": {"/e/v/x": "home"}}, CUSTOM), tmp_path / "d", today=TODAY
        )


def test_the_guard_takes_extra_routes_as_exact_path_and_subtree() -> None:
    assert engine_route_problem("/stats/pv/x", ("/stats/pv/",)) == "/stats/pv/"
    assert engine_route_problem("/stats/pv", ("/stats/pv/",)) == "/stats/pv/"
    assert engine_route_problem("/stats/pv/x") is None
    assert engine_route_problem("/stats/pvx", ("/stats/pv/",)) is None
