"""Skills from history — detect recurring PROCEDURES across the carded corpus and
assemble a diff-grounded BRIEF for each. fable SOURCES the brief (ground truth:
the verbatim evidence threads + the consistently-touched files + the already-mined
gotchas); Anthropic's /skill-creator AUTHORS the SKILL.md. We never reinvent the
SKILL.md format — we hand skill-creator something only fable has.

Detection is recurrence-first: a procedure done >= N times across >= M sessions
with a CONSISTENT core file-set. The file-consistency gate is what keeps junk out
— "fix a bug" recurs constantly but touches diverse files (low consistency), so it
never becomes a skill; "set up a sled crate" recurs touching the same files (high
consistency) → a real candidate. Stdlib only; reuses rules._embed_cached with
256-dim (Matryoshka) truncation so the O(n^2) cosine over ~1800 cards is ~11s.
"""
import datetime
import json
import re
from collections import Counter, defaultdict

from fable import db as fdb
from fable.rules import _embed_cached

_SKILL_DDL = """CREATE TABLE IF NOT EXISTS skill_candidates(
  slug          TEXT PRIMARY KEY,
  title         TEXT,
  project       TEXT,
  status        TEXT DEFAULT 'candidate',  -- candidate|approved|rejected|drafted|stale
  recurrence    INTEGER,
  session_count INTEGER,
  prompt_ids    TEXT,     -- JSON list, evidence threads (representative first)
  core_files    TEXT,     -- JSON list, the consistently-touched files
  consistency   REAL,
  brief         TEXT,     -- assembled markdown brief (filled on demand)
  first_seen    TEXT,
  last_seen     TEXT,
  updated_at    TEXT
)"""

_STATUSES = ("candidate", "approved", "rejected", "drafted", "stale")


def _slug(title):
    s = re.sub(r"[^a-z0-9]+", "-", (title or "").lower()).strip("-")
    return (s[:48].rstrip("-") or "skill")


def _core_files(filesets):
    """The procedure's file-PATTERN fingerprint, by BASENAME — a skill is global,
    so 'set up a sled crate' touches Cargo.toml/lib.rs/contracts.rs in EVERY
    project even though the absolute paths differ. Core = basenames appearing in
    >= half the members; consistency = |core| / avg basenames-per-member (high →
    the members ran the SAME procedure, not just similar-sounding work)."""
    bases = [[f.split("/")[-1] for f in fs] for fs in filesets]
    n = len(bases) or 1
    cnt = Counter(b for bs in bases for b in set(bs))
    core = {b for b, c in cnt.items() if c >= (n + 1) // 2}
    avg = sum(len(set(bs)) for bs in bases) / n
    return core, (len(core) / avg if avg else 0.0)


_FAIL = frozenset(("failure", "failed", "blocked", "abandoned", "error"))


def _cluster_texts(texts, conn, sim=0.82, weights=None, trunc=256):
    """Two-stage so the clusters are FULL-fidelity at truncated-dim speed:
      (1) COARSE — a greedy pass over the leading `trunc` dims PROPOSES groups. This
          is the O(n^2) cost; nomic-embed-text is Matryoshka so the head carries the
          signal and ~3x fewer mults → ~11s vs ~35s at full 768. The trunc cosine is
          slightly INFLATED, so this pass is permissive (it over-includes, never
          under-includes a real pair).
      (2) REFINE — recompute each proposed member's cosine to its seed at FULL dim
          and keep it only if >= sim. So truncation can only PROPOSE a pair; the
          FULL vector disposes. Every membership that survives is exactly as tight
          as full-768 clustering would accept — no truncation-inflated merge ever
          reaches a brief. Ejected members fall back to their own clusters so recall
          isn't sacrificed for the precision.
    No backend / < 2 texts → singletons. Returns clusters as index lists."""
    import math
    n = len(texts)
    if n < 2:
        return [[i] for i in range(n)]
    try:
        from fable import embeddings as emb
        if not emb.backend():
            return [[i] for i in range(n)]
    except Exception:
        return [[i] for i in range(n)]
    vmap = _embed_cached(conn, texts)
    full = [vmap.get(t) or [] for t in texts]
    fnrm = [math.sqrt(sum(x * x for x in v)) or 1.0 for v in full]

    def _cos(a, b, na, nb):
        return sum(x * y for x, y in zip(a, b)) / (na * nb)

    def _greedy(idxs, vecs, nrm, w):
        order = sorted(idxs, key=lambda i: -w[i])
        reps = []                   # [[seed_idx, [member idxs]]]
        for i in order:
            v, ni = vecs[i], nrm[i]
            best, bj = sim, -1
            if v:
                for j in range(len(reps)):
                    si = reps[j][0]
                    if vecs[si]:
                        c = _cos(v, vecs[si], ni, nrm[si])
                        if c >= best:
                            best, bj = c, j
            if bj >= 0:
                reps[bj][1].append(i)
            else:
                reps.append([i, [i]])
        return reps

    w = weights or [0] * n
    tvec = [v[:trunc] for v in full]
    tnrm = [math.sqrt(sum(x * x for x in v)) or 1.0 for v in tvec]
    coarse = _greedy(range(n), tvec, tnrm, w)        # (1) propose on trunc dims
    out, ejected = [], []
    for si, members in coarse:                       # (2) dispose on FULL dims
        sv, sn = full[si], fnrm[si]
        keep = [si]
        for m in members:
            if m == si:
                continue
            if full[m] and _cos(full[m], sv, fnrm[m], sn) >= sim:
                keep.append(m)
            else:
                ejected.append(m)
        out.append(keep)
    if ejected:                     # ejected get a full-dim second chance (recall);
        out += [members for _si, members in _greedy(ejected, full, fnrm, w)]
    return out                       # a lone ejected member survives as a singleton


def _retire_stale(conn, fresh_slugs):
    """Soft-retire (status='stale') any CANDIDATE-status row this detection run no
    longer produced — so the candidate list reflects the LIVE detector, not orphans
    left behind by a superseded run (detect upserts, never deletes). Touches ONLY
    status='candidate'; approved/rejected/drafted carry the user's decision and are
    never altered. Reversible: set_status(slug, 'candidate') revives one. Returns
    the count retired."""
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    rows = conn.execute(
        "SELECT slug FROM skill_candidates WHERE status='candidate'").fetchall()
    stale = [(now, r[0]) for r in rows if r[0] not in fresh_slugs]
    if stale:
        conn.executemany(
            "UPDATE skill_candidates SET status='stale', updated_at=?"
            " WHERE slug=? AND status='candidate'", stale)
    return len(stale)


def detect_candidates(db_path, min_recurrence=3, min_sessions=2, min_edits=3,
                      min_tokens=0, sim=0.82, min_consistency=0.25):
    """Cluster ALL carded threads GLOBALLY — a skill is a reusable procedure ANY
    project can use, so a procedure repeated ACROSS projects is ONE skill and the
    detector must see across projects. Pre-filter to procedure-shaped cards
    (multi-file, not a failure); `min_tokens` is an OPTIONAL precision floor —
    default 0 (off), because real procedures and noise overlap in token-space so a
    floor mostly costs recall, not time. Speed comes from _cluster_texts' 256-dim
    truncation, not from shrinking the pool. Upsert (never clobber a user's triage
    status); soft-retire (status='stale') any un-triaged candidate this run no
    longer finds, so the list tracks the live detector instead of accreting orphans
    from superseded runs. Richest first. No embedding backend → []."""
    conn = fdb.connect(db_path)
    try:
        conn.execute(_SKILL_DDL)
        rows = conn.execute(
            "SELECT c.prompt_id, c.title, c.summary, c.files, c.outcome,"
            " c.est_tokens, c.created_at, t.session_id, s.project"
            " FROM cards c JOIN threads t ON t.prompt_id = c.prompt_id"
            " LEFT JOIN sessions s ON s.session_id = t.session_id"
            " WHERE c.title IS NOT NULL AND c.title != ''"
            " AND c.files IS NOT NULL AND c.files NOT IN ('[]','')").fetchall()
        # one GLOBAL pool of procedure-shaped cards: multi-file (a procedure has
        # several steps) and not a known failure (learn from what WORKED). The
        # filters also keep the O(n^2) clustering tractable.
        items = []
        for pid, title, summary, files, outcome, tok, ts, sid, proj in rows:
            try:
                fl = [str(x) for x in (json.loads(files) if files else [])]
            except (ValueError, TypeError):
                fl = []
            if len(set(fl)) < min_edits:
                continue
            if str(outcome or "").lower() in _FAIL:
                continue
            if (tok or 0) < min_tokens:        # substantial procedure — cuts n ~9x
                continue                       # (O(n^2) clustering is the slowness)
            items.append({"pid": pid, "title": title, "summary": summary or "",
                          "files": fl, "outcome": outcome, "tok": tok or 0,
                          "ts": ts or "", "sid": sid, "proj": proj or "misc"})
        if len(items) < min_recurrence:
            return []
        out = _extract_candidates(conn, items, min_recurrence, min_sessions,
                                  min_edits, sim, min_consistency)
        # prune-stale: retire un-triaged candidates this run no longer produced so
        # the list tracks the LIVE detector — but ONLY when detection genuinely ran
        # (an embedding backend). With no backend _cluster_texts yields singletons
        # and `out` is empty; pruning then would wrongly nuke every candidate.
        try:
            from fable import embeddings as emb
            ran = bool(emb.backend())
        except Exception:
            ran = False
        if ran:
            _retire_stale(conn, {c["slug"] for c in out})
        conn.commit()
        out.sort(key=lambda c: -c["recurrence"])
        return out
    finally:
        conn.close()


def _extract_candidates(conn, items, min_recurrence, min_sessions, min_edits,
                        sim, min_consistency):
    """Cluster the GLOBAL pool of procedure-shaped cards and emit surviving
    candidates. A candidate's `project` records the SOURCE projects it was learned
    from (provenance) — the skill itself is global, usable anywhere."""
    texts = [(it["title"] + " — " + it["summary"])[:300] for it in items]
    clusters = _cluster_texts(texts, conn, sim=sim,
                              weights=[it["tok"] for it in items])
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    out = []
    for idxs in clusters:
        if len(idxs) < min_recurrence:
            continue
        members = [items[i] for i in idxs]
        sessions = {m["sid"] for m in members if m["sid"]}
        if len(sessions) < min_sessions:
            continue
        core, consistency = _core_files([m["files"] for m in members])
        if not core or consistency < min_consistency:
            continue
        edits = sorted(len(set(m["files"])) for m in members)
        if edits[len(edits) // 2] < min_edits:              # median multi-step
            continue
        rep = max(members, key=lambda m: (m["outcome"] == "success",
                                          len(set(m["files"])), m["ts"]))
        pids = [rep["pid"]] + [m["pid"] for m in members if m["pid"] != rep["pid"]]
        title = min((m["title"] for m in members), key=len)
        slug = _slug(title)
        srcprojs = ",".join(sorted({m["proj"] for m in members}))  # provenance
        first = min((m["ts"] for m in members if m["ts"]), default=now)
        last = max((m["ts"] for m in members if m["ts"]), default=now)
        conn.execute(
            "INSERT INTO skill_candidates(slug, title, project, recurrence,"
            " session_count, prompt_ids, core_files, consistency, first_seen,"
            " last_seen, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(slug) DO UPDATE SET title=excluded.title,"
            " project=excluded.project, recurrence=excluded.recurrence,"
            " session_count=excluded.session_count, prompt_ids=excluded.prompt_ids,"
            " core_files=excluded.core_files, consistency=excluded.consistency,"
            " last_seen=excluded.last_seen, updated_at=excluded.updated_at"
            " WHERE skill_candidates.status='candidate'",   # never clobber triage
            (slug, title, srcprojs, len(members), len(sessions), json.dumps(pids),
             json.dumps(sorted(core)), round(consistency, 3), first, last, now))
        out.append({"slug": slug, "title": title, "project": srcprojs,
                    "recurrence": len(members), "sessions": len(sessions),
                    "core_files": sorted(core), "prompt_ids": pids,
                    "consistency": round(consistency, 2)})
    return out


def _jl(x):
    try:
        return json.loads(x) if x else []
    except (ValueError, TypeError):
        return []


def skill_brief(db_path, slug):
    """Assemble the markdown brief — the diff-grounded input to /skill-creator.
    When/Procedure/Pitfalls/Verification + VERBATIM evidence pointers. fable
    supplies truth (the threads + files + carded gotchas); skill-creator reads the
    evidence and authors the SKILL.md. Caches the brief on the row."""
    conn = fdb.connect(db_path)
    try:
        conn.execute(_SKILL_DDL)
        row = conn.execute(
            "SELECT title, recurrence, session_count, prompt_ids, core_files"
            " FROM skill_candidates WHERE slug=?", (slug,)).fetchone()
        if not row:
            return None
        title, rec, nsess, pids_j, files_j = row
        pids, core = _jl(pids_j), _jl(files_j)
        decisions, directives, pitfalls = [], [], []
        rep_outcome = "n/a"
        seen_pit = set()
        for i, pid in enumerate(pids):
            c = conn.execute(
                "SELECT decisions, directives, gotchas, lessons, outcome"
                " FROM cards WHERE prompt_id=?", (pid,)).fetchone()
            if not c:
                continue
            dec, dirs, got, les, outcome = c
            if i == 0:
                rep_outcome = outcome or "n/a"
            decisions += _jl(dec)
            directives += _jl(dirs)
            for p in _jl(got) + _jl(les):
                k = p.strip().lower()
                if k and k not in seen_pit:
                    seen_pit.add(k)
                    pitfalls.append(p)
    finally:
        conn.close()

    L = [f"# Skill brief: {title}",
         f"_recurrence: {rec} threads · {nsess} sessions — fable sources this brief"
         " (ground truth); /skill-creator authors the SKILL.md._", "",
         "## When to use"]
    L += [f"- {w}" for w in (directives[:3] or [title])]
    L += ["", "## Procedure (ground truth — read the evidence threads verbatim)",
          f"Consistently touches: `{'`, `'.join(core)}`" if core else
          "_(file-set varies)_"]
    L += [f"- {d}" for d in decisions[:8]] or ["- _(no carded decisions; see evidence)_"]
    L += ["", "## Pitfalls"]
    L += [f"- {p}" for p in pitfalls[:8]] or ["- _(none mined)_"]
    L += ["", "## Verification", f"- representative outcome: {rep_outcome}"]
    L += ["", "## Evidence (read verbatim before authoring)"]
    L += [f'- fable_thread("{pid}"){"  ← representative" if i == 0 else ""}'
          for i, pid in enumerate(pids)]
    brief = "\n".join(L)

    conn = fdb.connect(db_path)
    try:
        conn.execute(
            "UPDATE skill_candidates SET brief=?, updated_at=? WHERE slug=?",
            (brief, datetime.datetime.now(datetime.timezone.utc).isoformat(), slug))
        conn.commit()
    finally:
        conn.close()
    return brief


def list_candidates(db_path, status=None):
    """List candidates with the triage SIGNAL a human needs to judge the SOURCE —
    the skill artifact carries no transcripts, so each candidate also reports its
    source project(s), the representative thread's ACTUAL files (full paths, so you
    can see it's e.g. an unfinished experiment's extractor), its outcome, and when
    it was last seen. That's enough to accept/reject on sight without reading a
    single thread."""
    conn = fdb.connect(db_path)
    try:
        conn.execute(_SKILL_DDL)
        q = ("SELECT slug, title, project, status, recurrence, session_count,"
             " consistency, core_files, prompt_ids, last_seen"
             " FROM skill_candidates")
        args = []
        if status:
            q += " WHERE status=?"
            args.append(status)
        else:
            q += " WHERE status != 'stale'"      # hide retired orphans of past runs
        q += " ORDER BY (status='candidate') DESC, recurrence DESC, last_seen DESC"
        rows = conn.execute(q, args).fetchall()
        cols = ["slug", "title", "project", "status", "recurrence",
                "session_count", "consistency", "core_files", "prompt_ids",
                "last_seen"]
        out = []
        for r in rows:
            d = dict(zip(cols, r))
            d["core_files"] = _jl(d["core_files"])
            d["prompt_ids"] = _jl(d["prompt_ids"])
            # the representative thread's REAL files + outcome — the source signal
            rep = d["prompt_ids"][0] if d["prompt_ids"] else None
            d["files"], d["outcome"] = [], None
            if rep:
                c = conn.execute("SELECT files, outcome FROM cards"
                                 " WHERE prompt_id=?", (rep,)).fetchone()
                if c:
                    d["files"] = _jl(c[0])
                    d["outcome"] = c[1]
            out.append(d)
    finally:
        conn.close()
    return out


def set_status(db_path, slug, status):
    if status not in _STATUSES:
        raise ValueError("status must be one of %s" % (_STATUSES,))
    conn = fdb.connect(db_path)
    try:
        conn.execute(_SKILL_DDL)
        conn.execute(
            "UPDATE skill_candidates SET status=?, updated_at=? WHERE slug=?",
            (status, datetime.datetime.now(datetime.timezone.utc).isoformat(),
             slug))
        conn.commit()
    finally:
        conn.close()
    return {"slug": slug, "status": status}


def _suggest_pack(db_path, c, score, how):
    out = dict(c)
    out["match"], out["match_by"] = round(score, 3), how
    out["brief"] = skill_brief(db_path, c["slug"])
    return out


def suggest(db_path, task, embed_floor=0.5, kw_floor=0.34):
    """Self-extension entry point: given a TASK, return the single most relevant
    EXISTING skill candidate (fast — reads the candidate table, never re-detects)
    with its brief + SOURCE signal, so an agent can ask 'do I already have a proven
    procedure for this?'. Embedding match if a backend is present, else keyword
    overlap on titles. Rejected candidates are excluded. Returns the candidate dict
    (+ 'match' score, 'match_by', 'brief') or None."""
    import math
    cands = [c for c in list_candidates(db_path) if c.get("status") != "rejected"]
    if not cands:
        return None
    try:
        from fable import embeddings as emb
        if emb.backend():
            texts = [c["title"] + " — " + " ".join(c.get("core_files") or [])
                     for c in cands]
            conn = fdb.connect(db_path)
            vm = _embed_cached(conn, texts + [task])
            conn.close()
            qv = vm.get(task) or []
            qn = math.sqrt(sum(x * x for x in qv)) or 1.0
            best, score = None, 0.0
            for c, t in zip(cands, texts):
                v = vm.get(t) or []
                if not v:
                    continue
                cos = sum(a * b for a, b in zip(qv, v)) / (
                    qn * (math.sqrt(sum(x * x for x in v)) or 1.0))
                if cos > score:
                    best, score = c, cos
            if best and score >= embed_floor:
                return _suggest_pack(db_path, best, score, "embedding")
    except Exception:
        pass
    qw = set(re.findall(r"[a-z0-9]+", task.lower()))
    best, score = None, 0.0
    for c in cands:
        tw = set(re.findall(r"[a-z0-9]+", (c["title"] or "").lower()))
        ov = len(qw & tw) / (len(tw) or 1)
        if ov > score:
            best, score = c, ov
    return _suggest_pack(db_path, best, score, "keyword") if best and score >= kw_floor else None
