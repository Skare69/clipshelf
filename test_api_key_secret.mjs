/* test_api_key_secret.mjs — the one-time API key secret survives unrelated work.
   Run from the repository root:
       node test_api_key_secret.mjs
   Imports the real core.js and panels.js against a stub DOM. Asserts:
   creating a key shows the secret and moves focus to the "Key created:
   copy it now" heading; revoking another key leaves the shown secret in
   place; revoking the shown key still clears it; a stale failing
   /api/entries reply (an older load, or one left over from the Library
   view) never replaces the view on screen.
   Uses node: builtins only; never talks to the network. */
import assert from "node:assert/strict";

class Stub extends EventTarget {
  constructor(tag = "div") {
    super();
    this.tagName = String(tag).toUpperCase();
    this.dataset = {}; this.children = []; this.childNodes = []; this.attributes = new Map();
    this.hidden = false; this.value = ""; this.className = ""; this.parentElement = null;
    this.classList = { toggle() {}, add() {}, remove() {} };
  }
  get textContent() {
    return this.childNodes.map(c => typeof c === "string" ? c : c.textContent).join("");
  }
  set textContent(v) { this.childNodes = [String(v)]; this.children = []; }
  // Like the real DOM: disabled and checked reflect their attributes.
  get disabled() { return this.attributes.has("disabled"); }
  set disabled(v) { if (v) this.attributes.set("disabled", ""); else this.attributes.delete("disabled"); }
  get checked() { return this.attributes.has("checked") || this._checked === true; }
  set checked(v) { this._checked = v === true; }
  setAttribute(n, v) {
    this.attributes.set(n, String(v));
    if (n.startsWith("data-")) this.dataset[n.slice(5)] = String(v);
  }
  getAttribute(n) { return this.attributes.has(n) ? this.attributes.get(n) : null; }
  removeAttribute(n) { this.attributes.delete(n); }
  append(...kids) {
    for (const k of kids.flat(9)) {
      if (k == null || k === false) continue;
      if (typeof k === "object") { k.parentElement = this; this.children.push(k); }
      this.childNodes.push(k);
    }
  }
  replaceChildren(...kids) {
    // Like the real DOM: replaced children leave the tree.
    for (const k of this.children) k.parentElement = null;
    this.children = kids.flat(9).filter(k => k != null && k !== false);
    for (const k of this.children) k.parentElement = this;
    this.childNodes = [...this.children];
  }
  get isConnected() {
    let n = this;
    while (n.parentElement) n = n.parentElement;
    return n === document.body;
  }
  focus() { document.activeElement = this; }
  closest() { return null; }
  querySelector() { return new Stub(); }
  querySelectorAll() { return []; }
  showModal() { this.open = true; }
  close(v) { this.returnValue = v ?? ""; this.open = false; this.dispatchEvent(new Event("close")); }
}
const bySel = new Map();
const sel = s => { if (!bySel.has(s)) bySel.set(s, new Stub()); return bySel.get(s); };
globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
globalThis.scrollTo = () => {};
globalThis.document = {
  cookie: "", activeElement: null, body: new Stub("body"),
  createElement: t => new Stub(t),
  createElementNS: (ns, t) => { const n = new Stub(t); n.namespaceURI = ns; return n; },
  createDocumentFragment: () => new Stub("#fragment"),
  querySelector: s => sel(s),
  querySelectorAll: () => [],
};
globalThis.addEventListener = () => {};

const { S, out, setView } = await import("./clipshelf/static/clipshelf/core.js");
const panels = await import("./clipshelf/static/clipshelf/panels.js");
// The view root is on the page, so rendered panels are connected and a
// replaced panel is not.
document.body.append(out);

/* ---------- transport stub: a real key list, one-time secrets ---------- */
const json = (body, status = 200) => ({ ok: status < 400, status, text: async () => JSON.stringify(body) });
const keys = [{ id: "a", name: "A", prefix: "clip_a_123456", access: "read",
  all_collections: true, collections: [], created_at: "2026-12-01T10:00:00Z",
  last_used_at: null, expires_on: null }];
const deleted = [];
let entriesReply = () => json({ entries: [], count: 0, cats: {} });
globalThis.fetch = async (path, opts = {}) => {
  if (path === "/api/keys" && (!opts.method || opts.method === "GET")) return json({ keys });
  if (path === "/api/keys" && opts.method === "POST") {
    const body = JSON.parse(opts.body);
    const key = { id: "key-" + body.name, name: body.name, prefix: "clip_new",
      access: body.access, all_collections: body.all_collections, collections: [],
      created_at: "2026-12-26T10:00:00Z", last_used_at: null, expires_on: null };
    keys.push(key);
    return json({ key, secret: "SECRET-" + body.name }, 201);
  }
  const m = path.match(/^\/api\/keys\/([^/]+)$/);
  if (m && opts.method === "DELETE") {
    keys.splice(keys.findIndex(k => k.id === m[1]), 1);
    deleted.push(m[1]);
    return json({ removed: true });
  }
  if (path === "/api/follows") return json({ follows: [] });
  if (path.startsWith("/api/entries?")) return entriesReply();
  throw new Error("unexpected request: " + path);
};

const settle = () => new Promise(r => setTimeout(r, 0));
const all = n => [n, ...(n.children || []).flatMap(all)];
const find = pred => all(out).find(n => typeof n === "object" && pred(n)) || null;
const byId = id => find(n => n.getAttribute?.("id") === id);
const click = n => n.dispatchEvent(new Event("click"));
const keysHeading = () => find(n => n.tagName === "H2" && n.textContent === "API keys");
const errorView = () => find(n => n.getAttribute?.("role") === "alert");
const shownSecret = () => find(n => n.tagName === "PRE" && /^SECRET-/.test(n.textContent))?.textContent ?? null;
const confirm = async () => { await settle(); click(sel("#cfOk")); await settle(); };

S.me = { user: { email: "keeper@example.com" }, collections: [{ id: 1, name: "Main" }] };
S.col = 1;

/* ---------- a late library failure must not replace the Settings view ---------- */
let failEntries;
entriesReply = () => new Promise((_, rej) => { failEntries = rej; });
setView("library");   // the entries request is pending now
await settle();
setView("settings");
await settle();
assert.ok(keysHeading(), "Settings renders");
failEntries(new Error("late library failure"));
await settle();
assert.equal(errorView(), null, "a late library failure stays silent on another view");
assert.ok(keysHeading(), "Settings survives the late failure");

/* ---------- an older load must not overwrite a newer load's library ---------- */
entriesReply = () => new Promise((_, rej) => { failEntries = rej; });
setView("library");
await settle();
entriesReply = () => json({ entries: [{ id: "e1", kind: "link", url: "https://example.com/a",
  title: "Alpha", desc: "", summary: "", text: "", cat: [], tags: [], sources: [], found: "",
  interpreted: false, contributors: [], can_remove: true }], count: 1, cats: {} });
await panels.loadEntries(true);   // the newer load wins
await settle();
assert.ok(find(n => n.className === "ltitle" && n.textContent === "Alpha"), "the library renders");
failEntries(new Error("stale library failure"));
await settle();
assert.equal(errorView(), null, "a stale library failure stays silent");
assert.ok(find(n => n.className === "ltitle" && n.textContent === "Alpha"), "the library survives the stale failure");

/* ---------- expiry state runs on the server's date, not the browser clock ---------- */
// today is deliberately not this machine's date. Key X expires
// 2027-03-01: against the server's 2027-06-01 it is expired, against a
// machine clock in early January it still reads live. A panel that
// compares against the browser clock misses the badge and floors the
// field at the wrong date.
const fullFetch = globalThis.fetch;
keys.push({ id: "x", name: "X", prefix: "clip_x_654321", access: "read",
  all_collections: true, collections: [], created_at: "2026-06-01T10:00:00Z",
  last_used_at: null, expires_on: "2027-03-01" });
keys.push({ id: "y", name: "Y", prefix: "clip_y_654321", access: "read",
  all_collections: true, collections: [], created_at: "2026-06-01T10:00:00Z",
  last_used_at: null, expires_on: "2027-06-15" });
let keysToday = "2027-06-01";
let keysGets = 0;
const prevFetch = globalThis.fetch;
globalThis.fetch = async (path, opts = {}) => {
  if (path === "/api/keys" && (!opts.method || opts.method === "GET")) {
    keysGets++;
    return json({ keys, today: keysToday });
  }
  return prevFetch(path, opts);
};
setView("settings");
await settle();
assert.equal(byId("keyExp")?.getAttribute("min"), "2027-06-01",
  "the expiry field floors at the server's date, not the browser's");
const rowOf = prefix =>
  all(out).find(n => n.className === "row" && n.textContent.includes(prefix));
const expiredInRow = prefix => {
  const row = rowOf(prefix);
  return !!row && row.children.some(
    c => c.className === "badge" && c.textContent === "Expired");
};
assert.ok(expiredInRow("clip_x_654321"),
  "the server's date marks key X expired even though the browser clock calls it live");
assert.ok(!expiredInRow("clip_y_654321"),
  "the server's date keeps key Y, which ends after today, live");

/* ---------- the expiry verdict refreshes on a fixed cadence ---------- */
// Key Z expires exactly on the server's today: live now, expired once
// the day turns. The client cannot order its own clock against the
// server's midnight (a clock ahead of the boundary armed nothing, a far
// behind one overflows engine timer ranges), so the panel refetches on
// a short fixed cadence instead.
keys.push({ id: "z", name: "Z", prefix: "clip_z_654321", access: "read",
  all_collections: true, collections: [], created_at: "2026-06-01T10:00:00Z",
  last_used_at: null, expires_on: "2027-06-01" });
setView("settings");
await settle();
assert.ok(rowOf("clip_z_654321"), "key Z renders");
assert.ok(!expiredInRow("clip_z_654321"),
  "key Z, expiring on the server's today, is still live");
const cadence = [];
const realSetInterval = globalThis.setInterval;
globalThis.setInterval = (fn, ms) => {
  const id = realSetInterval(fn, ms);
  cadence.push({ fn, ms, id });
  return id;
};
setView("settings");
await settle();
globalThis.setInterval = realSetInterval;
assert.ok(cadence.length >= 1, "the panel arms a periodic refresh");
assert.ok(cadence.every(e => e.ms > 0 && e.ms <= 60000),
  "the cadence is short and fixed, not clock arithmetic");
keysToday = "2027-06-02";
cadence[cadence.length - 1].fn();
await settle();
assert.ok(expiredInRow("clip_z_654321"),
  "the cadence refresh badges the key that expired with the day");
assert.equal(byId("keyExp")?.getAttribute("min"), "2027-06-02",
  "the floor moves with the refreshed date");

/* ---------- a late response from a replaced panel cannot cancel the visible panel ---------- */
let gate = null;
let gated = false;
const gatedFetch = globalThis.fetch;
globalThis.fetch = async (path, opts = {}) => {
  if (!gated && path === "/api/keys" && (!opts.method || opts.method === "GET")) {
    gated = true;
    return new Promise(resolve => { gate = () => resolve(gatedFetch(path, opts)); });
  }
  return gatedFetch(path, opts);
};
const raced = [];
const released = [];
const rSI = globalThis.setInterval;
const rCI = globalThis.clearInterval;
globalThis.setInterval = (fn, ms) => {
  const id = rSI(fn, ms);
  raced.push({ fn, ms, id });
  return id;
};
globalThis.clearInterval = id => { released.push(id); return rCI(id); };
setView("settings");            // panel A: its first load waits on the gate
await settle();
setView("settings");            // panel B renders while A's response pends
await settle();
gate();
await settle();
// The timer spies stay installed through the manual firings: the panel
// resolves clearInterval at call time, so an early restore would hide
// exactly the stop this section asserts.
const stale = raced[0];
const live = raced[raced.length - 1];
assert.ok(stale && live && stale !== live,
  "both panels armed their own cadence");
const getsBefore = keysGets;
stale.fn();
await settle();
assert.ok(released.includes(stale.id),
  "the replaced panel stops its own cadence");
assert.equal(keysGets, getsBefore,
  "the replaced panel fetches nothing after detach");
keysToday = "2027-06-03";
live.fn();
await settle();
assert.equal(byId("keyExp")?.getAttribute("min"), "2027-06-03",
  "the visible panel's cadence still refreshes after the late response");
globalThis.setInterval = rSI;
globalThis.clearInterval = rCI;

/* ---------- leaving Settings stops the cadence and detaches the panel ---------- */
const mine = [];
const rSI2 = globalThis.setInterval;
globalThis.setInterval = (fn, ms) => {
  const id = rSI2(fn, ms);
  mine.push({ fn, ms, id });
  return id;
};
setView("settings");
await settle();
const field = byId("keyExp");
const rCI2 = globalThis.clearInterval;
const stopped = [];
globalThis.clearInterval = id => { stopped.push(id); return rCI2(id); };
setView("library");
await settle();
// The interval and clear spies stay installed through the manual firing
// (see the previous section).
assert.ok(!field.isConnected, "leaving Settings detaches the panel");
const getsBeforeLeave = keysGets;
mine[mine.length - 1].fn();
await settle();
assert.ok(stopped.includes(mine[mine.length - 1].id),
  "the detached panel stops its own cadence");
assert.equal(keysGets, getsBeforeLeave,
  "the detached panel fetches nothing");
globalThis.setInterval = rSI2;
globalThis.clearInterval = rCI2;

/* ---------- creating a key: the heading takes focus, the secret shows ---------- */
setView("settings");
await settle();
const nameIn = byId("keyName");
assert.ok(nameIn, "the key form renders");
const keyForm = (() => { let n = nameIn; while (n && n.tagName !== "FORM") n = n.parentElement; return n; })();
nameIn.value = "B";
keyForm.dispatchEvent(new Event("submit"));
await settle();
const heading = find(n => n.tagName === "H3" && n.textContent === "Key created: copy it now");
assert.ok(heading, "creation shows a heading");
assert.equal(heading.getAttribute("tabindex"), "-1", "the heading is focusable");
assert.equal(document.activeElement, heading, "focus moves to the heading");
assert.equal(shownSecret(), "SECRET-B", "the secret shows once");

/* ---------- revoking another key keeps the shown secret ---------- */
click(find(n => n.getAttribute?.("aria-label") === "Revoke A"));
await confirm();
assert.deepEqual(deleted, ["a"], "the revoke call names key A only");
assert.equal(shownSecret(), "SECRET-B", "revoking another key keeps the shown secret");

/* ---------- revoking the shown key still clears the box ---------- */
nameIn.value = "C";
keyForm.dispatchEvent(new Event("submit"));
await settle();
assert.equal(shownSecret(), "SECRET-C", "the new secret shows");
click(find(n => n.getAttribute?.("aria-label") === "Revoke C"));
await confirm();
assert.deepEqual(deleted, ["a", "key-C"], "the revoke call names the shown key");
assert.equal(shownSecret(), null, "revoking the shown key clears the box");

console.log("ok: the one-time key secret survives other keys' revocation and stale load failures");
process.exit(0);  // the revoke toast keeps its timer alive; end the test here
