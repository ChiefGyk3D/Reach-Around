// SPDX-License-Identifier: Apache-2.0
//
// The page-view hourly budgets and the D1 writes they imply. One place, so the
// view route (view.ts), the kit's combined D1 check (kit/budgets.ts) and the
// deploy-time check (scripts/check-budget.ts) cannot disagree.
//
// There is no sampling: a view over an hourly budget is dropped, so the budgets
// are the cap on accepted views. The projection uses the binding ceiling for
// humans and for bots separately: the lower of every served site's own budget
// added up and the account-wide ceiling. A site count or ceiling that cannot be
// determined is read as the worst case, never as zero.

import { loadSites, MAX_SITES, type SitesEnv } from "./sites";
import { ENFORCE_AVAILABLE, parseBeaconMode, type BeaconMode } from "./beaconmode";

export const DEFAULT_HUMAN_PER_HOUR = 120;
export const DEFAULT_BOT_PER_HOUR = 30;
export const MAX_VIEWS_PER_HOUR = 100_000;
/** Account-wide ceilings above the per-site budgets (view.ts enforces them). */
export const DEFAULT_ACCOUNT_HUMAN_PER_HOUR = 480;
export const DEFAULT_ACCOUNT_BOT_PER_HOUR = 120;

/** The Worker's lenient integer read: digits only, at most `max`, else the fallback. */
export function positiveInt(v: string | undefined, fallback: number, max: number): number {
  if (typeof v !== "string" || !/^\d{1,9}$/.test(v)) return fallback;
  const n = Number(v);
  return n <= max ? n : fallback;
}

/** First view of a visitor, including event indexes and visitor_seen (test/d1_row_counts.test.ts). */
export const PV_WRITES_PER_VIEW = 9;
/** Rollup, purge and idle-hour heartbeat rows per day, whatever the traffic (2,200 + 250 + rounding, docs/deploy.md). */
export const PV_FIXED_DAILY_WRITES = 2_540;

/** The lane row an accepted view writes while BEACON_MODE is observe or enforce (view.ts, pvl-<lane>-<site>). */
export const PV_LANE_ROWS_PER_VIEW = 1;
/** One additional claim row per verified view in enforce mode. */
export const PV_CLAIM_ROWS_PER_VIEW = 1;
// One delete per claim row, in the cron claim purge.
export const PV_CLAIM_PURGE_WRITES_PER_ROW = 1;
/** The unverified lane receives a quarter of each existing limit, with a minimum of one for positive limits. */
export function unverifiedViewBudget(current: number): number {
  return current === 0 ? 0 : Math.max(1, Math.floor(current / 4));
}
/** The city counter row an accepted view writes while a site's geography level is city (view.ts, view_city_daily). */
export const PV_CITY_ROWS_PER_VIEW = 1;
/** The text-valued variable pageViewDailyWrites also reads (not a number, so the deploy gate checks it apart). */
export const PAGE_VIEW_MODE_VARS = ["BEACON_MODE"] as const;

/** Every page-view variable pageViewDailyWrites reads. A test keeps this equal to the environment names read below. */
export const PAGE_VIEW_VARS = ["VIEWS_PER_HOUR", "BOT_VIEWS_PER_HOUR", "ACCOUNT_VIEWS_PER_HOUR", "ACCOUNT_BOT_VIEWS_PER_HOUR"] as const;

export interface PageViewBudgetEnv extends SitesEnv {
  MINT_CLAIMS_PER_HOUR?: string;
  MINT_CLAIMS_PER_SITE_HOUR?: string;
  /** none (default), turnstile, pow or both: the mint writes are reachable only with pow or both. */
  BEACON_BOT_CHECK?: string;
  VIEWS_PER_HOUR?: string;
  BOT_VIEWS_PER_HOUR?: string;
  ACCOUNT_VIEWS_PER_HOUR?: string;
  ACCOUNT_BOT_VIEWS_PER_HOUR?: string;
  /** off (default), observe or enforce: observe and enforce add one lane row per accepted view. */
  BEACON_MODE?: string;
  /** country, region (default) or city: city adds one counter row per accepted view. */
  GEO_LEVEL?: string;
}

/**
 * How many sites share the account ceilings. A configuration that does not load
 * cleanly (any error, so a site might be served that we cannot count) is read
 * as MAX_SITES: the projection is then high, never low. Nothing configured is
 * one site, so a kit-only deployment keeps the documented reserve.
 */
export function pageViewSiteCount(env: SitesEnv): number {
  const r = loadSites(env ?? {});
  if (r.errors.length > 0) return MAX_SITES;
  return Math.max(1, Math.min(r.sites.length, MAX_SITES));
}

/** Accepted views per hour that can bind, for one class: the lower of all sites' budgets and the account ceiling. */
function bindingPerHour(perSite: number, sites: number, account: number): number {
  return Math.min(sites * perSite, account);
}

/** True when any served view could be written at level city (the Worker reads an unusable level as region). */
function cityLevelPossible(env: PageViewBudgetEnv): boolean {
  if ((env.GEO_LEVEL ?? "").toLowerCase() === "city") return true;
  const r = loadSites(env);
  if (r.errors.length > 0) return true;
  return r.sites.some((s) => s.geo === "city");
}

/**
 * Worst-case rows written per UTC day by the page-view feature. `sites` is the
 * number of sites served (default: counted from the environment by
 * pageViewSiteCount); a value that is not an integer from 1 to MAX_SITES is
 * read as MAX_SITES.
 */
export function pageViewDailyWrites(env: PageViewBudgetEnv, sites?: number): number {
  return pageViewDailyWritesForMode(env, parseBeaconMode(env?.BEACON_MODE), sites);
}

function dailyViews(env: PageViewBudgetEnv, sites?: number): number {
  const e = env ?? {};
  const n = sites === undefined ? pageViewSiteCount(e) : Number.isInteger(sites) && sites >= 1 && sites <= MAX_SITES ? sites : MAX_SITES;
  const human = bindingPerHour(
    positiveInt(e.VIEWS_PER_HOUR, DEFAULT_HUMAN_PER_HOUR, MAX_VIEWS_PER_HOUR),
    n,
    positiveInt(e.ACCOUNT_VIEWS_PER_HOUR, DEFAULT_ACCOUNT_HUMAN_PER_HOUR, MAX_VIEWS_PER_HOUR),
  );
  const bot = bindingPerHour(
    positiveInt(e.BOT_VIEWS_PER_HOUR, DEFAULT_BOT_PER_HOUR, MAX_VIEWS_PER_HOUR),
    n,
    positiveInt(e.ACCOUNT_BOT_VIEWS_PER_HOUR, DEFAULT_ACCOUNT_BOT_PER_HOUR, MAX_VIEWS_PER_HOUR),
  );
  return 24 * (human + bot);
}

/** Claim rows produced per day for the resolved mode. */
export function pageViewClaimRowsPerDay(env: PageViewBudgetEnv, mode: BeaconMode | null, sites?: number): number {
  return mode === "enforce" ? dailyViews(env, sites) * PV_CLAIM_ROWS_PER_VIEW : 0;
}

/** Writes on acceptance only. A verified enforce claim also needs a later purge. */
export function pageViewWritesPerView(mode: BeaconMode | null, city: boolean, verified: boolean): number {
  return PV_WRITES_PER_VIEW
    + (mode === "off" ? 0 : PV_LANE_ROWS_PER_VIEW)
    + (city ? PV_CITY_ROWS_PER_VIEW : 0)
    + (mode === "enforce" && verified ? PV_CLAIM_ROWS_PER_VIEW : 0);
}

/** Pure projection for a resolved mode, including enforce before it is available in production. */
export function pageViewDailyWritesForMode(env: PageViewBudgetEnv, mode: BeaconMode | null, sites?: number): number {
  const e = env ?? {};
  const n = sites === undefined ? pageViewSiteCount(e) : Number.isInteger(sites) && sites >= 1 && sites <= MAX_SITES ? sites : MAX_SITES;
  const views = dailyViews(e, n);
  const city = cityLevelPossible(e);
  // Independent pvv and pv limits can both fill: verified views reach today's binding ceiling,
  // and unverified views reach the quarter ceilings. Each verified view adds one claim row.
  const unverified = mode === "enforce" ? 24 * (
    bindingPerHour(unverifiedViewBudget(positiveInt(e.VIEWS_PER_HOUR, DEFAULT_HUMAN_PER_HOUR, MAX_VIEWS_PER_HOUR)), n, unverifiedViewBudget(positiveInt(e.ACCOUNT_VIEWS_PER_HOUR, DEFAULT_ACCOUNT_HUMAN_PER_HOUR, MAX_VIEWS_PER_HOUR))) +
    bindingPerHour(unverifiedViewBudget(positiveInt(e.BOT_VIEWS_PER_HOUR, DEFAULT_BOT_PER_HOUR, MAX_VIEWS_PER_HOUR)), n, unverifiedViewBudget(positiveInt(e.ACCOUNT_BOT_VIEWS_PER_HOUR, DEFAULT_ACCOUNT_BOT_PER_HOUR, MAX_VIEWS_PER_HOUR)))
  ) : 0;
  const purge = mode === "enforce" ? views * PV_CLAIM_ROWS_PER_VIEW * PV_CLAIM_PURGE_WRITES_PER_ROW : 0;
  return views * pageViewWritesPerView(mode, city, true)
    + unverified * pageViewWritesPerView(mode, city, false)
    + purge + PV_FIXED_DAILY_WRITES;
}

// Every beacon token is single use and each event (a view, a click) needs its own, so the mint caps are derived
// from the verified budgets: one mint per verified view plus one per click, taking a click for every view as the
// ceiling. The account cap covers the account ceilings (human plus bot); the site cap covers one site's own budgets.
export const DEFAULT_MINT_CLAIMS_PER_HOUR = 2 * (DEFAULT_ACCOUNT_HUMAN_PER_HOUR + DEFAULT_ACCOUNT_BOT_PER_HOUR);
export const DEFAULT_MINT_CLAIMS_PER_SITE_HOUR = 2 * (DEFAULT_HUMAN_PER_HOUR + DEFAULT_BOT_PER_HOUR);
export const MINT_CLAIM_VARS = ["MINT_CLAIMS_PER_HOUR", "MINT_CLAIMS_PER_SITE_HOUR"] as const;
export function mintClaimsPerHour(value: string | undefined): number {
  const n = positiveInt(value, DEFAULT_MINT_CLAIMS_PER_HOUR, MAX_VIEWS_PER_HOUR);
  return n > 0 ? n : DEFAULT_MINT_CLAIMS_PER_HOUR;
}
export function mintClaimsPerSiteHour(value: string | undefined, accountCap: number): number {
  const n = positiveInt(value, DEFAULT_MINT_CLAIMS_PER_SITE_HOUR, MAX_VIEWS_PER_HOUR);
  return Math.min(n > 0 ? n : DEFAULT_MINT_CLAIMS_PER_SITE_HOUR, accountCap);
}
export function mintClaimDailyWrites(env: { MINT_CLAIMS_PER_HOUR?: string }): number {
  // Per claim: the pw- row, the account budget row, the site budget row, and the later delete of the pw- row by the claim purge.
  return 24 * mintClaimsPerHour(env.MINT_CLAIMS_PER_HOUR) * 4;
}

/**
 * True when the beacon mint can write claim rows: the mode is not off and the bot check is pow or both (the
 * only path that writes the pw- row and the mp- site budget). An unusable mode counts as on, the worst case.
 */
export function mintReachable(env: { BEACON_MODE?: string; BEACON_BOT_CHECK?: string }, enforceAvailable: boolean = ENFORCE_AVAILABLE): boolean {
  if (parseBeaconMode(env?.BEACON_MODE, enforceAvailable) === "off") return false;
  return env?.BEACON_BOT_CHECK === "pow" || env?.BEACON_BOT_CHECK === "both";
}

export function mintClaimRowsPerDay(env: PageViewBudgetEnv, enforceAvailable: boolean = ENFORCE_AVAILABLE): number {
  return mintReachable(env, enforceAvailable) ? 24 * mintClaimsPerHour(env.MINT_CLAIMS_PER_HOUR) : 0;
}

/** The mint claim writes a deployment can make: none while minting is not reachable. */
export function mintClaimDailyWritesFor(env: PageViewBudgetEnv, enforceAvailable: boolean = ENFORCE_AVAILABLE): number {
  return mintReachable(env, enforceAvailable) ? mintClaimDailyWrites(env) : 0;
}
