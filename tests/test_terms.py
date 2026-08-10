import os
import shutil
import tempfile
import unittest

from fable import db as fdb
from fable.extract import fts_extract_fn
from fable.indexer import index_vault
from fable.terms import (match_operatives, extract_targets, extract_wikilinks,
                         index_terms)
from tests.helpers import rec, write_jsonl


class TestOperatives(unittest.TestCase):
    def test_stem_variants_normalize(self):
        text = "I fixed the bug after investigating, now planning the refactor"
        ops = match_operatives(text)
        self.assertIn("fix", ops)
        self.assertIn("investigate", ops)
        self.assertIn("plan", ops)
        self.assertIn("refactor", ops)

    def test_decide_reject_pair(self):
        ops = match_operatives("we decided to use sqlite and rejected mongo")
        self.assertIn("decide", ops)
        self.assertIn("reject", ops)

    def test_plain_english_not_operatives(self):
        ops = match_operatives("the weather was nice and we walked home")
        self.assertEqual(dict(ops), {})


class TestTargets(unittest.TestCase):
    def test_paths_and_files(self):
        t = extract_targets(
            "see crates/vj-server/src/ws_voice.rs and /abs/etc/config.yaml "
            "plus standalone main.py")
        self.assertIn("crates/vj-server/src/ws_voice.rs", t)
        self.assertIn("/abs/etc/config.yaml", t)
        self.assertIn("main.py", t)

    def test_identifiers(self):
        t = extract_targets("call iter_records then ConnectionPool.acquire via "
                            "promptId and sled-zigzag")
        self.assertIn("iter_records", t)
        self.assertIn("ConnectionPool", t)
        self.assertIn("promptId", t)
        self.assertIn("sled-zigzag", t)

    def test_backtick_spans(self):
        t = extract_targets("run `fable thread p9 --budget 8000` to retrieve")
        self.assertIn("fable thread p9 --budget 8000", t)

    def test_plain_english_rejected(self):
        t = extract_targets("The Simple answer is that nothing here matters.")
        self.assertEqual(dict(t), {})


class TestWikilinks(unittest.TestCase):
    def test_extracted(self):
        self.assertEqual(extract_wikilinks("the [[ZigZag]] uses [[fix]]"),
                         ["ZigZag", "fix"])


class TestThreadConcepts(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.dbpath = os.path.join(self.dir, "fable.db")
        objs = []
        # thread p1: heavily about option chain rotation
        for i in range(6):
            objs.append(rec(f"a{i}", "p1", None, "user",
                            text="the option chain rotation needs strike "
                                 "selection and open interest filters"))
        # thread p2: heavily about zigzag pivots
        for i in range(6):
            objs.append(rec(f"b{i}", "p2", None, "user",
                            text="zigzag pivot depth and reversal threshold "
                                 "tuning for trend detection"))
        # thread p3: generic chatter
        objs.append(rec("c0", "p3", None, "user",
                        text="thanks, that looks good to me"))
        live = write_jsonl(os.path.join(self.dir, "live.jsonl"), objs)
        index_vault(self.dbpath, [], live_file=live, extract_fn=fts_extract_fn)

    def tearDown(self):
        shutil.rmtree(self.dir)

    def test_concepts_discriminate_threads(self):
        index_terms(self.dbpath, top_k=5)
        conn = fdb.connect(self.dbpath)
        p1 = [r[0] for r in conn.execute(
            "SELECT term FROM terms WHERE prompt_id='p1' AND kind='concept' "
            "ORDER BY score DESC").fetchall()]
        p2 = [r[0] for r in conn.execute(
            "SELECT term FROM terms WHERE prompt_id='p2' AND kind='concept' "
            "ORDER BY score DESC").fetchall()]
        conn.close()
        self.assertTrue(any("option chain" in t for t in p1), p1)
        self.assertTrue(any("zigzag" in t or "pivot" in t for t in p2), p2)
        # no cross-contamination at the top
        self.assertFalse(any("zigzag" in t for t in p1), p1)

    def test_operatives_and_targets_stored_per_thread(self):
        conn = fdb.connect(self.dbpath)
        conn.execute("DELETE FROM fts")
        conn.execute(
            "INSERT INTO fts(content, uuid, prompt_id, kind) VALUES(?,?,?,?)",
            ("I fixed sled_signals.rs after investigating", "z1", "p9", "text"))
        conn.commit()
        conn.close()
        index_terms(self.dbpath, top_k=5)
        conn = fdb.connect(self.dbpath)
        rows = {(r[0], r[1]) for r in conn.execute(
            "SELECT term, kind FROM terms WHERE prompt_id='p9'").fetchall()}
        conn.close()
        self.assertIn(("fix", "operative"), rows)
        self.assertIn(("investigate", "operative"), rows)
        self.assertIn(("sled_signals.rs", "target"), rows)

    def test_reindex_terms_idempotent(self):
        index_terms(self.dbpath, top_k=5)
        conn = fdb.connect(self.dbpath)
        n1 = conn.execute("SELECT COUNT(*) FROM terms").fetchone()[0]
        conn.close()
        index_terms(self.dbpath, top_k=5)
        conn = fdb.connect(self.dbpath)
        n2 = conn.execute("SELECT COUNT(*) FROM terms").fetchone()[0]
        conn.close()
        self.assertEqual(n1, n2)


    # ── the skip guard ────────────────────────────────────────────────────
    # index_terms is a FULL-corpus rebuild: 88.0s and 1,167 MB peak on the real
    # 1.6 GB index, run at boot and every 30 minutes whether anything changed or
    # not. It is skipped when its inputs are unchanged. Three failure modes here
    # are all SILENT, so each gets a test: the skip never firing (no gain), the
    # skip firing when it should not (terms go stale and search quietly ranks on
    # them), and a changed top_k serving another run's rows.

    def test_skip_fires_when_nothing_changed(self):
        first = index_terms(self.dbpath, top_k=5)
        self.assertFalse(first.get("skipped"), "first call must build")
        second = index_terms(self.dbpath, top_k=5)
        self.assertTrue(second.get("skipped"), "unchanged corpus must skip")
        self.assertEqual(first["terms"], second["terms"])
        self.assertEqual(first["threads"], second["threads"])

    def test_skip_leaves_the_table_byte_identical(self):
        index_terms(self.dbpath, top_k=5)
        conn = fdb.connect(self.dbpath)
        before = conn.execute("SELECT term, kind, prompt_id, count, score "
                              "FROM terms ORDER BY prompt_id, kind, term"
                              ).fetchall()
        conn.close()
        index_terms(self.dbpath, top_k=5)
        conn = fdb.connect(self.dbpath)
        after = conn.execute("SELECT term, kind, prompt_id, count, score "
                             "FROM terms ORDER BY prompt_id, kind, term"
                             ).fetchall()
        conn.close()
        self.assertEqual(before, after)

    def test_force_bypasses_the_skip(self):
        index_terms(self.dbpath, top_k=5)
        again = index_terms(self.dbpath, top_k=5, force=True)
        self.assertFalse(again.get("skipped"), "force must always rebuild")

    def test_a_new_record_busts_the_fingerprint(self):
        """Stale terms are the dangerous outcome: search and the scout rank on
        this table, so a missed rebuild degrades recall with nothing failing."""
        index_terms(self.dbpath, top_k=5)
        conn = fdb.connect(self.dbpath)
        conn.execute(
            "INSERT INTO records(uuid, prompt_id, type, role, ts, is_sidechain,"
            " file_id, lineno, offset, length, fidelity, text_bytes,"
            " has_images, block_kinds, session_id) VALUES"
            "('probe-uuid','p1','user','user','2026-07-28T00:00:00Z',0,1,99,0,"
            " 10,'full',10,0,'text','s')")
        conn.commit()
        conn.close()
        self.assertFalse(index_terms(self.dbpath, top_k=5).get("skipped"),
                         "a changed corpus must rebuild, not serve stale terms")

    def test_a_different_top_k_rebuilds(self):
        """top_k decides how many concepts survive per thread, so a cached run
        at another k is the wrong table."""
        index_terms(self.dbpath, top_k=5)
        self.assertFalse(index_terms(self.dbpath, top_k=9).get("skipped"))


if __name__ == "__main__":
    unittest.main()


class TestRebuildNeverPublishesEmpty(unittest.TestCase):
    """A rebuild must never expose a partially-filled terms table.

    The old code did `DELETE FROM terms; commit()` and THEN refilled in chunks.
    That commit published the empty state, and because the refill walks threads
    in per_thread order, a project whose threads land late stayed empty for most
    of the rebuild. Measured on a clone of the real 1.7 GB index: 142 of 327
    project-scoped facet polls returned EMPTY - a 13.7s blackout inside an 88s
    rebuild. A GLOBAL count never sees it (0/755 polls), because the expensive
    extraction happens before the delete; only project-scoped readers do.

    Nothing errored. recall.search's operative/target facets filter
    `prompt_id IN (SELECT ... FROM terms ...)`, so an empty table returns zero
    hits and the agent concludes there is no prior work and redoes it. Silent
    wrong answers are the worst failure mode for a memory tool.
    """

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.db = os.path.join(self.dir, "fable.db")
        conn = fdb.connect(self.db, create=True)
        # enough threads that a chunked refill spans several commits
        for t in range(60):
            pid = "p%02d" % t
            conn.execute(
                "INSERT INTO fts(uuid, prompt_id, kind, content) VALUES(?,?,?,?)",
                ("u%02d" % t, pid, "text",
                 "decided to refactor the loader and fix the parser %d" % t))
        conn.commit()
        conn.close()

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_a_reader_never_sees_an_empty_table_mid_rebuild(self):
        """The invariant, stated as a reader experiences it. Polls throughout a
        real rebuild and fails if the table is ever observed empty."""
        import sqlite3
        import threading
        index_terms(self.db)                       # seed a populated table
        before = sqlite3.connect(self.db).execute(
            "SELECT COUNT(*) FROM terms").fetchone()[0]
        self.assertGreater(before, 0, "fixture produced no terms to protect")

        stop = threading.Event()
        seen_empty = []

        def poll():
            c = sqlite3.connect("file:%s?mode=ro" % self.db, uri=True)
            while not stop.is_set():
                try:
                    if c.execute("SELECT COUNT(*) FROM terms").fetchone()[0] == 0:
                        seen_empty.append(1)
                except sqlite3.OperationalError:
                    # the table momentarily not existing is the same defect
                    seen_empty.append(1)
            c.close()

        th = threading.Thread(target=poll, daemon=True)
        th.start()
        try:
            index_terms(self.db, force=True)
        finally:
            stop.set()
            th.join(timeout=5)

        self.assertEqual(
            seen_empty, [],
            "a reader observed an EMPTY terms table during the rebuild - "
            "faceted recall returns zero hits with no error while this holds")

    def test_the_shadow_table_is_not_left_behind(self):
        """A leftover terms_new would silently double disk on every rebuild."""
        import sqlite3
        index_terms(self.db, force=True)
        c = sqlite3.connect(self.db)
        left = c.execute("SELECT name FROM sqlite_master WHERE name LIKE "
                         "'%terms_new%'").fetchall()
        c.close()
        self.assertEqual(left, [], "shadow table survived the swap")

    def test_the_prompt_index_survives_the_swap(self):
        """ALTER TABLE RENAME does not carry indexes; losing idx_terms_prompt
        would turn every per-thread term lookup into a scan."""
        import sqlite3
        index_terms(self.db, force=True)
        c = sqlite3.connect(self.db)
        idx = {r[0] for r in c.execute(
            "SELECT name FROM sqlite_master WHERE type='index' "
            "AND tbl_name='terms'")}
        c.close()
        self.assertIn("idx_terms_prompt", idx)
