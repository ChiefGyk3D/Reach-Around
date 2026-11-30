# SPDX-License-Identifier: Apache-2.0
"""Routes the engine, the Worker or the host own, so a redirect source cannot claim one.

A ``_redirects`` rule beats a static file and the first matching rule wins, so a
configured source that lands on a route below would shadow it. The prefixes are
read from the engine's own route definitions (the gate and inquiry actions, the
kit pages, the beacon frame and the analytics collector route), not typed again;
``tests/site/test_redirects.py`` also checks them against every route constant in
``worker/src``. A prefix reserves the path itself and everything under it.
"""

from __future__ import annotations

import functools
import json
from collections.abc import Iterable
from importlib import resources

from reach_around.config.analytics import DEFAULT_ROUTE
from reach_around.site.beaconframe import FRAME_PATH
from reach_around.site.kit import GATE_ACTION, GATE_PATHS, INQUIRY_ACTION

# Files the host reads as its own control files. Exact paths only. The error page
# (``/404``, ``/404.html``) is a generated page, so the build's generated-page check
# refuses it.
RESERVED_EXACT = frozenset({"/_redirects", "/_headers", "/_routes.json"})


def _first_segment(route: str) -> str:
    return "/" + route.strip("/").split("/", 1)[0]


# /e (collector, mint, live), /e-frame (beacon frame), /k (gate and inquiry
# routes), /kit (the kit pages and the retry page).
RESERVED_PREFIXES = frozenset(
    _first_segment(route)
    for route in (DEFAULT_ROUTE, FRAME_PATH, GATE_ACTION, INQUIRY_ACTION, *GATE_PATHS)
)


_KINDS = ("exact", "prefix", "page")
_MANIFEST = "route-manifest.json"


def parse_worker_routes(text: str) -> tuple[tuple[str, str], ...]:
    """Return the (path, kind) pairs of a Worker route manifest, or raise ValueError.

    Fail closed: any shape the Worker's list never takes is refused, so a broken
    file cannot quietly reserve less than it names.
    """
    doc = json.loads(text)
    if not isinstance(doc, dict) or doc.get("version") != 1:
        raise ValueError("route manifest must be version 1")
    routes = doc.get("routes")
    if not isinstance(routes, list) or not routes:
        raise ValueError("route manifest has no routes")
    pairs: list[tuple[str, str]] = []
    for route in routes:
        if not isinstance(route, dict):
            raise ValueError(f"route manifest entry is not an object: {route!r}")
        path, kind = route.get("path"), route.get("kind")
        if not isinstance(path, str) or not path.startswith("/"):
            raise ValueError(f"route manifest path is not absolute: {path!r}")
        if kind not in _KINDS:
            raise ValueError(f"route manifest kind is unknown: {kind!r}")
        if kind != "exact" and not path.endswith("/"):
            raise ValueError(
                f"route manifest {kind} path must end in a slash: {path!r}"
            )
        pairs.append((path, kind))
    return tuple(pairs)


@functools.lru_cache(maxsize=1)
def worker_routes() -> tuple[tuple[str, str], ...]:
    """The packaged Worker route manifest, read once. A read error propagates."""
    text = (resources.files("reach_around.site") / "data" / _MANIFEST).read_text(
        encoding="utf-8"
    )
    return parse_worker_routes(text)


def engine_route_problem(source: str, extra_routes: Iterable[str] = ()) -> str | None:
    """Return the engine route ``source`` would hide, or None when it hides none.

    ``extra_routes`` are routes the config can move (the analytics route): each
    reserves its own path and everything under it, as the fixed prefixes do. The
    Worker's manifest adds its routes: a prefix reserves its subtree, an exact
    route reserves only its own path.
    """
    if source in RESERVED_EXACT:
        return source
    prefixes = {*RESERVED_PREFIXES, *(r.rstrip("/") for r in extra_routes)}
    exact: set[str] = set()
    for path, kind in worker_routes():
        if kind == "exact":
            exact.add(path)
        else:
            prefixes.add(path.rstrip("/"))
    for prefix in sorted(prefixes):
        if prefix and (source == prefix or source.startswith(f"{prefix}/")):
            return f"{prefix}/"
    if source in exact:
        return source
    return None
