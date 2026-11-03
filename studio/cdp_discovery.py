"""Discovery and management of Donut CDP profiles for a channel.

Ports are resolved from current processes and loopback /json/list, never from a
hardcoded account-independent default. If a required profile is not currently
running, it is automatically launched in the background via donut-profile-manager
(tools/donut_launcher.mjs) with an isolated slot directory, session preservation,
and anti-detect fingerprinting. Profiles operate in background CDP mode and never
steal the Operator's focus.
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

__all__ = [
    "CdpEndpoint",
    "DiscoveryError",
    "running_cdp_ports",
    "running_cdp_info",
    "probe_endpoint",
    "discover_endpoints",
    "find_port_for_channel",
    "wake_profile_silently",
    "ensure_channel_browser_ready",
    "launch_channel_browser",
    "launch_profile_via_manager",
]

_PORT_RE = re.compile(r"--remote-debugging-port=(\d+)")
_PROFILE_RE = re.compile(r"--user-data-dir=(.+?)(?:\s+--|\s+https?://|$)")
_UUID_RE = re.compile(r"DonutBrowser/profiles/([0-9a-fA-F-]{36})")
_CHANNEL_URL_RE = re.compile(r"studio\.youtube\.com/channel/(UC[A-Za-z0-9_-]{20,})")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")

def _resolve_donut_base_dir() -> Path:
    base = Path.home() / "Library" / "Application Support" / "DonutBrowser"
    if not base.exists():
        real_user = os.environ.get("USER") or os.environ.get("LOGNAME") or ""
        alt = Path("/Users") / real_user / "Library" / "Application Support" / "DonutBrowser"
        if alt.exists():
            return alt
    return base


DONUT_BASE_DIR = _resolve_donut_base_dir()


class DiscoveryError(RuntimeError):
    """No live profile could be matched to the requested channel."""


@dataclass
class CdpEndpoint:
    port: int
    profile_dir: str = ""
    pid: int = 0
    profile_uuid: str = ""
    channel_ids: List[str] = field(default_factory=list)
    emails: List[str] = field(default_factory=list)
    titles: List[str] = field(default_factory=list)
    reachable: bool = False

    def describe(self) -> str:
        who = ", ".join(self.emails) or "(no signed-in address seen)"
        chans = ", ".join(self.channel_ids) or "(no Studio tab open)"
        uuid_str = f" [uuid={self.profile_uuid}]" if self.profile_uuid else ""
        return f"port {self.port} (pid {self.pid}){uuid_str}: {who} | {chans}"


def running_cdp_info() -> Dict[int, Dict[str, Any]]:
    """Map every live ``--remote-debugging-port`` to its info dict (profile_dir, pid, main_pid)."""
    out = ""
    try:
        out = subprocess.run(["ps", "-axww", "-o", "pid,command"],
                             capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.SubprocessError):
        out = ""
    if not out:
        try:
            out = subprocess.run(["pgrep", "-lf", "Wayfern"],
                                 capture_output=True, text=True, timeout=20).stdout
        except (OSError, subprocess.SubprocessError):
            return {}
    found: Dict[int, Dict[str, Any]] = {}
    for line in out.splitlines():
        m = _PORT_RE.search(line)
        if not m:
            continue
        port = int(m.group(1))
        if port <= 0:
            continue
        parts = line.strip().split(None, 1)
        if not parts:
            continue
        try:
            pid = int(parts[0])
        except ValueError:
            pid = 0
        prof = _PROFILE_RE.search(line)
        prof_dir = prof.group(1).strip() if prof else ""
        is_main = "Wayfern.app/Contents/MacOS/Wayfern" in line and "--type=" not in line
        if port not in found:
            found[port] = {"profile_dir": prof_dir, "pid": pid, "main_pid": pid if is_main else 0}
        else:
            if prof_dir and not found[port]["profile_dir"]:
                found[port]["profile_dir"] = prof_dir
            if is_main:
                found[port]["main_pid"] = pid
    return found


def running_cdp_ports() -> Dict[int, str]:
    """Map every live ``--remote-debugging-port`` to its ``--user-data-dir``."""
    return {p: info["profile_dir"] for p, info in running_cdp_info().items()}


def probe_endpoint(port: int, profile_dir: str = "", pid: int = 0, timeout: float = 6.0) -> CdpEndpoint:
    """Ask one CDP port what it has open. Never raises; unreachable -> reachable=False."""
    ep = CdpEndpoint(port=port, profile_dir=profile_dir, pid=pid)
    if profile_dir:
        m_uuid = _UUID_RE.search(profile_dir)
        if m_uuid:
            ep.profile_uuid = m_uuid.group(1).lower()

    req = urllib.request.Request(f"http://127.0.0.1:{port}/json/list")
    # Donut profiles run behind a SOCKS proxy; loopback CDP must bypass it.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            tabs = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return ep
    ep.reachable = True
    for tab in tabs if isinstance(tabs, list) else []:
        if tab.get("type") != "page":
            continue
        url = str(tab.get("url") or "")
        title = str(tab.get("title") or "")
        ep.titles.append(title)
        for cid in _CHANNEL_URL_RE.findall(url):
            if cid not in ep.channel_ids:
                ep.channel_ids.append(cid)
        # The Gmail tab title is what reveals which account the profile is signed into.
        for addr in _EMAIL_RE.findall(title):
            low = addr.lower()
            if low not in ep.emails:
                ep.emails.append(low)

    # If the browser has at least one page open and comes from a known Donut profile
    # directory on disk, also record the profile's configured email/channel from metadata.
    if ep.titles and profile_dir and ep.profile_uuid:
        meta_file = DONUT_BASE_DIR / "profiles" / ep.profile_uuid / "metadata.json"
        if meta_file.is_file():
            try:
                meta = json.loads(meta_file.read_text(encoding="utf-8"))
                prof_name = str(meta.get("name") or "").strip().lower()
                if prof_name and "@" in prof_name and prof_name not in ep.emails:
                    ep.emails.append(prof_name)
            except Exception:
                pass
    return ep


def discover_endpoints(timeout: float = 6.0) -> List[CdpEndpoint]:
    """Probe every live CDP port. Sorted by port for stable output."""
    infos = running_cdp_info()
    return [probe_endpoint(p, info["profile_dir"], pid=info["main_pid"] or info["pid"], timeout=timeout)
            for p, info in sorted(infos.items())]


def launch_profile_via_manager(target: str, timeout_sec: float = 20.0) -> Optional[int]:
    """Launch a Donut profile via donut-profile-manager (donut_launcher.mjs).

    Uses isolated slot directory to bypass instance limits and preserve full fingerprint.
    Runs detached in background without stealing system focus.
    """
    if not target:
        return None
    launcher = Path(__file__).resolve().parent.parent / "tools" / "donut_launcher.mjs"
    if not launcher.is_file():
        launcher = Path.home() / ".gemini" / "config" / "skills" / "donut-profile-manager" / "scripts" / "donut_launcher.mjs"
    if not launcher.is_file():
        return None
    try:
        res = subprocess.run(
            ["node", str(launcher), target],
            capture_output=True,
            text=True,
            timeout=timeout_sec,
        )
        m = re.search(r"Port:\s*(\d+)", res.stdout)
        if m:
            return int(m.group(1))
        m2 = re.search(r"ws://127\.0\.0\.1:(\d+)", res.stdout)
        if m2:
            return int(m2.group(1))
    except Exception as e:
        print(f"[!] donut_launcher failed for {target}: {e}")
    return None


def launch_channel_browser(channel_id: str = "", profile_email: str = "", wait_sec: float = 15.0) -> int:
    """Find a live profile or auto-launch it in background via donut-profile-manager."""
    return find_port_for_channel(channel_id=channel_id, profile_email=profile_email,
                                 auto_launch=True)


def wake_profile_silently(port: int, pid: int = 0) -> bool:
    """Quietly wake up a running Wayfern profile without stealing system focus.

    1. Sends SIGCONT to un-nap the OS process if PID is known.
    2. Runs `node tools/yt_cdp.mjs --port <port> wake` to send Emulation.setFocusEmulationEnabled
       and pump page events in background without taking macOS system focus.
    """
    if pid > 0:
        try:
            os.kill(pid, signal.SIGCONT)
        except OSError:
            pass
    script_path = Path(__file__).resolve().parent.parent / "tools" / "yt_cdp.mjs"
    if script_path.is_file():
        try:
            res = subprocess.run(
                ["node", str(script_path), "--port", str(port), "wake"],
                capture_output=True,
                text=True,
                timeout=15,
            )
            return res.returncode == 0
        except Exception:
            pass
    return False


def find_port_for_channel(channel_id: str = "",
                          profile_email: str = "",
                          endpoints: Optional[List[CdpEndpoint]] = None,
                          auto_launch: bool = True,
                          silent_wake: bool = True) -> int:
    """The port whose live profile owns ``channel_id`` (preferred) or ``profile_email``.

    First checks if the profile's Wayfern window is already running. If open,
    silently wakes it up (focus preserved) and returns its port.
    If no running profile matches and ``auto_launch`` is True, launches the profile
    in the background via donut-profile-manager.
    """
    eps = discover_endpoints() if endpoints is None else endpoints
    live = [e for e in eps if e.reachable]

    cid = (channel_id or "").strip()
    email = (profile_email or "").strip().lower()
    target_uuid = ""
    configuration = None
    if endpoints is None and (cid or email):
        from studio.channel_config import get_channel_config
        configuration = get_channel_config(email or cid)
        if configuration:
            if not cid.startswith("UC"):
                candidate = str(configuration.get("channel_id") or configuration.get("youtube_channel_id") or "").strip()
                cid = candidate if candidate.startswith("UC") else ""
            if "@" not in email:
                email = str(configuration.get("donut_publish_profile") or configuration.get("google_account")
                            or configuration.get("_source_file") or "").strip().lower()
            target_uuid = str(configuration.get("donut_profile_id") or "").strip().lower()

    matched: Optional[CdpEndpoint] = None
    if target_uuid:
        uuid_hits = [e for e in live if e.profile_uuid == target_uuid]
        if len(uuid_hits) == 1:
            matched = uuid_hits[0]
        elif len(uuid_hits) > 1:
            raise DiscoveryError(
                f"profile {target_uuid} is running in {len(uuid_hits)} instances "
                f"({', '.join(str(h.port) for h in uuid_hits)}); target is ambiguous")

    if not matched and cid:
        hits = [e for e in live if cid in e.channel_ids]
        if len(hits) == 1:
            matched = hits[0]
        elif len(hits) > 1:
            raise DiscoveryError(
                f"channel {cid} is open in {len(hits)} profiles "
                f"({', '.join(str(h.port) for h in hits)}); close the extras so the "
                f"target is unambiguous")

    if not matched and email:
        hits = [e for e in live if email in e.emails]
        if len(hits) == 1:
            matched = hits[0]
        elif len(hits) > 1:
            raise DiscoveryError(
                f"{email} is signed in on {len(hits)} profiles "
                f"({', '.join(str(h.port) for h in hits)}); close the extras so the "
                f"target is unambiguous")

    if matched:
        if silent_wake:
            wake_profile_silently(matched.port, matched.pid)
            print(f"[+] Wayfern window for {email or cid or target_uuid} is running (PID {matched.pid}, port {matched.port}). Silently woken up (focus preserved).", flush=True)
        return matched.port

    # If no live profile matched and auto_launch is requested, launch via donut-profile-manager
    launch_target = email or cid or target_uuid
    if auto_launch and launch_target:
        print(f"[*] Wayfern window for {launch_target} is not running. Auto-launching via donut-profile-manager...", flush=True)
        port = launch_profile_via_manager(launch_target)
        if port:
            import time
            for _ in range(10):
                ep = probe_endpoint(port)
                if ep.reachable:
                    return port
                time.sleep(0.5)
            return port

    wanted = " / ".join(x for x in (cid, email, target_uuid) if x) or "(nothing requested)"
    if not live:
        raise DiscoveryError(
            f"no reachable CDP profile for {wanted}. Attempted auto-launch via donut-profile-manager failed.")
    seen = "\n  ".join(e.describe() for e in live)
    raise DiscoveryError(
        f"no live profile is signed into {wanted}. Currently running:\n  {seen}\n"
        f"Attempted auto-launch via donut-profile-manager failed.")


def ensure_channel_browser_ready(channel_key_or_email: str, auto_launch: bool = True) -> Dict[str, Any]:
    """Check whether the profile's Wayfern window is open; wake it silently without stealing focus, or launch it if closed."""
    from studio.channel_config import get_channel_config
    cfg = get_channel_config(channel_key_or_email) or {}
    email = str(cfg.get("donut_publish_profile") or cfg.get("google_account") or channel_key_or_email).strip().lower()
    cid = str(cfg.get("channel_id") or cfg.get("youtube_channel_id") or "").strip()
    target_uuid = str(cfg.get("donut_profile_id") or "").strip().lower()

    eps = discover_endpoints()
    live = [e for e in eps if e.reachable]

    matched: Optional[CdpEndpoint] = None
    if target_uuid:
        hits = [e for e in live if e.profile_uuid == target_uuid]
        if hits:
            matched = hits[0]
    if not matched and cid:
        hits = [e for e in live if cid in e.channel_ids]
        if hits:
            matched = hits[0]
    if not matched and email:
        hits = [e for e in live if email in e.emails]
        if hits:
            matched = hits[0]

    if matched:
        woken = wake_profile_silently(matched.port, matched.pid)
        print(f"[+] Wayfern window for {channel_key_or_email} is ALREADY OPEN (PID {matched.pid}, port {matched.port}). Silently woken up (focus preserved).", flush=True)
        return {
            "status": "ALREADY_OPEN",
            "port": matched.port,
            "pid": matched.pid,
            "profile": email or channel_key_or_email,
            "woken": woken,
        }

    if auto_launch:
        print(f"[*] Wayfern window for {channel_key_or_email} is NOT running. Auto-launching in background via donut-profile-manager...", flush=True)
        port = launch_profile_via_manager(email or channel_key_or_email)
        if port:
            import time
            for _ in range(10):
                ep = probe_endpoint(port)
                if ep.reachable:
                    return {
                        "status": "LAUNCHED",
                        "port": port,
                        "pid": ep.pid,
                        "profile": email or channel_key_or_email,
                        "woken": True,
                    }
                time.sleep(0.5)
            return {
                "status": "LAUNCHED",
                "port": port,
                "pid": 0,
                "profile": email or channel_key_or_email,
                "woken": True,
            }

    return {
        "status": "NOT_FOUND",
        "port": 0,
        "pid": 0,
        "profile": email or channel_key_or_email,
        "woken": False,
    }


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Discover or auto-launch Donut channel browsers in background via donut-profile-manager.")
    parser.add_argument("--ensure", metavar="CHANNEL", help="Find the channel/email profile (auto-launching via donut-profile-manager if closed) and print its CDP port")
    args = parser.parse_args()
    if args.ensure:
        port = find_port_for_channel(channel_id=args.ensure, profile_email=args.ensure, auto_launch=True)
        print(port)
    else:
        for ep in discover_endpoints():
            print(f"{ep.describe()} | dir={ep.profile_dir}")

