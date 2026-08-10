#!/usr/bin/env python3
"""Qualify a candidate carder model BEFORE it touches your memory.

Why this file exists at all: the 2026-07-29 bake-off that chose the current
rotation lived in /tmp and was thrown away, so on 2026-08-10 the same questions
had to be answered from scratch off telemetry. A qualification harness that is
not committed is a qualification harness you will run once.

WHAT IT MEASURES (all objective, no human, no paid API)

  format      the response yields a JSON object with a non-empty title. This is
              what separated the usable models from the giants in the last
              bake-off: nemotron-3-super-120b and ultra-550b answered fluently
              and ignored the schema completely.

  types       every list-shaped field is ACTUALLY a list. Checked on the RAW
              object, deliberately: cards.parse_card does
                  [str(x) for x in obj.get("lessons") or []]
              so a model returning "Verify offsets" as a bare string is silently
              shredded into 14 single-character "lessons". Measured on the real
              index: 2,738 of nemotron's 2,742 gate drops were exactly this, and
              it filled 49% of the card_drops triage queue with junk. parse_card
              MASKS the defect, so trialling its output cannot detect it.

  coverage    how many of the 9 card fields are populated.

  survives    fraction of gated entries that clear cards._structural_drops.
              Deliberately structural-ONLY: cards._critic_drops calls the
              provider, so judging candidate X with critic X measures
              self-consistency, not quality. Qualification must never let a
              candidate grade itself.

  grounded    do the files / salient_entities the card asserts actually OCCUR in
              the thread? This is the strongest free signal available: a model
              inventing paths that are not in the transcript is hallucinating,
              and `in` detects it with no judge and no cost.

  secs        wall clock. A model that is correct and unusably slow is unusable.

  chars       summary length. NOT a gate - it is a depth signal. nemotron passes
              every mechanical check and still writes 208-char summaries against
              ling's 433, so depth has to be watched separately or you promote a
              model that is merely well-formed.

USAGE
  .venv/bin/python scripts/model_trial.py                      # default slate
  .venv/bin/python scripts/model_trial.py model-a model-b ...  # explicit
  FABLE_TRIAL_THREADS=5 .venv/bin/python scripts/model_trial.py

Reasoning-mode models are trialled with reasoning DISABLED where OpenRouter
supports it: a thinking model can burn the whole timeout before emitting any
JSON, which reads as "cannot follow the format" when it is really "never got to
the answer". Both are disqualifying in production, but they are different bugs
and only one of them is fixable by a parameter.
"""
import json
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from fable import cards, openrouter, paths, taxonomy  # noqa: E402
from fable.recall import render_thread  # noqa: E402

# Fields the card schema declares as lists. A string here is the defect above.
LIST_FIELDS = ("topics", "decisions", "ideas", "features", "lessons", "gotchas",
               "open_questions", "directives", "files", "cues",
               "salient_entities")
SCORED_FIELDS = ("title", "summary", "type", "outcome", "topics", "decisions",
                 "gotchas", "lessons", "tags")

# Frozen anchor: this thread defeated gpt-oss-120b and is the reason the first
# bake-off used real prompts instead of toys. Keep it in every slate.
HARD_THREAD = "13134019-45a7-40bd-8277-63431b9f1de5"

# Candidates are trialled with reasoning off where the model supports it.
NO_REASONING = {"enabled": False}
DEFAULT_SLATE = [
    ("nvidia/nemotron-nano-9b-v2:free", None),          # current live carder
    ("inclusionai/ling-3.0-tiny:free", None),           # ling-3.0-flash went paid
    ("nvidia/nemotron-3-ultra-550b-a55b:free", NO_REASONING),
    ("nvidia/nemotron-3-super-120b-a12b:free", NO_REASONING),
]


def golden_threads(db, n=4):
    """The hard thread plus one real thread per size band. Size bands matter:
    the last bake-off's failures were concentrated on the long ones."""
    c = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
    try:
        out = []
        if c.execute("SELECT 1 FROM threads WHERE prompt_id=?",
                     (HARD_THREAD,)).fetchone():
            out.append(HARD_THREAD)
        for lo, hi in ((500, 1500), (1500, 4000), (4000, 9000), (9000, 20000)):
            r = c.execute(
                "SELECT prompt_id FROM threads WHERE est_tokens BETWEEN ? AND ?"
                " ORDER BY last_ts DESC LIMIT 1", (lo, hi)).fetchone()
            if r:
                out.append(r[0])
        return out[:n]
    finally:
        c.close()


def call(model, prompt, reasoning=None, max_tokens=4096, timeout=300):
    # "provider:model" (claude-cli:haiku, anthropic:haiku) routes through
    # providers.complete so the SPEND GUARD applies. Deliberately not bypassed:
    # a harness that could trial a billable model without approval would be a
    # hole straight through the control it is meant to help you evaluate.
    # Unapproved candidates surface as SKIPPED, not as a silent charge.
    if model.split(":", 1)[0] in ("claude-cli", "anthropic", "ollama"):
        from fable.providers import complete
        prov, _, mdl = model.partition(":")
        t0 = time.time()
        out = complete(prompt, provider=prov, model=mdl or "haiku",
                       max_tokens=max_tokens)
        return out, time.time() - t0, "stop"
    body = {"model": model, "temperature": 0.2, "max_tokens": max_tokens,
            "messages": [{"role": "user", "content": prompt}]}
    if reasoning is not None:
        body["reasoning"] = reasoning
    req = urllib.request.Request(
        "https://openrouter.ai/api/v1/chat/completions",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer " + os.environ["OPENROUTER_API_KEY"]})
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=timeout) as r:
        d = json.loads(r.read())
    dt = time.time() - t0
    ch = (d.get("choices") or [{}])[0]
    return (ch.get("message") or {}).get("content") or "", dt, ch.get(
        "finish_reason")


def type_violations(obj):
    """List fields the model returned as a bare string. parse_card would turn
    each into one item per CHARACTER, so this must run on the raw object."""
    return [f for f in LIST_FIELDS if isinstance(obj.get(f), str)
            and obj.get(f).strip()]


def grounding(card, thread_text):
    """Fraction of asserted files/entities that actually occur in the thread.
    Deterministic hallucination check - no judge, no cost."""
    claims = [str(x) for x in (card.get("files") or [])]
    claims += [str(x) for x in (card.get("salient_entities") or [])]
    claims = [c for c in claims if len(c.strip()) >= 4]
    if not claims:
        return None
    low = thread_text.lower()
    hit = sum(1 for c in claims if c.lower().strip() in low)
    return hit / len(claims)


def survives(card):
    """Fraction of gated entries clearing the STRUCTURAL tripwire. No critic:
    a candidate must never be its own judge."""
    gen = sum(len(card.get(f) or []) for f in cards._GATED_FIELDS)
    if not gen:
        return None
    return 1 - (len(cards._structural_drops(card)) / gen)


def trial(model, reasoning, prompts):
    ok = 0
    secs, cov, grd, srv, chars = [], [], [], [], []
    viol, notes = set(), []
    for pid, prompt, text in prompts:
        try:
            raw, dt, fin = call(model, prompt, reasoning)
            secs.append(dt)
            obj = cards._first_json_object(raw)
            if not obj or not str(obj.get("title", "")).strip():
                notes.append("%s:no-json(%s)" % (pid[:8], fin))
                continue
            viol.update(type_violations(obj))
            card = cards.parse_card(raw)
            ok += 1
            cov.append(sum(1 for f in SCORED_FIELDS if card.get(f)))
            chars.append(len(card.get("summary") or ""))
            g = grounding(card, text)
            if g is not None:
                grd.append(g)
            s = survives(card)
            if s is not None:
                srv.append(s)
        except urllib.error.HTTPError as e:
            notes.append("%s:HTTP%s" % (pid[:8], e.code))
        except Exception as e:
            notes.append("%s:%s" % (pid[:8], type(e).__name__))
    avg = lambda v: (sum(v) / len(v)) if v else float("nan")   # noqa: E731
    return {"model": model, "reasoning_off": reasoning is not None,
            "cards": "%d/%d" % (ok, len(prompts)), "secs": avg(secs),
            "coverage": avg(cov), "grounded": avg(grd), "survives": avg(srv),
            "chars": avg(chars), "types": sorted(viol), "notes": notes,
            "ok": ok, "total": len(prompts)}


def verdict_for(r):
    """pass / fail, from the gates that can be judged without a human.

    A model FAILS if it cannot produce a card at all, or if it hallucinates:
    grounding below 0.8 means a fifth of the files and entities it asserted are
    not in the thread it was shown. Everything else - depth, speed, field
    coverage - is reported, not gated, because none of it can be judged
    mechanically.

    TYPE VIOLATIONS ARE REPORTED, NOT FATAL, and that is a deliberate reversal.
    They were fatal when written, because a string-valued `lessons` was iterated
    per CHARACTER and shredded into single-letter entries. cards._as_list now
    coerces a bare string to a one-element list, so the same model output lands
    correctly. Keeping it fatal would have failed nemotron-nano-9b-v2 - measured
    274/276 in live production - over a defect fable already absorbs. A gate
    that condemns your best working model for a bug you fixed is a broken gate.
    The count still rides along in the evidence, because it is real information
    about the model even when it is harmless."""
    if r["ok"] == 0:
        return "fail"
    g = r["grounded"]
    if g == g and g < 0.8:            # NaN means "not measurable", not "bad"
        return "fail"
    return "pass"


def record_trial(db_path, r):
    """Persist to model_trials so the carder-down modal can RANK on measured
    evidence. Printing a table and forgetting it is how the 2026-07-29 bake-off
    was lost, forcing a full re-derivation on 2026-08-10."""
    import datetime
    from fable import db as fdb
    nz = lambda v: 0.0 if v != v else float(v)     # noqa: E731  (NaN -> 0)
    conn = fdb.connect(db_path)
    try:
        conn.execute(
            "INSERT OR REPLACE INTO model_trials(model, ts, cards_ok, "
            "cards_total, coverage, grounded, survives, type_violations, secs, "
            "summary_chars, params, verdict) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (r["model"],
             datetime.datetime.now(datetime.timezone.utc).isoformat(
                 timespec="seconds"),
             r["ok"], r["total"], nz(r["coverage"]), nz(r["grounded"]),
             nz(r["survives"]), len(r["types"]), nz(r["secs"]),
             int(nz(r["chars"])),
             "reasoning off" if r["reasoning_off"] else "",
             verdict_for(r)))
        conn.commit()
    finally:
        conn.close()


def main(argv):
    openrouter.load_env()
    if not os.environ.get("OPENROUTER_API_KEY"):
        print("no OPENROUTER_API_KEY (fable/.env)")
        return 2
    db = paths.default_db()
    n = int(os.environ.get("FABLE_TRIAL_THREADS", "4"))
    pids = golden_threads(db, n)
    prompts = []
    for pid in pids:
        text = render_thread(db, pid, budget=cards.THREAD_BUDGET_TOKENS,
                             sentinel=False)
        prompts.append((pid, cards.PROMPT.format(
            thread=text, taxonomy=taxonomy.prompt_block()), text))
    print("golden threads: %s" % [(p[:8], len(t)) for p, _, t in prompts])

    free = openrouter.free_model_ids()
    slate = ([(m, NO_REASONING if "ultra" in m or "super" in m else None)
              for m in argv] if argv else DEFAULT_SLATE)
    print()
    hdr = "%-44s %-7s %-6s %-8s %-9s %-9s %-6s %s"
    print(hdr % ("MODEL", "cards", "secs", "coverage", "grounded", "survives",
                 "chars", "type-violations"))
    print("-" * 118)
    for model, reasoning in slate:
        routed = model.split(":", 1)[0] in ("claude-cli", "anthropic", "ollama")
        if not routed and free and model not in free:
            print("%-44s SKIPPED - not price-zero on OpenRouter right now"
                  % model.replace(":free", ""))
            continue
        r = trial(model, reasoning, prompts)
        try:
            record_trial(db, r)        # persist BEFORE printing: a crash in the
        except Exception as e:         # formatting must not lose the measurement
            print("  ! could not record trial: %s" % e)
        print(hdr % (
            model.replace(":free", "") + (" [no-reason]" if r["reasoning_off"]
                                          else ""),
            r["cards"], "%.0f" % r["secs"], "%.1f/9" % r["coverage"],
            "%.0f%%" % (100 * r["grounded"]) if r["grounded"] == r["grounded"]
            else "-",
            "%.0f%%" % (100 * r["survives"]) if r["survives"] == r["survives"]
            else "-",
            "%.0f" % r["chars"] if r["chars"] == r["chars"] else "-",
            ",".join(r["types"]) or "none"))
        if r["notes"]:
            print("%-44s   ! %s" % ("", "; ".join(r["notes"][:4])))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
