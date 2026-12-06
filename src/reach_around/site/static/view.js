// SPDX-License-Identifier: Apache-2.0
(function () {
  "use strict";

  if (typeof navigator.sendBeacon !== "function") {
    return;
  }

  // --- beacon token (this block is identical in click.js and view.js; a test keeps them equal) ---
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
  var held = { value: "", until: 0, retryAt: 0, pending: false, waiting: [] };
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

  function requestToken(done) {
    var have = freshToken();
    if (have) {
      done(have);
      return;
    }
    if (typeof fetch !== "function" || Date.now() < shared.retryAt) {
      done("");
      return;
    }
    shared.waiting.push(done);
    if (shared.pending) {
      return;
    }
    shared.pending = true;
    function finish(token, lifeSeconds) {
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
        try {
          list[i](token);
        } catch (ignored) {
        }
      }
    }
    function mint(responseToken, proof) {
      try {
        if (!tokenWanted()) {
          finish("", 0);
          return;
        }
        fetch(MINT_ROUTE, Object.assign(
          { method: "POST", credentials: "omit", cache: "no-store" },
          responseToken || proof ? {
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(Object.assign(responseToken ? { cf_turnstile_response: responseToken } : {}, proof || {}))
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
    var mode = document.body.getAttribute("data-bot-check");
    if (mode === "pow" || mode === "both") {
      var proof = null, turn = mode === "pow" ? "" : null, settledPow = false;
      var waitTimer = setTimeout(failPow, 7000);
      function cleanupPow() {
        clearTimeout(waitTimer);
        document.removeEventListener("reach-around:pow", onPow);
        document.removeEventListener("reach-around:beacon", onTurn);
      }
      function failPow() { if (!settledPow) { settledPow = true; cleanupPow(); finish("", 0); } }
      function completePow() {
        if (!settledPow && proof && turn !== null) {
          settledPow = true; cleanupPow(); mint(turn, proof);
        }
      }
      function onPow(event) {
        var r = event.detail;
        if (!r || r.state !== "verified" || typeof r.challenge !== "string" || !r.challenge || typeof r.solution !== "string" || !/^[0-9]{1,10}$/.test(r.solution)) { failPow(); return; }
        proof = { pow_challenge: r.challenge, pow_solution: r.solution }; completePow();
      }
      function onTurn(event) {
        var r = event.detail, value = r && r.state === "verified" ? r.token : "";
        if (typeof value !== "string" || value.length < 1 || value.length > 2048 || /[^\x20-\x7e]/.test(value)) { failPow(); return; }
        turn = value; completePow();
      }
      document.addEventListener("reach-around:pow", onPow);
      if (mode === "both") document.addEventListener("reach-around:beacon", onTurn);
      if (window.reachAroundPow) onPow({ detail: window.reachAroundPow });
      if (mode === "both" && window.reachAroundBeacon) onTurn({ detail: window.reachAroundBeacon });
      return;
    }
    if (document.body.getAttribute("data-bot-check") !== "turnstile") {
      mint("");
      return;
    }
    var settled = false;
    var timer;
    function accept(result) {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      document.removeEventListener("reach-around:beacon", onBeacon);
      var token = result && result.state === "verified" ? result.token : "";
      if (typeof token !== "string" || token.length < 1 || token.length > 2048 || /[^\x20-\x7e]/.test(token)) {
        finish("", 0);
        return;
      }
      mint(token);
    }
    function onBeacon(event) { accept(event.detail); }
    document.addEventListener("reach-around:beacon", onBeacon);
    timer = setTimeout(function () { accept(null); }, 7000);
    if (window.reachAroundBeacon) accept(window.reachAroundBeacon);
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
    }
  }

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
