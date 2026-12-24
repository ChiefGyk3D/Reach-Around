<!-- SPDX-License-Identifier: Apache-2.0 -->
# Diagram 2: Data flow

Solid arrows show the default analytics and local paths. Dashed arrows
show optional paths implemented in the pre-release Worker.

```mermaid
flowchart TD
  beacon["View or click"] --> worker["Worker"]
  worker --> raw["DB hour-rounded raw rows"]
  worker -->|"default"| counters["DB counters"]
  worker -.-> ledger["Aggregate counter object"]
  ledger -.->|"hourly flush"| counters
  raw --> jobs["Hourly purge and rollups"]
  jobs --> daily["DB aggregates and coverage"]
  daily -->|"private export"| report["Owner tools"]
  raw -.-> writer["Hourly writer with privacy floor"]
  daily -.-> writer
  writer -.-> ae["Analytics Engine ra_events"]
  daily -.-> render["Closed-month renderer with privacy floor"]
  render -.-> pub["KV PUB"]
  artifact["Public kit JSON"] -.-> pub
  pub -.-> publicRead["Public stats and kit JSON routes"]
  form["Kit gate"] -.-> leads["LEADS_DB leads and kit events"]
  leads -.->|"eligible kit view total"| render
  kit["KV KIT"] -.-> gated["Gated view with unlock cookie"]
  collector["Python collectors"] --> history["Local history"]
  history --> report
```

**Views and clicks.** Raw rows stay in D1. Views normally age out after
seven days once rolled up. Clicks default to 90 days. With `DO_COUNTERS=0`
the ledger also uses D1. The optional object buffers aggregate counters and
flushes changes hourly. The hourly Analytics Engine writer sends separate
counts by dimension after suppressing small cells.

**Public and gated data.** The renderer checks coverage and applies privacy
floors for the last closed UTC month. It can include an aggregate kit view
count after verifying database separation. Public reads need `PUB` and
`STATS_KILL=0`. The gated page lives in `KIT`. Leads and kit events have
their own database, separate from analytics.

**Collectors.** Owner tools use local history. Issue #1219 covers the future
snapshot databases, Access-protected ingest and private R2 imports.
[Storage](../Storage.md) lists the owner gates for each optional service.
