"""Followed creator sources: URL validation, creation, tag suggestions, and
one check cycle.

A follow lists its TikTok profile on a schedule, queues only new posts
through the ordinary capture path, and records them in the SeenPost
ledger. The ledger row is the queue gate: the unique constraint decides
who wins a concurrent listing, and the row commits in the same
transaction as its capture, so a failed capture never consumes the
marker. The listing itself runs strictly outside any transaction.
"""
import itertools
import re
import uuid
import urllib.parse
from datetime import timedelta

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from clipshelf import acquisition, interpretation, lib, services
from clipshelf.lib import MAX_URL_LENGTH
from clipshelf.models import Capture, Contribution, FollowedSource, Job, SeenPost

# Stable duplicate marker; views map it to 409.
DUPLICATE = "duplicate follow"
TAG_SCAN_MAX = 1000  # newest contributions read for existing tags
# Interactive suggest path: a flat-playlist listing is one round trip, so
# the short bound answers failure fast instead of holding a web thread for
# the 900 s background ceiling.
SUGGEST_LISTING_TIMEOUT = 60


class LlmNotConfigured(Exception):
    """No LLM base URL or model is saved; views map it to 503."""


def validate_profile_url(url):
    """Canonical TikTok profile URL, or ValueError. Only tiktok.com hosts
    (lib.is_tiktok) whose path is exactly /@handle count, and only handles
    norm would leave alone: norm strips whole-URL whitespace and trailing
    punctuation before it splits the path, so a fragment-shielded tail
    ("…/@a. .#f") survives one norm but not a re-validation, and such a
    canonical form could never come back as itself. The canonical form pins
    the host, drops the query and lowercases the handle, so every www,
    bare-domain and case spelling of one profile is one follow. Uniqueness
    uses the returned form."""
    if not isinstance(url, str):
        raise ValueError("profile URL required")
    normalized = lib.norm(url)
    if not normalized or not lib.is_tiktok(normalized):
        raise ValueError("only tiktok.com profile URLs are supported")
    parts = urllib.parse.urlsplit(normalized)
    if (not re.fullmatch(r"/@[^/@]+", parts.path)
            or parts.path[-1].isspace() or parts.path[-1] in ".,;!"):
        raise ValueError("URL must point at a profile page (/@handle)")
    return urllib.parse.urlunsplit(
        ("https", "www.tiktok.com", parts.path.lower(), "", ""))


def create_follow(user, url, tag, full=False):
    """Create one follow for a user. Tag must be 1-100 characters after
    stripping; a duplicate user/profile row raises ValueError(DUPLICATE)."""
    profile_url = validate_profile_url(url)
    tag = str(tag or "").strip()
    if not tag or len(tag) > 100:
        raise ValueError("tag must be 1-100 characters")
    try:
        return FollowedSource.objects.create(
            user=user, platform=FollowedSource.Platform.TIKTOK,
            profile_url=profile_url, tag=tag, full_backfill=bool(full),
        )
    except IntegrityError:
        raise ValueError(DUPLICATE)


def follow_json(source):
    """JSON-safe follow row for the API."""
    return {
        "id": str(source.id),
        "platform": source.platform,
        "profile_url": source.profile_url,
        "tag": source.tag,
        "enabled": source.enabled,
        "full_backfill": source.full_backfill,
        "last_check": source.last_check.isoformat() if source.last_check else None,
        "next_check": source.next_check.isoformat() if source.next_check else None,
        "last_error": source.last_error,
        "created_at": source.created_at.isoformat(),
    }


def existing_tags(user):
    """The user's own tag vocabulary, newest first, each spelling once
    (case-insensitive): follow tags, then tags stored on contributions in
    collections the user can see. Bounded reads only."""
    tags = {}
    follow_tags = FollowedSource.objects.filter(user=user).order_by(
        "-created_at").values_list("tag", flat=True)
    stored = (Contribution.objects
              .filter(entry__collection__in=services.accessible_collections(user))
              .order_by("-created_at")
              .values_list("data__tags", flat=True)[:TAG_SCAN_MAX])
    for tag in itertools.chain(
            follow_tags[:interpretation.SUGGEST_EXISTING_MAX],
            (t for value in stored for t in services._stored_list(value))):
        if len(tags) >= interpretation.SUGGEST_EXISTING_MAX:
            break
        if isinstance(tag, str) and tag.strip():
            tags.setdefault(tag.strip().casefold(), tag.strip())
    return list(tags.values())


def suggest_tags(user, url):
    """Topic tag suggestions for one profile from the configured LLM. Raises
    ValueError (bad URL), LlmNotConfigured, acquisition.ListingError, or
    interpretation.InterpretationError/ConfigurationError. Saves nothing."""
    profile_url = validate_profile_url(url)
    settings = services.get_settings()
    if not settings.llm_configured:
        raise LlmNotConfigured(
            "No LLM is configured. An admin can set it up in Admin settings.")
    posts = acquisition.list_profile_posts(
        profile_url, timeout=SUGGEST_LISTING_TIMEOUT)
    titles = [post["title"] for post in posts if post["title"]]
    material = {"profile": urllib.parse.urlsplit(profile_url).path[1:],
                "post_titles": titles[:interpretation.SUGGEST_TITLES_MAX]}
    return interpretation.suggest_tags(material, settings.llm_config(),
                                       existing_tags(user))


def check_source(source, say=None):
    """One listing cycle for one followed source. Listing and capture
    failures write last_error and move next_check out by the backoff; success
    marks every listed post seen, queues the new candidates, and reschedules.
    Never raises for a listing or capture failure. Returns "ok", "error", or
    "missing": the worker claims an instance before the check, so an
    unfollow between claim and check leaves every schedule write with no row
    to update — the writes go through a filtered .update(), and zero updated
    rows mean the source is gone ("missing"), not a crash."""
    return _check_source(source, say)


def _fail_cycle(source, say, exc, event):
    """One failed cycle (listing or capture): last_error set, failures
    counted, next_check moved out by the backoff, last_check untouched.
    Returns False when the source row is gone (unfollowed mid-check), True
    after the write. The single UPDATE is atomic, so nothing from the failed
    cycle leaks into it. A message-less exception still names itself,
    because an empty last_error reads as healthy on the source row."""
    message = str(exc)[:500] or type(exc).__name__
    updated = FollowedSource.objects.filter(pk=source.pk).update(
        last_error=message,
        failures=source.failures + 1,
        next_check=timezone.now() + Job.backoff(source.failures + 1))
    if say:
        say(f"follow {source.id}: {event} ({message})")
    return bool(updated)


def _backfill_candidates(posts, cap, room, seen_ids):
    """The backfill queue candidates: the newest `room` not-yet-seen posts
    among the first `cap` listing positions, each post id once, order kept.
    The window never extends past the first `cap` positions, so seen-but-
    unqueued posts (malformed entries) and repeated ids can never pull a
    deeper post into the backfill; the room (the cap minus the posts
    earlier cycles of this backfill already queued) keeps the total at or
    below the cap across cycles."""
    if room <= 0:
        return []
    taken = []
    walked = set()
    for post in posts[:cap]:
        pid = post["id"]
        if pid in walked or pid in seen_ids:
            continue
        walked.add(pid)
        taken.append(post)
        if len(taken) >= room:
            break
    return taken


def _check_source(source, say):
    try:
        posts = acquisition.list_profile_posts(source.profile_url)
    except acquisition.ListingError as exc:
        if not _fail_cycle(source, say, exc, "listing failed"):
            return "missing"
        return "error"

    settings = services.get_settings()
    # The backfill decision reads pre-success state: the first listing queues
    # only the newest cap posts (the listing arrives newest first) unless the
    # follow asked for the whole window. Earlier cycles of an interrupted
    # backfill already queued posts; the room left under the cap goes to the
    # newest unseen members of the same window (_backfill_candidates).
    if source.backfill_done or source.full_backfill:
        candidates = posts
    else:
        room = settings.follow_backfill_cap - Capture.objects.filter(
            follow=source).count()
        seen_ids = set(source.seen_posts.values_list("post_id", flat=True))
        candidates = _backfill_candidates(posts,
                                          settings.follow_backfill_cap,
                                          room, seen_ids)
    candidate_ids = {post["id"] for post in candidates}

    queued = 0
    bound_hit = False
    try:
        for post in posts:
            try:
                with transaction.atomic():
                    try:
                        with transaction.atomic():
                            SeenPost.objects.create(
                                source=source, post_id=post["id"],
                                post_url=post["url"][:MAX_URL_LENGTH])
                    except IntegrityError:
                        # A concurrent listing won: the post is already
                        # handled. The inner atomic is a savepoint, so the
                        # outer block stays usable.
                        continue
                    if post["id"] not in candidate_ids:
                        continue
                    post_url = post["url"]
                    normalized = lib.norm(post_url)
                    if not normalized:
                        continue  # malformed entry: seen, never queued
                    try:
                        services._require_url(normalized)
                        # accept_capture re-admits the raw text, and norm
                        # drops the fragment and tracking params: control
                        # bytes there pass the check above, then fail the
                        # whole cycle in accept_capture. Skip such a post.
                        services._extract_urls(post_url)
                    except ValidationError:
                        continue
                    crid = uuid.uuid5(uuid.NAMESPACE_URL,
                                      f"{source.id}:{post['id']}")
                    services.accept_capture(source.user, crid, post_url, None,
                                            follow=source)
            except ValidationError as exc:
                if getattr(exc, "code", None) != "job_budget":
                    raise
                # The user holds MAX_PENDING_JOBS pending jobs: the marker
                # rolls back with its capture, so the post stays unseen and
                # queues on a later cycle once the backlog drains.
                bound_hit = True
                break
            # The marker and the capture committed together: the post is
            # queued.
            queued += 1
    except Exception as exc:
        # A capture failure rolls the marker back with its capture (nothing
        # consumed) and takes the listing-failure path. Without the backoff
        # write the source would stay due and the coordinator would re-list
        # in a tight loop; the next scheduled listing retries the post.
        if not _fail_cycle(source, say, exc, "capture failed"):
            return "missing"
        return "error"

    now = timezone.now()
    # A pending-job bound interrupted the backfill: it stays open, so the
    # next cycle re-applies the cap instead of queueing the whole listing.
    updated = FollowedSource.objects.filter(pk=source.pk).update(
        last_check=now, last_error="", failures=0,
        backfill_done=source.backfill_done or not bound_hit,
        next_check=now + timedelta(seconds=settings.follow_poll_seconds))
    if not updated:
        return "missing"  # unfollowed mid-check: nothing left to update
    if say:
        say(f"follow {source.id}: ok ({len(posts)} posts, {queued} queued)")
        if bound_hit:
            say(f"follow {source.id}: pending job bound reached; "
                "remaining posts queue on a later cycle")
    return "ok"
