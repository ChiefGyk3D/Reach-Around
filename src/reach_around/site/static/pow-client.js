// SPDX-License-Identifier: Apache-2.0
// Part of #783. Solve one challenge per page, keeping the result in memory.
(function () {
  "use strict";
  var worker, timer, ended = false;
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
    window.removeEventListener("pagehide", fail);
    window.reachAroundPow = detail;
    document.dispatchEvent(new CustomEvent("reach-around:pow", { detail: detail }));
  }
  function fail() { publish({ state: "failed" }); }
  try {
    if (!wanted() || typeof fetch !== "function" || typeof Worker !== "function" || typeof crypto !== "object" || !crypto.subtle) { fail(); return; }
    var path = document.body.getAttribute("data-pow-worker");
    if (typeof path !== "string" || !/^(?:\/|\.\/|(?:\.\.\/)*)static\/pow-worker\.[a-f0-9]{20}\.js$/.test(path)) { fail(); return; }
    window.addEventListener("pagehide", fail);
    fetch("/e/p", { method: "POST", credentials: "omit", cache: "no-store" })
      .then(function (response) { return response.status === 200 ? response.json() : null; })
      .then(function (data) {
        if (ended) return;
        var challenge = data && typeof data === "object" && !Array.isArray(data) ? data.t : null;
        if (!wanted() || typeof challenge !== "string" || challenge.length < 1 || challenge.length > 600 || /[^\x20-\x7e]/.test(challenge) || !Number.isInteger(data.ttl) || data.ttl < 1 || data.ttl > 900) { fail(); return; }
        var url = path;
        if (window.trustedTypes) {
          var policy = window.trustedTypes.createPolicy("reach-around-pow", {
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
          publish({ state: "verified", challenge: challenge, solution: answer.solution });
        };
        worker.onerror = fail;
        timer = setTimeout(fail, 1000);
        worker.postMessage({ token: challenge, deadlineMs: 300, maxAttempts: 1000000 });
      }).catch(fail);
  } catch (ignored) { fail(); }
})();
