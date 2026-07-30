"""Prune slimmers: per-category detection (read-only analysis)."""
import unittest

from fable.slimmers import analyze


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
