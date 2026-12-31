"""DB-free acquisition: public pages, TikTok, and browser-export imports.

acquire(url, directory) returns the contract source dict; import_export(items,
directory) normalizes tiktok.json / staged-media items into the same shape.
All network traffic goes through clipshelf.network (pinned, bounded). Extractors
run with fixed argument arrays through the bounded loopback proxy; no user
cookies, no ambient extractor configs, no arbitrary tool options, and ffmpeg/
ffprobe only ever touch local published files.
"""
import base64
import contextlib
import io
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.parse

from django.conf import settings
from PIL import Image

from clipshelf import network
from clipshelf.lib import MAX_URL_LENGTH, PageParser, has_controls, is_short, is_tiktok, norm

__all__ = ["AcquisitionError", "ListingError", "acquire", "import_export",
           "list_profile_posts", "validate_image", "validate_video_file"]

PAGE_MAX_BYTES = 8 << 20          # HTML/JSON page fetch ceiling
MEDIA_MAX_BYTES = 256 << 20       # direct image/video/audio link ceiling
IMPORT_MEDIA_MAX_BYTES = 96 << 20 # per embedded/imported media file ceiling
EXTRACTOR_TIMEOUT = 900           # per extractor subprocess run, seconds
VIDEO_MAX_DURATION = 900          # seconds of video we are willing to keep
IMAGE_MAX_PIXELS = 16384          # per-axis decoded image bound
IMAGE_AREA_MAX = 40_000_000       # total decoded pixel bound; caps buffer memory
# one admitted frame buffer at 8 bytes/pixel plus decoder padding headroom:
# an exact-bound RGBA64 frame uses the whole pixel budget before ffmpeg adds
# buffer padding, so the ceiling sits above it (CLIP-397)
PROBE_MAX_ALLOC = IMAGE_AREA_MAX * 8 + (64 << 20)

IMAGE_TYPES = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png",
               "webp": "image/webp", "gif": "image/gif", "avif": "image/avif"}
VIDEO_TYPES = {"mp4": "video/mp4", "mov": "video/quicktime", "webm": "video/webm",
               "m4v": "video/x-m4v", "mkv": "video/x-matroska"}
AUDIO_TYPES = {"mp3": "audio/mpeg", "m4a": "audio/mp4", "aac": "audio/aac",
               "ogg": "audio/ogg", "opus": "audio/opus", "wav": "audio/wav"}
CAPTION_EXTS = {"srt", "vtt"}
_IMAGE_FORMAT_TYPE = {"JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp",
                      "GIF": "image/gif", "AVIF": "image/avif"}
# Added when a video has no TikTok captions; worker transcription removes it
# once a local transcript fills the gap (services.store_transcript).
NO_CAPTIONS_WARNING = "no captions available; spoken content was not acquired"


class AcquisitionError(Exception):
    """Invalid or oversized input; per-URL failures become source status."""


class ListingError(AcquisitionError):
    """A profile listing failed; str names the honest _tiktok_failure reason."""


PROFILE_LIST_MAX = 200           # posts per profile listing window
PROFILE_TITLE_MAX = 300          # characters kept per listed post title


class ImportBudgetExhausted(AcquisitionError):
    """ImportBudget.spend or charge_bytes failed; import_export turns it into
    per-item errors."""


IMPORT_TIME_BUDGET = 30 * 60      # inline network work per import, seconds
IMPORT_FETCH_BUDGET = 2000        # network fetches per import
# The default byte allowance (CLIPSHELF_IMPORT_BUDGET_BYTES) is parsed in
# clipshelf/project/settings.py, next to the other import ceilings.


class ImportBudget:
    """Total fetch, wall-clock, and byte allowance for one import_items call,
    so one upload with many slow or large media URLs cannot fill shared
    storage or hold a worker slot for days. import_export fails the remaining
    media items honestly once a bound is spent."""

    def __init__(self, fetches=None, seconds=None, bytes=None):
        self.left = IMPORT_FETCH_BUDGET if fetches is None else fetches
        self.deadline = time.monotonic() + (
            IMPORT_TIME_BUDGET if seconds is None else seconds)
        self.left_bytes = (
            settings.CLIPSHELF_IMPORT_BUDGET_BYTES if bytes is None else bytes)

    def spend(self):
        """Charge one network fetch; raise once any bound is spent."""
        if self.left_bytes <= 0:
            raise ImportBudgetExhausted("import media byte budget exhausted")
        if self.left <= 0 or time.monotonic() >= self.deadline:
            raise ImportBudgetExhausted("import fetch budget exhausted")
        self.left -= 1

    def charge_bytes(self, count):
        """Charge media bytes as they arrive; raise once any bound is spent,
        before the allowance is crossed, so the crossing file is discarded
        whole, never written. URL media passes spend() first, so this
        deadline check is what holds the wall-clock bound for embedded
        b64/path media."""
        if count > self.left_bytes:
            raise ImportBudgetExhausted("import media byte budget exhausted")
        # CLIP-398: embedded media ran no deadline check, so a spent budget
        # still decoded every accepted image. Measured on the import path
        # (validate_image) with the locked Pillow 13.0.0, taskset -c 0 and
        # a 2 GiB ulimit -v cap: a 1588-byte 8000x5000 lossless WebP
        # decodes in 0.6305 s, 15742 such files fit one 32 MiB upload (the
        # largest such upload parse_upload admits), a product of 9925 s
        # past the 1800 s budget; PNG: median 0.3779 s, 198 files, product 75 s.
        if time.monotonic() >= self.deadline:
            raise ImportBudgetExhausted("import fetch budget exhausted")
        self.left_bytes -= count


def new_source(original_url):
    return {"url": norm(original_url) or original_url, "original_url": original_url,
            "title": "", "desc": "", "text": "", "links": [], "assets": [],
            "acquisition": "error", "warnings": [], "metadata": {}}


def _warn(source, message):
    message = str(message)[:500]
    if message not in source["warnings"]:
        source["warnings"].append(message)


# ---------------------------------------------------------------- assets

def _safe_name(name, fallback="file"):
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", os.path.basename(str(name or ""))).strip("._")
    return (name or fallback)[:80]


def _target_path(directory, filename, source, counter):
    stem, ext = os.path.splitext(_safe_name(filename))
    suffix = f"_{counter}" if counter else ""
    target = os.path.join(
        directory, f"{len(source['assets']):02d}_{stem}{suffix}{ext}")
    if os.path.realpath(directory) != os.path.commonpath(
            [os.path.realpath(directory), os.path.realpath(target)]):
        raise AcquisitionError("asset path escaped directory")
    return target


def _open_target(directory, filename, source):
    counter = 0
    while True:
        target = _target_path(directory, filename, source, counter)
        try:
            return target, open(target, "xb")
        except FileExistsError:
            counter += 1


def store_bytes(source, directory, filename, data, kind, content_type):
    target, fh = _open_target(directory, filename, source)
    with fh:
        fh.write(data)
    source["assets"].append({"path": target, "kind": kind,
                             "content_type": content_type, "position": len(source["assets"])})
    return target


def adopt_file(source, src_path, directory, kind, content_type):
    with open(src_path, "rb") as src:
        target, fh = _open_target(directory, os.path.basename(src_path), source)
        with fh:
            shutil.copyfileobj(src, fh)
    source["assets"].append({"path": target, "kind": kind,
                             "content_type": content_type, "position": len(source["assets"])})
    return target


# -------------------------------------------------------------- validators

def validate_image(data):
    """Full decode bounds check; returns content type or raises ValueError."""
    with Image.open(io.BytesIO(data)) as im:
        if max(im.size) > IMAGE_MAX_PIXELS or im.width * im.height > IMAGE_AREA_MAX:
            raise ValueError(f"image dimensions {im.size} exceed bound")
        im.load()
        return _IMAGE_FORMAT_TYPE.get(im.format, f"image/{(im.format or 'unknown').lower()}")

def bounded_media_args():
    """Fixed options for every ffprobe/ffmpeg open of page-controlled media:
    max_pixels makes the decoder itself refuse frames beyond IMAGE_AREA_MAX
    at the open, before any frame buffer is allocated (the bound sits at the
    operation, not at a later inspection), and no single allocation may
    exceed one admitted frame buffer (CLIP-397)."""
    return ["-max_alloc", str(PROBE_MAX_ALLOC), "-max_pixels", str(IMAGE_AREA_MAX)]

def extractor_tool_wrappers(outdir):
    """ffmpeg/ffprobe sh wrappers for extractor children (POSIX only).

    yt-dlp spawns its own ffmpeg/ffprobe for format probing, downloads and
    merges before clipshelf validates the files, and its option syntax cannot
    bound every such open (bare ffprobe probes take no placement prefix), so
    the wrappers inject bounded_media_args() before every argument: whichever
    position yt-dlp chooses, the decoder-side bound sits before the inputs.
    Returns the wrapper directory, or None where a sh script cannot exec."""
    if os.name == "nt":
        return None
    bindir = os.path.join(outdir, "media-tools")
    os.makedirs(bindir, exist_ok=True)
    options = " ".join(shlex.quote(part) for part in bounded_media_args())
    written = 0
    for name in ("ffmpeg", "ffprobe"):
        real = shutil.which(name)
        if not real:
            continue
        script = os.path.join(bindir, name)
        with open(script, "w", encoding="ascii") as fh:
            fh.write(f"#! /bin/sh\nexec {shlex.quote(real)} {options} \"$@\"\n")
        os.chmod(script, 0o755)
        written += 1
    return bindir if written else None

def validate_video_file(path):
    """ffprobe the local published file; raises ValueError when unplayable.

    Returns metadata dict {duration,...}; protocol use is file-only because the
    path is a local file and ffprobe runs with a fixed argument array under
    bounded_media_args(): the decoder refuses frames beyond the pixel bound
    before allocating them, and every video stream must carry a dimension
    proof within that bound or the file is refused (fail-closed, CLIP-397).
    """
    probe = shutil.which("ffprobe")
    if not probe:
        raise OSError("ffprobe not installed")
    cmd = [probe, "-v", "error", *bounded_media_args(),
           "-protocol_whitelist", "file",
           "-show_entries", "format=duration:stream=codec_type,width,height",
           "-of", "json", path]
    proc = subprocess.run(cmd, capture_output=True, timeout=60, check=False)
    if proc.returncode != 0:
        raise ValueError(f"ffprobe rejected file: {proc.stderr.decode(errors='replace')[:300]}")
    info = json.loads(proc.stdout or "{}")
    streams = info.get("streams") or []
    if not any(s.get("codec_type") == "video" for s in streams):
        raise ValueError("no video stream")
    # fail-closed frame proof (CLIP-397): the decoder already refused any
    # frame beyond the pixel bound at the open (max_pixels), so the check
    # below never races a decode; a video stream without positive integer
    # dimensions carries no proof and refuses the file
    for s in streams:
        if s.get("codec_type") != "video":
            continue
        width, height = s.get("width"), s.get("height")
        if (not isinstance(width, int) or isinstance(width, bool)
                or not isinstance(height, int) or isinstance(height, bool)
                or width <= 0 or height <= 0):
            raise ValueError("video stream without frame dimensions")
        if width * height > IMAGE_AREA_MAX:
            raise ValueError(f"frame dimensions {width}x{height} exceed bound")
    duration = float((info.get("format") or {}).get("duration") or 0)
    if duration > VIDEO_MAX_DURATION:
        raise ValueError(f"duration {duration:.0f}s exceeds {VIDEO_MAX_DURATION}s bound")
    return {"duration": duration}


# --------------------------------------------------------------- pages

def _network_status(source, exc):
    """Honest status for a refused/failed public fetch: a deterministic policy
    refusal blocks; transport failures are transient errors and get retried."""
    _warn(source, str(exc))
    source["acquisition"] = "blocked" if isinstance(exc, network.Refused) else "error"


def _direct_media_cap(ctype):
    """One-fetch size bound: direct image/video gets the media ceiling,
    everything else keeps the page ceiling."""
    return MEDIA_MAX_BYTES if ctype.startswith(("image/", "video/")) else PAGE_MAX_BYTES


def _acquire_page(url, directory, source, budget=None):
    resp = network.fetch_public(url, max_bytes=_direct_media_cap,
                                timeout=max(network.DEFAULT_TIMEOUT, 120))
    if budget is not None:
        budget.charge_bytes(len(resp["body"]))
    ctype = resp["content_type"]
    if ctype.startswith("image/"):
        store_bytes(source, directory, _filename_from_url(resp["url"]), resp["body"],
                    "image", ctype)
        source["metadata"].update({"media": "image", "metadata": "none",
                                   "captions": "none", "tier": "server", "failure": "none"})
        source["acquisition"] = "complete"
        return
    if ctype.startswith("video/"):
        path = store_bytes(source, directory, _filename_from_url(resp["url"]), resp["body"],
                           "video", ctype)
        source["metadata"].update({"media": "video", "metadata": "none",
                                   "captions": "none", "tier": "server", "failure": "none"})
        try:
            validate_video_file(path)
        except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
            os.remove(path)
            source["assets"].pop()
            _warn(source, f"video failed validation: {exc}")
            source["acquisition"] = "partial"
            return
        source["acquisition"] = "complete"
        return
    # default: HTML/document page, parsed for title/desc/readable text/links
    parser = PageParser()
    try:
        parser.feed(resp["body"].decode("utf-8", errors="replace"))
        parser.close()
    except Exception as exc:  # malformed markup must not lose the page bytes
        _warn(source, f"page parse failed: {exc}")
    store_bytes(source, directory, _filename_from_url(resp["url"], "page.html"),
                resp["body"], "page", ctype or "application/octet-stream")
    source["title"] = parser.title.strip()[:500]
    source["desc"] = (parser.desc or "").strip()[:4000]
    source["text"] = parser.text
    seen, links = set(), []
    for href, anchor in parser.links:
        if len(links) >= 50:
            _warn(source, "page links truncated at 50")
            break
        absolute = norm(urllib.parse.urljoin(resp["url"], href))
        if absolute and len(absolute) > MAX_URL_LENGTH:
            # calendar/share/tracking hrefs run long; one of them must not
            # fail the whole capture in store_source's URL validation
            _warn(source, f"page link dropped: longer than {MAX_URL_LENGTH} characters")
            continue
        if absolute and has_controls(absolute):
            # store_source refuses control bytes (ESC and BEL carry an OSC 52
            # clipboard write); one such href must not fail the capture either
            _warn(source, "page link dropped: contains control characters")
            continue
        if absolute and absolute not in seen:
            seen.add(absolute)
            links.append({"url": absolute, "title": anchor[:300]})
    source["links"] = links
    source["metadata"].update({"media": "page", "metadata": "og" if parser.desc else "none",
                               "captions": "none", "tier": "server", "failure": "none"})
    source["acquisition"] = "complete"
    if not source["title"]:
        _warn(source, "no title found in page")


def _filename_from_url(url, fallback="file"):
    name = os.path.basename(urllib.parse.urlsplit(url).path)
    return _safe_name(name, fallback)


# --------------------------------------------------------------- tiktok

def _tiktok_failure(stderr_text):
    """Best-effort honest mapping of extractor errors (research §6/§7)."""
    text = (stderr_text or "").lower()
    if "10216" in text or "10222" in text or ("login" in text and "requir" in text):
        return "private"
    if "10204" in text:
        return "unavailable"
    if "10231" in text or "region" in text:
        return "blocked"
    if "challenge" in text or "please wait" in text or "captcha" in text:
        return "challenge"
    return "blocked"


def _resolve_shortlink(url, source):
    if not is_short(url) or "tiktok" not in (urllib.parse.urlsplit(url).hostname or ""):
        return url
    try:
        resp = network.fetch_public(url, max_bytes=64 << 10,
                                    user_agent=network.UA_FACEBOOK)
        return resp["url"]
    except network.NetworkError as exc:
        _warn(source, f"shortlink resolve failed: {exc}")
        return url


def _oembed(canonical, source):
    """Metadata floor so an entry is never contentless (tolerates 400)."""
    try:
        resp = network.fetch_public(
            "https://www.tiktok.com/oembed?url=" + urllib.parse.quote(canonical, safe=""),
            max_bytes=1 << 20)
        data = json.loads(resp["body"].decode("utf-8", errors="replace"))
        source["metadata"]["metadata"] = "oembed"
        return {"title": str(data.get("title") or "")[:500],
                "author": str(data.get("author_name") or "")[:200],
                "thumbnail_url": data.get("thumbnail_url") or ""}
    except Exception:
        return {"title": "", "author": "", "thumbnail_url": ""}


def _extractor_argv(tool, proxy, outdir, url):
    """Fixed argument arrays; --ignore-config/--no-cookies kill ambient state."""
    ffmpeg = shutil.which("ffmpeg")
    if tool == "ytdlp":
        argv = [sys.executable, "-m", "yt_dlp", "--ignore-config", "--no-cookies",
                "--no-cookies-from-browser", "--proxy", proxy, "--socket-timeout", "30",
                "--retries", "3", "--no-playlist", "--quiet", "--no-progress",
                "--write-subs", "--write-auto-subs", "--sub-langs", ".*",
                "--sub-format", "srt/vtt/best", "--write-info-json",
                "--max-filesize", str(IMPORT_MEDIA_MAX_BYTES),
                "--paths", outdir, "-o", "%(id)s.%(ext)s"]
        if not ffmpeg:
            return argv + [url]
        bindir = extractor_tool_wrappers(outdir)
        if bindir:
            # yt-dlp probes, downloads and merges with its own ffmpeg/ffprobe
            # before clipshelf validates the files; the wrappers carry the
            # decoder-side bound into every one of those opens (CLIP-397)
            argv += ["--ffmpeg-location", bindir]
            return argv + [url]
        # no sh exec (Windows): bound the ffmpeg inputs through the
        # documented _i placement prefixes instead; bare ffprobe probes
        # stay unbounded there
        argv += ["--ffmpeg-location", ffmpeg,
                 "--downloader-args", f"ffmpeg_i:-max_pixels {IMAGE_AREA_MAX}",
                 "--postprocessor-args",
                 f"Merger+ffmpeg_i1:-max_pixels {IMAGE_AREA_MAX}",
                 "--postprocessor-args",
                 f"Merger+ffmpeg_i2:-max_pixels {IMAGE_AREA_MAX}"]
        return argv + [url]
    return [sys.executable, "-m", "gallery_dl", "--ignore-config", "--proxy", proxy,
            "-d", outdir, "--write-metadata", "-o", "retries=2",
            "-o", "filesize-max=200M", url]


def _kill_group(proc):
    """Kill the extractor's process tree and reap it. The child is a session
    leader (start_new_session=True), so on POSIX its pgid is its pid and every
    extractor-spawned grandchild inherits the group (yt-dlp never detaches
    ffmpeg); os.killpg ends an orphaned ffmpeg with the job. Windows is a
    shipped host and has no process groups (start_new_session is ignored
    there), so only the direct child can be killed. The bounded reaps keep an
    escaped pipe holder from hanging the caller."""
    killpg = getattr(os, "killpg", None)
    if killpg is not None:
        try:
            killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except OSError:
            proc.kill()
    else:
        proc.kill()
    try:
        proc.communicate(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            proc.communicate(timeout=5)


def _run_grouped(argv, timeout):
    """Bounded extractor subprocess run in its own session: every failure out
    of communicate — the timeout, an interrupted read, any other error —
    kills the whole process group, the cleanup subprocess.run guarantees for
    its child (killing only the direct child left an orphaned ffmpeg holding
    an egress tunnel slot). Returns (returncode, stdout, stderr)."""
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            env=network.extractor_env(), shell=False,
                            start_new_session=True)
    try:
        try:
            out, err = proc.communicate(timeout=timeout)
        except BaseException:
            _kill_group(proc)
            raise
    finally:
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                with contextlib.suppress(OSError, ValueError):
                    stream.close()
    return proc.returncode, out, err


def _run_extractor(argv):
    """Bounded subprocess, allowlisted env, honest (code, tail-of-stderr) result."""
    try:
        code, _out, err = _run_grouped(argv, EXTRACTOR_TIMEOUT)
        return code, err.decode(errors="replace")[-4000:]
    except subprocess.TimeoutExpired:
        return 124, f"extractor exceeded {EXTRACTOR_TIMEOUT}s time bound"


def _collect_files(outdir, source, directory, budget=None):
    """Classify extractor output into contract assets + captions text/info.

    Extractor --max-filesize/filesize-max flags only hold for an announced
    Content-Length, so MEDIA_MAX_BYTES is re-checked locally per file and per
    attempt before anything is read or adopted. The import byte budget charges
    each adopted file before it is read; a spent budget fails the item."""
    captions_text, info = "", {}
    adopted = 0
    for root, _dirs, files in os.walk(outdir):
        for name in sorted(files):
            src = os.path.join(root, name)
            ext = name.rsplit(".", 1)[-1].lower()
            size = os.path.getsize(src)
            if size > MEDIA_MAX_BYTES:
                _warn(source, f"{name} skipped: above {MEDIA_MAX_BYTES} byte bound")
                continue
            if name.endswith(".json"):
                try:
                    with open(src, encoding="utf-8", errors="replace") as fh:
                        data = json.load(fh)
                    if isinstance(data, dict):
                        info.update(data)
                except Exception as exc:
                    _warn(source, f"metadata file unreadable: {exc}")
                continue
            if adopted + size > MEDIA_MAX_BYTES:
                _warn(source, f"per-attempt media bound reached; {name} skipped")
                continue
            if budget is not None:
                budget.charge_bytes(size)
            if ext in CAPTION_EXTS:
                with open(src, "rb") as fh:
                    captions_text = _caption_text(fh.read())
                adopt_file(source, src, directory, "captions", "application/x-subrip")
                adopted += size
            elif ext in IMAGE_TYPES:
                with open(src, "rb") as fh:
                    data = fh.read()
                try:
                    ctype = validate_image(data)
                except Exception as exc:
                    _warn(source, f"image {name} failed validation: {exc}")
                    continue
                adopt_file(source, src, directory, "image", ctype)
                adopted += size
            elif ext in VIDEO_TYPES:
                ctype = VIDEO_TYPES[ext]
                with open(src, "rb") as fh:
                    header = fh.read(16)
                if len(header) < 12:
                    _warn(source, f"video {name} truncated")
                    continue
                adopt_file(source, src, directory, "video", ctype)
                adopted += size
                try:
                    validate_video_file(source["assets"][-1]["path"])
                except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
                    os.remove(source["assets"].pop()["path"])
                    adopted -= size
                    _warn(source, f"video failed validation: {exc}")
                    source["acquisition"] = "partial"
            elif ext in AUDIO_TYPES:
                adopt_file(source, src, directory, "audio", AUDIO_TYPES[ext])
                adopted += size
    return captions_text, info


def _caption_text(raw):
    """srt/vtt -> bounded plain text; timestamps/cue junk stripped."""
    lines = []
    for line in raw.decode("utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line == "WEBVTT" or line.isdigit() or re.match(
                r"^\d{1,2}:\d{2}(:\d{2})?[.,]\d{3}", line) or line.startswith(("NOTE", "STYLE")):
            continue
        lines.append(line)
    text = " ".join(" ".join(lines).split())[:20000]
    return text


def _media_summary(source):
    kinds = [a["kind"] for a in source["assets"]]
    if "video" in kinds:
        media = "video"
    elif kinds.count("image") > 1:
        media = f"slides({kinds.count('image')})"
    elif "image" in kinds:
        media = "image"
    elif "audio" in kinds:
        media = "audio"
    else:
        media = "none"
    return media


def _acquire_tiktok(url, directory, source, budget=None):
    source["metadata"]["captions"] = "none"
    canonical = _resolve_shortlink(url, source)
    source["url"] = norm(canonical) or canonical
    oem = _oembed(canonical, source)
    photo = "/photo/" in urllib.parse.urlsplit(canonical).path
    order = (("gallery_dl", "ytdlp") if photo else ("ytdlp", "gallery_dl"))
    workdir = tempfile.mkdtemp(dir=directory, prefix=".dl-")
    stderr_log = ""
    try:
        with network.extractor_egress() as proxy:
            for tool in order:
                outdir = tempfile.mkdtemp(dir=workdir, prefix=f"{tool}-")
                code, err = _run_extractor(_extractor_argv(tool, proxy, outdir, canonical))
                stderr_log += "\n" + err
                captions, info = _collect_files(outdir, source, directory, budget)
                if info:
                    source["title"] = source["title"] or str(info.get("title") or "")[:500]
                    source["desc"] = (source["desc"]
                                      or str(info.get("description") or info.get("desc") or ""))[:4000]
                if captions and not source["text"]:
                    source["text"] = captions
                    source["metadata"]["captions"] = "asr"
                if code == 0 and source["assets"]:
                    break
    finally:
        shutil.rmtree(workdir, ignore_errors=True)

    media = _media_summary(source)
    source["metadata"].update({"media": media, "metadata": source["metadata"].get("metadata", "none"),
                               "tier": "server"})
    source["title"] = source["title"] or oem["title"] or (
        f"@{oem['author']}" if oem["author"] else "")
    cover_only = False
    if media == "none" and oem["thumbnail_url"]:
        try:  # cache the signed thumbnail bytes; never store the expiring URL
            thumb = network.fetch_public(oem["thumbnail_url"], max_bytes=16 << 20)
            if budget is not None:
                budget.charge_bytes(len(thumb["body"]))
            store_bytes(source, directory, "cover.img", thumb["body"], "image",
                        thumb["content_type"] or "image/jpeg")
            cover_only = True
        except network.NetworkError as exc:
            _warn(source, f"thumbnail fetch failed: {exc}")
    media = _media_summary(source)
    source["metadata"]["media"] = media
    if media == "audio":
        # yt-dlp on a photo post yields audio only; slides were NOT acquired
        source["acquisition"] = "partial"
        _warn(source, "audio only; primary media (slides/video) missing — "
                      "retry or browser export")
    elif media != "none":
        video_validation_failed = any(
            warning.startswith("video failed validation")
            for warning in source["warnings"])
        source["acquisition"] = ("partial" if cover_only or video_validation_failed
                                 else "complete")
        if media == "video" and source["metadata"].get("captions") == "none":
            _warn(source, NO_CAPTIONS_WARNING)
    else:
        failure = _tiktok_failure(stderr_log)
        source["metadata"]["failure"] = failure
        video_validation_failed = any(
            warning.startswith("video failed validation")
            for warning in source["warnings"])
        if (source["metadata"].get("metadata") == "oembed" or source["assets"]
                or video_validation_failed):
            source["acquisition"] = "partial"
            _warn(source, f"metadata only; media acquisition failed ({failure})")
        else:
            source["acquisition"] = "blocked" if failure != "error" else "error"
            _warn(source, f"no metadata or media acquired ({failure}); "
                          "retry or browser import")


# ------------------------------------------------- profile listing (follows)

def _profile_list_argv(proxy, url):
    """Fixed argument array; --flat-playlist reads ids and URLs only, never
    media, so one listing costs one request round trip."""
    return [sys.executable, "-m", "yt_dlp", "--ignore-config", "--no-cookies",
            "--no-cookies-from-browser", "--proxy", proxy, "--socket-timeout", "30",
            "--retries", "3", "--flat-playlist", "-J",
            "--playlist-items", f"1:{PROFILE_LIST_MAX}", url]


def _run_listing(argv, timeout=EXTRACTOR_TIMEOUT):
    """Bounded subprocess like _run_extractor, but stdout is the payload."""
    try:
        code, out, err = _run_grouped(argv, timeout)
    except subprocess.TimeoutExpired:
        return 124, b"", f"extractor exceeded {timeout}s time bound"
    return (code, out, err.decode(errors="replace")[-4000:])


def list_profile_posts(url, timeout=EXTRACTOR_TIMEOUT):
    """List a TikTok profile: [{\"id\", \"url\", \"title\"}] sorted newest
    first (numeric ids descending, non-numeric ids last). title is the entry's
    title or description, stripped and capped at PROFILE_TITLE_MAX characters,
    "" when absent. Reads the flat-playlist JSON only; no media downloads.
    The subprocess run is bounded by timeout (EXTRACTOR_TIMEOUT by default;
    the interactive suggest path passes a much shorter bound). Invalid input,
    non-zero exit, timeout, or unreadable JSON raises ListingError with the
    _tiktok_failure mapping."""
    if not isinstance(url, str) or not norm(url) or not is_tiktok(url):
        raise ListingError(f"profile listing failed ({_tiktok_failure('')})")
    with network.extractor_egress() as proxy:
        code, out, err = _run_listing(_profile_list_argv(proxy, url), timeout)
    if code != 0:
        raise ListingError(f"profile listing failed ({_tiktok_failure(err)})")
    try:
        data = json.loads(out.decode("utf-8", errors="replace"))
        entries = data.get("entries") if isinstance(data, dict) else None
        if not isinstance(entries, list):
            raise ValueError("entries is not a list")
    except ValueError:
        raise ListingError(f"profile listing failed ({_tiktok_failure(err)})")
    posts = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        post_id = str(entry.get("id") or "")[:64]
        post_url = str(entry.get("url") or entry.get("webpage_url") or "")
        if not post_id or not post_url.startswith(("http://", "https://")):
            continue
        title = next((value.strip() for value in
                      (entry.get("title"), entry.get("description"))
                      if isinstance(value, str) and value.strip()), "")
        posts.append({"id": post_id, "url": post_url[:MAX_URL_LENGTH],
                      "title": title[:PROFILE_TITLE_MAX].rstrip()})

    def sort_key(post):
        try:
            return (0, -int(post["id"]))
        except ValueError:
            return (1, 0)  # non-numeric ids sort last

    posts.sort(key=sort_key)
    return posts


# --------------------------------------------------------------- entry

def acquire(url, directory, budget=None):
    """Public acquisition of one URL into directory; returns the source dict.
    budget, when given (the import path), charges every fetched and adopted
    byte against the import's allowance; captures pass none."""
    if not isinstance(url, str) or not norm(url):
        raise AcquisitionError(f"invalid URL: {str(url)[:200]!r}")
    directory = os.path.abspath(directory)
    os.makedirs(directory, exist_ok=True)
    source = new_source(url)
    try:
        if is_tiktok(url):
            _acquire_tiktok(url, directory, source, budget)
        else:
            _acquire_page(url, directory, source, budget)
    except AcquisitionError as exc:
        _warn(source, str(exc))
        source["acquisition"] = "error"
    except network.NetworkError as exc:
        _network_status(source, exc)
    except Exception as exc:  # honest failure, never a fake success
        _warn(source, f"acquisition failed: {exc}")
        source["acquisition"] = "error"
    return source


# -------------------------------------------------------- import/export

def _decode_b64(value, cap):
    if not isinstance(value, str) or not value:
        raise AcquisitionError("empty base64 media")
    if value.startswith("data:"):  # tolerate data URLs defensively
        _head, _, value = value.partition(",")
    if len(value) > (cap * 4 // 3) + 8:
        raise AcquisitionError(f"embedded media exceeds {cap} byte bound")
    try:
        return base64.b64decode(value)
    except Exception as exc:
        raise AcquisitionError(f"malformed base64 media: {exc}")


def _media_bytes(value, cap, budget=None):
    """Media bytes from {b64}|{url}|{path}|plain-URL string, bounded; None if
    the source cannot be fetched (honest per-item warning), raise on invalid.
    Charges the bytes against the import budget before the caller stores any
    of them, so the file that crosses the allowance is discarded whole."""
    if isinstance(value, str):
        value = {"url": value}
    if not isinstance(value, dict) or not value:
        raise AcquisitionError("malformed media entry")
    if "b64" in value:
        data = _decode_b64(value["b64"], cap)
    elif "path" in value:
        path = value["path"]
        if not isinstance(path, str) or not os.path.isabs(path) or not os.path.isfile(path):
            raise AcquisitionError(f"staged media file missing: {str(path)[:200]!r}")
        if os.path.getsize(path) > cap:
            raise AcquisitionError(f"staged media exceeds {cap} byte bound")
        with open(path, "rb") as fh:
            data = fh.read()
    else:
        url = value.get("url")
        if isinstance(url, str) and norm(url):
            if budget is not None:
                budget.spend()
            try:
                data = network.fetch_public(url, max_bytes=cap, timeout=120)["body"]
            except network.NetworkError:
                return None
        else:
            raise AcquisitionError("media entry has no b64/url/path")
    if budget is not None:
        budget.charge_bytes(len(data))
    return data


def _import_images(item, directory, source, budget=None):
    images = item.get("images") or []
    if len(images) > 100:
        raise AcquisitionError("too many images in item")
    for index, entry in enumerate(images):
        data = _media_bytes(entry, IMPORT_MEDIA_MAX_BYTES, budget)
        if data is None:
            _warn(source, f"slide {index} could not be fetched")
            continue
        try:
            ctype = validate_image(data)
        except Exception as exc:
            _warn(source, f"slide {index} failed validation: {exc}")
            continue
        store_bytes(source, directory, f"slide{index:02d}.{ctype.split('/')[1]}",
                    data, "image", ctype)


def _import_video(item, directory, source, budget=None):
    """b64/path/url/mirror candidates, container-checked before publishing."""
    entry = item.get("video")
    if not entry:
        return
    candidates = []
    if isinstance(entry, dict):
        for key in ("b64", "path", "url"):
            if entry.get(key):
                candidates.append({key: entry[key]})
                break
        candidates += [{"url": u} for u in (entry.get("urls") or [])[:5]
                       if isinstance(u, str)]
    elif isinstance(entry, str) and norm(entry):
        candidates.append({"url": entry})
    data = None
    for cand in candidates[:6]:
        try:
            data = _media_bytes(cand, IMPORT_MEDIA_MAX_BYTES, budget)
        except ImportBudgetExhausted:
            raise
        except AcquisitionError:
            data = None
        if data and (data[4:8] == b"ftyp" or data[:4] == b"\x1aE\xdf\xa3"):
            break
        data = None
    if not data:
        _warn(source, "video bytes unavailable from export or mirrors "
                      "(or unrecognized container)")
        return
    path = store_bytes(source, directory, "video.mp4", data, "video", "video/mp4")
    try:
        validate_video_file(path)
    except (ValueError, OSError, subprocess.TimeoutExpired) as exc:
        os.remove(path)
        source["assets"].pop()
        _warn(source, f"video failed validation: {exc}")


def _import_item(item, directory, budget=None):
    source = new_source(item.get("resolvedUrl") or item.get("url"))
    source["title"] = str(item.get("title") or "")[:500]
    if not source["title"] and item.get("author"):
        source["title"] = f"@{item['author']}"[:200]
    source["desc"] = str(item.get("desc") or "")[:4000]
    _import_images(item, directory, source, budget)
    _import_video(item, directory, source, budget)
    media = _media_summary(source)
    source["metadata"].update({"media": media, "metadata": "none" if media == "none" else "export",
                               "captions": "none", "tier": "browser-export",
                               "failure": "none" if media != "none" else "unavailable"})
    video_validation_failed = any(
        warning.startswith("video failed validation") for warning in source["warnings"])
    source["acquisition"] = "partial" if video_validation_failed else (
        "complete" if media != "none" else (
            "partial" if (source["title"] or source["desc"]) else "blocked"))
    if media == "none":
        _warn(source, "browser export contained no usable media; "
                      "URL/metadata retained for retry or re-export")
    return source


def _item_dir(root, index):
    """One staging subdirectory per imported item. Every item names its
    images "slide00"..., so a shared directory would re-probe every earlier
    item's names for each file (quadratic in the item count). A fresh
    per-item directory makes the first probe of each file the last one."""
    path = os.path.join(root, f"item-{index:04d}")
    os.makedirs(path, exist_ok=True)
    return path


def import_export(items, directory, budget=None):
    """Normalize tiktok.json / staged-media items; input order preserved 1:1.

    Each staged item lands in its own `directory` subdirectory."""
    if not isinstance(items, list):
        raise AcquisitionError("import items must be a list")
    budget = ImportBudget() if budget is None else budget
    directory = os.path.abspath(directory)
    os.makedirs(directory, exist_ok=True)
    out = []
    for index, item in enumerate(items):
        if not isinstance(item, dict) or not isinstance(item.get("url"), str) or not item["url"]:
            raise AcquisitionError("every import item needs a url")
        server_ingest = (item.get("passthrough")
                         or ("images" not in item and "video" not in item
                             and "error" not in item))
        try:
            if server_ingest and not item.get("interpreted") and not item.get("cache"):
                # The worker's job loop fetches it, as for a capture: an import
                # never runs one fetch per link before its single commit.
                # Interpreted or page-cached legacy entries still fetch here.
                source = new_source(item["url"])
                source["acquisition"] = "pending"
                source["title"] = str(item.get("title") or "")[:500]
                source["desc"] = str(item.get("desc") or "")[:4000]
            elif server_ingest:
                budget.spend()  # server-tier ingest fetches the page inline
                source = acquire(item["url"], _item_dir(directory, index),
                                 budget)  # server tier ingests directly
                source["title"] = source["title"] or str(item.get("title") or "")[:500]
                source["desc"] = source["desc"] or str(item.get("desc") or "")[:4000]
            elif item.get("error"):
                source = new_source(item["url"])
                source["acquisition"] = "blocked"
                source["metadata"].update({"media": "none", "captions": "none",
                                           "tier": "browser-export", "failure": "unavailable"})
                _warn(source, f"browser export error: {str(item['error'])[:300]}")
            else:
                source = _import_item(item, _item_dir(directory, index), budget)
        except AcquisitionError as exc:  # one bad item fails honestly, not the batch
            source = new_source(item["url"])
            source["acquisition"] = "error"
            _warn(source, f"import item rejected: {exc}")
        out.append(source)
    return out
