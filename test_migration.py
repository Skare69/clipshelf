"""Legacy migration regressions: manifest counts/digests, idempotency, scope,
settings recording, and backup/restore roundtrip."""
import base64
import contextlib
import hashlib
import io
import json
import os
import random
import secrets
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from unittest import mock

from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import OperationalError, connection, connections
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.recorder import MigrationRecorder
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from allauth.account.models import EmailAddress
from PIL import Image

from django.conf import settings

from clipshelf import acquisition, asset_files, cli, imports, judgment, lib, models, publication, services, worker
from clipshelf.accounts import invitation_token_hash
from clipshelf.management.commands.backup import CONFIG_KEYS, Command as BackupCommand

CACHE_BYTES = b"<html>cached page</html>"
CACHE_NAME = "cache/" + hashlib.sha1(CACHE_BYTES).hexdigest() + ".html"


def library_dict():
    return {
        "seen": {"https://seen.example/1": "2024-01-01"},
        "links": {
            "https://github.com/a/b": {
                "title": "Repo A", "desc": "", "sources": [], "tags": ["github"],
                "found": "2024-01-01", "interpreted": "2024-02-01",
                "cat": "ml", "install": "pip install x", "cache": CACHE_NAME},
            "https://example.com/pending": {
                "title": "P", "desc": "pending desc", "sources": ["dump.txt"],
                "tags": [], "found": "2024-01-02", "pending": True},
            "https://removed.example/x": {
                "title": "R", "desc": "", "sources": [], "tags": [], "found": "2024-01-02"},
        },
        "prompts": {"abc123": {"title": "Prompt title", "text": "do a thing",
                               "sources": ["s"], "found": "2024-01-03",
                               "cat": "general", "interpreted": "2024-02-02"}},
        "removed": {"https://removed.example/x": "2024-01-05"},
        "settings": {"interpret_cmd": "omp -p --model old"},
    }


def fake_acquire(url, directory, budget=None):
    """The fetch is the only network seam an import reaches: media specs and
    page caches are handled by the real acquisition.import_export itself."""
    source = acquisition.new_source(url)
    source["acquisition"] = "complete"
    return source


class MigrationMixin:
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="clipshelf-mig-"))
        self.cache_dir = self.tmp / "cache"
        self.cache_dir.mkdir()
        (self.cache_dir / Path(CACHE_NAME).name).write_bytes(CACHE_BYTES)
        self.library_path = self.tmp / "library.json"
        self.library = library_dict()
        self.input_bytes = self.write_library()
        self.user = models.User.objects.create_user(username="m1", email="m1@example.com")
        self.personal = services.personal_collection(self.user)
        services.get_settings().save()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write_library(self):
        payload = json.dumps(self.library).encode("utf-8")
        self.library_path.write_bytes(payload)
        return payload

    def run_import_command(self, *extra):
        out = io.StringIO()
        args = ["--user", "m1@example.com", "--input", str(self.library_path),
                "--cache", str(self.cache_dir), *extra]
        with override_settings(DATA_DIR=str(self.tmp)), \
                mock.patch("clipshelf.acquisition.acquire",
                           side_effect=fake_acquire):
            call_command("import_library", *args, stdout=out)
        return out.getvalue()

    def direct_import(self, items=None, prompts=None, dry_run=False, **kw):
        """Direct imports.import_items call against this fixture's library."""
        items = items if items is not None else [
            {"url": u, **e} for u, e in self.library["links"].items()]
        prompts = prompts if prompts is not None else list(self.library["prompts"].values())
        kw.setdefault("cache_dir", str(self.cache_dir))
        kw.setdefault("dry_run", dry_run)
        kw.setdefault("seen", self.library["seen"])
        kw.setdefault("removed", self.library["removed"])
        with override_settings(DATA_DIR=str(self.tmp)), \
                mock.patch("clipshelf.acquisition.acquire",
                           side_effect=fake_acquire):
            return imports.import_items(user=self.user, collection_id=None,
                                       items=items, prompts=prompts, **kw)


class ManifestTests(MigrationMixin, TestCase):
    def test_dry_run_manifest_matches_input_without_importing(self):
        result = self.direct_import(dry_run=True)
        manifest = result["manifest"]
        self.assertEqual(manifest["counts"], {
            "links": 2, "prompts": 1, "seen": 1, "removed": 1,
            "media_files": 1, "missing_media": 0, "refused": 0})
        self.assertEqual(sorted(manifest["links"]),
                         ["https://example.com/pending", "https://github.com/a/b"])
        self.assertNotIn("https://removed.example/x", manifest["links"])
        self.assertEqual(manifest["media_files"][CACHE_NAME]["sha256"],
                         hashlib.sha256(CACHE_BYTES).hexdigest())
        self.assertTrue(all(v["fields_sha256"] for v in manifest["links"].values()))
        self.assertEqual(self.library_path.read_bytes(), self.input_bytes, "input mutated")
        self.assertEqual(models.Entry.objects.count(), 0, "dry run imported data")

    def test_manifest_names_refused_urls_and_imports_the_rest(self):
        result = self.direct_import(
            items=[{"url": "https://github.com/a/b"},
                   {"url": "https://[x"}],
            prompts=[])
        manifest = result["manifest"]
        self.assertEqual(manifest["counts"]["refused"], 1)
        self.assertEqual(manifest["refused"], ["https://[x"])
        self.assertEqual(sorted(manifest["links"]), ["https://github.com/a/b"])
        self.assertEqual(result["counts"]["entries"], 1)
        self.assertEqual(models.Entry.objects.count(), 1)

    def test_command_reports_only_current_refusals_on_canonical_replay(self):
        accepted = "https://github.com/a/b"
        first_refused = "https://[x"
        second_refused = "https://[y"
        self.library = {"links": {accepted: {}, first_refused: {}}}
        self.write_library()
        first = self.run_import_command()
        record = models.ImportRecord.objects.get(user=self.user)

        self.library = {"links": {accepted: {}, second_refused: {}}}
        self.write_library()
        second = self.run_import_command()

        self.assertTrue(second.startswith("unchanged:"))
        prefix = "refused URLs: "
        for output, refused in ((first, first_refused), (second, second_refused)):
            with self.subTest(refused=refused):
                self.assertRegex(output, r"counts=\{[^}\n]*'refused': 1[,}]")
                self.assertEqual([
                    json.loads(line.removeprefix(prefix))
                    for line in output.splitlines() if line.startswith(prefix)
                ], [[refused]])
        self.assertEqual(list(models.Entry.objects.values_list("key", flat=True)), [accepted])
        self.assertEqual(models.ImportRecord.objects.count(), 1)
        record.refresh_from_db()
        self.assertEqual(record.manifest["refused"], [first_refused])

    def test_empty_canonical_import_replays_report_current_refusals(self):
        empty = {"prompts": [], "seen": {}, "removed": {}}
        refused = "https://[x"
        first = self.direct_import(items=[], **empty)
        with_refusal = self.direct_import(items=[{"url": refused}], **empty)
        without_refusal = self.direct_import(items=[], **empty)

        self.assertTrue(first["created"])
        for replay, urls in ((with_refusal, [refused]), (without_refusal, [])):
            with self.subTest(refused=urls):
                self.assertEqual(replay["digest"], first["digest"])
                self.assertFalse(replay["created"])
                self.assertEqual(replay["manifest"]["counts"]["refused"], len(urls))
                self.assertEqual(replay["manifest"]["refused"], urls)
        self.assertFalse(models.Entry.objects.exists())

    def test_dry_run_leaves_settings_unactivated(self):
        self.run_import_command("--dry-run")
        self.assertFalse(services.get_settings().llm_base_url,
                         "interpret_cmd must never become LLM config")

    def test_manifest_digests_stable_across_runs(self):
        first = self.direct_import(dry_run=True)["manifest"]
        second = self.direct_import(dry_run=True)["manifest"]
        self.assertEqual(first["links"], second["links"])
        self.assertEqual(first["prompts"], second["prompts"])
        self.assertEqual(first["media_files"], second["media_files"])

    def test_digest_changes_when_history_changes(self):
        baseline = self.direct_import(dry_run=True)["digest"]
        changed_seen = self.direct_import(
            dry_run=True, seen={"https://seen.example/1": "2024-02-01"})["digest"]
        changed_removed = self.direct_import(
            dry_run=True, removed={"https://removed.example/x": "2024-02-01"})["digest"]
        self.assertNotEqual(baseline, changed_seen)
        self.assertNotEqual(baseline, changed_removed)

    def test_engine_refuses_over_cap_history_without_writes(self):
        # The CLI import reaches import_items without the view's admission:
        # the engine re-checks the history cap before any History row. The
        # fixture's one removed URL makes this one over the cap.
        seen = {f"https://s.example/{i}": "d"
                for i in range(services.MAX_IMPORT_HISTORY)}
        with self.assertRaisesMessage(
                ValidationError, "too many seen and removed URLs (10001 > 10000)"):
            self.direct_import(seen=seen)
        self.assertFalse(models.History.objects.exists())
        self.assertFalse(models.ImportRecord.objects.exists())

    def test_changed_media_bytes_make_a_new_import(self):
        first = self.direct_import()
        media_path = self.cache_dir / Path(CACHE_NAME).name
        media_path.write_bytes(CACHE_BYTES + b" changed")
        second = self.direct_import()
        self.assertNotEqual(first["digest"], second["digest"])
        self.assertTrue(second["created"])
        self.assertEqual(models.ImportRecord.objects.filter(user=self.user).count(), 2)

    def test_legacy_fixture_digest_stable_across_resolver_unification(self):
        # The digest keys ImportRecord dedupe. cache_dir is part of the
        # digest, so no cross-run constant can pin it; instead the expected
        # value is computed with the pre-unification media walk (inlined
        # below) against this run's own cache_dir. An exact repeat of an
        # import made before the unification must still dedupe.
        items, _ = imports._dedupe(
            [{"url": u, **e} for u, e in self.library["links"].items()],
            {lib.norm(url) or url for url in self.library["removed"]})
        h = hashlib.sha256()
        h.update(b"clipshelf-import-v2\n")
        for value in (items, list(self.library["prompts"].values()),
                      self.library["seen"], self.library["removed"]):
            h.update(imports._canonical(value).encode())
            h.update(b"\n")
        for item in items:
            images = item.get("images")
            values = [*(images if isinstance(images, list) else []),
                      item.get("video"), item.get("cache")]
            for value in values:
                path = value.get("path") if isinstance(value, dict) else value
                if (not isinstance(path, str) or not path
                        or path.startswith(("http://", "https://"))):
                    continue
                source = imports._legacy_media_path(
                    path.replace("\\", "/"), str(self.cache_dir))
                h.update(imports._canonical({
                    "path": path,
                    "sha256": imports._sha256_file(source) if source else None,
                }).encode())
                h.update(b"\n")
        h.update(str(self.cache_dir).encode())
        self.assertEqual(self.direct_import(dry_run=True)["digest"], h.hexdigest())

    def test_legacy_links_shapes_raise_validation_error(self):
        for links, message in (
                ([], "library.json links must be a JSON object"),
                ({"https://example.com": []},
                 "legacy link entries must be JSON objects")):
            with self.subTest(links=links), \
                    self.assertRaises(ValidationError) as raised:
                imports.legacy_payload({"links": links})
            self.assertEqual(raised.exception.messages, [message])

    def test_legacy_history_url_bound_uses_lib_max_url_length(self):
        # the bound must track lib.MAX_URL_LENGTH, not a copied 2048 literal
        with mock.patch.object(lib, "MAX_URL_LENGTH", 20):
            with self.assertRaises(ValidationError) as raised:
                self.direct_import(dry_run=True,
                                   seen={"x" * 21: "2024-01-01"})
        self.assertEqual(raised.exception.messages,
                         ["legacy history URLs must be non-empty strings up "
                          "to 20 characters"])


    def test_import_success_report_names_digest_and_counts(self):
        out = self.run_import_command().rstrip("\n")
        record = models.ImportRecord.objects.get(user=self.user)
        counts = record.manifest["counts"]
        # head and tail exact; result= must be followed by the result counts
        # repr (an appended x after any constant breaks head, tail, or brace)
        head, sep, tail = out.partition(" result=")
        self.assertEqual(head,
                         f"imported: digest={record.input_digest[:16]} "
                         f"counts={counts}")
        self.assertTrue(sep, out)
        self.assertTrue(tail.startswith("{"), tail)
        self.assertTrue(tail.endswith(
            f" into personal collection {self.personal.id} "
            "(interpret_cmd recorded, not activated)"), tail)


class MediaParityTests(MigrationMixin, TestCase):
    """The dry run and the real import must report the same media set for
    every reference shape: dict specs, padded paths, backslash paths."""

    def assert_parity(self, extra):
        items = [{"url": "https://parity.example/1", **extra}]
        dry = self.direct_import(items=items, dry_run=True)["manifest"]
        real = self.direct_import(items=items)["manifest"]
        self.assertEqual(dry["media_files"], real["media_files"])
        self.assertEqual(dry["missing_media"], real["missing_media"])
        return dry

    def test_dict_path_reference_matches_real_import(self):
        manifest = self.assert_parity({"cache": {"path": CACHE_NAME}})
        self.assertEqual(list(manifest["media_files"]), [CACHE_NAME])
        self.assertEqual(manifest["counts"]["missing_media"], 0)

    def test_padded_path_matches_real_import(self):
        manifest = self.assert_parity({"cache": CACHE_NAME + " "})
        self.assertEqual(list(manifest["media_files"]), [CACHE_NAME])
        self.assertEqual(manifest["counts"]["missing_media"], 0)

    def test_backslash_path_matches_real_import(self):
        manifest = self.assert_parity({"cache": CACHE_NAME.replace("/", "\\")})
        self.assertEqual(list(manifest["media_files"]), [CACHE_NAME])
        self.assertEqual(manifest["counts"]["missing_media"], 0)

    def test_missing_padded_reference_is_missing_in_both(self):
        manifest = self.assert_parity({"cache": "cache/gone.html "})
        self.assertEqual(manifest["missing_media"], ["cache/gone.html"])
        self.assertEqual(manifest["counts"]["media_files"], 0)


class ImportTests(MigrationMixin, TestCase):
    def test_import_creates_scoped_entries_assets_jobs(self):
        other = models.User.objects.create_user(username="m2", email="m2@example.com")
        other_personal = services.personal_collection(other)
        self.run_import_command()
        record = models.ImportRecord.objects.get(user=self.user)
        manifest = record.manifest
        self.assertEqual(manifest["legacy_settings"],
                         {"interpret_cmd": "omp -p --model old", "activated": False})
        self.assertEqual(manifest["counts"]["links"], 2)
        self.assertEqual(models.Entry.objects.filter(
            collection=self.personal, kind="link").count(), 2)
        self.assertEqual(models.Entry.objects.filter(
            collection=self.personal, kind="prompt").count(), 1)
        self.assertEqual(models.Entry.objects.filter(
            collection=other_personal).count(), 0, "import leaked to another account")

        done = models.Job.objects.get(url="https://github.com/a/b")
        self.assertEqual(done.state, "done")
        self.assertEqual(done.interpretation, "complete")
        self.assertEqual(done.findings["categories"], ["ml"])
        queued = models.Job.objects.get(url="https://example.com/pending")
        self.assertEqual(queued.state, "queued")
        self.assertEqual(queued.interpretation, "pending")

        asset = models.Asset.objects.get(job=done)
        published = Path(self.tmp) / asset.path
        self.assertEqual(published.read_bytes(), CACHE_BYTES, "asset bytes changed")
        self.assertTrue(str(asset.path).startswith("assets/"))

        contribution = models.Contribution.objects.get(
            entry__key="https://github.com/a/b", user=self.user,
            origin="legacy-import")
        self.assertEqual(contribution.data["install"], "pip install x")
        self.assertEqual(contribution.data["cat"], "ml")
        entries = (services.serialize_entry(entry, self.user)
                   for entry in models.Entry.objects.filter(collection=self.personal))
        statuses = {item["title"]: item["interpreted"] for item in entries}
        self.assertEqual(statuses, {"Repo A": True, "P": False, "Prompt title": True})

    def test_repeat_import_unchanged(self):
        self.run_import_command()
        entries_before = models.Entry.objects.count()
        second = self.run_import_command()
        self.assertIn("unchanged", second)
        self.assertEqual(models.ImportRecord.objects.filter(user=self.user).count(), 1)
        self.assertEqual(models.Entry.objects.count(), entries_before)

    def test_changed_digest_keeps_first_legacy_contributions(self):
        plain = {"url": "https://example.com/plain", "title": "Original",
                 "desc": "original description", "interpreted": "2024-02-01"}
        media = {**_interpreted_item("https://example.com/media"),
                 "desc": "original media description"}
        prompt = {"text": "Preserve this prompt.", "title": "Original prompt"}
        first = self.direct_import(
            items=[plain, media], prompts=[prompt], seen={}, removed={})
        legacy = models.Contribution.objects.filter(
            user=self.user, origin="legacy-import").order_by("entry__key")
        fields = ("id", "entry_id", "capture_id", "job_id", "data", "created_at")
        originals = list(legacy.values(*fields))
        self.assertEqual(len(originals), 3)
        media_entry = models.Entry.objects.get(collection=self.personal, key=media["url"])
        original_capture = models.Contribution.objects.get(
            entry=media_entry, user=self.user, origin="capture")
        self.assertEqual(original_capture.data["findings"]["summary"], media["desc"])
        self.assertTrue(models.Asset.objects.filter(job=original_capture.job).exists())

        changed_media = {**media, "desc": "new media description"}
        second = self.direct_import(
            items=[{**plain, "title": "Changed", "desc": "new description"}, changed_media],
            prompts=[{**prompt, "title": "Changed prompt"}], seen={}, removed={})

        self.assertTrue(second["created"])
        self.assertNotEqual(first["digest"], second["digest"])
        self.assertEqual(list(legacy.values(*fields)), originals)
        self.assertEqual(models.ImportRecord.objects.filter(user=self.user).count(), 2)
        current_capture = models.Contribution.objects.get(
            entry=media_entry, user=self.user, origin="capture")
        self.assertEqual(current_capture.pk, original_capture.pk)
        self.assertNotEqual(current_capture.job_id, original_capture.job_id)
        self.assertEqual(current_capture.data["findings"]["summary"], changed_media["desc"])
        self.assertTrue(models.Asset.objects.filter(job=current_capture.job).exists())

    def test_final_checkpoint_failure_rolls_back_all_import_rows(self):
        record = models.ImportRecord.objects.create(
            user=self.user, input_digest=uuid.uuid4().hex,
            manifest={"status": models.ImportRecord.Status.PENDING})
        real_update = models.ImportRecord.update_manifest

        def fail_final_checkpoint(current, updates):
            if updates.get("status") == models.ImportRecord.Status.DONE:
                self.assertEqual(models.Capture.objects.count(), 1)
                self.assertEqual(models.Entry.objects.count(), 2)
                self.assertEqual(models.Job.objects.count(), 1)
                self.assertEqual(models.Asset.objects.count(), 1)
                self.assertEqual(models.Contribution.objects.filter(
                    origin="legacy-import").count(), 2)
                self.assertEqual(models.Contribution.objects.filter(
                    origin="capture").count(), 1)
                self.assertTrue(models.History.objects.filter(
                    kind=models.History.Kind.ALIAS).exists())
                self.assertTrue(models.History.objects.filter(
                    kind=models.History.Kind.REMOVED).exists())
                raise RuntimeError("final checkpoint failed")
            return real_update(current, updates)

        with mock.patch.object(models.ImportRecord, "update_manifest",
                               autospec=True, side_effect=fail_final_checkpoint), \
                self.assertRaisesMessage(RuntimeError, "final checkpoint failed"):
            self.direct_import(
                items=[_interpreted_item("https://example.com/rollback")],
                prompts=[{"text": "Rollback this prompt."}], record=record,
                seen={"https://seen.example/rollback/?utm_source=old": "2024-01-01"},
                removed={"https://removed.example/rollback": "2024-01-01"})

        for model in (models.Capture, models.Entry, models.Job, models.Asset,
                      models.Contribution, models.History):
            with self.subTest(model=model.__name__):
                self.assertFalse(model.objects.exists())
        record.refresh_from_db()
        self.assertEqual(record.manifest["status"], models.ImportRecord.Status.PENDING)
        self.assertNotIn("result", record.manifest)
        self.assertEqual(models.ImportRecord.objects.count(), 1)

    def test_tombstones_not_imported(self):
        self.run_import_command()
        self.assertFalse(models.Entry.objects.filter(
            collection=self.personal, key="https://removed.example/x").exists())

    def test_import_history_is_scoped_alias_aware_and_idempotent(self):
        seen_alias = "https://seen.example/1/?utm_source=legacy#old"
        removed_alias = "https://removed.example/x/?utm_source=legacy#old"
        args = {
            "items": [{"url": removed_alias}],
            "prompts": [],
            "seen": {seen_alias: "2024-01-01"},
            "removed": {removed_alias: "2024-01-05"},
        }
        self.direct_import(**args)
        history = models.History.objects.filter(user=self.user)
        self.assertTrue(history.filter(
            collection=self.personal, kind=models.History.Kind.SEEN,
            url="https://seen.example/1").exists())
        self.assertTrue(history.filter(
            collection=self.personal, kind=models.History.Kind.SEEN,
            url=seen_alias).exists())
        self.assertTrue(history.filter(
            collection=self.personal, kind=models.History.Kind.ALIAS,
            url=seen_alias, target_url="https://seen.example/1").exists())
        manifest = models.ImportRecord.objects.get(user=self.user).manifest
        self.assertEqual(manifest["seen"], args["seen"])
        self.assertEqual(manifest["counts"]["seen"], 1)
        self.assertTrue(history.filter(
            collection=self.personal, kind=models.History.Kind.REMOVED,
            url="https://removed.example/x").exists())
        self.assertTrue(history.filter(
            collection=self.personal, kind=models.History.Kind.REMOVED,
            url=removed_alias).exists())
        self.assertTrue(history.filter(
            collection=self.personal, kind=models.History.Kind.ALIAS,
            url=removed_alias, target_url="https://removed.example/x").exists())
        self.assertFalse(models.Entry.objects.filter(
            collection=self.personal, key="https://removed.example/x").exists())
        other = models.User.objects.create_user(username="history-other",
                                                email="history-other@example.com")
        self.assertFalse(models.History.objects.filter(
            collection=services.personal_collection(other)).exists())
        count = history.count()
        self.direct_import(**args)
        self.assertEqual(history.count(), count)

        self.direct_import(items=[{"url": "https://removed.example/x"}],
                           prompts=[], seen={}, removed={})
        self.assertFalse(models.Entry.objects.filter(
            collection=self.personal, key="https://removed.example/x").exists())

    def test_legacy_github_tombstones_match_case_preserved_paths(self):
        other = models.User.objects.create_user(
            username="legacy-tombstone-other", email="legacy-tombstone@example.com")
        other_collection = services.personal_collection(other)
        urls = (
            ("github.com", "/owner/repo/blob/Release/ReadMe.MD",
             "/owner/repo/blob/release/readme.md"),
            ("gist.github.com", "/owner/0123456789abcdef/raw/Release/ReadMe.MD",
             "/owner/0123456789abcdef/raw/release/readme.md"),
        )
        for host, path, legacy_path in urls:
            with self.subTest(host=host):
                raw_url = (
                    f"https://{host.upper()}{path}?ref=Release"
                    "&utm_source=legacy#Install")
                key = publication.link_key(raw_url)
                self.assertEqual(key, f"https://{host}{path}?ref=Release")
                models.History.objects.create(
                    collection=self.personal, user=self.user,
                    kind=models.History.Kind.REMOVED,
                    url=f"https://{host}{legacy_path}?ref=Release")

                self.assertTrue(publication.tombstoned(
                    self.personal.id, self.user.id, raw_url, key))
                self.assertFalse(publication.tombstoned(
                    self.personal.id, other.id, raw_url, key))
                self.assertFalse(publication.tombstoned(
                    other_collection.id, self.user.id, raw_url, key))

        self.assertEqual(models.History.objects.filter(
            collection=self.personal, user=self.user,
            kind=models.History.Kind.REMOVED).count(), len(urls))

    def test_tombstoned_without_keys_is_false(self):
        self.assertFalse(publication.tombstoned(self.personal.id, self.user.id))

    def test_prompt_entry_reuses_exact_legacy_16_character_key(self):
        text = "An unchanged legacy prompt."
        legacy_key = "b45378c3b041e795"
        self.assertEqual(publication.prompt_key(text), legacy_key)
        legacy_entry = models.Entry.objects.create(
            collection=self.personal, kind=models.Entry.Kind.PROMPT, key=legacy_key)

        self.assertEqual(
            publication.prompt_entry(self.personal, self.user, text), legacy_entry)
        self.assertEqual(models.Entry.objects.filter(
            collection=self.personal, kind=models.Entry.Kind.PROMPT).count(), 1)

    def test_removed_alias_blocks_canonical_and_alias_urls(self):
        alias = "https://short.example/item"
        target = "https://target.example/item"
        models.History.objects.create(
            collection=self.personal, user=self.user,
            kind=models.History.Kind.ALIAS, url=alias, target_url=target)
        models.History.objects.create(
            collection=self.personal, user=self.user,
            kind=models.History.Kind.REMOVED, url=alias)
        self.assertTrue(publication.tombstoned(
            self.personal.id, self.user.id, target))

        alias2 = "https://short.example/other"
        target2 = "https://target.example/other"
        models.History.objects.create(
            collection=self.personal, user=self.user,
            kind=models.History.Kind.ALIAS, url=alias2, target_url=target2)
        models.History.objects.create(
            collection=self.personal, user=self.user,
            kind=models.History.Kind.REMOVED, url=target2)
        self.assertTrue(publication.tombstoned(
            self.personal.id, self.user.id, alias2))

    def test_batched_tombstones_keep_exact_two_stage_alias_groups(self):
        def url(name):
            return f"https://aliases.example/{name}"

        edges = (("a", "b"), ("c", "d"), ("e", "f"), ("g", "f"),
                 ("h", "i"), ("i", "j"), ("k", "l"), ("m", "k"))
        rows = [models.History(
            collection=self.personal, user=self.user, kind=models.History.Kind.ALIAS,
            url=url(source), target_url=url(target)) for source, target in edges]
        rows.extend(models.History(
            collection=self.personal, user=self.user, kind=models.History.Kind.REMOVED,
            url=url(name)) for name in ("b", "c", "g", "j", "m"))
        models.History.objects.bulk_create(rows)
        groups = [[], [url("a")], [url("d")], [url("e")],
                  [url("h")], [url("i")], [url("l")], [url("k")],
                  [url("h"), url("i")], ["", None], [url("untouched")]]
        self.assertEqual(
            publication.tombstoned_many(self.personal.id, self.user.id, groups),
            [False, True, True, True, False, True, False, True, True, False, False])
        self.assertEqual(
            publication.tombstoned_many(self.personal.id, self.user.id, []), [])

    def test_batched_tombstones_preserve_legacy_github_identities_and_scope(self):
        other = models.User.objects.create_user(
            username="batch-other", email="batch-other@example.com")
        elsewhere = services.personal_collection(other)
        urls = [
            "https://GITHUB.COM/Owner/Repo/blob/Release/ReadMe.MD?ref=Release&utm_source=old#Install",
            "https://GIST.GITHUB.COM/Owner/0123456789abcdef/raw/Release/ReadMe.MD",
        ]
        rows = []
        for raw in urls:
            legacy = publication.legacy_link_key(raw)
            rows.append(models.History(
                collection=self.personal, user=self.user,
                kind=models.History.Kind.REMOVED, url=legacy))
        alias_url = "https://github.com/owner/repo/blob/Branch/Other.MD"
        rows.extend([
            models.History(
                collection=self.personal, user=self.user, kind=models.History.Kind.ALIAS,
                url=publication.legacy_link_key(alias_url),
                target_url="https://removed.example/legacy-target"),
            models.History(
                collection=self.personal, user=self.user, kind=models.History.Kind.REMOVED,
                url="https://removed.example/legacy-target"),
            models.History(
                collection=self.personal, user=other, kind=models.History.Kind.REMOVED,
                url="https://scope.example/other-user"),
            models.History(
                collection=elsewhere, user=self.user, kind=models.History.Kind.REMOVED,
                url="https://scope.example/other-collection"),
            models.History(
                collection=self.personal, user=other, kind=models.History.Kind.ALIAS,
                url="https://scope.example/other-user-alias",
                target_url="https://removed.example/legacy-target"),
            models.History(
                collection=elsewhere, user=self.user, kind=models.History.Kind.ALIAS,
                url="https://scope.example/other-collection-alias",
                target_url="https://removed.example/legacy-target"),
        ])
        models.History.objects.bulk_create(rows)
        groups = [[url] for url in urls + [
            alias_url, "https://scope.example/other-user",
            "https://scope.example/other-collection",
            "https://scope.example/other-user-alias",
            "https://scope.example/other-collection-alias"]]
        self.assertEqual(
            publication.tombstoned_many(self.personal.id, self.user.id, groups),
            [True, True, True, False, False, False, False])
        self.assertEqual(
            publication.tombstoned_many(elsewhere.id, other.id, groups),
            [False] * len(groups))

    def test_batched_tombstones_match_seeded_two_stage_reference(self):
        seed = 188
        rng = random.Random(seed)
        urls = [f"https://property.example/{i}" for i in range(40)]
        edges = [(source, rng.choice(urls)) for source in urls[:30]]
        removed = set(rng.sample(urls, 12))
        rows = [models.History(
            collection=self.personal, user=self.user, kind=models.History.Kind.ALIAS,
            url=source, target_url=target) for source, target in edges]
        rows.extend(models.History(
            collection=self.personal, user=self.user, kind=models.History.Kind.REMOVED,
            url=url) for url in removed)
        models.History.objects.bulk_create(rows)
        groups = [rng.sample(urls, rng.randrange(4)) for _ in range(150)]
        expected = []
        for group in groups:
            initial = set(group)
            forward = initial | {target for source, target in edges if source in initial}
            reverse = forward | {source for source, target in edges if target in forward}
            expected.append(bool(reverse & removed))
        self.assertEqual(
            publication.tombstoned_many(self.personal.id, self.user.id, groups),
            expected, f"seed={seed}")

    def test_batched_tombstones_preserve_results_across_large_groups(self):
        rows = []
        groups = [[]]
        expected = [False]
        for i in range(503):
            key = f"https://chunks.example/key/{i}"
            target = f"https://chunks.example/target/{i}"
            reverse = f"https://chunks.example/reverse/{i}"
            rows.extend([
                models.History(
                    collection=self.personal, user=self.user, kind=models.History.Kind.ALIAS,
                    url=key, target_url=target),
                models.History(
                    collection=self.personal, user=self.user, kind=models.History.Kind.ALIAS,
                    url=reverse, target_url=target),
            ])
            if i % 3 != 2:
                rows.append(models.History(
                    collection=self.personal, user=self.user, kind=models.History.Kind.REMOVED,
                    url=target if i % 3 == 0 else reverse))
            groups.append([key])
            expected.append(i % 3 != 2)
        groups.append([])
        expected.append(False)
        models.History.objects.bulk_create(rows)
        self.assertEqual(
            publication.tombstoned_many(self.personal.id, self.user.id, groups), expected)

    def test_conflicting_request_id_rejected(self):
        crid = str(uuid.uuid4())
        self.direct_import(items=[{"url": "https://example.com/a"}],
                           prompts=[], client_request_id=crid)
        with self.assertRaises(ValidationError):
            self.direct_import(items=[{"url": "https://example.com/b"}],
                               prompts=[], client_request_id=crid)

    def test_import_rejects_server_paths_outside_cache(self):
        secret = self.tmp / "secret_key"
        secret.write_bytes(b"private server bytes")
        for cache in ({"path": str(secret)}, str(secret), "../secret_key", r"C:\data\secret_key"):
            with self.subTest(cache=cache), self.assertRaises(ValidationError):
                self.direct_import(items=[{"url": "https://example.com/private",
                                           "error": "offline", "cache": cache}], prompts=[])
        self.assertEqual(secret.read_bytes(), b"private server bytes")
        self.assertFalse(models.Asset.objects.exists())

    def test_imported_media_never_overwrites_another_accounts_asset(self):
        retained = []
        with override_settings(DATA_DIR=str(self.tmp)):
            for i, color in enumerate(("red", "green", "blue")):
                user = models.User.objects.create_user(username=f"image-{i}", email=f"image-{i}@example.com")
                data = io.BytesIO()
                Image.new("RGB", (4, 4), color).save(data, "PNG")
                imports.import_items(user=user, collection_id=None, items=[{
                    "url": "https://example.com/shared-url",
                    "images": [{"b64": base64.b64encode(data.getvalue()).decode()}],
                }])
                asset = models.Asset.objects.get(collection=services.personal_collection(user))
                retained.append((self.tmp / asset.path, data.getvalue()))
                for path, expected in retained:
                    self.assertEqual(path.read_bytes(), expected)

    def test_cli_migration_ignores_shared_default_collection(self):
        shared = models.Collection.objects.create(name="Shared", kind="shared", owner=self.user)
        self.user.default_collection = shared
        self.user.save()
        self.run_import_command()
        self.assertFalse(models.Entry.objects.filter(collection=shared).exists())
        self.assertTrue(models.Entry.objects.filter(collection=self.personal).exists())

    def test_pending_lists_queued_job(self):
        self.run_import_command()
        out = io.StringIO()
        with override_settings(DATA_DIR=str(self.tmp)):
            call_command("pending", "--user", "m1@example.com", stdout=out)
        self.assertIn("queued", out.getvalue())
        self.assertIn("https://example.com/pending", out.getvalue())

    def test_pending_prints_control_bytes_stripped(self):
        # Pre-fix rows can hold terminal escapes (an OSC 52 clipboard
        # write) in job.url or the error: pending strips control bytes so
        # stdout can never rewrite the operator terminal or clipboard.
        self.run_import_command()
        job = models.Job.objects.exclude(state="done").first()
        self.assertIsNotNone(job)
        job.url = "https://example.invalid/\x1b]52;c;SGVsbG8=\x07"
        job.error = "boom \x1b]52;c;R2VpbA=\x07 done"
        job.save(update_fields=["url", "error"])
        out = io.StringIO()
        with override_settings(DATA_DIR=str(self.tmp)):
            call_command("pending", "--user", "m1@example.com", stdout=out)
        value = out.getvalue()
        for byte in ("\x1b", "\x07", "\x9b"):
            self.assertNotIn(byte, value)
        self.assertIn("https://example.invalid/]52;c;SGVsbG8=", value)
        self.assertIn("error: boom ]52;c;R2VpbA= done", value)

    def test_pending_requeued_import_prints_no_error_text(self):
        # A re-uploaded file requeues an errored record:
        # requeue_errored_import writes manifest["error"] = None, so the
        # get('error', '') default never applies. pending must not print
        # the literal "None" for the healthy record.
        staging_rel = "staging/requeued.json"
        record = models.ImportRecord.objects.create(
            user=self.user, input_digest=uuid.uuid4().hex,
            manifest={"status": "error", "error": "boom",
                      "staging": staging_rel,
                      "collection_id": str(self.personal.id)})
        old = services.requeue_errored_import(record, staging_rel)
        self.assertEqual(old, staging_rel)
        record.refresh_from_db()
        self.assertEqual(record.manifest["status"], "pending")
        self.assertIsNone(record.manifest["error"])
        out = io.StringIO()
        with override_settings(DATA_DIR=str(self.tmp)):
            call_command("pending", "--user", "m1@example.com", stdout=out)
        value = out.getvalue()
        self.assertNotIn("None", value)
        self.assertIn("status=pending", value)

    def test_staged_legacy_record_imports_with_missing_media_recorded(self):
        # The browser-upload path: a legacy library.json staged under DATA_DIR
        # and drained through run_staged_import, with no import-cache present.
        staging_rel = "staging/legacy-library.json"
        with override_settings(DATA_DIR=str(self.tmp)):
            (Path(self.tmp) / "staging").mkdir(parents=True, exist_ok=True)
            (Path(self.tmp) / staging_rel).write_bytes(self.input_bytes)
            record = models.ImportRecord.objects.create(
                user=self.user, input_digest=uuid.uuid4().hex,
                manifest={"status": "pending", "format": "legacy",
                          "staging": staging_rel,
                          "collection_id": str(self.personal.id)})
            with mock.patch("clipshelf.acquisition.acquire",
                            side_effect=fake_acquire):
                result = imports.run_staged_import(record)
        record.refresh_from_db()
        self.assertEqual(record.manifest["status"], "done")
        self.assertEqual(record.manifest["result"]["counts"], result["counts"])
        # The cache/ page reference cannot be resolved (no import-cache dir):
        # reported honestly, not fatal.
        self.assertEqual(result["manifest"]["missing_media"], [CACHE_NAME])
        self.assertTrue(models.Entry.objects.filter(
            collection=self.personal, kind="link",
            key="https://github.com/a/b").exists())
        self.assertEqual(models.Entry.objects.filter(
            collection=self.personal, kind="prompt").count(), 1)
        self.assertFalse(models.Entry.objects.filter(
            key="https://removed.example/x").exists())
        self.assertEqual(
            {c.origin for c in models.Contribution.objects.filter(
                entry__collection=self.personal)},
            {"legacy-import"})

    def test_member_upload_replays_cli_import_without_cache_read(self):
        # CLIP-342 send-back: the same account's upload of a library the
        # CLI already imported must replay (created False) with the
        # destination guard intact, and the member's digest must not read
        # the shared import-cache. A payload without cache-shaped media
        # references cannot depend on the directory.
        library = library_dict()
        del library["links"]["https://github.com/a/b"]["cache"]
        self.library = library
        input_bytes = self.write_library()
        shared = Path(self.tmp) / "import-cache"
        shared.mkdir()
        (shared / Path(CACHE_NAME).name).write_bytes(b"<html>decoy</html>")
        staging_rel = "staging/legacy-library.json"
        with override_settings(DATA_DIR=str(self.tmp)):
            (Path(self.tmp) / "staging").mkdir(parents=True, exist_ok=True)
            (Path(self.tmp) / staging_rel).write_bytes(input_bytes)
            out = io.StringIO()
            with mock.patch("clipshelf.acquisition.acquire",
                            side_effect=fake_acquire):
                call_command("import_library", "--user", "m1@example.com",
                             "--input", str(self.library_path),
                             "--cache", str(shared), stdout=out)
                self.assertIn("imported:", out.getvalue())
                record = models.ImportRecord.objects.create(
                    user=self.user, input_digest=uuid.uuid4().hex,
                    manifest={"status": "pending", "format": "legacy",
                              "staging": staging_rel,
                              "collection_id": str(self.personal.id)})
                result = imports.run_staged_import(record)
        self.assertFalse(result["created"],
                         "member upload must replay the CLI import")
        cli_record = models.ImportRecord.objects.get(
            user=self.user, input_digest=result["digest"])
        self.assertEqual(cli_record.input_digest, result["digest"])
        # The destination guard survived the digest parity: the same bytes
        # into another collection raise the replay conflict instead of
        # importing again.
        other = models.Collection.objects.create(
            name="Other", kind="shared", owner=self.user)
        record2 = models.ImportRecord.objects.create(
            user=self.user, input_digest=uuid.uuid4().hex,
            manifest={"status": "pending", "format": "legacy",
                      "staging": staging_rel,
                      "collection_id": str(other.id)})
        with override_settings(DATA_DIR=str(self.tmp)):
            with self.assertRaises(ValidationError) as raised:
                imports.run_staged_import(record2)
        self.assertEqual(raised.exception.code, "conflict")
        self.assertFalse(models.Entry.objects.filter(collection=other).exists())

    def test_member_import_digest_ignores_import_cache(self):
        # CLIP-342: the digest domain a member's staged import enters must
        # not read the shared import-cache. The same payload digests
        # identically with the referenced file absent, present, or present
        # with different contents; run_staged_import passes the directory
        # state's own cache_dir value, so the tail matches a CLI import of
        # the same directory without reading it.
        items = [{"url": u, **e} for u, e in library_dict()["links"].items()
                 if "cache" in e]
        digests = []
        shared = Path(self.tmp) / "import-cache"
        cache_page = shared / Path(CACHE_NAME).name
        for state in ("absent", "present", "changed"):
            if state == "present":
                shared.mkdir()
                cache_page.write_bytes(CACHE_BYTES)
            elif state == "changed":
                cache_page.write_bytes(b"<html>other page</html>")
            with override_settings(DATA_DIR=str(self.tmp)):
                digests.append(imports._input_digest(
                    items, [], {}, {}, str(shared), resolve_cache=False))
        self.assertEqual(digests[0], digests[1])
        self.assertEqual(digests[0], digests[2])

    def test_admin_staged_import_digest_tracks_cache_contents(self):
        # CLIP-342 send-back: the admin's digest is pinned through staged
        # imports on the worker entry, not through a unit call with the
        # flag: changed cache contents must change the digest, so a repeat
        # is a new identity that re-copies the file, and the same contents
        # replay the prior import.
        self.user.is_app_admin = True
        self.user.save(update_fields=["is_app_admin"])
        shared = Path(self.tmp) / "import-cache"
        shared.mkdir()
        cache_page = shared / Path(CACHE_NAME).name
        cache_page.write_bytes(CACHE_BYTES)
        staging_rel = "staging/legacy-library.json"
        with override_settings(DATA_DIR=str(self.tmp)):
            (Path(self.tmp) / "staging").mkdir(parents=True, exist_ok=True)
            (Path(self.tmp) / staging_rel).write_bytes(self.input_bytes)
            args = imports.legacy_payload(json.loads(self.input_bytes))
            cli = imports.import_items(
                user=self.user, collection_id=self.personal.id,
                items=args["items"], prompts=args["prompts"],
                seen=args["seen"], removed=args["removed"],
                cache_dir=str(shared), origin="legacy-import")
            self.assertTrue(cli["created"])

            def staged_upload():
                record = models.ImportRecord.objects.create(
                    user=self.user, input_digest=uuid.uuid4().hex,
                    manifest={"status": "pending", "format": "legacy",
                              "staging": staging_rel,
                              "collection_id": str(self.personal.id)})
                with mock.patch("clipshelf.acquisition.acquire",
                                side_effect=fake_acquire):
                    return imports.run_staged_import(record)

            replay = staged_upload()
            self.assertFalse(replay["created"],
                             "admin staged import must replay the CLI import")
            cache_page.write_bytes(b"<html>other page</html>")
            changed = staged_upload()
            self.assertTrue(changed["created"],
                            "changed cache contents must not replay")
            self.assertNotEqual(replay["digest"], changed["digest"])
        self.assertEqual(models.Asset.objects.count(), 2,
                         "the changed import must re-copy the cache file")

    def test_member_upload_replays_cacheless_cli_import_when_dir_absent(self):
        # CLIP-342 send-back, blocker: with the shared directory absent, a
        # CLI import with --cache '' and a member's legacy upload hash the
        # same domain (the "-" tail, unresolved markers). The upload must
        # still replay, and a different destination must still conflict
        # instead of importing again.
        staging_rel = "staging/legacy-library.json"
        with override_settings(DATA_DIR=str(self.tmp)):
            out = io.StringIO()
            call_command("import_library", "--user", "m1@example.com",
                         "--input", str(self.library_path),
                         "--cache", "", stdout=out)
            self.assertIn("imported:", out.getvalue())
            (Path(self.tmp) / "staging").mkdir(parents=True, exist_ok=True)
            (Path(self.tmp) / staging_rel).write_bytes(self.input_bytes)
            record = models.ImportRecord.objects.create(
                user=self.user, input_digest=uuid.uuid4().hex,
                manifest={"status": "pending", "format": "legacy",
                          "staging": staging_rel,
                          "collection_id": str(self.personal.id)})
            with mock.patch("clipshelf.acquisition.acquire",
                            side_effect=fake_acquire):
                result = imports.run_staged_import(record)
            self.assertFalse(result["created"],
                             "member upload must replay the cacheless CLI import")
            other = models.Collection.objects.create(
                name="Other", kind="shared", owner=self.user)
            record2 = models.ImportRecord.objects.create(
                user=self.user, input_digest=uuid.uuid4().hex,
                manifest={"status": "pending", "format": "legacy",
                          "staging": staging_rel,
                          "collection_id": str(other.id)})
            with self.assertRaises(ValidationError) as raised:
                imports.run_staged_import(record2)
            self.assertEqual(raised.exception.code, "conflict")
        self.assertFalse(models.Entry.objects.filter(collection=other).exists())

    def test_member_upload_digest_ignores_cache_file_across_states(self):
        # CLIP-342 send-back, blocker: the member's digest must not follow
        # the referenced cache file. A CLI baseline imported while the file
        # was absent pins the domain; the member's uploads replay it with
        # the file absent, present, and present with different contents.
        # Wired through run_staged_import, not a unit call with the flag.
        staging_rel = "staging/legacy-library.json"
        shared = Path(self.tmp) / "import-cache"
        cache_page = shared / Path(CACHE_NAME).name
        created = []
        for state in ("absent", "present", "changed"):
            # The shared directory exists throughout (the operator copied
            # it); the referenced file is what varies.
            shared.mkdir(exist_ok=True)
            if state == "present":
                cache_page.write_bytes(CACHE_BYTES)
            elif state == "changed":
                cache_page.write_bytes(b"<html>other page</html>")
            with override_settings(DATA_DIR=str(self.tmp)):
                if state == "absent":
                    out = io.StringIO()
                    call_command("import_library", "--user", "m1@example.com",
                                 "--input", str(self.library_path),
                                 "--cache", str(shared), stdout=out)
                    self.assertIn("imported:", out.getvalue())
                (Path(self.tmp) / "staging").mkdir(parents=True, exist_ok=True)
                (Path(self.tmp) / staging_rel).write_bytes(self.input_bytes)
                record = models.ImportRecord.objects.create(
                    user=self.user, input_digest=uuid.uuid4().hex,
                    manifest={"status": "pending", "format": "legacy",
                              "staging": staging_rel,
                              "collection_id": str(self.personal.id)})
                with mock.patch("clipshelf.acquisition.acquire",
                                side_effect=fake_acquire):
                    result = imports.run_staged_import(record)
            created.append(result["created"])
        self.assertEqual(created, [False, False, False],
                         "member digest must not follow the cache file")

    def test_member_upload_rejects_unsafe_cache_references(self):
        # CLIP-342 send-back, blocker: the gate moves file access only.
        # Path validation runs before it, so a member's import fails on
        # drive, root and ".." references exactly like a resolving import.
        staging_rel = "staging/legacy-library.json"
        for ref in ("..\\evil.html", "C:\\evil.html", "/abs/evil.html"):
            with self.subTest(ref=ref):
                library = library_dict()
                library["links"]["https://github.com/a/b"]["cache"] = ref
                self.library = library
                input_bytes = self.write_library()
                with override_settings(DATA_DIR=str(self.tmp)):
                    (Path(self.tmp) / "staging").mkdir(parents=True, exist_ok=True)
                    (Path(self.tmp) / staging_rel).write_bytes(input_bytes)
                    record = models.ImportRecord.objects.create(
                        user=self.user, input_digest=uuid.uuid4().hex,
                        manifest={"status": "pending", "format": "legacy",
                                  "staging": staging_rel,
                                  "collection_id": str(self.personal.id)})
                    with mock.patch("clipshelf.acquisition.acquire",
                                    side_effect=fake_acquire):
                        with self.assertRaises(ValidationError):
                            imports.run_staged_import(record)
                self.assertFalse(models.Entry.objects.exists())

    def test_member_missing_media_lists_only_accepted_entries(self):
        # Refused and removed entries never reach staging: their cache
        # references appear in neither missing_media nor media_files. The
        # missing list covers accepted entries of a new import only; the
        # accepted entry's own reference is missing because a member's
        # import never resolves the shared directory.
        library = library_dict()
        library["links"]["https://removed.example/x"]["cache"] = CACHE_NAME
        library["links"]["ftp://example.com/refused"] = {
            "title": "R", "cache": CACHE_NAME}
        self.library = library
        input_bytes = self.write_library()
        shared = Path(self.tmp) / "import-cache"
        shared.mkdir()
        (shared / Path(CACHE_NAME).name).write_bytes(CACHE_BYTES)
        staging_rel = "staging/legacy-library.json"
        with override_settings(DATA_DIR=str(self.tmp)):
            (Path(self.tmp) / "staging").mkdir(parents=True, exist_ok=True)
            (Path(self.tmp) / staging_rel).write_bytes(input_bytes)
            record = models.ImportRecord.objects.create(
                user=self.user, input_digest=uuid.uuid4().hex,
                manifest={"status": "pending", "format": "legacy",
                          "staging": staging_rel,
                          "collection_id": str(self.personal.id)})
            with mock.patch("clipshelf.acquisition.acquire",
                            side_effect=fake_acquire):
                result = imports.run_staged_import(record)
        self.assertEqual(result["manifest"]["missing_media"], [CACHE_NAME])
        self.assertEqual(result["manifest"]["media_files"], {})

    def test_member_import_keeps_url_media(self):
        # The admin gate limits only the shared import-cache directory:
        # media from public URLs still imports for members, so neither the
        # hint nor the report may claim members import without media.
        buf = io.BytesIO()
        Image.new("RGB", (1, 1)).save(buf, format="PNG")
        png = buf.getvalue()
        staging_rel = "staging/legacy-library.json"
        payload = json.dumps({"links": {"https://example.com/gallery": {
            "title": "G",
            "images": [{"url": "https://img.example/1.png"}]}}}).encode()
        with override_settings(DATA_DIR=str(self.tmp)):
            (Path(self.tmp) / "staging").mkdir(parents=True, exist_ok=True)
            (Path(self.tmp) / staging_rel).write_bytes(payload)
            record = models.ImportRecord.objects.create(
                user=self.user, input_digest=uuid.uuid4().hex,
                manifest={"status": "pending", "format": "legacy",
                          "staging": staging_rel,
                          "collection_id": str(self.personal.id)})
            with mock.patch("clipshelf.network.fetch_public",
                            return_value={"body": png}):
                imports.run_staged_import(record)
        self.assertEqual(models.Asset.objects.count(), 1)

    def test_staged_legacy_import_member_cannot_resolve_import_cache(self):
        # CLIP-342: import-cache is one shared directory for the whole
        # server, so a member's staged import must not resolve media from
        # it even when the referenced file exists: the reference is
        # reported missing and nothing is copied.
        shared = Path(self.tmp) / "import-cache"
        shared.mkdir()
        (shared / Path(CACHE_NAME).name).write_bytes(CACHE_BYTES)
        staging_rel = "staging/legacy-library.json"
        with override_settings(DATA_DIR=str(self.tmp)):
            (Path(self.tmp) / "staging").mkdir(parents=True, exist_ok=True)
            (Path(self.tmp) / staging_rel).write_bytes(self.input_bytes)
            record = models.ImportRecord.objects.create(
                user=self.user, input_digest=uuid.uuid4().hex,
                manifest={"status": "pending", "format": "legacy",
                          "staging": staging_rel,
                          "collection_id": str(self.personal.id)})
            with mock.patch("clipshelf.acquisition.acquire",
                            side_effect=fake_acquire):
                result = imports.run_staged_import(record)
        self.assertEqual(result["manifest"]["missing_media"], [CACHE_NAME])
        self.assertEqual(result["manifest"]["media_files"], {})
        self.assertEqual(models.Asset.objects.count(), 0,
                         "a member's import copied shared import-cache media")
        self.assertTrue(models.Entry.objects.filter(
            collection=self.personal, kind="link",
            key="https://github.com/a/b").exists())

    def test_staged_legacy_import_resolves_import_cache_for_admin(self):
        # The app admin's own staged import keeps the operator's migration
        # flow: the shared directory resolves for is_app_admin users only.
        self.user.is_app_admin = True
        self.user.save(update_fields=["is_app_admin"])
        shared = Path(self.tmp) / "import-cache"
        shared.mkdir()
        (shared / Path(CACHE_NAME).name).write_bytes(CACHE_BYTES)
        staging_rel = "staging/legacy-library.json"
        with override_settings(DATA_DIR=str(self.tmp)):
            (Path(self.tmp) / "staging").mkdir(parents=True, exist_ok=True)
            (Path(self.tmp) / staging_rel).write_bytes(self.input_bytes)
            record = models.ImportRecord.objects.create(
                user=self.user, input_digest=uuid.uuid4().hex,
                manifest={"status": "pending", "format": "legacy",
                          "staging": staging_rel,
                          "collection_id": str(self.personal.id)})
            with mock.patch("clipshelf.acquisition.acquire",
                            side_effect=fake_acquire):
                result = imports.run_staged_import(record)
        manifest = result["manifest"]
        self.assertEqual(manifest["counts"]["media_files"], 1)
        self.assertEqual(manifest["counts"]["missing_media"], 0)
        self.assertEqual(manifest["media_files"][CACHE_NAME]["sha256"],
                         hashlib.sha256(CACHE_BYTES).hexdigest())
        self.assertEqual(models.Asset.objects.count(), 1)

    def test_staged_upload_reads_the_same_bytes_as_admission(self):
        # Admission parses the spooled bytes with json's BOM/UTF-16 sniffing;
        # the worker must use the same decoder, or a 201 upload dies in the
        # worker on its UTF-8 BOM (was read_text(encoding="utf-8")).
        staging_rel = "staging/bom-tiktok.json"
        payload = b"\xef\xbb\xbf" + json.dumps(
            [{"url": "https://example.com/bom", "desc": "clip"}]).encode()
        with override_settings(DATA_DIR=str(self.tmp)):
            (Path(self.tmp) / "staging").mkdir(parents=True, exist_ok=True)
            (Path(self.tmp) / staging_rel).write_bytes(payload)
            record = models.ImportRecord.objects.create(
                user=self.user, input_digest=uuid.uuid4().hex,
                manifest={"status": "pending", "format": "tiktok",
                          "staging": staging_rel,
                          "collection_id": str(self.personal.id)})
            with mock.patch("clipshelf.acquisition.acquire",
                            side_effect=fake_acquire):
                result = imports.run_staged_import(record)
        record.refresh_from_db()
        self.assertEqual(record.manifest["status"], "done")
        self.assertEqual(result["manifest"]["counts"]["links"], 1)

    def test_legacy_scalar_category_filters_on_api_without_assets(self):
        """A legacy item with a scalar `cat` and no cached page still lands in
        the right API category filter: regression for release e2233859, where
        the scalar was dropped and `?cat=ml` returned nothing."""
        url = "https://legacy.example/ml-note"
        result = self.direct_import(items=[{
            "url": url, "title": "ML note", "desc": "asset-free",
            "sources": ["dump.txt"], "tags": [], "found": "2024-01-01",
            "interpreted": "2024-02-01", "cat": "ml"}])
        self.assertEqual(result["manifest"]["counts"]["links"], 1)
        self.assertFalse(models.Job.objects.filter(url=url).exists(),
                         "asset-free item must not enqueue a job")
        entry = models.Entry.objects.get(collection=self.personal, key=url)

        client = Client()
        EmailAddress.objects.create(
            user=self.user, email=self.user.email, verified=True, primary=True)
        client.force_login(self.user)
        response = client.get("/api/entries", {"cat": "ml"})
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["count"], 1)
        self.assertEqual([item["id"] for item in payload["entries"]], [str(entry.id)])
        self.assertEqual(payload["entries"][0]["title"], "ML note")
        self.assertEqual(payload["entries"][0]["cat"], ["ml"])

        contribution = models.Contribution.objects.get(
            entry=entry, origin="legacy-import")
        contribution.data["cat"] = 7
        contribution.save()
        self.assertEqual(services.serialize_entry(entry, self.user)["cat"], [])
        contribution.data["cat"] = ""
        contribution.save()
        self.assertEqual(services.serialize_entry(entry, self.user)["cat"], [])

    def test_import_calls_import_export_once_above_the_old_500_bound(self):
        """501 URL-only items must reach import_export in one call: the retired
        acquisition.IMPORT_MAX_ITEMS = 500 bound used to force a second batch
        call whose only purpose was to pass that deleted check."""
        items = [{"url": f"https://www.tiktok.com/@u/video/{i}"} for i in range(501)]
        calls = []
        real_import_export = acquisition.import_export

        def spy(items, directory, budget=None):
            calls.append(len(items))
            return real_import_export(items, directory, budget=budget)

        with override_settings(DATA_DIR=str(self.tmp)), \
                mock.patch("clipshelf.acquisition.acquire", side_effect=fake_acquire), \
                mock.patch("clipshelf.acquisition.import_export", side_effect=spy):
            result = imports.import_items(user=self.user, collection_id=None,
                                          items=items, prompts=[],
                                          cache_dir=str(self.cache_dir))
        self.assertEqual(calls, [501], "import_export must be called once")
        self.assertEqual(result["manifest"]["counts"]["links"], 501)

    def test_imported_category_labels_are_bounded(self):
        """Stored `cat` labels are replayed into later prompts, so an imported
        label must pass the same short-visible-label rule as model-named ones."""
        good = "Video generation"
        result = self.direct_import(
            items=[{"url": "https://example.com/a", "cat": "x" * 5000},
                   {"url": "https://example.com/b", "cat": good}],
            prompts=[{"text": "first prompt", "cat": "y" * 5000},
                     {"text": "second prompt", "cat": good}])
        self.assertTrue(result["created"])
        cats = {c for c in models.Contribution.objects.values_list(
                    "data__cat", flat=True)
                if isinstance(c, str) and c}
        self.assertEqual(cats, {good})
        long_findings = imports._legacy_findings(
            {"cat": "z" * 41, "desc": "d"}, "https://example.com/c")
        self.assertEqual(long_findings["categories"], [])
        self.assertTrue(any("not a short visible label" in w
                            for w in long_findings["warnings"]))
        self.assertEqual(imports._legacy_findings(
            {"cat": good}, "u")["categories"], [good])


class BackupRestoreTests(MigrationMixin, TransactionTestCase):
    def test_backup_rejects_assets_destinations_before_creating_files(self):
        data_dir = self.tmp / "backup-data"
        assets = data_dir / "assets"
        assets.mkdir(parents=True)
        rejected = []
        with override_settings(DATA_DIR=str(data_dir)):
            for destination in (assets, assets / "nested"):
                with mock.patch.object(BackupCommand, "_snapshot") as snapshot:
                    try:
                        call_command("backup", "--output", str(destination),
                                     stdout=io.StringIO())
                    except CommandError:
                        rejected.append(True)
                    else:
                        rejected.append(False)
                    snapshot.assert_not_called()

        self.assertEqual(rejected, [True, True])
        self.assertEqual(list(assets.iterdir()), [])
        self.assertFalse((data_dir / "data.lock").exists())

    def test_backup_rejects_existing_empty_destination(self):
        data_dir = self.tmp / "backup-data"
        data_dir.mkdir()
        target = self.tmp / "empty-backup"
        target.mkdir()
        with override_settings(DATA_DIR=str(data_dir)), \
                mock.patch.object(BackupCommand, "_snapshot") as snapshot:
            with self.assertRaises(CommandError):
                call_command("backup", "--output", str(target), stdout=io.StringIO())
            snapshot.assert_not_called()
        self.assertEqual(list(target.iterdir()), [])
        self.assertFalse((data_dir / "data.lock").exists())

    def _backup_spying_secrets_writes(self, fail):
        """Run a real backup; record the SECRETS.json fd mode at each write, optionally crash."""
        data_dir = self.tmp / "backup-data"
        data_dir.mkdir()
        target = self.tmp / "secret-backup"
        modes = []
        real_fdopen = os.fdopen

        def fdopen(fd, *args, **kwargs):
            fh = real_fdopen(fd, *args, **kwargs)
            real_write = fh.write

            def write(text):
                modes.append(stat.S_IMODE(os.fstat(fd).st_mode))
                if fail:
                    raise OSError("simulated crash during secrets write")
                return real_write(text)

            fh.write = write
            return fh

        old_umask = os.umask(0o022)  # the common default that made the old file 0644
        try:
            with override_settings(DATA_DIR=str(data_dir), SECRET_KEY="backup-secret-key",
                                   EMAIL_HOST_PASSWORD="smtp-password"), \
                    mock.patch("os.fdopen", side_effect=fdopen):
                call_command("backup", "--output", str(target), stdout=io.StringIO())
        finally:
            os.umask(old_umask)
        return target / "SECRETS.json", modes

    @unittest.skipUnless(os.name == "posix", "POSIX permission bits")
    def test_backup_secrets_are_private_at_first_write(self):
        secrets_path, modes = self._backup_spying_secrets_writes(fail=False)
        self.assertEqual(modes, [0o600], "SECRETS.json was readable by others while written")
        self.assertEqual(stat.S_IMODE(secrets_path.stat().st_mode), 0o600)
        self.assertEqual(json.loads(secrets_path.read_text(encoding="utf-8")),
                         {"SECRET_KEY": "backup-secret-key",
                          "EMAIL_HOST_PASSWORD": "smtp-password"})

    @unittest.skipUnless(os.name == "posix", "POSIX permission bits")
    def test_backup_secrets_stay_private_after_failed_write(self):
        with self.assertRaisesMessage(OSError, "simulated crash"):
            self._backup_spying_secrets_writes(fail=True)
        secrets_path = self.tmp / "secret-backup" / "SECRETS.json"
        self.assertEqual(stat.S_IMODE(secrets_path.stat().st_mode), 0o600,
                         "a crashed backup left SECRETS.json readable by others")
        self.assertNotIn("smtp-password", secrets_path.read_text(encoding="utf-8"))

    def test_backup_manifest_records_exact_config_and_database(self):
        data_dir = self.tmp / "backup-data"
        data_dir.mkdir()
        target = self.tmp / "manifest-backup"
        config = {
            "DEFAULT_FROM_EMAIL": "backup@example.com",
            "EMAIL_HOST": "smtp.backup.example",
            "EMAIL_PORT": 587,
            "EMAIL_USE_TLS": True,
            "EMAIL_USE_SSL": False,
            "EMAIL_HOST_USER": "mailer",
            "ALLOWED_HOSTS": ["backup.example"],
            "CSRF_TRUSTED_ORIGINS": ["https://backup.example"],
        }
        with override_settings(DATA_DIR=str(data_dir), **config):
            call_command("backup", "--output", str(target), stdout=io.StringIO())
        manifest = json.loads((target / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["config"],
                         {key: config[key] for key in CONFIG_KEYS})
        expected_name = Path(str(settings.DATABASES["default"]["NAME"])).name
        self.assertEqual(
            manifest["database"],
            {"engine": "sqlite", "path_name": expected_name,
             "sqlite_version": sqlite3.sqlite_version})

    def test_backup_restore_roundtrip_restores_database_file(self):
        data_dir = self.tmp / "backup-data"
        data_dir.mkdir()
        target = self.tmp / "roundtrip-backup"
        fresh = self.tmp / "fresh-data"
        fresh_db = fresh / "db.sqlite3"
        with override_settings(DATA_DIR=str(data_dir)):
            call_command("backup", "--output", str(target), stdout=io.StringIO())
        with override_settings(DATA_DIR=str(fresh),
                               DATABASES={"default": {
                                   "ENGINE": "django.db.backends.sqlite3",
                                   "NAME": str(fresh_db)}}):
            call_command("restore", "--input", str(target), stdout=io.StringIO())
        con = sqlite3.connect(str(fresh_db))
        try:
            rows = con.execute(
                "SELECT count(*) FROM clipshelf_serversettings").fetchone()[0]
        finally:
            con.close()
        self.assertGreaterEqual(rows, 1)

    def test_restore_revokes_live_cookie_and_token_sessions_on_real_schema(self):
        """CLIP-321: the revocation SQL in restore names the real tables, so a
        session that was live before the restore must fail auth afterward.
        RestoreRevocationTests assert against hand-built tables; this round
        trip runs the real login flow against the migrated schema and fails
        when the restore SQL is removed or drifts from a schema rename."""
        password = "correct horse battery staple 42!"
        user = models.User.objects.create_user(
            username="revoked", email="revoked@example.com", password=password)
        EmailAddress.objects.create(
            user=user, email=user.email, primary=True, verified=True)
        # Real login flows: the browser form login issues the session cookie,
        # the allauth app login issues the X-Session-Token.
        cookie_client = Client()
        cookie_client.get("/accounts/login/")
        login_response = cookie_client.post(
            "/accounts/login/",
            data={
                "login": user.email,
                "password": password,
                "csrfmiddlewaretoken": cookie_client.cookies[
                    settings.CSRF_COOKIE_NAME].value,
            },
            HTTP_ORIGIN="http://testserver",
        )
        self.assertEqual(login_response.status_code, 302, login_response.content)
        token_client = Client()
        response = token_client.post(
            "/_allauth/app/v1/auth/login",
            data=json.dumps({"email": user.email, "password": password}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        token = response.json()["meta"]["session_token"]

        # Both credentials authenticate /api/entries alone before the restore.
        self.assertEqual(cookie_client.get("/api/entries").status_code, 200)
        self.assertEqual(
            token_client.get(
                "/api/entries", headers={"x-session-token": token}).status_code,
            200)

        data_dir = self.tmp / "backup-data"
        data_dir.mkdir()
        target = self.tmp / "revoke-backup"
        fresh = self.tmp / "fresh-data"
        fresh_db = fresh / "db.sqlite3"
        with override_settings(DATA_DIR=str(data_dir)):
            call_command("backup", "--output", str(target), stdout=io.StringIO())
        with override_settings(DATA_DIR=str(fresh),
                               DATABASES={"default": {
                                   "ENGINE": "django.db.backends.sqlite3",
                                   "NAME": str(fresh_db)}}):
            call_command("restore", "--input", str(target), stdout=io.StringIO())
        # Production stops the app, restore swaps the database file, and the
        # app serves the restored copy through fresh connections. Do the same
        # here: override_settings(DATABASES=...) does not close the wrapper's
        # open connection (Django marks DATABASES a complex override), so stop
        # it explicitly and publish the restored file into the live path.
        connections.close_all()
        live_db = Path(connections["default"].settings_dict["NAME"])
        for suffix in ("-wal", "-shm"):
            Path(str(live_db) + suffix).unlink(missing_ok=True)
        shutil.copyfile(fresh_db, live_db)
        self.assertEqual(
            cookie_client.get("/api/entries").status_code, 401,
            "the restored snapshot must not revive the cookie session")
        self.assertEqual(
            token_client.get(
                "/api/entries", headers={"x-session-token": token}).status_code,
            401, "the restored snapshot must not revive the X-Session-Token")

    def test_restore_expires_live_invitations_on_real_schema(self):
        """CLIP-332: the snapshot holds every invitation link that was live at
        backup time, and restore cannot know which links were revoked after
        it. The reconcile step must expire every still-live invitation row,
        so a collection link an owner revoked after the backup cannot admit
        its addressee again and a revoked signup link cannot admit a signup."""
        owner = models.User.objects.create_user(
            username="inv-owner", email="owner@example.com")
        invitee = models.User.objects.create_user(
            username="inv-invitee", email="invitee@example.com")
        admin = models.User.objects.create_user(
            username="inv-admin", email="admin@example.com")
        collection = models.Collection.objects.create(
            name="team", kind=models.Collection.Kind.SHARED, owner=owner)
        signup_token = secrets.token_urlsafe(32)
        signup_invite = models.Invitation.objects.create(
            email="newmember@example.com",
            token_hash=invitation_token_hash(signup_token),
            created_by=admin,
            expires_at=timezone.now() + timedelta(days=7))
        member_token = secrets.token_urlsafe(32)
        member_invite = models.CollectionInvitation.objects.create(
            collection=collection,
            email="invitee@example.com",
            token_hash=invitation_token_hash(member_token),
            created_by=owner,
            expires_at=timezone.now() + timedelta(days=7))

        data_dir = self.tmp / "backup-data"
        data_dir.mkdir()
        target = self.tmp / "invitation-backup"
        fresh = self.tmp / "fresh-data"
        fresh_db = fresh / "db.sqlite3"
        with override_settings(DATA_DIR=str(data_dir)):
            call_command("backup", "--output", str(target), stdout=io.StringIO())
        # The owner revoke and the admin disable that expire these links run
        # only against the live data after the backup: the snapshot keeps
        # both rows live.
        now = timezone.now()
        models.CollectionInvitation.objects.filter(
            pk=member_invite.pk).update(expires_at=now)
        models.Invitation.objects.filter(
            pk=signup_invite.pk).update(expires_at=now)
        with override_settings(DATA_DIR=str(fresh),
                               DATABASES={"default": {
                                   "ENGINE": "django.db.backends.sqlite3",
                                   "NAME": str(fresh_db)}}):
            call_command("restore", "--input", str(target), stdout=io.StringIO())
        # Production stops the app, restore swaps the database file, and the
        # app serves the restored copy through fresh connections. Do the same
        # here: override_settings(DATABASES=...) does not close the wrapper's
        # open connection (Django marks DATABASES a complex override), so stop
        # it explicitly and publish the restored file into the live path.
        connections.close_all()
        live_db = Path(connections["default"].settings_dict["NAME"])
        for suffix in ("-wal", "-shm"):
            Path(str(live_db) + suffix).unlink(missing_ok=True)
        shutil.copyfile(fresh_db, live_db)
        member_invite.refresh_from_db()
        signup_invite.refresh_from_db()
        self.assertLessEqual(member_invite.expires_at, timezone.now())
        self.assertLessEqual(signup_invite.expires_at, timezone.now())
        # The redeemed link refuses and materializes no membership.
        invitee_client = Client()
        invitee_client.force_login(invitee)
        response = invitee_client.get(
            f"/collections/invitations/{member_token}")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(
            models.Membership.objects.filter(
                collection=collection, user=invitee).exists(),
            "the restored snapshot must not revive the revoked link")
        # The revoked signup link does not restart the signup flow.
        response = Client().get(f"/invite/{signup_token}")
        self.assertRedirects(
            response, reverse("account_login"), fetch_redirect_response=False)

    @unittest.skipUnless(os.name == "posix", "POSIX permission bits")
    def test_backup_directory_and_snapshot_are_private_under_default_umask(self):
        """Under umask 0022 the backup directory is 0700 and db.sqlite3 0600:
        a world-readable snapshot leaks session keys and stored API keys."""
        data_dir = self.tmp / "backup-data"
        data_dir.mkdir()
        target = self.tmp / "private-backup"
        old_umask = os.umask(0o022)
        try:
            with override_settings(DATA_DIR=str(data_dir), SECRET_KEY="backup-secret-key"):
                call_command("backup", "--output", str(target), stdout=io.StringIO())
        finally:
            os.umask(old_umask)
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o700,
                         "the backup directory was readable by others")
        self.assertEqual(stat.S_IMODE((target / "db.sqlite3").stat().st_mode), 0o600,
                         "the snapshot database was readable by others")

    @unittest.skipUnless(os.name == "posix", "POSIX permission bits")
    def test_restore_publishes_private_modes_under_private_umask(self):
        """Restoring a public-mode (pre-0.11) backup under umask 077 must not
        republish the backup's modes: the restored database holds session
        keys, password hashes and API keys."""
        self.run_import_command()
        backup_dir = self.tmp / "public-bk"
        with override_settings(DATA_DIR=str(self.tmp)):
            call_command("backup", "--output", str(backup_dir), stdout=io.StringIO())
        os.chmod(backup_dir, 0o755)  # simulate a backup made under umask 0022
        os.chmod(backup_dir / "db.sqlite3", 0o644)
        for path in (backup_dir / "assets").rglob("*"):
            os.chmod(path, 0o755 if path.is_dir() else 0o644)

        fresh = self.tmp / "fresh-modes"
        fresh.mkdir()
        fresh_db = fresh / "restored.db"
        old_umask = os.umask(0o077)
        try:
            with override_settings(
                    DATA_DIR=str(fresh),
                    DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3",
                                           "NAME": str(fresh_db)}}):
                call_command("restore", "--input", str(backup_dir), stdout=io.StringIO())
        finally:
            os.umask(old_umask)
        self.assertEqual(stat.S_IMODE(fresh_db.stat().st_mode), 0o600,
                         "the restored database was readable by others")
        for path in (fresh / "assets").rglob("*"):
            expected = 0o700 if path.is_dir() else 0o600
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), expected,
                             f"restored {path.name} kept the backup's mode")

    @unittest.skipUnless(os.name == "posix", "POSIX permission bits")
    def test_imported_legacy_media_publishes_private_modes(self):
        """A 0644 legacy cache page published as an asset lands 0600 under the
        pinned private umask: copy2 used to copy the cache file's mode."""
        cache_page = self.cache_dir / Path(CACHE_NAME).name
        os.chmod(cache_page, 0o644)  # the runner pins umask 077; force a public page
        old_umask = os.umask(0o077)
        try:
            self.run_import_command()
        finally:
            os.umask(old_umask)
        asset = models.Asset.objects.get()
        self.assertEqual(stat.S_IMODE((self.tmp / asset.path).stat().st_mode), 0o600,
                         "published legacy media kept the cache file's mode")

    @unittest.skipUnless(os.name == "posix", "POSIX permission bits")
    def test_cli_main_pins_private_umask(self):
        """cli.main sets umask 077 before anything else, so the data directory,
        WAL/SHM sidecars and backups are private whatever umask the caller had."""
        old_umask = os.umask(0o022)
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                cli.main(["check"])
            self.assertEqual(os.umask(old_umask), 0o077,
                             "cli.main must pin umask 077 before creating files")
        finally:
            os.umask(old_umask)

    @unittest.skipUnless(os.name == "posix", "POSIX permission bits")
    def test_new_data_dir_is_private_under_default_umask(self):
        """End to end: in a subprocess with umask 0022, `clipshelf.py check`
        on a fresh CLIPSHELF_DATA_DIR leaves the directory 0700. settings.py
        creates DATA_DIR during django.setup(), so this fails if the umask
        call in cli.main moves below django.setup() (the in-process umask
        test above cannot see that ordering)."""
        data_dir = self.tmp / "fresh-data"
        env = dict(os.environ, CLIPSHELF_DATA_DIR=str(data_dir))
        proc = subprocess.run(
            [sys.executable, "clipshelf.py", "check"],
            cwd=Path(__file__).resolve().parent, env=env,
            preexec_fn=lambda: os.umask(0o022),
            capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(stat.S_IMODE(data_dir.stat().st_mode), 0o700,
                         "a fresh data directory was readable by others")

    def test_concurrent_backups_publish_one_complete_generation(self):
        data_dir = self.tmp / "backup-data"
        data_dir.mkdir()
        target = self.tmp / "shared-backup"
        barrier = threading.Barrier(2)
        generation_lock = threading.Lock()
        generations = iter(("first", "second"))
        snapshot_calls = []

        def snapshot(_command, _db_path, destination):
            try:
                barrier.wait(timeout=1)
            except threading.BrokenBarrierError:
                pass
            with generation_lock:
                generation = next(generations)
                snapshot_calls.append(generation)
            (destination / f"{generation}.txt").write_text(generation, encoding="utf-8")

        def run_backup():
            command = BackupCommand(stdout=io.StringIO())
            try:
                command.handle(output=str(target), wait=5)
            except CommandError as exc:
                return exc
            return None

        with override_settings(DATA_DIR=str(data_dir)), \
                mock.patch("clipshelf.management.commands.backup.data_lock",
                           side_effect=lambda **kwargs: contextlib.nullcontext()), \
                mock.patch.object(BackupCommand, "_snapshot", new=snapshot):
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(lambda _: run_backup(), range(2)))

        self.assertEqual(sum(result is None for result in results), 1)
        self.assertEqual(sum(isinstance(result, CommandError) for result in results), 1)
        self.assertEqual(len(snapshot_calls), 1)
        published = list(target.iterdir())
        self.assertEqual([path.name for path in published], [f"{snapshot_calls[0]}.txt"])

    def test_backup_restore_roundtrip_isolated(self):
        self.run_import_command()
        instance_id = str(services.get_settings().instance_id)
        asset_rel = models.Asset.objects.get().path
        backup_dir = self.tmp / "bk"
        out = io.StringIO()
        with override_settings(DATA_DIR=str(self.tmp)):
            call_command("backup", "--output", str(backup_dir), stdout=out)
        manifest = json.loads((backup_dir / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["instance_id"], instance_id)
        self.assertTrue((backup_dir / "db.sqlite3").is_file())
        self.assertTrue((backup_dir / "SECRETS.json").is_file())
        backed_assets = [p for p in (backup_dir / "assets").rglob("*") if p.is_file()]
        self.assertTrue(backed_assets, "media missing from backup")

        # live overwrite refused: a populated file-backed target (the runner's
        # own DB is a URI, which the non-file guard would reject first)
        live = self.tmp / "live"
        live.mkdir()
        live_db = live / "live.db"
        shutil.copy2(backup_dir / "db.sqlite3", live_db)
        with override_settings(
                DATA_DIR=str(live),
                DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3",
                                       "NAME": str(live_db)}}):
            with self.assertRaisesMessage(CommandError, "refusing live overwrite"):
                call_command("restore", "--input", str(backup_dir))
        self.assertEqual(sorted(p.name for p in live.iterdir()), ["live.db"],
                         "refusal must precede staging")

        # isolated restore into an empty data directory
        fresh = self.tmp / "fresh"
        fresh.mkdir(parents=True)
        fresh_db = fresh / "restored.db"
        with override_settings(
                DATA_DIR=str(fresh),
                DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3",
                                       "NAME": str(fresh_db)}}):
            call_command("restore", "--input", str(backup_dir))
            con = sqlite3.connect(str(fresh_db))
            try:
                table = con.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name LIKE '%serversettings'").fetchone()
                self.assertIsNotNone(table, "settings singleton missing after restore")
                restored_id = con.execute(
                    f"SELECT instance_id FROM {table[0]} LIMIT 1").fetchone()[0]
            finally:
                con.close()
            self.assertEqual(str(uuid.UUID(str(restored_id))), instance_id,
                             "identity lost in restore")
            self.assertTrue((fresh / asset_rel).is_file(), "asset not restored")

    def test_restore_rejects_uri_database_without_littering_cwd(self):
        """Root cause of the zero-byte 'file' exhaust that dirtied every gate
        run: a non-file-backed DATABASES NAME (:memory: or sqlite's
        shared-cache file: URI, which the Django test runner used to default
        to) is not a path. Restore used to treat it as one, staged to garbage
        paths, and SQLite created a zero-byte 'file' in the working directory.
        The runner's test DB is file-backed since CLIP-33, so the premise is
        built here explicitly instead of inherited from the runner."""
        backup_dir = self.tmp / "bk"
        backup_dir.mkdir()
        con = sqlite3.connect(str(backup_dir / "db.sqlite3"))
        try:
            con.execute("CREATE TABLE marker (x)")
            con.commit()
        finally:
            con.close()
        (backup_dir / "manifest.json").write_text("{}", encoding="utf-8")

        before = sorted(os.listdir(os.getcwd()))
        with override_settings(
                DATABASES={"default": {
                    "ENGINE": "django.db.backends.sqlite3",
                    "NAME": "file:memorydb_default?mode=memory&cache=shared"}}):
            with self.assertRaises(CommandError) as ctx:
                call_command("restore", "--input", str(backup_dir))
        self.assertIn("file-backed", str(ctx.exception))
        self.assertEqual(sorted(os.listdir(os.getcwd())), before,
                         "restore littered the working directory")


def png_b64(color):
    data = io.BytesIO()
    Image.new("RGB", (4, 4), color).save(data, "PNG")
    return base64.b64encode(data.getvalue()).decode()


def _interpreted_item(url):
    return {"url": url, "title": url, "desc": "legacy findings",
            "interpreted": "2024-02-01", "cat": "ml", "install": "pip install x",
            "cache": CACHE_NAME}


CLEAN_SCREEN = {"danger": 0.1, "related": {}}
WITHHELD_SCREEN = {"danger": 2.5, "related": {}}


class ImportScreeningTests(MigrationMixin, TransactionTestCase):
    """Import screening pre-flight: the judgment call runs outside the import
    transaction (the SQLite write lock is never held across it) and a flagged
    legacy item blocks only its own job, not the whole import."""

    def screened_import(self, items, screens):
        with override_settings(DATA_DIR=str(self.tmp)), \
                mock.patch("clipshelf.acquisition.acquire",
                           side_effect=fake_acquire), \
                mock.patch.object(judgment, "available", return_value=True), \
                mock.patch.object(judgment, "screen_findings", side_effect=screens):
            return imports.import_items(user=self.user, collection_id=None,
                                       items=items, prompts=[],
                                       cache_dir=str(self.cache_dir))

    def test_screening_runs_outside_import_transaction(self):
        probes = []

        def probe(state, api_key=None):
            probes.append(connection.in_atomic_block)
            return dict(CLEAN_SCREEN)

        self.screened_import([_interpreted_item("https://github.com/a/b")], probe)
        job = models.Job.objects.get(url="https://github.com/a/b")
        self.assertEqual(job.state, "done")
        self.assertEqual(probes, [False],
                         "screening ran inside the import transaction: the "
                         "SQLite write lock was held across the network call")

    def test_flagged_item_blocks_only_its_job(self):
        result = self.screened_import(
            [_interpreted_item("https://github.com/a/b"),
             _interpreted_item("https://flagged.example/x")],
            [dict(CLEAN_SCREEN), dict(WITHHELD_SCREEN)])
        self.assertTrue(result["created"])
        self.assertEqual(result["counts"]["jobs"], 2)

        clean = models.Job.objects.get(url="https://github.com/a/b")
        self.assertEqual(clean.state, "done")
        self.assertEqual(clean.interpretation, "complete")
        self.assertFalse(clean.guardrail)
        self.assertEqual(clean.findings["categories"], ["ml"])

        flagged = models.Job.objects.get(url="https://flagged.example/x")
        self.assertEqual(flagged.state, "blocked")
        self.assertEqual(flagged.interpretation, "blocked")
        self.assertTrue(flagged.error.startswith("findings withheld:"))
        self.assertTrue(flagged.guardrail)
        self.assertEqual(flagged.findings, {}, "flagged findings must not be stored")
        self.assertTrue(models.Contribution.objects.filter(
            entry__key="https://flagged.example/x", user=self.user).exists(),
            "flagged item must not be dropped from the import")
        # The whole import committed: the flagged job did not roll it back.
        self.assertTrue(models.ImportRecord.objects.filter(user=self.user).exists())


class ImportWriteLockTests(MigrationMixin, TransactionTestCase):
    """An import must not hold the SQLite write lock past the 30 s
    busy_timeout (scripts/bench_import_assets.py). 5000 items x 16 images
    held it 52.8 s with the asset hashing inside it, and a concurrent capture
    failed with "database is locked". Asset files are hashed before the
    transaction, and the media caps bound the rows written inside it."""

    def test_asset_hashing_runs_outside_import_transaction(self):
        probes = []
        real_hash = asset_files._file_sha256

        def probe(path):
            probes.append(connection.in_atomic_block)
            return real_hash(path)

        images = [png_b64(color) for color in ("red", "green", "blue")]
        items = [{"url": f"https://example.com/slides/{i}",
                  "images": [{"b64": b64} for b64 in images]} for i in range(2)]
        with override_settings(DATA_DIR=str(self.tmp)), \
                mock.patch.object(asset_files, "_file_sha256", side_effect=probe):
            result = imports.import_items(user=self.user, collection_id=None, items=items)
        self.assertEqual(result["counts"]["assets"], 6)
        self.assertEqual(len(probes), 6)
        self.assertNotIn(True, probes,
                         "asset hashing ran inside the import transaction: the "
                         "SQLite write lock was held across file reads")
        for asset in models.Asset.objects.all():
            data = (self.tmp / asset.path).read_bytes()
            self.assertEqual(asset.sha256, hashlib.sha256(data).hexdigest())
            self.assertEqual(asset.size, len(data))

    def test_engine_refuses_over_cap_media_before_any_write(self):
        # Paths without the upload view (CLI import_library, a replayed
        # record) re-check the media caps in import_items itself.
        images = [{"b64": png_b64("red")}, {"b64": png_b64("blue")}]
        items = [{"url": f"https://example.com/m/{i}", "images": images}
                 for i in range(3)]
        for name, cap, detail in (
                ("MAX_IMPORT_MEDIA_ITEMS", 2, "too many items with media (3 > 2)"),
                ("MAX_IMPORT_MEDIA_FILES", 5, "too many media files (6 > 5)")):
            with self.subTest(cap=name), override_settings(DATA_DIR=str(self.tmp)), \
                    mock.patch.object(services, name, cap), \
                    self.assertRaisesMessage(ValidationError, detail):
                imports.import_items(user=self.user, collection_id=None, items=items)
        self.assertFalse(models.ImportRecord.objects.exists())
        self.assertFalse(models.Asset.objects.exists())
        self.assertFalse((self.tmp / "assets").exists())

    def test_engine_refuses_fetched_assets_past_the_caps(self):
        # Admission counts payload references. An inline page fetch
        # (interpreted or cached legacy items) and the cached page itself add
        # assets that the references do not show; the engine counts the
        # acquired assets again before it publishes or commits anything.
        def acquire_page(url, directory, budget=None):
            source = fake_acquire(url, directory, budget)
            acquisition.store_bytes(source, directory, "page.html",
                                    b"<html>fetched</html>", "page", "text/html")
            return source

        slides = {"url": "https://example.com/slides",
                  "images": [{"b64": png_b64("red")}, {"b64": png_b64("blue")}]}
        cases = (
            # 2 referenced files + 1 interpreted item: admitted at a cap of 2,
            # but the inline fetch adds a third asset.
            ("interpreted", [slides, {"url": "https://example.com/i",
                                      "interpreted": "2024-02-01"}],
             2, "too many media files after fetching (3 > 2)"),
            # 1 referenced cached page: the inline fetch adds one more asset.
            ("cached page", [{"url": "https://example.com/c", "cache": CACHE_NAME}],
             1, "too many media files after fetching (2 > 1)"),
        )
        for name, items, cap, detail in cases:
            with self.subTest(name), override_settings(DATA_DIR=str(self.tmp)), \
                    mock.patch("clipshelf.acquisition.acquire", side_effect=acquire_page), \
                    mock.patch.object(services, "MAX_IMPORT_MEDIA_FILES", cap):
                imports._check_media_cap(items)  # the payload count admits it
                with self.assertRaisesMessage(ValidationError, detail):
                    imports.import_items(user=self.user, collection_id=None,
                                         items=items, cache_dir=str(self.cache_dir))
        self.assertFalse(models.ImportRecord.objects.exists())
        self.assertFalse(models.Job.objects.exists())
        self.assertFalse(models.Asset.objects.exists())
        self.assertFalse((self.tmp / "assets").exists())

    def test_largest_admitted_import_lets_a_concurrent_capture_through(self):
        # The lead's acceptance check, at the largest import that admission
        # accepts: MAX_IMPORT_MEDIA_ITEMS items with MAX_IMPORT_MEDIA_FILES
        # images, the rest of MAX_IMPORT_ITEMS link-only. A capture by
        # another user starts while the import holds the write lock and
        # must get through inside the 30 s busy_timeout. Before the caps,
        # 5000 items x 16 images held the lock 52.8 s and the capture failed.
        per_item = services.MAX_IMPORT_MEDIA_FILES // services.MAX_IMPORT_MEDIA_ITEMS
        images = [{"b64": png_b64((k, k, k))} for k in range(per_item)]
        items = [{"url": f"https://example.com/m/{i}", "images": images}
                 for i in range(services.MAX_IMPORT_MEDIA_ITEMS)]
        items += [{"url": f"https://example.com/l/{i}"}
                  for i in range(services.MAX_IMPORT_ITEMS - len(items))]
        imports.parse_upload(items)  # admission accepts this payload
        other = models.User.objects.create_user(username="cap", email="cap@example.com")
        in_lock, capture, hold = threading.Event(), {}, {}
        real_history = publication.record_import_history
        real_commit = services.commit_import_rows

        def history(**kw):
            in_lock.set()  # the commit transaction is open: the lock is held
            return real_history(**kw)

        def timed_commit(*a, **kw):
            start = time.monotonic()
            try:
                return real_commit(*a, **kw)
            finally:
                hold["s"] = time.monotonic() - start

        def concurrent_capture():
            in_lock.wait()
            start = time.monotonic()
            try:
                services.accept_capture(other, str(uuid.uuid4()),
                                        "https://capture.example/a", None)
                capture["result"] = "ok"
            except OperationalError as exc:
                capture["result"] = f"failed: {exc}"
            finally:
                connections.close_all()
            capture["wait"] = time.monotonic() - start

        thread = threading.Thread(target=concurrent_capture)
        with override_settings(DATA_DIR=str(self.tmp)), \
                mock.patch.object(publication, "record_import_history", side_effect=history), \
                mock.patch.object(services, "commit_import_rows", side_effect=timed_commit):
            thread.start()
            try:
                result = imports.import_items(user=self.user, collection_id=None, items=items)
            finally:
                in_lock.set()
                thread.join()
        print(f"\nlargest admitted import: write lock held {hold['s']:.2f}s, "
              f"concurrent capture {capture['result']} after {capture['wait']:.2f}s",
              file=sys.stderr)
        self.assertEqual(result["counts"]["assets"], services.MAX_IMPORT_MEDIA_FILES)
        self.assertEqual(capture["result"], "ok")
        self.assertLess(hold["s"], 30)


class DeferredFetchTests(MigrationMixin, TestCase):
    def test_url_only_items_fetch_in_the_job_loop(self):
        note, done, cached = ("https://example.com/note", "https://example.com/done",
                              "https://example.com/cached")
        fetched = []

        def fake_acquire(url, directory, budget=None):
            fetched.append(url)
            source = acquisition.new_source(url)
            source["acquisition"] = "partial"
            return source

        items = [{"url": note, "title": "Preview", "desc": f"my note {note}"},
                 {"url": done, "interpreted": "2024-02-01"},
                 {"url": cached, "cache": CACHE_NAME}]
        with override_settings(DATA_DIR=str(self.tmp)), \
                mock.patch("clipshelf.acquisition.acquire", side_effect=fake_acquire):
            imports.import_items(user=self.user, collection_id=None, items=items,
                                cache_dir=str(self.cache_dir))
            # Interpreted and page-cached legacy entries still fetch inline.
            self.assertEqual(sorted(fetched), [cached, done])
            job = models.Job.objects.get(url=note)
            self.assertEqual((job.state, job.acquisition), ("queued", "pending"))
            self.assertTrue(worker._acquire_phase(job))
        self.assertEqual(fetched[-1], note)
        job.refresh_from_db()
        self.assertEqual(job.acquisition, "partial")
        # The export's preview title and note survive a page without them.
        self.assertEqual((job.source["title"], job.source["desc"]),
                         ("Preview", f"my note {note}"))

    def test_unresolved_legacy_media_fields_are_dropped(self):
        # v0.10.0 dropped unresolved references entirely; a raw leftover sent
        # the job loop into an inline fetch or a blocked state instead.
        a, b, c = ("https://example.com/a", "https://example.com/b",
                   "https://example.com/c")
        fetched = []
        items = [{"url": a, "cache": "cache/gone.html"},
                 {"url": b, "images": ["cache/gone.jpg"]},
                 {"url": c, "video": "cache/gone.mp4"}]
        with override_settings(DATA_DIR=str(self.tmp)), \
                mock.patch("clipshelf.acquisition.acquire",
                           side_effect=lambda url, directory: fetched.append(url)):
            imports.import_items(user=self.user, collection_id=None, items=items,
                                 cache_dir=str(self.cache_dir))
            self.assertEqual(fetched, [],
                             "unresolved references must not trigger a fetch")
            for url in (a, b, c):
                job = models.Job.objects.get(url=url)
                self.assertEqual((job.state, job.acquisition),
                                 ("queued", "pending"))


class LegacyBindingBackfillTests(TransactionTestCase):
    """The 0004 bind_legacy_ids backfill: every accepted legacy request id
    must be bound to its ImportRecord before the retired client_request_id
    column is dropped (the migration is irreversible). The test database
    migrates from empty, so without replaying the upgrade the backfill runs
    over zero rows and a broken loop or a dropped RunPython ships undetected.
    """

    def test_0004_backfills_bindings_from_column_and_manifest(self):
        # Simulate a pre-upgrade server. The migration cannot be reversed, so
        # undo only its schema footprint by hand (the three statements mirror
        # 0003's schema exactly) and mark it unapplied: the forward run below
        # then re-executes the real migration, RunPython included.
        with connection.cursor() as cursor:
            cursor.execute("DROP TABLE clipshelf_importrequest")
            cursor.execute(
                "ALTER TABLE clipshelf_importrecord "
                "ADD COLUMN client_request_id uuid NULL")
            cursor.execute(
                "CREATE UNIQUE INDEX clipshelf_import_user_request_unique "
                "ON clipshelf_importrecord (user_id, client_request_id)")
        MigrationRecorder(connection).record_unapplied(
            "clipshelf", "0004_import_request_identity")

        executor = MigrationExecutor(connection)
        legacy = executor.loader.project_state(
            [("clipshelf", "0003_import_client_request_id")]).apps
        LegacyRecord = legacy.get_model("clipshelf", "ImportRecord")
        first = models.User.objects.create_user(username="mig1",
                                                email="mig1@example.com")
        second = models.User.objects.create_user(username="mig2",
                                                 email="mig2@example.com")

        def record(user_id, manifest, client_request_id=None):
            return LegacyRecord.objects.create(
                user_id=user_id, input_digest=uuid.uuid4().hex,
                manifest=manifest, client_request_id=client_request_id)

        col_id, man_id, both_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        collide_id, junk_id = uuid.uuid4(), uuid.uuid4()
        r_col = record(first.id, {}, col_id)  # id in the column only
        r_man = record(first.id, {"client_request_id": str(man_id)})
        r_both = record(first.id, {"client_request_id": str(both_id)}, both_id)
        r_early = record(first.id, {}, collide_id)
        # Hand-edited manifest colliding with an earlier record's column id.
        r_late = record(first.id, {"client_request_id": str(collide_id)})
        r_junk = record(first.id, {"client_request_id": "not-a-uuid"}, junk_id)
        r_second = record(second.id, {}, col_id)  # same id, different user
        # auto_now_add stamps near-simultaneous creates with identical clock
        # reads; pin the collision pair so "earliest record wins" is exact.
        LegacyRecord.objects.filter(id=r_late.id).update(
            created_at=r_early.created_at + timedelta(seconds=1))

        executor.migrate([("clipshelf", "0004_import_request_identity")])

        bindings = {(b.user_id, b.request_id): b.record_id
                    for b in models.ImportRequest.objects.all()}
        self.assertEqual(bindings, {
            (first.id, col_id): r_col.id,
            (first.id, man_id): r_man.id,
            (first.id, both_id): r_both.id,
            (first.id, collide_id): r_early.id,  # earliest record wins
            (first.id, junk_id): r_junk.id,  # manifest junk skipped
            (second.id, col_id): r_second.id,  # request ids are per user
        })

    def tearDown(self):
        # Restore the latest migration state whatever happened above (assert
        # failures included), so no other test ever sees the old schema.
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())


class MailedToBackfillTests(TransactionTestCase):
    """The 0010 bind_live_rows backfill: a live link issued before the
    mailed_to field existed is bound to the active account that holds its
    address as primary or verified secondary, so member removal can burn it.
    A live link that no such account holds is expired. Unmailed rows count
    too: a failed SMTP send cleared mailed_at, but the message can still
    have arrived."""

    def test_0010_binds_live_rows_to_the_active_holder(self):
        executor = MigrationExecutor(connection)
        before = [("clipshelf", "0009_job_tokens_serversettings_llm_output_tokens")]
        executor.migrate(before)
        Invitation = executor.loader.project_state(before).apps.get_model(
            "clipshelf", "CollectionInvitation")
        owner = models.User.objects.create_user(username="o", email="o@example.com")
        holder = models.User.objects.create_user(username="h", email="h@example.com")
        EmailAddress.objects.create(user=holder, email="h2@example.com", verified=True)
        EmailAddress.objects.create(user=holder, email="claim@example.com")
        gone = models.User.objects.create_user(
            username="x", email="gone@example.com", is_active=False)
        EmailAddress.objects.create(user=gone, email="gone2@example.com", verified=True)
        collection = models.Collection.objects.create(
            name="Shared", kind="shared", owner=owner)
        now = timezone.now()
        week = now + timedelta(days=7)

        def row(email, mailed=True, accepted_by=None, expires_at=week):
            return Invitation.objects.create(
                collection_id=collection.id, email=email,
                token_hash=uuid.uuid4().hex, created_by_id=owner.id,
                expires_at=expires_at,
                mailed_at=now if mailed else None, accepted_by_id=accepted_by)

        bound = row("H@Example.com")  # address match ignores case
        secondary = row("H2@example.com")  # verified secondary address
        unverified = row("claim@example.com")  # unverified claim binds nothing
        unmailed = row("nobody@example.com", mailed=False)
        unmailed_held = row("h2@example.com", mailed=False)
        accepted = row("nobody@example.com", accepted_by=holder.id)
        dead = row("nobody@example.com", expires_at=now - timedelta(days=1))
        inactive = row("gone@example.com")
        inactive_secondary = row("gone2@example.com")
        nobody = row("nobody@example.com")

        executor = MigrationExecutor(connection)
        executor.migrate([("clipshelf", "0010_collectioninvitation_mailed_to")])

        after = timezone.now()
        state = {
            pk: (mailed_to, expires_at > after)
            for pk, mailed_to, expires_at in models.CollectionInvitation.objects
            .values_list("id", "mailed_to_id", "expires_at")
        }
        self.assertEqual(state, {
            bound.id: (holder.id, True),
            secondary.id: (holder.id, True),
            unverified.id: (None, False),
            unmailed.id: (None, False),
            unmailed_held.id: (holder.id, True),
            accepted.id: (None, True),
            dead.id: (None, False),
            inactive.id: (None, False),
            inactive_secondary.id: (None, False),
            nobody.id: (None, False),
        })

    def tearDown(self):
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())


class RevivedInvitationBackfillTests(TransactionTestCase):
    """The 0011 backfill: signup invitations that a disabled administrator
    issued before the disable-time expiry shipped (v0.13.1) stayed live in
    the database, and the issuer-active checks hide them only until an admin
    enables the account again. The backfill expires them, so the link stays
    dead after the re-enable, as docs/privacy.md promises."""

    def test_0011_expires_live_rows_of_disabled_admins(self):
        executor = MigrationExecutor(connection)
        before = [("clipshelf", "0010_collectioninvitation_mailed_to")]
        executor.migrate(before)
        Invitation = executor.loader.project_state(before).apps.get_model(
            "clipshelf", "Invitation")
        admin = models.User.objects.create_user(
            username="a", email="a@example.com")
        active_admin = models.User.objects.create_user(
            username="b", email="b@example.com")
        now = timezone.now()
        week = now + timedelta(days=7)

        def row(created_by, *, expires_at=week, used_by=None):
            token = secrets.token_urlsafe(32)
            invitation = Invitation.objects.create(
                email="new@example.com",
                token_hash=invitation_token_hash(token),
                created_by_id=created_by.id,
                expires_at=expires_at,
                used_by_id=used_by.id if used_by else None,
            )
            return token, invitation

        revived_token, revived = row(admin)  # live link, inactive issuer
        live_token, live = row(active_admin)  # an active issuer keeps its link
        _, dead = row(admin, expires_at=now - timedelta(days=1))
        _, used = row(admin, used_by=active_admin)  # consumed rows stay used

        # The v0.13.1 disable wrote is_active without the invitation expiry.
        models.User.objects.filter(pk=admin.pk).update(is_active=False)

        executor = MigrationExecutor(connection)
        executor.migrate([("clipshelf", "0011_expire_revived_invitations")])

        after = timezone.now()
        state = {
            pk: expires_at > after
            for pk, expires_at in models.Invitation.objects.values_list(
                "id", "expires_at"
            )
        }
        self.assertEqual(state, {
            revived.id: False,  # expired by the backfill
            live.id: True,  # an active issuer's link is untouched
            dead.id: False,  # already expired
            used.id: True,  # accepted rows are not touched
        })

        # The re-enable must not bring the link back: GET /invite/<token>
        # may never redirect to signup.
        models.User.objects.filter(pk=admin.pk).update(is_active=True)
        response = self.client.get(f"/invite/{revived_token}")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse("account_login"))
        # The active issuer's untouched link still admits its invitee.
        response = self.client.get(f"/invite/{live_token}")
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.url.startswith(f"{reverse('account_signup')}?"))

    def tearDown(self):
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())


class BoundSessionVersionBackfillTests(TransactionTestCase):
    """The 0013 backfill: a key written before bound_session_version existed
    (no stored counter) binds to its owner's session_version as of the
    deploy, so no working key dies at upgrade. The binding still bites:
    the first real credential change ends the key."""

    def test_0013_binds_legacy_keys_and_the_binding_bites(self):
        executor = MigrationExecutor(connection)
        before = [("clipshelf", "0012_apikey")]
        executor.migrate(before)
        LegacyKey = executor.loader.project_state(before).apps.get_model(
            "clipshelf", "ApiKey")
        user = models.User.objects.create_user(
            username="legacy", email="legacy@example.com",
            password="legacy-pass-1234")
        EmailAddress.objects.create(
            user=user, email="legacy@example.com", verified=True, primary=True)
        secret = models.ApiKey.new_secret()
        # The historical model's FK points at the historical User class:
        # assign by id, like the 0010 and 0011 backfill tests do.
        legacy = LegacyKey.objects.create(
            user_id=user.pk, name="agent",
            key_hash=models.ApiKey.hash_secret(secret),
            prefix=secret[:14], access=models.ApiKey.Access.READ,
            all_collections=True)

        executor = MigrationExecutor(connection)
        executor.migrate(
            [("clipshelf", "0013_apikey_bound_session_version")])

        bound = models.ApiKey.objects.get(pk=legacy.pk)
        self.assertEqual(bound.bound_session_version, user.session_version)
        # The backfilled key keeps working unchanged...
        keyed = Client()
        self.assertEqual(
            keyed.get("/api/entries", **self._auth(secret)).status_code, 200)
        # ...and the binding bites on the first real credential change.
        user.set_password("changed-pass-456")
        user.save()
        response = keyed.get("/api/entries", **self._auth(secret))
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json(), {"detail": "unauthenticated"})

    def _auth(self, secret):
        return {"HTTP_AUTHORIZATION": f"Bearer {secret}"}

    def tearDown(self):
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())
