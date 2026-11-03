"""Authoritative format specifications, narrative rotation and opening checks.

FORMAT_SPECS defines planning windows, hard full-video limits, shot and word
budgets, effective planning pace and source minimums. The linter, QA and topic
planner read the same values; documentation links here instead of maintaining a
second set of duration/word limits. A planning pace is not a runtime TTS promise.

Short/standard/sample windows exclude the preroll; long includes it. The Shorts
ceiling applies to the entire video. Assets can come from Vids/Flow or images as
chosen by the manifest and account capability. Related video is channel gated.
Rotation compares the current channel and recent episodes across configured
channels; it does not assume a fixed number of channels.
"""

import glob
import json
import os
import re
from collections import Counter
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
LEDGER_PATH = os.path.join(REPO, "registry", "published_ledger.json")
PROJECTS_DIR = os.path.join(REPO, "projects")


# ---------------------------------------------------------------- formats

@dataclass(frozen=True)
class FormatSpec:
    key: str
    skill: str
    body_sec: Tuple[int, int]        # target window
    count_preroll: bool              # False: the window applies to duration - preroll
    fail_below_sec: Optional[int]    # hard floor on the full video, None = warn only
    clips: Tuple[int, int]
    words: Tuple[int, int]
    wpm_effective: int
    min_sources: int
    target_sec: int                  # planning target (topic calendar)
    summary_zh: str
    fail_above_sec: Optional[float] = None  # hard ceiling on the full video (e.g. < 59.5s for Shorts)


FORMAT_SPECS: Dict[str, FormatSpec] = {
    "short": FormatSpec(
        key="short", skill="/stickman", body_sec=(25, 58), count_preroll=False,
        fail_below_sec=22, clips=(3, 8), words=(50, 135), wpm_effective=130,
        min_sources=1, target_sec=40,
        summary_zh="伴生引流 Short 正片 25–58 秒（三档方差矩阵：28–36s 极速破局 / 40–48s 叙事案例 / 50–58s 深度微片，相邻两期严禁同档）；"
                   "保留 1.0 秒片头叮，全片严格 < 59.5 秒，只拆长片最反直觉的 1 个核心机制，结尾 CTA 按频道功能设置，仅支持时引导点击 Related video",
        fail_above_sec=59.5,
    ),
    "standard": FormatSpec(
        key="standard", skill="/stickman", body_sec=(140, 180), count_preroll=False,
        fail_below_sec=None, clips=(15, 18), words=(270, 380), wpm_effective=115,
        min_sources=1, target_sec=170,
        summary_zh="短篇正片 140–180 秒（不含片头静默），15–18 个视频镜头，稿子 270–380 词；"
                   "180 秒是预算上限，事实不够就短，不注水",
    ),
    "long": FormatSpec(
        key="long", skill="/stickman-long", body_sec=(500, 900), count_preroll=True,
        fail_below_sec=480, clips=(45, 60), words=(1400, 2000), wpm_effective=155,
        min_sources=3, target_sec=540,
        summary_zh="长篇 500–900 秒（8 分 20 秒–15 分钟），全片硬下限 480 秒，45–60 个独立分镜，稿子 1400–2000 词；"
                   "选题要有至少 3 篇一手研究撑得起这个长度",
    ),
    "sample": FormatSpec(
        key="sample", skill="/stickman", body_sec=(8, 30), count_preroll=False,
        fail_below_sec=None, clips=(1, 3), words=(15, 60), wpm_effective=115,
        min_sources=1, target_sec=10,
        summary_zh="样片/微片 8–30 秒，1–3 个镜头，稿子 15–60 词",
    ),
}


def format_spec(fmt: str) -> FormatSpec:
    return FORMAT_SPECS.get((fmt or "").strip().lower()) or FORMAT_SPECS["standard"]


def describe_format(fmt: str) -> str:
    return format_spec(fmt).summary_zh


def word_gate(fmt: str) -> Tuple[int, int]:
    return format_spec(fmt).words


def check_duration(fmt: str, total_sec: float, preroll_sec: float = 0.0) -> List[Tuple[str, str]]:
    """``[(level, message)]`` with level FAIL or WARN; empty means inside the spec."""
    spec = format_spec(fmt)
    lo, hi = spec.body_sec
    measured = total_sec if spec.count_preroll else max(0.0, total_sec - (preroll_sec or 0.0))
    label = "全片" if spec.count_preroll else "正片（不含片头静默）"
    out: List[Tuple[str, str]] = []
    if spec.fail_below_sec is not None and total_sec < spec.fail_below_sec:
        if spec.key == "long":
            out.append(("FAIL", f"全片 {total_sec:.1f}s，不满 {spec.fail_below_sec // 60} 分钟，低于制作格式硬下限"))
        else:
            out.append(("FAIL", f"全片 {total_sec:.1f}s，低于下限 {spec.fail_below_sec}s"))
    elif measured < lo:
        out.append(("WARN", f"{label} {measured:.1f}s，低于 {lo}s（补事实，不注水）"))
    if spec.fail_above_sec is not None and total_sec >= spec.fail_above_sec:
        out.append(("FAIL", f"全片 {total_sec:.1f}s（含片头 {preroll_sec:.1f}s），达到或超过 {spec.fail_above_sec}s 上限"))
    elif measured > hi:
        out.append(("WARN", f"{label} {measured:.1f}s，超过 {hi}s 预算"))
    return out


# ---------------------------------------------------------------- narrative types

NARRATIVE_TYPES: Dict[str, Tuple[str, str]] = {
    "mechanism":  ("机制拆解", "身体或大脑里到底发生了什么，一步步拆开"),
    "evolution":  ("演化溯源", "为什么演化把它造成这样，从远古处境讲回今天"),
    "myth_check": ("辟谣核查", "流行说法和研究原文对不对得上，差在哪"),
    "experiment": ("实验复盘", "一个关键研究怎么做的、结果是什么、局限在哪、对你意味着什么"),
    "contested":  ("争议对决", "几种解释谁更站得住，证据停在哪，哪里还不知道"),
    "protocol":   ("操作协议", "一条具体规则，讲清为什么有效，再一步步照做"),
    "comparison": ("对照", "两种做法或两类人并排比，差在哪、为什么"),
}

ROTATION_MATRIX_WINDOW = 8     # latest episodes across all channels
ROTATION_MATRIX_MAX = 3        # one type may take at most 3 of those 8


def narrative_label(key: Optional[str]) -> str:
    if not key:
        return "未标"
    name = NARRATIVE_TYPES.get(key, (key,))[0]
    return f"{name}（{key}）"


def narrative_menu_zh() -> str:
    return "\n".join(f"- `{k}` {v[0]}：{v[1]}" for k, v in NARRATIVE_TYPES.items())


# ---------------------------------------------------------------- ledger history

def load_ledger(path: str = LEDGER_PATH) -> List[Dict[str, Any]]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def episodes(ledger: Optional[List[Dict[str, Any]]] = None,
             exclude_slug: Optional[str] = None) -> List[Dict[str, Any]]:
    """Ledger entries with a publish time, oldest first."""
    rows = [e for e in (ledger if ledger is not None else load_ledger())
            if e.get("published_at") and e.get("project_slug") != exclude_slug]
    return sorted(rows, key=lambda e: e["published_at"])


def channel_types(channel: str, ledger: Optional[List[Dict[str, Any]]] = None,
                  exclude_slug: Optional[str] = None) -> List[Optional[str]]:
    """This channel's narrative types, most recent first (None = not labelled)."""
    return [e.get("narrative_type") for e in reversed(episodes(ledger, exclude_slug))
            if e.get("channel_profile") == channel]


def matrix_types(ledger: Optional[List[Dict[str, Any]]] = None, exclude_slug: Optional[str] = None,
                 window: int = ROTATION_MATRIX_WINDOW) -> List[Optional[str]]:
    return [e.get("narrative_type") for e in reversed(episodes(ledger, exclude_slug))][:window]


def rotation_verdict(channel: str, narrative_type: Optional[str],
                     ledger: Optional[List[Dict[str, Any]]] = None,
                     exclude_slug: Optional[str] = None) -> Dict[str, Any]:
    """FAIL when the type is missing/unknown or repeats this channel's previous episode;
    WARN when it already fills ROTATION_MATRIX_MAX of the latest episodes across channels."""
    ledger = ledger if ledger is not None else load_ledger()
    previous = channel_types(channel, ledger, exclude_slug)[:2]
    matrix = matrix_types(ledger, exclude_slug)
    reasons: List[str] = []
    level = "OK"
    if not narrative_type:
        level = "FAIL"
        reasons.append("没标叙事类型")
    elif narrative_type not in NARRATIVE_TYPES:
        level = "FAIL"
        reasons.append(f"{narrative_type!r} 不在类型清单里")
    else:
        if previous and previous[0] == narrative_type:
            level = "FAIL"
            reasons.append(f"和本频道上一期同为{narrative_label(narrative_type)}")
        used = sum(1 for t in matrix if t == narrative_type)
        if used >= ROTATION_MATRIX_MAX:
            level = "WARN" if level == "OK" else level
            reasons.append(f"跨频道最近 {len(matrix)} 期里已有 {used} 期是{narrative_label(narrative_type)}")
    return {"level": level, "reasons": reasons, "previous": previous,
            "matrix": dict(Counter(t or "未标" for t in matrix))}


# ---------------------------------------------------------------- openings

OPENING_WORDS = 75            # about the first 30 s at 150 wpm

# Seeded 2026-09-21 from our own scripts: 5 of 21 opened with one of these
# (3 channels). Banned in the first 30 s, like the SimonTalk opening blacklist.
OPENING_BLACKLIST: Sequence[Tuple[str, str]] = (
    (r"\bnot lazy\b|\baren't lazy\b", "not lazy"),
    (r"\bnot broken\b|\bisn't broken\b|\baren't broken\b", "not broken"),
    (r"\bnot slow\b|\baren't slow\b", "not slow"),
    (r"\bnot your fault\b", "not your fault"),
    (r"\bnothing (?:is )?wrong with you\b", "nothing wrong with you"),
)

_STOP = set("""
a an the and or of to in on at for from with by as is are was be been being it its this that these those
i we you he she they my our your their me us them why how what when where which who do does did doing
get gets make makes made have has had feel feels can could should would will won t don s so just really
actually some most more very not no but if then than there here into out up down over like one two all
any every each own same too only also even still yet again ever never now re ve ll d m
""".split())


def project_dir_for(slug: str) -> Optional[str]:
    hits = glob.glob(os.path.join(PROJECTS_DIR, "**", slug), recursive=True)
    hits = [h for h in hits if os.path.isdir(h)]
    return hits[0] if hits else None


def script_text(project_dir: str) -> str:
    """The spoken English script: script_en.txt, else the manifest's spoken lines."""
    path = os.path.join(project_dir, "script_en.txt")
    if os.path.isfile(path):
        with open(path, "r", encoding="utf-8") as f:
            return f.read()
    path = os.path.join(project_dir, "manifest.json")
    if os.path.isfile(path):
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return " ".join(c.get("spoken_en") or c.get("vo_en") or "" for c in data.get("clips", []))
    return ""


def opening_words(text: str, n: int = OPENING_WORDS) -> List[str]:
    return re.findall(r"[a-z0-9']+", (text or "").lower().replace("’", "'"))[:n]


def _ngrams(words: List[str]) -> set:
    out = set()
    for size in (3, 4):
        for i in range(len(words) - size + 1):
            gram = tuple(words[i:i + size])
            if sum(1 for w in gram if w not in _STOP and not w.isdigit()) >= 2:
                out.add(gram)
    return out


def repeated_opening_ngrams(ledger: Optional[List[Dict[str, Any]]] = None,
                            exclude_slug: Optional[str] = None) -> Dict[Tuple[str, ...], int]:
    """3-4 word phrases (at least two content words) that already opened >= 2 of our
    published episodes, across all channels."""
    counts: Counter = Counter()
    for e in episodes(ledger, exclude_slug):
        pdir = project_dir_for(e.get("project_slug", ""))
        if pdir:
            counts.update(_ngrams(opening_words(script_text(pdir))))
    return {g: c for g, c in counts.items() if c >= 2}


def check_opening(text: str, ledger: Optional[List[Dict[str, Any]]] = None,
                  exclude_slug: Optional[str] = None) -> Tuple[List[str], List[str]]:
    """(fails, warns) for the first ~30 s of ``text``."""
    words = opening_words(text)
    head = " ".join(words)
    fails = [label for pattern, label in OPENING_BLACKLIST if re.search(pattern, head)]
    repeated = repeated_opening_ngrams(ledger, exclude_slug)
    warns = sorted({" ".join(g) for g in _ngrams(words) if g in repeated})
    return fails, warns
