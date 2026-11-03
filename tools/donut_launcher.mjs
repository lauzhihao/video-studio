#!/usr/bin/env node
/**
 * Donut Browser Profile Launcher (Unlimited Profiles Bypass)
 * 
 * Bypasses Donut's 4-profile limit by routing the slot directory
 * to a custom path via `--wayfern-instance-slot-dir`.
 *
 * Usage:
 *   node tools/donut_launcher.mjs --list
 *   node tools/donut_launcher.mjs "<profile name>"
 *   node tools/donut_launcher.mjs <profile_id_or_name> [--port 59001]
 */

import fs from 'node:fs';
import path from 'node:path';
import { spawn, execSync, exec } from 'node:child_process';
import net from 'node:net';

let recordSpawnedPid = async () => {};
let isSpawnedByMe = async () => true;
let removeSpawnedPid = async () => {};
try {
  const rq = await import('./redis_queue.mjs');
  recordSpawnedPid = rq.recordSpawnedPid || recordSpawnedPid;
  isSpawnedByMe = rq.isSpawnedByMe || isSpawnedByMe;
  removeSpawnedPid = rq.removeSpawnedPid || removeSpawnedPid;
} catch (e) {}

const HOME = (process.env.HOME && fs.existsSync(path.join(process.env.HOME, 'Library/Application Support/DonutBrowser/profiles')))
  ? process.env.HOME
  : ((process.env.USER && fs.existsSync(path.join('/Users', process.env.USER, 'Library/Application Support/DonutBrowser/profiles')))
      ? path.join('/Users', process.env.USER)
      : (process.env.HOME || ''));
const PROFILES_DIR = path.join(HOME, 'Library/Application Support/DonutBrowser/profiles');
const EXTENSIONS_DIR = path.join(HOME, 'Library/Application Support/DonutBrowser/extensions/unpacked');
const BINARY_PATH = path.join(
  HOME,
  'Library/Application Support/DonutBrowser/binaries/wayfern/155.0.8059.79/Wayfern.app/Contents/MacOS/Wayfern'
);
const ENTITLEMENTS_DIR = path.join(HOME, 'Library/Caches/DonutBrowser/wayfern-entitlements');

async function isPortAvailable(port) {
  return new Promise((resolve) => {
    const server = net.createServer();
    server.once('error', () => resolve(false));
    server.once('listening', () => {
      server.close();
      resolve(true);
    });
    server.listen(port, '127.0.0.1');
  });
}

async function findAvailablePort(startPort = 59001) {
  let port = startPort;
  while (!(await isPortAvailable(port))) {
    port++;
  }
  return port;
}

export function getSecondaryScreenBounds() {
  try {
    const out = execSync(`osascript -l JavaScript -e '
      ObjC.import("AppKit");
      var screens = $.NSScreen.screens;
      if (screens.count > 1) {
        var f = screens.js[1].frame;
        JSON.stringify({ x: f.origin.x, y: f.origin.y, w: f.size.width, h: f.size.height });
      } else {
        JSON.stringify(null);
      }
    '`, { encoding: 'utf8' }).trim();
    const data = JSON.parse(out);
    if (data) {
      return {
        x: Math.round(data.x + 40),
        y: Math.round(Math.max(0, data.y) + 40),
        width: 1280,
        height: 950
      };
    }
  } catch (e) {}
  return { x: 2600, y: 200, width: 1280, height: 950 };
}

export function getLiveProfilePorts() {
  try {
    const out = execSync('ps -axww -o pid,command', { encoding: 'utf8' });
    const map = {};
    for (const line of out.split('\n')) {
      if (!line.includes('Wayfern.app/Contents/MacOS/Wayfern')) continue;
      const portM = line.match(/--remote-debugging-port=(\d+)/);
      const userDirM = line.match(/--user-data-dir=.*\/profiles\/([0-9a-fA-F-]{36})\/profile/);
      if (portM && userDirM) {
        map[userDirM[1]] = parseInt(portM[1], 10);
      }
    }
    return map;
  } catch (e) {
    return {};
  }
}

export function preserveFrontmostFocus() {
  try {
    const frontName = execSync(
      `osascript -l JavaScript -e 'ObjC.import("AppKit"); $.NSWorkspace.sharedWorkspace.frontmostApplication.localizedName.js'`,
      { encoding: 'utf8', stdio: ['pipe', 'pipe', 'ignore'] }
    ).trim();

    const hideWayfern = () => {
      try {
        execSync(
          `osascript -e 'tell application "System Events" to set visible of (every process whose name is "Wayfern") to false'`,
          { stdio: 'ignore' }
        );
        if (frontName && !frontName.toLowerCase().includes('wayfern')) {
          execSync(`osascript -e 'tell application "${frontName}" to activate'`, { stdio: 'ignore' });
        }
      } catch (e) {}
    };

    hideWayfern();
    let active = true;
    const interval = setInterval(() => {
      if (!active) return;
      hideWayfern();
    }, 200);

    return () => {
      active = false;
      clearInterval(interval);
      hideWayfern();
    };
  } catch (e) {
    return () => {};
  }
}

import { fileURLToPath } from 'node:url';

export function listProfiles() {
  if (!fs.existsSync(PROFILES_DIR)) {
    console.error(`Profiles directory not found: ${PROFILES_DIR}`);
    return [];
  }

  const entries = fs.readdirSync(PROFILES_DIR, { withFileTypes: true });
  const profiles = [];

  for (const entry of entries) {
    if (entry.isDirectory()) {
      const metaPath = path.join(PROFILES_DIR, entry.name, 'metadata.json');
      if (fs.existsSync(metaPath)) {
        try {
          const meta = JSON.parse(fs.readFileSync(metaPath, 'utf8'));
          profiles.push({
            id: meta.id || entry.name,
            name: meta.name || 'Unnamed',
            tags: meta.tags || [],
            proxy_id: meta.proxy_id,
            window_color: meta.window_color,
            last_launch: meta.last_launch,
            extension_group_id: meta.extension_group_id,
            extension_ids: meta.extension_ids || []
          });
        } catch (e) {
          // Ignore invalid json
        }
      }
    }
  }

  return profiles;
}

export function resolveProfileProxy(profile) {
  if (!profile.proxy_id) return null;
  const proxyFilePath = path.join(HOME, 'Library/Application Support/DonutBrowser/proxies', `${profile.proxy_id}.json`);
  if (!fs.existsSync(proxyFilePath)) return null;
  try {
    const data = JSON.parse(fs.readFileSync(proxyFilePath, 'utf8'));
    const ps = data.proxy_settings;
    if (!ps) return null;
    return {
      name: data.name,
      type: ps.proxy_type, // 'http', 'socks5'
      host: ps.host,
      port: ps.port,
      username: ps.username,
      password: ps.password
    };
  } catch (e) {
    return null;
  }
}

export function resolveProfileExtensions(profile) {
  const DONUT_ROOT = path.join(HOME, 'Library/Application Support/DonutBrowser');
  const EXTENSIONS_DIR = path.join(DONUT_ROOT, 'extensions');
  const GROUPS_FILE = path.join(DONUT_ROOT, 'data/extension_groups.json');
  const UNPACKED_CACHE = path.join(EXTENSIONS_DIR, 'unpacked_cache');

  const extensionIds = new Set();
  if (Array.isArray(profile.extension_ids)) {
    profile.extension_ids.forEach((id) => extensionIds.add(id));
  }
  if (profile.extension_group_id && fs.existsSync(GROUPS_FILE)) {
    try {
      const groupsData = JSON.parse(fs.readFileSync(GROUPS_FILE, 'utf8'));
      const group = (groupsData.groups || []).find((g) => g.id === profile.extension_group_id);
      if (group && Array.isArray(group.extension_ids)) {
        group.extension_ids.forEach((id) => extensionIds.add(id));
      }
    } catch (e) {}
  }

  const paths = [];
  for (const extId of extensionIds) {
    const extMetaPath = path.join(EXTENSIONS_DIR, extId, 'metadata.json');
    if (!fs.existsSync(extMetaPath)) continue;
    try {
      const meta = JSON.parse(fs.readFileSync(extMetaPath, 'utf8'));
      let extPath = null;
      if (meta.source_kind === 'unpacked' && meta.linked_path && fs.existsSync(meta.linked_path)) {
        extPath = meta.linked_path;
      } else if (meta.source_kind === 'archive') {
        const cacheTree = path.join(UNPACKED_CACHE, extId, 'tree');
        if (fs.existsSync(cacheTree)) {
          extPath = cacheTree;
        }
      }
      if (extPath) {
        paths.push(extPath);
      }
    } catch (e) {}
  }
  return paths;
}

export async function launchProfile(target, requestedPort = null, options = {}) {
  const { withExtensions = false, background = true } = typeof options === 'boolean' ? { withExtensions: options } : options;
  const profiles = listProfiles();
  const profile = profiles.find(
    (p) => p.id === target || p.name.toLowerCase() === target.toLowerCase()
  );

  if (!profile) {
    console.error(`[Error] Profile "${target}" not found! Available profiles:`);
    for (const p of profiles) {
      console.log(`  - ${p.name} (${p.id})`);
    }
    process.exit(1);
  }

  const profileDir = path.join(PROFILES_DIR, profile.id);
  const userDataDir = path.join(profileDir, 'profile');
  const slotDir = `/tmp/wayfern-custom-slots/${profile.id}`;

  if (!fs.existsSync(slotDir)) {
    fs.mkdirSync(slotDir, { recursive: true });
  }

  const port = requestedPort || (await findAvailablePort(59001));

  const args = [
    `--remote-debugging-port=${port}`,
    '--remote-debugging-address=127.0.0.1',
    `--user-data-dir=${userDataDir}`,
    `--wayfern-instance-slot-dir=${slotDir}`,
    '--no-first-run',
    '--no-default-browser-check',
    '--disable-background-mode',
    '--disable-component-update',
    '--crash-server-url=',
    '--disable-updater',
    '--hide-crash-restore-bubble',
    '--enable-logging=stderr',
    '--log-level=0',
    '--disable-infobars',
    '--disable-features=DialMediaRouteProvider,DnsOverHttps,AsyncDns,Prefetch,PrefetchProxy,SpeculationRulesPrefetchFuture,NoStatePrefetch',
    '--use-mock-keychain',
    '--password-store=basic',
    `--wayfern-profile-label=${profile.name}`,
    `--wayfern-profile-color=${(profile.window_color || '#adebad').replace('#', '')}`,
    '--dns-prefetch-disable',
    '--restore-last-session',
    '--wayfern-webrtc-mode=auto',
    `--wayfern-entitlement-cache-dir=${ENTITLEMENTS_DIR}`
  ];

  const isHeadless = options.mode === 'headless';
  let stopFocusGuard = () => {};

  if (isHeadless) {
    args.push(
      '--headless=new',
      '--window-size=1280,800'
    );
    console.log('[Launch] Mode: True headless execution (--headless=new, zero windows).');
  } else if (background) {
    stopFocusGuard = preserveFrontmostFocus();
    args.push(
      '--no-focus-on-init',
      '--silent-launch',
      '--window-position=0,0',
      '--window-size=1280,800'
    );
    console.log('[Launch] Mode: Background execution with native macOS window-hide & focus guard.');
  } else {
    console.log('[Launch] Mode: Visible foreground execution.');
  }

  const identityFile = path.join(userDataDir, 'wayfern-identity.json');
  if (fs.existsSync(identityFile)) {
    args.push(`--wayfern-identity-file=${identityFile}`);
  }

  const personaFile = path.join(userDataDir, 'wayfern-persona.json');
  if (fs.existsSync(personaFile)) {
    args.push(`--wayfern-profile-persona=${personaFile}`);
  }

  // Proxy resolution
  let proxyServer = options.proxy || null;
  let proxyWorkerChild = null;

  if (!proxyServer) {
    const pConfig = resolveProfileProxy(profile);
    if (pConfig) {
      if (pConfig.username && pConfig.password) {
        // Authenticated proxy - spawn donut-proxy local worker
        const localPort = await findAvailablePort(10920);
        const env = {
          ...process.env,
          DONUT_PROXY_USERNAME: pConfig.username,
          DONUT_PROXY_PASSWORD: pConfig.password
        };
        const workerArgs = [
          'proxy', 'start',
          '--host', pConfig.host,
          '--proxy-port', String(pConfig.port),
          '--type', pConfig.type,
          '-p', String(localPort)
        ];
        proxyWorkerChild = spawn('/Applications/Donut.app/Contents/MacOS/donut-proxy', workerArgs, {
          env,
          detached: true,
          stdio: 'ignore'
        });
        proxyWorkerChild.unref();
        await recordSpawnedPid(proxyWorkerChild.pid).catch(() => {});
        await new Promise(r => setTimeout(r, 600));
        proxyServer = `http://127.0.0.1:${localPort}`;
        console.log(`[Launch] Started local proxy worker for ${pConfig.name} on ${proxyServer} (PID ${proxyWorkerChild.pid})`);
      } else {
        const protocol = pConfig.type === 'socks5' ? 'socks5' : 'http';
        const host = pConfig.host === 'localhost' ? '127.0.0.1' : pConfig.host;
        proxyServer = `${protocol}://${host}:${pConfig.port}`;
        console.log(`[Launch] Resolved proxy: ${proxyServer} (${pConfig.name})`);
      }
    }
  }

  if (proxyServer) {
    args.push(`--proxy-server=${proxyServer}`);
  }

  // Extensions
  const explicitExts = Array.isArray(options.extensions) ? options.extensions : [];
  const profileExts = withExtensions ? resolveProfileExtensions(profile) : [];
  const allExts = Array.from(new Set([...explicitExts, ...profileExts]));

  if (allExts.length > 0) {
    args.push(`--load-extension=${allExts.join(',')}`);
    args.push(`--disable-extensions-except=${allExts.join(',')}`);
    console.log(`[Launch] Loaded ${allExts.length} extensions:`);
    allExts.forEach((p) => console.log(`  - ${path.basename(p)} (${p})`));
  } else {
    args.push('--disable-extensions');
    console.log(`[Launch] Clean lightweight mode: extensions disabled.`);
  }

  console.log(`[Launch] Starting profile: "${profile.name}" (${profile.id})`);
  console.log(`[Launch] Port: ${port}`);
  console.log(`[Launch] Slot Dir: ${slotDir}`);

  const child = spawn(BINARY_PATH, args, {
    detached: true,
    stdio: 'ignore'
  });

  child.unref();

  setTimeout(() => {
    try { stopFocusGuard(); } catch (e) {}
  }, 5000);

  await recordSpawnedPid(child.pid).catch(() => {});
  console.log(`[Launch] Spawned PID: ${child.pid} (Registered in tutti:my_spawned_pids)`);
  console.log(`[Launch] Waiting for DevTools on 127.0.0.1:${port}...`);

  // Poll for port readiness
  let ready = false;
  for (let i = 0; i < 20; i++) {
    await new Promise((r) => setTimeout(r, 500));
    try {
      const res = await fetch(`http://127.0.0.1:${port}/json/version`);
      if (res.ok) {
        ready = true;
        const data = await res.json();
        console.log(`[Success] Browser is running! Browser: ${data.Browser}`);
        console.log(`[Success] WebDebuggerURL: ${data.webSocketDebuggerUrl}`);
        break;
      }
    } catch (e) {
      // not yet ready
    }
  }

  if (!ready) {
    console.warn(`[Warning] Could not connect to http://127.0.0.1:${port}/json/version within 10s.`);
  } else {
    console.log(`[Success] Profile "${profile.name}" launched successfully.`);
  }

  return {
    child,
    port,
    profile,
    proxyServer,
    proxyWorkerChild,
    ready
  };
}

export async function closeProfile(target) {
  const profiles = listProfiles();
  const profile = profiles.find(
    (p) => p.id === target || p.name.toLowerCase() === target.toLowerCase()
  );
  if (!profile) {
    console.error(`[Error] Profile "${target}" not found.`);
    return false;
  }
  const { execSync } = await import('node:child_process');
  try {
    const stdout = execSync(`ps aux | grep "${profile.id}" | grep -v grep | awk '{print $2}'`, { encoding: 'utf8' });
    const pids = stdout.trim().split(/\s+/).filter(Boolean);
    if (pids.length === 0) {
      console.log(`[Info] Profile "${profile.name}" is not currently running.`);
      return true;
    }
    for (const pidStr of pids) {
      const pid = parseInt(pidStr, 10);
      const isMine = await isSpawnedByMe(pid).catch(() => false);
      if (!isMine) {
        console.log(`[Safety Guard] PID ${pid} (${profile.name}) was NOT launched by this tool (may be used by another agent or Donut GUI). Preserving process!`);
        continue;
      }
      try {
        process.kill(pid, 'SIGTERM');
        await removeSpawnedPid(pid).catch(() => {});
        console.log(`[Success] Closed our spawned PID ${pid} (${profile.name}).`);
      } catch (e) {}
    }
    return true;
  } catch (err) {
    console.error(`[Error] Failed to close profile: ${err.message}`);
    return false;
  }
}

// CLI argument parsing
const isDirectCli = process.argv[1] && fileURLToPath(import.meta.url) === path.resolve(process.argv[1]);
if (isDirectCli) {
  const args = process.argv.slice(2);
  if (args.length === 0 || args.includes('--list') || args.includes('-l')) {
    console.log('Available Donut Browser Profiles:');
    const profiles = listProfiles();
    for (const p of profiles) {
      console.log(`  - [${p.id}] ${p.name} (Tags: ${p.tags.join(', ') || 'none'}, Proxy: ${p.proxy_id || 'Direct'})`);
    }
  } else if (args.includes('--close') || args.includes('-c')) {
    const target = args.find((a) => !a.startsWith('-'));
    if (!target) {
      console.error('Please specify a profile name or UUID to close.');
      process.exit(1);
    }
    closeProfile(target);
  } else {
    const target = args.find((a) => !a.startsWith('-'));
    let port = null;
    const portIdx = args.indexOf('--port');
    if (portIdx !== -1 && args[portIdx + 1]) {
      port = parseInt(args[portIdx + 1], 10);
    }
    const withExtensions = args.includes('--with-extensions');
    const foreground = args.includes('--foreground');
    launchProfile(target, port, { withExtensions, background: !foreground });
  }
}
