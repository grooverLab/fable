import http.server
import json
import os
import tempfile
import threading
import unittest

from fable.openrouter import chat, load_env, OpenRouterError


class MockHandler(http.server.BaseHTTPRequestHandler):
    """Scriptable responses: server.script is a list of (status, body_dict)."""

    def do_POST(self):
        self.server.requests.append({
            "path": self.path,
            "headers": dict(self.headers),
            "body": json.loads(self.rfile.read(
                int(self.headers["Content-Length"]))),
        })
        status, body = self.server.script.pop(0)
        payload = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *a):
        pass


def ok_body(content):
    return {"choices": [{"message": {"content": content}}]}


class MockServerBase(unittest.TestCase):
    def setUp(self):
        self.server = http.server.HTTPServer(("127.0.0.1", 0), MockHandler)
        self.server.script = []
        self.server.requests = []
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        os.environ["OPENROUTER_RPM"] = "100000"
        # PRIME the catalogue with this suite's fake slugs. is_free_model now
        # asks PRICE, not the name, so a made-up ':free' slug is correctly not
        # free — and without priming these tests would depend on the network and
        # on which slugs OpenRouter happens to be giving away today. Priming
        # keeps them offline and deterministic; the same trick was already used
        # by test_zero_priced_slug_without_free_suffix_is_allowed.
        import time as _t

        from fable import openrouter as _or
        from fable.cards import FREE_ROTATION
        self._or = _or
        self._free_saved = (_or._FREE_IDS["t"], _or._FREE_IDS["ids"])
        _or._FREE_IDS.update(t=_t.time(), ids=frozenset(
            {"test-model:free", "openai/gpt-oss-20b:free"} | set(FREE_ROTATION)))
        # Isolated home, with the two SPENDING providers pre-approved. Suites
        # built on this base test transport mechanics - headers, retries, the
        # claude-cli scratch config - not billing, and providers.complete now
        # refuses anthropic/claude-cli without per-model approval. The guard
        # itself is tested against a real config store in
        # TestNoAutonomousPaidSpend, so pre-approving here weakens nothing.
        import json as _json
        import tempfile as _tf
        self._home = _tf.mkdtemp()
        self._env_saved = dict(os.environ)
        os.environ["FABLE_HOME"] = self._home
        with open(os.path.join(self._home, "config.json"), "w") as f:
            _json.dump({"paid_models_approved":
                        ["anthropic:haiku", "claude-cli:haiku"]}, f)

    def tearDown(self):
        import shutil as _sh
        self._or._FREE_IDS.update(t=self._free_saved[0], ids=self._free_saved[1])
        os.environ.clear()
        os.environ.update(self._env_saved)
        _sh.rmtree(self._home, ignore_errors=True)
        self.server.shutdown()
        self.server.server_close()

    def call(self, **kw):
        # A slug priced at zero is required — chat() refuses billable models
        # unless the user approved that exact one. These tests exercise
        # retry/auth mechanics, not billing, so they use a primed fake slug.
        return chat([{"role": "user", "content": "hi"}],
                    model="test-model:free", api_key="test-key",
                    base_url=self.base, retry_wait=0.01, **kw)


class TestChat(MockServerBase):
    def test_success_returns_content_and_sends_auth(self):
        self.server.script = [(200, ok_body("hello back"))]
        out = self.call()
        self.assertEqual(out, "hello back")
        req = self.server.requests[0]
        self.assertEqual(req["headers"]["Authorization"], "Bearer test-key")
        self.assertEqual(req["body"]["model"], "test-model:free")

    def test_429_retried_then_succeeds(self):
        self.server.script = [(429, {"error": "rate"}),
                              (200, ok_body("after backoff"))]
        self.assertEqual(self.call(), "after backoff")
        self.assertEqual(len(self.server.requests), 2)

    def test_5xx_retried(self):
        self.server.script = [(502, {"error": "bad gw"}),
                              (200, ok_body("recovered"))]
        self.assertEqual(self.call(), "recovered")

    def test_4xx_raises_immediately(self):
        self.server.script = [(401, {"error": "bad key"})]
        with self.assertRaises(OpenRouterError):
            self.call()
        self.assertEqual(len(self.server.requests), 1)

    def test_retries_exhausted_raises(self):
        self.server.script = [(429, {})] * 4
        with self.assertRaises(OpenRouterError):
            self.call(retries=3)

    def test_missing_key_actionable_error(self):
        with self.assertRaises(OpenRouterError) as ctx:
            chat([{"role": "user", "content": "x"}], model="m",
                 api_key="", base_url=self.base)
        self.assertIn("OPENROUTER_API_KEY", str(ctx.exception))


class TestNoAutonomousPaidSpend(MockServerBase):
    """fable must never start spending money by itself. OpenRouter answers a
    retired free slug with 404 'use this slug instead: <paid slug>', so without
    this guard a fallback could silently switch to a billable model."""

    def tearDown(self):
        os.environ.pop("FABLE_ALLOW_PAID", None)
        super().tearDown()

    def test_paid_slug_refused_without_opt_in(self):
        os.environ.pop("FABLE_ALLOW_PAID", None)
        self.server.script = [(200, ok_body("should never be reached"))]
        with self.assertRaises(OpenRouterError) as ctx:
            chat([{"role": "user", "content": "hi"}],
                 model="openai/gpt-oss-120b", api_key="k",
                 base_url=self.base)
        self.assertIn("refusing", str(ctx.exception).lower())
        # refused BEFORE the network call — no request must have been sent
        self.assertEqual(len(self.server.requests), 0)

    def test_free_slug_allowed(self):
        os.environ.pop("FABLE_ALLOW_PAID", None)
        self.server.script = [(200, ok_body("free is fine"))]
        out = chat([{"role": "user", "content": "hi"}],
                   model="openai/gpt-oss-20b:free", api_key="k",
                   base_url=self.base, retry_wait=0.01)
        self.assertEqual(out, "free is fine")

    def test_zero_priced_slug_without_free_suffix_is_allowed(self):
        """':free' is a naming convention, not the truth — OpenRouter serves
        genuinely zero-priced slugs without it (openrouter/free, lyria previews).
        A suffix-only rule refused those while the dashboard listed them as free.
        Price decides; the catalogue cache is primed here so this stays offline."""
        os.environ.pop("FABLE_ALLOW_PAID", None)
        from fable import openrouter as _or
        import time as _t
        _or._FREE_IDS.update(t=_t.time(), ids=frozenset({"vendor/zero-priced"}))
        try:
            self.assertTrue(_or.is_free_model("vendor/zero-priced"))
            self.assertFalse(_or.is_free_model("vendor/billable"))
            self.server.script = [(200, ok_body("zero-priced is fine"))]
            out = chat([{"role": "user", "content": "hi"}],
                       model="vendor/zero-priced", api_key="k",
                       base_url=self.base, retry_wait=0.01)
            self.assertEqual(out, "zero-priced is fine")
        finally:
            _or._FREE_IDS.update(t=0.0, ids=frozenset())

    def test_catalogue_unreachable_falls_back_to_refusing(self):
        """Fail SAFE: if prices can't be fetched, an unsuffixed slug must be
        refused, never optimistically allowed."""
        os.environ.pop("FABLE_ALLOW_PAID", None)
        from fable import openrouter as _or
        _or._FREE_IDS.update(t=0.0, ids=frozenset())
        orig = _or.free_model_ids
        _or.free_model_ids = lambda *a, **k: frozenset()   # simulate offline
        try:
            self.assertFalse(_or.is_free_model("vendor/unknown"))
            self.assertTrue(_or.is_free_model("vendor/x:free"))  # suffix still ok
        finally:
            _or.free_model_ids = orig

    def test_a_repriced_free_suffixed_slug_is_refused(self):
        """THE hole this guard had. is_free_model used to return True for
        anything ending ':free' WITHOUT checking price, so a slug that kept its
        suffix after OpenRouter moved it off the free tier still read as free.
        Live on 2026-08-10: inclusionai/ling-3.0-flash:free was priced by the
        catalogue and was also the DEFAULT model. Only OpenRouter's habit of
        404-ing a retired slug kept it from billing - their behaviour, not ours."""
        import time as _t
        self._or._FREE_IDS.update(t=_t.time(),
                                  ids=frozenset({"vendor/still-free:free"}))
        self.assertFalse(self._or.is_free_model("vendor/went-paid:free"))
        self.server.script = [(200, ok_body("must never be reached"))]
        with self.assertRaises(OpenRouterError):
            chat([{"role": "user", "content": "hi"}],
                 model="vendor/went-paid:free", api_key="k", base_url=self.base)
        self.assertEqual(len(self.server.requests), 0)

    def test_blanket_env_optin_no_longer_grants_permission(self):
        """FABLE_ALLOW_PAID used to permit EVERY paid model at once. A single
        env var set once in a shell is invisible at the moment money is spent
        and cannot be revoked from the UI, so it now grants nothing and the
        error says where the real control is."""
        os.environ["FABLE_ALLOW_PAID"] = "1"
        self.server.script = [(200, ok_body("must never be reached"))]
        with self.assertRaises(OpenRouterError) as ctx:
            chat([{"role": "user", "content": "hi"}],
                 model="openai/gpt-oss-120b", api_key="k", base_url=self.base)
        self.assertIn("Settings", str(ctx.exception))
        self.assertEqual(len(self.server.requests), 0)

    def test_paid_slug_allowed_only_after_per_model_approval(self):
        """The approval path, end to end through the real config store - not by
        patching the guard, which would prove only that the guard can be
        patched. Approving one model must not approve any other."""
        import shutil
        import tempfile

        from fable import paths
        d = tempfile.mkdtemp()
        env = dict(os.environ)
        os.environ["FABLE_HOME"] = d
        try:
            paths.save_config({"paid_models_approved": ["vendor/approved"]})
            self.server.script = [(200, ok_body("approved by the user"))]
            out = chat([{"role": "user", "content": "hi"}],
                       model="vendor/approved", api_key="k",
                       base_url=self.base, retry_wait=0.01)
            self.assertEqual(out, "approved by the user")
            with self.assertRaises(OpenRouterError):      # a DIFFERENT paid slug
                chat([{"role": "user", "content": "hi"}],
                     model="vendor/not-approved", api_key="k",
                     base_url=self.base)
        finally:
            os.environ.clear()
            os.environ.update(env)
            shutil.rmtree(d, ignore_errors=True)


class TestPerModelParams(MockServerBase):
    """chat(params=...) exists because reasoning models spend their whole budget
    thinking and return no JSON. nemotron-3-super-120b went from 0/9 fields to
    4/4 cards on identical prompts purely by sending reasoning.enabled=False."""

    def test_params_reach_the_request_body(self):
        self.server.script = [(200, ok_body("ok"))]
        self.call(params={"reasoning": {"enabled": False}})
        self.assertEqual(self.server.requests[0]["body"]["reasoning"],
                         {"enabled": False})

    def test_params_cannot_override_the_named_arguments(self):
        """A stray params entry must not be able to swap the model or drop the
        messages - that would turn a config typo into a call to something else."""
        self.server.script = [(200, ok_body("ok"))]
        self.call(params={"model": "vendor/somewhere-else", "messages": []})
        body = self.server.requests[0]["body"]
        self.assertEqual(body["model"], "test-model:free")
        self.assertTrue(body["messages"])

    def test_no_params_sends_the_same_body_as_before(self):
        self.server.script = [(200, ok_body("ok"))]
        self.call()
        self.assertEqual(set(self.server.requests[0]["body"]),
                         {"model", "messages", "max_tokens", "temperature"})


class TestLoadEnv(unittest.TestCase):
    def test_loads_without_overriding(self):
        fd, path = tempfile.mkstemp()
        with os.fdopen(fd, "w") as f:
            f.write("# comment\nFOO_TEST_VAR=from_file\n"
                    "EXISTING_TEST_VAR=file_value\nBAD LINE\n")
        os.environ.pop("FOO_TEST_VAR", None)
        os.environ["EXISTING_TEST_VAR"] = "real_env"
        try:
            load_env(path)
            self.assertEqual(os.environ["FOO_TEST_VAR"], "from_file")
            self.assertEqual(os.environ["EXISTING_TEST_VAR"], "real_env")
        finally:
            os.environ.pop("FOO_TEST_VAR", None)
            os.environ.pop("EXISTING_TEST_VAR", None)
            os.unlink(path)


if __name__ == "__main__":
    unittest.main()
