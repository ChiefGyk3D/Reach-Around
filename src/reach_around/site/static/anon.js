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
      // Unlike click.js, ignore mutable window.doNotTrack.
      return navigator.globalPrivacyControl === true || dntOn(navigator.doNotTrack) ||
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
    var links = document.querySelectorAll("a[ping],area[ping]");
    var ids = new WeakMap();
    function pingId(ping) {
      var match = typeof ping === "string" && /^\/e\/c\/([a-z0-9]+(?:-[a-z0-9]+)*)(?:\?[^\s#]*)?$/.exec(ping);
      return match && match[1];
    }
    for (var i = 0; i < links.length; i++) {
      try {
        var ping = links[i].getAttribute("ping");
        var linkId = pingId(ping);
        if (linkId) ids.set(links[i], linkId);
      } catch (ignored) { /* Still remove the native ping. */ }
      try { links[i].removeAttribute("ping"); } catch (ignored) {}
    }
    var id = body.getAttribute("data-page-id"), route = body.getAttribute("data-view-route");
    if (id && /^[a-z0-9][a-z0-9-]{0,39}$/.test(id) && route && route.length <= 64 && /^(?:\/[A-Za-z0-9_~-][A-Za-z0-9._~-]*)+\/$/.test(route)) {
      send(route + id + "?a=1");
    }
    document.addEventListener("click", function (event) {
      try {
        if (!optedOut()) return;
        var target = event.target instanceof Element ? event.target : event.target && event.target.parentElement;
        var node = target instanceof Element && typeof target.closest === "function" && target.closest("a,area");
        if (!node) return;
        var ping = node.getAttribute("ping"), linkId = ids.get(node) || pingId(ping);
        if (ping !== null) node.removeAttribute("ping");
        if (event.detail <= 1 && linkId) send("/e/c/" + linkId + "?a=1");
      } catch (ignored) { /* Never interrupt navigation. */ }
    }, true);
  } catch (ignored) { /* Fail closed if browser properties cannot be read. */ }
})();
