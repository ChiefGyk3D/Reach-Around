// SPDX-License-Identifier: Apache-2.0
// Measurement helper for issue #1212: wrap a D1 binding and count what each handler costs.
//
// What is counted (read from the D1 result `meta` the runtime returns):
//   queries        one per prepare(...).run/all/first/raw, one per batch(), one per exec() (the unit the
//                  platform meters: a batch is one query)
//   statements     statements inside batches plus single statements (what the engine executes)
//   rows_read      sum of meta.rows_read
//   rows_written   sum of meta.rows_written
// first() is run as all() so its meta is visible; the row handed back is the same one first() returns.
// raw() and exec() carry no meta in this runtime path; they are counted as queries and listed in
// `unmetered` so a figure is never silently low.
import { env as testEnv } from "cloudflare:workers";

export interface Tally {
  queries: number;
  statements: number;
  rows_read: number;
  rows_written: number;
  /** Queries whose result had no rows_read/rows_written to add (raw, exec, or meta missing the fields). */
  unmetered: number;
  /** One entry per statement in call order, for a per-statement breakdown. */
  trace: Array<{ sql: string; rows_read: number | null; rows_written: number | null }>;
}

export const emptyTally = (): Tally => ({ queries: 0, statements: 0, rows_read: 0, rows_written: 0, unmetered: 0, trace: [] });

type Meta = { rows_read?: unknown; rows_written?: unknown } | undefined;

function add(t: Tally, meta: Meta, sql: string): void {
  const r = meta?.rows_read;
  const w = meta?.rows_written;
  if (typeof r === "number" && typeof w === "number") {
    t.rows_read += r;
    t.rows_written += w;
    t.trace.push({ sql, rows_read: r, rows_written: w });
  } else {
    t.unmetered += 1;
    t.trace.push({ sql, rows_read: null, rows_written: null });
  }
}

const real = new WeakMap<object, D1PreparedStatement>();
const sqlOf = new WeakMap<object, string>();

function wrapStatement(st: D1PreparedStatement, t: Tally, sql: string): D1PreparedStatement {
  const w: Record<string, unknown> = {
    bind: (...a: unknown[]) => wrapStatement(st.bind(...a), t, sql),
    run: async () => {
      const r = await st.run();
      t.queries += 1;
      t.statements += 1;
      add(t, r.meta, sql);
      return r;
    },
    all: async () => {
      const r = await st.all();
      t.queries += 1;
      t.statements += 1;
      add(t, r.meta, sql);
      return r;
    },
    first: async (col?: string) => {
      const r = await st.all<Record<string, unknown>>();
      t.queries += 1;
      t.statements += 1;
      add(t, r.meta, sql);
      const row = r.results[0] ?? null;
      return col === undefined || row === null ? row : row[col];
    },
    raw: async (...a: unknown[]) => {
      const r = await (st.raw as (...x: unknown[]) => Promise<unknown>)(...a);
      t.queries += 1;
      t.statements += 1;
      t.unmetered += 1;
      t.trace.push({ sql, rows_read: null, rows_written: null });
      return r;
    },
  };
  real.set(w, st);
  sqlOf.set(w, sql);
  return w as unknown as D1PreparedStatement;
}

/** A D1Database that behaves like `db` and adds every query's cost to `tally`. */
export function countingDb(db: D1Database, tally: Tally): D1Database {
  return {
    prepare: (q: string) => wrapStatement(db.prepare(q), tally, q),
    batch: async (list: D1PreparedStatement[]) => {
      const out = await db.batch(list.map((s) => real.get(s) ?? s));
      tally.queries += 1;
      tally.statements += list.length;
      out.forEach((r, i) => add(tally, r.meta, sqlOf.get(list[i]!) ?? "?"));
      return out;
    },
    exec: async (q: string) => {
      const r = await db.exec(q);
      tally.queries += 1;
      tally.statements += 1;
      tally.unmetered += 1;
      tally.trace.push({ sql: q, rows_read: null, rows_written: null });
      return r;
    },
    dump: () => db.dump(),
    withSession: (c?: unknown) => (db as unknown as { withSession: (x?: unknown) => D1DatabaseSession }).withSession(c),
  } as unknown as D1Database;
}

/** Run `fn` with a counting copy of the test database and return what it cost. */
export async function measure<T>(fn: (db: D1Database) => Promise<T>, base: D1Database = testEnv.DB): Promise<{ value: T; cost: Tally }> {
  const cost = emptyTally();
  const value = await fn(countingDb(base, cost));
  return { value, cost };
}

/** Empty every application table (never the migration ledger or internal tables). */
export async function clearTables(db: D1Database = testEnv.DB): Promise<void> {
  const names = (await db.prepare("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' AND name NOT LIKE '_cf_%' AND name NOT LIKE 'd1_%' AND name <> 'db_identity'").all<{ name: string }>()).results;
  for (const n of names) await db.prepare(`DELETE FROM "${n.name}"`).run();
}

export type TableRow = { label: string } & Tally;
const rowsOut: TableRow[] = [];
export function record(label: string, cost: Tally): void {
  rowsOut.push({ label, ...cost });
}
export function printTable(): string {
  const head = "handler".padEnd(58) + "queries  stmts  rows_read  rows_written  unmetered";
  const body = rowsOut.map((r) => r.label.padEnd(58) + `${String(r.queries).padStart(7)}  ${String(r.statements).padStart(5)}  ${String(r.rows_read).padStart(9)}  ${String(r.rows_written).padStart(12)}  ${String(r.unmetered).padStart(9)}`);
  return [head, ...body].join("\n");
}

/** A per-statement breakdown, one line each, SQL shortened. */
export function traceLines(cost: Tally): string[] {
  return cost.trace.map((e, i) => `${i + 1}. read ${e.rows_read ?? "?"} written ${e.rows_written ?? "?"}  ${e.sql.replace(/\s+/g, " ").slice(0, 70)}`);
}
