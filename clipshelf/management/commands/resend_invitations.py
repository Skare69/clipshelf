"""Re-queue delivery for stamped collection invitation mail that may never have been sent."""
import secrets

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from clipshelf import accounts, models


def _mail_backend_name():
    """The short name of the configured mail backend: smtp, console, locmem."""
    parts = settings.EMAIL_BACKEND.split(".")
    return parts[-2] if len(parts) >= 2 else parts[-1]


class Command(BaseCommand):
    help = (
        "Re-queue one delivery attempt for live, stamped, unaccepted collection "
        "invitations whose stamp is older than the resend cooldown. The stamp "
        "cannot show whether the send happened, so a mailbox that already got "
        "its mail receives a second mail: run this only for mailboxes that "
        "report no mail. Pairs inside the 10-minute cooldown are only "
        "reported, with a rerun time."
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

        # Live rows whose stamp still holds the cooldown, per mailbox pair.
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
            in_window.setdefault(key, (entry["mailed_at"], entry["email"]))

        def _inline(fn):
            fn()

        def _report_cooldown(key, stamp, email):
            reported.add(key)
            self.stdout.write(
                f"{email} (collection {key[0]}): inside the 10-minute resend "
                f"cooldown; rerun after "
                f"{(stamp + accounts.COLLECTION_INVITE_MAIL_COOLDOWN).isoformat()}"
            )

        requeued = handed = not_sent = 0
        reported = set()
        backend = _mail_backend_name()
        for key in sorted(groups):
            row = min(groups[key], key=lambda item: item.mailed_at)
            email = row.email
            collection_id = row.collection_id
            stamp = in_window.get(key)
            if stamp is not None:
                _report_cooldown(key, stamp[0], email)
                continue
            # Re-read the row under a lock in the transaction that creates the
            # replacement: an owner revocation that landed after the scan
            # above must not grow a fresh, live invitation.
            with transaction.atomic():
                original = (
                    models.CollectionInvitation.objects.select_for_update()
                    .filter(
                        pk=row.pk,
                        accepted_by__isnull=True,
                        mailed_at__isnull=False,
                        expires_at__gt=timezone.now(),
                    )
                    .first()
                )
                if original is None:
                    self.stdout.write(
                        f"{email} (collection {collection_id}): invitation "
                        "revoked, accepted or expired since the scan; skipped"
                    )
                    continue
                token = secrets.token_urlsafe(32)
                invitation = models.CollectionInvitation.objects.create(
                    collection=row.collection,
                    email=row.email,
                    token_hash=accounts.invitation_token_hash(token),
                    created_by=row.collection.owner,
                    # The owner's deadline caps the replacement: a rerun must
                    # never extend the access the original invitation grants.
                    expires_at=original.expires_at,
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
                handed += 1
                if backend == "smtp":
                    self.stdout.write(
                        f"sent invitation to {email} (collection {collection_id})"
                    )
                else:
                    self.stdout.write(
                        f"invitation for {email} (collection {collection_id}) "
                        f"handed to the {backend} mail backend; no SMTP host "
                        "is configured"
                    )
            else:
                not_sent += 1
                self.stdout.write(
                    f"not sent to {email} (collection {collection_id}): "
                    "see the server log for the delivery job's decision"
                )

        # Pairs that only hold in-window rows: the same per-pair report, so a
        # mailbox invited to several collections gets one line per deadline.
        for key, (stamp, email) in sorted(in_window.items()):
            if key not in reported:
                _report_cooldown(key, stamp, email)
        self.stdout.write(self.style.SUCCESS(
            f"requeued {requeued} invitation(s): {handed} handed to the mail "
            f"backend, {not_sent} not sent"))
