#!/usr/bin/env python3
"""
tools/topic_research.py - Phase 0 选题调研：agy 检索 + 本地核对 + YouTube Data API 查数。

为什么不再在本机跑 tools/topic_miner.py：2026-09-16 起本机出口被 Google 联想接口封禁，
而且这个出口和两个频道账号共用。本工具换成三步：

1. agy（Antigravity CLI）只用 search_web / read_url_content 检索。两者都在 Google 的
   服务器上执行（2026-09-17 实测 read_url_content 的出口是 Google 自有 IP（AS15169）），
   不经过本机出口。守护循环盯着它的每次工具调用：用了别的工具、让 read_url_content
   去读 Google 搜索 / 联想 / Trends 页面（等于换 IP 绕封禁）、或调用次数超过硬上限，
   立即杀掉整轮。
2. 本地核对：agy 报的数字不可信（实测会把别的视频的播放量安到它读过的页面上），
   所以从它存下的页面源码里解析主视频的标题、频道、精确播放量，逐条比对。
3. YouTube Data API（标准 API 密钥，环境变量 YOUTUBE_DATA_API_KEY，写在 ~/.zshenv）：
   - videos:batchGetStats 查 agy 引用视频的精确播放量；
   - search.list（每次取满 50 条）+ batchGetStats + channels.list 给候选选题和新词算需求数据。
   三类调用各走各的配额：search.list 走 "Search Queries per day"（默认 100 次），
   batchGetStats 走 "Video Batch Get Stats Queries per day"（10,000），channels.list 走
   "Queries per day"（10,000 单位）。无效请求也扣配额。本地按太平洋时间分桶记账，
   搜索到预算就停；已有需求数据的项默认不重搜。
   按 YouTube API 开发者政策，API 拿到的统计数据最多保存 30 天：这类数据一律放在
   名为 "api" 的键下，每次运行先把超过 30 天的清掉。调研输出不进 git。

agy 同一时间只跑一轮（registry/topic_research.lock，约定同 Flow 锁和 Orin TTS 锁），
/sm 并行派发的多个频道会在这里排队。

用法：
  python3 tools/topic_research.py run --channel <profile> [--check-keywords]
  python3 tools/topic_research.py demand --query "why do we get hiccups" [--query ...]
  python3 tools/topic_research.py verify <run_dir>
  python3 tools/topic_research.py import --channel <profile> --brain <agy brain dir> --output <agy 输出文件>
  python3 tools/topic_research.py prompt --channel <profile>
  python3 tools/topic_research.py render <run_dir>
  python3 tools/topic_research.py check-key
  python3 tools/topic_research.py quota
  python3 tools/topic_research.py purge
"""

import argparse
import atexit
import difflib
import glob
import html as htmlmod
import json
import math
import os
import re
import shutil
import signal
import statistics
import subprocess
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, REPO)
sys.path.insert(0, os.path.join(REPO, "tools"))
from studio.channel_config import get_channel_config, list_channel_configs  # noqa: E402
from studio import editorial  # noqa: E402  (格式规格、叙事类型与跨频道轮换的唯一来源)
from topic_miner import is_colliding_with_ledger  # noqa: E402  (纯函数，不联网)

REGISTRY = os.path.join(REPO, "registry")
LEDGER_PATH = os.path.join(REGISTRY, "published_ledger.json")
CALENDAR_PATH = os.path.join(REGISTRY, "topic_calendar.json")
RESEARCH_DIR = os.path.join(REGISTRY, "topic_research")
LOCK_PATH = os.path.join(REGISTRY, "topic_research.lock")
QUOTA_PATH = os.path.join(RESEARCH_DIR, "_youtube_quota.json")
LOCK_POLL_SEC = 15

AGY_BIN = (
    os.environ.get("SAGY_BIN")
    or os.environ.get("AGY_BIN")
    or (os.path.expanduser("~/.local/bin/sagy") if os.path.exists(os.path.expanduser("~/.local/bin/sagy")) else os.path.expanduser("~/.local/bin/agy"))
)
AGY_MODEL = os.environ.get("TOPIC_RESEARCH_AGY_MODEL") or "Gemini 3.8 Flash (High)"
AGY_BRAIN = os.path.expanduser("~/.gemini/antigravity-cli/brain")
AGY_TIMEOUT_SEC = 30 * 60
ALLOWED_TOOLS = {"search_web", "read_url_content", "view_file"}
FORBIDDEN_URL = re.compile(r"suggestqueries|google\.[a-z.]+/(search|complete)|trends\.google", re.I)

YT_API = "https://www.googleapis.com/youtube/v3"
API_KEY_ENV = "YOUTUBE_DATA_API_KEY"
SEARCH_DAILY_BUDGET = int(os.environ.get("TOPIC_RESEARCH_SEARCH_BUDGET", "90"))  # 官方默认 100 次/天，留 10 次余量
RETENTION_DAYS = 30
# 需求判断用的经验阈值，只用于排序和提示，不是官方口径
RECENT_DAYS = 730
HIT_VIEWS = 10_000
SMALL_CHANNEL_SUBS = 100_000
# 只拿 2–60 分钟的视频算需求：更短的是 Shorts（一条爆款就能把中位数抬到几百万），
# 更长的多是音乐 / 环境音（搜 binaural beats、memento mori 出来的都是这种）
COMPARABLE_MIN_SEC = 120
COMPARABLE_MAX_SEC = 3600

FORMAT_DESC = {fmt: editorial.describe_format(fmt) for fmt in editorial.FORMAT_SPECS}

# 选题卡的内容侧字段（2026-09-21，借鉴 SimonTalk 选题 SOP：一句话收获、信息增量、一手材料、
# 证据边界、叙事类型轮换）。一手研究用 Crossref 按 DOI 反查题目 / 年份 / 第一作者。
CROSSREF_API = "https://api.crossref.org/works/"
TAKEAWAY_MAX_WORDS = 30


# ---------------------------------------------------------------- 通用小工具

def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def now_utc():
    return datetime.now(timezone.utc)


def iso(dt):
    return dt.isoformat(timespec="seconds")


def parse_time(s):
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None


def chunks(seq, n):
    seq = list(dict.fromkeys(x for x in seq if x))
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def to_number(s):
    """'446K' / '1.2 million' / '582,000' / '约 44.6 万' -> float；认不出返回 None。"""
    if s is None:
        return None
    t = str(s).replace(",", "").strip().lower()
    m = re.search(r"([\d.]+)\s*(k|m|b|million|billion|thousand|万|亿)?", t)
    if not m:
        return None
    try:
        n = float(m.group(1))
    except ValueError:
        return None
    mult = {"k": 1e3, "thousand": 1e3, "m": 1e6, "million": 1e6, "b": 1e9, "billion": 1e9,
            "万": 1e4, "亿": 1e8}.get(m.group(2) or "", 1)
    return n * mult


def close_enough(a, b):
    return a is not None and b is not None and abs(a - b) <= max(0.08 * max(a, b), 1000)


def video_id_of(url):
    m = re.search(r"(?:v=|youtu\.be/|shorts/)([A-Za-z0-9_-]{11})", url or "")
    return m.group(1) if m else None


def fmt_int(n):
    return "—" if n is None else f"{int(n):,}"


# ---------------------------------------------------------------- 串行锁

def read_lock():
    return load_json(LOCK_PATH, None)


def pid_alive(pid):
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def release_lock():
    held = read_lock()
    if held and held.get("pid") == os.getpid():
        try:
            os.unlink(LOCK_PATH)
        except OSError:
            pass


_CHILD = {"pid": None}  # 正在跑的 agy（独立进程组，Ctrl+C 不会自动传过去）


def stop_child():
    pid = _CHILD["pid"]
    if pid and pid_alive(pid):
        try:
            os.killpg(pid, signal.SIGTERM)
        except OSError:
            pass


def _signal_release(signum, frame):
    stop_child()
    release_lock()
    sys.exit(130)


def acquire_lock(label, wait=True):
    os.makedirs(REGISTRY, exist_ok=True)
    waited = 0
    while True:
        try:
            fd = os.open(LOCK_PATH, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"pid": os.getpid(), "channel": label,
                           "started_at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}, f)
            atexit.register(release_lock)
            for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                signal.signal(sig, _signal_release)
            if waited:
                print(f"[+] 等了 {waited}s 拿到调研锁", flush=True)
            return
        except FileExistsError:
            pass
        holder = read_lock()
        if not holder or not pid_alive(holder.get("pid")):
            print(f"[*] 清掉失效的调研锁 {holder}", flush=True)
            try:
                os.unlink(LOCK_PATH)
            except OSError:
                pass
            continue
        if not wait:
            print(f"[!] 调研锁被占用：{holder.get('channel')}（pid {holder.get('pid')}，"
                  f"自 {holder.get('started_at')}）", file=sys.stderr)
            sys.exit(75)
        if waited % 60 == 0:
            print(f"[*] 正在跑 {holder.get('channel')} 的调研（pid {holder.get('pid')}，"
                  f"自 {holder.get('started_at')}），排队等待……", flush=True)
        time.sleep(LOCK_POLL_SEC)
        waited += LOCK_POLL_SEC


# ---------------------------------------------------------------- 频道上下文与提示词

def resolve_channel(key):
    cfg = get_channel_config(key)
    if not cfg:
        sys.exit(f"[!] registry/channels/ 里找不到频道 {key!r}")
    return cfg


def about_text(cfg, limit=700):
    rel = cfg.get("description_file")
    if not rel:
        return ""
    try:
        with open(os.path.join(REPO, rel), "r", encoding="utf-8") as f:
            text = re.sub(r"\s+", " ", f.read()).strip()
    except OSError:
        return ""
    if len(text) <= limit:
        return text
    cut = text[:limit]
    return cut[:cut.rfind(". ") + 1] if ". " in cut else cut


def channel_context():
    """每个频道：名称、形态、定位、简介、现有词、已发布、已排期。"""
    ledger = load_json(LEDGER_PATH, [])
    calendar = load_json(CALENDAR_PATH, {}).get("channels", {})
    out = []
    for cfg in list_channel_configs():
        profile = cfg["_source_file"]
        published = [e.get("primary_query") for e in ledger
                     if e.get("channel_profile") == profile and e.get("primary_query")]
        planned = [q.get("primary_query") for q in calendar.get(profile, {}).get("queue", [])
                   if q.get("primary_query")]
        out.append({
            "profile": profile,
            "name": cfg.get("channel_name") or profile,
            "format": str(cfg.get("format") or "standard").lower(),
            "positioning": cfg.get("positioning", ""),
            "about": about_text(cfg),
            "keywords": cfg.get("topic_keywords") or [],
            "published": published,
            "planned": planned,
        })
    return out


PROMPT_RULES = """研究任务编号：{run_id}

你是 YouTube 英文频道的选题研究员。这次任务的核心要求：**所有结论都必须来自你本次调用工具拿到的检索结果，禁止凭训练记忆推理或补全**。搜不到就写"未找到"，不要猜。

## 工具规则（违反即任务作废）
1. 只允许用三个工具：`search_web`、`read_url_content`、`view_file`（view_file 只能用来查看 read_url_content 保存下来的网页文件）。
2. 禁止：执行任何终端命令、打开浏览器、写入或修改任何文件、生成图片、调用子代理。
3. `read_url_content` 只能读：YouTube 视频页（youtube.com/watch?v=...）、search_web 结果里的来源链接、reddit.com、quora.com、wikipedia.org 和普通文章页。
   **严禁读取** suggestqueries.google.com、google.com/search、google.com/complete、trends.google.com，以及任何 Google 搜索页、联想词接口或 Trends 页面。
4. 调用上限：`search_web` 最多 {max_search} 次，`read_url_content` 最多 {max_read} 次。read_url_content 优先用来打开 YouTube 视频页。

## 证据规则
- 每条证据都要写明来源类型：`search_summary`（只出现在 search_web 返回的摘要里）或 `page_read`（你用 read_url_content 实际读到的网页）。
- 只要证据涉及某个 YouTube 视频，就给出它的原始网址（youtube.com/watch?v=...）。能给原始网址就不要给跳转链接；实在只有跳转链接，照写并注明 `redirect`。
- 播放量、发布日期这类数字照抄来源原文，不要换算或估计。你不需要判断数字真假，会有程序拿官方接口逐条核对。
- 优先使用 2024–2026 年的信息。
"""

PROMPT_TASK = """
## 本次只研究：{name}（{format_desc}）
现有 topic_keywords：{keywords}
这些词会被代入 "how to {{词}}"、"why is {{词}}"、"why {{词}} doesn't work"、"the truth about {{词}}" 等句式，用来挖长尾搜索词。

### 任务
A. 逐个评估现有词：
   - 它在 YouTube 和 Google 上最主要的搜索意图是什么，和本频道定位是否一致；
   - 有没有歧义或跑题；
   - 是否和其他频道抢同一批搜索，是否已被已发布内容用掉。
   结论只能是 keep / replace / unclear 之一。
B. 提出 5–8 个更合适的新种子词（具体名词短语，1–3 个英文词）。每个都要附证据：相关 YouTube 视频（标题、频道、网址、播放量、发布日期），或人们实际在问的问题（论坛、问答、"People also ask" 类页面）。
C. 给出 5 个具体选题候选（英文，写成观众会搜的主搜索词，例如 "why do we get hiccups"）。每个都要附：
   - 需求证据；
   - 竞争情况：头部视频是哪些，近两年有没有中小频道的视频也拿到了播放；
   - 是否与已发布、已排期内容重复，是否与其他频道撞题。
D. 每个候选再回答五件事，判断这个题我们讲不讲得出东西：
   1. takeaway：观众看完能懂什么、能做什么，用一句英文大白话写，不超过 30 词。如果只写得出"你会觉得很惊讶"这类情绪，就换题。
   2. gap：同题头部视频漏讲了什么、讲错了什么，写一两句。gap_evidence 列出你实际比较过的视频（至少 1 条，EVIDENCE 格式，给原始网址）。
   3. sources：支撑这个题的一手研究，至少 {min_sources} 篇。只算同行评审论文和官方数据，科普文章和博客不算。每篇写：作者、年份、标题、期刊或会议、样本量、关键结论、DOI、是否被重复验证（replicated / contested / single_study / unknown）。DOI 查得到就必须给，会有程序按 DOI 核对。只找得到二手转述时照实写，不要编。
   4. limits：这些证据撑不起哪些说法（例如只有动物实验、只是相关性、不是同一批人的追踪数据），还缺什么材料。
   5. narrative_type：从下面的类型里选最合适的讲法，并写理由。本频道上一期是 {prev_type}，这次不能相同。已登记频道最近 {matrix_window} 期的类型分布：{matrix}。
{type_menu}

### 输出
只输出一个 JSON 对象，不要任何额外文字，结构如下：
{{
  "channel": "...",
  "keyword_review": [{{"keyword": "...", "verdict": "keep|replace|unclear", "dominant_search_intent": "...", "reason": "...", "evidence": [EVIDENCE]}}],
  "proposed_keywords": [{{"keyword": "...", "why": "...", "evidence": [EVIDENCE]}}],
  "topic_candidates": [{{"primary_query": "...", "angle": "...", "demand_evidence": [EVIDENCE], "competition": "...", "overlap": "...",
                         "takeaway": "...", "gap": "...", "gap_evidence": [EVIDENCE], "sources": [SOURCE],
                         "limits": "...", "narrative_type": "...", "narrative_reason": "..."}}],
  "tool_usage": {{"search_web": 0, "read_url_content": 0}},
  "not_found": ["检索了但没找到证据的事项"]
}}
其中 EVIDENCE = {{"claim": "...", "source_type": "search_summary|page_read", "title": "...", "channel_or_site": "...", "url": "...", "views": "...", "published": "..."}}
SOURCE = {{"authors": "...", "year": "...", "title": "...", "venue": "...", "n": "...", "finding": "...", "doi": "...", "replication": "replicated|contested|single_study|unknown"}}
"""


def build_prompt(profile, run_id, max_search, max_read):
    ctx = channel_context()
    target = next((c for c in ctx if c["profile"] == profile), None)
    if not target:
        sys.exit(f"[!] 频道 {profile} 不在 registry/channels/ 里")
    lines = [PROMPT_RULES.format(run_id=run_id, max_search=max_search, max_read=max_read),
             "## 频道矩阵（都做英文内容，面向美国观众）"]
    for c in ctx:
        lines.append(f"- **{c['name']}**（{FORMAT_DESC.get(c['format'], c['format'])}）：定位 \"{c['positioning']}\"。"
                     + (f" 频道简介：{c['about']}" if c["about"] else "")
                     + (f" 现有 topic_keywords：{', '.join(c['keywords'])}。" if c["keywords"] else ""))
    lines.append("\n## 已发布 / 已排期（不能重复）")
    for c in ctx:
        pub = "；".join(c["published"]) or "无"
        plan = "；".join(c["planned"]) or "无"
        lines.append(f"- {c['name']} 已发布：{pub}。已排期：{plan}。")
    ledger = editorial.load_ledger()
    previous = editorial.channel_types(profile, ledger)
    matrix = editorial.matrix_types(ledger)
    spread = Counter(editorial.narrative_label(t) for t in matrix)
    lines.append(PROMPT_TASK.format(name=target["name"],
                                    format_desc=FORMAT_DESC.get(target["format"], target["format"]),
                                    keywords=", ".join(target["keywords"]) or "（未配置）",
                                    min_sources=editorial.format_spec(target["format"]).min_sources,
                                    prev_type=editorial.narrative_label(previous[0]) if previous else "（本频道还没有发布）",
                                    matrix_window=len(matrix),
                                    matrix="、".join(f"{k} {v} 期" for k, v in spread.most_common()) or "无",
                                    type_menu=editorial.narrative_menu_zh()))
    return "\n".join(lines)


# ---------------------------------------------------------------- agy 运行与守护

def find_brain(since, run_id):
    """本轮 agy 的 brain 目录：开跑之后新建、且首条用户输入里带着本轮编号。"""
    for d in sorted(glob.glob(os.path.join(AGY_BRAIN, "*")), key=os.path.getctime, reverse=True):
        if not os.path.isdir(d) or os.path.getctime(d) < since - 2:
            continue
        t = os.path.join(d, ".system_generated", "logs", "transcript_full.jsonl")
        try:
            with open(t, "r", encoding="utf-8", errors="replace") as f:
                if run_id in f.readline():
                    return d
        except OSError:
            continue
    return None


def transcript_steps(brain):
    path = os.path.join(brain, ".system_generated", "logs", "transcript_full.jsonl")
    steps = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    steps.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        pass
    return steps


def audit_calls(brain, seen, caps, log):
    """把新出现的工具调用写进日志；越界时返回原因。"""
    counts = {}
    idx = 0
    for d in transcript_steps(brain):
        for tc in d.get("tool_calls") or []:
            idx += 1
            name = tc.get("name")
            counts[name] = counts.get(name, 0) + 1
            if idx <= seen[0]:
                continue
            seen[0] = idx
            args = tc.get("args") or {}
            target = str(args.get("query") or args.get("Url") or args.get("AbsolutePath") or "")
            log(f"TOOL {name} {target[:140]}")
            if name not in ALLOWED_TOOLS:
                return f"用了不允许的工具 {name}"
            if name == "read_url_content" and FORBIDDEN_URL.search(target):
                return f"读取了禁止的网址 {target}"
            if name == "view_file" and not os.path.abspath(target).startswith(AGY_BRAIN):
                return f"view_file 越出 agy 自己的目录：{target}"
            if name in caps and counts[name] > caps[name]:
                return f"{name} 调用 {counts[name]} 次，超过硬上限 {caps[name]}"
    return None


def run_agy(run_dir, run_id, prompt, max_search, max_read, model):
    if not os.path.exists(AGY_BIN):
        sys.exit(f"[!] 找不到 sagy/agy：{AGY_BIN}（可用环境变量 SAGY_BIN 或 AGY_BIN 指定）")
    log_path = os.path.join(run_dir, "agy_tools.log")

    def log(msg):
        line = f"[{time.strftime('%H:%M:%S')}] {msg}"
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(line + "\n")

    caps = {"search_web": max_search * 2, "read_url_content": max_read * 2}
    out_path = os.path.join(run_dir, "agy_stdout.txt")
    start = time.time()
    # read_url_content 在无人值守模式下必须 --dangerously-skip-permissions 才会放行；
    # 真正的边界由 --sandbox、提示词里的工具规则和下面的守护循环共同保证。
    if os.path.basename(AGY_BIN).startswith("sagy"):
        cmd = [AGY_BIN, "auto", "--model", model, "--sandbox", "--dangerously-skip-permissions",
               "--print-timeout", "25m", "-p", prompt]
    else:
        cmd = [AGY_BIN, "--model", model, "--sandbox", "--dangerously-skip-permissions",
               "--print-timeout", "25m", "-p", prompt]
    with open(out_path, "w", encoding="utf-8") as out:
        proc = subprocess.Popen(cmd, cwd=run_dir, stdout=out, stderr=subprocess.STDOUT,
                                start_new_session=True)
        _CHILD["pid"] = proc.pid
        atexit.register(stop_child)
        seen, brain, violation = [0], None, None
        while proc.poll() is None:
            time.sleep(3)
            if time.time() - start > AGY_TIMEOUT_SEC:
                violation = f"超过 {AGY_TIMEOUT_SEC // 60} 分钟未结束"
            brain = brain or find_brain(start, run_id)
            if brain and not violation:
                violation = audit_calls(brain, seen, caps, log)
            if violation:
                os.killpg(proc.pid, signal.SIGTERM)
                log(f"GUARD-KILL {violation}")
                print(f"[!] 守护已终止 agy：{violation}", file=sys.stderr, flush=True)
                break
        proc.wait()
        _CHILD["pid"] = None
    brain = brain or find_brain(start, run_id)
    if brain and not violation:
        violation = audit_calls(brain, seen, caps, log)
        if violation:
            log(f"GUARD-VIOLATION-AFTER-EXIT {violation}")
    return {"brain": brain, "rc": proc.returncode, "guard": violation,
            "secs": round(time.time() - start), "model": model}


# ---------------------------------------------------------------- 解析 agy 的记录与页面

def jstr(s):
    try:
        return json.loads('"' + s + '"')
    except ValueError:
        return s


def parse_page(path, requested):
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        text = f.read()
    facts = {"requested": requested, "kind": "article"}
    src = re.search(r"^Source: (\S+)", text, re.M)
    overlay = re.search(r'"playerOverlayVideoDetailsRenderer":\{"title":\{"simpleText":"((?:[^"\\]|\\.)*)"\},'
                        r'"subtitle":\{"runs":\[\{"text":"((?:[^"\\]|\\.)*)"\}', text)
    if overlay:
        facts["kind"] = "youtube"
        facts["title"] = jstr(overlay.group(1))
        facts["channel"] = jstr(overlay.group(2))
        # 第一个 videoViewCountRenderer 是主视频；后面的是推荐视频
        vc = re.search(r'"videoViewCountRenderer":\{"viewCount":\{"simpleText":"([\d,]+) views?"', text)
        facts["views"] = int(vc.group(1).replace(",", "")) if vc else None
        dt = re.search(r'"dateText":\{"simpleText":"([^"]+)"', text)
        facts["published"] = dt.group(1) if dt else None
        vid = video_id_of(src.group(1) if src else "") or video_id_of(requested)
        if not vid:
            ids = re.findall(r'"videoId":"([A-Za-z0-9_-]{11})"', text)
            vid = max(set(ids), key=ids.count) if ids else None
        facts["video_id"] = vid
    canon = (re.search(r'<link rel="canonical" href="(http[^"]+)"', text)
             or re.search(r'<meta property="og:url" content="(http[^"]+)"', text))
    facts["canonical"] = canon.group(1) if canon else None
    if "title" not in facts:
        t = re.search(r"<title>([^<]{0,200})", text)
        facts["title"] = htmlmod.unescape(t.group(1)).strip() if t else None
    return facts


def collect_agy_record(brain):
    tools, search_text, pages, last_url = {}, [], [], None
    for d in transcript_steps(brain):
        for tc in d.get("tool_calls") or []:
            tools[tc.get("name")] = tools.get(tc.get("name"), 0) + 1
            if tc.get("name") == "read_url_content":
                last_url = (tc.get("args") or {}).get("Url")
        c = d.get("content")
        if d.get("type") != "GENERIC" or not isinstance(c, str):
            continue
        if "returned the following summary" in c:
            search_text.append(c)
        m = re.search(r"saved to: (\S+content\.md)", c)
        if m and os.path.exists(m.group(1)):
            pages.append(parse_page(m.group(1), last_url))
    return {"tools": tools, "search_text": "\n".join(search_text), "pages": pages}


def parse_agy_output(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            raw = f.read()
        return json.loads(raw[raw.index("{"):raw.rindex("}") + 1]), None
    except (OSError, ValueError) as e:
        return None, f"agy 输出不是可解析的 JSON：{e}"


def view_numbers(text):
    out = []
    for m in re.finditer(r"(\d[\d,.]*)\s*(k|m|b|million|billion|thousand)?\b\s*\+?\s*views?", text, re.I):
        v = to_number(m.group(1) + (m.group(2) or ""))
        if v:
            out.append(v)
    return out


def norm_url(u):
    return re.sub(r"[?#].*$", "", u or "").rstrip("/").lower()


def find_page(pages, url):
    urls = re.findall(r"https?://[^\s)]+", url or "")
    vid = video_id_of(url)
    for p in pages:
        if vid and p.get("video_id") == vid:
            return p
        known = {norm_url(p.get("requested")), norm_url(p.get("canonical"))} - {""}
        for u in urls:
            n = norm_url(u)
            if n in known or any(len(k) > 30 and (k.startswith(n) or n.startswith(k)) for k in known):
                return p
    return None


def iter_evidence(agy):
    for sec in ("keyword_review", "proposed_keywords", "topic_candidates"):
        for item in agy.get(sec, []):
            label = item.get("keyword") or item.get("primary_query")
            for ev in ((item.get("evidence") or []) + (item.get("demand_evidence") or [])
                       + (item.get("gap_evidence") or [])):
                yield label, ev


def check_numbers(agy, record, api_stats):
    """给每条证据打标签；API 数据只放在 ev["api"] / issue["api"] 下，便于 30 天后清除。"""
    search_nums = view_numbers(record["search_text"])
    counts, issues = {}, []
    for label, ev in iter_evidence(agy):
        claimed = to_number(ev.get("views"))
        vid = video_id_of(ev.get("url"))
        page = find_page(record["pages"], ev.get("url"))
        stat = api_stats.get(vid) if vid else None
        if stat:
            ev["api"] = stat
            ok = not claimed or close_enough(claimed, stat.get("views"))
            tag = "API-OK" if ok else "API-MISMATCH"
            if not ok:
                issues.append({"tag": tag, "label": label, "title": ev.get("title"),
                               "claimed": ev.get("views"), "api": {"views": stat.get("views")}})
        elif page:
            ok = page["kind"] != "youtube" or not claimed or close_enough(claimed, page.get("views"))
            tag = "PAGE-OK" if ok else "PAGE-MISMATCH"
            if not ok:
                issues.append({"tag": tag, "label": label, "title": page.get("title"),
                               "claimed": ev.get("views"), "page_views": page.get("views")})
        elif ev.get("source_type") == "page_read":
            tag = "NOT-READ"
            issues.append({"tag": tag, "label": label, "title": ev.get("title"), "url": ev.get("url")})
        elif claimed:
            tag = "NUM-IN-SEARCH" if any(close_enough(claimed, n) for n in search_nums) else "NUM-UNSOURCED"
            if tag == "NUM-UNSOURCED":
                issues.append({"tag": tag, "label": label, "title": ev.get("title"), "claimed": ev.get("views")})
        else:
            tag = "TEXT-ONLY"
        ev["check"] = tag
        counts[tag] = counts.get(tag, 0) + 1
    return {"counts": counts, "issues": issues}


# ---------------------------------------------------------------- YouTube Data API

class YouTubeApiError(RuntimeError):
    def __init__(self, status, reason, message):
        super().__init__(f"HTTP {status} {reason}: {message}")
        self.status, self.reason = status, reason


def pt_today():
    return datetime.now(ZoneInfo("America/Los_Angeles")).strftime("%Y-%m-%d")


def quota_today():
    out = {}
    for k, v in load_json(QUOTA_PATH, {}).get(pt_today(), {}).items():
        name = LEGACY_BUCKETS.get(k, k)
        out[name] = out.get(name, 0) + v
    return out


# 本地记账用控制台上的配额名（Google Cloud → YouTube Data API v3 → 配额）。
# 官方规则：无效请求也至少扣 1 点，所以收到服务器任何回应都记一次。
BUCKET_SEARCH = "Search Queries per day"                  # search.list，默认 100 次/天
BUCKET_BATCH = "Video Batch Get Stats Queries per day"    # videos:batchGetStats，默认 10,000/天
BUCKET_GENERAL = "Queries per day"                        # 其余接口合计，默认 10,000 单位/天
LEGACY_BUCKETS = {"search": BUCKET_SEARCH, "batchGetStats": BUCKET_BATCH,
                  "channels.list": BUCKET_GENERAL, "videos.list": BUCKET_GENERAL}


def quota_add(kind):
    data = load_json(QUOTA_PATH, {})
    day = pt_today()
    rec = data.setdefault(day, {})
    rec[kind] = rec.get(kind, 0) + 1
    for old in sorted(data)[:-7]:
        data.pop(old, None)
    write_json(QUOTA_PATH, data)


def api_key():
    return os.environ.get(API_KEY_ENV, "").strip()


def api_get(endpoint, params, bucket):
    key = api_key()
    if not key:
        raise YouTubeApiError(0, "noKey", f"环境变量 {API_KEY_ENV} 未设置（写在 ~/.zshenv，agent 的命令环境只加载这个文件）")
    if key.startswith("AQ."):
        # 绑定服务账号的授权密钥只被 Vertex AI / Gemini API 这类服务接受；
        # YouTube Data API 对它回 401 "API keys are not supported by this API"（2026-09-17 实测）
        raise YouTubeApiError(0, "boundKey", "这是绑定服务账号的授权密钥（AQ. 开头），YouTube Data API 不接受；"
                                             "请换成标准 API 密钥（AIza 开头）")
    url = f"{YT_API}/{endpoint}?{urllib.parse.urlencode(dict(params, key=key))}"
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            quota_add(bucket)
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        quota_add(bucket)
        body = e.read().decode("utf-8", "replace")
        reason, message = "", body[:300]
        try:
            err = json.loads(body)["error"]
            reason = (err.get("errors") or [{}])[0].get("reason") or err.get("status", "")
            message = err.get("message", message)
        except (ValueError, KeyError, TypeError):
            pass
        raise YouTubeApiError(e.code, reason, message) from None
    except urllib.error.URLError as e:
        raise YouTubeApiError(0, "network", str(e.reason)) from None


def yt_search(query, max_results=50):
    # 一次 search.list 固定扣 1 次，maxResults 最大 50：取满，不多花一分钱
    used = quota_today().get(BUCKET_SEARCH, 0)
    if used >= SEARCH_DAILY_BUDGET:
        raise YouTubeApiError(0, "localBudget",
                              f"今天（太平洋时间）{BUCKET_SEARCH} 已用 {used} 次，达到本地预算 {SEARCH_DAILY_BUDGET}")
    data = api_get("search", {"part": "snippet", "type": "video", "q": query, "maxResults": max_results,
                              "regionCode": "US", "relevanceLanguage": "en"}, BUCKET_SEARCH)
    rows = []
    for it in data.get("items", []):
        vid = (it.get("id") or {}).get("videoId")
        sn = it.get("snippet") or {}
        if vid:
            rows.append({"id": vid, "title": htmlmod.unescape(sn.get("title", "")),
                         "channel": htmlmod.unescape(sn.get("channelTitle", "")),
                         "channel_id": sn.get("channelId"), "published": sn.get("publishedAt")})
    return rows


def _as_int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def iso_duration_sec(s):
    # batchGetStats 给的是 "193s"（2026-09-17 实测），videos.list 给的是 ISO 8601 "PT3M13S"
    sec = re.fullmatch(r"(\d+(?:\.\d+)?)s", s or "")
    if sec:
        return int(float(sec.group(1)))
    m = re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", s or "")
    if not m or not any(m.groups()):
        return None
    d, h, mi, se = (int(x) if x else 0 for x in m.groups())
    return d * 86400 + h * 3600 + mi * 60 + se


def _stat_row(it, published_key):
    st = it.get("statistics") or {}
    cd = it.get("contentDetails") or {}
    millis = _as_int(cd.get("durationMillis"))
    return {"views": _as_int(st.get("viewCount")),
            "likes": _as_int(st.get("likeCount")),
            "comments": _as_int(st.get("commentCount")),
            "published": (it.get("snippet") or {}).get(published_key),
            "duration_sec": millis // 1000 if millis is not None else iso_duration_sec(cd.get("duration"))}


def yt_video_stats(ids):
    out = {}
    for group in chunks(ids, 50):
        try:
            data = api_get("videos:batchGetStats", {"part": "snippet,statistics,contentDetails",
                                                     "id": ",".join(group)}, BUCKET_BATCH)
            for it in data.get("items", []):
                out[it.get("id")] = _stat_row(it, "publishTime")
        except YouTubeApiError as e:
            if e.status in (0, 401) or e.reason in ("quotaExceeded", "dailyLimitExceeded", "keyInvalid"):
                raise
            # batchGetStats 是 2026-06 新增的方法；不可用时退回 videos.list（同为 1 单位）
            data = api_get("videos", {"part": "snippet,statistics,contentDetails", "id": ",".join(group)},
                           BUCKET_GENERAL)
            for it in data.get("items", []):
                out[it.get("id")] = _stat_row(it, "publishedAt")
    for st in out.values():
        st["fetched_at"] = iso(now_utc())
    return out


def yt_channel_subs(channel_ids):
    out = {}
    for group in chunks(channel_ids, 50):
        data = api_get("channels", {"part": "statistics", "id": ",".join(group)}, BUCKET_GENERAL)
        for it in data.get("items", []):
            st = it.get("statistics") or {}
            out[it.get("id")] = None if st.get("hiddenSubscriberCount") else _as_int(st.get("subscriberCount"))
    return out


def bucket_of(duration_sec):
    if duration_sec is None:
        return "unknown"
    if duration_sec < COMPARABLE_MIN_SEC:
        return "short"
    if duration_sec > COMPARABLE_MAX_SEC:
        return "long_audio"
    return "comparable"


STOPWORDS = set("""
a an the and or of to in on at for from with by as is are was be been being it its this that these those
i we you he she they my our your their me us them
why how what when where which who do does did doing get gets make makes made have has had feel feels
can could should would will won t don s so just really actually some most more very
want one thing things people use using practice work works affect affects stop start
""".split())


def _stem(w):
    for suf in ("ing", "ed", "es", "s"):
        if len(w) > 4 and w.endswith(suf):
            return w[:-len(suf)]
    return w


def content_stems(text):
    text = re.sub(r"(\d+)\s*hz\b", r"\1hz", (text or "").lower())
    return {_stem(w) for w in re.findall(r"[a-z0-9]+", text) if w not in STOPWORDS}


def title_matches(query, title):
    """标题要含查询里的实词：实词不超过 2 个时全要有，更多时至少一半（前 4 个字母相同算同一个词）。"""
    q, words = content_stems(query), content_stems(title)
    if not q:
        return True
    same = lambda a, b: a[:4] == b[:4] if len(a) >= 4 and len(b) >= 4 else a == b
    hit = sum(1 for a in q if any(same(a, b) for b in words))
    return hit >= (len(q) if len(q) <= 2 else math.ceil(len(q) / 2))


def demand_metrics(rows, query, fetched_at):
    """需求数据只算"对题且 2–60 分钟"的视频；rows 存在 report.json 里，可离线重算。"""
    now = parse_time(fetched_at) or now_utc()
    for r in rows:
        pub = parse_time(r.get("published") or "")
        r["age_days"] = (now - pub).days if pub else None
        r["bucket"] = bucket_of(r.get("duration_sec"))
        r["on_topic"] = title_matches(query, r.get("title"))
    comparable = [r for r in rows if r["bucket"] == "comparable"]
    comp = [r for r in comparable if r["on_topic"]]
    off_topic = [r for r in comparable if not r["on_topic"]]
    top10 = [r["views"] for r in comp[:10] if r.get("views") is not None]
    recent = [r for r in comp if r["age_days"] is not None and r["age_days"] <= RECENT_DAYS]
    hits = [r for r in recent if (r.get("views") or 0) >= HIT_VIEWS]
    small = [r for r in hits if r.get("subs") is not None and r["subs"] < SMALL_CHANNEL_SUBS]

    def brief(r):
        return {"title": r["title"], "channel": r["channel"], "views": r.get("views"),
                "published": (r.get("published") or "")[:10], "subs": r.get("subs"), "id": r["id"],
                "minutes": round(r["duration_sec"] / 60, 1) if r.get("duration_sec") is not None else None}

    return {"query": query, "fetched_at": fetched_at, "results": len(rows), "comparable": len(comparable),
            "on_topic": len(comp), "off_topic": len(off_topic),
            "off_topic_top": [brief(r) for r in off_topic[:3]],
            "shorts": sum(r["bucket"] == "short" for r in rows),
            "long_audio": sum(r["bucket"] == "long_audio" for r in rows),
            "median_views_top10": int(statistics.median(top10)) if top10 else None,
            "max_views": max((r["views"] for r in comp if r.get("views") is not None), default=None),
            "recent": len(recent), "recent_hits": len(hits), "recent_small_hits": len(small),
            "top": [brief(r) for r in comp[:3]],
            "small_hit_examples": [brief(r) for r in sorted(small, key=lambda r: -(r.get("views") or 0))[:3]],
            "rows": [{k: r.get(k) for k in ("id", "title", "channel", "views", "published", "subs", "duration_sec")}
                     for r in rows]}


def demand_for(query):
    rows = yt_search(query)
    stats = yt_video_stats([r["id"] for r in rows])
    subs = yt_channel_subs([r["channel_id"] for r in rows])
    for r in rows:
        st = stats.get(r["id"], {})
        r["views"] = st.get("views")
        r["published"] = st.get("published") or r["published"]
        r["duration_sec"] = st.get("duration_sec")
        r["subs"] = subs.get(r["channel_id"])
    return demand_metrics(rows, query, iso(now_utc()))


# ---------------------------------------------------------------- 选题卡内容侧：一手研究与判定

def norm_doi(s):
    m = re.search(r"10\.\d{4,9}/[^\s\"'<>]+", str(s or ""), re.I)
    return m.group(0).rstrip(".,;)]").lower() if m else None


def _plain(s):
    s = unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode()
    return " ".join(re.sub(r"[^a-z0-9 ]+", " ", s.lower()).split())


def title_close(a, b):
    a, b = _plain(a), _plain(b)
    return bool(a and b) and (a in b or b in a or difflib.SequenceMatcher(None, a, b).ratio() >= 0.6)


def crossref_lookup(doi):
    """(message, None) 或 (None, 原因)。Crossref 元数据是开放数据，不受 30 天保存期限制。"""
    req = urllib.request.Request(CROSSREF_API + urllib.parse.quote(doi, safe="/"),
                                 headers={"Accept": "application/json", "User-Agent": "video-studio-topic-research/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read().decode("utf-8")).get("message") or {}, None
    except urllib.error.HTTPError as e:
        return None, "not_found" if e.code == 404 else f"http {e.code}"
    except (urllib.error.URLError, TimeoutError, ValueError) as e:
        return None, f"network: {e}"


def check_source(src, cache):
    """按 DOI 反查 Crossref，核对题目、年份（允许差 1 年：在线/纸本）、第一作者。"""
    doi = norm_doi(src.get("doi")) or norm_doi(src.get("url"))
    if not doi:
        return {"status": "no_doi"}
    if doi not in cache:
        cache[doi] = crossref_lookup(doi)
    msg, err = cache[doi]
    if err:
        return {"status": "not_found" if err == "not_found" else "error", "doi": doi, "reason": err}
    title = (msg.get("title") or [""])[0]
    year = ((msg.get("issued") or {}).get("date-parts") or [[None]])[0][0]
    venue = (msg.get("container-title") or [""])[0]
    families = [a.get("family") for a in msg.get("author") or [] if a.get("family")]
    authors = src.get("authors")
    authors = ", ".join(authors) if isinstance(authors, list) else str(authors or "")
    problems = []
    if src.get("title") and title and not title_close(src["title"], title):
        problems.append("题目对不上")
    y = re.search(r"\b(1[89]|20)\d{2}\b", str(src.get("year") or ""))
    if y and year and abs(int(y.group(0)) - int(year)) > 1:
        problems.append(f"年份写的 {y.group(0)}，实际 {year}")
    if families and authors and _plain(families[0]) not in _plain(authors):
        problems.append(f"第一作者是 {families[0]}")
    return {"status": "mismatch" if problems else "verified", "doi": doi, "problems": problems,
            "crossref": {"title": title, "year": year, "venue": venue, "authors": families[:3]}}


def content_verdict(t, profile, fmt, ledger):
    """选题卡内容侧判定：FAIL 的候选不该选；WARN 要看一眼原因。"""
    notes = []
    takeaway = (t.get("takeaway") or "").strip()
    if not takeaway:
        notes.append(("FAIL", "没写一句话收获"))
    elif len(takeaway.split()) > TAKEAWAY_MAX_WORDS:
        notes.append(("WARN", f"一句话收获 {len(takeaway.split())} 词，超过 {TAKEAWAY_MAX_WORDS}"))
    if not (t.get("gap") or "").strip():
        notes.append(("FAIL", "没写信息增量"))
    elif not t.get("gap_evidence"):
        notes.append(("WARN", "信息增量没附比较过的视频"))
    sources = t.get("sources") or []
    need = editorial.format_spec(fmt).min_sources
    verified = sum(1 for s in sources if (s.get("check") or {}).get("status") == "verified")
    if len(sources) < need:
        notes.append(("FAIL", f"一手研究 {len(sources)} 篇，{FORMAT_DESC_SHORT.get(fmt, fmt)}至少要 {need} 篇"))
    elif verified < need:
        notes.append(("WARN", f"Crossref 核实通过 {verified}/{len(sources)} 篇，不足 {need} 篇"))
    rotation = editorial.rotation_verdict(profile, t.get("narrative_type"), ledger)
    t["rotation"] = rotation
    if rotation["level"] != "OK":
        notes.append((rotation["level"], "；".join(rotation["reasons"])))
    level = "FAIL" if any(l == "FAIL" for l, _ in notes) else ("WARN" if notes else "OK")
    t["content_check"] = {"level": level, "notes": [{"level": l, "note": n} for l, n in notes]}
    return level


FORMAT_DESC_SHORT = {"standard": "短篇", "long": "长篇"}


# ---------------------------------------------------------------- 30 天保存期

def strip_api(obj):
    if isinstance(obj, dict):
        obj.pop("api", None)
        for v in obj.values():
            strip_api(v)
    elif isinstance(obj, list):
        for v in obj:
            strip_api(v)


def purge_expired():
    cutoff = now_utc() - timedelta(days=RETENTION_DAYS)
    purged = 0
    for path in glob.glob(os.path.join(RESEARCH_DIR, "*", "*", "report.json")):
        rep = load_json(path, None)
        yt = (rep or {}).get("youtube_api") or {}
        fetched = parse_time(yt.get("fetched_at") or "")
        if not fetched or yt.get("purged_at") or fetched > cutoff:
            continue
        strip_api(rep)
        rep["youtube_api"] = {"fetched_at": yt.get("fetched_at"), "purged_at": iso(now_utc())}
        write_json(path, rep)
        with open(os.path.join(os.path.dirname(path), "report.md"), "w", encoding="utf-8") as f:
            f.write(render_markdown(rep))
        purged += 1
    return purged


# ---------------------------------------------------------------- 报告

CHECK_LABEL = {
    "API-OK": "和官方接口一致", "API-MISMATCH": "和官方接口不一致",
    "PAGE-OK": "引用的页面确实读过", "PAGE-MISMATCH": "和它读到的页面不一致",
    "NOT-READ": "声称读过页面但没读", "NUM-IN-SEARCH": "数字只在搜索摘要里（未核实）",
    "NUM-UNSOURCED": "数字在任何工具返回里都找不到", "TEXT-ONLY": "纯文字说法（无法机检）",
}


def cell(text):
    return re.sub(r"\s+", " ", str(text or "")).replace("|", "/")


def demand_line(api):
    if not api:
        return "未查"
    if api.get("error"):
        return f"查询失败：{api['error']}"
    if "on_topic" not in api:
        prefix = "（旧口径，未按时长和标题过滤）"
    elif not api["on_topic"]:
        return (f"{api['results']} 条结果里没有对题的 2–60 分钟视频"
                f"（短视频 {api.get('shorts', 0)}、超长音频 {api.get('long_audio', 0)}、不对题 {api.get('off_topic', 0)}）")
    else:
        prefix = (f"{api['results']} 条结果里对题的 2–60 分钟视频 {api['on_topic']} 条"
                  f"（另有短视频 {api.get('shorts', 0)}、超长音频 {api.get('long_audio', 0)}、"
                  f"不对题 {api.get('off_topic', 0)}）：")
    parts = [f"{prefix}前 10 条播放中位数 {fmt_int(api.get('median_views_top10'))}",
             f"最高 {fmt_int(api.get('max_views'))}",
             f"近两年 {api.get('recent', 0)} 条里 ≥{HIT_VIEWS:,} 播放的 {api.get('recent_hits', 0)} 条"
             f"（其中订阅 <{SMALL_CHANNEL_SUBS // 10000} 万的频道 {api.get('recent_small_hits', 0)} 条）"]
    return "；".join(parts)


SOURCE_STATUS = {"verified": "已核实", "mismatch": "对不上", "not_found": "Crossref 查无此 DOI",
                 "no_doi": "没给 DOI，未核实", "error": "核对失败"}


def render_content(t):
    """选题卡内容侧五项。旧报告（没有这些字段）只显示一行提示。"""
    if not any(k in t for k in ("takeaway", "gap", "sources", "narrative_type")):
        return ["- 选题卡内容侧：本报告生成于字段上线前，没有这部分"]
    cc = t.get("content_check") or {}
    L = [f"- **一句话收获**：{t.get('takeaway') or '—'}",
         f"- **信息增量**：{t.get('gap') or '—'}"]
    for ev in t.get("gap_evidence") or []:
        views = fmt_int((ev.get("api") or {}).get("views")) if ev.get("api") else (ev.get("views") or "—")
        L.append(f"  - 比较过：{ev.get('title') or ev.get('url')} — {ev.get('channel_or_site') or ''}，{views} 播放"
                 f"（{CHECK_LABEL.get(ev.get('check'), ev.get('check') or '未核')}）")
    notes = "；".join(n["note"] for n in cc.get("notes", []))
    L.append(f"- 内容判定：**{cc.get('level', '—')}**" + (f"（{notes}）" if notes else ""))
    for s in t.get("sources") or []:
        chk = s.get("check") or {}
        status = SOURCE_STATUS.get(chk.get("status"), chk.get("status") or "未核")
        if chk.get("problems"):
            status += "：" + "，".join(chk["problems"])
        authors = s.get("authors")
        authors = ", ".join(authors) if isinstance(authors, list) else (authors or "")
        L.append(f"  - 一手研究：{authors} {s.get('year') or ''}，{s.get('title') or ''}，{s.get('venue') or ''}"
                 f"，样本 {s.get('n') or '—'}：{s.get('finding') or ''}（{s.get('replication') or 'unknown'}）"
                 f" — {status}")
    L.append(f"- 证据边界：{t.get('limits') or '—'}")
    rot = t.get("rotation") or {}
    prev = "、".join(editorial.narrative_label(x) for x in rot.get("previous", [])) or "无"
    L.append(f"- 叙事类型：{editorial.narrative_label(t.get('narrative_type'))}；理由：{t.get('narrative_reason') or '—'}"
             f"；本频道最近两期：{prev}")
    return L


def render_markdown(rep):
    ch = rep["channel"]
    agy = rep.get("agy", {})
    yt = rep.get("youtube_api", {})
    L = [f"# 选题调研：{ch['name']}（{rep['run_id']}）", ""]
    L.append(f"- agy：模型 {agy.get('model')}，耗时 {agy.get('secs') or '—'} 秒，工具调用 {agy.get('tools')}"
             f"（它自报 {agy.get('self_reported')}）")
    L.append(f"- 守护：{'通过' if not agy.get('guard') else '已拦截 —— ' + agy['guard']}")
    if yt.get("purged_at"):
        L.append(f"- YouTube API：数据取于 {yt.get('fetched_at')}，已按 30 天保存期于 {yt['purged_at']} 清除")
    elif yt:
        L.append(f"- YouTube API：本轮调用 {yt.get('calls')}；今天（太平洋时间）累计 {yt.get('quota_today')}"
                 + (f"；错误：{'；'.join(yt['errors'])}" if yt.get("errors") else ""))
    counts = rep.get("number_check", {}).get("counts", {})
    L.append("- 数字核对：" + ("，".join(f"{CHECK_LABEL.get(k, k)} {v}" for k, v in counts.items()) or "无"))
    if rep.get("error"):
        L.append(f"- **错误**：{rep['error']}")
    L += ["", "> 下面的文字是 agy 的检索摘要，没有经过核实；只有标了 API 的数字来自 YouTube 官方接口。", ""]

    L += ["## 现有词", "", "| 词 | agy 结论 | 主要搜索意图 | 理由 | YouTube 需求 |", "|---|---|---|---|---|"]
    for k in rep.get("keyword_review", []):
        L.append(f"| {cell(k.get('keyword'))} | {cell(k.get('verdict'))} | {cell(k.get('dominant_search_intent'))} | "
                 f"{cell(k.get('reason'))} | {demand_line(k.get('api'))} |")
    L += ["", "## 建议新词", "", "| 词 | agy 的理由 | YouTube 需求 | 头部视频 |", "|---|---|---|---|"]
    for k in rep.get("proposed_keywords", []):
        head = "；".join(f"{ex['title'][:60]}（{fmt_int(ex['views'])}）" for ex in (k.get("api") or {}).get("top", [])[:2])
        L.append(f"| {cell(k.get('keyword'))} | {cell(k.get('why'))} | {demand_line(k.get('api'))} | {cell(head) or '—'} |")
    L += ["", "## 选题候选", "",
          "> 挑题先看每个候选的前两行（一句话收获、信息增量）。「内容判定」为 FAIL 的不要选；"
          "一手研究标了「已核实」的才经过 Crossref 按 DOI 核对。", ""]
    for i, t in enumerate(rep.get("topic_candidates", []), 1):
        L.append(f"### {i}. {t.get('primary_query')}")
        L += render_content(t)
        L.append(f"- 角度（agy）：{t.get('angle', '')}")
        L.append(f"- YouTube 需求（API）：{demand_line(t.get('api'))}")
        api = t.get("api") or {}
        for label, rows in (("头部", api.get("top", [])),
                            ("不对题的头部（YouTube 实际返回）", [] if api.get("top") else api.get("off_topic_top", []))):
            for ex in rows:
                L.append(f"  - {label}：{ex['title']} — {ex['channel']}，{fmt_int(ex['views'])} 播放，{ex['published']}"
                         + (f"，{ex['minutes']} 分钟" if ex.get("minutes") is not None else ""))
        for ex in (t.get("api") or {}).get("small_hit_examples", []):
            L.append(f"  - 中小频道近两年的例子：{ex['title']} — {ex['channel']}（订阅 {fmt_int(ex['subs'])}）"
                     f"，{fmt_int(ex['views'])} 播放，{ex['published']}")
        L.append(f"- 竞争（agy，未核实）：{t.get('competition', '')}")
        L.append(f"- 撞题：台账比对 {t.get('ledger_collision') or '无'}；agy：{t.get('overlap', '')}")
        L.append("")
    issues = rep.get("number_check", {}).get("issues", [])
    if issues:
        L += ["## 数字核对明细", ""]
        for it in issues:
            extra = ""
            if it.get("api"):
                extra = f"，官方接口 {fmt_int(it['api'].get('views'))}"
            elif it.get("page_views") is not None:
                extra = f"，它读到的页面 {fmt_int(it['page_views'])}"
            L.append(f"- {CHECK_LABEL.get(it['tag'], it['tag'])}：[{it.get('label')}] {it.get('title')!r}"
                     f" agy 写 {it.get('claimed', '—')}{extra}")
        L.append("")
    if rep.get("not_found"):
        L += ["## agy 说没找到的", ""] + [f"- {x}" for x in rep["not_found"]] + [""]
    return "\n".join(L)


def item_key(sec, item):
    return sec, (item.get("primary_query") or item.get("keyword") or "").strip().lower()


def build_report(run_dir, profile, agy_meta, with_api, max_api_searches, check_keywords, refresh_demand=False,
                 with_crossref=True):
    cfg = resolve_channel(profile)
    run_id = os.path.basename(run_dir)
    # 重建报告时，这一轮没重新查的项沿用上一版的需求数据（保存期仍按最早的取数时间算）
    old = load_json(os.path.join(run_dir, "report.json"), None) or {}
    old_api = {item_key(sec, it): it["api"]
               for sec in ("keyword_review", "proposed_keywords", "topic_candidates")
               for it in old.get(sec, []) if it.get("api") and not it["api"].get("error")}
    old_source_checks = {s["check"]["doi"]: s["check"] for t in old.get("topic_candidates", [])
                         for s in t.get("sources") or [] if (s.get("check") or {}).get("doi")}
    old_fetched = (old.get("youtube_api") or {}).get("fetched_at")
    rep = {"schema": "topic_research.v1", "run_id": run_id, "created_at": iso(now_utc()),
           "channel": {"profile": profile, "name": cfg.get("channel_name") or profile,
                       "format": cfg.get("format")},
           "agy": dict(agy_meta)}
    agy_out, err = parse_agy_output(os.path.join(run_dir, "agy_stdout.txt"))
    record = collect_agy_record(agy_meta["brain"]) if agy_meta.get("brain") else \
        {"tools": {}, "search_text": "", "pages": []}
    rep["agy"]["tools"] = record["tools"]
    rep["agy"]["pages"] = record["pages"]
    if err or agy_out is None:
        rep["error"] = err or "agy 没有输出"
        agy_out = {}
    rep["agy"]["self_reported"] = agy_out.get("tool_usage")
    for sec in ("keyword_review", "proposed_keywords", "topic_candidates", "not_found"):
        rep[sec] = agy_out.get(sec, [])

    ledger = load_json(LEDGER_PATH, [])
    for t in rep["topic_candidates"]:
        hit, why = is_colliding_with_ledger(t.get("primary_query", ""), ledger)
        t["ledger_collision"] = why if hit else None

    # 内容侧：一手研究过 Crossref，再给每个候选下判定（一句话收获 / 信息增量 / 研究篇数 / 叙事轮换）
    fmt = str(cfg.get("format") or "standard").lower()
    crossref_cache = {}
    for t in rep["topic_candidates"]:
        for s in t.get("sources") or []:
            if with_crossref:
                s["check"] = check_source(s, crossref_cache)
            elif norm_doi(s.get("doi")) in old_source_checks:
                s["check"] = old_source_checks[norm_doi(s.get("doi"))]
        content_verdict(t, profile, fmt, ledger)

    api_stats, errors = {}, []
    calls_before = dict(quota_today())
    if with_api:
        ids = [video_id_of(ev.get("url")) for _, ev in iter_evidence(rep)]
        ids += [p.get("video_id") for p in record["pages"] if p.get("kind") == "youtube"]
        try:
            api_stats = yt_video_stats([i for i in ids if i])
        except YouTubeApiError as e:
            errors.append(str(e))
    rep["number_check"] = check_numbers(rep, record, api_stats)

    targets = [("topic_candidates", t) for t in rep["topic_candidates"]]
    targets += [("proposed_keywords", k) for k in rep["proposed_keywords"]]
    if check_keywords:
        targets += [("keyword_review", k) for k in rep["keyword_review"]]
    if not refresh_demand:
        # 已按现行口径（存了原始结果）查过的项不再重搜：search.list 每天只有 100 次
        targets = [(sec, item) for sec, item in targets
                   if "rows" not in (old_api.get(item_key(sec, item)) or {})]
    if with_api and not errors:
        for _, item in targets[:max_api_searches]:
            q = item.get("primary_query") or item.get("keyword")
            try:
                item["api"] = demand_for(q)
            except YouTubeApiError as e:
                errors.append(f"{q}: {e}")
                if e.status in (0, 401) or e.reason in ("quotaExceeded", "dailyLimitExceeded", "keyInvalid"):
                    break
        skipped = len(targets) - max_api_searches
        if skipped > 0:
            errors.append(f"本轮搜索预算 {max_api_searches} 次，另有 {skipped} 项没查（再跑一次 verify 会接着查）")
    carried = 0
    for sec in ("keyword_review", "proposed_keywords", "topic_candidates"):
        for item in rep[sec]:
            prev = old_api.get(item_key(sec, item))
            if "api" not in item and prev:
                item["api"] = dict(prev, carried_over=True)
                carried += 1
    fetched = [x for x in ((iso(now_utc()) if with_api else None), old_fetched if carried else None) if x]
    if fetched:
        after = quota_today()
        rep["youtube_api"] = {"fetched_at": min(fetched), "carried_over_items": carried,
                              "calls": {k: after.get(k, 0) - calls_before.get(k, 0) for k in after} if with_api else {},
                              "quota_today": after, "errors": errors}
    write_json(os.path.join(run_dir, "report.json"), rep)
    with open(os.path.join(run_dir, "report.md"), "w", encoding="utf-8") as f:
        f.write(render_markdown(rep))
    return rep


def new_run_dir(profile):
    run_id = time.strftime("%Y%m%d-%H%M%S")
    run_dir = os.path.join(RESEARCH_DIR, profile, run_id)
    os.makedirs(run_dir, exist_ok=True)
    return run_dir, run_id


def print_summary(rep, run_dir):
    counts = rep.get("number_check", {}).get("counts", {})
    print(f"[+] 报告：{os.path.relpath(os.path.join(run_dir, 'report.md'), REPO)}")
    print(f"    守护：{rep['agy'].get('guard') or '通过'}；工具 {rep['agy'].get('tools')}；数字核对 {counts}")
    for t in rep.get("topic_candidates", []):
        cc = (t.get("content_check") or {}).get("level", "—")
        print(f"    - [{cc}] {t.get('primary_query')}  |  {demand_line(t.get('api'))}")
        if t.get("takeaway"):
            print(f"        收获：{t['takeaway']}")
    if rep.get("youtube_api", {}).get("errors"):
        print(f"    API 提示：{rep['youtube_api']['errors']}")
    if rep.get("error"):
        print(f"[!] {rep['error']}", file=sys.stderr)


# ---------------------------------------------------------------- 命令

def api_enabled(args):
    if args.no_api:
        return False
    if not api_key():
        print(f"[!] 没有 {API_KEY_ENV}：只做 agy 检索和页面核对，不查需求数据", file=sys.stderr)
        return False
    return True


def cmd_run(args):
    cfg = resolve_channel(args.channel)
    profile = cfg["_source_file"]
    purge_expired()
    acquire_lock(profile, wait=not args.no_wait)
    run_dir, run_id = new_run_dir(profile)
    prompt = build_prompt(profile, run_id, args.max_search, args.max_read)
    with open(os.path.join(run_dir, "prompt.md"), "w", encoding="utf-8") as f:
        f.write(prompt)
    print(f"[*] agy 调研 {cfg.get('channel_name')}：{os.path.relpath(run_dir, REPO)}（通常 6–8 分钟）", flush=True)
    meta = run_agy(run_dir, run_id, prompt, args.max_search, args.max_read, args.model)
    write_json(os.path.join(run_dir, "agy_meta.json"), meta)
    release_lock()
    if meta["guard"]:
        print(f"[!] 本轮被守护拦截：{meta['guard']}。结果不可用，停下汇报。", file=sys.stderr)
    rep = build_report(run_dir, profile, meta, api_enabled(args), args.max_api_searches, args.check_keywords,
                       with_crossref=not args.no_crossref)
    print_summary(rep, run_dir)
    sys.exit(2 if meta["guard"] or rep.get("error") else 0)


def cmd_import(args):
    cfg = resolve_channel(args.channel)
    profile = cfg["_source_file"]
    run_dir, _ = new_run_dir(profile)
    shutil.copyfile(args.output, os.path.join(run_dir, "agy_stdout.txt"))
    meta = {"brain": os.path.abspath(args.brain), "rc": None, "guard": None, "secs": None,
            "model": "imported", "imported_from": os.path.abspath(args.output)}
    write_json(os.path.join(run_dir, "agy_meta.json"), meta)
    rep = build_report(run_dir, profile, meta, api_enabled(args), args.max_api_searches, args.check_keywords,
                       with_crossref=not args.no_crossref)
    print_summary(rep, run_dir)


def cmd_verify(args):
    run_dir = os.path.abspath(args.run_dir)
    old = load_json(os.path.join(run_dir, "report.json"), None)
    meta = load_json(os.path.join(run_dir, "agy_meta.json"), None)
    if not old or not meta:
        sys.exit(f"[!] {run_dir} 不是调研输出目录")
    rep = build_report(run_dir, old["channel"]["profile"], meta, api_enabled(args),
                       args.max_api_searches, args.check_keywords, args.refresh_demand,
                       with_crossref=not args.no_crossref)
    print_summary(rep, run_dir)


def cmd_demand(args):
    for q in args.query:
        try:
            d = demand_for(q)
        except YouTubeApiError as e:
            sys.exit(f"[!] {q}: {e}")
        print(f"== {q}\n   {demand_line(d)}")
        for ex in d["top"]:
            print(f"   top: {ex['title']} — {ex['channel']}（订阅 {fmt_int(ex['subs'])}）"
                  f" {fmt_int(ex['views'])} 播放 {ex['published']}")
        for ex in d["small_hit_examples"]:
            print(f"   中小频道: {ex['title']} — {ex['channel']}（订阅 {fmt_int(ex['subs'])}）"
                  f" {fmt_int(ex['views'])} 播放 {ex['published']}")
    print(f"[*] 今天（太平洋时间）配额记账：{quota_today()}")


def cmd_prompt(args):
    cfg = resolve_channel(args.channel)
    print(build_prompt(cfg["_source_file"], "PREVIEW", args.max_search, args.max_read))


def cmd_check_key(args):
    ledger = load_json(LEDGER_PATH, [])
    vid = next((video_id_of(e.get("public_url") or e.get("video_url") or "") or e.get("youtube_video_id")
                for e in ledger if (e.get("public_url") or e.get("video_url") or e.get("youtube_video_id"))), None)
    if not vid:
        sys.exit("[!] 台账里找不到可用于测试的公开视频")
    try:
        stats = yt_video_stats([vid])
    except YouTubeApiError as e:
        sys.exit(f"[!] 密钥不可用：{e}")
    st = stats.get(vid)
    if not st:
        sys.exit(f"[!] 接口通了，但没查到视频 {vid}（可能不是公开视频）")
    print(f"[+] 密钥可用：视频 {vid} 播放 {fmt_int(st['views'])}，发布于 {st['published']}")
    print(f"[*] 今天（太平洋时间）配额记账：{quota_today()}")


def cmd_render(args):
    """只用 report.json 重写 report.md；存了原始结果的需求数据按当前口径离线重算，不调接口。"""
    path = os.path.join(os.path.abspath(args.run_dir), "report.json")
    rep = load_json(path, None)
    if not rep:
        sys.exit(f"[!] 找不到 {path}")
    for sec in ("keyword_review", "proposed_keywords", "topic_candidates"):
        for item in rep.get(sec, []):
            api = item.get("api")
            if api and api.get("rows") is not None:
                item["api"] = dict(demand_metrics(api["rows"], api["query"], api["fetched_at"]),
                                   **({"carried_over": True} if api.get("carried_over") else {}))
    write_json(path, rep)
    with open(os.path.join(os.path.dirname(path), "report.md"), "w", encoding="utf-8") as f:
        f.write(render_markdown(rep))
    print_summary(rep, os.path.dirname(path))


def cmd_quota(args):
    """只看本地记账，不调接口；控制台（Google Cloud → YouTube Data API v3 → 配额）才是准数，且会延迟几分钟。"""
    print(f"今天（太平洋时间 {pt_today()}）本地记账：")
    for name, limit in ((BUCKET_SEARCH, 100), (BUCKET_BATCH, 10000), (BUCKET_GENERAL, 10000)):
        print(f"  {name:40s} {quota_today().get(name, 0):>6} / {limit}")
    print(f"  本工具的搜索预算：{SEARCH_DAILY_BUDGET}（TOPIC_RESEARCH_SEARCH_BUDGET 可改）")


def cmd_purge(args):
    print(f"[+] 清除了 {purge_expired()} 份超过 {RETENTION_DAYS} 天的 API 数据")


def main():
    p = argparse.ArgumentParser(description="Phase 0 选题调研：agy 检索 + 本地核对 + YouTube Data API")
    sub = p.add_subparsers(dest="cmd", required=True)

    def api_opts(sp):
        sp.add_argument("--no-api", action="store_true", help="不调用 YouTube Data API")
        sp.add_argument("--max-api-searches", type=int, default=12,
                        help="本轮最多用几次 search.list（默认 12；官方默认配额每天 100 次）")
        sp.add_argument("--check-keywords", action="store_true",
                        help="也给现有 topic_keywords 查需求（会多用搜索配额）")
        sp.add_argument("--no-crossref", action="store_true",
                        help="不按 DOI 反查 Crossref（沿用上一版报告里的核对结果）")

    # 2026-09-21 选题卡要 agy 另找一手研究，检索预算从 25/12 提到 35/16
    def agy_opts(sp):
        sp.add_argument("--max-search", type=int, default=35, help="提示词里的 search_web 上限（硬上限为 2 倍）")
        sp.add_argument("--max-read", type=int, default=16, help="提示词里的 read_url_content 上限（硬上限为 2 倍）")

    sp = sub.add_parser("run", help="跑一轮 agy 调研并生成报告")
    sp.add_argument("--channel", required=True)
    sp.add_argument("--model", default=AGY_MODEL)
    sp.add_argument("--no-wait", action="store_true", help="锁被占用时立即以退出码 75 返回")
    agy_opts(sp)
    api_opts(sp)
    sp.set_defaults(func=cmd_run)

    sp = sub.add_parser("import", help="用已有的 agy 记录生成报告（不重新跑 agy）")
    sp.add_argument("--channel", required=True)
    sp.add_argument("--brain", required=True, help="~/.gemini/antigravity-cli/brain/<id>")
    sp.add_argument("--output", required=True, help="agy 的标准输出文件")
    api_opts(sp)
    sp.set_defaults(func=cmd_import)

    sp = sub.add_parser("verify", help="对已有调研目录重新核对并重写报告（已有需求数据的项默认不重搜）")
    sp.add_argument("run_dir")
    sp.add_argument("--refresh-demand", action="store_true", help="已有需求数据的项也重新搜索（花搜索配额）")
    api_opts(sp)
    sp.set_defaults(func=cmd_verify)

    sp = sub.add_parser("demand", help="只用 YouTube Data API 查几个搜索词的需求数据")
    sp.add_argument("--query", action="append", required=True)
    sp.set_defaults(func=cmd_demand)

    sp = sub.add_parser("prompt", help="打印将发给 agy 的提示词")
    sp.add_argument("--channel", required=True)
    agy_opts(sp)
    sp.set_defaults(func=cmd_prompt)

    sp = sub.add_parser("check-key", help=f"用 1 次请求确认 {API_KEY_ENV} 可用")
    sp.set_defaults(func=cmd_check_key)

    sp = sub.add_parser("quota", help="显示今天的本地配额记账（不调接口）")
    sp.set_defaults(func=cmd_quota)

    sp = sub.add_parser("render", help="不调接口，用 report.json 重写 report.md")
    sp.add_argument("run_dir")
    sp.set_defaults(func=cmd_render)

    sp = sub.add_parser("purge", help="清除超过 30 天的 YouTube API 数据")
    sp.set_defaults(func=cmd_purge)

    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
