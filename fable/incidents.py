"""Incident ledger - what broke, what fable did about it, when it came back.

WHY THIS IS NOT THE LOG FEED
    log_events records lines. A line tells you an error occurred at 01:12. It
    does not tell you the thing was down for two minutes, that fable recycled
    the Ollama daemon, that the recycle is what fixed it, or that you are fine
    now. The user does not want a complaint stream; they want to be APPRISED:
    an issue arose, here is the cause, here is the action taken, here is the
    outcome.

    So an incident is a lifecycle with a beginning, a remedy and an end, and it
    survives a restart because the interesting ones happen while nobody is
    looking. Every subsystem this week failed silently AND stayed failed; this
    is the record that makes both halves visible after the fact.

RESOLUTION IS ATTRIBUTED
    `resolved_by` distinguishes 'auto' (a supervisor fixed it unattended) from
    'manual' (the user clicked restart) from 'self' (it simply started working
    again). Without that, a self-healing system is indistinguishable from a
    lucky one, and you cannot tell whether the automation is earning its keep.
"""
import datetime
import json

from fable import db as fdb

_DDL = """
CREATE TABLE IF NOT EXISTS incidents(
  id INTEGER PRIMARY KEY,
  subsystem TEXT NOT NULL,
  opened_at TEXT NOT NULL,
  closed_at TEXT,
  cause TEXT,
  action TEXT,
  resolved_by TEXT,
  detail TEXT
)
"""


def _now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _conn(db_path):
    conn = fdb.connect(db_path)
    conn.execute(_DDL)
    return conn


def open_incident(db_path, subsystem, cause, detail=None):
    """Record a subsystem going down. Idempotent: while one is already open for
    that subsystem this is a no-op, so a supervisor probing every 10 minutes
    does not create 60 incidents for one outage. Returns the incident id."""
    try:
        conn = _conn(db_path)
        try:
            row = conn.execute(
                "SELECT id FROM incidents WHERE subsystem=? AND closed_at IS NULL"
                " ORDER BY id DESC LIMIT 1", (subsystem,)).fetchone()
            if row:
                return row[0]
            cur = conn.execute(
                "INSERT INTO incidents(subsystem, opened_at, cause, detail)"
                " VALUES(?,?,?,?)",
                (subsystem, _now(), str(cause)[:400],
                 json.dumps(detail) if detail is not None else None))
            conn.commit()
            return cur.lastrowid
        finally:
            conn.close()
    except Exception:
        return None


def close_incident(db_path, subsystem, action, resolved_by="auto"):
    """Record recovery, with the action that achieved it. No-op when nothing is
    open, so a healthy probe does not manufacture a story."""
    try:
        conn = _conn(db_path)
        try:
            row = conn.execute(
                "SELECT id FROM incidents WHERE subsystem=? AND closed_at IS NULL"
                " ORDER BY id DESC LIMIT 1", (subsystem,)).fetchone()
            if not row:
                return None
            conn.execute(
                "UPDATE incidents SET closed_at=?, action=?, resolved_by=?"
                " WHERE id=?", (_now(), str(action)[:300], resolved_by, row[0]))
            conn.commit()
            return row[0]
        finally:
            conn.close()
    except Exception:
        return None


def _span(a, b):
    try:
        d = (datetime.datetime.fromisoformat(b)
             - datetime.datetime.fromisoformat(a)).total_seconds()
    except Exception:
        return ""
    if d < 90:
        return "%ds" % int(d)
    if d < 5400:
        return "%dm" % int(d / 60)
    return "%.1fh" % (d / 3600)


_WHO = {"auto": "fable fixed it automatically",
        "manual": "you fixed it from the dashboard",
        "self": "it recovered on its own"}


def story(row) -> str:
    """One sentence a human can act on, which is the entire point."""
    sub, opened, closed, cause, action, by = (
        row["subsystem"], row["opened_at"], row["closed_at"],
        row["cause"], row["action"], row["resolved_by"])
    when = (opened or "")[11:16]
    if not closed:
        return ("%s went down at %s (%s) and is STILL down"
                % (sub, when, (cause or "reason unrecorded")[:120]))
    return ("%s went down at %s (%s). %s: %s. Back after %s."
            % (sub, when, (cause or "reason unrecorded")[:120],
               _WHO.get(by, by or "resolved"), action or "recovered",
               _span(opened, closed)))


def recent(db_path, limit=12):
    try:
        conn = _conn(db_path)
        try:
            cols = ("id", "subsystem", "opened_at", "closed_at", "cause",
                    "action", "resolved_by")
            out = []
            for r in conn.execute(
                    "SELECT id, subsystem, opened_at, closed_at, cause, action,"
                    " resolved_by FROM incidents ORDER BY id DESC LIMIT ?",
                    (limit,)):
                d = dict(zip(cols, r))
                d["open"] = d["closed_at"] is None
                d["story"] = story(d)
                out.append(d)
            return out
        finally:
            conn.close()
    except Exception:
        return []


def open_count(db_path):
    try:
        conn = _conn(db_path)
        try:
            return conn.execute(
                "SELECT COUNT(*) FROM incidents WHERE closed_at IS NULL"
            ).fetchone()[0]
        finally:
            conn.close()
    except Exception:
        return 0
