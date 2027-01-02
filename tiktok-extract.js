// tiktok-extract.js — paste into DevTools console on any open www.tiktok.com
// tab. A panel opens bottom-right: paste your links (one per line, vm.tiktok
// shortlinks fine), click "extract".
//
// Engine: navigates a worker popup to each link — the browser resolves
// shortlink redirects natively and the page hydrates with your session, so
// no fetch/CORS/bot-detection issues. Allow pop-ups for tiktok.com.
//
// Downloads tiktok.json (descriptions + image/video bytes embedded as base64).
// Import: clipshelf web UI -> Import -> choose tiktok.json.
// Oversized media or failed byte-reads keep their URLs; the server fetches
// them at import.

// best-quality-first, deduped play-mirror URLs; [] for photo posts.
// photo post = imagePost in the hydrate JSON, or a multi-slide DOM scrape
// (imgUrls.length is NOT a signal: the cover push makes it 1 on videos too)
function videoMirrors(item, multiSlide) {
  if (item?.imagePost || multiSlide) return [];
  const urls = (x) =>
    typeof x === "string"
      ? [x]
      : (x?.UrlList ?? x?.urlList ?? []).filter((u) => typeof u === "string");
  const ranked = (item?.video?.bitrateInfo ?? [])
    .map((b) => ({ bits: +b?.Bitrate || 0, urls: urls(b?.PlayAddr) }))
    .sort((a, b) => b.bits - a.bits)
    .flatMap((r) => r.urls);
  return [...new Set([...ranked, ...urls(item?.video?.playAddr), ...urls(item?.video?.downloadAddr)])];
}

function isTikTokUrl(value) {
  try {
    const { protocol, hostname } = new URL(value);
    return (protocol === "http:" || protocol === "https:") &&
      (hostname === "tiktok.com" || hostname.endsWith(".tiktok.com"));
  } catch {
    return false;
  }
}

// Pre-drop of rows the server obviously refuses (services._require_url:
// http(s) with a non-empty host, at most lib.MAX_URL_LENGTH). WHATWG new URL
// is stricter and looser than Python's urlsplit in places, but that no longer
// matters: the server skips a refused URL and names it in the import
// record's manifest instead of failing the whole upload, so a mismatch here
// costs one skipped row, never a lost upload.
function serverTakes(url) {
  if (url.length > MAX_URL_LENGTH) {
    // Python's len counts Unicode code points, not UTF-16 code units.
    let codePoints = 0;
    for (const _ of url) {
      if (++codePoints > MAX_URL_LENGTH) return false;
    }
  }
  try {
    const { protocol, hostname } = new URL(url);
    return (protocol === "http:" || protocol === "https:") && hostname !== "";
  } catch {
    return false;
  }
}

// no link can load in the popup any more: it is closed, or it shows a page of
// another origin, which this tab cannot read or navigate
function popupLost(popup) {
  try {
    void popup.location.href; // throws for a page of another origin
    return popup.closed;
  } catch {
    return true;
  }
}

async function boundedBlob(response) {
  // ponytail: 80MB is the existing video ceiling; use it for images too.
  const limit = 80e6;
  if (Number(response.headers.get("Content-Length")) >= limit) {
    await response.body?.cancel();
    return null;
  }
  if (!response.body) return new Blob();
  const reader = response.body.getReader();
  const chunks = [];
  let size = 0;
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) return new Blob(chunks);
      size += value.byteLength;
      if (size >= limit) {
        await reader.cancel();
        return null;
      }
      chunks.push(value);
    }
  } finally {
    reader.releaseLock();
  }
}

// ponytail: one run stays below the default 32 MiB import ceiling
// (CLIPSHELF_MAX_IMPORT_BYTES); the rest waits for the next run. Lower this
// if your server's ceiling is smaller.
const FILE_BUDGET = 30e6;
// mirrors clipshelf services.MAX_IMPORT_ITEMS: the server rejects an upload
// with more link entries than this
const ITEM_BUDGET = 5000;
// mirrors clipshelf services.MAX_IMPORT_MEDIA_ITEMS: the server rejects an
// upload with more entries that carry images or a video than this
const MEDIA_ITEM_BUDGET = 1000;
// mirrors clipshelf services.MAX_IMPORT_MEDIA_FILES: the server rejects an
// upload whose images + videos total more than this
const MEDIA_FILE_BUDGET = 16000;
// mirrors clipshelf lib.MAX_URL_LENGTH: the server refuses a longer URL
const MAX_URL_LENGTH = 2048;

async function tiktokExtract(urls, onProgress, budget = FILE_BUDGET) {
  const toB64 = async (blob) =>
    new Uint8Array(await blob.arrayBuffer()).toBase64();
  tiktokExtract.lastFile = null;
  tiktokExtract.lastUrls = [];
  tiktokExtract.lastPopupLost = false;
  // the server skips a refused URL and names it in the manifest instead of
  // failing the whole upload (services._require_url): this pre-drop catches
  // only what WHATWG already rejects (no host, oversized), so those shapes
  // neither reach the file nor open a popup, and a WHATWG-parsed row ships
  // for the server to decide
  const pending = urls.filter(serverTakes);
  const needsWorker = pending.some(isTikTokUrl);
  const worker = needsWorker
    ? window.open("about:blank", "cs_worker", "width=1000,height=800")
    : null;
  if (needsWorker && !worker)
    throw new Error("Pop-up blocked — allow pop-ups for tiktok.com and click extract again.");
  // a page in the popup gets no handle on this tab. Chrome's limit then: it
  // ignores close() for a popup that shows a page of another origin
  if (worker) worker.opener = null;
  let out = [];
  const rest = [];
  // rows of tiktok links that gave no post, since the last link that gave one
  const unread = new Set();
  let i = 0, bytes = 0, mediaItems = 0, mediaFiles = 0;
  for (const url of pending) {
    // every link passes here, so a popup lost at any time stops the run, also
    // before a link that needs no popup
    if (worker && popupLost(worker)) tiktokExtract.lastPopupLost = true;
    if (tiktokExtract.lastPopupLost || out.length >= ITEM_BUDGET) {
      rest.push(...pending.slice(i));
      break;
    }
    // no onProgress?.(++i, ...): an optional call skips argument evaluation
    i++;
    onProgress?.(i, pending.length, url);
    if (!isTikTokUrl(url)) {
      out.push({ url, passthrough: true }); // clipshelf ingests it directly
      continue;
    }
    try {
      // leave the page before first: a navigation commits later than it starts,
      // and until then the poll below would read that page for this url
      if (!worker.closed) {
        worker.stop(); // cancels a slow link before: it must not commit now
        // The page in the popup starts about:blank itself, so about:blank keeps
        // its COOP. A COOP change moves the popup to a new browsing context group,
        // where it reads as closed. The first about:blank stays: a copy of it in
        // a same-origin-allow-popups tab cannot load a page without COOP
        const before = worker.document;
        if (before.URL !== "about:blank") {
          // not createElement: in an XML or SVG page, its element has no click()
          const away = before.createElementNS("http://www.w3.org/1999/xhtml", "a");
          away.href = "about:blank";
          away.target = "_self"; // not a <base target> of the page
          away.click();
        }
      }
      let blank = false;
      // same limit as the poll below
      for (let t = 0; t < 48 && !blank; t++) {
        await new Promise((r) => setTimeout(r, 250));
        try {
          // a closed popup loads nothing, and it can still read as blank
          blank = !worker.closed && worker.location.href === "about:blank";
        } catch {} // the page can move to another origin first
      }
      if (!blank) throw new Error("popup closed or did not get blank");
      worker.location.href = url;
      // poll for hydration JSON instead of a fixed sleep (<= 12 s per post)
      let item = null, doc = null;
      for (let t = 0; t < 48 && !item; t++) {
        await new Promise((r) => setTimeout(r, 250));
        try {
          doc = worker.document;
          const s = doc.querySelector("#__UNIVERSAL_DATA_FOR_REHYDRATION__");
          if (s) {
            const scope = JSON.parse(s.textContent).__DEFAULT_SCOPE__ ?? {};
            item =
              scope["webapp.video-detail"]?.itemInfo?.itemStruct ??
              scope["webapp.reflow.video.detail"]?.itemInfo?.itemStruct ??
              null;
          }
        } catch {} // cross-origin mid-redirect -> keep polling
      }
      // avatars/thumbnails carry -avt- or cropcenter:100:100; slides don't
      const junk = (s) =>
        !s ||
        !/tiktokcdn|tos-/.test(s) ||
        s.includes("-avt-") ||
        s.includes("cropcenter:100:100");
      // ponytail: TikTok renames these internals now and then; if fields come
      // back empty, dump the rehydration JSON and adjust the paths below.
      const imgUrls =
        item?.imagePost?.images
          ?.map(
            (im) =>
              im.imageURL?.urlList?.[0] ??
              im.displayImage?.urlList?.[0] ??
              im.ownerWatermarkImage?.urlList?.[0]
          )
          .filter(Boolean) ?? [];
      if (!imgUrls.length && item?.video?.cover) imgUrls.push(item.video.cover);
      if (!imgUrls.length && doc) {
        // slides live in the photo-detail swiper, never scrape the whole page
        imgUrls.push(
          ...new Set(
            [...doc.querySelectorAll(
              '[data-e2e="detail-photo"] img, .swiper-slide img'
            )].map((el) => el.src).filter((s) => !junk(s))
          )
        );
        const og = doc.querySelector('meta[property="og:image"]')?.content;
        if (!imgUrls.length && og && !junk(og)) imgUrls.push(og);
      }
      const images = [];
      for (const iu of imgUrls) {
        try {
          const r = await fetch(iu);
          if (!r.ok) throw new Error(`HTTP ${r.status}`);
          const blob = await boundedBlob(r);
          images.push(blob ? { url: iu, b64: await toB64(blob) } : { url: iu });
        } catch {
          images.push({ url: iu }); // CLI fetches by URL at ingest time
        }
      }
      // video posts: grab the play stream too (same session, no bot-detection).
      // try each mirror: CDNs answer 403/error pages as 200s, so verify ftyp
      const mirrors = videoMirrors(item, imgUrls.length > 1);
      let video = null;
      for (const vu of mirrors) {
        try {
          // video CDN is cross-origin: without credentials cookies are
          // omitted and it answers 403 (fetch does NOT throw on that)
          const r = await fetch(vu, { credentials: "include" });
          if (!r.ok) throw new Error(`HTTP ${r.status}`);
          const blob = await boundedBlob(r);
          if (blob) {
            const head = new Uint8Array(await blob.slice(0, 16).arrayBuffer());
            if (head.length < 8 || String.fromCharCode(head[4], head[5], head[6], head[7]) !== "ftyp")
              throw new Error("not mp4 (CDN error body)");
          }
          video = { urls: mirrors };
          if (blob) video.b64 = await toB64(blob);
          break;
        } catch (e) {
          console.warn("video mirror failed:", e.message, vu.slice(0, 60));
        }
      }
      if (!video && mirrors.length)
        video = { url: mirrors[0], urls: mirrors }; // CLI tries URLs at ingest
      let resolved = url;
      try { resolved = worker.location.href; } catch {}
      const entry = {
        url,
        resolvedUrl: resolved,
        author: item?.author?.uniqueId ?? "",
        desc:
          item?.desc ??
          doc?.querySelector('h1[data-e2e="browse-video-desc"]')?.innerText ??
          doc?.querySelector('meta[name="description"]')?.content ??
          "",
        images,
        ...(video && { video }),
      };
      let size = new Blob([JSON.stringify(entry)]).size;
      // a post over budget even alone would make a file the server rejects
      // (413): drop the media bytes, keep the URLs; the server fetches them
      // at import
      if (size > budget) {
        entry.images = entry.images.map(({ url }) => ({ url }));
        if (entry.video) delete entry.video.b64;
        size = new Blob([JSON.stringify(entry)]).size;
      }
      // the first entry always fits: dropping it too would just hit the same
      // oversized post again on the next run
      if (bytes && bytes + size > budget) {
        rest.push(...pending.slice(i - 1));
        break;
      }
      // media caps: the first media entry always fits, same as the bytes rule
      const files = entry.images.length + (entry.video ? 1 : 0);
      if (files && mediaItems &&
          (mediaItems + 1 > MEDIA_ITEM_BUDGET || mediaFiles + files > MEDIA_FILE_BUDGET)) {
        rest.push(...pending.slice(i - 1));
        break;
      }
      if (files) { mediaItems++; mediaFiles += files; }
      bytes += size;
      out.push(entry);
      if (item || entry.desc || entry.images.length) unread.clear();
      else unread.add(entry);
      console.log("ok", url, `${images.length} images${video?.b64 ? ", video" : ""}`);
    } catch (e) {
      const row = { url, error: String(e) };
      out.push(row);
      unread.add(row);
      console.warn("fail", url, e);
    }
    await new Promise((r) => setTimeout(r, 500)); // courtesy gap
  }
  // the popup can be lost after the last link, when no link is left to find it.
  // The panel then says to close it
  if (worker && popupLost(worker)) tiktokExtract.lastPopupLost = true;
  worker?.close();
  // a check cannot tell when the popup was lost, so each unread link can be the
  // cause. They stay in the box, and they go last: a link that always leads away
  // must not stop every run before the others
  if (tiktokExtract.lastPopupLost) {
    for (const row of unread) rest.push(row.url);
    out = out.filter((row) => !unread.has(row));
  }
  // browsers never expose the real save path; a timestamped name makes the
  // file findable and the clipshelf UI resolves bare names against Downloads
  const name = `tiktok-${new Date().toISOString().slice(0, 19).replace(/[T:]/g, "-")}.json`;
  const a = document.createElement("a");
  a.href = URL.createObjectURL(
    new Blob([JSON.stringify(out, null, 1)], { type: "application/json" })
  );
  a.download = name;
  a.click();
  tiktokExtract.lastFile = name;
  tiktokExtract.lastUrls = rest;
  return out;
}

// auto-start: link-list panel (tiktokExtract stays callable manually)
if (typeof document !== "undefined") (() => {
  const box = document.createElement("div");
  box.style.cssText =
    "position:fixed;right:16px;bottom:16px;z-index:999999;width:420px;" +
    "background:#111;color:#eee;border:1px solid #444;border-radius:10px;" +
    "padding:14px;font:13px/1.5 monospace;box-shadow:0 8px 30px rgba(0,0,0,.5)";
  box.innerHTML =
    "<b>clipshelf tiktok export</b>" +
    '<textarea id="cs-urls" rows="8" placeholder="one tiktok link per line" ' +
    'style="display:block;width:100%;margin:8px 0;background:#1a1a1a;color:#eee;' +
    'border:1px solid #444;border-radius:6px;padding:6px;font:inherit;box-sizing:border-box">' +
    "</textarea>" +
    '<button id="cs-go" style="background:#2a6df4;color:#fff;border:0;' +
    'border-radius:6px;padding:6px 14px;font:inherit;cursor:pointer">extract</button> ' +
    '<span id="cs-status"></span>' +
    '<div id="cs-file" style="display:none;margin-top:8px;gap:6px">' +
    '<input id="cs-name" readonly style="flex:1;background:#1a1a1a;color:#eee;' +
    'border:1px solid #444;border-radius:6px;padding:6px;font:inherit">' +
    '<button id="cs-copy" style="background:#333;color:#fff;border:1px solid #555;' +
    'border-radius:6px;padding:6px 10px;font:inherit;cursor:pointer">copy</button></div>';
  document.body.append(box);
  const status = (t) => (box.querySelector("#cs-status").textContent = t);
  box.querySelector("#cs-go").onclick = async () => {
    const urls =
      box.querySelector("#cs-urls").value.match(/https?:\/\/\S+/g) || [];
    if (!urls.length) return status("no links found");
    const go = box.querySelector("#cs-go");
    const f = box.querySelector("#cs-file");
    go.disabled = true;
    f.style.display = "none";
    try {
      const out = await tiktokExtract(urls, (i, n, u) =>
        status(`${i}/${n} ${u.slice(0, 44)}`)
      );
      const ok = out.filter((o) => !o.error).length;
      const rest = tiktokExtract.lastUrls;
      if (rest.length) {
        box.querySelector("#cs-urls").value = rest.join("\n");
        const [why, next] = tiktokExtract.lastPopupLost
          ? [`pop-up window stopped working: saved ${ok} link(s)`, "close that window and run again"]
          : [`file budget hit: saved what fits (${ok} links)`, "run again"];
        status(`${why}; ${rest.length} link(s) left in the box — ${next} for the rest`);
      } else {
        const note = tiktokExtract.lastPopupLost ? "close the pop-up window if it is still open. " : "";
        status(`${note}done: ${ok} ok, ${out.length - ok} failed. saved by your browser as:`);
      }
      box.querySelector("#cs-name").value = tiktokExtract.lastFile;
      f.style.display = "flex";
      box.querySelector("#cs-copy").onclick = async () => {
        await navigator.clipboard.writeText(tiktokExtract.lastFile);
        box.querySelector("#cs-copy").textContent = "copied";
        setTimeout(() => (box.querySelector("#cs-copy").textContent = "copy"), 1200);
      };
    } catch (e) {
      status(`error: ${String(e)}`);
    } finally {
      go.disabled = false;
    }
  };
})();

// self-test: node tiktok-extract.js   (pure helper, no DOM needed)
if (typeof document === "undefined" && typeof module !== "undefined") {
  const assert = require("assert");
  // Chrome 140+ ships Uint8Array.prototype.toBase64 natively; node (this
  // self-test's runtime) does not yet
  Uint8Array.prototype.toBase64 ??= function () {
    return Buffer.from(this).toString("base64");
  };
  const vid = {
    video: {
      playAddr: "http://a/low.mp4",
      bitrateInfo: [
        { Bitrate: 100, PlayAddr: { UrlList: ["http://a/low.mp4"] } },
        { Bitrate: 900, PlayAddr: { UrlList: ["http://a/high.mp4", "http://b/high.mp4"] } },
      ],
    },
  };
  assert.deepStrictEqual(videoMirrors(vid, false), [
    "http://a/high.mp4",
    "http://b/high.mp4",
    "http://a/low.mp4",
  ]);
  assert.deepStrictEqual(videoMirrors({ imagePost: {} }, false), []);
  assert.deepStrictEqual(videoMirrors(vid, true), []);
  assert.deepStrictEqual(videoMirrors(null, false), []);
  assert.strictEqual(isTikTokUrl("https://tiktok.com/video/1"), true);
  assert.strictEqual(isTikTokUrl("http://www.tiktok.com/video/1"), true);
  assert.strictEqual(isTikTokUrl("https://vm.tiktok.com/a"), true);
  assert.strictEqual(isTikTokUrl("https://evil.example/?next=tiktok.com"), false);
  assert.strictEqual(isTikTokUrl("https://tiktok.com.evil.example/video/1"), false);
  assert.strictEqual(isTikTokUrl("ftp://tiktok.com/video/1"), false);
  (async () => {
    const previousWindow = global.window;
    let popupCalls = 0;
    global.window = { open: () => { popupCalls++; return null; } };
    try {
      await assert.rejects(
        tiktokExtract(["https://www.tiktok.com/@test/video/1"]),
        /Pop-up blocked/
      );
      assert.strictEqual(popupCalls, 1);
      assert.strictEqual(tiktokExtract.lastFile, null);
    } finally {
      if (previousWindow === undefined) delete global.window;
      else global.window = previousWindow;
    }
    const previousDocument = global.document;
    const previousTimeout = global.setTimeout;
    const previousFetch = global.fetch;
    const previousCreateObjectURL = URL.createObjectURL;
    let openerWasCleared = false;
    let itemStruct = {};
    let locationHref = "about:blank";
    const worker = {
      opener: {},
      location: {
        set href(value) {
          openerWasCleared = worker.opener === null;
          locationHref = value;
        },
        get href() {
          return locationHref;
        },
      },
      stop() {},
      document: {
        get URL() {
          return locationHref;
        },
        createElementNS: () => ({ click() { locationHref = this.href; } }),
        querySelector: (selector) =>
          selector === "#__UNIVERSAL_DATA_FOR_REHYDRATION__"
            ? {
                textContent: JSON.stringify({
                  __DEFAULT_SCOPE__: {
                    "webapp.video-detail": { itemInfo: { itemStruct } },
                  },
                }),
              }
            : null,
        querySelectorAll: () => [],
      },
      close() {},
    };
    global.window = { open: () => { popupCalls++; return worker; } };
    global.document = {
      createElement: () => ({ click() {} }),
    };
    global.setTimeout = (callback) => {
      callback();
      return 0;
    };
    URL.createObjectURL = () => "blob:self-test";
    try {
      const passthroughUrl = "https://evil.example/?next=tiktok.com";
      assert.deepStrictEqual(await tiktokExtract([passthroughUrl]), [
        { url: passthroughUrl, passthrough: true },
      ]);
      const emojiUrlPrefix = "https://e.example/";
      const emojiUrl = emojiUrlPrefix + "😀".repeat(1050);
      const exactLimitUrl = emojiUrlPrefix + "😀".repeat(2048 - emojiUrlPrefix.length);
      const overLimitUrl = exactLimitUrl + "😀";
      assert.deepStrictEqual(await tiktokExtract([emojiUrl, exactLimitUrl, overLimitUrl]), [
        { url: emojiUrl, passthrough: true },
        { url: exactLimitUrl, passthrough: true },
      ]);
      assert.strictEqual(popupCalls, 1);
      // the server skips a refused URL and names it in the manifest instead
      // of failing the whole upload (services._require_url): this pre-drop
      // catches only what WHATWG already rejects (no host, oversized), so
      // those shapes neither reach the file nor open a popup, and a
      // WHATWG-parsed row ships for the server to decide
      const refusedUrls = [
        "https://",
        "https://www.tiktok.com/@u/video/1?" + "x".repeat(2100),
        "https://[x",
        `https://g.example/?q=${"x".repeat(2100)}`,
      ];
      assert.deepStrictEqual(
        await tiktokExtract([...refusedUrls, "https://ok.example/page"]),
        [{ url: "https://ok.example/page", passthrough: true }]);
      assert.deepStrictEqual(tiktokExtract.lastUrls, []);
      assert.strictEqual(popupCalls, 1);
      // a run of only refused tiktok.com links: no popup, no rows
      assert.deepStrictEqual(
        await tiktokExtract(["https://www.tiktok.com/@u/video/2?" + "x".repeat(2100)]),
        []);
      assert.strictEqual(popupCalls, 1);
      // urlsplit reads an empty netloc where WHATWG reads a host: the row
      // ships as passthrough and the server skips it with a manifest warning
      assert.deepStrictEqual(
        await tiktokExtract(["https:///foo"]),
        [{ url: "https:///foo", passthrough: true }]);
      assert.strictEqual(popupCalls, 1);
      await tiktokExtract(["https://www.tiktok.com/@test/video/1"]);
      assert.strictEqual(popupCalls, 2);
      assert.strictEqual(openerWasCleared, true);
      const imageUrl = "https://cdn.example/cover";
      const videoUrl = "https://cdn.example/video";
      itemStruct = { video: { cover: imageUrl, playAddr: videoUrl } };
      let imageReads = 0, videoReads = 0, imageCancelled = false, videoCancelled = false;
      const chunk = new Uint8Array(1e6);
      global.fetch = async (url, options) => {
        if (url === imageUrl) {
          assert.strictEqual(options, undefined);
          return new Response(new ReadableStream({
            pull(controller) { imageReads++; controller.enqueue(chunk); },
            cancel() { imageCancelled = true; },
          }, { highWaterMark: 0 }), { headers: { "Content-Length": "80000000" } });
        }
        assert.strictEqual(url, videoUrl);
        assert.deepStrictEqual(options, { credentials: "include" });
        return new Response(new ReadableStream({
          pull(controller) {
            if (++videoReads > 80) throw new Error("oversized stream was not cancelled");
            controller.enqueue(chunk);
          },
          cancel() { videoCancelled = true; },
        }, { highWaterMark: 0 }));
      };
      const [oversized] = await tiktokExtract(["https://www.tiktok.com/@test/video/2"]);
      assert.deepStrictEqual(oversized.images, [{ url: imageUrl }]);
      assert.deepStrictEqual(oversized.video, { urls: [videoUrl] });
      assert.strictEqual(imageReads, 0);
      assert.strictEqual(imageCancelled, true);
      assert.strictEqual(videoReads, 80);
      assert.strictEqual(videoCancelled, true);
      global.fetch = async (url) => {
        const bytes = url === imageUrl
          ? new Uint8Array([1, 2])
          : new Uint8Array([0, 0, 0, 0, 102, 116, 121, 112]);
        return new Response(bytes, { headers: { "Content-Length": String(bytes.length) } });
      };
      const [small] = await tiktokExtract(["https://www.tiktok.com/@test/video/3"]);
      assert.deepStrictEqual(small.images, [{ url: imageUrl, b64: "AQI=" }]);
      assert.deepStrictEqual(small.video, { urls: [videoUrl], b64: "AAAAAGZ0eXA=" });

      // file budget: once the next post would cross it, it stays unprocessed
      // (lastUrls) and only what fits is saved
      global.fetch = async (url) => {
        const bytes = url === imageUrl
          ? new Uint8Array([1, 2])
          : new Uint8Array([0, 0, 0, 0, 102, 116, 121, 112]);
        return new Response(bytes, { headers: { "Content-Length": String(bytes.length) } });
      };
      const budgetUrls = [
        "https://www.tiktok.com/@test/video/4",
        "https://www.tiktok.com/@test/video/5",
        "https://www.tiktok.com/@test/video/6",
      ];
      const split = await tiktokExtract(budgetUrls, null, 300);
      assert.deepStrictEqual(split.map((o) => o.url), [budgetUrls[0]]);
      assert.deepStrictEqual(tiktokExtract.lastUrls, budgetUrls.slice(1));
      assert.match(tiktokExtract.lastFile, /^tiktok-/);

      // one post over budget even alone must lose its media bytes, not make
      // an unimportable file: b64 goes, URLs stay, the file stays <= budget
      global.fetch = async (url) => {
        const video = new Uint8Array(400);
        video.set([0, 0, 0, 0, 102, 116, 121, 112]);
        const bytes = url === imageUrl ? new Uint8Array([1, 2]) : video;
        return new Response(bytes, { headers: { "Content-Length": String(bytes.length) } });
      };
      let savedBlob = null;
      const previousObjectURL = URL.createObjectURL;
      URL.createObjectURL = (blob) => {
        savedBlob = blob;
        return "blob:self-test";
      };
      const [huge] = await tiktokExtract(
        ["https://www.tiktok.com/@test/video/7"], null, 300,
      );
      URL.createObjectURL = previousObjectURL;
      assert.deepStrictEqual(huge.images, [{ url: imageUrl }]);
      assert.deepStrictEqual(huge.video, { urls: [videoUrl] });
      assert.deepStrictEqual(tiktokExtract.lastUrls, []);
      const savedSize = (await savedBlob.text()).length;
      assert.ok(savedSize <= 300, `saved file is ${savedSize} bytes > budget 300`);
      // item budget: passthrough and failed links count too, or the server
      // rejects the whole upload (services.MAX_IMPORT_ITEMS)
      const many = Array.from({ length: ITEM_BUDGET + 1 }, (_, k) =>
        `https://example.com/p/${k}`
      );
      const capped = await tiktokExtract(many);
      assert.strictEqual(capped.length, ITEM_BUDGET);
      assert.deepStrictEqual(capped[0], { url: many[0], passthrough: true });
      assert.deepStrictEqual(capped[ITEM_BUDGET - 1], {
        url: many[ITEM_BUDGET - 1],
        passthrough: true,
      });
      assert.deepStrictEqual(tiktokExtract.lastUrls, [many[ITEM_BUDGET]]);
      // media item budget (services.MAX_IMPORT_MEDIA_ITEMS): one image each,
      // no video; the post after the cap waits for the next run
      global.fetch = async () => new Response("", { status: 404 });
      itemStruct = { video: { cover: imageUrl } };
      const posts = Array.from({ length: MEDIA_ITEM_BUDGET + 1 }, (_, k) =>
        `https://www.tiktok.com/@test/video/m${k}`
      );
      const previousLog = console.log;
      console.log = () => {}; // one "ok" line per post would flood the CI log
      let mediaCapped;
      try {
        mediaCapped = await tiktokExtract(posts);
      } finally {
        console.log = previousLog;
      }
      assert.strictEqual(mediaCapped.length, MEDIA_ITEM_BUDGET);
      assert.deepStrictEqual(mediaCapped[MEDIA_ITEM_BUDGET - 1].images, [{ url: imageUrl }]);
      assert.deepStrictEqual(tiktokExtract.lastUrls, [posts[MEDIA_ITEM_BUDGET]]);
      // media file budget (services.MAX_IMPORT_MEDIA_FILES): two posts reach
      // the cap exactly, the third would pass it and waits with the rest
      const half = MEDIA_FILE_BUDGET / 2;
      itemStruct = {
        imagePost: {
          images: Array.from({ length: half }, (_, k) => ({
            imageURL: { urlList: [`${imageUrl}/${k}`] },
          })),
        },
      };
      const slidePosts = [1, 2, 3, 4].map((k) => `https://www.tiktok.com/@test/photo/${k}`);
      const fileCapped = await tiktokExtract(slidePosts);
      assert.deepStrictEqual(fileCapped.map((o) => o.url), slidePosts.slice(0, 2));
      assert.strictEqual(fileCapped[1].images.length, half);
      assert.deepStrictEqual(tiktokExtract.lastUrls, slidePosts.slice(2));

      // a popup like a real one: a navigation commits 400 ms after it starts
      // (about:blank at once), stop() cancels it, and the page before stays
      // readable until then. As in Chrome, about:blank gets the COOP of the page
      // that starts it. A COOP change moves the popup to a new browsing context
      // group, where this tab cannot read it. One exception: the first blank page
      // of a same-origin-allow-popups tab may change to a page without COOP.
      const link = (path) => `https://www.tiktok.com/@${path}`;
      const videoLink = link("a/video/1"), photoLink = link("b/photo/2");
      const shortLink = "https://vm.tiktok.com/ZMc/", shortTarget = link("c/video/3");
      const bareLink = link("d/video/4"), bareImage = "https://p16.tiktokcdn.com/d";
      const slowLink = link("e/video/5"), coopLink = link("f/video/6");
      const xmlLink = "https://www.tiktok.com/sitemap.xml"; // an XML or SVG response
      const awayLink = link("x/video/9"), closingLink = link("y/video/8");
      const leavingLink = link("n/video/7"), lateLink = link("l/video/10");
      const cdn = (name) => `https://cdn.example/${name}`;
      const post = (id, media) =>
        ({ item: { author: { uniqueId: id }, desc: `post ${id}`, ...media } });
      const pages = {
        // this page reloads itself when a link loads over it
        [videoLink]: { ...post("a", { video: { cover: cdn("a"), playAddr: cdn("a.mp4") } }), reloads: true },
        [photoLink]: post("b", { imagePost: { images: [{ imageURL: { urlList: [cdn("b")] } }] } }),
        [shortTarget]: post("c", { video: { cover: cdn("c"), playAddr: cdn("c.mp4") } }),
        // no data tag: the description and picture fallbacks read the page
        [bareLink]: { meta: { 'meta[name="description"]': "post d", 'meta[property="og:image"]': bareImage } },
        // would commit after the poll limit, while the next link waits for blank
        [slowLink]: { ...post("e", {}), delay: 12_600 },
        [coopLink]: { coop: "same-origin" },
        [xmlLink]: { xml: true },
        // a reset connection or a redirect away: a page of another origin
        [awayLink]: { hidden: true },
        // the user closes the popup while this link loads
        [closingLink]: { closes: true },
        // no data tag, and the page leaves for another origin after one read
        [leavingLink]: { meta: { 'meta[name="description"]': "post n", 'meta[property="og:image"]': bareImage }, leaves: true },
        // no data, and the page leaves in the pause after this link
        [lateLink]: { leavesInPause: true },
      };
      const openerCoop = "same-origin-allow-popups"; // the posts send no COOP
      let now = 0, pending = null, page;
      let blanks = 0, refusedBlank = 0;
      const navigate = (url, coop) => {
        if (slowPopup.closed || (url === "about:blank" && ++blanks === refusedBlank)) return;
        const target = url === shortLink ? shortTarget : url;
        const delay = target === "about:blank" ? 0 : pages[target]?.delay ?? 400;
        pending = { url: target, coop, at: now + delay };
      };
      const load = (url, coop, initial = false) => {
        const { item, meta = {}, ...behaviour } = pages[url] ?? {};
        const data = { __DEFAULT_SCOPE__: { "webapp.video-detail": { itemInfo: { itemStruct: item } } } };
        // as in the DOM: only an HTML element has click(), and createElement in
        // an XML or SVG document does not give an HTML element
        const html = "http://www.w3.org/1999/xhtml";
        const createElementNS = (namespace) => {
          if (namespace !== html) return {};
          const anchor = { click: () => navigate(anchor.href, coop) };
          return anchor;
        };
        const document = {
          URL: url,
          createElement: () => createElementNS(behaviour.xml ? null : html),
          createElementNS,
          querySelector: (selector) =>
            selector === "#__UNIVERSAL_DATA_FOR_REHYDRATION__" && item
              ? { textContent: JSON.stringify(data) }
              : selector in meta ? { content: meta[selector] } : null,
          querySelectorAll: () => [],
        };
        page = { ...behaviour, url, coop, initial, document };
      };
      const slowPopup = {
        location: {
          get href() {
            if (page.hidden) throw new Error("SecurityError");
            return page.url;
          },
          set href(url) {
            // this tab starts it: about:blank takes this tab's COOP
            if (url === "about:blank") navigate(url, openerCoop);
            else navigate(page.reloads ? page.url : url, pages[url]?.coop ?? "unsafe-none");
          },
        },
        get document() {
          if (page.hidden) throw new Error("SecurityError");
          const { document, leaves } = page;
          // read once, then the page leaves for another origin
          if (leaves) page = { ...page, hidden: true };
          return document;
        },
        stop() {
          if (page.hidden) throw new Error("SecurityError");
          pending = null;
        },
        close() {},
      };
      const openPopup = () => {
        slowPopup.closed = false;
        pending = null;
        load("about:blank", openerCoop, true);
        return slowPopup;
      };
      global.window = { open: openPopup };
      global.setTimeout = (callback, ms) => {
        now += ms;
        if (pending && pending.at <= now) {
          const { url, coop } = pending;
          pending = null;
          const moved = coop !== page.coop && !(page.initial && coop === "unsafe-none");
          load(url, coop);
          if (moved) slowPopup.closed = page.hidden = true;
          slowPopup.closed ||= page.closes;
        }
        if (ms === 500 && page.leavesInPause) page.hidden = true; // the pause after a link
        callback();
        return 0;
      };
      global.fetch = async () => new Response(new Uint8Array([0, 0, 0, 0, 102, 116, 121, 112]));
      const media = (out) => out.map(({ images, video, ...entry }) => ({
        ...entry,
        ...(images && { images: images.map((image) => image.url) }),
        ...(video && { video: video.urls }),
      }));
      const a = { url: videoLink, resolvedUrl: videoLink, author: "a", desc: "post a",
        images: [cdn("a")], video: [cdn("a.mp4")] };
      const b = { url: photoLink, resolvedUrl: photoLink, author: "b", desc: "post b",
        images: [cdn("b")] };
      const c = { url: shortLink, resolvedUrl: shortTarget, author: "c", desc: "post c",
        images: [cdn("c")], video: [cdn("c.mp4")] };
      const d = { url: bareLink, resolvedUrl: bareLink, author: "", desc: "post d",
        images: [bareImage] };
      assert.deepStrictEqual(
        media(await tiktokExtract([videoLink, photoLink, shortLink, bareLink])),
        [a, b, c, d]);
      // a popup that does not get blank keeps the page before: that link fails,
      // takes nothing from it, and the next link is fine
      const failed = (url) => ({ url, error: "Error: popup closed or did not get blank" });
      blanks = 0;
      refusedBlank = 1;
      assert.deepStrictEqual(
        media(await tiktokExtract([videoLink, photoLink, shortLink])),
        [a, failed(photoLink), c]);
      const descs = async (urls) => (await tiktokExtract(urls)).map((o) => o.desc ?? o.error);
      // a link that commits after the limit gets no data, and the next link
      // still gets its own post
      assert.deepStrictEqual(await descs([slowLink, photoLink]), ["", "post b"]);
      // a page with another COOP takes the popup away: the run stops there
      assert.deepStrictEqual(await descs([coopLink, photoLink]), []);
      assert.deepStrictEqual(tiktokExtract.lastUrls, [photoLink, coopLink]);
      // the next link still loads after an XML or SVG page
      assert.deepStrictEqual(await descs([xmlLink, photoLink]), ["", "post b"]);
      // a page of another origin loses the popup: the run stops at that link,
      // with no row for it, and keeps it and all later links. It goes last.
      assert.deepStrictEqual(
        media(await tiktokExtract([videoLink, awayLink, photoLink, shortLink])),
        [a]);
      assert.deepStrictEqual(tiktokExtract.lastUrls, [photoLink, shortLink, awayLink]);
      assert.strictEqual(tiktokExtract.lastPopupLost, true);
      // on the last link too: no later link is there to find the loss
      assert.deepStrictEqual(media(await tiktokExtract([videoLink, awayLink])), [a]);
      assert.deepStrictEqual(tiktokExtract.lastUrls, [awayLink]);
      assert.strictEqual(tiktokExtract.lastPopupLost, true);
      // a later link that needs no popup does not run either
      const otherLink = "https://example.com/p";
      assert.deepStrictEqual(await tiktokExtract([awayLink, otherLink]), []);
      assert.deepStrictEqual(tiktokExtract.lastUrls, [otherLink, awayLink]);
      await tiktokExtract([videoLink]);
      assert.strictEqual(tiktokExtract.lastPopupLost, false);
      // a page that leaves on its own after the read keeps its post: the next
      // link finds the popup lost
      const fetchMedia = global.fetch;
      global.fetch = (url) => {
        if (url === cdn("a")) page.hidden = true;
        return fetchMedia(url);
      };
      assert.deepStrictEqual(media(await tiktokExtract([videoLink, photoLink])), [a]);
      assert.deepStrictEqual(tiktokExtract.lastUrls, [photoLink]);
      // on the last link no later one finds it, and the popup stays open
      assert.deepStrictEqual(media(await tiktokExtract([videoLink])), [a]);
      assert.deepStrictEqual(tiktokExtract.lastUrls, []);
      assert.strictEqual(tiktokExtract.lastPopupLost, true);
      // a popup closed during the read stops the run before a later link that
      // needs no popup
      global.fetch = (url) => {
        if (url === cdn("a")) slowPopup.closed = true;
        return fetchMedia(url);
      };
      assert.deepStrictEqual(media(await tiktokExtract([videoLink, otherLink])), [a]);
      assert.deepStrictEqual(tiktokExtract.lastUrls, [otherLink]);
      assert.strictEqual(tiktokExtract.lastPopupLost, true);
      // a cap that stops the run does not hide the loss: with a budget of 1 byte
      // the second post does not fit, and the popup is lost while it is read
      global.fetch = (url) => {
        if (url === cdn("b")) page.hidden = true;
        return fetchMedia(url);
      };
      assert.strictEqual((await tiktokExtract([videoLink, photoLink], null, 1)).length, 1);
      assert.deepStrictEqual(tiktokExtract.lastUrls, [photoLink]);
      assert.strictEqual(tiktokExtract.lastPopupLost, true);
      global.fetch = fetchMedia;
      // a page read before it leaves keeps its post, data tag or not
      assert.deepStrictEqual(media(await tiktokExtract([leavingLink, photoLink])), [
        { url: leavingLink, resolvedUrl: leavingLink, author: "", desc: "post n", images: [bareImage] },
      ]);
      assert.deepStrictEqual(tiktokExtract.lastUrls, [photoLink]);
      // a popup lost after a link gave nothing: that link stays in the box, also
      // as the last one. A link without data before a read one keeps its row
      assert.deepStrictEqual(await descs([xmlLink, videoLink, lateLink, photoLink]), ["", "post a"]);
      assert.deepStrictEqual(tiktokExtract.lastUrls, [photoLink, lateLink]);
      assert.deepStrictEqual(await descs([videoLink, lateLink]), ["post a"]);
      assert.deepStrictEqual(tiktokExtract.lastUrls, [lateLink]);
      // a popup that closes while a link loads gives no row for that link
      assert.deepStrictEqual(await tiktokExtract([closingLink]), []);
      assert.deepStrictEqual(tiktokExtract.lastUrls, [closingLink]);
      // a popup closed on its blank page reads as blank, but loads nothing:
      // it is lost too
      global.window = { open: () => {
        openPopup();
        slowPopup.closed = true;
        return slowPopup;
      } };
      assert.deepStrictEqual(await tiktokExtract([videoLink]), []);
      assert.deepStrictEqual(tiktokExtract.lastUrls, [videoLink]);
      // the panel: a plain web link is saved but is not a post, and after a
      // lost popup the panel says to close the window
      const els = {};
      global.document = {
        createElement: () => ({
          style: {},
          click() {},
          querySelector: (id) => (els[id] ??= { style: {} }),
        }),
        body: { append() {} },
      };
      delete require.cache[__filename];
      require(__filename); // with a document: builds the panel, no self-test
      const panel = async (links) => {
        els["#cs-urls"] = { value: links.join("\n") };
        await els["#cs-go"].onclick();
        return els["#cs-status"].textContent;
      };
      global.window = { open: openPopup };
      assert.strictEqual(await panel([otherLink, awayLink]),
        "pop-up window stopped working: saved 1 link(s); 1 link(s) left in the box — close that window and run again for the rest");
      assert.strictEqual(await panel([leavingLink]),
        "close the pop-up window if it is still open. done: 1 ok, 0 failed. saved by your browser as:");
      assert.strictEqual(
        await panel(Array.from({ length: ITEM_BUDGET + 1 }, (_, k) => `${otherLink}/${k}`)),
        `file budget hit: saved what fits (${ITEM_BUDGET} links); 1 link(s) left in the box — run again for the rest`);
    } finally {
      if (previousWindow === undefined) delete global.window;
      else global.window = previousWindow;
      if (previousDocument === undefined) delete global.document;
      else global.document = previousDocument;
      global.setTimeout = previousTimeout;
      if (previousCreateObjectURL === undefined) delete URL.createObjectURL;
      else URL.createObjectURL = previousCreateObjectURL;
      if (previousFetch === undefined) delete global.fetch;
      else global.fetch = previousFetch;
    }
    console.log("tiktok-extract self-test ok");
  })().catch((error) => {
    console.error(error);
    process.exitCode = 1;
  });
}
