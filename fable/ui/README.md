# Fable Recall — dashboard UI (drop-in replacement)

This folder is a self-contained replacement for the fable dashboard
(the old single-file `dashboard-*.html`). It speaks the **same `/api/*`
surface** as the current server — no backend changes required.

## Files (keep them together — relative paths matter)
```
Fable Recall Modular.dc.html   ← entry UI (serve THIS as the dashboard)
support.js                     ← runtime (do not edit)
fable-api.js                   ← the ENTIRE API client + hydration
fable-format.js                ← formatting + color system
fable-shapes.js                ← SVG geometry for the visualizations
ContextWindow.dc.html          ← reusable child component (Context Editor)
INTEGRATION-PROMPT.md          ← paste into Claude Code to wire this in
```
Open `Fable Recall Modular.dc.html` directly in a browser to preview. It loads
its siblings by relative path, so serve the whole folder from one directory.

## Pages
Overview · Recall · Tags · Tasks · Telemetry · Graph · Activity · Vault ·
Triage · Rules · Skills · Prune · Backfill · Settings · Context Editor.
Plus a theme switcher (phosphor dark/light, airbnb, clay light/dark) via
`data-theme` on the root — token-driven, nothing else to configure.

## Architecture (4 layers)
1. **Primitives** — token-driven theming; `data-theme` flips every theme.
2. **Components** — `ContextWindow.dc.html` (the strata column + minimap).
3. **Composables** — `fable-format.js`, `fable-shapes.js` (pure, stateless).
4. **API** — `fable-api.js`: `Fable.api.get/post`, `hydrate(component)`, and
   semantic write helpers. **All network I/O lives here.**

## The API contract (already matched)
**Reads** (`hydrate()`): `/api/stats`, `/api/projects`, `/api/tasks`,
`/api/facts`, `/api/friction`, `/api/cards/health`, `/api/backfill`,
`/api/settings`, `/api/proxy`, `/api/tags/proposed`, `/api/rules?all=1`,
`/api/skills`.

**Writes**: `/api/settings` (provider keys · `autoprune_enabled`/`autoprune_pct`
· `recard_mode` · `externalize_enabled` · `http_mcp`), `/api/proxy {on,port,auto}`,
`/api/setup {vault}`, `/api/facts` (`{fact,project}` / `{forget:id}`),
`/api/cards/run {recard:true}`, `/api/cards/dequeue`, `/api/tags/promote`,
`/api/tags/blacklist`, `/api/tags/autopromote`, `/api/rules/triage`,
`/api/skills/triage`, `/api/skills/build`, `/api/skills/detect`, `/api/compose`,
`/api/prune/apply`, `/api/surgery/apply`, `/api/curate/apply`.

The **Settings page** mirrors the old `loadSettings()` exactly — same sections,
field names, and methods (Provider keys, Proxy, Remembered facts, Storage,
auto-prune, re-card mode, externalise reasoning, HTTP MCP).

## Demo data is removable
Every page seeds demo data so the file renders standalone. It is **fallback
only** — `hydrate()` overrides it from the live backend (a real `/api/*`
response always wins). To render purely from live data, delete the demo seeds
in the logic class's `build()` and the `this._settings` / `this._proxy` demo
defaults in the settings block. Leaving them makes the UI degrade gracefully if
an endpoint is down.

## Rules of the road
- Don't edit `support.js`.
- Don't move API calls out of `fable-api.js` — adjust mappers there if a route's
  shape differs from what `hydrate()` expects.
- Keep inline styles / `data-theme` theming intact.
- Preserve existing backend behavior and auth.
