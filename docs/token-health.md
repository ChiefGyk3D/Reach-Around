<!-- SPDX-License-Identifier: Apache-2.0 -->
# Token health report

The daily counts refresh tells you about a platform token BEFORE it expires,
after a platform refused it, and when any source fails repeatedly across runs.
One report, fixed words, never a token value.
Issues #390 and #662 (epic #246).

## What each collector already says

| Source | Signal today | Where it comes from |
| --- | --- | --- |
| Instagram, Threads | `token_expires` (a non-secret day in the config, about 60 days after issue or last refresh, per [instagram-threads-sources.md](instagram-threads-sources.md)); source error `token_expired` past that day; `token_rejected` on an HTTP 400 or 401; a `token-health: source=... kind=refresh_needed names=... days_left=N` line inside `refresh_within_days` | `meta_user.py`, `MetaTokenAlert` shape `HealthAlert` |
| Twitch (user token) | source error `token_expired` (a 401 and no refresh possible) or `token_rejected`; `refresh_failed`; line `token-health: ... kind=refresh_needed`. The token's lifetime is not stored, so there is no date | `twitch_user.py`, [twitch-source.md](twitch-source.md) |
| TikTok | `token_expired`, `token_rejected`, `scope_missing`, `refresh_failed`; line `token-health: ... kind=...` | `tiktok_user.py`, [tiktok-source.md](tiktok-source.md) |
| YouTube (API key) | no token words. A refused key ends the source with the fetch word `http_400` or `http_401` | `providers.youtube` (UNVERIFIED: which HTTP status Google uses for each key problem; `http_403` is also what a quota stop looks like, so it is not counted) |

The refresh reports each source in the exit code (3 when a source failed), the
`<platform>: error (<word>)` line, and the status file (`numbers.status.json`).

## The report

One record per token-holding source: `source`, `state`, `days_left`, plus
per-source failure streaks when health history is present.

| State | Meaning |
| --- | --- |
| `ok` | nothing known is wrong (an unknown expiry is `ok` with `days_left=unknown`) |
| `expiring` | `token_expires` is at most `refresh_within_days` away (Instagram, Threads), today included |
| `expired` | the expiry day passed, or the source ended with `token_expired` |
| `rejected` | the platform refused the token, or the token or its refresh could not be used: `token_rejected`, `refresh_failed`, `refresh_store_failed` (a rotated token could not be kept), `refresh_response_invalid`, `scope_missing`, `missing_credential`, `invalid_credential`, or a refused YouTube key |

A word from the last run wins over the date. Every fixed word a collector can
end a source with is sorted either as token related (mapped above) or as not
about the token (a setting, a response shape, a network failure); a test reads
the collectors' own raise statements and fails on a word in neither list, so a
source that failed for a token reason can never be reported `ok`. Only Instagram
and Threads have a date, so only they can be `expiring`; Twitch, TikTok and
YouTube show up when they have already failed. It reads no secret and no
environment variable.

```
token-health: source=instagram state=expiring days_left=3
```

(The older collector lines use `kind=` instead of `state=`; both start with
`token-health:` and neither carries a value.)

## Per-source health history and repeated-failure alerts (#662)

`reach-around counts refresh` records a bounded per-source health history
(consecutive failure streak, `first_failure_at`, `last_ok_at`, and the last 30
closed-vocabulary events per source) inside `numbers.status.json` under
`health_history`. Passing `--health-history FILE` also writes the same record
atomically to a standalone JSON file that can be persisted alongside history
files across stateless CI runs.

- An `error` outcome (or `expired`/`rejected` token state) increments
  `consecutive_failures`.
- An `ok` outcome resets `consecutive_failures` to 0 and updates `last_ok_at`.
- A `skipped` outcome leaves the failure streak unchanged.
- Unknown or unexpected error text is mapped to `unknown_error` and never
  persisted, printed, or sent.
- Once a source reaches `--repeat-threshold` consecutive failures (default `3`,
  minimum `2`), `counts tokens` includes it in `repeated_failures` and `alerts`
  (and exits `3`).

## Fail-closed status checks (#662)

A missing, damaged, uncommitted, or stale status file is NEVER healthy:

- `reach-around counts tokens` reads `numbers.status.json` strictly (regular
  file only via `O_NOFOLLOW`, size-capped, strict JSON rejecting duplicate keys
  and `NaN`/`Infinity`, `version: 1`, `committed: true`, valid UTC timestamp,
  not future-skewed beyond 5 minutes, and no older than
  `--max-status-age-hours`, default `36`).
- If any check fails, `counts tokens` prints a fixed error to stderr and exits
  `2`. It never falls back to dates alone and never exits `0`.
- `examples/instance-repo/scripts/notify-token-health.py` repeats the same
  fail-closed status check independently before trusting a report or exit code
  `0`, and reconstructs every notification line strictly from validated
  closed-vocabulary fields (free text in JSON is never forwarded).

## Where it shows up and what it does to the exit code

- `reach-around counts refresh [--health-history FILE]` prints one line per
  source after the counts: `ok` on stdout, anything else on stderr. It changes
  no exit code: an `expiring` token never turns a good run red. An `expired` or
  `rejected` token already failed its source, so the existing exit 3 covers it.
- `reach-around counts tokens --config site.yaml [--status FILE] [--health-history FILE] [--max-status-age-hours 36] [--repeat-threshold 3] [--format F]`
  prints the report from the config and a valid, committed, fresh status file:
  no network, no secret. `--format` is `text`, `json`, `markdown` (a table for
  a step summary), `github` (Actions annotations: `::warning` while expiring,
  `::error` for expired, rejected, or repeated failures; nothing for `ok`), or
  `notify` (one fixed content-free line per actionable condition). Exit codes:
  `0` every token ok and no repeated failures, `4` a token is expiring, `3` a
  token is expired/rejected or a source hit the repeated-failure threshold, `2`
  usage, config, or missing/damaged/uncommitted/stale status error.
- The instance template's `scripts/refresh-counts.sh` runs `counts tokens` after
  each refresh (offline, no keys, read-only mounts), prints the annotations
  into the step log and appends the table to `$GITHUB_STEP_SUMMARY`.

## YouTube `http_400` note

- **YouTube `http_400` is labeled `rejected`, but it may be a malformed
  request, not a bad key.** UNVERIFIED: Google's wording for each key problem
  was not checked against its documentation. Treat a YouTube `rejected` as
  "look at the key", and confirm in the console.

## Wiring Pushover, Discord, or Matrix in an instance repo (#662)

The engine sends nothing. The instance repository template ships
`examples/instance-repo/scripts/notify-token-health.py` (standard library only,
no redirects, 10-second timeout, response bodies discarded) to deliver one fixed
content-free line per condition to any configured channel:

| Channel | Environment variables (from secret manager, e.g. Doppler) | Egress endpoint |
| --- | --- | --- |
| Pushover | `ALERT_PUSHOVER_APP_TOKEN`, `ALERT_PUSHOVER_USER_KEY` | `api.pushover.net:443` |
| Discord | `ALERT_DISCORD_WEBHOOK` (`https://discord.com/api/webhooks/<id>/<token>`) | `discord.com:443` |
| Matrix | `ALERT_MATRIX_SERVER`, `ALERT_MATRIX_ROOM_ID`, `ALERT_MATRIX_ACCESS_TOKEN`, plus `--matrix-allowed-host` / `ALERT_MATRIX_ALLOWED_HOSTS` | `<your-matrix-host>:443` |

Before enabling the optional alert step in
`examples/instance-repo/.github/workflows/refresh-counts.yml`:

1. Bump `engine.lock` in the instance repository to a published engine release
   that includes fail-closed `counts tokens` and health history support.
2. Store only the channels you want in your secret manager (for example
   Doppler, fetched via the pinned `doppler-secrets` action, never as plain
   repository variables or command-line arguments).
3. Add the matching egress endpoints above to `harden-runner`'s
   `allowed-endpoints` list in `refresh-counts.yml`.
4. Uncomment the optional alert step in `refresh-counts.yml` and test with
   `--dry-run` first.

The Worker alerts in [alerts.md](alerts.md) are a different feature and do not
carry these.

## What this does not do

- Twitch, TikTok and YouTube have no expiry date to warn from, so there is no
  early warning for them, only the report after a rejection or repeated failure.
- It does not renew a token. Renewal steps are in the per-source pages.
