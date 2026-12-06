// SPDX-License-Identifier: Apache-2.0
(function () {
  "use strict";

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

  var ID = /^[a-z0-9]+(?:-[a-z0-9]+)*$/;

  function paramLabel(name) {
    try {
      var all = new URLSearchParams(location.search).getAll(name);
      if (all.length !== 1) {
        return "";
      }
      var value = all[0];
      return /^[A-Za-z0-9-]{1,30}$/.test(value) ? value.toLowerCase() : "";
    } catch (ignored) {
      return "";
    }
  }

  function landingLabel() {
    try {
      var value = document.body && document.body.getAttribute("data-landing");
      return value && /^[a-z0-9-]{1,30}$/.test(value) ? value : "";
    } catch (ignored) {
      return "";
    }
  }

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

  function queryNow() {
    try {
      if (!tokenWanted()) {
        return query;
      }
      var token = freshToken();
      if (!token) {
        requestToken(function () {});
        return query;
      }
      return (query ? query + "&" : "?") + "t=" + token;
    } catch (ignored) {
      return query;
    }
  }

  function askOnce() {
    try {
      if (tokenWanted()) {
        requestToken(function () {});
      }
    } catch (ignored) {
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
  }

  function stripPing(link) {
    try {
      if (link.hasAttribute("ping")) {
        link.removeAttribute("ping");
      }
    } catch (ignored) {
    }
  }

  function linkOf(event) {
    var node = event.target;
    while (node && node.nodeType === 1 && !(node.hasAttribute && node.hasAttribute("data-link-id"))) {
      node = node.parentNode;
    }
    return node && node.nodeType === 1 ? node : null;
  }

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
      if (native) {
        stripPing(node);
      }
      return;
    }
    try {
      var q = queryNow();
      if (native) {
        if (q && node.hasAttribute("ping")) {
          node.setAttribute("ping", "/e/c/" + id + q);
        }
        return;
      }
      navigator.sendBeacon("/e/c/" + id + q);
    } catch (ignored) {
    }
  });
})();
