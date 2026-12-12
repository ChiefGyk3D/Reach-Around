import { describe, expect, it } from "vitest";
import { DEFAULT_MINT_CLAIMS_PER_SITE_HOUR, mintClaimsPerSiteHour } from "../src/pvlimits";

describe("per-site mint cap parsing", () => {
  it("falls back to the default for unset, zero, negative, junk and oversized values", () => {
    for (const v of [undefined, "", "0", "-1", "abc", "1.5", "100001", " 5"]) {
      expect(mintClaimsPerSiteHour(v, 1200)).toBe(DEFAULT_MINT_CLAIMS_PER_SITE_HOUR);
    }
  });
  it("reads a valid value and clamps it to the account cap", () => {
    expect(mintClaimsPerSiteHour("20", 60)).toBe(20);
    expect(mintClaimsPerSiteHour("50", 60)).toBe(50);
    expect(mintClaimsPerSiteHour("90", 60)).toBe(60);
    expect(mintClaimsPerSiteHour(undefined, 5)).toBe(5);
  });
});
