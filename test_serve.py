"""clipshelf.py serve tuning: the request-body cap tracks the import ceiling,
and the forwarded request scheme stays untrusted without CLIPSHELF_TRUSTED_PROXY.

Standalone self-check (`$PY test_serve.py`): idempotent under Django's own
test discovery, like test_worker.py.
"""
import http.client
import os
import threading
from pathlib import Path
from unittest import mock

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "clipshelf.project.settings")
import django

django.setup()

from django.conf import settings
from django.core.handlers.wsgi import WSGIHandler
from django.test import SimpleTestCase, TransactionTestCase, override_settings
from waitress.server import create_server

import clipshelf.setup
from clipshelf import cli
from clipshelf.models import User

# The production https block (settings.py) under which the reported 301 loop
# happens: an https:// origin behind a TLS-terminating proxy.
HTTPS_OVERRIDES = {
    "SECURE_SSL_REDIRECT": True,
    "SECURE_PROXY_SSL_HEADER": ("HTTP_X_FORWARDED_PROTO", "https"),
    "SECURE_REDIRECT_EXEMPT": [r"^healthz$"],
    "CLIPSHELF_TRUSTED_PROXY": "127.0.0.1",
}


class ServeBodyCapTest(SimpleTestCase):
    def test_body_cap_tracks_import_ceiling(self):
        with mock.patch("waitress.serve") as serve:
            cli._serve("127.0.0.1", 8000)
        self.assertEqual(
            serve.call_args.kwargs["max_request_body_size"],
            settings.CLIPSHELF_MAX_IMPORT_BYTES + 1024 * 1024,
        )
        # The existing slow-admin-request budget stays in place.
        self.assertEqual(serve.call_args.kwargs["channel_timeout"], 900)


class ServeProxyKwargsTest(SimpleTestCase):
    def test_serve_wires_trusted_proxy_to_waitress(self):
        with mock.patch("waitress.serve") as serve, override_settings(
            CLIPSHELF_TRUSTED_PROXY="127.0.0.1"
        ):
            cli._serve("127.0.0.1", 8000)
        self.assertEqual(serve.call_args.kwargs["trusted_proxy"], "127.0.0.1")
        # One count: only the address the trusted proxy itself received the
        # request from wins, so a client's forged leftmost entry cannot.
        self.assertEqual(serve.call_args.kwargs["trusted_proxy_count"], 1)
        self.assertEqual(
            serve.call_args.kwargs["trusted_proxy_headers"],
            {"x-forwarded-for", "x-forwarded-proto"},
        )

    def test_serve_keeps_clearing_without_a_trusted_proxy(self):
        with mock.patch("waitress.serve") as serve:
            cli._serve("127.0.0.1", 8000)
        self.assertNotIn("trusted_proxy", serve.call_args.kwargs)
        self.assertNotIn("trusted_proxy_headers", serve.call_args.kwargs)

    def test_serve_refuses_https_origin_without_a_trusted_proxy(self):
        # Serve is mocked: on code without the refusal the call must fail the
        # assertion, not block forever on the real server.
        with mock.patch("waitress.serve") as serve, override_settings(
            CLIPSHELF_ORIGIN="https://nas.example",
            DEBUG=False,
            CLIPSHELF_TRUSTED_PROXY="",
        ):
            with self.assertRaisesMessage(SystemExit, "CLIPSHELF_TRUSTED_PROXY"):
                cli._serve("127.0.0.1", 8000)
            self.assertFalse(serve.called)

    def test_serve_leaves_the_debug_dev_flow_alone(self):
        # DEBUG=1 turns the https hardening (and with it the loop) off, so a
        # development origin must not be forced to name a proxy.
        with mock.patch("waitress.serve") as serve, override_settings(
            CLIPSHELF_ORIGIN="https://nas.example",
            DEBUG=True,
            CLIPSHELF_TRUSTED_PROXY="",
        ):
            cli._serve("127.0.0.1", 8000)
        self.assertNotIn("trusted_proxy", serve.call_args.kwargs)


class TrustedProxyDocsTest(SimpleTestCase):
    """The documented compose deployment never shows the app a loopback peer:
    a proxy on the host reaches the published port through Docker, so the app
    sees the compose network gateway. The docs must not send operators back to
    127.0.0.1 there — that guidance re-creates the 301 loop."""

    @staticmethod
    def _doc(path):
        return (Path(__file__).resolve().parent / path).read_text()

    def test_install_md_names_a_reachable_compose_peer(self):
        text = self._doc("docs/install.md")
        self.assertNotIn("127.0.0.1 when a proxy on the host", text)
        self.assertIn("gateway", text)

    def test_env_example_names_a_reachable_compose_peer(self):
        text = self._doc("deploy/clipshelf.env.example")
        self.assertNotIn("127.0.0.1 for a proxy on the host", text)
        self.assertIn("gateway", text)


class ServeForwardedSchemeTest(TransactionTestCase):
    """The real waitress server, wired exactly as clipshelf.py serve wires it.

    On code without the fix, `_proxy_kwargs` is absent; the fallback reproduces
    the reported loop: waitress clears X-Forwarded-Proto from every peer, so
    Django sees plain http behind the https-only origin and redirects forever.

    A fresh WSGIHandler is built under the overrides because the boot-time
    handler froze the test-process settings (DEBUG=1, no origin) into its
    middleware chain; the rebuilt one carries the production https settings.
    """

    def _get(self, port, source, proto):
        headers = {"Host": "nas.example"}
        if proto:
            headers["X-Forwarded-Proto"] = "https"
        conn = http.client.HTTPConnection(
            "127.0.0.1", port, source_address=(source, 0), timeout=10
        )
        try:
            conn.request("GET", "/setup", headers=headers)
            resp = conn.getresponse()
            status = resp.status
            location = resp.getheader("Location")
            resp.read()
        finally:
            conn.close()
        return status, location

    def setUp(self):
        super().setUp()
        # The wizard answers from committed state only (the server thread has
        # its own connection), and needs_setup() latches process-wide once a
        # user appears (setup.py) — an earlier suite test would otherwise keep
        # /setup answering a login redirect forever. Empty users plus a
        # cleared latch give the fresh-install state the docs describe.
        User.objects.all().delete()
        self.addCleanup(
            setattr, clipshelf.setup, "_setup_done", clipshelf.setup._setup_done
        )
        clipshelf.setup._setup_done = False

    def test_forwarded_scheme_only_from_the_trusted_peer(self):
        with override_settings(**HTTPS_OVERRIDES):
            kwargs = getattr(cli, "_proxy_kwargs", lambda: {})()
            handler = WSGIHandler()
            srv = create_server(handler, host="127.0.0.1", port=0, **kwargs)
            thread = threading.Thread(target=srv.run, daemon=True)
            thread.start()
            try:
                port = srv.effective_port
                # The trusted proxy announces https: no redirect loop.
                status, location = self._get(port, "127.0.0.1", proto=True)
                self.assertEqual(status, 200, f"Location: {location}")
                # The same peer without the header still redirects to https.
                status, location = self._get(port, "127.0.0.1", proto=False)
                self.assertEqual(
                    (status, location), (301, "https://nas.example/setup")
                )
                # A peer the operator did not name cannot flip the scheme.
                status, location = self._get(port, "127.0.0.2", proto=True)
                self.assertEqual(
                    (status, location), (301, "https://nas.example/setup")
                )
            finally:
                srv.close()
                thread.join(timeout=10)
        self.assertFalse(thread.is_alive())


if __name__ == "__main__":
    from django.test.utils import get_runner

    # interactive=False: a leftover file test database must be clobbered like
    # test.sh's `clipshelf.py test --noinput`, never prompt on stdin.
    raise SystemExit(bool(get_runner(settings)(interactive=False).run_tests(["test_serve"])))
