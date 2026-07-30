"""MCP tool descriptions: the parts that can be checked mechanically.

A tool description is the ONLY thing that decides whether an agent reaches for
the tool at the right moment. The project settled the bar on 2026-06-17
(commit bccd57e): every description carries

    WHEN   the situation or user phrasing that should trigger it
    HOW    the call itself - the parameters, or the sequence
    WHERE  what comes back, and what to chain to next

That bar is a REVIEW standard, not a test - see the note below for why the
attempt to automate it was abandoned. What this file does enforce is the
objective floor underneath it, where every check maps to a defect that has
actually shipped here.
"""
import pytest

from fable import mcp

TOOLS = {t["name"]: t for t in mcp.TOOLS}

MIN_CHARS = 140          # below this a description cannot carry three cues

# WHAT IS *NOT* TESTED HERE, AND WHY
# ----------------------------------
# There is no regex grading WHEN/HOW/WHERE prose. I wrote one, measured it, and
# it flagged 16 of 25 tools - including fable_search, which the 2026-06-17 hand
# audit judged golden. Loosening it until the corpus passed would have been
# fitting the check to the answer, and a check calibrated until it is green
# proves nothing. Three attempts made the reason clear: the cues are real but
# not lexical. fable_files says "Use to DISCOVER what a past session changed
# BEFORE pulling a file's history" - textbook when-and-where, containing neither
# word; fable_search puts its entire HOW in inputSchema, which is correct
# design. Prose quality here is a judgement call and belongs to a reviewer.
#
# So this file enforces only what is mechanically true, and each check below
# maps to a defect that has actually shipped in this repo.


@pytest.mark.parametrize("name", sorted(TOOLS))
def test_description_is_substantial(name):
    """A one-line description loses the tool: the agent never reaches for it.
    fable_block sat at 149 chars until bccd57e and was the one tool the audit
    found genuinely terse."""
    d = TOOLS[name].get("description") or ""
    assert len(d) >= MIN_CHARS, (
        "%s has a %d-char description - too thin to tell an agent when to "
        "reach for it. State WHEN it applies, HOW to call it, and WHERE the "
        "result goes / what to chain next." % (name, len(d)))


@pytest.mark.parametrize("name", sorted(TOOLS))
def test_every_declared_tool_has_a_handler(name):
    """An orphan schema is worse than a missing tool: the agent sees it, calls
    it, and gets 'unknown tool'."""
    import inspect
    src = inspect.getsource(mcp._call_tool)
    assert '"%s"' % name in src, (
        "%s is declared in TOOLS but _call_tool has no branch for it" % name)


def test_required_params_are_explained():
    """A required parameter the agent cannot interpret makes the tool
    unusable even when it picks the right one."""
    thin = []
    for name, t in sorted(TOOLS.items()):
        props = (t.get("inputSchema") or {}).get("properties") or {}
        for req in (t.get("inputSchema") or {}).get("required") or []:
            p = props.get(req) or {}
            # a self-describing name (query, prompt_id, uuid, path) is fine;
            # anything else needs a description
            if not p.get("description") and req not in (
                    "query", "prompt_id", "uuid", "path", "session_id",
                    "fact", "a", "b"):
                thin.append("%s.%s" % (name, req))
    assert not thin, "required params with no description: %s" % thin


def test_fable_mute_states_the_capture_guarantee():
    """The one claim an agent MUST NOT get wrong about mute: muting does not
    lose anything. An agent that believes mute destroys history will refuse a
    legitimate request, or worse, warn the user off it."""
    d = TOOLS["fable_mute"]["description"].lower()
    assert "capture is unaffected" in d
    assert "nothing is lost" in d
    assert "fable_mute(on=false)" in d, (
        "the description must show the lift call - a mute left on silently "
        "costs the user every future recall")
