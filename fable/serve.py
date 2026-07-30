"""fable serve — read-only dashboard over the Map.

Stdlib http.server + one self-contained HTML page. Every endpoint is a
read; the dashboard can never mutate the index or the vault.
"""
import json
import os
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

from fable import db as fdb
from fable.recall import CHARS_PER_TOKEN

DASHBOARD = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         "dashboard.html")
UI_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ui")
UI_ENTRY = "Fable Recall Modular.dc.html"


def _rows(conn, sql, args=()):
    cur = conn.execute(sql, args)
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


# Short-TTL memo for the COUNT(*)-heavy read endpoints (stats / projects /
# dashboard). These sweep million-row tables - COUNT(terms) ~1.4s and
# COUNT(fts) ~0.55s cold, and api_projects scans every record for the dominant
# model per session (~0.9-1.4s) - yet the dashboard polls them repeatedly.
# Same idea as _BENCH_CACHE below: hand back the memoised dict until it ages
# out. Params-dependent endpoints key on their inputs so a filtered view never
# serves another's data; the returned object is the SAME shape as an uncached
# call (a cache miss still computes it fresh), so no JSON response shape changes.
_COUNT_TTL = 20.0                      # seconds; a read-only dashboard tolerates
_STATS_CACHE = {}                      # () -> (t, data)
_PROJECTS_CACHE = {}                   # days -> (t, data)
_DASHBOARD_CACHE = {}                  # (project, session) -> (t, data)
_GRAPH_CACHE = {"key": None, "data": None}   # params+freshness -> payload


def _cache_get(store, key, now):
    hit = store.get(key)
    if hit and now - hit[0] < _COUNT_TTL:
        return hit[1]
    return None


def _cache_put(store, key, now, data):
    if len(store) > 64:                # bound growth from unusual param combos
        store.clear()
    store[key] = (now, data)
    return data


def api_stats(db_path, params):
    import time as _t
    now = _t.time()
    cached = _cache_get(_STATS_CACHE, (), now)
    if cached is not None:
        return cached
    conn = fdb.connect(db_path)
    try:
        out = {}
        for key, sql in [
            ("records", "SELECT COUNT(*) FROM records"),
            ("copies", "SELECT COUNT(*) FROM copies"),
            ("threads", "SELECT COUNT(*) FROM threads"),
            ("sessions", "SELECT COUNT(*) FROM sessions"),
            ("cards", "SELECT COUNT(*) FROM cards"),
            ("terms", "SELECT COUNT(*) FROM terms"),
            ("files", "SELECT COUNT(*) FROM files"),
            ("citations", "SELECT COUNT(*) FROM citations"),
        ]:
            out[key] = conn.execute(sql).fetchone()[0]
        out["db_bytes"] = (os.path.getsize(db_path)
                           if os.path.exists(db_path) else 0)
        out["vault_bytes"] = conn.execute(
            "SELECT COALESCE(SUM(size),0) FROM files").fetchone()[0]
        out["card_types"] = dict(conn.execute(
            "SELECT type, COUNT(*) FROM cards GROUP BY type").fetchall())
        from fable.cards import FREE_ROTATION
        fm = (FREE_ROTATION or [""])[0].split("/")[-1].replace(":free", "")
        out["free_model"] = (fm + " (free rotation)") if fm else "free rotation"
        return _cache_put(_STATS_CACHE, (), now, out)
    finally:
        conn.close()


def _project_activity(conn, sess_proj, days=7):
    """Per-project recent ingestion activity for the live-ingestion figure: counts
    card_attempts (carding / re-carding) and freshly-created cards in the last
    `days`, keyed to the resolved work-project via threads.session_id. A project
    is 'active' if anything carded for it recently."""
    import datetime as _dt
    cutoff = (_dt.datetime.utcnow() - _dt.timedelta(days=days)).strftime("%Y-%m-%d")
    p2s = dict(conn.execute("SELECT prompt_id, session_id FROM threads"))
    out = {}

    def bump(pid, ts, key):
        proj = sess_proj.get(p2s.get(pid))
        if not proj:
            return
        d = out.setdefault(proj, {"attempts": 0, "cards": 0, "last": ""})
        d[key] += 1
        if ts and ts > d["last"]:
            d["last"] = ts

    for pid, ts in conn.execute(
            "SELECT prompt_id, ts FROM card_attempts WHERE ts >= ?", (cutoff,)):
        bump(pid, ts, "attempts")
    for pid, ca in conn.execute(
            "SELECT prompt_id, created_at FROM cards WHERE created_at >= ?",
            (cutoff,)):
        bump(pid, ca, "cards")
    return out


def api_projects(db_path, params):
    import time as _t
    now = _t.time()
    days = int((params.get("days") or [7])[0] or 7)
    cached = _cache_get(_PROJECTS_CACHE, days, now)
    if cached is not None:
        return cached
    conn = fdb.connect(db_path)
    try:
        sessions = _rows(conn, """
            SELECT s.session_id, s.project, s.title, s.live_path,
                   COALESCE(s.pinned,0) AS pinned, s.tags,
                   COUNT(t.prompt_id) AS threads,
                   COALESCE(SUM(t.est_tokens),0) AS est_tokens,
                   MAX(t.last_ts) AS last_ts
            FROM sessions s LEFT JOIN threads t ON t.session_id = s.session_id
            GROUP BY s.session_id
            ORDER BY s.project, pinned DESC, last_ts DESC""")
        # dominant model per session — one grouped pass, pick the max in python
        dom = {}
        for sid, model, c in conn.execute(
                "SELECT session_id, model, COUNT(*) FROM records "
                "WHERE model IS NOT NULL GROUP BY session_id, model"):
            if sid not in dom or c > dom[sid][1]:
                dom[sid] = (model, c)
        # TRUE work-project (file-root derived; task #61) over the cwd label, so a
        # session launched from one folder but editing another project's files lands
        # in the right bucket. work_projects omits file-less sessions → fall back to
        # the cwd label. The original cwd label is preserved as cwd_project.
        from fable import tasktime
        wp = tasktime.work_projects(db_path, conn)
        # noise filter shared with the tasktime ledger (resolve_project) so the
        # Overview and Tasks pages bucket projects identically — one source of truth.
        projects = {}
        for s in sessions:
            s["model"] = dom.get(s["session_id"], (None,))[0]
            cwd = s["project"]
            s["cwd_project"] = cwd
            proj = tasktime.resolve_project(wp.get(s["session_id"]), cwd)
            s["project"] = proj
            projects.setdefault(proj, []).append(s)
            # task #61 buckets by TRUE work-project (files edited), so a session
            # launched in one folder but editing another's files vanishes from its
            # cwd bucket — surprising the user who looks where they launched it.
            # Also surface it under its cwd project (marked visiting) so it's
            # findable both ways; primary bucket stays the work-project.
            if cwd and cwd != proj:
                visitor = dict(s)
                visitor["project"] = cwd
                visitor["visiting"] = True
                projects.setdefault(cwd, []).append(visitor)
        # tag each work-project with recent ingestion activity so the live figure
        # can show only ACTIVE projects (recent carding / re-carding / indexing).
        sess_proj = {s["session_id"]: s["project"] for s in sessions}
        days = int((params.get("days") or [7])[0] or 7)
        act = _project_activity(conn, sess_proj, days)
        out = []
        for p, ss in sorted(projects.items()):
            a = act.get(p) or {}
            out.append({"project": p, "sessions": ss,
                        "active": bool(a.get("attempts") or a.get("cards")),
                        "proc": ("live" if a.get("cards")
                                 else "recard" if a.get("attempts") else None),
                        "recent_attempts": a.get("attempts", 0),
                        "recent_cards": a.get("cards", 0),
                        "last_activity": a.get("last")})
        return _cache_put(_PROJECTS_CACHE, days, now, out)
    finally:
        conn.close()


def api_search(db_path, params):
    from fable.recall import search
    one = lambda k: (params.get(k) or [None])[0]
    # since/until were supported by search() but never forwarded here, so a
    # date-scoped recall was impossible over HTTP — which is why the dashboard's
    # "click a day to recall" fell back to a text filter and matched nothing.
    return search(db_path, one("q") or "",
                  operative=one("op"), target=one("target"),
                  limit=int(one("n") or 25),
                  sort=one("sort") or "relevance",
                  kind=one("kind"), model=one("model"),
                  project=one("project"), session=one("session"),
                  tag=one("tag"), since=one("since"), until=one("until"))


def api_threads(db_path, params):
    session = (params.get("session") or [None])[0]
    conn = fdb.connect(db_path)
    try:
        rows = _rows(conn, """
            SELECT t.prompt_id, t.first_ts, t.last_ts, t.turn_count,
                   t.est_tokens, t.sidechain_turns, t.models,
                   c.title, c.type, c.outcome, c.summary
            FROM threads t LEFT JOIN cards c ON c.prompt_id = t.prompt_id
            WHERE t.session_id = ?
            ORDER BY t.first_ts""", (session,))
        # grade each carded thread from generation health (clean=A, retries drop it)
        att = {}
        for pid, n, ok in conn.execute(
                "SELECT prompt_id, COUNT(*), COALESCE(SUM(ok),0) "
                "FROM card_attempts WHERE prompt_id IS NOT NULL "
                "GROUP BY prompt_id"):
            att[pid] = (n, ok)
        for r in rows:
            if r.get("title"):
                n, ok = att.get(r["prompt_id"], (1, 1))
                fails = max(0, n - ok)
                r["grade"] = ("A" if fails == 0 else "B" if fails == 1
                              else "C" if fails == 2 else "D")
        return rows
    finally:
        conn.close()


def api_facets(db_path, params):
    """Distinct values for the filter dropdowns, optionally project-scoped."""
    project = (params.get("project") or [None])[0]
    conn = fdb.connect(db_path)
    try:
        scope_sql, scope_args = "", []
        if project:
            scope_sql = (" AND session_id IN (SELECT session_id FROM "
                         "sessions WHERE project LIKE ?)")
            scope_args = [f"%{project}%"]
        models = set()
        for (csv,) in conn.execute(
                "SELECT DISTINCT models FROM threads WHERE models IS NOT "
                "NULL" + scope_sql, scope_args):
            models.update(m.strip() for m in csv.split(",") if m.strip())
        projects = [r[0] for r in conn.execute(
            "SELECT DISTINCT project FROM sessions WHERE project IS NOT NULL "
            "ORDER BY project")]
        op_sql = ("SELECT term FROM terms WHERE kind='operative' ")
        if project:
            op_sql += ("AND prompt_id IN (SELECT prompt_id FROM threads "
                       "WHERE 1=1" + scope_sql + ") ")
        op_sql += "GROUP BY term ORDER BY SUM(count) DESC LIMIT 30"
        operatives = [r[0] for r in conn.execute(op_sql, scope_args)]
        tag_sql = "SELECT family, value FROM thread_tags WHERE 1=1 "
        if project:
            tag_sql += ("AND prompt_id IN (SELECT prompt_id FROM threads "
                        "WHERE 1=1" + scope_sql + ") ")
        tag_sql += "GROUP BY family, value ORDER BY COUNT(*) DESC LIMIT 60"
        tags = [f"{f}:{v}" for f, v in conn.execute(tag_sql, scope_args)]
        return {"models": sorted(models), "projects": projects,
                "operatives": operatives, "tags": tags}
    finally:
        conn.close()


def api_tags(db_path, params):
    """Tag analytics over thread_tags — all LIVE queries, no warehouse:
    value distribution per family, cross-family co-occurrence (semantic
    clusters), tag x outcome, and tag x project."""
    SEM = ("topic", "technology", "pattern", "intent", "context", "entity")
    conn = fdb.connect(db_path)
    try:
        # 1) value distribution per family (top 40 each) + true per-family totals
        #    so the UI can show "top 40 of N" honestly instead of a silent cap.
        by_family = {}
        family_totals = {}
        for fam, val, n in conn.execute(
                "SELECT family, value, COUNT(DISTINCT prompt_id) n "
                "FROM thread_tags GROUP BY family, value "
                "ORDER BY family, n DESC"):
            family_totals[fam] = family_totals.get(fam, 0) + 1
            row = by_family.setdefault(fam, [])
            if len(row) < 40:
                row.append({"value": val, "n": n})
        # 2) cross-family co-occurrence among SEMANTIC families (clusters)
        ph = ",".join("?" * len(SEM))
        cooccur = [{"a": a, "b": b, "n": n} for a, b, n in conn.execute(
            "SELECT a.family||':'||a.value, b.family||':'||b.value, COUNT(*) n "
            "FROM thread_tags a JOIN thread_tags b "
            "ON a.prompt_id=b.prompt_id AND a.family<b.family "
            f"WHERE a.family IN ({ph}) AND b.family IN ({ph}) "
            "GROUP BY 1,2 HAVING n>=2 ORDER BY n DESC LIMIT 40",
            list(SEM) + list(SEM))]
        # 3) tag x outcome — a work tag co-occurring with the outcome tag
        outc = {}
        for tag, oc, n in conn.execute(
                "SELECT t.family||':'||t.value, o.value, COUNT(*) n "
                "FROM thread_tags t JOIN thread_tags o "
                "ON o.prompt_id=t.prompt_id AND o.family='outcome' "
                "WHERE t.family IN ('topic','technology','pattern','activity') "
                "GROUP BY 1,2"):
            d = outc.setdefault(tag, {"_total": 0})
            d[oc] = n
            d["_total"] += n
        outcome = sorted(({"tag": k, **v} for k, v in outc.items()),
                         key=lambda r: -r["_total"])[:20]
        # 4) tag x project — top topic/technology per project
        proj = {}
        for pj, tag, n in conn.execute(
                "SELECT s.project, t.family||':'||t.value, "
                "COUNT(DISTINCT t.prompt_id) n FROM thread_tags t "
                "JOIN threads th ON th.prompt_id=t.prompt_id "
                "JOIN sessions s ON s.session_id=th.session_id "
                "WHERE t.family IN ('topic','technology') "
                "AND s.project IS NOT NULL GROUP BY s.project, 2 "
                "ORDER BY s.project, n DESC"):
            row = proj.setdefault(pj, [])
            if len(row) < 8:
                row.append({"tag": tag, "n": n})
        total = conn.execute(
            "SELECT COUNT(DISTINCT prompt_id) FROM thread_tags").fetchone()[0]
        return {"tagged_threads": total, "by_family": by_family,
                "family_totals": family_totals,
                "cooccur": cooccur, "outcome": outcome, "by_project": proj}
    finally:
        conn.close()


def api_tags_proposed(db_path, params):
    """Invented values (every family except the sacred domain) not yet in the
    known vocab — the triage queue."""
    from fable import taxonomy as tax
    t = tax.load_taxonomy()
    known = {}
    for grp in ("controlled", "semantic"):
        for f, vals in (t.get(grp) or {}).items():
            known[f] = set(vals or [])
    bl = {tuple(x) for x in (t.get("blacklist") or [])}
    conn = fdb.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT family, value, COUNT(DISTINCT prompt_id) n FROM thread_tags"
            " WHERE family != 'domain' GROUP BY family, value ORDER BY n DESC"
        ).fetchall()
        # controlled-family coined values held in the triage sink (these are
        # the post-recanonicalize proposals; thread_tags itself is now clean)
        sink = conn.execute(
            "SELECT family, value, COUNT(DISTINCT prompt_id) n FROM tag_proposals"
            " WHERE status='proposed' GROUP BY family, value ORDER BY n DESC"
        ).fetchall()
    finally:
        conn.close()
    out = [{"family": f, "value": v, "threads": n, "sink": True}
           for f, v, n in sink if (f, v) not in bl]
    out += [{"family": f, "value": v, "threads": n} for f, v, n in rows
            if v not in known.get(f, set()) and (f, v) not in bl]
    return {"proposed": out[:300], "total": len(out)}


def post_tags_promote(db_path, body):
    from fable import taxonomy as tax
    fam, val = body["family"], body["value"]
    tax.promote(fam, val)                     # joins the enum / seed list
    moved = tax.drain_proposal(db_path, fam, val, canonical=val)  # sink → tags
    return {"ok": True, "promoted": f"{fam}:{val}", "applied": moved}


def post_tags_snap(db_path, body):
    """Snap a proposal onto an existing enum value (target), or drop it
    (target='__drop__'): records the synonym and applies it to the data."""
    from fable import taxonomy as tax
    fam, val, target = body["family"], body["value"], body["target"]
    tax.add_synonym(fam, val, target)
    canon = None if target == "__drop__" else target
    moved = tax.drain_proposal(db_path, fam, val, canonical=canon)
    return {"ok": True, "snapped": f"{fam}:{val}→{target}", "applied": moved}


def post_tags_blacklist(db_path, body):
    from fable import taxonomy as tax
    fam, val = body["family"], body["value"]
    tax.blacklist_value(fam, val)
    tax.drain_proposal(db_path, fam, val, canonical=None)  # clear the sink
    conn = fdb.connect(db_path)               # drop existing rows immediately
    try:
        conn.execute("DELETE FROM thread_tags WHERE family=? AND value=?",
                     (fam, val))
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "blacklisted": f"{fam}:{val}"}


def post_tags_autopromote(db_path, body):
    """Auto-triage: promote every proposed value seen in >= threshold threads."""
    from fable import taxonomy as tax
    threshold = int(body.get("threshold", 10) or 10)
    promoted = []
    for p in api_tags_proposed(db_path, {}).get("proposed", []):
        if p["threads"] >= threshold:
            tax.promote(p["family"], p["value"])
            promoted.append(f"{p['family']}:{p['value']}")
    return {"ok": True, "count": len(promoted), "promoted": promoted}


# ── carder gate triage: suspicious entries the quality gate dropped ──────────
_DROP_FIELDS = {"lessons", "gotchas", "directives", "decisions", "cues",
                "salient_entities"}


def api_card_drops(db_path, params):
    """Gate-dropped entries awaiting human triage — the suspicious lessons/cues/
    entities the quality gate removed. Grouped by (field,value) with a thread
    count so a human can CONFIRM the drop or KEEP it (gate false positive →
    restored to the cards). This is the audit trail for gate precision."""
    conn = fdb.connect(db_path)
    try:
        has = conn.execute("SELECT name FROM sqlite_master WHERE type='table'"
                           " AND name='card_drops'").fetchone()
        rows = conn.execute(
            "SELECT field, value, reason, COUNT(DISTINCT prompt_id) n,"
            " GROUP_CONCAT(DISTINCT prompt_id) pids FROM card_drops"
            " WHERE status='pending' GROUP BY field, value"
            " ORDER BY n DESC, field LIMIT 500").fetchall() if has else []
    finally:
        conn.close()
    drops = [{"field": f, "value": v, "reason": r, "threads": n,
              "prompt_ids": (pids or "").split(",")[:50]}
             for f, v, r, n, pids in rows]
    by_field = {}
    for d in drops:
        by_field[d["field"]] = by_field.get(d["field"], 0) + 1
    return {"drops": drops, "by_field": by_field, "total": len(drops)}


def post_card_drops_triage(db_path, body):
    """Triage a gate-dropped (field,value). action='keep' → restore it to every
    card it was dropped from (the gate was wrong); action='confirm' → uphold the
    drop. Applies across all still-pending threads for that (field,value)."""
    field = (body.get("field") or "").strip()
    value = body.get("value")
    action = body.get("action", "confirm")
    if field not in _DROP_FIELDS:           # whitelist — field is interpolated
        return {"ok": False, "error": "unknown field"}
    conn = fdb.connect(db_path)
    restored = 0
    try:
        pend = conn.execute(
            "SELECT DISTINCT prompt_id FROM card_drops WHERE field=? AND value=?"
            " AND status='pending'", (field, value)).fetchall()
        if action == "keep":
            for (pid,) in pend:
                row = conn.execute(
                    f"SELECT {field} FROM cards WHERE prompt_id=?",
                    (pid,)).fetchone()
                if not row:
                    continue
                try:
                    arr = json.loads(row[0] or "[]")
                except (ValueError, TypeError):
                    arr = []
                if value not in arr:
                    arr.append(value)
                    conn.execute(f"UPDATE cards SET {field}=? WHERE prompt_id=?",
                                 (json.dumps(arr), pid))
                    restored += 1
            conn.execute("UPDATE card_drops SET status='kept' WHERE field=? AND"
                         " value=? AND status='pending'", (field, value))
        else:
            conn.execute("UPDATE card_drops SET status='confirmed' WHERE field=?"
                         " AND value=? AND status='pending'", (field, value))
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "action": action, "field": field, "restored": restored}


def _session_cwd(db_path, session_id):
    """The real cwd of a session, read from its transcript records."""
    live = _live_path(db_path, session_id)
    with open(live) as f:
        for i, line in enumerate(f):
            if i > 50:
                break
            try:
                cwd = json.loads(line).get("cwd")
                if cwd:
                    return cwd
            except json.JSONDecodeError:
                continue
    raise KeyError(f"no cwd found in session {session_id}")


def post_compose(db_path, body):
    from fable.compose import compose
    cwd = body.get("cwd")
    if not cwd and body.get("session"):
        cwd = _session_cwd(db_path, body["session"])
    if not cwd:
        raise ValueError("compose needs a cwd or an anchor session")
    return compose(db_path, body["threads"], body.get("title") or "workspace",
                   cwd=cwd, strip_thinking=bool(body.get("strip_thinking")))


def post_session_meta(db_path, body):
    """Pin/tag a session from the sidebar."""
    conn = fdb.connect(db_path)
    try:
        if "pinned" in body:
            conn.execute("UPDATE sessions SET pinned = ? WHERE session_id = ?",
                         (1 if body["pinned"] else 0, body["session_id"]))
        if "tags" in body:
            conn.execute("UPDATE sessions SET tags = ? WHERE session_id = ?",
                         (body["tags"], body["session_id"]))
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()


def api_thread(db_path, params):
    from fable.recall import render_thread
    prompt_id = (params.get("id") or [""])[0]
    budget = int((params.get("budget") or ["8000"])[0])
    raw = (params.get("raw") or ["0"])[0] == "1"
    text = render_thread(db_path, prompt_id, budget=budget, raw=raw)
    conn = fdb.connect(db_path)
    try:
        card = _rows(conn, "SELECT * FROM cards WHERE prompt_id = ?",
                     (prompt_id,))
    finally:
        conn.close()
    return {"prompt_id": prompt_id, "text": text,
            "card": card[0] if card else None}


def api_generations(db_path, params):
    """Per-record copy history across vault generations for one thread."""
    prompt_id = (params.get("id") or [""])[0]
    conn = fdb.connect(db_path)
    try:
        recs = _rows(conn, """
            SELECT r.uuid, r.type, r.role, r.ts, r.length AS best_length
            FROM records r WHERE r.prompt_id = ?
            ORDER BY r.ts_epoch, r.lineno""", (prompt_id,))
        for r in recs:
            r["copies"] = _rows(conn, """
                SELECT c.file_id, f.label, f.generation, c.length
                FROM copies c JOIN files f ON f.id = c.file_id
                WHERE c.uuid = ? ORDER BY f.generation""", (r["uuid"],))
        gens = _rows(conn, """
            SELECT f.id AS file_id, f.label, f.generation, f.immutable,
                   COUNT(c.uuid) AS records, SUM(c.length) AS bytes
            FROM files f JOIN copies c ON c.file_id = f.id
            WHERE c.uuid IN (SELECT uuid FROM records WHERE prompt_id = ?)
            GROUP BY f.id ORDER BY f.generation""", (prompt_id,))
        return {"records": recs, "generations": gens}
    finally:
        conn.close()


def api_diff(db_path, params):
    """Unified diff of one record between two files (generations)."""
    import difflib
    from fable.jsonl import read_span
    uuid = (params.get("uuid") or [""])[0]
    fa = int((params.get("a") or ["0"])[0])
    fb = int((params.get("b") or ["0"])[0])
    conn = fdb.connect(db_path)
    try:
        def fetch(fid):
            row = conn.execute(
                "SELECT f.path, f.label, c.offset, c.length FROM copies c "
                "JOIN files f ON f.id = c.file_id "
                "WHERE c.uuid = ? AND c.file_id = ?", (uuid, fid)).fetchone()
            if not row:
                raise KeyError(f"no copy of {uuid} in file {fid}")
            obj = json.loads(read_span(row[0], row[2], row[3])
                             .decode("utf-8", "surrogateescape"))
            pretty = json.dumps(obj, indent=1, sort_keys=True,
                                ensure_ascii=False)
            return row[1], pretty.splitlines()
        label_a, lines_a = fetch(fa)
        label_b, lines_b = fetch(fb)
    finally:
        conn.close()
    diff = list(difflib.unified_diff(lines_a, lines_b,
                                     fromfile=label_a, tofile=label_b,
                                     lineterm="", n=2))
    return {"uuid": uuid, "a": label_a, "b": label_b,
            "identical": not diff, "diff": diff[:2000]}


def api_graph(db_path, params):
    """Memory graph v3 — typed/directed/weighted over gnodes/edges, the SAME
    structure the agent queries (fable_neighbors / blast_radius). Readable by
    construction, not a hairball: a node-type lens (default = the provenance
    skeleton so entity nodes don\'t swamp it), an optional 2-hop ego center, an
    edge-level lens, a degree cap, isolated nodes dropped. Params: center,
    types(csv), levels(csv), cap."""
    def _p(k, d=None):
        v = params.get(k)
        return v[0] if v else d
    center = _p("center")
    cap = max(20, min(int(_p("cap", "220") or 220), 600))
    types = _p("types", "thread,file,decision,project")
    type_set = {t.strip() for t in (types or "").split(",") if t.strip()}
    # default to the HIERARCHY (down/up = thread→file/decision/project tree); the
    # peer file↔file co_change mesh is the density driver, so it's off unless
    # explicitly requested (levels=peer) — keeps the default a readable tree.
    level_set = {l.strip() for l in (_p("levels", "down,up") or "").split(",")
                 if l.strip()}
    conn = fdb.connect(db_path)
    try:
        from fable import graph as G
        G.ensure_schema(conn)
        # CACHE, keyed on the params AND a freshness signal. api_graph
        # full-scans BOTH tables on every request - 47,334 gnodes + 95,098
        # edges into Python - and then caps the answer to 220 nodes. Indexes
        # cannot help a full scan. Measured on the real index: 58s on the first
        # request after a restart (cold pages against a 1.6 GB file), 12.9s on
        # the second, 1.8s warm. It is fetched during boot hydrate, so that
        # cold hit IS the slow page load, and every serve restart resets it.
        #
        # Keyed on MAX(rowid) of edges + gnodes count rather than a timer: the
        # graph is rebuilt by build_edges every ~5 minutes, and a TTL would
        # either serve a stale graph after a rebuild or expire when nothing had
        # changed. Same reasoning as the terms fingerprint.
        try:
            fresh = conn.execute(
                "SELECT (SELECT MAX(rowid) FROM edges),"
                " (SELECT COUNT(*) FROM gnodes)").fetchone()
        except Exception:
            fresh = None
        gkey = (center, cap, tuple(sorted(type_set)),
                tuple(sorted(level_set)), fresh)
        hit = _GRAPH_CACHE.get("key")
        if fresh is not None and hit == gkey:
            return _GRAPH_CACHE["data"]
        # The full scan needs ONE column: type, for the node lens. label and
        # ref are only ever read for the ~220 nodes that survive the cap, so
        # they are fetched afterwards by id instead of materialising 47k
        # four-tuples per cold call.
        ntype = dict(conn.execute("SELECT id, type FROM gnodes"))

        def keep_type(nid):
            return (not type_set) or ntype.get(nid, "") in type_set

        eq, ea = "SELECT src, dst, rel, level, weight FROM edges", []
        if level_set:
            eq += " WHERE level IN (%s)" % ",".join("?" * len(level_set))
            ea = list(level_set)
        all_edges = list(conn.execute(eq, ea))   # NOT type-filtered yet — the
        # type lens is applied to NODES after scoping (below), so a single-type
        # view (e.g. files only) still shows that type's nodes instead of going
        # blank for lack of same-type edges.

        # SCOPE the graph: a center node (ego), OR all threads in a session /
        # work-project — so one view never leaks in unrelated projects.
        seeds = set()
        if center:
            res = G._resolve_node(conn, center)
            if res:
                seeds = {res[0]}
        else:
            session = _p("session")
            project = _p("project")
            if session:
                seeds = {f"thread:{r[0]}" for r in conn.execute(
                    "SELECT prompt_id FROM threads WHERE session_id=?",
                    (session,))}
            elif project:
                try:
                    from fable import tasktime
                    wp = tasktime.work_projects(db_path, conn)
                except Exception:
                    wp = {}
                cwdp = dict(conn.execute(
                    "SELECT session_id, project FROM sessions"))
                pl = project.lower()
                for pid, sid in conn.execute(
                        "SELECT prompt_id, session_id FROM threads"):
                    p = wp.get(sid) or cwdp.get(sid) or ""
                    if pl in p.lower():
                        seeds.add(f"thread:{pid}")
        # universe = the in-scope node set, computed over the FULL edge set so
        # the type lens can't starve the scope. Scoped → seeds + 2-hop ego;
        # unscoped (all sessions) → every endpoint at the chosen levels.
        if seeds:
            adj = {}
            for s, d, *_ in all_edges:
                adj.setdefault(s, set()).add(d)
                adj.setdefault(d, set()).add(s)
            seen, frontier = set(seeds), list(seeds)
            for _ in range(2):
                nxt = []
                for n in frontier:
                    for m in adj.get(n, ()):
                        if m not in seen:
                            seen.add(m)
                            nxt.append(m)
                frontier = nxt
            universe = seen
        else:
            universe = set()
            for s, d, *_ in all_edges:
                universe.add(s)
                universe.add(d)

        # TYPE lens on NODES (not edges): isolated nodes of a selected type are
        # KEPT, so toggling one type shows that type's nodes rather than nothing.
        shown = {nid for nid in universe if keep_type(nid)}
        disp_edges = [e for e in all_edges if e[0] in shown and e[1] in shown]
        deg, gdeg = {}, {}
        for s, d, *_ in all_edges:                   # global degree = importance
            gdeg[s] = gdeg.get(s, 0) + 1
            gdeg[d] = gdeg.get(d, 0) + 1
        for s, d, *_ in disp_edges:                  # in-view degree
            deg[s] = deg.get(s, 0) + 1
            deg[d] = deg.get(d, 0) + 1
        # rank by in-view degree, then overall importance — a capped single-type
        # view surfaces the nodes that matter, connected or isolated.
        # The tie-break is part of the CONTRACT, not a detail. `shown` is a
        # set, so `sorted` on (-deg, -gdeg) alone leaves equal-degree nodes in
        # set-iteration order - which depends on string hash randomisation and
        # therefore on the PROCESS. Measured on the real index: seeds 1 and 2
        # returned 301 links, seed 3 returned 305 and a different node set.
        # Same database, same params, different graph, and the cache key cannot
        # see the difference. Sorting by id last makes the answer a function of
        # the data alone.
        ranked = sorted(shown, key=lambda n: (-deg.get(n, 0), -gdeg.get(n, 0), n))
        keep = set(ranked[:cap])
        links = [{"source": s, "target": d, "kind": rel, "level": lv,
                  "weight": round(w, 1)}
                 for s, d, rel, lv, w in disp_edges if s in keep and d in keep]
        # df must count the edges ACTUALLY IN THIS RESPONSE. It used to report
        # `deg`, the pre-cap degree, while `links` above is filtered to the
        # post-cap `keep` set - so every node in a capped view (the default: cap
        # 220 against ~14.8k nodes) advertised a degree it could not show.
        # Measured before the fix: project:assistant claimed df=337 and drew 0
        # links; project:vj claimed 1616 and drew 43; all 220/220 nodes
        # disagreed. Both UIs size nodes by df, and V1's tooltip renders it as
        # "in N threads", so the number on screen contradicted the picture.
        # The pre-cap degree is still useful, so it is kept as total_degree
        # rather than silently conflated with the visible one.
        vis = {}
        for lk in links:
            vis[lk["source"]] = vis.get(lk["source"], 0) + 1
            vis[lk["target"]] = vis.get(lk["target"], 0) + 1
        # labels/refs for the kept nodes only - one indexed lookup, not a scan
        kept_ids = sorted(keep)
        nmeta = {}
        for i in range(0, len(kept_ids), 400):
            chunk = kept_ids[i:i + 400]
            nmeta.update({r[0]: (r[1], r[2], r[3]) for r in conn.execute(
                "SELECT id, type, label, ref FROM gnodes WHERE id IN (%s)"
                % ",".join("?" * len(chunk)), chunk)})
        nodes = []
        for nid in kept_ids:
            t, label, ref = nmeta.get(nid, ("?", nid, None))
            nodes.append({"id": nid, "group": t, "label": label, "ref": ref,
                          "df": vis.get(nid, 0),
                          "total_degree": deg.get(nid, 0)})
        out_payload = {"nodes": nodes, "links": links,
                       "meta": {"shown": len(nodes), "total": len(shown),
                                "center": center, "types": sorted(type_set),
                                "cap": cap}}
        if fresh is not None:
            _GRAPH_CACHE.update(key=gkey, data=out_payload)
        return out_payload
    finally:
        conn.close()


def api_receipts(db_path, params):
    """SHA-256 trust receipts over destructive vault ops (surgery/prune)."""
    from fable import receipts
    return receipts.list_receipts(
        db_path, limit=int((params.get("limit") or ["100"])[0]))


def post_receipts_undo(db_path, body):
    """Drift-gated restore of one receipt (refuses if the file changed since)."""
    from fable import receipts
    return receipts.undo(db_path, body.get("id"))


def api_suggestions(db_path, params):
    from fable.surgery import suggestions
    session = (params.get("session") or [""])[0]
    return suggestions(db_path, session)


def api_context(db_path, params):
    from fable.contextpack import build_context
    return {"pack": build_context(
        db_path, (params.get("q") or [""])[0],
        budget=int((params.get("budget") or ["12000"])[0]),
        max_threads=int((params.get("n") or ["5"])[0]))}


# USD per MTok: (input, output, cache_read, cache_write). Substring match.
PRICING = {
    "opus": (15.0, 75.0, 1.5, 18.75),
    "fable": (15.0, 75.0, 1.5, 18.75),
    "sonnet": (3.0, 15.0, 0.3, 3.75),
    "haiku": (1.0, 5.0, 0.1, 1.25),
}


def _price(model):
    for key, p in PRICING.items():
        if key in (model or ""):
            return p
    return PRICING["sonnet"]


def api_costs(db_path, params):
    """ccusage-style analytics: API-equivalent value of the indexed work.
    Optional ?days=N windows to records from the last N days (else all-time)."""
    raw = (params.get("days") or [None])[0]
    days = int(raw) if (raw and str(raw).isdigit()) else 0
    where, args = "WHERE r.model IS NOT NULL", []
    if days > 0:
        import datetime as _dt
        where += " AND r.ts >= ?"
        args = [(_dt.datetime.utcnow() - _dt.timedelta(days=days)).isoformat()]
    conn = fdb.connect(db_path)
    try:
        rows = _rows(conn, """
            SELECT COALESCE(s.project,'unknown') AS project, r.model,
                   SUM(COALESCE(r.in_tokens,0)) AS tin,
                   SUM(COALESCE(r.out_tokens,0)) AS tout,
                   SUM(COALESCE(r.cache_read_tokens,0)) AS tcr,
                   SUM(COALESCE(r.cache_write_tokens,0)) AS tcw,
                   COUNT(*) AS records
            FROM records r LEFT JOIN sessions s ON s.session_id = r.session_id
            """ + where + """
            GROUP BY project, r.model ORDER BY tout DESC""", args)
        drows = []
        if days == 0:                          # per-day per-family spend (last 30d)
            import datetime as _dtd
            # project is carried so a PER-PROJECT daily series can be built. The
            # dashboard used to fake one by scaling the global curve by that
            # project's share of total spend, which drew every project as the
            # same shape at a different height. `daily` below still aggregates
            # across projects, so its shape is unchanged for both dashboards.
            drows = _rows(conn, """
                SELECT substr(r.ts, 1, 10) AS day, r.model,
                       COALESCE(s.project,'unknown') AS project,
                       SUM(COALESCE(r.in_tokens,0)) AS tin,
                       SUM(COALESCE(r.out_tokens,0)) AS tout,
                       SUM(COALESCE(r.cache_read_tokens,0)) AS tcr,
                       SUM(COALESCE(r.cache_write_tokens,0)) AS tcw
                FROM records r
                LEFT JOIN sessions s ON s.session_id = r.session_id
                WHERE r.model IS NOT NULL AND r.ts >= ?
                GROUP BY day, r.model, project""",
                [(_dtd.date.today() - _dtd.timedelta(days=30)).isoformat()])
    finally:
        conn.close()
    total = 0.0
    by_project, by_model = {}, {}
    for r in rows:
        pin, pout, pcr, pcw = _price(r["model"])
        cost = (r["tin"] * pin + r["tout"] * pout
                + r["tcr"] * pcr + r["tcw"] * pcw) / 1e6
        r["cost_usd"] = round(cost, 2)
        total += cost
        by_project[r["project"]] = round(
            by_project.get(r["project"], 0) + cost, 2)
        by_model[r["model"]] = round(by_model.get(r["model"], 0) + cost, 2)
    fam = (lambda m: "sonnet" if "sonnet" in m else "haiku" if "haiku" in m
           else "opus")                        # opus bucket = opus + fable (premium)
    dmap = {}
    pmap = {}                       # project -> day -> family totals (REAL series)
    for r in drows:
        pin, pout, pcr, pcw = _price(r["model"])
        dcost = (r["tin"] * pin + r["tout"] * pout
                 + r["tcr"] * pcr + r["tcw"] * pcw) / 1e6
        f = fam(r["model"])
        slot = dmap.setdefault(r["day"], {"opus": 0.0, "sonnet": 0.0, "haiku": 0.0})
        slot[f] += dcost                        # aggregate — unchanged shape
        pslot = pmap.setdefault(r.get("project") or "unknown", {}).setdefault(
            r["day"], {"opus": 0.0, "sonnet": 0.0, "haiku": 0.0})
        pslot[f] += dcost
    daily = [{"day": k, "opus": round(v["opus"], 2),
              "sonnet": round(v["sonnet"], 2), "haiku": round(v["haiku"], 2)}
             for k, v in sorted(dmap.items())]
    # ADDITIVE field — same row shape as `daily`, keyed by project. Both dashboards
    # keep reading `daily`/`by_project` exactly as before; a consumer that wants a
    # per-project curve can now use measured numbers instead of scaling the global
    # one by a scalar, which made every project render as the same shape.
    daily_by_project = {
        p: [{"day": k, "opus": round(v["opus"], 2),
             "sonnet": round(v["sonnet"], 2), "haiku": round(v["haiku"], 2)}
            for k, v in sorted(days_.items())]
        for p, days_ in pmap.items()}
    return {"rows": rows, "total_usd": round(total, 2),
            "by_project": by_project, "by_model": by_model, "daily": daily,
            "daily_by_project": daily_by_project,
            "note": ("API-equivalent value at current pricing; subscription "
                     "usage costs you $0 — this is what the indexed work "
                     "would have cost on the API")}


def api_dashboard(db_path, params):
    """Full usage+cost telemetry: daily series, model/project breakdowns,
    fable engine metrics, provider/card-generation metrics."""
    import time as _t
    now = _t.time()

    def _p(name):
        v = params.get(name) or ""
        return v[0] if isinstance(v, list) else v
    ckey = (_p("project"), _p("session"))   # raw inputs; identical in -> identical out
    cached = _cache_get(_DASHBOARD_CACHE, ckey, now)
    if cached is not None:
        return cached
    conn = fdb.connect(db_path)
    project, session = _p("project"), _p("session")
    pj_join, pj_where, pj_args = "", "", []
    if session:
        pj_where, pj_args = "AND records.session_id = ?", [session]
        project = project or (conn.execute(
            "SELECT project FROM sessions WHERE session_id = ?",
            (session,)).fetchone() or [""])[0]
    elif project:
        pj_join = ("JOIN sessions s ON s.session_id = records.session_id")
        pj_where = "AND s.project = ?"
        pj_args = [project]
    try:
        daily = _rows(conn, f"""
            SELECT substr(ts,1,10) AS day, model,
                   SUM(COALESCE(in_tokens,0)) AS tin,
                   SUM(COALESCE(out_tokens,0)) AS tout,
                   SUM(COALESCE(cache_read_tokens,0)) AS tcr,
                   SUM(COALESCE(cache_write_tokens,0)) AS tcw,
                   COUNT(*) AS msgs
            FROM records {pj_join}
            WHERE model IS NOT NULL AND ts IS NOT NULL {pj_where}
            GROUP BY day, model ORDER BY day""", pj_args)
        for r in daily:
            pin, pout, pcr, pcw = _price(r["model"])
            r["cost"] = round((r["tin"] * pin + r["tout"] * pout
                               + r["tcr"] * pcr + r["tcw"] * pcw) / 1e6, 2)
        sessions_daily = _rows(conn, """
            SELECT substr(first_ts,1,10) AS day, COUNT(*) AS threads,
                   SUM(est_tokens) AS tok
            FROM threads WHERE first_ts IS NOT NULL
            GROUP BY day ORDER BY day""")
        eligible = conn.execute(
            "SELECT COUNT(*) FROM threads WHERE est_tokens >= 200"
        ).fetchone()[0]
        carded = conn.execute("SELECT COUNT(*) FROM cards").fetchone()[0]
        fable = {
            "records": conn.execute(
                "SELECT COUNT(*) FROM records").fetchone()[0],
            "copies": conn.execute(
                "SELECT COUNT(*) FROM copies").fetchone()[0],
            "threads": conn.execute(
                "SELECT COUNT(*) FROM threads").fetchone()[0],
            "sessions": conn.execute(
                "SELECT COUNT(*) FROM sessions").fetchone()[0],
            "cards": carded,
            "card_coverage_pct": min(100.0, round(100 * carded / max(eligible, 1), 1)),
            "eligible_threads": eligible,
            "terms": conn.execute(
                "SELECT COUNT(*) FROM terms").fetchone()[0],
            "facts": conn.execute(
                "SELECT COUNT(*) FROM facts WHERE active=1").fetchone()[0],
            "embeddings": conn.execute(
                "SELECT COUNT(*) FROM embeddings").fetchone()[0],
            "vault_bytes": conn.execute(
                "SELECT COALESCE(SUM(size),0) FROM files "
                "WHERE immutable=1").fetchone()[0],
            "live_bytes": conn.execute(
                "SELECT COALESCE(SUM(size),0) FROM files "
                "WHERE immutable=0").fetchone()[0],
            "db_bytes": (os.path.getsize(db_path)
                         if os.path.exists(db_path) else 0),
        }
        provider_cards = _rows(conn, """
            SELECT source, model, COUNT(*) AS n FROM cards
            GROUP BY source, model ORDER BY n DESC""")
        ops_summary = _rows(conn, """
            SELECT kind, COUNT(*) AS n, MAX(ts) AS last FROM ops
            GROUP BY kind ORDER BY n DESC""")
        ops_recent = _rows(conn, """
            SELECT ts, kind, detail FROM ops ORDER BY id DESC LIMIT 10""")
        projects_rollup = _rows(conn, """
            SELECT s.project,
                   COUNT(DISTINCT s.session_id) AS sessions,
                   COUNT(t.prompt_id) AS threads,
                   SUM(COALESCE(t.est_tokens,0)) AS tok,
                   SUM(CASE WHEN c.prompt_id IS NULL THEN 0 ELSE 1 END)
                       AS carded
            FROM sessions s
            LEFT JOIN threads t ON t.session_id = s.session_id
            LEFT JOIN cards c ON c.prompt_id = t.prompt_id
            GROUP BY s.project ORDER BY tok DESC""")
        try:
            from fable.embeddings import backend as _emb_backend
            emb = _emb_backend() or "off"
        except Exception:
            emb = "off"
        hook_installed = False
        try:
            with open(os.path.expanduser("~/.claude/settings.json")) as fh:
                hook_installed = "fable hook" in fh.read()
        except OSError:
            pass
        health = {
            "db_bytes": os.path.getsize(db_path),
            "wal_bytes": (os.path.getsize(db_path + "-wal")
                          if os.path.exists(db_path + "-wal") else 0),
            "embeddings_backend": emb,
            "hook_installed": hook_installed,
        }
        top_sessions = _rows(conn, f"""
            SELECT s.session_id, s.project, s.title,
                   COUNT(t.prompt_id) AS threads,
                   SUM(t.est_tokens) AS tok, MAX(t.last_ts) AS last_ts
            FROM sessions s JOIN threads t ON t.session_id = s.session_id
            {"WHERE s.project = ?" if project else ""}
            GROUP BY s.session_id ORDER BY tok DESC LIMIT 10""",
            [project] if project else [])
    finally:
        conn.close()
    costs = api_costs(db_path, {})
    backfill = api_backfill_progress(db_path, {})
    out = {"daily": daily, "sessions_daily": sessions_daily,
           "fable": fable, "provider_cards": provider_cards,
           "top_sessions": top_sessions, "costs": costs,
           "backfill": backfill, "project": project or None,
           "session": session or None, "ops_summary": ops_summary,
           "ops_recent": ops_recent, "projects_rollup": projects_rollup,
           "health": health}
    return _cache_put(_DASHBOARD_CACHE, ckey, now, out)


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


def api_export(db_path, params):
    from fable.export import export_thread_md, export_thread_html
    prompt_id = (params.get("id") or [""])[0]
    fmt = (params.get("fmt") or ["md"])[0]
    content = (export_thread_html(db_path, prompt_id) if fmt == "html"
               else export_thread_md(db_path, prompt_id))
    return {"content": content, "filename": f"fable-{prompt_id[:8]}.{fmt}"}


def api_facts(db_path, params):
    from fable.facts import list_facts
    return list_facts(db_path, include_inactive=False)


def post_facts(db_path, body):
    from fable.facts import add_fact, forget_fact
    if body.get("forget"):
        return {"forgotten": forget_fact(db_path, int(body["forget"]))}
    fid = add_fact(db_path, body["fact"], project=body.get("project"))
    return {"id": fid}


def _grade(fails):
    """Card quality from generation health: clean first try = A, each retry
    that failed before success drops the letter."""
    return "A" if fails <= 0 else "B" if fails == 1 else "C" if fails == 2 else "D"


def api_cards(db_path, params):
    tag = (params.get("tag") or [None])[0]
    raw = (params.get("limit") or [None])[0]
    limit = int(raw) if (raw and str(raw).isdigit()) else None
    roff = (params.get("offset") or ["0"])[0]
    offset = int(roff) if str(roff).isdigit() else 0
    # rows are ORDER BY first_ts DESC (recency); with no tag filter we LIMIT/OFFSET in
    # SQL so the dashboard's paginated views never pull the whole ~6k-card / 12 MB set.
    conn = fdb.connect(db_path)
    try:
        rows = _rows(conn, """
            SELECT c.*, t.session_id, t.turn_count, t.first_ts,
                   t.sidechain_turns, t.models, s.project
            FROM cards c LEFT JOIN threads t ON t.prompt_id = c.prompt_id
            LEFT JOIN sessions s ON s.session_id = t.session_id
            ORDER BY t.first_ts DESC""" + ((" LIMIT %d OFFSET %d" % (limit, offset))
                                           if limit and not tag else ""))
        # Scope both aux lookups to the rows actually being returned. They used to
        # aggregate the WHOLE card_attempts table (~130k rows) and the WHOLE
        # thread_tags table on every call — including a limit=200 page — so the
        # cost grew with the corpus no matter how little was asked for.
        pids = [r["prompt_id"] for r in rows if r["prompt_id"]]
        ph = ",".join("?" * len(pids))
        att, tagmap = {}, {}
        if pids:
            for pid, n, ok in conn.execute(
                    "SELECT prompt_id, COUNT(*), COALESCE(SUM(ok),0) "
                    "FROM card_attempts WHERE prompt_id IN (%s) "
                    "GROUP BY prompt_id" % ph, pids):
                att[pid] = (n, ok)
            for pid, fam, val in conn.execute(
                    "SELECT prompt_id, family, value FROM thread_tags "
                    "WHERE prompt_id IN (%s) ORDER BY family" % ph, pids):
                tagmap.setdefault(pid, []).append(f"{fam}:{val}")
        for r in rows:
            n, ok = att.get(r["prompt_id"], (1, 1))
            r["gen_attempts"] = n
            r["gen_fails"] = max(0, n - ok)
            r["grade"] = _grade(r["gen_fails"])
            r["tags"] = tagmap.get(r["prompt_id"], [])
        if tag:
            fam, sep, val = tag.partition(":")
            if sep and val:
                key = f"{fam}:{val}"
                rows = [r for r in rows if key in r["tags"]]
            else:
                rows = [r for r in rows
                        if any(t.split(":", 1)[-1] == fam for t in r["tags"])]
        if tag and limit:
            rows = rows[offset:offset + limit]
        return rows
    finally:
        conn.close()


def api_timeline(db_path, params):
    """The archive over time — a lightweight per-project thread sample spread across
    the full first_ts range, for the Recall timeline swimlanes. Stride-samples each
    project to <= cap threads so the lanes span the whole archive (Mar→today) without
    the heavy /api/cards dump. Returns per project: full count + the sampled threads."""
    cap = (params.get("cap") or ["60"])[0]
    cap = int(cap) if (str(cap).isdigit() and int(cap) > 0) else 60
    conn = fdb.connect(db_path)
    try:
        rows = _rows(conn, """
            SELECT t.prompt_id AS id, COALESCE(s.project,'unknown') AS project,
                   t.first_ts AS first_ts, COALESCE(t.est_tokens,0) AS est_tokens,
                   c.type AS type, c.title AS title
            FROM threads t LEFT JOIN sessions s ON s.session_id = t.session_id
            LEFT JOIN cards c ON c.prompt_id = t.prompt_id
            WHERE t.first_ts IS NOT NULL
            ORDER BY project, t.first_ts""")
    finally:
        conn.close()
    byproj = {}
    for r in rows:
        byproj.setdefault(r["project"], []).append(r)
    out = []
    for proj, lst in byproj.items():
        n = len(lst)
        if n > cap:
            step = n / float(cap)
            sample = [lst[int(i * step)] for i in range(cap)]
            sample[-1] = lst[-1]                       # always keep the newest
        else:
            sample = lst
        out.append({"project": proj, "count": n, "threads": sample})
    out.sort(key=lambda g: -g["count"])
    return out


_FRICTION_PATTERNS = [
    ("missed", re.compile(
        r"\byou (did ?n['’]?t|forgot|missed|broke|misunderstood|skipped)\b",
        re.I)),
    ("stopped", re.compile(r"^(no|nope|stop|wait)\b", re.I)),
    ("wrong", re.compile(
        r"\b(that['’]?s (not|wrong)|not what|incorrect|broken)\b", re.I)),
    ("should_have", re.compile(r"\bshould(?: ?['’]?ve| have| not)\b", re.I)),
    ("redirect", re.compile(
        r"\b(instead|revert|undo|do ?n['’]?t|i said|why (did|are) you)\b",
        re.I)),
]


def _match_friction(text):
    for label, pat in _FRICTION_PATTERNS:
        if pat.search(text):
            return label
    return None


def api_friction(db_path, params):
    """Every moment the user corrected/redirected the agent — the raw signal
    for workflow lessons. Scans real user turns (not tool results) for
    correction markers; read-only, touches nothing."""
    limit = int((params.get("limit") or ["250"])[0])
    conn = fdb.connect(db_path)
    try:
        rows = conn.execute("""
            SELECT r.prompt_id, r.session_id, r.ts, f.content, s.project
            FROM records r
            JOIN fts f ON f.uuid = r.uuid AND f.kind = 'text'
            LEFT JOIN sessions s ON s.session_id = r.session_id
            WHERE r.role = 'user' AND COALESCE(r.is_sidechain, 0) = 0
            ORDER BY r.ts DESC""").fetchall()
    finally:
        conn.close()
    out, counts = [], {}
    for pid, sid, ts, content, project in rows:
        c = (content or "").strip()
        if not c or len(c) > 1500 or "system-reminder" in c or c[:1] == "<":
            continue
        kind = _match_friction(c)
        if not kind:
            continue
        counts[kind] = counts.get(kind, 0) + 1
        if len(out) < limit:
            out.append({"prompt_id": pid, "session_id": sid, "ts": ts,
                        "project": project, "kind": kind, "snippet": c[:220]})
    return {"friction": out, "total": sum(counts.values()),
            "by_kind": sorted(counts.items(), key=lambda kv: -kv[1])}


def _memory_candidates(db_path, col):
    """Deduped lesson/gotcha items from the card index: each distinct item with its
    recurrence (how many threads carry it), a representative source thread (prompt_id)
    and project — for the Triage browse views. Read-only. col is a fixed internal
    column name ('lessons'/'gotchas'), never user input."""
    conn = fdb.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT c.prompt_id, c.%s, s.project FROM cards c "
            "LEFT JOIN threads t ON t.prompt_id = c.prompt_id "
            "LEFT JOIN sessions s ON s.session_id = t.session_id "
            "WHERE c.%s IS NOT NULL AND c.%s NOT IN ('', '[]', 'null')"
            % (col, col, col)).fetchall()
    finally:
        conn.close()
    agg = {}
    for pid, raw, project in rows:
        try:
            arr = json.loads(raw)
        except (ValueError, TypeError):
            continue
        if not isinstance(arr, list):
            continue
        for item in arr:
            if isinstance(item, str):
                text = item
            elif isinstance(item, dict):
                text = item.get("text") or item.get(col[:-1]) or ""
            else:
                text = ""
            text = (text or "").strip()
            if len(text) < 8:
                continue
            key = text.lower()[:140]
            d = agg.get(key)
            if d:
                d["n"] += 1
            else:
                agg[key] = {"value": text[:240], "n": 1, "prompt_id": pid,
                            "project": project or "—"}
    return sorted(agg.values(), key=lambda x: -x["n"])


def api_lessons(db_path, params):
    """Lessons the carder extracted, deduped with recurrence — Triage browse view.
    `total` is the real distinct count; the list is a bounded working set."""
    n = int((params.get("n") or ["300"])[0] or 300)
    cands = _memory_candidates(db_path, "lessons")
    return {"lessons": cands[:n], "total": len(cands)}


def api_gotchas(db_path, params):
    """Gotchas the carder extracted, deduped with recurrence — Triage browse view.
    `total` is the real distinct count; the list is a bounded working set."""
    n = int((params.get("n") or ["300"])[0] or 300)
    cands = _memory_candidates(db_path, "gotchas")
    return {"gotchas": cands[:n], "total": len(cands)}


def api_drops(db_path, params):
    """Gate-dropped card entries (card_drops) — the REAL Triage drop pile. Deduped by
    field+value with a representative source thread (prompt_id) and recurrence; skips
    anything later restored. Read-only."""
    n = int((params.get("n") or ["200"])[0] or 200)
    conn = fdb.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT field, value, reason, prompt_id FROM card_drops "
            "WHERE COALESCE(status, 'dropped') != 'restored' "
            "AND LENGTH(TRIM(value)) >= 10 "      # skip single-char/fragment garbage
            "ORDER BY ts DESC").fetchall()
    finally:
        conn.close()
    agg = {}
    for field, value, reason, pid in rows:
        v = (value or "").strip()
        if not v:
            continue
        key = ((field or ""), v.lower()[:80])
        d = agg.get(key)
        if d:
            d["threads"] += 1
        else:
            agg[key] = {"field": field or "—", "value": v[:160],
                        "reason": reason or "", "prompt_id": pid, "threads": 1}
    ranked = sorted(agg.values(), key=lambda x: -x["threads"])
    return {"drops": ranked[:n], "total": len(ranked)}


def _task_lite(t):
    """Trim a task to the fields the UI renders (drop session/note/interp/drifted)."""
    return {k: t.get(k) for k in ("id", "subject", "status", "project", "ts",
                                  "source", "prompt_id", "priority", "done")}


def _task_days(t, today):
    import datetime
    ts = t.get("ts")
    try:
        return max(0, (today - datetime.date.fromisoformat(ts[:10])).days)
    except Exception:
        return 0


def api_tasks(db_path, params):
    """Task ledger (tasktime) — the durable backlog. Returns server-side aggregates
    (exact stats + per-project weekly lane volumes) plus a CAPPED task list, so the
    ~12k-item / 4.75 MB full ledger never ships whole. Cluster drill-down:
    ?project=X&lo=N&hi=M returns just that project's tasks in the [N,hi) day window."""
    import datetime
    from fable import tasktime
    full = tasktime.read(db_path)
    tasks = full.get("tasks") or []
    today = datetime.date.today()

    proj = (params.get("project") or [None])[0]
    if proj is not None:                                   # cluster drill-down
        lo = int((params.get("lo") or ["0"])[0] or 0)
        hi = int((params.get("hi") or ["99999"])[0] or 99999)
        sel = [t for t in tasks if (t.get("project") or "?") == proj
               and lo <= _task_days(t, today) < hi]
        return {"tasks": [_task_lite(t) for t in sel[:300]], "count": len(sel)}

    stats = {"total": len(tasks),
             "done": sum(1 for t in tasks if t.get("status") == "completed"),
             "open": sum(1 for t in tasks
                         if t.get("status") not in ("completed", "deleted")),
             "ideas": sum(1 for t in tasks
                          if t.get("source") in ("idea", "feature"))}
    lanes, proj_open = {}, {}
    for t in tasks:
        p = t.get("project") or "?"
        if t.get("status") not in ("completed", "deleted"):
            proj_open[p] = proj_open.get(p, 0) + 1
        wk = _task_days(t, today) // 7
        L = lanes.setdefault((p, wk), {"lo": wk * 7, "hi": wk * 7 + 7,
                                       "n": 0, "sc": {}})
        L["n"] += 1
        s = t.get("status") or "pending"
        L["sc"][s] = L["sc"].get(s, 0) + 1
    by_proj = {}
    for (p, wk), L in lanes.items():
        by_proj.setdefault(p, []).append(
            {"lo": L["lo"], "hi": L["hi"], "n": L["n"],
             "status": max(L["sc"], key=L["sc"].get)})
    full["lanes"] = [{"project": p, "open": proj_open.get(p, 0),
                      "dots": sorted(ds, key=lambda d: d["lo"])}
                     for p, ds in by_proj.items()]
    full["stats"] = stats
    seen, capped = {}, []                                  # top 60/project for the list
    for t in tasks:
        p = t.get("project") or "?"
        if seen.get(p, 0) < 60:
            seen[p] = seen.get(p, 0) + 1
            capped.append(_task_lite(t))
    full["tasks"] = capped
    return full


def post_tasks_rebuild(db_path, body):
    """Force a full fat-union re-scan into the tasks table (the slow path)."""
    from fable import tasktime
    return tasktime.materialize(db_path)


def post_tasks_meta(db_path, body):
    """M6: user overlay on a task — remove / set priority / note. Keyed by
    (session, task_id); merges with any existing overlay row. The ledger stays
    read-only; this never touches the vault-derived `tasks` table."""
    from fable import db as fdb, tasktime
    import time as _t
    sess, tid = body.get("session"), body.get("task_id")
    if not sess or tid is None:
        raise ValueError("session and task_id required")
    conn = fdb.connect(db_path)
    try:
        conn.execute(tasktime._OVERLAY_DDL)
        try:
            conn.execute("ALTER TABLE task_meta ADD COLUMN done INTEGER "
                         "DEFAULT 0")
        except Exception:
            pass
        cur = conn.execute("SELECT removed,priority,note,COALESCE(done,0) "
                           "FROM task_meta WHERE session=? AND task_id=?",
                           (sess, tid)).fetchone()
        removed = body.get("removed", cur[0] if cur else 0)
        priority = body.get("priority", cur[1] if cur else None)
        note = body.get("note", cur[2] if cur else None)
        done = body.get("done", cur[3] if cur else 0)
        conn.execute(
            "INSERT OR REPLACE INTO task_meta(session,task_id,removed,priority,"
            "note,done,updated_ts) VALUES(?,?,?,?,?,?,?)",
            (sess, tid, int(removed or 0), priority, note, int(done or 0),
             _t.strftime("%Y-%m-%dT%H:%M:%S")))
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "removed": int(removed or 0), "priority": priority,
            "done": int(done or 0)}


_RECLUSTER_AT = [0.0]


def _maybe_recluster_bg(db_path, every=300):
    """Reclustering scans every card + semantic-merges = SECONDS holding the
    write lock. It must never be on the read path (it used to be — every Rules
    poll re-clustered, timing out clients and breaking pipes). Kick it off in
    the background at most once per `every` seconds; the read returns instantly."""
    import time
    import threading
    now = time.time()
    if now - _RECLUSTER_AT[0] < every:
        return
    _RECLUSTER_AT[0] = now

    def _go():
        from fable import db as _fdb, rules, logs
        t0 = time.time()
        try:
            r = _fdb.write_retry(lambda: rules.recluster(db_path))
            logs.log_event(db_path, "rules", "info", "recluster",
                           "%s clusters, %s candidates in %.1fs"
                           % (r.get("clusters"), r.get("candidates"),
                              time.time() - t0))
            fl = rules.rebuild_file_lessons(db_path)   # per-file semantic precompute
            logs.log_event(db_path, "rules", "info", "file-lessons",
                           "%s file(s) · %s recurring trap(s)"
                           % (fl.get("files"), fl.get("lessons")))
        except Exception as e:
            logs.log_event(db_path, "rules", "error", "recluster failed", repr(e))
    threading.Thread(target=_go, daemon=True).start()


def api_rules(db_path, params):
    """Auto-Rules — clustered directive/lesson/gotcha rules (detect + approve).
    PURE READ (instant); reclustering runs throttled in the background so new
    candidates still surface within a few minutes, without ever blocking a poll."""
    from fable import rules
    _maybe_recluster_bg(db_path)
    return rules.read_rules(db_path, include_subthreshold=bool(params.get("all")))


def post_rules_triage(db_path, body):
    """Approve / reject / mute / edit one rule (persists across re-clustering)."""
    from fable import rules
    return rules.triage(db_path, body.get("id"), body.get("action"),
                        text=body.get("text"), scope=body.get("scope"))


def post_rules_recluster(db_path, body):
    from fable import db as _fdb
    from fable import rules
    return _fdb.write_retry(lambda: rules.recluster(db_path))


def post_rules_defragment(db_path, body):
    """Merge duplicate/paraphrased rules at a similarity threshold (the dashboard
    'merge duplicates' button). If `sim` is given it's persisted to meta so future
    re-clusters use it too. Returns {merged, removed}."""
    from fable import db as _fdb
    from fable import rules
    sim = body.get("sim")
    if sim is not None:
        sim = max(0.5, min(0.95, float(sim)))
        conn = fdb.connect(db_path)
        try:
            conn.execute("INSERT OR REPLACE INTO meta(key, value) "
                         "VALUES('rule_defrag_sim', ?)", (str(sim),))
            conn.commit()
        finally:
            conn.close()
    return _fdb.write_retry(lambda: rules.defragment(db_path, sim=sim))


def api_skills(db_path, params):
    """Skill candidates — recurring procedures detected GLOBALLY across the corpus
    (a skill is reusable by any project). list / detect / triage / build."""
    from fable import skills
    status = (params.get("status") or [None])[0]    # parse_qs values are lists
    return {"candidates": skills.list_candidates(db_path, status=status)}


def api_skills_brief(db_path, params):
    from fable import skills
    slug = (params.get("slug") or [""])[0]          # parse_qs values are lists
    return {"slug": slug, "brief": skills.skill_brief(db_path, slug)}


def post_skills_detect(db_path, body):
    """Global detection is a ~90s clustering pass — run it in the background; the
    lens polls /api/skills for the new candidates."""
    import threading
    from fable import skills, logs

    def _run():
        try:
            n = len(skills.detect_candidates(db_path))
            logs.log_event(db_path, "skills", "info", "detect",
                           "%d candidate(s)" % n)
        except Exception as e:
            logs.log_event(db_path, "skills", "error", "detect failed",
                           repr(e)[:160])
    threading.Thread(target=_run, daemon=True).start()
    return {"started": True}


def post_skills_triage(db_path, body):
    from fable import skills
    return skills.set_status(db_path, body.get("slug"), body.get("status"))


_SKILL_AUTHOR_PROMPT = (
    "You are authoring a Claude Code SKILL.md from a fable skill brief built from "
    "REAL session history (verbatim decisions, gotchas, file patterns). Output "
    "ONLY the SKILL.md content — YAML frontmatter (name, description) then "
    "sections: ## When to Use · ## Procedure (numbered, concrete steps) · "
    "## Pitfalls · ## Verification. Ground every line in the brief; never "
    "invent. No preamble and no surrounding code fences.\n\nBRIEF:\n%s\n")


def post_skills_build(db_path, body):
    """Draft a SKILL.md with headless Claude (the claude-cli provider) from the
    candidate's brief, write it to ~/.claude/skills/<slug>/SKILL.md, mark the
    candidate 'drafted'. Background — the lens polls for the flip. It's a DRAFT
    (skill-creator's interactive refinement happens in a real session)."""
    import threading
    from fable import skills, logs
    slug = (body.get("slug") or "").strip()
    provider = body.get("provider") or "claude-cli"

    def _run():
        try:
            brief = skills.skill_brief(db_path, slug)
            if not brief:
                logs.log_event(db_path, "skills", "warn", "build",
                               "no candidate %s" % slug)
                return
            from fable import providers
            md = providers.complete(_SKILL_AUTHOR_PROMPT % brief,
                                    provider=provider, model="sonnet")
            md = (md or "").strip()
            if md.startswith("```"):                       # strip stray fences
                md = md.split("\n", 1)[-1]
                if md.rstrip().endswith("```"):
                    md = md.rstrip()[:-3]
            md = md.strip()
            if not md:
                logs.log_event(db_path, "skills", "error", "build",
                               "empty draft for %s" % slug)
                return
            dest = os.path.join(os.path.expanduser("~/.claude/skills"), slug,
                                "SKILL.md")
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with open(dest, "w", encoding="utf-8") as f:
                f.write(md)
            skills.set_status(db_path, slug, "drafted")
            logs.log_event(db_path, "skills", "info", "build",
                           "drafted %s → %s" % (slug, dest))
        except Exception as e:
            logs.log_event(db_path, "skills", "error", "build failed",
                           repr(e)[:200])
    threading.Thread(target=_run, daemon=True).start()
    return {"started": True, "slug": slug}


ROUTES = {
    "/api/stats": api_stats,
    "/api/rules": api_rules,
    "/api/tasks": api_tasks,
    "/api/projects": api_projects,
    "/api/search": api_search,
    "/api/threads": api_threads,
    "/api/thread": api_thread,
    "/api/cards": api_cards,
    "/api/generations": api_generations,
    "/api/diff": api_diff,
    "/api/graph": api_graph,
    "/api/suggestions": api_suggestions,
    "/api/context": api_context,
    "/api/facets": api_facets,
    "/api/friction": api_friction,
}


def post_surgery_plan(db_path, body):
    from fable.surgery import plan
    report, _ = plan(db_path, _live_path(db_path, body["session"]),
                     body["drops"])
    report.pop("chain_broken", None)
    return report


def post_surgery_apply(db_path, body):
    from fable.surgery import apply as surgery_apply
    if not body.get("confirm"):
        raise ValueError("apply requires confirm: true")
    return surgery_apply(db_path, _live_path(db_path, body["session"]),
                         body["drops"], body.get("backup_dir")
                         or _undo_dir(db_path, body["session"]),
                         force=bool(body.get("force")))


def _live_path(db_path, session_id):
    conn = fdb.connect(db_path)
    try:
        row = conn.execute(
            "SELECT live_path FROM sessions WHERE session_id = ?",
            (session_id,)).fetchone()
    finally:
        conn.close()
    if not row or not row[0] or not os.path.exists(row[0]):
        raise KeyError(f"no live transcript on disk for session "
                       f"{session_id} — surgery needs a live file")
    return row[0]


def _default_backup_dir(db_path, session_id):
    from fable.paths import vault_dir
    conn = fdb.connect(db_path)
    try:
        row = conn.execute(
            "SELECT project FROM sessions WHERE session_id = ?",
            (session_id,)).fetchone()
    finally:
        conn.close()
    project = (row[0] if row and row[0] else "manual")
    return os.path.join(vault_dir(), project)


def _undo_dir(db_path, session_id):
    """Surgery EVICTS, so it keeps a byte-perfect pre-op snapshot as the
    drift-gated undo source (receipts.undo restores it verbatim — the
    record-level fat can't give byte-exact restoration). That snapshot lives in
    a DEDICATED undo store (~/.fable/undo), NOT the durability vault — the vault
    is fat-only, and discover never scans here, so no slice pollutes the index.
    Durability of the dropped records is the fat (the Stop hook already synced
    them before the drop); this is purely the undo source."""
    from fable.paths import vault_dir
    conn = fdb.connect(db_path)
    try:
        row = conn.execute("SELECT project FROM sessions WHERE session_id = ?",
                           (session_id,)).fetchone()
    finally:
        conn.close()
    project = (row[0] if row and row[0] else "manual")
    return os.path.join(os.path.dirname(vault_dir().rstrip("/")), "undo", project)


# ── card backfill ────────────────────────────────────────────────────────────
# The runner itself is the parallel job pool near the bottom of this module
# (_JOBS / _run_job / _schedule). Only this error-phrasing helper lives up here,
# because the POST handlers and the pool both surface provider failures to the UI.


def _friendly_error(msg):
    """Map a raw provider/backfill error to clear UI guidance."""
    m = (msg or "").lower()
    if any(k in m for k in ("401", "user not found", "invalid api key",
                            "unauthorized", "no api key", "403")):
        return "provider key invalid or expired — update it in Settings"
    if any(k in m for k in ("429", "rate", "quota", "limit")):
        return ("rate limited / daily quota reached — it retries automatically;"
                " resume later")
    if any(k in m for k in ("empty", "non-json", "expecting value",
                            "overloaded", "unexpected response")):
        return "provider returned empty/garbled responses (overloaded) — retrying"
    if any(k in m for k in ("connection", "timed out", "timeout", "urlopen",
                            "refused", "could not reach")):
        return "couldn't reach the provider — check your network / Ollama"
    return (msg or "")[:140]


def post_settings(db_path, body):
    """Save provider API keys from the dashboard into .env (0600)."""
    from fable.openrouter import save_env
    updates = {}
    if body.get("openrouter_key"):
        updates["OPENROUTER_API_KEY"] = body["openrouter_key"].strip()
    if body.get("anthropic_key"):
        updates["ANTHROPIC_API_KEY"] = body["anthropic_key"].strip()
    if body.get("openrouter_model"):
        updates["OPENROUTER_MODEL"] = body["openrouter_model"].strip()
    meta = {}
    if "autoprune_enabled" in body:
        meta["autoprune_enabled"] = "1" if body["autoprune_enabled"] else "0"
    if "autoprune_pct" in body:
        meta["autoprune_pct"] = str(max(50, min(95,
                                                float(body["autoprune_pct"]))))
    if "recard_mode" in body:
        meta["recard_mode"] = "1" if body["recard_mode"] else "0"
    if "externalize_enabled" in body:
        meta["externalize_enabled"] = "1" if body["externalize_enabled"] else "0"
    if "http_mcp" in body:
        meta["http_mcp"] = "1" if body["http_mcp"] else "0"
    if "rule_recur" in body:
        # recurrence bar for auto-surfacing the agent's learned lessons at
        # SessionStart (render_rules reads meta.rule_recur); clamp 1..20
        meta["rule_recur"] = str(max(1, min(20, int(float(body["rule_recur"])))))
    if "rule_defrag_sim" in body:
        # cosine threshold for merging duplicate rules (defragment); clamp 0.5..0.95
        meta["rule_defrag_sim"] = str(max(0.5, min(0.95,
                                                   float(body["rule_defrag_sim"]))))
    if not updates and not meta:
        raise ValueError("nothing to save")
    if updates:
        save_env(updates)
    if meta:
        conn = fdb.connect(db_path)
        for k, v in meta.items():
            conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)",
                (k, v))
        conn.commit()
        conn.close()
    return api_settings(db_path, {})


def post_setup(db_path, body):
    """Onboarding from the dashboard: point fable's vault at a chosen folder.

    Writes ~/.fable/config.json (same as `fable setup`). The current vault is
    auto-registered as a legacy read-root so older generations stay visible.
    Takes effect for new prune/surgery/compaction writes after a restart."""
    from fable import paths
    from fable.setup import run_setup
    vault = (body.get("vault") or "").strip()
    if not vault:
        raise ValueError("vault path required")
    old_vault = paths.vault_dir()
    legacy = list(paths.load_config().get("backup_roots", []) or [])
    if old_vault and os.path.abspath(os.path.expanduser(old_vault)) != \
            os.path.abspath(os.path.expanduser(vault)):
        legacy.append(old_vault)
    return run_setup(vault=vault, legacy_roots=legacy)


def api_settings(db_path, params):
    from fable.openrouter import load_env, env_path
    from fable.providers import availability
    load_env()

    def mask(key):
        val = os.environ.get(key, "")
        return (val[:7] + "…" + val[-4:]) if len(val) > 14 else bool(val)
    conn = fdb.connect(db_path)
    try:
        cfg = dict(conn.execute(
            "SELECT key, value FROM meta WHERE key IN "
            "('autoprune_enabled','autoprune_pct','recard_mode',"
            "'externalize_enabled','http_mcp','rule_recur',"
            "'rule_defrag_sim')").fetchall())
    finally:
        conn.close()
    from fable import paths
    return {"providers": availability(),
            "openrouter_key": mask("OPENROUTER_API_KEY"),
            "anthropic_key": mask("ANTHROPIC_API_KEY"),
            "openrouter_model": os.environ.get("OPENROUTER_MODEL", ""),
            "env_path": env_path(),
            "autoprune_enabled": cfg.get("autoprune_enabled") == "1",
            "autoprune_pct": float(cfg.get("autoprune_pct") or 80),
            "recard_mode": cfg.get("recard_mode") == "1",
            "externalize_enabled": cfg.get("externalize_enabled") != "0",
            "http_mcp": cfg.get("http_mcp") == "1",
            "rule_recur": int(cfg.get("rule_recur") or 2),
            "rule_defrag_sim": float(cfg.get("rule_defrag_sim") or 0.70),
            "storage": {"home": paths.home(), "db": db_path,
                        "vault": paths.vault_dir(),
                        "checkpoints": paths.checkpoints_dir(),
                        "config": paths.config_path(),
                        "backup_roots": paths.backup_roots()}}


def _http_mcp_on(db_path):
    """HTTP MCP transport is OPT-IN (default off) — it exposes every fable tool
    over HTTP, so the user enables it from the dashboard Settings only when
    needed. The per-session stdio MCP that Claude uses is separate and always
    on, unaffected by this flag."""
    try:
        conn = fdb.connect(db_path)
        try:
            row = conn.execute(
                "SELECT value FROM meta WHERE key='http_mcp'").fetchone()
        finally:
            conn.close()
        return bool(row) and row[0] == "1"
    except Exception:
        return False


def api_cards_health(db_path, params):
    """Card-generation reliability per provider x model + failure reasons."""
    conn = fdb.connect(db_path)
    try:
        rows = _rows(conn, """
            SELECT provider, model, COUNT(*) AS attempts, SUM(ok) AS ok,
                   COUNT(*) - SUM(ok) AS failed, MAX(ts) AS last_ts
            FROM card_attempts GROUP BY provider, model
            ORDER BY attempts DESC""")
        for r in rows:
            r["ok"] = r["ok"] or 0
            r["success_rate"] = round(100 * r["ok"] / max(r["attempts"], 1), 1)
            r["reasons"] = dict(conn.execute(
                "SELECT reason, COUNT(*) FROM card_attempts WHERE provider IS ?"
                " AND model IS ? AND ok = 0 AND reason IS NOT NULL "
                "GROUP BY reason ORDER BY COUNT(*) DESC",
                (r["provider"], r["model"])).fetchall())
        tot = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(ok),0) FROM card_attempts").fetchone()
        recent = _rows(conn, "SELECT ts, provider, model, ok, reason "
                       "FROM card_attempts ORDER BY ts DESC LIMIT 40")
        return {"by": rows, "attempts": tot[0] or 0, "ok": tot[1] or 0,
                "recent": recent}
    finally:
        conn.close()


def api_logs(db_path, params):
    """The live event feed — every logged call/drop/error, newest first, for the
    Logs lens to tail. `?since=<epoch>` returns only newer rows (the incremental
    poll); the full load (since omitted/0) also carries the legacy ops/attempts/
    errors panels. Filters: level, source, q."""
    from fable import logs
    def p(k):
        v = params.get(k)
        return (v[0] if v else None) or None
    since = float(p("since") or 0)
    feed = logs.read_events(db_path, since_epoch=since, level=p("level"),
                            source=p("source"), q=p("q"))
    out = {"events": feed["events"], "by_level": feed["by_level"],
           "total": feed["total"], "sources": feed["sources"]}
    if since <= 0:                       # full load → include the legacy panels
        conn = fdb.connect(db_path)
        try:
            out["ops"] = _rows(conn, "SELECT ts, kind, detail FROM ops "
                                     "ORDER BY id DESC LIMIT 60")
            out["attempts"] = _rows(conn, "SELECT ts, provider, model, ok, reason"
                                          " FROM card_attempts ORDER BY ROWID DESC"
                                          " LIMIT 40")
        finally:
            conn.close()
        out["errors"] = ""
        try:
            elog = os.path.join(os.path.dirname(os.path.abspath(db_path)),
                                "errors.log")
            if os.path.exists(elog):
                with open(elog) as fh:
                    out["errors"] = "".join(fh.readlines()[-120:])
        except OSError:
            pass
        out["backfill"] = api_backfill_progress(db_path, {})
    return out


def api_executive(db_path, params):
    """High-level, narratable briefing of the WHOLE archive — for the voice/
    assistant layer (V.A.U.L.T./Cookie) to speak the state of every project.
    Deliberately a SERVE endpoint, not an MCP tool (it's for relaying, not
    routing). GET /api/executive."""
    from fable.recall import executive
    return executive(db_path)


def api_proxy(db_path, params):
    """Proxy state for the dashboard (GET). ?port=N also probes that port so the
    UI can warn about a conflict before the user commits."""
    from fable import proxy
    cp = params.get("port")
    if isinstance(cp, list):
        cp = cp[0] if cp else None
    return proxy.status(check_port=int(cp) if cp else None)


def post_proxy(db_path, body):
    """Toggle / move the proxy from the dashboard (POST). Catches a port conflict
    and returns it as an `error` field so the UI can warn instead of 500-ing."""
    from fable import proxy
    try:
        return proxy.apply(bool(body.get("on")), port=body.get("port"),
                           shortcircuit=bool(body.get("shortcircuit")),
                           auto=bool(body.get("auto")))
    except RuntimeError as e:
        st = proxy.status()
        st["error"] = str(e)
        return st


def api_mute(db_path, params):
    """Mute state for the dashboard. ?session=ID reports that session, else the
    global marker + the list of individually-muted sessions."""
    from fable import mute
    s = params.get("session")
    if isinstance(s, list):
        s = s[0] if s else None
    return mute.status(s)


def post_mute(db_path, body):
    """Toggle mute. No confirm gate: it rewrites nothing and is reversible in
    one click - the gates exist for transcript-destroying writes."""
    from fable import mute
    return mute.set_muted(body.get("session_id"), bool(body.get("on")))


def api_embeddings(db_path, params):
    """Vector-arm health. Exists because the failure was INVISIBLE: an Ollama
    500 was caught as URLError and search silently became lexical-only."""
    from fable import embeddings
    return embeddings.health(db_path)


def post_embeddings_restart(db_path, body):
    """Recycle a wedged embedding model (Ollama keep_alive:0 + probe)."""
    from fable import embeddings
    out = embeddings.restart_backend()
    try:
        from fable import logs
        logs.log_event(db_path, "embeddings",
                       "info" if out.get("ok") else "warn",
                       "restart requested from the dashboard",
                       "recovered" if out.get("ok") else str(out.get("reason"))[:200])
        from fable import incidents
        if out.get("ok"):
            incidents.close_incident(db_path, "semantic search",
                                     "restart from the dashboard", "manual")
        else:
            incidents.open_incident(db_path, "semantic search",
                                    str(out.get("reason") or "restart failed")[:200])
    except Exception:
        pass
    return out


def api_notifications(db_path, params):
    """One feed for everything that is wrong, or was.

    Every subsystem this week failed SILENTLY and stayed failed: the embedder
    returned [] for hours, the carder reported "idle" at an 86% failure rate,
    discover pinned a core for 36 minutes a pass. Each was individually
    discoverable and none was ever surfaced. This aggregates the state that
    ALREADY exists - live subsystem health plus the recorded log_events - so a
    failure cannot hide simply because nobody opened the right tab.

    `since` (a log_events id) returns only newer rows, so the bell can show an
    unread count without re-reading the feed."""
    one = lambda k: (params.get(k) or [None])[0]
    since = one("since")
    out, health = [], []

    def add(kind, level, title, detail="", action=None, source=None):
        out.append({"kind": kind, "level": level, "title": title,
                    "detail": str(detail or "")[:400], "action": action,
                    "source": source or kind})

    # ── live subsystem health (state, not history) ────────────────────────
    try:
        from fable import embeddings as _emb
        h = _emb.health(db_path)
        health.append({"name": "semantic search", "ok": h.get("ok"),
                       "detail": h.get("last_error") or
                       ("%s vectors · %s" % (h.get("vectors") or 0,
                                             h.get("backend") or "no backend"))})
        if h.get("ok") is False:
            add("embeddings", "error", "Semantic search is down",
                h.get("last_error"), action="restart-embeddings")
    except Exception:
        pass
    try:
        live = LIVE_STATE
        st = live.get("status")
        fails = live.get("fails") or 0
        health.append({"name": "carder", "ok": st not in ("failing", "error"),
                       "detail": live.get("last_error") or st or "idle"})
        if st in ("failing", "error") and fails:
            add("carder", "error", "Carding is failing (%d in a row)" % fails,
                live.get("last_error"), action="open-backfill")
        elif st == "rate-limited":
            add("carder", "warn", "Carder is rate-limited",
                live.get("last_error"), action="open-backfill")
    except Exception:
        pass
    try:
        # Set-aside threads must be VISIBLE. A silent quarantine is how you end
        # up with memory that is quietly incomplete - the same class of fault
        # as the embedder returning [] for hours.
        from fable import cards as _cards
        conn_q = fdb.connect(db_path)
        try:
            q = _cards._quarantined(conn_q)
        finally:
            conn_q.close()
        if q:
            add("carder", "warn",
                "%d thread(s) set aside after %d failed attempts"
                % (len(q), _cards.MAX_CARD_FAILS),
                "they defeated every model in the current rotation; switching "
                "models offers them again automatically",
                action="open-backfill")
    except Exception:
        pass
    try:
        import shutil as _sh
        from fable.paths import vault_dir as _vd
        free_gb = _sh.disk_usage(_vd()).free / 1e9
        health.append({"name": "disk", "ok": free_gb >= 2,
                       "detail": "%.1f GB free" % free_gb})
        if free_gb < 2:
            add("disk", "error", "Low disk for the vault",
                "%.1f GB free" % free_gb)
    except Exception:
        pass

    # ── recorded events (history) ─────────────────────────────────────────
    events, newest = [], since
    try:
        conn = fdb.connect(db_path)
        try:
            # Historical rows keep whatever level they were written with, so
            # demoting client-disconnect to debug only helps NEW ones. Filter
            # by name as well or the panel keeps showing benign aborts logged
            # before the change.
            sql = ("SELECT id, ts, source, level, event, detail FROM log_events "
                   "WHERE level IN ('warn','error') "
                   "AND COALESCE(event,'') NOT LIKE '%client disconnect%' ")
            args = []
            if since and str(since).isdigit():
                sql += "AND id > ? "
                args.append(int(since))
            sql += "ORDER BY id DESC LIMIT 60"
            for r in conn.execute(sql, args):
                events.append({"id": r[0], "ts": r[1], "source": r[2],
                               "level": r[3], "title": r[4] or r[2],
                               "detail": str(r[5] or "")[:300]})
            row = conn.execute("SELECT MAX(id) FROM log_events").fetchone()
            newest = row[0] if row else None
        finally:
            conn.close()
    except Exception:
        pass

    # Severity reflects the PRESENT, never the archive. Basing `worst` on
    # recent events meant one historical error kept the bell red forever with
    # nothing actually wrong - the same cry-wolf failure the panel exists to
    # avoid, just moved into the colour. History belongs in the LIST; only live
    # alerts and still-open incidents may colour the bell.
    try:
        from fable import incidents as _inc2
        open_now = _inc2.open_count(db_path)
    except Exception:
        open_now = 0
    unread = len(events) if since else (len(out) + open_now)
    # The NARRATIVE, not just the complaint: what broke, what fable did about
    # it, and when it came back. Alerts and events are point-in-time; an
    # incident has a beginning, a remedy and an end, and it survives a restart
    # because the interesting ones happen while nobody is watching.
    try:
        from fable import incidents as _inc
        story = _inc.recent(db_path, 12)
    except Exception:
        story = []
    return {"alerts": out, "health": health, "events": events,
            "incidents": story,
            "newest_id": newest, "unread": unread,
            "open_incidents": open_now,
            "worst": ("error" if open_now or any(
                          a["level"] == "error" for a in out)
                      else ("warn" if out else "ok"))}


ROUTES["/api/notifications"] = api_notifications
ROUTES["/api/embeddings"] = api_embeddings
ROUTES["/api/mute"] = api_mute
ROUTES["/api/proxy"] = api_proxy
ROUTES["/api/executive"] = api_executive
ROUTES["/api/logs"] = api_logs
ROUTES["/api/cards/health"] = api_cards_health
ROUTES["/api/settings"] = api_settings
ROUTES["/api/costs"] = api_costs
ROUTES["/api/dashboard"] = api_dashboard
ROUTES["/api/timeline"] = api_timeline
ROUTES["/api/tags"] = api_tags
ROUTES["/api/tags/proposed"] = api_tags_proposed
ROUTES["/api/card-drops"] = api_card_drops
ROUTES["/api/receipts"] = api_receipts
ROUTES["/api/export"] = api_export
ROUTES["/api/files"] = api_files
ROUTES["/api/skills"] = api_skills
ROUTES["/api/skills/brief"] = api_skills_brief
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


ROUTES["/api/filediff2"] = api_filediff2
ROUTES["/api/filehist"] = api_filehist
ROUTES["/api/filestory"] = api_filestory
ROUTES["/api/filetimeline"] = api_filetimeline
ROUTES["/api/ftdiff"] = api_ftdiff
ROUTES["/api/fileversions"] = api_fileversions
ROUTES["/api/lessons"] = api_lessons
ROUTES["/api/gotchas"] = api_gotchas
ROUTES["/api/drops"] = api_drops
ROUTES["/api/filediff"] = api_filediff
ROUTES["/api/fileversion"] = api_fileversion
ROUTES["/api/sessionfiles"] = api_sessionfiles
ROUTES["/api/facts"] = api_facts

def post_prune_plan(db_path, body):
    import time as _time
    from fable.prune import preview
    live = _live_path(db_path, body["session"])
    rep = preview(live)
    age = _time.time() - os.path.getmtime(live)
    rep["seconds_since_modified"] = int(age)
    rep["active"] = age < 60
    rep["cooldown_remaining"] = max(0, int(60 - age))
    return rep


def post_prune_apply(db_path, body):
    import time as _time
    from fable.prune import prune_file
    if not body.get("confirm"):
        raise ValueError("apply requires confirm: true")
    live = _live_path(db_path, body["session"])
    if (_time.time() - os.path.getmtime(live) < 60
            and not body.get("force")):
        raise ValueError("session looks ACTIVE (modified <60s ago) — "
                         "close it first, or pass force")
    report = prune_file(
        live, "resume",
        backup_dir=_default_backup_dir(db_path, body["session"]),
        replace=True, strip_images=bool(body.get("strip_images")),
        db_path=db_path, force=bool(body.get("force")))
    from fable.extract import fts_extract_fn
    from fable.indexer import index_vault
    index_vault(db_path, [], live_file=live, extract_fn=fts_extract_fn)
    report["reindexed"] = True
    return report


def api_curate_timeline(db_path, params):
    from fable import curate
    session = (params.get("session") or [None])[0]
    if not session:
        raise ValueError("session required")
    live = _live_path(db_path, session)
    # an ACTIVE session's live file outgrows the index between hook fires, so
    # its newest (post-compaction) turns have no prompt_id yet and fall out of
    # thread grouping. Reindex it — but only when it actually grew.
    try:
        conn = fdb.connect(db_path)
        row = conn.execute("SELECT size FROM files WHERE path = ?",
                           (live,)).fetchone()
        conn.close()
        if not row or row[0] != os.path.getsize(live):
            from fable.extract import fts_extract_fn
            from fable.indexer import index_vault
            index_vault(db_path, [], live_file=live, extract_fn=fts_extract_fn)
    except Exception:
        pass
    return curate.timeline(live, db_path=db_path)


def post_curate_plan(db_path, body):
    from fable import curate
    return curate.plan(_live_path(db_path, body["session"]),
                       body.get("focus") or [])


def post_curate_apply(db_path, body):
    import time as _time
    from fable import curate
    if not body.get("confirm"):
        raise ValueError("apply requires confirm: true")
    live = _live_path(db_path, body["session"])
    if (_time.time() - os.path.getmtime(live) < 60
            and not body.get("force")):
        raise ValueError("session looks ACTIVE (modified <60s ago) — Claude "
                         "Code is still writing to it; /exit first, or force")
    # seal lands in the per-user vault (~/.fable/vault/<project>) like every
    # other backup — same resolver, no hardcoded path
    return curate.apply(
        live, body.get("focus") or [], summary_text=body.get("summary") or "",
        db_path=db_path,
        backup_dir=_default_backup_dir(db_path, body["session"]))


ROUTES["/api/curate/timeline"] = api_curate_timeline


def api_prune_analyze(db_path, params):
    """Per-category prune savings for a session (read-only; nothing removed), plus
    the live-cooldown status so the UI can lock an actively-written session — the
    SAME <60s guard post_prune_slim enforces server-side before any rewrite."""
    import time as _t
    from fable import slimmers
    session = (params.get("session") or [None])[0]
    if not session:
        raise ValueError("session required")
    live = _live_path(db_path, session)
    rep = slimmers.analyze_session(live)
    age = _t.time() - os.path.getmtime(live)
    rep["seconds_since_modified"] = int(age)
    rep["active"] = age < 60
    rep["cooldown_remaining"] = max(0, int(60 - age))
    return rep


ROUTES["/api/prune/analyze"] = api_prune_analyze


# ── system / tools slices: UNMEASURED constants, and what it would take ──────
# The system prompt and the tool JSON schemas are sent with every API request
# but are NOT written to the transcript, so nothing on disk states their size.
# These two numbers are a flat guess applied to every session; they are the only
# slices in this endpoint not derived from the session's own bytes, which is why
# they carry "est": True.
#
# What CAN be measured: an assistant record's message.usage reports the true
# prompt size (input + cache_read + cache_creation). On the FIRST non-sidechain
# assistant turn the prompt is system + tools + the few records before it, so
# subtracting those records gives the real COMBINED system+tools overhead.
# Sampling 37 recent sessions that way: 30k-59k tokens, median ~48k, against the
# 43k this pair hardcodes — wrong by up to +37% and never right by accident.
# _measured_overhead below therefore anchors the PAIR to that measurement.
#
# What still CANNOT be measured, and why the split below is a ratio and not a
# fact: usage reports one number for the whole prompt. Nothing in the transcript
# separates the system prompt from the tool definitions, so the two slices are
# apportioned in the ratio of the constants and both stay flagged "est". Getting
# a real split needs the request body itself — its `system` and `tools` arrays —
# which only fable's own proxy sees (proxy._rewrite_system2 already handles both
# arrays); having it record their measured sizes is what would retire this.
_SYSTEM_EST_TOKENS = 12000
_TOOLS_EST_TOKENS = 31000
# Per-image cost also does not come from the session: real image tokens depend on
# the image's dimensions, which the transcript does not carry either.
_IMAGE_EST_TOKENS = 1500


def api_context_composition(db_path, params):
    """'What fills the window' — a session's context broken into token slices by
    message type: system · tools · user · assistant · tool calls · tool results ·
    thinking · images. Additive, read-only over the live transcript.

    Message slices are ~tokens via chars/CHARS_PER_TOKEN over the session's own
    bytes. The system/tools pair and the per-image cost are NOT measured from the
    transcript and are marked "est": True — see the note above the constants."""
    session = (params.get("session") or [None])[0]
    if not session:
        raise ValueError("session required")
    path = _live_path(db_path, session)
    cat = {"user": 0, "assistant": 0, "tool_use": 0, "tool_result": 0,
           "thinking": 0, "images": 0}
    imgs = 0
    overhead = None            # measured system+tools, from the first usage record
    with open(path) as fh:
        for line in fh:
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            m = obj.get("message") or {}
            if not isinstance(m, dict):
                continue
            # first non-sidechain assistant turn: its reported prompt size minus
            # everything counted so far IS the system+tools overhead. Sub-agents
            # run a different system prompt and tool set, so they are skipped.
            if overhead is None and not obj.get("isSidechain") \
                    and m.get("role") == "assistant":
                u = m.get("usage")
                if isinstance(u, dict):
                    prompt = ((u.get("input_tokens") or 0)
                              + (u.get("cache_read_input_tokens") or 0)
                              + (u.get("cache_creation_input_tokens") or 0))
                    if prompt > 0:
                        overhead = prompt - sum(cat.values())
            role, c = m.get("role"), m.get("content")
            who = "user" if role == "user" else "assistant"
            if isinstance(c, str):
                cat[who] += len(c) // CHARS_PER_TOKEN
            elif isinstance(c, list):
                for b in c:
                    if not isinstance(b, dict):
                        continue
                    t = b.get("type")
                    if t == "text":
                        cat[who] += len(b.get("text") or "") // CHARS_PER_TOKEN
                    elif t == "thinking":
                        cat["thinking"] += (len(b.get("thinking") or "")
                                            // CHARS_PER_TOKEN)
                    elif t == "tool_use":
                        cat["tool_use"] += (len(json.dumps(b.get("input") or ""))
                                            // CHARS_PER_TOKEN)
                    elif t == "tool_result":
                        cc = b.get("content")
                        cat["tool_result"] += (len(cc if isinstance(cc, str)
                                                   else json.dumps(cc))
                                               // CHARS_PER_TOKEN)
                    elif t == "image":
                        imgs += 1
                        cat["images"] += _IMAGE_EST_TOKENS
    # Anchor the system+tools PAIR to the measured overhead when the session gave
    # us one; apportion it by the constants' own ratio (the split is unmeasurable
    # — see the note above them) so the two still sum to exactly what was
    # measured. A session with no usable usage record (nothing answered yet, or
    # arithmetic that came out non-positive) falls back to the flat constants.
    flat = _SYSTEM_EST_TOKENS + _TOOLS_EST_TOKENS
    if overhead and overhead > 0:
        sys_tok = int(round(_SYSTEM_EST_TOKENS * (overhead / float(flat))))
        tools_tok = overhead - sys_tok
    else:
        sys_tok, tools_tok = _SYSTEM_EST_TOKENS, _TOOLS_EST_TOKENS
    slices = [
        # "est" marks a slice NOT derived from this session's bytes.
        {"key": "system", "label": "system prompt", "tokens": sys_tok,
         "est": True},
        {"key": "tools", "label": "tool definitions", "tokens": tools_tok,
         "est": True},
        {"key": "user", "label": "user messages", "tokens": cat["user"]},
        {"key": "assistant", "label": "assistant", "tokens": cat["assistant"]},
        {"key": "tool_use", "label": "tool calls", "tokens": cat["tool_use"]},
        {"key": "tool_result", "label": "tool results", "tokens": cat["tool_result"]},
        {"key": "thinking", "label": "thinking", "tokens": cat["thinking"]},
        {"key": "images", "label": "images", "tokens": cat["images"],
         "count": imgs, "est": True},
    ]
    # real after-prune: reuse the SAME slimmers the prune engine uses, so the
    # survivor estimate matches what `prune` would actually reclaim — duplicate
    # file reads (tool results), superseded edits (tool calls), and unsigned
    # thinking. Each category's tokens are subtracted from the slice it shrinks.
    reclaim = {"tool_result": 0, "tool_use": 0, "thinking": 0}
    cmap = {"dup_reads": "tool_result", "superseded": "tool_use",
            "thinking": "thinking"}
    try:
        from fable import slimmers
        for c in slimmers.analyze_session(path).get("categories", []):
            sk = cmap.get(c.get("key"))
            if sk:
                reclaim[sk] += c.get("tokens", 0)
    except Exception:
        pass
    for s in slices:
        s["pruned"] = max(0, s["tokens"] - reclaim.get(s["key"], 0))
    total = sum(s["tokens"] for s in slices)
    pruned_total = sum(s["pruned"] for s in slices)
    return {"session": session, "total": total,
            "pruned_total": pruned_total, "reclaimable": total - pruned_total,
            "reclaim_by": reclaim, "slices": slices}


ROUTES["/api/context-composition"] = api_context_composition


_BENCH_CACHE = {"t": 0.0, "data": None}


def _significant_terms(title):
    """The distinctive words of a title — >3 chars, de-duped, first 8.
    Factored out so BOTH benchmark arms can query with the SAME terms."""
    seen, out = set(), []
    for w in re.findall(r"[A-Za-z0-9]+", title or ""):
        wl = w.lower()
        if len(w) > 3 and wl not in seen:
            seen.add(wl)
            out.append(w)
        if len(out) >= 8:
            break
    return out


def _fts_or_query(title):
    """OR-of-significant-title-terms — a fast FTS probe that actually matches the
    card (a full-title AND over stopwords matches nothing)."""
    out = ['"%s"' % w for w in _significant_terms(title)]
    return " OR ".join(out) if out else None


def api_benchmark(db_path, params):
    """Live self-supervised retrieval quality: sample cards, query each by its own
    distinctive title terms, check whether fable's FTS ranks that card in the
    top-k. recall@1 / recall@5 / MRR. Direct FTS-bm25 (fast), cached ~1h. Additive."""
    import time as _t
    now = _t.time()
    if _BENCH_CACHE["data"] and now - _BENCH_CACHE["t"] < 3600:
        return _BENCH_CACHE["data"]
    conn = fdb.connect(db_path)
    r1 = r5 = n = 0
    mrr = 0.0
    try:
        rows = conn.execute(
            "SELECT prompt_id, title FROM cards WHERE title IS NOT NULL "
            "AND length(title) > 12 ORDER BY RANDOM() LIMIT 60").fetchall()
        for pid, title in rows:
            q = _fts_or_query(title)
            if not q:
                continue
            n += 1
            try:
                raw = [x[0] for x in conn.execute(
                    "SELECT prompt_id FROM fts WHERE fts MATCH ? "
                    "ORDER BY rank LIMIT 30", (q,)).fetchall()]
            except Exception:
                continue
            hits = []                       # dedup records → unique threads, top-5
            for h in raw:
                if h not in hits:
                    hits.append(h)
                if len(hits) >= 5:
                    break
            rank = (hits.index(pid) + 1) if pid in hits else 0
            if rank == 1:
                r1 += 1
            if rank:
                r5 += 1
                mrr += 1.0 / rank
    finally:
        conn.close()
    n = n or 1
    data = {"recall_at_1": round(100.0 * r1 / n, 1),
            "recall_at_5": round(100.0 * r5 / n, 1),
            "mrr": round(100.0 * mrr / n, 1), "n": n}
    # ── HYBRID arm (additive fields; the four above keep their exact meaning and
    # shape for both dashboards). The loop above measures RAW FTS-bm25, which is
    # NOT the path recall.search() serves: that one fuses bm25 with card-embedding
    # cosine and now rewards agreement between them. Benchmarking only the lexical
    # arm meant the ranking users actually get was never observed — so any tuning
    # of the fusion was flying blind. Smaller sample: search() is ~0.7-1s/query
    # against ~4ms for the raw FTS probe, and this is cached an hour. ──
    _BENCH_CACHE.update(t=now, data=data)   # publish the FAST numbers first
    _start_hybrid_arm(db_path, rows)        # …then measure the hybrid path
    return data


_HYBRID_RUNNING = {"on": False}


def _start_hybrid_arm(db_path, rows):
    """Measure the HYBRID path in the BACKGROUND, merging into the cached result.

    This used to run inline, and that was a real defect: hydrate() in the v2
    dashboard is one Promise.all with a SINGLE forceUpdate, so the slowest
    endpoint gates the entire first paint. Twenty real recall.search() calls
    measured ~1.8s each (~36s total, far worse under load) — which left the whole
    dashboard sitting on seed values for the better part of a minute on any cold
    cache, i.e. after every restart. The FTS numbers are already published by the
    caller before this starts; the hybrid_* fields simply appear on a later poll.
    Consumers must therefore treat them as OPTIONAL, never assume they exist."""
    if _HYBRID_RUNNING["on"]:
        return
    _HYBRID_RUNNING["on"] = True

    def work():
        try:
            from fable import recall as _rc
            h1 = h5 = hn = 0
            hmrr = 0.0
            for pid, title in rows[:20]:
                # SAME terms the FTS arm probes with. Passing the raw title made
                # this arm un-comparable: recall.search's own _fts_query keeps
                # every word, so the query arrived diluted with stopwords ("vs",
                # "for", "21") while the FTS arm queried only the distinctive
                # ones. The gap that produced measured query construction, not
                # ranking — the exact thing this arm exists to isolate.
                terms = _significant_terms(title)
                if not terms:
                    continue
                try:
                    hits = _rc.search(db_path, " ".join(terms), limit=5,
                                      semantic=True)
                except Exception:
                    continue
                hn += 1
                order = [h.get("prompt_id") for h in hits]
                rank = (order.index(pid) + 1) if pid in order else 0
                if rank == 1:
                    h1 += 1
                if rank:
                    h5 += 1
                    hmrr += 1.0 / rank
            cur = _BENCH_CACHE.get("data")
            if hn and isinstance(cur, dict):
                cur.update(hybrid_recall_at_1=round(100.0 * h1 / hn, 1),
                           hybrid_recall_at_5=round(100.0 * h5 / hn, 1),
                           hybrid_mrr=round(100.0 * hmrr / hn, 1),
                           hybrid_n=hn)
        except Exception:
            pass      # best-effort; the live gauges must never depend on this
        finally:
            _HYBRID_RUNNING["on"] = False

    threading.Thread(target=work, daemon=True,
                     name="fable-benchmark-hybrid").start()


ROUTES["/api/benchmark"] = api_benchmark


_FREE_MODELS_CACHE = {"t": 0.0, "data": None}


def api_models_free(db_path, params):
    """Which OpenRouter models are FREE right now, live from their catalogue.

    Exists because the free tier churns: gpt-oss-120b:free, qwen3-coder:free,
    nex-n2-pro:free, deepseek-chat-v3.1:free and llama-3.3-70b:free were all
    retired to paid-only, and the hardcoded rotation kept hammering a dead slug
    (111,703 failures on gpt-oss-120b alone) because nothing ever asked the
    catalogue what was actually still free. A hardcoded list cannot track a
    moving tier — this can.

    Filters on PRICE (prompt and completion both 0), not on the ':free' suffix,
    so a slug that quietly went paid can never be presented as free. Cached ~1h;
    returns {"models": [...], "error": ...} and never raises."""
    import json as _json
    import time as _t
    import urllib.request
    from fable import openrouter as _or
    now = _t.time()
    if _FREE_MODELS_CACHE["data"] and now - _FREE_MODELS_CACHE["t"] < 3600:
        return _FREE_MODELS_CACHE["data"]
    out = {"models": [], "fetched_at": None, "error": None}
    zero_priced = set()          # primes the guard's cache — see the end
    try:
        req = urllib.request.Request(
            "https://openrouter.ai/api/v1/models",
            headers={"User-Agent": "fable/models-free"})
        with urllib.request.urlopen(req, timeout=20) as r:
            cat = _json.loads(r.read().decode("utf-8"))
        for m in (cat.get("data") or []):
            pr = m.get("pricing") or {}
            try:
                if float(pr.get("prompt", 1)) != 0 or \
                        float(pr.get("completion", 1)) != 0:
                    continue
            except (TypeError, ValueError):
                continue
            mid = m.get("id") or ""
            zero_priced.add(mid)      # every survivor of the price filter
            # text-out only: the catalogue's zero-priced set also contains audio
            # / image preview models (lyria etc) that cannot card a transcript.
            arch = m.get("architecture") or {}
            outs = arch.get("output_modalities") or ["text"]
            if "text" not in outs:
                continue
            out["models"].append({
                "id": mid, "name": m.get("name"),
                "context_length": m.get("context_length"),
                # Answered by the SAME predicate the guard uses, so this list can
                # never offer a model chat() would then refuse. (It used to key
                # off the ':free' suffix independently, which marked genuinely
                # zero-priced slugs like openrouter/free as unusable.)
                "usable": True,
            })
        out["models"].sort(key=lambda x: -(x.get("context_length") or 0))
        out["fetched_at"] = _t.strftime("%Y-%m-%dT%H:%M:%S")
        # Prime the no-paid guard with the prices we just downloaded. Without
        # this, openrouter.is_free_model() would fetch the same catalogue again
        # into its own cache — and worse, if that second fetch failed it would
        # fall back to the ':free' suffix and refuse a model this list had just
        # advertised as usable. One download, one source of truth.
        if zero_priced:
            _or._FREE_IDS.update(t=_t.time(), ids=frozenset(zero_priced))
    except Exception as e:                    # offline / rate-limited / DNS
        out["error"] = "could not reach the OpenRouter catalogue: %s" % (
            str(e)[:120],)
    _FREE_MODELS_CACHE.update(t=now, data=out)
    return out


ROUTES["/api/models/free"] = api_models_free


def api_activity(db_path, params):
    """Per-day archive activity for the recall-density heatmap — the REAL span, no
    hardcoding. Threads per calendar day from threads.first_ts, plus the date range
    and session count. Additive, read-only."""
    conn = fdb.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT substr(first_ts, 1, 10) AS d, COUNT(*) FROM threads "
            "WHERE first_ts IS NOT NULL GROUP BY d ORDER BY d").fetchall()
        sessions = conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
    finally:
        conn.close()
    by_day = [{"date": d, "count": c} for d, c in rows if d]
    span = 0
    if by_day:
        import datetime as _dt
        span = (_dt.date.fromisoformat(by_day[-1]["date"])
                - _dt.date.fromisoformat(by_day[0]["date"])).days + 1
    return {"start": by_day[0]["date"] if by_day else None,
            "end": by_day[-1]["date"] if by_day else None,
            "span_days": span, "sessions": sessions, "by_day": by_day}


ROUTES["/api/activity"] = api_activity


def post_log(db_path, body):
    """UI / external log ingestion → fable's structured log feed (so client-side
    events + errors surface in /api/logs, the logbook, and the future Logs page).
    Additive; never raises (log_event swallows its own failures)."""
    from fable import logs
    logs.log_event(db_path, (body.get("source") or "ui")[:24],
                   (body.get("level") or "info")[:12],
                   (body.get("event") or "event")[:80],
                   str(body.get("detail") or "")[:500],
                   session=body.get("session"), project=body.get("project"))
    return {"ok": True}


def post_prune_slim(db_path, body):
    """Apply per-category slimming to a session's live transcript — syncs the
    immutable full-fat vault first (that IS the backup) and gates parity, then
    rewrites with stubbed blocks and reindexes. No v0/vN seal is written.
    Refuses an actively-written file (<60s) unless force."""
    import time as _t
    from fable import slimmers
    if not body.get("confirm"):
        raise ValueError("apply requires confirm: true")
    session = body.get("session")
    if not session:
        raise ValueError("session required")
    live = _live_path(db_path, session)
    if (_t.time() - os.path.getmtime(live) < 60) and not body.get("force"):
        raise ValueError("session looks ACTIVE (modified <60s ago) — "
                         "/exit it in Claude Code first, or pass force")
    return slimmers.apply_session(live, body.get("categories") or [],
                                  db_path=db_path,
                                  force=bool(body.get("force")))


POST_ROUTES = {
    "/api/curate/plan": post_curate_plan,
    "/api/curate/apply": post_curate_apply,
    "/api/surgery/plan": post_surgery_plan,
    "/api/surgery/apply": post_surgery_apply,
    "/api/prune/plan": post_prune_plan,
    "/api/prune/slim": post_prune_slim,
    "/api/prune/apply": post_prune_apply,
    # /api/cards/* is registered further down, once the parallel job pool that
    # implements it has been defined.
    "/api/settings": post_settings,
    "/api/setup": post_setup,
    "/api/facts": post_facts,
    "/api/session/meta": post_session_meta,
    "/api/compose": post_compose,
}


# ── parallel card-backfill pool ───────────────────────────────────────────
# Up to MAX_PARALLEL jobs run at once (same provider in practice — the sidebar
# picks one). Each job is independently run / pause / stop / cancel. Pausing a
# running job frees its slot so the next queued job starts — the parallel cap
# is hard. This replaced an earlier single-worker, DB-queue-drain runner, whose
# now-unreachable definitions were deleted.
#
# The job queue that runner kept in the DB went with it: cards.enqueue_job /
# pop_job / remove_job / request_pause / clear_pause now have no caller outside
# tests/test_backfill_queue.py. They are left in cards.py because that queue is
# a cross-process control surface (a CLI run and this server share one DB) — but
# nothing here drives it any more, so treat it as unwired, not as live state.
# cards.request_stop / clear_stop / read_backfill_state ARE still live: run_cards
# consults the stop flag itself, and _run_job clears it before each job.
import itertools as _it
MAX_PARALLEL = 3
_JOBS = {}
_JOB_SEQ = _it.count(1)
_POOL_LOCK = threading.Lock()


def _t_now():
    import time as _t
    return _t.time()


def _job_pub(j):
    return {k: j.get(k) for k in (
        "id", "project", "session", "provider", "model", "label",
        "candidates", "status", "done", "total", "generated", "failed",
        "error", "started", "finished", "rate_limited")}


def _run_job(jid):
    from fable import cards as _c
    j = _JOBS.get(jid)
    if not j:
        return
    db = j["_db"]
    j["started"] = _t_now()
    # the legacy GLOBAL DB stop flag makes run_cards exit on its first loop
    # iteration — the pool stops jobs individually via should_stop, so clear it
    try:
        _c.clear_stop(db)
    except Exception:
        pass
    try:
        stats = _c.run_cards(
            db, project=j["project"], session=j["session"],
            provider=j["provider"], model=j["model"],
            recard=j.get("recard", False),
            abort_after=4, backoff_schedule=(0,),
            on_state=lambda s: j.update(s),
            should_stop=lambda: j["_pause"] or j["_stop"] or j["_cancel"])
        j["generated"] = stats.get("generated", j.get("generated", 0))
        j["failed"] = stats.get("failed", j.get("failed", 0))
        errs = stats.get("errors") or []
        j["_rate"] = any(any(k in str(e).lower() for k in
                         ("429", "rate", "quota", "limit")) for e in errs)
        if stats.get("aborted") and errs:
            last = errs[-1]
            j["error"] = str(last.get("error") if isinstance(last, dict)
                             else last)[:160]
    except Exception as e:
        msg = str(e)
        j["_rate"] = any(k in msg.lower()
                         for k in ("429", "rate", "quota", "limit"))
        j["error"] = _friendly_error(msg)
        if not j["_rate"]:
            j["status"] = "error"
    finally:
        j["finished"] = _t_now()
        gen = j.get("generated") or 0
        if j.get("_cancel"):
            _JOBS.pop(jid, None)
        elif j["_stop"]:
            j["status"] = "stopped"
        elif j["_pause"]:
            j["status"] = "paused"
        elif j.get("_rate"):
            j["status"] = "paused"
            j["rate_limited"] = True
            j["error"] = ("rate-limited (HTTP 429 / quota) — paused; "
                          "resume when the quota resets")
        elif j.get("status") == "error":
            pass                                    # an exception already set it
        elif gen == 0 and (j.get("failed") or 0) > 0:
            j["status"] = "error"                   # ran but carded nothing
            if not j.get("error"):
                j["error"] = "all cards failed — check the provider (Logs)"
        else:
            j["status"] = "done"
            if j.get("recard"):
                global RECARD_DONE
                RECARD_DONE = {"at": j["finished"], "n": gen}
                try:                       # auto-flip the switch back off
                    c = fdb.connect(db)
                    c.execute("INSERT OR REPLACE INTO meta(key, value) "
                              "VALUES('recard_mode','0')")
                    c.commit()
                    c.close()
                except Exception:
                    pass
        _schedule(db)


def _schedule(db_path):
    with _POOL_LOCK:
        running = sum(1 for x in _JOBS.values() if x["status"] == "running")
        for j in sorted((x for x in _JOBS.values()
                         if x["status"] == "queued"), key=lambda x: x["id"]):
            if running >= MAX_PARALLEL:
                break
            j["status"] = "running"
            running += 1
            threading.Thread(target=_run_job, args=(j["id"],),
                             daemon=True).start()


def post_cards_run(db_path, body):
    from fable.cards import run_cards
    from fable.providers import PROVIDERS
    project = body.get("project") or None
    session = body.get("session") or None
    provider = body.get("provider") or "openrouter"
    model = body.get("model") or None
    if provider not in PROVIDERS:
        raise ValueError(f"provider must be one of {PROVIDERS}")
    LAST_PROVIDER[0] = provider
    # an explicit {recard:true} (the "re-card all now" button) always re-cards;
    # otherwise the Settings switch governs whether a run replaces existing cards
    recard = bool(body.get("recard")) or _recard_mode(db_path)
    dry = run_cards(db_path, project=project, session=session,
                    dry_run=True, recard=recard)
    if not dry["candidates"]:
        raise ValueError("no uncarded threads ≥200 tokens in scope — "
                         "short threads (<200 tok) are skipped by design")
    label = (f"session {session[:8]}" if session else (project or "all"))
    if recard:
        label = "re-card " + label
    jid = next(_JOB_SEQ)
    _JOBS[jid] = {"id": jid, "_db": db_path, "project": project,
                  "session": session, "provider": provider, "model": model,
                  "label": label, "candidates": dry["candidates"],
                  "recard": recard,
                  "status": "queued", "done": 0, "total": dry["candidates"],
                  "generated": 0, "failed": 0, "error": None,
                  "started": None, "finished": None,
                  "_pause": False, "_stop": False, "_cancel": False}
    _schedule(db_path)
    return {"queued": True, "id": jid, "label": label,
            "candidates": dry["candidates"], "started": _JOBS[jid]["status"]
            == "running"}


# ── live carding: an INDEPENDENT worker that cards new threads as you work.
#    It does NOT use the bulk pool (_JOBS) and "stop all" never touches it —
#    it cards directly via run_cards and reports through LIVE_STATE. ──
LAST_PROVIDER = ["openrouter"]
# `fails`/`ok` are rolling counters, not a single last-outcome flag. With only a
# flag, ONE success wiped the error and the UI showed a healthy carder that was
# failing 86% of the time (measured: 209 warn vs 35 info in a day, status
# reported as "carding", last_error null).
LIVE_STATE = {"active": True, "status": "idle", "last_card": None,
              "last_error": None, "fails": 0, "ok": 0}
RECARD_DONE = None  # {"at","n"} when a re-card pass finishes — for the UI toast


def _recard_mode(db_path) -> bool:
    """Settings toggle: when on, a backfill run REPLACES existing cards."""
    try:
        c = fdb.connect(db_path)
        row = c.execute(
            "SELECT value FROM meta WHERE key='recard_mode'").fetchone()
        c.close()
        return bool(row and row[0] == "1")
    except Exception:
        return False


def _carder_reason(err) -> str:
    """A sentence, not a repr. The raw entry is a dict whose `error` holds the
    provider's own message, so the panel was showing
    {'prompt_id': '...', 'error': "no JSON object in response: '……………"} - all
    noise before the one fact that matters."""
    msg = err
    if isinstance(err, dict):
        msg = err.get("error") or err.get("message") or err
    msg = str(msg)
    low = msg.lower()
    if "no json object" in low:
        return "the model returned no JSON (it is not answering in the card format)"
    if "429" in low or "rate" in low or "quota" in low:
        return "rate-limited or out of quota"
    if "timeout" in low or "timed out" in low:
        return "the provider timed out"
    return msg[:160]


def _live_card_loop(db_path):
    import time as _t
    from fable.cards import run_cards
    while True:
        _t.sleep(15)
        try:
            if not LIVE_STATE["active"]:
                LIVE_STATE["status"] = "off"
                continue
            conn = fdb.connect(db_path)
            row = conn.execute(
                "SELECT t.session_id FROM threads t "
                "LEFT JOIN cards c ON c.prompt_id = t.prompt_id "
                "WHERE c.prompt_id IS NULL AND t.est_tokens >= 200 "
                "GROUP BY t.session_id "
                "ORDER BY MAX(t.last_ts) DESC LIMIT 1").fetchone()
            conn.close()
            if not row:
                LIVE_STATE["status"] = "idle"
                continue
            LIVE_STATE["status"] = "carding"
            stats = run_cards(db_path, session=row[0],
                              provider=LAST_PROVIDER[0],
                              abort_after=2, backoff_schedule=(0,))
            errs = stats.get("errors") or []
            rate = any(any(k in str(e).lower() for k in
                       ("429", "rate", "quota", "limit")) for e in errs)
            if stats.get("generated"):
                LIVE_STATE.update(status="active", last_card=_t.time(),
                                  last_error=None, fails=0,
                                  ok=LIVE_STATE.get("ok", 0) + 1)
                # Close UNCONDITIONALLY on success. This used to be gated on
                # LIVE_STATE having been "failing", but that flag is in-memory
                # and a serve restart resets it - so the first success after a
                # restart left the incident open forever. Observed live: the
                # panel read "carder ... is STILL down" while 18 of 20 cards
                # were succeeding. The ledger outlives the process; the flag
                # does not, so recovery must be judged by the ledger.
                # close_incident is already a no-op when nothing is open.
                try:
                    from fable import incidents as _inc
                    _inc.close_incident(db_path, "carder",
                                        "a later run produced cards again",
                                        "self")
                except Exception:
                    pass
            elif rate:
                LIVE_STATE.update(status="rate-limited",
                                  last_error="rate-limited / quota",
                                  fails=LIVE_STATE.get("fails", 0) + 1)
            elif errs:
                # WAS: status="idle" - a run where every card FAILED TO PARSE
                # reported "nothing to do" and discarded stats["errors"]
                # entirely, so a carder failing all day looked healthy. A run
                # that had work and produced nothing is a FAILURE, and the
                # reason has to travel with it.
                n = LIVE_STATE.get("fails", 0) + 1
                why = _carder_reason(errs[0])
                LIVE_STATE.update(status="failing", fails=n, last_error=why)
                if n == 1 or n % 10 == 0:
                    try:
                        from fable import logs as _lg
                        _lg.log_event(db_path, "carder", "error",
                                      "carding is failing", "%s (failure #%d)"
                                      % (why, n))
                    except Exception:
                        pass
                if n >= 2:
                    try:
                        from fable import incidents as _inc
                        _inc.open_incident(db_path, "carder", why,
                                           {"model": LAST_PROVIDER[0]})
                    except Exception:
                        pass
            else:
                LIVE_STATE["status"] = "idle"
        except Exception as e:
            LIVE_STATE.update(status="error", last_error=str(e)[:120],
                              fails=LIVE_STATE.get("fails", 0) + 1)


def post_cards_job(db_path, body):
    """Per-job control: action = pause | resume | stop | cancel."""
    jid = int(body.get("id", 0))
    action = body.get("action")
    j = _JOBS.get(jid)
    if not j:
        return {"ok": False, "reason": "no such job"}
    if action == "pause":
        j["_pause"] = True
        if j["status"] == "queued":
            j["status"] = "paused"
    elif action == "resume":
        if j["status"] in ("paused", "stopped", "error"):
            j.update(_pause=False, _stop=False, _cancel=False,
                     status="queued", error=None, started=None,
                     finished=None)
            _schedule(db_path)
    elif action == "stop":
        j["_stop"] = True
        if j["status"] != "running":
            j["status"] = "stopped"
    elif action == "cancel":
        j["_cancel"] = True
        if j["status"] != "running":
            _JOBS.pop(jid, None)
    else:
        raise ValueError("action must be pause|resume|stop|cancel")
    return {"ok": True}


def post_cards_stop(db_path, body):
    """Global stop — cancel every BULK job + clear the queue. Does NOT touch
    live carding, which is an independent worker."""
    for j in list(_JOBS.values()):
        j["_cancel"] = True
        if j["status"] != "running":
            _JOBS.pop(j["id"], None)
    return {"stopped": True}


def post_cards_pause(db_path, body):
    """Global pause — pause every job (running ones free their slots)."""
    for j in _JOBS.values():
        j["_pause"] = True
        if j["status"] == "queued":
            j["status"] = "paused"
    return {"paused": True}


def post_cards_resume(db_path, body):
    for j in _JOBS.values():
        if j["status"] in ("paused", "stopped", "error"):
            j.update(_pause=False, _stop=False, _cancel=False,
                     status="queued", error=None, started=None,
                     finished=None)
    _schedule(db_path)
    return {"resumed": True}


def post_cards_dequeue(db_path, body):       # back-compat alias → cancel by id
    return post_cards_job(db_path, {"id": body.get("id") or body.get("index"),
                                    "action": "cancel"})


def api_backfill_progress(db_path, params):
    import time as _time
    jobs = [_job_pub(j) for j in sorted(_JOBS.values(), key=lambda x: x["id"])]
    rc = sum(1 for j in jobs if j["status"] == "running")
    qc = sum(1 for j in jobs if j["status"] in ("queued", "paused"))
    done = sum(j.get("done") or 0 for j in jobs if j["status"] == "running")
    total = sum(j.get("total") or 0 for j in jobs if j["status"] == "running")
    out = {"jobs": jobs, "max_parallel": MAX_PARALLEL,
           "running": rc > 0, "running_count": rc, "queued_count": qc,
           "done": done, "total": total,
           "generated": sum(j.get("generated") or 0 for j in jobs),
           "failed": sum(j.get("failed") or 0 for j in jobs),
           "live": dict(LIVE_STATE),
           "recard_done": RECARD_DONE,
           "queue": [j for j in jobs
                     if j["status"] in ("queued", "paused")]}
    # ── legacy top-level fields (API COMPAT for BOTH UIs): the old dashboard.html
    # reads bf.eta_seconds/provider/model/external at the top level and the
    # redesign reads bf.eta_seconds; the Gen-1 single-worker shape emitted them,
    # the pool dropped them (regression). Mirror the running job so neither UI
    # breaks — purely additive, no existing field changes shape. ──
    run = next((j for j in jobs if j["status"] == "running"), None)
    out["provider"] = (run or {}).get("provider")
    out["model"] = (run or {}).get("model")
    out["external"] = False
    out["paused"] = any(j["status"] == "paused" for j in jobs)
    eta = None
    if run and run.get("started") and done:
        rate = done / max(_time.time() - run["started"], 1)
        eta = int((total - done) / max(rate, 1e-6))
    out["eta_seconds"] = eta
    return out


# register the handlers defined below the route dicts — /api/cards/* needs the
# parallel job pool above, so it can only be bound here.
POST_ROUTES["/api/embeddings/restart"] = post_embeddings_restart
POST_ROUTES["/api/mute"] = post_mute
POST_ROUTES["/api/proxy"] = post_proxy
POST_ROUTES["/api/log"] = post_log
POST_ROUTES["/api/cards/run"] = post_cards_run
POST_ROUTES["/api/cards/stop"] = post_cards_stop
POST_ROUTES["/api/cards/pause"] = post_cards_pause
POST_ROUTES["/api/cards/resume"] = post_cards_resume
POST_ROUTES["/api/cards/dequeue"] = post_cards_dequeue
POST_ROUTES["/api/cards/job"] = post_cards_job
POST_ROUTES["/api/tags/promote"] = post_tags_promote
POST_ROUTES["/api/tags/snap"] = post_tags_snap
POST_ROUTES["/api/skills/detect"] = post_skills_detect
POST_ROUTES["/api/skills/triage"] = post_skills_triage
POST_ROUTES["/api/skills/build"] = post_skills_build
POST_ROUTES["/api/tags/blacklist"] = post_tags_blacklist
POST_ROUTES["/api/tags/autopromote"] = post_tags_autopromote
POST_ROUTES["/api/card-drops/triage"] = post_card_drops_triage
POST_ROUTES["/api/receipts/undo"] = post_receipts_undo
POST_ROUTES["/api/tasks/rebuild"] = post_tasks_rebuild
POST_ROUTES["/api/tasks/meta"] = post_tasks_meta
POST_ROUTES["/api/rules/triage"] = post_rules_triage
POST_ROUTES["/api/rules/recluster"] = post_rules_recluster
POST_ROUTES["/api/rules/defragment"] = post_rules_defragment
ROUTES["/api/backfill"] = api_backfill_progress


def _heal_stale(db_path, exc) -> bool:
    """A live transcript that grew since indexing is the normal state of
    the CURRENT session — re-index just that file and let the caller
    retry, instead of surfacing an error the user must fix by hand."""
    path = getattr(exc, "path", None)
    if not path or not os.path.exists(path):
        return False
    conn = fdb.connect(db_path)
    try:
        row = conn.execute(
            "SELECT immutable FROM files WHERE path = ?", (path,)).fetchone()
    finally:
        conn.close()
    if row and row[0]:
        return False  # immutable vault files should never drift — real error
    try:
        from fable.extract import fts_extract_fn
        from fable.indexer import index_vault
        index_vault(db_path, [], live_file=path, extract_fn=fts_extract_fn)
        return True
    except Exception:
        return False


class Handler(BaseHTTPRequestHandler):
    db_path = "fable.db"

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path in ("/", "/index.html"):
            try:
                with open(DASHBOARD, "rb") as f:
                    body = f.read()
                self._send(200, body, "text/html; charset=utf-8")
            except OSError:
                self._send(500, b"dashboard.html missing", "text/plain")
            return
        if parsed.path == "/ui" or parsed.path.startswith("/ui/"):
            # the new "Fable Recall Modular" UI — served ALONGSIDE the old
            # dashboard (still at /), reading the SAME /api/* surface. Static
            # files live in fable/ui/; the entry loads siblings by ./ relative
            # path, so it must be served from a trailing-slash base (/ui/).
            if parsed.path == "/ui":
                self.send_response(301)
                self.send_header("Location", "/ui/")
                self.end_headers()
                return
            from urllib.parse import unquote
            rel = unquote(parsed.path[len("/ui/"):]) or UI_ENTRY
            safe = os.path.normpath(os.path.join(UI_DIR, rel))
            if not (safe == UI_DIR or safe.startswith(UI_DIR + os.sep)) \
                    or not os.path.isfile(safe):
                self._send(404, b'{"error":"not found"}', "application/json")
                return
            ctype = {".js": "text/javascript; charset=utf-8",
                     ".css": "text/css; charset=utf-8",
                     ".json": "application/json", ".svg": "image/svg+xml",
                     ".html": "text/html; charset=utf-8"}.get(
                         os.path.splitext(safe)[1], "application/octet-stream")
            if safe.endswith(".dc.html"):
                ctype = "text/html; charset=utf-8"
            with open(safe, "rb") as f:
                self._send(200, f.read(), ctype)
            return
        if parsed.path == "/mcp":
            self._send(405, b'{"jsonrpc":"2.0","id":null,"error":'
                       b'{"code":-32600,"message":"MCP transport is POST-only"}}',
                       "application/json")
            return
        if parsed.path == "/api/logs/stream":      # SSE push — not a JSON route
            return self._stream_logs(parse_qs(parsed.query))
        fn = ROUTES.get(parsed.path)
        if fn is None:
            self._send(404, b'{"error":"not found"}', "application/json")
            return
        from fable.recall import StaleIndexError
        try:
            try:
                payload = fn(self.db_path, parse_qs(parsed.query))
            except StaleIndexError as e:
                # live transcripts grow constantly — re-index and retry once
                if not _heal_stale(self.db_path, e):
                    raise
                payload = fn(self.db_path, parse_qs(parsed.query))
            self._send(200, json.dumps(payload).encode(),
                       "application/json")
        except (KeyError, ValueError, FileNotFoundError, RuntimeError) as e:
            self._send(400, json.dumps({"error": f"{type(e).__name__}: {e}"}).encode(),
                       "application/json")
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass                                   # client gone — _send logged it
        except Exception as e:                     # never a silent stderr trace
            self._log_unexpected("GET", parsed.path, e)
            self._send(500, json.dumps({"error": "internal error"}).encode(),
                       "application/json")

    def _handle_mcp(self):
        """Stateless MCP Streamable-HTTP transport — same tools as `fable mcp`
        (stdio), but hosted in the dashboard. OPT-IN: returns 403 unless enabled
        in Settings (it exposes every tool over HTTP). The per-session stdio MCP
        Claude uses is separate and unaffected. Delegates to mcp.handle()."""
        from fable import mcp as _mcp
        if not _http_mcp_on(self.db_path):
            self._send(403,
                       b'{"jsonrpc":"2.0","id":null,"error":{"code":-32000,'
                       b'"message":"HTTP MCP is disabled. Enable it in the '
                       b'dashboard Settings (the stdio MCP is unaffected)."}}',
                       "application/json")
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            payload = json.loads(self.rfile.read(length) or b"{}")
        except Exception:
            self._send(400, b'{"jsonrpc":"2.0","id":null,"error":'
                       b'{"code":-32700,"message":"parse error"}}',
                       "application/json")
            return
        msgs = payload if isinstance(payload, list) else [payload]
        replies = [r for r in (_mcp.handle(self.db_path, m) for m in msgs)
                   if r is not None]
        if not replies:                       # all notifications → 202, no body
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = json.dumps(replies[0] if len(replies) == 1
                          else replies).encode()
        self._send(200, body, "application/json")

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path == "/mcp":
            return self._handle_mcp()
        fn = POST_ROUTES.get(parsed.path)
        if fn is None:
            self._send(404, b'{"error":"not found"}', "application/json")
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length) or b"{}")
            payload = fn(self.db_path, body)
            self._send(200, json.dumps(payload).encode(),
                       "application/json")
        except ValueError as e:
            # expected user-facing validation guard (nothing to do / session
            # active / bad input) — clean 400, no traceback noise in errors.log
            self._send(400, json.dumps({"error": str(e)}).encode(),
                       "application/json")
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass                                   # client gone — _send logged it
        except Exception as e:
            self._log_unexpected("POST", parsed.path, e)
            self._send(400, json.dumps(
                {"error": f"{type(e).__name__}: {e}"}).encode(),
                "application/json")

    def _send(self, status, body, ctype):
        try:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            # the client closed the socket before we finished writing — benign
            # (a refreshed tab, a timed-out poll). A clean logged line, NEVER a
            # stderr traceback.
            try:
                from fable import logs
                # DEBUG, not warn. This fires when a browser aborts an
                # in-flight request - a refreshed tab, a superseded poll, a
                # closed EventSource - which the comment above already calls
                # benign. At warn it reached the notification panel and sat
                # beside real failures, which is exactly how an alert surface
                # becomes noise people stop reading. Still recorded, so a SPIKE
                # is diagnosable in the log feed; just not alarming.
                logs.log_event(self.db_path, "serve", "debug", "client disconnect",
                               "%s %s" % (getattr(self, "command", "?"), self.path))
            except Exception:
                pass

    def _log_unexpected(self, method, path, exc):
        """Loud, structured logging for an UNEXPECTED handler error — to the live
        log (Logs lens) AND errors.log. The opposite of a silent swallow."""
        import traceback
        tb = traceback.format_exc()
        try:
            from fable import logs
            logs.log_event(self.db_path, "serve", "error",
                           "%s %s — %s" % (method, path, type(exc).__name__),
                           tb[-1800:])
        except Exception:
            pass
        try:
            with open(os.path.join(os.path.dirname(os.path.abspath(self.db_path)),
                                   "errors.log"), "a") as fh:
                fh.write("\n=== %s %s ===\n%s\n" % (method, path, tb))
        except OSError:
            pass

    def _stream_logs(self, params):
        """SSE — push new log events as they land (text/event-stream). The server
        polls the table and writes each new batch to the client, so the browser
        gets a real push and needs no setInterval (which a background tab
        throttles, the cause of the 'looks frozen until refresh' behaviour).
        Resumes from Last-Event-ID on reconnect; 30-min cap, then EventSource
        auto-reconnects. Exits cleanly when the client closes the socket."""
        import time
        from fable import logs

        def _p(k):
            v = params.get(k)
            return (v[0] if v else None) or None
        level, source = _p("level"), _p("source")
        try:
            since = float(self.headers.get("Last-Event-ID") or _p("since") or 0)
        except (TypeError, ValueError):
            since = 0.0
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "keep-alive")
            self.send_header("X-Accel-Buffering", "no")     # don't buffer (proxies)
            self.end_headers()
            if since <= 0:                          # don't replay history on connect
                latest = logs.read_events(self.db_path, 0, limit=1,
                                          refresh_aggregates=False)["events"]
                since = latest[0]["epoch"] if latest else 0.0
            deadline = time.time() + 1800
            last_beat = time.time()
            while time.time() < deadline:
                # this poll fires every second per connected tab and uses ONLY the
                # new rows, so it must never force the whole-table aggregates to be
                # recomputed (read_events memoises them — see logs._aggregates).
                evs = logs.read_events(self.db_path, since_epoch=since, limit=200,
                                       level=level, source=source,
                                       refresh_aggregates=False)["events"]
                if evs:
                    since = evs[0]["epoch"]
                    self.wfile.write(("id: %s\ndata: %s\n\n"
                                      % (since, json.dumps(evs))).encode())
                    self.wfile.flush()
                    last_beat = time.time()
                elif time.time() - last_beat > 15:
                    self.wfile.write(b": ping\n\n")     # keep the connection warm
                    self.wfile.flush()
                    last_beat = time.time()
                time.sleep(1.0)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError,
                OSError):
            pass                                    # client closed — stop cleanly
        except Exception:
            pass

    def log_message(self, *a):
        pass

    def handle_one_request(self):
        # Browsers reset keep-alive / EventSource sockets constantly (tab close,
        # refresh, SSE reconnect). The raw_requestline read then raises and
        # ThreadingHTTPServer dumps a full traceback per reset — pure noise.
        # These are benign client disconnects, not server errors: close quietly.
        try:
            super().handle_one_request()
        except (ConnectionError, TimeoutError):
            self.close_connection = True


_DISCOVER_INTERVAL = 20  # seconds; cheap file-set check each tick


def _project_files():
    import glob
    import os
    from fable.discover import DEFAULT_PROJECTS_DIR
    try:
        d = DEFAULT_PROJECTS_DIR
        # top-level session files PLUS sub-agent transcripts (separate files
        # under <session>/subagents/) so the loop notices new sub-agent work
        return (set(glob.glob(os.path.join(d, "*", "*.jsonl"))) |
                set(glob.glob(os.path.join(d, "*", "*", "subagents", "*.jsonl"))))
    except OSError:
        return set()


def _discover_loop(db_path):
    """Keep the Map fresh while serving WITHOUT pegging a core. A brand-new
    project/session in ~/.claude/projects gets indexed automatically, but the
    EXPENSIVE part — discover() runs a full-corpus index_terms rebuild every
    time — fires ONLY when a new session FILE appears, not every tick. (The old
    version called discover() every 20s, so it rebuilt all terms every 20s and
    pinned the serve process at ~95% CPU, starving the live carder.) Existing
    sessions' incremental growth is handled by the live tail-index hook;
    embed_cards runs each tick but is a no-op unless the carder made new cards."""
    import time as _t
    seen = _project_files()
    boot = True
    ticks = 0
    while True:
        try:
            # Apply anything the hooks queued. They append to a file instead of
            # writing to SQLite, because a hook is a short-lived process inside
            # Claude Code's 30s budget and would otherwise block on the single
            # writer lock THIS loop is holding (measured: an 8.30s INSERT whose
            # COMMIT took 0.00s). Draining here costs nothing — nobody is waiting.
            try:
                from fable import spool
                n = spool.drain(db_path)
                if n:
                    logs.log_event(db_path, "spool", "info",
                                   "applied %d queued hook write(s)" % n)
            except Exception:
                pass
            now = _project_files()
            fresh = now - seen
            new_main = [f for f in fresh if "/subagents/" not in f]
            new_sub = [f for f in fresh if "/subagents/" in f]
            first_loop = boot                 # capture before discover resets it
            newsess = boot or bool(new_main)
            if newsess:                       # a NEW session file → full discover
                from fable.discover import discover
                discover(db_path)             # also re-scans every subagents/ dir
                seen = now
                boot = False
            elif new_sub:                     # only new sub-agent transcripts in a
                import os                      # live session → index just those
                from fable.indexer import index_vault   # (cheap; no full re-thread)
                from fable.extract import fts_extract_fn
                for f in new_sub:
                    sid = os.path.basename(os.path.dirname(os.path.dirname(f)))
                    try:
                        index_vault(db_path, [], live_file=f,
                                    extract_fn=fts_extract_fn,
                                    session_id=sid, rebuild=False)
                    except Exception:
                        pass
                seen = now
                try:
                    from fable import logs
                    logs.log_event(db_path, "discover", "info",
                                   "indexed %d new sub-agent transcript(s)"
                                   % len(new_sub))
                except Exception:
                    pass
            from fable.embeddings import embed_cards, backend
            if backend():
                embed_cards(db_path)          # incremental; no-op when nothing new
            ticks += 1
            # refresh the blast-radius graph on a new session, and every ~5 min
            # so the re-card's growing decisions/files enter it (3s, negligible)
            # ── embedding supervisor ──────────────────────────────────
            # A crashed embedder is SILENT: search keeps answering, just worse.
            # Probe every ~10 min (30 ticks x 20s) with a real embed, and
            # recycle the daemon after two consecutive failures - one failure
            # can be a transient timeout, two is a pattern. Every transition is
            # logged so a recovery is as visible as a crash.
            if ticks % 30 == 0:
                try:
                    from fable import embeddings as _emb
                    from fable import logs as _logs
                    was = _emb._HEALTH.get("ok")
                    from fable import incidents as _inc
                    if not _emb.probe():
                        why = str(_emb._HEALTH.get("error") or "unavailable")[:200]
                        _inc.open_incident(db_path, "semantic search", why)
                        if _emb._HEALTH.get("fails", 0) >= 2:
                            _logs.log_event(db_path, "embeddings", "warn",
                                            "embedder down - recycling ollama", why)
                            out = _emb.restart_daemon()
                            _logs.log_event(
                                db_path, "embeddings",
                                "info" if out.get("ok") else "error",
                                "ollama recycled" if out.get("ok")
                                else "ollama still down after restart",
                                str(out.get("hint") or out.get("reason") or "")[:200])
                            if out.get("ok"):
                                # the ACTION is the point: without it the user
                                # cannot tell a self-healing system from a lucky
                                # one, or know whether the automation earns its keep
                                _inc.close_incident(
                                    db_path, "semantic search",
                                    "recycled the ollama daemon (%s)"
                                    % (out.get("action") or "restart"), "auto")
                    else:
                        # same restart-orphan reasoning as the carder above:
                        # never gate recovery on in-memory state
                        if was is False:
                            _logs.log_event(db_path, "embeddings", "info",
                                            "semantic search recovered", "")
                        _inc.close_incident(db_path, "semantic search",
                                            "the backend started answering again",
                                            "self")
                except Exception:
                    pass
            if newsess or ticks % 15 == 0:
                from fable.graph import build_edges
                build_edges(db_path)
            # task-ledger refresh — the carder keeps adding idea/feature items, so the
            # materialized backlog drifts (it once froze at a stale 8-project / 2.3k-task
            # snapshot). Re-materialize on a new session and every ~30 min so the Tasks
            # page stays current. DELETE+INSERT preserves the task_meta edit overlay.
            if newsess or ticks % 90 == 0:
                try:
                    from fable import tasktime
                    tasktime.materialize(db_path)
                except Exception:
                    pass
            # durability tick — ONCE shortly after boot (a serve that was down
            # comes back to guaranteed coverage), then every ~30 min: fat-sync any
            # session whose records still lack an immutable copy, then refresh the
            # compressed fat snapshot. Both idempotent + skip-unchanged. Guarded on
            # free disk — a copy-only sweep on a full disk errors (a past gotcha).
            if first_loop or ticks % 90 == 0:
                try:
                    import shutil as _sh
                    from fable import logs
                    free_gb = _sh.disk_usage(db_path).free / 1e9
                    if free_gb < 2:
                        logs.log_event(db_path, "vault", "warn",
                                       "durability tick skipped — low disk",
                                       "%.1f GB free" % free_gb)
                    else:
                        from fable.discover import sweep_vault
                        from fable import fat as _fat
                        sw = sweep_vault(db_path, dry_run=False)
                        snap = _fat.snapshot(db_path)
                        logs.log_event(
                            db_path, "vault", "info", "durability tick",
                            "vaulted %d session(s) · snapshot %d new / %d skip"
                            % (sw.get("copied", 0), snap.get("backed_up", 0),
                               snap.get("skipped", 0)))
                except Exception as e:
                    try:
                        from fable import logs
                        logs.log_event(db_path, "vault", "warn",
                                       "durability tick failed", repr(e)[:160])
                    except Exception:
                        pass
        except Exception as e:
            try:
                from fable import logs
                logs.log_event(db_path, "discover", "warn",
                               "background refresh failed", repr(e)[:160])
            except Exception:
                pass
        _t.sleep(_DISCOVER_INTERVAL)


def _ensure_ollama():
    """Best-effort: fable's single `serve` command should bring embeddings up too.
    Ollama is an external daemon, so if it's down and the binary is installed, start
    it detached (it survives serve — we never kill it, it may be shared) and ensure
    the embed model is pulled. Never blocks or crashes serve boot."""
    import shutil
    import subprocess
    import time as _t
    try:
        from fable import embeddings as _emb
        if _emb.backend() == "ollama":
            # REACHABLE IS NOT HEALTHY. This used to return here on backend()
            # alone, which only checks that /api/tags answers - and that is
            # exactly how a dead embedder hid: the daemon replied, listed the
            # model, and 500'd every embed for hours while boot reported "up".
            if _emb.probe():
                return
            print("  ollama: reachable but CANNOT EMBED - recycling the daemon…")
            out = _emb.restart_daemon()
            print("  ollama: %s" % ("recovered" if out.get("ok")
                                    else "still down - " + str(out.get("hint") or out.get("reason"))[:120]))
            return
        if not shutil.which("ollama"):
            print("  ollama: not installed — semantic search/embeddings stay off")
            return
        print("  ollama: down — starting `ollama serve` (detached)…")
        subprocess.Popen(["ollama", "serve"], stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)

        def _warm():
            for _ in range(30):                          # up to ~15s for the daemon
                _t.sleep(0.5)
                if _emb.backend() == "ollama":
                    break
            else:
                print("  ollama: did not come up in time — start it manually")
                return
            model = _emb.OLLAMA_MODEL
            try:                                         # ensure the embed model exists
                out = subprocess.run(["ollama", "list"], capture_output=True,
                                     text=True, timeout=10).stdout
                if model.split(":")[0] not in out:
                    print(f"  ollama: pulling {model} (first run)…")
                    subprocess.run(["ollama", "pull", model], timeout=600)
                print("  ollama: up — embeddings + semantic search live")
            except Exception:
                pass
        threading.Thread(target=_warm, daemon=True).start()
    except Exception as e:
        print(f"  ollama: ensure skipped ({str(e)[:50]})")


def serve(db_path: str, port: int = 8765, open_browser: bool = True):
    from fable import paths, proxy
    port = proxy.find_free_port(port)          # 8765 busy → next free (auto-config)
    handler = type("BoundHandler", (Handler,), {"db_path": db_path})
    httpd = ThreadingHTTPServer(("127.0.0.1", port), handler)
    port = httpd.server_port
    try:                                       # so the statusline + SessionStart
        paths.save_config({"serve_port": port})  # ensure-up find the real port
    except Exception:
        pass
    try:                                       # self-heal: reconcile() historically
        from fable import cards                #   wiped the kind='card' FTS index,
        conn = fdb.connect(db_path)            #   killing card-only (scout) search.
        cov = conn.execute("SELECT COUNT(*) FROM fts WHERE kind='card'").fetchone()[0]
        tot = conn.execute("SELECT COUNT(*) FROM cards").fetchone()[0]
        conn.close()
        if tot and cov < tot * 0.9:            # backfill once (single-writer here)
            n = cards.reindex_cards_fts(db_path)
            print(f"  card-fts: backfilled {n} cards into the search index (was {cov})")
    except Exception as e:
        print(f"  card-fts: self-heal skipped ({str(e)[:60]})")
    url = f"http://127.0.0.1:{port}"
    print(f"fable dashboard: {url}  (db: {db_path})  Ctrl-C to stop")
    _ensure_ollama()                           # single command → embeddings up too
    threading.Thread(target=_live_card_loop, args=(db_path,),
                     daemon=True).start()
    threading.Thread(target=_discover_loop, args=(db_path,),
                     daemon=True).start()
    # pre-build the Time-travel file list in the background so the picker is ready
    # before the user opens it — the request handler never runs the slow vault scan
    _FT_FILELIST["computing"] = True
    threading.Thread(target=_compute_file_list, args=(db_path,),
                     daemon=True).start()
    if open_browser:
        import webbrowser
        threading.Timer(0.3, webbrowser.open, args=(url,)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


def cmd_serve(args):
    fdb.connect(args.db).close()  # fail fast if index missing
    return serve(args.db, port=args.port, open_browser=not args.no_browser)
