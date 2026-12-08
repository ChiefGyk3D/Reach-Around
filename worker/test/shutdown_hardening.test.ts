// SPDX-License-Identifier: Apache-2.0
import { describe, expect, it } from "vitest";
import { isSiteKilled, killSwitch } from "../src/sites";

describe("shutdown configuration", () => {
  it("closes a malformed global switch", () => {
    for (const value of ["yes", "tru", "TRUE ", null]) expect(killSwitch(value)).toBe(true);
    for (const value of [undefined, "", "0", "false", "FALSE"]) expect(killSwitch(value)).toBe(false);
    expect(killSwitch("true")).toBe(true);
  });
  it("closes every site on a malformed list", () => {
    for (const value of ["x".repeat(513), "site,?", 1, null]) expect(isSiteKilled(value, "site")).toBe(true);
    expect(isSiteKilled(undefined, "site")).toBe(false);
    expect(isSiteKilled("other", "site")).toBe(false);
    expect(isSiteKilled("site", "site")).toBe(true);
  });
});
