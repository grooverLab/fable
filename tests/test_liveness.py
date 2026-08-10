"""Liveness must be real, per-session, and never cached.

The prune picker's live/cooled badge derived from `last_ts`, the INDEXED
timestamp, which only advances when the Stop hook fires. During a long agent
turn it lags MINUTES, so a session Claude was writing to right now rendered
"12m ago - COOLED" - the recorded incident.

It was fixed once, in /api/prune/analyze, which answers for ONE session: the
selected one. Every other row in the picker kept using the lagging timestamp, so
selecting a different session left the previously-live one reading cooled. A
per-session endpoint cannot answer a list - that is one fetch per row, and rows
nobody clicked would stay unknown forever. So /api/projects stamps the file's
real mtime on EVERY session it lists.

The invariants, each asserted below:

  1. EVERY listed session carries the field - the whole point is that unclicked
     rows are correct too.
  2. Liveness is computed OUTSIDE the 20s response cache. It is a 60s window, so
     a cached flag could report a cooled session as live for a third of it.
  3. A session whose file is gone is NOT live, and says so with None rather than
     a fabricated age.
  4. Client and server agree on the window. The badge used 5 minutes while the
     server slimmed at 60s, so the UI called sessions LIVE that the server would
     already rewrite.
"""
import os
import shutil
import tempfile
import time
import unittest

from fable import db as fdb
from fable import serve as S


class LivenessBase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.dbpath = os.path.join(self.dir, "fable.db")
        self.fresh = os.path.join(self.dir, "fresh.jsonl")
        self.stale = os.path.join(self.dir, "stale.jsonl")
        for p in (self.fresh, self.stale):
            open(p, "w").write("{}\n")
        old = time.time() - 3600
        os.utime(self.stale, (old, old))

        conn = fdb.connect(self.dbpath, create=True)
        try:
            for sid, path in (("s-live", self.fresh), ("s-cool", self.stale),
                              ("s-gone", os.path.join(self.dir, "nope.jsonl"))):
                conn.execute(
                    "INSERT OR REPLACE INTO sessions(session_id, project, title,"
                    " live_path) VALUES(?,?,?,?)", (sid, "alpha", sid, path))
            conn.commit()
        finally:
            conn.close()
        S._PROJECTS_CACHE.clear()

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)
        S._PROJECTS_CACHE.clear()

    def sessions(self):
        out = {}
        for p in S.api_projects(self.dbpath, {}):
            for s in p.get("sessions") or []:
                out[s["session_id"]] = s
        return out


class TestEverySessionIsStamped(LivenessBase):
    def test_every_row_carries_liveness(self):
        """Invariant 1."""
        for sid, s in self.sessions().items():
            self.assertIn("live", s, sid)
            self.assertIn("seconds_since_modified", s, sid)

    def test_a_just_touched_file_is_live(self):
        s = self.sessions()["s-live"]
        self.assertTrue(s["live"])
        self.assertLess(s["seconds_since_modified"], S.LIVE_WINDOW_S)
        self.assertGreater(s["cooldown_remaining"], 0)

    def test_an_hour_old_file_is_cooled(self):
        s = self.sessions()["s-cool"]
        self.assertFalse(s["live"])
        self.assertGreater(s["seconds_since_modified"], S.LIVE_WINDOW_S)
        self.assertEqual(s["cooldown_remaining"], 0)

    def test_a_missing_file_is_not_live_and_says_so(self):
        """Invariant 3 - None, not a fabricated age. A pruned-away file must not
        read as 'modified 0 seconds ago', which is what a 0 default would do."""
        s = self.sessions()["s-gone"]
        self.assertFalse(s["live"])
        self.assertIsNone(s["seconds_since_modified"])


class TestCacheDoesNotFreezeLiveness(LivenessBase):
    def test_a_cache_hit_still_reports_fresh_liveness(self):
        """Invariant 2, the one a refactor is most likely to break: moving the
        stamp inside the cached payload is the obvious simplification and it
        silently freezes the badge for the cache's lifetime."""
        first = self.sessions()["s-live"]
        self.assertTrue(first["live"])

        # Age the file past the window WITHOUT touching the cache.
        old = time.time() - 3600
        os.utime(self.fresh, (old, old))

        second = self.sessions()["s-live"]          # served from _PROJECTS_CACHE
        self.assertFalse(second["live"],
                         "liveness was cached; it must be recomputed per call")
        self.assertGreater(second["seconds_since_modified"], S.LIVE_WINDOW_S)

    def test_the_expensive_query_is_still_cached(self):
        """The stamp must not defeat the cache it sits outside of."""
        self.sessions()
        self.assertTrue(S._PROJECTS_CACHE, "the projects payload stopped caching")


class TestWindowAgreesWithTheServer(LivenessBase):
    def test_analyze_and_projects_use_the_same_window(self):
        """Invariant 4. api_prune_analyze decides `active` on the same constant,
        so a session cannot be LIVE in the picker and slimmable in the panel."""
        src = open(os.path.join(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))), "fable", "serve.py"),
            encoding="utf-8").read()
        self.assertIn("LIVE_WINDOW_S = 60", src)
        i = src.index("def api_prune_analyze")
        body = src[i:i + 1200]
        self.assertIn("LIVE_WINDOW_S", body,
                      "analyze hardcodes its own window; it must share the "
                      "constant or the two surfaces drift apart")


if __name__ == "__main__":
    unittest.main()
