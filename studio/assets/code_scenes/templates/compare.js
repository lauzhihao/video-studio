// compare: 2-4 bars side by side ("68% vs 29%", "$33.45 vs $11.73", guess vs reality).
// Category labels and empty dashed slots are on screen from the start; each bar grows on
// the word that says its number, and its value label pops at the same moment.
//
// params: title?, items[{label, value, display, tone?, at?}], scale_max?,
//         delta?{from, to, label, at?}
(function () {
  'use strict';
  CS.templates.compare = function (api, params, P) {
    const S = P.safe, st = P.style;
    const items = params.items;
    const n = items.length;
    const right = P.presenter ? P.presenterX - 150 : S.right;
    const left = S.left;
    const titleY = S.top + 72;
    const base = S.bottom - 112;
    const top = S.top + (params.title ? 215 : 120);
    const maxH = base - top;
    // a delta arc and its label need headroom above the tallest bar
    const scaleMax = Math.max(params.scale_max || 0, Math.max(...items.map((it) => it.value)) * (params.delta ? 1.45 : 1.12)) || 1;
    const avail = right - left - 60;
    const barW = Math.min(230, avail / (n * 1.8));
    const gap = (avail - n * barW) / (n + 1);
    const xs = items.map((_, i) => left + 30 + gap * (i + 1) + barW * i);
    const times = items.map((it, i) => (it.t == null ? 0.45 + 0.6 * i : it.t));
    const tone = (it) => (it.tone && it.tone !== 'ink' ? st[it.tone] || st.ink : st.ink);
    const heightAt = (i, t) => (items[i].value / scaleMax) * maxH * api.spring(t - times[i], 10, 0.74);
    const labelSize = api.fit(items.reduce((a, b) => (b.label.length > a.length ? b.label : a), ''), barW + gap * 0.9, 46, 30);

    // Presenter target: a sum of springs, one per beat, so the arm glides bar to bar.
    const beats = items.map((it, i) => ({ t: times[i], x: xs[i] + barW / 2, y: () => base - (items[i].value / scaleMax) * maxH }));
    const delta = params.delta || null;
    const dT = delta ? (delta.t == null ? Math.max(...times) + 1.2 : delta.t) : null;

    function pointTarget(t) {
      const seq = beats.slice().sort((a, b) => a.t - b.t);
      if (!seq.length || t < seq[0].t) return null;
      let x = seq[0].x, y = seq[0].y();
      for (let k = 1; k < seq.length; k++) {
        const w = api.spring(t - seq[k].t, 9, 0.85);
        x += (seq[k].x - seq[k - 1].x) * w; y += (seq[k].y() - seq[k - 1].y()) * w;
      }
      return { x, y: y - 40, amount: api.spring(t - seq[0].t, 8, 0.8) };
    }

    return {
      draw(t) {
        if (params.title) {
          const size = api.fit(params.title, right - left, 76, 40);
          api.text(params.title, left, titleY, { size, align: 'left', alpha: api.ramp(t, 0, 0.35) });
        }
        // baseline writes on first
        api.line(left, base, right, base, { w: 3.6, seed: 11, progress: api.ease.out(api.ramp(t, 0, 0.6)) });

        items.forEach((it, i) => {
          const x = xs[i], cx = x + barW / 2;
          const la = api.ramp(t, 0.15 + 0.12 * i, 0.5 + 0.12 * i);
          const lines = api.wrap(it.label, barW + gap * 0.9, labelSize, 2);
          lines.forEach((ln, k) => api.text(ln, cx, base + 50 + k * 42, { size: labelSize, alpha: la }));
          const h = heightAt(i, t);
          const full = (it.value / scaleMax) * maxH;
          if (t < times[i] + 0.05) {
            // empty dashed slot: where the bar is going to be
            api.rect(x, base - full, barW, full, { w: 2.2, color: st.grey, dash: [10, 9], alpha: 0.55 * la, seed: 40 + i });
          }
          if (h > 1) {
            api.wash(x, base - h, barW, h, '#ffffff', 0.28);
            api.hatch(x, base - h, barW, h, { color: tone(it), gap: it.tone && it.tone !== 'ink' ? 14 : 20, alpha: 0.85, seed: 60 + i * 7 });
            api.rect(x, base - h, barW, h, { w: 3.4, seed: 80 + i * 5 });
          }
          const pop = api.pop(t, times[i]);
          if (t >= times[i]) {
            const col = it.tone && it.tone !== 'ink' ? st[it.tone + 'Text'] || tone(it) : st.ink;
            api.text(it.display, cx, base - h - 24, { size: 76, color: col, scale: pop.scale, alpha: pop.alpha });
          }
        });

        if (delta && t >= dT) {
          const a = items[delta.from], b = items[delta.to];
          const ax = xs[delta.from] + barW / 2, bx = xs[delta.to] + barW / 2;
          const ay = base - (a.value / scaleMax) * maxH - 110, by = base - (b.value / scaleMax) * maxH - 110;
          const p = api.ease.out(api.ramp(t, dT, dT + 0.7));
          api.arrow(ax, ay, bx, by, { color: st.warn, w: 4.2, bend: -70, progress: p, seed: 300, head: 22 });
          const mx = (ax + bx) / 2, my = Math.min(ay, by) - 70;
          const size = api.fit(delta.label, Math.abs(bx - ax) + 260, 56, 32);
          const pp = api.pop(t, dT + 0.35);
          api.text(delta.label, mx, my, { size, color: st.warnText, scale: pp.scale, alpha: pp.alpha });
        }

        const tgt = pointTarget(t);
        api.presenter(t, tgt ? { point: tgt, amount: tgt.amount } : {});
      },
    };
  };
})();
