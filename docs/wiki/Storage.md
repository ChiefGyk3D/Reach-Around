<!-- SPDX-License-Identifier: Apache-2.0 -->
# Storage architecture

Reach Around is pre-release. The Worker has separate analytics and leads
databases. The committed configuration binds only the analytics database
with a placeholder ID. The code below describes capabilities, and does
not establish that any Cloudflare resource has been provisioned.

## Summary

| Store | Contents | When used |
|---|---|---|
| D1 `DB` | Hour-rounded click and view rows, rollups, coverage, budgets and delivery state | Default analytics store |
| D1 `LEADS_DB` | Media kit leads, kit events, metadata and database identity | Separate binding required for lead capture and retention |
| KV `KIT` and `LIVE_KV` | Gated kit page and live status respectively | Optional, separate namespaces |
| Durable Object `COUNTER_DO` | Aggregate counters | Implemented, off by default (G3) |
| KV `PUB` | Public monthly stats and public kit JSON | Implemented, unbound by default (G4) |
| Analytics Engine `ra_events` | Counts grouped by one dimension at a time | Implemented, unbound by default (G5) |
| Local Python store | Collector history for owner tools | Current collector path |

## What is built today

The three migration chains each start with `0001_baseline.sql`.
[Analytics](../../worker/migrations) also has `0002_ae_cursor.sql` for
delivery progress. [Leads](../../worker/leads-migrations) and the
[Python store](../../src/reach_around/store/migrations) have their own
baselines. Keep the chains separate. Follow the
[cutover runbook](../cutover-runbook.md) for an existing database.

The analytics baseline retains empty lead tables for compatibility.
The gate and lead purge require proof that the databases are separate.
An unavailable or misconfigured leads database stops those operations.
The Worker never falls back to storing leads in `DB`. See
[Operations](Operations.md) for the separate recovery paths.

The hourly job runs purges before rollups. Rolled views have a default
seven-day raw window. Unrolled views have a hard age limit of three
times the effective window or 90 days, whichever comes first. Raw clicks
have a separate 90-day default. Reports show gaps in collection. The
owner's report reads an export, independently of the public JSON route.

### Durable Object counter ledger

With `DO_COUNTERS=0` or unset, D1 handles counters. Enabling the
[object](../../worker/src/counter_do.ts) moves aggregate counters only.
Raw events, per-client caps, visitor hashes and token claims stay in D1.
An invalid switch or a missing or failed object when enabled causes the
[adapter](../../worker/src/doledger.ts) to refuse affected admissions.

### KV pre-rendered stats

With `PUB` bound, the hourly [renderer](../../worker/src/stats.ts) checks
the previous UTC calendar month after the grace period. It requires
complete coverage and sealed click days. It suppresses small counts and
publishes eligible totals and up to five countries and sources per list.
Kit views for the links site require a separate aggregate query after the
leads separation check. The renderer skips an already published month.

Public reads require `STATS_KILL=0` and `PUB`. The
[read handler](../../worker/src/public.ts) receives only that namespace.
`GET /e/stats/<site>` reads the site's stats and checks the disclosure
policy digest. `GET /e/kit.json` reads the separately supplied public kit
artifact. Turning off reads leaves rendering active if the namespace is
bound. The gated page stays in `KIT`.

### Analytics Engine

The hourly [writer](../../worker/src/aewriter.ts) sends counts for closed
hours by bot class or source and sealed days by country, landing or hop.
Each point covers one dimension. The privacy floor also applies to the
combined other category. Kit and lead records stay out of this stream.
D1 retains raw events and rollups. The design keeps raw rows in D1
because its retention jobs can remove individual rows early. Analytics
Engine's fixed retention window would prevent early erasure of raw data. The writer needs `AE_EVENTS_DATASET`
and stops when `AE_EVENTS=0`. An unset switch alone does **not** stop
writes once the dataset is bound.

## The loss window

The object commits reservations with their counter changes. Other updates
can wait up to 60 seconds for local persistence and can be lost on eviction.
The object flushes changes to D1 hourly. Failed batches are retried. A lost
acknowledgment after a successful write can cause a duplicate increment.
Treat those counts as approximate.

## What is planned

Issue #1219 covers public and owner-authorized snapshot databases, ingest
behind Access, large imports in R2 and public snapshot JSON. These are
future collector paths, separate from the existing analytics and leads pair.

## Cost

The owner controls the Cloudflare gates in
[storage design section 13](../design/storage-architecture.md). G0 covers
billing alerts and spending limits, G1 the Paid plan and G2 staging database
recreation. G3 through G5 cover the object, public KV and Analytics Engine.
G6 through G8 cover snapshot databases, R2 and Access. Code landing does
not authorize provisioning. See [Costs](Costs.md) for the worksheet.

## Diagram

[Data flow](diagrams/02-data-flow.md) follows each write and read path.
[Architecture](Architecture.md) shows how the site and Worker fit together.

## Sources

The [Worker entry point](../../worker/src/index.ts) and
[committed configuration](../../worker/wrangler.toml) show which paths run.
See [view retention](../../worker/src/viewretention.ts) and
[click retention](../../worker/src/retention.ts) for the separate windows.
