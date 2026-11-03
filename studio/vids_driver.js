/**
 * Google Vids (Gemini Omni 1.1 Flash) Automated Video Clip Generation Driver
 *
 * Strictly uses native CDP domains: DOM, Page, Input, Network, IO.
 * ZERO Runtime.evaluate / Runtime.callFunctionOn.
 * Zero hardcoded screen coordinates: all element positions are computed
 * dynamically from DOM.getBoxModel relative to the current viewport.
 */

const fs = require('fs');
const path = require('path');
const { execFileSync, spawnSync } = require('child_process');
const { randomUUID } = require('crypto');

const FLOW_LOCK_PATH = path.join(__dirname, '..', 'registry', 'flow_generation.lock');
const FLOW_LOCK_POLL_MS = 5000;
const FLOW_LOCK_UNKNOWN_OWNER_TIMEOUT_MS = 30000;
const PAGE_ALLOWED_DOMAINS = /^(DOM|Page|Input|Network|IO)\./;

function pidAlive(pid) {
  if (!pid || typeof pid !== 'number') return false;
  try {
    process.kill(pid, 0);
    return true;
  } catch (e) {
    return e.code === 'EPERM';
  }
}

function readFlowLock() {
  try {
    return JSON.parse(fs.readFileSync(FLOW_LOCK_PATH, 'utf-8'));
  } catch (e) {
    return null;
  }
}

async function acquireFlowLock(projectLabel, wait = true) {
  fs.mkdirSync(path.dirname(FLOW_LOCK_PATH), { recursive: true });
  let waitedMs = 0;
  let unknownOwnerSince = null;
  while (true) {
    try {
      const fd = fs.openSync(FLOW_LOCK_PATH, 'wx');
      const ownerToken = randomUUID();
      const lockIdentity = fs.fstatSync(fd);
      const payload = {
        pid: process.pid,
        owner_token: ownerToken,
        engine: 'vids_omni',
        project: projectLabel,
        started_at: new Date().toISOString(),
      };
      fs.writeFileSync(fd, JSON.stringify(payload, null, 2) + '\n');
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
      if (waitedMs > 0) {
        console.log(`[VidsDriver] Generation lock acquired after waiting ${Math.round(waitedMs / 1000)}s`);
      }
      return;
    } catch (e) {
      if (e.code !== 'EEXIST') throw e;
    }
    const holder = readFlowLock();
    const verifiedOwner = holder && Number.isInteger(holder.pid) && holder.pid > 0;
    if (!verifiedOwner) {
      unknownOwnerSince ??= Date.now();
      if (Date.now() - unknownOwnerSince >= FLOW_LOCK_UNKNOWN_OWNER_TIMEOUT_MS) {
        console.error('[VidsDriver] Generation lock owner remains unverified; leaving the lock intact and stopping. Inspect registry/flow_generation.lock before retrying.');
        process.exit(75);
      }
    } else {
      unknownOwnerSince = null;
    }
    if (verifiedOwner && !pidAlive(holder.pid)) {
      console.error('[VidsDriver] Generation lock owner is no longer live; inspect registry/flow_generation.lock before retrying. Automatic reclaim is disabled.');
      process.exit(75);
    }
    const holderLabel = holder && holder.project ? `${holder.project} (pid ${holder.pid})` : 'unverified owner';
    if (!wait) {
      console.error(`[VidsDriver] Generation lock is busy: ${holderLabel}`);
      process.exit(75);
    }
    if (waitedMs % 60000 === 0) {
      console.log(`[VidsDriver] Generation lock is busy: ${holderLabel}; waiting without replacing it...`);
    }
    await sleep(FLOW_LOCK_POLL_MS);
    waitedMs += FLOW_LOCK_POLL_MS;
  }
}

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

function isGeneratedVideoUrl(url) {
  if (!url || typeof url !== 'string') return false;
  if (url.startsWith('blob:')) return false;
  if (url.includes('gstatic.com/docs/videos/')) return false;
  if (url.includes('mime=audio')) return false;
  return (
    url.includes('usercontent.google.com/download') ||
    url.includes('googleusercontent.com') ||
    (url.includes('videoplayback') && !url.includes('mime=audio'))
  );
}

class VidsClient {
  constructor(wsUrl, allowBrowserDomains = false) {
    this.wsUrl = wsUrl;
    this.allowBrowserDomains = allowBrowserDomains;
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
          const mime = (resp.mimeType || '').toLowerCase();
          if (isGeneratedVideoUrl(u) || (mime.startsWith('video/') && !u.includes('gstatic.com'))) {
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
      for (const { reject } of this.pending.values()) {
        reject(new Error('WebSocket closed unexpectedly'));
      }
      this.pending.clear();
    };
    this.ws.onerror = (err) => {
      console.warn('[VidsClient] WebSocket error:', err.message || err);
    };
    if (!this.allowBrowserDomains) {
      await this.send('DOM.enable').catch(() => {});
      await this.send('Page.enable').catch(() => {});
      await this.send('Network.enable').catch(() => {});
      // 连接与编辑均通过后台 CDP 控制，不激活目标页或抢占系统焦点。
    }
  }

  send(method, params = {}, timeoutMs = 45000) {
    if (method === 'Page.bringToFront' || method === 'Target.activateTarget') {
      return Promise.reject(new Error(`Foreground activation is disabled: ${method}`));
    }
    if (!this.allowBrowserDomains && !PAGE_ALLOWED_DOMAINS.test(method)) {
      return Promise.reject(new Error(`Forbidden CDP domain on page target: ${method}`));
    }
    return new Promise((resolve, reject) => {
      if (!this.ws || this.ws.readyState !== 1) {
        return reject(new Error(`CDP WebSocket not open (state: ${this.ws ? this.ws.readyState : 'null'})`));
      }
      const id = this.msgId++;
      const timer = setTimeout(() => {
        if (this.pending.has(id)) {
          this.pending.delete(id);
          reject(new Error(`CDP ${method} timed out after ${timeoutMs}ms`));
        }
      }, timeoutMs);
      this.pending.set(id, {
        resolve: (res) => { clearTimeout(timer); resolve(res); },
        reject: (err) => { clearTimeout(timer); reject(err); },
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

  async smoothMove(toX, toY, steps = 5) {
    const startX = this.mouseX;
    const startY = this.mouseY;
    for (let i = 1; i <= steps; i++) {
      const t = i / steps;
      const factor = 1 - Math.pow(1 - t, 3);
      const curX = Math.round(startX + (toX - startX) * factor);
      const curY = Math.round(startY + (toY - startY) * factor);
      await this.send('Input.dispatchMouseEvent', { type: 'mouseMoved', x: curX, y: curY });
      await sleep(10 + Math.random() * 6);
    }
    this.mouseX = toX;
    this.mouseY = toY;
  }

  async click(x, y) {
    await this.smoothMove(x, y);
    await sleep(50 + Math.random() * 30);
    await this.send('Input.dispatchMouseEvent', { type: 'mousePressed', button: 'left', clickCount: 1, x, y });
    await sleep(60 + Math.random() * 30);
    await this.send('Input.dispatchMouseEvent', { type: 'mouseReleased', button: 'left', clickCount: 1, x, y });
    await sleep(180 + Math.random() * 80);
  }

  async pressKey(key, code, vk, modifiers = 0, commands = undefined) {
    const downParams = { type: 'rawKeyDown', key, code, windowsVirtualKeyCode: vk, nativeVirtualKeyCode: vk, modifiers };
    if (commands) downParams.commands = commands;
    await this.send('Input.dispatchKeyEvent', downParams);
    await this.send('Input.dispatchKeyEvent', { type: 'keyUp', key, code, windowsVirtualKeyCode: vk, nativeVirtualKeyCode: vk, modifiers });
  }

  async screenshot(filePath) {
    try {
      const res = await this.send('Page.captureScreenshot', { format: 'png' });
      fs.writeFileSync(filePath, Buffer.from(res.data, 'base64'));
      console.log(`[VidsClient] Screenshot saved: ${filePath}`);
    } catch (e) {
      console.warn(`[VidsClient] Screenshot failed: ${e.message}`);
    }
  }

  async rootNodeId(pierce = true) {
    const doc = await this.send('DOM.getDocument', { depth: 0 });
    return doc.root.nodeId;
  }

  async queryOne(selector, pierce = true) {
    const rootId = await this.rootNodeId(pierce);
    const res = await this.send('DOM.querySelector', { nodeId: rootId, selector }).catch(() => null);
    if (!res || !res.nodeId) return null;
    const bm = await this.send('DOM.getBoxModel', { nodeId: res.nodeId }).catch(() => null);
    const box = bm ? modelToBox(bm.model) : null;
    return { nodeId: res.nodeId, box };
  }

  async queryAll(selector, pierce = true) {
    const rootId = await this.rootNodeId(pierce);
    const res = await this.send('DOM.querySelectorAll', { nodeId: rootId, selector }).catch(() => null);
    const out = [];
    for (const nodeId of (res && res.nodeIds) || []) {
      const bm = await this.send('DOM.getBoxModel', { nodeId }).catch(() => null);
      const box = bm ? modelToBox(bm.model) : null;
      out.push({ nodeId, box });
    }
    return out;
  }

  async getText(nodeId) {
    const h = await this.send('DOM.getOuterHTML', { nodeId }).catch(() => null);
    return stripHtml(h && h.outerHTML);
  }

  async getAttrMap(nodeId) {
    const res = await this.send('DOM.getAttributes', { nodeId }).catch(() => null);
    const attrs = (res && res.attributes) || [];
    const map = {};
    for (let i = 0; i < attrs.length; i += 2) {
      map[attrs[i]] = attrs[i + 1];
    }
    return map;
  }

  async ensureEditorReady() {
    // 1. If a getting-started template dialog is open on a fresh Vids document,
    // click "制作 AI 视频" (index 0) or press Escape to dismiss it.
    const startCards = await this.queryAll('.appsDocsGettingStartedEntryPointSelectionViewLabel');
    const visibleCard = startCards.find(c => c.box && c.box.w > 10 && c.box.h > 10);
    if (visibleCard) {
      console.log(`[VidsClient] Dismissing getting-started modal via AI Video entry card at (${visibleCard.box.x}, ${visibleCard.box.y})...`);
      await this.click(visibleCard.box.x, visibleCard.box.y);
      await sleep(1500);
    }

    const modalClose = await this.queryOne('#insertabletemplates-dialog-notforstyling .docs-material-gm-dialog-title-close');
    if (modalClose && modalClose.box) {
      await this.click(modalClose.box.x, modalClose.box.y);
      await sleep(800);
    }

    // 2. If any avatar selection dialog is left open from an earlier session, close it.
    const dialogClose = await this.queryOne('.appsFlixPluginsVoiceoversAvatarsSelectionDialogDialogCloseButton');
    if (dialogClose && dialogClose.box && dialogClose.box.w > 10) {
      console.log('[VidsClient] Closing open avatar selection dialog...');
      await this.click(dialogClose.box.x, dialogClose.box.y);
      await sleep(600);
    }

    // 3. Ensure the "AI 视频片段" sidebar is open.
    let promptContainer = await this.queryOne('.collapsiblePromptBoxContainerWithTabs');
    if (!promptContainer || !promptContainer.box) {
      const railBtn = await this.queryOne('#content-library-rail-video-generation-element');
      if (!railBtn || !railBtn.box) {
        throw new Error('Google Vids AI Video rail button (#content-library-rail-video-generation-element) not found on page; account may lack Vids AI access.');
      }
      if (railBtn.box.y < 0 || railBtn.box.top < 0) {
        await this.send('DOM.scrollIntoViewIfNeeded', { nodeId: railBtn.nodeId }).catch(() => {});
        await sleep(200);
        const freshRail = await this.queryOne('#content-library-rail-video-generation-element');
        if (freshRail && freshRail.box) railBtn.box = freshRail.box;
      }
      console.log(`[VidsClient] Opening AI Video sidebar at (${railBtn.box.x}, ${railBtn.box.y})...`);
      await this.click(railBtn.box.x, railBtn.box.y);
      await sleep(1200);
      promptContainer = await this.queryOne('.collapsiblePromptBoxContainerWithTabs');
    }

    if (!promptContainer || !promptContainer.box) {
      throw new Error('Google Vids AI Video prompt container (.collapsiblePromptBoxContainerWithTabs) did not appear.');
    }

    // 4. Ensure the prompt box is expanded (when collapsed, height is ~130px; when expanded, ~308-368px).
    const expanded = await this.queryOne('.collapsiblePromptBoxContainerWithTabsExpanded');
    if (!expanded || !expanded.box) {
      const toggleBtn = await this.queryOne('button.collapsiblePromptBoxToggleExpansionButton');
      if (toggleBtn && toggleBtn.nodeId) {
        const tAttrs = await this.getAttrMap(toggleBtn.nodeId);
        const tLabel = tAttrs['aria-label'] || '';
        if (!tLabel.includes('收起') && (tLabel.includes('展开') || /expand/i.test(tLabel) || !tLabel)) {
          if (toggleBtn.box) {
            console.log(`[VidsClient] Expanding collapsible prompt box at (${toggleBtn.box.x}, ${toggleBtn.box.y})...`);
            await this.click(toggleBtn.box.x, toggleBtn.box.y);
            await sleep(800);
          }
        }
      } else {
        const editor = await this.queryOne('.promptTextAreaPromptRichTextInputInternal');
        if (editor && editor.box) {
          await this.click(editor.box.x, editor.box.y);
          await sleep(800);
        }
      }
    }

    // 5. Ensure the "创建" (Create) tab (first tab in collapsiblePromptBoxTabBar) is selected.
    await this.ensureCreateTabSelected();
  }

  async ensureCreateTabSelected() {
    for (let attempt = 0; attempt < 3; attempt++) {
      const tabs = await this.queryAll('button.collapsiblePromptBoxTabButton, [role="tab"]');
      let createTab = null;
      for (const t of tabs) {
        if (!t.box || t.box.w < 10) continue;
        const attrs = await this.getAttrMap(t.nodeId);
        const text = await this.getText(t.nodeId);
        const label = attrs['aria-label'] || text || '';
        if (label.includes('创建') || /create/i.test(label)) {
          createTab = { ...t, attrs };
          break;
        }
      }
      if (!createTab) {
        const visibleTabs = tabs.filter(t => t.box && t.box.w > 10);
        if (visibleTabs.length > 0) createTab = visibleTabs[0];
      }
      if (createTab) {
        const attrs = createTab.attrs || (await this.getAttrMap(createTab.nodeId));
        if (attrs['aria-selected'] === 'true') {
          return true;
        }
        console.log(`[VidsClient] Switching to 'Create' tab at (${createTab.box.x}, ${createTab.box.y})...`);
        await this.click(createTab.box.x, createTab.box.y);
        await sleep(800);
      } else {
        await sleep(400);
      }
    }
    return false;
  }

  async readSettingsButton() {
    const btns = await this.queryAll('button.appsDocsAiGenerativeaiVideoUiSidebarWizVideogencreationviewMenubuttonsMenubuttonGenerationSettingsButton');
    const visible = btns.find(b => b.box && b.box.w > 20 && b.box.h > 10);
    if (!visible) return null;
    const text = await this.getText(visible.nodeId);
    const attrs = await this.getAttrMap(visible.nodeId);
    return { ...visible, text, ariaLabel: attrs['aria-label'] || '' };
  }

  async isPopoverOpen(settingsBtn) {
    if (settingsBtn && settingsBtn.nodeId) {
      const attrs = await this.getAttrMap(settingsBtn.nodeId);
      if (attrs['aria-expanded'] === 'false') {
        return null;
      }
      if (attrs['aria-expanded'] === 'true') {
        const pops = await this.queryAll('.appsDocsAiGenerativeaiVideoUiSidebarWizVideogencreationviewMenubuttonsMenubuttonPopoverContainer');
        const pop = pops.find(p => p.box && p.box.w > 50 && p.box.h > 50);
        if (pop && pop.box) return pop;
        if (pops.length > 0) return pops[0];
        return { open: true, box: { x: 1273, y: 557, left: 1123, right: 1423, top: 417, bottom: 697 } };
      }
    }
    const pops = await this.queryAll('.appsDocsAiGenerativeaiVideoUiSidebarWizVideogencreationviewMenubuttonsMenubuttonPopoverContainer');
    const pop = pops.find(p => p.box && p.box.w > 50 && p.box.h > 50 && p.box.x > 500);
    if (!pop || !pop.box || !settingsBtn || !settingsBtn.box) return null;
    return pop;
  }

  async ensureSettings(targetDuration = 8, targetResolution = '1080p', targetAspectRatio = '16:9') {
    const clampedDur = Math.max(3, Math.min(10, Math.ceil((Number(targetDuration) || 8) - 0.05)));
    const resNorm = (targetResolution || '1080p').toLowerCase() === '720p' ? '720p' : '1080p';
    const wantVertical = String(targetAspectRatio || '16:9').includes('9:16');

    // Google Vids Omni natively supports 720p for 9:16 vertical videos (1080p radio is aria-disabled).
    // Downstream Phase 6 (studio sr) upscales 720p -> 1080p with Real-ESRGAN.
    let effectiveRes = wantVertical ? '720p' : resNorm;
    const summaryMatches = (summaryText, ariaLabel) => {
      const combined = `${summaryText || ''} ${ariaLabel || ''}`;
      const hasDur = new RegExp(`(^|[^0-9])${clampedDur}\\s*(s|秒)([^0-9]|$)`, 'i').test(combined);
      const hasRes = combined.toLowerCase().includes(effectiveRes);
      const hasAspect = wantVertical
        ? (combined.includes('竖屏') || /portrait|9:16|vertical/i.test(combined))
        : (!combined.includes('竖屏') && !/portrait|9:16|vertical/i.test(combined));
      return hasDur && hasRes && hasAspect;
    };

    for (let attempt = 1; attempt <= 3; attempt++) {
      try {
        await this.ensureEditorReady();
        await sleep(500);
        let sBtn = await this.readSettingsButton();
        if (!sBtn || !sBtn.box) {
          throw new Error('Generation settings button not found in AI Video sidebar');
        }

        const openPop = await this.isPopoverOpen(sBtn);
        if (!openPop && summaryMatches(sBtn.text, sBtn.ariaLabel)) {
          console.log(`[VidsClient] Settings already match: Omni • ${effectiveRes} • ${wantVertical ? '9:16' : '16:9'} • ${clampedDur}s (${sBtn.text || sBtn.ariaLabel})`);
          return clampedDur;
        }

        if (!openPop) {
          if (!sBtn.box || sBtn.box.y < 50 || sBtn.box.bottom > 1020) {
            await this.send('DOM.scrollIntoViewIfNeeded', { nodeId: sBtn.nodeId }).catch(() => {});
            await sleep(200);
            const freshSBtn = await this.readSettingsButton();
            if (freshSBtn && freshSBtn.box) sBtn = freshSBtn;
          }
          console.log(`[VidsClient] Opening settings popover at (${sBtn.box.x}, ${sBtn.box.y}); current: "${sBtn.text || sBtn.ariaLabel}"`);
          await this.click(sBtn.box.x, sBtn.box.y);
          for (let w = 0; w < 12; w++) {
            await sleep(300);
            sBtn = await this.readSettingsButton();
            if (sBtn && (await this.isPopoverOpen(sBtn))) break;
          }
        }

        sBtn = await this.readSettingsButton();
        let pop = await this.isPopoverOpen(sBtn);
        if (!pop) {
          console.log(`[VidsClient] Retrying click on settings button at (${sBtn.box.x}, ${sBtn.box.y})...`);
          await this.click(sBtn.box.x, sBtn.box.y);
          for (let w = 0; w < 10; w++) {
            await sleep(300);
            sBtn = await this.readSettingsButton();
            if (sBtn && (await this.isPopoverOpen(sBtn))) {
              pop = await this.isPopoverOpen(sBtn);
              break;
            }
          }
        }
        if (!pop) {
          throw new Error('Settings popover did not open above settings button');
        }

        // 1. Set Resolution (1080p preferred for 16:9; 9:16 vertical is native 720p)
        if (!wantVertical) {
          const resBtn = await this.queryOne('.appsDocsAiGenerativeaiVideoUiSidebarWizVideogencreationviewMenubuttonsMenubuttonResolutionSection button');
          if (resBtn && resBtn.box) {
            const curResText = (await this.getText(resBtn.nodeId)).toLowerCase();
            if (!curResText.includes(effectiveRes)) {
              await this.send('DOM.scrollIntoViewIfNeeded', { nodeId: resBtn.nodeId }).catch(() => {});
              await sleep(150);
              const freshResBtn = await this.queryOne('.appsDocsAiGenerativeaiVideoUiSidebarWizVideogencreationviewMenubuttonsMenubuttonResolutionSection button');
              if (freshResBtn && freshResBtn.box) {
                console.log(`[VidsClient] Opening resolution dropdown at (${freshResBtn.box.x}, ${freshResBtn.box.y}) (current: ${curResText})...`);
                await this.click(freshResBtn.box.x, freshResBtn.box.y);
                await sleep(500);
                const items = await this.queryAll('.appsDocsAiGenerativeaiVideoUiSidebarWizVideogencreationviewMenubuttonsMenubuttonResolutionSection li[role="menuitemradio"]');
                let clickedRes = false;
                let fallback720Item = null;
                for (const item of items) {
                  const itemText = (await this.getText(item.nodeId)).toLowerCase();
                  const itemAttrs = await this.getAttrMap(item.nodeId);
                  const isDisabled = itemAttrs['aria-disabled'] === 'true' || (itemAttrs.class || '').includes('list-item--disabled');
                  if (itemText.includes('720p')) {
                    fallback720Item = item;
                  }
                  if (itemText.includes(effectiveRes)) {
                    if (isDisabled && effectiveRes === '1080p') {
                      console.log('[VidsClient] 1080p is disabled on this account tier; falling back to 720p on Vids (studio sr will upscale 720p -> 1080p)...');
                      effectiveRes = '720p';
                      break;
                    }
                    await this.send('DOM.scrollIntoViewIfNeeded', { nodeId: item.nodeId }).catch(() => {});
                    await sleep(150);
                    const freshItem = (await this.queryAll('.appsDocsAiGenerativeaiVideoUiSidebarWizVideogencreationviewMenubuttonsMenubuttonResolutionSection li[role="menuitemradio"]')).find(it => it.nodeId === item.nodeId);
                    if (freshItem && freshItem.box) {
                      console.log(`[VidsClient] Selecting resolution ${effectiveRes} at (${freshItem.box.x}, ${freshItem.box.y})...`);
                      await this.click(freshItem.box.x, freshItem.box.y);
                      clickedRes = true;
                      await sleep(450);
                    }
                    break;
                  }
                }
                if (!clickedRes) {
                  await this.pressKey('Escape', 'Escape', 27);
                  await sleep(300);
                }
              }
            }
          }
        }

        // 2. Set Aspect Ratio (16:9 横屏 vs 9:16 竖屏)
        const targetRadioIdx = wantVertical ? 1 : 0;
        let aspectRadios = [];
        for (let rWait = 0; rWait < 8; rWait++) {
          aspectRadios = (await this.queryAll('.appsDocsAiGenerativeaiVideoUiSidebarWizVideogencreationviewMenubuttonsMenubuttonAspectRatioButtonGroup button[role="radio"]')).filter(r => r.box && r.box.w > 10 && r.box.x > 400);
          if (aspectRadios.length >= 2) break;
          await sleep(250);
        }
        let targetRadio = null;
        for (const r of aspectRadios) {
          const outer = await this.send('DOM.getOuterHTML', { nodeId: r.nodeId }).catch(() => null);
          const raw = (outer && outer.outerHTML) || '';
          const isV = raw.includes('竖屏') || raw.includes('9-16') || raw.includes('9:16') || /portrait|vertical/i.test(raw);
          if (wantVertical && isV) { targetRadio = r; break; }
          if (!wantVertical && !isV) { targetRadio = r; break; }
        }
        if (!targetRadio && aspectRadios[targetRadioIdx]) targetRadio = aspectRadios[targetRadioIdx];
        if (targetRadio && targetRadio.box) {
          const rAttrs = await this.getAttrMap(targetRadio.nodeId);
          if (rAttrs['aria-checked'] !== 'true') {
            await this.send('DOM.scrollIntoViewIfNeeded', { nodeId: targetRadio.nodeId }).catch(() => {});
            await sleep(150);
            const refreshedRadios = (await this.queryAll('.appsDocsAiGenerativeaiVideoUiSidebarWizVideogencreationviewMenubuttonsMenubuttonAspectRatioButtonGroup button[role="radio"]')).filter(r => r.nodeId === targetRadio.nodeId && r.box);
            const clickBox = refreshedRadios.length > 0 ? refreshedRadios[0].box : targetRadio.box;
            console.log(`[VidsClient] Selecting aspect ratio ${wantVertical ? '9:16' : '16:9'} at (${clickBox.x}, ${clickBox.y})...`);
            await this.click(clickBox.x, clickBox.y);
            await sleep(500);
          }
        }

        // 3. Set Duration Slider (3s .. 10s, step 1s) via keyboard navigation on the slider input
        await sleep(300);
        const sliderInput = await this.queryOne('.appsDocsAiGenerativeaiVideoUiSidebarWizVideogencreationviewMenubuttonsMenubuttonSlider input');
        if (sliderInput && sliderInput.nodeId) {
          await this.send('DOM.focus', { nodeId: sliderInput.nodeId }).catch(() => {});
          await sleep(100);
        }

        // Adjust duration up or down until label matches clampedDur
        for (let step = 0; step < 10; step++) {
          const lbl = await this.queryOne('.appsDocsAiGenerativeaiVideoUiSidebarWizVideogencreationviewMenubuttonsMenubuttonDurationLabel');
          const lblText = lbl ? await this.getText(lbl.nodeId) : '';
          const m = lblText.match(/(\d+)/);
          const curDur = m ? parseInt(m[1], 10) : null;
          if (curDur === clampedDur) {
            console.log(`[VidsClient] Duration slider confirmed at ${curDur}s`);
            break;
          }
          if (curDur !== null && curDur < clampedDur) {
            await this.pressKey('ArrowRight', 'ArrowRight', 39);
          } else if (curDur !== null && curDur > clampedDur) {
            await this.pressKey('ArrowLeft', 'ArrowLeft', 37);
          } else {
            break;
          }
          await sleep(180);
        }

        // 4. Close popover cleanly via Escape (twice if inner dropdown was open) + header click fallback
        await this.pressKey('Escape', 'Escape', 27);
        await sleep(350);
        sBtn = await this.readSettingsButton();
        if (await this.isPopoverOpen(sBtn)) {
          await this.pressKey('Escape', 'Escape', 27);
          await sleep(350);
        }
        sBtn = await this.readSettingsButton();
        if (await this.isPopoverOpen(sBtn)) {
          if (sBtn && sBtn.box) {
            console.log(`[VidsClient] Toggling settings button to close popover at (${sBtn.box.x}, ${sBtn.box.y})...`);
            await this.send('Input.dispatchMouseEvent', { type: 'mousePressed', button: 'left', clickCount: 1, x: sBtn.box.x, y: sBtn.box.y });
            await sleep(60);
            await this.send('Input.dispatchMouseEvent', { type: 'mouseReleased', button: 'left', clickCount: 1, x: sBtn.box.x, y: sBtn.box.y });
            await sleep(450);
          }
        }
        sBtn = await this.readSettingsButton();
        if (await this.isPopoverOpen(sBtn)) {
          const header = await this.queryOne('.appsDocsAiGenerativeaiVideoUiSidebarWizVideogensidebarHeader');
          if (header && header.box) {
            await this.click(header.box.left + 40, header.box.y);
          }
          await sleep(450);
        }

        const afterBtn = await this.readSettingsButton();
        const stillOpen = await this.isPopoverOpen(afterBtn);
        if (afterBtn && summaryMatches(afterBtn.text, afterBtn.ariaLabel)) {
          console.log(`[VidsClient] Confirmed settings: "${afterBtn.text}" (${afterBtn.ariaLabel})`);
          return clampedDur;
        }
        throw new Error(`Settings summary after update reads "${afterBtn ? afterBtn.text : 'null'}" (${afterBtn ? afterBtn.ariaLabel : ''}) (popoverOpen=${!!stillOpen}, expected ${effectiveRes}, ${clampedDur}s)`);
      } catch (e) {
        console.warn(`[VidsClient] ensureSettings attempt ${attempt}/3 failed: ${e.message}`);
        await this.pressKey('Escape', 'Escape', 27).catch(() => {});
        await sleep(800);
      }
    }
    throw new Error(`Failed to configure Google Vids Omni settings (${targetResolution}, ${targetDuration}s)`);
  }

  async clearPromptAndIngredients() {
    await this.ensureEditorReady();
    await this.ensureCreateTabSelected();

    // Ensure settings popover is closed so it never intercepts clicks on the prompt box
    const sBtn = await this.readSettingsButton();
    if (await this.isPopoverOpen(sBtn)) {
      await this.pressKey('Escape', 'Escape', 27);
      await sleep(400);
    }

    // Remove any attached @Avatar or media ingredients from previous prompts
    const removeBtns = await this.queryAll('.collapsiblePromptBoxContainerWithTabs button.removeInputButtonButton');
    for (const btn of removeBtns) {
      if (btn.box && btn.box.w > 5) {
        console.log(`[VidsClient] Removing leftover ingredient attachment at (${btn.box.x}, ${btn.box.y})...`);
        await this.click(btn.box.x, btn.box.y);
        await sleep(350);
      }
    }

    // Try clicking the native "清除" / "Clear" button if present
    const allButtons = await this.queryAll('button');
    for (const b of allButtons) {
      if (!b.box || b.box.w < 5) continue;
      const bText = (await this.getText(b.nodeId)).trim().toLowerCase();
      if (bText === '清除' || bText === 'clear') {
        console.log(`[VidsClient] Clicking native clear button at (${b.box.x}, ${b.box.y})...`);
        await this.click(b.box.x, b.box.y);
        await sleep(400);
        break;
      }
    }

    const editor = await this.queryOne('.promptTextAreaPromptRichTextInputInternal');
    if (!editor || !editor.box) {
      throw new Error('Prompt editor (.promptTextAreaPromptRichTextInputInternal) not found or not visible');
    }

    await this.send('DOM.focus', { nodeId: editor.nodeId }).catch(() => {});
    await this.click(editor.box.x, editor.box.y);
    await sleep(150);
    await this.pressKey('a', 'KeyA', 65, 2, ['selectAll']);
    await this.pressKey('a', 'KeyA', 65, 4, ['selectAll']);
    await sleep(80);
    await this.pressKey('Backspace', 'Backspace', 8);
    await sleep(150);
    // Second Backspace removes any inline <prompt-chip-wrapper> if present
    await this.pressKey('Backspace', 'Backspace', 8);
    await sleep(200);
  }

  async insertPrompt(promptText) {
    await this.ensureCreateTabSelected();
    const editor = await this.queryOne('.promptTextAreaPromptRichTextInputInternal');
    if (!editor || !editor.box) {
      throw new Error('Prompt editor (.promptTextAreaPromptRichTextInputInternal) not visible');
    }
    await this.send('DOM.focus', { nodeId: editor.nodeId }).catch(() => {});
    await this.click(editor.box.x, editor.box.y);
    await sleep(250);

    const cleanPrompt = String(promptText || '').replace(/\s+/g, ' ').trim();
    const chunkSize = 80;
    for (let i = 0; i < cleanPrompt.length; i += chunkSize) {
      const chunk = cleanPrompt.slice(i, i + chunkSize);
      await this.send('Input.insertText', { text: chunk });
      await sleep(35 + Math.random() * 25);
    }
    await sleep(1000);
  }

  async promptLanded(promptText) {
    const editor = await this.queryOne('.promptTextAreaPromptRichTextInputInternal');
    if (!editor) return false;
    const text = await this.getText(editor.nodeId);
    const norm = (t) => String(t || '').replace(/[\u2013\u2014]/g, '-').replace(/\s+/g, ' ').trim();
    const actual = norm(text);
    const expected = norm(promptText);
    if (!expected) return false;
    const head = expected.slice(0, Math.min(45, expected.length));
    const tail = expected.slice(-Math.min(35, expected.length));
    return actual.includes(head) && actual.includes(tail);
  }

  async getDomVideoUrls() {
    const urls = new Set();
    try {
      // First priority: sidebar AI generated video thumbnail cards (<video class="...Successfulvideogenerationthumbnail...">)
      const thumbVideos = await this.queryAll('video[class*="Successfulvideogenerationthumbnail"]', true);
      for (const v of thumbVideos) {
        const attrs = await this.getAttrMap(v.nodeId);
        if (attrs.src && isGeneratedVideoUrl(attrs.src)) {
          urls.add(attrs.src);
        }
      }
      const videos = await this.queryAll('video', true);
      for (const v of videos) {
        const attrs = await this.getAttrMap(v.nodeId);
        if (attrs.src && isGeneratedVideoUrl(attrs.src)) {
          urls.add(attrs.src);
        }
      }
    } catch (e) {}
    for (const u of this.networkVideoUrls) {
      if (isGeneratedVideoUrl(u)) urls.add(u);
    }
    return Array.from(urls);
  }

  async countSuccessCards() {
    const cards = await this.queryAll('video[class*="Successfulvideogenerationthumbnail"], [class*="Successfulvideogenerationthumbnail"]');
    return cards.filter(c => c.box && c.box.w > 20 && c.box.h > 20).length;
  }

  async isGeneratingInProgress() {
    // During generation, a cancel button or progress indicator is visible inside the sidebar
    const sidebar = await this.queryOne('.appsDocsAiGenerativeaiVideoUiSidebarWizVideogensidebarWideSideSheet');
    if (!sidebar) return false;
    const html = await this.send('DOM.getOuterHTML', { nodeId: sidebar.nodeId }).catch(() => null);
    const raw = (html && html.outerHTML) || '';
    return raw.includes('取消') || raw.includes('Cancel') || /\b\d{1,2}%\b/.test( stripHtml(raw) );
  }

  async errorCounts() {
    return {};
  }

  async checkErrors(baseline = {}) {
    try {
      const alertNodes = await this.queryAll('[role="alert"], .docs-butterbar-container');
      const queries = [
        '无法生成',
        '达到上限',
        '配额',
        '出了点问题',
        'violate',
        'unusual activity',
        'quota',
        "can't generate",
      ];
      for (const node of alertNodes) {
        if (!node.box || node.box.w < 30 || node.box.h < 15) continue;
        const text = (await this.getText(node.nodeId)).toLowerCase();
        for (const q of queries) {
          if (text.includes(q.toLowerCase())) {
            return `Detected error/quota notice "${q}" in Google Vids: "${text.slice(0, 100)}"`;
          }
        }
      }
    } catch (e) {}
    return null;
  }

  async startGeneration() {
    await this.ensureCreateTabSelected();
    const btns = await this.queryAll('button.collapsiblePromptBoxGenerateButton');
    const genBtn = btns.find(b => b.box && b.box.w > 10 && b.box.h > 10);
    if (!genBtn || !genBtn.box) {
      throw new Error('Generate button (button.collapsiblePromptBoxGenerateButton) not found or not visible');
    }
    const attrs = await this.getAttrMap(genBtn.nodeId);
    if (attrs.disabled !== undefined || attrs['aria-disabled'] === 'true') {
      throw new Error('Generate button is disabled (check prompt or account quota)');
    }
    console.log(`[VidsClient] Clicking Generate button at (${genBtn.box.x}, ${genBtn.box.y})...`);
    await this.click(genBtn.box.x, genBtn.box.y);
  }

  async triggerVideoMountOnLatestCard() {
    // Hover over the newest generated video thumbnail card to ensure its <video src> is populated
    const thumbCards = await this.queryAll('[class*="Successfulvideogenerationthumbnail"]');
    const visibleCards = thumbCards.filter(b => b.box && b.box.w > 40 && b.box.h > 40);
    if (visibleCards.length > 0) {
      const card = visibleCards[0];
      await this.smoothMove(card.box.x, card.box.y);
      await sleep(1000);
    }
  }

  async downloadViaCdpStream(url, destPath) {
    const tree = await this.send('Page.getFrameTree');
    const frameId = tree.frameTree.frame.id;
    const res = await this.send('Network.loadNetworkResource', {
      frameId,
      url,
      options: { disableCache: false, includeCredentials: true },
    }, 120000);

    const resource = res && res.resource;
    if (!resource || !resource.success || !resource.stream) {
      throw new Error(`Network.loadNetworkResource failed (httpStatusCode=${resource ? resource.httpStatusCode : 'n/a'}, netErrorName=${resource ? resource.netErrorName : 'n/a'})`);
    }

    const handle = resource.stream;
    const tmpPath = `${destPath}.part`;
    const fd = fs.openSync(tmpPath, 'w');
    let totalBytes = 0;
    try {
      while (true) {
        const chunk = await this.send('IO.read', { handle, size: 1024 * 1024 }, 60000);
        if (chunk.data) {
          const buf = chunk.base64Encoded
            ? Buffer.from(chunk.data, 'base64')
            : Buffer.from(chunk.data, 'utf8');
          fs.writeSync(fd, buf);
          totalBytes += buf.length;
        }
        if (chunk.eof) break;
      }
    } finally {
      try { fs.closeSync(fd); } catch (e) {}
      await this.send('IO.close', { handle }).catch(() => {});
    }

    if (totalBytes < 30000) {
      try { fs.unlinkSync(tmpPath); } catch (e) {}
      throw new Error(`Downloaded stream too small (${totalBytes} bytes)`);
    }
    fs.renameSync(tmpPath, destPath);
    return totalBytes;
  }

  close() {
    if (this.ws) {
      try { this.ws.close(); } catch (e) {}
    }
  }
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

async function ensureVidsEditorTarget(port) {
  const debugUrl = `http://127.0.0.1:${port}/json`;
  const targetsRes = await fetch(debugUrl);
  let targets = await targetsRes.json();

  // 1. Prefer an already open Google Vids document editor tab
  let editorTarget = targets.find(t => t.type === 'page' && t.url && t.url.includes('docs.google.com/videos/d/'));
  if (editorTarget) return editorTarget;

  // 2. Check if a Google Vids home screen tab is open
  let homeTarget = targets.find(t => t.type === 'page' && t.url && t.url.includes('docs.google.com/videos'));
  if (!homeTarget) {
    // Open a new window/tab to Google Vids home screen via browser target
    console.log(`[VidsDriver] No Google Vids tab found on port ${port}; opening https://docs.google.com/videos/u/0/ ...`);
    const verRes = await fetch(`http://127.0.0.1:${port}/json/version`);
    const ver = await verRes.json();
    const browserClient = new VidsClient(ver.webSocketDebuggerUrl, true);
    await browserClient.connect();
    try {
      await browserClient.send('Target.createTarget', {
        url: 'https://docs.google.com/videos/u/0/',
        newWindow: false,
        background: true,
      });
    } finally {
      browserClient.close();
    }
    await sleep(5000);
    targets = await (await fetch(debugUrl)).json();
    editorTarget = targets.find(t => t.type === 'page' && t.url && t.url.includes('docs.google.com/videos/d/'));
    if (editorTarget) return editorTarget;
    homeTarget = targets.find(t => t.type === 'page' && t.url && t.url.includes('docs.google.com/videos'));
  }

  if (!homeTarget) {
    throw new Error(`Could not open or locate Google Vids tab on port ${port}`);
  }

  // Click the "空白视频" (Blank Video) card on the Vids home screen
  console.log(`[VidsDriver] Creating blank Vids project from home tab (${homeTarget.url})...`);
  const tempClient = new VidsClient(homeTarget.webSocketDebuggerUrl);
  await tempClient.connect();
  try {
    let clickedCreate = false;
    for (let waitAttempt = 0; waitAttempt < 10; waitAttempt++) {
      const blankCard = await tempClient.queryOne(
        '.docs-homescreen-templates-templateview-preview, [data-action-url*="home_blank_vid"], [data-action-url*="create"]'
      );
      if (blankCard && blankCard.box && blankCard.box.w > 10 && blankCard.box.h > 10) {
        await tempClient.click(blankCard.box.x, blankCard.box.y);
        clickedCreate = true;
        break;
      }
      await sleep(1000);
    }
    if (!clickedCreate) {
      await tempClient.send('Page.navigate', {
        url: 'https://docs.google.com/videos/u/0/create?usp=home_blank_vid&gs_dl=blank-vid',
      }).catch(() => {});
    }
  } finally {
    tempClient.close();
  }

  for (let i = 0; i < 15; i++) {
    await sleep(1000);
    targets = await (await fetch(debugUrl)).json();
    editorTarget = targets.find(t => t.type === 'page' && t.url && t.url.includes('docs.google.com/videos/d/'));
    if (editorTarget) return editorTarget;
  }

  throw new Error(`Failed to transition from Google Vids home screen to editor on port ${port}`);
}

async function runClipGeneration(client, clipNumber, promptText, clipsDir, knownUrls, clipDuration = 8, targetResolution = '1080p', targetAspectRatio = '16:9') {
  const destPath = path.join(clipsDir, `clip${clipNumber}.mp4`);
  const clampedDur = Math.max(3, Math.min(10, Math.ceil((Number(clipDuration) || 8) - 0.05)));

  if (fs.existsSync(destPath)) {
    const check = verifyVideoFile(destPath, clampedDur);
    if (check.valid) {
      console.log(`[Clip ${clipNumber}] Already exists and verified (${check.duration}s). Skipping generation.`);
      return destPath;
    }
    console.log(`[Clip ${clipNumber}] Existing file invalid (${check.reason || 'corrupt'}). Re-generating...`);
  }

  console.log(`\n======================================================`);
  console.log(`[Clip ${clipNumber}] Google Vids Omni Generation (Target Duration: ${clampedDur}s, Resolution: ${targetResolution}, Aspect: ${targetAspectRatio})`);
  console.log(`[Clip ${clipNumber}] Prompt length: ${promptText.length} characters`);

  console.log(`[Clip ${clipNumber}] Clearing prompt box and any old attachments...`);
  await client.clearPromptAndIngredients();

  await client.ensureSettings(clampedDur, targetResolution, targetAspectRatio);

  console.log(`[Clip ${clipNumber}] Entering prompt...`);
  await client.insertPrompt(promptText);

  const tmpDir = '/tmp/video_studio';
  if (!fs.existsSync(tmpDir)) fs.mkdirSync(tmpDir, { recursive: true });
  await client.screenshot(`${tmpDir}/vids_clip${clipNumber}_prompt_ready.png`);

  if (!(await client.promptLanded(promptText))) {
    console.warn(`[Clip ${clipNumber}] Prompt did not land on first try; re-focusing and re-trying insert...`);
    await sleep(600);
    await client.insertPrompt(promptText);
  }

  if (!(await client.promptLanded(promptText))) {
    await client.screenshot(`${tmpDir}/vids_clip${clipNumber}_prompt_missing.png`);
    throw new Error(`[Clip ${clipNumber}] Prompt text did not land in Google Vids editor; refusing to generate.`);
  }

  const preUrls = await client.getDomVideoUrls();
  for (const u of preUrls) knownUrls.add(u);
  const preSuccessCards = await client.countSuccessCards();
  const errorBaseline = await client.errorCounts();

  console.log(`[Clip ${clipNumber}] Pre-submit baseline: knownUrls=${knownUrls.size}, successCards=${preSuccessCards}`);
  await client.startGeneration();

  const startTime = Date.now();
  const timeoutMs = 360000;
  let newUrl = null;
  let triggeredMount = false;
  let triggeredInsert = false;

  await sleep(6000);

  while (Date.now() - startTime < timeoutMs) {
    await sleep(3500);
    const elapsed = Math.round((Date.now() - startTime) / 1000);

    const err = await client.checkErrors(errorBaseline);
    if (err) {
      await client.screenshot(`${tmpDir}/vids_clip${clipNumber}_error.png`);
      throw new Error(`[Clip ${clipNumber}] ${err}`);
    }

    const currentUrls = await client.getDomVideoUrls();
    const candidate = currentUrls.find(u => !knownUrls.has(u) && isGeneratedVideoUrl(u));
    if (candidate) {
      console.log(`\n[Clip ${clipNumber}] Detected generated video stream URL in ${elapsed}s!`);
      newUrl = candidate;
      knownUrls.add(candidate);
      break;
    }

    const curCards = await client.countSuccessCards();
    const stillGenerating = await client.isGeneratingInProgress();

    if ((curCards > preSuccessCards || (!stillGenerating && elapsed > 20 && curCards > 0)) && !triggeredMount) {
      triggeredMount = true;
      console.log(`\n[Clip ${clipNumber}] Generation card ready (${elapsed}s); mounting video stream...`);
      await client.triggerVideoMountOnLatestCard();
      const afterMountUrls = await client.getDomVideoUrls();
      const mountedCandidate = afterMountUrls.find(u => !knownUrls.has(u) && isGeneratedVideoUrl(u));
      if (mountedCandidate) {
        newUrl = mountedCandidate;
        knownUrls.add(mountedCandidate);
        break;
      }
    } else {
      process.stdout.write(`\r[Clip ${clipNumber}] Rendering on Google Vids Omni... (${elapsed}s elapsed, generating=${stillGenerating})`);
    }
  }

  if (!newUrl) {
    await client.screenshot(`${tmpDir}/vids_clip${clipNumber}_timeout.png`);
    throw new Error(`[Clip ${clipNumber}] Timed out waiting for Google Vids Omni stream URL after ${Math.round(timeoutMs / 1000)}s`);
  }

  if (!fs.existsSync(clipsDir)) {
    fs.mkdirSync(clipsDir, { recursive: true });
  }

  console.log(`[Clip ${clipNumber}] Streaming video via native CDP Network.loadNetworkResource -> ${destPath}...`);
  const bytes = await client.downloadViaCdpStream(newUrl, destPath);
  console.log(`[Clip ${clipNumber}] Downloaded ${(bytes / (1024 * 1024)).toFixed(2)} MB`);

  const check = verifyVideoFile(destPath, clampedDur);
  if (!check.valid) {
    try { fs.unlinkSync(destPath); } catch (e) {}
    throw new Error(`[Clip ${clipNumber}] Downloaded file failed validation: ${check.reason || 'invalid format'}`);
  }
  console.log(`[Clip ${clipNumber}] Stream verified (${check.duration}s):\n${check.probe}`);

  const outDir = path.join(path.dirname(clipsDir), 'out');
  if (!fs.existsSync(outDir)) fs.mkdirSync(outDir, { recursive: true });
  const thumbPath = path.join(outDir, `clip${clipNumber}_thumb.png`);
  try {
    execFileSync('ffmpeg', ['-y', '-ss', '00:00:02', '-i', destPath, '-frames:v', '1', thumbPath], { stdio: 'ignore' });
    console.log(`[Clip ${clipNumber}] Thumbnail captured: ${thumbPath}`);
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
    console.error('Usage: node vids_driver.js --plan <path-to-manifest.json> [--clips 1,2,3] --port <discovered_cdp_port> [--resolution 1080p|720p] [--no-wait]');
    process.exit(1);
  }

  const planData = JSON.parse(fs.readFileSync(planFile, 'utf-8'));
  const projectDir = path.dirname(path.resolve(planFile));
  const clipsDir = path.join(projectDir, 'clips');
  await acquireFlowLock(path.relative(path.join(__dirname, '..'), projectDir) || projectDir, waitForLock);

  const targetResolution = cliResolution || '1080p';
  const resArr = Array.isArray(planData.resolution) ? planData.resolution : [1920, 1080];
  const targetAspectRatio = planData.aspect_ratio || ((resArr.length === 2 && Number(resArr[0]) < Number(resArr[1])) ? '9:16' : '16:9');

  console.log(`[VidsDriver] Connecting to Google Vids on CDP port ${port} (Resolution: ${targetResolution}, Aspect: ${targetAspectRatio})...`);
  const vidsTarget = await ensureVidsEditorTarget(port);
  console.log(`[VidsDriver] Attached to Vids target: ${vidsTarget.title} (${vidsTarget.url})`);

  const client = new VidsClient(vidsTarget.webSocketDebuggerUrl);
  await client.connect();

  const initialUrls = await client.getDomVideoUrls();
  const knownUrls = new Set(initialUrls);
  console.log(`[VidsDriver] Initial existing video URLs: ${knownUrls.size}`);

  const allClips = planData.clips || [];
  const selectedClips = clipsToRun && clipsToRun.length > 0
    ? allClips.filter(c => clipsToRun.includes(c.id || c.clip))
    : allClips;

  if (selectedClips.length === 0) {
    console.log('[VidsDriver] No clips selected to generate.');
    client.close();
    return;
  }

  console.log(`[VidsDriver] Preparing to generate ${selectedClips.length} clip(s) via Google Vids Omni...`);

  try {
    for (const clip of selectedClips) {
      const cId = clip.id || clip.clip;
      const cPrompt = clip.prompt || clip.visual_prompt;
      const cDur = clip.duration_sec || clip.duration || 8;
      await runClipGeneration(client, cId, cPrompt, clipsDir, knownUrls, cDur, targetResolution, targetAspectRatio);
      console.log(`[VidsDriver] Cooling down 4 seconds before next clip...`);
      await sleep(4000);
    }
  } finally {
    client.close();
  }

  console.log('\n[VidsDriver] All requested clips completed successfully!');
}

module.exports = { VidsClient };

if (require.main === module) {
  main().catch(err => {
    console.error('[VidsDriver] Fatal execution error:', err.message || err);
    process.exit(1);
  });
}
