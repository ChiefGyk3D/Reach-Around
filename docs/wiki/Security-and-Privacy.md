<!-- SPDX-License-Identifier: Apache-2.0 -->
# Security and privacy

Checked against main at `732b4ef1` on 2026-12-24. This page covers repository
code, including unreleased changes. Reach Around is pre-release and nothing
here implies a live production deployment.

This page is the public overview of what Reach Around collects, what it does not,
how the public and gated parts of a site are kept apart, and how long data lives.
It is written to be honest about the current state. Anything not built yet is
labeled planned, and the section "What is not done yet" lists it in one place.

Reach Around is open source. The privacy page a site shows its visitors is
generated from the site's own config, so it follows what is switched on. This page
describes the engine's defaults and behavior; your own site's generated privacy
page is the statement for your visitors.

## Not legal advice

Nothing here is legal advice, and nothing here says a site is compliant with the
GDPR, the CCPA or any other law. Whether a given site meets those laws depends on
who runs it, where its visitors are, and what the operator adds. The project
owner has a separate legal review of these questions in progress and has not
published a conclusion. If you run a site that collects a visitor's email address
or measures visitors, get your own legal advice for your own situation.

## What is collected

What a site collects depends on which features its config turns on. With
everything off, the generated privacy page says the site collects nothing.

- **Link clicks (on by default).** The link that was clicked, a source label from
  the site's own fixed list, the hour (rounded), and daily counts by link, source
  and country. A raw click row carries no country. Source, country, landing page
  and previous page are never stored together in one row.
- **Page views (when the analytics feature is on).** The page, a closed source
  label, the referring host only, a coarse window-size letter, the hour,
  browser, operating system, device kind and language, a location level (default
  `region`; raw view rows store country and at most region, never city; when
  `city` is enabled, city counts live only in a separate daily aggregate total),
  and a bot class. A short-lived daily code lets the site count unique visitors;
  it is made from a keyed hash, changes every day and is deleted at the end of
  the day. The address behind it is read in memory and is not stored.
- **Kit gate (off by default).** The email address a visitor types to unlock the
  media kit, a two-letter country code from the edge, timestamps, and hour-rounded
  "unlocked", "viewed" and "verified" records tied to that entry. Leads and kit
  events are stored in a separate leads database (`LEADS_DB`), apart from the
  analytics database. The gate sets one `HttpOnly`, `Secure`, host-only unlock
  cookie (`__Host-ra_kit`, `SameSite=Lax`, 24-hour default lifetime) that
  remembers the unlock without analytics.
- **Live status (when a live block is on).** The page asks the site for the current
  stream status (Twitch, Kick, PeerTube, or Owncast) and gets back whether each
  stream is live, timestamps, and a fixed status code. The site sets no cookies
  and stores no identifier from these requests. Embedded stream players use a
  click-to-load facade, so the streaming platform sees the visitor's IP address
  only after the visitor clicks to play.
- **Inquiry form (if you use it).** Available behind the media kit gate and
  requires a valid unlock cookie. It collects a name, optional email, brand,
  budget, and details. The Worker does not store what is typed; it delivers it
  once to each configured Discord or Matrix room (email delivery is planned, not
  yet shipped). Delivery happens only for rooms configured for the
  `inquiry_received` event; a destination that does not list that event in
  `ALERTS_CONFIG.events` receives nothing.
- **Owner alerts (off by default).** A short notice to a Discord room or Matrix
  room (the working channels today; email delivery is planned, and the shipped
  email provider registry is empty) when someone unlocks the kit, an inquiry
  arrives, or a health event triggers (the `lead_captured` event type is defined
  in config and alert formatting, though the kit gate currently emits
  `kit_unlocked`). The visitor address setting defaults to
  `masked` (`full`, `masked`, or `none` are supported). When `ALERT_DEDUP_KEY`
  is configured, a short-lived keyed hash in `alert_dedup` suppresses repeat
  notices for 10 minutes (if `ALERT_DEDUP_KEY` is unset or too short, alerts
  still send with deduplication disabled); alert copies in a chat service sit
  outside the Worker's automatic retention.

## What is not collected

These limits apply to every analytics table, log, cache, queue and export (the
full list is in the [audience-analysis privacy page](../audience-analysis-privacy.md)):

- No full or partial IP address is stored.
- No user-agent string is stored as such, and no fingerprinting signal is used.
  The site keeps a coarse browser, system and device class, not the raw header.
- No cross-site or third-party identifier, and no third-party trackers or ad
  scripts on the public site.
- No cookie, `localStorage`, `sessionStorage` or `IndexedDB` value is used to
  recognize a returning visitor.
- No analytics row is joined to a person: not an email, account, handle, lead or
  donation.
- No precise location: no coordinates, postal code, network number or organization.
- No full referrer URL and no query string.
- No sale or sharing of data. The lead list is not exported to partners.

By default, clicks and views from a browser that sends Global Privacy Control or Do Not Track
are not counted or stored. The site's own script sends nothing for those visitors,
and the server discards an unmarked request that still carries the signal. With `count_opted_out: true`, the site may count the page viewed and/or link clicked, depending on which measurements are enabled, in separate anonymous weekly totals without a visitor code, location or referral labels. Weekly totals are eligible for deletion after 90 days. The link still
opens. This covers the site's own script and the server; it cannot cover another
script a site owner adds to the page.

## The wall between public and gated

A Reach Around site has a public side and a gated side, and they are built apart:

- The public site is static files. The page works without JavaScript; with the
  default `click_tracking: true` it includes the small `click.js` script (turn it
  off with `features.click_tracking: false`). It also
  escapes every config value it prints so text from a config file cannot become
  markup, and ships strict Content-Security-Policy headers.
- Gated kit content is built into a separate owner-only directory (`--gated-out`,
  never inside the public output) and checked so gated values do not leak into
  public files. It lives in a separate KV store behind the Worker and is served
  only from `/k/view` with `Cache-Control: private, no-store` to a visitor
  holding a valid unlock cookie whose session is active. A failed check returns
  a fixed redirect that does not say which check failed.
- Lead records live in a dedicated leads database (`LEADS_DB`) separate from the
  analytics database (`DB`). The Worker verifies that separation before lead
  reads, writes, or purges and fails closed if separation is not proven.
- Nothing is written to D1 (`LEADS_DB` or `DB`) before the bot check passes at
  the gate (only transient per-client and per-coarse-network rate-limiter checks
  run ahead of Turnstile).
- Public totals and kit numbers are floored: counts of 1 to 4 are hidden (printed
  as "Under 5" in the kit), and table margins are computed from the cells that
  are safe to show, so a hidden number cannot be recovered by subtraction.
  YouTube Analytics data stays private and is refused in the kit and PDFs; the
  optional gated YouTube tab reads public YouTube Data API statistics only.
- Optional public JSON read routes (`/e/stats/:site` and `/e/kit.json`), Durable
  Object hot counters, the Analytics Engine writer, and collector snapshot
  storage are built inert behind switches and unbound by default pending
  owner-approved resource changes.
- Local builds and exports isolate privileges too: the container image runs as
  fixed non-root user `10001:10001` with a read-only root filesystem, digest-pinned
  base images, and hash-verified Python dependencies. Rootless Podman Quadlet
  units keep local Grafana bound to loopback with mount-based secrets. Local
  media kit PDF generation runs inside network-namespace isolation
  (`--isolation netns`), strips PDF and image metadata, and scans rendered text
  for excluded private values before writing owner-only output.

For the reasoning and the code behind these, see
[privacy by construction](../education/privacy-by-construction.md),
[escaping and no JavaScript](../education/escaping-and-no-js.md),
[CSP and overrides](../education/csp-and-overrides.md),
[container security](../containers.md) and the
[architecture page](Architecture).

## Retention

| Data | How long | Notes |
|---|---|---|
| Lead (email, country, timestamps, kit events) | 30 days by default; the owner can set 1 to 365 | Stored in the separate leads database (`LEADS_DB`). Counted from creation; seeing the address again does not extend it. The kit events go with the lead. |
| Raw page view records | 7 days by default; at most 90 | A day's records can wait until they are added to the daily totals, but never more than three times the keep window and never more than 90 days. Optional city daily totals follow the same schedule. |
| Daily unique-visitor code | Deleted at the end of the UTC day | Not a stored identifier of a person. |
| Hourly click records | 90 days | Fixed. The privacy page cannot promise a different number. |
| Daily counts | 90 days | Aggregate only. |
| Anonymous weekly totals (when `count_opted_out: true`) | Eligible for deletion after 90 days | Aggregate only; no visitor code, location, or referral labels. |
| Monthly totals | Up to 25 months | Aggregate only. |
| Alert deduplication hashes (when owner alerts and `ALERT_DEDUP_KEY` are configured) | Suppress repeats for 10 minutes | Keyed hashes in `alert_dedup`; removed when a later alert is processed or cleared by the owner (including during `reach-around leads delete --finish`). If `ALERT_DEDUP_KEY` is unset or too short, deduplication is disabled. |
| Unlock cookie | 24 hours by default, set by the Worker | `HttpOnly`, `Secure`, `SameSite=Lax`, host-only (`__Host-ra_kit`); not readable by page scripts. |

The retention number on a site's privacy page, the build manifest and the Worker
all come from one config value, and a deploy stops if they disagree, so the page
cannot promise one period while the purge uses another. Cleanup runs on a schedule
and is bounded, so a deletion can lag by hours, or by days after a large backlog.

Not covered by these windows: the hosting provider's own recovery copies and logs
(such as D1 Time Travel), copies of owner alerts sitting in a chat service or
mailbox, and anything an operator exported by hand. The operator-side detail,
including access (`reach-around leads show`) and two-step deletion
(`reach-around leads delete`), is in the
[privacy and retention guide](../privacy.md).

## What the visitor sees

- A generated privacy page, built from the site's config. It lists each thing the
  enabled features collect, why, and for how long, and removes an item when its
  feature is turned off.
- A mandatory fixed privacy notice section on the generated privacy page covering
  controller identity and contact (both required when the kit gate or alerts are
  on), measurement limits, the unlock cookie, retention windows, legal basis,
  recipients (Cloudflare and configured alert services), configured bot checks,
  visitor rights (access, correction, deletion, objection, regulator complaint,
  and one-month response period), and a children's notice.
- A cookie notice only when an enabled feature actually sets a cookie (today, the
  kit gate). It works without JavaScript.
- A plain notice beside the email field on the kit gate form and retry page
  stating the lead retention period, that the address is not verified, shared,
  sold, or used for marketing, how to request deletion, the bot check and 24-hour
  unlock cookie, and a link to the privacy page.
- A normal, working link when a click is not counted because of a privacy signal.

## Bot checks

Two places use a bot check. The kit gate runs a check before it writes anything
to D1 (only transient rate-limiter checks run ahead of Turnstile).
Measurement also classifies traffic and counts likely bots apart from people, so
bots do not inflate audience numbers.

- **Kit gate.** Uses Cloudflare Turnstile and fails closed on verification errors.
  When a visitor uses the gate form, Cloudflare receives the visitor's IP address,
  user agent, and browser signals as part of that check. The generated privacy
  page names Turnstile.
- **Measurement.** Supports a configurable bot check (`analytics.bot_check`:
  `none`, `turnstile`, `pow`, or `both`, off by default) paired with short-lived
  stateless beacon tokens (off by default, with `observe` or selectable `enforce`
  mode on the Worker). When enabled, the generated privacy page discloses the
  configured check, and neither Turnstile nor the computational check runs for
  visitors whose browsers send Global Privacy Control or Do Not Track.

## Abuse and rate limits

Every public route that writes data is limited and fails closed. In words only:

- Each route has its own ceilings, and there is also a shared ceiling above them,
  so one busy or hostile source cannot use up the whole allowance.
- A per-client limit applies, built from a keyed hash of request fields that is not
  stored as a profile.
- Bot traffic gets a smaller allowance than human traffic.
- Daily write budgets protect the database from being filled on purpose or by
  accident.
- An owner can switch off a route for a site (or pause scheduled jobs) with a
  kill switch, without a deploy of new code. Public read routes are read-only,
  kill-switchable, and return no visitor data.
- Limits are tuned by the owner, and the exact numbers and internals are
  deliberately not published, because publishing them would help someone get around
  them.

## Reporting a vulnerability

Report a vulnerability privately through GitHub: on the repository's main page,
open the **Security and quality** tab and click **Report a vulnerability**. The
full policy, including supported versions (latest alpha `0.x` release and `main`
only; no backports), scope (engine, Worker, container image, and documentation),
and what to expect, is in [SECURITY.md](../../SECURITY.md).

- Do not post exploit detail, proof-of-concept code or stolen data in a public
  issue, pull request or discussion.
- If the **Report a vulnerability** button is not there, open a public issue that
  says only that you have a security report and want a private channel, and wait for
  the maintainer to reply.

## What is not done yet

Planned means decided or tracked, not built or not yet verified live. Nothing
here should be read as already true unless the engine on the main branch does it.
Each item below was checked against the code on main.

- **Remaining privacy wording refinements.** The fixed privacy notice now states
  that measurement cannot identify or match a visitor, while some older per-item
  wording (`VIEWS_KEPT`) and a few marked `TODO-copy` sentences remain to be
  refined.
- **Separate domain for the Turnstile helper frame and pre-enable checks.** The
  invisible Turnstile helper currently runs in an opaque-origin sandboxed frame
  on the site host; a separate-registrable-domain fallback (ADR 0010) is planned.
  Running the browser storage and accessibility checks is required before turning
  Turnstile measurement on for a live site.
- **Operator-run steps for access and deletion.** `reach-around leads show` and
  the two-step `reach-around leads delete` workflow (including database identity
  checks, schema checks, and `alert_dedup` clearing with `--finish`, #905) are
  shipped on main, and an automated schema test checks the erasure store
  inventory. Exporting D1 tables and applying the SQL file remain local operator
  commands (there is no web deletion endpoint, by design), and copies in chat
  services, mailboxes, hand-made exports, and D1 Time Travel recovery windows
  remain outside the tool and are handled through the checklist.
- **Gate email verification and revocation-floor CLI.** Planned for a later
  version. The gate stores the address as typed, with a notice, and does not
  verify it, and single-use emailed links are not built yet. Deleting a lead row
  revokes its unlock cookie and signing-key rotation works today, while a
  dedicated operator command for session revocation floors is still planned.
- **Operator compliance paperwork completion.** Fill-in templates for records of
  processing, DPIA screening, and breach response now live in
  [docs/compliance](../compliance/README.md). Each operator still needs to fill
  them in for their own deployment, record the hosting provider's data-processing
  terms, and have legal counsel review them.
- **No marketing mail to leads.** This is the owner's decision and is not enforced
  by code, because the engine has no feature to send marketing mail; the lead list
  is never exported or shared.
- **Threat model and hardening tracking.** The repository includes the
  [threat model](../security/threat-model.md), the
  [OWASP Threat Dragon model guide](../threat-model/README.md), and the
  plain-language [threat model walkthrough](../education/threat-model-walkthrough.md).
  Hardening is tracked in the project's issue list; this wiki page does not
  itemize open findings.
- **Live deployment and runtime verification.** Reach Around is pre-release.
  Live Cloudflare settings, production cutover, optional inert storage switches,
  and target-host container and systemd runtime behavior remain unverified until
  deployed and observed.
- **Legal review.** The owner's own review of the questions above is in progress.
  This page will not claim compliance before it is done.

## Where to read more

- [Security policy](../../SECURITY.md)
- [Privacy and retention guide for operators](../privacy.md)
- [Audience-analysis do-not-collect list](../audience-analysis-privacy.md)
- [Operator compliance templates](../compliance/README.md)
- [Threat model](../security/threat-model.md) and
  [Threat Dragon model guide](../threat-model/README.md)
- [Container and local runtime security](../containers.md)
- [Media kit reference](../kit.md) and [Deployment guide](../deploy.md)
- Teaching pages: [privacy by construction](../education/privacy-by-construction.md),
  [click endpoint](../education/click-endpoint.md),
  [config hardening](../education/config-hardening.md),
  [CSP and overrides](../education/csp-and-overrides.md),
  [escaping and no JavaScript](../education/escaping-and-no-js.md),
  [snapshot store](../education/snapshot-store.md),
  [threat model walkthrough](../education/threat-model-walkthrough.md)
- [Operations](Operations), [Architecture](Architecture), [Storage](Storage) and
  [Decisions](adr) (wiki)
