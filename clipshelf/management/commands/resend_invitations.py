"""Re-queue delivery for stamped collection invitation mail that may never have been sent."""
import os
import secrets

from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from clipshelf import accounts, models


class Command(BaseCommand):
    help = (
        "Re-queue one delivery attempt for live, stamped, unaccepted collection "
        "invitations whose stamp is older than the resend cooldown. The stamp "
        "cannot show whether the send happened, so a mailbox that already got "
        "its mail receives a second mail: scope the run with --user or "
        "--collection and run it only for mailboxes that report no mail. "
        "Pairs inside the 10-minute cooldown are only reported, with a rerun "
        "time. Without --user and --collection the run covers every eligible "
        "pair."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--user", default=None, help="limit the run to one mailbox address"
        )
        parser.add_argument(
            "--collection", default=None, help="limit the run to one collection UUID"
        )

    def handle(self, *args, **options):
        now = timezone.now()
        scan_filters = {}
        if options["user"]:
            scan_filters["email__iexact"] = options["user"]
        if options["collection"]:
            scan_filters["collection_id"] = options["collection"]
        # Only the active owner's invitations re-queue: the owner decides who
        # may be invited, so a stamp left by a former or disabled owner never
        # grows a fresh invitation under the new owner's name.
        owner_active = {
            "created_by": F("collection__owner"),
            "created_by__is_active": True,
        }
        candidates = (
            models.CollectionInvitation.objects.filter(
                accepted_by__isnull=True,
                mailed_at__isnull=False,
                mailed_at__lte=now - accounts.COLLECTION_INVITE_MAIL_COOLDOWN,
                expires_at__gt=now,
                **owner_active,
                **scan_filters,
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
                **scan_filters,
            )
            .order_by("mailed_at")
            .values("mailed_at", "expires_at", "collection_id", "email")
        ):
            key = (entry["collection_id"], entry["email"].lower())
            in_window.setdefault(key, []).append(
                (entry["mailed_at"], entry["expires_at"], entry["email"])
            )

        # Stamped candidates whose issuer is no longer the active owner:
        # reported, never re-issued.
        ineligible = {}
        for entry in (
            models.CollectionInvitation.objects.filter(
                accepted_by__isnull=True,
                mailed_at__isnull=False,
                mailed_at__lte=now - accounts.COLLECTION_INVITE_MAIL_COOLDOWN,
                expires_at__gt=now,
                **scan_filters,
            )
            .exclude(created_by=F("collection__owner"), created_by__is_active=True)
            .order_by("mailed_at")
            .values("collection_id", "email")
        ):
            key = (entry["collection_id"], entry["email"].lower())
            ineligible.setdefault(key, entry["email"])

        def _inline(fn):
            fn()

        reported = set()

        def _report_cooldown(key, rows):
            reported.add(key)
            # The window opens when the newest live stamp ages out or its row
            # expires: each row's deadline is the earlier of the two, and the
            # pair waits for the last one to end.
            rerun = max(
                min(mailed_at + accounts.COLLECTION_INVITE_MAIL_COOLDOWN, expires_at)
                for mailed_at, expires_at, _ in rows
            )
            self.stdout.write(
                f"{rows[0][2]} (collection {key[0]}): inside the 10-minute resend "
                f"cooldown; rerun after {rerun.isoformat()}"
            )

        requeued = handed = not_sent = 0
        backend = accounts.mail_backend_name()
        # Debug mode selects the console backend even with SMTP configured:
        # the host probe reads the configuration, never the backend name.
        smtp_configured = bool(os.environ.get("CLIPSHELF_SMTP_HOST"))
        for key in sorted(groups):
            row = min(groups[key], key=lambda item: item.mailed_at)
            email = row.email
            collection_id = key[0]
            rows = in_window.get(key)
            if rows:
                _report_cooldown(key, rows)
                continue
            # Re-read the pair inside the transaction that creates the
            # replacement: a revocation that landed after the scan must not
            # grow a fresh, live invitation, and any still-eligible stamp of
            # the pair keeps the attempt alive.
            with transaction.atomic():
                original = (
                    models.CollectionInvitation.objects.select_for_update()
                    .filter(
                        collection_id=collection_id,
                        email__iexact=email,
                        accepted_by__isnull=True,
                        mailed_at__isnull=False,
                        expires_at__gt=timezone.now(),
                        **owner_active,
                    )
                    .order_by("-mailed_at")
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
                    created_by=original.created_by,
                    # The owner's deadline caps the replacement: a rerun must
                    # never extend the access the original invitation grants.
                    expires_at=original.expires_at,
                )
            accounts.queue_collection_invitation_mail(
                row.email,
                token,
                collection_id,
                row.collection.name,
                original.created_by,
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
                    suffix = "" if smtp_configured else "; no SMTP host is configured"
                    self.stdout.write(
                        f"invitation for {email} (collection {collection_id}) "
                        f"handed to the {backend} mail backend{suffix}"
                    )
            else:
                not_sent += 1
                self.stdout.write(
                    f"not sent to {email} (collection {collection_id}): "
                    "see the server log for the delivery job's decision"
                )

        # Pairs that only hold in-window rows: the same per-pair report, so a
        # mailbox invited to several collections gets one line per deadline.
        for key, rows in sorted(in_window.items()):
            if key not in reported:
                _report_cooldown(key, rows)
        for key, email in sorted(ineligible.items()):
            if key not in reported:
                self.stdout.write(
                    f"{email} (collection {key[0]}): the invitation's issuer "
                    "is no longer the collection's active owner; skipped"
                )
        self.stdout.write(self.style.SUCCESS(
            f"requeued {requeued} invitation(s): {handed} handed to the mail "
            f"backend, {not_sent} not sent"))
