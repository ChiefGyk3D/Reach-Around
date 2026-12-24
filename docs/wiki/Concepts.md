<!-- SPDX-License-Identifier: Apache-2.0 -->
# Concepts

How the pieces of Reach Around fit together, in plain language. Terms in bold are defined in the [Glossary](Glossary).

Repository check, 2026-12-20, main at `95648816`. The latest stable version is `0.2.2`. The latest preview in the changelog is `0.3.0-rc.20`. This page includes unreleased code and makes no deployment claim.

Reach Around is Apache-2.0 software in alpha. Config formats can change between releases and there is no promised upgrade path.

## What Reach Around is

Reach Around is an open-source tool for creators who want to own their link page, media kit and audience numbers. You describe your page in a config file. A builder turns the config into static files. A small Cloudflare Worker handles the few things that need a server: the media kit gate, click and view counting, lead retention and live status. You run it yourself with your own platform credentials. There is no hosted version.

See the [Roadmap](Roadmap) for the difference between releases, preview builds and changes that currently require a source checkout.

## The instance model

Two repositories are involved.

- The **engine** is the public repository. It contains the builder, Worker and command line tools. Releases include a container image.
- Your **instance repo** is private. It holds your `site.yaml`, images, overrides and the workflow that deploys them. It contains no engine code; it pins one engine release.

Updating means changing the pinned release in your instance repo and letting its workflow rebuild. The model is described in `docs/instance-repos.md`.

## What runs at build time and what runs at the edge

At build time, the builder reads the config and available numbers, validates them and writes static files. It keeps gated HTML separate from public output. You can generate the kit PDFs separately with `reach-around kit pdf`. The site build can run in a rootless container without network access.

At the edge, the visitor gets static files and nothing else, unless a feature needs the Worker. The Worker:

- authorizes the media kit gate and serves the gated page from KV,
- counts clicks and page views and rolls them up into daily totals,
- deletes leads and raw events after their retention period,
- answers the live status route, and
- sends owner alerts when something needs attention.

The Worker uses D1 for analytics and a separate D1 binding for leads. KV can serve the gated kit and cache live status. The new Durable Object counter, public KV routes and Analytics Engine writer are implemented but inactive in the checked-in configuration. Enabling them requires owner-approved Cloudflare changes. See [Storage](Storage) for the approval gates and the separate plan for snapshot ingestion.

[Architecture](Architecture) shows how the services fit together.

## What is collected and what is never collected

The generated privacy page combines a fixed notice with entries for enabled features. Review it alongside the deployed settings and any services you add.

When on, the Worker collects:

- Click counts per link, with the visitor's country. No IP address is stored.
- Page views grouped by site and page with coarse source, device and geographic categories. Raw view times are rounded to the hour and geography defaults to region. Optional city counts use daily aggregates only. The click and view routes honor GPC and DNT.
- Leads, only if the media kit gate is on: the typed email address, a country code, timestamps and the kit events tied to the lead. Leads are kept for 30 days by default and never more than 365.

Analytics rows exclude raw IP addresses, user-agent strings and full referrer URLs. The gate uses an unlock cookie and records a submitted email separately. Passing the gate does not verify mailbox ownership.

The default raw view window is seven days. If rollup falls behind, unprocessed rows can stay longer, up to three times the configured window or 90 days, whichever comes first. Reports flag gaps when coverage is incomplete.

See [Security and privacy](Security-and-Privacy) and the [analytics data limits](../audience-analysis-privacy.md).

## The media kit and its gate

The kit is two pages for two audiences. The public page shows your name, a short description, headline numbers and recent posts to anyone. The gated page holds detail you only want brands to see: partners, case studies, rates, testimonials, audience demographics and a disclosure statement.

The gate is a short form with an email address and a configurable bot check. A visitor who passes it gets a browser cookie that unlocks the gated page. The Worker records a **lead** for each submission, subject to caps. If the gate is off, there is no gated page.

The builder compiles kit numbers into **measures**. Each measure has a unit, date, audience and **trust label** (API, Hand-kept or Estimate). The registry defines each measure and its formula where applicable. A derived figure carries the weakest label among its inputs. A gated input stays gated.

The kit also applies the **privacy floor**: no count of 1 to 4 is printed, and totals, changes and demographic shares are held back when printing them would reveal a hidden small number.

Generate a private PDF for offline use or choose the public export to share just the public content. The owner-only `kit-measures.json` export contains the public and gated measures for a matching build. Keep it outside the site and gated directories.

The field list is in `docs/kit.md` and `docs/config.md`.

## What the wall guarantees

The **wall** separates three levels of visibility.

| Level | Who sees it | Examples |
|---|---|---|
| Public | Anyone | Kit title and description, headline numbers, the public PDF |
| Gated | A visitor who passed the gate | Partners, case studies, rates, testimonials, demographics |
| Private | Only you | The private PDF, the owner report, fields that only control the build |

What the build enforces:

1. The public and gated pages are rendered from two separate views of the config, so a template cannot reach a gated field.
2. The two outputs go to separate directories that may not overlap, compared by filesystem identity, not by name.
3. Before anything is written, the build searches every public file for each gated value, including decoded forms (HTML entities, URL encoding, JSON and CSS escapes). A hit stops the build and names the field, never the text.
4. The gated page may not load remote resources, so opening it sends nothing to a third party.

What the wall does not guarantee: the search cannot catch every transformation a custom template might apply, and values under 6 characters are not searched. If you override the kit templates, review them as code that handles gated-adjacent text. These limits are written down in `docs/kit.md`.

## How numbers get in

Numbers reach the link page and the kit by three routes.

- **Collectors.** A refresh reads configured platform APIs and can record history. The optional fediverse collector reads public Bluesky and Mastodon-compatible feeds. A complete snapshot at most 30 days old can replace a typed entry. Missing or stale data leaves the typed entry available.
- **Hand-kept entries.** You type a value with a date. It prints as Hand-kept. This is the route for platforms with no usable API.
- **Imports.** You can import history exported from a previous provider. Imported numbers print as Hand-kept, with the export named in the line.

The kit can show collected Instagram, TikTok and Threads figures behind the gate. The optional YouTube tab uses public Data API statistics on the gated page and in the private PDF. YouTube Analytics stays private. For Twitch and Kick, enter viewer figures with the period they cover. See [the kit reference](../kit.md).

A missing stretch is a **gap**. Treating it as zero would understate the audience.

## How history and eras are labeled

The **history store** normally appends dated readings and corrections. The instance template also allows a labeled rewrite that replaces selected readings with tombstones under its retention rules (#619).

When a platform changes what a number means, you tag the records on either side with an **era marker**, so no one reads the jump as growth. The research notes record examples: a platform adding gifted subscriptions to its subscriber count, and a platform changing its view definition.

The **cutover** is the switch to the new public site. The `cutover_date` setting supplies the UTC day for the kit’s "Live since" line. The `parity` command checks supported external links against an export. It skips the tab bar and footer and does not visit destinations.

All stored and reported times are UTC.

## How it stays up

Reach Around is designed to fail closed and to say so when it does.

- **Kill switches.** Operators can pause click or view collection. Those routes answer with an empty success while disabled. Other features have their own shutdown behavior.
- **Budgets.** Measurement has limits and a configurable bot check. The deploy check compares projected database writes with the available quota.
- **Health alerts.** An hourly job can tell you when a rollup is late, when views stop arriving on a site that had some, or when a budget is near its limit. It cannot tell you the job itself stopped, so use an external uptime probe on the public page.
- **Backups and restore.** Export the database before any schema change. Migrations only go forward. The restore drill is in `docs/backup-restore.md`.

Measurement has limits and a configurable bot check, so a count is an estimate of human traffic, not a census. The runbook is `docs/failure-modes.md`.

## What it costs

Hosting costs depend on the Cloudflare plan and usage. The storage design budgets for Workers Paid and requires owner approval before spending. See [Costs](Costs) for the dated rates and worksheet.

## Where to go next

- The [Glossary](Glossary) for any term above.
- [Operations](Operations) for routine checks.
- `docs/` in the repository for the reference pages that exist today.
