"""Skills forge — the five handlers that used to live inline in
fable/serve.py, moved here and switched over in the same change:

    GET  /api/skills          GET  /api/skills/brief
    POST /api/skills/detect   POST /api/skills/triage
    POST /api/skills/build

Third feature out of serve.py, after fable/api/files.py and
fable/api/recall.py. serve.py keeps the ROUTE TABLE and imports these
handlers; it no longer owns their implementation. Every function below is a
verbatim copy of its serve.py counterpart — same name, same signature, same
body (see tests/test_api_skills_parity.py, which compares this module against
the pre-extraction serve.py loaded from git).

Boundary — a feature is what it SERVES, not what it imports:
  - These five are the ONLY code in serve.py that touched `fable.skills`.
    Nothing else drove it: no bootstrap warm, no discover-loop tick, no
    dashboard aggregate. So the whole feature moves, and serve.py keeps zero
    knowledge of skills beyond five route registrations.
  - `_SKILL_AUTHOR_PROMPT` is read ONLY inside post_skills_build — verified
    single-owner before the move, the same check that kept _GRAPH_CACHE with
    api_graph — so it moves with the feature instead of being left behind as
    orphaned serve.py state.
  - NOTHING private to serve.py is used here: no `_rows`, no
    `_cache_get`/`_cache_put`, no module-level `fdb`. That is why this
    extraction needed no addition to fable/api/_common.py.
  - This is the first feature to span BOTH route tables (2 GET + 3 POST).
    Neither name is wired via a dict LITERAL — all five are scattered
    `ROUTES[...] = ` / `POST_ROUTES[...] = ` assignments — so serve.py's
    import of them is not order-critical the way fable/api/recall.py's was.

Import note: this module is `fable.api.skills` and it imports `fable.skills`.
Python 3 imports are absolute, so `from fable import skills` inside here
resolves to the top-level module, never to itself — the same shadowing
fable/api/recall.py already lives with (it imports `fable.recall`). The
inline-import style is kept verbatim from the original, which also keeps the
shadowing harmless: the name `skills` is only ever bound inside a function.

`os` is the one module-level import: post_skills_build writes the drafted
SKILL.md to ~/.claude/skills/<slug>/ and reached for serve.py's top-level
`os`. `threading` stays imported inside the two background handlers, exactly
as in the original.
"""
import os


def api_skills(db_path, params):
    """Skill candidates — recurring procedures detected GLOBALLY across the corpus
    (a skill is reusable by any project). list / detect / triage / build."""
    from fable import skills
    status = (params.get("status") or [None])[0]    # parse_qs values are lists
    return {"candidates": skills.list_candidates(db_path, status=status)}


def api_skills_brief(db_path, params):
    from fable import skills
    slug = (params.get("slug") or [""])[0]          # parse_qs values are lists
    return {"slug": slug, "brief": skills.skill_brief(db_path, slug)}


def post_skills_detect(db_path, body):
    """Global detection is a ~90s clustering pass — run it in the background; the
    lens polls /api/skills for the new candidates."""
    import threading
    from fable import skills, logs

    def _run():
        try:
            n = len(skills.detect_candidates(db_path))
            logs.log_event(db_path, "skills", "info", "detect",
                           "%d candidate(s)" % n)
        except Exception as e:
            logs.log_event(db_path, "skills", "error", "detect failed",
                           repr(e)[:160])
    threading.Thread(target=_run, daemon=True).start()
    return {"started": True}


def post_skills_triage(db_path, body):
    from fable import skills
    return skills.set_status(db_path, body.get("slug"), body.get("status"))


_SKILL_AUTHOR_PROMPT = (
    "You are authoring a Claude Code SKILL.md from a fable skill brief built from "
    "REAL session history (verbatim decisions, gotchas, file patterns). Output "
    "ONLY the SKILL.md content — YAML frontmatter (name, description) then "
    "sections: ## When to Use · ## Procedure (numbered, concrete steps) · "
    "## Pitfalls · ## Verification. Ground every line in the brief; never "
    "invent. No preamble and no surrounding code fences.\n\nBRIEF:\n%s\n")


def post_skills_build(db_path, body):
    """Draft a SKILL.md with headless Claude (the claude-cli provider) from the
    candidate's brief, write it to ~/.claude/skills/<slug>/SKILL.md, mark the
    candidate 'drafted'. Background — the lens polls for the flip. It's a DRAFT
    (skill-creator's interactive refinement happens in a real session)."""
    import threading
    from fable import skills, logs
    slug = (body.get("slug") or "").strip()
    provider = body.get("provider") or "claude-cli"

    def _run():
        try:
            brief = skills.skill_brief(db_path, slug)
            if not brief:
                logs.log_event(db_path, "skills", "warn", "build",
                               "no candidate %s" % slug)
                return
            from fable import providers
            md = providers.complete(_SKILL_AUTHOR_PROMPT % brief,
                                    provider=provider, model="sonnet")
            md = (md or "").strip()
            if md.startswith("```"):                       # strip stray fences
                md = md.split("\n", 1)[-1]
                if md.rstrip().endswith("```"):
                    md = md.rstrip()[:-3]
            md = md.strip()
            if not md:
                logs.log_event(db_path, "skills", "error", "build",
                               "empty draft for %s" % slug)
                return
            dest = os.path.join(os.path.expanduser("~/.claude/skills"), slug,
                                "SKILL.md")
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with open(dest, "w", encoding="utf-8") as f:
                f.write(md)
            skills.set_status(db_path, slug, "drafted")
            logs.log_event(db_path, "skills", "info", "build",
                           "drafted %s → %s" % (slug, dest))
        except Exception as e:
            logs.log_event(db_path, "skills", "error", "build failed",
                           repr(e)[:200])
    threading.Thread(target=_run, daemon=True).start()
    return {"started": True, "slug": slug}
