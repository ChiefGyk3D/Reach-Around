# Worker baseline reset, December 2026

Issue #1213 (slice S2a of epic #753, the storage redesign). This note records what the single
baseline migration `worker/migrations/0001_baseline.sql` replaced, how its equivalence to the old
19-file chain was checked, and where it differs on purpose. The schema rules it follows are
`docs/design/schema-conventions.md`; the plan is `docs/design/storage-architecture.md`.

## 1. What changed

The 19 files `0001` through `0023` (with gaps, since some numbers were never used) are replaced by one
file. The baseline holds no data migration: it defines the schema of an empty database. How a database
that already holds data gets here is a cutover question (`docs/cutover-runbook.md`, section 2.3), not
this file's. The old chain stays in git history at the parent of the commit that introduced this note.

1. Every table is `STRICT`; a composite primary key is `WITHOUT ROWID` (rules `strict`, `without-rowid`).
2. Integer counts are named `n` and are `INTEGER NOT NULL CHECK (n >= 0)` (rules `count-name`,
   `count-shape`). `views`, `clicks` and `uniques` keep their names: they are the exported column names
   of the rollup tables (the Python export reads them) and mean what they say, and the lint refuses only
   `count`, `cnt` and `*_count`.
3. `day_tz` is gone from `view_daily`, `view_dim_daily`, `view_geo_daily` and `view_rollup_log`
   (rule `no-day-tz`). Every rollup wrote the literal `UTC`.
4. The overloaded `counters (key, day, count)` table is split by purpose into six tables, each with a
   closed key shape and its own purge predicate (`COUNTER_PURGE` in `worker/src/kit/limits.ts`). A purge
   no longer reads a key's spelling to decide what a row is. See section 3.
5. The numeric `view_meta` rows (text counters keyed `bud:` and `cap:`, plus `rollup_overdue_rows` and
   `click_counter_err`) moved to integer tables. `view_meta` keeps only text state. See section 4.
6. `alert_quota.site` and `alert_dedup.site` are renamed `host`: they hold `SITE_HOST` (a host name
   with dots), never a site id, so the shared `site` CHECK never applied to them.
7. `click_events` and its 90-day retention are unchanged (`DEFAULT_KEEP_DAYS` in `worker/src/retention.ts`).

## 2. The legacy lead tables stay, empty

`leads`, `kit_events`, `kit_meta` and the two `kit_meta_floor_*` triggers keep their stored columns and
trigger bodies. The virtual `leads.email_label_stage` stores nothing. It splits the 63-character label
check to fit the SQLite 3.45 parser and D1's 50-byte pattern limit.
This is a decision, not an oversight: the analytics Worker no longer writes them (the lead tables live in
`LEADS_DB`), but `worker/src/kit/separation.ts` proves the analytics database holds no lead rows by
reading them, the `scripts/move-legacy-leads.py` tool freezes and drains them, and the dump allowlist
`scripts/dump-schema.json` names them. Removing them is the job of the leads baseline (#1214) and the
cutover, after the move script has run on every live database. The repair statements of the old
0021/0022 (raising a negative floor to now) are not carried: a fresh table has no negative floor.

## 3. The counters split

| old key family (`counters.key`) | new table | key | purge predicate |
|---|---|---|---|
| `cw-<site>`, `cwh-<site>-<HH>`, `cwl-<u or v>-<site>`, `cf-<site>_<link>`, `cd-<site>` | `click_ceiling` | `(day, site, kind, slot)` with kind `day`, `hour`, `lane`, `first`, `drop` | day older than `COUNTER_KEEP_DAYS` (2) |
| `cs-bad` | `click_setup_flag` | `(day)` | same |
| `jt-<40 hex>` | `token_claim` kind `jt` | `(day, kind, id)` | `jt` rows older than `CLAIM_KEEP_DAYS` (1), and every kind older than `COUNTER_KEEP_DAYS` |
| `pw-<40 hex>`, `ts-<40 hex>` | `token_claim` kind `pw`, `ts` | `(day, kind, id)` | older than `COUNTER_KEEP_DAYS` |
| `mp-<site>` (day plus hour) | `mint_site_hour` | `(day, site, hour)` | day older than `COUNTER_KEEP_DAYS` |
| `pvl-<u or v>-<site>` | `view_lane` | `(day, site, lane)` | same |
| every other key: `route-gate`, `route-view`, `mail`, `alert`, `newlead`, `inquiry`, `leadcap-alert`, `gatebusy-alert`, `gate-watch`, `mintpow` | `budget_use` | `(period, key)`, a UTC day or a UTC hour | `period` older than `COUNTER_KEEP_DAYS` |

The old purge deleted by key range and by `length(day)`; the new one is one `db.batch` of one bounded
`DELETE` per table, so the hourly cron still meters it as one query. A single call may delete up to the
batch size per table (six tables), not the batch size in total. The claim purge (`purgeOldClaims`) keeps
its two-query bound and now deletes `token_claim` rows of kind `jt` only.

## 4. The `view_meta` split

| old `view_meta.key` | new home |
|---|---|
| `bud:<8-digit hour>:<site>:<pv, pvbot, pvv, pvvbot>` | `view_budget (site, day, hour, cls, n)` |
| `bud:<hour>:_all:<class>` | `view_budget_all (day, hour, cls, n)` (`_all` was a pseudo-site, not a valid site id) |
| `cap:<hour>:<site>:<16 hex>` and `...v` | `view_cap (site, day, hour, cap, n)` |
| `cap:<hour>:_all:<16 hex>` | `view_cap_all (day, hour, cap, n)` |
| `rollup_overdue_rows` | `meta_count` key `rollup_overdue_rows` |
| `click_counter_err` | `meta_count` key `click_counter_err` |
| `rollup_last_ok`, `rollup_err`, `rolled_through:<site>`, `rollup_failed_day:<site>`, `rollup_lease`, `rollup_overdue`, `purge_backlog`, `click_purge_backlog`, `config_err`, `health:<condition>` | stay in `view_meta` (text) |

All four hourly primary keys start with `(day, hour)` so the purge can search by age.
The hour is stored as the UTC `day` plus `hour` 0 to 23 (it was an hours-since-1970 number padded to
eight digits). The retention purge removes budgets older than 48 hours and per-client caps older than the
previous hour with a row-value comparison `(day, hour) < (?, ?)`, the same cut the padded-key range
delete made. `meta_count.key` is limited to the two names above by a CHECK.

## 5. Column mapping, every old table and column

"removed" means the column has no counterpart, and the note says why. A row with several targets
means the old column held several kinds of value that now live in different tables. A test
(`tests/test_baseline_reset_doc.py`) reads this table and refuses a target that is not a real column of
the baseline, a missing old table, and a baseline table that is neither a target nor listed as new in
section 6.

| old table.column | new table.column (or removed) | note |
|---|---|---|
| `alert_dedup.site` | `alert_dedup.host` | holds SITE_HOST, never a site id |
| `alert_dedup.event_hash` | `alert_dedup.event_hash` |  |
| `alert_dedup.expires_at` | `alert_dedup.expires_at` |  |
| `alert_quota.site` | `alert_quota.host` | holds SITE_HOST (with dots), never a site id |
| `alert_quota.channel` | `alert_quota.channel` |  |
| `alert_quota.scope` | `alert_quota.scope` |  |
| `alert_quota.window_start` | `alert_quota.window_start` |  |
| `alert_quota.count` | `alert_quota.n` | count-name rule |
| `analytics_coverage.day` | `analytics_coverage.day` |  |
| `analytics_coverage.hours` | `analytics_coverage.hours` |  |
| `anonymous_ceiling.site` | `anonymous_ceiling.site` |  |
| `anonymous_ceiling.day` | `anonymous_ceiling.day` |  |
| `anonymous_ceiling.count` | `anonymous_ceiling.n` | count-name rule |
| `anonymous_weekly.site` | `anonymous_weekly.site` |  |
| `anonymous_weekly.week` | `anonymous_weekly.week` |  |
| `anonymous_weekly.kind` | `anonymous_weekly.kind` |  |
| `anonymous_weekly.target_id` | `anonymous_weekly.target_id` |  |
| `anonymous_weekly.count` | `anonymous_weekly.n` | count-name rule |
| `click_budget.site` | `click_budget.site` |  |
| `click_budget.day` | `click_budget.day` |  |
| `click_budget.hour` | `click_budget.hour` |  |
| `click_budget.clicks` | `click_budget.clicks` |  |
| `click_budget_lh.site` | `click_budget_lh.site` |  |
| `click_budget_lh.day` | `click_budget_lh.day` |  |
| `click_budget_lh.hour` | `click_budget_lh.hour` |  |
| `click_budget_lh.clicks` | `click_budget_lh.clicks` |  |
| `click_capacity.site` | `click_capacity.site` |  |
| `click_capacity.day` | `click_capacity.day` |  |
| `click_capacity.marked_at` | `click_capacity.marked_at` |  |
| `click_capacity.first_hour` | `click_capacity.first_hour` |  |
| `click_capacity.folded` | `click_capacity.folded` |  |
| `click_country_daily.site` | `click_country_daily.site` |  |
| `click_country_daily.day` | `click_country_daily.day` |  |
| `click_country_daily.link_id` | `click_country_daily.link_id` |  |
| `click_country_daily.country` | `click_country_daily.country` |  |
| `click_country_daily.clicks` | `click_country_daily.clicks` |  |
| `click_country_daily.destination_kind` | `click_country_daily.destination_kind` |  |
| `click_country_monthly.site` | `click_country_monthly.site` |  |
| `click_country_monthly.month` | `click_country_monthly.month` |  |
| `click_country_monthly.link_id` | `click_country_monthly.link_id` |  |
| `click_country_monthly.country` | `click_country_monthly.country` |  |
| `click_country_monthly.clicks` | `click_country_monthly.clicks` |  |
| `click_country_monthly.destination_kind` | `click_country_monthly.destination_kind` |  |
| `click_events.id` | `click_events.id` |  |
| `click_events.ts` | `click_events.ts` |  |
| `click_events.link_id` | `click_events.link_id` |  |
| `click_events.country` | `click_events.country` |  |
| `click_events.site` | `click_events.site` |  |
| `click_events.src` | `click_events.src` |  |
| `click_events.destination_kind` | `click_events.destination_kind` |  |
| `click_funnel_state.site` | `click_funnel_state.site` |  |
| `click_funnel_state.from_day` | `click_funnel_state.from_day` |  |
| `click_hop_daily.site` | `click_hop_daily.site` |  |
| `click_hop_daily.day` | `click_hop_daily.day` |  |
| `click_hop_daily.link_id` | `click_hop_daily.link_id` |  |
| `click_hop_daily.destination_kind` | `click_hop_daily.destination_kind` |  |
| `click_hop_daily.hop` | `click_hop_daily.hop` |  |
| `click_hop_daily.clicks` | `click_hop_daily.clicks` |  |
| `click_hop_monthly.site` | `click_hop_monthly.site` |  |
| `click_hop_monthly.month` | `click_hop_monthly.month` |  |
| `click_hop_monthly.link_id` | `click_hop_monthly.link_id` |  |
| `click_hop_monthly.destination_kind` | `click_hop_monthly.destination_kind` |  |
| `click_hop_monthly.hop` | `click_hop_monthly.hop` |  |
| `click_hop_monthly.clicks` | `click_hop_monthly.clicks` |  |
| `click_landing_daily.site` | `click_landing_daily.site` |  |
| `click_landing_daily.day` | `click_landing_daily.day` |  |
| `click_landing_daily.link_id` | `click_landing_daily.link_id` |  |
| `click_landing_daily.destination_kind` | `click_landing_daily.destination_kind` |  |
| `click_landing_daily.landing` | `click_landing_daily.landing` |  |
| `click_landing_daily.clicks` | `click_landing_daily.clicks` |  |
| `click_landing_monthly.site` | `click_landing_monthly.site` |  |
| `click_landing_monthly.month` | `click_landing_monthly.month` |  |
| `click_landing_monthly.link_id` | `click_landing_monthly.link_id` |  |
| `click_landing_monthly.destination_kind` | `click_landing_monthly.destination_kind` |  |
| `click_landing_monthly.landing` | `click_landing_monthly.landing` |  |
| `click_landing_monthly.clicks` | `click_landing_monthly.clicks` |  |
| `click_landing_state.site` | `click_landing_state.site` |  |
| `click_landing_state.from_day` | `click_landing_state.from_day` |  |
| `click_month_log.site` | `click_month_log.site` |  |
| `click_month_log.month` | `click_month_log.month` |  |
| `click_month_log.rolled_at` | `click_month_log.rolled_at` |  |
| `click_month_log.exhausted_days` | `click_month_log.exhausted_days` |  |
| `click_month_log.folded_clicks` | `click_month_log.folded_clicks` |  |
| `click_seal.site` | `click_seal.site` |  |
| `click_seal.day` | `click_seal.day` |  |
| `click_seal.sealed_at` | `click_seal.sealed_at` |  |
| `click_src_daily.site` | `click_src_daily.site` |  |
| `click_src_daily.day` | `click_src_daily.day` |  |
| `click_src_daily.link_id` | `click_src_daily.link_id` |  |
| `click_src_daily.src` | `click_src_daily.src` |  |
| `click_src_daily.clicks` | `click_src_daily.clicks` |  |
| `click_src_daily.destination_kind` | `click_src_daily.destination_kind` |  |
| `click_src_monthly.site` | `click_src_monthly.site` |  |
| `click_src_monthly.month` | `click_src_monthly.month` |  |
| `click_src_monthly.link_id` | `click_src_monthly.link_id` |  |
| `click_src_monthly.src` | `click_src_monthly.src` |  |
| `click_src_monthly.clicks` | `click_src_monthly.clicks` |  |
| `click_src_monthly.destination_kind` | `click_src_monthly.destination_kind` |  |
| `counters.key` | `budget_use.key`, `token_claim.kind`, `token_claim.id`, `mint_site_hour.site`, `view_lane.site`, `view_lane.lane`, `click_ceiling.site`, `click_ceiling.kind`, `click_ceiling.slot` | split by key family (see the key table below) |
| `counters.day` | `budget_use.period`, `token_claim.day`, `mint_site_hour.day`, `mint_site_hour.hour`, `view_lane.day`, `click_ceiling.day`, `click_setup_flag.day` | a day, or a day and hour for the hourly families |
| `counters.count` | `budget_use.n`, `mint_site_hour.n`, `view_lane.n`, `click_ceiling.n`, `click_setup_flag.n` | removed for token_claim: a claim row's existence is the whole fact and its count was always 1 |
| `db_identity.role` | `db_identity.role` |  |
| `kit_events.id` | `kit_events.id` |  |
| `kit_events.ts` | `kit_events.ts` |  |
| `kit_events.lead_id` | `kit_events.lead_id` |  |
| `kit_events.kind` | `kit_events.kind` |  |
| `kit_meta.key` | `kit_meta.key` |  |
| `kit_meta.value` | `kit_meta.value` |  |
| `leads.id` | `leads.id` |  |
| `leads.email` | `leads.email` |  |
| `leads.created_ts` | `leads.created_ts` |  |
| `leads.last_seen_ts` | `leads.last_seen_ts` |  |
| `leads.verified_ts` | `leads.verified_ts` |  |
| `leads.source` | `leads.source` |  |
| `leads.country` | `leads.country` |  |
| `leads.last_view_alert_ts` | `leads.last_view_alert_ts` |  |
| `leads.last_view_event_ts` | `leads.last_view_event_ts` |  |
| `leads.last_cc_alert_ts` | `leads.last_cc_alert_ts` |  |
| `leads.session_floor_ts` | `leads.session_floor_ts` |  |
| `view_city_daily.site` | `view_city_daily.site` |  |
| `view_city_daily.day` | `view_city_daily.day` |  |
| `view_city_daily.country` | `view_city_daily.country` |  |
| `view_city_daily.region` | `view_city_daily.region` |  |
| `view_city_daily.city` | `view_city_daily.city` |  |
| `view_city_daily.bot_class` | `view_city_daily.bot_class` |  |
| `view_city_daily.views` | `view_city_daily.views` |  |
| `view_city_daily.uniques` | `view_city_daily.uniques` |  |
| `view_daily.site` | `view_daily.site` |  |
| `view_daily.day` | `view_daily.day` |  |
| `view_daily.day_tz` | removed | the rollup always wrote UTC; a report may display another zone |
| `view_daily.page` | `view_daily.page` |  |
| `view_daily.src_kind` | `view_daily.src_kind` |  |
| `view_daily.src` | `view_daily.src` |  |
| `view_daily.country` | `view_daily.country` |  |
| `view_daily.bot_class` | `view_daily.bot_class` |  |
| `view_daily.views` | `view_daily.views` |  |
| `view_daily.uniques` | `view_daily.uniques` |  |
| `view_dim_daily.site` | `view_dim_daily.site` |  |
| `view_dim_daily.day` | `view_dim_daily.day` |  |
| `view_dim_daily.day_tz` | removed | same |
| `view_dim_daily.dim` | `view_dim_daily.dim` |  |
| `view_dim_daily.value` | `view_dim_daily.value` |  |
| `view_dim_daily.bot_class` | `view_dim_daily.bot_class` |  |
| `view_dim_daily.views` | `view_dim_daily.views` |  |
| `view_dim_daily.uniques` | `view_dim_daily.uniques` |  |
| `view_events.id` | `view_events.id` |  |
| `view_events.ts` | `view_events.ts` |  |
| `view_events.page` | `view_events.page` |  |
| `view_events.src_kind` | `view_events.src_kind` |  |
| `view_events.src` | `view_events.src` |  |
| `view_events.country` | `view_events.country` |  |
| `view_events.region` | `view_events.region` |  |
| `view_events.city` | `view_events.city` |  |
| `view_events.browser` | `view_events.browser` |  |
| `view_events.bmajor` | `view_events.bmajor` |  |
| `view_events.os` | `view_events.os` |  |
| `view_events.device` | `view_events.device` |  |
| `view_events.lang` | `view_events.lang` |  |
| `view_events.vp` | `view_events.vp` |  |
| `view_events.net` | `view_events.net` |  |
| `view_events.bot_class` | `view_events.bot_class` |  |
| `view_events.reason` | `view_events.reason` |  |
| `view_events.first` | `view_events.first` |  |
| `view_events.site` | `view_events.site` |  |
| `view_geo_daily.site` | `view_geo_daily.site` |  |
| `view_geo_daily.day` | `view_geo_daily.day` |  |
| `view_geo_daily.day_tz` | removed | same |
| `view_geo_daily.country` | `view_geo_daily.country` |  |
| `view_geo_daily.region` | `view_geo_daily.region` |  |
| `view_geo_daily.city` | `view_geo_daily.city` |  |
| `view_geo_daily.bot_class` | `view_geo_daily.bot_class` |  |
| `view_geo_daily.views` | `view_geo_daily.views` |  |
| `view_geo_daily.uniques` | `view_geo_daily.uniques` |  |
| `view_hour_daily.site` | `view_hour_daily.site` |  |
| `view_hour_daily.day` | `view_hour_daily.day` |  |
| `view_hour_daily.hour` | `view_hour_daily.hour` |  |
| `view_hour_daily.bot_class` | `view_hour_daily.bot_class` |  |
| `view_hour_daily.views` | `view_hour_daily.views` |  |
| `view_hour_daily.clicks` | `view_hour_daily.clicks` |  |
| `view_meta.key` | `view_meta.key`, `meta_count.key`, `view_budget.cls`, `view_cap.cap` | text families stay; numeric families move (key table below) |
| `view_meta.value` | `view_meta.value`, `meta_count.n`, `view_budget.n`, `view_cap.n` | text values stay; numeric values are integers now |
| `view_rollup_log.site` | `view_rollup_log.site` |  |
| `view_rollup_log.day` | `view_rollup_log.day` |  |
| `view_rollup_log.day_tz` | removed | same |
| `view_rollup_log.raw_views` | `view_rollup_log.raw_views` |  |
| `view_rollup_log.views` | `view_rollup_log.views` |  |
| `view_rollup_log.uniques` | `view_rollup_log.uniques` |  |
| `view_rollup_log.rows_core` | `view_rollup_log.rows_core` |  |
| `view_rollup_log.rows_dim` | `view_rollup_log.rows_dim` |  |
| `view_rollup_log.rows_geo` | `view_rollup_log.rows_geo` |  |
| `view_rollup_log.rolled_at` | `view_rollup_log.rolled_at` |  |
| `view_rollup_log.max_id` | `view_rollup_log.max_id` |  |
| `view_rollup_log.rerolls` | `view_rollup_log.rerolls` |  |
| `view_rollup_log.reroll_closed` | `view_rollup_log.reroll_closed` |  |
| `visitor_seen.day` | `visitor_seen.day` |  |
| `visitor_seen.h` | `visitor_seen.h` |  |

## 6. Tables, indexes and triggers

Old tables kept under the same name (same columns except as the mapping above shows): `alert_dedup`,
`alert_quota`, `analytics_coverage`, `anonymous_ceiling`, `anonymous_weekly`, `click_budget`,
`click_budget_lh`, `click_capacity`, `click_country_daily`, `click_country_monthly`, `click_events`,
`click_funnel_state`, `click_hop_daily`, `click_hop_monthly`, `click_landing_daily`,
`click_landing_monthly`, `click_landing_state`, `click_month_log`, `click_seal`, `click_src_daily`,
`click_src_monthly`, `db_identity`, `kit_events`, `kit_meta`, `leads`, `view_city_daily`, `view_daily`,
`view_dim_daily`, `view_events`, `view_geo_daily`, `view_hour_daily`, `view_meta`, `view_rollup_log`,
`visitor_seen`. Old table removed: `counters` (split, section 3).

New tables (no old counterpart as a table): `budget_use`, `token_claim`, `mint_site_hour`, `view_lane`,
`click_ceiling`, `click_setup_flag`, `meta_count`, `view_budget`, `view_budget_all`, `view_cap`,
`view_cap_all`.

Indexes (9 before, 9 after): `anonymous_ceiling_day`, `anonymous_weekly_week`, `idx_click_events_ts`,
`idx_kit_events_lead`, `idx_kit_events_ts`, `idx_leads_created_ts`, `idx_leads_verified_ts`,
`idx_view_events_site_ts`, `idx_view_events_ts` are all kept with the same definitions. The two
`sqlite_autoindex_leads_*` are created by the engine.
Triggers (2 before, 2 after): `kit_meta_floor_insert`, `kit_meta_floor_update`, the same bodies.

## 7. Constraint changes beyond the renames

Found by comparing every `CHECK` of every table the two schemas share (the script is in section 9).
Column names, declared types, `NOT NULL`, defaults and primary key members are equal for every table
that kept its name except where the mapping table says otherwise.

- Tightened, and safe because the Worker only writes validated values: `anonymous_weekly.site` and
  `view_city_daily.site` now use the shared site pattern (they only had a length check);
  `anonymous_weekly.n`, `anonymous_ceiling.n` and `alert_quota.n` are `>= 0`.
- The shared site CHECK on `click_events`, `view_events`, `view_daily`, `view_dim_daily`, `view_geo_daily`
  and `view_rollup_log` keeps the old leading `site GLOB '[a-z0-9]*'` (a site id does not start with a
  hyphen). The other site-keyed tables never had it and still do not.
- `STRICT` is new on every table that was not strict. A column that was typeless-affinity before can no
  longer hold text in an integer column, so three damaged-row tests (text in `view_events.ts`,
  `.first` and `.bmajor`) now assert the insert is refused instead of storing a bad row.
- `click_events.site` and `view_events.site` keep `DEFAULT 'links'`. About 40 test inserts rely on it;
  dropping the default is a possible later cleanup.
- `budget_use.period` keeps the calendar CHECK the old `counters.day` had (month 01 to 12, day 01 to 31,
  short months, February at most 29, hour 00 to 23).
- The column order of the four click `*_daily` and `*_monthly` source and country tables is unchanged
  (`destination_kind` last); only the primary key lists it before the dimension, as before.

## 8. Behavior that must not change, and how it is kept

The same admit decisions, totals and fail-closed paths. The Worker statements keep their shape: the
check-then-increment pairs run in the same `db.batch`, a failed claim read still drops the view, and the
`changes()` chain of the click ceiling is unchanged apart from the table and column names. The recorded
admission batches in `worker/test/views/accept_golden.test.ts` and `accept_builder.test.ts` were
re-recorded: the same statements in the same order, retargeted from `view_meta` and `counters` text keys
to the integer tables. The remaining worker tests were rewritten through `worker/test/counters.ts`, an
adapter that names the old key vocabulary and reads or writes the real tables;
`worker/test/counters_adapter.test.ts` proves its mapping.

Tests removed with the old chain: `test/views/migration0007.test.ts` and `migration0008.test.ts` tested
the data backfill of those two migrations, which a fresh baseline has no use for. The `0021`/`0022`
file-specific tests (repair, partial application, guard before repair) in `test/kit/session.test.ts` and
`tests/test_migration_0022_floor_guard.py` became tests of the baseline triggers
(`tests/test_baseline_floor_guard.py`).

## 9. Equivalence check

Method (rerun it from git history):

1. Make two empty databases in one scratch folder (Python `sqlite3`, SQLite 3.46.1).
2. Apply the 19 old files, in file name order, to the first (`git show 103b5109:worker/migrations/<file>`).
3. Apply `worker/migrations/0001_baseline.sql` to the second.
4. Dump `sqlite_master` of each (`type, name, tbl_name, sql`, internal `sqlite_*` objects left out).
5. Compare per table: `pragma table_info` (name, type, not null, default, primary key position) and the
   list of `CHECK` clauses.

Result, read on 2026-12-14:

| | old chain | baseline |
|---|---|---|
| tables | 35 | 45 (35 minus `counters`, plus 6 split tables, `meta_count` and 4 hourly tables) |
| indexes (not engine made) | 9 | 9 |
| triggers | 2 | 2 |
| tables with identical `CREATE` text after comments are removed | `analytics_coverage`, `db_identity`, `kit_events`, `kit_meta` | same four |

Every other shared table differs only in the ways listed in sections 1, 2 and 7: the virtual label check, `STRICT` and
`WITHOUT ROWID`, the removed `day_tz`, the renamed `count` and `site` columns, and the four tightened
`CHECK` clauses. No shared table lost a column except `day_tz`.

## 10. Open points for the lead

- The legacy lead tables and the floor triggers remain in the analytics baseline (section 2). Drop them
  with the leads baseline (#1214) once `move-legacy-leads.py` has run everywhere.
- `LEADS_DB.kit_meta` has no floor triggers in `worker/leads-migrations` (the guard exists only on the
  analytics copy, which the Worker no longer writes). That is slice S2b's concern.
- Dropping the `DEFAULT 'links'` on the two event tables means editing about 40 test inserts.
- `views`, `clicks` and `uniques` were not renamed to `n`. Renaming would change the export contract.
- The baseline is for an empty database. A database that already holds the old chain is not upgraded
  by this file (its history records the old file names, so wrangler would try to run
  `0001_baseline.sql` and stop at the first table that exists). How to move such a database is a
  separate decision; this change does not do it and touches no live database.
- The schema-coupled checks follow the baseline (#1215): `scripts/erasure-stores.json` and its
  digests, `scripts/dump-schema.json` and `scripts/check-dump.py`'s tests, the table list of
  `scripts/backup-d1.sh`, and the column specs of `src/reach_around/funnel/export.py`. The export
  reader no longer accepts `day_tz` and reads `anonymous_weekly.n`; reading an export made before the
  reset is the job of the old-export adapter, a later slice.
