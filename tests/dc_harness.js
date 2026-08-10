/* Execute the dashboard's logic class the way the browser does.
 *
 * WHY THIS EXISTS
 * ---------------
 * Every UI test until now was STATIC - it parsed the DC and matched strings.
 * Two page-killing bugs walked straight through a green suite:
 *
 *   "Cannot access 'gAt' before initialization"   a const used above its
 *                                                 declaration. Parses fine.
 *                                                 Throws at render. White page.
 *   <div sc-for="r in {{ rcRows }}">              attribute-form loop the
 *                                                 runtime does not bind, so
 *                                                 the receipts list rendered
 *                                                 empty for its whole life.
 *
 * A parser cannot see either. Only running the code can. This mirrors
 * support.js's evalDcLogic exactly - same new Function(DCLogic, StreamableLogic,
 * React, src) shape - then drives build() and renderVals() across every view.
 *
 * Deliberately NOT a browser: no DOM, no jsdom dependency. The stubs below are
 * the minimum surface the logic class touches. If the class starts needing more
 * of the DOM, the harness should grow a stub, not the suite lose the coverage.
 */
const fs = require('fs');
const path = require('path');

const ROOT = path.resolve(__dirname, '..');
const UI = path.join(ROOT, 'fable', 'ui', 'Fable Recall Modular.dc.html');

function dcScript() {
  const src = fs.readFileSync(UI, 'utf8');
  const m = src.match(/<script type="text\/x-dc"[^>]*>([\s\S]*?)<\/script>/);
  if (!m) throw new Error('no x-dc script block in the dashboard');
  return m[1];
}

/* Minimal React: renderVals never renders, but the class may hold a reference. */
const React = {
  createElement: function (t, p) { return { type: t, props: p || {} }; },
  Fragment: 'fragment',
};

/* The base the DC class extends. Real one lives in support.js; only these
 * members are touched by logic code, and setState must MERGE like React's. */
class DCLogic {
  constructor() { this.state = {}; this.props = {}; }
  setState(patch) {
    Object.assign(this.state,
      typeof patch === 'function' ? patch(this.state) : patch);
  }
  forceUpdate() { this._forced = (this._forced || 0) + 1; }
}

/* Browser globals the logic reaches for. localStorage is real state because
 * the view is persisted through it, and a null-returning stub would hide a
 * restore bug. */
function installGlobals() {
  const store = {};
  global.localStorage = {
    getItem: (k) => (k in store ? store[k] : null),
    setItem: (k, v) => { store[k] = String(v); },
    removeItem: (k) => { delete store[k]; },
  };
  global.document = {
    hidden: false,
    getElementById: () => null,
    querySelector: () => null,
    querySelectorAll: () => [],
    addEventListener: () => {},
    removeEventListener: () => {},
  };
  global.window = global;
  global.location = { origin: 'http://127.0.0.1:8765', href: '/' };
  global.fetch = () => Promise.resolve({ ok: true, json: () => Promise.resolve({}) });
  global.requestAnimationFrame = (fn) => setTimeout(fn, 0);
  global.cancelAnimationFrame = () => {};
  // Fable.api is provided by fable-api.js in the browser. The logic class
  // calls into it during mount; a no-op keeps the harness offline.
  global.Fable = {
    api: new Proxy({}, { get: () => () => Promise.resolve({}) }),
    _dbg: () => false,
    log: () => {},
  };
}

function makeComponent() {
  installGlobals();
  const fn = new Function(
    'DCLogic', 'StreamableLogic', 'React',
    dcScript() + '\n;return (typeof Component!=="undefined"&&Component)||undefined;'
  );
  const Cls = fn(DCLogic, DCLogic, React);
  if (typeof Cls !== 'function') {
    throw new Error('the DC script did not define `class Component extends DCLogic`');
  }
  return Cls;
}

/* The views the nav can reach. Kept explicit rather than scraped, so a view
 * that silently disappears from the nav is still exercised here. */
/* Tokens the template interpolates as TEXT (not merely tested by sc-if).
 * Only these must be defined: support.js warns for `{{ x }}` in text and stays
 * silent for `value="{{ x }}"`. Derived from the template so it cannot drift. */
const TEXT_TOKENS = (function () {
  const src = fs.readFileSync(UI, 'utf8');
  const conditional = new Set();
  let m;
  const cond = /value="\{\{\s*([A-Za-z_$][\w$]*)\s*\}\}"/g;
  while ((m = cond.exec(src))) conditional.add(m[1]);
  const all = new Set();
  const any = /\{\{\s*([A-Za-z_$][\w$]*)\s*\}\}/g;
  while ((m = any.exec(src))) all.add(m[1]);
  // a token used ANYWHERE outside sc-if must resolve
  const text = new Set();
  for (const t of all) {
    const uses = (src.match(new RegExp('\\{\\{\\s*' + t + '\\s*\\}\\}', 'g')) || []).length;
    const condUses = (src.match(new RegExp('value="\\{\\{\\s*' + t + '\\s*\\}\\}"', 'g')) || []).length;
    if (uses > condUses) text.add(t);
  }
  return text;
})();

/* Two kinds of `{{ x }}` are NOT component tokens and must never be reported
 * missing. Both are DERIVED from the template, never hand-listed, so they
 * cannot drift out of step with it - a stale hardcoded allowlist is how an
 * approximate checker starts crying wolf and buries the one real hit.
 *
 *   LITERALS  `hint-placeholder-val="{{ true }}"` - a JS literal, not a token.
 *   ALIASES   `<sc-for list="{{ xs }}" as="d">…{{ d }}` - the loop variable is
 *             bound by the runtime, so renderVals never returns it.
 *
 * An alias that IS also a returned token (e.g. `q`, which is both a loop alias
 * in the backfill queue and the recall query string) still gets the
 * undefined-check below; only the "absent from vals" report is suppressed. */
const LITERALS = new Set(['true', 'false', 'null', 'undefined']);
const LOOP_ALIASES = (function () {
  const src = fs.readFileSync(UI, 'utf8');
  const out = new Set();
  let m;
  const re = /\bas="([A-Za-z_$][\w$]*)"/g;
  while ((m = re.exec(src))) out.add(m[1]);
  return out;
})();

/* The views the nav can reach. This MUST match the component's own list (the
 * `VIEWS` const in its state initialiser, which validates the persisted tab) -
 * it is the source of truth, and a name that is not in it exercises nothing.
 * The list shipped here for months read thread/timeline/files/tags/costs/logs/
 * curate: SEVEN names that do not exist, while memory/activity/vault/
 * timetravel/loom/triage/backfill - the seven views that DO - were never once
 * driven, so their view-gated loader branches went untested. */
const VIEWS = ['overview', 'recall', 'memory', 'tasks', 'telemetry', 'graph',
               'activity', 'vault', 'timetravel', 'loom', 'editor', 'triage',
               'rules', 'skills', 'prune', 'backfill', 'settings'];

function run() {
  const Cls = makeComponent();
  const c = new Cls();
  const failures = [];

  if (typeof c.build === 'function') {
    try { c.build(); } catch (e) { failures.push(['build()', e.message]); }
  }
  if (typeof c.renderVals !== 'function') {
    failures.push(['renderVals', 'not defined on the component']);
    return { failures, views: 0, tokens: 0 };
  }

  let tokenCount = 0;
  for (const view of VIEWS) {
    c.state = Object.assign({}, c.state, { view: view });
    try {
      const vals = c.renderVals();
      if (!vals || typeof vals !== 'object') {
        failures.push([view, 'renderVals returned ' + typeof vals]);
        continue;
      }
      tokenCount = Math.max(tokenCount, Object.keys(vals).length);
      // A token the template interpolates as TEXT must resolve. support.js only
      // warns on text interpolation (`if (v === void 0)` in walkText); an
      // undefined in sc-if value="{{ x }}" is legitimate and means false. The 7
      // tooltip tokens (gTip, tlTip, winTip, ftTip, triTip, teleTip, tagTip) are
      // conditional-only and undefined by design when nothing is hovered, so
      // flagging every undefined would be 119 false positives - noise that
      // buries the one real hit, which is exactly how {{ r.op }} survived.
      //
      // DRIVE THE LOOP FROM THE TEMPLATE, NOT FROM vals. This used to iterate
      // Object.entries(vals) and test `v === undefined`, which can only ever see
      // keys renderVals actually RETURNED - so a token the template needs and
      // renderVals does not return was never iterated and never reported. That is
      // the whole failure class the harness exists to catch, and it was invisible:
      // deleting `vStatFiles` from the return object left the suite green, moving
      // only the (unasserted) token count 563 -> 562. Iterating TEXT_TOKENS turns
      // an absent key into a failure, which is what the browser would render as an
      // empty span.
      for (const t of TEXT_TOKENS) {
        if (!(t in vals)) {
          if (LITERALS.has(t) || LOOP_ALIASES.has(t)) continue;   // not a token
          failures.push([view, 'token ' + t + ' is used as text but renderVals never returns it']);
        } else if (vals[t] === undefined) {
          failures.push([view, 'token ' + t + ' is undefined in a text position']);
        }
      }
    } catch (e) {
      failures.push([view, (e && e.message) || String(e)]);
    }
  }
  return { failures, views: VIEWS.length, tokens: tokenCount };
}

const out = run();
console.log(JSON.stringify(out));
process.exit(out.failures.length ? 1 : 0);
