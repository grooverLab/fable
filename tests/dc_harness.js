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

const VIEWS = ['overview', 'recall', 'thread', 'timeline', 'files', 'graph',
               'tasks', 'rules', 'skills', 'tags', 'telemetry', 'costs',
               'logs', 'prune', 'curate', 'editor', 'settings'];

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
      // A token whose value is undefined renders empty AND logs "never
      // resolved" - the {{ r.op }} failure mode. But support.js only warns on
      // TEXT interpolation (`if (v === void 0)` in walkText); an undefined in
      // sc-if value="{{ x }}" is legitimate and means false. The 7 tooltip
      // tokens (gTip, tlTip, winTip, ftTip, triTip, teleTip, tagTip) are
      // conditional-only and undefined by design when nothing is hovered, so
      // flagging every undefined would be 119 false positives - noise that
      // buries the one real hit, which is exactly how {{ r.op }} survived.
      for (const [k, v] of Object.entries(vals)) {
        if (v === undefined && TEXT_TOKENS.has(k)) {
          failures.push([view, 'token ' + k + ' is undefined in a text position']);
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
