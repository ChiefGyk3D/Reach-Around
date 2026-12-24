// SPDX-License-Identifier: Apache-2.0
//
// Deploy-time check of the combined daily D1 write budget (issue #261), as a
// pure function so the Worker tests cover it. It takes the variables the Worker
// reads (VIEWS_PER_HOUR, BOT_VIEWS_PER_HOUR and the kit limits), asks
// assessDailyBudget (the Worker's own code) and returns GitHub workflow
// commands. Code 1 when the Worker would refuse the configuration (an invalid
// value, or over the quota); a warning with code 0 above 80 percent. Values are
// never printed, only names and totals.
import { ENFORCE_AVAILABLE, parseBeaconMode } from "../beaconmode";
import { MAX_VIEWS_PER_HOUR, MINT_CLAIM_VARS, PAGE_VIEW_MODE_VARS, PAGE_VIEW_VARS } from "../pvlimits";
import { loadSites } from "../sites";
import { KIT_LIMIT_VARS, assessDailyBudget, type KitLimitsEnv } from "./budgets";

/**
 * Everything the Worker's loader reads for this verdict: the kit limits, the
 * page-view budgets and ceilings, and the site list (counted by loadSites).
 * Derived from the loader's own lists, so a new limit cannot be forgotten.
 */
export const BUDGET_ENV_VARS: readonly string[] = [...PAGE_VIEW_VARS, ...PAGE_VIEW_MODE_VARS, ...MINT_CLAIM_VARS, "SITES", "SITE_HOST", "PAGE_IDS", "LINK_IDS", "ANON_COUNTS", "BEACON_BOT_CHECK", ...KIT_LIMIT_VARS];

/**
 * `enforceAvailable` is a seam for tests, (for example to prove the refusal while enforce is off): it defaults to the
 * Worker's own ENFORCE_AVAILABLE, so a deploy behaves exactly like the Worker.
 */
export function runBudgetCheck(source: Record<string, string | undefined>, opts: { enforceAvailable?: boolean } = {}): { code: 0 | 1; lines: string[] } {
  const env: Record<string, string> = {};
  for (const n of BUDGET_ENV_VARS) {
    const v = source[n];
    if (v !== undefined && v !== "") env[n] = v;
  }
  // A bad value would silently fall back at runtime. Only view limits allow zero.
  const badPv: string[] = [...PAGE_VIEW_VARS, ...MINT_CLAIM_VARS].filter((n) => {
    const v = env[n];
    const min = MINT_CLAIM_VARS.some((name) => name === n) ? 1 : 0;
    return v !== undefined && !(/^[0-9]{1,6}$/.test(v) && Number(v) >= min && Number(v) <= MAX_VIEWS_PER_HOUR);
  });
  if (env.BEACON_BOT_CHECK !== undefined && !["none", "turnstile", "pow", "both"].includes(env.BEACON_BOT_CHECK)) badPv.push("BEACON_BOT_CHECK");
  // BEACON_MODE is a word, not a number: off, observe or enforce exactly (enforce needs the pow or both bot check, below); the Worker refuses anything else.
  if (env.ANON_COUNTS !== undefined && env.ANON_COUNTS !== "off" && env.ANON_COUNTS !== "on" && env.ANON_COUNTS !== "cleanup") badPv.push("ANON_COUNTS");
  const mode = env.BEACON_MODE;
  // Enforce needs the proof of work path: the per-site mint budget (mp-<site>) exists only there, so a deploy
  // with no bot check, or Turnstile alone, cannot run enforce. Names only, never values.
  if (mode === "enforce" && env.BEACON_BOT_CHECK !== "pow" && env.BEACON_BOT_CHECK !== "both") {
    return { code: 1, lines: ["::error::BEACON_MODE enforce requires BEACON_BOT_CHECK to be pow or both"] };
  }
  if (parseBeaconMode(mode, opts.enforceAvailable ?? ENFORCE_AVAILABLE) === null) badPv.push("BEACON_MODE");
  if (badPv.length > 0) return { code: 1, lines: [`::error::unusable budget settings: ${badPv.join(", ")}`] };
  // A site list that does not load cleanly cannot be counted: stop the deploy
  // (the projection would otherwise have to guess how many sites share the ceilings).
  if (loadSites(env).errors.length > 0) return { code: 1, lines: ["::error::the site list does not load (SITES, or SITE_HOST with PAGE_IDS and LINK_IDS)"] };
  const a = assessDailyBudget(env as KitLimitsEnv, undefined, opts.enforceAvailable ?? ENFORCE_AVAILABLE);
  const pct = ((100 * a.combined) / a.quota).toFixed(1);
  // Part of #1085. Report the same hourly admission and cleanup reserve as the Worker.
  const anon = a.anonymous > 0 ? `; anonymous counts ${a.anonymous}` : "";
  const sum = `combined worst-case daily D1 writes ${a.combined} of ${a.quota} (${pct} percent; page views ${a.pageViews}; funnel ${a.funnel}${anon})`;
  if (a.invalid.length > 0) {
    return { code: 1, lines: [`::error::unusable budget settings: ${a.invalid.join(", ")}`] };
  }
  if (a.reserveShort) {
    return { code: 1, lines: ["::error::CLICK_DAILY_WRITE_CEILING is too small to keep a first click for every link: raise it"] };
  }
  // Claim rows (page views plus clicks) would outrun the claim purge: name what to lower, never a value.
  if (a.claimPurgeShort) {
    return { code: 1, lines: ["::error::enforce would write more claim rows than the daily purge removes: lower CLICK_DAILY_WRITE_CEILING, ACCOUNT_VIEWS_PER_HOUR or ACCOUNT_BOT_VIEWS_PER_HOUR"] };
  }
  if (a.mintClaimPurgeShort) {
    return { code: 1, lines: ["::error::mint proof claim rows would outrun the daily mint claim purge: lower MINT_CLAIMS_PER_HOUR"] };
  }
  if (a.level === "fail") return { code: 1, lines: [`::error::${sum} is over the quota`] };
  if (a.level === "warn") return { code: 0, lines: [`::warning::${sum} is above 80 percent`] };
  return { code: 0, lines: [`${sum}: ok`] };
}

