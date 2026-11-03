#!/usr/bin/env node
// tools/yt_cdp.mjs - shared step-wise native CDP driver for YouTube Studio in a Donut profile.
//
// Both pipelines (/stickman video shots, /stickman-long image shots) publish through this one
// file; projects never copy it again. Every step is a separate process so the Agent can look at
// a screenshot between steps and the Operator can take over at any point.
//
// RED LINE (same rule as studio/flow_driver.js): page-level calls use ONLY the DOM / Page /
// Input / Network CDP domains. Runtime.evaluate and Runtime.callFunctionOn are NEVER sent;
// CDP.send() throws on any other domain unless the client was opened on the browser endpoint
// (allowAll, used solely by `new-window` for background Target.createTarget).
//
// Port resolution: explicit `--port N` > `CDP_PORT` env. No guessed or fixed default.
//
// Usage:
//   node tools/yt_cdp.mjs [--port N] --help
//   node tools/yt_cdp.mjs [--port N] list [filter] [--json]     -> list /json targets (id, type, url, title)
//   node tools/yt_cdp.mjs [--port N] new-window <url>           -> prints a background tab target id (compatibility command name)
//   node tools/yt_cdp.mjs [--port N] <target> shot <file.png>
//   node tools/yt_cdp.mjs [--port N] <target> find <css> [maxHtmlChars]
//   node tools/yt_cdp.mjs [--port N] <target> box <css>
//   node tools/yt_cdp.mjs [--port N] <target> raw <css> [index]
//   node tools/yt_cdp.mjs [--port N] <target> text <css> [index]      -> visible-ish text via outerHTML strip
//   node tools/yt_cdp.mjs [--port N] <target> click <css> [index]
//   node tools/yt_cdp.mjs [--port N] <target> clickxy <x> <y>
//   node tools/yt_cdp.mjs [--port N] <target> scrollto <css> [index]
//   `front` is retired and rejected; this driver never activates a browser window.
//   node tools/yt_cdp.mjs [--port N] <target> type <css> <file> [index]      -> focus, select-all, delete, insert file contents
//   node tools/yt_cdp.mjs [--port N] <target> typetags <css> <file> [index]  -> one tag per line, Enter after each
//   node tools/yt_cdp.mjs [--port N] <target> setfile <css> <path> [index]
//   node tools/yt_cdp.mjs [--port N] <target> choosefile <css> <path> [index] -> click, intercept the file chooser, set path
//   node tools/yt_cdp.mjs [--port N] <target> key <Enter|Tab|Escape|Backspace>
//   node tools/yt_cdp.mjs [--port N] <target> navigate <url>
//
// <target> is a target id, an id prefix, or `url:<substring>` (first page whose url contains it,
// e.g. url:studio.youtube.com). Data commands (list/new-window/find/box/raw/text) print bare data
// on stdout; confirmations are prefixed [+], progress notes [*] (stderr), errors [!] (stderr).
// Env: NEWLINE=inserttext makes `type` send newlines via Input.insertText instead of an Enter key.
import fs from 'node:fs';

const PAGE_DOMAINS = /^(DOM|Page|Input|Network)\./;
const KEY_MAP = {
  Enter: [13, 'Enter', '\r'],
  Tab: [9, 'Tab'],
  Escape: [27, 'Escape'],
  Backspace: [8, 'Backspace'],
};
const sleep = ms => new Promise(r => setTimeout(r, ms));
const note = msg => process.stderr.write(`[*] ${msg}\n`);
const fail = msg => process.stderr.write(`[!] ${msg}\n`);

function usage(port) {
  return `yt_cdp.mjs - native CDP driver for YouTube Studio (Donut profile), DOM/Page/Input/Network only

Usage:
  node tools/yt_cdp.mjs [--port N] <command> [args]

Global options (must come first; a --port placed after the command is rejected):
  --port N, --port=N   Required DevTools port: --port > CDP_PORT env; no default (resolved now: ${port ?? "unset"})
  --help, -h           print this usage and exit 0 (needs no browser; an invalid CDP_PORT only warns)

Browser-level commands (no target):
  list [filter] [--json]      list /json targets: id, type, url, title (filter = url/title substring)
  new-window <url>           compatibility name: open a background tab, print its target id
  wake                       silently wake browser and tabs without stealing system focus

Page-level commands (<target> = target id, id prefix, or url:<substring>):
  <target> shot <file.png>
  <target> find <css> [maxHtmlChars]
  <target> box <css>
  <target> raw <css> [index]
  <target> text <css> [index]
  <target> click <css> [index]
  <target> clickxy <x> <y>
  <target> scrollto <css> [index]
  <target> focus <css> [index]            (DOM field focus only, never system focus)
  <target> type <css> <file> [index]        (NEWLINE=inserttext: newlines via Input.insertText)
  <target> typetags <css> <file> [index]    (one tag per line, Enter after each)
  <target> setfile <css> <path> [index]
  <target> choosefile <css> <path> [index]  (click, intercept the file chooser, set path)
  <target> key <Enter|Tab|Escape|Backspace>
  <target> navigate <url>

Red line: page-level calls only use DOM.* / Page.* / Input.* / Network.*; Runtime.evaluate and
Runtime.callFunctionOn are never sent (CDP.send() throws on any other domain). Target.* is used
only on the browser endpoint by new-window. Window activation is forbidden; front is rejected.
`;
}

class CDP {
  constructor(url, allowAll = false) { this.url = url; this.seq = 0; this.pending = new Map(); this.allowAll = allowAll; }
  async connect() {
    this.ws = new WebSocket(this.url);
    await new Promise((r, j) => { this.ws.onopen = r; this.ws.onerror = () => j(Error('websocket connect failed: ' + this.url)); });
    this.ws.onmessage = e => {
      const m = JSON.parse(e.data);
      if (!m.id && this.onEvent) this.onEvent(m);
      if (m.id && this.pending.has(m.id)) {
        const p = this.pending.get(m.id); clearTimeout(p.t); this.pending.delete(m.id);
        m.error ? p.j(new Error(JSON.stringify(m.error))) : p.r(m.result);
      }
    };
    // Target gone (tab closed, browser quit): fail every in-flight request right away instead
    // of letting each one sit out its own 30 s timeout.
    this.ws.onclose = () => this.rejectPending('websocket closed by peer');
    return this;
  }
  rejectPending(why) {
    for (const p of this.pending.values()) { clearTimeout(p.t); p.j(Error(`${why} (${p.method})`)); }
    this.pending.clear();
  }
  send(method, params = {}, timeout = 30000) {
    if (method === 'Page.bringToFront' || method === 'Target.activateTarget') throw Error('browser activation is forbidden: ' + method);
    if (!this.allowAll && !PAGE_DOMAINS.test(method)) throw Error('page-level domain not allowed: ' + method);
    const id = ++this.seq;
    return new Promise((r, j) => {
      if (this.ws.readyState !== WebSocket.OPEN) { j(Error(`websocket not open (${method})`)); return; }
      const t = setTimeout(() => { this.pending.delete(id); j(Error('Timeout ' + method)); }, timeout);
      this.pending.set(id, { r, j, t, method });
      this.ws.send(JSON.stringify({ id, method, params }));
    });
  }
  async nodes(selector) {
    const d = await this.send('DOM.getDocument', { depth: -1, pierce: true });
    return (await this.send('DOM.querySelectorAll', { nodeId: d.root.nodeId, selector })).nodeIds;
  }
  async node(selector, index = 0) {
    const ids = await this.nodes(selector);
    if (!ids.length || index >= ids.length) throw Error(`no node for ${selector} [${index}] (found ${ids.length})`);
    return ids[index];
  }
  async center(nodeId) {
    await this.send('DOM.scrollIntoViewIfNeeded', { nodeId }).catch(() => {});
    const { model } = await this.send('DOM.getBoxModel', { nodeId });
    const c = model.content;
    return { x: (c[0] + c[2] + c[4] + c[6]) / 4, y: (c[1] + c[3] + c[5] + c[7]) / 4 };
  }
  async clickAt(p) {
    await this.send('Input.dispatchMouseEvent', { type: 'mouseMoved', ...p });
    await sleep(80);
    await this.send('Input.dispatchMouseEvent', { type: 'mousePressed', ...p, button: 'left', clickCount: 1 });
    await this.send('Input.dispatchMouseEvent', { type: 'mouseReleased', ...p, button: 'left', clickCount: 1 });
  }
  async click(nodeId) {
    await this.clickAt(await this.center(nodeId));
  }
  async key(key) {
    const entry = KEY_MAP[key];
    if (!entry) throw Error(`unsupported key ${key} (use ${Object.keys(KEY_MAP).join('|')})`);
    const [vk, code, text] = entry;
    await this.send('Input.dispatchKeyEvent', { type: 'rawKeyDown', key, code, windowsVirtualKeyCode: vk });
    if (text) await this.send('Input.dispatchKeyEvent', { type: 'char', key, code, text, windowsVirtualKeyCode: vk });
    await this.send('Input.dispatchKeyEvent', { type: 'keyUp', key, code, windowsVirtualKeyCode: vk });
  }
  async selectAllDelete() {
    // CDP modifiers bitmask: Alt=1, Ctrl=2, Meta=4, Shift=8. macOS Meta+A (modifiers: 4) and Windows/Linux Ctrl+A (modifiers: 2)
    await this.send('Input.dispatchKeyEvent', { type: 'rawKeyDown', key: 'a', code: 'KeyA', windowsVirtualKeyCode: 65, modifiers: 4, commands: ['selectAll'] });
    await this.send('Input.dispatchKeyEvent', { type: 'keyUp', key: 'a', code: 'KeyA', windowsVirtualKeyCode: 65, modifiers: 4 });
    await this.send('Input.dispatchKeyEvent', { type: 'rawKeyDown', key: 'a', code: 'KeyA', windowsVirtualKeyCode: 65, modifiers: 2, commands: ['selectAll'] });
    await this.send('Input.dispatchKeyEvent', { type: 'keyUp', key: 'a', code: 'KeyA', windowsVirtualKeyCode: 65, modifiers: 2 });
    await sleep(80);
    await this.key('Backspace');
  }
  close() { if (this.ws) this.ws.close(); }
}

const stripHtml = h => h.replace(/<style[\s\S]*?<\/style>/g, '').replace(/<[^>]+>/g, ' ').replace(/&nbsp;/g, ' ').replace(/&amp;/g, '&').replace(/\s+/g, ' ').trim();

function parsePort(raw, source) {
  const s = String(raw ?? '').trim();
  const n = Number.parseInt(s, 10);
  if (!/^\d{1,5}$/.test(s) || n < 1 || n > 65535) throw Error(`invalid port from ${source}: ${JSON.stringify(raw)} (expected 1..65535)`);
  return n;
}

// Leading global options only; everything after the first non-option is command + args.
function parseArgs(argv) {
  const args = [...argv];
  let port = null;
  let help = false;
  while (args.length && args[0].startsWith('-')) {
    const a = args.shift();
    if (a === '--help' || a === '-h') { help = true; continue; }
    if (a === '--port') {
      if (!args.length) throw Error('--port needs a value');
      port = parsePort(args.shift(), '--port');
      continue;
    }
    if (a.startsWith('--port=')) { port = parsePort(a.slice('--port='.length), '--port'); continue; }
    throw Error(`unknown option ${a} (see --help)`);
  }
  if (args[0] === 'help') { help = true; args.shift(); }
  // A stray --help/-h after the command still means help. A stray --port after the command is
  // an error: it would otherwise be swallowed as a `list` filter or as a command argument.
  if (args.some(a => a === '--help' || a === '-h')) help = true;
  const stray = args.find(a => a === '--port' || a.startsWith('--port='));
  if (stray && !help) throw Error(`global option ${stray} must come before the command: node tools/yt_cdp.mjs --port N <command> ... (see --help)`);
  // --help never needs a browser or a valid port: an invalid CDP_PORT only becomes a warning here.
  let portWarning = null;
  if (port === null && (process.env.CDP_PORT || '').trim()) {
    try {
      port = parsePort(process.env.CDP_PORT, 'CDP_PORT env');
    } catch (e) {
      if (!help) throw e;
      portWarning = `${e.message}; usage remains available without a port`;
    }
  }
  return { port, help, args, portWarning };
}

async function fetchJson(port, path) {
  const url = `http://127.0.0.1:${port}${path}`;
  let res;
  try {
    res = await fetch(url);
  } catch (e) {
    const why = e?.cause?.code || e?.cause?.message || e?.message || String(e);
    throw Error(`cannot reach CDP endpoint ${url} (${why}); is the Donut profile running with remote debugging on port ${port}?`);
  }
  if (!res.ok) throw Error(`CDP endpoint ${url} answered HTTP ${res.status}`);
  return res.json();
}

function findTarget(list, sel) {
  if (!sel) return undefined;
  if (sel.startsWith('url:')) {
    const needle = sel.slice('url:'.length);
    return list.find(x => x.type === 'page' && typeof x.url === 'string' && x.url.includes(needle));
  }
  return list.find(x => x.id === sel || (typeof x.id === 'string' && x.id.startsWith(sel)));
}

async function pageClient(port, sel) {
  const list = await fetchJson(port, '/json');
  const t = findTarget(list, sel);
  if (!t) throw Error(`target not found: ${sel} (run \`node tools/yt_cdp.mjs --port ${port} list\` to see targets)`);
  return new CDP(t.webSocketDebuggerUrl).connect();
}

function need(rest, n, what) {
  if (rest.length < n || rest.slice(0, n).some(v => v === undefined || v === '')) throw Error(`missing argument: ${what}`);
}

async function cmdList(port, rest) {
  const asJson = rest.includes('--json');
  const words = rest.filter(a => a !== '--json');
  const bad = words.find(a => a.startsWith('-'));
  if (bad) throw Error(`list: unknown option ${bad} (list takes [filter] [--json]; global options such as --port go before the command, see --help)`);
  const filter = words[0];
  const list = await fetchJson(port, '/json');
  const needle = (filter || '').toLowerCase();
  const rows = needle
    ? list.filter(x => `${x.url || ''} ${x.title || ''}`.toLowerCase().includes(needle))
    : list;
  note(`${rows.length}/${list.length} targets on 127.0.0.1:${port}${needle ? ` matching ${JSON.stringify(filter)}` : ''}`);
  if (asJson) {
    process.stdout.write(JSON.stringify(rows, null, 2) + '\n');
    return 0;
  }
  for (const t of rows) console.log(`${t.id}\t${t.type}\t${t.url}\t${t.title}`);
  return 0;
}

async function cmdNewWindow(port, url) {
  if (!url) throw Error('missing argument: new-window <url>');
  const v = await fetchJson(port, '/json/version');
  const b = await new CDP(v.webSocketDebuggerUrl, true).connect();
  try {
    const { targetId } = await b.send('Target.createTarget', { url, newWindow: false, background: true });
    try {
      const list = await fetchJson(port, '/json');
      const target = list.find(t => t.id === targetId);
      if (target && target.webSocketDebuggerUrl) {
        const c = new CDP(target.webSocketDebuggerUrl);
        await c.connect();
        await c.send('Page.enable').catch(() => {});
        await c.send('DOM.enable').catch(() => {});
        c.close();
      }
    } catch (e) {}
    console.log(targetId);
  } finally {
    b.close();
  }
  return 0;
}

async function cmdWake(port) {
  try {
    const v = await fetchJson(port, '/json/version');
    if (v.webSocketDebuggerUrl) {
      const b = new CDP(v.webSocketDebuggerUrl, true);
      await b.connect();
      b.close();
    }
  } catch (e) {}
  const list = await fetchJson(port, '/json');
  const pages = list.filter(t => t.type === 'page');
  note(`Silently waking ${pages.length} page(s) on port ${port}...`);
  for (const p of pages) {
    if (!p.webSocketDebuggerUrl) continue;
    try {
      const c = new CDP(p.webSocketDebuggerUrl);
      await c.connect();
      await c.send('Page.enable').catch(() => {});
      await c.send('DOM.enable').catch(() => {});
      await c.send('Input.dispatchMouseEvent', { type: 'mouseMoved', x: 0, y: 0 }).catch(() => {});
      c.close();
    } catch (e) {}
  }
  console.log(`[+] port ${port}: silently woken up (focus preserved)`);
  return 0;
}

async function runPageCommand(c, cmd, rest) {
  if (cmd === 'shot') {
    need(rest, 1, 'shot <file.png>');
    const s = await c.send('Page.captureScreenshot', { format: 'png' });
    fs.writeFileSync(rest[0], Buffer.from(s.data, 'base64'));
    console.log('[+] saved', rest[0]);
  } else if (cmd === 'find') {
    need(rest, 1, 'find <css> [maxHtmlChars]');
    const ids = await c.nodes(rest[0]);
    const max = Number(rest[1] || 300);
    console.log(`found ${ids.length}`);
    for (const [i, id] of ids.slice(0, 15).entries()) {
      const h = (await c.send('DOM.getOuterHTML', { nodeId: id })).outerHTML;
      console.log(`[${i}] ${h.slice(0, max).replace(/\s+/g, ' ')}`);
    }
  } else if (cmd === 'box') {
    need(rest, 1, 'box <css>');
    const ids = await c.nodes(rest[0]);
    for (const id of ids.slice(0, 5)) {
      const b = await c.send('DOM.getBoxModel', { nodeId: id }).catch(() => null);
      console.log(b ? JSON.stringify({ x: Math.round((b.model.content[0] + b.model.content[4]) / 2), y: Math.round((b.model.content[1] + b.model.content[5]) / 2), w: b.model.width, h: b.model.height }) : 'no box');
    }
  } else if (cmd === 'choosefile') {
    need(rest, 2, 'choosefile <css> <path> [index]');
    await c.send('Page.enable');
    await c.send('Page.setInterceptFileChooserDialog', { enabled: true });
    let timer;
    const opened = new Promise((res, rej) => {
      timer = setTimeout(() => rej(Error('no file chooser opened')), 15000);
      c.onEvent = m => { if (m.method === 'Page.fileChooserOpened') { clearTimeout(timer); res(m.params); } };
    });
    opened.catch(() => {}); // never an unhandled rejection when node()/click() throw first
    try {
      await c.click(await c.node(rest[0], Number(rest[2] || 0)));
      const params = await opened;
      await c.send('DOM.setFileInputFiles', { files: [rest[1]], backendNodeId: params.backendNodeId });
      console.log('[+] chooser file set', params.mode, rest[1]);
    } finally {
      // Whatever happened, do not leave the page with its file chooser intercepted (the Operator
      // could not pick a file by hand) and do not leave the 15 s timer holding the process open.
      clearTimeout(timer);
      await c.send('Page.setInterceptFileChooserDialog', { enabled: false }, 5000).catch(() => {});
    }
  } else if (cmd === 'scrollto') {
    need(rest, 1, 'scrollto <css> [index]');
    await c.send('DOM.scrollIntoViewIfNeeded', { nodeId: await c.node(rest[0], Number(rest[1] || 0)) });
    console.log('[+] scrolled', rest[0]);
  } else if (cmd === 'front') {
    throw Error('front is retired: browser window activation is forbidden; use background DOM/Page/Input/Network commands');
  } else if (cmd === 'clickxy') {
    need(rest, 2, 'clickxy <x> <y>');
    const p = { x: Number(rest[0]), y: Number(rest[1]) };
    if (!Number.isFinite(p.x) || !Number.isFinite(p.y)) throw Error(`clickxy needs numeric x y, got ${rest[0]} ${rest[1]}`);
    await c.clickAt(p);
    console.log('[+] clicked at', JSON.stringify(p));
  } else if (cmd === 'raw') {
    need(rest, 1, 'raw <css> [index]');
    const id = await c.node(rest[0], Number(rest[1] || 0));
    console.log(JSON.stringify((await c.send('DOM.getOuterHTML', { nodeId: id })).outerHTML));
  } else if (cmd === 'text') {
    need(rest, 1, 'text <css> [index]');
    const id = await c.node(rest[0], Number(rest[1] || 0));
    console.log(stripHtml((await c.send('DOM.getOuterHTML', { nodeId: id })).outerHTML));
  } else if (cmd === 'focus') {
    need(rest, 1, 'focus <css> [index]');
    const id = await c.node(rest[0], Number(rest[1] || 0));
    await c.send('DOM.focus', { nodeId: id });
    console.log('[+] focused', rest[0]);
  } else if (cmd === 'click') {
    need(rest, 1, 'click <css> [index]');
    await c.click(await c.node(rest[0], Number(rest[1] || 0)));
    console.log('[+] clicked', rest[0]);
  } else if (cmd === 'type' || cmd === 'typetags') {
    need(rest, 2, `${cmd} <css> <file> [index]`);
    if (!fs.existsSync(rest[1])) throw Error(`${cmd}: file not found: ${rest[1]}`);
    const id = await c.node(rest[0], Number(rest[2] || 0));
    await c.send('DOM.focus', { nodeId: id }).catch(() => {});
    await c.click(id);
    await sleep(250);
    const body = fs.readFileSync(rest[1], 'utf8');
    if (cmd === 'type') {
      await c.selectAllDelete();
      await sleep(150);
      const lines = body.replace(/\s+$/, '').split('\n');
      for (const [i, line] of lines.entries()) {
        for (let k = 0; k < line.length; k += 200) await c.send('Input.insertText', { text: line.slice(k, k + 200) });
        if (i < lines.length - 1) {
          if (process.env.NEWLINE === 'inserttext') {
            await c.send('Input.insertText', { text: '\n' });
          } else {
            await c.send('Input.dispatchKeyEvent', { type: 'keyDown', key: 'Enter', code: 'Enter', text: '\r', unmodifiedText: '\r', windowsVirtualKeyCode: 13, nativeVirtualKeyCode: 13 });
            await c.send('Input.dispatchKeyEvent', { type: 'keyUp', key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13, nativeVirtualKeyCode: 13 });
          }
        }
        await sleep(20);
      }
    } else {
      for (const tag of body.split('\n').map(s => s.trim()).filter(Boolean)) {
        await c.send('Input.insertText', { text: tag });
        await c.key('Enter');
        await sleep(120);
      }
    }
    console.log('[+] typed', rest[1]);
  } else if (cmd === 'setfile') {
    need(rest, 2, 'setfile <css> <path> [index]');
    const id = await c.node(rest[0], Number(rest[2] || 0));
    await c.send('DOM.setFileInputFiles', { files: [rest[1]], nodeId: id });
    console.log('[+] file set', rest[1]);
  } else if (cmd === 'key') {
    need(rest, 1, 'key <Enter|Tab|Escape|Backspace>');
    await c.key(rest[0]);
    console.log('[+] key', rest[0]);
  } else if (cmd === 'navigate') {
    need(rest, 1, 'navigate <url>');
    await c.send('Page.navigate', { url: rest[0] });
    console.log('[+] navigated', rest[0]);
  } else {
    throw Error(`unknown command ${cmd} (see --help)`);
  }
  return 0;
}

async function main(argv) {
  let parsed;
  try {
    parsed = parseArgs(argv);
  } catch (e) {
    fail(e.message);
    return 2;
  }
  const { port, help, args, portWarning } = parsed;
  if (help) {
    if (portWarning) fail(portWarning);
    process.stdout.write(usage(port));
    return 0;
  }
  if (!args.length) {
    process.stderr.write(usage(port));
    fail('missing command');
    return 2;
  }
  const [a0, a1, ...rest] = args;
  if (a1 === 'front') {
    fail('front is retired: browser window activation is forbidden; use background DOM/Page/Input/Network commands');
    return 2;
  }
  if (port === null) {
    fail('a CDP port is required: pass --port N before the command or set CDP_PORT after verifying the target Donut profile; no account or port is guessed');
    return 2;
  }
  try {
    if (a0 === 'list') return await cmdList(port, [a1, ...rest].filter(v => v !== undefined));
    if (a0 === 'new-window') return await cmdNewWindow(port, a1);
    if (a0 === 'wake') return await cmdWake(port);
    if (!a1) throw Error(`missing page command after target ${JSON.stringify(a0)} (see --help)`);
    const c = await pageClient(port, a0);
    try {
      return await runPageCommand(c, a1, rest);
    } finally {
      c.close();
    }
  } catch (e) {
    fail(e?.message || String(e));
    return 1;
  }
}

process.exit(await main(process.argv.slice(2)));
