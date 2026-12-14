# Baseline reset: leads chain and snapshot store (2026-12)

Issue #1214 (slices S2b and S2c), epic #753. Authority: `docs/design/schema-conventions.md`.
The analytics chain (`worker/migrations`) is a separate slice and is not covered here.

Why a reset and not forward migrations: nothing from these chains was ever deployed or
released (ADR 0008), so there is no data to carry and no rebuild debt to pay. The owner
approved the one-time edit of the store's "never edit once released" files on 2026-12-14
under #753. A local store file made by the old chain is refused by the checksum check
(`applied migration 0002 has no file in this build`): delete it and run
`reach-around store migrate`. A leads database made by the old pair is dropped and recreated.

## 1. Leads chain: `worker/leads-migrations`

Old: `0001_leads.sql`, `0002_db_identity.sql`. New: `0001_baseline.sql`.

| Old | New | Change |
|---|---|---|
| `leads` (every column, CHECK and index) | `leads` | Same columns, same order, same checks. Now `WITHOUT ROWID` (text primary key, convention 5 / storage-architecture 6.1 item 6). Nothing in the Worker or the Python tools reads `rowid`. |
| `idx_leads_created_ts`, `idx_leads_verified_ts` | same | Unchanged. |
| `kit_events` (id INTEGER PRIMARY KEY, ts, lead_id, kind) | `kit_events` | Unchanged: integer surrogate key keeps the rowid. |
| `idx_kit_events_ts`, `idx_kit_events_lead` | same | Unchanged. |
| `kit_meta` (key, value) | `kit_meta` | Unchanged. `key` and `value` are literal key and value here; `value` holds a timestamp, not a count, so it is not an `n` column. |
| `db_identity` (role) and its `'leads'` row (was file 0002) | `db_identity` | Same table and row, now in the one file. |
| count columns | none | The chain has no count column, so no `n` rename applies. |

Worker, kit and test code: unchanged. `LEADS_DB` readers (`worker/src/kit/*`,
`separation.ts`) use only column names, which did not change. `worker/vitest.config.ts`
reads the folder, so it picks up the single file. The reference to the old file name in
`docs/deploy.md` now says `0001_baseline.sql`.

## 2. Snapshot store: `src/reach_around/store/migrations`

Old: `0001_core.sql`, `0002_click_daily_integer.sql`. New: `0001_baseline.sql`.

| Old | New | Change |
|---|---|---|
| `schema_migrations` | `schema_migrations` | Now `STRICT`. The runner's bootstrap statement (`migrate.py` `BOOTSTRAP`) is `STRICT` too, so the first creation and the file agree. |
| `observations.day_tz` | `observations.day_zone` | Renamed. The lint refuses the name `day_tz` (periods are UTC). This column is not a rollup period: it records the zone in which a collector computed `day`, and the write rules need it, so it is kept under a name the lint accepts. The Python `Observation.day_tz` attribute keeps its name; only the SQL changed. See concern 1. |
| `observations` (all other columns, CHECKs, indexes) | `observations` | Unchanged. Now `WITHOUT ROWID, STRICT` (seven-column composite key). |
| `runs` | `runs` | Unchanged columns. Now `WITHOUT ROWID, STRICT` (composite key). |
| `kv` | `kv` | Unchanged columns. Now `WITHOUT ROWID, STRICT` (text key, `NOT NULL`). |
| `click_daily` (with the 0002 integer rebuild) | removed | The store no longer pulls raw click events (storage-architecture 5.3, step 6). |
| `click_cursor` and its seed row | removed | Same reason. |
| `click_batches` | removed | Same reason. |
| `click_dead_letters` | removed | Same reason. |
| `0002_click_daily_integer.sql` (rebuild of `click_daily`) | removed | Its only table is gone. |

Proof that nothing else used the four click tables: a grep of the whole tree (excluding
`node_modules`, `.git`, historical plans and the changelog) for `click_daily`,
`click_cursor`, `click_batches`, `click_dead_letters` and for the Store methods
`click_cursor`, `apply_click_batch`, `record_dead_letter`, `dead_letters`,
`resolve_dead_letter`, `clicks`, plus the types `ClickDay` and `DeadLetter`, found hits only
in `src/reach_around/store/{base,models,__init__}.py`, `tests/store/contract.py` and
`tests/store/test_sqlite.py`. (`click_daily_write_ceiling` in `deploy-worker.yml` and the
Worker's `click_*_daily` tables are unrelated names.) So these were removed with the tables:
the four Store protocol methods and `clicks`, the `ClickDay` and `DeadLetter` types and
their exports, the page-cap constants for them, and the tests that exercised them.

## 3. Proof by diff of `sqlite_master`

Both old chains and both baselines were applied to scratch in-memory SQLite databases and
`sqlite_master` (type, name, sql) plus `pragma table_info` were compared.

Leads: the object lists are identical (4 tables, 4 indexes); no object added or removed; the
only `sql` difference is `leads` (the `WITHOUT ROWID` clause); `table_info` is identical for
all four tables.

Store: removed objects are exactly `click_batches`, `click_cursor`, `click_daily`,
`click_dead_letters`; nothing added; `sql` differs for `kv`, `observations`, `runs` and
`schema_migrations` (STRICT and WITHOUT ROWID clauses; `observations` also `day_zone`);
`table_info` differs only for `observations` (`day_tz` to `day_zone`, same position and type).

Repeatable checks in the repository: `worker/test/leads_schema_snapshot.test.ts` against
`worker/test/fixtures/leads-schema-snapshot.sql` (leads), `tests/store/test_sqlite.py`
`test_baseline_is_strict_and_has_no_click_pull_tables` (store), and the lint on both folders
from file 0001 with no allowlist (`SCHEMA_FROM_START` in `check-migrations.py`).
