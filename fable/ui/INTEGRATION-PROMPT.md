# Task: replace the fable dashboard UI with "Fable Recall Modular"

This folder is a **drop-in replacement** for the current dashboard served by
fable (the old single-file `dashboard-*.html`). Wire it into this repo and serve
it in place of the old HTML — **without changing the backend API**.

## Steps
1. Read `README.md` (this folder), then `fable-api.js`, then diff its routes
   against the current server's handlers.
2. Serve this folder as the dashboard root: replace the route that returns
   `dashboard-*.html` so it returns `Fable Recall Modular.dc.html`, and make the
   sibling files (`support.js`, `fable-*.js`, `ContextWindow.dc.html`) reachable
   at the same relative paths.
3. Load the app, open each page, confirm it hydrates from live data (watch the
   network tab against the routes listed in `README.md`).
4. If a route's response shape differs from what `hydrate()` expects, fix the
   mapper in `fable-api.js` ONLY — never scatter `fetch` back into the HTML.
5. Confirm the Settings page round-trips: each toggle/save fires the correct
   POST (intercept `fetch` to check if helpful). It mirrors the old
   `loadSettings()` 1:1.
6. Optional: once live data is confirmed, remove the demo seeds in the logic
   class `build()` and the `this._settings`/`this._proxy` demo defaults.

## Constraints
- Don't modify `support.js`.
- Keep ALL network I/O in `fable-api.js`.
- Keep inline-styled, `data-theme`-driven theming intact.
- Preserve existing backend behavior and auth exactly.

The API surface this UI expects (reads + writes) is enumerated in `README.md` —
treat it as the integration checklist.
