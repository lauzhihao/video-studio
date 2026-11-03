"""
daily_status.py - read-only board of one production day across every channel
(``python3 -m studio daily [--date YYYYMMDD]``).

For each ``registry/channels/<profile>.json`` it lists the projects under
``projects/<profile>/<date>-*`` and reads the stage from the files each ``studio``
command leaves behind:

    script    script_en.txt / script_bilingual.md, or narration in manifest clips
    clips     clips/clip{N}.mp4 present for every shot
    stitch    out/final_stitched.mp4
    sr        out/final_1080p_raw.mp4 (video) / assets/sr/ (image)
    cards     out/subtitle_cards.json
    master    out/master_audio.wav
    final     out/final_1080p_en.mp4
    publish   publish/youtube_metadata.json publication_status (DRAFT / SCHEDULED / PUBLISHED)

A stage whose file is older than a file it is built from is reported ``stale``
(e.g. a final burned before the latest master). Channels with no project that day
show ``missing``. The Flow lock holder (studio/flow_driver.js) is printed too.

It also prints a warn-only repo hygiene line: files that git has never seen under
tools/ studio/ scratch/ or as a repo-root *.py / *.vtt (``git ls-files --others
--exclude-standard``). Those are usually one-off scripts; see AGENT-ENTRY.md
"工程文件纪律". The check never changes the exit code. Nothing is written.
"""

from __future__ import annotations

import glob
import json
import os
import subprocess
from datetime import datetime
from typing import Any, Dict, List, Optional

from studio.manifest import REPO_ROOT, ManifestError, find_clip_video, load_manifest

CHANNELS_DIR = os.path.join(REPO_ROOT, "registry", "channels")
PROJECTS_DIR = os.path.join(REPO_ROOT, "projects")
FLOW_LOCK = os.path.join(REPO_ROOT, "registry", "flow_generation.lock")

HYGIENE_PATHSPECS = ("tools", "studio", "scratch", ":(glob)*.py", ":(glob)*.vtt")

STAGES = ("script", "clips", "stitch", "sr", "cards", "master", "final", "publish")


def _mtime(path: str) -> Optional[float]:
    try:
        return os.path.getmtime(path)
    except OSError:
        return None


def _read_json(path: str) -> Dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def project_status(project_dir: str) -> Dict[str, Any]:
    """Stage -> {"state": done|todo|stale|partial, "detail": str} for one project."""
    out: Dict[str, Dict[str, Any]] = {}
    p = lambda *rel: os.path.join(project_dir, *rel)  # noqa: E731
    try:
        manifest = load_manifest(project_dir)
    except (ManifestError, FileNotFoundError, ValueError) as exc:
        return {"slug": os.path.basename(project_dir), "error": f"manifest: {exc}", "stages": {}}

    shots = manifest.shots
    has_script = any(os.path.isfile(p(f)) for f in ("script_en.txt", "script_bilingual.md")) \
        or any((s.vo_en or s.spoken_en) for s in shots)
    out["script"] = {"state": "done" if has_script else "todo", "detail": f"{len(shots)} shots"}

    clip_times = [_mtime(c) for c in (find_clip_video(project_dir, s.id) for s in shots) if c]
    clip_times = [t for t in clip_times if t is not None]
    n_clips = len(clip_times)
    out["clips"] = {"state": "done" if shots and n_clips == len(shots) else ("partial" if n_clips else "todo"),
                    "detail": f"{n_clips}/{len(shots)}"}
    newest_clip = max(clip_times) if clip_times else None

    def stage(name: str, path: str, upstream: List[Optional[float]], detail: str = "") -> Optional[float]:
        t = _mtime(path)
        if t is None:
            out[name] = {"state": "todo", "detail": detail}
            return None
        older_than = [u for u in upstream if u is not None and u > t + 1.0]
        out[name] = {"state": "stale" if older_than else "done", "detail": detail}
        return t

    t_stitch = stage("stitch", p("out", "final_stitched.mp4"), [newest_clip])
    if manifest.asset_type == "video":
        t_sr = stage("sr", p("out", "final_1080p_raw.mp4"), [t_stitch])
    else:
        sr_files = glob.glob(p("assets", "sr", "*"))
        t_sr = max((_mtime(f) or 0.0) for f in sr_files) if sr_files else None
        out["sr"] = {"state": "done" if sr_files else "todo", "detail": f"{len(sr_files)} images"}
    t_cards = stage("cards", p("out", "subtitle_cards.json"), [])
    t_master = stage("master", p("out", "master_audio.wav"), [t_stitch if manifest.asset_type == "video" else None])
    stage("final", p("out", "final_1080p_en.mp4"), [t_sr, t_cards, t_master])

    meta = _read_json(p("publish", "youtube_metadata.json"))
    if meta:
        status = str(meta.get("publication_status") or "DRAFT")
        sched = meta.get("schedule") if isinstance(meta.get("schedule"), dict) else None
        detail = status
        if sched:
            detail += f" {sched.get('local')} {sched.get('timezone')} (Asia/Shanghai {sched.get('asia_shanghai')})"
        if meta.get("video_url"):
            detail += f" {meta['video_url']}"
        out["publish"] = {"state": "done" if status in ("PUBLISHED", "SCHEDULED") else "partial", "detail": detail}
    else:
        out["publish"] = {"state": "todo", "detail": ""}
    return {"slug": os.path.basename(project_dir), "asset_type": manifest.asset_type, "stages": out}


def repo_hygiene() -> List[str]:
    """Untracked, not-ignored files where one-off scripts pile up (read-only, warn-only).

    Paths deeper than two components are folded to ``<a>/<b>/`` so a new package
    shows as one entry. Returns [] when git is unavailable.
    """
    try:
        res = subprocess.run(
            ["git", "-C", REPO_ROOT, "ls-files", "--others", "--exclude-standard", "--", *HYGIENE_PATHSPECS],
            capture_output=True, text=True, timeout=15, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if res.returncode != 0:
        return []
    folded: List[str] = []
    for line in res.stdout.splitlines():
        parts = line.strip().split("/")
        if not parts or not parts[0]:
            continue
        entry = "/".join(parts[:2]) + "/" if len(parts) > 2 else "/".join(parts)
        if entry not in folded:
            folded.append(entry)
    return folded


def daily_status(date: Optional[str] = None) -> Dict[str, Any]:
    date = date or datetime.now().strftime("%Y%m%d")
    channels: List[Dict[str, Any]] = []
    for cfg_path in sorted(glob.glob(os.path.join(CHANNELS_DIR, "*.json"))):
        cfg = _read_json(cfg_path)
        profile = os.path.splitext(os.path.basename(cfg_path))[0]
        projects = sorted(d for d in glob.glob(os.path.join(PROJECTS_DIR, profile, f"{date}-*")) if os.path.isdir(d))
        channels.append({
            "profile": profile,
            "name": cfg.get("channel_name") or "",
            "format": cfg.get("format") or "",
            "projects": [project_status(d) for d in projects],
        })
    lock = _read_json(FLOW_LOCK) if os.path.isfile(FLOW_LOCK) else None
    return {"date": date, "channels": channels, "flow_lock": lock, "unregistered": repo_hygiene()}


_MARK = {"done": "+", "todo": ".", "stale": "!", "partial": "~"}


def format_daily(board: Dict[str, Any]) -> str:
    lines = [f"[*] production day {board['date']}   legend: + done  ~ partial  ! stale (older than its input)  . todo"]
    lock = board.get("flow_lock")
    lines.append(f"    Flow lock: {lock.get('project')} pid {lock.get('pid')} since {lock.get('started_at')}" if lock
                 else "    Flow lock: free")
    for ch in board["channels"]:
        head = f"  {ch['name'] or ch['profile']} [{ch['format'] or '?'}] {ch['profile']}"
        if not ch["projects"]:
            lines.append(f"{head}: missing")
            continue
        lines.append(head)
        for proj in ch["projects"]:
            if proj.get("error"):
                lines.append(f"    {proj['slug']}: {proj['error']}")
                continue
            st = proj["stages"]
            bar = " ".join(f"{_MARK[st[s]['state']]}{s}" for s in STAGES if s in st)
            lines.append(f"    {proj['slug']}")
            lines.append(f"      {bar}")
            extra = [f"clips {st['clips']['detail']}"]
            if st.get("publish", {}).get("detail"):
                extra.append(st["publish"]["detail"])
            lines.append(f"      {'  |  '.join(extra)}")
    stray = board.get("unregistered") or []
    if stray:
        shown = ", ".join(stray[:12]) + (f" 等共 {len(stray)} 项" if len(stray) > 12 else "")
        lines.append(f"[!] 未登记文件(疑似一次性脚本): {shown}。一次性脚本放会话 scratchpad；"
                     "要保留的先按 AGENT-ENTRY 工程文件纪律登记并 git add 具体路径。")
    return "\n".join(lines)


__all__ = ["STAGES", "daily_status", "format_daily", "project_status", "repo_hygiene"]
