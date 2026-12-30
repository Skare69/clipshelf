"""Core domain services (rev. 3).

Every permission check and durable write for captures, jobs, findings,
entries, and imports lives here. Bad/conflicting input raises ValidationError (request-ID
reuse conflicts use code="conflict" so the API maps them to 409);
unauthorized actions raise PermissionDenied. Store functions run short
transactions, recheck the current account/destination, never move committed
contributions, and keep the last good findings when reprocessing fails.
"""
import hashlib
import json
import logging
import os
import re
import uuid
from pathlib import Path
from urllib.parse import urlsplit

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.http import Http404
from django.utils import timezone
from django.utils.dateparse import parse_datetime
# The public allauth ratelimit wrapper cannot take an explicit limit config;
# the internal consume (same machinery as admin reauthentication) can.
from allauth.core.internal import ratelimit
from clipshelf import acquisition, asset_files, interpretation, judgment, lib, publication, transcription
from clipshelf.interpretation import GuardrailBlocked
from clipshelf.lib import _str

from clipshelf.models import (
    Asset,
    Capture,
    Collection,
    Contribution,
    Entry,
    History,
    ImportRecord,
    ImportRequest,
    Job,
    Membership,
    ServerSettings,
    User,
)

MAX_TEXT_BYTES = 32768
MAX_URLS = 50
URL_PATTERN = re.compile(r"https?://[^\s<>\"'`]+", re.IGNORECASE)

# store_source field bounds: the widest contribution data any write path may
# store. The legacy import commit applies the same bounds here
# (_legacy_contribution_data); serialize_entry merges and serves the result
# to every collection member.
TITLE_MAX, DESC_MAX, TEXT_MAX = 500, 2000, 50000
TAGS_MAX, TAG_MAX = 50, 100
SOURCES_MAX = 200
INSTALL_MAX, PROMPT_MAX = 2000, 20000  # findings caps in _validate_findings

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Settings and collections
# ---------------------------------------------------------------------------

def get_settings():
    """Singleton ServerSettings row (pk=1); instance_id survives restore."""
    row, _ = ServerSettings.objects.get_or_create(pk=1)
    return row


def screening_key() -> str | None:
    """Explicit screening key: admin-set row value first, then env fallback."""
    key = get_settings().typesafe_api_key
    if key.strip():
        return key.strip()
    return os.environ.get("TYPESAFE_API_KEY", "").strip() or None


def personal_collection(user):
    """The user's permanent, non-transferable Personal collection."""
    existing = Collection.objects.filter(
        kind=Collection.Kind.PERSONAL, owner=user
    ).first()
    if existing is not None:
        return existing
    try:
        return Collection.objects.create(
            kind=Collection.Kind.PERSONAL, owner=user, name="Personal"
        )
    except IntegrityError:
        # Signal raced us to it; the partial unique index guarantees one.
        return Collection.objects.get(kind=Collection.Kind.PERSONAL, owner=user)


def accessible_collections(user, api_key=None):
    """QuerySet of collections the user may see (owned or member). A key
    limited to named collections narrows the QuerySet to that scope's
    intersection with the caller's own access."""
    qs = (
        Collection.objects.filter(Q(owner=user) | Q(memberships__user=user))
        .distinct()
        .order_by("kind", "name")
    )
    if api_key is not None and not api_key.all_collections:
        qs = qs.filter(id__in=api_key.collections.values("id"))
    return qs


def can_write(user, collection, api_key=None):
    if user is None or collection is None or not user.is_active:
        return False
    if api_key is not None and not api_key.all_collections:
        if not api_key.collections.filter(pk=collection.id).exists():
            return False
    if collection.owner_id == user.id:
        return True
    if collection.kind == Collection.Kind.PERSONAL:
        return False
    return Membership.objects.filter(collection_id=collection.id, user_id=user.id).exists()


def destination_for(user, requested_id, api_key=None):
    """Resolve the effective capture destination. Falls back to the same
    user's Personal collection with a visible notice; never raises for an
    unavailable destination, only for malformed input — except that a key
    capture never falls back outside the key's scope: with api_key, an
    unavailable or out-of-scope destination raises Http404."""
    requested = _requested_uuid(requested_id)
    if requested is not None:
        collection = Collection.objects.filter(pk=requested).first()
        if collection is not None and can_write(user, collection, api_key):
            return collection, ""
    else:
        default = user.default_collection
        if default is not None and can_write(user, default, api_key):
            return default, ""
    if api_key is not None:
        raise Http404("no such collection")
    if requested is not None or user.default_collection_id:
        notice = "Selected collection is unavailable; saved to your Personal collection."
    else:
        notice = ""
    return personal_collection(user), notice


# ---------------------------------------------------------------------------
# Capture intake
# ---------------------------------------------------------------------------

def capture_intake(user, client_request_id, text):
    """Validate capture intake and resolve the replay: returns (existing,
    request_id, request_hash, urls), where existing is the Capture a
    same-payload retry replays and None admits a new capture. Raises the
    same ValidationError codes as accept_capture, including conflict when
    the request id was already used for different content."""
    if not isinstance(text, str) or not text.strip():
        raise ValidationError({"text": "Text is required."}, code="invalid")
    encoded = text.encode("utf-8")
    if len(encoded) > MAX_TEXT_BYTES:
        raise ValidationError(
            f"Text exceeds {MAX_TEXT_BYTES} UTF-8 bytes.", code="oversized")

    try:
        request_id = uuid.UUID(str(client_request_id))
    except (TypeError, ValueError):
        raise ValidationError({"client_request_id": "client_request_id must be a UUID."}, code="invalid")

    urls = _extract_urls(text)
    request_hash = hashlib.sha256(encoded).hexdigest()

    existing = Capture.objects.filter(user=user, client_request_id=request_id).first()
    if existing is not None:
        # Raises conflict when the payload differs; the same payload replays.
        _replay(existing, request_hash)
    return existing, request_id, request_hash, urls


def capture_replay(user, client_request_id, text):
    """The accepted capture this POST replays, or None when it may create
    new work. The capture budget spends only when this returns None: the
    Android outbox retries a timed-out POST with the same
    client_request_id, and that resend must replay without spending."""
    existing, _request_id, _request_hash, _urls = capture_intake(
        user, client_request_id, text
    )
    return existing


def accept_capture(user, client_request_id, text, collection_id, follow=None,
                   api_key=None):
    """Validate and durably accept a capture: one transaction writes the
    receipt and queued jobs. Identical retries return the existing capture
    unchanged (created=False); conflicting reuse of the request ID raises
    ValidationError(code="conflict"). follow records followed-source
    provenance on the capture (null for ordinary captures). api_key scopes
    the capture destination: an out-of-scope collection_id raises Http404
    (key captures never fall back to another collection)."""
    existing, request_id, request_hash, urls = capture_intake(
        user, client_request_id, text
    )
    if existing is not None:
        return existing, False

    # One identity owner: the same key publication writes findings under.
    canonical_urls = list(dict.fromkeys(publication.link_key(u) for u in urls))
    # Every accepted URL queues a Job that the worker bills to the
    # operator's key from one shared FIFO, so admission refuses to queue a
    # user past MAX_PENDING_JOBS (worker.py claims that FIFO for all
    # members together).
    ensure_job_budget(user, len(canonical_urls))

    collection, notice = destination_for(user, collection_id, api_key)
    requested = _requested_uuid(collection_id)
    try:
        with transaction.atomic():
            capture = Capture.objects.create(
                user=user,
                client_request_id=request_id,
                raw_text=text,
                requested_collection_id=requested,
                collection=collection,
                follow=follow,
                request_hash=request_hash,
                notice=notice,
            )
            Job.objects.bulk_create(
                [Job(capture=capture, collection=collection, url=u) for u in canonical_urls]
            )
            History.objects.bulk_create(
                [
                    History(collection=collection, user=user, kind=History.Kind.SEEN, url=u)
                    for u in canonical_urls
                ],
                ignore_conflicts=True,
            )
    except IntegrityError:
        # Concurrent duplicate of the same (user, client_request_id).
        existing = Capture.objects.filter(user=user, client_request_id=request_id).first()
        if existing is not None:
            return _replay(existing, request_hash)
        raise
    return capture, True


def receipt(capture, settings_row=None):
    """JSON-safe immutable receipt for an accepted capture; settings_row may
    be passed in to avoid a per-call read."""
    return {
        "id": str(capture.id),
        "client_request_id": str(capture.client_request_id),
        "instance_id": str(
            (settings_row if settings_row is not None else get_settings()).instance_id
        ),
        "user_id": str(capture.user_id),
        "requested_collection_id": (
            str(capture.requested_collection_id) if capture.requested_collection_id else None
        ),
        "collection_id": str(capture.collection_id),
        "received_at": capture.received_at.isoformat(),
        "notice": capture.notice,
    }


# ---------------------------------------------------------------------------
# Browser import admission
# ---------------------------------------------------------------------------

def bind_import_request(user, request_id, record):
    """Durably map an accepted request id to its import record. Rebinding the
    same record is a no-op; a conflict means the id was concurrently accepted
    for a different payload."""
    try:
        with transaction.atomic():
            ImportRequest.objects.create(user=user, request_id=request_id, record=record)
    except IntegrityError:
        bound = (
            ImportRequest.objects.select_related("record")
            .filter(user=user, request_id=request_id)
            .first()
        )
        if bound is not None and bound.record_id == record.id:
            return
        if bound is not None:
            raise ValidationError(
                "request id reused with a different payload", code="conflict"
            )
        raise


# Import admission owns the item cap: api_import enforces it before a record
# exists, imports.import_items re-checks it for import paths without the view.
MAX_IMPORT_ITEMS = 5000
# The worker claims every user's jobs from one shared FIFO in arrival order
# (capture received_at, ties by job id; a due retry keeps its capture's
# arrival slot), so one member's admitted fan-out must not own that FIFO
# indefinitely: admission refuses a capture or import whose new pending jobs
# would hold the user above this bound across all their captures and
# imports (security-audit lead request-to-job-amplification).
# Blocked CONFIG_ERROR jobs count too: the worker re-claims them once the
# admin sets the LLM (_claimable_jobs), so a bound that dropped them would
# leak during an LLM outage or before first configuration.
MAX_PENDING_JOBS = MAX_IMPORT_ITEMS
# Legacy `seen` and `removed` URLs become up to three History rows each,
# all written in the import's one write transaction. The cap bounds the
# history rows, not the lock time. In scripts/bench_import_history.py (no
# links, local disk), 10000 URLs (30000 rows) held the SQLite write lock
# for 2.3 s to 2.9 s, against the 30s busy_timeout that other users'
# writes wait; 125000 URLs held it 32s and failed them.
MAX_IMPORT_HISTORY = 2 * MAX_IMPORT_ITEMS
# An item with media writes a Job, its source and its Asset rows in the same
# transaction. In scripts/bench_import_assets.py (local disk, assets hashed
# before the lock), 5000 items x 1 image held the lock 34.9 s and failed a
# concurrent capture. At the caps with the rest of MAX_IMPORT_ITEMS as
# link-only items, 1000 x 16 images held it 16.6 s (2000 x 16 held 23.1 s,
# too close to the 30s busy_timeout once 10000 history URLs add 2-3 s).
# An interpreted legacy item counts too: the import fetches its page inline.
MAX_IMPORT_MEDIA_ITEMS = 1000
MAX_IMPORT_MEDIA_FILES = 16 * MAX_IMPORT_MEDIA_ITEMS


def pending_jobs(user):
    """The user's worker-claimed backlog: active jobs (queued, running,
    retry) plus blocked jobs still awaiting LLM config, behind all their
    captures, imports included. Blocked CONFIG_ERROR jobs count because
    the worker re-claims them once the admin sets the LLM
    (worker._claimable_jobs), so during an outage or before first
    configuration they would otherwise build an unbounded backlog that
    then owns the shared FIFO."""
    return Job.objects.filter(capture__user=user).filter(
        Q(state__in=(Job.State.QUEUED, Job.State.RUNNING, Job.State.RETRY))
        | Q(state=Job.State.BLOCKED, error=Job.CONFIG_ERROR)
    )


def _unprocessed_import_items(user):
    """Item counts of the user's admitted imports the worker has not
    finished (pending and running records). Their jobs do not exist yet, so
    the plain job count misses them; admission reserves the whole item
    count on the record instead. Done records queue nothing more; errored
    records queue nothing unless a re-run admits them again through the
    checked paths."""
    records = ImportRecord.objects.filter(
        user=user,
        manifest__status__in=(
            ImportRecord.Status.PENDING, ImportRecord.Status.RUNNING,
        ),
    )
    return sum(int((r.manifest or {}).get("items") or 0) for r in records)


def ensure_job_budget(user, additional):
    """Refuse admission that would hold one user past MAX_PENDING_JOBS
    pending jobs across all their captures and imports. The count is the
    user's active job rows plus their blocked CONFIG_ERROR jobs (the
    worker re-claims those once an LLM exists) plus the item counts of
    their unfinished imports: an admitted import creates its jobs only
    when the worker runs it, so admission reserves the whole item count
    on the record (this keeps the request-to-job fan-out bounded before
    the jobs exist). Callers run this after the replay checks, so a
    resend neither spends nor rejects. `additional` is the request's
    upper bound of new pending jobs (one per capture URL, one per import
    item — an over-count only refuses early; a re-run reserves its whole
    item count again, like a new record). Two admissions that read
    the same reserve before either record commits can overshoot by one
    request's items. Raises ValidationError(code="job_budget"); the web
    views map it to HTTP 429 and the ingest command answers its usual
    rejected: error."""
    if additional <= 0:
        return
    pending = pending_jobs(user).count() + _unprocessed_import_items(user)
    if pending + additional > MAX_PENDING_JOBS:
        raise ValidationError(
            f"per-user pending job bound reached ({pending} pending + "
            f"{additional} new > {MAX_PENDING_JOBS}); wait for the worker "
            "to drain the backlog",
            code="job_budget",
        )


def import_for_request(user, request_id, input_digest, collection):
    """First admission pass, before payload parsing: raise ValidationError
    (code="conflict") when the request id was accepted for a different digest
    or the digest already lives in another collection; return (record, bound)
    where record is the record to replay on a same-digest retry (the caller
    re-queues an errored record instead of replaying it) and bound says
    whether the request id already carries its binding; (None, False) when
    the upload may create. The caller owns the bind: a fresh request id over
    a known digest writes its row only after its own import-budget spend
    (admit_upload), so repeated uploads under new ids cannot grow the table
    past the budget."""
    binding = (
        ImportRequest.objects.select_related("record")
        .filter(user=user, request_id=request_id)
        .first()
    )
    if binding is not None and binding.record.input_digest != input_digest:
        raise ValidationError(
            "request id reused with a different payload", code="conflict"
        )
    existing = ImportRecord.objects.filter(user=user, input_digest=input_digest).first()
    if existing is None:
        return None, False
    if (existing.manifest or {}).get("collection_id") != str(collection.id):
        raise ValidationError(
            "file was already imported to a different collection", code="conflict"
        )
    return existing, binding is not None


def _staging_finished_at(completed_at, created_at):
    """Completion time of a finished import; rows predating the policy fall
    back to their upload time. The one completion-time rule:
    staging_quota_room here and the worker's staging sweep
    (worker._staging_sweep_candidates) both read it through
    clipshelf.services."""
    parsed = (parse_datetime(completed_at)
              if isinstance(completed_at, str) else None)
    if parsed is None:
        return created_at
    return parsed if timezone.is_aware(parsed) else timezone.make_aware(parsed)


STAGING_SUBDIR = "staging"


def staging_spool_file(path):
    """The one spool containment rule: resolve `path` (a manifest value
    relative to DATA_DIR, or an absolute path such as new_import_spool's)
    against DATA_DIR and return the resolved path when it is a regular file
    strictly inside DATA_DIR/staging, else None. staging_quota_room,
    admit_upload, discard_spool and the worker's upload sweep all qualify
    spool paths through this one function; no caller keeps its own copy of
    the rule."""
    if not path or not isinstance(path, (str, Path)):
        return None
    root = (Path(settings.DATA_DIR) / STAGING_SUBDIR).resolve()
    resolved = (Path(settings.DATA_DIR) / path).resolve()
    if resolved.is_relative_to(root) and resolved != root and resolved.is_file():
        return resolved
    return None


def new_import_spool():
    """Reserve a fresh upload spool: ensure DATA_DIR/staging exists and
    return (manifest_rel, absolute_path) for a not-yet-written file named
    staging/import-<hex>.json. The record admitted for it owns the path via
    manifest["staging"]; an upload that never commits unlinks it."""
    os.makedirs(Path(settings.DATA_DIR) / STAGING_SUBDIR, exist_ok=True)
    rel = f"{STAGING_SUBDIR}/import-{uuid.uuid4().hex}.json"
    # realpath: a relative DATA_DIR must yield an absolute spool path, or
    # discard_spool would join the already-relative path onto DATA_DIR again.
    return rel, os.path.join(os.path.realpath(settings.DATA_DIR), rel)


def discard_spool(path):
    """Unlink one spool file after re-qualifying it through the containment
    rule; returns True when a file was removed. Every spool no record
    committed goes through here (replay discard, refused upload, parse
    error, replaced requeue spool, quota eviction), so nothing outside
    DATA_DIR/staging is ever unlinked."""
    spool = staging_spool_file(path)
    if spool is None:
        return False
    try:
        os.remove(spool)
    except OSError:
        return False
    return True


def staging_quota_room(user, incoming_bytes):
    """True when `incoming_bytes` fits the user's retained-staging quota
    (CLIPSHELF_MAX_IMPORT_STAGING_BYTES, read at call time). The quota counts
    every spool file the user's ImportRecord manifests name under
    DATA_DIR/staging (missing files count 0), deduplicated by path; a path
    any pending or running record still names is never evicted. Over quota,
    the oldest finished spools (completion time, upload time as fallback) are
    unlinked until the upload fits — files only, no database writes; the
    sweep already treats a manifest-named missing file as unreachable. The
    records stream as SQL-extracted manifest keys (staging, status,
    completed_at): a done manifest can be many MB, so the check never
    transfers or decodes one in full."""
    quota = settings.CLIPSHELF_MAX_IMPORT_STAGING_BYTES
    finished = (ImportRecord.Status.DONE, ImportRecord.Status.ERROR)
    spools = {}
    rows = (
        ImportRecord.objects.filter(user=user)
        .filter(manifest__staging__isnull=False)
        .values_list("manifest__staging", "manifest__status",
                     "manifest__completed_at", "created_at")
        .iterator()
    )
    for rel, status, completed_at, created_at in rows:
        if not isinstance(rel, str) or not rel:
            continue
        path = staging_spool_file(rel)
        if path is None:
            continue
        entry = spools.get(path)
        if entry is None:
            entry = spools[path] = {
                "path": path, "size": path.stat().st_size, "finished_at": None}
        if status in finished:
            # A live co-owner keeps the path ineligible at any age, whichever
            # record the query returned first.
            if entry.get("live") is not True:
                finished_at = _staging_finished_at(completed_at, created_at)
                if (entry["finished_at"] is None
                        or finished_at < entry["finished_at"]):
                    entry["finished_at"] = finished_at
        else:
            # Live work (pending/running) keeps its spool: never evicted.
            entry["live"] = True
            entry["finished_at"] = None
    total = sum(entry["size"] for entry in spools.values())
    if total + incoming_bytes > quota:
        oldest = sorted(
            (entry for entry in spools.values() if entry.get("live") is not True
             and entry["finished_at"] is not None),
            key=lambda entry: entry["finished_at"])
        for entry in oldest:
            if total + incoming_bytes <= quota:
                break
            if discard_spool(entry["path"]):
                total -= entry["size"]
    return total + incoming_bytes <= quota


def admit_import(user, request_id, input_digest, collection, staging_rel, fmt,
                 item_count=0):
    """Create the import record and its request binding in one transaction
    (a record never exists without its binding). The per-user pending-job
    bound runs inside that transaction: an admitted import's jobs do not
    exist until the worker runs the record, so admission checks the bound
    and reserves the whole item count on the record ("items") while the
    record's row lock serializes concurrent admissions. A lost uniqueness
    race replays the winning record; conflicting reuse raises
    ValidationError (code="conflict") and an admission past the bound
    raises ValidationError (code="job_budget"); the view maps the latter
    to HTTP 429. Returns (record, created)."""
    try:
        with transaction.atomic():
            ensure_job_budget(user, item_count)
            record = ImportRecord.objects.create(
                user=user,
                input_digest=input_digest,
                manifest={
                    "client_request_id": str(request_id),
                    "staging": staging_rel,
                    "collection_id": str(collection.id),
                    "status": ImportRecord.Status.PENDING,
                    "format": fmt,
                    "items": item_count,
                },
            )
            ImportRequest.objects.create(user=user, request_id=request_id, record=record)
    except IntegrityError:
        # A concurrent upload won the digest or the request-id uniqueness
        # race; both inserts above rolled back together. Re-run the first
        # admission pass: it replays the winner or raises the matching
        # conflict under the same policy as the pre-insert check.
        record, _bound = import_for_request(
            user, request_id, input_digest, collection)
        if record is None:
            raise
        # This request already spent its own budget in admit_upload, so its
        # id binds here like every accepted request id.
        bind_import_request(user, request_id, record)
        return record, False
    return record, True


def requeue_errored_import(record, staging_rel):
    """Move one errored import record back to pending on a fresh staging
    spool, under the row lock: a re-uploaded file must retry instead of
    replaying a stored failure forever. Returns the replaced staging path
    for the caller to unlink (the sweep only reaches manifest-named files),
    or None when the caller must replay instead: the record is no longer
    errored (a concurrent upload re-queued it or the worker moved it), or
    its crash budget is spent — a record whose crash history already
    reached Job.MAX_ATTEMPTS replays the stored error instead of buying
    one more worker crash per re-upload. attempts reset with the fresh
    run; the persistent crash counter (crash_attempts, incremented only
    by worker recovery) carries over, lifted to attempts for records the
    pre-crash_attempts worker wrote, so a payload that kills the worker
    cannot outrun the cap by re-uploading.
    The destination and format stay as admitted (the worker re-derives the
    format from the bytes)."""
    with transaction.atomic():
        locked = ImportRecord.objects.select_for_update().get(pk=record.pk)
        manifest = dict(locked.manifest or {})
        if manifest.get("status") != ImportRecord.Status.ERROR:
            return None
        # The record's whole crash history: attempts on an import record
        # counts abandoned runs only (a normal failure writes neither
        # counter), so max() merges the persistent counter with the
        # legacy shape that carried the count in attempts. One value
        # gates the cap and carries over to the fresh run — a mutant on
        # either side of this single max() is caught by the same pins.
        crash_history = max(int(manifest.get("crash_attempts") or 0),
                            int(manifest.get("attempts") or 0))
        # At the cap, re-uploading the same payload must not queue one
        # more worker crash: it ends the record again and the caller
        # replays the stored error.
        if crash_history >= Job.MAX_ATTEMPTS:
            return None
        old_staging = manifest.get("staging")
        manifest.update({
            "status": ImportRecord.Status.PENDING,
            "staging": staging_rel,
            "attempts": 0,
            # The crash history carries over to the fresh run, so a
            # payload that kills the worker cannot outrun the cap by
            # re-uploading.
            "crash_attempts": crash_history,
            "error": None,
            "completed_at": None,
        })
        locked.manifest = manifest
        locked.save(update_fields=["manifest"])
    return old_staging


# Browser export must carry media/data only — never session material or tool options.
_BANNED_IMPORT_KEYS = {
    "cookie",
    "cookies",
    "credential",
    "credentials",
    "sessionid",
    "options",
    "path",
}

MAX_IMPORT_DEPTH = 12


def _scan_import_keys(node, depth=0):
    """Browser-export key screen (moved from the view it used to guard):
    refuse uploads whose JSON carries session/credential material or
    unknown tool options at any depth, and cap nesting. Raises
    ValidationError; api_guard maps it to a 400 with the same detail the
    view's ApiError used to carry."""
    if depth > MAX_IMPORT_DEPTH:
        raise ValidationError("export nesting exceeds the supported depth")
    if isinstance(node, dict):
        for key, value in node.items():
            if str(key).lower() in _BANNED_IMPORT_KEYS:
                raise ValidationError(f"export must not contain {key!r}")
            _scan_import_keys(value, depth + 1)
    elif isinstance(node, list):
        for value in node:
            _scan_import_keys(value, depth + 1)


class ImportAdmission:
    """Typed outcome of admit_upload. kind is "replay" (the upload repeats an
    already-admitted record; the caller discards its fresh spool and serves
    the record's receipt), "requeued" (an errored record moved back to
    pending on the fresh spool) or "admitted" (new record created); record
    is the ImportRecord the kind answers with."""

    __slots__ = ("kind", "record")

    def __init__(self, kind, record):
        self.kind = kind
        self.record = record


def admit_upload(request, user, request_id, input_digest, collection,
                 staging_rel, upload_bytes):
    """The one ordered admission path for a spooled upload: digest replay
    lookup, rate budget, staging quota, element budget and shape parse, then
    the errored-record re-queue or the new-record admission — the order the
    view's comments used to enforce, stated here in code. Raises
    ValidationError: code="rate_limited", code="staging_quota" and
    code="job_budget" map to HTTP 429 in the view, code="conflict" maps to
    409 through api_guard, the parser's shape errors map to 400. `request_id`
    is the parsed client UUID; `upload_bytes` is the spooled size the quota
    counts. Returns an ImportAdmission; the caller still owns the fresh
    spool file and unlinks it unless the admission commits."""
    from clipshelf import imports  # engine cycle: clipshelf.imports imports services

    # Upload retry identity is the file digest, not the request id alone;
    # every previously accepted request id is durably bound to its record.
    existing, bound = import_for_request(user, request_id, input_digest, collection)
    requeue = (
        existing is not None
        and (existing.manifest or {}).get("status") == ImportRecord.Status.ERROR
    )
    if existing is not None and not requeue:
        # The free replay belongs to the accepted id only (the outbox retry
        # of a timed-out upload): a fresh id over a known digest spends the
        # import budget before its replay writes the binding row, so one
        # file under endless new ids cannot grow the table past the budget.
        if not bound:
            allowed = ratelimit.consume(
                request,
                app="clipshelf",
                action="import",
                config={"import": getattr(
                    settings, "CLIPSHELF_IMPORT_RATE", "10/h/user")},
                user=user,
            )
            if not allowed:
                raise ValidationError(
                    "too many imports; try again soon", code="rate_limited")
            bind_import_request(user, request_id, existing)
        return ImportAdmission("replay", existing)

    # New work only: a first admission or an errored record's re-run queues
    # one job per URL-only item the worker interprets on the operator's LLM
    # key, so it spends the per-user budget here, after the digest replay
    # above. A resend of an accepted import replays without spending, so the
    # outbox retry of a timed-out upload cannot drive the replay into a 429.
    allowed = ratelimit.consume(
        request,
        app="clipshelf",
        action="import",
        config={"import": getattr(
            settings, "CLIPSHELF_IMPORT_RATE", "10/h/user")},
        user=user,
    )
    if not allowed:
        raise ValidationError(
            "too many imports; try again soon", code="rate_limited")

    # Retained spool JSON accumulates per user; refuse an upload that would
    # push that user's spools past the quota. It runs after the replay return
    # and the rate consume — a replay spends no budget and grows no retention
    # — and the caller unlinks the transient spool on every refusal, so a
    # refusal retains no bytes.
    if not staging_quota_room(user, upload_bytes):
        raise ValidationError(
            f"staging quota exceeded: retained import uploads pass "
            f"CLIPSHELF_MAX_IMPORT_STAGING_BYTES "
            f"({settings.CLIPSHELF_MAX_IMPORT_STAGING_BYTES} bytes per user)",
            code="staging_quota")

    with open(os.path.join(settings.DATA_DIR, staging_rel), "rb") as fh:
        imports.check_element_budget(fh)
        fh.seek(0)
        try:
            data = json.load(fh)
        except (ValueError, RecursionError):
            raise ValidationError("file is not valid JSON")
    # The engine's parser is the one shape authority: admission raises the
    # same rejections the worker would, and api_guard maps them to a 400 the
    # uploader sees instead of a later failure with no entries.
    fmt, args = imports.parse_upload(data)
    _scan_import_keys(data)

    if requeue:
        # A re-run passes the same bound as a new record (new records check
        # inside admit_import): the user's other pending jobs sit in the
        # pending count and the re-run reserves its whole item count again,
        # so a giant errored import re-runs only after the backlog drains.
        ensure_job_budget(user, len(args["items"]))
        # The re-queue's spend above backs the fresh id's binding row too.
        if not bound:
            bind_import_request(user, request_id, existing)
        # An errored import no longer blocks its bytes: the validated
        # re-upload moves the record back to pending on this fresh spool and
        # the worker runs it again. The re-queue runs after the checks above,
        # so a 400 keeps the stored error intact instead of leaving a pending
        # record whose spool the caller unlinks. The replaced spool is
        # unlinked here: the sweep only reaches files a record names.
        old_staging = requeue_errored_import(existing, staging_rel)
        if old_staging is None:
            # A concurrent retry re-queued the record, or the worker moved
            # it, after the status read above: `existing` is a stale snapshot
            # that would answer the old error for a queued import. Re-read
            # and replay the live state.
            existing.refresh_from_db()
            return ImportAdmission("replay", existing)
        discard_spool(old_staging)
        return ImportAdmission("requeued", existing)

    record, created = admit_import(
        user, request_id, input_digest, collection, staging_rel, fmt,
        item_count=len(args["items"]))
    if not created:
        return ImportAdmission("replay", record)
    return ImportAdmission("admitted", record)


# ---------------------------------------------------------------------------
# Legacy import commit
# ---------------------------------------------------------------------------

def _string_items(value, cap, max_len):
    """Bounded string list; non-strings and blanks drop. Import data is
    untrusted, so nothing here raises mid-commit."""
    if not isinstance(value, list):
        return []
    out = []
    for v in value:
        if len(out) >= cap:
            break
        if isinstance(v, str) and (text := _str(v)):
            out.append(text[:max_len])
    return out


def _labels(value):
    """Category labels under interpretation's visible-label rule: a category
    name is replayed into later captures' model input, so it stays short
    visible text, never a carrier for hidden or lengthy content."""
    return [t for t in _string_items(value, TAGS_MAX, TAG_MAX)
            if interpretation.is_category_label(t)]


def _sources(value):
    """Source list in the capture-path shapes (_link_list), capped at
    SOURCES_MAX; invalid entries drop because serialize_entry skips them at
    read time anyway."""
    out = []
    for s in value if isinstance(value, list) else []:
        if len(out) >= SOURCES_MAX:
            break
        if isinstance(s, dict):
            url, source = _str(s.get("url")), {
                "url": "", "title": _str(s.get("title"))[:TITLE_MAX]}
        elif isinstance(s, str):
            url, source = _str(s), None
        else:
            continue
        try:
            _require_url(url)
        except ValidationError:
            continue
        out.append(url if source is None else source | {"url": url})
    return out


def _bound_category(value):
    """Bound one stored category label: labels are replayed verbatim into
    later prompts, so an imported label must pass the same short-visible-
    label rule as model-named names (interpretation.is_category_label)."""
    if interpretation.is_category_label(value):
        return value
    if value:
        log.warning("import: dropped category label %r", str(value)[:50])
    return ""


def _legacy_contribution_data(item):
    """Keep the known legacy fields, bounded like the capture path
    (store_source): serialize_entry merges and serves contribution
    data to every collection member, so an import must not store wider
    fields than a capture would. Unknown or reader-less keys (found, pending,
    archived, stars, browser extras) drop; media lives in published assets."""
    data = {
        "title": _str(item.get("title"))[:TITLE_MAX],
        "desc": _str(item.get("desc"))[:DESC_MAX],
        "sources": _sources(item.get("sources")),
        "tags": _string_items(item.get("tags"), TAGS_MAX, TAG_MAX),
    }
    for key, value in {
        "text": _str(item.get("text"))[:TEXT_MAX],
        "install": _str(item.get("install"))[:INSTALL_MAX],
        "cat": _bound_category(item.get("cat")),
        "categories": _labels(item.get("categories")),
        "interpreted": bool(item.get("interpreted")),
    }.items():
        if value not in ("", [], False):
            data[key] = value
    return data


def commit_import_rows(user, collection, plans, prompt_plans, *, crid, digest,
                       origin, manifest, notice, record,
                       seen_map, removed_keys=(), removed_urls=()):
    """Write one legacy import's rows in a single transaction: the Capture,
    the import history, one Job and Contribution per plan, the prompt
    contributions, and the import record's one "done" write. Rechecks the
    account and destination after staging: a lost destination falls back to
    Personal with a notice, a disabled account raises. Screening and the
    asset hashing (plan["prepared"]) must have run before this call: neither
    the judgment call nor a file read holds the SQLite write lock. Returns
    the import result dict."""
    counts = {"entries": 0, "jobs": 0, "assets": 0, "prompts": 0}
    with transaction.atomic():
        # Recheck account and destination after staging: membership or account
        # state may have changed during the long fetch. One resolution for
        # every row written below (the same rule store_source applies per job).
        user = User.objects.get(pk=user.pk)
        collection = Collection.objects.filter(pk=collection.pk).first()
        if not can_write(user, collection):
            if not user.is_active:
                raise PermissionDenied("Account is disabled.")
            collection, notice = destination_for(user, str(collection.id))
        capture, created = Capture.objects.get_or_create(
            user=user, client_request_id=crid,
            defaults={
                "raw_text": f"import {len(plans)} item(s) digest:{digest[:16]}",
                "requested_collection_id": str(collection.id),
                "collection": collection, "request_hash": digest,
                "received_at": timezone.now(), "notice": notice,
            })
        if capture.request_hash != digest:
            raise ValidationError(
                "client_request_id was already used for a different import payload")
        publication.record_import_history(
            collection=collection, user=user,
            seen=seen_map, removed=removed_urls)
        plan_keys = [publication.link_key(plan["url"]) for plan in plans]
        removed_plans = publication.tombstoned_many(
            collection.id, user.id,
            (publication.link_keys(key) for key in plan_keys))
        contributions = []
        for plan, key, removed in zip(plans, plan_keys, removed_plans):
            # A removed entry stays absent; published bytes remain unreferenced.
            if removed:
                continue
            entry, _ = publication.link_entry(collection, key)
            counts["entries"] += 1
            job = None
            if plan["published"] or plan["state"] != "done":
                job = Job.objects.create(
                    capture=capture, collection=collection, url=key,
                    final_url=plan["source"].get("url") or plan["url"],
                    state=plan["state"], acquisition=plan["status"],
                    interpretation=plan["interpretation"],
                    source=plan["source"], warnings=plan["warnings"])
                if plan["published"]:
                    store_source(job, plan["source"], plan["prepared"])
                    counts["assets"] += len(plan["published"])
                if plan["findings"]:
                    # Screening already ran outside this transaction.
                    store_findings(job, plan["findings"], screen=False)
                if plan.get("error"):
                    # store_source clears errors on persist; the screening
                    # withhold is the job's terminal message.
                    job.mark_blocked(
                        error=plan["error"],
                        interpretation=Job.InterpretationStatus.BLOCKED)
                counts["jobs"] += 1
            data = _legacy_contribution_data(plan["item"])
            for field in plan.get("contribution_skip") or ():
                data.pop(field, None)
            contributions.append(Contribution(
                entry=entry, user=user, origin=origin,
                capture=capture, job=job, data=data))
        # Source publication stays sequential and retains first-writer precedence.
        Contribution.objects.bulk_create(contributions, ignore_conflicts=True)
        for plan in prompt_plans:
            entry = publication.prompt_entry(collection, user, plan["data"]["text"])
            if entry is None:
                continue  # removed in this collection: an import never resurrects it
            Contribution.objects.get_or_create(
                entry=entry, user=user, origin=origin,
                defaults={"capture": capture, "data": plan["data"]})
            counts["prompts"] += 1
            counts["entries"] += 1
        result = {"created": True, "digest": digest, "counts": counts, "manifest": manifest,
                  "notice": notice, "collection_id": str(collection.id)}
        if record is None:
            ImportRecord.objects.create(
                user=user, input_digest=digest, manifest=manifest)
        else:
            # Commit the checkpoint with its rows: a restart must not import
            # twice. This is the import's one "done" write, atomic with the
            # rows it describes — the worker adds none after the commit.
            record.update_manifest({"status": ImportRecord.Status.DONE,
                                    "completed_at": timezone.now().isoformat(),
                                    "result": result})
    return result


# ---------------------------------------------------------------------------
# Entry serialization and removal
# ---------------------------------------------------------------------------

def _stored_list(value):
    """Stored list field: [] unless truly a list, so malformed/legacy data
    can never raise on read."""
    return value if isinstance(value, list) else []


def contributions_queryset():
    """The serialize_entry contribution queryset minus the entry filter.
    List endpoints wrap it in Prefetch("contributions", ...) so one request
    loads every selected entry's contributions in one query; serialize_entry
    then reads the per-entry prefetched list. Keep annotation, order and
    select_related identical to the serialize_entry fallback."""
    return Contribution.objects.select_related("user").annotate(
        has_findings=Q(job__isnull=False) & ~Q(job__findings={}),
    ).order_by("created_at", "id")


# Entries per fetch batch: each batch query binds one SQL variable per
# entry, and SQLite's build default ceiling is 32766 variables — batching
# keeps every request below it no matter how large the window is.
PREFETCH_CHUNK = 500


def _attach_contributions(batch):
    """Load serialize_entry's contribution rows for one batch of entries
    into their prefetch cache: per entry the same rows in the same order
    the per-entry query returns."""
    ids = [entry.pk for entry in batch]
    by_entry = {}
    for row in contributions_queryset().filter(entry_id__in=ids):
        by_entry.setdefault(row.entry_id, []).append(row)
    for entry in batch:
        cache = getattr(entry, "_prefetched_objects_cache", None)
        if cache is None:
            cache = entry._prefetched_objects_cache = {}
        cache["contributions"] = by_entry.get(entry.pk, [])


def iter_entries_with_contributions(entries):
    """Yield the given entries in order with contributions loaded lazily,
    one batch of PREFETCH_CHUNK entries per query. Every query's bind count
    stays flat in the chunk size, and a batch loads only when the consumer
    reaches it — a consumer that stops early (a feed at its limit) never
    loads the rest of its window."""
    batch = []
    for entry in entries:
        batch.append(entry)
        if len(batch) == PREFETCH_CHUNK:
            _attach_contributions(batch)
            yield from batch
            batch = []
    if batch:
        _attach_contributions(batch)
        yield from batch


def serialize_entry(entry, user):
    """Flat API entry merged from the contributions REMAINING in this
    collection. Private data of removed contributions never appears.
    Contributor email addresses go only to the collection owner and to the
    contributor's own row — membership is by invited email, so exposing
    them to members would publish addresses the caller never met (the same
    posture as the owner-only collection roster)."""
    prefetched = getattr(entry, "_prefetched_objects_cache", {}).get("contributions")
    if prefetched is not None:
        contributions = prefetched
    else:
        contributions = contributions_queryset().filter(entry=entry)
    title = desc = text = install = summary = ""
    categories, tags, sources = set(), set(), []
    source_urls = set()
    contributors = []
    interpreted = False
    user_contributed = False
    for contribution in contributions:
        data = contribution.data or {}
        # Retained success survives retries; legacy imports may have no job.
        interpreted = interpreted or bool(
            data.get("interpreted_at") or data.get("interpreted") or contribution.has_findings
        )
        title = title or _str(data.get("title"))
        desc = desc or _str(data.get("desc"))
        findings = data.get("findings")
        if isinstance(findings, dict):  # never raise on malformed legacy data
            summary = summary or _str(findings.get("summary"))
        text = text or _str(data.get("text"))
        install = install or _str(data.get("install"))
        cat = data.get("cat")
        if isinstance(cat, str) and cat:
            categories.add(cat)
        categories.update(v for v in _stored_list(data.get("categories")) if isinstance(v, str))
        tags.update(v for v in _stored_list(data.get("tags")) if isinstance(v, str))
        for item in _stored_list(data.get("sources")):
            url = _str(item.get("url")) if isinstance(item, dict) else _str(item)
            # Skip, never raise: malformed/legacy data must not 500 entry reads.
            if not url or url in source_urls:
                continue
            try:
                _require_url(url)
            except ValidationError:
                continue
            source_urls.add(url)
            sources.append({"url": url, "title": _str(item.get("title")) if isinstance(item, dict) else ""})
        if contribution.user_id == user.id:
            user_contributed = True
        # Same posture as the owner-only roster: an address is visible to
        # the collection owner and to its own contributor, never to other
        # members. Other rows carry id and is_self only.
        contributor = {
            "id": str(contribution.user_id),
            "is_self": contribution.user_id == user.id,
        }
        if contributor["is_self"] or entry.collection.owner_id == user.id:
            contributor["email"] = contribution.user.email
        contributors.append(contributor)
    url = ""
    if entry.kind == Entry.Kind.LINK:
        try:
            _require_url(entry.key)
            url = entry.key
        except ValidationError:
            url = ""  # pre-fix junk key: hidden like the web safeUrl gate
    return {
        "id": str(entry.id),
        "kind": entry.kind,
        "url": url,
        "title": title,
        "desc": desc,
        "summary": summary,  # interpretation summary; desc stays the stored description
        "text": text,
        "cat": sorted(categories),
        "tags": sorted(tags),
        "install": install,  # copy-only data; never executed
        "sources": sources,
        "found": entry.created_at.isoformat(),
        "interpreted": interpreted,
        "contributors": contributors,
        "can_remove": user_contributed or entry.collection.owner_id == user.id,
    }


def remove_entry(user, entry):
    """Remove the caller's contributions; a collection owner may remove the
    whole entry. Tombstones the acting user and, on owner moderation, every
    contributor whose contribution was removed — via the shared publication
    seam — so no removed contributor's pending job can resurrect the removed
    key. Entry disappears only when no contributions remain; retained asset
    bytes are never deleted here."""
    is_owner = entry.collection.owner_id == user.id
    if is_owner:
        targets = entry.contributions.all()
    else:
        targets = entry.contributions.filter(user=user)
        if not targets.exists():
            raise PermissionDenied("You can only remove your own contributions.")
    with transaction.atomic():
        removed_users = set(targets.values_list("user_id", flat=True)) | {user.id}
        targets.delete()
        publication.record_removal(
            collection=entry.collection, user_ids=removed_users, key=entry.key)
        if not entry.contributions.exists():
            entry.delete()


# ---------------------------------------------------------------------------
# Worker result storage
# ---------------------------------------------------------------------------

def store_source(job, source, prepared_assets=None):
    """Persist an acquisition result: recheck account/destination, sync Asset
    rows for files the worker already published atomically under DATA_DIR,
    then store the job source and the collection-scoped entry/contribution.
    Never moves a committed contribution to another collection. A caller
    inside its own transaction passes `prepared_assets` (asset_files.prepare
    of source["assets"], run before that transaction), so no file is hashed
    while the SQLite write lock is held."""
    if not isinstance(source, dict):
        raise ValidationError({"source": "Source must be an object."}, code="invalid")
    url = _str(source.get("url"))
    _require_url(url)
    status = source.get("acquisition")
    if status not in Job.AcquisitionStatus.values:
        raise ValidationError({"acquisition": "Invalid acquisition status."}, code="invalid")
    warnings = _string_list(source.get("warnings"), 100, 500)
    links = _link_list(source.get("links"), 200)
    if prepared_assets is None:
        prepared_assets = asset_files.prepare(source.get("assets") or [])
    caller_job = job  # the locked row below is a separate instance

    with transaction.atomic():
        job = Job.objects.select_for_update().get(pk=job.pk)
        user = job.capture.user
        if not user.is_active:
            raise PermissionDenied("Account is disabled.")
        if not can_write(user, job.collection):
            if Contribution.objects.filter(job=job).exists():
                # Committed work stays where it is; never move it on fallback.
                raise PermissionDenied("Collection access was lost for a committed contribution.")
            job.collection = personal_collection(user)
            warnings.append("Selected collection is unavailable; results saved to your Personal collection.")
        canonical = publication.link_key(url)
        # A removal of any recognized identity holds: a redirect, or the
        # legacy all-lowercase form of either URL, must not re-add it.
        tombstoned = publication.tombstoned(
            job.collection_id, user.id,
            *publication.link_keys(url), *publication.link_keys(job.url))
        metadata = source.get("metadata") if isinstance(source.get("metadata"), dict) else {}

        job.final_url = url  # the resolved URL this acquisition actually read
        job.acquisition = status
        job.error = ""
        job.source = {
            "url": url,
            "original_url": _str(source.get("original_url")) or job.url,
            "title": _str(source.get("title"))[:500],
            "desc": _str(source.get("desc"))[:2000],
            "text": _str(source.get("text"))[:50000],
            "links": links,
            "metadata": metadata,
            "acquisition": status,
            "warnings": warnings,
            "assets": [
                {
                    "path": a["path"],  # relative to DATA_DIR only; no absolute paths stored
                    "kind": a["kind"],
                    "content_type": a["content_type"],
                    "position": a["position"],
                    "size": a["size"],
                    "sha256": a["sha256"],
                }
                for a in prepared_assets
            ],
        }
        Asset.objects.filter(job=job).delete()
        Asset.objects.bulk_create(
            [
                Asset(
                    job=job,
                    collection=job.collection,  # snapshot authorization
                    path=a["path"],
                    kind=a["kind"],
                    content_type=a["content_type"],
                    size=a["size"],
                    sha256=a["sha256"],
                    position=a["position"],
                )
                for a in prepared_assets
            ]
        )
        if tombstoned:
            warnings.append("URL was removed from this collection; not re-adding it.")
        else:
            # Acquisition never classifies; findings do. Contribute tags and
            # categories only when present: an empty list in the merge would
            # wipe the categories a good earlier interpretation published.
            data = {
                "title": _str(source.get("title"))[:TITLE_MAX],
                "desc": _str(source.get("desc"))[:DESC_MAX],
                "text": _str(source.get("text"))[:TEXT_MAX],
                "sources": links,
            }
            for field in ("tags", "categories"):
                values = _string_list(metadata.get(field), TAGS_MAX, TAG_MAX)
                if values:
                    data[field] = values
            publication.contribute_link(
                collection=job.collection,
                user=user,
                capture=job.capture,
                job=job,
                key=canonical,
                data=data,
                # An error or blocked acquisition carries no content: an
                # existing contribution keeps its data and job.
                keep_existing=status in ("error", "blocked"),
                blank_protect=True,
            )
        job.warnings = list(dict.fromkeys(list(job.warnings or []) + warnings))[:100]
        job.save()
    caller_job.refresh_from_db()


def store_transcript(job, text):
    """Persist a local transcript of a caption-less video: append it to the
    source text, mark captions "local-asr" (dropping the failed-attempt
    marker), drop the no-captions warning and stale transcription warnings
    (store_source unions job warnings across runs), and refresh the capture
    contribution's text. Never moves or creates a contribution; a removed
    (tombstoned) entry stays removed."""
    text = _str(text)
    caller_job = job  # the locked row below is a separate instance

    def stale(warning):
        return warning == acquisition.NO_CAPTIONS_WARNING or (
            isinstance(warning, str) and warning.startswith(transcription.WARNING_PREFIX))

    with transaction.atomic():
        job = Job.objects.select_for_update().get(pk=job.pk)
        source = dict(job.source or {})
        prior = _str(source.get("text"))
        combined = (f"{prior}\n\n{text}" if prior else text)[:TEXT_MAX]
        metadata = source.get("metadata") if isinstance(source.get("metadata"), dict) else {}
        source["text"] = combined
        source["metadata"] = {**{k: v for k, v in metadata.items() if k != transcription.MARKER},
                              "captions": "local-asr"}
        source["warnings"] = [w for w in _stored_list(source.get("warnings")) if not stale(w)]
        job.source = source
        job.warnings = [w for w in _stored_list(job.warnings) if not stale(w)]
        job.save()
        if can_write(job.capture.user, job.collection):
            contribution = Contribution.objects.filter(
                job=job, origin="capture", entry__kind=Entry.Kind.LINK).first()
            if contribution is not None:
                contribution.data = {**(contribution.data or {}), "text": combined}
                contribution.save(update_fields=["data"])
    caller_job.refresh_from_db()


def screening_material(source):
    """Bounded public material shown to the findings screener."""
    source = source or {}
    return {"title": str(source.get("title") or "")[:500],
            "description": str(source.get("desc") or "")[:4000],
            "text": str(source.get("text") or "")[:12000]}


def screening_gate(material, findings):
    """TypeSafe findings screening. Returns (findings, withheld): withheld is
    the guardrail reason or None. Fail-open: a transport error appends a
    visible warning instead of blocking. This makes a network call (up to
    judgment.TIMEOUT): run it OUTSIDE any transaction so the SQLite write
    lock is never held across the request."""
    key = screening_key()
    if not judgment.available(key):
        return findings, None
    entries = list(dict.fromkeys(
        [e["url"] for e in findings.get("repos") or []]
        + [e["url"] for e in findings.get("links") or []]))
    entries = [u for u in entries if u.startswith(("http://", "https://"))][:judgment.ENTRIES_MAX]
    try:
        screen = judgment.screen_findings(
            {"material": material, "findings": findings, "entries": entries},
            api_key=key)
    except judgment.JudgmentError as exc:
        findings.setdefault("warnings", []).append(f"screening unavailable: {exc}"[:500])
        return findings, None
    if screen:
        if screen["danger"] >= judgment.WITHHOLD_DANGER:
            return findings, (
                "findings withheld: screening flagged dangerous installs or links")
        dropped = [u for u, p in screen["related"].items() if p < judgment.DROP_RELATED]
        if dropped:
            gone = set(dropped)
            findings["repos"] = [e for e in findings.get("repos") or []
                                 if e["url"] not in gone]
            findings["links"] = [e for e in findings.get("links") or []
                                 if e["url"] not in gone]
            findings.setdefault("warnings", []).append(
                f"screening dropped {len(dropped)} unrelated entr"
                f"{'y' if len(dropped) == 1 else 'ies'}")
    return findings, None


def store_findings(job, findings, screen=True):
    """Atomically publish validated findings and job completion. Called only
    on successful interpretation; a failing reprocess never touches the last
    good findings (the worker marks blocked/error itself). Callers that
    pre-screened outside their own transaction (import) pass screen=False."""
    validated = _validate_findings(job, findings)
    caller_job = job  # the locked row below is a separate instance

    # Optional TypeSafe screening gate: fail-open, before the atomic block so
    # a withhold never leaves partial writes and the request never holds the
    # SQLite write lock.
    if screen:
        validated, withheld = screening_gate(screening_material(job.source), validated)
        if withheld:
            raise GuardrailBlocked(withheld)

    with transaction.atomic():
        job = Job.objects.select_for_update().get(pk=job.pk)
        user = job.capture.user
        if not user.is_active:
            raise PermissionDenied("Account is disabled.")
        if not can_write(user, job.collection):
            # Access lost after acquisition: keep the last good findings, do
            # not write into a collection the user can no longer write.
            job.mark_blocked(
                error="Collection access was lost; previous findings were kept.",
                interpretation=Job.InterpretationStatus.BLOCKED)
            caller_job.refresh_from_db()
            return False
        # Same identity store_source published under: a redirect, or the
        # legacy all-lowercase form of either URL, must not re-attach.
        canonical = publication.link_key((job.source or {}).get("url") or job.url)
        warnings = list(job.warnings or [])
        if publication.tombstoned(
                job.collection_id, user.id,
                *publication.link_keys(canonical), *publication.link_keys(job.url)):
            warnings.append("URL was removed from this collection; findings were not attached.")
        else:
            data = {
                "findings": validated,
                "interpreted_at": timezone.now().isoformat(),
                "categories": validated["categories"],
            }
            source = job.source or {}
            if (source.get("metadata") or {}).get("captions") == "local-asr":
                # store_transcript skips the contribution while access is
                # lost; a later run (Retry) skips transcription, so publish
                # the saved transcript here once access is back.
                data["text"] = _str(source.get("text"))[:TEXT_MAX]
            publication.contribute_link(
                collection=job.collection,
                user=user,
                capture=job.capture,
                job=job,
                key=canonical,
                data=data,
            )
            for prompt in validated["prompts"]:
                publication.publish_prompt(
                    collection=job.collection,
                    user=user,
                    text=prompt,
                    data={"text": prompt, "source_url": job.url},
                    origin="capture",
                    capture=job.capture,
                    job=job,
                )
        job.findings = validated
        job.mark_done(warnings=list(dict.fromkeys(warnings + validated["warnings"]))[:100])
    caller_job.refresh_from_db()
    return True


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------
def _replay(capture, request_hash):
    if capture.request_hash != request_hash:
        raise ValidationError(
            "This client request ID was already used for different content.",
            code="conflict",
        )
    return capture, False


def _requested_uuid(value):
    if value in (None, ""):
        return None
    try:
        return uuid.UUID(str(value))
    except (TypeError, ValueError):
        raise ValidationError({"collection_id": "collection_id must be a UUID."}, code="invalid")


def _extract_urls(text):
    candidates = []
    for match in URL_PATTERN.findall(text):
        candidate = match.rstrip(".,;:!?]}\"'")
        trailing = len(candidate) - len(candidate.rstrip(")"))
        if trailing:
            balance = 0
            for char in candidate[:-trailing]:
                if char == "(":
                    balance += 1
                elif char == ")" and balance:
                    balance -= 1
            if trailing > balance:
                candidate = candidate[:-(trailing - balance)]
        candidates.append(candidate)
    validated = []
    for url in candidates:
        if (not url or len(url) > lib.MAX_URL_LENGTH
                or lib.has_controls(url)):
            raise ValidationError({"text": "A URL in the text is malformed or too long."}, code="invalid")
        try:
            parts = urlsplit(url)
        except ValueError:
            # A bracketed host ("https://[evil/path") raises bare
            # ValueError; intake answers the same 400, never a 500.
            raise ValidationError({"text": "A URL in the text is malformed or too long."}, code="invalid")
        if parts.scheme not in ("http", "https") or not parts.netloc:
            raise ValidationError({"text": "Text must contain at least one valid http(s) URL."}, code="invalid")
        validated.append(url)
    if not validated:
        raise ValidationError({"text": "Text must contain at least one valid http(s) URL."}, code="invalid")
    if len(validated) > MAX_URLS:
        raise ValidationError({"text": f"Text contains more than {MAX_URLS} URLs."}, code="invalid")
    return validated


def _require_url(url):
    try:
        parts = urlsplit(url)
    except ValueError:
        raise ValidationError({"url": "Invalid URL."}, code="invalid")
    if (parts.scheme not in ("http", "https") or not parts.netloc
            or len(url) > lib.MAX_URL_LENGTH or lib.has_controls(url)):
        raise ValidationError({"url": "Invalid http(s) URL."}, code="invalid")


def _link_list(value, limit):
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValidationError({"links": "Expected a list."}, code="invalid")
    links = []
    for item in value[:limit]:
        if isinstance(item, dict):
            url = _str(item.get("url"))
            _require_url(url)
            links.append({"url": url, "title": _str(item.get("title"))[:500]})
        elif isinstance(item, str):
            _require_url(item)
            links.append({"url": item, "title": ""})
        else:
            raise ValidationError({"links": "Expected URL objects."}, code="invalid")
    return links


def _string_list(value, limit, max_len):
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValidationError({"list": "Expected a list of strings."}, code="invalid")
    return [_str(v)[:max_len] for v in value[:limit] if _str(v)]


def _validate_findings(job, findings):
    if not isinstance(findings, dict):
        raise ValidationError({"findings": "Findings must be an object."}, code="invalid")
    source_url = _str(findings.get("source"))
    if source_url not in {job.url, job.final_url, *publication.link_keys(job.url)}:
        raise ValidationError({"source": "Findings do not match this job's source."}, code="invalid")
    return {
        "source": source_url,
        "summary": _str(findings.get("summary"))[:8000],
        "repos": _link_list(findings.get("repos"), 50),
        "prompts": _string_list(findings.get("prompts"), 100, 20000),
        "links": _link_list(findings.get("links"), 200),
        "categories": _string_list(findings.get("categories"), 100, 100),
        "installs": _string_list(findings.get("installs"), 50, 2000),
        "warnings": _string_list(findings.get("warnings"), 100, 500),
    }
