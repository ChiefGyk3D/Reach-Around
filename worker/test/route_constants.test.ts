// SPDX-License-Identifier: Apache-2.0
// Issue #1023: routing uses only exported constants, and the route manifest lists exactly those constants. This
// replaces the heuristic source scanner that used to live in tests/site/test_redirect_routes.py. Collect loosely
// (every module under src), assert strictly (names, values and the absence of inline path comparisons).
import { describe, expect, it } from "vitest";
import { WORKER_ROUTES } from "../src/routes";

const modules = import.meta.glob<Record<string, unknown>>("../src/**/*.ts", { eager: true });
const sources = import.meta.glob<string>("../src/**/*.ts", { query: "?raw", import: "default", eager: true });

const ROUTE_NAME = /(?:_ROUTE|_PAGE|_PREFIX)$/;

/** Every exported route constant (a path string) across the given modules, by `file:name`. */
function routeConstants(mods: Record<string, Record<string, unknown>>): Map<string, string> {
  const found = new Map<string, string>();
  for (const [file, exports] of Object.entries(mods)) {
    for (const [name, value] of Object.entries(exports)) {
      if (ROUTE_NAME.test(name) && typeof value === "string" && value.startsWith("/")) found.set(`${file}:${name}`, value);
    }
  }
  return found;
}

/** Constants the manifest does not list, and manifest paths no exported constant carries. */
function manifestGaps(constants: Map<string, string>, paths: readonly string[]): { unlisted: string[]; unbacked: string[] } {
  const values = new Set(constants.values());
  return {
    unlisted: [...constants].filter(([, v]) => !paths.includes(v)).map(([k]) => k),
    unbacked: paths.filter((p) => !values.has(p)),
  };
}

/** A path compared against a literal: `pathname === "/x"`, `startsWith("/x")`, `path == '/x'`. */
const INLINE_PATH = /\b(?:pathname|path)\s*(?:[!=]==?\s*|\.startsWith\(\s*)["'`]\//;

function inlinePathComparisons(files: Record<string, string>): string[] {
  return Object.entries(files)
    .filter(([, text]) => INLINE_PATH.test(text))
    .map(([file]) => file);
}

describe("route constants and the manifest", () => {
  const constants = routeConstants(modules);
  const paths = WORKER_ROUTES.map((r) => r.path);

  it("collects the constants it is meant to guard", () => {
    expect(Object.keys(modules).length).toBeGreaterThan(20);
    expect(constants.size).toBeGreaterThanOrEqual(11);
    expect([...constants.values()]).toContain("/e/t");
    expect([...constants.values()]).toContain("/e/c/");
  });

  it("every exported route constant is in the manifest, and every manifest path is an exported constant", () => {
    expect(manifestGaps(constants, paths)).toEqual({ unlisted: [], unbacked: [] });
  });

  it("no source file compares a request path to an inline literal", () => {
    expect(Object.keys(sources).length).toBeGreaterThan(20);
    expect(inlinePathComparisons(sources)).toEqual([]);
  });

  it("the guard bites: an unlisted constant, a private path and an inline comparison are all reported", () => {
    const extra = new Map(constants).set("../src/x.ts:HEALTH_ROUTE", "/health");
    expect(manifestGaps(extra, paths).unlisted).toEqual(["../src/x.ts:HEALTH_ROUTE"]);
    expect(manifestGaps(constants, [...paths, "/private/"]).unbacked).toEqual(["/private/"]);
    expect(routeConstants({ "../src/y.ts": { Y_ROUTE: "/y", Y_ROUTE_N: 5, OTHER: "/z" } })).toEqual(
      new Map([["../src/y.ts:Y_ROUTE", "/y"]]),
    );
    expect(inlinePathComparisons({ a: 'if (url.pathname === "/health") x();' })).toEqual(["a"]);
    expect(inlinePathComparisons({ a: "if (path.startsWith('/health')) x();" })).toEqual(["a"]);
    expect(inlinePathComparisons({ a: "if (pathname === LIVE_ROUTE) x();" })).toEqual([]);
  });
});
