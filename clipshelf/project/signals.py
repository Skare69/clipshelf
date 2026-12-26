"""Ensure every account has a permanent Personal collection from birth.

Password changes and resets also end the account's API keys.
"""
from django.db.models.signals import post_save
from django.dispatch import receiver

from allauth.account.signals import password_changed, password_reset

from clipshelf.models import ApiKey, Collection, User


@receiver(post_save, sender=User, dispatch_uid="clipshelf_user_personal_collection")
def ensure_personal_collection(sender, instance, created, **kwargs):
    if not created:
        return
    Collection.objects.get_or_create(
        kind=Collection.Kind.PERSONAL,
        owner=instance,
        defaults={"name": "Personal"},
    )
    if instance.default_collection_id is None:
        personal = Collection.objects.get(kind=Collection.Kind.PERSONAL, owner=instance)
        if User.objects.filter(pk=instance.pk, default_collection__isnull=True).update(
            default_collection=personal
        ):
            instance.default_collection = personal


@receiver(password_changed, dispatch_uid="clipshelf_password_changed_revokes_api_keys")
@receiver(password_reset, dispatch_uid="clipshelf_password_reset_revokes_api_keys")
def revoke_api_keys_on_password_change(sender, request, user, **kwargs):
    # A password change invalidates sessions through the auth hash; keys
    # have no such fold, so the signal ends them the same way.
    ApiKey.objects.filter(user=user).delete()
