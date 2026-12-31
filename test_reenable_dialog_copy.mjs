/* test_reenable_dialog_copy.mjs — the status dialog copy matches the endpoint's
   real contract (the admin enable only flips the active flag, so a restored
   member signs in again with their password; the disable revokes access and
   sessions). Run from the repository root:
       node test_reenable_dialog_copy.mjs
   Drives the real admin accounts render (admin.js onEnter) and the real
   click paths against the DOM stub, with /api/admin/users answered and the
   other panels failing, and asserts:
     1. the Re-enable dialog keeps its restoration promise ("can sign in
        again under current permissions") — a copy that demands a password
        reset, or claims a credential kill, contradicts the endpoint;
     2. cancelling the dialog calls no /status endpoint;
     3. the Disable dialog keeps its revoke copy.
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
    this.children = kids.flat(9).filter(k => k != null && k !== false);
    for (const k of this.children) k.parentElement = this;
    this.childNodes = [...this.children];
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
await import("./clipshelf/static/clipshelf/admin.js");

/* ---------- transport stub: one disabled member, one active admin ---------- */
const json = (body, status = 200) => ({ ok: status < 400, status, text: async () => JSON.stringify(body) });
const statusCalls = [];
globalThis.fetch = async (path, opts = {}) => {
  if (path === "/api/admin/users" && (!opts.method || opts.method === "GET")) {
    return json({ users: [
      { id: "u-old", email: "old@clipshelf.test", is_active: false },
      { id: "u-admin", email: "admin@clipshelf.test", is_active: true },
    ] });
  }
  if (path === "/api/admin/invitations") return json({ invitations: [] });
  if (path.endsWith("/status")) { statusCalls.push(path); return json({ user: {} }); }
  throw new Error("unexpected request: " + path);
};

const settle = () => new Promise(r => setTimeout(r, 0));
const all = n => [n, ...(n.children || []).flatMap(all)];
const find = pred => all(out).find(n => typeof n === "object" && pred(n)) || null;
const click = n => n.dispatchEvent(new Event("click"));
const cancel = async () => { click(sel("#cfCancel")); await settle(); };

S.me = { user: { email: "admin@clipshelf.test", is_app_admin: true } };

/* ---------- the accounts panel renders and the enable dialog promises a
   fresh sign-in, matching the endpoint's active-flag-only write ---------- */
setView("admin");
await settle();
const reenable = find(n => n.tagName === "BUTTON" && n.textContent === "Re-enable");
assert.ok(reenable, "the disabled member row offers Re-enable");
click(reenable);
await settle();
assert.equal(sel("#cfHead").textContent, "Re-enable old@clipshelf.test?");
const shown = sel("#cfText").textContent;
assert.ok(
  shown.includes("can sign in again under current permissions"),
  "the dialog keeps the restoration promise: " + shown,
);
assert.ok(
  shown.includes("Previously revoked sessions stay revoked"),
  "the dialog keeps the session-revocation note: " + shown,
);
assert.ok(
  !shown.includes("password is invalidated"),
  "the enable must not claim a credential kill the endpoint does not do: " + shown,
);

/* ---------- cancelling the dialog touches no status endpoint ---------- */
await cancel();
assert.equal(sel("#confirmDlg").open, false, "the dialog closed");
assert.deepEqual(statusCalls, [], "cancel calls no /status endpoint");

/* ---------- the Disable side keeps its revoke copy ---------- */
const disable = find(n => n.tagName === "BUTTON" && n.textContent === "Disable");
assert.ok(disable, "the active admin row offers Disable");
click(disable);
await settle();
assert.ok(
  sel("#cfText").textContent.startsWith("Access and sessions are revoked"),
  "the disable copy is unchanged: " + sel("#cfText").textContent,
);
await cancel();
assert.deepEqual(statusCalls, [], "cancel still calls no /status endpoint");
