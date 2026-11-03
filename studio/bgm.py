"""
studio.bgm - BGM Asset Manager and Solidified Configuration.

Enforces 'Night Snow - Asher Fulero' (YouTube Audio Library, 100% Royalty-Free / Content-ID Safe)
as the sole authorized background music for all Video Studio productions.
Third-party / unregistered external tracks (such as unverified online audio samples)
are strictly banned to prevent YouTube Content ID copyright claims.
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Optional

from studio.channel_config import is_channel_key
from studio.manifest import DEFAULT_BGM, REPO_ROOT, find_manifest_path, load_manifest

# ---------------------------------------------------------------------------
# Authorized BGM Catalog (example channels A/B/C) (YouTube Audio Library Certified)
# ---------------------------------------------------------------------------

BGM_CATALOG: List[Dict[str, Any]] = [
    {
        "id": "space_walk",
        "name": "Space Walk - Silent Partner",
        "file": "studio/assets/audio/Space_Walk_Silent_Partner.wav",
        "alt_file": "assets/bgm/Space_Walk_Silent_Partner.mp3",
        "channel_profile": "channel-a",
        "channel_name": "Channel A",
        "duration_sec": 137.1,
        "bpm": 95.0,
        "spectral_centroid_hz": 1250,
        "raw_i_lufs": -9.9,
        "raw_tp_dbfs": 0.1,
        "license": "YouTube Audio Library (100% Safe, Commercial Monetization Allowed)",
        "mood": "现代电子 / 极简脉冲 / 高度专注行动",
        "description": "Channel A 专属配乐。针对 -9.9 LUFS 高响度压缩电子音色进行精细衰减与低频雕刻，消除鼓点对解说辅音的掩蔽。",
        "tuning": {
            "short": {
                "bgm_gain": 0.11,
                "highpass_hz": 90.0,
                "notch_hz": 2500.0,
                "notch_q": 1.2,
                "notch_gain_db": -3.0,
            },
            "long": {
                "bgm_gain": 0.12,
                "highpass_hz": 90.0,
                "notch_hz": 2500.0,
                "notch_q": 1.2,
                "notch_gain_db": -3.5,
                "bgm_crossfade_sec": 6.0,
            },
        },
    },
    {
        "id": "night_snow",
        "name": "Night Snow - Asher Fulero",
        "file": DEFAULT_BGM,
        "alt_file": "assets/bgm/default.mp3",
        "channel_profile": "channel-b",
        "channel_name": "Channel B",
        "duration_sec": 275.6,
        "bpm": 85.0,
        "spectral_centroid_hz": 1100,
        "raw_i_lufs": -15.5,
        "raw_tp_dbfs": -1.9,
        "license": "YouTube Audio Library (100% Safe, Commercial Monetization Allowed)",
        "mood": "中性知性 / 客观克制 / 通用认知科学散文",
        "description": "Channel B 专属配乐。经典知性叙事散文基调，与长篇行为经济学认知冲突深度契合。",
        "tuning": {
            "short": {
                "bgm_gain": 0.18,
                "highpass_hz": 80.0,
                "notch_hz": 2500.0,
                "notch_q": 1.2,
                "notch_gain_db": -2.5,
            },
            "long": {
                "bgm_gain": 0.20,
                "highpass_hz": 80.0,
                "notch_hz": 2500.0,
                "notch_q": 1.2,
                "notch_gain_db": -3.0,
                "bgm_crossfade_sec": 6.0,
            },
        },
    },
    {
        "id": "angels_dream",
        "name": "Angel's Dream - Aakash Gandhi",
        "file": "studio/assets/audio/Angels_Dream_Aakash_Gandhi.wav",
        "alt_file": "assets/bgm/Angels_Dream_Aakash_Gandhi.mp3",
        "channel_profile": "channel-c",
        "channel_name": "Channel C",
        "duration_sec": 192.0,
        "bpm": 82.0,
        "spectral_centroid_hz": 950,
        "raw_i_lufs": -25.1,
        "raw_tp_dbfs": -7.6,
        "license": "YouTube Audio Library (100% Safe, Commercial Monetization Allowed)",
        "mood": "轻柔空灵 / 治愈舒缓 / 心理温和共情",
        "description": "Channel C 专属配乐。针对 -25.1 LUFS 轻柔大动态纯钢琴进行线性增益补偿，使其温暖包裹画外音而不被完全掩埋。",
        "tuning": {
            "short": {
                "bgm_gain": 0.58,
                "highpass_hz": 80.0,
                "notch_hz": 2500.0,
                "notch_q": 1.0,
                "notch_gain_db": -2.0,
            },
            "long": {
                "bgm_gain": 0.62,
                "highpass_hz": 80.0,
                "notch_hz": 2500.0,
                "notch_q": 1.0,
                "notch_gain_db": -2.5,
                "bgm_crossfade_sec": 6.0,
            },
        },
    },
]


def get_catalog() -> List[Dict[str, Any]]:
    return BGM_CATALOG


def resolve_bgm_file(rel_path: str) -> Optional[str]:
    """Check both direct path and alternative path relative to repo root."""
    for root in (REPO_ROOT, os.getcwd()):
        cand = os.path.join(root, rel_path)
        if os.path.isfile(cand):
            return cand
    return None


def is_compliant_bgm(bgm_path: str) -> bool:
    """Verify whether a BGM file belongs to the certified YouTube Audio Library catalog."""
    if not bgm_path:
        return False
    p = bgm_path.lower().replace("-", "_").replace(" ", "_").replace("'", "")
    safe_keys = (
        "space_walk",
        "night_snow",
        "angels_dream",
        "a_caring_friend",
        "caring_friend",
        "default.mp3",
    )
    return any(k in p for k in safe_keys)


def get_bgm_item_for_path_or_id(bgm_path_or_id: str) -> Optional[Dict[str, Any]]:
    if not bgm_path_or_id:
        return None
    norm = bgm_path_or_id.lower().replace("-", "_").replace(" ", "_").replace("'", "")
    for item in BGM_CATALOG:
        cand_id = item["id"].lower().replace("-", "_")
        cand_file = os.path.basename(item["file"]).lower().replace("-", "_").replace("'", "")
        cand_name = item["name"].lower().replace("-", "_").replace("'", "")
        if (
            norm == cand_id
            or cand_id in norm
            or norm in cand_id
            or norm in cand_file
            or cand_file in norm
            or norm in cand_name
        ):
            return item
    return None


def get_tuning_for_bgm(bgm_path_or_id: str, preset_name: str = "short") -> Dict[str, Any]:
    """Return the calibrated acoustic mastering overrides (gain, notch, filters) for a specific track."""
    item = get_bgm_item_for_path_or_id(bgm_path_or_id)
    if not item or "tuning" not in item:
        return {}
    p_key = "long" if "long" in str(preset_name).lower() else "short"
    return dict(item["tuning"].get(p_key) or item["tuning"].get("short") or {})


def get_channel_default_bgm(channel_profile: str) -> Dict[str, Any]:
    """Find the dedicated BGM for a channel profile (email or handle)."""
    norm = (channel_profile or "").strip().lower()
    for item in BGM_CATALOG:
        ch = (item.get("channel_profile") or "").lower()
        name = (item.get("channel_name") or "").lower()
        if norm in ch or ch in norm or norm in name:
            return item
    return BGM_CATALOG[1]  # Default: Night Snow


def detect_channel_profile_for_project(project_dir: str) -> Optional[str]:
    """Identify which channel partition this project belongs to."""
    p = os.path.abspath(project_dir)
    for part in p.split(os.sep):
        if is_channel_key(part):
            return part
    return None


def recommend_bgm(project_dir: str) -> Dict[str, Any]:
    """Return the channel-tailored BGM and compliance status for the project."""
    project_dir = os.path.abspath(project_dir)
    manifest = load_manifest(project_dir)

    slug = str(manifest.project_slug or "")
    title = str(manifest.title or "")
    current_bgm = (manifest.audio or {}).get("bgm", "")

    # Channel-specific routing
    channel_profile = detect_channel_profile_for_project(project_dir)
    if channel_profile:
        winner = get_channel_default_bgm(channel_profile)
        rationale = (
            f"根据目标频道【{winner.get('channel_name')}】({channel_profile}) 的主题定位，"
            f"推荐使用专属官方认证配乐【{winner['name']}】({winner['mood']})。"
        )
    else:
        winner = BGM_CATALOG[1]  # Night Snow baseline
        rationale = (
            "通用工程未检测到物理分舱频道，默认推荐官方基线配乐【Night Snow - Asher Fulero】。"
        )

    return {
        "project_slug": slug,
        "title": title,
        "channel_profile": channel_profile,
        "recommended_id": winner["id"],
        "recommended_name": winner["name"],
        "recommended_file": winner["file"],
        "duration_sec": winner["duration_sec"],
        "bpm": winner["bpm"],
        "spectral_centroid_hz": winner["spectral_centroid_hz"],
        "mood": winner["mood"],
        "rationale": rationale,
        "current_bgm": current_bgm,
        "is_compliant": is_compliant_bgm(current_bgm),
    }


def apply_bgm_to_manifest(project_dir: str, bgm_path_or_id: Optional[str] = None) -> str:
    """Set the manifest audio.bgm to an authorized safe BGM."""
    project_dir = os.path.abspath(project_dir)
    manifest = load_manifest(project_dir)
    manifest_file = find_manifest_path(project_dir) or os.path.join(project_dir, "manifest.json")

    target_file = None
    if bgm_path_or_id:
        item = get_bgm_item_for_path_or_id(bgm_path_or_id)
        if item:
            target_file = item["file"]

    if not target_file:
        rec = recommend_bgm(project_dir)
        target_file = rec["recommended_file"]

    manifest.audio = manifest.audio or {}
    manifest.audio["bgm"] = target_file
    manifest.save(manifest_file)
    return target_file


def format_decision_matrix(rec: Dict[str, Any]) -> str:
    lines = [
        "================================================================================",
        "          4 频道专属 BGM 曲库与声学调优规约 (YouTube Audio Library Certified)",
        "================================================================================",
        f"项目 Slug   : {rec['project_slug']}",
        f"项目标题   : {rec['title']}",
        f"所属频道   : {rec.get('channel_profile') or '(未分区/通用)'}",
        f"当前配置   : {rec['current_bgm'] or '(未配置)'}",
        f"合规状态   : {'[✓ 官方安全 BGM]' if rec.get('is_compliant') else '[! 需重置为官方 BGM]'}",
        "--------------------------------------------------------------------------------",
        f"★ 频道专属推荐 : {rec['recommended_name']}",
        f"   文件路径     : {rec['recommended_file']}",
        f"   推荐决策理由 : {rec['rationale']}",
        "--------------------------------------------------------------------------------",
        "4 频道专属配乐与声学调优矩阵:",
    ]
    for b in BGM_CATALOG:
        is_cur = ">>> [当前使用]" if rec.get("current_bgm") and (b["id"] in rec["current_bgm"].lower() or b["file"] == rec["current_bgm"]) else "    [频道专属]"
        tuning = b["tuning"]["long"] if "long" in b.get("channel_name", "").lower() else b["tuning"]["short"]
        lines.append(f"{is_cur} 【{b['channel_name']}】: {b['name']} (ID: {b['id']})")
        lines.append(f"         文件: {b['file']} | {b['bpm']} BPM | {b['duration_sec']}s")
        lines.append(f"         原始响度: {b['raw_i_lufs']} LUFS -> 调优 Gain: {tuning['bgm_gain']} (Notch: {tuning['notch_gain_db']} dB @ {tuning['notch_hz']}Hz)")
        lines.append(f"         基调: {b['mood']}")
    lines.append("================================================================================")
    return "\n".join(lines)
