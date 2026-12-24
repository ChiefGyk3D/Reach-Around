<!-- SPDX-License-Identifier: Apache-2.0 -->
# Architecture overview

Reach Around is pre-release. This page describes repository code and
configuration defaults. Deployment and Cloudflare provisioning require
separate owner decisions.

## The parts

| Part | Role |
|---|---|
| Python builder | Builds static pages from the instance config and media. Cloudflare Pages serves the public files. |
| Worker | Handles click and view beacons, token and challenge requests, live status, the kit gate, gated views, inquiries and public JSON. |
| D1 | `DB` stores analytics. `LEADS_DB` stores leads and kit events separately. The committed config leaves the leads binding commented out. |
| KV | Optional namespaces keep the gated page (`KIT`), live status (`LIVE_KV`) and public JSON (`PUB`) separate. |
| Limits and bot checks | Worker limits and configurable bot checks protect collection and the kit. |
| Collectors and owner tools | Python collectors maintain local history. Owner tools produce reports, PDFs and Grafana exports. |

The hourly job handles retention, health checks, rollups and optional
publication. A separate optional two-minute trigger runs only the live
poller. The Worker can serve `GET /e/stats/<site>` and `GET /e/kit.json`
when `PUB` is bound and `STATS_KILL=0`. Only the public namespace is
passed to the JSON reader.

The Durable Object counter ledger, public KV renderer and Analytics Engine
writer for `ra_events` are implemented but inert in the committed config.
Counters default to D1 (`DO_COUNTERS=0`). See [Storage](Storage.md) for the
owner's Cloudflare gates G0 through G8 and the three migration baselines.

## Diagrams

1. [Architecture overview](diagrams/01-architecture-overview.md) shows where each part runs.
2. [Data flow](diagrams/02-data-flow.md) follows analytics, leads and collector data.
3. [Deployment](diagrams/03-deployment.md) follows a release.
4. [The wall](diagrams/04-the-wall.md) separates public, gated and owner-only kit content.

## Why it is shaped this way

**A static site first.** The link page is plain HTML and two stylesheets, with
no script needed to draw it and no font or image from another host. A visitor
can read it with nothing else running, and a strict Content Security Policy can
stay on. The Worker exists only for what a static file cannot do: count a click,
count a view, check a bot, and gate a page.

**Failures are scoped.** Click and view switches stop collection while the
static links still work. Other routes have their own responses. For example,
the live switch serves unknown status. Missing leads storage closes lead
capture without diverting data to analytics. See [Operations](Operations.md).

**Retention runs before rollups.** A failed rollup cannot block the next
purge. Views and clicks have different retention windows. Reports mark
missing collection intervals as gaps.

**An engine and an instance, in two repositories.** The engine is public and
versioned. Your instance is a private repository with your config, media and
deploy workflow; it pins an engine release by digest and commit. A pinned digest
cannot be moved the way a tag can, and an update is a pull request you can read.
See [instance-repos.md](../instance-repos.md).

**The wall is structural.** The kit has a public half and a gated half. Each is
rendered from its own projection of the config and written to its own directory,
so a template cannot reach a field of the other half. A search of every public
file for each gated value is a second layer, and it fails the build on a hit.
See [kit.md](../kit.md#the-wall-between-the-two).

**One shared deploy.** The Worker deploy is a reusable workflow, so the engine's
own test deploy and an instance's deploys share one implementation. The
Cloudflare token comes from the secret manager over GitHub OIDC, not from a
GitHub secret.

**Secrets stay out of the repo.** The Worker secrets (such as the visitor hash
key and the kit signing key) are set with `wrangler secret`, never in
`wrangler.toml`, which holds placeholders only.

## Future work

Issue #1219 covers collector snapshots in two additional D1 databases,
Access-protected ingest and R2 imports. The separate domain for the
Turnstile helper remains a fallback. The current builder produces a
sandboxed helper at `/e-frame/`.

## Sources

- [Worker dispatch and jobs](../../worker/src/index.ts) and [binding defaults](../../worker/wrangler.toml)
- [Site design](../design.md), [instance repositories](../instance-repos.md) and [kit](../kit.md)
- [Helper page](../../src/reach_around/site/beaconframe.py) and [storage design](../design/storage-architecture.md)
