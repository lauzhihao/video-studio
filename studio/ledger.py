"""
ledger.py - Registry and Collision Detection for Published Video Assets.
Prevents Keyword Cannibalization and manages Topic Clusters.
"""

import os
import json
import difflib
from typing import List, Dict, Optional, Tuple

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
LEDGER_PATH = os.path.join(REPO_ROOT, "registry", "published_ledger.json")

# A master that went up (or is queued to go up) is frozen: a new cut gets a new file
# and a new upload. 2026-09-17 a re-burn overwrote the shipped Indecisive master in
# place and died half way, leaving a file without its moov atom.
LOCKED_STATUSES = ("PUBLISHED", "SCHEDULED")

def load_ledger(path: str = LEDGER_PATH) -> List[Dict]:
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print(f"[!] Warning: Failed to read published ledger from {path}: {e}")
        return []

def save_ledger(ledger: List[Dict], path: str = LEDGER_PATH):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(ledger, f, ensure_ascii=False, indent=2)

def locked_entry_for(path: str, ledger: Optional[List[Dict]] = None) -> Optional[Dict]:
    """The published / scheduled ledger entry whose shipped master is ``path``, if any."""
    target = os.path.realpath(path)
    for item in (ledger if ledger is not None else load_ledger()):
        master = item.get("video_master")
        if not master or str(item.get("status", "")).upper() not in LOCKED_STATUSES:
            continue
        master = master if os.path.isabs(master) else os.path.join(REPO_ROOT, master)
        if os.path.realpath(master) == target:
            return item
    return None


def check_query_collision(
    query: str,
    ledger: Optional[List[Dict]] = None,
    channel_profile: Optional[str] = None
) -> Tuple[bool, Optional[Dict], str]:
    """
    Checks if a query collides with any already published primary or secondary query.
    If channel_profile is specified, checks collision specifically within that channel.
    Returns: (is_collision, matched_record, reason)
    """
    ledger = ledger if ledger is not None else load_ledger()
    q_norm = query.strip().lower()

    for item in ledger:
        if channel_profile and item.get("channel_profile") != channel_profile:
            continue
        p_norm = item.get("primary_query", "").strip().lower()
        # 1. Exact match on Primary Query
        if q_norm == p_norm:
            return True, item, f"Exact match with primary query of '{item.get('title')}'"

        # 2. Substring / High semantic overlap on primary query
        similarity = difflib.SequenceMatcher(None, q_norm, p_norm).ratio()
        if similarity > 0.85:
            return True, item, f"High similarity ({similarity:.2f}) with primary query '{p_norm}'"

        # 3. Exact match with secondary queries
        for sec in item.get("secondary_queries", []):
            s_norm = sec.strip().lower()
            if q_norm == s_norm:
                return True, item, f"Exact match with secondary query '{s_norm}' in '{item.get('title')}'"

    return False, None, ""

def record_publication(
    project_slug: str,
    title: str,
    primary_query: str,
    secondary_queries: List[str],
    scientific_mechanism: str,
    channel_profile: str,
    cluster: str = "general",
    notes: str = "",
    path: str = LEDGER_PATH,
    extra: Optional[Dict] = None
):
    """Insert or update the ledger entry for ``project_slug``.

    ``extra`` carries the publication facts the older callers wrote by hand
    (published_at, status, public_url, youtube_video_id, youtube_channel_*,
    video_master, video_sha256, cover_file, duration_sec, resolution, tags, ...).
    The named arguments win over ``extra`` on a key clash.
    """
    ledger = load_ledger(path)
    # Check if already exists, if so update
    existing = next((x for x in ledger if x.get("project_slug") == project_slug), None)
    entry = {
        "project_slug": project_slug,
        "title": title,
        "primary_query": primary_query.strip().lower(),
        "secondary_queries": [s.strip().lower() for s in secondary_queries],
        "scientific_mechanism": scientific_mechanism,
        "cluster": cluster,
        "channel_profile": channel_profile,
        "notes": notes
    }
    for key, value in (extra or {}).items():
        entry.setdefault(key, value)
    if existing:
        existing.update(entry)
    else:
        ledger.append(entry)

    save_ledger(ledger, path)
    print(f"[+] Successfully logged publication to registry ledger: {project_slug}")
