<!-- SPDX-License-Identifier: Apache-2.0 -->
# Diagram 1: Architecture overview

This pre-release diagram shows repository capabilities. Dashed connections
need optional configuration. Cloudflare provisioning is owner-controlled.

```mermaid
flowchart LR
  subgraph build["Build and deployment"]
    cfg["Instance config and media"] --> eng["Python builder"]
    eng --> ci["Deployment workflows"]
    sec["Secret manager"] --> ci
  end
  subgraph edge["Cloudflare"]
    static["Public Pages site"]
    worker["Worker routes and scheduled jobs"]
    db[("D1 DB for analytics")]
    leads[("D1 LEADS_DB for leads and kit events")]
    kit[("KV KIT")]
    live[("KV LIVE_KV")]
    pub[("KV PUB")]
    ledger["CounterLedgerDO"]
    ae[("Analytics Engine ra_events")]
  end
  ci --> static
  ci --> worker
  visitor(["Visitor"]) --> static
  visitor --> worker
  worker --> db
  worker -.-> leads
  worker -.-> kit
  worker -.-> live
  worker -.-> pub
  worker -.-> ledger
  ledger -.-> db
  worker -.-> ae
  worker -.-> ts["Turnstile"]
  db -->|"private export"| owner["Local owner tools"]
  collectors["Python collectors"] --> history["Local history"]
  history --> owner
```

The builder turns the instance files into a public site. Deployment workflows
publish it to Pages and deploy the Worker. Visitors reach public files and
Worker routes. The stores sit behind the Worker.

The Worker handles analytics, the kit gate and inquiries, live status and
public JSON. Analytics use D1 by default. The gate requires a separate leads
database and gated KV. Live status and public JSON each have their own KV
namespace. Owner tools read local collector history and private exports.

The Durable Object ledger, public KV and Analytics Engine writer are built
and inactive by default. See [Storage](../Storage.md) for the owner gates
and the future snapshot and import work in #1219.
