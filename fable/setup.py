"""fable setup — one-time onboarding: pick the ~/.fable home + vault location,
optionally migrate an existing index db and register legacy backup folders.

Everything fable owns lives under one directory (default ~/.fable):
    fable.db · vault/ · checkpoints/ · config.json · .env

Out of the box this needs no input (sensible defaults). The dashboard's
first-run and `fable setup` both write the same ~/.fable/config.json.
"""
import json
import os
import re
import shutil

from fable import paths


def _settings_path():
    return paths.claude_settings_path()


def repair_hooks() -> dict:
    """Strip stale `--db <path>` flags from fable's Claude Code hook commands
    so they fall back to the resolved default db (~/.fable/fable.db).

    A db migration moves the file but can't touch settings.json; without this,
    every hook keeps indexing into a recreated stub at the old path. Idempotent
    and best-effort — never raises if settings.json is absent or unparseable."""
    path = _settings_path()
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {"settings": path, "repaired": 0, "skipped": "no settings.json"}
    fixed = 0
    for groups in (data.get("hooks") or {}).values():
        for g in groups:
            for h in g.get("hooks", []):
                cmd = h.get("command", "")
                if "fable" in cmd and "--db" in cmd:
                    new = re.sub(r"\s+--db\s+\S+", "", cmd)
                    if new != cmd:
                        h["command"] = new
                        fixed += 1
    if fixed:
        shutil.copy2(path, path + ".bak-fable")
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, path)
    return {"settings": path, "repaired": fixed}


def run_setup(vault=None, legacy_roots=None, migrate_db=None,
              move_env=None) -> dict:
    home = paths.ensure_home()
    vault = os.path.abspath(os.path.expanduser(vault)) if vault else paths.vault_dir()
    os.makedirs(vault, exist_ok=True)
    os.makedirs(paths.checkpoints_dir(), exist_ok=True)

    cfg = {"vault": vault}
    if legacy_roots:
        cfg["backup_roots"] = [os.path.abspath(os.path.expanduser(r))
                               for r in legacy_roots
                               if os.path.isdir(os.path.expanduser(r))]

    moved_db = None
    if migrate_db:
        src = os.path.abspath(os.path.expanduser(migrate_db))
        dest = paths.default_db()
        if os.path.exists(src) and os.path.abspath(src) != os.path.abspath(dest):
            # move the db plus its WAL/SHM sidecars together
            for ext in ("", "-wal", "-shm"):
                if os.path.exists(src + ext):
                    shutil.move(src + ext, dest + ext)
            moved_db = dest

    moved_env = None
    if move_env:
        src = os.path.abspath(os.path.expanduser(move_env))
        dest = os.path.join(home, ".env")
        if os.path.exists(src) and os.path.abspath(src) != os.path.abspath(dest):
            shutil.copy2(src, dest)
            os.chmod(dest, 0o600)
            moved_env = dest

    paths.save_config(cfg)
    # if we relocated the db, the Claude Code hooks may still pin the old path
    hooks = repair_hooks() if moved_db else {"repaired": 0}
    return {"home": home, "vault": vault, "db": paths.default_db(),
            "checkpoints": paths.checkpoints_dir(),
            "config": paths.config_path(),
            "backup_roots": paths.backup_roots(),
            "migrated_db": moved_db, "migrated_env": moved_env,
            "hooks_repaired": hooks["repaired"]}


def cmd_setup(args) -> int:
    info = run_setup(vault=args.vault, legacy_roots=args.legacy_roots,
                     migrate_db=args.migrate_db, move_env=args.move_env)
    print(json.dumps(info, indent=2))
    return 0


# fable's Claude Code hooks: event -> per-event options (matcher / timeout).
# Same set the dashboard reports as "hook_installed".
HOOK_EVENTS = {
    "SessionStart": {"timeout": 30},
    "UserPromptSubmit": {},
    "Stop": {},
    "SubagentStop": {},
    "PreCompact": {"timeout": 120},
    # mcp__fable__.* is REQUIRED, not cosmetic: without it Claude Code never
    # fires PreToolUse for fable's own MCP tools, so the mute deny in
    # hook.run_hook is unreachable and a muted session can still call
    # fable_search. Measured live before this was added: the session marker was
    # on disk, injection was silent, and fable_search returned full results.
    "PreToolUse": {"matcher": "Bash|Edit|Write|MultiEdit|NotebookEdit|Task"
                              "|WebFetch|WebSearch|mcp__fable__.*",
                   "timeout": 20},
    "PostToolUse": {"matcher": "Bash|Edit|Write|MultiEdit|NotebookEdit|Read"
                               "|TaskCreate|TaskUpdate"},
}


def install_hooks(command="fable hook") -> dict:
    """Idempotently register fable's hooks in Claude Code settings.json.
    Skips any event that already has a fable hook. Best-effort, never raises."""
    path = _settings_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    hooks = data.setdefault("hooks", {})
    installed = 0
    repaired = 0
    for event, opts in HOOK_EVENTS.items():
        groups = hooks.setdefault(event, [])
        ours = [g for g in groups
                if any("fable" in hk.get("command", "")
                       for hk in g.get("hooks", []))]
        if ours:
            # Already wired, but an EXISTING install keeps whatever matcher it
            # was created with. That is how the mute hole survived: the deny
            # branch shipped while every installed settings.json still had the
            # old matcher, so the hook was never invoked for mcp__fable__*.
            # The matcher on OUR group is ours to own, so bring it up to date.
            want = opts.get("matcher")
            for g in ours:
                if want and g.get("matcher") != want:
                    g["matcher"] = want
                    repaired += 1
            continue
        entry = {"type": "command", "command": command}
        if opts.get("timeout"):
            entry["timeout"] = opts["timeout"]
        group = {"hooks": [entry]}
        if opts.get("matcher"):
            group["matcher"] = opts["matcher"]
        groups.append(group)
        installed += 1
    if installed or repaired:
        if os.path.exists(path):
            shutil.copy2(path, path + ".bak-fable")
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, path)
    return {"installed": installed, "repaired": repaired, "settings": path}


def register_mcp() -> str:
    """Register the fable MCP server with Claude Code (user scope). Best-effort."""
    import subprocess
    try:
        r = subprocess.run(
            ["claude", "mcp", "add", "--scope", "user", "fable", "--",
             "fable", "mcp"],
            capture_output=True, text=True, timeout=30)
        if r.returncode == 0:
            return "registered (user scope)"
        msg = ((r.stderr or "") + (r.stdout or "")).strip().lower()
        if "already" in msg:
            return "already registered"
        return "run manually: claude mcp add fable -- fable mcp"
    except FileNotFoundError:
        return "claude CLI not found — run: claude mcp add fable -- fable mcp"
    except Exception as e:  # pragma: no cover
        return "skipped (%s)" % str(e)[:60]


def uninstall_hooks() -> dict:
    """Reverse install_hooks: drop any hook group whose command mentions fable and
    prune events left empty. Best-effort, never raises."""
    path = _settings_path()
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {"removed": 0, "settings": path}
    hooks = data.get("hooks") or {}
    removed = 0
    for event in list(hooks.keys()):
        kept = []
        for g in hooks[event]:
            if any("fable" in hk.get("command", "") for hk in g.get("hooks", [])):
                removed += 1
            else:
                kept.append(g)
        if kept:
            hooks[event] = kept
        else:
            del hooks[event]
    if not hooks:
        data.pop("hooks", None)
    if removed:
        if os.path.exists(path):
            shutil.copy2(path, path + ".bak-fable")
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, path)
    return {"removed": removed, "settings": path}


def unregister_mcp() -> str:
    """Remove the fable MCP server from Claude Code (user scope). Best-effort."""
    import subprocess
    try:
        r = subprocess.run(["claude", "mcp", "remove", "--scope", "user", "fable"],
                           capture_output=True, text=True, timeout=30)
        if r.returncode == 0:
            return "removed (user scope)"
        msg = ((r.stderr or "") + (r.stdout or "")).strip().lower()
        if "not found" in msg or "no mcp" in msg or "does not" in msg:
            return "not registered"
        return "run manually: claude mcp remove fable"
    except FileNotFoundError:
        return "claude CLI not found — run: claude mcp remove fable"
    except Exception as e:  # pragma: no cover
        return "skipped (%s)" % str(e)[:60]


def cmd_install(args) -> int:
    """One-command onboarding: ~/.fable home + MCP registration + Claude Code
    hooks + an initial transcript scan."""
    import subprocess
    import sys
    print("⊹ fable install")
    info = run_setup()
    print("  home    ", info["home"])
    print("  vault   ", info["vault"])
    print("  db      ", info["db"])
    print("  mcp     ", register_mcp())
    hk = install_hooks(command=args.hook_command)
    print("  hooks   ", "%d newly wired -> %s" % (hk["installed"], hk["settings"]))
    try:                                   # auto-wire the status line, additively
        from fable import statusline
        sl = statusline.install()
        where = ("appended to %s" % sl["script"]) if sl.get("mode") == "script-append" \
            else "wired settings.json statusLine"
        print("  status  ", "fable/proxy/dashboard segment — " + where)
    except Exception as e:
        print("  status   skipped (%s) — run `fable statusline install` later"
              % str(e)[:60])
    if not args.no_index:
        print("  index    scanning Claude Code transcripts "
              "(first run can take a minute)…")
        try:
            subprocess.run([sys.executable, "-m", "fable", "discover"],
                           check=False)
        except Exception as e:
            print("  index    skipped (%s) — run `fable discover` later"
                  % str(e)[:80])
    print("\n✅ fable is set up. Launch the dashboard:  fable serve")
    return 0


def cmd_uninstall(args) -> int:
    """Remove fable's Claude Code footprint, restoring the ORIGINAL state: proxy
    off (settings.json env restored), status line, hooks, and the MCP server. The
    ~/.fable data home is KEPT unless --purge is given."""
    import shutil as _sh
    print("⊹ fable uninstall")
    try:                                   # 1. proxy OFF first — restores the
        from fable import proxy            #    settings.json base URL + stops daemon
        proxy.apply(False)
        print("  proxy    off — settings.json base URL restored, daemon stopped")
    except Exception as e:
        print("  proxy    skipped (%s)" % str(e)[:60])
    try:                                   # 2. status line — strip block / restore
        from fable import statusline
        r = statusline.uninstall()
        print("  status   removed (%s)" % r.get("mode", "—"))
    except Exception as e:
        print("  status   skipped (%s)" % str(e)[:60])
    uh = uninstall_hooks()                  # 3. hooks
    print("  hooks    %d removed -> %s" % (uh["removed"], uh["settings"]))
    print("  mcp     ", unregister_mcp())   # 4. MCP server
    if getattr(args, "purge", False):       # 5. data home (opt-in)
        home = paths.home()
        try:
            _sh.rmtree(home)
            print("  data     PURGED %s" % home)
        except Exception as e:
            print("  data     purge failed (%s)" % str(e)[:60])
    else:
        print("  data     kept at %s (use --purge to delete the index + vault)"
              % paths.home())
    print("\n✅ fable removed. Claude Code settings.json is back to original.")
    return 0
