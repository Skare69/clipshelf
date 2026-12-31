"""Core Clipshelf domain models (rev. 3).

Accounts, collections, captures, jobs, entries, contributions, scoped history,
retained assets, server settings, invitations, personal API keys, and import
records. All authorization lives in clipshelf.services; models stay plain
persistence.
"""
import hashlib
import secrets
import uuid
from datetime import timedelta

from django.conf import settings
from django.contrib.auth.hashers import check_password, is_password_usable, make_password
from django.contrib.auth.models import AbstractUser
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models, transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.utils.translation import gettext_lazy as _

from clipshelf import lib, transcription

# Omitted-value sentinel for ServerSettings.resolve; distinct from an explicit
# empty string, which clears the key.
_UNSET = object()


class User(AbstractUser):
    """Application user. Email is the login identity; username stays for the
    framework. session_version participates in the session auth hash so an
    explicit bump invalidates BOTH browser and allauth mobile sessions."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    email = models.EmailField(_("email address"), unique=True)
    is_app_admin = models.BooleanField(
        default=False,
        help_text="Application administrator (restricted role, not a Django superuser).",
    )
    session_version = models.IntegerField(default=1)
    default_collection = models.ForeignKey(
        "clipshelf.Collection",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="default_for_users",
    )

    _session_auth_salt = "clipshelf.models.User.session_auth_hash"

    class Meta(AbstractUser.Meta):
        constraints = [
            models.UniqueConstraint(
                models.functions.Lower("email"),
                name="clipshelf_user_email_ci_unique",
            )
        ]

    def save(self, *args, **kwargs):
        self.email = (self.email or "").strip().lower()
        super().save(*args, **kwargs)

    def set_password(self, raw_password):
        # Django's transparent hash upgrade in check_password routes through
        # here too, with the SAME raw password that just verified — its
        # documented rule: "Password hash upgrades shouldn't be considered
        # password changes". Verify against the stored hash first, so only
        # a real credential change moves the revocation counter.
        same_credential = bool(
            raw_password
            and is_password_usable(self.password)
            and check_password(raw_password, self.password)
        )
        super().set_password(raw_password)
        if self.pk is not None and not same_credential:
            # A real credential change on an existing account rides
            # session_version: browser sessions, mobile token sessions and
            # API keys all fold that counter, so they end together. The
            # transparent upgrade never bumps, and its
            # save(update_fields=["password"]) could not carry a bump anyway.
            self.session_version += 1

    def check_password(self, raw_password):
        """Framework password check. Django's transparent hash upgrade calls
        the setter with the SAME raw password and saves a replacement hash;
        that save must never resurrect a credential that a recovery, reset or
        reactivation replaced meanwhile, so the upgrade writes only while the
        verified hash is still the stored one."""
        def setter(raw_password):
            if self.pk is None:
                return
            replacement = make_password(raw_password)
            replaced = type(self).objects.filter(
                pk=self.pk, password=self.password
            ).update(password=replacement)
            if replaced:
                self.password = replacement
        return check_password(raw_password, self.password, setter)

    def _session_hash_value(self):
        # Salt covers password AND version: either change invalidates sessions.
        return f"{self.session_version}:{self.password}"

    def get_session_auth_hash(self):
        return salted_hmac(
            self._session_auth_salt, self._session_hash_value(), algorithm="sha256"
        ).hexdigest()

    # Django 5.2 calls this exact name (singular, a generator) when the
    # primary key fails to verify a session hash.
    def get_session_auth_fallback_hash(self):
        for secret in settings.SECRET_KEY_FALLBACKS:
            yield salted_hmac(
                self._session_auth_salt,
                self._session_hash_value(),
                secret=secret,
                algorithm="sha256",
            ).hexdigest()


class Collection(models.Model):
    class Kind(models.TextChoices):
        PERSONAL = "personal", "Personal"
        SHARED = "shared", "Shared"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=200)
    kind = models.CharField(max_length=16, choices=Kind.choices, default=Kind.SHARED)
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="owned_collections"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["owner"],
                condition=Q(kind="personal"),
                name="clipshelf_collection_personal_owner_unique",
            )
        ]

    def __str__(self):
        return f"{self.name} ({self.kind})"


class Membership(models.Model):
    """Explicit membership of a shared collection. Owners are implicit members."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    collection = models.ForeignKey(Collection, on_delete=models.CASCADE, related_name="memberships")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="memberships")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["collection", "user"], name="clipshelf_membership_unique"
            )
        ]

    def __str__(self):
        return f"{self.user_id} in {self.collection_id}"


class Capture(models.Model):
    """Accepted durable share. Acceptance fields are immutable once stored."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="captures")
    client_request_id = models.UUIDField()
    raw_text = models.TextField()
    requested_collection_id = models.UUIDField(null=True, blank=True)  # what was asked, not an FK
    collection = models.ForeignKey(Collection, on_delete=models.PROTECT, related_name="captures")
    follow = models.ForeignKey(
        "clipshelf.FollowedSource", null=True, blank=True,
        on_delete=models.SET_NULL, related_name="captures",
    )
    request_hash = models.CharField(max_length=64)
    received_at = models.DateTimeField(auto_now_add=True)
    notice = models.TextField(blank=True, default="")

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "client_request_id"],
                name="clipshelf_capture_user_request_unique",
            )
        ]

    def __str__(self):
        return f"{self.client_request_id} by {self.user_id}"


class Job(models.Model):
    class State(models.TextChoices):
        QUEUED = "queued", "Queued"
        RUNNING = "running", "Running"
        RETRY = "retry", "Retry"
        BLOCKED = "blocked", "Blocked"
        DONE = "done", "Done"

    class AcquisitionStatus(models.TextChoices):
        PENDING = "pending", "Pending"
        COMPLETE = "complete", "Complete"
        PARTIAL = "partial", "Partial"
        BLOCKED = "blocked", "Blocked"
        ERROR = "error", "Error"

    class InterpretationStatus(models.TextChoices):
        PENDING = "pending", "Pending"
        COMPLETE = "complete", "Complete"
        BLOCKED = "blocked", "Blocked"
        ERROR = "error", "Error"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    capture = models.ForeignKey(Capture, on_delete=models.CASCADE, related_name="jobs")
    collection = models.ForeignKey(Collection, on_delete=models.PROTECT, related_name="jobs")
    url = models.CharField(max_length=lib.MAX_URL_LENGTH)
    final_url = models.CharField(max_length=lib.MAX_URL_LENGTH, blank=True, default="")
    state = models.CharField(max_length=16, choices=State.choices, default=State.QUEUED)
    acquisition = models.CharField(
        max_length=16, choices=AcquisitionStatus.choices, default=AcquisitionStatus.PENDING
    )
    interpretation = models.CharField(
        max_length=16, choices=InterpretationStatus.choices, default=InterpretationStatus.PENDING
    )
    attempts = models.PositiveIntegerField(default=0)
    retry_at = models.DateTimeField(null=True, blank=True)
    source = models.JSONField(default=dict, blank=True)
    findings = models.JSONField(default=dict, blank=True)
    warnings = models.JSONField(default=list, blank=True)
    # Material URL fetch state for this acquisition: None until the one fetch
    # round ran; afterwards the sorted failed URL forms, reused on later
    # attempts instead of re-fetching (fetch counters are public signals).
    url_failures = models.JSONField(default=None, null=True, blank=True)
    # LLM token spend summed over every model call of every attempt, from
    # the endpoint's usage fields (0 when the endpoint reports none).
    prompt_tokens = models.PositiveBigIntegerField(default=0)
    completion_tokens = models.PositiveBigIntegerField(default=0)
    error = models.TextField(blank=True, default="")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["capture", "url"], name="clipshelf_job_capture_url_unique")
        ]
        indexes = [models.Index(fields=["state", "retry_at"], name="clipshelf_job_state_retry_idx")]

    @property
    def active(self) -> bool:
        """Queued/running/retry: owned by the scheduler, never retryable."""
        return self.state in {self.State.QUEUED, self.State.RUNNING, self.State.RETRY}

    @property
    def terminal(self) -> bool:
        """Shelved as a link: done, interpretation blocked, no error — the
        worker's terminal-host path. The page was never read, so nothing was
        withheld and the operator need not look at it."""
        return (
            self.state == self.State.DONE
            and self.interpretation == self.InterpretationStatus.BLOCKED
            and not self.error
        )

    @property
    def needs_attention(self) -> bool:
        """Blocked as a whole, or a failed stage on a job the scheduler has
        stopped working on; active jobs answer for themselves via retry.
        Terminal-host jobs are shelved, not attention-seeking."""
        return (
            not self.active
            and not self.terminal
            and (
                self.state == self.State.BLOCKED
                or self.acquisition
                in {self.AcquisitionStatus.BLOCKED, self.AcquisitionStatus.ERROR}
                or self.interpretation
                in {self.InterpretationStatus.BLOCKED, self.InterpretationStatus.ERROR}
            )
        )

    GUARDRAIL_PREFIXES = (
        "interpreter-directed content detected",
        "findings withheld:",
    )
    SCREENING_PREFIX = "screening"

    @property
    def guardrail(self) -> bool:
        """Currently blocked by the screening guard rail. State-scoped: a
        retried job requeues with the old error still on the row."""
        return self.state == self.State.BLOCKED and self.error.startswith(
            self.GUARDRAIL_PREFIXES)

    @property
    def screening_warnings(self) -> list:
        """Screening-related warnings, deduplicated the way the payload shows
        all warnings (rows written before the write-side cap can repeat)."""
        return [w for w in dict.fromkeys(self.warnings or [])
                if isinstance(w, str) and w.startswith(self.SCREENING_PREFIX)]

    @property
    def can_retry(self) -> bool:
        """False while queued/running; every other valid state may reprocess."""
        return not self.active

    MAX_ATTEMPTS = 5

    # Blocked error marker for missing LLM settings: worker.py writes it,
    # _claimable_jobs re-claims those jobs once config exists, and the
    # per-user pending-job bound in services counts them for the same
    # reason. CONFIG_ERROR moved here from worker.py, like MAX_ATTEMPTS.
    CONFIG_ERROR = "llm-not-configured"

    @staticmethod
    def backoff(attempts) -> timedelta:
        return timedelta(seconds=min(30 * 2 ** max(0, attempts - 1), 3600))

    # Lifecycle transitions: the one owner of every state rewrite. Callers own
    # transactions (select_for_update/atomic); these own the field rules and
    # full-row save, because callers legitimately stage other columns
    # (findings, source, warnings) before transitioning.

    def mark_running(self):
        self.state = self.State.RUNNING
        self.retry_at = None
        self.save()

    def defer(self, delay, error):
        """Back to queued with a scheduled retry and an explanatory error.
        Pause cycles spend the attempt budget, so a permanently paused job
        blocks at the cap instead of deferring forever."""
        self.attempts = (self.attempts or 0) + 1
        self.error = error
        if self.attempts >= self.MAX_ATTEMPTS:
            self.state = self.State.BLOCKED
            self.retry_at = None
        else:
            self.state = self.State.QUEUED
            self.retry_at = timezone.now() + delay
        self.save()

    def mark_blocked(self, error=None, interpretation=None):
        """Terminal scheduled state: no retry is pending, so retry_at clears.
        Deterministic blocks pass interpretation; error=None keeps the row's
        existing message."""
        self.state = self.State.BLOCKED
        self.retry_at = None
        if error is not None:
            self.error = error
        if interpretation is not None:
            self.interpretation = interpretation
        self.save()  # full row: callers may stage findings/source/warnings first

    def mark_done(self, error="", interpretation=None, warnings=None):
        """Terminal success; the terminal-host variant passes
        interpretation=BLOCKED (job.terminal, not needs_attention).
        warnings=None keeps the row's list."""
        self.state = self.State.DONE
        self.error = error
        self.interpretation = (interpretation if interpretation is not None
                               else self.InterpretationStatus.COMPLETE)
        if warnings is not None:
            self.warnings = warnings
        self.save()  # full row: services stages findings before calling

    def fail(self, exc):
        """One failed attempt: bounded retries with backoff, then blocked."""
        self.attempts = (self.attempts or 0) + 1
        self.error = (str(exc) or exc.__class__.__name__)[:2000]
        if self.attempts >= self.MAX_ATTEMPTS:
            self.state = self.State.BLOCKED
            self.retry_at = None
        else:
            self.state = self.State.RETRY
            self.retry_at = timezone.now() + self.backoff(self.attempts)
        self.save()

    def requeue(self):
        """Operator reprocess; reset finished stages, but refuse in-flight work."""
        if not self.can_retry:
            raise ValueError("job is already queued or running")
        self.state = self.State.QUEUED
        self.retry_at = None
        if self.acquisition in {self.AcquisitionStatus.BLOCKED, self.AcquisitionStatus.ERROR}:
            self.acquisition = self.AcquisitionStatus.PENDING
        self.interpretation = self.InterpretationStatus.PENDING
        self.url_failures = None
        # Operator Retry re-runs local transcription that failed or heard nothing.
        metadata = (self.source or {}).get("metadata")
        if isinstance(metadata, dict) and transcription.MARKER in metadata:
            self.source = {**self.source, "metadata": {
                k: v for k, v in metadata.items() if k != transcription.MARKER}}
        self.save()

    def __str__(self):
        return f"{self.url} [{self.state}]"


class Entry(models.Model):
    """One library item per collection: a link (canonical URL) or a prompt
    (normalized digest). Deduplication is collection-scoped only."""

    class Kind(models.TextChoices):
        LINK = "link", "Link"
        PROMPT = "prompt", "Prompt"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    collection = models.ForeignKey(Collection, on_delete=models.CASCADE, related_name="entries")
    kind = models.CharField(max_length=16, choices=Kind.choices, default=Kind.LINK)
    key = models.CharField(max_length=lib.MAX_URL_LENGTH)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["collection", "kind", "key"], name="clipshelf_entry_unique"
            )
        ]

    def __str__(self):
        return f"{self.kind}:{self.key[:60]}"


class Contribution(models.Model):
    """A member's provenance inside an entry. Metadata lives PER contribution;
    serialization merges only the contributions remaining in the collection."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    entry = models.ForeignKey(Entry, on_delete=models.CASCADE, related_name="contributions")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="contributions")
    capture = models.ForeignKey(Capture, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    job = models.ForeignKey(Job, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    origin = models.CharField(max_length=32, default="capture")
    data = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["entry", "user", "origin"], name="clipshelf_contribution_unique"
            )
        ]

    def __str__(self):
        return f"{self.user_id} -> {self.entry_id}"


class History(models.Model):
    """Collection+user scoped seen/alias/tombstone history. A private user's
    seen row can never suppress another member's contribution."""

    class Kind(models.TextChoices):
        SEEN = "seen", "Seen"
        REMOVED = "removed", "Removed"
        ALIAS = "alias", "Alias"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    collection = models.ForeignKey(Collection, on_delete=models.CASCADE, related_name="history")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="history")
    kind = models.CharField(max_length=16, choices=Kind.choices)
    url = models.CharField(max_length=lib.MAX_URL_LENGTH)
    target_url = models.CharField(max_length=lib.MAX_URL_LENGTH, blank=True, default="")
    data = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["collection", "user", "kind", "url"], name="clipshelf_history_unique"
            )
        ]

    def __str__(self):
        return f"{self.kind}:{self.url[:60]}"


class Asset(models.Model):
    """Retained source file. `collection` is the snapshot authorization at
    store time (never inferred from the job's later fallback)."""

    class Kind(models.TextChoices):
        PAGE = "page", "Page"
        IMAGE = "image", "Image"
        VIDEO = "video", "Video"
        AUDIO = "audio", "Audio"
        CAPTIONS = "captions", "Captions"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    job = models.ForeignKey(Job, on_delete=models.CASCADE, related_name="assets")
    collection = models.ForeignKey(Collection, on_delete=models.PROTECT, related_name="assets")
    path = models.CharField(max_length=1024)  # relative to settings.DATA_DIR, never served raw
    kind = models.CharField(max_length=16, choices=Kind.choices, default=Kind.PAGE)
    content_type = models.CharField(max_length=255, blank=True, default="")
    size = models.PositiveBigIntegerField(default=0)
    sha256 = models.CharField(max_length=64, blank=True, default="")
    position = models.PositiveIntegerField(default=0)

    def __str__(self):
        return f"{self.kind}:{self.path}"


class ServerSettings(models.Model):
    """Singleton row (pk=1). llm_api_key is write-only: never serialize it."""

    id = models.AutoField(primary_key=True)
    instance_id = models.UUIDField(default=uuid.uuid4, editable=False)
    llm_base_url = models.CharField(max_length=2048, blank=True, default="")
    llm_model = models.CharField(max_length=200, blank=True, default="")
    llm_api_key = models.CharField(max_length=2048, blank=True, default="")
    llm_concurrency = models.PositiveSmallIntegerField(
        default=2, validators=[MinValueValidator(1), MaxValueValidator(8)]
    )
    llm_verified_at = models.DateTimeField(null=True, blank=True)
    typesafe_api_key = models.CharField(max_length=2048, blank=True, default="")
    follow_poll_seconds = models.PositiveIntegerField(default=21600)
    follow_backfill_cap = models.PositiveSmallIntegerField(default=50)
    llm_output_tokens = models.PositiveIntegerField(
        default=4000, validators=[MinValueValidator(500), MaxValueValidator(8000)]
    )

    def save(self, *args, **kwargs):
        """Verification invalidation and endpoint key isolation live here, so
        every writer (admin API or direct model save) gets the same policy.
        typed_api_key=True marks a request-supplied key: it belongs to the
        (possibly new) endpoint and survives a move; the flag is consumed."""
        explicit_key = getattr(self, "typed_api_key", False)
        self.typed_api_key = False
        if not self._state.adding:
            update_fields = kwargs.get("update_fields")
            tracked = ("llm_base_url", "llm_model", "llm_api_key")
            fields = (
                tracked
                if update_fields is None
                else tuple(f for f in tracked if f in update_fields)
            )
            if fields:
                saved = dict(zip(
                    tracked,
                    ServerSettings.objects.filter(pk=self.pk)
                    .values_list(*tracked)
                    .first(),
                ))
                moved = "llm_base_url" in fields and not self.same_endpoint(
                    saved["llm_base_url"], self.llm_base_url
                )
                changed = moved or any(
                    saved[f] != getattr(self, f) for f in fields if f != "llm_base_url"
                )
                if changed:
                    self.llm_verified_at = None  # actual change: capability check must rerun
                # A key explicitly re-entered for the new endpoint stays; only
                # one carried over unchanged from the old endpoint is isolated.
                stale_key = (
                    moved
                    and self.llm_api_key == saved.get("llm_api_key")
                    and not explicit_key
                )
                if stale_key:
                    self.llm_api_key = ""  # a stored key belongs to its old endpoint
                if changed and update_fields is not None:
                    touched = set(update_fields)
                    touched.add("llm_verified_at")
                    if stale_key:
                        touched.add("llm_api_key")
                    kwargs["update_fields"] = touched
        super().save(*args, **kwargs)

    @staticmethod
    def same_endpoint(a: str, b: str) -> bool:
        """Trailing slashes never make a different endpoint."""
        return (a or "").rstrip("/") == (b or "").rstrip("/")

    def resolve(self, *, base_url=None, model=None, api_key=_UNSET):
        """Effective (base_url, model, api_key) shared by save/check/list.

        Omitted values fall back to the saved ones; a stored key is reused only
        for the same endpoint (trailing-slash normalized); an explicit empty
        key clears it. The returned api_key is None when no credentials apply.
        Pure read: preview endpoints consume it without persisting anything.
        """
        base_url = (base_url if base_url is not None else self.llm_base_url or "").strip()
        model = (model if model is not None else self.llm_model or "").strip()
        if api_key is _UNSET:
            api_key = self.llm_api_key if self.same_endpoint(base_url, self.llm_base_url) else ""
        return base_url, model, (api_key or "") or None

    @property
    def llm_configured(self):
        """Saved base URL and model are both set; safe to expose."""
        return bool(self.llm_base_url.strip() and self.llm_model.strip())

    def llm_config(self):
        """Trusted server-side config for worker/interpretation calls only.
        NEVER return this from an API response."""
        return {
            "base_url": self.llm_base_url,
            "model": self.llm_model,
            "api_key": self.llm_api_key,
            "output_tokens": self.llm_output_tokens,
        }

    def __str__(self):
        return f"ServerSettings {self.instance_id}"


class Invitation(models.Model):
    """Administrator-issued signup invitation. Only the token hash is stored."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    email = models.EmailField()
    token_hash = models.CharField(max_length=64, unique=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="invitations_created")
    expires_at = models.DateTimeField()
    used_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="invitations_used")
    used_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"Invite {self.email}"


class CollectionInvitation(models.Model):
    """Owner-issued shared-collection invitation.

    Only the token hash is stored; membership materializes when the invitee
    redeems the mailed link as the account owning that exact mailbox. The
    member endpoint answers every probe with the same uniform 202, so this
    table — not any API response — is the only trace of who was invited.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    collection = models.ForeignKey(
        Collection, on_delete=models.CASCADE, related_name="member_invitations"
    )
    email = models.EmailField()
    token_hash = models.CharField(max_length=64, unique=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="member_invitations_created"
    )
    expires_at = models.DateTimeField()
    accepted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="member_invitations_accepted",
    )
    accepted_at = models.DateTimeField(null=True, blank=True)
    # Set by the delivery job after a successful send: the resend cooldown
    # reads this, never the response path; a failed send leaves it null.
    mailed_at = models.DateTimeField(null=True, blank=True)
    # The account the delivery job addressed. Member removal burns by this
    # account too: the mailed address can leave the account before removal
    # and come back after it, so the address alone cannot find the link.
    mailed_to = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="member_invitations_mailed",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"Member invite {self.email} -> {self.collection_id}"


class ImportRecord(models.Model):
    """Idempotency ledger for browser tiktok.json imports: one digest per user."""

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        RUNNING = "running", "Running"
        DONE = "done", "Done"
        ERROR = "error", "Error"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="import_records")
    input_digest = models.CharField(max_length=64)
    manifest = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "input_digest"], name="clipshelf_import_digest_unique"
            ),
        ]

    def update_manifest(self, updates):
        """Merge and save manifest fields under a row lock, so concurrent
        updates never lose fields. Two paths write `manifest` directly and
        bypass this merge: `worker._claim_imports` sets `status` on rows it
        already holds `select_for_update` locks on, and the `import_library`
        command replaces the whole manifest right after its own import
        created the record.

        Callers own the decision (which fields, which status); this owns the
        read-modify-write. The status strings live in Status; every writer
        passes a constant.
        """
        with transaction.atomic():
            record = ImportRecord.objects.select_for_update().get(pk=self.pk)
            manifest = dict(record.manifest)
            manifest.update(updates)
            record.manifest = manifest
            record.save(update_fields=["manifest"])

    def __str__(self):
        return f"Import {self.input_digest[:12]} by {self.user_id}"


class ImportRequest(models.Model):
    """Durable per-user binding of every accepted import request id to the
    ImportRecord that consumed it, including same-digest 200 retries. The
    database unique constraint is the only request-id uniqueness enforced
    under concurrent uploads; manifest["client_request_id"] is an
    informational copy, never a lookup path."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="import_requests")
    request_id = models.UUIDField()
    record = models.ForeignKey(ImportRecord, on_delete=models.CASCADE, related_name="request_bindings")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "request_id"], name="clipshelf_import_request_unique"
            ),
        ]

    def __str__(self):
        return f"{self.request_id} -> {self.record_id}"


class FollowedSource(models.Model):
    """One followed creator profile listed on a schedule. The URL is stored
    exactly as follows.validate_profile_url normalized it; uniqueness uses
    that form. last_check only ever moves on a successful listing."""

    class Platform(models.TextChoices):
        TIKTOK = "tiktok", "TikTok"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="followed_sources")
    platform = models.CharField(max_length=16, choices=Platform.choices, default=Platform.TIKTOK)
    profile_url = models.CharField(max_length=lib.MAX_URL_LENGTH)
    tag = models.CharField(max_length=100)
    enabled = models.BooleanField(default=True)
    full_backfill = models.BooleanField(default=False)
    backfill_done = models.BooleanField(default=False)
    last_check = models.DateTimeField(null=True, blank=True)
    next_check = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True, default="")
    failures = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "platform", "profile_url"],
                name="clipshelf_followedsource_user_platform_profile_unique",
            )
        ]

    def __str__(self):
        return f"{self.profile_url} [{self.tag}]"


class SeenPost(models.Model):
    """The never-twice ledger for a followed source: every listed post gets a
    row before anything is queued, so the unique constraint alone makes a
    double queue impossible under concurrent listings."""

    id = models.BigAutoField(primary_key=True)
    source = models.ForeignKey(FollowedSource, on_delete=models.CASCADE, related_name="seen_posts")
    post_id = models.CharField(max_length=64)
    post_url = models.CharField(max_length=lib.MAX_URL_LENGTH, blank=True, default="")
    seen_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["source", "post_id"], name="clipshelf_seenpost_source_post_unique"
            )
        ]

    def __str__(self):
        return f"{self.source_id}:{self.post_id}"


API_KEY_PREFIX = "clips_"


class ApiKey(models.Model):
    """A personal key an agent presents as ``Authorization: Bearer <secret>``.

    Only the SHA-256 hash is stored, like invitation tokens: a stolen
    database copy cannot hand out usable secrets, and revocation is a plain
    row delete. Each key also carries the owner's session_version of its
    creation moment (below); the gate in clipshelf.accounts refuses a key
    whose stored counter no longer matches the owner's current one, so a
    real credential change, recovery, disable or restore ends it even when
    no deleting signal ran. The prefix (the secret's first characters) lets secret
    scanners and the owner recognize a listed or leaked key without anyone
    ever holding the secret itself. Authorization is deny by default: the
    allowlist in clipshelf.accounts decides every route a key may reach.
    """

    class Access(models.TextChoices):
        READ = "read", "Read"
        READ_ADD = "read_add", "Read and add"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="api_keys")
    name = models.CharField(max_length=100)
    key_hash = models.CharField(max_length=64, unique=True)
    # The owner's session_version at creation. That counter moves only on a
    # real credential change (User.set_password), an admin recovery, a
    # disable or a restore — never on Django's transparent password-hash
    # upgrades or a SECRET_KEY rotation. A missing counter (a row that
    # predates 0013's backfill) refuses too — fail closed.
    bound_session_version = models.IntegerField(null=True, blank=True)
    prefix = models.CharField(max_length=16)
    access = models.CharField(max_length=16, choices=Access.choices, default=Access.READ)
    all_collections = models.BooleanField(default=True)
    collections = models.ManyToManyField(Collection, blank=True, related_name="api_keys")
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    expires_on = models.DateField(null=True, blank=True)

    @staticmethod
    def new_secret() -> str:
        # 256 bits of urlsafe entropy behind the scannable prefix. The raw
        # value is shown once at creation and never stored.
        return API_KEY_PREFIX + secrets.token_urlsafe(32)

    @staticmethod
    def hash_secret(raw: str) -> str:
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def __str__(self):
        # Only prefix and owner: the hash never reaches logs or reprs.
        return f"{self.prefix}… for {self.user_id}"
