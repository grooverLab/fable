"""Tests for the learning-loop synthesis: file-scoped recurring traps
(file_lessons / render_file_lessons) and the cross-session falter_map."""
import os
import tempfile
import shutil
import unittest

from fable import db as fdb, rules


class LearningLoopBase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.db = os.path.join(self.dir, "f.db")
        c = fdb.connect(self.db, create=True)   # real schema (cards/threads)
        c.commit()
        c.close()

    def tearDown(self):
        shutil.rmtree(self.dir)

    def _card(self, pid, sid, files, gotchas=(), lessons=()):
        import json
        c = fdb.connect(self.db)
        c.execute("INSERT INTO cards(prompt_id, files, gotchas, lessons,"
                  " created_at) VALUES(?,?,?,?,?)",
                  (pid, json.dumps(files), json.dumps(list(gotchas)),
                   json.dumps(list(lessons)), "2026-06-01"))
        c.execute("INSERT INTO threads(prompt_id, session_id) VALUES(?,?)",
                  (pid, sid))
        c.commit()
        c.close()


class TestFileLessons(LearningLoopBase):
    def test_recurring_trap_surfaces_oneoffs_silent(self):
        trap = "the running serve holds stale config so restart after a change"
        # same trap, two different threads → recurrence 2
        self._card("p1", "s1", ["fable/serve.py"], gotchas=[trap])
        self._card("p2", "s2", ["serve.py"], gotchas=[trap])
        # a one-off, single thread → must stay below the bar
        self._card("p3", "s1", ["serve.py"], gotchas=["a one-off detail"])
        rules.rebuild_file_lessons(self.db)        # populate the precompute table
        out = rules.file_lessons(self.db, "serve.py", min_recurrence=2)
        texts = [o["text"] for o in out]
        self.assertTrue(any("stale config" in t for t in texts))
        self.assertFalse(any("one-off" in t for t in texts))
        self.assertEqual(next(o for o in out
                              if "stale config" in o["text"])["recurrence"], 2)

    def test_unrelated_file_returns_nothing(self):
        self._card("p1", "s1", ["serve.py"], gotchas=["x recurred"])
        self._card("p2", "s2", ["serve.py"], gotchas=["x recurred"])
        rules.rebuild_file_lessons(self.db)
        self.assertEqual(rules.file_lessons(self.db, "other.py"), [])

    def test_render_block_and_silence(self):
        trap = "always refresh the files-row mtime after rewriting the file"
        self._card("p1", "s1", ["fat.py"], gotchas=[trap])
        self._card("p2", "s2", ["fable/fat.py"], gotchas=[trap])
        rules.rebuild_file_lessons(self.db)
        block = rules.render_file_lessons(self.db, "fat.py")
        self.assertIn("fable-lessons", block)
        self.assertIn("files-row mtime", block)
        # a file with no recurring traps → empty (no nagging)
        self.assertEqual(rules.render_file_lessons(self.db, "clean.py"), "")


class TestFalterMap(LearningLoopBase):
    def _rule(self, text, source, status, occ, sess):
        c = fdb.connect(self.db)
        c.execute(rules._RULES_DDL)
        c.execute("INSERT INTO rules(canonical_text, display_text, source, status,"
                  " occurrence_count, session_count) VALUES(?,?,?,?,?,?)",
                  (text.lower(), text, source, status, occ, sess))
        c.commit()
        c.close()

    def test_ranks_cross_session_and_flags_activation(self):
        self._rule("Read files first", "directive", "active", 25, 7)
        self._rule("Double check wiring", "directive", "candidate", 24, 3)
        self._rule("one off", "directive", "candidate", 5, 1)   # single session
        fm = rules.falter_map(self.db, min_sessions=2)
        texts = [x["text"] for x in fm]
        self.assertIn("Read files first", texts)
        self.assertIn("Double check wiring", texts)
        self.assertNotIn("one off", texts)            # single-session filtered
        # most session-spread first; activation flag honest
        self.assertEqual(fm[0]["text"], "Read files first")
        self.assertTrue(fm[0]["activated"])
        self.assertFalse(next(x for x in fm
                              if x["text"] == "Double check wiring")["activated"])


class TestDefragment(LearningLoopBase):
    def _rule(self, canon, display, status, occ):
        c = fdb.connect(self.db)
        c.execute(rules._RULES_DDL)
        c.execute("INSERT INTO rules(canonical_text, display_text, source, status,"
                  " occurrence_count, session_count, project_count, evidence,"
                  " first_seen, last_seen) VALUES(?,?,?,?,?,?,?,?,?,?)",
                  (canon, display, "directive", status, occ, 2, 1, "[]",
                   "2026-01-01", "2026-02-01"))
        c.commit()
        c.close()

    def test_folds_fragments_into_most_triaged_survivor(self):
        # three paraphrases of one rule: the CANDIDATE wave is biggest, but the
        # ACTIVE row must win (it carries the user's activation = the anchor)
        self._rule("read each file before editing", "Read each file before editing",
                   "active", 25)
        self._rule("read the file first before any edit", "Read the file first",
                   "candidate", 61)
        self._rule("read files before edits", "read files before edits",
                   "subthreshold", 4)
        # no embeddings in CI → force the cluster to exercise the merge logic
        orig = rules._embed_clusters
        rules._embed_clusters = lambda c, conn, sim=0.84, weights=None: [[0, 1, 2]]
        try:
            res = rules.defragment(self.db)
        finally:
            rules._embed_clusters = orig
        self.assertEqual(res, {"merged": 1, "removed": 2})
        c = fdb.connect(self.db)
        rows = c.execute("SELECT status, occurrence_count, display_text"
                         " FROM rules WHERE source='directive'").fetchall()
        c.close()
        self.assertEqual(len(rows), 1)                       # 3 folded → 1
        self.assertEqual(rows[0][0], "active")               # most-triaged survives
        self.assertEqual(rows[0][1], 25 + 61 + 4)            # occurrences summed
        self.assertEqual(rows[0][2], "Read each file before editing")  # survivor

    def test_no_backend_is_noop(self):
        # singletons (no embedding backend) must NOT merge unrelated rules
        self._rule("read each file first", "Read each file first", "active", 25)
        self._rule("write tests first", "Write tests first", "candidate", 10)
        self.assertEqual(rules.defragment(self.db), {"merged": 0, "removed": 0})
        c = fdb.connect(self.db)
        n = c.execute("SELECT COUNT(*) FROM rules WHERE source='directive'") \
             .fetchone()[0]
        c.close()
        self.assertEqual(n, 2)


if __name__ == "__main__":
    unittest.main()
