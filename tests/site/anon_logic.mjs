// SPDX-License-Identifier: Apache-2.0
import assert from "node:assert/strict";
import fs from "node:fs";
import vm from "node:vm";
const source = fs.readFileSync(new URL("../../src/reach_around/site/static/anon.js", import.meta.url), "utf8");
function run({nav = {}, win = {}, enabled = true, page = true, ping = "/e/c/abc-1?l=home", throwing = false} = {}) {
  const calls = [], listeners = {}, attrs = {ping};
  const link = {getAttribute: k => attrs[k] ?? null, removeAttribute: k => delete attrs[k]};
  const body = {getAttribute: k => ({"data-anon-counts": enabled ? "1" : null, "data-page-id": page ? "home" : null, "data-view-route": "/e/v/"})[k]};
  const document = {body, querySelectorAll: () => [link], addEventListener: (k, f) => listeners[k] = f};
  Object.defineProperty(document, "cookie", {get() { throw Error("cookie"); }});
  for (const k of ["localStorage", "sessionStorage"]) Object.defineProperty(win, k, {get() { throw Error(k); }});
  const env = {document, navigator: nav, window: win, fetch: (url, opts) => { if (throwing) throw Error("fetch"); calls.push([url, JSON.parse(JSON.stringify(opts))]); return Promise.resolve(); }};
  assert.doesNotThrow(() => vm.runInNewContext(source, env));
  return {calls, listeners, attrs, click(detail = 1) { assert.doesNotThrow(() => listeners.click?.({target: {closest: () => link}, detail})); }};
}
let x = run(); assert.deepEqual(x.calls, []); assert.deepEqual(x.listeners, {}); assert.ok(x.attrs.ping);
for (const [nav, win] of [[{globalPrivacyControl:true}, {}], ...["1", " YES ", "true", 1].flatMap(v => [[{doNotTrack:v}, {}], [{msDoNotTrack:v}, {}], [{}, {doNotTrack:v}]])]) {
  x = run({nav, win}); assert.equal(x.attrs.ping, undefined);
  assert.deepEqual(x.calls, [["/e/v/home?a=1", {method:"POST", credentials:"omit", referrerPolicy:"no-referrer", keepalive:true}]]);
  x.click(); x.click(2); assert.equal(x.calls.length, 2); assert.deepEqual(x.calls[1], ["/e/c/abc-1?a=1", {method:"POST", credentials:"omit", referrerPolicy:"no-referrer", keepalive:true}]);
}
x = run({nav:{globalPrivacyControl:true}, enabled:false}); assert.deepEqual(x.calls, []); assert.deepEqual(x.listeners, {});
x = run({nav:{globalPrivacyControl:true}, page:false}); x.click(); assert.equal(x.calls[0][0], "/e/c/abc-1?a=1");
x = run({nav:{globalPrivacyControl:true}, ping:"/e/c/abc/evil?l=x"}); x.click(); assert.equal(x.calls.length, 1); assert.equal(x.attrs.ping, undefined);
x = run({nav:{globalPrivacyControl:true}, throwing:true}); x.click();
