"""Deterministic term extraction — the offline version of arc-memory's
Operative/Target/Concept trichotomy.

The live agent is never asked to tag anything (that failed empirically:
4 wikilinks in 31k records). Instead:
  operatives — closed verb list, stem-matched
  targets    — regex: paths, filenames, snake_case, CamelCase, crate names,
               backtick spans
  concepts   — RAKE-style noun phrases ranked by per-thread TF-IDF, so the
               topic vocabulary emerges from the corpus with no taxonomy
  wikilinks  — bonus signal if any survive in the text
"""
import json
import math
import re
from collections import Counter
from typing import Dict, List

from fable import db as fdb

OPERATIVES = [
    "add", "analyze", "audit", "backfill", "benchmark", "build", "clean",
    "commit", "compact", "configure", "connect", "create", "debug", "decide",
    "delete", "deploy", "design", "document", "draft", "fix", "implement",
    "index", "integrate", "investigate", "merge", "migrate", "optimize",
    "parse", "plan", "profile", "prune", "refactor", "reject", "remove",
    "rename", "resolve", "restore", "retrieve", "revert", "review",
    "scaffold", "search", "simplify", "strip", "test", "tune", "validate",
    "verify", "wire", "write",
]


def _variants(op: str):
    yield op
    yield op + "s"
    yield op + "es"
    yield op + "ed"
    yield op + "ing"
    if op.endswith("e"):
        yield op[:-1] + "ed"
        yield op[:-1] + "ing"
    else:
        yield op + op[-1] + "ed"   # plan -> planned
        yield op + op[-1] + "ing"  # plan -> planning
    if op.endswith("y"):
        yield op[:-1] + "ied"      # verify -> verified
        yield op[:-1] + "ies"


_OP_LOOKUP: Dict[str, str] = {}
for _op in OPERATIVES:
    for _v in _variants(_op):
        _OP_LOOKUP.setdefault(_v, _op)

_WORD = re.compile(r"[a-z]+")
_WIKILINK = re.compile(r"\[\[([^\[\]\n]{1,80})\]\]")
_BACKTICK = re.compile(r"`([^`\n]{2,120})`")
_PATH = re.compile(r"(?<![\w/])/?(?:[\w.@-]+/)+[\w.@-]*\w")
_FILENAME = re.compile(
    r"\b[\w-]+\.(?:rs|py|pine|ts|tsx|js|jsx|mjs|md|ya?ml|toml|json|jsonl|"
    r"sql|sh|css|html|db|csv|txt|lock)\b")
_SNAKE = re.compile(r"\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b")
_CAMEL = re.compile(r"\b[A-Za-z][a-z0-9]*(?:[A-Z][a-z0-9]+)+\b")
_CRATE = re.compile(r"\b(?:sled|arena|qt|vj|fable)-[a-z0-9][a-z0-9-]*\b")

STOPWORDS = frozenset("""
a about above after again all also am an and any are as at be because been
before being below between both but by can cannot could did do does doing
down during each few for from further had has have having he her here hers
him his how i if in into is it its itself just let like looks good me more
most my myself need needs no nor not now of off on once only or other our
ours out over own same she should so some such than that the their theirs
them then there these they this those through to too under until up very
was we were what when where which while who whom why will with would you
your yours yourself thanks please ok okay yes sure right left make makes
made get gets got use used using want wants new old way thing things
""".split())


def match_operatives(text: str) -> Counter:
    ops = Counter()
    for word in _WORD.findall(text.lower()):
        canon = _OP_LOOKUP.get(word)
        if canon:
            ops[canon] += 1
    return ops


def extract_targets(text: str) -> Counter:
    targets = Counter()
    for m in _BACKTICK.finditer(text):
        targets[m.group(1).strip()] += 1
    for pattern in (_PATH, _FILENAME, _SNAKE, _CAMEL, _CRATE):
        for m in pattern.finditer(text):
            tok = m.group(0)
            if pattern is _PATH and "." not in tok.rsplit("/", 1)[-1]:
                continue  # directories are too noisy; require an extension
            targets[tok] += 1
    return targets


def extract_wikilinks(text: str) -> List[str]:
    return _WIKILINK.findall(text)


_PHRASE_TOKEN = re.compile(r"[a-z][a-z-]+")
_FRAGMENT_SPLIT = re.compile(r"[.,;:!?()\[\]{}\n\r\t|<>\"']+")


def candidate_phrases(text: str) -> Counter:
    """RAKE-style: runs of non-stopword tokens between stopwords/punctuation."""
    phrases = Counter()
    for fragment in _FRAGMENT_SPLIT.split(text.lower()):
        run: List[str] = []
        for tok in fragment.split():
            word = _PHRASE_TOKEN.fullmatch(tok)
            if word and word.group(0) not in STOPWORDS:
                run.append(word.group(0))
            else:
                _flush(run, phrases)
                run = []
        _flush(run, phrases)
    return phrases


def _flush(run: List[str], phrases: Counter):
    if not run:
        return
    for size in (3, 2, 1):
        if len(run) >= size:
            for i in range(len(run) - size + 1):
                phrase = " ".join(run[i:i + size])
                if size > 1 or len(phrase) >= 4:
                    phrases[phrase] += 1


# Bump when the EXTRACTION logic changes (operatives list, regexes, phrase
# scoring, top_k semantics). It is part of the skip fingerprint, so a logic
# change forces one rebuild instead of silently serving terms derived by the
# previous version - the one staleness case row counts cannot detect.
_TERMS_VERSION = 1


def _terms_fingerprint(conn, top_k: int):
    """A cheap signature of everything index_terms() reads. Measured 0.17s
    against the 88s rebuild it guards, i.e. 0.2%.

    Counts alone are NOT enough: a slim rewrites a record's bytes in place, so
    the row count and max rowid are unchanged while the content is not. The
    SUMs catch that. Cards are included because card rows carry a prompt_id and
    therefore feed the same FTS query."""
    row = conn.execute(
        "SELECT (SELECT COUNT(*) FROM records), (SELECT MAX(rowid) FROM records),"
        " (SELECT SUM(text_bytes) FROM records), (SELECT SUM(length) FROM records),"
        " (SELECT COUNT(*) FROM cards), (SELECT MAX(rowid) FROM cards),"
        " (SELECT COUNT(*) FROM threads)").fetchone()
    return json.dumps([_TERMS_VERSION, top_k] + list(row))


def index_terms(db_path: str, top_k: int = 12, force: bool = False) -> dict:
    """Rebuild the terms table from FTS content, grouped by thread.

    SKIPPED WHOLESALE when nothing it reads has changed. This is a full-corpus
    rebuild - measured 88.0s and 1,167 MB peak on a 1.6 GB index - and it runs
    on every discover pass, i.e. at boot and every 30 minutes forever, whether
    or not a single thread changed.

    Skipping is the only safe optimisation here, and deliberately so. The
    `concept` rows are NOT per-thread: their score is tf * log(1 + n_threads /
    df[phrase]) where df spans the whole corpus, and only the top_k survive. One
    new thread shifts df for every phrase it contains, which can change which
    concepts win in unrelated threads. So "re-extract only changed threads"
    would produce a DIFFERENT table, and since search and the scout rank on
    these rows, recall would drift with nothing failing. Recomputing everything
    or nothing keeps the output bit-identical to the old behaviour."""
    _ann = None          # set only once the long write actually begins; the
    conn = fdb.connect(db_path)   # fingerprint skip returns before that, and
    try:                          # the finally must not NameError on it
        fp = None
        if not force:
            try:
                fp = _terms_fingerprint(conn, top_k)
                prev = conn.execute(
                    "SELECT value FROM meta WHERE key='terms_fingerprint'"
                ).fetchone()
                if prev and prev[0] == fp:
                    cached = conn.execute(
                        "SELECT value FROM meta WHERE key='terms_stats'"
                    ).fetchone()
                    if cached:
                        out = json.loads(cached[0])
                        out["skipped"] = True
                        return out
            except Exception:
                fp = None          # any doubt -> do the full rebuild
        per_thread: Dict[str, List[str]] = {}
        for prompt_id, content in conn.execute(
                "SELECT prompt_id, content FROM fts "
                "WHERE prompt_id IS NOT NULL"):
            per_thread.setdefault(prompt_id, []).append(content)

        thread_phrases: Dict[str, Counter] = {}
        df: Counter = Counter()
        rows = []
        for pid, chunks in per_thread.items():
            # cap per-thread text: a mega-thread would otherwise explode the
            # 1-3gram Counter into millions of entries (multi-GB RSS)
            text = "\n".join(chunks)[:200_000]
            for op, n in match_operatives(text).items():
                rows.append((op, "operative", pid, n, float(n)))
            for tgt, n in extract_targets(text).items():
                rows.append((tgt, "target", pid, n, float(n)))
            for wl in set(extract_wikilinks(text)):
                rows.append((wl, "wikilink", pid, 1, 1.0))
            phrases = candidate_phrases(text)
            thread_phrases[pid] = phrases
            df.update(set(phrases))

        n_threads = max(len(per_thread), 1)
        for pid, phrases in thread_phrases.items():
            scored = [(tf * math.log(1 + n_threads / df[ph]), ph, tf)
                      for ph, tf in phrases.items()]
            scored.sort(reverse=True)
            for score, ph, tf in scored[:top_k]:
                rows.append((ph, "concept", pid, tf, score))

        # SHADOW TABLE + ATOMIC SWAP.
        #
        # This used to be `DELETE FROM terms; commit()` and then chunked
        # INSERTs. The chunking is right and stays - one long transaction held
        # the single write lock for seconds and starved the Rules recluster and
        # the live carder into 'database is locked'. The bug was committing the
        # DELETE separately: that PUBLISHES an empty table, and the refill walks
        # threads in per_thread order, so a project whose threads land late
        # stays empty for most of the rebuild.
        #
        # Measured on a clone of the real 1.7 GB index: 142 of 327
        # project-scoped facet polls returned EMPTY - a 13.7s blackout inside
        # an 88s rebuild. A global count never sees it (0/755), because the
        # expensive extraction happens BEFORE the delete; only project-scoped
        # readers do. That is why it went unnoticed.
        #
        # It matters because nothing errors. recall.search's operative/target
        # facets filter `prompt_id IN (SELECT ... FROM terms ...)`, so an empty
        # table yields zero hits and the agent concludes no prior work exists
        # and redoes it. The scout's df floor and /api/facets degrade the same
        # silent way.
        #
        # Building into a shadow table keeps the chunked commits (lock released
        # every ~ms, starvation still prevented) while readers keep seeing the
        # COMPLETE old table. The swap is one tiny transaction holding the
        # writer lock for milliseconds. Cost is transient double disk for the
        # rows, which is the right trade against silently wrong recall.
        # ANNOUNCE before the long write. This pass measured 95-107s on a 1.16M
        # row corpus; anything else that wants the writer lock in that window
        # blocks, and without this row it has no way to tell a user WHY. See
        # db.announce_write / api_busy.
        _ann = fdb.announce_write(db_path, "terms rebuild",
                                  "%d rows" % len(rows))
        conn.execute("DROP TABLE IF EXISTS terms_new")
        conn.execute("""CREATE TABLE terms_new(
            term TEXT NOT NULL,
            kind TEXT NOT NULL
                CHECK(kind IN ('operative','target','concept','wikilink')),
            prompt_id TEXT NOT NULL,
            count INTEGER NOT NULL DEFAULT 0,
            score REAL NOT NULL DEFAULT 0,
            PRIMARY KEY(term, kind, prompt_id))""")
        conn.commit()
        for i in range(0, len(rows), 2000):
            conn.executemany(
                "INSERT OR REPLACE INTO terms_new(term, kind, prompt_id, count, "
                "score) VALUES(?,?,?,?,?)", rows[i:i + 2000])
            conn.commit()
        # publish: readers see the whole old table or the whole new one.
        # BEGIN IMMEDIATE takes the write lock up front so the swap cannot
        # interleave with another writer mid-rename.
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DROP TABLE terms")
        conn.execute("ALTER TABLE terms_new RENAME TO terms")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_terms_prompt "
                     "ON terms(prompt_id)")
        conn.commit()
        fdb.release_write(db_path, _ann)      # lock is free again — stop the
        _ann = None                           # UI reporting a wait that ended
        stats = {"threads": len(per_thread), "terms": len(rows)}
        # Fingerprint AFTER the write, and re-read it rather than reusing the
        # value from the top: the rebuild itself commits, and a concurrent
        # writer may have landed meanwhile. Storing a stale signature would skip
        # the next rebuild and leave terms genuinely behind.
        try:
            conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES('terms_fingerprint', ?)",
                (_terms_fingerprint(conn, top_k),))
            conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES('terms_stats', ?)",
                (json.dumps(stats),))
            conn.commit()
        except Exception:
            pass
        return stats
    finally:
        # A crash mid-rebuild must not leave the row pinned, or every later
        # poll reports a wait that is over. write_holder ages stale rows out as
        # a backstop, but clearing it here is what keeps the signal honest.
        if _ann:
            fdb.release_write(db_path, _ann)
        conn.close()
