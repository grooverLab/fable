"""fable mcp — Model Context Protocol server (stdio, stdlib only).

Exposes the recall engine as native tools to any MCP client (Claude Code,
or any agent framework):
  fable_search   — ranked threads for a query (+facets/filters)
  fable_thread   — budgeted high-fidelity render of one thread
  fable_block    — one record, byte-identical
  fable_context  — auto-assembled multi-thread context pack

Register in Claude Code:
  claude mcp add fable -- python3 -m fable mcp --db /path/to/fable.db
"""
import json
import sys

# Push tools (decisions/failures) surface mined claims unprompted, so they need
# a STRICTER floor than pull-search: a falsely-surfaced "lesson"/"decision"
# actively misleads. Empirically, garbage queries top out ~50 while real ones
# sit at 68-83, so 55 cleanly silences junk.
_PUSH_FLOOR = 55

TOOLS = [
    {
        "name": "fable_search",
        "description": (
            "RECALL EARLIER CONVERSATION. Use this WHENEVER you need context "
            "that may be outside your window — after a compaction, deep in a "
            "long session, or to recall a past decision / discussion across "
            "ANY session. PREFER IT over guessing or trusting a compaction "
            "summary (the summary is lossy; this is the exact archive). "
            "Returns ranked threads with ids, turn/token counts, card titles, "
            "decisions and outcomes; then call fable_thread to read one verbatim. "
            "To trace WHEN a file changed, use fable_files → fable_file_history."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "operative": {"type": "string", "description":
                              "action-verb facet, e.g. decide, fix"},
                "target": {"type": "string", "description":
                           "file/crate/identifier facet"},
                "project": {"type": "string"},
                "kind": {"type": "string", "enum": ["main", "subagent"]},
                "tag": {"type": "string", "description":
                        "taxonomy filter 'family:value' (e.g. 'topic:auth', "
                        "'decision:architecture', 'technology:rust'); a bare "
                        "value matches any family. DISCOVER valid tags first "
                        "via fable_tags."},
                "sort": {"type": "string",
                         "enum": ["relevance", "turns", "tokens", "recent"]},
                "since": {"type": "string", "description":
                          "only threads active on/after this date or ISO "
                          "timestamp (YYYY-MM-DD or full ISO)"},
                "until": {"type": "string", "description":
                          "only threads active on/before this date or ISO "
                          "timestamp; a bare date is inclusive of that day"},
                "limit": {"type": "integer", "default": 25, "description":
                          "max results (default 25; raise it freely — there is "
                          "no hard cap, fetch as many as you need). Current-"
                          "project threads are ranked first, global below."},
                "offset": {"type": "integer", "default": 0,
                           "description": "skip first N results (pagination)"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "fable_timeline",
        "description": (
            "BROWSE PAST WORK BY TIME — answer 'what was I working on "
            "around <date>' / 'last week' / 'on June 14' with NO search query. "
            "Returns the threads active in a date window, newest-first, each "
            "with project, card title, type, outcome and tags — then open one "
            "verbatim with fable_thread. Use when the user anchors on WHEN "
            "rather than WHAT. Pass since/until as a date (YYYY-MM-DD) or full "
            "ISO timestamp; a bare `until` date includes that whole day."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "since": {"type": "string", "description":
                          "window start — date or ISO timestamp"},
                "until": {"type": "string", "description":
                          "window end — date (inclusive of the day) or ISO"},
                "project": {"type": "string", "description":
                            "scope to a project (substring match)"},
                "limit": {"type": "integer", "default": 50},
                "offset": {"type": "integer", "default": 0,
                           "description": "skip first N (pagination)"},
            },
        },
    },
    {
        "name": "fable_thread",
        "description": (
            "Read one conversation thread VERBATIM (user → assistant → tool "
            "turns, in order) under a token budget — the exact past turns, not "
            "a paraphrase. Use after fable_search (or with a known prompt_id) "
            "to recover precise detail a summary would have lost. Bulky tool "
            "results are elided with block pointers (fetch via fable_block)."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt_id": {"type": "string"},
                "budget": {"type": "integer", "default": 8000},
                "raw": {"type": "boolean", "default": False},
            },
            "required": ["prompt_id"],
        },
    },
    {
        "name": "fable_block",
        "description": ("One transcript record by uuid, byte-identical — the "
                        "exact original bytes. WHEN: fable_thread elides a bulky "
                        "tool_result/turn as '… [truncated — fable block "
                        "<uuid>]' — pass that uuid here to fetch the full "
                        "original. It's the tail of the recall drill-down: "
                        "fable_search → fable_thread → fable_block."),
        "inputSchema": {
            "type": "object",
            "properties": {"uuid": {"type": "string"}},
            "required": ["uuid"],
        },
    },
    {
        "name": "fable_prune",
        "description": ("Slim a session transcript NOW (tool noise, "
                        "images, bloat) with a vault backup sealed first — "
                        "nothing is lost, everything stays recallable. Use "
                        "when the user asks to prune/slim a session or "
                        "complains about context size. After pruning the "
                        "CURRENT session, tell the user to /exit and run "
                        "the returned resume command to load the slim "
                        "version."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string", "description":
                               "session to prune (the current session's id "
                               "works — the rewrite is atomic and "
                               "append-safe)"},
                "strip_images": {"type": "boolean", "default": True},
            },
            "required": ["session_id"],
        },
    },
    {
        "name": "fable_remember",
        "description": ("Store a durable fact the user wants remembered "
                        "across all future sessions (auto-injected at "
                        "session start). Use when the user says 'remember "
                        "that...' or states a lasting preference/decision."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "fact": {"type": "string"},
                "project": {"type": "string", "description":
                            "scope to a project (omit for global)"},
            },
            "required": ["fact"],
        },
    },
    {
        "name": "fable_context",
        "description": (
            "Use when you're ABOUT TO START a task that needs prior context and "
            "want it assembled ready-to-paste — ONE call instead of fable_search "
            "+ several fable_thread opens. (fable_search ranks threads for YOU to "
            "read and pick; fable_context auto-assembles the pack for you.) "
            "Searches the archive, picks the strongest threads, splits the budget "
            "across them, returns one sentinel-wrapped block."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "budget": {"type": "integer", "default": 12000},
                "max_threads": {"type": "integer", "default": 5},
                "project": {"type": "string"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "fable_recall",
        "description": (
            "Use DEEP IN A LONG SESSION when the start-of-session fact injection "
            "has scrolled out of context, or to re-check a stored preference / "
            "constraint before assuming. Reads the durable facts the user saved "
            "via /remember — lasting preferences, decisions and constraints. "
            "Optionally scope to a project."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "description":
                            "scope to a project (omit for all/global)"},
            },
        },
    },
    {
        "name": "fable_files",
        "description": (
            "List the files Claude has edited — across the whole archive, or "
            "within one session — with edit/write counts and last-touched "
            "time. Use to DISCOVER what a past session changed before pulling "
            "a file's history. Filter by a path substring or a session id."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description":
                          "path substring filter, e.g. serve.py"},
                "session_id": {"type": "string", "description":
                               "limit to one session's files"},
                "limit": {"type": "integer", "default": 40},
            },
        },
    },
    {
        "name": "fable_file_history",
        "description": (
            "EVERY version of a file Claude ever edited, reconstructed from "
            "the transcript — each version's index, timestamp, tool, session "
            "and fidelity (exact replay vs rebuilt-backward). Use to see how a "
            "file evolved, or to find the two version indices to diff. Pass a "
            "file path (or a distinctive substring of it)."),
        "inputSchema": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
    },
    {
        "name": "fable_file_diff",
        "description": (
            "Unified diff of a file between two reconstructed versions — what "
            "EXACTLY changed. ALWAYS run this on a file before you edit or reason "
            "about it: the USER may have changed it since you last saw it (fable "
            "sweeps those edits in), so never assume a file is as you left it. "
            "Omit a and b to get the LATEST change in ONE call (most recent edit "
            "vs the one before); or pass version indices from fable_file_history "
            "for an older range."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "a": {"type": "integer", "description":
                      "before version index (omit → second-latest)"},
                "b": {"type": "integer", "description":
                      "after version index (omit → latest)"},
            },
            "required": ["path"],
        },
    },
    {
        "name": "fable_tags",
        "description": (
            "DISCOVER the taxonomy tags fable assigns to threads, for precise "
            "tag-filtered recall. Call with NO args to list the tag FAMILIES "
            "(domain, activity, topic, technology, pattern, intent, outcome, "
            "decision…) with counts; call with family='<one>' to list THAT "
            "family's values. Then pass tag='family:value' to fable_search to "
            "scope recall to exactly that kind of work — progressive "
            "disclosure, so you never need the whole taxonomy up front."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "family": {"type": "string", "description":
                           "omit to list families; pass one (e.g. 'topic') "
                           "to list its tag values"},
            },
        },
    },
    {
        "name": "fable_tasks",
        "description": (
            "READ THE USER'S BACKLOG — the durable task ledger mined from every "
            "session's Task tool calls + inline checkbox todos. Use when the user "
            "asks what's pending / open / left to do, to pick the next task, or to "
            "check whether something is already tracked before adding it. Tasks "
            "carry their TRUE work-project (derived from the files a session "
            "touched, not its cwd), so a project filter is meaningful even for "
            "cross-project sessions. Returns a per-work-project summary + the "
            "matching tasks (id, subject, status, source, project, and a "
            "prompt_id for provenance via fable_thread). Read-only."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "description":
                            "filter to one work-project (substring match)"},
                "status": {"type": "string",
                           "enum": ["open", "completed", "all"],
                           "description":
                           "default 'open' (raised but never completed)"},
                "source": {"type": "string",
                           "enum": ["task", "inline", "idea", "feature"],
                           "description": "filter by where the task came from"},
                "limit": {"type": "integer", "default": 30},
                "offset": {"type": "integer", "default": 0,
                           "description": "skip first N (pagination)"},
            },
        },
    },
    {
        "name": "fable_skills",
        "description": (
            "TURN REPEATED WORK INTO A REUSABLE SKILL — the recurring procedures "
            "fable mines from your whole history, each a cluster of >=3 threads "
            "across >=2 sessions that touched a consistent file-set (e.g. auditing "
            "a tree-sitter extractor, scaffolding a SLED crate, a release dance), "
            "packaged for the /skill-creator skill. USE WHEN the user asks to make "
            "/ extract / save / capture a skill, says 'we keep doing X' or "
            "'remember how we do this', or is about to reinvent a procedure they "
            "have clearly run before — reach for it proactively rather than "
            "re-deriving a workflow from scratch. Skills are GLOBAL — reusable by "
            "ANY project, not just the current one. action='list' (default) returns "
            "each candidate WITH THE SOURCE SIGNAL needed to judge it without "
            "opening a transcript — its project(s), the representative thread's "
            "real files, outcome, and recency — so you can tell a proven procedure "
            "from one that merely recurred inside an unfinished experiment. "
            "action='brief' <slug> returns the diff-grounded brief (When / "
            "Procedure / Pitfalls / Verification + VERBATIM fable_thread evidence "
            "pointers) to hand to /skill-creator, which authors the SKILL.md — "
            "fable sources the ground truth, skill-creator authors. Read-only; "
            "detect / approve / reject live on the `fable skills` CLI and the "
            "dashboard."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": ["list", "brief"],
                           "description": "list candidates, or brief one by slug"},
                "slug": {"type": "string",
                         "description": "candidate slug (required for action=brief)"},
                "status": {"type": "string", "description":
                           "filter list (candidate/approved/drafted/rejected)"},
            },
        },
    },
    {
        "name": "fable_decisions",
        "description": (
            "WHY DID WE DECIDE X? — pull just the decision statements (the "
            "verbatim 'chose X over Y because Z' lines) from past threads "
            "matching a query, WITHOUT opening each thread. Use when the user "
            "asks why something was done a certain way, what approach was "
            "picked, or what was ruled out. Each decision carries its thread "
            "(prompt_id), title, project and date for provenance via "
            "fable_thread."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "project": {"type": "string"},
                "since": {"type": "string", "description":
                          "only decisions from threads on/after this date/ISO"},
                "until": {"type": "string", "description":
                          "only decisions from threads on/before this date/ISO"},
                "limit": {"type": "integer", "default": 40, "description":
                          "threads to scan (each may yield several decisions)"},
                "offset": {"type": "integer", "default": 0,
                           "description": "skip first N decisions (pagination)"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "fable_overview",
        "description": (
            "ORIENT FIRST — the cold-start map of the whole archive. Call at "
            "the START of a task when you don't yet know which project or "
            "thread holds what you need, instead of guessing with several "
            "searches. Returns, per work-project: thread count, open tasks, "
            "activity span, top technologies + topics, and recent card titles; "
            "plus global totals and date span. Pass `project` to drill into "
            "one."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "description":
                            "scope to one work-project (substring match)"},
            },
        },
    },
    {
        "name": "fable_failures",
        "description": (
            "WHAT DID I ALREADY TRY THAT FAILED? — the dead-end mirror of "
            "fable_decisions. Pulls 'tried X, it didn't work because Y' across "
            "past threads: gotchas, lessons, and blocked/failed outcomes. Use "
            "before re-attempting a bug or approach, so you don't repeat a "
            "known failure. Each item carries its kind (gotcha/lesson/"
            "blocked_outcome), prompt_id, and relevance score."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "project": {"type": "string"},
                "since": {"type": "string"},
                "until": {"type": "string"},
                "limit": {"type": "integer", "default": 40, "description":
                          "threads to scan"},
                "offset": {"type": "integer", "default": 0},
            },
            "required": ["query"],
        },
    },
    {
        "name": "fable_similar",
        "description": (
            "MORE LIKE THIS — given one thread's prompt_id, return its nearest "
            "neighbours by meaning (card-embedding cosine). Use to expand from a "
            "good hit without guessing new search terms — e.g. after fable_search "
            "lands one strong thread, pull related ones. Returns prompt_id + "
            "similarity + card title/type/outcome."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt_id": {"type": "string"},
                "limit": {"type": "integer", "default": 8},
            },
            "required": ["prompt_id"],
        },
    },
    {
        "name": "fable_resume",
        "description": (
            "WHERE DID I LEAVE OFF? — call when reopening a project cold, or "
            "when the user says 'continue' / 'pick up where we left off'. "
            "Returns the project's last-active time, the most recent threads "
            "(what you were doing), the last decisions made, unresolved open "
            "questions, top open tasks, and a suggested next step — one-call "
            "orientation for resuming. Omit `project` for the most-recently-"
            "active one."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "project": {"type": "string", "description":
                            "project to resume (substring match); omit for "
                            "most-recently-active"},
            },
        },
    },
    {
        "name": "fable_blast_radius",
        "description": (
            "BEFORE EDITING A FILE — the past work that already touched it, so "
            "you don't relitigate a settled choice or repeat a known trap. WHEN: "
            "you're about to Edit/Write a file or planning a change to one — "
            "check here first. HOW: pass a file path (loose match — 'cards.py', "
            "'fable/cards.py', or absolute). RETURNS: the threads that edited it "
            "(most recent first) with their decisions / gotchas / lessons, plus "
            "files that co-change with it (likely need updating too). DRILL IN: "
            "fable_thread(prompt_id) for a thread's full context, or "
            "fable_provenance(file) for just the decision lineage. (Also "
            "auto-fires on Edit/Write via a hook; call it explicitly when "
            "planning.)"),
        "inputSchema": {
            "type": "object",
            "properties": {
                "file": {"type": "string", "description":
                         "file path to look up (loose match)"},
                "limit": {"type": "integer", "default": 8},
            },
            "required": ["file"],
        },
    },
    {
        "name": "fable_provenance",
        "description": (
            "WHY IS THIS FILE LIKE THIS — the decisions that shaped a file, "
            "newest first, each 'chose X over Y because Z' with the thread + "
            "date it was decided. WHEN: before changing an established choice, "
            "or when you/the user ask why a file or design is the way it is. "
            "HOW: pass a file path (loose match). RETURNS: a ranked decision "
            "list with prompt_ids — fable_thread(prompt_id) for the full "
            "reasoning, or fable_blast_radius(file) for the wider picture "
            "(gotchas + co-changed files)."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "file": {"type": "string", "description":
                         "file path to explain (loose match - a bare basename "
                         "or a path suffix both work)"},
                "limit": {"type": "integer", "default": 12},
            },
            "required": ["file"],
        },
    },
    {
        "name": "fable_neighbors",
        "description": (
            "WHAT RELATES TO X — nodes connected to a file, entity, decision, "
            "thread, rule, or project in fable's memory graph. WHEN: you want the "
            "context around something — what touched a file, what a decision "
            "connects to, what a concept spans. HOW: pass a loose ref (file path, "
            "entity/concept name, or a thread prompt_id); hops=2 widens to the "
            "next ring. RETURNS: typed, ranked neighbors with the relation + "
            "level. Drill in with fable_thread(ref) or fable_blast_radius(file)."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "node": {"type": "string", "description":
                         "loose ref: file path, entity/concept, or prompt_id"},
                "hops": {"type": "integer", "default": 1},
                "limit": {"type": "integer", "default": 20},
            },
            "required": ["node"],
        },
    },
    {
        "name": "fable_path",
        "description": (
            "HOW DOES A RELATE TO B — the shortest connection between two things "
            "in the memory graph (a file and a decision, two concepts, a rule and "
            "a file). WHEN: you suspect two things are linked and want the chain. "
            "HOW: pass two loose refs (a, b). RETURNS: the node chain (or a "
            "no-connection note); fable_thread any thread node in it for detail."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "a": {"type": "string"},
                "b": {"type": "string"},
            },
            "required": ["a", "b"],
        },
    },
    {
        "name": "fable_attest",
        "description": (
            "CLEAR THE COMPACTION-READ GATE — after a compaction fable BLOCKS "
            "your edits until you have actually read this session's recovery "
            "threads. WHEN: a tool call was denied with a 'COMPACTION-READ GATE' "
            "message listing thread UUIDs. HOW: for EACH listed uuid, first "
            "fable_thread(uuid) to read it, THEN call this with that uuid and a "
            "one-line summary of what the thread DECIDED — naming its real "
            "entities/decisions. A generic, empty, or mismatched summary is "
            "REJECTED (it's validated against the thread's actual content). "
            "RETURNS ok + which threads still remain. Once all are attested, "
            "your edits go through."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "uuid": {"type": "string", "description":
                         "the recovery thread's prompt_id (from the gate message)"},
                "summary": {"type": "string", "description":
                            "one line: what this thread decided / did, naming its "
                            "specific entities — validated against the thread"},
            },
            "required": ["uuid", "summary"],
        },
    },
    {
        "name": "fable_mute",
        "description": (
            "\"RUN THIS WITHOUT MEMORY\" / \"GIVE ME AN UNBIASED SECOND "
            "OPINION.\" Silences fable so this session, or a fleet of "
            "sub-agents, works with NO prior context. WHEN: the user asks for a "
            "cold, clean-room, no-context, unbiased or fresh-eyes run (\"don't "
            "use fable\", \"forget what we decided\", \"audit this like you've "
            "never seen it\"), OR you are about to spawn sub-agents whose "
            "verdict must not be anchored to yours. Do NOT mute on your own "
            "initiative for ordinary work - it silences the user's memory, so "
            "it needs their instruction or a cold sub-agent run you can "
            "justify. HOW: fable_mute(on=true), do the cold work or spawn the "
            "agents, then ALWAYS fable_mute(on=false) - a mute left on quietly "
            "costs the user every future recall. Call with no arguments to read "
            "the state before deciding. RETURNS {muted, reason: env|global|"
            "session, env, global, sessions[]}. WHERE it sits: while muted, "
            "every other fable_* tool refuses (this one stays callable so you "
            "can always lift it) and hook-injected memory stops; CAPTURE IS "
            "UNAFFECTED, so fable_search and fable_thread find the muted work "
            "the moment you lift it - nothing is lost. Sub-agents already "
            "receive no injected memory and share one MCP server, so 'on' is "
            "the only scope that reaches them; session_id narrows it to a "
            "single session but does NOT cover sub-agents. Same switch as the "
            "CLI `fable mute on|off [--session ID]`, `FABLE_MUTE=1 claude` at "
            "launch, and the dashboard's Settings > Run cold toggle."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "on": {"type": "boolean", "description":
                       "true to mute, false to lift; omit to just report the "
                       "current state without changing it"},
                "session_id": {"type": "string", "description":
                               "mute ONE session instead of everyone - does not "
                               "reach sub-agents, which share the parent's id"},
            },
        },
    },
]


def _current_project():
    """The project the MCP server is running in (its cwd basename) — used to
    rank THIS project's context above global, with no project= filter needed."""
    try:
        import os
        return os.path.basename(os.getcwd()) or None
    except Exception:
        return None


def _call_tool(db_path, name, args):
    if name == "fable_mute":
        from fable import mute
        if "on" in args:
            st = mute.set_muted(args.get("session_id"), bool(args["on"]))
        else:
            st = mute.status(args.get("session_id"))
        return json.dumps(st, indent=1)
    if name == "fable_search":
        from fable.recall import search
        hits = search(db_path, args["query"],
                      operative=args.get("operative"),
                      target=args.get("target"),
                      project=args.get("project"),
                      kind=args.get("kind"),
                      tag=args.get("tag"),
                      sort=args.get("sort", "relevance"),
                      since=args.get("since"), until=args.get("until"),
                      limit=int(args.get("limit", 25)),
                      offset=int(args.get("offset", 0)),
                      boost_project=(None if args.get("project")
                                     else _current_project()))
        return json.dumps(hits, indent=1)
    if name == "fable_timeline":
        from fable.recall import timeline
        return json.dumps(timeline(db_path, since=args.get("since"),
                                    until=args.get("until"),
                                    project=args.get("project"),
                                    limit=int(args.get("limit", 50)),
                                    offset=int(args.get("offset", 0))),
                          indent=1)
    if name == "fable_thread":
        from fable.recall import render_thread
        return render_thread(db_path, args["prompt_id"],
                             budget=int(args.get("budget", 8000)),
                             raw=bool(args.get("raw", False)))
    if name == "fable_block":
        from fable.recall import get_block
        return get_block(db_path, args["uuid"])
    if name == "fable_prune":
        import json as _json
        import os as _os
        from pathlib import Path as _P
        from fable import db as _fdb
        from fable.discover import project_label
        from fable.paths import vault_dir
        from fable.prune import prune_file
        sid = args["session_id"]
        conn = _fdb.connect(db_path)
        row = conn.execute(
            "SELECT live_path FROM sessions WHERE session_id LIKE ?",
            (sid + "%",)).fetchone()
        conn.close()
        if not row or not row[0] or not _os.path.exists(row[0]):
            raise KeyError(f"no live transcript known for session {sid}")
        live = row[0]
        before = _os.path.getsize(live)
        project = project_label(_os.path.basename(_os.path.dirname(live)))
        root = vault_dir()
        report = prune_file(live, "resume",
                            backup_dir=_P(root) / project, replace=True,
                            strip_images=bool(args.get("strip_images", True)),
                            db_path=db_path, force=True)
        return _json.dumps({
            "before_bytes": before, "after_bytes": _os.path.getsize(live),
            "backup": report.get("backup"),
            "chain_valid": report.get("chain_valid"),
            "resume": f"claude --resume {row[0].rsplit('/', 1)[-1][:-6]}",
            "note": "if this is the CURRENT session: /exit first, then run "
                    "the resume command to load the slim transcript"})
    if name == "fable_remember":
        from fable.facts import add_fact
        fid = add_fact(db_path, args["fact"], project=args.get("project"))
        return f"remembered (#{fid}) — will be injected into future sessions"
    if name == "fable_context":
        from fable.contextpack import build_context
        # honor a small/zero budget (0 was falsy → full default pack); floor at
        # 500 so a tiny budget yields a tiny-but-usable pack, never the full 12k
        budget = max(int(args.get("budget", 12000)), 500)
        return build_context(db_path, args["query"], budget=budget,
                             max_threads=int(args.get("max_threads", 5)),
                             project=args.get("project"))
    if name == "fable_recall":
        from fable.facts import list_facts
        return json.dumps(list_facts(db_path, project=args.get("project")),
                          indent=1)
    if name == "fable_files":
        from fable.filetime import known_files, session_files
        sid = args.get("session_id")
        rows = (session_files(db_path, sid) if sid
                else known_files(db_path, args.get("query", ""),
                                 limit=int(args.get("limit", 40))))
        proj = _current_project()              # current-project files first
        if proj and rows and isinstance(rows[0], dict) and "project" in rows[0]:
            p = proj.lower()
            rows = sorted(rows, key=lambda r: 0 if p in
                          (r.get("project") or "").lower() else 1)
        return json.dumps(rows, indent=1)
    if name == "fable_file_history":
        from fable import db as _fdb
        from fable.filetime import file_events, reconstruct
        versions = reconstruct(file_events(db_path, args["path"]))
        # WHY each edit happened — pair every version with the card of the
        # thread that produced it (title/decision/outcome/tags): the SAME
        # what-changed-why correlation the dashboard file-story shows, which the
        # MCP wasn't passing through. fable owns the transcript, so it uniquely
        # knows the rationale; prompt_id stays the drill-down handle.
        pids = tuple({v.get("prompt_id") for v in versions if v.get("prompt_id")})
        why = {}
        if pids:
            conn = _fdb.connect(db_path)
            try:
                qs = ",".join("?" * len(pids))
                for pid, title, typ, outcome, dec in conn.execute(
                        f"SELECT prompt_id, title, type, outcome, decisions "
                        f"FROM cards WHERE prompt_id IN ({qs})", pids):
                    try:
                        decisions = json.loads(dec or "[]")
                    except (ValueError, TypeError):
                        decisions = []
                    tags = ["%s:%s" % (f, val) for f, val in conn.execute(
                        "SELECT family, value FROM thread_tags "
                        "WHERE prompt_id = ? ORDER BY family", (pid,))]
                    why[pid] = {"title": title, "type": typ,
                                "outcome": outcome, "decisions": decisions,
                                "tags": tags}
            finally:
                conn.close()
        return json.dumps([
            {"i": i, "ts": v.get("ts"), "tool": v.get("tool"),
             "ok": v.get("ok"), "derived": bool(v.get("derived")),
             "note": v.get("note"), "bytes": v.get("bytes"),
             "session_id": v.get("session_id"),
             "prompt_id": v.get("prompt_id"),
             "why": why.get(v.get("prompt_id"))}
            for i, v in enumerate(versions)], indent=1)
    if name == "fable_file_diff":
        from fable.filetime import file_events, reconstruct, file_diff
        versions = reconstruct(file_events(db_path, args["path"]))
        n = len(versions)
        if not n:
            return f"no reconstructable versions for {args['path']!r}"
        # default to the LATEST change (most recent edit vs the one before) so
        # "what changed in this file?" — including the user's own edits — is a
        # single call, no fable_file_history round-trip needed.
        b = int(args["b"]) if args.get("b") is not None else n - 1
        a = int(args["a"]) if args.get("a") is not None else max(0, b - 1)
        if not (0 <= a < n and 0 <= b < n):
            return (f"version out of range for {args['path']!r}: has {n} "
                    f"version(s) (0–{n - 1}), got a={a}, b={b}")
        return "\n".join(file_diff(versions, a, b))
    if name == "fable_tags":
        from fable import db as _fdb
        fam = args.get("family")
        conn = _fdb.connect(db_path)
        try:
            if fam:
                rows = conn.execute(
                    "SELECT value, COUNT(DISTINCT prompt_id) n FROM thread_tags"
                    " WHERE family = ? GROUP BY value ORDER BY n DESC LIMIT 80",
                    (fam,)).fetchall()
                out = {"family": fam,
                       "values": [{"value": v, "threads": n} for v, n in rows],
                       "usage": "fable_search(query='…', tag='%s:<value>')" % fam}
            else:
                rows = conn.execute(
                    "SELECT family, COUNT(DISTINCT value),"
                    " COUNT(DISTINCT prompt_id) FROM thread_tags"
                    " GROUP BY family ORDER BY 3 DESC").fetchall()
                out = {"families": [{"family": f, "values": nv, "threads": nt}
                                    for f, nv, nt in rows],
                       "usage": "fable_tags(family='<one above>') for its "
                                "values, then fable_search(tag='family:value')"}
        finally:
            conn.close()
        return json.dumps(out, indent=1)
    if name == "fable_overview":
        from fable.recall import overview
        return json.dumps(overview(db_path, project=args.get("project")),
                          indent=1)
    if name == "fable_decisions":
        from fable.recall import search
        hits = search(db_path, args["query"], project=args.get("project"),
                      since=args.get("since"), until=args.get("until"),
                      limit=int(args.get("limit", 40)),
                      boost_project=(None if args.get("project")
                                     else _current_project()))
        out = []
        for h in hits:
            if h.get("low_confidence") or (h.get("score_pct") or 0) < _PUSH_FLOOR:
                continue                       # quiet on weak/irrelevant queries
            for d in (h.get("decisions") or []):
                out.append({"decision": d, "prompt_id": h["prompt_id"],
                            "title": h.get("title"), "type": h.get("type"),
                            "project": h.get("project"),
                            "score_pct": h.get("score_pct"),
                            "low_confidence": h.get("low_confidence"),
                            "last_ts": h.get("last_ts")})
        offset = int(args.get("offset", 0))
        return json.dumps({"query": args["query"], "count": len(out),
                           "offset": offset, "decisions": out[offset:]},
                          indent=1)
    if name == "fable_failures":
        # the dead-end mirror of fable_decisions: what was TRIED and didn't
        # work — gotchas, lessons, and blocked/failed outcomes — so an agent
        # doesn't re-attempt a known failure.
        from fable.recall import search
        from fable import db as _fdb

        def _jl(s):
            try:
                v = json.loads(s or "[]")
                return v if isinstance(v, list) else []
            except (ValueError, TypeError):
                return []
        hits = search(db_path, args["query"], project=args.get("project"),
                      since=args.get("since"), until=args.get("until"),
                      limit=int(args.get("limit", 40)),
                      boost_project=(None if args.get("project")
                                     else _current_project()))
        _BAD = ("block", "fail", "couldn't", "could not", "didn't work",
                "did not work", "abandon", "revert", "broke", "wrong")
        out, conn = [], _fdb.connect(db_path)
        try:
            for h in hits:
                if h.get("low_confidence") or (
                        h.get("score_pct") or 0) < _PUSH_FLOOR:
                    continue               # a falsely-surfaced 'lesson' misleads
                row = conn.execute(
                    "SELECT gotchas, lessons, outcome FROM cards "
                    "WHERE prompt_id = ?", (h["prompt_id"],)).fetchone()
                if not row:
                    continue
                items = ([("gotcha", g) for g in _jl(row[0])]
                         + [("lesson", l) for l in _jl(row[1])])
                if any(w in (row[2] or "").lower() for w in _BAD):
                    items.append(("blocked_outcome", row[2]))
                for kind, text in items:
                    out.append({"kind": kind, "text": text,
                                "prompt_id": h["prompt_id"],
                                "title": h.get("title"),
                                "project": h.get("project"),
                                "score_pct": h.get("score_pct"),
                                "last_ts": h.get("last_ts")})
        finally:
            conn.close()
        offset = int(args.get("offset", 0))
        return json.dumps({"query": args["query"], "count": len(out),
                           "offset": offset, "failures": out[offset:]},
                          indent=1)
    if name == "fable_similar":
        from fable.embeddings import similar
        from fable import db as _fdb
        neighbors = similar(db_path, args["prompt_id"],
                            limit=int(args.get("limit", 8)))
        if not neighbors:
            conn = _fdb.connect(db_path)
            try:
                known = conn.execute("SELECT 1 FROM threads WHERE prompt_id = ?",
                                     (args["prompt_id"],)).fetchone()
            finally:
                conn.close()
            note = ("unknown prompt_id — not a thread in the index" if not known
                    else "thread not embedded yet (carding/embedding lag) — "
                         "run `fable embed` and retry")
            return json.dumps({"prompt_id": args["prompt_id"],
                               "neighbors": [], "note": note}, indent=1)
        out, conn = [], _fdb.connect(db_path)
        try:
            for pid, cos in neighbors:
                c = conn.execute(
                    "SELECT title, type, outcome FROM cards "
                    "WHERE prompt_id = ?", (pid,)).fetchone() or (
                        None, None, None)
                out.append({"prompt_id": pid, "similarity": cos,
                            "title": c[0], "type": c[1], "outcome": c[2]})
        finally:
            conn.close()
        return json.dumps({"prompt_id": args["prompt_id"], "neighbors": out},
                          indent=1)
    if name == "fable_tasks":
        from collections import Counter
        from fable import tasktime
        data = tasktime.read(db_path)
        proj = (args.get("project") or "").lower()
        status = args.get("status", "open")
        source = args.get("source")
        limit = int(args.get("limit", 30))
        offset = int(args.get("offset", 0))
        matched = []
        for t in data.get("tasks", []):
            st = t.get("status")
            # "open" = drifted AND a live status. 'unknown' (a task whose
            # completion couldn't be resolved) is NOT open — counting it
            # overstates the backlog.
            if status == "open" and not (
                    t.get("drifted") and st in ("pending", "in_progress")):
                continue
            if status == "completed" and st != "completed":
                continue
            if source and (t.get("source") or "task") != source:
                continue
            if proj and proj not in (t.get("project") or "").lower():
                continue
            matched.append(t)
        matched.sort(key=lambda t: (t.get("ts") or ""), reverse=True)
        # summary reflects THIS query's filters, not the global ledger
        by_project = dict(Counter(
            (t.get("project") or "?") for t in matched).most_common())
        # dedup near-identical mined tasks, THEN paginate the deduped set
        deduped, seen = [], set()
        for t in matched:
            subj = " ".join((t.get("subject") or "").split())
            key = (t.get("project"), subj.lower())
            if key in seen:
                continue
            seen.add(key)
            deduped.append((t, subj))
        tasks = []
        for t, subj in deduped[offset:offset + limit]:
            if len(subj) > 96:              # truncate on a word boundary
                subj = subj[:96].rsplit(" ", 1)[0] + "…"
            tasks.append({
                "id": t.get("id"), "subject": subj, "status": t.get("status"),
                "source": t.get("source"), "project": t.get("project"),
                "ts": t.get("ts"), "priority": t.get("priority"),
                "prompt_id": t.get("prompt_id")})
        return json.dumps({
            "status": status, "project": args.get("project"),
            "matched": len(deduped), "offset": offset, "shown": len(tasks),
            "by_project": by_project, "tasks": tasks}, indent=1)
    if name == "fable_resume":
        from fable.recall import resume
        return json.dumps(resume(db_path, project=args.get("project")),
                          indent=1)
    if name == "fable_blast_radius":
        from fable.graph import blast_radius
        return json.dumps(blast_radius(db_path, args.get("file", ""),
                                       limit=int(args.get("limit", 8)),
                                       project=_current_project()),
                          indent=1)
    if name == "fable_provenance":
        from fable.graph import provenance
        return json.dumps(provenance(db_path, args.get("file", ""),
                                     limit=int(args.get("limit", 12)),
                                     project=_current_project()),
                          indent=1)
    if name == "fable_neighbors":
        from fable.graph import neighbors
        return json.dumps(neighbors(db_path, args.get("node", ""),
                                    hops=int(args.get("hops", 1)),
                                    limit=int(args.get("limit", 20)),
                                    project=_current_project()), indent=1)
    if name == "fable_path":
        from fable.graph import path
        return json.dumps(path(db_path, args.get("a", ""), args.get("b", "")),
                          indent=1)
    if name == "fable_attest":
        from fable import gate
        return json.dumps(gate.attest(db_path, args.get("uuid", ""),
                                      args.get("summary", "")), indent=1)
    if name == "fable_skills":
        from fable import skills
        if (args.get("action") or "list").lower() == "brief":
            slug = args.get("slug") or ""
            return skills.skill_brief(db_path, slug) or ("no candidate: %s" % slug)
        cands = skills.list_candidates(db_path, status=args.get("status"))
        if not cands:
            return "no skill candidates yet — run `fable skills detect`"
        lines = []
        for c in cands:
            files = c.get("files") or c.get("core_files") or []
            lines.append(
                "- %s  [%dx/%ds]  src=%s  out=%s  files=%s\n    slug: %s"
                % (c["title"], c["recurrence"], c["session_count"],
                   c.get("project") or "?", c.get("outcome") or "n/a",
                   ", ".join(f.split("/")[-1] for f in files[:4]), c["slug"]))
        return ("%d skill candidate(s) — judge the source, then `brief <slug>` for "
                "the /skill-creator input:\n%s" % (len(cands), "\n".join(lines)))
    raise KeyError(f"unknown tool: {name}")


def handle(db_path, msg):
    method = msg.get("method", "")
    msg_id = msg.get("id")
    if method == "initialize":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {
            "protocolVersion": msg.get("params", {}).get(
                "protocolVersion", "2025-06-18"),
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "fable", "version": "0.1.0"},
        }}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": msg_id,
                "result": {"tools": TOOLS}}
    if method == "tools/call":
        params = msg.get("params", {})
        # MUTE. Checked HERE and not in _call_tool because the CLI bridges to
        # the same dispatcher: a user who exported FABLE_MUTE for a muted agent
        # session must still be able to run `fable search` in their own shell.
        #
        # This is the ONLY place a sub-agent can be silenced. Measured on this
        # machine: 3,010 hook injections across the main transcripts, 0 across
        # 632 sub-agent transcripts - 25 of which edited files with recorded
        # history and still got nothing. PreToolUse does not reach a sub-agent,
        # so the hook's deny path cannot cover it; the shared MCP server can.
        #
        # It reads the MARKER, not just the env, so a dashboard toggle or a
        # fable_mute call takes effect on the very next tool call with no
        # restart. No session_id exists here (one stdio server serves the whole
        # session, sub-agents included), so this honours the env var and the
        # global marker; a per-session marker is enforced at the hook.
        #
        # fable_mute is exempt, or muting would strand the orchestrator with no
        # way to lift it.
        from fable import mute
        if params.get("name") != "fable_mute" and mute.is_muted():
            return {"jsonrpc": "2.0", "id": msg_id, "result": {
                "content": [{"type": "text", "text": mute.DENY}],
                "isError": True}}
        try:
            text = _call_tool(db_path, params.get("name"),
                              params.get("arguments") or {})
            result = {"content": [{"type": "text", "text": text}],
                      "isError": False}
        except Exception as e:  # tool errors go back in-band, never crash
            result = {"content": [{"type": "text",
                                   "text": f"error: {e}"}],
                      "isError": True}
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}
    if msg_id is not None:  # unknown request (not a notification)
        return {"jsonrpc": "2.0", "id": msg_id,
                "error": {"code": -32601,
                          "message": f"method not found: {method}"}}
    return None  # notification — no reply


def serve_stdio(db_path):
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        reply = handle(db_path, msg)
        if reply is not None:
            sys.stdout.write(json.dumps(reply) + "\n")
            sys.stdout.flush()
    return 0


def cmd_mcp(args):
    from fable import db as fdb
    # Ensure an index exists, creating an empty one if needed, so the server
    # always starts and can answer introspection (initialize / tools/list) —
    # e.g. in a fresh container (Glama) or on first run. Tools return empty
    # results until `fable index` populates it.
    fdb.connect(args.db, create=True).close()
    return serve_stdio(args.db)
