/* test_web_assets.mjs — retained-asset URL rendering check (red-before/green-after).
   Run from the repository root:
       node test_web_assets.mjs
   Drives the real openDetail -> renderAssets code path in
   clipshelf/static/clipshelf/panels.js against a minimal DOM stub, then asserts:
     1. image/video/audio/text retained assets render with an absolute
        same-origin /api/assets/<uuid> URL (fails on the original bug where
        relative /api/assets URLs were dropped by safeUrl), and
     2. dangerous URLs (external hosts, other paths, schemes, queries,
        fragments, traversal) render no media and no link, and
     3. an entry with no url, tags, sources or install renders no "null"
        text (the stub stringifies non-node children like the real DOM).
   Uses node: builtins only; never talks to the network. */
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const ORIGIN = "https://library.test";
const ABS = (u) => ORIGIN + u;

/* ---------- minimal DOM stub (only what core.js/panels.js touch) ---------- */
function fakeEl(tag) {
  return {
    tagName: String(tag).toUpperCase(),
    attributes: {}, dataset: {}, listeners: {},
    children: [], childNodes: [], parentElement: null,
    className: "", hidden: false, open: false,
    // Mirrors the real DOM: the value IDL attribute reflects to the content
    // attribute, so removeAttribute("value") is observable in the stub.
    get value() { return this.attributes.value ?? ""; },
    set value(v) { this.attributes.value = String(v); },
    get textContent() { return this.childNodes.map((c) => typeof c === "string" ? c : c.textContent).join(""); },
    set textContent(v) { this.childNodes = [String(v)]; this.children = []; },
    setAttribute(k, v) { this.attributes[k] = String(v); },
    getAttribute(k) { return this.attributes[k] ?? null; },
    removeAttribute(k) { delete this.attributes[k]; },
    append(...kids) {
      // The real DOM stringifies non-node kids into text nodes (null -> "null").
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
    closest(sel) {
      const key = sel.replace(/^\[/, "").replace(/\]$/, "").slice(5); // [data-x] -> x
      for (let n = this; n; n = n.parentElement) if (n.dataset[key] != null) return n;
      return null;
    },
    querySelectorAll() { return []; },
    focus() { globalThis.document.activeElement = this; },
    showModal() { this.open = true; },
  };
}
const bySel = new Map();
globalThis.document = {
  cookie: "",
  body: fakeEl("body"),
  querySelector: (sel) => { if (!bySel.has(sel)) bySel.set(sel, fakeEl(sel)); return bySel.get(sel); },
  querySelectorAll: () => [],
  createElement: (t) => fakeEl(t),
  createElementNS: (ns, t) => fakeEl(t),
};
globalThis.location = { origin: ORIGIN };
globalThis.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
globalThis.addEventListener = () => {};
globalThis.scrollTo = () => {};

/* ---------- load the real module ---------- */
const panelsPath = process.env.PANELS_PATH ||
  new URL("./clipshelf/static/clipshelf/panels.js", import.meta.url).href;
await import(panelsPath);

const outEl = bySel.get("#out");
const detBody = bySel.get("#detBody");
const clickHandler = (outEl.listeners.click || [])[0];
assert.ok(clickHandler, "panels.js did not register the delegated click handler");

/* ---------- helpers ---------- */
function collect(node, list = []) { list.push(node); for (const c of node.children) collect(c, list); return list; }
const mediaSrcs = () => collect(detBody)
  .filter((n) => ["IMG", "VIDEO", "AUDIO"].includes(n.tagName) && n.attributes.src);
const links = () => collect(detBody).filter((n) => n.tagName === "A" && n.attributes.href);

async function renderEntry(assets) {
  const payload = { entry: { title: "T", url: null, tags: [], sources: [] }, jobs: [], assets };
  globalThis.fetch = async () => ({
    ok: true, status: 200, text: async () => JSON.stringify(payload),
  });
  const target = fakeEl("a");
  target.dataset.detail = "probe";
  target.parentElement = outEl;
  clickHandler({ target });
  for (let i = 0; i < 100 && (detBody.children[0]?.className === "hint" || !detBody.children.length); i++)
    await new Promise((r) => setImmediate(r));
}

/* ---------- 1. safe retained assets render as absolute same-origin URLs ---------- */
const IMG = "/api/assets/11111111-2222-4333-8444-555555555555";
const VID = "/api/assets/99999999-8888-4777-8666-555555555555";
const AUD = "/api/assets/aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee";
const TXT = "/api/assets/12345678-90ab-4cde-8f01-234567890abc";
await renderEntry([
  { kind: "image", content_type: "image/png", url: IMG, name: "shot.png" },
  { kind: "video", content_type: "video/mp4", url: VID, name: "clip.mp4" },
  { kind: "audio", content_type: "audio/ogg", url: AUD, name: "take.ogg" },
  { kind: "page", content_type: "text/plain", url: TXT, name: "notes.txt" },
]);
assert.ok(!detBody.textContent.includes("null"),
  `an entry with no url/tags/sources/install must render no "null" text, got: ${JSON.stringify(detBody.textContent)}`);
{
  const srcs = mediaSrcs().map((n) => n.attributes.src).sort();
  assert.deepEqual(srcs,
    [ABS(AUD), ABS(IMG), ABS(VID)].sort(),
    `image/video/audio must render with absolute same-origin URLs, got: ${srcs}`);
  const img = mediaSrcs().find((n) => n.tagName === "IMG");
  assert.equal(img.parentElement.tagName, "A", "retained image must be wrapped in a link");
  assert.equal(img.parentElement.attributes.href, ABS(IMG), "image link must use the absolute asset URL");
  const textLink = links().find((n) => n.attributes.href === ABS(TXT));
  assert.ok(textLink, "text asset must render a link with the absolute asset URL");
  assert.ok((textLink.textContent || "").includes("notes.txt"), "text link must show the asset name");
  for (const n of [...mediaSrcs(), ...links()]) {
    const u = n.attributes.src || n.attributes.href;
    assert.match(u, new RegExp(`^${ORIGIN}/api/assets/[0-9a-f-]+$`),
      `every rendered media/link URL must be same-origin /api/assets/<uuid>, got: ${u}`);
  }
}

/* ---------- 2. unsafe URLs render no media and no link ---------- */
const unsafe = [
  "https://evil.example/a.png",                       // external absolute
  "//evil.example/a.png",                             // protocol-relative
  "javascript:alert(1)",                              // scheme
  "data:image/png;base64,AAAA",                       // scheme
  "/static/clipshelf/favicon.svg",                    // other root-relative path
  "/api/assets/11111111-2222-4333-8444-55555555555/5",// not a canonical uuid
  "/api/assets/not-a-uuid",                           // not a uuid
  "/API/ASSETS/11111111-2222-4333-8444-555555555555", // case-sensitive server route
  `${IMG}?v=2`,                                       // query
  `${IMG}#frag`,                                      // fragment
  `${IMG}/../../secret.png`,                          // traversal
  null,                                               // not a string
];
await renderEntry(unsafe.map((u, i) => ({ kind: "image", content_type: "image/png", url: u, name: `a${i}` }))
  .concat([{ kind: "video", content_type: "video/mp4", url: "https://evil.example/v.mp4" }]));
{
  const srcs = mediaSrcs(), hrefs = links();
  assert.equal(srcs.length, 0,
    `unsafe asset URLs must create no media, got: ${srcs.map((n) => n.attributes.src)}`);
  assert.equal(hrefs.length, 0,
    `unsafe asset URLs must create no link, got: ${hrefs.map((n) => n.attributes.href)}`);
}

console.log(`ok: retained assets render only as absolute same-origin ${ORIGIN}/api/assets/<uuid> URLs`);

/* ---------- 3. import errors, refusal warnings, and success ---------- */
const { S } = await import("./clipshelf/static/clipshelf/core.js");
S.me = { user: { id: "u1" }, instance_id: "inst", collections: [], default_collection_id: "c1" };
const impFile = bySel.get("#impFile");
const uploadFile = new Blob(["{}"], { type: "application/json" });
uploadFile.name = "tiktok.json";
impFile.files = [];
Object.defineProperty(impFile, "value", {
  get: () => impFile.files.length ? `C:\\fakepath\\${impFile.files[0].name}` : "",
  set: (value) => {
    assert.equal(value, "", "a file input only accepts an empty value");
    impFile.files = [];
  },
});
const chooseUpload = () => {
  impFile.files = [uploadFile];
  for (const fn of impFile.listeners.change) fn({});
};
const addDlg = bySel.get("#addDlg");
addDlg.close = () => { addDlg.open = false; };
class FakeUploadXhr {
  static sent = [];
  constructor() {
    this.listeners = {};
    this.upload = { listeners: {},
      addEventListener: (t, fn) => { (this.upload.listeners[t] ||= []).push(fn); } };
    this.status = 0; this.responseText = "";
    FakeUploadXhr.sent.push(this);
  }
  open() {} setRequestHeader() {} send() {}
  addEventListener(t, fn) { (this.listeners[t] ||= []).push(fn); }
}
globalThis.XMLHttpRequest = FakeUploadXhr;
const impBtn = bySel.get("#impBtn");
const impClick = (impBtn.listeners.click || [])[0];
assert.ok(impClick, "panels.js did not register the import click handler");
const startUpload = () => {
  assert.equal(impBtn.disabled, false, "the selected file must enable the Import button");
  const sent = FakeUploadXhr.sent.length;
  impClick();
  assert.equal(FakeUploadXhr.sent.length, sent + 1, "the Import button must send one upload");
};
const bannerEl = bySel.get("#banner");
const impErr = bySel.get("#impErr");
const impStat = bySel.get("#impStat");
const impProg = bySel.get("#impProg");
const impName = bySel.get("#impName");
const impCount = bySel.get("#impCount");
const impUrls = bySel.get("#impUrls");
const impOmitted = bySel.get("#impOmitted");
bannerEl.className = "banner";
impBtn.disabled = true;
impProg.value = 0;
for (const node of [bannerEl, impErr, impProg, impUrls, impOmitted]) node.hidden = true;
const successBannerVisible = () => !bannerEl.hidden && bannerEl.className.split(/\s+/).includes("ok");
const assertNoResultMarkup = () => {
  const nodes = [impErr, impCount, impUrls, impOmitted].flatMap((node) => collect(node));
  assert.ok(nodes.every((node) => node.tagName !== "A" && node.tagName !== "B"),
    "import results must not create links or HTML from receipt text");
};
const respond = async (status, payload) => {
  const xhr = FakeUploadXhr.sent.at(-1);
  xhr.status = status;
  xhr.responseText = JSON.stringify(payload);
  for (const fn of xhr.listeners.load) await fn({});
};
const fireUploadProgress = (loaded, total, computable = true) => {
  const xhr = FakeUploadXhr.sent.at(-1);
  for (const fn of xhr.upload.listeners.progress || [])
    fn({ loaded, total, lengthComputable: computable });
};
const importId = "11111111-2222-4333-8444-555555555555";
const refusedUrls = ["https:example.invalid/<b>refused</b>",
  ...Array.from({ length: 19 }, (_, i) => `https://example.invalid/refused-${i + 2}`)];
const doneWithRefusals = { import: { id: importId, status: "done",
  refusals: { count: 22, urls: refusedUrls } } };
const assertMixedResult = () => {
  assert.equal(impCount.textContent, "22 URLs did not import");
  assert.equal(impUrls.hidden, false);
  assert.deepEqual(impUrls.children.map((row) => row.textContent), refusedUrls);
  assert.equal(impOmitted.hidden, false);
  assert.equal(impOmitted.textContent, "2 more URLs are not in this list.");
  assertNoResultMarkup();
  assert.equal(addDlg.open, true, "the warning must stay in the open dialog");
  assert.equal(impErr.hidden, true, "a mixed result is not an import error");
  assert.equal(successBannerVisible(), false, "a mixed result is not a clean success");
  assert.equal(impFile.files.length, 0, "a completed import must clear the file selection");
};
addDlg.open = true;
S.view = "inbox";

// 200 replay of a failed import: error element, no dialog close, no ok banner.
chooseUpload();
assert.equal(impName.textContent, uploadFile.name);
startUpload();
assert.equal(impStat.textContent, "Uploading…");
fireUploadProgress(500, 0, false);
assert.equal("value" in impProg.attributes, false,
  "progress without a computable length must drop the value attribute: the bar shows indeterminate");
assert.equal(impStat.textContent, "Uploading 0.0 MiB",
  "a first non-computable event with known loaded bytes must set the status text: under reduced motion the bar has no sweep, so the text is the active-state signal");
fireUploadProgress(0, 0, false);
assert.equal(impStat.textContent, "Uploading…",
  "a non-computable event with no loaded bytes must still set the status text");
// fakeEl mirrors the real reflection contract: setting the value IDL attribute
// stores the content attribute, so the asserts below watch attributes.value.
fireUploadProgress(200, 1000);
assert.equal(impProg.attributes.value, "20",
  "computable progress must set the bar value to the rounded percent");
assert.equal(impStat.textContent, "Uploading 20% (0.0 of 0.0 MiB)");
const storedError = "too many items (5001 > 5000) <b>Refused</b> https://example.invalid/refused";
await respond(200, { import: { id: importId, status: "error", error: storedError } });
assert.equal(impErr.hidden, false, "failed replay must surface the error element");
assert.ok(impErr.textContent.includes(storedError), "the error must show the stored server text");
assert.match(impErr.textContent, /Upload the file again|server log/i,
  "error element must carry the recovery hint");
assert.equal(addDlg.open, true, "failed replay must not close the dialog");
assert.equal(successBannerVisible(), false, "failed replay must not show the success banner");
assert.equal(impStat.textContent, "", "failed replay must clear the progress text");
assert.equal(impProg.hidden, true, "failed replay must hide the progress bar");
assert.equal(impFile.files[0], uploadFile, "failed replay must keep the file available to retry");
assertNoResultMarkup();

// A malformed mixed receipt must not look like a clean completion.
startUpload();
await respond(200, { import: { id: importId, status: "done",
  refusals: { count: 22, urls: [null] } } });
assert.equal(impErr.hidden, false);
assert.match(impErr.textContent, /could not check the import status/i);
assert.equal(addDlg.open, true, "a malformed receipt must not close the dialog");
assert.equal(successBannerVisible(), false, "a malformed receipt must not show a success banner");
assert.equal(impCount.textContent, "", "a malformed receipt must not show a refusal count");
assert.equal(impUrls.hidden, true, "a malformed receipt must not show a refusal list");
assertNoResultMarkup();

// A queued upload must wait for the worker result, then show the warning.
let polls = 0;
globalThis.fetch = async (path) => {
  assert.equal(path, `/api/import/${importId}`);
  polls++;
  return { ok: true, status: 200, text: async () => JSON.stringify(doneWithRefusals) };
};
startUpload();
fireUploadProgress(400, 1000);
assert.equal(impProg.attributes.value, "40",
  "the bar value must follow the upload progress events");
const completion = respond(201, { import: { id: importId, status: "pending" } });
assert.equal(addDlg.open, true, "the pending receipt must not close the dialog");
assert.equal(successBannerVisible(), false, "a pending import is not a success");
assert.equal(impStat.textContent, "The import is in the queue.");
await completion;
assert.equal(polls, 1, "the importer must look up the worker result");
assertMixedResult();

chooseUpload();
startUpload();
await respond(200, doneWithRefusals);
assert.equal(polls, 1, "a completed replay must not poll again");
assertMixedResult();

chooseUpload();
startUpload();
await respond(200, { import: { id: importId, status: "done" } });
assert.equal(addDlg.open, false, "an import without refusals closes the dialog");
assert.equal(successBannerVisible(), true, "an import without refusals shows the ok banner");
assert.match(bannerEl.textContent, /The import is complete\./);
assert.equal(impErr.hidden, true, "accepted import shows no error");
assert.equal(impProg.attributes.value, "0",
  "the success path must reset the bar value for the next upload");
assert.equal(impCount.textContent, "", "a clean result clears the warning in the live region");
assert.equal(impUrls.hidden, true, "a clean result hides the warning list");
assert.equal(impUrls.children.length, 0, "a clean result removes the old warning rows");
assert.equal(impOmitted.hidden, true, "a clean result hides the omitted count");
assert.equal(impOmitted.textContent, "", "a clean result clears the omitted count");

console.log("ok: import progress, errors, mixed results, clean completion, and malformed receipts show the correct result");

/* ---------- 4. searching from a non-library view keeps focus in the search box ---------- */
{
  S.view = "inbox"; // the user types a search while Inbox is open
  const qInput = bySel.get("#q");
  globalThis.document.activeElement = qInput; // focus lives in the search box
  qInput.value = "react";
  globalThis.fetch = async () => ({ ok: true, status: 200,
    text: async () => JSON.stringify({ entries: [], count: 0 }) });
  for (const fn of qInput.listeners.input || []) fn({});
  await new Promise((r) => setTimeout(r, 350)); // past the 300 ms debounce
  assert.equal(S.view, "library", "the search must open the library");
  assert.equal(globalThis.document.activeElement, qInput,
    `the debounce must not move focus out of the search box, got ${globalThis.document.activeElement?.id || "none"}`);
}
console.log("ok: a search that opens the library keeps focus in the search box");

/* ---------- 5. empty invitations panel renders no "null" child (red-before/green-after) ---------- */
/* Drives the real adminInvitations code path in clipshelf/static/clipshelf/admin.js.
   The stub's append mirrors the real DOM: non-Node arguments become text, so a
   `append(null)` fallback would surface as the literal text "null" between the form
   and the hint. Fails at the head that passed `: null` into p.append(...). */
const { adminInvitations } = await import("./clipshelf/static/clipshelf/admin.js");
const collectText = (n) => collect(n).map((c) => c.textContent).join("");
const empty = adminInvitations([], null);
const emptyText = collectText(empty);
assert.ok(!emptyText.includes("null"),
  `empty invitations must render no "null" child, got: ${JSON.stringify(emptyText)}`);
assert.ok(collect(empty).some((c) => c.tagName === "FORM"), "invite form still renders");
assert.match(emptyText, /single-use, expiring links/, "hint still renders");

// Control: one pending invitation still renders the table row, and no "null".
const soon = new Date(Date.now() + 864e5).toISOString();
const one = adminInvitations(
  [{ email: "a@b.c", used_at: null, created_at: soon, expires_at: soon }], null);
const oneText = collectText(one);
assert.ok(!oneText.includes("null"), `rendered row must not contain "null": ${JSON.stringify(oneText)}`);
assert.ok(oneText.includes("a@b.c") && oneText.includes("Pending"), "row renders with status");

console.log("ok: empty invitations panel shows no stray null child");

/* ---------- 6. number inputs read exponent notation ("6e3" = 6000) ---------- */
/* Regression: the admin token/concurrency fields used parseInt, which truncates
   "6e3" to 6 — the 500..8000 clamp then sent 500 instead of the typed 6000.
   The real fix reads valueAsNumber; these asserts pin the exported helper the
   save body and the Check connection payload both go through. */
const { inputNumber } = await import("./clipshelf/static/clipshelf/admin.js");
assert.equal(inputNumber({ valueAsNumber: 6e3 }, 4000), 6000,
  "exponent notation 6e3 must read as 6000, not parseInt's 6");
assert.equal(inputNumber({ valueAsNumber: 1e1 }, 1), 10,
  "exponent notation 1e1 must read as 10");
assert.equal(inputNumber({ valueAsNumber: NaN }, 4000), 4000,
  "empty or non-numeric input (valueAsNumber NaN) must fall back");
assert.equal(inputNumber({ valueAsNumber: 5500 }, 4000), 5500,
  "a plain typed number keeps its value");
console.log("ok: admin number inputs read 6e3 as 6000 via valueAsNumber");

/* ---------- 7. wrapped tag chips' 44px hit areas stay clear of their neighbours ---------- */
/* ui-ux-check 13 follow-up: on touch layouts every button.tag takes a ::before
   hit area that reaches 10px past the chip's border box on each side (the
   -11px insets sit on the padding box; the 1px border eats 1px). When chips
   wrap, that overhang must not cross into the visible chip above (row-gap
   >= 2x the overhang) or into the neighbour chip left and right (column-gap
   >= the 44px area minus the chip min-width). Parses app.css, so a regression
   to the 6px gaps fails here instead of on a phone, where a tap near a chip's
   lower edge filters a different tag and closes the details sheet. */
const css = readFileSync(new URL("./clipshelf/static/clipshelf/app.css", import.meta.url), "utf8");
function ruleBlock(scope, selector) {
  const at = scope.indexOf(selector + "{");
  if (at < 0) return null;
  let depth = 1, i = at + selector.length + 1;
  for (; i < scope.length && depth; i++) {
    if (scope[i] === "{") depth++;
    else if (scope[i] === "}") depth--;
  }
  return depth ? null : scope.slice(at + selector.length + 1, i - 1);
}
function mediaBlock(at) {
  const start = css.indexOf(at + "{");
  assert.ok(start >= 0, `app.css must keep the ${at} media block`);
  let depth = 1, i = start + at.length + 1;
  for (; i < css.length && depth; i++) {
    if (css[i] === "{") depth++;
    else if (css[i] === "}") depth--;
  }
  assert.equal(depth, 0, `the ${at} media block must have balanced braces`);
  return css.slice(start, i);
}
const px = (block, prop) => {
  if (!block) return null;
  const m = block.match(new RegExp(`(?:^|;)\\s*${prop}\\s*:\\s*(-?[\\d.]+)px`));
  return m ? Number(m[1]) : null;
};
const touch = mediaBlock("@media (max-width:960px)");
const beforeBlock = ruleBlock(touch, "button.tag::before");
assert.ok(beforeBlock, "the touch block must keep the button.tag::before hit areas");
const insetTop = px(beforeBlock, "top"), insetBottom = px(beforeBlock, "bottom");
assert.ok(insetTop < 0 && insetBottom < 0, "the hit area must extend past the chip (negative insets)");
const tagBorder = px(ruleBlock(css, ".tag"), "border");
assert.ok(tagBorder != null && tagBorder > 0, "app.css must declare the chip border width");
const overhang = Math.max(Math.abs(insetTop), Math.abs(insetBottom)) - tagBorder;
const baseGap = px(ruleBlock(css, ".tags"), "gap");
assert.ok(baseGap != null, "app.css must declare the base .tags gap");
const touchTags = ruleBlock(touch, ".tags");
const rowGap = px(touchTags, "row-gap") ?? baseGap;
const colGap = px(touchTags, "column-gap") ?? baseGap;
assert.ok(rowGap >= 2 * overhang,
  `wrapped chips' hit areas reach ${overhang}px above each chip; row-gap ${rowGap}px must be >= 2x that ` +
  `(${2 * overhang}px), or a tap near a chip's lower edge selects the tag in the next row`);
const minArea = Number(beforeBlock.match(/width:max\(([\d.]+)px/)?.[1]);
assert.ok(minArea > 0, "the hit area width must start at a 44px minimum");
const minW = px(ruleBlock(touch, "button.tag"), "min-width") ?? 0;
assert.ok(colGap >= minArea - minW,
  `a chip ${minW}px wide takes a ${minArea}px hit area, overhanging ${(minArea - minW) / 2}px per side; ` +
  `column-gap ${colGap}px must be >= ${minArea - minW}px, or a tap near a short chip's edge selects its neighbour`);
console.log(`ok: wrapped tag chips' hit areas stay clear of neighbours ` +
  `(row-gap ${rowGap}px >= 2x ${overhang}px overhang, column-gap ${colGap}px >= ${minArea - minW}px)`);

/* ---------- 8. admin "Max output tokens" takes any integer in 500..8000 ---------- */
/* Regression (CLIP-330): step: 100 made native form validation refuse common
   model limits such as 4096 with only a browser tooltip, "Check connection"
   clamped a typed value outside 500..8000 silently, and the help text hid the
   allowed range. Drives the real adminLlm form code path. */
const { adminLlm } = await import("./clipshelf/static/clipshelf/admin.js");
const panel = adminLlm(
  { base_url: "https://llm.test/v1", model: "m1", concurrency: 2,
    output_tokens: 4000, has_api_key: false, verified_at: null },
  null, null, null);
const pNodes = collect(panel);
const outTok = pNodes.find((n) => n.tagName === "INPUT" && n.attributes.id === "llmOutTok");
assert.ok(outTok, "the Max output tokens input still renders");
assert.equal(outTok.getAttribute("step"), null,
  "no step attribute: the browser's default step 1 must let 4096 pass native validation");
assert.equal(outTok.getAttribute("min"), "500", "the range floor stays native");
assert.equal(outTok.getAttribute("max"), "8000", "the range ceiling stays native");
const outTokField = outTok.parentElement;
const errP = outTokField.children.find((n) => n.tagName === "P" && n.className === "err");
const helpP = outTokField.children.find((n) => n.tagName === "P" && n.className === "help");
assert.ok(errP && helpP, "the token field keeps its error line under the input");
assert.ok(helpP.textContent.includes("500 to 8000"),
  "the help text must name the allowed range at the field");

const checkBtn = pNodes.find((n) => n.tagName === "BUTTON" && n.textContent === "Check connection");
assert.ok(checkBtn, "the Check connection button still renders");
const click = async (n) => { for (const fn of n.listeners.click || []) await fn({}); };
let checkPayload = null;
globalThis.fetch = async (path, opts) => {
  if (path === "/api/admin/llm/check") {
    checkPayload = JSON.parse(opts.body);
    return { ok: true, status: 200, text: async () => JSON.stringify({ check: { ok: true } }) };
  }
  return { ok: true, status: 200, text: async () => "null" };
};
outTok.valueAsNumber = 8192;
await click(checkBtn);
assert.equal(checkPayload.output_tokens, 8000, "the probe still clamps into the allowed range");
assert.equal(errP.hidden, false, "Check must surface the clamp as a field error, not silently");
assert.match(errP.textContent, /\b8000\b/, "the error names the value the probe used");
assert.match(errP.textContent, /500 to 8000/, "the error names the allowed range");
outTok.valueAsNumber = 4096;
await click(checkBtn);
assert.equal(checkPayload.output_tokens, 4096, "an in-range value reaches the probe unclamped");
assert.equal(errP.hidden, true, "an in-range value clears the field error");

/* Save sends the typed value: with no step attribute a real browser lets 4096
   through native validation, so the submit handler runs and body() clamps nothing. */
const form = pNodes.find((n) => n.tagName === "FORM");
assert.ok(form, "the settings form still renders");
let savePayload = null;
globalThis.fetch = async (path, opts) => {
  if (path === "/api/admin/llm") {
    savePayload = JSON.parse(opts.body);
    return { ok: true, status: 200, text: async () => JSON.stringify({ llm: { output_tokens: 4096 } }) };
  }
  return { ok: true, status: 200, text: async () => "null" };
};
const savedMe = S.me;
S.me = null; // the save handler re-renders the admin panel; keep the test on the payload
outTok.valueAsNumber = 4096;
for (const fn of form.listeners.submit || []) await fn({ preventDefault() {} });
assert.equal(savePayload.output_tokens, 4096, "Save must send the typed 4096");
S.me = savedMe;
console.log("ok: admin output-token field takes any integer in 500..8000 (CLIP-330)");
