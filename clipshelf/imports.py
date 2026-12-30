"""Import engine: staged uploads and legacy/tiktok items.

run_staged_import processes the upload-staged ImportRecords the worker
coordinator claims; import_items backs the import_library command and
legacy_payload translates a legacy library.json.
"""
import codecs
import hashlib
import json
import logging
import os
import re
import shutil
import uuid
from pathlib import Path, PureWindowsPath

from django.conf import settings
from django.core.exceptions import ValidationError
from django.utils import timezone

from clipshelf import (
    acquisition,
    asset_files,
    interpretation,
    lib,
    models,
    publication,
    services,
)

log = logging.getLogger(__name__)

MAX_REFUSED_URL_LENGTH = 200


def _data(*parts):
    return Path(settings.DATA_DIR).joinpath(*parts)


def run_staged_import(record):
    """Process one upload-staged import record created by the HTTP surface."""
    manifest = record.manifest or {}
    staging_rel = manifest.get("staging") or ""
    path = _data(staging_rel)
    root = Path(settings.DATA_DIR).resolve()
    if not path.resolve().is_relative_to(root) or not path.is_file():
        raise ValidationError("import record staging path is missing or outside DATA_DIR")
    # read_bytes: the same decoder admission used on the binary spool, so a
    # BOM/UTF-16 upload accepted with a 201 cannot die here on decoding.
    # json.load on a binary handle sniffs the encoding exactly like
    # json.loads(bytes). The element budget is re-checked before parsing so
    # no path builds an unbudgeted payload, whatever wrote the staging file.
    with open(path, "rb") as fh:
        check_element_budget(fh)
        fh.seek(0)
        payload = json.load(fh)
    fmt, args = parse_upload(payload)
    if fmt == "legacy":
        # Legacy library.json upload: media referenced as cache/<sha1>.<ext> is
        # resolved from <DATA_DIR>/import-cache — the operator copies the old
        # installation's cache/ directory there, and only the app admin's
        # import resolves from it. The directory is one shared pool for the
        # whole server, so a member's import would otherwise copy any file it
        # can name into the member's own collection (CLIP-342). The gate moves
        # nothing else: every reference still passes the path validation, and
        # the digest keeps the directory state's own cache_dir value (None
        # when the directory is absent), so a member's upload still replays a
        # CLI import of the same state — one made with --cache '' when the
        # directory is absent — with the destination guard intact, without
        # reading any cache byte. Unresolved cache references of accepted
        # entries are recorded in the manifest's missing list; media from
        # public URLs and embedded data still imports.
        shared = _data("import-cache")
        return import_items(
            user=record.user,
            collection_id=manifest.get("collection_id"),
            client_request_id=manifest.get("client_request_id"),
            record=record,
            cache_dir=str(shared) if shared.is_dir() else None,
            resolve_cache=record.user.is_app_admin,
            origin="legacy-import",
            **args,
        )
    return import_items(
        user=record.user,
        collection_id=manifest.get("collection_id"),
        client_request_id=manifest.get("client_request_id"),
        record=record,
        origin="browser-import",
        **args,
    )


# ------------------------------------------------------------- import engine

def _canonical(obj):
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path):
    with open(path, "rb") as fh:
        return hashlib.file_digest(fh, "sha256").hexdigest()


def _validated_legacy_rel(rel):
    """Reject references that leave the cache directory, wherever they come
    from: validation runs before the resolve gate (CLIP-342), so a member's
    import fails on the same references a resolving import fails on."""
    relative = PureWindowsPath(rel)
    if relative.drive or relative.root or ".." in relative.parts:
        raise ValidationError("legacy media must be relative to the cache directory")
    return rel


def _legacy_media_path(rel, cache_dir):
    """Existing file for a legacy reference, or None.

    library.json stores repo-relative paths ("cache/<sha1>.<ext>") while
    --cache points at the cache directory itself, so both spellings resolve.
    """
    rel = _validated_legacy_rel(rel)
    if not cache_dir:
        return None
    base = Path(cache_dir).resolve()
    for candidate in (base / rel, base / Path(rel).name):
        candidate = candidate.resolve()
        if not candidate.is_relative_to(base):
            raise ValidationError("legacy media is outside the cache directory")
        if candidate.is_file():
            return candidate
    return None


def _media_refs(item):
    """Yield (field, value) for every media reference in one import item.

    The one enumeration for staging, the dry run and the input digest, so
    all three agree on which fields hold media. images counts only as a
    list (per entry), video and cache as single values. The order is the
    digest's historical enumeration, keeping ImportRecord.input_digest
    stable.
    """
    images = item.get("images")
    for value in images if isinstance(images, list) else []:
        yield "images", value
    yield "video", item.get("video")
    yield "cache", item.get("cache")


def _resolve_media(value, cache_dir, staging, files_record, copy=True,
                   resolve_cache=True):
    """Normalize one media reference to a Sources-accepted spec.

    Accepts {"path"|"b64"|"url"} dicts (browser shape), http(s) strings, and
    legacy cache-relative paths ("cache/<sha1>.<ext>") resolved against
    cache_dir and copied into staging under DATA_DIR. Returns None when a
    referenced file is missing (recorded honestly in files_record). With
    copy=False (dry run) the cache file is only hashed in place.
    resolve_cache=False records the cache-relative references of accepted
    entries as missing without touching the file: the shared import-cache
    resolves for the app admin only (CLIP-342). The path validation runs
    before the gate, so both paths reject the same references.
    """
    if value is None or value == "" or value == []:
        return None
    if isinstance(value, dict):
        if "path" not in value:
            return value
        value = value["path"]
        if not isinstance(value, str):
            raise ValidationError("media path must be a relative filename")
    if isinstance(value, list):  # legacy: images lists handled per entry
        return None
    text = str(value).strip()
    if text.startswith(("http://", "https://")):
        return {"url": text}
    rel = text.replace("\\", "/")
    rel = _validated_legacy_rel(rel)
    if not resolve_cache:
        files_record["missing"].append(rel)
        return None
    src = _legacy_media_path(rel, cache_dir)
    if src is None:
        files_record["missing"].append(rel)
        return None
    digest = _sha256_file(src)
    files_record["files"][rel] = {"sha256": digest, "size": src.stat().st_size}
    if not copy:
        return {"path": str(src)}
    dest = staging / f"{digest}{src.suffix}"
    if not dest.exists():
        shutil.copyfile(src, dest)  # copy2 would copy the cache file's mode
    return {"path": str(dest)}


def _stage_items(items, cache_dir, staging, resolve_cache=True):
    """Resolve legacy cache references into staged absolute-path specs."""
    files_record = {"files": {}, "missing": []}
    staged = []
    for item in items:
        item = dict(item)
        resolved = {}
        for field, value in _media_refs(item):
            spec = _resolve_media(value, cache_dir, staging, files_record,
                                  resolve_cache=resolve_cache)
            if spec:
                resolved.setdefault(field, []).append(spec)
        for field, specs in resolved.items():
            item[field] = specs if field == "images" else specs[0]
        # v0.10.0 dropped unresolved references entirely; a raw leftover like
        # "cache/gone.html" would send the job loop down the inline-fetch path.
        for field in ("video", "cache"):
            if field not in resolved:
                item.pop(field, None)
        if isinstance(item.get("images"), list) and "images" not in resolved:
            item.pop("images")
        staged.append(item)
    return staged, files_record


def _append_page_asset(source, item):
    """Sources validates images/video only; retain the cached page HTML as a
    page-kind asset with a dense position (Sources expects 0..n)."""
    spec = item.get("cache")
    if isinstance(spec, dict) and spec.get("path") and Path(spec["path"]).is_file():
        assets = source.setdefault("assets", [])
        assets.append({"path": spec["path"], "kind": "page",
                       "content_type": "text/html", "position": len(assets)})


def _legacy_findings(item, url):
    """Reconstruct interpretation-shaped findings from legacy merged entry
    fields. The interpretation contract stores categories/installs as string
    lists (unlike the skill findings schema, where
    they are objects keyed by repo); the legacy per-repo mapping collapses to
    this entry's own values.
    """
    cat = item.get("cat")
    warnings = ["migrated from legacy library; findings merged into entry fields"]
    if cat and not interpretation.is_category_label(cat):
        warnings.append(
            f"category {str(cat)[:50]!r} is not a short visible label; dropped")
    return {"source": url, "summary": item.get("desc") or "", "repos": [],
            "prompts": [], "links": [],
            "categories": [cat] if interpretation.is_category_label(cat) else [],
            "installs": [item["install"]] if item.get("install") else [],
            "warnings": warnings}


LEGACY_FIELDS = ("title", "desc", "sources", "tags", "found", "interpreted",
                 "pending", "cat", "install", "archived", "stars")


def legacy_payload(data):
    """Translate a legacy library.json object into import_items arguments."""
    if not isinstance(data, dict):
        raise ValidationError("library.json must be a JSON object")
    links = data.get("links", {})
    if not isinstance(links, dict):
        raise ValidationError("library.json links must be a JSON object")
    items = []
    for url, entry in links.items():
        if not isinstance(entry, dict):
            raise ValidationError("legacy link entries must be JSON objects")
        item = {"url": url}
        item.update({k: entry[k] for k in LEGACY_FIELDS if entry.get(k) not in (None, "", [])})
        for k in ("images", "video", "cache"):
            if entry.get(k):
                item[k] = entry[k]
        items.append(item)
    prompts_raw = data.get("prompts", {})
    seen = data.get("seen", {})
    removed = data.get("removed", {})
    if not isinstance(prompts_raw, dict):
        raise ValidationError("library.json prompts must be a JSON object")
    if not isinstance(seen, dict) or not isinstance(removed, dict):
        raise ValidationError("legacy seen and removed must be JSON objects")
    prompts = [p for p in prompts_raw.values() if isinstance(p, dict)]
    return {"items": items, "prompts": prompts, "seen": seen, "removed": removed}


def _url_item(item):
    """The engine's one per-item rule: a dict carrying an http(s) url.

    Returns the url of an accepted item, None for a URL the server refuses:
    the caller skips that item and the manifest names it, because one bad
    URL must not fail a whole export whose sender already marked its source
    messages seen. A broken shape still raises: no export means to send it.
    """
    if not isinstance(item, dict) or not item.get("url"):
        raise ValidationError("every import item needs a dict with a url")
    url = str(item["url"])
    try:
        services._require_url(url)
    except ValidationError as exc:
        log.warning("import: skipped refused url %r (%s)",
                    url[:200], "; ".join(exc.messages))
        return None
    return url


# json.load() is not a streaming parser: it builds every element before the
# shape check runs. A worst-case body of empty arrays costs a measured ~26
# MiB of peak RSS per MiB of body, so the default 32 MiB ceiling built ~11
# million list objects, about 830 MiB (scripts/bench_import_parse.py).
# Counting the structural characters outside string literals bounds that
# build before it starts: every element but a bare scalar document carries
# one counted character, and the cap admits at most 125000 empty arrays, a
# measured ~9 MiB of objects. The scanner decodes bytes through the same
# encoding sniffing json.load uses, so UTF-16 and UTF-32 uploads count the
# characters the parser builds. String contents do not count as elements, so a body
# of a few giant string literals rides the upload ceiling alone; one
# astral character widens a CPython string to four bytes per character,
# a measured ~9 MiB of peak RSS per MiB of body, about 286 MiB at the
# 32 MiB ceiling (scripts/bench_import_parse.py --strings).
# docs/operations.md states the combined worst case. 5000 legal items
# carry ~20k structural bytes, so the cap keeps ~10x headroom for real
# exports.
MAX_IMPORT_ELEMENTS = 250_000
_STRUCTURAL = "[{,:"
_STRING_TAIL = re.compile(r'(?:[^"\\]|\\.)*"')


def count_elements(fh, chunk_size=1 << 16):
    """Count structural characters ([ { , :) outside string literals.

    Every JSON element but a bare scalar document is preceded by one of
    them, so the count bounds what json.load would build. The bytes decode
    through the same encoding sniffing json.load uses (UTF-8, UTF-16,
    UTF-32), so the count covers the characters the parser builds, and the
    stream walks in chunks, so peak memory is one chunk, never the file.
    """
    head = fh.read(4)
    decoder = codecs.getincrementaldecoder(
        json.detect_encoding(head))("surrogatepass")
    total = 0
    in_string = False
    escaped = False
    raw = head
    while True:
        try:
            chunk = decoder.decode(raw, final=not raw)
        except UnicodeDecodeError:
            # json.load fails on these same bytes and answers 400; a
            # partial count admits the body to that identical failure
            # instead of turning garbage into a 500 here.
            return total
        pos = 0
        end = len(chunk)
        while pos < end:
            if in_string:
                if escaped:
                    escaped = False
                    pos += 1
                close = _STRING_TAIL.match(chunk, pos)
                if close is None:
                    # The literal continues in a later chunk. Count the
                    # trailing backslash run after any carried escape byte:
                    # an odd run escapes across the boundary, an even run
                    # does not.
                    rest = chunk[pos:]
                    escaped = (len(rest) - len(rest.rstrip("\\"))) % 2 == 1
                    pos = end
                else:
                    pos = close.end()
                    in_string = False
                continue
            quote = chunk.find('"', pos)
            if quote == -1:
                rest = chunk[pos:]
                total += sum(rest.count(c) for c in _STRUCTURAL)
                pos = end
            else:
                rest = chunk[pos:quote]
                total += sum(rest.count(c) for c in _STRUCTURAL)
                in_string = True
                pos = quote + 1
        if not raw:
            return total
        raw = fh.read(chunk_size)


def check_element_budget(fh):
    """Refuse a body whose element count would blow the parse memory budget.

    Reads fh to EOF; the caller seeks back before parsing.
    """
    total = count_elements(fh)
    if total > MAX_IMPORT_ELEMENTS:
        raise ValidationError(
            f"export has too many elements ({total} > {MAX_IMPORT_ELEMENTS})")


_UPLOAD_SHAPE = (
    "file must be a tiktok.json list of objects or a legacy library.json "
    "object with a 'links' object")


def parse_upload(data):
    """Validate one uploaded payload with the engine's own rules; return
    (format, import_items kwargs). Admission and the worker both call this,
    so a bad shape is a 400 the uploader sees instead of a later worker
    failure, and the shape rules keep one owner instead of a partial copy.
    """
    if isinstance(data, dict):
        if not isinstance(data.get("links"), dict):
            raise ValidationError(_UPLOAD_SHAPE)
        fmt, args = "legacy", legacy_payload(data)
        count = len(args["items"]) + len(data.get("prompts") or {})
    elif isinstance(data, list):
        fmt, args = "tiktok", {"items": data}
        count = len(data)
    else:
        raise ValidationError(_UPLOAD_SHAPE)
    for item in args["items"]:
        _url_item(item)
    if count > services.MAX_IMPORT_ITEMS:
        raise ValidationError(
            f"too many items ({count} > {services.MAX_IMPORT_ITEMS})")
    if fmt == "legacy":
        _check_history_cap(args["seen"], args["removed"])
    _check_media_cap(args["items"], legacy=fmt == "legacy")
    return fmt, args


_SPLIT_EXPORT = "Split the export into files below the limits."
_SPLIT_LEGACY_EXPORT = (
    _SPLIT_EXPORT + " Import all removed history first. "
    "Wait for each history import to succeed before you import any links."
)


def _check_history_cap(seen, removed):
    """Refuse legacy history maps past MAX_IMPORT_HISTORY: each URL writes
    up to three History rows inside the import's one write transaction."""
    count = len(seen) + len(removed)
    if count > services.MAX_IMPORT_HISTORY:
        raise ValidationError(
            f"too many seen and removed URLs ({count} > "
            f"{services.MAX_IMPORT_HISTORY}). {_SPLIT_LEGACY_EXPORT}")


def _check_media_cap(items, *, legacy=True):
    """Refuse imports past MAX_IMPORT_MEDIA_ITEMS items with media or
    MAX_IMPORT_MEDIA_FILES media files: each such item writes its Job,
    source and Asset rows inside the import's one write transaction."""
    media_items = media_files = 0
    for item in items:
        files = sum(1 for _field, value in _media_refs(item) if value)
        if files or item.get("interpreted"):
            media_items += 1
            media_files += files
    split_advice = _SPLIT_LEGACY_EXPORT if legacy else _SPLIT_EXPORT
    if media_items > services.MAX_IMPORT_MEDIA_ITEMS:
        raise ValidationError(
            f"too many items with media ({media_items} > "
            f"{services.MAX_IMPORT_MEDIA_ITEMS}). {split_advice}")
    if media_files > services.MAX_IMPORT_MEDIA_FILES:
        raise ValidationError(
            f"too many media files ({media_files} > "
            f"{services.MAX_IMPORT_MEDIA_FILES}). {split_advice}")


def _check_acquired_media(plans):
    """The media caps again, on the assets that acquisition actually
    produced: an inline page fetch (interpreted or cached legacy items) and
    the cached page itself add assets that the payload references do not
    show. Runs before publishing and before the commit transaction."""
    counts = [min(len(p["source"].get("assets") or []), asset_files.MAX_ASSETS)
              for p in plans]
    media_items = sum(1 for n in counts if n)
    media_files = sum(counts)
    if media_items > services.MAX_IMPORT_MEDIA_ITEMS:
        raise ValidationError(
            f"too many items with media after fetching ({media_items} > "
            f"{services.MAX_IMPORT_MEDIA_ITEMS})")
    if media_files > services.MAX_IMPORT_MEDIA_FILES:
        raise ValidationError(
            f"too many media files after fetching ({media_files} > "
            f"{services.MAX_IMPORT_MEDIA_FILES})")


def _cli_record_destination(user, digest):
    """Stored destination of a CLI-created import record, or None.

    import_library commits with record=None, so the engine manifest carries
    no collection_id. The commit mints a deterministic request id for it
    (_commit_import) and the Capture row it wrote records the destination
    the rows went to. Resolve through that id only; Capture.request_hash is
    not a key, because browser and CLI imports of one content share it. A
    browser ImportRequest binding on the deterministic id means a client
    claimed the id first, so the Capture would not be the CLI record's own;
    None fails the destination guard closed.
    """
    crid = str(uuid.uuid5(uuid.NAMESPACE_URL,
                          f"clipshelf-import:{user.id}:{digest}"))
    if models.ImportRequest.objects.filter(user=user, request_id=crid).exists():
        return None
    capture = models.Capture.objects.filter(
        user=user, client_request_id=crid).first()
    if capture is None or capture.requested_collection_id is None:
        return None
    return str(capture.requested_collection_id)


def import_items(*, user, collection_id, items, prompts=None, client_request_id=None,
                 record=None, cache_dir=None, origin="legacy-import",
                 seen=None, removed=None, dry_run=False, resolve_cache=True):
    """Validate and import legacy/tiktok items into one collection.

    All-or-nothing: validation (including media staging and public fetch of
    missing bytes) completes before any database write; the DB commit is one
    transaction, so a crash or failure leaves no partial contributions and an
    exact repeat is a no-op keyed by (user, input digest). A repeat naming a
    destination the stored record did not serve raises ValidationError
    (code="conflict") instead of answering success for the wrong collection.
    Raises
    ValidationError for rejected payloads; returns a result dict.
    Links without media are not fetched here: their jobs start pending and
    the job loop fetches them, as for a capture.
    The import skips items with refused URLs and excludes them from its digest.
    resolve_cache=False records the cache references of accepted entries as
    missing without reading the cache directory (CLIP-342); the
    import_library CLI keeps the operator's own resolution.
    The manifest reports refusals for the current upload, even on replay.
    """
    if not isinstance(items, list):
        raise ValidationError("import payload must be a list of items")
    prompts = list(prompts or [])
    if len(items) + len(prompts) > services.MAX_IMPORT_ITEMS:
        raise ValidationError(
            f"too many items ({len(items) + len(prompts)} > "
            f"{services.MAX_IMPORT_ITEMS})")
    collection, notice = services.destination_for(user, collection_id)

    seen = {} if seen is None else seen
    removed = {} if removed is None else removed
    if not isinstance(seen, dict) or not isinstance(removed, dict):
        raise ValidationError("legacy seen and removed must be JSON objects")
    _check_history_cap(seen, removed)
    for urls in (seen, removed):
        if any(not isinstance(url, str) or not url.strip()
               or len(url) > lib.MAX_URL_LENGTH for url in urls):
            raise ValidationError(
                "legacy history URLs must be non-empty strings up to "
                f"{lib.MAX_URL_LENGTH} characters")
    removed_urls = list(removed)
    removed_keys = {lib.norm(url) or url for url in removed_urls}
    items, refused = _dedupe(items, removed_keys)
    if origin == "legacy-import":
        _check_media_cap(items)
    else:
        _check_media_cap(items, legacy=False)

    digest = _input_digest(items, prompts, seen, removed, cache_dir,
                           resolve_cache=resolve_cache)
    existing = (None if dry_run else
                models.ImportRecord.objects.filter(user=user, input_digest=digest).first())
    if existing is not None:
        # Destination guard for a digest replay (admission checks the raw
        # upload bytes; this digest is the canonical one): the replay may
        # only repeat the stored record's own destination, otherwise the
        # requested collection would silently receive nothing. Records with
        # no stored destination fail closed.
        prior_manifest = existing.manifest or {}
        stored = prior_manifest.get("collection_id")
        if not isinstance(stored, str) or not stored:
            stored = _cli_record_destination(user, digest)
        if stored != str(collection.id):
            raise ValidationError(
                "file was already imported to a different collection",
                code="conflict")
        # A staged replay reports refusals without copying the prior file's data.
        manifest = dict(prior_manifest) if record is None else {}
        manifest["counts"] = {**manifest.get("counts", {}), "refused": len(refused)}
        manifest["refused"] = refused
        return {"created": False, "digest": digest, "manifest": manifest,
                "notice": notice, "collection_id": str(collection.id)}

    staging = _data("staging", f"import-{uuid.uuid4().hex}")
    if dry_run:
        files_record = {"files": {}, "missing": []}
        for item in items:  # read-only: hash referenced cache files in place
            for _field, value in _media_refs(item):
                _resolve_media(value, cache_dir, None, files_record, copy=False,
                               resolve_cache=resolve_cache)
        manifest = _manifest(items, prompts, seen, removed_keys, files_record,
                             origin, refused)
        return {"created": False, "dry_run": True, "digest": digest, "manifest": manifest,
                "notice": notice, "collection_id": str(collection.id)}

    staging.mkdir(parents=True, exist_ok=True)
    if record is not None:
        # Own the media directory before any work: a crash anywhere below
        # still leaves the path recorded for retention-based cleanup. CLI
        # imports (record=None) own their directory only for the run. A
        # recovered import keeps its previous directory named under
        # retained_media_staging instead of orphaning it; cleanup stays
        # operator-approved.
        manifest = record.manifest or {}
        prior = manifest.get("media_staging")
        new_rel = f"staging/{staging.name}"
        updates = {"media_staging": new_rel}
        if isinstance(prior, str) and prior and prior != new_rel:
            updates["retained_media_staging"] = sorted(
                {*(manifest.get("retained_media_staging") or []), prior})
        record.update_manifest(updates)
    try:
        staged, files_record = _stage_items(items, cache_dir, staging,
                                            resolve_cache=resolve_cache)
        budget = acquisition.ImportBudget()  # total per-import fetch/time/byte bound
        sources = acquisition.import_export(staged, str(staging), budget=budget)
        if len(sources) != len(staged):
            raise ValidationError("import validation returned mismatched results")
        plans = _plans(staged, sources)
        _check_acquired_media(plans)
        prompt_plans = _prompt_plans(prompts)
        result = _commit_import(user, collection, plans, prompt_plans, digest, origin,
                                client_request_id, record, notice, staging, files_record,
                                seen_map=seen, removed_keys=removed_keys,
                                removed_urls=removed_urls, refused=refused)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return result


def _dedupe(items, removed_keys):
    """Exact-duplicate and removal suppression across both recognized key
    forms: a cased URL must match a legacy all-lowercase seen/removed key.

    Return the accepted items and each refused URL, cut to
    MAX_REFUSED_URL_LENGTH characters.
    """
    seen_keys = set()
    refused = []
    out = []
    for item in items:
        url = _url_item(item)
        if url is None:
            refused.append(str(item["url"])[:MAX_REFUSED_URL_LENGTH])
            continue
        key = publication.link_key(url)
        keys = publication.link_keys(key)
        if keys & removed_keys or keys & seen_keys:
            continue
        seen_keys |= keys
        item = dict(item)
        item["url"] = key
        out.append(item)
    return out, refused


def _input_digest(items, prompts, seen, removed, cache_dir, resolve_cache=True):
    """Digest import data and referenced cache bytes for stable deduplication.

    resolve_cache=False hashes no cache bytes and never opens the directory
    (CLIP-342): the caller picks the cache_dir tail, and run_staged_import
    passes the directory state's own value, so a member's upload stays in
    the digest domain of a CLI import of the same state.
    """
    h = hashlib.sha256()
    h.update(b"clipshelf-import-v2\n")
    for value in (items, prompts, seen, removed):
        h.update(_canonical(value).encode())
        h.update(b"\n")
    for item in items:
        # The digest keeps its own per-value rules on purpose: keys stay the
        # raw reference text and the lookup is unstripped, so a repeat of an
        # import made by an older version (which hashed padded paths as
        # sha256=None) still produces the same digest and dedupes.
        for _field, value in _media_refs(item):
            path = value.get("path") if isinstance(value, dict) else value
            if (not isinstance(path, str) or not path
                    or path.startswith(("http://", "https://"))):
                continue
            source = (_legacy_media_path(path.replace("\\", "/"), cache_dir)
                      if resolve_cache else None)
            h.update(_canonical({
                "path": path,
                "sha256": _sha256_file(source) if source else None,
            }).encode())
            h.update(b"\n")
    h.update((str(cache_dir) if cache_dir else "-").encode())
    return h.hexdigest()


# The stored manifest is bounded (CLIP-380): no code reads the copied link,
# prompt or history entries back — replay keys off the input digest and the
# receipt reads only counts and the first refusals — and nothing deletes
# ImportRecord rows, so verbatim copies let one member grow db.sqlite3 by
# tens of MB per upload. Every value gets a fixed limit and the whole
# manifest a byte cap, measured as the JSON text the database column stores
# (json.dumps defaults: escapes and spaced separators, never the compact
# canonical form); entries drop lowest-value first until the cap holds and
# the manifest records the truncation. counts stays truthful about the
# import, so the CLI summary and the receipt are unchanged.
MANIFEST_MAX_BYTES = 512 * 1024
MANIFEST_FOUND_MAX = 200
MANIFEST_SEEN_VALUE_MAX = 200
# A media key stores as the normalized relative path; longer paths drop
# out of the stored copy whole (never merged) and the omission flags
# truncated.
MANIFEST_PATH_MAX = 500
# views.MAX_IMPORT_RECEIPT_URLS reads the first refusals; dropping keeps
# at least that many.
MANIFEST_REFUSED_KEEP = 20


def _bound_text(value, limit):
    """One bounded stored text: strings cut to the limit, other scalars
    kept verbatim while their JSON stays within the limit, containers
    serialized and cut."""
    if isinstance(value, str):
        return value[:limit]
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        text = _canonical(value)
        return value if len(text) <= limit else text[:limit]
    return _canonical(value)[:limit]


def _bound_sources(value):
    """Bounded stored source list: the served url+title shape, capped at
    SOURCES_MAX entries."""
    out = []
    for s in value if isinstance(value, list) else []:
        if len(out) >= services.SOURCES_MAX:
            break
        if isinstance(s, dict):
            out.append({"url": _bound_text(s.get("url"), lib.MAX_URL_LENGTH),
                        "title": _bound_text(s.get("title"),
                                             services.TITLE_MAX)})
        elif isinstance(s, str):
            out.append(s[:lib.MAX_URL_LENGTH])
    return out


def _bound_media(files_record):
    """The stored media bookkeeping: each key stores as the normalized
    relative path — redundant spellings of one file collapse instead of
    storing twice — and any path past MANIFEST_PATH_MAX is omitted whole,
    never merged, because shortening a key could fuse two files ahead of
    counts. Dedupe runs against sets, never the growing list (16,000
    distinct paths made the list scan quadratic). Returns the bounded
    copies plus whether anything was omitted or collapsed (the caller
    records truncated)."""
    files, missing, bounded = {}, [], False
    seen_files, seen_missing = set(), set()
    for rel, rec in files_record["files"].items():
        key = os.path.normpath(str(rel))
        if len(key) > MANIFEST_PATH_MAX:
            bounded = True
            continue
        if key in seen_files:
            bounded = True
            continue
        seen_files.add(key)
        files[key] = rec
    for rel in files_record["missing"]:
        key = os.path.normpath(str(rel))
        if len(key) > MANIFEST_PATH_MAX:
            bounded = True
            continue
        if key in seen_missing:
            bounded = True
            continue
        seen_missing.add(key)
        missing.append(key)
    return files, missing, bounded


def _bound_seen(seen):
    """Bounded stored history map: keys stay verbatim — a redirect alias is
    a recorded-seen URL of its own, and shortening a key could merge two
    entries ahead of counts.seen (import_items already bounds every key).
    Each informational value is cut to a short string."""
    return {url: _bound_text(value, MANIFEST_SEEN_VALUE_MAX)
            for url, value in seen.items()}


def _byte_len(value):
    """Storage size of one value: the length of the JSON text the database
    column stores — json.dumps defaults (escapes, spaced separators), never
    the compact canonical form."""
    return len(json.dumps(value))


def _pop_cost(entry, key=None):
    """The stored bytes one end-pop frees while entries remain: measured
    through the same serializer that stores the manifest, so separator
    spacing and escaping are facts, never modeled constants. A pop that
    empties its collection frees a delimiter less; the probe over-counts
    that one pop by two bytes, which stops a drop one entry early — the
    conservative direction, and the caller's re-measure covers it."""
    if key is None:
        return _byte_len(["", entry]) - _byte_len([""])
    return _byte_len({"": 0, key: entry}) - _byte_len({"": 0})


def _drop_entries(body, floor, over):
    """Pop entries from the end of one collection until `over` measured
    stored bytes are gone or only `floor` entries remain; True when
    anything dropped."""
    dropped = 0
    if isinstance(body, dict):
        for key in reversed(list(body)):
            if len(body) <= floor or dropped >= over:
                break
            dropped += _pop_cost(body.pop(key), key=key)
    elif isinstance(body, list):
        while len(body) > floor and dropped < over:
            dropped += _pop_cost(body.pop())
    return dropped > 0


def _fit_manifest(manifest):
    """Drop lowest-priority entries until the stored manifest fits
    MANIFEST_MAX_BYTES with room for the truncation flag this run adds:
    history first, then media paths, then refusals (the receipt keeps the
    first MANIFEST_REFUSED_KEEP), then prompts, then links. The skeleton
    outside the droppable collections is fixed and tiny (origin is a
    server constant), so the cap is always reachable; a run that drops
    anything — or one that finds the skeleton alone over the cap —
    records truncated, and the flag's own stored cost is measured and
    reserved before the fit, so the returned manifest never sits over the
    cap because of it. A manifest at or under the cap returns untouched."""
    # The cap is the drop boundary: a manifest that fits under it is
    # returned untouched — no drops, and no flag, because the flag records
    # dropped entries. The flag's reserved cost is only owed once the fit
    # actually runs, so a manifest a few bytes below the cap keeps its
    # last entries instead of losing them to the reserve.
    if _byte_len(manifest) <= MANIFEST_MAX_BYTES:
        return manifest
    flag_cost = _pop_cost(True, key="truncated")
    limit = (MANIFEST_MAX_BYTES if "truncated" in manifest
             else MANIFEST_MAX_BYTES - flag_cost)
    steps = (("seen", 0), ("removed", 0), ("missing_media", 0),
             ("media_files", 0), ("refused", MANIFEST_REFUSED_KEEP),
             ("prompts", 0), ("links", 0))
    for _round in range(len(steps) + 1):
        if _byte_len(manifest) <= limit:
            break
        dropped = False
        for name, floor in steps:
            body = manifest.get(name)
            if isinstance(body, (dict, list)) and len(body) > floor:
                # Measure this collection against the excess its
                # predecessors left, not the round's opening excess: a
                # stale measure over-drops every lower-priority collection.
                over = _byte_len(manifest) - limit
                if over <= 0:
                    break
                dropped = _drop_entries(body, floor, over) or dropped
                if _byte_len(manifest) <= limit:
                    break
        if not dropped:
            break
    manifest["truncated"] = True
    return manifest


def _manifest(items, prompts, seen, removed_keys, files_record, origin,
              refused=()):
    media_files, missing_media, media_bounded = _bound_media(files_record)
    links = {}
    for item in items:
        # Keys stay verbatim: shortening a key could merge two links (a
        # folded İ lengthens a GitHub path) ahead of counts.links;
        # import_items already bounds every accepted URL.
        url = str(item["url"])
        fields = {k: v for k, v in item.items()
                  if k not in ("images", "video", "cache", "b64")}
        links[url] = {
            "fields_sha256": _sha256_bytes(_canonical(fields).encode()),
            "title": _bound_text(item.get("title", ""), services.TITLE_MAX),
            "found": _bound_text(item.get("found", ""), MANIFEST_FOUND_MAX),
            "interpreted": _bound_text(item.get("interpreted", ""),
                                       services.DESC_MAX),
            "pending": bool(item.get("pending")),
            "sources": _bound_sources(item.get("sources", [])),
            "tags": services._string_items(item.get("tags", []),
                                           services.TAGS_MAX, services.TAG_MAX),
            "cat": _bound_text(item.get("cat", ""), services.TAG_MAX),
            "install": _bound_text(item.get("install", ""),
                                   services.INSTALL_MAX),
        }
    prompt_manifest = {}
    for p in prompts:
        key = publication.prompt_key(p.get("text", ""))
        prompt_manifest[key] = {
            "fields_sha256": _sha256_bytes(_canonical(p).encode()),
            "title": _bound_text(p.get("title", ""), services.TITLE_MAX),
            "cat": _bound_text(p.get("cat", ""), services.TAG_MAX),
            "found": _bound_text(p.get("found", ""), MANIFEST_FOUND_MAX),
            "interpreted": _bound_text(p.get("interpreted", ""),
                                       services.DESC_MAX),
        }
    manifest = {
        "generated_at": timezone.now().isoformat(),
        "origin": origin,
        "counts": {
            "links": len(links), "prompts": len(prompt_manifest),
            "seen": len(seen), "removed": len(removed_keys),
            "media_files": len(files_record["files"]),
            "missing_media": len(files_record["missing"]),
            "refused": len(refused),
        },
        "media_files": media_files,
        "missing_media": missing_media,
        "refused": [str(r)[:MAX_REFUSED_URL_LENGTH] for r in refused or []],
        "seen": _bound_seen(seen),
        "removed": sorted(removed_keys),
        "legacy_settings": {"interpret_cmd_recorded_only": True},
        "links": links,
        "prompts": prompt_manifest,
    }
    if media_bounded:
        # An omission or a collapsed spelling is its own truncation; the
        # flag is set before the fit, which then keeps its cost reserved.
        manifest["truncated"] = True
    return _fit_manifest(manifest)


def _plans(items, sources):
    """Pair each staged item with its validated source and the target job state."""
    plans = []
    for item, source in zip(items, sources):
        _append_page_asset(source, item)
        url = str(item["url"])
        status = source.get("acquisition") or "error"
        interpreted = bool(item.get("interpreted"))
        if interpreted:
            state, interp = "done", "complete"
            findings = _legacy_findings(item, url)
        elif status in ("blocked", "error") and not source.get("assets"):
            state, interp = "blocked", "pending"
            findings = None
        else:
            state, interp = "queued", "pending"  # job loop: fetch if pending, then interpret
            findings = None
        warnings = list(source.get("warnings") or [])
        plans.append({"item": item, "source": source, "url": url, "status": status,
                      "state": state, "interpretation": interp, "findings": findings,
                      "warnings": warnings})
    return plans


def _prompt_plans(prompts):
    plans = []
    for p in prompts:
        text = lib._str(p.get("text"))[:services.PROMPT_MAX]
        if not text:
            continue
        plans.append({"key": publication.prompt_key(text), "data": {
            "title": lib._str(p.get("title"))[:services.TITLE_MAX], "text": text,
            "sources": services._sources(p.get("sources")),
            "cat": services._bound_category(p.get("cat", "")),
            "interpreted": bool(p.get("interpreted")),
        }})
    return plans


def _publish_plans(plans, staging):
    """Publish every job's files: complete bytes at final paths before any
    reference. Hash and measure them here too, outside the commit
    transaction: 5000 items x 16 images held the SQLite write lock 68 s
    with the hashing inside it (scripts/bench_import_assets.py)."""
    for plan in plans:
        plan["published"] = asset_files.publish(plan["source"], staging, move=False)
        plan["prepared"] = asset_files.prepare(plan["published"])


def _screen_plans(plans):
    """Screen legacy findings OUTSIDE the commit transaction in
    services.commit_import_rows: the judgment call can run for 60s and must
    never hold the SQLite write lock. Every interpreted item is screened,
    with or without published media: a flagged item becomes one blocked
    (guardrail) job, the rest of the import proceeds, and neither the
    flagged findings nor the raw install, summary and interpreted flag
    behind them are ever stored member-visible."""
    for plan in plans:
        if not plan["findings"]:
            continue  # not an interpreted legacy item: nothing to screen
        plan["findings"], withheld = services.screening_gate(
            services.screening_material(plan["source"]), plan["findings"])
        if withheld:
            plan["findings"] = None
            plan["state"] = "blocked"
            plan["interpretation"] = "blocked"
            plan["error"] = withheld
            # The findings carried this content to the screener; it must not
            # reach members through the contribution data either. The raw
            # fields stay on the import record's manifest for the importer.
            plan["contribution_skip"] = ("install", "desc", "interpreted")


def _commit_import(user, collection, plans, prompt_plans, digest, origin,
                   client_request_id, record, notice, staging, files_record,
                   seen_map=None, removed_keys=(), removed_urls=(), refused=()):
    """Publish the staged files, screen the legacy findings, then let
    services.commit_import_rows create every row in one transaction. The
    account and destination are rechecked after staging: a lost destination
    falls back to Personal with a notice, a disabled account raises."""
    _publish_plans(plans, staging)
    _screen_plans(plans)

    crid = client_request_id or str(uuid.uuid5(
        uuid.NAMESPACE_URL, f"clipshelf-import:{user.id}:{digest}"))
    manifest = _manifest([p["item"] for p in plans],
                         [p["data"] for p in prompt_plans],
                         seen_map or {}, removed_keys, files_record, origin,
                         refused=refused)
    return services.commit_import_rows(
        user, collection, plans, prompt_plans, crid=crid, digest=digest,
        origin=origin, manifest=manifest, notice=notice, record=record,
        seen_map=seen_map or {}, removed_keys=removed_keys,
        removed_urls=removed_urls)

