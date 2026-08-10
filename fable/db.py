"""SQLite Map: schema and connection helpers.

The Map never stores transcript payloads (FTS text excepted) — records carry
(file, offset, length) pointers into immutable vault files. uuid is the
primary key because it is the only identity stable across prune rewrites.
"""
import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);

CREATE TABLE IF NOT EXISTS sessions(
  session_id TEXT PRIMARY KEY,
  project TEXT,
  title TEXT,
  live_path TEXT,
  indexed_at TEXT
);

CREATE TABLE IF NOT EXISTS files(
  id INTEGER PRIMARY KEY,
  path TEXT UNIQUE NOT NULL,
  label TEXT,
  generation INTEGER,
  immutable INTEGER NOT NULL DEFAULT 1,
  size INTEGER,
  mtime REAL,
  session_id TEXT,
  project TEXT
);

CREATE TABLE IF NOT EXISTS records(
  uuid TEXT PRIMARY KEY,
  prompt_id TEXT,
  parent_uuid TEXT,
  type TEXT,
  role TEXT,
  ts TEXT,
  is_sidechain INTEGER NOT NULL DEFAULT 0,
  file_id INTEGER NOT NULL REFERENCES files(id),
  lineno INTEGER,
  offset INTEGER NOT NULL,
  length INTEGER NOT NULL,
  fidelity INTEGER NOT NULL,
  text_bytes INTEGER NOT NULL DEFAULT 0,
  has_images INTEGER NOT NULL DEFAULT 0,
  block_kinds TEXT,
  session_id TEXT,
  source_uuid TEXT,
  fts_rowid INTEGER,
  ts_epoch REAL,
  model TEXT,
  in_tokens INTEGER,
  out_tokens INTEGER,
  cache_read_tokens INTEGER,
  cache_write_tokens INTEGER
);
CREATE INDEX IF NOT EXISTS idx_records_prompt ON records(prompt_id);
CREATE INDEX IF NOT EXISTS idx_records_file ON records(file_id);
CREATE INDEX IF NOT EXISTS idx_records_session ON records(session_id);

-- every copy of every uuid across all generations. records holds the BEST
-- pointer; copies is the ground truth that lets the best pointer be
-- recomputed when files are rewritten, deleted, or arrive late.
CREATE TABLE IF NOT EXISTS copies(
  uuid TEXT NOT NULL,
  file_id INTEGER NOT NULL REFERENCES files(id),
  lineno INTEGER,
  offset INTEGER NOT NULL,
  length INTEGER NOT NULL,
  PRIMARY KEY(uuid, file_id)
);
CREATE INDEX IF NOT EXISTS idx_copies_file ON copies(file_id);

CREATE TABLE IF NOT EXISTS threads(
  prompt_id TEXT PRIMARY KEY,
  first_ts TEXT,
  last_ts TEXT,
  turn_count INTEGER,
  text_bytes INTEGER,
  est_tokens INTEGER,
  first_uuid TEXT,
  leaf_uuid TEXT,
  session_id TEXT,
  sidechain_turns INTEGER DEFAULT 0,
  models TEXT
);
CREATE INDEX IF NOT EXISTS idx_threads_session ON threads(session_id);

CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(
  content, uuid UNINDEXED, prompt_id UNINDEXED, kind UNINDEXED
);

CREATE TABLE IF NOT EXISTS terms(
  term TEXT NOT NULL,
  kind TEXT NOT NULL CHECK(kind IN ('operative','target','concept','wikilink')),
  prompt_id TEXT NOT NULL,
  count INTEGER NOT NULL DEFAULT 0,
  score REAL NOT NULL DEFAULT 0,
  PRIMARY KEY(term, kind, prompt_id)
);
CREATE INDEX IF NOT EXISTS idx_terms_prompt ON terms(prompt_id);

CREATE TABLE IF NOT EXISTS cards(
  prompt_id TEXT PRIMARY KEY,
  title TEXT,
  type TEXT,
  topics TEXT,
  decisions TEXT,
  ideas TEXT,
  features TEXT,
  lessons TEXT,
  gotchas TEXT,
  open_questions TEXT,
  directives TEXT,
  files TEXT,
  outcome TEXT,
  summary TEXT,
  est_tokens INTEGER,
  source TEXT,
  model TEXT,
  created_at TEXT
);

-- thread-level tags emitted by the carder (controlled dimensions + open
-- semantic families). Mirrors the `terms` table shape; a SECONDARY facet over
-- FTS, never the primary retrieval edge. One row per (thread, family, value).
CREATE TABLE IF NOT EXISTS thread_tags(
  prompt_id TEXT NOT NULL,
  family TEXT NOT NULL,
  value TEXT NOT NULL,
  score REAL NOT NULL DEFAULT 0,
  source TEXT,
  model TEXT,
  created_at TEXT,
  PRIMARY KEY(prompt_id, family, value)
);
CREATE INDEX IF NOT EXISTS idx_thread_tags_fv ON thread_tags(family, value);
CREATE INDEX IF NOT EXISTS idx_thread_tags_prompt ON thread_tags(prompt_id);

-- coined values the carder emitted for a STRICT controlled family that mapped
-- to no enum value: held here for triage (promote into the enum / blacklist),
-- never silently dropped — this is what lets the taxonomy keep evolving.
CREATE TABLE IF NOT EXISTS tag_proposals(
  family TEXT NOT NULL,
  value TEXT NOT NULL,
  prompt_id TEXT NOT NULL,
  created_at TEXT,
  status TEXT NOT NULL DEFAULT 'proposed',
  PRIMARY KEY(family, value, prompt_id)
);
CREATE INDEX IF NOT EXISTS idx_tag_proposals_fv ON tag_proposals(family, value);

-- scout fire log: one row per thread the scout surfaced, marked `used` when the
-- agent later opens that thread (fable_thread/block). Precision = used/fires;
-- this is the loop that calibrates the confidence floor from real usage.
CREATE TABLE IF NOT EXISTS scout_fires(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id TEXT, prompt_id TEXT, score_pct INTEGER,
  query TEXT, created_at TEXT, used INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_scout_fires_pid ON scout_fires(prompt_id);

-- learned entity dictionary (NER-lite): the scout's entity recognizer, built
-- from what the carder already labels (tags + files + salient_entities). No
-- model/training — it 'learns' by rebuilding on new cards (the nightly delta).
CREATE TABLE IF NOT EXISTS ner_entities(
  entity TEXT PRIMARY KEY,
  kind TEXT,
  freq INTEGER NOT NULL DEFAULT 1,
  projects TEXT,
  last_seen TEXT
);
CREATE INDEX IF NOT EXISTS idx_ner_entities_freq ON ner_entities(freq);

CREATE TABLE IF NOT EXISTS citations(
  from_uuid TEXT NOT NULL,
  ref TEXT NOT NULL,
  PRIMARY KEY(from_uuid, ref)
);

-- /remember: durable cross-session facts, injected at SessionStart
CREATE TABLE IF NOT EXISTS ops(
  id INTEGER PRIMARY KEY,
  ts TEXT NOT NULL DEFAULT (datetime('now')),
  kind TEXT NOT NULL,
  detail TEXT
);
CREATE INDEX IF NOT EXISTS idx_ops_kind ON ops(kind);

-- card-generation telemetry: one row per attempt (success or failure),
-- so the dashboard can show reliability per provider x model
CREATE TABLE IF NOT EXISTS card_attempts(
  id INTEGER PRIMARY KEY,
  ts TEXT NOT NULL DEFAULT (datetime('now')),
  prompt_id TEXT,
  provider TEXT,
  model TEXT,
  ok INTEGER NOT NULL DEFAULT 0,
  reason TEXT
);
CREATE INDEX IF NOT EXISTS idx_card_attempts_pm ON card_attempts(provider, model);

CREATE TABLE IF NOT EXISTS facts(
  id INTEGER PRIMARY KEY,
  fact TEXT NOT NULL,
  project TEXT,
  source TEXT DEFAULT 'user',
  created_at TEXT,
  active INTEGER DEFAULT 1
);

-- semantic layer: per-thread vectors (packed float32), backend-tagged.
-- kind='card' (distilled summary) and kind='thread' (the conversation's own
-- text) coexist; semantic_hits takes the best match per thread.
CREATE TABLE IF NOT EXISTS embeddings(
  prompt_id TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT 'card',
  vec BLOB NOT NULL,
  dim INTEGER NOT NULL,
  backend TEXT,
  PRIMARY KEY(prompt_id, kind)
);

-- Which file each tool_use touched, extracted ONCE at index time.
-- Before this, the Files surface re-derived the same answer on every read:
-- a full scan of the FTS table (content LIKE '%Edit%' cannot use a full-text
-- index) followed by a seek+read+json.loads of ~68k record spans from disk —
-- 6.8s, growing with the corpus, and memoised behind a key (COUNT(*) FROM
-- records) that changes on EVERY indexed turn, so the memo was cold exactly
-- while someone was working. The indexer already parses each record and walks
-- its content blocks for block_kinds, so capturing the path there is free.
CREATE TABLE IF NOT EXISTS file_touches(
  uuid TEXT NOT NULL,
  path TEXT NOT NULL,
  tool TEXT NOT NULL,
  n    INTEGER NOT NULL DEFAULT 1,
  PRIMARY KEY(uuid, path, tool)
);
CREATE INDEX IF NOT EXISTS idx_file_touches_path ON file_touches(path);

-- Measured evidence per carder model, so a model is promoted on numbers rather
-- than on a hand-annotated comment in FREE_ROTATION. scripts/model_trial.py
-- writes here; the carder-down modal RANKS its suggestions from it.
-- The 2026-07-29 bake-off lived in /tmp and was lost, which is exactly why the
-- 2026-08-10 session had to re-derive all of it from card_attempts telemetry.
CREATE TABLE IF NOT EXISTS model_trials(
  model TEXT NOT NULL,
  ts TEXT NOT NULL,
  cards_ok INTEGER NOT NULL DEFAULT 0,
  cards_total INTEGER NOT NULL DEFAULT 0,
  coverage REAL NOT NULL DEFAULT 0,      -- fields populated, of 9
  grounded REAL NOT NULL DEFAULT 0,      -- % of asserted files/entities really
                                         -- present in the thread (hallucination)
  survives REAL NOT NULL DEFAULT 0,      -- % surviving the structural gate
  type_violations INTEGER NOT NULL DEFAULT 0,
  secs REAL NOT NULL DEFAULT 0,
  summary_chars INTEGER NOT NULL DEFAULT 0,
  params TEXT,                           -- e.g. reasoning disabled
  verdict TEXT NOT NULL DEFAULT 'unknown',   -- pass | fail | unknown
  PRIMARY KEY(model, ts));
CREATE INDEX IF NOT EXISTS idx_model_trials_model ON model_trials(model);
"""


# How long a waiting writer tolerates the current one. MUST exceed the longest
# legitimate write transaction: index_terms measured 95-107s, so the previous
# 20s guaranteed failure rather than contention.
BUSY_TIMEOUT_MS = 150000

# Long writers ANNOUNCE themselves here before taking the lock. A blocked
# writer cannot report that it is blocked - it is blocked - so the holder has
# to say who it is first. WAL keeps readers running during a write, so the UI
# can always read this and tell the user "waiting on X (47s)" instead of
# showing a frozen button. Best-effort: never raises, never blocks a write.
_LOCK_KEY = "write_lock_holder"


def announce_write(path: str, op: str, detail: str = ""):
    """Record that `op` is about to take the write lock. Returns a token to
    pass to release_write(); use the write_announced() context manager instead
    unless you need manual control."""
    import json
    import os
    import time
    tok = "%d:%s:%.3f" % (os.getpid(), op, time.time())
    try:
        conn = sqlite3.connect(path)
        conn.execute("PRAGMA busy_timeout=2000")   # short: this is a tiny write
        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES(?,?)",
            (_LOCK_KEY, json.dumps({"op": op, "detail": detail,
                                    "pid": os.getpid(), "started": time.time(),
                                    "token": tok}, separators=(",", ":"))))
        conn.commit()
        conn.close()
    except Exception:
        pass
    return tok


def release_write(path: str, token: str):
    """Clear the announcement, but only if it is still ours - a slower writer
    that started later owns the row now, and clearing it would blind the UI."""
    import json
    try:
        conn = sqlite3.connect(path)
        conn.execute("PRAGMA busy_timeout=2000")
        row = conn.execute("SELECT value FROM meta WHERE key=?",
                           (_LOCK_KEY,)).fetchone()
        if row:
            try:
                cur = json.loads(row[0])
            except ValueError:
                cur = {}
            if cur.get("token") == token:
                conn.execute("DELETE FROM meta WHERE key=?", (_LOCK_KEY,))
                conn.commit()
        conn.close()
    except Exception:
        pass


def write_holder(path: str):
    """Who holds the write lock, and for how long — or None. READ-only, so it
    still answers while the lock is held (that is the entire point)."""
    import json
    import time
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % path, uri=True)
        row = conn.execute("SELECT value FROM meta WHERE key=?",
                           (_LOCK_KEY,)).fetchone()
        conn.close()
        if not row:
            return None
        d = json.loads(row[0])
        d["elapsed"] = max(0.0, time.time() - float(d.get("started") or 0))
        # A crashed writer would pin a stale row forever and cry wolf on every
        # poll; treat anything older than the busy timeout as gone.
        if d["elapsed"] > (BUSY_TIMEOUT_MS / 1000.0) * 2:
            return None
        return d
    except Exception:
        return None


class write_announced:
    """with write_announced(db, 'prune'): <long write>"""

    def __init__(self, path, op, detail=""):
        self.path, self.op, self.detail, self.tok = path, op, detail, None

    def __enter__(self):
        self.tok = announce_write(self.path, self.op, self.detail)
        return self

    def __exit__(self, *exc):
        if self.tok:
            release_write(self.path, self.tok)
        return False


def write_retry(fn, *, attempts: int = 6, base: float = 0.05):
    """Run a DB-writing callable, retrying on a transient 'database is locked'.
    WAL serializes writers and busy_timeout handles most contention; this is the
    belt-and-suspenders for the rest under heavy multi-session write load. Any
    non-lock error propagates immediately; the lock error re-raises after the
    final attempt. Wrap user-triggered writes (recluster, task meta, …) so a
    momentary collision returns gracefully instead of 500-ing."""
    import time
    for i in range(attempts):
        try:
            return fn()
        except sqlite3.OperationalError as e:
            if "locked" not in str(e).lower() or i == attempts - 1:
                raise
            time.sleep(base * (2 ** i))   # 0.05, 0.1, 0.2, 0.4, 0.8, 1.6s


def connect(path: str, create: bool = False) -> sqlite3.Connection:
    """Open the Map. Read paths must not silently create an empty index —
    pass create=True only from index/discover."""
    import os
    if not create and path != ":memory:" and not os.path.exists(path):
        raise FileNotFoundError(
            f"no fable index at {path!r} — run `fable index` or "
            f"`fable discover` first (or pass --db)")
    if create and path != ":memory:":
        parent = os.path.dirname(os.path.abspath(path))
        if parent:
            os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    # WAL = many readers + one writer; writers serialize, so this timeout is how
    # long a waiting writer tolerates the current one.
    #
    # It was 20s, on the stated premise that "chunked bulk writes so no writer
    # holds it for seconds". That premise is false: index_terms measured 95-107s
    # on a 1.16M-row corpus. A timeout SHORTER than the longest legitimate write
    # converts normal contention into a hard failure - measured on 2026-08-10,
    # `POST /api/prune/apply — OperationalError` and three consecutive
    # `discover: background refresh failed — database is locked`, while the
    # prune's own work was only 8.2s. The waiter was healthy; the clock was wrong.
    #
    # So: exceed the longest legitimate write. A waiter that blocks is visible
    # (see announce_write / api_busy) and finishes; a waiter that times out
    # loses the operation and reads to the user as a hang.
    conn.execute("PRAGMA busy_timeout=%d" % BUSY_TIMEOUT_MS)
    conn.executescript(SCHEMA)
    for ddl in ("ALTER TABLE sessions ADD COLUMN pinned INTEGER DEFAULT 0",
                "ALTER TABLE sessions ADD COLUMN tags TEXT",
                "ALTER TABLE cards ADD COLUMN ideas TEXT",
                "ALTER TABLE cards ADD COLUMN features TEXT",
                "ALTER TABLE cards ADD COLUMN lessons TEXT",
                "ALTER TABLE cards ADD COLUMN gotchas TEXT",
                "ALTER TABLE cards ADD COLUMN open_questions TEXT",
                "ALTER TABLE cards ADD COLUMN directives TEXT",
                "ALTER TABLE cards ADD COLUMN cues TEXT",
                "ALTER TABLE cards ADD COLUMN salient_entities TEXT",
                "ALTER TABLE cards ADD COLUMN card_gen INTEGER DEFAULT 1"):
        try:
            conn.execute(ddl)
        except sqlite3.OperationalError:
            pass  # column already exists
    # one-time: cards that already carry the latest schema (directives present)
    # were re-carded under the current generation — mark them gen 2 so a
    # RESUMABLE re-card skips them instead of redoing them. Guarded so it runs
    # once; cards missing directives stay gen 1 and get regenerated.
    try:
        if not conn.execute(
                "SELECT 1 FROM meta WHERE key='cardgen2_backfilled'").fetchone():
            conn.execute("UPDATE cards SET card_gen=2 "
                         "WHERE card_gen < 2 AND directives IS NOT NULL")
            conn.execute("INSERT OR REPLACE INTO meta(key, value) "
                         "VALUES('cardgen2_backfilled', '1')")
            conn.commit()
    except sqlite3.OperationalError:
        pass
    # migrate the embeddings table to the composite (prompt_id, kind) key so
    # card- and thread-vectors can coexist; existing rows become kind='card'
    try:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(embeddings)")]
        if cols and "kind" not in cols:
            conn.executescript(
                "ALTER TABLE embeddings RENAME TO _embeddings_old;"
                "CREATE TABLE embeddings(prompt_id TEXT NOT NULL,"
                " kind TEXT NOT NULL DEFAULT 'card', vec BLOB NOT NULL,"
                " dim INTEGER NOT NULL, backend TEXT,"
                " PRIMARY KEY(prompt_id, kind));"
                "INSERT INTO embeddings(prompt_id,kind,vec,dim,backend)"
                " SELECT prompt_id,'card',vec,dim,backend FROM _embeddings_old;"
                "DROP TABLE _embeddings_old;")
            conn.commit()
    except sqlite3.OperationalError:
        pass
    return conn


def log_op(target, kind, **detail):
    """Append to fable's own activity journal (ops table). Never raises —
    telemetry must not break the operation it describes."""
    import json as _json
    try:
        own = isinstance(target, str)
        conn = connect(target) if own else target
        conn.execute("INSERT INTO ops(kind, detail) VALUES(?, ?)",
                     (kind, _json.dumps(detail)[:2000]))
        if own:
            conn.commit()
            conn.close()
            try:                                  # mirror every op to the live feed
                from fable import logs
                logs.log_event(target, "op", "info", kind,
                               " ".join("%s=%s" % (k, v)
                                        for k, v in detail.items())[:300])
            except Exception:
                pass
    except Exception:
        pass
