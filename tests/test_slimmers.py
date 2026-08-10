"""Prune slimmers: per-category detection (read-only analysis)."""
import os
import shutil
import tempfile
import unittest

from fable import slimmers
from fable.slimmers import analyze
from tests.helpers import (rec, tool_result_block, tool_use_block,
                           write_jsonl)


def msg(uuid, content):
    return {"uuid": uuid, "message": {"role": "assistant", "content": content}}


class TestSlimmers(unittest.TestCase):
    def test_per_category_detection(self):
        msgs = [
            msg("a", [{"type": "thinking", "thinking": "reasoning " * 20}]),
            msg("b", [{"type": "thinking", "thinking": "x", "signature": "SIG"}]),
            msg("c", [{"type": "tool_use", "id": "r1", "name": "Read",
                       "input": {"file_path": "/x.py"}}]),
            msg("d", [{"type": "tool_result", "tool_use_id": "r1",
                       "content": "OLD READ " * 50}]),
            msg("e", [{"type": "tool_use", "id": "r2", "name": "Read",
                       "input": {"file_path": "/x.py"}}]),
            msg("f", [{"type": "tool_result", "tool_use_id": "r2",
                       "content": "NEW"}]),
            msg("g", [{"type": "tool_use", "id": "e1", "name": "Edit",
                       "input": {"file_path": "/y.py",
                                 "old_string": "a" * 200, "new_string": "b" * 200}}]),
            msg("h", [{"type": "tool_use", "id": "e2", "name": "Edit",
                       "input": {"file_path": "/y.py",
                                 "old_string": "c", "new_string": "d"}}]),
        ]
        cats = {c["key"]: c for c in analyze(msgs)}

        # duplicate reads: earlier result counted, latest kept
        self.assertEqual(cats["dup_reads"]["count"], 1)
        self.assertIn("d", cats["dup_reads"]["uuids"])
        self.assertNotIn("f", cats["dup_reads"]["uuids"])
        self.assertGreater(cats["dup_reads"]["bytes"], 0)

        # superseded edits: earlier edit counted, latest kept
        self.assertEqual(cats["superseded"]["count"], 1)
        self.assertIn("g", cats["superseded"]["uuids"])

        # thinking: only UNSIGNED counted (signed must survive verbatim)
        self.assertEqual(cats["thinking"]["count"], 1)
        self.assertIn("a", cats["thinking"]["uuids"])
        self.assertNotIn("b", cats["thinking"]["uuids"])

        # default toggles: reads/superseded ON, thinking OFF (kept)
        self.assertTrue(cats["dup_reads"]["default"])
        self.assertTrue(cats["superseded"]["default"])
        self.assertFalse(cats["thinking"]["default"])

    def test_no_false_positives_on_single_use(self):
        msgs = [
            msg("c", [{"type": "tool_use", "id": "r1", "name": "Read",
                       "input": {"file_path": "/only.py"}}]),
            msg("d", [{"type": "tool_result", "tool_use_id": "r1",
                       "content": "once"}]),
        ]
        cats = {c["key"]: c for c in analyze(msgs)}
        self.assertEqual(cats["dup_reads"]["count"], 0)
        self.assertEqual(cats["superseded"]["count"], 0)

    def test_apply_stubs_selected_keeps_chain_and_signed(self):
        from fable.slimmers import apply
        STUB = "[fable: slimmed — recover from the vault]"
        msgs = [
            msg("a", [{"type": "thinking", "thinking": "reasoning " * 20}]),
            msg("b", [{"type": "thinking", "thinking": "y", "signature": "SIG"}]),
            msg("c", [{"type": "tool_use", "id": "r1", "name": "Read",
                       "input": {"file_path": "/x.py"}}]),
            msg("d", [{"type": "tool_result", "tool_use_id": "r1",
                       "content": "OLD " * 50}]),
            msg("e", [{"type": "tool_use", "id": "r2", "name": "Read",
                       "input": {"file_path": "/x.py"}}]),
            msg("f", [{"type": "tool_result", "tool_use_id": "r2",
                       "content": "NEW"}]),
            msg("g", [{"type": "tool_use", "id": "e1", "name": "Edit",
                       "input": {"file_path": "/y.py",
                                 "old_string": "a" * 200, "new_string": "b" * 200}}]),
            msg("h", [{"type": "tool_use", "id": "e2", "name": "Edit",
                       "input": {"file_path": "/y.py",
                                 "old_string": "c", "new_string": "d"}}]),
        ]
        out, n = apply(msgs, {"dup_reads", "superseded"})
        self.assertEqual(len(out), len(msgs))                 # chain preserved
        self.assertEqual(out[3]["message"]["content"][0]["content"], STUB)   # old read stubbed
        self.assertEqual(out[5]["message"]["content"][0]["content"], "NEW")  # latest kept
        self.assertEqual(out[6]["message"]["content"][0]["input"]["old_string"], STUB)  # old edit
        self.assertEqual(out[7]["message"]["content"][0]["input"]["old_string"], "c")   # latest edit kept
        self.assertEqual(out[1]["message"]["content"][0]["signature"], "SIG")           # signed untouched
        self.assertNotEqual(out[0]["message"]["content"][0]["thinking"], STUB)          # thinking not selected
        # estimate ↔ action lock-step
        cats = {c["key"]: c for c in analyze(msgs)}
        self.assertEqual(n, cats["dup_reads"]["count"] + cats["superseded"]["count"])

    def test_apply_thinking_keeps_signed(self):
        from fable.slimmers import apply
        msgs = [msg("a", [{"type": "thinking", "thinking": "x" * 50}]),
                msg("b", [{"type": "thinking", "thinking": "y", "signature": "S"}])]
        out, n = apply(msgs, {"thinking"})
        self.assertEqual(n, 1)                                       # only unsigned
        self.assertEqual(out[1]["message"]["content"][0]["thinking"], "y")  # signed kept


class TestApplySessionFatModel(unittest.TestCase):
    """The per-category slim is durable via the immutable full-fat vault, NOT a
    v0/vN seal — regression for the 2026-06-27 apply_session migration. Mirrors
    test_prune's fat-isolation fixture."""

    def setUp(self):
        import os
        import tempfile
        self.dir = tempfile.mkdtemp()
        self._fat = os.environ.get("FABLE_FAT")
        os.environ["FABLE_FAT"] = os.path.join(self.dir, "fat")

    def tearDown(self):
        import os
        import shutil
        if self._fat is None:
            os.environ.pop("FABLE_FAT", None)
        else:
            os.environ["FABLE_FAT"] = self._fat
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_apply_session_syncs_fat_writes_no_seal(self):
        import glob
        import json
        import os
        from fable.indexer import index_vault
        from fable.extract import fts_extract_fn
        from fable.slimmers import apply_session
        from fable.recall import get_block
        from tests.helpers import (rec, tool_use_block, tool_result_block,
                                   write_jsonl)
        # a transcript that reads the same file twice (the earlier read is the
        # duplicate the slimmer stubs; the latest survives)
        a = rec("a", "p1", None, "user", "2026-06-01T00:00:01Z", text="go")
        b = rec("b", "p1", "a", "assistant", "2026-06-01T00:00:02Z", text="read")
        b["message"]["content"].append(
            tool_use_block("r1", "Read", {"file_path": "/x.py"}))
        c = rec("c", "p1", "b", "user", "2026-06-01T00:00:03Z")
        c["message"]["content"] = [tool_result_block("r1", "OLD " * 50)]
        d = rec("d", "p1", "c", "assistant", "2026-06-01T00:00:04Z", text="re")
        d["message"]["content"].append(
            tool_use_block("r2", "Read", {"file_path": "/x.py"}))
        e = rec("e", "p1", "d", "user", "2026-06-01T00:00:05Z")
        e["message"]["content"] = [tool_result_block("r2", "NEW")]
        live = write_jsonl(os.path.join(self.dir, "test-session.jsonl"),
                           [a, b, c, d, e])
        dbpath = os.path.join(self.dir, "fable.db")
        index_vault(dbpath, [], live_file=live, extract_fn=fts_extract_fn)

        rep = apply_session(live, ["dup_reads"], db_path=dbpath)

        # it slimmed the earlier duplicate read
        self.assertTrue(rep["ok"])
        self.assertGreaterEqual(rep["blocks_slimmed"], 1)
        # NEW model: reports fat_synced, NEVER a seal version/path
        self.assertIn("fat_synced", rep)
        self.assertNotIn("version", rep)
        self.assertNotIn("sealed", rep)
        # NO v0/vN seal written ANYWHERE under the workdir (vault or fat)
        self.assertFalse(glob.glob(
            os.path.join(self.dir, "**", "v0-raw.jsonl"), recursive=True))
        self.assertFalse(glob.glob(
            os.path.join(self.dir, "**", "v*-pruned.jsonl"), recursive=True))
        # the fat exists and is the reported backup
        self.assertTrue((rep.get("backup") or "").endswith(".jsonl"))
        self.assertTrue(glob.glob(
            os.path.join(os.environ["FABLE_FAT"], "**", "*.jsonl"),
            recursive=True))
        # the slimmed live stubbed the old read...
        live_c = next(o for o in (json.loads(ln) for ln in open(live))
                      if o.get("uuid") == "c")
        self.assertEqual(live_c["message"]["content"][0]["content"],
                         "[fable: slimmed — recover from the vault]")
        # ...but recall returns the FULL original from the fat (gen -1 wins)
        self.assertIn("OLD", json.dumps(json.loads(get_block(dbpath, "c"))))


if __name__ == "__main__":
    unittest.main()


class TestPruneNeverGrowsTheFile(unittest.TestCase):
    """A prune that makes the transcript BIGGER is the worst possible outcome:
    it reports success, stubs real content, and costs the user context.

    That shipped. apply_session rewrote every record with json.dumps(...) and no
    `separators`, so Python's default ", " / ": " added two bytes at every key
    and every array element. Measured on a real 112.9 MB transcript with 37,799
    records:

        as Claude Code wrote it        112.94 MB
        re-dumped, default separators  115.78 MB   (+2.85)
        re-dumped, compact separators  112.63 MB   (-0.31)

    So a prune reporting blocks_slimmed=2782 left the file 3.03 MB LARGER.
    Nothing failed and nothing logged - the UI just showed a before/after that
    barely moved, which read as "prune is broken".

    The invariant is simple and absolute: slimming may never increase size.
    """

    def _session(self, n_dupes=6):
        """Duplicate reads of one file - the category prune targets by default.
        rec() has no `blocks` kwarg; blocks append to message.content, which is
        how tests/test_compose.py does it."""
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        objs = [rec("u1", "p1", None, "user", text="read the loader twice",
                    extra={"sessionId": "s1"})]
        prev = "u1"
        for i in range(n_dupes):
            a = rec("a%d" % i, None, prev, "assistant", extra={"sessionId": "s1"})
            a["message"]["content"].append(
                tool_use_block("t%d" % i, "Read", {"file_path": "/x/loader.py"}))
            objs.append(a)
            t = rec("r%d" % i, None, a["uuid"], "user", extra={"sessionId": "s1"})
            t["message"]["content"] = [
                tool_result_block("t%d" % i, "LOADER CONTENTS " * 400)]
            objs.append(t)
            prev = t["uuid"]
        return write_jsonl(os.path.join(d, "live.jsonl"), objs)

    def test_slimming_never_increases_file_size(self):
        p = self._session()
        before = os.path.getsize(p)
        rep = slimmers.analyze_session(p)
        keys = [c["key"] for c in rep.get("categories", []) if c.get("default")]
        slimmers.apply_session(p, keys, force=True)
        after = os.path.getsize(p)
        self.assertLessEqual(after, before,
                             "prune GREW the file by %d bytes - re-serialisation "
                             "bloat is exceeding what it removes" % (after - before))

    def test_rewrite_uses_compact_separators(self):
        """The specific defect, pinned. A rewrite without compact separators
        re-inflates every record even when nothing is slimmed."""
        import inspect
        src = inspect.getsource(slimmers.apply_session)
        self.assertIn('separators=(",", ":")', src,
                      "the rewrite must emit compact JSONL like Claude Code "
                      "does; default separators add 2 bytes per key")

    def test_a_no_op_prune_does_not_inflate(self):
        """Selecting NOTHING must leave the file no larger. This is the purest
        form of the bug: pure re-serialisation, zero content removed."""
        p = self._session()
        before = os.path.getsize(p)
        slimmers.apply_session(p, [], force=True)
        after = os.path.getsize(p)
        self.assertLessEqual(after, before,
                             "a no-op prune inflated the file by %d bytes"
                             % (after - before))


class TestEstimateMatchesReality(unittest.TestCase):
    """The preview must promise what apply will actually deliver.

    It did not. analyze() counted the WHOLE tool_use block while apply()
    replaced only three keys inside it. Measured on a real 112.9 MB transcript:

        superseded edits, analyzer counted   412.6 KB
        superseded edits, apply could remove   7.6 KB   -> 2%

    Those blocks had been slimmed in earlier passes, so their payload now lived
    in fields apply never touches: it was re-stubbing stubs while the UI
    reported the full amount. The user read the unmoving before/after as
    "prune is broken", which is a fair reading of a preview that lies.

    A counter and a remover that measure different things WILL drift, so both
    now call _savings() and the estimate is by construction what apply does -
    including the stub written back, which is not free.
    """

    def _fixture(self, n_edits=4, n_reads=3, size=5000):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        big = "X" * size
        objs = [rec("u1", "p1", None, "user", text="go", extra={"sessionId": "s1"})]
        prev = "u1"
        for i in range(n_edits):                    # n-1 superseded
            a = rec("a%d" % i, None, prev, "assistant", extra={"sessionId": "s1"})
            a["message"]["content"].append(tool_use_block(
                "t%d" % i, "Edit",
                {"file_path": "/x/f.py", "old_string": big, "new_string": big}))
            objs.append(a)
            prev = a["uuid"]
        for i in range(n_reads):                    # n-1 duplicate reads
            a = rec("r%d" % i, None, prev, "assistant", extra={"sessionId": "s1"})
            a["message"]["content"].append(
                tool_use_block("R%d" % i, "Read", {"file_path": "/x/g.py"}))
            objs.append(a)
            t = rec("res%d" % i, None, a["uuid"], "user", extra={"sessionId": "s1"})
            t["message"]["content"] = [tool_result_block("R%d" % i, big)]
            objs.append(t)
            prev = t["uuid"]
        return write_jsonl(os.path.join(d, "live.jsonl"), objs)

    def test_prediction_matches_bytes_actually_removed(self):
        p = self._fixture()
        rep = slimmers.analyze_session(p)
        pred = sum(c["bytes"] for c in rep["categories"]
                   if c["key"] in ("dup_reads", "superseded"))
        self.assertGreater(pred, 10_000,
                           "fixture produced nothing to reclaim - the comparison "
                           "below would pass on two zeros")
        before = os.path.getsize(p)
        slimmers.apply_session(p, ["dup_reads", "superseded"], force=True)
        actual = before - os.path.getsize(p)
        # Both sides come from the same _savings(), so they agree to within JSON
        # framing - removing bytes inside a record shifts the surrounding
        # structure by a few bytes. Measured drift on this fixture: 6 bytes in
        # 39,712 (0.015%). 1% is a generous ceiling that still fails hard on the
        # real defect, which was 4,900% over.
        drift = abs(pred - actual) / float(max(pred, 1))
        self.assertLess(drift, 0.01,
                        "preview promised %d bytes, apply removed %d (%.1f%% off)"
                        % (pred, actual, drift * 100))

    def test_already_stubbed_blocks_promise_nothing(self):
        """The specific 2%-delivery case: re-running a prune must not re-count
        content that is already a stub."""
        p = self._fixture()
        slimmers.apply_session(p, ["dup_reads", "superseded"], force=True)
        rep = slimmers.analyze_session(p)          # second pass
        again = sum(c["bytes"] for c in rep["categories"]
                    if c["key"] in ("dup_reads", "superseded"))
        self.assertEqual(again, 0,
                         "a second prune still promises %d bytes it cannot "
                         "remove - the estimator is counting stubs" % again)

    def test_the_estimate_never_exceeds_what_apply_removes(self):
        """The asymmetry that matters: over-promising looks like a broken
        prune, under-promising merely looks modest."""
        for size in (200, 2000, 20000):
            p = self._fixture(size=size)
            rep = slimmers.analyze_session(p)
            pred = sum(c["bytes"] for c in rep["categories"]
                       if c["key"] in ("dup_reads", "superseded"))
            before = os.path.getsize(p)
            slimmers.apply_session(p, ["dup_reads", "superseded"], force=True)
            actual = before - os.path.getsize(p)
            self.assertLessEqual(pred, actual * 1.01,
                                 "size=%d: promised %d, removed %d - the preview "
                                 "must never overstate what apply delivers"
                                 % (size, pred, actual))
