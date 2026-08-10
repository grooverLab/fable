"""Recall + graph (read-only) — parallel extraction of the six GET handlers
that used to live inline in fable/serve.py:

    /api/search   /api/thread   /api/context
    /api/facets   /api/timeline /api/graph

This is a PARITY extraction (see tests/test_api_recall_parity.py): every
function here is a verbatim copy of its serve.py counterpart - same name,
same signature, same body. fable/serve.py is untouched at extraction time
and keeps serving these same six routes; this module is not yet wired into
the router (see the switchover note in serve.py once it is).

Coupling notes (mirrors the reasoning in fable/api/files.py):
  - `fable.db` (as `fdb`) is a normal project import, not a serve.py
    private helper - imported directly here, same as serve.py does.
    api_thread, api_timeline, api_facets and api_graph all call
    fdb.connect(); api_search and api_context do not touch the DB directly
    (they delegate to fable.recall.search / fable.contextpack.build_context).
  - `_rows` (a 4-line dict-row helper) is a shared primitive used by
    api_thread and api_timeline here, plus eight other handlers still in
    serve.py - imported from fable.api._common, never copied.
  - `_GRAPH_CACHE` (params+freshness -> payload) is touched ONLY inside
    api_graph in the original - nothing else in serve.py reads or warms it -
    so it moves here with api_graph, not left behind.
  - fable.recall.search, fable.recall.render_thread and
    fable.contextpack.build_context are already their own modules; each
    handler imports them inline, exactly as in the original.
"""
from fable import db as fdb
from fable.api._common import _rows

_GRAPH_CACHE = {"key": None, "data": None}   # params+freshness -> payload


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


def api_context(db_path, params):
    from fable.contextpack import build_context
    return {"pack": build_context(
        db_path, (params.get("q") or [""])[0],
        budget=int((params.get("budget") or ["12000"])[0]),
        max_threads=int((params.get("n") or ["5"])[0]))}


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
