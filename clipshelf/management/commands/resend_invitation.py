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
            return fn()

        # The owner decides who may be invited, so the locked read asks only
        # for a live, unaccepted invitation that the collection's active
        # owner made, and the replacement is an owner invite again: one
        # fresh invitation with the normal TTL. Every matching row is
        # equivalent, so the read needs no row selection.
        with transaction.atomic():
            # The expiry cutoff is read under the lock: a revoke that lands
            # while this command waits stamps its rows with a later time than
            # any cutoff taken before the wait.
            now = timezone.now()
            stored_email = (
                models.CollectionInvitation.objects.select_for_update()
                .filter(
                    collection_id=collection_id,
                    email__iexact=email,
                    accepted_by__isnull=True,
                    expires_at__gt=now,
                    created_by=F("collection__owner"),
                    created_by__is_active=True,
                )
                .values_list("email", flat=True)
                .first()
            )
            if stored_email is None:
                self.stdout.write(
                    f"{email} (collection {collection_id}): no live unaccepted "
                    "invitation by the collection's active owner"
                )
                return
            collection = models.Collection.objects.get(pk=collection_id)
            token = secrets.token_urlsafe(32)
            models.CollectionInvitation.objects.create(
                collection=collection,
                email=stored_email,
                token_hash=accounts.invitation_token_hash(token),
                created_by=collection.owner,
                expires_at=now + accounts.INVITATION_TTL,
            )
        # The job reports its own outcome; the command prints it without
        # deriving it from row state.
        outcome = accounts.queue_collection_invitation_mail(
            stored_email,
            token,
            collection_id,
            collection.name,
            collection.owner,
            deliver=_inline,
        )
        if outcome == "handed":
            backend = accounts.mail_backend_name()
            suffix = ""
            if backend != "smtp" and not os.environ.get("CLIPSHELF_SMTP_HOST"):
                suffix = "; no SMTP host is configured"
            self.stdout.write(
                f"{stored_email} (collection {collection_id}): handed to the "
                f"{backend} mail backend{suffix}"
            )
        elif outcome == "suppressed":
            self.stdout.write(
                f"{stored_email} (collection {collection_id}): inside the "
                "10-minute resend cooldown"
            )
        elif outcome == "failed":
            self.stdout.write(
                f"{stored_email} (collection {collection_id}): failed, see "
                "the server log for the delivery job's decision"
            )
        else:
            self.stdout.write(
                f"{stored_email} (collection {collection_id}): not delivered, "
                "see the server log for the delivery job's decision"
            )
