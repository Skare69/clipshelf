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
  // the server refuses a host-less, unparseable or oversized URL and would
  // fail the whole upload with a 400 (services._require_url): drop those
  // before any branch carries them into the file — passthrough rows, worker
  // entries and error rows all key on this url. TikTok-host refused links
  // open no worker popup.
  const pending = urls.filter(serverTakes);
  const needsWorker = pending.some(isTikTokUrl);
  const worker = needsWorker
    ? window.open("about:blank", "cs_worker", "width=1000,height=800")
    : null;
  if (needsWorker && !worker)
    throw new Error("Pop-up blocked — allow pop-ups for tiktok.com and click extract again.");
  if (worker) worker.opener = null;
  const out = [];
  const rest = [];
  let i = 0, bytes = 0, mediaItems = 0, mediaFiles = 0;
  for (const url of pending) {
    if (out.length >= ITEM_BUDGET) {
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
      console.log("ok", url, `${images.length} images${video?.b64 ? ", video" : ""}`);
    } catch (e) {
      out.push({ url, error: String(e) });
      console.warn("fail", url, e);
    }
    await new Promise((r) => setTimeout(r, 500)); // courtesy gap
  }
  worker?.close();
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
        status(
          `file budget hit: saved what fits (${ok} posts); ${rest.length} ` +
            "link(s) left in the box — run again for the rest"
        );
      } else {
        status(`done: ${ok} ok, ${out.length - ok} failed. saved by your browser as:`);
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
      document: {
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
      assert.strictEqual(popupCalls, 1);
      // the server refuses a host-less, unparseable or oversized URL and
      // fails the whole upload with a 400: dropped before any branch, so a
      // refused tiktok.com link opens no popup and emits no row
      const refusedUrls = [
        "https://",
        "https:///foo",
        "https:///www.tiktok.com/@u/video/1",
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
