"""Bind every API key to its owner's session_version (CLIP-359).

A key stores the owner's session_version of its creation moment, and the
auth gate refuses a key whose counter differs from the owner's current
one. The counter moves only on a real credential change
(`User.set_password`: app forms, the reset flow, `clipshelf.py
changepassword`), an admin recovery, a disable or a restore — so it
covers the revocation gaps where no delete ran, without ending keys on
Django's transparent password-hash upgrades or on a SECRET_KEY rotation
(deploy/clipshelf.env.example rotates the secret with fallbacks so users
stay signed in). The backfill binds each existing key to its owner's
current counter, so no working key dies at upgrade.
"""

from django.db import migrations, models


def backfill_bound_session_version(apps, schema_editor):
    """Bind each existing key to its owner's current session_version,
    exactly as if the key had been created in this moment. Any later real
    credential change, recovery, disable or restore ends it."""
    ApiKey = apps.get_model("clipshelf", "ApiKey")
    User = apps.get_model("clipshelf", "User")
    for user in User.objects.iterator():
        ApiKey.objects.filter(user=user).update(
            bound_session_version=user.session_version
        )


class Migration(migrations.Migration):

    dependencies = [
        ('clipshelf', '0012_apikey'),
    ]

    operations = [
        migrations.AddField(
            model_name='apikey',
            name='bound_session_version',
            field=models.IntegerField(blank=True, null=True),
        ),
        migrations.RunPython(
            backfill_bound_session_version, migrations.RunPython.noop),
    ]
