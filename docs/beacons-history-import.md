<!-- SPDX-License-Identifier: Apache-2.0 -->
# Importing Beacons link-page history

Beacons offered the owner an all-time **Link in Bio analytics** CSV export. The
format below was verified from an export made on 2026-11-10. The real export is
private and must not be added to this repository.

## Verified export format

The file is UTF-8, comma-separated CSV with this exact header:

```csv
Section,Item,Detail,Views,Clicks,CTR (%)
```

It has these sections:

| Section | Item | Detail | Views | Clicks | CTR (%) |
| --- | --- | --- | --- | --- | --- |
| `Total` | `Link in Bio` | empty | integer | integer | number |
| `Daily` | date in `YYYY-MM-DD` form | empty | integer, including zero | integer | empty |
| `Links` | link title | destination URL | empty | integer | empty |
| `Social icons` | platform label | destination URL | empty | integer | empty |
| `Sources` | referrer host | empty | integer | integer | number, which may exceed 100 |
| `Devices` | device label | empty | integer | integer | number |
| `Countries` | lowercase region or locale label | empty | integer | integer | number |

The importer validates every section but stores only `Daily`. It does not store
link titles, destination URLs, referrer hosts, device labels, region labels, or
the export total. Each stored daily value has `source: imported` and
`note: Beacons`.

## Import

Choose a new private file that is separate from the history file populated by
`counts refresh`:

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
```

The command accepts at most 5 MiB and 100,000 data rows. It refuses a wrong
header, unknown section, malformed date, duplicate daily date, negative or
fractional count, invalid rate, invalid UTF-8, wrong column count, CSV formula
prefix in a text field, symbolic-link input, and nonempty destination. It
checks the complete export before writing. It does not call the Worker or any
network service.

## Show it in the media kit

The history file stays private and the site build never reads it. To show the
numbers in the kit's own block, export the small aggregate file the kit reads:

```text
reach-around counts history-export-imported \
  --file beacons-pre-cutover-history.jsonl \
  --out imported-history.json
```

It writes views and clicks per calendar month, the days each month holds and
the provenance words, and refuses a history file with anything but the
importer's records. Then set `kit.imported_history: imported-history.json` (see
[the media kit guide](kit.md#link-page-history-from-before-reach-around)). The
block is gated unless `kit.imported_history_public` is `true`, and its numbers
are never added to a collected number or the headline total.

## Verify before cancelling Beacons

The success line records three counts: all export rows, `Daily` rows, and
history records. The history-record count must be twice the daily-row count,
one views record and one clicks record for every exported day.

Before cancelling Beacons, record the successful command output in the private
cutover record, run `reach-around counts history-verify --file
beacons-pre-cutover-history.jsonl`, and confirm that its record count matches
the import output. Keep the original CSV in the encrypted non-Git backup
location. Verify its opaque backup ID, timestamp, row count and digest against
the stored file; only those metadata fields may be committed.
Do not paste either file into an issue or pull request. The day-30
reconciliation in [Analytics acceptance](analytics-acceptance.md) must also
pass before cancellation.
