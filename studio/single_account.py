"""Single-account resolver for the browser-driven services (Flow, Vids, AI Studio TTS).

Video Studio drives ONE signed-in browser profile. The profile is chosen by, in order:

1. an explicit argument (``--profile`` / manifest ``publish.generation_profile`` /
   channel config ``donut_generation_profile``), or
2. the ``VS_ACCOUNT`` environment variable.

``VS_ACCOUNT`` is the key of a channel config, i.e. ``registry/channels/<key>.json``
(see ``registry.example/``). There is no account pool, no rotation and no fallback
account: if the one configured account is offline, out of credits or denied by its
channel config (``has_<service>_access: false``), the step reports that and stops.
Ports and credit balances are observed at dispatch time; unknown identity or credits
are never replaced with guesses.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
import urllib.request
from typing import Any, Dict, List, Optional

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))


def canonical_account(profile: str) -> str:
    """Resolve a channel-config key (or alias) to its exact config key."""
    from studio.channel_config import get_channel_config

    clean = str(profile or "").strip().lower()
    if not clean:
        return ""
    cfg = get_channel_config(clean)
    if cfg:
        return str(cfg.get("_source_file") or clean).strip().lower()
    raise ValueError(f"Unknown resource profile: {profile!r}")


def account_email(account: str) -> str:
    """The signed-in Google address a live browser must show for this account."""
    from studio.channel_config import get_channel_config

    clean = str(account or "").strip().lower()
    cfg = get_channel_config(clean) or {}
    return str(cfg.get("donut_publish_profile") or cfg.get("google_account") or clean).strip().lower()


def account_allows_service(account: str, service: str) -> bool:
    """A channel config that sets ``has_<service>_access: false`` denies that service."""
    from studio.channel_config import get_channel_config

    clean = canonical_account(account)
    cfg = get_channel_config(clean) or {}
    return cfg.get(f"has_{service}_access") is not False


def default_account() -> str:
    """The single configured account (env ``VS_ACCOUNT``), or an empty string."""
    return os.environ.get("VS_ACCOUNT", "").strip()


def _service_accounts(service: str, requested_account: str = "") -> List[str]:
    """Zero or one account for ``service``: the requested one, else ``VS_ACCOUNT``."""
    chosen = (requested_account or default_account()).strip()
    if not chosen:
        return []
    account = canonical_account(chosen)
    return [account] if account_allows_service(account, service) else []


def get_usable_flow_accounts() -> List[str]:
    return _service_accounts("flow")


def get_usable_vids_accounts() -> List[str]:
    return _service_accounts("vids")


def get_usable_tts_accounts(requested_account: str = "") -> List[str]:
    return _service_accounts("tts", requested_account)


def account_for_port(port: int, requested_account: str = "") -> Optional[str]:
    """Require a live, unambiguous account identity for an explicit port."""
    from studio.cdp_discovery import discover_endpoints
    requested = canonical_account(requested_account) if requested_account else ""
    for ep in discover_endpoints():
        if not ep.reachable or ep.port != port:
            continue
        emails = {str(email).lower() for email in ep.emails}
        if requested:
            return requested if account_email(requested) in emails else None
        if len(emails) == 1:
            return next(iter(emails))
    return None


def port_allows_service(port: int, service: str, requested_account: str = "") -> bool:
    account = account_for_port(port, requested_account)
    if not account:
        return False
    allowed = _service_accounts(service, requested_account)
    return account in allowed or account in [account_email(a) for a in allowed]


def probe_account_credits(port: int, target_id: Optional[str] = None, timeout: float = 4.0) -> Optional[int]:
    """Inspect Flow page on CDP port, opening the user menu if needed to read available credits.

    Returns:
        int: credits count (e.g. 1002, 51, 0)
        None: port unreachable or no Google Flow tab present.
    """
    req = urllib.request.Request(f"http://127.0.0.1:{port}/json")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            tabs = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None

    flow_tabs = [t for t in tabs if isinstance(t, dict) and "flow.google.com" in t.get("url", "")]
    if not flow_tabs:
        return None

    tid = target_id or flow_tabs[0].get("id")
    if not tid:
        return None

    tool_path = os.path.join(REPO_ROOT, "tools", "yt_cdp.mjs")
    if not os.path.exists(tool_path):
        return None

    # Step 1: Check if credit links are already visible in DOM
    cmd_text = ["node", tool_path, f"--port={port}", tid, "text", "a.credits-link, .credits-count"]
    try:
        r = subprocess.run(cmd_text, cwd=REPO_ROOT, capture_output=True, text=True, timeout=8)
        text = r.stdout.strip()
    except Exception:
        text = ""

    # Step 2: If not yet visible, click the account avatar button to expand the popover.
    # Chinese Flow labels the balance "点数" (for example "50 个 Google Flow 点数").
    # The popover is a full-screen overlay. Leave it open and the next generate click
    # lands on the overlay and never starts the shot.
    opened_menu = False
    if not text or "not found" in text.lower() or not re.search(r'credits|cr[eé]ditos|点数', text, re.I):
        cmd_click = [
            "node",
            tool_path,
            f"--port={port}",
            tid,
            "click",
            "div.header-user-button, div[aria-label*='Account' i], div[aria-label*='Detalles' i], [aria-label*='Google Account']",
        ]
        try:
            subprocess.run(cmd_click, cwd=REPO_ROOT, capture_output=True, text=True, timeout=8)
            opened_menu = True
            time.sleep(1.2)
            r2 = subprocess.run(cmd_text, cwd=REPO_ROOT, capture_output=True, text=True, timeout=8)
            text = r2.stdout.strip()
        except Exception:
            pass

    credit_re = re.compile(
        r'([\d,]+)\s*(?:个\s*)?(?:Google\s*Flow\s*)?(?:credits|cr[eé]ditos|点数)',
        re.IGNORECASE,
    )
    found: Optional[int] = None
    m = credit_re.search(text)
    if m:
        found = int(m.group(1).replace(",", ""))
    else:
        # Fallback: check entire cdk-overlay-container
        cmd_cdk = ["node", tool_path, f"--port={port}", tid, "text", ".cdk-overlay-container"]
        try:
            rcdk = subprocess.run(cmd_cdk, cwd=REPO_ROOT, capture_output=True, text=True, timeout=8)
            m2 = credit_re.search(rcdk.stdout)
            if m2:
                found = int(m2.group(1).replace(",", ""))
        except Exception:
            pass

    if opened_menu:
        # Escape does not dismiss the Google account panel. Its X is button.close-btn.
        for close_cmd in (
            ["node", tool_path, f"--port={port}", tid, "click", "button.close-btn"],
            ["node", tool_path, f"--port={port}", tid, "key", "Escape"],
        ):
            try:
                subprocess.run(close_cmd, cwd=REPO_ROOT, capture_output=True, text=True, timeout=8)
            except Exception:
                pass
    return found


def _live_endpoint_for(account: str):
    from studio.cdp_discovery import discover_endpoints
    wanted = account_email(account)
    for ep in discover_endpoints():
        if ep.reachable and wanted in [em.lower() for em in ep.emails]:
            return ep
    return None


def get_ranked_flow_accounts(verbose: bool = True, requested_account: str = "") -> List[Dict[str, Any]]:
    """Probe the single configured account and report its Flow credit balance.

    Returns a list with at most one entry (kept as a list for caller compatibility).
    Unknown/offline balances are None; only an active account with an observed
    positive balance is dispatched to.
    """
    results: List[Dict[str, Any]] = []
    for acc in _service_accounts("flow", requested_account):
        ep = _live_endpoint_for(acc)
        if not ep:
            if verbose:
                print(f"[!] Account {acc} not running on any active CDP port.")
            results.append({"account": acc, "port": None, "credits": None, "status": "offline"})
            continue
        credits = probe_account_credits(ep.port)
        if credits is None:
            if verbose:
                print(f"[!] Account {acc} (port {ep.port}) has no observable Flow credit balance.")
            results.append({"account": acc, "port": ep.port, "credits": None, "status": "credits_unknown"})
        else:
            if verbose:
                print(f"[+] Account {acc} (port {ep.port}): {credits} credits")
            results.append({"account": acc, "port": ep.port, "credits": credits, "status": "active"})
    return results


def probe_vids_status(port: int, timeout: float = 3.0) -> Optional[str]:
    """Check Google Vids availability on a CDP port.

    Returns:
        'editor_open' if a docs.google.com/videos/d/ document tab is already open,
        'home_open' if a docs.google.com/videos home tab is open,
        'ready' if the port is reachable and can open Google Vids,
        None if the port is unreachable.
    """
    req = urllib.request.Request(f"http://127.0.0.1:{port}/json")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            tabs = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None

    page_urls = [
        str(t.get("url") or "")
        for t in (tabs if isinstance(tabs, list) else [])
        if isinstance(t, dict) and t.get("type") == "page"
    ]
    if any("docs.google.com/videos/d/" in u for u in page_urls):
        return "editor_open"
    if any("docs.google.com/videos" in u for u in page_urls):
        return "home_open"
    return "ready"



def get_active_vids_accounts(verbose: bool = True, requested_account: str = "") -> List[Dict[str, Any]]:
    """Report Google Vids availability for the single configured account (0 or 1 entries)."""
    results: List[Dict[str, Any]] = []
    for idx, acc in enumerate(_service_accounts("vids", requested_account)):
        ep = _live_endpoint_for(acc)
        if not ep:
            if verbose:
                print(f"[!] Vids account {acc} not running on any active CDP port.")
            continue
        status = probe_vids_status(ep.port)
        if not status:
            continue
        if verbose:
            print(f"[+] Vids account {acc} (port {ep.port}): status={status}")
        results.append({"account": acc, "port": ep.port, "status": status, "priority": idx})
    return results
