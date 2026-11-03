// number_line: values placed on a scale, for anchoring ("the wheel stopped on 10 -> guesses
// of 25%; on 65 -> 45%", "listed at $65,900 vs $83,900 -> valued at $67,811 vs $75,190").
// Up to two rows, one shared scale. An anchor is a red flag above its line; an estimate is
// a green marker below it; when a row has both, an amber arc runs from the anchor to the
// estimate (the guess lands where the anchor dragged it).
//
// params: title?, min, max, min_display?, max_display?, rows?[{label, at?}],
//         markers[{row?, value, display, kind("anchor"|"estimate"|"mark"), label?, at?}]
(function () {
  'use strict';
  CS.templates.number_line = function (api, params, P) {
    const S = P.safe, st = P.style;
    const rows = params.rows && params.rows.length ? params.rows : [{ label: '' }];
    const markers = params.markers;
    const labelled = rows.some((r) => r.label);
    const rowLabelW = labelled ? 300 : 0;
    const right = P.presenter ? P.presenterX - 200 : S.right - 60;
    const left = S.left + rowLabelW + (labelled ? 70 : 60);
    const titleY = S.top + 72;
    const top = S.top + (params.title ? 150 : 60);
    const bottom = S.bottom - 40;
    const H = bottom - top;
    const lineY = rows.length === 1 ? [top + H * 0.5] : [top + H * 0.3 + 20, top + H * 0.78];
    const X = (v) => left + ((v - params.min) / ((params.max - params.min) || 1)) * (right - left);
    const rowTimes = rows.map((r, i) => (r.t == null ? 0.2 + 0.25 * i : r.t));
    const times = markers.map((m, i) => (m.t == null ? 0.6 + 0.7 * i : m.t));

    function flag(x, y, t0, t, display, seed) {
      const g = api.spring(t - t0, 14, 0.65), h = 84 * api.clamp(g, 0, 1.1);
      if (h < 2) return;
      api.line(x, y, x, y - h, { w: 4.4, color: st.badText, seed });
      const fy = y - h;
      api.path([[x, fy], [x + 50, fy + 15], [x, fy + 32], [x, fy]], { w: 3.6, color: st.bad, seed: seed + 3 });
      api.wash(x + 1, fy + 4, 30, 24, st.bad, 0.25 * api.clamp(g));
      const pp = api.pop(t, t0 + 0.1);
      api.text(display, x, fy - 16, { size: 58, color: st.badText, scale: pp.scale, alpha: pp.alpha });
    }

    function marker(x, y, t0, t, display, label, seed) {
      if (t < t0) return;
      const pp = api.pop(t, t0), s = pp.scale;
      api.path([[x, y + 8], [x - 17 * s, y + 40 * s], [x + 17 * s, y + 40 * s], [x, y + 8]], { w: 3.6, color: st.goodText, seed });
      api.text(display, x, y + 90, { size: 56, color: st.goodText, scale: s, alpha: pp.alpha });
      if (label) api.text(label, x, y + 128, { size: 34, alpha: api.ramp(t, t0 + 0.25, t0 + 0.6) });
    }

    function tick(x, y, t0, t, display, label, seed) {
      if (t < t0) return;
      const pp = api.pop(t, t0);
      api.line(x, y - 24, x, y + 24, { w: 4.4, seed });
      api.text(display, x, y - 40, { size: 52, scale: pp.scale, alpha: pp.alpha });
      if (label) api.text(label, x, y + 66, { size: 34, alpha: api.ramp(t, t0 + 0.25, t0 + 0.6) });
    }

    function pointTarget(t) {
      const seq = markers.map((m, i) => ({ t: times[i], x: X(m.value), y: lineY[m.row || 0] + (m.kind === 'anchor' ? -150 : 60) }))
        .sort((a, b) => a.t - b.t);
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
          const size = api.fit(params.title, (P.presenter ? P.presenterX - 150 : S.right) - S.left, 76, 40);
          api.text(params.title, S.left, titleY, { size, align: 'left', alpha: api.ramp(t, 0, 0.35) });
        }
        rows.forEach((r, i) => {
          const y = lineY[i], tr = rowTimes[i];
          const p = api.ease.out(api.ramp(t, tr, tr + 0.7));
          api.arrow(left - 20, y, right + 40, y, { w: 3.8, progress: p, seed: 20 + i * 9, head: 18 });
          for (let k = 0; k <= 10; k++) {
            const x = left + (k / 10) * (right - left), big = k % 5 === 0;
            api.line(x, y - (big ? 15 : 9), x, y + (big ? 15 : 9), { w: 2.6, color: st.grey,
              alpha: api.ramp(t, tr + 0.2 + k * 0.03, tr + 0.4 + k * 0.03), seed: 40 + i * 20 + k });
          }
          const ea = api.ramp(t, tr + 0.4, tr + 0.8);
          if (params.min_display) api.text(params.min_display, left, y + 54, { size: 36, color: st.grey, alpha: ea });
          if (params.max_display) api.text(params.max_display, right, y + 54, { size: 36, color: st.grey, alpha: ea });
          if (r.label) {
            const size = api.fit(r.label, rowLabelW * 1.9, 46, 30);
            const lines = api.wrap(r.label, rowLabelW, size, 2);
            lines.forEach((ln, k) => api.text(ln, S.left, y - ((lines.length - 1) * (size + 6)) / 2 + k * (size + 6) + size * 0.35,
              { size, align: 'left', alpha: api.ramp(t, tr, tr + 0.4) }));
          }
        });
        markers.forEach((m, i) => {
          if (m.kind !== 'estimate') return;
          const row = m.row || 0;
          const a = markers.findIndex((q) => q.kind === 'anchor' && (q.row || 0) === row);
          if (a < 0) return;
          const t0 = Math.max(times[i], times[a]);
          const p = api.ease.inOut(api.ramp(t, t0, t0 + 0.7));
          if (p <= 0) return;
          const y = lineY[row], ax = X(markers[a].value), ex = X(m.value);
          api.arrow(ax + (ex > ax ? 8 : -8), y - 30, ex, y - 10, { w: 3.6, color: st.warn, dash: [12, 9],
            bend: ex > ax ? -70 : 70, progress: p, seed: 800 + i, head: 16 });
        });
        markers.forEach((m, i) => {
          const y = lineY[m.row || 0], x = X(m.value);
          if (m.kind === 'anchor') flag(x, y, times[i], t, m.display, 600 + i * 11);
          else if (m.kind === 'estimate') marker(x, y, times[i], t, m.display, m.label, 700 + i * 11);
          else tick(x, y, times[i], t, m.display, m.label, 750 + i * 11);
        });
        const tgt = pointTarget(t);
        api.presenter(t, tgt ? { point: tgt, amount: tgt.amount } : {});
      },
    };
  };
})();
