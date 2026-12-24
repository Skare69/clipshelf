// whatsapp-extract.js — paste into the DevTools console of a web.whatsapp.com
// tab with the chat open (your "message yourself" chat, or any other). To
// re-run later, save it once as a DevTools snippet (Sources → Snippets) and
// run it with Ctrl+Enter. Or use it as a bookmark:
//   node whatsapp-extract.js bookmarklet
// writes whatsapp-bookmarklet.html; open it and drag its button to the
// bookmarks bar, then click the bookmark in the WhatsApp tab.
// The bookmark ignores repeat clicks while an export is active.
//
// Engine: WhatsApp Web's own message store (window.require), not the DOM:
// full text, exact timestamps and media keys, no scrolling or "Read more"
// scraping. It loads the whole chat: local history first, then it clicks
// WhatsApp's "get older messages from your phone" button until the chat
// start (keep the phone online). Images download decrypted; expired ones are
// re-requested from the phone, as a click on them in the UI does.
//
// Downloads whatsapp-<time>.json in the clipshelf library.json import shape:
//   links    every URL in a message (the server fetches the page), and every
//            image as base64 under https://web.whatsapp.com/?msg=<id>
//   prompts  text with no URL and no image (clipshelf keeps URL-less text
//            only as prompts)
// Every entry has `found`: the message time (ISO 8601, UTC).
// Import: clipshelf web UI → Import → choose the file.
//
// Incremental: exported message ids stay in this browser's localStorage, so
// the next run offers only messages it has not exported yet. Logging out of
// WhatsApp Web clears that list. The run also offers "Compare with files"
// (pick earlier export files: only messages that none of them holds) and
// "Export all" (the whole chat).
// Close on any question has the same effect as Cancel or the negative
// button. The × during a run stops the export: the card stays closed, no
// file is downloaded, and no message is marked as exported.
// Messages count as exported only after you confirm that the browser saved
// the file: Chrome holds a tab's second automatic download until you allow
// it, and a Save dialog can be cancelled. WhatsApp changes its internals
// without notice: a TypeError here usually means a renamed module.

const URL_RE = /https?:\/\/[^\s<>"'`]+/gi; // clipshelf services.URL_PATTERN
const SEEN_KEY = "clipshelf-wa-seen";
const RUN_KEY = Symbol.for("clipshelf.whatsappExport.running");
// set by the card's × while a run is in progress: the run stops without a
// file, the seen ledger stays unchanged, and the card stays closed. Reset
// by run(), so the next bookmark click starts a clean run.
let aborted = false;
// ponytail: one run stays below the default 32 MiB import ceiling
// (CLIPSHELF_MAX_IMPORT_BYTES); the rest waits for the next run. Lower this
// if your server's ceiling is smaller.
const FILE_BUDGET = 30e6;
// mirrors clipshelf services.MAX_IMPORT_ITEMS: the server rejects an upload
// with more link and prompt entries than this
const ITEM_BUDGET = 5000;
// mirrors clipshelf services.MAX_IMPORT_MEDIA_ITEMS: the server rejects an
// upload with more entries that carry images than this
const MEDIA_ITEM_BUDGET = 1000;
// mirrors clipshelf services.MAX_IMPORT_MEDIA_FILES: the server rejects an
// upload with more images in total than this
const MEDIA_FILE_BUDGET = 16000;
// mirrors clipshelf lib.MAX_URL_LENGTH: the server refuses a longer URL
const MAX_URL_LENGTH = 2048;

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const iso = (t) => new Date(t * 1000).toISOString();

// clipshelf services._extract_urls: strip trailing punctuation, keep
// balanced closing parentheses
function cleanUrl(match) {
  let url = match.replace(/[.,;:!?\]}"']+$/, "");
  const trailing = url.length - url.replace(/\)+$/, "").length;
  if (trailing) {
    let balance = 0;
    for (const ch of url.slice(0, -trailing))
      if (ch === "(") balance++;
      else if (ch === ")" && balance) balance--;
    if (trailing > balance) url = url.slice(0, balance - trailing);
  }
  return url;
}

// Pre-drop of rows the server obviously refuses (services._require_url:
// http(s) with a non-empty host, at most lib.MAX_URL_LENGTH). WHATWG new URL
// is stricter and looser than Python's urlsplit in places, but that no longer
// matters: the server skips a refused URL and names it in the import
// record's manifest instead of failing the whole upload, so a mismatch here
// costs one skipped row, never a lost upload.
function serverTakes(url) {
  // Python's len counts Unicode code points, not UTF-16 code units.
  if (url.length > MAX_URL_LENGTH) {
    let length = 0;
    for (const _ of url) {
      if (++length > MAX_URL_LENGTH) return false;
    }
  }
  try {
    const { protocol, hostname } = new URL(url);
    return (protocol === "http:" || protocol === "https:") && hostname !== "";
  } catch {
    return false;
  }
}

// one message -> [section, key, entry] rows of the library.json import
function entriesFor({ id, t, text = "", title = "", imageB64 = null }) {
  const found = iso(t);
  const urls = [...new Set((text.match(URL_RE) || []).map(cleanUrl))]
    .filter(serverTakes);
  const desc = text.replace(URL_RE, "").trim() ? text : undefined;
  const rows = urls.map((url) => [
    "links", url, { title: (urls.length === 1 && title) || undefined, desc, found },
  ]);
  if (imageB64)
    rows.push(["links", `https://web.whatsapp.com/?msg=${id}`,
      { desc: text || undefined, found, images: [{ b64: imageB64 }] }]);
  else if (!urls.length && text.trim()) rows.push(["prompts", id, { text, found }]);
  return rows;
}

// the export loop's per-message row choice, shared with the self-test so
// the test runs the same code instead of a copy of it
function rowsFor(m, imageB64) {
  if (m.type !== "chat" && m.type !== "image") {
    // a video/document caption can still carry links: export those rows
    return m.caption
      ? entriesFor({ id: m.id.id, t: m.t, text: m.caption }).filter(([s]) => s === "links")
      : [];
  }
  return entriesFor({ id: m.id.id, t: m.t, title: m.title || "", imageB64,
    text: (m.type === "image" ? m.caption : m.body) || "" });
}

// true when earlier export files (their link and prompt keys) already hold
// every row this message makes; an image counts by its own ?msg= key, so an
// image that failed before is exported again
function inFiles(m, keys) {
  if (m.type === "image") return keys.has(`https://web.whatsapp.com/?msg=${m.id.id}`);
  return rowsFor(m, null).every(([, key]) => keys.has(key));
}

// link and prompt keys of the export files the user picks; null = no file
async function keysFromFiles() {
  const input = Object.assign(document.createElement("input"),
    { type: "file", accept: ".json,application/json", multiple: true });
  const files = await new Promise((resolve) => {
    input.onchange = () => resolve([...input.files]);
    input.oncancel = () => resolve([]);
    input.click();
  });
  if (!files.length) return null;
  const keys = new Set();
  for (const file of files) {
    let data;
    try {
      data = JSON.parse(await file.text());
    } catch {
      throw new Error(`${file.name} is not an export file`);
    }
    for (const section of ["links", "prompts"])
      for (const key of Object.keys(data?.[section] ?? {})) keys.add(key);
  }
  return keys;
}

// add one message's rows to `out` under both budgets; null = a budget would
// be crossed (the caller stops, the message stays for the next run). The
// first message always fits (bytes === 0): one message never holds thousands
// of links.
function applyRows(rows, out, bytes, nItems) {
  const size = new Blob([JSON.stringify(rows)]).size;
  const add = rows.filter(([s, k]) => (s === "links" || s === "prompts") && !(k in out[s])).length;
  const media = (entries) => {
    let n = 0, files = 0;
    for (const e of entries) if (e.images?.length) { n++; files += e.images.length; }
    return [n, files];
  };
  const [haveItems, haveFiles] = media(Object.values(out.links));
  const [addItems, addFiles] = media(rows
    .filter(([s, k]) => s === "links" && !(k in out.links)).map(([, , e]) => e));
  if (bytes && (bytes + size > FILE_BUDGET || nItems + add > ITEM_BUDGET
    || haveItems + addItems > MEDIA_ITEM_BUDGET || haveFiles + addFiles > MEDIA_FILE_BUDGET)) return null;
  for (const [section, key, entry] of rows) out[section][key] ??= entry;
  return [add, size];
}

// on-page status box: a bookmark run has no console open. Drawn as a
// clipshelf label (DESIGN.md tokens): white label, 1 px edge, routing
// block head, bold field names, dashed perforation, red only on errors,
// parcel yellow only on the next action. actions: [label, onClick, signal],
// or [label, {href, download}] for a download link.
function show(now, stats = {}, { error = false, actions = [], onClose } = {}) {
  const make = (name, style, text = "") => {
    const node = document.createElement(name);
    Object.assign(node.style, style);
    node.textContent = text;
    return node;
  };
  let box = document.getElementById("clipshelf-wa");
  if (!box) {
    // closed with × during a run: the stop holds, no rebuild
    if (aborted) return;
    box = make("section", {
      position: "fixed", right: "24px", bottom: "24px", zIndex: 2147483647, width: "320px",
      boxSizing: "border-box", padding: "12px 12px 14px 16px", colorScheme: "light dark",
      background: "light-dark(#FFFFFF, #1A1D22)", color: "light-dark(#15171A, #EEF0F3)",
      border: "1px solid light-dark(#BCC2CA, #454C56)", borderRadius: "6px",
      fontFamily: 'Archivo, system-ui, -apple-system, "Segoe UI", Roboto, sans-serif',
      fontSize: "14px", lineHeight: "1.4", textAlign: "left",
    });
    box.id = "clipshelf-wa";
    box.setAttribute("aria-label", "clipshelf export");
    const head = make("div", { display: "flex", alignItems: "center", justifyContent: "space-between" });
    const close = make("button", {
      width: "32px", height: "32px", padding: "0", border: "1px solid transparent",
      borderRadius: "4px", background: "none", color: "inherit", fontSize: "20px", cursor: "pointer",
    }, "×");
    close.setAttribute("aria-label", "Close");
    head.append(make("div", {
      fontSize: "20px", fontWeight: "800", fontStretch: "70%", textTransform: "uppercase",
      letterSpacing: ".02em", lineHeight: "1",
    }, "WhatsApp export"), close);
    const status = make("div", { fontWeight: "500", margin: "6px 0 10px" });
    status.setAttribute("role", "status");
    const fields = make("dl", {
      gridTemplateColumns: "auto 1fr", gap: "4px 12px", margin: "0", paddingTop: "10px",
      borderTop: "1px dashed light-dark(#BCC2CA, #454C56)", fontSize: "13px",
      fontVariantNumeric: "tabular-nums",
    });
    const buttons = make("div", { flexWrap: "wrap", gap: "8px", marginTop: "12px" });
    box.append(head, status, fields, buttons);
    document.body.append(box);
  }
  const [head, status, fields, buttons] = box.children;
  const [, close] = head.children;
  close.onclick = () => { box.remove(); if (onClose) onClose(); else aborted = true; };
  const label = now.charAt(0).toUpperCase() + now.slice(1);
  // role="status" announces every change: leave equal text alone, so the
  // repeated show() calls of one phase do not re-announce it
  if (status.textContent !== label) status.textContent = label;
  status.style.color = error ? "light-dark(#C0172B, #FF7A7A)" : "";
  const rows = Object.entries(stats);
  fields.replaceChildren(...rows.flatMap(([k, v]) => [
    make("dt", { fontWeight: "700", color: "light-dark(#4A5059, #B2B9C3)" }, k),
    make("dd", { margin: "0", whiteSpace: "pre-wrap", overflowWrap: "anywhere" }, String(v)),
  ]));
  fields.style.display = rows.length ? "grid" : "none";
  buttons.replaceChildren(...actions.map(([label, onClick, signal]) => {
    const link = typeof onClick !== "function";
    const button = make(link ? "a" : "button", {
      display: "inline-flex", alignItems: "center", boxSizing: "border-box",
      minHeight: "32px", padding: "0 14px", borderRadius: "4px", cursor: "pointer",
      font: "inherit", fontWeight: signal ? "700" : "600", textDecoration: "none",
      border: `1px solid ${signal ? "light-dark(#15171A, #FFC629)" : "light-dark(#767E88, #7D8590)"}`,
      background: signal ? "#FFC629" : "light-dark(#FFFFFF, #1A1D22)",
      color: signal ? "#15171A" : "inherit",
    }, label);
    if (link) return Object.assign(button, onClick);
    // one answer per question: the buttons go away on the first click
    button.onclick = () => { buttons.replaceChildren(); onClick(); };
    return button;
  }));
  buttons.style.display = actions.length ? "flex" : "none";
  console.log(`whatsapp-extract: ${now}`);
}

// the card's own yes/no in place of confirm(): true = the signal button
const ask = (now, stats, yes, no, more = []) => new Promise((resolve) => {
  const cancel = () => resolve(false);
  show(now, stats, { onClose: cancel, actions: [[yes, () => resolve(true), true], [no, cancel], ...more] });
});

// the button WhatsApp renders above the first message while older history
// stays on the phone; found by position, not by its localized text
async function olderMessagesButton() {
  for (let i = 0; i < 6; i++) {
    const panel = document.querySelector('[data-testid="conversation-panel-messages"]');
    if (!panel) return null;
    panel.scrollTop = 0;
    await sleep(700);
    const first = panel.querySelector("[data-id]");
    const button = first && [...panel.querySelectorAll("button")].find(
      (b) => b.compareDocumentPosition(first) & Node.DOCUMENT_POSITION_FOLLOWING);
    if (button) return button;
  }
  return null;
}

// local history first, then the phone's history until the chat start;
// false = stopped early (phone offline, no button, or the run was closed)
async function loadWholeChat(chat) {
  const { loadEarlierMsgs } = window.require("WAWebChatLoadMessages");
  const loaded = () => ({ "messages loaded": chat.msgs.length,
    "back to": chat.msgs.length ? iso(chat.msgs.at(0).t).slice(0, 10) : "-" });
  for (;;) {
    if (aborted) return false;
    show("loading this browser's history", loaded());
    while ((await loadEarlierMsgs({ chat }))?.length) {
      if (aborted) return false;
      show("loading this browser's history", loaded());
    }
    if (chat.msgs.msgLoadState.noEarlierMsgs) return true;
    const button = await olderMessagesButton();
    if (!button) return false;
    const oldest = chat.msgs.at(0)?.t;
    show("asking the phone for older messages", loaded());
    button.click();
    let more = false;
    for (let s = 0; s < 30 && !more; s++) {
      await sleep(1000);
      await loadEarlierMsgs({ chat });
      more = chat.msgs.at(0)?.t < oldest;
      if (aborted) return false;
    }
    if (!more) return false;
  }
}

// decrypted bytes; a CDN 404 (media older than ~30 days) asks the phone to
// re-upload first, as a click on the image in the UI does
async function imageBytes(m) {
  const { downloadManager } = window.require("WAWebDownloadManager");
  const qpl = { addAnnotations() { return this; }, addPoint() { return this; } };
  const get = () => downloadManager.downloadAndMaybeDecrypt({
    directPath: m.directPath, encFilehash: m.encFilehash, filehash: m.filehash,
    mediaKey: m.mediaKey, mediaKeyTimestamp: m.mediaKeyTimestamp, type: m.type,
    mimetype: m.mimetype, signal: AbortSignal.timeout(60e3), downloadQpl: qpl,
  });
  try {
    return await get();
  } catch {
    await Promise.race([
      m.downloadMedia({ downloadEvenIfExpensive: true, rmrReason: 1, isUserInitiated: true }),
      sleep(60e3).then(() => { throw new Error("the phone did not re-upload it within 60 s"); }),
    ]);
    return await get();
  }
}

async function whatsappExtract() {
  if (typeof window.require !== "function")
    throw new Error("run this in an open web.whatsapp.com tab");
  const chat = window.require("WAWebCollections").Chat.getModelsArray().find((c) => c.active);
  if (!chat) throw new Error("open the chat first, then run this again");
  const complete = await loadWholeChat(chat);
  if (aborted) return { file: null, note: "stopped" };
  const seen = new Set(JSON.parse(localStorage.getItem(SEEN_KEY) || "[]"));
  const all = chat.msgs.getModelsArray();
  const unseen = all.filter((m) => !seen.has(m.id.id));
  // new = this browser's list of exported messages; files = a delta against
  // earlier export files (another browser, or the list was cleared); all =
  // a full export
  const mode = await new Promise((resolve) => show("Which messages should go into the file?", {
    chat: chat.formattedTitle, "back to": all.length ? iso(all[0].t).slice(0, 10) : "-",
    "whole chat": complete ? "yes" : "no: older messages stay on the phone",
    "new since the last run": unseen.length,
  }, { onClose: () => resolve(null), actions: [
    ...(unseen.length ? [[`Export ${unseen.length} new`, () => resolve("new"), true]] : []),
    ["Compare with files", () => resolve("files"), !unseen.length],
    [`Export all ${all.length}`, () => resolve("all")],
    ["Cancel", () => resolve(null)],
  ] }));
  if (!mode) return { file: null, note: "cancelled" };
  let fresh = mode === "all" ? all : unseen;
  if (mode === "files") {
    const keys = await keysFromFiles();
    if (!keys) return { file: null, note: "no file chosen" };
    fresh = all.filter((m) => !inFiles(m, keys));
  }
  if (!fresh.length) return { file: null, note: "nothing new since the last export" };

  const out = { links: {}, prompts: {} };
  const done = [], skipped = [], failed = [], failedIds = [];
  let bytes = 0, nItems = 0, full = false;
  const stats = () => ({
    links: Object.keys(out.links).length, prompts: Object.keys(out.prompts).length,
    "file size": `${(bytes / 1e6).toFixed(1)} MB`, skipped: skipped.length, failed: failed.length,
  });
  const phase = `exporting ${fresh.length} message${fresh.length === 1 ? "" : "s"}`;
  for (const [i, m] of fresh.entries()) {
    if (aborted) break; // the card's × stops the run mid-loop
    // the live region holds the milestone ("Exporting N messages") once;
    // the per-message counter sits in the stats, outside role="status"
    show(phase, {
      message: `${i + 1} of ${fresh.length}${m.type === "image" ? ", downloading the image" : ""}`,
      ...stats(),
    });
    let rows;
    if (m.type !== "chat" && m.type !== "image") {
      skipped.push(`${m.type} ${iso(m.t)}`); // reported once, then marked done
      rows = rowsFor(m, null);
    } else {
      let imageB64 = null;
      if (m.type === "image") {
        try {
          imageB64 = new Uint8Array(await imageBytes(m)).toBase64();
        } catch (e) {
          failed.push(`image ${iso(m.t)}: ${e?.message ?? e}`); // not done: retried next run
          failedIds.push(m.id.id);
          continue;
        }
      }
      rows = rowsFor(m, imageB64);
    }
    const applied = applyRows(rows, out, bytes, nItems);
    if (!applied) { full = true; break; }
    nItems += applied[0];
    bytes += applied[1];
    done.push(m.id.id);
  }
  if (aborted) return { file: null, note: "stopped" };

  let file = null, download = null;
  if (Object.keys(out.links).length || Object.keys(out.prompts).length) {
    file = `whatsapp-${new Date().toISOString().slice(0, 19).replace(/[T:]/g, "-")}.json`;
    // shortcut: the blob URL lives until the tab reloads, so the card's
    // link works after the run; revoke it if runs ever pile up
    download = { href: URL.createObjectURL(new Blob([JSON.stringify(out, null, 1)],
      { type: "application/json" })), download: file };
    Object.assign(document.createElement("a"), download).click();
    // ponytail: the browser never reports a blocked or cancelled save, so ask
    if (!await ask(`Did your browser save ${file}? "Saved" marks ${done.length} message(s) ` +
        "as exported. \"Not saved\" exports them again next run.", stats(), "Saved", "Not saved",
        [["Download", download]]))
      return { file: null, note: "not saved: nothing marked as exported" };
  }
  // a file delta or a full export can redo messages this list already has
  localStorage.setItem(SEEN_KEY, JSON.stringify([...new Set([...seen, ...done])]));
  const summary = {
    file, messages: done.length, links: Object.keys(out.links).length,
    prompts: Object.keys(out.prompts).length, skipped, failed, failedIds,
    complete, budgetReached: full, download,
  };
  console.log("whatsapp-extract:", summary);
  if (full) console.warn("budget reached (items or bytes): run again for the remaining messages");
  return summary;
}

// every end state offers the next run: after an error, a cancel, a full
// file, or the phone's older messages
const run = async () => {
  if (window[RUN_KEY]) return;
  window[RUN_KEY] = true;
  aborted = false;
  try {
    const s = await whatsappExtract();
    show(s.note ?? "done", s.note ? {} : {
      file: s.file ?? "none", messages: s.messages, links: s.links, prompts: s.prompts,
      skipped: s.skipped.length, "failed (retried next run)": s.failed.length,
      // distinct reasons without the "image <time>: " prefix: one bad module
      // fails every image the same way
      ...(s.failed.length && { "why it failed": [...new Set(
        s.failed.map((f) => f.replace(/^\S+ \S+: /, "")))].slice(0, 3).join("\n") }),
      "whole chat": s.complete ? "yes" : "no: keep the phone online and run again",
      ...(s.budgetReached && { "file full": "run again for the rest" }),
    }, { actions: [["Run again", run, true], ...(s.download ? [["Download", s.download]] : []),
      // an image the phone no longer has fails with the same 404 on every
      // run; on the user's click this marks it done without exporting it
      ...(s.failedIds?.length ? [[`Skip ${s.failedIds.length} failed`, () => {
        const seen = JSON.parse(localStorage.getItem(SEEN_KEY) || "[]");
        localStorage.setItem(SEEN_KEY, JSON.stringify([...new Set([...seen, ...s.failedIds])]));
        show(`${s.failedIds.length} failed message(s) will not be tried again`, {},
          { actions: [["Run again", run, true]] });
      }]] : [])] });
  } catch (e) {
    console.error("whatsapp-extract:", e);
    // a TypeError usually means a renamed module (see the header): no retry
    // can fix that, only the current whatsapp-extract.js can
    if (e?.name === "TypeError") {
      show("WhatsApp changed its page code. Get the current whatsapp-extract.js.",
        {}, { error: true });
    } else {
      show(`${e?.message ?? e}`, {}, { error: true, actions: [["Retry", run, true]] });
    }
  } finally {
    delete window[RUN_KEY];
  }
};
if (typeof document !== "undefined") void run();

// self-test: node whatsapp-extract.js   (pure helpers, no WhatsApp needed)
if (typeof document === "undefined" && typeof module !== "undefined") {
  const assert = require("assert");
  const rows = (msg) => JSON.parse(JSON.stringify(entriesFor({ id: "ID", t: 0, ...msg })));
  const found = "1970-01-01T00:00:00.000Z";
  assert.strictEqual(cleanUrl("https://a.example/x)."), "https://a.example/x");
  assert.strictEqual(cleanUrl("https://w.example/Foo_(bar))"), "https://w.example/Foo_(bar)");
  assert.strictEqual(cleanUrl('https://a.example/x?q=1",'), "https://a.example/x?q=1");
  // the server skips a refused URL and names it in the manifest instead of
  // failing the whole upload: entriesFor pre-drops only what WHATWG already
  // rejects (no host, oversized); a WHATWG-parsed row ships and the server
  // decides, so a text of only dropped URLs stays a prompt
  assert.strictEqual(serverTakes("https://a.example/x"), true);
  assert.strictEqual(serverTakes("https://"), false);
  assert.strictEqual(serverTakes("tel:+15551234"), false);
  assert.strictEqual(serverTakes("https://[x"), false);
  assert.strictEqual(serverTakes("https://[1.2.3.4]/x"), false);
  assert.strictEqual(serverTakes("https://[::1]/x"), true);
  const longUrl = `https://g.example/?q=${"x".repeat(2100)}`;
  assert.strictEqual(serverTakes(longUrl), false);
  assert.deepStrictEqual(rows({ text: `broken (https://) and ${longUrl}` }),
    [["prompts", "ID", { text: `broken (https://) and ${longUrl}`, found }]]);
  const unicodePrefix = "https://e.example/";
  const unicodeUrl = unicodePrefix + "😀".repeat(1050);
  const limitUrl = unicodePrefix + "😀".repeat(2048 - unicodePrefix.length);
  const overLimitUrl = limitUrl + "😀";
  assert.deepStrictEqual(rows({ text: unicodeUrl }), [["links", unicodeUrl, { found }]]);
  assert.deepStrictEqual(rows({ text: limitUrl }), [["links", limitUrl, { found }]]);
  assert.deepStrictEqual(rows({ text: overLimitUrl }),
    [["prompts", "ID", { text: overLimitUrl, found }]]);
  // urlsplit reads an empty netloc where WHATWG reads a host: the row ships
  // and the server skips it with a manifest warning
  assert.strictEqual(serverTakes("https:///foo"), true);
  assert.deepStrictEqual(rows({ text: "see https:///foo bar" }),
    [["links", "https:///foo", { desc: "see https:///foo bar", found }]]);
  // good links in the same message still export, with the full text as desc
  assert.deepStrictEqual(
    rows({ text: `good https://d.example and broken (https://) and ${longUrl}` }),
    [["links", "https://d.example",
      { desc: `good https://d.example and broken (https://) and ${longUrl}`, found }]]);
  // a bare link: no desc, the preview title rides along
  assert.deepStrictEqual(rows({ text: "https://vm.tiktok.com/Z1/", title: "Clip" }),
    [["links", "https://vm.tiktok.com/Z1/", { title: "Clip", found }]]);
  // text around links: kept as desc; one row per distinct URL, no title guess
  assert.deepStrictEqual(rows({ text: "see (https://a.example/x) and https://b.example https://b.example", title: "T" }), [
    ["links", "https://a.example/x", { desc: "see (https://a.example/x) and https://b.example https://b.example", found }],
    ["links", "https://b.example", { desc: "see (https://a.example/x) and https://b.example https://b.example", found }],
  ]);
  // URL-less text: a prompt keyed by message id; blank text: nothing
  assert.deepStrictEqual(rows({ text: "ASD-STE100" }), [["prompts", "ID", { text: "ASD-STE100", found }]]);
  assert.deepStrictEqual(rows({ text: "  " }), []);
  // image: own entry under the message key; a caption URL still gets fetched
  assert.deepStrictEqual(rows({ imageB64: "AAA=" }),
    [["links", "https://web.whatsapp.com/?msg=ID", { found, images: [{ b64: "AAA=" }] }]]);
  assert.deepStrictEqual(rows({ imageB64: "AAA=", text: "https://c.example" }), [
    ["links", "https://c.example", { found }],
    ["links", "https://web.whatsapp.com/?msg=ID", { desc: "https://c.example", found, images: [{ b64: "AAA=" }] }],
  ]);
  // budgets: applyRows stops before crossing either budget; the first
  // message always fits
  const linkRows = (n, tag) => Array.from({ length: n }, (_, i) =>
    ["links", `https://${tag}.example/${i}`, { found }]);
  {
    const out = { links: {}, prompts: {} };
    // the first message always fits, even a full cap of links at once
    assert.strictEqual(applyRows(linkRows(ITEM_BUDGET, "a"), out, 0, 0)[0], ITEM_BUDGET);
    // one link over the cap: stop, add nothing
    assert.strictEqual(applyRows(linkRows(1, "b"), out, 1, ITEM_BUDGET), null);
    assert.strictEqual(Object.keys(out.links).length, ITEM_BUDGET);
    // at the cap exactly: admitted
    const out2 = { links: {}, prompts: {} };
    assert.strictEqual(applyRows(linkRows(ITEM_BUDGET - 1, "a"), out2, 0, 0)[0], ITEM_BUDGET - 1);
    assert.strictEqual(applyRows(linkRows(1, "b"), out2, 1, ITEM_BUDGET - 1)[0], 1);
    assert.strictEqual(Object.keys(out2.links).length, ITEM_BUDGET);
    // the byte budget stops too
    assert.strictEqual(applyRows(linkRows(1, "c"), { links: {}, prompts: {} }, FILE_BUDGET, 0), null);
  }
  // media budgets: entries with images, and images in total
  {
    const imageRows = (n, tag, k = 1) => Array.from({ length: n }, (_, i) =>
      ["links", `https://web.whatsapp.com/?msg=${tag}${i}`,
        { found, images: Array.from({ length: k }, () => ({ b64: "AAA=" })) }]);
    const out = { links: {}, prompts: {} };
    assert.strictEqual(applyRows(imageRows(MEDIA_ITEM_BUDGET - 1, "a"), out, 0, 0)[0], MEDIA_ITEM_BUDGET - 1);
    // at the cap exactly: admitted
    assert.strictEqual(applyRows(imageRows(1, "b"), out, 1, MEDIA_ITEM_BUDGET - 1)[0], 1);
    // one more image row: stop, add nothing; it waits for the next run
    assert.strictEqual(applyRows(imageRows(1, "c"), out, 1, MEDIA_ITEM_BUDGET), null);
    assert.strictEqual(Object.keys(out.links).length, MEDIA_ITEM_BUDGET);
    // plain link rows still fit: they are not media items
    assert.strictEqual(applyRows(linkRows(1, "d"), out, 1, MEDIA_ITEM_BUDGET)[0], 1);
    // image total: at the cap admitted, one image over stops
    const per = MEDIA_FILE_BUDGET / 16;
    const out2 = { links: {}, prompts: {} };
    assert.strictEqual(applyRows(imageRows(16, "e", per), out2, 0, 0)[0], 16);
    assert.strictEqual(applyRows(imageRows(1, "f"), out2, 1, 16), null);
    assert.strictEqual(Object.keys(out2.links).length, 16);
  }
  // delta against earlier files: a message is in them when every row it
  // makes is; an image only by its own key, so a failed image comes back
  {
    const keys = new Set(["https://a.example/x", "P1", "https://web.whatsapp.com/?msg=I1"]);
    const msg = (id, type, extra) => ({ id: { id }, t: 0, type, ...extra });
    assert.strictEqual(inFiles(msg("L1", "chat", { body: "see https://a.example/x" }), keys), true);
    assert.strictEqual(inFiles(msg("L2", "chat",
      { body: "https://a.example/x https://b.example" }), keys), false);
    assert.strictEqual(inFiles(msg("P1", "chat", { body: "a note" }), keys), true);
    assert.strictEqual(inFiles(msg("P2", "chat", { body: "a note" }), keys), false);
    assert.strictEqual(inFiles(msg("I1", "image", { caption: "https://b.example" }), keys), true);
    assert.strictEqual(inFiles(msg("I2", "image", {}), keys), false);
    // a video with no caption makes no rows: nothing to export again
    assert.strictEqual(inFiles(msg("V1", "video", {}), keys), true);
  }
  // the export loop's own row choice through rowsFor: a video caption
  // exports its link row only (never a prompt row), a caption-less video
  // exports nothing, a chat message keeps its prompt row
  const loop = (msg) => JSON.parse(JSON.stringify(rowsFor({ id: { id: "V1" }, t: 0, ...msg })));
  assert.deepStrictEqual(loop({ type: "video", caption: "watch https://d.example" }),
    [["links", "https://d.example", { desc: "watch https://d.example", found }]]);
  assert.deepStrictEqual(loop({ type: "video" }), []);
  assert.deepStrictEqual(loop({ type: "chat", body: "ASD-STE100" }),
    [["prompts", "V1", { text: "ASD-STE100", found }]]);
  // prompt rows count against the same item budget
  {
    const promptRows = (n, tag) => Array.from({ length: n }, (_, i) =>
      ["prompts", `${tag}${i}`, { text: "hi", found }]);
    const out = { links: {}, prompts: {} };
    assert.strictEqual(applyRows(promptRows(ITEM_BUDGET, "a"), out, 0, 0)[0], ITEM_BUDGET);
    assert.strictEqual(applyRows(promptRows(1, "b"), out, 1, ITEM_BUDGET), null);
    assert.strictEqual(Object.keys(out.prompts).length, ITEM_BUDGET);
  }
  // a video/document caption exports its link rows only (never a prompt
  // row), through the same budgets; a caption with no URL adds nothing
  {
    const out = { links: {}, prompts: {} };
    const cap = (text) => rowsFor({ id: { id: "V1" }, t: 0, type: "video", caption: text });
    assert.strictEqual(applyRows(cap("watch https://d.example now"), out, 0, 0)[0], 1);
    assert.deepStrictEqual(Object.keys(out.links), ["https://d.example"]);
    assert.deepStrictEqual(out.prompts, {});
    assert.deepStrictEqual(applyRows(cap("no url here"), out, 1, 1), [0, 2]);
  }
  console.log("whatsapp-extract self-test ok");
  if (process.argv[2] === "bookmarklet") {
    const fs = require("fs");
    // the IIFE keeps a second click from redeclaring the top-level consts;
    // void keeps the WhatsApp tab from navigating to the result
    const href = "javascript:" + encodeURIComponent(
      `void (() => {\n${fs.readFileSync(__filename, "utf8")}\n})();`);
    fs.writeFileSync(require("path").join(__dirname, "whatsapp-bookmarklet.html"), `<!doctype html>
<html lang="en"><meta charset="utf-8"><title>clipshelf WhatsApp export bookmarklet</title>
<body style="font: 16px/1.5 system-ui, sans-serif; max-width: 40rem; margin: 3rem auto; padding: 0 1rem">
<h1>clipshelf WhatsApp export</h1>
<ol>
<li>Show the bookmarks bar (Ctrl+Shift+B).</li>
<li>Drag this button to the bookmarks bar:
<a href="${href}" style="display: inline-block; padding: .5rem 1rem; border-radius: .5rem; background: #25d366; color: #000; text-decoration: none; font-weight: 600">WhatsApp → clipshelf</a></li>
<li>Open the chat in web.whatsapp.com, then click the bookmark.</li>
<li>Import the downloaded file in clipshelf: Add → Import.</li>
</ol>
<p>Each run exports only messages that the earlier runs did not export.
After you change <code>whatsapp-extract.js</code>, run
<code>node whatsapp-extract.js bookmarklet</code> again and replace the bookmark.</p>
</body></html>
`);
    console.log("wrote whatsapp-bookmarklet.html");
  }
}
