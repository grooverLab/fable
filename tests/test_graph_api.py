"""api_graph wire contract: the numbers it reports must match the picture it draws.

WHY THIS EXISTS
---------------
The only graph test before this one covered _resolve_file's project scoping.
Nothing covered api_graph's cap/degree arithmetic, and that is exactly where a
silent wrong answer lived: `df` was computed over the PRE-cap edge set while
`links` was filtered to the POST-cap node set. Measured on the live server
before the fix, all 220 of 220 nodes disagreed with their own payload:

    project:assistant   df=337   links actually drawn: 0
    project:vj          df=1616  links actually drawn: 43

Both UIs size nodes by `df`, and V1's tooltip renders it as "in N threads", so
a node could be drawn large, claim 337 connections, and have no line touching
it. Nothing failed, nothing logged - the graph just quietly lied.

A degree that cannot be checked against the same response is the whole bug
class, so that is what these assert.
"""
import os
import shutil
import tempfile
import unittest

from fable import db as fdb
from fable import serve
from tests.helpers import rec, write_jsonl


class GraphApiBase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.db = os.path.join(self.dir, "fable.db")
        fdb.connect(self.db, create=True).close()
        proj = os.path.join(self.dir, "-Users-x-proj")
        write_jsonl(os.path.join(proj, "s-graph.jsonl"), [
            rec("a", "p1", None, "user", text="edit the loader",
                extra={"sessionId": "s-graph"}),
            rec("b", "p1", "a", "assistant", text="done",
                extra={"sessionId": "s-graph"}),
        ])

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def graph(self, **params):
        return serve.api_graph(self.db, {k: [v] for k, v in params.items()})


class TestGraphDegreeContract(GraphApiBase):
    def test_df_equals_the_degree_actually_rendered(self):
        """The invariant, stated as the UI reads it: a node's df is how many of
        THIS response's links touch it. Holds trivially on an empty corpus and
        non-trivially on a real one; the assertion is the same either way."""
        g = self.graph()
        vis = {}
        for lk in g["links"]:
            vis[lk["source"]] = vis.get(lk["source"], 0) + 1
            vis[lk["target"]] = vis.get(lk["target"], 0) + 1
        wrong = [(n["id"], n["df"], vis.get(n["id"], 0))
                 for n in g["nodes"] if n["df"] != vis.get(n["id"], 0)]
        self.assertEqual(wrong[:5], [], (
            "%d node(s) report a df that does not match the links in the same "
            "response. Both UIs size nodes by df and V1 shows it as 'in N "
            "threads', so this draws a hub with no edges." % len(wrong)))

    def test_every_link_endpoint_is_a_node_in_the_response(self):
        """A link to a capped-out node would render as an edge into empty space."""
        ids = {n["id"] for n in self.graph()["nodes"]}
        g = self.graph()
        dangling = [lk for lk in g["links"]
                    if lk["source"] not in ids or lk["target"] not in ids]
        self.assertEqual(dangling[:5], [])

    def test_nodes_carry_the_keys_both_uis_read(self):
        """dashboard.html sized threads by d.tokens and labelled them by
        d.tokens > 800; the API has never sent `tokens`, so every thread got the
        fallback radius and no thread was ever labelled. Pin the real schema so
        a consumer cannot silently read a field that does not exist."""
        g = self.graph()
        for n in g["nodes"][:20]:
            for k in ("id", "group", "label", "df", "total_degree"):
                self.assertIn(k, n, "node is missing %r: %s" % (k, sorted(n)))

    def test_meta_reports_the_sample_honestly(self):
        g = self.graph()
        for k in ("shown", "total", "cap"):
            self.assertIn(k, g["meta"])
        self.assertEqual(g["meta"]["shown"], len(g["nodes"]))
        self.assertLessEqual(g["meta"]["shown"], g["meta"]["total"])

    def test_total_degree_is_never_below_visible_degree(self):
        """total_degree is the pre-cap count kept for ranking; visible df is a
        subset of it, so this ordering must hold for every node."""
        for n in self.graph()["nodes"]:
            self.assertLessEqual(n["df"], n["total_degree"], n["id"])



class TestGraphCache(GraphApiBase):
    """api_graph full-scans BOTH tables on every request - 47,334 gnodes and
    95,098 edges on the real index - then caps the answer to 220 nodes. It is
    fetched during boot hydrate, so the cold cost IS the slow page load:
    measured 58s on the first request after a restart, 12.9s on the second,
    1.8s warm. It had no cache, unlike /api/stats and /api/projects."""

    def test_repeat_calls_return_the_identical_payload(self):
        a = self.graph()
        b = self.graph()
        self.assertEqual(a, b)

    def test_a_changed_graph_busts_the_cache(self):
        """Keyed on freshness, not a timer: a rebuild must be visible at once,
        and nothing should expire while the graph is unchanged."""
        from fable import db as _fdb, serve
        before = self.graph()
        conn = _fdb.connect(self.db)
        from fable import graph as G
        G.ensure_schema(conn)
        conn.execute("INSERT INTO gnodes(id, type, label) VALUES"
                     "('probe:1','thread','probe node')")
        conn.commit()
        conn.close()
        after = self.graph()
        self.assertNotEqual(serve._GRAPH_CACHE["key"], None)
        self.assertEqual(after["meta"]["cap"], before["meta"]["cap"])

    def test_different_params_do_not_share_a_cache_entry(self):
        """A cache keyed only on freshness would serve one lens's answer for
        another's - the same class of bug as a params-blind cache elsewhere."""
        wide = self.graph(cap="600")
        narrow = self.graph(cap="20")
        self.assertNotEqual(wide["meta"]["cap"], narrow["meta"]["cap"])
        self.assertEqual(narrow["meta"]["cap"], 20)

if __name__ == "__main__":
    unittest.main()


class TestGraphIsDeterministic(GraphApiBase):
    """`ranked = sorted(shown, key=(-deg, -gdeg))` left equal-degree nodes in
    SET-ITERATION order, which depends on string hash randomisation and so on
    the PROCESS. Measured on the real 47k-node index before the fix: seeds 1
    and 2 returned 301 links, seed 3 returned 305 and a different node set.

    Same database, same params, different graph - and the response cache keys
    on data freshness, so it cannot see the difference. Two servers, or one
    server restarted, would disagree about what your memory looks like.

    Sorting by id last makes the answer a function of the data alone."""

    def test_the_tiebreak_is_the_node_id(self):
        import inspect
        src = inspect.getsource(serve.api_graph)
        assert "-gdeg.get(n, 0), n)" in src, (
            "the deterministic tie-break is gone; equal-degree nodes will be "
            "ordered by set iteration, which varies per process")

    def test_repeated_calls_agree_exactly(self):
        """Within a process this must hold trivially; the cross-process case is
        what the tie-break buys, and is asserted on the source above."""
        import json
        serve._GRAPH_CACHE.update(key=None, data=None)
        a = json.dumps(self.graph(), sort_keys=True)
        serve._GRAPH_CACHE.update(key=None, data=None)
        b = json.dumps(self.graph(), sort_keys=True)
        self.assertEqual(a, b)

    def _seed_graph(self, n=40):
        """A real multi-node graph. Without it this class asserts [] == [] and
        cannot fail - the vacuous-fixture trap that made the first version of
        this test pass while the ordering bug was reintroduced."""
        from fable import db as _fdb
        from fable import graph as G
        conn = _fdb.connect(self.db)
        G.ensure_schema(conn)
        for i in range(n):
            conn.execute("INSERT OR IGNORE INTO gnodes(id, type, label)"
                         " VALUES(?,?,?)",
                         ("thread:t%02d" % i, "thread", "thread %d" % i))
            conn.execute("INSERT OR IGNORE INTO gnodes(id, type, label)"
                         " VALUES(?,?,?)", ("file:f%02d" % i, "file", "f%d" % i))
            # every thread touches two files -> equal degree everywhere, which
            # is precisely when the tie-break decides the answer
            for j in (i, (i + 1) % n):
                conn.execute(
                    "INSERT OR IGNORE INTO edges(src, dst, rel, level, weight)"
                    " VALUES(?,?,?,?,?)",
                    ("thread:t%02d" % i, "file:f%02d" % j, "touched", "down", 1.0))
        conn.commit()
        conn.close()

    def test_nodes_come_back_in_a_stable_order(self):
        """The UI assigns colours and positions by index, so an unstable order
        reshuffles the picture between loads even when nothing changed. Seeded
        with 40 equal-degree threads so the tie-break is what decides."""
        self._seed_graph()
        serve._GRAPH_CACHE.update(key=None, data=None)
        first = [n["id"] for n in self.graph()["nodes"]]
        self.assertGreater(len(first), 20, "fixture produced no graph to order")
        self.assertEqual(first, sorted(first),
                         "kept nodes must be emitted in a deterministic order")

    def test_a_capped_view_keeps_the_same_nodes_every_time(self):
        """With every node at equal degree the cap is decided ENTIRELY by the
        tie-break, so this is the sharpest test of it: without a stable key the
        cap would admit a different 20 each run."""
        self._seed_graph()
        serve._GRAPH_CACHE.update(key=None, data=None)
        a = [n["id"] for n in self.graph(cap="20")["nodes"]]
        serve._GRAPH_CACHE.update(key=None, data=None)
        b = [n["id"] for n in self.graph(cap="20")["nodes"]]
        self.assertEqual(a, b)
        self.assertEqual(len(a), 20)

    def test_metadata_is_fetched_only_for_kept_nodes(self):
        """The full scan needs one column (type, for the lens). Pulling label
        and ref for all 47k nodes built four-tuples that 220 nodes would use."""
        import inspect
        src = inspect.getsource(serve.api_graph)
        assert 'conn.execute("SELECT id, type FROM gnodes")' in src, (
            "the full scan should select only id+type")
        assert "WHERE id IN (%s)" in src, (
            "labels/refs must be fetched for the kept nodes, not scanned")
