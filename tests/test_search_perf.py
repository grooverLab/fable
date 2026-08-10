"""Guards for the two silent search defects found on the live index.

Both were invisible: a stopword query took 8-10s and returned noise, and the
vector arm returned [] on every query for hours because an Ollama 500 was
caught as URLError and swallowed. Neither failed, logged, or showed anything.
"""
import unittest

from fable.recall import _fts_query


class TestStopwordQueries(unittest.TestCase):
    """"the" matched 131,173 of 319,763 FTS rows (41%). Every match is
    bm25-scored and the per-result snippet then re-scans that posting list, so
    one stopword cost 8-10s to rank noise. The palette fires a query per
    keystroke, so it hits exactly these tokens first."""

    def test_stopword_only_query_is_refused(self):
        for q in ("the", "a", "of the", "and", "IS  THE "):
            self.assertIsNone(_fts_query(q),
                              "%r must not reach FTS - no signal, 41%% of the "
                              "corpus, seconds of work" % q)

    def test_stopwords_are_stripped_from_mixed_queries(self):
        got = _fts_query("the mute session")
        self.assertIsNotNone(got)
        self.assertNotIn('"the"', got)
        self.assertIn('"mute"', got)
        self.assertIn('"session"', got)

    def test_real_queries_are_untouched(self):
        self.assertEqual(_fts_query("mute"), '"mute"')
        self.assertEqual(_fts_query("graph bouncing"), '"graph" OR "bouncing"')

    def test_empty_query_still_returns_none(self):
        self.assertIsNone(_fts_query(""))
        self.assertIsNone(_fts_query("   "))


class TestEmbeddingHealthIsLoud(unittest.TestCase):
    """The vector arm failed COMPLETELY silently: HTTPError is a subclass of
    URLError, so an Ollama 500 hit `except URLError: return []` and search
    degraded to lexical-only with no log line and no UI signal."""

    def setUp(self):
        from fable import embeddings
        embeddings._HEALTH.update(ok=None, error=None, at=None, fails=0,
                                  backend=None)

    def test_health_reports_failure_instead_of_hiding_it(self):
        from fable import embeddings
        embeddings._mark(False, "ollama 500: llama-server has terminated")
        h = embeddings.health()
        self.assertIs(h["ok"], False)
        self.assertIn("llama-server", h["last_error"])
        self.assertEqual(h["fails"], 1)
        # The reason must NOT be published as `error`: fable-api.js discards any
        # response with a truthy `error` as a failed fetch, so honestly
        # reporting a problem made the client drop the payload and log a broken
        # endpoint. Reporting a failure must not look like one.
        self.assertNotIn("error", h)

    def test_consecutive_failures_are_counted(self):
        from fable import embeddings
        for _ in range(3):
            embeddings._mark(False, "boom")
        self.assertEqual(embeddings.health()["fails"], 3)
        embeddings._mark(True)
        self.assertEqual(embeddings.health()["fails"], 0)
        self.assertIs(embeddings.health()["ok"], True)

    def test_a_gpu_crash_says_a_reload_will_not_fix_it(self):
        """Unloading the MODEL cannot repair a dead MTLCompilerService, so the
        restart button must not imply it should have worked."""
        from fable.embeddings import _restart_hint
        hint = _restart_hint(
            'ollama 500: {"error":"llama-server process has terminated: '
            'MTLLibraryErrorDomain ... MTLCompilerService"}')
        # must be the GPU-specific wording, not the generic 500 fallback -
        # both mention the Ollama app, so asserting that alone passes even
        # when the GPU branch is deleted (this test was blind until fixed).
        self.assertIn("GPU layer", hint)
        self.assertIn("cannot repair", hint)

    def test_connection_refused_says_it_is_not_running(self):
        from fable.embeddings import _restart_hint
        self.assertIn("not running", _restart_hint("connection refused"))


if __name__ == "__main__":
    unittest.main()


class TestEmbeddingSupervision(unittest.TestCase):
    """`fable serve` already started ollama, yet the embedder was dead for
    hours. The boot check asked backend(), which only verifies /api/tags
    answers - so a daemon that listed the model and 500'd every embed passed as
    healthy. Reachable is not healthy."""

    def test_probe_exercises_the_real_path_not_just_reachability(self):
        import inspect
        from fable import embeddings
        src = inspect.getsource(embeddings.probe)
        self.assertIn("embed_texts", src,
                      "probe() must actually EMBED; checking /api/tags is what "
                      "let a dead embedder report healthy")

    def test_boot_gate_uses_probe_not_backend_alone(self):
        import inspect
        from fable import serve
        src = inspect.getsource(serve._ensure_ollama)
        self.assertIn("probe()", src,
                      "_ensure_ollama returned early on backend() alone, which "
                      "is how the wedged daemon survived every restart")

    def test_restart_escalates_from_model_to_daemon(self):
        """Unloading the model cannot repair a daemon-level GPU crash, so the
        restart path must escalate rather than give up."""
        import inspect
        from fable import embeddings
        self.assertTrue(hasattr(embeddings, "restart_daemon"))
        self.assertIn("restart_daemon",
                      inspect.getsource(embeddings.restart_backend))

    def test_daemon_restart_is_sigterm_not_sigkill(self):
        import inspect
        from fable import embeddings
        src = inspect.getsource(embeddings.restart_daemon)
        self.assertIn("signal.SIGTERM", src)
        # match the CALL, not the word: the docstring says "never SIGKILL",
        # so a bare substring check passes on prose and proves nothing.
        self.assertNotIn("signal.SIGKILL", src,
                         "ollama must get the chance to shut down cleanly")

    def test_supervisor_requires_two_failures_before_recycling(self):
        """One failure can be a transient timeout; recycling a possibly-shared
        daemon on a single blip would be worse than the bug."""
        import inspect
        from fable import serve
        src = inspect.getsource(serve._discover_loop)
        self.assertIn("restart_daemon", src, "no supervisor in the loop")
        self.assertIn('fails", 0) >= 2', src.replace("'", '"'))


class TestCarderFailureIsVisible(unittest.TestCase):
    """The carder failed 209 times against 35 successes in one day while the
    dashboard showed status "carding" and last_error null. Two causes: a run
    where every card failed to parse fell into `else: status = "idle"` - "nothing
    to do" - and threw stats["errors"] away; and last_error was a single flag, so
    ONE success wiped the record of a systemic failure."""

    def setUp(self):
        from fable import serve
        serve.LIVE_STATE.update(status="idle", last_error=None, fails=0, ok=0)

    def test_a_run_that_produced_nothing_but_errors_is_not_idle(self):
        import inspect
        from fable import serve
        src = inspect.getsource(serve._live_card_loop)
        self.assertIn('elif errs:', src,
                      "a run with errors and zero cards must not report idle")
        self.assertIn('status="failing"', src)

    def test_the_reason_travels_with_the_failure(self):
        import inspect
        from fable import serve
        src = inspect.getsource(serve._live_card_loop)
        # stats["errors"] was discarded entirely, so the UI had nothing to show.
        # It now travels as a READABLE reason rather than a raw dict repr - the
        # panel was rendering {'prompt_id': ..., 'error': "no JSON ... '……………'"}.
        self.assertIn("_carder_reason(errs[0])", src)
        self.assertIn("last_error=why", src)

    def test_failures_are_counted_not_just_flagged(self):
        """One success must not erase a systemic failure rate."""
        import inspect
        from fable import serve
        # Assert the DECLARATION, not the live dict: setUp seeds these keys, so
        # checking the dict passes even when the declaration is deleted - this
        # test was blind until that was fixed.
        mod = inspect.getsource(serve)
        decl = mod[mod.index("LIVE_STATE = {"):][:300]
        self.assertIn('"fails"', decl)
        self.assertIn('"ok"', decl)
        src = inspect.getsource(serve._live_card_loop)
        self.assertIn('fails=LIVE_STATE.get("fails", 0) + 1', src)

    def test_backfill_endpoint_publishes_the_counters(self):
        from fable import serve, paths
        live = serve.api_backfill_progress(paths.default_db(), {}).get("live") or {}
        for k in ("status", "last_error", "fails"):
            self.assertIn(k, live, "the UI reads live.%s" % k)

    def test_the_status_bar_shows_a_failing_carder(self):
        ui = open("/Users/anoopgrover/Desktop/Trading/01_Algos/00/fable/fable/"
                  "ui/Fable Recall Modular.dc.html", encoding="utf-8").read()
        self.assertIn("cdFailing", ui)
        self.assertIn("carding FAILING", ui,
                      "a failing carder rendered as 'live carding'")


class TestNotificationCentre(unittest.TestCase):
    """Every subsystem that broke this week broke SILENTLY and STAYED broken.
    The feed exists so a failure cannot hide behind a tab nobody opened."""

    def test_feed_reports_subsystem_health_and_recent_failures(self):
        from fable import serve, paths
        d = serve.api_notifications(paths.default_db(), {})
        for k in ("alerts", "health", "events", "unread", "worst"):
            self.assertIn(k, d)
        names = {h["name"] for h in d["health"]}
        for expected in ("semantic search", "carder", "disk"):
            self.assertIn(expected, names)

    def test_a_dead_embedder_becomes_an_actionable_alert(self):
        from fable import embeddings, serve, paths
        embeddings._mark(False, "ollama 500: llama-server has terminated")
        try:
            d = serve.api_notifications(paths.default_db(), {})
            alert = next((a for a in d["alerts"]
                          if a["kind"] == "embeddings"), None)
            self.assertIsNotNone(alert, "a dead embedder must raise an alert")
            self.assertEqual(alert["level"], "error")
            self.assertEqual(alert["action"], "restart-embeddings",
                             "an alert with no action is just a complaint")
            self.assertEqual(d["worst"], "error")
        finally:
            embeddings._mark(True)

    def test_a_failing_carder_becomes_an_alert(self):
        from fable import serve, paths
        serve.LIVE_STATE.update(status="failing", fails=7,
                                last_error="parse error")
        try:
            d = serve.api_notifications(paths.default_db(), {})
            a = next((x for x in d["alerts"] if x["kind"] == "carder"), None)
            self.assertIsNotNone(a)
            self.assertIn("7", a["title"], "the failure COUNT must be visible - "
                          "one success used to erase the whole history")
        finally:
            serve.LIVE_STATE.update(status="idle", fails=0, last_error=None)

    def test_since_returns_only_newer_events(self):
        """The bell needs an unread count without re-reading the whole feed."""
        from fable import serve, paths
        db = paths.default_db()
        full = serve.api_notifications(db, {})
        if not full["events"]:
            self.skipTest("no warn/error events on this corpus")
        newest = full["newest_id"]
        after = serve.api_notifications(db, {"since": [str(newest)]})
        self.assertEqual(after["events"], [],
                         "since=<newest> must return nothing new")

    def test_a_healthy_system_raises_no_alerts(self):
        """The panel must not cry wolf, or the dot becomes permanent and
        therefore ignorable.

        Runs against an EMPTY db, not the live one: this asserts a property of
        the code, and pointing it at the real database made it depend on
        whatever that machine happened to be doing - it began failing the
        moment a genuine quarantine appeared there, which is a true alert."""
        import os
        import shutil
        import tempfile
        from fable import db as _fdb, embeddings, serve
        d = tempfile.mkdtemp()
        try:
            dbp = os.path.join(d, "fable.db")
            _fdb.connect(dbp, create=True).close()
            embeddings._mark(True)
            serve.LIVE_STATE.update(status="active", fails=0, last_error=None)
            feed = serve.api_notifications(dbp, {})
            self.assertEqual([a for a in feed["alerts"]
                              if a["kind"] in ("embeddings", "carder")], [])
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_the_bell_lives_in_the_bottom_bar_and_polls_itself(self):
        ui = open("/Users/anoopgrover/Desktop/Trading/01_Algos/00/fable/fable/"
                  "ui/Fable Recall Modular.dc.html", encoding="utf-8").read()
        self.assertIn("noteToggle", ui)
        self.assertIn("this._noteTimer=setInterval", ui,
                      "notifications must arrive on their own")
        i = ui.index("this._noteTimer=setInterval")
        self.assertNotIn("setState", ui[i:i + 700],
                         "polling must not re-render the dashboard - that is "
                         "the cost just removed from the clock")


class TestCarderModelRotation(unittest.TestCase):
    """The rotation is ordered by MEASURED performance on the real card prompt,
    not by parameter count.

    The 2026-07-29 bake-off concluded the two biggest free models could not obey
    an output format, because both returned no JSON on every attempt. Re-measured
    2026-08-10 with reasoning DISABLED, nemotron-3-super-120b scored 4/4 on the
    same prompts. They were never ignoring the schema - they were spending the
    whole budget thinking and never reaching it. Size is still not a proxy for
    instruction-following, but a bake-off that leaves a reasoning model's
    defaults in place is measuring the defaults, not the model."""

    def test_the_rotation_leads_with_the_best_measured_model(self):
        from fable.cards import FREE_ROTATION
        self.assertEqual(FREE_ROTATION[0],
                         "nvidia/nemotron-3-super-120b-a12b:free")
        self.assertEqual(FREE_ROTATION[1], "nvidia/nemotron-nano-9b-v2:free")

    def test_reasoning_models_carry_the_params_that_make_them_work(self):
        """Promoting one of these WITHOUT its params silently reverts it to the
        0/9-fields behaviour that got it written off the first time."""
        from fable.cards import FREE_ROTATION, MODEL_PARAMS
        for m in ("nvidia/nemotron-3-super-120b-a12b:free",
                  "nvidia/nemotron-3-ultra-550b-a55b:free"):
            self.assertIn(m, FREE_ROTATION)
            self.assertEqual(MODEL_PARAMS[m], {"reasoning": {"enabled": False}})

    def test_a_slug_that_left_the_free_tier_is_not_in_the_rotation(self):
        """ling-3.0-flash led this list until OpenRouter priced it around
        2026-08-06. A rotation entry that is no longer free is a rotation entry
        the guard refuses on every call."""
        from fable.cards import FREE_ROTATION
        self.assertNotIn("inclusionai/ling-3.0-flash:free", FREE_ROTATION)

    def test_the_previously_failing_model_is_demoted_not_deleted(self):
        """It still works on 3 of 5 threads, so it earns a last-resort slot."""
        from fable.cards import FREE_ROTATION
        self.assertIn("openai/gpt-oss-20b:free", FREE_ROTATION)
        self.assertGreater(FREE_ROTATION.index("openai/gpt-oss-20b:free"), 1)

    def test_every_rotation_entry_is_free(self):
        """fable never spends money on its own - the whole rotation must stay
        inside the no-paid-spend guard. Priced against the live catalogue, so
        this test is what catches the NEXT slug to leave the free tier."""
        from fable.cards import FREE_ROTATION
        from fable.openrouter import free_model_ids, is_free_model
        if not free_model_ids():
            self.skipTest("OpenRouter catalogue unreachable - prices unknown")
        for m in FREE_ROTATION:
            self.assertTrue(is_free_model(m), m)

    def test_the_default_is_a_rotation_member_that_needs_no_params(self):
        """DEFAULT_MODEL is what a caller gets when it names no model, so it
        must work with nothing configured. It is deliberately NOT the rotation
        head any more: the head is the best carder and needs reasoning disabled,
        and a default that silently requires a parameter is a default that
        breaks for whoever forgets it."""
        from fable.cards import FREE_ROTATION, MODEL_PARAMS
        from fable.openrouter import DEFAULT_MODEL
        self.assertIn(DEFAULT_MODEL, FREE_ROTATION)
        self.assertNotIn(DEFAULT_MODEL, MODEL_PARAMS)

    def test_the_repair_retry_shrinks_the_prompt(self):
        """It used to append the scolding to the SAME prompt, making the retry
        LONGER than the attempt that just failed - guaranteeing an identical
        failure when the cause was prompt size."""
        import inspect
        from fable import cards
        src = inspect.getsource(cards.generate_card)
        self.assertIn("thread_text[:max(600, len(thread_text) // 2)]", src)
        self.assertNotIn('repair = (prompt + "', src,
                         "the repair must not reuse the full-size prompt")
