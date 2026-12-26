"""Bind every API key to its owner's session auth hash (CLIP-359).

A key stores the owner's session auth hash of its creation moment, and
the auth gate refuses a key whose digest differs from the owner's current
hash. This closes the revocation gaps where no delete ran: a password
change whose notification mail failed, a direct password change
(`clipshelf.py changepassword`), and a create that raced an account
disable. The backfill binds each existing key to its owner's current
hash, so no working key dies at upgrade.
"""

from django.db import migrations, models
from django.utils.crypto import salted_hmac

# The historical User model carries no methods; this replicates
# clipshelf.models.User.get_session_auth_hash (salt, value format and
# algorithm) as they exist at this migration.
_SESSION_AUTH_SALT = "clipshelf.models.User.session_auth_hash"


def _owner_auth_hash(user):
    return salted_hmac(
        _SESSION_AUTH_SALT,
        f"{user.session_version}:{user.password}",
        algorithm="sha256",
    ).hexdigest()


def backfill_bound_auth_hash(apps, schema_editor):
    """Bind each existing key to its owner's current hash, exactly as if
    the key had been created in this moment. Any later password change,
    reset, recovery or disable ends it."""
    ApiKey = apps.get_model("clipshelf", "ApiKey")
    User = apps.get_model("clipshelf", "User")
    for user in User.objects.iterator():
        ApiKey.objects.filter(user=user).update(
            bound_auth_hash=_owner_auth_hash(user)
        )


class Migration(migrations.Migration):

    dependencies = [
        ('clipshelf', '0012_apikey'),
    ]

    operations = [
        migrations.AddField(
            model_name='apikey',
            name='bound_auth_hash',
            field=models.CharField(blank=True, default="", max_length=64),
        ),
        migrations.RunPython(backfill_bound_auth_hash, migrations.RunPython.noop),
    ]
