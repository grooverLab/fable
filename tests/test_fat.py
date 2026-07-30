"""Fat store: concurrent-append safety + reindex repair.

The Stop hook and the serve sweep are separate PROCESSES that both call
fat.sync_session on the same fat. Without serialization they race on the byte
offset and corrupt the index (JSONDecodeError 'Extra data' on read_span). These
tests pin the cross-process lock + the reindex repair.
"""
import json
import multiprocessing as mp
import os
import shutil
import sqlite3
import tempfile
import unittest

from fable import fat
from fable.extract import fts_extract_fn
from fable.indexer import index_vault
from fable.jsonl import read_span
from tests.helpers import rec, write_jsonl


def _sync_worker(db, sid):
    # module-level so macOS 'spawn' can pickle it
    from fable import fat as _f
    _f.sync_session(db, sid)


class FatBase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self._fat = os.environ.get("FABLE_FAT")
        os.environ["FABLE_FAT"] = os.path.join(self.dir, "fat")

    def tearDown(self):
        if self._fat is None:
            os.environ.pop("FABLE_FAT", None)
        else:
            os.environ["FABLE_FAT"] = self._fat
        shutil.rmtree(self.dir, ignore_errors=True)

    def _build(self, n=60):
        """A session with n records, every 7th a big 'image' record to stress
        the offset math (the real drift surfaced around large base64 spans)."""
        objs, prev = [], None
        for i in range(n):
            u = "u%04d" % i
            big = (i % 7 == 0)
            objs.append(rec(u, "p1", prev,
                            "user" if i % 2 == 0 else "assistant",
                            "2026-06-01T00:%02d:00Z" % i,
                            text=(("IMG" + "A" * 5000) if big else "x" * 200)))
            prev = u
        live = write_jsonl(os.path.join(self.dir, "test-session.jsonl"), objs)
        db = os.path.join(self.dir, "fable.db")
        index_vault(db, [], live_file=live, extract_fn=fts_extract_fn)
        return db, "test-session"

    def _assert_fat_pointers_clean(self, db):
        """Every record that points into the fat must read_span back to its OWN
        uuid — no drift, no double-append landing on a neighbour."""
        c = sqlite3.connect(db)
        try:
            root = os.environ["FABLE_FAT"]
            rows = c.execute(
                "SELECT r.uuid, f.path, r.offset, r.length FROM records r "
                "JOIN files f ON f.id = r.file_id WHERE f.path LIKE ?",
                (root + "/%",)).fetchall()
        finally:
            c.close()
        self.assertTrue(rows, "no records landed in the fat")
        for uuid, path, off, ln in rows:
            obj = json.loads(read_span(path, off, ln)
                             .decode("utf-8", "surrogateescape"))
            self.assertEqual(obj.get("uuid"), uuid,
                             "fat pointer %s drifted onto a neighbour" % uuid)
        return len(rows)


class TestConcurrentSync(FatBase):
    def test_six_processes_no_offset_drift(self):
        db, sid = self._build()
        procs = [mp.Process(target=_sync_worker, args=(db, sid))
                 for _ in range(6)]
        for p in procs:
            p.start()
        for p in procs:
            p.join()
            self.assertEqual(p.exitcode, 0)
        n = self._assert_fat_pointers_clean(db)
        # all 60 records should be in the fat exactly once (no duplicate appends)
        self.assertEqual(n, 60)


class TestReindexRepair(FatBase):
    def test_reindex_fixes_a_deliberately_drifted_pointer(self):
        db, sid = self._build(n=20)
        fat.sync_session(db, sid)
        c = sqlite3.connect(db)
        root = os.environ["FABLE_FAT"]
        fid, = c.execute("SELECT id FROM files WHERE path LIKE ? LIMIT 1",
                         (root + "/%",)).fetchone()
        # corrupt ONE pointer: shove its offset into the MIDDLE of its own
        # record (guaranteed mid-JSON → unreadable), simulating drift
        u, off, ln = c.execute(
            "SELECT uuid, offset, length FROM records WHERE file_id=? "
            "ORDER BY offset LIMIT 1 OFFSET 5", (fid,)).fetchone()
        c.execute("UPDATE records SET offset=? WHERE uuid=? AND file_id=?",
                  (off + max(3, ln // 2), u, fid))
        c.commit()
        c.close()
        # it now reads garbage
        c = sqlite3.connect(db)
        bo, bl = c.execute("SELECT offset,length FROM records WHERE uuid=?",
                           (u,)).fetchone()
        c.close()
        with self.assertRaises(ValueError):
            json.loads(read_span(fat.fat_path(self._proj(db, sid), sid), bo, bl)
                       .decode("utf-8", "surrogateescape"))
        # reindex repairs it from the fat file itself
        rep = fat.reindex(db)
        self.assertGreaterEqual(rep["records_fixed"], 1)
        self._assert_fat_pointers_clean(db)

    def _proj(self, db, sid):
        c = sqlite3.connect(db)
        try:
            r = c.execute("SELECT project FROM sessions WHERE session_id=?",
                          (sid,)).fetchone()
            return (r[0] if r and r[0] else None) or "misc"
        finally:
            c.close()


if __name__ == "__main__":
    unittest.main()
