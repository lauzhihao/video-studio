#!/usr/bin/env python3
"""
tools/pipeline_tracker.py — 流水线生产阶段与进度日志跟踪器

供自主巡航 Agent 与定时调度系统使用：
1. 在项目目录内维护 pipeline_state.json（结构化机器可读）与 PROGRESS.md（人类与接手 Agent 速览）；
2. 记录各 Phase（0~8）的执行状态、耗时、核心产物、校验指标与错误日志；
3. 支持接手 Agent 在项目中断时 1 秒内定位卡点、已完成资产与下一步执行动作。
"""

import os
import sys
import json
import argparse
from pathlib import Path
from datetime import datetime, timezone, timedelta


def _is_channel_key(name: str) -> bool:
    root = Path(__file__).resolve().parent.parent
    return "@" in name or (root / "registry" / "channels" / f"{name}.json").is_file()

LOCAL_TZ = timezone(timedelta(hours=8))

STANDARD_PHASES = [
    "Phase 0: TOPIC_RESEARCH",
    "Phase 1: ACADEMIC_DOSSIER",
    "Phase 2: SCRIPT_AND_LINTER",
    "Phase 3: TTS_SYNTHESIS",
    "Phase 4: VISUAL_GENERATION",
    "Phase 5: MEDIA_PREPARATION_AND_ASSEMBLY",
    "Phase 6: AUDIO_AND_SUBTITLES",
    "Phase 7: QA_COVER_AND_REVIEW",
    "Phase 8: PUBLISH_AND_CLOSE"
]

# Older phase events remain historical records; they cannot prove that a new
# composite stage or an approval gate completed.

def _normalize_phase_labels(state: dict) -> dict:
    phases = state.setdefault("phases", {})
    for phase in STANDARD_PHASES:
        phases.setdefault(phase, {"status": "PENDING", "updated_at": None, "details": {}})
    if state.get("status") == "COMPLETED":
        pending = [phase for phase in STANDARD_PHASES
                   if phases[phase].get("status") != "COMPLETED"]
        if pending:
            state["current_phase"] = pending[0]
            status = phases[pending[0]].get("status")
            state["status"] = status if status in ("WAIT_GO", "WAIT_APPROVAL") else "IN_PROGRESS"
    return state

def get_now_str():
    return datetime.now(LOCAL_TZ).strftime("%Y-%m-%d %H:%M:%S")

def init_or_load_state(project_dir: Path) -> dict:
    state_file = project_dir / "pipeline_state.json"
    if state_file.exists():
        try:
            with open(state_file, "r", encoding="utf-8") as f:
                return _normalize_phase_labels(json.load(f))
        except Exception:
            pass

    slug = project_dir.name
    # 尝试从 manifest.json 读取基础信息
    manifest_file = project_dir / "manifest.json"
    channel_profile = "unknown"
    title = slug
    fmt = "standard"
    if manifest_file.exists():
        try:
            with open(manifest_file, "r", encoding="utf-8") as f:
                m = json.load(f)
                channel_profile = (
                    m.get("channel_profile")
                    or m.get("publish_profile")
                    or (m.get("publish") or {}).get("profile")
                    or channel_profile
                )
                if channel_profile == "unknown" and _is_channel_key(project_dir.parent.name):
                    channel_profile = project_dir.parent.name
                title = m.get("title") or m.get("topic", title)
                fmt = m.get("format", fmt)
        except Exception:
            pass

    state = {
        "project_slug": slug,
        "channel_profile": channel_profile,
        "format": fmt,
        "title": title,
        "current_phase": STANDARD_PHASES[0],
        "status": "IN_PROGRESS",
        "created_at": get_now_str(),
        "last_updated_at": get_now_str(),
        "last_error": None,
        "phases": {p: {"status": "PENDING", "updated_at": None, "details": {}} for p in STANDARD_PHASES}
    }
    return state

def save_state(project_dir: Path, state: dict):
    state = _normalize_phase_labels(state)
    state_file = project_dir / "pipeline_state.json"
    state["last_updated_at"] = get_now_str()
    with open(state_file, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)

    # 同步生成 PROGRESS.md
    md_file = project_dir / "PROGRESS.md"
    lines = [
        f"# 🎬 项目生产进度台账 (Pipeline Progress Log)",
        f"",
        f"- **项目 Slug**: `{state.get('project_slug')}`",
        f"- **目标频道**: `{state.get('channel_profile')}` ({state.get('format', 'standard')})",
        f"- **项目主题**: {state.get('title')}",
        f"- **当前执行阶段**: **{state.get('current_phase')}**",
        f"- **整体状态**: `{state.get('status')}`",
        f"- **最近更新时间**: {state.get('last_updated_at')}",
        f"",
        f"---",
        f"",
        f"## 📋 各阶段执行明细",
        f"",
        f"| 阶段 | 状态 | 更新时间 | 核心产物 / 备注 |",
        f"| :--- | :---: | :---: | :--- |"
    ]

    for p, info in state.get("phases", {}).items():
        st = info.get("status", "PENDING")
        st_icon = "✅" if st == "COMPLETED" else ("🔄" if st == "IN_PROGRESS" else ("❌" if st == "FAILED" else "⏳"))
        up = info.get("updated_at") or "-"
        details = info.get("details", {})
        det_str = ", ".join(f"{k}: {v}" for k, v in details.items() if v is not None) if isinstance(details, dict) else str(details)
        if not det_str:
            det_str = "-"
        lines.append(f"| {p} | {st_icon} `{st}` | {up} | {det_str} |")

    if state.get("last_error"):
        lines.extend([
            f"",
            f"---",
            f"",
            f"## ⚠️ 中断 / 异常记录",
            f"```text",
            str(state.get("last_error")),
            f"```",
            f"> **接手提示**: 请优先阅读上述错误上下文，定位问题并修复后继续推进后续未完成阶段。"
        ])

    with open(md_file, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")

def update_phase(project_dir: Path, phase_name: str, status: str, details: dict = None, error: str = None):
    state = init_or_load_state(project_dir)
    # Historical names are retained as events, not converted into approval evidence.
    matched_phase = None
    for p in STANDARD_PHASES:
        if phase_name.lower() in p.lower():
            matched_phase = p
            break
    if not matched_phase:
        matched_phase = phase_name

    if matched_phase not in state["phases"]:
        state["phases"][matched_phase] = {}

    state["phases"][matched_phase]["status"] = status
    state["phases"][matched_phase]["updated_at"] = get_now_str()
    if details:
        state["phases"][matched_phase]["details"] = details

    if status == "PENDING" and matched_phase in STANDARD_PHASES:
        state["current_phase"] = matched_phase
        state["status"] = "IN_PROGRESS"
    elif status == "IN_PROGRESS":
        state["current_phase"] = matched_phase
        state["status"] = "IN_PROGRESS"
    elif status in ("WAIT_GO", "WAIT_APPROVAL"):
        state["current_phase"] = matched_phase
        state["status"] = status
    elif status == "FAILED":
        state["current_phase"] = matched_phase
        state["status"] = "INTERRUPTED"
        state["last_error"] = error
    elif status == "COMPLETED":
        # A historical/custom event is not proof that the current workflow is done.
        if matched_phase in STANDARD_PHASES:
            pending = [phase for phase in STANDARD_PHASES
                       if state["phases"].get(phase, {}).get("status") != "COMPLETED"]
            if pending:
                state["current_phase"] = pending[0]
                next_status = state["phases"][pending[0]].get("status")
                state["status"] = next_status if next_status in ("WAIT_GO", "WAIT_APPROVAL") else "IN_PROGRESS"
            else:
                state["current_phase"] = STANDARD_PHASES[-1]
                state["status"] = "COMPLETED"

    save_state(project_dir, state)
    print(f"[OK] 成功更新阶段 {matched_phase} 状态为 {status}")

def show_status(project_dir: Path):
    state = init_or_load_state(project_dir)
    print(f"=== 项目进度: {state.get('project_slug')} ===")
    print(f"频道: {state.get('channel_profile')} | 格式: {state.get('format')}")
    print(f"标题: {state.get('title')}")
    print(f"当前阶段: {state.get('current_phase')} ({state.get('status')})")
    print(f"最近更新: {state.get('last_updated_at')}")
    if state.get("last_error"):
        print(f"⚠️ 最近错误: {state.get('last_error')}")
    print("阶段明细:")
    for p, info in state.get("phases", {}).items():
        print(f"  - {p}: {info.get('status')} ({info.get('updated_at') or '未开始'})")

def main():
    parser = argparse.ArgumentParser(description="流水线生产阶段与进度日志跟踪器")
    parser.add_argument("--project", required=True, help="项目目录路径")
    parser.add_argument("--phase", help="当前阶段的编号或名称片段（如 0、TTS_SYNTHESIS、VISUAL_GENERATION）")
    parser.add_argument("--status", choices=["PENDING", "IN_PROGRESS", "COMPLETED", "FAILED", "WAIT_GO", "WAIT_APPROVAL"], default="IN_PROGRESS")
    parser.add_argument("--details", help="JSON 格式的产物或自检指标详情")
    parser.add_argument("--error", help="异常报错信息")
    parser.add_argument("--show", action="store_true", help="打印当前项目进度")
    args = parser.parse_args()

    project_dir = Path(args.project).resolve()
    if not project_dir.exists():
        print(f"[ERROR] 项目目录不存在: {project_dir}", file=sys.stderr)
        sys.exit(1)

    if args.show:
        show_status(project_dir)
        sys.exit(0)

    if not args.phase:
        print("[ERROR] 必须提供 --phase 参数或使用 --show 查看状态", file=sys.stderr)
        sys.exit(1)

    details = None
    if args.details:
        try:
            details = json.loads(args.details)
        except Exception:
            details = {"notes": args.details}

    update_phase(project_dir, args.phase, args.status, details=details, error=args.error)

if __name__ == "__main__":
    main()
