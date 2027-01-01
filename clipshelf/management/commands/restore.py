"""Restore a backup into an isolated data directory; refuses live overwrite.

Publication is crash-safe: the database and assets are first staged next to
their final locations (same volume, so publication is a rename, never a
partial in-place copy), the emptiness guard is rechecked under the exclusive
lock, an existing assets/ directory is renamed aside to assets.gen-<id>
(preserved intact — never deleted, never merged), and the database file is
swapped in last with one atomic rename. The database is the commit point: a
crash before it leaves no database behind, so rerunning restore always
retries safely. Failed or crashed attempts leave their staged files and
assets.gen-* directories on disk; cleanup is a manual operator decision.

Revocation reconciliation: a snapshot predates every post-backup account
disable, invitation revocation, and password change. Its django_session
rows would revive pre-revocation browser cookies and X-Session-Token
values. Restore bumps every session_version and drops every session row in
the staged copy, so restored credentials cannot validate. It also holds
every API key created before the backup, so restore drops every key row in
the staged copy and users create new keys afterwards. The snapshot also
holds every invitation link that was live at backup time, so a link revoked
after the backup comes back live. Restore expires every still-live signup
and collection invitation row in the staged copy, so no restored link
admits anyone. Invite again anyone who still needs access.

Restore cannot undo the snapshot's access state. Removed memberships and
disabled accounts come back as they were. A password changed after the
backup reverts to its snapshot value, so the old password works again.
Re-apply removals and disables, and reset passwords changed after the
backup, before serving (docs/operations.md).
"""
import json
import os
import shutil
import sqlite3
import time
import uuid
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connections
from django.utils import timezone

from clipshelf.management.locks import data_lock

ASSETS = "assets"

REQUIRED_SOURCE_TABLES = frozenset(
    {"django_migrations", "clipshelf_serversettings", "clipshelf_user"})


class Command(BaseCommand):
    help = ("Restore a clipshelf backup into the current (empty) data directory. "
            "Refuses to touch a live instance. Run only on an isolated instance "
            "with web/worker stopped. Expires every snapshot session and "
            "invitation link and bumps every session_version. Re-apply "
            "post-backup revocations, and reset passwords changed after the "
            "backup, before serving.")
    owns_data_lock = True

    def add_arguments(self, parser):
        parser.add_argument("--input", required=True, help="backup directory")
        parser.add_argument("--wait", type=float, default=30.0)

    def handle(self, *args, **options):
        backup = Path(options["input"])
        db_src = backup / "db.sqlite3"
        manifest_path = backup / "manifest.json"
        if not db_src.is_file() or not manifest_path.is_file():
            raise CommandError(f"not a clipshelf backup: {backup} (need db.sqlite3 + manifest.json)")
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise CommandError(
                f"not a clipshelf backup: unreadable manifest.json: {exc}") from exc
        if not isinstance(manifest, dict):
            raise CommandError(
                "not a clipshelf backup: manifest.json must contain a JSON object")

        secrets_needed = []
        secrets_path = backup / "SECRETS.json"
        if secrets_path.is_file():
            try:
                secrets = json.loads(secrets_path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                raise CommandError(
                    "not a clipshelf backup: unreadable SECRETS.json") from exc
            if not isinstance(secrets, dict) or any(
                    not isinstance(value, str) for value in secrets.values()):
                raise CommandError(
                    "not a clipshelf backup: SECRETS.json must contain an object "
                    "with string values")
            secrets_needed = list(secrets)

        # NAME can be a SQLite URI (":memory:" / "file:...?..." under Django's
        # test runner). Treating it as a path stages to garbage names and the
        # sqlite3 open creates a zero-byte "file" in the working directory.
        name = str(settings.DATABASES["default"]["NAME"])
        if name == ":memory:" or name.startswith("file:"):
            raise CommandError(
                f"refusing restore: database {name!r} is not a file-backed "
                "SQLite path; restore swaps the instance db.sqlite3 in place")
        target_db = Path(name)
        data_dir = Path(settings.DATA_DIR)
        tables = self._tables(target_db)
        if tables:
            raise CommandError(
                f"refusing live overwrite: {target_db} already contains "
                f"{tables} table(s); restore only into an empty data directory")

        # Stage complete copies before holding any lock; a failure here has
        # touched nothing published.
        data_dir.mkdir(parents=True, exist_ok=True)
        target_db.parent.mkdir(parents=True, exist_ok=True)
        token = f"{time.strftime('%Y%m%dT%H%M%S', time.gmtime())}-{uuid.uuid4().hex[:8]}"
        staged_db = target_db.with_name(target_db.name + f".restore-{token}")
        staged_assets = data_dir / f"restore-staging-{token}"
        has_assets = (backup / ASSETS).is_dir()
        try:
            # copyfile, never copy2: copystat would republish the backup's
            # (pre-0.11, world-readable) modes onto the staged copy.
            shutil.copyfile(db_src, staged_db)
            con = sqlite3.connect(str(staged_db))
            try:
                if con.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                    raise CommandError(
                        "not a clipshelf backup: db.sqlite3 failed SQLite quick_check")
                tables = {row[0] for row in con.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'")}
                missing = REQUIRED_SOURCE_TABLES - tables
                if missing:
                    raise CommandError(
                        "not a clipshelf backup: db.sqlite3 is missing required "
                        f"table(s): {', '.join(sorted(missing))}")
                # Reconcile revocations on the staged copy, before publication:
                # the snapshot still holds the django_session rows that would
                # revive pre-revocation browser cookies and X-Session-Token
                # values, and its session_version values predate every
                # post-backup disable or password change. Bump every
                # session_version (both auth hashes fold it in) and drop every
                # session row so restored credentials cannot validate. The
                # snapshot's access state itself — memberships, disabled
                # flags — is published unchanged; docs/operations.md tells the
                # operator to re-apply it. The snapshot also holds every
                # invitation link that was live at backup time: owner
                # revocation, member removal and admin disable all expire
                # links after the backup, and none of that history survives
                # into the live data. Expire every still-live invitation row
                # too, so no restored link admits anyone; the operator
                # re-invites instead.
                con.execute(
                    "UPDATE clipshelf_user SET session_version = "
                    "session_version + 1")
                if "django_session" in tables:
                    con.execute("DELETE FROM django_session")
                # The snapshot also holds every API key created before the
                # backup, including a key revoked after it: no tombstone
                # survives into the snapshot. The session_version bump above
                # ends the keys that carry a binding: the stored binding no
                # longer matches the owner's bumped counter. A row from a
                # backup taken before the binding existed carries none, and
                # migration 0013 binds the rows that remain to the already
                # bumped counter, so for those this delete is the
                # revocation. It also drops the rows at once instead of
                # leaving dead keys in Settings. The scope
                # rows
                # go first: this raw sqlite3 connection runs with foreign
                # keys off, so nothing cascades, and a leftover M2M row
                # would fail the foreign-key check Django runs at the end
                # of every SQLite schema edit — web and worker would die
                # at their next boot.
                if "clipshelf_apikey_collections" in tables:
                    con.execute("DELETE FROM clipshelf_apikey_collections")
                if "clipshelf_apikey" in tables:
                    con.execute("DELETE FROM clipshelf_apikey")
                # The staged copy is raw SQLite, so stamp expiry exactly as
                # this backend stores DateTimeField values: every liveness
                # check compares expires_at strings.
                now_sql = connections["default"].ops.adapt_datetimefield_value(
                    timezone.now())
                for table in ("clipshelf_invitation",
                              "clipshelf_collectioninvitation"):
                    if table in tables:
                        con.execute(
                            f"UPDATE {table} SET expires_at = ? "
                            "WHERE expires_at > ?", [now_sql, now_sql])
                # Refuse to publish a staged copy that would fail the
                # foreign-key check Django runs at the end of every SQLite
                # schema edit: one dangling row stops web and worker at
                # their next boot. Nothing is published on refusal.
                violations = con.execute("PRAGMA foreign_key_check").fetchall()
                if violations:
                    table, rowid, parent, _fk = violations[0]
                    raise CommandError(
                        "restore aborted: the backup database failed "
                        "PRAGMA foreign_key_check "
                        f"({len(violations)} violation(s); first: row "
                        f"{rowid!r} in {table!r} references {parent!r}); "
                        "nothing was published")
                con.commit()
            finally:
                con.close()
            if has_assets:
                shutil.copytree(backup / ASSETS, staged_assets,
                                copy_function=shutil.copyfile)
                for root, _dirs, _files in os.walk(staged_assets):
                    os.chmod(root, 0o700)  # private even without the pinned umask
        except sqlite3.Error as exc:
            raise CommandError(
                f"backup db.sqlite3 is not a readable SQLite database: {exc}") from exc
        except OSError as exc:
            raise CommandError(
                f"staging failed before anything was published: {exc}; leftover "
                f"staged files may remain at {staged_db} or {staged_assets}") from exc

        try:
            with data_lock(exclusive=True, timeout=options["wait"]):
                # Recheck under the lock: the pre-lock check cannot see a
                # server that populated the database after it.
                tables = self._tables(target_db)
                if tables:
                    raise CommandError(
                        f"refusing live overwrite: {target_db} already contains "
                        f"{tables} table(s); restore only into an empty data directory")
                for suffix in ("-wal", "-shm"):
                    target_db.with_name(target_db.name + suffix).unlink(missing_ok=True)
                # Generation cutover: whatever the target held is renamed
                # aside intact; the complete staged copy becomes assets/ in
                # one atomic rename.
                existing = data_dir / ASSETS
                if existing.exists() or existing.is_symlink():
                    os.rename(existing, data_dir / f"assets.gen-{token}")
                if has_assets:
                    os.rename(staged_assets, data_dir / ASSETS)
                connections.close_all()
                os.replace(staged_db, target_db)  # atomic commit: database appears last
        except TimeoutError as exc:
            raise CommandError(str(exc))
        except OSError as exc:
            raise CommandError(
                f"publication failed before the database swap: {exc}; any previous "
                f"assets/ directory was renamed aside (assets.gen-*, never deleted) "
                f"and rerunning restore retries safely") from exc

        instance_id = manifest.get("instance_id", "?")
        self.stdout.write(self.style.SUCCESS(
            f"restored backup from {manifest.get('created_at', '?')} "
            f"(instance_id={instance_id}, counts={manifest.get('counts', {})})"))
        self.stdout.write(self.style.WARNING(
            "snapshot sessions and live invitation links were expired, "
            "every session_version was bumped and every API key was "
            "removed; the snapshot's memberships, account states and "
            "passwords came back as they were — re-apply revocations made "
            "after the backup (removed members, disabled accounts), "
            "re-invite, reset passwords changed after the backup, and "
            "re-create API keys before serving"))
        self.stdout.write(
            "set these environment/config values before serving if not already: "
            + (", ".join(secrets_needed) if secrets_needed else "(none recorded)"))

    def _tables(self, target_db):
        """Count target user tables; an absent or zero-byte file is debris, not
        a live instance. A nonempty file SQLite cannot read is refused, never
        replaced: it may be a damaged but recoverable instance database."""
        if not target_db.exists():
            return 0
        con = sqlite3.connect(str(target_db))
        try:
            return con.execute(
                "SELECT count(*) FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%'").fetchone()[0]
        except sqlite3.DatabaseError as exc:
            raise CommandError(
                f"refusing restore: {target_db} exists but is not a readable "
                f"SQLite database ({exc}); it is left untouched for recovery. "
                "Move it aside manually to restore into this data directory") from exc
        finally:
            con.close()
