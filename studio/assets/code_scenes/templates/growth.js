// growth: a quantity over time ("$10,000 doubles every 9 years", "the penny on day 5, 10,
// 20, 30", "3% inflation halves it in 24 years").
//
// style "bars": one bar per point. With stack=true (values must not decrease) every new bar
//   is a copy of the previous bar slid over, plus the new growth dropped on top in the
//   accent colour, so "each step matches everything before it" is visible.
// style "line": the curve reaches each point exactly when its number is said; between
//   points it is interpolated exponentially (curve="exponential", all values > 0) or linearly.
// baseline: an optional dashed grey comparison series (e.g. the linear guess).
// note: an optional bracket + short text on one point (default: the last one).
//
// params: title?, style?, stack?, curve?, points[{x, value, display, label?, at?, label_at?}],
//         baseline?{label, points[{x, value}], at?}, note?{text, at?, target?}, y_max?,
//         y_ticks?[{value, display}], tone?
(function () {
  'use strict';
  CS.templates.growth = function (api, params, P) {
    const S = P.safe, st = P.style;
    const pts = params.points;
    const n = pts.length;
    const style = params.style || 'bars';
    const stack = style === 'bars' && !!params.stack;
    const accent = params.tone && params.tone !== 'ink' ? params.tone : 'good';
    const right = P.presenter ? P.presenterX - 170 : S.right - 30;
    const left = S.left + (params.y_ticks ? 110 : 40);
    const titleY = S.top + 72;
    const base = S.bottom - 100;
    const top = S.top + (params.title ? 190 : 100) + 60;
    const baseVals = params.baseline ? params.baseline.points.map((p) => p.value) : [];
    const yMax = params.y_max || Math.max(...pts.map((p) => p.value), ...baseVals) * 1.08 || 1;
    const Y = (v) => base - (v / yMax) * (base - top);
    const xs = pts.map((p) => p.x);
    const xMin = Math.min(...xs), xMax = Math.max(...xs);
    const X = (x) => left + 30 + ((x - xMin) / ((xMax - xMin) || 1)) * (right - left - 60);
    const times = pts.map((p, k) => (p.t == null ? (k === 0 ? 0 : 0.8 + 1.1 * (k - 1)) : p.t));
    const labelTimes = pts.map((p, k) => (p.label_t == null ? times[k] - 0.6 : p.label_t));
    const curve = params.curve || (pts.every((p) => p.value > 0) ? 'exponential' : 'linear');

    // bars geometry: evenly spaced by index
    const barW = Math.min(170, (right - left) / (n * 1.65));
    const bgap = (right - left - n * barW) / (n + 1);
    const bx = (k) => left + bgap * (k + 1) + barW * k;

    function valueAtX(x) {
      for (let k = 1; k < n; k++) {
        if (x <= pts[k].x || k === n - 1) {
          const a = pts[k - 1], b = pts[k], f = api.clamp((x - a.x) / ((b.x - a.x) || 1));
          if (curve === 'exponential' && a.value > 0 && b.value > 0) return a.value * Math.pow(b.value / a.value, f);
          return api.lerp(a.value, b.value, f);
        }
      }
      return pts[0].value;
    }

    // x labels: size and row fixed up front; a label that would touch its left neighbour
    // drops to a second row (close points such as day 28 / day 30)
    const xLabel = pts.map((p, k) => {
      const cx = style === 'bars' ? bx(k) + barW / 2 : X(p.x);
      const size = p.label ? api.fit(p.label, style === 'bars' ? barW + bgap * 0.8 : 190, 42, 26) : 0;
      return { cx, size, w: p.label ? api.measure(p.label, size) : 0, row: 0 };
    });
    for (let k = 1; k < n; k++) {
      const a = xLabel[k - 1], b = xLabel[k];
      if (a.w && b.w && a.row === 0 && b.cx - b.w / 2 < a.cx + a.w / 2 + 12) b.row = 1;
    }
    function drawXLabel(k, t) {
      if (!pts[k].label) return;
      const L = xLabel[k], a = api.ramp(t, labelTimes[k], labelTimes[k] + 0.35);
      if (L.row) api.line(L.cx, base + 8, L.cx, base + 48, { w: 2, color: st.grey, alpha: a * 0.8, seed: 90 + k });
      api.text(pts[k].label, L.cx, base + 50 + L.row * 42, { size: L.size, alpha: a, color: k === 0 ? st.grey : st.ink });
    }

    function drawValue(k, x, y, t, big) {
      const pp = api.pop(t, times[k]);
      if (t < times[k]) return;
      const last = k === n - 1;
      api.text(pts[k].display, x, y, { size: big ? 62 : 50, color: last ? st[accent + 'Text'] : st.ink, scale: pp.scale, alpha: pp.alpha });
    }

    function drawBars(t) {
      pts.forEach((p, k) => {
        drawXLabel(k, t);
        if (t < (k === 0 ? times[0] : Math.min(times[k] - 0.9, labelTimes[k]))) return;
        const x = bx(k);
        if (!stack || k === 0) {
          const h = (p.value / yMax) * (base - top) * (k === 0 && times[0] <= 0 ? 1 : api.spring(t - times[k], 10, 0.74));
          if (h > 1) {
            api.wash(x, base - h, barW, h, '#ffffff', 0.3);
            api.hatch(x, base - h, barW, h, { color: k === 0 || !params.tone ? st.ink : st[accent], gap: 20, alpha: 0.55, seed: 100 + k * 9 });
            api.rect(x, base - h, barW, h, { w: 3.4, seed: 140 + k * 5 });
          }
          drawValue(k, x + barW / 2, base - h - 22, t, k === n - 1);
          return;
        }
        // stacked growth: slide a copy of the previous bar over, then drop the increment on it
        const prev = pts[k - 1].value, inc = p.value - prev;
        const hPrev = (prev / yMax) * (base - top), hInc = (inc / yMax) * (base - top);
        const slideStart = Math.max(times[k - 1] + 0.25, times[k] - 0.9);
        const s = api.ease.inOut(api.ramp(t, slideStart, times[k] - 0.05));
        const cx = api.lerp(bx(k - 1), x, s);
        if (t < times[k]) {
          api.hatch(cx, base - hPrev, barW, hPrev, { color: st.ink, gap: 22, alpha: 0.45, seed: 200 + k * 7 });
          api.rect(cx, base - hPrev, barW, hPrev, { w: 3, dash: [12, 9], seed: 220 + k * 5 });
          return;
        }
        const drop = api.spring(t - times[k], 15, 0.7);
        const lift = (1 - api.clamp(drop, 0, 1)) * 140;
        api.wash(x, base - hPrev - hInc, barW, hPrev + hInc, '#ffffff', 0.3);
        api.hatch(x, base - hPrev, barW, hPrev, { color: st.ink, gap: 22, alpha: 0.5, seed: 240 + k * 7 });
        const topY = base - hPrev - hInc * api.clamp(drop, 0, 1.08);
        const emph = params.note && (params.note.target == null ? n - 1 : params.note.target) === k
          ? api.ramp(t, noteT, noteT + 0.6) : 0;
        api.wash(x, topY, barW, base - hPrev - topY, st[accent], 0.14 + 0.12 * emph);
        api.hatch(x, topY, barW, base - hPrev - topY, { color: st[accent], gap: 15, alpha: 0.9, seed: 260 + k * 7 });
        api.line(x, base - hPrev, x + barW, base - hPrev, { w: 2.4, dash: [10, 8], seed: 280 + k });
        api.rect(x, topY, barW, base - topY, { w: 3.4, seed: 300 + k * 5 });
        if (lift > 1) api.rect(x, topY - lift, barW, hInc, { w: 3, color: st[accent], alpha: api.clamp(1.4 * (1 - drop)), seed: 320 + k * 5 });
        drawValue(k, x + barW / 2, topY - 24, t, k === n - 1);
      });
    }

    function drawLine(t) {
      // y axis + baseline
      api.line(left, base, right, base, { w: 3.6, seed: 11, progress: api.ease.out(api.ramp(t, 0, 0.6)) });
      api.line(left, base, left, top - 40, { w: 3.6, seed: 12, progress: api.ease.out(api.ramp(t, 0, 0.6)) });
      // growing curve: reaches point k at times[k]
      const samples = [];
      for (let k = 0; k < n; k++) {
        if (k === 0) { if (t >= times[0]) samples.push([X(pts[0].x), Y(pts[0].value)]); continue; }
        const segStart = Math.max(times[k - 1], times[k] - 1.0);
        const f = api.ease.inOut(api.ramp(t, segStart, times[k]));
        if (f <= 0) break;
        const steps = 28;
        for (let j = 1; j <= steps; j++) {
          const g = j / steps;
          if (g > f) break;
          const x = api.lerp(pts[k - 1].x, pts[k].x, g);
          samples.push([X(x), Y(valueAtX(x))]);
        }
        if (f < 1) {
          const x = api.lerp(pts[k - 1].x, pts[k].x, f);
          samples.push([X(x), Y(valueAtX(x))]);
          break;
        }
      }
      if (samples.length > 1) api.path(samples, { w: 5, color: st[accent + 'Text'], seed: 400, amp: 0.8 });
      pts.forEach((p, k) => {
        drawXLabel(k, t);
        if (t < times[k]) return;
        const pp = api.pop(t, times[k]);
        const x = X(p.x), y = Y(p.value);
        api.circle(x, y, 9 * pp.scale, { w: 3, fill: st[accent + 'Text'], fillAlpha: 1, seed: 420 + k });
        const upRight = k === 0;
        api.text(p.display, upRight ? x + 16 : x - 18, y - 20, { size: k === n - 1 ? 62 : 46, align: upRight ? 'left' : 'right',
          color: k === n - 1 ? st[accent + 'Text'] : st.ink, scale: pp.scale, alpha: pp.alpha });
      });
    }

    function drawBaseline(t) {
      const b = params.baseline;
      if (!b) return;
      const tb = b.t == null ? times[Math.min(1, n - 1)] : b.t;
      const p = api.ease.out(api.ramp(t, tb, tb + 0.9));
      if (p <= 0) return;
      const pos = (q) => style === 'bars'
        ? [bx(api.clamp(Math.round(((q.x - xMin) / ((xMax - xMin) || 1)) * (n - 1)), 0, n - 1)) + barW / 2, Y(q.value)]
        : [X(q.x), Y(q.value)];
      const line = b.points.map(pos);
      api.path(line, { w: 3.4, color: st.grey, dash: [14, 11], progress: p, seed: 500 });
      const [lx, ly] = line[0];
      const size = api.fit(b.label, 520, 44, 28);
      api.text(b.label, lx + 12, ly - 22, { size, align: 'left', color: st.grey, alpha: api.ramp(t, tb + 0.5, tb + 0.9) });
    }

    const note = params.note || null;
    const noteT = note ? (note.t == null ? Math.max(...times) + 1.4 : note.t) : Infinity;
    function drawNote(t) {
      if (!note || t < noteT) return;
      const k = note.target == null ? n - 1 : note.target;
      const a = api.ramp(t, noteT, noteT + 0.5);
      const color = st[accent + 'Text'];
      let x0, y0, y1;
      if (style === 'bars') {
        x0 = bx(k) + barW + 22;
        y1 = Y(pts[k].value);
        y0 = stack && k > 0 ? Y(pts[k - 1].value) : base;
      } else {
        x0 = X(pts[k].x) + 26;
        y1 = Y(pts[k].value);
        y0 = k > 0 ? Y(pts[k - 1].value) : base;
      }
      api.line(x0, y1 + 6, x0 + 20, y1 + 6, { w: 3, color, alpha: a, seed: 700 });
      api.line(x0 + 20, y1 + 6, x0 + 20, y0 - 6, { w: 3, color, alpha: a, seed: 701, progress: api.ramp(t, noteT, noteT + 0.4) });
      api.line(x0, y0 - 6, x0 + 20, y0 - 6, { w: 3, color, alpha: api.ramp(t, noteT + 0.3, noteT + 0.5), seed: 702 });
      const lines = String(note.text).split('\n');
      const room = (P.presenter ? P.presenterX - 90 : S.right) - (x0 + 40);
      const midY = (y0 + y1) / 2;
      const lineA = (i) => api.ramp(t, noteT + 0.2 + 0.25 * i, noteT + 0.6 + 0.25 * i);
      if (room >= 300) {
        const size = Math.min(...lines.map((s) => api.fit(s, room, 46, 28)));
        const step = size + 8;
        lines.forEach((s, i) => api.text(s, x0 + 36, midY - ((lines.length - 1) * step) / 2 + i * step + size * 0.35,
          { size, align: 'left', color, alpha: lineA(i) }));
      } else {
        // no room between the bar and the presenter: write it in the empty space left of the bar
        const barLeft = style === 'bars' ? bx(k) : X(pts[k].x) - 24;
        const textRight = barLeft - 70;
        const size = Math.min(...lines.map((s) => api.fit(s, textRight - (S.left + 40), 50, 28)));
        const step = size + 8;
        // keep the block above the previous point's value label (it sits just above y0)
        const lastBase = Math.min(midY + ((lines.length - 1) * step) / 2 + size * 0.35, y0 - 100);
        const firstBase = lastBase - (lines.length - 1) * step;
        lines.forEach((s, i) => api.text(s, textRight, firstBase + i * step, { size, align: 'right', color, alpha: lineA(i) }));
        const ay = api.clamp(firstBase + ((lines.length - 1) * step) / 2 - size * 0.3, y1 + 10, y0 - 10);
        api.arrow(textRight + 14, ay, barLeft - 12, ay, { w: 3.4, color, head: 16, seed: 710,
          progress: api.ease.out(api.ramp(t, noteT + 0.35, noteT + 0.8)) });
      }
    }

    function pointTarget(t) {
      const seq = pts.map((p, k) => ({
        t: times[k],
        x: style === 'bars' ? bx(k) + barW / 2 : X(p.x),
        y: Y(p.value) - 60,
      })).filter((s) => s.t > 0.05).sort((a, b) => a.t - b.t);
      if (!seq.length || t < seq[0].t) return null;
      let x = seq[0].x, y = seq[0].y;
      for (let k = 1; k < seq.length; k++) {
        const w = api.spring(t - seq[k].t, 9, 0.85);
        x += (seq[k].x - seq[k - 1].x) * w; y += (seq[k].y - seq[k - 1].y) * w;
      }
      return { x, y, amount: api.spring(t - seq[0].t, 8, 0.8) };
    }

    return {
      draw(t) {
        if (params.title) {
          const size = api.fit(params.title, right - left, 76, 40);
          api.text(params.title, S.left, titleY, { size, align: 'left', alpha: api.ramp(t, 0, 0.35) });
        }
        if (params.y_ticks) {
          params.y_ticks.forEach((tk, i) => {
            const y = Y(tk.value), a = api.ramp(t, 0.1, 0.5);
            api.line(left - 12, y, left + 12, y, { w: 2.6, alpha: a, seed: 30 + i });
            api.text(tk.display, left - 22, y + 11, { size: 28, color: st.grey, align: 'right', alpha: a });
          });
          if (style === 'bars') api.line(left, base, left, top - 40, { w: 3.6, seed: 13, progress: api.ease.out(api.ramp(t, 0, 0.6)) });
        }
        if (style === 'bars') {
          api.line(left, base, right, base, { w: 3.6, seed: 11, progress: api.ease.out(api.ramp(t, 0, 0.6)) });
          drawBars(t);
        } else {
          drawLine(t);
        }
        drawBaseline(t);
        drawNote(t);
        const tgt = t >= noteT ? { x: (style === 'bars' ? bx(n - 1) + barW / 2 : X(pts[n - 1].x)), y: Y(pts[n - 1].value) - 60,
          amount: 1 } : pointTarget(t);
        api.presenter(t, tgt ? { point: tgt, amount: tgt.amount } : {});
      },
    };
  };
})();
