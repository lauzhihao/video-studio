// code_scene_render.mjs - render one code scene (see studio/code_scene.py) in headless Chrome.
//
//   node studio/code_scene_render.mjs --payload p.json --out clips/clip42.mp4 --frames 416 \
//        [--poster assets/code/scene_42.png --poster-t 15.2]
//   node studio/code_scene_render.mjs --payload p.json --stills out/code_scenes/42 --times 0.5,4.8,12
//
// Launches its own Chrome (temporary profile, --remote-debugging-port=0), opens
// studio/assets/code_scenes/scene.html, calls CS.boot(payload), then for every frame
// window.renderFrame(n) + Page.captureScreenshot, piped into ffmpeg (libx264 veryfast
// CRF 18 yuv420p, the same encode as `studio animate`). Zero npm dependencies: CDP over
// Node's built-in WebSocket, like tools/yt_cdp.mjs and studio/flow_driver.js.
// Env: STUDIO_CHROME (Chrome binary), STUDIO_FFMPEG (ffmpeg binary).
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import url from 'node:url';
import { spawn } from 'node:child_process';

const HERE = path.dirname(url.fileURLToPath(import.meta.url));
const ASSETS = path.join(HERE, 'assets', 'code_scenes');
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const note = (m) => process.stderr.write(`[*] ${m}\n`);
const fail = (m) => { process.stderr.write(`[!] ${m}\n`); process.exitCode = 1; };

function parseArgs(argv) {
  const out = {};
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (!a.startsWith('--')) continue;
    const eq = a.indexOf('=');
    if (eq > 0) out[a.slice(2, eq)] = a.slice(eq + 1);
    else if (i + 1 < argv.length && !argv[i + 1].startsWith('--')) out[a.slice(2)] = argv[++i];
    else out[a.slice(2)] = '1';
  }
  return out;
}

function chromePath() {
  const candidates = [
    process.env.STUDIO_CHROME,
    '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
    '/usr/bin/google-chrome',
    '/usr/bin/google-chrome-stable',
    '/usr/bin/chromium',
  ].filter(Boolean);
  const hit = candidates.find((p) => fs.existsSync(p));
  if (!hit) throw Error(`no Chrome found (tried ${candidates.join(', ')}); set STUDIO_CHROME`);
  return hit;
}

class CDP {
  constructor(wsUrl) { this.wsUrl = wsUrl; this.seq = 0; this.pending = new Map(); this.waiters = []; }
  async connect() {
    this.ws = new WebSocket(this.wsUrl);
    await new Promise((r, j) => { this.ws.onopen = r; this.ws.onerror = () => j(Error('websocket connect failed: ' + this.wsUrl)); });
    this.ws.onmessage = (e) => {
      const m = JSON.parse(e.data);
      if (m.id && this.pending.has(m.id)) {
        const p = this.pending.get(m.id); clearTimeout(p.t); this.pending.delete(m.id);
        m.error ? p.j(Error(`${p.method}: ${JSON.stringify(m.error)}`)) : p.r(m.result);
        return;
      }
      if (m.method) {
        this.waiters = this.waiters.filter((w) => {
          if (w.method === m.method && (!w.sessionId || w.sessionId === m.sessionId)) { clearTimeout(w.t); w.r(m.params); return false; }
          return true;
        });
      }
    };
    this.ws.onclose = () => {
      for (const p of this.pending.values()) { clearTimeout(p.t); p.j(Error(`websocket closed (${p.method})`)); }
      this.pending.clear();
    };
    return this;
  }
  send(method, params = {}, sessionId = undefined, timeout = 60000) {
    const id = ++this.seq;
    return new Promise((r, j) => {
      const t = setTimeout(() => { this.pending.delete(id); j(Error('timeout ' + method)); }, timeout);
      this.pending.set(id, { r, j, t, method });
      const msg = { id, method, params };
      if (sessionId) msg.sessionId = sessionId;
      this.ws.send(JSON.stringify(msg));
    });
  }
  waitFor(method, sessionId, timeout = 30000) {
    return new Promise((r, j) => {
      const t = setTimeout(() => j(Error('timeout waiting for ' + method)), timeout);
      this.waiters.push({ method, sessionId, r, t });
    });
  }
  close() { try { this.ws.close(); } catch { /* already closed */ } }
}

async function launchChrome() {
  const profile = fs.mkdtempSync(path.join(os.tmpdir(), 'code-scene-'));
  const proc = spawn(chromePath(), [
    '--headless=new', '--remote-debugging-port=0', `--user-data-dir=${profile}`,
    '--no-first-run', '--no-default-browser-check', '--disable-extensions', '--mute-audio',
    '--hide-scrollbars', '--force-device-scale-factor=1', '--disable-gpu-vsync', '--disable-frame-rate-limit',
    '--disable-background-timer-throttling', '--disable-renderer-backgrounding', 'about:blank',
  ], { stdio: ['ignore', 'ignore', 'pipe'] });
  let stderr = '';
  proc.stderr.on('data', (d) => { stderr = (stderr + d).slice(-2000); });
  const portFile = path.join(profile, 'DevToolsActivePort');
  for (let i = 0; i < 300; i++) {
    if (proc.exitCode !== null) throw Error(`chrome exited early (${proc.exitCode}): ${stderr.trim().slice(-300)}`);
    if (fs.existsSync(portFile)) {
      const [port, wsPath] = fs.readFileSync(portFile, 'utf8').split('\n');
      if (port && wsPath) return { proc, profile, ws: `ws://127.0.0.1:${port.trim()}${wsPath.trim()}` };
    }
    await sleep(100);
  }
  proc.kill('SIGKILL');
  throw Error('chrome did not open its DevTools port within 30 s');
}

function describe(details) {
  const ex = details.exception || {};
  return (ex.description || details.text || JSON.stringify(details)).split('\n').slice(0, 4).join(' | ');
}

async function evaluate(cdp, sessionId, expression, awaitPromise = false, timeout = 60000) {
  const res = await cdp.send('Runtime.evaluate', { expression, awaitPromise, returnByValue: true }, sessionId, timeout);
  if (res.exceptionDetails) throw Error(describe(res.exceptionDetails));
  return res.result ? res.result.value : undefined;
}

async function shot(cdp, sessionId, format) {
  const params = format === 'png' ? { format: 'png', optimizeForSpeed: true } : { format: 'jpeg', quality: 95, optimizeForSpeed: true };
  const { data } = await cdp.send('Page.captureScreenshot', params, sessionId);
  return Buffer.from(data, 'base64');
}

async function main() {
  const args = parseArgs(process.argv.slice(2));
  if (!args.payload || !(args.out || args.stills)) {
    fail('usage: code_scene_render.mjs --payload p.json (--out clip.mp4 --frames N [--poster f.png --poster-t s] | --stills dir --times a,b)');
    return;
  }
  const payload = JSON.parse(fs.readFileSync(args.payload, 'utf8'));
  const fontFile = path.join(ASSETS, 'fonts', payload.style.font_file);
  payload.fontData = fs.readFileSync(fontFile).toString('base64');
  const { proc, profile, ws } = await launchChrome();
  const cdp = new CDP(ws);
  let ff = null;
  try {
    await cdp.connect();
    const { targetId } = await cdp.send('Target.createTarget', { url: 'about:blank' });
    const { sessionId } = await cdp.send('Target.attachToTarget', { targetId, flatten: true });
    await cdp.send('Emulation.setDeviceMetricsOverride', { width: payload.width, height: payload.height, deviceScaleFactor: 1, mobile: false }, sessionId);
    await cdp.send('Page.enable', {}, sessionId);
    await cdp.send('Runtime.enable', {}, sessionId);
    const loaded = cdp.waitFor('Page.loadEventFired', sessionId);
    await cdp.send('Page.navigate', { url: url.pathToFileURL(path.join(ASSETS, 'scene.html')).href }, sessionId);
    await loaded;
    await evaluate(cdp, sessionId, `CS.boot(${JSON.stringify(payload)}).then((r) => r.ok)`, true);

    if (args.stills) {
      fs.mkdirSync(args.stills, { recursive: true });
      for (const raw of String(args.times || '0').split(',')) {
        const t = Number(raw);
        await evaluate(cdp, sessionId, `window.renderTime(${t})`);
        const file = path.join(args.stills, `t${t.toFixed(2).padStart(6, '0')}.png`);
        fs.writeFileSync(file, await shot(cdp, sessionId, 'png'));
        console.log(file);
      }
      return;
    }

    const frames = Number(args.frames);
    if (!Number.isInteger(frames) || frames <= 0) throw Error(`--frames must be a positive integer, got ${args.frames}`);
    const fps = payload.fps;
    // PNG keeps the RGB -> yuv420p (limited range) conversion identical to `studio animate`;
    // a JPEG screenshot is full-range YCbCr and needs an explicit range conversion.
    const format = args.format === 'jpeg' ? 'jpeg' : 'png';
    fs.mkdirSync(path.dirname(path.resolve(args.out)), { recursive: true });
    ff = spawn(process.env.STUDIO_FFMPEG || 'ffmpeg', [
      '-hide_banner', '-loglevel', 'error', '-y', '-f', 'image2pipe', '-framerate', String(fps),
      '-c:v', format === 'png' ? 'png' : 'mjpeg', '-i', '-',
      ...(format === 'jpeg' ? ['-vf', 'scale=in_range=pc:out_range=tv'] : []),
      '-an', '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '18', '-pix_fmt', 'yuv420p',
      '-r', String(fps), '-frames:v', String(frames), args.out,
    ], { stdio: ['pipe', 'ignore', 'pipe'] });
    let ffErr = '';
    ff.stderr.on('data', (d) => { ffErr = (ffErr + d).slice(-2000); });
    const ffDone = new Promise((r) => ff.on('close', r));
    const write = (buf) => new Promise((r, j) => {
      if (ff.exitCode !== null) { j(Error('ffmpeg exited: ' + ffErr.trim().slice(-300))); return; }
      if (ff.stdin.write(buf)) r(); else ff.stdin.once('drain', r);
    });
    const t0 = Date.now();
    for (let f = 0; f < frames; f++) {
      await evaluate(cdp, sessionId, `window.renderFrame(${f})`);
      await write(await shot(cdp, sessionId, format));
      if ((f + 1) % 96 === 0) note(`frame ${f + 1}/${frames} (${((f + 1) / ((Date.now() - t0) / 1000)).toFixed(1)} fps)`);
    }
    ff.stdin.end();
    const code = await ffDone;
    if (code !== 0) throw Error(`ffmpeg failed (${code}): ${ffErr.trim().slice(-400)}`);
    if (args.poster) {
      await evaluate(cdp, sessionId, `window.renderTime(${Number(args['poster-t'] || 0)})`);
      fs.mkdirSync(path.dirname(path.resolve(args.poster)), { recursive: true });
      fs.writeFileSync(args.poster, await shot(cdp, sessionId, 'png'));
    }
    console.log(`DONE ${frames} frames in ${((Date.now() - t0) / 1000).toFixed(1)}s -> ${args.out}`);
  } finally {
    if (ff && ff.exitCode === null) { try { ff.stdin.destroy(); ff.kill('SIGKILL'); } catch { /* gone */ } }
    // Browser.close lets Chrome take its helper processes down with it; SIGKILL only if it hangs.
    const exited = proc.exitCode !== null ? Promise.resolve() : new Promise((r) => proc.once('exit', r));
    await Promise.race([cdp.send('Browser.close', {}, undefined, 3000).catch(() => {}), sleep(3000)]);
    await Promise.race([exited, sleep(3000)]);
    if (proc.exitCode === null) { try { proc.kill('SIGKILL'); } catch { /* gone */ } }
    cdp.close();
    try { proc.stderr.destroy(); } catch { /* gone */ }
    fs.rmSync(profile, { recursive: true, force: true });
  }
}

// Exit explicitly: a WebSocket still waiting for its closing handshake would otherwise keep
// the event loop (and the caller's subprocess.run) alive for minutes after the work is done.
main().then(
  () => process.exit(process.exitCode || 0),
  (e) => { fail(String(e && e.message ? e.message : e)); process.exit(1); },
);
