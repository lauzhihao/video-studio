// proportion: "54% chose the worse trip", "95% denied it" - a big number plus a grid that
// fills to the share, for one group or two groups side by side.
// icon "person": 20 stick figures, 5% each (the share is rounded to the nearest 5%);
// icon "dot": a 10x10 grid, 1% each.
//
// params: title?, icon?("person"|"dot"), groups[{value, display, label, tone?, at?}] (1-2)
(function () {
  'use strict';
  CS.templates.proportion = function (api, params, P) {
    const S = P.safe, st = P.style;
    const groups = params.groups;
    const icon = params.icon || 'person';
    const two = groups.length === 2;
    const right = P.presenter ? P.presenterX - 150 : S.right;
    const left = S.left;
    const titleY = S.top + 72;
    const top = S.top + (params.title ? 150 : 60);
    const bottom = S.bottom - 20;
    const times = groups.map((g, i) => (g.t == null ? 0.5 + 1.2 * i : g.t));
    const N = icon === 'dot' ? 100 : 20;
    const cols = icon === 'dot' ? 10 : (two ? 5 : 10);
    const rows = Math.ceil(N / cols);
    const rowK = icon === 'dot' ? 1 : 1.9;       // row pitch in cells (people are taller than wide)
    const colW = (right - left) / groups.length;

    // One group's geometry: grid box (gx, gy, gw, gh), where its big number and label go.
    function layout(i) {
      if (two) {
        const numberH = 150, labelH = 100;
        const availH = bottom - top - numberH - labelH;
        const cell = Math.min((colW - 90) / cols, availH / (rows * rowK));
        const gw = cell * cols, gh = cell * rows * rowK;
        const gx = left + colW * i + (colW - gw) / 2, gy = top + numberH;
        return { gx, gy, gw, gh, cell, numX: gx + gw / 2, numY: top + 118, numSize: 128,
          labelX: gx + gw / 2, labelY: gy + gh + 58, labelW: colW - 40, align: 'center' };
      }
      const blockW = (right - left) * 0.6;
      const cell = Math.min(blockW / cols, (bottom - top - 40) / (rows * rowK));
      const gw = cell * cols, gh = cell * rows * rowK;
      const gx = left + 10, gy = top + (bottom - top - gh) / 2;
      const numX = gx + gw + 60, labelW = right - numX - 10;
      return { gx, gy, gw, gh, cell, numX, numY: gy + gh / 2 + 40, numSize: 210,
        labelX: numX, labelY: gy + gh / 2 + 120, labelW, align: 'left' };
    }

    function person(x, y, h, filled, color, seed, fade) {
      const r = h * 0.14, headY = y + r, neck = y + 2 * r + 2, hip = y + h * 0.62, foot = y + h;
      const o = { w: Math.max(2.6, h * 0.04), color: filled ? color : st.grey, alpha: filled ? 1 : 0.5 * fade, seed, amp: 0.8 };
      api.circle(x, headY, r, { ...o, fill: filled ? color : null, fillAlpha: 0.9 });
      api.line(x, neck, x, hip, { ...o, seed: seed + 1 });
      api.line(x, neck + h * 0.08, x - h * 0.2, neck + h * 0.28, { ...o, seed: seed + 2 });
      api.line(x, neck + h * 0.08, x + h * 0.2, neck + h * 0.28, { ...o, seed: seed + 3 });
      api.line(x, hip, x - h * 0.16, foot, { ...o, seed: seed + 4 });
      api.line(x, hip, x + h * 0.16, foot, { ...o, seed: seed + 5 });
    }

    function pointTarget(t) {
      const seq = groups.map((g, i) => {
        const L = layout(i);
        return { t: times[i], x: two ? L.numX : L.numX + 150, y: L.numY - L.numSize * 0.45 };
      }).sort((a, b) => a.t - b.t);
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
          api.text(params.title, left, titleY, { size, align: 'left', alpha: api.ramp(t, 0, 0.35) });
        }
        groups.forEach((g, i) => {
          const L = layout(i), tg = times[i];
          const color = g.tone && g.tone !== 'ink' ? st[g.tone] : st.good;
          const textColor = g.tone && g.tone !== 'ink' ? st[g.tone + 'Text'] : st.goodText;
          const target = Math.round((Math.max(0, Math.min(100, g.value)) / 100) * N);
          const filled = Math.round(target * api.ease.inOut(api.ramp(t, tg, tg + 0.9)));
          const appear = api.ramp(t, 0.1 + 0.2 * i, 0.6 + 0.2 * i);
          for (let k = 0; k < N; k++) {
            const r = Math.floor(k / cols), c = k % cols, on = k < filled;
            if (icon === 'dot') {
              const cx = L.gx + (c + 0.5) * L.cell, cy = L.gy + (r + 0.5) * L.cell;
              api.circle(cx, cy, L.cell * 0.3, { w: 2.4, color: on ? color : st.grey, alpha: on ? 1 : 0.5 * appear,
                fill: on ? color : null, fillAlpha: 0.85, seed: 500 + k, amp: 0.6 });
            } else if (appear > 0.02 || on) {
              person(L.gx + (c + 0.5) * L.cell, L.gy + r * L.cell * rowK, L.cell * 1.7, on, color, 600 + k * 9, appear);
            }
          }
          const pp = api.pop(t, tg);
          api.text(g.display, L.numX, L.numY, { size: L.numSize, color: textColor, align: L.align, scale: pp.scale, alpha: pp.alpha });
          const size = api.fit(g.label, L.labelW * 1.8, 48, 30);
          const lines = api.wrap(g.label, L.labelW, size, 2);
          const la = two ? api.ramp(t, 0.2 + 0.2 * i, 0.6 + 0.2 * i) : api.ramp(t, tg + 0.2, tg + 0.7);
          lines.forEach((ln, k) => api.text(ln, L.labelX, L.labelY + k * (size + 8), { size, align: L.align, alpha: la }));
        });
        const tgt = pointTarget(t);
        api.presenter(t, tgt ? { point: tgt, amount: tgt.amount } : {});
      },
    };
  };
})();
