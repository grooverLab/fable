/* ──────────────────────────────────────────────────────────────────────────
   fable-api.js  ·  API CLIENT + demo-fallback hydration
   ----------------------------------------------------------------------------
   The single surface that talks to the fable backend. Every page reads its
   data through hydrate() and writes through Fable.api.post(), so the
   /api/* contract lives in exactly one file.

   Demo-safe by design: GET failures are swallowed and the seeded demo data
   (built in the DC's build()) stays on screen; a successful /api/* response
   overrides it. Wire a real backend and the UI lights up with no edits here.

   Registers window.Fable.api. The DC logic class calls:
     Fable.api.hydrate(this)          → read + map every GET, then forceUpdate
     Fable.api.post(path, body)       → fire-and-forget POST (optimistic UI) —
                                         every write in the DC goes through this
                                         generic helper (this.apiPost), not a
                                         named per-action wrapper.
     Fable.api.load*(this, …)         → lazy/memoized per-view loaders (vault,
                                         graph, prune analyze, curate, etc.)
   ────────────────────────────────────────────────────────────────────────── */
(function (root) {
  var Fable = (root.Fable = root.Fable || {});

  /* ── WAIT + DEAD-SERVER SURFACE ───────────────────────────────────────
     Two states the dashboard used to render identically to a hang:

     1. A request is WAITING ON THE SQLITE WRITE LOCK. Measured 2026-08-10: a
        deep prune whose own work was 8.2s took minutes behind a terms rebuild,
        and the toast only fires on promise settle - so the same prune got
        clicked twice, 37 seconds apart, because the first looked dead. The
        holder announces itself (db.announce_write) and /api/busy reports it,
        which works because WAL keeps readers alive during a write.

     2. THE SERVER IS GONE (stopped from the terminal, or the kill switch).
        Every panel then sat on stale data with buttons that silently did
        nothing. A full-screen overlay is the honest state: nothing works.

     Both live here rather than in the DC because get/post are the one
     chokepoint every call already passes through - no per-view wiring, and no
     view can forget to opt in. Plain DOM, no component state, so a dead server
     cannot stop the overlay from rendering. */
  var _inflight = 0, _waitTimer = null, _busyTimer = null, _dead = false;

  function _node(id, css) {
    var n = document.getElementById(id);
    if (!n) {
      n = document.createElement('div');
      n.id = id;
      n.setAttribute('style', css);
      document.body.appendChild(n);
    }
    return n;
  }

  function _waitShow(text) {
    _node('fable-wait',
      'position:fixed;left:50%;bottom:26px;transform:translateX(-50%);z-index:9998;' +
      'background:#1b1a18;color:#e9e4da;border:1px solid #3a352d;border-radius:10px;' +
      'padding:10px 16px;font:12px ui-monospace,SFMono-Regular,Menlo,monospace;' +
      'box-shadow:0 10px 30px rgba(0,0,0,.45);letter-spacing:.01em'
    ).textContent = text;
  }

  function _waitHide() {
    var n = document.getElementById('fable-wait');
    if (n) n.remove();
    if (_busyTimer) { clearInterval(_busyTimer); _busyTimer = null; }
  }

  function _busyPoll() {
    /* raw fetch: this must NOT count as in-flight or it would keep itself
       alive forever. */
    fetch('/api/busy').then(function (r) { return r.json(); }).then(function (d) {
      if (!document.getElementById('fable-wait')) return;
      _waitShow(d && d.busy
        ? '⏳ waiting — ' + d.note + '. Your request is queued, not stuck.'
        : '⏳ working…');
      /* DELIBERATELY silent: this only ENRICHES a banner that is already
         showing. If /api/busy is unreachable (or predates this build) the
         banner keeps its generic "working…" text — no state is lost and
         nothing the user relies on is hidden. Polls on an interval, so
         reporting each miss would flood the feed for zero information. */
    }).catch(function () { });
  }

  /* USER-INITIATED WORK ONLY — deliberately not every request.
     This counted ALL traffic at first, which was a design error: the dashboard
     runs five background pollers (window 20s x6 calls, logs 3s, skills 4s,
     recent 12s, notifications), so _inflight was almost never zero and the
     banner sat on screen permanently. "working" that is always true is not a
     signal, it is furniture — the banner blindness the rest of this codebase
     is written to avoid — and it kept /api/busy polling every 2s for nothing.
     The banner exists to answer "why is my click still spinning", so only
     writes arm it. Background GETs never do. */
  function _enter() {
    _inflight++;
    if (_waitTimer || _dead) return;
    _waitTimer = setTimeout(function () {
      _waitTimer = null;            // the id is SPENT once it fires; leaving it
      //                               set made _enter early-return forever and
      //                               never re-arm after the first show
      if (_inflight > 0) { _waitShow('⏳ working…'); _busyPoll(); _busyTimer = setInterval(_busyPoll, 2000); }
    }, 1200);                       // under this, a spinner is just noise
  }

  function _exit() {
    _inflight = Math.max(0, _inflight - 1);
    if (_inflight === 0) {
      if (_waitTimer) { clearTimeout(_waitTimer); _waitTimer = null; }
      _waitHide();
    }
  }

  function _showDead() {
    if (_dead) return;
    _dead = true;
    _waitHide();
    _node('fable-dead',
      'position:fixed;inset:0;z-index:9999;background:rgba(12,11,10,.97);' +
      'display:flex;align-items:center;justify-content:center;text-align:center;' +
      'color:#e9e4da;font:14px ui-monospace,SFMono-Regular,Menlo,monospace;padding:40px'
    ).innerHTML =
      '<div style="max-width:520px">' +
      '<div style="font-size:44px;line-height:1;margin-bottom:18px">●</div>' +
      '<div style="font-size:22px;letter-spacing:.02em;margin-bottom:14px">fable is shut down</div>' +
      '<div style="color:#9a9186;line-height:1.7;margin-bottom:22px">Nothing on this page is live. ' +
      'Every panel you can see behind this is the last state before the server stopped.</div>' +
      '<div style="color:#9a9186;line-height:1.7">Start it again from a terminal:</div>' +
      '<div style="margin-top:10px;padding:12px 16px;background:#1b1a18;border:1px solid #3a352d;' +
      'border-radius:8px;display:inline-block;color:#e9e4da">fable serve</div>' +
      '<div style="color:#6f675d;margin-top:20px;font-size:11.5px">This page cannot restart it: ' +
      'the page is served BY that process. A desktop shell could.</div>' +
      '</div>';
  }

  /* A dead SERVER is a fetch rejection (TypeError). An HTTP 500 RESOLVES, so
     an application error can never be mistaken for a stopped process. */
  function _guard(p) {
    return p.catch(function (e) {
      if (e instanceof TypeError) _showDead();
      throw e;
    });
  }

  /* NO _enter/_exit here — see the note above _enter. Reads are overwhelmingly
     background polling, and counting them pinned the wait banner on screen.
     _guard STAYS: a stopped server has to be detected from ordinary polling,
     which is the only traffic there is when the page is just sitting open. */
  function get(path, params) {
    var u = new URL(path, location.origin);
    if (params) Object.entries(params).forEach(function (kv) {
      if (kv[1] != null && kv[1] !== '') u.searchParams.set(kv[0], kv[1]);
    });
    return _guard(fetch(u).then(function (r) { if (!r.ok) throw 0; return r.json(); }));
  }

  function post(path, body) {
    _enter();
    return _guard(fetch(path, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body || {})
    }).then(function (r) { return r.json(); }))
      .catch(function () { return {}; })
      .finally(function () { _exit(); });
  }

  Fable.showStopped = _showDead;      // the kill switch calls this directly,
                                      // rather than waiting for a failed poll

  /* A loader that fails must SAY SO. Every one of these used to end in a bare
     .catch(function () { }) — so a failed fetch left the view holding whatever
     it had, which for several views is build()'s demo seed, with nothing logged
     anywhere. That is the exact failure /api/notifications exists to end:
     "every subsystem this week failed SILENTLY and stayed failed".
     Use as .catch(_lost('/api/rules')). Goes to /api/log -> log_events ->
     /api/notifications -> the bell, the same channel the backend reports on. */
  function _lost(what) {
    return function (e) {
      if (Fable.log) Fable.log('error', 'ui-load',
        what + ' failed to load — the panel is showing stale or seed data: ' +
        (e && e.message || e));
    };
  }
  Fable._lost = _lost;

  /* ── CARDER-DOWN MODAL ────────────────────────────────────────────────
     Shown ONLY when carding cannot continue without a human choice, i.e.
     /api/cards/suggestions reports blocked (no live free model left). NOT for
     a 429, NOT for one retired slug - the rotation exists for those, and ling
     going paid on 2026-08-06 was handled by fallthrough with nobody needing to
     know. A modal that fires on recoverable faults is dismissed reflexively
     within a day, which is the failure every nudge in hook.py guards against.

     Dedup: one showing per distinct CAUSE per browser session. Dismissing does
     not hide a DIFFERENT cause later. */
  function _sugRow(s) {
    var e = s.evidence, badge, ev;
    if (s.tier === 'pinned') badge = 'PINNED';
    else if (s.tested) badge = (e && e.verdict === 'pass') ? 'MEASURED' : 'FAILED A TRIAL';
    else badge = 'UNTESTED';
    /* evidence, never adjectives - and an untested model says so rather than
       sitting silently beside a proven one. */
    ev = e ? (e.cards + ' cards · ' + e.grounded + '% grounded · ' +
              e.survives + '% survives · ' + e.chars + ' chars · ' + e.secs + 's' +
              (e.params ? ' · ' + e.params : ''))
           : 'never trialled on your threads — running it is a guess';
    return '<div style="display:flex;align-items:flex-start;gap:14px;padding:13px 0;' +
      'border-top:1px solid #2b2721">' +
      '<div style="flex:1;min-width:0">' +
      '<div style="color:#e9e4da">' + s.model.replace(':free', '') +
      ' <span style="color:#6f675d;font-size:10.5px;letter-spacing:.06em">' + badge + '</span></div>' +
      '<div style="color:#9a9186;font-size:11.5px;margin-top:4px">' + ev + '</div>' +
      '</div>' +
      '<button data-pin="' + s.model + '" style="flex:none;background:#2a2620;color:#e9e4da;' +
      'border:1px solid #3a352d;border-radius:7px;padding:7px 12px;cursor:pointer;' +
      'font:11.5px ui-monospace,monospace">use this</button></div>';
  }

  function _carderModal(d) {
    var n = _node('fable-carder',
      'position:fixed;inset:0;z-index:9997;background:rgba(12,11,10,.94);' +
      'display:flex;align-items:center;justify-content:center;padding:36px;' +
      'color:#e9e4da;font:13px ui-monospace,SFMono-Regular,Menlo,monospace');
    n.innerHTML =
      '<div style="max-width:660px;width:100%;background:#161514;border:1px solid #3a352d;' +
      'border-radius:12px;padding:26px 28px;max-height:82vh;overflow:auto">' +
      '<div style="font-size:19px;margin-bottom:8px">Carding has stopped</div>' +
      '<div style="color:#9a9186;line-height:1.7;margin-bottom:6px">' + d.cause +
      '. Every model in the rotation is gone from the free tier, so new threads ' +
      'are being indexed but not carded. Recall still works on what is already there.</div>' +
      '<div style="color:#6f675d;font-size:11.5px;margin:16px 0 2px;letter-spacing:.06em">' +
      'SUGGESTIONS, RANKED BY MEASUREMENT</div>' +
      d.suggestions.map(_sugRow).join('') +
      '<div style="display:flex;gap:10px;margin-top:20px">' +
      '<button data-dismiss="1" style="background:transparent;color:#9a9186;' +
      'border:1px solid #3a352d;border-radius:7px;padding:8px 14px;cursor:pointer;' +
      'font:11.5px ui-monospace,monospace">dismiss</button></div></div>';
    n.querySelectorAll('[data-pin]').forEach(function (b) {
      b.onclick = function () {
        post('/api/settings', { carder_model_pin: b.getAttribute('data-pin') })
          .then(function (r) {
            if (r && r.error) { alert(r.error); return; }
            n.remove();
          });
      };
    });
    n.querySelector('[data-dismiss]').onclick = function () {
      try { sessionStorage.setItem('fable-carder-seen', d.cause); } catch (e) { }
      n.remove();
    };
  }

  function _carderCheck() {
    if (_dead) return;
    get('/api/cards/suggestions').then(function (d) {
      if (!d || !d.blocked || !d.suggestions || !d.suggestions.length) return;
      var seen = null;
      try { seen = sessionStorage.getItem('fable-carder-seen'); } catch (e) { }
      if (seen === d.cause) return;         // same cause, already answered
      if (document.getElementById('fable-carder')) return;
      _carderModal(d);
    }).catch(function (e) {
      /* NOT swallowed. This check is the only thing that tells you carding has
         stopped; if IT fails quietly, a dead carder looks exactly like a
         healthy one — the precise failure /api/notifications was built to end.
         A dead server is already covered by the overlay, so only report the
         other cases. */
      if (!_dead && Fable.log) Fable.log('error', 'ui-carder',
        'carder health check failed — a stopped carder will not raise its ' +
        'modal until this recovers: ' + (e && e.message || e));
    });
  }

  Fable.carderCheck = _carderCheck;
  if (typeof window !== 'undefined' && window.document) {
    setTimeout(_carderCheck, 8000);        // after the dashboard has settled
    setInterval(_carderCheck, 300000);     // and every 5 min; the catalogue is
  }                                        // cached server-side, so this is cheap

  /* ── READ: hydrate the component from every GET endpoint ──
     `c` is the DC logic instance. Each mapper overrides demo data in place.
     FIELD            ← ENDPOINT
     c.tasks          ← /api/tasks          c.facts     ← /api/facts
     c.friction       ← /api/friction       c.rules     ← /api/rules?all=1
     c.skills         ← /api/skills         c.triageQ   ← /api/tags/proposed
     c._stats         ← /api/stats          c._projects ← /api/projects
     c._cardHealth    ← /api/cards/health   c._backfill ← /api/backfill
     c._settings      ← /api/settings                                        */
  // ── window-fill loader — the N most-recent substantial sessions' context
  // composition (full + after-prune survivor + per-message segments). Factored to
  // module scope so the active-session poll can refresh it live without re-running
  // the whole hydrate. ──
  var winChunk = { system: 9999, user: 1500, assistant: 3800, 'tool calls': 3000, 'tool output': 8000, thinking: 3400, images: 6000 };
  function winDerive(rows) { var msgs = []; rows.forEach(function (r) { var role = r[0], t = r[1], keep = r[2]; if (t <= 0) return;
    var n = role === 'system' ? 1 : Math.max(2, Math.round(t / (winChunk[role] || 2000))); var per = Math.round(t / n); var sofar = 0;
    for (var i = 0; i < n; i++) { var tok = (i === n - 1 ? t - per * (n - 1) : per); var kept = sofar < keep; if (kept) sofar += tok; msgs.push({ role: role, tok: tok, kept: kept }); } }); return msgs; }
  function winRow(S) {
    return get('/api/context-composition', { session: S.id }).then(function (cc) {
      if (!cc || !cc.slices) return null;
      var k = {}, kp = {}; cc.slices.forEach(function (s) { k[s.key] = s.tokens; kp[s.key] = (s.pruned != null ? s.pruned : s.tokens); });
      var rows = [['system', (k.system || 0) + (k.tools || 0), (kp.system || 0) + (kp.tools || 0)],
                  ['user', k.user || 0, kp.user || 0], ['assistant', k.assistant || 0, kp.assistant || 0],
                  ['tool calls', k.tool_use || 0, kp.tool_use || 0], ['tool output', k.tool_result || 0, kp.tool_result || 0],
                  ['thinking', k.thinking || 0, kp.thinking || 0], ['images', k.images || 0, kp.images || 0]];
      var full = rows.map(function (r) { return [r[0], r[1]]; }), pruned = rows.map(function (r) { return [r[0], r[2]]; });
      // ts: the session's real last_ts (carried in from loadWindow's `sess` entry) — the
      // Prune session-picker's live/cooled badges derive from it (real recency, not a
      // fake i%3 cycle).
      // Forward the liveness fields. This mapper names its keys explicitly, so
      // anything not listed is DROPPED - which is precisely how the original
      // "12m ago · COOLED on a live session" survived a server that was already
      // returning the right answer. Server-correct plus renderer-correct still
      // renders wrong when the transport in between quietly loses the field.
      return { name: S.name, id: S.id, ts: S.ts || '', full: full, pruned: pruned, msgs: winDerive(rows),
               live: !!S.live,
               seconds_since_modified: (S.seconds_since_modified != null
                                        ? S.seconds_since_modified : null),
               cooldown_remaining: S.cooldown_remaining || 0,
               _total: full.reduce(function (a, x) { return a + x[1]; }, 0) };
    }).catch(function () { return null; });
  }
  function loadWindow(c) {
    return get('/api/projects').then(function (ps) {
      // DEDUPE by session_id. /api/projects deliberately lists a session under BOTH
      // its work-project (derived from the files it edited) and its cwd project, so
      // it stays findable either way — the borrowed copy is flagged `visiting`.
      // That is right for the projects view and wrong here: the picker was showing
      // the SAME transcript twice (e.g. 'PINESCRIPT / fable-memory-build' and
      // 'FABLE / fable-memory-build'), two rows that prune one file. 70 sessions
      // are currently double-listed. Keep the OWNER row; a visiting row only wins
      // if no owner row was seen.
      var byId = {};
      (ps || []).forEach(function (p) { (p.sessions || []).forEach(function (s) {
        var sid = String(s.session_id || '');
        if (!sid) return;
        var prev = byId[sid];
        if (prev && !prev._visiting) return;          // already have the owner
        // live / seconds_since_modified: the FILE's real mtime, stamped per
        // session by /api/projects. `ts` is the INDEXED timestamp, which only
        // advances when the Stop hook fires and so lags minutes during a long
        // turn - deriving the badge from it is what made a session Claude was
        // writing to read "12m ago · COOLED". Every row needs this, not just
        // the selected one: per-session analyze cannot answer for a list.
        var e = { id: s.session_id, ts: s.last_ts || '', project: p.project,
                  live: !!s.live,
                  seconds_since_modified: (s.seconds_since_modified != null
                                           ? s.seconds_since_modified : null),
                  cooldown_remaining: s.cooldown_remaining || 0,
                  title: s.title || sid.slice(0, 8), tokens: s.est_tokens || 0,
                  _visiting: !!s.visiting,
                  name: (p.project + ' · ' + (s.title || sid.slice(0, 8))).slice(0, 42) };
        if (prev && prev._visiting && e._visiting) return;   // keep the first visiting
        byId[sid] = e; }); });
      var sess = [], all = [];
      Object.keys(byId).forEach(function (sid) {
        var e = byId[sid];
        all.push(e);
        if (e.tokens > 5000) sess.push(e); });
      var byTs = function (a, b) { return (b.ts || '').localeCompare(a.ts || ''); };
      all.sort(byTs); sess.sort(byTs);
      // The FULL session list, kept for the Prune search. It rides along free on the
      // /api/projects response we already have; the DETAILED list below stays capped
      // because every entry there costs one /api/context-composition round-trip.
      c.allSessions = all;
      sess = sess.slice(0, 6);
      // _winReady: real sessions resolved. build() seeds THREE invented sessions
      // ('sled-zigzag · pivot-detector', …) with no ids, and they render in
      // Overview's window panel, the Prune session picker AND the Editor session
      // picker. Nothing may show until this flag is up; an empty answer publishes
      // an empty list (and a null budget) rather than leaving the seed behind.
      var settle = function (wins) {
        c.winSessions = wins;
        c.win = wins.length
          ? { budget: Math.max.apply(null, wins.map(function (w) { return w._total; })) || 200000,
              full: wins[0].full, pruned: wins[0].pruned }
          : null;
        c._winReady = true; c.forceUpdate();
      };
      if (!sess.length) { settle([]); return; }
      // Per-session catch, NOT one Promise.all that all-or-nothings. A single
      // unreadable session used to reject the whole batch; the outer .catch
      // then swallowed it and settle() never ran, so _winReady stayed false -
      // the window panel sat on its loading state and the Prune and Editor
      // pickers kept showing build()'s three INVENTED sessions, which the
      // comment above says must never be visible.
      //
      // Degrading to a missing row is right; degrading SILENTLY is not. Each
      // failure is named into the real log feed (/api/log -> log_events ->
      // /api/notifications -> the bell), because a row that vanishes with
      // nobody told is the same class of bug as the one being fixed here.
      var lost = [];
      return Promise.all(sess.map(function (s) {
        return Promise.resolve().then(function () { return winRow(s); })
          .catch(function (e) {
            lost.push((s && (s.session_id || s.id) || '?'));
            return null;
          });
      })).then(function (wins) {
        if (lost.length && Fable.log) Fable.log('error', 'ui-window',
          lost.length + ' session(s) failed to load their composition: ' +
          lost.join(', ') + ' — the picker is showing the rest');
        wins = wins.filter(Boolean);
        // Carry over any session the user found by searching and loaded on demand:
        // this runs again every 20s on Overview and would otherwise drop it out from
        // under a live Prune selection.
        var have = {}; wins.forEach(function (w) { have[w.id] = 1; });
        (c.winSessions || []).forEach(function (w) { if (w && w._lazy && w.id && !have[w.id]) wins.push(w); });
        settle(wins);
      });
    }).catch(function (e) {
      /* Pre-existing bare `.catch(function () {})`. It is what made the
         all-or-nothing fan-out above invisible for as long as it existed: the
         batch rejected, this ate it, settle() never ran, and the pickers sat on
         invented sessions with nothing logged anywhere. Report it, and publish
         an EMPTY list rather than leaving the demo seed standing - an empty
         picker is honest, three fabricated sessions are not. */
      if (Fable.log) Fable.log('error', 'ui-window',
        'the window/session load failed: ' + (e && e.message || e));
      settle([]);
    });
  }
  // Prune search — load ONE searched-for session's composition on demand and select
  // it. The detailed list is the 6 most-recent substantial sessions because each one
  // is a separate /api/context-composition call; anything older was simply
  // unreachable from the picker. This pays for exactly the one the user asked for.
  function loadWindowSession(c, S) {
    if (!S || !S.id) return;
    var cur = c.winSessions || [];
    for (var i = 0; i < cur.length; i++) {          // already loaded — just select it
      if (cur[i] && cur[i].id === S.id) {
        c._winLoadErr = null;
        if (c.setState) c.setState({ prSession: i, pruneSel: [] }); else if (c.forceUpdate) c.forceUpdate();
        return;
      }
    }
    if (c._winLoading === S.id) return;
    c._winLoading = S.id; c._winLoadErr = null;
    if (c.forceUpdate) c.forceUpdate();
    return winRow(S).then(function (w) {
      c._winLoading = null;
      if (!w) { c._winLoadErr = S.id; if (c.forceUpdate) c.forceUpdate(); return; }
      w._lazy = true;
      c.winSessions = (c.winSessions || []).concat([w]);
      // keep the shared window budget honest — an on-demand session can be the
      // biggest one loaded, and the Overview bars are drawn against this budget.
      // c.win is null when no substantial session resolved, so a searched-for one
      // becomes the reference window rather than leaving the panels budget-less.
      if (!c.win) c.win = { budget: w._total || 200000, full: w.full, pruned: w.pruned };
      else if (w._total > (c.win.budget || 0)) c.win.budget = w._total;
      if (c.setState) c.setState({ prSession: c.winSessions.length - 1, pruneSel: [] });
      else if (c.forceUpdate) c.forceUpdate();
    }).catch(function () { c._winLoading = null; c._winLoadErr = S.id; if (c.forceUpdate) c.forceUpdate(); });
  }

  // One merge for all five triage browse kinds (friction · lessons · gotchas · drops
  // · proposed tags). Each records the REAL per-kind total — the queue itself is a
  // bounded working set, so the dial and ledger stay fast — then replaces just that
  // kind's slice of the queue, leaving the other four alone. An empty list is left
  // alone deliberately: a failed or empty fetch must not wipe a kind that a previous
  // pass populated. Only the per-item mapping differs between the five, so that is
  // the one thing passed in.
  function mergeTriage(c, kind, items, total, map) {
    c._kindTotals = c._kindTotals || {};
    c._kindTotals[kind] = total;
    if (!items.length) return;
    c.triageQ = (Array.isArray(c.triageQ) ? c.triageQ : [])
      .filter(function (x) { return x.kind !== kind; })
      .concat(items.map(map));
  }
  // shared card → thread shape (one mapper for this.threads AND the live this.recent).
  // carries session (t.session_id from api_cards' join) so per-thread panels that need
  // the live session id (e.g. Vault's token-composition) don't have to re-fetch it.
  function mapCard(k) {
    var days = k.first_ts ? Math.max(0, Math.round((Date.now() - new Date(k.first_ts)) / 86400000)) : 0;
    var tags = k.tags; if (typeof tags === 'string') { try { tags = JSON.parse(tags); } catch (e) { tags = []; } }
    return { id: k.prompt_id, title: k.title || '(untitled)', type: k.type || 'workflow', model: k.model || '',
             project: k.project || '—', tokens: k.est_tokens || 0, turns: k.turn_count || 0,
             grade: k.grade || 'B', outcome: k.outcome || '', tags: Array.isArray(tags) ? tags : [], score: k.est_tokens || 0, days: days,
             session: k.session_id || null };
  }
  // shared task mapper — used by the /api/tasks hydrate AND the cluster drill-down.
  function mapTask(t) {
    var days = t.days != null ? t.days
             : (t.ts ? Math.max(0, Math.round((Date.now() - new Date(t.ts)) / 86400000)) : 0);
    return { id: t.id || t.task_id, subject: t.subject || t.title || 'task', status: t.status || 'pending',
             priority: t.priority, project: t.project || '—', days: days,
             source: t.source || 'task', prompt_id: t.prompt_id || t.session || null, done: t.status === 'completed' };
  }
  // shared rule mapper — read_rules' REAL fields (id/display_text/occurrence_count/
  // session_count); used by the /api/rules hydrate AND the post-defragment refresh.
  function mapRule(r) {
    return { id: r.id, text: r.display_text || r.canonical_text || '',
             status: r.status || 'candidate', seen: r.occurrence_count || 0,
             sessions: r.session_count || 0, scope: r.scope || 'global',
             source: r.source || 'directive', project: r.project || '' };
  }
  // re-fetch the rules list (after a triage or a defragment merge) so the page
  // reflects the new clustering without a full hydrate.
  function loadRules(c) {
    return get('/api/rules').then(function (d) {
      var arr = Array.isArray(d) ? d : (d && (d.rules || d.all)) || [];
      if (arr.length) { c.rules = arr.map(mapRule); if (c.forceUpdate) c.forceUpdate(); }
    }).catch(_lost('/api/rules'));
  }
  // Prune — the SELECTED session's REAL per-category savings + live-cooldown status,
  // exactly the original dashboard's /api/prune/analyze chain. Memoized per session;
  // default-ticks the slimmer's default-ON categories (dup_reads/superseded/thinking).
  // RECEIPTS — the SHA-256 audit trail over every destructive op, and the only
  // route to the drift-gated undo. Both /api/receipts and /api/receipts/undo
  // existed server-side but were called by NEITHER dashboard, so the surgery
  // toast promised "reversible" while the undo was reachable only by curl.
  function loadReceipts(c) {
    return get('/api/receipts', { limit: 40 }).then(function (d) {
      c._receipts = (d && d.receipts) || [];
      c._receiptsReady = true;
      if (c.forceUpdate) c.forceUpdate();
    }).catch(function () { c._receiptsReady = true; });
  }

  // SURGERY DRY RUN. Also read-only. The number that matters here is
  // chain_valid: surgery re-parents the message chain around the threads it
  // removes, and if that leaves a dangling parentUuid the apply REFUSES. V1
  // surfaced this before offering the button; V2 did not, so the only way to
  // discover a surgery was impossible was to attempt it and read the error.
  function planSurgery(c, session, drops) {
    if (!session || !drops || !drops.length) {
      c._surgPlan = null; c._surgPlanErr = '';
      if (c.forceUpdate) c.forceUpdate();
      return Promise.resolve(null);
    }
    return post('/api/surgery/plan', { session: session, drops: drops }).then(function (r) {
      c._surgPlan = (r && !r.error) ? r : null;
      c._surgPlanErr = (r && r.error) ? String(r.error) : '';
      if (c.forceUpdate) c.forceUpdate();
      return r;
    }).catch(function () {
      c._surgPlan = null; c._surgPlanErr = 'plan failed';
      if (c.forceUpdate) c.forceUpdate();
      return null;
    });
  }

  // DRY RUN. /api/prune/plan is read-only: it itemises what a deep prune WOULD
  // reclaim without writing anything. V1 runs it and shows the report before
  // revealing its apply button; V2 went straight to the rewrite. Now V2 shows
  // the same numbers first, so "deep prune" stops being a blind click.
  function loadPrunePlan(c, sessionId) {
    if (!sessionId || c._planLoading === sessionId) return;
    c._planLoading = sessionId;
    return post('/api/prune/plan', { session: sessionId }).then(function (d) {
      c._planLoading = null;
      c._prunePlan = (d && !d.error) ? Object.assign({ session: sessionId }, d) : null;
      if (c.forceUpdate) c.forceUpdate();
    }).catch(function () { c._planLoading = null; });
  }

  function loadPruneAnalyze(c, sessionId) {
    if (!sessionId || c._praLoading === sessionId) return;
    c._praLoading = sessionId;
    return get('/api/prune/analyze', { session: sessionId }).then(function (d) {
      c._praLoading = null;
      if (!d || d.error) {
        c._pruneAnalyze = { session: sessionId, categories: [], error: (d && d.error) || 'analyze failed' };
        if (c.forceUpdate) c.forceUpdate(); return;
      }
      var cats = d.categories || [];
      // fetched_at: the cooldown is a countdown, and this response is a snapshot of
      // it. Without a stamp the UI froze at whatever second the fetch happened to
      // land on — a live session read "unlocks in 41s" until you reloaded the page.
      // The DC ticks the remainder down from this stamp and re-analyzes at zero.
      c._pruneAnalyze = { session: sessionId, categories: cats, error: null,
                          reclaimable_tokens: d.reclaimable_tokens || 0,
                          fetched_at: Date.now(),
                          active: !!d.active, cooldown_remaining: d.cooldown_remaining || 0,
                          // seconds_since_modified is the FILE's real mtime age.
                          // The session list's own timestamp is the INDEXED one,
                          // which only advances when the Stop hook fires and so
                          // lags minutes during a long turn - a session being
                          // written right now read "12m ago - COOLED". Dropping
                          // this field here is why that stayed broken after the
                          // DC was taught to prefer it.
                          seconds_since_modified: (d.seconds_since_modified != null
                                                   ? d.seconds_since_modified : null) };
      var defs = cats.filter(function (x) { return x.default; }).map(function (x) { return x.key; });
      if (c.setState) c.setState({ pruneSel: defs }); else if (c.forceUpdate) c.forceUpdate();
    }).catch(function () {
      c._praLoading = null;
      c._pruneAnalyze = { session: sessionId, categories: [], error: 'analyze failed' };
      if (c.forceUpdate) c.forceUpdate();
    });
  }
  // Vault — REAL per-thread copy history across sealed generations ← /api/generations
  // (api_generations: records[] each with copies[] {file_id,label,generation,length},
  // plus a generations[] aggregate {file_id,label,generation,immutable,records,bytes}).
  // Reversed to most-recent-first (live sorts last from the server since its synthetic
  // generation number is huge — see indexer._generation_of). Memoized per prompt_id,
  // like loadPruneAnalyze memoizes per session, so re-selecting a thread doesn't refetch.
  // Each record's per-generation cell is 'full' | 'pruned' | 'absent' — 'pruned' when a
  // generation's copy is shorter than the record's best (fullest) known length, 'absent'
  // when that generation has no copy of this uuid at all.
  function loadVault(c, promptId) {
    if (!promptId) return;
    c._vaultCache = c._vaultCache || {};
    var hit = c._vaultCache[promptId];
    if (hit) {
      c.vaultGens = hit.vaultGens; c.vaultGenInfo = hit.vaultGenInfo; c.vault = hit.vault;
      c._vaultPid = promptId;
      if (c.forceUpdate) c.forceUpdate();
      return;
    }
    if (c._vaultLoading === promptId) return;
    c._vaultLoading = promptId;
    return get('/api/generations', { id: promptId }).then(function (d) {
      c._vaultLoading = null;
      var gens = (d && Array.isArray(d.generations)) ? d.generations.slice().reverse() : [];
      var vaultGens = gens.map(function (g) { return g.label; });
      var vaultGenInfo = gens.map(function (g) {
        return { label: g.label, bytes: g.bytes || 0, records: g.records || 0, immutable: !!g.immutable };
      });
      var recs = (d && Array.isArray(d.records)) ? d.records : [];
      var vault = recs.map(function (r) {
        var byFile = {};
        (r.copies || []).forEach(function (cp) { byFile[cp.file_id] = cp; });
        var best = r.best_length || 0;
        var copies = gens.map(function (g) {
          var cp = byFile[g.file_id];
          if (!cp) return 'absent';
          return (best && cp.length < best) ? 'pruned' : 'full';
        });
        return { uuid: r.uuid, type: r.type, role: r.role, ts: r.ts, threadId: promptId, pid: promptId, copies: copies };
      });
      var entry = { vaultGens: vaultGens, vaultGenInfo: vaultGenInfo, vault: vault };
      c._vaultCache[promptId] = entry;
      c.vaultGens = vaultGens; c.vaultGenInfo = vaultGenInfo; c.vault = vault; c._vaultPid = promptId;
      if (c.forceUpdate) c.forceUpdate();
    }).catch(function () {
      c._vaultLoading = null;
      var empty = { vaultGens: [], vaultGenInfo: [], vault: [] };
      c._vaultCache[promptId] = empty;
      c.vaultGens = []; c.vaultGenInfo = []; c.vault = []; c._vaultPid = promptId;
      if (c.forceUpdate) c.forceUpdate();
    });
  }
  // Vault — token composition of the selected thread's session ← /api/context-composition,
  // the SAME endpoint the Prune/Window panels use (winRow above). Memoized per session id.
  function loadVaultComposition(c, session) {
    if (!session || c._vaultCompSession === session) return;
    c._vaultCompSession = session;
    return get('/api/context-composition', { session: session }).then(function (d) {
      var rows = (d && Array.isArray(d.slices)) ? d.slices.filter(function (s) { return (s.tokens || 0) > 0; }) : [];
      c._vaultComp = { session: session, slices: rows };
      if (c.forceUpdate) c.forceUpdate();
    }).catch(function () {
      c._vaultComp = { session: session, slices: [] };
      if (c.forceUpdate) c.forceUpdate();
    });
  }
  // Activity — REAL event feed from /api/logs (was a synthetic _mkEvent generator).
  // Full load seeds logEvents/logsOps/logsAtt; pollLogs tails ?since=<epoch>.
  function _mapLogEvent(e) {
    return { epoch: e.epoch || 0, level: e.level || 'info', event: e.event || '',
             detail: e.detail || '', session: e.session || null, source: e.source || '' };
  }
  function loadLogs(c) {
    return get('/api/logs').then(function (d) {
      if (!d) return;
      if (Array.isArray(d.events)) {
        c.logEvents = d.events.map(_mapLogEvent);
        c._logEpoch = c.logEvents.reduce(function (m, e) { return e.epoch > m ? e.epoch : m; }, 0);
      }
      if (Array.isArray(d.ops)) {
        c.logsOps = d.ops.map(function (o) { return { kind: o.kind, detail: o.detail, ts: o.ts }; });
      }
      if (Array.isArray(d.attempts)) {
        c.logsAtt = d.attempts.map(function (a) {
          return { ok: !!a.ok, provider: a.provider, model: a.model, reason: a.reason, ts: a.ts };
        });
      }
      if (c.forceUpdate) c.forceUpdate();
    }).catch(_lost('/api/logs'));
  }
  function pollLogs(c) {
    var since = c._logEpoch || 0;
    return get('/api/logs', { since: since }).then(function (d) {
      if (!d || !Array.isArray(d.events) || !d.events.length) return;
      var fresh = d.events.map(_mapLogEvent).filter(function (e) { return e.epoch > since; });
      if (!fresh.length) return;
      fresh.sort(function (a, b) { return b.epoch - a.epoch; });
      c.logEvents = fresh.concat(c.logEvents || []);
      if (c.logEvents.length > 400) c.logEvents.length = 400;
      c._logEpoch = fresh[0].epoch;
      c._logNew = fresh.length;
      if (c.forceUpdate) c.forceUpdate();
      /* DELIBERATELY silent, unlike every LOADER (which now reports via _lost).
         This is a `since`-keyed TAIL on an interval: a failed tick loses
         nothing - the next one re-requests from the same epoch - and it
         self-heals. Reporting would post an error INTO the very feed this
         reads, once per tick for as long as the fault lasts, burying the real
         entries under noise. That is the "checker that cries wolf" failure.
         Silence here is a decision with a reason, not an oversight. */
    }).catch(function () { });
  }
  // Graph — REAL /api/graph v3 (typed nodes + real edges) into the DC constellation
  // renderer, replacing the synthetic threads-only ring. Client lens (gTypeOn/gLevelOn)
  // filters in-place, so we fetch ALL types once (no re-fetch on toggle).
  function loadGraph(c, session) {
    return get('/api/graph', { types: 'thread,file,decision,entity,lesson,gotcha,project,rule',
                               levels: 'down,up,peer', cap: 300, session: session || '' }).then(function (d) {
      if (!d || !Array.isArray(d.nodes)) return;
      var byId = {};
      var nodes = d.nodes.map(function (n, i) {
        var pid = n.group === 'thread' ? (n.ref || String(n.id).split(':').slice(1).join(':')) : null;
        var deg = n.df || 0;
        var r = n.group === 'thread' ? Math.min(15, 5 + Math.sqrt((deg * 40) / 60)) : 4 + Math.min(9, deg);
        var a = i / d.nodes.length * Math.PI * 2, rad = 120 + (i % 5) * 30;
        var o = { id: n.id, type: n.group, label: n.label || n.id, ref: n.ref || null, pid: pid,
                  df: deg, tokens: deg * 400, project: null, r: r,
                  x: 380 + Math.cos(a) * rad, y: 280 + Math.sin(a) * rad, vx: 0, vy: 0 };
        byId[n.id] = o; return o;
      });
      var links = (d.links || []).map(function (l) {
        var a = byId[l.source], b = byId[l.target];
        if (!a || !b) return null;
        return { a: a, b: b, cite: (l.kind === 'citation' || l.kind === 'decided' || l.kind === 'cite'),
                 w: (l.weight || 1), level: (l.level || 'down') };
      }).filter(Boolean);
      // derive per-node project from edges to project nodes (belongs/up), so the
      // project filter + the well-clustering work on the real graph (api_graph nodes
      // carry no project field — the project structure lives in the project NODES + edges).
      nodes.forEach(function (n) { if (n.type === 'project') n.project = n.label; });
      links.forEach(function (l) {
        if (l.a.type === 'project' && l.b.type !== 'project') l.b.project = l.a.label;
        else if (l.b.type === 'project' && l.a.type !== 'project') l.a.project = l.b.label;
      });
      var counts = {}; nodes.forEach(function (n) { counts[n.type] = (counts[n.type] || 0) + 1; });
      if (!nodes.length) return;
      // keep meta: it carries {shown, total, cap}. The view renders a CAPPED
      // slice (220 of ~14.8k by default) and said nothing about it, so the
      // picture read as "your memory" when it is a sample of it.
      c.gMeta = d.meta || null;
      c.gNodes = nodes; c.gLinks = links; c.gCounts = counts;
      c._anchors = null; if (c._graphAnchors) c._graphAnchors();   // rebuild wells from the REAL projects (drop stale demo wells)
      if (c.reheat) c.reheat();                                     // re-energize the layout to re-cluster
      if (c.forceUpdate) c._graphReady = true;      // real graph landed; before this the
      // view would render build()'s fabricated constellation
      c.forceUpdate();
    }).catch(_lost('/api/graph'));
  }
  // cluster drill-down: fetch one project's tasks in a [lo,hi) day-window when a
  // volume circle is clicked, so the full ~12k ledger never ships (capped server-side).
  function loadTaskCluster(c, proj, lo, hi) {
    if (!proj) { c._taskCluster = null; if (c.forceUpdate) c.forceUpdate(); return; }
    return get('/api/tasks', { project: proj, lo: lo, hi: hi }).then(function (d) {
      c._taskCluster = (d && d.tasks ? d.tasks : []).map(mapTask);
      if (c.forceUpdate) c.forceUpdate();
    }).catch(_lost('/api/tasks (cluster)'));
  }
  // Time-travel diff: fetch the collapsed line-diff for one version pair on demand
  // (the page no longer ships per-version content). Memoized per (path,a,b) so the
  // render loop fires it once, not every frame.
  function loadFtDiff(c, path, a, b) {
    var key = path + '|' + a + '|' + b;
    if (c._ftDiffKey === key) return;
    c._ftDiffKey = key;
    return get('/api/ftdiff', { path: path, a: a, b: b }).then(function (d) {
      c._ftDiff = { key: key, rows: (d && d.rows) || [], nAdd: (d && d.nAdd) || 0, nDel: (d && d.nDel) || 0 };
      if (c.forceUpdate) c.forceUpdate();
    }).catch(function () { c._ftDiff = { key: key, rows: [], nAdd: 0, nDel: 0 }; });
  }
  // lazy per-file load: the Time-travel picker ships file names only; reconstruct
  // ONLY the file the user opens (memoized — a file loads once).
  function loadFileVersions(c, idx, path) {
    if (!c.files || !c.files[idx]) return;
    var f = c.files[idx];
    if (f._loading || (f.vers && f.vers.length)) return;
    f._loading = true;
    return get('/api/fileversions', { path: path }).then(function (d) {
      f.vers = (d && d.vers) || []; f.story = (d && d.story) || []; f._loading = false;
      if (c.forceUpdate) c.forceUpdate();
    }).catch(function () { f._loading = false; });
  }
  // Context Editor — load one session's REAL turn spine from /api/curate/timeline,
  // grouped into threads (for Surgery) with keepable turns (for Aperture). Memoized
  // per session. Titles come from the card index; the first turn's preview is the
  // fallback. Each turn carries its uuid so Aperture can send a real focus set.
  function loadCurate(c, session) {
    if (!session || c._edSession === session) return;
    c._edSession = session; c._edReady = false;
    return get('/api/curate/timeline', { session: session }).then(function (d) {
      var rows = Array.isArray(d) ? d : (d && d.rows) || [];
      var titleOf = {}; (c.threads || []).forEach(function (t) { titleOf[t.id] = t; });
      var threads = [], tmap = {}, turns = [], walls = [];
      rows.forEach(function (r) {
        if (r.is_wall || r.is_summary) {
          if (!walls.length || walls[walls.length - 1] !== threads.length) walls.push(threads.length);
          return;
        }
        var pid = r.thread || 'session';
        if (!(pid in tmap)) {
          var card = titleOf[pid];
          tmap[pid] = threads.length;
          threads.push({ id: pid, title: (card && card.title) || (r.preview || '').replace(/\s+/g, ' ').trim().slice(0, 54) || 'thread', type: (card && card.type) || 'workflow' });
        }
        turns.push({ i: turns.length, thread: pid, kind: r.kind, preview: (r.preview || '').slice(0, 240), tokens: r.tokens || 0, uuid: r.uuid });
      });
      if (turns.length) {
        c.edThreads = threads; c.edTurns = turns; c.edWalls = walls;
        // real focus budget = this session's actual total tokens (was a hardcoded 8000)
        c.edBudget = turns.reduce(function (a, t) { return a + (t.tokens || 0); }, 0) || c.edBudget;
      }
      c._edReady = true;
      if (c.forceUpdate) c.forceUpdate();
    }).catch(function () { c._edReady = true; if (c.forceUpdate) c.forceUpdate(); });
  }
  // Time-travel file list — served from the server's background-built cache. While
  // ready=false (the one-time vault scan is running) we keep the UI in a loading
  // state (never the demo seed) and retry until the list lands.
  function loadFileList(c) {
    return get('/api/filetimeline').then(function (d) {
      var files = (d && Array.isArray(d.files)) ? d.files : [];
      if (files.length) c.files = files.map(function (f) {
        return { path: f.path, project: f.project || '—', edits: f.edits || 0, vers: [], story: [] };
      });
      c._filesReady = !!(d && d.ready);
      if (c.forceUpdate) c.forceUpdate();
      if (!c._filesReady) setTimeout(function () { loadFileList(c); }, 2000);
    }).catch(function () { setTimeout(function () { loadFileList(c); }, 3000); });
  }
  // Settings — which OpenRouter models are FREE right now ← /api/models/free. The
  // server reads the live catalogue and filters on PRICE (not on a ':free' suffix),
  // so a slug that quietly went paid can never be offered here — and chat() would
  // refuse it anyway (fable never spends money on its own).
  // Fetched once on entering Settings; force=1 re-reads after a transient
  // offline/rate-limited answer. The endpoint's own `error` is carried through
  // VERBATIM so an empty dropdown can never masquerade as "no free models exist".
  function loadFreeModels(c, force) {
    if (c._freeModelsLoading) return;
    if (c._freeModels && !force) return;
    c._freeModelsLoading = true;
    return get('/api/models/free').then(function (d) {
      c._freeModelsLoading = false;
      c._freeModels = { models: (d && Array.isArray(d.models)) ? d.models : [],
                        fetched_at: (d && d.fetched_at) || null,
                        error: (d && d.error) || null };
      if (c.forceUpdate) c.forceUpdate();
    }).catch(function () {
      c._freeModelsLoading = false;
      c._freeModels = { models: [], fetched_at: null,
                        error: 'could not reach fable at /api/models/free' };
      if (c.forceUpdate) c.forceUpdate();
    });
  }
  // live last-20 (recency-ordered) for the Relevance Field's idle mode — the recall
  // view polls this so new threads land in real time without re-pulling the spine.
  function loadRecent(c) {
    return get('/api/cards', { limit: 20 }).then(function (d) {
      var a = Array.isArray(d) ? d : (d.cards || []);
      if (a.length) { c.recent = a.map(mapCard); c.forceUpdate(); }
    }).catch(_lost('/api/cards (recent)'));
  }

  function hydrate(c) {
    /* debug logging — on by default during wiring; silence with
       localStorage.setItem('fable_debug','0'). Shows every endpoint ✓/✗ + shape. */
    var DBG = function () { try { return localStorage.getItem('fable_debug') !== '0'; } catch (e) { return true; } };
    var shape = function (d) { return Array.isArray(d) ? d.length + ' items'
      : (d && typeof d === 'object') ? Object.keys(d).slice(0, 6).join(',') : String(d); };
    var logEvent = function (level, event, detail) {   // → fable's real log feed
      try { fetch('/api/log', { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ source: 'ui', level: level, event: event, detail: String(detail).slice(0, 480) }) }).catch(function () {}); } catch (e) {}
    };
    // PROGRESSIVE RENDER. hydrate() is one Promise.all with a single forceUpdate
    // at the end, so nothing painted until the SLOWEST of ~23 endpoints settled —
    // measured at 4.16s for the full set, and growing with the corpus. Worse, any
    // one slow endpoint froze every unrelated page (a cold /api/benchmark once
    // held the whole dashboard for minutes).
    // Each response now repaints as it lands. The updates are COALESCED into one
    // per animation frame: 23 immediate forceUpdates would re-run build() — which
    // computes every view — 23 times, trading a slow first paint for a janky one.
    var _pending = false;
    var paint = function () {
      if (_pending || !c.forceUpdate) return;
      _pending = true;
      var run = function () { _pending = false; try { c.forceUpdate(); } catch (e) {} };
      if (typeof requestAnimationFrame === 'function') requestAnimationFrame(run);
      else setTimeout(run, 16);
    };
    // ── BOOT COST. hydrate pulls 25 endpoints / ~2.0 MB before the page is
    // usable, whichever view you opened. Overview needs nine of them; the other
    // sixteen carry the weight (cards 577 KB, tasks 397 KB, timeline 246 KB,
    // logs 115 KB, friction 107 KB) and feed views you may never visit.
    //
    // CORE blocks the first paint. The rest is queued and drained the moment
    // core settles, so nothing is lost and no view is left on demo seed - the
    // heavy fetches just stop standing between you and an interactive page.
    // The mapper and paint() are identical either way; a deferred response
    // behaves exactly as before, only later.
    var CORE = { '/api/stats': 1, '/api/projects': 1, '/api/backfill': 1,
                 '/api/notifications': 1, '/api/proxy': 1, '/api/settings': 1,
                 '/api/mute': 1, '/api/embeddings': 1, '/api/cards/health': 1 };
    var _queued = [];
    var _fetch = function (p, q, map) {
      return get(p, q).then(function (d) {
        if (d && !d.error) { map(d); paint(); if (DBG()) console.log('%c[fable] ✓ ' + p, 'color:#2f865f', shape(d)); }
        else { if (DBG()) console.warn('[fable] ✗ ' + p + ' →', (d && d.error) || 'empty'); logEvent('warn', 'ui-hydrate', p + ' → ' + ((d && d.error) || 'empty')); }
      }).catch(function (e) { if (DBG()) console.warn('[fable] ✗ ' + p + ' (network)', e); logEvent('error', 'ui-hydrate', p + ' failed'); });
    };
    var tryGet = function (p, q, map) {
      if (CORE[p]) return _fetch(p, q, map);
      _queued.push(function () { return _fetch(p, q, map); });
      return Promise.resolve();          // must not block the first paint
    };
    // Drained on the frame after core settles. Named hook so a view that needs
    // its data sooner can pull the queue forward.
    Fable._drainDeferred = function () {
      var q = _queued; _queued = [];
      q.forEach(function (run) { try { run(); } catch (e) {} });
      return q.length;
    };
    Fable._dbg = DBG; Fable.log = logEvent;  // reused by the custom mappers below
    // Kill demo triage/vocab seeds up front — a genuinely-empty corpus OR a failed
    // fetch (swallowed by tryGet's catch) must never leave fabricated friction/
    // lessons/gotchas/vocab on screen; each block below repopulates from real data.
    c.triageQ = []; c.knownVocab = [];
    return Promise.all([
      // _statsReady: a real /api/stats answer landed. Until then Telemetry's RAW
      // counts, the derived ratios, storage economics and the card-type composition
      // must show a loading state — they used to fall back to hardcoded corpus
      // figures that were indistinguishable from measured ones.
      tryGet('/api/stats', null, function (s) { c._stats = s; c._cardTypes = s.card_types || {}; c._statsReady = true; }),
      // _projectsReady: a real response landed — until then the Overview project
      // ticker must show a loading state, never build()'s demo project seed.
      tryGet('/api/projects', null, function (ps) { if (Array.isArray(ps) && ps.length) c._projects = ps; c._projectsReady = true; }),
      tryGet('/api/tasks', null, function (d) {
        var a = Array.isArray(d) ? d : (d.tasks || []);
        if (a.length) c.tasks = a.map(mapTask);
        if (d && d.stats) c._taskStats = d.stats;     // exact counts (full ledger)
        if (d && d.lanes) c._taskLanes = d.lanes;     // per-project weekly volumes
        c._tasksReady = true;   // a real response landed — safe to stop showing the demo seed
      }),
      // Replaced unconditionally (not `if (a.length)`) so a genuinely-empty facts
      // table empties the list instead of leaving build()'s two invented facts on
      // the Settings page; _factsReady separates "none remembered" from "not loaded".
      tryGet('/api/facts', null, function (d) {
        var a = Array.isArray(d) ? d : (d.facts || []);
        c.facts = a.map(function (f) { return { id: f.id, fact: f.fact || f.text || String(f), project: f.project || '—' }; });
        c._factsReady = true;
      }),
      // Triage browse kinds — feed the queue with REAL lessons/gotchas/friction/drops
      // (each carrying its source prompt_id for open-thread). _kindTotals holds the REAL
      // per-kind total; the queue is a bounded working set so the dial/ledger stay fast.
      tryGet('/api/friction', null, function (d) {
        var a = (d && d.friction) || [];
        mergeTriage(c, 'friction', a, (d && d.total) || a.length, function (f, i) {
          return { kind: 'friction', fam: f.kind || 'friction', value: f.snippet, n: 1, proj: f.project || '—', prompt_id: f.prompt_id, id: 'fri' + i };
        });
      }),
      tryGet('/api/lessons', null, function (d) {
        var a = (d && d.lessons) || [];
        mergeTriage(c, 'learning', a, (d && d.total) || a.length, function (l, i) {
          return { kind: 'learning', fam: 'lesson', value: l.value, n: l.n || 1, proj: l.project || '—', prompt_id: l.prompt_id, id: 'les' + i };
        });
      }),
      tryGet('/api/gotchas', null, function (d) {
        var a = (d && d.gotchas) || [];
        mergeTriage(c, 'gotcha', a, (d && d.total) || a.length, function (g, i) {
          return { kind: 'gotcha', fam: 'gotcha', value: g.value, n: g.n || 1, proj: g.project || '—', prompt_id: g.prompt_id, id: 'got' + i };
        });
      }),
      // real drop pile + gate stream ← card_drops (browse-only, open-thread).
      // the queue takes the first 200, but the TOTAL is the full pile.
      tryGet('/api/drops', null, function (d) {
        var a = (d && d.drops) || []; c.triageDismissed = [];
        mergeTriage(c, 'drop', a.slice(0, 200), (d && d.total) || a.length, function (x, i) {
          return { kind: 'drop', fam: x.field, value: x.value, n: x.threads || 1, proj: x.project || '—', prompt_id: x.prompt_id, id: 'drp' + i };
        });
        c.triageDrops = a.map(function (x) {
          return { field: x.field, value: x.value, reason: x.reason, threads: x.threads || 1, prompt_id: x.prompt_id };
        });
        c._dropsReady = true;   // real pile landed — the drop panel can stop loading
      }),
      tryGet('/api/cards/health', null, function (h) {
        if (h && h.attempts) c._cardHealth = h;
        // provider success bars (Telemetry) — replaced unconditionally so an empty
        // `by` empties the list rather than leaving build()'s three invented
        // providers (openrouter 93% / anthropic 94% / claude-cli 81%) on screen.
        c.providers = (h && Array.isArray(h.by))
          ? h.by.map(function (b) { return { provider: b.provider, model: b.model, rate: Math.round(b.success_rate || 0) }; })
          : [];
        c._providersReady = true;
        if (h && Array.isArray(h.recent))                     // Activity card-attempts feed
          c.logsAtt = h.recent.map(function (a) { return { ok: !!a.ok, ts: a.ts || '', provider: a.provider || '—', model: String(a.model || '').split('/').pop(), reason: a.reason || (a.ok ? 'ok' : 'failed') }; });
      }),
      /* NO /api/graph here. It used to be fetched twice per page load — once at
         hydrate and again by loadGraph() when the Graph view mounts — and the Graph
         view ALWAYS calls loadGraph() on mount, so this copy was discarded moments
         after it arrived. Nothing outside the Graph view reads gNodes/gLinks/gCounts
         (build() seeds them; the force sim and the graph half of renderVals are the
         only consumers, all behind vGraph), and loadGraph is the richer mapper — it
         keeps full labels, carries n.pid for the detail panel, and derives per-node
         project from the real project edges. One fetch, at the point of use. */
      tryGet('/api/backfill', null, function (b) { c._backfill = b; }),
      // _settingsReady / _proxyReady: a REAL answer landed. _fetch above swallows
      // both an {error:...} body and a network failure, so without these flags the
      // Settings page silently fell back to renderVals' preview literals and
      // rendered an unreachable proxy daemon as "running" in green, auto-prune as
      // ON at 80%, externalise as ON, and a full storage layout - every one of them
      // indistinguishable from a measured value. Same pattern as _statsReady.
      // NOTE: c._settings itself is deliberately left alone. The carder-model
      // write-back and the Rules similarity slider both read it; the flag is a
      // sibling so their behaviour is unchanged.
      tryGet('/api/settings', null, function (cfg) { c._settings = cfg; c._settingsReady = true; }),
      tryGet('/api/proxy', null, function (px) { c._proxy = px; c._proxyReady = true; }),
      tryGet('/api/mute', null, function (m) { c._mute = m; }),
      // vector-arm health. It failed silently for hours (ollama 500 caught
      // as URLError -> []), so the dashboard must SAY when search is
      // lexical-only rather than quietly returning worse results.
      tryGet('/api/embeddings', null, function (e) { c._embed = e; }),
      tryGet('/api/notifications', null, function (n) { c._notes = n; }),
      tryGet('/api/tags/proposed', null, function (d) {
        var p = (d && d.proposed) || [];
        mergeTriage(c, 'tag', p, (d && d.total) || p.length, function (t, i) {
          return { kind: 'tag', fam: t.family || t.fam || 'tag', value: t.value || t.val,
                   n: t.threads || t.count || t.n || 1, sample: t.sample || '', proj: t.project || t.proj || '—', id: 'tag' + i };
        });
      }),
      // /api/rules (NOT ?all=1 — that returns all ~16.5k incl. subthreshold; the page
      // triages the clustered set). read_rules' real fields: id / display_text /
      // occurrence_count / session_count — map them, and KEEP id so triage hits the
      // right rule (not the array index).
      tryGet('/api/rules', null, function (d) {
        var arr = Array.isArray(d) ? d : (d && (d.rules || d.all)) || [];
        c.rules = arr.map(mapRule);   // unconditional — an empty corpus must empty the page
        c._rulesReady = true;         // …and until the answer lands, the 8 demo rules stay hidden
      }),
      tryGet('/api/skills', null, function (d) {
        var ca = (d && d.candidates) || [];
        c.skills = ca.map(function (s) {
          return { slug: s.slug, title: s.title, status: s.status || 'candidate', project: s.project || '',
                   files: s.files || s.core_files || [], recurrence: s.recurrence || 0, session_count: s.session_count || 0,
                   consistency: s.consistency || 0, outcome: s.outcome || '', last_seen: s.last_seen || '' };
        });
        c._skillsReady = true;
      }),
      /* recall-quality gauges ← /api/benchmark (live self-supervised retrieval eval). */
      tryGet('/api/benchmark', null, function (d) {
        if (d && d.recall_at_1 != null) c.bench = [
          { label: 'recall@1', pct: d.recall_at_1 },
          { label: 'recall@5', pct: d.recall_at_5 },
          { label: 'MRR', pct: d.mrr }];
      }),
      /* Time-travel ← /api/filetimeline: real file evolution (top edited files,
         per-version metadata + story groups). Diff bodies load on demand via
         loadFtDiff, so this.files stays light. Overrides the demo seed. */
      loadFileList(c),
      /* recall-density heatmap range + per-day activity ← /api/activity (real span). */
      tryGet('/api/activity', null, function (d) { if (d && d.by_day) c._activity = d; }),
      /* metric strip: distinct tags + tagged-thread count ← /api/tags (real,
         full-corpus — not the capped recent cards). Feeds 'tags' + 'tags processed'.
         Also OVERRIDES the TAXO demo seed: rebuild this.tagDomains from the real
         by_family (real families + values ordered by real corpus count), preserving
         the seed's family order, colours and p so build()'s shape is untouched. The
         real per-tag count rides along on _counts for a later full-corpus count read. */
      tryGet('/api/tags', null, function (d) {
        var bf = d && d.by_family, ftot = (d && d.family_totals) || null, tags = 0;
        // TRUE distinct-value count. Summing by_family LENGTHS counts only the
        // top-40 slice api_tags returns per family (measured: 317) rather than the
        // corpus (3,691, via family_totals — which this response already carries and
        // nothing read). by_family stays the fallback for an older server.
        if (ftot && typeof ftot === 'object') Object.keys(ftot).forEach(function (f) { tags += ftot[f] || 0; });
        else if (bf && typeof bf === 'object') Object.keys(bf).forEach(function (f) { tags += (bf[f] && bf[f].length) || 0; });
        // busiest family and the single most-used tag, corpus-wide, off the same
        // response — the Tags page computed both from the recent-200 card slice.
        var busiest = null, busiestN = -1;
        if (ftot && typeof ftot === 'object') Object.keys(ftot).forEach(function (f) {
          if ((ftot[f] || 0) > busiestN) { busiestN = ftot[f] || 0; busiest = f; } });
        var topTag = null, topN = -1;
        if (bf && typeof bf === 'object') Object.keys(bf).forEach(function (f) {
          (bf[f] || []).forEach(function (x) {
            if ((x.n || 0) > topN) { topN = x.n || 0; topTag = f + ':' + x.value; } }); });
        c._tagstats = { tags: tags, tagged: (d && d.tagged_threads) || 0,
                        // null, NOT 0, when the server does not send it — so the UI
                        // renders "—" instead of asserting an unmeasured zero.
                        instances: (d && d.tag_instances != null) ? d.tag_instances : null,
                        families: ftot ? Object.keys(ftot).length : ((bf && Object.keys(bf).length) || 0),
                        busiest: busiest, topTag: topTag };
        if (bf && typeof bf === 'object') {                 // Triage promoted pile + known vocab ← real by_family
          var promoted = [];
          Object.keys(bf).forEach(function (f) { (bf[f] || []).forEach(function (x) { promoted.push({ family: f, value: x.value, threads: x.n }); }); });
          promoted.sort(function (a, b) { return b.threads - a.threads; });
          c.triageTags = promoted.slice(0, 30);
          c.knownVocab = promoted.slice(0, 40).map(function (p) { return { kind: 'tag', fam: p.family, value: p.value, n: p.threads, proj: '—' }; });
          c._vocabN = promoted.length;        // real known-vocab total (metric was hardcoded 38)
        }
        var ft = (d && d.family_totals) || {};
        if (bf && typeof bf === 'object' && Array.isArray(c.tagDomains) && c.tagDomains.length) {
          c.tagDomains = c.tagDomains.map(function (dm) {
            var arr = (bf[dm.key] || []).slice().sort(function (a, b) { return (b.n || 0) - (a.n || 0); });
            var vals = arr.map(function (x) { return x.value; });  // no UI truncation — api_tags already caps at 40
            var counts = {};
            arr.forEach(function (x) { counts[dm.key + ':' + x.value] = x.n; });
            // NEVER fall back to dm.tags. That is build()'s invented
            // vocabulary ('rust','python','typescript', ...), and re-injecting
            // it here meant a family the corpus genuinely has no tags for
            // rendered fabricated ones - on a SUCCESSFUL response. An empty
            // family must look empty.
            return { key: dm.key, label: dm.key, color: dm.color,
                     tags: vals, p: dm.p,
                     _counts: counts, _total: ft[dm.key] || vals.length };
          });
        }
        // Tags was the only page in the dashboard with no ready flag at all,
        // so until /api/tags landed it showed build()'s 11 fabricated taxonomy
        // buckets as though measured. /api/tags is deferred AND slow (11.9s
        // measured, and it timed out at 15s during the audit).
        c._tagsReady = true;
      }),
      /* root: this.threads ← /api/cards?limit=200 (recency-ordered) — the component's
         shared spine (Recall field + timeline, Overview wall/heatmap, Graph, Tags).
         The server LIMITs, so we never pull the whole ~6k-card / 12 MB set. */
      tryGet('/api/cards', { limit: 200 }, function (d) {
        var a = Array.isArray(d) ? d : (d.cards || []);
        if (a.length) c.threads = a.map(mapCard);
        c._threadsReady = true;   // real spine landed — the compaction wall can draw
      }),
      /* this.recent ← /api/cards?limit=20 — LIVE last-20 for the Relevance Field idle. */
      loadRecent(c),
      /* this.timeline ← /api/timeline — per-project thread sample spread across the
         FULL archive (this.threads is only the recent 200, so it can't span months);
         feeds the Recall "archive over time" swimlanes. Lightweight (~120 KB). */
      tryGet('/api/timeline', null, function (d) {
        if (!Array.isArray(d) || !d.length) return;
        var flat = [], counts = {};
        d.forEach(function (g) {
          counts[g.project] = g.count;
          (g.threads || []).forEach(function (k) {
            var days = k.first_ts ? Math.max(0, Math.round((Date.now() - new Date(k.first_ts)) / 86400000)) : 0;
            flat.push({ id: k.id, project: g.project, type: k.type || 'workflow',
                        tokens: k.est_tokens || 0, title: k.title || '(untitled)', days: days });
          });
        });
        c.timeline = flat; c.timelineCounts = counts;
      }),
      /* root: this.logsOps ← /api/logs. Feeds Overview activityFeed + Activity page. */
      tryGet('/api/logs', null, function (d) {
        var ev = (d && d.events) || [];
        if (ev.length) c.logsOps = ev.map(function (e) {
          var dt = e.epoch ? new Date(e.epoch * 1000) : new Date(e.ts);
          return { kind: e.source || 'op', detail: e.detail || e.event || '',
                   hr: dt.getHours(), min: dt.getMinutes() };
        });
      }),
      /* Telemetry ← /api/costs: API-equivalent value (#4), token-by-model donut (#6),
         project-spend bars (this.byProject), and the real per-day spend streamgraph
         (this.daily/daily30) — all overriding the demo seeds. */
      tryGet('/api/costs', null, function (d) {
        // _costsReady: a real /api/costs answer landed. Every spend surface (the
        // Overview streamgraph, the archive-value tiles, Telemetry's project pills /
        // expenditure figure / model mix / value-by-project) is gated on it — a
        // failed fetch used to leave build()'s randomly-seeded dollars on screen.
        // Every field below is assigned unconditionally so an empty answer reads as
        // empty rather than as the seed.
        c._costsReady = true;
        var rows = (d && d.rows) || [];
        var fam = function (m) { m = m || ''; return m.indexOf('sonnet') >= 0 ? 'sonnet' : m.indexOf('haiku') >= 0 ? 'haiku' : 'opus'; };  // opus bucket = opus + fable (premium)
        var usd = { opus: 0, sonnet: 0, haiku: 0 }, tok = { opus: 0, sonnet: 0, haiku: 0 }, tot = 0;
        rows.forEach(function (r) { var f = fam(r.model); usd[f] += r.cost_usd || 0; tok[f] += (r.tin || 0) + (r.tout || 0); tot += r.cost_usd || 0; });
        c.byModel = usd; c.totalUsd = Math.round(tot * 100) / 100; c.tokByModel = tok;
        c.byProject = (d && d.by_project) || {};            // real project spend (bars + pills)
        var mapDay = function (x) {
          return { label: (x.day || '').slice(5), opus: x.opus || 0, sonnet: x.sonnet || 0, haiku: x.haiku || 0 };
        };
        var dd = (d && Array.isArray(d.daily)) ? d.daily.map(mapDay) : [];   // real per-day spend (streamgraph)
        c.daily30 = dd.slice(-30); c.daily = dd.slice(-14);
        // REAL per-project daily series ← api_costs' daily_by_project (same row shape
        // as `daily`, keyed by project). The Telemetry project filter used to scale
        // the GLOBAL curve by that project's share of total spend, so every project
        // drew the identical shape at a different height. A project absent from this
        // map has no measured series and must render an empty state — never the
        // scaled global curve.
        var byProj = {}, dbp = (d && d.daily_by_project) || null;
        if (dbp && typeof dbp === 'object') Object.keys(dbp).forEach(function (p) {
          byProj[p] = (dbp[p] || []).map(mapDay);
        });
        c.dailyByProject = byProj;
      }),
      /* this.usd14 ← /api/costs?days=14 — last-14-day API-equivalent value (Claude
         families), so the hero card differs from the all-time archive value. */
      tryGet('/api/costs', { days: 14 }, function (d) {
        var rows = (d && d.rows) || [], tot = 0;
        rows.forEach(function (r) { var m = r.model || '';
          if (m.indexOf('opus') >= 0 || m.indexOf('sonnet') >= 0 || m.indexOf('haiku') >= 0) tot += r.cost_usd || 0; });
        c.usd14 = Math.round(tot * 100) / 100;
      }),
      /* root: this.win + winSessions ← /api/context-composition ("what fills the
         window" by message type). Fetches the N most-recent substantial sessions
         across projects so the selector scrolls between them; budget = the largest
         so they're comparable; per-message segments derived here for winSeg(). */
      loadWindow(c),
    ]).catch(function (e) {
      /* Promise.all REJECTS on the first member that does, and the drain below
         lived only in .then - so ONE failing core fetch silently stranded every
         deferred endpoint. That is why "Remembered facts" could sit on
         "reading remembered facts from /api/facts…" forever with 71 healthy
         rows in the table: /api/facts is not in CORE, so it only loads when the
         queue drains. loadFileList/loadRecent/loadWindow are the unguarded
         members, and loadRecent pulled /api/cards, which returned 19.5 MB until
         it was capped.
         Swallow here so the drain ALWAYS runs; each member already reports its
         own failure, so nothing is hidden by this. */
      if (Fable._dbg && Fable._dbg()) console.warn('[fable] core hydrate had a failure', e);
      logEvent('error', 'ui-hydrate', 'core hydrate rejected — deferred still drained');
    }).then(function () {
      // core is in and the page is interactive; now pull the rest.
      var _n = Fable._drainDeferred();
      if (Fable._dbg && Fable._dbg()) console.log('%c[fable] core ready, draining ' + _n + ' deferred', 'color:#8a7f6d');
      if (Fable._dbg && Fable._dbg()) console.log('%c[fable] hydrate complete', 'color:#ff5a2f;font-weight:bold',
        { threads: (c.threads || []).length, logsOps: (c.logsOps || []).length, projects: (c._projects || []).length,
          stats: !!c._stats, costUsd: c.totalUsd, winSessions: (c.winSessions || []).length });
      c.forceUpdate();
    });
  }

  /* loadTagCards(c, picks) — fetch the FIRST picked tag's real corpus cards (capped at
     200, like this.threads) so the Tags grid shows real matches, not the recent-200.
     Multi-pick AND is applied client-side in build() over this set; the grid paginates. */
  function loadTagCards(c, picks) {
    if (!picks || !picks.length) { c._tagCards = null; if (c.forceUpdate) c.forceUpdate(); return; }
    return get('/api/cards', { tag: picks[0], limit: 200 }).then(function (d) {
      var a = Array.isArray(d) ? d : (d.cards || []);
      c._tagCards = a.map(mapCard);
      if (c.forceUpdate) c.forceUpdate();
    }).catch(_lost('/api/cards (tag)'));
  }

  Fable.api = { get: get, post: post, hydrate: hydrate, loadWindow: loadWindow, loadWindowSession: loadWindowSession, loadRecent: loadRecent, loadTagCards: loadTagCards, loadTaskCluster: loadTaskCluster, loadFtDiff: loadFtDiff, loadFileVersions: loadFileVersions, loadCurate: loadCurate, loadRules: loadRules, loadPruneAnalyze: loadPruneAnalyze, loadPrunePlan: loadPrunePlan, planSurgery: planSurgery, loadReceipts: loadReceipts, loadLogs: loadLogs, pollLogs: pollLogs, loadGraph: loadGraph, loadVault: loadVault, loadVaultComposition: loadVaultComposition, loadFreeModels: loadFreeModels };
})(typeof window !== 'undefined' ? window : this);
