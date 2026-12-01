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
