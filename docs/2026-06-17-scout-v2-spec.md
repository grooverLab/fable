# Spec — fable Scout v2 (carder-built index, credibility-first)

- **Date:** 2026-06-17
- **Status:** Implemented (offline index + fast hook path); **dormant by design**
  until the re-card builds cues + the score scale is calibrated (see §6).
- **Supersedes:** the hand-tuned v1 (`2026-06-16-fable-scout-hook-spec.md`).

## 0. The principle that drives every choice
A proactive memory tool's only currency is **credibility**. One wrong, low-value
fire trains the agent (and the user) to ignore the banner — and that trust never
comes back. So the scout's rule is **hold on unless near-certain**. Under-push
always beats over-push. Precision ≫ recall.

## 1. Two clocks that never touch
The reason the scout can be both smart and fast: the intelligence is precomputed
offline; the per-turn path is a dumb-fast reader.

- **Offline (the carder — async, may be slow, may call a model):** reads full
  threads, emits cards + tags + **cues** + **salient_entities**, writes them into
  the index. Latency here is irrelevant — it runs after the turn.
- **Per-turn (the hook — must finish in tens of ms):** regex reject → match →
  ONE lean query → inject. **Never** calls a model, the network, embeddings, or
  an NER. It physically cannot hold the main model.

## 2. The offline half — the carder builds the index
The carder (gen 3, `cards.py`) now also extracts, in the SAME single pass:
- **`cues`** — 3–6 anticipated USER prompts this thread would later *answer*, in
  natural phrasing ("why did we pick X over Y", "fix the Z handler"). These are
  recall triggers: a future prompt that matches a cue is a high-confidence hit.
- **`salient_entities`** — the distinctive named things the thread is really
  about (specific identifiers/files/features), lowercase.

Both are stored on `cards` (`cues`, `salient_entities` TEXT/JSON columns) AND
folded into the card's FTS row, so the scout's bm25 search matches a thread by
**what it answers**. The carder's structured output also doubles as a
**distillation dataset** for the local-model roadmap (§7) — free byproduct.

## 3. The per-turn half — the fast, card-only hook path
`hook._scout` stages (all local):
0. **cheap reject** — acks / < 12 chars → silent (~4 ms).
1. **classify** — past-work deixis OR specific entities (identifier shapes +
   plain words that are known tag values in the SPECIFIC families).
2. **activation gate** — `_project_mature`: stay silent until the cwd's project
   has ≥ `_SCOUT_MIN_THREADS` carded threads. Cold-start = silent (correct —
   nothing to recall yet); a thin index never pushes.
3. **retrieve** — `recall.scout_search`: FTS-bm25 over **CARD ROWS ONLY**
   (`kind='card'`), `LIMIT 8`. **This is the speed fix: 13 ms vs 1267 ms** — the
   scout never touches the multi-GB raw-record corpus, only the small card
   summaries. bm25 is length-normalized, so a big thread can't dominate.
   Wrapped in a **0.5 s timeout backstop** (abandon → inject nothing).
4. **gate** — keep a hit only if `score_pct ≥ _SCOUT_FLOOR` (HIGH, §6) AND the
   hit's title/snippet/decisions actually contain an extracted entity.
5. **project re-rank** — same-project hits first; cross-project ranked BELOW.
6. **inject** — compact decision-first `<fable-scout>` teaser.

Anti-inception: `extract._FABLE_DIRECTIVE` strips every `<fable-*>` span before
indexing, so injected teasers never re-enter the index.

Measured (this corpus): silent 4 ms · deixis→resume 17 ms · entity→card-search
21 ms. The 7 GB vault is never scanned.

## 4. Project-specific, not global
The threads are stored under the cwd-derived `sessions.project`. The scout scopes
to the current cwd's project and ranks same-context memory above cross-project —
global memory is allowed in only as a lower-ranked tail, never on top.

## 5. Activation gate (graduated, overrides v1's "teach early")
v1 said "push more early to build the habit." **v2 reverses that**: early,
low-quality pushes breed banner-blindness you can't recover. So the scout stays
dormant until the project's index is mature, then fires only at high confidence.
It earns its way to firing.

## 6. The floor, and why the scout is currently DORMANT (calibration)
`_SCOUT_FLOOR = 90`. On today's score scale, even a genuinely correct match caps
at ~76% (measured), so **at 90 the scout fires never — it holds.** That is the
intended safe default (better silent than wrong), but for 90% to become a
*meaningful, reachable* bar, two things must land:
1. **The cue index (re-card).** A near-exact match of the prompt to a thread's
   anticipated cue is a far stronger bm25 hit than today's fuzzy title/summary
   match — that's what pushes a true match toward 90%.
2. **Score-scale calibration.** Whether a confident cue-match actually *reads* as
   90% depends on `_SCORE_HALF` in the score_pct formula. After the re-card,
   measure the real cue-match score distribution and tune the scale + floor so
   "confident cue match ≈ 90 %+, fuzzy < 90 %." Until then, 90 = held.

Sequence: ship fast card-only + high floor (scout holds, zero noise) → re-card
builds cues → measure → calibrate scale + floor. This is the v1 "τ-tuning / P3
conversion" work, now concrete and grounded in the credibility principle.

## 7. Local-model roadmap (offline only — never in the hook path)
The carder's structured output is labeled `(thread → card/tags/cues)` data — a
distillation set that grows every session. Roadmap, climbed only as far as
needed:
1. **Now (free):** persist that structured output (done — the cards ARE the set).
2. **Off-the-shelf local inference** via Ollama (already used for embeddings) —
   no training; score a small model's agreement vs gpt-oss-120b on a holdout.
3. **Optional LoRA distill** if rung 2 isn't good enough — user-fitted; heavy,
   opt-in, occasional (NOT silent-continuous; on-device training is resource-
   visible). Localize the **tagger first** (bounded output, easiest), then the
   scout matcher (no model — the index), full carding last.
4. **Ship inference** as a llama.cpp / Rust (candle) binary — self-contained, no
   torch at inference. Aligns with the QT Rust trajectory.
5. **Confidence-gated switch:** keep scoring local-vs-teacher; flip the default
   once agreement ≥ X % over N threads → local default, escalate hard threads to
   cloud (a hybrid, the realistic end-state).

**Decided:** open model (gpt-oss-120b) is sufficient to build this data (it has
both sides of the transcript; it's comprehension, not reasoning-hard). **Local
NER dropped** — torch breaks the stdlib-only constraint and is redundant (the
carder LLM is a better, context-aware entity engine). Strongest driver for
localization is **privacy** (transcripts stop leaving the machine), then cost /
rate-limit independence — not latency (carding is offline).

## 8. Deferred
- Score-scale calibration + fire/conversion logging (§6) — the loop that makes
  the floor data-driven instead of a guess.
- Post-compaction model recovery pack (related demand-engine work, separate).
- Per-thread cooldown; graduated-τ taper once the agent reliably self-calls.
