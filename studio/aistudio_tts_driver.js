/**
 * Google AI Studio (Gemini 3.8 Flash TTS) Automated Speech Synthesis Driver
 *
 * Strictly uses native CDP domains: DOM, Page, Input, Network, IO.
 * ZERO Runtime.evaluate / Runtime.callFunctionOn on page targets.
 * Zero hardcoded screen coordinates: all element positions are computed
 * dynamically from DOM.getBoxModel relative to the current viewport.
 *
 * Drives the AI Pro Donut browser profiles on:
 *   https://aistudio.google.com/generate-speech?model=gemini-3.8-flash-tts
 * and extracts the raw 24kHz 16-bit mono PCM stream directly from the
 * MakerSuiteService GenerateContent RPC response via Network.getResponseBody.
 */

const fs = require('fs');
const path = require('path');
const { execFileSync } = require('child_process');

const TARGET_URL = 'https://aistudio.google.com/generate-speech?model=gemini-3.8-flash-tts';
const PAGE_ALLOWED_DOMAINS = /^(DOM|Page|Input|Network|IO)\./;

function sleep(ms) {
  return new Promise(r => setTimeout(r, ms));
}

function stripHtml(html) {
  return (html || '')
    .replace(/<style[\s\S]*?<\/style>/gi, '')
    .replace(/<[^>]+>/g, ' ')
    .replace(/&nbsp;/g, ' ')
    .replace(/&amp;/g, '&')
    .replace(/\s+/g, ' ')
    .trim();
}

function modelToBox(model) {
  if (!model || !model.content || model.content.length < 8) return null;
  const c = model.content;
  const left = Math.min(c[0], c[2], c[4], c[6]);
  const right = Math.max(c[0], c[2], c[4], c[6]);
  const top = Math.min(c[1], c[3], c[5], c[7]);
  const bottom = Math.max(c[1], c[3], c[5], c[7]);
  const w = right - left;
  const h = bottom - top;
  if (w <= 1 || h <= 1) return null;
  return {
    left,
    top,
    right,
    bottom,
    w,
    h,
    x: Math.round((left + right) / 2),
    y: Math.round((top + bottom) / 2),
  };
}

function pcm16ToWavBuffer(pcmBuf, sampleRate = 24000, numChannels = 1, bitsPerSample = 16) {
  const byteRate = sampleRate * numChannels * (bitsPerSample / 8);
  const blockAlign = numChannels * (bitsPerSample / 8);
  const dataSize = pcmBuf.length;
  const header = Buffer.alloc(44);
  header.write('RIFF', 0);
  header.writeUInt32LE(36 + dataSize, 4);
  header.write('WAVE', 8);
  header.write('fmt ', 12);
  header.writeUInt32LE(16, 16); // Subchunk1Size (16 for PCM)
  header.writeUInt16LE(1, 20);  // AudioFormat (1 = PCM)
  header.writeUInt16LE(numChannels, 22);
  header.writeUInt32LE(sampleRate, 24);
  header.writeUInt32LE(byteRate, 28);
  header.writeUInt16LE(blockAlign, 32);
  header.writeUInt16LE(bitsPerSample, 34);
  header.write('data', 36);
  header.writeUInt32LE(dataSize, 40);
  return Buffer.concat([header, pcmBuf]);
}

function verifyWavFile(filePath) {
  try {
    const out = execFileSync('ffprobe', [
      '-v', 'error',
      '-show_entries', 'format=duration',
      '-of', 'default=noprint_wrappers=1:nokey=1',
      filePath,
    ]).toString().trim();
    const dur = parseFloat(out);
    if (!isNaN(dur) && dur > 0.15) {
      return { valid: true, duration: dur };
    }
  } catch (e) {}
  return { valid: false, duration: 0 };
}

class AiStudioTtsClient {
  constructor(wsUrl, allowBrowserDomains = false) {
    this.wsUrl = wsUrl;
    this.allowBrowserDomains = allowBrowserDomains;
    this.ws = null;
    this.msgId = 1;
    this.pending = new Map();
    this.rpcCandidates = new Map(); // requestId -> { url, mimeType }
    this.finishedListeners = [];
    this.lastAppliedStyle = null;
    this.verifiedVoice = null;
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
        const resp = (data.params && data.params.response) || {};
        const url = resp.url || '';
        const mime = resp.mimeType || '';
        if (
          url.includes('MakerSuiteService') ||
          url.includes('GenerateContent') ||
          mime.includes('json+protobuf')
        ) {
          this.rpcCandidates.set(data.params.requestId, {
            url,
            mimeType: mime,
            status: resp.status,
          });
        }
      }
      if (data.method === 'Network.loadingFinished') {
        const reqId = data.params && data.params.requestId;
        if (reqId && this.rpcCandidates.has(reqId)) {
          const info = this.rpcCandidates.get(reqId);
          for (const fn of this.finishedListeners) {
            try { fn(reqId, info); } catch (err) {}
          }
        }
      }
    };
    await new Promise((resolve, reject) => {
      this.ws.onopen = resolve;
      this.ws.onerror = reject;
    });
    if (!this.allowBrowserDomains) {
      await this.send('Page.enable');
      await this.send('DOM.enable');
      await this.send('Network.enable', { maxResourceBufferSize: 50 * 1024 * 1024 });
      // NOTE: Page.bringToFront is intentionally removed to run silently in background without stealing OS desktop focus
    }
  }

  send(method, params = {}, timeoutMs = 15000) {
    if (method === 'Page.bringToFront' || method === 'Target.activateTarget') {
      return Promise.reject(new Error(`Foreground activation is disabled: ${method}`));
    }
    if (!this.allowBrowserDomains && !PAGE_ALLOWED_DOMAINS.test(method)) {
      return Promise.reject(new Error(`Blocked non-native CDP domain call on page target: ${method}`));
    }
    const id = this.msgId++;
    return new Promise((resolve, reject) => {
      let timer = null;
      if (timeoutMs > 0) {
        timer = setTimeout(() => {
          if (this.pending.has(id)) {
            this.pending.delete(id);
            reject(new Error(`CDP command timed out after ${timeoutMs}ms: ${method}`));
          }
        }, timeoutMs);
      }
      this.pending.set(id, {
        resolve: (val) => {
          if (timer) clearTimeout(timer);
          resolve(val);
        },
        reject: (err) => {
          if (timer) clearTimeout(timer);
          reject(err);
        },
      });
      this.ws.send(JSON.stringify({ id, method, params }));
    });
  }

  close() {
    if (this.ws) {
      try { this.ws.close(); } catch (e) {}
    }
  }

  async getRootNodeId() {
    const { root } = await this.send('DOM.getDocument', { depth: 0 });
    return root.nodeId;
  }

  async queryNode(selector) {
    for (let attempt = 0; attempt < 5; attempt++) {
      try {
        const rootId = await this.getRootNodeId();
        const { nodeId } = await this.send('DOM.querySelector', { nodeId: rootId, selector });
        return nodeId || 0;
      } catch (err) {
        if (err.message && err.message.includes('Could not find node with given id')) {
          await sleep(500);
          continue;
        }
        if (attempt === 4) throw err;
        await sleep(300);
      }
    }
    return 0;
  }

  async getNodeBox(nodeId) {
    if (!nodeId) return null;
    await Promise.race([
      this.send('DOM.scrollIntoViewIfNeeded', { nodeId }, 500),
      sleep(500),
    ]).catch(() => {});
    try {
      const { model } = await this.send('DOM.getBoxModel', { nodeId }, 2000);
      return modelToBox(model);
    } catch (e) {
      return null;
    }
  }

  async getOuterHTML(selector) {
    const nodeId = await this.queryNode(selector);
    if (!nodeId) return '';
    try {
      const { outerHTML } = await this.send('DOM.getOuterHTML', { nodeId });
      return outerHTML || '';
    } catch (e) {
      return '';
    }
  }

  async clickSelector(selector, clickTopOffset = null) {
    const nodeId = await this.queryNode(selector);
    if (!nodeId) return false;
    const box = await this.getNodeBox(nodeId);
    if (!box) return false;
    const clickX = box.x;
    const clickY = clickTopOffset !== null
      ? Math.min(box.bottom - 4, box.top + clickTopOffset)
      : box.y;
    await this.send('Input.dispatchMouseEvent', {
      type: 'mouseMoved',
      x: clickX,
      y: clickY,
    });
    await sleep(40);
    await this.send('Input.dispatchMouseEvent', {
      type: 'mousePressed',
      x: clickX,
      y: clickY,
      button: 'left',
      clickCount: 1,
    });
    await sleep(50);
    await this.send('Input.dispatchMouseEvent', {
      type: 'mouseReleased',
      x: clickX,
      y: clickY,
      button: 'left',
      clickCount: 1,
    });
    // In background CDP tabs without physical window focus, mouse click events
    // on voice cards, modal close buttons, or run buttons may not fire Angular click listeners.
    if (selector.includes('voice-card') || selector.includes('data-test-close-button') || selector.includes('ctrl-enter-submits')) {
      await this.send('DOM.focus', { nodeId }).catch(() => {});
      await this.send('Input.dispatchKeyEvent', { type: 'keyDown', key: ' ', code: 'Space', windowsVirtualKeyCode: 32 }).catch(() => {});
      await this.send('Input.dispatchKeyEvent', { type: 'keyUp', key: ' ', code: 'Space', windowsVirtualKeyCode: 32 }).catch(() => {});
    }
    return true;
  }

  async clearAndType(selector, text) {
    const nodeId = await this.queryNode(selector);
    if (!nodeId) {
      throw new Error(`Could not find input selector: ${selector}`);
    }
    const isTextarea = selector.includes('textarea');
    const clicked = await this.clickSelector(selector, isTextarea ? 28 : null);
    if (!clicked) {
      throw new Error(`Could not click input selector: ${selector}`);
    }
    await this.send('DOM.focus', { nodeId }).catch(() => {});
    await sleep(150);
    // Select all using Meta+A (macOS) and Ctrl+A (Windows/Linux) + Backspace twice to ensure clean field
    for (let i = 0; i < 2; i++) {
      await this.send('Input.dispatchKeyEvent', {
        type: 'rawKeyDown',
        key: 'a',
        code: 'KeyA',
        windowsVirtualKeyCode: 65,
        modifiers: 4,
        commands: ['selectAll'],
      });
      await this.send('Input.dispatchKeyEvent', {
        type: 'keyUp',
        key: 'a',
        code: 'KeyA',
        windowsVirtualKeyCode: 65,
        modifiers: 4,
      });
      await this.send('Input.dispatchKeyEvent', {
        type: 'rawKeyDown',
        key: 'a',
        code: 'KeyA',
        windowsVirtualKeyCode: 65,
        modifiers: 2,
        commands: ['selectAll'],
      });
      await this.send('Input.dispatchKeyEvent', {
        type: 'keyUp',
        key: 'a',
        code: 'KeyA',
        windowsVirtualKeyCode: 65,
        modifiers: 2,
      });
      await sleep(60);
      await this.send('Input.dispatchKeyEvent', {
        type: 'keyDown',
        key: 'Backspace',
        code: 'Backspace',
        windowsVirtualKeyCode: 8,
      });
      await this.send('Input.dispatchKeyEvent', {
        type: 'keyUp',
        key: 'Backspace',
        code: 'Backspace',
        windowsVirtualKeyCode: 8,
      });
      await sleep(60);
    }
    if (text) {
      await this.send('Input.insertText', { text }).catch(() => {});
      await sleep(200);
    }
  }

  async pressEscape() {
    await this.send('Input.dispatchKeyEvent', {
      type: 'keyDown',
      key: 'Escape',
      code: 'Escape',
      windowsVirtualKeyCode: 27,
    });
    await this.send('Input.dispatchKeyEvent', {
      type: 'keyUp',
      key: 'Escape',
      code: 'Escape',
      windowsVirtualKeyCode: 27,
    });
  }

  async dismissModals() {
    if (!await this.queryNode('#g1-welcome-dialog')) return;
    const closeSel = '#g1-welcome-dialog button[aria-label="关闭对话框"], #g1-welcome-dialog button[aria-label="Close"], #g1-welcome-dialog button[aria-label="Close dialog"]';
    console.log('[AiStudioTTS] Dismissing welcome dialog...');
    if (!await this.clickSelector(closeSel)) {
      throw new Error('Could not close the AI Studio welcome dialog using its close button.');
    }
    for (let i = 0; i < 10; i++) {
      await sleep(200);
      if (!await this.queryNode('#g1-welcome-dialog')) return;
    }
    throw new Error('AI Studio welcome dialog remained open after clicking its close button.');
  }

  async ensureDialogEditorOpen() {
    await this.dismissModals();
    // Wait up to 15s for either the speech block editor or the landing "Create new dialog" card
    for (let i = 0; i < 15; i++) {
      await this.dismissModals();
      const editorNode = await this.queryNode('textarea[aria-label="Speech block text"]');
      if (editorNode) break;
      const createCard = await this.queryNode('.create-dialog-card');
      if (createCard) {
        console.log('[AiStudioTTS] Clicking "Create new dialog" card...');
        this.lastAppliedStyle = null;
        this.verifiedVoice = null;
        await this.clickSelector('.create-dialog-card');
        await sleep(1500);
      } else {
        await sleep(1000);
      }
    }

    const readyNode = await this.queryNode('textarea[aria-label="Speech block text"]');
    if (!readyNode) {
      throw new Error('Speech block textarea did not appear on AI Studio page.');
    }

    // Ensure Single-speaker mode is active
    const singleSpeakerHtml = await this.getOuterHTML('button[aria-label="Single-speaker"]');
    if (singleSpeakerHtml && !singleSpeakerHtml.includes('active')) {
      console.log('[AiStudioTTS] Switching to Single-speaker mode...');
      this.lastAppliedStyle = null;
      this.verifiedVoice = null;
      await this.clickSelector('button[aria-label="Single-speaker"]');
      await sleep(800);
    }
  }

  async getActiveVoiceName() {
    const html = await this.getOuterHTML('.active-voice-card .voice-display-name');
    return stripHtml(html);
  }

  async ensureVoice(targetVoice) {
    this.verifiedVoice = null;
    const requested = (targetVoice || '').trim();
    if (!requested) {
      throw new Error('A target voice is required before synthesizing speech.');
    }
    // Map legacy internal names to natural Gemini 3.8 Flash TTS voices
    const voiceMap = {
      matrix_female: 'Lumi',
      natural_american_male: 'Sadaltager',
      Fenrir: 'Bodi',
    };
    const desired = voiceMap[requested] || requested;

    const fixPanelStyle = async () => {
      const panelNode = await this.queryNode('.ms-sliding-right-panel-dialog');
      if (panelNode) {
        await this.send('DOM.setAttributeValue', {
          nodeId: panelNode,
          name: 'style',
          value: 'position: fixed !important; right: 0px !important; top: 0px !important; width: 550px !important; height: 100vh !important; z-index: 99999 !important; transform: none !important;',
        }, 2000).catch(() => {});
      }
    };

    // Close drawer first if left open from an earlier session
    const closeBtnPre = await this.queryNode('button[data-test-close-button]');
    if (closeBtnPre) {
      await fixPanelStyle();
      await this.clickSelector('button[data-test-close-button]');
      await this.send('DOM.focus', { nodeId: closeBtnPre }).catch(() => {});
      await this.send('Input.dispatchKeyEvent', { type: 'keyDown', key: ' ', code: 'Space', windowsVirtualKeyCode: 32 });
      await this.send('Input.dispatchKeyEvent', { type: 'keyUp', key: ' ', code: 'Space', windowsVirtualKeyCode: 32 });
      for (let i = 0; i < 10; i++) {
        await sleep(200);
        if (!await this.queryNode('button[data-test-close-button]')) break;
      }
      if (await this.queryNode('button[data-test-close-button]')) {
        await this.pressEscape();
        await sleep(400);
      }
    }

    const currentVoice = await this.getActiveVoiceName();
    if (currentVoice === desired) {
      console.log(`[AiStudioTTS] Voice already set to "${currentVoice}".`);
      this.verifiedVoice = currentVoice;
      return currentVoice;
    }

    console.log(`[AiStudioTTS] Selecting voice "${desired}" (current: "${currentVoice || 'unknown'}")...`);
    let opened = false;
    for (let attempt = 0; attempt < 6; attempt++) {
      opened = await this.clickSelector('button.active-voice-card-trigger[aria-label="Open voice settings"]');
      if (opened) break;
      const openPanelBtn = await this.queryNode('button[aria-label="Open run settings panel"]');
      if (openPanelBtn) {
        await this.clickSelector('button[aria-label="Open run settings panel"]');
      }
      await sleep(800);
    }
    if (!opened) {
      throw new Error('Could not open Speaker settings drawer.');
    }
    await sleep(900);

    // In background CDP without window focus, CSS slide-in animations do not run,
    // leaving .ms-sliding-right-panel-dialog translated off-screen (translateX(100%)).
    // Force transform to none and position fixed so the panel and all cards are within the visible viewport.
    await fixPanelStyle();

    const cssVoice = desired.replace(/[\\"\n\r\f]/g, ch => `\\${ch.codePointAt(0).toString(16)} `);
    const exactCardSel = `div.voice-card[data-voice-name="${cssVoice}"] button.voice-card-content`;
    const selectedCardSel = `div.voice-card.selected[data-voice-name="${cssVoice}"] button.voice-card-content[aria-label="${cssVoice} (Current)"]`;
    let selected = Boolean(await this.queryNode(selectedCardSel));
    let initialCardNode = 0;
    for (let w = 0; !selected && w < 10; w++) {
      if (await this.queryNode(selectedCardSel)) {
        selected = true;
        break;
      }
      initialCardNode = await this.queryNode(exactCardSel);
      if (initialCardNode && await this.getNodeBox(initialCardNode)) {
        break;
      }
      await sleep(300);
    }

    if (!selected) {
      const searchSel = 'ms-input-field.voice-search-input input[aria-label="Search voices"], input[aria-label="Search voices"]';
      const searchNode = await this.queryNode(searchSel);
      if (searchNode) {
        console.log(`[AiStudioTTS] Searching for voice "${desired}"...`);
        await this.clearAndType(searchSel, desired).catch(() => {});
        await this.send('Input.dispatchKeyEvent', { type: 'rawKeyDown', key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13 }).catch(() => {});
        await this.send('Input.dispatchKeyEvent', { type: 'char', key: 'Enter', code: 'Enter', text: '\r', windowsVirtualKeyCode: 13 }).catch(() => {});
        await this.send('Input.dispatchKeyEvent', { type: 'keyUp', key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13 }).catch(() => {});
        await sleep(800);
      }
    }

    const selectionDeadline = Date.now() + 20000;
    let previousBox = null;
    let clickAttempts = 0;
    while (!selected && Date.now() < selectionDeadline) {
      await fixPanelStyle();
      if (await this.queryNode(selectedCardSel)) {
        selected = true;
        break;
      }
      if (clickAttempts < 3) {
        // Search results can move during Angular layout transitions. Re-query both
        // the exact target node and its box on observations at least 200ms apart.
        const exactCardNode = await this.queryNode(exactCardSel);
        const box = exactCardNode ? await this.getNodeBox(exactCardNode) : null;
        const stable = box && previousBox && ['left', 'top', 'w', 'h'].every(
          key => Math.abs(box[key] - previousBox[key]) <= 1
        );
        previousBox = box;
        if (stable && Date.now() < selectionDeadline) {
          if (await this.queryNode(selectedCardSel)) {
            selected = true;
            break;
          }
          clickAttempts += 1;
          console.log(`[AiStudioTTS] Clicking stable exact voice "${desired}" (attempt ${clickAttempts}/3)...`);
          await this.clickSelector(exactCardSel);
          if (exactCardNode) {
            await this.send('DOM.focus', { nodeId: exactCardNode }).catch(() => {});
            await this.send('Input.dispatchKeyEvent', { type: 'keyDown', key: ' ', code: 'Space', windowsVirtualKeyCode: 32 });
            await this.send('Input.dispatchKeyEvent', { type: 'keyUp', key: ' ', code: 'Space', windowsVirtualKeyCode: 32 });
          }
          // A successful native click/activation only means events were sent. Stop
          // only when this exact card confirms both selected and Current state.
          const confirmationDeadline = Math.min(selectionDeadline, Date.now() + 1500);
          while (Date.now() < confirmationDeadline) {
            if (await this.queryNode(selectedCardSel)) {
              selected = true;
              break;
            }
            await sleep(200);
          }
          previousBox = null;
          if (selected) break;
        }
      }
      await sleep(200);
    }
    if (!selected) {
      throw new Error(`Speaker settings did not confirm "${desired}" as the selected current voice within 20s (${clickAttempts}/3 exact-card click attempts).`);
    }
    let drawerClosed = false;
    for (let c = 0; c < 3; c++) {
      await this.clickSelector('button[data-test-close-button]');
      await this.send('Input.dispatchKeyEvent', { type: 'rawKeyDown', key: 'Escape', code: 'Escape', windowsVirtualKeyCode: 27 }).catch(() => {});
      await this.send('Input.dispatchKeyEvent', { type: 'keyUp', key: 'Escape', code: 'Escape', windowsVirtualKeyCode: 27 }).catch(() => {});
      await sleep(400);
      drawerClosed = !await this.queryNode('button[data-test-close-button]');
      if (drawerClosed) break;
    }

    let updatedVoice = '';
    for (let i = 0; i < 10; i++) {
      await sleep(200);
      drawerClosed = !await this.queryNode('button[data-test-close-button]');
      updatedVoice = await this.getActiveVoiceName();
      if (drawerClosed && updatedVoice === desired) break;
    }
    if (!drawerClosed || updatedVoice !== desired) {
      throw new Error(`Voice verification failed after closing Speaker settings: expected "${desired}", found "${updatedVoice || 'unknown'}"${drawerClosed ? '' : ' (drawer still open)'}.`);
    }
    this.verifiedVoice = updatedVoice;
    console.log(`[AiStudioTTS] Active voice is now: "${updatedVoice}".`);
    return updatedVoice;
  }

  async getActiveStyleName() {
    const html = await this.getOuterHTML('button[aria-label="Style"] .chip-label');
    return stripHtml(html);
  }

  async ensureStyle(stylePrompt) {
    const cleanStyle = (stylePrompt || '').trim();
    if (this.lastAppliedStyle === cleanStyle) return;

    const currentStyle = await this.getActiveStyleName();
    if (currentStyle === cleanStyle) {
      console.log(`[AiStudioTTS] Style already set to "${currentStyle}".`);
      this.lastAppliedStyle = currentStyle;
      return;
    }

    this.lastAppliedStyle = null;
    console.log(`[AiStudioTTS] Setting style prompt: "${cleanStyle}" (current: "${currentStyle || 'none'}")...`);
    const styleTextareaSel = 'textarea[aria-label="Describe the voice style"]';
    let node = await this.queryNode(styleTextareaSel);
    if (!node) {
      await this.clickSelector('button[aria-label="Style"]');
      for (let i = 0; i < 8; i++) {
        await sleep(250);
        node = await this.queryNode(styleTextareaSel);
        if (node) break;
      }
    }
    if (!node) {
      const chipNode = await this.queryNode('button[aria-label="Style"]');
      if (chipNode) {
        await this.send('DOM.focus', { nodeId: chipNode }).catch(() => {});
        await this.send('Input.dispatchKeyEvent', { type: 'keyDown', key: ' ', code: 'Space', windowsVirtualKeyCode: 32 }).catch(() => {});
        await this.send('Input.dispatchKeyEvent', { type: 'keyUp', key: ' ', code: 'Space', windowsVirtualKeyCode: 32 }).catch(() => {});
      }
      for (let i = 0; i < 5; i++) {
        await sleep(300);
        node = await this.queryNode(styleTextareaSel);
        if (node) break;
      }
    }
    if (node) {
      await this.clearAndType(styleTextareaSel, cleanStyle);
      await sleep(300);
      await this.pressEscape();
      await sleep(400);
      this.lastAppliedStyle = cleanStyle;
    } else {
      await this.pressEscape();
      await sleep(300);
      throw new Error('Could not find the voice style textarea for the requested style prompt.');
    }
  }

  async prepareClip(targetVoice, stylePrompt = '') {
    this.verifiedVoice = null;
    await this.dismissModals();
    const hasPlayer = await this.queryNode('.player-container');
    if (hasPlayer) {
      console.log('[AiStudioTTS] Clearing the previous speech generation before preparing a new clip...');
      if (!await this.clickSelector('button[data-test-clear="outside"]')) {
        throw new Error('Could not clear the previous speech generation before preparing a new clip.');
      }
      await sleep(1000);
    }
    await this.ensureDialogEditorOpen();
    const actualVoice = await this.ensureVoice(targetVoice);
    await this.ensureStyle(stylePrompt);
    return actualVoice;
  }

  async synthesizeClip(clipId, text, outWavPath, timeoutMs = 120000) {
    let expectedVoice = this.verifiedVoice;
    if (!expectedVoice) {
      expectedVoice = await this.getActiveVoiceName();
      if (expectedVoice) {
        this.verifiedVoice = expectedVoice;
      } else {
        throw new Error('Voice must be verified with ensureVoice or prepareClip before synthesizing a clip.');
      }
    }
    const runWithVerifiedVoice = async () => {
      const actualVoice = await this.getActiveVoiceName();
      if (actualVoice !== expectedVoice) {
        this.verifiedVoice = null;
        throw new Error(`Voice changed before Run for clip ${clipId}: expected "${expectedVoice}", found "${actualVoice || 'unknown'}".`);
      }
      console.log(`[AiStudioTTS] Verified active voice "${actualVoice}" before Run for clip ${clipId}.`);
      if (!await this.clickSelector('button.ctrl-enter-submits')) {
        throw new Error('Could not click Run button (button.ctrl-enter-submits)');
      }
      const textNode = await this.queryNode('textarea[aria-label="Speech block text"]');
      if (textNode) {
        await this.send('DOM.focus', { nodeId: textNode }).catch(() => {});
        await this.send('Input.dispatchKeyEvent', { type: 'keyDown', key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13, modifiers: 4 }).catch(() => {});
        await this.send('Input.dispatchKeyEvent', { type: 'keyUp', key: 'Enter', code: 'Enter', windowsVirtualKeyCode: 13, modifiers: 4 }).catch(() => {});
      }
    };

    const textareaSel = 'textarea[aria-label="Speech block text"]';
    await this.clearAndType(textareaSel, text);
    await sleep(400);

    // Prepare listener for the MakerSuiteService GenerateContent RPC response
    let resolvedAudio = null;
    let rpcError = null;

    const extractAudioFromBody = (bodyStr) => {
      if (!bodyStr) return null;
      // MakerSuiteService streams multiple ["audio/l16; rate=24000; channels=1", "<base64>"] chunks in the response array
      const pcmRe = /\["audio\/l16;\s*rate=(\d+);\s*channels=(\d+)",\s*"([A-Za-z0-9+/=_-]+)"\]/g;
      const pcmChunks = [];
      let sampleRate = 24000;
      let channels = 1;
      let m;
      while ((m = pcmRe.exec(bodyStr)) !== null) {
        sampleRate = parseInt(m[1], 10) || 24000;
        channels = parseInt(m[2], 10) || 1;
        pcmChunks.push(Buffer.from(m[3], 'base64'));
      }
      if (pcmChunks.length > 0) {
        const pcmBuf = Buffer.concat(pcmChunks);
        if (pcmBuf.length > 1000) {
          return pcm16ToWavBuffer(pcmBuf, sampleRate, channels, 16);
        }
      }
      // Check for direct audio/wav base64 payload
      const mWav = bodyStr.match(/\["audio\/(?:x-)?wav",\s*"([A-Za-z0-9+/=\r\n]+)"\]/);
      if (mWav) {
        const b64 = mWav[1].replace(/[\r\n\s]+/g, '');
        const wavBuf = Buffer.from(b64, 'base64');
        if (wavBuf.length > 1000) {
          return wavBuf;
        }
      }
      // Check if MakerSuiteService GenerateContent response contains an RPC error
      if (
        (bodyStr.includes('RESOURCE_EXHAUSTED') || (bodyStr.includes('error') && (bodyStr.includes('quota') || bodyStr.includes('rate_limit')))) &&
        !bodyStr.includes('voice-replication')
      ) {
        rpcError = `RPC error in speech response: ${bodyStr.slice(0, 300)}`;
      }
      return null;
    };

    const listener = async (reqId, info = {}) => {
      // Ignore unrelated system notifications or banner metadata
      if (info.url && !info.url.includes('MakerSuiteService') && !info.url.includes('GenerateContent')) {
        return;
      }
      try {
        const res = await this.send('Network.getResponseBody', { requestId: reqId });
        if (!res || !res.body) return;
        const bodyStr = res.base64Encoded
          ? Buffer.from(res.body, 'base64').toString('utf8')
          : res.body;
        const wavBuf = extractAudioFromBody(bodyStr);
        if (wavBuf) {
          resolvedAudio = wavBuf;
        }
      } catch (e) {
        // Ignore transient getResponseBody errors on unrelated requests
      }
    };

    this.finishedListeners.push(listener);
    try {
      // Wait until the Run button label is ready ("Run", not "Stop")
      for (let w = 0; w < 15; w++) {
        const lbl = stripHtml(await this.getOuterHTML('button.ctrl-enter-submits .run-button-label'));
        if (!lbl || /run/i.test(lbl)) break;
        await sleep(400);
      }

      await this.dismissModals();
      await runWithVerifiedVoice();

      const startTime = Date.now();
      let retriedClick = false;
      while (Date.now() - startTime < timeoutMs) {
        if (resolvedAudio) break;
        if (rpcError) throw new Error(rpcError);

        // If 2.5s have passed, no RPC finished yet, and the button still says "Run" (not "Stop"),
        // the initial click was swallowed during Angular transition; click Run once more.
        if (!retriedClick && Date.now() - startTime > 2500 && !resolvedAudio) {
          const lbl = stripHtml(await this.getOuterHTML('button.ctrl-enter-submits .run-button-label'));
          if (lbl && /^run$/i.test(lbl)) {
            console.log(`    [*] Re-clicking Run button for clip ${clipId}...`);
            retriedClick = true;
            await runWithVerifiedVoice();
          }
        }

        // Also check DOM for any visible error snackbar/banner
        const errToast = stripHtml(await this.getOuterHTML('mat-snack-bar-container, .error-message, .quota-error'));
        if (errToast && /quota|rate limit|exceeded|error|failed/i.test(errToast)) {
          throw new Error(`AI Studio UI error toast: ${errToast}`);
        }
        await sleep(350);
      }

      if (!resolvedAudio) {
        throw new Error(`Timed out after ${Math.round(timeoutMs / 1000)}s waiting for Gemini 3.8 Flash TTS audio RPC`);
      }

      const tmpPath = `${outWavPath}.tmp.${process.pid}.wav`;
      fs.mkdirSync(path.dirname(outWavPath), { recursive: true });
      fs.writeFileSync(tmpPath, resolvedAudio);
      const check = verifyWavFile(tmpPath);
      if (!check.valid) {
        try { fs.unlinkSync(tmpPath); } catch (e) {}
        throw new Error(`Generated WAV file for clip ${clipId} failed ffprobe validation.`);
      }
      fs.renameSync(tmpPath, outWavPath);
      return check.duration;
    } finally {
      this.finishedListeners = this.finishedListeners.filter(fn => fn !== listener);
    }
  }
}

async function ensureAiStudioTtsTarget(port) {
  const debugUrl = `http://127.0.0.1:${port}/json/list`;
  let targets = await (await fetch(debugUrl)).json();

  let target = targets.find(
    t => t.type === 'page' && t.url && t.url.includes('aistudio.google.com/generate-speech')
  );
  if (target) {
    // Ensure model=gemini-3.8-flash-tts is in the URL
    if (!target.url.includes('gemini-3.8-flash-tts')) {
      const client = new AiStudioTtsClient(target.webSocketDebuggerUrl);
      await client.connect();
      try {
        await client.send('Page.navigate', { url: TARGET_URL });
        await sleep(4000);
      } finally {
        client.close();
      }
      targets = await (await fetch(debugUrl)).json();
      target = targets.find(
        t => t.type === 'page' && t.url && t.url.includes('aistudio.google.com/generate-speech')
      ) || target;
    }
    return target;
  }

  // Open a new tab to AI Studio Generate Speech via browser WebSocket
  console.log(`[AiStudioTTS] Opening ${TARGET_URL} on CDP port ${port}...`);
  const ver = await (await fetch(`http://127.0.0.1:${port}/json/version`)).json();
  const browserClient = new AiStudioTtsClient(ver.webSocketDebuggerUrl, true);
  await browserClient.connect();
  try {
    await browserClient.send('Target.createTarget', {
      url: TARGET_URL,
      newWindow: false,
      background: true,
    });
  } finally {
    browserClient.close();
  }

  for (let i = 0; i < 15; i++) {
    await sleep(1000);
    targets = await (await fetch(debugUrl)).json();
    target = targets.find(
      t => t.type === 'page' && t.url && t.url.includes('aistudio.google.com/generate-speech')
    );
    if (target) {
      await sleep(2500);
      return target;
    }
  }

  throw new Error(`Could not open or locate AI Studio Generate Speech tab on port ${port}`);
}

async function main() {
  const args = process.argv.slice(2);
  let planFile = null;
  let port = null;
  let voice = 'Sadaltager';
  let style = '';
  let clipsFilter = null;
  let force = false;
  let timeoutSec = 120;

  for (let i = 0; i < args.length; i++) {
    if (args[i] === '--plan' && args[i + 1]) {
      planFile = args[++i];
    } else if (args[i] === '--port' && args[i + 1]) {
      port = parseInt(args[++i], 10);
    } else if (args[i] === '--voice' && args[i + 1]) {
      voice = args[++i].trim();
    } else if (args[i] === '--style' && args[i + 1]) {
      style = args[++i].trim();
    } else if (args[i] === '--clips' && args[i + 1]) {
      clipsFilter = args[++i].split(',').map(x => parseInt(x.trim(), 10)).filter(x => !isNaN(x));
    } else if (args[i] === '--timeout' && args[i + 1]) {
      timeoutSec = parseInt(args[++i], 10) || 120;
    } else if (args[i] === '--force') {
      force = true;
    }
  }

  if (!planFile || !fs.existsSync(planFile) || !Number.isInteger(port) || port <= 0 || port > 65535) {
    console.error(
      'Usage: node studio/aistudio_tts_driver.js --plan <manifest.json> --port <cdp_port> [--voice Sadaltager] [--style "..."] [--clips 1,2] [--force]'
    );
    process.exit(1);
  }

  const manifest = JSON.parse(fs.readFileSync(planFile, 'utf8'));
  const projectDir = path.dirname(path.resolve(planFile));
  const ttsDir = path.join(projectDir, 'out', 'tts_en');
  fs.mkdirSync(ttsDir, { recursive: true });

  const allClips = manifest.clips || [];
  const selectedClips = clipsFilter && clipsFilter.length > 0
    ? allClips.filter(c => clipsFilter.includes(c.id || c.clip))
    : allClips;

  // Filter down to clips that actually need synthesis before touching the browser
  const pendingClips = [];
  for (const c of selectedClips) {
    const cid = c.id || c.clip;
    const text = (c.spoken_en || c.vo_en || '').trim();
    if (!text) continue;
    const rawWav = path.join(ttsDir, `clip${String(cid).padStart(2, '0')}_raw.wav`);
    const metaFile = path.join(ttsDir, `clip${String(cid).padStart(2, '0')}_meta.json`);
    const clipStyle = String(c.tts_style || style || "").trim();
    const requestedVoice = ({ matrix_female: "Lumi", natural_american_male: "Sadaltager", Fenrir: "Bodi" })[voice] || voice;
    let need = force || !fs.existsSync(rawWav) || !fs.existsSync(metaFile);
    if (!need && fs.existsSync(metaFile)) {
      try {
        const meta = JSON.parse(fs.readFileSync(metaFile, 'utf8'));
        if (
          meta.text !== text ||
          meta.engine !== 'gemini-3.8-flash-tts-cdp' ||
          meta.voice !== requestedVoice ||
          meta.actual_voice !== requestedVoice ||
          meta.style !== clipStyle ||
          !verifyWavFile(rawWav).valid
        ) {
          need = true;
        }
      } catch (e) {
        need = true;
      }
    }
    if (!need) {
      console.log(`  [Clip ${String(cid).padStart(2, '0')}] Up-to-date cache: ${rawWav}`);
    } else {
      pendingClips.push({ cid, text, style: clipStyle, rawWav, metaFile });
    }
  }

  if (pendingClips.length === 0) {
    console.log('[AiStudioTTS] All requested clips are already cached and verified.');
    return;
  }

  console.log(`[AiStudioTTS] Connecting to AI Studio (gemini-3.8-flash-tts) on CDP port ${port}...`);
  const target = await ensureAiStudioTtsTarget(port);
  console.log(`[AiStudioTTS] Attached to tab: ${target.title} (${target.url})`);

  const client = new AiStudioTtsClient(target.webSocketDebuggerUrl);
  await client.connect();

  try {
    for (const item of pendingClips) {
      const { cid, text, style: clipStyle, rawWav, metaFile } = item;
      const padId = String(cid).padStart(2, '0');
      let actualVoice = await client.prepareClip(voice, clipStyle);
      console.log(`  [Clip ${padId}] Synthesizing via Gemini 3.8 Flash TTS (${actualVoice}): '${text.slice(0, 68)}...'`);
      let dur = null;
      let lastErr = null;
      for (let attempt = 1; attempt <= 3; attempt++) {
        try {
          dur = await client.synthesizeClip(cid, text, rawWav, timeoutSec * 1000);
          break;
        } catch (err) {
          lastErr = err;
          if (attempt < 3) {
            console.warn(`  [Clip ${padId}] Attempt ${attempt}/3 failed: ${err.message}. Retrying in 4s...`);
            await sleep(4000);
            try {
              actualVoice = await client.prepareClip(voice, clipStyle);
            } catch (prepErr) {
              // Ignore prep error on retry
            }
          }
        }
      }
      if (dur === null) {
        throw lastErr;
      }
      fs.writeFileSync(
        metaFile,
        JSON.stringify(
          {
            id: cid,
            text,
            duration: dur,
            voice: actualVoice,
            actual_voice: actualVoice,
            style: (clipStyle || '').trim(),
            engine: 'gemini-3.8-flash-tts-cdp',
          },
          null,
          2
        ) + '\n'
      );
      console.log(`  [Clip ${padId}] Saved ${rawWav} (${dur.toFixed(2)}s)`);
      await sleep(800);
    }
  } finally {
    client.close();
  }
}

module.exports = { AiStudioTtsClient, ensureAiStudioTtsTarget };

if (require.main === module) {
  main().catch(err => {
    console.error('[AiStudioTTS] Error:', err.message || err);
    process.exit(1);
  });
}
