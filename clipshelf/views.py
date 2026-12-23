"""Public HTTP surface: authenticated JSON API over core services.

Every /api response is Cache-Control: no-store and authorization goes through
clipshelf.services (collection membership) — no direct global serialization.
Identity comes only from clipshelf.accounts.api_auth (framework session or
maintained allauth session token); proxy/forwarded headers are never read.
"""

import hashlib
import json
import os
import re
import secrets
import threading
import uuid as uuid_mod
from functools import wraps
from pathlib import Path

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.validators import validate_email
from django.db import connection, transaction
from django.db.models import Q
from django.http import (
    FileResponse,
    Http404,
    HttpResponse,
    JsonResponse,
)
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.http import require_GET, require_http_methods
from django.views.decorators.csrf import csrf_exempt, ensure_csrf_cookie
from django.views.static import serve as _static_serve

from allauth.account.models import EmailAddress

# The public allauth ratelimit wrapper cannot take an explicit limit config;
# the internal consume (same machinery as admin reauthentication) can.
from allauth.core.internal import ratelimit

from clipshelf.api import ApiError, json_body, json_error, vmessage
from clipshelf import (
    accounts, acquisition, asset_files, follows, imports, interpretation, services,
)
from clipshelf.models import (
    Asset,
    Capture,
    Collection,
    CollectionInvitation,
    Contribution,
    Entry,
    FollowedSource,
    ImportRecord,
    Job,
    Membership,
    User,
)

DEFAULT_PAGE = 50
MAX_PAGE = 500
MAX_NAME_LEN = 200
MAX_ROSTER = 500                 # member rows the detail endpoint returns
MAX_IMPORT_DEPTH = 12
MAX_IMPORT_RECEIPT_URLS = 20
FEED_DEFAULT_LIMIT = 100
FEED_MAX_LIMIT = 500
FEED_SCAN_MAX = 5000             # newest entries the feed scan reads
STAGING_SUBDIR = "staging"
_STATIC_DIR = Path(__file__).resolve().parent / "static"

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
_INERT_TYPES = {"text/html", "application/xhtml+xml", "application/xml", "text/xml"}





def api(view):
    # accounts.api_csrf is the central conditional-CSRF entry: browser
    # mutations re-run the real CSRF check; requests presenting a session
    # token are exempt only because api_auth still has to validate that token
    # (an invalid header never falls back to the cookie session).
    protected = accounts.api_csrf(view)

    @csrf_exempt
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        return accounts.api_guard(
            request, lambda user, session: protected(request, *args, **kwargs)
        )

    return wrapper


def _uuid_or_400(value, field):
    if not value:
        raise ApiError(400, detail=f"{field} required")
    try:
        return uuid_mod.UUID(str(value))
    except (ValueError, AttributeError):
        raise ApiError(400, detail=f"{field} must be a UUID")


def _data_root():
    return os.path.realpath(settings.DATA_DIR)


def _accessible_map(user):
    return {str(c.id): c for c in services.accessible_collections(user)}


def _accessible_collection(user, collection_id):
    col = _accessible_map(user).get(str(collection_id))
    if col is None:
        raise Http404("collection not accessible")
    return col


def _collection_json(collection, user):
    return {
        "id": str(collection.id),
        "name": collection.name,
        "kind": collection.kind,
        "owner_id": str(collection.owner_id),
        "can_manage": collection.owner_id == user.id,
    }


def _me_payload(user):
    settings_row = services.get_settings()
    return {
        "instance_id": str(settings_row.instance_id),
        "user": {
            "id": str(user.id),
            "email": user.email,
            "is_app_admin": bool(user.is_app_admin),
        },
        "default_collection_id": (
            str(services.destination_for(user, None)[0].id)
            if user.default_collection_id
            else None
        ),
        "collections": [
            _collection_json(c, user) for c in services.accessible_collections(user)
        ],
        "llm_configured": settings_row.llm_configured,
    }


def _job_json(job, user=None):
    return {
        "id": str(job.id),
        "url": job.url,
        "final_url": job.final_url,
        "state": job.state,
        "acquisition": job.acquisition,
        "interpretation": job.interpretation,
        # Rows written before the write-side cap can hold repeats; the reader
        # shows each distinct warning once.
        "warnings": list(dict.fromkeys(job.warnings or [])),
        "error": job.error,
        "attempts": job.attempts,
        "tokens": {"prompt": job.prompt_tokens, "completion": job.completion_tokens},
        # Authoritative policy booleans (models.Job): the browser renders
        # activity/error/retry decisions from these instead of re-deriving
        # state rules; colors and labels stay presentation.
        "active": job.active,
        "needs_attention": job.needs_attention,
        "terminal": job.terminal,
        "can_retry": job.can_retry and (
            user is None or job.capture.user_id == user.id
        ),
        "guardrail": job.guardrail,
        "screening_warnings": job.screening_warnings,
    }


def _capture_json(capture, settings_row=None):
    return {
        "id": str(capture.id),
        "receipt": services.receipt(capture, settings_row),
        "text": capture.raw_text[:500],
        "jobs": [_job_json(j) for j in capture.jobs.all()],
    }


def _safe_name(path):
    name = os.path.basename(str(path).replace("\\", "/"))
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", name).strip("._") or "asset"
    return cleaned[:120]


# --- shell, health, static -------------------------------------------------


@ensure_csrf_cookie
def shell(request):
    if not request.user.is_authenticated:
        return redirect(reverse("account_login"))
    response = render(request, "clipshelf/index.html")
    response["Cache-Control"] = "no-store"
    return response


def bad_request(request, exception=None):
    """handler400: SuspiciousOperation (malformed fields/body) escaping a view."""
    if request.path.startswith("/api/"):
        # /api contract: no-store even on errors (admin bodies are sensitive).
        response = json_error(400, detail="malformed request")
        response["Cache-Control"] = "no-store"
        return response
    return HttpResponse("bad request", status=400, content_type="text/plain")


def not_found(request, exception=None):
    if request.path.startswith("/api/"):
        return json_error(404, detail="no such resource")
    return HttpResponse("not found", status=404, content_type="text/plain")



def server_error(request):
    if request.path.startswith("/api/"):
        return json_error(500, detail="internal server error")
    return HttpResponse("server error", status=500, content_type="text/plain")


def healthz(request):
    try:
        with connection.cursor() as cur:
            cur.execute("SELECT 1")
        services.get_settings()
    except Exception:
        return JsonResponse({"ok": False, "database": False}, status=503)
    return JsonResponse({"ok": True, "database": True})


def static_asset(request, path):
    # The app's own static directory is served straight from the package —
    # never DATA_DIR/media; retained source bytes go through the authorized
    # /api/assets endpoint only. No collectstatic step: this is the source of
    # truth in every mode, so dev and production serve identical bytes.
    # no-cache = store but revalidate: upgrades propagate without hard
    # reloads, and unchanged files still 304.
    response = _static_serve(request, path, document_root=_STATIC_DIR)
    response["Cache-Control"] = "no-cache"
    return response


# --- identity, settings, collections ----------------------------------------


@api
@require_GET
def api_me(request):
    return JsonResponse(_me_payload(request.user))


@require_GET
def api_instance(request):
    """Unauthenticated, public instance disclosure. The Android client probes
    a candidate endpoint here before it adopts it (Api.adoptCandidate) and
    refuses a candidate that reports a different instance_id. The id is public,
    so a match is not proof of origin: the client never sends its enrolled
    session token to the candidate and instead signs in there afresh with the
    account password, so only that fresh login's token is used there."""
    response = JsonResponse({"instance_id": str(services.get_settings().instance_id)})
    response["Cache-Control"] = "no-store"
    return response


@api
@require_http_methods(["GET", "POST"])
def api_collections(request):
    user = request.user
    if request.method == "GET":
        return JsonResponse(
            {
                "collections": [
                    _collection_json(c, user)
                    for c in services.accessible_collections(user)
                ]
            }
        )
    body = json_body(request)
    name = str(body.get("name") or "").strip()
    if not name or len(name) > MAX_NAME_LEN:
        raise ApiError(400, detail="name must be 1-200 characters")
    collection = Collection.objects.create(name=name, kind="shared", owner=user)
    return JsonResponse({"collection": _collection_json(collection, user)}, status=201)


@api
@require_GET
def api_collection_detail(request, collection_id):
    user = request.user
    collection = _accessible_collection(user, collection_id)
    owner = collection.owner
    roster = [{"id": str(owner.id), "email": owner.email, "is_owner": True}]
    roster += [
        {"id": str(m.user_id), "email": m.user.email, "is_owner": False}
        for m in Membership.objects.filter(collection=collection)
        .exclude(user_id=collection.owner_id)
        .select_related("user")
        .order_by("created_at")
    ]
    payload = {"collection": _collection_json(collection, user)}
    if collection.owner_id == user.id:
        # The roster is owner-only data: membership is by invited email, so
        # exposing it to members would publish addresses the caller never
        # met. The owner's list is capped; member_count and
        # members_truncated report the true size, so the cap never hides a
        # member silently.
        payload["members"] = roster[:MAX_ROSTER]
        payload["member_count"] = len(roster)
        payload["members_truncated"] = len(roster) > MAX_ROSTER
    else:
        payload["members"] = [
            {"id": str(user.id), "email": user.email, "is_owner": False}
        ]
        payload["member_count"] = 1
        payload["members_truncated"] = False
    return JsonResponse(payload)


@api
@require_http_methods(["POST"])
def api_collection_members(request, collection_id):
    """Owner invites a member by email; membership materializes on redemption.

    The request path is identical for every well-formed address: one
    owner-keyed throttle check, one supersede-and-insert write, then the same
    uniform 202 (the ACCOUNT_PREVENT_ENUMERATION posture extends to
    collection membership). Whether an invitable account exists, and whether
    mail goes out, is decided later in the delivery job — off the response
    path — so neither the body nor the timing of a probe separates any
    outcome. The throttle budget belongs to the caller, never to the
    probed address, so a probe cannot move address-specific state.
    """
    user = request.user
    collection = _accessible_collection(user, collection_id)
    if collection.kind != "shared":
        raise ApiError(403, detail="personal collections have no members")
    if collection.owner_id != user.id:
        raise ApiError(403, detail="only the owner manages members")
    body = json_body(request)
    email = str(body.get("email") or "").strip().lower()
    try:
        validate_email(email)
    except ValidationError:
        raise ApiError(400, detail="a valid email address is required")
    answer = JsonResponse(
        {"invitation": {"email": email, "collection_id": str(collection.id)}},
        status=202,
    )
    # The public allauth wrapper reads limits only from allauth's own setting
    # for known actions; the internal consume takes the limit explicitly and
    # is the same machinery admin reauthentication already runs on.
    allowed = ratelimit.consume(
        request,
        app="clipshelf",
        action="collection_invite",
        config={
            "collection_invite": getattr(
                settings, "CLIPSHELF_COLLECTION_INVITE_RATE", "20/h/user"
            )
        },
        user=user,
    )
    if allowed is None:  # over budget: same 202, no write, no mail
        return answer
    with transaction.atomic():
        # Every valid address gets the identical write, so the fsync commit
        # stays out of the timing signal; the row merely expires if no
        # account can ever accept it. Superseding older rows is the delivery
        # job's call, made only when it actually mails.
        token = secrets.token_urlsafe(32)
        CollectionInvitation.objects.create(
            collection=collection,
            email=email,
            token_hash=accounts.invitation_token_hash(token),
            created_by=user,
            expires_at=timezone.now() + accounts.INVITATION_TTL,
        )
    accounts.queue_collection_invitation_mail(
        request, email, token, collection.id, collection.name, user
    )
    return answer


@api
@require_http_methods(["DELETE"])
def api_collection_invitations(request, collection_id):
    """Owner revokes the outstanding invitations for one address.

    Every live, unaccepted token for (collection, email) expires, so mailed
    links stop admitting and queued delivery jobs find a dead row and send
    nothing. The answer is the same whether or not a live invitation
    existed: revocation is never an account-existence oracle.
    """
    user = request.user
    collection = _accessible_collection(user, collection_id)
    if collection.kind != "shared":
        raise ApiError(403, detail="personal collections have no members")
    if collection.owner_id != user.id:
        raise ApiError(403, detail="only the owner manages members")
    body = json_body(request)
    email = str(body.get("email") or "").strip().lower()
    try:
        validate_email(email)
    except ValidationError:
        raise ApiError(400, detail="a valid email address is required")
    CollectionInvitation.objects.filter(
        collection=collection,
        email__iexact=email,
        accepted_by__isnull=True,
        expires_at__gt=timezone.now(),
    ).update(expires_at=timezone.now())
    return JsonResponse(
        {"revoked": {"email": email, "collection_id": str(collection.id)}}
    )


@api
@require_http_methods(["DELETE"])
def api_collection_member(request, collection_id, user_id):
    user = request.user
    collection = _accessible_collection(user, collection_id)
    if collection.kind != "shared":
        raise ApiError(403, detail="personal collections have no members")
    if collection.owner_id != user.id:
        raise ApiError(403, detail="only the owner manages members")
    if str(user_id) == str(collection.owner_id):
        raise ApiError(400, detail="ownership transfers, never member removal")
    membership = Membership.objects.filter(collection=collection, user_id=user_id).first()
    if membership is None:
        raise Http404("not a member")
    with transaction.atomic():
        membership.delete()
        # Revocation stops the pause churn immediately: the removed member's
        # pending jobs for this collection block in the same request instead
        # of claim/deferring until the attempt budget runs out. Jobs already
        # blocked on the missing-LLM marker block too: the worker claims
        # exactly that marker once an LLM exists, so leaving them here would
        # resume the same churn later.
        paused = (
            Job.objects.filter(
                Q(state__in=("queued", "retry"))
                | Q(state="blocked", error=Job.CONFIG_ERROR),
                capture__user_id=user_id,
                collection=collection,
            )
            .select_for_update()
        )
        for job in paused:
            job.mark_blocked(error="collection access revoked")
        # Removal expires links for primary or verified addresses: the member
        # can make any verified address primary and redeem an old link.
        # Unverified secondary claims do not prove mailbox control.
        removed_emails = {
            address.lower()
            for address in EmailAddress.objects.filter(user_id=membership.user_id)
            .exclude(verified=False, primary=False)
            .values_list("email", flat=True)
        }
        removed_emails.update(
            address.lower()
            for address in User.objects.filter(pk=membership.user_id).values_list(
                "email", flat=True
            )
            if address
        )
        for removed_email in removed_emails:
            CollectionInvitation.objects.filter(
                collection=collection,
                email__iexact=removed_email,
                accepted_by__isnull=True,
                expires_at__gt=timezone.now(),
            ).update(expires_at=timezone.now())
        # A link mailed to the account counts even when its address left the
        # account before removal: the member can add the address again later
        # and redeem the old link.
        CollectionInvitation.objects.filter(
            collection=collection,
            mailed_to_id=membership.user_id,
            accepted_by__isnull=True,
            expires_at__gt=timezone.now(),
        ).update(expires_at=timezone.now())
    return JsonResponse({"removed": True})


@api
@require_http_methods(["POST"])
def api_settings(request):
    user = request.user
    body = json_body(request)
    collection = _accessible_collection(user, body.get("default_collection_id"))
    if not services.can_write(user, collection):
        raise ApiError(403, detail="destination is not writable")
    user.default_collection = collection
    user.save(update_fields=["default_collection"])
    return JsonResponse(_me_payload(user))


# --- library -----------------------------------------------------------------


def _entry_or_404(user, entry_id):
    try:
        entry = Entry.objects.select_related("collection").get(id=entry_id)
    except (Entry.DoesNotExist, ValueError, ValidationError):
        raise Http404("no such entry")
    if not services.accessible_collections(user).filter(id=entry.collection_id).exists():
        raise Http404("no such entry")
    return entry


def _entry_filters(entries, params):
    q = params.get("q", "").strip().lower()
    cat = params.get("cat", "").strip().lower()
    tag = params.get("tag", "").strip().lower()
    for item in entries:
        if q:
            hay = " ".join(
                str(item.get(f) or "") for f in ("title", "desc", "summary", "text", "url")
            ).lower()
            if q not in hay:
                continue
        categories = [str(category).lower() for category in (item.get("cat") or [])]
        if cat and cat not in categories and not (cat == "other" and not categories):
            continue
        if tag and tag not in [str(t).lower() for t in (item.get("tags") or [])]:
            continue
        yield item


@api
@require_GET
def api_entries(request):
    user = request.user
    accessible = list(services.accessible_collections(user))
    if not accessible:
        return JsonResponse({"entries": [], "count": 0})
    qs = Entry.objects.filter(collection__in=accessible)
    kind = request.GET.get("kind")
    if kind:
        if kind not in ("link", "prompt"):
            raise ApiError(400, detail="kind must be link or prompt")
        qs = qs.filter(kind=kind)
    collection_id = request.GET.get("collection_id")
    if collection_id:
        collection = _accessible_collection(user, collection_id)
        qs = qs.filter(collection=collection)
    # ponytail: serialize-then-filter is O(collection) per request; fine at
    # personal-library scale, move filtering into core services if it grows.
    pairs = [
        (entry, services.serialize_entry(entry, user))
        for entry in qs.select_related("collection")
    ]
    sort = request.GET.get("sort", "new")
    if sort not in ("az", "new"):
        raise ApiError(400, detail="sort must be az or new")
    if sort == "az":
        # a prompt has no title or URL: its text is its name
        pairs.sort(key=lambda p: str(
            p[1].get("title") or p[1].get("url") or p[1].get("text") or "").lower())
    else:
        pairs.sort(key=lambda p: p[0].created_at, reverse=True)
    filtered = list(_entry_filters((item for _, item in pairs), request.GET))
    try:
        offset = max(0, int(request.GET.get("offset", "0")))
        limit = int(request.GET.get("limit", str(DEFAULT_PAGE)))
    except ValueError:
        raise ApiError(400, detail="offset and limit must be integers")
    if limit <= 0:
        raise ApiError(400, detail="limit must be positive")
    limit = min(limit, MAX_PAGE)
    # Category counts cover the whole filtered library, not just the returned
    # page: the client rail shows every category with its full count.
    cats = {}
    for item in filtered:
        # The category filter matches any label of an entry, so each label's
        # rail count must include the whole entry, not only its first label.
        for name in (item.get("cat") or ()) or ["Other"]:
            cats[name] = cats.get(name, 0) + 1
    return JsonResponse(
        {"entries": filtered[offset : offset + limit], "count": len(filtered), "cats": cats}
    )


@api
@require_http_methods(["GET", "DELETE"])
def api_entry(request, entry_id):
    user = request.user
    entry = _entry_or_404(user, entry_id)
    if request.method == "DELETE":
        services.remove_entry(user, entry)
        return JsonResponse({"removed": True})
    job_ids = entry.contributions.exclude(job=None).values_list("job_id", flat=True)
    jobs = list(Job.objects.filter(id__in=list(job_ids)).select_related("capture"))
    assets = Asset.objects.filter(collection=entry.collection, job__in=jobs).order_by(
        "position", "id"
    )
    return JsonResponse(
        {
            "entry": services.serialize_entry(entry, user),
            "assets": [
                {
                    "id": str(a.id),
                    "url": f"/api/assets/{a.id}",
                    "kind": a.kind,
                    "content_type": a.content_type,
                    "name": _safe_name(a.path),
                }
                for a in assets
            ],
            "jobs": [_job_json(j, user) for j in jobs],
        }
    )


@api
@require_GET
def api_asset(request, asset_id):
    user = request.user
    try:
        asset = Asset.objects.get(id=asset_id)
    except (Asset.DoesNotExist, ValueError, ValidationError):
        raise Http404("no such asset")
    # Membership plus a remaining contribution in the snapshot collection
    # referencing this job — a hash/path alone is never a credential.
    if not services.accessible_collections(user).filter(id=asset.collection_id).exists():
        raise Http404("no such asset")
    if not Contribution.objects.filter(
        entry__collection_id=asset.collection_id, job_id=asset.job_id
    ).exists():
        raise Http404("no such asset")
    root = _data_root()
    try:
        full = asset_files.resolve_path(asset.path, root)
    except ValidationError:
        # Invalid, escaped or non-relative-safe stored path: indistinguishable
        # from missing, never a 500 or a leak.
        raise Http404("no such asset")
    if not full.is_file():
        raise Http404("no such asset")
    content_type = (asset.content_type or "application/octet-stream").split(";")[0].strip().lower()
    if content_type in _INERT_TYPES:
        # Retained source pages render as inert text, never executable same-origin.
        content_type = "text/plain; charset=utf-8"
    response = FileResponse(open(full, "rb"), content_type=content_type)
    response["Content-Disposition"] = f'inline; filename="{_safe_name(asset.path)}"'
    response["X-Content-Type-Options"] = "nosniff"
    response["Content-Security-Policy"] = "sandbox"
    return response


# --- captures, inbox, retry ---------------------------------------------------


def _check_identity(body, user):
    instance_id = body.get("instance_id")
    if not instance_id:
        raise ApiError(400, detail="instance_id required")
    if str(instance_id) != str(services.get_settings().instance_id):
        raise ApiError(409, detail="unknown server instance")
    user_id = body.get("user_id")
    if user_id is not None and str(user_id) != str(user.id):
        raise ApiError(409, detail="client identity does not match account")


@api
@require_http_methods(["GET", "POST"])
def api_captures(request):
    user = request.user
    if request.method == "GET":
        try:
            offset = max(0, int(request.GET.get("offset", "0")))
            limit = int(request.GET.get("limit", str(DEFAULT_PAGE)))
        except ValueError:
            raise ApiError(400, detail="offset and limit must be integers")
        if limit <= 0:
            raise ApiError(400, detail="limit must be positive")
        limit = min(limit, MAX_PAGE)
        captures = (
            Capture.objects.filter(user=user)
            .order_by("-received_at")
            .prefetch_related("jobs")
        )
        collection_id = request.GET.get("collection_id")
        if collection_id:
            collection = _accessible_collection(user, collection_id)
            captures = captures.filter(collection=collection)
        # One settings row read per request, not one per capture.
        settings_row = services.get_settings()
        return JsonResponse({
            "captures": [
                _capture_json(c, settings_row)
                for c in captures[offset : offset + limit]
            ],
            "count": captures.count(),
        })

    body = json_body(request)
    request_id = _uuid_or_400(body.get("client_request_id"), "client_request_id")
    _check_identity(body, user)
    collection_id = body.get("collection_id") or None
    try:
        # services.accept_capture is the sole text/URL policy authority; its
        # intake (services.capture_replay) runs before the budget. Every new
        # capture creates a Job the worker bills to the operator's LLM key,
        # so each create spends one per-user budget; same machinery as the
        # invite and tag-suggestion budgets. A resend of an accepted request
        # replays the existing capture and spends nothing: the Android
        # outbox retries a timed-out POST with the same client_request_id,
        # and that retry must not drive the replay against the budget into
        # a 429.
        replay = services.capture_replay(user, request_id, body.get("text"))
        if replay is None:
            allowed = ratelimit.consume(
                request,
                app="clipshelf",
                action="capture",
                config={"capture": getattr(
                    settings, "CLIPSHELF_CAPTURE_RATE", "30/h/user")},
                user=user,
            )
            if not allowed:
                raise ApiError(429, detail="too many captures; try again soon")
        capture, created = services.accept_capture(
            user,
            str(request_id),
            body.get("text"),
            collection_id,
        )
    except ValidationError as exc:
        if getattr(exc, "code", None) == "oversized":
            raise ApiError(413, detail=vmessage(exc))
        if getattr(exc, "code", None) == "job_budget":
            raise ApiError(429, detail=vmessage(exc))
        raise
    except PermissionDenied:
        raise ApiError(403, detail="destination not available")
    return JsonResponse({"receipt": services.receipt(capture)}, status=201 if created else 200)


@api
@require_http_methods(["POST"])
def api_job_retry(request, job_id):
    user = request.user
    job = (
        Job.objects.select_related("capture", "collection")
        .filter(id=job_id)
        .first()
    )
    if job is None or job.capture.user_id != user.id:
        raise Http404("no such job")
    if not services.accessible_collections(user).filter(id=job.collection_id).exists():
        raise Http404("no such job")
    # A requeue can cost another attempt budget of model calls on the
    # operator's key, so each press spends the same kind of per-user
    # budget as a capture POST, before the eligibility check.
    allowed = ratelimit.consume(
        request,
        app="clipshelf",
        action="job_retry",
        config={"job_retry": getattr(
            settings, "CLIPSHELF_JOB_RETRY_RATE", "20/h/user")},
        user=user,
    )
    if not allowed:
        raise ApiError(429, detail="too many retries; try again soon")
    # Atomic conditional requeue: a job that became queued/running between the
    # eligibility projection and this write is refused, never double-queued.
    with transaction.atomic():
        current = Job.objects.select_for_update().get(pk=job.pk)
        # A done or blocked-ordinary job sits outside services.pending_jobs,
        # so its requeue adds one row to the shared FIFO: it spends the same
        # per-user bound as a capture admission, before the eligibility
        # check. Blocked CONFIG_ERROR jobs already hold the bound (the
        # worker re-claims them), and queued/running/retry jobs refuse
        # below, so neither spends again.
        if not services.pending_jobs(user).filter(id=current.pk).exists():
            try:
                services.ensure_job_budget(user, 1)
            except ValidationError as exc:
                if getattr(exc, "code", None) == "job_budget":
                    raise ApiError(429, detail=vmessage(exc))
                raise
        # Requeue only: retained source/findings stay until the worker replaces
        # them; attempts/backoff history is untouched.
        try:
            current.requeue()
        except ValueError:
            raise ApiError(409, detail="job is already queued or running")
    return JsonResponse({"job": _job_json(current)})


# --- browser tiktok.json import ------------------------------------------------


def _scan_import_keys(node, depth=0):
    if depth > MAX_IMPORT_DEPTH:
        raise ApiError(400, detail="export nesting exceeds the supported depth")
    if isinstance(node, dict):
        for key, value in node.items():
            if str(key).lower() in _BANNED_IMPORT_KEYS:
                raise ApiError(400, detail=f"export must not contain {key!r}")
            _scan_import_keys(value, depth + 1)
    elif isinstance(node, list):
        for value in node:
            _scan_import_keys(value, depth + 1)


def _import_receipt(record):
    manifest = record.manifest or {}
    payload = {
        "id": str(record.id),
        "status": manifest.get("status", ImportRecord.Status.PENDING),
    }
    # Only an errored record exposes an error, and only a finished record
    # exposes refusals from its own result.
    if payload["status"] == ImportRecord.Status.ERROR:
        payload["error"] = str(manifest.get("error") or "import failed")[:300]
    elif payload["status"] == ImportRecord.Status.DONE:
        result = manifest.get("result") or {}
        result_manifest = result.get("manifest") or {}
        count = (result_manifest.get("counts") or {}).get("refused")
        urls = result_manifest.get("refused")
        if type(count) is int and count > 0 and isinstance(urls, list):
            payload["refusals"] = {
                "count": count,
                "urls": [url[:imports.MAX_REFUSED_URL_LENGTH]
                         for url in urls[:MAX_IMPORT_RECEIPT_URLS]
                         if isinstance(url, str)],
            }
    return {"import": payload}


def _import_replay(record, spooled):
    """Same-digest retry: discard the re-spooled copy and replay the receipt."""
    os.remove(spooled)
    return JsonResponse(_import_receipt(record))


@api
@require_GET
def api_import_status(request, import_id):
    record = ImportRecord.objects.filter(id=import_id, user=request.user).first()
    if record is None:
        raise Http404("no such import")
    return JsonResponse(_import_receipt(record))


@api
@require_http_methods(["POST"])
@accounts.api_multipart
def api_import(request):
    user = request.user
    upload = request.FILES.get("file")
    if upload is None:
        raise ApiError(400, detail="multipart file required")
    max_bytes = settings.CLIPSHELF_MAX_IMPORT_BYTES
    if upload.size and upload.size > max_bytes:
        raise ApiError(413, detail="import exceeds the configured ceiling")
    body = request.POST
    request_id = _uuid_or_400(body.get("client_request_id"), "client_request_id")
    _check_identity(body, user)
    collection = _accessible_collection(user, body.get("collection_id"))
    if not services.can_write(user, collection):
        raise ApiError(403, detail="destination not writable")

    root = _data_root()
    staging = os.path.join(root, STAGING_SUBDIR)
    os.makedirs(staging, exist_ok=True)
    rel_path = f"{STAGING_SUBDIR}/import-{uuid_mod.uuid4().hex}.json"
    spooled = os.path.join(root, rel_path)
    digest = hashlib.sha256()
    written = 0
    try:
        with open(spooled, "wb") as out:
            for chunk in upload.chunks():
                written += len(chunk)
                if written > max_bytes:
                    raise ApiError(413, detail="import exceeds the configured ceiling")
                digest.update(chunk)
                out.write(chunk)

        # Upload retry identity is the file digest, not the request id alone;
        # every previously accepted request id is durably bound to its record.
        existing = services.import_for_request(
            user, request_id, digest.hexdigest(), collection
        )
        requeue = (
            existing is not None
            and (existing.manifest or {}).get("status") == ImportRecord.Status.ERROR
        )
        if existing is not None and not requeue:
            return _import_replay(existing, spooled)

        # New work only: a first admission or an errored record's re-run
        # queues one job per URL-only item the worker interprets on the
        # operator's LLM key, so it spends the per-user budget here, after
        # the digest replay above. A resend of an accepted import replays
        # without spending, so the outbox retry of a timed-out upload
        # cannot drive the replay into a 429. A refused upload must not
        # leave its spool behind; the handler below unlinks it.
        allowed = ratelimit.consume(
            request,
            app="clipshelf",
            action="import",
            config={"import": getattr(
                settings, "CLIPSHELF_IMPORT_RATE", "10/h/user")},
            user=user,
        )
        if not allowed:
            raise ApiError(429, detail="too many imports; try again soon")

        # Retained spool JSON accumulates per user; refuse an upload that
        # would push that user's spools past the quota. It runs after the
        # replay return and the rate consume — a replay spends no budget and
        # grows no retention — and the except handler below unlinks the
        # transient spool, so a refusal retains no bytes.
        if not services.staging_quota_room(user, upload.size or 0):
            raise ApiError(429, detail=f"staging quota exceeded: retained import uploads pass CLIPSHELF_MAX_IMPORT_STAGING_BYTES ({settings.CLIPSHELF_MAX_IMPORT_STAGING_BYTES} bytes per user)")

        with open(spooled, "rb") as fh:
            imports.check_element_budget(fh)
            fh.seek(0)
            try:
                data = json.load(fh)
            except (ValueError, RecursionError):
                raise ApiError(400, detail="file is not valid JSON")
        # The engine's parser is the one shape authority: admission raises the
        # same rejections the worker would, and api_guard maps them to a 400
        # the uploader sees instead of a later failure with no entries.
        fmt, args = imports.parse_upload(data)
        _scan_import_keys(data)

        if requeue:
            # A re-run passes the same bound as a new record (new records
            # check inside admit_import): the errored run's jobs sit in the
            # pending count and its whole item count counts again, so a
            # giant errored import re-runs only after the backlog drains.
            try:
                services.ensure_job_budget(user, len(args["items"]))
            except ValidationError as exc:
                raise ApiError(429, detail=vmessage(exc))
            # An errored import no longer blocks its bytes: the validated
            # re-upload moves the record back to pending on this fresh spool
            # and the worker runs it again. The re-queue runs after the
            # checks above, so a 400 keeps the stored error intact instead
            # of leaving a pending record whose spool the error handler
            # unlinks. The replaced spool is unlinked here: the sweep only
            # reaches files a record names.
            old_staging = services.requeue_errored_import(existing, rel_path)
            if old_staging is None:
                # The record must replay: a concurrent retry re-queued it
                # or the worker moved it after the status read above (the
                # stale `existing` snapshot would answer the old error for
                # a queued import), or its crash budget is spent and the
                # stored error stands. Re-read and replay the live state.
                existing.refresh_from_db()
                return _import_replay(existing, spooled)
            old_path = (Path(root) / str(old_staging)).resolve()
            if (old_path.is_relative_to((Path(root) / STAGING_SUBDIR).resolve())
                    and old_path.is_file()):
                try:
                    os.remove(old_path)
                except OSError:
                    pass
            return JsonResponse(
                {"import": {"id": str(existing.id), "status": "pending"}}, status=201)

        record, created = services.admit_import(
            user, request_id, digest.hexdigest(), collection, rel_path, fmt,
            item_count=len(args["items"])
        )
        if not created:
            return _import_replay(record, spooled)
    except ValidationError as exc:
        # admit_import raises the pending-job bound past the parse checks;
        # every other shape stays a 400 through api_guard, as before.
        try:
            os.remove(spooled)
        except OSError:
            pass
        if getattr(exc, "code", None) == "job_budget":
            raise ApiError(429, detail=vmessage(exc))
        raise
    except Exception:
        try:
            os.remove(spooled)
        except OSError:
            pass
        raise
    return JsonResponse({"import": {"id": str(record.id), "status": "pending"}}, status=201)


# ------------------------------------------------------------- followed sources

@api
@require_http_methods(["GET", "POST"])
def api_follows(request):
    user = request.user
    if request.method == "GET":
        rows = FollowedSource.objects.filter(user=user).order_by("created_at")
        return JsonResponse({"follows": [follows.follow_json(f) for f in rows]})
    # A follow's first listing queues one capture per capped post, and an
    # unfollow drops the SeenPost ledger, so a delete-and-recreate loop
    # would re-queue the same posts; each create spends a per-user budget.
    allowed = ratelimit.consume(
        request,
        app="clipshelf",
        action="follow_create",
        config={"follow_create": getattr(
            settings, "CLIPSHELF_FOLLOW_RATE", "10/h/user")},
        user=user,
    )
    if not allowed:
        raise ApiError(429, detail="too many follows; try again soon")
    body = json_body(request)
    try:
        source = follows.create_follow(
            user, body.get("url"), body.get("tag"), bool(body.get("full")))
    except ValueError as exc:
        if str(exc) == follows.DUPLICATE:
            raise ApiError(409, detail=str(exc))
        raise ApiError(400, detail=str(exc))
    return JsonResponse({"follow": follows.follow_json(source)}, status=201)


# One tag suggestion runs a yt-dlp listing plus up to two LLM calls in a
# web thread; the gate keeps this process from running more than one at a
# time so parallel presses cannot hold every waitress thread.
_suggest_tags_gate = threading.BoundedSemaphore(1)


@api
@require_http_methods(["POST"])
def api_follow_suggest_tags(request):
    """Tag suggestions for the follow form; nothing is saved. Budgeted per
    user like collection_invite and capped at one run per process: the
    listing and LLM calls can hold a web thread for minutes, so an
    unprotected endpoint would let one account stall the whole app."""
    # The internal consume answers a truthy usage when allowed and None when
    # over budget; `not allowed` fails closed either way.
    allowed = ratelimit.consume(
        request,
        app="clipshelf",
        action="suggest_tags",
        config={"suggest_tags": getattr(
            settings, "CLIPSHELF_SUGGEST_TAGS_RATE", "3/m/user")},
        user=request.user,
    )
    if not allowed:
        raise ApiError(429, detail="too many tag suggestions; try again soon")
    body = json_body(request)
    if not _suggest_tags_gate.acquire(blocking=False):
        raise ApiError(429, detail="another tag suggestion is already running")
    try:
        try:  # the URL check is explicit, so only a bad profile URL is a 400
            follows.validate_profile_url(body.get("url"))
        except ValueError as exc:
            raise ApiError(400, detail=str(exc))
        try:
            tags = follows.suggest_tags(request.user, body.get("url"))
        except follows.LlmNotConfigured as exc:
            raise ApiError(503, detail=str(exc))
        except (acquisition.ListingError, interpretation.InterpretationError,
                interpretation.ConfigurationError) as exc:
            raise ApiError(502, detail=str(exc)[:300])
    finally:
        _suggest_tags_gate.release()
    return JsonResponse({"tags": tags})


@api
@require_http_methods(["DELETE", "POST"])
def api_follow_detail(request, follow_id):
    user = request.user
    source = FollowedSource.objects.filter(user=user, pk=follow_id).first()
    if source is None:  # another user's follow is not visible here either
        raise Http404("follow not found")
    if request.method == "DELETE":
        source.delete()  # SET_NULL keeps captured posts, jobs and entries
        return JsonResponse({"removed": True})
    body = json_body(request)
    enabled = body.get("enabled")
    if not isinstance(enabled, bool):
        raise ApiError(400, detail="enabled must be a boolean")
    source.enabled = enabled
    source.save(update_fields=["enabled"])
    return JsonResponse({"follow": follows.follow_json(source)})


@api
@require_GET
def api_feed(request):
    """Entries added since a timestamp across the user's accessible
    collections, newest first; the scan window is the newest FEED_SCAN_MAX."""
    user = request.user
    raw_since = request.GET.get("since")
    if not raw_since:
        raise ApiError(400, detail="since is required")
    try:
        since = parse_datetime(raw_since)
    except ValueError:
        # Well-formed pattern, impossible date (Feb 30, month 13): bad request.
        since = None
    if since is None or timezone.is_naive(since):
        raise ApiError(400, detail="since must be an ISO datetime with a UTC offset")
    tag = (request.GET.get("tag") or "").strip().lower()
    try:
        limit = int(request.GET.get("limit", str(FEED_DEFAULT_LIMIT)))
    except ValueError:
        raise ApiError(400, detail="limit must be an integer")
    if limit <= 0:
        raise ApiError(400, detail="limit must be positive")
    limit = min(limit, FEED_MAX_LIMIT)
    accessible = services.accessible_collections(user)
    entries = (Entry.objects.filter(collection__in=accessible, created_at__gte=since)
               .select_related("collection").order_by("-created_at")[:FEED_SCAN_MAX])
    out = []
    for entry in entries:
        item = services.serialize_entry(entry, user)
        if tag and not any(t.lower() == tag for t in item.get("tags") or []):
            continue
        out.append(item)
        if len(out) >= limit:
            break
    return JsonResponse({"entries": out, "count": len(out)})

