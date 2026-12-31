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
since v0.14.0.

The backfill preserves nothing, on purpose. A re-invite whose mail the
v0.13.1 cooldown suppressed, a stamped send the process never finished,
a duplicate suppressed by a fresh delivered link, and an unstamped row
the job skipped because the recipient was already a member all leave
the same bookkeeping, so no rule over this table can tell a re-invite
the member awaits from an artifact (a stamp is a send reservation, not
a receipt). Preserving on a guess would re-admit a removed member
without a fresh owner decision, so the safe side is to expire and let
a fresh invite restore access: the cooldown counts only live rows, and
after this backfill no stale live row can hold it.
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
        if accepted_later and not still_member:
            stale.append(row.pk)
    CollectionInvitation.objects.filter(pk__in=stale).update(expires_at=now)


class Migration(migrations.Migration):

    dependencies = [
        ("clipshelf", "0013_apikey_bound_session_version"),
    ]

    operations = [
        migrations.RunPython(expire_rows_of_removed_members, migrations.RunPython.noop),
    ]
