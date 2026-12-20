// SPDX-License-Identifier: Apache-2.0
import { env } from "cloudflare:workers";
import { beforeAll, beforeEach, expect, expectTypeOf, it, vi } from "vitest";
import spec from "../../tests/fixtures/snapshots_ingest.json";
import { meteredDb, QueryMeter } from "../src/d1budget";
import worker from "../src/index";
import { ACCESS_JWT_HEADER } from "../src/snapshotaccess";
import { MAX_SCAN_ROWS, publicRenderEnv, purgeSnapshots, renderPublicSnapshots, runSnapshotsCron, SNAPSHOTS_KEY } from "../src/snapshotcron";
import { destinations, observationInsert, WallError } from "../src/snapshotdest";
import { handleIngest, type SnapshotsEnv } from "../src/snapshots";
import * as wire from "../src/snapshotspec";

const now = Date.parse(spec.now);
const day = 86_400_000;
const noPurge = { runs: 0, observations: 0, manifests: 0, failed: 0, orphans: 0, hasMore: false };
const base = spec.base;
const owner = { ...base, access: "owner_authorized", expires_on: "2026-11-21", metric: "owner-only", value: 987654321 };
const encoder = new TextEncoder();
const access = {
  ACCESS_ISSUER: "https://access.example.test", ACCESS_AUD: "snapshots", ACCESS_CLIENT_ID: "collector",
  ACCESS_JWKS: "", SNAPSHOTS_INGEST_ENABLED: "1", SNAPSHOTS_OWNER_PLATFORMS: "bluesky,youtube,twitch",
};
const bindings = () => ({
  ...access, SNAPSHOTS_OWNER_DB: env.SNAPSHOTS_OWNER_DB, SNAPSHOTS_PUBLIC_DB: env.SNAPSHOTS_PUBLIC_DB,
  IMPORTS_R2: env.IMPORTS_R2, PUB: env.PUB, KIT: env.KIT,
});
const encode = (bytes: Uint8Array) =>
  btoa(String.fromCharCode(...bytes)).replace(/=/g, "").replace(/\+/g, "-").replace(/\//g, "_");
const part = (value: unknown) => encode(encoder.encode(JSON.stringify(value)));
let key: CryptoKey;
let jwt: string;
async function sign(overrides: Record<string, unknown> = {}) {
  const claims = {
    iss: access.ACCESS_ISSUER, aud: [access.ACCESS_AUD], common_name: access.ACCESS_CLIENT_ID,
    exp: now / 1000 + 60, nbf: now / 1000, ...overrides,
  };
  const message = part({ alg: "RS256", kid: "test" }) + "." + part(claims);
  const signature = await crypto.subtle.sign("RSASSA-PKCS1-v1_5", key, encoder.encode(message));
  return message + "." + encode(new Uint8Array(signature));
}

beforeAll(async () => {
  const pair = await crypto.subtle.generateKey({
    name: "RSASSA-PKCS1-v1_5", modulusLength: 2048, publicExponent: new Uint8Array([1, 0, 1]), hash: "SHA-256",
  }, true, ["sign", "verify"]) as CryptoKeyPair;
  key = pair.privateKey;
  access.ACCESS_JWKS = JSON.stringify({ keys: [{ ...await crypto.subtle.exportKey("jwk", pair.publicKey), kid: "test" }] });
  jwt = await sign();
});

beforeEach(async () => {
  for (const db of [env.SNAPSHOTS_PUBLIC_DB, env.SNAPSHOTS_OWNER_DB]) {
    await db.batch(["runs", "observations", "series_kind", "import_files", "import_scan"]
      .map(table => db.prepare(`DELETE FROM ${table}`)));
  }
  await env.PUB.delete(SNAPSHOTS_KEY);
  const keys = (await env.IMPORTS_R2.list()).objects.map(object => object.key);
  if (keys.length) await env.IMPORTS_R2.delete(keys);
});

function request(path: string, body: string, token = jwt) {
  return new Request("https://example.test" + path, {
    method: "POST", body, headers: token ? { [ACCESS_JWT_HEADER]: token } : {},
  });
}
function batch(observations: unknown[], config: SnapshotsEnv = bindings(), runs: unknown[] = []) {
  return handleIngest(request("/i/snapshots", JSON.stringify({ observations, runs })), config, "snapshots", now);
}
function upload(params: typeof spec.import_base, body: string, config: SnapshotsEnv = bindings()) {
  const query = new URLSearchParams({ ...params, rows: String(params.rows) });
  return handleIngest(request("/i/imports?" + query, body), config, "imports", now);
}
const values = (db: D1Database) => db.prepare("SELECT value FROM observations ORDER BY value").raw();

it("routes both disabled endpoints before reading credentials, storage or the body", async () => {
  for (const flag of [undefined, "0", "true", ""]) {
    for (const path of ["/i/snapshots", "/i/imports"]) {
      const read = vi.fn();
      const config = new Proxy({ SNAPSHOTS_INGEST_ENABLED: flag }, {
        get(target, name) {
          if (name !== "SNAPSHOTS_INGEST_ENABLED") read(name);
          return Reflect.get(target, name);
        },
      });
      const req = request(path, "unused", "");
      const response = await worker.fetch(req, config as Parameters<typeof worker.fetch>[1]);
      expect(response.status).toBe(204);
      expect(req.bodyUsed).toBe(false);
      expect(read).not.toHaveBeenCalled();
    }
  }
});

it("requires a signed, current assertion for this service and application on both routes", async () => {
  const invalid = ["", "invalid", jwt.slice(0, -4) + (jwt.endsWith("AAAA") ? "BBBB" : "AAAA")];
  for (const claim of [{ common_name: undefined }, { common_name: "other" }, { aud: ["other"] },
    { iss: "other" }, { exp: now / 1000 }, { nbf: now / 1000 + 1 }]) invalid.push(await sign(claim));
  for (const kind of ["snapshots", "imports"] as const) {
    for (const token of invalid) {
      const req = request("/i/" + kind, "unused", token);
      expect((await handleIngest(req, access, kind, now)).status).toBe(403);
      expect(req.bodyUsed).toBe(false);
    }
    for (const name of ["ACCESS_JWKS", "ACCESS_AUD", "ACCESS_CLIENT_ID", "ACCESS_ISSUER"]) {
      const req = request("/i/" + kind, "unused");
      expect((await handleIngest(req, { ...access, [name]: undefined }, kind, now)).status).toBe(503);
      expect(req.bodyUsed).toBe(false);
    }
  }
});

it("checks every needed binding and platform before any write", async () => {
  const config = bindings();
  for (const overrides of [
    { SNAPSHOTS_PUBLIC_DB: undefined }, { SNAPSHOTS_OWNER_DB: undefined },
    { SNAPSHOTS_PUBLIC_DB: env.SNAPSHOTS_OWNER_DB },
    { SNAPSHOTS_PUBLIC_DB: env.SNAPSHOTS_OWNER_DB, SNAPSHOTS_OWNER_DB: env.SNAPSHOTS_PUBLIC_DB },
  ]) expect((await batch([base, owner], { ...config, ...overrides })).status).toBe(503);
  for (const overrides of [{ IMPORTS_R2: undefined }, { SNAPSHOTS_PUBLIC_DB: undefined }]) {
    expect((await upload(spec.import_base, "test", { ...config, ...overrides })).status).toBe(503);
  }
  const local = { ...config, SNAPSHOTS_OWNER_PLATFORMS: undefined };
  expect((await batch([base, owner], local)).status).toBe(403);
  expect((await upload({ ...spec.import_base, access: owner.access }, "test", local)).status).toBe(403);
  expect(await values(env.SNAPSHOTS_PUBLIC_DB)).toEqual([]);
  expect(await values(env.SNAPSHOTS_OWNER_DB)).toEqual([]);
});

it("shares the Python limits, grammar and fields", () => {
  expect(spec.fields).toEqual(wire.FIELDS);
  expect(spec.settle_days).toBe(wire.SETTLE_DAYS);
  expect(spec.enums).toEqual({ kind: wire.KINDS, access: wire.ACCESSES, source: wire.SOURCES, coverage: wire.COVERAGES });
  expect(spec.patterns).toEqual({ slug: wire.SLUG, zone: wire.ZONE, date: wire.DATE, timestamp: wire.TIMESTAMP, sha256: wire.SHA256 });
  expect(spec.limits).toEqual({
    max_rows: wire.MAX_ROWS, max_body_bytes: wire.MAX_BODY_BYTES, max_import_bytes: wire.MAX_IMPORT_BYTES,
    max_note_chars: wire.MAX_NOTE_CHARS, max_run_reason_chars: wire.MAX_RUN_REASON_CHARS,
    youtube_max_retention_days: wire.YOUTUBE_MAX_RETENTION_DAYS, import_max_retention_days: wire.IMPORT_MAX_RETENTION_DAYS,
    min_year: wire.MIN_YEAR,
  });
});

function apply(original: object, vector: { set: object; drop?: string[] }) {
  const row: Record<string, unknown> = { ...original, ...vector.set };
  for (const name of vector.drop ?? []) delete row[name];
  return row;
}

it.each(spec.vectors)("observation: $name", async vector => {
  const row = apply(base, vector);
  // JSON.stringify would silently turn Infinity into null. Send the overflow literal intact.
  const raw = JSON.stringify({ observations: [row] });
  const body = vector.name === "non-finite value" ? raw.replace('"value":null', '"value":1e999') : raw;
  if (vector.name === "non-finite value") expect(JSON.parse(body).observations[0].value).toBe(Infinity);
  const response = await handleIngest(request("/i/snapshots", body), bindings(), "snapshots", now);
  const expected = vector.expect;
  expect(response.status).toBe(expected.error ? 400 : 200);
  if (expected.error) expect(await response.json()).toEqual({ error: expected.error, index: 0 });
  else expect(await response.json()).toEqual({
    inserted: expected.ok ? 1 : 0, unchanged: 0, runs: 0,
    refused: expected.refused ? [{ index: 0, reason: expected.refused }] : [],
  });
  expect(await values(env.SNAPSHOTS_PUBLIC_DB)).toEqual(expected.ok === "public" ? [[row.value]] : []);
  expect(await values(env.SNAPSHOTS_OWNER_DB)).toEqual(expected.ok === "owner_authorized" ? [[row.value]] : []);
});

it.each(spec.run_vectors)("run: $name", async vector => {
  const run = apply(spec.run_base, vector);
  const checked = wire.checkRun(run, now);
  if (checked.ok) expect(vector.expect.ok).toBe(true);
  else expect(checked.error).toBe(vector.expect.error);
  const response = await batch([], bindings(), [run]);
  expect(response.status).toBe(vector.expect.error ? 400 : 200);
  if (vector.expect.error) expect(await response.json()).toEqual({ error: vector.expect.error, index: 0 });
  expect(await env.SNAPSHOTS_PUBLIC_DB.prepare("SELECT count(*) AS n FROM runs").first("n")).toBe(vector.expect.ok ? 1 : 0);
});

it("checks run approvals and bindings before writing either destination", async () => {
  const pub = spec.run_base;
  const priv = { ...pub, access: "owner_authorized", account: "private", reason: "owner" };
  const runs = [pub, priv];
  const accounts = (db: D1Database) => db.prepare("SELECT account, reason FROM runs").raw();
  expect((await batch([], { ...bindings(), SNAPSHOTS_OWNER_PLATFORMS: "" }, runs)).status).toBe(403);
  expect((await batch([], { ...bindings(), SNAPSHOTS_OWNER_DB: undefined }, runs)).status).toBe(503);
  expect(await accounts(env.SNAPSHOTS_PUBLIC_DB)).toEqual([]);
  expect(await accounts(env.SNAPSHOTS_OWNER_DB)).toEqual([]);
  expect(await (await batch([], bindings(), runs)).json()).toMatchObject({ runs: 2 });
  expect(await accounts(env.SNAPSHOTS_PUBLIC_DB)).toEqual([[pub.account, null]]);
  expect(await accounts(env.SNAPSHOTS_OWNER_DB)).toEqual([[priv.account, priv.reason]]);
});

it("purges YouTube runs 29 days after receipt regardless of collector clock skew", async () => {
  const ts = wire.fmtStamp(now + 300_000);
  const runs = wire.ACCESSES.flatMap(access => [
    { ...spec.run_base, access },
    { ...spec.run_base, access, platform: "youtube", ts },
  ]);
  expect((await batch([], bindings(), runs)).status).toBe(200);
  for (const db of [env.SNAPSHOTS_PUBLIC_DB, env.SNAPSHOTS_OWNER_DB]) {
    expect(await db.prepare("SELECT ts, fetched_at FROM runs WHERE platform = 'youtube'").raw()).toEqual([[ts, spec.now]]);
  }
  expect(await purgeSnapshots(bindings(), now + 29 * day - 1)).toEqual(noPurge);
  expect(await purgeSnapshots(bindings(), now + 29 * day)).toEqual({ ...noPurge, runs: 2 });
  for (const db of [env.SNAPSHOTS_PUBLIC_DB, env.SNAPSHOTS_OWNER_DB]) {
    expect(await db.prepare("SELECT platform FROM runs").raw()).toEqual([["bluesky"]]);
  }
});

it.each(spec.import_vectors)("import: $name", async vector => {
  const params = { ...spec.import_base, ...vector.set };
  const result = wire.checkImport(params.platform, params.access, params.sha256, params.rows, params.expires_on, now);
  if (result.ok) expect(result.value.access).toBe(vector.expect.ok);
  else expect(result.error).toBe(vector.expect.error);
  const response = await upload(params, "different bytes");
  expect(response.status).toBe(400);
  expect(await response.json()).toEqual({ error: vector.expect.error ?? "hash_mismatch" });
  expect((await env.IMPORTS_R2.list()).objects).toEqual([]);
});

it("refuses a change of kind within a batch and against an existing series", async () => {
  const clash = { ...base, kind: "aggregate", day: "2026-10-22" };
  for (const rows of [[base, clash], [clash]]) {
    const response = await batch(rows);
    expect(response.status).toBe(409);
    expect(await response.json()).toEqual({ error: "kind_mismatch" });
    if (rows.length === 2) {
      expect(await values(env.SNAPSHOTS_PUBLIC_DB)).toEqual([]);
      expect((await batch([base])).status).toBe(200);
    }
  }
  expect(await values(env.SNAPSHOTS_PUBLIC_DB)).toEqual([[base.value]]);
});

it("counts only observations when one series has multiple revisions and a run", async () => {
  expect((await batch([base])).status).toBe(200);
  const revision = { ...base, observed_at: wire.fmtStamp(now - 1) };
  const response = await batch([base, revision], bindings(), [spec.run_base]);
  expect(await response.json()).toEqual({ inserted: 1, unchanged: 1, refused: [], runs: 1 });
});

it("rolls back a batch when a concurrent series kind claim conflicts after preflight", async () => {
  const db = env.SNAPSHOTS_PUBLIC_DB;
  await db.prepare("INSERT INTO series_kind (platform, account, metric, kind) VALUES (?, ?, ?, ?)")
    .bind(base.platform, base.account, base.metric, "aggregate").run();
  const response = await batch([{ ...base, metric: "other" }, base]);
  expect(response.status).toBe(409);
  expect(await response.json()).toEqual({ error: "kind_mismatch" });
  expect(await values(db)).toEqual([]);
  expect(await db.prepare("SELECT metric, kind FROM series_kind").raw()).toEqual([[base.metric, "aggregate"]]);
});

it("checks both destinations and renders only the public series, once", async () => {
  const config = bindings();
  const dests = destinations(config, new Set(wire.ACCESSES))!;
  for (const item of [base, owner]) {
    const row = wire.checkRow(item, now);
    if (!row.ok) throw Error(row.error);
    for (const dest of dests.values()) {
      const build = () => observationInsert(dest, row.value, spec.now);
      if (dest.access === item.access) expect(build).not.toThrow();
      else expect(build).toThrow(WallError);
    }
  }
  expect(await (await batch([base, owner])).json()).toMatchObject({ inserted: 2 });
  expect(await (await batch([base, owner])).json()).toMatchObject({ unchanged: 2 });
  expect(await values(env.SNAPSHOTS_OWNER_DB)).toEqual([[owner.value]]);
  expectTypeOf<keyof Parameters<typeof renderPublicSnapshots>[0]>().toEqualTypeOf<"SNAPSHOTS_PUBLIC_DB" | "PUB">();
  const pub = publicRenderEnv(config)!;
  expect(Object.keys(pub).sort()).toEqual(["PUB", "SNAPSHOTS_PUBLIC_DB"]);
  expect(await renderPublicSnapshots({ ...pub, SNAPSHOTS_PUBLIC_DB: env.SNAPSHOTS_OWNER_DB }, now)).toBe(0);
  expect(await env.PUB.get(SNAPSHOTS_KEY)).toBeNull();
  await runSnapshotsCron(config, now);
  const text = await env.PUB.get("v1/snapshots/public.json");
  expect(text).toContain(base.metric);
  expect(text).not.toContain(owner.metric);
  expect(text).not.toContain(String(owner.value));
  expect(await renderPublicSnapshots(pub, now)).toBe(0);
});

it("stores one large private object and manifest per access and purges at day 29 even with ingest off", async () => {
  const data = "youtube,2026-10-23,10\n".repeat(50000);
  const { sha256 } = await importParams(data);
  const platform = "youtube";
  const expires_on = owner.expires_on;
  for (const level of wire.ACCESSES) {
    const params = { platform, access: level, sha256, expires_on, rows: 50000 };
    const db = level === "public" ? env.SNAPSHOTS_PUBLIC_DB : env.SNAPSHOTS_OWNER_DB;
    const key = `imports/${level === "public" ? "public" : "owner"}/youtube/${sha256}`;
    expect(await (await upload(params, data)).json()).toEqual({ status: "stored" });
    const object = await env.IMPORTS_R2.get(key);
    expect(await object?.text()).toBe(data);
    expect(object?.customMetadata).toEqual({ platform, expires_on });
    expect(await (await upload({ ...params, rows: 1 }, data)).json()).toEqual({ status: "duplicate" });
    expect((await env.IMPORTS_R2.head(key))?.version).toBe(object?.version);
    expect((await db.prepare("SELECT * FROM import_files").all()).results).toEqual([{
      platform, sha256, bytes: data.length, rows_imported: 50000, expires_on, imported_at: spec.now,
    }]);
  }
  expect((await batch([{ ...base, platform }, { ...owner, platform }, base])).status).toBe(200);
  const config = bindings();
  const put = vi.fn();
  await renderPublicSnapshots({ SNAPSHOTS_PUBLIC_DB: env.SNAPSHOTS_PUBLIC_DB,
    PUB: { getWithMetadata: async () => ({ value: null }), put } as unknown as KVNamespace }, now);
  expect(put).toHaveBeenCalledWith(SNAPSHOTS_KEY, expect.any(String), expect.objectContaining({ expirationTtl: 29 * 86400 }));
  expect(await purgeSnapshots(config, now + 29 * day - 1)).toEqual(noPurge);
  await runSnapshotsCron({ ...config, SNAPSHOTS_INGEST_ENABLED: "0" }, now + 29 * day);
  expect(await values(env.SNAPSHOTS_PUBLIC_DB)).toEqual([[base.value]]);
  expect(await values(env.SNAPSHOTS_OWNER_DB)).toEqual([]);
  for (const db of [env.SNAPSHOTS_PUBLIC_DB, env.SNAPSHOTS_OWNER_DB]) {
    expect(await db.prepare("SELECT * FROM import_files").raw()).toEqual([]);
  }
  expect((await env.IMPORTS_R2.list()).objects).toEqual([]);
  expect(await env.PUB.get(SNAPSHOTS_KEY)).toBeNull();
});

it("keeps owner data through its expiry date and retries a failed R2 delete from the manifest", async () => {
  const expires_on = base.day;
  const data = "temporary export";
  const { sha256 } = await importParams(data);
  const params = { ...spec.import_base, expires_on, sha256, access: owner.access };
  expect((await upload(params, data)).status).toBe(200);
  expect((await batch([base, { ...owner, expires_on }])).status).toBe(200);
  expect(await purgeSnapshots(bindings(), now)).toEqual(noPurge);
  const broken = purgeBucket(async () => { throw Error("unavailable"); });
  expect(await purgeSnapshots({ ...bindings(), IMPORTS_R2: broken }, now + day))
    .toEqual({ ...noPurge, observations: 1, failed: 1 });
  expect(await values(env.SNAPSHOTS_OWNER_DB)).toEqual([]);
  expect(await values(env.SNAPSHOTS_PUBLIC_DB)).toEqual([[base.value]]);
  const manifests = env.SNAPSHOTS_OWNER_DB.prepare("SELECT sha256 FROM import_files");
  expect(await manifests.raw()).toEqual([[sha256]]);
  expect(await purgeSnapshots(bindings(), now + day)).toEqual({ ...noPurge, manifests: 1 });
  expect(await manifests.raw()).toEqual([]);
  expect((await env.IMPORTS_R2.list()).objects).toEqual([]);
});

function purgeBucket(remove: (keys: string | string[]) => Promise<void>) {
  return {
    list: (options?: R2ListOptions) => env.IMPORTS_R2.list(options),
    delete: remove,
  } as R2Bucket;
}

async function importParams(data: string) {
  const hash = await crypto.subtle.digest("SHA-256", encoder.encode(data));
  const sha256 = Array.from(new Uint8Array(hash), n => n.toString(16).padStart(2, "0")).join("");
  return { ...spec.import_base, sha256 };
}

it.each([5, 12])("shares %i remaining queries across both databases and the render", async left => {
  const meter = new QueryMeter(left + 1);
  meter.take(); // Earlier scheduled work.
  const observed = new QueryMeter(100);
  const config = {
    ...bindings(),
    IMPORTS_R2: left === 12 ? env.IMPORTS_R2 : undefined,
    SNAPSHOTS_PUBLIC_DB: meteredDb(env.SNAPSHOTS_PUBLIC_DB, observed),
    SNAPSHOTS_OWNER_DB: meteredDb(env.SNAPSHOTS_OWNER_DB, observed),
  };
  await runSnapshotsCron(config, now, meter);
  // Each DB uses role and batch, plus two scans and a cursor read with R2. Render needs two more.
  expect(observed.used).toBe(left === 12 ? 12 : 4);
  expect(meter.used).toBe(observed.used + 1);
  expect(await env.PUB.get(SNAPSHOTS_KEY) !== null).toBe(left === 12);
});

it("leaves the next manifest batch intact when it cannot afford the delete", async () => {
  const db = env.SNAPSHOTS_PUBLIC_DB;
  await db.prepare(
    "WITH RECURSIVE n(i) AS (VALUES (1) UNION ALL SELECT i + 1 FROM n WHERE i < 51) " +
    "INSERT INTO import_files (platform, sha256, bytes, rows_imported, imported_at, expires_on) " +
    "SELECT 'bluesky', printf('%064x', i), 1, 1, ?1, ?2 FROM n",
  ).bind(spec.now, base.day).run();
  const remove = vi.fn(async () => {});
  const config = { SNAPSHOTS_PUBLIC_DB: db, IMPORTS_R2: purgeBucket(remove) };
  const meter = new QueryMeter(6);
  expect(await purgeSnapshots(config, now + day, meter))
    .toEqual({ ...noPurge, manifests: 50, hasMore: true });
  expect(meter.remaining()).toBe(1);
  expect(remove).toHaveBeenCalledTimes(1);
  expect(await db.prepare("SELECT count(*) FROM import_files").raw()).toEqual([[1]]);
  expect(await purgeSnapshots(config, now + day)).toEqual({ ...noPurge, manifests: 1 });
});

it("reserves a cursor write and resumes reconciliation on the next invocation", async () => {
  const db = env.SNAPSHOTS_PUBLIC_DB;
  const obj = { key: "imports/public/bluesky/" + "a".repeat(64), uploaded: new Date(now) };
  const list = vi.fn(async ({ cursor }: R2ListOptions) => cursor
    ? { objects: [], truncated: false }
    : { objects: [obj], truncated: true, cursor: "next" });
  const config = { SNAPSHOTS_PUBLIC_DB: db, IMPORTS_R2: { list } as unknown as R2Bucket };
  const meter = new QueryMeter(7);
  expect(await purgeSnapshots(config, now, meter)).toEqual({ ...noPurge, hasMore: true });
  expect(meter.remaining()).toBe(0);
  expect(list).toHaveBeenCalledTimes(1);
  const saved = db.prepare("SELECT cursor FROM import_scan");
  expect(await saved.raw()).toEqual([["next"]]);
  expect(await purgeSnapshots(config, now)).toEqual(noPurge);
  expect(list).toHaveBeenLastCalledWith(expect.objectContaining({ cursor: "next" }));
  expect(await saved.raw()).toEqual([]);
});

it("drains a second batch of due manifests after prioritizing YouTube over earlier expiries", async () => {
  const db = env.SNAPSHOTS_PUBLIC_DB;
  await db.prepare(
    "WITH RECURSIVE n(i) AS (VALUES (1) UNION ALL SELECT i + 1 FROM n WHERE i < 50) " +
    "INSERT INTO import_files (platform, sha256, bytes, rows_imported, imported_at, expires_on) " +
    "SELECT 'bluesky', printf('%064x', i), 1, 1, ?1, ?2 FROM n",
  ).bind(spec.now, base.day).run();
  const params = { ...await importParams("video"), platform: "youtube", expires_on: owner.expires_on };
  expect((await upload(params, "video")).status).toBe(200);
  const deleted: string[] = [];
  const bucket = purgeBucket(async keys => {
    deleted.push(...[keys].flat());
    await env.IMPORTS_R2.delete(keys);
  });
  expect(await purgeSnapshots({ ...bindings(), IMPORTS_R2: bucket }, now + 29 * day))
    .toEqual({ ...noPurge, manifests: 51 });
  expect(deleted[0]).toBe(`imports/public/youtube/${params.sha256}`);
  expect(new Set(deleted).size).toBe(51);
  expect(await db.prepare("SELECT * FROM import_files").raw()).toEqual([]);
});

it.each(["D1", "R2"])("continues owner retention after a public %s failure", async failure => {
  const params = { ...await importParams("export"), expires_on: base.day };
  expect((await upload(params, "export")).status).toBe(200);
  expect((await upload({ ...params, access: owner.access }, "export")).status).toBe(200);
  expect((await batch([{ ...owner, expires_on: base.day }])).status).toBe(200);
  const config = bindings();
  if (failure === "D1") {
    config.SNAPSHOTS_PUBLIC_DB = {
      prepare: (sql: string) => env.SNAPSHOTS_PUBLIC_DB.prepare(sql),
      batch: async () => { throw Error("unavailable"); },
    } as unknown as D1Database;
  } else {
    config.IMPORTS_R2 = purgeBucket(async keys => {
      if ([keys].flat().some(k => k.startsWith("imports/public/"))) throw Error("unavailable");
      await env.IMPORTS_R2.delete(keys);
    });
  }
  const counts = await purgeSnapshots(config, now + day);
  expect(counts.failed).toBeGreaterThan(0);
  expect(await values(env.SNAPSHOTS_OWNER_DB)).toEqual([]);
  expect(await env.SNAPSHOTS_OWNER_DB.prepare("SELECT * FROM import_files").raw()).toEqual([]);
  expect(await env.IMPORTS_R2.head(`imports/owner/bluesky/${params.sha256}`)).toBeNull();
});

it("deduplicates within a platform and purges only the expired platform for identical bytes", async () => {
  const params = await importParams("shared");
  const youtube = { ...params, platform: "youtube", expires_on: base.day };
  for (const item of [params, youtube]) {
    expect(await (await upload(item, "shared")).json()).toEqual({ status: "stored" });
    const retry = await upload(item, "shared");
    if (item === youtube) {
      expect(retry.status).toBe(409);
      expect(await retry.json()).toEqual({ error: "expiring" });
    } else expect(await retry.json()).toEqual({ status: "duplicate" });
  }
  expect(await purgeSnapshots(bindings(), now + day)).toEqual({ ...noPurge, manifests: 1 });
  expect(await env.SNAPSHOTS_PUBLIC_DB.prepare("SELECT platform FROM import_files").raw()).toEqual([["bluesky"]]);
  expect(await env.IMPORTS_R2.head(`imports/public/youtube/${params.sha256}`)).toBeNull();
  expect(await (await env.IMPORTS_R2.get(`imports/public/bluesky/${params.sha256}`))?.text()).toBe("shared");
});

it.each([
  { platform: "bluesky", expiry: -1, age: day, status: 409 },
  { platform: "bluesky", expiry: 0, age: day, status: 409 },
  { platform: "bluesky", expiry: 1, age: 29 * day, status: 200 },
  { platform: "youtube", expiry: 1, age: 29 * day - 3_600_000, status: 409 },
  { platform: "youtube", expiry: 1, age: 29 * day - 3_600_001, status: 200 },
])("checks stored deadlines for $platform retries at age $age and expiry offset $expiry", async ({ platform, expiry, age, status }) => {
  const params = { ...await importParams("retry"), platform, expires_on: owner.expires_on };
  const db = env.SNAPSHOTS_PUBLIC_DB;
  const key = `imports/public/${platform}/${params.sha256}`;
  expect((await upload(params, "retry")).status).toBe(200);
  const version = (await env.IMPORTS_R2.head(key))!.version;
  const deadlines = [wire.addDays(base.day, expiry), wire.fmtStamp(now - age)];
  await db.prepare("UPDATE import_files SET expires_on = ?, imported_at = ?").bind(...deadlines).run();
  const retry = await upload(params, "retry");
  expect(retry.status).toBe(status);
  expect(await retry.json()).toEqual(status === 409 ? { error: "expiring" } : { status: "duplicate" });
  expect(await db.prepare("SELECT expires_on, imported_at FROM import_files").raw()).toEqual([deadlines]);
  expect((await env.IMPORTS_R2.head(key))?.version).toBe(version);
});

it("keeps a manifested object when a losing upload leaves stale R2 metadata", async () => {
  const params = await importParams("winner");
  const key = `imports/public/bluesky/${params.sha256}`;
  expect((await upload(params, "winner")).status).toBe(200);
  await env.IMPORTS_R2.put(key, "winner", { customMetadata: { expires_on: wire.addDays(base.day, -1) } });
  expect(await purgeSnapshots(bindings(), now + day)).toEqual(noPurge);
  expect(await (await env.IMPORTS_R2.get(key))?.text()).toBe("winner");
});

it("preserves a concurrent winner and reconciles only the failed upload after grace", async () => {
  const params = await importParams("retained");
  const db = env.SNAPSHOTS_PUBLIC_DB;
  const bucket = env.IMPORTS_R2;
  const orphan = `imports/public/other/${params.sha256}`;
  const winner = `imports/public/bluesky/${params.sha256}`;
  // Let the winner finish after the loser's lookup, before its manifest insert.
  const racing = {
    put: async () => {
      expect((await upload(params, "retained")).status).toBe(200);
      return bucket.put(winner, "retained");
    },
    delete: (key: string) => bucket.delete(key),
  } as unknown as R2Bucket;
  await db.prepare("CREATE TRIGGER fail_insert BEFORE INSERT ON import_files WHEN NEW.rows_imported = 0 " +
    "BEGIN SELECT RAISE(ABORT, 'unavailable'); END").run();
  try {
    const losing = { ...params, rows: 0 };
    expect((await upload(losing, "retained", { ...bindings(), IMPORTS_R2: racing })).status).toBe(500);
    expect((await upload({ ...losing, platform: "other" }, "retained")).status).toBe(500);
    expect(await db.prepare("SELECT platform FROM import_files").raw()).toEqual([["bluesky"]]);
    expect(await (await bucket.get(winner))?.text()).toBe("retained");
  } finally {
    await db.prepare("DROP TRIGGER fail_insert").run();
  }
  const aged = {
    list: async (options?: R2ListOptions) => {
      const page = await bucket.list(options);
      return { ...page, objects: page.objects.map(o => ({ key: o.key, customMetadata: o.customMetadata, uploaded: new Date(now) })) };
    },
    delete: (keys: string | string[]) => bucket.delete(keys),
  } as unknown as R2Bucket;
  const config = { ...bindings(), IMPORTS_R2: aged };
  expect(await purgeSnapshots(config, now + 599_000)).toEqual(noPurge);
  expect(await bucket.head(orphan)).not.toBeNull();
  expect(await purgeSnapshots(config, now + 601_000)).toEqual({ ...noPurge, orphans: 1 });
  expect(await bucket.head(orphan)).toBeNull();
  expect(await bucket.head(`imports/public/bluesky/${params.sha256}`)).not.toBeNull();
});

it("resumes a bounded reconciliation and applies metadata, key and YouTube deadlines", async () => {
  const prefix = "imports/public/";
  const hash = "a".repeat(64);
  const uploaded = new Date(now);
  const objects = [
    { key: prefix + "invalid", uploaded },
    { key: prefix + "bluesky/" + hash, uploaded, customMetadata: { expires_on: wire.addDays(base.day, -1) } },
    { key: prefix + "youtube/" + hash, uploaded: new Date(now - 29 * day) },
    { key: prefix + "other/" + hash, uploaded, customMetadata: { expires_on: base.day } },
  ];
  const remove = vi.fn();
  const list = vi.fn(async ({ cursor }: R2ListOptions) => {
    const page = Number(cursor ?? 0);
    return page < 20
      ? { objects: [], truncated: true, cursor: String(page + 1) }
      : { objects, truncated: false };
  });
  const config = {
    SNAPSHOTS_PUBLIC_DB: env.SNAPSHOTS_PUBLIC_DB,
    IMPORTS_R2: { list, delete: remove } as unknown as R2Bucket,
  };
  expect(await purgeSnapshots(config, now)).toEqual(noPurge);
  expect(list).toHaveBeenCalledTimes(20);
  expect(await purgeSnapshots(config, now)).toEqual({ ...noPurge, orphans: 3 });
  expect(list).toHaveBeenLastCalledWith({ prefix, cursor: "20", limit: 50, include: ["customMetadata"] });
  expect(remove).toHaveBeenCalledWith(objects.slice(0, 3).map(o => o.key));
  expect(await env.SNAPSHOTS_PUBLIC_DB.prepare("SELECT * FROM import_scan").raw()).toEqual([]);
});

it("selects source precedence then latest observation and orders series by account", async () => {
  const imported = { ...base, source: "imported", observed_at: wire.fmtStamp(now - day), value: 2 };
  const typed = { ...base, source: "typed", observed_at: wire.fmtStamp(now - 2 * day), value: 3 };
  expect((await batch([
    base, imported, typed, { ...typed, observed_at: wire.fmtStamp(now - 3 * day), value: 4 },
    { ...base, account: "a" }, { ...imported, account: "a" },
  ])).status).toBe(200);
  await renderPublicSnapshots(publicRenderEnv(bindings())!, now);
  expect(await env.PUB.get(SNAPSHOTS_KEY, "json")).toMatchObject({
    truncated: false,
    series: [
      { account: "a", points: [[base.day, 2, "imported", base.coverage]] },
      { account: base.account, points: [[base.day, 3, "typed", base.coverage]] },
    ],
  });
});

it("excludes the scan sentinel even when 20000 revisions collapse into one point", async () => {
  expect(MAX_SCAN_ROWS).toBe(20_000);
  await env.SNAPSHOTS_PUBLIC_DB.prepare(
    "INSERT INTO series_kind (platform, account, metric, kind) VALUES ('bluesky', 'a', 'followers', 'snapshot')",
  ).run();
  await env.SNAPSHOTS_PUBLIC_DB.prepare(
    "WITH RECURSIVE n(i) AS (VALUES (0) UNION ALL SELECT i + 1 FROM n WHERE i < ?3) " +
    "INSERT INTO observations (platform, account, metric, kind, day, day_zone, observed_at, value, source, coverage, fetched_at) " +
    "SELECT 'bluesky', 'a', 'followers', 'snapshot', ?1, 'UTC', substr(?2,1,20) || printf('%06dZ',i), i, " +
    "CASE WHEN i = 0 THEN 'typed' ELSE 'fetched' END, 'complete', ?2 FROM n",
  ).bind(base.day, spec.now, MAX_SCAN_ROWS).run();
  const pub = publicRenderEnv(bindings())!;
  expect(await renderPublicSnapshots(pub, now)).toBe(1);
  expect(await env.PUB.get(SNAPSHOTS_KEY, "json")).toMatchObject({
    truncated: true, series: [{ points: [[base.day, MAX_SCAN_ROWS, "fetched", "complete"]] }],
  });
  expect(await renderPublicSnapshots(pub, now)).toBe(0);
});

it("replaces stale KV with an explicitly truncated projection above 5000 points", async () => {
  await env.PUB.put(SNAPSHOTS_KEY, "stale");
  await env.SNAPSHOTS_PUBLIC_DB.prepare(
    "WITH RECURSIVE n(i) AS (VALUES (1) UNION ALL SELECT i + 1 FROM n WHERE i < 5001) " +
    "INSERT INTO series_kind (platform, account, metric, kind) " +
    "SELECT 'bluesky', 'user' || i, 'followers', 'snapshot' FROM n",
  ).run();
  await env.SNAPSHOTS_PUBLIC_DB.prepare(
    "WITH RECURSIVE n(i) AS (VALUES (1) UNION ALL SELECT i + 1 FROM n WHERE i < 5001) " +
    "INSERT INTO observations (platform, account, metric, kind, day, day_zone, observed_at, value, source, coverage, fetched_at) " +
    "SELECT 'bluesky', 'user' || i, 'followers', 'snapshot', ?1, 'UTC', ?2, i, 'fetched', 'complete', ?2 FROM n",
  ).bind(base.day, spec.now).run();
  expect(await renderPublicSnapshots(publicRenderEnv(bindings())!, now)).toBe(1);
  const result = await env.PUB.get<{ truncated: boolean; series: unknown[] }>(SNAPSHOTS_KEY, "json");
  expect(result?.truncated).toBe(true);
  expect(result?.series).toHaveLength(5000);
  expect(result?.series.at(-1)).toMatchObject({ account: "user998" });
});

it("publishes other series when YouTube has less than the minimum KV TTL left", async () => {
  expect((await batch([base, { ...base, platform: "youtube" }])).status).toBe(200);
  expect(await renderPublicSnapshots(publicRenderEnv(bindings())!, now + 29 * day - 59_000)).toBe(1);
  expect(await env.PUB.get(SNAPSHOTS_KEY, "json")).toMatchObject({ truncated: false, series: [{ platform: base.platform }] });
});

it("rejects a malformed second row atomically and refuses oversized batches", async () => {
  const response = await batch([base, { ...owner, value: -1 }]);
  expect(response.status).toBe(400);
  expect(await response.json()).toEqual({ error: "bad_value", index: 1 });
  expect((await batch(Array(wire.MAX_ROWS + 1).fill(base))).status).toBe(413);
  const large = request("/i/snapshots", " ".repeat(wire.MAX_BODY_BYTES + 1));
  expect((await handleIngest(large, bindings(), "snapshots", now)).status).toBe(413);
  expect(await values(env.SNAPSHOTS_PUBLIC_DB)).toEqual([]);
  expect(await values(env.SNAPSHOTS_OWNER_DB)).toEqual([]);
});
