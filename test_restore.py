"""Restore publication regressions: crash-safe staging, atomic generation
cutover, in-lock recheck, and preserved (never deleted, never merged)
pre-existing assets. Uses a real temporary filesystem (Django test runner
discovers this file at the project root)."""
import contextlib
import io
import json
import shutil
import sqlite3
import tempfile
from importlib import import_module
from pathlib import Path
from unittest import mock

from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import ConnectionHandler
from django.db import migrations as db_migrations
from django.db.migrations.state import ProjectState
from django.db.models import AutoField
from django.test import SimpleTestCase, TransactionTestCase, override_settings

from clipshelf import models, services
from clipshelf.management.commands import clean as clean_cmd
from clipshelf.management.commands import restore as restore_cmd


class RestoreMixin:
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="clipshelf-restore-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.backup = self.tmp / "backup"
        (self.backup / "assets" / "abc").mkdir(parents=True)
        (self.backup / "assets" / "abc" / "0-page.html").write_text("page", encoding="utf-8")
        (self.backup / "assets" / "xyz.bin").write_text("blob", encoding="utf-8")
        con = sqlite3.connect(str(self.backup / "db.sqlite3"))
        try:
            con.execute(
                'CREATE TABLE "django_migrations" (id TEXT PRIMARY KEY)')
            con.execute(
                'CREATE TABLE "clipshelf_user" (id TEXT PRIMARY KEY, '
                "username TEXT, password TEXT, session_version INTEGER)")
            con.execute(
                'CREATE TABLE "clipshelf_serversettings" (id TEXT PRIMARY KEY)')
            con.execute(
                "CREATE TABLE django_session (session_key TEXT PRIMARY KEY, "
                "session_data TEXT, expire_date TEXT)")
            con.execute("INSERT INTO clipshelf_serversettings (id) VALUES ('test-instance')")
            # A removed member and a live admin, both with sessions the
            # snapshot would otherwise revive after a post-backup revocation.
            con.execute(
                "INSERT INTO clipshelf_user (id, username, password, session_version) "
                "VALUES ('u-member', 'member', 'argon2$old', 3)")
            con.execute(
                "INSERT INTO clipshelf_user (id, username, password, session_version) "
                "VALUES ('u-admin', 'admin', 'argon2$admin', 1)")
            con.execute(
                "INSERT INTO django_session (session_key, session_data, expire_date) "
                "VALUES ('stale-cookie-key', 'e30=', '2027-01-01T00:00:00Z')")
            con.commit()
        finally:
            con.close()
        (self.backup / "manifest.json").write_text(json.dumps(
            {"created_at": "2026-01-01T00:00:00+00:00", "instance_id": "test-instance",
             "counts": {"assets": 2}}), encoding="utf-8")
        self.fresh = self.tmp / "fresh"
        self.fresh.mkdir()
        self.fresh_db = self.fresh / "restored.db"
        override = override_settings(
            DATA_DIR=str(self.fresh),
            DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3",
                                   "NAME": str(self.fresh_db)}})
        override.enable()
        self.addCleanup(override.disable)

    def restore(self):
        call_command(restore_cmd.Command(), "--input", str(self.backup))

    def db_tables(self):
        con = sqlite3.connect(str(self.fresh_db))
        try:
            return con.execute(
                "SELECT count(*) FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%'").fetchone()[0]
        finally:
            con.close()

    def page(self, root="assets"):
        return (self.fresh / root / "abc" / "0-page.html").read_text(encoding="utf-8")


    def restored_users(self):
        con = sqlite3.connect(str(self.fresh_db))
        try:
            return dict(con.execute(
                "SELECT username, session_version FROM clipshelf_user").fetchall())
        finally:
            con.close()

    def restored_sessions(self):
        con = sqlite3.connect(str(self.fresh_db))
        try:
            return con.execute("SELECT count(*) FROM django_session").fetchone()[0]
        finally:
            con.close()


class RestorePublicationTests(RestoreMixin, SimpleTestCase):
    def test_happy_path_publishes_assets_then_db_without_leftovers(self):
        self.assertFalse(self.fresh_db.exists())
        self.restore()
        self.assertGreater(self.db_tables(), 0)
        self.assertEqual(self.page(), "page")
        leftovers = sorted(self.fresh.glob("restore-staging-*")) + \
            sorted(self.fresh.glob(self.fresh_db.name + ".restore-*"))
        self.assertEqual(leftovers, [], "staged bytes must be renamed, not copied")

    def test_empty_backup_database_is_rejected_without_publication(self):
        (self.backup / "db.sqlite3").write_bytes(b"")
        previous = self.fresh / "assets"
        previous.mkdir()
        (previous / "keep.txt").write_text("keep", encoding="utf-8")

        with self.assertRaisesMessage(CommandError, "required table"):
            self.restore()

        self.assertFalse(self.fresh_db.exists())
        self.assertEqual((previous / "keep.txt").read_text(encoding="utf-8"), "keep")

    def test_damaged_backup_database_is_rejected_without_publication(self):
        source = self.backup / "db.sqlite3"
        con = sqlite3.connect(str(source))
        try:
            page_size = con.execute("PRAGMA page_size").fetchone()[0]
            root_page = con.execute(
                "SELECT rootpage FROM sqlite_master "
                "WHERE name='clipshelf_serversettings'").fetchone()[0]
        finally:
            con.close()
        with source.open("r+b") as database:
            database.seek((root_page - 1) * page_size)
            database.write(b"\x00")
        previous = self.fresh / "assets"
        previous.mkdir()
        (previous / "keep.txt").write_text("keep", encoding="utf-8")

        with self.assertRaisesMessage(CommandError, "db.sqlite3"):
            self.restore()

        self.assertFalse(self.fresh_db.exists())
        self.assertEqual((previous / "keep.txt").read_text(encoding="utf-8"), "keep")

    def test_staging_failure_leaves_target_untouched_and_retry_succeeds(self):
        with mock.patch.object(restore_cmd.shutil, "copytree", side_effect=OSError("disk full")):
            with self.assertRaisesMessage(CommandError, "staging failed"):
                self.restore()
        self.assertEqual(self.db_tables(), 0)
        self.assertFalse((self.fresh / "assets").exists())
        self.restore()  # crash-visible recovery: a plain retry publishes
        self.assertGreater(self.db_tables(), 0)
        self.assertEqual(self.page(), "page")

    def test_crash_before_db_swap_keeps_assets_complete_and_retry_cuts_over(self):
        with mock.patch.object(restore_cmd.os, "replace", side_effect=OSError("crash")):
            with self.assertRaisesMessage(CommandError, "database swap"):
                self.restore()
        self.assertEqual(self.db_tables(), 0, "no database may appear before the commit")
        self.assertEqual(self.page(), "page", "published assets stay complete")
        # Retry: the crashed attempt's assets are renamed aside intact, never
        # merged or deleted, and the new backup content becomes canonical.
        (self.backup / "assets" / "abc" / "0-page.html").write_text("page-two", encoding="utf-8")
        self.restore()
        self.assertGreater(self.db_tables(), 0)
        self.assertEqual(self.page(), "page-two")
        gens = sorted(self.fresh.glob("assets.gen-*"))
        self.assertEqual(len(gens), 1, "exactly one preserved generation")
        self.assertEqual((gens[0] / "abc" / "0-page.html").read_text(encoding="utf-8"), "page")

    def test_guard_is_rechecked_under_the_exclusive_lock(self):
        real_lock = restore_cmd.data_lock

        @contextlib.contextmanager
        def populates_target(*args, **kwargs):
            with real_lock(*args, **kwargs):
                con = sqlite3.connect(str(self.fresh_db))
                try:
                    con.execute("CREATE TABLE live_now (id INTEGER)")
                    con.commit()
                finally:
                    con.close()
                yield

        with mock.patch.object(restore_cmd, "data_lock", populates_target):
            with self.assertRaisesMessage(CommandError, "refusing live overwrite"):
                self.restore()
        self.assertFalse((self.fresh / "assets").exists(), "refusal must precede cutover")

    def test_unreadable_nonempty_target_db_is_refused_and_preserved(self):
        corrupt = b"SQLite format 3\x00" + b"\xde\xad" * 600
        self.fresh_db.write_bytes(corrupt)
        with self.assertRaisesMessage(CommandError, "left untouched for recovery"):
            self.restore()
        self.assertEqual(self.fresh_db.read_bytes(), corrupt)
        self.assertFalse((self.fresh / "assets").exists(), "refusal must precede cutover")

    def test_zero_byte_target_db_is_debris_and_is_replaced(self):
        self.fresh_db.write_bytes(b"")
        self.restore()
        self.assertGreater(self.db_tables(), 0)

    def test_backup_without_assets_preserves_existing_assets_unmerged(self):
        (self.backup / "assets").rename(self.tmp / "assets-spare")
        (self.fresh / "assets").mkdir()
        (self.fresh / "assets" / "old.txt").write_text("old", encoding="utf-8")
        self.restore()
        self.assertGreater(self.db_tables(), 0)
        self.assertFalse((self.fresh / "assets").exists(), "no assets published, none merged")
        gens = sorted(self.fresh.glob("assets.gen-*"))
        self.assertEqual(len(gens), 1)
        self.assertTrue((gens[0] / "old.txt").is_file(), "previous assets preserved intact")

    def test_malformed_backup_is_refused_before_anything_is_published(self):
        (self.backup / "manifest.json").write_text("{broken", encoding="utf-8")
        with self.assertRaisesMessage(CommandError, "manifest.json"):
            self.restore()
        self.assertEqual(self.db_tables(), 0)
        self.assertFalse((self.fresh / "assets").exists())

    def test_manifest_must_be_a_json_object_before_publication(self):
        (self.backup / "manifest.json").write_text("[]", encoding="utf-8")

        with self.assertRaisesMessage(CommandError, "manifest.json"):
            self.restore()

        self.assertFalse(self.fresh_db.exists())
        self.assertFalse((self.fresh / "assets").exists())

    def test_missing_backup_files_reports_not_a_clipshelf_backup(self):
        (self.backup / "manifest.json").unlink()
        with self.assertRaises(CommandError) as raised:
            self.restore()
        self.assertEqual(
            str(raised.exception),
            f"not a clipshelf backup: {self.backup} "
            "(need db.sqlite3 + manifest.json)")

    def test_restore_into_nonempty_data_directory_is_refused(self):
        con = sqlite3.connect(str(self.fresh_db))
        try:
            con.execute("CREATE TABLE stray (id INTEGER)")
            con.commit()
        finally:
            con.close()
        with self.assertRaises(CommandError) as raised:
            self.restore()
        self.assertEqual(
            str(raised.exception),
            f"refusing live overwrite: {self.fresh_db} already contains "
            "1 table(s); restore only into an empty data directory")

    def test_recheck_refusal_message_after_lock(self):
        # the in-lock recheck must refuse with the same message when the data
        # directory filled between the pre-lock check and the lock
        with mock.patch.object(restore_cmd.Command, "_tables",
                               side_effect=[0, 1]) as tables:
            with self.assertRaises(CommandError) as raised:
                self.restore()
        self.assertEqual(tables.call_count, 2)
        self.assertEqual(
            str(raised.exception),
            f"refusing live overwrite: {self.fresh_db} already contains "
            "1 table(s); restore only into an empty data directory")

    def test_malformed_secrets_are_rejected_before_publication_without_printing_values(self):
        sensitive_value = "restore-test-value"
        cases = (
            ("invalid JSON", "{broken"),
            ("non-object", json.dumps([sensitive_value])),
            ("non-string value", json.dumps({"SECRET_KEY": [sensitive_value]})),
        )
        output = io.StringIO()
        for name, content in cases:
            with self.subTest(name=name):
                (self.backup / "SECRETS.json").write_text(content, encoding="utf-8")
                with self.assertRaisesMessage(CommandError, "SECRETS.json") as raised:
                    call_command(
                        restore_cmd.Command(), "--input", str(self.backup), stdout=output)

                self.assertNotIn(sensitive_value, str(raised.exception))
                self.assertNotIn(sensitive_value, output.getvalue())
                self.assertFalse(self.fresh_db.exists())
                self.assertFalse((self.fresh / "assets").exists())


class RestoreRevocationTests(RestoreMixin, SimpleTestCase):
    """Restore must not revive pre-revocation sessions (CLIP-259): a snapshot
    taken before a member removal or account disable still holds the session
    rows and session_version values those revocations invalidated."""

    def test_restore_bumps_every_session_version_and_expires_all_sessions(self):
        self.restore()
        self.assertEqual(
            self.restored_users(),
            {"member": 4, "admin": 2},
            "every restored account gets session_version + 1, so no "
            "pre-restore cookie or X-Session-Token hash can validate")
        self.assertEqual(
            self.restored_sessions(), 0,
            "restored django_session rows would revive held session tokens")

    def test_snapshot_access_state_is_published_unchanged(self):
        self.restore()
        con = sqlite3.connect(str(self.fresh_db))
        try:
            passwords = dict(con.execute(
                "SELECT username, password FROM clipshelf_user").fetchall())
        finally:
            con.close()
        self.assertEqual(
            passwords, {"member": "argon2$old", "admin": "argon2$admin"},
            "restore is a snapshot publish, not a rewrite of account state")

    def test_backup_without_session_table_still_restores(self):
        con = sqlite3.connect(str(self.backup / "db.sqlite3"))
        try:
            con.execute("DROP TABLE django_session")
            con.commit()
        finally:
            con.close()
        self.restore()
        self.assertEqual(
            self.restored_users(), {"member": 4, "admin": 2},
            "no session rows to expire, but the version bump still applies")


class RestoreApiKeyWipeTests(TransactionTestCase):
    """Restore publishes a historical snapshot (CLIP-354): every
    clipshelf_apikey row must be wiped in the staged copy before the swap.
    The snapshot predates every revocation made after the backup — disable,
    password change — so a restored row would hand a removed credential its
    live hash back, the exact revival restore exists to prevent."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="clipshelf-restore-keys-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.backup = self.tmp / "backup"
        self.fresh = self.tmp / "fresh"
        self.fresh.mkdir()
        self.fresh_db = self.fresh / "restored.db"

    def _backup_library_holding_one_scoped_key(self):
        # all_collections=False gives the key one M2M scope row; the wipe
        # must cover that table too or the restored database fails the
        # foreign-key check of the next schema migration (CLIP-357).
        live = self.tmp / "live"
        with override_settings(DATA_DIR=str(live)):
            services.get_settings()  # the manifest reads the instance id
            user = get_user_model().objects.create_user(
                username="keyowner", email="keyowner@example.com",
                password="restore-pass-1234")
            collection = services.personal_collection(user)
            secret = models.ApiKey.new_secret()
            key = models.ApiKey.objects.create(
                user=user, name="agent",
                key_hash=models.ApiKey.hash_secret(secret),
                prefix=secret[:14],
                bound_session_version=user.session_version,
                access=models.ApiKey.Access.READ,
                all_collections=False)
            key.collections.add(collection)
            call_command("backup", "--output", str(self.backup),
                         stdout=io.StringIO())

    def _table_count(self, path, table):
        con = sqlite3.connect(str(path))
        try:
            return con.execute(
                f"SELECT count(*) FROM {table}").fetchone()[0]
        finally:
            con.close()

    def _foreign_key_check(self, path):
        con = sqlite3.connect(str(path))
        try:
            return con.execute("PRAGMA foreign_key_check").fetchall()
        finally:
            con.close()

    def _restore_backup(self):
        with override_settings(
            DATA_DIR=str(self.fresh),
            DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3",
                                   "NAME": str(self.fresh_db)}}):
            call_command(restore_cmd.Command(), "--input", str(self.backup))

    def test_restore_wipes_every_api_key_row(self):
        self._backup_library_holding_one_scoped_key()
        # The snapshot must hold the rows for the wipe assertions to mean
        # anything; the guards also prove both tables exist in a real backup.
        self.assertEqual(
            self._table_count(self.backup / "db.sqlite3", "clipshelf_apikey"), 1
        )
        self.assertGreaterEqual(
            self._table_count(
                self.backup / "db.sqlite3", "clipshelf_apikey_collections"), 1
        )
        self._restore_backup()
        con = sqlite3.connect(str(self.fresh_db))
        try:
            tables = {row[0] for row in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
        finally:
            con.close()
        self.assertIn("clipshelf_apikey", tables)
        self.assertIn("clipshelf_apikey_collections", tables)
        self.assertEqual(
            self._table_count(self.fresh_db, "clipshelf_apikey"), 0,
            "a restored key row would revive a pre-backup credential",
        )
        self.assertEqual(
            self._table_count(
                self.fresh_db, "clipshelf_apikey_collections"), 0,
            "an orphan scope row breaks the next schema migration",
        )
        self.assertEqual(
            self._foreign_key_check(self.fresh_db), [],
            "the published database must pass PRAGMA foreign_key_check",
        )

    def test_restore_revokes_a_key_that_has_no_binding_yet(self):
        # A backup taken before the binding existed (0012) holds key rows
        # with no bound_session_version. The session_version bump alone
        # cannot end those: the boot migrate (0013) binds every row that
        # remains to the owner's already bumped counter, so the delete is
        # the revocation. This test fails if the delete goes away.
        self._backup_library_holding_one_scoped_key()
        con = sqlite3.connect(str(self.backup / "db.sqlite3"))
        try:
            con.execute(
                "UPDATE clipshelf_apikey SET bound_session_version = NULL")
            con.commit()
        finally:
            con.close()
        self._restore_backup()
        # Emulate the boot migrate's backfill over the rows that remain,
        # against the published database.
        with override_settings(
            DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3",
                                   "NAME": str(self.fresh_db)}}):
            migration_0013 = import_module(
                "clipshelf.migrations.0013_apikey_bound_session_version")
            migration_0013.backfill_bound_session_version(apps, None)
        self.assertEqual(
            self._table_count(self.fresh_db, "clipshelf_apikey"), 0,
            "a restored pre-binding key row would be bound to the bumped "
            "counter and revive")
        self.assertEqual(
            self._foreign_key_check(self.fresh_db), [],
            "the published database must pass PRAGMA foreign_key_check")

    def test_restore_refuses_a_backup_with_dangling_rows(self):
        # A hand-edited or damaged backup can hold rows the reconciliation
        # cannot clean; publishing one would stop web and worker at their
        # next boot, so restore must refuse before anything is published.
        self._backup_library_holding_one_scoped_key()
        con = sqlite3.connect(str(self.backup / "db.sqlite3"))
        try:
            con.execute("PRAGMA foreign_keys = OFF")
            con.execute("DELETE FROM clipshelf_user")
            con.commit()
        finally:
            con.close()
        with override_settings(
            DATA_DIR=str(self.fresh),
            DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3",
                                   "NAME": str(self.fresh_db)}}):
            with self.assertRaises(CommandError) as caught:
                call_command(restore_cmd.Command(), "--input", str(self.backup))
        # The exact message pins the count, the row and both table names:
        # the reconciliation deletes the key and scope rows themselves, so
        # the one unreconciled violation is the ownerless personal
        # collection row (rowid 1 in this fresh fixture backup).
        self.assertEqual(
            str(caught.exception),
            "restore aborted: the backup database failed PRAGMA "
            "foreign_key_check (1 violation(s); first: row 1 in "
            "'clipshelf_collection' references 'clipshelf_user'); "
            "nothing was published")
        self.assertFalse(
            self.fresh_db.exists(), "refusal must precede publication")

    def test_schema_edit_on_restored_database_succeeds(self):
        self._backup_library_holding_one_scoped_key()
        self._restore_backup()
        # Django runs connection.check_constraints() at the end of every
        # SQLite schema edit, and cli.py migrates at every serve/worker
        # start: one orphan scope row stops both at their next boot. The
        # editor runs on a handler bound to the published file because the
        # runner's default alias stays on its own test database.
        handler = ConnectionHandler({
            "default": {"ENGINE": "django.db.backends.sqlite3",
                        "NAME": str(self.fresh_db)}})
        self.addCleanup(handler.close_all)
        state = ProjectState()
        new_state = state.clone()
        operation = db_migrations.CreateModel(
            name="RestoreProbe", fields=[("id", AutoField(primary_key=True))])
        operation.state_forwards("clipshelf", new_state)
        with handler["default"].schema_editor(atomic=True) as editor:
            operation.database_forwards("clipshelf", editor, state, new_state)


class CleanExecuteCountTests(SimpleTestCase):
    def test_execute_reports_exact_deleted_and_skipped_counts(self):
        tmp = Path(tempfile.mkdtemp(prefix="clipshelf-clean-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        staging = tmp / "staging"
        deletable = staging / "job-old"
        live = staging / "job-live"
        deletable.mkdir(parents=True)
        live.mkdir(parents=True)
        with override_settings(DATA_DIR=str(tmp)), \
                mock.patch.object(clean_cmd.worker, "staging_cleanup_candidates",
                                  side_effect=[[deletable, live], [deletable]]):
            output = io.StringIO()
            call_command("clean", "--execute", stdout=output)
        self.assertIn("deleted 1 candidate(s), skipped 1", output.getvalue())
