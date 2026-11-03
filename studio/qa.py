"""
qa.py - machine QA of a finished master (out/final_1080p_en.mp4), no human in the loop.

    python3 -m studio qa <project> [--no-fix] [--video <path>]

Checks, all deterministic:

  file       the master exists and ffprobe reads it (2026-09-17 a re-burn died half way
             and left a shipped master without its moov atom)
  video      1920x1080, constant frame rate
  audio      AAC, 48 kHz, stereo (the first long masters shipped mono)
  decode     ffmpeg decodes it end to end without an error line
  black      no stretch >= 0.3 s where even the brightest pixel is dark (see _black_runs;
             blackdetect misreads our white-on-black line art)
  silence    no stretch >= 1.5 s under -45 dB (the BGM runs under the whole video)
  timeline   duration = manifest timeline + preroll (+-0.5 s)
  av_sync    audio and video streams end together (+-0.1 s)
  format     the channel's format spec (studio/editorial.py): a long episode under 8 minutes
             cannot run mid-roll ads and fails; the rest only warns
  loudness   integrated -14 LUFS +-1 LU, true peak <= -1.0 dBTP (+0.5 dB for the AAC encode)
  subtitles  every script word is on a card, cards do not overlap or run past the end
  ledger     a published / scheduled master still has the sha256 recorded at publish time

Failure policy (Operator 2026-09-21): a failure that a free, local, repeatable step fixes
(master, burn) is fixed once automatically and checked again. Anything else, a second
failure, or any master the ledger lists as published / scheduled, stops with a one-line
report and a suggested action; nothing that spends Flow credits, regenerates pictures or
touches published content runs on its own. Exit code 0 = pass (warnings allowed),
1 = needs the Operator.
"""

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from studio import editorial
from studio.channel_config import get_channel_format
from studio.ledger import load_ledger, locked_entry_for
from studio.manifest import load_manifest, preroll_sec
from studio.subtitle_cards import sanitize_display_text
from studio.subtitles import DEFAULT_BURN_OUTPUT, DEFAULT_CARDS_FILE, load_cards

FFMPEG = os.environ.get("STUDIO_FFMPEG", "ffmpeg")
FFPROBE = os.environ.get("STUDIO_FFPROBE", "ffprobe")

QA_REPORT = os.path.join("out", "qa_report.json")
QA_LOG_DIR = os.path.join("out", "qa")

WIDTH, HEIGHT = 1920, 1080
AUDIO_CODEC, AUDIO_RATE, AUDIO_CHANNELS = "aac", 48000, 2
BLACK_MIN_SEC, BLACK_YMAX, OUTRO_SEC = 0.3, 40, 1.0
SILENCE_DB, SILENCE_MIN_SEC = -45, 1.5
TIMELINE_TOL_SEC = 0.5
AV_SYNC_TOL_SEC = 0.1
# A last card that ends a hair after the picture is cut by the player; past this it is
# misaligned (2026-09-21: Yawning ends its last card 0.07 s after the video).
SUB_TAIL_TOL_SEC = 0.25
TARGET_I, TARGET_TP, LOUDNESS_TOL_LU, TP_ENCODE_MARGIN_DB = -14.0, -1.0, 1.0, 0.5

# Steps QA may re-run by itself: free, local, repeatable. In pipeline order.
AUTO_STEPS = ("master", "burn")


@dataclass
class Check:
    id: str
    level: str                      # PASS | WARN | FAIL
    detail: str
    fix: Tuple[str, ...] = ()       # AUTO_STEPS that should cure a FAIL
    advice: str = ""                # what the Operator would do when no step can


@dataclass
class QAResult:
    project: str
    video: str
    checks: List[Check] = field(default_factory=list)
    fixed_with: List[str] = field(default_factory=list)
    level: str = "PASS"
    summary: str = ""

    def failing(self) -> List[Check]:
        return [c for c in self.checks if c.level == "FAIL"]

    def warnings(self) -> List[Check]:
        return [c for c in self.checks if c.level == "WARN"]


# ---------------------------------------------------------------- probes

def _probe(path: str) -> Optional[Dict[str, Any]]:
    try:
        out = subprocess.run([FFPROBE, "-v", "error", "-show_streams", "-show_format", "-of", "json", path],
                             capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if out.returncode != 0:
        return None
    try:
        return json.loads(out.stdout)
    except ValueError:
        return None


def _rate(value: str) -> float:
    try:
        num, _, den = str(value).partition("/")
        return float(num) / float(den or 1)
    except (ValueError, ZeroDivisionError):
        return 0.0


def _black_runs(stats_file: str, total: float) -> List[Tuple[float, float]]:
    """Stretches >= BLACK_MIN_SEC where no pixel of the frame is brighter than BLACK_YMAX.

    blackdetect (share of dark pixels) cannot tell our style from a dead frame: a white
    line drawing on pure black is 99% dark pixels. 2026-09-21 it flagged 8 of 9 published
    shorts, every hit a drawn frame; the brightest pixel tells them apart (drawn frames
    191-255, a dead frame < 20). A dark stretch that starts in the last second is the
    outro fade and is not reported."""
    frames: List[Tuple[float, float]] = []
    t = None
    with open(stats_file, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            m = re.search(r"pts_time:([\d.]+)", line)
            if m:
                t = float(m.group(1))
                continue
            m = re.search(r"lavfi\.signalstats\.YMAX=([\d.]+)", line)
            if m and t is not None:
                frames.append((t, float(m.group(1))))
    step = min((b[0] - a[0] for a, b in zip(frames, frames[1:]) if b[0] > a[0]), default=1 / 24)
    runs, start, last = [], None, None
    for t, ymax in frames + [(float("inf"), 255.0)]:
        if ymax < BLACK_YMAX:
            start = t if start is None else start
            last = t
        elif start is not None:
            if last + step - start >= BLACK_MIN_SEC and start < total - OUTRO_SEC:
                runs.append((start, last + step))
            start = None
    return runs


def _scan(path: str, total: float) -> Dict[str, Any]:
    """One decode pass: error lines, black stretches, silent stretches."""
    fd, stats = tempfile.mkstemp(prefix="studio-qa-", suffix=".txt")
    os.close(fd)
    try:
        cmd = [FFMPEG, "-nostdin", "-v", "info", "-i", path,
               "-vf", f"scale=960:-2,signalstats,metadata=print:key=lavfi.signalstats.YMAX:file={stats}",
               "-af", f"silencedetect=n={SILENCE_DB}dB:d={SILENCE_MIN_SEC}", "-f", "null", "-"]
        run = subprocess.run(cmd, capture_output=True, text=True)
        black = _black_runs(stats, total)
    finally:
        os.remove(stats)
    lines = run.stderr.splitlines()
    errors = [l for l in lines if re.search(r"\berror\b", l, re.I)]
    silence, start = [], None
    for l in lines:
        m = re.search(r"silence_start: (-?[\d.]+)", l)
        if m:
            start = float(m.group(1))
        m = re.search(r"silence_end: ([\d.]+)", l)
        if m and start is not None:
            silence.append((start, float(m.group(1))))
            start = None
    if start is not None:
        silence.append((start, None))
    return {"rc": run.returncode, "errors": errors[:5], "black": black, "silence": silence}


def _loudness(path: str) -> Dict[str, Optional[float]]:
    run = subprocess.run([FFMPEG, "-nostdin", "-hide_banner", "-i", path, "-map", "0:a:0",
                          "-af", "ebur128=peak=true", "-f", "null", "-"], capture_output=True, text=True)
    tail = run.stderr[run.stderr.rfind("Summary:"):] if "Summary:" in run.stderr else ""
    i = re.search(r"I:\s+(-?[\d.]+|-inf)\s+LUFS", tail)
    tp = re.search(r"Peak:\s+(-?[\d.]+|-inf)\s+dBFS", tail)
    val = lambda m: None if not m or m.group(1) == "-inf" else float(m.group(1))
    return {"integrated_lufs": val(i), "true_peak_dbtp": val(tp)}


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _tokens(text: str) -> List[str]:
    return [t for t in re.findall(r"[a-z0-9]+", sanitize_display_text(text or "").lower().replace("'", ""))]


# ---------------------------------------------------------------- checks

def run_checks(project_dir: str, video: Optional[str] = None) -> QAResult:
    project_dir = os.path.abspath(project_dir)
    manifest = load_manifest(project_dir)
    video = os.path.abspath(video or os.path.join(project_dir, DEFAULT_BURN_OUTPUT))
    res = QAResult(project=project_dir, video=video)
    add = res.checks.append
    locked = locked_entry_for(video)

    info = _probe(video) if os.path.isfile(video) else None
    if not info:
        what = "不存在" if not os.path.isfile(video) else "读不出来（ffprobe 失败，常见于写到一半中断）"
        add(Check("file", "FAIL", f"成片{what}", fix=("burn",), advice="重跑 burn"))
        return res
    add(Check("file", "PASS", f"{os.path.getsize(video) / 1048576:.1f} MB"))

    streams = info.get("streams") or []
    v = next((s for s in streams if s.get("codec_type") == "video"), None)
    a = next((s for s in streams if s.get("codec_type") == "audio"), None)
    total = float((info.get("format") or {}).get("duration") or 0.0)

    if not v:
        add(Check("video", "FAIL", "没有视频流", fix=("burn",)))
    else:
        size = f"{v.get('width')}x{v.get('height')}"
        r, avg = _rate(v.get("r_frame_rate")), _rate(v.get("avg_frame_rate"))
        exp_w = int(manifest.resolution[0]) if manifest.resolution and len(manifest.resolution) >= 2 else WIDTH
        exp_h = int(manifest.resolution[1]) if manifest.resolution and len(manifest.resolution) >= 2 else HEIGHT
        problems = ([f"分辨率 {size}（应为 {exp_w}x{exp_h}）"] if (v.get("width"), v.get("height")) != (exp_w, exp_h) else []) + \
                   ([f"帧率不恒定 r={r:.3f} avg={avg:.3f}"] if r and avg and abs(r - avg) > 0.01 else [])
        add(Check("video", "FAIL" if problems else "PASS", "；".join(problems) or f"{size} @ {r:g}fps",
                  advice="分辨率不对多半是超分没跑：重跑 studio sr 再 burn" if problems else ""))

    if not a:
        add(Check("audio", "FAIL", "没有音轨", fix=("master", "burn")))
    else:
        got = (a.get("codec_name"), int(a.get("sample_rate") or 0), int(a.get("channels") or 0))
        want = (AUDIO_CODEC, AUDIO_RATE, AUDIO_CHANNELS)
        add(Check("audio", "PASS" if got == want else "FAIL",
                  f"{got[0]} {got[1]}Hz {got[2]}ch" + ("" if got == want else f"（应为 aac 48000Hz 2ch）"),
                  fix=() if got == want else ("master", "burn")))

    scan = _scan(video, total)
    add(Check("decode", "FAIL" if scan["errors"] or scan["rc"] else "PASS",
              "；".join(scan["errors"][:2]) or ("解码退出码 %d" % scan["rc"] if scan["rc"] else "完整解码无报错"),
              fix=("burn",) if scan["errors"] or scan["rc"] else ()))
    black = [f"{s:.1f}–{e:.1f}s" for s, e in scan["black"]]
    add(Check("black", "FAIL" if black else "PASS", "黑屏 " + "、".join(black[:5]) if black else "无",
              fix=("burn",) if black else (),
              advice="黑屏来自素材本身时 burn 修不好：查对应镜头的 clip" if black else ""))
    quiet = [f"{s:.1f}–{e:.1f}s" if e is not None else f"{s:.1f}s–结尾" for s, e in scan["silence"]]
    add(Check("silence", "FAIL" if quiet else "PASS", "静音 " + "、".join(quiet[:5]) if quiet else "无",
              fix=("master", "burn") if quiet else ()))

    head = preroll_sec(manifest)
    ends = [s.end_sec for s in manifest.clips if s.end_sec is not None]
    timeline = max(ends) if ends and len(ends) == len(manifest.clips) else \
        sum(float(s.duration_sec or 0) for s in manifest.clips)
    expected = timeline + head
    off = total - expected
    add(Check("timeline", "PASS" if abs(off) <= TIMELINE_TOL_SEC else "FAIL",
              f"成片 {total:.2f}s，manifest 时间轴 {timeline:.2f}s + 片头 {head:.1f}s（差 {off:+.2f}s）",
              advice="" if abs(off) <= TIMELINE_TOL_SEC else "成片和时间轴对不上：检查 stitch / sr 的输入是否完整"))

    if v and a:
        vd, ad = float(v.get("duration") or total), float(a.get("duration") or total)
        add(Check("av_sync", "PASS" if abs(vd - ad) <= AV_SYNC_TOL_SEC else "FAIL",
                  f"视频 {vd:.3f}s / 音频 {ad:.3f}s", fix=() if abs(vd - ad) <= AV_SYNC_TOL_SEC else ("master", "burn")))

    channel = ((manifest.publish or {}).get("profile") or "").strip()
    manifest_fmt = (manifest.extra.get("format") or "").strip() if hasattr(manifest, "extra") else ""
    if not manifest_fmt and manifest.aspect_ratio == "9:16":
        manifest_fmt = "short"
    fmt = manifest_fmt or (get_channel_format(channel) if channel else ("long" if manifest.asset_type == "image" else "standard"))
    issues = editorial.check_duration(fmt, total, head)
    if not issues:
        add(Check("format", "PASS", f"{fmt}：{editorial.format_spec(fmt).summary_zh.split('，')[0]}"))
    for level, msg in issues:
        add(Check("format", level, f"{fmt}：{msg}",
                  advice="长篇不满 8 分钟：回到选题和稿子补事实，不要注水；Short 必须严格 < 59.5 秒" if level == "FAIL" else ""))

    loud = _loudness(video)
    i, tp = loud["integrated_lufs"], loud["true_peak_dbtp"]
    ok = i is not None and abs(i - TARGET_I) <= LOUDNESS_TOL_LU and (tp is None or tp <= TARGET_TP + TP_ENCODE_MARGIN_DB)
    add(Check("loudness", "PASS" if ok else "FAIL", f"{i} LUFS / 真峰值 {tp} dBTP",
              fix=() if ok else ("master", "burn")))

    cards_path = os.path.join(project_dir, DEFAULT_CARDS_FILE)
    if not os.path.isfile(cards_path):
        add(Check("subtitles", "FAIL", f"缺 {DEFAULT_CARDS_FILE}", advice="跑 studio cards 再 burn"))
    else:
        cards = load_cards(cards_path)
        script = [t for s in manifest.clips for t in _tokens(s.vo_en)]
        shown = [t for c in cards for t in _tokens(c.get("text", ""))]
        problems = []
        if script and shown != script:
            missing = len(script) - sum(1 for _ in _common(script, shown))
            problems.append(f"字幕和稿子对不上：稿子 {len(script)} 词，字幕 {len(shown)} 词，差 {missing} 处")
        late = [c for c in cards if float(c.get("end", 0)) > total + SUB_TAIL_TOL_SEC]
        if late:
            problems.append(f"{len(late)} 张卡超出成片结尾")
        overlaps = sum(1 for p, c in zip(cards, cards[1:]) if float(c.get("start", 0)) < float(p.get("end", 0)) - 0.01)
        if overlaps:
            problems.append(f"{overlaps} 处字幕重叠")
        add(Check("subtitles", "FAIL" if problems else "PASS", "；".join(problems) or f"{len(cards)} 张卡，覆盖全部 {len(script)} 词",
                  advice="稿子改过但字幕没重做：重跑 whisper 和 studio cards 再 burn" if problems else ""))

    if locked:
        recorded = locked.get("video_sha256")
        if recorded:
            same = _sha256(video) == recorded
            add(Check("ledger", "PASS" if same else "FAIL",
                      f"{locked.get('status')}：和发布时登记的 sha256 {'一致' if same else '不一致'}",
                      advice="" if same else "已发布成片的本地文件被改过：不要重渲，需要存档就从 Studio 下载"))
        else:
            add(Check("ledger", "WARN", f"{locked.get('status')}：台账没记 sha256，无法比对"))
    return res


def _common(a: Sequence[str], b: Sequence[str]):
    """Matched tokens of two sequences (difflib blocks)."""
    import difflib
    for block in difflib.SequenceMatcher(None, a, b, autojunk=False).get_matching_blocks():
        for k in range(block.size):
            yield a[block.a + k]


# ---------------------------------------------------------------- policy

def _run_step(step: str, project_dir: str, log_dir: str) -> Tuple[bool, str]:
    os.makedirs(log_dir, exist_ok=True)
    log = os.path.join(log_dir, f"fix-{time.strftime('%Y%m%d-%H%M%S')}-{step}.log")
    repo = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    with open(log, "w", encoding="utf-8") as f:
        rc = subprocess.run([sys.executable, "-m", "studio", step, project_dir],
                            cwd=repo, stdout=f, stderr=subprocess.STDOUT).returncode
    return rc == 0, f"日志 {os.path.relpath(log, project_dir)}"


def summarize(res: QAResult) -> str:
    fails, warns = res.failing(), res.warnings()
    if not fails:
        head = "QA 通过" + (f"（自动重跑了 {'、'.join(res.fixed_with)} 后）" if res.fixed_with else "")
        return head + (f"；{len(warns)} 条警告：" + "；".join(w.detail for w in warns) if warns else "")
    first = fails[0]
    advice = next((c.advice for c in fails if c.advice), "") or (
        f"重跑 {'、'.join(first.fix)}" if first.fix else "看 out/qa_report.json")
    tried = f"（已自动重跑 {'、'.join(res.fixed_with)}，仍未通过）" if res.fixed_with else ""
    return f"QA 未通过{tried}：" + "；".join(f"[{c.id}] {c.detail}" for c in fails) + f"。建议：{advice}"


def run_qa(project_dir: str, video: Optional[str] = None, autofix: bool = True,
           fixer: Optional[Callable[[str], Tuple[bool, str]]] = None) -> QAResult:
    """Check, re-run the fixable steps once (``fixer(step) -> (ok, note)``; default:
    ``python3 -m studio <step> <project>``), check again, write out/qa_report.json."""
    project_dir = os.path.abspath(project_dir)
    res = run_checks(project_dir, video)
    locked = locked_entry_for(res.video)
    steps = [s for s in AUTO_STEPS if any(s in c.fix for c in res.failing())]
    if autofix and steps and not locked and video is None:
        log_dir = os.path.join(project_dir, QA_LOG_DIR)
        run = fixer or (lambda step: _run_step(step, project_dir, log_dir))
        done = []
        for step in steps:
            print(f"[qa] fixable failure, re-running {step} once")
            ok, note = run(step)
            done.append(step)
            if not ok:
                res.checks.append(Check("autofix", "FAIL", f"自动重跑 {step} 失败：{note}"))
                break
        else:
            res = run_checks(project_dir, video)
        res.fixed_with = done
    res.level = "FAIL" if res.failing() else ("WARN" if res.warnings() else "PASS")
    res.summary = summarize(res)
    report = os.path.join(project_dir, QA_REPORT)
    os.makedirs(os.path.dirname(report), exist_ok=True)
    with open(report, "w", encoding="utf-8") as f:
        json.dump({"checked_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), **asdict(res)}, f, ensure_ascii=False, indent=2)
    return res
