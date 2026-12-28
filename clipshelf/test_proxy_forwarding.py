"""The serve proxy kwargs must name each client, not the proxy.

The per-address budgets (10 failed logins per minute, 30 failed key
attempts per hour) key on REMOTE_ADDR. _proxy_kwargs() decides what
waitress reports there: only a trusted_proxy_headers entry for
x-forwarded-for turns the address that the trusted proxy forwarded into
REMOTE_ADDR. Without it every client of the proxy shares one budget, so
one client's failed logins keep all users of the proxy out (v0.15.0 delta
review, CLIP-355). Each test runs a real waitress server with the
production kwargs and reads what it reports for the connection.
"""
import json
import socket
import threading

from django.test import SimpleTestCase, override_settings

from clipshelf.cli import _proxy_kwargs

TRUSTED = "127.0.0.1"
# The loopback /8 gives a second local peer without a second host.
OTHER_PEER = "127.0.0.2"


def _echo_app(environ, start_response):
    body = json.dumps(
        {
            "remote_addr": environ["REMOTE_ADDR"],
            "forwarded_for": environ.get("HTTP_X_FORWARDED_FOR", ""),
        }
    ).encode()
    start_response(
        "200 OK",
        [
            ("Content-Type", "application/json"),
            ("Content-Length", str(len(body))),
        ],
    )
    return [body]


class ServeProxyForwardingTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from waitress import create_server

        with override_settings(CLIPSHELF_TRUSTED_PROXY=TRUSTED):
            serve_kwargs = _proxy_kwargs()
        cls.server = create_server(
            _echo_app, host=TRUSTED, port=0, **serve_kwargs
        )
        cls.port = int(cls.server.effective_port)
        cls.thread = threading.Thread(target=cls.server.run, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.close()
        cls.thread.join(timeout=10)
        super().tearDownClass()

    def _get(self, *, peer, forwarded_for):
        """Send one request from ``peer`` and return the app's view."""
        lines = [
            "GET /probe HTTP/1.1",
            "Host: clipshelf.test",
            "Connection: close",
        ]
        if forwarded_for is not None:
            lines.append(f"X-Forwarded-For: {forwarded_for}")
        wire = ("\r\n".join(lines) + "\r\n\r\n").encode()
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind((peer, 0))
            sock.settimeout(10)
            sock.connect((TRUSTED, self.port))
            sock.sendall(wire)
            chunks = []
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                chunks.append(chunk)
        body = b"".join(chunks).rpartition(b"\r\n\r\n")[2]
        return json.loads(body)

    def test_forwarded_for_from_the_trusted_proxy_names_the_client(self):
        seen = self._get(peer=TRUSTED, forwarded_for="203.0.113.7")
        self.assertEqual(seen["remote_addr"], "203.0.113.7")

    def test_forwarded_for_from_another_peer_changes_nothing(self):
        seen = self._get(peer=OTHER_PEER, forwarded_for="203.0.113.7")
        self.assertEqual(seen["remote_addr"], OTHER_PEER)

    def test_only_the_address_the_trusted_proxy_saw_is_used(self):
        seen = self._get(peer=TRUSTED, forwarded_for="203.0.113.8, 203.0.113.9")
        self.assertEqual(seen["remote_addr"], "203.0.113.9")
