"""Expire live signup invitations issued by now-disabled administrators.

The disable-time expiry for Invitation rows shipped after v0.13.1, so rows
written before the upgrade stayed live in the database. The runtime
issuer-active checks hide such a link only while the issuer stays disabled:
enabling the account again revives it. This backfill expires every
still-live unaccepted row whose issuer is inactive, so an invitation link
that a disabled administrator issued stays expired when the account is
enabled again, as docs/privacy.md promises.
"""

from django.db import migrations
from django.utils import timezone


def expire_rows_of_inactive_admins(apps, schema_editor):
    Invitation = apps.get_model("clipshelf", "Invitation")
    now = timezone.now()
    Invitation.objects.filter(
        created_by__is_active=False,
        used_by__isnull=True,
        expires_at__gt=now,
    ).update(expires_at=now)


class Migration(migrations.Migration):

    dependencies = [
        ("clipshelf", "0010_collectioninvitation_mailed_to"),
    ]

    operations = [
        migrations.RunPython(expire_rows_of_inactive_admins, migrations.RunPython.noop),
    ]
