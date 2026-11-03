/**
 * flow_driver.js - Native CDP automation for Google Flow video generation.
 * RED LINE: STRICTLY NO Runtime.evaluate or Runtime.callFunctionOn.
 * Uses ONLY native DOM, Page, Network, and Input CDP protocols.
 * Enhanced with human-cadence mouse trajectories, chunked typing, tile-hover video mounting, and fast error detection.
 */

const fs = require('fs');
const path = require('path');
const { execFileSync, spawnSync } = require('child_process');
const { randomUUID } = require('crypto');

function stripHtml(html) {
  return (html || '').replace(/<style[\s\S]*?<\/style>/g, ' ').replace(/<[^>]+>/g, ' ').replace(/&nbsp;/g, ' ').replace(/\s+/g, ' ').trim();
}

// Canvas playback URLs are https://flow.google.com/asb/...?=mm,itag,.. — older builds used /video/.
function isGeneratedVideoUrl(url) {
  return typeof url === 'string' && (url.includes('/video/') || url.includes('/asb/'));
}

function boxCenter(c) {
  return { x: Math.round((c[0] + c[2]) / 2), y: Math.round((c[1] + c[5]) / 2) };
}

// Google Flow is driven by one project at a time across every channel (.claude/skills/sm).
// The lock is taken here, not in the caller, because agents run this file directly.
// It holds {pid, project, started_at}; an unknown/dead owner remains blocked until the lock is inspected manually.
const FLOW_LOCK_PATH = path.join(__dirname, '..', 'registry', 'flow_generation.lock');
const FLOW_LOCK_POLL_MS = 15000;
const FLOW_LOCK_UNKNOWN_OWNER_TIMEOUT_MS = 30000;

function readFlowLock() {
  try {
    return JSON.parse(fs.readFileSync(FLOW_LOCK_PATH, 'utf-8'));
  } catch (e) {
    return null;
  }
}

function pidAlive(pid) {
  if (!Number.isInteger(pid) || pid <= 0) return false;
  try {
    process.kill(pid, 0);
    return true;
  } catch (e) {
    return e.code === 'EPERM';
  }
}

async function acquireFlowLock(project, wait = true) {
  let waitedMs = 0;
  let unknownOwnerSince = null;
  for (;;) {
    try {
      const fd = fs.openSync(FLOW_LOCK_PATH, 'wx');
      const ownerToken = randomUUID();
      const lockIdentity = fs.fstatSync(fd);
      fs.writeSync(fd, JSON.stringify({ pid: process.pid, owner_token: ownerToken, project, started_at: new Date().toISOString() }));
      fs.closeSync(fd);
      const release = () => {
        const held = readFlowLock();
        try {
          const current = fs.lstatSync(FLOW_LOCK_PATH);
          if (held && held.pid === process.pid && held.owner_token === ownerToken
              && current.dev === lockIdentity.dev && current.ino === lockIdentity.ino) {
            fs.unlinkSync(FLOW_LOCK_PATH);
          }
        } catch (e) { /* no longer this owner's lock */ }
      };
      process.on('exit', release);
      for (const sig of ['SIGINT', 'SIGTERM', 'SIGHUP']) {
        process.on(sig, () => { release(); process.exit(130); });
      }
      if (waitedMs > 0) console.log(`[FlowDriver] Flow lock acquired after waiting ${Math.round(waitedMs / 1000)}s`);
      return;
    } catch (e) {
      if (e.code !== 'EEXIST') throw e;
    }
    const holder = readFlowLock();
    const verifiedOwner = holder && Number.isInteger(holder.pid) && holder.pid > 0;
    if (!verifiedOwner) {
      unknownOwnerSince ??= Date.now();
      if (Date.now() - unknownOwnerSince >= FLOW_LOCK_UNKNOWN_OWNER_TIMEOUT_MS) {
        console.error('[FlowDriver] Generation lock owner remains unverified; leaving the lock intact and stopping. Inspect registry/flow_generation.lock before retrying.');
        process.exit(75);
      }
    } else {
      unknownOwnerSince = null;
    }
    if (verifiedOwner && !pidAlive(holder.pid)) {
      console.error('[FlowDriver] Generation lock owner is no longer live; inspect registry/flow_generation.lock before retrying. Automatic reclaim is disabled.');
      process.exit(75);
    }
    const holderLabel = holder && holder.project ? `${holder.project} (pid ${holder.pid})` : 'unverified owner';
    if (!wait) {
      console.error(`[FlowDriver] Generation lock is busy: ${holderLabel}`);
      process.exit(75);
    }
    if (waitedMs % 60000 === 0) {
      console.log(`[FlowDriver] Generation lock is busy: ${holderLabel}; waiting without replacing it...`);
    }
    await sleep(FLOW_LOCK_POLL_MS);
    waitedMs += FLOW_LOCK_POLL_MS;
  }
}

function sleep(ms) {
  return new Promise(r => setTimeout(r, ms));
}

class FlowClient {
  constructor(wsUrl) {
    this.wsUrl = wsUrl;
    this.ws = null;
    this.msgId = 1;
    this.pending = new Map();
    this.mouseX = 960;
    this.mouseY = 540;
    this.networkVideoUrls = new Set();
  }

  async connect() {
    this.ws = new WebSocket(this.wsUrl);
    this.ws.onmessage = (e) => {
      let data;
      try {
        data = JSON.parse(e.data);
      } catch (err) {
        return;
      }
      if (data.id && this.pending.has(data.id)) {
        const { resolve, reject } = this.pending.get(data.id);
        this.pending.delete(data.id);
        if (data.error) reject(new Error(data.error.message));
        else resolve(data.result);
      }
      if (data.method === 'Network.responseReceived') {
        const resp = data.params && data.params.response;
        if (resp && resp.url) {
          const u = resp.url;
          if (isGeneratedVideoUrl(u) || (resp.mimeType && resp.mimeType.startsWith('video/'))) {
            this.networkVideoUrls.add(u);
          }
        }
      }
    };
    await new Promise((res, rej) => {
      this.ws.onopen = res;
      this.ws.onerror = rej;
    });
    this.ws.onclose = () => {
      console.warn('[FlowClient] WebSocket closed.');
      for (const { reject } of this.pending.values()) {
        reject(new Error('WebSocket closed unexpectedly'));
      }
      this.pending.clear();
    };
    this.ws.onerror = (err) => {
      console.warn('[FlowClient] WebSocket error:', err.message || err);
    };
    console.log('[FlowClient] Connected to CDP endpoint');
    await this.send('Network.enable').catch(() => {});
  }

  send(method, params = {}, timeoutMs = 30000) {
    if (method === 'Page.bringToFront' || method === 'Target.activateTarget') {
      return Promise.reject(new Error(`Foreground activation is disabled: ${method}`));
    }
    return new Promise((resolve, reject) => {
      if (!this.ws || this.ws.readyState !== 1) { // 1 = OPEN
        return reject(new Error(`CDP WebSocket not open (state: ${this.ws ? this.ws.readyState : 'null'})`));
      }
      const id = this.msgId++;
      const timer = setTimeout(() => {
        if (this.pending.has(id)) {
          this.pending.delete(id);
          reject(new Error(`CDP ${method} timed out`));
        }
      }, timeoutMs);
      this.pending.set(id, {
        resolve: (res) => { clearTimeout(timer); resolve(res); },
        reject: (err) => { clearTimeout(timer); reject(err); }
      });
      try {
        this.ws.send(JSON.stringify({ id, method, params }));
      } catch (err) {
        clearTimeout(timer);
        this.pending.delete(id);
        reject(err);
      }
    });
  }

  async smoothMove(toX, toY, steps = 6) {
    const startX = this.mouseX;
    const startY = this.mouseY;
    for (let i = 1; i <= steps; i++) {
      const t = i / steps;
      const factor = 1 - Math.pow(1 - t, 3);
      const jitterX = (i < steps) ? (Math.random() - 0.5) * 2 : 0;
      const jitterY = (i < steps) ? (Math.random() - 0.5) * 2 : 0;
      const curX = Math.round(startX + (toX - startX) * factor + jitterX);
      const curY = Math.round(startY + (toY - startY) * factor + jitterY);
      await this.send('Input.dispatchMouseEvent', { type: 'mouseMoved', x: curX, y: curY });
      await sleep(12 + Math.random() * 8);
    }
    this.mouseX = toX;
    this.mouseY = toY;
  }

  hover(x, y) {
    if (this.ws && this.ws.readyState === WebSocket.OPEN) {
      this.ws.send(JSON.stringify({
        id: this.msgId++,
        method: 'Input.dispatchMouseEvent',
        params: { type: 'mouseMoved', x, y }
      }));
    }
  }

  async click(x, y) {
    await this.smoothMove(x, y);
    await sleep(60 + Math.random() * 40);
    await this.send('Input.dispatchMouseEvent', { type: 'mousePressed', button: 'left', clickCount: 1, x, y });
    await sleep(80 + Math.random() * 40);
    await this.send('Input.dispatchMouseEvent', { type: 'mouseReleased', button: 'left', clickCount: 1, x, y });
    await sleep(200 + Math.random() * 100);
  }

  async screenshot(filePath) {
    try {
      const res = await this.send('Page.captureScreenshot', { format: 'png' });
      fs.writeFileSync(filePath, Buffer.from(res.data, 'base64'));
      console.log(`[FlowClient] Screenshot saved: ${filePath}`);
    } catch (e) {
      console.warn(`[FlowClient] Screenshot failed: ${e.message}`);
    }
  }

  async getElementCenter(selector, fallbackX = null, fallbackY = null) {
    try {
      const doc = await this.send('DOM.getDocument', { depth: 0 });
      const node = await this.send('DOM.querySelector', { nodeId: doc.root.nodeId, selector }).catch(() => null);
      if (node && node.nodeId) {
        const box = await this.send('DOM.getBoxModel', { nodeId: node.nodeId }).catch(() => null);
        if (box && box.model && box.model.content) {
          const c = box.model.content;
          const x = Math.round((c[0] + c[2]) / 2);
          const y = Math.round((c[1] + c[5]) / 2);
          return { x, y };
        }
      }
    } catch (e) {
      console.warn(`[FlowClient] DOM query error for '${selector}': ${e.message}`);
    }
    if (fallbackX !== null && fallbackY !== null) {
      return { x: fallbackX, y: fallbackY };
    }
    return null;
  }

  async getCookies() {
    try {
      const res = await this.send('Network.getCookies', { urls: ['https://flow.google.com', 'https://lh3.google.com', 'https://google.com'] });
      return (res.cookies || []).map(c => `${c.name}=${c.value}`).join('; ');
    } catch (e) {
      return '';
    }
  }

  async getVideoUrls() {
    const urls = new Set();
    for (const u of this.networkVideoUrls) {
      if (isGeneratedVideoUrl(u)) urls.add(u);
    }

    try {
      const doc = await this.send('DOM.getDocument', { depth: 0 });
      // Find all tile containers on canvas and hover over them to mount <video>
      const tiles = await this.send('DOM.querySelectorAll', { nodeId: doc.root.nodeId, selector: 'flow-grid-tile-container, flow-video-tile' });
      for (const tid of (tiles.nodeIds || [])) {
        const box = await this.send('DOM.getBoxModel', { nodeId: tid }).catch(() => null);
        if (box && box.model && box.model.content) {
          const c = box.model.content;
          const cx = Math.round((c[0] + c[2]) / 2);
          const cy = Math.round((c[1] + c[5]) / 2);
          this.hover(cx, cy);
          await sleep(40);
        }
      }
      await sleep(100);

      const videos = await this.send('DOM.querySelectorAll', { nodeId: doc.root.nodeId, selector: 'video' });
      for (const vId of (videos.nodeIds || [])) {
        try {
          const attrs = await this.send('DOM.getAttributes', { nodeId: vId });
          for (let i = 0; i < attrs.attributes.length; i += 2) {
            const val = attrs.attributes[i + 1];
            if (attrs.attributes[i] === 'src' && isGeneratedVideoUrl(val)) {
              urls.add(val);
            }
          }
        } catch (e) {}
      }
    } catch (e) {}
    return Array.from(urls);
  }

  // Counts of error markers currently in the DOM. Old failure cards stay on the canvas,
  // so a generation only counts as failed when a count rises above the pre-submit baseline.
  async errorCounts() {
    const counts = {};
    for (const q of ['unusual activity', 'actividad inusual', 'Failed', 'violate our policies']) {
      const r = await this.send('DOM.performSearch', { query: q }).catch(() => null);
      counts[q] = (r && r.resultCount) || 0;
      if (r && r.searchId) await this.send('DOM.discardSearchResults', { searchId: r.searchId }).catch(() => {});
    }
    return counts;
  }

  async checkErrors(baseline = {}) {
    try {
      await this.send('DOM.getDocument', { depth: 0 });
      const now = await this.errorCounts();
      for (const [q, n] of Object.entries(now)) {
        if (n > (baseline[q] || 0)) {
          return `Detected new "${q}" notice on canvas (${baseline[q] || 0} -> ${n})`;
        }
      }
    } catch (e) {}
    return null;
  }

  async ensureSidebarClosed() {
    try {
      const doc = await this.send('DOM.getDocument', { depth: 0 });
      const closeBtns = await this.send('DOM.querySelectorAll', { nodeId: doc.root.nodeId, selector: 'button[aria-label*="close" i], button[aria-label*="cerrar" i]' });
      for (const bid of (closeBtns.nodeIds || [])) {
        const box = await this.send('DOM.getBoxModel', { nodeId: bid }).catch(() => null);
        if (box && box.model && box.model.content) {
          const c = box.model.content;
          const x = Math.round((c[0] + c[2]) / 2);
          const y = Math.round((c[1] + c[5]) / 2);
          if (x > 1350 && y < 150) {
            console.log(`[FlowClient] Closing right sidebar at (${x}, ${y})...`);
            await this.click(x, y);
            await sleep(400);
            break;
          }
        }
      }
    } catch (e) {}
  }

  async ensureOnCanvas(expectedUrl) {
    try {
      const doc = await this.send('DOM.getDocument', { depth: 0 });
      const btns = await this.send('DOM.querySelectorAll', { nodeId: doc.root.nodeId, selector: 'button' });
      for (const bid of (btns.nodeIds || [])) {
        const attrs = await this.send('DOM.getAttributes', { nodeId: bid });
        const text = (attrs.attributes || []).join(' ').toLowerCase();
        if (text.includes('done') || text.includes('listo')) {
          const box = await this.send('DOM.getBoxModel', { nodeId: bid }).catch(() => null);
          if (box && box.model && box.model.content) {
            const c = box.model.content;
            const cx = Math.round((c[0] + c[2]) / 2);
            const cy = Math.round((c[1] + c[5]) / 2);
            console.log(`[FlowClient] Found detail view 'Done' button at (${cx}, ${cy}). Exiting to main canvas...`);
            await this.click(cx, cy);
            await sleep(1000);
            break;
          }
        }
      }

      const editor = await this.send('DOM.querySelector', { nodeId: doc.root.nodeId, selector: '.ProseMirror, [contenteditable="true"]' }).catch(() => null);
      if (!editor || !editor.nodeId) {
        console.log(`[FlowClient] Canvas editor not found. Navigating back to ${expectedUrl}...`);
        await this.send('Page.navigate', { url: expectedUrl });
        await sleep(5000);
      }
    } catch (e) {
      console.warn(`[FlowClient] ensureOnCanvas check error: ${e.message}`);
    }
  }

  async readSettingsChip() {
    const doc = await this.send('DOM.getDocument', { depth: 0 });
    const r = await this.send('DOM.querySelectorAll', { nodeId: doc.root.nodeId, selector: 'button.settings-trigger-button' });
    if (!r.nodeIds || r.nodeIds.length === 0) return null;
    const h = await this.send('DOM.getOuterHTML', { nodeId: r.nodeIds[0] }).catch(() => null);
    const box = await this.send('DOM.getBoxModel', { nodeId: r.nodeIds[0] }).catch(() => null);
    return { text: stripHtml(h && h.outerHTML), center: box && box.model ? boxCenter(box.model.content) : null };
  }

  async overlayButtons() {
    const doc = await this.send('DOM.getDocument', { depth: 0 });
    const r = await this.send('DOM.querySelectorAll', { nodeId: doc.root.nodeId, selector: '.cdk-overlay-container button' }).catch(() => null);
    const out = [];
    for (const nid of (r && r.nodeIds) || []) {
      const h = await this.send('DOM.getOuterHTML', { nodeId: nid }).catch(() => null);
      const box = await this.send('DOM.getBoxModel', { nodeId: nid }).catch(() => null);
      out.push({ text: stripHtml(h && h.outerHTML), center: box && box.model ? boxCenter(box.model.content) : null });
    }
    return out;
  }

  async closeOverlay() {
    if ((await this.overlayButtons()).length === 0) return true;
    // Toggle the trigger closed the way a user would; Escape leaves the trigger's
    // internal open-state out of sync so its next click is swallowed.
    const chip = await this.readSettingsChip();
    if (chip && chip.center) {
      await this.click(chip.center.x, chip.center.y);
      for (let i = 0; i < 5; i++) {
        await sleep(300);
        if ((await this.overlayButtons()).length === 0) return true;
      }
    }
    await this.send('Input.dispatchKeyEvent', { type: 'rawKeyDown', key: 'Escape', code: 'Escape', windowsVirtualKeyCode: 27 });
    await this.send('Input.dispatchKeyEvent', { type: 'keyUp', key: 'Escape', code: 'Escape', windowsVirtualKeyCode: 27 });
    await sleep(500);
    return (await this.overlayButtons()).length === 0;
  }

  // Duration, resolution, and aspect ratio buttons are located by their label inside the settings overlay, never by
  // fixed screen coordinates (those break whenever the browser window size changes).
  // Throws if the settings cannot be confirmed, so no clip is ever generated at the wrong length/resolution/aspect.
  async ensureSettings(targetDuration = 8, targetResolution = '360p', targetAspectRatio = '16:9') {
    // Flow only natively offers [4, 6, 8, 10]s buttons. Find the closest integer option >= targetDuration.
    const flowDurations = [4, 6, 8, 10];
    const flowDuration = flowDurations.find(d => d >= targetDuration) || 10;
    const durLabel = `${flowDuration}s`;
    const resLabel = targetResolution ? `${targetResolution}`.toLowerCase() : null;
    const isPortrait = String(targetAspectRatio || '16:9').trim() === '9:16';
    const aspectLabel = isPortrait ? '9:16' : '16:9';
    const chipHasDur = (text) => new RegExp(`(^|[^0-9])${flowDuration}\\s*(s|秒)([^a-zA-Z0-9]|$)`, 'i').test(text || '');
    const chipHasRes = (text) => !resLabel || new RegExp(`(^|[^0-9a-zA-Z])${resLabel}([^0-9a-zA-Z]|$)`, 'i').test(text || '');
    const chipHasAspect = (text) => isPortrait
      ? /(9\s*[:_]\s*16|portrait|竖屏|纵向|crop_9_16)/i.test(text || '')
      : /(16\s*[:_]\s*9|landscape|横屏|横向|crop_16_9)/i.test(text || '') || !/(9\s*[:_]\s*16|portrait|竖屏|纵向|crop_9_16)/i.test(text || '');

    for (let attempt = 1; attempt <= 2; attempt++) {
      try {
        await this.ensureSidebarClosed();
        await this.closeOverlay();
        const chip = await this.readSettingsChip();
        if (!chip || !chip.center) throw new Error('settings trigger button not found');
        if (chipHasDur(chip.text) && chipHasRes(chip.text) && chipHasAspect(chip.text)) {
          console.log(`[FlowClient] Settings already set to ${durLabel}${resLabel ? ' / ' + resLabel : ''} / ${aspectLabel} (${chip.text}).`);
          return;
        }
        console.log(`[FlowClient] Opening settings overlay at (${chip.center.x}, ${chip.center.y}); current: ${chip.text}`);
        await this.click(chip.center.x, chip.center.y);
        let buttons = [];
        for (let i = 0; i < 10 && buttons.length === 0; i++) {
          await sleep(300);
          buttons = await this.overlayButtons();
        }

        // New Flow UI defaults a blank project to Image / Nano Banana. Video
        // duration + 360p chips only appear after switching the Image|Video toggle.
        const videoToggle = buttons.find(b => b.center && /videocam\s*video/i.test(b.text));
        const onImageMode = /nano banana|\bimage\b/i.test(chip.text) && !chipHasDur(chip.text);
        if (videoToggle && (onImageMode || !buttons.some(b => b.center && (b.text.replace(/\s+/g, '') === `${flowDuration}s` || b.text.replace(/\s+/g, '') === `${flowDuration}秒`)))) {
          console.log(`[FlowClient] Switching mode to Video at (${videoToggle.center.x}, ${videoToggle.center.y})...`);
          await this.click(videoToggle.center.x, videoToggle.center.y);
          await sleep(800);
          buttons = await this.overlayButtons();
        }

        // Select aspect ratio (9:16 Portrait vs 16:9 Landscape) if present in overlay
        const aspectTarget = buttons.find(b => {
          if (!b.center) return false;
          const t = (b.text || '').toLowerCase();
          return isPortrait
            ? /(9\s*[:_]\s*16|portrait|竖屏|纵向|crop_portrait|crop_9_16)/i.test(t)
            : /(16\s*[:_]\s*9|landscape|横屏|横向|crop_landscape|crop_16_9)/i.test(t);
        });
        if (aspectTarget && !chipHasAspect(chip.text)) {
          console.log(`[FlowClient] Selecting ${aspectLabel} aspect ratio at (${aspectTarget.center.x}, ${aspectTarget.center.y}) (${aspectTarget.text})...`);
          await this.click(aspectTarget.center.x, aspectTarget.center.y);
          await sleep(500);
          buttons = await this.overlayButtons();
        }

        // If resolution needs changing and target resolution button is present in overlay
        if (resLabel && !chipHasRes(chip.text)) {
          const resTarget = buttons.find(b => {
            if (!b.center) return false;
            const t = b.text.replace(/\s+/g, '').toLowerCase();
            return t === resLabel || t.startsWith(resLabel);
          });
          if (resTarget) {
            console.log(`[FlowClient] Selecting ${resLabel} resolution at (${resTarget.center.x}, ${resTarget.center.y})...`);
            await this.click(resTarget.center.x, resTarget.center.y);
            await sleep(500);
            buttons = await this.overlayButtons();
          } else {
            console.warn(`[FlowClient] Target resolution "${resLabel}" button not found in overlay; buttons seen: ${JSON.stringify(buttons.map(b => b.text))}`);
          }
        }

        // If duration needs changing
        const durTarget = buttons.find(b => {
          if (!b.center) return false;
          const t = b.text.replace(/\s+/g, '').toLowerCase();
          return t === `${flowDuration}s` || t === `${flowDuration}秒`;
        });
        if (!durTarget) {
          throw new Error(`duration button "${durLabel}" not found in overlay; buttons seen: ${JSON.stringify(buttons.map(b => b.text))}`);
        }
        if (!chipHasDur(chip.text)) {
          console.log(`[FlowClient] Selecting ${durLabel} duration at (${durTarget.center.x}, ${durTarget.center.y})...`);
          await this.click(durTarget.center.x, durTarget.center.y);
          await sleep(500);
        }

        if (!(await this.closeOverlay())) {
          throw new Error('settings overlay did not close');
        }
        const after = await this.readSettingsChip();
        if (after && chipHasDur(after.text) && chipHasRes(after.text) && chipHasAspect(after.text)) {
          console.log(`[FlowClient] Successfully switched settings to ${durLabel}${resLabel ? ' / ' + resLabel : ''} / ${aspectLabel} (${after.text}).`);
          return;
        }
        throw new Error(`settings chip still reads "${after ? after.text : 'n/a'}" (expected duration ${durLabel}${resLabel ? ', resolution ' + resLabel : ''})`);
      } catch (e) {
        console.warn(`[FlowClient] ensureSettings attempt ${attempt} failed: ${e.message}`);
        await sleep(1000);
      }
    }
    throw new Error(`Could not set generation duration to ${durLabel}${resLabel ? ' and resolution ' + resLabel : ''}; refusing to generate.`);
  }

  async clearPrompt() {
    const clearBtn = await this.getElementCenter('button.clear-button, button[aria-label="Clear prompt"]', null, null);
    if (clearBtn) {
      console.log(`[FlowClient] Clicking clear button at (${clearBtn.x}, ${clearBtn.y})...`);
      await this.click(clearBtn.x, clearBtn.y);
      await sleep(400);
      return;
    }
    const doc = await this.send('DOM.getDocument', { depth: 0 });
    const editorNode = await this.send('DOM.querySelector', { nodeId: doc.root.nodeId, selector: '.ProseMirror, [contenteditable="true"]' }).catch(() => null);
    if (editorNode && editorNode.nodeId) {
      const html = await this.send('DOM.getOuterHTML', { nodeId: editorNode.nodeId }).catch(() => null);
      if (html && html.outerHTML && (html.outerHTML.includes('<br class="ProseMirror-trailingBreak">') || html.outerHTML.includes('<p></p>')) && !html.outerHTML.includes('Cyberpunk') && !html.outerHTML.includes('Stick figure') && html.outerHTML.length < 120) {
        console.log('[FlowClient] Prompt editor is already blank.');
        return;
      }
      const box = await this.send('DOM.getBoxModel', { nodeId: editorNode.nodeId }).catch(() => null);
      if (box && box.model && box.model.content) {
        const c = box.model.content;
        const ex = Math.round((c[0] + c[2]) / 2);
        const ey = Math.round((c[1] + c[5]) / 2);
        await this.click(ex, ey);
        await sleep(150);
        await this.send('Input.dispatchKeyEvent', { type: 'rawKeyDown', windowsVirtualKeyCode: 65, code: 'KeyA', key: 'a', modifiers: 4 });
        await this.send('Input.dispatchKeyEvent', { type: 'keyUp', windowsVirtualKeyCode: 65, code: 'KeyA', key: 'a', modifiers: 4 });
        await sleep(80);
        await this.send('Input.dispatchKeyEvent', { type: 'rawKeyDown', windowsVirtualKeyCode: 8, code: 'Backspace', key: 'Backspace' });
        await this.send('Input.dispatchKeyEvent', { type: 'keyUp', windowsVirtualKeyCode: 8, code: 'Backspace', key: 'Backspace' });
        await sleep(200);
      }
    }
  }

  async insertPrompt(promptText) {
    const editor = await this.getElementCenter('.ProseMirror, [contenteditable="true"]', 999, 960);
    await this.click(editor.x, editor.y);
    await sleep(400);

    const chunkSize = 75;
    for (let i = 0; i < promptText.length; i += chunkSize) {
      const chunk = promptText.slice(i, i + chunkSize);
      await this.send('Input.insertText', { text: chunk });
      await sleep(40 + Math.random() * 30);
    }
    console.log('[FlowClient] Prompt entered. Natural review pause (2.5s)...');
    await sleep(2500);
  }

  async promptLanded(promptText) {
    const doc = await this.send('DOM.getDocument', { depth: 0 });
    const node = await this.send('DOM.querySelector', { nodeId: doc.root.nodeId, selector: '.ProseMirror, [contenteditable="true"]' }).catch(() => null);
    if (!node || !node.nodeId) return false;
    const html = await this.send('DOM.getOuterHTML', { nodeId: node.nodeId }).catch(() => null);
    const text = ((html && html.outerHTML) || '').replace(/<[^>]+>/g, ' ').replace(/&nbsp;/g, ' ').replace(/\s+/g, ' ');
    const norm = (t) => t.replace(/[\u2013\u2014]/g, '-').replace(/\s+/g, ' ').trim();
    const t = norm(text);
    return t.includes(norm(promptText.slice(0, 60))) && t.includes(norm(promptText.slice(-40)));
  }

  async startGeneration() {
    const warning = await this.getElementCenter('.prompt-warning-button, [aria-label*="credits" i]');
    if (warning) {
      throw new Error(`Insufficient credits on Flow account: warning button detected at (${warning.x}, ${warning.y})`);
    }
    const genBtn = await this.getElementCenter('button.generate-icon-button, button[type="submit"], button[aria-label*="generation" i], button[aria-label*="generate" i], button[aria-label*="生成" i]', 1275, 1006);
    console.log(`[FlowClient] Clicking start generation at (${genBtn.x}, ${genBtn.y})...`);
    await this.click(genBtn.x, genBtn.y);
    await sleep(1500);
  }

  async handleConfirmDialog() {
    try {
      const doc = await this.send('DOM.getDocument', { depth: 0 });
      const dialogs = await this.send('DOM.querySelectorAll', { nodeId: doc.root.nodeId, selector: 'mat-dialog-container, [role="dialog"]' });
      if (dialogs.nodeIds && dialogs.nodeIds.length > 0) {
        console.log('[FlowClient] Detected dialog! Handling confirmation...');
        const checkboxes = await this.send('DOM.querySelectorAll', { nodeId: dialogs.nodeIds[0], selector: 'mat-checkbox, input[type="checkbox"]' });
        if (checkboxes.nodeIds && checkboxes.nodeIds.length > 0) {
          const cBox = await this.send('DOM.getBoxModel', { nodeId: checkboxes.nodeIds[0] }).catch(() => null);
          if (cBox && cBox.model) {
            const cx = Math.round((cBox.model.content[0] + cBox.model.content[2]) / 2);
            const cy = Math.round((cBox.model.content[1] + cBox.model.content[5]) / 2);
            await this.click(cx, cy);
            await sleep(200);
          }
        }
        const btns = await this.send('DOM.querySelectorAll', { nodeId: dialogs.nodeIds[0], selector: 'button' });
        for (const bid of (btns.nodeIds || [])) {
          const attrs = await this.send('DOM.getAttributes', { nodeId: bid });
          const text = (attrs.attributes || []).join(' ').toLowerCase();
          if (text.includes('generar') || text.includes('generate') || text.includes('confirm') || text.includes('ok') || text.includes('continue') || text.includes('确认') || text.includes('继续') || text.includes('生成') || text.includes('确定')) {
            const bBox = await this.send('DOM.getBoxModel', { nodeId: bid }).catch(() => null);
            if (bBox && bBox.model) {
              const bx = Math.round((bBox.model.content[0] + bBox.model.content[2]) / 2);
              const by = Math.round((bBox.model.content[1] + bBox.model.content[5]) / 2);
              console.log(`[FlowClient] Clicking confirm button at (${bx}, ${by})...`);
              await this.click(bx, by);
              await sleep(1000);
              break;
            }
          }
        }
      }
    } catch (e) {
      console.warn('[FlowClient] handleConfirmDialog notice:', e.message);
    }
  }

  close() {
    if (this.ws) {
      try { this.ws.close(); } catch (e) {}
    }
  }
}

async function downloadFile(url, destPath, cookieStr = '', retries = 3) {
  // A fresh tile often serves a small JPEG poster at the /asb URL, then the MP4.
  // Do not resume (-C -) onto that poster. node fetch ignores HTTP(S)_PROXY and
  // stalls, so it is not a fallback while a proxy is configured.
  const proxy = process.env.https_proxy || process.env.HTTPS_PROXY || process.env.http_proxy || process.env.HTTP_PROXY || process.env.ALL_PROXY || process.env.all_proxy;
  let lastErr = null;
  for (let attempt = 1; attempt <= retries; attempt++) {
    try { fs.unlinkSync(destPath); } catch (e) {}
    try {
      // Argument array, never a shell string: cookie values and paths may contain
      // quotes, `$` or backticks and must reach curl verbatim.
      const curlArgs = ['--http1.1', '-sSL', '-f', '--retry', '2', '--retry-connrefused', '--connect-timeout', '15', '-m', '180'];
      if (cookieStr) curlArgs.push('-H', `Cookie: ${cookieStr}`);
      curlArgs.push('-H', 'User-Agent: Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)', '-o', destPath, url);
      execFileSync('curl', curlArgs, { stdio: 'pipe' });
      if (fs.existsSync(destPath) && fs.statSync(destPath).size > 50000) {
        return;
      }
      const size = fs.existsSync(destPath) ? fs.statSync(destPath).size : 0;
      try { fs.unlinkSync(destPath); } catch (e) {}
      lastErr = new Error(`curl body too small (${size} bytes)`);
    } catch (curlErr) {
      lastErr = curlErr;
      console.warn(`[Download] Curl attempt ${attempt}/${retries} notice: ${curlErr.message}`);
    }

    if (!proxy) {
      try {
        const headers = cookieStr ? { 'Cookie': cookieStr, 'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)' } : {};
        const res = await fetch(url, { headers });
        if (!res.ok) throw new Error(`HTTP error ${res.status} ${res.statusText}`);
        const arrayBuffer = await res.arrayBuffer();
        fs.writeFileSync(destPath, Buffer.from(arrayBuffer));
        if (fs.existsSync(destPath) && fs.statSync(destPath).size > 50000) {
          return;
        }
        try { fs.unlinkSync(destPath); } catch (e) {}
      } catch (err) {
        lastErr = err;
        console.warn(`[Download] Retry ${attempt}/${retries} failed: ${err.message}`);
      }
    }
    if (attempt < retries) await sleep(2000);
  }
  throw lastErr || new Error('download failed');
}

function verifyVideoFile(filePath, expectedDuration = null) {
  try {
    const result = spawnSync('ffprobe', [
      '-v', 'error', '-count_frames', '-select_streams', 'v:0',
      '-show_entries', 'format=duration:stream=width,height,r_frame_rate,nb_read_frames',
      '-of', 'json', filePath,
    ], { encoding: 'utf8', timeout: 45000 });
    if (result.status !== 0 || (result.stderr || '').trim()) throw new Error('Video decode/probe failed');
    const data = JSON.parse(result.stdout);
    const stream = data.streams[0];
    const duration = Number(data.format.duration);
    const [num, den] = String(stream.r_frame_rate).split('/').map(Number);
    const fps = num / den;
    const frames = Number(stream.nb_read_frames);
    if (!(stream.width > 0 && stream.height > 0 && frames > 0 && Number.isFinite(duration)
          && Number.isFinite(fps) && fps > 0)) throw new Error('No valid decoded video stream');
    if (expectedDuration !== null && (Math.abs(duration - expectedDuration) > 0.45
        || Math.abs(frames / fps - expectedDuration) > 0.45)) {
      return { valid: false, duration, reason: `Duration mismatch: expected ${expectedDuration}s, got ${duration}s` };
    }
    return { valid: true, duration, probe: result.stdout.trim() };
  } catch (error) {
    return { valid: false, duration: 0, reason: error.message || 'Invalid video' };
  }
}

async function runClipGeneration(client, clipNumber, promptText, clipsDir, knownUrls, clipDuration = 8, canvasUrl = '', targetResolution = '360p', targetAspectRatio = '16:9') {
  const destPath = path.join(clipsDir, `clip${clipNumber}.mp4`);
  
  // Check if clip already exists and is valid with expected duration
  if (fs.existsSync(destPath)) {
    const check = verifyVideoFile(destPath, clipDuration);
    if (check.valid) {
      console.log(`[Clip ${clipNumber}] Already exists and verified (${check.duration}s). Skipping generation.`);
      return destPath;
    } else {
      console.log(`[Clip ${clipNumber}] Existing file invalid (${check.reason || 'corrupt'}). Re-generating...`);
    }
  }

  console.log(`\n======================================================`);
  console.log(`[Clip ${clipNumber}] Initiating generation (Duration: ${clipDuration}s, Resolution: ${targetResolution}, Aspect: ${targetAspectRatio})...`);
  console.log(`[Clip ${clipNumber}] Prompt length: ${promptText.length} characters`);

  if (canvasUrl) {
    await client.ensureOnCanvas(canvasUrl);
  }

  console.log(`[Clip ${clipNumber}] Setting generation settings (Duration: ${clipDuration}s, Resolution: ${targetResolution}, Aspect: ${targetAspectRatio})...`);
  await client.ensureSettings(clipDuration, targetResolution, targetAspectRatio);

  console.log(`[Clip ${clipNumber}] Clearing prompt editor...`);
  await client.clearPrompt();

  console.log(`[Clip ${clipNumber}] Entering prompt with human typing cadence...`);
  await client.insertPrompt(promptText);

  const tmpDir = '/tmp/video_studio';
  if (!fs.existsSync(tmpDir)) fs.mkdirSync(tmpDir, { recursive: true });
  await client.screenshot(`${tmpDir}/clip${clipNumber}_prompt_ready.png`);

  const preGenUrls = await client.getVideoUrls();
  for (const u of preGenUrls) knownUrls.add(u);

  if (!(await client.promptLanded(promptText))) {
    await client.screenshot(`${tmpDir}/clip${clipNumber}_prompt_missing.png`);
    throw new Error(`[Clip ${clipNumber}] Prompt text not found in the editor before generation; refusing to click generate.`);
  }

  await client.send('DOM.getDocument', { depth: 0 });
  const errorBaseline = await client.errorCounts();
  console.log(`[Clip ${clipNumber}] Error-marker baseline before submit checked (${Object.keys(errorBaseline).length} markers)`);

  console.log(`[Clip ${clipNumber}] Triggering generation button...`);
  await client.startGeneration();
  await sleep(1500);
  await client.handleConfirmDialog();
  await sleep(1500);

  console.log(`[Clip ${clipNumber}] Awaiting completion from Google Flow (timeout 200s)...`);
  const startTime = Date.now();
  const timeoutMs = 200000;
  let newUrl = null;
  let readyPartial = null;

  console.log(`[Clip ${clipNumber}] Initial render period (15s)...`);
  await sleep(15000);

  while (Date.now() - startTime < timeoutMs) {
    await sleep(4000);
    const elapsed = Math.round((Date.now() - startTime) / 1000);

    const err = await client.checkErrors(errorBaseline);
    if (err) {
      await client.screenshot(`${tmpDir}/clip${clipNumber}_error.png`);
      throw new Error(`[Clip ${clipNumber}] Generation failed on canvas: ${err}`);
    }

    const currentUrls = await client.getVideoUrls();
    const fresh = currentUrls.filter(u => !knownUrls.has(u) && isGeneratedVideoUrl(u));
    let accepted = false;
    for (const candidate of fresh) {
      const partial = `${destPath}.partial`;
      try { fs.unlinkSync(partial); } catch (e) {}
      try {
        const cookies = await client.getCookies();
        await downloadFile(candidate, partial, cookies, 1);
      } catch (e) {
        console.log(`\n[Clip ${clipNumber}] Stream not ready at ${elapsed}s (${String(e.message || e).split('\n')[0]}).`);
        try { fs.unlinkSync(partial); } catch (e2) {}
        continue;
      }
      const probe = verifyVideoFile(partial);
      if (!probe.valid) {
        console.log(`\n[Clip ${clipNumber}] Stream not playable at ${elapsed}s (${probe.reason}).`);
        try { fs.unlinkSync(partial); } catch (e2) {}
        continue;
      }
      console.log(`\n[Clip ${clipNumber}] Success! Detected completed video URL in ${elapsed}s!`);
      console.log(`URL: ${candidate.slice(0, 90)}...`);
      newUrl = candidate;
      knownUrls.add(candidate);
      readyPartial = partial;
      accepted = true;
      break;
    }
    if (accepted) break;
    process.stdout.write(`\r[Clip ${clipNumber}] Rendering... (${elapsed}s elapsed, active video tags: ${currentUrls.length})`);
  }

  if (!newUrl || !readyPartial) {
    await client.screenshot(`${tmpDir}/clip${clipNumber}_timeout.png`);
    throw new Error(`[Clip ${clipNumber}] Timed out waiting for video generation after 200s!`);
  }

  if (!fs.existsSync(clipsDir)) {
    fs.mkdirSync(clipsDir, { recursive: true });
  }

  console.log(`[Clip ${clipNumber}] Saving verified stream to ${destPath}...`);
  fs.renameSync(readyPartial, destPath);

  let check = verifyVideoFile(destPath);
  if (!check.valid) {
    try { fs.unlinkSync(destPath); } catch (error) {}
    throw new Error(`[Clip ${clipNumber}] Downloaded file failed validation: ${check.reason || 'invalid format'}`);
  }

  if (clipDuration && check.duration > clipDuration && Math.abs(check.duration - clipDuration) > 0.45) {
    console.log(`[Clip ${clipNumber}] Trimming Flow generated stream (${check.duration}s) to target ${clipDuration}s...`);
    const trimmedPath = `${destPath}.trimmed.mp4`;
    execFileSync('ffmpeg', [
      '-y', '-ss', '0', '-t', String(clipDuration),
      '-i', destPath,
      '-c:v', 'libx264', '-crf', '17', '-preset', 'fast', '-pix_fmt', 'yuv420p',
      '-c:a', 'aac',
      trimmedPath
    ], { stdio: 'pipe' });
    fs.renameSync(trimmedPath, destPath);
    check = verifyVideoFile(destPath, clipDuration);
  } else {
    check = verifyVideoFile(destPath, clipDuration);
  }

  if (!check.valid) {
    try { fs.unlinkSync(destPath); } catch (error) {}
    throw new Error(`[Clip ${clipNumber}] Downloaded file failed validation: ${check.reason || 'invalid format'}`);
  }
  console.log(`[Clip ${clipNumber}] Stream verified (${check.duration}s):\n${check.probe}`);

  const outDir = path.join(path.dirname(clipsDir), 'out');
  if (!fs.existsSync(outDir)) fs.mkdirSync(outDir, { recursive: true });
  const thumbPath = path.join(outDir, `clip${clipNumber}_thumb.png`);
  try {
    execFileSync('ffmpeg', ['-y', '-ss', '00:00:03', '-i', destPath, '-frames:v', '1', thumbPath], { stdio: 'ignore' });
    console.log(`[Clip ${clipNumber}] Thumbnail captured: ${thumbPath}`);
  } catch (e) {}

  try {
    await client.ensureSidebarClosed();
  } catch (e) {}

  return destPath;
}

async function main() {
  const args = process.argv.slice(2);
  let planFile = null;
  let clipsToRun = null;
  let port = null;
  let waitForLock = true;
  let cliResolution = null;

  for (let i = 0; i < args.length; i++) {
    if (args[i] === '--plan' && args[i + 1]) {
      planFile = args[i + 1];
      i++;
    } else if (args[i] === '--clips' && args[i + 1]) {
      clipsToRun = args[i + 1].split(',').map(x => parseInt(x.trim(), 10)).filter(x => !isNaN(x));
      i++;
    } else if (args[i] === '--port' && args[i + 1]) {
      port = parseInt(args[i + 1], 10);
      i++;
    } else if (args[i] === '--resolution' && args[i + 1]) {
      cliResolution = args[i + 1].trim();
      i++;
    } else if (args[i] === '--no-wait') {
      waitForLock = false;
    }
  }

  if (!planFile || !fs.existsSync(planFile) || !Number.isInteger(port) || port <= 0 || port > 65535) {
    console.error('Usage: node flow_driver.js --plan <path-to-plan.json> [--clips 1,2,3] --port <discovered_cdp_port> [--resolution 360p] [--no-wait]');
    process.exit(1);
  }

  const planData = JSON.parse(fs.readFileSync(planFile, 'utf-8'));
  const projectDir = path.dirname(path.resolve(planFile));
  const clipsDir = path.join(projectDir, 'clips');
  await acquireFlowLock(path.relative(path.join(__dirname, '..'), projectDir) || projectDir, waitForLock);

  const isNative360 = planData.native_resolution
    && planData.native_resolution.length >= 2
    && Math.min(Number(planData.native_resolution[0]), Number(planData.native_resolution[1])) === 360;
  const targetResolution = cliResolution
    || (isNative360 ? '360p' : null)
    || planData.target_resolution
    || '360p';
  const targetAspectRatio = planData.aspect_ratio
    || (planData.resolution && planData.resolution.length >= 2 && Number(planData.resolution[0]) < Number(planData.resolution[1]) ? '9:16' : '16:9');
  console.log(`[FlowDriver] Target generation resolution: ${targetResolution}, aspect ratio: ${targetAspectRatio}`);

  const debugUrl = `http://127.0.0.1:${port}/json`;
  console.log(`[FlowDriver] Querying DevTools targets at ${debugUrl}...`);
  const targetsRes = await fetch(debugUrl);
  const targets = await targetsRes.json();

  const flowTarget = targets.find(t => t.url && t.url.includes('flow.google.com') && t.type === 'page');
  if (!flowTarget) {
    console.error(`[FlowDriver] ERROR: No active Google Flow page found at port ${port}!`);
    process.exit(1);
  }

  console.log(`[FlowDriver] Attached to Flow target: ${flowTarget.title} (${flowTarget.url})`);
  const client = new FlowClient(flowTarget.webSocketDebuggerUrl);
  await client.connect();

  const initialUrls = await client.getVideoUrls();
  const knownUrls = new Set(initialUrls);
  console.log(`[FlowDriver] Initial existing videos on canvas: ${knownUrls.size}`);

  const allClips = planData.clips || [];
  const selectedClips = clipsToRun && clipsToRun.length > 0
    ? allClips.filter(c => clipsToRun.includes(c.id || c.clip))
    : allClips;

  if (selectedClips.length === 0) {
    console.log('[FlowDriver] No clips selected to generate.');
    client.close();
    return;
  }

  console.log(`[FlowDriver] Preparing to generate ${selectedClips.length} clips...`);

  for (const clip of selectedClips) {
    const cId = clip.id || clip.clip;
    const cPrompt = clip.prompt || clip.visual_prompt;
    const cDur = clip.duration_sec || clip.duration || 8;
    await runClipGeneration(client, cId, cPrompt, clipsDir, knownUrls, cDur, flowTarget.url, targetResolution, targetAspectRatio);
    console.log(`[FlowDriver] Cooling down 6 seconds before next clip...`);
    await sleep(6000);
  }

  client.close();
  console.log('\n[FlowDriver] All requested clips completed successfully!');
}

module.exports = { FlowClient };

if (require.main === module) {
  main().catch(err => {
    console.error('[FlowDriver] Fatal execution error:', err);
    process.exit(1);
  });
}
