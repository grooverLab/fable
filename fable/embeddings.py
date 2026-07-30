"""Hybrid semantic layer — embed the CARDS, not raw chunks.

Keyword FTS misses conceptual matches ("auth token rotation" vs "jwt
refresh"). Cards are the right embedding unit: a few thousand dense
summaries instead of 150k raw records. Backends, local-first:
  ollama — http://localhost:11434 (any embed model, default nomic-embed-text)
  openai — OPENAI_API_KEY, text-embedding-3-small
No backend -> everything degrades gracefully to pure FTS.
"""
import json
import math
import os
import struct
import urllib.error
import urllib.request

from fable import db as fdb
from fable.openrouter import load_env

OLLAMA_URL = "http://localhost:11434"
OLLAMA_MODEL = "nomic-embed-text"


class EmbeddingError(RuntimeError):
    pass


def backend() -> str:
    """'ollama' | 'openai' | '' (disabled)."""
    load_env()
    try:
        req = urllib.request.Request(
            (os.environ.get("OLLAMA_URL") or OLLAMA_URL) + "/api/tags")
        with urllib.request.urlopen(req, timeout=1.5):
            return "ollama"
    except (urllib.error.URLError, OSError):
        pass
    if os.environ.get("OPENAI_API_KEY"):
        return "openai"
    return ""


def embed_texts(texts, be=None):
    be = be or backend()
    if not be:
        raise EmbeddingError(
            "no embedding backend — run Ollama locally (ollama pull "
            f"{OLLAMA_MODEL}) or set OPENAI_API_KEY")
    if be == "ollama":
        base = os.environ.get("OLLAMA_URL") or OLLAMA_URL
        model = os.environ.get("OLLAMA_EMBED_MODEL") or OLLAMA_MODEL
        out = []
        for text in texts:
            req = urllib.request.Request(
                base + "/api/embeddings",
                data=json.dumps({"model": model,
                                 "prompt": text[:2000]}).encode(),
                headers={"Content-Type": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    out.append(json.loads(resp.read())["embedding"])
            except urllib.error.HTTPError as e:
                # The USEFUL detail is in the response BODY, not the status
                # line: ollama returns 500 with e.g. "llama-server process has
                # terminated ... MTLCompilerService". Bare "HTTP Error 500"
                # cannot be diagnosed or hinted on, so surface the body.
                try:
                    detail = e.read().decode("utf-8", "replace")[:300]
                except Exception:
                    detail = ""
                raise EmbeddingError(
                    "ollama %s: %s" % (e.code, detail or e.reason)) from None
        return out
    # openai
    req = urllib.request.Request(
        "https://api.openai.com/v1/embeddings",
        data=json.dumps({"model": "text-embedding-3-small",
                         "input": [t[:8000] for t in texts]}).encode(),
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {os.environ['OPENAI_API_KEY']}"})
    with urllib.request.urlopen(req, timeout=120) as resp:
        data = json.loads(resp.read())["data"]
    return [d["embedding"] for d in data]


def _pack(vec):
    return struct.pack(f"{len(vec)}f", *vec)


def _unpack(blob, dim):
    return struct.unpack(f"{dim}f", blob)


THREAD_TEXT_BUDGET = 1500  # chars (~375 tok): focused + fast, and stays well
# under embedding-model input caps (nomic-embed-text 500s on ~6k-char input).
# Focused text also embeds better than long tool-laden dumps.


def _thread_text(conn, prompt_id, budget=THREAD_TEXT_BUDGET):
    """A thread's own conversation text for embedding — pulled from the FTS
    index (already extracted + tool-noise-capped), concatenated and budgeted.
    No disk reads, no giant tool dumps to drown the signal."""
    rows = conn.execute(
        "SELECT content FROM fts WHERE prompt_id = ? AND kind != 'card'",
        (prompt_id,)).fetchall()
    return "\n".join(r[0] for r in rows if r[0]).strip()[:budget]


def _embed_pending(conn, be, kind, rows, on_progress=None):
    """rows: (prompt_id, text). Embed the non-empty ones, store as `kind`.
    A transient backend hiccup retries then SKIPS that batch (the run is
    incremental, so the next pass picks it up) — one timeout must never zero
    the whole pass. Returns count embedded."""
    import time as _t
    rows = [(pid, t) for pid, t in rows if t and t.strip()]
    done = 0
    for i in range(0, len(rows), 16):
        batch = rows[i:i + 16]
        vecs = None
        for attempt in range(3):
            try:
                vecs = embed_texts([t for _, t in batch], be)
                break
            except (EmbeddingError, urllib.error.URLError, OSError):
                _t.sleep(2 * (attempt + 1))
        if vecs is None:
            continue  # skip this batch; a later run will retry it
        for (pid, _), vec in zip(batch, vecs):
            conn.execute(
                "INSERT OR REPLACE INTO embeddings(prompt_id, kind, vec, dim,"
                " backend) VALUES(?,?,?,?,?)",
                (pid, kind, _pack(vec), len(vec), be))
        conn.commit()
        done += len(batch)
        if on_progress:
            on_progress(f"embedded {kind} {done}/{len(rows)}")
    return done


def embed(db_path: str, source: str = "both", on_progress=None) -> dict:
    """Embed card summaries and/or each thread's own text.

    source: 'card' | 'thread' | 'both'. The card vector is a distilled
    'what this was about'; the thread vector is the conversation's actual
    language and covers EVERY thread, carded or not. Both coexist and the
    best match wins at query time. Incremental: only embeds what's missing.
    """
    be = backend()
    if not be:
        raise EmbeddingError("no embedding backend available")
    conn = fdb.connect(db_path)
    try:
        out = {"backend": be, "card": 0, "thread": 0}
        if source in ("card", "both"):
            rows = conn.execute(
                "SELECT prompt_id, title || char(10) || COALESCE(topics,'')"
                " || char(10) || COALESCE(summary,'') FROM cards "
                "WHERE prompt_id NOT IN "
                "(SELECT prompt_id FROM embeddings WHERE kind='card')"
            ).fetchall()
            out["card"] = _embed_pending(conn, be, "card", rows, on_progress)
        if source in ("thread", "both"):
            need = {r[0] for r in conn.execute(
                "SELECT prompt_id FROM threads WHERE prompt_id NOT IN "
                "(SELECT prompt_id FROM embeddings WHERE kind='thread')")}
            # fts.prompt_id is UNINDEXED, so a per-thread WHERE is a full
            # scan — gather every thread's text in ONE pass and group it.
            texts = {}
            for pid, content in conn.execute(
                    "SELECT prompt_id, content FROM fts "
                    "WHERE prompt_id IS NOT NULL AND kind != 'card'"):
                if pid not in need or not content:
                    continue
                cur = texts.get(pid, "")
                if len(cur) < THREAD_TEXT_BUDGET:
                    texts[pid] = (cur + "\n" + content)[:THREAD_TEXT_BUDGET]
            out["thread"] = _embed_pending(conn, be, "thread",
                                           list(texts.items()), on_progress)
        out["embedded"] = out["card"] + out["thread"]
        return out
    finally:
        conn.close()


def embed_cards(db_path: str, on_progress=None) -> dict:
    """Back-compat entry (used by `fable watch`): embed both sources."""
    return embed(db_path, "both", on_progress)


_CACHE = {"key": None, "rows": None}


def _vectors(db_path: str):
    """All (prompt_id, vec) embedding rows, cached by (db_path, row count)."""
    conn = fdb.connect(db_path)
    try:
        n = conn.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0]
        if not n:
            return []
        key = (db_path, n)
        if _CACHE["key"] != key:
            _CACHE["rows"] = [
                (pid, _unpack(blob, dim))
                for pid, blob, dim in conn.execute(
                    "SELECT prompt_id, vec, dim FROM embeddings")]
            _CACHE["key"] = key
        return _CACHE["rows"]
    finally:
        conn.close()


def _neighbors(rows, qvec, limit, exclude=None):
    """Top prompt_ids by cosine to qvec across rows (best vec per prompt_id)."""
    qnorm = math.sqrt(sum(x * x for x in qvec)) or 1.0
    best = {}
    for pid, vec in rows:
        if pid == exclude or len(vec) != len(qvec):
            continue
        dot = sum(a * b for a, b in zip(qvec, vec))
        vnorm = math.sqrt(sum(x * x for x in vec)) or 1.0
        cos = dot / (qnorm * vnorm)
        if cos > best.get(pid, -2.0):
            best[pid] = cos
    scored = sorted(((c, pid) for pid, c in best.items()), reverse=True)
    return [(pid, round(c, 4)) for c, pid in scored[:limit] if c > 0.3]


# Live health of the vector arm. It used to fail COMPLETELY SILENTLY: the except
# below caught urllib.error.URLError, HTTPError is a subclass, so an Ollama 500
# returned [] and search quietly degraded to lexical-only with no log line, no
# UI signal and no error. Found in the wild with the model process dead
# ("llama-server has terminated ... MTLCompilerService") - 0 semantic hits on
# every query for hours, while still paying 0.28-0.93s per search to ask.
_HEALTH = {"ok": None, "error": None, "at": None, "fails": 0, "backend": None}


def health(db_path: str = None) -> dict:
    """What the vector arm is actually doing, for the dashboard and the API.

    The reason is published as `last_error`, NOT `error`: fable-api.js treats
    ANY response carrying a truthy `error` as a failed fetch (`if (d && !d.error)`),
    so a health payload that honestly reported a problem was discarded by the
    client and logged as a broken endpoint. Reporting a failure must not look
    like one."""
    out = dict(_HEALTH)
    out["last_error"] = out.pop("error", None)
    out["backend"] = out["backend"] or backend()
    if db_path:
        try:
            conn = fdb.connect(db_path)
            try:
                out["vectors"] = conn.execute(
                    "SELECT COUNT(*) FROM embeddings").fetchone()[0]
            finally:
                conn.close()
        except Exception:
            out["vectors"] = None
    return out


def _mark(ok, error=None, be=None):
    import datetime
    _HEALTH["ok"] = ok
    _HEALTH["error"] = None if ok else str(error)[:300]
    _HEALTH["at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
    _HEALTH["fails"] = 0 if ok else _HEALTH["fails"] + 1
    if be:
        _HEALTH["backend"] = be
    return ok


def _log_embed_failure(db_path, err):
    """Say it out loud, once per transition and then every 10th failure, so a
    dead backend is visible in the log feed without flooding it."""
    try:
        if _HEALTH["fails"] == 1 or _HEALTH["fails"] % 10 == 0:
            from fable import logs
            logs.log_event(db_path, "embeddings", "error",
                           "semantic search unavailable",
                           "%s (failure #%d) - results are LEXICAL ONLY"
                           % (str(err)[:200], _HEALTH["fails"]))
    except Exception:
        pass


def probe(timeout: float = 20.0) -> bool:
    """Can the backend ACTUALLY embed? backend() only asks whether /api/tags
    answers, and that is what let this failure hide: the daemon was up, listed
    the model, and returned 500 on every embed for hours. A liveness check that
    does not exercise the real path is not a liveness check."""
    be = backend()
    if not be:
        return _mark(False, "no embedding backend")
    try:
        embed_texts(["probe"], be)
        return _mark(True, be=be)
    except Exception as e:
        return _mark(False, e, be=be)


def _ollama_daemon_pids():
    """PIDs of `ollama serve`, so a wedged daemon can be recycled."""
    import subprocess
    try:
        out = subprocess.run(["pgrep", "-f", "ollama serve"],
                             capture_output=True, text=True, timeout=5).stdout
        return [int(x) for x in out.split() if x.strip().isdigit()]
    except Exception:
        return []


def restart_daemon() -> dict:
    """Recycle the Ollama DAEMON, not just the model.

    Needed because a model unload cannot repair a daemon-level failure: the
    observed crash was 'llama-server has terminated ... MTLCompilerService',
    where every reload crashes the same way. Escalation is deliberate and
    ordered - unload first (cheap, harmless), daemon restart only if the unload
    did not fix it, because the daemon may be shared with other tools.
    SIGTERM only; never SIGKILL, so ollama can shut down cleanly."""
    import os as _os
    import shutil
    import signal
    import subprocess
    import time as _t
    if backend() and probe():
        return {"ok": True, "action": "none", "reason": "already healthy"}
    pids = _ollama_daemon_pids()
    for pid in pids:
        try:
            _os.kill(pid, signal.SIGTERM)
        except Exception:
            pass
    if pids:
        for _ in range(20):                       # let it exit before respawning
            _t.sleep(0.25)
            if not _ollama_daemon_pids():
                break
    if not shutil.which("ollama"):
        return {"ok": False, "action": "kill", "killed": pids,
                "reason": "ollama binary not on PATH - cannot restart it"}
    try:
        subprocess.Popen(["ollama", "serve"], stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
    except Exception as e:
        return {"ok": False, "action": "respawn-failed", "killed": pids,
                "reason": str(e)[:200]}
    for _ in range(40):                           # up to ~20s for it to serve
        _t.sleep(0.5)
        if probe(timeout=10):
            return {"ok": True, "action": "daemon-restart", "killed": pids,
                    "health": health()}
    return {"ok": False, "action": "daemon-restart", "killed": pids,
            "reason": _HEALTH.get("error") or "did not recover",
            "hint": _restart_hint(_HEALTH.get("error") or ""),
            "health": health()}


def restart_backend() -> dict:
    """Unload the embedding model so the next request reloads it. This is the
    documented Ollama way to recycle a wedged model process (keep_alive: 0);
    there is no shelling out, so it works wherever the daemon is reachable.
    Returns the health after a probe, so the caller knows if it actually
    recovered rather than just that the request was sent."""
    be = backend()
    if be != "ollama":
        return {"ok": False, "reason": "restart only applies to the local "
                                       "ollama backend (current: %s)" % (be or "none")}
    base = os.environ.get("OLLAMA_URL") or OLLAMA_URL
    model = os.environ.get("OLLAMA_EMBED_MODEL") or OLLAMA_MODEL
    try:
        req = urllib.request.Request(
            base + "/api/generate",
            data=json.dumps({"model": model, "keep_alive": 0}).encode(),
            headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=30).read()
    except Exception as e:                 # unload is best-effort; probe decides
        pass
    try:
        embed_texts(["probe"], "ollama")
        _mark(True, be="ollama")
        return {"ok": True, "health": health()}
    except Exception as e:
        _mark(False, e, be="ollama")
        # A model unload did not fix it, so the fault is below the model.
        # Escalate to recycling the daemon rather than telling the user to go
        # do it by hand - that was the gap they hit.
        out = restart_daemon()
        if out.get("ok"):
            return {"ok": True, "escalated": True, "action": out.get("action"),
                    "health": health()}
        return {"ok": False, "escalated": True, "reason": str(e)[:300],
                "hint": out.get("hint") or _restart_hint(e),
                "action": out.get("action"), "health": health()}


def _restart_hint(err) -> str:
    """Unloading the MODEL cannot fix a dead DAEMON. Observed in the wild:
    'llama-server process has terminated ... MTLCompilerService' - the GPU
    compiler service died, so every reload crashes too. Say what will actually
    work instead of implying the button should have been enough. fable will not
    kill a system process on the user's behalf."""
    t = str(err).lower()
    if "mtlcompiler" in t or "llama-server" in t or "terminated" in t:
        return ("the ollama model process crashed at the GPU layer, which a "
                "model reload cannot repair - quit and reopen the Ollama app "
                "(or `pkill ollama` and relaunch), then retry")
    if "500" in t:
        return ("ollama is reachable but erroring - check `ollama serve` logs; "
                "if it names a metal/gpu failure, restart the Ollama app")
    if "refused" in t or "urlopen" in t:
        return "ollama is not running - start it, then retry"
    return "check that the embedding backend is running and the model is pulled"


def semantic_hits(db_path: str, query: str, limit: int = 10):
    """Top card matches by cosine; [] if no backend or no embeddings.

    A failure here is RECORDED, not swallowed - see _HEALTH."""
    be = backend()
    if not be:
        _mark(False, "no embedding backend")
        return []
    rows = _vectors(db_path)
    if not rows:
        _mark(False, "no embeddings stored")
        return []
    try:
        qvec = embed_texts([query], be)[0]
    except (EmbeddingError, urllib.error.URLError, OSError) as e:
        _mark(False, e, be=be)
        _log_embed_failure(db_path, e)
        return []
    _mark(True, be=be)
    return _neighbors(rows, qvec, limit)


def similar(db_path: str, prompt_id: str, limit: int = 8):
    """Nearest-neighbour threads to a given one (more-like-this), by card/
    thread embedding cosine. [] if no backend/embeddings or id not embedded —
    no re-embedding, it reuses the vectors already stored."""
    if not backend():
        return []
    rows = _vectors(db_path)
    selfvecs = [vec for pid, vec in rows if pid == prompt_id]
    if not selfvecs:
        return []
    return _neighbors(rows, selfvecs[0], limit, exclude=prompt_id)


def card_vectors(db_path: str, project: str = None):
    """(prompt_id, vec) for CARD embeddings only, optionally scoped to a
    project — the scout matches against card vectors, not thread vectors, and
    scoping keeps the per-turn cosine fast."""
    conn = fdb.connect(db_path)
    try:
        if project:
            q = ("SELECT e.prompt_id, e.vec, e.dim FROM embeddings e "
                 "JOIN threads t ON t.prompt_id = e.prompt_id "
                 "JOIN sessions s ON s.session_id = t.session_id "
                 "WHERE e.kind='card' AND s.project LIKE ?")
            args = (f"%{project}%",)
        else:
            q = "SELECT prompt_id, vec, dim FROM embeddings WHERE kind='card'"
            args = ()
        return [(pid, _unpack(b, d)) for pid, b, d in conn.execute(q, args)]
    finally:
        conn.close()


def scout_vector_hits(db_path: str, query: str, project: str = None,
                      limit: int = 8):
    """Top CARD matches for a prompt by cosine — the scout's semantic matcher.
    Returns [(prompt_id, cosine)]; [] if no embedding backend. Project-scoped
    first; meaning-based so an indirect prompt still finds its thread."""
    be = backend()
    if not be:
        return []
    try:
        qvec = embed_texts([query], be)[0]
    except (EmbeddingError, urllib.error.URLError, OSError):
        return []
    rows = card_vectors(db_path, project)
    return _neighbors(rows, qvec, limit)


def cmd_embed(args) -> int:
    source = getattr(args, "source", "both") or "both"
    stats = embed(args.db, source=source,
                  on_progress=lambda m: print(m, flush=True))
    print(json.dumps(stats))
    return 0
