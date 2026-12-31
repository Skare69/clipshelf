"""Operator-only bootstrap of the first application administrator."""
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.core.validators import EmailValidator
from django.core.exceptions import ValidationError as DjangoValidationError

from allauth.account.models import EmailAddress

from clipshelf import accounts


class Command(BaseCommand):
    help = ("Create or promote the explicit app administrator for an email "
            "address. The first administrator is normally created by the web "
            "setup wizard at /setup; this command is the recovery path when "
            "that is unavailable. The dev verified-email switch is allowed "
            "only when DEBUG.")

    def add_arguments(self, parser):
        parser.add_argument("--email", required=True)

    def handle(self, *args, **options):
        email = options["email"].strip()
        try:
            EmailValidator()(email)
        except DjangoValidationError as exc:
            raise CommandError(f"invalid email: {exc}")
        # A disabled account stays locked: this command never re-enables it
        # and changes nothing for it, so the operator hears the real state
        # instead of a success line for an account that cannot sign in.
        if get_user_model().objects.filter(
            email__iexact=email, is_active=False
        ).exists():
            raise CommandError(
                f"{email} is disabled: another administrator must enable the "
                "account before this recovery can help.")
        user, created = accounts.create_admin(email, verified=settings.DEBUG)
        verified = EmailAddress.objects.filter(user=user, verified=True).exists()
        # No SMTP is needed: the operator runs this command on the server, so
        # hand them a single-use framework link that sets the password. The
        # reset only sets the password; it does not verify the mailbox.
        # mail_url keeps the link path-only while no CLIPSHELF_ORIGIN is set,
        # so the token never lands with a foreign host.
        from allauth.account import app_settings as account_settings
        from allauth.account.adapter import get_adapter
        from allauth.account.utils import user_pk_to_url_str

        key = (f"{user_pk_to_url_str(user)}-"
               f"{account_settings.PASSWORD_RESET_TOKEN_GENERATOR().make_token(user)}")
        setup_url = accounts.mail_url(
            get_adapter().get_reset_password_from_key_url(key))
        # The report is written from a fresh read of the row, and no database
        # access follows it: a disable that landed while the promotion ran
        # ends here, never in a success line or a token for a locked account.
        user.refresh_from_db()
        if not user.is_active:
            raise CommandError(
                f"{email} is disabled: another administrator must enable the "
                "account before this recovery can help.")
        if verified:
            self.stdout.write(self.style.WARNING(
                f"{email} has a verified address. Open this single-use link to "
                f"set a new password:\n{setup_url}"))
        else:
            self.stdout.write(self.style.WARNING(
                f"{email} is not verified yet. Open this single-use link to set "
                f"the password:\n{setup_url}\n"
                "The reset does not verify the address; sign-in needs a verified "
                "address, so confirm it by mail or mark its EmailAddress verified "
                "from `python clipshelf.py shell`."))
        self.stdout.write(self.style.SUCCESS(
            f"admin ready: {email} (id={user.id}, created={created}, "
            f"verified={verified}, password={'set' if user.has_usable_password() and not created else 'unusable'})"))
