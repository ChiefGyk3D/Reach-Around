# Schema conventions and the migration lint

Issue #1211, epic #753 (storage redesign). This is the short rulebook behind
`docs/design/storage-architecture.md` section 6. The lint
`.github/scripts/check-migrations.py` enforces it on every NEW migration (every file, in the
reset leads and store chains); the committed
snapshot `worker/test/fixtures/schema-snapshot.sql` makes every schema change a reviewed diff.

## 1. Rules

Each rule name below appears in square brackets in the lint's error line.

1. `[strict]` Every table is `STRICT`. Since `CREATE TABLE ... AS SELECT` cannot declare
   `STRICT`, define the table first and populate it with `INSERT INTO ... SELECT`.
2. `[count-name]` and `[count-shape]` An integer count column is named `n` and declared
   `n INTEGER NOT NULL CHECK (n >= 0)`. `count`, `cnt` and `*_count` are refused. `uniques`
   keeps its name because it means distinct visitors, not a count of rows or events.
3. `[key-shape]` A rollup table keyed by site uses one key shape: `(site, day, ...)` for a
   UTC day `YYYY-MM-DD`, `(site, month, ...)` for a UTC month `YYYY-MM`, or `(site, week, ...)`
   for a UTC week `YYYY-MM-DD` (the Monday). The period column is named `day`, `month` or
   `week`. `week` exists for `anonymous_weekly` (#1085) and was added with the Worker baseline
   (#1213). Counter purges search by age across sites. The lint requires `period` first for
   `budget_use`, `(day, site)` first for `mint_site_hour`, `view_lane` and `click_ceiling`,
   and `(day, hour, site)` first for `view_budget` and `view_cap`. The alert tables key by
   `host` and have no `site` column.
4. `[no-day-tz]` No `day_tz` column. Periods are UTC; a report may display another zone.
5. `[without-rowid]` A composite primary key means `WITHOUT ROWID`. A table with an integer
   surrogate key uses the rowid. Named and unnamed constraints follow the same key rules.
6. `[rebuild-pattern]` A key change is a rebuild, and a rebuild follows the one pattern in
   section 4.
7. `[numbering]` Migration numbers above the allowlist are unique and have no gap.

Not enforced by the lint yet (storage-architecture 6.1 items 3, 5 and 7, and the privacy
forbidden-name list of 6.3): the shared `site` CHECK, table naming and the forbidden column
names. They stay reviewed by hand. (The `view_meta` split landed in the Worker baseline, #1213.)

## 2. The allowlist

`SCHEMA_ALLOWLIST` in the lint lists the highest migration number per folder that predates
these rules. Files at or below it are not checked. `worker/migrations` is now -1: the
Worker baseline (#1213, `0001_baseline.sql`) replaced the old chain and is fully linted, and
CI runs it with `--no-legacy` so the additive rule applies from 0000. A new file in that
folder is checked at once.

The leads chain (`worker/leads-migrations`) and the snapshot store chain
(`src/reach_around/store/migrations`) were reset to one `0001_baseline.sql` each in #1214 and
are in `SCHEMA_FROM_START`: every file is checked, with no exemption.

## 3. The lint and the snapshot

- Lint: `python3 -I .github/scripts/check-migrations.py <folder>` runs in the `ci.yml`
  lint step for all three folders. `--schema` forces the rules on any other folder.
  The separate additive check exempts Worker migrations through 0017 by default.
  CI passes `--legacy-through 2` for the store and `--no-legacy` for leads.
- Negative fixtures: `tests/fixtures/migration_lint/<case>/` holds one refused case per
  rule; `tests/test_check_migrations_schema.py` proves each is refused, and that removing
  its rule lets it through, so no rule is decoration.
- Snapshot: `worker/test/schema_snapshot.test.ts` applies the chain the way the tests do
  and compares `sqlite_master` (ordered by type then name; SQLite and D1 internals
  excluded) with the committed file. It runs in the Worker CI job with the rest of
  `npm test`. After an intended schema change, regenerate with
  `npx vitest run -u test/schema_snapshot.test.ts` in `worker/` and commit the diff.

## 4. The one rebuild pattern

SQLite cannot add to a primary key, so a key change is a rebuild. One file per rebuild, in
this order (the lint checks that every step is present and in order):

```sql
-- rebuild: <table>   reason: <why>   rows expected: same
-- migration-phase: contract
PRAGMA defer_foreign_keys = true;
CREATE TABLE <table>_new ( ... target shape ... ) WITHOUT ROWID, STRICT;
INSERT INTO <table>_new (<explicit columns>) SELECT <explicit columns, with casts> FROM <table>;
CREATE TABLE _rebuild_guard (ok INTEGER NOT NULL CHECK (ok = 1)) STRICT;
INSERT INTO _rebuild_guard SELECT (SELECT COUNT(*) FROM <table>) = (SELECT COUNT(*) FROM <table>_new);
DROP TABLE _rebuild_guard;
DROP TABLE <table>;
ALTER TABLE <table>_new RENAME TO <table>;
-- recreate indexes here, then end
```

The `migration-phase: contract` line is required by the additive-migration rule (#768)
because the file drops and renames. Ship it in a release after the Worker stopped relying on
the old shape, and run it with the Worker idle (`docs/cutover-runbook.md`).

Recovery: D1's documentation does not say whether a failed migration file rolls back, so
the pattern is safe either way. A failure before `DROP TABLE <table>` leaves the original
table intact. The next run then stops at `CREATE TABLE <table>_new` (or at
`CREATE TABLE _rebuild_guard`) because a stray table exists. Recover by dropping the stray
`<table>_new` and `_rebuild_guard`, confirming `<table>` still has its rows, and re-running
the file.
