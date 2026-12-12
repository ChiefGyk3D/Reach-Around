// SPDX-License-Identifier: Apache-2.0
// Page-view counting, only on sites that turn it on. One small form-encoded
// beacon per page load to a same-origin route; the server works out the rest.
//
// Sent: the referring site's host name, an allowlisted utm_source label, a
// short source label from the link's own `s` parameter, and one letter for the
// window width. Never sent: the page address, the referrer
// path or query, or anything else. Nothing is stored in the browser and this
// script reads no identifier. There is no fallback request: without
// navigator.sendBeacon it does nothing.
(function () {
  "use strict";

  if (typeof navigator.sendBeacon !== "function") {
    return;
  }
  // Global Privacy Control and Do Not Track: send nothing at all. Any of the
  // three Do Not Track properties set to "1", "yes" or "true" (any case, spaces
  // ignored) is an opt-out. Checked at start and again at send time, so a
  // signal that arrives while the page is prerendering or hidden still wins.
  // The check itself is in the shared block below.

  // --- beacon token (this block is identical in click.js and view.js; a test keeps them equal) ---
  // A short-lived signed token, in page memory only, added to the click ping or view beacon. Single use:
  // each event takes its own; one spare is minted ahead; with none ready an event goes without. Only
  // when data-token-route is set, never under GPC or Do Not Track; a failed mint waits a minute.
  function dntOn(value) {
    if (typeof value === "number") {
      value = String(value);
    }
    if (typeof value !== "string") {
      return false;
    }
    value = value.trim().toLowerCase();
    return value === "1" || value === "yes" || value === "true";
  }

  function optedOut() {
    return (
      navigator.globalPrivacyControl === true ||
      dntOn(navigator.doNotTrack) ||
      (typeof window === "object" && window !== null && dntOn(window.doNotTrack)) ||
      dntOn(navigator.msDoNotTrack)
    );
  }

  var MINT_ROUTE = "/e/t";
  var TOKEN_RE = /^b1\.[A-Za-z0-9_-]{1,200}\.[A-Za-z0-9_-]{1,100}$/;
  var RETRY_MS = 60000;
  var MINT_MS = 5000;
  var held = { value: "", until: 0, retryAt: 0, pending: false, waiting: [], proofRead: false, armed: false };
  var shared =
    typeof window === "object" && window !== null
      ? window.__raBeacon || (window.__raBeacon = held)
      : held;

  function tokenWanted() {
    var body = document.body;
    return !!body && body.getAttribute("data-token-route") === MINT_ROUTE && !optedOut();
  }

  function freshToken() {
    return shared.value && Date.now() < shared.until ? shared.value : "";
  }

  function takeToken() {
    var token = freshToken();
    shared.value = "";
    shared.until = 0;
    return token;
  }

  // Mint a spare unless one is held or running, or a mint failed within a minute (no loop).
  function prefetch() {
    if (freshToken() || shared.pending || typeof fetch !== "function" || Date.now() < shared.retryAt) {
      return;
    }
    startMint();
  }

  // Refill once, on the next pointer or focus interaction.
  function armRefill() {
    if (shared.armed) {
      return;
    }
    shared.armed = true;
    var names = ["pointerover", "touchstart", "focusin"];
    function go() {
      shared.armed = false;
      names.forEach(function (n) { document.removeEventListener(n, go); });
      prefetch();
    }
    names.forEach(function (n) { document.addEventListener(n, go, { passive: true }); });
  }

  // Calls done(token) once, "" for none. Never throws or blocks.
  function requestToken(done) {
    var have = takeToken();
    if (have) {
      done(have);
      armRefill();
      return;
    }
    if (typeof fetch !== "function" || Date.now() < shared.retryAt) {
      done("");
      return;
    }
    shared.waiting.push(done);
    if (!shared.pending) {
      startMint();
    }
  }

  function startMint() {
    shared.pending = true;
    var closed = false, cap;
    function finish(token, lifeSeconds) {
      if (closed) {
        return;
      }
      closed = true;
      clearTimeout(cap);
      shared.pending = false;
      if (token) {
        shared.value = token;
        shared.until = Date.now() + (lifeSeconds - 30) * 1000;
      } else {
        shared.value = "";
        shared.retryAt = Date.now() + RETRY_MS;
      }
      var list = shared.waiting;
      shared.waiting = [];
      for (var i = 0; i < list.length; i++) {
        var mine = takeToken();
        try {
          list[i](mine);
        } catch (ignored) {
        }
        if (mine) {
          armRefill();
        }
      }
    }
    function mint(responseToken) {
      var body = { cf_turnstile_response: responseToken };
      try {
        if (!tokenWanted()) {
          finish("", 0);
          return;
        }
        // A mint that never settles fails after MINT_MS.
        var ctl = typeof AbortController === "function" ? new AbortController() : null;
        cap = setTimeout(function () {
          if (ctl) {
            ctl.abort();
          }
          finish("", 0);
        }, MINT_MS);
        fetch(MINT_ROUTE, Object.assign(
          { method: "POST", credentials: "omit", cache: "no-store", signal: ctl ? ctl.signal : undefined },
          responseToken ? {
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(body)
          } : {}
        ))
        .then(function (response) {
          return response.status === 200 ? response.json() : null;
        })
        .then(function (data) {
          var token = data && typeof data.t === "string" ? data.t : "";
          var life = data && typeof data.ttl === "number" ? data.ttl : 0;
          if (token.length > 320 || !TOKEN_RE.test(token) || !(life > 60 && life <= 900)) {
            finish("", 0);
            return;
          }
          finish(token, life);
        })
        .catch(function () {
          finish("", 0);
        });
      } catch (ignored) {
        finish("", 0);
      }
    }
    var mode = document.body.getAttribute("data-bot-check"), proof = mode === "pow" || mode === "both";
    // Each mint needs its own proof: a fresh solve (pow) and a fresh Turnstile run (turnstile, both).
    if (shared.proofRead) {
      var pa = window.reachAroundPowAgain, ba = window.reachAroundBeaconAgain, ts = mode === "turnstile" || mode === "both";
      if ((mode === "pow" || mode === "both") && typeof pa !== "function" || ts && typeof ba !== "function") {
        finish("", 0);
        return;
      }
      window.reachAroundMinted = window.reachAroundBeacon = undefined;
      if (proof) pa();
      if (ts) ba();
    }
    var eventName = proof ? "reach-around:minted" : "reach-around:beacon", globalName = proof ? "reachAroundMinted" : "reachAroundBeacon";
    if (mode !== "turnstile" && !proof) {
      mint("");
      return;
    }
    var settled = false;
    var timer;
    function accept(result) {
      if (settled) return;
      settled = true;
      shared.proofRead = true;
      clearTimeout(timer);
      document.removeEventListener(eventName, onBeacon);
      var state = result && result.state, token = result && result.token, ttl = proof && result && result.ttl;
      window[globalName] = undefined;
      if (proof) {
        if (state !== "verified" || typeof token !== "string" || token.length > 320 || !TOKEN_RE.test(token) || typeof ttl !== "number" || !(ttl > 60 && ttl <= 900)) { finish("", 0); return; }
        finish(token, ttl);
        return;
      }
      if (state !== "verified" || typeof token !== "string" || token.length < 1 || token.length > 2048 || /[^\x20-\x7e]/.test(token)) {
        finish("", 0);
        return;
      }
      mint(token);
    }
    function onBeacon(event) { accept(event.detail); }
    document.addEventListener(eventName, onBeacon);
    timer = setTimeout(function () { accept(null); }, 7000);
    if (window[globalName]) accept(window[globalName]);
  }
  // --- end of the beacon token block ---

  if (optedOut()) {
    return;
  }

  var body = document.body;
  var id = body ? body.getAttribute("data-page-id") : null;
  var route = body ? body.getAttribute("data-view-route") : null;
  if (!id || !/^[a-z0-9][a-z0-9-]{0,39}$/.test(id)) {
    return;
  }
  if (!route || route.length > 64 || !/^(?:\/[A-Za-z0-9_~-][A-Za-z0-9._~-]*)+\/$/.test(route)) {
    return;
  }

  var done = false;

  function referrerHost() {
    if (!document.referrer) {
      return null;
    }
    try {
      var host = new URL(document.referrer).hostname.toLowerCase();
      if (!host || host.length > 80 || host.indexOf("[") !== -1 || host.indexOf(":") !== -1) {
        return null;
      }
      // Only a real name: at least two labels and a last label with a letter.
      // This leaves out IPv4 literals in every spelling (dotted, decimal, hex,
      // octal), single-label hosts and anything ending in a number, all of
      // which the Worker would refuse, dropping the whole beacon with them.
      var labels = host.split(".");
      if (labels.length < 2 || !/[a-z]/.test(labels[labels.length - 1])) {
        return null;
      }
      return host;
    } catch (ignored) {
      return null;
    }
  }

  function utmSource() {
    try {
      var value = new URLSearchParams(location.search).get("utm_source");
      if (value === null) {
        return null;
      }
      // Judge the raw text first: some non-ASCII letters (the Kelvin sign,
      // dotless i, long s) turn into ASCII ones when lowered.
      return /^[A-Za-z0-9-]{1,30}$/.test(value) ? value.toLowerCase() : null;
    } catch (ignored) {
      return null;
    }
  }

  function sourceLabel() {
    try {
      var value = new URLSearchParams(location.search).get("s");
      if (value === null) {
        return null;
      }
      // Judge the raw text first: some non-ASCII letters (the Kelvin sign,
      // dotless i, long s) turn into ASCII ones when lowered.
      return /^[A-Za-z0-9-]{1,30}$/.test(value) ? value.toLowerCase() : null;
    } catch (ignored) {
      return null;
    }
  }

  function widthLetter() {
    var w = window.innerWidth;
    if (w < 480) {
      return "s";
    }
    if (w < 768) {
      return "m";
    }
    if (w < 1200) {
      return "l";
    }
    return "x";
  }

  // The beacon itself. The opt-out is checked again here, after any wait for a token.
  function transmit(token) {
    if (optedOut()) {
      return;
    }
    try {
      var params = new URLSearchParams();
      var r = referrerHost();
      var u = utmSource();
      var sl = sourceLabel();
      if (r !== null) {
        params.append("r", r);
      }
      if (u !== null) {
        params.append("u", u);
      }
      if (sl !== null) {
        params.append("s", sl);
      }
      params.append("w", widthLetter());
      navigator.sendBeacon(route + id + (token ? "?t=" + token : ""), params);
    } catch (ignored) {
      // Counting is best effort; never get in the way of the page.
    }
  }

  // The most the beacon waits for a token. After this it goes without one.
  var TOKEN_WAIT_MS = 1500;

  function send() {
    if (done || optedOut()) {
      return;
    }
    done = true;
    if (!tokenWanted()) {
      transmit("");
      return;
    }
    var once = false;
    var timer = null;
    function go(token) {
      if (once) {
        return;
      }
      once = true;
      clearTimeout(timer);
      transmit(token);
    }
    timer = setTimeout(function () {
      go("");
    }, TOKEN_WAIT_MS);
    requestToken(go);
  }

  // `done` is the only guard against a second send, so repeated events are safe.
  function onVisibility() {
    if (document.visibilityState !== "hidden") {
      send();
    }
  }

  function whenVisible() {
    if (document.visibilityState === "hidden") {
      document.addEventListener("visibilitychange", onVisibility);
      return;
    }
    send();
  }

  if (document.prerendering) {
    document.addEventListener("prerenderingchange", whenVisible);
  } else {
    whenVisible();
  }
})();
