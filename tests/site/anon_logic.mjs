// SPDX-License-Identifier: Apache-2.0
import assert from "node:assert/strict";
import fs from "node:fs";
import vm from "node:vm";
const source = fs.readFileSync(new URL("../../src/reach_around/site/static/anon.js", import.meta.url), "utf8");
function run({nav = {}, win = {}, enabled = true, page = true, ping = "/e/c/abc-1?l=home", throwing = false} = {}) {
  const calls = [], listeners = [], elements = [];
  class Element {
    constructor(tag, value) { this.tag = tag; this.attrs = {ping: value}; elements.push(this); }
    getAttribute(k) { return this.attrs[k] ?? null; }
    removeAttribute(k) { delete this.attrs[k]; }
    closest(selector) { assert.equal(selector, "a,area"); return ["a", "area"].includes(this.tag) ? this : null; }
  }
  const link = new Element("a", ping), area = new Element("area", "/e/c/map?x=1");
  const body = {getAttribute: k => ({"data-anon-counts": enabled ? "1" : null, "data-page-id": page ? "home" : null, "data-view-route": "/e/v/"})[k]};
  const document = {body, querySelectorAll(selector) {
    const selectors = selector.split(",").map(s => s.trim());
    return elements.filter(e => selectors.includes(`${e.tag}[ping]`) && e.getAttribute("ping") !== null);
  }, addEventListener: (type, fn, capture) => listeners.push({type, fn, capture})};
  Object.defineProperty(document, "cookie", {get() { throw Error("cookie"); }});
  for (const k of ["localStorage", "sessionStorage"]) Object.defineProperty(win, k, {get() { throw Error(k); }});
  const env = {document, Element, navigator: nav, window: win, fetch: (url, opts) => { if (throwing) throw Error("fetch"); calls.push([url, JSON.parse(JSON.stringify(opts))]); return Promise.resolve(); }};
  assert.doesNotThrow(() => vm.runInNewContext(source, env));
  return {calls, listeners, link, area, Element, click(node, {detail = 1, text = false, removed = true} = {}) {
    const event = {target: text ? {parentElement: node} : node, detail};
    for (const listener of listeners.filter(l => l.type === "click" && l.capture === true)) listener.fn(event);
    if (removed) assert.equal(node.getAttribute("ping"), null, "ping removed before default action");
    for (const listener of listeners.filter(l => l.type === "click" && l.capture !== true)) listener.fn(event);
  }};
}
let x = run(); assert.deepEqual(x.calls, []); assert.equal(x.listeners.length, 0); assert.ok(x.link.getAttribute("ping"));
x = run({win:{doNotTrack:"1"}}); assert.deepEqual(x.calls, []); assert.equal(x.listeners.length, 0);
for (const nav of [{globalPrivacyControl:true}, ...["1", " YES ", "true", 1].flatMap(v => [{doNotTrack:v}, {msDoNotTrack:v}])]) {
  x = run({nav}); assert.equal(x.link.getAttribute("ping"), null); assert.equal(x.area.getAttribute("ping"), null);
  assert.deepEqual(x.calls, [["/e/v/home?a=1", {method:"POST", credentials:"omit", referrerPolicy:"no-referrer", keepalive:true}]]);
  x.click(x.link, {text:true}); assert.equal(x.calls.length, 2); assert.equal(x.calls[1][0], "/e/c/abc-1?a=1");
  x.click(x.area); assert.equal(x.calls.length, 3); assert.equal(x.calls[2][0], "/e/c/map?a=1");
  const late = new x.Element("a", "/e/c/later?secret=discard"); x.click(late); assert.equal(x.calls.length, 4); assert.equal(x.calls[3][0], "/e/c/later?a=1");
  x.click(x.link, {detail:1}); assert.equal(x.calls.length, 5);
  x.click(x.link, {detail:2}); assert.equal(x.calls.length, 6);
}
let reads = 0;
const nav = {get doNotTrack() { if (++reads > 1) throw Error("later privacy read"); return "1"; }};
x = run({nav});
const late = new x.Element("a", "/e/c/late");
x.click(late); assert.equal(reads, 1); assert.equal(x.calls[1][0], "/e/c/late?a=1");
x = run({nav:{globalPrivacyControl:true}, enabled:false}); assert.deepEqual(x.calls, []); assert.equal(x.listeners.length, 0);
x = run({nav:{globalPrivacyControl:true}, page:false}); x.click(x.link); assert.equal(x.calls[0][0], "/e/c/abc-1?a=1");
x = run({nav:{globalPrivacyControl:true}, ping:"/e/c/abc/evil?l=x"}); x.click(x.link); assert.equal(x.calls.length, 1); assert.equal(x.link.getAttribute("ping"), null);
x = run({nav:{globalPrivacyControl:true}, throwing:true}); x.click(x.link);
