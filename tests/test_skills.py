import json
import os
import shutil
import tempfile
import unittest

from fable import db as fdb
from fable import skills


class TestSkills(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.db = os.path.join(self.dir, "f.db")
        fdb.connect(self.db, create=True).close()
        # a real recurring PROCEDURE — 3 threads, 2 sessions, SAME 3 files
        for i, sid in enumerate(["s1", "s1", "s2"]):
            self._card(f"p{i}", sid, "set up a new sled crate",
                       ["arena/sled-x/Cargo.toml", "arena/sled-x/src/lib.rs",
                        "arena-core/contracts.rs"],
                       decisions=[f"impl one trait in sled-{i}"],
                       gotchas=["sleds import only arena-core"],
                       directives=["follow the SLED pattern"])
        # recurring + multi-file (passes the >=3-file pre-filter) but NOT a
        # procedure — every thread touches DIFFERENT basenames, so the consistency
        # gate rejects it
        for i, sid in enumerate(["s3", "s4", "s5"]):
            self._card(f"q{i}", sid, "fix a bug",
                       [f"random/a{i}.rs", f"random/b{i}.rs", f"random/c{i}.rs"])

    def tearDown(self):
        shutil.rmtree(self.dir)

    def _card(self, pid, sid, title, files, decisions=None, gotchas=None,
              directives=None):
        c = fdb.connect(self.db)
        c.execute("INSERT OR REPLACE INTO threads(prompt_id, session_id)"
                  " VALUES(?,?)", (pid, sid))
        c.execute("INSERT OR IGNORE INTO sessions(session_id, project)"
                  " VALUES(?,?)", (sid, "fable"))
        c.execute(
            "INSERT INTO cards(prompt_id, title, summary, files, outcome,"
            " est_tokens, created_at, decisions, directives, gotchas, lessons)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (pid, title, title, json.dumps(files), "success", 2000, "2026-06-01",
             json.dumps(decisions or []), json.dumps(directives or []),
             json.dumps(gotchas or []), json.dumps([])))
        c.commit()
        c.close()

    def _detect(self):
        # no embedding backend in CI → force the two clusters
        def fake(texts, conn, sim=0.82, weights=None, trunc=256):
            return [[i for i, t in enumerate(texts) if "sled" in t],
                    [i for i, t in enumerate(texts) if "bug" in t]]
        orig = skills._cluster_texts
        skills._cluster_texts = fake
        try:
            return skills.detect_candidates(self.db, min_recurrence=3,
                                            min_sessions=2)
        finally:
            skills._cluster_texts = orig

    def test_detects_procedure_rejects_file_diverse(self):
        cands = self._detect()
        slugs = [c["slug"] for c in cands]
        self.assertIn("set-up-a-new-sled-crate", slugs)   # consistent files → skill
        self.assertNotIn("fix-a-bug", slugs)              # diverse files → rejected
        c = next(c for c in cands if c["slug"] == "set-up-a-new-sled-crate")
        self.assertEqual(c["recurrence"], 3)
        self.assertEqual(c["sessions"], 2)
        self.assertIn("contracts.rs", c["core_files"])   # basename — skill is global

    def test_brief_has_when_procedure_pitfalls_evidence(self):
        self._detect()
        brief = skills.skill_brief(self.db, "set-up-a-new-sled-crate")
        self.assertIn("# Skill brief: set up a new sled crate", brief)
        self.assertIn("follow the SLED pattern", brief)         # directive → When
        self.assertIn("impl one trait", brief)                  # decision → Procedure
        self.assertIn("sleds import only arena-core", brief)    # gotcha → Pitfalls
        self.assertIn('fable_thread("', brief)                  # evidence pointer
        self.assertIn("← representative", brief)

    def test_triage_status_not_clobbered_on_redetect(self):
        self._detect()
        skills.set_status(self.db, "set-up-a-new-sled-crate", "approved")
        self._detect()                                          # re-run detection
        approved = skills.list_candidates(self.db, status="approved")
        self.assertEqual([r["slug"] for r in approved],
                         ["set-up-a-new-sled-crate"])           # still approved

    def test_serve_endpoints_unwrap_parse_qs_lists(self):
        # do_GET passes parse_qs output, where EVERY value is a LIST — the
        # endpoints must unwrap or skill_brief binds a list to SQL and raises
        # ProgrammingError (the bug that shipped). This goes through the real
        # request-param shape, not a direct string call.
        from fable import serve
        self._detect()
        r = serve.api_skills(self.db, {"status": ["candidate"]})
        self.assertTrue(r["candidates"])
        slug = r["candidates"][0]["slug"]
        b = serve.api_skills_brief(self.db, {"slug": [slug]})   # list param
        self.assertEqual(b["slug"], slug)
        self.assertIn("# Skill brief", b["brief"])
        self.assertIn("candidates", serve.api_skills(self.db, {}))   # no-param

    def test_cluster_refine_ejects_truncation_false_merge(self):
        # the two-stage clusterer's quality invariant: A and B share the first 4
        # (trunc) dims but DIVERGE in the tail, so the coarse 4-dim pass MERGES
        # them; the full 8-dim refine MUST eject B (cos 0). C is full-dim-close to
        # A and stays. Truncation may only PROPOSE a pair; the full vector disposes.
        from fable import embeddings as emb
        vecs = {"A": [1, 1, 1, 1, 1, 1, 1, 1],
                "B": [1, 1, 1, 1, -1, -1, -1, -1],   # first-4 identical, tail flipped
                "C": [1, 1, 1, 1, 0.9, 0.9, 0.9, 0.9]}
        texts = ["A", "B", "C"]
        o_emb, o_bk = skills._embed_cached, emb.backend
        skills._embed_cached = lambda conn, ts: {t: vecs[t] for t in ts}
        emb.backend = lambda: "fake"
        try:
            cl = skills._cluster_texts(texts, None, sim=0.82, weights=[3, 2, 1],
                                       trunc=4)
        finally:
            skills._embed_cached, emb.backend = o_emb, o_bk
        groups = sorted(sorted(texts[i] for i in c) for c in cl)
        self.assertIn(["A", "C"], groups)     # full-dim-close → clustered
        self.assertIn(["B"], groups)          # truncation-inflated → ejected

    def test_retire_stale_candidate_only(self):
        # a detection run produces only {live-one}; an un-triaged candidate it no
        # longer finds is soft-retired to 'stale', but rows the USER triaged
        # (approved/rejected) are never touched — their decision outlives the machine.
        c = fdb.connect(self.db)
        c.execute(skills._SKILL_DDL)
        for slug, st in [("live-one", "candidate"), ("orphan-one", "candidate"),
                         ("kept-approved", "approved"),
                         ("kept-rejected", "rejected")]:
            c.execute("INSERT INTO skill_candidates(slug, title, status)"
                      " VALUES(?,?,?)", (slug, slug, st))
        c.commit()
        n = skills._retire_stale(c, {"live-one"})        # this run found only live-one
        c.commit()
        got = dict(c.execute("SELECT slug, status FROM skill_candidates").fetchall())
        c.close()
        self.assertEqual(n, 1)                            # only the orphan candidate
        self.assertEqual(got["live-one"], "candidate")    # still produced → kept
        self.assertEqual(got["orphan-one"], "stale")      # not produced → retired
        self.assertEqual(got["kept-approved"], "approved")    # triage untouched
        self.assertEqual(got["kept-rejected"], "rejected")    # triage untouched

    def test_list_hides_stale_by_default(self):
        c = fdb.connect(self.db)
        c.execute(skills._SKILL_DDL)
        for slug, st in [("a", "candidate"), ("b", "stale")]:
            c.execute("INSERT INTO skill_candidates(slug, title, status, prompt_ids,"
                      " core_files) VALUES(?,?,?,'[]','[]')", (slug, slug, st))
        c.commit()
        c.close()
        default = {r["slug"] for r in skills.list_candidates(self.db)}
        self.assertIn("a", default)
        self.assertNotIn("b", default)                    # stale hidden by default
        only = {r["slug"] for r in skills.list_candidates(self.db, status="stale")}
        self.assertEqual(only, {"b"})                     # explicit filter still shows


if __name__ == "__main__":
    unittest.main()
