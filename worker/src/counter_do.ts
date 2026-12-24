// SPDX-License-Identifier: Apache-2.0
//
// The hot counter object (issue #1216, docs/design/storage-architecture.md section 13.1).
//
// One object per site (plus one for account-wide cells) on the SQLite storage backend. It holds ONLY
// aggregate cells and short-lived rollback records keyed by random UUIDs. It never receives, stores or
// returns a client hash, an address, a lead id, a claim key or an anonymous shard key. The Worker-side
// adapter (doledger.ts) keeps every hash-bearing row in D1 and sends only (site, cell, delta, limit, random reservation ID).
// parseOp is strict on purpose: an unknown field, an unknown cell kind or a malformed part is refused with
// a 400, so a later change that tried to send more would fail loudly instead of storing it.
//
// WRITE PATH. Reservations and the cells they change commit together in SQLite. Publish those changes
// to memory only after commit. Other writes (bump, refund, release) coalesce for up to COALESCE_MS.
// The alarm prunes expired reservations, persists dirty cells and, once an hour (FLUSH_MS, a minute past the
// hour so the :05 cron sees closed hours), writes the accumulated deltas to D1 in batches of additive upserts
// (`n = n + excluded.n`). Once idle, the alarm wakes at the oldest cell's expiry to prune SQLite rows.
//
// FLUSH CONTRACT. A delta is cleared ONLY after the D1 batch that carried it succeeded, and only by the
// amount that batch carried, so a count that arrived while the batch was in flight is kept. A failed batch
// changes nothing in D1 (a D1 batch is one transaction) and the deltas stay in object storage; the next
// alarm retries after RETRY_MS. A batch that committed but whose answer was lost would be sent again and
// overcount, which is the safe direction for a budget (the object's own totals, not D1, decide admission).
//
// LOSS WINDOW. Up to COALESCE_MS of coalesced updates if the object is evicted before it persists. Counts are
// documented as approximate.

/** Persist dirty cells to object storage at most this often (ms). */
export const COALESCE_MS = 60_000;
/** Flush to D1 once an hour, a minute past the hour (ms). */
export const FLUSH_MS = 3_600_000;
export const FLUSH_DELAY_MS = 60_000;
/** After a failed D1 flush, try again after this long (ms). */
export const RETRY_MS = 300_000;
/** A cell with nothing left to flush and untouched this long is dropped (ms). */
export const KEEP_MS = 172_800_000;
/** Hard cap on live cells: past it a new cell is refused (fail closed) instead of growing storage. */
export const MAX_CELLS = 4096;
export const RESERVATION_MS = 600_000;
const TOMBSTONE = "TOMBSTONE"; // Active reservations always store a JSON array.
const RID = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;
const MAX_BODY = 8192;
const MAX_COUNT = 1_000_000_000;
const FLUSH_CHUNK = 50;

const SITE = /^[a-z0-9][a-z0-9-]{0,19}$/;
const DAY = /^\d{4}-[01]\d-[0-3]\d$/;
const HOUR = /^(?:[01]\d|2[0-3])$/;
const VIEW_HOUR = /^(?:[0-9]|1[0-9]|2[0-3])$/;
const CLASS = /^pv(?:v)?(?:bot)?$/;
const PERIOD = /^\d{4}-[01]\d-[0-3]\d(?:T(?:[01]\d|2[0-3]))?$/;

const UPSERT = new Map<string, string>([
  ["ac", "INSERT INTO anonymous_ceiling (site, day, n) VALUES (?1 || '~' || ?3, ?2, ?4) ON CONFLICT (site, day) DO UPDATE SET n = n + excluded.n"],
  ["vb", "INSERT INTO view_budget (site, day, hour, cls, n) VALUES (?1, ?2, CAST(?3 AS INTEGER), ?4, ?5) ON CONFLICT (site, day, hour, cls) DO UPDATE SET n = n + excluded.n"],
  ["va", "INSERT INTO view_budget_all (day, hour, cls, n) VALUES (?1, CAST(?2 AS INTEGER), ?3, ?4) ON CONFLICT (day, hour, cls) DO UPDATE SET n = n + excluded.n"],
  ["bu", "INSERT INTO budget_use (key, period, n) VALUES (?1, ?2, ?3) ON CONFLICT (key, period) DO UPDATE SET n = n + excluded.n"],
  ["ms", "INSERT INTO mint_site_hour (site, day, hour, n) VALUES (?1, ?2, CAST(?3 AS INTEGER), ?4) ON CONFLICT (site, day, hour) DO UPDATE SET n = n + excluded.n"],
  ["cc", "INSERT INTO click_ceiling (site, day, kind, slot, n) VALUES (?1, ?2, ?3, ?4, ?5) ON CONFLICT (site, day, kind, slot) DO UPDATE SET n = n + excluded.n"],
]);
/** A negative delta (a refund after an earlier flush) only lowers a row that already exists, never below 0. */
const DECREMENT = new Map<string, string>([
  ["ac", "UPDATE anonymous_ceiling SET n = MAX(n + ?4, 0) WHERE site = ?1 || '~' || ?3 AND day = ?2"],
  ["vb", "UPDATE view_budget SET n = MAX(n + ?5, 0) WHERE site = ?1 AND day = ?2 AND hour = CAST(?3 AS INTEGER) AND cls = ?4"],
  ["va", "UPDATE view_budget_all SET n = MAX(n + ?4, 0) WHERE day = ?1 AND hour = CAST(?2 AS INTEGER) AND cls = ?3"],
  ["bu", "UPDATE budget_use SET n = MAX(n + ?3, 0) WHERE key = ?1 AND period = ?2"],
  ["ms", "UPDATE mint_site_hour SET n = MAX(n + ?4, 0) WHERE site = ?1 AND day = ?2 AND hour = CAST(?3 AS INTEGER)"],
  ["cc", "UPDATE click_ceiling SET n = MAX(n + ?5, 0) WHERE site = ?1 AND day = ?2 AND kind = ?3 AND slot = ?4"],
]);

export interface Charge {
  cell: string;
  cost: number;
  limit: number;
}

/** The whole request vocabulary. Counters only. */
export type Op =
  | { op: "rollback"; rid: string }
  | { op: "charge"; rid: string; charges: Charge[] }
  | {
      op: "click";
      rid: string;
      site: string;
      day: string;
      cost: number;
      marker: string | null;
      hourSlot: string;
      laneSlot: string;
      hourSlice: number;
      laneCap: number;
      share: number;
      general: number;
    }
  | { op: "bump"; cell: string; cap: number }
  | { op: "refund"; cells: { cell: string; cost: number }[] }
  | { op: "release"; cell: string }
  | { op: "persist" }
  | { op: "flush" };

export interface CounterEnv {
  /** The analytics database the hourly flush writes to. Counters only ever go there. */
  DB?: D1Database;
}

interface Cell {
  total: number;
  pending: number;
  touched: number;
  dirty: boolean;
}

type CellRow = { cell: string; total: number; pending: number; touched: number };

/** `kind|part|part...`: the one spelling of a cell, used by the adapter and the object alike. */
export function cellKey(kind: string, ...parts: string[]): string {
  return [kind, ...parts].join("|");
}

export function validCell(cell: unknown): cell is string {
  if (typeof cell !== "string" || cell.length > 300) return false;
  const parts = cell.split("|");
  const [kind, a, b, c, d] = parts;
  if (kind === "bu") return parts.length === 3 && /^[a-z0-9_-]{1,64}$/.test(a) && PERIOD.test(b);
  if (kind === "va") return parts.length === 4 && DAY.test(a) && VIEW_HOUR.test(b) && CLASS.test(c);
  if (!SITE.test(a) || !DAY.test(b)) return false;
  if (kind === "ms" || kind === "ac") return parts.length === 4 && HOUR.test(c);
  if (parts.length !== 5) return false;
  if (kind === "vb") return VIEW_HOUR.test(c) && CLASS.test(d);
  if (kind !== "cc") return false;
  if (c === "day" || c === "drop") return d === "";
  if (c === "hour") return HOUR.test(d);
  if (c === "lane") return d === "v" || d === "u";
  return c === "first" && /^[a-z0-9][a-z0-9-]{0,39}$/.test(d);
}

function isCount(v: unknown, min: number): v is number {
  return typeof v === "number" && Number.isSafeInteger(v) && v >= min && v <= MAX_COUNT;
}

function isRecord(v: unknown): v is Record<string, unknown> {
  return typeof v === "object" && v !== null && !Array.isArray(v);
}

function exactly(o: Record<string, unknown>, keys: readonly string[]): boolean {
  const have = Object.keys(o).sort();
  const want = [...keys].sort();
  return have.length === want.length && have.every((k, i) => k === want[i]);
}

/** A strict parse: null for anything that is not exactly one known op with exactly its fields. */
export function parseOp(msg: unknown): Op | null {
  if (!isRecord(msg)) return null;
  const op = msg.op;
  if (op === "persist" || op === "flush") return exactly(msg, ["op"]) ? { op } : null;
  const rid = msg.rid;
  if (op === "rollback" || op === "charge" || op === "click") {
    if (typeof rid !== "string" || !RID.test(rid)) return null;
    if (op === "rollback") return exactly(msg, ["op", "rid"]) ? { op, rid } : null;
    if (op === "charge") {
      if (!exactly(msg, ["op", "rid", "charges"]) || !Array.isArray(msg.charges) || msg.charges.length < 1 || msg.charges.length > 4) return null;
      const charges: Charge[] = [];
      for (const c of msg.charges as unknown[]) {
        if (!isRecord(c) || !exactly(c, ["cell", "cost", "limit"]) || !validCell(c.cell) || !isCount(c.cost, 1) || !isCount(c.limit, 0)) return null;
        if (charges.some((x) => x.cell === c.cell)) return null;
        charges.push({ cell: c.cell, cost: c.cost, limit: c.limit });
      }
      return { op, rid, charges };
    }
    const keys = ["op", "rid", "site", "day", "cost", "marker", "hourSlot", "laneSlot", "hourSlice", "laneCap", "share", "general"];
    if (!exactly(msg, keys)) return null;
    const { site, day, cost, marker, hourSlot, laneSlot, hourSlice, laneCap, share, general } = msg;
    if (typeof site !== "string" || typeof day !== "string" || typeof hourSlot !== "string" || typeof laneSlot !== "string") return null;
    if (marker !== null && typeof marker !== "string") return null;
    if (!isCount(cost, 1) || !isCount(hourSlice, 0) || !isCount(laneCap, 0) || !isCount(share, 0) || !isCount(general, 0)) return null;
    const cells = [clickCell(site, day, "day", ""), clickCell(site, day, "hour", hourSlot), clickCell(site, day, "lane", laneSlot)];
    if (marker !== null) cells.push(clickCell(site, day, "first", marker));
    if (!cells.every(validCell)) return null;
    return { op, rid, site, day, cost, marker, hourSlot, laneSlot, hourSlice, laneCap, share, general };
  }
  if (op === "bump") {
    if (!exactly(msg, ["op", "cell", "cap"]) || !validCell(msg.cell) || !isCount(msg.cap, 0)) return null;
    return { op, cell: msg.cell, cap: msg.cap };
  }
  if (op === "release") {
    if (!exactly(msg, ["op", "cell"]) || !validCell(msg.cell)) return null;
    return { op, cell: msg.cell };
  }
  if (op === "refund") {
    if (!exactly(msg, ["op", "cells"]) || !Array.isArray(msg.cells) || msg.cells.length < 1 || msg.cells.length > 4) return null;
    const cells: { cell: string; cost: number }[] = [];
    for (const c of msg.cells as unknown[]) {
      if (!isRecord(c) || !exactly(c, ["cell", "cost"]) || !validCell(c.cell) || !isCount(c.cost, 1)) return null;
      if (cells.some((x) => x.cell === c.cell)) return null;
      cells.push({ cell: c.cell, cost: c.cost });
    }
    return { op, cells };
  }
  return null;
}

export function clickCell(site: string, day: string, kind: string, slot: string): string {
  return cellKey("cc", site, day, kind, slot);
}

function nextFlushTime(now: number): number {
  return (Math.floor(now / FLUSH_MS) + 1) * FLUSH_MS + FLUSH_DELAY_MS;
}

function reply(status: number, body: Record<string, unknown>): Response {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

export class CounterLedgerDO {
  private readonly cells = new Map<string, Cell>();
  private readonly sql: SqlStorage;
  private readonly state: DurableObjectState;
  private flushAfter = 0;
  private alarmAt: number | null = null;
  private dirty = false;
  private flushing = false;
  /** The clock and the database are public so a test can move time and break D1. Production never sets them. */
  clock: () => number = () => Date.now();
  d1: () => D1Database | undefined;

  constructor(state: DurableObjectState, env: CounterEnv) {
    this.state = state;
    this.sql = state.storage.sql;
    this.d1 = () => env.DB;
    this.sql.exec("CREATE TABLE IF NOT EXISTS cell (cell TEXT PRIMARY KEY, total INTEGER NOT NULL, pending INTEGER NOT NULL, touched INTEGER NOT NULL)");
    this.sql.exec("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value INTEGER NOT NULL)");
    this.sql.exec("CREATE TABLE IF NOT EXISTS reservations (rid TEXT PRIMARY KEY, expires_at INTEGER NOT NULL, deltas TEXT NOT NULL, marked_first INTEGER)");
    this.sql.exec("CREATE INDEX IF NOT EXISTS reservations_expiry ON reservations(expires_at)");
    for (const r of this.sql.exec<CellRow>("SELECT cell, total, pending, touched FROM cell").toArray()) {
      if (validCell(r.cell)) this.cells.set(r.cell, { total: r.total, pending: r.pending, touched: r.touched, dirty: false });
      else this.sql.exec("DELETE FROM cell WHERE cell = ?", r.cell);
    }
    const meta = this.sql.exec<{ value: number }>("SELECT value FROM meta WHERE key = 'flush_after'").toArray();
    this.flushAfter = meta[0]?.value ?? 0;
    void state.blockConcurrencyWhile(async () => {
      this.alarmAt = await state.storage.getAlarm();
    });
  }

  async fetch(request: Request): Promise<Response> {
    if (request.method !== "POST") return reply(405, { ok: false });
    let op: Op | null;
    try {
      const text = await request.text();
      if (text.length > MAX_BODY) return reply(413, { ok: false });
      op = parseOp(JSON.parse(text));
    } catch {
      return reply(400, { ok: false });
    }
    if (op === null) return reply(400, { ok: false });
    try {
      const result = await this.run(op);
      await this.arm();
      return reply(200, result);
    } catch {
      return reply(500, { ok: false });
    }
  }

  /** The alarm: persist what is dirty, flush to D1 when due, schedule the next one. */
  async alarm(): Promise<void> {
    this.alarmAt = null;
    const now = this.clock();
    if (this.dirty) this.persist(now);
    else this.prune(now);
    if (this.hasPending() && now >= this.flushAfter) await this.flushToD1(now);
    await this.arm();
  }

  private total(cell: string): number {
    return this.cells.get(cell)?.total ?? 0;
  }

  private hasPending(): boolean {
    for (const c of this.cells.values()) if (c.pending !== 0) return true;
    return false;
  }

  private add(cell: string, delta: number, now: number): void {
    let c = this.cells.get(cell);
    if (c === undefined) {
      c = { total: 0, pending: 0, touched: now, dirty: true };
      this.cells.set(cell, c);
    }
    const applied = Math.max(-c.total, delta);
    c.total += applied;
    c.pending += applied;
    c.touched = now;
    c.dirty = true;
    this.dirty = true;
    if (this.flushAfter === 0) this.flushAfter = nextFlushTime(now);
  }

  private prune(now: number): void {
    this.sql.exec("DELETE FROM reservations WHERE expires_at <= ?", now);
    for (const [key, c] of this.cells) {
      if (c.pending === 0 && c.touched <= now - KEEP_MS) {
        this.sql.exec("DELETE FROM cell WHERE cell = ?", key);
        this.cells.delete(key);
      }
    }
  }

  private writeCell(key: string, c: Cell): void {
    this.sql.exec(
      "INSERT INTO cell (cell, total, pending, touched) VALUES (?, ?, ?, ?) " +
        "ON CONFLICT (cell) DO UPDATE SET total = excluded.total, pending = excluded.pending, touched = excluded.touched",
      key, c.total, c.pending, c.touched,
    );
  }

  private writeFlushAfter(when: number): void {
    this.sql.exec("INSERT INTO meta (key, value) VALUES ('flush_after', ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value", when);
  }

  private persist(now: number): void {
    if (!this.dirty) return;
    this.state.storage.transactionSync(() => {
      for (const [key, c] of this.cells) {
        if (!c.dirty) continue;
        this.writeCell(key, c);
      }
      this.writeFlushAfter(this.flushAfter);
    });
    this.prune(now);
    for (const c of this.cells.values()) c.dirty = false;
    this.dirty = false;
  }

  private async arm(): Promise<void> {
    const now = this.clock();
    let want: number | null = this.dirty ? now + COALESCE_MS : null;
    if (this.hasPending()) want = want === null ? this.flushAfter : Math.min(want, this.flushAfter);
    const expiry = this.sql.exec<{ expiry: number | null }>("SELECT MIN(expires_at) AS expiry FROM reservations").one().expiry;
    if (expiry !== null) want = want === null ? expiry : Math.min(want, expiry);
    if (want === null) {
      if (this.cells.size === 0) return;
      let oldest = now;
      for (const c of this.cells.values()) oldest = Math.min(oldest, c.touched);
      want = Math.max(now, oldest + KEEP_MS);
    }
    if (this.alarmAt === null || this.alarmAt > want) {
      await this.state.storage.setAlarm(want);
      this.alarmAt = want;
    }
  }

  private reserveOrRollback(op: Extract<Op, { rid: string }>, now: number): Record<string, unknown> {
    // Prune before entering the transaction so a failed write cannot undo only the SQL deletions.
    if (this.cells.size + 4 > MAX_CELLS) this.prune(now);
    const staged = new Map<string, Cell>();
    const when = this.flushAfter || nextFlushTime(now);
    const result = this.state.storage.transactionSync(() => {
      this.sql.exec("DELETE FROM reservations WHERE expires_at <= ?", now);
      const prior = this.sql.exec<{ deltas: string; marked_first: number | null }>(
        "SELECT deltas, marked_first FROM reservations WHERE rid = ?", op.rid,
      ).toArray()[0];
      let deltas: { cell: string; cost: number }[];
      let markedFirst: boolean | undefined;
      if (prior?.deltas === TOMBSTONE) return { ok: op.op === "rollback" };
      if (op.op === "rollback") {
        // Cancellation can overtake the original request or precede a duplicate.
        this.sql.exec(
          "INSERT INTO reservations (rid, expires_at, deltas) VALUES (?, ?, ?) " +
            "ON CONFLICT (rid) DO UPDATE SET expires_at = excluded.expires_at, deltas = excluded.deltas, marked_first = NULL",
          op.rid, now + RESERVATION_MS, TOMBSTONE,
        );
        if (!prior) return { ok: true };
        deltas = JSON.parse(prior.deltas);
      } else {
        if (prior) return prior.marked_first === null ? { ok: true } : { ok: true, markedFirst: prior.marked_first === 1 };
        if (op.op === "charge") {
          for (const c of op.charges) if (this.total(c.cell) + c.cost > c.limit) return { ok: false };
          deltas = op.charges.map(({ cell, cost }) => ({ cell, cost }));
        } else {
          const day = clickCell(op.site, op.day, "day", "");
          const hour = clickCell(op.site, op.day, "hour", op.hourSlot);
          const lane = clickCell(op.site, op.day, "lane", op.laneSlot);
          const first = op.marker === null ? null : clickCell(op.site, op.day, "first", op.marker);
          markedFirst = first !== null && this.total(first) === 0;
          if (this.total(day) + op.cost > (markedFirst ? op.share : op.general)) return { ok: false };
          if (!markedFirst && (this.total(hour) + op.cost > op.hourSlice || this.total(lane) + op.cost > op.laneCap)) return { ok: false };
          deltas = [day, hour, lane].map((cell) => ({ cell, cost: op.cost }));
          // Every admission owns one reference, even when another click got the first-click allowance.
          if (first !== null) deltas.push({ cell: first, cost: 1 });
        }
        const fresh = deltas.filter((d) => !this.cells.has(d.cell)).length;
        if (this.cells.size + fresh > MAX_CELLS) return { ok: false };
        this.sql.exec("INSERT INTO reservations (rid, expires_at, deltas, marked_first) VALUES (?, ?, ?, ?)",
          op.rid, now + RESERVATION_MS, JSON.stringify(deltas), markedFirst === undefined ? null : Number(markedFirst));
      }
      for (const { cell, cost } of deltas) {
        const old = this.cells.get(cell);
        const total = old?.total ?? 0;
        const change = op.op === "rollback" ? -Math.min(total, cost) : cost;
        const next = { total: total + change, pending: (old?.pending ?? 0) + change, touched: now, dirty: false };
        this.writeCell(cell, next);
        staged.set(cell, next);
      }
      if (!this.flushAfter) this.writeFlushAfter(when);
      return markedFirst === undefined ? { ok: true } : { ok: true, markedFirst };
    });
    for (const [key, value] of staged) this.cells.set(key, value);
    if (staged.size) this.flushAfter = when;
    return result;
  }

  private async run(op: Op): Promise<Record<string, unknown>> {
    const now = this.clock();
    switch (op.op) {
      case "charge":
      case "click":
      case "rollback":
        return this.reserveOrRollback(op, now);
      case "bump": {
        if (!this.cells.has(op.cell) && this.cells.size >= MAX_CELLS) {
          this.prune(now);
          if (this.cells.size >= MAX_CELLS) return { ok: false };
        }
        if (this.total(op.cell) >= op.cap) return { ok: false };
        this.add(op.cell, 1, now);
        return { ok: true };
      }
      case "refund": {
        for (const c of op.cells) if (this.cells.has(c.cell)) this.add(c.cell, -c.cost, now);
        return { ok: true };
      }
      case "release": {
        const c = this.cells.get(op.cell);
        // What D1 holds is total minus pending; the pending that brings it to zero is its negative.
        if (c !== undefined && c.total !== 0) this.add(op.cell, -c.total, now);
        return { ok: true };
      }
      case "persist": {
        this.persist(now);
        return { ok: true };
      }
      case "flush": {
        this.persist(now);
        const ok = await this.flushToD1(now);
        let pending = 0;
        for (const c of this.cells.values()) if (c.pending !== 0) pending++;
        return { ok, pending };
      }
    }
  }

  private statement(db: D1Database, cell: string, n: number): D1PreparedStatement | null {
    const p = cell.split("|");
    const kind = p[0] ?? "";
    const sql = n > 0 ? UPSERT.get(kind) : DECREMENT.get(kind);
    if (sql === undefined) return null;
    return db.prepare(sql).bind(...p.slice(1), n);
  }

  /** Write the pending deltas to D1; clear each one only after its batch succeeded. True when nothing is left. */
  private async flushToD1(now: number): Promise<boolean> {
    if (this.flushing) return false;
    const db = this.d1();
    if (db === undefined) {
      this.flushAfter = now + RETRY_MS;
      this.dirty = true;
      return false;
    }
    const work: [string, number][] = [];
    for (const [key, c] of this.cells) if (c.pending !== 0) work.push([key, c.pending]);
    this.flushing = true;
    let failed = false;
    try {
      for (let i = 0; i < work.length; i += FLUSH_CHUNK) {
        const chunk = work.slice(i, i + FLUSH_CHUNK);
        const stmts: D1PreparedStatement[] = [];
        for (const [key, n] of chunk) {
          const s = this.statement(db, key, n);
          if (s !== null) stmts.push(s);
        }
        try {
          const results = await db.batch(stmts);
          if (results.length !== chunk.length || results.some((r) => !r.success)) {
            failed = true;
            break;
          }
        } catch {
          failed = true;
          break;
        }
        // Acknowledged: subtract exactly what this batch carried.
        for (const [key, n] of chunk) {
          const c = this.cells.get(key);
          if (c === undefined) continue;
          c.pending -= n;
          c.dirty = true;
        }
        this.dirty = true;
        this.persist(now);
      }
    } finally {
      this.flushing = false;
    }
    this.flushAfter = failed ? now + RETRY_MS : this.hasPending() ? nextFlushTime(now) : 0;
    this.dirty = true;
    this.persist(now);
    return !failed;
  }
}
