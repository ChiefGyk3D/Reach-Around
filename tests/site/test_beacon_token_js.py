# SPDX-License-Identifier: Apache-2.0
"""The beacon token in the page scripts and in the build (issue #610).

``click.js`` and ``view.js`` ask the Worker for a short-lived token once per
page, keep it in page memory only, and add it to the click ping or the view
beacon. They must not mint or attach a token for a visitor with Global Privacy
Control or Do Not Track, never delay a link, and never break when the token
request fails. ``view.js`` also sends no view beacon under those signals (it
already did not). Whether ``click.js`` sends the click itself under them is
governed by the click opt-out change (#609), and the combined behavior is
covered there; the click tests here only judge the token. The build only turns
this on with ``analytics.beacon_token``.

The scripts run under Node against a small stub of the page.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from datetime import date
from importlib import resources
from pathlib import Path
from typing import Any, cast

import pytest
from pydantic import ValidationError

from assetpaths import asset
from beaconscan import SHARED_END, SHARED_START, network_problems, shared_block
from reach_around.config import SiteConfig
from reach_around.site.build import build_site

TOKEN = "b1." + "A" * 60 + "." + "B" * 43


def _script(name: str) -> str:
    return (resources.files("reach_around.site") / "static" / name).read_text(
        encoding="utf-8"
    )


# ---------------------------------------------------------------- source scan


@pytest.mark.parametrize("name", ["click.js", "view.js"])
def test_the_only_request_is_one_same_origin_token_fetch(name: str) -> None:
    text = _script(name)
    assert "MINT_ROUTE" in text and len(text) > 500  # loose: the file was read
    assert network_problems(text) == []


@pytest.mark.parametrize(
    ("label", "mutate"),
    [
        (
            "a second fetch",
            lambda t: t + '\nfetch(MINT_ROUTE, {method: "POST"}).then(1);',
        ),
        (
            "a cross-origin fetch",
            lambda t: t.replace(
                "fetch(MINT_ROUTE,", 'fetch("https://other.example.test/e/t",', 1
            ),
        ),
        (
            "a protocol-relative URL",
            lambda t: t.replace(
                "fetch(MINT_ROUTE,", 'fetch("//other.example.test/e/t",', 1
            ),
        ),
        ("a fetch of another path", lambda t: t.replace('"/e/t";', '"/e/x";', 1)),
        ("an XMLHttpRequest", lambda t: t + "\nvar x = new XMLHttpRequest();"),
        (
            "a WebSocket",
            lambda t: t + '\nvar w = new WebSocket("wss://x.example.test");',
        ),
        (
            "a beacon to another origin",
            lambda t: t + '\nnavigator.sendBeacon("https://other.example.test/c");',
        ),
        (
            "a fetch that sends cookies",
            lambda t: t.replace('credentials: "omit"', 'credentials: "include"', 1),
        ),
        (
            "a fetch that is not a POST",
            lambda t: t.replace('method: "POST"', 'method: "GET"', 1),
        ),
    ],
)
@pytest.mark.parametrize("name", ["click.js", "view.js"])
def test_the_scan_bites(name: str, label: str, mutate: Any) -> None:
    text = _script(name)
    mutated = mutate(text)
    assert mutated != text, label
    assert network_problems(mutated) != [], label


def test_the_shared_token_block_is_identical_in_both_scripts() -> None:
    click, view = shared_block(_script("click.js")), shared_block(_script("view.js"))
    assert click is not None and view is not None
    assert SHARED_START in click and SHARED_END in view
    assert click == view
    assert len(click) > 300
    assert shared_block("no markers") is None


def test_neither_script_stores_the_token() -> None:
    for name in ("click.js", "view.js"):
        text = _script(name)
        for word in (
            "localStorage",
            "sessionStorage",
            "document.cookie",
            "indexedDB",
            "caches",
        ):
            assert word not in text, (name, word)


# ---------------------------------------------------------------- Node driver

DRIVER = r"""
const fs = require("fs");
const vm = require("vm");
const cfg = JSON.parse(process.argv[3]);
const sent = [];
const fetches = [];
const timers = [];
const storage = [];
const logs = [];
let nextTimer = 0;
let minted = 0;
const result = { sent, fetches, prevented: false, ping: null, clickReturn: "none",
  captured: [] };
let clickHandler = null;
const listeners = {};

const signals = [];
function fakeFetch(url, opts) {
  const { signal, ...plain } = opts;
  signals.push(signal);
  fetches.push({ url, opts: plain });
  if (url === "/e/p" && cfg.powHang) return new Promise(() => {});
  if (url === "/e/p") return Promise.resolve({
    status: 200, json: async () => cfg.challenge || {t: "proof", ttl: 60}
  });
  if (cfg.fetch === "reject") return Promise.reject(new Error("down"));
  if (cfg.fetch === "hang") return new Promise(() => {});
  if (cfg.fetch === "throw") throw new Error("sync");
  // cfg.unique: a different token for every mint, as the Worker issues.
  const tok = cfg.unique ? cfg.token.replace(/B+$/, "N" + (++minted)) : cfg.token;
  const body = {
    ok: { t: tok, ttl: 900 },
    badtoken: { t: "not a token <script>", ttl: 900 },
    longtoken: { t: "b1." + "A".repeat(400) + ".B", ttl: 900 },
    nottl: { t: cfg.token },
    shortttl: { t: cfg.token, ttl: 5 },
    notstring: { t: 5, ttl: 900 },
  }[cfg.fetch];
  const answer = (status, json) => Promise.resolve({ status, json });
  if (cfg.fetch === "status500") return answer(500, async () => ({}));
  if (cfg.fetch === "badjson") {
    return answer(200, async () => { throw new Error("json"); });
  }
  return answer(200, async () => body);
}

// A stateful link: the ping attribute keeps what was last written, as a real one does.
let pingAttr = cfg.native ? "/e/c/twitch" : null;
const node = {
  nodeType: 1, parentNode: null,
  hasAttribute: (n) => n === "data-link-id" || (n === "ping" && pingAttr !== null),
  getAttribute: (n) =>
    (n === "data-link-id" ? "twitch" : n === "ping" ? pingAttr : null),
  setAttribute: (n, v) => { if (n === "ping") { result.ping = v; pingAttr = v; } },
  removeAttribute: (n) => { if (n === "ping") pingAttr = null; },
};
const attrs = {
  "data-landing": cfg.landing || null,
  "data-page-id": cfg.script === "view" || cfg.bothScripts ? "home" : null,
  "data-view-route": cfg.script === "view" || cfg.bothScripts ? "/e/v/" : null,
  "data-token-route": cfg.tokenRoute,
  "data-bot-check": cfg.botCheck === true ? "turnstile" : (cfg.botCheck || null),
  "data-pow-worker": "/static/pow-worker.12345678901234567890.js",
};
const nav = {
  sendBeacon: (u, b) => { sent.push(u); return true; },
  globalPrivacyControl: cfg.gpc ? true : undefined,
  doNotTrack: cfg.dnt === null || cfg.dnt === undefined ? null : cfg.dnt,
  msDoNotTrack: cfg.msDnt,
};
const doc = {
  body: { getAttribute: (n) => (attrs[n] === undefined ? null : attrs[n]) },
  referrer: "", visibilityState: "visible", prerendering: false,
  createElement: () => (cfg.native ? { ping: "" } : {}),
  dispatchEvent: (event) => {
    for (const fn of [...(listeners[event.type] || [])]) fn(event);
  },
  addEventListener: (type, fn, opts) => {
    if (type === "click") clickHandler = fn;
    const entry = opts && opts.once
      ? function (e) { doc.removeEventListener(type, entry); fn(e); } : fn;
    entry.orig = fn;
    (listeners[type] ||= []).push(entry);
  },
  removeEventListener: (type, fn) => {
    listeners[type] = (listeners[type] || []).filter((f) => f !== fn && f.orig !== fn);
  },
};
Object.defineProperty(doc, "cookie", {
  get() { storage.push("cookie"); },
  set(v) { storage.push(["cookie", v]); }
});
const win = { innerWidth: 1300, reachAroundBeacon: cfg.result,
  reachAroundMinted: cfg.mintedResult,
  reachAroundProof: cfg.proofResult,
  doNotTrack: cfg.windowDnt,
  addEventListener: (type, fn) => { (listeners[type] ||= []).push(fn); },
  removeEventListener: (type, fn) => {
    listeners[type] = (listeners[type] || []).filter(f => f !== fn);
  }
};
const workers = [];
// Stands in for static/beacon.js: each call is one fresh Turnstile run, answered
// asynchronously with its own response (cfg.beaconAgain), as the real frame does.
result.beaconAgainCalls = 0;
let pendingAgain = null;
if (cfg.beaconAgain) win.reachAroundBeaconAgain = () => {
  const n = ++result.beaconAgainCalls;
  if (cfg.beaconAgain === "silent") return;
  const answer = () => {
    win.reachAroundBeacon = { state: "verified", token: "turnstile" + n };
    doc.dispatchEvent({ type: "reach-around:beacon", detail: win.reachAroundBeacon });
  };
  // "pending": the run stays open until the "resolveAgain" step.
  if (cfg.beaconAgain === "pending") pendingAgain = answer;
  else Promise.resolve().then(answer);
};
let policyCount = 0, policyRules;
const trusted = new WeakSet();
if (cfg.trustedTypes) win.trustedTypes = {
  createPolicy(name, rules) {
    policyCount++;
    if (cfg.trustedTypes === "blocked" || policyCount > 1) throw TypeError("blocked");
    policyRules = rules;
    return { createScriptURL(value) {
      const result = { value: rules.createScriptURL(value) };
      trusted.add(result);
      return result;
    }};
  }
};
class FakeWorker {
  constructor(url) {
    if (cfg.worker === "throw") throw Error("blocked");
    if (cfg.trustedTypes && !trusted.has(url)) throw TypeError("untrusted URL");
    this.url = url; workers.push(this);
  }
  postMessage(msg) {
    this.message = msg;
    if (cfg.worker !== "hang") Promise.resolve().then(() => this.onmessage({
      data: cfg.worker === "fail" ? {failed: true} : {solution: "123"}
    }));
  }
  terminate() { this.terminated = true; }
}
const storageHandler = {
  get(_t, k) { storage.push(String(k)); },
  set(_t, k, v) { storage.push([k, v]); return true; },
};
const sandbox = {
  URLSearchParams, URL, Promise, JSON, Date, Math, AbortController,
  CustomEvent: class {
    constructor(type, opts) { this.type = type; this.detail = opts.detail; }
  },
  Worker: FakeWorker, crypto: {subtle: {}},
  location: { search: cfg.search || "", origin: "https://example.test",
    href: "https://example.test/" },
  navigator: nav, document: doc, window: win,
  setTimeout: (fn, ms) => {
    const id = ++nextTimer; timers.push({ id, fn, ms }); return id;
  },
  clearTimeout: (id) => {
    const i = timers.findIndex((t) => t.id === id);
    if (i >= 0) timers.splice(i, 1);
  },
  requestIdleCallback: cfg.idle
    ? (fn) => { timers.push({ fn, ms: 0 }); return 1; }
    : undefined,
  localStorage: new Proxy({}, storageHandler),
  sessionStorage: new Proxy({}, storageHandler),
  console: Object.fromEntries(
    ["log", "warn", "error", "info", "debug"]
      .map(k => [k, (...args) => logs.push(args)])
  ),
};
if (cfg.worker === "missing") sandbox.Worker = undefined;
if (cfg.worker === "nocrypto") sandbox.crypto = {};
if (cfg.fetch !== "none") sandbox.fetch = fakeFetch;
win.fetch = sandbox.fetch;
vm.createContext(sandbox);

const tick = async () => {
  for (let i = 0; i < 20; i++) await new Promise((r) => setImmediate(r));
};
(async () => {
  if (cfg.hostile) {
    const reads = {};
    const values = {state: "verified", token: cfg.token, ttl: 900};
    const detail = new Proxy(values, { get(target, key) {
      reads[key] = (reads[key] || 0) + 1;
      if (reads[key] > 1) throw Error("second read: " + key);
      return target[key];
    }});
    if (cfg.hostile === "event") result.detail = detail;
    else win.reachAroundMinted = detail;
    result.reads = reads;
  }
  if (cfg.polluted) vm.runInContext(
    'Object.prototype.toJSON = function () { return "polluted"; }', sandbox);
  if (cfg.powClient) vm.runInContext(fs.readFileSync(cfg.powClient, "utf8"), sandbox);
  vm.runInContext(fs.readFileSync(process.argv[2], "utf8"), sandbox);
  if (cfg.secondScript)
    vm.runInContext(fs.readFileSync(cfg.secondScript, "utf8"), sandbox);
  for (const step of cfg.steps) {
    if (step === "flush") await tick();
    else if (step === "timers" || step.startsWith("timers:")) {
      // "timers:N" runs only the timers that wait N ms or less; "timers" runs all.
      const limit = step === "timers" ? Infinity : Number(step.slice(7));
      const all = timers.splice(0).sort((a, b) => a.ms - b.ms);
      for (const t of all) {
        if (t.ms <= limit) t.fn(); else timers.push(t);
      }
      await tick();
    } else if (step === "click") {
      const ev = { target: node, preventDefault: () => { result.prevented = true; } };
      result.clickReturn = String(clickHandler(ev));
      result.captured.push(pingAttr);  // what the browser would ping, taken right now
    } else if (step === "auxclick") {
      for (const fn of [...(listeners.auxclick || [])]) fn({ target: node });
      result.captured.push(pingAttr);
    } else if (step === "interact") {
      for (const n of ["pointerover", "focusin"]) {
        for (const fn of [...(listeners[n] || [])]) fn({ type: n });
      }
    } else if (step === "verified") {
      win.reachAroundBeacon = { state: "verified", token: cfg.response };
      for (const fn of [...(listeners["reach-around:beacon"] || [])]) {
        fn({ detail: win.reachAroundBeacon });
      }
    } else if (step === "resolveAgain") {
      if (pendingAgain) pendingAgain();
      pendingAgain = null;
      await tick();
    } else if (step === "minted") {
      doc.dispatchEvent({type: "reach-around:minted", detail: result.detail});
      delete result.detail;
    } else if (step === "solve") {
      workers[0].onmessage({data: {solution: "123"}});
      await tick();
    } else if (step === "pagehide") {
      for (const fn of [...(listeners.pagehide || [])]) fn();
    }
    else if (step === "gpc") nav.globalPrivacyControl = true;
    else if (step === "advance") {
      const later = () => Date.now() + cfg.advanceMs;
      sandbox.Date = Object.assign(function () {}, { now: later });
    }
  }
  if (cfg.polluted) vm.runInContext('delete Object.prototype.toJSON', sandbox);
  result.policyCount = policyCount;
  result.policyChecks = policyRules ? [attrs["data-pow-worker"], "/static/other.js",
    "https://other.test/static/pow-worker.12345678901234567890.js",
    "javascript:alert(1)", "data:text/javascript,1"].map(value => {
    try { return policyRules.createScriptURL(value); } catch (_) { return null; }
  }) : [];
  result.pendingTimers = timers.length;
  result.beaconListeners = (listeners["reach-around:beacon"] || []).length;
  result.workers = workers.map(w => ({
    url: w.url, message: w.message, terminated: !!w.terminated
  }));
  result.storage = storage;
  result.pingNow = pingAttr;
  result.aborted = signals.map((s) => (s ? s.aborted : null));
  // Token-bearing globals left behind (not read for the hostile probes).
  result.windowDump = cfg.hostile ? "" : JSON.stringify({
    minted: win.reachAroundMinted, beacon: win.reachAroundBeacon, spare: win.__raBeacon,
  });
  result.logs = logs;
  process.stdout.write(JSON.stringify(result));
})().catch((e) => { process.stderr.write(String(e && e.stack)); process.exit(1); });
"""


def _node() -> str | None:
    found = shutil.which("node")
    if found is None and os.environ.get("CI"):
        pytest.fail("node is required in CI for the token script tests")
    return found


def _run(script: str, tmp_path: Path, **over: Any) -> dict[str, Any]:
    node = _node()
    if node is None:
        pytest.skip("node is not installed; the browser-side logic was not run")
    cfg: dict[str, Any] = {
        "script": script.removesuffix(".js"),
        "tokenRoute": "/e/t",
        "fetch": "ok",
        "token": TOKEN,
        "steps": ["flush", "timers", "click"],
        "native": False,
        "idle": True,
        "landing": None,
        "dnt": None,
        "gpc": False,
    }
    cfg.update(over)
    if cfg.get("botCheck") in {"pow", "both"} and not cfg.get("hostile"):
        client = tmp_path / "pow-client.js"
        client.write_text(_script("pow-client.js"), encoding="utf-8")
        cfg["powClient"] = str(client)
    if cfg.get("bothScripts"):
        other = "view.js" if script == "click.js" else "click.js"
        second = tmp_path / other
        second.write_text(_script(other), encoding="utf-8")
        cfg["secondScript"] = str(second)
    path = tmp_path / script
    path.write_text(_script(script), encoding="utf-8")
    driver = tmp_path / "driver.js"
    driver.write_text(DRIVER, encoding="utf-8")
    done = subprocess.run(  # noqa: S603 - fixed argv: node, a staged driver and a copy of our script
        [node, str(driver), str(path), json.dumps(cfg)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        env={"PATH": os.environ.get("PATH", ""), "NODE_OPTIONS": ""},
    )
    assert done.returncode == 0, done.stdout + done.stderr
    return cast("dict[str, Any]", json.loads(done.stdout))


# ------------------------------------------------------------------ click.js


def test_click_without_the_attribute_never_asks_for_a_token(tmp_path: Path) -> None:
    out = _run("click.js", tmp_path, tokenRoute=None, landing="home")
    assert out["fetches"] == []
    assert out["sent"] == ["/e/c/twitch?l=home"]


def test_click_asks_once_and_sends_the_token_after_the_labels(tmp_path: Path) -> None:
    out = _run("click.js", tmp_path, landing="home", search="?s=Bio")
    # The idle ask only: nothing is minted during the navigation the click starts.
    assert [f["url"] for f in out["fetches"]] == ["/e/t"]
    assert out["fetches"][0]["opts"]["method"] == "POST"
    assert out["fetches"][0]["opts"] == {
        "method": "POST",
        "credentials": "omit",
        "cache": "no-store",
    }
    assert out["sent"] == [f"/e/c/twitch?s=bio&l=home&t={TOKEN}"]


def test_click_token_on_the_native_ping_path(tmp_path: Path) -> None:
    out = _run("click.js", tmp_path, native=True)
    assert out["ping"] == f"/e/c/twitch?t={TOKEN}"
    assert out["sent"] == []


def test_click_with_a_token_wait_never_delays_or_blocks_the_link(
    tmp_path: Path,
) -> None:
    # The token request never answers; the click is handled at once, without a token.
    out = _run("click.js", tmp_path, fetch="hang", steps=["click"])
    assert out["sent"] == ["/e/c/twitch"]
    assert out["prevented"] is False
    assert out["clickReturn"] == "undefined"
    assert len(out["fetches"]) <= 1


@pytest.mark.parametrize(
    "mode",
    [
        "reject",
        "throw",
        "status500",
        "badjson",
        "badtoken",
        "longtoken",
        "nottl",
        "shortttl",
        "notstring",
        "none",
    ],
)
def test_click_survives_a_failed_token_request(tmp_path: Path, mode: str) -> None:
    out = _run("click.js", tmp_path, fetch=mode)
    assert out["sent"] == ["/e/c/twitch"]
    assert out["prevented"] is False


@pytest.mark.parametrize(
    ("label", "over"),
    [
        ("global privacy control", {"gpc": True}),
        ("do not track 1", {"dnt": "1"}),
        ("do not track yes", {"dnt": " YES "}),
        ("do not track true", {"dnt": "true"}),
    ],
)
def test_click_does_not_mint_or_attach_a_token_under_an_opt_out(
    tmp_path: Path, label: str, over: dict[str, Any]
) -> None:
    # Only the token is judged here: no mint request and no `t=` anywhere a click
    # could carry one (the beacon URL and the native ping attribute). Whether the
    # click itself is sent under these signals is the click opt-out change's (#609),
    # so this test neither requires nor forbids a tokenless click.
    for native in (False, True):
        out = _run("click.js", tmp_path, native=native, **over)
        assert out["fetches"] == [], label
        assert "t=" not in "".join(out["sent"]), label
        assert "t=" not in (out["ping"] or ""), label


def test_click_attaches_no_token_if_the_opt_out_arrives_later(tmp_path: Path) -> None:
    out = _run("click.js", tmp_path, steps=["flush", "timers", "gpc", "click"])
    assert len(out["fetches"]) == 1  # the signal came after the request was made
    assert "t=" not in "".join(out["sent"])
    assert "t=" not in (out["ping"] or "")


def test_click_does_not_send_an_expired_token(tmp_path: Path) -> None:
    out = _run(
        "click.js",
        tmp_path,
        steps=["flush", "timers", "advance", "click"],
        advanceMs=900_000,
    )
    assert "t=" not in "".join(out["sent"])


def test_click_asks_on_first_interaction_when_nothing_ran_while_idle(
    tmp_path: Path,
) -> None:
    out = _run("click.js", tmp_path, idle=False, steps=["interact", "flush", "click"])
    assert len(out["fetches"]) == 1  # the first sign of a visit asked
    assert out["sent"][0].endswith(f"t={TOKEN}")


def test_click_attribute_value_other_than_the_one_route_is_ignored(
    tmp_path: Path,
) -> None:
    for value in (
        "/e/x",
        "https://other.example.test/e/t",
        "//other.example.test/e/t",
        "",
    ):
        out = _run("click.js", tmp_path, tokenRoute=value)
        assert out["fetches"] == [], value


# ------------------------------------------------------------------- view.js


def test_view_without_the_attribute_is_unchanged(tmp_path: Path) -> None:
    out = _run("view.js", tmp_path, tokenRoute=None, steps=["flush"])
    assert out["fetches"] == []
    assert out["sent"] == ["/e/v/home"]


def test_view_sends_the_token_in_the_url_after_one_request(tmp_path: Path) -> None:
    out = _run("view.js", tmp_path, steps=["flush"])
    # One mint for the view beacon; no spare is minted after the terminal send.
    assert [f["url"] for f in out["fetches"]] == ["/e/t"]
    assert out["sent"] == [f"/e/v/home?t={TOKEN}"]


def test_view_waits_at_most_1500_ms_for_the_token(tmp_path: Path) -> None:
    # Nothing is sent while a shorter timer fires, and the beacon goes at the cap.
    early = _run("view.js", tmp_path, fetch="hang", steps=["flush", "timers:1499"])
    assert early["sent"] == []
    at_cap = _run(
        "view.js", tmp_path, fetch="hang", steps=["flush", "timers:1499", "timers:1500"]
    )
    assert at_cap["sent"] == ["/e/v/home"]


def test_click_retries_a_failed_token_request_at_most_once_a_minute(
    tmp_path: Path,
) -> None:
    out = _run(
        "click.js",
        tmp_path,
        fetch="reject",
        steps=["flush", "timers", "click", "flush", "click", "flush", "click"],
    )
    assert len(out["fetches"]) == 1  # the idle ask; no click started another
    assert out["sent"] == ["/e/c/twitch"] * 3
    # After the minute has passed a click may ask again.
    later = _run(
        "click.js",
        tmp_path,
        fetch="reject",
        steps=["flush", "timers", "click", "flush", "advance", "interact", "click"],
        advanceMs=61_000,
    )
    assert len(later["fetches"]) == 2


def test_view_still_sends_once_when_the_token_request_hangs(tmp_path: Path) -> None:
    out = _run(
        "view.js", tmp_path, fetch="hang", steps=["flush", "timers", "flush", "timers"]
    )
    assert out["sent"] == ["/e/v/home"]


@pytest.mark.parametrize(
    "mode",
    [
        "reject",
        "throw",
        "status500",
        "badjson",
        "badtoken",
        "longtoken",
        "nottl",
        "none",
    ],
)
def test_view_still_sends_when_the_token_request_fails(
    tmp_path: Path, mode: str
) -> None:
    out = _run("view.js", tmp_path, fetch=mode, steps=["flush", "timers", "flush"])
    assert out["sent"] == ["/e/v/home"]


@pytest.mark.parametrize(
    "over", [{"gpc": True}, {"dnt": "1"}, {"dnt": "yes"}, {"dnt": "true"}]
)
def test_view_sends_and_asks_for_nothing_under_an_opt_out(
    tmp_path: Path, over: dict[str, Any]
) -> None:
    out = _run("view.js", tmp_path, steps=["flush", "timers", "flush"], **over)
    assert out["fetches"] == []
    assert out["sent"] == []


def test_view_sends_nothing_if_the_opt_out_arrives_while_it_waits(
    tmp_path: Path,
) -> None:
    out = _run("view.js", tmp_path, fetch="hang", steps=["gpc", "timers", "flush"])
    assert out["sent"] == []


def test_view_sends_exactly_once(tmp_path: Path) -> None:
    out = _run("view.js", tmp_path, steps=["flush", "timers", "flush", "timers"])
    assert len(out["sent"]) == 1


# --------------------------------------------- one token per event (#1197)


def _tokens(urls: list[str]) -> list[str]:
    return [u.split("t=")[1].split("&")[0] for u in urls if "t=" in u]


def test_view_and_click_never_share_a_token(tmp_path: Path) -> None:
    out = _run(
        "view.js",
        tmp_path,
        bothScripts=True,
        unique=True,
        steps=["flush", "timers:0", "flush", "click", "flush"],
    )
    assert len(out["sent"]) == 2
    tokens = _tokens(out["sent"])
    assert len(tokens) == 2 and len(set(tokens)) == 2


def test_two_clicks_never_reuse_a_token(tmp_path: Path) -> None:
    out = _run(
        "click.js",
        tmp_path,
        unique=True,
        steps=["flush", "timers", "click", "flush", "interact", "flush"]
        + ["click", "flush", "interact", "flush", "click", "flush"],
    )
    assert len(out["sent"]) == 3
    tokens = _tokens(out["sent"])
    assert len(tokens) == 3 and len(set(tokens)) == 3


def test_a_click_right_after_a_click_goes_without_rather_than_reusing(
    tmp_path: Path,
) -> None:
    # The next spare has not arrived: the second click is tokenless, never a repeat.
    out = _run(
        "click.js", tmp_path, unique=True, steps=["flush", "timers", "click", "click"]
    )
    assert len(out["sent"]) == 2
    assert len(_tokens(out["sent"])) == 1
    assert out["prevented"] is False


def test_a_token_is_taken_out_of_memory_when_used(tmp_path: Path) -> None:
    # The mint answers once, then fails: the one token goes to the first click only.
    out = _run(
        "click.js",
        tmp_path,
        unique=True,
        steps=["flush", "timers", "click", "click", "flush", "click"],
    )
    tokens = _tokens(out["sent"])
    assert len(tokens) == len(set(tokens))


def test_view_beacon_takes_a_ready_spare_without_waiting(tmp_path: Path) -> None:
    # The click script asked while idle; the view beacon then uses that spare at once.
    out = _run(
        "view.js",
        tmp_path,
        bothScripts=True,
        unique=True,
        idle=True,
        steps=["flush"],
    )
    assert len(_tokens(out["sent"])) == 1
    assert len(out["sent"]) == 1


def test_failed_mints_never_loop_across_many_events(tmp_path: Path) -> None:
    out = _run(
        "click.js",
        tmp_path,
        fetch="reject",
        steps=["flush", "timers"] + ["click", "flush"] * 12,
    )
    assert len(out["fetches"]) == 1  # one try, then a minute of quiet
    assert out["sent"] == ["/e/c/twitch"] * 12
    assert "t=" not in "".join(out["sent"])


def test_failed_mint_for_view_then_click_sends_no_token_and_blocks_nothing(
    tmp_path: Path,
) -> None:
    out = _run(
        "view.js",
        tmp_path,
        bothScripts=True,
        fetch="reject",
        steps=["flush", "timers", "flush", "click", "flush", "click"],
    )
    assert out["sent"] == ["/e/v/home", "/e/c/twitch", "/e/c/twitch"]
    assert out["prevented"] is False
    assert len(out["fetches"]) == 1


def test_click_never_waits_for_a_slow_mint(tmp_path: Path) -> None:
    # Decision (#1197): the click handler is synchronous. It uses the spare if one is
    # ready and otherwise goes tokenless at once, so navigation is never delayed.
    out = _run("click.js", tmp_path, fetch="hang", steps=["flush", "timers", "click"])
    assert out["sent"] == ["/e/c/twitch"]
    assert out["clickReturn"] == "undefined"
    assert out["prevented"] is False
    assert out["pendingTimers"] <= 1  # only the mint time limit


def test_pow_failure_for_a_second_event_goes_without_and_does_not_loop(
    tmp_path: Path,
) -> None:
    out = _run(
        "view.js",
        tmp_path,
        botCheck="pow",
        bothScripts=True,
        unique=True,
        worker="hang",
        steps=["flush", "timers:0", "flush", "timers", "click", "click", "flush"],
    )
    assert all("t=" not in u for u in out["sent"])
    assert len(out["fetches"]) <= 3


# --------------------------- round 1 of the review of #1197 (ping, refill, globals)


def test_native_ping_is_overwritten_on_every_click_never_left_with_a_token(
    tmp_path: Path,
) -> None:
    # Two consecutive native clicks, the second with no spare ready: the second
    # must not carry the first click's consumed token.
    out = _run(
        "click.js",
        tmp_path,
        native=True,
        unique=True,
        steps=["flush", "timers", "click", "click"],
    )
    first, second = out["captured"]
    assert first is not None and "t=" in first
    assert second is not None and "t=" not in second


def test_native_ping_is_restored_tokenless_after_the_browser_took_it(
    tmp_path: Path,
) -> None:
    out = _run(
        "click.js",
        tmp_path,
        native=True,
        unique=True,
        steps=["flush", "timers", "click", "timers:0", "auxclick"],
    )
    assert "t=" in out["captured"][0]
    assert out["captured"][1] == "/e/c/twitch"  # middle click, context menu
    assert out["pingNow"] == "/e/c/twitch"


def test_native_clicks_each_carry_their_own_token_or_none(tmp_path: Path) -> None:
    out = _run(
        "click.js",
        tmp_path,
        native=True,
        unique=True,
        steps=["flush", "timers", "click", "timers:0", "interact", "flush"]
        + ["click", "timers:0", "auxclick"],
    )
    tokens = _tokens(out["captured"])
    assert len(tokens) == 2 and len(set(tokens)) == 2
    assert "t=" not in out["captured"][2]


def test_a_view_only_page_mints_once_per_event(tmp_path: Path) -> None:
    out = _run("view.js", tmp_path, unique=True, steps=["flush", "timers", "flush"])
    assert len(out["sent"]) == 1
    assert [f["url"] for f in out["fetches"]] == ["/e/t"]  # no spare minted after it
    # A later sign of life may refill, once, and no more than one spare is held.
    more = _run(
        "view.js",
        tmp_path,
        unique=True,
        steps=["flush", "interact", "flush", "interact", "flush"],
    )
    assert len(more["fetches"]) <= 2


def test_a_click_does_not_mint_during_the_navigation(tmp_path: Path) -> None:
    out = _run(
        "click.js",
        tmp_path,
        unique=True,
        steps=["flush", "timers", "click", "flush", "timers", "flush"],
    )
    assert len(out["fetches"]) == 1  # the idle spare only, none after the click
    # The next pointer or focus interaction refills, once.
    again = _run(
        "click.js",
        tmp_path,
        unique=True,
        steps=["flush", "timers", "click", "flush", "interact", "flush", "interact"],
    )
    assert len(again["fetches"]) == 2


def test_pow_mints_at_most_once_per_event_plus_one_spare(tmp_path: Path) -> None:
    out = _run(
        "view.js",
        tmp_path,
        botCheck="pow",
        bothScripts=True,
        unique=True,
        steps=["flush", "timers:0", "flush", "click", "flush", "timers", "flush"],
    )
    urls = [f["url"] for f in out["fetches"]]
    assert urls.count("/e/t") <= 2 + 1 and urls.count("/e/p") <= urls.count("/e/t") + 1


@pytest.mark.parametrize("mode", ["pow", "both"])
def test_a_consumed_token_is_not_left_in_any_global(tmp_path: Path, mode: str) -> None:
    out = _run(
        "view.js",
        tmp_path,
        botCheck=mode,
        bothScripts=True,
        unique=True,
        result={"state": "verified", "token": "turnstile-response"},
        steps=["flush", "timers:0", "flush", "click", "flush"],
    )
    for token in _tokens(out["sent"]):
        assert token not in out["windowDump"]
    if mode == "both":  # the Turnstile response is only used by the both mode
        assert "turnstile-response" not in out["windowDump"]


def test_a_failed_proof_result_is_not_left_in_a_global(tmp_path: Path) -> None:
    out = _run(
        "view.js",
        tmp_path,
        botCheck="both",
        result={"state": "verified", "token": "turnstile-response"},
        worker="fail",
        steps=["flush", "timers:0", "flush"],
    )
    assert "turnstile-response" not in out["windowDump"]


# ------------------------------ round 2 of the review of #1197 (restore, hung mints)


def test_two_synchronous_native_clicks_leave_a_tokenless_ping(tmp_path: Path) -> None:
    out = _run(
        "click.js",
        tmp_path,
        native=True,
        unique=True,
        steps=["flush", "timers", "click", "click", "timers:0", "auxclick"],
    )
    assert "t=" in out["captured"][0]
    assert out["pingNow"] == "/e/c/twitch"
    assert out["captured"][2] == "/e/c/twitch"


def test_a_pending_restore_never_readds_a_stripped_ping(tmp_path: Path) -> None:
    out = _run(
        "click.js",
        tmp_path,
        native=True,
        unique=True,
        steps=["flush", "timers", "click", "gpc", "auxclick", "timers:0"],
    )
    assert out["pingNow"] is None


def test_a_pending_restore_strips_the_ping_if_opted_out_meanwhile(
    tmp_path: Path,
) -> None:
    out = _run(
        "click.js",
        tmp_path,
        native=True,
        unique=True,
        steps=["flush", "timers", "click", "gpc", "timers:0"],
    )
    assert out["pingNow"] is None


def _second_mint_only(out: dict[str, Any], path: str = "/e/t") -> None:
    assert [f["url"] for f in out["fetches"]].count(path) == 2


def test_a_hung_mint_times_out_and_one_later_interaction_tries_once(
    tmp_path: Path,
) -> None:
    steps = ["flush", "timers", "timers", "flush", "advance", "interact", "flush"]
    steps += ["interact"]
    out = _run(
        "click.js", tmp_path, fetch="hang", advanceMs=61_000, steps=steps, unique=True
    )
    _second_mint_only(out)
    assert out["aborted"][0] is True  # the hung request was cancelled
    # Inside the minute of quiet no second attempt is made.
    early = _run(
        "click.js",
        tmp_path,
        fetch="hang",
        steps=["flush", "timers", "timers", "flush", "interact", "flush"],
    )
    assert len(early["fetches"]) == 1


def test_a_hung_view_mint_does_not_block_a_later_click_mint(tmp_path: Path) -> None:
    out = _run(
        "view.js",
        tmp_path,
        bothScripts=True,
        fetch="hang",
        advanceMs=61_000,
        steps=["flush", "timers", "timers", "flush", "advance", "interact", "flush"],
    )
    assert out["sent"] == ["/e/v/home"]
    _second_mint_only(out)


def test_a_hung_challenge_fetch_lets_the_next_event_start_a_new_round(
    tmp_path: Path,
) -> None:
    out = _run(
        "view.js",
        tmp_path,
        botCheck="pow",
        bothScripts=True,
        powHang=True,
        advanceMs=61_000,
        steps=["flush", "timers", "timers", "flush", "advance", "interact", "flush"],
    )
    _second_mint_only(out, "/e/p")
    assert out["pendingTimers"] <= 2


def test_a_hung_proof_mint_fetch_lets_the_next_event_start_a_new_round(
    tmp_path: Path,
) -> None:
    out = _run(
        "view.js",
        tmp_path,
        botCheck="pow",
        bothScripts=True,
        fetch="hang",
        advanceMs=61_000,
        steps=["flush", "timers:0", "flush", "timers", "timers", "flush"]
        + ["advance", "interact", "flush"],
    )
    urls = [f["url"] for f in out["fetches"]]
    assert urls.count("/e/p") == 2 and urls.count("/e/t") >= 2


# ----------------------------------------------------------------- the build


def make_config(**analytics: Any) -> SiteConfig:
    data: dict[str, Any] = {
        "version": 1,
        "creator": {"name": "Example Creator"},
        "tabs": [
            {
                "id": "start",
                "title": "Start",
                "blocks": [
                    {"id": "one", "title": "One", "url": "https://example.com/1"}
                ],
            },
            {
                "id": "more",
                "title": "More",
                "blocks": [
                    {"id": "two", "title": "Two", "url": "https://example.com/2"}
                ],
            },
        ],
        "features": {"click_tracking": True},
        "analytics": {"page_views": True, **analytics},
    }
    return SiteConfig.model_validate(data)


def _build(tmp: Path, **analytics: Any) -> Path:
    build_site(make_config(**analytics), tmp, today=date(2027, 3, 10))
    return tmp


def test_the_attribute_is_off_by_default_and_the_pages_are_byte_identical(
    tmp_path: Path,
) -> None:
    default = _build(tmp_path / "default")
    explicit = _build(tmp_path / "explicit", beacon_token=False)
    pages = sorted(default.rglob("*"))
    assert [p for p in pages if p.is_file()]
    for path in pages:
        if path.is_file():
            assert (
                path.read_bytes() == (explicit / path.relative_to(default)).read_bytes()
            )
            if path.suffix == ".html":
                assert "data-token-route" not in path.read_text()


def test_on_puts_the_attribute_on_tab_pages_only(tmp_path: Path) -> None:
    out = _build(tmp_path, beacon_token=True)
    assert 'data-token-route="/e/t"' in (out / "index.html").read_text()
    assert 'data-token-route="/e/t"' in (out / "more" / "index.html").read_text()
    assert "data-token-route" not in (out / "privacy" / "index.html").read_text()


def test_the_content_security_policy_is_unchanged_by_the_token(tmp_path: Path) -> None:
    off = _build(tmp_path / "off")
    on = _build(tmp_path / "on", beacon_token=True)
    assert (off / "_headers").read_bytes() == (on / "_headers").read_bytes()


@pytest.mark.parametrize("bad", ["yes", "true", 1, 0, None, "false"])
def test_the_flag_must_be_a_real_boolean(bad: Any) -> None:
    with pytest.raises(ValidationError):
        make_config(beacon_token=bad)


# The other two page renderers pass the flag too: a single-page sections layout
# and the smart stack.


def _raw_with_token(**top: Any) -> dict[str, Any]:
    cfg = make_config(beacon_token=True).model_dump(mode="json")
    cfg.update(top)
    return cfg


@pytest.mark.parametrize("on", [False, True])
def test_the_sections_layout_carries_the_attribute_only_when_on(
    tmp_path: Path, on: bool
) -> None:
    raw = _raw_with_token(page_layout="sections")
    raw["analytics"]["beacon_token"] = on
    build_site(SiteConfig.model_validate(raw), tmp_path, today=date(2027, 3, 10))
    home = (tmp_path / "index.html").read_text(encoding="utf-8")
    assert ("data-token-route" in home) is on
    assert (
        "data-token-route" in (tmp_path / "privacy" / "index.html").read_text()
    ) is False


@pytest.mark.parametrize("on", [False, True])
def test_the_smart_stack_carries_the_attribute_only_when_on(
    tmp_path: Path, on: bool
) -> None:
    from test_smart_stack import raw as stack_raw  # the layout's own fixture

    cfg = stack_raw()
    cfg["analytics"] = {"page_views": True, "beacon_token": on}
    build_site(SiteConfig.model_validate(cfg), tmp_path, today=date(2027, 3, 10))
    home = (tmp_path / "index.html").read_text(encoding="utf-8")
    assert ("data-token-route" in home) is on


@pytest.mark.parametrize("script", ["click.js", "view.js"])
def test_turnstile_mint_waits_and_forwards_verified_response(
    tmp_path: Path, script: str
) -> None:
    out = _run(
        script,
        tmp_path,
        botCheck=True,
        response="valid.response",
        steps=["timers:1500", "verified", "flush"],
    )
    assert len(out["fetches"]) == 1
    opts = out["fetches"][0]["opts"]
    assert out["fetches"][0]["url"] == "/e/t"
    assert opts["method"] == "POST"
    assert opts["credentials"] == "omit"
    assert opts["cache"] == "no-store"
    assert out["storage"] == []
    assert out["logs"] == []
    assert out["beaconListeners"] == 0
    assert out["pendingTimers"] == 0
    assert opts["headers"] == {"Content-Type": "application/json"}
    assert json.loads(opts["body"]) == {"cf_turnstile_response": "valid.response"}
    other = {
        **out,
        "fetches": [
            {
                "url": out["fetches"][0]["url"],
                "opts": {k: v for k, v in opts.items() if k != "body"},
            }
        ],
    }
    assert "valid.response" not in json.dumps(other)


@pytest.mark.parametrize("script", ["click.js", "view.js"])
@pytest.mark.parametrize(
    "result",
    [
        None,
        {"state": "unverified"},
        {"state": "verified", "token": ""},
        {"state": "verified", "token": "x" * 2049},
        {"state": "verified", "token": "bad\n"},
        {"state": "verified", "token": "é"},
    ],
)
def test_turnstile_never_mints_without_valid_response(
    tmp_path: Path, script: str, result: Any
) -> None:
    out = _run(
        script,
        tmp_path,
        botCheck=True,
        result=result,
        steps=["timers", "timers", "flush"],
    )
    assert out["fetches"] == []


@pytest.mark.parametrize("script", ["click.js", "view.js"])
@pytest.mark.parametrize("over", [{"gpc": True}, {"dnt": "1"}])
def test_turnstile_opt_out_never_mints(
    tmp_path: Path, script: str, over: dict[str, Any]
) -> None:
    out = _run(
        script,
        tmp_path,
        botCheck=True,
        result={"state": "verified", "token": "valid"},
        steps=["flush", "timers"],
        **over,
    )
    assert out["fetches"] == []
    assert out["beaconListeners"] == 0
    assert out["pendingTimers"] == 0


@pytest.mark.parametrize("script", ["click.js", "view.js"])
def test_turnstile_repeated_events_mint_once(tmp_path: Path, script: str) -> None:
    out = _run(
        script,
        tmp_path,
        botCheck=True,
        response="valid.response",
        steps=["timers:1500", "verified", "verified", "flush"],
    )
    assert len(out["fetches"]) == 1
    assert out["beaconListeners"] == 0
    assert out["pendingTimers"] == 0


@pytest.mark.parametrize("script", ["click.js", "view.js"])
def test_turnstile_timeout_cleans_up(tmp_path: Path, script: str) -> None:
    out = _run(
        script, tmp_path, botCheck=True, steps=["timers:1500", "timers", "flush"]
    )
    assert out["fetches"] == []
    assert out["beaconListeners"] == 0
    assert out["pendingTimers"] == 0


@pytest.mark.parametrize("mode", ["none", "turnstile", "pow", "both"])
def test_bot_check_build_marks_pages_and_gates_frame(tmp_path: Path, mode: str) -> None:
    analytics: dict[str, Any] = {"beacon_token": True, "bot_check": mode}
    if mode in {"turnstile", "both"}:
        analytics["turnstile_site_key"] = "1x00000000000000000000AA"
    out = _build(tmp_path, **analytics)
    page = (out / "index.html").read_text()
    if mode == "none":
        assert "data-bot-check" not in page
    else:
        assert f'data-bot-check="{mode}"' in page
    client = asset(out, "static/pow-client.js")
    assert (client in page) is (mode in {"pow", "both"})
    worker = asset(out, "static/pow-worker.js")
    assert (worker in page) is (mode in {"pow", "both"})
    assert (out / "e-frame" / "index.html").exists() is (mode in {"turnstile", "both"})
    assert bool(list((out / "static").glob("beacon.*.js"))) is (
        mode in {"turnstile", "both"}
    )


@pytest.mark.parametrize("script", ["click.js", "view.js"])
@pytest.mark.parametrize("mode", ["unexpected"])
def test_other_modes_mint_without_waiting_for_turnstile(
    tmp_path: Path, script: str, mode: str
) -> None:
    out = _run(
        script, tmp_path, botCheck=mode, landing="home", steps=["timers:0", "flush"]
    )
    assert len(out["fetches"]) >= 1
    assert all("body" not in f["opts"] for f in out["fetches"])
    assert out["beaconListeners"] == 0


@pytest.mark.parametrize("script", ["click.js", "view.js"])
def test_turnstile_late_result_and_late_opt_out_do_not_mint(
    tmp_path: Path, script: str
) -> None:
    for steps in (["timers", "timers", "verified"], ["timers:1500", "gpc", "verified"]):
        out = _run(script, tmp_path, botCheck=True, response="valid", steps=steps)
        assert out["fetches"] == []


@pytest.mark.parametrize("script", ["click.js", "view.js"])
def test_turnstile_already_verified_response_is_forwarded(
    tmp_path: Path, script: str
) -> None:
    out = _run(
        script,
        tmp_path,
        botCheck=True,
        result={"state": "verified", "token": "x" * 2048},
        steps=["timers:1500", "flush"],
    )
    assert (
        json.loads(out["fetches"][0]["opts"]["body"])["cf_turnstile_response"]
        == "x" * 2048
    )


def test_pow_worker_logic() -> None:
    # Part of #783. Run the worker in an isolated Node context.
    node = _node()
    if node is None:
        pytest.skip("node is not installed; the worker logic was not run")
    root = Path(__file__).resolve().parents[2]
    done = subprocess.run(  # noqa: S603 - fixed executable and repository paths
        [
            node,
            str(root / "tests/site/pow_worker_logic.mjs"),
            str(root / "src/reach_around/site/static/pow-worker.js"),
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        env={"PATH": os.environ.get("PATH", ""), "NODE_OPTIONS": ""},
    )
    assert done.returncode == 0, done.stdout + done.stderr


def test_pow_worker_is_fingerprinted_and_not_loaded(tmp_path: Path) -> None:
    # Part of #783. The worker ships before any page starts it.
    out = _build(tmp_path)
    from assetpaths import asset

    name = asset(out, "static/pow-worker.js")
    assert (out / name).read_text() == _script("pow-worker.js")
    assert "pow-worker" not in (out / "index.html").read_text()


@pytest.mark.parametrize("mode", ["pow", "both"])
def test_pow_challenge_and_mint(tmp_path: Path, mode: str) -> None:
    out = _run(
        "click.js",
        tmp_path,
        botCheck=mode,
        bothScripts=True,
        result={"state": "verified", "token": "turnstile"},
        steps=["timers:0", "flush"],
    )
    assert [f["url"] for f in out["fetches"]][:2] == ["/e/p", "/e/t"]
    expected = {"pow_challenge": "proof", "pow_solution": "123"}
    if mode == "both":
        expected["cf_turnstile_response"] = "turnstile"
    assert json.loads(out["fetches"][1]["opts"]["body"]) == expected
    assert out["workers"][0]["terminated"]
    assert out["workers"][0]["message"] == {
        "token": "proof",
        "deadlineMs": 500,
        "maxAttempts": 1000000,
    }
    assert out["storage"] == []


@pytest.mark.parametrize("failure", ["fail", "hang", "throw", "missing", "nocrypto"])
def test_pow_worker_failure(tmp_path: Path, failure: str) -> None:
    out = _run(
        "click.js",
        tmp_path,
        botCheck="pow",
        worker=failure,
        steps=["timers:0", "flush", "timers:1000", "flush"],
    )
    assert all(f["url"] != "/e/t" for f in out["fetches"])


@pytest.mark.parametrize(
    "challenge",
    [
        {},
        {"t": ""},
        {"t": "x\n"},
        {"t": "a" * 601},
        {"t": "proof"},
        {"t": "proof", "ttl": 0},
    ],
)
def test_pow_rejects_bad_challenge(tmp_path: Path, challenge: dict[str, Any]) -> None:
    out = _run(
        "click.js",
        tmp_path,
        botCheck="pow",
        challenge=challenge,
        steps=["timers:0", "flush"],
    )
    assert [f["url"] for f in out["fetches"]] == ["/e/p"]
    assert out["workers"] == []


def test_pow_pagehide_terminates_worker(tmp_path: Path) -> None:
    out = _run(
        "click.js",
        tmp_path,
        botCheck="pow",
        worker="hang",
        steps=["timers:0", "flush", "pagehide", "flush"],
    )
    assert out["workers"][0]["terminated"]
    assert [f["url"] for f in out["fetches"]] == ["/e/p"]


def test_pow_late_opt_out(tmp_path: Path) -> None:
    out = _run(
        "click.js",
        tmp_path,
        botCheck="pow",
        worker="hang",
        steps=["timers:0", "flush", "gpc", "solve"],
    )
    assert [f["url"] for f in out["fetches"]] == ["/e/p"]
    assert out["storage"] == []


@pytest.mark.parametrize("script", ["click.js", "view.js"])
def test_pow_trusted_types(tmp_path: Path, script: str) -> None:
    out = _run(
        script,
        tmp_path,
        botCheck="pow",
        trustedTypes="enforced",
        bothScripts=True,
        steps=["timers:0", "flush"],
    )
    path = "/static/pow-worker.12345678901234567890.js"
    assert out["policyCount"] == 1  # one policy for every solve on the page
    assert out["policyChecks"] == [path, None, None, None, None]
    assert out["workers"][0]["url"] == {"value": path}
    assert any(f["url"] == "/e/t" for f in out["fetches"])


@pytest.mark.parametrize("script", ["click.js", "view.js"])
def test_pow_trusted_types_blocked_falls_back(tmp_path: Path, script: str) -> None:
    out = _run(
        script,
        tmp_path,
        botCheck="pow",
        trustedTypes="blocked",
        steps=["timers:0", "flush"],
    )
    assert out["policyCount"] == 1
    assert out["workers"] == []
    assert all(f["url"] != "/e/t" for f in out["fetches"])


@pytest.mark.parametrize("script", ["click.js", "view.js"])
def test_pow_without_trusted_types(tmp_path: Path, script: str) -> None:
    out = _run(script, tmp_path, botCheck="pow", steps=["timers:0", "flush"])
    assert out["workers"][0]["url"] == "/static/pow-worker.12345678901234567890.js"
    assert any(f["url"] == "/e/t" for f in out["fetches"])


@pytest.mark.parametrize("mode", ["pow", "both"])
@pytest.mark.parametrize("script", ["click.js", "view.js"])
@pytest.mark.parametrize("signal", ["gpc", "dnt", "windowDnt", "msDnt"])
@pytest.mark.parametrize("value", ["1", " YES ", "true"])
def test_pow_initial_privacy(
    tmp_path: Path, mode: str, script: str, signal: str, value: str
) -> None:
    out = _run(
        script,
        tmp_path,
        botCheck=mode,
        bothScripts=True,
        steps=["timers", "flush", "click"],
        **{signal: True if signal == "gpc" else value},
    )
    assert out["fetches"] == []
    assert out["workers"] == []


def test_pow_view_then_click_each_mint_their_own_token(tmp_path: Path) -> None:
    # Part of #1197. A token is single use: the click gets a second, freshly proved one.
    out = _run(
        "view.js",
        tmp_path,
        botCheck="pow",
        bothScripts=True,
        unique=True,
        steps=["flush", "timers:0", "flush", "interact", "flush", "click", "flush"],
    )
    urls = [f["url"] for f in out["fetches"]]
    assert urls.count("/e/t") >= 2
    assert urls.count("/e/p") >= 2  # a new challenge, solved again, for each mint
    assert len(out["workers"]) >= 2
    tokens = _tokens(out["sent"])
    assert len(out["sent"]) == 2 and len(tokens) == 2 and len(set(tokens)) == 2


@pytest.mark.parametrize("mode", ["turnstile", "both"])
def test_turnstile_modes_each_event_mints_with_its_own_response(
    tmp_path: Path, mode: str
) -> None:
    # Part of #1200. A Turnstile response works once, so the page asks the frame
    # for a fresh run before each further mint: every event gets its own token.
    out = _run(
        "view.js",
        tmp_path,
        botCheck=mode,
        bothScripts=True,
        unique=True,
        beaconAgain="fresh",
        result={"state": "verified", "token": "turnstile0"},
        steps=["flush", "timers:0", "flush", "interact", "flush", "click", "flush"],
    )
    tokens = _tokens(out["sent"])
    assert len(out["sent"]) == 2 and len(tokens) == 2 and len(set(tokens)) == 2
    bodies = [
        json.loads(f["opts"]["body"])["cf_turnstile_response"]
        for f in out["fetches"]
        if f["url"] == "/e/t"
    ]
    assert len(bodies) == 2 and len(set(bodies)) == 2  # never a response reused
    assert out["beaconAgainCalls"] == 1  # the first mint used the load-time run
    assert "turnstile" not in out["windowDump"].replace("spare", "")  # none left behind


@pytest.mark.parametrize("mode", ["turnstile", "both"])
def test_click_while_the_replacement_run_is_pending_goes_without_and_waits_for_nothing(
    tmp_path: Path, mode: str
) -> None:
    # Part of #1200, a pinning test (the behavior is as in #1199): a click that
    # arrives before the fresh Turnstile run and mint finish is sent at once,
    # without a token (unverified lane). Nothing is queued, no second run starts,
    # and the pending run later fills the spare for the next event.
    out = _run(
        "view.js",
        tmp_path,
        botCheck=mode,
        bothScripts=True,
        unique=True,
        beaconAgain="pending",
        result={"state": "verified", "token": "turnstile0"},
        steps=["flush", "timers:0", "flush", "interact", "flush", "click", "flush"],
    )
    assert len(out["sent"]) == 2 and len(_tokens(out["sent"])) == 1  # view only
    assert out["sent"][-1].startswith("/e/c/twitch") and "t=" not in out["sent"][-1]
    assert out["beaconAgainCalls"] == 1  # the click started nothing more
    assert len([f for f in out["fetches"] if f["url"] == "/e/t"]) == 1
    later = _run(
        "view.js",
        tmp_path,
        botCheck=mode,
        bothScripts=True,
        unique=True,
        beaconAgain="pending",
        result={"state": "verified", "token": "turnstile0"},
        steps=["flush", "timers:0", "flush", "interact", "flush", "click", "flush"]
        + ["resolveAgain", "flush", "click", "flush"],
    )
    tokens = _tokens(later["sent"])
    assert len(later["sent"]) == 3 and len(tokens) == 2 and len(set(tokens)) == 2
    assert later["beaconAgainCalls"] == 1


@pytest.mark.parametrize("mode", ["turnstile", "both"])
def test_turnstile_modes_without_a_fresh_run_go_without_and_never_loop(
    tmp_path: Path, mode: str
) -> None:
    # No frame helper (or one that never answers): a later event goes tokenless,
    # the wait is bounded, and nothing retries by itself.
    for again in (None, "silent"):
        out = _run(
            "view.js",
            tmp_path,
            botCheck=mode,
            bothScripts=True,
            unique=True,
            **({"beaconAgain": again} if again else {}),
            result={"state": "verified", "token": "turnstile0"},
            steps=["flush", "timers:0", "flush", "interact", "flush", "click"]
            + ["timers", "flush", "interact", "interact", "timers", "flush"],
        )
        assert len(_tokens(out["sent"])) <= 1
        assert out["beaconAgainCalls"] <= 1
        assert len([f for f in out["fetches"] if f["url"] == "/e/t"]) == 1


@pytest.mark.parametrize("script", ["click.js", "view.js"])
@pytest.mark.parametrize("mode", ["pow", "both"])
def test_minted_detail_is_read_once(tmp_path: Path, script: str, mode: str) -> None:
    out = _run(
        script,
        tmp_path,
        botCheck=mode,
        hostile=True,
        steps=["timers:0", "flush"] + (["click"] if script == "click.js" else []),
    )
    assert out["reads"] == {"state": 1, "token": 1, "ttl": 1}
    assert any("t=" + TOKEN in url for url in out["sent"])


@pytest.mark.parametrize("mode", ["pow", "both"])
def test_pow_mint_ignores_polluted_to_json(tmp_path: Path, mode: str) -> None:
    out = _run(
        "view.js",
        tmp_path,
        botCheck=mode,
        polluted=True,
        result={"state": "verified", "token": "turnstile"},
        steps=["flush"],
    )
    body = json.loads(
        next(f["opts"]["body"] for f in out["fetches"] if f["url"] == "/e/t")
    )
    assert body == (
        {"pow_challenge": "proof", "pow_solution": "123"}
        | ({"cf_turnstile_response": "turnstile"} if mode == "both" else {})
    )


@pytest.mark.parametrize("mode", ["pow", "both"])
@pytest.mark.parametrize("script", ["click.js", "view.js"])
@pytest.mark.parametrize(
    "body",
    [
        {},
        {"pow_challenge": "proof"},
        {"pow_solution": "123"},
        {"cf_turnstile_response": "turnstile"},
        {"pow_challenge": "proof", "pow_solution": "123"},
        {"pow_challenge": "proof", "pow_solution": "123", "extra": "x"},
    ],
)
def test_old_proof_body_cannot_mint(
    tmp_path: Path, mode: str, script: str, body: dict[str, str]
) -> None:
    out = _run(
        script,
        tmp_path,
        botCheck=mode,
        worker="hang",
        proofResult={"state": "verified", "body": body},
        steps=["timers:0", "flush"],
    )
    assert all(f["url"] != "/e/t" for f in out["fetches"])
    assert all("t=" not in url for url in out["sent"])


@pytest.mark.parametrize("script", ["click.js", "view.js"])
@pytest.mark.parametrize("mode", ["pow", "both"])
def test_minted_event_detail_is_read_once(
    tmp_path: Path, script: str, mode: str
) -> None:
    out = _run(
        script,
        tmp_path,
        botCheck=mode,
        hostile="event",
        steps=["timers:0", "minted", "flush"]
        + (["click"] if script == "click.js" else []),
    )
    assert out["reads"] == {"state": 1, "token": 1, "ttl": 1}
    assert any("t=" + TOKEN in url for url in out["sent"])
