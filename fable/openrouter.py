"""Minimal OpenRouter chat client — stdlib only.

Free-tier friendly: RPM throttle, 429/5xx backoff. The card pass uses the
free Gemma model by default; the key lives in .env (never committed).
"""
import json
import os
import time
import urllib.error
import urllib.request

DEFAULT_BASE_URL = "https://openrouter.ai/api/v1"
# the only free slug still serving as of 2026-07-26 (gemma-4-31b:free 429s hard,
# gpt-oss-120b:free / qwen3-coder:free / nex-n2-pro:free were retired to paid-only)
# Measured 2026-07-29 over five real card prompts: 5/5 cards at 8s average
# vs gpt-oss-20b's 3/5 at 93s. See cards.FREE_ROTATION for the full table.
DEFAULT_MODEL = "inclusionai/ling-3.0-flash:free"


class OpenRouterError(Exception):
    pass


def env_path() -> str:
    """Canonical .env location: FABLE_ENV override, else ~/.fable/.env."""
    if os.environ.get("FABLE_ENV"):
        return os.environ["FABLE_ENV"]
    from fable.paths import home
    return os.path.join(home(), ".env")


def save_env(updates: dict) -> str:
    """Merge KEY=VALUE updates into the .env file (0600) and the live env."""
    path = env_path()
    lines = []
    if os.path.exists(path):
        with open(path) as f:
            lines = f.read().splitlines()
    done = set()
    for i, line in enumerate(lines):
        key = line.split("=", 1)[0].strip()
        if key in updates and not line.lstrip().startswith("#"):
            lines[i] = f"{key}={updates[key]}"
            done.add(key)
    for key, val in updates.items():
        if key not in done:
            lines.append(f"{key}={val}")
    with open(path, "w") as f:
        f.write("\n".join(lines) + "\n")
    os.chmod(path, 0o600)
    for key, val in updates.items():
        os.environ[key] = val
    return path


def load_env(path: str = None, override: bool = False) -> None:
    """Load KEY=VALUE lines from .env. By default real environment variables
    win; pass override=True to hot-reload .env values over them — so a key
    changed in the dashboard or .env takes effect with no server restart.

    Default search order: FABLE_ENV, ./.env, then <repo-root>/.env."""
    if path is None:
        repo_env = os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")
        for candidate in (env_path(), repo_env, ".env"):
            if candidate and os.path.exists(candidate):
                path = candidate
                break
        else:
            return
    if not os.path.exists(path):
        return
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            key, val = key.strip(), val.strip().strip('"').strip("'")
            if key and (override or key not in os.environ):
                os.environ[key] = val


def reload_env(path: str = None) -> None:
    """Force-reload .env over the live environment (called at the start of
    each backfill run so a freshly-set key works without a restart)."""
    load_env(path, override=True)


_last_call = [0.0]


def _throttle():
    rpm = float(os.environ.get("OPENROUTER_RPM", "15") or 15)
    min_gap = 60.0 / max(rpm, 0.001)
    wait = _last_call[0] + min_gap - time.monotonic()
    if wait > 0:
        time.sleep(wait)
    _last_call[0] = time.monotonic()


def paid_allowed() -> bool:
    """True only if the user DELIBERATELY opted into billable models.
    Default false: fable never starts spending on its own (see chat())."""
    return str(os.environ.get("FABLE_ALLOW_PAID", "")).strip().lower() in (
        "1", "true", "yes", "on")


_FREE_IDS = {"t": 0.0, "ids": frozenset()}


def free_model_ids(timeout: float = 8.0) -> frozenset:
    """Slugs OpenRouter prices at ZERO right now, from its own catalogue.

    Returns an EMPTY set on any failure, which callers must read as "unknown",
    never as "nothing is free" — is_free_model() only ever widens what's allowed
    with this, so an unreachable catalogue degrades to the suffix rule rather
    than to letting a paid model through. Cached ~1h."""
    now = time.time()
    if _FREE_IDS["ids"] and now - _FREE_IDS["t"] < 3600:
        return _FREE_IDS["ids"]
    ids = set()
    try:
        req = urllib.request.Request(DEFAULT_BASE_URL + "/models",
                                     headers={"User-Agent": "fable/free-ids"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            cat = json.loads(r.read().decode("utf-8"))
        for m in (cat.get("data") or []):
            pr = m.get("pricing") or {}
            try:
                if float(pr.get("prompt", 1)) == 0 and \
                        float(pr.get("completion", 1)) == 0:
                    ids.add(m.get("id"))
            except (TypeError, ValueError):
                continue
    except Exception:
        return _FREE_IDS["ids"] or frozenset()   # keep any warm cache
    _FREE_IDS.update(t=now, ids=frozenset(ids))
    return _FREE_IDS["ids"]


def is_free_model(model) -> bool:
    """Is this slug free to call? PRICE is the truth, not the name.

    ':free' is only a naming convention — OpenRouter also serves genuinely
    zero-priced slugs without it (openrouter/free, the lyria previews), and a
    suffix-only rule refused those while telling the user they were free. So the
    fast path stays the suffix (no network on the hot path), and anything else is
    checked against the catalogue's actual prices."""
    m = str(model or "")
    if m.endswith(":free"):
        return True
    return m in free_model_ids()


def chat(messages, model=None, api_key=None, base_url=None,
         max_tokens=1024, temperature=0.2, retries=3,
         retry_wait=2.0) -> str:
    """One chat completion; returns the assistant message content."""
    if api_key is None:
        api_key = os.environ.get("OPENROUTER_API_KEY", "")
    if not api_key:
        raise OpenRouterError(
            "no API key. Set OPENROUTER_API_KEY in the environment or in "
            "fable/.env (see .env.example), then re-run.")
    model = model or os.environ.get("OPENROUTER_MODEL", DEFAULT_MODEL)
    # ── NO AUTONOMOUS PAID SPEND ──────────────────────────────────────────────
    # Every OpenRouter call funnels through here, so this is the one place a
    # retired free slug could quietly turn into a billable one. OpenRouter's 404
    # for a dead free model literally reads "use this slug instead: <paid slug>",
    # so any well-meaning fallback that followed that hint would start charging
    # without the user ever choosing it. fable does not spend money on its own:
    # it says the model is gone and lets the user pick a live free one.
    if not is_free_model(model) and not paid_allowed():
        raise OpenRouterError(
            "refusing to call %r: OpenRouter does not price it at zero and "
            "fable never spends money on its own. Pick a currently-free model "
            "(the dashboard lists them live from /api/models/free), or set "
            "FABLE_ALLOW_PAID=1 to opt in deliberately." % (model,))
    base_url = base_url or os.environ.get("OPENROUTER_BASE_URL",
                                          DEFAULT_BASE_URL)

    payload = json.dumps({
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
    }).encode()

    attempt = 0
    while True:
        _throttle()
        req = urllib.request.Request(
            base_url.rstrip("/") + "/chat/completions",
            data=payload,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
                "HTTP-Referer": "https://github.com/local/fable",
                "X-Title": "fable transcript recall",
            })
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                raw = resp.read().decode("utf-8", "replace")
            try:
                body = json.loads(raw)
            except json.JSONDecodeError:
                # empty / HTML / truncated body — overloaded free tier or an
                # auth/quota problem. Surface a clear, typed (retriable)
                # error instead of a raw "Expecting value" JSON exception.
                raise OpenRouterError(
                    "provider returned a non-JSON or empty response "
                    "(overloaded, or an auth/quota issue) — first 160 chars: "
                    f"{raw[:160]!r}")
            try:
                content = body["choices"][0]["message"]["content"]
            except (KeyError, IndexError, TypeError):
                raise OpenRouterError(f"unexpected response shape: "
                                      f"{json.dumps(body)[:500]}")
            if not content or not str(content).strip():
                raise OpenRouterError("provider returned an empty completion "
                                      "(overloaded / rate-limited)")
            return content
        except urllib.error.HTTPError as e:
            status = e.code
            retryable = status == 429 or status >= 500
            if retryable and attempt < retries:
                attempt += 1
                retry_after = 0.0
                try:
                    retry_after = float(e.headers.get("Retry-After", 0))
                except (TypeError, ValueError):
                    pass
                time.sleep(max(retry_wait * (2 ** (attempt - 1)),
                               min(retry_after, 120)))
                continue
            raise OpenRouterError(
                f"HTTP {status} from OpenRouter after {attempt + 1} "
                f"attempt(s): {e.read().decode(errors='replace')[:300]}")
        except urllib.error.URLError as e:
            if attempt < retries:
                attempt += 1
                time.sleep(retry_wait * (2 ** (attempt - 1)))
                continue
            raise OpenRouterError(f"connection failed: {e}")
