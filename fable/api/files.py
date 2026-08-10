"""File time-travel (read-only) — parallel extraction of the nine GET
handlers that used to live inline in fable/serve.py:

    /api/files            /api/filediff        /api/filehist
    /api/filestory        /api/filetimeline    /api/fileversion
    /api/fileversions     /api/ftdiff          /api/sessionfiles

This is a PARITY extraction (see tests/test_api_files_parity.py): every
function here is a verbatim copy of its serve.py counterpart — same name,
same signature, same body. fable/serve.py is untouched and keeps serving
these same nine routes; this module is not yet wired into the router.

Coupling notes (see the extraction report for the full list):
  - `fable.db` (as `fdb`) is a normal project import, not a serve.py
    private helper — imported directly here, same as serve.py does.
  - `fable.filetime` (known_files, file_events, reconstruct, file_diff,
    session_files, EDIT_TOOLS, _canonical_map) is already its own module;
    each handler imports it inline, exactly as in the original.
  - `_FT_FILELIST` / `_compute_file_list` are ALSO called directly by
    serve.py's `serve()` bootstrap (outside these nine handlers, to
    pre-warm the cache before the first request). They are copied here
    rather than imported, so this module keeps its own independent cache;
    serve.py's copy is untouched and remains the one actually wired to
    /api/filetimeline until a switchover decision is made.
"""
import json
import threading

from fable import db as fdb


def api_files(db_path, params):
    from fable.filetime import known_files
    q = (params.get("q") or [""])[0]
    return known_files(db_path, q)


def api_filehist(db_path, params):
    from fable.filetime import file_events, reconstruct
    path = (params.get("path") or [""])[0]
    versions = reconstruct(file_events(db_path, path))
    return {"path": path, "versions": [
        {**{k: v[k] for k in ("uuid", "ts", "tool", "ok", "note",
                              "bytes", "session_id", "prompt_id")},
         "derived": bool(v.get("derived"))}
        for v in versions]}


_FT_KEEP = 16   # most-recent versions kept per file — shared by timeline + diff
_FT_VCACHE = {}  # path -> (nrec, versions[-_FT_KEEP:]). reconstruct reads every
                 # content span from disk (~0.7s/file); cache it so the picker,
                 # story and each diff don't re-read. Keyed by record count so a
                 # newly-indexed edit refreshes it.


def _file_versions(db_path, path):
    """Reconstructed most-recent versions of one file, memoized by record count so
    a diff/story fetch costs disk only on the file's first view, not every time."""
    from fable.filetime import file_events, reconstruct
    conn = fdb.connect(db_path)
    try:
        nrec = conn.execute("SELECT COUNT(*) FROM records").fetchone()[0]
    finally:
        conn.close()
    hit = _FT_VCACHE.get(path)
    if hit and hit[0] == nrec:
        return hit[1]
    vs = reconstruct(file_events(db_path, path))[-_FT_KEEP:]
    _FT_VCACHE[path] = (nrec, vs)
    return vs


def _file_project(path):
    """Project a file belongs to — the segment after the workspace root
    (…/01_Algos/<project>/…), or after the nested-workspace dir
    (…/01_Algos/00/<project>/…). Drives the Time-travel project filter."""
    parts = [p for p in (path or "").split("/") if p]
    for i, seg in enumerate(parts):
        if seg == "01_Algos" and i + 1 < len(parts):
            nxt = parts[i + 1]
            if nxt == "00" and i + 2 < len(parts):
                return parts[i + 2]
            return nxt
    for i, seg in enumerate(parts):       # fallback: a nested 00/<project> anywhere
        if seg == "00" and i + 1 < len(parts):
            return parts[i + 1]
    return parts[-2] if len(parts) >= 2 else "—"


def _file_vers_story(db_path, path):
    """ONE file's version metadata (no content bodies) + story groups (each editing
    thread's card). The heavy part — reconstruct (cached) + card lookups."""
    import datetime as _dt
    today = _dt.date.today()

    def _days(ts):
        try:
            return (today - _dt.date.fromisoformat((ts or "")[:10])).days
        except Exception:
            return 0

    versions = _file_versions(db_path, path)
    vers, groups = [], []
    for i, v in enumerate(versions):
        pid = v.get("prompt_id")
        if groups and groups[-1]["_pid"] == pid:
            groups[-1]["to"] = i
            groups[-1]["edits"] += 1
        else:
            groups.append({"_pid": pid, "from": i, "to": i, "edits": 1,
                           "days": _days(v.get("ts"))})
        vers.append({
            "v": i, "ok": bool(v.get("ok")),
            "derived": bool(v.get("derived")), "tool": v.get("tool"),
            # lane = the editing THREAD (prompt_id), not the session: a file is
            # edited within one marathon session but across many work-episodes,
            # and those are the real branch lanes.
            "sess": ((v.get("prompt_id") or "")[:4]) or "----",
            "pid": v.get("prompt_id"),       # full thread id, for "open the conversation"
            "bytes": v.get("bytes") or 0,
            "ts": (v.get("ts") or "")[:19].replace("T", " "),
            "days": _days(v.get("ts")), "title": "",
            "msg": v.get("note") or ("%s · %s B" % (
                v.get("tool"), v.get("bytes") or 0)),
        })
    conn = fdb.connect(db_path)
    try:
        for g in groups:
            pid = g.pop("_pid")
            g["pid"] = pid          # full thread id for the story card's "open thread"
            g["type"] = g["title"] = g["outcome"] = ""
            g["decisions"], g["tags"] = [], []
            if pid:
                card = conn.execute(
                    "SELECT title, type, outcome, decisions FROM cards "
                    "WHERE prompt_id = ?", (pid,)).fetchone()
                if card:
                    g["title"], g["type"], g["outcome"] = (
                        card[0] or "", card[1] or "", card[2] or "")
                    try:
                        g["decisions"] = json.loads(card[3] or "[]")
                    except (ValueError, TypeError):
                        g["decisions"] = []
                    g["tags"] = ["%s:%s" % (fam, val) for fam, val in conn.execute(
                        "SELECT family, value FROM thread_tags WHERE prompt_id = ? "
                        "ORDER BY family", (pid,))]
            # label each version in this episode with its thread's card title (the "why")
            if g["title"]:
                for k in range(g["from"], g["to"] + 1):
                    vers[k]["msg"] = g["title"]
    finally:
        conn.close()
    return vers, groups


_FT_FILELIST = {"files": [], "ready": False, "computing": False}
# Cached light file list (path/project/edits). edited_files does a full vault scan
# that reads+parses thousands of tool_use spans from disk — slow and GIL-heavy, so
# it must NEVER run inside a request (it would freeze the whole threaded server).
# Built once in a background thread (startup pre-warm + discover loop) and served
# from memory.


def _compute_file_list(db_path):
    """The slow part — ONE full edit-records scan → list of ALL edited files, each
    with its project = dominant editing-SESSION project (the same sessions.project
    source Overview uses, NOT a path guess), and path variants coalesced like
    known_files. Background thread only."""
    import json
    from collections import Counter
    from fable.filetime import EDIT_TOOLS, _canonical_map
    from fable.jsonl import read_span
    try:
        conn = fdb.connect(db_path)
        try:
            sproj = {sid: proj for sid, proj in
                     conn.execute("SELECT session_id, project FROM sessions")}
            rows = conn.execute(
                "SELECT f.session_id, f.path, r.offset, r.length "
                "FROM records r JOIN files f ON f.id = r.file_id "
                "JOIN fts ft ON ft.uuid = r.uuid "
                "WHERE r.block_kinds LIKE '%tool_use%' AND (ft.content LIKE '%Edit%'"
                " OR ft.content LIKE '%Write%' OR ft.content LIKE '%Read%')"
            ).fetchall()
        finally:
            conn.close()
        tools = set(EDIT_TOOLS) | {"Read"}
        counts, pj = {}, {}
        for sid, fpath, offset, length in rows:
            try:
                obj = json.loads(read_span(fpath, offset, length)
                                 .decode("utf-8", "surrogateescape"))
            except (OSError, ValueError):
                continue
            msg = obj.get("message")
            content = msg.get("content") if isinstance(msg, dict) else None
            if not isinstance(content, list):
                continue
            proj = sproj.get(sid)
            for b in content:
                if (isinstance(b, dict) and b.get("type") == "tool_use"
                        and b.get("name") in tools):
                    inp = b.get("input") or {}
                    fp = inp.get("file_path") or inp.get("path")
                    if fp and isinstance(fp, str):
                        counts[fp] = counts.get(fp, 0) + 1
                        if proj:
                            pj.setdefault(fp, Counter())[proj] += 1
        cmap = _canonical_map(list(counts))          # fold path variants onto one key
        mc, mp = {}, {}
        for fp, n in counts.items():
            k = cmap[fp]
            mc[k] = mc.get(k, 0) + n
            if fp in pj:
                mp.setdefault(k, Counter()).update(pj[fp])
        files = []
        for k, n in sorted(mc.items(), key=lambda kv: -kv[1])[:500]:
            pc = mp.get(k)
            proj = pc.most_common(1)[0][0] if pc else _file_project(k)
            files.append({"path": k, "project": proj or "—", "edits": n})
        _FT_FILELIST["files"] = files
        _FT_FILELIST["ready"] = True
    except Exception:
        pass
    finally:
        _FT_FILELIST["computing"] = False
    return _FT_FILELIST["files"]


def api_filetimeline(db_path, params):
    """Light file list for the Time-travel picker, served from the background-built
    cache so a request NEVER runs the slow vault scan. ready=false → the build is
    still in flight (the UI shows a loading state and retries); we kick it off here
    in a background thread if it hasn't started."""
    if not _FT_FILELIST["ready"] and not _FT_FILELIST["computing"]:
        _FT_FILELIST["computing"] = True
        threading.Thread(target=_compute_file_list, args=(db_path,),
                         daemon=True).start()
    return {"files": _FT_FILELIST["files"], "ready": _FT_FILELIST["ready"]}


def api_fileversions(db_path, params):
    """ONE file's version metadata + story (the heavy reconstruct), for the file the
    user opened. Cached by record count, so re-opening it is instant."""
    path = (params.get("path") or [""])[0]
    if not path:
        return {"path": "", "vers": [], "story": []}
    try:
        vers, story = _file_vers_story(db_path, path)
    except Exception:
        vers, story = [], []
    return {"path": path, "vers": vers, "story": story}


def api_ftdiff(db_path, params):
    """Time-travel diff: line diff between two reconstructed versions (a,b index
    into the SAME most-recent slice api_filetimeline uses), pre-collapsed into the
    redesign's lcsDiff row shape ({op:eq/del/ins, a,b,al,bl} + {gap:N}) so its
    diff panel renders unchanged. Only changed lines + small context travel, so
    even a 200 KB file diffs in a few KB. (Distinct from api_filediff/2, which
    serve the old dashboard's Files tab in their own shapes.)"""
    import difflib
    path = (params.get("path") or [""])[0]
    try:
        versions = _file_versions(db_path, path)
    except Exception:
        versions = []

    def lines_at(k):
        if 0 <= k < len(versions):
            c = versions[k].get("content")
            return c.split("\n") if c is not None else []
        return []

    a = int((params.get("a") or ["0"])[0])
    b = int((params.get("b") or ["0"])[0])
    la, lb = lines_at(a), lines_at(b)
    raw = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(
            None, la, lb, autojunk=False).get_opcodes():
        if tag == "equal":
            for k in range(i2 - i1):
                raw.append({"op": "eq", "a": la[i1 + k], "b": lb[j1 + k],
                            "al": i1 + k + 1, "bl": j1 + k + 1})
        else:
            for k in range(i1, i2):
                raw.append({"op": "del", "a": la[k], "b": None,
                            "al": k + 1, "bl": None})
            for k in range(j1, j2):
                raw.append({"op": "ins", "a": None, "b": lb[k],
                            "al": None, "bl": k + 1})
    n_add = sum(1 for r in raw if r["op"] == "ins")
    n_del = sum(1 for r in raw if r["op"] == "del")
    rows, run = [], []                         # collapse long equal runs (3+gap+3)

    def flush():
        if len(run) > 8:
            rows.extend(run[:3])
            rows.append({"gap": len(run) - 6})
            rows.extend(run[-3:])
        else:
            rows.extend(run)
        run.clear()

    for r in raw:
        if r["op"] == "eq":
            run.append(r)
        else:
            flush()
            rows.append(r)
    flush()
    return {"path": path, "a": a, "b": b, "rows": rows,
            "nAdd": n_add, "nDel": n_del}


def api_filestory(db_path, params):
    """File evolution correlated with the reasoning behind each change: the
    file's versions grouped by the thread that produced them, each annotated
    with that thread's card (decision / outcome) and tags — what changed, why."""
    from fable.filetime import file_events, reconstruct
    path = (params.get("path") or [""])[0]
    versions = reconstruct(file_events(db_path, path))
    groups = []
    for i, v in enumerate(versions):
        pid = v.get("prompt_id")
        if groups and groups[-1]["prompt_id"] == pid:
            groups[-1]["to"] = i
            groups[-1]["edits"] += 1
            groups[-1]["bytes"] = v.get("bytes")
        else:
            groups.append({"prompt_id": pid, "from": i, "to": i, "edits": 1,
                           "ts": v.get("ts"), "bytes": v.get("bytes"),
                           "tool": v.get("tool"),
                           "session_id": v.get("session_id")})
    conn = fdb.connect(db_path)
    try:
        for g in groups:
            pid = g["prompt_id"]
            if not pid:
                continue
            card = conn.execute(
                "SELECT title, type, outcome, decisions FROM cards "
                "WHERE prompt_id = ?", (pid,)).fetchone()
            if card:
                try:
                    g["decisions"] = json.loads(card[3] or "[]")
                except (ValueError, TypeError):
                    g["decisions"] = []
                g["title"], g["type"], g["outcome"] = card[0], card[1], card[2]
                g["tags"] = ["%s:%s" % (f, val) for f, val in conn.execute(
                    "SELECT family, value FROM thread_tags WHERE prompt_id = ? "
                    "ORDER BY family", (pid,))]
    finally:
        conn.close()
    return {"path": path, "groups": groups}


def api_filediff(db_path, params):
    from fable.filetime import file_events, reconstruct, file_diff
    path = (params.get("path") or [""])[0]
    a = int((params.get("a") or ["0"])[0])
    b = int((params.get("b") or ["0"])[0])
    versions = reconstruct(file_events(db_path, path))
    return {"path": path, "a": a, "b": b,
            "diff": file_diff(versions, a, b)}


def api_fileversion(db_path, params):
    from fable.filetime import file_events, reconstruct
    path = (params.get("path") or [""])[0]
    i = int((params.get("i") or ["0"])[0])
    versions = reconstruct(file_events(db_path, path))
    v = versions[i]
    return {"i": i, "content": v["content"], "ok": v["ok"],
            "note": v["note"], "ts": v["ts"], "tool": v["tool"]}


def api_sessionfiles(db_path, params):
    from fable.filetime import session_files
    session = (params.get("session") or [""])[0]
    return session_files(db_path, session)


def api_filediff2(db_path, params):
    """Side-by-side diff rows (difflib opcodes) for the Files tab."""
    from fable.filetime import file_events, reconstruct
    import difflib
    one = lambda k: (params.get(k) or [None])[0]
    path, a, b = one("path"), int(one("a") or 0), int(one("b") or 0)
    versions = reconstruct(file_events(db_path, path))
    va, vb = versions[a], versions[b]
    if va["content"] is None or vb["content"] is None:
        raise ValueError("one of the selected versions is not "
                         "reconstructable")
    A, B = va["content"].splitlines(), vb["content"].splitlines()
    rows = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(
            None, A, B, autojunk=False).get_opcodes():
        if tag == "equal":
            for k in range(i2 - i1):
                rows.append({"op": "eq", "al": i1 + k + 1, "a": A[i1 + k],
                             "bl": j1 + k + 1, "b": B[j1 + k]})
        else:
            la, lb = i2 - i1, j2 - j1
            for k in range(max(la, lb)):
                rows.append({
                    "op": tag,
                    "al": i1 + k + 1 if k < la else None,
                    "a": A[i1 + k] if k < la else None,
                    "bl": j1 + k + 1 if k < lb else None,
                    "b": B[j1 + k] if k < lb else None})
        if len(rows) > 8000:
            rows.append({"op": "eq", "al": None, "a": "… diff truncated …",
                         "bl": None, "b": "… diff truncated …"})
            break
    return {"rows": rows,
            "a": {"i": a, "ts": va["ts"], "tool": va["tool"]},
            "b": {"i": b, "ts": vb["ts"], "tool": vb["tool"]}}
