"""CLIPSHELF_TRUSTED_PROXY boot validation: exactly one IP address, or empty.

settings.py reads the variable at import time and raises ImproperlyConfigured
for anything that is not one IP address: a network, a host name, a list. The
checks run the real settings module in a subprocess, so the import-time
refusal is observed as a client sees it: a failed boot whose message names
the variable and shows the rejected value. They also pin the accepted forms:
the value is stripped, and an empty or unset value trusts no peer.
"""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent

_PRINT_PROXY = """\
import django

django.setup()
from django.conf import settings

print(settings.CLIPSHELF_TRUSTED_PROXY)
"""


def _child_env(data_dir, **overrides):
    """Env for a child on the real settings module: a throwaway data dir and
    the named overrides, like test_mail_backend.py. CLIPSHELF_SQLITE_VERIFIED
    stays honest here: the children only import settings and never exercise
    WAL behavior, while the host interpreter's SQLite may sit below the
    verified floor."""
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


def _run(**overrides):
    with tempfile.TemporaryDirectory(prefix="clipshelf-proxy-") as data_dir:
        return subprocess.run(
            [sys.executable, "-c", _PRINT_PROXY],
            cwd=ROOT,
            env=_child_env(data_dir, **overrides),
            capture_output=True,
            text=True,
            timeout=120,
        )


class TrustedProxySettingTests(unittest.TestCase):
    """The real settings module in a subprocess: one IP address, or empty."""

    def _assert_refused(self, value):
        proc = _run(CLIPSHELF_TRUSTED_PROXY=value)
        self.assertNotEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("ImproperlyConfigured", proc.stderr)
        self.assertIn(
            "CLIPSHELF_TRUSTED_PROXY", proc.stderr,
            "the refusal must name the variable")
        self.assertIn(
            repr(value), proc.stderr,
            "the refusal must show the rejected value")

    def test_network_is_refused(self):
        # 172.18.0.0/16 is the compose gateway shape: the operator must name
        # the proxy peer, not a subnet (CLIP-355).
        self._assert_refused("172.18.0.0/16")

    def test_host_name_is_refused(self):
        self._assert_refused("gateway.example.com")

    def test_list_is_refused(self):
        self._assert_refused("10.0.0.1,10.0.0.2")

    def test_value_is_stripped_and_normalized(self):
        proc = _run(CLIPSHELF_TRUSTED_PROXY=" 172.18.0.9 ")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "172.18.0.9\n")

    def test_empty_and_unset_trust_no_peer(self):
        proc = _run(CLIPSHELF_TRUSTED_PROXY="")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "\n")
        proc = _run()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, "\n")


if __name__ == "__main__":
    unittest.main()
