# Spec — fable Scout Hook (the demand engine)

- **Date:** 2026-06-16
- **Status:** Implemented (v1) — `fable/hook.py` `_scout*`, commit `beb2486`. Validated 8/8 on §1's evidence prompts (fires on all 5 memory prompts, silent on the 3 generic/trivial). Stages 0–4 + Stage 5 anti-inception (`extract._FABLE_DIRECTIVE` now strips every `<fable-*>` span) shipped; rides the existing `UserPromptSubmit` hook (no settings change). **Deferred (tuning):** §3 ~200 ms hard timeout + per-thread cooldown; §4 graduated τ; §6 keystone — entity DF uses the `terms` table + the topic/technology/entity/pattern tag-value set for v1; a precomputed IDF index is the refinement.
- **Goal:** make fable *proactive* — instill the behaviour of using fable in an agent that has never used it, by surfacing relevant memory at the moment of need instead of waiting to be called.
- **Mechanism:** `UserPromptSubmit` hook that conditionally injects a compact recall teaser as `hookSpecificOutput.additionalContext`.

---

## 0. Why this exists (the invisible-gap problem)

A memory tool's need is *invisible*: an agent can't notice the absence of context it never had, so it answers from its window and never reaches for recall. Adoption therefore can't depend on the agent deciding to look — the system must surface the gap. The hook is the only per-turn lever that can.

## 1. The evidence that shapes the gate

Ran the scout's retrieval (`fable_search`, limit 3) on 8 realistic prompts:

| Prompt | top score_pct | low_conf | top hit relevant |
|---|---|---|---|
| let's fix the VIX regime detection logic | 72 | no | ✅ |
| why did we choose FTS5 over embeddings for clustering | 52 | no | ❌ |
| continue the auto-rules implementation | 54 | no | ❌ |
| the run_backtest_with_risk function needs updating | 62 | no | ❌ |
| let's pick up where we left off | 45 | no | ❌ |
| write a python function to reverse a linked list | **87** | no | ❌ (generic → must be silent) |
| what does the GIL do in python | **80** | no | ❌ (general knowledge → silent) |
| thanks that works great | 41 | no | ❌ (trivial → silent) |

**Conclusions:**
- `low_confidence` does NOT separate fire-worthy from silent (generic prompts scored *higher* than real ones). **The gate cannot be the search score.**
- Raw-prompt → FTS5 is swamped by stopwords; the distinctive entity gets buried. **Search the extracted entities, not the prompt.**
- The fire signal lives in the prompt: **past-work deixis** + **specific/rare entities**, not common tech words.

## 2. Architecture — staged, prompt-side gate first

```
UserPromptSubmit (prompt on stdin)
  → Stage 0  cheap reject (trivial / no signal)            ── most turns exit here, no fable call
  → Stage 1  prompt classifier: deixis? specific entities? ── deterministic, in-hook, no LLM
  → Stage 2  routed retrieval (entity-search OR resume)    ── only if Stage 1 fired
  → Stage 3  result gate: absolute floor + entity-presence ── verify relevance, else silent
  → Stage 4  inject compact teaser (capped, sentinel-wrapped)
  → Stage 5  capture pipeline strips the sentinel before re-indexing (anti-inception)
```

### Stage 0 — cheap reject (no fable call)
Exit silent if: prompt < ~6 tokens, or pure acknowledgement (`^(thanks|ok|yes|no|cool|great|perfect)\b`), or a continuation with no noun content. Keeps the common case free.

### Stage 1 — prompt classifier (deterministic regex/lexical, sub-ms)
Compute two signals:
- **deixis** — shared-history / past-work markers:
  `\b(we|our|us|earlier|previously|already|again|still|last time|where we left off|why did|how did we|the .{1,40} we (built|made|wrote|chose|decided|did))\b`, plus `continue|resume|pick up`.
- **specific_entities** — extract candidates: `snake_case`/`camelCase` identifiers, `*.rs|*.py|*.ts|...` paths, `CapWordsMultiToken`, back-ticked or quoted terms, hyphenated feature names (`auto-rules`). Then keep only **specific** ones:
  - matches fable's known-entity set (files via `fable_files`, values via `fable_tags`, project names), AND/OR
  - has **low corpus document-frequency** (rare = specific). Drop high-frequency generic tech words (`python, rust, function, test, fix, api, server`) — they fire on everything (this is exactly why "reverse a linked list" / "GIL in python" must NOT fire: their only corpus tokens are generic).

**FIRE if** `deixis` **OR** `specific_entities ≠ ∅`. Else **SILENT**.

### Stage 2 — routed retrieval (only on fire)
- **Entity present** → `fable_search(query = join(specific_entities), limit = 3, project = <cwd work-project if known>)`. Search the *entities*, never the raw prompt.
- **Deixis-only, resume-shaped** (`continue` / `pick up where we left off`, no entity) → `fable_timeline` (or `fable_resume`) for the current project, recency-first → "you last worked on …". Search would return junk here (proven: row 5 above).
- FTS5-only path (fast, deterministic); do **not** wait on embeddings in the hook.

### Stage 3 — result gate (precision is adoption)
Keep a result only if **both**:
1. score clears an **absolute** floor (`low_confidence == false` AND `score_pct ≥ τ`), and
2. **entity-presence check** — the result's `snippet`/`title`/`decisions` actually contains one of the extracted entities (defeats the "matched on common words" false-positive — rows 2/3/4/6/7 above all fail this check and would be correctly dropped).

If nothing survives → **inject nothing.** Under-push beats over-push; a scout that cries wolf trains banner-blindness and kills trust (in both the agent and the user).

### Stage 4 — inject (compact, capped, decision-first)
Emit `hookSpecificOutput.additionalContext`, ≤ ~250 tokens, top 2–3, preferring hits with `type == decision` or non-empty `decisions[]`:

```
<fable-scout>
🧠 fable — prior work on «auto-rules»:
• Write hybrid FTS5-embedding auto-rules design spec (Jun 16) —
  decided: hybrid FTS5-first over embeddings-only (preserves zero-daemon)
• Refine Auto-Rules clustering to use directive-level embeddings (Jun 16)
Recall verbatim: fable_thread("8e3fefed…")  ·  more: fable_search("auto-rules")
This is a pointer surfaced from memory — verify before relying on it.
</fable-scout>
```

### Stage 5 — anti-inception (the arc-memory lesson)
The injected `<fable-scout>…</fable-scout>` becomes part of the transcript. The `PreCompact`/capture pipeline must **strip `<fable-scout>` blocks before carding/embedding**, or the system tags a memory inside a memory → exponential bloat. (Same fix as the historical `prune_transcript_v3` for `<historical_context>`.)

## 3. Latency & cost guardrails
- Stages 0–1 are local regex → sub-ms; **most turns never call fable.**
- Only deixis/entity-positive turns pay the ~135 ms FTS5 search.
- Hard timeout (~200 ms) on the fable call; on timeout, inject nothing — never delay the turn.
- One scout injection per turn; cooldown so identical threads aren't re-injected on consecutive turns.

## 4. Graduated adoption (teach, then taper)
- **New project / first N sessions:** lower `τ`, push more (even moderate hits) to build the habit and prove value early — the first session is make-or-break.
- **Once the agent reliably self-calls fable** (detectable: it issues `fable_*` calls without a prior scout fire), raise `τ` → quieter. Pushy while teaching, silent once the habit forms.

## 5. Measurement (close the loop)
- Log each fire: entities, injected ids, `τ`.
- Track **conversion** = did the agent subsequently `fable_thread`/`fable_*` an injected id? Precision = used / injected.
- Tune `τ` to hold precision high (target ≥ ~70%). If injections are ignored, they're noise → raise the bar. This makes the gate self-correcting.

## 6. Open questions for implementation
1. Entity specificity needs corpus document-frequency — expose a cheap `fable` lookup (or precompute an IDF/known-entity set the hook can read locally) so Stage 1 stays sub-ms without a round-trip.
2. Resolving the current **work-project** in the hook (for `project` scoping) — reuse the same files-touched derivation `fable_tasks` already does.
3. `τ` starting value — calibrate from the conversion log; the evidence above suggests entity-presence verification matters more than the raw score threshold.
