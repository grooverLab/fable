"""Full-fat transcript store — one append-only JSONL per session, the single
source of truth that recall reads via the index.

Replaces the overlapping vN-pruned slice vault: every record is captured ONCE at
its fattest, append-only (so byte offsets never shift), and the index points
here. Built once from the slices (migration), then kept live by the Stop hook
appending each turn's new records.

`generation = -1` on the fat's `files` row makes it win `_recompute_best`'s
`length DESC, generation ASC` ordering over any equal-length slice copy, so the
fat stays authoritative even after a future `discover`. Stdlib only.
"""
import datetime
import glob
import hashlib
import json
import lzma
import os

from fable import db as fdb, paths
from fable.jsonl import read_span


def fat_root() -> str:
    """Where the per-session fat files live — the configured vault dir (the fat
    IS the vault now; the old vN-pruned slice vault is retired). Override FABLE_FAT."""
    return os.environ.get("FABLE_FAT") or paths.vault_dir()


def fat_path(project: str, session_id: str) -> str:
    return os.path.join(fat_root(), project or "misc", session_id + ".jsonl")


def _fat_file_id(conn, path: str, session_id, project) -> int:
    """Get-or-create the fat file's `files` row (generation -1, immutable)."""
    row = conn.execute("SELECT id FROM files WHERE path=?", (path,)).fetchone()
    if row:
        return row[0]
    sz = os.path.getsize(path) if os.path.exists(path) else 0
    mt = os.path.getmtime(path) if os.path.exists(path) else 0.0
    cur = conn.execute(
        "INSERT INTO files(path, label, generation, immutable, size, mtime,"
        " session_id, project) VALUES(?,?,-1,1,?,?,?,?)",
        (path, os.path.basename(path), sz, mt, session_id, project))
    return cur.lastrowid


_DRIFT_SQL = (
    "SELECT r.uuid, r.ts_epoch, r.lineno, r.length, r.offset, f.path"
    " FROM records r JOIN files f ON f.id = r.file_id"
    " WHERE r.session_id = ? AND f.path NOT LIKE ?"
    " ORDER BY r.ts_epoch, r.lineno")


def _acquire_fat_lock(fat: str):
    """EXCLUSIVE cross-process append lock for ONE fat file. Two concurrent
    appenders (the Stop hook and the serve sweep are separate PROCESSES) race on
    the byte offset and corrupt the index — this serializes them. Advisory
    flock on a sidecar .lock; returns a handle for _release_fat_lock, or None
    where fcntl is unavailable (Windows) so the caller degrades gracefully."""
    try:
        import fcntl
    except ImportError:
        return None
    f = open(fat + ".lock", "w")
    fcntl.flock(f.fileno(), fcntl.LOCK_EX)
    return f


def _release_fat_lock(f):
    if f is None:
        return
    try:
        import fcntl
        fcntl.flock(f.fileno(), fcntl.LOCK_UN)
    finally:
        f.close()


def sync_session(db_path: str, session_id: str, project=None) -> dict:
    """Append every indexed record of this session whose bytes aren't yet in its
    fat file, and re-point it there. Append-only — existing offsets never move.

    Idempotent: no drift → appends nothing. This is BOTH the one-time catch-up
    and the live Stop-hook maintenance. A stale/unreadable source record is
    skipped (never written), so the fat can't be corrupted by a shifted offset."""
    if not session_id:
        return {"session": session_id, "appended": 0}
    root = fat_root()
    conn = fdb.connect(db_path)
    try:
        if project is None:
            r = conn.execute("SELECT project FROM sessions WHERE session_id=?",
                             (session_id,)).fetchone()
            project = (r[0] if r and r[0] else None) or "misc"
        fat = fat_path(project, session_id)
        # cheap pre-check (no lock): nothing to do → return fast.
        if not conn.execute(_DRIFT_SQL, (session_id, root + "/%")).fetchall():
            return {"session": session_id, "appended": 0, "path": fat}
        os.makedirs(os.path.dirname(fat), exist_ok=True)
        # SERIALIZE the append across processes — the Stop hook and the serve
        # sweep both call this on the same fat, and an unsynchronized append
        # races on the byte offset (each tracks `pos` from a stale getsize),
        # which is exactly the drift that corrupts the index.
        lock = _acquire_fat_lock(fat)
        appended = skipped = 0
        try:
            # RE-QUERY drift INSIDE the lock: a concurrent writer that ran while
            # we waited may already have appended some of these — re-pointed
            # records drop out of the drift set, so we never double-append.
            drift = conn.execute(_DRIFT_SQL,
                                 (session_id, root + "/%")).fetchall()
            if not drift:
                return {"session": session_id, "appended": 0, "path": fat}
            fid = _fat_file_id(conn, fat, session_id, project)
            # single writer under the lock → getsize is the true end, so the
            # recorded offsets are exact.
            pos = os.path.getsize(fat) if os.path.exists(fat) else 0
            with open(fat, "ab") as out:
                for uuid, ts, ln, length, off, path in drift:
                    try:                                  # stale-offset guard:
                        b = read_span(path, off, length)  # read + validate before
                        obj = json.loads(b.decode("utf-8", "surrogateescape"))
                    except (OSError, ValueError):
                        skipped += 1
                        continue
                    ju = obj.get("uuid")
                    if ju is not None and ju != uuid:     # offset drifted elsewhere
                        skipped += 1
                        continue
                    if not b.endswith(b"\n"):
                        b += b"\n"
                    out.write(b)
                    nlen = len(b)
                    conn.execute(
                        "INSERT OR REPLACE INTO copies(uuid, file_id, lineno,"
                        " offset, length) VALUES(?,?,NULL,?,?)",
                        (uuid, fid, pos, nlen))
                    conn.execute(
                        "UPDATE records SET file_id=?, offset=?, length=?"
                        " WHERE uuid=?", (fid, pos, nlen, uuid))
                    pos += nlen
                    appended += 1
            st = os.stat(fat)                             # keep _check_fresh happy
            conn.execute("UPDATE files SET size=?, mtime=? WHERE id=?",
                         (st.st_size, st.st_mtime, fid))
            conn.commit()
        finally:
            _release_fat_lock(lock)
        if skipped:                                       # stale records DROPPED — loud
            try:
                from fable import logs
                logs.log_event(db_path, "sync", "drop",
                               "skipped %d stale record(s)" % skipped,
                               session=session_id)
            except Exception:
                pass
        return {"session": session_id, "appended": appended,
                "skipped": skipped, "path": fat}
    finally:
        conn.close()


def sync_all(db_path: str) -> dict:
    """Catch-up: sync every session that has drift. Idempotent."""
    conn = fdb.connect(db_path)
    try:
        sids = [r[0] for r in conn.execute(
            "SELECT DISTINCT session_id FROM records WHERE session_id IS NOT NULL")]
    finally:
        conn.close()
    appended = touched = 0
    for sid in sids:
        n = sync_session(db_path, sid).get("appended", 0)
        if n:
            touched += 1
            appended += n
    return {"sessions_scanned": len(sids), "sessions_updated": touched,
            "records_appended": appended}


# ── integrity: compressed backup + verify + restore ─────────────────────────
_FAT_BACKUP_DDL = """CREATE TABLE IF NOT EXISTS fat_backup(
  session_id TEXT PRIMARY KEY,
  project    TEXT,
  path       TEXT,
  sha256     TEXT,
  raw_len    INTEGER,
  comp_len   INTEGER,
  n_records  INTEGER,
  algo       TEXT,
  blob       BLOB,
  ts         TEXT
);"""


def _now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _sid_of(path):
    return os.path.splitext(os.path.basename(path))[0]


def _disk_fats():
    """{session_id: path} for every fat file on disk (skips AppleDouble)."""
    out = {}
    for p in glob.glob(os.path.join(fat_root(), "**", "*.jsonl"), recursive=True):
        if not os.path.basename(p).startswith("._"):
            out[_sid_of(p)] = p
    return out


def _parses(line: bytes) -> bool:
    try:
        json.loads(line)
        return True
    except ValueError:
        return False


def snapshot(db_path: str) -> dict:
    """Compress each fat file (stdlib lzma) into a DB backup blob and record its
    sha256 / size / record count. The compact, hashed recovery source — fully
    independent of the slices. Skips files unchanged since the last snapshot;
    re-run after the fat grows to refresh the backup."""
    conn = fdb.connect(db_path)
    try:
        conn.execute(_FAT_BACKUP_DDL)
        have = dict(conn.execute("SELECT session_id, sha256 FROM fat_backup"))
        rep = {"backed_up": 0, "skipped": 0, "raw_mb": 0.0, "comp_mb": 0.0}
        for sid, path in _disk_fats().items():
            try:
                with open(path, "rb") as f:
                    raw = f.read()
            except OSError:
                continue
            sha = hashlib.sha256(raw).hexdigest()
            if have.get(sid) == sha:
                rep["skipped"] += 1
                continue
            blob = lzma.compress(raw, preset=6)
            conn.execute(
                "INSERT OR REPLACE INTO fat_backup(session_id, project, path,"
                " sha256, raw_len, comp_len, n_records, algo, blob, ts)"
                " VALUES(?,?,?,?,?,?,?,?,?,?)",
                (sid, os.path.basename(os.path.dirname(path)), path, sha,
                 len(raw), len(blob), raw.count(b"\n"), "lzma", blob, _now()))
            rep["backed_up"] += 1
            rep["raw_mb"] += len(raw) / 1e6
            rep["comp_mb"] += len(blob) / 1e6
            conn.commit()          # per-session — release the write lock between
                                   # blobs (compress is slow; never hold it across
                                   # all sessions — the long-write-lock gotcha)
        conn.commit()
        rep["raw_mb"] = round(rep["raw_mb"], 1)
        rep["comp_mb"] = round(rep["comp_mb"], 1)
        return rep
    finally:
        conn.close()


def verify(db_path: str) -> dict:
    """Re-hash every fat file, validate its JSON, and check it against its backup
    manifest. Per-session status: ok · stale_backup (fat grew since snapshot —
    re-snapshot) · no_backup · corrupt · file_missing (recoverable via restore).
    Read-only — never touches a file."""
    conn = fdb.connect(db_path)
    try:
        conn.execute(_FAT_BACKUP_DDL)
        man = dict(conn.execute("SELECT session_id, sha256 FROM fat_backup"))
    finally:
        conn.close()
    disk = _disk_fats()
    rep = {"files": len(disk), "ok": 0, "stale_backup": 0, "no_backup": 0,
           "corrupt": 0, "file_missing": 0, "problems": []}
    for sid, path in disk.items():
        try:
            with open(path, "rb") as f:
                raw = f.read()
        except OSError:
            rep["corrupt"] += 1
            rep["problems"].append([sid, "UNREADABLE", path])
            continue
        bad = sum(1 for ln in raw.split(b"\n") if ln.strip() and not _parses(ln))
        if bad:
            rep["corrupt"] += 1
            rep["problems"].append([sid, "CORRUPT", "%d bad JSON lines" % bad])
            continue
        sha = hashlib.sha256(raw).hexdigest()
        if sid not in man:
            rep["no_backup"] += 1
            rep["problems"].append([sid, "NO_BACKUP", "run snapshot"])
        elif man[sid] != sha:
            rep["stale_backup"] += 1
            rep["problems"].append([sid, "STALE_BACKUP", "re-snapshot"])
        else:
            rep["ok"] += 1
    for sid in man:
        if sid not in disk:
            rep["file_missing"] += 1
            rep["problems"].append([sid, "FILE_MISSING", "restore available"])
    return rep


def reindex(db_path: str) -> dict:
    """Repair drifted DB pointers from the fat FILES themselves.

    Each fat is append-only and self-describing — iter_records yields every
    object's TRUE byte span — so this re-derives offset/length and fixes any
    stale records.offset/length + copies.offset/length (e.g. drift from a
    concurrent-append race in sync_session, where a wrong pointer reads a
    neighbouring record and recall raises JSONDecodeError). The fat files are
    opened READ-ONLY and never written — the durable vault is untouched. Only
    fat-backed pointers are considered; live/backup files are left alone.
    Idempotent. Per-session commits keep the write lock short."""
    from fable.jsonl import iter_records
    conn = fdb.connect(db_path)
    rep = {"fats": 0, "records_fixed": 0, "copies_fixed": 0,
           "scan_errors": 0, "orphan_pointers": 0, "sessions": []}
    try:
        for sid, path in _disk_fats().items():
            row = conn.execute("SELECT id FROM files WHERE path=?",
                               (path,)).fetchone()
            if not row:
                continue
            fid = row[0]
            errs = []
            true = {}                       # uuid -> (offset, length); last write wins
            for rec in iter_records(path, on_error=lambda ln, e: errs.append(1)):
                u = rec.obj.get("uuid") if isinstance(rec.obj, dict) else None
                if u:
                    true[u] = (rec.offset, rec.length)
            rfix = cfix = orphan = 0
            for tbl, isrec in (("records", True), ("copies", False)):
                for uuid, off, ln in conn.execute(
                        "SELECT uuid, offset, length FROM %s WHERE file_id=?"
                        % tbl, (fid,)).fetchall():
                    t = true.get(uuid)
                    if t is None:
                        orphan += 1
                        continue
                    if (off, ln) != t:
                        conn.execute(
                            "UPDATE %s SET offset=?, length=? "
                            "WHERE uuid=? AND file_id=?" % tbl,
                            (t[0], t[1], uuid, fid))
                        if isrec:
                            rfix += 1
                        else:
                            cfix += 1
            conn.commit()                   # release the lock between sessions
            rep["fats"] += 1
            rep["records_fixed"] += rfix
            rep["copies_fixed"] += cfix
            rep["scan_errors"] += len(errs)
            rep["orphan_pointers"] += orphan
            if rfix or cfix or orphan or errs:
                rep["sessions"].append(
                    {"session": sid, "records_fixed": rfix,
                     "copies_fixed": cfix, "orphan_pointers": orphan,
                     "scan_errors": len(errs)})
        return rep
    finally:
        conn.close()


def restore(db_path: str, session_id: str) -> dict:
    """Recover a fat file from its compressed backup (fatal-error recovery).
    Verifies the decompressed bytes against the stored sha256 before writing,
    atomically (temp + rename)."""
    conn = fdb.connect(db_path)
    try:
        row = conn.execute(
            "SELECT path, blob, sha256 FROM fat_backup WHERE session_id=?",
            (session_id,)).fetchone()
    finally:
        conn.close()
    if not row:
        return {"ok": False, "reason": "no backup for session"}
    path, blob, sha = row
    try:
        raw = lzma.decompress(blob)
    except lzma.LZMAError:
        return {"ok": False, "reason": "backup blob unreadable"}
    if hashlib.sha256(raw).hexdigest() != sha:
        return {"ok": False, "reason": "backup sha mismatch — blob corrupt"}
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".restore.tmp"
    with open(tmp, "wb") as f:
        f.write(raw)
    os.replace(tmp, path)
    # the file's mtime/size just changed — refresh the index's files row so
    # _check_fresh doesn't flag the restored fat as stale on the next recall.
    conn = fdb.connect(db_path)
    try:
        st = os.stat(path)
        conn.execute("UPDATE files SET size=?, mtime=? WHERE path=?",
                     (st.st_size, st.st_mtime, path))
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "restored": path, "bytes": len(raw)}
