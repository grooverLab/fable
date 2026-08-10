"""The carder-down modal's backend: when it fires, and what it may claim.

A modal is the most intrusive surface in the product, so the interesting
assertions are all about RESTRAINT and HONESTY:

  1. It fires ONLY when carding cannot self-recover (no live free model). Not
     for a 429, not for one retired slug - ling-3.0-flash went paid on
     2026-08-06 and the rotation's fallthrough handled it silently, correctly.
  2. An UNKNOWN catalogue is not a blocked carder. Crying wolf on a wifi blip
     is how a modal gets trained-dismissed.
  3. Suggestions carry EVIDENCE, and an untested model is labelled untested
     rather than ranked silently beside a measured one.
  4. A pin only reorders FREE models; it can never become a spend decision.
"""
import os
import shutil
import tempfile
import unittest

from fable import cards as C
from fable import db as fdb
from fable import openrouter as O
from fable import paths
from fable import serve as S


class ModalBase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.home = os.environ.get("FABLE_HOME")
        os.environ["FABLE_HOME"] = self.dir
        self.dbpath = os.path.join(self.dir, "fable.db")
        fdb.connect(self.dbpath, create=True).close()
        self._ids = dict(O._FREE_IDS)

    def tearDown(self):
        O._FREE_IDS.clear()
        O._FREE_IDS.update(self._ids)
        if self.home is None:
            os.environ.pop("FABLE_HOME", None)
        else:
            os.environ["FABLE_HOME"] = self.home
        shutil.rmtree(self.dir, ignore_errors=True)

    def catalogue(self, ids):
        import time
        O._FREE_IDS.update(t=time.time(), ids=frozenset(ids))

    def trial(self, model, ok=4, total=4, grounded=0.97, verdict="pass",
              chars=491, ts="2026-08-10T00:00:00+00:00"):
        conn = fdb.connect(self.dbpath)
        try:
            conn.execute(
                "INSERT OR REPLACE INTO model_trials(model, ts, cards_ok, "
                "cards_total, coverage, grounded, survives, type_violations, "
                "secs, summary_chars, params, verdict) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (model, ts, ok, total, 8.5, grounded, 1.0, 0, 40.0, chars,
                 "", verdict))
            conn.commit()
        finally:
            conn.close()


class TestWhenItFires(ModalBase):
    def test_not_blocked_while_a_rotation_model_is_free(self):
        self.catalogue({C.FREE_ROTATION[0]})
        self.assertIsNone(S.carder_blocked_cause(self.dbpath))

    def test_blocked_when_every_rotation_model_left_the_free_tier(self):
        """The real 2026-08-06 shape, taken all the way: not one slug gone but
        all of them."""
        self.catalogue({"someone/else:free"})
        self.assertEqual(S.carder_blocked_cause(self.dbpath),
                         "no free model available")

    def test_unknown_catalogue_is_NOT_blocked(self):
        """Invariant 2. Not knowing what is free is not the same as knowing
        nothing is; an offline laptop must not raise a modal."""
        self.catalogue(set())
        self.assertIsNone(S.carder_blocked_cause(self.dbpath))


class TestSuggestions(ModalBase):
    def test_measured_models_outrank_untested_ones(self):
        self.catalogue({C.FREE_ROTATION[1], "zzz/unknown:free"})
        self.trial(C.FREE_ROTATION[1])
        out = S.api_cards_suggestions(self.dbpath, {})
        tiers = [s["tier"] for s in out["suggestions"]]
        self.assertEqual(tiers[0], "measured")
        self.assertIn("untested", tiers)
        self.assertLess(tiers.index("measured"), tiers.index("untested"))

    def test_a_measured_row_carries_its_numbers(self):
        """Invariant 3 — a suggestion without evidence is the modal inventing
        confidence."""
        self.catalogue({C.FREE_ROTATION[1]})
        self.trial(C.FREE_ROTATION[1])
        s = S.api_cards_suggestions(self.dbpath, {})["suggestions"][0]
        self.assertTrue(s["tested"])
        self.assertEqual(s["evidence"]["cards"], "4/4")
        self.assertEqual(s["evidence"]["grounded"], 97)
        self.assertEqual(s["evidence"]["verdict"], "pass")

    def test_an_untested_model_is_marked_untested(self):
        self.catalogue({"zzz/unknown:free"})
        s = [x for x in S.api_cards_suggestions(self.dbpath, {})["suggestions"]
             if x["model"] == "zzz/unknown:free"][0]
        self.assertFalse(s["tested"])
        self.assertIsNone(s["evidence"])

    def test_a_failed_trial_does_not_get_the_measured_tier(self):
        self.catalogue({C.FREE_ROTATION[1]})
        self.trial(C.FREE_ROTATION[1], ok=0, verdict="fail")
        out = S.api_cards_suggestions(self.dbpath, {})
        self.assertNotIn("measured", [s["tier"] for s in out["suggestions"]])

    def test_the_pinned_model_leads(self):
        self.catalogue({C.FREE_ROTATION[1], C.FREE_ROTATION[2]})
        paths.save_config({"carder_model_pin": C.FREE_ROTATION[2]})
        out = S.api_cards_suggestions(self.dbpath, {})
        self.assertEqual(out["suggestions"][0]["model"], C.FREE_ROTATION[2])
        self.assertEqual(out["suggestions"][0]["tier"], "pinned")


class TestPinIsNotASpendDecision(ModalBase):
    def test_pinning_a_free_model_works(self):
        self.catalogue({C.FREE_ROTATION[1]})
        S.post_settings(self.dbpath, {"carder_model_pin": C.FREE_ROTATION[1]})
        self.assertEqual(paths.load_config().get("carder_model_pin"),
                         C.FREE_ROTATION[1])

    def test_pinning_a_PAID_model_is_refused(self):
        """Invariant 4. The pin reorders free models; it must never become a
        back door around the spend guard."""
        self.catalogue({C.FREE_ROTATION[1]})
        with self.assertRaises(ValueError) as cm:
            S.post_settings(self.dbpath, {"carder_model_pin": "vendor/paid"})
        self.assertIn("not free", str(cm.exception))
        self.assertIsNone(paths.load_config().get("carder_model_pin"))

    def test_empty_clears_the_pin(self):
        """Caught a real bug: paths.save_config MERGES (cfg.update), so the
        first version popped the key from a local dict and the pin survived
        untouched — it would have overridden the rotation forever with no way
        to clear it from the UI. Clearing writes "" instead."""
        self.catalogue({C.FREE_ROTATION[1]})
        S.post_settings(self.dbpath, {"carder_model_pin": C.FREE_ROTATION[1]})
        S.post_settings(self.dbpath, {"carder_model_pin": ""})
        self.assertFalse(paths.load_config().get("carder_model_pin"))
        # and the suggestions endpoint must stop reporting a pinned tier
        self.catalogue({C.FREE_ROTATION[1]})
        out = S.api_cards_suggestions(self.dbpath, {})
        self.assertEqual(out["pinned"], "")
        self.assertNotIn("pinned", [s["tier"] for s in out["suggestions"]])


class TestBackfillHonesty(ModalBase):
    """The Backfill view claimed things that were not true. Each assertion here
    is one of those claims, pinned."""

    def test_run_refuses_an_unapproved_spending_provider_SYNCHRONOUSLY(self):
        """post_cards_run QUEUES a job and returns {"queued": True}; the carding
        happens later in a worker thread. So an unapproved provider used to be
        refused THERE - after the UI had already reported a started backfill
        that could never produce a single card. The refusal has to happen in the
        response, which is the only thing the button can see."""
        with self.assertRaises(ValueError) as cm:
            S.post_cards_run(self.dbpath, {"provider": "anthropic"})
        self.assertIn("not approved", str(cm.exception))
        with self.assertRaises(ValueError):
            S.post_cards_run(self.dbpath, {"provider": "claude-cli"})

    def test_spend_blocked_names_what_it_costs(self):
        """A refusal that does not say what would have been spent is not an
        honest refusal."""
        from fable import providers as P
        self.assertIsNone(P.spend_blocked("openrouter"))
        self.assertIsNone(P.spend_blocked("ollama"))
        self.assertIn("billable", P.spend_blocked("anthropic"))
        self.assertIn("subscription", P.spend_blocked("claude-cli"))

    def test_live_carding_can_be_turned_off(self):
        """LIVE_STATE["active"] was set True at import and assigned NOWHERE
        else: no endpoint, no flag, no control. The continuous carder could not
        be stopped short of killing the process, while /api/cards/stop toasted
        "backfill stopped" and left it running."""
        try:
            self.assertTrue(S.LIVE_STATE["active"])
            out = S.post_cards_live(self.dbpath, {"action": "pause"})
            self.assertFalse(out["active"])
            self.assertFalse(S.LIVE_STATE["active"])
            self.assertEqual(S.LIVE_STATE["status"], "off")
            self.assertTrue(S.post_cards_live(
                self.dbpath, {"action": "resume"})["active"])
        finally:
            S.LIVE_STATE["active"] = True      # module-level: restore for others

    def test_live_control_rejects_a_nonsense_action(self):
        with self.assertRaises(ValueError):
            S.post_cards_live(self.dbpath, {"action": "explode"})

    def test_stop_still_does_not_touch_live_carding(self):
        """Not a regression guard on the new switch - a guard on the SEPARATION.
        The bulk queue and the live worker are independent by design; a future
        'fix' that made stop kill live carding would silently change what that
        button means."""
        try:
            S.LIVE_STATE["active"] = True
            S.post_cards_stop(self.dbpath, {})
            self.assertTrue(S.LIVE_STATE["active"])
        finally:
            S.LIVE_STATE["active"] = True


def test_backfill_controls_await_the_response():
    """F1. Every backfill button used to fire apiPost and toast success on the
    next line. post() resolves to {} on a network failure, so a request that
    never landed still read "backfill started" - and that is what hid the
    provider refusal above. Each call must check a PROOF key from the handler,
    since {} is truthy and carries no .error."""
    import os
    dc = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                      "fable", "ui", "Fable Recall Modular.dc.html")
    src = open(dc, encoding="utf-8").read()
    i = src.index("const bfCtl=")
    block = src[i:i + 1500]
    for stray in ("this.apiPost('/api/cards/run'", "this.apiPost('/api/cards/stop'"):
        assert stray not in block, (
            "backfill control still calls apiPost directly — it must go through "
            "bfDo, which awaits and verifies a proof key")
    assert "bfDo(" in block, "the awaiting helper is gone"
    for proof in ("'queued'", "'stopped'", "'active'"):
        assert proof in block, "missing proof key %s — a {} response would " \
                               "otherwise read as success" % proof


class TestHealthIsAWindow(ModalBase):
    """The health dial read 13% while the carder ran at 99%.

    One retired slug did it: openai/gpt-oss-120b:free logged 126,719 attempts
    and 111,865 failures before OpenRouter killed it on 2026-07-26. A lifetime
    ratio can never recover from that - a flawless carder would need ~100,000
    more successes to shift it - so the panel reported a problem that ended
    weeks earlier as the current state. That is the same dishonesty as the
    older bug where a carder failing 86% of the time reported "idle", just
    pointing the other way."""

    def attempt(self, ok, ago_days, model="m"):
        conn = fdb.connect(self.dbpath)
        try:
            conn.execute(
                "INSERT INTO card_attempts(ts, provider, model, ok, reason) "
                "VALUES(datetime('now', ?), 'openrouter', ?, ?, NULL)",
                ("-%d days" % ago_days, model, 1 if ok else 0))
            conn.commit()
        finally:
            conn.close()

    def test_an_old_failure_storm_does_not_sink_todays_number(self):
        for _ in range(500):
            self.attempt(False, 60, "retired-slug")   # long dead
        for _ in range(99):
            self.attempt(True, 1)                     # healthy now
        self.attempt(False, 1)
        h = S.api_cards_health(self.dbpath, {})
        self.assertEqual(h["attempts"], 100)          # window only
        self.assertEqual(h["ok"], 99)
        self.assertEqual(h["lifetime_attempts"], 600)  # history still reported
        self.assertEqual(h["lifetime_ok"], 99)

    def test_the_window_is_named_so_it_cannot_be_read_as_all_time(self):
        h = S.api_cards_health(self.dbpath, {})
        self.assertEqual(h["window_days"], 7)
        self.assertEqual(S.api_cards_health(
            self.dbpath, {"days": ["30"]})["window_days"], 30)

    def test_a_junk_days_param_falls_back_rather_than_500ing(self):
        self.assertEqual(S.api_cards_health(
            self.dbpath, {"days": ["banana"]})["window_days"], 7)


class TestCircuitBreaker(ModalBase):
    """A model that can never produce a card must fall out of rotation.

    Measured 2026-08-10: nex-agi/nex-n2-pro:free logged 2,351 attempts and ZERO
    successes before it happened to leave the rotation. Every individual failure
    looked ordinary, so nothing ever concluded the model was dead.

    The sharp edge is the OPPOSITE case: openai/gpt-oss-120b:free owns 111,865
    failures - the most in the corpus - and must NOT trip, because it also had
    14,854 successes. A breaker that counts failures alone would disable the
    single most productive model fable ever used."""

    def att(self, model, ok, n=1, reason=None, ago_h=1):
        conn = fdb.connect(self.dbpath)
        try:
            for _ in range(n):
                conn.execute(
                    "INSERT INTO card_attempts(ts, provider, model, ok, reason) "
                    "VALUES(datetime('now', ?), 'openrouter', ?, ?, ?)",
                    ("-%d hours" % ago_h, model, 1 if ok else 0, reason))
            conn.commit()
        finally:
            conn.close()

    def open_set(self):
        conn = fdb.connect(self.dbpath)
        try:
            return C.breaker_open(conn)
        finally:
            conn.close()

    def test_a_model_that_never_succeeds_trips(self):
        self.att("dead/slug", False, C.BREAKER_MIN_FAILS, reason="other")
        self.assertIn("dead/slug", self.open_set())

    def test_one_success_keeps_it_closed_however_many_failures(self):
        """The gpt-oss-120b case, in miniature."""
        self.att("busy/slug", False, C.BREAKER_MIN_FAILS * 20, reason="other")
        self.att("busy/slug", True, 1)
        self.assertNotIn("busy/slug", self.open_set())

    def test_transient_failures_never_trip_it(self):
        """Rate limits and network faults are what the rotation already handles.
        Counting them was a real defect once (see _quarantined), and a breaker
        that trips on a 429 disables a healthy model during a busy hour."""
        for reason in ("rate-limit", "network", "db", "empty/overload"):
            self.att("flaky/slug", False, C.BREAKER_MIN_FAILS, reason=reason)
        self.assertNotIn("flaky/slug", self.open_set())

    def test_below_the_threshold_it_stays_closed(self):
        self.att("new/slug", False, C.BREAKER_MIN_FAILS - 1, reason="other")
        self.assertNotIn("new/slug", self.open_set())

    def test_it_heals_when_the_failures_age_out(self):
        """No stored state, no reset path — the window slides."""
        self.att("old/slug", False, C.BREAKER_MIN_FAILS, reason="other",
                 ago_h=C.BREAKER_WINDOW_HOURS + 5)
        self.assertNotIn("old/slug", self.open_set())

    def test_rotation_drops_a_tripped_model(self):
        live = C.FREE_ROTATION[0]
        self.att(live, False, C.BREAKER_MIN_FAILS, reason="other")
        conn = fdb.connect(self.dbpath)
        try:
            kept, tripped = C.usable_rotation(conn, C.FREE_ROTATION)
        finally:
            conn.close()
        self.assertNotIn(live, kept)
        self.assertIn(live, tripped)
        self.assertTrue(kept)

    def test_it_never_empties_the_rotation(self):
        """The breaker routes AROUND a dead model; it must not become an outage
        itself. An empty rotation produces no attempts, and no attempts is
        indistinguishable from a healthy idle carder — so if everything looks
        dead, keep trying and let the carder-down modal raise it."""
        for m in C.FREE_ROTATION:
            self.att(m, False, C.BREAKER_MIN_FAILS, reason="other")
        conn = fdb.connect(self.dbpath)
        try:
            kept, tripped = C.usable_rotation(conn, C.FREE_ROTATION)
        finally:
            conn.close()
        self.assertEqual(kept, list(C.FREE_ROTATION))
        self.assertEqual(tripped, set())


class TestKillSwitch(ModalBase):
    def test_shutdown_requires_confirm(self):
        """It ends the process. Nothing that final happens on a stray click."""
        with self.assertRaises(ValueError):
            S.post_shutdown(self.dbpath, {})


if __name__ == "__main__":
    unittest.main()
