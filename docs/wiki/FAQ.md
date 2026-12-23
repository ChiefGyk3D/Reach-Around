<!-- SPDX-License-Identifier: Apache-2.0 -->
# FAQ

Checked against main at `95648816` on 2026-12-20. This page covers repository code, including unreleased changes.

Short, honest answers. Where the repository cannot back an answer, the page says so with the marker [OWNER INPUT NEEDED] and does not guess. Nothing here is legal advice.

## What is Reach Around?

An open-source (Apache-2.0) tool that builds a creator's link page, media kit and platform numbers from one config file, meant to be self-hosted with your own API keys (README). The visitor gets a static page; one small Cloudflare Worker handles the media kit gate, event collection, retention and optional features (README, "What it is meant to do").

It is alpha. The latest stable version is `0.2.2`. Config formats can change between releases, and there is no promised upgrade path. See the [Roadmap](Roadmap).

## How is it different from a link-in-bio service?

In general terms, a hosted link-in-bio service runs the page, the editor, the analytics and the billing for you. Reach Around is the other end of that trade:

- Your page is built from a config file that lives in your own repository ([instance-repos.md](../instance-repos.md)), and you deploy it to a host you control.
- A Worker in your Cloudflare account handles click and view counting. Measurement uses no tracking cookies. The optional media kit gate uses an unlock cookie.
- The numbers come from your own API keys and are kept in a history file in your repository (#383).
- The project requires no hosted Reach Around account. You can use the local editor and owner reports.

Neither model is better for everyone. If you want a page in ten minutes with no setup, a hosted service fits that and this does not. See "What do I give up?" below.

## Who is it for?

Reach Around was built mainly for the maintainer's own cutover away from a link-in-bio service. It is open sourced as a springboard, so other creators can use it as a starting point to build their own tools.

## Is there a hosted version I can pay for?

[OWNER INPUT NEEDED] Nothing in the repository offers or promises hosting. Whether the project will ever offer it is the maintainer's decision.

## What does it cost?

The software is free. Running it costs whatever your hosting plan and domain cost. The costs page has the worksheet and the published prices with their dates: [Costs.md](Costs.md).

Database writes affect which plan can support a site. The storage design budgets for Workers Paid. See [Costs](Costs) and the [deployment guide](../deploy.md) for planning assumptions.

## How hard is self-hosting?

The documented production workflow uses a Cloudflare account, a domain, a private [instance repository](../instance-repos.md) pinned to an engine version, secret storage and GitHub Actions. Some platform APIs require credentials. Check [token health](../token-health.md) for refresh warnings.

You can build the example page locally with a container and no Cloudflare account to see what you would get (README, "Run it with Docker or Podman").

An hours estimate for a first deploy is not something the repository can support. [OWNER INPUT NEEDED] The maintainer's own experience of the setup time goes here.

## Who owns my data?

You control the config and history in your repository and the analytics database in your Cloudflare account. A separate database holds gate leads when configured. Exports include a local store for Grafana (#335) and an analytics archive (#399).

The project sets no third-party analytics and no per-visit identifiers beyond a daily hash, and the do-not-collect list is public ([audience-analysis-privacy.md](../audience-analysis-privacy.md)). If you run the media kit gate you hold visitor email addresses, which makes you responsible for them: retention and deletion are covered in [privacy.md](../privacy.md). Whether a law such as GDPR or CCPA applies to you is a question for you or a lawyer. [OWNER INPUT NEEDED] The maintainer's stated stance on those laws goes here.

## What do I give up?

- **Convenience.** You set up, deploy and update it yourself, and you watch it. Routine work is in [Operations.md](Operations.md).
- **Stability.** Alpha means breaking changes between releases (changelog header).
- **Features a hosted service may have.** These are recorded decisions, not gaps by accident: no website builder, no automated replies, no digital product sales, no email marketing, no audience groups, no sign-up forms beyond the media kit gate and the business inquiry form (owner rulings 2026-11-06, `docs/research/beacons-parity.md`). See [Roadmap.md](Roadmap.md), "What is not planned".
- **Real-time everything.** Some platforms have no API for the numbers you want, so you type those by hand with a date and the report warns when they are old (`docs/operations.md`).
- **A support desk.** [OWNER INPUT NEEDED] Whether and how the maintainer answers questions or fixes issues, and any response commitment, is his to state.

## Can I move my existing page over?

The repository has two tools for it: `reach-around parity` compares the links on your built site with a list exported from your old page (#340, [parity.md](../parity.md)), and a strict importer reads a Link in Bio history export so your old numbers can sit beside new ones (#376, [beacons-history-import.md](../beacons-history-import.md)). The cutover runbook is [cutover-runbook.md](../cutover-runbook.md).

## Which platforms can it count?

The [provider registry](../../src/reach_around/counts/providers.py) covers Bluesky, Mastodon-compatible servers, GitHub, Discord invites, Matrix, YouTube, Twitch, TikTok, Instagram and Threads. The optional fediverse collector also reads public posts and interactions from Bluesky and Mastodon-compatible accounts. Facebook has no entry in the registry. You can enter other figures with an `as_of` date.

Coverage varies by metric. The kit accepts dated Twitch and Kick viewer figures by hand. Unreleased changes add collected Instagram, TikTok and Threads analytics to the gated kit and an optional YouTube tab using public Data API statistics. YouTube Analytics stays private. See [the kit reference](../kit.md).

## Can I work with sponsors?

The preview includes rate cards, offer comparison, local quote and invoice generation, a deal pipeline, reminders and outreach drafts. The drafts require your review. Reach Around processes no payments. See the [changelog](../../CHANGELOG.md) for the `0.3.0-rc.16` changes.

## Is it ready for production?

The latest preview in the changelog is `0.3.0-rc.20`. The Durable Object counters, public KV routes and Analytics Engine writer came later and remain inactive pending owner-approved Cloudflare changes. The [cutover runbook](../cutover-runbook.md) separates deploying and observing production from switching traffic. This repository check establishes no live deployment or production readiness. See the [Roadmap](Roadmap) and [Storage](Storage).

## Is it safe?

The repository now includes a [security policy](../../SECURITY.md). The
owner prompt below predates that file.

It is built to fail closed and to keep the visitor's data small. Hardening is tracked in the issue list; the wiki does not itemize open findings. To report a problem privately, use the repository's private vulnerability reporting if it is enabled. [OWNER INPUT NEEDED] The project has no security policy file today; the maintainer should confirm the reporting route.

## How do I contribute?

Start with [CONTRIBUTING.md](../../CONTRIBUTING.md), which covers the local gate and CI. The project tracks every task as an issue on its board (README, "Status").

## Something is broken

See [Troubleshooting.md](Troubleshooting.md).
