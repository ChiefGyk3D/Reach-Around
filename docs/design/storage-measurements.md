# Storage measurements: D1 rows read and written per handler

Date: 2026-12-14. Issue: #1212 (Part of). Status: measured, pinned by a test.

This page records what each Worker handler costs in D1, measured by running the
real handlers against the local D1 in the Worker test suite. Issue #1223 updated the
page-view budget using the first-view measurement below.

## How it was measured

- Runtime: vitest 5.1.2 with `@cloudflare/vitest-plugin` 1.10.1, miniflare 5.20261127.1-beta, workerd
  1.20261127.1 (the local D1 is SQLite inside workerd). Nothing touched staging or Cloudflare.
- The local D1 does report `meta.rows_read` and `meta.rows_written` on every result (checked by the first test
  in the file), so these are the runtime's own counters, not an estimate. `rows_written` includes index entries,
  which is how D1 bills it.
- Helper: `worker/test/d1_measure.ts` wraps a D1 binding, counts queries (a batch is one, as the platform meters
  it) and statements, and sums the two row counters from each statement's `meta`. `first()` is run as `all()` so
  its meta is visible. Every figure below has `unmetered` 0, so no query was missed.
- Tests: `worker/test/d1_row_counts.test.ts` pins every number below as an exact expectation. A change that
  adds or removes a query or a row on these paths fails the test and has to update the number on purpose.
- Conditions: empty database before each case, the clock fixed at 2027-03-14T12:00:30Z (so day and hour keys do
  not move the figures), defaults (BEACON_MODE off, ANON_COUNTS off), fake rate limiters that always allow.
  Figures were identical over three consecutive runs.
- Command (from `worker/`): `npx vitest run test/d1_row_counts.test.ts --reporter=verbose` prints the table
  and a per-statement breakdown for the first view, repeat view, first click, mint and the cron.
- Caveat (inferred, not verified): this is the local simulator. Production D1 should report the same row
  counts for the same statements, but that was not checked against a live database.

## Results

Re-measured on the Worker schema baseline (#1213): rows read and the cron statement counts
moved with the new keys and indexes; rows written did not change for any case. The
coverage gap check (#1220) adds one read statement to the health tick and one to the
rollup, for two read statements per hourly run. Each gap hour confirmed by the rollup
writes one `analytics_coverage` row. The measured cases have no gaps, so the two
checks read two rows and add no writes. The guaranteed shared `token_claim` purge batch
(#1132) adds 1 query, 4 statements, 12 rows read when empty, and 0 rows written to each
hourly analytics cron run.

| Handler and case | queries | statements | rows_read | rows_written |
|---|---|---|---|---|
| View accepted, first view of the visitor | 1 | 6 | 5 | 9 |
| View accepted, repeat (same client, same hour) | 1 | 6 | 13 | 8 |
| View refused (hourly budget spent) | 1 | 6 | 3 | 0 |
| Click accepted, no sources, first of the link today | 3 | 8 | 8 | 8 |
| Click accepted, no sources, later click of the same link | 3 | 8 | 17 | 6 |
| Click accepted, sources configured, first of the link today | 3 | 9 | 11 | 9 |
| Click accepted, sources configured, later click of the same link | 3 | 9 | 25 | 8 |
| Click opted out (GPC or DNT), defaults | 0 | 0 | 0 | 0 |
| Click opted out (GPC), ANON_COUNTS=on and `?a=1`, first | 1 | 3 | 1 | 6 |
| Click opted out (GPC), ANON_COUNTS=on and `?a=1`, later | 1 | 3 | 2 | 3 |
| Beacon mint with proof of work, accepted | 2 | 4 | 1 | 3 |
| Beacon mint with proof of work, replayed proof (refused) | 1 | 1 | 1 | 0 |
| Cron hourly, idle database, analytics DB | 15 | 71 | 279 | 9 |
| Cron hourly, idle database, leads DB | 2 | 4 | 8 | 1 |
| Cron hourly, seeded closed day (30 views, 10 clicks), analytics DB | 18 | 96 | 1609 | 116 |
| Cron hourly, seeded closed day, leads DB | 2 | 4 | 8 | 1 |
| Cron hourly, next run on the already rolled day, analytics DB | 15 | 71 | 464 | 9 |

Notes on the cases:

- `rows_read` depends on how much is already in the tables (the repeat view reads more than the first because
  the first left rows behind). `rows_written` is the stable figure; use it for write budgets.
- At defaults a view is one batch of 6 statements: 4 `view_meta` budget and client-cap rows (1 row each), the event
  insert (4 rows: the row and its indexes), and the `visitor_seen` insert. The visitor row is written only the
  first time that visitor is seen in the day, so a repeat is 8, not 9.
- A refused view still runs the batch (it reads and writes nothing, but it is one query against the
  per-invocation query limit).
- A click is 3 queries: the write-ceiling admission batch (4 counter rows: the site charge, the hour charge, the lane
  charge and the link's first-of-day marker), the raw event insert (2 rows: the row and its `ts` index), and the funnel
  counter batch (3 statements: the capacity mark, the country counter and the new-cell budget). The first click of a link of the day
  writes the marker, so a later click is 2 rows lower. A configured source adds 1 row to a first click and 2 to a later one (measured 9 and 8 against 8 and 6).
- An opted-out click with defaults never touches D1. The 3-row figure (the planner's count) is the
  anonymous lane at `ANON_COUNTS=on` for a later click; the first one of a day costs 6.
- The mint writes 3 `counters` rows (the proof claim, the hourly cap and the per-site cap); a replay reads one row
  and writes nothing.
- The cron runs the analytics and the leads databases separately; the leads database is the second line of
  each pair. Even idle, the hourly run costs 15 queries and about 279 rows read (two `sqlite_master` scans
  read about 50 rows each) and writes 9 (the coverage row and the heartbeat). The seeded day adds the rollup
  and the purge: 116 rows written for 30 views, and 1609 rows read.

## Historical comparison at #1212

| Figure at #1212 | Where | Measured | Gap |
|---|---|---|---|
| 5.6 rows written per view | `docs/deploy.md:159`, `PV_WRITES_PER_VIEW` (28/5) in `worker/src/pvlimits.ts` | 9 for a visitor's first view, 8 for a repeat | measured is 43 percent to 61 percent higher |
| Click charge of 9 | `clickWriteCost` in `worker/src/clickceiling.ts` (4 + 2 + 1 + 1 + 1 at defaults, one more per source axis) | 8 first (no sources), 6 later; 9 first and 8 later with sources | the charge covers every measured click, with no margin for a click with sources at defaults (10 charged, 9 written) |
| Opted-out click 3 (planner) | planner | 0 by default; 3 later and 6 first with `ANON_COUNTS=on` | the planner's 3 holds only for a later anonymous click |
| View 7.5 (planner) | planner | 9 first, 8 repeat | the event insert writes 4 rows, not 3 |

Why the view is above the planner's 7.5: the event insert reports 4 rows written (the row plus its indexes),
where the planner counted 3, and `visitor_seen` is 1 row for a new visitor, 0 for a repeat.

## Page-view budget follow-up (#1223, model updated)

The model now reserves 9 rows for every accepted view, including repeats. At the
default one-site limit, 3,600 x 9 + 2,540 fixed writes = 34,940 writes a day.
With the beacon off, `assessDailyBudget` projects 390,839 of 1,600,000 writes
at defaults and 98,339 of 100,000 with the Free example's 7,500 click ceiling.

The additional cases in `worker/test/d1_row_counts.test.ts` compare the model
with the handler's `meta.rows_written` on a first visit. These are expected
counts pending a local D1 run. The daily projection also includes the fixed
reserve and one later deletion per verified enforce claim.

| Mode | Region writes per view | City writes per view | Daily region | Daily city |
|---|---:|---:|---:|---:|
| Off | 9 | 10 | 34,940 | 38,540 |
| Observe | 10 | 11 | 38,540 | 42,140 |
| Enforce, unverified / verified | 10 / 11 | 11 / 12 | 54,620 | 59,108 |

Observe and enforce add a lane counter. City adds a counter when a city is present.
A verified enforce view also inserts a claim. At one site the two enforce lanes
can accept 150 verified and 37 unverified views per hour. Minting is separate.

Production counts remain unverified. The original staging follow-up is still open.
