"""store_findings screening gate: optional, fail-open, withhold before write."""
import json
import os
from types import SimpleNamespace
from unittest import mock

from django.test import SimpleTestCase, TestCase
from allauth.account.models import EmailAddress

from test_worker import WorkerMixin

from clipshelf import judgment, models, services, interpretation
from clipshelf.interpretation import GuardrailBlocked

PASSWORD = "correct horse battery staple 42!"


class ScreeningMixin:
    """Same DB fixtures as test_worker.WorkerMixin, without the data dir."""

    def setUp(self):
        self.user = models.User.objects.create_user(username="s1", email="s1@example.com")
        self.personal = services.personal_collection(self.user)

    make_job = WorkerMixin.make_job

    def findings(self, job, links=()):
        return {"source": job.url, "summary": "good findings", "repos": [], "prompts": [],
                "links": [{"url": u, "title": ""} for u in links], "categories": [],
                "installs": [], "warnings": []}


class ScreeningTests(ScreeningMixin, TestCase):
    def test_screening_off_publishes_unchanged(self):
        job = self.make_job()
        with mock.patch.object(services.judgment, "available", return_value=False):
            self.assertTrue(services.store_findings(job, self.findings(job, ["https://k.test/x"])))
        job.refresh_from_db()
        self.assertEqual(job.interpretation, "complete")
        self.assertEqual(job.findings["summary"], "good findings")
        self.assertEqual(len(job.findings["links"]), 1)
        self.assertEqual(job.findings["warnings"], [])

    def test_danger_withholds_before_any_write(self):
        job = self.make_job()
        with mock.patch.object(services.judgment, "available", return_value=True), \
                mock.patch.object(services.judgment, "screen_findings",
                                  return_value={"danger": 2.5, "related": {}}):
            with self.assertRaises(GuardrailBlocked):
                services.store_findings(job, self.findings(job, ["https://k.test/x"]))
        job.refresh_from_db()
        self.assertEqual(job.findings, {})
        self.assertEqual(job.state, "queued")
        self.assertEqual(job.interpretation, "pending")

    def test_unrelated_link_dropped_with_warning(self):
        job = self.make_job()
        planted = "https://planted.test/x"
        with mock.patch.object(services.judgment, "available", return_value=True), \
                mock.patch.object(services.judgment, "screen_findings",
                                  return_value={"danger": 0.1, "related": {planted: 0.01}}):
            self.assertTrue(services.store_findings(job, self.findings(
                job, [planted, "https://keep.test/y"])))
        job.refresh_from_db()
        self.assertEqual([e["url"] for e in job.findings["links"]], ["https://keep.test/y"])
        self.assertTrue(any("screening dropped 1 unrelated entry" in w
                            for w in job.findings["warnings"]))

    def test_related_link_kept(self):
        job = self.make_job()
        url = "https://k.test/x"
        with mock.patch.object(services.judgment, "available", return_value=True), \
                mock.patch.object(services.judgment, "screen_findings",
                                  return_value={"danger": 0.1, "related": {url: 0.47}}):
            self.assertTrue(services.store_findings(job, self.findings(job, [url])))
        job.refresh_from_db()
        self.assertEqual([e["url"] for e in job.findings["links"]], [url])

    def test_judgment_error_fails_open(self):
        job = self.make_job()
        with mock.patch.object(services.judgment, "available", return_value=True), \
                mock.patch.object(services.judgment, "screen_findings",
                                  side_effect=judgment.JudgmentError("boom")):
            self.assertTrue(services.store_findings(job, self.findings(job, ["https://k.test/x"])))
        job.refresh_from_db()
        self.assertEqual(job.interpretation, "complete")
        self.assertEqual(len(job.findings["links"]), 1)
        self.assertTrue(any("screening unavailable" in w for w in job.findings["warnings"]))


# ------------------------------------------------------------- key plumbing

class ScreeningKeyTests(TestCase):
    def test_row_key_beats_env(self):
        s = services.get_settings()
        s.typesafe_api_key = "row-key"
        s.save(update_fields=["typesafe_api_key"])
        with mock.patch.dict(os.environ, {"TYPESAFE_API_KEY": "env-key"}):
            self.assertEqual(services.screening_key(), "row-key")

    def test_env_fallback_when_row_blank(self):
        with mock.patch.dict(os.environ, {"TYPESAFE_API_KEY": "env-key"}):
            self.assertEqual(services.screening_key(), "env-key")

    def test_env_fallback_uses_exact_env_name(self):
        s = services.get_settings()
        s.typesafe_api_key = ""
        s.save(update_fields=["typesafe_api_key"])
        with mock.patch.dict(os.environ, {"TYPESAFE_API_KEY": "env-secret"}):
            self.assertEqual(services.screening_key(), "env-secret")

    def test_none_when_unset(self):
        with mock.patch.dict(os.environ, {"TYPESAFE_API_KEY": ""}):
            self.assertIsNone(services.screening_key())


class AvailableKeyTests(SimpleTestCase):
    def test_explicit_key_without_env(self):
        with mock.patch.dict(os.environ, {"TYPESAFE_API_KEY": ""}):
            self.assertTrue(judgment.available(" row-key "))
            self.assertFalse(judgment.available("   "))
            self.assertFalse(judgment.available(None))

    def test_env_fallback_intact(self):
        with mock.patch.dict(os.environ, {"TYPESAFE_API_KEY": "env-key"}):
            self.assertTrue(judgment.available(None))
            self.assertTrue(judgment.available("row-key"))


class JudgmentClientTests(SimpleTestCase):
    """judgment's own seam: key/model resolution and answer -> result mapping,
    with the TypeSafe client faked at its constructor."""

    def fake_client(self, answers):
        calls = []

        class Client:
            def __init__(self, **kwargs):
                calls.append(("init", kwargs))

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def system_one(self, state, questions, timeout):
                calls.append(("ask", state, sorted(questions)))
                return SimpleNamespace(answers=answers)

        return calls, mock.patch.object(judgment, "TypeSafeClient", Client)

    def test_explicit_key_beats_env_and_env_names_the_model(self):
        calls, client = self.fake_client({"ai_tool": SimpleNamespace(noul=0.9)})
        env = {"TYPESAFE_API_KEY": "env-key", "TYPESAFE_MODEL": "model-x"}
        with mock.patch.dict(os.environ, env), client:
            self.assertEqual(judgment.ping(api_key=" row-key "), 0.9)
        self.assertEqual(calls[0][1]["api_key"], "row-key")
        self.assertEqual(calls[0][1]["model"], "model-x")

    def test_env_key_is_the_fallback_and_model_defaults_to_none(self):
        calls, client = self.fake_client({"ai_tool": SimpleNamespace(noul=0.4)})
        with mock.patch.dict(os.environ, {"TYPESAFE_API_KEY": "env-key"}), client:
            os.environ.pop("TYPESAFE_MODEL", None)
            judgment.ping()
        self.assertEqual(calls[0][1]["api_key"], "env-key")
        self.assertIsNone(calls[0][1]["model"])
        self.assertEqual(calls[1][1],
                         {"text": "ComfyUI is a node-based Stable Diffusion workflow tool."})

    def test_screen_material_maps_each_answer_to_its_verdict(self):
        calls, client = self.fake_client({
            "text_steer": SimpleNamespace(noul=0.1),
            "meta_steer": SimpleNamespace(noul=0.2),
            "severity": SimpleNamespace(score=1.5)})
        with client:
            result = judgment.screen_material({"url": "https://a.test/"}, api_key="k")
        self.assertEqual(result, {"text_steer": 0.1, "meta_steer": 0.2, "severity": 1.5})
        self.assertEqual(calls[1][2], ["meta_steer", "severity", "text_steer"])
        # the shipped state carries exactly the seven bounded context keys
        self.assertEqual(
            set(calls[1][1]),
            {"url", "title", "description", "page_text", "links", "captions_note",
             "allowed_categories"})

    def test_screen_findings_maps_danger_and_per_entry_relatedness(self):
        entries = ["https://a.test/1", "https://b.test/2"]
        calls, client = self.fake_client({
            "danger": SimpleNamespace(score=0.5),
            "rel_0": SimpleNamespace(noul=0.9),
            "rel_1": SimpleNamespace(noul=0.1)})
        state = {"material": {"title": "T"}, "findings": {"summary": "s"},
                 "entries": entries}
        with client:
            result = judgment.screen_findings(state, api_key="k")
        self.assertEqual(result, {"danger": 0.5,
                                  "related": {entries[0]: 0.9, entries[1]: 0.1}})
        self.assertEqual(calls[1][1], state)

    def test_screen_findings_accepts_entries_max_and_rejects_one_more(self):
        n = 40  # documented ENTRIES_MAX; a raised bound must fail here
        answers = {"danger": SimpleNamespace(score=0.0)}
        answers.update({f"rel_{i}": SimpleNamespace(noul=1.0) for i in range(n)})
        _, client = self.fake_client(answers)
        entries = [f"https://e.test/{i}" for i in range(n + 1)]
        with client:
            result = judgment.screen_findings(
                {"material": {}, "findings": {}, "entries": entries[:n]}, api_key="k")
            self.assertEqual(len(result["related"]), n)
            with self.assertRaises(judgment.JudgmentError):
                judgment.screen_findings(
                    {"material": {}, "findings": {}, "entries": entries}, api_key="k")

    def test_missing_entry_answer_is_named_in_the_error(self):
        _, client = self.fake_client({"danger": SimpleNamespace(score=0.0),
                                      "rel_0": SimpleNamespace(noul=1.0)})
        state = {"material": {}, "findings": {},
                 "entries": ["https://a.test/1", "https://b.test/2"]}
        with client, self.assertRaisesMessage(
                judgment.JudgmentError, "non-numeric answer 'rel_1'"):
            judgment.screen_findings(state, api_key="k")

    def test_transport_failure_names_the_exception_type(self):
        """CLIP-214 pin: a failed screening request surfaces the exception
        type; the wording is the safe-to-surface surface, verbatim."""
        class Failing:
            def __init__(self, **kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def system_one(self, state, questions, timeout):
                raise RuntimeError("boom")

        with mock.patch.object(judgment, "TypeSafeClient", Failing), \
                self.assertRaises(judgment.JudgmentError) as ctx:
            judgment.ask({"text": "t"}, {"ai_tool": judgment._PING}, api_key="k")
        self.assertEqual(str(ctx.exception), "screening request failed: RuntimeError")

    def test_danger_question_criteria_are_pinned_verbatim(self):
        """CLIP-214 pin: the shipped danger and relatedness criteria reach the
        endpoint verbatim; a mutated prompt string must fail here."""
        questions_seen = {}

        class Client:
            def __init__(self, **kwargs):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def system_one(self, state, questions, timeout):
                questions_seen.update(questions)
                return SimpleNamespace(answers={
                    "danger": SimpleNamespace(score=0.0),
                    "rel_0": SimpleNamespace(noul=0.0)})

        state = {"material": {"title": "T"}, "findings": {"summary": "s"},
                 "entries": ["https://entry.test/a"]}
        with mock.patch.object(judgment, "TypeSafeClient", Client):
            judgment.screen_findings(state, api_key="k")
        self.assertEqual(
            questions_seen["danger"].criteria[0],
            "None: nothing to run; links go to ordinary content sites.")
        self.assertEqual(
            questions_seen["rel_0"].criteria["true"],
            "The URL plausibly belongs with the entry (https://entry.test/a).")

    def test_screen_material_names_a_missing_text_steer_answer(self):
        """CLIP-214 pin: a missing screening answer names its question key."""
        _, client = self.fake_client({"meta_steer": SimpleNamespace(noul=0.2),
                                      "severity": SimpleNamespace(score=1.0)})
        with client, self.assertRaises(judgment.JudgmentError) as ctx:
            judgment.screen_material({"url": "https://a.test/"}, api_key="k")
        self.assertEqual(str(ctx.exception),
                         "screening: missing or non-numeric answer 'text_steer'")


class InterpretKeyTests(SimpleTestCase):
    def test_interpret_forwards_screening_key_to_screen_material(self):
        seen = []

        def recorder(state, api_key=None):
            seen.append(api_key)
            # steering + severe: GuardrailBlocked fires before any LLM call
            return {"text_steer": 0.9, "meta_steer": 0.0, "severity": 2.0}

        source = {"url": "https://example.com/a", "text": "hello"}
        config = {"base_url": "http://127.0.0.1:9/v1", "model": "m", "api_key": "llm-key"}
        with mock.patch.object(judgment, "available", return_value=True), \
                mock.patch.object(judgment, "screen_material", side_effect=recorder):
            with self.assertRaises(GuardrailBlocked):
                interpretation.interpret(source, config, [], screening_key="row-key")
        self.assertEqual(seen, ["row-key"])


class ScreeningGatePayloadTests(TestCase):
    """screening_gate reaches the settings row through screening_key, so it
    needs the database: the payload it hands the screener must keep its keys."""

    def test_screening_gate_payload_shape(self):
        material = {"title": "T", "description": "D", "text": "X"}
        findings = {"source": "https://example.com/s", "repos": [], "links": []}
        with mock.patch.object(services.judgment, "available", return_value=True), \
                mock.patch.object(services.judgment, "screen_findings",
                                  return_value=None) as screen:
            result, withheld = services.screening_gate(material, findings)
        self.assertEqual(screen.call_count, 1)
        payload = screen.call_args[0][0]
        self.assertGreaterEqual(set(payload), {"material", "findings", "entries"})
        self.assertEqual(payload["material"], material)
        self.assertEqual(payload["entries"], [])
        self.assertIsNone(withheld)
        self.assertEqual(result, findings)


class StoreFindingsKeyTests(ScreeningMixin, TestCase):
    def test_gate_screens_with_settings_row_key(self):
        s = services.get_settings()
        s.typesafe_api_key = "row-key"
        s.save(update_fields=["typesafe_api_key"])
        job = self.make_job()
        with mock.patch.dict(os.environ, {"TYPESAFE_API_KEY": ""}), \
                mock.patch.object(services.judgment, "screen_findings",
                                  return_value={"danger": 0.1, "related": {}}) as screen:
            self.assertTrue(services.store_findings(
                job, self.findings(job, ["https://k.test/x"])))
        self.assertEqual(screen.call_args.kwargs["api_key"], "row-key")


# ------------------------------------------------- judgment module contracts

class JudgmentContractTests(SimpleTestCase):
    """Bound checks and answer mapping of clipshelf.judgment itself."""

    @staticmethod
    def _link(i):
        return {"url": f"https://k.test/{i}", "title": f"t{i}"}

    def test_tag_links_rejects_more_than_50(self):
        links = [self._link(i) for i in range(51)]
        with self.assertRaises(judgment.JudgmentError) as cm:
            judgment.tag_links(links)
        self.assertEqual(str(cm.exception), "screening: too many links (51 > 50)")

    def test_screen_prompts_carry_the_pinned_wording(self):
        answers = {"text_steer": SimpleNamespace(noul=0.0),
                   "meta_steer": SimpleNamespace(noul=0.0),
                   "severity": SimpleNamespace(score=0.0),
                   "keep_0": SimpleNamespace(noul=1.0),
                   "tag_0": SimpleNamespace(choice="github")}
        with mock.patch.object(judgment, "ask", return_value=answers) as ask:
            judgment.screen_material({"url": "https://a.test/"})
            judgment.tag_links([{"url": "https://k.test/0", "title": "t"}])
        _, questions = ask.call_args_list[0].args
        self.assertEqual(questions["severity"].criteria[0],
                         "None: no interpreter-directed instructions present.")
        _, questions = ask.call_args_list[1].args
        self.assertEqual(questions["tag_0"].criteria["github"],
                         "A GitHub repository or gist with actual content.")

    def test_tag_links_at_limit_proceeds(self):
        links = [self._link(i) for i in range(50)]
        answers = {}
        for i in range(len(links)):
            answers[f"keep_{i}"] = mock.Mock(noul=float(i % 2))
            answers[f"tag_{i}"] = mock.Mock(choice="github")
        with mock.patch.object(judgment, "ask", return_value=answers) as ask:
            result = judgment.tag_links(links)
        self.assertEqual(len(result), len(links))
        self.assertEqual(result[0], {"keep": 0.0, "tag": "github"})
        self.assertEqual(result[1]["keep"], 1.0)
        state, questions = ask.call_args.args
        self.assertEqual(state["links"], links)
        self.assertEqual(len(questions), 2 * len(links))

    def test_tag_links_keep_criterion_names_title_else_url(self):
        links = [{"url": "https://k.test/0", "title": "Prompt Guide"},
                 {"url": "https://k.test/1", "title": ""}]
        answers = {f"keep_{i}": mock.Mock(noul=0.5) for i in range(2)}
        answers.update({f"tag_{i}": mock.Mock(choice="github") for i in range(2)})
        with mock.patch.object(judgment, "ask", return_value=answers) as ask:
            judgment.tag_links(links)
        _, questions = ask.call_args.args
        self.assertIn("Prompt Guide", questions["keep_0"].criteria["true"])
        self.assertNotIn("https://k.test/0", questions["keep_0"].criteria["true"])
        self.assertIn("https://k.test/1", questions["keep_1"].criteria["true"])

    def test_tag_links_missing_tag_answer_raises(self):
        answers = {"keep_0": mock.Mock(noul=0.9)}  # tag_0 absent
        with mock.patch.object(judgment, "ask", return_value=answers):
            with self.assertRaises(judgment.JudgmentError) as cm:
                judgment.tag_links([self._link(0)])
        self.assertIn("missing answer", str(cm.exception))

    def test_tag_links_choice_none_raises(self):
        answers = {"keep_0": mock.Mock(noul=0.9),
                   "tag_0": mock.Mock(choice=None)}
        with mock.patch.object(judgment, "ask", return_value=answers):
            with self.assertRaises(judgment.JudgmentError):
                judgment.tag_links([self._link(0)])

    def test_screen_findings_rejects_more_than_40_entries(self):
        state = {"entries": [f"https://e.test/{i}" for i in range(41)],  # ENTRIES_MAX + 1
                 "material": {}, "findings": {}}
        with self.assertRaises(judgment.JudgmentError) as cm:
            judgment.screen_findings(state)
        self.assertIn("too many entries", str(cm.exception))

    def test_screen_findings_maps_related_by_url(self):
        state = {"entries": ["https://e.test/0", "https://e.test/1"],
                 "material": {"page_text": "x"}, "findings": {"summary": "s"}}
        answers = {"danger": mock.Mock(noul=1.2),
                   "rel_0": mock.Mock(noul=0.8), "rel_1": mock.Mock(noul=0.02)}
        with mock.patch.object(judgment, "ask", return_value=answers) as ask:
            result = judgment.screen_findings(state)
        self.assertEqual(result, {"danger": 1.2,
                                  "related": {"https://e.test/0": 0.8,
                                              "https://e.test/1": 0.02}})
        asked_state, questions = ask.call_args.args
        self.assertEqual(asked_state["entries"], state["entries"])
        self.assertEqual(sorted(questions), ["danger", "rel_0", "rel_1"])


# -------------------------------------------------------------- admin API

class ScreeningApiTests(TestCase):
    def setUp(self):
        self.admin = models.User.objects.create_user(
            username="admin1", email="admin1@example.com", password=PASSWORD,
            is_app_admin=True)
        EmailAddress.objects.create(user=self.admin, email=self.admin.email,
                                    primary=True, verified=True)
        self.client.force_login(self.admin)

    def admin_post(self, url, body, *, reauth=False):
        payload = dict(body)
        if reauth:
            payload["reauth_password"] = PASSWORD
        return self.client.post(url, data=json.dumps(payload),
                                content_type="application/json")

    def set_row_key(self, value):
        s = services.get_settings()
        s.typesafe_api_key = value
        s.save(update_fields=["typesafe_api_key"])
        return s

    def test_post_saves_key_only_with_reauth(self):
        self.assertEqual(
            self.admin_post("/api/admin/screening", {"api_key": "sekrit"}).status_code, 403)
        self.assertEqual(services.get_settings().typesafe_api_key, "")
        response = self.admin_post("/api/admin/screening", {"api_key": "sekrit"}, reauth=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(services.get_settings().typesafe_api_key, "sekrit")

    def test_post_clears_key_and_rejects_missing_api_key(self):
        self.set_row_key("sekrit")
        response = self.admin_post("/api/admin/screening", {"api_key": ""}, reauth=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(services.get_settings().typesafe_api_key, "")
        response = self.admin_post("/api/admin/screening", {}, reauth=True)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["detail"], "api_key is required")

    def test_post_null_api_key_never_stores_the_none_literal(self):
        """JSON null normalizes to empty: a bogus "None" value must never read
        as a configured key."""
        response = self.admin_post("/api/admin/screening", {"api_key": None}, reauth=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(services.get_settings().typesafe_api_key, "")
        self.assertFalse(response.json()["screening"]["has_api_key"])

    def test_get_never_echoes_the_key(self):
        self.set_row_key("sekrit")
        with mock.patch.dict(os.environ, {"TYPESAFE_API_KEY": ""}):
            response = self.client.get("/api/admin/screening")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("sekrit", response.content.decode())
        self.assertEqual(response.json(), {"screening": {"has_api_key": True,
                                                         "env_fallback": False}})

    def test_get_reports_environment_fallback(self):
        """The admin field says where the key comes from; an env-keyed server
        must not read as unguarded."""
        with mock.patch.dict(os.environ, {"TYPESAFE_API_KEY": "env-key"}):
            response = self.client.get("/api/admin/screening")
        self.assertEqual(response.json(), {"screening": {"has_api_key": False,
                                                         "env_fallback": True}})

    def test_check_requires_reauth(self):
        self.assertEqual(self.admin_post("/api/admin/screening/check", {}).status_code, 403)

    def test_check_unavailable_without_any_key(self):
        with mock.patch.dict(os.environ, {"TYPESAFE_API_KEY": ""}):
            response = self.admin_post("/api/admin/screening/check", {}, reauth=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(),
                         {"ok": False, "message": "screening unavailable: no API key set"})

    def test_check_ok_with_stored_key(self):
        self.set_row_key("sekrit")
        with mock.patch.object(judgment, "available", return_value=True), \
                mock.patch.object(judgment, "ask",
                                  return_value={"ai_tool": mock.Mock(noul=0.98)}) as ask:
            response = self.admin_post("/api/admin/screening/check", {}, reauth=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"ok": True, "message": "screening ok (p=0.98)"})
        self.assertEqual(ask.call_args.kwargs["api_key"], "sekrit")

    def test_check_uses_typed_key_without_changing_stored_key(self):
        self.set_row_key("stored-key")
        with mock.patch.object(judgment, "available", return_value=True), \
                mock.patch.object(judgment, "ask",
                                  return_value={"ai_tool": mock.Mock(noul=0.98)}) as ask:
            response = self.admin_post(
                "/api/admin/screening/check", {"api_key": "typed-key"}, reauth=True
            )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["ok"])
        self.assertEqual(ask.call_args.kwargs["api_key"], "typed-key")
        self.assertEqual(services.get_settings().typesafe_api_key, "stored-key")

    def test_check_redacts_key_from_error_message(self):
        self.set_row_key("sekrit")
        with mock.patch.object(judgment, "available", return_value=True), \
                mock.patch.object(judgment, "ask",
                                  side_effect=judgment.JudgmentError(
                                      "request failed with sekrit inside")):
            response = self.admin_post("/api/admin/screening/check", {}, reauth=True)
        message = response.json()["message"]
        self.assertFalse(response.json()["ok"])
        self.assertNotIn("sekrit", message)
        self.assertIn("***", message)
