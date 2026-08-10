"""Claude Memory Protocol - enforcement lives in the UserPromptSubmit NOTICE,
never in a Stop-hook block.

Why that split is the thing worth testing: Stop fires after the reply has already
streamed to the user, so a block there cannot un-print anything. It could only
force a second full answer - the user paid twice to receive one reply. The old
notice made that inevitable by withholding the threshold on purpose ("externalise
richly"), leaving the model nothing to calibrate against.

So the invariants are:
  1. the notice STATES the numbers the counter measures (they cannot drift apart)
  2. Stop NEVER blocks, however tag-free the reply
  3. the measurement still works, so compliance stays observable

Runs against a sandboxed FABLE_HOME so no test writes config into the machine's
real ~/.fable.
"""
import os
import shutil
import tempfile
import unittest

from fable import db as fdb
from tests.helpers import rec, write_jsonl

BARE = ("This reply is comfortably past the four hundred character floor that "
        "decides whether a turn is substantive enough to measure, and it carries "
        "no bracket tags whatsoever. More prose follows so the length is not in "
        "question: the counter strips fenced and inline code before measuring, "
        "so ordinary sentences like these are precisely what it sees, and a "
        "reply this long with zero tags is the clearest possible shortfall.")

TAGGED = BARE + (" Tagged for contrast: [[index]] [[prune]] [[fable/hook.py]] "
                 "[[fable/terms.py]] [[CompactionGate]] [[StaleIndexError]] "
                 "[[RecallScout]] [[ProtocolGate]] [[DoublePrint]] [[Vault]] "
                 "[[TermExtraction]] [[FTS5]] [[EvictGate]] [[BlastRadius]].")


class ProtocolBase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.home = os.path.join(self.dir, "home")
        os.makedirs(self.home)
        self._env = dict(os.environ)
        os.environ["FABLE_HOME"] = self.home
        os.environ.pop("FABLE_MUTE", None)
        self.dbpath = os.path.join(self.dir, "fable.db")
        fdb.connect(self.dbpath, create=True).close()
        from fable import paths
        paths.save_config({"protocol_gate": True})

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._env)
        shutil.rmtree(self.dir, ignore_errors=True)

    def transcript(self, assistant_text):
        proj = os.path.join(self.dir, "-Users-x-proj")
        return write_jsonl(os.path.join(proj, "s-proto.jsonl"), [
            rec("a", "p1", None, "user", text="explain the gate",
                extra={"sessionId": "s-proto"}),
            rec("b", "p1", "a", "assistant", text=assistant_text,
                extra={"sessionId": "s-proto"}),
        ])


class TestNoticeCarriesTheNumbers(ProtocolBase):
    def test_notice_states_the_configured_density(self):
        """The notice and the counter must read the SAME config keys. If the
        notice ever stops quoting them, the model is back to guessing a hidden
        bar - which is the exact condition that produced the double answers."""
        from fable import paths
        from fable.hook import _protocol_gate_notice
        paths.save_config({"protocol_gate_chars_per_link": 250,
                           "protocol_gate_min": 4})
        notice = _protocol_gate_notice(self.dbpath)
        # the literal phrasing, not a bare "250"/"4" that any number could satisfy
        self.assertIn("per 250 characters", notice)
        self.assertIn("minimum 4", notice)

    def test_notice_is_empty_when_the_protocol_is_off(self):
        from fable import paths
        from fable.hook import _protocol_gate_notice
        paths.save_config({"protocol_gate": False})
        self.assertEqual(_protocol_gate_notice(self.dbpath), "")

    def test_notice_names_all_three_tag_categories(self):
        from fable.hook import _protocol_gate_notice
        notice = _protocol_gate_notice(self.dbpath)
        for cat in ("[[Operatives]]", "[[Targets]]", "[[Concepts]]"):
            self.assertIn(cat, notice)


class TestStopNeverBlocks(ProtocolBase):
    def run_hook(self, payload):
        from unittest.mock import patch

        from fable.hook import run_hook
        with patch("fable.paths.vault_dir",
                   return_value=os.path.join(self.dir, "vault")):
            return run_hook(self.dbpath, payload)

    def test_untagged_substantive_reply_does_not_block(self):
        """The regression that motivated the change: this exact payload used to
        return block_stop and cost a full regeneration."""
        r = self.run_hook({"hook_event_name": "Stop", "session_id": "s-proto",
                           "transcript_path": self.transcript(BARE)})
        self.assertNotIn("block_stop", r)
        self.assertTrue(r.get("ok"))

    def test_capture_still_runs_on_stop(self):
        """Paired with the assertion above: it is easy to 'stop blocking' by
        short-circuiting the Stop branch, which would also kill the tail index
        and the fat sync - the durability half of this hook."""
        self.run_hook({"hook_event_name": "Stop", "session_id": "s-proto",
                       "transcript_path": self.transcript(BARE)})
        conn = fdb.connect(self.dbpath)
        n = conn.execute("SELECT COUNT(*) FROM records").fetchone()[0]
        conn.close()
        self.assertGreater(n, 0, "Stop must still index the turn")


class TestShortfallMeasurement(ProtocolBase):
    def test_untagged_reply_reports_a_shortfall(self):
        from fable.hook import _protocol_shortfall
        got = _protocol_shortfall(self.dbpath, self.transcript(BARE))
        self.assertIsNotNone(got)
        self.assertIn("/", got)

    def test_well_tagged_reply_reports_nothing(self):
        from fable.hook import _protocol_shortfall
        self.assertIsNone(
            _protocol_shortfall(self.dbpath, self.transcript(TAGGED)))

    def test_short_reply_is_exempt(self):
        from fable.hook import _protocol_shortfall
        self.assertIsNone(
            _protocol_shortfall(self.dbpath, self.transcript("ok, done.")))

    def test_repeated_tags_do_not_inflate_the_count(self):
        """DISTINCT is what makes the measurement meaningful - one tag pasted
        twenty times is not twenty entities."""
        from fable.hook import _protocol_shortfall
        spam = BARE + " [[same]]" * 20
        self.assertIsNotNone(_protocol_shortfall(self.dbpath,
                                                 self.transcript(spam)))

    def test_measurement_is_off_when_the_protocol_is_off(self):
        from fable import paths
        from fable.hook import _protocol_shortfall
        paths.save_config({"protocol_gate": False})
        self.assertIsNone(_protocol_shortfall(self.dbpath,
                                              self.transcript(BARE)))


if __name__ == "__main__":
    unittest.main()
