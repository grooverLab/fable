"""File time-travel — reconstruct any file's edit history from the archive.

Transcripts accidentally version everything: every Edit (old/new strings),
every Write (full content), timestamped across every session. This module
assembles that into a per-file timeline and rebuilds file versions by
replaying the operations in order.

Fidelity note: pruned transcript copies stub Edit inputs; the index always
points at the best surviving copy, so events read from vault generations
keep their full before/after. Events whose inputs were lost are kept in
the timeline but flagged (ok=False) and break reconstruction until the
next full Write.
"""
import difflib
import json
from typing import List, Optional

from fable import db as fdb
from fable.jsonl import read_span

EDIT_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit")


def _path_match(target: str, query: str) -> bool:
    """True when target and query name the same file: exact, or either is a
    path-tail of the other — so vix.rs / crates/…/vix.rs / /abs/…/vix.rs all
    match each other. Path-boundary aware, so myvix.rs ≠ vix.rs."""
    if not target or not query:
        return False
    t, q = target.lstrip("/"), query.lstrip("/")
    return t == q or t.endswith("/" + q) or q.endswith("/" + t)


def _canonical_map(paths) -> dict:
    """Map each path to its canonical key: a relative path folds into the UNIQUE
    absolute path it is a tail of, so the same file is not listed under three
    keys. Absolute or ambiguous paths stay as themselves."""
    from collections import defaultdict
    by_base = defaultdict(list)
    for p in paths:
        if p.startswith("/"):
            by_base[p.rsplit("/", 1)[-1]].append(p)
    out = {}
    for p in paths:
        key = p
        if not p.startswith("/"):
            pl = p.lstrip("/")
            cands = [a for a in by_base.get(p.rsplit("/", 1)[-1], [])
                     if a.lstrip("/") == pl or a.lstrip("/").endswith("/" + pl)]
            if len(cands) == 1:
                key = cands[0]
        out[p] = key
    return out


def _fts_candidates(conn, path_query: str) -> List[str]:
    """Narrow 100k+ records to the few that mention the path. FTS tokenizes
    paths on punctuation, so match on the path's distinctive tokens."""
    import re
    tokens = [t for t in re.split(r"[^A-Za-z0-9]+", path_query) if len(t) > 1]
    if not tokens:
        return []
    match = " ".join(f'"{t}"' for t in tokens[-4:])  # last segments are most distinctive
    try:
        rows = conn.execute(
            "SELECT uuid FROM fts WHERE fts MATCH ? AND uuid IS NOT NULL",
            (match,)).fetchall()
    except Exception:
        return []
    return [r[0] for r in rows]


def _history_dir():
    import os
    return (os.environ.get("FABLE_FILE_HISTORY")
            or os.path.expanduser("~/.claude/file-history"))


def _checkpoint_events(path_query: str) -> List[dict]:
    """fable's own PostToolUse checkpoints: files snapshotted the moment a
    Bash command mutated them (the gap no transcript record covers)."""
    import glob
    import os
    from fable.indexer import parse_ts
    base = (os.environ.get("FABLE_CHECKPOINTS")
            or os.path.expanduser("~/.fable/checkpoints"))
    events = []
    for log in glob.glob(os.path.join(base, "*", "checkpoints.jsonl")):
        session = os.path.basename(os.path.dirname(log))
        try:
            with open(log) as fh:
                lines = fh.readlines()
        except OSError:
            continue
        for line in lines:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            target = e.get("path") or ""
            if not _path_match(target, path_query):
                continue
            bpath = os.path.join(os.path.dirname(log), e.get("file") or "")
            if not os.path.exists(bpath):
                continue
            try:
                with open(bpath, "r", errors="surrogateescape") as fh:
                    content = fh.read()
            except OSError:
                continue
            ts = (e.get("ts") or "") + "Z"
            events.append({"tool": "Snapshot", "file_path": target,
                           "uuid": f"ckpt:{e.get('file')}",
                           "ts": ts, "ts_epoch": parse_ts(ts),
                           "prompt_id": None, "session_id": session,
                           "ok": True,
                           "note": "fable checkpoint (after Bash mutation)",
                           "content": content})
    return events


def _snapshot_events(conn, path_query: str) -> List[dict]:
    """Claude Code's rewind feature keeps FULL file backups on disk
    (~/.claude/file-history/<session>/<name>@vN), referenced by
    file-history-snapshot records. Untruncated ground truth — the best
    anchors there are."""
    import os
    from fable.indexer import parse_ts
    events = []
    rows = conn.execute("""
        SELECT r.uuid, r.session_id, f.path, r.offset, r.length
        FROM records r JOIN files f ON f.id = r.file_id
        WHERE r.type = 'file-history-snapshot'""").fetchall()
    base = _history_dir()
    for uuid, session_id, fpath, offset, length in rows:
        try:
            obj = json.loads(read_span(fpath, offset, length)
                             .decode("utf-8", "surrogateescape"))
        except (OSError, ValueError):
            continue
        backups = (obj.get("snapshot") or {}).get("trackedFileBackups") or {}
        for target, info in backups.items():
            if not _path_match(target, path_query):
                continue
            if not isinstance(info, dict) or not info.get("backupFileName"):
                continue
            bpath = os.path.join(base, session_id or "",
                                 info["backupFileName"])
            if not os.path.exists(bpath):
                continue
            try:
                with open(bpath, "r", errors="surrogateescape") as fh:
                    content = fh.read()
            except OSError:
                continue
            ts = info.get("backupTime")
            events.append({"tool": "Snapshot", "file_path": target,
                           "uuid": f"{uuid}:{info['backupFileName']}",
                           "ts": ts, "ts_epoch": parse_ts(ts),
                           "prompt_id": None, "session_id": session_id,
                           "ok": True, "note": "rewind checkpoint",
                           "content": content})
    return events


def file_events(db_path: str, path_query: str) -> List[dict]:
    """Chronological Edit/Write events touching files matching path_query
    (exact path or suffix match)."""
    conn = fdb.connect(db_path)
    try:
        uuids = _fts_candidates(conn, path_query)
        if not uuids:
            return []
        events = []
        reads = {}
        CHUNK = 500
        for i in range(0, len(uuids), CHUNK):
            chunk = uuids[i:i + CHUNK]
            ph = ",".join("?" * len(chunk))
            rows = conn.execute(f"""
                SELECT r.uuid, r.ts, r.ts_epoch, r.prompt_id, r.session_id,
                       f.path, r.offset, r.length
                FROM records r JOIN files f ON f.id = r.file_id
                WHERE r.uuid IN ({ph}) AND r.block_kinds LIKE '%tool_use%'
                """, chunk).fetchall()
            for (uuid, ts, ts_epoch, prompt_id, session_id,
                 fpath, offset, length) in rows:
                try:
                    obj = json.loads(read_span(fpath, offset, length)
                                     .decode("utf-8", "surrogateescape"))
                except (OSError, ValueError):
                    continue
                msg = obj.get("message")
                content = msg.get("content") if isinstance(msg, dict) else None
                if not isinstance(content, list):
                    continue
                for block in content:
                    if not (isinstance(block, dict)
                            and block.get("type") == "tool_use"):
                        continue
                    inp = block.get("input")
                    if not isinstance(inp, dict):
                        continue
                    target = inp.get("file_path") or inp.get("path") or ""
                    if not _path_match(target, path_query):
                        continue
                    name = block.get("name")
                    if name in EDIT_TOOLS:
                        events.append(_event(name, inp, target, uuid,
                                             ts, ts_epoch, prompt_id,
                                             session_id))
                    elif (name == "Read" and not inp.get("offset")
                          and not inp.get("limit")):
                        # full-file Read: its result is a ground-truth
                        # snapshot we can re-anchor the chain on
                        reads[uuid] = {"tool": "Read", "file_path": target,
                                       "uuid": uuid, "ts": ts,
                                       "ts_epoch": ts_epoch,
                                       "prompt_id": prompt_id,
                                       "session_id": session_id,
                                       "tool_id": block.get("id"),
                                       "ok": False, "note": ""}
        if reads:
            ph = ",".join("?" * len(reads))
            rrows = conn.execute(f"""
                SELECT r.parent_uuid, f.path, r.offset, r.length
                FROM records r JOIN files f ON f.id = r.file_id
                WHERE r.parent_uuid IN ({ph})""",
                list(reads)).fetchall()
            for parent, fpath, offset, length in rrows:
                ev = reads.get(parent)
                if ev is None or ev.get("content") is not None:
                    continue
                try:
                    obj = json.loads(read_span(fpath, offset, length)
                                     .decode("utf-8", "surrogateescape"))
                except (OSError, ValueError):
                    continue
                msg = obj.get("message")
                blocks = (msg.get("content")
                          if isinstance(msg, dict) else None)
                if not isinstance(blocks, list):
                    continue
                for b in blocks:
                    if (isinstance(b, dict)
                            and b.get("type") == "tool_result"
                            and b.get("tool_use_id") == ev["tool_id"]):
                        inner = b.get("content")
                        texts = []
                        if isinstance(inner, str):
                            texts = [inner]
                        elif isinstance(inner, list):
                            texts = [x.get("text", "") for x in inner
                                     if isinstance(x, dict)
                                     and x.get("type") == "text"]
                        snap = _parse_read_snapshot(
                            "\n".join(texts)) if texts else None
                        if snap is not None:
                            ev["content"], ev["ok"] = snap, True
            events.extend(ev for ev in reads.values() if ev.get("ok"))
        events.extend(_snapshot_events(conn, path_query))
        events.extend(_checkpoint_events(path_query))
        events.sort(key=lambda e: (e["ts_epoch"] or 0, e["uuid"]))
        return events
    finally:
        conn.close()


_NUMBERED = None


def _parse_read_snapshot(text):
    """Claude Code Read results carry the file as numbered lines
    ('     1\tcontent' or '  1→content'). Returns the file content if the
    result is a complete-from-line-1 snapshot, else None."""
    import re
    global _NUMBERED
    if _NUMBERED is None:
        _NUMBERED = re.compile(r"^\s*(\d+)(?:\t|→)(.*)$")
    if not isinstance(text, str) or not text.strip():
        return None
    lines = text.split("\n")
    out, expect = [], 1
    matched = 0
    for ln in lines:
        m = _NUMBERED.match(ln)
        if not m:
            if not ln.strip():
                continue
            if matched > 3:
                break  # trailing notices after the snapshot
            return None
        if int(m.group(1)) != expect:
            return None
        out.append(m.group(2))
        expect += 1
        matched += 1
    if matched >= 2000:
        return None  # Read truncates at 2000 lines — partial, never anchor
    return "\n".join(out) + "\n" if matched else None


def _event(tool, inp, target, uuid, ts, ts_epoch, prompt_id, session_id):
    ev = {"tool": tool, "file_path": target, "uuid": uuid, "ts": ts,
          "ts_epoch": ts_epoch, "prompt_id": prompt_id,
          "session_id": session_id, "ok": True, "note": ""}
    if tool == "Write":
        body = inp.get("content")
        ev["content"] = body if isinstance(body, str) else None
        ev["ok"] = ev["content"] is not None and ev["content"] != ""
        if not ev["ok"]:
            ev["note"] = "content lost to pruning"
    elif tool == "MultiEdit":
        edits = inp.get("edits")
        ev["edits"] = edits if isinstance(edits, list) else []
        ev["ok"] = bool(ev["edits"]) and all(
            e.get("old_string") for e in ev["edits"])
        if not ev["ok"]:
            ev["note"] = "edit strings lost to pruning"
    else:  # Edit / NotebookEdit
        ev["old"], ev["new"] = inp.get("old_string"), inp.get("new_string")
        ev["replace_all"] = bool(inp.get("replace_all"))
        ev["ok"] = bool(ev.get("old"))
        if not ev["ok"]:
            ev["note"] = "edit strings lost to pruning"
    return ev


def _invert(ev, after):
    """State BEFORE an Edit, derived from the state after it. Returns None
    when inversion is ambiguous (deletions, replace_all, missing strings)."""
    if ev.get("replace_all"):
        return None
    if ev["tool"] == "MultiEdit":
        cur = after
        for e in reversed(ev.get("edits") or []):
            old, new = e.get("old_string", ""), e.get("new_string", "")
            if not old or not new or new not in cur:
                return None
            cur = cur.replace(new, old, 1)
        return cur
    old, new = ev.get("old"), ev.get("new")
    if not old or not new or new not in (after or ""):
        return None
    return after.replace(new, old, 1)


def reconstruct(events: List[dict]) -> List[dict]:
    """Replay events into file versions — bidirectionally.

    Forward pass: exact states wherever the chain is intact. Backward pass:
    a broken stretch is rebuilt from the NEXT anchor by inverting edits
    (their before/after strings are recorded verbatim), marked derived.
    Only stretches that end at a Write stay unknown — a Write's prior
    state is genuinely unrelated to its content."""
    versions = []
    evlist = []
    current: Optional[str] = None
    for ev in events:
        v = {"uuid": ev["uuid"], "ts": ev["ts"], "tool": ev["tool"],
             "session_id": ev["session_id"], "prompt_id": ev["prompt_id"],
             "ok": True, "note": ev.get("note", "")}
        if ev["tool"] in ("Read", "Snapshot"):
            snap = ev.get("content")
            if snap is None:
                continue
            if current is not None and current == snap:
                continue  # checkpoint agrees — no new version
            src = ("rewind checkpoint" if ev["tool"] == "Snapshot"
                   else "Read snapshot")
            v["note"] = (f"re-anchored from {src}"
                         if current is None else
                         f"re-anchored from {src} — out-of-band changes "
                         "detected")
            current = snap
        elif ev["tool"] == "Write":
            current = ev.get("content")
            v["ok"] = current is not None
        elif not ev.get("ok") or current is None:
            current = None
            v["ok"] = False
            v["note"] = v["note"] or "chain broken — awaiting next Write"
        elif ev["tool"] == "MultiEdit":
            try:
                for e in ev["edits"]:
                    old = e.get("old_string", "")
                    if old not in current:
                        raise ValueError(old[:40])
                    current = current.replace(
                        old, e.get("new_string", ""),
                        -1 if e.get("replace_all") else 1)
            except ValueError:
                current, v["ok"] = None, False
                v["note"] = "edit did not apply (file changed outside Claude?)"
        else:
            old = ev.get("old", "")
            if old and old in current:
                current = current.replace(
                    old, ev.get("new") or "",
                    -1 if ev.get("replace_all") else 1)
            else:
                current, v["ok"] = None, False
                v["note"] = "edit did not apply (file changed outside Claude?)"
        v["content"] = current
        v["bytes"] = len(current.encode()) if current is not None else None
        versions.append(v)
        evlist.append(ev)

    # ── backward pass: rebuild broken stretches from the next anchor ──
    for i in range(len(versions) - 1, 0, -1):
        cur, prev = versions[i], versions[i - 1]
        if prev["content"] is not None or cur["content"] is None:
            continue
        ev = evlist[i]
        if ev["tool"] == "Write":
            continue  # hard barrier: state before a Write is unknowable
        if ev["tool"] in ("Read", "Snapshot"):
            # the snapshot is the state just before the Read too (reads
            # don't modify) — derived, since another out-of-band change
            # could sit in between
            before = cur["content"]
        else:
            before = _invert(ev, cur["content"])
        if before is None:
            continue
        prev["content"] = before
        prev["bytes"] = len(before.encode())
        prev["ok"] = True
        prev["derived"] = True
        prev["note"] = ((prev["note"] + " · ") if prev["note"] else "") + \
            f"rebuilt backward from v{i}"
    return versions


def file_diff(versions: List[dict], a: int, b: int) -> List[str]:
    va, vb = versions[a], versions[b]
    if va["content"] is None or vb["content"] is None:
        raise ValueError("one of the selected versions is not "
                         "reconstructable (inputs lost or chain broken)")
    tag = lambda v, i: (f"v{i} {v['ts'] or ''} ({v['tool']}"
                        + (", derived" if v.get("derived") else "") + ")")
    return list(difflib.unified_diff(
        va["content"].splitlines(), vb["content"].splitlines(),
        fromfile=tag(va, a), tofile=tag(vb, b), lineterm=""))


_EDITED_CACHE: dict = {}  # db_path -> (record_count, {path: n})

# Set in `meta` only when the backfill has walked the WHOLE vault. Emptiness is
# NOT a usable readiness test: the moment the indexer starts writing touch rows,
# the table is non-empty but covers only records indexed since — serving that
# would silently report a handful of files instead of thousands. So the fast
# path stays off until this flag says coverage is complete, and until then
# behaviour is byte-for-byte what it was before the table existed.
_TOUCHES_READY = "file_touches_backfilled"


def _touches_from_table(conn):
    """{path: n} from the materialized table, or None if it isn't authoritative
    yet (no flag → caller falls back to the legacy scan).

    Joined to `records` on purpose: reconcile forgets records whose last copy
    vanished, and an orphaned touch row would keep inflating that file's count
    forever. The join makes the aggregate self-correcting instead of depending
    on every delete path remembering to cascade."""
    try:
        row = conn.execute("SELECT value FROM meta WHERE key = ?",
                           (_TOUCHES_READY,)).fetchone()
        if not row or row[0] != "1":
            return None
        return {p: n for p, n in conn.execute(
            "SELECT ft.path, SUM(ft.n) FROM file_touches ft "
            "JOIN records r ON r.uuid = ft.uuid GROUP BY ft.path")}
    except Exception:
        return None            # any schema surprise → the old path still works


def ensure_file_touches(db_path: str) -> dict:
    """Backfill once, then never again. The pass costs ~20s on a mature archive,
    so re-running it on every serve start would trade one slow endpoint for a
    slow boot. Returns {"skipped": True} when the table is already authoritative."""
    try:
        conn = fdb.connect(db_path)
        try:
            row = conn.execute("SELECT value FROM meta WHERE key = ?",
                               (_TOUCHES_READY,)).fetchone()
        finally:
            conn.close()
        if row and row[0] == "1":
            return {"skipped": True}
        return backfill_file_touches(db_path)
    except Exception as e:
        return {"error": repr(e)[:200]}


def _touch_candidate_rows(db_path: str):
    """Records that MIGHT name a file: (uuid, vault_path, offset, length).

    This is the expensive query — `ft.content LIKE '%Edit%'` forces a full scan
    of the FTS virtual table (LIKE cannot use a full-text index; only MATCH can),
    and `block_kinds LIKE '%tool_use%'` is a second unindexable leading wildcard.
    ~1.8s / 68k rows on a 438k-record archive. It runs once during the backfill
    and then never again; the fast path reads the materialized table instead."""
    conn = fdb.connect(db_path)
    try:
        return conn.execute(
            "SELECT DISTINCT r.uuid, f.path, r.offset, r.length "
            "FROM records r JOIN files f ON f.id = r.file_id "
            "JOIN fts ft ON ft.uuid = r.uuid "
            "WHERE r.block_kinds LIKE '%tool_use%' AND (ft.content LIKE '%Edit%'"
            " OR ft.content LIKE '%Write%' OR ft.content LIKE '%Read%')"
        ).fetchall()
    finally:
        conn.close()


def _legacy_edited_scan(db_path: str, want_rows: bool = False):
    """The pre-table derivation, kept verbatim: it is BOTH the fallback for an
    index that has not been backfilled and the source the backfill replays, so
    the materialized answer is by construction the same answer.

    Returns ({path: n}, rows) — rows only when asked for, since the caller that
    wants them (the backfill) needs the spans and the caller that doesn't
    shouldn't hold 68k tuples alive."""
    rows = _touch_candidate_rows(db_path)
    tools = set(EDIT_TOOLS) | {"Read"}
    counts: dict = {}
    for _uuid, fpath, offset, length in rows:
        try:
            obj = json.loads(read_span(fpath, offset, length)
                             .decode("utf-8", "surrogateescape"))
        except (OSError, ValueError):
            continue
        msg = obj.get("message")
        content = msg.get("content") if isinstance(msg, dict) else None
        if not isinstance(content, list):
            continue
        for b in content:
            if (isinstance(b, dict) and b.get("type") == "tool_use"
                    and b.get("name") in tools):
                inp = b.get("input") or {}
                fp = inp.get("file_path") or inp.get("path")
                if fp and isinstance(fp, str):
                    counts[fp] = counts.get(fp, 0) + 1
    return counts, (rows if want_rows else [])


def backfill_file_touches(db_path: str, chunk: int = 500,
                          progress=None) -> dict:
    """Populate file_touches for records indexed before the table existed, then
    mark it authoritative. Idempotent — safe to re-run, and re-running is how you
    repair the table if it is ever suspected wrong.

    Writes in small chunks with a commit between: one bulk transaction over a
    438k-record archive would hold the single writer lock for the whole pass and
    starve the hooks, which run inside Claude Code's 30s budget."""
    from fable.indexer import scan_file_touches
    # NOT _legacy_edited_scan: that reads and parses every span to build its
    # {path: n} answer, and this loop then reads and parses all of them AGAIN.
    # The backfill only needs the candidate spans, so take those and parse once.
    rows = _touch_candidate_rows(db_path)
    conn = fdb.connect(db_path)
    written = 0
    paths = set()
    try:
        batch = []
        for uuid, fpath, offset, length in rows:
            try:
                obj = json.loads(read_span(fpath, offset, length)
                                 .decode("utf-8", "surrogateescape"))
            except (OSError, ValueError):
                continue
            per = {}
            for fp, tool in scan_file_touches(obj):
                per[(fp, tool)] = per.get((fp, tool), 0) + 1
            for (fp, tool), n in per.items():
                batch.append((uuid, fp, tool, n))
                paths.add(fp)
            if len(batch) >= chunk:
                conn.executemany(
                    "INSERT INTO file_touches(uuid, path, tool, n) "
                    "VALUES(?,?,?,?) ON CONFLICT(uuid, path, tool) "
                    "DO UPDATE SET n=excluded.n", batch)
                conn.commit()
                written += len(batch)
                if progress:
                    progress(written)
                batch = []
        if batch:
            conn.executemany(
                "INSERT INTO file_touches(uuid, path, tool, n) VALUES(?,?,?,?) "
                "ON CONFLICT(uuid, path, tool) DO UPDATE SET n=excluded.n",
                batch)
            written += len(batch)
        conn.execute("INSERT INTO meta(key, value) VALUES(?, '1') "
                     "ON CONFLICT(key) DO UPDATE SET value='1'",
                     (_TOUCHES_READY,))
        conn.commit()
    finally:
        conn.close()
    return {"records_scanned": len(rows), "touch_rows": written,
            "files": len(paths)}


def edited_files(db_path: str) -> dict:
    """Files Claude actually touched — from the `file_path`/`path` arg of
    Edit/Write/MultiEdit/Read tool_use, NOT regex-scraped from prose. (The
    prose path-extractor in terms.py pulls `myvix.rs` and code spans like
    fable_files("vix.rs") out of discussion; those are not files.) Returns
    {path: touch_count}.

    Served from the `file_touches` table, which the indexer fills from the same
    parsed record it already reads. The legacy scan below is the fallback for an
    index predating that table (and the backfill's own source): it costs a full
    FTS scan — `content LIKE '%Edit%'` cannot use a full-text index — plus a
    seek+read+json.loads of every matching span, measured at 6.8s on a 438k-record
    archive. Worse, its memo keyed on COUNT(*) FROM records, which changes on
    every indexed turn, so it went cold precisely while someone was working.
    Reads no longer depend on that memo at all."""
    conn = fdb.connect(db_path)
    try:
        fast = _touches_from_table(conn)
        if fast is not None:
            return fast
        nrec = conn.execute("SELECT COUNT(*) FROM records").fetchone()[0]
    finally:
        conn.close()
    cached = _EDITED_CACHE.get(db_path)
    if cached and cached[0] == nrec:
        return cached[1]
    counts, _rows = _legacy_edited_scan(db_path)
    _EDITED_CACHE[db_path] = (nrec, counts)
    return counts


def known_files(db_path: str, query: str = "", limit: int = 40) -> List[dict]:
    """Files Claude has actually edited/read — sourced from tool_use file_path
    args (NOT prose-scraped path tokens). Representations of the same file
    (vix.rs / src/vix.rs / /abs/…/vix.rs) are coalesced onto one canonical
    path so history isn't fragmented across keys."""
    raw = edited_files(db_path)
    # fold representations of the same file onto one canonical path
    cmap = _canonical_map(list(raw))
    merged: dict = {}
    for path, n in raw.items():
        k = cmap[path]
        merged[k] = merged.get(k, 0) + n
    q = query.lower()
    out = [{"path": p, "mentions": n} for p, n in merged.items()
           if q in p.lower()]
    out.sort(key=lambda x: -x["mentions"])
    return out[:limit]


def session_files(db_path: str, session_id: str) -> List[dict]:
    """Every file edited in one session, with per-file analytics —
    the Files tab's card grid when a transcript is selected."""
    conn = fdb.connect(db_path)
    try:
        rows = conn.execute("""
            SELECT r.uuid, r.ts, r.prompt_id, f.path, r.offset, r.length
            FROM records r JOIN files f ON f.id = r.file_id
            WHERE r.session_id = ? AND r.block_kinds LIKE '%tool_use%'
            ORDER BY r.ts_epoch""", (session_id,)).fetchall()
        agg = {}
        for uuid, ts, prompt_id, fpath, offset, length in rows:
            try:
                obj = json.loads(read_span(fpath, offset, length)
                                 .decode("utf-8", "surrogateescape"))
            except (OSError, ValueError):
                continue
            msg = obj.get("message")
            content = msg.get("content") if isinstance(msg, dict) else None
            if not isinstance(content, list):
                continue
            for block in content:
                if not (isinstance(block, dict)
                        and block.get("type") == "tool_use"
                        and block.get("name") in EDIT_TOOLS):
                    continue
                inp = block.get("input")
                if not isinstance(inp, dict):
                    continue
                target = inp.get("file_path") or inp.get("path")
                if not target:
                    continue
                a = agg.setdefault(target, {
                    "path": target, "edits": 0, "writes": 0,
                    "first_ts": ts, "last_ts": ts, "threads": set(),
                    "last_tool": block["name"]})
                if block["name"] == "Write":
                    a["writes"] += 1
                else:
                    a["edits"] += 1
                a["last_ts"] = ts or a["last_ts"]
                a["last_tool"] = block["name"]
                if prompt_id:
                    a["threads"].add(prompt_id)
        out = []
        for a in agg.values():
            a["threads"] = len(a["threads"])
            a["total"] = a["edits"] + a["writes"]
            out.append(a)
        out.sort(key=lambda x: -x["total"])
        return out
    finally:
        conn.close()


def cmd_file(args) -> int:
    events = file_events(args.db, args.path)
    if not events:
        print(f"no Edit/Write history for {args.path!r} in the archive")
        return 1
    versions = reconstruct(events)
    if args.diff:
        a, b = args.diff
        for line in file_diff(versions, a, b):
            print(line)
        return 0
    if args.show is not None:
        v = versions[args.show]
        if v["content"] is None:
            print(f"v{args.show} not reconstructable: {v['note']}")
            return 1
        print(v["content"])
        return 0
    print(f"{len(versions)} versions of {args.path}:")
    for i, v in enumerate(versions):
        mark = "ok" if v["ok"] else "??"
        size = f"{v['bytes']}B" if v["bytes"] is not None else "—"
        print(f"  v{i:<3} [{mark}] {v['ts'] or '?':<26} {v['tool']:<10}"
              f" {size:>9}  session {str(v['session_id'])[:8]}"
              + (f"  ({v['note']})" if v["note"] else ""))
    print(f"\nshow a version: fable file {args.path} --show N"
          f"\ndiff versions:  fable file {args.path} --diff A B")
    return 0
