"""Parity gate for the file time-travel extraction (fable/api/files.py).

fable.serve still owns and serves the nine GET routes below; fable.api.files
is a byte-for-byte copy, not wired into the router. This suite proves the two
implementations produce IDENTICAL output for the same (db_path, params) —
it does not assert parity, it calls both and compares.

    /api/files            /api/filediff        /api/filehist
    /api/filestory        /api/filetimeline    /api/fileversion
    /api/fileversions     /api/ftdiff          /api/sessionfiles

Two db sources are exercised:
  (a) a temp sandbox db built the same way tests/helpers.py/test_filetime.py
      build one — synthetic Edit/Write/MultiEdit transcripts.
  (b) the REAL index at ~/.fable/fable.db, read-only (never mutated by any
      of these nine handlers — they are pure SELECTs) — for every one of the
      nine, using real file paths / sessions pulled from that same index.
      Skipped automatically if that file does not exist.

A sandbox with no matching data would make every comparison trivially equal,
which proves nothing. Every "realistic" case below asserts the sandbox
result is actually non-empty BEFORE comparing it — an empty result fails
loudly instead of passing by accident.
"""
import json
import os
import shutil
import tempfile
import time
import unittest

from fable import db as fdb
from fable import serve as S
from fable.api import files as F
from fable.extract import fts_extract_fn
from fable.indexer import index_vault
from fable.terms import index_terms
from tests.helpers import rec, tool_use_block, write_jsonl

REAL_DB = os.path.expanduser("~/.fable/fable.db")
# Pulled from the real index ahead of time (see the extraction report): the
# path with the most Edit/Write history in this repo's own archive, and the
# session with the most tool_use records — both guaranteed non-empty.
REAL_PATH = "fable/serve.py"
REAL_SESSION = "27ce47a8-a0dc-4aaa-add8-760f89b6fba4"


def _b(r, blocks):
    r["message"]["content"] = blocks
    return r


def qp(**kw):
    """Build a parse_qs-shaped params dict: {key: [value]}."""
    return {k: [v] for k, v in kw.items()}


def _sess(session_id):
    return {"sessionId": session_id}


def build_sandbox(dirpath):
    """Two sessions, three files, two carded/uncarded threads — enough
    surface for every one of the nine endpoints to return real data AND
    exercise empty/unknown/error edge cases against the SAME fixture."""
    objs = []

    # session "sess-files": p1 creates+edits loader.py, p2 continues it and
    # touches a second file (other.py) — this is the thread-grouping /
    # session-files fixture.
    objs.append(rec("u1", "p1", None, "user", "2026-06-01T10:00:00Z",
                    text="create the config loader", extra=_sess("sess-files")))
    objs.append(_b(rec("a1", None, "u1", "assistant", "2026-06-01T10:01:00Z",
                       extra=_sess("sess-files")), [tool_use_block(
                        "t1", "Write",
                        {"file_path": "src/loader.py",
                         "content": "def load():\n    return None\n"})]))
    objs.append(_b(rec("a2", None, "a1", "assistant", "2026-06-01T10:02:00Z",
                       extra=_sess("sess-files")), [tool_use_block(
                        "t2", "Edit",
                        {"file_path": "src/loader.py",
                         "old_string": "return None",
                         "new_string": "return json.load(open(PATH))"})]))
    objs.append(rec("u2", "p2", "a2", "user", "2026-06-01T10:03:00Z",
                    text="wire the path arg", extra=_sess("sess-files")))
    objs.append(_b(rec("a3", None, "u2", "assistant", "2026-06-01T10:04:00Z",
                       extra=_sess("sess-files")), [tool_use_block(
                        "t3", "MultiEdit",
                        {"file_path": "src/loader.py",
                         "edits": [
                            {"old_string": "def load():",
                             "new_string": "def load(path=PATH):"},
                            {"old_string": "open(PATH)",
                             "new_string": "open(path)"}]})]))
    objs.append(_b(rec("a4", None, "a3", "assistant", "2026-06-01T10:05:00Z",
                       extra=_sess("sess-files")), [tool_use_block(
                        "t4", "Write",
                        {"file_path": "src/other.py",
                         "content": "VALUE = 1\n"})]))
    objs.append(_b(rec("a5", None, "a4", "assistant", "2026-06-01T10:06:00Z",
                       extra=_sess("sess-files")), [tool_use_block(
                        "t5", "Edit",
                        {"file_path": "src/other.py",
                         "old_string": "VALUE = 1",
                         "new_string": "VALUE = 2"})]))

    # session "sess-other": a third, unrelated file — keeps known_files()/
    # session scoping from being trivially single-session.
    objs.append(rec("u3", "p3", None, "user", "2026-06-02T09:00:00Z",
                    text="tweak config", extra=_sess("sess-other")))
    objs.append(_b(rec("a6", None, "u3", "assistant", "2026-06-02T09:01:00Z",
                       extra=_sess("sess-other")), [tool_use_block(
                        "t6", "Write",
                        {"file_path": "src/config.py",
                         "content": "DEBUG = False\n"})]))
    return write_jsonl(os.path.join(dirpath, "live.jsonl"), objs)


class TestApiFilesParitySandbox(unittest.TestCase):
    """Parity against a synthetic fixture — covers realistic params plus the
    edge cases: missing required param, unknown file/session, empty result,
    and a param that triggers the error path."""

    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp()
        cls.dbpath = os.path.join(cls.dir, "fable.db")
        live = build_sandbox(cls.dir)
        index_vault(cls.dbpath, [], live_file=live,
                    extract_fn=fts_extract_fn, project="parity")
        index_terms(cls.dbpath)
        conn = fdb.connect(cls.dbpath)
        conn.execute(
            "INSERT INTO cards(prompt_id, title, type, outcome, decisions) "
            "VALUES (?,?,?,?,?)",
            ("p1", "Build the config loader", "feature", "shipped",
             json.dumps(["Use JSON, not YAML"])))
        conn.execute(
            "INSERT INTO thread_tags(prompt_id, family, value, score) "
            "VALUES (?,?,?,?)", ("p1", "topic", "config-loading", 1.0))
        conn.commit()
        conn.close()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.dir)

    # ── the parity primitive: call both, compare, report which side (if
    # either) raised, never silently treat one side's crash as a pass ──
    def _parity(self, name, params):
        s_fn, f_fn = getattr(S, name), getattr(F, name)
        s_exc = f_exc = None
        try:
            s_out = s_fn(self.dbpath, params)
        except Exception as e:                       # noqa: BLE001
            s_exc = e
        try:
            f_out = f_fn(self.dbpath, params)
        except Exception as e:                       # noqa: BLE001
            f_exc = e
        if s_exc is not None or f_exc is not None:
            self.assertIsNotNone(
                s_exc, f"{name}{params}: serve.py returned but "
                       f"fable.api.files raised {f_exc!r}")
            self.assertIsNotNone(
                f_exc, f"{name}{params}: fable.api.files returned but "
                       f"serve.py raised {s_exc!r}")
            self.assertIs(type(s_exc), type(f_exc),
                          f"{name}{params}: exception type mismatch "
                          f"{type(s_exc)} vs {type(f_exc)}")
            self.assertEqual(str(s_exc), str(f_exc),
                             f"{name}{params}: exception message mismatch")
            return None, True
        self.assertEqual(
            json.dumps(s_out, sort_keys=True),
            json.dumps(f_out, sort_keys=True),
            f"{name}{params}: payload mismatch")
        return s_out, False

    # ── api_files ────────────────────────────────────────────────────────
    def test_files_realistic(self):
        out, raised = self._parity("api_files", qp(q="loader"))
        self.assertFalse(raised)
        self.assertTrue(out, "sandbox api_files(q=loader) was empty")

    def test_files_missing_param(self):
        out, raised = self._parity("api_files", {})
        self.assertFalse(raised)
        self.assertTrue(out, "sandbox api_files() with no q was empty")

    def test_files_empty_result(self):
        out, raised = self._parity("api_files", qp(q="zzz-nonexistent-zzz"))
        self.assertFalse(raised)
        self.assertEqual(out, [])

    # ── api_filehist ─────────────────────────────────────────────────────
    def test_filehist_realistic(self):
        out, raised = self._parity("api_filehist", qp(path="src/loader.py"))
        self.assertFalse(raised)
        self.assertTrue(out["versions"], "sandbox filehist was empty")

    def test_filehist_missing_param(self):
        out, raised = self._parity("api_filehist", {})
        self.assertFalse(raised)
        self.assertEqual(out["versions"], [])

    def test_filehist_unknown_file(self):
        out, raised = self._parity("api_filehist", qp(path="no/such.py"))
        self.assertFalse(raised)
        self.assertEqual(out["versions"], [])

    # ── api_fileversions ─────────────────────────────────────────────────
    def test_fileversions_realistic(self):
        out, raised = self._parity("api_fileversions",
                                    qp(path="src/loader.py"))
        self.assertFalse(raised)
        self.assertTrue(out["vers"], "sandbox fileversions.vers was empty")
        self.assertTrue(out["story"], "sandbox fileversions.story was empty")

    def test_fileversions_missing_param(self):
        out, raised = self._parity("api_fileversions", {})
        self.assertFalse(raised)
        self.assertEqual(out, {"path": "", "vers": [], "story": []})

    def test_fileversions_unknown_file(self):
        out, raised = self._parity("api_fileversions", qp(path="no/such.py"))
        self.assertFalse(raised)
        self.assertEqual(out["vers"], [])
        self.assertEqual(out["story"], [])

    # ── api_ftdiff ───────────────────────────────────────────────────────
    def test_ftdiff_realistic(self):
        out, raised = self._parity(
            "api_ftdiff", qp(path="src/loader.py", a="0", b="2"))
        self.assertFalse(raised)
        self.assertTrue(out["rows"], "sandbox ftdiff rows were empty")

    def test_ftdiff_missing_param_graceful(self):
        # no path -> _file_versions("") -> [] -> lines_at() never raises;
        # this is the "fails soft" edge case for this endpoint.
        out, raised = self._parity("api_ftdiff", {})
        self.assertFalse(raised)
        self.assertEqual(out["rows"], [])

    def test_ftdiff_unknown_file_graceful(self):
        out, raised = self._parity(
            "api_ftdiff", qp(path="no/such.py", a="0", b="1"))
        self.assertFalse(raised)
        self.assertEqual(out["rows"], [])

    # ── api_filestory ────────────────────────────────────────────────────
    def test_filestory_realistic(self):
        out, raised = self._parity("api_filestory", qp(path="src/loader.py"))
        self.assertFalse(raised)
        self.assertTrue(out["groups"], "sandbox filestory groups were empty")
        # the carded p1 group should carry the card's title through
        self.assertTrue(any(g.get("title") == "Build the config loader"
                            for g in out["groups"]))

    def test_filestory_missing_param(self):
        out, raised = self._parity("api_filestory", {})
        self.assertFalse(raised)
        self.assertEqual(out["groups"], [])

    def test_filestory_unknown_file(self):
        out, raised = self._parity("api_filestory", qp(path="no/such.py"))
        self.assertFalse(raised)
        self.assertEqual(out["groups"], [])

    # ── api_filediff ─────────────────────────────────────────────────────
    def test_filediff_realistic(self):
        out, raised = self._parity(
            "api_filediff", qp(path="src/loader.py", a="0", b="2"))
        self.assertFalse(raised)
        self.assertTrue(out["diff"], "sandbox filediff was empty")

    def test_filediff_missing_param_is_error_path(self):
        # no path -> file_events("") -> [] -> versions[0] raises IndexError
        # in BOTH implementations (identical code) — this IS the error path.
        _, raised = self._parity("api_filediff", {})
        self.assertTrue(raised)

    def test_filediff_bad_index_is_error_path(self):
        # a valid file, but b indexes past the reconstructed version list.
        _, raised = self._parity(
            "api_filediff", qp(path="src/loader.py", a="0", b="999"))
        self.assertTrue(raised)

    # ── api_fileversion ──────────────────────────────────────────────────
    def test_fileversion_realistic(self):
        out, raised = self._parity(
            "api_fileversion", qp(path="src/loader.py", i="1"))
        self.assertFalse(raised)
        self.assertIn("json.load", out["content"])

    def test_fileversion_missing_param_is_error_path(self):
        _, raised = self._parity("api_fileversion", {})
        self.assertTrue(raised)

    def test_fileversion_bad_index_is_error_path(self):
        _, raised = self._parity(
            "api_fileversion", qp(path="src/loader.py", i="999"))
        self.assertTrue(raised)

    # ── api_sessionfiles ─────────────────────────────────────────────────
    def test_sessionfiles_realistic(self):
        out, raised = self._parity("api_sessionfiles",
                                    qp(session="sess-files"))
        self.assertFalse(raised)
        self.assertTrue(out, "sandbox sessionfiles was empty")
        self.assertEqual({r["path"] for r in out},
                         {"src/loader.py", "src/other.py"})

    def test_sessionfiles_missing_param(self):
        out, raised = self._parity("api_sessionfiles", {})
        self.assertFalse(raised)
        self.assertEqual(out, [])

    def test_sessionfiles_unknown_session(self):
        out, raised = self._parity("api_sessionfiles",
                                    qp(session="does-not-exist"))
        self.assertFalse(raised)
        self.assertEqual(out, [])

    # ── api_filetimeline ─────────────────────────────────────────────────
    # Background-computed, process-global cache (NOT keyed by db_path) in
    # BOTH copies — see the extraction report. Poll each side independently
    # to the same fixture until its own cache is ready, then compare.
    def test_filetimeline_realistic(self):
        def wait(fn, timeout=15):
            deadline = time.time() + timeout
            out = fn(self.dbpath, {})
            while not out.get("ready") and time.time() < deadline:
                time.sleep(0.1)
                out = fn(self.dbpath, {})
            return out
        out_s = wait(S.api_filetimeline)
        out_f = wait(F.api_filetimeline)
        self.assertTrue(out_s["ready"], "serve.py filetimeline never became ready")
        self.assertTrue(out_f["ready"], "fable.api.files filetimeline never became ready")
        self.assertTrue(out_s["files"], "sandbox filetimeline files were empty")
        self.assertEqual(json.dumps(out_s, sort_keys=True),
                         json.dumps(out_f, sort_keys=True))


@unittest.skipUnless(os.path.exists(REAL_DB),
                     "no real fable index at ~/.fable/fable.db")
class TestApiFilesParityRealIndex(unittest.TestCase):
    """Parity against the REAL index, read-only. None of these nine handlers
    executes a write (every one is a SELECT-only path — verified by reading
    fable/serve.py in full during the extraction); fdb.connect() runs its
    normal idempotent schema-ensure step, identical to what the live `fable
    serve` process already does on every request against this same file."""

    def _parity(self, name, params, db=REAL_DB):
        s_fn, f_fn = getattr(S, name), getattr(F, name)
        s_out = s_fn(db, params)
        f_out = f_fn(db, params)
        self.assertEqual(json.dumps(s_out, sort_keys=True),
                         json.dumps(f_out, sort_keys=True),
                         f"{name}{params}: real-index payload mismatch")
        return s_out

    def test_files_real(self):
        out = self._parity("api_files", qp(q="serve.py"))
        self.assertTrue(out, "real index api_files(q=serve.py) was empty")

    def test_filehist_real(self):
        out = self._parity("api_filehist", qp(path=REAL_PATH))
        self.assertTrue(out["versions"], "real index filehist was empty")

    def test_fileversions_real(self):
        out = self._parity("api_fileversions", qp(path=REAL_PATH))
        self.assertTrue(out["vers"], "real index fileversions.vers was empty")

    def test_ftdiff_real(self):
        out = self._parity(
            "api_ftdiff", qp(path=REAL_PATH, a="0", b="1"))
        # a real file this large between two adjacent versions may or may not
        # differ at those two specific indices — assert the CALL succeeded
        # and matched, not that it necessarily produced non-empty rows.
        self.assertIn("rows", out)

    def test_filestory_real(self):
        out = self._parity("api_filestory", qp(path=REAL_PATH))
        self.assertTrue(out["groups"], "real index filestory was empty")

    def test_filediff_real(self):
        out = self._parity(
            "api_filediff", qp(path=REAL_PATH, a="0", b="1"))
        self.assertIn("diff", out)

    def test_fileversion_real(self):
        out = self._parity("api_fileversion", qp(path=REAL_PATH, i="0"))
        self.assertIn("content", out)

    def test_sessionfiles_real(self):
        out = self._parity("api_sessionfiles", qp(session=REAL_SESSION))
        self.assertTrue(out, "real index sessionfiles was empty")

    def test_filetimeline_real(self):
        # Force a FRESH computation against the real db rather than reusing
        # whatever the sandbox suite already cached: the cache in both
        # copies is a single process-global dict, not keyed by db_path (an
        # existing property of the original code, preserved verbatim by the
        # copy — not something this test changes).
        S._FT_FILELIST.update(files=[], ready=False, computing=False)
        F._FT_FILELIST.update(files=[], ready=False, computing=False)

        def wait(fn, timeout=30):
            deadline = time.time() + timeout
            out = fn(REAL_DB, {})
            while not out.get("ready") and time.time() < deadline:
                time.sleep(0.2)
                out = fn(REAL_DB, {})
            return out
        out_s = wait(S.api_filetimeline)
        out_f = wait(F.api_filetimeline)
        self.assertTrue(out_s["ready"], "serve.py filetimeline never became ready")
        self.assertTrue(out_f["ready"], "fable.api.files filetimeline never became ready")
        self.assertTrue(out_s["files"], "real index filetimeline files were empty")
        self.assertEqual(json.dumps(out_s, sort_keys=True),
                         json.dumps(out_f, sort_keys=True))


if __name__ == "__main__":
    unittest.main()
