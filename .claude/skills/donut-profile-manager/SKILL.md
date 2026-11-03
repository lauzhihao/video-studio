---
name: donut-profile-manager
description: |
  Manage, inspect, and launch unlimited Donut Browser (Wayfern) profiles simultaneously, bypassing the 4-profile limit enforced by Donut Free/Tauri GUI. Covers profile directory layout, metadata resolution, proxy mapping, slot lock bypass via --wayfern-instance-slot-dir, and independent background GUI launching with full fingerprint/session preservation and CDP remote debugging.
version: "1.0.0"
---

# Donut Browser (Wayfern) Profile Manager & Unlimited Profiles Skill

This skill documents the technical architecture, profile layout, and reverse-engineered license bypass mechanism for **Donut Browser** (an anti-detect Chromium browser built on Tauri and Wayfern). It enables launching **unlimited simultaneous profiles** without paying for premium tiers, without closing active profiles, and without modifying binary files.

---

## 🏛️ Architecture Overview

Donut Browser consists of two distinct components:
1. **Frontend / GUI Manager**:
   - Binary: `/Applications/Donut.app/Contents/MacOS/donutbrowser` (Tauri ARM64 application).
   - Responsible for profile management, UI dashboard, and triggering background proxy daemons.
2. **Browser Engine (`Wayfern`)**:
   - Binary: `~/Library/Application Support/DonutBrowser/binaries/wayfern/155.0.8059.79/Wayfern.app/Contents/MacOS/Wayfern`.
   - Core Framework: `Wayfern.app/Contents/Frameworks/Wayfern Framework.framework/Versions/155.0.8059.79/Wayfern Framework`.
   - A specialized Chromium build with anti-fingerprinting hooks (canvas, audio, webgl, fonts, navigator overrides).

---

## 🔍 Root Cause Analysis: The 4-Instance Limitation

When launching a 5th profile in the free tier, Wayfern aborts startup with the following error:

```text
Wayfern instance limit reached: 4 browsers are already running on this plan.
```

### Reverse Engineering Findings
Analysis of `Wayfern Framework` reveals the exact verification implementation:
* **Source Location**: `../../chrome/app/wayfern_license_check.cc`
* **Lock Mechanism**: Inter-process concurrency is tracked via file locks in a shared instance directory:
  * Lock file: `slots.lock`
  * Slot files: `<pid>.slot` (containing `<pid>|<timestamp>`)
* **Slot Check Logic**: When launching, Wayfern acquires `slots.lock`, counts existing `.slot` files whose processes are still alive, and compares the count against the plan allowance (4).
* **The Bypass Switch**: Wayfern provides a native command-line argument:
  ```bash
  --wayfern-instance-slot-dir=<directory_path>
  ```

---

## ⚡ The Zero-Patch Bypass Solution

By isolating the slot directory per profile or directing it to a custom temporary folder:
```bash
--wayfern-instance-slot-dir=/tmp/wayfern-custom-slots/<profile_id>
```
1. Wayfern checks only `/tmp/wayfern-custom-slots/<profile_id>`.
2. It detects `0` active `.slot` files.
3. It allocates a slot and starts up immediately without triggering the license error.
4. Existing running profiles (in their default slot directory) and Donut GUI remain completely unaffected.

---

## 📂 Profile Anatomy & Directory Layout

Profiles are stored in:
`~/Library/Application Support/DonutBrowser/profiles/<uuid>/`

| File / Folder | Purpose |
| :--- | :--- |
| `metadata.json` | Contains Profile Name, `tags`, `window_color`, `proxy_id`, and `wayfern_config` (geolocation, user agent, timezone, canvas settings). |
| `profile/` | Standard Chromium User Data Directory (Cookies, IndexedDB, Local Storage, Cache). |
| `profile/wayfern-identity.json` | Hardware and browser fingerprint identity parameters. |
| `profile/wayfern-persona.json` | Active persona parameters. |
| `~/Library/Application Support/DonutBrowser/extensions/unpacked/<uuid>/` | Directory of unpacked extension folders mapped to this profile. |

---

## 🚀 Native Wayfern Launch Blueprint

To launch a profile directly with full identity preservation, detached from terminal:

```bash
/Users/$USER/Library/Application\ Support/DonutBrowser/binaries/wayfern/155.0.8059.79/Wayfern.app/Contents/MacOS/Wayfern \
  --remote-debugging-port=59001 \
  --remote-debugging-address=127.0.0.1 \
  --user-data-dir="/Users/$USER/Library/Application Support/DonutBrowser/profiles/<UUID>/profile" \
  --wayfern-instance-slot-dir="/tmp/wayfern-custom-slots/<UUID>" \
  --no-first-run \
  --no-default-browser-check \
  --no-focus-on-init \
  --silent-launch \
  --window-position=-24000,-24000 \
  --window-size=1280,720 \
  --disable-background-mode \
  --disable-component-update \
  --crash-server-url= \
  --disable-updater \
  --hide-crash-restore-bubble \
  --enable-logging=stderr \
  --log-level=0 \
  --disable-infobars \
  --disable-features=DialMediaRouteProvider,DnsOverHttps,AsyncDns,Prefetch,PrefetchProxy,SpeculationRulesPrefetchFuture,NoStatePrefetch \
  --use-mock-keychain \
  --password-store=basic \
  --wayfern-profile-label="Profile Label" \
  --wayfern-profile-color="ebadb4" \
  --dns-prefetch-disable \
  --restore-last-session \
  --wayfern-webrtc-mode=auto \
  --wayfern-entitlement-cache-dir="/Users/$USER/Library/Caches/DonutBrowser/wayfern-entitlements" \
  --wayfern-identity-file="/Users/$USER/Library/Application Support/DonutBrowser/profiles/<UUID>/profile/wayfern-identity.json" \
  --wayfern-profile-persona="/Users/$USER/Library/Application Support/DonutBrowser/profiles/<UUID>/profile/wayfern-persona.json"
```

---

## 🛠️ Automated Launcher Tool

A production-ready launcher script is available at:
`~/.gemini/config/skills/donut-profile-manager/scripts/donut_launcher.mjs`

### Usage:

```bash
# 1. List all available profiles and UUIDs
node ~/.gemini/config/skills/donut-profile-manager/scripts/donut_launcher.mjs --list

# 2. Launch by Profile Name (case-insensitive)
node ~/.gemini/config/skills/donut-profile-manager/scripts/donut_launcher.mjs "<profile name>"

# 3. Launch with explicit port override
node ~/.gemini/config/skills/donut-profile-manager/scripts/donut_launcher.mjs "ProfileName" --port 59005

# 4. Launch with upstream proxy override
node ~/.gemini/config/skills/donut-profile-manager/scripts/donut_launcher.mjs "ProfileName" --proxy "socks5://127.0.0.1:1080"
```

---

## 🤖 CDP Automation Guidelines & Constraints

When connecting to Donut/Wayfern profiles via Chrome DevTools Protocol (`ws://127.0.0.1:<port>`):

### 1. Paid Feature Guard
* Donut blocks `Runtime.evaluate` and `Page.addScriptToEvaluateOnNewDocument` on free plans with:
  `Browser automation requires a paid Donut Browser plan.`

### 2. Supported Unrestricted CDP Domains
All standard browser interaction can be performed without triggering the paywall:
* `Page.navigate` / `Page.captureScreenshot`
* `DOM.performSearch` / `DOM.getSearchResults` / `DOM.getBoxModel`
* `Input.dispatchMouseEvent` (for native element clicking)
* `Input.insertText` / `Input.dispatchKeyEvent` (for native typing)

### 3. Critical DOM Hydration Pattern
After calling `Page.navigate`, dynamic client-side hydration (e.g. React / Next.js) will invalidate existing CDP Node IDs. Always refresh the DOM tree before searching:
```javascript
await client.send('DOM.enable');
await client.send('Page.navigate', { url });
await new Promise(r => setTimeout(r, 4500));
await client.send('DOM.getDocument', { depth: 1 }); // Required to refresh root
```
