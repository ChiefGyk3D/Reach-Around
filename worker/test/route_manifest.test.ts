// SPDX-License-Identifier: Apache-2.0
// The route manifest (issue #996). worker/src/routes.ts lists every route the Worker answers and every page
// it redirects to; src/reach_around/site/data/route-manifest.json is the packaged copy the build guard reads. These tests keep
// the constants, the regex routes, the typed list and the JSON in step, and show the check bites.
import { describe, expect, it } from "vitest";
import manifestJson from "../../src/reach_around/site/data/route-manifest.json";
import { CLICK_PREFIX, ROUTE as CLICK_ROUTE } from "../src/click";
import { MINT_ROUTE } from "../src/beacon";
import { LIVE_ROUTE } from "../src/live";
import { GATE_FAIL_PAGE, GATE_ROUTE, VIEW_FAIL_PAGE, VIEW_ROUTE } from "../src/kit/gate";
import { GATE_PAGE, INQUIRY_ERROR_ROUTE, INQUIRY_ROUTE, INQUIRY_SENT_ROUTE, KIT_PAGE } from "../src/kit/inquiry";
import { ROUTE as VIEW_ROUTE_PATTERN, VIEW_PREFIX } from "../src/view";
import { WORKER_ROUTES, routeManifestDocument, type WorkerRoute } from "../src/routes";

function routeFor(path: string): WorkerRoute {
  const found = WORKER_ROUTES.find((r) => r.path === path);
  if (found === undefined) throw new Error(`no manifest entry for ${path}`);
  return found;
}

describe("the route manifest", () => {
  it("the checked-in JSON copy matches the typed manifest", () => {
    expect(manifestJson).toEqual(routeManifestDocument());
    expect(WORKER_ROUTES.length).toBeGreaterThanOrEqual(11);
  });

  it("the negative case: a drifted copy does not match the typed manifest", () => {
    const tampered = { ...routeManifestDocument(), routes: WORKER_ROUTES.slice(1) };
    expect(() => expect(tampered).toEqual(routeManifestDocument())).toThrow();
    const renamed = routeManifestDocument();
    renamed.routes[0] = { ...renamed.routes[0], path: "/e/other" };
    expect(() => expect(renamed).toEqual(routeManifestDocument())).toThrow();
  });

  it("every exported route constant is listed with its own kind", () => {
    expect(routeFor(MINT_ROUTE)).toMatchObject({ kind: "exact" });
    expect(routeFor(LIVE_ROUTE)).toMatchObject({ kind: "exact" });
    expect(routeFor(GATE_ROUTE)).toMatchObject({ kind: "exact" });
    expect(routeFor(VIEW_ROUTE)).toMatchObject({ kind: "exact" });
    expect(routeFor(INQUIRY_ROUTE)).toMatchObject({ kind: "exact" });
    expect(routeFor(INQUIRY_SENT_ROUTE)).toMatchObject({ kind: "exact" });
    expect(routeFor(INQUIRY_ERROR_ROUTE)).toMatchObject({ kind: "exact" });
    expect(routeFor(VIEW_PREFIX)).toMatchObject({ kind: "prefix" });
    expect(routeFor(GATE_FAIL_PAGE)).toMatchObject({ kind: "page" });
    expect(routeFor(VIEW_FAIL_PAGE)).toMatchObject({ kind: "page" });
    expect(routeFor(GATE_PAGE)).toMatchObject({ kind: "page" });
    expect(routeFor(KIT_PAGE)).toMatchObject({ kind: "page" });
  });

  it("the regex routes match their manifest prefixes and nothing shorter", () => {
    expect(routeFor(CLICK_PREFIX)).toMatchObject({ kind: "prefix" });
    expect(CLICK_ROUTE.test("/e/c/some-link")).toBe(true);
    expect(CLICK_ROUTE.test("/e/c/")).toBe(false);
    expect(VIEW_ROUTE_PATTERN.test("/e/v/home")).toBe(true);
    expect(VIEW_ROUTE_PATTERN.test("/e/v/")).toBe(false);
    expect(VIEW_PREFIX).toBe("/e/v/");
  });

  it("paths are absolute, unique, and every kind is known", () => {
    const paths = WORKER_ROUTES.map((r) => r.path);
    expect(new Set(paths).size).toBe(paths.length);
    for (const r of WORKER_ROUTES) {
      expect(/^\//.test(r.path)).toBe(true);
      expect(["exact", "prefix", "page"]).toContain(r.kind);
      expect(r.owner.length).toBeGreaterThan(0);
      if (r.kind !== "exact") expect(/\/$/.test(r.path)).toBe(true);
    }
  });
});
