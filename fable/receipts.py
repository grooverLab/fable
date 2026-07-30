"""Operation receipts — a SHA-256 trust log over destructive vault ops (surgery,
prune). Each receipt records what live file an op rewrote, its before/after
hashes, and the vault backup it can be restored from.

Undo is DRIFT-GATED: it restores the backup ONLY if the live file still matches
the receipt's after-hash — i.e. nothing has edited it since the op. So a replay
can never clobber a newer edit (the mythos-SWD idea, fable-native). Stdlib only.

What fable already had and this does NOT duplicate: log_op (the op log),
prune.backup (the vault copy sealed before every destructive op = the restore
source), and surgery's plan/preview ("nothing written" = the sandbox). This adds
only the cryptographic receipt + the drift-gated restore on top.
"""
import datetime
import hashlib
import os
import shutil

from fable import db as fdb

_DDL = """CREATE TABLE IF NOT EXISTS receipts(
  id           INTEGER PRIMARY KEY,
  ts           TEXT,
  op           TEXT,
  target       TEXT,
  backup       TEXT,
  version      TEXT,
  before_sha   TEXT,
  after_sha    TEXT,
  before_bytes INTEGER,
  after_bytes  INTEGER,
  status       TEXT DEFAULT 'applied'
);"""


def _sha(path):
    """SHA-256 of a file, streamed; None if unreadable."""
    h = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def _size(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return None


def record(db_path, op, target, backup=None, version=None):
    """Log a receipt AFTER an op. `target` = the now-rewritten live file;
    `backup` = the pre-op vault copy (the restore source). Best-effort — NEVER
    raises (a receipt must not break the op it audits)."""
    try:
        conn = fdb.connect(db_path)
        conn.execute(_DDL)
        conn.execute(
            "INSERT INTO receipts(ts, op, target, backup, version, before_sha,"
            " after_sha, before_bytes, after_bytes, status)"
            " VALUES(?,?,?,?,?,?,?,?,?, 'applied')",
            (datetime.datetime.now(datetime.timezone.utc).isoformat(), op,
             str(target), str(backup) if backup else None, version,
             _sha(backup) if backup else None, _sha(target),
             _size(backup) if backup else None, _size(target)))
        conn.commit()
        conn.close()
    except Exception:
        pass


def list_receipts(db_path, limit=100):
    """Recent receipts, newest first (short hashes for display)."""
    keys = ("id", "ts", "op", "target", "version", "before_sha", "after_sha",
            "before_bytes", "after_bytes", "status")
    try:
        conn = fdb.connect(db_path)
        conn.execute(_DDL)
        rows = conn.execute(
            "SELECT id, ts, op, target, version, before_sha, after_sha,"
            " before_bytes, after_bytes, status FROM receipts"
            " ORDER BY id DESC LIMIT ?", (int(limit),)).fetchall()
        conn.close()
    except Exception:
        return {"receipts": []}
    out = []
    for r in rows:
        d = dict(zip(keys, r))
        d["target_name"] = os.path.basename(d["target"] or "")
        d["before_sha"] = (d["before_sha"] or "")[:12]
        d["after_sha"] = (d["after_sha"] or "")[:12]
        out.append(d)
    return {"receipts": out}


def undo(db_path, receipt_id):
    """DRIFT-GATED restore: copy the vault backup back over the target, but ONLY
    if the target still hashes to the receipt's after_sha (nothing edited it
    since). Refuses on drift, so a replay never overwrites newer content."""
    conn = fdb.connect(db_path)
    try:
        conn.execute(_DDL)
        row = conn.execute(
            "SELECT op, target, backup, after_sha, status FROM receipts"
            " WHERE id=?", (int(receipt_id),)).fetchone()
    finally:
        conn.close()
    if not row:
        return {"ok": False, "reason": "no such receipt"}
    op, target, backup, after_sha, status = row
    if status == "undone":
        return {"ok": False, "reason": "already undone"}
    if not backup or not os.path.exists(backup):
        return {"ok": False, "reason": "vault backup missing — cannot restore"}
    cur = _sha(target)
    if cur is None:
        return {"ok": False, "reason": "target file is gone"}
    if after_sha and cur != after_sha:
        return {"ok": False, "reason": "DRIFT — the file changed since this op; "
                "refusing to overwrite newer content",
                "current": cur[:12], "expected": after_sha[:12]}
    try:
        shutil.copy2(backup, target)
    except OSError as e:
        return {"ok": False, "reason": "restore failed: %s" % e}
    try:
        conn = fdb.connect(db_path)
        conn.execute("UPDATE receipts SET status='undone' WHERE id=?",
                     (int(receipt_id),))
        conn.commit()
        conn.close()
    except Exception:
        pass
    return {"ok": True, "restored": str(target), "from": str(backup)}
