<!-- SPDX-License-Identifier: Apache-2.0 -->
# Sponsor pricing: why ranges and labels

Reach Around never prints a single "your rate is $X" number for a sponsorship.
Every sponsor price is a low-to-high range paired with its formula, its inputs,
each input's trust label and as-of date, and the provenance label of the rate
or modifier itself. This page explains why.

## Why ranges instead of a single number

Published creator sponsorship tables disagree by up to 10x for the same
platform and tier, and most rate guides do not publish a sample size. Turning
those tables into one exact figure creates false precision:

- A creator who treats a single output as an authoritative market rate can
  underprice a technical or high-intent audience or overprice a broad one.
- A brand reading a single generated number can mistake an indicative estimate
  for a binding quote.

Showing a low-to-high range beside the formula lets both sides see what moves
the number (expected views or concurrent viewers, hours, rights modifiers, or
multi-platform bundling) before the owner confirms a final price in writing.

## Two label families working together

Every computed price table line and quote carries two independent kinds of
labels, each enforced in code rather than written by hand in a template.

### 1. Metric trust labels (`reach_around.config.trust`)

Every creator metric that feeds a price carries one of exactly three labels:

- **`api`**: a collector read the value from the platform's own interface on
  the date shown, and that collector is still configured. No outside party
  audited it.
- **`hand-kept`**: the owner typed the number in or imported it from a platform
  export; the method line beside it says which.
- **`estimate`**: the owner worked the number out and named the method.

`Trust` refuses any fourth label, and a figure computed from multiple inputs
inherits the weakest label (`estimate` below `hand-kept` below `api`). That
matters both for honesty and for regulatory caution: under the FTC's 2024 rule
against fake indicators, an unlabeled typed or estimated number must never look
platform-verified.

### 2. Pricing provenance labels (`reach_around.sponsor.formulas` and `ratecard`)

Rates, modifiers, and package rules carry their own provenance so an owner's
judgment is never disguised as a published benchmark:

- **`Convention`**: a published public rate guide uses this formula or default
  range (for example, CCV-hour ranges for live integrations, CPM ranges for
  video, podcast, and newsletter placements, or standard usage and whitelisting
  multipliers). Weak secondary-source defaults are marked as weak.
- **`Invented`**: a rule proposed by Reach Around or chosen by the creator with
  no published market benchmark. Examples include the 10% to 15% multi-platform
  bundle discount (`bundle_discount`), the rush turnaround modifier (`rush`),
  and creator-set flat fees (`Invented: No market benchmark; creator-set`) for
  written and fediverse platforms (`mastodon`, `bluesky`, `lemmy`, `pixelfed`,
  `fediverse`, `blog`), where no published sponsor valuation exists.
- **`creator-set`**: owner-chosen policy inputs such as hours, rate bounds,
  `min_booking`, engagement weights, audience multipliers, and anchor
  multipliers.

## Units are never mixed

Live concurrent viewers, video views, podcast downloads, newsletter
subscribers, and social followers measure different things. Reach Around prices
each line in its native unit (`ccv_hour`, `cpm`, or `flat`) and only adds
monetary amounts (`blend()`). Mixed currencies are refused fail-closed with
`MixedCurrencyError`.

## Stale numbers fail closed to contact-me

A price range built from old metrics misleads brands. Every build-time price
table records its `generated` date, its oldest contributing `as_of` date,
`valid_days` (default `30`), and `max_table_age_days` (default `45`). When a
table is older than `max_table_age_days`, past `valid_until`, or carries a
future date, the gated sponsor section withholds the ranges and shows a
contact-me fallback instead.

## How the tests keep this honest

- `tests/sponsor/test_pricing.py` checks range ordering, `Convention` and
  `Invented` source labels, `MixedCurrencyError`, conservative bundle-discount
  direction, and flat-fee enforcement for fediverse and written lines.
- `tests/sponsor/test_price_table.py` verifies trust-label propagation,
  staleness fallback, privacy-floor withholding, and public-output leak guards
  (ensuring `min_booking` and raw rate bounds never appear in the emitted table
  or public HTML).
- `tests/sponsor/test_rate_calculator_v2.py` checks non-binding notices,
  per-line and combined booking floors, and observation-date preservation.
- `tests/sponsor/test_quote.py` verifies that quotes carry their formula,
  input trust labels, as-of dates, and `Ranges, not offers` notice, and refuse
  private or unrelated gated text leaks.

For the full sponsor workflow and CLI commands, see
[Sponsor system guide](../sponsor.md).
