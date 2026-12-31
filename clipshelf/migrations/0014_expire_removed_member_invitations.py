"""Expire live member invitations of accounts removed before the upgrade.

Removal burned only the rows for the member's current primary address
before v0.14.0, so a live row for another verified address survived the
removal. Migration 0010 then binds such a row to the account that holds
its address: the removed member can redeem it and is a member again.
Validation val-1798692841-9b0f297b (commit 8a64a77d) reproduced this:
after 0010 the row was live with mailed_to set, and opening the link
answered "You joined" and created the membership.

This backfill expires every still-live unaccepted row whose account
accepted a later invitation to the same collection and holds no
membership in it. A present member keeps every link: the membership
check passes for them, exactly as runtime removal burns by mailed_to
since v0.14.0. One exemption: a pending re-invite of the same account
that has not reached the mailbox (mailed_at still null — v0.13.1 sent
no mail for a re-invite inside the mail cooldown, so the delivered
stale row is the only link that reached the member) keeps the
delivered stale row alive. A mailed re-invite reaches the member on
its own, so the stale row still expires.
"""

from django.db import migrations
from django.utils import timezone


def expire_rows_of_removed_members(apps, schema_editor):
    CollectionInvitation = apps.get_model("clipshelf", "CollectionInvitation")
    Membership = apps.get_model("clipshelf", "Membership")
    now = timezone.now()
    stale = []
    for row in CollectionInvitation.objects.filter(
        mailed_to__isnull=False,
        accepted_by__isnull=True,
        expires_at__gt=now,
    ):
        accepted_later = CollectionInvitation.objects.filter(
            collection_id=row.collection_id,
            accepted_by_id=row.mailed_to_id,
            accepted_at__gt=row.created_at,
        ).exists()
        still_member = Membership.objects.filter(
            collection_id=row.collection_id,
            user_id=row.mailed_to_id,
        ).exists()
        if not accepted_later or still_member:
            continue
        last_join = (
            CollectionInvitation.objects.filter(
                collection_id=row.collection_id,
                accepted_by_id=row.mailed_to_id,
            )
            .order_by("-accepted_at")
            .values_list("accepted_at", flat=True)
            .first()
        )
        # A re-invite inside the mail cooldown never mailed (the live
        # mailed row held the 10-minute window), so the delivered stale
        # row is the only link that reached the removed member: keep it.
        # An unmailed row here was issued after the member's last
        # acceptance; the stale row itself always predates it.
        reinvited_unsent = CollectionInvitation.objects.filter(
            collection_id=row.collection_id,
            mailed_to_id=row.mailed_to_id,
            accepted_by__isnull=True,
            expires_at__gt=now,
            created_at__gt=last_join,
            mailed_at__isnull=True,
        ).exists()
        if not reinvited_unsent:
            stale.append(row.pk)
    CollectionInvitation.objects.filter(pk__in=stale).update(expires_at=now)


class Migration(migrations.Migration):

    dependencies = [
        ("clipshelf", "0013_apikey_bound_session_version"),
    ]

    operations = [
        migrations.RunPython(expire_rows_of_removed_members, migrations.RunPython.noop),
    ]
