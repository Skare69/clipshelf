"""Public HTTP surface: authenticated JSON API over core services.

Every /api response is Cache-Control: no-store and authorization goes through
clipshelf.services (collection membership) — no direct global serialization.
Identity comes only from clipshelf.accounts.api_auth (framework session or
maintained allauth session token); proxy/forwarded headers are never read.
"""

import hashlib
import os
import re
import secrets
import threading
import uuid as uuid_mod
from datetime import date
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
    ApiKey,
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
MAX_IMPORT_RECEIPT_URLS = 20
FEED_DEFAULT_LIMIT = 100
FEED_MAX_LIMIT = 500
FEED_SCAN_MAX = 5000             # newest entries the feed scan reads
_STATIC_DIR = Path(__file__).resolve().parent / "static"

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
        # The token-session swap (token clients run against the session
        # their token names) lives in accounts.api_guard, shared with the
        # admin endpoints; this callback needs no second copy.
        return accounts.api_guard(
            request,
            lambda user, token_session: protected(request, *args, **kwargs),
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


def _accessible_map(user, api_key=None):
    return {str(c.id): c for c in services.accessible_collections(user, api_key)}


def _accessible_collection(user, collection_id, api_key=None):
    col = _accessible_map(user, api_key).get(str(collection_id))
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
                    for c in services.accessible_collections(
                        user, getattr(request, "api_key", None))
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
        email, token, collection.id, collection.name, user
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


def _entry_or_404(user, entry_id, api_key=None):
    try:
        entry = Entry.objects.select_related("collection").get(id=entry_id)
    except (Entry.DoesNotExist, ValueError, ValidationError):
        raise Http404("no such entry")
    if not services.accessible_collections(user, api_key).filter(
        id=entry.collection_id
    ).exists():
        raise Http404("no such entry")
    return entry


def _lowered_with_map(value):
    # the lowered text plus, for each of its chars, the index of the
    # original char that lowers to it; lowering per char never folds a
    # word-final sigma, and a literal final sigma folds to sigma, both
    # one char wide
    lowered = []
    index_map = []
    for index, char in enumerate(value):
        low = char.lower().replace("ς", "σ")
        lowered.append(low)
        index_map.extend([index] * len(low))
    return "".join(lowered), index_map


def _match_snippet(item, terms):
    # snippet window: at most 80 chars before the hit, 240 chars max. Each
    # term is searched once and the earliest hit wins; its span maps back
    # onto the original string when lowering grows the text (U+0130 lowers
    # to two chars). Edges snap to word bounds without crossing the hit,
    # and when the hit does not fit the cap, the window moves so the hit
    # end stays inside. Matching folds word-final sigmas to sigma on both
    # sides; a window cut that lands at a sigma can still slice it to the
    # snippet edge, where it lowers differently — accepted (operator rule
    # 2026-12-29).
    for field in ("title", "desc", "summary", "text", "url"):
        value = str(item.get(field) or "")
        hay = value.lower().replace("ς", "σ")
        if len(hay) != len(value):
            hay, index_map = _lowered_with_map(value)
        else:
            index_map = None
        hit = hit_len = -1
        for term in terms:
            pos = hay.find(term)
            if pos >= 0 and (hit == -1 or pos < hit):
                hit, hit_len = pos, len(term)
        if hit >= 0:
            # both ends are original indices: the start names the char that
            # lowers to the first matched char, the end is one past the char
            # that lowers to the last matched char, never a lowered count
            if index_map is None:
                v_start, v_end = hit, hit + hit_len
            else:
                v_start = index_map[hit]
                v_end = index_map[hit + hit_len - 1] + 1
            start = max(0, v_start - 80)
            if v_end - start > 240:
                start = max(0, v_end - 240)
            if start:
                bound = value.find(" ", start, v_start)
                start = bound + 1 if bound != -1 else start
            end = min(len(value), start + 240)
            if end < len(value):
                bound = value.rfind(" ", v_end, end)
                end = bound if bound > start else end
            return {"field": field, "text": value[start:end]}
    return None


def _entry_filters(entries, params):
    q = params.get("q", "").strip().lower()
    cat = params.get("cat", "").strip().lower()
    tag = params.get("tag", "").strip().lower()
    terms = [term.replace("ς", "σ") for term in q.split()]
    for item in entries:
        item["snippet"] = None
        if terms:
            hay = " ".join(
                str(item.get(f) or "") for f in ("title", "desc", "summary", "text", "url")
            ).lower().replace("ς", "σ")
            if any(term not in hay for term in terms):
                continue
            item["snippet"] = _match_snippet(item, terms)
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
    key = getattr(request, "api_key", None)
    # The collection filter validates before the empty-scope shortcut: a key
    # whose scope is empty must still answer the neutral 404 for a
    # collection_id it does not cover, never a 200 empty page.
    collection_id = request.GET.get("collection_id")
    collection = (
        _accessible_collection(user, collection_id, key) if collection_id else None
    )
    accessible = list(services.accessible_collections(user, key))
    if not accessible:
        return JsonResponse({"entries": [], "count": 0})
    qs = Entry.objects.filter(collection__in=accessible)
    kind = request.GET.get("kind")
    if kind:
        if kind not in ("link", "prompt"):
            raise ApiError(400, detail="kind must be link or prompt")
        qs = qs.filter(kind=kind)
    if collection is not None:
        qs = qs.filter(collection=collection)
    # ponytail: serialize-then-filter is O(collection) per request; fine at
    # personal-library scale, move filtering into core services if it grows.
    # Contributions load lazily through the chunked iterator: the query
    # budget is flat in the entry count, every query's bind count is flat
    # in the chunk size, and serialize_entry reads the prefetched lists.
    pairs = [
        (entry, services.serialize_entry(entry, user))
        for entry in services.iter_entries_with_contributions(
            qs.select_related("collection")
        )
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
    entry = _entry_or_404(user, entry_id, getattr(request, "api_key", None))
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
    if not services.accessible_collections(
        user, getattr(request, "api_key", None)
    ).filter(id=asset.collection_id).exists():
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
            api_key=getattr(request, "api_key", None),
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


# --- personal API keys ---------------------------------------------------------


def _api_key_json(key, visible=None):
    """Wire shape of one key: never key_hash, never the raw secret.

    visible, when given, is the set of collection ids the owner can still
    access. A key keeps its stored scope rows after the owner leaves a
    collection; the wire shape must not name what the owner cannot see."""
    return {
        "id": str(key.id),
        "name": key.name,
        "prefix": key.prefix,
        "access": key.access,
        "all_collections": key.all_collections,
        "collections": [
            {"id": str(c.id), "name": c.name}
            for c in key.collections.all()
            if visible is None or c.id in visible
        ],
        "created_at": key.created_at.isoformat(),
        "last_used_at": key.last_used_at.isoformat() if key.last_used_at else None,
        "expires_on": key.expires_on.isoformat() if key.expires_on else None,
    }


@api
@require_http_methods(["GET", "POST"])
def api_keys(request):
    user = request.user
    if request.method == "GET":
        visible = set(
            services.accessible_collections(user).values_list("id", flat=True))
        keys = (
            ApiKey.objects.filter(user=user)
            .prefetch_related("collections")
            .order_by("-created_at")
        )
        # today is the same clock the auth gate compares expires_on
        # against; the panel uses it for the field floor and the Expired
        # badge, so a browser clock never allows or blocks another date.
        return JsonResponse({
            "keys": [_api_key_json(k, visible) for k in keys],
            "today": timezone.localdate().isoformat(),
        })

    # Creating a credential is a sensitive action: recent framework
    # reauthentication, or the account password in reauth_password, before
    # any validation result or row leaks.
    body = json_body(request)
    accounts.require_reauth(request, body)

    raw_name = body.get("name")
    if not isinstance(raw_name, str):
        raise ApiError(400, detail="name must be a string")
    name = raw_name.strip()
    if not name or len(name) > 100:
        raise ApiError(400, detail="name must be 1-100 characters")
    access = body.get("access")
    if access is None:
        access = ApiKey.Access.READ
    if access not in ApiKey.Access.values:
        raise ApiError(400, detail="access must be read or read_add")
    raw_all = body.get("all_collections")
    raw_ids = body.get("collection_ids")
    if isinstance(raw_all, bool):
        all_collections = raw_all
    else:
        # Presence of collection_ids implies a scoped key; an omitted
        # all_collections with an empty list keeps that default.
        all_collections = not raw_ids
    # Only an explicit all_collections: true conflicts with collection_ids.
    # The panel itself sends both fields for a scoped key, and a request
    # that omits all_collections never sent the conflicting value.
    if raw_all is True and raw_ids is not None:
        raise ApiError(
            400, detail="collection_ids cannot be combined with all_collections")
    ids = []
    visible = None
    if raw_ids is not None:
        if not isinstance(raw_ids, list):
            raise ApiError(400, detail="collection_ids must be a list")
        for item in raw_ids:
            try:
                ids.append(uuid_mod.UUID(str(item)))
            except (ValueError, TypeError, AttributeError):
                raise ApiError(400, detail="collection_ids must be UUIDs")
        ids = list(dict.fromkeys(ids))
    expires_on = None
    raw_expires = body.get("expires_on")
    if raw_expires not in (None, ""):
        try:
            expires_on = date.fromisoformat(str(raw_expires))
        except ValueError:
            raise ApiError(400, detail="expires_on must be a date (YYYY-MM-DD)")
        # fromisoformat also accepts the basic (20270101) and ISO week
        # (2027-W01-1) forms; the spec and the date field mean exactly
        # YYYY-MM-DD, so the value must round-trip to its own text.
        if raw_expires != expires_on.isoformat():
            raise ApiError(400, detail="expires_on must be a date (YYYY-MM-DD)")
        # The auth gate refuses a key whose date has passed, so a key born
        # in the past would never work; refuse it here with a reason.
        if expires_on < timezone.localdate():
            raise ApiError(400, detail="expires_on must be today or later")
    if not all_collections:
        if not ids:
            raise ApiError(
                400, detail="collection_ids must name at least one collection")
        # Every named collection must be one the caller can access: an
        # unknown id answers 400 here instead of an IntegrityError (500)
        # at the insert, and a foreign id never stores the other
        # collection's name.
        visible = set(
            services.accessible_collections(user).values_list("id", flat=True))
        if not set(ids) <= visible:
            raise ApiError(
                400, detail="collection_ids must name collections you can access")

    # The raw secret is returned exactly once, in this response; only its
    # hash and its display prefix are ever stored. The binding reads the
    # authenticated request's own view of the owner (api_auth materialized
    # request.user): an admin bump landing after authentication — a
    # disable, a recovery — is not in this counter value, so the key dies
    # at first use even when the create itself still succeeds.
    secret = ApiKey.new_secret()
    with transaction.atomic():
        key = ApiKey.objects.create(
            user=user,
            name=name,
            access=access,
            all_collections=all_collections,
            key_hash=ApiKey.hash_secret(secret),
            prefix=secret[:14],
            bound_session_version=user.session_version,
            expires_on=expires_on,
        )
        if ids:
            key.collections.set(ids)
    return JsonResponse({"key": _api_key_json(key, visible), "secret": secret}, status=201)


@api
@require_http_methods(["DELETE"])
def api_key_detail(request, key_id):
    user = request.user
    key = ApiKey.objects.filter(id=key_id, user=user).first()
    if key is None:
        raise Http404("no such key")
    key.delete()
    return JsonResponse({"removed": True})


# --- browser tiktok.json import ------------------------------------------------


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
    services.discard_spool(spooled)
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

    rel_path, spooled = services.new_import_spool()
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
        # The admission order (replay lookup, rate budget, staging quota,
        # parse, re-queue or admit) is services.admit_upload's; the view maps
        # its refusals to statuses and owns the fresh spool until admission
        # commits.
        outcome = services.admit_upload(
            request, user, request_id, digest.hexdigest(), collection,
            rel_path, upload.size or 0)
    except ValidationError as exc:
        # admit_import raises the pending-job bound past the parse checks;
        # every other shape stays a 400 through api_guard, as before.
        services.discard_spool(spooled)
        if getattr(exc, "code", None) in ("rate_limited", "staging_quota",
                                          "job_budget"):
            raise ApiError(429, detail=vmessage(exc))
        raise
    except Exception:
        services.discard_spool(spooled)
        raise
    if outcome.kind == "replay":
        return _import_replay(outcome.record, spooled)
    return JsonResponse(
        {"import": {"id": str(outcome.record.id), "status": "pending"}},
        status=201)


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
    # With a tag the loop can reject many entries before the response
    # fills, so the scan keeps its full window; without a tag the response
    # limit bounds the read. Contributions load lazily through the chunked
    # iterator: batches load only as the loop reaches them, so the loop
    # never loads past the entry that fills the response, and every
    # query's bind count stays flat in the chunk size.
    scan_max = FEED_SCAN_MAX if tag else limit
    entries = (
        Entry.objects.filter(collection__in=accessible, created_at__gte=since)
        .select_related("collection").order_by("-created_at")[:scan_max]
    )
    out = []
    for entry in services.iter_entries_with_contributions(entries):
        item = services.serialize_entry(entry, user)
        if tag and not any(t.lower() == tag for t in item.get("tags") or []):
            continue
        out.append(item)
        if len(out) >= limit:
            break
    return JsonResponse({"entries": out, "count": len(out)})

