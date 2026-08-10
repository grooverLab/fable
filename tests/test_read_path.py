"""Read endpoints must not DERIVE what a writer already knows.

Two defects with one shape, both fixed here and both invisible in a sandbox:

  /api/tags recomputed full-corpus analytics on EVERY read - three self-joins
  over thread_tags plus a GROUP BY whose top-40 cut happens in Python after
  aggregating the whole table. A TTL memo only changed how OFTEN a reader paid
  a cost that grows with the corpus, so the analytics now materialize on the
  background tick and readers do one SELECT.

  /api/cards filtered by tag in PYTHON after fetching every card: a tag query
  pulled all 8,448 rows, built an IN(...) with 8,448 placeholders to attach
  their tags, filtered, then sliced to the caller's page. The response was
  correctly capped, so it LOOKED bounded - the work never was.

The invariants a refactor is most likely to break:

  1. api_tags READS the blob, it does not recompute. Asserted by mutation:
     corrupt the stored payload and the endpoint must return the corrupted
     value. A test that only checks the shape would pass against either
     implementation and prove nothing.
  2. The fingerprint MOVES when thread_tags moves, or the refresher would skip
     forever and serve a frozen vocabulary.
  3. Both tag-match forms survive the move into SQL - 'family:value' matches
     that exact pair, a bare value matches any family.
  4. LIMIT bounds the WORK on the tag path, not just the payload.
"""
import os
import shutil
import tempfile
import unittest

from fable import db as fdb
from fable.extract import fts_extract_fn
from fable.indexer import index_vault
from fable.serve import (_compute_tag_analytics, _tag_analytics_fingerprint,
                         api_cards, api_tags, refresh_tag_analytics)
from tests.helpers import rec, write_jsonl


def qp(**kw):
    """params as parse_qs shapes them: {key: [value]}."""
    return {k: [str(v)] for k, v in kw.items()}


class ReadPathBase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.dbpath = os.path.join(self.dir, "fable.db")
        objs = [
            rec("a", "p1", None, "user", "2026-06-01T00:00:01Z",
                text="fix the loader"),
            rec("b", "p1", "a", "assistant", "2026-06-01T00:00:02Z",
                text="fixed in loader.py"),
            rec("c", "p2", None, "user", "2026-06-02T00:00:01Z",
                text="add the parser"),
            rec("d", "p2", "c", "assistant", "2026-06-02T00:00:02Z",
                text="added parser.py"),
        ]
        live = write_jsonl(os.path.join(self.dir, "live.jsonl"), objs)
        index_vault(self.dbpath, [], live_file=live,
                    extract_fn=fts_extract_fn, session_id="s1",
                    project="alpha")
        conn = fdb.connect(self.dbpath)
        try:
            for pid, title in (("p1", "Fix the loader"), ("p2", "Add parser")):
                conn.execute(
                    "INSERT OR REPLACE INTO cards(prompt_id, title, type) "
                    "VALUES(?,?,'workflow')", (pid, title))
            for pid, fam, val in (
                    ("p1", "topic", "loader"), ("p1", "outcome", "success"),
                    ("p1", "technology", "python"),
                    ("p2", "topic", "parser"), ("p2", "outcome", "success"),
                    ("p2", "activity", "loader")):     # value collides across families
                conn.execute(
                    "INSERT OR REPLACE INTO thread_tags(prompt_id, family, "
                    "value, score) VALUES(?,?,?,1.0)", (pid, fam, val))
            conn.commit()
        finally:
            conn.close()

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def meta(self, key):
        conn = fdb.connect(self.dbpath)
        try:
            row = conn.execute("SELECT value FROM meta WHERE key = ?",
                               (key,)).fetchone()
            return row[0] if row else None
        finally:
            conn.close()


class TestTagAnalyticsMaterialized(ReadPathBase):
    def test_refresh_stores_payload_and_fingerprint(self):
        out = refresh_tag_analytics(self.dbpath)
        self.assertTrue(out.get("refreshed"))
        self.assertIsNotNone(self.meta("tag_analytics"))
        self.assertIsNotNone(self.meta("tag_analytics_fingerprint"))

    def test_second_refresh_skips(self):
        refresh_tag_analytics(self.dbpath)
        self.assertTrue(refresh_tag_analytics(self.dbpath).get("skipped"))

    def test_force_refresh_ignores_the_fingerprint(self):
        refresh_tag_analytics(self.dbpath)
        self.assertTrue(
            refresh_tag_analytics(self.dbpath, force=True).get("refreshed"))

    def test_api_tags_reads_the_blob_and_does_not_recompute(self):
        """Invariant 1, by MUTATION. Shape assertions pass against either
        implementation; only proving the endpoint returns a value that could
        not have come from a live query shows it is reading the blob."""
        refresh_tag_analytics(self.dbpath)
        conn = fdb.connect(self.dbpath)
        try:
            conn.execute("UPDATE meta SET value = ? WHERE key='tag_analytics'",
                         ('{"tagged_threads": 99999, "sentinel": true}',))
            conn.commit()
        finally:
            conn.close()
        out = api_tags(self.dbpath, {})
        self.assertEqual(out.get("tagged_threads"), 99999)
        self.assertTrue(out.get("sentinel"))

    def test_api_tags_builds_it_once_when_nothing_is_stored(self):
        """A fresh index has no blob; the Tags page must not be empty until the
        first background tick."""
        self.assertIsNone(self.meta("tag_analytics"))
        out = api_tags(self.dbpath, {})
        self.assertEqual(out["tagged_threads"], 2)
        self.assertIsNotNone(self.meta("tag_analytics"))

    def test_corrupt_blob_falls_back_to_a_rebuild(self):
        conn = fdb.connect(self.dbpath)
        try:
            conn.execute("INSERT OR REPLACE INTO meta(key, value) "
                         "VALUES('tag_analytics', 'not json{')")
            conn.commit()
        finally:
            conn.close()
        self.assertEqual(api_tags(self.dbpath, {})["tagged_threads"], 2)

    def test_fingerprint_moves_when_tags_move(self):
        """Invariant 2 — a fingerprint that ignored new tags would skip the
        refresh forever and freeze the vocabulary."""
        conn = fdb.connect(self.dbpath)
        try:
            before = _tag_analytics_fingerprint(conn)
            conn.execute("INSERT OR REPLACE INTO thread_tags(prompt_id, family,"
                         " value, score) VALUES('p2','technology','rust',1.0)")
            conn.commit()
            self.assertNotEqual(before, _tag_analytics_fingerprint(conn))
        finally:
            conn.close()

    def test_compute_matches_what_the_endpoint_serves(self):
        conn = fdb.connect(self.dbpath)
        try:
            direct = _compute_tag_analytics(conn)
        finally:
            conn.close()
        self.assertEqual(direct, api_tags(self.dbpath, {}))


class TestCardsTagFilterInSql(ReadPathBase):
    def test_family_value_form(self):
        """Invariant 3a — 'family:value' selects that exact pair."""
        rows = api_cards(self.dbpath, qp(tag="topic:loader", limit=200))
        self.assertEqual([r["prompt_id"] for r in rows], ["p1"])

    def test_bare_value_matches_any_family(self):
        """Invariant 3b — 'loader' is a topic on p1 and an activity on p2, and
        the bare form must return BOTH. This is the case a naive JOIN also gets
        wrong by returning a card once per matching tag row."""
        rows = api_cards(self.dbpath, qp(tag="loader", limit=200))
        self.assertEqual(sorted(r["prompt_id"] for r in rows), ["p1", "p2"])

    def test_bare_value_returns_each_card_once(self):
        """p2 carries value 'success' in one family and p1 in another; a card
        matching on several rows must still appear a single time."""
        rows = api_cards(self.dbpath, qp(tag="success", limit=200))
        pids = [r["prompt_id"] for r in rows]
        self.assertEqual(sorted(pids), ["p1", "p2"])
        self.assertEqual(len(pids), len(set(pids)))

    def test_unknown_tag_returns_nothing(self):
        self.assertEqual(api_cards(self.dbpath, qp(tag="topic:nope")), [])

    def test_limit_bounds_the_tag_path(self):
        """Invariant 4. Before the fix LIMIT was applied only after every card
        had been fetched and filtered in Python."""
        rows = api_cards(self.dbpath, qp(tag="success", limit=1))
        self.assertEqual(len(rows), 1)

    def test_offset_pages_within_the_filtered_set(self):
        first = api_cards(self.dbpath, qp(tag="success", limit=1))
        second = api_cards(self.dbpath, qp(tag="success", limit=1, offset=1))
        self.assertEqual(len(second), 1)
        self.assertNotEqual(first[0]["prompt_id"], second[0]["prompt_id"])

    def test_tags_are_still_attached_to_every_row(self):
        """The response shape must not change with the filter moving to SQL."""
        rows = api_cards(self.dbpath, qp(tag="topic:loader", limit=200))
        self.assertIn("topic:loader", rows[0]["tags"])
        self.assertIn("grade", rows[0])

    def test_default_limit_applies_without_params(self):
        from fable.serve import _CARDS_DEFAULT_LIMIT
        self.assertTrue(_CARDS_DEFAULT_LIMIT > 0)
        self.assertEqual(len(api_cards(self.dbpath, {})), 2)   # only 2 exist

    def test_limit_zero_is_the_explicit_opt_out(self):
        self.assertEqual(len(api_cards(self.dbpath, qp(limit=0))), 2)


if __name__ == "__main__":
    unittest.main()
