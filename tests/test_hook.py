import json
import os
import shutil
import subprocess
import tempfile
import unittest

from fable import db as fdb
from tests.helpers import rec, write_jsonl

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class TestPreCompactHook(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.dbpath = os.path.join(self.dir, "fable.db")
        proj = os.path.join(self.dir, "-Users-x-myproj")
        # records carry the same sessionId as the file stem / payload, as a real
        # session does — the fat sync keys on session_id
        self.live = write_jsonl(os.path.join(proj, "s-hook.jsonl"), [
            rec("a", "p1", None, "user", text="precious context about auth",
                extra={"sessionId": "s-hook"}),
            rec("b", "p1", "a", "assistant", text="decided on jwt rotation",
                extra={"sessionId": "s-hook"}),
        ])

    def tearDown(self):
        shutil.rmtree(self.dir)

    def run_hook(self, payload):
        # isolate the vault to the sandbox so the hook never writes to the
        # machine's real ~/.fable/vault
        from fable.hook import run_hook
        from unittest.mock import patch
        with patch("fable.paths.vault_dir",
                   return_value=os.path.join(self.dir, "vault")):
            return run_hook(self.dbpath, payload)

    def test_syncs_fat_and_indexes_before_compaction(self):
        result = self.run_hook({
            "hook_event_name": "PreCompact",
            "session_id": "s-hook",
            "transcript_path": self.live,
        })
        self.assertTrue(result["ok"])
        # no slice is sealed now — the durable backup is the full-fat vault,
        # caught up to parity before compaction can wipe the live file
        self.assertNotIn("backup", result)
        self.assertEqual(result["fat_appended"], 2)
        # the content is now searchable even if compaction wrecks the live file
        with open(self.live, "w") as f:
            f.write("")  # simulate the documented compaction race wipe
        from fable.recall import search, get_block
        hits = search(self.dbpath, "jwt rotation")
        self.assertEqual(hits[0]["prompt_id"], "p1")
        self.assertIn("precious context", get_block(self.dbpath, "a"))

    def test_missing_transcript_is_quiet(self):
        result = self.run_hook({"hook_event_name": "PreCompact",
                                "transcript_path": "/nope.jsonl"})
        self.assertFalse(result["ok"])

    def test_cli_never_fails(self):
        proc = subprocess.run(
            ["python3", "-m", "fable", "--db", self.dbpath, "hook"],
            input="not even json", capture_output=True, text=True,
            cwd=REPO, timeout=30)
        self.assertEqual(proc.returncode, 0)


class TestSubagentCapture(unittest.TestCase):
    """The Stop/SubagentStop hook must capture sub-agent transcripts that live as
    their own files under <session>/subagents/ (current Claude Code format)."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.db = os.path.join(self.dir, "fable.db")
        self.sess = "sess-sub"
        proj = os.path.join(self.dir, "-Users-x-proj")
        self.main = write_jsonl(os.path.join(proj, self.sess + ".jsonl"), [
            rec("m1", "p1", None, "user", text="main turn",
                extra={"sessionId": self.sess})])
        # a sub-agent's OWN transcript under <session>/subagents/ (isSidechain)
        write_jsonl(os.path.join(proj, self.sess, "subagents", "agent-a.jsonl"), [
            rec("s1", "p2", None, "user", text="adversarial review task",
                sidechain=True, extra={"sessionId": self.sess}),
            rec("s2", None, "s1", "assistant", text="found a bug",
                sidechain=True, extra={"sessionId": self.sess})])

    def tearDown(self):
        shutil.rmtree(self.dir)

    def _sidechain_count(self):
        con = fdb.connect(self.db)
        try:
            return con.execute(
                "SELECT COUNT(*) FROM records WHERE is_sidechain=1").fetchone()[0]
        finally:
            con.close()

    def _index_main(self):
        from fable import indexer
        from fable.extract import fts_extract_fn
        indexer.index_vault(self.db, [], live_file=self.main,
                            extract_fn=fts_extract_fn, session_id=self.sess,
                            rebuild=True)

    def test_captures_new_subagent_then_idempotent(self):
        from fable import hook
        self._index_main()
        self.assertEqual(self._sidechain_count(), 0)    # main only
        n = hook._index_new_subagents(self.db, self.main, self.sess)
        self.assertEqual(n, 1)                           # one new sub-agent file
        self.assertEqual(self._sidechain_count(), 2)     # both its turns indexed
        self.assertEqual(                                # already known → no-op
            hook._index_new_subagents(self.db, self.main, self.sess), 0)

    def test_missing_subagents_dir_is_noop(self):
        from fable import hook
        self._index_main()
        self.assertEqual(
            hook._index_new_subagents(self.db, self.main, "no-such-sess"), 0)


if __name__ == "__main__":
    unittest.main()


class TestScoutBudget(unittest.TestCase):
    """Claude Code kills a UserPromptSubmit hook at 30s and DISCARDS its
    output. Nothing in hook.py had a deadline, so under contention the scout's
    FTS + vector search ran until that kill - the user paid a 30-second stall
    and received nothing. Observed live.

    Capture is not budgeted and must not be: _tail_index runs before this and
    is the input side. The scout is a nicety - a pointer to past work - so on a
    busy machine the correct behaviour is to drop the pointer and let the turn
    start."""

    def test_a_spent_budget_skips_the_search_immediately(self):
        import time as _t
        from fable import hook
        t0 = _t.monotonic()
        out = hook._scout("/nonexistent.db",
                          {"prompt": "why did the countdown disappear",
                           "cwd": "/tmp"}, budget_s=0.0)
        self.assertEqual(out, "")
        self.assertLess(_t.monotonic() - t0, 0.5,
                        "a spent budget must short-circuit, not search")

    def test_the_budget_leaves_headroom_under_the_hook_kill(self):
        from fable import hook
        self.assertLessEqual(hook._SCOUT_BUDGET_S, 15.0,
                             "the budget must stay well under Claude Code's 30s "
                             "hook timeout, or it buys nothing")
        self.assertGreaterEqual(hook._SCOUT_BUDGET_S, 2.0,
                                "too tight and the scout never fires on a "
                                "healthy machine")

    def test_capture_is_not_inside_the_budget(self):
        """Indexing the prompt must happen whatever the machine is doing;
        budgeting it would lose data, which is the one thing fable may not do."""
        import inspect
        from fable import hook
        src = inspect.getsource(hook.run_hook)
        i = src.index('if event == "UserPromptSubmit"')
        branch = src[i:i + 1600]
        self.assertLess(branch.index("_tail_index"), branch.index("_SCOUT_BUDGET_S"),
                        "_tail_index must run BEFORE the budget check")
