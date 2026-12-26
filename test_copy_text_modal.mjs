/* test_copy_text_modal.mjs — plain-HTTP copy fallback placement check (red-before/green-after).
   Run from the repository root:
       node test_copy_text_modal.mjs
   Drives the real copyBtn click path from clipshelf/static/clipshelf/core.js (the factory
   behind "Copy prompt" and "Copy install" in panels.js) against a minimal DOM stub, with
   navigator.clipboard absent as on a plain-HTTP LAN origin, and asserts:
     1. no dialog open: the fallback textarea is appended to document.body, execCommand
        ("copy") runs while it lives there, it is removed afterwards, and focus returns to
        the copy button;
     2. a modal dialog open (the entry details sheet): the textarea is appended INTO the
        modal dialog, because everything outside a modal is inert and the copy silently
        keeps the old clipboard text (fails on the original bug, which appended to body);
     3. execCommand refusing (returns false): the sticky error banner shows and focus
        still returns to the copy button.
   Uses node: builtins only; never talks to the network. */
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

/* ---------- minimal DOM stub (only what core.js touches) ---------- */
function fakeEl(tag) {
  const cls = new Set();
  return {
    tagName: String(tag).toUpperCase(),
    attributes: {}, dataset: {}, listeners: {},
    children: [], childNodes: [], parentElement: null,
    className: "", hidden: false, open: false,
    classList: {
      add: (...cs) => cs.forEach((c) => cls.add(c)),
      remove: (...cs) => cs.forEach((c) => cls.delete(c)),
      contains: (c) => cls.has(c),
    },
    get value() { return this.attributes.value ?? ""; },
    set value(v) { this.attributes.value = String(v); },
    get textContent() { return this.childNodes.map((c) => typeof c === "string" ? c : c.textContent).join(""); },
    set textContent(v) { this.childNodes = [String(v)]; this.children = []; },
    setAttribute(k, v) { this.attributes[k] = String(v); },
    getAttribute(k) { return this.attributes[k] ?? null; },
    append(...kids) {
      for (const k of kids.flat(9)) {
        const node = k != null && typeof k === "object" ? k : String(k);
        if (typeof node === "object") { node.parentElement = this; this.children.push(node); }
        this.childNodes.push(node);
      }
    },
    replaceChildren(...kids) {
      this.children = kids.filter((k) => k != null && typeof k === "object");
      this.children.forEach((k) => (k.parentElement = this));
      this.childNodes = kids.map((k) => k != null && typeof k === "object" ? k : String(k));
    },
    addEventListener(type, fn) { (this.listeners[type] ||= []).push(fn); },
    querySelectorAll() { return []; },
    // Chrome focuses an editable element when a selection is set inside it.
    select() { document.activeElement = this; this.selected = true; },
    remove() {
      const p = this.parentElement;
      if (!p) return;
      p.children = p.children.filter((c) => c !== this);
      p.childNodes = p.childNodes.filter((c) => c !== this);
      this.parentElement = null;
    },
    focus() { document.activeElement = this; },
    showModal() { this.open = true; },
  };
}
const bySel = new Map();
let modalDialog = null; // document.querySelector("dialog:modal") answer
const textareas = [];
globalThis.document = {
  cookie: "",
  get activeElement() { return document._activeElement ?? null; },
  set activeElement(v) { document._activeElement = v; },
  body: fakeEl("body"),
  querySelector: (sel) => sel === "dialog:modal" ? modalDialog
    : (bySel.has(sel) ? bySel.get(sel) : bySel.set(sel, fakeEl(sel)).get(sel)),
  querySelectorAll: () => [],
  createElement: (t) => { const n = fakeEl(t); if (n.tagName === "TEXTAREA") textareas.push(n); return n; },
  createElementNS: (ns, t) => fakeEl(t),
  execCommand: (cmd) => { document._exec = { cmd, parent: textareas.at(-1)?.parentElement, tag: textareas.at(-1)?.tagName }; return document._execOk !== false; },
};
globalThis.location = { origin: "http://library.test" };
globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
globalThis.addEventListener = () => {};
globalThis.scrollTo = () => {};
// Plain HTTP on the LAN: the async clipboard API does not exist.
try { Object.defineProperty(globalThis, "navigator", { value: {}, configurable: true }); } catch {}
assert.ok(!globalThis.navigator?.clipboard, "the test premise needs navigator.clipboard absent");

/* ---------- load the real module ---------- */
await import("./clipshelf/static/clipshelf/core.js");
const { copyBtn } = await import("./clipshelf/static/clipshelf/core.js");
const bannerEl = bySel.get("#banner");
const body = document.body;

/* ---------- 1. no dialog open: the helper lives on body, focus returns ---------- */
{
  const btn = copyBtn(() => "pip install demo-clip", "Copy install");
  document.activeElement = btn; // a real click leaves focus on the pressed button
  textareas.length = 0;
  for (const fn of btn.listeners.click) await fn({});
  const ta = textareas.at(-1);
  assert.ok(ta, "the fallback must build a textarea helper");
  assert.equal(ta.value, "pip install demo-clip", "the helper must hold the copy text");
  assert.equal(ta.selected, true, "the helper text must be selected for execCommand");
  assert.deepEqual(document._exec, { cmd: "copy", parent: body, tag: "TEXTAREA" },
    "with no dialog open the helper must live on document.body during execCommand");
  assert.ok(!body.children.includes(ta) && !body.childNodes.includes(ta),
    "the helper must be removed after the copy");
  assert.equal(document.activeElement, btn, "focus must return to the copy button");
  assert.ok(btn.textContent.includes("Copied"), `the button must confirm the copy, got: ${btn.textContent}`);
}

/* ---------- 2. modal dialog open: the helper lives INSIDE the dialog ---------- */
{
  const dlg = fakeEl("dialog");
  dlg.showModal();
  modalDialog = dlg;
  const btn = copyBtn(() => "pip install demo-clip", "Copy install");
  document.activeElement = btn;
  textareas.length = 0;
  for (const fn of btn.listeners.click) await fn({});
  const ta = textareas.at(-1);
  assert.ok(ta, "the fallback must build a textarea helper");
  assert.deepEqual(document._exec, { cmd: "copy", parent: dlg, tag: "TEXTAREA" },
    "with a modal open the helper must be appended into the dialog during execCommand " +
    "(outside a modal everything is inert, so the copy silently keeps the old clipboard text)");
  assert.ok(!body.children.includes(ta) && !body.childNodes.includes(ta),
    "the helper must not be left on document.body");
  assert.ok(!dlg.children.includes(ta) && !dlg.childNodes.includes(ta),
    "the helper must be removed from the dialog after the copy");
  assert.equal(document.activeElement, btn, "focus must return to the copy button");
  modalDialog = null;
}

/* ---------- 3. execCommand refuses: sticky error banner, focus still returns ---------- */
{
  const btn = copyBtn(() => "pip install demo-clip", "Copy install");
  document.activeElement = btn;
  document._execOk = false;
  for (const fn of btn.listeners.click) await fn({});
  document._execOk = true;
  assert.ok(!bannerEl.hidden && bannerEl.className.split(/\s+/).includes("err"),
    "a refused copy must show the error banner");
  assert.ok(bannerEl.textContent.includes("did not allow the copy"),
    `the banner must tell the user to copy by hand, got: ${bannerEl.textContent}`);
  assert.equal(document.activeElement, btn, "focus must return to the copy button");
  assert.ok(!btn.textContent.includes("Copied"),
    "a refused copy must not relabel the button as Copied");
}

console.log("ok: the plain-HTTP copy fallback lives in the open modal dialog (or body) and focus returns to the button");
