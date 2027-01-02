// SPDX-License-Identifier: Apache-2.0
// The route manifest (issue #996): every path the Worker answers, and every page it redirects to. The
// entries are the route constants themselves, so a renamed path changes here with the code. The Python
// guard (tests/site/test_redirect_routes.py) reads src/reach_around/site/data/route-manifest.json, the packaged copy of
// routeManifestDocument(); test/route_manifest.test.ts fails when the two differ.
//
// Kinds: exact is one path, prefix is a path and everything under it (a prefix path ends in a slash), and
// page is a page the site serves that the Worker redirects to (the Worker never answers it).
//
// To add a route: add its constant here, add the entry, then copy the JSON that the drift test prints into
// The build guard then reserves it on the next run.
import { PUBLIC_KIT_ROUTE, STATS_PREFIX } from "./public";
import { LIVE_ROUTE } from "./live";
import { MINT_ROUTE, POW_ROUTE } from "./beacon";
import { CLICK_PREFIX } from "./click";
import { IMPORTS_ROUTE, SNAPSHOTS_ROUTE } from "./snapshots";
import { GATE_FAIL_PAGE, GATE_ROUTE, VIEW_FAIL_PAGE, VIEW_ROUTE } from "./kit/gate";
import { INQUIRY_ERROR_ROUTE, INQUIRY_ROUTE, INQUIRY_SENT_ROUTE } from "./kit/inquiry";
import { QUOTE_ERROR_ROUTE, QUOTE_ROUTE, QUOTE_SENT_ROUTE } from "./kit/quote";
import { QUOTE_ADMIN_PREFIX, QUOTE_ADMIN_PULL_ROUTE } from "./kit/quoteadmin";
import { VIEW_PREFIX } from "./view";

export type RouteKind = "exact" | "prefix" | "page";

export interface WorkerRoute {
  readonly path: string;
  readonly kind: RouteKind;
  readonly owner: string;
}

/** One entry per path: the gate and the gate failure share a page, and so do the kit page and the view failure. */
export const WORKER_ROUTES: readonly WorkerRoute[] = [
  { path: POW_ROUTE, kind: "exact", owner: "beacon proof challenge" },
  { path: MINT_ROUTE, kind: "exact", owner: "beacon token mint" },
  { path: LIVE_ROUTE, kind: "exact", owner: "live status" },
  { path: STATS_PREFIX, kind: "prefix", owner: "public stats" },
  { path: PUBLIC_KIT_ROUTE, kind: "exact", owner: "public kit" },
  { path: VIEW_PREFIX, kind: "prefix", owner: "page views" },
  { path: CLICK_PREFIX, kind: "prefix", owner: "link clicks" },
  { path: SNAPSHOTS_ROUTE, kind: "exact", owner: "collector snapshot ingest" },
  { path: IMPORTS_ROUTE, kind: "exact", owner: "collector raw import ingest" },
  { path: GATE_ROUTE, kind: "exact", owner: "kit gate" },
  { path: VIEW_ROUTE, kind: "exact", owner: "kit view" },
  { path: INQUIRY_ROUTE, kind: "exact", owner: "kit inquiry form" },
  { path: INQUIRY_SENT_ROUTE, kind: "exact", owner: "kit inquiry sent page" },
  { path: INQUIRY_ERROR_ROUTE, kind: "exact", owner: "kit inquiry error page" },
  { path: QUOTE_ROUTE, kind: "exact", owner: "kit sponsor quote submission" },
  { path: QUOTE_SENT_ROUTE, kind: "exact", owner: "kit sponsor quote sent page" },
  { path: QUOTE_ERROR_ROUTE, kind: "exact", owner: "kit sponsor quote error page" },
  { path: QUOTE_ADMIN_PULL_ROUTE, kind: "exact", owner: "kit sponsor quote owner pull" },
  { path: QUOTE_ADMIN_PREFIX, kind: "prefix", owner: "kit sponsor quote owner delete" },
  { path: GATE_FAIL_PAGE, kind: "page", owner: "kit gate form and gate failure redirect" },
  { path: VIEW_FAIL_PAGE, kind: "page", owner: "kit page and view failure redirect" },
];

/** The document the JSON copy holds. Key order is part of the contract: the Python guard compares bytes. */
export function routeManifestDocument(): { version: number; routes: WorkerRoute[] } {
  return { version: 1, routes: WORKER_ROUTES.map((r) => ({ path: r.path, kind: r.kind, owner: r.owner })) };
}
