# ADR 0008: Storage direction (Durable Object counters, hour-rounded raw events, two D1 databases)

- Status: partially implemented. The baselines and leads split are in place. Durable Object counters, public KV and the Analytics Engine writer are implemented and off by default. Owner provisioning and snapshot work (#1219) remain pending. See [Storage](../Storage.md) for current behavior. The dated decisions below are historical.
- Date: 2026-11-24
- Source: maintainer decisions of 2026-11-24 (storage decisions and privacy decisions) and 2026-12-14 (build all five storage items before cutover); issue #772 (leads database); `docs/analytics-design.md` (describes the earlier, single-database shape)

## Context

Every counted click and view was a D1 write, and D1 writes were the constraint that forced the move to the Paid plan (ADR 0007). Raw events and leads also sat close together, although they have very different sensitivity and retention.

## Decision

- Durable Objects hold the hot counters. The accepted trade is a loss window of up to 60 seconds if an object fails before it flushes. Counts are documented as approximate.
- Raw events stay in D1, rounded to the hour and kept for a short window. Analytics Engine is used only for daily floored counters, and is optional. The older 90 day split for marginal points stays.
- There are two D1 databases, one for analytics and one for leads, plus an ingest path protected by Cloudflare Access. Leads are kept apart from everything else.
- The public stats JSON is totals plus a top 5 list, floored.
- Both migration baselines are reset, because nothing is in production yet.

## Consequences

- Fewer D1 writes per event, and a smaller blast radius if the analytics database is exposed.
- A 60 second loss window is a real cost. It is acceptable for counts and would not be for leads, which is why leads do not go through the counters.
- More moving parts: Durable Objects, two databases, an Access policy. Each needs its own page in the architecture section and its own backup and restore note.
- Resetting the baselines is only safe because there is no deployed data. After a first production deploy it stops being an option.
- INFERRED: whether R2 is used at all, and the exact Cloudflare Access plan terms, are not settled by this decision. Check the Worker bindings before the architecture pages say either way.

## Update 2026-12-14

The maintainer decided to build all five storage items before cutover: Durable Object hot counters with an hourly D1 flush, raw events to Analytics Engine with D1 keeping the rollups, KV public stats and kit JSON, collector snapshots in D1 plus R2 for large imports, and the schema cleanup with a baseline reset. The design, cost table, cost gates and slice list are in `docs/design/storage-architecture.md`, section 13.

- **Analytics Engine decision changed.** The Decision bullet "Analytics Engine is used only for daily floored counters, and is optional" is superseded for raw events. The hourly cron is the only writer. Each point carries the event time in a blob rounded to the hour. Analytics Engine also stores an exact runtime timestamp for the cron run, not the visitor's action. The point carries no identifying field (no client hash, address or lead id), and the `MIN_CELL` floor keeps small cells out, including "other". On those conditions, the fixed three-month retention with no early delete needs no erasure path, pending the privacy review on #1217. D1 keeps the rollups and the short-window raw rows. Kit events stay with the lead and never go to Analytics Engine.
- **Baseline reset covers three chains.** The Worker analytics chain, the leads chain and the Python store. All five items are required before cutover. Only the baseline reset becomes impossible after the first production deploy.
- **Click rows stay.** The raw click table is read by the click funnel seal, so it is kept at its 90 day purge; any shorter purge must stay longer than the seal catch-up window.
- INFERRED: the Analytics Engine runtime timestamp cannot be set by the writer, so the hour rounding is met by writing hour cells from the hourly job, not one point per view. The maintainer is asked to confirm that before the writer is built.
