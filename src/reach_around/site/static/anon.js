// SPDX-License-Identifier: Apache-2.0
// Anonymous totals for opted-out visitors, when the site enables them.
(function () {
  "use strict";
  try {
    function dntOn(value) {
      if (typeof value === "number") value = String(value);
      if (typeof value !== "string") return false;
      value = value.trim().toLowerCase();
      return value === "1" || value === "yes" || value === "true";
    }
    function optedOut() {
      return navigator.globalPrivacyControl === true || dntOn(navigator.doNotTrack) ||
        (typeof window === "object" && window !== null && dntOn(window.doNotTrack)) ||
        dntOn(navigator.msDoNotTrack);
    }
    var body = document.body;
    if (!body || body.getAttribute("data-anon-counts") !== "1" || !optedOut()) return;
    function send(url) {
      try {
        var request = fetch(url, {method: "POST", credentials: "omit", referrerPolicy: "no-referrer", keepalive: true});
        if (request && typeof request.catch === "function") request.catch(function () {});
      } catch (ignored) { /* Counting is best effort. */ }
    }
    // Keep IDs in memory before removing all native pings, including invalid ones.
    var links = document.querySelectorAll("a[ping]");
    var ids = new WeakMap();
    for (var i = 0; i < links.length; i++) {
      try {
        var ping = links[i].getAttribute("ping");
        var match = typeof ping === "string" && /^\/e\/c\/([a-z0-9]+(?:-[a-z0-9]+)*)(?:\?[^\s#]*)?$/.exec(ping);
        if (match) ids.set(links[i], match[1]);
      } catch (ignored) { /* Still remove the native ping. */ }
      try { links[i].removeAttribute("ping"); } catch (ignored) {}
    }
    var id = body.getAttribute("data-page-id"), route = body.getAttribute("data-view-route");
    if (id && /^[a-z0-9][a-z0-9-]{0,39}$/.test(id) && route && route.length <= 64 && /^(?:\/[A-Za-z0-9_~-][A-Za-z0-9._~-]*)+\/$/.test(route)) {
      send(route + id + "?a=1");
    }
    document.addEventListener("click", function (event) {
      try {
        if (event.detail > 1 || !optedOut()) return;
        var node = event.target.closest("a");
        var linkId = node && ids.get(node);
        if (linkId) send("/e/c/" + linkId + "?a=1");
      } catch (ignored) { /* Never interrupt navigation. */ }
    });
  } catch (ignored) { /* Fail closed if browser properties cannot be read. */ }
})();
