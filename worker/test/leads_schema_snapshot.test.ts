// SPDX-License-Identifier: Apache-2.0
// Issue #1214 (epic #753): the applied leads chain must equal the committed schema snapshot, the same
// way test/schema_snapshot.test.ts does for the analytics database. Regenerate with
// `npx vitest run -u test/leads_schema_snapshot.test.ts` and commit the diff.
import { env } from "cloudflare:workers";
import { expect, it } from "vitest";

const QUERY =
  "SELECT type, name, tbl_name, sql FROM sqlite_master " +
  "WHERE name NOT LIKE 'sqlite\\_%' ESCAPE '\\' AND name NOT LIKE '\\_cf\\_%' ESCAPE '\\' " +
  "AND name <> 'd1_migrations' ORDER BY type, name";

it("the applied leads schema equals the committed snapshot", async () => {
  const { results } = await env.LEADS_DB.prepare(QUERY).all<{
    type: string;
    name: string;
    tbl_name: string;
    sql: string | null;
  }>();
  expect(results.length).toBe(10); // something was collected: 5 tables and 5 indexes
  const dump =
    results
      .map((r) => `-- ${r.type} ${r.name} (on ${r.tbl_name})\n${(r.sql ?? "").trim()};`)
      .join("\n\n") + "\n";
  await expect(dump).toMatchFileSnapshot("./fixtures/leads-schema-snapshot.sql");
});
