<!-- SPDX-License-Identifier: Apache-2.0 -->
# Sponsor system guide

Reach Around includes an owner-side sponsor toolkit: a structured rate card,
pricing formulas, a build-time gated sponsor price table, negotiation and offer
calculators, offline quote and invoice PDFs, a local deal pipeline with
reminders, deterministic outreach drafts, and an optional budget-capped AI
drafting helper.

Sponsor quotes and invoices are generated locally. Reach Around charges 0
percent fees and does not process payments, hold funds, compute tax, or send
outbound messages to brands.

For the reasoning behind ranges and explicit provenance labels, see
[Sponsor pricing: why ranges and labels](education/sponsor-pricing-ranges-and-labels.md).
For every config key, type, default, and bound, see
[Config reference](config.md#kitrate_card), [`deals`](config.md#deals), and
[`ai`](config.md#ai).

## 1. Rate card and formulas

Configure the rate card under `kit.rate_card` in `site.yaml`. In
`DISPLAY_POLICY` (`src/reach_around/config/kit.py`), `rate_card` is marked
`private`: raw rate bounds and internal booking floors (`min_booking`) stay
owner-side and are never published to the public site or written into the
emitted price table.

### Units and line rules

Each line in `kit.rate_card.lines` has a unique `id`, `platform`, `format`, and
`unit`:

| Unit | Formula (`reach_around.sponsor.formulas`) | Required line fields | Notes |
| --- | --- | --- | --- |
| `ccv_hour` | `average CCV x hours x rate per CCV-hour` | `metric`, `rate`, `hours` | Live stream integrations. Twitch and Kick use identical fields and treatment. |
| `cpm` | `views or downloads / 1000 x CPM x episodes` | `metric`, `rate` | Dedicated/integrated video, Shorts/Reels/TikTok, Instagram feed/Story, podcast, newsletter. |
| `flat` | `creator-set flat fee` | `price` | Labeled `Invented: No market benchmark; creator-set`. Required for `mastodon`, `bluesky`, `lemmy`, `pixelfed`, `fediverse`, and `blog`. |

Newsletter subscriber pricing is also available in
`reach_around.sponsor.formulas.subscriber_fee` (`subscribers x rate`, default
`0.025` to `0.05` per subscriber).

### Default ranges and modifiers

Built-in reference ranges live in `DEFAULTS` and `MODIFIER_DEFAULTS` in
`src/reach_around/sponsor/formulas.py`. Every default carries a source label
(`Convention` or `Invented`) and reference:

- **Live integration (`live`)**: `0.80` to `1.50` per CCV-hour (`Convention`).
- **In-stream mention (`live_segment`)**: `0.4` to `0.6` multiplier (`Convention`, weak).
- **Video and short-form CPMs (`Convention`)**: `dedicated_video` (`30` to `80`), `integrated_video` (`20` to `50`), `tiktok_integrated` (`15` to `40`), `tiktok_dedicated` (`25` to `60`), `reel` (`15` to `35`), `instagram_feed` (`10` to `30`), `instagram_story` (`5` to `15`).
- **Audio and newsletter (`Convention`)**: `podcast` (`25` to `40` CPM), `newsletter` (`10` to `30` CPM), `newsletter_subscribers` (`0.025` to `0.05` per subscriber).
- **Modifiers (`kit.rate_card.modifiers`)**: multiplicative on both ends of the range (`apply_modifiers`), each with a `source` of `Convention` or `Invented`:
  - `usage`: `1.20` to `1.50` (`Convention`)
  - `clip_rights`: `1.30` to `1.80` (`Convention`, weak)
  - `whitelisting`: `1.30` to `1.50` (`Convention`)
  - `exclusivity`: `1.20` to `1.50` (`Convention`)
  - `agency`: `1.10` to `1.20` (`Convention`)
  - `rush`: `1.25` to `1.50` (`Invented`, no source found)
  - `story`: `0.5` to `0.5` (`Convention`)

### Blended multi-platform packages

`blend()` sums monetary amounts only. Audience counts are never added across
platforms or converted between units, and mixing currencies raises
`MixedCurrencyError`. When a package includes lines on two or more platforms,
`bundle_discount` (default `0.10` to `0.15`, labeled `Invented`) is applied
conservatively: the low end takes the larger discount (`1 - high`) and the high
end takes the smaller discount (`1 - low`).

## 2. Build-time price table and gated sponsor section

When `kit.rate_card` is configured and `features.kit_gate` is `true`, building
the site precomputes the sponsor price table owner-side and renders a zero-JS
sponsor section inside the gated kit page:

```sh
reach-around build --config site.yaml --out site-out --gated-out gated-out
```

This writes `sponsor-price-table.json` into `--gated-out` (never into `--out`)
and embeds the rendered sponsor ranges, formulas, trust labels, and as-of dates
on the gated kit page. Public-leak guards (`price_table_leak_strings` and
`check_no_gated_text`) fail the build if any gated price-table text appears in
the public output.

### Anchored kit measures

To feed verified gated kit measures into the price table, generate the
owner-only measures file outside every repository and output directory, then
pass `--measures-file` to `build`:

```sh
reach-around kit private-measures \
  --config site.yaml \
  --site-out site-out \
  --gated-out gated-out \
  --out-dir /var/lib/reach-around/private-measures

reach-around build \
  --config site.yaml \
  --out site-out \
  --gated-out gated-out \
  --measures-file /var/lib/reach-around/private-measures/kit-measures.json
```

`--measures-file` must live outside `--out` and requires both `kit.rate_card`
and `--gated-out`. Private measures are refused fail-closed, and values below
the privacy floor (`5`) are withheld from the emitted table.

### Staleness fallback

Each table records its `generated` date, effective `as_of` date (the oldest
contributing line or metric date), `valid_days` (default `30`), `valid_until`,
and `max_table_age_days` (default `45`). If the table is older than
`max_table_age_days`, past `valid_until`, or carries a future date, the gated
sponsor section falls back to a contact-me message instead of displaying stale
ranges.

### Optional Worker quote routes (not yet shipped on `main`)

On `main`, the gated sponsor section is static and build-time only: it adds no
JavaScript and makes no third-party requests. Optional Worker-backed quote
submission routes, D1 `quote_requests` storage, and `quote_requested` alerts are
planned as a separate optional Worker slice and are not yet shipped. Until that
optional Worker route ships, brands submit inquiries through the existing gated
inquiry form (`POST /k/inquiry`; see [kit.md](kit.md) and
[alerts.md](alerts.md)).

## 3. Pricing calculator and offer check

The owner-only negotiation sheet has a dedicated CLI subcommand (`reach-around
rates draft --card PATH`), while `reach_around.sponsor.offer.check_offer`
remains a Python helper:

```sh
reach-around rates draft --card /path/to/private-rate-card.json
```

`rates draft` reads a private JSON `RateCardV2` file (refusing symlinks,
non-regular files, files over 1 MiB, and duplicate keys) and prints the
owner-only negotiation sheet JSON to stdout.

- **Negotiation sheet (`reach_around.sponsor.calculator`)**: `calculate(card)`
  takes a `RateCardV2` (extending `RateCard` with `as_of`, per-platform
  `PlatformInputs`, and `anchor_multiplier >= 1`) and returns a
  `NegotiationSheet` (JSON via `render_json()`). Metered lines apply
  `(1 + engagement_rate x engagement_weight) x audience_multiplier`, enforce
  `min_booking` per line, protect the combined line minimum after any bundle
  discount, and output both a `target` range and a `negotiation` range from
  `walk_away_floor` to `anchor_high` (`target.high * anchor_multiplier`). Every
  sheet carries a non-binding estimate notice.
- **Offer check (`reach_around.sponsor.offer`, Python helper)**:
  `check_offer(amount, low, high, views=..., ccv=..., hours=...)` classifies an
  incoming offer as `below`, `within`, or `above` the range and computes the
  implied CPM (`amount * 1000 / views`) and/or effective rate per CCV-hour
  (`amount / (ccv * hours)`).

## 4. Local quote document and owner PDF

Local quotes are built with `reach_around.sponsor.quote`:

- `Quote.create(card, issued=..., sender=..., recipient=..., lines=..., ...)`
  creates an immutable quote with a random 16-hex-character reference labeled
  `Quote reference, not an invoice number`, `valid_until` set to
  `issued + card.valid_days`, line items, optional modifier lines, total range,
  and owner-editable terms (`deposit`, `payment_terms` default `net 30`,
  `disclosure`, `revisions`, `kill_fee`).
- Quotes include the notices `Tax, if any, is added on the invoice. forms are
  exchanged outside this page.` and `Ranges, not offers. The owner confirms a
  final price in writing.`
- `render_quote(quote)` stages sealed HTML with print CSS.
- `build_quote_pdf(quote, config, out_dir=..., name=..., renderer=...)` prints
  an offline PDF through the kit headless Chromium pipeline (`--isolation netns`
  on the kit PDF path). It fails closed if any unrelated private or gated kit
  field or gate phrase leaks into the PDF, or if required quote text is missing
  or duplicated.

## 5. Invoice ledger and numbering sequence

Local invoices are issued with `reach_around.sponsor.invoice`:

- `Invoice.issue(quote, ledger=..., issued=..., payment_instructions=...)`
  reserves a sequential, monotonically increasing invoice number in a local
  SQLite ledger file. Every line and the total on `quote` must have fixed
  amounts (`low == high`), and `payment_instructions` must be non-empty. Reach
  Around does not compute tax or process payments.
- `render_invoice(invoice)` and `build_invoice_pdf(...)` render the offline
  invoice PDF using the same sealed staging, leak checks, and completeness
  checks as quotes.

### `.head` file, backups, and retention

The invoice ledger refuses symlinks and group/world-writable permissions. Beside
`<ledger>`, `Invoice.issue` atomically writes `<ledger>.head` (mode `0600`,
fsynced) containing the highest issued invoice number.

Before reserving a new number, `Invoice.issue` compares the ledger's highest
number against `<ledger>.head`. If the ledger is older than its `.head`,
issuance fails closed (`invoice ledger is older than its head; reconcile issued
invoices`).

Keep both the invoice ledger and its adjacent `.head` file backed up and retain
them for the lifetime of the numbering sequence. The `.head` file detects an
older ledger only when it is preserved separately; restoring or losing both files
can bypass this check, so reconcile backups against issued invoice PDFs before
issuing again.

## 6. Local deal pipeline, reminders, and notifications

Enable the local pipeline under `deals` in `site.yaml` with `deals.enabled:
true` and `deals.store_path` pointing to an absolute SQLite path. Store open
and `build` enforce that `store_path` sits outside every git repository, the
config directory, `--out`, and `--gated-out`; keep it outside `--assets-dir`
as well so asset roots stay separate from the private store.

Shipped CLI commands (`reach-around deals <subcommand> --config site.yaml ...`):

| Subcommand | Purpose and required flags |
| --- | --- |
| `add` | Add a lead in stage `new`: `--id ID --brand BRAND --category CATEGORY` |
| `move` | Move a lead's stage: `--id ID --stage STAGE` (`new`, `drafted`, `sent`, `replied`, `quoted`, `negotiating`, `accepted`, `declined`, `lost`, `expired`) |
| `quote-sent` | Record a sent quote and move lead to `quoted`: `--id ID --lead-id LEAD_ID --date YYYY-MM-DD` |
| `due` | Refresh automatic transitions and print contact-free due summaries |
| `notify` | Print due summaries and send one daily contact-free Pushover summary (add `--dry-run` to skip sending) |
| `release` | Force-release an ambiguous delivery claim after review: `--date YYYY-MM-DD --force` |
| `export` | Write a contact-free allowlisted hand-off file: `--format json\|csv --out PATH [--overwrite]` |
| `backup` | Write a full owner-only private backup: `--out PATH [--overwrite]` |
| `restore` | Restore a backup into an empty store: `--input PATH` |

Automatic follow-up reminders become due 3 and 10 days after a quote is sent,
and deal deliverable/flight reminders become due 7 and 1 days before their
dates. Exclusivity conflict checks (`conflict()` / `store.warnings()`) run
owner-side only and are never exposed to brands.

`notify` uses Pushover credentials from the environment variables named by
`deals.pushover_token_env` (default `PUSHOVER_TOKEN`) and
`deals.pushover_user_env` (default `PUSHOVER_USER`). This owner-side notifier
is local and separate from Worker alerts. On an ambiguous network or HTTP
response, the daily claim is kept to avoid duplicate notifications; verify
delivery before running `release --date YYYY-MM-DD --force`.

See [deals.md](deals.md) for the refusal label table, backup handling, and
force-release guidance.

## 7. Outreach templates

Deterministic outreach drafts live in `reach_around.sponsor.outreach`:

- `draft(...)` combines owner-supplied `brand`, `category`, `notes`, `sender`,
  and `opt_out` with structured source entries (`measure:<platform>:<key>` from
  `kit-measures.json` or `rate_card:...` from `kit.rate_card`).
- Owner text inputs refuse digits, numeric Unicode characters, and number words
  so every numeric claim must be backed by a verified measure or rate-card
  entry (`check_numbers`).
- `write_draft(name, result, out_dir=...)` re-validates the draft against
  current source entries and writes an owner-only `.txt` file containing the
  subject, body, `What this draft used`, `Claims and sources`, and a cold
  outreach caution note (`Check the current rules before sending cold outreach.
  Requirements vary by jurisdiction; this note is not legal advice.`).
- There is no send function anywhere in the outreach module. The owner reviews
  every draft and sends it from their own mail client.

## 8. Optional AI helper caps and providers

AI drafting (`ai` in `site.yaml`, `reach_around.sponsor.ai`, and
`reach_around.sponsor.providers`) is strictly optional and owner-side only. It
never runs on the public site, the gated site, or the Worker.

- **Off by default and kill switch**: `ai.enabled` defaults to `false`. Setting
  the environment variable `REACH_AROUND_AI_DISABLED` to any non-empty value
  refuses all AI calls immediately regardless of config.
- **Local-first routing**: When `ai.local.enabled` is `true`, `model_draft()`
  calls the loopback OpenAI-compatible HTTP endpoint (`localhost` or
  `127.0.0.1`, default `http://localhost:11434/v1`) first. It falls back to
  enabled hosted providers (`openai` or `anthropic`, HTTPS on port 443) only
  when the local endpoint is unreachable (or when `hosted_required=True`).
- **Spend caps enforced in code**: Hosted calls require non-zero owner-entered
  `price_per_mtok.input` and `price_per_mtok.output`, an API key in the
  environment variable named by `key_env`, and a local locked JSONL `Ledger`.
  Before any network traffic, `Ledger.reserve()` estimates worst-case cost
  (UTF-8 request byte length plus `ai.max_output_tokens`, default `512`, range
  `1` to `4096`) and refuses if it would exceed `per_call_cap_usd` (default
  `0.10`) or `monthly_cap_usd` (default `5`, per provider per UTC month). On a
  successful response, `Ledger.settle()` replaces the reservation with actual
  token cost; a crash leaves the conservative reservation in place. Because the
  ledger tracks only Reach Around's calls, use a dedicated API key.
- **Data classes**: `InputData` separates `public`, `gated`, and `local_only`
  fields. Hosted providers receive `public` data and receive `gated` data only
  when `ai.allow_gated_to_hosted` is explicitly `true` (default `false`).
  `local_only` fields (such as owner notes) never leave the local endpoint, and
  visitor contact data is excluded structurally.
- **Untrusted output validation**: `outreach_model_draft()` validates model
  prose through `model_result()`, rejecting disallowed characters, URLs or
  domains, reserved headers, number words, and any numeric token not present in
  the verified `claims` list.
- **Usage summary CLI**: Run `reach-around ai usage --ledger PATH` to print
  current UTC-month call counts and USD spend totals per provider from the
  local JSONL ledger (`<provider>: <count> calls, USD <total>`).

## 9. Retention and erasure flow

- **Gated kit leads (Worker D1)**: Visitor email addresses collected by the
  media kit gate are retained for `privacy.lead_retention_days` (default `30`,
  max `365`) and purged automatically by the Worker's retention job. To handle
  an erasure request immediately, close the kit gate and run the two-step
  `reach-around leads delete` flow (including `alert_dedup` hash clearing,
  #905): first run with `--yes` (and the database name/ID flags) to validate
  the export and print the deletion SQL (exits `10`; nothing is changed yet),
  apply the SQL against D1 with `wrangler d1 execute`, and then re-run the
  same command with `--finish` to verify the lead rows are gone and clear
  `alert_dedup`. Only exit `0` from `--yes --finish` confirms completion
  (see [privacy.md](privacy.md) and [kit.md](kit.md), and run
  `reach-around leads delete --checklist` for manual out-of-band copies).
- **Local pipeline, quotes, and invoices**: The deal store, deal backups,
  outreach drafts, quote PDFs, and invoice PDFs live only in owner-controlled
  directories outside the repository and published output. Remove lead contact
  records from your local store and backups according to your own retention
  policy, while keeping the invoice ledger and its `.head` file for the
  lifetime of the numbering sequence.
