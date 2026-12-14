// SPDX-License-Identifier: Apache-2.0
// Issue #1211 (epic #753): the applied migration chain must equal the committed schema snapshot, so a
// schema change is always a reviewed diff. Regenerate with `npx vitest run -u test/schema_snapshot.test.ts`.
import { env } from "cloudflare:workers";
import { expect, it } from "vitest";

// SQLite and D1 internals are not ours; everything else is, in a stable order.
const QUERY =
  "SELECT type, name, tbl_name, sql FROM sqlite_master " +
  "WHERE name NOT LIKE 'sqlite\\_%' ESCAPE '\\' AND name NOT LIKE '\\_cf\\_%' ESCAPE '\\' " +
  "AND name <> 'd1_migrations' ORDER BY type, name";

it("the applied schema equals the committed snapshot", async () => {
  const { results } = await env.DB.prepare(QUERY).all<{
    type: string;
    name: string;
    tbl_name: string;
    sql: string | null;
  }>();
  expect(results.length).toBeGreaterThan(20); // something was collected
  const dump =
    results
      .map((r) => `-- ${r.type} ${r.name} (on ${r.tbl_name})\n${(r.sql ?? "").trim()};`)
      .join("\n\n") + "\n";
  await expect(dump).toMatchFileSnapshot("./fixtures/schema-snapshot.sql");
});
