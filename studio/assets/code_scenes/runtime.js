// runtime.js - shared drawing kit for code-rendered shots (studio/code_scene.py).
//
// Every pixel is a pure function of t (seconds into the shot): no timers, no CSS
// transitions, no state carried between frames, so any frame can be rendered alone
// and a re-render is identical. The renderer (studio/code_scene_render.mjs) calls
// CS.boot(payload) once, then window.renderFrame(n) for n = 0..frames-1.
//
// Look: black ink on the project's own paper tone, lines re-jittered 12 times a second
// ("on twos" at 24 fps, like hand-drawn animation), diagonal hatching for fills, three
// accent inks (good / bad / warn). Nothing is drawn below CS.safe.bottom, where the
// burned karaoke subtitles sit.
(function () {
  'use strict';
  const CS = (window.CS = { templates: {} });

  let P = null;            // payload from studio/code_scene.py
  let canvas = null;
  let ctx = null;
  let paper = null;        // paper texture, built once
  let scene = null;        // the template instance
  let BOIL = 0;            // jitter seed, changes 12x per second

  // ------------------------------------------------------------------ math
  const clamp = (x, a = 0, b = 1) => Math.min(b, Math.max(a, x));
  const lerp = (a, b, t) => a + (b - a) * t;
  const ramp = (t, a, b) => (b <= a ? (t >= b ? 1 : 0) : clamp((t - a) / (b - a)));
  const ease = {
    out: (x) => 1 - Math.pow(1 - x, 3),
    inOut: (x) => (x < 0.5 ? 4 * x * x * x : 1 - Math.pow(-2 * x + 2, 3) / 2),
  };
  // Closed-form spring step response: 0 at tau<=0, settles at 1, tiny overshoot for zeta<1.
  // A value that moves several times is a sum of these (one per change), so position and
  // velocity stay continuous and the frame is still a pure function of t.
  function spring(tau, omega = 14, zeta = 0.72) {
    if (tau <= 0) return 0;
    const wd = omega * Math.sqrt(1 - zeta * zeta);
    return 1 - Math.exp(-zeta * omega * tau) * (Math.cos(wd * tau) + (zeta * omega / wd) * Math.sin(wd * tau));
  }
  const hash = (n) => { const s = Math.sin(n * 127.1 + 311.7) * 43758.5453; return s - Math.floor(s); };
  const jit = (seed, amp) => (hash(seed * 13.37 + BOIL * 7.77) - 0.5) * 2 * amp * (P ? P.style.boil : 1);
  Object.assign(CS, { clamp, lerp, ramp, ease, spring, hash });

  // ------------------------------------------------------------------ ink
  function strokeStyle(o) {
    ctx.strokeStyle = o.color || P.style.ink;
    ctx.lineWidth = o.w || 3.2;
    ctx.lineCap = 'round';
    ctx.lineJoin = 'round';
    ctx.globalAlpha = o.alpha == null ? 1 : o.alpha;
    ctx.setLineDash(o.dash || []);
  }

  // Polyline with hand wobble. o.progress (0..1) draws only the first part of it by length,
  // which is how shapes "write on".
  function path(points, o = {}) {
    if (points.length < 2) return;
    const seed = o.seed || 1, amp = o.amp == null ? 1.2 : o.amp;
    const pts = [];
    for (let i = 0; i < points.length - 1; i++) {
      const [x1, y1] = points[i], [x2, y2] = points[i + 1];
      const len = Math.hypot(x2 - x1, y2 - y1), n = Math.max(1, Math.round(len / 38));
      const nx = -(y2 - y1) / (len || 1), ny = (x2 - x1) / (len || 1);
      for (let k = i === 0 ? 0 : 1; k <= n; k++) {
        const f = k / n, end = (i === 0 && k === 0) || (i === points.length - 2 && k === n);
        const off = jit(seed + i * 31 + k, end ? amp * 0.35 : amp);
        pts.push([x1 + (x2 - x1) * f + nx * off, y1 + (y2 - y1) * f + ny * off]);
      }
    }
    let total = 0;
    const seg = [];
    for (let i = 1; i < pts.length; i++) { const d = Math.hypot(pts[i][0] - pts[i - 1][0], pts[i][1] - pts[i - 1][1]); seg.push(d); total += d; }
    const want = o.progress == null ? total : clamp(o.progress) * total;
    if (want <= 0.5) return;
    ctx.save(); strokeStyle(o); ctx.beginPath(); ctx.moveTo(pts[0][0], pts[0][1]);
    let acc = 0;
    for (let i = 1; i < pts.length; i++) {
      if (acc + seg[i - 1] >= want) {
        const f = (want - acc) / (seg[i - 1] || 1);
        ctx.lineTo(lerp(pts[i - 1][0], pts[i][0], f), lerp(pts[i - 1][1], pts[i][1], f));
        break;
      }
      ctx.lineTo(pts[i][0], pts[i][1]);
      acc += seg[i - 1];
    }
    ctx.stroke(); ctx.restore();
  }
  const line = (x1, y1, x2, y2, o = {}) => path([[x1, y1], [x2, y2]], o);

  // Four separate strokes with a little overshoot at the corners, like a marker box.
  function rect(x, y, w, h, o = {}) {
    const s = o.seed || 7, os = 4;
    const p = o.progress == null ? 1 : clamp(o.progress);
    const q = (k) => clamp(p * 4 - k);
    line(x, y + h + os * 0.3, x, y - os * 0.5, { ...o, seed: s + 1, progress: q(0) });
    line(x - os * 0.5, y, x + w + os * 0.5, y, { ...o, seed: s + 2, progress: q(1) });
    line(x + w, y - os * 0.3, x + w, y + h + os * 0.5, { ...o, seed: s + 3, progress: q(2) });
    line(x + w + os * 0.4, y + h, x - os * 0.4, y + h, { ...o, seed: s + 4, progress: q(3) });
  }

  function circle(cx, cy, r, o = {}) {
    const n = Math.max(18, Math.round(r / 3)), pts = [];
    for (let i = 0; i <= n; i++) {
      const a = (i / n) * Math.PI * 2 - Math.PI / 2 + 0.2;
      const rr = r + jit((o.seed || 3) + (i % n), (o.amp == null ? 1.1 : o.amp));
      pts.push([cx + Math.cos(a) * rr, cy + Math.sin(a) * rr]);
    }
    if (o.fill) {
      ctx.save(); ctx.globalAlpha = o.fillAlpha == null ? 1 : o.fillAlpha; ctx.fillStyle = o.fill;
      ctx.beginPath(); pts.forEach(([x, y], i) => (i ? ctx.lineTo(x, y) : ctx.moveTo(x, y))); ctx.fill(); ctx.restore();
    }
    path(pts, { ...o, amp: 0 });
  }

  // Straight or bent arrow; the head is two short strokes.
  function arrow(x1, y1, x2, y2, o = {}) {
    const bend = o.bend || 0, pts = [];
    const mx = (x1 + x2) / 2, my = (y1 + y2) / 2, len = Math.hypot(x2 - x1, y2 - y1) || 1;
    const cx = mx - ((y2 - y1) / len) * bend, cy = my + ((x2 - x1) / len) * bend;
    for (let i = 0; i <= 16; i++) {
      const f = i / 16;
      pts.push([(1 - f) * (1 - f) * x1 + 2 * (1 - f) * f * cx + f * f * x2, (1 - f) * (1 - f) * y1 + 2 * (1 - f) * f * cy + f * f * y2]);
    }
    const p = o.progress == null ? 1 : clamp(o.progress);
    path(pts, { ...o, progress: clamp(p / 0.85) });
    if (p > 0.85) {
      const [ax, ay] = pts[pts.length - 2], ang = Math.atan2(y2 - ay, x2 - ax), hl = o.head || 18, hp = ramp(p, 0.85, 1);
      line(x2, y2, x2 - Math.cos(ang - 0.5) * hl, y2 - Math.sin(ang - 0.5) * hl, { ...o, seed: (o.seed || 5) + 40, progress: hp });
      line(x2, y2, x2 - Math.cos(ang + 0.5) * hl, y2 - Math.sin(ang + 0.5) * hl, { ...o, seed: (o.seed || 5) + 41, progress: hp });
    }
  }

  // Diagonal marker hatching clipped to a box. o.reveal (0..1) sweeps it in left to right.
  function hatch(x, y, w, h, o = {}) {
    if (w <= 1 || h <= 1) return;
    const gap = o.gap || 16, color = o.color || P.style.ink, reveal = o.reveal == null ? 1 : clamp(o.reveal);
    ctx.save(); ctx.beginPath(); ctx.rect(x, y, w * reveal + 0.5, h); ctx.clip();
    for (let k = -h; k < w + h; k += gap) {
      line(x + k, y + h, x + k + h, y, { color, w: o.w || 2.2, amp: 0.9, alpha: o.alpha == null ? 0.8 : o.alpha, seed: (o.seed || 11) + k });
    }
    ctx.restore();
  }

  function wash(x, y, w, h, color, alpha) {
    if (w <= 0 || h <= 0) return;
    ctx.save(); ctx.globalAlpha = alpha; ctx.fillStyle = color; ctx.fillRect(x, y, w, h); ctx.restore();
  }

  // ------------------------------------------------------------------ text
  function font(size) { return `${Math.round(size)}px ${P.style.font}`; }
  function text(str, x, y, o = {}) {
    const size = o.size || 44, sc = o.scale == null ? 1 : o.scale;
    if (!str || sc <= 0.001 || o.alpha === 0) return;
    ctx.save();
    ctx.globalAlpha = o.alpha == null ? 1 : clamp(o.alpha);
    ctx.fillStyle = o.color || P.style.ink;
    ctx.font = font(size);
    ctx.textAlign = o.align || 'center';
    ctx.textBaseline = o.baseline || 'alphabetic';
    ctx.translate(x, y); if (o.rot) ctx.rotate(o.rot); if (sc !== 1) ctx.scale(sc, sc);
    // Patrick Hand has one (light) weight; a same-colour outline gives it the marker weight
    // of the lettering in the generated stills.
    const weight = o.weight == null ? 0.045 : o.weight;
    if (weight > 0) {
      ctx.lineWidth = size * weight; ctx.lineJoin = 'round'; ctx.strokeStyle = ctx.fillStyle;
      ctx.strokeText(str, 0, 0);
    }
    ctx.fillText(str, 0, 0);
    ctx.restore();
  }
  function measure(str, size) { ctx.save(); ctx.font = font(size); const w = ctx.measureText(str || '').width; ctx.restore(); return w; }
  // Largest size <= size (not below min) at which str fits in maxW.
  function fit(str, maxW, size, min = 22) { let s = size; while (s > min && measure(str, s) > maxW) s -= 2; return s; }
  // Split a label on spaces into at most `lines` lines that fit maxW at size.
  function wrap(str, maxW, size, lines = 2) {
    const words = String(str || '').split(/\s+/).filter(Boolean), out = [];
    let cur = '';
    for (const w of words) {
      const t = cur ? cur + ' ' + w : w;
      if (measure(t, size) <= maxW || !cur) cur = t; else { out.push(cur); cur = w; }
    }
    if (cur) out.push(cur);
    if (out.length > lines) { const head = out.slice(0, lines - 1); head.push(out.slice(lines - 1).join(' ')); return head; }
    if (out.length === 2 && words.length > 2) {
      // two lines: split where the longer line is shortest, so no line is a lone word
      let best = out, bestW = Infinity;
      for (let i = 1; i < words.length; i++) {
        const a = words.slice(0, i).join(' '), b = words.slice(i).join(' ');
        const w = Math.max(measure(a, size), measure(b, size));
        if (w <= maxW && w < bestW) { best = [a, b]; bestW = w; }
      }
      return best;
    }
    return out;
  }
  // Pop-in: a spring on scale plus a quick fade, started at t0.
  const pop = (t, t0) => ({ scale: 0.55 + 0.45 * spring(t - t0, 17, 0.6), alpha: clamp((t - t0) * 6) });

  // ------------------------------------------------------------------ presenter
  // The channel's round-headed stickman, standing at the right edge of the content box.
  // `point` is a target {x, y}; `amount` (0..1) raises the pointing arm toward it.
  function presenter(t, o = {}) {
    if (!P.presenter) return;
    const k = P.presenterScale || 1.25;
    const fx = o.x || P.presenterX, base = o.base || P.safe.bottom - 20;
    const hipY = base - 118 * k, neckY = base - 222 * k, r = 33 * k, headY = neckY - r - 4 * k;
    const s = 900, sway = Math.sin(t * 1.3) * 2.2, w = 4.4;
    const amount = clamp(o.amount || 0), tgt = o.point;
    line(fx, hipY, fx - 34 * k, base, { w, seed: s + 1 });
    line(fx, hipY, fx + 32 * k, base, { w, seed: s + 2 });
    line(fx, hipY, fx + sway * 0.3, neckY, { w, seed: s + 3 });
    line(fx, neckY + 24 * k, fx + 38 * k, neckY + 96 * k, { w, seed: s + 4 });
    let ax = fx - 36 * k, ay = neckY + 92 * k;
    if (tgt && amount > 0) {
      const ang = Math.atan2(tgt.y - (neckY + 24 * k), tgt.x - fx), reach = 104 * k;
      ax = lerp(ax, fx + Math.cos(ang) * reach, amount);
      ay = lerp(ay, neckY + 24 * k + Math.sin(ang) * reach, amount);
    }
    line(fx, neckY + 24 * k, ax, ay, { w, seed: s + 5 });
    const look = tgt ? clamp((headY - tgt.y) / 900, -0.2, 0.3) * amount : 0;
    ctx.save(); ctx.translate(fx + sway * 0.4, headY); ctx.rotate(-look);
    circle(0, 0, r, { w, seed: s + 10 });
    ctx.fillStyle = P.style.ink;
    ctx.beginPath(); ctx.arc(-11 * k, -6 * k, 3.8 * k, 0, 7); ctx.arc(10 * k, -6 * k, 3.8 * k, 0, 7); ctx.fill();
    ctx.lineWidth = 3.4; ctx.strokeStyle = P.style.ink; ctx.beginPath();
    ctx.arc(-1 * k, 5 * k, (11 + 4 * amount) * k, 0.18 * Math.PI, 0.82 * Math.PI); ctx.stroke();
    ctx.restore();
  }

  // ------------------------------------------------------------------ paper
  function buildPaper() {
    paper = document.createElement('canvas'); paper.width = P.width; paper.height = P.height;
    const p = paper.getContext('2d');
    p.fillStyle = P.style.paper; p.fillRect(0, 0, P.width, P.height);
    const img = p.getImageData(0, 0, P.width, P.height), d = img.data, grain = P.style.grain;
    for (let i = 0; i < P.width * P.height; i++) {
      const n = (hash(i * 0.618 + 3.1) - 0.5) * grain;
      d[i * 4] += n; d[i * 4 + 1] += n; d[i * 4 + 2] += n * 0.9;
    }
    p.putImageData(img, 0, 0);
  }

  // ------------------------------------------------------------------ boot / frame
  function b64ToBuffer(b64) {
    const bin = atob(b64), out = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
    return out.buffer;
  }

  CS.boot = async function (payload) {
    P = payload;
    canvas = document.getElementById('c');
    canvas.width = P.width; canvas.height = P.height;
    ctx = canvas.getContext('2d');
    if (P.fontData) {
      const face = new FontFace('CSHand', b64ToBuffer(P.fontData));
      await face.load();
      document.fonts.add(face);
      P.style.font = "'CSHand', sans-serif";
    }
    CS.P = P; CS.safe = P.safe; CS.style = P.style;
    const make = CS.templates[P.template];
    if (!make) throw new Error('unknown template ' + P.template);
    buildPaper();
    scene = make(CS, P.params, P);
    window.renderTime(0);
    return { ok: true, template: P.template };
  };

  window.renderTime = function (t) {
    t = Math.max(0, t);
    BOIL = Math.floor(t * 12);
    ctx.setTransform(1, 0, 0, 1, 0, 0);
    ctx.globalAlpha = 1;
    ctx.drawImage(paper, 0, 0);
    // A slow push-in keeps the frame alive between beats (the image shots always move).
    const push = 1 + P.push * ease.inOut(clamp(t / P.duration));
    const fx = P.focus[0], fy = P.focus[1];
    ctx.setTransform(push, 0, 0, push, fx * (1 - push), fy * (1 - push));
    scene.draw(t);
    return true;
  };
  window.renderFrame = (n) => window.renderTime(n / P.fps);

  Object.assign(CS, { path, line, rect, circle, arrow, hatch, wash, text, measure, fit, wrap, pop, presenter, jit });
})();
