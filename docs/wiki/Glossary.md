<!-- SPDX-License-Identifier: Apache-2.0 -->
# Glossary

Repository check, 2026-12-20, main at `95648816`. The latest stable version is `0.2.2`. The latest preview in the changelog is `0.3.0-rc.20`. This page includes unreleased code and makes no deployment claim.

Read [Concepts](Concepts) for how the pieces fit together.

## The page and the kit

**Link page.** The public page a visitor opens from your bio. It is built ahead of time as plain static files: a header, one or more tabs, and the blocks inside them.

**Tab.** One page of the link page, such as Home or Support. A site has one or more tabs, and each tab holds a list of blocks. Tabs are set in the config file.

**Block.** An item on a tab, such as a link, section, image or live stream status. See [the config reference](../config.md) for the available types and layouts.

**Kit (media kit).** A pair of pages for brands and partners, with matching PDFs. The public page shows a name, a short description and headline numbers. The gated page holds the detail you only want to show people who pass the gate. See [Concepts](Concepts#the-media-kit-and-its-gate).

**Media kit gate.** The short form a visitor completes to see the gated kit page: an email address and a bot check. Passing it unlocks the gated page in that browser. The gate is off unless you turn it on in the config.

**Lead.** The record the gate keeps when someone submits it: the email address as typed (lowercased), a two-letter country code, timestamps and the kit events tied to that lead. It proves only that someone typed the address; the address is not verified. Leads are deleted after a retention period, 30 days by default and never more than 365.

**Measure.** A kit value with a unit, date, audience and trust label. The build compiles the configured figures into measures. The registry defines each key, its unit, default audience and any formula. The owner can export the displayed measures to a private file for sponsor work.

**Trust label.** The short tag printed next to every number in the kit. There are exactly three: API (read from the platform's API), Hand-kept (typed by the owner or imported) and Estimate (the owner marked it as an estimate). The label is decided in code at build time, never in a template.

**Floor (privacy floor).** The rule that a count of 1 to 4 is never printed. It prints "Under 5" instead. Zero prints as zero and 5 prints as 5. The floor protects small groups from being singled out in a published number.

**Public PDF and private PDF.** Two exports of the kit. The public PDF carries only what the public page may show. The private PDF is the complete version for the owner's own offline use.

## The wall and its levels

**The wall.** The structural boundary between what is public and what is gated. The public kit page is built from a public projection of the config and the gated page from a gated projection, written to two separate directories, so a template cannot reach a gated field. The build also searches every public file for gated text and stops if it finds any. See [Concepts](Concepts#what-the-wall-guarantees).

**Public.** Visible to anyone who opens the site, including the public kit page and the public PDF.

**Gated.** Visible only to a visitor who passed the kit gate. This includes partners, case studies, rates and testimonials. The gated page is kept apart from the public output.

**Private.** Never published. It stays in your config or on your machine, such as the private PDF, the owner report and settings that only control the build.

## Numbers and history

**Collector.** Code that reads counts from a platform API during refresh. The optional fediverse collector reads public Bluesky and Mastodon-compatible feeds and stores a separate snapshot for the kit.

**Numbers file.** Your own file of current counts per platform. The site build reads it to print counts on the link page and in the kit. A refresh writes to it; you can also edit it by hand.

**Snapshot.** A reading at a point in time. For example, the kit uses a complete fediverse snapshot up to 30 days old and falls back to typed figures when no usable snapshot exists.

**History store.** A file of dated readings. Routine updates append records. The instance template permits a controlled, labeled rewrite for retention (#619).

**Era marker (era).** A label on records either side of a break in what a number means, such as a platform changing how it counts subscribers. It stops a reader from taking the jump for growth. You add one with `--era` when you type a value or mark a fetched record with a correction.

**Cutover.** The day you switch your real bio link from the old provider to Reach Around. The config can carry a `cutover_date` (a UTC calendar day), which the kit shows as "Live since". The `docs/cutover-runbook.md` file walks through the switch.

**Parity.** Whether the new page has every link the old page had. `reach-around parity` compares a built site against a link list exported from the old page and reports what is missing, extra or changed. It reads local files and makes no network call.

**Rollup.** The daily summary of page views and clicks. Raw events are folded into per-day totals and then deleted after a short keep window.

**Beacon.** The small request a page sends so the Worker can count a page view. The route stores no IP address, user agent or referrer URL. Measurement has limits and a configurable bot check.

**Bot check.** A configurable check that separates likely-human from automated traffic on the gate and on measurement. Which check runs is a setting.

**GPC and DNT.** Global Privacy Control and Do Not Track. Either signal stops the Worker from counting the click or page view.

## Staying up

**Kill switch.** A setting that disables a feature. For example, disabled click and view routes return an empty success without collecting events. See [Concepts](Concepts#how-it-stays-up).

**Budget.** A limit on resource use, such as the daily database writes available on a hosting plan.

**Gap.** A stretch with no collected data, reported with a reason. Reach Around prints a gap, not a zero, because a zero would claim that nothing happened.

## Where the code lives

**Engine.** The public repository containing the config loader, static builder, Worker and command line tools. Releases include a container image.

**Instance repo.** Your own private repository: your `site.yaml`, images and the workflow that deploys them. It holds no engine code and only says which engine release to use. See `docs/instance-repos.md`.

**Worker.** A Cloudflare Worker, a small program that runs at Cloudflare's edge. Reach Around uses one for the media kit gate, click and view counting, lead retention and the live status route. The rest of the site is static files.

## Cloudflare services

**D1.** Cloudflare’s SQLite-based database. The Worker separates analytics (`DB`) from gate leads (`LEADS_DB`). The checked-in Worker configuration leaves the leads binding as a template.

**KV.** Cloudflare’s key-value store. The gated kit and live status can use separate namespaces. The new public namespace (`PUB`) for aggregate statistics and the public kit projection is unbound and its read routes are disabled.

**Durable Object.** A Cloudflare object with persistent state. The Worker implements `CounterLedgerDO` for frequently updated counters. It is off by default and the binding is a template. D1 remains the default.

**Analytics Engine.** A Cloudflare service for analytics data. The Worker includes an hourly writer for separate view and click totals with small groups combined or suppressed. The dataset is unbound, so the writer is inactive.

**R2.** Cloudflare object storage. The design proposes R2 for snapshot imports (#1219). The Worker configuration has no R2 binding.

## Related pages

See [Storage](Storage) for owner approvals, [Architecture](Architecture) for the components and [Operations](Operations) for routine checks.
