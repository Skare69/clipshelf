"""Clipshelf account surface.

Invitation-only admission on top of django-allauth, native API authentication
via the maintained allauth session-token strategy, and the browser invitation
entry link. Admin JSON endpoints live in clipshelf.admin_views.
"""

import hashlib
import logging
import queue
import re
import threading
import time
from datetime import timedelta
from django.views.decorators.csrf import csrf_protect
from functools import wraps

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth import get_user as django_get_user
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.mail import send_mail as django_send_mail
from django.db import close_old_connections, transaction
from django.db.models import F
from django.http import (
    Http404,
    JsonResponse,
)
from django.http.multipartparser import MultiPartParserError, RequestDataTooBig
from django.middleware.csrf import CsrfViewMiddleware
from django.shortcuts import redirect, render
from django.urls import Resolver404, include, path, resolve, reverse
from django.utils import timezone
from django.utils.http import urlencode
from django.utils.translation import gettext_lazy as _
from django.views.decorators.http import require_GET
from django.conf import settings as django_settings
from urllib.parse import urlsplit, urlunsplit

from allauth.account import app_settings as account_settings
from allauth.account.adapter import DefaultAccountAdapter, get_adapter
from allauth.account.authentication import get_authentication_records
from allauth.account.forms import SignupForm
from allauth.account.internal.flows.login import record_authentication
from allauth.account.urls import urlpatterns as allauth_account_urlpatterns
from allauth.account.models import EmailAddress
from allauth.headless import app_settings as headless_settings
from allauth.headless.constants import Client
from allauth.core import context as allauth_context
# Two allauth rate limiters: the internal module takes the limit explicitly
# (api-key fail budget, like the per-user budgets in views.py); the account
# wrapper keeps require_reauth on allauth's own "reauthenticate" setting,
# exactly as admin_views ran it before the helper moved here.
from allauth.core import ratelimit as account_ratelimit
from allauth.core.internal import ratelimit

from clipshelf.api import MAX_BODY_BYTES, ApiError, json_error, vmessage
from clipshelf.models import ApiKey, CollectionInvitation, Invitation, Membership

logger = logging.getLogger(__name__)

# How long an administrator-issued invitation may be redeemed.
INVITATION_TTL = timedelta(days=7)

SESSION_INVITATION_KEY = "clipshelf_invitation_token"

_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})


def invitation_token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _pending_invitation(request) -> Invitation | None:
    raw = request.session.get(SESSION_INVITATION_KEY)
    if not raw:
        return None
    return Invitation.objects.filter(
        token_hash=invitation_token_hash(raw),
        created_by__is_active=True,
        used_by__isnull=True,
        expires_at__gt=timezone.now(),
    ).first()


def _headless_client(request) -> str | None:
    try:
        return request.allauth.headless.client
    except AttributeError:
        return None


def _squatted_addresses(email: str):
    """Unverified secondary claims do not prove control of the mailbox."""
    return EmailAddress.objects.filter(
        email__iexact=email, verified=False, primary=False
    )


def _email_held(email: str, *, except_user=None) -> bool:
    """Check User.email claims and verified or primary address rows."""
    users = get_user_model().objects.filter(email__iexact=email)
    addresses = EmailAddress.objects.filter(email__iexact=email).exclude(
        verified=False, primary=False
    )
    if except_user is not None:
        users = users.exclude(pk=except_user.pk)
        addresses = addresses.exclude(user=except_user)
    return users.exists() or addresses.exists()


class InviteSignupForm(SignupForm):
    """Signup form enforcing the exact invited mailbox at form level.

    The transactional consumption in AccountAdapter.save_user stays the
    authority; this only turns mismatched mailboxes into a clean form error
    instead of a late failure.
    """

    def _invitation_matches(self, email):
        """Return None for an absent or authenticated request.

        Otherwise, match the pending invitation to the address.
        """
        # allauth does not hand the request to signup forms; use its own
        # request context so the mismatch is a form error, not a late 500.
        request = getattr(self, "request", None) or allauth_context.request
        if request is None or request.user.is_authenticated:
            return None
        invitation = _pending_invitation(request)
        return invitation is not None and invitation.email.lower() == email.lower()

    def validate_unique_email(self, value):
        # Another user's unverified secondary address must not block the
        # invitee: allauth would answer account_already_exists and never
        # create the account. save_user removes those claims.
        if self._invitation_matches(value) and not _email_held(value):
            return value
        return super().validate_unique_email(value)

    def clean_email(self):
        email = super().clean_email()
        if self._invitation_matches(email) is False:
            raise ValidationError(str(get_adapter().error_messages["invitation"]))
        return email


# Links always come from the configured origin, never a Host header. With no
# CLIPSHELF_ORIGIN configured the URL is returned unchanged: callers that show
# it back to the requesting admin may keep that admin's own Host.
def canonical_url(url):
    origin = getattr(django_settings, "CLIPSHELF_ORIGIN", "") or ""
    if not origin:
        return url
    base = urlsplit(origin)
    parts = urlsplit(url)
    return urlunsplit(
        (base.scheme, base.netloc, parts.path, parts.query, parts.fragment)
    )


def mail_url(url):
    """A link for outgoing mail: mail leaves the request, so an unconfigured
    origin yields a path-only link rather than one built from a Host header."""
    if getattr(django_settings, "CLIPSHELF_ORIGIN", ""):
        return canonical_url(url)
    parts = urlsplit(url)
    return urlunsplit(("", "", parts.path, parts.query, parts.fragment))


def mail_backend_name():
    """The short name of the configured mail backend: smtp, console, locmem."""
    parts = django_settings.EMAIL_BACKEND.split(".")
    return parts[-2] if len(parts) >= 2 else parts[-1]


def _redact_email(email):
    """A loggable shape of a mailbox: first local character and domain.

    The split takes the last '@', so a quoted local part that contains one
    cannot push domain characters past the mask."""
    local, at, domain = email.rpartition("@")
    if not at:
        return "***"
    return f"{local[:1]}***@{domain}"


# A small fixed pool owns every off-response-path mail job. One bare thread
# per accepted request gave SMTP latency an unbounded thread budget: each
# send holds its thread for up to EMAIL_TIMEOUT, and nothing capped the
# total across owners. The queue itself is unbounded on purpose — a full
# bounded queue would either block the uniform 202 (a timing probe again)
# or drop mail — and the per-owner invite throttle keeps the enqueue rate
# bounded in practice.
MAIL_WORKER_COUNT = 4

_mail_jobs = queue.Queue()
_mail_pool_lock = threading.Lock()
_mail_pool_started = False


def _mail_worker():
    while True:
        fn = _mail_jobs.get()
        try:
            close_old_connections()
            fn()
        except Exception:
            logger.exception("async mail job failed")
        finally:
            close_old_connections()
            _mail_jobs.task_done()


def _start_mail_workers():
    """Start the pool once per process; later calls see it running."""
    global _mail_pool_started
    with _mail_pool_lock:
        if _mail_pool_started:
            return
        for _ in range(MAIL_WORKER_COUNT):
            threading.Thread(
                target=_mail_worker, daemon=True, name="clipshelf-mail"
            ).start()
        _mail_pool_started = True


def deliver_async(fn):
    """Queue an email delivery onto the bounded worker pool.

    The members endpoint answers every probe with the same fast uniform 202,
    so SMTP latency must never distinguish an existing account from an
    unknown mailbox: enqueueing is the response path's only work, and no
    more than MAIL_WORKER_COUNT threads ever run jobs. A worker owns its
    own DB connection and opens and drops it around each job; the request's
    transaction stays untouched. Tests substitute an inline runner for
    determinism.
    """
    _start_mail_workers()
    _mail_jobs.put(fn)


# One invitation email per collection and mailbox per cooldown: a resend
# inside the window stays quiet and leaves the already-mailed token untouched
# — it remains the live, redeemable invitation. A different collection (so a
# different owner) has its own window and always mails.
COLLECTION_INVITE_MAIL_COOLDOWN = timedelta(minutes=10)


def queue_collection_invitation_mail(email, token, collection_id, collection_name, owner, *, deliver=None):
    """Queue the delivery job for a freshly stored collection invitation.

    The request has already returned its uniform 202; everything here — the
    account lookup, the eligibility decision, the cooldown, the supersede of
    stale rows and SMTP itself — runs off the response path, so neither the
    body nor the timing of a probe can reveal that a matching active account
    exists. SMTP failures stay observable in the logs and never start the
    cooldown, so the owner can simply resend. The link comes from
    CLIPSHELF_ORIGIN or stays path-only; it never carries a Host header.
    The deliver argument replaces the mail pool for a caller that runs one
    job in place, like the resend_invitations command.
    """
    url = mail_url(
        canonical_url(reverse("clipshelf_collection_invite", args=[token]))
    )
    subject = _('clipshelf: you are invited to "%(name)s"') % {"name": collection_name}
    # The expiry sentence is finished inside the delivery job: a replacement
    # can inherit a deadline that is already close, so the mail must state
    # the row's real remaining validity, never the standard TTL.
    body_top = _(
        '%(owner)s invited you to the shared collection "%(name)s" on clipshelf.\n\n'
        "Open this link to join:\n%(url)s\n\n"
        "The link works only for the account with this exact email address "
        "and"
    ) % {"owner": owner.email, "name": collection_name, "url": url}

    def _job():
        target = get_user_model().objects.filter(
            email__iexact=email, is_active=True
        ).first()
        if target is None or target.pk == owner.pk:
            return  # no invitable account: nothing to reveal, the row expires
        if Membership.objects.filter(collection_id=collection_id, user=target).exists():
            return  # already a member: nothing to invite
        mine = invitation_token_hash(token)
        with transaction.atomic():
            # One IMMEDIATE transaction decides everything before SMTP: the
            # liveness read, the cooldown read, the supersede of every other
            # live unmailed row and the reservation of this job's own row see
            # and leave one committed state, so two jobs for one mailbox can
            # no longer expire each other and mail two dead links. A mailed
            # link keeps working until it is redeemed or expires, so a quiet
            # resend never breaks it.
            now = timezone.now()
            # The queue delay can outlive the row: member removal burned it,
            # or the invitee redeemed another link meanwhile. A dead link
            # answers nobody, so a dead row sends nothing, stays unmailed,
            # and supersedes nothing a live queued job would still mail.
            if not CollectionInvitation.objects.filter(
                token_hash=mine,
                accepted_by__isnull=True,
                expires_at__gt=now,
                # The owner decides who may be invited: a token whose
                # creator is no longer the collection's owner, or whose
                # creator an admin disabled, mails nothing.
                created_by=F("collection__owner"),
                created_by__is_active=True,
            ).exists():
                return
            # The cooldown counts only live rows: a redeemed or burned
            # mailed row must not hold the resend window.
            mailed = CollectionInvitation.objects.filter(
                collection_id=collection_id,
                email__iexact=email,
                mailed_at__gt=now - COLLECTION_INVITE_MAIL_COOLDOWN,
                accepted_by__isnull=True,
                expires_at__gt=now,
            ).values_list("mailed_at", flat=True).first()
            if mailed is not None:
                minutes = max(0, int((now - mailed).total_seconds() // 60))
                logger.info(
                    "resend of the collection invitation to %s suppressed: "
                    "a stamp from %s minute(s) ago holds the cooldown window",
                    _redact_email(email),
                    minutes,
                )
                return  # this collection just mailed this mailbox: stay
                # quiet, the mailed token is the live invitation
            CollectionInvitation.objects.filter(
                collection_id=collection_id,
                email__iexact=email,
                accepted_by__isnull=True,
                mailed_at__isnull=True,
                expires_at__gt=now,
            ).exclude(token_hash=mine).update(expires_at=now)
            # Reserve this job's row inside the same transaction: the
            # reservation doubles as the cooldown stamp, so a concurrent job
            # decides against a mailed row even while this send is in flight.
            # It also binds the row to the addressed account, so member
            # removal finds the link even after the address left the account.
            if not CollectionInvitation.objects.filter(
                token_hash=mine,
                mailed_at__isnull=True,
                accepted_by__isnull=True,
                expires_at__gt=now,
                created_by=F("collection__owner"),
                created_by__is_active=True,
            ).update(mailed_at=now, mailed_to=target):
                return  # own row accepted, expired or superseded: nothing
                # live left to mail
        logger.info(
            "collection invitation to %s stamped for delivery (collection %s)",
            _redact_email(email),
            collection_id,
        )
        reserved = CollectionInvitation.objects.filter(token_hash=mine).only(
            "expires_at"
        ).first()
        remaining = max(reserved.expires_at - now, timedelta()) if reserved else INVITATION_TTL
        if remaining >= timedelta(days=1):
            days = remaining.days + (1 if remaining.seconds else 0)
            expiry = (
                _("expires after 1 day")
                if days == 1
                else _("expires after %(days)s days") % {"days": days}
            )
        else:
            hours = max(1, (remaining.seconds + 3599) // 3600)
            expiry = (
                _("expires within about 1 hour")
                if hours == 1
                else _("expires within about %(hours)s hours") % {"hours": hours}
            )
        body = f"{body_top} {expiry}."
        try:
            sent = django_send_mail(subject, body, None, [email])
            if not sent:
                # A backend that accepts zero messages is a failed send: the
                # undo path below releases the reservation, so no cooldown
                # starts and a resend retries.
                raise RuntimeError(
                    f"the {mail_backend_name()} mail backend accepted no message"
                )
            logger.info(
                "collection invitation mail handed to the %s mail backend for %s",
                mail_backend_name(),
                _redact_email(email),
            )
        except Exception:
            logger.exception(
                "collection invitation mail to %s failed", _redact_email(email)
            )
            # Undo the reservation: a failed send starts no cooldown, so a
            # resend retries. A row the invitee redeemed while SMTP was in
            # flight keeps its stamp; the cooldown counts live rows only, so
            # a row burned by removal mid-send never holds the window.
            # mailed_to stays: an SMTP error can follow a delivered message.
            CollectionInvitation.objects.filter(
                token_hash=mine, accepted_by__isnull=True
            ).update(mailed_at=None)
            return

    (deliver or deliver_async)(_job)


class AccountAdapter(DefaultAccountAdapter):
    """Allauth adapter implementing invitation-only admission.

    The invitation never proves mailbox ownership; the mandatory allauth
    email verification of the exact invited address still runs after signup.
    """

    error_messages = {
        **DefaultAccountAdapter.error_messages,
        "invitation": _(
            "Signup requires a valid invitation for this exact email address."
        ),
    }

    def is_open_for_signup(self, request):
        # Native headless signup is denied outright; onboarding happens in the
        # browser through GET /invite/<token> followed by framework signup.
        if _headless_client(request) == Client.APP:
            return False
        return _pending_invitation(request) is not None


    def save_user(self, request, user, form, commit=True):
        if not commit:
            return super().save_user(request, user, form, commit)
        email = form.cleaned_data.get("email") or ""
        with transaction.atomic():
            saved = super().save_user(request, user, form, commit=True)
            raw = request.session.get(SESSION_INVITATION_KEY)
            consumed = Invitation.objects.filter(
                token_hash=invitation_token_hash(raw or ""),
                created_by__is_active=True,
                used_by__isnull=True,
                expires_at__gt=timezone.now(),
                email__iexact=email,
            ).update(used_by=saved, used_at=timezone.now())
            if not consumed:
                # Lost a redemption race or lost the session stash: fail the
                # signup atomically, leaving no account behind.
                raise self.validation_error("invitation")
            # Remove only unverified secondary claims after invitation consumption.
            _squatted_addresses(email).exclude(user=saved).delete()
            # Form validation and this save are separate operations: another
            # account can claim the mailbox in between and verify it. The
            # IMMEDIATE transaction makes this re-check final.
            if _email_held(email, except_user=saved):
                raise self.validation_error("invitation")
        request.session.pop(SESSION_INVITATION_KEY, None)
        return saved

    def set_password(self, user, password):
        # Scoped write: the framework default here saves the whole stale
        # request row and would resurrect a just-disabled account with its
        # new password, and its counter write would revert an
        # administrator's bump. Write only the columns the change owns, and
        # move the counter on the database's current value. The counter is
        # reloaded onto `user` afterwards: both session auth hashes fold it
        # in, so the session that made the change stays valid while every
        # other session ends.
        before = user.session_version
        user.set_password(password)
        updates = {"password": user.password}
        if user.session_version != before:
            # Same rule as User.set_password: only a real credential change
            # moves the counter; the transparent hash upgrade never does.
            updates["session_version"] = F("session_version") + 1
        user.__class__.objects.filter(pk=user.pk).update(**updates)
        if "session_version" in updates:
            user.refresh_from_db(fields=["session_version"])

    # -- links always come from the configured origin, never a Host header ----
    def get_reset_password_from_key_url(self, key):
        return canonical_url(super().get_reset_password_from_key_url(key))

    def send_mail(self, template_prefix, email, context):
        # Every link allauth puts into mail (activate_url, password_reset_url,
        # signup_url) was built from the request Host; rebase them all here.
        context = {
            key: mail_url(value)
            if key.endswith("_url") and isinstance(value, str)
            else value
            for key, value in context.items()
        }
        # SMTP failures must stay observable: never swallow them into a fake
        # success page.
        super().send_mail(template_prefix, email, context)


@require_GET
def invite_view(request, token):
    """GET /invite/<token>: begin the browser invitation flow."""
    invitation = Invitation.objects.filter(
        token_hash=invitation_token_hash(token),
        created_by__is_active=True,
        used_by__isnull=True,
        expires_at__gt=timezone.now(),
    ).first()
    if invitation is None or get_user_model().objects.filter(
        email__iexact=invitation.email
    ).exists():
        messages.error(request, _("This invitation link is no longer valid."))
        return redirect("account_login")
    request.session[SESSION_INVITATION_KEY] = token
    return redirect(
        f"{reverse('account_signup')}?{urlencode({'email': invitation.email})}"
    )


@require_GET
def collection_invite_view(request, token):
    """GET /collections/invitations/<token>: redeem a shared-collection
    invitation as the logged-in account holding the invited mailbox.

    Redemption needs an existing, verified account; anonymous visitors log in
    first (the next-parameter returns them here). Any other mailbox gets the
    same page — the token, not the visitor, selects the invitation.
    """
    invitation = CollectionInvitation.objects.filter(
        token_hash=invitation_token_hash(token),
        accepted_by__isnull=True,
        expires_at__gt=timezone.now(),
        # A live token belongs to a living collection: only the current
        # owner's invitations admit, and only while the owner stays active.
        # An admin disable or transfer that lands between this read and the
        # consume below is re-checked in the same WHERE clause there.
        created_by=F("collection__owner"),
        created_by__is_active=True,
    ).first()
    if invitation is not None and not request.user.is_authenticated:
        return redirect(
            f"{reverse('account_login')}?{urlencode({'next': request.path})}"
        )
    if invitation is None:
        messages.error(request, _("This invitation link is no longer valid."))
    elif request.user.email.lower() != invitation.email.lower():
        messages.error(
            request, _("This invitation was issued for a different mailbox.")
        )
    else:
        with transaction.atomic():
            # Consume first, with the full liveness predicate in the WHERE:
            # a removal that burns the token between the liveness read above
            # and this write must win over an in-flight redemption. The
            # membership is created only when the consume won.
            joined = (
                CollectionInvitation.objects.filter(
                    pk=invitation.pk,
                    accepted_by__isnull=True,
                    expires_at__gt=timezone.now(),
                    created_by=F("collection__owner"),
                    created_by__is_active=True,
                ).update(accepted_by=request.user, accepted_at=timezone.now())
                == 1
            )
            if joined:
                Membership.objects.get_or_create(
                    collection=invitation.collection, user=request.user
                )
                # This redemption is the door: every other live token for
                # this mailbox expires with it, so a second mailed link can
                # never re-admit the member once the owner removes them.
                CollectionInvitation.objects.filter(
                    collection=invitation.collection,
                    email=invitation.email,
                    accepted_by__isnull=True,
                    expires_at__gt=timezone.now(),
                ).exclude(pk=invitation.pk).update(expires_at=timezone.now())
        if joined:
            messages.success(
                request,
                _('You joined "%(name)s".') % {"name": invitation.collection.name},
            )
        elif Membership.objects.filter(
            collection=invitation.collection, user=request.user
        ).exists():
            messages.info(
                request,
                _('You are already a member of "%(name)s".')
                % {"name": invitation.collection.name},
            )
        else:
            messages.error(request, _("This invitation link is no longer valid."))
    return render(request, "clipshelf/invitation.html")


# Failed API-key attempts (malformed header, unknown or revoked key, past
# expiry, inactive or unverified owner) spend a per-address budget, so
# probing keys costs like password guessing. Two-part rate form: allauth
# keys it per address. limit_get=True because failed GETs count too.
API_KEY_FAIL_RATE = "30/h"

# Rank per access level: a key may act only when its rank covers the
# route's requirement.
_API_KEY_ACCESS_RANK = {
    ApiKey.Access.READ: 0,
    ApiKey.Access.READ_ADD: 1,
}

# Deny by default, keyed by the resolved view-function name and method: a
# key reaches only the library reads (and capture POSTs at read_add).
# Everything else — deletes, members, settings, key management, admin
# routes — answers 403 before the view runs, also for an admin's key.
API_KEY_ALLOWLIST = {
    "api_collections": {"GET": ApiKey.Access.READ},
    "api_entries": {"GET": ApiKey.Access.READ},
    "api_entry": {"GET": ApiKey.Access.READ},
    "api_asset": {"GET": ApiKey.Access.READ},
    "api_captures": {"POST": ApiKey.Access.READ_ADD},
}


def parse_bearer_header(value: str | None) -> str | None:
    """Return the credential of a well-formed ``Bearer <token>`` header.

    Total and pure: any input answers either the token or None, never an
    exception. Optional surrounding whitespace is field-value padding (OWS),
    the scheme is case-insensitive, the separator is one or more spaces or
    tabs (HTTP header whitespace only — any other Unicode whitespace is
    malformed), and the token itself holds no whitespace.
    """
    if value is None:
        return None
    match = re.fullmatch(r"(\S+)[ \t]+(\S+)", value.strip())
    if match is None or match.group(1).lower() != "bearer":
        return None
    return match.group(2)


def _is_bearer_auth(request) -> bool:
    """True when the Authorization header names the Bearer scheme: this
    request is an API-key attempt.

    One helper serves api_auth and api_csrf so the two gates cannot
    differ. The scheme compares case-insensitively (an HTTP auth-scheme
    is case-insensitive); a malformed Bearer credential still counts as
    an attempt and fails on the key path. Any other scheme — a reverse
    proxy's forwarded Basic credentials, for example — is not a key
    attempt: the header is ignored and the session-token or cookie path
    decides.
    """
    value = request.headers.get("Authorization")
    if value is None:
        return False
    parts = value.split(maxsplit=1)
    return bool(parts) and parts[0].lower() == "bearer"


def _spend_api_key_fail_budget(request) -> None:
    """Record one failed key attempt; callers raise PermissionDenied after.

    Raises ApiError(429) when the per-address budget (API_KEY_FAIL_RATE)
    is spent: the client must read the refusal as "try again later", not
    as "key invalid", or it replaces a working key.
    """
    if (
        ratelimit.consume(
            request,
            app="clipshelf",
            action="api_key_fail",
            config={"api_key_fail": API_KEY_FAIL_RATE},
            limit_get=True,
        )
        is None
    ):
        raise ApiError(429, detail="too many failed key attempts; try again soon")


def _api_key_user(request):
    """Resolve the Bearer credential to a valid ApiKey row, or fail closed.

    The lookup runs before the budget, so a valid key answers whatever
    other clients at this address spent. An invalid credential spends one
    unit of the budget and raises PermissionDenied; over budget the spend
    itself answers ApiError(429). Failure causes: a malformed header, an
    unknown, revoked, expired or stale key (one created against an older
    session_version: a real password change, recovery, disable or restore
    has moved the owner's counter), an inactive or unverified owner. Every
    401 failure cause answers the same PermissionDenied, so no response
    reveals which check failed.
    """
    raw = parse_bearer_header(request.headers.get("Authorization"))
    if raw is None:
        # Malformed headers are free to make; charge them too, or an
        # unauthenticated prober pays nothing for the flood.
        _spend_api_key_fail_budget(request)
        raise PermissionDenied
    key = (
        ApiKey.objects.filter(key_hash=ApiKey.hash_secret(raw))
        .select_related("user")
        .first()
    )
    if key is not None:
        live_owner = key.user.is_active and EmailAddress.objects.filter(
            user=key.user, email__iexact=key.user.email, verified=True
        ).exists()
        unexpired = key.expires_on is None or key.expires_on >= timezone.localdate()
        # The key carries the owner's session_version of its creation
        # moment. A moved counter — a real password change, recovery,
        # disable or restore — ends the key even when no deleting signal
        # ran; Django's transparent hash upgrades and a SECRET_KEY rotation
        # move nothing, so they cannot end a key. A missing counter refuses
        # too: fail closed.
        bound = key.bound_session_version == key.user.session_version
        if live_owner and unexpired and bound:
            return key
    _spend_api_key_fail_budget(request)
    raise PermissionDenied


def _api_key_route_allowed(request, api_key) -> bool:
    """Deny by default: True only when this route and method are allowlisted
    for keys and the key's access level covers the requirement."""
    try:
        view_name = getattr(resolve(request.path).func, "__name__", None)
    except Resolver404:
        return False
    needed = API_KEY_ALLOWLIST.get(view_name, {}).get(request.method)
    if needed is None:
        return False
    return _API_KEY_ACCESS_RANK[api_key.access] >= _API_KEY_ACCESS_RANK[needed]


def api_auth(request):
    """Return (user, token_session) for this request, and set request.api_key.

    Requests carrying X-Session-Token authenticate exclusively through the
    allauth session-token strategy (session-key token) plus Django's own
    session validation (auth hash incl. session_version and fallback
    secrets); a missing or invalid token never falls back to the browser
    cookie session. Raises PermissionDenied when unauthenticated.

    Requests carrying a Bearer Authorization header authenticate
    exclusively as an API key (clipshelf.models.ApiKey): no cookie and no
    session token is read. _is_bearer_auth names the key path for this
    check and api_csrf, so the gates cannot differ: a header naming
    another scheme — a reverse proxy's forwarded Basic credentials, for
    example — is not a key attempt; it is ignored and the session-token
    or cookie path decides, with the api_csrf same-site checks in force.
    A valid key authenticates regardless of the per-address fail budget
    (API_KEY_FAIL_RATE): its secret carries 256 random bits, so the budget
    guards load, not guessing, and one client's failed attempts never
    invalidate another client's key at the same address. An invalid
    credential — malformed credential, unknown or revoked key, past
    expiry, inactive or unverified owner, an owner whose session_version
    moved since the key was created — spends the budget and raises
    PermissionDenied, or ApiError(429) once the budget is gone. On success
    request.api_key holds the ApiKey row,
    token_session is None, and api_guard still enforces the route
    allowlist (API_KEY_ALLOWLIST) before the view runs.

    token_session is the session the token names, or None for cookie and
    key sessions. Callers that keep allauth bookkeeping for token clients
    (admin reauthentication) run their view against it, then restore the
    original session so SessionMiddleware never leaks the token session as
    a Set-Cookie.
    """
    request.api_key = None
    if _is_bearer_auth(request):
        # Key-only path: a Bearer attempt never falls back to the
        # cookie or session-token paths, so a bad key cannot ride ambient
        # browser authority. The budget never gates the lookup:
        # _api_key_user checks the key first, spends the budget only for
        # an invalid credential, and answers 429 over an exhausted budget.
        request.api_key = _api_key_user(request)
        return request.api_key.user, None
    strategy = headless_settings.TOKEN_STRATEGY
    session = None
    token = strategy.get_session_token(request)
    if token:
        session = strategy.lookup_session(token)
        if session is None:
            raise PermissionDenied
        original = request.session
        request.session = session
        try:
            user = django_get_user(request)
        finally:
            # Restore the browser session so SessionMiddleware never leaks
            # the token session as a Set-Cookie.
            request.session = original
            request.META["CSRF_COOKIE_NEEDS_UPDATE"] = False
    else:
        user = request.user
    if not user.is_authenticated or not user.is_active:
        raise PermissionDenied
    if not EmailAddress.objects.filter(
        user=user, email__iexact=user.email, verified=True
    ).exists():
        raise PermissionDenied
    return user, session


def create_admin(email, password=None, *, verified=False):
    """Create or promote the application administrator for `email`.

    Returns (user, created). The user always ends up with
    ``is_app_admin=True`` and a primary EmailAddress row for the address;
    `password` sets a usable password, `verified` marks the address verified.
    """
    User = get_user_model()
    with transaction.atomic():
        user = User.objects.filter(email__iexact=email).first()
        created = False
        if user is None:
            base = re.sub(r"[^a-z0-9_.-]+", "", email.split("@")[0].lower()) or "clipshelf"
            username, n = base, 1
            while User.objects.filter(username__iexact=username).exists():
                username = f"{base}-{n}"
                n += 1
            user = User.objects.create_user(username=username, email=email)
            created = True  # unusable password: operator or user sets it via the framework
        user.is_app_admin = True
        user.save(update_fields=["is_app_admin"])
        address = EmailAddress.objects.filter(user=user).first()
        if address is None:
            address = EmailAddress(user=user, email=email, primary=True, verified=False)
            address.save()
        if password is not None:
            user.set_password(password)
            # set_password bumps session_version on a real change; carry the
            # bump or the account's keys would survive the new credential.
            user.save(update_fields=["password", "session_version"])
        if verified:
            address.verified = True
            address.save()
    return user, created


_csrf_middleware = CsrfViewMiddleware(lambda request: None)


def api_multipart(view_func):
    """Mark an API view that consumes multipart/form-data uploads.

    The default-on check in api_csrf requires application/json on cookie
    requests that carry a body; only views marked here may take
    multipart/form-data instead. The import upload is the only consumer.
    """
    view_func.csrf_multipart_ok = True
    return view_func


def _same_origin_ok(request) -> bool:
    """True when the fetch metadata proves this request stays on this origin.

    SameSite=Lax cannot provide that proof: a page on another port or
    subdomain is same-site, and the browser still sends the session
    cookie. Browsers set Sec-Fetch-Site on unsafe requests and add Origin
    to fetch and XHR posts; either header naming another origin rejects
    the request. Both headers absent allows the request: non-browser
    clients carry no ambient cookies, and old browsers without these
    headers stay a residual risk for deployments that run without
    CLIPSHELF_CSRF=1.
    """
    fetch_site = request.headers.get("Sec-Fetch-Site")
    if fetch_site is not None and fetch_site not in ("same-origin", "none"):
        return False
    origin = request.headers.get("Origin")
    if origin:
        try:
            parts = urlsplit(origin)
        except ValueError:
            return False
        if parts.scheme != request.scheme or parts.netloc.lower() != request.get_host().lower():
            return False
    return True


def _body_type_ok(request, view_func) -> bool:
    """True when a body-carrying cookie request names an accepted type.

    json_body parses the raw body whatever its Content-Type, so a
    text/plain body is reachable for a no-cors fetch, which needs no CORS
    preflight. A body without the explicit JSON type is rejected;
    multipart/form-data is accepted only on views marked with
    api_multipart. Requests without a body carry nothing to forge and
    pass; the origin check still covers them.
    """
    if not request.body:
        return True
    media_type = request.headers.get("Content-Type", "").split(";")[0].strip().lower()
    if media_type == "application/json":
        return True
    return media_type == "multipart/form-data" and getattr(
        view_func, "csrf_multipart_ok", False
    )


def api_csrf(view_func):
    """Central CSRF entry for API views.

    Same-site defense runs on every deployment: a cookie request (no
    X-Session-Token or Authorization header) to an unsafe method must stay
    same-origin (_same_origin_ok) and, when it carries a body, name
    application/json or an api_multipart type (_body_type_ok); anything
    else answers 403 JSON. Token requests skip this; the header must be a
    valid session token, enforced by api_auth.

    A request with a Bearer Authorization header skips these checks too:
    no browser form or no-cors fetch can set a custom header, and a
    cross-site scripted request needed this origin's CORS approval to
    send it. The skip grants nothing by itself — the credential must
    still validate in api_auth, whose key path never reads cookies. A
    non-Bearer Authorization header skips nothing: browsers attach
    cached Basic credentials (a reverse proxy's login, for example) to
    their own cross-origin form posts, so such a request is a cookie
    request and keeps the full checks.

    On top, Django's maintained CSRF verification is opt-in
    (``CLIPSHELF_CSRF=1``): the default deployment is plain HTTP on a LAN
    behind a VPN, and ``SESSION_COOKIE_SAMESITE="Lax"`` plus the same-site
    checks above keep cookie mutations safe by default. When enabled, the
    csrf_exempt view's unsafe cookie requests are also run through that
    verification.
    """

    @wraps(view_func)
    def wrapped(request, *args, **kwargs):
        if (
            request.method not in _SAFE_METHODS
            and not request.headers.get("x-session-token")
            and not _is_bearer_auth(request)
        ):
            if not _same_origin_ok(request) or not _body_type_ok(request, view_func):
                return JsonResponse({"detail": "CSRF verification failed."}, status=403)
            if getattr(django_settings, "CLIPSHELF_CSRF", False):
                rejected = _csrf_middleware.process_view(request, view_func, args, kwargs)
                if rejected is not None:
                    return JsonResponse({"detail": "CSRF verification failed."}, status=403)
        return view_func(request, *args, **kwargs)

    wrapped.csrf_exempt = True
    return wrapped


def api_guard(request, run):
    """Shared /api wrapper core: authenticate, run run(), map its errors to
    JSON answers, and mark every response Cache-Control: no-store.

    run(user, token_session) returns the response. Auth runs before the
    caller's CSRF check (api_csrf), so unauthenticated requests answer 401
    and only authenticated unsafe requests ever reach CSRF verification.
    API-key requests additionally pass the deny-by-default route allowlist
    (_api_key_route_allowed) before the view runs.
    """
    try:
        user, token_session = api_auth(request)
    except ApiError as exc:
        # The key fail budget refuses with 429 (retry later); every other
        # unauthenticated cause stays 401.
        response = exc.response
    except PermissionDenied:
        response = json_error(401, detail="unauthenticated")
    else:
        request.user = user
        if request.api_key is not None and not _api_key_route_allowed(
            request, request.api_key
        ):
            # One answer whether or not the resource exists: no probe
            # learns which collection or entry a key may see.
            response = json_error(403, detail="forbidden")
        else:
            if request.api_key is not None:
                # Usage stamp only: .update() skips signals, and a concurrent
                # revoke merely loses one write, it cannot revive the row.
                ApiKey.objects.filter(pk=request.api_key.pk).update(
                    last_used_at=timezone.now()
                )
            original_session = request.session
            if token_session is not None:
                # A session-token client runs against the session its token
                # names: allauth bookkeeping (reauthentication records) then
                # reads and persists the token user's own state, and a
                # browser cookie that happens to ride along can never vouch
                # for the token user. Restored below, so SessionMiddleware
                # never leaks the token session as a Set-Cookie.
                request.session = token_session
            try:
                response = run(user, token_session)
            except ApiError as exc:
                response = exc.response
            except ValidationError as exc:
                conflict = getattr(exc, "code", None) == "conflict"
                response = json_error(
                    409 if conflict else 400,
                    detail=vmessage(exc),
                )
            except PermissionDenied:
                response = json_error(403, detail="forbidden")
            except Http404:
                response = json_error(404, detail="no such resource")
            except MultiPartParserError:
                response = json_error(400, detail="malformed multipart body")
            except RequestDataTooBig:
                response = json_error(413, detail="request body too large")
            finally:
                if token_session is not None:
                    request.session = original_session
                    if token_session.modified:
                        token_session.save()
    response["Cache-Control"] = "no-store"
    return response


def has_recent_reauthentication(request) -> bool:
    """True when request.user's own session carries a framework
    authentication record within allauth's REAUTHENTICATION_TIMEOUT.

    allauth binds the session's records to the user it authenticated there:
    get_authentication_records answers [] unless they belong to
    request.user, so a fresh login of another account (a cookie standing
    next to an X-Session-Token header) can never vouch for this user.
    """
    timeout = account_settings.REAUTHENTICATION_TIMEOUT
    now = time.time()
    return any(
        record.get("at", 0) >= now - timeout
        for record in get_authentication_records(request, request.user)
    )


def require_reauth(request, body) -> None:
    """Sensitive settings and admin actions need recent framework
    reauthentication, or the user's current password in reauth_password."""
    if has_recent_reauthentication(request):
        return
    password = body.get("reauth_password")
    if password:
        if not account_ratelimit.consume(
            request, action="reauthenticate", user=request.user
        ):
            raise ApiError(429, detail="too_many_reauth_attempts")
        if get_adapter(request).reauthenticate(request.user, password):
            # Mirror allauth's own reauthentication bookkeeping so follow-up
            # sensitive calls inside the timeout window need no password.
            record_authentication(
                request, request.user, method="password", reauthenticated=True
            )
            return
    raise ApiError(403, detail="reauthentication_required")


class HeadlessBodyLimitMiddleware:
    """Answers 413 for a /_allauth/ body above api.MAX_BODY_BYTES before
    any view or later middleware reads it, directly after
    SecurityMiddleware so the HTTPS redirect and the HSTS header still
    apply to the refused request. allauth's headless restkit parses the
    full body with json.loads before its own input checks, and one ~32 MiB
    parse costs ~800 MiB of process memory. DATA_UPLOAD_MAX_MEMORY_SIZE
    must keep the 32 MiB import ceiling, so the headless prefix carries
    this earlier cap instead. Waitress frames every delivered body with
    CONTENT_LENGTH (it de-chunks chunked requests first), and an unframed
    WSGI body reads as empty through Django's LimitedStream. The header
    check therefore covers every path where attacker bytes can reach
    request.body."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.path.startswith("/_allauth/"):
            try:
                length = int(request.META.get("CONTENT_LENGTH", ""))
            except ValueError:
                length = 0
            if length > MAX_BODY_BYTES:
                return json_error(413, detail="request body too large")
        return self.get_response(request)


def _csrf_protect_allauth(patterns):
    # Applies the token check to every allauth browser view even with
    # CLIPSHELF_CSRF off, like @csrf_protect on setup_view: SameSite=Lax
    # cannot stop a cross-site login POST, because the request needs no
    # existing cookie. Headless views (allauth.headless.urls) keep their
    # session-token authentication and stay out of this.
    for pattern in patterns:
        if getattr(pattern, "callback", None) is not None:
            pattern.callback = csrf_protect(pattern.callback)
    return patterns


account_urlpatterns = [
    path("accounts/", include(_csrf_protect_allauth(allauth_account_urlpatterns))),
    path("_allauth/", include("allauth.headless.urls")),
    path("invite/<str:token>", invite_view, name="clipshelf_invite"),
    path(
        "collections/invitations/<str:token>",
        collection_invite_view,
        name="clipshelf_collection_invite",
    ),
]
