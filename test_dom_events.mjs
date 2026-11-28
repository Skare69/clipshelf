/* test_dom_events.mjs — DOM event handling in core.js and panels.js.
   Run from the repository root:
       node test_dom_events.mjs
   Imports the real modules against a minimal DOM stub and checks that core.js
   builds elements whose handlers replace inline attributes. Uses node: builtins only. */
import assert from "node:assert/strict";

class TestElement extends EventTarget {
  attributes = new Map();
  dataset = {}; children = []; hidden = false; value = ""; open = false;
  setAttribute(name, value) { this.attributes.set(name, String(value)); }
  hasAttribute(name) { return this.attributes.has(name); }
  removeAttribute(name) { this.attributes.delete(name); }
  contains() { return false; }
  getAnimations() { return []; }
  append() {} replaceChildren() {} closest() { return null; }
  matches() { return false; }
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
  createElement: () => new TestElement(),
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

const { el } = await import("./clipshelf/static/clipshelf/core.js");
await import("./clipshelf/static/clipshelf/panels.js");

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
