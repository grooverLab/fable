"""The incident ledger: what broke, what fable did, when it came back.

A notification list is a complaint stream. An incident is a NARRATIVE - cause,
remedy, outcome - and it must survive a restart, because the outages worth
knowing about happen while nobody is watching.
"""
import os
import shutil
import tempfile
import unittest

from fable import db as fdb, incidents


class TestIncidentLedger(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.db = os.path.join(self.dir, "fable.db")
        fdb.connect(self.db, create=True).close()

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_open_then_close_tells_the_whole_story(self):
        incidents.open_incident(self.db, "semantic search", "ollama 500")
        incidents.close_incident(self.db, "semantic search",
                                 "recycled the ollama daemon", "auto")
        s = incidents.recent(self.db)[0]["story"]
        for part in ("semantic search", "ollama 500",
                     "fable fixed it automatically",
                     "recycled the ollama daemon", "Back after"):
            self.assertIn(part, s, s)

    def test_reopening_while_down_does_not_spam(self):
        """A supervisor probing every 10 minutes must not create 60 incidents
        for one outage."""
        for _ in range(5):
            incidents.open_incident(self.db, "carder", "no JSON")
        self.assertEqual(len(incidents.recent(self.db)), 1)
        self.assertEqual(incidents.open_count(self.db), 1)

    def test_an_open_incident_says_it_is_still_down(self):
        incidents.open_incident(self.db, "carder", "no JSON from the model")
        row = incidents.recent(self.db)[0]
        self.assertTrue(row["open"])
        self.assertIn("STILL down", row["story"])

    def test_closing_nothing_invents_nothing(self):
        """A healthy probe must not manufacture a recovery story."""
        self.assertIsNone(
            incidents.close_incident(self.db, "carder", "fine", "auto"))
        self.assertEqual(incidents.recent(self.db), [])

    def test_resolution_is_attributed(self):
        """Without attribution a self-healing system is indistinguishable from
        a lucky one."""
        for who, phrase in (("auto", "fable fixed it automatically"),
                            ("manual", "you fixed it from the dashboard"),
                            ("self", "it recovered on its own")):
            incidents.open_incident(self.db, "sub-" + who, "down")
            incidents.close_incident(self.db, "sub-" + who, "did a thing", who)
        stories = " || ".join(r["story"] for r in incidents.recent(self.db))
        for _, phrase in (("auto", "fable fixed it automatically"),
                          ("manual", "you fixed it from the dashboard"),
                          ("self", "it recovered on its own")):
            self.assertIn(phrase, stories)

    def test_a_second_outage_after_recovery_is_a_new_incident(self):
        incidents.open_incident(self.db, "carder", "first")
        incidents.close_incident(self.db, "carder", "fixed", "auto")
        incidents.open_incident(self.db, "carder", "second")
        rows = incidents.recent(self.db)
        self.assertEqual(len(rows), 2)
        self.assertTrue(rows[0]["open"])
        self.assertFalse(rows[1]["open"])

    def test_a_broken_db_never_raises(self):
        """These calls sit inside supervisors; a ledger fault must never take
        down the thing it is observing."""
        bad = os.path.join(self.dir, "nope", "missing.db")
        self.assertIsNone(incidents.open_incident(bad, "x", "y"))
        self.assertEqual(incidents.recent(bad), [])
        self.assertEqual(incidents.open_count(bad), 0)


class TestCarderReasonIsReadable(unittest.TestCase):
    """The panel showed the raw error dict - prompt_id, quotes, and a wall of
    ellipsis characters - before the one fact that mattered."""

    def test_the_no_json_case_becomes_a_sentence(self):
        from fable.serve import _carder_reason
        r = _carder_reason({"prompt_id": "abc",
                            "error": "no JSON object in response: '………………'"})
        self.assertNotIn("prompt_id", r)
        self.assertIn("no JSON", r)
        self.assertNotIn("………", r)

    def test_rate_limits_and_timeouts_are_named(self):
        from fable.serve import _carder_reason
        self.assertIn("rate-limited", _carder_reason({"error": "HTTP 429"}))
        self.assertIn("timed out", _carder_reason({"error": "request timeout"}))


if __name__ == "__main__":
    unittest.main()


class TestTheFeedDoesNotCryWolf(unittest.TestCase):
    """An alert surface only works while everything on it is worth reading. A
    browser aborting an in-flight request - refreshed tab, superseded poll - is
    benign, and the code that logs it says so; at `warn` it reached the panel
    and sat beside real failures."""

    def test_client_disconnect_is_not_alarming(self):
        import inspect
        from fable import serve
        src = inspect.getsource(serve)
        i = src.index('"client disconnect"')
        line = src[max(0, i - 200):i]
        self.assertIn('"debug"', line,
                      "benign disconnects must not reach the warn/error feed")

    def test_the_feed_only_carries_warn_and_error(self):
        import inspect
        from fable import serve
        src = inspect.getsource(serve.api_notifications)
        self.assertIn("level IN ('warn','error')", src,
                      "debug/info noise must never reach the panel")


class TestBellSeverityReflectsNow(unittest.TestCase):
    """A bell that is red because something failed yesterday is a bell people
    stop looking at. Severity must describe the PRESENT; history belongs in the
    list, not in the colour."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.db = os.path.join(self.dir, "fable.db")
        fdb.connect(self.db, create=True).close()
        from fable import logs
        logs.log_event(self.db, "carder", "error", "old failure",
                       "happened long ago")

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _feed(self):
        from fable import embeddings, serve
        embeddings._mark(True)
        serve.LIVE_STATE.update(status="active", fails=0, last_error=None)
        return serve.api_notifications(self.db, {})

    def test_a_historical_error_does_not_light_the_bell(self):
        d = self._feed()
        self.assertTrue(any(e["level"] == "error" for e in d["events"]),
                        "the old failure should still be readable in the list")
        self.assertEqual(d["worst"], "ok",
                         "history must not colour the bell")
        self.assertEqual(d["unread"], 0)

    def test_an_open_incident_does_light_the_bell(self):
        incidents.open_incident(self.db, "carder", "still broken")
        d = self._feed()
        self.assertEqual(d["worst"], "error")
        self.assertEqual(d["open_incidents"], 1)
        self.assertGreaterEqual(d["unread"], 1)

    def test_closing_the_incident_clears_the_bell(self):
        incidents.open_incident(self.db, "carder", "broken")
        incidents.close_incident(self.db, "carder", "recovered", "auto")
        d = self._feed()
        self.assertEqual(d["worst"], "ok")
        self.assertEqual(d["open_incidents"], 0)

    def test_benign_disconnects_are_filtered_even_when_stored_as_warn(self):
        """Rows written BEFORE the demotion keep level='warn', so filtering by
        level alone leaves them in the panel forever."""
        from fable import logs
        logs.log_event(self.db, "serve", "warn", "client disconnect",
                       "GET /api/stats")
        d = self._feed()
        self.assertEqual(
            [e for e in d["events"] if "disconnect" in (e["title"] or "")], [],
            "a benign abort logged at warn must not reach the panel")
