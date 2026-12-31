"""Mail backend selection: production without SMTP never prints mail.

The console backend writes every account mail — including the single-use
password-reset link — into the process output, so a container-log reader who
knows an address could take the account over. settings.py selects the
console backend only while DEBUG is on; production without
CLIPSHELF_SMTP_HOST selects the dummy backend, and apps.py warns once at
boot. These checks pin the three-way selection and run the acceptance
request against the real production settings module: a DEBUG-off reset POST
answers 302 and no output stream carries the reset-key path.
"""

import logging
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent

_SELECT_BACKEND = """\
import django

django.setup()
from django.conf import settings

print(settings.EMAIL_BACKEND)
"""

_RESET_POST = """\
import logging

import django

django.setup()
from django.core.management import call_command

call_command("migrate", verbosity=0, interactive=False)
from uuid import uuid4

from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model

user = get_user_model()(username=uuid4().hex, email="accept@clipshelf.test")
user.set_password("correct horse battery staple 42!")
user.save()
EmailAddress.objects.create(user=user, email=user.email, primary=True, verified=True)
from django.test import Client

status = Client().post(
    "/accounts/password/reset/", {"email": "accept@clipshelf.test"}
).status_code
# A marker through the logging framework: the acceptance names the log as
# its own stream, and this line proves the captured stderr carries it.
logging.getLogger("clipshelf.mailprobe").warning("MAIL_PROBE_LOG_REACHED_STDERR")
print("RESET_STATUS", status)
"""


def _child_env(data_dir, **overrides):
    """Env for a child on the real settings module: a throwaway data dir and
    the named overrides. CLIPSHELF_SQLITE_VERIFIED stays honest here: the
    children import settings or migrate a throwaway database and never
    exercise WAL behavior, while the host interpreter's SQLite sits below
    the verified 3.51.3 floor."""
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("CLIPSHELF_", "DJANGO_SETTINGS_MODULE"))
    }
    env.update({
        "DJANGO_SETTINGS_MODULE": "clipshelf.project.settings",
        "CLIPSHELF_DATA_DIR": data_dir,
        "CLIPSHELF_SQLITE_VERIFIED": "1",
    })
    env.update(overrides)
    return env


def _run(code, **overrides):
    with tempfile.TemporaryDirectory(prefix="clipshelf-mail-") as data_dir:
        return subprocess.run(
            [sys.executable, "-c", code],
            cwd=ROOT,
            env=_child_env(data_dir, **overrides),
            capture_output=True,
            text=True,
            timeout=120,
        )


def _run_entrypoint(*op, **overrides):
    """Run the real container entrypoint op, the path a normal container
    start takes (it execs clipshelf.py after its own gates)."""
    with tempfile.TemporaryDirectory(prefix="clipshelf-mail-") as data_dir:
        return subprocess.run(
            [sys.executable, str(ROOT / "deploy" / "entrypoint.py"), *op],
            cwd=ROOT,
            env=_child_env(data_dir, **overrides),
            capture_output=True,
            text=True,
            timeout=120,
        )


class MailBackendSelectionTests(unittest.TestCase):
    """The settings module picks console only for DEBUG, SMTP for a host,
    and the discarding dummy backend for production without a host."""

    def _select(self, **overrides):
        proc = _run(_SELECT_BACKEND, **overrides)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc

    def test_production_without_smtp_selects_dummy_and_warns_once(self):
        proc = self._select()
        self.assertIn("django.core.mail.backends.dummy.EmailBackend", proc.stdout)
        # The boot warning names the gap; it stays static text: no link, no
        # mail body, in either stream — and it is the only SMTP warning.
        self.assertEqual(proc.stderr.count("No SMTP host is configured"), 1)
        self.assertNotIn("password/reset/key", proc.stdout + proc.stderr)

    def test_debug_selects_console(self):
        proc = self._select(CLIPSHELF_DEBUG="1")
        self.assertIn("django.core.mail.backends.console.EmailBackend", proc.stdout)

    def test_smtp_host_selects_smtp(self):
        proc = self._select(CLIPSHELF_SMTP_HOST="relay.example")
        self.assertIn("django.core.mail.backends.smtp.EmailBackend", proc.stdout)


class ProductionResetRequestTests(unittest.TestCase):
    """The acceptance requests on the real settings module, with no backend
    override anywhere. DEBUG off and no SMTP host: the reset POST answers
    302 and neither stream carries the reset-key path. DEBUG on: the
    settings module itself selects the console backend and the process
    output shows the link."""

    def test_reset_post_answers_302_and_leaks_no_link(self):
        # The acceptance streams of a real process: stdout, stderr and the
        # log. The log lands in the captured stderr (LOGGING's console
        # handler); the marker proves that channel is inside this capture.
        proc = _run(_RESET_POST)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("MAIL_PROBE_LOG_REACHED_STDERR", proc.stderr)
        self.assertIn("RESET_STATUS 302", proc.stdout)
        self.assertNotIn("password/reset/key", proc.stdout)
        self.assertNotIn("password/reset/key", proc.stderr)

    def test_debug_post_prints_the_reset_link_with_real_settings(self):
        proc = _run(_RESET_POST, CLIPSHELF_DEBUG="1")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("RESET_STATUS 302", proc.stdout)
        self.assertIn("/accounts/password/reset/key/", proc.stdout)


class ContainerStartWarningTests(unittest.TestCase):
    """A normal container start without SMTP warns exactly once. The
    entrypoint runs before Django starts, so this counts every warning site
    together and pins that the boot warning has a single owner."""

    def test_worker_once_start_warns_exactly_once(self):
        proc = _run_entrypoint("worker", "--once")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        output = proc.stdout + proc.stderr
        # One warning with one owner: the app-layer boot warning, and no
        # second SMTP warning from the entrypoint before Django starts.
        self.assertEqual(output.count("No SMTP host is configured"), 1)
        self.assertNotIn("CLIPSHELF_SMTP_HOST unset", output)
        self.assertNotIn("password/reset/key", output)


if __name__ == "__main__":
    unittest.main()
