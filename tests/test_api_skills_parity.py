"""Parity gate for the skills-forge extraction (fable/api/skills.py).

Third feature out of fable/serve.py, after fable/api/files.py and
fable/api/recall.py — and the first extracted and SWITCHED in one change, so
serve.py no longer has a copy to compare against. The reference is therefore
the pre-extraction serve.py loaded from git (see _reference_serve below):
comparing against a revision rather than a hand-copy means the reference
cannot drift, and the test keeps working after the change is committed.

    GET  /api/skills          GET  /api/skills/brief
    POST /api/skills/detect   POST /api/skills/triage
    POST /api/skills/build

Three things are proven here, in the order they can break:

  1. THE ROUTER ACTUALLY SWITCHED. All five paths resolve to
     fable.api.skills, serve.py defines none of them any more, and the route
     tables are the same size they were. An extraction that leaves the old
     handler wired is the failure mode that silently costs you the refactor.

  2. THE READ HANDLERS RETURN IDENTICAL BYTES, sandbox AND real index. The
     real-index half asserts a payload FLOOR: a comparison of two empty
     answers passes while proving nothing — the trap that produced false
     confidence twice in this project.

  3. THE WRITE HANDLERS DO THE SAME THING, not merely return the same dict.
     post_skills_triage/detect/build all return a trivial ack ({"started":
     True}), so return-value equality is worthless on its own. Each is driven
     against a sandbox db and its EFFECT compared: the persisted status, the
     arguments detect_candidates was called with, and the actual SKILL.md
     bytes written to disk.

Nothing here writes outside a temp dir. post_skills_build normally writes to
~/.claude/skills/<slug>/SKILL.md and calls an LLM; the test redirects HOME
and stubs fable.providers.complete, so neither the user's skills directory
nor a paid provider is ever touched. post_skills_detect's real ~90s
clustering pass is stubbed for the same reason. The real index is opened
read-only — only the two GET handlers run against it.
"""
import importlib.util as _u
import json
import os
import shutil
import subprocess as _sp
import sys as _sys
import tempfile
import time
import unittest

from fable import db as fdb
from fable import serve as S
from fable import skills as SKMOD
from fable.api import skills as SK

REAL_DB = os.path.expanduser("~/.fable/fable.db")
_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

_MOVED = {"api_skills", "api_skills_brief", "post_skills_detect",
          "post_skills_triage", "post_skills_build"}


def _reference_serve():
    """The pre-extraction serve.py, loaded from git.

    Walks the revisions that touched fable/serve.py newest-first and picks the
    first one that still DEFINES api_skills. That is HEAD while the extraction
    is uncommitted and HEAD~1 once it lands, so this does not need editing on
    commit — and it can never silently pick up a post-extraction serve.py and
    compare a module against itself.
    """
    revs = _sp.run(["git", "log", "--format=%H", "-40", "--", "fable/serve.py"],
                   capture_output=True, text=True, cwd=_REPO).stdout.split()
    for rev in revs:
        src = _sp.run(["git", "show", "%s:fable/serve.py" % rev],
                      capture_output=True, text=True, cwd=_REPO).stdout
        if "def api_skills(" not in src:
            continue
        f = tempfile.NamedTemporaryFile("w", suffix=".py", delete=False,
                                        encoding="utf-8")
        f.write(src)
        f.close()
        spec = _u.spec_from_file_location("_ref_serve_skills", f.name)
        mod = _u.module_from_spec(spec)
        _sys.modules["_ref_serve_skills"] = mod
        try:
            spec.loader.exec_module(mod)
        except Exception:
            return None
        mod._fable_ref_rev = rev
        return mod
    return None


def qp(**kw):
    """parse_qs-shaped params: every value is a LIST. do_GET hands the
    handlers exactly this, and unwrapping it is the bug that once shipped."""
    return {k: [v] for k, v in kw.items()}


class TestRouterSwitched(unittest.TestCase):
    """The switchover itself — cheap, and the thing most worth locking down."""

    def test_all_five_routes_resolve_to_the_new_module(self):
        for path in ("/api/skills", "/api/skills/brief"):
            fn = S.ROUTES[path]
            self.assertEqual(fn.__module__, "fable.api.skills",
                             "%s still served by %s" % (path, fn.__module__))
        for path in ("/api/skills/detect", "/api/skills/triage",
                     "/api/skills/build"):
            fn = S.POST_ROUTES[path]
            self.assertEqual(fn.__module__, "fable.api.skills",
                             "%s still served by %s" % (path, fn.__module__))

    def test_serve_no_longer_defines_them(self):
        import ast
        tree = ast.parse(open(S.__file__, encoding="utf-8").read())
        defined = {n.name for n in tree.body
                   if isinstance(n, ast.FunctionDef)}
        self.assertEqual(_MOVED & defined, set(),
                         "serve.py still defines an extracted handler — the "
                         "import would be shadowed by a stale local copy")
        assigned = {t.id for n in tree.body if isinstance(n, ast.Assign)
                    for t in n.targets if isinstance(t, ast.Name)}
        self.assertNotIn("_SKILL_AUTHOR_PROMPT", assigned,
                         "_SKILL_AUTHOR_PROMPT left behind in serve.py — "
                         "orphaned state with no reader")

    def test_names_are_the_same_objects(self):
        """serve.api_skills must BE fable.api.skills.api_skills — tests/test_
        skills.py calls the serve.* names, and a second definition would let
        the two drift."""
        for name in _MOVED:
            self.assertIs(getattr(S, name), getattr(SK, name), name)

    def test_extraction_lost_no_route(self):
        """The extraction must not DROP a route. Deliberately a subset check,
        not equality.

        Equality also forbade ever adding an endpoint, which is not what this
        guards - it fired on 2026-08-10 for `/api/busy`, a genuinely new route
        that has nothing to do with the skills extraction. Weakening a parity
        gate to make a change pass is the wrong move, so the question was what
        the gate actually protects: per this module's own docstring, that an
        extraction leaves no handler unwired. A LOST route is that failure. A
        GAINED one is ordinary development, and asserting against it only
        trains people to edit the test."""
        ref = _reference_serve()
        if ref is None:
            self.skipTest("could not load the pre-extraction serve.py")
        self.assertEqual(set(ref.ROUTES) - set(S.ROUTES), set(),
                         "extraction dropped a GET route")
        self.assertEqual(set(ref.POST_ROUTES) - set(S.POST_ROUTES), set(),
                         "extraction dropped a POST route")


class _Sandbox(unittest.TestCase):
    """A synthetic corpus with one real recurring PROCEDURE, built the same
    way tests/test_skills.py builds one, so detect_candidates produces a
    genuine candidate + brief rather than an empty list."""

    SLUG = "set-up-a-new-sled-crate"

    @classmethod
    def setUpClass(cls):
        cls.ref = _reference_serve()
        if cls.ref is None:
            raise unittest.SkipTest("could not load the pre-extraction serve.py")
        cls.dir = tempfile.mkdtemp()
        cls.db = os.path.join(cls.dir, "f.db")
        fdb.connect(cls.db, create=True).close()
        for i, sid in enumerate(["s1", "s1", "s2"]):
            cls._card(cls.db, "p%d" % i, sid, "set up a new sled crate",
                      ["arena/sled-x/Cargo.toml", "arena/sled-x/src/lib.rs",
                       "arena-core/contracts.rs"],
                      decisions=["impl one trait in sled-%d" % i],
                      gotchas=["sleds import only arena-core"],
                      directives=["follow the SLED pattern"])
        cls._detect(cls.db)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.dir, ignore_errors=True)

    @staticmethod
    def _card(db, pid, sid, title, files, decisions=None, gotchas=None,
              directives=None):
        c = fdb.connect(db)
        c.execute("INSERT OR REPLACE INTO threads(prompt_id, session_id)"
                  " VALUES(?,?)", (pid, sid))
        c.execute("INSERT OR IGNORE INTO sessions(session_id, project)"
                  " VALUES(?,?)", (sid, "fable"))
        c.execute(
            "INSERT INTO cards(prompt_id, title, summary, files, outcome,"
            " est_tokens, created_at, decisions, directives, gotchas, lessons)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (pid, title, title, json.dumps(files), "success", 2000,
             "2026-06-01", json.dumps(decisions or []),
             json.dumps(directives or []), json.dumps(gotchas or []),
             json.dumps([])))
        c.commit()
        c.close()

    @staticmethod
    def _detect(db):
        # no embedding backend in CI → force the cluster, exactly as
        # tests/test_skills.py does.
        def fake(texts, conn, sim=0.82, weights=None, trunc=256):
            return [[i for i, t in enumerate(texts) if "sled" in t]]
        orig = SKMOD._cluster_texts
        SKMOD._cluster_texts = fake
        try:
            return SKMOD.detect_candidates(db, min_recurrence=3, min_sessions=2)
        finally:
            SKMOD._cluster_texts = orig


class TestReadParitySandbox(_Sandbox):
    """api_skills / api_skills_brief: identical JSON for identical params."""

    def _same(self, name, params, must_be_nonempty=True):
        old = getattr(self.ref, name)(self.db, params)
        new = getattr(SK, name)(self.db, params)
        a = json.dumps(old, sort_keys=True, default=str)
        b = json.dumps(new, sort_keys=True, default=str)
        self.assertEqual(a, b, "%s%s diverged" % (name, params))
        return old

    def test_skills_no_params(self):
        out = self._same("api_skills", {})
        self.assertTrue(out["candidates"],
                        "sandbox produced no candidates — the comparison "
                        "would pass on two empty lists")

    def test_skills_status_filter(self):
        out = self._same("api_skills", qp(status="candidate"))
        self.assertTrue(out["candidates"])

    def test_skills_status_matches_nothing(self):
        """The empty-result path still has to agree."""
        out = self._same("api_skills", qp(status="rejected"))
        self.assertEqual(out["candidates"], [])

    def test_brief_real_slug(self):
        out = self._same("api_skills_brief", qp(slug=self.SLUG))
        self.assertIn("# Skill brief", out["brief"])

    def test_brief_unknown_slug(self):
        out = self._same("api_skills_brief", qp(slug="no-such-skill"))
        self.assertIsNone(out["brief"])

    def test_brief_missing_param(self):
        """No slug at all — the handler must default to "" and not raise; a
        bare params dict is what a hand-typed /api/skills/brief sends."""
        out = self._same("api_skills_brief", {})
        self.assertEqual(out["slug"], "")


class TestWriteParitySandbox(_Sandbox):
    """The three POSTs. Return-value equality proves nothing here (they all
    ack with a trivial dict), so each one's EFFECT is compared."""

    def _status(self, slug):
        c = fdb.connect(self.db)
        try:
            row = c.execute("SELECT status FROM skill_candidates WHERE slug=?",
                            (slug,)).fetchone()
        finally:
            c.close()
        return row[0] if row else None

    def test_triage_persists_the_same_status(self):
        old_ret = self.ref.post_skills_triage(
            self.db, {"slug": self.SLUG, "status": "approved"})
        old_status = self._status(self.SLUG)
        self.assertEqual(old_status, "approved")     # the effect actually happened

        self.ref.post_skills_triage(
            self.db, {"slug": self.SLUG, "status": "candidate"})   # reset
        new_ret = SK.post_skills_triage(
            self.db, {"slug": self.SLUG, "status": "approved"})
        self.assertEqual(json.dumps(old_ret, sort_keys=True, default=str),
                         json.dumps(new_ret, sort_keys=True, default=str))
        self.assertEqual(self._status(self.SLUG), old_status)
        self.ref.post_skills_triage(
            self.db, {"slug": self.SLUG, "status": "candidate"})   # restore

    def test_detect_backgrounds_the_same_call(self):
        """Both must hand detect_candidates the same db and let it run OFF the
        request thread — the whole point of the handler. The real pass is ~90s
        of clustering, so it is stubbed; what is compared is the call it makes
        and the ack it returns without waiting for it."""
        calls = []
        done = []
        orig = SKMOD.detect_candidates

        def fake(db_path, *a, **kw):
            calls.append((db_path, a, kw))
            time.sleep(0.05)          # so a SYNCHRONOUS handler would be caught
            done.append(True)
            return []
        SKMOD.detect_candidates = fake
        elapsed = {}
        try:
            for tag, mod, want in (("old", self.ref, 1), ("new", SK, 2)):
                t0 = time.time()
                ret = mod.post_skills_detect(self.db, {})
                # timed on BOTH — the reference alone would let a handler that
                # dropped the thread and ran detect INLINE pass this suite.
                elapsed[tag] = (time.time() - t0, ret)
                for _ in range(400):        # wait on `done`, not `calls` —
                    if len(done) == want:   # `calls` is appended BEFORE the
                        break               # stub sleeps, so polling it would
                    time.sleep(0.01)        # race the thread it is waiting for
            old_ret, new_ret = elapsed["old"][1], elapsed["new"][1]
        finally:
            SKMOD.detect_candidates = orig
        for tag in ("old", "new"):
            self.assertLess(elapsed[tag][0], 0.05,
                            "%s post_skills_detect blocked the request thread "
                            "for %.3fs — detection must stay in the background"
                            % (tag, elapsed[tag][0]))
        self.assertTrue(done, "the background pass never completed")
        self.assertEqual(len(calls), 2, "one of the handlers never ran detect")
        self.assertEqual(calls[0], calls[1], "detect_candidates called differently")
        self.assertEqual(old_ret, new_ret)
        self.assertEqual(old_ret, {"started": True})

    def test_build_writes_the_same_skill_md(self):
        """The handler's real output is a FILE plus a status flip, so that is
        what is compared — not the {"started": True} ack. HOME is redirected
        and the provider stubbed, so this never touches ~/.claude/skills or a
        paid model."""
        from fable import providers
        drafted = ("---\nname: set-up-a-new-sled-crate\n---\n\n"
                   "## When to Use\nwhen adding a sled\n")
        seen = []

        def fake_complete(prompt, provider=None, model=None, **kw):
            seen.append((prompt, provider, model))
            # a fenced answer exercises the stray-``` stripping in the handler
            return "```markdown\n" + drafted + "```"

        orig_complete = providers.complete
        orig_home = os.environ.get("HOME")
        results = {}
        try:
            providers.complete = fake_complete
            for tag, mod in (("old", self.ref), ("new", SK)):
                home = os.path.join(self.dir, "home_" + tag)
                os.makedirs(home, exist_ok=True)
                os.environ["HOME"] = home
                self.ref.post_skills_triage(
                    self.db, {"slug": self.SLUG, "status": "candidate"})
                ret = mod.post_skills_build(self.db, {"slug": self.SLUG})
                dest = os.path.join(home, ".claude", "skills", self.SLUG,
                                    "SKILL.md")
                for _ in range(400):                 # background thread
                    if os.path.exists(dest) and self._status(self.SLUG) == "drafted":
                        break
                    time.sleep(0.01)
                self.assertTrue(os.path.exists(dest),
                                "%s post_skills_build wrote no SKILL.md" % tag)
                results[tag] = (ret,
                                open(dest, encoding="utf-8").read(),
                                self._status(self.SLUG))
        finally:
            providers.complete = orig_complete
            if orig_home is None:
                os.environ.pop("HOME", None)
            else:
                os.environ["HOME"] = orig_home
            self.ref.post_skills_triage(
                self.db, {"slug": self.SLUG, "status": "candidate"})
        self.assertEqual(results["old"], results["new"],
                         "post_skills_build diverged (ack, file bytes or status)")
        self.assertEqual(results["new"][1], drafted.strip(),
                         "the code fence was not stripped as before")
        self.assertEqual(results["new"][2], "drafted")
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[0], seen[1],
                         "the two builds prompted the provider differently")
        self.assertIn("# Skill brief", seen[0][0],
                      "_SKILL_AUTHOR_PROMPT was not interpolated with the brief")


@unittest.skipUnless(os.path.exists(REAL_DB),
                     "no real fable index at ~/.fable/fable.db")
class TestReadParityRealIndex(unittest.TestCase):
    """The sandbox proves the edges; only the real index proves the shapes
    that actually occur. Both handlers here are pure SELECT paths (read
    verified against fable/skills.py: list_candidates and skill_brief issue
    SELECTs only), so the user's index is not modified.

    Every case asserts a payload FLOOR. Without it, a future change that made
    both sides return {} would pass this suite.
    """

    @classmethod
    def setUpClass(cls):
        cls.ref = _reference_serve()
        if cls.ref is None:
            raise unittest.SkipTest("could not load the pre-extraction serve.py")
        cands = SK.api_skills(REAL_DB, {})["candidates"]
        if not cands:
            raise unittest.SkipTest("real index has no skill candidates")
        cls.slug = cands[0]["slug"]

    def _same(self, name, params, min_bytes):
        old = getattr(self.ref, name)(REAL_DB, params)
        new = getattr(SK, name)(REAL_DB, params)
        a = json.dumps(old, sort_keys=True, default=str)
        b = json.dumps(new, sort_keys=True, default=str)
        self.assertGreater(len(a.encode("utf-8")), min_bytes,
                           "%s returned %d bytes on the real index — too small "
                           "to prove anything; the comparison would pass on "
                           "two empty answers" % (name, len(a.encode("utf-8"))))
        self.assertEqual(a, b,
                         "%s diverged from the pre-extraction handler" % name)
        return old, len(a.encode("utf-8"))

    def test_skills_real(self):
        out, n = self._same("api_skills", {}, 1000)
        print("\n  [real] api_skills payload: %d bytes, %d candidate(s)"
              % (n, len(out["candidates"])))

    def test_skills_real_status_filter(self):
        out, n = self._same("api_skills", qp(status="candidate"), 1000)
        print("\n  [real] api_skills(status=candidate) payload: %d bytes, "
              "%d candidate(s)" % (n, len(out["candidates"])))

    def test_brief_real(self):
        out, n = self._same("api_skills_brief", qp(slug=self.slug), 500)
        self.assertIn("# Skill brief", out["brief"])
        print("\n  [real] api_skills_brief(%s) payload: %d bytes"
              % (self.slug, n))


if __name__ == "__main__":
    unittest.main()
