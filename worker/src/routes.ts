// SPDX-License-Identifier: Apache-2.0
// The route manifest (issue #996): every path the Worker answers, and every page it redirects to. The
// entries are the route constants themselves, so a renamed path changes here with the code. The Python
// guard (tests/site/test_redirect_routes.py) reads worker/route-manifest.json, the checked-in copy of
// routeManifestDocument(); test/route_manifest.test.ts fails when the two differ.
//
// Kinds: exact is one path, prefix is a path and everything under it (a prefix path ends in a slash), and
// page is a page the site serves that the Worker redirects to (the Worker never answers it).
//
// To add a route: add its constant here, add the entry, then copy the JSON that the drift test prints into
// route-manifest.json. The Python guard then reserves it on the next run.
import { LIVE_ROUTE } from "./live";
import { MINT_ROUTE } from "./beacon";
import { GATE_FAIL_PAGE, GATE_ROUTE, VIEW_FAIL_PAGE, VIEW_ROUTE } from "./kit/gate";
import { INQUIRY_ERROR_ROUTE, INQUIRY_ROUTE, INQUIRY_SENT_ROUTE } from "./kit/inquiry";
import { VIEW_PREFIX } from "./view";

export type RouteKind = "exact" | "prefix" | "page";

export interface WorkerRoute {
  readonly path: string;
  readonly kind: RouteKind;
  readonly owner: string;
}

/** The clicks route: `POST /e/c/:linkId`. Its pattern is in click.ts; this is the prefix it reserves. */
const CLICK_PREFIX = "/e/c/";

/** One entry per path: the gate and the gate failure share a page, and so do the kit page and the view failure. */
export const WORKER_ROUTES: readonly WorkerRoute[] = [
  { path: MINT_ROUTE, kind: "exact", owner: "beacon token mint" },
  { path: LIVE_ROUTE, kind: "exact", owner: "live status" },
  { path: VIEW_PREFIX, kind: "prefix", owner: "page views" },
  { path: CLICK_PREFIX, kind: "prefix", owner: "link clicks" },
  { path: GATE_ROUTE, kind: "exact", owner: "kit gate" },
  { path: VIEW_ROUTE, kind: "exact", owner: "kit view" },
  { path: INQUIRY_ROUTE, kind: "exact", owner: "kit inquiry form" },
  { path: INQUIRY_SENT_ROUTE, kind: "exact", owner: "kit inquiry sent page" },
  { path: INQUIRY_ERROR_ROUTE, kind: "exact", owner: "kit inquiry error page" },
  { path: GATE_FAIL_PAGE, kind: "page", owner: "kit gate form and gate failure redirect" },
  { path: VIEW_FAIL_PAGE, kind: "page", owner: "kit page and view failure redirect" },
];

/** The document the JSON copy holds. Key order is part of the contract: the Python guard compares bytes. */
export function routeManifestDocument(): { version: number; routes: WorkerRoute[] } {
  return { version: 1, routes: WORKER_ROUTES.map((r) => ({ path: r.path, kind: r.kind, owner: r.owner })) };
}
