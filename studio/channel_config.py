"""
channel_config.py - Channel Profile Manifest Manager for Multi-Channel Operations.
Encapsulates Channel Identity, YouTube URL/Handle, Prompt Style Presets, and Voice/Audio specifications.

Files live in registry/channels/<key>.json where <key> is a channel slug
(e.g. channel-a; see registry.example/). The ``channel_id`` field inside may be that email or the
YouTube ``UC...`` id, so the *file name* is the key, not ``channel_id``:
``get_channel_config`` records the file it came from in ``config["_source_file"]``
and ``save_channel_config`` writes back to that same file.
"""

import os
import json
from typing import Optional, Dict, List

CHANNELS_DIR = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "registry", "channels")
)
SOURCE_KEY = "_source_file"


def _read(path: str) -> Optional[Dict]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        print(f"[!] Warning: Failed to parse channel config at {path}: {e}")
        return None
    if not isinstance(data, dict):
        print(f"[!] Warning: channel config {path} is not a JSON object")
        return None
    data[SOURCE_KEY] = os.path.basename(path)[:-5]
    return data


def is_channel_key(value: str) -> bool:
    """True if ``value`` names a channel partition: an email-style key or an existing
    ``registry/channels/<value>.json`` slug (e.g. ``channel-a``)."""
    value = str(value or "").strip()
    if not value or "/" in value or "\\" in value:
        return False
    return "@" in value or os.path.isfile(os.path.join(CHANNELS_DIR, value + ".json"))


def resolve_channel_file(channel_id: str) -> Optional[str]:
    """Resolve exact identities or a unique short profile prefix; never guess."""
    clean = str(channel_id or "").strip().lower()
    if not clean or "/" in clean or "\\" in clean or not os.path.isdir(CHANNELS_DIR):
        return None
    files = sorted(name for name in os.listdir(CHANNELS_DIR) if name.endswith(".json"))
    exact_files = [os.path.join(CHANNELS_DIR, name) for name in files if name[:-5].lower() == clean]
    if exact_files:
        return exact_files[0] if len(exact_files) == 1 else None
    # An unknown full email is never a short alias for another account.
    if "@" in clean and not clean.startswith("@"):
        return None
    exact = set()
    prefixes = set()
    normalized_handle = clean.removeprefix("@")
    for name in files:
        path = os.path.join(CHANNELS_DIR, name)
        prefix = name[:-5].split("@")[0].lower()
        if not clean.startswith(("@", "uc")) and prefix.startswith(clean):
            prefixes.add(path)
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        for key in ("channel_id", "donut_publish_profile", "channel_name"):
            value = str(data.get(key) or "").strip().lower()
            if value and value == clean:
                exact.add(path)
        handle = str(data.get("handle") or "").strip().lower().removeprefix("@")
        if handle and handle == normalized_handle:
            exact.add(path)
    candidates = exact or prefixes
    return next(iter(candidates)) if len(candidates) == 1 else None


def get_channel_config(channel_id: str) -> Optional[Dict]:
    """
    Load channel profile config by email, alias or UC id.
    Matches the file name first (e.g. channel-a.json).
    The returned dict carries ``_source_file`` (the file stem) so a later
    ``save_channel_config`` lands in the same file.
    """
    path = resolve_channel_file(channel_id)
    if not path:
        return None
    return _read(path)


def get_channel_format(channel_id: str, default: str = "standard") -> str:
    """Return the configured main-video format, or the caller's default.

    The numbers live in studio/editorial.py (FORMAT_SPECS)."""
    cfg = get_channel_config(channel_id)
    if not cfg:
        return default
    fmt = str(cfg.get("format") or "").strip().lower()
    if fmt in ("standard", "long"):
        return fmt
    return default


def save_channel_config(config: Dict, channel_key: Optional[str] = None) -> str:
    """Save or update a channel configuration.

    The target file is ``channel_key`` if given, else the file the config was
    loaded from (``_source_file``), else ``channel_id``. ``_source_file`` itself
    is never written to disk.
    """
    os.makedirs(CHANNELS_DIR, exist_ok=True)
    payload = dict(config)
    source = str(payload.pop(SOURCE_KEY, "") or "").strip()
    key = (channel_key or "").strip() or source or str(payload.get("channel_id") or "default").strip()
    if key.endswith(".json"):
        key = key[:-5]
    target_path = os.path.join(CHANNELS_DIR, f"{key}.json")
    with open(target_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    return target_path


def list_channel_configs() -> List[Dict]:
    """List all available channel configurations (each with ``_source_file``)."""
    os.makedirs(CHANNELS_DIR, exist_ok=True)
    configs = []
    for fname in sorted(os.listdir(CHANNELS_DIR)):
        if fname.endswith(".json"):
            data = _read(os.path.join(CHANNELS_DIR, fname))
            if data is not None:
                configs.append(data)
    return configs
