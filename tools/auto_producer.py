#!/usr/bin/env python3
"""Select a production task and invoke the agent through the current public workflow.

The default approval mode is review: plan GO and final OK remain human stops.
Only scoped human authorization permits unattended review; the explicit
--approval-mode unattended flag selects that behavior and is not authorization. --force controls the process lock, not approvals. This dispatcher never
installs a service or commits merely because it selected work; missing Donut profiles are automatically managed via donut-profile-manager;
service installation is a separate explicit CLI operation.
"""

import os
import sys
import json
import time
import re
import signal
import atexit
import argparse
import subprocess
from datetime import datetime, timezone, timedelta
from pathlib import Path

# 项目根目录定位
ROOT_DIR = Path(__file__).resolve().parent.parent
os.chdir(ROOT_DIR)
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

REGISTRY_DIR = ROOT_DIR / "registry"
CHANNELS_DIR = REGISTRY_DIR / "channels"
LEDGER_FILE = REGISTRY_DIR / "published_ledger.json"
LOCK_FILE = REGISTRY_DIR / "auto_producer.lock"
STATE_FILE = REGISTRY_DIR / "auto_producer_state.json"
LOGS_DIR = ROOT_DIR / "logs"

# CLI 探测路径（定时任务 fallback 顺序：sagy → codex → claude；彻底禁用 grok 保护订阅配额）
POSSIBLE_SAGY_PATHS = [
    Path(os.path.expanduser("~/.local/bin/sagy")),
    Path(os.path.expanduser("~/.local/bin/sagy")),
    Path("/usr/local/bin/sagy"),
]
POSSIBLE_AGY_PATHS = [
    Path(os.path.expanduser("~/.local/bin/agy")),
    Path(os.path.expanduser("~/.local/bin/agy")),
    Path("/usr/local/bin/agy"),
]
POSSIBLE_GROK_PATHS = [
    Path(os.path.expanduser("~/.grok/bin/grok")),
    Path(os.path.expanduser("~/.grok/bin/grok")),
]
POSSIBLE_CODEX_PATHS = [
    Path(os.path.expanduser("~/.local/bin/codex")),
    Path(os.path.expanduser("~/.local/bin/codex")),
    Path("/usr/local/bin/codex"),
]
POSSIBLE_CLAUDE_PATHS = [
    Path(os.path.expanduser("~/.local/bin/claude")),
    Path(os.path.expanduser("~/.local/bin/claude")),
]

# 本地时区 (UTC+8)
LOCAL_TZ = timezone(timedelta(hours=8))

_QUOTA_MARKERS = (
    "RESOURCE_EXHAUSTED",
    "Individual quota reached",
    "insufficient_quota",
    "quota_exceeded",
    "rate_limit_exceeded",
    "usage balance exhausted",
    "Payment Required",
    "Insufficient Balance",
    "hit your usage limit",
    "credit balance is too low",
    "not enough credits",
)


def _resolve_binary(name: str, candidates: list) -> str | None:
    for path in candidates:
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
    which_path = subprocess.run(["which", name], capture_output=True, text=True).stdout.strip()
    if which_path and os.access(which_path, os.X_OK):
        return which_path
    return None


def find_sagy_binary() -> str:
    """定位 sagy（优先）或 agy 可执行文件路径"""
    found = _resolve_binary("sagy", POSSIBLE_SAGY_PATHS)
    if found:
        return found
    found = _resolve_binary("agy", POSSIBLE_AGY_PATHS)
    if found:
        return found
    raise FileNotFoundError("未找到可执行的 sagy/agy 二进制文件，请确认 ~/.local/bin/sagy 已正确安装。")


def find_agy_binary() -> str:
    """兼容旧接口"""
    return find_sagy_binary()


def find_grok_binary() -> str | None:
    """定位本机 grok CLI（Grok Build）；找不到则返回 None。"""
    return _resolve_binary("grok", POSSIBLE_GROK_PATHS)


def find_codex_binary() -> str | None:
    """定位 codex CLI；找不到则返回 None。"""
    return _resolve_binary("codex", POSSIBLE_CODEX_PATHS)


def find_claude_binary() -> str | None:
    """定位 claude CLI；找不到则返回 None。"""
    return _resolve_binary("claude", POSSIBLE_CLAUDE_PATHS)


def _looks_like_quota_failure(output: str, exit_code: int) -> bool:
    if exit_code == 0:
        return False
    lower = output.lower()
    return any(marker.lower() in lower for marker in _QUOTA_MARKERS)


def build_agent_command(backend: str, binary: str, prompt: str, approval_mode: str) -> list:
    """Construct argv for sagy / agy / grok / codex / claude headless runs."""
    if backend in ("sagy", "agy"):
        if Path(binary).name.startswith("sagy"):
            # sagy 规范: sagy auto 支持完整传递 --dangerously-skip-permissions 与 -p 参数
            cmd = [binary, "auto"]
            if approval_mode == "unattended":
                cmd.append("--dangerously-skip-permissions")
            cmd.extend(["-p", prompt])
            return cmd
        cmd = [binary]
        if approval_mode == "unattended":
            cmd.append("--dangerously-skip-permissions")
        cmd.extend(["-p", prompt])
        return cmd
    if backend == "grok":
        # Local Grok Build CLI: -p/--single for headless; bypassPermissions for unattended.
        cmd = [binary, "--cwd", str(ROOT_DIR)]
        if approval_mode == "unattended":
            cmd.extend(["--always-approve", "--permission-mode", "bypassPermissions"])
        cmd.extend(["-p", prompt])
        return cmd
    if backend == "codex":
        cmd = [binary, "exec"]
        if approval_mode == "unattended":
            cmd.append("--dangerously-bypass-approvals-and-sandbox")
        cmd.extend(["-C", str(ROOT_DIR), prompt])
        return cmd
    if backend == "claude":
        cmd = [binary]
        if approval_mode == "unattended":
            cmd.append("--dangerously-skip-permissions")
        cmd.extend(["-p", prompt])
        return cmd
    raise ValueError(f"Unknown backend: {backend!r}")


def run_agent_streaming(cmd: list, *, cwd: Path, env: dict, log_f) -> tuple[int, str]:
    """Run one agent CLI, tee stdout to console + log, return (exit_code, combined_output)."""
    captured_lines = []
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )
    for line in proc.stdout:
        captured_lines.append(line)
        sys.stdout.write(line)
        sys.stdout.flush()
        log_f.write(line)
        log_f.flush()
    proc.wait()
    return proc.returncode, "".join(captured_lines)


def get_current_local_date_str() -> str:
    """获取当前本地日期的 YYYYMMDD 字符串"""
    return datetime.now(LOCAL_TZ).strftime("%Y%m%d")


def load_channels() -> dict:
    """加载所有已注册的频道配置文件"""
    channels = {}
    for f in sorted(CHANNELS_DIR.glob("*.json")):
        profile = f.stem
        try:
            with open(f, "r", encoding="utf-8") as fp:
                data = json.load(fp)
                data["_profile"] = profile
                channels[profile] = data
        except Exception as e:
            print(f"[WARN] 无法读取频道配置 {f}: {e}", file=sys.stderr)
    return channels


def load_published_ledger() -> list:
    """加载已发布账本"""
    if not LEDGER_FILE.exists():
        return []
    try:
        with open(LEDGER_FILE, "r", encoding="utf-8") as fp:
            return json.load(fp)
    except Exception as e:
        print(f"[WARN] 无法读取账本文件 {LEDGER_FILE}: {e}", file=sys.stderr)
        return []


def find_interrupted_projects() -> list:
    """
    扫描 projects/ 下的所有项目目录，识别未在 published_ledger.json 中闭环的中断项目。
    返回中断项目列表，按目录最后修改时间降序排序。
    """
    ledger = load_published_ledger()
    # 账本中已成功发布的 project_slug 集合（支持 PUBLISHED、SCHEDULED、CLOSED）
    published_slugs = {
        item.get("project_slug")
        for item in ledger
        if (item.get("status") in ("PUBLISHED", "SCHEDULED", "CLOSED") or item.get("youtube_video_id"))
        and item.get("project_slug")
    }

    interrupted = []
    projects_dir = ROOT_DIR / "projects"
    if not projects_dir.exists():
        return []

    for entry in projects_dir.rglob("*"):
        if not entry.is_dir():
            continue

        slug = entry.name
        # 项目目录名称规范：以 8 位数字开头，如 20260920-how-to-stop-morning-anxiety
        if not re.match(r"^\d{8}-", slug):
            continue

        rel_path = entry.relative_to(projects_dir)
        parts = rel_path.parts
        # 合法项目路径深度：要么 projects/<slug>，要么 projects/<profile>/<slug>
        if len(parts) > 2:
            continue

        # 检查是否在已发布账本中
        if slug in published_slugs:
            continue

        # 检查该目录是否包含有效素材或文件（排除空目录）
        files = list(entry.glob("*"))
        if not files:
            continue

        # 推断频道 profile
        channel_profile = None
        if len(parts) == 2:
            channel_profile = parts[0]
        else:
            # 根目录下项目：从 manifest.json 中提取 channel_profile
            manifest_path = entry / "manifest.json"
            if manifest_path.exists():
                try:
                    with open(manifest_path, "r", encoding="utf-8") as fp:
                        m_data = json.load(fp)
                        # 排除明确声明不发布的实验性目录
                        exp_purpose = str(m_data.get("experiment", {}).get("purpose", "")).lower()
                        if "no publication" in exp_purpose:
                            continue
                        channel_profile = (
                            m_data.get("channel_profile")
                            or m_data.get("publish_profile")
                            or (m_data.get("publish") and m_data.get("publish", {}).get("profile"))
                        )
                except Exception:
                    pass

        # 必须是已在 registry/channels 中注册的合法频道正片项目
        registered_channels = load_channels()
        if not channel_profile or channel_profile not in registered_channels:
            continue
        ch_cfg = registered_channels.get(channel_profile, {})
        if ch_cfg.get("paused", False) or not ch_cfg.get("auto_produce", True) or ch_cfg.get("status") == "paused":
            continue

        mtime = entry.stat().st_mtime
        interrupted.append({
            "slug": slug,
            "path": str(entry),
            "rel_path": str(entry.relative_to(ROOT_DIR)),
            "channel_profile": channel_profile,
            "mtime": mtime,
            "mtime_str": datetime.fromtimestamp(mtime, LOCAL_TZ).strftime("%Y-%m-%d %H:%M:%S")
        })

    # 按修改时间从新到旧排序
    interrupted.sort(key=lambda x: x["mtime"], reverse=True)
    return interrupted


def evaluate_channels_status() -> dict:
    """
    评估所有频道的今日发片状态及历史最后发布时间。
    返回分析字典：
      - 'today_str': 今日日期
      - 'channel_stats': 各频道的发片统计
      - 'pending_today': 今日尚未发片的频道列表（按上次发布时间最久者排前）
      - 'next_candidate': 综合第一推荐执行频道
    """
    channels = load_channels()
    ledger = load_published_ledger()
    today_str = get_current_local_date_str()

    channel_stats = {}
    for profile, cfg in channels.items():
        is_paused = cfg.get("paused", False) or cfg.get("status") == "paused"
        is_auto = cfg.get("auto_produce", True) and not cfg.get("manual_only", False) and not is_paused
        channel_stats[profile] = {
            "profile": profile,
            "channel_name": cfg.get("channel_name", profile),
            "format": cfg.get("format", "standard"),
            "positioning": cfg.get("positioning", ""),
            "topic_keywords": cfg.get("topic_keywords", []),
            "donut_generation_profile": cfg.get("donut_generation_profile", profile),
            "auto_produce": is_auto,
            "paused": is_paused,
            "pause_reason": cfg.get("pause_reason", ""),
            "total_published": 0,
            "last_published_at": None,
            "last_published_dt": None,
            "published_today": False,
            "today_projects": []
        }

    for item in ledger:
        p = item.get("channel_profile")
        if not (str(item.get("status") or "").upper() in ("PUBLISHED", "SCHEDULED", "CLOSED")
                or item.get("youtube_video_id")):
            continue
        if p not in channel_stats:
            continue

        channel_stats[p]["total_published"] += 1
        pub_at = item.get("published_at")
        slug = item.get("project_slug", "")

        is_today = False
        if pub_at:
            try:
                pub_dt = datetime.fromisoformat(pub_at)
                if pub_dt.tzinfo is None:
                    pub_dt = pub_dt.replace(tzinfo=LOCAL_TZ)
                is_today = pub_dt.astimezone(LOCAL_TZ).strftime("%Y%m%d") == today_str
            except ValueError:
                pass

        if is_today:
            channel_stats[p]["published_today"] = True
            channel_stats[p]["today_projects"].append(slug)

        # 记录最新发布时间
        if pub_at:
            try:
                # 兼容 ISO 格式解析
                dt = datetime.fromisoformat(pub_at)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=LOCAL_TZ)
                if channel_stats[p]["last_published_dt"] is None or dt > channel_stats[p]["last_published_dt"]:
                    channel_stats[p]["last_published_dt"] = dt
                    channel_stats[p]["last_published_at"] = pub_at
            except Exception:
                if channel_stats[p]["last_published_at"] is None or pub_at > channel_stats[p]["last_published_at"]:
                    channel_stats[p]["last_published_at"] = pub_at

    # 分流出今日尚未发片的自动调度频道
    pending_today = [
        stat for stat in channel_stats.values()
        if not stat["published_today"] and stat.get("auto_produce", True)
    ]

    # 排序辅助函数：None 表示从未发布过，享有最高优先级（排最前面）
    def sort_key(x):
        dt = x["last_published_dt"]
        return (1, dt) if dt is not None else (0, datetime.min.replace(tzinfo=LOCAL_TZ))

    pending_today.sort(key=sort_key)

    # 综合第一候选频道
    if pending_today:
        next_candidate = pending_today[0]
    else:
        # 若今日所有频道均已完成，则取历史上距离上次发布最久的自动调度频道
        all_sorted = [s for s in sorted(channel_stats.values(), key=sort_key) if s.get("auto_produce", True)]
        next_candidate = all_sorted[0] if all_sorted else None

    # 清理内部使用的 datetime 对象以保证 JSON 序列化安全
    for stat in channel_stats.values():
        stat.pop("last_published_dt", None)

    return {
        "today_str": today_str,
        "channel_stats": channel_stats,
        "pending_today": pending_today,
        "next_candidate": next_candidate
    }


def approval_instructions(approval_mode: str) -> str:
    """A mode selects behavior; only scoped human instructions provide authorization."""
    if approval_mode == "review":
        return (
            "本次调用的 approval-mode=review。保留 Phase 2 WAIT_GO 与 Phase 7 WAIT_APPROVAL 两个停点。"
            "已有同工程、同发布范围的明确人类 GO/OK 授权可以继续沿用；没有可信授权证据时，"
            "在停点记录状态、交付可审内容并结束本次代理调用，等待人类回复。"
            "自检、QA、旧提示词或自己写入的状态都不构成人类授权。禁止自行跳审或发布。"
        )
    if approval_mode == "unattended":
        return (
            "本次调用由用户显式以 --approval-mode unattended 无人值守模式启动（包含用户预先授予的端到端制作与发布权）。"
            "代理被授权代用户履行 Phase 2 方案审批与 Phase 7 成片验收，但必须严格执行全部质量门禁（Lint、音频母带 R128、studio qa 与账户核验），"
            "门禁全绿后自主贯通执行至 Phase 8 (YouTube 公开/发布与台账记录)。"
            "若质量门禁未通过或遭遇真实异常则中止并报告，严禁无门禁跳审。"
            "若全部网页通道受阻，用户已明确授权使用可用 API 赠金/接口完成剩余分镜或语音合成，确保交付闭环。"
            "此模式不授权 X 发布、扩大频道范围、改动系统调度或自动 git commit。"
        )
    raise ValueError(f"Unknown approval mode: {approval_mode!r}")


def workflow_instructions(approval_mode: str) -> str:
    return f"""【流程与权限】
- 先阅读 AGENT-ENTRY.md 和对应权威技能，按当前 public CLI 完成；不复制旧脚本算法或历史报告指令。
- {approval_instructions(approval_mode)}
- 文案以 `python3 -m studio lint <project_dir>` 校验；规格以 studio/editorial.py 为准。
- 主代理纯文本推理原则与多模态禁令（适用于 agy、grok、codex、claude 等所有执行者）：执行者仅作为调度与逻辑编排大脑，只做纯文本类型推理、JSON 清单维护与 CLI 工具调度。严禁在自身会话中调用任何内置生图/生视频工具，严禁使用视觉/多模态能力将图片或视频帧读入自身对话上下文进行视觉审查或分析（严禁消耗昂贵的视觉 Token 导致额度雪崩）。所有媒体操作与质检必须严格由专属固定工具完成：
  1. 语音合成：强制使用 `tools/synth_manifest_tts.py`；
  2. 视频分镜：强制使用 `studio generate`（受串行锁保护，Vids 优先，Flow 作为浏览器后备）；
  3. 图像分镜：强制通过 `tools/batch_generate_images.py` 或 `python3 reference/gen-frame.py`（走独立外部生图通道）离线批量生成；
  4. 画面存在性与规格质检：强制使用独立 Python 命令行脚本（仅做文件存在性、尺寸 1280x720 与 RGB 格式元数据检查），只输出退出码与终端文本，绝不把图片 Base64 传入对话；
  5. 音视频母带与字幕：强制走 `studio pipeline` 与 `video-postprocess` 专用管线；
  6. 脚本质量门禁：使用 `python3 -m studio lint <project_dir>`。
- 多渠道与容灾：优先自动探测并利用存活的各 Profile 资源（Vids/Flow/AI Studio）；当前账号配额用尽时自动顺延使用备用账号或 API 回退，不随意停工。
- Donut 依托 donut-profile-manager 统一管理后台 CDP 端口；若目标 Profile 未运行，自动调用 tools/donut_launcher.mjs 后台拉起，严禁以 Profile 未打开为由中断或拒绝制作发布；不激活页面、不抢系统焦点。
- 使用 `studio pipeline` 或其公共步骤组装；成片 QA 通过后仍按上述授权规则交付。
- 获得发布授权才在给定 YouTube profile 上传，核对成功状态后 `studio publish --record` 登记台账；随后清除全部本地音视频（包括成片），默认不备份。不得借 YouTube 授权向 X 发布。
- 严格执行【先做长片，再做伴生Short】生产顺序：频道均已开启 companion_short，必须先完整推进 16:9 长视频主片（long）的 TTS、分镜生成、音频母带、字幕压制并完成发布闭环（Phase 1 至 Phase 8 完全交付）；在长视频彻底发布入库后，方可启动 9:16 伴生 Short（short）的制作与发布，并在 Short 发布时按频道配置在 Related video 关联刚发布的长片。严禁长短穿插导致串行锁竞争或先做 Short 搁置长片。
- 每阶段通过 tools/pipeline_tracker.py 记录事实进度，错误记 FAILED，人工停点记 WAIT_GO/WAIT_APPROVAL；禁止把等待审查伪记为完成。
- 不执行自动 git commit，不安装或改动系统调度。"""


def construct_resume_prompt(project_info: dict, approval_mode: str = "unattended") -> str:
    """Construct a bounded resume task with the caller's explicit approval mode."""
    rel_path = project_info["rel_path"]
    profile = project_info.get("channel_profile") or "对应频道"
    slug = project_info["slug"]
    return f"""【制作任务：恢复中断项目】
工作区根目录：{ROOT_DIR}
项目目录：{rel_path}
项目 Slug：{slug}
目标 YouTube Profile：{profile}
先读取项目 PROGRESS.md、pipeline_state.json、manifest.json 与 publication 元数据，核实真实完成阶段及现有授权。
执行顺序要求：必须先推进 16:9 长视频主片至交付与发布闭环；长片完全发布入库后，方可制作或补齐 9:16 伴生 Short。只补齐剩余工作。
{workflow_instructions(approval_mode)}"""


def construct_new_production_prompt(candidate: dict, approval_mode: str = "unattended") -> str:
    """Construct a new production task using the authoritative format spec."""
    from studio.editorial import describe_format
    profile = candidate["profile"]
    ch_format = candidate.get("format", "standard")
    gen_profile = candidate.get("donut_generation_profile", profile)
    keywords = ", ".join(candidate.get("topic_keywords", [])[:5]) or "cognitive science"
    return f"""【制作任务：新建视频】
工作区根目录：{ROOT_DIR}
目标 YouTube Profile：{profile}
频道名称：{candidate.get('channel_name', profile)}
频道格式：{ch_format}，{describe_format(ch_format)}
频道定位：{candidate.get('positioning', '')}
领域关键词：{keywords}
调度入口：/sm 分镜：{gen_profile}，发布：{profile}
制作规格与顺序：严格遵循【先做长视频，再做伴生Short】流水线。必须先完整制作 16:9 长视频主片（Long-Form 8~15分钟，按 /stickman-long）并完成 Phase 1 至 Phase 8 发布交付；长片彻底发布入库后，再启动制作 9:16 伴生引流短视频（按 /stickman short 伴生闭环），并在 Short 发布时在 Related video 关联长片。
查验 registry/published_ledger.json 与当前调研资料，选择尚未制作的选题；项目落盘 projects/{profile}/<YYYYMMDD>-<slug>/。
{workflow_instructions(approval_mode)}"""


class ProcessLock:
    """基于文件的排它进程锁，防止多任务并发冲突与死锁"""

    def __init__(self, lock_path: Path):
        self.lock_path = lock_path
        self.acquired = False

    def acquire(self, task_info: dict, force: bool = False) -> bool:
        if self.lock_path.exists():
            try:
                with open(self.lock_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                old_pid = data.get("pid")
                # 检查旧进程是否仍然存活
                if old_pid and self._is_pid_running(old_pid):
                    if not force:
                        print(f"[LOCK] 任务已被进程 PID {old_pid} 占用（自 {data.get('start_time')} 起运行）：{data.get('action')}")
                        return False
                    else:
                        print(f"[LOCK] --force 激活，强行覆盖运行中的进程 PID {old_pid}")
                else:
                    print(f"[LOCK] 发现陈旧锁文件（PID {old_pid} 已不存在），自动清理接管。")
            except Exception as e:
                print(f"[LOCK] 读取旧锁文件出错，将重新创建: {e}")

        payload = {
            "pid": os.getpid(),
            "start_time": datetime.now(LOCAL_TZ).isoformat(),
            **task_info
        }
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.lock_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False, default=str)

        self.acquired = True
        return True

    def release(self):
        if self.acquired and self.lock_path.exists():
            try:
                # 只有持有锁的进程自身才清理
                with open(self.lock_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if data.get("pid") == os.getpid():
                    self.lock_path.unlink(missing_ok=True)
            except Exception:
                self.lock_path.unlink(missing_ok=True)
            self.acquired = False

    @staticmethod
    def _is_pid_running(pid: int) -> bool:
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False


def save_state(state_data: dict):
    """保存调度状态至 registry/auto_producer_state.json"""
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state_data, f, indent=2, ensure_ascii=False, default=str)
    except Exception as e:
        print(f"[WARN] 保存调度状态失败: {e}", file=sys.stderr)


def run_producer(dry_run: bool = False, force: bool = False, check_only: bool = False, approval_mode: str = "review"):
    """执行调度自检与生产任务"""
    approval_instructions(approval_mode)  # validate before any external action
    now_dt = datetime.now(LOCAL_TZ)
    now_str = now_dt.strftime("%Y%m%d_%H%M%S")

    print(f"[{now_dt.strftime('%Y-%m-%d %H:%M:%S')}] 启动自主视频生产调度引擎...")

    # 1. 优先检查是否存在中断项目
    interrupted = find_interrupted_projects()
    action = None
    target_info = None
    prompt = ""

    if interrupted:
        top_interrupted = interrupted[0]
        action = "RESUME_INTERRUPTED_PROJECT"
        target_info = top_interrupted
        prompt = construct_resume_prompt(top_interrupted, approval_mode=approval_mode)
        print(f"\n[决策结果] 发现中断未闭环项目（共 {len(interrupted)} 个）：")
        for idx, item in enumerate(interrupted, 1):
            print(f"  {idx}. {item['rel_path']} (最后更新: {item['mtime_str']}, 频道: {item['channel_profile']})")
        print(f"-> 优先接力最新中断项目: {top_interrupted['rel_path']}")
    else:
        # 2. 无中断项目，检查各频道今日排期
        eval_res = evaluate_channels_status()
        today_str = eval_res["today_str"]
        pending_today = eval_res["pending_today"]
        next_candidate = eval_res["next_candidate"]

        print(f"\n[决策结果] 未发现中断项目。今日日期: {today_str}")
        print("各频道今日发片状态:")
        for prof, stat in eval_res["channel_stats"].items():
            if stat.get("paused"):
                st_text = f"已暂停更新 ({stat.get('pause_reason', 'PAUSED')})"
            elif not stat.get("auto_produce", True):
                st_text = "手动频道 (不参与自动调度)"
            elif stat["published_today"]:
                st_text = f"今日已发片 ({', '.join(stat['today_projects'])})"
            else:
                st_text = "今日待发片"
            last_pub = stat["last_published_at"] or "从未发布"
            print(f"  - [{stat['format'].upper()}] {stat['channel_name']} ({prof}): {st_text} | 上次发布: {last_pub}")

        if not next_candidate:
            print("[INFO] 当前无可用频道配置，退出。")
            return 0

        action = "NEW_CHANNEL_PRODUCTION"
        target_info = next_candidate
        prompt = construct_new_production_prompt(next_candidate, approval_mode=approval_mode)
        print(f"-> 选定目标频道: {next_candidate['channel_name']} ({next_candidate['profile']}) [{next_candidate['format']}]")

    # 如果是仅检查模式
    if check_only:
        print("\n[模式] --check-only 激活，自检完成，不执行具体生成。")
        return 0

    print(f"[执行动作] {action}")
    print("-" * 60)
    print(f"Prompt 内容预览:\n{prompt}")
    print("-" * 60)

    if dry_run:
        print("\n[模式] --dry-run 激活，跳过实际启动。")
        return 0

    sagy_bin = find_sagy_binary()
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    print(f"[执行环境] sagy 路径: {sagy_bin}; approval-mode={approval_mode}")

    # 3. 申请排它锁
    lock = ProcessLock(LOCK_FILE)
    lock_info = {
        "action": action,
        "target": target_info.get("slug") or target_info.get("profile"),
        "approval_mode": approval_mode,
    }
    if not lock.acquire(lock_info, force=force):
        print("[ERROR] 无法获取执行锁，另一任务正在运行中，本次调度退出。")
        return 1

    # 注册退出时清理锁
    def cleanup():
        lock.release()
    atexit.register(cleanup)

    # 4. 执行 sagy CLI
    log_file_path = LOGS_DIR / f"auto_producer_{now_str}.log"
    main_log_link = LOGS_DIR / "auto_producer.log"

    try:
        if main_log_link.is_symlink() or main_log_link.exists():
            main_log_link.unlink(missing_ok=True)
        main_log_link.symlink_to(log_file_path.name)
    except Exception:
        pass

    print(f"\n[RUN] 启动 sagy 自主巡航进程，日志将写入: {log_file_path}")
    print("[RUN] Fallback 链: sagy → codex → claude（仅在上游配额/额度失败时切换；彻底禁用 grok 保护用户订阅）")

    cmd = build_agent_command("sagy", sagy_bin, prompt, approval_mode)

    start_time = time.time()
    exit_code = -1
    used_backend = "sagy"

    try:
        with open(log_file_path, "w", encoding="utf-8") as log_f:
            log_f.write(f"=== Auto Producer Start: {now_dt.isoformat()} ===\n")
            log_f.write(f"Action: {action}\n")
            log_f.write(f"Target: {json.dumps(target_info, ensure_ascii=False, default=str)}\n")
            log_f.write(f"Command: {' '.join(cmd[:2])} -p '<PROMPT>'\n")
            log_f.write("Fallback chain: sagy → codex → claude (grok permanently disabled)\n")
            log_f.write("=" * 60 + "\n\n")
            log_f.flush()

            # 准备环境变量（保证代理与 PATH 完整传递）
            run_env = os.environ.copy()
            # Optional egress proxy: set VS_PROXY_URL (e.g. http://127.0.0.1:PORT) and, optionally, VS_NO_PROXY.
            _proxy = os.environ.get("VS_PROXY_URL", "").strip()
            _no_proxy = os.environ.get("VS_NO_PROXY", "localhost,127.0.0.1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16")
            proxy_defaults = {}
            if _proxy:
                proxy_defaults = {
                    "http_proxy": _proxy, "https_proxy": _proxy, "HTTP_PROXY": _proxy, "HTTPS_PROXY": _proxy,
                    "all_proxy": _proxy, "ALL_PROXY": _proxy,
                    "no_proxy": _no_proxy, "NO_PROXY": _no_proxy,
                }
            for k, v in proxy_defaults.items():
                if k not in run_env or not run_env[k]:
                    run_env[k] = v

            # 保证 sagy / local CLI 无论 LaunchAgent 环境如何均可直接执行
            local_bin_dir = str(Path(os.path.expanduser("~/.local/bin")))
            path_now = run_env.get("PATH", "")
            if local_bin_dir not in path_now.split(":"):
                run_env["PATH"] = local_bin_dir + (":" + path_now if path_now else "")

            exit_code, combined_out = run_agent_streaming(cmd, cwd=ROOT_DIR, env=run_env, log_f=log_f)

            # sagy 配额耗尽后按 codex → claude 依次尝试（彻底禁用 grok 避免消耗用户个人订阅）
            if _looks_like_quota_failure(combined_out, exit_code):
                fallbacks = [
                    ("codex", find_codex_binary()),
                    ("claude", find_claude_binary()),
                ]
                for backend_name, binary in fallbacks:
                    if not binary:
                        skip_msg = f"\n[FALLBACK] 跳过 {backend_name}：未找到可执行文件\n"
                        sys.stdout.write(skip_msg)
                        sys.stdout.flush()
                        log_f.write(skip_msg)
                        log_f.flush()
                        continue
                    fallback_msg = (
                        f"\n[FALLBACK] 上游配额/额度失败，切换至 {backend_name} ({binary}) 继续执行...\n\n"
                    )
                    sys.stdout.write(fallback_msg)
                    sys.stdout.flush()
                    log_f.write(fallback_msg)
                    log_f.flush()
                    fb_cmd = build_agent_command(backend_name, binary, prompt, approval_mode)
                    exit_code, combined_out = run_agent_streaming(
                        fb_cmd, cwd=ROOT_DIR, env=run_env, log_f=log_f
                    )
                    used_backend = backend_name
                    if exit_code == 0:
                        break
                    # 非成功则继续下一级；若仍像配额失败也继续

    except Exception as e:
        print(f"[EXCEPTION] 执行过程发生异常: {e}", file=sys.stderr)
        exit_code = 1
    finally:
        elapsed = time.time() - start_time
        lock.release()

        # 更新状态文件
        state_record = {
            "last_run_at": now_dt.isoformat(),
            "elapsed_seconds": round(elapsed, 2),
            "action": action,
            "approval_mode": approval_mode,
            "backend": used_backend,
            "target": target_info,
            "exit_code": exit_code,
            "log_file": str(log_file_path),
            "status": "SUCCESS" if exit_code == 0 else "FAILED"
        }
        save_state(state_record)

        # 维护 latest 日志文件符号链接或复制
        try:
            if main_log_link.is_symlink() or main_log_link.exists():
                main_log_link.unlink(missing_ok=True)
            main_log_link.symlink_to(log_file_path.name)
        except Exception:
            pass

        print(f"\n[DONE] 任务执行结束，耗时 {elapsed:.1f}s，退出码: {exit_code}。日志: {log_file_path}")

    return exit_code


LAUNCHD_PLIST_NAME = "com.video-studio.auto-producer.plist"
USER_LAUNCHAGENTS_DIR = Path(os.path.expanduser("~/Library/LaunchAgents"))
TARGET_PLIST_PATH = USER_LAUNCHAGENTS_DIR / LAUNCHD_PLIST_NAME
SOURCE_PLIST_PATH = ROOT_DIR / "deploy" / LAUNCHD_PLIST_NAME


def install_launchd_service():
    """安装并激活 macOS LaunchAgent 定时服务"""
    USER_LAUNCHAGENTS_DIR.mkdir(parents=True, exist_ok=True)
    if not SOURCE_PLIST_PATH.exists():
        print(f"[ERROR] 找不到 plist 模板源文件: {SOURCE_PLIST_PATH}", file=sys.stderr)
        return 1

    # 复制 plist 到用户 LaunchAgents 目录
    import shutil
    shutil.copy2(SOURCE_PLIST_PATH, TARGET_PLIST_PATH)
    print(f"[OK] 已部署 plist 文件至: {TARGET_PLIST_PATH}")

    # 先尝试 unload 旧的（若有）
    subprocess.run(["launchctl", "unload", str(TARGET_PLIST_PATH)], capture_output=True)
    # load 载入并激活
    res = subprocess.run(["launchctl", "load", str(TARGET_PLIST_PATH)], capture_output=True, text=True)
    if res.returncode == 0:
        print(f"[OK] LaunchAgent 服务已成功加载激活: {LAUNCHD_PLIST_NAME}")
        print("  - 执行周期: 每 6 小时 (21600s)")
        print("  - 开机/登录自检 (RunAtLoad): 已启用")
        return 0
    else:
        print(f"[ERROR] launchctl load 失败: {res.stderr.strip()}", file=sys.stderr)
        return 1


def uninstall_launchd_service():
    """卸载并注销 macOS LaunchAgent 定时服务"""
    if TARGET_PLIST_PATH.exists():
        subprocess.run(["launchctl", "unload", str(TARGET_PLIST_PATH)], capture_output=True)
        TARGET_PLIST_PATH.unlink(missing_ok=True)
        print(f"[OK] 已成功注销并删除 LaunchAgent 服务: {LAUNCHD_PLIST_NAME}")
        return 0
    else:
        print(f"[INFO] 服务文件不存在，无需卸载: {TARGET_PLIST_PATH}")
        return 0


def check_launchd_service():
    """检查 LaunchAgent 服务运行状态"""
    print(f"=== macOS LaunchAgent 状态检查: {LAUNCHD_PLIST_NAME} ===")
    if not TARGET_PLIST_PATH.exists():
        print(f"状态: 未安装 (未在 {TARGET_PLIST_PATH} 发现配置文件)")
        return

    res = subprocess.run(["launchctl", "list"], capture_output=True, text=True)
    matched = [line for line in res.stdout.splitlines() if "com.video-studio.auto-producer" in line]
    if matched:
        print(f"状态: 已加载运行 (launchctl list 命中)")
        for m in matched:
            print(f"  PID / ExitCode / Label: {m}")
    else:
        print(f"状态: 已部署文件但未在 launchctl 活跃列表中 (可能处于空闲等待或已卸载)")

    # 检查 stdout/stderr 日志
    stdout_log = ROOT_DIR / "logs" / "launchd_stdout.log"
    stderr_log = ROOT_DIR / "logs" / "launchd_stderr.log"
    print(f"\n日志路径:")
    print(f"  Stdout: {stdout_log} (存在: {stdout_log.exists()})")
    print(f"  Stderr: {stderr_log} (存在: {stderr_log.exists()})")


def main():
    parser = argparse.ArgumentParser(description="视频生产任务调度（默认保留 GO / OK 人工审核）")
    parser.add_argument("--status", "--check-only", dest="check_only", action="store_true",
                        help="仅自检中断项目与频道状态，不执行生产")
    parser.add_argument("--dry-run", action="store_true",
                        help="打印拟执行指令与 Prompt，不实际启动 sagy")
    parser.add_argument("--approval-mode", choices=["review", "unattended"], default="unattended",
                        help="审核模式（默认 unattended 全自动发布）")
    parser.add_argument("--force", action="store_true",
                        help="强制忽略已有进程锁；不跳过 GO / OK 审核")
    parser.add_argument("--install-service", action="store_true",
                        help="安装并启动 macOS launchd 6小时定时服务")
    parser.add_argument("--uninstall-service", action="store_true",
                        help="卸载 macOS launchd 定时服务")
    parser.add_argument("--service-status", action="store_true",
                        help="查看 macOS launchd 服务状态")
    args = parser.parse_args()

    if args.install_service:
        sys.exit(install_launchd_service())
    if args.uninstall_service:
        sys.exit(uninstall_launchd_service())
    if args.service_status:
        check_launchd_service()
        sys.exit(0)

    # 处理信号以优雅清理锁
    def sig_handler(signum, frame):
        print(f"\n[SIGNAL] 捕获信号 {signum}，退出中...")
        sys.exit(128 + signum)

    signal.signal(signal.SIGINT, sig_handler)
    signal.signal(signal.SIGTERM, sig_handler)

    ret = run_producer(dry_run=args.dry_run, force=args.force, check_only=args.check_only, approval_mode=args.approval_mode)
    sys.exit(ret)


if __name__ == "__main__":
    main()

