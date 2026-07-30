/* ──────────────────────────────────────────────────────────────────────────
   fable-shapes.js  ·  COMPOSABLE: SVG geometry generators for the novel viz
   ----------------------------------------------------------------------------
   Pure functions — every input is an explicit argument, no `this`, no state,
   no DOM. The DC logic class keeps the data; these turn data into path
   strings / point sets. Registers under window.Fable.shapes.

   Powers: skills "procedure crystal", rules "binding pulse", the recall
   spiral + streamgraph, sparklines, gauges, and the context-window strata
   column shared by Prune and the Context Editor.
   ────────────────────────────────────────────────────────────────────────── */
(function (root) {
  var Fable = (root.Fable = root.Fable || {});
  var RAD = Math.PI / 180;

  // ── hexagon path centred at (cx,cy), radius r ──
  function hexPath(cx, cy, r) {
    var p = [];
    for (var k = 0; k < 6; k++) {
      var a = (-90 + k * 60) * RAD;
      p.push((cx + Math.cos(a) * r).toFixed(1) + ',' + (cy + Math.sin(a) * r).toFixed(1));
    }
    return 'M' + p.join(' L') + ' Z';
  }

  // ── skills "procedure crystal": outer hex, inner facet sized by consistency,
  //    orbiting dots = repetition count ──
  function skCrystal(cons, rec) {
    var cx = 42, cy = 42, R = 30;
    var n = Math.max(1, Math.min(12, rec));
    var dots = [];
    for (var k = 0; k < n; k++) {
      var a = (-90 + (k / n) * 360) * RAD;
      dots.push({ cx: (cx + Math.cos(a) * 38).toFixed(1), cy: (cy + Math.sin(a) * 38).toFixed(1) });
    }
    return { outer: hexPath(cx, cy, R), inner: hexPath(cx, cy, R * Math.max(0.14, cons)), dots: dots };
  }

  // ── rules "binding pulse": a seeded EKG-style spike train, one spike per
  //    sighting, amplitude scaled by the rule's level ──
  function pulsePath(seed, seen, W, H, level) {
    var mid = H / 2, A = H * 0.40 * level;
    var h = (seed >>> 0) || 7;
    var rnd = function () { h = (h * 1103515245 + 12345) & 0x7fffffff; return h / 0x7fffffff; };
    var n = Math.max(1, Math.min(9, seen)), ev = [];
    for (var i = 0; i < n; i++) ev.push(0.05 + (i + 0.2 + rnd() * 0.6) / n * 0.9);
    var d = 'M0,' + mid.toFixed(1);
    ev.forEach(function (xf) {
      var x = xf * W;
      d += ' L' + (x - 7).toFixed(1) + ',' + mid.toFixed(1) +
           ' L' + (x - 3).toFixed(1) + ',' + (mid + A * 0.22).toFixed(1) +
           ' L' + x.toFixed(1) + ',' + (mid - A).toFixed(1) +
           ' L' + (x + 3).toFixed(1) + ',' + (mid + A * 0.28).toFixed(1) +
           ' L' + (x + 7).toFixed(1) + ',' + mid.toFixed(1);
    });
    d += ' L' + W + ',' + mid.toFixed(1);
    return d;
  }

  // ── quadratic-smoothed polyline through points ──
  function smooth(pts) {
    if (pts.length < 2) return pts.map(function (p) { return p.join(','); }).join(' ');
    var d = pts[0][0].toFixed(1) + ',' + pts[0][1].toFixed(1);
    for (var i = 1; i < pts.length; i++) {
      var x0 = pts[i - 1][0], y0 = pts[i - 1][1], x1 = pts[i][0], y1 = pts[i][1];
      var mx = (x0 + x1) / 2, my = (y0 + y1) / 2;
      d += ' Q' + x0.toFixed(1) + ',' + y0.toFixed(1) + ' ' + mx.toFixed(1) + ',' + my.toFixed(1);
    }
    var L = pts[pts.length - 1];
    d += ' L' + L[0].toFixed(1) + ',' + L[1].toFixed(1);
    return d;
  }

  // ── recall spiral: oldest at centre, newest at rim. Caller supplies threads
  //    (sorted desc by days), plus colorFn(type) and fmt(n). ──
  function spiral(threads, colorFn, fmt) {
    var cx = 210, cy = 205, turns = 3.15, pts = [];
    for (var i = 0; i <= 260; i++) {
      var f = i / 260, a = f * turns * 2 * Math.PI, r = 16 + f * 176;
      pts.push([cx + Math.cos(a) * r, cy + Math.sin(a) * r]);
    }
    var path = 'M' + pts.map(function (p) { return p[0].toFixed(1) + ',' + p[1].toFixed(1); }).join(' L');
    var sorted = threads.slice().sort(function (a, b) { return b.days - a.days; });
    var n = sorted.length;
    var dots = sorted.map(function (t, k) {
      var f = k / (n - 1), a = f * turns * 2 * Math.PI, r = 16 + f * 176, live = t.days <= 3;
      return {
        cx: (cx + Math.cos(a) * r).toFixed(1), cy: (cy + Math.sin(a) * r).toFixed(1),
        r: (4 + (t.tokens / 86000) * 9).toFixed(1), fill: colorFn(t.type),
        op: (0.4 + f * 0.6).toFixed(2), live: live, id: t.id,
        title: t.title + ' · ' + t.days + 'd ago · ~' + fmt(t.tokens) + ' tok'
      };
    });
    return { path: path, dots: dots };
  }

  // ── stacked streamgraph bands. days = [{<modelKey>:n,…}], models=[{k,color}] ──
  function stream(W, H, days, models) {
    var pad = 14;
    var tot = days.map(function (d) { return models.reduce(function (s, m) { return s + d[m.k]; }, 0); });
    var mx = Math.max.apply(null, tot);
    var X = function (i) { return pad + i / (days.length - 1) * (W - 2 * pad); };
    var sc = (H - 2 * pad) / mx;
    var base = days.map(function (d, i) { return (H - tot[i] * sc) / 2; });
    var acc = days.map(function () { return 0; });
    return models.map(function (m) {
      var upper = days.map(function (d, i) { return base[i] + acc[i] + d[m.k] * sc; });
      var lower = days.map(function (d, i) { return base[i] + acc[i]; });
      acc = acc.map(function (v, i) { return v + days[i][m.k] * sc; });
      var top = days.map(function (d, i) { return [X(i), upper[i]]; });
      var bot = days.map(function (d, i) { return [X(i), lower[i]]; }).reverse();
      return { color: m.color, d: 'M' + smooth(top) + ' L' + smooth(bot) + ' Z' };
    });
  }

  // ── tiny deterministic sparkline ──
  function spark(sh) {
    var v = 50, p = [];
    for (var i = 0; i < 12; i++) { v += (Math.sin(i * 1.3 + sh) + Math.cos(i * 0.7)) * 7; p.push(Math.max(6, Math.min(28, v % 30 + 4))); }
    var X = function (i) { return i / 11 * 92; };
    var line = 'M' + p.map(function (y, i) { return X(i).toFixed(1) + ',' + (32 - y).toFixed(1); }).join(' L');
    return { line: line, area: line + ' L92,34 L0,34 Z' };
  }

  // ── three-quarter gauge ──
  function gauge(pct) {
    var r = 34, circ = 2 * Math.PI * r, vis = circ * 0.75, fill = vis * pct / 100;
    return { r: r, track: vis.toFixed(1) + ' ' + circ.toFixed(1), val: fill.toFixed(1) + ' ' + circ.toFixed(1) };
  }

  /* ── CONTEXT-WINDOW STRATA COLUMN ──────────────────────────────────────────
     Shared by Prune and the Context Editor. Turns a list of segments into
     proportional vertical bands + a matching minimap, with optional
     compaction-wall markers slotted between them.

     segs:  [{ label, tokens, color, dim?(0..1), cut? }]
     walls: array of indices — a wall is drawn BEFORE the segment at that index
     opts:  { height=430, fmt }
     → { total, items:[ {wall:true} | {wall:false,label,tok,frac,bandStyle,miniStyle} ] }
  ──────────────────────────────────────────────────────────────────────────── */
  function strataColumn(segs, walls, opts) {
    opts = opts || {}; walls = walls || [];
    var H = opts.height || 430;
    var fmt = opts.fmt || function (n) { return String(n); };
    var total = segs.reduce(function (a, s) { return a + (s.tokens || 0); }, 0) || 1;
    var items = [];
    segs.forEach(function (s, i) {
      if (walls.indexOf(i) >= 0) items.push({ wall: true });
      var op = s.cut ? 0.3 : (s.dim != null ? s.dim : 1);
      var frac = (s.tokens || 0) / total;
      var col = s.color || 'var(--fc-blue)';
      items.push({
        wall: false, label: s.label, tok: fmt(s.tokens || 0) + ' tok', frac: frac, go: s.go,
        bandStyle: 'height:' + (frac * H).toFixed(1) + 'px;min-height:34px;border-radius:6px;display:flex;' +
          'flex-direction:column;justify-content:center;gap:3px;padding:6px 11px;background:color-mix(in srgb, ' +
          col + ' 22%, var(--fc-surface-2));border-left:3px solid ' + col + ';opacity:' + op + ';cursor:pointer;overflow:hidden',
        miniStyle: 'flex:' + Math.max(1, Math.round((s.tokens || 0) / 80)) + ' 1 0;width:100%;background:' +
          col + ';opacity:' + op + ';cursor:pointer'
      });
    });
    return { total: total, totalLabel: fmt(total) + ' tok · ' + segs.length + ' threads', items: items };
  }

  Fable.shapes = {
    hexPath: hexPath, skCrystal: skCrystal, pulsePath: pulsePath, smooth: smooth,
    spiral: spiral, stream: stream, spark: spark, gauge: gauge, strataColumn: strataColumn
  };
})(typeof window !== 'undefined' ? window : this);
