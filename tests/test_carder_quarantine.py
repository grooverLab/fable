"""Retry is already automatic; the missing piece was a BOUND.

A failed thread stays uncarded and is naturally re-selected, which is what
makes recovery automatic. But nothing stopped it. Measured 2026-07-29: ONE
thread absorbed 221 of 234 failures in a day, retried 00:00 to 23:51, while
only 7 threads waited behind it. A poison pill, not a missing retry.

Quarantine is keyed on (thread, MODEL) so it is self-clearing: a thread set
aside for defeating one model is offered again the moment the rotation changes.
"""
import os
import shutil
import tempfile
import unittest

from fable import cards, db as fdb


class TestQuarantine(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.db = os.path.join(self.dir, "fable.db")
        fdb.connect(self.db, create=True).close()
        self.conn = fdb.connect(self.db)
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS card_attempts(id INTEGER PRIMARY KEY,"
            " ts TEXT, prompt_id TEXT, provider TEXT, model TEXT, ok INTEGER,"
            " reason TEXT)")
        self.model = cards.FREE_ROTATION[0]

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def _fail(self, pid, n, model=None, reason="parse"):
        for _ in range(n):
            self.conn.execute(
                "INSERT INTO card_attempts(prompt_id, model, ok, reason)"
                " VALUES(?,?,0,?)", (pid, model or self.model, reason))
        self.conn.commit()

    def _ok(self, pid, model=None):
        self.conn.execute(
            "INSERT INTO card_attempts(prompt_id, model, ok) VALUES(?,?,1)",
            (pid, model or self.model))
        self.conn.commit()

    def test_under_the_limit_is_still_retried(self):
        """Retrying failures is the CORRECT behaviour - do not break it."""
        self._fail("t1", cards.MAX_CARD_FAILS - 1)
        self.assertNotIn("t1", cards._quarantined(self.conn))

    def test_at_the_limit_it_is_set_aside(self):
        self._fail("t2", cards.MAX_CARD_FAILS)
        self.assertIn("t2", cards._quarantined(self.conn))

    def test_a_thread_that_ever_succeeded_is_never_quarantined(self):
        """One success proves it is cardable; later failures are transient."""
        self._fail("t3", cards.MAX_CARD_FAILS + 5)
        self._ok("t3")
        self.assertNotIn("t3", cards._quarantined(self.conn))

    def test_failures_under_a_RETIRED_model_do_not_quarantine(self):
        """THE POINT of keying on model: switching models must automatically
        re-offer the threads the old model could not handle, with no manual
        step and no permanent blacklist."""
        self._fail("t4", 50, model="openai/gpt-oss-120b:free")   # not in rotation
        self.assertNotIn("t4", cards._quarantined(self.conn))

    def test_failures_are_counted_per_model_not_pooled(self):
        """One failure against each of three models is not a poison pill."""
        for m in cards.FREE_ROTATION[:3]:
            self._fail("t5", 1, model=m)
        self.assertNotIn("t5", cards._quarantined(self.conn))

    def test_a_broken_attempts_table_never_blocks_carding(self):
        """The guard must fail OPEN: a quarantine fault must not stop the
        carder entirely, which would be worse than the bug it prevents."""
        self.conn.execute("DROP TABLE card_attempts")
        self.conn.commit()
        self.assertEqual(cards._quarantined(self.conn), set())


    def test_transient_faults_never_quarantine(self):
        """THE defect this guard shipped with. The first thread it set aside
        had four failures, ALL reason='network', and it carded perfectly in
        16.7s once offered again. Quarantine must mean "the model cannot handle
        this CONTENT", never "the wifi dropped"."""
        for r in ("network", "rate-limit", "db", "empty/overload"):
            self._fail("t-" + r, cards.MAX_CARD_FAILS + 2, reason=r)
            self.assertNotIn("t-" + r, cards._quarantined(self.conn),
                             "%r is infrastructure, not an unparseable thread" % r)

    def test_content_failures_still_quarantine(self):
        """The guard must still work - transient-only would disable it."""
        self._fail("t-parse", cards.MAX_CARD_FAILS, reason="parse")
        self.assertIn("t-parse", cards._quarantined(self.conn))

    def test_a_mix_counts_only_the_content_failures(self):
        self._fail("t-mix", 5, reason="network")
        self._fail("t-mix", cards.MAX_CARD_FAILS - 1, reason="parse")
        self.assertNotIn("t-mix", cards._quarantined(self.conn),
                         "network noise must not top up the content count")
        self._fail("t-mix", 1, reason="parse")
        self.assertIn("t-mix", cards._quarantined(self.conn))



if __name__ == "__main__":
    unittest.main()
