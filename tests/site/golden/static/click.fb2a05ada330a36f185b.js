// SPDX-License-Identifier: Apache-2.0
// Progressive enhancement for click counting. Links carry a `ping` attribute
// (/e/c/<id>); other browsers get the same request by sendBeacon. Nothing here
// blocks or changes navigation.
//
// Labels: up to three short closed labels and nothing else. `s` (source) and
// `h` (hop) come from the page address; `l` (landing) is the build's constant
// `data-landing`. The Worker checks each against the site's own list.
// Nothing is stored in the browser and no identifier is read or sent.
//
// Token: when the build turns it on (`data-token-route` on <body>), each click
// carries its own single-use token as `t`, or none. See the shared block below.
(function () {
  "use strict";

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

  var ID = /^[a-z0-9]+(?:-[a-z0-9]+)*$/;

  // One closed label from the page address: exactly one value, judged raw.
  function paramLabel(name) {
    try {
      var all = new URLSearchParams(location.search).getAll(name);
      if (all.length !== 1) {
        return "";
      }
      var value = all[0];
      // Judge the raw text first: some non-ASCII letters lower to ASCII ones.
      return /^[A-Za-z0-9-]{1,30}$/.test(value) ? value.toLowerCase() : "";
    } catch (ignored) {
      return "";
    }
  }

  // The landing label is a build-time constant on the page, never stored.
  function landingLabel() {
    try {
      var value = document.body && document.body.getAttribute("data-landing");
      return value && /^[a-z0-9-]{1,30}$/.test(value) ? value : "";
    } catch (ignored) {
      return "";
    }
  }

  // Opt-out is judged by optedOut in the shared block, read at click time. Fails toward
  // privacy: signals that cannot be read count as opted out.
  function optedOutSafe() {
    try {
      return optedOut();
    } catch (ignored) {
      return true;
    }
  }

  var parts = [];
  var source = paramLabel("s");
  var hop = paramLabel("h");
  var landing = landingLabel();
  if (source) {
    parts.push("s=" + source);
  }
  if (hop) {
    parts.push("h=" + hop);
  }
  if (landing) {
    parts.push("l=" + landing);
  }
  var query = parts.length ? "?" + parts.join("&") : "";
  var probe = document.createElement("a");
  var native = "ping" in probe;
  if (!native && typeof navigator.sendBeacon !== "function") {
    return;
  }

  // This click's query: the labels plus its own token if a spare is ready; never waits.
  function queryNow() {
    try {
      if (!tokenWanted()) {
        return query;
      }
      var token = takeToken();
      armRefill();
      if (!token) {
        return query;
      }
      return (query ? query + "&" : "?") + "t=" + token;
    } catch (ignored) {
      return query;
    }
  }

  // Ask once idle, or on the first sign of a visit to a link.
  function askOnce() {
    try {
      if (tokenWanted()) {
        prefetch();
      }
    } catch (ignored) {
      // Counting is best effort.
    }
  }

  try {
    if (tokenWanted()) {
      if (typeof requestIdleCallback === "function") {
        requestIdleCallback(askOnce);
      } else {
        setTimeout(askOnce, 1500);
      }
      ["pointerover", "touchstart", "focusin"].forEach(function (name) {
        document.addEventListener(name, askOnce, { once: true, passive: true });
      });
    }
  } catch (ignored) {
    // Counting is best effort; never get in the way of the page.
  }

  function stripPing(link) {
    try {
      if (link.hasAttribute("ping")) {
        link.removeAttribute("ping");
      }
    } catch (ignored) {
      // Nothing more can be done for this link.
    }
  }

  // Which of our links (if any) an event came from.
  function linkOf(event) {
    var node = event.target;
    while (node && node.nodeType === 1 && !(node.hasAttribute && node.hasAttribute("data-link-id"))) {
      node = node.parentNode;
    }
    return node && node.nodeType === 1 ? node : null;
  }

  // An opted-out visitor carries no ping on any link, even opened without a click (context menu,
  // middle button): strip at load and on those gestures. Never put back; a reload reads the signal again.
  function stripAllIfOptedOut() {
    if (!native || !optedOutSafe()) {
      return;
    }
    try {
      var links = document.querySelectorAll("[data-link-id][ping]");
      for (var i = 0; i < links.length; i++) {
        stripPing(links[i]);
      }
    } catch (ignored) {
      // Best effort; the click-time strip still applies.
    }
  }
  stripAllIfOptedOut();

  function otherGesture(event) {
    if (!native || !optedOutSafe()) {
      return;
    }
    var link = linkOf(event);
    if (link) {
      stripPing(link);
    }
  }
  document.addEventListener("auxclick", otherGesture);
  document.addEventListener("contextmenu", otherGesture);

  document.addEventListener("click", function (event) {
    var node = linkOf(event);
    if (!node) {
      return;
    }
    var id = node.getAttribute("data-link-id");
    if (!id || !ID.test(id)) {
      return;
    }
    if (optedOutSafe()) {
      // Send nothing; take off the `ping` attribute a browser would use.
      if (native) {
        stripPing(node);
      }
      return;
    }
    try {
      var q = queryNow();
      if (native) {
        // The browser pings from the attribute after this handler: write it, then restore the plain ping
        // only if it is still what this click wrote (and strip it if opted out meanwhile).
        if (node.hasAttribute("ping")) {
          var wrote = "/e/c/" + id + q;
          node.setAttribute("ping", wrote);
          setTimeout(function () {
            if (node.getAttribute("ping") !== wrote) {
              return;
            }
            if (optedOutSafe()) {
              stripPing(node);
            } else {
              node.setAttribute("ping", "/e/c/" + id);
            }
          }, 0);
        }
        return;
      }
      navigator.sendBeacon("/e/c/" + id + q);
    } catch (ignored) {
      // Counting is best effort; never get in the way of the link.
    }
  });
})();
