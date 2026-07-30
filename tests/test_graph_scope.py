"""Regression guard for cross-project pollution in the file graph: a bare
basename (or a new file with no node) must never resolve into a DIFFERENT
project's file. This is the bug that made editing fable/skills.py surface
code-graph/.../skills.py."""
import os
import shutil
import tempfile
import unittest

from fable import db as fdb
from fable import graph


class TestCrossProjectScope(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.db = os.path.join(self.dir, "f.db")
        conn = fdb.connect(self.db, create=True)
        graph.ensure_schema(conn)
        # same basename in two projects; cards.py exists only under fable
        self.fable_skills = "/u/01_Algos/00/fable/fable/skills.py"     # NEW, no node
        self.cg_skills = "/u/01_Algos/00/code-graph/code_graph/agent/skills.py"
        self.fable_cards = "/u/01_Algos/00/fable/fable/cards.py"
        for f in (self.cg_skills, self.fable_cards):                   # only these
            conn.execute(
                "INSERT OR IGNORE INTO gnodes(id, label, type) VALUES(?,?,?)",
                ("file:" + f, os.path.basename(f), "file"))
        conn.commit()
        conn.close()

    def tearDown(self):
        shutil.rmtree(self.dir)

    def _resolve(self, q, project=None):
        conn = fdb.connect(self.db)
        try:
            return graph._resolve_file(conn, q, project)
        finally:
            conn.close()

    def test_new_absolute_file_never_matches_another_project(self):
        # THE bug: fable/skills.py has no node → must be None, NOT code-graph's
        self.assertIsNone(self._resolve(self.fable_skills))

    def test_existing_absolute_file_resolves_exactly(self):
        self.assertEqual(self._resolve(self.cg_skills), self.cg_skills)
        self.assertEqual(self._resolve(self.fable_cards), self.fable_cards)

    def test_relative_path_suffix_matches_right_project(self):
        self.assertEqual(self._resolve("fable/cards.py"), self.fable_cards)

    def test_bare_basename_scoped_to_project(self):
        self.assertEqual(self._resolve("cards.py", project="fable"),
                         self.fable_cards)


if __name__ == "__main__":
    unittest.main()
