"""Focused worker claim-order tests.

The per-user pending-job bound (services.MAX_PENDING_JOBS) reasons about one
shared FIFO, so the worker must claim jobs in arrival order. retry_at only
gates claimability: a due retry claims at its capture's arrival slot, never
behind every fresh job.
"""

from datetime import timedelta
from uuid import UUID

from django.test import TestCase
from django.utils import timezone

from clipshelf import services, worker
from clipshelf.models import Capture, Job
from clipshelf.test_accounts import make_user


def _uuid(n):
    return UUID(f"00000000-0000-0000-0000-{n:012d}")


class ClaimOrderTests(TestCase):
    """Three queued jobs in a known arrival order and one due retry: the
    claim order is arrival (capture received_at) order, not job id order,
    and a due retry does not wait behind the fresh jobs."""

    def test_claims_in_arrival_order_with_due_retry_at_its_arrival_slot(self):
        user = make_user("fifo@clipshelf.test")
        collection = services.personal_collection(user)
        now = timezone.now()
        captures = {}
        for name, minutes in (("c1", 40), ("c2", 30), ("c3", 20), ("c4", 10)):
            capture = Capture.objects.create(
                user=user, client_request_id=_uuid(minutes), raw_text="",
                collection=collection, request_hash="0" * 64)
            Capture.objects.filter(pk=capture.pk).update(
                received_at=now - timedelta(minutes=minutes))
            captures[name] = capture
        # Arrival order is c1 < c2 < c3 < c4. The job ids sort in the
        # opposite direction, so an id-ordered claim cannot pass.
        plan = [
            ("f1", captures["c1"], _uuid(4), None),
            ("r", captures["c2"], _uuid(3), now - timedelta(seconds=1)),
            ("f2", captures["c3"], _uuid(2), None),
            ("f3", captures["c4"], _uuid(1), None),
        ]
        jobs = {}
        for name, capture, jid, retry_at in plan:
            job = Job.objects.create(
                capture=capture, collection=collection,
                url=f"https://example.com/{name}", id=jid)
            if retry_at is not None:
                Job.objects.filter(pk=job.pk).update(
                    state=Job.State.RETRY, retry_at=retry_at)
            jobs[name] = job

        claimed = worker._claim_batch(4)

        self.assertEqual(
            [j.id for j in claimed],
            [jobs["f1"].id, jobs["r"].id, jobs["f2"].id, jobs["f3"].id])
