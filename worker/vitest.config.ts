// SPDX-License-Identifier: Apache-2.0
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { cloudflareTest, readD1Migrations } from "@cloudflare/vitest-plugin";
import { defineConfig } from "vitest/config";

export default defineConfig(async () => {
  // Build the path from import.meta.url (a string) rather than `new URL(...)`:
  // with @types/node 26 the global URL from workers-types no longer matches
  // node:url's URL, so passing one to fileURLToPath fails type-checking.
  const here = dirname(fileURLToPath(import.meta.url));
  const migrations = await readD1Migrations(resolve(here, "migrations"));
  // The leads database (issue #772) has its own migration folder and its own binding. The binding is
  // declared HERE for the tests and only as a comment in wrangler.toml, so no deploy path creates it early.
  const leadsMigrations = await readD1Migrations(resolve(here, "leads-migrations"));
  // The two snapshot databases (issue #1219) have their own folders and bindings, declared HERE for
  // the tests and only as comments in wrangler.toml. The private import bucket is declared here too.
  const snapshotsPublicMigrations = await readD1Migrations(resolve(here, "snapshots-public-migrations"));
  const snapshotsOwnerMigrations = await readD1Migrations(resolve(here, "snapshots-owner-migrations"));
  return {
    plugins: [
      cloudflareTest({
        wrangler: { configPath: "./wrangler.toml" },
        miniflare: {
          kvNamespaces: ["PUB", "KIT", "LIVE_KV"],
          analyticsEngineDatasets: { AE_EVENTS_DATASET: { dataset: "ra_events" } },
          bindings: {
            TEST_MIGRATIONS: migrations,
            TEST_LEADS_MIGRATIONS: leadsMigrations,
            TEST_SNAPSHOTS_PUBLIC_MIGRATIONS: snapshotsPublicMigrations,
            TEST_SNAPSHOTS_OWNER_MIGRATIONS: snapshotsOwnerMigrations,
          },
          d1Databases: {
            LEADS_DB: "00000000-0000-0000-0000-0000000000a2",
            SNAPSHOTS_PUBLIC_DB: "00000000-0000-0000-0000-0000000000b1",
            SNAPSHOTS_OWNER_DB: "00000000-0000-0000-0000-0000000000b2",
          },
          // The counter object (issue #1216) is declared HERE for the tests and only as a comment in
          // wrangler.toml, so no deploy path creates it early. SQLite backed, like the deployed class.
          durableObjects: { COUNTER_DO: { className: "CounterLedgerDO", useSQLite: true } },
          r2Buckets: ["IMPORTS_R2"],
        },
      }),
    ],
    test: { setupFiles: ["./test/apply-migrations.ts"] },
  };
});
