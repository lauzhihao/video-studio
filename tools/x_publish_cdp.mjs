#!/usr/bin/env node
// tools/x_publish_cdp.mjs - Automated CDP driver for X Article upload and publishing via Kaitox & Donut profile.
//
// Requires explicit human authorization for this X task. YouTube approval or
// relay acceptance is not X permission. The caller validates the live profile.
// All tabs and input remain in background; no OS/window activation is allowed.
// Protocol & Workflow:
// 1. Connects to the specified CDP port (must belong to the X account configured via X_TARGET_HANDLE).
// 2. Navigates to https://x.com/compose/articles?kaitoxAutoUpload=1&kaitoxDraftId=<draftId>
//    to trigger Kaitox extension auto-upload (with fallback to clicking the draftbox UI).
// 3. Waits for navigation to /compose/articles/edit/<restId>.
// 4. Locates the active "发布" (Publish) button on the top-right of the article editor and clicks it.
// 5. Waits for the "发布文章" confirmation modal and clicks button[aria-label="发布"].
// 6. Confirms publishing completion, captures screenshot evidence, and outputs structured JSON.

import fs from 'node:fs';
import path from 'node:path';

const PAGE_DOMAINS = /^(DOM|Page|Input|Network)\./;
const sleep = ms => new Promise(r => setTimeout(r, ms));
const note = msg => process.stderr.write(`[*] ${msg}\n`);
const warn = msg => process.stderr.write(`[!] ${msg}\n`);

class CDP {
  constructor(url, allowAll = false) {
    this.url = url;
    this.seq = 0;
    this.pending = new Map();
    this.allowAll = allowAll;
  }

  async connect() {
    this.ws = new WebSocket(this.url);
    await new Promise((resolve, reject) => {
      this.ws.onopen = resolve;
      this.ws.onerror = () => reject(new Error('WebSocket connect failed: ' + this.url));
    });
    this.ws.onmessage = e => {
      const m = JSON.parse(e.data);
      if (m.id && this.pending.has(m.id)) {
        const p = this.pending.get(m.id);
        clearTimeout(p.t);
        this.pending.delete(m.id);
        m.error ? p.j(new Error(JSON.stringify(m.error))) : p.r(m.result);
      }
    };
    this.ws.onclose = () => {
      for (const p of this.pending.values()) {
        clearTimeout(p.t);
        p.j(new Error(`WebSocket closed (${p.method})`));
      }
      this.pending.clear();
    };
    return this;
  }

  send(method, params = {}, timeout = 30000) {
    if (method === 'Page.bringToFront' || method === 'Target.activateTarget') {
      throw new Error('Foreground activation is disabled: ' + method);
    }
    if (!this.allowAll && !PAGE_DOMAINS.test(method)) {
      throw new Error('CDP domain not allowed: ' + method);
    }
    const id = ++this.seq;
    return new Promise((resolve, reject) => {
      if (this.ws.readyState !== WebSocket.OPEN) {
        return reject(new Error(`WebSocket not open (${method})`));
      }
      const t = setTimeout(() => {
        this.pending.delete(id);
        reject(new Error(`CDP timeout: ${method}`));
      }, timeout);
      this.pending.set(id, { r: resolve, j: reject, t, method });
      this.ws.send(JSON.stringify({ id, method, params }));
    });
  }

  async nodes(selector) {
    const d = await this.send('DOM.getDocument', { depth: -1, pierce: true });
    return (await this.send('DOM.querySelectorAll', { nodeId: d.root.nodeId, selector })).nodeIds;
  }

  async outerHtml(nodeId) {
    const res = await this.send('DOM.getOuterHTML', { nodeId });
    return res.outerHTML || '';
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

  async getCurrentUrl() {
    const nav = await this.send('Page.getNavigationHistory');
    const cur = nav.entries[nav.currentIndex];
    return cur ? cur.url : '';
  }

  async shot(filePath) {
    const dir = path.dirname(path.resolve(filePath));
    if (!fs.existsSync(dir)) fs.mkdirSync(dir, { recursive: true });
    const res = await this.send('Page.captureScreenshot', { format: 'png' });
    fs.writeFileSync(filePath, Buffer.from(res.data, 'base64'));
  }

  close() {
    if (this.ws) this.ws.close();
  }
}

async function fetchJson(port, urlPath) {
  const res = await fetch(`http://127.0.0.1:${port}${urlPath}`);
  if (!res.ok) throw new Error(`HTTP ${res.status} from ${urlPath}`);
  return res.json();
}

function parseCommandLine() {
  const args = process.argv.slice(2);
  let port = null;
  let draftId = null;
  let outShot = null;
  let timeout = 120;
  let draftOnly = false;

  for (let i = 0; i < args.length; i++) {
    const a = args[i];
    if (a === '--port') port = parseInt(args[++i], 10);
    else if (a.startsWith('--port=')) port = parseInt(a.split('=')[1], 10);
    else if (a === '--draft-id') draftId = args[++i];
    else if (a.startsWith('--draft-id=')) draftId = a.split('=')[1];
    else if (a === '--out-shot') outShot = args[++i];
    else if (a.startsWith('--out-shot=')) outShot = a.split('=')[1];
    else if (a === '--timeout') timeout = parseFloat(args[++i]);
    else if (a.startsWith('--timeout=')) timeout = parseFloat(a.split('=')[1]);
    else if (a === '--draft-only') draftOnly = true;
  }

  if (!Number.isInteger(port) || port <= 0 || port > 65535) throw new Error('--port must be a discovered CDP port (1..65535)');
  if (!draftId) throw new Error('--draft-id is required');
  if (!outShot) throw new Error('--out-shot is required');

  return { port, draftId, outShot, timeout, draftOnly };
}

async function getOrCreatePage(port) {
  const targets = await fetchJson(port, '/json');
  // Look for an existing x.com page
  const xPage = targets.find(t => t.type === 'page' && typeof t.url === 'string' && (/^https:\/\/(?:www\.)?x\.com(?:\/|$)/).test(t.url));
  if (xPage) {
    note(`Reusing existing X page: ${xPage.id} (${xPage.url})`);
    const cdp = new CDP(xPage.webSocketDebuggerUrl);
    await cdp.connect();
    return { cdp, targetId: xPage.id };
  }

  // Otherwise create a target via browser endpoint
  const ver = await fetchJson(port, '/json/version');
  const browserCdp = new CDP(ver.webSocketDebuggerUrl, true);
  await browserCdp.connect();
  const created = await browserCdp.send('Target.createTarget', { url: 'https://x.com/compose/articles', newWindow: false, background: true });
  browserCdp.close();

  const refreshed = await fetchJson(port, '/json');
  const newTarget = refreshed.find(t => t.id === created.targetId);
  if (!newTarget) throw new Error(`Could not find newly created target ${created.targetId}`);

  note(`Created new X page target: ${newTarget.id}`);
  const cdp = new CDP(newTarget.webSocketDebuggerUrl);
  await cdp.connect();
  return { cdp, targetId: newTarget.id };
}

async function main() {
  const { port, draftId, outShot, timeout, draftOnly } = parseCommandLine();
  // Check if relay already knows the restId
  let knownRestId = null;
  try {
    const relayRes = await fetch(`http://127.0.0.1:8765/x-article/drafts/${encodeURIComponent(draftId)}`);
    if (relayRes.ok) {
      const relayData = await relayRes.json();
      if (relayData.status === 'done' && relayData.restId) {
        knownRestId = String(relayData.restId);
        note(`Relay already confirmed draft upload: restId=${knownRestId}`);
      }
    }
  } catch (err) {
    // Non-blocking
  }

  const { cdp } = await getOrCreatePage(port);
  let finalClickAttempted = false;
  let restId = knownRestId;

  try {
    // Enable necessary domains
    await cdp.send('Page.enable');
    await cdp.send('DOM.enable');

    let editUrl = '';
    const initialUrl = await cdp.getCurrentUrl();

    if (knownRestId && initialUrl.includes(`/compose/articles/edit/${knownRestId}`)) {
      note(`Page is already on the target article editor: ${initialUrl}`);
      editUrl = initialUrl;
    } else if (knownRestId) {
      editUrl = `https://x.com/compose/articles/edit/${knownRestId}`;
      note(`Navigating directly to target article editor: ${editUrl}`);
      await cdp.send('Page.navigate', { url: editUrl });
    } else {
      // Step 1: Navigate to trigger AutoUpload
      const targetUrl = `https://x.com/compose/articles?kaitoxAutoUpload=1&kaitoxDraftId=${encodeURIComponent(draftId)}`;
      note(`Navigating to ${targetUrl}`);
      await cdp.send('Page.navigate', { url: targetUrl });

      // Step 2: Poll for redirection to /compose/articles/edit/<restId>
      note('Waiting for draft upload to complete and redirect to article editor...');
      const startTime = Date.now();
      await sleep(2500); // Allow navigation away from any old URL

      while (Date.now() - startTime < timeout * 1000) {
        await sleep(1000);
        const currentUrl = await cdp.getCurrentUrl();
        const m = currentUrl.match(/\/compose\/articles\/edit\/(\d+)/);
        if (m) {
          restId = m[1];
          editUrl = currentUrl;
          note(`Detected article edit page: restId=${restId} url=${editUrl}`);
          break;
        }

        // Fallback check after 8s: if still on /compose/articles, check if we need to open draftbox
        if ((Date.now() - startTime) > 8000 && currentUrl.includes('/compose/articles')) {
          try {
            // Check if auto-upload modal is active
            const autoModal = await cdp.nodes('.kx-auto-card');
            if (autoModal.length === 0) {
              // Check if draftbox button is present and click if not open
              const draftBoxCards = await cdp.nodes('.kx-card');
              if (draftBoxCards.length === 0) {
                const hdrBtns = await cdp.nodes('#kaitox-hdr-btn button');
                if (hdrBtns.length > 0) {
                  note('Auto-upload modal not detected, clicking #kaitox-hdr-btn button to open draftbox');
                  await cdp.click(hdrBtns[0]);
                  await sleep(1500);
                }
              }
              // In draftbox, find the row for this draft and click upload
              const uploadBtns = await cdp.nodes('.kx-btn-primary');
              for (const ub of uploadBtns) {
                const html = await cdp.outerHtml(ub);
                if (html.includes('上传草稿') || html.includes('重试上传')) {
                  note('Clicking upload button in draftbox detail view');
                  await cdp.click(ub);
                  break;
                }
              }
            }
          } catch (err) {
            // Non-blocking fallback attempt
          }
        }
      }
    }

    if (!restId) {
      throw new Error(`Timed out waiting for article editor redirection after ${timeout}s`);
    }

    if (draftOnly) {
      note(`Draft-only mode: waiting for article editor hydration and auto-save (restId=${restId})...`);
      await sleep(6000);
      await cdp.shot(outShot);
      note(`Screenshot saved to ${outShot}`);
      const result = {
        ok: true,
        status: 'draft_created',
        draft_id: draftId,
        rest_id: restId,
        edit_url: editUrl || `https://x.com/compose/articles/edit/${restId}`,
        screenshot: outShot,
        updated_at: new Date().toISOString(),
      };
      process.stdout.write(JSON.stringify(result, null, 2) + '\n');
      return;
    }

    // Step 3: On editor page, wait for "发布" (Publish) button to become active.
    note('Waiting for editor publish button to become active...');
    await cdp.send('DOM.disable').catch(() => {});
    await cdp.send('DOM.enable').catch(() => {});

    let publishBtnNodeId = null;
    const editorWaitStart = Date.now();

    while (Date.now() - editorWaitStart < 90000) {
      await sleep(2000);
      const buttons = await cdp.nodes('button, [role="button"]');
      for (const b of buttons) {
        const html = await cdp.outerHtml(b);
        // Look for the primary "发布" button that is NOT disabled
        if (html.includes('发布') || html.includes('Publish')) {
          if (!html.includes('disabled') && !html.includes('aria-disabled="true"')) {
            // Ensure it's not the side nav tweet button ("发帖") or something else
            if (!html.includes('SideNav_NewTweet_Button') && !html.includes('发帖')) {
              publishBtnNodeId = b;
              break;
            }
          }
        }
      }
      if (publishBtnNodeId) break;
      note(`Publish button not found yet (${buttons.length} buttons on page), waiting...`);
    }

    if (!publishBtnNodeId) {
      throw new Error('Could not find active "发布" button on article editor page');
    }

    note('Clicking top-right "发布" button on article editor...');
    await cdp.click(publishBtnNodeId);

    // Step 4: Wait for the publish confirmation modal
    note('Waiting for publish confirmation modal...');
    let confirmBtnNodeId = null;
    const modalWaitStart = Date.now();

    while (Date.now() - modalWaitStart < 15000) {
      await sleep(800);
      // Look for the confirmation button inside modal
      const modalBtns = await cdp.nodes('button[aria-label="发布"], [role="dialog"] button');
      for (const mb of modalBtns) {
        const html = await cdp.outerHtml(mb);
        if (html.includes('aria-label="发布"') || (html.includes('发布') && !html.includes('disabled'))) {
          confirmBtnNodeId = mb;
          break;
        }
      }
      if (confirmBtnNodeId) break;
    }

    if (!confirmBtnNodeId) {
      throw new Error('Could not find confirmation "发布" button in publish dialog');
    }

    note('Clicking final "发布" button in confirmation dialog...');
    finalClickAttempted = true;
    await cdp.click(confirmBtnNodeId);

    // Success requires a real public status navigation on this same target
    // after the final click. An editor restId alone proves no publication.
    note('Waiting for an observed public status URL...');
    const deadline = Date.now() + timeout * 1000;
    let finalUrl = null;
    while (Date.now() < deadline) {
      const observed = await cdp.getCurrentUrl();
      let parsed;
      try { parsed = new URL(observed); } catch (error) {}
      if (parsed && parsed.protocol === 'https:' && parsed.host.toLowerCase() === 'x.com'
          && new RegExp('^/' + (process.env.X_TARGET_HANDLE || '').replace(/^@/, '') + '/status/[0-9]+/?$', 'i').test(parsed.pathname)) {
        finalUrl = observed;
        break;
      }
      await sleep(1000);
    }
    if (!finalUrl) throw new Error('No actual X status navigation observed after final publish click');
    await cdp.shot(outShot);
    const result = {
      ok: true,
      status: 'published',
      draft_id: draftId,
      rest_id: restId,
      final_url: finalUrl,
      article_url: finalUrl,
      screenshot: outShot,
      published_at: new Date().toISOString(),
    };

    // Output JSON result for caller
    process.stdout.write(JSON.stringify(result, null, 2) + '\n');
  } catch (error) {
    if (!finalClickAttempted) throw error;
    process.stdout.write(JSON.stringify({
      ok: false, status: 'publish_unknown', draft_id: draftId,
      rest_id: restId, error: error.message,
    }, null, 2) + '\n');
    process.exitCode = 2;
  } finally {
    cdp.close();
  }
}

main().catch(err => {
  warn(`Publish failed: ${err.message}`);
  process.exit(1);
});
