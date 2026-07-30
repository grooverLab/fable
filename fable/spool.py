"""Hook write spool — takes DB writes off the hook's critical path.

WHY THIS EXISTS
Claude Code runs hooks as short-lived processes inside a 30s budget. SQLite has
exactly one writer, so a hook's INSERT queues behind whatever serve's background
loops (discover, sweep, carder) are doing. Measured on a 1.5GB vault: a single
INSERT into scout_fires took 8.30s while its COMMIT took 0.00s — pure lock wait —
and it gets WORSE as the corpus grows, because those loops hold the lock longer.
That is how a memory tool ends up punishing you for having more memory.

Bounding the wait (a short busy_timeout) only caps the damage. This removes it:
appending a line to a file is O(1), lock-free, and cannot block on another
process. serve drains the spool into the DB on its own schedule, where waiting
for the write lock is free because nobody is watching.

WHY A FILE, NOT A THREAD
A background thread inside the hook dies when the process exits — which is
immediately. A detached subprocess costs a spawn per prompt and risks orphans.
An append-only file needs neither.

CONCURRENCY
Several hooks (and several sessions) can append at once. Each record is written
with a single O_APPEND write() of one line; POSIX guarantees that is atomic below
PIPE_BUF, so lines never interleave. The drain RENAMES the spool first — also
atomic — so writers immediately get a fresh file and nothing is lost or
double-applied while the old one is being processed.

DURABILITY
Deliberately weaker than a DB write, and that is the trade: the spool is
telemetry and self-healing state. If a record is lost the next hook fire writes
another. Nothing here mutates a transcript; those writes still go straight to
SQLite.
"""
import json
import os
import time

_MAX_BYTES = 4_000_000        # a stuck drain must not fill the disk
_LINE_CAP = 3500              # keep one record atomic (< PIPE_BUF after encoding)


def spool_dir():
    from fable.paths import home
    d = os.path.join(home(), "spool")
    os.makedirs(d, exist_ok=True)
    return d


def spool_path():
    return os.path.join(spool_dir(), "hook.jsonl")


def append(kind: str, **fields) -> bool:
    """Queue one record. Never raises, never blocks on another process.
    Returns True if it was written."""
    try:
        rec = dict(fields)
        rec["kind"] = kind
        rec["at"] = time.time()
        line = json.dumps(rec, ensure_ascii=False, default=str)
        if len(line) > _LINE_CAP:               # oversized → drop rather than
            return False                        # risk a torn, interleaved line
        p = spool_path()
        try:
            if os.path.getsize(p) > _MAX_BYTES:  # drain is wedged; stop growing
                return False
        except OSError:
            pass
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, (line + "\n").encode("utf-8"))
        finally:
            os.close(fd)
        return True
    except Exception:
        return False


def _take():
    """Atomically claim the current spool. Returns the claimed path or None."""
    p = spool_path()
    if not os.path.exists(p) or os.path.getsize(p) == 0:
        return None
    claimed = p + ".draining.%d" % os.getpid()
    try:
        os.rename(p, claimed)                   # writers get a fresh file at once
        return claimed
    except OSError:
        return None


def drain(db_path, limit: int = 5000) -> int:
    """Apply queued records to the DB. Called by serve, where blocking on the
    write lock is harmless. Returns how many records were applied.

    A record that fails to apply is DROPPED, not retried forever: this is
    best-effort telemetry, and one poison line must never wedge the queue."""
    claimed = _take()
    if not claimed:
        return 0
    applied = 0
    try:
        with open(claimed, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()[:limit]
        if not lines:
            return 0
        from fable import db as fdb
        conn = fdb.connect(db_path)
        try:
            for ln in lines:
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    rec = json.loads(ln)
                except ValueError:
                    continue
                try:
                    if _apply(conn, rec):
                        applied += 1
                except Exception:
                    continue                    # skip the poison line, keep going
            conn.commit()
        finally:
            conn.close()
    except Exception:
        pass
    finally:
        try:
            os.unlink(claimed)
        except OSError:
            pass
    return applied


def _apply(conn, rec) -> bool:
    """Map one spooled record onto its write. Unknown kinds are ignored, so an
    older serve draining a newer hook's records degrades quietly."""
    kind = rec.get("kind")
    if kind == "scout_fire":
        conn.execute(
            "INSERT INTO scout_fires(session_id, prompt_id, score_pct, query,"
            " created_at) VALUES(?,?,?,?,?)",
            (rec.get("session_id"), rec.get("prompt_id"), rec.get("score_pct"),
             rec.get("query"), rec.get("created_at")))
        return True
    if kind == "scout_conversion":
        # same scoping as the direct write: credit only the most recent unused
        # fire for that thread in that session, never every historical row.
        sid = rec.get("session_id") or ""
        conn.execute(
            "UPDATE scout_fires SET used=1 WHERE id = ("
            "  SELECT id FROM scout_fires WHERE prompt_id=? AND used=0"
            "  AND (session_id=? OR ?='') ORDER BY id DESC LIMIT 1)",
            (rec.get("prompt_id"), sid, sid))
        return True
    return False
