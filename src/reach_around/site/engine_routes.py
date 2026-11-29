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

from collections.abc import Iterable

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


def engine_route_problem(source: str, extra_routes: Iterable[str] = ()) -> str | None:
    """Return the engine route ``source`` would hide, or None when it hides none.

    ``extra_routes`` are routes the config can move (the analytics route): each
    reserves its own path and everything under it, as the fixed prefixes do.
    """
    if source in RESERVED_EXACT:
        return source
    prefixes = {*RESERVED_PREFIXES, *(r.rstrip("/") for r in extra_routes)}
    for prefix in sorted(prefixes):
        if prefix and (source == prefix or source.startswith(f"{prefix}/")):
            return f"{prefix}/"
    return None
