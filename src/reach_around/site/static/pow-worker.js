// SPDX-License-Identifier: Apache-2.0
// Part of #783. A bounded, single-use proof-of-work solver.
(function () {
  "use strict";
  var started = false;
  onmessage = async function (event) {
    if (started) return;
    started = true;
    var sent = false;
    var timer;
    function finish(result) {
      if (sent) return;
      sent = true;
      if (timer !== undefined) clearTimeout(timer);
      try { postMessage(result); } catch (_) { /* The worker must not throw. */ }
    }
    try {
      var data = event.data;
      if (!data || typeof data.token !== "string" || !/^[\x20-\x7e]{1,600}$/.test(data.token) ||
          typeof crypto === "undefined" || !crypto.subtle || typeof crypto.subtle.digest !== "function") {
        finish({ failed: true });
        return;
      }
      var deadline = typeof data.deadlineMs === "number" && Number.isFinite(data.deadlineMs)
        ? Math.max(0, Math.min(1000, data.deadlineMs)) : 300;
      var attempts = typeof data.maxAttempts === "number" && Number.isFinite(data.maxAttempts)
        ? Math.max(0, Math.min(1000000, Math.floor(data.maxAttempts))) : 1000000;
      var end = Date.now() + deadline;
      timer = setTimeout(function () { finish({ failed: true }); }, deadline);
      var encoder = new TextEncoder();
      var domain = encoder.encode("reach-around-beacon-pow-v1");
      var token = encoder.encode(data.token);
      for (var i = 0; i < attempts && !sent && Date.now() < end; i++) {
        var solution = String(i);
        var parts = [domain, token, encoder.encode(solution)];
        var size = parts.reduce(function (sum, part) { return sum + 4 + part.length; }, 0);
        var bytes = new Uint8Array(size);
        var view = new DataView(bytes.buffer);
        var offset = 0;
        for (var part of parts) {
          view.setUint32(offset, part.length);
          offset += 4;
          bytes.set(part, offset);
          offset += part.length;
        }
        var digest = new Uint8Array(await crypto.subtle.digest("SHA-256", bytes));
        if (sent || Date.now() >= end) break;
        if (digest[0] === 0 && (digest[1] & 0xf0) === 0) {
          finish({ solution: solution });
          return;
        }
      }
      finish({ failed: true });
    } catch (_) { finish({ failed: true }); }
  };
}());
