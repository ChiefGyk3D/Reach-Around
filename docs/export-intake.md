<!-- SPDX-License-Identifier: Apache-2.0 -->
# Beacons export intake

Use this checklist for [cutover step 9](cutover-runbook.md). Keep raw exports
and derived comparison files in the encrypted non-Git backup location, outside
all worktrees, as required by [backup-restore.md](backup-restore.md#the-privacy-rule).
The private instance repository holds the private cutover record and imported
history, not raw exports. The link-list storage line in the runbook's parity
check conflicts with its own raw-export rule; use the non-Git location. Do not
paste exports into issues, pull requests or chat. Record the opaque backup ID,
timestamp, row counts and digest, and verify them against each stored file.
Commands below are the documented forms; run them with private files addressed
from outside the checkout and the appropriate private configuration.

| Export | What to obtain and file shape | Consumer | Storage and timing |
|---|---|---|---|
| Link list | Beacons links in page order, mapped to UTF-8 CSV with exactly `url,label`, or JSON `{"links": [...]}` with `url` and `label` objects. [Parity](parity.md#the-export---expected) also permits a JSON list. | `reach-around parity --site out --expected old-links.csv` | Encrypted non-Git backup; use a fresh export for parity before the switch. |
| All-time Link in Bio analytics | All-time CSV, exact header `Section,Item,Detail,Views,Clicks,CTR (%)`; sections `Total`, `Daily`, `Links`, `Social icons`, `Sources`, `Devices`, `Countries`. See [history import](beacons-history-import.md#verified-export-format). | `reach-around counts history-import-beacons` dry run and real import, then `reach-around counts history-verify` | Original in encrypted non-Git backup; imported history and cutover record in the private instance. Take the latest export just before import; a newer export requires import and verification again. |
| Daily views and clicks for soak | Beacons daily views and clicks for the same two full UTC days, mapped from `Daily` rows to CSV `day,views,clicks` or JSON list or `{"days": [...]}`. See [analytics acceptance](analytics-acceptance.md#the-two-input-files). | `python3 -I scripts/check-analytics.py --beacons beacons-days.csv --ours ours-days.csv`, or the documented `scripts/proof-export.sh` invocation below | Encrypted non-Git backup, including derived files; after two full UTC days of staging analytics and before cutover. Repeat for the 30-day window before cancellation. |
| Forms and leads | Export what Beacons offers; format is not documented here. See [forms and leads](#forms-and-leads). | No Beacons importer documented | Encrypted non-Git backup before the switch and cancellation; record backup ID and row count. |

## Intake procedure

1. **Links.** Obtain the fresh link list, map it to the [documented shape](parity.md#the-export---expected), and keep it in the encrypted non-Git location. Build the private instance and compare using the documented commands, substituting the private path for the expected file:

   ```text
   reach-around build --config site.yaml --out out
   reach-around parity --site out --expected old-links.csv
   ```

   Pass: parity exits 0. Exit 1 means differences; exit 2 means the inputs or site could not be read. Check each external URL separately, as parity does not request URLs.

2. **All-time history.** Obtain the latest all-time Link in Bio CSV immediately before import. Use a new private destination separate from the history populated by `counts refresh`:

   ```text
   reach-around counts history-import-beacons \
     --config site.yaml \
     --csv beacons-link-in-bio.csv \
     --file beacons-pre-cutover-history.jsonl \
     --dry-run

   reach-around counts history-import-beacons \
     --config site.yaml \
     --csv beacons-link-in-bio.csv \
     --file beacons-pre-cutover-history.jsonl

   reach-around counts history-verify --file beacons-pre-cutover-history.jsonl
   ```

   Pass: both imports and verification exit 0; the import's history-record count is twice its `Daily` row count, and the verification count matches the import. Record the output, digest and last date in the private cutover record. Verify the backup metadata against the original. For a newer export, use a new empty destination and repeat the import and verification.

3. **48-hour soak.** After two full UTC days, obtain the matching Beacons daily views and clicks and map the `Daily` rows to the comparison shape without titles or URLs. The documented combined command uses example dates and a private output directory:

   ```text
   RA_D1_TOKEN=... RA_D1_ACCOUNT_ID=... RA_D1_DATABASE_ID=... \
     scripts/proof-export.sh --out ~/private/proof --since 2026-11-01 --until 2026-11-02 \
     --beacons beacons-days.csv
   ```

   Supply credentials through the environment as described in [analytics acceptance](analytics-acceptance.md#day-2-export-in-one-command). Alternatively, with both comparison files prepared, use:

   ```text
   python3 -I scripts/check-analytics.py --beacons beacons-days.csv --ours ours-days.csv
   ```

   Set the window to the two full UTC days as documented. Pass: the check exits 0 with no gap or mismatch. Record the result privately; a changed candidate restarts the soak.

4. **Forms and leads.** Establish what Beacons can export, save any available exports to the encrypted non-Git backup and compare the stored row count and backup metadata with the private record. Pass: the recorded lead row count matches the stored export, and each form is rebuilt or deliberately dropped. Resolve the open question below before claiming an export format or import path.

## Forms and leads

This repository documents no Beacons forms or leads export format. The open
question for the owner is: **What does Beacons offer for exporting forms and
leads, and what file format does it provide?** The engine's kit gate can store
new leads, alert the maintainer, show a lead with masked output and delete a
lead; see [the parity research](research/beacons-parity.md) and
[lead retention](kit.md#lead-retention-and-deletion). No Beacons lead importer
is documented. The kit gate and business inquiry form are the documented forms;
other forms need to be rebuilt or deliberately dropped.

## What can go wrong

- Parity removes known tracking parameters before comparison; it does not test whether links answer.
- A header mismatch or invalid UTF-8 causes an input to be refused; use the exact documented shape.
- Extra or unknown sections in the all-time CSV are refused. The importer validates every section, even though it stores only `Daily`.
- Missing days cause a soak gap, not a zero; wait for a full day or correct the export.
