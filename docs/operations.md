<!-- SPDX-License-Identifier: Apache-2.0 -->
# Operating analytics: the owner's routine

A short, general runbook for the person who runs a Reach Around deployment.
It holds no deployment values: use your own names in place of `<DATABASE>`,
`<BACKUPS>` and the like, and keep your own notes (dates, results, bookmarks)
in a private place, never in this repository. The detailed steps for backups
and restores are in [backup-restore.md](backup-restore.md); the cutover and
deploy steps are in [deploy.md](deploy.md); the report is in
[report.md](report.md).

Plan the routine at well under your free time. If a week is missed, do the
weekly list the next time you sit down; do not try to catch up on each missed
week.

## Every day (a minute, no commands)

- Glance at your alert channel ([alerts.md](alerts.md)). Alerts are the daily
  check (both cloud Worker health and local host health via
  `scripts/local-health.py`); there is nothing else to open. What each alert
  means and what to do is in [failure-modes.md](failure-modes.md); this page
  does not repeat it.
- If something looks wrong, turn collection off first (see "Roll back
  analytics" below), then look.

## Every week (about 20 minutes)

1. **Read the report.** Make the export as described in
   [report.md](report.md) ("Making the export") into a private folder, then:

   ```bash
   reach-around report --input <EXPORT> --days 7
   ```

   For the source and country tables, one complete period at a time, always
   with the release ledger (kept in your private instance repository):

   ```bash
   reach-around report --input <EXPORT> --period week --ledger <PRIVATE-REPO>/funnel-ledger.jsonl
   ```

   Include the `analytics_coverage` table in the export and set `--until` to
   yesterday (UTC): if the report prints "Collection gaps", read the reasons
   ([failure-modes.md](failure-modes.md)). A gap is never a zero.

   Look for: a day with zero views, a sudden drop, a capacity warning, and a
   figure that is far from last week. A cell under the privacy floor prints as
   withheld; that is normal.
2. **Take the backup.** The three commands in
   [backup-restore.md](backup-restore.md) ("Take a backup"): the bookmark, the
   dry run, then `--apply`. Copy the new folder to the offline copy and check
   the sums there.
3. **Check the history file.**

   ```bash
   reach-around counts history-verify --config site.yaml
   ```

   Commit and push the private instance repository (config, numbers, history,
   ledger).
4. **Type the manual numbers.** List what is overdue, then add each value:

   ```bash
   reach-around counts stale --config site.yaml
   reach-around counts history-add --config site.yaml --platform <PLATFORM> \
     --value <NUMBER> --as-of <YYYY-MM-DD> --note "read from the dashboard"
   ```

   `counts stale` exits 0 when nothing is due and 4 when something is; it
   never prints a value. [social-history.md](social-history.md) has more
   examples (corrections, definition changes). A number older than its stale
   limit gives a build warning.
5. **Check the site answers.** `bash scripts/smoke.sh https://<YOUR-SITE>`
   (read-only; point it at the site you mean to check).
6. **Token dates.** Look at the expiry dates you recorded for the Cloudflare
   token, the Doppler service token and each platform token. Renew anything
   inside two weeks of expiry. Platform token steps are in
   [instagram-threads-sources.md](instagram-threads-sources.md),
   [twitch-source.md](twitch-source.md) and [tiktok-source.md](tiktok-source.md);
   a `token-health:` line in the daily refresh output (and the Token health table in
   the workflow's step summary, see [token-health.md](token-health.md)) is the
   early warning.

## Every month (about an hour)

1. **Restore drill** on a scratch database
   ([backup-restore.md](backup-restore.md), "The restore drill"). Record the
   result in your private log. A backup that has not been restored lately is a
   guess.
2. **Prune old backups** by the retention below.
3. **Review the tokens**: rotate any that are older than your own policy, and
   confirm no export credential is sitting in a repository or a workflow
   secret.
4. **Close the month in the ledger.** Run the monthly report with `--period
   month` and the ledger once the month has rolled up (the Worker logs the
   rollup; the report refuses an incomplete month and says why).
5. **Check the kill switches still work** on the test deployment: deploy with
   `CLICKS_KILL:1`, confirm the click route answers an empty 204, then turn it
   back. Do not do this on production just to test.
6. **Update the Worker and the tool**: read the changelog for anything marked
   as a migration or a deploy order, and take a bookmark and a backup first.

7. **Review rootless Podman images monthly.** Follow the
   [image refresh](containers.md#monthly-local-image-refresh), including the
   mandatory 7-day hold, backup, health checks and exact digest rollback.

## Linux host patching and reboot verification

Runtime unverified. Use a separate monthly maintenance window for host patches.
Review urgent distribution advisories as they arrive. Keep a private record
of results and stop at the first error.

- [ ] Before patching, verify recovery access, a bootable previous kernel,
  a host snapshot and the stack backup described above. Record `uname -r`,
  the boot ID from `/proc/sys/kernel/random/boot_id`, `podman --version`,
  expected schedules and baseline health. Pause scheduled writes.
- [ ] Review pending signed updates using the distribution's package manager.
  Check the kernel, Podman, OCI runtime, networking and systemd. Apply the
  approved patches per distribution guidance and verify installed versions.
  Check for outstanding security updates and the distribution's reboot signal.
- [ ] When required, reboot in the window. Verify the boot ID changed,
  `uname -r` matches the intended kernel and `systemctl --failed` shows no
  new failures. Verify the user manager and expected boot services returned
  before manually starting anything.

### Post-update health checks

- [ ] As the service user, check `systemctl --user --failed` and `podman info`.
  Confirm rootless operation and run
  `python3 -I scripts/check-image-pins.py --check-local` from the checkout.
  Investigate every drift or UNKNOWN result.
- [ ] Run `systemctl --user start reach-around.service`. Verify success in
  `journalctl --user -b -u reach-around.service` and a fresh, nonempty
  `~/reach-around/out/index.html`. This one-shot can be inactive after success.
- [ ] If deployed, check `systemctl --user is-active reach-around-grafana.service`
  and `curl -fsS --max-time 10 http://127.0.0.1:3300/api/health`. Require
  [Grafana health](https://grafana.com/docs/grafana/latest/developer-resources/api-reference/http-api/api-legacy/other/)
  to report database status `ok`. Confirm the dashboard reads current data
  and the port remains bound to loopback only.
- [ ] Resume schedules and verify the next run. If host checks fail, keep
  writes paused, recover the previous kernel or host snapshot and repeat
  verification. For image failures use the exact digest rollback above.

## Every 30 days: refresh the media kit

This is the kit-specific extension to the
[analytics operations runbook](#every-week-about-20-minutes) (#403). Follow the
[hand-kept number hygiene](config.md#hand-kept-numbers) (#389); this list does
not replace either runbook. It assumes the private instance and deploy script
are already configured as described in [deploy.md](deploy.md). Keep all values,
raw exports outside every Git repository in encrypted non-Git storage, and keep PDFs private.

Run these steps in order:

1. Update each hand-kept number and its UTC `as_of` date at its source. For a
   typed platform count or a kit metric with `source: manual`, edit `site.yaml`.
   For a kit metric with `source: counts`, update `numbers.json` with
   `reach-around counts import` (preferred for a CSV) or edit that entry's value
   and `as_of` date directly. If the instance has `numbers.history_file`, append
   the same observation for every directly edited value, replacing the
   placeholders and repeating the command as needed; `counts import` appends
   imported observations itself.

   ```bash
   reach-around counts history-add --config site.yaml \
     --platform <PLATFORM> --metric <METRIC> --value <NUMBER> \
     --as-of <YYYY-MM-DD> --note "read from the dashboard"
   ```

2. Refresh every configured collector. A failed source keeps its previous
   number, so stop if this exits nonzero and read its fixed-word status before
   continuing.

   ```bash
   reach-around counts refresh --config site.yaml
   ```

3. Rebuild the public site and the gated kit from those same inputs.

   ```bash
   reach-around build --config site.yaml --out site-out --gated-out gated-out
   ```

4. Check the reminder and the production stale gate.

   ```bash
   reach-around counts stale --config site.yaml
   reach-around check --config site.yaml --numbers numbers.json --production
   ```

   `counts stale` exits 4 when a hand-kept number is due and never prints its
   value. Do not publish while either command reports a stale number. Read the
   named platform and scope, obtain a current value from its dashboard, type
   the value with its real UTC as-of date, then repeat steps 1 through 4 until
   `counts stale` exits 0 and the production check passes. Never change an
   `as_of` date without obtaining the current value.

5. Publish with the existing private deploy script. Set `KIT_KV_ID` in its
   private settings file to the gated kit's KV namespace id. The script rebuilds
   both outputs, uploads `gated-out/kit.html` to the Worker's private `KIT`
   binding, and publishes only the public output to Pages. This runbook adds no
   other deployment setup; use the already-reviewed settings and approval
   described in [deploy.md](deploy.md#a-private-deploy-script).

   ```bash
   ~/private/deploy.sh ~/private/deploy.settings
   ```

6. Regenerate both PDFs from the successful build. The private PDF stays in an
   owner-only directory; the public PDF contains only the public projection.

   ```bash
   reach-around kit pdf --config site.yaml --site-out site-out \
     --gated-out gated-out --out-dir ~/private/kit --overwrite
   reach-around kit pdf --public --config site.yaml --site-out site-out \
     --out-dir ~/private/kit-public --isolation netns --overwrite
   ```

   The owner-only measures file for the sponsor page comes from the same build,
   into its own owner-only directory (never the site or gated output):

   ```bash
   reach-around kit private-measures --config site.yaml --site-out site-out \
     --gated-out gated-out --out-dir ~/private/kit-measures --overwrite
   ```

7. Check the aggregate lead count and the last successful purge time. The
   second value is epoch milliseconds. If it is older than the expected hourly
   run, follow [lead retention](privacy.md#how-long-it-is-kept) before treating
   the refresh as complete.

   ```bash
   npx wrangler d1 execute reach-around-leads --remote \
     --command "SELECT COUNT(*) AS lead_count FROM leads"
   npx wrangler d1 execute reach-around-leads --remote \
     --command "SELECT value FROM kit_meta WHERE key = 'last_purge_ts'"
   ```

## What to export, where it lives, how long to keep it

| What | Taken | Lives in | Keep |
|---|---|---|---|
| D1 export (`scripts/backup-d1.sh`) | weekly, and before any risky write | `<BACKUPS>` (private disk) and an offline copy | latest 8 weekly, then 1 per month for 12 months |
| Local observations store and export folder (`scripts/backup-local.py`) | daily via user timer | `<BACKUPS>` (private disk) and encrypted `.tar.age` copy off-machine | latest 14 daily (`--keep 14`), plus monthly off-machine copy |
| Time Travel bookmark | at the same time as the export | your private log | until the export is verified; usable for 30 days (Paid) or 7 days (Free) |
| Report exports for the report | weekly | a private folder | 90 days, they are rebuilt from the database |
| Instance config, numbers file, history, ledger | every change | private instance repository | history stays in git; never rewrite it |
| Drill records | monthly | your private log | 12 months |

The retention numbers are a recommendation for one owner, not a rule of the
software: choose your own and write them down. Delete an expired export with a
plain `rm -r` of its dated folder, after checking the path.

## What is private

Private, never in a public repository, issue, pull request, chat or artifact:
every export file, every bookmark, database and account ids, tokens, the lead
list, the offline copy's location, your drill log, your instance config and the
ledger. Public: this documentation, the code, and floored, labeled aggregates
that the report prints. The rule for exports is in
[backup-restore.md](backup-restore.md) ("The privacy rule").

## Who is alerted

Owner alerts go to the channels you enabled in the `alerts` config (Discord
or Matrix; email is not built). Keep one of them on a device you check every
day. An alert is content-free about visitors by design. If alerts stop arriving
and nothing else changed, check the webhook or token first; a silent channel is
not proof that everything is fine.

## Roll back analytics

Order of preference, least damage first:

1. **Pause collection.** Each switch is read on every request and takes effect
   when the deploy lands ([deploy.md](deploy.md)). The link page keeps working
   because links carry their real address.

   ```bash
   npx wrangler deploy --var CLICKS_KILL:1 --var VIEWS_KILL:1
   ```

   `SCHEDULED_KILL:1` is a separate maintenance switch for the hourly jobs
   (retention, health, purges, rollups). It is for D1 migrations, not for an
   analytics rollback, because it stops no request route and pauses health sampling, its alerts and the live status for as long as it is on (the window is a `-` outage gap in reports); the steps are in
   [cutover-runbook.md](cutover-runbook.md).

   Turn them back on with `:0`. `LIVE_KILL` does the same for the Live poller,
   and `VIEWS_KILL_SITES` / `CLICKS_KILL_SITES` pause named sites only (full
   table in [failure-modes.md](failure-modes.md#kill-switches)). Hours with the
   page-view switch on show as `kill_switch` gaps in the report.
   Leave all of them unset in the committed `wrangler.toml`.
2. **Roll back the Worker or the site** to the previous deployment (see
   "Rolling back" in [deploy.md](deploy.md)).
3. **Fix forward** with a new migration. Migrations never go backward. A
   migration file that fails part way is rolled back as a unit by `wrangler d1
   migrations apply` (see "Migration rollback check" below), so it leaves the
   schema as it was.
4. **Restore the database** from a Time Travel bookmark or an export, only as
   the last resort, because it overwrites the whole database in place
   ([backup-restore.md](backup-restore.md), "Restore, last resort").

## Migration rollback check

A migration file that drops and recreates the two `kit_meta` floor guard
triggers (`kit_meta_floor_insert` and `kit_meta_floor_update`) is safe only if a
failing migration file is rolled back whole. The old migration 0022 was such a
file; the baseline (`worker/migrations/0001_baseline.sql`, see
[the baseline reset](design/baseline-reset-2026-12.md)) carries the final trigger
bodies, and this check applies to any later file that drops them.

**Documented by Cloudflare (VERIFIED, read 2026-11-26,
developers.cloudflare.com/workers/wrangler/commands/d1/):** a failed migration
is rolled back by `wrangler d1 migrations apply`.

**Observed by the author (a record, not a recurring test):** on 2026-11-26, with
the pinned Wrangler 4.162.0 and Node 22.23.5, run by hand against a disposable
local database, a failing migration file that drops both triggers and then fails
left both triggers in place and was not recorded in `d1_migrations`. The control
(the drop as its own migration, then a failing one) lost both triggers, which
shows the procedure can detect the opposite result.

This is a manual procedure. It is not part of CI or pytest: the test guard
forbids any test from starting Wrangler, by design, and that guard is unchanged.
No script in the repository runs it. Repeat it after a Wrangler bump, by a
person, on a disposable database only.

### Procedure

1. Use Node 22.12 or newer (for example `nvm use 22`) and install the pinned
   dependencies without running install scripts:

   ```
   cd worker && npm ci --ignore-scripts
   ```

2. Make a temp directory with the baseline migration, a local-only config and
   an empty entry file:

   ```
   work=$(mktemp -d) && mkdir "$work/migrations" "$work/home"
   cp migrations/0001_baseline.sql "$work/migrations/"
   printf 'export default {};\n' > "$work/index.js"
   ```

   Put this in `"$work/wrangler.toml"` (one local D1 binding, a dummy id):

   ```
   name = "rollback-probe"
   main = "index.js"
   compatibility_date = "2026-10-01"

   [[d1_databases]]
   binding = "DB"
   database_name = "rollback-probe-db"
   database_id = "00000000-0000-0000-0000-000000000000"
   migrations_dir = "migrations"
   ```

3. Run every Wrangler call with a clean environment and no credentials (no
   Cloudflare token, no proxy variable, no `NODE_OPTIONS`), local only, with the
   pinned binary and the temp state directory:

   ```
   env -i PATH="$(dirname "$(command -v node)"):/usr/bin:/bin" HOME="$work/home" \
     WRANGLER_SEND_METRICS=false \
     node_modules/.bin/wrangler --version
   env -i PATH="$(dirname "$(command -v node)"):/usr/bin:/bin" HOME="$work/home" \
     WRANGLER_SEND_METRICS=false \
     node_modules/.bin/wrangler d1 migrations apply DB --local \
     --persist-to "$work/state" --config "$work/wrangler.toml"
   ```

   The version must equal the one pinned in `worker/package-lock.json`. The
   first apply creates the baseline; check it with the queries in step 5 (both
   triggers present).

4. Failing file: add `"$work/migrations/0002_fail.sql"` containing

   ```
   DROP TRIGGER IF EXISTS kit_meta_floor_insert;
   DROP TRIGGER IF EXISTS kit_meta_floor_update;
   THIS IS NOT VALID SQL;
   ```

   and run the same apply command. It must exit non-zero.

5. Query the local database (the `.sqlite` file under `$work/state/v3/d1`, not
   `metadata.sqlite`):

   ```
   sqlite3 -readonly <that file> "SELECT name FROM sqlite_master WHERE type = 'trigger';"
   sqlite3 -readonly <that file> "SELECT name FROM d1_migrations;"
   ```

   Expected: both trigger names are listed, and `0002_fail.sql` is not in
   `d1_migrations`.

6. Control: in a fresh copy of steps 2 and 3, add `0002_drop.sql` holding only
   the two `DROP TRIGGER` lines and `0003_fail.sql` holding only the invalid
   line, then apply. Expected: non-zero exit, `0002_drop.sql` recorded, and no
   triggers left.

7. Remove the temp directory (`rm -r "$work"`).

What the procedure does NOT guarantee: network isolation. `--local` does not
request a remote D1 and metrics are off, but nothing here blocks a connection
by a modified binary; run it inside a sandbox or behind a firewall if that
matters. Wrangler documents no flag for disabling network use or update checks
on this command, so none is used. The two trigger names above are kept in sync
with the baseline by `tests/test_docs_migration_rollback_note.py`.

## When something fails

| Symptom | First look |
|---|---|
| The backup script exits 3 | the folder is unsafe (inside a repository, open to others, or a link); fix the folder, never the check |
| The backup script exits 1 | a wrangler call failed or timed out, or the dump check found something; read its one-line reason, and rerun once |
| The dump check names a column | a new column reached the database; update the allowlist and its test in the project, do not skip the check |
| The report refuses a period | the export is incomplete or the ledger does not match; the message says which |
| `history-verify` fails | restore the last commit that verifies ([social-history.md](social-history.md#restore-from-git-history)) |
| A token is rejected | renew it; never paste it into a chat or an issue |
