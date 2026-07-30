"""Auto-Rules — mine the standing directives a user repeats to their agents.

The carder already extracts, per thread:
  - `directives`  — rules/preferences the USER stated (how they want work done)
  - `lessons` / `gotchas` — what the AGENT learned (rule-like, source-tagged)

This module clusters those by recurrence into candidate **rules**: a directive
stated >=3x across >=2 sessions becomes a candidate the user approves with one
tap in the dashboard triage. No NER, no lexical patterns — the model already
hands us clean imperatives; we just normalize lightly and count.

Phase 1 = detect + approve (this file + the triage UI). Enforcement (injecting
approved rules via hooks) is Phase 2 and lives elsewhere.

Design notes:
- The `rules` table is BOTH the computed clusters AND the user's triage decisions.
  Re-clustering refreshes counts/evidence but PRESERVES status — an approved or
  rejected rule never silently reverts to `candidate`.
- Clustering is exact-canonical (deterministic, zero-dep). Paraphrase merge via
  embeddings is a deferred optional layer (the model's output is already clean).
"""
import json
import os
import re
import datetime
from collections import defaultdict, Counter

from fable import db as fdb

# card fields that carry rule-like signal → singular source tag
_SOURCES = {"directives": "directive", "lessons": "lesson", "gotchas": "gotcha"}

# leading imperative filler peeled before clustering so "always read files" and
# "read files" land in one cluster. Conservative on purpose.
_FILLER = re.compile(
    r"^(please|always|never|make sure to|be sure to|ensure you|ensure that you|"
    r"you must|you should|you have to|do not forget to|remember to|"
    r"i want you to|i'd like you to|i would like you to)\s+", re.I)

_RULES_DDL = """CREATE TABLE IF NOT EXISTS rules(
    id INTEGER PRIMARY KEY,
    canonical_text TEXT,
    display_text TEXT,
    source TEXT DEFAULT 'directive',
    scope TEXT,
    project TEXT,
    status TEXT DEFAULT 'candidate',
    occurrence_count INTEGER,
    session_count INTEGER,
    project_count INTEGER,
    evidence TEXT,
    first_seen TEXT,
    last_seen TEXT,
    updated_at TEXT,
    UNIQUE(canonical_text, source))"""

# user-set statuses that re-clustering must never overwrite
_LOCKED = ("active", "muted", "rejected", "candidate")


def _normalize(text):
    """Light canonical form for clustering near-identical directives. The model
    already emits clean imperatives, so this stays conservative: lowercase, drop
    surrounding punctuation, collapse whitespace, peel stacked leading filler."""
    t = (text or "").strip().lower()
    t = re.sub(r"[\"'`.!?,;:()\[\]]+", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    prev = None
    while prev != t:
        prev = t
        t = _FILLER.sub("", t).strip()
    return t


def cluster(items):
    """items: iterable of (text, source, prompt_id, session_id, project, ts).
    Returns {(source, canonical): aggregate}. Pure / testable, no DB."""
    groups = defaultdict(lambda: {
        "texts": [], "pids": set(), "sessions": set(), "projects": set(),
        "first": None, "last": None, "n": 0})
    for text, source, pid, sid, proj, ts in items:
        canon = _normalize(text)
        if len(canon) < 4:
            continue
        g = groups[(source, canon)]
        g["texts"].append(text)
        g["n"] += 1
        if pid:
            g["pids"].add(pid)
        if sid:
            g["sessions"].add(sid)
        if proj:
            g["projects"].add(proj)
        if ts:
            g["first"] = ts if g["first"] is None else min(g["first"], ts)
            g["last"] = ts if g["last"] is None else max(g["last"], ts)
    return groups


def _embed_cached(conn, canons):
    """Embed each canonical text once, cached in `rule_vecs` (recompute only new
    ones). {canon: vec} for those the backend could embed."""
    import struct
    from fable import embeddings as emb
    conn.execute("CREATE TABLE IF NOT EXISTS rule_vecs("
                 "canon TEXT PRIMARY KEY, vec BLOB, dim INT)")
    uniq = list(dict.fromkeys(canons))
    have = {}
    for c in uniq:
        row = conn.execute("SELECT vec, dim FROM rule_vecs WHERE canon=?",
                           (c,)).fetchone()
        if row:
            have[c] = list(struct.unpack(f"{row[1]}f", row[0]))
    missing = [c for c in uniq if c not in have]
    for i in range(0, len(missing), 64):       # embed in chunks; tolerate failures
        chunk = missing[i:i + 64]
        try:
            vecs = emb.embed_texts(chunk)
        except Exception:
            continue
        for c, v in zip(chunk, vecs):
            have[c] = v
            conn.execute("INSERT OR REPLACE INTO rule_vecs(canon, vec, dim) "
                         "VALUES(?,?,?)", (c, struct.pack(f"{len(v)}f", *v),
                                           len(v)))
    conn.commit()
    return have


def _agglomerate(members, conn, sim=0.80):
    """Greedy semantic merge of [(canon, group)] whose embeddings are cosine
    >= sim — so paraphrases of the same rule/trap collapse into one cluster
    (rep = most-occurring member). Embeddings cached. No backend / < 2 members →
    identity. O(n^2): callers MUST keep n small (per-source or per-file), never
    the whole corpus."""
    import math
    if len(members) < 2:
        return [(c, g) for c, g in members]
    try:
        from fable import embeddings as emb
        if not emb.backend():
            return [(c, g) for c, g in members]
    except Exception:
        return [(c, g) for c, g in members]
    vecs = _embed_cached(conn, [c for c, _ in members])
    norm = {c: (math.sqrt(sum(x * x for x in v)) or 1.0)
            for c, v in vecs.items()}
    order = sorted(range(len(members)), key=lambda i: -members[i][1]["n"])
    reps = []            # [(rep_canon, rep_vec, [member indices])]
    for i in order:
        c = members[i][0]
        v = vecs.get(c)
        best, bj = sim, -1
        if v is not None:
            for j, (rc, rv, _) in enumerate(reps):
                if rv is None:
                    continue
                cos = sum(a * b for a, b in zip(v, rv)) / (norm[c] * norm[rc])
                if cos >= best:
                    best, bj = cos, j
        if bj >= 0:
            reps[bj][2].append(i)
        else:
            reps.append((c, v, [i]))
    out = []
    for _rc, _rv, idxs in reps:
        mg = {"texts": [], "pids": set(), "sessions": set(), "projects": set(),
              "first": None, "last": None, "n": 0}
        for i in idxs:
            g = members[i][1]
            mg["texts"] += g["texts"]
            mg["n"] += g["n"]
            mg["pids"] |= g["pids"]
            mg["sessions"] |= g["sessions"]
            mg["projects"] |= g["projects"]
            if g["first"]:
                mg["first"] = (g["first"] if mg["first"] is None
                               else min(mg["first"], g["first"]))
            if g["last"]:
                mg["last"] = (g["last"] if mg["last"] is None
                              else max(mg["last"], g["last"]))
        rep = members[max(idxs, key=lambda i: members[i][1]["n"])][0]
        out.append((rep, mg))
    return out


def _merge_paraphrases(groups, conn, sim=0.80):
    """Merge exact-canonical DIRECTIVE clusters that are semantic PARAPHRASES so
    'read the file before editing' and 'read each file first' count as ONE rule.
    Lessons/gotchas are left exact-canonical here — merging the whole corpus is
    O(n^2); the per-FILE precompute (rebuild_file_lessons) merges those on small
    sets instead. No backend → unchanged."""
    dirs = [(canon, g) for (src, canon), g in groups.items()
            if src == "directive"]
    if len(dirs) < 2:
        return groups
    merged = {k: v for k, v in groups.items() if k[0] != "directive"}
    for rep, g in _agglomerate(dirs, conn, sim):
        merged[("directive", rep)] = g
    return merged


# triage precedence — the survivor of a defrag merge is the most-triaged
# fragment, so the user's activation/identity is the stable anchor.
_STATUS_RANK = {"active": 4, "muted": 3, "rejected": 2, "candidate": 1,
                "subthreshold": 0}


def _embed_clusters(canons, conn, sim=0.80, weights=None):
    """Greedy single-pass agglomeration of `canons` (strings) by embedding cosine
    >= sim — returns clusters as lists of INDICES into `canons`, each seeded
    biggest-`weights`-first. No backend / < 2 → singletons. (Same kernel as
    _agglomerate, but index-level so a caller can merge its own richer rows.)"""
    import math
    n = len(canons)
    if n < 2:
        return [[i] for i in range(n)]
    try:
        from fable import embeddings as emb
        if not emb.backend():
            return [[i] for i in range(n)]
    except Exception:
        return [[i] for i in range(n)]
    vecs = _embed_cached(conn, canons)
    nrm = [(math.sqrt(sum(x * x for x in (vecs.get(c) or []))) or 1.0)
           for c in canons]
    w = weights or [0] * n
    order = sorted(range(n), key=lambda i: -w[i])
    reps = []                       # [(seed_idx, seed_vec, [member idxs])]
    for i in order:
        v = vecs.get(canons[i])
        best, bj = sim, -1
        if v is not None:
            for j, (si, sv, _) in enumerate(reps):
                if sv is None:
                    continue
                cos = sum(a * b for a, b in zip(v, sv)) / (nrm[i] * nrm[si])
                if cos >= best:
                    best, bj = cos, j
        if bj >= 0:
            reps[bj][2].append(i)
        else:
            reps.append((i, v, [i]))
    return [idxs for _si, _sv, idxs in reps]


def defragment(db_path, sim=None, source="directive"):
    """Collapse fragmented rule rows — the SAME logical rule split across multiple
    canonical_text rows (a drifted merge representative, or an approved copy plus
    a fresh candidate wave: e.g. 'read before edit' as a ×25 ACTIVE row + a ×61
    CANDIDATE row). Semantic-cluster the existing `source` rules and fold each
    cluster into ONE survivor — the MOST-TRIAGED fragment (active > muted >
    rejected > candidate > subthreshold; ties by occurrence) — so the user's
    activation is the stable anchor and weaker fragments merge into it (summed
    occurrences, unioned evidence) and are deleted. Idempotent. {merged,removed}."""
    if sim is None:                      # the dashboard-settable merge threshold
        sim = _meta_float(db_path, "rule_defrag_sim", 0.70)
    conn = fdb.connect(db_path)
    try:
        conn.execute(_RULES_DDL)
        rows = conn.execute(
            "SELECT id, canonical_text, display_text, status, occurrence_count,"
            " session_count, project_count, evidence, first_seen, last_seen"
            " FROM rules WHERE source=?", (source,)).fetchall()
        if len(rows) < 2:
            return {"merged": 0, "removed": 0}
        clusters = _embed_clusters([r[1] for r in rows], conn, sim,
                                   [r[4] or 0 for r in rows])
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        merged = removed = 0
        for idxs in clusters:
            if len(idxs) < 2:
                continue
            frags = [rows[i] for i in idxs]
            survivor = max(frags, key=lambda r: (_STATUS_RANK.get(r[3], 0),
                                                  r[4] or 0))
            occ = sum(r[4] or 0 for r in frags)        # distinct mentions → sum
            nsess = max((r[5] or 0 for r in frags), default=0)  # sets gone → max
            nproj = max((r[6] or 0 for r in frags), default=0)
            ev = set()
            for r in frags:
                try:
                    ev |= set(json.loads(r[7] or "[]"))
                except (ValueError, TypeError):
                    pass
            first = min((r[8] for r in frags if r[8]), default=survivor[8])
            last = max((r[9] for r in frags if r[9]), default=survivor[9])
            # keep the SURVIVOR's display (the activated phrasing the user knows);
            # the longest variant is often rambling (a past gotcha here).
            display = survivor[2] or max((r[2] for r in frags if r[2]),
                                         key=len, default="")
            conn.execute(
                "UPDATE rules SET display_text=?, occurrence_count=?,"
                " session_count=?, project_count=?, evidence=?, first_seen=?,"
                " last_seen=?, updated_at=? WHERE id=?",
                (display, occ, nsess, nproj, json.dumps(sorted(ev)[:20]),
                 first, last, now, survivor[0]))
            for r in frags:
                if r[0] != survivor[0]:
                    conn.execute("DELETE FROM rules WHERE id=?", (r[0],))
                    removed += 1
            merged += 1
        conn.commit()
        return {"merged": merged, "removed": removed}
    finally:
        conn.close()


def recluster(db_path, min_occ=3, min_sessions=2):
    """Read directives/lessons/gotchas from every card, cluster, upsert `rules`.
    Refreshes counts/evidence; preserves user triage status. Returns a summary."""
    conn = fdb.connect(db_path)
    try:
        conn.execute(_RULES_DDL)
        cols = [r[1] for r in conn.execute("PRAGMA table_info(cards)")]
        present = [f for f in _SOURCES if f in cols]
        if not present:
            return {"clusters": 0, "candidates": 0, "scanned_cards": 0}

        sess_of = dict(conn.execute("SELECT prompt_id, session_id FROM threads"))
        cwd = dict(conn.execute("SELECT session_id, project FROM sessions"))
        wp = {}
        try:
            from fable import tasktime
            wp = tasktime.work_projects(db_path, conn)
        except Exception:
            pass

        items, scanned = [], 0
        sel = "prompt_id, created_at, " + ", ".join(present)
        for row in conn.execute(f"SELECT {sel} FROM cards"):
            pid, ts = row[0], row[1]
            sid = sess_of.get(pid)
            proj = wp.get(sid) or cwd.get(sid)
            has = False
            for i, field in enumerate(present):
                blob = row[2 + i]
                if not blob or blob in ("[]", ""):
                    continue
                try:
                    lst = json.loads(blob) or []
                except (ValueError, TypeError):
                    continue
                for text in lst:
                    items.append((str(text), _SOURCES[field], pid, sid, proj, ts))
                    has = True
            scanned += 1 if has else 0

        groups = cluster(items)
        groups = _merge_paraphrases(groups, conn)   # merge directive paraphrases
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        candidates = 0
        written = 0
        for (source, canon), g in groups.items():
            occ, nsess, nproj = g["n"], len(g["sessions"]), len(g["projects"])
            is_cand = occ >= min_occ and nsess >= min_sessions
            if is_cand:
                candidates += 1
            scope = "global" if nproj >= 2 else "project"
            project = None if scope == "global" else next(iter(g["projects"]), None)
            display = max(g["texts"], key=len) if g["texts"] else canon
            evidence = json.dumps(sorted(g["pids"])[:20])
            prev = conn.execute(
                "SELECT status FROM rules WHERE canonical_text=? AND source=?",
                (canon, source)).fetchone()
            if prev:
                # keep user's status; only auto-promote subthreshold→candidate
                status = prev[0]
                if status == "subthreshold" and is_cand:
                    status = "candidate"
                # PRESERVE scope/project — they are user-selectable (the global↔
                # project toggle) and must survive the recluster-on-read, so the
                # auto value is only a one-time default set at INSERT below.
                conn.execute(
                    "UPDATE rules SET display_text=?, status=?,"
                    " occurrence_count=?, session_count=?, project_count=?,"
                    " evidence=?, last_seen=?, updated_at=? "
                    "WHERE canonical_text=? AND source=?",
                    (display, status, occ, nsess, nproj,
                     evidence, g["last"], now, canon, source))
            else:
                conn.execute(
                    "INSERT INTO rules(canonical_text, display_text, source, scope,"
                    " project, status, occurrence_count, session_count,"
                    " project_count, evidence, first_seen, last_seen, updated_at)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (canon, display, source, scope, project,
                     "candidate" if is_cand else "subthreshold",
                     occ, nsess, nproj, evidence, g["first"], g["last"], now))
            written += 1
            if written % 50 == 0:
                conn.commit()      # release the write lock every ~50 clusters
        conn.commit()
        summary = {"clusters": len(groups), "candidates": candidates,
                   "scanned_cards": scanned}
    finally:
        conn.close()
    # collapse paraphrase rule rows into one (anchored to the most-triaged
    # fragment) so the falter map shows one rule with TRUE recurrence, not the
    # drifted-canonical fragments a recluster can otherwise create.
    summary["defragmented"] = defragment(db_path).get("removed", 0)
    return summary


_KEYS = ["id", "canonical_text", "display_text", "source", "scope", "project",
         "status", "occurrence_count", "session_count", "project_count",
         "evidence", "first_seen", "last_seen"]


def read_rules(db_path, include_subthreshold=False):
    """Return clustered rules (candidates/active first), with status summary."""
    conn = fdb.connect(db_path)
    try:
        conn.execute(_RULES_DDL)
        q = ("SELECT id, canonical_text, display_text, source, scope, project,"
             " status, occurrence_count, session_count, project_count,"
             " evidence, first_seen, last_seen FROM rules")
        if not include_subthreshold:
            q += " WHERE status != 'subthreshold'"
        q += " ORDER BY occurrence_count DESC, session_count DESC"
        rows = conn.execute(q).fetchall()
        by_status = dict(Counter(
            r[0] for r in conn.execute("SELECT status FROM rules")))
    finally:
        conn.close()
    rules = []
    for r in rows:
        d = dict(zip(_KEYS, r))
        d["evidence"] = json.loads(d["evidence"] or "[]")
        rules.append(d)
    return {"rules": rules, "by_status": by_status,
            "sources": dict(Counter(d["source"] for d in rules))}


def _meta_int(db_path, key, default):
    """Read an integer setting from the meta table (the dashboard Settings store)."""
    try:
        conn = fdb.connect(db_path)
        try:
            row = conn.execute(
                "SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        finally:
            conn.close()
        return int(row[0]) if row and row[0] not in (None, "") else default
    except Exception:
        return default


def _meta_float(db_path, key, default):
    """Read a float setting from the meta table (the dashboard Settings store)."""
    try:
        conn = fdb.connect(db_path)
        try:
            row = conn.execute(
                "SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        finally:
            conn.close()
        return float(row[0]) if row and row[0] not in (None, "") else default
    except Exception:
        return default


def recurring_lessons(db_path, threshold, cap=10):
    """The agent's most-recurring learned lessons, for SessionStart injection.

    Source is `file_lessons` (the per-file precompute), NOT the `rules` table:
    rules only EXACT-dedupes lessons/gotchas, so their recurrence never exceeds
    ~2; file_lessons merges paraphrases per file and carries the real cross-file
    recurrence (up to 15×). Deduped here by canonical form so the same lesson
    across many files collapses to one line. Only lessons seen MORE than
    `threshold` times are returned (the UI-configurable bar)."""
    try:
        conn = fdb.connect(db_path)
        try:
            rows = conn.execute(
                "SELECT text, recurrence FROM file_lessons WHERE recurrence > ? "
                "ORDER BY recurrence DESC", (int(threshold),)).fetchall()
        finally:
            conn.close()
    except Exception:
        return []
    # collapse the few dominant lesson THEMES so the block shows DISTINCT advice
    # (not five paraphrases of "read before editing"). Unknown themes fall back to
    # a first-words key so only true paraphrases merge.
    def _theme(n):
        if re.search(r"read", n) and re.search(r"edit|writ|modif|patch|chang", n):
            return "read-before-edit"
        if re.search(r"\b(build|compil|tsc|cargo|py_compile|typecheck|lint)", n):
            return "build-check"
        if re.search(r"\b(test|pytest|jest|spec|coverage)", n):
            return "test-after-change"
        return None
    seen, out = set(), []
    for txt, rec in rows:
        t = (txt or "").strip()
        if len(t) < 12:
            continue
        n = _normalize(t)
        k = _theme(n) or " ".join(n.split()[:6])
        if k in seen:
            continue
        seen.add(k)
        out.append((t, rec))
        if len(out) >= cap:
            break
    return out


def render_rules(db_path, project=None):
    """Phase 2 — ENFORCEMENT. The injectable SessionStart block: (1) the ACTIVE
    user-approved standing rules (directives the user repeated + approved), and
    (2) the agent's top RECURRING LESSONS above the user's threshold — fed back
    so the agent obeys them from turn one. Returns '' if there's nothing to say."""
    try:
        active = [r for r in read_rules(db_path).get("rules", [])
                  if r.get("status") == "active"]
    except Exception:
        active = []
    if project:
        # global-scope rules inject everywhere; project-scope rules only when the
        # current project matches their origin (the user's manual scope choice)
        active = [r for r in active
                  if (r.get("scope") or "global") == "global"
                  or project.lower() in (r.get("project") or "").lower()]
    active.sort(key=lambda r: -(r.get("occurrence_count") or 0))
    # the recurrence bar is set from the dashboard Settings (meta.rule_recur);
    # default 2 → surface lessons seen more than twice
    threshold = _meta_int(db_path, "rule_recur", 2)
    lessons = recurring_lessons(db_path, threshold)
    if not active and not lessons:
        return ""
    lines = ["<fable-rules>"]
    if active:
        lines.append("STANDING RULES you set across past sessions and approved — "
                     "follow them as if stated this session; they are not optional:")
        for r in active:
            txt = (r.get("display_text") or r.get("canonical_text") or "").strip()
            if txt:
                n = r.get("occurrence_count") or 0
                lines.append(f"- {txt}" + (f"  (you've said this {n}×)" if n else ""))
    if lessons:
        lines.append(
            f"RECURRING LESSONS the agent has learned the hard way (auto-surfaced, "
            f"each seen more than {threshold}× across your work) — apply them:")
        for txt, rec in lessons:
            lines.append(f"- {txt}  (×{rec})")
    lines.append("</fable-rules>")
    return "\n".join(lines)


_FILE_LESSONS_DDL = """CREATE TABLE IF NOT EXISTS file_lessons(
  file_base   TEXT,
  text        TEXT,
  source      TEXT,
  recurrence  INTEGER,
  sessions    INTEGER,
  updated_at  TEXT,
  PRIMARY KEY(file_base, text))"""


def rebuild_file_lessons(db_path, min_recurrence=2):
    """Background precompute for the pre-edit hook. Per file, SEMANTIC-merge its
    gotchas/lessons (small N per file → the O(n^2) merge is cheap, unlike the
    14k-cluster corpus) and store the ones that recur across >= min_recurrence
    distinct threads. The hook then fast-READS file_lessons — no live embeddings.
    Idempotent; commits per file so it never holds the write lock across the
    whole corpus."""
    conn = fdb.connect(db_path)
    try:
        conn.execute(_FILE_LESSONS_DDL)
        cols = [r[1] for r in conn.execute("PRAGMA table_info(cards)")]
        fields = [f for f in ("gotchas", "lessons") if f in cols]
        if not fields or "files" not in cols:
            return {"files": 0, "lessons": 0}
        sess_of = dict(conn.execute("SELECT prompt_id, session_id FROM threads"))
        by_file = defaultdict(list)
        sel = "prompt_id, files, " + ", ".join(fields)
        for row in conn.execute("SELECT " + sel + " FROM cards"):
            pid = row[0]
            try:
                files = json.loads(row[1] or "[]") or []
            except (ValueError, TypeError):
                continue
            bases = {os.path.basename(str(f)).strip().lower()
                     for f in files if str(f).strip()}
            if not bases:
                continue
            for i in range(len(fields)):
                try:
                    lst = json.loads(row[2 + i] or "[]") or []
                except (ValueError, TypeError):
                    continue
                for text in lst:
                    for b in bases:
                        by_file[b].append((str(text), "trap", pid,
                                           sess_of.get(pid), None, None))
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        nfiles = nlessons = 0
        for base, items in by_file.items():
            if len(items) < min_recurrence:
                continue
            members = [(canon, g) for (_s, canon), g in cluster(items).items()]
            keep = [(max(g["texts"], key=len), len(g["pids"]) or g["n"],
                     len(g["sessions"]))
                    for _rep, g in _agglomerate(members, conn)
                    if (len(g["pids"]) or g["n"]) >= min_recurrence]
            conn.execute("DELETE FROM file_lessons WHERE file_base=?", (base,))
            for text, recur, nsess in keep:
                conn.execute(
                    "INSERT OR REPLACE INTO file_lessons(file_base, text, source,"
                    " recurrence, sessions, updated_at) VALUES(?,?,?,?,?,?)",
                    (base, text, "trap", recur, nsess, now))
                nlessons += 1
            if keep:
                nfiles += 1
            conn.commit()                          # per file — release the lock
        return {"files": nfiles, "lessons": nlessons}
    finally:
        conn.close()


def file_lessons(db_path, file_path, min_recurrence=2, limit=4):
    """The 'where the model falters HERE' signal for the pre-edit hook — recurring
    traps tied to ONE file. A FAST read of the precomputed `file_lessons` table
    (rebuild_file_lessons does the semantic clustering in the background); never
    clusters or embeds on the read path."""
    base = os.path.basename(str(file_path)).strip().lower()
    if not base:
        return []
    conn = fdb.connect(db_path)
    try:
        conn.execute(_FILE_LESSONS_DDL)
        rows = conn.execute(
            "SELECT text, source, recurrence, sessions FROM file_lessons"
            " WHERE file_base=? AND recurrence>=? ORDER BY recurrence DESC"
            " LIMIT ?", (base, min_recurrence, limit)).fetchall()
    finally:
        conn.close()
    return [{"text": t, "source": s, "recurrence": r, "sessions": n}
            for t, s, r, n in rows]


def language_lessons(db_path, file_path, min_recurrence=3, limit=3, exclude=None):
    """The same-LANGUAGE tail for the pre-edit hook: strong recurring lessons from
    OTHER files sharing this file's extension, so a py_compile / cargo build / tsc
    trap fires even on a file with no history of its own. Skips the universal
    'read-before-edit' theme (already in <fable-rules>) to leave room for the
    language-SPECIFIC signal; key-deduped; kept SMALL — banner-blindness guard."""
    base = os.path.basename(str(file_path)).strip().lower()
    ext = os.path.splitext(base)[1]
    if not ext or len(ext) > 6:
        return []
    conn = fdb.connect(db_path)
    try:
        conn.execute(_FILE_LESSONS_DDL)
        rows = conn.execute(
            "SELECT text, source, recurrence, sessions FROM file_lessons"
            " WHERE file_base LIKE ? AND file_base<>? AND recurrence>=?"
            " ORDER BY recurrence DESC LIMIT 120",
            ("%" + ext, base, int(min_recurrence))).fetchall()
    finally:
        conn.close()
    seen = set(exclude or ())
    out = []
    for t, s, r, n in rows:
        norm = _normalize(t or "")
        # read-before-edit is universal (already in the rules block); the language
        # tail's job is the language-specific traps, so skip that theme here
        if re.search(r"read", norm) and re.search(r"edit|writ|modif|patch", norm):
            continue
        key = " ".join(norm.split()[:7])
        if key in seen:
            continue
        seen.add(key)
        out.append({"text": t, "source": s, "recurrence": r, "sessions": n})
        if len(out) >= limit:
            break
    return out


def render_file_lessons(db_path, file_path, min_recurrence=2):
    """Injectable pre-edit block — the recurring traps THIS file has cost before
    (exact match) PLUS a small same-LANGUAGE tail (strong traps from other files of
    the same extension), so the model gets the right lesson for the task at the
    moment of risk. '' when neither has anything (no nagging on clean files). The
    ACTIVATION half of the learning loop: extract (carder) -> synthesise
    (file_lessons) -> fire at the moment of risk."""
    try:
        items = file_lessons(db_path, file_path, min_recurrence=min_recurrence)
    except Exception:
        items = []
    exact_keys = {" ".join(_normalize(it["text"]).split()[:7]) for it in items}
    try:
        lang = language_lessons(db_path, file_path, exclude=exact_keys)
    except Exception:
        lang = []
    if not items and not lang:
        return ""
    base = os.path.basename(str(file_path))
    ext = os.path.splitext(base)[1].lstrip(".") or "code"
    lines = ['<fable-lessons file="%s">' % base]
    if items:
        lines.append("RECURRING here — you or a past session hit these editing this "
                     "file before; don't repeat them:")
        for it in items:
            tag = "trap" if it["source"] == "gotcha" else "lesson"
            lines.append("- [%s ×%d] %s" % (tag, it["recurrence"], it["text"]))
    if lang:
        lines.append("ALSO recurring across your .%s work — apply if relevant:" % ext)
        for it in lang:
            tag = "trap" if it["source"] == "gotcha" else "lesson"
            lines.append("- [%s ×%d] %s" % (tag, it["recurrence"], it["text"]))
    lines.append("</fable-lessons>")
    return "\n".join(lines)


def falter_map(db_path, limit=20, min_sessions=2):
    """The 'where the model falters' synthesis — the recurring corrections and
    traps that span MULTIPLE sessions, ranked by session-spread then frequency.
    This is what turns the learning ARCHIVE into a feedback signal: the systematic
    blind spots (not one-offs), and crucially each one's `activated` flag — a
    high-recurrence falter that is NOT yet active is a loop left open. Reads the
    precomputed rules table (fast). Covers directives (user corrections) and the
    model's own gotchas/lessons."""
    conn = fdb.connect(db_path)
    try:
        conn.execute(_RULES_DDL)
        rows = conn.execute(
            "SELECT id, source, display_text, status, occurrence_count,"
            " session_count FROM rules WHERE session_count >= ?"
            " AND occurrence_count >= 2"
            " ORDER BY session_count DESC, occurrence_count DESC",
            (min_sessions,)).fetchall()
    finally:
        conn.close()
    out = [{"id": i, "source": s, "text": t, "status": st, "occurrences": o,
            "sessions": n, "activated": st == "active"}
           for i, s, t, st, o, n in rows]
    return out[:limit]


def triage(db_path, rule_id, action, text=None, scope=None):
    """Apply a triage action to one rule. Persists across re-clustering."""
    status_for = {"approve": "active", "reject": "rejected", "mute": "muted",
                  "candidate": "candidate"}
    conn = fdb.connect(db_path)
    try:
        conn.execute(_RULES_DDL)
        if action in status_for:
            conn.execute("UPDATE rules SET status=? WHERE id=?",
                         (status_for[action], rule_id))
        elif action == "edit":
            sets, args = [], []
            if text is not None:
                sets.append("display_text=?")
                args.append(text)
            if scope in ("global", "project"):
                sets.append("scope=?")
                args.append(scope)
            if sets:
                args.append(rule_id)
                conn.execute(f"UPDATE rules SET {', '.join(sets)} WHERE id=?",
                             args)
        else:
            raise ValueError(f"unknown action: {action}")
        conn.commit()
        return {"ok": True}
    finally:
        conn.close()
