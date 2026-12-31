"""Re-queue one delivery attempt for one collection invitation."""
import os
import secrets

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from clipshelf import accounts, models


class Command(BaseCommand):
    help = (
        "Re-queue one delivery attempt for one collection and mailbox: "
        "resend_invitation --collection <uuid> --email <address>. The command "
        "invites the address again, as the owner would from the app, and runs "
        "the delivery job in place; the job applies the 10-minute resend "
        "cooldown. A stamp does not prove a delivery, so a mailbox can get a "
        "second mail."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--collection", required=True, help="the collection's UUID"
        )
        parser.add_argument(
            "--email", required=True, help="the invited mailbox address"
        )

    def handle(self, *args, **options):
        collection_id = options["collection"]
        email = options["email"]
        for name, value in (("collection", collection_id), ("email", email)):
            if not value or not value.strip():
                raise CommandError(f"--{name} requires a non-empty value")

        def _inline(fn):
            fn()

        now = timezone.now()
        # The owner decides who may be invited, so the locked read takes only
        # a live, unaccepted invitation that the collection's active owner
        # made, and the replacement is an owner invite again: one fresh
        # invitation with the normal TTL.
        with transaction.atomic():
            original = (
                models.CollectionInvitation.objects.select_for_update()
                .filter(
                    collection_id=collection_id,
                    email__iexact=email,
                    accepted_by__isnull=True,
                    expires_at__gt=now,
                    created_by=F("collection__owner"),
                    created_by__is_active=True,
                )
                .select_related("collection")
                .order_by("-id")
                .first()
            )
            if original is None:
                self.stdout.write(
                    f"{email} (collection {collection_id}): no live unaccepted "
                    "invitation by the collection's active owner"
                )
                return
            token = secrets.token_urlsafe(32)
            invitation = models.CollectionInvitation.objects.create(
                collection=original.collection,
                email=original.email,
                token_hash=accounts.invitation_token_hash(token),
                created_by=original.created_by,
                expires_at=now + accounts.INVITATION_TTL,
            )
        accounts.queue_collection_invitation_mail(
            original.email,
            token,
            original.collection_id,
            original.collection.name,
            original.created_by,
            deliver=_inline,
        )
        invitation.refresh_from_db(fields=["mailed_at"])
        if invitation.mailed_at:
            backend = accounts.mail_backend_name()
            suffix = ""
            if backend != "smtp" and not os.environ.get("CLIPSHELF_SMTP_HOST"):
                suffix = "; no SMTP host is configured"
            self.stdout.write(
                f"{original.email} (collection {original.collection_id}): "
                f"handed to the {backend} mail backend{suffix}"
            )
            return
        # A null stamp means the job suppressed the resend or the send failed:
        # a stamp inside the cooldown window is the suppression, otherwise the
        # send failed and the delivery job logged its decision.
        in_cooldown = models.CollectionInvitation.objects.filter(
            collection_id=original.collection_id,
            email__iexact=original.email,
            accepted_by__isnull=True,
            mailed_at__gt=now - accounts.COLLECTION_INVITE_MAIL_COOLDOWN,
            expires_at__gt=timezone.now(),
        ).exists()
        if in_cooldown:
            self.stdout.write(
                f"{original.email} (collection {original.collection_id}): "
                "inside the 10-minute resend cooldown"
            )
        else:
            self.stdout.write(
                f"{original.email} (collection {original.collection_id}): "
                "failed, see the server log for the delivery job's decision"
            )
