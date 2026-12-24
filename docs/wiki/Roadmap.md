<!-- SPDX-License-Identifier: Apache-2.0 -->
# Roadmap

Checked against main at `95648816` on 2026-12-20. This is a source and release snapshot. It does not verify running deployments, current issue status or delivery dates.

Reach Around is alpha. The [README](../../README.md) lists `0.2.2` as the latest stable release. The [changelog](../../CHANGELOG.md) lists `0.3.0-rc.20` (2026-12-13) as the latest preview. Changes in `changelog.d/` came later. Check the engine version pinned by your instance before relying on a feature.

## What exists

### Released versions

The changelog lists these as published: `0.1.0` (2026-10-24), `0.2.0` (2026-10-25) and `0.2.2` (2026-11-06). `0.2.1` was tagged but never released because its image scan failed; use `0.2.2` (changelog, `0.2.2` and `0.2.1`).

- A static link page builder with tabs, a strict config loader, a generated privacy page, click counting by `ping` with a beacon fallback, a loopback-only live preview, and a container image with a release workflow (changelog, `0.1.0`).
- `reach-around check` for config validation, a `platforms` block, an `email` block that never puts the address in the page, a 404 page, content-hashed asset names (#155), a footer credit that can be turned off, and `counts refresh` for follower counts (changelog, `0.2.0`).
- Optional page-view counting and a daily rollup in the Worker (changelog, `0.2.0`).
- A single-page `sections` layout (#220) and a local editor with forms, undo and redo (#172, #173, #188, #189, #190, #191), plus a daily counts refresh workflow in the instance template (changelog, `0.2.1`).

### Pre-release: the 0.3.0 candidates

The candidates through `0.3.0-rc.20` include the following changes.

- Link page: the smart stack layout (#573), group styles (#672), live badges on Watch links (#673), spoke pages (#676), a support page built by the engine (#683), optional border frames (#444, #448, #467, #469) and old tab and `/socials` redirects (#341, #356).
- Media kit: a public page and a gated page behind a gate form, a private PDF and a public-half PDF, structured demographics, case-study cards, recent posts, a business inquiry form, a trust label on every kit number, and a first screen redesign (#256, #267, #425, #547, #550, #548, #492, #626, #684).
- Numbers: collectors for Bluesky, Mastodon-compatible servers, GitHub, Discord, Matrix and YouTube (changelog, `0.2.0`), plus Twitch, TikTok, Instagram and Threads follower sources (#385, #388, #387), an append-only social-stats history store (#383), a token health report (#390), and a token sink for unattended refresh (#464).
- Reports: `reach-around report` with funnel, geography, devices, a dark owner page, a unified history report, privacy floors for small cells, a Grafana local-store export and a source-attributed click funnel (#262, #368, #369, #398, #397, #335, #329, #331).
- Safety and operations: kill switches, analytics health alerts, backups with a restore drill, a deploy smoke check and a dump check (#401, #402, #400, #403, #272). The click and beacon routes honor Global Privacy Control and Do Not Track (#599).
- Deployment: a reusable Worker deploy workflow (#596) and the instance repo model with a pinned engine release (see [instance-repos.md](../instance-repos.md)).

### More features in the candidates

- The smart stack uses a deck of tiles (#677). Support pages can include QR codes (#713, #688). The kit has a consulting link, dark PDF theme and updated page breaks (#686, #687, #749).
- The kit compiles figures into measures with dates, units, trust labels and visibility rules. It includes Twitch and Kick cards with hand-kept viewer figures, fediverse cards, a private measures export and hand-kept entries (#628 through #633). The optional fediverse collector reads public Bluesky and Mastodon-compatible feeds (#940, #942). See [the kit reference](../kit.md).
- Sponsor tools include rate cards, offer comparison, local quotes, PDF invoices, deal tracking, reminders and outreach drafts. Optional AI draft providers have spending controls. The project does not process payments (`0.3.0-rc.16`, #637 through #640, #644, #646, #647).
- Privacy changes include a fixed notice, a gate form notice, masked addresses in alerts by default, stricter imports, lead access and erasure tooling (#781) and a separate leads database (#777 through #780, #784, #772). Measurement has limits and a configurable bot check. Hardening is tracked.
- The instance template uses the reusable Worker deploy workflow (#694) and supports a labeled history rewrite for retention (#619). The edge configuration includes a plan-only OpenTofu module (#613). The Python CI workflow enables parallel tests (#826). The wiki has a [Home](Home) page and a sync workflow (#915).

### Unreleased changes on main

The [change fragments](../../changelog.d/) separate the following work from the preview image.

- The analytics, leads and local observations stores have baseline migrations. Schema checks, per-handler database measurements and retention tests accompany them (#1211 through #1215, #1220). The deploy budget and cost calculator use the revised page-view write estimate (#1223).
- The Worker implements Durable Object counters, hourly Analytics Engine totals and public KV reads for statistics and kit data (#1216 through #1218). All three are inactive in the checked-in configuration. D1 remains the default for counters.
- The kit can use collected Instagram, TikTok and Threads history for gated analytics (#1257). The optional gated YouTube tab and private PDF use public Data API statistics. YouTube Analytics stays private (#1258).
- Local operations include a dry-run-first secret sync and checks for image pin drift and release age (#1231, #1232).

## What still needs a decision or deployment

- **Storage.** The [storage design](../design/storage-architecture.md) requires owner approval for Cloudflare changes. G0 through G2 cover billing controls, Workers Paid and staging databases. G3 through G5 cover Durable Objects, public KV and Analytics Engine. The snapshot databases, R2 imports and protected ingest route remain design work under #1219 (G6 through G8). A real staging measurement run has its own approval (G9). See [Storage](Storage).
- **Cutover.** The [runbook](../cutover-runbook.md) separates production deployment and observation from moving visitors. The existing site keeps serving traffic during the soak. Connecting APIs, importing history and switching DNS follow separately with owner approval (#1234).
- **Platform coverage.** The [provider registry](../../src/reach_around/counts/providers.py) has no Facebook collector. Twitch and Kick concurrent viewer metrics still require dated manual entries. The [parity record](../research/beacons-parity.md) tracks earlier goals and decisions.

## What is not planned

These are recorded owner rulings from the parity record. They can be reversed; a ruling is not a law (`docs/research/beacons-parity.md`, "Deliberately not included").

- A website builder, automated replies to social messages and comments, digital product sales, email and campaign marketing tools, audience groups and a general contact list, and sign-up forms beyond the media kit gate and the business inquiry form (owner ruled 2026-11-06).
- A per-link menu (parity record: deliberately not included in v1).
- For v1 specifically, the emailed unlock link for the media kit gate, which is deferred to a later version, and network-type analytics (VPN, hosting and similar classes) in the report (cutover slice plan, non-goals, `docs/superpowers/plans/2026-11-06-cutover-slice.md`).
- Building cross-site visitor profiles or joining analytics to individual leads. See [the analytics data limits](../audience-analysis-privacy.md).

## Where to look next

See [Operations](Operations), [Costs](Costs), [Troubleshooting](Troubleshooting) and the [FAQ](FAQ).
