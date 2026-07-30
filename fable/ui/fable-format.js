/* ──────────────────────────────────────────────────────────────────────────
   fable-format.js  ·  COMPOSABLE: formatting + the categorical color system
   ----------------------------------------------------------------------------
   Pure, stateless helpers shared by every page. No DOM, no React, no state.
   Registers under window.Fable.format so the DC logic class can read it
   synchronously once the helmet <script> has mounted. Token-driven: every
   color is a CSS var, so all five themes (phosphor dark/light, airbnb,
   clay light/dark) re-theme these for free.
   ────────────────────────────────────────────────────────────────────────── */
(function (root) {
  var Fable = (root.Fable = root.Fable || {});

  // compact number → "1.3k" / "4.2M" / "1.1G"
  function fmt(n) {
    if (n == null) return '0';
    if (n >= 1e9) return (n / 1e9).toFixed(1) + 'G';
    if (n >= 1e6) return (n / 1e6).toFixed(1) + 'M';
    if (n >= 1e3) return (n / 1e3).toFixed(1) + 'k';
    return String(Math.round(n * 100) / 100);
  }

  // the semantic palette, as CSS vars (theme-driven)
  var C = {
    ink: 'var(--fc-ink)', dim: 'var(--fc-muted2)', faint: 'var(--fc-faint)',
    ember: 'var(--fc-ember)', gold: 'var(--fc-gold)', sage: 'var(--fc-sage)',
    bone: 'var(--fc-ink-2)', danger: 'var(--fc-danger)'
  };

  // thread-type → color (decision / workflow / insight / concept)
  function typeColor(t) {
    return ({ decision: C.ember, workflow: C.gold, insight: C.sage, concept: C.bone }[t]) || C.faint;
  }
  // grade letter → color
  function gradeColor(g) {
    return ({ A: C.sage, B: C.gold, C: C.ember, D: C.danger }[g]) || C.faint;
  }

  // distinct categorical ramp — ember reserved for events (e.g. compaction walls),
  // so threads never collide with markers.
  var THREAD_RAMP = ['var(--fc-blue)', 'var(--fc-gold)', 'var(--fc-violet)', 'var(--fc-sage)', 'var(--fc-yellow)'];
  function ramp(i) { return THREAD_RAMP[i % THREAD_RAMP.length]; }

  Fable.format = { fmt: fmt, C: C, typeColor: typeColor, gradeColor: gradeColor, ramp: ramp, THREAD_RAMP: THREAD_RAMP };
})(typeof window !== 'undefined' ? window : this);
