// SPDX-License-Identifier: Apache-2.0
// Part of #783. Solve one challenge at load, keeping the result in memory. A token is single use
// (#1197), so the page scripts ask for another solve before each further event through
// window.reachAroundPowAgain; it starts a new round only after the last one has ended.
(function () {
  "use strict";
  var worker, timer, waitTimer, ended = false, minting = false, solved, turn, path, policy, round = 0, capTimer;
  var both = document.body.getAttribute("data-bot-check") === "both";
  function optedOut() {
    function on(v) { return /^(1|yes|true)$/i.test(String(v || "").trim()); }
    return navigator.globalPrivacyControl === true || on(navigator.doNotTrack) || on(window.doNotTrack) || on(navigator.msDoNotTrack);
  }
  function wanted() { return document.body.getAttribute("data-token-route") === "/e/t" && !optedOut(); }
  function publish(detail) {
    if (ended) return;
    ended = true;
    if (worker) worker.terminate();
    clearTimeout(timer);
    clearTimeout(waitTimer);
    clearTimeout(capTimer);
    document.removeEventListener("reach-around:beacon", onBeacon);
    window.removeEventListener("pagehide", fail);
    window.reachAroundMinted = detail;
    document.dispatchEvent(new CustomEvent("reach-around:minted", { detail: detail }));
  }
  function fail() { publish({ state: "failed" }); }
  // A request that never settles fails its round after 5 s, so the next round can start. A late answer
  // from an old round is ignored (r !== round).
  function bounded(url, opts, r) {
    var ctl = typeof AbortController === "function" ? new AbortController() : null;
    clearTimeout(capTimer);
    capTimer = setTimeout(function () { if (ctl) ctl.abort(); if (r === round) fail(); }, 5000);
    opts.signal = ctl ? ctl.signal : undefined;
    return fetch(url, opts);
  }
  function ready() {
    if (minting || !solved || (both && !turn)) return;
    if (!wanted()) { fail(); return; }
    minting = true;
    var r = round, body = Object.create(null);
    body.pow_challenge = solved.challenge;
    body.pow_solution = solved.solution;
    if (both) body.cf_turnstile_response = turn;
    solved = null;
    bounded(document.body.getAttribute("data-token-route"), {
      method: "POST", credentials: "omit", cache: "no-store",
      headers: { "Content-Type": "application/json" }, body: JSON.stringify(body)
    }, r).then(function (response) {
      return response.status === 200 ? response.json() : null;
    }).then(function (data) {
      if (r !== round) return;
      var token = data && data.t, ttl = data && data.ttl;
      if (!wanted() || typeof token !== "string" || token.length > 320 || !/^b1\.[A-Za-z0-9_-]{1,200}\.[A-Za-z0-9_-]{1,100}$/.test(token) || typeof ttl !== "number" || !(ttl > 60 && ttl <= 900)) { fail(); return; }
      publish({ state: "verified", token: token, ttl: ttl });
    }).catch(function () { if (r === round) fail(); });
  }
  function onBeacon(event) {
    var result = event.detail, token = result && result.state === "verified" && result.token;
    if (typeof token !== "string" || token.length < 1 || token.length > 2048 || /[^\x20-\x7e]/.test(token)) { fail(); return; }
    window.reachAroundBeacon = undefined;
    turn = token; ready();
  }
  function begin() {
  ended = false; minting = false; solved = null; turn = null; worker = null;
  var r = ++round;
  try {
    if (!wanted() || typeof fetch !== "function" || typeof Worker !== "function" || typeof crypto !== "object" || !crypto.subtle) { fail(); return; }
    path = document.body.getAttribute("data-pow-worker");
    if (typeof path !== "string" || !/^(?:\/|\.\/|(?:\.\.\/)*)static\/pow-worker\.[a-f0-9]{20}\.js$/.test(path)) { fail(); return; }
    window.addEventListener("pagehide", fail);
    if (both) {
      document.addEventListener("reach-around:beacon", onBeacon);
      waitTimer = setTimeout(fail, 7000);
      if (window.reachAroundBeacon) onBeacon({ detail: window.reachAroundBeacon });
      if (ended) return;
    }
    bounded("/e/p", { method: "POST", credentials: "omit", cache: "no-store" }, r)
      .then(function (response) { return response.status === 200 ? response.json() : null; })
      .then(function (data) {
        if (ended || r !== round) return;
        clearTimeout(capTimer);
        var challenge = data && typeof data === "object" && !Array.isArray(data) ? data.t : null;
        if (!wanted() || typeof challenge !== "string" || challenge.length < 1 || challenge.length > 600 || /[^\x20-\x7e]/.test(challenge) || !Number.isInteger(data.ttl) || data.ttl < 1 || data.ttl > 900) { fail(); return; }
        var url = path;
        if (window.trustedTypes) {
          // One policy for the page: a second createPolicy of the same name is refused.
          policy = policy || window.trustedTypes.createPolicy("reach-around-pow", {
            createScriptURL: function (value) {
              var emitted = document.body.getAttribute("data-pow-worker");
              if (value !== emitted || new URL(value, location.href).origin !== location.origin) throw new TypeError("Invalid worker URL");
              return value;
            }
          });
          url = policy.createScriptURL(path);
        }
        worker = new Worker(url);
        worker.onmessage = function (event) {
          var answer = event.data;
          if (!answer || typeof answer !== "object" || Array.isArray(answer) || Object.keys(answer).length !== 1 || typeof answer.solution !== "string" || !/^[0-9]{1,10}$/.test(answer.solution) || !wanted()) { fail(); return; }
          clearTimeout(timer);
          worker.terminate();
          worker = null;
          solved = { challenge: challenge, solution: answer.solution };
          ready();
        };
        worker.onerror = fail;
        // Allow 500 ms for the solver within the 1000 ms worker lifetime.
        timer = setTimeout(fail, 1000);
        worker.postMessage({ token: challenge, deadlineMs: 500, maxAttempts: 1000000 });
      }).catch(function () { if (r === round) fail(); });
  } catch (ignored) { fail(); }
  }
  window.reachAroundPowAgain = function () { if (ended) begin(); };
  begin();
})();
