"""clipshelf.py serve tuning: the request-body cap tracks the import ceiling,
and the forwarded request scheme stays untrusted without CLIPSHELF_TRUSTED_PROXY.

Standalone self-check (`$PY test_serve.py`): idempotent under Django's own
test discovery, like test_worker.py.
"""
import http.client
import os
import threading
import time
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


class _SlowLenSet(set):
    """Set stand-in that plants a preemption inside the guard's check-then-
    add window: every __len__ call reads the size, then sleeps before it
    returns, so every concurrent caller acts on the size it read at entry."""

    def __len__(self):
        size = super().__len__()
        time.sleep(0.05)
        return size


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
        # The clearing stays off: the guard must see the raw headers first.
        self.assertFalse(serve.call_args.kwargs["clear_untrusted_proxy_headers"])
        # serve() receives the app wrapped in the scheme guard.
        self.assertEqual(serve.call_args.args[0].__module__, "clipshelf.cli")

    def test_serve_keeps_the_scheme_guard_without_a_trusted_proxy(self):
        with mock.patch("waitress.serve") as serve:
            cli._serve("127.0.0.1", 8000)
        self.assertNotIn("trusted_proxy", serve.call_args.kwargs)
        self.assertNotIn("trusted_proxy_headers", serve.call_args.kwargs)
        self.assertFalse(serve.call_args.kwargs["clear_untrusted_proxy_headers"])
        self.assertEqual(serve.call_args.args[0].__module__, "clipshelf.cli")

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


class ForwardedSchemeAppTest(SimpleTestCase):
    """The guard drops forwarded headers like waitress's clearing, except
    that it can warn first: only the trusted peer keeps its X-Forwarded-Proto,
    and no forwarded header reaches the app from any other peer."""

    def _run_guard(self, peer, trusted, redirect=False, proto="https", scheme=None):
        seen = {}

        def app(environ, start_response):
            seen.update(environ)

        environ = {
            "REMOTE_ADDR": peer,
            "HTTP_X_FORWARDED_PROTO": proto,
            "HTTP_X_FORWARDED_FOR": "192.0.2.9",
            "HTTP_FORWARDED": "for=192.0.2.9",
            # wsgi.url_scheme is mandatory in a WSGI environ (PEP 3333). The
            # fixture derives it the way waitress does: from the trusted
            # peer's X-Forwarded-Proto, case-insensitively. Waitress honors
            # that header from the trusted peer only, so any other peer
            # arrives with the plain-http scheme no matter what it announces.
            "wsgi.url_scheme": scheme or (
                "https" if proto.lower() == "https" and peer == trusted else "http"
            ),
        }
        guard = cli._forwarded_scheme_app(app)
        with override_settings(
            CLIPSHELF_TRUSTED_PROXY=trusted, SECURE_SSL_REDIRECT=redirect
        ):
            if redirect:
                with self.assertLogs("clipshelf.cli", level="WARNING"):
                    guard(environ, lambda *a, **k: None)
            else:
                with self.assertNoLogs("clipshelf.cli", level="WARNING"):
                    guard(environ, lambda *a, **k: None)
        return seen

    def test_trusted_peer_keeps_proto_and_forwarded_for(self):
        seen = self._run_guard(peer="10.0.0.1", trusted="10.0.0.1")
        # waitress already set the scheme and REMOTE_ADDR from these two. The
        # guard stores waitress's verdict in both Django-facing headers, so
        # the per-address budgets keep keying on REMOTE_ADDR and the header
        # can never disagree with it.
        self.assertEqual(seen["HTTP_X_FORWARDED_PROTO"], "https")
        self.assertEqual(seen["HTTP_X_FORWARDED_FOR"], seen["REMOTE_ADDR"])
        self.assertNotIn("HTTP_FORWARDED", seen)

    def test_untrusted_peer_loses_every_forwarded_header(self):
        seen = self._run_guard(peer="10.0.0.2", trusted="10.0.0.1")
        self.assertNotIn("HTTP_X_FORWARDED_PROTO", seen)
        self.assertNotIn("HTTP_X_FORWARDED_FOR", seen)
        self.assertNotIn("HTTP_FORWARDED", seen)

    def test_untrusted_warning_covers_case_and_needs_the_redirect(self):
        cli._warned_untrusted_peers.clear()
        # Uppercase announces https too, and the loop warning names the peer.
        self._run_guard(peer="10.0.0.2", trusted="10.0.0.1", redirect=True,
                        proto="HTTPS")
        self.assertIn("10.0.0.2", cli._warned_untrusted_peers)

    def test_https_scheme_signals_the_trusted_proxy(self):
        # Waitress rewrote REMOTE_ADDR to the trusted proxy's forwarded
        # client; only the variable's peer can carry the https scheme, so the
        # guard keeps that peer's forwarded headers and never warns.
        cli._warned_untrusted_peers.clear()
        self.addCleanup(cli._warned_untrusted_peers.clear)
        seen = self._run_guard(
            peer="203.0.113.7", trusted="127.0.0.1", scheme="https"
        )
        self.assertEqual(seen["HTTP_X_FORWARDED_PROTO"], "https")
        self.assertEqual(seen["HTTP_X_FORWARDED_FOR"], seen["REMOTE_ADDR"])
        self.assertNotIn("HTTP_FORWARDED", seen)
        self.assertNotIn("203.0.113.7", cli._warned_untrusted_peers)

    def test_forwarded_headers_carry_the_waitress_verdict_only(self):
        # The class fix behind the earlier loop and case bugs: no raw
        # forwarded value survives a disagreement with waitress's verdict.
        # Both Django-facing headers are rewritten from the scheme and the
        # client address waitress resolved, so a case-shifted "HTTPS" and a
        # stale raw client address cannot reach Django, and the guard has no
        # fallback that accepts the raw value when the scheme is absent.
        cli._warned_untrusted_peers.clear()
        self.addCleanup(cli._warned_untrusted_peers.clear)
        seen = self._run_guard(
            peer="203.0.113.7", trusted="127.0.0.1", scheme="https", proto="HTTPS"
        )
        self.assertEqual(seen["HTTP_X_FORWARDED_PROTO"], seen["wsgi.url_scheme"])
        self.assertEqual(seen["HTTP_X_FORWARDED_FOR"], seen["REMOTE_ADDR"])

    def test_trusted_branch_normalizes_a_case_shifted_proto(self):
        # Django compares the raw header with "https" exactly, and waitress
        # normalized only its own wsgi.url_scheme verdict, never the raw
        # value. Both entry paths into the trusted branch must store the
        # computed scheme: a raw "HTTPS" would read as plain http.
        cli._warned_untrusted_peers.clear()
        self.addCleanup(cli._warned_untrusted_peers.clear)
        seen = self._run_guard(
            peer="203.0.113.7", trusted="127.0.0.1", scheme="https", proto="HTTPS"
        )
        self.assertEqual(seen["HTTP_X_FORWARDED_PROTO"], "https")
        seen = self._run_guard(peer="10.0.0.1", trusted="10.0.0.1", proto="HTTPS")
        self.assertEqual(seen["HTTP_X_FORWARDED_PROTO"], "https")

    def test_warned_peer_cap_holds_under_concurrent_adds(self):
        cli._warned_untrusted_peers.clear()
        self.addCleanup(cli._warned_untrusted_peers.clear)
        guard = cli._forwarded_scheme_app(lambda environ, respond: None)
        base = {
            "HTTP_X_FORWARDED_PROTO": "https",
            "HTTP_X_FORWARDED_FOR": "192.0.2.9",
            "HTTP_FORWARDED": "for=192.0.2.9",
        }
        # One slot left: every thread that reads the size before any add
        # lands sees 255 and believes it may add its own distinct peer.
        sleepy = _SlowLenSet(cli._warned_untrusted_peers)
        sleepy.update(
            f"10.8.{i // 256}.{i % 256}"
            for i in range(cli._WARNED_UNTRUSTED_PEERS_MAX - 1)
        )
        workers = 8
        start = threading.Barrier(workers)
        peers = [f"10.9.0.{i}" for i in range(workers)]

        def attack(peer):
            start.wait()
            guard(dict(base, REMOTE_ADDR=peer), lambda *a, **k: None)

        with override_settings(
            CLIPSHELF_TRUSTED_PROXY="10.0.0.1", SECURE_SSL_REDIRECT=True
        ), mock.patch.object(cli, "_warned_untrusted_peers", sleepy):
            with self.assertLogs("clipshelf.cli", level="WARNING"):
                threads = [
                    threading.Thread(target=attack, args=(peer,)) for peer in peers
                ]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=30)
            self.assertTrue(all(not t.is_alive() for t in threads))
        self.assertEqual(len(sleepy), cli._WARNED_UNTRUSTED_PEERS_MAX)
        self.assertEqual(sum(peer in sleepy for peer in peers), 1)

    def test_warned_peer_set_stops_at_the_cap(self):
        cli._warned_untrusted_peers.clear()
        self.addCleanup(cli._warned_untrusted_peers.clear)
        guard = cli._forwarded_scheme_app(lambda environ, respond: None)
        base = {
            "HTTP_X_FORWARDED_PROTO": "https",
            "HTTP_X_FORWARDED_FOR": "192.0.2.9",
            "HTTP_FORWARDED": "for=192.0.2.9",
        }
        with override_settings(
            CLIPSHELF_TRUSTED_PROXY="10.0.0.1", SECURE_SSL_REDIRECT=True
        ):
            with self.assertLogs("clipshelf.cli", level="WARNING"):
                for i in range(cli._WARNED_UNTRUSTED_PEERS_MAX):
                    peer = f"10.9.{i // 256}.{i % 256}"
                    guard(dict(base, REMOTE_ADDR=peer), lambda *a, **k: None)
            # Full set: a new peer stays silent, and the set stops growing.
            with self.assertNoLogs("clipshelf.cli", level="WARNING"):
                guard(dict(base, REMOTE_ADDR="10.9.9.9"), lambda *a, **k: None)
        self.assertEqual(
            len(cli._warned_untrusted_peers), cli._WARNED_UNTRUSTED_PEERS_MAX
        )
        self.assertNotIn("10.9.9.9", cli._warned_untrusted_peers)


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
        # A proxy on another machine keeps its real source address; the old
        # claim that every published-port connection arrives from the gateway
        # sent those operators to the redirect loop.
        self.assertIn("another machine", text)
        self.assertNotIn("(and every connection to the published port)", text)

    def test_env_example_names_a_reachable_compose_peer(self):
        text = self._doc("deploy/clipshelf.env.example")
        self.assertNotIn("127.0.0.1 for a proxy on the host", text)
        self.assertIn("gateway", text)
        self.assertIn("another machine", text)


class ServeForwardedSchemeTest(TransactionTestCase):
    """The real waitress server, wired exactly as clipshelf.py serve wires it:
    _proxy_kwargs for the waitress adjustments and _forwarded_scheme_app
    around the handler, the way _serve wires them.

    On code without the fix, `_proxy_kwargs` is absent; the fallback reproduces
    the reported loop: waitress clears X-Forwarded-Proto from every peer, so
    Django sees plain http behind the https-only origin and redirects forever.

    A fresh WSGIHandler is built under the overrides because the boot-time
    handler froze the test-process settings (DEBUG=1, no origin) into its
    middleware chain; the rebuilt one carries the production https settings.
    """

    def _get(self, port, source, proto, xff=None, proto_value="https"):
        headers = {"Host": "nas.example"}
        if proto:
            headers["X-Forwarded-Proto"] = proto_value
        if xff:
            headers["X-Forwarded-For"] = xff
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
        # The once-per-peer warning state must not leak between tests.
        cli._warned_untrusted_peers.clear()
        self.addCleanup(cli._warned_untrusted_peers.clear)

    def _srv(self):
        kwargs = getattr(cli, "_proxy_kwargs", lambda: {})()
        handler = cli._forwarded_scheme_app(WSGIHandler())
        srv = create_server(handler, host="127.0.0.1", port=0, **kwargs)
        thread = threading.Thread(target=srv.run, daemon=True)
        thread.start()
        return srv, thread

    def test_forwarded_scheme_only_from_the_trusted_peer(self):
        with override_settings(**HTTPS_OVERRIDES):
            srv, thread = self._srv()
            try:
                port = srv.effective_port
                # The trusted proxy announces https: no redirect loop, no warning.
                with self.assertNoLogs("clipshelf.cli", level="WARNING"):
                    status, location = self._get(port, "127.0.0.1", proto=True)
                self.assertEqual(status, 200, f"Location: {location}")
                # The same proxy forwards its client. Waitress moves that
                # client into REMOTE_ADDR (trusted_proxy_count=1), so the
                # guard's peer is 203.0.113.7, not the proxy's 127.0.0.1. The
                # https scheme is the trust signal: still 200, still silent,
                # and the warned set stays empty.
                with self.assertNoLogs("clipshelf.cli", level="WARNING"):
                    status, location = self._get(
                        port, "127.0.0.1", proto=True, xff="203.0.113.7"
                    )
                self.assertEqual(status, 200, f"Location: {location}")
                self.assertEqual(cli._warned_untrusted_peers, set())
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

    def test_case_shifted_proto_from_the_trusted_proxy_does_not_loop(self):
        with override_settings(**HTTPS_OVERRIDES):
            srv, thread = self._srv()
            try:
                port = srv.effective_port
                # The proxy announces the scheme as "HTTPS". Waitress honors
                # it and normalizes only wsgi.url_scheme; Django compares the
                # raw header with "https" exactly and would read plain http,
                # answering a 301 back to this same URL forever.
                with self.assertNoLogs("clipshelf.cli", level="WARNING"):
                    status, location = self._get(
                        port,
                        "127.0.0.1",
                        proto=True,
                        xff="203.0.113.7",
                        proto_value="HTTPS",
                    )
                self.assertEqual((status, location), (200, None))
            finally:
                srv.close()
                thread.join(timeout=10)
        self.assertFalse(thread.is_alive())

    def test_untrusted_forwarded_https_warns_once_per_peer(self):
        with override_settings(**HTTPS_OVERRIDES):
            srv, thread = self._srv()
            try:
                port = srv.effective_port
                # The untrusted peer's https announcement is the loop case:
                # the redirect answers, and one warning names the peer and
                # the variable that must change.
                with self.assertLogs("clipshelf.cli", level="WARNING") as captured:
                    status, location = self._get(port, "127.0.0.2", proto=True)
                self.assertEqual(
                    (status, location), (301, "https://nas.example/setup")
                )
                joined = "\n".join(captured.output)
                self.assertIn("127.0.0.2", joined)
                self.assertIn("CLIPSHELF_TRUSTED_PROXY", joined)
                # Once per peer: a second request from the same peer stays silent.
                with self.assertNoLogs("clipshelf.cli", level="WARNING"):
                    self._get(port, "127.0.0.2", proto=True)
                # A different untrusted peer warns again with its own address.
                with self.assertLogs("clipshelf.cli", level="WARNING") as captured:
                    self._get(port, "127.0.0.3", proto=True)
                joined = "\n".join(captured.output)
                self.assertIn("127.0.0.3", joined)
                self.assertNotIn("127.0.0.2", joined)
            finally:
                srv.close()
                thread.join(timeout=10)
        self.assertFalse(thread.is_alive())


if __name__ == "__main__":
    from django.test.utils import get_runner

    # interactive=False: a leftover file test database must be clobbered like
    # test.sh's `clipshelf.py test --noinput`, never prompt on stdin.
    raise SystemExit(bool(get_runner(settings)(interactive=False).run_tests(["test_serve"])))
