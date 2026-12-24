/* Test the bookmarklet entry point and the controls on its status card.
   Run with node test_whatsapp_extract.mjs. The stub DOM has no network access. */
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { setImmediate } from "node:timers/promises";
import { createContext, Script } from "node:vm";

const source = readFileSync(new URL("./whatsapp-extract.js", import.meta.url), "utf8");
const bookmarklet = new Script(`void (() => {\n${source}\n})();`, { filename: "whatsapp-extract.js" });
const seenKey = "clipshelf-wa-seen";
const exportPrompt = "Which messages should go into the file?";

class Stub extends EventTarget {
  children = [];
  style = {};
  textContent = "";
  attributes = new Map();
  parentNode = null;

  constructor(tagName) { super(); this.tagName = tagName; }
  setAttribute(name, value) { this.attributes.set(name, String(value)); }
  getAttribute(name) { return this.attributes.get(name) ?? null; }
  append(...children) {
    for (const child of children) {
      child.remove();
      child.parentNode = this;
      this.children.push(child);
    }
  }
  replaceChildren(...children) {
    for (const child of this.children) child.parentNode = null;
    this.children = [];
    this.append(...children);
  }
  remove() {
    if (!this.parentNode) return;
    this.parentNode.children = this.parentNode.children.filter(child => child !== this);
    this.parentNode = null;
  }
  click() {
    const event = new Event("click");
    this.onclick?.(event);
    this.dispatchEvent(event);
  }
}

const all = node => [node, ...node.children.flatMap(all)];

// a promise the test settles by hand: holds a fake network step open so the
// close click lands while the run is inside that step
function deferred() {
  const gate = {};
  gate.promise = new Promise((ok, no) => { gate.ok = ok; gate.no = no; });
  return gate;
}

function tab({ fresh, gateLoad, gateImage, moduleError } = {}) {
  const body = new Stub("body");
  const find = predicate => all(body).find(predicate);
  const storage = new Map([[seenKey, '["earlier-message"]']]);
  const writes = [], downloads = [];
  let loads = 0;
  const msgs = Object.assign([], {
    msgLoadState: { noEarlierMsgs: false },
    getModelsArray() { return this; },
  });
  const chat = { active: true, formattedTitle: "Test chat", msgs };
  const modules = new Map([
    ["WAWebCollections", { Chat: { getModelsArray: () => [chat] } }],
    ["WAWebChatLoadMessages", {
      async loadEarlierMsgs({ chat: activeChat }) {
        assert.equal(activeChat, chat);
        loads++;
        if (moduleError) throw moduleError;
        if (msgs.length) return [];
        if (gateLoad) await gateLoad.promise;
        const batch = fresh ?? [
          { id: { id: "fresh-message" }, type: "chat", t: 1700000000, body: "A test message" },
        ];
        msgs.push(...batch);
        msgs.msgLoadState.noEarlierMsgs = true;
        return batch;
      },
    }],
    ["WAWebDownloadManager", { downloadManager: {
      downloadAndMaybeDecrypt: () => gateImage
        ? gateImage.promise
        : Promise.reject(new Error("no image gate in this stub")),
    } }],
  ]);
  const context = createContext({
    require(name) {
      assert.ok(modules.has(name), `unexpected WhatsApp module: ${name}`);
      return modules.get(name);
    },
    document: {
      body,
      getElementById: id => find(node => node.id === id) ?? null,
      createElement(tagName) {
        const node = new Stub(tagName);
        if (tagName === "a") node.addEventListener("click", () => downloads.push(node.download));
        return node;
      },
    },
    localStorage: {
      getItem: key => storage.get(key) ?? null,
      setItem(key, value) { writes.push([key, value]); storage.set(key, value); },
    },
    Blob,
    URL: class extends URL { static createObjectURL() { return "blob:whatsapp-test"; } },
    AbortSignal: { timeout: () => undefined },
    console: { log() {}, warn: console.warn, error: console.error },
  });
  context.window = context;

  function button(label) {
    const node = find(node => node.tagName === "button" &&
      (node.getAttribute("aria-label") ?? node.textContent) === label);
    assert.ok(node, `the status card shows ${label}`);
    return node;
  }

  return {
    writes, downloads, button,
    ledger: () => JSON.parse(storage.get(seenKey)),
    loads: () => loads,
    status: () => find(node => node.getAttribute("role") === "status")?.textContent ?? null,
    stat: (label) => {
      const dl = find(node => node.tagName === "dl");
      const i = dl?.children.findIndex(n => n.tagName === "dt" && n.textContent === label) ?? -1;
      return i < 0 ? null : dl.children[i + 1].textContent;
    },
    async bookmark() { bookmarklet.runInContext(context); await setImmediate(); },
    async click(label) { button(label).click(); await setImmediate(); },
  };
}

test("Close at Export cancels without a download or a ledger write", async () => {
  const run = tab();
  await run.bookmark();
  assert.equal(run.status(), exportPrompt);
  await run.click("Close");
  assert.equal(run.status(), "Cancelled");
  assert.deepEqual(run.downloads, []);
  assert.deepEqual(run.writes, []);
  assert.deepEqual(run.ledger(), ["earlier-message"]);
  run.button("Run again");

  await run.bookmark();
  assert.equal(run.status(), exportPrompt, "a later bookmark click starts a new run");
});

test("Close at Saved leaves the download attempt and does not write the ledger", async () => {
  const run = tab();
  await run.bookmark();
  await run.click("Export 1 new");
  assert.match(run.status(), /^Did your browser save /);
  assert.equal(run.downloads.length, 1);
  await run.click("Close");
  assert.equal(run.status(), "Not saved: nothing marked as exported");
  assert.equal(run.downloads.length, 1);
  assert.deepEqual(run.writes, []);
  assert.deepEqual(run.ledger(), ["earlier-message"]);
  run.button("Run again");
});

test("A repeat bookmark click preserves the first prompt and Saved writes the ledger once", async () => {
  const run = tab();
  await run.bookmark();
  assert.equal(run.status(), exportPrompt);
  const confirm = run.button("Export 1 new");
  const cancel = run.button("Cancel");
  const loads = run.loads();

  await run.bookmark();
  assert.equal(run.status(), exportPrompt);
  assert.ok(run.button("Export 1 new") === confirm, "the original Export button stays in the card");
  assert.ok(run.button("Cancel") === cancel, "the original Cancel button stays in the card");
  assert.equal(run.loads(), loads, "a repeat click does not start another history load");

  confirm.click();
  await setImmediate();
  assert.match(run.status(), /^Did your browser save /);
  assert.equal(run.downloads.length, 1);
  assert.deepEqual(run.writes, [], "the ledger still waits for Saved");
  await run.click("Saved");
  assert.equal(run.status(), "Done");
  assert.deepEqual(run.writes, [[seenKey, '["earlier-message","fresh-message"]']]);
  assert.deepEqual(run.ledger(), ["earlier-message", "fresh-message"]);
  run.button("Run again");
});

test("Export all redoes exported messages and keeps one ledger entry each", async () => {
  const run = tab();
  await run.bookmark();
  await run.click("Export 1 new");
  await run.click("Saved");
  assert.deepEqual(run.ledger(), ["earlier-message", "fresh-message"]);

  await run.click("Run again");
  assert.equal(run.status(), exportPrompt);
  assert.throws(() => run.button("Export 1 new"), /shows Export 1 new/, "nothing is new any more");
  await run.click("Export all 1");
  assert.match(run.status(), /^Did your browser save /);
  assert.equal(run.downloads.length, 2, "the full export writes a second file");
  await run.click("Saved");
  assert.equal(run.status(), "Done");
  assert.deepEqual(run.ledger(), ["earlier-message", "fresh-message"]);
});

test("Close during the history load stops the run: no card, no file, no ledger write", async () => {
  const gateLoad = deferred();
  const run = tab({
    fresh: ["a", "b", "c"].map((body, i) => ({ id: { id: `m-${i}` }, type: "chat", t: 1700000000 + i, body })),
    gateLoad,
  });
  await run.bookmark();
  assert.equal(run.status(), "Loading this browser's history");
  await run.click("Close");
  assert.equal(run.status(), null, "the card does not come back while the load pends");
  assert.deepEqual(run.writes, []);

  gateLoad.ok();
  await setImmediate();
  assert.equal(run.status(), null, "no later show() rebuilds the card");
  assert.equal(run.loads(), 1, "the history loop stopped after the close");
  assert.deepEqual(run.downloads, [], "no file is produced");
  assert.deepEqual(run.writes, []);
  assert.deepEqual(run.ledger(), ["earlier-message"]);
});

test("Close during the message loop stops the export: no card, no file, no ledger write", async () => {
  const gateImage = deferred();
  const run = tab({
    fresh: [
      { id: { id: "img-1" }, type: "image", t: 1700000001 },
      { id: { id: "m-2" }, type: "chat", t: 1700000002, body: "second https://one.example" },
      { id: { id: "m-3" }, type: "chat", t: 1700000003, body: "third https://two.example" },
    ],
    gateImage,
  });
  await run.bookmark();
  assert.equal(run.status(), exportPrompt);
  await run.click("Export 3 new");
  assert.equal(run.status(), "Exporting 3 messages",
    "the live region holds the milestone, not the per-message counter");
  assert.equal(run.stat("message"), "1 of 3, downloading the image",
    "the counter sits outside the live region");
  await run.click("Close");
  assert.equal(run.status(), null, "the card does not come back while the download pends");
  assert.deepEqual(run.downloads, []);

  gateImage.ok(new Uint8Array([65, 65, 65, 61]));
  await setImmediate();
  assert.equal(run.status(), null, "no later show() rebuilds the card");
  assert.deepEqual(run.downloads, [], "no file is produced");
  assert.deepEqual(run.writes, []);
  assert.deepEqual(run.ledger(), ["earlier-message"]);
});

test("A TypeError names the renamed-module cause and offers no retry", async () => {
  const run = tab({
    moduleError: new TypeError("WAWebChatLoadMessages.loadEarlierMsgs is not a function"),
  });
  await run.bookmark();
  assert.equal(run.status(),
    "WhatsApp changed its page code. Get the current whatsapp-extract.js.",
    "the card names the cause and the fix, not the raw exception text");
  assert.throws(() => run.button("Retry"), /shows Retry/, "a retry cannot fix a renamed module");
  assert.deepEqual(run.writes, [], "the failed run touches no ledger");
  assert.deepEqual(run.downloads, []);
  assert.deepEqual(run.ledger(), ["earlier-message"]);
  await run.click("Close");
  assert.equal(run.status(), null, "the card stays closed");
});
