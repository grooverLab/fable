"""fable hook — Claude Code lifecycle hook handler.

The single most demanded capability in the ecosystem (per community
research): archive the FULL transcript automatically before compaction
destroys it. Claude Code invokes hooks with a JSON payload on stdin:

  PreCompact / SessionEnd payload includes:
    {"session_id": "...", "transcript_path": "/path/to/session.jsonl", ...}

Wire-up (settings.json):
  "hooks": {"PreCompact": [{"hooks": [{"type": "command",
      "command": "/path/to/fable/bin/fable --db /path/to/fable.db hook"}]}]}

The handler is fail-quiet by design: a hook must NEVER break a live
session, so all errors are swallowed into the hook log.
"""
import datetime
import json
import os
import re
import sys
import time
import traceback
from pathlib import Path


def _log(db_path, msg):
    try:
        log = Path(db_path).parent / "hook.log"
        with open(log, "a") as f:
            f.write(msg.rstrip() + "\n")
    except OSError:
        pass


# Claude Code hard-kills a UserPromptSubmit hook at 30s and throws the
# output away. 6s leaves ample headroom and keeps a busy machine feeling
# responsive: a missing scout pointer is invisible, a 30s stall is not.
_SCOUT_BUDGET_S = 6.0

CHECKPOINT_TRACK_CAP = 300
CHECKPOINT_MAX_BYTES = 5_000_000
MUTATING_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit", "Read")


def _ckpt_dir(session_id):
    from fable.paths import checkpoints_dir
    base = checkpoints_dir()
    d = os.path.join(base, session_id or "unknown")
    os.makedirs(d, exist_ok=True)
    return d


def _post_tool(payload):
    """Close the invisible-mutation gap: scripts (sed, heredocs) change
    files without leaving content in the transcript. Track every file
    Claude touches via file tools; after each Bash call, snapshot any
    tracked file whose bytes changed. Snapshots become exact time-travel
    anchors."""
    import shutil
    import time as _t
    session = payload.get("session_id") or ""
    tool = payload.get("tool_name") or ""
    d = _ckpt_dir(session)
    state_path = os.path.join(d, "tracked.json")
    try:
        with open(state_path) as f:
            tracked = json.load(f)
    except (OSError, ValueError):
        tracked = {}

    def stat_of(p):
        try:
            st = os.stat(p)
            return [st.st_mtime, st.st_size]
        except OSError:
            return None

    changed_any = False
    if tool in MUTATING_TOOLS:
        inp = payload.get("tool_input") or {}
        p = inp.get("file_path") or inp.get("path")
        if isinstance(p, str) and p.startswith("/"):
            st = stat_of(p)
            if st and st[1] <= CHECKPOINT_MAX_BYTES:
                tracked[p] = st
                changed_any = True
                while len(tracked) > CHECKPOINT_TRACK_CAP:
                    tracked.pop(next(iter(tracked)))
    elif tool == "Bash":
        for p, old in list(tracked.items()):
            st = stat_of(p)
            if st is None:
                tracked.pop(p)
                changed_any = True
                continue
            if st == old:
                continue
            # a command mutated a file Claude is working on — checkpoint it
            ts = _t.strftime("%Y-%m-%dT%H:%M:%S", _t.gmtime())
            name = f"{int(_t.time()*1000):x}-{os.path.basename(p)}"
            try:
                if st[1] <= CHECKPOINT_MAX_BYTES:
                    shutil.copy2(p, os.path.join(d, name))
                    with open(os.path.join(d, "checkpoints.jsonl"),
                              "a") as f:
                        f.write(json.dumps(
                            {"ts": ts, "path": p, "file": name,
                             "after": "Bash"}) + "\n")
            except OSError:
                pass
            tracked[p] = st
            changed_any = True
    if changed_any:
        try:
            with open(state_path, "w") as f:
                json.dump(tracked, f)
        except OSError:
            pass
    return {"ok": True}


CONTEXT_WINDOW = 200_000
AUTOPRUNE_COOLDOWN = 1800     # never twice within 30 min
AUTOPRUNE_MIN_BYTES = 2_000_000


def _context_pct(transcript: str) -> float:
    """Current context fill, estimated from the last assistant message's
    usage block (cumulative input + cache tokens ≈ what the model holds)."""
    try:
        size = os.path.getsize(transcript)
        with open(transcript, "rb") as f:
            f.seek(max(0, size - 300_000))
            tail = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return 0.0
    for line in reversed(tail):
        if '"usage"' not in line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        msg = obj.get("message")
        usage = msg.get("usage") if isinstance(msg, dict) else None
        if not isinstance(usage, dict):
            continue
        ctx = ((usage.get("input_tokens") or 0)
               + (usage.get("cache_read_input_tokens") or 0)
               + (usage.get("cache_creation_input_tokens") or 0))
        if ctx:
            return 100.0 * ctx / CONTEXT_WINDOW
    return 0.0


_WIKILINK = re.compile(r"\[\[[^\]\[]+\]\]")


def _last_assistant_text(transcript):
    """Text of the most recent assistant message (concatenated text blocks)."""
    try:
        size = os.path.getsize(transcript)
        with open(transcript, "rb") as f:
            f.seek(max(0, size - 300_000))
            tail = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return ""
    for line in reversed(tail):
        if '"assistant"' not in line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        msg = obj.get("message")
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        c = msg.get("content")
        if isinstance(c, str):
            return c
        if isinstance(c, list):
            return " ".join(x.get("text", "") for x in c
                            if isinstance(x, dict) and x.get("type") == "text")
    return ""


def _protocol_gate_notice(db_path):
    """Proactive primer for the Claude Memory Protocol — and now the ONLY place
    the protocol is enforced.

    It states the density rule WITH the real numbers. The previous notice
    deliberately withheld them ("externalise richly") on the theory that exposing
    the bar invites tagging to the minimum. That backfired: an adjective is not
    calibratable, so the first draft was a coin flip, and a Stop-hook counter then
    blocked the turn and forced a full regeneration of an answer the user had
    ALREADY been shown. Two complete replies, double the tokens, every time the
    coin landed wrong. Withholding the number never removed the incentive to
    minimise either — under a hidden bar the safe play is to over-tag every turn,
    which is precisely the number-hitting game it meant to prevent.

    So: state the bar, ask for substance over count, and never block. The numbers
    come from the SAME config keys _protocol_shortfall measures against, which is
    what stops the stated bar and the measured bar from drifting apart."""
    from fable import paths
    cfg = paths.load_config()
    if not cfg.get("protocol_gate"):
        return ""
    per = max(120, int(cfg.get("protocol_gate_chars_per_link", 300)))
    floor = int(cfg.get("protocol_gate_min", 3))
    return (
        '<memory-protocol active="true">\n'
        "Follow the Claude Memory Protocol this turn.\n"
        "1. THINK OUT LOUD — state your intent, the decision, what you REJECTED "
        "and why, your assumptions, and what you found. Your prose is the only "
        "record future sessions can read: thinking blocks are not persisted and "
        "tool results get pruned. This half matters most — it is what gets "
        "indexed and what later sessions actually retrieve.\n"
        "2. TAG the real entities as you write: [[Operatives]] (base-form verbs "
        "— [[index]], [[prune]]), [[Targets]] (full project-relative paths — "
        "[[fable/hook.py]]), [[Concepts]] (domain terms, error types — "
        "[[CompactionGate]], [[StaleIndexError]]). Reuse one tag per thing; "
        "never tag inside code or on common words.\n"
        f"DENSITY: about 1 DISTINCT tag per {per} characters of prose, minimum "
        f"{floor} — so a ~{per * 7}-character answer wants ~7. Tags are counted "
        "DISTINCT and case-insensitively (repeats add nothing), fenced and "
        "inline code are excluded, and markdown links do NOT count — only "
        "[[double brackets]] do. Replies under 400 characters are exempt.\n"
        "Tag what the turn is genuinely ABOUT. Padding the count with ceremonial "
        "tags is worse than undershooting: the graph this protocol feeds is the "
        "thing that gets polluted, and nothing downstream can tell a real entity "
        "from filler.\n"
        "</memory-protocol>")


def _protocol_shortfall(db_path, transcript):
    """MEASURE [[wikilink]] density on the last assistant turn. Returns a short
    "got/need" string when it lands under target, else None.

    Measurement only — this used to return a Stop-hook BLOCK reason. That was the
    wrong place to enforce from: Stop fires after the reply has already streamed
    to the user, so a block cannot un-print anything. It could only ever buy a
    rewrite, and the user paid for two full answers to receive one. The bar now
    ships up-front in _protocol_gate_notice; this records whether the model
    cleared it, so protocol_gate_chars_per_link can be tuned — or the protocol
    dropped — on evidence instead of guesswork. That evidence matters here: the
    0.05%-compliance finding that made fable derive terms deterministically
    (see fable/terms.py) was measured with NO notice at all, so a notice that
    states its numbers is an untested condition, not a re-run of a settled one.

    DISTINCT tags are counted (repetition can't inflate it) and fenced/inline
    code is excluded — the protocol tags prose, never code. Tunable:
    protocol_gate_chars_per_link (default 300, lower = stricter),
    protocol_gate_min (default 3)."""
    from fable import paths
    cfg = paths.load_config()
    if not cfg.get("protocol_gate") or not transcript:
        return None
    text = _last_assistant_text(transcript)
    prose = re.sub(r"```.*?```", " ", text, flags=re.S)   # drop fenced code blocks
    prose = re.sub(r"`[^`]*`", " ", prose)                # drop inline code
    prose = re.sub(r"\s+", " ", prose).strip()
    if len(prose) < 400:                                  # short replies exempt
        return None
    distinct = len(set(m.lower() for m in _WIKILINK.findall(text)))
    per = max(120, int(cfg.get("protocol_gate_chars_per_link", 300)))
    need = max(int(cfg.get("protocol_gate_min", 3)), len(prose) // per)
    if distinct >= need:
        return None
    return "%d/%d distinct tags · %d chars prose" % (distinct, need, len(prose))


def _auto_prune(db_path: str, payload: dict):
    """When enabled (Settings tab), prune the live transcript automatically
    once context crosses the configured threshold — and tell the user how
    to resume into the slim session."""
    import time as _t
    transcript = payload.get("transcript_path")
    session = payload.get("session_id") or ""
    if not transcript or not os.path.exists(transcript):
        return None
    try:
        from fable import db as fdb
        conn = fdb.connect(db_path)
    except FileNotFoundError:
        return None
    try:
        cfg = dict(conn.execute(
            "SELECT key, value FROM meta WHERE key IN "
            "('autoprune_enabled','autoprune_pct')").fetchall())
        if cfg.get("autoprune_enabled") != "1":
            return None
        threshold = float(cfg.get("autoprune_pct") or 80)
        row = conn.execute("SELECT value FROM meta WHERE key = ?",
                           (f"autoprune_last:{session}",)).fetchone()
        if row and _t.time() - float(row[0]) < AUTOPRUNE_COOLDOWN:
            return None
    finally:
        conn.close()

    if os.path.getsize(transcript) < AUTOPRUNE_MIN_BYTES:
        return None
    pct = _context_pct(transcript)
    if pct < threshold:
        return None

    from fable.discover import project_label
    from fable.paths import vault_dir
    from fable.prune import prune_file
    before = os.path.getsize(transcript)
    project = project_label(os.path.basename(os.path.dirname(transcript)))
    backup_root = vault_dir()
    try:
        prune_file(transcript, "resume",
                   backup_dir=Path(backup_root) / project,
                   replace=True, strip_images=True,
                   db_path=db_path, force=True)
    except Exception as e:
        _log(db_path, f"autoprune failed: {e}")
        return None
    after = os.path.getsize(transcript)
    conn = fdb.connect(db_path)
    conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)",
                 (f"autoprune_last:{session}", str(_t.time())))
    conn.commit()
    conn.close()
    fdb.log_op(db_path, "autoprune", session=session, pct=round(pct, 1),
               before=before, after=after)
    return (f"fable auto-prune: context at {pct:.0f}% — transcript slimmed "
            f"{before / 1e6:.1f}MB → {after / 1e6:.1f}MB (full-fat vault "
            f"synced; nothing lost). To load the slim session: /exit then "
            f"`claude --resume {session}`")


def _tail_index(db_path, transcript):
    """Roadmap #1: keep the Map fresh with the turns just appended to the live
    transcript — cheap tail index, no seal. Best-effort: an indexing hiccup
    must never affect the running session."""
    if not transcript or not os.path.exists(transcript):
        return
    try:
        from fable.extract import fts_extract_fn
        from fable.indexer import index_live_tail
        index_live_tail(db_path, transcript, extract_fn=fts_extract_fn)
        _ensure_session_row(db_path, transcript)
    except Exception as e:
        _log(db_path, f"tail-index failed: {e}")


def _ensure_session_row(db_path, transcript):
    """Register the live session in the sidebar. The tail-index writes the turns,
    but the `sessions` row that api_projects lists was discover-only — so a new
    project's session was searchable yet invisible in the tree until a discover
    ran. Create it the moment it's indexed; never clobber a discover-built row."""
    import datetime
    from fable import db as fdb
    from fable.discover import session_title, project_label, project_from_cwd
    sid = os.path.basename(transcript)
    if sid.endswith(".jsonl"):
        sid = sid[:-6]
    conn = _telemetry_conn(db_path, 3000)   # bounded: retried next fire
    try:
        if conn.execute("SELECT 1 FROM sessions WHERE session_id=?",
                        (sid,)).fetchone():
            # existing (maybe an orphan-vault row) — just ensure live_path is set
            conn.execute(
                "UPDATE sessions SET live_path=COALESCE(live_path, ?) "
                "WHERE session_id=? AND (live_path IS NULL OR live_path='')",
                (transcript, sid))
        else:
            proj = (project_from_cwd(transcript)
                    or project_label(os.path.basename(os.path.dirname(transcript))))
            conn.execute(
                "INSERT INTO sessions(session_id, project, title, live_path,"
                " indexed_at) VALUES(?,?,?,?,?)",
                (sid, proj, session_title(transcript), transcript,
                 datetime.datetime.now(datetime.timezone.utc).isoformat()))
        conn.commit()
    finally:
        conn.close()


_EXTERNALIZE = (
    "<fable-externalize>\n"
    "Reason in TEXT — it is what fable indexes into memory (your thinking "
    "blocks and tool results get pruned; only your prose survives). Before a "
    "non-trivial action, state the decision and the rejected alternative; "
    "after a finding, write \"Found: …\". Name the files, errors and decisions "
    "explicitly so future sessions can recall the WHY, not just the WHAT.\n"
    "</fable-externalize>")


def _externalize_note(db_path: str) -> str:
    """Reasoning-externalisation reminder injected each user turn (default ON;
    suppressed only when meta externalize_enabled='0'). Sentinel-wrapped so the
    extractor strips it — it nudges the model without entering the index."""
    try:
        from fable import db as fdb
        conn = fdb.connect(db_path)
        row = conn.execute(
            "SELECT value FROM meta WHERE key='externalize_enabled'").fetchone()
        conn.close()
        if row and row[0] == "0":
            return ""
    except Exception:
        return ""
    return _EXTERNALIZE


def _capture_task(db_path, payload):
    """M2 live capture: on a TaskCreate/TaskUpdate PostToolUse, upsert the task
    into the materialized `tasks` table immediately — no fat-union rebuild. The
    result carries the exact id ('Task #N created: subject'); TaskUpdate input
    carries the status. Project is provisional (cwd basename) until a rebuild
    reconciles the true work-project. Never raises — hooks must not break tools."""
    tool = payload.get("tool_name") or ""
    if tool not in ("TaskCreate", "TaskUpdate"):
        return
    import re
    import time as _t
    from fable import db as fdb, tasktime
    inp = payload.get("tool_input") or {}
    resp = payload.get("tool_response")
    if isinstance(resp, dict):
        resp = resp.get("content") or json.dumps(resp)
    if isinstance(resp, list):
        resp = " ".join(x.get("text", "") if isinstance(x, dict) else str(x)
                        for x in resp)
    resp = str(resp or "")
    m = re.search(r'Task #(\d+) (?:created|updated)[^:]*:\s*(.*)', resp, re.S)
    tid = (int(m.group(1)) if m
           else int(inp["taskId"]) if str(inp.get("taskId", "")).isdigit()
           else None)
    if tid is None:
        return
    session = payload.get("session_id") or ""
    proj = os.path.basename(payload.get("cwd") or "") or None
    ts = _t.strftime("%Y-%m-%dT%H:%M:%S")
    try:
        conn = _telemetry_conn(db_path, 3000)   # bounded: ledger also rebuilds from the vault
        conn.execute(tasktime._TASKS_DDL)
        if tool == "TaskCreate":
            desc = inp.get("description") or ""
            subj = (m.group(2).strip()[:90] if m and m.group(2).strip()
                    else desc.splitlines()[0][:90] if desc else "(empty)")
            cur = conn.execute(
                "UPDATE tasks SET subject=?, ts=? WHERE session=? AND task_id=?",
                (subj, ts, session, tid))
            if cur.rowcount == 0:
                conn.execute(
                    "INSERT INTO tasks(session,task_id,ts,project,subject,status,"
                    "drifted,interp,prompt_id,source,cwd) "
                    "VALUES(?,?,?,?,?,'pending',1,0,NULL,'task',?)",
                    (session, tid, ts, proj, subj, proj))
        else:
            status = inp.get("status")
            if status:
                conn.execute(
                    "UPDATE tasks SET status=?, drifted=? "
                    "WHERE session=? AND task_id=?",
                    (status, 0 if status in ("completed", "deleted") else 1,
                     session, tid))
        conn.commit()
        conn.close()
    except Exception:
        pass


# ── proactive recall scout (UserPromptSubmit) ──────────────────────────────
# The demand engine: surface relevant memory at the moment of need so an agent
# that has never used fable still reaches for it. The gate is PROMPT-SIDE
# (past-work deixis + specific/rare entities) — never the search score, which
# the evidence showed fires HIGHER on generic questions. Results must then clear
# an absolute floor AND an entity-presence check before anything is injected:
# under-push beats over-push (a scout that cries wolf trains banner-blindness).
_ACK_RE = re.compile(
    r"^(thanks|thank you|ok|okay|yes|no|cool|great|perfect|nice|done|got it|"
    r"sure|yep|nope|kk)\b[.! ]*$", re.IGNORECASE)
_DEIXIS_RE = re.compile(
    r"\b(we|our|us|earlier|previously|already|last time|"
    r"where we left off|why did|how did we|continue|resume|pick up|"
    r"the .{1,40} we (built|made|wrote|chose|decided|did))\b", re.IGNORECASE)
# identifier/path/hyphenated/backticked/CapWordsMulti — plain-English prompts
# yield nothing here, which is exactly why "reverse a linked list" stays silent
_ENTITY_RE = re.compile(
    r"`([^`\n]{2,60})`"
    r"|\b([a-z][a-z0-9]*_[a-z0-9_]+)\b"
    r"|\b([a-z]+[A-Z][A-Za-z0-9]+)\b"
    r"|\b([\w./-]+\.(?:py|rs|ts|js|tsx|jsx|go|java|rb|sql|md|ya?ml|json|html|"
    r"css|sh|toml))\b"
    r"|\b([a-z][a-z0-9]+(?:-[a-z0-9]+)+)\b")
_GENERIC_ENT = {
    "python", "rust", "javascript", "typescript", "function", "class",
    "method", "test", "tests", "fix", "bug", "api", "server", "client",
    "code", "file", "files", "error", "data", "run", "build", "app", "db",
    "sql", "json", "yaml", "html", "css", "git", "node", "npm", "docker",
    "read-only", "up-to-date", "auto-complete", "real-time", "end-to-end"}
_SCOUT_FLOOR = 70   # hold unless confident; below 70 is not a good-enough sign
_SCOUT_AGREE_BONUS = 12  # lift when BOTH retrievers surface the same thread —
#   convergence is evidence, and it used to be discarded by a plain max(). Like
#   _SCOUT_FLOOR this is hand-set, pending a fit over the scout_fires log.
#                     to push. The cosine band (recall._COS_*) is set so genuine
#                     matches read ~75-100% and noise reads <50%.


_STOPWORDS = {
    "the", "and", "for", "with", "this", "that", "what", "how", "why", "when",
    "does", "need", "needs", "want", "wants", "let", "lets", "get", "make",
    "use", "using", "add", "adds", "can", "will", "should", "would", "could",
    "about", "into", "from", "your", "yours", "their", "them", "they", "have",
    "has", "had", "was", "were", "been", "are", "is", "be", "do", "did", "done",
    "now", "then", "here", "there", "some", "any", "all", "more", "most", "new",
    "old", "next", "last", "first", "current", "issue", "issues", "problem",
    "thing", "things", "stuff", "part", "way", "ways", "look", "looks", "like",
    "just", "also", "only", "still", "back", "over", "under", "again", "same"}


def _scout_entities(db_path, prompt):
    """Specific entities from the prompt — the fire signal. Two sources:
    identifier-shaped tokens (snake_case/path/hyphenated/camelCase/back-ticked —
    inherently specific), and notable plain words that match fable's KNOWN tag
    values ("VIX", "auto-rules" — specific because they're from your work). Both
    are kept only if not ubiquitous (DF below a corpus-share ceiling); the
    purely-generic (a word in no tag and no identifier) stays silent."""
    ids, words = set(), set()
    for m in _ENTITY_RE.finditer(prompt):
        v = next((g for g in m.groups() if g), "").strip().lower()
        if 3 <= len(v) <= 60 and v not in _GENERIC_ENT:
            ids.add(v)
    for w in re.findall(r"[A-Za-z][A-Za-z0-9]{2,}", prompt):  # 3+ chars (orb/vix)
        wl = w.lower()
        if wl not in _GENERIC_ENT and wl not in _STOPWORDS:
            words.add(wl)
    if not ids and not words:
        return []
    try:
        from fable import db as fdb
        conn = fdb.connect(db_path)
    except Exception:
        return list(ids)[:4]
    try:
        n = conn.execute("SELECT COUNT(*) FROM threads").fetchone()[0] or 1
        ceil = max(60, n * 4 // 10)
        # known entities = tag values in the SPECIFIC families only (topic /
        # technology / entity / pattern). NOT activity/outcome/decision — those
        # are generic action words ("write", "fix") that would fire on anything.
        known = {r[0] for r in conn.execute(
            "SELECT DISTINCT value FROM thread_tags WHERE family IN"
            " ('topic','technology','entity','pattern')")} if words else set()
        # augment with the learned NER dictionary — adds file names + the
        # carder's salient_entities, richer than tag values alone (and it grows
        # as the dictionary is rebuilt on new cards). Defensive: tags still work
        # if the dictionary hasn't been built yet.
        if words:
            try:
                from fable import ner as _ner
                known |= set(_ner.load_dictionary(db_path))
            except Exception:
                pass
        candidates = ids | (words & known)
        kept = []
        for v in candidates:
            try:
                df = conn.execute(
                    "SELECT COUNT(DISTINCT prompt_id) FROM terms WHERE term=?",
                    (v,)).fetchone()[0]
            except Exception:
                df = 1
            # identifiers fire even at df 0 (inherently specific — Stage 3 then
            # decides if any memory exists); known-tag words need df >= 1
            if v in ids and df <= ceil:
                kept.append(v)
            elif v in known and 1 <= df <= ceil:
                kept.append(v)
        # most-specific first (identifiers, then longer) — drives the teaser
        # head and the search query
        kept.sort(key=lambda v: (any(c in v for c in "_-./"), len(v)),
                  reverse=True)
        return kept[:4]
    finally:
        conn.close()


def _scout_teaser(entities, hits):
    head = entities[0] if entities else "this"
    lines = [f"\U0001f9e0 fable — prior work on «{head}»:"]
    for h in hits:
        ts = (h.get("last_ts") or "")[:10]
        line = f"• {h.get('title') or h.get('prompt_id')}"
        if ts:
            line += f" ({ts})"
        decs = h.get("decisions") or []
        if decs:
            line += f"\n  decided: {decs[0][:140]}"
        lines.append(line)
    top = hits[0].get("prompt_id")
    lines.append(f'Recall verbatim: fable_thread("{top}")  ·  '
                 f'more: fable_search("{head}")')
    lines.append("Pointer surfaced from memory — verify before relying.")
    return "<fable-scout>\n" + "\n".join(lines) + "\n</fable-scout>"


def _scout_resume_teaser(r):
    proj = r.get("project") or ""
    lines = [f"\U0001f9e0 fable — resuming «{proj}» "
             f"(last active {(r.get('last_active') or '')[:10]}):"]
    for t in (r.get("recent_threads") or [])[:3]:
        lines.append(f"• {t.get('title') or t.get('prompt_id')}")
    decs = r.get("last_decisions") or []
    if decs:
        lines.append(f"last decision: {(decs[0].get('decision') or '')[:140]}")
    sn = r.get("suggested_next")
    if sn:
        lines.append(f"suggested next: {sn}")
    lines.append(f'Full picture: fable_resume("{proj}")')
    return "<fable-scout>\n" + "\n".join(lines) + "\n</fable-scout>"


# ── two-clock design: ALL intelligence is precomputed by the carder (offline);
# the per-turn path below only matches + does ONE fast bm25 query, so it can
# never hold the main model. Guardrails: a hard timeout backstop and an
# activation gate (silent until a project's index is mature — pushing on a thin
# index breeds banner-blindness; cold-start = silent, which is also correct).
_SCOUT_TIMEOUT_S = 0.50   # FTS-bm25 over the full corpus is ~180ms here; the
#                           backstop guards the tail, not the typical path
_SCOUT_VEC_TIMEOUT_S = 1.5  # embed + cosine is ~0.5s; only the firing path pays
_SCOUT_MIN_THREADS = 5    # activation gate: carded threads a project needs first


def _with_timeout(fn, seconds, default=None):
    """Run fn() but never let it stall the user's turn — a daemon worker is
    abandoned if it overruns (the hook runs synchronously before the turn)."""
    import threading
    box = {"v": default}

    def run():
        try:
            box["v"] = fn()
        except Exception:
            box["v"] = default
    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(seconds)
    return box["v"]


def _scout_project(payload):
    """The current context's project = the cwd basename, which matches the
    cwd-derived `sessions.project` the threads are stored under. Same-context
    memory ranks above cross-project."""
    cwd = payload.get("cwd") or ""
    return os.path.basename(cwd) if cwd else None


def _project_mature(db_path, project):
    """Activation gate — a project must have accumulated enough carded threads
    before the scout pushes. Unknown cwd → don't block (the global corpus is
    mature). A brand-new project stays silent until it grows."""
    if not project:
        return True
    try:
        from fable import db as fdb
        conn = fdb.connect(db_path)
        try:
            n = conn.execute(
                "SELECT COUNT(*) FROM cards c JOIN threads t"
                " ON t.prompt_id = c.prompt_id JOIN sessions s"
                " ON s.session_id = t.session_id WHERE s.project LIKE ?",
                (f"%{project}%",)).fetchone()[0]
        finally:
            conn.close()
        return n >= _SCOUT_MIN_THREADS
    except Exception:
        return True


def _telemetry_conn(db_path, ms=250):
    """A connection for NON-CRITICAL writes that must never delay the user.

    fdb.connect sets busy_timeout=20000, which is right for real work but wrong
    here: the hook runs inside Claude Code's 30s budget, and serve's background
    loops (discover, sweep, carder) hold the write lock for seconds on a large
    vault. A measured INSERT into scout_fires took 8.3s while its COMMIT took
    0.00s — pure lock wait — and that grows with the corpus, which is exactly
    why the prompt hook started timing out as the vault got bigger.

    Telemetry is worth strictly less than the user's turn: wait briefly, then
    give up and lose the row."""
    from fable import db as fdb
    conn = fdb.connect(db_path)
    try:
        conn.execute("PRAGMA busy_timeout=%d" % int(ms))
    except Exception:
        pass
    return conn


def _log_scout_fire(db_path, session_id, hits, query):
    """Record what the scout surfaced, so we can measure whether it got used
    (precision = used/fires → calibrates the floor). Never raises, and never
    blocks the turn — a dropped telemetry row is cheaper than a stalled prompt."""
    try:
        import datetime
        from fable import spool
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        # SPOOLED, not written. The direct INSERT here measured 8.30s against a
        # 0.00s COMMIT — the whole cost was waiting for SQLite's single writer
        # lock, held by serve's background loops, and it lengthened as the vault
        # grew. Appending a line cannot block on another process; serve applies
        # it later, where waiting is free.
        for h in hits:
            spool.append("scout_fire", session_id=session_id,
                         prompt_id=h.get("prompt_id"),
                         score_pct=h.get("score_pct"),
                         query=(query or "")[:200], created_at=now)
    except Exception:
        pass


def _mark_scout_conversion(db_path, payload):
    """When the agent opens a thread the scout surfaced (fable_thread/block/
    recall on that prompt_id), mark the fire `used` — that's a conversion."""
    try:
        tool = payload.get("tool_name") or ""
        if not any(k in tool for k in ("fable_thread", "fable_block",
                                       "fable_recall")):
            return
        ti = payload.get("tool_input") or {}
        pid = ti.get("prompt_id") or ti.get("uuid") or ti.get("block_id") or ""
        if not pid:
            return
        # Spooled for the same reason as the fire itself — a conversion is
        # telemetry and must never cost the user a turn. The scoping (credit only
        # the most recent unused fire for this thread IN THIS SESSION, never every
        # historical row) lives in spool._apply, so the deferred write keeps the
        # exact semantics: an unscoped UPDATE would credit a fire from query A for
        # an open that followed query B, corrupting the (query, candidate, used)
        # triple this table exists to collect.
        from fable import spool
        spool.append("scout_conversion", prompt_id=pid,
                     session_id=payload.get("session_id") or "")
    except Exception:
        pass


def _scout_hold(db_path, prompt, reason):
    """Record WHY the scout stayed silent — the invisible 'held' path made
    visible for diagnosis. Fires log to scout_fires; holds log to hook.log so a
    live turn can be inspected ('immature_project' / 'below_floor(best=68/70)' /
    'no_entity_no_deixis' / 'error:…')."""
    try:
        _log(db_path, json.dumps({"scout_held": reason,
                                  "prompt": (prompt or "")[:90]}))
    except Exception:
        pass
    return ""


def _scout(db_path, payload, budget_s=None):
    """Staged proactive-recall gate. Returns a <fable-scout> teaser or ''.

    budget_s is a WALL-CLOCK deadline. The searches below are the slow part
    (FTS + vector over the whole corpus) and they stretch without limit when
    the machine is busy - which is precisely when the user least wants to wait.
    A deadline the callee ignores is decoration, so it is enforced here with a
    SQLite progress handler: the query itself is interrupted rather than run to
    completion and thrown away. Exceeding it yields no teaser, which is
    invisible; exceeding Claude Code's 30s hook limit yields a stall, which is
    not."""
    t0 = time.monotonic()
    prompt = (payload.get("prompt") or "").strip()
    if len(prompt) < 12 or _ACK_RE.match(prompt):              # Stage 0
        return _scout_hold(db_path, prompt, "short_or_ack")
    deixis = bool(_DEIXIS_RE.search(prompt))
    entities = _scout_entities(db_path, prompt)                # Stage 1
    if not deixis and not entities:
        return _scout_hold(db_path, prompt, "no_entity_no_deixis")
    project = _scout_project(payload)
    if not _project_mature(db_path, project):                  # activation gate
        return _scout_hold(db_path, prompt,
                           "immature_project:%s" % (project or "?"))
    if budget_s is not None and (time.monotonic() - t0) >= budget_s:
        return _scout_hold(db_path, prompt, "budget_spent_before_search")
    try:
        from fable.recall import scout_search, scout_vector_search, resume
        if entities:                                           # Stage 2 retrieve
            # HYBRID — run BOTH and fire on the best of either. Vectors find the
            # thread even when wording differs; bm25 catches exact identifiers the
            # embedding misses. Each wins for different prompts, so neither is
            # gated behind the other (the old "fall back only if vectors empty"
            # was unreachable: a junk-but-non-empty vector list blocked bm25).
            vec = _with_timeout(   # GLOBAL — not project-scoped, so cross-project
                lambda: scout_vector_search(db_path, prompt, limit=12),
                _SCOUT_VEC_TIMEOUT_S, default=[]) or []  # recall works too
            lex = _with_timeout(
                lambda: scout_search(db_path, " ".join(entities), limit=8),
                _SCOUT_TIMEOUT_S, default=[]) or []
            best = {}                                          # prompt_id -> hit
            for h in vec:                       # vectors: cosine IS the confidence
                if not h.get("low_confidence") and \
                        (h.get("score_pct") or 0) >= _SCOUT_FLOOR:
                    best[h["prompt_id"]] = h
            for h in lex:                       # bm25: require entity-presence
                if h.get("low_confidence") or \
                        (h.get("score_pct") or 0) < _SCOUT_FLOOR:
                    continue
                blob = " ".join([h.get("title") or "", h.get("snippet") or "",
                                 " ".join(h.get("decisions") or [])]).lower()
                if not any(e in blob for e in entities):
                    continue
                cur = best.get(h["prompt_id"])
                if not cur:
                    best[h["prompt_id"]] = h
                else:
                    # AGREEMENT: the vector scout AND bm25 independently surfaced
                    # this thread — the strongest signal either can give. The old
                    # plain max() kept one score and dropped the other retriever
                    # entirely, so a double-confirmed hit ranked no higher than a
                    # single-signal one. Keep the stronger record, carry the
                    # lexical snippet across (vector hits have none, and the
                    # teaser reads far better with the matched passage), and lift
                    # confidence — capped at 100.
                    hi, lo = ((h, cur) if (h.get("score_pct") or 0) >=
                              (cur.get("score_pct") or 0) else (cur, h))
                    merged = dict(hi)
                    merged["snippet"] = hi.get("snippet") or lo.get("snippet")
                    merged["score_pct"] = min(
                        100, (hi.get("score_pct") or 0) + _SCOUT_AGREE_BONUS)
                    merged["agreement"] = True
                    best[h["prompt_id"]] = merged
            if not best:
                raw = [(h.get("score_pct") or 0) for h in (vec + lex)]
                return _scout_hold(db_path, prompt,
                                   "below_floor(best=%d/%d,ent=%s)" % (
                                       max(raw) if raw else 0, _SCOUT_FLOOR,
                                       ",".join(entities[:3])))
            keep = sorted(best.values(), key=lambda h: (   # HARD project tier —
                1 if project and project.lower() in         # consistent with search:
                (h.get("project") or "").lower() else 0,    # THIS project always
                h.get("score_pct") or 0), reverse=True)     # ranks above global. But
            #   global is still RETRIEVED (above), so a cross-project answer is
            #   never silent — just ranked below this project's, never polluting
            #   the top slots when local matches exist.
            _log_scout_fire(db_path, payload.get("session_id"), keep[:3], prompt)
            return _scout_teaser(entities, keep[:3])
        cwd = payload.get("cwd") or ""                         # deixis → resume
        r = _with_timeout(
            lambda: resume(db_path,
                           project=os.path.basename(cwd) if cwd else None),
            _SCOUT_TIMEOUT_S)
        if not r or not r.get("found") or not r.get("recent_threads"):
            return _scout_hold(db_path, prompt, "resume_empty")
        return _scout_resume_teaser(r)
    except Exception:
        return ""


def _index_new_subagents(db_path, transcript, session):
    """Index sub-agent transcripts that just finished. Current Claude Code writes
    each sub-agent as its own file under <session>/subagents/ — separate files
    the main tail-index never touches. Only NEW files (not already in the index)
    are scanned, so this stays cheap on the per-turn hook path: one glob + one
    SELECT, and an index only when a sub-agent actually finished. The caller's
    fat-sync then vaults them. Best-effort — never raises."""
    try:
        import glob as _glob
        sdir = os.path.join(os.path.dirname(transcript or ""), session,
                            "subagents")
        if not os.path.isdir(sdir):
            return 0
        disk = set(_glob.glob(os.path.join(sdir, "*.jsonl")))
        if not disk:
            return 0
        from fable import db as _fdb
        conn = _fdb.connect(db_path)
        try:
            known = {r[0] for r in conn.execute(
                "SELECT path FROM files WHERE path LIKE ?",
                (sdir + os.sep + "%",))}
        finally:
            conn.close()
        fresh = sorted(disk - known)
        if not fresh:
            return 0
        from fable.indexer import index_vault
        from fable.extract import fts_extract_fn
        for f in fresh:
            index_vault(db_path, [], live_file=f, extract_fn=fts_extract_fn,
                        session_id=session, rebuild=False)
        try:
            from fable import logs
            logs.log_event(db_path, "sync", "info",
                           "captured %d new sub-agent transcript(s)" % len(fresh),
                           session=session)
        except Exception:
            pass
        return len(fresh)
    except Exception:
        return 0


def _muted(session):
    """Is fable silenced for this session? See fable/mute.py - mute gates
    OUTPUT (injection, the protocol/compaction gates, the MCP recall tools) and
    never INPUT (tail-index, sub-agent capture, fat-sync all continue), so a
    no-context session is still preserved verbatim. Fails OPEN: a broken mute
    check must never silence a session that didn't ask for it."""
    try:
        from fable import mute
        return mute.is_muted(session)
    except Exception:
        return False


# Retrieval subcommands of the fable CLI. Deliberately NOT the whole CLI: a
# muted session must still be able to run `fable mute`, `fable serve`, `fable
# index` and the rest, or muting would break the tool that lifts the mute.
_RECALL_CMDS = ("search", "thread", "block", "recall", "context", "timeline",
                "decisions", "failures", "similar", "resume", "overview",
                "tags", "tasks", "files", "history", "diff", "provenance",
                "blast-radius", "file", "export", "compose", "skills")
_FABLE_CLI = re.compile(
    r"(?:^|[|&;`(]|\$\()\s*[\w./-]*\bfable\b[^|&;\n]*?\s(?:%s)\b"
    % "|".join(_RECALL_CMDS))
_FABLE_MODULE = re.compile(
    r"\bfable\b[\s\S]{0,40}?\b(?:%s)\b" % "|".join(_RECALL_CMDS))


def _bash_reads_memory(payload):
    """Would this shell command read fable's memory? Closes the obvious hole:
    the mute deny matched tool NAMES, so an agent could simply shell out to
    `fable search`. Covers the CLI's retrieval verbs, `python -m fable ...`,
    and direct access to the index / vault on disk.

    Honest boundary: this stops the intentional routes, not a determined
    exfiltration. A muted agent that hand-writes SQL against an arbitrary path,
    or greps a transcript it already knows the location of, is not stopped here
    - mute is a discipline boundary, not a sandbox. Read/Grep/Glob are not even
    routed to this hook (they are absent from the PreToolUse matcher, and adding
    them would fire the hook on every file read)."""
    cmd = ((payload.get("tool_input") or {}).get("command") or "")
    if not cmd:
        return False
    low = cmd.lower()
    if _FABLE_CLI.search(low) or ("-m fable" in low
                                  and _FABLE_MODULE.search(low)):
        return True
    try:                                  # direct reads of the index or vault
        from fable import paths
        targets = [paths.default_db(), paths.vault_dir()]
    except Exception:
        targets = []
    for t in targets:
        if t and t.lower() in low:
            return True
    return "/api/search" in low or "/api/thread" in low   # curl at the daemon


def run_hook(db_path: str, payload: dict) -> dict:
    transcript = payload.get("transcript_path")
    event = payload.get("hook_event_name", "?")
    session = payload.get("session_id", "?")

    if event == "PreToolUse":
        tool = payload.get("tool_name") or ""
        if _muted(session):
            # Muted: no compaction gate, no blast radius, no file lessons, no
            # discipline nudge - and EVERY exposed retrieval surface is refused.
            # Two of them, because blocking only the MCP tools leaves the shell
            # wide open: `fable search ...` through Bash returned full results
            # from a muted session until this was added.
            # Returning here also means a session muted while its compaction
            # gate was already armed is released rather than wedged.
            if tool.startswith("mcp__fable__") or (
                    tool == "Bash" and _bash_reads_memory(payload)):
                from fable import mute
                return {"ok": True, "event": "PreToolUse", "deny": mute.DENY}
            return {"ok": True, "event": "PreToolUse"}
        # compaction-read gate: a just-compacted session must READ (and attest)
        # its recovery threads before it ACTS. FAIL CLOSED — deny EVERY tool
        # except read-only navigation (Read/Glob/Grep) and the gate's own
        # clear-tools (mcp__fable__*, i.e. fable_thread/fable_attest). So the
        # model can read to orient and clear the gate, but cannot edit / write /
        # bash / git-push / run / spawn subagents until it has. This is what makes
        # it a gate and not a suggestion. Fails OPEN on any gate error (a broken
        # gate must never wedge the session).
        _gate_allow = (tool in ("Read", "Glob", "Grep", "NotebookRead")
                       or tool.startswith("mcp__fable__"))
        if (not _gate_allow
                and os.environ.get("FABLE_COMPACTION_GATE", "on").lower()
                not in ("off", "0", "false", "no")):
            try:
                from fable import gate
                pend = gate.pending(db_path, session)
                if pend:
                    return {"ok": True, "event": "PreToolUse",
                            "deny": gate.deny_message(pend)}
            except Exception as e:
                try:                              # a fail-OPEN gate must be seen
                    from fable import logs
                    logs.log_event(db_path, "gate", "warn",
                                   "gate check failed (fail-open)",
                                   repr(e)[:160], session=session)
                except Exception:
                    pass
        # graph: before an Edit/Write, inject the target file's BLAST RADIUS —
        # the past threads + decisions that touched it — so the model doesn't
        # relitigate a settled call or repeat a known trap. Silent when the file
        # has no recorded history (no nagging on greenfield files).
        block = None
        lessons = None
        if tool in ("Edit", "Write", "MultiEdit"):
            inp = payload.get("tool_input") or {}
            fp = inp.get("file_path") or inp.get("path") or ""
            if fp:
                try:
                    from fable.graph import render_blast_radius
                    block = render_blast_radius(db_path, fp)
                except Exception:
                    block = None
                # learning loop, activation half: surface the RECURRING traps
                # this file has cost before (gotchas/lessons that hit >=2 threads),
                # ranked by recurrence — silent on clean/one-off files so it never
                # becomes banner-blindness. FABLE_LESSONS=off to disable.
                if os.environ.get("FABLE_LESSONS", "on").lower() \
                        not in ("off", "0", "false", "no"):
                    try:
                        from fable import rules
                        lessons = rules.render_file_lessons(db_path, fp) or None
                    except Exception:
                        lessons = None
        # lazy-dev discipline nudge: a signal-gated, once-per-session micro-
        # reminder when an action trips an over-engineering signal (a dependency
        # install, a new code file, a large addition). Silent otherwise — that
        # silence is what stops it becoming banner blindness.
        nudge = None
        try:
            nudge = _discipline_nudge(db_path, session, tool, payload)
        except Exception:
            nudge = None
        inject = "\n\n".join(x for x in (block, lessons, nudge) if x)
        if inject:
            return {"ok": True, "event": "PreToolUse", "inject": inject}
        return {"ok": True, "event": "PreToolUse"}

    if event == "PostToolUse":
        result = _post_tool(payload)
        _capture_task(db_path, payload)        # M2: live task ledger
        _mark_scout_conversion(db_path, payload)  # scout precision loop
        msg = _auto_prune(db_path, payload)
        if msg:
            result["system_message"] = msg
        return result
    if event in ("Stop", "SubagentStop"):
        # turn boundary: the assistant (or a subagent) just finished, so the
        # new turn(s) are settled in the transcript — index the tail now, then
        # append those just-settled records into the session's full-fat store.
        # The fat is the durable source of truth: the live .claude file gets
        # rewritten at compaction, the fat (append-only) does not. Best-effort —
        # a fat-sync failure must never break capture.
        _tail_index(db_path, transcript)
        if session and session != "?":
            # a sub-agent may have just finished — capture its transcript (own
            # file under <session>/subagents/) so the fat-sync below vaults it.
            # Always-on: works without `fable serve`/`watch` running.
            _index_new_subagents(db_path, transcript, session)
            try:
                from fable import fat
                fat.sync_session(db_path, session)
            except Exception as e:
                try:                              # durability failure — LOUD
                    from fable import logs
                    logs.log_event(db_path, "sync", "error", "fat sync failed",
                                   repr(e)[:200], session=session)
                except Exception:
                    pass
        if (event == "Stop" and not payload.get("stop_hook_active")
                and not _muted(session)):   # muted: no protocol pressure at all
            # OBSERVE the protocol, never BLOCK on it. This branch used to return
            # block_stop, which re-ran the entire turn — but the reply had already
            # been streamed to the user, so the block could not un-print it. The
            # only possible outcome was a second full answer: the user paid twice
            # to receive one. The bar is stated up-front in the UserPromptSubmit
            # notice now; all this does is record whether it was met.
            try:
                short = _protocol_shortfall(db_path, transcript)
                if short:
                    from fable import logs
                    logs.log_event(db_path, "protocol", "debug",
                                   "density below target", short,
                                   session=session)
            except Exception:
                pass
        return {"ok": True, "event": event}
    if event == "UserPromptSubmit":
        t_start = time.monotonic()
        # the user may have edited tracked files in their IDE while Claude
        # was idle — sweep for silent changes before the next turn begins —
        # and tail-index so the just-submitted prompt enters the Map at once
        payload = dict(payload, tool_name="Bash")
        result = _post_tool(payload)
        _tail_index(db_path, transcript)
        if _muted(session):
            return result       # indexed above, but nothing injected back
        parts = []
        gate = _protocol_gate_notice(db_path)   # prime the gate up-front
        if gate:
            parts.append(gate)
        note = _externalize_note(db_path)
        if note:
            parts.append(note)
        # WALL-CLOCK BUDGET. Claude Code kills a UserPromptSubmit hook at 30s
        # and DISCARDS its output, so an unbounded scout costs the user a
        # 30-second stall and delivers nothing - the worst of both. Nothing in
        # this file had a deadline; under contention (serve mid-pass at 1.4 GB,
        # a full test run, an unrelated daemon pegging a core) the scout's FTS
        # + vector query is exactly what stretches.
        #
        # The scout is a NICETY: it surfaces a pointer to past work. Capture is
        # not, which is why _tail_index runs above this, unbudgeted. So when the
        # machine is busy the right behaviour is to skip the pointer and let the
        # turn start, not to hold the user hostage for it.
        left = _SCOUT_BUDGET_S - (time.monotonic() - t_start)
        if left <= 0.5:
            _log(db_path, json.dumps(
                {"scout_skipped": "budget spent before scout", "left": left}))
        else:
            try:
                teaser = _scout(db_path, payload, budget_s=left)
                if teaser:
                    parts.append(teaser)
            except Exception as e:
                _log(db_path, json.dumps({"scout_error": str(e)[:160]}))
        if parts:
            result["inject"] = "\n\n".join(parts)
            result["event"] = "UserPromptSubmit"
        return result

    if event == "SessionStart":
        try:                                # type `claude` → bring fable up
            from fable import proxy as _proxy
            _proxy.ensure_session()         # idempotent · best-effort · never blocks
        except Exception:
            pass
        if _muted(session):
            # No facts, no rules, no open tasks, no recall note, no compaction
            # recovery, and the gate is NOT armed - a muted session starts cold
            # on purpose. Capture is untouched: the daemon came up above and the
            # Stop/PreCompact branches still index and vault every turn.
            return {"ok": True, "event": event, "muted": True}
        # auto-inject remembered facts into the fresh session — and after a
        # compaction, heal the amnesia: re-inject this session's own memory
        from fable.facts import render_facts
        cwd = payload.get("cwd") or ""
        project = os.path.basename(cwd) if cwd else None
        parts = []
        try:
            block = render_facts(db_path, project=project)
            if block:
                parts.append(block)
        except FileNotFoundError:
            pass
        try:    # Phase 2 enforcement — inject the user's APPROVED standing rules
            from fable.rules import render_rules
            rblock = render_rules(db_path, project=project)
            if rblock:
                parts.append(rblock)
        except Exception:
            pass
        if payload.get("source") == "compact" and session != "?":
            # a tool description is passive; THIS fires the instruction at the
            # exact moment the model would otherwise trust the lossy summary
            parts.append(
                "⚠ This session was COMPACTED — the earlier turns you see are "
                "a lossy summary. Before relying on the summary for any "
                "specific detail (decisions, code, exact wording), recall the "
                "real turns with the fable MCP tools (fable_search → "
                "fable_thread); fable preserved the full verbatim transcript.")
            healed = _compaction_recovery(db_path, session)
            if healed:
                parts.append(healed)
            try:                            # ARM the hard gate — the soft
                from fable import gate      # directive above isn't enough; block
                gate.arm(db_path, session)  # edits until the threads are attested
            except Exception as e:
                try:                        # gate silently not arming = unsafe
                    from fable import logs
                    logs.log_event(db_path, "gate", "warn", "gate arm failed",
                                   repr(e)[:160], session=session)
                except Exception:
                    pass
        else:
            parts.append(
                "📚 fable recall is available (MCP tools fable_search, "
                "fable_thread, fable_block). When you need earlier "
                "conversation, a past decision, or a prior code discussion "
                "that isn't in your context, call fable_search instead of "
                "guessing — it indexes this and every past session, verbatim.")
        # M7: resurface open/drifted tasks so they don't get lost. The reminder
        # fires for the cwd dir, but the tasks usually belong to the
        # work-project(s) you build FROM that dir — label by work-project so
        # e.g. 61 fable + 42 qt tasks aren't mis-bannered as the cwd's name.
        try:
            from fable import tasktime
            rows, total, by_project = tasktime.open_for_project(
                db_path, project, 8)
            if rows:
                breakdown = " · ".join(
                    f"{p} {n}" for p, n in sorted(
                        by_project.items(), key=lambda kv: -kv[1]))
                lines = [
                    f"  #{r[0]} [{r[1]}] {(r[2] or '')[:72]}"
                    + (f"  ·P{r[3]}" if r[3] is not None else "")
                    + (f"  ({r[4]})" if r[4] and r[4] != project else "")
                    for r in rows]
                more = (f"\n  …and {total - len(rows)} more — open the Tasks tab"
                        if total > len(rows) else "")
                parts.append(
                    f"<fable-open-tasks cwd=\"{project}\" count=\"{total}\">\n"
                    f"{total} open task(s) surfaced from this directory, by "
                    f"work-project: {breakdown} — pick one up, or mark done / "
                    f"remove if stale:\n"
                    + "\n".join(lines) + more + "\n</fable-open-tasks>")
        except Exception:
            pass
        return {"ok": True, "event": event, "inject": "\n".join(parts)}

    if not transcript or not os.path.exists(transcript):
        return {"ok": False, "reason": "no transcript_path"}

    # PreCompact / SessionEnd: compaction is about to rewrite (and slim) the live
    # transcript. The append-only full-fat store is the durable backup now — so
    # instead of sealing yet another overlapping vN-pruned slice (which is what
    # re-grew the 7.8 GB vault), do a FINAL catch-up: index any un-indexed tail,
    # then append it into the session's fat. The fat survives compaction; no slice
    # is written, so the vault stops accumulating generations. Best-effort.
    _tail_index(db_path, transcript)
    appended = None
    if session and session != "?":
        try:
            from fable import fat
            appended = fat.sync_session(db_path, session).get("appended", 0)
        except Exception:
            appended = None
    return {"ok": True, "event": event, "fat_appended": appended}


def _compaction_recovery(db_path: str, session_id: str, limit: int = 18) -> str:
    """Compaction is a CONTINUATION of the current work, so recovery comes ONLY
    from THIS session's own threads — HARD-gated on session_id (one project's
    transcript). Deliberately NO cross-session 'related' threads: feeding a
    freshly-compacted model anything from another project would only lead it
    astray. It hands the agent the last ~`limit` thread UUIDs and ENFORCES
    reading each IN FULL via fable_thread (not the lossy summary, not the card
    titles) — those threads ARE the working context. Includes uncarded recent
    threads (the latest turns matter most and may not be carded yet)."""
    from fable import gate
    own = gate.recovery_threads(db_path, session_id, limit)
    if not own:
        return ""
    L = ['<fable-memory source="compaction-recovery">',
         "⚠ STOP — do NOT 'resume as if nothing happened'. The compaction note "
         "above just told you to continue straight from the summary; here that "
         "is WRONG. This session was COMPACTED and the summary is LOSSY — it "
         "quietly dropped decisions, exact wording and open questions, so it "
         "READS complete while you are in fact missing context. Re-reading the "
         "real threads IS how you resume correctly — it is NOT a recap for the "
         "user.",
         f"⚠ Your FIRST action this turn — before any edit, answer, or line "
         f"of code — MUST be fable_thread() on the {len(own)} threads below "
         "(most recent first). Reading a source FILE is fine for code, but the "
         "file does NOT carry the DECISIONS or what's settled-vs-still-open — "
         "only these threads do, and that is exactly what the summary loses. "
         "Skip none of the recent ones; trust the summary for NOTHING; for "
         "anything older, fable_search — never guess.",
         "\nTHIS SESSION'S LAST THREADS (most recent first — read IN FULL, now):"]
    for pid, title in own:
        L.append(f'- {title or "(latest — not yet carded)"}  '
                 f'fable_thread("{pid}")')
    L.append("</fable-memory>")
    return "\n".join(L)


# ── lazy-dev discipline nudge: a minimalism reminder fired ONLY on a real
# over-engineering signal (dependency install / new code file / large add), at
# most once per (session, kind). Silence by default is what keeps it from
# becoming banner blindness. Disable with FABLE_DISCIPLINE=off. ───────────────
_DEP_INSTALL = re.compile(
    r"\b(npm\s+(?:i|install|add)|p?npm\s+add|yarn\s+add|pip3?\s+install|"
    r"poetry\s+add|cargo\s+add|go\s+get|gem\s+install|bundle\s+add|"
    r"brew\s+install|apt(?:-get)?\s+install)\b", re.I)
_CODE_EXT = (".py", ".rs", ".ts", ".tsx", ".js", ".jsx", ".go", ".java",
             ".c", ".cc", ".cpp", ".h", ".hpp", ".rb", ".php", ".swift",
             ".kt", ".scala", ".sh", ".lua", ".sql", ".vue", ".svelte")
_BIG_ADD = 40   # net lines added before the "minimum that works?" nudge fires


def _discipline_signal(tool, payload):
    """(kind, message) when an action trips an over-engineering signal, else
    None. `kind` is the per-session dedup key."""
    inp = payload.get("tool_input") or {}
    if tool == "Bash":
        m = _DEP_INSTALL.search(inp.get("command") or "")
        if m:
            return ("dep", "⚐ adding a dependency (`%s`) — does the stdlib / a "
                    "native feature / an already-installed dep cover it first? "
                    "Skip the install if any do." % m.group(0).strip())
        return None
    fp = (inp.get("file_path") or inp.get("path") or "")
    if not fp.lower().endswith(_CODE_EXT):
        return None
    base = os.path.basename(fp)
    if tool == "Write":
        if not os.path.exists(fp):
            return ("newfile", "⚐ new file `%s` — does it need to exist (YAGNI), "
                    "or fold into an existing one? Fewest files possible." % base)
        body = inp.get("content") or ""
        if body.count("\n") + 1 > _BIG_ADD:
            return ("bigadd", "⚐ large write to `%s` (%d lines) — deletion over "
                    "addition; is this the minimum that works?"
                    % (base, body.count("\n") + 1))
        return None
    if tool in ("Edit", "MultiEdit"):
        if tool == "MultiEdit":
            edits = inp.get("edits") or []
            new = sum((e.get("new_string") or "").count("\n") for e in edits)
            old = sum((e.get("old_string") or "").count("\n") for e in edits)
        else:
            new = (inp.get("new_string") or "").count("\n")
            old = (inp.get("old_string") or "").count("\n")
        if new - old > _BIG_ADD:
            return ("bigadd", "⚐ large addition to `%s` (~%d lines) — deletion over "
                    "addition; minimum that works?" % (base, new + 1))
        return None
    return None


def _discipline_nudge(db_path, session, tool, payload):
    """The nudge, fired at most ONCE per (session, kind) — that ceiling is what
    stops it becoming banner blindness. FABLE_DISCIPLINE=off disables it."""
    if os.environ.get("FABLE_DISCIPLINE", "on").lower() in (
            "off", "0", "false", "no"):
        return None
    sig = _discipline_signal(tool, payload)
    if not sig:
        return None
    kind, msg = sig
    try:
        from fable import db as fdb
        conn = fdb.connect(db_path)
        conn.execute("CREATE TABLE IF NOT EXISTS discipline_fired("
                     "session_id TEXT, kind TEXT, ts TEXT, "
                     "PRIMARY KEY(session_id, kind))")
        cur = conn.execute(
            "INSERT OR IGNORE INTO discipline_fired(session_id, kind, ts) "
            "VALUES(?,?,?)", (session, kind, datetime.datetime.now(
                datetime.timezone.utc).isoformat()))
        first = cur.rowcount > 0
        conn.commit()
        conn.close()
        return msg if first else None
    except Exception:
        return msg   # dedup unavailable → still nudge (fail toward the reminder)


def cmd_hook(args) -> int:
    """Read the hook payload from stdin; never exit non-zero on failure
    (a broken hook must not block compaction or session end)."""
    payload = {}
    try:
        payload = json.loads(sys.stdin.read() or "{}")
        result = run_hook(args.db, payload)
        if result.get("deny"):
            print(json.dumps({"hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": result["deny"]}}))
        # NOTE: no {"decision": "block"} branch. Nothing in run_hook returns one
        # any more, and it must stay that way for Stop: the reply is already on
        # the user's screen by then, so blocking cannot retract it - it only buys
        # a second full answer at double the cost. Enforcement belongs in the
        # UserPromptSubmit notice, BEFORE the model writes.
        elif result.get("inject"):
            print(json.dumps({"hookSpecificOutput": {
                "hookEventName": result.get("event", "SessionStart"),
                "additionalContext": result["inject"]}}))
        elif result.get("system_message"):
            print(json.dumps({"systemMessage": result["system_message"]}))
        _log(args.db, json.dumps({"payload_event":
                                  payload.get("hook_event_name"),
                                  **{k: v for k, v in result.items()
                                     if k not in ("inject", "deny")}}))
        _log_hook_event(args.db, payload, result)   # live structured log feed
    except Exception:
        tb = traceback.format_exc()
        _log(args.db, "hook error:\n" + tb)
        try:
            from fable import logs
            logs.log_event(args.db, "hook", "error", "hook crashed", tb[-1600:],
                           session=payload.get("session_id"))
        except Exception:
            pass
    return 0


def _log_hook_event(db_path, payload, result):
    """One live-log line per MEANINGFUL hook fire — a deny, an injected block, or
    a lifecycle event (Stop/PreCompact/SessionStart). Deliberately NOT the no-op
    PreToolUse/PostToolUse fires (they happen on every tool call and would flood
    the write lock). Fire-and-forget; never raises."""
    try:
        from fable import logs
        ev = payload.get("hook_event_name") or "hook"
        sid = payload.get("session_id")
        cwd = payload.get("cwd") or ""
        proj = os.path.basename(cwd.rstrip("/")) if cwd else None
        if result.get("deny"):
            logs.log_event(db_path, "hook", "warn", ev,
                           "DENY: " + str(result["deny"])[:90], session=sid,
                           project=proj)
        elif result.get("inject"):
            tool = (payload.get("tool_name") or "").strip()
            logs.log_event(db_path, "hook", "info", ev,
                           "injected context" + (" · " + tool if tool else ""),
                           session=sid, project=proj)
        elif ev in ("Stop", "SubagentStop", "PreCompact", "SessionStart"):
            extra = {k: result[k] for k in ("fat_appended", "appended", "skipped")
                     if result.get(k) is not None}
            logs.log_event(db_path, "hook", "info", ev,
                           json.dumps(extra) if extra else "", session=sid,
                           project=proj)
        else:
            # every other fire (the per-tool PreToolUse/PostToolUse) at debug —
            # the continuous "each call" stream; filterable so it never buries
            # the meaningful info/warn/error lines.
            logs.log_event(db_path, "hook", "debug", ev,
                           (payload.get("tool_name") or "").strip(), session=sid,
                           project=proj)
    except Exception:
        pass
