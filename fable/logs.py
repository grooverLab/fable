"""Unified real-time event log — the one LOUD sink every component writes to,
so nothing is silently swallowed.

Each significant call, every drop, and every caught error gets a timestamped
row; the Logs lens live-tails it (incremental polling by epoch). The cardinal
rule: logging must NEVER break the thing being logged — `log_event` swallows its
own failures and is fire-and-forget. Stdlib only; the table is capped and
self-prunes so it can't grow without bound.

Levels: debug · info · warn · error · drop  (drop = something was discarded —
a stale record skipped, a low-quality field gated out — the class of event that
used to vanish silently and is the whole point of this log existing).
"""
import datetime
import time

from fable import db as fdb

_DDL = """CREATE TABLE IF NOT EXISTS log_events(
  id      INTEGER PRIMARY KEY,
  ts      TEXT,
  epoch   REAL,
  source  TEXT,
  level   TEXT,
  event   TEXT,
  detail  TEXT,
  session TEXT,
  project TEXT
)"""
_IDX = ("CREATE INDEX IF NOT EXISTS log_events_epoch ON log_events(epoch)",
        "CREATE INDEX IF NOT EXISTS log_events_lvl ON log_events(level)")
_CAP = 8000           # keep ~the last N rows
_LEVELS = ("debug", "info", "warn", "error", "drop")


def ensure(conn):
    conn.execute(_DDL)
    for s in _IDX:
        conn.execute(s)
    # migrate older DBs that predate the project column
    if "project" not in [r[1] for r in
                         conn.execute("PRAGMA table_info(log_events)")]:
        conn.execute("ALTER TABLE log_events ADD COLUMN project TEXT")


def log_event(db_path, source, level, event, detail="", session=None,
              project=None):
    """Append one event. NEVER raises — a logging failure must not take down the
    caller (that would re-create the silent-swallow problem one layer up)."""
    try:
        now = datetime.datetime.now(datetime.timezone.utc)
        conn = fdb.connect(db_path)
        try:
            ensure(conn)
            conn.execute(
                "INSERT INTO log_events(ts, epoch, source, level, event, detail,"
                " session, project) VALUES(?,?,?,?,?,?,?,?)",
                (now.isoformat(), now.timestamp(), str(source)[:40],
                 level if level in _LEVELS else "info", str(event)[:200],
                 str(detail)[:4000], session,
                 (str(project)[:60] if project else None)))
            # opportunistic prune — only when comfortably over cap, cheap by id
            n = conn.execute("SELECT COUNT(*) FROM log_events").fetchone()[0]
            if n > _CAP + 1000:
                cut = conn.execute(
                    "SELECT id FROM log_events ORDER BY id DESC LIMIT 1 OFFSET ?",
                    (_CAP,)).fetchone()
                if cut:
                    conn.execute("DELETE FROM log_events WHERE id < ?", (cut[0],))
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass


# ── whole-table aggregates (by_level / total / sources) ──────────────────────
# These three scan every row and are INDEPENDENT of since_epoch and of the
# level/source/q filters — they always describe the entire table. The Logs lens
# opens an SSE stream that re-polls once a second per browser tab, so computing
# them on every poll meant three full scans per second per tab to accompany a
# handful of new rows (and N tabs multiplied it). They are memoised per database
# instead: recomputed on an initial load, and otherwise at most once per
# _AGG_TTL, with the last known values carried forward in between so the
# response always carries all three fields rather than omitting or zeroing them.
# Keyed by db_path — one process legitimately reads several databases.
_AGG_TTL = 30.0
_AGG_CACHE = {}                       # db_path -> (computed_at, (counts, total, srcs))


def _aggregates(conn, db_path, force):
    hit = _AGG_CACHE.get(db_path)
    if hit and not force and time.time() - hit[0] < _AGG_TTL:
        return hit[1]
    counts = dict(conn.execute(
        "SELECT level, COUNT(*) FROM log_events GROUP BY level"))
    total = conn.execute("SELECT COUNT(*) FROM log_events").fetchone()[0]
    srcs = [r[0] for r in conn.execute(
        "SELECT source, COUNT(*) c FROM log_events GROUP BY source"
        " ORDER BY c DESC LIMIT 20")]
    if len(_AGG_CACHE) > 32:          # bound growth across many temp databases
        _AGG_CACHE.clear()
    data = (counts, total, srcs)
    _AGG_CACHE[db_path] = (time.time(), data)
    return data


def read_events(db_path, since_epoch=0.0, limit=400, level=None, source=None,
                q=None, refresh_aggregates=None):
    """Events newer than since_epoch (incremental live-poll), newest first.
    since_epoch=0 returns the most recent `limit` (initial load).

    `refresh_aggregates` controls the whole-table counts that ride along:
    None (default) recomputes them on an initial load and honours _AGG_TTL
    otherwise; False never forces a recompute (for a fast repeating poll that
    only cares about the new rows); True always recomputes."""
    conn = fdb.connect(db_path)
    try:
        ensure(conn)
        where = ["epoch > ?"]
        args = [since_epoch or 0.0]
        if level:
            where.append("level = ?")
            args.append(level)
        if source:
            where.append("source = ?")
            args.append(source)
        if q:
            where.append("(event LIKE ? OR detail LIKE ?)")
            args += ["%" + q + "%", "%" + q + "%"]
        sql = ("SELECT id, ts, epoch, source, level, event, detail, session,"
               " project FROM log_events WHERE " + " AND ".join(where) +
               " ORDER BY id DESC LIMIT ?")
        args.append(limit)
        rows = conn.execute(sql, args).fetchall()
        force = (not since_epoch) if refresh_aggregates is None \
            else bool(refresh_aggregates)
        counts, total, srcs = _aggregates(conn, db_path, force)
    finally:
        conn.close()
    cols = ["id", "ts", "epoch", "source", "level", "event", "detail", "session",
            "project"]
    return {"events": [dict(zip(cols, r)) for r in rows],
            "by_level": counts, "total": total, "sources": srcs}
