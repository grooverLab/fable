"""Session mute - run a session (or a sub-agent) with fable's memory silenced.

WHAT MUTE DOES
    Silences fable's OUTPUT into a session:
      · the UserPromptSubmit injections (scout teaser, externalise note,
        protocol primer)
      · the SessionStart injections (facts, standing rules, open tasks, the
        recall-is-available note, compaction recovery)
      · the Stop protocol gate and the compaction-read gate - a muted session is
        never blocked
      · fable's own MCP recall tools, refused at the PreToolUse hook

WHAT MUTE NEVER DOES
    It does not touch INPUT. Tail-indexing, sub-agent capture, fat-sync and the
    vault all keep running, so a muted session is preserved exactly like any
    other and is fully searchable afterwards.

    That asymmetry IS the feature. It is what lets you run a genuine no-context
    session - an unbiased evaluation, a clean-room reproduction, a sub-agent that
    must not inherit your conclusions - without paying for it in lost history.

TWO KEYS, because they answer different questions
    FABLE_MUTE=1 (env)   process-tree wide, set at launch. Inherited by
                         sub-agents and by the MCP server, which is the only
                         thing that reaches a sub-agent (Claude Code gives a
                         sub-agent its PARENT's session_id, so a per-session
                         flag cannot single one out).
                           FABLE_MUTE=1 claude
    marker file          per-session, toggleable mid-flight from the CLI, the
                         dashboard, or by hand. `~/.fable/mute/<session_id>`,
                         or `~/.fable/mute/ALL` for every session.

WHY FILES AND NOT THE meta TABLE
    is_muted() is consulted on EVERY PreToolUse fire - the hottest hook path
    there is. A SQLite read there contends with serve's background write lock;
    that contention is what made a telemetry INSERT take 8.30s and drove the
    write spool. os.path.exists cannot block on another process, so mute stays
    free even while the carder holds the lock.
"""
import os

_TRUE = ("1", "on", "true", "yes", "y")
GLOBAL = "ALL"        # marker filename that mutes every session


def mute_dir():
    from fable.paths import home
    return os.path.join(home(), "mute")


def env_muted():
    """Launch-time mute. The only key a sub-agent or the MCP server can see."""
    return os.environ.get("FABLE_MUTE", "").strip().lower() in _TRUE


def _marker(session):
    return os.path.join(mute_dir(), _safe(session))


def _safe(session):
    """Session ids are uuids, but never trust one into a path join."""
    s = os.path.basename((session or "").strip()) or "unknown"
    return "".join(c for c in s if c.isalnum() or c in "-_.")[:120] or "unknown"


def reason(session=None):
    """Why this session is muted: 'env' | 'global' | 'session' | None. The
    distinction matters in the UI - an env mute cannot be cleared by a toggle,
    only by relaunching without FABLE_MUTE."""
    if env_muted():
        return "env"
    try:
        if os.path.exists(os.path.join(mute_dir(), GLOBAL)):
            return "global"
        if session and os.path.exists(_marker(session)):
            return "session"
    except OSError:
        pass
    return None


def is_muted(session=None):
    return reason(session) is not None


def set_muted(session, on):
    """Create or remove a marker. session None / '*' / 'ALL' means every
    session. Returns the new status so a caller can render it directly."""
    target = GLOBAL if session in (None, "", "*", GLOBAL) else _safe(session)
    path = os.path.join(mute_dir(), target)
    if on:
        os.makedirs(mute_dir(), exist_ok=True)
        with open(path, "w") as f:                     # content is documentation
            f.write("fable recall muted for %s\n" % target)
    else:
        try:
            os.remove(path)
        except OSError:
            pass
    return status(None if target == GLOBAL else target)


def list_muted():
    """Muted session ids (the global marker excluded)."""
    try:
        return sorted(n for n in os.listdir(mute_dir()) if n != GLOBAL)
    except OSError:
        return []


def status(session=None):
    return {"muted": is_muted(session), "reason": reason(session),
            "env": env_muted(),
            "global": os.path.exists(os.path.join(mute_dir(), GLOBAL)),
            "sessions": list_muted(), "session": session}


# Deliberately does NOT explain how to lift the mute. The audience for this
# message is the muted agent - including a sub-agent spawned specifically to
# work without prior context - and an instruction like "run `fable mute off`"
# reads to it as a repair step, which would undo the isolation it was created
# for. Lifting is the operator's call, from the CLI, the dashboard, or the
# orchestrating agent's own fable_mute (exempt from this refusal).
DENY = (
    "fable recall is MUTED - memory tools are unavailable by design. This work "
    "is meant to run without prior context (an unbiased evaluation, a "
    "clean-room reproduction, a second opinion that must not be anchored), so "
    "reason from what is in front of you and do not try to reach around it. "
    "Nothing is being lost: capture is unaffected and this session is still "
    "recorded verbatim, searchable once the mute is lifted.")


def cmd_mute(args):
    """`fable mute [on|off|status] [--session ID]`.

    BRIDGES to the fable_mute MCP handler rather than calling set_muted/status
    directly - the same one-implementation-two-front-doors rule the other
    query commands follow (see cli._mcp_cli), so the CLI and the agent's tool
    can never drift apart in behaviour or output shape."""
    from fable.mcp import _call_tool
    a = {}
    action = getattr(args, "action", "status")
    if action in ("on", "off"):
        a["on"] = action == "on"
    if getattr(args, "session", None):
        a["session_id"] = args.session
    print(_call_tool(getattr(args, "db", None), "fable_mute", a))
    return 0
