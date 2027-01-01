<!-- SPDX-License-Identifier: Apache-2.0 -->
# Grafana path: `reach-around grafana-export`

Grafana reads one small SQLite file on your machine. It never gets a Cloudflare
token, the Worker's database or a raw table. A local job makes the file from
the same read-only export that [`reach-around report`](report.md) reads (see
"Making the export" there), and only floored daily aggregates reach it.

```
scripts/pull-analytics-export.py --apply ...  ->  export.json  (D1 Read)
reach-around grafana-export --input export.json --output grafana.sqlite3
Grafana SQLite data source      ->  grafana.sqlite3
```

Only the pull contacts Cloudflare. The Grafana export runs offline without a token.

## Run it

```
reach-around grafana-export --input export.json --output grafana.sqlite3 \
    [--site links] [--floor 5] [--cutover YYYY-MM-DD] [--archive DIR] \
    [--history PATH] [--config PATH]
```

- `--input` is repeatable (CSV needs one file per table). The loader is the
  report's: bounded, fail closed, and it refuses a file that carries an
  address, user agent, header, lead column or any column outside the list.
- `--site` picks one site id (default `links`); one file holds one site.
- `--floor` can only be raised (default and minimum 5).
- `--cutover` is the config's `cutover_date`. Once that UTC day has arrived,
  the store carries it in metadata, labels the retained window as `before`,
  `after`, or `spans`, and adds a marker that Grafana can use as an annotation.
- `--archive` is the directory made by `reach-around analytics-archive`. It adds
  the monthly series (up to 25 closed months). The cells were floored before they
  were archived; the job only sums them. Without it the monthly tables are empty.
  The daily tables keep the 90 day ceiling either way.
- `--output` must be in an existing directory that is not itself a symbolic
  link. The file is built in memory, written beside the target through that
  directory (no link is followed) and moved into place whole, so Grafana never
  sees a half-written file. The job replaces only a file it made (it carries a
  marker in the SQLite header) and refuses a symbolic link, a directory, or any
  other file.
- Exit 0 on success; 2 for a usage problem, a refused export or an unusable
  output path. On failure nothing is written.
- The output is deterministic: the same export gives the same bytes, whatever
  the row order in the input. Nothing in the file is a clock reading.

## The views subset

Only these tables exist. Days are UTC `YYYY-MM-DD`.

| Table | Columns | Content |
|---|---|---|
| `grafana_counts_daily` | `day`, `platform`, `metric`, `value` | latest permitted history point per UTC day within the export retention window, values below floor omitted; optional `--history` |
| `grafana_groups_daily` | `day`, `group_id`, `route_class`, `clicks` | sums of printed link and icon rows, optional `--config` |
| `grafana_kit_daily` | `day`, `kind`, `events` | gate views and unlocks at or above the floor |
| `grafana_views_daily` | `day`, `bot_class`, `views` | all four bot classes (`h` likely human, `v` verified crawler as claimed, `a` automated, `s` suspicious) |
| `grafana_pages_daily` | `day`, `page`, `views` | likely-human views per page |
| `grafana_sources_daily` | `day`, `source`, `views` | likely-human views per source: a referrer host, `utm:<name>`, `(direct)`, `(internal)`, `(other)` |
| `grafana_countries_daily` | `day`, `country`, `views` | likely-human views per country (two letters, or `other`) |
| `grafana_clicks_daily` | `day`, `link_id`, `clicks` | link clicks per day and link |
| `grafana_clicks_monthly` | `month`, `link_id`, `clicks` | clicks per UTC month (`YYYY-MM`) and link, from the 25 month archive (see [report.md](report.md)); empty without `--archive` |
| `grafana_sources_monthly` | `month`, `source`, `clicks` | click source label totals per month; includes `(below the floor)` |
| `grafana_countries_monthly` | `month`, `country`, `clicks` | click country totals per month; includes `(below the floor)` |
| `grafana_gaps_daily` | `day`, `status`, `reason` | days with no (`gap`) or partial (`partial`) collection and why: `outage`, `quota`, `kill_switch`, `site_kill_switch` (joined with `+` on a partial day). Coverage is account-wide, not per site. Draw these days as gaps; no other table has a row of zeros for them. Empty when `analytics_coverage` is not in the export. |
| `grafana_annotations` | `day`, `text` | one `Reach Around cutover` marker when an active cutover is supplied, plus partial-month markers for archived months with `capacity_ok=false` |
| `grafana_meta` | `key`, `value` | `site`, `floor`, `schema_version`, plus `cutover_utc` and `window_era` when an active cutover is supplied. Schema version 5 |

History exports Twitch and Kick followers and subscribers, plus YouTube subscribers, from API or manual records. Records tagged with a private analytics provider are excluded. YouTube API subscriber counts require the YouTube Data API provider tag. History is limited to the 90 days ending on the export reference date, including when the site export has no daily events.

Join `grafana_gaps_daily` to every panel whose date range can cross a gap, and
show the reason in the panel annotation or title. See the generic
[collection gaps runbook](collection-gaps-runbook.md) for response and recovery.

Left out on purpose: unique-visitor counts (they do not add up across cells),
region and city, browser, system, language, window size, network type, bot
reasons, leads, and every raw row. Click rows are counted; none
is copied.

## The floor

For the original views and clicks tables, a cell under the floor is never
written alone. The small cells of that day are merged into one row labeled `(below the floor)`, and only
when the merge reaches the floor. To make that merge safe, whenever any cell is
hidden the largest shown cell joins the merged row too (the report does the
same). In `grafana_views_daily` the `h` row is never the shown row that gets
pulled into the merge, so if a remainder cannot be made safe without it, the
small classes are dropped. When `h` itself is under the floor it is merged, so
the `(below the floor)` row in that table (it sits in the `bot_class` column)
can hold human views.

This is label suppression, not k-anonymity. Someone who holds two days or two
tables can still subtract one from another. Share a chart, not the file.

The file follows the same 90 day ceiling as every other local copy
(`docs/analytics-design.md`, threat B2): the job keeps only the newest 90 days of analytics and kit events,
counted back from the export reference date, and drops older
rows. Rebuild it from a fresh export and delete old copies.

## Example queries

Each block runs against a store made by the job (a test runs them).

Likely-human views per day (a stat or time series panel):

```sql
SELECT day AS time, views FROM grafana_views_daily WHERE bot_class = 'h' ORDER BY day;
```

Share of not-human traffic per day, among the classes shown. The suppression
row is left out because it can hold human views too, so a day where `h` is
hidden reads as a share of the visible classes only:

```sql
SELECT day, SUM(CASE WHEN bot_class = 'h' THEN 0 ELSE views END) * 100.0 / SUM(views) AS not_human_percent FROM grafana_views_daily WHERE bot_class <> '(below the floor)' GROUP BY day ORDER BY day;
```

Top pages:

```sql
SELECT page, SUM(views) AS views FROM grafana_pages_daily GROUP BY page ORDER BY views DESC LIMIT 10;
```

Sources:

```sql
SELECT source, SUM(views) AS views FROM grafana_sources_daily GROUP BY source ORDER BY views DESC;
```

Countries:

```sql
SELECT country, SUM(views) AS views FROM grafana_countries_daily GROUP BY country ORDER BY views DESC;
```

Clicks per 100 likely-human views (a ratio, not a conversion rate):

```sql
SELECT c.day, c.clicks * 100.0 / v.views AS clicks_per_100_views FROM (SELECT day, SUM(clicks) AS clicks FROM grafana_clicks_daily GROUP BY day) AS c JOIN grafana_views_daily AS v ON v.day = c.day AND v.bot_class = 'h' ORDER BY c.day;
```

Cutover annotation:

```sql
SELECT day AS time, text FROM grafana_annotations ORDER BY day;
```

The `(below the floor)` row is a real total of several small cells, not a
category: filter it out of pie charts, or label it.

## Not covered

- The Grafana side is not part of the export job. Example provisioning, three
  dashboards, a synthetic sample and a rootless Podman recipe live in
  [`examples/grafana/`](../examples/grafana/README.md). Push or scrape sinks are
  not covered.
- The store is as fresh as the export. A stale export gives a stale chart.
- A funnel with sources joined to clicks is not offered: clicks carry no
  source.

## Local example dashboards

The [example recipe](../examples/grafana/README.md) generates a synthetic export,
loads it with `grafana-export`, and runs a separate rootless Grafana on
`127.0.0.1:3300` using either Compose or Quadlet. It documents the required
local image, SQLite plugin, and Podman secret. Supply `--history PATH` using
the path configured as `numbers.history_file` and
`--config PATH` for group assignments. History values and kit counts below the
requested floor are omitted. Group rows are sums of the report's printed link
rows only; a withheld link or icon table suppresses the group section for that day.

## Not yet shown

Kit inquiries are not shown because the kit event schema records no inquiry event.

## Hourly aggregate pull (example, runtime unverified)

The [user service](../deploy/systemd/reach-around-pull.service) and
[timer](../deploy/systemd/reach-around-pull.timer) refresh
`~/reach-around-grafana/input/export.json` at minute 08.
`deploy/podman/reach-around-grafana-export.container` and
`deploy/podman/reach-around-grafana-export.timer` run the offline exporter at
minute 20 and set `Requires=reach-around-pull.service` alongside
`After=reach-around-pull.service`, so boot catch-up or scheduled runs pull
fresh aggregates first and fail closed without exporting stale data if the pull
fails. Because `reach-around-pull.service` is `Type=oneshot` without
`RemainAfterExit=yes`, `Requires=reach-around-pull.service` starts a fresh pull
whenever the exporter runs; if you enable `reach-around-grafana-export.timer`,
you can leave `reach-around-pull.timer` disabled to keep one pull per hour
instead of two.

**Access and cost.** Use a dedicated Cloudflare token with **D1 Read** only
on the intended account. The [D1 query reference](https://developers.cloudflare.com/api/d1/methods/query/)
lists that permission (checked 2026-12-17). Assume it can read every database
in the account, including leads. The script cannot verify scope. See the
[permission analysis](research/d1-read-token.md). Store it as `RA_D1_TOKEN`
and the account ID as `RA_D1_ACCOUNT_ID` in Doppler project `reach-around`,
config `dev`. The example requests only those two values, disables fallback
files and maps them to Wrangler's environment. Keep deployment credentials,
local dotenv files and untrusted executables out of the job. Each run makes
14 queries, including full aggregate table reads. Check D1 read usage and
cost before enabling the timer.

**What changes.** The first query must return exactly one `analytics` role
from `db_identity`. The remaining queries read the aggregate tables in
[Making the export](report.md#making-the-export), including anonymous weekly
counts, click rollups and coverage. They run separately, so the result can
span a rollup. No raw events, visitor state, admission counters or leads are
queried. Daily click and group panels populate from the daily click rollups
(`click_country_daily`, with `click_src_daily` as fallback when country rollups
are absent), while kit panels stay empty because `kit_events` lives strictly in
`LEADS_DB`. Missing panels do not mean zero activity. Treat the input as
private, including cells below the display floor.

**Setup.** The example assumes Linux with procfs, this checkout at
`~/src/Reach-Around`, a Python environment with the project dependencies in
`.venv`, the locked Worker Wrangler in `worker/node_modules/.bin`, Node on the
service PATH, and Doppler authenticated for the user service. Verify the
`DB` binding in the trusted Worker configuration. Adjust the example paths
before copying. From the checkout, preview without credentials or writes.

```sh
.venv/bin/python -I -B scripts/pull-analytics-export.py --out-dir ~/reach-around-grafana/input
```

Create a new private input directory outside Git with no symlink components.
Install the examples only if the unit names are unused. Starting the service
performs a real pull.

```sh
install -d -m 0700 ~/reach-around-grafana/input
install -d ~/.config/systemd/user
cp -n deploy/systemd/reach-around-pull.{service,timer} ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user start reach-around-pull.service
```

**Verify before scheduling.** Expect a successful service result, a fresh
mode 600 file and a successful offline export into the shared SQLite directory
used by `deploy/podman/reach-around-grafana-export.container` and
`deploy/podman/reach-around-grafana.container` (`~/reach-around/sqlite`; use
`~/reach-around-grafana/data` instead if you run the standalone
`examples/grafana/quadlet/` recipe). Keep the SQLite output separate from the
input. Then enable the timer and check its next run.

```sh
systemctl --user show reach-around-pull.service -p Result -p ExecMainStatus
stat -c '%a %y' ~/reach-around-grafana/input/export.json
install -d -m 0700 ~/reach-around/sqlite
.venv/bin/reach-around grafana-export --input ~/reach-around-grafana/input/export.json \
  --output ~/reach-around/sqlite/grafana.sqlite3
systemctl --user enable --now reach-around-pull.timer
systemctl --user list-timers reach-around-pull.timer
```

Each Wrangler call has 25 seconds, so the 14 calls need at most 350 seconds.
The unit allows 10 minutes (`TimeoutStartSec=10min`) to leave margin for startup,
validation and publication. A refused identity or unsafe destination
exits 3. Query, schema and privacy failures exit nonzero and preserve the
previous file. The runner checks dump values and validates the staged file
with the report loader before atomic replacement. Monitor the pull service
result and `export.json` input age alongside SQLite freshness using
`scripts/local-health.py` and `deploy/systemd/reach-around-local-health.service`
(which check `--oneshot-unit reach-around-pull.service` and
`--input-file %h/reach-around-grafana/input/export.json` in addition to
`reach-around-grafana-export.service` and `grafana.sqlite3`).
`deploy/podman/reach-around-grafana-export.container` ships in this checkout
with `Requires=reach-around-pull.service` so a failed pull blocks stale export.
Live D1, Doppler, timer execution and alert delivery remain unverified.

**Rollback.** Stop scheduling and any active pull, revoke the dedicated token
if retiring it, and resume the [manual input](report.md#making-the-export).
Keep the last good input private and observe the retention limits above.

```sh
systemctl --user disable --now reach-around-pull.timer
systemctl --user stop reach-around-pull.service
```
