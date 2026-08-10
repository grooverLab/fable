"""file_touches — the Files surface's answer, derived ONCE at index time.

Before this table, edited_files() re-derived {path: touch_count} on every read:
a full scan of the FTS table (`content LIKE '%Edit%'` cannot use a full-text
index) plus a seek+read+json.loads of every matching record span. Measured on a
438k-record archive: 6.8s. Its memo keyed on COUNT(*) FROM records, which
changes on EVERY indexed turn, so the memo went cold exactly while someone was
working - the dashboard was fast when idle and slow when in use.

The invariants that make the swap safe, and that a refactor is most likely to
break, are all asserted below:

  1. PARITY - the materialized answer equals the legacy scan's answer. The
     legacy scan is kept as both the fallback and the backfill's own source
     precisely so the two cannot drift.
  2. READINESS IS A FLAG, NOT EMPTINESS - the moment the indexer starts writing
     touch rows the table is non-empty but covers only records indexed since.
     Serving that would report a handful of files instead of thousands, so the
     fast path must stay off until the backfill says coverage is complete.
  3. NO DOUBLE COUNTING - re-indexing a record, or re-running the backfill,
     must not inflate a file's count.
  4. ORPHANS DO NOT COUNT - reconcile forgets records whose last copy vanished;
     a touch row left behind must not keep inflating that file's total.
"""
import os
import shutil
import tempfile
import unittest

from fable import db as fdb
from fable import filetime as F
from fable.extract import fts_extract_fn
from fable.indexer import index_vault, scan_file_touches
from tests.helpers import rec, tool_use_block, write_jsonl


def _b(r, blocks):
    r["message"]["content"] = blocks
    return r


class TouchBase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.dbpath = os.path.join(self.dir, "fable.db")
        objs = [
            rec("u0", "p1", None, "user", "2026-05-01T10:00:00Z",
                text="write the loader"),
            _b(rec("a0", None, "u0", "assistant", "2026-05-01T10:01:00Z"),
               [tool_use_block("t0", "Write",
                               {"file_path": "/repo/src/loader.py",
                                "content": "def load():\n    pass\n"})]),
            _b(rec("a1", None, "a0", "assistant", "2026-05-01T10:02:00Z"),
               [tool_use_block("t1", "Edit",
                               {"file_path": "/repo/src/loader.py",
                                "old_string": "pass", "new_string": "return 1"})]),
            _b(rec("a2", None, "a1", "assistant", "2026-05-01T10:03:00Z"),
               [tool_use_block("t2", "Read",
                               {"file_path": "/repo/README.md"})]),
        ]
        self.live = write_jsonl(os.path.join(self.dir, "proj", "s.jsonl"), objs)
        index_vault(self.dbpath, [self.live], extract_fn=fts_extract_fn)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def touch_rows(self):
        conn = fdb.connect(self.dbpath)
        try:
            return conn.execute(
                "SELECT uuid, path, tool, n FROM file_touches "
                "ORDER BY uuid, path").fetchall()
        finally:
            conn.close()


class TestExtraction(TouchBase):
    def test_indexer_records_every_touch(self):
        rows = self.touch_rows()
        self.assertEqual(
            [(u, p.split("/")[-1], t, n) for u, p, t, n in rows],
            [("a0", "loader.py", "Write", 1),
             ("a1", "loader.py", "Edit", 1),
             ("a2", "README.md", "Read", 1)])

    def test_scan_mirrors_the_legacy_accept_rule(self):
        """Both sides must accept the same blocks or the answers diverge: a
        TOUCH_TOOLS tool_use whose input carries file_path or path."""
        obj = _b(rec("x", None, None, "assistant"), [
            tool_use_block("a", "Edit", {"file_path": "/p/a.py"}),
            tool_use_block("b", "Bash", {"command": "ls"}),        # not a file tool
            tool_use_block("c", "Read", {"path": "/p/b.py"}),      # `path` variant
            tool_use_block("d", "Write", {}),                      # no path at all
            {"type": "text", "text": "prose naming /p/c.py"},      # prose is not a touch
        ])
        self.assertEqual(sorted(scan_file_touches(obj)),
                         [("/p/a.py", "Edit"), ("/p/b.py", "Read")])

    def test_reindex_does_not_double_count(self):
        index_vault(self.dbpath, [self.live], extract_fn=fts_extract_fn)
        index_vault(self.dbpath, [self.live], extract_fn=fts_extract_fn)
        self.assertTrue(all(n == 1 for _u, _p, _t, n in self.touch_rows()))


class TestReadiness(TouchBase):
    def test_fast_path_is_off_until_the_backfill_says_so(self):
        """Invariant 2. The table is already populated here (the indexer wrote
        it), but nothing has vouched for COVERAGE - so reads must still take the
        legacy path rather than trust a partial table."""
        conn = fdb.connect(self.dbpath)
        try:
            self.assertTrue(conn.execute(
                "SELECT COUNT(*) FROM file_touches").fetchone()[0] > 0)
            self.assertIsNone(F._touches_from_table(conn))
        finally:
            conn.close()

    def test_flag_turns_the_fast_path_on(self):
        F.backfill_file_touches(self.dbpath)
        conn = fdb.connect(self.dbpath)
        try:
            self.assertIsNotNone(F._touches_from_table(conn))
        finally:
            conn.close()


class TestParity(TouchBase):
    def test_table_equals_legacy_scan(self):
        """Invariant 1 — the whole reason the swap is safe."""
        legacy, _ = F._legacy_edited_scan(self.dbpath)
        F.backfill_file_touches(self.dbpath)
        conn = fdb.connect(self.dbpath)
        try:
            fast = F._touches_from_table(conn)
        finally:
            conn.close()
        self.assertEqual(legacy, fast)
        self.assertEqual(legacy, {"/repo/src/loader.py": 2, "/repo/README.md": 1})

    def test_edited_files_is_unchanged_by_the_swap(self):
        before = F.edited_files(self.dbpath)      # legacy (no flag yet)
        F._EDITED_CACHE.clear()
        F.backfill_file_touches(self.dbpath)
        after = F.edited_files(self.dbpath)       # table
        self.assertEqual(before, after)

    def test_backfill_is_idempotent(self):
        F.backfill_file_touches(self.dbpath)
        first = F.edited_files(self.dbpath)
        F.backfill_file_touches(self.dbpath)
        self.assertEqual(first, F.edited_files(self.dbpath))


class TestOrphans(TouchBase):
    def test_a_forgotten_record_stops_counting(self):
        """Invariant 4. edited_files joins touches to records so the aggregate
        is self-correcting; relying on every delete path to cascade would fail
        silently the first time one forgot."""
        F.backfill_file_touches(self.dbpath)
        self.assertEqual(F.edited_files(self.dbpath)["/repo/src/loader.py"], 2)
        conn = fdb.connect(self.dbpath)
        try:
            conn.execute("DELETE FROM records WHERE uuid = 'a1'")
            conn.commit()
        finally:
            conn.close()
        self.assertEqual(F.edited_files(self.dbpath)["/repo/src/loader.py"], 1)


class TestEnsure(TouchBase):
    def test_ensure_runs_once_then_skips(self):
        first = F.ensure_file_touches(self.dbpath)
        self.assertNotIn("skipped", first)
        self.assertTrue(F.ensure_file_touches(self.dbpath).get("skipped"))


if __name__ == "__main__":
    unittest.main()
