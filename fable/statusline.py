"""fable statusline — a Claude Code status-line segment showing fable's live state.

Claude Code runs `statusLine.command` on every render with session JSON on stdin
and displays stdout. `fable statusline install` wires this into settings.json
ADDITIVELY: if a status line already exists, fable WRAPS it (runs the original and
appends fable's segment); if none exists, fable's segment stands alone. `uninstall`
restores the original.

The segment shows three things the user asked for:
  1. fable active ● / inactive ○   (active = fable's hooks are wired for this machine)
  2. proxy ON :<port> / proxy off  (from ~/.fable/config.json)
  3. dash :<port>                   (the dashboard port, auto-configured by `serve`)
"""
import json
import os
import re
import shlex
import shutil
import subprocess
import sys

from fable import paths

DEFAULT_PROXY_PORT = 8788
DEFAULT_SERVE_PORT = 8765

# fable brand palette — 24-bit truecolor ANSI (orange #ff5a2f is the fable identity)
C_ORANGE = "\033[38;2;255;90;47m"     # #ff5a2f — primary
C_GREEN = "\033[38;2;47;134;95m"      # #2f865f
C_TEAL = "\033[38;2;21;128;110m"      # #15806e
C_AMBER = "\033[38;2;232;185;74m"     # #e8b94a
C_DIM = "\033[90m"
C_RST = "\033[0m"


def _settings_path():
    return paths.claude_settings_path()


def _settings():
    try:
        with open(_settings_path()) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save_settings(s):
    p = _settings_path()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w") as f:
        json.dump(s, f, indent=2)
    os.replace(tmp, p)


def _fable_active():
    """fable is 'active' for sessions on this machine iff its hooks are wired."""
    return "fable" in json.dumps(_settings().get("hooks") or {})


def segment():
    """Build the fable status segment in fable's brand colors (24-bit truecolor).
    Pure read of config — cheap enough to run on every status-line render."""
    cfg = paths.load_config()
    sep = " %s│%s " % (C_DIM, C_RST)
    fab = ("%sfable ●%s" % (C_ORANGE, C_RST)) if _fable_active() \
        else ("%sfable ○%s" % (C_DIM, C_RST))
    if cfg.get("proxy_on"):
        prx = "%sproxy ON%s %s:%d%s" % (C_GREEN, C_RST, C_AMBER,
                                        cfg.get("proxy_port", DEFAULT_PROXY_PORT), C_RST)
    else:
        prx = "%sproxy off%s" % (C_DIM, C_RST)
    url = "http://localhost:%d" % cfg.get("serve_port", DEFAULT_SERVE_PORT)
    dash = "%sdash %s%s%s" % (C_DIM, C_TEAL, url, C_RST)   # full URL = click/copy
    return fab + sep + prx + sep + dash


def render(stdin_data=""):
    """Print the status line. If a prior status line was wrapped at install time,
    run it first (feeding it the same stdin) and prepend its output — additive."""
    wrapped = paths.load_config().get("statusline_wrapped")
    head = ""
    if wrapped:
        try:
            out = subprocess.run(wrapped, shell=True, input=stdin_data,
                                 capture_output=True, text=True, timeout=5)
            head = (out.stdout or "").rstrip("\n")
        except Exception:
            head = ""
    seg = segment()
    sys.stdout.write((head + "  " + seg) if head else seg)
    return 0


# When the status line is a SCRIPT (the shape `/statusline` builds:
# `sh ~/.claude/statusline-command.sh`), fable APPENDS this marked block — it just
# CALLS `fable statusline segment` (one source of truth), matching the script's own
# `printf "\033…"` idiom. Removable by its markers. A future `/statusline` run can
# add the same one line instead — the segment is a stable command either way.
_SL_BEGIN = "# >>> fable statusline (managed; remove via: fable statusline uninstall) >>>"
_SL_END = "# <<< fable statusline <<<"
def _fable_launcher():
    """How to call fable from a generated script. PREFERS a `fable` on PATH — what
    a normal `pip install` gives — so the block is fully portable. Only when fable
    isn't on PATH (e.g. run straight from the repo) does it fall back to the repo's
    bin/fable wrapper, then `python -m fable`. The path is resolved per-machine at
    install time; the repo itself never hard-codes a machine-specific path."""
    if shutil.which("fable"):
        return "fable"
    import fable as _f
    binwrap = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(_f.__file__))),
        "bin", "fable")
    return binwrap if os.path.exists(binwrap) else ("%s -m fable" % sys.executable)


def _render_cmd():
    return _fable_launcher() + " statusline render"


def _sl_block():
    """The marked block appended to a user's status-line script — calls the resolved
    fable launcher so the segment renders even with no `fable` on PATH."""
    return (_SL_BEGIN + "\n"
            'printf " \\033[2;37m|\\033[0m %s" "$(' + _fable_launcher()
            + ' statusline segment 2>/dev/null)"\n' + _SL_END)


def _script_from_command(cmd):
    """Pull a status-line SCRIPT path out of a command like `sh /…/x.sh`."""
    try:
        toks = shlex.split(cmd or "")
    except ValueError:
        toks = (cmd or "").split()
    for t in toks:
        p = os.path.expanduser(t)
        if p.endswith(".sh") and os.path.exists(p):
            return p
    return None


def _write_text(path, txt):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write(txt)
    os.replace(tmp, path)


def install():
    """Add fable's segment to the status line, ADDITIVELY:
      • status line is a script (your `/statusline` setup) → append a marked block
        that calls `fable statusline segment`, leaving settings.json pointing at it;
      • otherwise → take over statusLine.command and WRAP any prior command."""
    s = _settings()
    existing = s.get("statusLine") if isinstance(s.get("statusLine"), dict) else {}
    cmd = existing.get("command")
    script = _script_from_command(cmd)
    if script:
        txt = open(script).read()
        if _SL_BEGIN not in txt:
            txt = txt.rstrip("\n") + "\n\n" + _sl_block() + "\n"
            _write_text(script, txt)
        return {"installed": True, "mode": "script-append", "script": script}
    wrapped = cmd if (cmd and "statusline render" not in cmd) else None
    s["statusLine"] = {"type": "command", "command": _render_cmd()}
    _save_settings(s)
    paths.save_config({"statusline_wrapped": wrapped})
    return {"installed": True, "mode": "settings-wrap", "wrapped": wrapped}


def uninstall():
    """Remove fable's segment: strip the script block, or restore the wrapped cmd."""
    s = _settings()
    cmd = (s.get("statusLine") or {}).get("command") \
        if isinstance(s.get("statusLine"), dict) else None
    script = _script_from_command(cmd)
    if script and _SL_BEGIN in open(script).read():
        txt = re.sub(re.escape(_SL_BEGIN) + r".*?" + re.escape(_SL_END) + r"\n?",
                     "", open(script).read(), flags=re.S).rstrip("\n") + "\n"
        _write_text(script, txt)
        return {"uninstalled": True, "mode": "script-append", "script": script}
    wrapped = paths.load_config().get("statusline_wrapped")
    if wrapped:
        s["statusLine"] = {"type": "command", "command": wrapped}
    else:
        s.pop("statusLine", None)
    _save_settings(s)
    paths.save_config({"statusline_wrapped": None})
    return {"uninstalled": True, "mode": "settings-wrap", "restored": wrapped}


def cmd_statusline(args):
    if args.action == "render":
        return render(sys.stdin.read() if not sys.stdin.isatty() else "")
    if args.action == "segment":
        sys.stdout.write(segment())               # inline (no newline) for scripts
        return 0
    if args.action == "install":
        print(json.dumps(install()))
        return 0
    if args.action == "uninstall":
        print(json.dumps(uninstall()))
        return 0
    sys.stdout.write(segment() + "\n")            # preview
    return 0
