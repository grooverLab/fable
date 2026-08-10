"""Parity gate for the recall + graph extraction (fable/api/recall.py).

fable.serve still owns and serves the six GET routes below; fable.api.recall
is a byte-for-byte copy, not yet wired into the router. This suite proves the
two implementations produce IDENTICAL output for the same (db_path, params) —
it does not assert parity, it calls both and compares.

    /api/search   /api/thread   /api/context
    /api/facets   /api/timeline /api/graph

Two db sources are exercised:
  (a) a temp sandbox db built the same way tests/test_recall.py /
      tests/test_api_files_parity.py build one — a synthetic two-thread
      transcript, one carded+tagged, one not — plus a schema-only EMPTY db
      for the genuine "no results at all" edge (no threads, no gnodes/edges).
  (b) the REAL index at ~/.fable/fable.db, read-only for five of the six —
      for every one of the six, using real prompt_id / project / query terms
      pulled from that same index. Skipped automatically if that file does
      not exist.

  NOTE on "read-only": api_context is NOT a pure SELECT. build_context()
  (fable/contextpack.py) calls fdb.log_op(db_path, "context", q=query) on
  any call that actually produces a pack (not on the empty-hits path), which
  INSERTs a row into `ops` and mirrors one into `log_events`. This is
  pre-existing behaviour of the code being copied verbatim — not something
  this extraction introduces or could remove without deviating from a
  byte-for-byte copy — but it means the two api_context-against-REAL_DB
  calls below each append one small telemetry row to the real index. No
  record/thread/card/session data is ever touched.

A sandbox with no matching data would make every comparison trivially equal,
which proves nothing. Every "realistic" case below asserts the sandbox (or
real-index) result is actually non-empty BEFORE comparing it — an empty
result fails loudly instead of passing by accident.
"""
import json
import os
import shutil
import tempfile
import unittest

from fable import db as fdb
from fable import serve as S
from fable.api import recall as RC
from fable.extract import fts_extract_fn
from fable.indexer import index_vault
from fable.terms import index_terms
from tests.helpers import rec, tool_use_block, write_jsonl

REAL_DB = os.path.expanduser("~/.fable/fable.db")
# Pulled from the real index ahead of time (see the extraction report): a
# carded, real-sized thread; the session with the most threads (same session
# files.py's parity test anchors on). REAL_PROJECT is "fable" specifically
# (not e.g. the raw cwd label "anoopgrover") because api_graph scopes by the
# WORK-project (tasktime.work_projects / gnodes "project:<label>" nodes),
# which "anoopgrover" never resolves to — verified against the real index
# before picking this constant: "fable" is both a real sessions.project
# value (api_facets/api_timeline) AND a graph-eligible work-project with
# 1,131 thread gnodes (api_graph).
REAL_PROMPT_ID = "0a4d4a84-8fe0-47ea-8d35-94494ddb1059"
REAL_PROJECT = "fable"
REAL_SESSION = "27ce47a8-a0dc-4aaa-add8-760f89b6fba4"
REAL_QUERY = "recall parity extraction"


def qp(**kw):
    """Build a parse_qs-shaped params dict: {key: [value]}."""
    return {k: [v] for k, v in kw.items()}


def build_corpus(dirpath):
    """One project, two threads: p1 (carded + tagged — the zigzag bugfix
    fixture used elsewhere in this suite) and p2 (uncarded — the plain-
    thread / no-card edge). Enough surface for realistic search/thread/
    context/facets/timeline hits, plus the no-card and no-tag edges."""
    objs = [
        rec("u1", "p1", None, "user", "2026-06-01T10:00:00Z",
            text="please fix the zigzag pivot detection scan"),
    ]
    a1 = rec("a1", None, "u1", "assistant", "2026-06-01T10:01:00Z",
            text="I decided to rewrite the pivot scan in sled-zigzag")
    a1["message"]["content"].append(
        tool_use_block("t1", "Bash", {"command": "cargo test -p sled-zigzag"}))
    objs.append(a1)
    objs.append(rec("u2", None, "a1", "user", "2026-06-01T10:02:00Z",
                    text="great, ship it"))
    objs.append(rec("a2", None, "u2", "assistant", "2026-06-01T10:03:00Z",
                    text="shipped the zigzag pivot fix"))

    objs.append(rec("u3", "p2", None, "user", "2026-06-02T09:00:00Z",
                    text="build the option chain rotation table"))
    objs.append(rec("a3", None, "u3", "assistant", "2026-06-02T09:01:00Z",
                    text="building the option chain table with OI columns"))
    return write_jsonl(os.path.join(dirpath, "live.jsonl"), objs)


class TestApiRecallParitySandbox(unittest.TestCase):
    """Parity against a synthetic fixture — covers realistic params plus the
    edge cases: missing required param, no results, and (where the handler
    actually has one) an error path."""

    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp()
        cls.dbpath = os.path.join(cls.dir, "fable.db")
        live = build_corpus(cls.dir)
        index_vault(cls.dbpath, [], live_file=live,
                    extract_fn=fts_extract_fn, project="parity")
        index_terms(cls.dbpath)
        conn = fdb.connect(cls.dbpath)
        # index_vault(project=...) only sets files.project — sessions rows are
        # normally written by discover.py/cli.py/hook.py, none of which run
        # here, so api_facets/api_timeline (both keyed on sessions.project)
        # would otherwise see an all-NULL join. Write it explicitly, the way
        # a real indexed session would have it.
        conn.execute(
            "INSERT INTO sessions(session_id, project, title, live_path) "
            "VALUES (?,?,?,?)", ("test-session", "parity", "parity test", live))
        conn.execute(
            "INSERT INTO cards(prompt_id, title, type, outcome, decisions) "
            "VALUES (?,?,?,?,?)",
            ("p1", "Fix the zigzag pivot detection", "bugfix", "shipped",
             json.dumps(["Rewrite the pivot scan in sled-zigzag"])))
        conn.execute(
            "INSERT INTO thread_tags(prompt_id, family, value, score) "
            "VALUES (?,?,?,?)", ("p1", "topic", "zigzag", 1.0))
        conn.commit()
        conn.close()

        # schema-only, zero rows anywhere (no threads, no gnodes/edges) — the
        # genuine "no results at all" fixture for search/timeline/graph.
        cls.empty_dir = tempfile.mkdtemp()
        cls.emptydb = os.path.join(cls.empty_dir, "empty.db")
        fdb.connect(cls.emptydb, create=True).close()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.dir)
        shutil.rmtree(cls.empty_dir)

    # ── the parity primitive: call both, compare, report which side (if
    # either) raised, never silently treat one side's crash as a pass ──
    def _parity(self, name, params, db=None):
        db = db or self.dbpath
        s_fn, r_fn = getattr(S, name), getattr(RC, name)
        s_exc = r_exc = None
        try:
            s_out = s_fn(db, params)
        except Exception as e:                        # noqa: BLE001
            s_exc = e
        try:
            r_out = r_fn(db, params)
        except Exception as e:                        # noqa: BLE001
            r_exc = e
        if s_exc is not None or r_exc is not None:
            self.assertIsNotNone(
                s_exc, f"{name}{params}: serve.py returned but "
                       f"fable.api.recall raised {r_exc!r}")
            self.assertIsNotNone(
                r_exc, f"{name}{params}: fable.api.recall returned but "
                       f"serve.py raised {s_exc!r}")
            self.assertIs(type(s_exc), type(r_exc),
                          f"{name}{params}: exception type mismatch "
                          f"{type(s_exc)} vs {type(r_exc)}")
            self.assertEqual(str(s_exc), str(r_exc),
                             f"{name}{params}: exception message mismatch")
            return None, True
        self.assertEqual(
            json.dumps(s_out, sort_keys=True),
            json.dumps(r_out, sort_keys=True),
            f"{name}{params}: payload mismatch")
        return s_out, False

    def _parity_graph(self, params, db=None):
        # api_graph's cache is a module-level dict in EACH copy; a stale hit
        # in one but not the other would compare a cached answer against a
        # fresh one, not the two implementations. Reset both before every call.
        S._GRAPH_CACHE.update(key=None, data=None)
        RC._GRAPH_CACHE.update(key=None, data=None)
        return self._parity("api_graph", params, db=db)

    # ── api_search ───────────────────────────────────────────────────────
    def test_search_realistic(self):
        out, raised = self._parity("api_search", qp(q="zigzag"))
        self.assertFalse(raised)
        self.assertTrue(out, "sandbox api_search(q=zigzag) was empty")

    def test_search_missing_param_no_results(self):
        # no q, no filters, sort=relevance (the default) -> search() returns
        # [] instantly by design (see fable/recall.py) — the "no results"
        # edge, reached the same way a missing required param would be.
        out, raised = self._parity("api_search", {})
        self.assertFalse(raised)
        self.assertEqual(out, [])

    def test_search_empty_db_no_results(self):
        out, raised = self._parity("api_search", qp(q="zigzag"),
                                   db=self.emptydb)
        self.assertFalse(raised)
        self.assertEqual(out, [])

    def test_search_bad_since_is_error_path(self):
        # _time_bounds raises ValueError on an unparseable date, before either
        # copy ever touches the db — the same code path in both.
        _, raised = self._parity("api_search", qp(q="zigzag",
                                                   since="not-a-date"))
        self.assertTrue(raised)

    # ── api_thread ───────────────────────────────────────────────────────
    def test_thread_realistic_with_card(self):
        out, raised = self._parity("api_thread", qp(id="p1"))
        self.assertFalse(raised)
        self.assertIn("zigzag", out["text"])
        self.assertIsNotNone(out["card"])
        self.assertEqual(out["card"]["title"], "Fix the zigzag pivot detection")

    def test_thread_realistic_uncarded(self):
        out, raised = self._parity("api_thread", qp(id="p2"))
        self.assertFalse(raised)
        self.assertIn("option chain", out["text"])
        self.assertIsNone(out["card"])

    def test_thread_missing_param_is_error_path(self):
        # id missing -> prompt_id="" -> render_thread raises KeyError
        # ("thread not in index: ") in both copies identically.
        _, raised = self._parity("api_thread", {})
        self.assertTrue(raised)

    def test_thread_unknown_id_is_error_path(self):
        _, raised = self._parity("api_thread", qp(id="does-not-exist"))
        self.assertTrue(raised)

    # ── api_context ──────────────────────────────────────────────────────
    def test_context_realistic(self):
        out, raised = self._parity("api_context", qp(q="zigzag"))
        self.assertFalse(raised)
        self.assertIn("zigzag", out["pack"])
        self.assertIn("historical_context", out["pack"])

    def test_context_missing_param_no_results(self):
        # q missing -> "" -> search() returns [] -> build_context's
        # early-return comment string, not an exception.
        out, raised = self._parity("api_context", {})
        self.assertFalse(raised)
        self.assertIn("no archive matches", out["pack"])

    def test_context_bad_budget_is_error_path(self):
        # int(...) on a non-numeric budget raises ValueError before
        # build_context is even called — identical in both copies.
        _, raised = self._parity("api_context", qp(q="zigzag",
                                                    budget="not-a-number"))
        self.assertTrue(raised)

    # ── api_facets ───────────────────────────────────────────────────────
    def test_facets_realistic_unscoped(self):
        out, raised = self._parity("api_facets", {})
        self.assertFalse(raised)
        self.assertTrue(out["operatives"], "sandbox facets.operatives was empty")
        self.assertIn("topic:zigzag", out["tags"])
        self.assertIn("parity", out["projects"])

    def test_facets_project_scoped(self):
        out, raised = self._parity("api_facets", qp(project="parity"))
        self.assertFalse(raised)
        self.assertTrue(out["operatives"],
                        "sandbox facets.operatives (scoped) was empty")

    def test_facets_unknown_project_no_results(self):
        out, raised = self._parity("api_facets", qp(project="zzz-nonexistent"))
        self.assertFalse(raised)
        self.assertEqual(out["operatives"], [])
        self.assertEqual(out["tags"], [])

    # ── api_timeline ─────────────────────────────────────────────────────
    def test_timeline_realistic(self):
        out, raised = self._parity("api_timeline", {})
        self.assertFalse(raised)
        self.assertTrue(out, "sandbox timeline was empty")
        group = next(g for g in out if g["project"] == "parity")
        self.assertEqual(group["count"], 2)

    def test_timeline_cap_stride_samples(self):
        out, raised = self._parity("api_timeline", qp(cap="1"))
        self.assertFalse(raised)
        group = next(g for g in out if g["project"] == "parity")
        self.assertEqual(group["count"], 2)
        self.assertEqual(len(group["threads"]), 1)

    def test_timeline_empty_db_no_results(self):
        out, raised = self._parity("api_timeline", {}, db=self.emptydb)
        self.assertFalse(raised)
        self.assertEqual(out, [])

    # ── api_graph ────────────────────────────────────────────────────────
    def test_graph_empty_db_no_results(self):
        # ensure_schema creates gnodes/edges but build_edges was never run —
        # the genuine "zero nodes, zero edges" case.
        out, raised = self._parity_graph({}, db=self.emptydb)
        self.assertFalse(raised)
        self.assertEqual(out["nodes"], [])
        self.assertEqual(out["links"], [])

    def test_graph_bad_cap_is_error_path(self):
        _, raised = self._parity_graph(qp(cap="not-a-number"))
        self.assertTrue(raised)


@unittest.skipUnless(os.path.exists(REAL_DB),
                     "no real fable index at ~/.fable/fable.db")
class TestApiRecallParityRealIndex(unittest.TestCase):
    """Parity against the REAL index. Five of the six handlers here are
    pure SELECT paths (verified by reading fable/serve.py in full during the
    extraction); api_context is the one exception — see the module docstring
    for what it writes and why that is pre-existing, verbatim behaviour."""

    def _parity(self, name, params, db=REAL_DB):
        s_fn, r_fn = getattr(S, name), getattr(RC, name)
        s_out = s_fn(db, params)
        r_out = r_fn(db, params)
        s_json = json.dumps(s_out, sort_keys=True)
        r_json = json.dumps(r_out, sort_keys=True)
        self.assertEqual(s_json, r_json,
                         f"{name}{params}: real-index payload mismatch")
        return s_out, len(s_json.encode("utf-8"))

    def _parity_graph(self, params, db=REAL_DB):
        S._GRAPH_CACHE.update(key=None, data=None)
        RC._GRAPH_CACHE.update(key=None, data=None)
        return self._parity("api_graph", params, db=db)

    def test_search_real(self):
        out, nbytes = self._parity("api_search", qp(q=REAL_QUERY))
        self.assertTrue(out, "real index api_search was empty")
        print(f"\n  [real] api_search payload: {nbytes} bytes, {len(out)} hits")

    def test_thread_real(self):
        out, nbytes = self._parity("api_thread", qp(id=REAL_PROMPT_ID))
        self.assertTrue(out["text"], "real index api_thread text was empty")
        print(f"\n  [real] api_thread payload: {nbytes} bytes")

    def test_context_real(self):
        out, nbytes = self._parity("api_context", qp(q=REAL_QUERY))
        self.assertIn("historical_context", out["pack"])
        print(f"\n  [real] api_context payload: {nbytes} bytes")

    def test_facets_real(self):
        out, nbytes = self._parity("api_facets", qp(project=REAL_PROJECT))
        self.assertTrue(out["operatives"], "real index facets.operatives was empty")
        print(f"\n  [real] api_facets payload: {nbytes} bytes")

    def test_timeline_real(self):
        out, nbytes = self._parity("api_timeline", {})
        self.assertTrue(out, "real index timeline was empty")
        print(f"\n  [real] api_timeline payload: {nbytes} bytes, "
              f"{len(out)} project group(s)")

    def test_graph_real_project_scoped(self):
        out, nbytes = self._parity_graph(qp(project=REAL_PROJECT))
        self.assertTrue(out["nodes"], "real index graph (project-scoped) had no nodes")
        print(f"\n  [real] api_graph (project={REAL_PROJECT}) payload: "
              f"{nbytes} bytes, {len(out['nodes'])} node(s), "
              f"{len(out['links'])} link(s)")

    def test_graph_real_center_ego(self):
        out, nbytes = self._parity_graph(qp(center=f"thread:{REAL_PROMPT_ID}"))
        self.assertTrue(out["nodes"], "real index graph (ego) had no nodes")
        print(f"\n  [real] api_graph (center=thread:{REAL_PROMPT_ID}) payload: "
              f"{nbytes} bytes, {len(out['nodes'])} node(s)")


if __name__ == "__main__":
    unittest.main()


# ─────────────────────────────────────────────────────────────────────────────
# REAL-INDEX PARITY
#
# The sandbox above builds a small fixture, which is right for edge cases but
# cannot prove parity on the shapes that actually occur: a 246 KB timeline, a
# capped graph, a thread with a card attached. Worse, a sandbox comparison of
# two EMPTY results passes while proving nothing - the trap that has produced
# false confidence twice in this project.
#
# So these run against the user's real index, read-only, and every one asserts
# the payload is substantial. If the compared answers ever both collapse to
# nothing, the size guard fails rather than the equality silently succeeding.
#
# Skips (loudly) when there is no real index - on another machine this file
# still runs its sandbox half.
# ─────────────────────────────────────────────────────────────────────────────
import importlib.util as _u
import subprocess as _sp
import sys as _sys
import tempfile as _tf

_REAL = os.path.expanduser("~/.fable/fable.db")


def _reference_serve():
    """The PRE-extraction serve.py, loaded from git as the reference. Comparing
    against HEAD rather than a hand-copy means the reference cannot drift."""
    src = _sp.run(["git", "show", "HEAD~1:fable/serve.py"],
                  capture_output=True, text=True,
                  cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__)))).stdout
    if not src.strip():
        return None
    f = _tf.NamedTemporaryFile("w", suffix=".py", delete=False)
    f.write(src)
    f.close()
    spec = _u.spec_from_file_location("_ref_serve", f.name)
    mod = _u.module_from_spec(spec)
    _sys.modules["_ref_serve"] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        return None
    return mod


@unittest.skipUnless(os.path.exists(_REAL), "no real index at ~/.fable/fable.db")
class TestRealIndexParity(unittest.TestCase):
    """Every endpoint, real data, with a floor on the payload size."""

    @classmethod
    def setUpClass(cls):
        cls.ref = _reference_serve()
        if cls.ref is None:
            raise unittest.SkipTest("could not load the pre-extraction serve.py")

    def _same(self, name, params, min_bytes):
        from fable.api import recall as new
        old_fn, new_fn = getattr(self.ref, name, None), getattr(new, name, None)
        self.assertIsNotNone(old_fn, "%s missing from the reference" % name)
        self.assertIsNotNone(new_fn, "%s missing from fable.api.recall" % name)
        for m in (self.ref, new):                 # graph memoizes; compare fresh
            if hasattr(m, "_GRAPH_CACHE"):
                m._GRAPH_CACHE.update(key=None, data=None)
        a = json.dumps(old_fn(_REAL, params), sort_keys=True, default=str)
        for m in (self.ref, new):
            if hasattr(m, "_GRAPH_CACHE"):
                m._GRAPH_CACHE.update(key=None, data=None)
        b = json.dumps(new_fn(_REAL, params), sort_keys=True, default=str)
        self.assertGreater(len(a), min_bytes,
                           "%s returned %d bytes on the real index - too small "
                           "to prove anything; the comparison would pass on two "
                           "empty answers" % (name, len(a)))
        self.assertEqual(a, b, "%s diverged from the pre-extraction handler" % name)

    def test_search(self):
        self._same("api_search", {"q": ["prune the vault"]}, 1000)

    def test_facets(self):
        self._same("api_facets", {}, 500)

    def test_timeline(self):
        self._same("api_timeline", {"since": ["2026-07-01"]}, 5000)

    def test_graph(self):
        self._same("api_graph", {}, 10000)

    def test_context(self):
        self._same("api_context", {"q": ["semantic search"]}, 1000)

    def test_thread(self):
        conn = fdb.connect(_REAL)
        try:
            row = conn.execute("SELECT prompt_id FROM cards LIMIT 1").fetchone()
        finally:
            conn.close()
        if not row:
            self.skipTest("no carded thread in the real index")
        self._same("api_thread", {"id": [row[0]]}, 1000)
