// SPDX-License-Identifier: Apache-2.0
//
// The counter object ledger (issue #1216, docs/design/storage-architecture.md section 13.1), behind the
// `Ledger` seam in ledger.ts. Off by default: DO_COUNTERS unset, "", "0" or "false" leaves the D1 ledger
// exactly as it was.
//
// THE RULE. The object holds counters and nothing else. Every row that carries a client hash stays in D1,
// written by this adapter itself: the per-client caps (view_cap, view_cap_all), the daily visitor dedupe
// (visitor_seen), the single-use token claims (token_claim) and the anonymous shard buckets. What the
// adapter sends to an object is a cell key built from a site id, a UTC day, an hour, a class label or a
// budget slug, plus cost, limit and a random reservation UUID. It never sends a field of the identity (cap, capAll, uv), a claim
// key or a shard bucket; counter_do.ts refuses a request with any field it does not know.
//
// ORDER OF A VIEW OR A CLICK. The counter admission runs first, in the object. Then the D1 rows run (the
// per-client cap rows, the event row, the claim). Refund only on definite refusal or a confirmed absent claim.
// The counter and the event are therefore no longer one atomic batch (section 13.1 relaxes this for
// counters only; the rollup reconciliation finds drift).
//
// FAIL CLOSED. With DO_COUNTERS on, a missing binding, an object that throws, times out or answers with
// an error refuses the admission. There is never a fall back to D1 for admission. Any other non-empty
// value of DO_COUNTERS (a typo, "yes", "2") refuses every admission too.
//
// CUTOVER. Pause admissions and drain in-flight requests before midnight UTC. Switch all traffic
// together at the start of a fresh UTC day with no usage in either store for the new periods.
// Never mix modes or switch back mid-day. A new cell starts at zero without reading D1, so a
// mid-period switch can grant a second allowance. Hourly flushes add deltas to D1 without a cap.
// A lost acknowledgment can overcount there, but only object totals decide admission while on.
//
// WHAT STAYS IN D1 ALONE for now: anonymous shard ceilings,
// the click funnel tables and the click error counter.

import type { Charge, Op } from "./counter_do";
import { cellKey, clickCell } from "./counter_do";
import { admitAnonymousShard, buildAcceptStatements, ledgerFor, type Ledger } from "./ledger";

/** The namespace the counter objects live in (wrangler binding COUNTER_DO). */
export type CounterBinding = DurableObjectNamespace;

export interface CounterLedgerEnv {
  DB: D1Database;
  ledger?: Ledger;
  DO_COUNTERS?: string;
  COUNTER_DO?: CounterBinding;
}

export type CountersMode = "off" | "on" | "invalid";

/** How long one object call may take before the admission is refused (ms). */
export const COUNTER_TIMEOUT_MS = 2000;
/** The object that holds the account-wide cells. Not a valid site id, so no site can collide with it. */
export const ACCOUNT_OBJECT = "~account";
const ORIGIN = "https://counters.invalid/op";

/** DO_COUNTERS: unset, "", "0" or "false" is off; "1" or "true" (any case) is on; anything else is invalid. */
export function doCountersMode(v: unknown): CountersMode {
  if (v === undefined || v === "") return "off";
  if (typeof v !== "string") return "invalid";
  const s = v.toLowerCase();
  if (s === "0" || s === "false") return "off";
  if (s === "1" || s === "true") return "on";
  return "invalid";
}

/** A ledger that refuses everything: used when DO_COUNTERS is on or invalid and no usable counter store exists. */
export function closedLedger(): Ledger {
  return {
    admitView: async () => false,
    admitClick: async () => false,
    clickDrop: async () => undefined,
    clickFunnel: async () => undefined,
    clickFailure: async () => undefined,
    anonymousCeilings: async () => false,
    reserveBudget: async () => false,
    claimGate: async () => ({ reserved: false, claimed: false }),
    claimMint: async () => false,
    refundBudget: async () => undefined,
    releaseBudget: async () => undefined,
  };
}

/**
 * The env the handlers run with. Off: the same object, no ledger, so every handler uses D1 as before. On:
 * the object ledger, or the closed ledger when the binding is missing. Invalid: the closed ledger. An
 * injected ledger is honored only when the switch is off.
 */
export function withCounterLedger<E extends CounterLedgerEnv>(env: E): E & { ledger?: Ledger } {
  const mode = doCountersMode(env.DO_COUNTERS);
  if (mode === "off") return env;
  const binding = env.COUNTER_DO;
  const ledger = mode === "on" && binding != null ? doLedger(env.DB, binding) : closedLedger();
  return { ...env, ledger };
}

interface CounterReply {
  ok: boolean;
  markedFirst?: boolean;
}

async function send(ns: CounterBinding, object: string, body: Op): Promise<CounterReply> {
  const stub = ns.get(ns.idFromName(object));
  const res = await stub.fetch(ORIGIN, { method: "POST", body: JSON.stringify(body) });
  if (!res.ok) throw new Error("counter refused");
  const data: unknown = await res.json();
  if (typeof data !== "object" || data === null) throw new Error("counter answer");
  const { ok, markedFirst } = data as Record<string, unknown>;
  if (typeof ok !== "boolean") throw new Error("counter answer");
  if (body.op === "click" && ok) {
    if (typeof markedFirst !== "boolean" || (markedFirst && body.marker === null)) throw new Error("counter answer");
    return { ok, markedFirst };
  }
  return { ok };
}

/** One object call with a deadline. Throws on any failure; callers turn that into a refusal. */
async function call(ns: CounterBinding, object: string, body: Op): Promise<CounterReply> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  const timeout = new Promise<never>((_, reject) => {
    timer = setTimeout(() => reject(new Error("counter timeout")), COUNTER_TIMEOUT_MS);
  });
  const sent = send(ns, object, body);
  sent.catch(() => undefined);
  try {
    return await Promise.race([sent, timeout]);
  } finally {
    clearTimeout(timer);
  }
}

interface Group {
  object: string;
  charges: Charge[];
}

interface Reservation {
  object: string;
  rid: string;
}

async function rollback(ns: CounterBinding, reservations: readonly Reservation[]): Promise<void> {
  await Promise.all(reservations.map(async ({ object, rid }) => {
    // A lost reply can mean the rollback committed. Retry once with the same ID.
    for (let attempt = 0; attempt < 2; attempt++) {
      try {
        await call(ns, object, { op: "rollback", rid });
        return;
      } catch {
        // If both calls fail, leave the stricter budget in place.
      }
    }
  }));
}

/** Keep the current ID on transport failure: the object may already have committed. */
async function chargeAll(ns: CounterBinding, groups: readonly Group[]): Promise<Reservation[] | null> {
  const done: Reservation[] = [];
  try {
    for (const { object, charges } of groups) {
      const rid = crypto.randomUUID();
      done.push({ object, rid });
      if (!(await call(ns, object, { op: "charge", rid, charges })).ok) {
        done.pop(); // Explicit refusal, no reservation.
        await rollback(ns, done);
        return null;
      }
    }
    return done;
  } catch {
    await rollback(ns, done);
    return null;
  }
}

const CLAIM_ONCE = "INSERT INTO token_claim (day, kind, id) VALUES (?1, ?2, ?3) ON CONFLICT (day, kind, id) DO NOTHING";

async function takeClaim(db: D1Database, claimKey: string, day: string): Promise<boolean> {
  const r = await db.prepare(CLAIM_ONCE).bind(day, claimKey.slice(0, 2), claimKey.slice(3)).run();
  return r.meta.changes === 1;
}

async function claimExists(db: D1Database, claimKey: string, day: string): Promise<boolean> {
  const row = await db.prepare("SELECT 1 AS x FROM token_claim WHERE day = ?1 AND kind = ?2 AND id = ?3").bind(day, claimKey.slice(0, 2), claimKey.slice(3)).first();
  return row !== null;
}

/** The ledger that keeps counters in the objects and every hash-bearing row in D1. */
export function doLedger(db: D1Database, ns: CounterBinding): Ledger {
  const d1 = ledgerFor(db);

  async function claimReserved(claimKey: string, day: string, reservations: readonly Reservation[]): Promise<boolean> {
    let claimed: boolean;
    try {
      claimed = await takeClaim(db, claimKey, day);
    } catch (error) {
      // A lost D1 response may hide a commit. Keep the charge unless absence is confirmed.
      try {
        if (!(await claimExists(db, claimKey, day))) await rollback(ns, reservations);
      } catch {
        // An inconclusive read must not replace the original error.
      }
      throw error;
    }
    if (!claimed) await rollback(ns, reservations);
    return claimed;
  }

  return {
    async admitView({ id, row, bot, admit, now }) {
      if (admit.claim !== null && (await claimExists(db, admit.claim.key, admit.claim.day))) return false;
      const day = new Date(now).toISOString().slice(0, 10);
      const hour = String(new Date(now).getUTCHours());
      const groups: Group[] = [
        { object: row.site, charges: [{ cell: cellKey("vb", row.site, day, hour, admit.cls), cost: 1, limit: admit.siteLimit }] },
        { object: ACCOUNT_OBJECT, charges: [{ cell: cellKey("va", day, hour, admit.cls), cost: 1, limit: admit.accountLimit }] },
      ];
      const reservations = await chargeAll(ns, groups);
      if (!reservations) return false;
      // A thrown batch can already have committed. Only a zero change count proves refusal.
      const { stmts, eventIdx } = buildAcceptStatements({ DB: db }, id, row, bot, admit, now, "reserved");
      const results = await db.batch(stmts);
      const changes = results[eventIdx].meta.changes;
      if (changes === 0) await rollback(ns, reservations);
      return changes === 1;
    },
    async admitClick(input) {
      const { site, day, cost, marker, hourSlot, laneSlot, lim, laneCap, claim } = input;
      if (claim !== undefined && (await claimExists(db, claim.claimKey, claim.day))) return false;
      const rid = crypto.randomUUID();
      const reservations = [{ object: site, rid }];
      let result: CounterReply;
      try {
        result = await call(ns, site, {
          op: "click", rid, site, day, cost, marker, hourSlot, laneSlot,
          hourSlice: lim.hourSlice, laneCap, share: lim.share, general: lim.general,
        });
      } catch {
        await rollback(ns, reservations);
        return false;
      }
      if (!result.ok) return false;
      if (claim === undefined) return true;
      return claimReserved(claim.claimKey, claim.day, reservations);
    },
    async clickDrop(site, day, cap) {
      try {
        await call(ns, site, { op: "bump", cell: clickCell(site, day, "drop", ""), cap });
      } catch {
        // The refusal stands; only the dropped count is lost.
      }
    },
    clickFunnel: (click) => d1.clickFunnel(click),
    clickFailure: () => d1.clickFailure(),
    async anonymousCeilings(input) {
      const { site, day, bucket, perSiteHourlyCeiling } = input;
      const hour = bucket.slice(-2);
      if (bucket !== `${site}~${hour}` || !/^(?:[01]\d|2[0-3])$/.test(hour)) return false;
      const groups = [{ object: site, charges: [{ cell: cellKey("ac", site, day, hour), cost: 1, limit: perSiteHourlyCeiling }] }];
      const reservations = await chargeAll(ns, groups);
      if (!reservations) return false;
      const stored = await admitAnonymousShard(db, input);
      if (stored === false) await rollback(ns, reservations);
      return stored;
    },
    async reserveBudget(key, day, lim) {
      if (lim <= 0) return false;
      return (await chargeAll(ns, [{ object: ACCOUNT_OBJECT, charges: [{ cell: cellKey("bu", key, day), cost: 1, limit: lim }] }])) !== null;
    },
    async claimGate(claimKey, claimDay, hour, limit) {
      const groups: Group[] = [{ object: ACCOUNT_OBJECT, charges: [{ cell: cellKey("bu", "route-gate", hour), cost: 1, limit }] }];
      const reservations = limit > 0 ? await chargeAll(ns, groups) : null;
      if (!reservations) return { reserved: false, claimed: false };
      const claimed = await claimReserved(claimKey, claimDay, reservations);
      return claimed ? { reserved: true, claimed } : { reserved: true, claimed, rollbackHandled: true };
    },
    async claimMint({ claimKey, day, budgetKey, hour, cap, site }) {
      if (await claimExists(db, claimKey, day)) return false;
      const groups: Group[] = [{ object: ACCOUNT_OBJECT, charges: [{ cell: cellKey("bu", budgetKey, hour), cost: 1, limit: cap }] }];
      if (site !== undefined) {
        const siteId = site.key.slice(3);
        groups.push({ object: siteId, charges: [{ cell: cellKey("ms", siteId, hour.slice(0, 10), hour.slice(11, 13)), cost: 1, limit: site.cap }] });
      }
      const reservations = await chargeAll(ns, groups);
      if (!reservations) return false;
      return claimReserved(claimKey, day, reservations);
    },
    async refundBudget(key, period) {
      try {
        await call(ns, ACCOUNT_OBJECT, { op: "refund", cells: [{ cell: cellKey("bu", key, period), cost: 1 }] });
      } catch {
        // The unit stays spent.
      }
    },
    async releaseBudget(key, period) {
      try {
        await call(ns, ACCOUNT_OBJECT, { op: "release", cell: cellKey("bu", key, period) });
      } catch {
        // Nothing more to do; the budget keeps its count.
      }
    },
  };
}
