/* test_dom_events.mjs — DOM event handling in core.js and panels.js.
   Run from the repository root:
       node test_dom_events.mjs
   Imports the real modules against a minimal DOM stub and checks that core.js
   builds elements whose handlers replace inline attributes. Uses node: builtins only. */
import assert from "node:assert/strict";

class TestElement extends EventTarget {
  attributes = new Map();
  dataset = {}; children = []; childNodes = []; hidden = false; value = ""; open = false;
  tagName = ""; namespaceURI = null; parentElement = null;
  get textContent() { return this.childNodes.map(c => typeof c === "string" ? c : c.textContent).join(""); }
  set textContent(v) { this.children = []; this.childNodes = [String(v)]; }
  setAttribute(name, value) {
    this.attributes.set(name, String(value));
    // The browser mirrors data-* attributes into dataset; the delegated handlers read it.
    if (name.startsWith("data-")) {
      this.dataset[name.slice(5).replace(/-(\w)/g, (_, c) => c.toUpperCase())] = String(value);
    }
  }
  hasAttribute(name) { return this.attributes.has(name); }
  removeAttribute(name) { this.attributes.delete(name); }
  contains() { return false; }
  getAnimations() { return []; }
  append(...kids) {
    for (const k of kids.flat(9)) {
      if (k == null) continue;
      if (typeof k === "object") { k.parentElement = this; this.children.push(k); }
      this.childNodes.push(k);
    }
  }
  replaceChildren(...kids) {
    this.children = kids.filter(k => k != null && typeof k === "object");
    this.children.forEach(k => (k.parentElement = this));
    this.childNodes = kids.filter(k => k != null);
  }
  matches(sel) {
    const m = /^\[([a-z-]+)\]$/.exec(sel);
    return m ? this.attributes.has(m[1]) : this.tagName === sel.toUpperCase();
  }
  closest(sel) {
    for (let n = this; n; n = n.parentElement) if (n.matches?.(sel)) return n;
    return null;
  }
  showModal() { this.open = true; }
  close() { this.open = false; this.dispatchEvent(new Event("close")); }
}

globalThis.localStorage = { getItem: () => null, setItem() {} };
const els = new Map();
const detailDlg = new TestElement(), closeButton = new TestElement();
detailDlg.classList = { contains: name => name === "sheet" };
detailDlg.getBoundingClientRect = () => ({ left: 100, right: 300, top: 100, bottom: 300 });
closeButton.closest = () => detailDlg;
els.set("#detailDlg", detailDlg);
let modalOpen = false;
globalThis.document = {
  cookie: "", activeElement: null,
  createElement: tag => { const n = new TestElement(); n.tagName = String(tag).toUpperCase(); return n; },
  createElementNS: (ns, tag) => { const n = new TestElement(); n.tagName = String(tag).toUpperCase(); n.namespaceURI = ns; return n; },
  createDocumentFragment: () => { const n = new TestElement(); n.tagName = "#fragment"; return n; },
  querySelector(sel) {
    if (sel === "dialog:modal") return modalOpen ? new TestElement() : null;
    if (!els.has(sel)) els.set(sel, new TestElement());
    return els.get(sel);
  },
  querySelectorAll: sel => sel === "dialog [data-close]" ? [closeButton] : sel === "dialog" ? [detailDlg] : [],
};
const winHandlers = {};
globalThis.addEventListener = (type, fn) => (winHandlers[type] ||= []).push(fn);
const press = key => { for (const fn of winHandlers.keydown || []) fn({ key }); };

const { el, S } = await import("./clipshelf/static/clipshelf/core.js");
const { loadEntries } = await import("./clipshelf/static/clipshelf/panels.js");

let clicks = 0;
const button = el("button", { type: "button", disabled: true, title: "Retry", onclick: () => { clicks++; } });
button.dispatchEvent(new Event("click"));
assert.equal(clicks, 1);
assert.equal(button.attributes.has("onclick"), false);
assert.equal(button.attributes.get("type"), "button");
assert.equal(button.attributes.get("disabled"), "");
assert.equal(button.attributes.get("title"), "Retry");

const text = el("pre", { class: "code", text: "Select this prompt." });
const pointer = (type, target, clientX, clientY) => {
  const ev = new Event(type);
  Object.defineProperties(ev, {
    target: { value: target }, clientX: { value: clientX }, clientY: { value: clientY },
  });
  detailDlg.dispatchEvent(ev);
};
for (const [x, y] of [[50, 150], [350, 150], [150, 50], [150, 350]]) {
  detailDlg.open = true;
  pointer("pointerdown", text, 150, 150);
  // The browser targets the release click at the common ancestor: the dialog.
  pointer("click", detailDlg, x, y);
  await Promise.resolve();
  assert.equal(detailDlg.open, true, "selection from text to backdrop keeps the sheet open");

  pointer("pointerdown", detailDlg, x, y);
  pointer("click", detailDlg, 150, 150);
  await Promise.resolve();
  assert.equal(detailDlg.open, true, "a backdrop press with an inside release keeps the sheet open");

  pointer("pointerdown", detailDlg, 150, 150);
  pointer("click", detailDlg, x, y);
  await Promise.resolve();
  assert.equal(detailDlg.open, true, "a press on dialog padding does not count as a backdrop press");

  pointer("pointerdown", detailDlg, x, y);
  pointer("pointerdown", text, 150, 150);
  pointer("click", detailDlg, x, y);
  await Promise.resolve();
  assert.equal(detailDlg.open, true, "an inside press clears the previous backdrop press");

  pointer("pointerdown", detailDlg, x, y);
  pointer("click", detailDlg, x, y);
  await Promise.resolve();
  assert.equal(detailDlg.open, false, "a press and click on the backdrop close the sheet");
}

detailDlg.open = true;
closeButton.dispatchEvent(new Event("click"));
await Promise.resolve();
assert.equal(detailDlg.open, false, "the close button still closes the sheet");

detailDlg.open = true;
const cancel = new Event("cancel", { cancelable: true });
detailDlg.dispatchEvent(cancel);
await Promise.resolve();
assert.equal(cancel.defaultPrevented, true);
assert.equal(detailDlg.open, false, "Escape still closes the sheet");

console.log("ok: element events; dialog selection, backdrop, close button, and Escape");

/* ---------- library titles: both layouts open details, the source link stays separate ---------- */
S.me = { user: { email: "me@library.test" }, collections: [{ id: "c1", name: "Personal", kind: "personal" }] };
S.col = "c1";
S.view = "library";
const entries = [
  { id: "e1", kind: "link", url: "https://example.com/one", title: "One", desc: "", summary: "", text: "",
    cat: [], tags: [], sources: [], found: "", interpreted: false, contributors: [], can_remove: false },
  { id: "e2", kind: "link", url: "https://other.example.net/two", title: "Two", desc: "", summary: "", text: "",
    cat: [], tags: [], sources: [], found: "", interpreted: false, contributors: [], can_remove: false },
];
globalThis.fetch = async path => ({ ok: true, status: 200, text: async () =>
  path.includes("?") ? JSON.stringify({ entries, count: 2, cats: { Other: 2 } })
    : JSON.stringify({ entry: entries.find(e => path.endsWith(e.id)), assets: [], jobs: [] }) });

const outEl = document.querySelector("#out");
const walk = (node, list = []) => { list.push(node); for (const c of node.children) walk(c, list); return list; };
// The browser targets the click at the pressed element; the delegated handler lives on #out.
const click = target => {
  const ev = new Event("click");
  Object.defineProperty(ev, "target", { value: target });
  outEl.dispatchEvent(ev);
};
const settle = async () => { for (let i = 0; i < 5; i++) await Promise.resolve(); await new Promise(r => setTimeout(r, 0)); };

// [view, title class, source-link class] — list rows (rt/from) and label cards (lt/src).
for (const [vt, titleCls, linkCls] of [["list", "rt", "from"], ["grid", "lt", "src"]]) {
  S.vt = vt;
  await loadEntries(true);
  const nodes = walk(outEl);
  const title = nodes.find(n => n.tagName === "BUTTON" && n.className === titleCls);
  assert.ok(title, `${vt} layout renders the title as a button`);
  assert.equal(title.attributes.get("data-detail"), "e1");
  assert.ok(!title.attributes.has("href"), `${vt} title is not a link to the source`);
  assert.equal(title.textContent, "One");
  const src = nodes.find(n => n.tagName === "A" && n.attributes.get("href") === "https://example.com/one");
  assert.ok(src && src !== title, `${vt} keeps the source link as its own control`);
  assert.ok(src.className.includes(linkCls));
  for (let p = title.parentElement; p; p = p.parentElement) {
    assert.notEqual(p.tagName, "A", `${vt} title sits outside every link`);
  }
  detailDlg.open = false;
  click(title);
  await settle();
  assert.equal(detailDlg.open, true, `${vt} title opens the details sheet`);
  assert.equal(els.get("#detHead").textContent, "One", "the sheet shows the clicked entry");
  detailDlg.close();
}
console.log("ok: library titles open details in both layouts; the source link stays a separate control");

/* ---------- stale tab: a sign-in in another tab of the same browser must not
   leave the prior account's library in this tab's DOM and memory. Returning
   to the tab fires window focus/visibilitychange; checkIdentity re-reads
   /api/me and, on a changed user id, drops the private state and reloads. ---------- */
globalThis.document.visibilityState = "visible";
let reloads = 0;
globalThis.location = { assign() {}, reload: () => { reloads++; } };
const meOf = (id, email) => ({ user: { id, email, is_app_admin: false },
  default_collection_id: "c1", collections: [{ id: "c1", name: "Personal", kind: "personal" }] });
const meBob = () => ({ ok: true, status: 200, text: async () =>
  JSON.stringify(meOf("u-bob", "bob@library.test")) });
const fireFocus = async () => { for (const fn of winHandlers.focus) fn(); await settle(); };

S.me = meOf("u-alice", "alice@library.test");
S.entries = [{ id: "e1" }, { id: "e2" }];
S.captures = [{ id: "cap1" }];
globalThis.fetch = meBob;
await fireFocus();
assert.equal(S.me, null, "a changed account clears the identity");
assert.deepEqual(S.entries, [], "a changed account clears the entries");
assert.deepEqual(S.captures, [], "a changed account clears the captures");
assert.equal(reloads, 1, "the stale tab reloads so the shell boots as the new account");

// The same account again: the check must keep the state and not reload.
S.me = meOf("u-bob", "bob@library.test");
S.entries = [{ id: "e3" }];
globalThis.fetch = meBob;
await fireFocus();
assert.equal(S.me.user.id, "u-bob", "the same account keeps the session");
assert.deepEqual(S.entries, [{ id: "e3" }], "the same account keeps the entries");
assert.equal(reloads, 1, "the same account does not reload");

// A hidden tab checks nothing, and a failed check must not clear anything.
globalThis.document.visibilityState = "hidden";
S.me = meOf("u-alice", "alice@library.test");
let fetches = 0;
globalThis.fetch = async () => { fetches++; return meBob(); };
await fireFocus();
assert.equal(fetches, 0, "a hidden tab does not re-check the account");
assert.notEqual(S.me, null, "a hidden tab keeps the state");
globalThis.document.visibilityState = "visible";
globalThis.fetch = async () => { throw new TypeError("network down"); };
await fireFocus();
assert.notEqual(S.me, null, "a failed check keeps the state");
assert.equal(reloads, 1, "a failed check does not reload");
console.log("ok: stale tab drops the prior account on focus when /api/me changes identity");
