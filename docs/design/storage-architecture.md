<!-- SPDX-License-Identifier: Apache-2.0 -->
# Storage architecture: events, rollups, published JSON, snapshots

> **Status: design, owner decision of 2026-12-14 (no code yet).** Written for issue #753
> (epic #365) on 2026-11-24 and updated on 2026-12-14 (issue #1210). On 2026-12-14 the owner
> decided to build all five #753 items before cutover (option B): 1 Durable Object hot
> counters with an hourly D1 flush, 2 raw events to Analytics Engine with D1 keeping the
> rollups, 3 KV public stats and kit JSON, 4 collector snapshots in D1 plus R2 for large
> imports, 5 schema cleanup with a baseline reset. **Section 13 holds the current decision,
> the per-item design, the cost table, the cost gates and the slice list. Where sections 3
> to 6 and 10 to 12 disagree with section 13, section 13 wins**; those sections stay for the
> record and carry a banner where they are superseded. Nothing was built or created.
>
> **Marking.** Every claim about Cloudflare is marked **VERIFIED** (the vendor page was read,
> URL and read date `2026-11-24` given, the page's own "last updated" date shown when the page
> has one) or **INFERRED** (reasoned, not read or not tested). Nothing was tried against a live
> account. Every INFERRED item is collected in section 9. Prices change; the owner re-checks the
> pricing pages before approving any billable step.
>
> **Placeholders.** `example.com`, `links.example.com`. No real host, account, database or
> namespace id appears here.

## 0. Summary and recommendation

> **Updated 2026-12-14.** The list below is the 2026-11-24 recommendation. The owner decision
> of 2026-12-14 builds all five items before cutover and changes items 1 and 2; read
> section 13 first.

Nothing is in production, so the storage shape can change now. The recommendation:

1. **Raw events stay in D1** (revised 2026-11-24, superseding an earlier plan to move them to
   Analytics Engine). `view_events`, `click_events` and `kit_events` keep hour-rounded
   timestamps and the existing purge (7 days by default, held up to 3x until rolled up,
   maximum 90). Kit events stay with the lead and are deleted with it. A small `kit_daily`
   rollup is added for the public stats.
2. **Analytics Engine, if used at all, holds only counters that are safe in aggregate**:
   daily, floored, closed-list totals written by the hourly job at seal time, with no
   per-visitor or per-lead timing, no lead id, no visitor hash and no kit metric. It keeps
   exact timestamps for a fixed three months with no early delete, so nothing per event goes
   there. It is optional and off by default.
3. **Public stats and the public kit JSON are pre-rendered by the hourly job into a
   separate KV namespace** that holds nothing gated, and read through one new GET route.
4. **Collector snapshots move to two D1 databases**, one public and one owner-authorized, so
   the wall is a Worker binding and not a `WHERE` clause. Collectors stay in Python and write
   through an ingest route. R2 holds large raw imports; D1 holds their manifest.
5. **One schema convention** (STRICT, integer counts named `n`, WITHOUT ROWID on composite
   keys, one key shape, one rebuild pattern) applied by **resetting the Worker migrations to
   one baseline** while nothing is live, enforced by a migration lint in CI.

What needs the Workers Paid plan, exactly (section 8): the hourly job's CPU time (Free allows
10 ms per cron run, **VERIFIED**), and D1 writes at the configured click ceiling (already
refused on Free by `docs/deploy.md`). Analytics Engine, KV and R2 each have a Free allowance
that would cover this design's volumes; billing and any account change are the owner's step.

## 1. What exists today

| Piece | State (from `worker/src`, `worker/migrations`, `src/reach_around/store`) |
|---|---|
| Views | One atomic D1 batch per accepted view: budget counters, one `view_events` insert (4 writes including indexes), a `visitor_seen` row for a first human view. 9 base writes budgeted per view ([measurements](storage-measurements.md)) |
| Clicks | `click_events` row plus counter upserts into `click_src_daily`, `click_country_daily`, `click_landing_daily`, `click_hop_daily` |
| Kit events | `kit_events` row per unlock, view, verify, with `lead_id` (foreign key, cascades on lead delete), capped by `MAX_KIT_EVENTS`. Since #772 these rows live in the **leads database** (binding `LEADS_DB`), not the analytics database (`worker/leads-migrations/0001_leads.sql`); a `kit_daily` rollup therefore reads the leads database and writes the analytics database |
| Rollup | Hourly cron: lead purge, health, click purge, view purge, `rollupClosedDays` (raw rows to `view_daily`, `view_dim_daily`, `view_geo_daily`, `view_hour_daily`), click funnel seal and monthly roll. Sealing uses raw row ids (`max_id`) |
| Health coverage | For the last completed UTC hour, the health tick checks for raw `view_events` rows per site with a counter and no day seal. Only the day and hour key leave the probe. Both health and rollup recheck for raw rows and a seal when writing a gap. |
| Read path | None on the Worker. The owner runs fixed `SELECT`s, makes `export.json`, and `reach-around report` reads it (`docs/report.md`). The one stored-data route is `GET /e/live` |
| Kit KV | The `KIT` binding holds the gated page at `kit/v1`, served only with the unlock cookie |
| Snapshot store | Local SQLite (`src/reach_around/store/migrations/0001_core.sql`): `observations`, `runs`, `kv`, plus `click_daily`, `click_cursor`, `click_batches`, `click_dead_letters` (a pull of raw clicks from D1) |
| Migrations | Worker analytics chain: 19 files (0001, 0005 to 0011, 0013 to 0023; numbers 0002 to 0004 and 0012 are absent), rebuild by copy and rename in 0008 and 0016. Leads database chain `worker/leads-migrations`: 0001 and 0002 (the leads database exists, #772; 0020 and its twin 0002 write a `db_identity` row per database). Migrations 0019 to 0023: city counters, database identity, kit floor guard and its recreate, anonymous weekly counts. Store: checksummed runner, one transaction per file, `VACUUM INTO` backup |

Schema inconsistencies found while reading (the input to item 5):

- Only `0009`, `0013`, `0014` are `STRICT`. `0005` to `0008`, `0010`, `0011`, `0015` to `0017`
  are not, so text can land in a count column.
- `view_meta` stores counters as `TEXT` and the SQL casts them back (`CAST(value AS INTEGER)`).
- Count column names differ: `views`, `clicks`, `count`, `folded`, `value`, `uniques`.
  Lower bounds differ: `views >= 1`, `views >= 0`, `count >= 0`.
- Key shapes differ: `(site, day, day_tz, ...)` in the view tables, `(site, day, ...)` in
  the funnel, `(key, day)` in `counters`, `(day, day_tz, ...)` with no site in the store's
  `click_daily`. `day_tz` is always `'UTC'` in the Worker. The `site` CHECK has three
  variants (first-character rule or not; length 20 or 64).
- Composite keys on rowid tables: every store table (`observations` has a seven-column key),
  which keeps a second copy of the key in an implicit index.
- Rebuild migrations (0008, 0016) copy and rename with no row-count check and rely on a
  comment saying the file is atomic. The D1 migrations page does not say so (section 5.5).

## 2. Cloudflare facts used (read 2026-11-24)

| Fact | Value | Source, page date |
|---|---|---|
| Analytics Engine, write limits | 20 blobs, 20 doubles, 1 index per point; blobs total at most 16 KB per point; index at most 96 bytes; at most 250 points per invocation | VERIFIED, developers.cloudflare.com/analytics/analytics-engine/limits/ (2026-04-23) |
| Analytics Engine, retention | Stored for three months | VERIFIED, same page |
| Analytics Engine, pricing | Free: 100,000 points per day, 10,000 read queries per day. Paid: 10 million points per month, then $0.25 per million; 1 million queries per month, then $1.00 per million. The page says usage is not billed yet and billing starts "in the coming months" | VERIFIED, .../analytics-engine/pricing/ (2026-04-23) |
| Analytics Engine, write call | `writeDataPoint()` needs no `await`, returns at once, writes in the background; no confirmation to the Worker; the runtime adds a `timestamp`; the single index is the sampling key; high volume may be sampled and queries use `_sample_interval` | VERIFIED, .../get-started/ (2026-04-23) and .../sql-api/ (2026-10-02) |
| Analytics Engine, read | REST `POST /accounts/<id>/analytics_engine/sql` with an API token holding Account Analytics Read. The page does not mention a Worker binding for queries | VERIFIED, .../sql-api/ (2026-10-02) |
| KV limits | Free: 100,000 reads per day, 1,000 writes per day, 1 GB. Paid: no read or write cap. 1 write per second per key on both. Value at most 25 MiB, key at most 512 bytes | VERIFIED, developers.cloudflare.com/kv/platform/limits/ (2026-10-30) |
| KV pricing | Paid: 10 million reads per month then $0.50 per million; 1 million writes per month then $5.00 per million; 1 GB then $0.50 per GB-month | VERIFIED, .../kv/platform/pricing/ (2026-11-24) |
| KV consistency | Eventually consistent; other locations may take 60 seconds or more; default `cacheTtl` 60 s | VERIFIED, .../kv/concepts/how-kv-works/ (2026-04-21) |
| D1 limits | Free: 500 MB per database, 10 databases, 5 GB per account, 50 queries per invocation. Paid: 10 GB per database, 1,000 queries per invocation. Both: row or value at most 2 MB, statement at most 100 KB, 100 bound parameters. A `batch()` counts as one query toward the invocation limit | VERIFIED, .../d1/platform/limits/ (2026-11-20) |
| D1 pricing | Free: 5 million rows read and 100,000 rows written per day. Paid: 25 billion read and 50 million written per month included, then $0.001 per million read and $1.00 per million written; storage 5 GB then $0.75 per GB-month. An indexed write also writes one index row | VERIFIED, .../d1/platform/pricing/ (2026-10-30) |
| D1 Time Travel | Always on; 7 days retention on Free, 30 days on Paid | VERIFIED, .../d1/reference/time-travel/ (2026-11-20) |
| D1 migrations | Applied files are recorded in `d1_migrations`; the page says nothing about atomicity or rollback on failure, and advises `PRAGMA defer_foreign_keys = true` for key violations | VERIFIED (absence), .../d1/reference/migrations/ (2026-06-08) |
| D1 export | Blocks other requests while it runs; no virtual tables; page says nothing about `STRICT` | VERIFIED, .../d1/best-practices/import-export-data/ (2026-11-20) |
| Workers limits | Free: 10 ms CPU per request and per cron run, 5 cron triggers, 50 subrequests, 100,000 requests per day. Paid: 30 s default CPU for crons under one hour apart, up to 15 min for hourly or longer, 1,000 cron triggers, 10,000 subrequests | VERIFIED, .../workers/platform/limits/ (2026-11-19) |
| R2 free tier | 10 GB-month, 1 million Class A, 10 million Class B operations per month; egress free; Standard: $0.015 per GB-month, Class A $4.50 per million, Class B $0.36 per million. The page does not say whether a payment method is needed | VERIFIED, .../r2/pricing/ (2026-10-30) |
| R2 limits and lifecycle | Object up to 5 TiB; 1 write per second per key; lifecycle rules delete objects after N days (removal within about 24 hours of expiry), up to 1,000 rules per bucket | VERIFIED, .../r2/platform/limits/ (2026-10-30), .../r2/buckets/object-lifecycles/ (2026-10-26) |

## 3. Item 2: raw events stay in D1 with a short purge window; Analytics Engine for safe aggregate counters only

> **Superseded 2026-12-14 where it conflicts with section 13.2.** The owner decision builds
> the Analytics Engine path (it is no longer "optional, off by default") under the lead
> security rule in 13.2: points carry no identifying field. The `kit_daily` and
> reconciliation parts of this section stand.

> **Revised 2026-11-24 (owner decision, after a GDPR read).** An earlier draft of this section
> moved raw events to Analytics Engine as separate marginal points kept 90 days and dropped the
> raw tables. That design is **superseded**. Analytics Engine keeps exact timestamps for a fixed
> three months with no early delete (VERIFIED, section 2), which contradicts the 7-day promise
> on the privacy page, prevents erasure for three months, and lets exact kit-unlock times be
> matched to a lead's created time. Raw events therefore stay in D1 with hour-rounded
> timestamps and the existing purge. Analytics Engine is used, if at all, only for counters
> that are safe in aggregate (3.2).

### 3.1 Current state

At default settings, local D1 recorded 4 counter writes and 4 event writes including
indexes. The first view of a visitor's day adds 1 visitor row. The model reserves
9 writes per accepted view even though a repeat writes 8. Raw
rows are kept 7 days by default (`RAW_KEEP_DAYS`), held up to three times that long until
rolled up, ceiling 90 days; timestamps are rounded to the hour; no row ever holds an address,
user agent or referrer URL. Kit events carry `lead_id` and are deleted with the lead.

### 3.2 Target

**Raw events: unchanged in D1.** `view_events`, `click_events` and `kit_events` stay. They keep
their rules:

- Timestamps rounded to the hour; closed-vocabulary values only; no address, user agent,
  referrer URL, ASN or visitor hash in any row.
- Purge: 7 days by default, held up to 3x that until rolled up, hard maximum 90 days. The
  hourly job deletes rolled rows past the window.
- `kit_events.lead_id` keeps its foreign key and cascade, so a lead's kit events are deleted
  with the lead. Kit events never leave D1.
- The rollup keeps reading raw rows (`rollupClosedDays`, sealing by `max_id`). Item 1's
  counters feed the reconciliation in 3.7 and nothing else changes in the rollup path.

What this item still changes in D1:

- **`kit_daily` (new)**: per site, day and kind, a count with no lead id and no time finer
  than the day, written by the hourly job from `kit_events` before the raw rows are purged.
  The public stats (section 4) need 7 and 30 day kit totals, which outlast the raw window.
  Counts below `MIN_CELL` are folded as elsewhere.
- Schema cleanup of the raw tables follows item 5 (section 6), not a drop.

**Analytics Engine: aggregate counters only, optional, off by default.**

| Dataset | One point per | Blobs | Doubles | Index |
|---|---|---|---|---|
| `ra_counters` | site, closed UTC day and metric, written once by the hourly job when the day is sealed | `metric` (closed list) | `n` | `site` |

Rules:

- **Not written per event.** The Worker's request path never calls `writeDataPoint`. The hourly
  job writes the point from sealed D1 rollups, so the runtime timestamp is the job's run time
  and says nothing about when any visitor or lead acted.
- **Metric list is closed**: accepted views (human, bot), clicks, rejected requests by reason,
  budget trips. No page, source, country, city, browser, system, language, link id, lead id,
  visitor hash or kit metric of any kind. Kit events are never counted in Analytics Engine,
  because a small kit count on a given day can be matched to a lead.
- A point is written only for a cell at or above `MIN_CELL`; smaller cells are not written.
- Purpose: a 90-day trend and alert source that does not depend on the D1 purge. It is not
  an input to any rollup of record, and nothing in the product requires it. Setting
  `AE_COUNTERS = "1"` is an owner step.
- Anything that cannot be shown to be safe in aggregate stays in D1, where the purge window
  and the lead cascade apply.

### 3.3 Data flow

```text
visit -> Worker (checks, normalize, closed values)
           |-- one atomic D1 batch: budget counters, raw event row (hour-rounded),
           |   visitor_seen for a first human view (deleted at end of UTC day)
hourly cron -> lead purge, health, raw purge past the window,
           rollupClosedDays (raw rows -> view_daily, view_dim_daily, view_geo_daily,
           view_hour_daily; kit_events -> kit_daily), click funnel seal and monthly roll,
           PUB render (section 4)
           -> optional: when a day is sealed and AE_COUNTERS = "1",
              writeDataPoint for each closed metric at or above MIN_CELL
```

The existing guarantee is kept: no counter without its event row, because both are in one D1
batch.

### 3.4 Cloudflare limits and costs

- D1 writes per view stay at the figure in section 1 (9 base writes budgeted). The saving this item once
  claimed (raw row, index rows, purge deletes) is not taken. Item 1's hot counters are the
  lever for D1 write volume.
- D1 storage: raw rows are bounded by the purge window. At the configured ceilings (views 600
  per hour, clicks `CLICK_DAILY_WRITE_CEILING` 300,000 a day) the seven-day raw tables stay far
  under 500 MB per database on Free (VERIFIED limit; INFERRED arithmetic); the 3x hold and the
  90 day maximum are the upper bound the owner can see in the coverage report.
- Analytics Engine, if enabled: at most a few dozen points per site-day (closed metric list),
  so a few thousand points a month, far under the Free 100,000 a day and the Paid 10 million
  included. Queries: one dashboard or alert read at most a few times a day.
- The page says Analytics Engine is not billed yet. Treat any cost line as a forecast.
- A read token is needed only if the owner reads the counters back: API token, Account
  Analytics Read, stored as a rotated a/b pair, dev first. It reads every dataset of the
  account (INFERRED: the permission pages show no narrower scope). Not needed while
  `AE_COUNTERS` is off.

### 3.5 Migration plan with rollback

1. Nothing moves. The raw tables stay in the baseline reset (section 6) in their cleaned shape.
2. Add `kit_daily` and the hourly step that fills it, ahead of the first raw purge that needs it.
   Backfill from the raw kit rows still in the window.
3. Optional: add the `ra_counters` binding and the sealed-day writer behind `AE_COUNTERS = "0"`;
   turn it on for the test deployment first.

Rollback: set `AE_COUNTERS = "0"` (the existing variable pattern for kill switches). Counters
already written expire on Cloudflare's three-month schedule and carry nothing that identifies
a visitor or lead. `kit_daily` is derived data; dropping it needs a baseline change only.

### 3.6 Privacy impact

| Rule | Before | After |
|---|---|---|
| No raw IP, user agent, referrer URL, ASN | Not stored | Unchanged |
| Daily hashed visitor, deleted at end of UTC day | `visitor_seen` | Unchanged; the hash never leaves it |
| Raw retention | 7 days default, held up to 3x until rolled up, ceiling 90 | Unchanged |
| Raw timestamp | Rounded to the hour | Unchanged |
| Joint rows (city with browser with language) | Existing for the raw window only | Unchanged; the marginal rollups stay the long-lived form |
| `lead_id` beside a kit event | Present, cascade delete | Unchanged; kit events are deleted with the lead |
| Deletion on request | Raw window plus lead cascade | Unchanged; nothing about a visitor or lead sits in a store that cannot delete early |
| Backups | Time Travel keeps raw rows 7 or 30 days | Unchanged |
| Aggregate counters in Analytics Engine | None | Optional: daily, closed list, floored, written at seal time, kept three months. Nothing per visitor or lead, no kit metric |

The privacy page and the threat model gain one line each, only if `AE_COUNTERS` is enabled
(the `analytics-design.md` rule that the privacy text moves with the code applies): the
counter list, the three-month retention and the fact that it is aggregate. If it stays off,
no privacy text changes.

### 3.7 Test strategy

- Retention tests: raw rows older than the window and rolled are deleted; unrolled rows are
  held to 3x and never past the 90-day maximum; a lead delete cascades to its kit events.
- `kit_daily` tests: counts equal the raw kit rows for a day, no `lead_id` column, floor
  applied, backfill idempotent, the day's row exists before the raw purge removes its rows.
- Writer tests for the optional counters, with a fake dataset binding: the writer is called
  only from the cron path (a test asserts the request path has no binding), blob list is the
  closed metric list, no field outside it, cells under `MIN_CELL` are not written, kit metrics
  never appear, a sentinel test that no lead id, hash, address, source or geography value
  reaches any point.
- Reconciliation: the hourly accepted-view counter (item 1) against the raw rows counted by the
  rollup, stored in `view_rollup_log.raw_views` and shown as coverage; a gap beyond a
  threshold sets a health flag in `analytics_coverage` terms.
- Migration test: apply the baseline to a seeded database, assert the raw tables and
  `kit_daily` exist and the rollups are byte-identical to the chain's.

### 3.8 Risks

| Risk | Mitigation |
|---|---|
| D1 write volume stays high (9 base writes budgeted per view) | Item 1 hot counters; configured ceilings; Paid plan (section 8) |
| Raw rows held up to 90 days if rollup stalls | Existing coverage report and health alert; the hold is bounded and visible; privacy text already states the ceiling |
| A counter point is later made finer (hourly, per source) and becomes identifying | Closed metric list in a TypeScript constant and a test; adversarial review of any change to it; no per-event writes |
| Counters of a small day matched to a person | `MIN_CELL` floor, daily granularity, no kit metric |
| REST query token is account-wide read | Optional; secret in the secret manager, rotated pair, never in argv or logs |
| Three-month Analytics Engine retention cannot be shortened | Only aggregate, floored, daily counters are written, so nothing needs an early delete |

## 4. Item 3: pre-rendered public stats and kit JSON in KV

> **Historical baseline (2026-12-14).** The build order stands (13.3). For #1248,
> section 4A supersedes the earlier field, ranking, suppression and publication
> rules throughout section 4. These revisions are lead proposals awaiting
> owner acceptance.

### 4.1 State at the original design date

The Worker never returns stored data except `GET /e/live`, and `analytics-design.md` lists "a
public stats endpoint" as out of scope. The only KV in use is `LIVE_KV` (live state) and
`KIT` (the gated page at `kit/v1`, behind the unlock cookie). The public site gets its numbers
at build time from the numbers file and the kit build reads `public_projection`
(`docs/kit.md`, "The wall between the two").

### 4.2 Target

A new KV namespace `PUB`, separate from `KIT` and `LIVE_KV`, holding only values safe for
anyone:

| Key | Content |
|---|---|
| `v1/stats/<site>.json` | Likely-human totals and configured labels in fixed order for approved presets, with `as_of` and coverage (4A) |
| `v1/kit/public.json` | Public kit projection using the same released values (4A) |
| `v1/snapshots/public.json` | Approved public collector numbers (4A and 5) |

- After rollup, the hourly job checks coverage and the launch gate in 4A.
  Write only when the rounded content or policy digest changes.
- One route, `GET /e/stats/<site>` (and `/e/kit.json`), reads `PUB` only. Fixed method, fixed
  path allowlist (the site id must be a configured site), `Cache-Control: public, max-age=300`,
  `X-Content-Type-Options: nosniff`, no CORS header by default, every other path keeps the
  usual empty 204. Reuse the `live.ts` pattern: kill switch first, no KV call for an
  unknown site.
- The gated kit stays in `KIT` and behind the cookie. The wall is the binding: the route's
  handler type does not include `KIT`, and a test asserts that the public handler's env
  object has no gated binding and that no key of `PUB` appears in the gated store.
- The gated kit JSON (if any) stays in `KIT` under its own keys.

### 4.3 Data flow

```text
hourly cron: sealed D1 cells -> 4A checks and rounding -> compare content and policy -> PUB.put
visitor/site JS -> GET /e/stats/<site> -> edge cache -> Worker -> PUB.get (cacheTtl) -> JSON
instance deploy -> PUB.put v1/kit/public.json (build artifact, owner-approved deploy)
```

### 4.4 Limits and costs

- Writes: 8 sites at most, 3 keys each, at most 24 hourly writes each, 576 a day at the
  absolute worst, under the Free 1,000 writes a day (VERIFIED limit). One write per second per
  key is never reached by an hourly job.
- Reads: public traffic times `Cache-Control` hit rate. KV Paid reads are $0.50 per million
  after 10 million. Free allows 100,000 a day, and Free Workers also cap total requests at
  100,000 a day (VERIFIED), so a public route on Free shares that cap with the whole site's
  `/e/*` traffic. Size the body for all configured labels across all presets
  (4A), including zeros. Reject oversized configurations before launch.
  Keep each value below 25 MiB without truncating or ranking labels.
- Freshness: KV can lag 60 seconds or more across locations (VERIFIED), plus the hourly
  refresh. The JSON carries `as_of`; consumers show "as of".
- Free vs Paid: fits Free by volume; the route's CPU and the cap sharing make Paid the safe
  choice (section 8).

### 4.5 Migration plan with rollback

1. Create `PUB` (owner step, billable on Paid only above free amounts, shown first), add the
   binding and the renderer, deploy with the route off (`STATS_KILL = "1"`, same rules as the
   other kill switches).
2. Compare offline renders against the shared section 4A fixtures (4.7).
3. Require the section 4A launch gate before enabling public presets or publishing
   on any host. Link the site build only after the privacy text lists the route.

Rollback: set `STATS_KILL`; the route returns the empty 204. Delete the namespace if the
feature is dropped. No D1 data depends on it.

### 4.6 Privacy impact

Serve only the section 4A release. Keep labels in configuration order even when
their displayed value is zero. Exclude ranked lists, folded remainders and raw
cells. Document the public route and residual inference risk in the privacy page
and threat model. Keep the gated store separate (4.2).

### 4.7 Test strategy

- Use the shared section 4A fixtures for audience thresholds, rounding, fixed
  label order and independent totals. Exercise the full path from raw views to
  public JSON. The report's fold logic is not the public reference.
- Route tests: unknown site, wrong method, oversize URL, kill switch, missing binding (all the
  empty 204), headers on the success body, no cookie handling.
- Wall test: a gated sentinel string written to `KIT` never appears in any `PUB` body or in
  the route's output; `PUB` keys are a closed list.
- Staleness test: `as_of` older than a limit is served with a degraded flag.

### 4.8 Risks

| Risk | Mitigation |
|---|---|
| Disclosure rules diverge between languages | Compare the same section 4A fixtures in Python and TypeScript |
| Public exposure of low counts on a small site | Apply the audience floor, rounding and launch gate in section 4A |
| Stale or missing JSON looks like zero | `as_of` and `coverage` fields; a gap is never rendered as 0 (the report's existing rule) |
| Route becomes a request sink on Free | Edge cache, kill switch, Paid plan |
| KV propagation delay | Documented; `as_of` |

## 4A. Two-tier analytics: the owner's single pane and the vendor media kit

**Owner's words, 2026-12-16.** The goal is "ONE SINGLE PANE OF VISIBILITY"
for the owner. "A media kit for vendors they dont need deep detailed numbers".
"I do not want to type any values." "It's private we can pull the data, some
of these dashboards are just for me." Follower counts "IS PUBLIC DATA".
Everything else in this section that is not quoted from the owner is a lead
proposal awaiting the owner's choice.

For #1248, this proposal replaces the historical top-five lists in sections
11 and 12 (item 4) and the monthly publication rule in #1218. It does not
record owner acceptance of either change.

**Cost gates (13.7).** Before either create, show the owner the plan, price
and removal steps and wait for approval.

- **G4** covers the `PUB` KV namespace (#1218).
- **G5** covers the first write creating `ra_events` and the rotated a/b pair
  of read-only Account Analytics Read tokens (#1217). Check Access plan
  coverage before enabling login. Neither gate authorizes additional spending.

### Private owner dashboard (the single pane)

One page shows every source the owner has authorized, side by side: link-page
views and clicks (below), and platform data from each collector (YouTube Data
and Analytics, Twitch, Instagram and Meta, TikTok, Bluesky, Mastodon, GitHub,
Discord, Matrix), with the same date-range picker. Platform terms that limit
public display do not limit this view, because nothing in it is shared; their
storage limits still apply (YouTube Authorized Data 30 days until approval,
Twitch per section VI of its agreement). Each panel says where its numbers
came from and when they were fetched.

The Worker has no owner or admin login. Its dispatcher
(`worker/src/index.ts:106-111`) sends kit visitors to a gate whose session
check authorizes leads (`worker/src/kit/session.ts:3-9`). A sponsor with an
unlock cookie must never gain owner access.

Put Cloudflare Access in front of one route, `/owner/analytics`, for both
the page and its queries. Allow only the owner identity and verify the signed
Access assertion, issuer, audience and expiration on every request. Deny
missing or invalid assertions even on direct requests. This avoids maintaining
a second login system but makes dashboard availability depend on Access and
the identity provider. Keep responses private with `Cache-Control: no-store`.

Offer any date range (including last week and last month) and any recorded
dimension. The server maps selections to fixed SQL templates for the Analytics
Engine SQL API, scoped to `ra_events`, site and a half-open UTC event-hour
range. Use the hour blob because the runtime timestamp dates the export.
Keep the G5 pair in Doppler, dev first, injected only into the private reader.
The scope may cover every account dataset (13.2), so accept no client SQL
and keep tokens out of the repo, browser and logs. The reader has no `PUB`
binding. Its results never feed the public renderer.

**Exactness requires a second source.** Sum `n` for one marginal at a time.
Counting points counts hour cells. Section 13.2 folds or drops small cells,
permits sampling and lost writes, retains three months and excludes kit data.
Show unrounded, exact D1 rollup counts where coverage and grain support the
selection. Use Analytics Engine for drill-down and label a breakdown exact
only when verified against matching complete D1 cells. Label estimates and
partial periods explicitly. Show unavailable for missing history or dimensions
(including device until exported). Exact arbitrary breakdowns from Analytics
Engine alone would require changing 13.2. Never reconstruct suppressed rows.

### Vendor media kit

The lead proposes using the Beacons media kit as a baseline,
"improved in every way possible allowed", plus every platform the owner
is on. The Beacons field list is the parity checklist in
`docs/research/beacons-parity.md` (requirement A); the dated private snapshot
of the live Beacons kit is kept in the owner's private instance, not here.
That covers the public header and follower chips, and behind the email gate
the partner list, case studies, rates card and per-platform 30-day analytics
tabs with audience demographics and recent posts. The kit's public, gated and
PDF outputs reuse the same released values and follow the rules below.

### Preserve configured labels before publication

**Current path.** In `worker/src/viewrollup.ts`, `coreSql` ranks sources,
folds small cells into `other` or `ZZ` and caps rows in `view_daily`.
`dimSql` keeps at most `DIM_TOP` named values per dimension in
`view_dim_daily` and folds small or excess values into `other`.
In `worker/src/stats.ts`, `monthStats` reads countries and sources from
`view_daily`, applies `floorCells` and takes up to five shown rows per list.
`renderStats` targets the previous closed UTC month and skips a site with
that period or a newer one already in KV. Changing the final sort cannot
recover labels lost upstream.

**Lead proposal.** Bind each site's ordered list of approved labels per
dimension to the policy digest. Validate campaign labels against the site's
effective allowlist and distinguish source kinds. Reject unsupported labels
before activation. Use a separate private D1 rollup for publication inputs.

1. In `readDay`, aggregate directly from the same site and UTC day of
   `view_events` before any ranking, folding, row caps or reduced-mode
   limits. Filter to `bot_class = 'h'`. Group each dimension separately
   (country, source or another configured dimension). Start with the full
   configured list and left join the groups so absent labels get zero
   views and zero audience. Count the whole cohort separately, including
   unlisted traffic. Never create an `other` bucket for publication.
2. For each site, day, policy, dimension and label, retain the raw view
   count and the count of rows with `first = 1`, even below the floor.
   Keep both counts for the independent total too. The daily visitor flag
   gives a lower bound on distinct visitors to a label. A visitor first
   seen under A and later under B contributes a view to both but audience
   credit only to A. No visitor hash joins to the events.
3. In `writeDay`, replace the cells and their coverage marker with the
   day's checkpoint in the same guarded transaction, including on late
   rerolls. Require complete coverage for the exact configured list on
   every day in the preset. If a day was dropped, a label is missing or
   history cannot be rebuilt from complete raw rows, withhold the affected
   release. Missing evidence must never become a measured zero.
4. For each label and total, sum daily views and take the maximum daily
   audience bound. Apply the disclosure rule below once per window and
   emit every configured label in fixed order. Never use the ranked
   tables, `floorCells` or a top-five slice for this path.

### Disclosure rule and subtraction

1. **Use one base.** Set the public floor `b` to the highest required site
   floor across the release, at least 5. Use it across sites, metrics,
   windows, renders and formats. Bind the rule, base and the public
   metric set to the policy digest in `worker/src/public.ts`. Changing bases
   requires a new disclosure review since readers can retain old releases.
2. **Count people first.** For each cell, including each total, use the
   maximum daily unique count within the window as a lower bound on
   distinct people as in #1218. Daily codes reset, so summing across days
   can count a returning visitor repeatedly. For kit views count distinct
   lead IDs inside the separated leads database. #1218 checks clicks
   against the view audience and click volume. Neither proves distinct
   clickers. Withhold clicks and any platform metric without its own
   audience proof across the entire release.
3. **Round down once.** For raw count `n`, publish `R(n) = b * floor(n / b)`
   when the person bound reaches `b`. Otherwise publish 0, even for large
   `n`. Absent cells, counts below `b` and cells below the person floor
   all show the same numeric zero with no flag or change in position.
   Rounding down never overstates reach. Omit exact shares, rates and
   unrounded companion counts.
4. **Evaluate totals independently.** Apply the same rule to the whole
   cohort using its own audience and raw count. With `b = 5`, eligible
   rows of 19 and 14 display 15 and 10. With 8 unlisted events the total
   of 41 displays 40. The gap of 15 includes rounding losses and cannot
   be labeled as the unlisted count.

**One value across public outputs.** The stats body, `v1/kit/public.json`,
the public snapshot JSON `v1/snapshots/public.json` (item 4, section 5),
public kit page and public PDF must reuse the same released value for
the same metric, cohort and period from the same sealed snapshot. If
alignment is impossible, keep the count in only one output. An exact 6
beside a rounded 5 would expose the remainder of 1.

**Snapshots follow the same rule.** The item 4 renderer that writes
`v1/snapshots/public.json` from the public snapshot database (section 5)
applies the person gate and the round-down to every count a reader could
compare with another public output, drops any count with no audience proof,
and runs the platform allowlist check on every observation and every input
to a derived value before its `PUB` write; a blocked, unknown or unapproved
source fails the snapshot build. Its golden vectors are the shared set.

Change `public_projection` in `src/reach_around/config/kit.py` to apply
the same audience and rounding rule as the Worker before serialization
or rendering. Replace comparable values in both `metrics` and `measures`.
Apply the rule independently to comparable totals, including `unified_total`,
or omit them if their inputs or audience cannot be verified. Check summaries
and imported history for exact copies too. Build the public JSON, page
and PDF solely from the approved projection. Do not ship public stats
until the kit projection follows this rule and both implementations pass
the same JSON golden vectors.

An allowed platform's point-in-time follower count may stay exact only
when it counts distinct follower accounts, has no comparable stats count
and cannot be combined with other releases to recover one. It measures
account membership outside the site's event windows. If stats also show
that count, the shared rule applies. The person floor and platform terms
still apply to exempt counts.

**What subtraction proves.** Every comparable published value, including
a gated zero, is a multiple of `b`. Any pair differs by zero or at least
`b` in absolute value across fields, formats, renders and successive hourly bodies. At `b = 5`, 29
views display 25 and 31 clicks display 30. If the next hourly run moves
views to 30, it displays 30.
A difference between overlapping groups need not count a distinct group
of people.

**Residual risk.** With fixed configuration and coverage, only displayed
bucket transitions signal count changes. For two audience-eligible counts
each raw value lies in `[R, R + b - 1]`, so a displayed difference `D`
bounds the true signed difference by `D ± (b - 1)`. At base 5, five can
mean one through nine and zero can hide a change of four in either
direction. This error bound does not apply to a zero imposed by the person
floor. Crossing that floor can expose a jump of several buckets. If an
observer knows at most one event arrived and none left, the jump from
29 to 30 reveals that event. Multiple releases can narrow the interval.
The guarantee covers pairwise display arithmetic only. It cannot promise
anonymity or prevent inference with outside knowledge or retained legacy
exact figures.

**Launch gate (lead proposal, acceptance pending).** Keep public presets
disabled and block publication of their values in every format until the
owner explicitly accepts the one-event bucket-step inference risk. Record
the dated decision, covered presets and policy digest in #1248. Both
enablement and publication must check for matching acceptance. Silence,
a missing record or a decision for a different policy leaves both blocked.

### Publication budget

Write the public stats as one `v1/stats/<site>.json` per site.
Compare the rounded content and policy digest hourly. Write only on change,
using window boundaries for `as_of` so an idle run causes no churn. Replace
the single monthly freshness check with coverage and next-close
checks. Keep the digest check, kill switch and `PUB`-only reader. Section
4.4 budgets 8 sites times 24 runs, or 192 stats writes per day. Even three
keys per site cost at most 576 writes per day against Free's 1,000, well
within one write per second per key. Five separate stats keys alone could
use 960. Keep each body below 25 MiB and account for the shared 100,000
daily Free Worker requests, 100,000 Free KV reads and possible KV lag of
60 seconds or more.

### Platform terms

No platform metric appears in the public kit until the lead
fills its entire row from dated vendor pages and the terms allow the proposed
display, caching, aggregation and attribution. The audience rule still applies.

| Platform | Public display | Condition | Cache limit | Aggregation rule | Attribution | Source URL | Date |
|---|---|---|---|---|---|---|---|
| YouTube | Public Data API statistics: yes. Analytics API (Authorized Data): not established | Analytics API needs user authorization (Developer Policies III.D.2); no sentence permits or bans showing it publicly. Aggregated Authorized Data must be viewable only by the content owner (III.E.2.a). Public tier uses Data API public statistics only; Analytics data stays in Tier 1 | Authorized Data: delete or refresh within 30 days (III.E.4.c); public statistics: no more than 30 days (III.E.4.b); show the most current data (III.E.4.f) | Own sums and ratios allowed if they add unique value and are labeled as distinct (Derived Metrics Policy); no cross-platform total that includes Authorized Data | Yes: make clear YouTube is the source (III.F.2.a) and follow the YouTube Branding Guidelines (API ToS 10.3) | developers.google.com/youtube/terms/developer-policies; /developer-policies-guide; /derived-metrics-policy; /api-services-terms-of-service | 2026-12-15 |
| Twitch | Yes for the owner's own counts that Twitch shows publicly (followers); no for data only the owner sees | Section VI limits use and sharing of "Twitch Data", aimed at data about Twitch end users; here the owner is the end user, authorized the fetch, and the count is already public on the channel page (lead's reading, not legal advice) | "cache such information for only a twenty-four hour time period" unless authorized or you "control the rights"; refresh the count daily | Not a total of other people's data | "a clear path to the source": link the channel | legal.twitch.com/legal/developer-agreement/ (last modified 2024-12-04, read in a rendering browser) | 2026-12-16 |
| TikTok | Not established: blocked | TikTok Information is for End Users on a personal, non-sublicensable basis, used only to develop and support the application (Developer Terms II.1); no rule on public display found; follower and view stat scopes not confirmed | No duration found; delete on termination (VI) | No general rule; no distribution, licensing or syndication (III.3(a)) | No stats attribution clause; no implied endorsement (III.3(o)) | tiktok.com/legal/page/global/tik-tok-developer-terms-of-service/en; developers.tiktok.com/doc/display-api-overview | 2026-12-15 |
| Instagram and Meta | Not established for insights: blocked | Platform Data only for purposes permitted in the Developer Docs (Platform Terms 3.a.viii); sharing only per the Terms (3.c); no sentence allows or bans public display of the owner's insights | Delete when no longer needed (3.d.i.2.a); aggregated or de-identified data exempt from deletion (3.d.i.2.d); Meta keeps insights up to 90 days | Aggregated or derived data is still Platform Data (12.l) | No stats attribution rule found | developers.facebook.com/terms; /devpolicy; /docs/instagram-platform/insights | 2026-12-15 |
| Bluesky | Yes (public data) | Public profile counts from the public API; no terms found that restrict automated or public reads; rate limits apply | No limit found | No rule found | No rule found | bsky.social/about/support/tos; docs.bsky.app/docs/advanced-guides/rate-limits | 2026-12-15 |
| Mastodon and the fediverse | Blocked by default | Require dated approval for the originating home server and API. General references grant no server approval | Per approved server terms | Per approved server terms | Per approved server terms | blog.joinmastodon.org/2026/07/announcing-new-terms-of-service-for-our-servers/; docs.joinmastodon.org/api/guidelines/ | 2026-12-15 |
| Kick | Unknown: blocked | No published developer or API terms found | Unknown | Unknown | Unknown | docs.kick.com/sitemap.md; docs.kick.com/apis/faqs.md | 2026-12-15 |
| GitHub | Yes (public profile and repo counts) | No clause bars showing the owner's own follower or star counts; API use is subject to the Terms of Service and rate limits (ToS H); "Scraping does not refer to the collection of information through our API" (AUP 7) | None stated | No rule found | None found | docs.github.com/en/site-policy/github-terms/github-terms-of-service; docs.github.com/en/site-policy/acceptable-use-policies/github-acceptable-use-policies | 2026-12-15 |
| Discord | Yes (the invite's public member count) | The kit reads `approximate_member_count` from the public invite endpoint, the count anyone opening the invite sees; Developer Policy (effective 2024-07-08): use API Data only for the app's stated functionality and "Do not sell, license, or otherwise commercialize API Data". The Statistics Bot Policy page now requires sign-in and was not read | Delete stored API Data on termination | Aggregated or de-identified use only for improving the app | None found | support-dev.discord.com/hc/en-us/articles/8563934450327-Discord-Developer-Policy (read in a rendering browser) | 2026-12-16 |
| Matrix | Yes (joined member count of the owner's own room) | The spec sets no display rule; matrix.org homeserver terms bar overloading the service (7.1, 7.2); a self-hosted homeserver follows its operator's terms | None found | None found | None found | spec.matrix.org/latest/; matrix.org/legal/terms-and-conditions/ | 2026-12-15 |

The table records the dates of the source reviews. Recheck the listed
pages before release. The original review used a
text extraction tool. Subject to the row conditions, the proposed allowlist
includes Bluesky, GitHub, Discord (public invite
count), Matrix and Twitch public counts, and YouTube public Data API
statistics with YouTube attribution and a refresh under 30 days.
Blocked until a dated official answer: YouTube Analytics data in public view,
Instagram and Meta insights, TikTok statistics,
Twitch data only the owner sees, and Kick (no fetcher; no terms found). No cross-platform total in the public tier may include a
blocked or Authorized source. Tier 1, the owner's private view, is not public
display and may show every source the owner authorized, pulled by API.

**Proposed public data rule.** Counts the platform shows to anyone on
the owner's profile, such as follower counts, are public data and may appear
in the kit only after all checks pass. Data the platform shows only to the
owner (insights, Analytics) stays in the owner's view.

**Proposed collection rule.** Every number comes from a
platform API or an export; nothing is entered by hand.

**Build-time enforcement.** Use the dated table above as the allowlist
for every public build. Before publishing the stats body (including sponsor
public stats), public kit JSON, public snapshot JSON, page or PDF, check each
platform metric and every input to a derived figure against its platform
and API entry. For Mastodon and the fediverse, carry the originating home
server from collection through every derived input. Require an approved
allowlist entry for that exact server and API with a terms URL, review
date and display, caching, aggregation and attribution conditions. A relay
or another server's approval cannot substitute for origin. Fail
the build before writing any output if a blocked metric is present, its
origin is unknown, its dated approval is missing or a display, cache,
aggregation or attribution condition is unmet. Tier 1 is exempt from
this public check.

### Tests to write

- Configure A then B. Give A five first visits split across small page
  cells and B four first visits plus a repeat from A. At base 5 expect
  A = 5 and B = 0 even with higher-volume unlisted sources. Add a fifth
  first visit to B on a late reroll and expect A = 5 and B = 5. Repeat
  beyond `DIM_TOP` and in reduced mode. Verify absent labels stay in
  place and incomplete coverage blocks publication.
- Verify both launch checks refuse missing, declined and mismatched
  decisions. A matching acceptance clears only the risk gate.
- Test an approved Mastodon server alongside an unapproved one. Missing
  provenance or an unapproved input must fail even inside a combined
  total, before any output is written.
- Run shared JSON golden vectors through Python's `public_projection` and
  the TypeScript stats renderer. Compare the stats body, public kit JSON,
  page and PDF. At base 5, an eligible 6 must read 5 throughout, with no
  exact copy in a companion field or aggregate.
- At base 5, raise raw views from 10 to 11: every render shows 10. Test a
  count of 20 from four people showing 0. Check the public body holds only
  the fields the owner chose (a schema test fails on any extra field).
- Generate random cells and repeated visitors across days. Check audience
  eligibility, independent totals, missing coverage and deterministic
  output under row permutations.
- Collect comparable counts across the public fields, sites, kit
  formats and successive hourly bodies. Check every pair including totals
  for divisibility of the difference. Check the signed error bound only
  when both person gates pass. Include the one-event crossing and a mixed-base
  negative control (10 minus 7). Check that unchanged runs write nothing.
- Inject a blocked metric directly and through a total into each public
  build. Require failure in both cases and for incomplete terms. Verify
  the authorized Tier 1 view can still show the source.
- Reject sponsor cookies on the owner route. Verify private sentinels
  never reach public JSON and sampled breakdowns never carry an exact label.

### Privacy passages to revise before launch

- `docs/privacy.md:338` lists “the gated page, live status state, the public
  status body”. Add the cached public stats, rounded kit aggregates and
  the absence of lead identifiers. Explain that readers can keep old copies.
- `docs/privacy.md:761-762` says “daily totals count clicks by source and by
  country”. Explain the separate private hour marginals, three-month
  Analytics Engine retention and why unverified click audiences stay private.
- `docs/privacy.md:799-801` says “view records are normally deleted after
  the configured number of days”. Distinguish raw deletion from retained
  aggregates, owner access and public rolling and closed periods. Explain
  suppression, rounding and residual inference. Lines 11-13 identify the
  separate visitor copy in `src/reach_around/site/privacy.py` for owner review.

### Review round 1 dispositions

- **F1 (High, C).** Unified comparable counts across stats and all public
  kit formats. Preset launch depends on kit parity and shared vectors.
- **F2 (High, C).** Replaced folding and ranking with fixed ordered labels
  and zero buckets. Added the A/B regression and scoped the error bound.
- **F3 (Medium, C).** Required the dated allowlist at build time for every
  public projection and exempted private Tier 1.

### Scope change 2026-12-16

The owner said the kit for vendors does not need deep detail and the goal
is the owner's single pane; the kit's contents are open for the owner. Twitch's agreement was read
in a rendering browser; the lead proposes the collection and
publication checks above for the kit (#1255).

### Review round 2 dispositions

- F4 (High, C): the public snapshot JSON joins the one-value rule and the
  shared golden vectors; its renderer applies the person gate and round-down.
- F5 (Medium, C): the snapshot build runs the dated platform allowlist on
  every observation and derived input and fails before its `PUB` write.

## 5. Item 4: collector snapshots in D1, large raw imports in R2

> **Updated 2026-12-14:** built before cutover (13.4). Content below stands.

### 5.1 Current state

`observations` (seven-column composite key, `value REAL`, `access` of `public` or
`owner_authorized`, `expires_at` only for owner rows), `runs`, `kv`, and the click pull tables,
in a local SQLite file written by the Python collectors (`counts/providers.py`, OAuth token
sinks). The wall today: a CHECK that only owner rows expire, a purge of expired owner rows
(`purge_expired`), and the kit's `public_projection` plus a leak search at build time. A Worker
cron cannot read the local file.

### 5.2 Target

- **Collectors stay in Python** (eleven providers with token sinks and egress guards; porting
  them is out of proportion). They write snapshots to Cloudflare through an **ingest route**,
  not a D1 REST token: a D1 write token is account-wide (INFERRED, `docs/research/d1-read-token.md`
  section 2), the route validates every row with the same refusals as `SqlStore.write`, and its
  credential can do nothing else.
- **Two D1 databases.** `ra_snapshots_public` holds only `access = 'public'` observations,
  `runs` and `kv`. `ra_snapshots_owner` holds `owner_authorized` observations. A Worker binds
  only what it needs: the stats renderer and the public route bind the public database
  alone, so the wall is a binding. The ingest Worker binds both and picks the database from the
  row's `access`. No row exists in both.
- **R2 bucket `ra-imports`** (private, no public domain) holds large raw files: platform
  exports, the Beacons history file, insight CSVs. Key `imports/<platform>/<sha256>`. D1 holds
  the manifest row, never the file.
- **Hourly job renders `v1/snapshots/public.json`** into `PUB` from the public database
  (section 4).

Schema sketch (STRICT, section 6 conventions):

```sql
CREATE TABLE observations (
  platform TEXT NOT NULL, account TEXT NOT NULL, metric TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('snapshot','aggregate')),
  day TEXT NOT NULL, observed_at TEXT NOT NULL,
  value REAL NOT NULL CHECK (value >= 0),
  source TEXT NOT NULL CHECK (source IN ('fetched','imported')),
  coverage TEXT NOT NULL CHECK (coverage IN ('complete','partial')),
  coverage_note TEXT, fetched_at TEXT NOT NULL,
  expires_on TEXT,                -- owner database only; NOT NULL there, absent in public
  PRIMARY KEY (platform, account, metric, kind, day, source, observed_at)
) WITHOUT ROWID, STRICT;

CREATE TABLE import_files (
  sha256 TEXT NOT NULL PRIMARY KEY CHECK (length(sha256) = 64),
  platform TEXT NOT NULL, bytes INTEGER NOT NULL CHECK (bytes >= 0),
  rows_imported INTEGER NOT NULL CHECK (rows_imported >= 0),
  imported_at TEXT NOT NULL, expires_on TEXT, access TEXT NOT NULL
) WITHOUT ROWID, STRICT;
```

`observations.value` stays `REAL` on purpose: it holds rates and durations as well as counts.
Only count columns become integers (item 5). The public table has no `expires_on` column and
no `access` column; the owner table has `expires_on NOT NULL`, so the old cross-check
(`access = 'owner_authorized' OR expires_at IS NULL`) becomes structure.

### 5.3 Data flow

```text
Python collector -> Store protocol (D1IngestStore) -> POST /i/snapshots (Access service token)
   -> validate batch (same refusals as SqlStore.write) -> D1 batch into public or owner DB
hourly cron -> read public DB -> render snapshots JSON -> PUB
owner purge (cron) -> DELETE owner rows past expires_on; R2 lifecycle deletes the raw file
large import -> Python uploads to R2 (presigned or ingest route) -> manifest row -> parsed rows
```

The local SQLite store stays as the offline and test implementation of the same `Store`
protocol; `open_store` gains a `kind: d1_ingest`. `click_daily`, `click_cursor`,
`click_batches`, `click_dead_letters` are dropped: the store no longer pulls raw click
rows (raw clicks stay in D1 for the short purge window only, item 2), and per-link click
totals come from the funnel rollups.

### 5.4 Limits and costs

- Size: a year of observations is tens of thousands of rows (INFERRED estimate: dozens of
  platform-account-metric series, one row a day), megabytes, against 500 MB per database on
  Free (VERIFIED). Rows are far under 2 MB (VERIFIED limit), which is why raw files cannot live
  in D1.
- Writes: a few hundred rows a day, negligible beside the click ceiling.
- Databases: two more fits the Free 10 (VERIFIED).
- R2: within the free tier at this scale (10 GB-month, 1 million Class A; VERIFIED). Enabling R2
  may need a payment method on file; the page does not say (INFERRED), so the owner checks the
  dashboard first. Lifecycle rules delete a raw file after the platform's retention window
  (`docs/research/platform-terms-retention.md`), within about 24 hours of expiry (VERIFIED).
- Ingest route: a Worker request per batch; Access is a Cloudflare One feature whose Free
  allowance and setup were not read for this page (INFERRED; `d1-read-token.md` read only the
  service-token page).

### 5.5 Migration plan with rollback

1. Create the two databases and the bucket (owner step; D1 and R2 creates are shown first).
2. Apply the snapshot baseline (section 6) to each database.
3. Ship the ingest route and `D1IngestStore` with the collectors still writing local SQLite.
4. Dual write: collectors write local first, then the ingest route; a mismatch check compares
   the two stores per series and day.
5. Make D1 the source for the rendered public JSON; keep the local store as a cache for one
   release.
6. Drop the click pull tables with a store migration.

Rollback: the local store is untouched until step 6, so rollback is to stop the ingest call
and the JSON render. Owner rows deleted by `expires_on` are not recoverable from Time Travel
past its window (7 or 30 days, VERIFIED); expiry-sensitive data may sit in Time Travel up to 30
days after deletion (INFERRED from "always on"). That is a retention fact the platform-terms
note must state (question 5).

### 5.6 Privacy impact

- The public/owner wall changes from a column check to separate databases and bindings. A new
  failure mode is a mis-routed write; the ingest validator routes by `access` and refuses a row
  whose access and database disagree, and a test covers every combination.
- Owner-authorized rows now exist in a cloud account, not only on the owner's machine. They
  were already collected from platform APIs under their terms; the move needs the owner's
  review of `platform-terms-retention.md` per platform (question 5). The kit build and its leak
  search still run on the Python side.
- The D1 REST read token is account-wide (INFERRED), so a leaked read token reads both
  databases. The Access-protected read route recommended by `d1-read-token.md` applies here
  too. Moving the owner database to a second account is the only documented way to make the
  token unable to reach it (INFERRED) and is not recommended.
- Time Travel keeps deleted owner rows for the retention window (above).

### 5.7 Test strategy

- Parity tests: the same `Store` contract tests (`tests/store/`) run against SQLite and against
  an in-memory D1 stand-in (Miniflare via the existing vitest pool) through the ingest route.
- Wall tests: every `access` and database combination; the public Worker env has no owner
  binding; a sentinel owner value never appears in the public JSON.
- Validator tests: every refusal in `SqlStore.write` has a route twin (negative value,
  non-finite, bad slug, kind mismatch).
- Import test: a large synthetic file lands in a fake R2, its manifest row matches the hash, a
  second upload of the same hash is a no-op.
- Expiry test: owner rows and the R2 object follow the same date (fake clock).

### 5.8 Risks

| Risk | Mitigation |
|---|---|
| Collectors and the ingest route drift | One validation spec as JSON, loaded by Python and TypeScript tests |
| Access service token is a new credential | Rotated pair in the secret manager, dev first, per-purpose identity; route only accepts the one schema |
| Owner data in the cloud outlives its terms | `expires_on` plus R2 lifecycle plus the Time Travel note; per-platform owner sign-off |
| Two databases double the migration paths | One migration lint and one baseline pattern (section 6) |
| R2 needs billing set up | Question 7 |

## 6. Item 5: schema cleanup and one migration pattern

> **Updated 2026-12-14:** the baseline reset (option A) is confirmed, and it now covers three
> chains (analytics, leads, Python store). It is only possible before the first production
> deploy (ADR 0008). Slices are in 13.8.

### 6.1 Conventions (the lint enforces these)

1. Every table is `STRICT`.
2. Every count is `INTEGER NOT NULL CHECK (n >= 0)` and is named for what it counts. One rule
   for the lower bound: a stored row exists only when its count is at least 1, except tables
   that legitimately hold zero (`view_hour_daily` with views or clicks; state tables). The
   lint reads the rule from a comment tag, so exceptions are explicit.
3. Counter state moves out of `view_meta`'s text values into an integer table
   (`counter(key, day, n)`), which `counters` already is. `view_meta` keeps only text state
   (`rolled_through:<site>`), renamed `state`.
4. One key shape for rollup tables: `(site, period, ...dimensions)` where `period` is a UTC
   day `YYYY-MM-DD` or a UTC month `YYYY-MM` in a column named `day` or `month`. `day_tz` is
   dropped (always `UTC`; the Python report keeps its display zone).
5. `site` is one definition: `length(site) BETWEEN 1 AND 20 AND site NOT GLOB '*[^a-z0-9-]*'`;
   the leading character rule stays in `sites.ts`. CHECKs stay small (the repository notes a CI
   SQLite parser stack limit).
6. Composite or text primary keys use `WITHOUT ROWID`. Tables with an integer surrogate key
   (`leads.id` is text, so it becomes `WITHOUT ROWID` with its `email` unique index kept) use
   the rowid.
7. Names: tables `<thing>_<grain>` (`view_daily`, `click_src_monthly`); no new column called
   `count`, `value` or `key` unless it is a literal key or value.

### 6.2 One rebuild pattern

SQLite cannot add to a primary key, so a key change is a rebuild. The pattern, in one file per
rebuild, is the only one allowed:

```sql
-- rebuild: <table>   reason: <why>   rows expected: same
PRAGMA defer_foreign_keys = true;
CREATE TABLE <table>_new ( ... target shape ... ) WITHOUT ROWID, STRICT;
INSERT INTO <table>_new (<explicit columns>) SELECT <explicit columns, with casts> FROM <table>;
-- guard: aborts the file when counts differ
CREATE TABLE _rebuild_guard (ok INTEGER NOT NULL CHECK (ok = 1));
INSERT INTO _rebuild_guard SELECT (SELECT COUNT(*) FROM <table>) = (SELECT COUNT(*) FROM <table>_new);
DROP TABLE _rebuild_guard;
DROP TABLE <table>;
ALTER TABLE <table>_new RENAME TO <table>;
-- recreate indexes here, then end
```

D1's migrations page does not say whether a failed file rolls back (VERIFIED absence), so the
pattern is built to fail safe in either case: a failure before `DROP TABLE <table>` leaves the
original intact and the next run stops at `CREATE TABLE <table>_new` until the stray table is
dropped, a documented recovery line. The existing comment "D1 applies a migration file as one
batch" is repository text, not a vendor statement; the lint and the recovery line replace
reliance on it. Always run with the Worker idle (the switches in `docs/cutover-runbook.md`).

The Python store migration runner keeps its checksums, lock and `VACUUM INTO` backup; its SQL
files follow the same conventions and the same rebuild comment header.

### 6.3 Migration lint (CI)

A script (Python, run by the repository's existing CI job; no new workflow) parses every file
in `worker/migrations` and `src/reach_around/store/migrations` and fails on: a `CREATE TABLE`
without `STRICT`; a composite key without `WITHOUT ROWID`; a count column not `INTEGER`; a
rebuild with no guard; a column name matching the privacy guard's forbidden list (the same
list as `worker/test/views/schema.test.ts` and `funnel/export.py`); a gap or reuse in file
numbers. A negative fixture per rule proves each bites. It also applies the whole set to an
empty database and compares `sqlite_master` to a committed schema snapshot, so a drift is a
reviewed diff.

### 6.4 Current state, target, plan

Current state: section 1. Target: the conventions above. Two ways to get there:

**A. Reset the baseline (recommended).** Nothing is live, and only migration 0001 has ever run
on the test database (`worker/migrations/0007` header). Replace `0001` to `0017` with one
`0001_baseline.sql` in the target shape; do the same for the store's `0001_core.sql` (its header
says never edit once released; no release has shipped it, which the owner confirms, question 1).
The test database is dropped and recreated. Cost: no migration chain to review twice, no
rebuild debt, one lint-clean file. Risk: the "never edit" rule is broken once, on purpose and
on the owner's word; the test database loses its test data.

**B. Forward migrations.** Add `0018` onward that rebuild every non-conforming table with the 6.2
pattern. Keeps history, costs about twelve rebuilds and a long reviewed chain for a database
nobody depends on.

Rollback for A: the old files stay in git history; a test database export is taken first and
the recreate is repeatable. Rollback for B: restore from the export (the pre-step bookmark).

The Python report's export contract (`funnel/export.py` `Spec` entries) is the consumer that
must change with the schema: `day_tz` becomes optional and ignored, `click_events` and
`kit_events` stay as raw tables with their short purge (section 3), a `kit_daily` rollup is
added, and an adapter keeps old exports loadable for one release. This is why the export contract is part
of the slice list, not an afterthought.

### 6.5 Privacy impact and risks

No new stored field. The lint's forbidden-name list is the same one the guards already use. The
risk is a baseline that silently differs from the chain it replaces: the schema-snapshot
comparison and the parity fixtures (3.7) cover it, and the baseline is built by applying the old
chain to a scratch database and diffing the two `sqlite_master` dumps before the old files are
deleted.

### 6.6 Test strategy

Lint negative fixtures; snapshot test; the rebuild pattern run on a seeded scratch database
(row counts and a checksum before and after); a forced failure after the copy to prove the
recovery line; the whole suite of existing Worker tests against the new baseline
(`apply-migrations.ts`).

## 7. Interfaces needed from item 1 (not designed here)

This design only assumes these, and the item 1 design supplies them:

- A daily dedupe check that answers "first sighting of this address hash today for this site"
  and forgets at the end of the UTC day (today `visitor_seen`).
- An accepted-view and accepted-click count per site and hour, used for reconciliation (3.7).
- The budget and limiter state, wherever it lives, so the event write is skipped when a view is
  not accepted.

If item 1 changes where the click funnel cells are incremented, the raw `click_events` rows and
the rollup are unaffected: the funnel tables stay the rollup of record and the rollup can fill
them from the raw rows when the counters move.

## 8. Free versus Paid, and what billing the owner decides

| Piece | Fits Free? | Needs Paid for | Billable step |
|---|---|---|---|
| Hourly job rolling raw D1 rows and writing D1 | No (INFERRED) | 10 ms CPU per cron run on Free is too small for the rollup, purge, KV render and several D1 batches; Paid allows up to 15 min (VERIFIED) | Plan change, owner |
| D1 writes at the configured ceilings | No | 100,000 rows a day on Free; `docs/deploy.md` already refuses Free at the click ceiling | None beyond the plan |
| Analytics Engine (optional aggregate counters) | Yes | Nothing: a few thousand points a month at most | None until billing starts (VERIFIED); negligible after (INFERRED) |
| KV `PUB` | Yes by volume | Safety margin against the Free 100,000 requests a day shared by the whole Worker | None below the allowances |
| Two D1 snapshot databases | Yes | Nothing | None below the allowances |
| R2 bucket | Yes by volume | Nothing; payment method need is unknown (INFERRED) | Owner checks the dashboard |
| Access service token for the ingest route | Unverified | Unverified | Owner checks the Cloudflare One plan |

The cutover runbook already says the Workers paid plan is approved (#610); this page assumes
that (INFERRED from `docs/cutover-runbook.md`). The owner sets a billing alert before the first billable
step. Every create (datasets are created by first write, namespaces, databases, bucket) is
shown to the owner first, as the issue requires.

## 9. INFERRED items to close

1. The runtime timestamp of an Analytics Engine point cannot be set or rounded by the writer
   (the reason raw events stay in D1).
2. Analytics Engine writes are best-effort and the sampling threshold; only matters if the
   optional counters are enabled.
3. Account Analytics Read, D1 Read and the Access service token have no per-dataset or
   per-database scope.
4. D1 migration files are atomic; this design does not rely on it.
5. The R2 payment-method requirement, and the Cloudflare One plan for Access.
6. Time Travel holding deleted rows for its window after a purge.
7. Analytics Engine query latency after a write (only for reading the optional counters back).
8. The volume estimates (series count for snapshots, real traffic).

## 10. Sliced build order

> **Superseded 2026-12-14 by the slice list in section 13.8.** The table below is the
> 2026-11-24 order, kept for the record.

Every slice is its own issue and card under epic #365, its own PR, merged only on `CI green`.
Review notes name the domain pack. Security and privacy slices get the adversarial review on
the owner's cyber-program tier (three rounds at most, fixtures proved by revert).

| # | Slice | Test notes | Review notes |
|---|---|---|---|
| S1 | Conventions page, migration lint, schema snapshot, rebuild pattern doc (item 5, no schema change yet) | Negative fixture per rule; lint runs on today's chain and lists the debt | Ordinary review |
| S2 | New baseline for Worker and store (option A) or rebuild chain (option B); export contract adapter | Chain-versus-baseline `sqlite_master` diff; all existing Worker and `tests/funnel` suites; seeded rebuild checksums | Review plus a reviewer who reverts each lint rule |
| S3 | Raw retention guard tests (window, 3x hold, 90 day maximum, lead cascade to kit events); reconciliation coverage flag | Section 3.7 retention and reconciliation tests | Adversarial review: no new field, no lead or hash in any rollup |
| S4 | `kit_daily` table and the hourly step that fills it, with backfill; export contract entry | Section 3.7 `kit_daily` tests; migration test on a seeded database | Ordinary review plus a check that no `lead_id` or sub-day time reaches it |
| S5 | Optional: `ra_counters` writer behind `AE_COUNTERS`, closed metric list, sentinel tests; privacy text and threat model entries only if enabled | Section 3.7 writer tests; privacy-text coverage test | Adversarial review of the closed list and the floor |
| S6 | `PUB` namespace, renderer, `GET /e/stats/<site>`, kill switch; golden floor vectors | Section 4.7 | Adversarial review of the wall and the new public route |
| S7 | Snapshot databases, baseline, ingest route, `D1IngestStore`, dual write | Section 5.7 | Adversarial review of the ingest validator and the access routing |
| S8 | R2 imports: bucket binding, manifest, lifecycle, upload path | Fake R2; expiry fake clock | Ordinary plus the owner's per-platform terms sign-off |
| S9 | Public snapshots JSON into `PUB`; drop the store's click pull tables | Wall sentinel test; store migration test | Review |

S1 and S2 come first because every later table is written in the final shape once. S3 to S5 are
independent small slices after S2 (S5 is optional) with the rollback in 3.5. S6 can run in parallel with
S3 to S5 after S2. S7 to S9 are independent of S3 to S6 after S2. Owner-only steps (account
resources, tokens, plan, billing alert) sit at the start of S5 (if enabled), S6, S7 and S8 and are not done
by any agent.

## 11. Owner-only questions (answered 2026-11-24)

All ten questions below are answered. The answers are in the next section; the questions and
recommendations stay for the record. Question 2 was later changed (section 12, item 10).

1. **Reset the migration baseline now (option A) or add forward rebuilds (option B)?**
   Recommended: A. It breaks the "never edit a released migration" rule once, which is safe only
   if no release has shipped these files and the test database may be recreated. Confirm both.
2. **How should raw events be kept given Analytics Engine's fixed three months and exact
   timestamps?**
   Recommended at the time: B, split marginal points, accept 90 days, update the privacy text.
   (Superseded 2026-11-24, section 12 item 10: raw events stay in D1.)
   A: one wide point per view (simplest, joint rows for 90 days, not recommended).
   C: keep only coarse fields in raw points (page, source, country, class) and aggregate city
   and fine dimensions only through counters (removes timestamp correlation; makes the geography
   rollup depend on item 1).
3. **Billing.** Confirm the Workers Paid plan is the baseline for this design, and that you set
   a billing alert before the first billable step. Recommended: yes, alert at a low monthly figure.
4. **Which fields are public in `v1/stats/<site>.json`?**
   Recommended: likely-human totals for 7 and 30 days, top 5 countries and top 5 source labels,
   all floored, plus `as_of` and coverage. No page, link or city rows.
5. **Collector snapshots: one database or two, and which platforms may leave your machine?**
   Recommended: two databases (the wall is a binding), and move owner-authorized rows only for
   platforms whose terms in `platform-terms-retention.md` you approve, one at a time.
6. **Ingest credential: Access service token on a route (recommended) or a D1 write token?**
   Recommended: the route. A D1 write token covers every database in the account (INFERRED).
7. **R2.** Approve enabling R2 (check whether a payment method is required first), and the
   default retention for raw imports. Recommended: private bucket, lifecycle equal to each
   platform's retention window, 90 days where the terms are silent.
8. **Analytics Engine read token** (narrowed by section 12 item 10: optional counters only). You create a token with Account Analytics Read only, as a
   rotated a/b pair in the secret manager's dev environment, and set it as the Worker secret.
   Recommended: yes, nothing else on that token.
9. **Seal window** for re-rolling a closed day from Analytics Engine (narrowed by section 12
   item 10: the rollup now reads D1). Recommended: 48 hours after
   `ROLLUP_GRACE_HOURS`.
10. **Leads database.** Separate issue (not in this design): move `leads` to its own database so
    no read credential for analytics reaches it. Recommended: file it.

## 12. Owner decisions (2026-11-24)

These answer the ten questions in section 11, in the same order.

1. Reset both migration baselines (Worker and store) now.
2. ~~Raw events: split marginal points in Analytics Engine, 90-day retention. The privacy text
   and threat model are updated in the code PR to state 90 days and exact timestamps.~~
   **Superseded 2026-11-24, see item 10.**
3. Workers Paid is the baseline, Free is best-effort, and a billing alert is set before the
   first billable step. Billing is the owner's step and is shown first.
4. Public stats JSON in KV: likely-human totals for 7 and 30 days, top 5 countries, top 5
   sources, all floored, plus `as_of` and coverage. No page, link or city rows.
5. Two D1 databases (public and owner_authorized). Collectors write through an ingest route
   behind Access using a scoped Access service token (a rotated a/b pair in the secret manager's
   dev environment). Which platforms' owner-authorized data move to the cloud is decided one
   platform at a time later.
6. R2 private bucket with lifecycle expiry equal to each platform's window (90 days where terms
   are silent); D1 keeps a manifest row. Check read-only first whether R2 needs a payment method.
7. The owner creates the Analytics Engine read token (Account Analytics Read only) as a rotated
   a/b pair in dev when that slice is reached. **Narrowed by item 10:** needed only if the
   optional aggregate counters are enabled and read back.
8. Seal window: 48 hours after `ROLLUP_GRACE_HOURS`. **Narrowed by item 10:** the rollup reads
   D1, so the window applies only to when the optional counters are written.
9. Leads move to their own D1 database (separate issue).
10. **Change of 2026-11-24, after a GDPR read (supersedes item 2).** Raw events stay in D1 with
    hour-rounded timestamps and a short purge window (as today: raw 7 days by default, held up
    to 3x until rolled up, maximum 90). Analytics Engine is used only for counters that are safe
    in aggregate: no per-visitor or per-lead timing, no lead id, no visitor hash. Reason:
    Analytics Engine keeps exact timestamps for a fixed 90 days with no early delete, which
    contradicts the 7-day promise on the privacy page, prevents erasure for three months, and
    lets exact kit-unlock times be matched to a lead's created time. Kit events stay in D1 with
    the lead and are deleted with it.
11. **Change of 2026-12-14 (owner decision, option B; supersedes item 10 for raw events,
    narrows nothing else).** Build all five #753 items before cutover. For item 2, raw events
    go to Analytics Engine as points that carry **no identifying field**: no client hash, no
    address, no lead id, no kit event, and a rounded event hour. D1 keeps the rollups
    and stays the record. Analytics Engine retains points for three months with no early
    delete. Its exact timestamp records the cron run. With no identifying fields and a
    `MIN_CELL` floor on every published value including "other", no erasure path is needed,
    pending the privacy review on #1217. Item 10's other content stands: raw rows
    stay in D1 for the short purge window, and kit events stay with the lead and never go to
    Analytics Engine. See 13.2 for how the hour rounding is achieved and the one question it
    leaves open.

## 13. Decision of 2026-12-14 and the build design

### 13.1 Item 1: Durable Object hot counters with an hourly D1 flush

Facts that changed the picture (read from the code on 2026-12-14): the Worker writes about 7
to 7.5 D1 rows per accepted view by code count, not the 5.6 in `docs/deploy.md`; the measured
number is the job of slice S3 (#1212). D1 at 1M events a month is about a quarter of the
included 50M rows written (hand-derived, not measured, see #1212), and overage starts near 4M
events a month. A Durable Object adds a billed meter, a loss window and one new store, so the
value of item 1 is bounded and the owner chose to build it anyway. The design keeps that cost
small.

- **What moves.** Only counters: the budget and limiter counters, the click funnel cell
  increments (`click_src_daily`, `click_country_daily`, `click_landing_daily`,
  `click_hop_daily`), the city counter, and the `view_meta` counter values. **Raw event rows,
  `visitor_seen` and every lead write stay in D1**, so the "no counter without its event row"
  guarantee (3.3) is relaxed for counters only: the counter and the event are no longer one
  atomic batch. The reconciliation in 3.7 (counter against raw rows counted by the rollup)
  becomes the control that finds drift, and its coverage flag is therefore required, not
  optional.
- **Shape.** One Durable Object class on the SQLite storage backend, one object per site
  (sites are at most 8), keyed by the site id. The Worker sends one request per accepted view
  or click; the object increments in memory, writes its state to its own SQLite storage on a
  short coalescing interval (default 60 seconds, the ADR 0008 loss window), and sets an alarm
  for the hourly flush. The hourly alarm writes the accumulated deltas to D1 in one batch of
  upserts (`n = n + excluded.n`) and clears them. The hourly cron remains the owner of rollup,
  purge, seal and render, and reads D1 only.
- **Loss window.** Up to the coalescing interval of counts if the object is evicted or fails
  before it writes its storage. Counts are documented as approximate (ADR 0008). Leads never
  go through the object. A flush that fails to reach D1 keeps its deltas in object storage and
  retries on the next alarm; a delta is cleared only after the D1 batch is acknowledged.
- **Budget accuracy.** The object decides whether the hourly view budget trips without
  reading D1. The per-client cap check still reads D1 because the cap rows are keyed by
  client hash. Those rows stay in D1 (decision D7). The object never holds a client hash.
  The Python-side coverage report states that counters are approximate.
- **Why it can still save rows.** Durable Object rows written are billed like D1 rows
  (50M included, then $1.00 per million, each `setAlarm()` is a row). Writing to object
  storage on every event would cost as much as D1. The saving exists only because storage
  writes are coalesced (60 seconds) and D1 writes are coalesced (hourly). S3 measures it
  before the object code is merged. The planner's threshold was that the object ledger is
  worth merging only if measured D1 rows written pass 50 percent of the included 50M; if the
  measured figure is below that, the lead brings the owner the number before merge. This is a
  gate on the PR, not a change of the decision.
- **Interface seam.** Slice item 1 (#1216) first puts the counter writes behind one `Ledger`
  interface with a D1 implementation (no behavior change), then adds the object
  implementation behind a kill switch (`DO_COUNTERS = "0"` falls back to the D1 ledger). The
  seam is what lets the object be dropped without touching handlers.
- **Privacy.** The object stores counts per site and cell, never an address, hash or lead id.
  The daily dedupe (`visitor_seen`) stays in D1 and is not a counter. The privacy page
  currently says Durable Objects are not used (see "Privacy page changes for owner
  approval").

### 13.2 Item 2: raw events to Analytics Engine, D1 keeps the rollups

**Lead security rule (2026-12-14): Analytics Engine data points carry no identifying fields.**
Points contain no client hash, address, lead id or kit event of any kind. Omitting identifiers
and rounding event times alone do not rule out linking small counts to a person. With those
limits and the `MIN_CELL` floor on every published value, including "other", the fixed
three-month retention needs no erasure path, pending the privacy review on #1217.
This supersedes section 12 item 10 for raw events (recorded as section 12 item 11 with the
reason).

- **One writer, the hourly job.** The Worker's request path never calls `writeDataPoint`.
  The cron reads D1 raw rows for closed hours. The event-hour blob (`YYYY-MM-DDTHH`) is
  rounded to the hour. Analytics Engine also stores an exact runtime timestamp. With the
  cron as the only writer, that timestamp records when the cron runs, not when a visitor
  acted. The writer cannot set or round the runtime timestamp (INFERRED, section 9 item 1).
- **Write limit and backlog.** About 60 points per site-hour across eight sites yield about
  480 points per hour. The writer sends at most 250 points per invocation (section 2).
  A D1 cursor tracks the next unwritten cell. Following invocations resume there after a
  missed or partial run and drain the backlog. The writer drops backlog older than the
  applicable D1 raw-row purge window and flags the affected hours in coverage.
- **At-most-once writes.** Before sending a point, the writer marks its cell written in D1
  and advances the cursor. It never replays a marked cell. A partial run can lose cells
  without double-counting them. `writeDataPoint` does not confirm delivery. The coverage
  flag marks lost or partial hours under the sampling and coverage rule on #1217.
- **Open question for the owner, not decided here.** With the cron as writer, a point is an
  hour cell with a count, not one point per view. If the owner wants one point per view, the
  exact runtime timestamp comes back and the rule above cannot hold. This page assumes hour
  cells. The lead raises the question before slice item 2 (#1217) starts.
- **Dataset `ra_events`, marginal points only.** One point per site, hour, dimension and
  value, count in a double. Dimensions are the closed vocabularies already used in rollups:
  accepted view by bot class, click by source label, country, landing and hop (never together),
  and budget trips. Refusals are not sent. They have no D1 raw rows and the cron has no
  source for refusal reasons. Never joint rows (no city with browser with language),
  no page URL, no referrer, no link id of a lead, no kit metric. Index: `site`.
  Blobs: `dimension`, `value`, `hour`. Doubles: `n`.
- **Floor.** The writer folds cells below `MIN_CELL` into "other" for the same site,
  hour and dimension. If the combined "other" count is still below `MIN_CELL`, the writer
  suppresses it and writes no point.
- **D1 stays the record.** Exact totals always come from D1 rollups (`view_daily`,
  `view_dim_daily`, `view_geo_daily`, `view_hour_daily`, the funnel tables) and admission
  counters. Analytics Engine supplies breakdowns only, for trends and alerts over three
  months. Nothing in the product requires it, and `AE_EVENTS = "0"` turns the writer off.
- **Reads.** REST SQL needs an API token with Account Analytics Read, which reads every
  dataset of the account (INFERRED). It is a rotated a/b pair in the secret manager (dev
  first), needed only when someone reads the points back. The Python report can read it
  through the Access-protected route described in `docs/research/d1-read-token.md` or not at
  all; this is decided in slice #1217.
- **Sampling.** High volume per index value may be sampled (FETCH); queries use
  `SUM(_sample_interval)`. With hour cells and at most 8 index values the write volume is far
  below any sampling threshold, so sampling is expected not to occur (INFERRED).
- **Tests.** The writer is reachable only from the cron path (a test asserts the request
  path has no binding); the blob list is a closed constant; a sentinel test proves no client
  hash, address, lead id or kit metric reaches any point; cells under `MIN_CELL` are folded;
  no point is written when "other" is below `MIN_CELL`; a negative case proves a
  field outside the list fails the test.
- **Privacy.** A new store holding hour-rounded, floored, marginal counts for three months, no
  early delete. See the privacy section below.

### 13.3 Item 3: KV public stats and kit JSON

The owner chose to build item 3 before cutover. The lead proposes keeping
`PUB`, the keys in 4.2, the kill switch and a public reader isolated from `KIT` and `LIVE_KV`.
For #1248 the lead proposes section 4A as the governing publication design,
pending owner acceptance. It supersedes the earlier window and ranking
rules in section 12 item 4 for this proposal. The hourly job checks sealed
coverage, fixed labels, rounded values and the policy digest. Apply the
launch gate in 4A and the shared tests in 4.7.

### 13.4 Item 4: collector snapshots in D1, large imports in R2

Section 5 stands: two D1 databases (public and owner-authorized) behind an ingest route with
an Access service token, collectors stay in Python, R2 private bucket for large imports with
lifecycle expiry, a manifest row in D1, the click pull tables dropped from the store. The
planner flagged this item as low value (snapshots change monthly, only the local kit build
reads them) and as adding a credentialed ingest boundary; the owner chose to build it. Two
consequences are kept visible: the Access plan terms and the R2 payment-method need are still
INFERRED (section 9 item 5) and are checked read-only before any create; and which platforms'
owner-authorized rows move to the cloud is still decided one platform at a time (section 12
item 5).

### 13.5 Item 5: schema cleanup and the baseline reset

Section 6 stands with three chains reset to one baseline each: the Worker analytics chain
(19 files, 0001 and 0005 to 0023, to one file), the leads chain (`leads-migrations` 0001 and
0002 to one file), and the Python store (`0001_core.sql`). Reset is only possible before the
first production deploy (ADR 0008), so this is the one time-critical item. Decisions folded in
from the planner, accepted by the owner:

- STRICT on every table, integer counts named `n`, one key shape, `WITHOUT ROWID` on
  composite keys, `view_meta` counters moved to an integer counter table, a counters table
  split by purpose, and the `site` check as one definition.
- The staging analytics and leads databases are dropped and recreated for the reset (a cost
  gate, within the free allowance).
- Coupled artifacts change with the schema and are their own slice (#1215): the erasure
  registry and its digest (`scripts/erasure-stores.json`), `scripts/dump-schema.json` and the
  `check-dump` allowlist, `scripts/backup-d1.sh`, the migration tests, the cutover runbook
  step that applies migrations, and the deploy-test step.
- The baseline is built by applying the old chain to a scratch database and diffing
  `sqlite_master` before the old files are deleted (6.5).

### 13.6 `click_events` is kept (corrected fact)

An earlier planner read proposed dropping `click_events`. That is not viable. The click
funnel code reads it twice: `worker/src/clickfunnel.ts` discovers sites for
`click_funnel_state` from `click_events` (about line 278), and the seal step fills
`view_hour_daily.clicks` per hour from the raw rows (about line 309), catching up to 31 days
per run. Dropping the table would break hourly click counts. A purge shorter than the seal
catch-up window can also lose hours, because a day sealed late would find no rows. Therefore:

- `click_events` stays in the baseline, at the current 90-day purge (`DEFAULT_KEEP_DAYS` in
  `worker/src/retention.ts`; the privacy page promises 90 days).
- Any later shortening of the click purge must stay longer than the seal catch-up window
  (31 days of catch-up plus the settle grace) and needs a test that fails when the purge
  window is under it. That test is part of slice #1220 (retention guard tests).
- Item 1 moves the counter increments, not the raw click row, so the seal still reads the
  same rows.

### 13.7 Cost table and cost gates

Unit prices are Cloudflare's published rates read on 2026-12-14. RAW means the lead checked
the vendor page text that day; FETCH means a researcher summary only, to be re-read before
the owner budgets. Operation counts are hand-derived from the code and are **not measured,
see #1212**. They are forecasts, not bills.

| Item | Meter | Included, then rate | Hand-derived use at 1M events a month | Status |
|---|---|---|---|---|
| D1 (all items) | Rows written | 50M a month, then $1.00 per million (an index adds a row) | About 7 to 7.5 per accepted view by code count; all-in about 12.5 per event including purge and rollup, so about a quarter of the included 50M at 1M events and overage near 4M events a month | RAW (D1 pricing page, updated 2026-10-30). Counts not measured, see #1212 |
| D1 | Rows read | 25 billion a month, then $0.001 per million | Not derived; the rollup and seal reads are the main source | RAW. Not measured, see #1212 |
| D1 | Storage; databases | 5 GB, then $0.75 per GB-month; 100,000 databases, then $0.10 each | Raw tables bounded by the purge window; five or more databases stay far below the database count | RAW |
| 1 Durable Objects (SQLite) | Rows written | 50M a month, then $1.00 per million; each `setAlarm()` is a row; deletes count | With 60 second coalescing, about 1,440 storage writes a day per active site at most, plus the hourly alarm; small beside D1. Without coalescing it equals the D1 counter rows | RAW (DO pricing page, updated 2026-11-13). Not measured, see #1212 |
| 1 Durable Objects | Requests | 1M a month, then $0.15 per million | One per accepted view or click: about 1M at 1M events, so the included amount is reached at about 1M events a month and each further million events costs about $0.15 | FETCH. Not measured, see #1212 |
| 1 Durable Objects | Duration; stored data | 400k GB-s then $12.50 per million GB-s; 5 GB-month then $0.20 per GB-month | Hibernating idle objects are not billed duration (FETCH); stored data is counters only, megabytes | FETCH (duration), RAW (stored data). Not measured, see #1212 |
| 2 Analytics Engine | Data points; read queries | 10M points a month then $0.25 per million; 1M queries then $1.00 per million. **Not billed yet** ("Currently, you will not be billed") | Hour cells from at most 8 sites: 8 sites x 24 hours x about 60 marginal points is about 11,500 a day, about 350,000 a month, far under 10M | RAW (pricing and limits pages, updated 2026-04-23). Not measured, see #1212 |
| 3 KV | Writes; reads; storage | 1M writes then $5.00 per million; 10M reads then $0.50 per million; 1 GB then $0.50 per GB-month | At most 576 writes a day, about 17,000 a month; reads depend on public traffic and the edge cache | FETCH (rates), writes bound hand-derived. Not measured, see #1212 |
| 4 R2 Standard | Storage; Class A; Class B | $0.0185 per GB-month for new subscriptions from 2027-01-01 (existing keep $0.015 until 2027-03-15); Class A $4.50 per million; Class B $0.36 per million; no egress; free 10 GB-month, 1M Class A, 10M Class B | Large raw imports only, megabytes to a few GB a year | FETCH. Not measured, see #1212 |
| 4 D1 snapshot databases | Rows; databases | As D1 above | Tens of thousands of rows a year, a few hundred rows written a day | RAW. Not measured, see #1212 |
| Plan | Workers Paid | Approved baseline (ADR 0007) | Needed for the hourly job's CPU time and D1 write volume | Decided |

Spending limit: Durable Objects have one; it excludes stored data (RAW, spend-management
page). D1 has none of its own that this page verified, so the account billing alert (gate G0)
is the control for the rest.

**Cost gates.** Every billable create below is shown to the owner first (name, plan, what it
costs, how to delete it) and made only on the owner's word; no agent makes one. Gates G0 to G2
come before the first slice that touches an account.

| Gate | Create or change | Needed by |
|---|---|---|
| G0 | Account billing alert and any spending limit (settings) | Before any other gate |
| G1 | Workers Paid plan (already in the cutover runbook) | Cutover; the hourly job |
| G2 | Recreate the staging analytics D1 database and the staging leads D1 database for the baseline reset (within the free allowance) | #1213, #1214 |
| G3 | Durable Object namespace (a migration tag with a SQLite-backed class in the Worker config) | #1216 |
| G4 | KV namespace `PUB` | #1218 |
| G5 | Analytics Engine dataset `ra_events` (created by the first write) and the Account Analytics Read token as a rotated a/b pair, dev first | #1217 |
| G6 | Two D1 snapshot databases (public, owner-authorized) | #1219 |
| G7 | R2 bucket `ra-imports` (check read-only first whether a payment method is required) | #1219 |
| G8 | Access application and service token for the ingest route (check the Cloudflare One plan first) | #1219 |
| G9 | The staging measurement run for #1212 (writes real rows to staging) | #1212 |

Production creates (the production D1 databases, bindings and secrets) stay in the cutover
runbook and are not repeated here.

### 13.8 Slices

Each slice is its own issue and card under epic #365, its own PR, merged only on `CI green`.
Issue numbers are those filed on 2026-12-14. Security and privacy slices get the adversarial
review on the cyber-program tier (three rounds at most, fixtures proved by revert).

| Slice | Issue | Content |
|---|---|---|
| S1 | #1211 | Conventions page, migration lint, schema snapshot test, rebuild pattern doc. No schema change |
| S2a | #1213 | Worker analytics baseline: STRICT, integer `n`, one key shape, `WITHOUT ROWID`, counters table split by purpose, `view_meta` counters moved, consumers updated, staging database recreated (gate G2) |
| S2b | #1214 | Leads baseline (two files to one), staging leads database recreated (gate G2) |
| S2c | #1214 | Python store baseline plus the export adapter that keeps old exports loadable for one release (parallel with S2b) |
| S2d | #1215 | Coupled artifacts: erasure registry and digest, `dump-schema.json` and `check-dump` allowlist, `backup-d1.sh`, migration tests, runbook step, deploy-test step |
| S3 | #1212 | Measure rows read and written per handler (staging run needs the owner's word, gate G9). Replaces every "not measured" label above |
| S6 | #1220 | Retention guard tests: raw window, 3x hold, 90-day maximum, lead cascade to kit events, and the click purge must stay longer than the seal catch-up window (13.6) |
| Item 1 | #1216 | `Ledger` seam on D1, then the Durable Object ledger and hourly flush behind `DO_COUNTERS` (gate G3) |
| Item 2 | #1217 | `ra_events` writer in the hourly job, closed field list, sentinel tests, `kit_daily` (gate G5) |
| Item 3 | #1218 | `PUB` namespace, renderer, public route, kill switch, golden floor vectors (gate G4) |
| Item 4 | #1219 | Snapshot databases, ingest route, `D1IngestStore`, R2 imports, public snapshots JSON (gates G6 to G8) |

Order: S1, then S2a; S2b and S2c in parallel; then S2d. S3 and S6 are independent of the
baseline and can start at once (S3 against the current schema, then repeated after S2a if the
schema change moves the counts). Items 1 to 4 start after S2a so every new table is written
in its final shape once, and each is then independent of the others, except that item 3's
snapshot key waits for item 4 and item 1's go/no-go number comes from S3. Under choice B
(2026-12-14), all five items must be merged before cutover. This includes the slices for
items 1 to 4 as well as S1 through S2d. Only the baseline reset becomes impossible after
the first production deploy. The S5 "Ledger seam" of the planner's list is folded into item 1 (#1216) and has no issue of its own.
Owner-only steps (account resources, tokens, plan, billing alert) sit at the gates above and
are not done by any agent.

### 13.9 What did not change

Raw views and clicks keep hour-rounded timestamps and the existing purge. Kit events stay with
the lead (leads database) and are deleted with it; they never reach Analytics Engine, KV or
R2. No address, user agent, referrer URL or visitor hash is stored in any new place. The
per-client cap rows stay (decision D7). Default view budgets cap about 345k human views a
month; raising them is a configuration choice at launch and independent of storage.

## 14. Privacy page changes for owner approval

`docs/privacy.md` is **not edited** by this change; wording on the privacy page needs the
owner's approval. These are the passages that will have to change, per item, when the code
lands. Each code PR lists its passage again and does not merge before the owner approves it.

| Item | Where in `docs/privacy.md` | Today | Change needed |
|---|---|---|---|
| 1 Durable Objects | "Every store, checked against the schema" (around line 299, the checklist sentence that no R2, Durable Object or queue binding exists) and the stores table row "R2, Durable Objects, queues: not used" (around line 339) | Says none is used, and a test fails if one is added without review | Name the Durable Object as a store of per-site counters (no address, hash or lead id), state the loss window (up to about 60 seconds) and that counts are approximate; update the test's allowlist in the same PR |
| 1 Durable Objects | Counter and approximation wording in the click and view counter sections (around lines 742 to 810) | Counts read as exact | One line: counts are approximate because of the flush window |
| 2 Analytics Engine | Same stores table and "How long it is kept" (around line 70) | No Analytics Engine row | Add a row: hour-rounded, floored, marginal counts per site, no address, hash, lead id or kit event, kept three months with no early delete, and the exact cron run timestamp. Pending the privacy review on #1217, explain why excluding identifying fields and enforcing `MIN_CELL` even for "other" removes the need for an erasure path |
| 2 Analytics Engine | Retention wording that says raw rows are kept 7 days and click rows 90 days | Raw rows only | State that hour cells (not rows) are kept three months |
| 3 KV `PUB` | KV row of the stores table ("the gated page, live status state, the public status body") and the "verify the namespace's keys by hand" sentence | Lists the gated page and live status only | Add the public stats and kit JSON keys; say the namespace holds no gated or lead data and is read by one public route |
| 3 KV `PUB` | Any "the Worker never returns stored data" wording | Only `GET /e/live` | Name the new public stats route and its floors |
| 4 Snapshots and R2 | Stores table and the R2 row | R2 not used; snapshots are local to the owner's machine | Add the two snapshot databases (public and owner-authorized) and the R2 bucket; state retention equal to each platform's window, the Time Travel window (7 or 30 days) after a delete, and that owner-authorized rows now sit in the cloud account |
| 4 Snapshots and R2 | Erasure checklist (Time Travel item) | Covers the analytics and leads databases | Add the snapshot databases and the R2 lifecycle delay (within about 24 hours of expiry) |
| 5 Baseline reset | Section "Every store, checked against the schema" and the erasure registry text | Names current tables and columns | Table and column names may change; the registry digest (`scripts/erasure-stores.json`) and the page are updated together in #1215. No new stored field |

The adjacent public documents move with the same decision and are listed here so they are not
forgotten: the threat model (new public route, ingest boundary, Durable Object and Analytics
Engine stores), `docs/deploy.md` (the 5.6 rows per view figure, bindings, the new gates), and
the wiki Storage page.
