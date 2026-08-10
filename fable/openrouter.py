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
# The default must need NO per-model params, because a caller that passes only a
# prompt gets this one. nemotron-nano-9b-v2 is the measured choice on both
# counts: 4/4 cards in the 2026-08-10 trial and 274/276 successes in live
# production. Deeper models exist (see cards.MODEL_PARAMS) but they need
# reasoning disabled, and a default that silently requires a parameter is a
# default that breaks for whoever forgets it.
#
# It replaced inclusionai/ling-3.0-flash:free, which OpenRouter moved off the
# free tier around 2026-08-06. That left a DEAD slug as the default for four
# days: every call that did not name a model explicitly hit the no-paid guard
# and raised. Verify a default against the live catalogue, not against memory.
DEFAULT_MODEL = "nvidia/nemotron-nano-9b-v2:free"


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


def approved_paid_models() -> set:
    """Slugs the user EXPLICITLY approved for billable use.

    Written only by the dashboard's Settings approval flow, one slug at a time,
    behind a confirm. This is the sole route to a paid call: fable never starts
    spending on its own, and it never asks for blanket permission either."""
    try:
        from fable import paths
        return {str(m) for m in
                (paths.load_config().get("paid_models_approved") or [])}
    except Exception:
        return set()


def legacy_blanket_optin() -> bool:
    """FABLE_ALLOW_PAID used to grant permission for EVERY paid model at once.

    It no longer grants anything. A single env var set once in a shell is
    invisible at the moment money is spent and cannot be revoked from the UI,
    which is exactly what per-model approval exists to fix. Recognised only so
    chat() can tell a user who set it where the real control now lives."""
    return str(os.environ.get("FABLE_ALLOW_PAID", "")).strip().lower() in (
        "1", "true", "yes", "on")


_FREE_IDS = {"t": 0.0, "ids": frozenset()}


def _catalogue_path() -> str:
    """Last-known-good catalogue, on disk. Without it, every process start with
    no network lands in the UNKNOWN state, where the guard can only fall back to
    trusting the slug's name — the weakest branch. Persisting it makes unknown
    rare instead of routine."""
    from fable.paths import home
    return os.path.join(home(), "free_models.json")


def free_model_ids(timeout: float = 8.0) -> frozenset:
    """Slugs OpenRouter prices at ZERO right now, from its own catalogue.

    Returns an EMPTY set only when the price of NOTHING is known — no live
    answer and no cached one. Callers must read empty as "unknown", never as
    "nothing is free". Cached ~1h in memory and persisted to disk, so a network
    blip degrades to yesterday's prices rather than to no prices at all."""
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
        if _FREE_IDS["ids"]:
            return _FREE_IDS["ids"]                  # warm in-memory cache
        try:                                         # cold: last good on disk
            with open(_catalogue_path()) as f:
                disk = {str(x) for x in (json.load(f).get("ids") or [])}
            if disk:
                _FREE_IDS.update(t=now, ids=frozenset(disk))
                return _FREE_IDS["ids"]
        except Exception:
            pass
        return frozenset()                           # genuinely unknown
    _FREE_IDS.update(t=now, ids=frozenset(ids))
    try:
        with open(_catalogue_path(), "w") as f:
            json.dump({"t": now, "ids": sorted(ids)}, f)
    except OSError:
        pass
    return _FREE_IDS["ids"]


def is_free_model(model) -> bool:
    """Is this slug free to call? PRICE is the truth, not the name.

    The ':free' suffix used to be a fast path that returned True WITHOUT
    consulting price. That was a hole, and a live one: inclusionai/
    ling-3.0-flash:free kept its suffix when OpenRouter moved it off the free
    tier, so the guard reported it free while the catalogue priced it. It was
    the default model at the time. Only OpenRouter's habit of 404-ing a retired
    free slug kept it from billing silently — their behaviour, not our
    guarantee.

    So the catalogue decides whenever the catalogue is known:
      in it            -> free
      known, not in it -> NOT free, whatever the name says
      unknown          -> the suffix is all we have; allowed, and the caller
                          logs it, because refusing here would stop carding on
                          any network blip."""
    m = str(model or "")
    ids = free_model_ids()
    if ids:
        return m in ids
    return m.endswith(":free")


def price_unknown(model) -> bool:
    """True when the answer above rested on the slug's NAME, not its price —
    i.e. the catalogue was unreachable. Lets callers surface an incident instead
    of quietly trusting a suffix."""
    return not free_model_ids() and str(model or "").endswith(":free")


def chat(messages, model=None, api_key=None, base_url=None,
         max_tokens=1024, temperature=0.2, retries=3,
         retry_wait=2.0, params=None) -> str:
    """One chat completion; returns the assistant message content.

    `params` is merged into the request body for per-model controls the caller
    needs and this signature should not enumerate. The case that forced it:
    OpenRouter's reasoning models spend their whole budget thinking and return
    no JSON, which reads in a bake-off as "cannot follow the schema". Measured
    2026-07-29 vs 2026-08-10 on the same prompts — nemotron-3-super-120b went
    from 0/9 fields to 4/4 cards purely by sending
    {"reasoning": {"enabled": False}}. Without a passthrough, that model cannot
    be used at all, and the rotation cannot record WHY a model needs it."""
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
    if not is_free_model(model) and model not in approved_paid_models():
        extra = ("\nFABLE_ALLOW_PAID is set, but it no longer grants anything: "
                 "a single env var is invisible at the moment money is spent "
                 "and cannot be revoked from the UI. Approve this exact model "
                 "in Settings instead." if legacy_blanket_optin() else "")
        raise OpenRouterError(
            "refusing to call %r: OpenRouter does not price it at zero and "
            "fable never spends money on its own. Pick a currently-free model "
            "(the dashboard lists them live from /api/models/free), or approve "
            "this model explicitly in Settings -> Models.%s" % (model, extra))
    base_url = base_url or os.environ.get("OPENROUTER_BASE_URL",
                                          DEFAULT_BASE_URL)

    body = {
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
    }
    # merged, not overwritten in place: the named arguments stay the source of
    # truth for the four keys above, so a stray params entry cannot silently
    # change the model or drop the messages.
    for k, v in (params or {}).items():
        if k not in body:
            body[k] = v
    payload = json.dumps(body).encode()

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
