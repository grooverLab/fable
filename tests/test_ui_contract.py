"""UI contract test - the acceptance gate for the V2 dashboard.

WHY THIS EXISTS
---------------
Four separate audits of this UI each used a different lens (does the endpoint
exist / does the feature exist / does V1 have it) and each found a different
set of problems, several of which turned out to be false. That is sampling,
not converging, and it has no terminating condition.

This file replaces opinion with a mechanical check. It extracts what the UI
ACTUALLY calls and renders straight from the source, then asserts each of those
things against the real backend. It is deliberately boring: no judgement, no
"should", just does-this-resolve.

WHAT IT PROVES
    1. every /api/* path the UI calls is a registered route          (no 404s)
    2. every {{ token }} in the template resolves in renderVals      (no blanks)
    3. the DC script parses                                          (no white screen)
    4. every destructive POST is gated behind a confirmation         (no silent rewrites)
    5. every write goes through the error-surfacing wrapper          (no silent failures)

WHAT IT DOES NOT PROVE
    Nothing here clicks a button or renders a pixel. A green run means the
    contract holds, not that the UI looks right. Visual regressions need eyes.

Runs offline: routes are read from serve.py's tables, not by starting a server.
"""
import json
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
UI = ROOT / "fable" / "ui" / "Fable Recall Modular.dc.html"
API = ROOT / "fable" / "ui" / "fable-api.js"
SERVE = ROOT / "fable" / "serve.py"

# Endpoints the UI is allowed to reference without them being routes: these
# appear only inside comments explaining why they are NOT used.
COMMENT_ONLY = {"/api/tags/demote", "/api/overview"}


def _src(p):
    return p.read_text(encoding="utf-8", errors="replace")


def _dc_script():
    """The x-dc block - the UI's actual logic."""
    m = re.search(r'<script type="text/x-dc"[^>]*>(.*?)</script>', _src(UI), re.S)
    assert m, "no x-dc script block found in the dashboard"
    return m.group(1)


def _registered_routes():
    """Every path serve.py can serve.

    Read from source rather than a running server so the test needs no daemon
    and cannot pass merely because a stale process happens to have the route.
    """
    src = _src(SERVE)
    routes = set(re.findall(r'"(/api/[a-z0-9/_-]+)"\s*:', src))          # dict literals
    routes |= set(re.findall(r'ROUTES\["(/api/[^"]+)"\]', src))           # later assignment
    routes |= set(re.findall(r'POST_ROUTES\["(/api/[^"]+)"\]', src))
    routes |= set(re.findall(r'path\s*==\s*"(/api/[^"]+)"', src))         # special-cased
    return routes


def _called_paths():
    """Every /api/* path the UI calls.

    Concatenated paths ('/api/cards/'+x) are recorded as the prefix, because
    that is all that can be known statically. An earlier audit missed these
    entirely and wrongly reported the feature as absent.
    """
    blob = _dc_script() + _src(API)
    # strip // and /* */ comments so documentation about unused endpoints
    # is not mistaken for a call site
    blob = re.sub(r"/\*.*?\*/", " ", blob, flags=re.S)
    blob = re.sub(r"(?m)^\s*//.*$", " ", blob)
    return set(re.findall(r"['\"](/api/[a-z0-9/_-]+)['\"]", blob))


def test_dc_script_parses():
    """A syntax error here is a white screen, not a degraded page."""
    import tempfile
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as f:
        f.write(_dc_script())
        tmp = f.name
    r = subprocess.run(["node", "--check", tmp], capture_output=True, text=True)
    assert r.returncode == 0, "DC script does not parse:\n" + r.stderr[:2000]


def test_api_client_parses():
    r = subprocess.run(["node", "--check", str(API)], capture_output=True, text=True)
    assert r.returncode == 0, "fable-api.js does not parse:\n" + r.stderr[:2000]


def test_every_called_endpoint_is_registered():
    """The UI must not call a route the backend does not serve."""
    routes = _registered_routes()
    missing = sorted(
        p for p in _called_paths()
        if p not in routes and p not in COMMENT_ONLY
        # concatenated prefixes: accept if ANY registered route starts with it
        and not any(r.startswith(p) for r in routes)
    )
    assert not missing, (
        "UI calls endpoints that are not registered in serve.py:\n  "
        + "\n  ".join(missing))


def test_every_template_token_resolves():
    """Every {{ token }} must exist in what renderVals returns.

    An unresolved token renders as nothing, which reads as a broken feature
    rather than an error - the failure mode this project keeps hitting.
    """
    tpl = _src(UI).split('<script type="text/x-dc"')[0]
    script = _dc_script()
    tokens = set(re.findall(r"\{\{\s*([A-Za-z_$][\w$]*)", tpl))
    # sc-for aliases are loop-local, declared as as="x" - not renderVals keys
    aliases = set(re.findall(r'\bas="([A-Za-z_$][\w$]*)"', tpl))
    unresolved = sorted(
        t for t in tokens - aliases
        if not re.search(r"[\s,{]" + re.escape(t) + r"\s*[,:}\n]", script)
    )
    assert not unresolved, (
        "template tokens with no value in renderVals:\n  " + "\n  ".join(unresolved))


DESTRUCTIVE = [
    "/api/prune/apply",     # rewrites the live transcript wholesale
    "/api/prune/slim",      # rewrites selected categories
    "/api/surgery/apply",   # removes threads and re-parents the chain
    "/api/curate/apply",    # writes a compaction wall
]


def test_destructive_writes_are_confirmed():
    """Every transcript rewrite must pass through the confirmation helper.

    The backend guard (`if not body.get("confirm")`) is NOT protection here:
    the UI supplies confirm:true itself, so the check is satisfied by the
    caller and never reaches a human. This asserts the human-facing gate.
    """
    script = _dc_script()
    ungated = []
    for ep in DESTRUCTIVE:
        # Proximity heuristic: the gate must appear in the enclosing handler,
        # approximated as the 2000 chars before the call. Handlers here run
        # long (measured up to ~1200 chars between gate and call), so a tighter
        # window produces false alarms - which is worse than no test, because a
        # harness that cries wolf gets ignored. This catches the regression
        # that matters: a gate deleted outright.
        sites = list(re.finditer(re.escape(ep), script))
        if sites and not any(
                "confirmDestructive" in script[max(0, m.start() - 2000):m.start()]
                for m in sites):
            ungated.append(ep)
    assert not ungated, (
        "destructive endpoints called without a confirmation gate:\n  "
        + "\n  ".join(ungated))


def test_writes_use_the_error_surfacing_wrapper():
    """Writes must go through apiPost, which surfaces {error} from the server.

    Calling Fable.api.post directly skips that and shows success regardless -
    the optimistic-toast bug this codebase has hit repeatedly.
    """
    script = _dc_script()
    # apiPost's own body legitimately calls A.post - that IS the wrapper.
    # Drop its definition before scanning, or the wrapper reports itself.
    body = re.sub(r"apiPost\(path,body\)\{.*?\n", "", script, count=1, flags=re.S)
    raw = re.findall(r"(?<!\.)\bA\.post\(|Fable\.api\.post\(", body)
    assert not raw, (
        "%d write(s) bypass apiPost and will not surface backend errors" % len(raw))


def test_the_clock_does_not_re_render_the_dashboard():
    """ROOT CAUSE of the UI sluggishness. renderVals computes ALL 17 surfaces on
    every render and only 6 expressions are view-gated, so a setState once a
    second - to update one clock string - recomputed the whole dashboard
    forever, on every page. The cost grows with the corpus, which is why the
    denser pages degraded as the archive grew."""
    src = UI.read_text(encoding="utf-8")
    i = src.index("this._clk=setInterval")
    body = src[i:i + 400]
    assert "setState" not in body, (
        "the clock tick calls setState again - that re-runs all ~1,650 lines of "
        "renderVals once per second on every page")
    assert "fc-clock" in body, "the clock should write to its DOM node directly"


def test_graph_adjacency_is_not_quadratic():
    """Array.indexOf is a linear scan and was called twice per link in three
    places, so the graph block cost ~6 x links x nodes comparisons on EVERY
    render - including on pages that show no graph."""
    src = UI.read_text(encoding="utf-8")
    assert "this.gNodes.indexOf(" not in src, (
        "per-link indexOf is back; use the gIdx Map built once per render")
    assert "const gIdx=new Map()" in src
    # ORDER MATTERS. `const` has a temporal dead zone, so declaring the helper
    # after its first use throws "Cannot access 'gAt' before initialization"
    # out of renderVals and kills the WHOLE dashboard, not just the graph.
    # That regression shipped: the suite parses the DC but never executes
    # renderVals, so a TDZ fault is invisible to it. This guards the exact
    # ordering; execution-level coverage of the DC remains a real gap.
    assert src.index("const gIdx=new Map()") < src.index("gAt(l.a)"), (
        "gAt is used before it is declared - renderVals will throw on render")


def test_prune_refreshes_session_recency():
    """The live/cooled badge on Prune reads winSessions[].ts, and the poll that
    refreshes it was gated to view==='overview'. On Prune the timestamp was
    frozen at boot, so the CURRENT session - being written to that second -
    rendered as "cooled". Measured against the API at the time: last_ts 1.7
    minutes old, i.e. live. The page was reading stale input, not wrong data.

    This matters beyond cosmetics: liveness is what warns you off slimming a
    transcript that Claude Code is still appending to."""
    src = UI.read_text(encoding="utf-8")
    i = src.index("this._winPoll=setInterval")
    body = src[i:i + 400]
    assert "'prune'" in body, (
        "the window poll must also run on Prune, or its recency badge shows "
        "boot-time data forever")
    assert "_prFreshed" in src, (
        "entering Prune should refresh once - a 20s poll still leaves the "
        "FIRST paint stale, which is when the badge is actually read")


def test_the_prune_cooldown_ticks_without_a_global_rerender():
    """The countdown recomputes from Date.now() during render, so it used to
    tick purely as a SIDE EFFECT of the clock's per-second setState. Removing
    that (the root cause of the UI sluggishness) silently froze it: a live
    session showed no countdown at all.

    Three time-based elements were riding on that global re-render - the clock,
    the live/cooled badge and this countdown. Each now has its own narrow
    mechanism; the fix must NOT be a return to re-rendering everything."""
    src = UI.read_text(encoding="utf-8")
    assert "this._cdTimer=setInterval" in src, "no cooldown tick"
    i = src.index("this._cdTimer=setInterval")
    body = src[i:i + 900]
    assert "view!=='prune'" in body, (
        "the tick must be scoped to the prune view, not global")
    assert "pa.active" in body, (
        "it must idle unless a cooldown is actually running")
    assert "setState" not in body, (
        "use forceUpdate; setState here would re-run renderVals for all 17 "
        "surfaces once a second - the exact cost that was removed")
    assert "clearInterval(this._cdTimer)" in src, "timer must be cleaned up"


def test_no_attribute_form_loops():
    """The DC runtime binds loop variables ONLY via the element form
    <sc-for list="..." as="x">. One block used the attribute form
    <div sc-for="r in {{ rcRows }}">, so `r` was never bound and the whole
    receipts list rendered empty with
    "[dc-runtime] {{ r.op }} never resolved".

    179 loops used the element form and exactly one did not, so this is a
    typo-shaped fault, not a design choice - which is why a flat ban is the
    right check.

    test_every_template_token_resolves could not catch it: it gathers as="..."
    aliases GLOBALLY, and `r` is declared in 15 other loops, so every {{ r.* }}
    token is excused everywhere - including in a block that binds nothing.
    Scoping aliases per loop needs real HTML parsing; a regex approximation of
    it would be the kind of checker that cries wolf, so this asserts the
    concrete shape instead and the general gap is stated rather than papered
    over."""
    src = UI.read_text(encoding="utf-8")
    bad = re.findall(r'sc-for="[A-Za-z_$][\w$]*\s+in\s', src)
    assert not bad, (
        "%d attribute-form sc-for loop(s) found - the runtime does not bind "
        "them, so every token inside renders empty. Use "
        '<sc-for list="{{ items }}" as="x">.' % len(bad))


def test_heavy_endpoints_do_not_block_first_paint():
    """Boot pulled 25 endpoints / 2.03 MB before the page was usable, whichever
    view you opened. Measured against the live server, the worst BLOCKING call
    was /api/tags at 11.94s, with /api/timeline 6.87s and /api/cards 3.90s
    behind it - none of which Overview reads.

    CORE is the nine the shell and Overview genuinely need; everything else is
    queued and drained the moment core settles. Critical path measured after:
    0.22 MB, 9 requests, worst blocker 1.55s.

    The failure mode this guards is someone adding a fat endpoint to CORE for
    convenience and quietly restoring a multi-second boot."""
    src = open(API, encoding="utf-8").read()
    assert "var CORE = {" in src, "the core/deferred split is gone"
    core = src.split("var CORE = {", 1)[1].split("};", 1)[0]
    for heavy in ("/api/cards'", "/api/tasks", "/api/timeline", "/api/logs",
                  "/api/tags'", "/api/friction", "/api/benchmark"):
        assert heavy not in core, (
            "%s is in CORE - it is one of the heavy endpoints that made boot "
            "slow, and no Overview widget reads it" % heavy)
    for needed in ("/api/stats", "/api/projects", "/api/notifications"):
        assert needed in core, "%s must stay in CORE - the shell reads it" % needed
    assert "_queued.push" in src and "_drainDeferred" in src, (
        "deferred fetches must still be queued AND drained - dropping the drain "
        "would leave views on demo seed data forever")


def test_deferred_fetches_are_actually_drained():
    """A queue that is never drained is worse than no deferral: the view shows
    build()'s demo seed and nothing ever corrects it. The drain must be wired to
    the completion of the core batch, not left to a view to remember.

    STRONGER than "a .then exists": the batch must also CATCH. Promise.all
    rejects on the first member that does, and the drain used to live only in
    .then - so one failing core fetch silently stranded every deferred endpoint.
    Observed 2026-08-10: "Remembered facts" sat on its loading line forever with
    71 healthy rows in the table, because /api/facts is deferred and an
    unrelated fetch (loadRecent -> /api/cards, 19.5 MB at the time) had broken
    the batch. Both halves are pinned here so neither can be removed alone."""
    src = open(API, encoding="utf-8").read()
    i = src.index("]).catch(")            # the core Promise.all tail
    tail = src[i:i + 1400]
    assert "_drainDeferred()" in tail, (
        "the drain must fire when the core Promise.all settles")
    assert tail.index("]).catch(") < tail.index("_drainDeferred()"), (
        "the catch must come BEFORE the drain, or a rejected core batch skips "
        "it and every deferred endpoint stays unloaded")


def test_no_loader_swallows_its_error_silently():
    """A bare `.catch(function () { })` leaves the view holding stale data - or
    build()'s demo SEED - with nobody told. That is the single failure mode this
    dashboard's notification feed exists to end: "every subsystem this week
    failed SILENTLY and stayed failed".

    The rule is not "never catch". It is that every catch is a DECISION with a
    reason on the record. A loader reports through _lost(); the two pollers that
    stay quiet (a since-keyed log tail, and the /api/busy banner enrichment)
    each carry a DELIBERATELY-silent note saying why - both self-heal on the
    next tick, and reporting per tick would bury the real entries.

    So: every bare catch must be justified in place. A new one added without a
    reason fails here, which is the point - this is a ratchet, not a snapshot."""
    src = open(API, encoding="utf-8").read()
    bare, unjustified = "}).catch(function () { });", []
    i = src.find(bare)
    while i >= 0:
        window = src[max(0, i - 700):i + 120]
        if "DELIBERATELY silent" not in window:
            line = src.count("\n", 0, i) + 1
            unjustified.append(line)
        i = src.find(bare, i + 1)
    assert not unjustified, (
        "bare .catch at line(s) %s swallow the error with nothing logged. Use "
        "_lost('<endpoint>') so it reaches /api/notifications, or write a "
        "DELIBERATELY-silent note explaining why silence is correct there."
        % unjustified)


def test_one_bad_session_cannot_blank_the_window_panel():
    """loadWindow fans out one /api/context-composition call PER session. A
    plain Promise.all all-or-nothings that: one unreadable session rejected the
    whole batch, the outer .catch swallowed it, and settle() never ran - so
    _winReady stayed false and the Overview window panel, the Prune session
    picker and the Editor session picker all kept showing build()'s three
    INVENTED sessions, which the code above settle() explicitly forbids.

    The fix is a per-item catch resolving to null; wins.filter(Boolean) already
    drops them. Pinned here because the failure is invisible in a healthy
    corpus - every session has to read cleanly for the bug to stay hidden."""
    src = open(API, encoding="utf-8").read()
    i = src.index("sess.map(")
    win = src[i:i + 320]
    assert ".catch(" in win, (
        "loadWindow's per-session fan-out must catch PER ITEM — a single bad "
        "session must degrade to a missing row, not blank the whole panel")
    assert "filter(Boolean)" in src[i:i + 700], (
        "the batch must drop the nulls a failed row resolves to")


def test_graph_work_is_gated_on_the_graph_view():
    """ROOT CAUSE #3. renderVals computes every surface on every render. The
    graph block is the worst offender: build() seeds gNodes from this.threads
    (200 real cards after hydrate) plus ~36 fixed nodes and 140 links, and the
    three maps below rebuilt ~236 node objects and 140 link objects on EVERY
    render of EVERY page - for markup only the graph view shows.

    Gated rather than deleted, because the template still reads the tokens and
    an undefined token renders empty with a console warning (that is exactly how
    {{ r.op }} shipped). Empty arrays keep the contract."""
    src = open(UI, encoding="utf-8").read()
    assert "const onGraph=(st.view==='graph')" in src, (
        "the graph-view predicate is gone - the heavy maps are unconditional again")
    for name in ("graphNodes", "graphLinks", "gHubs"):
        assert "const %s=!onGraph?[]:" % name in src, (
            "%s is computed on every render again; it is only rendered by the "
            "graph view" % name)


def test_gated_values_keep_their_array_shape():
    """The empty default must be the SAME SHAPE the template iterates, or the
    sc-for over it throws instead of rendering nothing."""
    src = open(UI, encoding="utf-8").read()
    for name in ("graphNodes", "graphLinks", "gHubs"):
        i = src.index("const %s=!onGraph?" % name)
        assert src[i:i + 60].split("?", 1)[1].startswith("[]:"), (
            "%s must fall back to [] (an iterable), not null/undefined" % name)


def test_no_surface_renders_seed_data_as_measurement():
    """A panel showing invented numbers is worse than one showing nothing: the
    user cannot tell. build() seeds demo data so the UI is demo-safe with no
    backend, hydrate() overwrites it and sets a ready flag, and the surface is
    supposed to check that flag. An audit traced four that did not:

      tags        NO ready flag existed anywhere, and the mapper re-injected
                  build()'s invented vocabulary per family (`vals.length ? vals
                  : dm.tags`) even on a SUCCESSFUL response
      threads     _threadsReady existed but was read in exactly one place, so
                  Overview's "recent dispatches" and Recall's idle view showed
                  16 fabricated session titles
      graph       gated on `onGraph` (the tab is open), not on data arriving
      logbook     Overview read this.logsOps (14 invented op lines) while the
                  Activity page read this.logEvents, seeded empty - one surface
                  honest, its twin not

    All four are fed by DEFERRED endpoints, so the window is real: /api/tags was
    measured at 11.9s and timed out at 15s during the audit."""
    ui = open(UI, encoding="utf-8").read()
    api = open(API, encoding="utf-8").read()

    assert "c._tagsReady = true;" in api, "tags must publish a ready flag"
    assert "tags: vals.length ? vals : dm.tags" not in api, (
        "the tags mapper must not fall back to build()'s invented vocabulary - "
        "an empty family has to look empty")
    assert "c._graphReady = true;" in api, "loadGraph must publish a ready flag"

    assert "const tagDomains=tagsReady?this.tagDomains:[];" in ui
    assert "const recentThreads=(!threadsReady?[]:" in ui
    assert "const activityFeed=(opsReady?this.logsOps:[])" in ui
    assert "const onGraph=(st.view==='graph')&&graphReady;" in ui, (
        "the graph must gate on DATA arriving, not merely on the tab being open")


def test_empty_taxonomy_does_not_crash_the_dashboard():
    """Gating tags exposed a latent assumption: `bktCounts[0][0]` was safe only
    because build() guaranteed a seeded taxonomy. With the fabrication removed
    an empty corpus indexes undefined and renderVals throws - which takes out
    every page, not just Tags. The runtime harness caught this before it
    shipped; this pins it.

    THE GUARD MOVED, THE INVARIANT DID NOT. bktCounts counted tag buckets over
    this.threads - the 200 most recent cards - and the strip labelled the result
    as the whole taxonomy, so it was replaced by _tagstats (corpus-wide, from
    /api/tags). The empty case is now carried by the busiest null-check instead
    of `bktCounts[0]||['-']`. Re-proved by executing renderVals with an empty
    taxonomy three ways (tags loaded but empty / loaded with no _tagstats / not
    loaded at all): no throw, and every tile degrades to the NA dash."""
    ui = open(UI, encoding="utf-8").read()
    assert "value:(tagStatsReady&&_tg.busiest)?_tg.busiest:NA" in ui, (
        "busiest-bucket must survive an empty taxonomy")
    assert "bktCounts[0][0]" not in ui, (
        "busiest-bucket must never index the first bucket unguarded")


def test_liveness_uses_file_mtime_not_the_indexed_timestamp():
    """I "fixed" this twice without proof and it stayed broken both times.

    The live/cooled badge and the prune countdown were derived from s.ts, the
    INDEXED timestamp, which only advances when the Stop hook fires. During a
    long agent turn it lags minutes, so a session Claude is writing to right now
    renders as "cooled" and the countdown never appears. Measured: file mtime
    0.4 min old, newest indexed record 4.7 min old, /api/prune/analyze (which
    reads the file's real mtime) reporting active=true throughout.

    /api/prune/analyze returns seconds_since_modified. For the analyzed session
    that is authoritative and must win. Verified by executing renderVals with a
    7-minute-stale index: file mtime 14s -> LIVE + countdown 45; 900s -> cooled
    + 0.

    NOTE the instance property. `_pa` is declared ~60 lines BELOW prSessions, so
    referencing it there is a temporal dead zone - the exact fault that killed
    the whole dashboard once already."""
    ui = open(UI, encoding="utf-8").read()
    assert "const _pa0=this._pruneAnalyze;" in ui, (
        "the picker badge must read the instance property, not the later const")
    assert "_pa0.seconds_since_modified" in ui, (
        "the badge must prefer the file's mtime over the indexed timestamp")
    assert "const msAgo=_mt!=null?_mt:(_srv!=null?_srv:" in ui, (
        "computing _mt is not enough - msAgo must actually PREFER it, or the "
        "badge silently falls back to the lagging indexed timestamp")

    # The analyze mtime only covers the SELECTED row. Every OTHER row fell back
    # to the indexed ts, so switching sessions left the previously-live one
    # reading "cooled" - the same defect, one row over. /api/projects now stamps
    # the real mtime on EVERY session, so the badge has a real source per row
    # and `s.ts` is the last resort rather than the normal case.
    assert "const _srv=s.seconds_since_modified" in ui, (
        "non-selected rows have no analyze result; without the per-row mtime "
        "from /api/projects they silently fall back to the indexed timestamp")
    assert "msAgo<60000" in ui and "msAgo<300000" not in ui, (
        "the badge threshold must match LIVE_WINDOW_S on the server (60s); a "
        "5-minute client threshold called sessions LIVE that the server would "
        "already slim, and disagreeing thresholds are how the two drift")
    i, j = ui.index("const prSessions="), ui.index("const _pa=(this._pruneAnalyze")
    assert i < j, "prSessions precedes _pa; using _pa there would be a TDZ crash"


def test_the_cooldown_refetches_liveness_instead_of_trusting_a_cache():
    """The analyze is memoized per session_id and never expires, but liveness is
    TIME-VARYING. A session that was cool when Prune opened stayed cool for the
    life of the page. My first attempt made it worse by returning early on
    !pa.active - precisely the state that needs refreshing."""
    ui = open(UI, encoding="utf-8").read()
    i = ui.index("this._cdTimer=setInterval")
    body = ui[i:i + 1400]
    assert "A.loadPruneAnalyze(this,sid)" in body, (
        "the tick must re-ask the server; liveness changes over time")
    assert "if(!pa || !pa.fetched_at) return;" in body, (
        "it must NOT bail on !pa.active - that is the state needing a refetch")


def test_the_analyze_mapper_forwards_the_field_the_badge_reads():
    """THE LINK I SKIPPED TWICE.

    I verified the server returns seconds_since_modified. I verified the DC
    computes LIVE correctly when given it. I never checked the mapper in
    between - and the mapper dropped it, so the badge read undefined, fell back
    to the lagging indexed timestamp, and printed "12m ago - COOLED" for a
    session being written to that second.

    Server-correct plus client-correct does not imply working. The seam is
    where this class of bug lives, so the seam is what gets asserted."""
    api = open(API, encoding="utf-8").read()
    block = api.split("c._pruneAnalyze = { session: sessionId, categories: cats", 1)[1]
    block = block.split("};", 1)[0]
    # strip // comments first: the explanatory comment in that block NAMES the
    # field, so a substring check passed even with the field deleted - the same
    # prose-false-positive that made an earlier mutation read as caught.
    import re as _re
    block = "\n".join(_re.sub(r"//.*$", "", ln) for ln in block.splitlines())
    for field in ("active:", "cooldown_remaining:", "seconds_since_modified:",
                  "fetched_at:"):
        assert field in block, (
            "the analyze mapper drops %r. The DC reads it; dropping it here "
            "makes the badge silently wrong with nothing failing." % field)


def test_the_analyze_refetch_is_not_hammering_a_slow_endpoint():
    """/api/prune/analyze measured 6.48s and 112 KB on the real corpus. My first
    version refetched every 10s, which would fetch almost continuously and add
    exactly the contention that starves the hooks. The countdown ticks locally
    off fetched_at, so a refetch is only needed to notice a session becoming
    live again."""
    ui = open(UI, encoding="utf-8").read()
    i = ui.index("this._cdTimer=setInterval")
    body = ui[i:i + 1800]
    assert "const REFETCH_S=30;" in body, (
        "the refetch interval must stay well above the endpoint's measured "
        "6.48s cost")


def test_prune_reports_completion_durably():
    """A 2.6s toast was the ONLY signal that a destructive, multi-second
    operation had finished - and it took the outcome with it when it faded.

    Worse, a REFUSAL looked the same as nothing happening. The evict gate
    declines to slim records it cannot prove are vaulted, which is correct and
    normal on a live session, but it surfaced as a generic "internal error"
    that vanished just as fast. A prune that deliberately changed nothing was
    indistinguishable on screen from one that worked.

    So the outcome is now recorded in state and rendered until the next run,
    and a refusal says NOTHING WAS CHANGED plus the gate's actual reason."""
    ui = open(UI, encoding="utf-8").read()
    assert "prDone:{ok:true" in ui, "success must be recorded, not only toasted"
    # BOTH failure paths, asserted distinctly. A generic `ok:false` check passed
    # while the server-refusal branch was deleted, because the network-failure
    # branch also matches - the mutation went undetected until this was split.
    assert "msg:(r&&r.error)||'slim failed'" in ui, (
        "a SERVER refusal (the evict gate declining) must be recorded")
    assert "msg:'the request never completed'" in ui, (
        "a NETWORK failure must be recorded and distinguishable from a refusal")
    assert "NOT SLIMMED" in ui and "NOTHING WAS CHANGED" in ui, (
        "a refusal must state plainly that the transcript is untouched")
    assert "the request never completed" in ui, (
        "a network failure must be distinguishable from a server refusal")
    for tok in ("prDone", "prDoneTitle", "prDoneDetail", "prDoneColor"):
        assert "{{ %s }}" % tok in ui or tok + "," in ui, (
            "%s must reach the template" % tok)


def test_the_refusal_reason_is_not_swallowed():
    """The gate's message is the actionable part - "12 records have no
    immutable copy" tells the user why, "internal error" does not."""
    ui = open(UI, encoding="utf-8").read()
    i = ui.index("const prDoneDetail=")
    block = ui[i:i + 700]
    assert "_prD.msg" in block, (
        "the server's refusal reason must be rendered, not replaced with a "
        "generic string")


def test_card_coverage_measures_against_cardable_threads():
    """A ratio whose denominator includes work that will NEVER be done invents a
    backlog that can never be worked off.

    run_cards skips any thread under MIN_CARD_TOKENS (200) - a 40-token exchange
    has nothing to summarize - so those threads are never cardable. Measured on
    the real index: 8,567 cards, 10,260 threads, 8,496 ELIGIBLE, 1,764 below the
    floor, pending_cardable = 0. Dividing by all threads rendered "83% - 8.6k of
    10.3k carded" while the corpus was in fact fully caught up.

    This is the SECOND surface with the defect. The Backfill panel's `remaining`
    and progress bar were fixed first, and the hero tile was missed because that
    fix went to the reported symptom instead of sweeping every consumer of the
    ratio. Hence a test rather than another point fix.

    Clamped on purpose: cards can EXCEED eligible (8,567 > 8,496) when a thread
    that was cardable when carded later falls below the floor, and an
    un-clamped ratio would print 101%."""
    ui = open(UI, encoding="utf-8").read()
    i = ui.index("{label:'Card coverage'")
    tile = ui[i:i + 420]
    assert "_st.eligible_threads" in tile, (
        "coverage must divide by ELIGIBLE threads; dividing by every thread "
        "counts sub-floor threads that run_cards will never card")
    assert "100*(_st.cards||0)/_st.threads" not in tile, (
        "the all-threads denominator is back")
    assert "Math.min(100," in tile, (
        "cards can exceed eligible when a carded thread later falls below the "
        "floor - without the clamp the tile prints over 100%")
    assert "below floor" in tile, (
        "the skipped threads must stay visible or the corpus stops adding up")
