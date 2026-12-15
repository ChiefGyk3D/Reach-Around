// SPDX-License-Identifier: Apache-2.0
//
// The click write ceiling (hardening, Refs #566 and #610). One accepted click writes several D1 rows (the
// raw row and its index, the day counters, the capacity row), and the per-client limiter does not bound
// the total across clients. This is the enforced bound: per UTC day the click route may be charged at
// most CLICK_ADMIT_CEILING row writes in all, split evenly over the configured sites (so one site cannot
// spend another's share), atomically, BEFORE any click write. Past it a click is answered exactly as
// before (an empty 204) and only the counting stops. The deploy-time budget model (kit/budgets.ts) reads
// CLICK_ACCOUNT_DAILY_WRITES from here and nowhere else, so the model and the enforcement cannot drift.
//
// FOUR LIMITS, one admission. A site's share S of the day is spent through these:
//   hour slice   no UTC hour may be charged more than S / CLICK_HOUR_SLICES (twice the average hour), so
//                a burst cannot spend the whole day.
//   lane         the charge is kept in two lanes, verified and unverified. The unverified lane may be
//                charged at most CLICK_UNVERIFIED_PERCENT of S in a day. Until a token exists every click
//                is unverified (the default lane); a later change sets the lane per request.
//   general day  S minus the first-click reserve: the most any click but a link's first of the day may
//                bring the day's charge to.
//   first click  CLICK_FIRST_RESERVE_PERCENT of S is held back for the first click of each link each UTC
//                day. That click is judged against S itself and ignores the hour slice and the lane cap,
//                so a flood on one link cannot stop another link from being counted at all.
// The lane cap is OFF by default (BEACON_LANE_CAP_ENFORCED, parseLaneCapFlag): both lanes are recorded but the
// unverified cap does not bind until the owner switches it on, which belongs with tokens being enforced. The
// hour slice, the general day budget and the first-click reserve always bind. The ceiling itself is the
// CLICK_DAILY_WRITE_CEILING variable (parseClickCeiling), default 300000.
// The dropped-click counter and its cap are unchanged.
//
// STORAGE. Rows of `click_ceiling (site, day, kind, slot, n)`, one closed key shape per (site, day):
//   kind day,   slot ''      the charged writes of the day (all lanes); read by the health check
//   kind hour,  slot HH      the charged writes of one UTC hour
//   kind lane,  slot u or v  the charged writes of one lane (u: unverified, v: verified)
//   kind first, slot <link>  marks that the link has had its first click today (written once per link per day)
//   kind drop,  slot ''      clicks dropped past the limits, capped at CLICK_DROP_COUNT_CAP
// and one row of `click_setup_flag (day, n)`: set once a day while clicks are refused for an unusable setting
// (no content, no site).
// The admission is one batch: a conditional upsert on the day row, then the hour, lane and marker rows, each
// of which writes only if the statement before it changed a row. A batch is one transaction, so concurrent
// clicks cannot overshoot. A refused click writes no day, hour, lane or marker row and one drop row only
// while the dropped count is under CLICK_DROP_COUNT_CAP, so refused traffic costs at most that many writes a
// day. The dropped count therefore saturates at the cap: "at least this many were dropped".
//
// TRADE. Counting stops for the rest of the hour, lane or UTC day once a limit is spent. Failing closed
// protects the D1 write allowance (the account's, not just this feature's); see docs/deploy.md.

/**
 * Row writes the click route may be charged per UTC day, all sites together: the DEFAULT. The Worker variable
 * CLICK_DAILY_WRITE_CEILING sets it (parseClickCeiling); a Free-plan deployment sets 7500 with a
 * D1_DAILY_WRITE_QUOTA of 100000 (docs/deploy.md).
 */
export const CLICK_ADMIT_CEILING = 300_000;
/** The range CLICK_DAILY_WRITE_CEILING may take. */
export const CLICK_CEILING_MIN = 1_000;
export const CLICK_CEILING_MAX = 10_000_000;
/** Most dropped clicks recorded per UTC day, all sites together (one write each; past it a refused click writes nothing). */
export const CLICK_DROP_COUNT_CAP = 500;
/** Writes of the `click_setup_flag` row a UTC day (written once, then a repeat is a no-op). */
export const CLICK_SETUP_FLAG_WRITES = 1;
/**
 * Worst-case click-route writes per UTC day, whatever the number of sites: what the model reserves (the charged
 * ceiling, the dropped-count writes and the setup flag).
 */
export const CLICK_ACCOUNT_DAILY_WRITES = CLICK_ADMIT_CEILING + CLICK_DROP_COUNT_CAP + CLICK_SETUP_FLAG_WRITES;
/** Percent of a site's share held back for the first click of each link each UTC day. */
export const CLICK_FIRST_RESERVE_PERCENT = 20;
/** Percent of a site's share the unverified lane may be charged in a UTC day. */
export const CLICK_UNVERIFIED_PERCENT = 15;
/** One UTC hour may be charged share / CLICK_HOUR_SLICES: twice the average hour, so a busy hour is not starved. */
export const CLICK_HOUR_SLICES = 12;

/** The lane a click is charged to: verified (v) or unverified (u). Every click is unverified until a token exists. */
export type ClickLane = "v" | "u";

/** Worst-case click-route writes per UTC day at a configured ceiling: what the budget model reserves. */
export function clickAccountWrites(ceiling: number): number {
  return ceiling + CLICK_DROP_COUNT_CAP + CLICK_SETUP_FLAG_WRITES;
}

/**
 * True when a site's first-click reserve cannot hold one maximum-size click charge per link: the reserve is a
 * best-effort shared pool (not a guarantee, and not an authentication boundary), and this is the deploy-time
 * test that it is at least big enough for every link to use it once. `sites` lists, per served site, its link
 * count and its largest single-click charge; the ceiling is split equally over them.
 */
export function firstClickReserveShort(ceiling: number, sites: ReadonlyArray<{ links: number; cost: number }>): boolean {
  if (sites.length === 0) return false;
  const reserved = clickLimits(siteShare(ceiling, sites.length)).reserved;
  return sites.some((s) => s.links * s.cost > reserved);
}

/**
 * The configured daily click ceiling: unset or "" is the default; otherwise unsigned decimal digits only (at
 * most nine, no sign, space, exponent or other form) inside CLICK_CEILING_MIN..CLICK_CEILING_MAX. Anything
 * else is null, and the click route then refuses (it never guesses). The budget loader applies the same rule.
 */
export function parseClickCeiling(v: unknown): number | null {
  if (v === undefined || v === "") return CLICK_ADMIT_CEILING;
  if (typeof v !== "string" || !/^[0-9]{1,9}$/.test(v)) return null;
  const n = Number(v);
  return n >= CLICK_CEILING_MIN && n <= CLICK_CEILING_MAX ? n : null;
}

/**
 * BEACON_LANE_CAP_ENFORCED: whether the unverified lane cap binds. Unset, "" , "0" and "false" are off (the
 * default: until tokens exist every click is unverified, so the cap would limit all real clicks); "1" and
 * "true" are on. Anything else is null and the click route refuses.
 */
export function parseLaneCapFlag(v: unknown): boolean | null {
  if (v === undefined || v === "" || v === "0" || v === "false") return false;
  if (v === "1" || v === "true") return true;
  return null;
}

/** One site's share of a total when `sites` sites are served: equal, rounded down, so the shares never add to more. */
export function siteShare(total: number, sites: number): number {
  return Math.floor(total / Math.max(1, sites));
}

export interface ClickLimits {
  /** The site's whole share of the day. */
  share: number;
  /** The day's budget for every click but a link's first of the day. */
  general: number;
  /** Held back for the first click of each link. */
  reserved: number;
  /** The most one UTC hour may be charged. */
  hourSlice: number;
  /** The most the unverified lane may be charged in the day. */
  unverified: number;
}

/** The limits one site's share of the ceiling is spent through (integer math, rounded down). */
export function clickLimits(share: number): ClickLimits {
  const reserved = Math.floor((share * CLICK_FIRST_RESERVE_PERCENT) / 100);
  return {
    share,
    general: share - reserved,
    reserved,
    hourSlice: Math.floor(share / CLICK_HOUR_SLICES),
    unverified: Math.floor((share * CLICK_UNVERIFIED_PERCENT) / 100),
  };
}

/**
 * Rows one admitted click writes, worst case: the four admission rows (the day total, the hour slice, the
 * lane and the link's first-click marker, charged in every case although the marker is written once a day),
 * the raw row and its `ts` index (2), the country counter (1), the capacity row (1, written whenever a click
 * folds), plus one counter per enabled axis (source, landing, hop), and the hourly new-cell budget rows:
 * `click_budget` (country is always on, so a new cell there writes it) and, when landing or hop is on,
 * `click_budget_lh` (one row for both). The budget rows are charged in every combination, whether or not
 * this click makes a new cell, so the charge is never below what a new-cell click writes (clickfunnel.ts,
 * the baseline migration).
 */
export function clickWriteCost(on: { sources?: boolean; landings?: boolean; hops?: boolean; claim?: boolean }): number {
  const lh = on.landings === true || on.hops === true;
  return (on.claim === true ? 1 : 0) + 4 + 2 + 1 + 1 + 1 + (on.sources === true ? 1 : 0) + (on.landings === true ? 1 : 0) + (on.hops === true ? 1 : 0) + (lh ? 1 : 0);
}

/**
 * Claim rows (`jt-`) a click can add per UTC day in enforce mode, at most: each verified click writes one and
 * that write is inside its charge (clickWriteCost `claim`), so the ceiling over the smallest verified charge
 * bounds them. The counter purge later deletes each one (one more write, PV_CLAIM_PURGE_WRITES_PER_ROW).
 */
export function clickClaimRowsPerDay(ceiling: number): number {
  return Math.floor(ceiling / clickWriteCost({ claim: true }));
}

// The admission test for one value of the day row's n (`cur`: 0 for a new row, `n` for an existing one).
// ?1 site, ?2 day, ?3 cost, ?4 the link of the first-click marker, ?5 1 when there is a marker to look up,
// ?6 the hour slot (HH), ?7 the lane slot, ?8 hour slice, ?9 lane cap, ?10 whole share, ?11 general budget,
// ?12 the beacon token's claim kind (empty when the click has none), ?13 the claim's day, ?14 the claim's id:
// a click whose claim row already exists is refused.
const FIRST = "(?5 = 1 AND NOT EXISTS (SELECT 1 FROM click_ceiling f WHERE f.site = ?1 AND f.day = ?2 AND f.kind = 'first' AND f.slot = ?4))";
const admits = (cur: string): string =>
  `((?12 = '' OR NOT EXISTS (SELECT 1 FROM token_claim t WHERE t.day = ?13 AND t.kind = ?12 AND t.id = ?14)) AND ${cur} + ?3 <= CASE WHEN ${FIRST} THEN ?10 ELSE ?11 END AND (${FIRST} OR (` +
  "COALESCE((SELECT h.n FROM click_ceiling h WHERE h.site = ?1 AND h.day = ?2 AND h.kind = 'hour' AND h.slot = ?6), 0) + ?3 <= ?8 AND " +
  "COALESCE((SELECT l.n FROM click_ceiling l WHERE l.site = ?1 AND l.day = ?2 AND l.kind = 'lane' AND l.slot = ?7), 0) + ?3 <= ?9)))";

// A charge to one more row (?3 kind, ?4 slot, ?5 cost), only if the statement before it changed a row (the admission).
const CHARGE =
  "INSERT INTO click_ceiling (site, day, kind, slot, n) SELECT ?1, ?2, ?3, ?4, ?5 WHERE changes() = 1 " +
  "ON CONFLICT (site, day, kind, slot) DO UPDATE SET n = n + ?5";
const MARK =
  "INSERT INTO click_ceiling (site, day, kind, slot, n) SELECT ?1, ?2, 'first', ?3, 1 WHERE changes() = 1 ON CONFLICT (site, day, kind, slot) DO NOTHING";

/**
 * Charge `cost` writes to the site's day against its share of the ceiling (`sites` = sites served).
 * `linkId` enables the first-click reserve for that link; `lane` is the lane charged (default: unverified).
 * True: admitted, go on and write. False: refused, write nothing.
 * A database error propagates (the route treats it as a refusal and records nothing).
 */
export async function admitClick(
  db: D1Database,
  site: string,
  nowMs: number,
  cost: number,
  sites = 1,
  opts: { linkId?: string; lane?: ClickLane; ceiling?: number; enforceLaneCap?: boolean; claim?: { claimKey: string; day: string; insert: D1PreparedStatement } } = {},
): Promise<boolean> {
  const day = new Date(nowMs).toISOString().slice(0, 10);
  const hour = String(new Date(nowMs).getUTCHours()).padStart(2, "0");
  const lim = clickLimits(siteShare(opts.ceiling ?? CLICK_ADMIT_CEILING, sites));
  const lane: ClickLane = opts.lane ?? "u";
  const marker = opts.linkId ?? null; // the link id is at most 40 characters, the slot column's limit
  const hourSlot = hour;
  const laneSlot = lane;
  const gate = db
    .prepare(
      `INSERT INTO click_ceiling (site, day, kind, slot, n) SELECT ?1, ?2, 'day', '', ?3 WHERE ${admits("0")} ` +
        `ON CONFLICT (site, day, kind, slot) DO UPDATE SET n = n + ?3 WHERE ${admits("n")}`, // CONTROL:click-write-ceiling
    )
    .bind(site, day, cost, marker ?? "", marker === null ? 0 : 1, hourSlot, laneSlot, lim.hourSlice, opts.enforceLaneCap === true && lane === "u" ? lim.unverified : lim.general, lim.share, lim.general, opts.claim?.claimKey.slice(0, 2) ?? "", opts.claim?.day ?? "", opts.claim?.claimKey.slice(3) ?? "");
  // The single-use claim row goes right after the admission: it is written only if the admission changed a row.
  const batch = [
    gate,
    ...(opts.claim === undefined ? [] : [opts.claim.insert]),
    db.prepare(CHARGE).bind(site, day, "hour", hourSlot, cost),
    db.prepare(CHARGE).bind(site, day, "lane", laneSlot, cost),
  ];
  if (marker !== null) batch.push(db.prepare(MARK).bind(site, day, marker));
  const r = await db.batch(batch);
  if (r[0].meta.changes === 1) return true;
  try {
    await db
      .prepare(
        "INSERT INTO click_ceiling (site, day, kind, slot, n) VALUES (?1, ?2, 'drop', '', 1) " +
          "ON CONFLICT (site, day, kind, slot) DO UPDATE SET n = n + 1 WHERE n < ?3",
      )
      .bind(site, day, siteShare(CLICK_DROP_COUNT_CAP, sites))
      .run();
  } catch (e) {
    // The refusal stands. Without a claim the error propagates as before; with one, only the admission batch may
    // throw, so the caller can tell a failed batch from a refused click.
    if (opts.claim === undefined) throw e;
  }
  return false;
}

/**
 * Note that clicks are being refused because a setting is missing or unusable (the hashing key, the ceiling or
 * the lane switch): one `click_setup_flag` row for the UTC day, written once and then left alone (a repeat is a
 * no-op), so refused traffic costs one write a day. It holds no site, link or address. The hourly health check
 * reads it (`click_setup_invalid`). Never throws.
 */
export async function markClickSetupInvalid(db: D1Database, nowMs: number): Promise<void> {
  try {
    await db
      .prepare("INSERT INTO click_setup_flag (day, n) VALUES (?1, 1) ON CONFLICT (day) DO NOTHING")
      .bind(new Date(nowMs).toISOString().slice(0, 10))
      .run();
  } catch {
    // Nothing more can be done: the click is refused either way.
  }
}
