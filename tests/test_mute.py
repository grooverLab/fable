"""Session mute - silence fable's OUTPUT without touching its INPUT.

The invariant that gives the feature its value is the ASYMMETRY, and it is the
one a refactor is most likely to break: it is easy to "mute" a session by
short-circuiting run_hook at the top, which would also stop the tail-index and
lose the transcript. Every test below that asserts silence is therefore paired
with one asserting the turn was still captured.

Everything runs against a sandboxed FABLE_HOME so no test can create a marker in
the machine's real ~/.fable/mute and silently mute the user's own sessions.
"""
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from fable import db as fdb
from tests.helpers import rec, write_jsonl

LONG_PROSE = ("This is a substantive answer that runs well past the four "
              "hundred character floor the protocol gate uses to decide a reply "
              "is worth checking, and it deliberately contains no wikilink tags "
              "at all, so an enabled gate must record a shortfall. Padding "
              "clear the threshold with room to spare: the gate counts prose "
              "characters after fenced and inline code have been stripped out, "
              "so plain sentences like this one are exactly what it measures.")


class MuteBase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.home = os.path.join(self.dir, "home")
        os.makedirs(self.home)
        self._env = dict(os.environ)
        os.environ["FABLE_HOME"] = self.home
        os.environ.pop("FABLE_MUTE", None)
        self.dbpath = os.path.join(self.dir, "fable.db")
        fdb.connect(self.dbpath, create=True).close()
        proj = os.path.join(self.dir, "-Users-x-proj")
        self.live = write_jsonl(os.path.join(proj, "s-mute.jsonl"), [
            rec("a", "p1", None, "user", text="what did we decide about auth",
                extra={"sessionId": "s-mute"}),
            rec("b", "p1", "a", "assistant", text=LONG_PROSE,
                extra={"sessionId": "s-mute"}),
        ])

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._env)
        shutil.rmtree(self.dir, ignore_errors=True)

    def hook(self, payload):
        from fable.hook import run_hook
        with patch("fable.paths.vault_dir",
                   return_value=os.path.join(self.dir, "vault")):
            return run_hook(self.dbpath, payload)

    def prompt_payload(self, **kw):
        p = {"hook_event_name": "UserPromptSubmit", "session_id": "s-mute",
             "transcript_path": self.live, "cwd": os.path.join(self.dir, "proj"),
             "prompt": "what did we decide about the auth_token refresh"}
        p.update(kw)
        return p


class TestMuteKeys(MuteBase):
    def test_unmuted_by_default(self):
        from fable import mute
        self.assertFalse(mute.is_muted("s-mute"))
        self.assertIsNone(mute.reason("s-mute"))

    def test_env_var_mutes_every_session(self):
        from fable import mute
        os.environ["FABLE_MUTE"] = "1"
        self.assertTrue(mute.is_muted("s-mute"))
        self.assertTrue(mute.is_muted("some-other-session"))
        self.assertEqual(mute.reason("s-mute"), "env")

    def test_env_var_off_values_do_not_mute(self):
        from fable import mute
        for v in ("", "0", "off", "false", "no"):
            os.environ["FABLE_MUTE"] = v
            self.assertFalse(mute.is_muted("s-mute"), "FABLE_MUTE=%r muted" % v)

    def test_marker_mutes_only_that_session(self):
        from fable import mute
        mute.set_muted("s-mute", True)
        self.assertTrue(mute.is_muted("s-mute"))
        self.assertEqual(mute.reason("s-mute"), "session")
        self.assertFalse(mute.is_muted("another-session"))

    def test_global_marker_mutes_all(self):
        from fable import mute
        mute.set_muted(None, True)
        self.assertTrue(mute.is_muted("any-session-at-all"))
        self.assertEqual(mute.reason("x"), "global")
        mute.set_muted(None, False)
        self.assertFalse(mute.is_muted("any-session-at-all"))

    def test_status_round_trips_and_lists(self):
        from fable import mute
        mute.set_muted("s-one", True)
        mute.set_muted("s-two", True)
        st = mute.status("s-one")
        self.assertTrue(st["muted"])
        self.assertEqual(sorted(st["sessions"]), ["s-one", "s-two"])
        mute.set_muted("s-one", False)
        self.assertEqual(mute.status("s-one")["sessions"], ["s-two"])

    def test_marker_never_escapes_the_mute_dir(self):
        """A session id is a uuid, but a path-traversing one must not let a
        marker be written outside ~/.fable/mute."""
        from fable import mute
        mute.set_muted("../../../etc/passwd", True)
        for name in os.listdir(mute.mute_dir()):
            self.assertNotIn("/", name)
            self.assertNotIn("..", name)


class TestMuteSilencesOutput(MuteBase):
    def test_prompt_injects_when_unmuted(self):
        r = self.hook(self.prompt_payload())
        self.assertIn("inject", r)
        self.assertIn("fable-externalize", r["inject"])

    def test_prompt_injects_nothing_when_muted(self):
        from fable import mute
        mute.set_muted("s-mute", True)
        r = self.hook(self.prompt_payload())
        self.assertNotIn("inject", r)

    def test_session_start_injects_nothing_when_muted(self):
        from fable import mute
        mute.set_muted("s-mute", True)
        with patch("fable.proxy.ensure_session"):
            r = self.hook({"hook_event_name": "SessionStart",
                           "session_id": "s-mute", "cwd": self.dir,
                           "transcript_path": self.live})
        self.assertTrue(r.get("muted"))
        self.assertFalse(r.get("inject"))

    def test_muted_compaction_does_not_arm_the_gate(self):
        """A muted session must not be handed recovery threads or blocked by the
        read gate - that is the whole point of running it cold."""
        from fable import gate, mute
        mute.set_muted("s-mute", True)
        with patch("fable.proxy.ensure_session"):
            self.hook({"hook_event_name": "SessionStart", "source": "compact",
                       "session_id": "s-mute", "cwd": self.dir,
                       "transcript_path": self.live})
        self.assertFalse(gate.pending(self.dbpath, "s-mute"))

    def test_stop_never_blocks_the_turn(self):
        """The protocol gate used to return block_stop here. Stop fires AFTER the
        reply has streamed, so blocking could not un-print it - it only forced a
        second full answer and billed the user twice for one reply. Enforcement
        moved to the UserPromptSubmit notice, which states the bar before the
        model writes; Stop measures and never blocks, muted or not."""
        from fable import mute, paths
        paths.save_config({"protocol_gate": True})
        stop = {"hook_event_name": "Stop", "session_id": "s-mute",
                "transcript_path": self.live}
        self.assertNotIn("block_stop", self.hook(stop))
        mute.set_muted("s-mute", True)
        self.assertNotIn("block_stop", self.hook(stop))

    def test_pretooluse_denies_fable_recall_tools_when_muted(self):
        from fable import mute
        mute.set_muted("s-mute", True)
        r = self.hook({"hook_event_name": "PreToolUse", "session_id": "s-mute",
                       "tool_name": "mcp__fable__fable_search",
                       "tool_input": {"query": "auth"}})
        self.assertIn("deny", r)
        self.assertIn("MUTED", r["deny"])

    def test_the_hook_matcher_covers_fable_mcp_tools(self):
        """The deny below is only reachable if Claude Code actually INVOKES the
        hook for mcp__fable__* tools. It did not: the installed matcher listed
        Bash|Edit|Write|... only, so a muted session called fable_search and got
        full results. The unit test passed the whole time because it built the
        payload itself. This asserts the wiring, not the branch."""
        from fable.setup import HOOK_EVENTS
        m = HOOK_EVENTS["PreToolUse"]["matcher"]
        assert "mcp__fable__" in m, (
            "PreToolUse matcher %r does not select fable's own MCP tools - the "
            "mute deny will never fire for them" % m)

    def test_bash_recall_is_refused_when_muted(self):
        """Blocking tool NAMES is not enough: `fable search ...` through Bash
        was a complete bypass of a muted session."""
        from fable import mute
        mute.set_muted("s-mute", True)
        for cmd in ("./bin/fable search auth",
                    "fable thread abc-123",
                    "python3 -m fable recall",
                    "sqlite3 %s 'select 1'" % __import__(
                        "fable.paths", fromlist=["x"]).default_db()):
            r = self.hook({"hook_event_name": "PreToolUse",
                           "session_id": "s-mute", "tool_name": "Bash",
                           "tool_input": {"command": cmd}})
            self.assertIn("deny", r, "muted session could run: %s" % cmd)

    def test_mute_stays_liftable_and_work_continues(self):
        """Over-blocking is the worse failure: if `fable mute off` were denied,
        a muted session could never be recovered from inside itself."""
        from fable import mute
        mute.set_muted("s-mute", True)
        for cmd in ("fable mute off", "fable serve", "fable index",
                    "git status", "pytest tests/ -q", "npm run build"):
            r = self.hook({"hook_event_name": "PreToolUse",
                           "session_id": "s-mute", "tool_name": "Bash",
                           "tool_input": {"command": cmd}})
            self.assertNotIn("deny", r, "mute wrongly blocked: %s" % cmd)

    def test_bash_recall_is_allowed_when_not_muted(self):
        r = self.hook({"hook_event_name": "PreToolUse",
                       "session_id": "s-mute", "tool_name": "Bash",
                       "tool_input": {"command": "./bin/fable search auth"}})
        self.assertNotIn("deny", r)

    def test_pretooluse_allows_ordinary_tools_when_muted(self):
        from fable import mute
        mute.set_muted("s-mute", True)
        r = self.hook({"hook_event_name": "PreToolUse", "session_id": "s-mute",
                       "tool_name": "Edit",
                       "tool_input": {"file_path": "/tmp/x.py"}})
        self.assertNotIn("deny", r)
        self.assertNotIn("inject", r)      # no blast radius, no lessons either


class TestMuteNeverStopsCapture(MuteBase):
    """The asymmetry. If any of these go red, mute has started destroying
    history instead of silencing it."""

    def test_a_muted_prompt_turn_is_still_indexed(self):
        from fable import mute
        from fable.recall import search
        mute.set_muted("s-mute", True)
        self.hook(self.prompt_payload())
        hits = search(self.dbpath, "auth")
        self.assertTrue(hits, "a muted session was not indexed - history lost")

    def test_a_muted_stop_still_syncs_the_fat_vault(self):
        from fable import mute
        mute.set_muted("s-mute", True)
        r = self.hook({"hook_event_name": "Stop", "session_id": "s-mute",
                       "transcript_path": self.live})
        self.assertTrue(r["ok"])
        from fable.recall import get_block
        self.assertIn("auth", get_block(self.dbpath, "a"))

    def test_a_muted_precompact_still_appends_to_the_fat(self):
        from fable import mute
        mute.set_muted("s-mute", True)
        r = self.hook({"hook_event_name": "PreCompact", "session_id": "s-mute",
                       "transcript_path": self.live})
        self.assertEqual(r["fat_appended"], 2)


class TestMuteAtTheMcpLayer(MuteBase):
    def test_tools_call_is_refused_under_env_mute(self):
        from fable import mcp
        os.environ["FABLE_MUTE"] = "1"
        reply = mcp.handle(self.dbpath, {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "fable_search", "arguments": {"query": "auth"}}})
        self.assertTrue(reply["result"]["isError"])
        self.assertIn("MUTED", reply["result"]["content"][0]["text"])

    def test_tools_call_works_when_not_muted(self):
        from fable import mcp
        reply = mcp.handle(self.dbpath, {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "fable_search", "arguments": {"query": "auth"}}})
        self.assertFalse(reply["result"]["isError"])

    def test_a_marker_refuses_mcp_without_a_restart(self):
        """The sub-agent path. PreToolUse never fires inside a sub-agent
        (measured: 3,010 injections across main transcripts, 0 across 632
        sub-agent ones), so the shared MCP server is the only place they can be
        silenced - and it must honour a marker flipped mid-run, not just the
        env var read at launch."""
        from fable import mcp, mute
        call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "fable_search",
                           "arguments": {"query": "auth"}}}
        self.assertFalse(mcp.handle(self.dbpath, call)["result"]["isError"])
        mute.set_muted(None, True)          # global marker, no process restart
        self.assertTrue(mcp.handle(self.dbpath, call)["result"]["isError"])
        mute.set_muted(None, False)
        self.assertFalse(mcp.handle(self.dbpath, call)["result"]["isError"])

    def test_fable_mute_stays_reachable_while_muted(self):
        """Otherwise muting strands the orchestrator with no way to lift it."""
        from fable import mcp, mute
        mute.set_muted(None, True)
        reply = mcp.handle(self.dbpath, {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "fable_mute", "arguments": {"on": False}}})
        self.assertFalse(reply["result"]["isError"])
        self.assertFalse(mute.is_muted())

    def test_deny_text_does_not_coach_lifting_the_mute(self):
        """A sub-agent told how to unmute itself would undo the isolation it
        was spawned for."""
        from fable import mute
        low = mute.DENY.lower()
        for coach in ("mute off", "fable_mute", "unmute", "fable_mute(on"):
            self.assertNotIn(coach, low)

    def test_fable_mute_tool_is_declared(self):
        from fable import mcp
        names = {t["name"] for t in mcp.TOOLS}
        self.assertIn("fable_mute", names)

    def test_the_cli_dispatcher_ignores_the_env_var(self):
        """`fable search` in a shell that exported FABLE_MUTE for an agent must
        still work - the mute belongs to the MCP protocol path, not to the
        shared tool dispatcher the CLI bridges through."""
        from fable import mcp
        os.environ["FABLE_MUTE"] = "1"
        out = mcp._call_tool(self.dbpath, "fable_search", {"query": "auth"})
        self.assertNotIn("MUTED", out)


class TestMuteApiAndCli(MuteBase):
    def test_api_get_and_post_round_trip(self):
        from fable import serve
        self.assertFalse(serve.api_mute(self.dbpath, {})["muted"])
        serve.post_mute(self.dbpath, {"session_id": "s-mute", "on": True})
        st = serve.api_mute(self.dbpath, {"session": ["s-mute"]})
        self.assertTrue(st["muted"])
        self.assertEqual(st["reason"], "session")
        serve.post_mute(self.dbpath, {"session_id": "s-mute", "on": False})
        self.assertFalse(serve.api_mute(self.dbpath, {"session": ["s-mute"]})
                         ["muted"])

    def test_a_session_mute_does_not_touch_the_global_switch(self):
        """The Prune surface toggles ONE session; the Settings card shows the
        global switch. If a session-scoped POST set the global marker, muting
        one session would silently run every session cold."""
        from fable import serve
        serve.post_mute(self.dbpath, {"session_id": "s-mute", "on": True})
        glob = serve.api_mute(self.dbpath, {})      # no session param
        self.assertFalse(glob["muted"], "a session mute leaked into the global switch")
        self.assertFalse(glob["global"])
        self.assertEqual(glob["sessions"], ["s-mute"])

    def test_both_uis_expose_mute(self):
        """fable ships TWO dashboards - dashboard.html at / and the DC at /ui/.
        A recorded gotcha from the proxy short-circuit toggle: updating one and
        not the other leaves the control missing in whichever view the user
        actually opens. Mute must exist in both, with a per-session path in
        each, or 'mute this session from the UI' is answered only by luck."""
        import os
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        v1 = open(os.path.join(root, "fable", "dashboard.html"),
                  encoding="utf-8").read()
        v2 = open(os.path.join(root, "fable", "ui",
                               "Fable Recall Modular.dc.html"),
                  encoding="utf-8").read()
        for label, src, per_session in (("V1 dashboard.html", v1, "muteSession"),
                                        ("V2 dc.html", v2, "muMuteOne")):
            assert "/api/mute" in src, "%s never calls /api/mute" % label
            assert per_session in src, (
                "%s has no per-session mute control (%s missing) - only a "
                "global switch" % (label, per_session))
        # ...and it must be reachable from SETTINGS. Both UIs first shipped the
        # per-session control somewhere else (V2 put it on the Prune tab), and
        # the user could not find it: a switch is looked for in Settings.
        for label, src, marker in (
                ("V1 dashboard.html", v1, "Run cold (mute recall)"),
                ("V2 dc.html", v2, "mute one session only")):
            assert marker in src, (
                "%s: the per-session mute picker is not in the Settings "
                "surface (%r missing) - users look for a switch in Settings"
                % (label, marker))

    def test_cli_toggles(self):
        from fable.cli import build_parser
        from fable import mute
        p = build_parser()
        a = p.parse_args(["mute", "on", "--session", "s-mute"])
        a.fn(a)
        self.assertTrue(mute.is_muted("s-mute"))
        a = p.parse_args(["mute", "off", "--session", "s-mute"])
        a.fn(a)
        self.assertFalse(mute.is_muted("s-mute"))


if __name__ == "__main__":
    unittest.main()
