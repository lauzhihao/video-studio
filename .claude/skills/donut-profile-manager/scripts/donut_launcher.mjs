#!/usr/bin/env node
/**
 * Donut Browser (Wayfern) Unlimited Profiles Launcher
 * 
 * Bypasses the 4-instance limit in Donut Browser by routing the slot directory
 * to an isolated profile-specific directory via `--wayfern-instance-slot-dir`.
 *
 * Usage:
 *   node donut_launcher.mjs --list
 *   node donut_launcher.mjs "ProfileNameOrUUID"
 *   node donut_launcher.mjs "ProfileNameOrUUID" --port 59001
 *   node donut_launcher.mjs "ProfileNameOrUUID" --proxy "socks5://127.0.0.1:1080"
 */

import fs from 'node:fs';
import path from 'node:path';
import { spawn } from 'node:child_process';
import net from 'node:net';

const HOME = process.env.HOME;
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
            geo_signature: meta.wayfern_config?.geo_proxy_signature || null,
            window_color: meta.window_color,
            last_launch: meta.last_launch
          });
        } catch (e) {
          // ignore corrupted metadata
        }
      }
    }
  }

  return profiles;
}

export async function launchProfile(target, options = {}) {
  const profiles = listProfiles();
  const profile = profiles.find(
    (p) => p.id === target || p.name.toLowerCase() === target.toLowerCase()
  );

  if (!profile) {
    console.error(`[Error] Profile "${target}" not found! Available profiles:`);
    for (const p of profiles) {
      console.log(`  - [${p.id}] ${p.name}`);
    }
    process.exit(1);
  }

  const profileDir = path.join(PROFILES_DIR, profile.id);
  const userDataDir = path.join(profileDir, 'profile');
  const slotDir = `/tmp/wayfern-custom-slots/${profile.id}`;

  if (!fs.existsSync(slotDir)) {
    fs.mkdirSync(slotDir, { recursive: true });
  }

  const port = options.port || (await findAvailablePort(59001));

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
    '--wayfern-entitlement-cache-dir=' + ENTITLEMENTS_DIR
  ];

  // Silent & background mode by default: place window offscreen and never steal focus
  const isSilent = !options.gui && !options.visible;
  if (isSilent) {
    args.push(
      '--no-focus-on-init',
      '--silent-launch',
      '--window-position=-24000,-24000',
      '--window-size=1280,720'
    );
  }

  // Proxy override from CLI or direct
  if (options.proxy) {
    args.push(`--proxy-server=${options.proxy}`);
  }

  const identityFile = path.join(userDataDir, 'wayfern-identity.json');
  if (fs.existsSync(identityFile)) {
    args.push(`--wayfern-identity-file=${identityFile}`);
  }

  const personaFile = path.join(userDataDir, 'wayfern-persona.json');
  if (fs.existsSync(personaFile)) {
    args.push(`--wayfern-profile-persona=${personaFile}`);
  }

  // Extensions unpacked
  const extProfileDir = path.join(EXTENSIONS_DIR, profile.id);
  if (fs.existsSync(extProfileDir)) {
    const extDirs = fs
      .readdirSync(extProfileDir, { withFileTypes: true })
      .filter((d) => d.isDirectory())
      .map((d) => path.join(extProfileDir, d.name));
    if (extDirs.length > 0) {
      args.push(`--load-extension=${extDirs.join(',')}`);
    }
  }

  console.log(`[Launch] Starting profile: "${profile.name}" (${profile.id})`);
  console.log(`[Launch] Port: ${port}`);
  console.log(`[Launch] Slot Dir: ${slotDir}`);

  const child = spawn(BINARY_PATH, args, {
    detached: true,
    stdio: 'ignore'
  });

  child.unref();

  console.log(`[Launch] Spawned PID: ${child.pid}`);
  console.log(`[Launch] Waiting for DevTools on 127.0.0.1:${port}...`);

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
      // connecting...
    }
  }

  if (!ready) {
    console.warn(`[Warning] Could not connect to http://127.0.0.1:${port}/json/version within 10s.`);
  } else {
    console.log(`[Success] Profile "${profile.name}" launched successfully.`);
  }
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
    for (const pid of pids) {
      try {
        process.kill(parseInt(pid, 10), 'SIGTERM');
      } catch (e) {}
    }
    console.log(`[Success] Profile "${profile.name}" (PIDs: ${pids.join(', ')}) closed.`);
    return true;
  } catch (err) {
    console.error(`[Error] Failed to close profile: ${err.message}`);
    return false;
  }
}

// Direct CLI invocation
const isMain = process.argv[1] && path.resolve(process.argv[1]) === path.resolve(new URL(import.meta.url).pathname);
if (isMain) {
  const args = process.argv.slice(2);
  if (args.length === 0 || args.includes('--list') || args.includes('-l')) {
    console.log('Available Donut Browser Profiles:');
    const profiles = listProfiles();
    for (const p of profiles) {
      console.log(`  - [${p.id}] ${p.name} (Tags: ${p.tags.join(', ') || 'none'}, Proxy: ${p.proxy_id ? 'Proxy' : 'Direct'})`);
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
    const options = {};
    if (args.includes('--gui') || args.includes('--visible')) {
      options.gui = true;
    }
    const portIdx = args.indexOf('--port');
    if (portIdx !== -1 && args[portIdx + 1]) {
      options.port = parseInt(args[portIdx + 1], 10);
    }
    const proxyIdx = args.indexOf('--proxy');
    if (proxyIdx !== -1 && args[proxyIdx + 1]) {
      options.proxy = args[proxyIdx + 1];
    }
    launchProfile(target, options);
  }
}
