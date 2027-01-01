"""HTTP-observable defenses for the public API: privacy, auth boundaries,
idempotency/conflict, destination fallback, contributor-local removal.

Real database, real views, real authorization — no mocks.
"""

import contextlib
import hashlib
import json
import logging
import os
import random
import re
import secrets
import shutil
import string
import tempfile
import threading
import time
import traceback
import uuid
from datetime import timedelta
from io import StringIO
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib.auth import HASH_SESSION_KEY, get_user_model
from django.contrib.auth.hashers import make_password
from django.core import mail
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.mail.backends.base import BaseEmailBackend
from django.core.management import call_command
from django.http import Http404
from django.db import IntegrityError, connection, transaction
from django.db.models import F
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import get_resolver, resolve
from django.urls.resolvers import URLPattern, URLResolver
from django.utils import timezone
from allauth.account import app_settings as account_settings
from allauth.account.models import EmailAddress
from allauth.account.signals import password_changed

from clipshelf import accounts, imports, services, worker
from clipshelf import acquisition, judgment, views
from clipshelf.models import ImportRecord, ImportRequest
from clipshelf.models import ApiKey, Asset, Capture, Collection, CollectionInvitation, Contribution, Entry, History, Job, Membership

User = get_user_model()
PASSWORD = "test-pass-1234"


class FailingEmailBackend(BaseEmailBackend):
    """SMTP stand-in that always fails: pins that failed invitation sends
    never start the resend cooldown."""

    def send_messages(self, messages):
        raise RuntimeError("smtp relay down")


class ZeroSendEmailBackend(BaseEmailBackend):
    """SMTP stand-in that accepts nothing: send_messages returns zero, the
    quiet-refusal shape a broken relay can produce."""

    def send_messages(self, messages):
        return 0


class ApiTestCase(TestCase):
    def setUp(self):
        tmp = tempfile.mkdtemp(prefix="clipshelf-test-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        override = override_settings(DATA_DIR=tmp)
        override.enable()
        self.addCleanup(override.disable)
        self.alice = self._user("alice@example.com")
        self.bob = self._user("bob@example.com")
        self.alice_personal = services.personal_collection(self.alice)
        self.bob_personal = services.personal_collection(self.bob)
        self.instance_id = str(services.get_settings().instance_id)

    def _user(self, email):
        user = User.objects.create_user(
            username=email, email=email, password=PASSWORD
        )
        # api_auth requires a verified mailbox; unverified accounts stay locked out.
        EmailAddress.objects.create(
            user=user, email=email, verified=True, primary=True
        )
        return user

    def _login(self, user):
        client = Client()
        client.force_login(user)
        return client

    def _post_import(self, client, content, crid=None, collection=None,
                     user=None, **extra):
        actor = user or self.alice
        destination = collection or services.personal_collection(actor)
        data = {
            "client_request_id": crid or str(uuid.uuid4()),
            "collection_id": str(destination.id),
            "instance_id": self.instance_id,
            "user_id": str(actor.id),
        }
        data.update(extra)
        data["file"] = SimpleUploadedFile(
            "tiktok.json", content, content_type="application/json"
        )
        return client.post("/api/import", data=data)

    def _contribute(self, user, collection, url="https://example.com/widget",
                    asset_ct="text/html"):
        capture = Capture.objects.create(
            user=user,
            client_request_id=uuid.uuid4(),
            raw_text=url,
            requested_collection_id=collection.id,
            collection=collection,
            request_hash="h",
            received_at=timezone.now(),
            notice="",
        )
        job = Job.objects.create(
            capture=capture,
            collection=collection,
            url=url,
            state="done",
            acquisition="complete",
            interpretation="complete",
            attempts=1,
            warnings=[],
        )
        entry, _ = Entry.objects.get_or_create(
            collection=collection, kind="link", key=url
        )
        Contribution.objects.create(
            entry=entry, user=user, capture=capture, job=job, origin="test", data={}
        )
        if asset_ct:
            rel = f"jobs/{job.id}/page.html"
            full = os.path.join(os.path.realpath(self._data_dir()), rel)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w", encoding="utf-8") as fh:
                fh.write("<html><body>retained page</body></html>")
            Asset.objects.create(
                job=job,
                collection=collection,
                path=rel,
                kind="page",
                content_type=asset_ct,
                size=37,
                sha256="a" * 64,
                position=0,
            )
        return entry, job

    def _data_dir(self):
        from django.conf import settings

        return settings.DATA_DIR

    def _capture_body(self, user, collection=None, text=None, **overrides):
        body = {
            "client_request_id": str(uuid.uuid4()),
            "text": text or "look at https://example.com/widget",
            "collection_id": str(collection.id) if collection else None,
            "instance_id": self.instance_id,
            "user_id": str(user.id),
        }
        body.update(overrides)
        return body

    def _api_key(self, user, access="read", all_collections=None, collections=None,
                 expires_on=None):
        """Create an ApiKey row directly; returns (row, raw secret). Without
        an explicit all_collections, a collections list means a scoped key."""
        if all_collections is None:
            all_collections = collections is None
        secret = ApiKey.new_secret()
        key = ApiKey.objects.create(
            user=user,
            name="agent",
            key_hash=ApiKey.hash_secret(secret),
            prefix=secret[:14],
            bound_session_version=user.session_version,
            access=access,
            all_collections=all_collections,
            expires_on=expires_on,
        )
        if collections is not None:
            key.collections.set(collections)
        return key, secret

    def _auth(self, secret):
        """The Authorization header keyword arguments for one raw secret."""
        return {"HTTP_AUTHORIZATION": f"Bearer {secret}"}

    @staticmethod
    def _captured_logs():
        """Collect every log record fired inside the block, root logger.

        Unlike assertLogs this stays green when zero records fire: the
        assertion is what the records must NOT contain, not that logging
        happened.
        """

        class CollectingHandler(logging.Handler):
            def __init__(self):
                super().__init__()
                self.records = []

            def emit(self, record):
                self.records.append(record)

        @contextlib.contextmanager
        def capture():
            handler = CollectingHandler()
            root = logging.getLogger()
            root.addHandler(handler)
            try:
                yield handler.records
            finally:
                root.removeHandler(handler)

        return capture()


class InstanceProbeTests(ApiTestCase):
    def test_instance_probe_answers_without_credentials(self):
        # Finding A2 containment: the Android client verifies a candidate
        # origin through this view BEFORE sending it the session token, so
        # the probe itself must answer unauthenticated.
        client = Client()
        response = client.get("/api/instance")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"instance_id": self.instance_id})
        self.assertEqual(response["Cache-Control"], "no-store")


class AuthenticationBoundaryTests(ApiTestCase):
    def test_unauthenticated_reads_get_json_401(self):
        client = Client()
        for path in (
            "/api/me",
            "/api/collections",
            "/api/entries",
            "/api/captures",
            "/api/import",
        ):
            response = client.get(path)
            self.assertEqual(response.status_code, 401, path)
            self.assertIn("application/json", response["Content-Type"])
            self.assertIn(b'"detail"', response.content)
            self.assertFalse(response.content.lstrip().startswith(b"<"))

    def test_invalid_session_token_never_falls_back_to_cookie(self):
        client = self._login(self.alice)
        response = client.get("/api/me", HTTP_X_SESSION_TOKEN="forged-token")
        self.assertEqual(response.status_code, 401)
        self.assertIn("application/json", response["Content-Type"])

    def test_cookie_mutation_without_csrf_succeeds_by_default(self):
        # Deliberate Jellyfin-style default: plain HTTP on a LAN behind a VPN;
        # the Lax HttpOnly session cookie is the mutation boundary, not tokens.
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.alice)
        response = client.post(
            "/api/collections",
            data=json.dumps({"name": "Shop"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 201)

    @override_settings(CLIPSHELF_CSRF=True)
    def test_cookie_mutation_without_csrf_is_403_when_csrf_enabled(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.alice)
        response = client.post(
            "/api/collections",
            data=json.dumps({"name": "Shop"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 403)
        self.assertIn("application/json", response["Content-Type"])
        # Token requests skip CSRF only when the token itself validates.
        response = client.post(
            "/api/collections",
            data=json.dumps({"name": "Shop"}),
            content_type="application/json",
            HTTP_X_SESSION_TOKEN="forged-token",
        )
        self.assertEqual(response.status_code, 401)

    def test_secret_key_fallback_keeps_the_session(self):
        # Key rotation with SECRET_KEY_FALLBACKS keeps browser sessions: the
        # fallback hashes carry the clipshelf salt (session_version +
        # password), so Django's own fallback check can match them and rotate.
        old_key = "a" * 64
        new_key = "b" * 64
        client = Client()
        with override_settings(SECRET_KEY=old_key, SECRET_KEY_FALLBACKS=[]):
            client.force_login(self.alice)
            session_key_before = client.session.session_key
        with override_settings(SECRET_KEY=new_key, SECRET_KEY_FALLBACKS=[old_key]):
            response = client.get("/api/me")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["user"]["email"], self.alice.email)
            # Kept and rotated: fresh session key, hash re-signed under the
            # new primary key.
            self.assertNotEqual(client.session.session_key, session_key_before)
            self.assertEqual(
                client.session[HASH_SESSION_KEY], self.alice.get_session_auth_hash()
            )
            # An explicit session_version bump still revokes, fallback or not.
            self.alice.session_version += 1
            self.alice.save(update_fields=["session_version"])
            self.assertEqual(client.get("/api/me").status_code, 401)

    def test_forged_headers_grant_nothing(self):
        client = Client()
        response = client.get(
            "/api/me",
            HTTP_X_SESSION_TOKEN="forged",
            HTTP_X_FORWARDED_USER="alice@example.com",
            HTTP_X_REMOTE_USER="alice@example.com",
        )
        self.assertEqual(response.status_code, 401)


class ProxyAuthHeaderTests(ApiTestCase):
    """A reverse proxy forwards the browser's Authorization header, so a
    signed-in browser sends `Authorization: Basic ...` with every /api
    request. Only the Bearer scheme (one shared helper in api_auth and
    api_csrf) is a key attempt: a Basic header rides the cookie session
    with the full same-site checks and never spends the key fail budget,
    while a Bearer attempt never falls back to the cookie."""

    def setUp(self):
        super().setUp()
        # The api_key_fail budget counts in the process-local cache.
        cache.clear()
        _, self.secret = self._api_key(self.alice)

    def test_proxy_basic_header_keeps_the_cookie_session(self):
        client = self._login(self.alice)
        self.assertEqual(client.get("/api/me").status_code, 200)
        # Any non-Bearer scheme is ignored, whatever its case or shape.
        for value in ("Basic YTpi", "basic YTpi", "Digest xyz", "Negotiate"):
            response = client.get("/api/me", HTTP_AUTHORIZATION=value)
            self.assertEqual(response.status_code, 200, value)

    def test_unsafe_cross_origin_with_basic_header_is_403(self):
        client = self._login(self.alice)
        response = client.post(
            "/api/collections",
            data=json.dumps({"name": "Shop"}),
            content_type="application/json",
            HTTP_AUTHORIZATION="Basic YTpi",
            HTTP_ORIGIN="https://evil.example",
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json(), {"detail": "CSRF verification failed."})

    def test_malformed_bearer_stays_on_the_key_path(self):
        client = self._login(self.alice)
        for value in ("Bearer", "bearer", "Bearer forged-key", "Bearer a b"):
            response = client.get("/api/me", HTTP_AUTHORIZATION=value)
            self.assertEqual(response.status_code, 401, value)
            self.assertEqual(response.json()["detail"], "unauthenticated")

    def test_lowercase_bearer_scheme_is_a_key_attempt(self):
        response = Client().get(
            "/api/collections", HTTP_AUTHORIZATION=f"bearer {self.secret}"
        )
        self.assertEqual(response.status_code, 200)

    def test_basic_header_never_spends_the_key_fail_budget(self):
        keyed = Client()
        auth = self._auth(self.secret)
        with mock.patch.object(accounts, "API_KEY_FAIL_RATE", "2/h"):
            # Sanity: bad Bearer attempts do spend. Two fill the 2/h
            # budget, and a further bad key answers 429 over it.
            for _ in range(2):
                self.assertEqual(
                    Client().get(
                        "/api/me", HTTP_AUTHORIZATION="Bearer forged"
                    ).status_code,
                    401,
                )
            over = Client().get("/api/me", HTTP_AUTHORIZATION="Bearer forged")
            self.assertEqual(over.status_code, 429)
            self.assertEqual(
                over.json(),
                {"detail": "too many failed key attempts; try again soon"},
            )
            # A Basic header spends nothing: the budget stays free and the
            # valid key still authenticates.
            cache.clear()
            for _ in range(3):
                self.assertEqual(
                    Client().get(
                        "/api/me", HTTP_AUTHORIZATION="Basic YTpi"
                    ).status_code,
                    401,
                )
            self.assertEqual(keyed.get("/api/collections", **auth).status_code, 200)


class ApiKeyAccessTests(ApiTestCase):
    """A Bearer key sees only its scoped slice of the owner's library, and
    every route off accounts.API_KEY_ALLOWLIST refuses it (403 forbidden) —
    even with an admin owner, because app administration never implies key
    reach. Out-of-scope and unknown resources answer the same 404."""

    def setUp(self):
        super().setUp()
        # The capture budget counts in the process-local cache.
        cache.clear()
        self.shared = Collection.objects.create(
            name="Shared", kind="shared", owner=self.alice
        )
        self.entry, self.job = self._contribute(self.alice, self.alice_personal)
        self.out_entry, self.out_job = self._contribute(
            self.alice, self.shared, url="https://example.com/elsewhere"
        )
        self.asset = Asset.objects.get(job=self.job)
        self.out_asset = Asset.objects.get(job=self.out_job)
        self.key, self.secret = self._api_key(
            self.alice, collections=[self.alice_personal]
        )
        self.keyed = Client()

    def test_fail_budget_spent_by_bad_keys_spares_a_valid_key(self):
        # The lookup runs before the budget, and the key secret carries 256
        # random bits, so the budget guards load, not guessing: one client's
        # garbage must not invalidate another client's key at the same
        # address. (The old order gated the lookup on a dry run, so this
        # valid key came back 401.)
        spent = Client(REMOTE_ADDR="203.0.113.9")
        for _ in range(30):
            bad = spent.get("/api/entries", **self._auth("garbage"))
            self.assertEqual(bad.status_code, 401)
        valid = spent.get("/api/entries", **self._auth(self.secret))
        self.assertEqual(valid.status_code, 200)

    def test_further_bad_key_answers_429_over_the_budget(self):
        spent = Client(REMOTE_ADDR="203.0.113.10")
        for _ in range(30):
            self.assertEqual(
                spent.get("/api/entries", **self._auth("garbage")).status_code,
                401,
            )
        over = spent.get("/api/entries", **self._auth("garbage"))
        self.assertEqual(over.status_code, 429)
        self.assertEqual(
            over.json(),
            {"detail": "too many failed key attempts; try again soon"},
        )

    def test_read_key_lists_and_searches_only_its_scope(self):
        collections = self.keyed.get(
            "/api/collections", **self._auth(self.secret)
        ).json()["collections"]
        self.assertEqual(
            {c["id"] for c in collections}, {str(self.alice_personal.id)}
        )
        listing = self.keyed.get("/api/entries", **self._auth(self.secret)).json()
        self.assertEqual(
            {e["id"] for e in listing["entries"]}, {str(self.entry.id)}
        )
        self.assertEqual(listing["count"], 1)
        # Search runs inside the scope: the out-of-scope entry never matches.
        hit = self.keyed.get(
            "/api/entries", {"q": "widget"}, **self._auth(self.secret)
        )
        self.assertEqual(
            [e["id"] for e in hit.json()["entries"]], [str(self.entry.id)]
        )
        miss = self.keyed.get(
            "/api/entries", {"q": "elsewhere"}, **self._auth(self.secret)
        )
        self.assertEqual(miss.json()["entries"], [])
        scoped = self.keyed.get(
            "/api/entries", {"collection_id": str(self.alice_personal.id)},
            **self._auth(self.secret),
        )
        self.assertEqual(scoped.status_code, 200)
        self.assertEqual(scoped.json()["count"], 1)
        # An out-of-scope collection_id answers exactly like an unknown one.
        outside = self.keyed.get(
            "/api/entries", {"collection_id": str(self.shared.id)},
            **self._auth(self.secret),
        )
        self.assertEqual(outside.status_code, 404)
        self.assertEqual(outside.json(), {"detail": "no such resource"})

    def test_entry_and_asset_reads_are_scope_neutral_on_404(self):
        in_scope = self.keyed.get(
            f"/api/entries/{self.entry.id}", **self._auth(self.secret)
        )
        self.assertEqual(in_scope.status_code, 200)
        outside = self.keyed.get(
            f"/api/entries/{self.out_entry.id}", **self._auth(self.secret)
        )
        unknown = self.keyed.get(
            f"/api/entries/{uuid.uuid4()}", **self._auth(self.secret)
        )
        self.assertEqual(outside.status_code, 404)
        self.assertEqual(unknown.status_code, 404)
        # Neutrality rule: one detail whether or not the resource exists.
        self.assertEqual(outside.json(), unknown.json())
        self.assertEqual(outside.json(), {"detail": "no such resource"})
        asset = self.keyed.get(
            f"/api/assets/{self.asset.id}", **self._auth(self.secret)
        )
        self.assertEqual(asset.status_code, 200)
        self.assertEqual(
            b"".join(asset.streaming_content),
            b"<html><body>retained page</body></html>",
        )
        out_asset = self.keyed.get(
            f"/api/assets/{self.out_asset.id}", **self._auth(self.secret)
        )
        unknown_asset = self.keyed.get(
            f"/api/assets/{uuid.uuid4()}", **self._auth(self.secret)
        )
        self.assertEqual(out_asset.status_code, 404)
        self.assertEqual(unknown_asset.status_code, 404)
        self.assertEqual(out_asset.json(), unknown_asset.json())

    def test_read_key_cannot_capture_but_read_add_captures_in_scope(self):
        body = self._capture_body(self.alice, self.alice_personal)
        refused = self.keyed.post(
            "/api/captures",
            data=json.dumps(body),
            content_type="application/json",
            **self._auth(self.secret),
        )
        self.assertEqual(refused.status_code, 403)
        self.assertEqual(refused.json(), {"detail": "forbidden"})
        self.assertEqual(Capture.objects.count(), 2)

        _key_a, secret_a = self._api_key(
            self.alice, access="read_add", collections=[self.alice_personal]
        )
        accepted = self.keyed.post(
            "/api/captures",
            data=json.dumps(body),
            content_type="application/json",
            **self._auth(secret_a),
        )
        self.assertEqual(accepted.status_code, 201)
        self.assertEqual(
            accepted.json()["receipt"]["collection_id"],
            str(self.alice_personal.id),
        )
        out_body = self._capture_body(self.alice, self.shared)
        out_of_scope = self.keyed.post(
            "/api/captures",
            data=json.dumps(out_body),
            content_type="application/json",
            **self._auth(secret_a),
        )
        # A key capture never falls back to another collection: the answer is
        # the same 404 an unknown destination gets, never a fallback notice.
        self.assertEqual(out_of_scope.status_code, 404)
        self.assertEqual(out_of_scope.json(), {"detail": "no such resource"})
        _key_b, secret_b = self._api_key(
            self.alice, access="read_add", collections=[self.shared]
        )
        inbox_body = self._capture_body(self.alice, collection=None)
        no_fallback = self.keyed.post(
            "/api/captures",
            data=json.dumps(inbox_body),
            content_type="application/json",
            **self._auth(secret_b),
        )
        # The owner's default (Personal) collection is outside this key's
        # scope: the inbox destination must 404, never fall back into it.
        self.assertEqual(no_fallback.status_code, 404)
        self.assertEqual(no_fallback.json(), {"detail": "no such resource"})

    def test_key_refuses_every_route_off_the_allowlist(self):
        entry_id = str(self.entry.id)
        refusal_paths = [
            ("delete", f"/api/entries/{entry_id}", None),
            (
                "post",
                f"/api/collections/{self.alice_personal.id}/members",
                json.dumps({"email": "new@example.com"}),
            ),
            ("post", "/api/settings", json.dumps({})),
            ("post", "/api/keys", json.dumps({"name": "second key"})),
            ("get", "/api/me", None),
            ("get", "/api/feed", None),
        ]
        for method, path, body in refusal_paths:
            kwargs = self._auth(self.secret)
            if body is not None:
                kwargs.update(data=body, content_type="application/json")
            response = getattr(self.keyed, method)(path, **kwargs)
            self.assertEqual(response.status_code, 403, path)
            self.assertEqual(response.json(), {"detail": "forbidden"}, path)

    def test_admin_owners_key_still_cannot_reach_admin_routes(self):
        admin, _ = accounts.create_admin(
            "root@example.com", password=PASSWORD, verified=True
        )
        _admin_key, admin_secret = self._api_key(admin)
        admin_keyed = Client()
        response = admin_keyed.get(
            "/api/admin/users", **self._auth(admin_secret)
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json(), {"detail": "forbidden"})


class ApiKeyDenyWalkTests(ApiTestCase):
    """Deny by default, proven exhaustively: every URL pattern is walked
    with a valid read key. Allowlisted reads answer like the owner's own
    session; /api routes off the allowlist answer 403 forbidden; every
    non-API route (browser, static, allauth) ignores the header entirely."""

    @staticmethod
    def _redact_csrf(content):
        # The masked CSRF token that form pages embed changes on every
        # render, so redact it before comparing two fresh clients' bytes.
        return re.sub(
            rb'name="csrfmiddlewaretoken" value="[^"]*"',
            b'name="csrfmiddlewaretoken" value="redacted"',
            content,
        )

    @staticmethod
    def _pattern_routes():
        routes = []

        def walk(patterns, prefix):
            for pattern in patterns:
                if isinstance(pattern, URLResolver):
                    walk(pattern.url_patterns, prefix + str(pattern.pattern))
                elif isinstance(pattern, URLPattern):
                    routes.append(prefix + str(pattern.pattern))
                else:
                    raise AssertionError(f"unknown url pattern kind: {pattern!r}")

        walk(get_resolver("clipshelf.urls").url_patterns, "")
        return routes

    @staticmethod
    def _sample_path(route):
        """One concrete path per route: uuid -> fresh uuid, int -> 1,
        named regex groups -> x; the static regex serves the app css."""
        if route.startswith("^static/"):
            return "/static/clipshelf/app.css"
        route = route.replace("^", "").rstrip("$")
        route = re.sub(r"\(\?P<[^>]+>.*?\)", "x", route)

        def substitute(match):
            kind = match.group(1)
            if kind == "uuid":
                return str(uuid.uuid4())
            if kind == "int":
                return "1"
            return "x"

        path = re.sub(r"<([a-zA-Z]+):[^>]+>", substitute, route)
        if "(" in path or ")" in path:
            raise AssertionError(f"unhandled regex route: {route!r}")
        # URL routes carry no leading slash; requests and resolve() need one.
        return f"/{path}"

    def test_every_route_is_allowlisted_or_key_indifferent(self):
        _key, secret = self._api_key(self.alice)  # read, all_collections
        auth = self._auth(secret)
        routes = self._pattern_routes()
        self.assertTrue(routes, "the urlconf must yield patterns to walk")
        asserted = []
        for route in routes:
            path = self._sample_path(route)
            methods = ["GET"]
            if path.startswith("/api/"):
                methods.append("POST")
            for method in methods:
                self._assert_route(method, path, auth)
                asserted.append((route, method))
        # Totality: no pattern and no sampled method was skipped.
        expected = 0
        for route in routes:
            expected += 2 if self._sample_path(route).startswith("/api/") else 1
        self.assertEqual(len(asserted), expected)

    def _assert_route(self, method, path, auth):
        try:
            match = resolve(path)
            view_name = match.func.__name__
        except Http404:
            match = view_name = None  # unresolvable is deny, like the guard resolves it
        needed = accounts.API_KEY_ALLOWLIST.get(view_name, {}).get(method)
        allowed = needed is not None and (
            accounts._API_KEY_ACCESS_RANK[ApiKey.Access.READ]
            >= accounts._API_KEY_ACCESS_RANK[needed]
        )
        client = Client()
        if allowed and method == "GET":
            response = client.get(path, **auth)
            # The guard let it through; the view may still 404 an unknown id.
            self.assertIn(response.status_code, (200, 404), f"{method} {path}")
            if response.status_code == 404:
                self.assertEqual(
                    response.json(),
                    {"detail": "no such resource"},
                    f"{method} {path}",
                )
            return
        if allowed:  # a POST success needs real body state; covered by tests above
            return
        if match is not None and not getattr(match.func, "csrf_exempt", False):
            # Key-indifferent surface: no api_guard wrapper (the public
            # instance probe), so the key must change nothing at all.
            keyed_response = self._send(client, method, path, auth)
            bare_response = self._send(Client(), method, path, {})
            self.assertEqual(
                keyed_response.status_code, bare_response.status_code, f"{method} {path}"
            )
            self.assertEqual(
                self._redact_csrf(self._body(keyed_response)),
                self._redact_csrf(self._body(bare_response)),
                f"{method} {path}",
            )
            return
        if path.startswith("/api/"):
            response = self._send(client, method, path, auth)
            self.assertEqual(response.status_code, 403, f"{method} {path}")
            self.assertEqual(
                response.json(), {"detail": "forbidden"}, f"{method} {path}"
            )
            return
        # Non-API route: the key must change nothing at all. The masked CSRF
        # token that form pages embed changes on every render, so redact it
        # before the byte comparison; everything else must be identical.
        bare = Client()
        keyed_response = client.get(path, **auth)
        bare_response = bare.get(path)
        self.assertEqual(
            keyed_response.status_code, bare_response.status_code, f"GET {path}"
        )
        self.assertEqual(
            self._redact_csrf(self._body(keyed_response)),
            self._redact_csrf(self._body(bare_response)),
            f"GET {path}",
        )

    @staticmethod
    def _body(response):
        # FileResponse (the static route) streams; normal responses buffer.
        if hasattr(response, "streaming_content"):
            return b"".join(response.streaming_content)
        return response.content

    def _send(self, client, method, path, auth):
        if method == "GET":
            return client.get(path, **auth)
        return client.post(path, data="{}", content_type="application/json", **auth)


class ApiKeyLifecycleTests(ApiTestCase):
    """Creation needs a recent password reauthentication; the raw secret is
    shown once and never listed, logged or hashed twice. Revoke, expiry,
    account disable, password change and lost membership each end the key."""

    def setUp(self):
        super().setUp()
        cache.clear()

    def _create_key(self, client, **body):
        payload = {"name": "agent", "reauth_password": PASSWORD}
        payload.update(body)
        return client.post(
            "/api/keys", data=json.dumps(payload), content_type="application/json"
        )

    def test_create_lists_and_revoke(self):
        client = self._login(self.alice)
        refused = self._create_key(client, reauth_password=None)
        self.assertEqual(refused.status_code, 403)
        self.assertEqual(refused.json(), {"detail": "reauthentication_required"})

        created = self._create_key(
            client,
            access="read_add",
            all_collections=False,
            collection_ids=[str(self.alice_personal.id)],
            expires_on=str(timezone.localdate() + timedelta(days=30)),
        )
        self.assertEqual(created.status_code, 201)
        payload = created.json()
        secret = payload["secret"]
        self.assertTrue(secret.startswith("clips_"))
        row = ApiKey.objects.get(id=payload["key"]["id"])
        self.assertEqual(row.key_hash, ApiKey.hash_secret(secret))
        self.assertEqual(row.prefix, secret[:14])
        self.assertEqual(payload["key"]["prefix"], secret[:14])
        self.assertEqual(payload["key"]["access"], "read_add")
        self.assertFalse(payload["key"]["all_collections"])
        self.assertEqual(
            [c["id"] for c in payload["key"]["collections"]],
            [str(self.alice_personal.id)],
        )
        self.assertEqual(payload["key"]["expires_on"],
                         str(timezone.localdate() + timedelta(days=30)))

        listing = client.get("/api/keys")
        self.assertEqual(listing.status_code, 200)
        self.assertEqual(
            [k["id"] for k in listing.json()["keys"]], [payload["key"]["id"]]
        )
        # The list never carries the secret or its hash anywhere.
        self.assertNotIn(secret.encode(), listing.content)
        self.assertNotIn(b"key_hash", listing.content)
        self.assertNotIn("secret", listing.json()["keys"][0])

        revoked = client.delete(f"/api/keys/{payload['key']['id']}")
        self.assertEqual(revoked.status_code, 200)
        self.assertEqual(revoked.json(), {"removed": True})
        self.assertEqual(ApiKey.objects.count(), 0)
        after = Client().get("/api/entries", **self._auth(secret))
        self.assertEqual(after.status_code, 401)
        self.assertEqual(after.json(), {"detail": "unauthenticated"})

    def test_expired_key_is_unauthenticated_and_todays_expiry_still_works(self):
        _key, expired_secret = self._api_key(
            self.alice, expires_on=timezone.localdate() - timedelta(days=1)
        )
        response = Client().get("/api/entries", **self._auth(expired_secret))
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json(), {"detail": "unauthenticated"})
        # The boundary is inclusive: a key expiring today still reads today.
        _key, today_secret = self._api_key(
            self.alice, expires_on=timezone.localdate()
        )
        self.assertEqual(
            Client().get("/api/entries", **self._auth(today_secret)).status_code,
            200,
        )

    def test_admin_disable_kills_keys_and_reenabling_does_not_revive_them(self):
        admin, _ = accounts.create_admin(
            "root@example.com", password=PASSWORD, verified=True
        )
        admin_client = self._login(admin)
        _key, secret = self._api_key(self.alice)
        self.assertEqual(
            Client().get("/api/entries", **self._auth(secret)).status_code, 200
        )
        disabled = admin_client.post(
            f"/api/admin/users/{self.alice.pk}/status",
            data=json.dumps({"active": False, "reauth_password": PASSWORD}),
            content_type="application/json",
        )
        self.assertEqual(disabled.status_code, 200)
        self.assertFalse(User.objects.get(pk=self.alice.pk).is_active)
        after = Client().get("/api/entries", **self._auth(secret))
        self.assertEqual(after.status_code, 401)
        self.assertEqual(after.json(), {"detail": "unauthenticated"})
        reenabled = admin_client.post(
            f"/api/admin/users/{self.alice.pk}/status",
            data=json.dumps({"active": True, "reauth_password": PASSWORD}),
            content_type="application/json",
        )
        self.assertEqual(reenabled.status_code, 200)
        self.assertEqual(ApiKey.objects.filter(user=self.alice).count(), 0)
        self.assertEqual(
            Client().get("/api/entries", **self._auth(secret)).status_code, 401
        )

    def test_password_change_signal_revokes_keys(self):
        _key, secret = self._api_key(self.alice)
        self.assertEqual(
            Client().get("/api/entries", **self._auth(secret)).status_code, 200
        )
        password_changed.send(sender=User, request=None, user=self.alice)
        self.assertEqual(ApiKey.objects.filter(user=self.alice).count(), 0)
        response = Client().get("/api/entries", **self._auth(secret))
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json(), {"detail": "unauthenticated"})

    def test_failed_mail_password_change_still_ends_the_key(self):
        _key, secret = self._api_key(self.alice)
        self.assertEqual(
            Client().get("/api/entries", **self._auth(secret)).status_code, 200)
        # The real change-password form with a raising mail backend: allauth
        # saves the new password, then the notification send raises before
        # the password_changed signal fires, so no delete ever runs. The
        # binding alone must end the key.
        browser = Client(raise_request_exception=False)
        browser.force_login(self.alice)
        with override_settings(EMAIL_BACKEND="test_library.FailingEmailBackend"):
            failed = browser.post(
                "/accounts/password/change/",
                data={
                    "oldpassword": PASSWORD,
                    "password1": "changed-pass-456",
                    "password2": "changed-pass-456",
                },
            )
        self.assertEqual(failed.status_code, 500)
        # The row is still there — the binding, not a delete, now ends it.
        self.assertEqual(ApiKey.objects.filter(user=self.alice).count(), 1)
        after = Client().get("/api/entries", **self._auth(secret))
        self.assertEqual(after.status_code, 401)
        self.assertEqual(after.json(), {"detail": "unauthenticated"})

    def test_admin_recovery_ends_keys_without_the_reset_link(self):
        admin, _ = accounts.create_admin(
            "root@example.com", password=PASSWORD, verified=True
        )
        admin_client = self._login(admin)
        _key, secret = self._api_key(self.alice)
        self.assertEqual(
            Client().get("/api/entries", **self._auth(secret)).status_code, 200)
        recovered = admin_client.post(
            f"/api/admin/users/{self.alice.pk}/recover",
            data=json.dumps({"reauth_password": PASSWORD}),
            content_type="application/json",
        )
        self.assertEqual(recovered.status_code, 200)
        # Nobody ever completes the reset link: the recovery itself already
        # ended the key (session_version bump plus the row delete).
        self.assertEqual(ApiKey.objects.filter(user=self.alice).count(), 0)
        after = Client().get("/api/entries", **self._auth(secret))
        self.assertEqual(after.status_code, 401)
        self.assertEqual(after.json(), {"detail": "unauthenticated"})

    def test_key_created_while_disabled_stays_dead_after_reenable(self):
        real_new_secret = ApiKey.new_secret

        def disable_mid_request():
            # The admin acts from another process while the create request
            # is in flight: the same database effect as a user_status
            # disable, minus the key delete (this key does not exist yet).
            User.objects.filter(pk=self.alice.pk).update(
                is_active=False, session_version=F("session_version") + 1
            )
            return real_new_secret()

        with mock.patch.object(
            ApiKey, "new_secret", staticmethod(disable_mid_request)
        ):
            created = self._login(self.alice).post(
                "/api/keys",
                data=json.dumps({"name": "agent", "reauth_password": PASSWORD}),
                content_type="application/json",
            )
        self.assertEqual(created.status_code, 201)
        self.assertEqual(ApiKey.objects.filter(user=self.alice).count(), 1)
        secret = created.json()["secret"]
        # Re-enabling never revives a key created against the disabled
        # account: the stored binding predates the disable bump, and the
        # enable does not restore it.
        User.objects.filter(pk=self.alice.pk).update(is_active=True)
        after = Client().get("/api/entries", **self._auth(secret))
        self.assertEqual(after.status_code, 401)
        self.assertEqual(after.json(), {"detail": "unauthenticated"})

    def test_direct_password_change_ends_the_key_without_any_signal(self):
        _key, secret = self._api_key(self.alice)
        self.assertEqual(
            Client().get("/api/entries", **self._auth(secret)).status_code, 200)
        # `clipshelf.py changepassword` (Django's management command) and
        # the shell change the password directly: no allauth signal fires
        # and no delete runs — only the binding ends the key.
        self.alice.set_password("cli-pass-789")
        self.alice.save()
        self.assertEqual(ApiKey.objects.filter(user=self.alice).count(), 1)
        after = Client().get("/api/entries", **self._auth(secret))
        self.assertEqual(after.status_code, 401)
        self.assertEqual(after.json(), {"detail": "unauthenticated"})

    def test_api_created_key_authenticates(self):
        # The binding write on POST /api/keys is load-bearing: a key created
        # through the API must authenticate at once.
        created = self._login(self.alice).post(
            "/api/keys",
            data=json.dumps({"name": "agent", "reauth_password": PASSWORD}),
            content_type="application/json",
        )
        self.assertEqual(created.status_code, 201)
        secret = created.json()["secret"]
        self.assertEqual(
            Client().get("/api/entries", **self._auth(secret)).status_code, 200)

    def test_password_hash_upgrade_is_not_a_revocation(self):
        # Django rewrites an outdated password hash at the next successful
        # check ("Password hash upgrades shouldn't be considered password
        # changes"). A transparent upgrade moves neither the session
        # counter nor the key binding: no hasher change may end agents.
        old_encoded = make_password(PASSWORD, hasher="pbkdf2_sha256")
        User.objects.filter(pk=self.alice.pk).update(password=old_encoded)
        _key, secret = self._api_key(User.objects.get(pk=self.alice.pk))
        self.assertEqual(
            Client().get("/api/entries", **self._auth(secret)).status_code, 200)
        fresh = User.objects.get(pk=self.alice.pk)
        self.assertTrue(fresh.check_password(PASSWORD))
        self.assertNotEqual(fresh.password, old_encoded)  # the upgrade ran
        self.assertEqual(fresh.session_version, 1)
        self.assertEqual(
            Client().get("/api/entries", **self._auth(secret)).status_code, 200)

    def test_reauth_hash_upgrade_leaves_the_new_key_working(self):
        # The create request's own reauthentication can upgrade the stored
        # hash; the returned key must not be born dead.
        old_encoded = make_password(PASSWORD, hasher="pbkdf2_sha256")
        User.objects.filter(pk=self.alice.pk).update(password=old_encoded)
        # Login must fold the stored (outdated) hash: a fresh instance, not
        # the setUp one whose password the update above left behind.
        browser = Client()
        browser.force_login(User.objects.get(pk=self.alice.pk))
        created = browser.post(
            "/api/keys",
            data=json.dumps({"name": "agent", "reauth_password": PASSWORD}),
            content_type="application/json",
        )
        self.assertEqual(created.status_code, 201)
        # The reauthentication upgraded the stored hash in place.
        self.assertNotEqual(User.objects.get(pk=self.alice.pk).password, old_encoded)
        secret = created.json()["secret"]
        self.assertEqual(
            Client().get("/api/entries", **self._auth(secret)).status_code, 200)

    def test_secret_key_rotation_keeps_keys_working(self):
        # deploy/clipshelf.env.example rotates SECRET_KEY with
        # SECRET_KEY_FALLBACKS so users stay signed in; agents stay signed
        # in too: the key binding folds no SECRET_KEY material.
        _key, secret = self._api_key(self.alice)
        with override_settings(
            SECRET_KEY="rotated-" + "x" * 48,
            SECRET_KEY_FALLBACKS=[settings.SECRET_KEY],
        ):
            self.assertEqual(
                Client().get("/api/entries", **self._auth(secret)).status_code,
                200,
            )

    def test_admin_password_set_ends_keys(self):
        # accounts.create_admin can promote an existing account and set a
        # new password; that save must carry the session_version bump, or
        # the account's keys would survive the credential change.
        _key, secret = self._api_key(self.alice)
        self.assertEqual(
            Client().get("/api/entries", **self._auth(secret)).status_code, 200)
        user, created = accounts.create_admin(
            "alice@example.com", password="new-pass-456", verified=True
        )
        self.assertFalse(created)
        self.assertEqual(user.pk, self.alice.pk)
        self.assertEqual(User.objects.get(pk=self.alice.pk).session_version, 2)
        after = Client().get("/api/entries", **self._auth(secret))
        self.assertEqual(after.status_code, 401)
        self.assertEqual(after.json(), {"detail": "unauthenticated"})

    def test_membership_removal_ends_scoped_access_at_once(self):
        shared = Collection.objects.create(
            name="Team finds", kind="shared", owner=self.bob
        )
        Membership.objects.create(collection=shared, user=self.alice)
        entry, _job = self._contribute(self.alice, shared)
        _key, secret = self._api_key(
            self.alice, all_collections=False, collections=[shared]
        )
        keyed = Client()
        before = keyed.get(
            "/api/entries", {"collection_id": str(shared.id)},
            **self._auth(secret),
        )
        self.assertEqual(before.status_code, 200)
        self.assertEqual(
            {e["id"] for e in before.json()["entries"]}, {str(entry.id)}
        )
        listed = keyed.get("/api/collections", **self._auth(secret)).json()
        self.assertIn(str(shared.id), {c["id"] for c in listed["collections"]})

        Membership.objects.filter(collection=shared, user=self.alice).delete()
        after = keyed.get(
            "/api/entries", {"collection_id": str(shared.id)},
            **self._auth(secret),
        )
        self.assertEqual(after.status_code, 404)
        self.assertEqual(after.json(), {"detail": "no such resource"})
        listed = keyed.get("/api/collections", **self._auth(secret)).json()
        self.assertEqual(listed["collections"], [])

    def test_secret_never_reaches_the_logs_or_the_key_listing(self):
        key, secret = self._api_key(self.alice)
        keyed = Client()
        with self._captured_logs() as records:
            self.assertEqual(
                keyed.get("/api/entries", **self._auth(secret)).status_code, 200
            )
            # A request that FAILS while carrying the real secret (revoked
            # after the successful one) must not echo it into any record.
            key.delete()
            self.assertEqual(
                keyed.get("/api/entries", **self._auth(secret)).status_code, 401
            )
        rendered = []
        for record in records:
            rendered.append(record.getMessage())
            if record.exc_info:
                rendered.append("".join(traceback.format_exception(*record.exc_info)))
        for text in rendered:
            self.assertNotIn(secret, text)

        client = self._login(self.alice)
        created = self._create_key(client)
        self.assertEqual(created.status_code, 201)
        fresh_secret = created.json()["secret"]
        listing = client.get("/api/keys")
        self.assertNotIn(fresh_secret.encode(), listing.content)
        self.assertNotIn(b"key_hash", listing.content)


class ApiKeyCreateValidationTests(ApiTestCase):
    """POST /api/keys rejects an invalid create body with 400, no row and a
    JSON detail, and the key listing never names collections the user left."""

    def _create_key(self, client, **body):
        payload = {"name": "agent", "reauth_password": PASSWORD}
        payload.update(body)
        return client.post(
            "/api/keys", data=json.dumps(payload), content_type="application/json"
        )

    def test_create_unknown_collection_id_400(self):
        # The accessible id lets the old any-id check pass, so an unknown
        # id reached the insert and answered 500 there; the pair pins the
        # per-id refusal.
        client = self._login(self.alice)
        response = self._create_key(
            client,
            all_collections=False,
            collection_ids=[str(self.alice_personal.id), str(uuid.uuid4())],
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(ApiKey.objects.count(), 0)
        self.assertIn("detail", response.json())

    def test_create_foreign_collection_id_400(self):
        client = self._login(self.alice)
        response = self._create_key(
            client,
            all_collections=False,
            collection_ids=[str(self.bob_personal.id)],
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(ApiKey.objects.count(), 0)
        self.assertIn("detail", response.json())
        # A foreign id must be rejected without disclosing its collection name.
        self.assertNotIn(b"Personal", response.content)

    def test_create_mixed_collection_ids_400(self):
        client = self._login(self.alice)
        response = self._create_key(
            client,
            all_collections=False,
            collection_ids=[
                str(self.alice_personal.id),
                str(self.bob_personal.id),
            ],
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(ApiKey.objects.count(), 0)
        self.assertIn("detail", response.json())

    def test_create_all_collections_with_ids_400(self):
        # Only the explicit true conflicts; the panel sends both fields
        # for a scoped key.
        client = self._login(self.alice)
        response = self._create_key(
            client,
            all_collections=True,
            collection_ids=[str(self.alice_personal.id)],
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(ApiKey.objects.count(), 0)
        self.assertIn("detail", response.json())

    def test_create_empty_ids_keeps_all_default(self):
        # The base shape: an omitted all_collections with an empty
        # collection_ids list keeps the all-collections default.
        client = self._login(self.alice)
        response = self._create_key(client, collection_ids=[])
        self.assertEqual(response.status_code, 201)
        payload = response.json()
        self.assertTrue(payload["key"]["all_collections"])
        row = ApiKey.objects.get(id=payload["key"]["id"])
        self.assertTrue(row.all_collections)

    def test_create_expires_on_format_400(self):
        # Both alternate ISO forms parse to the same future date, so only
        # the exact-format check can refuse them; the past-date check
        # must stay out of this assertion.
        client = self._login(self.alice)
        future = timezone.localdate() + timedelta(days=30)
        iso = future.isocalendar()
        for value in (future.strftime("%Y%m%d"),
                      f"{iso[0]}-W{iso[1]:02d}-{iso[2]}"):
            response = self._create_key(client, expires_on=value)
            self.assertEqual(response.status_code, 400)
            self.assertEqual(ApiKey.objects.count(), 0)
            self.assertEqual(
                response.json()["detail"],
                "expires_on must be a date (YYYY-MM-DD)",
            )

    def test_create_expires_on_past_400(self):
        client = self._login(self.alice)
        response = self._create_key(
            client, expires_on=str(timezone.localdate() - timedelta(days=1))
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(ApiKey.objects.count(), 0)
        self.assertIn("detail", response.json())

        today = self._create_key(
            client, expires_on=str(timezone.localdate())
        )
        self.assertEqual(today.status_code, 201)
        self.assertEqual(ApiKey.objects.count(), 1)

    def test_create_non_string_name_400(self):
        client = self._login(self.alice)
        response = self._create_key(client, name=123)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(ApiKey.objects.count(), 0)
        self.assertIn("detail", response.json())

    def test_create_access_outside_choices_400(self):
        client = self._login(self.alice)
        response = self._create_key(client, access="write")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(ApiKey.objects.count(), 0)
        self.assertIn("detail", response.json())

    def test_listing_omits_left_collection(self):
        shared = Collection.objects.create(
            kind=Collection.Kind.SHARED, owner=self.bob, name="Joint"
        )
        Membership.objects.create(collection=shared, user=self.alice)
        client = self._login(self.alice)
        created = self._create_key(
            client,
            all_collections=False,
            collection_ids=[str(shared.id)],
        )
        self.assertEqual(created.status_code, 201)
        key_id = created.json()["key"]["id"]

        listing = client.get("/api/keys")
        self.assertEqual(listing.status_code, 200)
        # The panel floors the expiry field and the Expired badge on this
        # date, so the listing must carry the server's own today.
        self.assertEqual(listing.json()["today"],
                         timezone.localdate().isoformat())
        key_entry = next(
            k for k in listing.json()["keys"] if k["id"] == key_id
        )
        self.assertIn(
            "Joint", [c["name"] for c in key_entry["collections"]]
        )

        Membership.objects.get(collection=shared, user=self.alice).delete()
        after = client.get("/api/keys")
        self.assertEqual(after.status_code, 200)
        left_entry = next(
            k for k in after.json()["keys"] if k["id"] == key_id
        )
        self.assertEqual(left_entry["collections"], [])
        self.assertNotIn(b"Joint", after.content)


class ApiKeyReauthBindingTests(ApiTestCase):
    """The reauthentication window is bound to the session's own user:
    another account's fresh login must never vouch for a token client, and
    a token client's reauth records persist in the session its token names."""

    def setUp(self):
        super().setUp()
        cache.clear()

    def _stale_token(self, user):
        # Login with the clock two reauth windows in the past, so the token
        # session carries an authentication record that is no longer recent
        # under the default ACCOUNT_REAUTHENTICATION_TIMEOUT.
        stale = time.time() - 2 * account_settings.REAUTHENTICATION_TIMEOUT
        client = Client()
        with mock.patch("time.time", return_value=stale):
            response = client.post(
                "/_allauth/app/v1/auth/login",
                data=json.dumps({"email": user.email, "password": PASSWORD}),
                content_type="application/json",
            )
        self.assertEqual(response.status_code, 200)
        return response.json()["meta"]["session_token"]

    def _fresh_cookie_login(self, user):
        # A real password login: the browser session now carries a current
        # authentication record for this user (force_login records nothing
        # and could not reproduce the boundary).
        client = Client()
        client.get("/accounts/login/")
        response = client.post(
            "/accounts/login/",
            data={
                "login": user.email,
                "password": PASSWORD,
                "csrfmiddlewaretoken": client.cookies[settings.CSRF_COOKIE_NAME].value,
            },
            HTTP_ORIGIN="http://testserver",
        )
        self.assertEqual(response.status_code, 302)
        return client

    def test_other_users_fresh_login_never_reauthenticates_a_token(self):
        # An old stolen token of alice plus a fresh login cookie of another
        # account must not mint an api key for alice.
        alice_token = self._stale_token(self.alice)
        thief = self._fresh_cookie_login(self.bob)
        refused = thief.post(
            "/api/keys",
            data=json.dumps({"name": "stolen"}),
            content_type="application/json",
            headers={"x-session-token": alice_token},
        )
        self.assertEqual(refused.status_code, 403)
        self.assertEqual(refused.json(), {"detail": "reauthentication_required"})
        self.assertEqual(ApiKey.objects.count(), 0)
        # A token request never mints a browser session cookie.
        self.assertNotIn(settings.SESSION_COOKIE_NAME, refused.cookies)

    def test_token_client_reauth_password_books_the_window(self):
        alice_token = self._stale_token(self.alice)
        headers = {"x-session-token": alice_token}
        created = Client().post(
            "/api/keys",
            data=json.dumps({"name": "agent", "reauth_password": PASSWORD}),
            content_type="application/json",
            headers=headers,
        )
        self.assertEqual(created.status_code, 201)
        self.assertNotIn(settings.SESSION_COOKIE_NAME, created.cookies)
        self.assertEqual(ApiKey.objects.filter(user=self.alice).count(), 1)
        self.assertEqual(ApiKey.objects.filter(user=self.bob).count(), 0)
        # The reauth record lives in the token session: the follow-up token
        # request needs no password.
        again = Client().post(
            "/api/keys",
            data=json.dumps({"name": "agent-2"}),
            content_type="application/json",
            headers=headers,
        )
        self.assertEqual(again.status_code, 201)
        self.assertEqual(ApiKey.objects.filter(user=self.alice).count(), 2)

    def test_fresh_token_client_reauthenticates_from_its_own_login(self):
        # Control for the user binding: alice's own current login inside the
        # token session still satisfies the gate with no password.
        client = Client()
        response = client.post(
            "/_allauth/app/v1/auth/login",
            data=json.dumps({"email": self.alice.email, "password": PASSWORD}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        alice_token = response.json()["meta"]["session_token"]
        created = client.post(
            "/api/keys",
            data=json.dumps({"name": "agent"}),
            content_type="application/json",
            headers={"x-session-token": alice_token},
        )
        self.assertEqual(created.status_code, 201)
        self.assertEqual(ApiKey.objects.filter(user=self.alice).count(), 1)


class PrivacyTests(ApiTestCase):
    def setUp(self):
        super().setUp()
        self.entry, self.job = self._contribute(self.alice, self.alice_personal)
        self.asset = Asset.objects.get(job=self.job)

    def test_personal_library_invisible_to_other_users(self):
        bob = self._login(self.bob)
        response = bob.get("/api/entries")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["entries"], [])
        self.assertEqual(response.json()["count"], 0)
        response = bob.get(
            "/api/entries", {"collection_id": str(self.alice_personal.id)}
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(bob.get(f"/api/entries/{self.entry.id}").status_code, 404)
        self.assertEqual(bob.get(f"/api/assets/{self.asset.id}").status_code, 404)
        self.assertEqual(
            [c["id"] for c in bob.get("/api/captures").json()["captures"]], []
        )

    def test_counts_reveal_nothing_about_others(self):
        bob = self._login(self.bob)
        payload = bob.get("/api/entries").json()
        self.assertEqual(payload["count"], 0)
        me = bob.get("/api/me").json()
        self.assertNotIn(str(self.alice_personal.id), json.dumps(me))

    def test_no_store_on_private_reads(self):
        alice = self._login(self.alice)
        for path in ("/api/me", "/api/entries", f"/api/assets/{self.asset.id}"):
            response = alice.get(path)
            self.assertEqual(response["Cache-Control"], "no-store", path)

    def test_retained_html_served_inert(self):
        alice = self._login(self.alice)
        response = alice.get(f"/api/assets/{self.asset.id}")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response["Content-Type"].startswith("text/plain"))
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")
        self.assertIn("sandbox", response["Content-Security-Policy"])
        body = b"".join(response.streaming_content)
        self.assertNotIn(str(self._data_dir()).encode(), body)

    def test_asset_requires_remaining_contribution(self):
        Contribution.objects.filter(job=self.job).delete()
        alice = self._login(self.alice)
        response = alice.get(f"/api/assets/{self.asset.id}")
        self.assertEqual(response.status_code, 404)


class EntryListQueryBudgetTests(ApiTestCase):
    """The library list and the feed must load every entry's contributions
    with one prefetch per request: serialize_entry reads the prefetched
    list, so the query budget stays flat while the library grows."""

    def _populate(self, start, count):
        # One contribution per fresh entry: disjoint URLs keep the runs
        # disjoint (contribution uniqueness is entry+user+origin).
        for i in range(start, start + count):
            self._contribute(
                self.alice, self.alice_personal,
                url=f"https://example.com/widget-{i}",
            )

    def test_entry_list_query_budget_is_flat_in_entry_count(self):
        # One client for both reads: login session churn must not sit inside
        # the captured budget, only the endpoint's own queries may.
        client = self._login(self.alice)
        since = (timezone.now() - timedelta(hours=1)).isoformat()
        self._populate(0, 10)
        # Warm the client: the first authenticated request saves login
        # housekeeping into the session; it must not sit in the budget.
        client.get("/api/entries")
        with CaptureQueriesContext(connection) as small:
            first = client.get("/api/entries")
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json()["count"], 10)
        self._populate(10, 190)
        with self.assertNumQueries(len(small.captured_queries)):
            second = client.get("/api/entries")
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.json()["count"], 200)

    def test_feed_query_budget_is_flat_in_entry_count(self):
        # limit=200 lifts the default 100 cap so the scan serializes every
        # entry; one client keeps login churn out of the captured budget.
        client = self._login(self.alice)
        since = (timezone.now() - timedelta(hours=1)).isoformat()
        self._populate(0, 10)
        client.get("/api/feed", {"since": since, "limit": 200})
        with CaptureQueriesContext(connection) as small:
            first = client.get("/api/feed", {"since": since, "limit": 200})
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.json()["count"], 10)
        self._populate(10, 190)
        with self.assertNumQueries(len(small.captured_queries)):
            second = client.get("/api/feed", {"since": since, "limit": 200})
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.json()["count"], 200)


class EntryPrefetchBindLimitTests(ApiTestCase):
    """The list prefetch binds one SQL variable per selected entry; SQLite's
    build default ceiling is 32766 variables. Chunked queries keep any
    library below it, and the feed must not bind more entries than its
    response can carry. Each test shrinks the chunk or the limit so the
    bound per query stays observable without a huge library."""

    @staticmethod
    def _bound_ids(query):
        """Entry ids bound by the one IN list of a contributions query."""
        in_clause = query["sql"].split("IN (", 1)[1].split(")", 1)[0]
        return in_clause.count(",") + 1

    def _contribution_queries(self, context):
        return [
            q for q in context.captured_queries
            if 'FROM "clipshelf_contribution"' in q["sql"]
        ]

    def _populate(self, count):
        for i in range(count):
            self._contribute(
                self.alice, self.alice_personal,
                url=f"https://example.com/widget-{i}",
            )

    def test_entry_list_prefetch_binds_at_most_chunk_entries_per_query(self):
        self._populate(5)
        client = self._login(self.alice)
        client.get("/api/entries")  # warm: login housekeeping stays uncaptured
        with mock.patch.object(services, "PREFETCH_CHUNK", 2), \
                CaptureQueriesContext(connection) as captured:
            response = client.get("/api/entries")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["count"], 5)
        # A first-batch-only prefetch would still count 5: every returned
        # entry must carry its contributor, not just the early ones.
        for item in response.json()["entries"]:
            emails = [c.get("email") for c in item["contributors"]]
            self.assertIn("alice@example.com", emails, item["id"])
        queries = self._contribution_queries(captured)
        self.assertTrue(queries)
        for query in queries:
            self.assertLessEqual(self._bound_ids(query), 2, query["sql"])

    def test_feed_without_tag_binds_only_response_limit_entries(self):
        self._populate(5)
        client = self._login(self.alice)
        since = (timezone.now() - timedelta(hours=1)).isoformat()
        client.get("/api/feed", {"since": since, "limit": 1})  # warm
        with CaptureQueriesContext(connection) as captured:
            response = client.get("/api/feed", {"since": since, "limit": 1})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["count"], 1)
        queries = self._contribution_queries(captured)
        self.assertTrue(queries)
        for query in queries:
            self.assertLessEqual(self._bound_ids(query), 1, query["sql"])


    def test_tagged_feed_loads_only_the_batches_the_response_needs(self):
        # The tag scan keeps its full window, but a batch may load only
        # when the loop reaches it: with limit=1 and a matching newest
        # entry, no contribution beyond the first batch may bind.
        self._populate(6)
        Contribution.objects.update(data={"tags": ["news"]})
        client = self._login(self.alice)
        since = (timezone.now() - timedelta(hours=1)).isoformat()
        client.get("/api/feed", {"since": since, "tag": "news", "limit": 1})  # warm
        with mock.patch.object(services, "PREFETCH_CHUNK", 2), \
                CaptureQueriesContext(connection) as captured:
            response = client.get(
                "/api/feed", {"since": since, "tag": "news", "limit": 1}
            )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["count"], 1)
        self.assertEqual(body["entries"][0]["tags"], ["news"])
        emails = [c.get("email") for c in body["entries"][0]["contributors"]]
        self.assertIn("alice@example.com", emails)
        bound = sum(
            self._bound_ids(query) for query in self._contribution_queries(captured)
        )
        self.assertEqual(bound, 2)


class ContributorEmailPrivacyTests(ApiTestCase):
    """Contributor addresses travel only to the owner and to the
    contributor's own row: a member reading an entry another member added
    must not collect that member's email. The collection roster went
    owner-only for the same reason."""

    def _shared(self):
        self.carol = self._user("carol@example.com")
        shared = Collection.objects.create(
            name="Shared", kind="shared", owner=self.alice
        )
        Membership.objects.create(collection=shared, user=self.bob)
        Membership.objects.create(collection=shared, user=self.carol)
        # One entry, three contributions: carol added it, bob and the
        # owner joined in.
        entry, _ = self._contribute(self.carol, shared)
        self._contribute(self.bob, shared)
        self._contribute(self.alice, shared)
        return shared, entry

    def test_member_listing_hides_other_contributors_email(self):
        shared, _ = self._shared()
        payload = self._login(self.bob).get(
            "/api/entries", {"collection_id": str(shared.id)}
        ).json()
        self.assertEqual(payload["count"], 1)
        body = json.dumps(payload)
        self.assertNotIn("carol@example.com", body)
        self.assertNotIn("alice@example.com", body)
        rows = {c["id"]: c for c in payload["entries"][0]["contributors"]}
        self.assertEqual(rows[str(self.bob.id)]["email"], "bob@example.com")
        self.assertTrue(rows[str(self.bob.id)]["is_self"])
        self.assertNotIn("email", rows[str(self.carol.id)])
        self.assertFalse(rows[str(self.carol.id)]["is_self"])

    def test_member_detail_and_feed_hide_other_contributors_email(self):
        shared, entry = self._shared()
        bob = self._login(self.bob)
        detail = bob.get(f"/api/entries/{entry.id}").json()
        self.assertNotIn("carol@example.com", json.dumps(detail))
        self.assertNotIn("alice@example.com", json.dumps(detail))
        since = (timezone.now() - timedelta(hours=1)).isoformat()
        feed = bob.get("/api/feed", {"since": since}).json()
        self.assertEqual(feed["count"], 1)
        self.assertNotIn("carol@example.com", json.dumps(feed))
        self.assertNotIn("alice@example.com", json.dumps(feed))
        self.assertIn("bob@example.com", json.dumps(feed))

    def test_owner_still_sees_all_contributor_emails(self):
        shared, _ = self._shared()
        payload = self._login(self.alice).get(
            "/api/entries", {"collection_id": str(shared.id)}
        ).json()
        body = json.dumps(payload)
        self.assertIn("carol@example.com", body)
        self.assertIn("bob@example.com", body)
        self.assertIn("alice@example.com", body)
        rows = {c["id"]: c for c in payload["entries"][0]["contributors"]}
        self.assertTrue(rows[str(self.alice.id)]["is_self"])
        self.assertEqual(rows[str(self.carol.id)]["email"], "carol@example.com")


class CollectionMembershipTests(ApiTestCase):
    def setUp(self):
        super().setUp()
        # Invitation mail runs inline so outbox assertions are deterministic;
        # the endpoint's off-response-path delivery thread stays unexercised.
        inline = mock.patch.object(accounts, "deliver_async", lambda fn: fn())
        inline.start()
        self.addCleanup(inline.stop)
        # The owner-keyed invite throttle counts in the process-local cache.
        cache.clear()
        self.alice_client = self._login(self.alice)
        self.bob_client = self._login(self.bob)

    def _shared(self):
        response = self.alice_client.post(
            "/api/collections",
            data=json.dumps({"name": "Team finds"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 201)
        return Collection.objects.get(id=response.json()["collection"]["id"])

    def _invite(self, client, collection, email):
        return client.post(
            f"/api/collections/{collection.id}/members",
            data=json.dumps({"email": email}),
            content_type="application/json",
        )

    def _invite_link(self, email):
        """The mailed redemption path: every mail went to exactly this
        mailbox; the newest mail carries the newest live token."""
        self.assertTrue(all(m.to == [email] for m in mail.outbox))
        url = next(
            line.strip()
            for line in mail.outbox[-1].body.splitlines()
            if "/collections/invitations/" in line
        )
        return urlsplit(url).path

    def _link_from(self, index):
        """Redemption path of the i-th invitation mail."""
        url = next(
            line.strip()
            for line in mail.outbox[index].body.splitlines()
            if "/collections/invitations/" in line
        )
        return urlsplit(url).path

    def test_member_invite_outcomes_are_uniform(self):
        """No account-existence oracle: unknown mailbox, the owner themself,
        a current member and a fresh invitee get the same 202 envelope and
        the same request-path work — every valid address is written an
        invitation row; whether mail goes out is decided only in the
        delivery job, off the response path."""
        shared = self._shared()
        Membership.objects.create(collection=shared, user=self.bob)
        carol = self._user("carol@example.com")
        probes = [
            "nobody@example.com",
            self.bob.email,
            self.alice.email,
            carol.email,
        ]
        for email in probes:
            response = self._invite(self.alice_client, shared, email)
            self.assertEqual(response.status_code, 202)
            # No response field may vary beyond the echoed address: no user
            # id, no member object, no conflict class for the existing member.
            self.assertEqual(
                response.json(),
                {"invitation": {"email": email, "collection_id": str(shared.id)}},
            )
        # The write is uniform: every probed address got a row, so the fsync
        # commit cannot separate an invitable account from the rest.
        self.assertEqual(
            set(CollectionInvitation.objects.values_list("email", flat=True)),
            set(probes),
        )
        # Membership never materializes from a probe.
        self.assertEqual(
            Membership.objects.filter(collection=shared).count(), 1
        )
        # Only the delivery job mails, and only an invitable account: one
        # mail, to carol alone.
        self.assertEqual([message.to for message in mail.outbox], [[carol.email]])
        self.assertTrue(
            CollectionInvitation.objects.filter(
                email=carol.email, mailed_at__isnull=False
            ).exists()
        )
        # Re-inviting inside the cooldown answers identically and stays
        # quiet — and it never touches the mailed token, which remains the
        # live, redeemable invitation.
        response = self._invite(self.alice_client, shared, carol.email)
        self.assertEqual(response.status_code, 202)
        self.assertEqual(
            response.json(),
            {"invitation": {"email": carol.email, "collection_id": str(shared.id)}},
        )
        self.assertEqual(
            [message.to for message in mail.outbox], [[carol.email]]
        )
        mailed = CollectionInvitation.objects.filter(
            email=carol.email, mailed_at__isnull=False
        )
        self.assertEqual(mailed.count(), 1)
        self.assertTrue(mailed.filter(expires_at__gt=timezone.now()).exists())
        # The quiet resend added one inert unmailed row.
        self.assertEqual(
            CollectionInvitation.objects.filter(email=carol.email).count(), 2
        )

    def test_member_invite_resend_inside_cooldown_keeps_mailed_link(self):
        """A resend inside the cooldown stays quiet: the token already in the
        invitee's mailbox keeps working and still joins them."""
        shared = self._shared()
        self._invite(self.alice_client, shared, self.bob.email)
        link = self._invite_link(self.bob.email)
        response = self._invite(self.alice_client, shared, self.bob.email)
        self.assertEqual(response.status_code, 202)
        self.assertEqual(len(mail.outbox), 1)  # the quiet resend sent no mail
        # The mailed link redeems exactly as if no resend had happened.
        response = self.bob_client.get(link)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            Membership.objects.filter(collection=shared, user=self.bob).exists()
        )

    def test_member_invite_cooldown_is_per_collection(self):
        """A mailbox invited to different collections by different owners
        inside one cooldown window receives every invitation."""
        first = self._shared()  # alice's collection
        carol = self._user("carol@example.com")
        response = self.bob_client.post(
            "/api/collections",
            data=json.dumps({"name": "Bob finds"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 201)
        second = Collection.objects.get(id=response.json()["collection"]["id"])
        self._invite(self.alice_client, first, carol.email)
        self._invite(self.bob_client, second, carol.email)
        self.assertEqual(
            [message.to for message in mail.outbox],
            [[carol.email], [carol.email]],
        )
        self.assertEqual(
            CollectionInvitation.objects.filter(
                email=carol.email, mailed_at__isnull=False
            ).count(),
            2,
        )

    def test_member_removal_kills_outstanding_links(self):
        """Two mailed tokens more than a cooldown apart: joining with one
        spends the other, and removing the member burns everything left — a
        removed member can never rejoin through an outstanding link."""
        shared = self._shared()
        carol = self._user("carol@example.com")
        self._invite(self.alice_client, shared, carol.email)
        link_a = self._link_from(0)
        # A resend after the cooldown mails a second, newer token.
        CollectionInvitation.objects.update(
            mailed_at=timezone.now() - timedelta(minutes=11)
        )
        self._invite(self.alice_client, shared, carol.email)
        self.assertEqual(len(mail.outbox), 2)
        # Carol joins through the newer mail; the redemption itself spends
        # every other live token for her mailbox, so the older link is dead.
        response = self._login(carol).get(self._link_from(1))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            Membership.objects.filter(collection=shared, user=carol).exists()
        )
        self.assertFalse(
            CollectionInvitation.objects.filter(
                collection=shared,
                email=carol.email,
                accepted_by__isnull=True,
                expires_at__gt=timezone.now(),
            ).exists()
        )
        # A later invite of the current member mails nothing but leaves a
        # live row; removing the member must burn it, not just the membership.
        self._invite(self.alice_client, shared, carol.email)
        self.assertEqual(
            CollectionInvitation.objects.filter(
                collection=shared,
                email=carol.email,
                accepted_by__isnull=True,
                expires_at__gt=timezone.now(),
            ).count(),
            1,
        )
        response = self.alice_client.delete(
            f"/api/collections/{shared.id}/members/{carol.id}"
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(
            Membership.objects.filter(collection=shared, user=carol).exists()
        )
        self.assertFalse(
            CollectionInvitation.objects.filter(
                collection=shared,
                email=carol.email,
                accepted_by__isnull=True,
                expires_at__gt=timezone.now(),
            ).exists()
        )
        # The first mailed link must not re-admit carol.
        response = self._login(carol).get(link_a)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(
            Membership.objects.filter(collection=shared, user=carol).exists()
        )

    def test_member_reinvite_after_removal_inside_cooldown_mails(self):
        """A re-invite inside the cooldown after removal mails again: the
        burned, redeemed row must not count as the cooldown's live mail,
        and the fresh link joins the removed member."""
        shared = self._shared()
        carol = self._user("carol@example.com")
        self._invite(self.alice_client, shared, carol.email)
        response = self._login(carol).get(self._invite_link(carol.email))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            Membership.objects.filter(collection=shared, user=carol).exists()
        )
        response = self.alice_client.delete(
            f"/api/collections/{shared.id}/members/{carol.id}"
        )
        self.assertEqual(response.status_code, 200)
        # Re-invite minutes inside the 10-minute cooldown: the dead mailed
        # row stays quiet no longer, or the owner's resend would mail
        # nothing while the endpoint answers 202.
        response = self._invite(self.alice_client, shared, carol.email)
        self.assertEqual(response.status_code, 202)
        self.assertEqual(len(mail.outbox), 2)
        response = self._login(carol).get(self._invite_link(carol.email))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            Membership.objects.filter(collection=shared, user=carol).exists()
        )

    def test_removal_before_queued_job_runs_sends_no_mail(self):
        """A delivery job still queued when the member is removed finds its
        row burned: it sends nothing instead of mailing a dead link."""
        shared = self._shared()
        carol = self._user("carol@example.com")
        queued = []
        with mock.patch.object(accounts, "deliver_async", queued.append):
            response = self._invite(self.alice_client, shared, carol.email)
        self.assertEqual(response.status_code, 202)
        self.assertEqual(len(queued), 1)  # the job waits in the pool queue
        self.assertEqual(len(mail.outbox), 0)
        # Removal burns the outstanding unmailed row while the job waits.
        Membership.objects.create(collection=shared, user=carol)
        response = self.alice_client.delete(
            f"/api/collections/{shared.id}/members/{carol.id}"
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(
            CollectionInvitation.objects.filter(
                collection=shared,
                email=carol.email,
                accepted_by__isnull=True,
                expires_at__gt=timezone.now(),
            ).exists()
        )
        queued[0]()
        self.assertEqual(len(mail.outbox), 0)
        self.assertTrue(
            CollectionInvitation.objects.filter(
                email=carol.email, mailed_at__isnull=True
            ).exists()
        )

    def test_member_redemption_loses_to_a_concurrent_removal(self):
        """A removal that burns the token between the redemption's liveness
        read and its consume write wins: no membership is created."""
        shared = self._shared()
        carol = self._user("carol@example.com")
        self._invite(self.alice_client, shared, carol.email)
        link = self._invite_link(carol.email)
        real_filter = CollectionInvitation.objects.filter

        def burn_on_consume(*args, **kwargs):
            # Simulate the owner's removal burn landing between the view's
            # liveness read and its consume write.
            if kwargs.get("pk") is not None and kwargs.get("accepted_by__isnull") is True:
                real_filter(pk=kwargs["pk"]).update(
                    expires_at=timezone.now() - timedelta(seconds=1)
                )
            return real_filter(*args, **kwargs)

        with mock.patch.object(
            CollectionInvitation.objects, "filter", side_effect=burn_on_consume
        ):
            response = self._login(carol).get(link)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(
            Membership.objects.filter(collection=shared, user=carol).exists()
        )
        self.assertFalse(
            CollectionInvitation.objects.filter(
                accepted_by__isnull=False, expires_at__gt=timezone.now()
            ).exists()
        )

    def test_member_invite_smtp_failure_allows_resend(self):
        """A failed send starts no cooldown: the row stays unmailed and a
        resend retries the delivery immediately."""
        shared = self._shared()
        carol = self._user("carol@example.com")
        with override_settings(EMAIL_BACKEND="test_library.FailingEmailBackend"):
            response = self._invite(self.alice_client, shared, carol.email)
            self.assertEqual(response.status_code, 202)
        self.assertEqual(len(mail.outbox), 0)
        self.assertTrue(
            CollectionInvitation.objects.filter(
                email=carol.email, mailed_at__isnull=True
            ).exists()
        )
        response = self._invite(self.alice_client, shared, carol.email)
        self.assertEqual(response.status_code, 202)
        self.assertEqual([message.to for message in mail.outbox], [[carol.email]])
        mailed = CollectionInvitation.objects.filter(
            email=carol.email, mailed_at__isnull=False
        )
        self.assertEqual(mailed.count(), 1)
        self.assertTrue(mailed.filter(expires_at__gt=timezone.now()).exists())

    def test_member_invite_rate_limit_is_per_owner(self):
        """Over budget the answer stays 202 with the same envelope, but no
        row is written and no mail is queued: the budget belongs to the
        caller, never to the probed address, and each owner has their own."""
        shared = self._shared()
        carol = self._user("carol@example.com")
        with override_settings(CLIPSHELF_COLLECTION_INVITE_RATE="3/h/user"):
            for email in ("u1@example.com", "u2@example.com", carol.email):
                response = self._invite(self.alice_client, shared, email)
                self.assertEqual(response.status_code, 202)
                self.assertEqual(
                    response.json(),
                    {"invitation": {"email": email, "collection_id": str(shared.id)}},
                )
            # Budget spent: same answer, no state.
            response = self._invite(self.alice_client, shared, "u4@example.com")
            self.assertEqual(response.status_code, 202)
            self.assertEqual(
                response.json(),
                {"invitation": {"email": "u4@example.com", "collection_id": str(shared.id)}},
            )
        self.assertEqual(
            set(CollectionInvitation.objects.values_list("email", flat=True)),
            {"u1@example.com", "u2@example.com", carol.email},
        )
        self.assertEqual([message.to for message in mail.outbox], [[carol.email]])
        # Another owner still has their own budget.
        response = self.bob_client.post(
            "/api/collections",
            data=json.dumps({"name": "Bob finds"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 201)
        bob_shared = Collection.objects.get(id=response.json()["collection"]["id"])
        response = self._invite(self.bob_client, bob_shared, "u5@example.com")
        self.assertEqual(response.status_code, 202)
        self.assertTrue(
            CollectionInvitation.objects.filter(
                collection=bob_shared, email="u5@example.com"
            ).exists()
        )

    def test_member_invite_rejects_malformed_email(self):
        """Input validation stays existence-blind: 400 for syntax only."""
        shared = self._shared()
        response = self._invite(self.alice_client, shared, "not-an-email")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(CollectionInvitation.objects.count(), 0)
        self.assertEqual(len(mail.outbox), 0)

    def _admin_client(self):
        admin = self._user("root@example.com")
        admin.is_app_admin = True
        admin.save(update_fields=["is_app_admin"])
        return self._login(admin)

    def _admin_post(self, client, url, body):
        return client.post(
            url,
            data=json.dumps({**body, "reauth_password": PASSWORD}),
            content_type="application/json",
        )

    def _revoke(self, client, collection, email):
        return client.delete(
            f"/api/collections/{collection.id}/invitations",
            data=json.dumps({"email": email}),
            content_type="application/json",
        )

    def test_owner_revocation_kills_outstanding_links(self):
        """The owner can withdraw an unredeemed invitation: the burned link
        admits nobody, the answer never reveals whether a live invitation
        existed, and only the owner may revoke."""
        shared = self._shared()
        carol = self._user("carol@example.com")
        self._invite(self.alice_client, shared, carol.email)
        link = self._invite_link(carol.email)
        # An address with no live invitation answers exactly like one with:
        # revocation is no account oracle.
        response = self._revoke(self.alice_client, shared, "nobody@example.com")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {
                "revoked": {
                    "email": "nobody@example.com",
                    "collection_id": str(shared.id),
                }
            },
        )
        # Case-insensitive on the probed mailbox, like the invite itself.
        response = self._revoke(self.alice_client, shared, carol.email.upper())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {
                "revoked": {
                    "email": carol.email,
                    "collection_id": str(shared.id),
                }
            },
        )
        self.assertFalse(
            CollectionInvitation.objects.filter(
                collection=shared,
                email__iexact=carol.email,
                accepted_by__isnull=True,
                expires_at__gt=timezone.now(),
            ).exists()
        )
        # The mailed link no longer admits; no membership materializes.
        response = self._login(carol).get(link)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(
            Membership.objects.filter(collection=shared, user=carol).exists()
        )
        # Only the owner manages members; a member gets the same 403 as
        # everywhere else.
        Membership.objects.create(collection=shared, user=self.bob)
        response = self._revoke(self.bob_client, shared, carol.email)
        self.assertEqual(response.status_code, 403)

    def test_admin_disable_kills_the_owner_mailed_links(self):
        """An admin disabling an owner expires the owner's live
        invitations: the mailed links admit nobody, and re-enabling does
        not resurrect them."""
        shared = self._shared()
        carol = self._user("carol@example.com")
        self._invite(self.alice_client, shared, carol.email)
        link = self._invite_link(carol.email)
        admin_client = self._admin_client()
        response = self._admin_post(
            admin_client,
            f"/api/admin/users/{self.alice.pk}/status",
            {"active": False},
        )
        self.assertEqual(response.status_code, 200)
        self.alice.refresh_from_db()
        self.assertFalse(self.alice.is_active)
        self.assertFalse(
            CollectionInvitation.objects.filter(
                collection__owner=self.alice,
                accepted_by__isnull=True,
                expires_at__gt=timezone.now(),
            ).exists()
        )
        response = self._login(carol).get(link)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(
            Membership.objects.filter(collection=shared, user=carol).exists()
        )
        # Re-enabling never revives an expired invitation.
        response = self._admin_post(
            admin_client,
            f"/api/admin/users/{self.alice.pk}/status",
            {"active": True},
        )
        self.assertEqual(response.status_code, 200)
        response = self._login(carol).get(link)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(
            Membership.objects.filter(collection=shared, user=carol).exists()
        )

    def test_admin_disable_silences_queued_invitation_mail(self):
        """A delivery job still queued when the owner is disabled finds its
        row expired: nothing is mailed under the disabled owner's name."""
        shared = self._shared()
        carol = self._user("carol@example.com")
        queued = []
        with mock.patch.object(accounts, "deliver_async", queued.append):
            response = self._invite(self.alice_client, shared, carol.email)
        self.assertEqual(response.status_code, 202)
        self.assertEqual(len(queued), 1)
        self.assertEqual(len(mail.outbox), 0)
        admin_client = self._admin_client()
        response = self._admin_post(
            admin_client,
            f"/api/admin/users/{self.alice.pk}/status",
            {"active": False},
        )
        self.assertEqual(response.status_code, 200)
        queued[0]()
        self.assertEqual(len(mail.outbox), 0)
        # The job never reserved the row: it stays unmailed and dead.
        self.assertTrue(
            CollectionInvitation.objects.filter(
                email=carol.email, mailed_at__isnull=True
            ).exists()
        )

    def test_transfer_kills_the_old_owner_links(self):
        """Transferring a collection to a member expires the old owner's
        outstanding invitations: queued jobs send nothing, the old mailed
        link admits nobody, a row the disable left live is burned by the
        transfer, and even a live wrong-creator row is dead on redemption —
        while the new owner's own invitation works end to end."""
        shared = self._shared()
        carol = self._user("carol@example.com")
        Membership.objects.create(collection=shared, user=self.bob)
        admin_client = self._admin_client()
        self._invite(self.alice_client, shared, carol.email)
        old_link = self._link_from(0)
        # A second delivery still queued when the disable lands.
        CollectionInvitation.objects.update(
            mailed_at=timezone.now() - timedelta(minutes=11)
        )
        queued = []
        with mock.patch.object(accounts, "deliver_async", queued.append):
            response = self._invite(self.alice_client, shared, carol.email)
        self.assertEqual(response.status_code, 202)
        self.assertEqual(len(queued), 1)
        self.assertEqual(len(mail.outbox), 1)
        # Only a disabled owner's collection transfers.
        response = self._admin_post(
            admin_client,
            f"/api/admin/users/{self.alice.pk}/status",
            {"active": False},
        )
        self.assertEqual(response.status_code, 200)
        # A row the disable somehow left live and unaccepted: the transfer
        # must burn it.
        pre_transfer_token = secrets.token_urlsafe(32)
        CollectionInvitation.objects.create(
            collection=shared,
            email=carol.email,
            token_hash=accounts.invitation_token_hash(pre_transfer_token),
            created_by=self.alice,
            expires_at=timezone.now() + timedelta(hours=1),
        )
        response = self._admin_post(
            admin_client,
            f"/api/admin/collections/{shared.id}/transfer",
            {"owner_id": str(self.bob.pk)},
        )
        self.assertEqual(response.status_code, 200)
        shared.refresh_from_db()
        self.assertEqual(shared.owner, self.bob)
        self.assertFalse(
            CollectionInvitation.objects.filter(
                collection=shared,
                accepted_by__isnull=True,
                expires_at__gt=timezone.now(),
            ).exists()
        )
        # The queued job mails nothing after the disable and transfer.
        queued[0]()
        self.assertEqual(len(mail.outbox), 1)
        # The old mailed link no longer admits.
        response = self._login(carol).get(old_link)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(
            Membership.objects.filter(collection=shared, user=carol).exists()
        )
        # The second guard: a row that stays live past the transfer still
        # cannot admit, because its creator is no longer the collection's
        # active owner.
        stale_token = secrets.token_urlsafe(32)
        CollectionInvitation.objects.create(
            collection=shared,
            email=carol.email,
            token_hash=accounts.invitation_token_hash(stale_token),
            created_by=self.alice,
            expires_at=timezone.now() + timedelta(hours=1),
        )
        response = self._login(carol).get(f"/collections/invitations/{stale_token}")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(
            Membership.objects.filter(collection=shared, user=carol).exists()
        )
        # The new owner's own invitation works end to end: the mail goes
        # out and the link admits.
        CollectionInvitation.objects.update(
            mailed_at=timezone.now() - timedelta(minutes=11)
        )
        response = self._invite(self.bob_client, shared, carol.email)
        self.assertEqual(response.status_code, 202)
        self.assertEqual(len(mail.outbox), 2)
        response = self._login(carol).get(self._invite_link(carol.email))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            Membership.objects.filter(collection=shared, user=carol).exists()
        )

    def test_member_invite_accept_remove_and_permissions(self):
        shared = self._shared()
        # Non-owner cannot manage members.
        response = self._invite(self.bob_client, shared, self.bob.email)
        # Non-members are told nothing about a collection they cannot see.
        self.assertEqual(response.status_code, 404)
        # The owner invites bob; membership does not materialize yet.
        response = self._invite(self.alice_client, shared, self.bob.email)
        self.assertEqual(response.status_code, 202)
        self.assertFalse(
            Membership.objects.filter(collection=shared, user=self.bob).exists()
        )
        detail = self.alice_client.get(f"/api/collections/{shared.id}").json()
        emails = {m["email"] for m in detail["members"]}
        self.assertEqual(emails, {self.alice.email})
        self.assertTrue(
            next(m for m in detail["members"] if m["email"] == self.alice.email)[
                "is_owner"
            ]
        )
        # The emailed link, redeemed by the invited mailbox, joins bob.
        response = self.bob_client.get(self._invite_link(self.bob.email))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            Membership.objects.filter(collection=shared, user=self.bob).exists()
        )
        self.assertFalse(
            CollectionInvitation.objects.filter(accepted_by__isnull=True).exists()
        )
        detail = self.alice_client.get(f"/api/collections/{shared.id}").json()
        emails = {m["email"] for m in detail["members"]}
        self.assertEqual(emails, {self.alice.email, self.bob.email})
        # The collection appears in the invitee's own library.
        collections = self.bob_client.get("/api/collections").json()["collections"]
        self.assertIn(str(shared.id), [c["id"] for c in collections])
        # Re-inviting a current member answers the same 202, sends no mail.
        response = self._invite(self.alice_client, shared, self.bob.email)
        self.assertEqual(response.status_code, 202)
        self.assertEqual(len(mail.outbox), 1)
        # Redeeming the spent link again never duplicates membership.
        response = self.bob_client.get(self._invite_link(self.bob.email))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            Membership.objects.filter(collection=shared, user=self.bob).count(), 1
        )
        # Owner removal and non-owner management stay refused.
        self.assertEqual(
            self.alice_client.delete(
                f"/api/collections/{shared.id}/members/{self.alice.id}"
            ).status_code,
            400,
        )
        self.assertEqual(
            self.bob_client.delete(
                f"/api/collections/{shared.id}/members/{self.alice.id}"
            ).status_code,
            403,
        )

    def test_member_invite_redemption_guards(self):
        """Only the invited mailbox can redeem: other sign-ins, anonymous
        visitors and stale tokens get no membership."""
        shared = self._shared()
        carol = self._user("carol@example.com")
        self._invite(self.alice_client, shared, self.bob.email)
        link = self._invite_link(self.bob.email)
        # A different logged-in mailbox learns nothing and consumes nothing.
        response = self._login(carol).get(link)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(
            Membership.objects.filter(collection=shared, user=carol).exists()
        )
        self.assertTrue(
            CollectionInvitation.objects.filter(
                accepted_by__isnull=True, expires_at__gt=timezone.now()
            ).exists()
        )
        # Anonymous visitors log in first and return to the same link.
        response = Client().get(link)
        self.assertEqual(response.status_code, 302)
        self.assertIn("/accounts/login/", response["Location"])
        self.assertIn("next=", response["Location"])
        # A stale token is dead for everyone.
        CollectionInvitation.objects.update(expires_at=timezone.now() - timedelta(hours=1))
        response = self.bob_client.get(link)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(
            Membership.objects.filter(collection=shared, user=self.bob).exists()
        )

    def test_member_removal_by_owner(self):
        shared = self._shared()
        Membership.objects.create(collection=shared, user=self.bob)
        response = self.alice_client.delete(
            f"/api/collections/{shared.id}/members/{self.bob.id}"
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(
            Membership.objects.filter(collection=shared, user=self.bob).exists()
        )
        # Owner cannot be removed through this endpoint.
        Membership.objects.create(collection=shared, user=self.bob)
        self.assertEqual(
            self.alice_client.delete(
                f"/api/collections/{shared.id}/members/{self.alice.id}"
            ).status_code,
            400,
        )
        # Non-owner member cannot remove anyone.
        self.assertEqual(
            self.bob_client.delete(
                f"/api/collections/{shared.id}/members/{self.alice.id}"
            ).status_code,
            403,
        )

    def _pending_job(self, user, collection, state, **fields):
        capture = Capture.objects.create(
            user=user,
            client_request_id=uuid.uuid4(),
            raw_text="https://example.com/x",
            requested_collection_id=collection.id,
            collection=collection,
            request_hash="h",
            received_at=timezone.now(),
            notice="",
        )
        defaults = dict(
            state=state,
            acquisition="pending",
            interpretation="pending",
            attempts=0,
            warnings=[],
        )
        defaults.update(fields)
        return Job.objects.create(
            capture=capture,
            collection=collection,
            url="https://example.com/x",
            **defaults,
        )

    def test_member_removal_blocks_the_removed_members_pending_jobs(self):
        shared = self._shared()
        Membership.objects.create(collection=shared, user=self.bob)

        # Revocation must block bob's queued and retry jobs for this
        # collection in the same request; his personal job and alice's
        # job in the same collection stay queued.
        queued = self._pending_job(self.bob, shared, "queued")
        retrying = self._pending_job(self.bob, shared, "retry", retry_at=timezone.now())
        personal = self._pending_job(self.bob, self.bob_personal, "queued")
        others = self._pending_job(self.alice, shared, "queued")

        response = self.alice_client.delete(
            f"/api/collections/{shared.id}/members/{self.bob.id}"
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(
            Membership.objects.filter(collection=shared, user=self.bob).exists()
        )
        for job in (queued, retrying):
            job.refresh_from_db()
            self.assertEqual(job.state, "blocked")
            self.assertEqual(job.error, "collection access revoked")
            self.assertIsNone(job.retry_at)
            self.assertTrue(job.needs_attention)
        for job in (personal, others):
            job.refresh_from_db()
            self.assertEqual(job.state, "queued")

    def test_member_removal_blocks_the_removed_members_config_blocked_jobs(self):
        shared = self._shared()
        Membership.objects.create(collection=shared, user=self.bob)
        waiting = self._pending_job(
            self.bob, shared, "blocked", error=Job.CONFIG_ERROR)

        response = self.alice_client.delete(
            f"/api/collections/{shared.id}/members/{self.bob.id}"
        )
        self.assertEqual(response.status_code, 200)
        waiting.refresh_from_db()
        self.assertEqual(waiting.state, "blocked")
        self.assertEqual(waiting.error, "collection access revoked")
        self.assertIsNone(waiting.retry_at)
        self.assertTrue(waiting.needs_attention)

        # The worker claims config-blocked jobs as soon as an LLM exists;
        # the revoked member's job must not come back, or it would pause
        # churn through the attempt budget to a misleading "paused" error.
        cfg = services.get_settings()
        cfg.llm_base_url = "http://llm.test/v1"
        cfg.llm_model = "test-model"
        cfg.save()
        self.assertEqual([job.id for job in worker._claim_batch(4)], [])
        waiting.refresh_from_db()
        self.assertEqual(waiting.state, "blocked")
        self.assertEqual(waiting.error, "collection access revoked")

    def test_personal_collection_has_no_member_management(self):
        response = self.alice_client.post(
            f"/api/collections/{self.alice_personal.id}/members",
            data=json.dumps({"email": self.bob.email}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 403)

    def test_settings_rejects_non_writable_default(self):
        response = self.bob_client.post(
            "/api/settings",
            data=json.dumps({"default_collection_id": str(self.alice_personal.id)}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 404)
        response = self.alice_client.post(
            "/api/settings",
            data=json.dumps({"default_collection_id": str(self.alice_personal.id)}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json()["default_collection_id"], str(self.alice_personal.id)
        )

    def test_me_default_falls_back_after_membership_removal(self):
        shared = self._shared()
        Membership.objects.create(collection=shared, user=self.bob)
        response = self.bob_client.post(
            "/api/settings",
            data=json.dumps({"default_collection_id": str(shared.id)}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            self.alice_client.delete(
                f"/api/collections/{shared.id}/members/{self.bob.id}"
            ).status_code,
            200,
        )
        response = self.bob_client.get("/api/me")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json()["default_collection_id"], str(self.bob_personal.id)
        )

    def test_collection_detail_hides_member_emails_from_non_owner(self):
        """The roster is owner-only data: a member's detail view carries no
        address but their own, while the owner still sees everyone."""
        shared = self._shared()
        carol = self._user("carol@example.com")
        Membership.objects.create(collection=shared, user=self.bob)
        Membership.objects.create(collection=shared, user=carol)
        # The owner's view is unchanged: the full roster.
        detail = self.alice_client.get(f"/api/collections/{shared.id}").json()
        emails = {m["email"] for m in detail["members"]}
        self.assertEqual(
            emails, {self.alice.email, self.bob.email, carol.email}
        )
        # A member's view: their own row alone, nothing else.
        response = self.bob_client.get(f"/api/collections/{shared.id}")
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertNotIn(self.alice.email, body)
        self.assertNotIn(carol.email, body)
        detail = response.json()
        self.assertEqual(
            detail["members"],
            [{"id": str(self.bob.id), "email": self.bob.email, "is_owner": False}],
        )
        self.assertFalse(detail["collection"]["can_manage"])

    def test_collection_detail_caps_member_roster(self):
        """The owner's roster response is capped; member_count and
        members_truncated report the true size so the cap cannot hide
        members silently."""
        shared = self._shared()
        extra = User.objects.bulk_create(
            User(username=f"m{i}@example.com", email=f"m{i}@example.com")
            for i in range(views.MAX_ROSTER)  # owner + MAX_ROSTER members
        )
        Membership.objects.bulk_create(
            Membership(collection=shared, user=u) for u in extra
        )
        detail = self.alice_client.get(f"/api/collections/{shared.id}").json()
        self.assertEqual(len(detail["members"]), views.MAX_ROSTER)
        self.assertTrue(detail["members_truncated"])
        self.assertEqual(detail["member_count"], views.MAX_ROSTER + 1)
        self.assertTrue(detail["members"][0]["is_owner"])

    def test_resend_invitation_requeues_a_stamped_unsent_pair(self):
        """The command invites the address again, as the owner would: one
        fresh invitation with the normal TTL, one delivery attempt, and the
        new link redeems."""
        shared = self._shared()
        invitee = self._user("dana@example.com")
        # A stamp whose process died before the send: the queue swallows the
        # job, and the manual stamp leaves the artifact a crash leaves behind.
        with mock.patch.object(accounts, "deliver_async", lambda fn: None):
            self._invite(self.alice_client, shared, invitee.email)
        self.assertEqual(mail.outbox, [])
        stamped = CollectionInvitation.objects.get(
            collection=shared, email=invitee.email, accepted_by__isnull=True
        )
        CollectionInvitation.objects.filter(pk=stamped.pk).update(
            mailed_at=timezone.now() - timedelta(minutes=11), mailed_to=invitee
        )
        mail.outbox.clear()
        buf = StringIO()
        call_command(
            "resend_invitation",
            "--collection", str(shared.id),
            "--email", invitee.email,
            stdout=buf,
        )
        out = buf.getvalue()
        self.assertIn("handed to the locmem mail backend", out)
        replacement = (
            CollectionInvitation.objects.filter(
                collection=shared,
                email=invitee.email,
                accepted_by__isnull=True,
            )
            .exclude(pk=stamped.pk)
            .get()
        )
        self.assertIsNotNone(replacement.mailed_at)
        self.assertAlmostEqual(
            replacement.expires_at - timezone.now(),
            accounts.INVITATION_TTL,
            delta=timedelta(seconds=5),
        )
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [invitee.email])
        response = self._login(invitee).get(self._invite_link(invitee.email))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            Membership.objects.filter(collection=shared, user=invitee).exists()
        )

    def test_resend_invitation_reports_the_cooldown_instead_of_mailing(self):
        """Only the delivery job applies the cooldown: inside the window the
        command still creates the invitation, the job stays quiet, and the
        outcome line names the cooldown."""
        shared = self._shared()
        invitee = self._user("dana@example.com")
        with mock.patch.object(accounts, "deliver_async", lambda fn: None):
            self._invite(self.alice_client, shared, invitee.email)
        stamped = CollectionInvitation.objects.get(
            collection=shared, email=invitee.email, accepted_by__isnull=True
        )
        CollectionInvitation.objects.filter(pk=stamped.pk).update(
            mailed_at=timezone.now(), mailed_to=invitee
        )
        mail.outbox.clear()
        buf = StringIO()
        call_command(
            "resend_invitation",
            "--collection", str(shared.id),
            "--email", invitee.email,
            stdout=buf,
        )
        out = buf.getvalue()
        self.assertIn("inside the 10-minute resend cooldown", out)
        self.assertEqual(mail.outbox, [])
        self.assertEqual(
            CollectionInvitation.objects.filter(
                collection=shared, email=invitee.email
            ).count(),
            2,
        )

    def test_resend_invitation_reports_an_unknown_pair(self):
        """A pair with no live unaccepted invitation by the active owner
        gets one line, creates nothing and mails nothing."""
        shared = self._shared()
        buf = StringIO()
        call_command(
            "resend_invitation",
            "--collection", str(shared.id),
            "--email", "dana@example.com",
            stdout=buf,
        )
        out = buf.getvalue()
        self.assertIn("no live unaccepted invitation", out)
        self.assertEqual(CollectionInvitation.objects.count(), 0)
        self.assertEqual(mail.outbox, [])

    def test_resend_invitation_requires_both_options_and_rejects_empty_values(self):
        """Both options are required, and an empty value is an error. The
        command's existence is checked first, so an unknown command cannot
        satisfy the error assertions."""
        from django.core.management import CommandError
        from clipshelf.management.commands.resend_invitation import (
            Command as ResendCommand,
        )

        self.assertIn("--collection", ResendCommand.help)
        self.assertIn("--email", ResendCommand.help)
        shared = self._shared()
        with self.assertRaises(CommandError):
            call_command(
                "resend_invitation",
                "--collection", str(shared.id),
                "--email", "  ",
                stdout=StringIO(), stderr=StringIO(),
            )
        with self.assertRaises(CommandError):
            call_command(
                "resend_invitation",
                "--collection", " ",
                "--email", "dana@example.com",
                stdout=StringIO(), stderr=StringIO(),
            )
        with self.assertRaises(CommandError):
            call_command(
                "resend_invitation",
                "--email", "dana@example.com",
                stdout=StringIO(), stderr=StringIO(),
            )
        with self.assertRaises(CommandError):
            call_command(
                "resend_invitation",
                "--collection", str(shared.id),
                stdout=StringIO(), stderr=StringIO(),
            )

    def test_resend_invitation_mail_names_the_standard_days(self):
        """The replacement is an owner invite again: its mail states the
        standard validity, which matches the fresh deadline."""
        shared = self._shared()
        invitee = self._user("dana@example.com")
        with mock.patch.object(accounts, "deliver_async", lambda fn: None):
            self._invite(self.alice_client, shared, invitee.email)
        stamped = CollectionInvitation.objects.get(
            collection=shared, email=invitee.email, accepted_by__isnull=True
        )
        CollectionInvitation.objects.filter(pk=stamped.pk).update(
            mailed_at=timezone.now() - timedelta(minutes=11), mailed_to=invitee
        )
        mail.outbox.clear()
        call_command(
            "resend_invitation",
            "--collection", str(shared.id),
            "--email", invitee.email,
            stdout=StringIO(),
        )
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("expires after 7 days", mail.outbox[0].body)

    def test_resend_invitation_collection_option_scopes_the_send(self):
        """--collection scopes the existence check: a live invitation in
        another collection cannot satisfy the requested collection's pair,
        and with both pairs live only the requested one requeues."""
        first = self._shared()
        response = self.alice_client.post(
            "/api/collections",
            data=json.dumps({"name": "Second finds"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 201)
        second = Collection.objects.get(id=response.json()["collection"]["id"])
        invitee = self._user("dana@example.com")
        # Part A: the requested pair has no invitation at all, another
        # collection's live invitation for the same mailbox exists.
        with mock.patch.object(accounts, "deliver_async", lambda fn: None):
            self._invite(self.alice_client, second, invitee.email)
        mail.outbox.clear()
        buf = StringIO()
        call_command(
            "resend_invitation",
            "--collection", str(first.id),
            "--email", invitee.email,
            stdout=buf,
        )
        out = buf.getvalue()
        self.assertIn("no live unaccepted invitation", out)
        self.assertEqual(mail.outbox, [])
        self.assertEqual(
            CollectionInvitation.objects.filter(collection=first).count(), 0
        )
        self.assertEqual(
            CollectionInvitation.objects.filter(collection=second).count(), 1
        )
        # Part B: with both pairs live, only the requested collection's pair
        # gets a replacement and a delivery attempt.
        with mock.patch.object(accounts, "deliver_async", lambda fn: None):
            self._invite(self.alice_client, first, invitee.email)
        mail.outbox.clear()
        buf = StringIO()
        call_command(
            "resend_invitation",
            "--collection", str(first.id),
            "--email", invitee.email,
            stdout=buf,
        )
        out = buf.getvalue()
        self.assertIn("handed to the locmem mail backend", out)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [invitee.email])
        self.assertEqual(
            CollectionInvitation.objects.filter(collection=second).count(), 1
        )
        self.assertEqual(
            CollectionInvitation.objects.filter(
                collection=first, mailed_at__isnull=False
            ).count(),
            1,
        )

    def test_resend_invitation_reports_failure_when_the_send_fails(self):
        """A failed send is reported as failed. The backend may have accepted
        the mail before it raised, so the line never claims the mail went
        out or arrived."""
        shared = self._shared()
        invitee = self._user("dana@example.com")
        with mock.patch.object(accounts, "deliver_async", lambda fn: None):
            self._invite(self.alice_client, shared, invitee.email)
        stamped = CollectionInvitation.objects.get(
            collection=shared, email=invitee.email, accepted_by__isnull=True
        )
        CollectionInvitation.objects.filter(pk=stamped.pk).update(
            mailed_at=timezone.now() - timedelta(minutes=11), mailed_to=invitee
        )
        mail.outbox.clear()
        buf = StringIO()
        with override_settings(
            EMAIL_BACKEND="test_library.FailingEmailBackend"
        ), self.assertLogs("clipshelf.accounts", level="ERROR"):
            call_command(
                "resend_invitation",
                "--collection", str(shared.id),
                "--email", invitee.email,
                stdout=buf,
            )
        out = buf.getvalue()
        self.assertIn("failed, see the server log", out)
        self.assertNotIn("handed", out)
        replacement = (
            CollectionInvitation.objects.filter(
                collection=shared,
                email=invitee.email,
                accepted_by__isnull=True,
            )
            .exclude(pk=stamped.pk)
            .get()
        )
        self.assertIsNone(replacement.mailed_at)
        self.assertEqual(mail.outbox, [])

    def test_zero_accept_is_not_reported_as_handed(self):
        """A mail backend that accepts zero messages is a failed send: the
        delivery job undoes the fresh stamp and the command reports the
        failure."""
        shared = self._shared()
        invitee = self._user("dana@example.com")
        with mock.patch.object(accounts, "deliver_async", lambda fn: None):
            self._invite(self.alice_client, shared, invitee.email)
        stamped = CollectionInvitation.objects.get(
            collection=shared, email=invitee.email, accepted_by__isnull=True
        )
        CollectionInvitation.objects.filter(pk=stamped.pk).update(
            mailed_at=timezone.now() - timedelta(minutes=11), mailed_to=invitee
        )
        mail.outbox.clear()
        buf = StringIO()
        with override_settings(
            EMAIL_BACKEND="test_library.ZeroSendEmailBackend"
        ), self.assertLogs("clipshelf.accounts", level="ERROR") as logs:
            call_command(
                "resend_invitation",
                "--collection", str(shared.id),
                "--email", invitee.email,
                stdout=buf,
            )
        self.assertIn("accepted no message", "\n".join(logs.output))
        out = buf.getvalue()
        self.assertIn("failed, see the server log", out)
        self.assertNotIn("handed", out)
        replacement = (
            CollectionInvitation.objects.filter(
                collection=shared,
                email=invitee.email,
                accepted_by__isnull=True,
            )
            .exclude(pk=stamped.pk)
            .get()
        )
        self.assertIsNone(replacement.mailed_at)
        self.assertEqual(mail.outbox, [])

    def test_resend_invitation_without_smtp_host_says_so(self):
        """The handed line claims a missing SMTP host only when
        CLIPSHELF_SMTP_HOST is unset. The test clears the variable, so the
        suite also passes on a host with SMTP configured."""
        shared = self._shared()
        invitee = self._user("dana@example.com")
        with mock.patch.object(accounts, "deliver_async", lambda fn: None):
            self._invite(self.alice_client, shared, invitee.email)
        stamped = CollectionInvitation.objects.get(
            collection=shared, email=invitee.email, accepted_by__isnull=True
        )
        CollectionInvitation.objects.filter(pk=stamped.pk).update(
            mailed_at=timezone.now() - timedelta(minutes=11), mailed_to=invitee
        )
        mail.outbox.clear()
        buf = StringIO()
        with mock.patch.dict(os.environ):
            os.environ.pop("CLIPSHELF_SMTP_HOST", None)
            call_command(
                "resend_invitation",
                "--collection", str(shared.id),
                "--email", invitee.email,
                stdout=buf,
            )
        out = buf.getvalue()
        self.assertIn("handed to the locmem mail backend", out)
        self.assertIn("no SMTP host is configured", out)
        self.assertNotIn("delivered", out)

    def test_console_backend_with_smtp_host_names_no_missing_host(self):
        """Debug mode selects the console backend even with SMTP configured:
        the handed line claims no missing host when CLIPSHELF_SMTP_HOST is
        set."""
        shared = self._shared()
        invitee = self._user("dana@example.com")
        with mock.patch.object(accounts, "deliver_async", lambda fn: None):
            self._invite(self.alice_client, shared, invitee.email)
        stamped = CollectionInvitation.objects.get(
            collection=shared, email=invitee.email, accepted_by__isnull=True
        )
        CollectionInvitation.objects.filter(pk=stamped.pk).update(
            mailed_at=timezone.now() - timedelta(minutes=11), mailed_to=invitee
        )
        mail.outbox.clear()
        buf = StringIO()
        with mock.patch.dict(
            os.environ, {"CLIPSHELF_SMTP_HOST": "relay.clipshelf.test"}
        ):
            call_command(
                "resend_invitation",
                "--collection", str(shared.id),
                "--email", invitee.email,
                stdout=buf,
            )
        out = buf.getvalue()
        self.assertIn("handed to the locmem mail backend", out)
        self.assertNotIn("no SMTP host is configured", out)

    def test_resend_invitation_needs_only_one_live_row_of_the_pair(self):
        """Any live unaccepted invitation by the active owner satisfies the
        pair: two stamped rows with distinct stamps still produce exactly
        one replacement made by the active owner, never two."""
        shared = self._shared()
        invitee = self._user("dana@example.com")
        self._invite(self.alice_client, shared, invitee.email)
        older = CollectionInvitation.objects.get(
            collection=shared, email=invitee.email, accepted_by__isnull=True
        )
        with mock.patch.object(accounts, "deliver_async", lambda fn: None):
            self._invite(self.alice_client, shared, invitee.email)
        newer = (
            CollectionInvitation.objects.filter(
                collection=shared,
                email=invitee.email,
                accepted_by__isnull=True,
            )
            .exclude(pk=older.pk)
            .get()
        )
        CollectionInvitation.objects.filter(pk=older.pk).update(
            mailed_at=timezone.now() - timedelta(minutes=12), mailed_to=invitee
        )
        CollectionInvitation.objects.filter(pk=newer.pk).update(
            mailed_at=timezone.now() - timedelta(minutes=11), mailed_to=invitee
        )
        mail.outbox.clear()
        buf = StringIO()
        call_command(
            "resend_invitation",
            "--collection", str(shared.id),
            "--email", invitee.email,
            stdout=buf,
        )
        self.assertIn("handed to the locmem mail backend", buf.getvalue())
        self.assertEqual(len(mail.outbox), 1)
        replacements = CollectionInvitation.objects.filter(
            collection=shared,
            email=invitee.email,
            accepted_by__isnull=True,
        ).exclude(pk__in=[older.pk, newer.pk])
        self.assertEqual(replacements.count(), 1)
        self.assertEqual(replacements.get().created_by_id, shared.owner_id)

    def test_resend_invitation_does_not_infer_the_job_decision(self):
        """The command prints the job's own outcome instead of deriving it
        from row state: an invitee whose account went inactive stops the job
        before any cooldown decision, so a recent stamp must not produce a
        cooldown line."""
        shared = self._shared()
        invitee = self._user("dana@example.com")
        self._invite(self.alice_client, shared, invitee.email)
        row = CollectionInvitation.objects.get(
            collection=shared, email=invitee.email, accepted_by__isnull=True
        )
        CollectionInvitation.objects.filter(pk=row.pk).update(
            mailed_at=timezone.now() - timedelta(minutes=5), mailed_to=invitee
        )
        User.objects.filter(pk=invitee.pk).update(is_active=False)
        mail.outbox.clear()
        buf = StringIO()
        call_command(
            "resend_invitation",
            "--collection", str(shared.id),
            "--email", invitee.email,
            stdout=buf,
        )
        out = buf.getvalue()
        self.assertIn("not delivered, see the server log", out)
        self.assertNotIn("inside the 10-minute resend cooldown", out)
        self.assertNotIn("failed, see the server log", out)
        self.assertEqual(mail.outbox, [])

    def test_resend_invitation_reports_a_pair_revoked_while_it_waits(self):
        """The expiry cutoff is read under the lock: a revoke that lands
        while the command waits stamps its rows with a later time than any
        cutoff taken before the wait, so the command must report the pair
        gone instead of issuing a fresh link."""
        shared = self._shared()
        invitee = self._user("dana@example.com")
        with mock.patch.object(accounts, "deliver_async", lambda fn: None):
            self._invite(self.alice_client, shared, invitee.email)
        row = CollectionInvitation.objects.get(
            collection=shared, email=invitee.email, accepted_by__isnull=True
        )
        t0 = timezone.now()
        later = t0 + timedelta(minutes=10)
        clock = {"now": t0}

        def fake_now():
            return clock["now"]

        real_atomic = transaction.atomic
        real_filter = CollectionInvitation.objects.filter

        class RevokeOnEnter:
            """Advances the clock and revokes the row at lock time, the way
            an owner revoke that waited for the lock would land."""

            def __init__(self, *args, **kwargs):
                self._inner = real_atomic(*args, **kwargs)

            def __enter__(self):
                clock["now"] = later
                real_filter(pk=row.pk).update(expires_at=later)
                return self._inner.__enter__()

            def __exit__(self, *args):
                return self._inner.__exit__(*args)

        buf = StringIO()
        with mock.patch.object(
            transaction, "atomic", RevokeOnEnter
        ), mock.patch.object(timezone, "now", fake_now):
            call_command(
                "resend_invitation",
                "--collection", str(shared.id),
                "--email", invitee.email,
                stdout=buf,
            )
        out = buf.getvalue()
        self.assertIn("no live unaccepted invitation", out)
        self.assertEqual(
            CollectionInvitation.objects.filter(
                collection=shared, email=invitee.email
            ).count(),
            1,
        )
        self.assertEqual(mail.outbox, [])

    def test_resend_invitation_help_states_the_stamp_caveat(self):
        """The help says that a stamp does not prove a delivery and that a
        mailbox can get a second mail."""
        from clipshelf.management.commands.resend_invitation import Command

        self.assertIn("A stamp does not prove a delivery", Command.help)
        self.assertIn("second mail", Command.help)

    def test_redact_email_handles_a_quoted_local_part(self):
        """A quoted local part can contain '@': the mask splits at the last
        one, so nothing past the local part's first character survives."""
        masked = accounts._redact_email('"a@b"@example.com')
        self.assertEqual(masked, '"***@example.com')
        self.assertNotIn("a@b", masked)
        self.assertNotIn("b@example.com", masked)

    def test_delivery_job_logs_the_backend_handoff_not_a_send(self):
        """The job cannot claim a send: it names the mail backend that got
        the message, so a console-backend print never reads as SMTP mail."""
        shared = self._shared()
        invitee = self._user("dana@example.com")
        with self.assertLogs("clipshelf.accounts", level="INFO") as logs:
            self._invite(self.alice_client, shared, invitee.email)
        joined = "\n".join(logs.output)
        self.assertIn("stamped for delivery", joined)
        self.assertIn("handed to the locmem mail backend", joined)
        self.assertNotIn("mail sent", joined)
        self.assertEqual(len(mail.outbox), 1)

    def test_invitation_logs_redact_the_mailbox(self):
        """The default INFO logs carry no full invitee address: every
        invitation log line shapes the mailbox as first character and
        domain."""
        self.assertEqual(accounts._redact_email("dana@example.com"), "d***@example.com")
        self.assertEqual(accounts._redact_email("no-address"), "***")
        shared = self._shared()
        invitee = self._user("dana@example.com")
        with self.assertLogs("clipshelf.accounts", level="INFO") as logs:
            self._invite(self.alice_client, shared, invitee.email)
            self._invite(self.alice_client, shared, invitee.email)
        joined = "\n".join(logs.output)
        self.assertNotIn("dana@example.com", joined)
        self.assertEqual(joined.count("d***@example.com"), 3)

    def test_suppression_log_does_not_claim_mail_went_out(self):
        """A stamp can suppress a resend even when no mail was ever sent:
        the suppression line names the stamp, not a delivery."""
        shared = self._shared()
        invitee = self._user("dana@example.com")
        with self.assertLogs("clipshelf.accounts", level="INFO") as logs:
            self._invite(self.alice_client, shared, invitee.email)
            self._invite(self.alice_client, shared, invitee.email)
        joined = "\n".join(logs.output)
        self.assertIn("holds the cooldown window", joined)
        self.assertNotIn("mailed this mailbox", joined)

    def _recovery_docs_section(self):
        docs = Path(__file__).resolve().parent / "docs" / "operations.md"
        section = docs.read_text().split("## Invitation mail recovery", 1)[-1]
        return " ".join(section.split("## Backup and restore", 1)[0].split())

    def test_recovery_docs_state_the_stamp_caveat(self):
        """The runbook says in one sentence that a stamp does not prove a
        delivery and that a mailbox can get a second mail."""
        section = self._recovery_docs_section()
        self.assertIn("A stamp does not prove a delivery", section)
        self.assertIn("second mail", section)

    def test_recovery_docs_show_only_the_scoped_command(self):
        """The runbook shows the single-pair command with both options, in
        the plain form and in the Docker form."""
        section = self._recovery_docs_section()
        self.assertNotIn("resend_invitations", section)
        self.assertIn(
            "resend_invitation --collection <uuid> --email <address>", section
        )
        self.assertIn(
            "docker compose run --rm --entrypoint python web clipshelf.py "
            "resend_invitation --collection <uuid> --email <address>",
            section,
        )

    def test_recovery_docs_do_not_promise_full_redaction(self):
        """The runbook admits the failure traceback can name the full
        address instead of promising the logs never show it."""
        section = self._recovery_docs_section()
        self.assertNotIn("never in full", section)
        self.assertIn("traceback", section)


class MailDeliveryPoolTests(ApiTestCase):
    """The real off-response-path mail pool under overload: more invitation
    jobs than the worker bound never lift the thread count above the bound,
    and every queued job still delivers."""

    def test_overload_never_exceeds_the_worker_bound(self):
        bound = accounts.MAIL_WORKER_COUNT
        lock = threading.Lock()
        state = {"live": 0, "peak": 0, "done": 0}
        release = threading.Event()
        total = bound * 2 + 1

        def invitation_job():
            with lock:
                state["live"] += 1
                state["peak"] = max(state["peak"], state["live"])
            release.wait(10)
            with lock:
                state["live"] -= 1
                state["done"] += 1

        for _ in range(total):
            accounts.deliver_async(invitation_job)
        # Enqueueing never blocks, so the whole batch is queued before a
        # worker picks the first job; all workers fill up and hold there.
        for _ in range(500):
            with lock:
                if state["live"] == bound:
                    break
            time.sleep(0.01)
        with lock:
            self.assertEqual(state["live"], bound)
        # The pool, not one thread per request, owns the job threads.
        workers = [t for t in threading.enumerate() if t.name == "clipshelf-mail"]
        self.assertLessEqual(len(workers), bound)
        release.set()
        for _ in range(500):
            with lock:
                if state["done"] == total:
                    break
            time.sleep(0.01)
        with lock:
            self.assertEqual(state["peak"], bound)
            self.assertEqual(state["done"], total)


class ConcurrentInvitationMailTests(TransactionTestCase):
    """Two invitation jobs for one mailbox that run at once must decide in
    one serialized transaction: one mail goes out and exactly one token
    stays redeemable, so the invitee never holds two dead links.

    TransactionTestCase, not TestCase: the jobs run on their own threads
    with their own connections, so the request-written invitation rows must
    be committed before the jobs read them."""

    def setUp(self):
        tmp = tempfile.mkdtemp(prefix="clipshelf-concurrent-invite-test-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        override = override_settings(DATA_DIR=tmp)
        override.enable()
        self.addCleanup(override.disable)
        # The owner-keyed invite throttle counts in the process-local cache.
        cache.clear()
        self.alice = self._user("alice@example.com")
        self.carol = self._user("carol@example.com")
        self.alice_client = self._login(self.alice)

    def _user(self, email):
        user = User.objects.create_user(
            username=email, email=email, password=PASSWORD
        )
        # api_auth requires a verified mailbox; unverified accounts stay locked out.
        EmailAddress.objects.create(
            user=user, email=email, verified=True, primary=True
        )
        return user

    def _login(self, user):
        client = Client()
        client.force_login(user)
        return client

    def test_concurrent_jobs_mail_one_redeemable_token(self):
        shared = Collection.objects.create(
            name="Team finds", kind="shared", owner=self.alice
        )
        # Queue both jobs without running them, so both invitation rows are
        # committed before either job starts: the race under test is between
        # the two jobs, not between a job and the second request's write.
        jobs = []
        barrier = threading.Barrier(2, timeout=10)
        real_send = accounts.django_send_mail

        def gated_send(*args, **kwargs):
            try:
                barrier.wait()  # hold both senders inside SMTP at once
            except threading.BrokenBarrierError:
                pass  # the serialized decision keeps the second job quiet
            return real_send(*args, **kwargs)

        with mock.patch.object(accounts, "deliver_async", jobs.append):
            for _ in range(2):
                response = self.alice_client.post(
                    f"/api/collections/{shared.id}/members",
                    data=json.dumps({"email": self.carol.email}),
                    content_type="application/json",
                )
                self.assertEqual(response.status_code, 202)
        self.assertEqual(len(jobs), 2)

        results, failures = [], []

        def run_job(job):
            try:
                with mock.patch.object(accounts, "django_send_mail", gated_send):
                    job()
                results.append("ok")
            except Exception as exc:  # surfaced below, never hidden
                failures.append(exc)
            finally:
                connection.close()

        threads = [threading.Thread(target=run_job, args=(job,)) for job in jobs]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        for thread in threads:
            self.assertFalse(thread.is_alive())
        self.assertEqual(failures, [])
        self.assertEqual(sorted(results), ["ok", "ok"])
        # One email only: the loser of the serialized decision stays quiet
        # inside the cooldown instead of mailing a second, doomed link.
        self.assertEqual(
            [message.to for message in mail.outbox], [[self.carol.email]]
        )
        # Exactly one live token remains, and it is the mailed one: the
        # pre-fix race expired both rows after mailing both.
        live = CollectionInvitation.objects.filter(
            collection=shared,
            email=self.carol.email,
            accepted_by__isnull=True,
            expires_at__gt=timezone.now(),
        )
        self.assertEqual(live.count(), 1)
        self.assertIsNotNone(live.first().mailed_at)
        # The surviving link redeems end to end.
        url = next(
            line.strip()
            for line in mail.outbox[0].body.splitlines()
            if "/collections/invitations/" in line
        )
        response = self._login(self.carol).get(urlsplit(url).path)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            Membership.objects.filter(collection=shared, user=self.carol).exists()
        )


class RemovalTests(ApiTestCase):
    def test_contributor_removal_preserves_others(self):
        shared = Collection.objects.create(
            name="Shared", kind="shared", owner=self.alice
        )
        Membership.objects.create(collection=shared, user=self.bob)
        entry_a, job_a = self._contribute(self.alice, shared)
        entry_b, job_b = self._contribute(self.bob, shared)
        self.assertEqual(entry_a.id, entry_b.id)  # same URL, one entry
        asset_a = Asset.objects.get(job=job_a)

        response = self._login(self.bob).delete(f"/api/entries/{entry_a.id}")
        self.assertEqual(response.status_code, 200)
        # Alice's contribution survives; bob lost access to alice's asset via
        # his own removed contribution but keeps membership access.
        alice = self._login(self.alice)
        self.assertEqual(
            alice.get(f"/api/entries/{entry_a.id}").status_code, 200
        )
        self.assertEqual(
            alice.get(f"/api/assets/{asset_a.id}").status_code, 200
        )
        self.assertTrue(
            Contribution.objects.filter(entry=entry_a, user=self.alice).exists()
        )
        self.assertFalse(
            Contribution.objects.filter(entry=entry_a, user=self.bob).exists()
        )

    def test_sole_contributor_removal_removes_entry(self):
        shared = Collection.objects.create(
            name="Shared", kind="shared", owner=self.alice
        )
        entry, _ = self._contribute(self.alice, shared)
        response = self._login(self.alice).delete(f"/api/entries/{entry.id}")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            self._login(self.alice).get(f"/api/entries/{entry.id}").status_code,
            404,
        )

    def test_owner_may_moderate_member_contribution(self):
        shared = Collection.objects.create(
            name="Shared", kind="shared", owner=self.alice
        )
        Membership.objects.create(collection=shared, user=self.bob)
        entry, _ = self._contribute(self.bob, shared)
        response = self._login(self.alice).delete(f"/api/entries/{entry.id}")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(
            Contribution.objects.filter(entry=entry).exists()
        )

    def test_owner_removal_tombstones_every_contributor(self):
        shared = Collection.objects.create(
            name="Shared", kind="shared", owner=self.alice
        )
        Membership.objects.create(collection=shared, user=self.bob)
        entry, pending = self._contribute(self.bob, shared)
        response = self._login(self.alice).delete(f"/api/entries/{entry.id}")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            History.objects.filter(
                collection=shared, kind=History.Kind.REMOVED, url=entry.key
            ).count(),
            2,
        )
        # Bob's pending findings finish, but the owner's removal holds: no
        # contribution is re-attached and the entry stays absent.
        self.assertTrue(services.store_findings(
            pending, {"source": pending.url, "prompts": ["Use native interfaces."]}))
        pending.refresh_from_db()
        self.assertIn(
            "removed from this collection", " ".join(pending.warnings))
        self.assertFalse(
            Entry.objects.filter(collection=shared, key=entry.key).exists())
        self.assertFalse(
            Contribution.objects.filter(user=self.bob, job=pending).exists())


class MalformedRequestTests(ApiTestCase):
    """Malformed bodies never leak framework error pages: /api/ answers JSON."""

    def test_too_many_fields_on_import_is_json_400(self):
        alice = self._login(self.alice)
        # TooManyFieldsSent escapes the api wrapper's except chain and must
        # land in handler400, not Django's default HTML page. Sent as the
        # multipart upload the endpoint accepts; urlencoded bodies are
        # rejected earlier by the api_csrf body-type check.
        fields = {f"field{i}": "x" for i in range(1500)}
        response = alice.post("/api/import", data=fields, format="multipart")
        self.assertEqual(response.status_code, 400)
        self.assertTrue(response["Content-Type"].startswith("application/json"))
        self.assertEqual(response.json()["detail"], "malformed request")
        self.assertEqual(response["Cache-Control"], "no-store")

    def test_deep_json_on_captures_is_json_400(self):
        alice = self._login(self.alice)
        response = alice.post(
            "/api/captures",
            data=b"[" * 60000,
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertTrue(response["Content-Type"].startswith("application/json"))
        self.assertFalse(Capture.objects.exists())

    def test_deep_json_import_file_is_json_400(self):
        alice = self._login(self.alice)
        response = alice.post(
            "/api/import",
            data={
                "client_request_id": str(uuid.uuid4()),
                "collection_id": str(self.alice_personal.id),
                "instance_id": self.instance_id,
                "user_id": str(self.alice.id),
                "file": SimpleUploadedFile(
                    "tiktok.json", b"[" * 60000, content_type="application/json"
                ),
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertTrue(response["Content-Type"].startswith("application/json"))
        self.assertEqual(response.json()["detail"], "file is not valid JSON")
        staging = os.path.join(os.path.realpath(self._data_dir()), "staging")
        self.assertEqual(os.listdir(staging), [])

    def test_lone_surrogate_capture_text_is_json_400(self):
        # "\ud800" escapes survive json.loads but cannot be encoded to UTF-8;
        # the body parse rejects them so services never sees one and the
        # request answers a JSON 400, never a 500 traceback.
        alice = self._login(self.alice)
        response = alice.post(
            "/api/captures",
            data=json.dumps(
                {
                    "client_request_id": str(uuid.uuid4()),
                    "instance_id": self.instance_id,
                    "text": "https://example.com/x \ud800",
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertTrue(response["Content-Type"].startswith("application/json"))
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertEqual(Capture.objects.filter(user=self.alice).count(), 0)

    def test_lone_surrogate_collection_name_is_json_400(self):
        alice = self._login(self.alice)
        response = alice.post(
            "/api/collections",
            data=json.dumps({"name": "\ud800shop"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertTrue(response["Content-Type"].startswith("application/json"))
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertFalse(Collection.objects.exclude(kind="personal").exists())

    def test_bad_request_off_api_is_plain_text(self):
        from django.test import RequestFactory

        from clipshelf import views

        api = RequestFactory().post("/api/captures")
        self.assertEqual(views.bad_request(api).status_code, 400)
        self.assertTrue(
            views.bad_request(api)["Content-Type"].startswith("application/json")
        )
        page = RequestFactory().post("/setup")
        response = views.bad_request(page)
        self.assertEqual(response.status_code, 400)
        self.assertTrue(response["Content-Type"].startswith("text/plain"))
        self.assertEqual(response.content, b"bad request")


class CaptureTests(ApiTestCase):
    def setUp(self):
        super().setUp()
        # The capture and retry budgets count in the process-local cache,
        # whose fixed location persists across tests in one process.
        cache.clear()

    def _post_capture(self, client, body):
        return client.post(
            "/api/captures",
            data=json.dumps(body),
            content_type="application/json",
        )

    def _capture(self, client, capture_id):
        listing = client.get("/api/captures").json()["captures"]
        return next(c for c in listing if c["id"] == str(capture_id))

    def _retry(self, client, job_id):
        # The body the web UI sends: api_csrf rejects a body without
        # application/json on cookie requests, and the test client's
        # no-data POST default is multipart, not empty.
        return client.post(
            f"/api/jobs/{job_id}/retry", data="{}", content_type="application/json"
        )

    def test_idempotent_retry_and_conflict(self):
        alice = self._login(self.alice)
        body = self._capture_body(self.alice, self.alice_personal)
        first = self._post_capture(alice, body)
        self.assertEqual(first.status_code, 201)
        receipt = first.json()["receipt"]
        self.assertEqual(receipt["collection_id"], str(self.alice_personal.id))
        self.assertEqual(
            Capture.objects.filter(user=self.alice).count(), 1
        )
        second = self._post_capture(alice, body)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.json()["receipt"]["id"], receipt["id"])
        self.assertEqual(Capture.objects.filter(user=self.alice).count(), 1)
        conflict = self._post_capture(
            alice, dict(body, text="different https://example.com/other")
        )
        self.assertEqual(conflict.status_code, 409)

    def test_identity_validation(self):
        alice = self._login(self.alice)
        # Missing instance_id is invalid; wrong instance/user identity conflicts.
        self.assertEqual(
            self._post_capture(
                alice, self._capture_body(self.alice, instance_id=None)
            ).status_code,
            400,
        )
        response = self._post_capture(
            alice,
            self._capture_body(self.alice, self.alice_personal, instance_id=str(uuid.uuid4())),
        )
        self.assertEqual(response.status_code, 409)
        response = self._post_capture(
            alice,
            self._capture_body(self.alice, self.alice_personal, user_id=str(self.bob.id)),
        )
        self.assertEqual(response.status_code, 409)
        # user_id is optional and defaults to the authenticated account.
        body = self._capture_body(self.alice, self.alice_personal)
        body.pop("user_id")
        self.assertEqual(self._post_capture(alice, body).status_code, 201)

    def test_text_limits(self):
        alice = self._login(self.alice)
        self.assertEqual(
            self._post_capture(alice, self._capture_body(self.alice, text="no urls here")).status_code,
            400,
        )
        many = " ".join(f"https://example.com/{i}" for i in range(51))
        self.assertEqual(
            self._post_capture(alice, self._capture_body(self.alice, text=many)).status_code,
            400,
        )
        big = "https://example.com/x " + "y" * 33000
        oversized = self._post_capture(alice, self._capture_body(self.alice, text=big))
        self.assertEqual(oversized.status_code, 413)
        self.assertEqual(oversized.json()["detail"], "Text exceeds 32768 UTF-8 bytes.")
        # The ceiling is UTF-8 bytes, not characters: multibyte text can pass
        # every other check and still exceed it.
        multibyte = "https://example.com/x " + "é" * 18000
        self.assertGreater(len(multibyte.encode("utf-8")), 32768)
        self.assertEqual(
            self._post_capture(alice, self._capture_body(self.alice, text=multibyte)).status_code,
            413,
        )

    def test_missing_text_is_400(self):
        alice = self._login(self.alice)
        body = self._capture_body(self.alice)
        body.pop("text")
        response = self._post_capture(alice, body)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(Capture.objects.filter(user=self.alice).count(), 0)

    def test_request_body_ceiling_is_413(self):
        alice = self._login(self.alice)
        response = alice.post(
            "/api/captures",
            data=json.dumps({"text": "https://example.com/x " + "y" * 70000}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 413)

    def test_punctuation_canonicalization_and_idempotency(self):
        alice = self._login(self.alice)
        # Trailing punctuation and duplicates collapse to one canonical job.
        response = self._post_capture(
            alice,
            self._capture_body(
                self.alice,
                text="see https://example.com/widget. also https://example.com/widget/",
            ),
        )
        self.assertEqual(response.status_code, 201)
        detail = self._capture(alice, response.json()["receipt"]["id"])
        self.assertEqual(
            [j["url"] for j in detail["jobs"]], ["https://example.com/widget"]
        )
        # Same request id + differently punctuated text is different content,
        # so replay must conflict instead of returning the old capture.
        body = self._capture_body(self.alice, text="see https://example.com/widget.")
        first = self._post_capture(alice, body)
        self.assertEqual(first.status_code, 201)
        conflict = self._post_capture(
            alice, dict(body, text="see https://example.com/widget,")
        )
        self.assertEqual(conflict.status_code, 409)

    def test_capture_keeps_balanced_url_parentheses_and_trims_punctuation(self):
        alice = self._login(self.alice)
        url = "https://en.wikipedia.org/wiki/Python_(programming_language)"
        response = self._post_capture(
            alice, self._capture_body(self.alice, text=f"Read {url}. More prose.")
        )
        self.assertEqual(response.status_code, 201)
        capture_id = response.json()["receipt"]["id"]
        detail = self._capture(alice, capture_id)
        self.assertEqual([job["url"] for job in detail["jobs"]], [url])

    def test_unavailable_destination_falls_back_with_notice(self):
        shared = Collection.objects.create(
            name="Not mine", kind="shared", owner=self.alice
        )
        bob = self._login(self.bob)
        response = self._post_capture(
            bob, self._capture_body(self.bob, shared)
        )
        self.assertEqual(response.status_code, 201)
        receipt = response.json()["receipt"]
        self.assertEqual(receipt["collection_id"], str(self.bob_personal.id))
        self.assertTrue(receipt.get("notice"))

    def test_inbox_scoped_and_authorized(self):
        alice = self._login(self.alice)
        body = self._capture_body(self.alice, self.alice_personal)
        first = self._post_capture(alice, body)
        capture_id = first.json()["receipt"]["id"]
        listing = alice.get("/api/captures").json()
        self.assertEqual([c["id"] for c in listing["captures"]], [capture_id])
        self.assertEqual(self._capture(alice, capture_id)["receipt"]["id"], capture_id)
        # Other users cannot see the capture; wrong collection scoping 404s.
        self.assertEqual(
            [
                c["id"]
                for c in self._login(self.bob).get("/api/captures").json()[
                    "captures"
                ]
            ],
            [],
        )
        response = alice.get(
            "/api/captures", {"collection_id": str(self.bob_personal.id)}
        )
        self.assertEqual(response.status_code, 404)

    def test_captures_listing_is_paged_and_constant_query(self):
        col = self.alice_personal
        caps = Capture.objects.bulk_create(
            Capture(
                user=self.alice, client_request_id=uuid.uuid4(),
                raw_text=f"capture {i}", collection=col, request_hash="h" * 64,
            )
            for i in range(300)
        )
        Job.objects.bulk_create(
            Job(capture=c, collection=col, url=f"https://example.com/{i}")
            for i, c in enumerate(caps)
        )
        alice = self._login(self.alice)
        # Pre-warm: the setup middleware's user-exists probe is a one-way
        # module latch, so the first request in a fresh process pays it once.
        alice.get("/api/captures")
        # Session, user, verified email, settings row, page, jobs prefetch, count.
        with self.assertNumQueries(7):
            listing = alice.get("/api/captures").json()
        self.assertLessEqual(len(listing["captures"]), views.DEFAULT_PAGE)
        self.assertEqual(listing["count"], 300)
        seen = []
        for offset in range(0, 300, views.DEFAULT_PAGE):
            page = alice.get(
                "/api/captures", {"limit": views.DEFAULT_PAGE, "offset": offset}
            ).json()
            self.assertEqual(page["count"], 300)
            seen.extend(c["id"] for c in page["captures"])
        self.assertEqual(len(seen), 300)
        self.assertEqual(len(set(seen)), 300)
        small = alice.get("/api/captures", {"limit": 5}).json()
        self.assertEqual(len(small["captures"]), 5)
        self.assertEqual(small["count"], 300)

    def test_inbox_returns_a_bounded_raw_text_preview(self):
        alice = self._login(self.alice)
        text = "https://example.com/widget " + "x" * 600
        response = self._post_capture(
            alice, self._capture_body(self.alice, text=text)
        )
        self.assertEqual(response.status_code, 201)
        captures = alice.get("/api/captures").json()["captures"]
        self.assertEqual(len(captures), 1)
        self.assertEqual(captures[0]["text"], text[:500])

    def test_job_retry_rules(self):
        alice = self._login(self.alice)
        body = self._capture_body(self.alice, self.alice_personal)
        response = self._post_capture(alice, body)
        capture_id = response.json()["receipt"]["id"]
        detail = self._capture(alice, capture_id)
        job = detail["jobs"][0]
        job_row = Job.objects.get(id=job["id"])
        job_row.state = "blocked"
        job_row.error = "upstream blocked"
        job_row.save()

        # Other users cannot retry.
        self.assertEqual(
            self._retry(self._login(self.bob), job["id"]).status_code,
            404,
        )
        # In-flight job refuses retry.
        job_row.state = "queued"
        job_row.save()
        self.assertEqual(
            self._retry(alice, job["id"]).status_code, 409
        )
        # Blocked job requeues keeping history.
        job_row.state = "blocked"
        job_row.save()
        response = self._retry(alice, job["id"])
        self.assertEqual(response.status_code, 200)
        job_row.refresh_from_db()
        self.assertEqual(job_row.state, "queued")
        self.assertEqual(job_row.error, "upstream blocked")

    def test_job_projection_and_retry_across_states(self):
        alice = self._login(self.alice)
        response = self._post_capture(
            alice, self._capture_body(self.alice, self.alice_personal)
        )
        capture_id = response.json()["receipt"]["id"]
        job_id = Job.objects.get(capture_id=capture_id).id

        def projected(state, **fields):
            Job.objects.filter(id=job_id).update(**{"error": "", "retry_at": None, **fields})
            Job.objects.filter(id=job_id).update(state=state)
            detail = self._capture(alice, capture_id)["jobs"][0]
            self.assertEqual(detail["id"], str(job_id))
            return detail

        # In-flight jobs cannot be requeued.
        for state in ("queued", "running"):
            Job.objects.filter(id=job_id).update(state=state)
            detail = self._capture(alice, capture_id)["jobs"][0]
            self.assertEqual(detail["state"], state)
            self.assertTrue(detail["active"])
            self.assertFalse(detail["can_retry"])
            self.assertEqual(
                self._retry(alice, job_id).status_code, 409
            )

        # Scheduled-backoff jobs remain active and refuse immediate requeue.
        detail = projected("retry")
        self.assertTrue(detail["active"])
        self.assertFalse(detail["can_retry"])
        retry_job = Job.objects.get(id=job_id)
        self.assertTrue(retry_job.active)
        self.assertFalse(retry_job.can_retry)
        self.assertEqual(
            self._retry(alice, job_id).status_code, 409
        )
        retry_job.refresh_from_db()
        self.assertEqual(retry_job.state, "retry")

        # Blocked: attention projected, retry accepted, history kept.
        detail = projected("blocked", error="upstream blocked", acquisition="blocked")
        self.assertFalse(detail["active"])
        self.assertTrue(detail["needs_attention"])
        self.assertTrue(detail["can_retry"])
        self.assertEqual(self._retry(alice, job_id).status_code, 200)
        row = Job.objects.get(id=job_id)
        self.assertEqual(row.state, "queued")
        self.assertEqual(row.error, "upstream blocked")

        # Done jobs stay reprocessable; the fresh projection offers it again.
        detail = projected("done", acquisition="complete", interpretation="complete")
        self.assertFalse(detail["active"])
        self.assertFalse(detail["needs_attention"])
        self.assertTrue(detail["can_retry"])
        self.assertEqual(self._retry(alice, job_id).status_code, 200)
        self.assertEqual(Job.objects.get(id=job_id).state, "queued")
        # The requeued job now refuses a second concurrent retry.
        self.assertEqual(self._retry(alice, job_id).status_code, 409)

        # Interpretation-only failure still flags attention on an otherwise
        # finished job, and the projection drives capture aggregation.
        detail = projected("done", interpretation="error")
        self.assertTrue(detail["needs_attention"])
        listing = alice.get(
            "/api/captures", {"collection_id": str(self.alice_personal.id)}
        ).json()["captures"]
        target = next(c for c in listing if c["id"] == str(capture_id))
        self.assertTrue(any(j["needs_attention"] for j in target["jobs"]))

        # Terminal host: shelved as a link, projected as not needing attention.
        detail = projected("done", interpretation="blocked")
        self.assertTrue(detail["terminal"])
        self.assertFalse(detail["needs_attention"])
        self.assertTrue(detail["can_retry"])

        # Verdict projections: guardrail is state-scoped, screening_warnings
        # is the server-filtered, deduplicated sublist.
        detail = projected(
            "blocked", interpretation="blocked",
            error="interpreter-directed content detected; findings withheld")
        self.assertTrue(detail["guardrail"])
        self.assertEqual(self._retry(alice, job_id).status_code, 200)
        detail = self._capture(alice, capture_id)["jobs"][0]
        # requeued with the error still on the row: no longer a guardrail block
        self.assertFalse(detail["guardrail"])
        detail = projected(
            "blocked", error="findings withheld: danger 2.5",
            warnings=["screening dropped 1 unrelated entry", "other warn",
                      "screening dropped 1 unrelated entry"])
        self.assertTrue(detail["guardrail"])
        self.assertEqual(
            detail["screening_warnings"],
            ["screening dropped 1 unrelated entry"])
        detail = projected("blocked", error="upstream refused")
        self.assertFalse(detail["guardrail"])

    def test_capture_budget_answers_429_without_a_job(self):
        # One capture creates one job billed to the operator's LLM key, so
        # the per-user budget bounds the loop: the last POST in the window
        # answers 429 and creates no capture, the GET listing stays open,
        # and another user's budget is untouched.
        with override_settings(CLIPSHELF_CAPTURE_RATE="2/m/user"):
            alice = self._login(self.alice)
            for _ in range(2):
                self.assertEqual(
                    self._post_capture(
                        alice, self._capture_body(self.alice)
                    ).status_code,
                    201,
                )
            over = self._post_capture(alice, self._capture_body(self.alice))
            listing = alice.get("/api/captures")
            bob = self._login(self.bob)
            other = self._post_capture(bob, self._capture_body(self.bob))
        self.assertEqual(over.status_code, 429)
        self.assertEqual(over.json()["detail"],
                         "too many captures; try again soon")
        self.assertEqual(listing.status_code, 200)
        self.assertEqual(Capture.objects.filter(user=self.alice).count(), 2)
        self.assertEqual(other.status_code, 201)
        self.assertEqual(Capture.objects.filter(user=self.bob).count(), 1)

    def test_capture_rate_answers_429_on_the_second_post(self):
        # Each rate starts with a separate user's budget and no captures.
        for rate, user in (("1/h/user", self.alice), ("1/0.5h/user", self.bob)):
            with self.subTest(rate=rate), override_settings(CLIPSHELF_CAPTURE_RATE=rate):
                client = self._login(user)
                first = self._post_capture(client, self._capture_body(user))
                second = self._post_capture(client, self._capture_body(user))
                self.assertEqual(first.status_code, 201)
                self.assertEqual(second.status_code, 429)
                self.assertEqual(Capture.objects.filter(user=user).count(), 1)

    def test_resend_of_accepted_capture_skips_the_budget(self):
        # The Android outbox retries a timed-out POST with the same
        # client_request_id and treats 429 as a retry reason. The resend
        # replays the accepted capture and must not spend the budget, or
        # the replay would answer 429 for work the server already accepted.
        with override_settings(CLIPSHELF_CAPTURE_RATE="1/h/user"):
            alice = self._login(self.alice)
            body = self._capture_body(self.alice)
            first = self._post_capture(alice, body)
            self.assertEqual(first.status_code, 201)
            resend = self._post_capture(alice, body)
            self.assertEqual(resend.status_code, 200)
            self.assertEqual(
                resend.json()["receipt"]["id"], first.json()["receipt"]["id"])
            # The resend spent nothing: the next distinct capture still
            # answers 429, and only one capture exists.
            over = self._post_capture(alice, self._capture_body(self.alice))
        self.assertEqual(over.status_code, 429)
        self.assertEqual(Capture.objects.filter(user=self.alice).count(), 1)

    def test_retry_budget_answers_429_without_requeue(self):
        alice = self._login(self.alice)
        response = self._post_capture(
            alice, self._capture_body(self.alice, self.alice_personal)
        )
        job_id = Job.objects.get(capture_id=response.json()["receipt"]["id"]).id

        def blocked():
            Job.objects.filter(id=job_id).update(
                state="blocked", error="upstream blocked", retry_at=None
            )

        with override_settings(CLIPSHELF_JOB_RETRY_RATE="1/m/user"):
            blocked()
            first = self._retry(alice, job_id)
            self.assertEqual(first.status_code, 200)
            blocked()
            over = self._retry(alice, job_id)
        self.assertEqual(over.status_code, 429)
        self.assertEqual(over.json()["detail"], "too many retries; try again soon")
        # The over-budget press requeued nothing.
        self.assertEqual(Job.objects.get(id=job_id).state, "blocked")


class EntryApiTests(ApiTestCase):
    def test_query_validation(self):
        alice = self._login(self.alice)
        self.assertEqual(
            alice.get("/api/entries", {"kind": "bogus"}).status_code, 400
        )
        self.assertEqual(
            alice.get("/api/entries", {"limit": "0"}).status_code, 400
        )
        self.assertEqual(
            alice.get("/api/entries", {"limit": "abc"}).status_code, 400
        )

    def test_member_reads_shared_entry(self):
        shared = Collection.objects.create(
            name="Shared", kind="shared", owner=self.alice
        )
        Membership.objects.create(collection=shared, user=self.bob)
        entry, _ = self._contribute(self.alice, shared)
        payload = self._login(self.bob).get(f"/api/entries/{entry.id}").json()
        self.assertEqual(payload["entry"]["id"], str(entry.id))
        self.assertTrue(payload["assets"])
        listing = self._login(self.bob).get(
            "/api/entries", {"collection_id": str(shared.id)}
        ).json()
        self.assertEqual(listing["count"], 1)

    def test_category_filter_matches_members_case_insensitively(self):
        entry, _ = self._contribute(self.alice, self.alice_personal)
        Contribution.objects.filter(entry=entry, user=self.alice).update(
            data={"categories": ["Review", "Reading"]}
        )
        response = self._login(self.alice).get("/api/entries", {"cat": "rEvIeW"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["count"], 1)
        self.assertEqual(response.json()["entries"][0]["id"], str(entry.id))

    def test_category_counts_cover_the_whole_library(self):
        # 150 entries; "Zebra" sorts after the first page of titles, so the
        # counts must not be taken from the returned page alone.
        for i in range(150):
            entry, _ = self._contribute(
                self.alice, self.alice_personal,
                f"https://example.com/item-{i:03d}", asset_ct="")
            if i >= 100:
                Contribution.objects.filter(entry=entry, user=self.alice).update(
                    data={"categories": ["Zebra"]}
                )
        # The web client's first load requests sort=az, limit=100.
        payload = self._login(self.alice).get(
            "/api/entries", {"sort": "az", "limit": "100"}
        ).json()
        self.assertEqual(payload["count"], 150)
        self.assertEqual(len(payload["entries"]), 100)
        self.assertFalse(any("Zebra" in item["cat"] for item in payload["entries"]))
        self.assertEqual(payload["cats"], {"Other": 100, "Zebra": 50})

    def test_cats_count_every_label_of_an_entry(self):
        # An entry with two labels must count under both: the rail chip for
        # each label filters on the whole cat list, so its count must match.
        shared, _ = self._contribute(
            self.alice, self.alice_personal, "https://example.com/two-labels")
        Contribution.objects.filter(entry=shared, user=self.alice).update(
            data={"categories": ["Python", "Django"]}
        )
        payload = self._login(self.alice).get("/api/entries").json()
        self.assertEqual(payload["cats"], {"Python": 1, "Django": 1})
        for label in ("Python", "Django"):
            filtered = self._login(self.alice).get(
                "/api/entries", {"cat": label}).json()
            self.assertEqual(filtered["count"], payload["cats"][label])
            self.assertEqual(
                [item["id"] for item in filtered["entries"]], [str(shared.id)])

    def test_other_filter_matches_uncategorized_and_real_category(self):
        uncategorized, _ = self._contribute(
            self.alice, self.alice_personal, "https://example.com/uncategorized"
        )
        categorized, _ = self._contribute(
            self.alice, self.alice_personal, "https://example.com/other"
        )
        Contribution.objects.filter(entry=categorized, user=self.alice).update(
            data={"categories": ["Other"]}
        )
        response = self._login(self.alice).get("/api/entries", {"cat": "Other"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["count"], 2)
        self.assertEqual(
            {item["id"] for item in response.json()["entries"]},
            {str(uncategorized.id), str(categorized.id)},
        )

    def test_az_sorts_prompts_by_text_and_untitled_links_by_url(self):
        titled, _ = self._contribute(self.alice, self.alice_personal)
        Contribution.objects.filter(entry=titled).update(data={"title": "Middle link"})
        untitled, _ = self._contribute(
            self.alice, self.alice_personal, "https://example.com/plain")
        Contribution.objects.filter(entry=untitled).update(data={"text": "aardvark page text"})
        for text in ("zulu prompt", "alpha prompt"):
            prompt = Entry.objects.create(
                collection=self.alice_personal, kind="prompt", key=text)
            Contribution.objects.create(
                entry=prompt, user=self.alice, origin="test", data={"text": text})
        response = self._login(self.alice).get("/api/entries", {"sort": "az"})
        self.assertEqual(
            [item["url"] or item["text"] for item in response.json()["entries"]],
            ["alpha prompt", "https://example.com/plain", "https://example.com/widget",
             "zulu prompt"],
        )

    def test_multi_term_query_requires_every_term(self):
        entry_a, _ = self._contribute(
            self.alice, self.alice_personal, "https://example.com/deploy")
        Contribution.objects.filter(entry=entry_a, user=self.alice).update(
            data={"title": "django test suite guide"}
        )
        entry_b, _ = self._contribute(
            self.alice, self.alice_personal, "https://example.com/rest")
        Contribution.objects.filter(entry=entry_b, user=self.alice).update(
            data={"title": "django rest basics"}
        )
        entry_c, _ = self._contribute(
            self.alice, self.alice_personal, "https://example.com/fixtures")
        Contribution.objects.filter(entry=entry_c, user=self.alice).update(
            data={"title": "test fixtures guide"}
        )
        alice = self._login(self.alice)

        def ids(response):
            return {item["id"] for item in response.json()["entries"]}

        self.assertEqual(
            ids(alice.get("/api/entries", {"q": "django test"})), {str(entry_a.id)}
        )
        self.assertEqual(
            ids(alice.get("/api/entries", {"q": "django"})),
            {str(entry_a.id), str(entry_b.id)},
        )
        # matching stays case-insensitive across terms
        self.assertEqual(
            ids(alice.get("/api/entries", {"q": "Django Test"})), {str(entry_a.id)}
        )

    def test_snippet_names_the_field_and_windows_the_hit(self):
        deep, _ = self._contribute(
            self.alice, self.alice_personal, "https://example.com/deep-page")
        Contribution.objects.filter(entry=deep, user=self.alice).update(
            data={"title": "Django Testing", "text": "filler " * 300 + "needle at depth"}
        )
        titled, _ = self._contribute(
            self.alice, self.alice_personal, "https://example.com/titled-page")
        Contribution.objects.filter(entry=titled, user=self.alice).update(
            data={"title": "Django Testing"}
        )
        alice = self._login(self.alice)

        found = alice.get("/api/entries", {"q": "needle"}).json()["entries"][0]
        snippet = found["snippet"]
        self.assertEqual(snippet["field"], "text")
        self.assertIn("needle", snippet["text"])
        self.assertLessEqual(len(snippet["text"]), 240)
        # the window keeps leading context and never opens mid-word
        self.assertTrue(snippet["text"].startswith("filler "))
        # the window is bounded: it is not the whole 2100-char field
        self.assertNotEqual(snippet["text"], "filler " * 300 + "needle at depth")

        found = alice.get("/api/entries", {"q": "django testing"}).json()["entries"][0]
        # the snippet slices the original text, not the lowered copy
        self.assertEqual(found["snippet"]["text"], "Django Testing")

    def test_snippet_keeps_the_hit_across_long_urls_and_multibyte_text(self):
        long_url, _ = self._contribute(
            self.alice, self.alice_personal, "https://example.com/long-url")
        Contribution.objects.filter(entry=long_url, user=self.alice).update(
            data={"text": "see https://e.com/needle/" + "b" * 300}
        )
        turkish, _ = self._contribute(
            self.alice, self.alice_personal, "https://example.com/turkish-note")
        Contribution.objects.filter(entry=turkish, user=self.alice).update(
            data={"text": " ".join(f"İzlek{i}" for i in range(100)) + " needle son"}
        )
        japanese, _ = self._contribute(
            self.alice, self.alice_personal, "https://example.com/japanese-note")
        Contribution.objects.filter(entry=japanese, user=self.alice).update(
            data={"text": "段落です。" * 25 + "needle" + " が見つかりました 次の段落。"}
        )
        alice = self._login(self.alice)
        found = {
            item["id"]: item
            for item in alice.get("/api/entries", {"q": "needle"}).json()["entries"]
        }
        # q=needle matches all three entries; none may lose its snippet text
        self.assertEqual(
            set(found), {str(long_url.id), str(turkish.id), str(japanese.id)}
        )
        for entry in (long_url, turkish, japanese):
            snippet = found[str(entry.id)]["snippet"]
            self.assertIn("needle", snippet["text"].lower())
            self.assertLessEqual(len(snippet["text"]), 240)

    def test_snippet_ends_the_window_at_the_word_after_a_shrunk_match(self):
        # q=İ lowers to two chars but the match on the original text is one
        # char (U+0130); the end edge must search from the original match
        # end, so the window stops at the space after İ instead of cutting
        # the b-run at the 240-char cap
        entry, _ = self._contribute(
            self.alice, self.alice_personal, "https://example.com/turkish-span")
        Contribution.objects.filter(entry=entry, user=self.alice).update(
            data={"text": "see İ " + "b" * 300}
        )
        response = self._login(self.alice).get("/api/entries", {"q": "İ"})
        snippet = response.json()["entries"][0]["snippet"]
        self.assertEqual(snippet["field"], "text")
        self.assertEqual(snippet["text"], "see İ")

    def test_snippet_maps_a_match_inside_a_lowercase_expansion(self):
        # U+0307 matches inside the lowering of İ, so the hit must map onto
        # İ itself: the window opens 80 chars before İ and stops at the
        # space after it. The prefix is longer than the context budget, so a
        # wrong mapping shifts the visible window start and loses context.
        entry, _ = self._contribute(
            self.alice, self.alice_personal, "https://example.com/expansion-hit")
        Contribution.objects.filter(entry=entry, user=self.alice).update(
            data={"text": "y" * 100 + "İ" + " " + "b" * 300}
        )
        response = self._login(self.alice).get("/api/entries", {"q": "̇"})
        snippet = response.json()["entries"][0]["snippet"]
        self.assertEqual(snippet["field"], "text")
        self.assertEqual(snippet["text"], "y" * 80 + "İ")

    def test_snippet_scans_the_hit_once_on_a_long_expanded_text(self):
        # one expanding char plus a 241-char term: 31,760 overlapping
        # occurrences, none fitting. A per-occurrence rescan of the span
        # walks hundreds of millions of chars for one entry; the search
        # must stay one pass, and the earliest hit is cut at the cap.
        # The client is built before the timer, so the span covers the GET
        # alone; the bound is a regression guard, not a benchmark
        entry, _ = self._contribute(
            self.alice, self.alice_personal, "https://example.com/expanded-run")
        Contribution.objects.filter(entry=entry, user=self.alice).update(
            data={"text": "İ" + "a" * 32000}
        )
        client = self._login(self.alice)
        began = time.perf_counter()
        response = client.get("/api/entries", {"q": "a" * 241})
        took = time.perf_counter() - began
        snippet = response.json()["entries"][0]["snippet"]
        self.assertEqual(snippet["field"], "text")
        self.assertEqual(snippet["text"], "a" * 240)
        self.assertLess(took, 5.0)

    def test_snippet_cuts_an_unshowable_match_at_the_cap(self):
        # no occurrence of a 250-char term fits a 240-char window; the
        # snippet still names the field and shows the match head cut at the
        # cap instead of dropping the snippet
        query = "a" * 250
        entry, _ = self._contribute(
            self.alice, self.alice_personal, "https://example.com/oversize-term")
        Contribution.objects.filter(entry=entry, user=self.alice).update(
            data={"text": query + " " + query}
        )
        response = self._login(self.alice).get("/api/entries", {"q": query})
        snippet = response.json()["entries"][0]["snippet"]
        self.assertEqual(snippet["field"], "text")
        self.assertEqual(snippet["text"], "a" * 240)

    def test_snippet_keeps_the_last_matched_char_after_an_expansion(self):
        # the match ends on the first char of a lowered expansion (the i of
        # the final İ); the exclusive end must be one past the original
        # char that carries it, so the window keeps that İ like the base
        text = "İ" + "x" * 79 + "a" * 160 + "İ"
        entry, _ = self._contribute(
            self.alice, self.alice_personal, "https://example.com/edge-expansion")
        Contribution.objects.filter(entry=entry, user=self.alice).update(
            data={"text": text}
        )
        response = self._login(self.alice).get("/api/entries", {"q": "a" * 160 + "i"})
        snippet = response.json()["entries"][0]["snippet"]
        self.assertEqual(snippet["field"], "text")
        self.assertEqual(snippet["text"], "x" * 79 + "a" * 160 + "İ")

    def test_snippet_keeps_the_hit_end_when_the_cap_cuts_an_expanded_hit(self):
        # a 250-char hit whose last char lowers to two chars is cut at the
        # cap; the window must show the hit tail up to that char, so the
        # content tells whether the hit end survived the cut
        query = "b" + "a" * 247 + "ci"
        entry, _ = self._contribute(
            self.alice, self.alice_personal, "https://example.com/capped-expansion")
        Contribution.objects.filter(entry=entry, user=self.alice).update(
            data={"text": "b" + "a" * 247 + "c" + "İ"}
        )
        response = self._login(self.alice).get("/api/entries", {"q": query})
        snippet = response.json()["entries"][0]["snippet"]
        self.assertEqual(snippet["field"], "text")
        self.assertEqual(snippet["text"], "a" * 238 + "c" + "İ")

    def test_snippet_shows_the_whole_match_when_it_needs_the_window(self):
        # an 80-char context budget leaves only 160 chars of room for a
        # 200-char match; the window trades leading context for the whole
        # match instead of truncating it
        url = "https://e.com/" + "a" * 186
        self.assertEqual(len(url), 200)
        entry, _ = self._contribute(
            self.alice, self.alice_personal, "https://example.com/twin-links")
        Contribution.objects.filter(entry=entry, user=self.alice).update(
            data={"text": "x" * 100 + url + " " + url}
        )
        response = self._login(self.alice).get("/api/entries", {"q": url})
        snippet = response.json()["entries"][0]["snippet"]
        self.assertEqual(snippet["field"], "text")
        self.assertIn(url, snippet["text"])
        self.assertLessEqual(len(snippet["text"]), 240)

    def test_snippet_covers_url_only_match(self):
        entry, _ = self._contribute(
            self.alice, self.alice_personal, "https://example.com/postgres-handbook")
        Contribution.objects.filter(entry=entry, user=self.alice).update(
            data={"title": "Cooking notes"}
        )
        response = self._login(self.alice).get("/api/entries", {"q": "postgres"})
        found = response.json()["entries"][0]
        self.assertEqual(found["snippet"]["field"], "url")
        self.assertIn("postgres", found["snippet"]["text"])

    def test_snippet_uses_first_matched_field_across_terms(self):
        entry, _ = self._contribute(self.alice, self.alice_personal)
        Contribution.objects.filter(entry=entry, user=self.alice).update(
            data={"title": "Django guide", "desc": "test recipes"}
        )
        response = self._login(self.alice).get("/api/entries", {"q": "django test"})
        found = response.json()["entries"][0]
        self.assertEqual(found["id"], str(entry.id))
        self.assertEqual(found["snippet"]["field"], "title")
        self.assertIn("Django", found["snippet"]["text"])

    def test_empty_or_absent_query_yields_null_snippets(self):
        first, _ = self._contribute(
            self.alice, self.alice_personal, "https://example.com/first-note")
        Contribution.objects.filter(entry=first, user=self.alice).update(
            data={"title": "alpha note"}
        )
        second, _ = self._contribute(
            self.alice, self.alice_personal, "https://example.com/second-note")
        Contribution.objects.filter(entry=second, user=self.alice).update(
            data={"title": "beta note"}
        )
        alice = self._login(self.alice)
        for response in (
            alice.get("/api/entries"),
            alice.get("/api/entries", {"q": ""}),
            alice.get("/api/entries", {"q": "   "}),
        ):
            self.assertEqual(response.json()["count"], 2)
            self.assertEqual(
                [item["snippet"] for item in response.json()["entries"]], [None, None]
            )

    def test_snippet_oracle_holds_over_seeded_random_texts(self):
        # CLIP-408: the CLIP-392 acceptance oracle over arbitrary inputs, as
        # a seeded stdlib loop with no new dependency. The matched term must
        # reach the snippet whole and the window must stay within the
        # 240-char cap. The containment assertion folds sigma on both sides,
        # the same fold the matcher applies to hay and query; the fold is
        # required because str.lower() applies the conditional Final_Sigma
        # rule, so a term's lowering depends on its surrounding text, and
        # only the fold makes the comparison context-free. The HTTP loop
        # keeps spaces out of q, because the route splits q on whitespace
        # and a multi-term query only windows its earliest matched term;
        # the phrase loop at the end passes the whole term, spaces included,
        # to _match_snippet, which accepts a phrase as one term. The
        # evidence texts of CLIP-392 (commit 8a64a77d) run first as
        # explicit cases.
        alphabet = string.ascii_letters + string.digits + "İΣς"
        rng = random.Random(20261231)
        alice = self._login(self.alice)

        def fold(s):
            # one definition for the whole harness: the phrase preprocessing
            # and every containment assertion share it, so the oracle cannot
            # drift from the normalization it states
            return s.lower().replace("ς", "σ")

        # the harness fold must agree with the matcher's own hay fold; if
        # either normalization drifts, this fails before any case below
        # could assert the wrong relation (CLIP-408 send-back 2)
        self.assertIsNotNone(
            views._match_snippet({"text": "AςΣx"}, [fold("AςΣ")]))

        def one_case(label, text, term, expect=None):
            entry, _ = self._contribute(
                self.alice, self.alice_personal,
                f"https://example.com/property/{label}")
            Contribution.objects.filter(entry=entry, user=self.alice).update(
                data={"text": text}
            )
            response = alice.get("/api/entries", {"q": term})
            context = f"seed 20261231 case {label}: q={term!r} text={text!r}"
            self.assertEqual(response.status_code, 200, context)
            items = response.json()["entries"]
            self.assertTrue(items, f"no entries returned; {context}")
            # sort=new answers newest first, and this case's entry is newest
            self.assertEqual(items[0]["id"], str(entry.id), context)
            snippet = items[0]["snippet"]
            self.assertIsNotNone(snippet, f"no snippet; {context}")
            self.assertEqual(snippet["field"], "text", context)
            if expect is not None:
                self.assertEqual(snippet["text"], expect, context)
            self.assertLessEqual(len(snippet["text"]), 240, context)
            self.assertIn(
                fold(term),
                fold(snippet["text"]),
                context,
            )

        def seeded_text(rnd):
            parts = []
            for _ in range(rnd.randrange(1, 13)):
                if rnd.random() < 0.3:
                    # a run of one repeated character, spaces included
                    parts.append(rnd.choice(alphabet + " ") * rnd.randrange(1, 121))
                else:
                    parts.append("".join(
                        rnd.choice(alphabet) for _ in range(rnd.randrange(1, 41))))
                parts.append(" " if rnd.random() < 0.5 else "")
            return "".join(parts)

        one_case("probe-1", "see https://e.com/needle/" + "b" * 300, "needle")
        one_case("probe-2", " ".join(["w"] * 99 + ["İ"]) + " needle son", "needle")
        one_case("probe-3", "段落" * 60 + "needle" + "段落" * 60, "needle")
        # a cap-size term that lowers one char longer must still fit the
        # window whole; lowered window positions cut its head off instead
        # (the pre-CLIP-392 defect the sabotage check below reintroduces)
        one_case("probe-4", "x" * 10 + "İ" + "a" * 239 + "x" * 5, "İ" + "a" * 239)
        # sigma counterexamples for the folded assertion. str.lower() folds
        # a word-final Sigma to the final form, so q='AΣ'.lower() is 'aς',
        # while 'AΣB'.lower() is 'aσb': the literal lowercase check fails on
        # the correct snippet ('aς' is not in 'aσb'). The matcher folds
        # sigma on both sides, so the folded assertion passes; recorded in
        # both directions so the fold stays justified.
        one_case("sigma-verbatim", "AΣB", "AΣ", "AΣB")
        one_case("sigma-variant", "AςB", "AΣ", "AςB")

        random_cases = 0
        for case in range(75):
            text = seeded_text(rng)
            term = "".join(
                rng.choice(alphabet) for _ in range(rng.randrange(1, 241)))
            pos = rng.randrange(len(text) + 1)
            one_case(f"seeded-{case}", text[:pos] + term + text[pos:], term)
            random_cases += 1
        # The route splits q on whitespace, but _match_snippet accepts a
        # phrase as one term; the phrase contract runs against the function
        # directly with the same oracle and a space-carrying term alphabet.
        # The caller lowers and folds the terms before the call, as
        # _entry_filters does.
        def phrase_case(label, text, term):
            snippet = views._match_snippet({"text": text}, [fold(term)])
            context = f"seed 20261231 phrase case {label}: term={term!r} text={text!r}"
            self.assertIsNotNone(snippet, f"no snippet; {context}")
            self.assertEqual(snippet["field"], "text", context)
            self.assertLessEqual(len(snippet["text"]), 240, context)
            self.assertIn(
                fold(term),
                fold(snippet["text"]),
                context,
            )

        # phrase probe: a cap-size phrase holding İ and a space must reach
        # the window whole; lowered window positions cut its head off at
        # the cap, the same pre-CLIP-392 defect the sabotage check
        # reintroduces
        phrase_case("phrase-probe",
                    "x" * 10 + "İ" + "a" * 115 + " " + "b" * 123 + "x" * 5,
                    "İ" + "a" * 115 + " " + "b" * 123)

        for case in range(75):
            text = seeded_text(rng)
            term = "".join(
                rng.choice(alphabet + " ") for _ in range(rng.randrange(1, 241)))
            pos = rng.randrange(len(text) + 1)
            phrase_case(f"phrase-{case}", text[:pos] + term + text[pos:], term)
            random_cases += 1
        # the card budgets about 150 random cases for the whole property;
        # this fails if a loop grows the run past the budget (CLIP-408
        # send-back 2, case-budget)
        self.assertEqual(random_cases, 150)

    def test_interpretation_summary_describes_the_link(self):
        entry, job = self._contribute(self.alice, self.alice_personal)
        Contribution.objects.filter(entry=entry).update(data={"desc": "my uv cheatsheet #python"})
        alice = self._login(self.alice)

        def item(**params):
            response = alice.get("/api/entries", params)
            self.assertEqual(response.status_code, 200)
            return response.json()["entries"][0]

        services.store_findings(job, {"source": job.url, "summary": "A widget for X."})
        found = item()
        self.assertEqual(found["summary"], "A widget for X.")
        self.assertEqual(found["desc"], "my uv cheatsheet #python")
        # words that exist only in the original description stay searchable
        self.assertEqual(item(q="cheatsheet")["id"], str(entry.id))
        self.assertEqual(item(q="widget")["id"], str(entry.id))
        # malformed legacy findings fall back to no summary, never a 500
        Contribution.objects.filter(entry=entry, origin="capture").update(
            data={"findings": ["junk"]})
        found = item()
        self.assertEqual(found["summary"], "")
        self.assertEqual(found["desc"], "my uv cheatsheet #python")

    def test_shared_member_cannot_retry_another_users_entry_job(self):
        shared = Collection.objects.create(
            name="Shared", kind="shared", owner=self.alice
        )
        Membership.objects.create(collection=shared, user=self.bob)
        entry, _ = self._contribute(self.alice, shared)
        path = f"/api/entries/{entry.id}"
        owner_job = self._login(self.alice).get(path).json()["jobs"][0]
        member_job = self._login(self.bob).get(path).json()["jobs"][0]
        self.assertTrue(owner_job["can_retry"])
        self.assertFalse(member_job["can_retry"])

    def test_interpretation_status_tracks_retained_results(self):
        shared = Collection.objects.create(name="Shared", kind="shared", owner=self.alice)
        Membership.objects.create(collection=shared, user=self.bob)
        entry, _ = self._contribute(self.alice, shared, asset_ct=None)
        _, job = self._contribute(self.bob, shared, asset_ct=None)
        alice, bob = self._login(self.alice), self._login(self.bob)

        def statuses():
            response = alice.get("/api/entries", {"collection_id": str(shared.id)})
            self.assertEqual(response.status_code, 200)
            entries = response.json()["entries"]
            for item in entries:
                detail = alice.get(f"/api/entries/{item['id']}")
                self.assertEqual(detail.status_code, 200)
                self.assertIs(detail.json()["entry"]["interpreted"], item["interpreted"])
            return {item["kind"]: item["interpreted"] for item in entries}

        # Acquisition/job completion alone does not mean findings were published.
        self.assertEqual(statuses(), {"link": False})
        services.store_findings(job, {"source": job.url, "prompts": ["Use native interfaces."]})
        self.assertEqual(statuses(), {"link": True, "prompt": True})

        # A failed reprocess retains the last successful interpretation.
        job.state, job.interpretation = "blocked", "error"
        job.save(update_fields=["state", "interpretation"])
        self.assertEqual(statuses(), {"link": True, "prompt": True})

        # Bob's job still exists, but his removed result no longer describes this link.
        self.assertEqual(bob.delete(f"/api/entries/{entry.id}").status_code, 200)
        self.assertEqual(statuses(), {"link": False, "prompt": True})


class ImportTests(ApiTestCase):
    def setUp(self):
        super().setUp()
        # The import budget counts in the process-local cache, whose fixed
        # location persists across tests in one process.
        cache.clear()

    def _assert_fresh_id_refused(self, user, content, rows):
        """Debit probe behind every budgeted admission: with the budget
        spent, a fresh id over the known digest is refused and writes no
        row. A gate that checks the budget without spending fails here."""
        probe = self._post_import(
            self._login(user), content, crid=str(uuid.uuid4()))
        self.assertEqual(probe.status_code, 429)
        self.assertEqual(
            probe.json()["detail"], "too many imports; try again soon")
        self.assertEqual(
            ImportRequest.objects.filter(user=user).count(), rows)

    def test_import_idempotency_and_conflict(self):
        alice = self._login(self.alice)
        r1 = str(uuid.uuid4())
        content = json.dumps([{"id": "1", "desc": "clip one", "url": "https://example.com/clip-one"}]).encode()
        first = self._post_import(alice, content, crid=r1)
        self.assertEqual(first.status_code, 201)
        record_id = first.json()["import"]["id"]
        staged = list(
            os.listdir(os.path.join(os.path.realpath(self._data_dir()), "staging"))
        )
        self.assertEqual(len(staged), 1)
        # Same bytes + same request id: idempotent.
        again = self._post_import(alice, content, crid=r1)
        self.assertEqual(again.status_code, 200)
        self.assertEqual(again.json()["import"]["id"], record_id)
        # A second request id on the same bytes replays the original record.
        r2 = str(uuid.uuid4())
        replay = self._post_import(alice, content, crid=r2)
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(replay.json()["import"]["id"], record_id)
        # Same request id reused with a different payload: conflict.
        replay_conflict = self._post_import(
            alice,
            json.dumps([{"id": "2", "desc": "clip two",
                         "url": "https://example.com/clip-two"}]).encode(),
            crid=r2,
        )
        self.assertEqual(replay_conflict.status_code, 409)
        self.assertEqual(
            replay_conflict.json(),
            {"detail": "request id reused with a different payload"},
        )
        # Same request id + different bytes (original user): conflict.
        self.assertEqual(
            self._post_import(alice, content + b" ", crid=r1).status_code, 409
        )
        repeat = self._post_import(alice, content, crid=str(uuid.uuid4()))
        self.assertEqual(repeat.status_code, 200)
        self.assertEqual(repeat.json()["import"]["id"], record_id)
        # Conflicts and replays leave no staged file behind.
        self.assertEqual(
            os.listdir(os.path.join(os.path.realpath(self._data_dir()), "staging")),
            staged,
        )

    def test_import_errored_upload_requeues(self):
        alice = self._login(self.alice)
        content = json.dumps([{"id": "1", "desc": "clip one", "url": "https://example.com/clip-one"}]).encode()
        self.assertEqual(self._post_import(alice, content).status_code, 201)
        record = ImportRecord.objects.get()
        staging = os.path.join(os.path.realpath(self._data_dir()), "staging")
        old_staging = record.manifest["staging"]
        # The shape the worker stores when run_staged_import raises.
        record.manifest["status"] = "error"
        record.manifest["error"] = "x" * 400
        record.manifest["attempts"] = 3
        record.save(update_fields=["manifest"])
        # The same bytes no longer replay the stored error: they re-queue
        # the record onto the fresh spool.
        retry = self._post_import(alice, content)
        self.assertEqual(retry.status_code, 201)
        payload = retry.json()["import"]
        self.assertEqual(payload["id"], str(record.id))
        self.assertEqual(payload["status"], "pending")
        record.refresh_from_db()
        self.assertEqual(record.manifest["status"], "pending")
        self.assertIsNone(record.manifest["error"])
        self.assertIsNone(record.manifest["completed_at"])
        self.assertEqual(record.manifest["attempts"], 0)
        # The record owns the new spool; the replaced one is unlinked (the
        # sweep only reaches files a record names).
        staged = os.listdir(staging)
        self.assertEqual(len(staged), 1)
        self.assertEqual(record.manifest["staging"], f"staging/{staged[0]}")
        self.assertNotEqual(record.manifest["staging"], old_staging)
        # The re-queue keeps the admitted destination: another collection
        # still conflicts, replay or not.
        other = Collection.objects.create(name="Other", kind="shared", owner=self.alice)
        conflict = self._post_import(alice, content, collection=other)
        self.assertEqual(conflict.status_code, 409)

    def test_reuploaded_capped_crash_import_replays_stored_error(self):
        # A record the worker crash cap ended must not buy one more crash
        # per re-upload: every further crash stops capture processing for
        # all users. Re-uploading the same bytes replays the stored error
        # and leaves the record errored.
        alice = self._login(self.alice)
        content = json.dumps([{"id": "1", "desc": "clip one", "url": "https://example.com/clip-one"}]).encode()
        self.assertEqual(self._post_import(alice, content).status_code, 201)
        record = ImportRecord.objects.get()
        old_staging = record.manifest["staging"]
        staging = os.path.join(os.path.realpath(self._data_dir()), "staging")
        # The real post-requeue crash shape: a below-cap requeue reset
        # attempts to 0 and kept the crash history in crash_attempts, and
        # the run that reached the cap is the one recovery ended. attempts
        # below the cap keeps this test on the crash_attempts operand
        # alone — dropping that operand from the cap check must fail here,
        # not be rescued by attempts.
        record.manifest["status"] = "error"
        record.manifest["error"] = "worker stopped while processing"
        record.manifest["attempts"] = Job.MAX_ATTEMPTS - 3
        record.manifest["crash_attempts"] = Job.MAX_ATTEMPTS
        record.save(update_fields=["manifest"])
        retry = self._post_import(alice, content)
        self.assertEqual(retry.status_code, 200)
        payload = retry.json()["import"]
        self.assertEqual(payload["id"], str(record.id))
        self.assertEqual(payload["status"], "error")
        self.assertEqual(payload["error"], "worker stopped while processing")
        record.refresh_from_db()
        # The record stayed errored: no requeue, no fresh crash budget.
        self.assertEqual(record.manifest["status"], "error")
        self.assertEqual(record.manifest["error"], "worker stopped while processing")
        self.assertEqual(record.manifest["attempts"], Job.MAX_ATTEMPTS - 3)
        self.assertEqual(record.manifest["crash_attempts"], Job.MAX_ATTEMPTS)
        self.assertEqual(record.manifest["staging"], old_staging)
        # The re-spooled copy was discarded; the record still owns its spool.
        self.assertEqual(os.listdir(staging), [os.path.basename(old_staging)])

    def test_reuploaded_legacy_capped_crash_import_replays_stored_error(self):
        # The pre-crash_attempts worker wrote only attempts. The exact
        # record the crash-cap acceptance names — error "worker stopped
        # while processing" at the cap, no crash_attempts key — must not
        # buy one more crash per re-upload either: its attempts value is
        # its crash history, so the re-upload replays the stored error.
        alice = self._login(self.alice)
        content = json.dumps([{"id": "1", "desc": "clip one", "url": "https://example.com/clip-one"}]).encode()
        self.assertEqual(self._post_import(alice, content).status_code, 201)
        record = ImportRecord.objects.get()
        record.manifest["status"] = "error"
        record.manifest["error"] = "worker stopped while processing"
        record.manifest["attempts"] = Job.MAX_ATTEMPTS
        record.save(update_fields=["manifest"])
        self.assertNotIn("crash_attempts", record.manifest)
        retry = self._post_import(alice, content)
        self.assertEqual(retry.status_code, 200)
        payload = retry.json()["import"]
        self.assertEqual(payload["status"], "error")
        self.assertEqual(payload["error"], "worker stopped while processing")
        record.refresh_from_db()
        # The refusal ran before the lift: the record keeps its legacy
        # shape and its stored error, and no crash budget was minted.
        self.assertEqual(record.manifest["status"], "error")
        self.assertEqual(record.manifest["error"], "worker stopped while processing")
        self.assertEqual(record.manifest["attempts"], Job.MAX_ATTEMPTS)
        self.assertNotIn("crash_attempts", record.manifest)

    def test_reuploaded_below_cap_legacy_import_carries_crash_count(self):
        # Below the cap the requeue still works, and the lift carries the
        # legacy abandoned-run history into crash_attempts: this record
        # errored normally after 3 abandoned runs, so only 2 more crashes
        # may end it, not a fresh 5.
        alice = self._login(self.alice)
        content = json.dumps([{"id": "1", "desc": "clip one", "url": "https://example.com/clip-one"}]).encode()
        self.assertEqual(self._post_import(alice, content).status_code, 201)
        record = ImportRecord.objects.get()
        record.manifest["status"] = "error"
        record.manifest["error"] = "old failure"
        record.manifest["attempts"] = 3
        record.save(update_fields=["manifest"])
        self.assertEqual(self._post_import(alice, content).status_code, 201)
        record.refresh_from_db()
        self.assertEqual(record.manifest["status"], "pending")
        self.assertIsNone(record.manifest["error"])
        self.assertEqual(record.manifest["attempts"], 0)
        # The lift carried the legacy crash history below the cap.
        self.assertEqual(record.manifest["crash_attempts"], 3)

    def test_reuploaded_import_keeps_crash_count_above_reset_attempts(self):
        # A re-upload resets attempts to 0, so a carried crash counter can
        # be larger than the fresh attempts value. The max() lift in
        # requeue_errored_import must keep the counter: reading the wrong
        # manifest key or dropping the carried value would hand the payload
        # a fresh crash budget on every re-upload.
        alice = self._login(self.alice)
        content = json.dumps([{"id": "1", "desc": "clip one", "url": "https://example.com/clip-one"}]).encode()
        self.assertEqual(self._post_import(alice, content).status_code, 201)
        record = ImportRecord.objects.get()
        record.manifest["status"] = "error"
        record.manifest["error"] = "worker stopped while processing"
        record.manifest["attempts"] = 0
        record.manifest["crash_attempts"] = 3
        record.save(update_fields=["manifest"])
        self.assertEqual(self._post_import(alice, content).status_code, 201)
        record.refresh_from_db()
        self.assertEqual(record.manifest["status"], "pending")
        self.assertEqual(record.manifest["attempts"], 0)
        # The carried counter survives the attempts reset.
        self.assertEqual(record.manifest["crash_attempts"], 3)

    def test_reuploaded_errored_import_without_counters_starts_at_zero(self):
        # An errored record that no worker run ever touched — neither
        # attempts nor crash_attempts in the manifest, the case for a
        # record that failed validation before any run — must re-queue
        # with a crash counter of 0, not 1: a phantom first crash would
        # spend one crash of the budget before the payload runs.
        alice = self._login(self.alice)
        content = json.dumps([{"id": "1", "desc": "clip one", "url": "https://example.com/clip-one"}]).encode()
        self.assertEqual(self._post_import(alice, content).status_code, 201)
        record = ImportRecord.objects.get()
        self.assertNotIn("attempts", record.manifest)
        self.assertNotIn("crash_attempts", record.manifest)
        record.manifest["status"] = "error"
        record.manifest["error"] = "rejected before the first run"
        record.save(update_fields=["manifest"])
        self.assertEqual(self._post_import(alice, content).status_code, 201)
        record.refresh_from_db()
        self.assertEqual(record.manifest["status"], "pending")
        self.assertEqual(record.manifest["attempts"], 0)
        self.assertEqual(record.manifest["crash_attempts"], 0)

    def test_reuploaded_below_cap_crash_history_survives_requeue(self):
        # The lift's crash_attempts operand: a record below the cap whose
        # crash history exceeds its run counter — crash_attempts=2, no
        # attempts key, the shape after a requeue followed by recovery —
        # keeps that history through a re-upload. Dropping the crash
        # operand from the lift would hand back a fresh crash budget per
        # re-upload, the exact bound this refusal closes.
        alice = self._login(self.alice)
        content = json.dumps([{"id": "1", "desc": "clip one", "url": "https://example.com/clip-one"}]).encode()
        self.assertEqual(self._post_import(alice, content).status_code, 201)
        record = ImportRecord.objects.get()
        record.manifest["status"] = "error"
        record.manifest["error"] = "old failure"
        record.manifest["crash_attempts"] = 2
        record.save(update_fields=["manifest"])
        self.assertNotIn("attempts", record.manifest)
        self.assertEqual(self._post_import(alice, content).status_code, 201)
        record.refresh_from_db()
        self.assertEqual(record.manifest["status"], "pending")
        self.assertIsNone(record.manifest["error"])
        self.assertEqual(record.manifest["attempts"], 0)
        # The lift carried the crash history below the cap.
        self.assertEqual(record.manifest["crash_attempts"], 2)

    def test_import_concurrent_retry_reports_live_state(self):
        # Two retries of the same errored upload race: the winner re-queues
        # the record under the lock, the loser then sees it no longer
        # errored — and must replay the live state, not its stale snapshot,
        # which still carries the old error for a record that is queued.
        alice = self._login(self.alice)
        content = json.dumps([{"id": "1", "desc": "clip one", "url": "https://example.com/clip-one"}]).encode()
        self.assertEqual(self._post_import(alice, content).status_code, 201)
        record = ImportRecord.objects.get()
        record.manifest["status"] = "error"
        record.manifest["error"] = "old failure"
        record.save(update_fields=["manifest"])

        real_requeue = services.requeue_errored_import

        def winner_requeues_first(rec, staging_rel):
            # The concurrent winner's re-queue lands before this request's
            # own call looks at the status under the lock.
            real_requeue(rec, "staging/import-winner.json")
            return None

        with mock.patch.object(services, "requeue_errored_import",
                               side_effect=winner_requeues_first):
            loser = self._post_import(alice, content)
        self.assertEqual(loser.status_code, 200)
        payload = loser.json()["import"]
        self.assertEqual(payload["id"], str(record.id))
        self.assertEqual(payload["status"], "pending")
        self.assertNotIn("error", payload)
        # The winner's re-queue stands: pending on its own fresh spool.
        record.refresh_from_db()
        self.assertEqual(record.manifest["status"], "pending")
        self.assertEqual(record.manifest["staging"], "staging/import-winner.json")
        self.assertIsNone(record.manifest["error"])

    def test_import_errored_upload_reruns_and_commits(self):
        alice = self._login(self.alice)
        content = json.dumps([{"id": "1", "desc": "clip one", "url": "https://example.com/clip-one"}]).encode()
        self.assertEqual(self._post_import(alice, content).status_code, 201)
        record = ImportRecord.objects.get()
        record.manifest["status"] = "error"
        record.manifest["error"] = "transient staging failure"
        record.save(update_fields=["manifest"])
        self.assertEqual(self._post_import(alice, content).status_code, 201)
        # The re-queued import runs like a fresh one: claim, commit, done.
        def fake_acquire(url, directory, budget=None):
            with open(os.path.join(directory, "page.html"), "w", encoding="utf-8") as fh:
                fh.write(f"<html>{url}</html>")
            return {"url": url, "original_url": url, "title": "t", "desc": "d",
                    "text": "x", "status": "complete"}
        with mock.patch.object(
                acquisition, "import_export",
                side_effect=lambda batch, directory, budget=None:
                    [fake_acquire(item["url"], directory) for item in batch]):
            claimed = worker._claim_imports(1)
            self.assertEqual(len(claimed), 1)
            worker._run_import(claimed[0])
        record.refresh_from_db()
        self.assertEqual(record.manifest["status"], "done")
        self.assertIsNone(record.manifest["error"])
        self.assertEqual(record.manifest["result"]["counts"]["entries"], 1)
        self.assertEqual(Entry.objects.count(), 1)

    def test_import_removed_history_before_links_keeps_links_removed(self):
        alice = self._login(self.alice)
        collection = self.alice_personal
        removed = "https://example.com/removed"
        control = "https://example.com/control"
        history = {"links": {}, "removed": {
            removed: "2024-01-01",
            "https://github.com/foo/bar/blob/main/readme.md": "2024-01-01",
        }}
        links = {"links": {
            removed: {},
            "https://github.com/foo/bar/blob/Main/ReadMe.md": {},
            control: {},
        }}

        for payload in (history, links):
            upload = self._post_import(
                alice, json.dumps(payload).encode(), collection=collection)
            self.assertEqual(upload.status_code, 201)
            claimed = worker._claim_imports(1)
            self.assertEqual(len(claimed), 1)
            record = claimed[0]
            self.assertEqual(str(record.id), upload.json()["import"]["id"])
            worker._run_import(record)
            record.refresh_from_db()
            self.assertEqual(record.manifest["status"], "done",
                             record.manifest.get("error"))

        response = alice.get("/api/entries", {"collection_id": str(collection.id)})
        self.assertEqual(response.status_code, 200)
        self.assertEqual([entry["url"] for entry in response.json()["entries"]],
                         [control])

    def test_requeue_only_moves_errored_records(self):
        record = ImportRecord.objects.create(
            user=self.alice,
            input_digest="d" * 64,
            manifest={"status": "pending", "staging": "staging/keep.json",
                      "collection_id": str(self.alice_personal.id),
                      "format": "tiktok"},
        )
        # A record the worker already claimed stays untouched: replay instead.
        self.assertIsNone(
            services.requeue_errored_import(record, "staging/new.json"))
        record.refresh_from_db()
        self.assertEqual(record.manifest["status"], "pending")
        self.assertEqual(record.manifest["staging"], "staging/keep.json")
        record.manifest["status"] = "error"
        record.manifest["error"] = "boom"
        record.save(update_fields=["manifest"])
        old = services.requeue_errored_import(record, "staging/new.json")
        self.assertEqual(old, "staging/keep.json")
        record.refresh_from_db()
        self.assertEqual(record.manifest["status"], "pending")
        self.assertEqual(record.manifest["staging"], "staging/new.json")
        self.assertIsNone(record.manifest["error"])
        self.assertEqual(record.manifest["attempts"], 0)
        self.assertEqual(record.manifest["collection_id"],
                         str(self.alice_personal.id))

    def test_import_replay_reports_fresh_errors_bounded(self):
        # The re-queue removed the permanent replay, but a record that errors
        # while an upload is in flight still replays its failure, bounded.
        record = ImportRecord.objects.create(
            user=self.alice, input_digest="e" * 64,
            manifest={"status": "error", "error": "x" * 400})
        spooled = os.path.join(
            os.path.realpath(self._data_dir()), "staging", "pin.json")
        os.makedirs(os.path.dirname(spooled), exist_ok=True)
        with open(spooled, "wb") as fh:
            fh.write(b"{}")
        response = views._import_replay(record, spooled)
        self.assertEqual(response.status_code, 200)
        payload = json.loads(response.content)["import"]
        self.assertEqual(payload["id"], str(record.id))
        self.assertEqual(payload["status"], "error")
        self.assertEqual(payload["error"], "x" * 300)
        self.assertFalse(os.path.exists(spooled))

    def test_same_import_cannot_target_a_different_collection(self):
        alice = self._login(self.alice)
        other = Collection.objects.create(
            name="Other", kind="shared", owner=self.alice
        )
        content = json.dumps([{"id": "1", "desc": "clip one", "url": "https://example.com/clip-one"}]).encode()
        first = self._post_import(alice, content, collection=self.alice_personal)
        self.assertEqual(first.status_code, 201)
        staging = os.path.join(os.path.realpath(self._data_dir()), "staging")
        staged = os.listdir(staging)
        response = self._post_import(alice, content, collection=other)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(
            response.json()["detail"],
            "file was already imported to a different collection",
        )
        self.assertEqual(ImportRecord.objects.filter(user=self.alice).count(), 1)
        self.assertEqual(os.listdir(staging), staged)

    def test_import_rejects_over_cap_payload_at_admission(self):
        # The WhatsApp exporter stops at services.MAX_IMPORT_ITEMS link
        # entries; admission keeps an over-cap upload from ever creating a
        # record the worker would only fail afterwards.
        alice = self._login(self.alice)
        over = json.dumps(
            [{"id": str(i), "url": f"https://e.example/{i}"} for i in range(5001)]
        ).encode()
        response = self._post_import(alice, over)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["detail"], "too many items (5001 > 5000)")
        self.assertFalse(ImportRecord.objects.filter(user=self.alice).exists())
        self.assertEqual(
            os.listdir(os.path.join(os.path.realpath(self._data_dir()), "staging")),
            [],
        )
        # Exactly at the cap: admitted as pending.
        at_cap = json.dumps(
            [{"id": str(i), "url": f"https://e.example/{i}"} for i in range(5000)]
        ).encode()
        ok = self._post_import(alice, at_cap)
        self.assertEqual(ok.status_code, 201)
        self.assertEqual(ok.json()["import"]["status"], "pending")
        record_id = ok.json()["import"]["id"]
        # The legacy shape counts its links object the same way.
        legacy = json.dumps(
            {"links": {f"https://e.example/{i}": {} for i in range(5001)}}
        ).encode()
        self.assertEqual(self._post_import(alice, legacy).status_code, 400)
        # Prompts count toward the cap too: 0 links + 5001 prompts is over.
        prompts = json.dumps(
            {"links": {}, "prompts": {f"m{i}": {"text": "hi"} for i in range(5001)}}
        ).encode()
        over_prompts = self._post_import(alice, prompts)
        self.assertEqual(over_prompts.status_code, 400)
        self.assertEqual(
            over_prompts.json()["detail"], "too many items (5001 > 5000)"
        )
        self.assertEqual(
            ImportRecord.objects.filter(user=self.alice).count(), 1
        )
        self.assertEqual(
            ImportRecord.objects.get(id=record_id).manifest.get("status"),
            "pending",
        )

    def test_import_rejects_over_cap_history_at_admission(self):
        # Legacy seen and removed URLs write up to three History rows each
        # in the import's one write transaction: 125000 URLs held the SQLite
        # write lock past the 30s busy_timeout and failed other users'
        # writes (scripts/bench_import_history.py). Both maps count.
        alice = self._login(self.alice)
        split = (". Split the export into files below the limits. "
                 "Import all removed history first. "
                 "Wait for each history import to succeed before you import any links.")

        def legacy(seen, removed):
            return json.dumps({
                "links": {},
                "seen": {f"https://s.example/{i}": "d" for i in range(seen)},
                "removed": {f"https://r.example/{i}": "d" for i in range(removed)},
            }).encode()

        over = self._post_import(alice, legacy(6000, 4001))
        self.assertEqual(over.status_code, 400)
        self.assertEqual(
            over.json()["detail"],
            f"too many seen and removed URLs (10001 > 10000){split}")
        self.assertFalse(ImportRecord.objects.filter(user=self.alice).exists())
        self.assertEqual(
            os.listdir(os.path.join(os.path.realpath(self._data_dir()), "staging")),
            [],
        )
        # A file past the cap must tell the user how to continue: a legacy
        # payload with 10001 seen URLs alone carries the same instruction.
        over_seen = self._post_import(alice, legacy(10001, 0))
        self.assertEqual(over_seen.status_code, 400)
        self.assertEqual(
            over_seen.json()["detail"],
            f"too many seen and removed URLs (10001 > 10000){split}")
        self.assertFalse(ImportRecord.objects.filter(user=self.alice).exists())
        at_cap = self._post_import(alice, legacy(6000, 4000))
        self.assertEqual(at_cap.status_code, 201)
        self.assertEqual(at_cap.json()["import"]["status"], "pending")

    def test_import_rejects_over_cap_media_at_admission(self):
        # Each item with media writes its Job, source and Asset rows in the
        # import's one write transaction: 5000 items x 1 image held the
        # SQLite write lock 34.9 s and failed a concurrent capture
        # (scripts/bench_import_assets.py). Link-only items do not count; an
        # interpreted legacy item does, because the import fetches its page.
        alice = self._login(self.alice)
        cap = services.MAX_IMPORT_MEDIA_ITEMS
        split = ". Split the export into files below the limits."
        legacy_split = (f"{split} Import all removed history first. "
                        "Wait for each history import to succeed before you import any links.")
        media_count = cap // 2
        images_per_item = 33
        file_limit_error = (f"too many media files ({media_count * images_per_item} > "
                            f"{services.MAX_IMPORT_MEDIA_FILES})")

        def tiktok(media, images=1, links=0):
            return json.dumps(
                [{"url": f"https://m.example/{i}",
                  "images": [{"url": f"https://cdn.example/{i}/{k}"}
                             for k in range(images)]} for i in range(media)]
                + [{"url": f"https://l.example/{i}"} for i in range(links)]
            ).encode()

        staging = os.path.join(os.path.realpath(self._data_dir()), "staging")
        cases = [
            (tiktok(cap + 1),
             f"too many items with media ({cap + 1} > {cap}){split}"),
            (tiktok(media_count, images=images_per_item),
             f"{file_limit_error}{split}"),
            (json.dumps({"links": {
                f"https://i.example/{i}": {"interpreted": "2024-01-01"}
                for i in range(cap + 1)}}).encode(),
             f"too many items with media ({cap + 1} > {cap}){legacy_split}"),
            (json.dumps({"links": {
                f"https://m.example/{i}": {
                    "images": [f"cache/{i}-{k}.jpg" for k in range(images_per_item)],
                }
                for i in range(media_count)}}).encode(),
             f"{file_limit_error}{legacy_split}"),
        ]
        for content, detail in cases:
            with self.subTest(detail=detail):
                over = self._post_import(alice, content)
                self.assertEqual(over.status_code, 400)
                self.assertEqual(over.json()["detail"], detail)
                self.assertFalse(ImportRecord.objects.filter(user=self.alice).exists())
                self.assertEqual(os.listdir(staging), [])
        at_cap = self._post_import(
            alice, tiktok(cap, images=16,
                          links=services.MAX_IMPORT_ITEMS - cap))
        self.assertEqual(at_cap.status_code, 201)
        self.assertEqual(at_cap.json()["import"]["status"], "pending")

    def test_import_rejects_element_flood_before_parsing(self):
        # json.load builds ~64 bytes of objects per element, a measured ~26
        # MiB of RSS per MiB of body (scripts/bench_import_parse.py): a 32
        # MiB body of empty arrays used to build ~11 million lists before
        # any shape check. The element budget refuses the flood first.
        alice = self._login(self.alice)
        flood = b"[" + b"[]," * 125_001 + b"[]]"  # 250,002 structural bytes
        response = self._post_import(alice, flood)
        self.assertEqual(response.status_code, 400)
        self.assertIn("too many elements", response.json()["detail"])
        self.assertFalse(ImportRecord.objects.filter(user=self.alice).exists())
        self.assertEqual(
            os.listdir(os.path.join(os.path.realpath(self._data_dir()), "staging")),
            [],
        )
        # Exactly at the cap the budget passes: the body parses and fails
        # later on shape, not on the budget.
        at_cap = b"[" + b"[]," * 124_999 + b"[]]"  # 250,000 structural bytes
        response = self._post_import(alice, at_cap)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json()["detail"],
            "every import item needs a dict with a url",
        )
        self.assertFalse(ImportRecord.objects.filter(user=self.alice).exists())

    def test_staged_import_refuses_element_flood(self):
        # The worker re-parses the staged file under the same budget, so no
        # path builds an unbudgeted payload, whatever wrote the staging file.
        staging = os.path.join(os.path.realpath(self._data_dir()), "staging")
        os.makedirs(staging, exist_ok=True)
        name = "flood-element-budget.json"
        with open(os.path.join(staging, name), "wb") as out:
            out.write(b"[" + b"[]," * 125_001 + b"[]]")
        self.addCleanup(os.remove, os.path.join(staging, name))
        record = ImportRecord(manifest={"staging": f"staging/{name}"})
        record.user = self.alice  # never read: the budget refuses first
        with self.assertRaises(services.ValidationError) as raised:
            imports.run_staged_import(record)
        self.assertIn("too many elements", str(raised.exception))

    def test_import_element_budget_counts_wide_encodings(self):
        # The scan decodes like json.load: a UTF-16 or UTF-32 body must
        # count the characters the parser builds, not the raw bytes.
        # Before the char-level scan, a body whose first item is a quote
        # character hid every later array from the counter (count 1) and
        # reached the parser whole.
        alice = self._login(self.alice)
        doc = [chr(34)] + [[]] * 125_001
        for encoding in ("utf-16-le", "utf-32-le"):
            with self.subTest(encoding=encoding):
                response = self._post_import(
                    alice, json.dumps(doc).encode(encoding))
                self.assertEqual(response.status_code, 400)
                self.assertIn("too many elements", response.json()["detail"])
                self.assertFalse(
                    ImportRecord.objects.filter(user=self.alice).exists())

    def test_import_element_budget_survives_backslash_run_boundary(self):
        # The body carries a 65537-backslash run that straddles the 64 KiB
        # chunk seam right after a carried escape byte; the parity of the
        # run after that byte decides where the string ends. Before the
        # fix the run was recounted including the skipped byte (even), the
        # string never closed, and the counter hid all 125001 arrays.
        alice = self._login(self.alice)
        body = (b'["' + b"x" * 65533 + b"\\" * 65537 + b'""'
                + b",[]" * 125_001 + b"]")
        json.loads(body)  # the boundary body itself must stay valid JSON
        response = self._post_import(alice, body)
        self.assertEqual(response.status_code, 400)
        self.assertIn("too many elements", response.json()["detail"])
        self.assertFalse(
            ImportRecord.objects.filter(user=self.alice).exists())

    def test_import_rejects_malformed_shapes_at_admission(self):
        # The engine's parser runs at admission: shapes the worker used to
        # reject after a 201 now fail with a 400 and leave nothing behind.
        cases = [
            ([{"id": "1", "desc": "clip one"}],
             "every import item needs a dict with a url"),
            ({"links": {"https://x.example/a": "not an object"}},
             "legacy link entries must be JSON objects"),
            ({"links": {}, "prompts": []},
             "library.json prompts must be a JSON object"),
            ({"links": {}, "seen": [], "removed": {}},
             "legacy seen and removed must be JSON objects"),
            ({"seen": {}},
             "file must be a tiktok.json list of objects or a legacy "
             "library.json object with a 'links' object"),
        ]
        alice = self._login(self.alice)
        staging = os.path.join(os.path.realpath(self._data_dir()), "staging")
        for payload, detail in cases:
            with self.subTest(detail=detail):
                response = self._post_import(alice, json.dumps(payload).encode())
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json()["detail"], detail)
                self.assertFalse(ImportRecord.objects.exists())
                self.assertEqual(os.listdir(staging), [])
    def _shared_with_member(self):
        shared = Collection.objects.create(
            name="Team finds", kind="shared", owner=self.alice
        )
        Membership.objects.create(collection=shared, user=self.bob)
        return shared

    @staticmethod
    def _fake_import_export(batch, directory, budget=None):
        """Offline stand-in for acquisition.import_export: complete acquisition."""
        return [{"url": item["url"], "original_url": item["url"], "title": "",
                 "desc": "", "text": "", "links": [], "assets": [],
                 "acquisition": "complete", "warnings": [], "metadata": {}}
                for item in batch]

    def test_member_malformed_import_cannot_break_entry_reads(self):
        # A member's malformed import (tags: 5) used to store the raw value
        # and then 500 GET /api/entries for every member of the shared
        # collection, with no way to find the offending entry. Imports now
        # coerce malformed shared fields to empty like the capture path, and
        # entry reads skip non-list stored values (older versions stored
        # them verbatim).
        shared = self._shared_with_member()
        bad_items = [
            {"url": "https://example.invalid/a", "tags": 5},
            {"url": "https://example.invalid/b", "sources": 1},
            {"url": "https://example.invalid/c", "categories": True},
        ]
        with mock.patch("clipshelf.acquisition.import_export",
                        side_effect=self._fake_import_export):
            for item in bad_items:
                imports.import_items(
                    user=self.bob, collection_id=shared.id, items=[item])
        alice = self._login(self.alice)
        response = alice.get("/api/entries")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            sorted(e["url"] for e in response.json()["entries"]),
            sorted(f"https://example.invalid/{c}" for c in "abc"),
        )
        for listed in response.json()["entries"]:
            self.assertEqual(listed["tags"], [])
            self.assertEqual(listed["sources"], [])
            self.assertEqual(listed["cat"], [])
        for entry in Entry.objects.filter(collection=shared):
            self.assertEqual(
                alice.get(f"/api/entries/{entry.id}").status_code, 200)

    def test_poisoned_stored_data_cannot_break_entry_reads(self):
        # Data an older version stored verbatim must never 500 a read:
        # serialize_entry treats non-list tags/categories/sources as empty.
        shared = self._shared_with_member()
        entry, _ = Entry.objects.get_or_create(
            collection=shared, kind="link", key="https://example.invalid/poison")
        Contribution.objects.create(
            entry=entry, user=self.bob, origin="legacy-import",
            data={"title": "", "desc": "", "tags": 5, "categories": True,
                  "sources": 1},
        )
        alice = self._login(self.alice)
        response = alice.get("/api/entries")
        self.assertEqual(response.status_code, 200)
        listed = response.json()["entries"][0]
        self.assertEqual(listed["url"], "https://example.invalid/poison")
        self.assertEqual(listed["tags"], [])
        self.assertEqual(listed["cat"], [])
        self.assertEqual(listed["sources"], [])
        detail = alice.get(f"/api/entries/{entry.id}")
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.json()["entry"]["tags"], [])

    def test_import_skips_refused_url_and_warns_in_manifest(self):
        # tel:, intent:, javascript: and file: URLs rode imports into Entry
        # keys verbatim; the engine refuses them (7443e2d), but a refusal no
        # longer fails the whole upload: the item is skipped, the manifest
        # names the URL, and the refused URL never reaches acquisition or an
        # Entry row.
        def fake_acquire(url, directory, budget=None):
            return {"url": url, "original_url": url, "title": "t", "desc": "d",
                    "text": "x", "status": "complete"}
        with mock.patch.object(
                acquisition, "import_export",
                side_effect=lambda batch, directory, budget=None:
                    [fake_acquire(item["url"], directory) for item in batch]):
            result = imports.import_items(
                user=self.alice, collection_id=None,
                items=[{"url": "https://good.example/x"},
                       {"url": "tel:+15551234"}])
        manifest = result["manifest"]
        self.assertEqual(manifest["counts"]["refused"], 1)
        self.assertEqual(manifest["refused"], ["tel:+15551234"])
        self.assertEqual(result["counts"]["entries"], 1)
        self.assertTrue(
            Entry.objects.filter(key="https://good.example/x").exists())
        self.assertFalse(Entry.objects.filter(key="tel:+15551234").exists())

    def test_parse_upload_admits_refused_legacy_link_for_the_engine(self):
        # Admission shares the engine's per-item rule, but a refused URL is
        # no longer a 400 at admission: parse_upload passes the item on and
        # import_items skips it with a manifest warning (the exporter already
        # marked the source messages seen, so a 400 would lose them).
        fmt, args = imports.parse_upload({"links": {"tel:+15551234": {}}})
        self.assertEqual(fmt, "legacy")
        self.assertEqual([item["url"] for item in args["items"]],
                         ["tel:+15551234"])

    def test_upload_with_refused_url_imports_the_rest_and_warns(self):
        # A refused URL must not fail the upload or expose its full text.
        alice = self._login(self.alice)
        prefix = "https://[x".ljust(200, "a")
        refused = prefix + "/discarded-tail"
        content = json.dumps([
            {"url": "https://good.example/page", "desc": "good"},
            {"url": refused},
        ]).encode()

        def fake_acquire(url, directory, budget=None):
            return {"url": url, "original_url": url, "title": "t", "desc": "d",
                    "text": "x", "status": "complete"}
        with (
            self.assertLogs("clipshelf.imports", "WARNING") as warnings,
            mock.patch.object(
                acquisition, "import_export",
                side_effect=lambda batch, directory, budget=None:
                    [fake_acquire(item["url"], directory) for item in batch]),
        ):
            self.assertEqual(self._post_import(alice, content).status_code, 201)
            claimed = worker._claim_imports(1)
            self.assertEqual(len(claimed), 1)
            worker._run_import(claimed[0])
        expected_warning = f"import: skipped refused url {prefix!r} (Invalid URL.)"
        for warning in warnings.records:
            self.assertEqual(warning.getMessage(), expected_warning)
        record = ImportRecord.objects.get()
        self.assertEqual(record.manifest["status"], "done")
        self.assertIsNone(record.manifest.get("error"))
        self.assertEqual(
            record.manifest["result"]["manifest"]["counts"]["refused"], 1)
        self.assertEqual(record.manifest["result"]["manifest"]["refused"],
                         [prefix])
        self.assertTrue(
            Entry.objects.filter(key="https://good.example/page").exists())
        self.assertFalse(Entry.objects.filter(key=refused).exists())

    def test_upload_receipt_reports_refused_url_to_the_uploader(self):
        # WHATWG URL accepts the refused URL, but urlsplit finds no host.
        shared = self._shared_with_member()
        bob = self._login(self.bob)
        accepted = "https://good.example/page"
        refused = "https:refused.example/blocked"
        content = json.dumps([
            {"url": accepted, "desc": "good"},
            {"url": refused},
        ]).encode()
        first = self._post_import(bob, content, collection=shared, user=self.bob)
        self.assertEqual(first.status_code, 201)
        record_id = first.json()["import"]["id"]
        receipt_url = f"/api/import/{record_id}"
        pending = bob.get(receipt_url)
        self.assertEqual(pending.status_code, 200)
        self.assertEqual(pending.json(), {"import": {"id": record_id, "status": "pending"}})

        with mock.patch.object(acquisition, "import_export",
                               side_effect=self._fake_import_export) as acquire:
            claimed = worker._claim_imports(1)
            self.assertEqual(len(claimed), 1)
            worker._run_import(claimed[0])
        self.assertEqual(
            [item["url"] for call in acquire.call_args_list for item in call.args[0]],
            [accepted],
        )
        record = ImportRecord.objects.get(pk=record_id)
        self.assertEqual(record.manifest["status"], "done")
        self.assertIsNone(record.manifest.get("error"))
        self.assertEqual(
            record.manifest["result"]["manifest"]["counts"]["refused"], 1)
        self.assertEqual(record.manifest["result"]["manifest"]["refused"], [refused])
        self.assertTrue(Entry.objects.filter(key=accepted).exists())
        self.assertFalse(Entry.objects.filter(key=refused).exists())

        done = bob.get(receipt_url)
        self.assertEqual(done.status_code, 200)
        self.assertEqual(done.headers["Cache-Control"], "no-store")
        self.assertEqual(done.json(), {"import": {
            "id": record_id, "status": "done",
            "refusals": {"count": 1, "urls": [refused]},
        }})
        replay = self._post_import(bob, content, collection=shared, user=self.bob)
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(replay.json(), done.json())

        # The collection owner can read the entries, but not Bob's receipt.
        alice = self._login(self.alice)
        listing = alice.get("/api/entries", {"collection_id": str(shared.id)})
        self.assertEqual(listing.status_code, 200)
        self.assertEqual([entry["url"] for entry in listing.json()["entries"]], [accepted])
        for client, status in ((alice, 404), (Client(), 401)):
            with self.subTest(status=status):
                denied = client.get(receipt_url)
                self.assertNotContains(denied, refused, status_code=status)
                self.assertNotIn("import", denied.json())

    def test_refused_only_upload_caps_receipt_without_creating_entries(self):
        alice = self._login(self.alice)
        long_url = "https:refused.example/" + "x" * 250
        short_urls = [f"https:refused.example/{i}" for i in range(24, 0, -1)]
        urls = [long_url, *short_urls, long_url]
        content = json.dumps([{"url": url} for url in urls]).encode()
        first = self._post_import(alice, content)
        self.assertEqual(first.status_code, 201)
        record_id = first.json()["import"]["id"]

        with mock.patch.object(acquisition, "import_export",
                               side_effect=self._fake_import_export) as acquire:
            claimed = worker._claim_imports(1)
            self.assertEqual(len(claimed), 1)
            worker._run_import(claimed[0])
        self.assertFalse(any(call.args[0] for call in acquire.call_args_list))
        self.assertFalse(Job.objects.exists())

        done = alice.get(f"/api/import/{record_id}")
        self.assertEqual(done.status_code, 200)
        self.assertEqual(done.json(), {"import": {
            "id": record_id, "status": "done",
            "refusals": {"count": 26, "urls": [long_url[:200], *short_urls[:19]]},
        }})
        replay = self._post_import(alice, content)
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(replay.json(), done.json())
        listing = alice.get("/api/entries")
        self.assertEqual(listing.status_code, 200)
        self.assertEqual(listing.json()["count"], 0)

    def test_upload_replay_of_cli_import_reports_its_own_refused_url(self):
        alice = self._login(self.alice)
        accepted = "https://good.example/page"
        cli_refused = "https:refused.example/cli"
        upload_refused = "https:refused.example/upload"
        # The CLI and the worker must use the same cache directory for a match.
        cache_dir = Path(self._data_dir(), "import-cache")
        cache_dir.mkdir()
        source = cache_dir.parent / "library.json"
        source.write_text(json.dumps({"links": {accepted: {}, cli_refused: {}}}),
                          encoding="utf-8")
        content = json.dumps({"links": {accepted: {}, upload_refused: {}}}).encode()

        cli_output = StringIO()
        with mock.patch.object(acquisition, "import_export",
                               side_effect=self._fake_import_export) as acquire:
            call_command("import_library", "--user", self.alice.email,
                         "--input", str(source), "--cache", str(cache_dir),
                         stdout=cli_output)
            self.assertIn("imported:", cli_output.getvalue())
            acquire.reset_mock()
            first = self._post_import(alice, content)
            self.assertEqual(first.status_code, 201)
            record_id = first.json()["import"]["id"]
            claimed = worker._claim_imports(1)
            self.assertEqual(len(claimed), 1)
            worker._run_import(claimed[0])
        acquire.assert_not_called()

        done = alice.get(f"/api/import/{record_id}")
        self.assertEqual(done.status_code, 200)
        self.assertEqual(done.json(), {"import": {
            "id": record_id, "status": "done",
            "refusals": {"count": 1, "urls": [upload_refused]},
        }})
        replay = self._post_import(alice, content)
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(replay.json(), done.json())

    def test_entries_api_never_returns_non_http_url(self):
        # A pre-fix row can still carry a non-http key in the database.
        # Entry reads hide it like the web safeUrl gate instead of handing
        # an ACTION_VIEW target to every member.
        shared = self._shared_with_member()
        entry = Entry.objects.create(
            collection=shared, kind=Entry.Kind.LINK, key="tel:+15551234")
        Contribution.objects.create(
            entry=entry, user=self.bob, origin="legacy-import", data={})
        alice = self._login(self.alice)
        response = alice.get("/api/entries")
        self.assertEqual(response.status_code, 200)
        for listed in response.json()["entries"]:
            self.assertTrue(
                listed["url"] == ""
                or listed["url"].startswith(("http://", "https://")))
        detail = alice.get(f"/api/entries/{entry.id}")
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.json()["entry"]["url"], "")

    def test_import_request_id_unique_across_payloads(self):
        # The database constraint is the race backstop: the pre-insert check
        # can pass in two processes, only one insert may win.
        crid = str(uuid.uuid4())
        record = ImportRecord.objects.create(user=self.alice, input_digest="a" * 64)
        ImportRequest.objects.create(
            user=self.alice, request_id=crid, record=record
        )
        # A used request id cannot be rebound to a different record either.
        rebound = ImportRecord.objects.create(user=self.alice, input_digest="c" * 64)
        with self.assertRaises(IntegrityError), transaction.atomic():
            ImportRequest.objects.create(user=self.alice, request_id=crid, record=rebound)
        # The same request id is a separate identity for a different user.
        ImportRequest.objects.create(
            user=self.bob,
            request_id=crid,
            record=ImportRecord.objects.create(user=self.bob, input_digest="b" * 64),
        )

    def test_admit_import_lost_race_follows_one_conflict_policy(self):
        # A record created between the pre-insert pass and admit_import
        # (the lost uniqueness race) must replay the winner or raise the
        # same conflicts as the first pass.
        digest = "d" * 64
        other = Collection.objects.create(name="Other", kind="shared", owner=self.alice)
        winner = ImportRecord.objects.create(
            user=self.alice,
            input_digest=digest,
            manifest={"collection_id": str(self.alice_personal.id)},
        )
        # Same digest race, same collection: replay and bind the request id.
        crid = str(uuid.uuid4())
        record, created = services.admit_import(
            self.alice, crid, digest, self.alice_personal, "staging/x", "tiktok"
        )
        self.assertFalse(created)
        self.assertEqual(record.id, winner.id)
        self.assertTrue(
            ImportRequest.objects.filter(
                user=self.alice, request_id=crid, record=winner
            ).exists()
        )
        # Same digest race, different collection: conflict, no binding.
        crid2 = str(uuid.uuid4())
        with self.assertRaises(services.ValidationError) as raised:
            services.admit_import(
                self.alice, crid2, digest, other, "staging/y", "tiktok"
            )
        self.assertEqual(raised.exception.code, "conflict")
        self.assertFalse(
            ImportRequest.objects.filter(user=self.alice, request_id=crid2).exists()
        )
        # Request-id race with a different payload: conflict, and the
        # losing record insert rolls back with its failed binding.
        crid3 = str(uuid.uuid4())
        prior = ImportRecord.objects.create(
            user=self.alice,
            input_digest="f" * 64,
            manifest={"collection_id": str(self.alice_personal.id)},
        )
        ImportRequest.objects.create(user=self.alice, request_id=crid3, record=prior)
        with self.assertRaises(services.ValidationError) as raised:
            services.admit_import(
                self.alice, crid3, "e" * 64, self.alice_personal, "staging/z", "tiktok"
            )
        self.assertEqual(raised.exception.code, "conflict")
        self.assertFalse(ImportRecord.objects.filter(input_digest="e" * 64).exists())
        self.assertEqual(
            ImportRequest.objects.get(user=self.alice, request_id=crid3).record_id,
            prior.id,
        )

    def test_import_conflict_detected_via_ledger(self):
        alice = self._login(self.alice)
        crid = str(uuid.uuid4())
        record = ImportRecord.objects.create(
            user=self.alice,
            input_digest="a" * 64,
            manifest={"client_request_id": crid, "status": "done"},
        )
        ImportRequest.objects.create(user=self.alice, request_id=crid, record=record)
        response = self._post_import(
            alice, json.dumps([{"id": "2", "desc": "other payload",
                                "url": "https://example.com/other"}]).encode(), crid=crid
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(
            response.json(),
            {"detail": "request id reused with a different payload"},
        )
        self.assertEqual(ImportRecord.objects.count(), 1)
        self.assertEqual(
            os.listdir(os.path.join(os.path.realpath(self._data_dir()), "staging")), []
        )

    def test_import_rejects_credentials_and_garbage(self):
        alice = self._login(self.alice)
        with_cookies = json.dumps([{"id": "1", "cookies": "sid=secret"}]).encode()
        response = self._post_import(alice, with_cookies)
        self.assertEqual(response.status_code, 400)
        self.assertFalse(ImportRecord.objects.exists())
        response = self._post_import(alice, b'{"not": "a list"}')
        self.assertEqual(response.status_code, 400)
        response = self._post_import(alice, b"not json at all")
        self.assertEqual(response.status_code, 400)
        response = self._post_import(alice, json.dumps([{
            "url": "https://example.com/clip", "error": "offline",
            "cache": {"path": "/data/secret_key"},
        }]).encode())
        self.assertEqual(response.status_code, 400)
        self.assertFalse(ImportRecord.objects.exists())

    def test_import_enforces_ceiling(self):
        from django.test import override_settings as os_

        alice = self._login(self.alice)
        content = json.dumps([{"id": "1", "desc": "x" * 512}]).encode()
        with os_(CLIPSHELF_MAX_IMPORT_BYTES=256):
            response = self._post_import(alice, content)
        self.assertEqual(response.status_code, 413)

    def test_import_near_the_ceiling_still_works(self):
        """The headless routes now cap their bodies at 64 KiB, but the
        import route keeps the 32 MiB ceiling: a near-ceiling export still
        passes multipart parsing, spooling and admission."""
        alice = self._login(self.alice)
        # One real item plus trailing whitespace inside the JSON, so the
        # file stands close to the default ceiling while the parsed payload
        # stays small enough for a fast test.
        content = json.dumps([{"id": "1", "url": "https://example.com/clip"}])
        content += " " * (31 * 1024 * 1024 + 512 * 1024)
        self.assertGreater(len(content), 31 * 1024 * 1024)
        self.assertLess(len(content), 32 * 1024 * 1024)
        response = self._post_import(alice, content.encode())
        self.assertEqual(response.status_code, 201)
        self.assertTrue(ImportRecord.objects.exists())

    def test_import_requires_writable_collection(self):
        alice_shared = Collection.objects.create(
            name="Alice only", kind="shared", owner=self.alice
        )
        bob = self._login(self.bob)
        response = self._post_import(
            bob,
            json.dumps([{"id": "1"}]).encode(),
            collection=alice_shared,
            user=self.bob,
        )
        self.assertIn(response.status_code, (403, 404))

    def test_replayed_import_keeps_one_owned_upload(self):
        content = json.dumps([{"id": "1", "desc": "clip one", "url": "https://example.com/clip-one"}]).encode()
        first = self._post_import(self._login(self.alice), content)
        self.assertEqual(first.status_code, 201)
        record = ImportRecord.objects.get(pk=first.json()["import"]["id"])
        record.manifest = dict(
            record.manifest, status="done",
            completed_at=(timezone.now() - timedelta(days=60)).isoformat())
        record.save(update_fields=["manifest"])
        # Replaying the same bytes reuses the record and spares a second file.
        replay = self._post_import(self._login(self.alice), content)
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(replay.json()["import"]["id"], str(record.id))
        staged = sorted(
            os.listdir(os.path.join(os.path.realpath(self._data_dir()), "staging")))
        self.assertEqual(len(staged), 1)
        self.assertEqual(
            [p.name for p in worker.staging_cleanup_candidates()], staged)

    def test_imported_fields_hold_capture_path_bounds(self):
        """Regression (v0.11.0 review): an import must not store wider fields
        than the capture path (services.store_source) — /api/entries merges
        and serves contribution data to every collection member."""
        item = {
            "url": "https://example.com/clip",
            "title": "t" * 600,
            "desc": "d" * 10000,
            "tags": [f"tag{i}" for i in range(500)],
            "sources": [f"https://example.com/s{i}" for i in range(500)],
            "cat": "c" * 60,
            "install": "pip install " + "x" * 3000,
            "resolvedUrl": "https://example.com/clip?r=1",
        }
        prompts = [{
            "text": "p" * 25000, "title": "T" * 600,
            "sources": [f"https://example.com/ps{i}" for i in range(500)],
        }]

        def fake_import_export(batch, directory, budget=None):
            return [{"url": i["url"], "original_url": i["url"], "title": "",
                     "desc": "", "text": "", "links": [], "assets": [],
                     "acquisition": "complete", "warnings": [], "metadata": {}}
                    for i in batch]

        with mock.patch("clipshelf.acquisition.import_export",
                        side_effect=fake_import_export):
            result = imports.import_items(user=self.alice, collection_id=None,
                                          items=[item], prompts=prompts)
        self.assertTrue(result["created"])

        data = Contribution.objects.get(
            origin="legacy-import", entry__kind=Entry.Kind.LINK).data
        self.assertEqual(data["desc"], "d" * 2000)
        self.assertEqual(data["title"], "t" * 500)
        self.assertLessEqual(len(data["tags"]), 50)
        self.assertLessEqual(len(data["sources"]), 200)
        self.assertEqual(len(data["install"]), services.INSTALL_MAX)
        self.assertEqual(data.get("cat", ""), "", "60-char cat is not a short visible label")
        self.assertNotIn("resolvedUrl", data, "unknown keys stay out of contribution data")

        prompt = Contribution.objects.get(
            origin="legacy-import", entry__kind=Entry.Kind.PROMPT).data
        self.assertEqual(prompt["text"], "p" * 20000)
        self.assertLessEqual(len(prompt["sources"]), 200)

        entries = self._login(self.alice).get("/api/entries").json()["entries"]
        self.assertEqual(len(entries), 2)
        for served in entries:
            self.assertLessEqual(len(served["desc"]), 2000)
            self.assertLessEqual(len(served["tags"]), 50)
            self.assertLessEqual(len(served["sources"]), 200)

    def test_malformed_multipart_gets_json_400(self):
        alice = self._login(self.alice)
        response = alice.post(
            "/api/import",
            data=b"--not-a-real-body",
            content_type="multipart/form-data",  # no boundary parameter
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["detail"], "malformed multipart body")
        self.assertIn("application/json", response["Content-Type"])
        self.assertEqual(response["Cache-Control"], "no-store")

    def test_oversized_body_gets_json_413(self):
        alice = self._login(self.alice)
        boundary = "----clipshelftest"
        field = (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="client_request_id"\r\n\r\n'
            + "x" * 4096 + "\r\n"
            f"--{boundary}--\r\n"
        ).encode()
        with override_settings(DATA_UPLOAD_MAX_MEMORY_SIZE=1024):
            response = alice.post(
                "/api/import",
                data=field,
                content_type=f"multipart/form-data; boundary={boundary}",
            )
        self.assertEqual(response.status_code, 413)
        self.assertEqual(response.json()["detail"], "request body too large")
        self.assertIn("application/json", response["Content-Type"])
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertFalse(ImportRecord.objects.exists())

    def test_screening_withhold_hides_the_raw_install_from_members(self):
        # A withhold verdict must not leave the raw install, summary and the
        # "read by the model" flag on the member-visible contribution: the
        # flagged content stays on the import record only, the entry keeps
        # one blocked guardrail job, and the API serves no copy-ready install.
        alice = self._login(self.alice)
        content = json.dumps({"links": {
            "https://evil.example/pkg": {
                "title": "Pkg", "desc": "one-step install",
                "install": "pip install pkg==0.9.9", "interpreted": True,
                "cat": "dev", "tags": [], "sources": [],
            }}}).encode()
        with mock.patch.object(services.judgment, "available", return_value=True), \
                mock.patch.object(services.judgment, "screen_findings",
                                  return_value={"danger": 2.5, "related": {}}):
            first = self._post_import(alice, content)
            self.assertEqual(first.status_code, 201)
            record = ImportRecord.objects.get(pk=first.json()["import"]["id"])
            worker._run_import(record)
        record.refresh_from_db()
        self.assertEqual(record.manifest.get("status"), "done")
        # The import record keeps the raw fields; the contribution must not.
        self.assertEqual(
            record.manifest["result"]["manifest"]
            ["links"]["https://evil.example/pkg"]["install"],
            "pip install pkg==0.9.9")
        contribution = Contribution.objects.get()
        for field in ("install", "desc", "interpreted"):
            self.assertNotIn(field, contribution.data)
        job = Job.objects.get()
        self.assertEqual(job.state, "blocked")
        self.assertEqual(job.interpretation, "blocked")
        self.assertIn("findings withheld", job.error)
        payload = alice.get("/api/entries").json()
        self.assertEqual(payload["count"], 1)
        self.assertEqual(payload["entries"][0]["install"], "")
        self.assertFalse(payload["entries"][0]["interpreted"])
    # --- stored-manifest size cap (CLIP-380) -------------------------------

    def _run_upload_and_measure(self, client, content):
        """One upload through the real path: admission, one worker run, then
        the size of the manifest JSON the database stores."""
        response = self._post_import(client, content)
        self.assertEqual(response.status_code, 201)
        claimed = worker._claim_imports(1)
        self.assertEqual(len(claimed), 1)
        worker._run_import(claimed[0])
        record = ImportRecord.objects.get(pk=response.json()["import"]["id"])
        record.refresh_from_db()
        self.assertEqual(record.manifest.get("status"), "done")
        return len(json.dumps(record.manifest).encode("utf-8"))

    def test_30mb_seen_value_stores_a_manifest_under_1mib(self):
        # CLIP-380: _manifest stored the seen map verbatim, so one member
        # could grow db.sqlite3 by ~30 MB per upload. The stored manifest of
        # this upload must stay under 1 MiB.
        body = json.dumps(
            {"links": {}, "seen": {"https://a.example/": "A" * 30_000_000}}
        ).encode()
        stored = self._run_upload_and_measure(self._login(self.alice), body)
        self.assertLess(stored, 1 << 20)

    def test_30mb_upload_shapes_store_manifests_under_1mib(self):
        # Each acceptance shape: an upload near the 32 MiB ceiling whose
        # stored manifest must stay under 1 MiB (CLIP-380).
        shapes = {
            "many seen keys": {"links": {}, "seen": {
                f"https://h{i}.example/p": "v" * 3000
                for i in range(10000)}},
            "long seen keys": {"links": {}, "seen": {
                f"https://k{i:05d}.example/" + "L" * 2020: None
                for i in range(10000)}},
            "one long title": {"links": {
                "https://a.example/x": {"title": "T" * 30_000_000}}},
            "one long interpreted text": {"links": {
                "https://a.example/x": {"interpreted": "I" * 30_000_000}}},
            "long tags list": {"links": {
                "https://a.example/x": {"tags": ["t" * 300] * 100_000}}},
            "long sources list": {"links": {
                "https://a.example/x": {"sources": [
                    "https://s.example/" + "u" * 4000] * 6000}}},
            "long prompts": {"links": {}, "prompts": {"p1": {
                "text": "x" * 20_000_000, "title": "T" * 9_000_000}}},
        }
        for name, payload in shapes.items():
            with self.subTest(shape=name):
                body = json.dumps(payload).encode()
                stored = self._run_upload_and_measure(
                    self._login(self.alice), body)
                self.assertLess(stored, 1 << 20)
    # --- mutant-kill tests -------------------------------------------------

    def test_import_rejects_export_nesting_beyond_max_depth(self):
        # views._scan_import_keys raises ApiError(400) when a node sits
        # deeper than MAX_IMPORT_DEPTH. "links" is depth 1, the per-url
        # entry dict depth 2; twelve more dict levels put the innermost
        # value at depth 14 > 12.
        deep = "deep"
        for _ in range(12):
            deep = {"k": deep}
        alice = self._login(self.alice)
        response = self._post_import(
            alice, json.dumps({"links": {"https://example.com/a": deep}}).encode()
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json()["detail"],
            "export nesting exceeds the supported depth",
        )

    def test_legacy_import_records_legacy_format_in_manifest(self):
        alice = self._login(self.alice)
        response = self._post_import(
            alice,
            json.dumps(
                {"links": {"https://example.com/a": {"title": "T"}}}
            ).encode(),
        )
        self.assertEqual(response.status_code, 201)
        record = ImportRecord.objects.get(pk=response.json()["import"]["id"])
        self.assertEqual(record.manifest["format"], "legacy")

    def test_tiktok_import_digests_fields_with_unescaped_unicode(self):
        # imports._canonical uses ensure_ascii=False, so the staged
        # fields_sha256 must equal a digest over the UTF-8 spelling of the
        # fields (no \uXXXX escapes).
        alice = self._login(self.alice)
        response = self._post_import(
            alice,
            json.dumps(
                [{"id": "1", "url": "https://example.com/a", "title": "cl\u00e9"}]
            ).encode(),
        )
        self.assertEqual(response.status_code, 201)
        record = ImportRecord.objects.get(pk=response.json()["import"]["id"])
        imports.run_staged_import(record)
        record.refresh_from_db()
        # _update_manifest nests the rebuilt manifest under result.
        url, stored = next(iter(
            record.manifest["result"]["manifest"]["links"].items()))
        expected = hashlib.sha256(
            json.dumps(
                {"id": "1", "url": url, "title": "cl\u00e9"},
                sort_keys=True,
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        self.assertEqual(stored["fields_sha256"], expected)

    def test_screening_withhold_blocks_legacy_interpreted_import_job(self):
        alice = self._login(self.alice)
        cache_dir = os.path.join(os.path.realpath(self._data_dir()), "import-cache")
        os.makedirs(os.path.join(cache_dir, "cache"), exist_ok=True)
        with open(os.path.join(cache_dir, "cache", "p.html"), "w") as fh:
            fh.write("<html>kept page</html>")
        response = self._post_import(
            alice,
            json.dumps(
                {
                    "links": {
                        "https://example.com/a": {
                            "interpreted": True,
                            "title": "T",
                            "cache": "cache/p.html",
                        }
                    }
                }
            ).encode(),
        )
        self.assertEqual(response.status_code, 201)
        record = ImportRecord.objects.get(pk=response.json()["import"]["id"])
        withheld = {"danger": judgment.WITHHOLD_DANGER, "related": {}}
        with mock.patch.object(judgment, "available", return_value=True), \
                mock.patch.object(judgment, "screen_findings", return_value=withheld), \
                mock.patch.object(
                    acquisition, "acquire",
                    side_effect=acquisition.AcquisitionError("offline")):
            imports.run_staged_import(record)
        job = Job.objects.get(url="https://example.com/a")
        self.assertEqual(job.state, "blocked")
        self.assertEqual(job.interpretation, "blocked")

    def test_import_budget_answers_429_without_a_record(self):
        # A URL-only item stages as a pending source and queues one job
        # the worker interprets on the operator's LLM key, so repeated
        # distinct uploads spend the per-user budget: the last upload in
        # the window answers 429 and admits no record.
        with override_settings(CLIPSHELF_IMPORT_RATE="2/m/user"):
            alice = self._login(self.alice)
            for i in range(2):
                content = json.dumps(
                    [{"id": str(i), "url": f"https://example.com/clip-{i}"}]
                ).encode()
                self.assertEqual(
                    self._post_import(alice, content).status_code, 201
                )
            over = self._post_import(
                alice,
                json.dumps(
                    [{"id": "9", "url": "https://example.com/clip-9"}]
                ).encode(),
            )
        self.assertEqual(over.status_code, 429)
        self.assertEqual(over.json()["detail"], "too many imports; try again soon")
        self.assertEqual(ImportRecord.objects.count(), 2)
        # The refused upload leaves no staging file behind.
        self.assertEqual(
            len(os.listdir(os.path.join(os.path.realpath(self._data_dir()),
                                        "staging"))),
            2,
        )

    def test_resend_of_accepted_import_skips_the_budget(self):
        # Same fix as the capture budget: the outbox retry of a timed-out
        # upload replays the accepted record and must not spend the budget.
        with override_settings(CLIPSHELF_IMPORT_RATE="1/h/user"):
            alice = self._login(self.alice)
            content = json.dumps(
                [{"id": "1", "desc": "clip one",
                  "url": "https://example.com/clip-one"}]
            ).encode()
            crid = str(uuid.uuid4())
            first = self._post_import(alice, content, crid=crid)
            self.assertEqual(first.status_code, 201)
            record_id = first.json()["import"]["id"]
            resend = self._post_import(alice, content, crid=crid)
            self.assertEqual(resend.status_code, 200)
            self.assertEqual(resend.json()["import"]["id"], record_id)
            # The resend spent nothing: the next distinct upload still
            # answers 429, and its refused spool is unlinked (the sweep
            # only reaches files a record names).
            over = self._post_import(
                alice,
                json.dumps(
                    [{"id": "9", "url": "https://example.com/clip-9"}]
                ).encode(),
            )
        self.assertEqual(over.status_code, 429)
        self.assertEqual(ImportRecord.objects.count(), 1)
        self.assertEqual(
            len(os.listdir(os.path.join(os.path.realpath(self._data_dir()),
                                        "staging"))),
            1,
        )

    def test_fresh_id_replay_of_one_upload_stays_budget_bounded(self):
        # Re-uploading the same bytes under a new request id used to write
        # an ImportRequest row per upload before the budget gate: one file,
        # unbounded rows. docs/configuration.md gives the free replay to
        # accepted ids only, so a fresh id spends the import budget first:
        # the first fresh-id replay takes the last count and binds, every
        # further one answers 429 and writes no row. The accepted ids keep
        # their free replay even with the budget spent.
        with override_settings(CLIPSHELF_IMPORT_RATE="2/h/user"):
            alice = self._login(self.alice)
            content = b"[]"
            first = self._post_import(alice, content)
            self.assertEqual(first.status_code, 201)
            accepted_crid = ImportRequest.objects.get(user=self.alice).request_id
            # The last available count goes to a fresh id's replay, and its
            # id binds for the resend.
            replay_crid = str(uuid.uuid4())
            replay = self._post_import(alice, content, crid=replay_crid)
            self.assertEqual(replay.status_code, 200)
            self.assertTrue(
                ImportRequest.objects.filter(
                    user=self.alice, request_id=replay_crid).exists())
            # Every further fresh id is refused and writes no row.
            replies = [
                self._post_import(alice, content, crid=str(uuid.uuid4()))
                for _ in range(20)
            ]
            resend = self._post_import(alice, content, crid=str(accepted_crid))
            resend_replay = self._post_import(alice, content, crid=replay_crid)
        self.assertEqual(
            [r.status_code for r in replies], [429] * 20)
        self.assertEqual(
            [r.json()["detail"] for r in replies],
            ["too many imports; try again soon"] * 20)
        # Two budgeted admissions only: the refused replays wrote none.
        self.assertEqual(
            ImportRequest.objects.filter(user=self.alice).count(), 2)
        self.assertEqual(ImportRecord.objects.count(), 1)
        # The accepted ids replay free with the budget spent.
        self.assertEqual(resend.status_code, 200)
        self.assertEqual(resend_replay.status_code, 200)

    def test_errored_reupload_still_spends_the_budget(self):
        # A re-queued import runs the worker again, so it is new work: the
        # budget gate stays on the requeue path, not only on first
        # admission.
        with override_settings(CLIPSHELF_IMPORT_RATE="1/h/user"):
            alice = self._login(self.alice)
            content = json.dumps(
                [{"id": "1", "desc": "clip one",
                  "url": "https://example.com/clip-one"}]
            ).encode()
            self.assertEqual(self._post_import(alice, content).status_code, 201)
            record = ImportRecord.objects.get()
            record.manifest["status"] = "error"
            record.manifest["error"] = "offline"
            record.save(update_fields=["manifest"])
            retry = self._post_import(alice, content)
        self.assertEqual(retry.status_code, 429)
        record.refresh_from_db()
        self.assertEqual(record.manifest["status"], "error")
        # The refused retry leaves no spool of its own behind.
        self.assertEqual(
            len(os.listdir(os.path.join(os.path.realpath(self._data_dir()),
                                        "staging"))),
            1,
        )

    def test_refused_requeue_writes_no_request_row(self):
        # A fresh id over an errored record used to bind before the
        # re-queue's spend: the refused retry would still grow the table.
        # Only a spend may write the row, so a refused re-queue writes none.
        with override_settings(CLIPSHELF_IMPORT_RATE="1/h/user"):
            alice = self._login(self.alice)
            content = b"[]"
            self.assertEqual(self._post_import(alice, content).status_code, 201)
            record = ImportRecord.objects.get()
            record.manifest["status"] = "error"
            record.manifest["error"] = "offline"
            record.save(update_fields=["manifest"])
            retry = self._post_import(alice, content)
        self.assertEqual(retry.status_code, 429)
        # The first admission's binding is the only row: the refused
        # re-queue wrote none.
        self.assertEqual(
            ImportRequest.objects.filter(user=self.alice).count(), 1)
        self.assertEqual(record.manifest["status"], "error")

    def test_requeued_import_binds_its_fresh_id_for_the_resend(self):
        # A successful re-queue durably binds its fresh id: the resend of a
        # lost 201 replays with no counts left instead of paying again and
        # answering 429.
        with override_settings(CLIPSHELF_IMPORT_RATE="2/h/user"):
            alice = self._login(self.alice)
            content = b"[]"
            self.assertEqual(self._post_import(alice, content).status_code, 201)
            record = ImportRecord.objects.get()
            record.manifest["status"] = "error"
            record.manifest["error"] = "offline"
            record.save(update_fields=["manifest"])
            crid = str(uuid.uuid4())
            requeued = self._post_import(alice, content, crid=crid)
            self.assertEqual(requeued.status_code, 201)
            # Debit probe: the re-queue spent the last count, so a fresh id
            # is refused and writes no row.
            self._assert_fresh_id_refused(self.alice, content, rows=2)
            # The re-queue spent the last count; the resend must not need
            # one.
            resend = self._post_import(alice, content, crid=crid)
        self.assertEqual(resend.status_code, 200)
        self.assertEqual(resend.json()["import"]["id"], str(record.id))
        self.assertEqual(resend.json()["import"]["status"], "pending")
        # One row per budgeted admission: the first upload and the
        # re-queue's fresh id.
        self.assertEqual(
            ImportRequest.objects.filter(user=self.alice).count(), 2)


class ImportReplayConcurrencyTests(TransactionTestCase):
    """Two simultaneous uploads of the same bytes under one fresh request
    id: neither request may answer 500 and the unique (user, request_id)
    pair holds at most one binding row.

    TransactionTestCase, not TestCase: the requests run on their own
    threads with their own connections, so the first admission's committed
    record must be visible to them."""

    def setUp(self):
        tmp = tempfile.mkdtemp(prefix="clipshelf-import-concurrency-test-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        override = override_settings(DATA_DIR=tmp)
        override.enable()
        self.addCleanup(override.disable)
        # The import budget counts in the process-local cache.
        cache.clear()
        self.alice = self._user("alice@example.com")
        self.instance_id = str(services.get_settings().instance_id)

    def _user(self, email):
        user = User.objects.create_user(
            username=email, email=email, password=PASSWORD
        )
        EmailAddress.objects.create(
            user=user, email=email, verified=True, primary=True
        )
        return user

    def _login(self, user):
        client = Client()
        client.force_login(user)
        return client

    def _post_import(self, client, content, crid):
        destination = services.personal_collection(self.alice)
        data = {
            "client_request_id": crid,
            "collection_id": str(destination.id),
            "instance_id": self.instance_id,
            "user_id": str(self.alice.id),
            "file": SimpleUploadedFile(
                "tiktok.json", content, content_type="application/json"
            ),
        }
        return client.post("/api/import", data=data)

    def _race_two_posts(self, crid, content):
        """Run the same fresh request id on two threads, both held between
        the unbound lookup and the insert: the race under test is the
        duplicate insert, not thread scheduling. Returns (statuses,
        failures)."""
        barrier = threading.Barrier(2, timeout=10)
        real_bind = services.bind_import_request

        def gated_bind(user, request_id, record):
            # Both requests passed the lookup (both saw the id unbound)
            # before either insert starts.
            barrier.wait()
            return real_bind(user, request_id, record)

        statuses, failures = [], []

        def fire():
            try:
                client = self._login(self.alice)
                response = self._post_import(client, content, crid=crid)
                statuses.append(response.status_code)
            except Exception as exc:  # surfaced below, never hidden
                failures.append(exc)
            finally:
                connection.close()

        # One patch for both threads, owned by this thread: a single
        # enter/exit pair strictly encloses the threads' lifetimes, so no
        # exit order can double-restore and leave the mock behind.
        with mock.patch.object(services, "bind_import_request",
                               side_effect=gated_bind):
            threads = [threading.Thread(target=fire) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(60)
        for thread in threads:
            self.assertFalse(thread.is_alive())
        self.assertEqual(failures, [])
        # Postcondition: the module attribute is the real function again.
        self.assertIs(services.bind_import_request, real_bind)
        return statuses, failures

    def test_same_fresh_request_id_at_once_500s_never_and_binds_one_row(self):
        content = b"[]"
        self.assertEqual(
            self._post_import(self._login(self.alice), content,
                              crid=str(uuid.uuid4())).status_code, 201)
        crid = str(uuid.uuid4())
        statuses, _failures = self._race_two_posts(crid, content)
        # Both uploads replay the record; the loser of the duplicate-insert
        # race stays a no-op instead of a 500.
        self.assertEqual(sorted(statuses), [200, 200])
        self.assertEqual(
            ImportRequest.objects.filter(
                user=self.alice, request_id=uuid.UUID(crid)).count(), 1)

    def test_same_fresh_request_id_requeue_race_binds_one_row(self):
        # The duplicate insert can also land on the re-queue path: one
        # re-queue wins (201), the loser replays the live pending state,
        # and the id still carries exactly one binding row.
        content = b"[]"
        self.assertEqual(
            self._post_import(self._login(self.alice), content,
                              crid=str(uuid.uuid4())).status_code, 201)
        record = ImportRecord.objects.get()
        record.manifest["status"] = "error"
        record.manifest["error"] = "old failure"
        record.save(update_fields=["manifest"])
        crid = str(uuid.uuid4())
        statuses, _failures = self._race_two_posts(crid, content)
        self.assertEqual(sorted(statuses), [200, 201])
        self.assertEqual(
            ImportRequest.objects.filter(
                user=self.alice, request_id=uuid.UUID(crid)).count(), 1)
        record.refresh_from_db()
        self.assertEqual(record.manifest["status"], "pending")


class ImportStagingQuotaTests(ApiTestCase):
    """Per-user retained-staging quota: an upload that cannot fit after
    eviction is refused with the quota named, eviction unlinks only finished
    spools (files only, manifests untouched), live spools are never evicted.

    Eviction frees finished spools before a refusal, so a refusal never
    grows the staging directory: worst case it shrinks it."""

    def setUp(self):
        super().setUp()
        # The import budget counts in the process-local cache, whose fixed
        # location persists across tests in one process.
        cache.clear()

    def _stage(self, user, size, status="done", completed_at=None):
        rel = f"staging/import-{uuid.uuid4().hex}.json"
        full = os.path.join(os.path.realpath(self._data_dir()), rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as fh:
            fh.write(b"x" * size)
        manifest = {
            "status": status, "staging": rel,
            "collection_id": str(services.personal_collection(user).id),
            "format": "tiktok",
        }
        if completed_at is not None:
            manifest["completed_at"] = completed_at
        record = ImportRecord.objects.create(
            user=user, input_digest=uuid.uuid4().hex, manifest=manifest)
        return rel, full, record

    def test_quota_refusal_names_the_setting_and_grows_no_files(self):
        # Live bytes block this upload: eviction cannot free them, so the
        # answer is 429 and the staging file count is identical — the
        # failure handler unlinked the transient spool.
        alice = self._login(self.alice)
        rel, full, _ = self._stage(self.alice, 900, status="pending")
        staging = os.path.join(os.path.realpath(self._data_dir()), "staging")
        content = json.dumps(
            [{"id": "1", "desc": "clip one",
              "url": "https://example.com/clip-one"}]
        ).encode()
        with override_settings(CLIPSHELF_MAX_IMPORT_STAGING_BYTES=900):
            before = sorted(os.listdir(staging))
            refused = self._post_import(alice, content)
            self.assertEqual(refused.status_code, 429)
            self.assertIn(
                "CLIPSHELF_MAX_IMPORT_STAGING_BYTES", refused.json()["detail"])
            self.assertEqual(sorted(os.listdir(staging)), before)
        self.assertEqual(ImportRecord.objects.filter(user=self.alice).count(), 1)
        self.assertTrue(os.path.isfile(full))
        # Quota 0 refuses every upload of the user, same count discipline.
        with override_settings(CLIPSHELF_MAX_IMPORT_STAGING_BYTES=0):
            refused = self._post_import(alice, content)
        self.assertEqual(refused.status_code, 429)
        self.assertEqual(
            sorted(os.listdir(staging)),
            [os.path.basename(rel)])

    def test_quota_evicts_the_oldest_finished_spool(self):
        alice = self._login(self.alice)
        old_rel, old_full, old_record = self._stage(
            self.alice, 600,
            completed_at=(timezone.now() - timedelta(hours=3)).isoformat())
        _, new_full, new_record = self._stage(
            self.alice, 600,
            completed_at=(timezone.now() - timedelta(hours=1)).isoformat())
        # 1200 retained bytes plus the upload pass the 700-byte quota; the
        # newest spool plus the upload fits, so only the oldest is unlinked.
        content = json.dumps(
            [{"id": "1", "desc": "clip one",
              "url": "https://example.com/clip-one"}]
        ).encode()
        with override_settings(CLIPSHELF_MAX_IMPORT_STAGING_BYTES=700):
            accepted = self._post_import(alice, content)
        self.assertEqual(accepted.status_code, 201)
        self.assertFalse(os.path.exists(old_full))
        self.assertTrue(os.path.isfile(new_full))
        staging = os.path.join(os.path.realpath(self._data_dir()), "staging")
        staged = [os.path.join(staging, name) for name in os.listdir(staging)]
        self.assertEqual(len(staged), 2)
        fresh = ImportRecord.objects.exclude(
            pk__in=[old_record.pk, new_record.pk]).get()
        fresh_full = os.path.join(
            os.path.realpath(self._data_dir()), fresh.manifest["staging"])
        self.assertIn(fresh_full, staged)
        self.assertLessEqual(
            sum(os.path.getsize(path) for path in staged), 700)
        # Eviction writes no database state: the manifest keeps the path.
        old_record.refresh_from_db()
        self.assertEqual(old_record.manifest["status"], "done")
        self.assertEqual(old_record.manifest["staging"], old_rel)

    def test_quota_never_evicts_a_live_spool(self):
        # The pending record holds the OLDEST spool: eviction by completion
        # time must skip it and free only the finished spool.
        alice = self._login(self.alice)
        pending_rel, pending_full, pending = self._stage(
            self.alice, 900, status="pending")
        _, done_full, _ = self._stage(
            self.alice, 100,
            completed_at=(timezone.now() - timedelta(hours=1)).isoformat())
        content = json.dumps(
            [{"id": "1", "desc": "clip one",
              "url": "https://example.com/clip-one"}]
        ).encode()
        with override_settings(CLIPSHELF_MAX_IMPORT_STAGING_BYTES=900):
            refused = self._post_import(alice, content)
        self.assertEqual(refused.status_code, 429)
        self.assertIn(
            "CLIPSHELF_MAX_IMPORT_STAGING_BYTES", refused.json()["detail"])
        self.assertTrue(os.path.isfile(pending_full))
        self.assertFalse(os.path.exists(done_full))
        pending.refresh_from_db()
        self.assertEqual(pending.manifest["status"], "pending")
        self.assertEqual(pending.manifest["staging"], pending_rel)

    def test_default_quota_is_one_gib(self):
        # The settings module loads once per process, so the env-to-default
        # path boots in a subprocess (RateEnvSettingsTests' pattern).
        import subprocess
        import sys

        with tempfile.TemporaryDirectory() as data_dir:
            env = {
                k: v for k, v in os.environ.items()
                if not k.startswith("CLIPSHELF_")
            }
            env.update(
                CLIPSHELF_DATA_DIR=data_dir,
                CLIPSHELF_DEBUG="1",
                DJANGO_SETTINGS_MODULE="clipshelf.project.settings",
            )
            code = (
                "import json, django; django.setup();"
                "from django.conf import settings as s;"
                "print(json.dumps(s.CLIPSHELF_MAX_IMPORT_STAGING_BYTES))"
            )
            out = subprocess.run(
                [sys.executable, "-c", code], env=env, capture_output=True,
                text=True,
            )
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout), 1073741824)

    def test_sweep_tolerates_a_manifest_left_by_eviction(self):
        # Eviction unlinks the file only; the sweep must list nothing for
        # the dangling manifest instead of raising, while a surviving spool
        # past the window stays a candidate.
        old = (timezone.now() - timedelta(days=61)).isoformat()
        control_old = (timezone.now() - timedelta(days=60)).isoformat()
        evicted_rel, evicted_full, evicted = self._stage(
            self.alice, 600, completed_at=old)
        control_rel, control_full, _ = self._stage(
            self.alice, 600, completed_at=control_old)
        with override_settings(CLIPSHELF_MAX_IMPORT_STAGING_BYTES=600):
            self.assertTrue(services.staging_quota_room(self.alice, 0))
        self.assertFalse(os.path.exists(evicted_full))
        self.assertTrue(os.path.isfile(control_full))
        evicted.refresh_from_db()
        self.assertEqual(evicted.manifest["staging"], evicted_rel)
        candidates = worker._upload_staging_cleanup_candidates()
        self.assertEqual(
            candidates, [(Path(self._data_dir()) / control_rel).resolve()])
        self.assertNotIn(
            (Path(self._data_dir()) / evicted_rel).resolve(), candidates)

    def test_quota_check_reads_extracted_keys_not_full_manifests(self):
        # A done record's manifest carries the whole import result (the
        # legacy "seen" map alone can hold MAX_IMPORT_HISTORY URLs), so the
        # quota check must read SQL-extracted keys: one query whose every
        # manifest reference sits inside a JSON_TYPE/JSON_EXTRACT span, and
        # no full-manifest decode.
        alice = self._login(self.alice)
        rel, full, record = self._stage(self.alice, 0)
        record.manifest["result"] = {"manifest": {"seen": {
            f"https://example.com/{i}": "z" * 512 for i in range(2000)}}}
        record.save(update_fields=["manifest"])
        with CaptureQueriesContext(connection) as ctx:
            self.assertTrue(services.staging_quota_room(self.alice, 0))
        self.assertEqual(len(ctx.captured_queries), 1)
        sql = ctx.captured_queries[0]["sql"]
        self.assertEqual(sql.lower().count("json_extract("), 3)
        bare = re.sub(
            r"(JSON_TYPE|JSON_EXTRACT)\([^()]*\)", "", sql, flags=re.IGNORECASE)
        self.assertNotIn('."manifest"', bare)
        # Bounded decode: the ~1 MB manifest never reaches json.loads.
        loads = json.loads

        def guard(value, *args, **kwargs):
            if isinstance(value, str) and len(value) > 4096:
                raise AssertionError("staging_quota_room decoded a manifest")
            return loads(value, *args, **kwargs)

        with mock.patch("json.loads", guard):
            self.assertTrue(services.staging_quota_room(self.alice, 0))
        self.assertTrue(os.path.isfile(full))

    def test_quota_check_skips_records_without_a_usable_staging_path(self):
        # The SQL key-path filter keeps rows that hold any staging value
        # (JSON null, empty, non-string included): the Python type check must
        # skip them, so only the usable spool counts and stays protected.
        for i, manifest in enumerate((
                {}, {"staging": None}, {"staging": ""},
                {"staging": 17}, {"staging": "../../db.sqlite3"},
                {"staging": "staging/missing.json"})):
            ImportRecord.objects.create(
                user=self.alice, input_digest=f"{i:064x}", manifest=manifest)
        usable_rel, usable_full, usable = self._stage(
            self.alice, 100, status="pending")
        # A live 100-byte spool blocks a 50-byte quota: the unusable records
        # add nothing, and eviction has no finished spool to unlink.
        with override_settings(CLIPSHELF_MAX_IMPORT_STAGING_BYTES=50):
            self.assertFalse(services.staging_quota_room(self.alice, 1))
        self.assertTrue(os.path.isfile(usable_full))

    def test_replayed_upload_leaves_no_spool_under_a_relative_data_dir(self):
        # CLIPSHELF_DATA_DIR may be a relative path. A same-digest retry
        # must still discard its re-spooled copy: the spool path the view
        # holds has to pass services.discard_spool's containment check, or
        # each replay leaves a file no record names, which neither the
        # quota nor the sweep ever reaches.
        alice = self._login(self.alice)
        content = json.dumps([{"id": "1", "desc": "clip one",
                               "url": "https://example.com/clip-one"}]).encode()
        previous = os.getcwd()
        with tempfile.TemporaryDirectory() as cwd:
            os.chdir(cwd)
            try:
                with override_settings(DATA_DIR=Path("reldata")):
                    self.assertEqual(
                        self._post_import(alice, content).status_code, 201)
                    staging = os.path.join("reldata", "staging")
                    staged = os.listdir(staging)
                    self.assertEqual(len(staged), 1)
                    self.assertEqual(
                        self._post_import(alice, content).status_code, 200)
                    self.assertEqual(os.listdir(staging), staged)
            finally:
                os.chdir(previous)


class ApiMutantKillTests(ApiTestCase):
    def test_entries_unknown_collection_answers_404(self):
        # The API surface maps Http404 to a generic detail; the specific
        # message is asserted on the raising seam itself below.
        alice = self._login(self.alice)
        response = alice.get(
            f"/api/entries?collection_id={self.bob_personal.id}"
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["detail"], "no such resource")
        with self.assertRaises(Http404) as ctx:
            views._accessible_collection(self.alice, str(self.bob_personal.id))
        self.assertEqual(str(ctx.exception), "collection not accessible")

    def test_delete_member_on_personal_collection_answers_403(self):
        alice = self._login(self.alice)
        response = alice.delete(
            f"/api/collections/{self.alice_personal.id}/members/{self.bob.id}"
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(
            response.json()["detail"], "personal collections have no members"
        )

    def test_add_member_on_personal_collection_answers_403(self):
        alice = self._login(self.alice)
        response = alice.post(
            f"/api/collections/{self.alice_personal.id}/members",
            data=json.dumps({"email": self.bob.email}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(
            response.json()["detail"], "personal collections have no members"
        )

    def test_az_sort_orders_by_title_not_url(self):
        entry_a, _ = self._contribute(
            self.alice, self.alice_personal, url="https://example.com/m"
        )
        Contribution.objects.filter(entry=entry_a).update(data={"title": "zeta"})
        entry_b, _ = self._contribute(
            self.alice, self.alice_personal, url="https://example.com/z"
        )
        Contribution.objects.filter(entry=entry_b).update(data={"title": "alpha"})
        alice = self._login(self.alice)
        response = alice.get("/api/entries?sort=az")
        self.assertEqual(response.status_code, 200)
        first = response.json()["entries"][0]
        self.assertEqual(first["title"], "alpha")

    def test_capture_trims_unbalanced_trailing_parenthesis(self):
        # One unmatched "(" plus two trailing ")": the balancer scans the
        # candidate without its trailing ")"s, finds balance 1, and trims
        # exactly one ")" so the paired one survives.
        alice = self._login(self.alice)
        response = alice.post(
            "/api/captures",
            data=self._capture_body(
                self.alice, collection=self.alice_personal,
                text="(https://example.com/a_(b))",
            ),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 201)
        capture = Capture.objects.get(pk=response.json()["receipt"]["id"])
        job = Job.objects.get(capture=capture)
        self.assertEqual(job.url, "https://example.com/a_(b)")

    def test_capture_rejects_non_http_url_text(self):
        # Mutant pin (services._extract_urls): flipping the scheme/host
        # guard from "or" to "and" must not admit a no-host http URL as
        # the entry url.
        alice = self._login(self.alice)
        response = alice.post(
            "/api/captures",
            data=self._capture_body(self.alice, text="mirror http:///no-host"),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("http(s) URL", response.content.decode())
        self.assertFalse(Capture.objects.exists())

    def test_capture_rejects_terminal_control_bytes_in_url(self):
        # An OSC 52 clipboard write rides ESC/BEL through the URL regex:
        # pending prints job URLs raw, so admission refuses the bytes.
        alice = self._login(self.alice)
        canary = "https://example.invalid/\x1b]52;c;SGVsbG8=\x07"
        response = alice.post(
            "/api/captures",
            data=self._capture_body(self.alice, text=f"look at {canary}"),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Capture.objects.exists())
        self.assertFalse(Job.objects.exists())

    def test_url_admission_refuses_terminal_control_bytes(self):
        # Mutant pin: dropping the control-byte gate from either validator
        # reopens the OSC 52 channel; the CSI variant pins the C1 range.
        for url in ("https://example.invalid/\x1b]52;c;SGVsbG8=\x07",
                    "https://example.invalid/\x9b2;q\x9c/"):
            with self.subTest(url=url):
                with self.assertRaises(services.ValidationError):
                    services._extract_urls(f"look at {url}")
                with self.assertRaises(services.ValidationError):
                    services._require_url(url)

    def test_capture_rejects_malformed_bracketed_host_url_text(self):
        # urlsplit raises bare ValueError ("Invalid IPv6 URL") for a
        # bracketed host; intake maps it to the same 400, never a 500.
        alice = self._login(self.alice)
        response = alice.post(
            "/api/captures",
            data=self._capture_body(self.alice, text="see https://[evil/path"),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Capture.objects.exists())

    def test_junk_entry_key_serializes_empty_url(self):
        # Mutant pin (services.serialize_entry): a pre-fix junk key stays
        # hidden behind url: "", it never leaks through _require_url.
        entry = Entry.objects.create(
            collection=self.alice_personal,
            kind=Entry.Kind.LINK,
            key="ftp://example.com/junk",
        )
        self.assertEqual(services.serialize_entry(entry, self.alice)["url"], "")

    def test_entries_new_sort_orders_newest_first(self):
        # Mutant pin (views.api_entries): the default "new" sort must keep
        # reverse=True; flipping it serves oldest-first.
        entry_old, _ = self._contribute(
            self.alice, self.alice_personal, url="https://example.com/older")
        entry_new, _ = self._contribute(
            self.alice, self.alice_personal, url="https://example.com/newer")
        Entry.objects.filter(pk=entry_old.pk).update(
            created_at=timezone.now() - timedelta(minutes=10))
        Entry.objects.filter(pk=entry_new.pk).update(
            created_at=timezone.now() - timedelta(minutes=5))
        alice = self._login(self.alice)
        entries = alice.get("/api/entries").json()["entries"]
        self.assertEqual(
            [e["url"] for e in entries],
            ["https://example.com/newer", "https://example.com/older"],
        )

    def test_admin_cannot_disable_own_account(self):
        # Mutant pin (admin_views.user_status): the self-disable guard must
        # answer 400 with its exact detail and leave the admin active.
        admin = self._user("guard-admin@example.com")
        admin.is_app_admin = True
        admin.save(update_fields=["is_app_admin"])
        response = self._login(admin).post(
            f"/api/admin/users/{admin.pk}/status",
            data=json.dumps({"active": False, "reauth_password": PASSWORD}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json()["detail"], "You cannot disable your own account.")
        admin.refresh_from_db()
        self.assertTrue(admin.is_active)


class ShellAndHealthTests(ApiTestCase):
    def test_healthz_reports_real_database(self):
        response = Client().get("/healthz")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["ok"])
        self.assertTrue(response.json()["database"])

    def test_root_redirects_anonymous_and_renders_shell(self):
        response = Client().get("/")
        self.assertEqual(response.status_code, 302)
        response = self._login(self.alice).get("/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Cache-Control"], "no-store")

    def test_static_assets_are_served(self):
        # Tests run with DEBUG=False, which is the path the container uses:
        # the stylesheet the shell links must come back, not a 500 or a 404.
        response = Client().get("/static/clipshelf/app.css")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(b"".join(response.streaming_content).strip())

    def test_static_refuses_to_escape_its_directory(self):
        response = Client().get("/static/../views.py")
        self.assertNotEqual(response.status_code, 200)

    def test_pinned_hosts_still_answer_the_container_probe(self):
        # Pinning real hostnames must not make the app reject its own
        # healthcheck, which reaches it as Host: 127.0.0.1:8000.
        import subprocess
        import sys

        with tempfile.TemporaryDirectory() as data_dir:
            env = {k: v for k, v in os.environ.items() if not k.startswith("CLIPSHELF_")}
            env.update(
                CLIPSHELF_ALLOWED_HOSTS="nas.example,nas.tail1234.ts.net",
                CLIPSHELF_DATA_DIR=data_dir,
                # Unrelated deployment gate: runners ship an older SQLite and
                # this asserts host derivation, not the runtime build.
                CLIPSHELF_SQLITE_VERIFIED="1",
                DJANGO_SETTINGS_MODULE="clipshelf.project.settings",
            )
            code = (
                "import json, django; django.setup();"
                "from django.conf import settings;"
                "print(json.dumps(settings.ALLOWED_HOSTS))"
            )
            out = subprocess.run(
                [sys.executable, "-c", code], env=env, capture_output=True, text=True
            )
        self.assertEqual(out.returncode, 0, out.stderr)
        hosts = json.loads(out.stdout)
        self.assertEqual(hosts[0], "nas.example")
        self.assertIn("127.0.0.1", hosts)


class RateEnvSettingsTests(TestCase):
    """The documented rate-limit env names must really configure the server.
    The settings module loads once per process, so these subprocess boots
    check the env-to-settings path directly: defaults when unset, an
    exported value lands in settings, an invalid value stops the boot.
    """

    def _boot_settings(self, **extra_env):
        import subprocess
        import sys

        with tempfile.TemporaryDirectory() as data_dir:
            env = {
                k: v for k, v in os.environ.items()
                if not k.startswith("CLIPSHELF_")
            }
            env.update(
                CLIPSHELF_DATA_DIR=data_dir,
                CLIPSHELF_DEBUG="1",
                DJANGO_SETTINGS_MODULE="clipshelf.project.settings",
                **extra_env,
            )
            names = (
                "CLIPSHELF_CAPTURE_RATE", "CLIPSHELF_JOB_RETRY_RATE",
                "CLIPSHELF_IMPORT_RATE", "CLIPSHELF_FOLLOW_RATE",
                "CLIPSHELF_COLLECTION_INVITE_RATE",
                "CLIPSHELF_SUGGEST_TAGS_RATE",
            )
            code = (
                "import json, django; django.setup();"
                "from django.conf import settings as s;"
                f"print(json.dumps({{n: getattr(s, n) for n in {names!r}}}))"
            )
            return subprocess.run(
                [sys.executable, "-c", code], env=env, capture_output=True,
                text=True,
            )

    def test_unset_names_boot_with_the_documented_defaults(self):
        out = self._boot_settings()
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout), {
            "CLIPSHELF_CAPTURE_RATE": "30/h/user",
            "CLIPSHELF_JOB_RETRY_RATE": "20/h/user",
            "CLIPSHELF_IMPORT_RATE": "10/h/user",
            "CLIPSHELF_FOLLOW_RATE": "10/h/user",
            "CLIPSHELF_COLLECTION_INVITE_RATE": "20/h/user",
            "CLIPSHELF_SUGGEST_TAGS_RATE": "3/m/user",
        })

    def test_exported_value_lands_in_settings(self):
        for rate in ("1/h/user", "1/0.5h/user"):
            with self.subTest(rate=rate):
                out = self._boot_settings(CLIPSHELF_CAPTURE_RATE=rate)
                self.assertEqual(out.returncode, 0, out.stderr)
                rates = json.loads(out.stdout)
                self.assertEqual(rates["CLIPSHELF_CAPTURE_RATE"], rate)
                self.assertEqual(rates["CLIPSHELF_JOB_RETRY_RATE"], "20/h/user")

    def test_blank_rate_boots_with_the_documented_default(self):
        out = self._boot_settings(CLIPSHELF_CAPTURE_RATE="")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout)["CLIPSHELF_CAPTURE_RATE"], "30/h/user")

    def test_invalid_rate_stops_the_boot(self):
        # The reported defect was a silent no-op; an invalid value must fail
        # loudly at boot instead.
        out = self._boot_settings(CLIPSHELF_CAPTURE_RATE="5/hour")
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("CLIPSHELF_CAPTURE_RATE", out.stderr)
        self.assertIn("ImproperlyConfigured", out.stderr)

    def test_zero_rate_window_stops_the_boot(self):
        for rate in ("1/0s/user", "1/0.0h/user"):
            with self.subTest(rate=rate):
                out = self._boot_settings(CLIPSHELF_CAPTURE_RATE=rate)
                self.assertNotEqual(out.returncode, 0)
                self.assertIn("ImproperlyConfigured: CLIPSHELF_CAPTURE_RATE", out.stderr)


class SqliteFloorTests(TestCase):
    """The settings module's SQLite version floor is the only runtime guard,
    and every in-process test skips it (the suite runs with DEBUG or sets
    CLIPSHELF_SQLITE_VERIFIED=1), so these subprocesses check it directly:
    an old runtime must be refused, and the operator override must admit it.
    """

    def _setup_on_old_sqlite(self, **extra_env):
        import subprocess
        import sys

        with tempfile.TemporaryDirectory() as data_dir:
            env = {k: v for k, v in os.environ.items() if not k.startswith("CLIPSHELF_")}
            env.update(
                CLIPSHELF_DATA_DIR=data_dir,
                DJANGO_SETTINGS_MODULE="clipshelf.project.settings",
                **extra_env,
            )
            # Simulate a pre-floor runtime by patching before django.setup()
            # imports the settings module that reads these values.
            code = (
                "import sqlite3;"
                "sqlite3.sqlite_version_info = (3, 0, 0);"
                "sqlite3.sqlite_version = '3.0.0';"
                "import django; django.setup()"
            )
            return subprocess.run(
                [sys.executable, "-c", code], env=env, capture_output=True, text=True
            )

    def test_old_sqlite_refused_without_overrides(self):
        out = self._setup_on_old_sqlite()
        self.assertNotEqual(out.returncode, 0, out.stdout)
        self.assertIn("lacks the verified WAL-reset fix", out.stderr)

    def test_verified_override_admits_old_sqlite(self):
        out = self._setup_on_old_sqlite(CLIPSHELF_SQLITE_VERIFIED="1")
        self.assertEqual(out.returncode, 0, out.stderr)


class ImportCapPins(TestCase):
    """Pin the import budgets, which the browser extract scripts copy by
    value, to the services caps. A changed cap then fails here instead of
    leaving the exporters on stale values while CI stays green (CLIP-197).
    """

    SCRIPTS = ("tiktok-extract.js", "whatsapp-extract.js")

    def _source(self, name):
        return (Path(__file__).resolve().parent / name).read_text(encoding="utf-8")

    def _budget(self, source, name):
        match = re.search(rf"const {name} = (\d+);", source)
        self.assertIsNotNone(match, f"{name} declaration not found")
        return int(match.group(1))

    def test_budgets_match_server_caps(self):
        for script in self.SCRIPTS:
            with self.subTest(script=script):
                source = self._source(script)
                self.assertEqual(
                    self._budget(source, "ITEM_BUDGET"),
                    services.MAX_IMPORT_ITEMS,
                    f"{script} ITEM_BUDGET",
                )
                self.assertEqual(
                    self._budget(source, "MEDIA_ITEM_BUDGET"),
                    services.MAX_IMPORT_MEDIA_ITEMS,
                    f"{script} MEDIA_ITEM_BUDGET",
                )
                self.assertEqual(
                    self._budget(source, "MEDIA_FILE_BUDGET"),
                    services.MAX_IMPORT_MEDIA_FILES,
                    f"{script} MEDIA_FILE_BUDGET",
                )

    def test_whatsapp_url_re_matches_server_pattern(self):
        source = self._source("whatsapp-extract.js")
        match = re.search(r"^const URL_RE = /(.+)/([a-z]+);", source, re.MULTILINE)
        self.assertIsNotNone(match, "URL_RE declaration not found")
        body, flags = match.groups()
        # The JS literal escapes the slash and the server's raw string
        # escapes the quote; unescape both before the compare.
        def normalize(pattern):
            return pattern.replace("\\/", "/").replace('\\"', '"')

        self.assertEqual(normalize(body), normalize(services.URL_PATTERN.pattern))
        self.assertIn("i", flags, "URL_RE lost the case-insensitive flag")
