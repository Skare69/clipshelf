"""Re-queue delivery for collection invitation mail a stopped process never sent."""
import secrets

from django.core.management.base import BaseCommand
from django.utils import timezone

from clipshelf import accounts, models


class Command(BaseCommand):
    help = (
        "Re-queue one delivery attempt for live, stamped, unaccepted collection "
        "invitations whose mail stamp is older than the resend cooldown: a process "
        "that stopped between the stamp and the send left them unsent. Pairs still "
        "inside the 10-minute cooldown are only reported."
    )

    def handle(self, *args, **options):
        now = timezone.now()
        candidates = (
            models.CollectionInvitation.objects.filter(
                accepted_by__isnull=True,
                mailed_at__isnull=False,
                mailed_at__lte=now - accounts.COLLECTION_INVITE_MAIL_COOLDOWN,
                expires_at__gt=now,
            )
            .select_related("collection")
            .order_by("collection_id", "email", "mailed_at")
        )
        groups = {}
        for row in candidates:
            groups.setdefault((row.collection_id, row.email.lower()), []).append(row)

        in_window = {}
        for entry in (
            models.CollectionInvitation.objects.filter(
                accepted_by__isnull=True,
                mailed_at__gt=now - accounts.COLLECTION_INVITE_MAIL_COOLDOWN,
                expires_at__gt=now,
            )
            .order_by("mailed_at")
            .values("mailed_at", "collection_id", "email")
        ):
            key = (entry["collection_id"], entry["email"].lower())
            in_window.setdefault(key, entry["mailed_at"])

        def _inline(fn):
            fn()

        requeued = delivered = not_delivered = 0
        printed = set()
        for key in sorted(groups):
            row = min(groups[key], key=lambda item: item.mailed_at)
            email = row.email
            collection_id = row.collection_id
            stamp = in_window.get(key)
            if stamp is not None:
                printed.add(key)
                self.stdout.write(
                    f"{email} (collection {collection_id}): inside the 10-minute resend "
                    f"cooldown; rerun after {(stamp + accounts.COLLECTION_INVITE_MAIL_COOLDOWN).isoformat()}"
                )
                continue
            token = secrets.token_urlsafe(32)
            invitation = models.CollectionInvitation.objects.create(
                collection=row.collection,
                email=row.email,
                token_hash=accounts.invitation_token_hash(token),
                created_by=row.collection.owner,
                expires_at=now + accounts.INVITATION_TTL,
            )
            accounts.queue_collection_invitation_mail(
                row.email,
                token,
                row.collection_id,
                row.collection.name,
                row.collection.owner,
                deliver=_inline,
            )
            invitation.refresh_from_db(fields=["mailed_at"])
            requeued += 1
            if invitation.mailed_at:
                delivered += 1
                self.stdout.write(f"delivered invitation to {email} (collection {collection_id})")
            else:
                not_delivered += 1
                self.stdout.write(
                    f"not delivered to {email} (collection {collection_id}): "
                    "see the server log for the delivery job's decision"
                )

        silent = [stamp for key, stamp in in_window.items() if key not in printed]
        if silent:
            rerun = min(silent) + accounts.COLLECTION_INVITE_MAIL_COOLDOWN
            self.stdout.write(
                f"{len(silent)} mailbox(es) still inside the 10-minute resend cooldown; "
                f"rerun after {rerun.isoformat()}"
            )
        self.stdout.write(self.style.SUCCESS(
            f"requeued {requeued} invitation(s): {delivered} delivered, "
            f"{not_delivered} not delivered"))
