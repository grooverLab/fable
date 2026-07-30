"""Discover and index every Claude Code project: live transcripts from
~/.claude/projects plus backup vault generations from pruner backup roots.

Read-only with respect to everything it scans — the only thing written is
the fable index database.
"""
import datetime
import glob
import json
import os
import shutil
from pathlib import Path
from typing import List, Optional

from fable import db as fdb
from fable.extract import fts_extract_fn
from fable.indexer import index_vault, rebuild_threads, reconcile
from fable.terms import index_terms

DEFAULT_PROJECTS_DIR = os.path.join(
    os.environ.get("CLAUDE_CONFIG_DIR", os.path.expanduser("~/.claude")),
    "projects")
# vault read-roots come from fable.paths.backup_roots() — no hardcoded paths.


def project_label(dirname: str) -> str:
    """'-Users-x-Desktop-...-PineScript' -> 'PineScript' (fallback: as-is)."""
    seg = dirname.rstrip("-").rsplit("-", 1)[-1]
    return seg or dirname


def project_from_cwd(jsonl_path: str, max_lines: int = 40) -> Optional[str]:
    """Real project name = basename of the session's cwd (stored verbatim in
    records). The encoded dir name is lossy — Claude Code replaces BOTH '/' and
    '_' with '-', so '…-00-opus-pocus' can't be split back to 'opus-pocus'. The
    cwd is exact; this is the reliable source for the sidebar label."""
    try:
        with open(jsonl_path) as f:
            for i, line in enumerate(f):
                if i > max_lines:
                    break
                if '"cwd"' not in line:
                    continue
                try:
                    cwd = json.loads(line).get("cwd")
                except json.JSONDecodeError:
                    continue
                if cwd:
                    return os.path.basename(cwd.rstrip("/")) or None
    except OSError:
        pass
    return None


def is_fable_generated(jsonl_path: str, max_lines: int = 30) -> bool:
    """Defense-in-depth against indexing our own card-generation sessions:
    every fable prompt carries a FABLE-GENERATED marker."""
    try:
        with open(jsonl_path) as f:
            for i, line in enumerate(f):
                if i > max_lines:
                    break
                if "FABLE-GENERATED" in line:
                    return True
    except OSError:
        pass
    return False


def session_title(jsonl_path: str, max_lines: int = 200) -> Optional[str]:
    title = None
    try:
        with open(jsonl_path) as f:
            for i, line in enumerate(f):
                if i > max_lines:
                    break
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if obj.get("type") == "custom-title":
                    title = obj.get("customTitle")
    except OSError:
        pass
    return title


def vaults_for_session(session_id: str, backup_roots: List[str]) -> List[str]:
    found = []
    for root in backup_roots:
        found.extend(glob.glob(os.path.join(root, "*", session_id, "*.jsonl")))
    return sorted(found)


def discover(db_path: str,
             projects_dir: str = DEFAULT_PROJECTS_DIR,
             backup_roots: Optional[List[str]] = None,
             project_filter: Optional[str] = None,
             include_vaults: bool = True,
             progress=None) -> dict:
    if backup_roots is None:
        from fable.paths import backup_roots as _default_roots
        backup_roots = _default_roots()
    backup_roots = [r for r in backup_roots if os.path.isdir(r)]

    totals = {"sessions": 0, "vault_files": 0, "records_indexed": 0,
              "parse_errors": 0, "subagent_files": 0}
    conn = fdb.connect(db_path, create=True)
    conn.close()

    if not os.path.isdir(projects_dir):
        raise FileNotFoundError(f"projects dir not found: {projects_dir}")

    try:
        _scan_projects(db_path, projects_dir, backup_roots, project_filter,
                       include_vaults, progress, totals)
    finally:
        # even on interrupt, leave the index searchable: resolve thread
        # membership and rebuild aggregates for whatever was committed
        conn = fdb.connect(db_path, create=True)
        rebuild_threads(conn)
        # ONE orphan sweep for the whole pass. Each index_vault call above used
        # to run this; at 2.07s a call over 1,862 calls that was ~41 minutes of
        # re-cleaning an already-clean index. reconcile is delete-only and
        # idempotent, so sweeping once here leaves exactly the same rows.
        # It runs in the finally block so an interrupted pass is still tidied.
        reconcile(conn)
        conn.commit()
        conn.close()
        tstats = index_terms(db_path)
        totals["terms"] = tstats["terms"]
    return totals


def _scan_projects(db_path, projects_dir, backup_roots, project_filter,
                   include_vaults, progress, totals):
    seen_sessions = set()
    for proj_dir in sorted(os.listdir(projects_dir)):
        full = os.path.join(projects_dir, proj_dir)
        if not os.path.isdir(full):
            continue
        if project_filter and project_filter.lower() not in proj_dir.lower():
            continue
        label = project_label(proj_dir)
        for live in sorted(glob.glob(os.path.join(full, "*.jsonl"))):
            session_id = os.path.splitext(os.path.basename(live))[0]
            if is_fable_generated(live):
                seen_sessions.add(session_id)
                continue
            # real project name from the session's cwd; the dir-name heuristic
            # is the fallback (it mangles multi-segment names like opus-pocus)
            tlabel = project_from_cwd(live) or label
            vaults = (vaults_for_session(session_id, backup_roots)
                      if include_vaults else [])
            if progress:
                progress(f"{tlabel}/{session_id} "
                         f"({len(vaults)} vault files)")
            stats = index_vault(db_path, vaults, live_file=live,
                                extract_fn=fts_extract_fn,
                                session_id=session_id, project=tlabel,
                                rebuild=False, reconcile_after=False)
            totals["sessions"] += 1
            totals["vault_files"] += len(vaults)
            totals["records_indexed"] += stats["records_indexed"]
            totals["parse_errors"] += stats["parse_errors"]

            conn = fdb.connect(db_path)
            conn.execute(
                "INSERT OR REPLACE INTO sessions(session_id, project, title,"
                " live_path, indexed_at) VALUES(?,?,?,?,?)",
                (session_id, tlabel, session_title(live), live,
                 datetime.datetime.now(datetime.timezone.utc).isoformat()))
            conn.commit()
            conn.close()
            seen_sessions.add(session_id)

            # Current Claude Code keeps each sub-agent's full transcript as its
            # own file under <session>/subagents/ — separate files the top-level
            # *.jsonl glob never sees, so they were neither indexed nor vaulted.
            # Index each as live source (immutable=0 — they still need vault
            # coverage) under THIS session_id (their sessionId already points
            # here); the records carry isSidechain:true, so they attribute as
            # sub-agent work automatically.
            sub_dir = os.path.join(full, session_id, "subagents")
            if os.path.isdir(sub_dir):
                subs = sorted(glob.glob(os.path.join(sub_dir, "*.jsonl")))
                for sub in subs:
                    sstats = index_vault(db_path, [], live_file=sub,
                                         extract_fn=fts_extract_fn,
                                         session_id=session_id, project=tlabel,
                                         rebuild=False, reconcile_after=False)
                    totals["records_indexed"] += sstats["records_indexed"]
                    totals["parse_errors"] += sstats["parse_errors"]
                totals["subagent_files"] = (totals.get("subagent_files", 0)
                                            + len(subs))
                if subs and progress:
                    progress(f"{tlabel}/{session_id} "
                             f"(+{len(subs)} sub-agent transcripts)")

    if include_vaults:
        _scan_orphaned_vaults(db_path, backup_roots, seen_sessions,
                              project_filter, progress, totals)


def _scan_orphaned_vaults(db_path, backup_roots, seen_sessions,
                          project_filter, progress, totals):
    """Vault generations whose live transcript was deleted still hold
    history — index them too (session dir name = session id)."""
    for root in backup_roots:
        for proj in sorted(os.listdir(root)):
            proj_dir = os.path.join(root, proj)
            if not os.path.isdir(proj_dir):
                continue
            if project_filter and project_filter.lower() not in proj.lower():
                continue
            for session_id in sorted(os.listdir(proj_dir)):
                sdir = os.path.join(proj_dir, session_id)
                if session_id in seen_sessions or not os.path.isdir(sdir):
                    continue
                vaults = sorted(glob.glob(os.path.join(sdir, "*.jsonl")))
                if not vaults:
                    continue
                if progress:
                    progress(f"{proj}/{session_id} (orphaned vault, "
                             f"{len(vaults)} files)")
                stats = index_vault(db_path, vaults, live_file=None,
                                    extract_fn=fts_extract_fn,
                                    session_id=session_id, project=proj,
                                    rebuild=False, reconcile_after=False)
                totals["sessions"] += 1
                totals["vault_files"] += len(vaults)
                totals["records_indexed"] += stats["records_indexed"]
                conn = fdb.connect(db_path)
                conn.execute(
                    "INSERT OR IGNORE INTO sessions(session_id, project,"
                    " title, live_path, indexed_at) VALUES(?,?,?,?,?)",
                    (session_id, proj, None, None,
                     datetime.datetime.now(
                         datetime.timezone.utc).isoformat()))
                conn.commit()
                conn.close()


def sweep_vault(db_path: str,
                projects_dir: str = DEFAULT_PROJECTS_DIR,
                dry_run: bool = True,
                progress=None) -> dict:
    """Durability sweep — COPY-ONLY, never deletes.

    Today a transcript is only vaulted when it compacts (PreCompact) or is
    pruned, so a never-compacted session's records dangle as offset-pointers
    into a live ~/.claude file Claude Code may rewrite away. This closes that.

    Two passes:
      1. Coverage — every session still holding indexed records WITHOUT an
         immutable copy is fat-synced (fat.sync_session — append-only, the same
         durable store the Stop hook and prune use), so those records gain an
         immutable copy. One vaulting mechanism, no slices.
      2. Consolidation — every legacy backup-root generation missing from the
         canonical vault is byte-copied in (skip-if-exists), so coverage stops
         depending on an external folder.

    NEVER deletes or overwrites (backup() is O_EXCL; consolidation skips
    existing files). Idempotent: a second no-change run copies nothing.
    dry_run reports the plan and writes nothing."""
    from fable import paths
    from fable.prune import backup as vault_backup
    vault = paths.vault_dir()
    roots = [r for r in paths.backup_roots() if os.path.isdir(r)]
    rep = {"dry_run": dry_run, "vault": vault, "scanned": 0,
           "uncovered_files": 0, "copied": 0, "consolidated": 0,
           "errors": 0, "copied_sessions": []}

    # ── pass 1: coverage — every SESSION still holding INDEXED records WITHOUT
    #    an immutable copy (offset-pointers that would dangle if Claude Code
    #    rewrites the live file) gets fat-synced. fat.sync_session appends them to
    #    the session's append-only fat — the SAME durable store the Stop hook and
    #    prune use — so the whole system has one vaulting mechanism (no slices).
    #    By session (not file), so sub-agent records (session_id = parent) are
    #    covered too. Targeted via the index, not a blind copy of ~900 files.
    conn = fdb.connect(db_path)
    try:
        uncovered = [r[0] for r in conn.execute(
            "SELECT DISTINCT r.session_id FROM records r JOIN files f"
            " ON f.id = r.file_id"
            " WHERE COALESCE(f.immutable, 0) = 0 AND r.session_id IS NOT NULL"
            " AND f.path LIKE ?"
            " AND NOT EXISTS (SELECT 1 FROM copies c JOIN files f2"
            "                 ON f2.id = c.file_id"
            "                 WHERE c.uuid = r.uuid AND f2.immutable = 1)",
            (os.path.join(projects_dir, "") + "%",)).fetchall() if r[0]]
    except Exception:
        uncovered = []
    finally:
        conn.close()
    rep["uncovered_files"] = len(uncovered)           # sessions, really
    from fable import fat as _fat
    for sid in uncovered:
        rep["scanned"] += 1
        try:
            if not dry_run:
                res = _fat.sync_session(db_path, sid)
                if res.get("appended"):
                    rep["copied"] += 1
                    rep["copied_sessions"].append(sid)
            else:
                rep["copied"] += 1
                rep["copied_sessions"].append(sid)
            if progress:
                progress("vault %s" % sid)
        except Exception:
            rep["errors"] += 1

    # ── pass 2: consolidate legacy external roots into the canonical vault ──
    for root in roots:
        if os.path.abspath(root) == os.path.abspath(vault):
            continue                                  # already canonical
        for proj in sorted(os.listdir(root)):
            pdir = os.path.join(root, proj)
            if not os.path.isdir(pdir):
                continue
            for sid in sorted(os.listdir(pdir)):
                sdir = os.path.join(pdir, sid)
                if not os.path.isdir(sdir):
                    continue
                for gen in sorted(glob.glob(os.path.join(sdir, "*.jsonl"))):
                    canon = os.path.join(vault, proj, sid,
                                         os.path.basename(gen))
                    if os.path.exists(canon):         # never overwrite
                        continue
                    try:
                        if not dry_run:
                            os.makedirs(os.path.dirname(canon), exist_ok=True)
                            shutil.copy2(gen, canon)
                        rep["consolidated"] += 1
                    except OSError:
                        rep["errors"] += 1

    if not dry_run and (rep["copied"] or rep["consolidated"]):
        try:                                          # refresh thread aggregates
            from fable.indexer import rebuild_threads
            conn = fdb.connect(db_path)
            rebuild_threads(conn)
            conn.commit()
            conn.close()
        except Exception:
            pass
    rep["copied_sessions"] = rep["copied_sessions"][:50]
    return rep
