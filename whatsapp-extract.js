// whatsapp-extract.js — paste into the DevTools console of a web.whatsapp.com
// tab with the chat open (your "message yourself" chat, or any other). To
// re-run later, save it once as a DevTools snippet (Sources → Snippets) and
// run it with Ctrl+Enter.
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
// the next run exports only messages it has not exported yet. Logging out of
// WhatsApp Web clears that list. To export everything again, run
//   localStorage.removeItem("clipshelf-wa-seen")
// Messages count as exported only after you confirm that the browser saved
// the file: Chrome holds a tab's second automatic download until you allow
// it, and a Save dialog can be cancelled. WhatsApp changes its internals
// without notice: a TypeError here usually means a renamed module.

const URL_RE = /https?:\/\/[^\s<>"'`]+/gi; // clipshelf services.URL_PATTERN
const SEEN_KEY = "clipshelf-wa-seen";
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

// mirrors clipshelf services._require_url, which runs Python's urlsplit on
// the raw string: urlsplit must not raise, the scheme must be http(s) and
// the netloc must be non-empty. WHATWG new URL is NOT a mirror: it skips
// extra slashes ("https:///foo" parses with host "foo"; urlsplit reads an
// empty netloc and refuses), so this ports the string extraction instead,
// including urlsplit's bracket, IPv6 and NFKC refusals.
function serverTakes(url) {
  if (url.length > MAX_URL_LENGTH) return false;
  // urlsplit lstrips C0 controls and spaces, then strips tabs, CR and LF
  url = url.replace(/^[\x00-\x1f ]+/, "").replace(/[\t\r\n]/g, "");
  const colon = url.indexOf(":");
  let scheme = "";
  if (colon > 0 && /^[A-Za-z]$/.test(url[0]) &&
      /^[A-Za-z0-9+.-]*$/.test(url.slice(0, colon))) {
    scheme = url.slice(0, colon).toLowerCase();
    url = url.slice(colon + 1);
  }
  let netloc = "";
  if (url.startsWith("//")) {
    netloc = url.slice(2).split(/[/?#]/, 1)[0];
    // urlsplit raises "Invalid IPv6 URL" on one bracket kind only
    if (netloc.includes("[") !== netloc.includes("]")) return false;
    if (netloc.includes("[") && !bracketedNetlocValid(netloc)) return false;
  }
  if (!netlocNFKCValid(netloc)) return false;
  return (scheme === "http" || scheme === "https") && netloc !== "";
}

// urlsplit's _checknetloc: a non-ASCII netloc that NFKC-normalizes into one
// of / ? # @ : is refused (e.g. a fullwidth solidus expands to "/")
function netlocNFKCValid(netloc) {
  if (!netloc || /^[\x00-\x7f]*$/.test(netloc)) return true;
  const stripped = netloc.replace(/[@#?:]/g, "");
  const norm = stripped.normalize("NFKC");
  if (stripped === norm) return true;
  return !/[/?#@:]/.test(norm);
}

// urlsplit's _check_bracketed_netloc + _check_bracketed_host; called only
// with a netloc that carries both brackets. The userinfo part rides along
// (up to the last @); the bracketed host must be an IPv6 address or an
// IPvFuture "v<hex>.<anything>" — an IPv4 one inside brackets is refused.
function bracketedNetlocValid(netloc) {
  const hostPort = netloc.slice(netloc.lastIndexOf("@") + 1);
  const br = hostPort.indexOf("[");
  if (hostPort.slice(0, br) !== "") return false; // no data before the bracket
  const after = hostPort.slice(br + 1);
  const close = after.indexOf("]");
  const hostname = close < 0 ? after : after.slice(0, close);
  const port = close < 0 ? "" : after.slice(close + 1);
  if (port && !port.startsWith(":")) return false; // no data between ] and :
  if (hostname.startsWith("v")) return /^v[0-9a-fA-F]+\.[\s\S]+$/.test(hostname);
  return parseIpKind(hostname) === "v6";
}

// Python ipaddress.ip_address: "v4", "v6", or null when neither parses
function parseIpKind(s) {
  if (ipv4Valid(s)) return "v4";
  return ipv6Valid(s) ? "v6" : null;
}

// Python IPv4Address: four decimal octets, 1-3 chars, no leading zeros,
// each at most 255
function ipv4Valid(s) {
  const parts = s.split(".");
  if (parts.length !== 4) return false;
  for (const p of parts)
    if (!/^[0-9]{1,3}$/.test(p) || (p.length > 1 && p[0] === "0") || +p > 255)
      return false;
  return true;
}

// Python IPv6Address, zone id after the first '%' included
function ipv6Valid(s) {
  if (s.includes("/")) return false; // refused before anything else
  let addr = s;
  const pct = s.indexOf("%");
  if (pct >= 0) {
    addr = s.slice(0, pct);
    const scope = s.slice(pct + 1);
    if (!scope || scope.includes("%")) return false;
  }
  if (!addr.length || addr.length > 45) return false;
  let parts = addr.split(":");
  if (parts.length < 3 || parts.length > 10) return false;
  if (parts[parts.length - 1].includes(".")) {
    const tail = parts[parts.length - 1];
    if (!ipv4Valid(tail)) return false;
    const o = tail.split(".");
    parts = parts.slice(0, -1).concat(
      [(+o[0] * 256 + +o[1]).toString(16), (+o[2] * 256 + +o[3]).toString(16)]);
  }
  if (parts.length > 9) return false;
  let skip = -1;
  for (let i = 1; i < parts.length - 1; i++)
    if (parts[i] === "") {
      if (skip >= 0) return false; // at most one '::'
      skip = i;
    }
  let hi = 0, lo = 0;
  if (skip >= 0) {
    hi = skip;
    lo = parts.length - skip - 1;
    if (parts[0] === "") { hi -= 1; if (hi > 0) return false; }
    if (parts[parts.length - 1] === "") { lo -= 1; if (lo > 0) return false; }
    if (8 - (hi + lo) < 1) return false;
  } else {
    if (parts.length !== 8) return false;
    if (parts[0] === "" || parts[parts.length - 1] === "") return false;
    hi = 8;
  }
  const hextet = (p) => /^[0-9A-Fa-f]{1,4}$/.test(p);
  for (let i = 0; i < hi; i++) if (!hextet(parts[i])) return false;
  for (let i = 0; i < lo; i++)
    if (!hextet(parts[parts.length - 1 - i])) return false;
  return true;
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
// false = stopped early (phone offline or no button)
async function loadWholeChat(chat) {
  const { loadEarlierMsgs } = window.require("WAWebChatLoadMessages");
  for (;;) {
    while ((await loadEarlierMsgs({ chat }))?.length) {}
    if (chat.msgs.msgLoadState.noEarlierMsgs) return true;
    const button = await olderMessagesButton();
    if (!button) return false;
    const oldest = chat.msgs.at(0)?.t;
    button.click();
    let more = false;
    for (let s = 0; s < 30 && !more; s++) {
      await sleep(1000);
      await loadEarlierMsgs({ chat });
      more = chat.msgs.at(0)?.t < oldest;
    }
    if (!more) return false;
    console.log(`loaded ${chat.msgs.length} messages, back to ${iso(chat.msgs.at(0).t)}`);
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
    throw new Error("run this in the console of an open web.whatsapp.com tab");
  const chat = window.require("WAWebCollections").Chat.getModelsArray().find((c) => c.active);
  if (!chat) throw new Error("open the chat first, then run this again");
  const complete = await loadWholeChat(chat);
  if (!complete)
    console.warn("older messages stay on the phone; exporting back to " +
      `${chat.msgs.length ? iso(chat.msgs.at(0).t) : "nothing"}. Keep the phone online and run again for the rest.`);
  const seen = new Set(JSON.parse(localStorage.getItem(SEEN_KEY) || "[]"));
  const fresh = chat.msgs.getModelsArray().filter((m) => !seen.has(m.id.id));
  if (!fresh.length) return { file: null, note: "nothing new since the last export" };
  if (!confirm(`Export ${fresh.length} new message(s) from "${chat.formattedTitle}" for clipshelf?`))
    return { file: null, note: "cancelled" };

  const out = { links: {}, prompts: {} };
  const done = [], skipped = [], failed = [];
  let bytes = 0, nItems = 0, full = false;
  for (const m of fresh) {
    let rows;
    if (m.type !== "chat" && m.type !== "image") {
      skipped.push(`${m.type} ${iso(m.t)}`); // reported once, then marked done
      rows = rowsFor(m, null);
    } else {
      let imageB64 = null;
      if (m.type === "image") {
        console.log(`image ${iso(m.t)}`);
        try {
          imageB64 = new Uint8Array(await imageBytes(m)).toBase64();
        } catch (e) {
          failed.push(`image ${iso(m.t)}: ${e?.message ?? e}`); // not done: retried next run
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

  let file = null;
  if (Object.keys(out.links).length || Object.keys(out.prompts).length) {
    file = `whatsapp-${new Date().toISOString().slice(0, 19).replace(/[T:]/g, "-")}.json`;
    const a = document.createElement("a");
    a.href = URL.createObjectURL(new Blob([JSON.stringify(out, null, 1)], { type: "application/json" }));
    a.download = file;
    a.click();
    // ponytail: the browser never reports a blocked or cancelled save, so ask
    if (!confirm(`Did your browser save ${file}? OK marks ${done.length} message(s) as ` +
        "exported. Cancel exports them again next run."))
      return { file: null, note: "not saved: nothing marked as exported" };
  }
  localStorage.setItem(SEEN_KEY, JSON.stringify([...seen, ...done]));
  const summary = {
    file, messages: done.length, links: Object.keys(out.links).length,
    prompts: Object.keys(out.prompts).length, skipped, failed,
    complete, budgetReached: full,
  };
  console.log("whatsapp-extract:", summary);
  if (full) console.warn("budget reached (items or bytes): run again for the remaining messages");
  return summary;
}

if (typeof document !== "undefined")
  whatsappExtract().catch((e) => console.error("whatsapp-extract:", e));

// self-test: node whatsapp-extract.js   (pure helpers, no WhatsApp needed)
if (typeof document === "undefined" && typeof module !== "undefined") {
  const assert = require("assert");
  const rows = (msg) => JSON.parse(JSON.stringify(entriesFor({ id: "ID", t: 0, ...msg })));
  const found = "1970-01-01T00:00:00.000Z";
  assert.strictEqual(cleanUrl("https://a.example/x)."), "https://a.example/x");
  assert.strictEqual(cleanUrl("https://w.example/Foo_(bar))"), "https://w.example/Foo_(bar)");
  assert.strictEqual(cleanUrl('https://a.example/x?q=1",'), "https://a.example/x?q=1");
  // the server refuses a host-less, unparseable or oversized URL and fails
  // the whole upload with a 400: entriesFor drops those rows; a text of
  // only bad URLs stays a prompt, so its text is not lost
  assert.strictEqual(serverTakes("https://a.example/x"), true);
  assert.strictEqual(serverTakes("https://"), false);
  // urlsplit reads an empty netloc where WHATWG reads a host: refused
  assert.strictEqual(serverTakes("https:///foo"), false);
  assert.strictEqual(serverTakes("https:///www.tiktok.com/x"), false);
  assert.strictEqual(serverTakes("https://[x"), false);
  // urlsplit's bracket rules: the bracketed host must parse as an IPv6
  // address or an IPvFuture — an IPv4 or junk host in brackets is refused
  assert.strictEqual(serverTakes("https://[1.2.3.4]/x"), false);
  assert.strictEqual(serverTakes("https://[zz]/x"), false);
  assert.strictEqual(serverTakes("https://[::1]/x"), true);
  assert.strictEqual(serverTakes("https://[v1a.x]/x"), true);
  const longUrl = `https://g.example/?q=${"x".repeat(2100)}`;
  assert.strictEqual(serverTakes(longUrl), false);
  assert.deepStrictEqual(rows({ text: `broken (https://) and ${longUrl}` }),
    [["prompts", "ID", { text: `broken (https://) and ${longUrl}`, found }]]);
  assert.deepStrictEqual(rows({ text: "see https:///foo bar" }),
    [["prompts", "ID", { text: "see https:///foo bar", found }]]);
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
}
