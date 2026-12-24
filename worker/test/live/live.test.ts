// SPDX-License-Identifier: Apache-2.0
import { afterEach, describe, expect, it, vi } from "vitest";
import worker from "../../src/index";
import {
  DAILY_WRITE_CAP,
  HEARTBEAT_SECONDS,
  LIVE_CODES,
  LIVE_CRON,
  STALE_AFTER_SECONDS,
  handleLive,
  parseTwitchStreams,
  parseOwncastStatus,
  parsePeerTubeLive,
  validPublicHost,
  validPeerTubeChannel,
  isLiveKilled,
  runLivePoller,
  validKickHandle,
  validTwitchHandle,
  type LiveEnv,
  type LiveKV,
} from "../../src/live";

const NOW = Date.UTC(2027, 0, 1, 12, 0, 0);
const NOW_S = Math.floor(NOW / 1000);
const KEY_SENTINEL = "sk_SENTINEL_STREAM_KEY_do_not_leak";
const EXTRA_SENTINEL = "SENTINEL_TITLE_and_viewers";

class FakeKV implements LiveKV {
  store = new Map<string, string>();
  puts: Array<{ key: string; value: string }> = [];
  deletes: string[] = [];
  async get(key: string) {
    return this.store.get(key) ?? null;
  }
  async put(key: string, value: string) {
    this.puts.push({ key, value });
    this.store.set(key, value);
  }
  async delete(key: string) {
    this.deletes.push(key);
    this.store.delete(key);
  }
  statePuts() {
    return this.puts.filter((p) => p.key === "live:state");
  }
}

class FakeCache {
  m = new Map<string, Response>();
  async match(req: Request) {
    return this.m.get(req.url)?.clone();
  }
  async put(req: Request, res: Response) {
    this.m.set(req.url, res);
  }
}

function baseEnv(kv: FakeKV, extra: Partial<LiveEnv> = {}): LiveEnv {
  return {
    LIVE_KV: kv,
    LIVE_TWITCH_HANDLE: "example_channel",
    LIVE_KICK_HANDLE: "example-channel",
    TWITCH_CLIENT_ID: "tid",
    TWITCH_CLIENT_SECRET: "tsecret",
    KICK_CLIENT_ID: "kid",
    KICK_CLIENT_SECRET: "ksecret",
    ...extra,
  };
}

interface Net {
  twitchLive: boolean;
  kickLive: boolean;
  fail?: boolean;
  tokenTtl?: number;
}

function fakeFetch(net: Net) {
  const calls: string[] = [];
  const f = vi.fn(async (url: string) => {
    calls.push(url);
    if (net.fail) return new Response("no", { status: 500 });
    const ttl = net.tokenTtl ?? 3600;
    if (url.startsWith("https://id.twitch.tv/")) {
      return Response.json({ access_token: "ttok", expires_in: ttl });
    }
    if (url.startsWith("https://id.kick.com/")) {
      return Response.json({ access_token: "ktok", expires_in: ttl });
    }
    if (url.startsWith("https://api.twitch.tv/helix/streams")) {
      return Response.json({
        data: net.twitchLive
          ? [{ type: "live", started_at: "2027-01-01T10:00:00Z", title: EXTRA_SENTINEL, viewer_count: 99 }]
          : [],
      });
    }
    if (url.startsWith("https://api.kick.com/public/v1/channels")) {
      return Response.json({
        data: [
          {
            slug: "example-channel",
            stream_title: EXTRA_SENTINEL,
            stream: {
              is_live: net.kickLive,
              key: KEY_SENTINEL,
              url: "rtmp://x/" + KEY_SENTINEL,
              start_time: "2027-01-01T09:00:00Z",
              viewer_count: 42,
            },
          },
        ],
      });
    }
    throw new Error("unexpected url " + url);
  });
  return { f: f as unknown as (u: string, i?: RequestInit) => Promise<Response>, calls, mock: f };
}

const get = (path = "/e/live") => new Request("https://links.example.test" + path);

afterEach(() => vi.restoreAllMocks());

describe("GET /e/live", () => {
  it("serves the exact shape and headers, booleans and timestamps only", async () => {
    const kv = new FakeKV();
    const net = fakeFetch({ twitchLive: true, kickLive: false });
    await runLivePoller(baseEnv(kv), NOW, { fetch: net.f });
    const res = await handleLive(get(), baseEnv(kv), { cache: new FakeCache(), now: () => NOW + 1000 });
    expect(res.status).toBe(200);
    expect(res.headers.get("Content-Type")).toBe("application/json");
    expect(res.headers.get("Cache-Control")).toBe("public, max-age=30");
    expect(res.headers.get("X-Content-Type-Options")).toBe("nosniff");
    expect([...res.headers.keys()].some((k) => k.startsWith("access-control"))).toBe(false);
    const text = await res.text();
    expect(JSON.parse(text)).toEqual({
      v: 1,
      as_of: NOW_S,
      ttl: 30,
      kick: { live: false, since: null, code: "ok" },
      twitch: { live: true, since: Date.UTC(2027, 0, 1, 10) / 1000, code: "ok" },
    });
    expect(Object.keys(JSON.parse(text))).toEqual(["v", "as_of", "ttl", "kick", "twitch"]);
    expect(Object.keys(JSON.parse(text).kick)).toEqual(["live", "since", "code"]);
    expect(Object.keys(JSON.parse(text).twitch)).toEqual(["live", "since", "code"]);
    expect(text).not.toContain(EXTRA_SENTINEL);
  });

  it("returns the same cached body for any query string and does not re-read KV", async () => {
    const kv = new FakeKV();
    await runLivePoller(baseEnv(kv), NOW, { fetch: fakeFetch({ twitchLive: true, kickLive: true }).f });
    const cache = new FakeCache();
    const spy = vi.spyOn(kv, "get");
    const env = baseEnv(kv);
    const a = await (await handleLive(get(), env, { cache, now: () => NOW })).text();
    const reads = spy.mock.calls.length;
    const b = await (await handleLive(get("/e/live?x=1&evil=%3Cscript%3E"), env, { cache, now: () => NOW })).text();
    const c = await (await handleLive(get("/e/live?"), env, { cache, now: () => NOW })).text();
    expect(b).toBe(a);
    expect(c).toBe(a);
    expect(spy.mock.calls.length).toBe(reads);
    expect(cache.m.size).toBe(1);
  });

  it("works through the Worker with the real edge cache and ignores the query", async () => {
    const kv = new FakeKV();
    await runLivePoller(baseEnv(kv), Date.now(), { fetch: fakeFetch({ twitchLive: false, kickLive: true }).f });
    const env = { ...baseEnv(kv) } as never;
    const a = await worker.fetch(get("/e/live?a=1"), env);
    const b = await worker.fetch(get("/e/live?b=2"), env);
    expect(a.status).toBe(200);
    expect(await b.text()).toBe(await a.text());
  });

  it.each(["POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"])("%s is the empty 204", async (method) => {
    const kv = new FakeKV();
    const res = await worker.fetch(new Request("https://links.example.test/e/live", { method }), baseEnv(kv) as never);
    expect(res.status).toBe(204);
    expect(await res.text()).toBe("");
  });

  it("other paths keep the empty 204", async () => {
    const kv = new FakeKV();
    for (const p of ["/e/live/", "/e/livex", "/e/lives", "/", "/e/live/x"]) {
      const res = await worker.fetch(get(p), baseEnv(kv) as never);
      expect(res.status, p).toBe(204);
      expect(await res.text()).toBe("");
    }
  });

  it("serves unknown when no KV is bound or KV throws or holds junk", async () => {
    const unknown = { v: 1, as_of: null, ttl: 30, kick: { live: null, since: null, code: null }, twitch: { live: null, since: null, code: null } };
    const noKv = await handleLive(get(), {}, { cache: new FakeCache() });
    expect(await noKv.json()).toEqual(unknown);
    const kv = new FakeKV();
    kv.store.set("live:state", "{not json");
    expect(await (await handleLive(get(), baseEnv(kv), { cache: new FakeCache() })).json()).toEqual(unknown);
    const bad = { get: async () => { throw new Error("x"); }, put: async () => {}, delete: async () => {} };
    expect(await (await handleLive(get(), { LIVE_KV: bad }, { cache: new FakeCache() })).json()).toEqual(unknown);
  });

  it("serves stale data as unknown, fresh data as stored", async () => {
    const kv = new FakeKV();
    await runLivePoller(baseEnv(kv), NOW, { fetch: fakeFetch({ twitchLive: true, kickLive: true }).f });
    const fresh = await handleLive(get(), baseEnv(kv), { cache: new FakeCache(), now: () => NOW + STALE_AFTER_SECONDS * 1000 });
    expect(((await fresh.json()) as { twitch: { live: boolean } }).twitch.live).toBe(true);
    const stale = await handleLive(get(), baseEnv(kv), { cache: new FakeCache(), now: () => NOW + (STALE_AFTER_SECONDS + 1) * 1000 });
    expect(await stale.json()).toEqual({
      v: 1, as_of: NOW_S, ttl: 30, kick: { live: null, since: null, code: null }, twitch: { live: null, since: null, code: null },
    });
  });
});

describe("freshness cutoff and the edge cache", () => {
  const CUT = STALE_AFTER_SECONDS * 1000;
  async function seeded() {
    const kv = new FakeKV();
    await runLivePoller(baseEnv(kv), NOW, { fetch: fakeFetch({ twitchLive: true, kickLive: true }).f });
    return kv;
  }
  const unknownBody = {
    v: 1, as_of: NOW_S, ttl: 30, kick: { live: null, since: null, code: null }, twitch: { live: null, since: null, code: null },
  };

  it("caps max-age at the time left before the cutoff", async () => {
    const kv = await seeded();
    const at = (ms: number) => handleLive(get(), baseEnv(kv), { cache: new FakeCache(), now: () => NOW + ms });
    expect((await at(0)).headers.get("Cache-Control")).toBe("public, max-age=30");
    expect((await at(CUT - 10_000)).headers.get("Cache-Control")).toBe("public, max-age=10");
    expect((await at(CUT - 1000)).headers.get("Cache-Control")).toBe("public, max-age=1");
    expect((await at(CUT)).headers.get("Cache-Control")).toBe("public, max-age=0");
  });

  it("a copy cached at cutoff minus 1 s is live at the cutoff and unknown after it", async () => {
    const kv = await seeded();
    const cache = new FakeCache();
    const first = await handleLive(get(), baseEnv(kv), { cache, now: () => NOW + CUT - 1000 });
    expect(((await first.json()) as { kick: { live: boolean } }).kick.live).toBe(true);
    const atCut = await handleLive(get(), baseEnv(kv), { cache, now: () => NOW + CUT });
    expect(((await atCut.json()) as { kick: { live: boolean } }).kick.live).toBe(true);
    const after = await handleLive(get(), baseEnv(kv), { cache, now: () => NOW + CUT + 1000 });
    expect(await after.json()).toEqual(unknownBody);
    // Even though the stored state is untouched, the hit never served live.
    expect(cache.m.size).toBe(1);
  });
});

describe("kill switch", () => {
  it.each([["1", true], ["true", true], ["TRUE", true], ["on", true], ["yes", true], ["0", false], ["false", false], ["off", false], ["no", false], [undefined, false], ["", false]])(
    "parses %s",
    (v, killed) => {
      expect(isLiveKilled({ LIVE_KILL: v as string | undefined })).toBe(killed);
    },
  );

  it.each(["maybe", " 1", "1 ", "2", "enabled", "tru", "null"])("invalid %j fails closed", (v) => {
    expect(isLiveKilled({ LIVE_KILL: v })).toBe(true);
  });

  it("serves the degraded body when killed or invalid, even with fresh data and a warm cache", async () => {
    const kv = new FakeKV();
    await runLivePoller(baseEnv(kv), NOW, { fetch: fakeFetch({ twitchLive: true, kickLive: true }).f });
    const cache = new FakeCache();
    await handleLive(get(), baseEnv(kv), { cache, now: () => NOW });
    for (const v of ["1", "garbage"]) {
      const res = await handleLive(get(), baseEnv(kv, { LIVE_KILL: v }), { cache, now: () => NOW });
      expect(await res.json()).toEqual({
        v: 1, as_of: null, ttl: 30, kick: { live: null, since: null, code: null }, twitch: { live: null, since: null, code: null },
      });
    }
  });

  it("the poller does nothing when killed", async () => {
    const kv = new FakeKV();
    const net = fakeFetch({ twitchLive: true, kickLive: true });
    await runLivePoller(baseEnv(kv, { LIVE_KILL: "bogus" }), NOW, { fetch: net.f });
    expect(net.calls).toEqual([]);
    expect(kv.puts).toEqual([]);
  });
});

describe("poller secrecy", () => {
  it("never lets a Kick stream key or extra field reach KV, the response or logs", async () => {
    const logs = [
      vi.spyOn(console, "log"), vi.spyOn(console, "warn"), vi.spyOn(console, "error"),
      vi.spyOn(console, "info"), vi.spyOn(console, "debug"),
    ];
    const kv = new FakeKV();
    await runLivePoller(baseEnv(kv), NOW, { fetch: fakeFetch({ twitchLive: true, kickLive: true }).f });
    const res = await handleLive(get(), baseEnv(kv), { cache: new FakeCache(), now: () => NOW });
    const everything = JSON.stringify(kv.puts) + (await res.text());
    expect(everything).not.toContain(KEY_SENTINEL);
    expect(everything).not.toContain(EXTRA_SENTINEL);
    expect(everything).not.toContain("rtmp");
    // Client secrets never reach KV either.
    expect(everything).not.toContain("ksecret");
    expect(everything).not.toContain("tsecret");
    for (const l of logs) expect(l).not.toHaveBeenCalled();
  });

  it("a failing platform body is not logged and degrades only that platform", async () => {
    const logs = vi.spyOn(console, "error");
    const kv = new FakeKV();
    const net = fakeFetch({ twitchLive: true, kickLive: true });
    const f = async (u: string, i?: RequestInit) =>
      u.startsWith("https://api.kick.com/") ? new Response(KEY_SENTINEL, { status: 500 }) : net.f(u, i);
    await runLivePoller(baseEnv(kv), NOW, { fetch: f });
    const stored = JSON.parse(kv.store.get("live:state")!);
    expect(stored.kick).toEqual({ live: null, since: null, code: "upstream_error" });
    expect(stored.twitch.live).toBe(true);
    expect(JSON.stringify(kv.puts)).not.toContain(KEY_SENTINEL);
    expect(logs).not.toHaveBeenCalled();
  });
});

describe("write budget", () => {
  it("writes on change and a heartbeat every 10 minutes, not otherwise", async () => {
    const kv = new FakeKV();
    const net = { twitchLive: false, kickLive: false };
    const { f } = fakeFetch(net);
    let t = NOW;
    await runLivePoller(baseEnv(kv), t, { fetch: f }); // first run
    expect(kv.statePuts().length).toBe(1);
    for (let i = 0; i < 4; i++) {
      t += 120_000;
      await runLivePoller(baseEnv(kv), t, { fetch: f }); // unchanged, under 10 min
    }
    expect(kv.statePuts().length).toBe(1);
    t += 120_000; // 10 minutes since the write
    await runLivePoller(baseEnv(kv), t, { fetch: f });
    expect(kv.statePuts().length).toBe(2);
    net.twitchLive = true;
    t += 120_000;
    await runLivePoller(baseEnv(kv), t, { fetch: f }); // change
    expect(kv.statePuts().length).toBe(3);
    net.kickLive = true;
    t += 120_000;
    await runLivePoller(baseEnv(kv), t, { fetch: f });
    expect(kv.statePuts().length).toBe(4);
    expect(HEARTBEAT_SECONDS).toBe(600);
  });

  it("skips the heartbeat past the daily cap but still writes changes; a new UTC day resets", async () => {
    const kv = new FakeKV();
    const net = { twitchLive: false, kickLive: false };
    const { f } = fakeFetch(net);
    const day = new Date(NOW).toISOString().slice(0, 10);
    kv.store.set(
      "live:state",
      JSON.stringify({ v: 1, as_of: NOW_S - 700, kick: { live: false, since: null, code: "ok" }, twitch: { live: false, since: null, code: "ok" }, day, writes: DAILY_WRITE_CAP }),
    );
    await runLivePoller(baseEnv(kv), NOW, { fetch: f });
    expect(kv.statePuts().length).toBe(0); // heartbeat skipped
    net.kickLive = true;
    await runLivePoller(baseEnv(kv), NOW + 1000, { fetch: f });
    expect(kv.statePuts().length).toBe(1); // change still recorded
    // Next UTC day: heartbeat allowed again, counter reset.
    const tomorrow = NOW + 24 * 3600 * 1000;
    await runLivePoller(baseEnv(kv), tomorrow, { fetch: f });
    expect(kv.statePuts().length).toBe(2);
    expect(JSON.parse(kv.store.get("live:state")!).writes).toBe(1);
  });

  it("a platform error is written once as unknown, then not again", async () => {
    const kv = new FakeKV();
    const ok = fakeFetch({ twitchLive: true, kickLive: true });
    await runLivePoller(baseEnv(kv), NOW, { fetch: ok.f });
    const bad = fakeFetch({ twitchLive: true, kickLive: true, fail: true });
    await runLivePoller(baseEnv(kv), NOW + 120_000, { fetch: bad.f });
    await runLivePoller(baseEnv(kv), NOW + 240_000, { fetch: bad.f });
    expect(kv.statePuts().length).toBe(2);
    expect(JSON.parse(kv.statePuts()[1].value).kick.live).toBeNull();
  });
});

describe("app tokens", () => {
  it("are reused from KV until near expiry, then refreshed", async () => {
    const kv = new FakeKV();
    const net = fakeFetch({ twitchLive: true, kickLive: true, tokenTtl: 3600 });
    const tokenCalls = () => net.calls.filter((u) => u.includes("/oauth")).length;
    await runLivePoller(baseEnv(kv), NOW, { fetch: net.f });
    expect(tokenCalls()).toBe(2);
    await runLivePoller(baseEnv(kv), NOW + 120_000, { fetch: net.f });
    await runLivePoller(baseEnv(kv), NOW + 3000_000, { fetch: net.f }); // 3000 s in, 600 s left
    expect(tokenCalls()).toBe(2);
    await runLivePoller(baseEnv(kv), NOW + 3400_000, { fetch: net.f }); // 200 s left: inside the margin
    expect(tokenCalls()).toBe(4);
  });

  it("a 401 drops the cached token", async () => {
    const kv = new FakeKV();
    const net = fakeFetch({ twitchLive: true, kickLive: true });
    await runLivePoller(baseEnv(kv), NOW, { fetch: net.f });
    const f = async (u: string, i?: RequestInit) =>
      u.startsWith("https://api.twitch.tv/") ? new Response("", { status: 401 }) : net.f(u, i);
    await runLivePoller(baseEnv(kv), NOW + 120_000, { fetch: f });
    expect(kv.deletes).toEqual(["live:token:twitch"]);
  });

  it("request building carries the secrets only in the token form body and auth headers", async () => {
    const kv = new FakeKV();
    const net = fakeFetch({ twitchLive: true, kickLive: true });
    await runLivePoller(baseEnv(kv), NOW, { fetch: net.f });
    for (const url of net.calls) expect(url).not.toMatch(/secret|ksecret|tsecret/);
  });
});

describe("handles", () => {
  it("accept the config model patterns only", () => {
    expect(validTwitchHandle("a_B9")).toBe(true);
    expect(validTwitchHandle("a".repeat(25))).toBe(true);
    expect(validTwitchHandle("a".repeat(26))).toBe(false);
    expect(validKickHandle("a-b_9")).toBe(true);
    expect(validKickHandle("a".repeat(41))).toBe(false);
    expect(validTwitchHandle("a-b")).toBe(false);
  });

  it.each(["", "a b", "a&user_login=evil", "a/../b", "a\n", "a?b", "https://evil.test", "a%2Fb", "é", "a#b"])(
    "hostile handle %j is rejected and never fetched",
    async (h) => {
      expect(validTwitchHandle(h)).toBe(false);
      expect(validKickHandle(h)).toBe(false);
      const kv = new FakeKV();
      const net = fakeFetch({ twitchLive: true, kickLive: true });
      await runLivePoller(baseEnv(kv, { LIVE_TWITCH_HANDLE: h, LIVE_KICK_HANDLE: h }), NOW, { fetch: net.f });
      expect(net.calls).toEqual([]);
    },
  );

  it("an unconfigured platform is unknown", async () => {
    const kv = new FakeKV();
    const net = fakeFetch({ twitchLive: true, kickLive: true });
    await runLivePoller(baseEnv(kv, { LIVE_KICK_HANDLE: undefined }), NOW, { fetch: net.f });
    const s = JSON.parse(kv.store.get("live:state")!);
    expect(s.kick.live).toBeNull();
    expect(s.twitch.live).toBe(true);
  });
});

describe("cron dispatch", () => {
  function ctx() {
    const waits: Promise<unknown>[] = [];
    return { c: { waitUntil: (p: Promise<unknown>) => void waits.push(p), passThroughOnException() {} } as unknown as ExecutionContext, waits };
  }

  it("the 2-minute cron runs only the poller", async () => {
    const kv = new FakeKV();
    const db = { prepare: vi.fn(() => { throw new Error("DB must not be touched"); }), batch: vi.fn() };
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const u = String(input);
      if (u.includes("/oauth")) return Response.json({ access_token: "t", expires_in: 3600 });
      if (u.includes("twitch.tv/helix")) return Response.json({ data: [] });
      return Response.json({ data: [{ stream: { is_live: false, key: KEY_SENTINEL } }] });
    });
    const { c, waits } = ctx();
    await worker.scheduled({ cron: LIVE_CRON } as ScheduledController, { ...baseEnv(kv), DB: db } as never, c);
    await Promise.all(waits);
    expect(db.prepare).not.toHaveBeenCalled();
    expect(db.batch).not.toHaveBeenCalled();
    expect(kv.statePuts().length).toBe(1);
    expect(fetchSpy).toHaveBeenCalled();
    expect(JSON.stringify(kv.puts)).not.toContain(KEY_SENTINEL);
  });

  it("the hourly cron runs the existing jobs and never the poller", async () => {
    const kv = new FakeKV();
    const fetchSpy = vi.spyOn(globalThis, "fetch");
    const prepared: string[] = [];
    const stmt = { bind: () => stmt, run: async () => ({ meta: { changes: 0 } }), all: async () => ({ results: [] }), first: async () => null };
    const db = { prepare: (q: string) => { prepared.push(q); return stmt; }, batch: async () => [] };
    const { c, waits } = ctx();
    await worker.scheduled({ cron: "5 * * * *" } as ScheduledController, { ...baseEnv(kv), DB: db } as never, c);
    await Promise.all(waits);
    expect(prepared.length).toBeGreaterThan(0);
    expect(fetchSpy).not.toHaveBeenCalled();
    expect(kv.puts).toEqual([]);
  });
});

describe("redirects", () => {
  // A fake platform that answers the API/token URL with a redirect to a second host. Like a
  // real fetch, it only follows when redirect is not "error"; the second host records what it gets.
  function redirecting(status: number, matchPrefix: string) {
    const second: Array<{ body: unknown; auth: unknown }> = [];
    const inits: Array<RequestInit | undefined> = [];
    const net = fakeFetch({ twitchLive: true, kickLive: true });
    const f = async (u: string, i?: RequestInit): Promise<Response> => {
      inits.push(i);
      if (u.startsWith(matchPrefix)) {
        if (i?.redirect === "error") throw new TypeError("redirect refused");
        second.push({ body: i?.body, auth: (i?.headers as Record<string, string> | undefined)?.Authorization });
        return Response.json({ access_token: "x", expires_in: 3600, data: [] });
      }
      return net.f(u, i);
    };
    return { f, second, inits };
  }

  it.each([307, 308])("a %i from a token endpoint never forwards the secret and is unknown", async (status) => {
    for (const prefix of ["https://id.twitch.tv/", "https://id.kick.com/"]) {
      const kv = new FakeKV();
      const r = redirecting(status, prefix);
      await runLivePoller(baseEnv(kv), NOW, { fetch: r.f });
      expect(r.second).toEqual([]);
      const s = JSON.parse(kv.store.get("live:state")!);
      const hit = prefix.includes("twitch") ? s.twitch : s.kick;
      expect(hit.live).toBeNull();
    }
  });

  it.each([307, 308])("a %i from an API endpoint never forwards the bearer and is unknown", async (status) => {
    for (const prefix of ["https://api.twitch.tv/", "https://api.kick.com/"]) {
      const kv = new FakeKV();
      const r = redirecting(status, prefix);
      await runLivePoller(baseEnv(kv), NOW, { fetch: r.f });
      expect(r.second).toEqual([]);
      const s = JSON.parse(kv.store.get("live:state")!);
      expect((prefix.includes("twitch") ? s.twitch : s.kick).live).toBeNull();
    }
  });

  it("every outbound call asks for redirect: error", async () => {
    const kv = new FakeKV();
    const r = redirecting(307, "https://never.test/");
    await runLivePoller(baseEnv(kv), NOW, { fetch: r.f });
    expect(r.inits.length).toBe(4);
    for (const i of r.inits) expect(i?.redirect).toBe("error");
  });
});

describe("bounded upstream body", () => {
  const LIMIT = 65536;
  function streamOf(chunks: Uint8Array[], onCancel?: () => void, headers: Record<string, string> = {}) {
    let i = 0;
    const body = new ReadableStream<Uint8Array>({
      pull(c) {
        if (i < chunks.length) c.enqueue(chunks[i++]);
        else c.close();
      },
      cancel() {
        onCancel?.();
      },
    });
    return new Response(body, { status: 200, headers });
  }
  function twitchJsonPadded(totalBytes: number): Uint8Array {
    const head = '{"data":[],"pad":"';
    const tail = '"}';
    const pad = "a".repeat(totalBytes - head.length - tail.length);
    return new TextEncoder().encode(head + pad + tail);
  }
  async function pollWithTwitchBody(make: () => Response) {
    const kv = new FakeKV();
    const net = fakeFetch({ twitchLive: false, kickLive: false });
    const f = async (u: string, i?: RequestInit) =>
      u.startsWith("https://api.twitch.tv/helix") ? make() : net.f(u, i);
    await runLivePoller(baseEnv(kv), NOW, { fetch: f });
    return JSON.parse(kv.store.get("live:state")!).twitch.live as boolean | null;
  }

  it("a body exactly at the limit is accepted, one byte over is unknown", async () => {
    expect(await pollWithTwitchBody(() => streamOf([twitchJsonPadded(LIMIT)]))).toBe(false);
    expect(await pollWithTwitchBody(() => streamOf([twitchJsonPadded(LIMIT + 1)]))).toBeNull();
  });

  it("a huge chunked body is cancelled early and never fully read", async () => {
    let cancelled = false;
    let pulled = 0;
    const chunk = new Uint8Array(16384).fill(97);
    const body = new ReadableStream<Uint8Array>({
      pull(c) {
        pulled++;
        c.enqueue(chunk); // endless
      },
      cancel() {
        cancelled = true;
      },
    });
    expect(await pollWithTwitchBody(() => new Response(body))).toBeNull();
    expect(cancelled).toBe(true);
    expect(pulled).toBeLessThan(20);
  });

  it("a dishonest or missing Content-Length does not change the outcome", async () => {
    const big = twitchJsonPadded(LIMIT + 10);
    const ok = new TextEncoder().encode('{"data":[]}');
    expect(await pollWithTwitchBody(() => streamOf([big], undefined, { "Content-Length": "10" }))).toBeNull();
    expect(await pollWithTwitchBody(() => streamOf([big]))).toBeNull();
    expect(await pollWithTwitchBody(() => streamOf([ok], undefined, { "Content-Length": "999999" }))).toBe(false);
  });

  it("a body-less response is unknown", async () => {
    expect(await pollWithTwitchBody(() => new Response(null, { status: 200 }))).toBeNull();
  });
});

describe("malformed platform records", () => {
  it.each([[[null]], [[1]], [["x"]], [[{}]], [[[]]], [[{ type: 5 }]]])("twitch data %j is unknown", (data) => {
    expect(parseTwitchStreams({ data })).toBeNull();
  });

  it("twitch: only an empty array is offline; valid records parse", () => {
    expect(parseTwitchStreams({ data: [] })).toEqual({ live: false, since: null });
    expect(parseTwitchStreams({ data: [{ type: "live", started_at: "2027-01-01T10:00:00Z" }] })).toEqual({
      live: true,
      since: Date.UTC(2027, 0, 1, 10) / 1000,
    });
    expect(parseTwitchStreams({ data: [{ type: "" }] })).toEqual({ live: false, since: null });
    expect(parseTwitchStreams({ data: "x" })).toBeNull();
    expect(parseTwitchStreams(null)).toBeNull();
  });
});

describe("failure codes", () => {
  const SECRET_TEXT = "SENTINEL_free_text_/secret/https://x.test/example_channel";
  const hosts = {
    twitch: { token: "https://id.twitch.tv/", api: "https://api.twitch.tv/" },
    kick: { token: "https://id.kick.com/", api: "https://api.kick.com/" },
  } as const;

  // Each scenario replaces one upstream call for one platform.
  type Scenario = { name: string; stage: "token" | "api"; make: () => Response | Promise<Response>; code: string };
  const bigBody = () =>
    new Response(JSON.stringify({ data: [], pad: "a".repeat(70000) }), { status: 200 });
  const scenarios: Scenario[] = [
    { name: "token 401", stage: "token", make: () => new Response(SECRET_TEXT, { status: 401 }), code: "auth_failed" },
    { name: "token 400", stage: "token", make: () => new Response(SECRET_TEXT, { status: 400 }), code: "auth_failed" },
    { name: "token 429", stage: "token", make: () => new Response(SECRET_TEXT, { status: 429 }), code: "rate_limited" },
    { name: "token 500", stage: "token", make: () => new Response(SECRET_TEXT, { status: 500 }), code: "upstream_error" },
    { name: "token 3xx", stage: "token", make: () => new Response(null, { status: 302 }), code: "redirect" },
    { name: "token junk", stage: "token", make: () => new Response(SECRET_TEXT, { status: 200 }), code: "bad_record" },
    { name: "token no access_token", stage: "token", make: () => Response.json({ x: SECRET_TEXT }), code: "bad_record" },
    { name: "api 401", stage: "api", make: () => new Response(SECRET_TEXT, { status: 401 }), code: "auth_failed" },
    { name: "api 403", stage: "api", make: () => new Response(SECRET_TEXT, { status: 403 }), code: "auth_failed" },
    { name: "api 429", stage: "api", make: () => new Response(SECRET_TEXT, { status: 429 }), code: "rate_limited" },
    { name: "api 503", stage: "api", make: () => new Response(SECRET_TEXT, { status: 503 }), code: "upstream_error" },
    { name: "api 3xx", stage: "api", make: () => new Response(null, { status: 301 }), code: "redirect" },
    { name: "api too large", stage: "api", make: bigBody, code: "too_large" },
    { name: "api junk body", stage: "api", make: () => new Response(SECRET_TEXT, { status: 200 }), code: "bad_record" },
    { name: "api wrong shape", stage: "api", make: () => Response.json({ data: [null] }), code: "bad_record" },
    {
      name: "api refused redirect (thrown)",
      stage: "api",
      make: () => {
        throw new TypeError(SECRET_TEXT + " redirect");
      },
      code: "redirect",
    },
    {
      name: "api timeout (thrown)",
      stage: "api",
      make: () => {
        throw new DOMException(SECRET_TEXT, "TimeoutError");
      },
      code: "timeout",
    },
    {
      name: "api network error (thrown)",
      stage: "api",
      make: () => {
        throw new Error(SECRET_TEXT);
      },
      code: "upstream_error",
    },
  ];

  async function pollWith(platform: "twitch" | "kick", sc: Scenario) {
    const kv = new FakeKV();
    const net = fakeFetch({ twitchLive: true, kickLive: true });
    const prefix = hosts[platform][sc.stage];
    const f = async (u: string, i?: RequestInit) => (u.startsWith(prefix) ? sc.make() : net.f(u, i));
    await runLivePoller(baseEnv(kv), NOW, { fetch: f });
    const res = await handleLive(get(), baseEnv(kv), { cache: new FakeCache(), now: () => NOW + 1000 });
    return { text: await res.text(), kv };
  }

  for (const platform of ["twitch", "kick"] as const) {
    for (const sc of scenarios) {
      it(`${platform}: ${sc.name} -> ${sc.code}, nothing else leaks`, async () => {
        const { text, kv } = await pollWith(platform, sc);
        const body = JSON.parse(text);
        expect(body[platform]).toEqual({ live: null, since: null, code: sc.code });
        // The other platform is untouched.
        const other = platform === "twitch" ? "kick" : "twitch";
        expect(body[other].code).toBe("ok");
        expect(text).not.toContain("SENTINEL");
        expect(JSON.stringify(kv.puts)).not.toContain("SENTINEL");
      });
    }
  }

  it("every value of the enum is reachable from the poller", async () => {
    const seen = new Set<string>();
    for (const sc of scenarios) {
      const { text } = await pollWith("twitch", sc);
      seen.add(JSON.parse(text).twitch.code);
    }
    seen.add("ok");
    // not_configured: no secrets for either platform.
    const kv = new FakeKV();
    await runLivePoller(baseEnv(kv, { TWITCH_CLIENT_SECRET: undefined }), NOW, {
      fetch: fakeFetch({ twitchLive: true, kickLive: true }).f,
    });
    const res = await handleLive(get(), baseEnv(kv), { cache: new FakeCache(), now: () => NOW + 1000 });
    seen.add(((await res.json()) as { twitch: { code: string } }).twitch.code);
    expect([...seen].sort()).toEqual([...LIVE_CODES].sort());
  });

  it("the enum is exactly the documented closed set", () => {
    expect([...LIVE_CODES]).toEqual([
      "ok",
      "not_configured",
      "auth_failed",
      "rate_limited",
      "upstream_error",
      "redirect",
      "too_large",
      "bad_record",
      "timeout",
    ]);
  });

  it("a stored code outside the enum, or any free text, is served as null", async () => {
    for (const bad of [SECRET_TEXT, "AUTH_FAILED", "ok ", "", 5, true, {}, [], "__proto__", "constructor"]) {
      const kv = new FakeKV();
      kv.store.set(
        "live:state",
        JSON.stringify({
          v: 1,
          as_of: NOW_S,
          kick: { live: false, since: null, code: bad },
          twitch: { live: null, since: null, code: bad },
          day: "2027-01-01",
          writes: 1,
        }),
      );
      const res = await handleLive(get(), baseEnv(kv), { cache: new FakeCache(), now: () => NOW + 1000 });
      const text = await res.text();
      const body = JSON.parse(text);
      expect(body.kick.code).toBeNull();
      expect(body.twitch.code).toBeNull();
      expect(Object.keys(body.kick)).toEqual(["live", "since", "code"]);
      expect(text).not.toContain("SENTINEL");
    }
  });

  it("an extra field in a stored platform entry never reaches the response", async () => {
    const kv = new FakeKV();
    kv.store.set(
      "live:state",
      JSON.stringify({
        v: 1,
        as_of: NOW_S,
        kick: { live: false, since: null, code: "ok", detail: SECRET_TEXT },
        twitch: { live: false, since: null, code: "ok" },
        day: "2027-01-01",
        writes: 1,
      }),
    );
    const res = await handleLive(get(), baseEnv(kv), { cache: new FakeCache(), now: () => NOW + 1000 });
    const text = await res.text();
    expect(text).not.toContain("SENTINEL");
    expect(Object.keys(JSON.parse(text).kick)).toEqual(["live", "since", "code"]);
  });

  it("a state stored before codes existed is served with code null and rewritten once", async () => {
    const kv = new FakeKV();
    kv.store.set(
      "live:state",
      JSON.stringify({
        v: 1,
        as_of: NOW_S,
        kick: { live: false, since: null },
        twitch: { live: false, since: null },
        day: new Date(NOW).toISOString().slice(0, 10),
        writes: 1,
      }),
    );
    const res = await handleLive(get(), baseEnv(kv), { cache: new FakeCache(), now: () => NOW + 1000 });
    expect(((await res.json()) as { kick: unknown }).kick).toEqual({ live: false, since: null, code: null });
    const f = fakeFetch({ twitchLive: false, kickLive: false }).f;
    await runLivePoller(baseEnv(kv), NOW + 1000, { fetch: f });
    await runLivePoller(baseEnv(kv), NOW + 2000, { fetch: f });
    expect(kv.statePuts().length).toBe(1);
  });

  it("a code change alone is written once, not on every poll", async () => {
    const kv = new FakeKV();
    const net = fakeFetch({ twitchLive: false, kickLive: false });
    await runLivePoller(baseEnv(kv), NOW, { fetch: net.f });
    const limited = async (u: string, i?: RequestInit) =>
      u.startsWith("https://api.kick.com/") ? new Response("x", { status: 429 }) : net.f(u, i);
    await runLivePoller(baseEnv(kv), NOW + 120_000, { fetch: limited });
    await runLivePoller(baseEnv(kv), NOW + 240_000, { fetch: limited });
    expect(kv.statePuts().length).toBe(2);
    expect(JSON.parse(kv.statePuts()[1].value).kick.code).toBe("rate_limited");
  });
});

describe("optional self-hosted status", () => {
  const config = {
    LIVE_PEERTUBE_HOST: "video.example.test",
    LIVE_PEERTUBE_CHANNEL: "creator_channel",
    LIVE_OWNCAST_HOST: "stream.example.test",
  };
  const iso = new Date(NOW).toISOString();
  const video = { isLive: true, state: { id: 1 }, publishedAt: iso, name: EXTRA_SENTINEL };
  const stream = { online: true, lastConnectTime: iso, streamTitle: EXTRA_SENTINEL, viewerCount: 123 };
  const offline = { live: false, since: null };
  const online = { live: true, since: NOW_S };
  const unknown = { live: null, since: null, code: null };

  it("accepts bare public host syntax only", () => {
    expect(validPublicHost(config.LIVE_PEERTUBE_HOST)).toBe(true);
    for (const host of [
      null, 1, "", "localhost", "127.0.0.1", "0x7f000001", "127.1", "[::1]", "::1",
      "video.local", "video.internal", "video.localhost", "video.home.arpa", "video.lan",
      "video.private", "video.invalid", "video.corp", "video.intranet", "video.localdomain",
      "https://video.example.test", "video.example.test:443", "creator_channel@video.example.test",
      "video.example.test/", "video.example.test?", "video.example.test#", "video.example.test.",
      "Video.example.test", " video.example.test", "video.example.test\n", "video..test",
      "-video.example.test", "video-.example.test", "a".repeat(64) + ".test", "a.".repeat(126) + "test",
    ]) expect(validPublicHost(host)).toBe(false);
  });

  it("keeps the channel in a single path segment", () => {
    expect(validPeerTubeChannel("A_1.-")).toBe(true);
    expect(validPeerTubeChannel("a".repeat(100))).toBe(true);
    for (const value of [null, 1, "", ".", "..", "../a", "%2f", "a/b", "a?", "a#", " a", "a\n", "a".repeat(101)]) {
      expect(validPeerTubeChannel(value)).toBe(false);
    }
  });

  it("only reports published live videos and drops metadata", () => {
    expect(parsePeerTubeLive({ data: [video] })).toEqual(online);
    expect(parsePeerTubeLive({ data: [{ ...video, publishedAt: null, createdAt: iso }] })).toEqual(online);
    expect(parsePeerTubeLive({ data: [] })).toEqual(offline);
    expect(parsePeerTubeLive({ data: [{ isLive: false }] })).toEqual(offline);
    for (const id of [4, 5]) expect(parsePeerTubeLive({ data: [{ ...video, state: { id } }] })).toEqual(offline);
    for (const bad of [null, {}, { data: {} }, { data: [null] }, { data: [{ isLive: true }] },
      { data: [{ ...video, isLive: 1 }] }, { data: [{ ...video, state: { id: "1" } }] }]) {
      expect(parsePeerTubeLive(bad)).toBeNull();
    }
  });

  it("requires a boolean online flag and drops stream metadata", () => {
    expect(parseOwncastStatus(stream)).toEqual(online);
    expect(parseOwncastStatus({ ...stream, online: false })).toEqual(offline);
    for (const bad of [null, [], {}, { online: "false" }, { online: 1 }]) expect(parseOwncastStatus(bad)).toBeNull();
  });

  it("drops dates outside the browser's range without dropping live status", () => {
    for (const date of ["0001-01-01T00:00:00Z", "1970-01-01T00:00:00Z", "2101-01-01T00:00:00Z", "invalid"]) {
      const expected = { live: true, since: null };
      expect(parsePeerTubeLive({ data: [{ ...video, publishedAt: date }] })).toEqual(expected);
      expect(parseOwncastStatus({ ...stream, lastConnectTime: date })).toEqual(expected);
    }
  });

  it("keeps the exact legacy bytes for absent, incomplete or invalid configuration", async () => {
    const missing = { ...unknown, code: "not_configured" };
    for (const extra of [{}, { LIVE_PEERTUBE_HOST: config.LIVE_PEERTUBE_HOST },
      { ...config, LIVE_PEERTUBE_CHANNEL: "..", LIVE_OWNCAST_HOST: "127.0.0.1" }]) {
      const kv = new FakeKV();
      const env = { LIVE_KV: kv, ...extra };
      const fetch = vi.fn(async () => Response.json({}));
      await runLivePoller(env, NOW, { fetch });
      expect(fetch).not.toHaveBeenCalled();
      const res = await handleLive(get(), env, { cache: new FakeCache(), now: () => NOW });
      expect(await res.text()).toBe(JSON.stringify({ v: 1, as_of: NOW_S, ttl: 30, kick: missing, twitch: missing }));
      expect(kv.statePuts()[0].value).not.toMatch(/peertube|owncast/);
    }
  });

  it("polls both alongside the partners, tracks changes and filters cached and stored status", async () => {
    const kv = new FakeKV();
    const env = baseEnv(kv, config);
    const net = fakeFetch({ twitchLive: true, kickLive: true });
    const calls: RequestInit[] = [];
    let onlineNow = true;
    const fetch = async (url: string, init?: RequestInit) => {
      if (url === "https://video.example.test/api/v1/video-channels/creator_channel/videos?isLive=true&count=1") {
        calls.push(init!);
        return Response.json({ data: [video] });
      }
      if (url === "https://stream.example.test/api/status") {
        calls.push(init!);
        return Response.json({ ...stream, online: onlineNow });
      }
      return net.f(url, init);
    };
    await runLivePoller(env, NOW, { fetch });
    expect(calls).toHaveLength(2);
    for (const init of calls) {
      expect(init.redirect).toBe("error");
      expect(init.signal).toBeTruthy();
      expect(init.method ?? "GET").toBe("GET");
    }
    expect(kv.statePuts()[0].value).not.toContain(EXTRA_SENTINEL);
    const cache = new FakeCache();
    const read = async (vars: LiveEnv, now = NOW) =>
      JSON.parse(await (await handleLive(get(), vars, { cache, now: () => now })).text());
    const status = await read(env);
    expect(status.kick.live && status.twitch.live).toBe(true);
    expect(status.peertube).toEqual({ ...online, code: "ok" });
    expect(status.owncast).toEqual({ ...online, code: "ok" });
    const stale = await read(env, NOW + (STALE_AFTER_SECONDS + 1) * 1000);
    expect(stale.peertube).toEqual(unknown);
    expect(stale.owncast).toEqual(unknown);
    const disabled = await read(baseEnv(kv));
    expect(Object.keys(disabled)).toEqual(["v", "as_of", "ttl", "kick", "twitch"]);
    await runLivePoller(env, NOW + 1000, { fetch });
    expect(kv.statePuts()).toHaveLength(1);
    onlineNow = false;
    await runLivePoller(env, NOW + 2000, { fetch });
    expect(kv.statePuts()).toHaveLength(2);
    expect(JSON.parse(kv.statePuts()[1].value).owncast).toEqual({ ...offline, code: "ok" });
    await runLivePoller(baseEnv(kv), NOW + 3000, { fetch });
    expect(kv.statePuts()[2].value).not.toMatch(/peertube|owncast/);
  });

  it("fails closed on redirects, timeouts, oversize bodies and bad records", async () => {
    for (const [code, fetch] of [
      ["redirect", async () => new Response(null, { status: 302 })],
      ["timeout", async () => { throw new DOMException("timeout", "TimeoutError"); }],
      ["too_large", async () => new Response(" ".repeat(65537))],
      ["bad_record", async () => Response.json({})],
    ] as const) {
      const env = { LIVE_KV: new FakeKV(), ...config };
      await runLivePoller(env, NOW, { fetch });
      const res = await handleLive(get(), env, { cache: new FakeCache(), now: () => NOW });
      const status = JSON.parse(await res.text());
      expect(status.peertube).toEqual({ ...unknown, code });
      expect(status.owncast).toEqual({ ...unknown, code });
    }
  });
});
