"""视频号 AI 资讯卡片批量流水线：选题 → 素材 → 文案 → 插画 → 渲染 → 审片总表。

一次跑 N 条（默认 5），每条落在 experiments/shipinhao-card/<date>-<slug>/。
注意不能放进 projects/：日期开头的目录会被 auto_producer 当成中断项目扫描。

每条的产物：
    topic.json          选题原始候选（含 angle / slug）
    img/                素材图（推文卡、网页截图、og:image；不够 5 张时再补一张数据卡），img/sources.json 记来源
    source_texts.json   文案依据的素材原文（审片核事实用）
    copy.json           文案原始输出（含 violations）
    codex_mid.png       codex 生成的中部无字插画，已裁掉底部 6%（防右下角水印）；失败则没有，卡片只用素材图
    _gen/codex_mid.png  codex 原图，未裁边
    spec.json           card_video 渲染配置（另存 description/tags/short_title 便于发布）
    out/card.mp4        1080x1920 成片；out/still_*.png 三张抽帧
    review.png          三张抽帧横排缩略图，审片用
    publish/description.txt   简介 + 空行 + 标签一行
    publish/short_title.txt   视频号短标题
    result.json         本条的结果记录，审片总表按它汇总

台账 experiments/shipinhao-card/ledger.json 由 studio.card_topics 定义格式，本模块只追加
status=rendered / failed 的记录。审片总表 batch-<date>.md 汇总当天目录下所有 result.json，
同一天多次运行是累加而不是覆盖。

用法：
    python3 -m studio.card_batch run --n 5 [--date 20260930] [--workers 3] [--dry-run]
    python3 -m studio.card_batch rerender <项目目录>     改了 copy.json 或换了图之后，只重新渲染这一条
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import signal
import subprocess
import sys
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

from PIL import Image

from studio import card_copy, card_materials, card_topics, card_video

ROOT = Path(__file__).resolve().parent.parent
BASE = ROOT / "experiments" / "shipinhao-card"
BG_TEMPLATE = ROOT / "studio" / "assets" / "card" / "bg_default.png"
GEN_FRAME = ROOT / "reference" / "gen-frame.py"

MAX_IMAGES = 5              # 中部轮播最多几张（插画 + 素材图 + 数据卡）
MIN_SLIDES = 4              # 少于这个数，10 秒左右的片子里每张要停 3 秒以上，审片时提示
STILL_TIMES = [0.3, 3.0]    # 渲染时顺手导出的抽帧秒数，第三张取成片末尾
LAST_STILL_BACK = 0.1       # 末帧抽在结尾前多少秒
GEN_TIMEOUT = 480           # 单张插画的硬上限，gen-frame 自己的 codex 限时是 420 秒
THUMB_H = 640               # review.png 里每张抽帧的高度
WM_TRIM = 0.06              # 插画底部裁掉的比例：codex 出图偶尔在右下角盖半透明角标/水印，裁边最稳

ILLUS_GUARD = "画面里绝对不要出现任何文字、字母、数字、logo、水印；不画真实人物的脸，不仿冒任何名人。"
ILLUS_LAYOUT = "横版 16:9，白色或浅灰干净背景，边缘干净，适合放进竖屏视频中部的横条区域。"

_PRINT_LOCK = threading.Lock()
_LEDGER_LOCK = threading.Lock()
_REPORT_LOCK = threading.Lock()


def _log(slug: str, msg: str) -> None:
    with _PRINT_LOCK:
        print(f"[{slug}] {msg}", file=sys.stderr, flush=True)


def _rel(p) -> str:
    """相对仓库根的路径，写进总表和台账。"""
    return os.path.relpath(str(p), ROOT)


def _write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, ensure_ascii=False, indent=1, default=str)


def _safe_slug(slug: Any, fallback: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", str(slug or "").lower()).strip("-")[:40].strip("-")
    return s or fallback


def _dir_owner_key(d: Path) -> Optional[str]:
    """目录里 topic.json 记的选题 key；没有 topic.json（如手工样例目录）返回 None。"""
    try:
        return json.loads((d / "topic.json").read_text(encoding="utf-8")).get("key")
    except (OSError, ValueError, AttributeError):
        return None


def _unique_slugs(picks: List[dict], date: str) -> None:
    """slug 清洗并去重，原地改 pick["slug"]。
    撞名（同一批里重复，或 <date>-<slug> 目录已被别的选题/手工样例占用）就加 -2、-3；
    目录里的 topic.json 记的是同一个 key 才算「同一选题的重跑」，允许复用。"""
    seen = set()
    for i, t in enumerate(picks, 1):
        base = _safe_slug(t.get("slug"), f"topic-{i}")
        slug, k = base, 2
        while True:
            d = BASE / f"{date}-{slug}"
            taken = slug in seen or (d.exists() and (t.get("key") is None or _dir_owner_key(d) != t.get("key")))
            if not taken:
                break
            suffix = f"-{k}"
            slug = base[:40 - len(suffix)] + suffix
            k += 1
        seen.add(slug)
        t["slug"] = slug


# ---------------------------------------------------------------- 插画（codex）

def _trim_edge(src: Path, dest: Path) -> None:
    """插画底部裁掉 WM_TRIM，再按 16:9 居中裁宽，写成 RGB PNG（透明底铺白）。

    实测 3 张里有 1 张右下角带半透明水印，提示词里写了不要水印也拦不住；
    水印位置在最底部一条，裁边后视觉几乎无损。"""
    with Image.open(src) as im:
        if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
            rgba = im.convert("RGBA")
            flat = Image.new("RGB", rgba.size, (255, 255, 255))
            flat.paste(rgba, mask=rgba.getchannel("A"))
        else:
            flat = im.convert("RGB")
    w, h = flat.size
    nh = int(h * (1 - WM_TRIM))
    nw = min(w, int(nh * 16 / 9))
    left = (w - nw) // 2
    flat.crop((left, 0, left + nw, nh)).save(dest)


def gen_illustration(prompt: str, out_dir: Path, slug: str) -> Optional[str]:
    """调 reference/gen-frame.py 出中部 16:9 无字插画。成功返回相对 out_dir 的文件名，失败返回 None。

    codex 的工作目录是 --out 所在目录，所以在只放它自己产物的 out_dir/_gen/ 里出图，
    出完再拷成 out_dir/codex_mid.png，免得它顺手读到素材截图、文案而被带偏。"""
    prompt = (prompt or "").strip()
    if not prompt:
        return None
    if "不要出现任何文字" not in prompt or "真实人物" not in prompt:
        prompt = f"{prompt}\n{ILLUS_LAYOUT}\n{ILLUS_GUARD}"
    prompt_file = out_dir / "prompt_mid.txt"
    gen_dir = out_dir / "_gen"
    gen_png = gen_dir / "codex_mid.png"
    final_png = out_dir / "codex_mid.png"
    prompt_file.write_text(prompt + "\n", encoding="utf-8")
    gen_dir.mkdir(exist_ok=True)
    for old in (gen_png, final_png):
        if old.exists():
            old.unlink()   # 旧图会让 gen-frame 走「已存在跳过」，重跑必须先清
    cmd = [sys.executable, str(GEN_FRAME), "--prompt-file", str(prompt_file),
           "--out", str(gen_png), "--size", "16:9", "--backend", "codex"]
    _log(slug, "生成插画 (codex)")
    proc = subprocess.Popen(cmd, cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, start_new_session=True)
    try:
        log_text, _ = proc.communicate(timeout=GEN_TIMEOUT)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        log_text, _ = proc.communicate()
        log_text = (log_text or "") + f"\nTIMEOUT after {GEN_TIMEOUT}s"
    (out_dir / "gen_mid.log").write_text(log_text or "", encoding="utf-8")
    if proc.returncode != 0 or "BACKEND: codex" not in (log_text or ""):
        try:
            gen_dir.rmdir()   # 空目录清掉；有 rejected/ 隔离产物的非空目录保留作证据
        except OSError:
            pass
        return None
    try:
        with Image.open(gen_png) as im:
            im.verify()
        _trim_edge(gen_png, final_png)
    except Exception:  # noqa: BLE001 不是有效图片就当没出
        return None
    return final_png.name


# ---------------------------------------------------------------- 数据卡（素材图不够时补位）

def _source_label(texts: List[dict]) -> str:
    """数据卡页脚的来源：素材原文的站点域名，最多 2 个。"""
    hosts: List[str] = []
    for t in texts:
        host = (urlparse(t.get("url") or "").netloc or "").lower()
        host = host[4:] if host.startswith("www.") else host
        if host and host not in hosts:
            hosts.append(host)
    return " · ".join(hosts[:2])


def make_stat_card(copy: dict, texts: List[dict], out_dir: Path, n: int, notes: List[str],
                   sources: List[dict]) -> Optional[str]:
    """按 copy["stats"] 画数据卡 img/NN.png，登记进 img/sources.json 与 sources。
    stats 缺失，或数字在素材原文里对不上，就不画（记 notes），返回 None；成功返回相对 out_dir 的路径。"""
    if not copy.get("stats"):
        return None
    bad = card_copy.validate_stats(copy, texts)
    if bad:
        notes.append("数据卡没画：" + "；".join(bad))
        return None
    rel = f"img/{n:02d}.png"
    label = _source_label(texts)
    try:
        note = card_materials.stat_card(copy["stats"], str(out_dir / rel), source=label)
    except Exception as e:  # noqa: BLE001 画不出就跳过，不影响这条
        notes.append(f"数据卡没画：{type(e).__name__}: {e}")
        return None
    urls = [t.get("url") for t in texts if t.get("url")]
    sources.append({"path": rel, "kind": "stat_card", "from_url": urls[0] if urls else "", "note": note})
    sj = out_dir / "img" / "sources.json"
    try:
        meta = json.loads(sj.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        meta = {"images": [], "notes": []}
    meta.setdefault("images", []).append({"file": rel, "kind": "stat_card", "from_url": sources[-1]["from_url"],
                                          "note": note, "fetched_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")})
    _write_json(sj, meta)
    return rel


# ---------------------------------------------------------------- 抽帧与审片图

def _extract_last_still(mp4: str, dest: Path) -> Optional[str]:
    """成片时长渲染后才知道，末帧用 ffmpeg 从 mp4 结尾往前抽。"""
    cmd = ["ffmpeg", "-v", "error", "-y", "-sseof", f"-{LAST_STILL_BACK}", "-i", mp4,
           "-frames:v", "1", "-update", "1", str(dest)]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0 or not dest.is_file() or dest.stat().st_size == 0:
        return None
    return str(dest)


def make_review(stills: List[str], dest: Path) -> str:
    """把抽帧横排成一张缩略图（深色底，帧间留缝）。"""
    gap = 16
    thumbs = []
    for p in stills:
        with Image.open(p) as im:
            im = im.convert("RGB")
            w = max(1, round(im.width * THUMB_H / im.height))
            thumbs.append(im.resize((w, THUMB_H), Image.LANCZOS))
    total_w = gap + sum(t.width + gap for t in thumbs)
    sheet = Image.new("RGB", (total_w, THUMB_H + 2 * gap), (18, 18, 24))
    x = gap
    for t in thumbs:
        sheet.paste(t, (x, gap))
        x += t.width + gap
    sheet.save(dest)
    return str(dest)


# ---------------------------------------------------------------- spec 与发布文件

def _title_lines(title: Any) -> List[str]:
    if isinstance(title, str):
        title = re.split(r"[\n/|]", title)
    lines = [str(s).strip() for s in (title or []) if str(s).strip()]
    if not lines:
        raise ValueError("文案里没有标题")
    return lines[:2]


def _tags(tags: Any) -> List[str]:
    return [t if t.startswith("#") else f"#{t}" for t in (str(x).strip() for x in (tags or [])) if t]


def build_spec(copy: dict, images: List[str], out_dir: Path) -> dict:
    return {
        "title": _title_lines(copy.get("title")),
        "subtitle": str(copy.get("subtitle") or "").strip(),
        "bullets": [str(b).strip() for b in copy.get("bullets") or [] if str(b).strip()],
        "images": images,
        "template": os.path.relpath(BG_TEMPLATE.resolve(), out_dir.resolve()),
        "title_fx": "glow",
        "description": str(copy.get("description") or "").strip(),
        "tags": _tags(copy.get("tags")),
        "short_title": str(copy.get("short_title") or "").strip(),
        "out": "out/card.mp4",
    }


def write_publish_files(out_dir: Path, spec: dict) -> None:
    pub = out_dir / "publish"
    pub.mkdir(parents=True, exist_ok=True)
    (pub / "description.txt").write_text(
        f"{spec['description']}\n\n{' '.join(spec['tags'])}\n", encoding="utf-8")
    (pub / "short_title.txt").write_text(spec["short_title"] + "\n", encoding="utf-8")


# ---------------------------------------------------------------- 台账

def _ledger_path() -> Path:
    return Path(getattr(card_topics, "DEFAULT_LEDGER", BASE / "ledger.json"))


def _load_ledger() -> list:
    try:
        return list(card_topics.load_ledger())
    except (AttributeError, TypeError, OSError, ValueError):
        try:
            return json.loads(_ledger_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return []


def _save_ledger(ledger: list) -> None:
    """优先用 card_topics.save_ledger（只传台账，路径走它的默认值）；
    它的入参形状对不上就按设计约定的 JSON 列表格式原子写入同一个文件。"""
    try:
        card_topics.save_ledger(ledger)
        return
    except (AttributeError, TypeError):
        pass
    path = _ledger_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    _write_json(tmp, ledger)
    os.replace(tmp, path)


def _append_ledger(topic: dict, rec: dict) -> None:
    entry = {"key": topic.get("key"), "aihot_id": topic.get("aihot_id"), "title": topic.get("title"),
             "slug": rec["slug"], "dir": rec["dir"], "status": rec["status"], "created_at": rec["created_at"]}
    if rec.get("error"):
        entry["error"] = rec["error"]
    with _LEDGER_LOCK:
        ledger = _load_ledger()
        # 同一选题之前失败过，这次重做：换掉旧的失败记录而不是并存
        ledger = [e for e in ledger if not (e.get("key") == entry["key"] and e.get("status") == "failed")]
        ledger.append(entry)
        _save_ledger(ledger)


# ---------------------------------------------------------------- 单条流水线

def render_project(out_dir: Path, copy: dict, images: List[str], notes: List[str]) -> Dict[str, Any]:
    """按文案和图写 spec.json、publish/，渲染 mp4，抽末帧，拼 review.png。返回 {status, mp4, review, duration}。"""
    spec = build_spec(copy, images, out_dir)
    if not spec["bullets"]:
        raise RuntimeError("文案里没有要点")
    _write_json(out_dir / "spec.json", spec)
    write_publish_files(out_dir, spec)
    _log(out_dir.name, "渲染视频")
    res = card_video.render(str(out_dir / "spec.json"), stills=STILL_TIMES)
    stills = list(res.get("stills") or [])
    last = _extract_last_still(res["out"], out_dir / "out" / "still_last.png")
    if last:
        stills.append(last)
    else:
        notes.append("末帧抽取失败，审片图少一张")
    review = make_review(stills, out_dir / "review.png") if stills else None
    return {"status": "rendered", "mp4": _rel(res["out"]), "review": _rel(review) if review else None,
            "duration": res.get("duration")}


def process_topic(topic: dict, date: str) -> dict:
    """跑完一条选题。任何异常都收进 status=failed，不外抛。"""
    slug = topic["slug"]
    out_dir = BASE / f"{date}-{slug}"
    notes: List[str] = []
    rec: Dict[str, Any] = {
        "key": topic.get("key"), "aihot_id": topic.get("aihot_id"), "title": topic.get("title"),
        "slug": slug, "dir": _rel(out_dir), "status": "failed", "error": None,
        "created_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "angle": topic.get("angle"), "hot_rank": topic.get("hot_rank"),
        "url": topic.get("url"), "related_urls": topic.get("related_urls") or [],
        "notes": notes, "violations": [], "sources": [],
    }
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        _write_json(out_dir / "topic.json", topic)

        _log(slug, "收集素材")
        mat = card_materials.gather(topic, str(out_dir), max_images=MAX_IMAGES - 1)
        rec["sources"] = mat.get("sources") or []
        texts = mat.get("source_texts") or []
        notes += [str(x) for x in mat.get("notes") or []]
        if not texts and topic.get("summary"):
            texts = [{"url": topic.get("url") or "", "text": f"{topic.get('title', '')}。{topic['summary']}"}]
            notes.append("没取到任何原文，文案素材退回 AIHOT 摘要")
        _write_json(out_dir / "source_texts.json", texts)   # 文案依据的原文，审片核事实用
        material_imgs = [p for p in mat.get("images") or [] if (out_dir / p).is_file()]
        if len(material_imgs) < MAX_IMAGES - 1:
            notes.append(f"素材图只有 {len(material_imgs)} 张")

        _log(slug, "写文案")
        copy = card_copy.write_copy(topic, texts)
        _write_json(out_dir / "copy.json", copy)
        rec["copy"] = copy
        notes += [str(x) for x in copy.get("notes") or []]
        rec["violations"] = list(copy.get("violations") or card_copy.validate_copy(copy))
        if rec["violations"]:
            notes.append(f"文案仍有 {len(rec['violations'])} 处违规，已照渲染，请人工改")

        illus = gen_illustration(copy.get("illustration_prompt", ""), out_dir, slug)
        if illus is None:
            notes.append("插画生成失败，卡片只用素材图")
        images = ([illus] if illus else []) + material_imgs
        if len(images) < MAX_IMAGES:
            stat = make_stat_card(copy, texts, out_dir, len(material_imgs) + 1, notes, rec["sources"])
            if stat:
                images.append(stat)
        images = images[:MAX_IMAGES]
        if not images:
            raise RuntimeError("没有任何可用图片（素材抓取和插画都失败）")

        rec.update(render_project(out_dir, copy, images, notes))
        _log(slug, f"完成 {rec.get('duration')}s")
    except Exception as e:  # noqa: BLE001 单条失败不影响其他条
        rec["error"] = f"{type(e).__name__}: {e}"
        _log(slug, f"失败 {rec['error']}")
        try:
            (out_dir / "error.log").write_text(traceback.format_exc(), encoding="utf-8")
        except OSError:
            pass
    _write_json(out_dir / "result.json", rec)
    _append_ledger(topic, rec)
    return rec


# ---------------------------------------------------------------- 审片总表

def _plain(s: str) -> str:
    return re.sub(r"[\[\]]", "", s or "")


def _section(i: int, rec: dict, md_dir: Path) -> List[str]:
    copy = rec.get("copy") or {}
    lines = [_plain(x) for x in copy.get("title") or []]
    head = " / ".join(lines) if lines else (rec.get("title") or rec["slug"])
    ok = rec["status"] == "rendered"
    out = [f"## {i}. {head}" + ("" if ok else "（失败）"), ""]
    if not ok:
        out += [f"- 错误：{rec.get('error')}", f"- 目录：`{rec['dir']}`", ""]
    else:
        out += [f"- 短标题：{copy.get('short_title', '')}",
                f"- 副标题：{copy.get('subtitle', '')}",
                f"- 选题角度：{rec.get('angle') or ''}"
                + (f"（AIHOT 热榜第 {rec['hot_rank']}）" if rec.get("hot_rank") else ""),
                f"- 时长：{rec.get('duration')} 秒",
                f"- mp4：`{rec.get('mp4')}`",
                f"- 审片图：`{rec.get('review')}`", ""]
        if rec.get("review"):
            out += [f"![review]({os.path.relpath(ROOT / rec['review'], md_dir)})", ""]
        out += ["**要点**", ""] + [f"{n}. {b}" for n, b in enumerate(copy.get("bullets") or [], 1)]
        out += ["", "**简介**", "", f"> {copy.get('description', '')}", "",
                "**标签**：" + " ".join(copy.get("tags") or []), ""]
    out += ["**来源**", "", f"- 主链接：{rec.get('url') or ''}"]
    out += [f"- 相关：{u}" for u in rec.get("related_urls") or []]
    for s in rec.get("sources") or []:
        bits = [str(s.get(k)) for k in ("kind", "from_url", "note") if s.get(k)]
        if bits:
            out.append("- 素材：" + " | ".join(bits))
    flags = [f"违规：{v}" for v in rec.get("violations") or []] + list(rec.get("notes") or [])
    out += ["", "**违规 / 备注**", ""] + ([f"- {f}" for f in flags] or ["- 无"]) + [""]
    return out


def write_report(date: str) -> str:
    """汇总 BASE 下所有 <date>-*/result.json 写成 batch-<date>.md，返回相对仓库根的路径。"""
    recs = []
    for p in sorted(BASE.glob(f"{date}-*/result.json")):
        try:
            recs.append(json.loads(p.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            continue
    recs.sort(key=lambda r: r.get("created_at", ""))
    n_ok = sum(1 for r in recs if r.get("status") == "rendered")
    md = [f"# 视频号资讯卡片审片总表 {date}", "",
          f"共 {len(recs)} 条，渲染成功 {n_ok}，失败 {len(recs) - n_ok}。"
          f"生成于 {dt.datetime.now().isoformat(timespec='seconds')}。", ""]
    for i, rec in enumerate(recs, 1):
        md += _section(i, rec, BASE)
    path = BASE / f"batch-{date}.md"
    path.write_text("\n".join(md), encoding="utf-8")
    return _rel(path)


# ---------------------------------------------------------------- 入口

def rerender(project_dir: str) -> dict:
    """按项目目录里现成的 copy.json 和图重新渲染（人工改了文案、换了图之后用），不碰选题/素材/台账。

    _gen/codex_mid.png 在的话先重新裁边成 codex_mid.png；图序 = 插画 + img/NN.png。
    素材来源（img/sources.json）、选题信息（topic.json）、文案违规与备注同步刷新进 result.json，审片总表跟着重写。"""
    d = Path(project_dir).resolve()
    copy = json.loads((d / "copy.json").read_text(encoding="utf-8"))
    gen = d / "_gen" / "codex_mid.png"
    if gen.is_file():
        _trim_edge(gen, d / "codex_mid.png")
    has_illus = (d / "codex_mid.png").is_file()
    material = [f"img/{p.name}" for p in sorted((d / "img").glob("[0-9][0-9].png"))]
    images = (["codex_mid.png"] if has_illus else []) + material
    images = images[:MAX_IMAGES]
    if not images:
        raise RuntimeError(f"{d} 里没有任何可用图片")
    try:
        rec = json.loads((d / "result.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        rec = {"slug": d.name, "dir": _rel(d), "created_at": dt.datetime.now().astimezone().isoformat(timespec="seconds")}
    try:
        topic = json.loads((d / "topic.json").read_text(encoding="utf-8"))
        rec.update({k: topic.get(k) for k in ("url", "angle", "hot_rank")})
        rec["related_urls"] = topic.get("related_urls") or []
    except (OSError, ValueError):
        pass
    try:
        meta = json.loads((d / "img" / "sources.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        meta = None
    notes: List[str] = []
    if meta is not None:
        rec["sources"] = [{"path": r.get("file"), "kind": r.get("kind"), "from_url": r.get("from_url"), "note": r.get("note")}
                          for r in meta.get("images") or []]
        notes += [str(x) for x in meta.get("notes") or []]
    if not has_illus:
        notes.append("插画生成失败，卡片只用素材图")
    if len(images) < MIN_SLIDES:
        notes.append(f"轮播只有 {len(images)} 张图，每张停留偏长")
    notes += [str(x) for x in copy.get("notes") or []]
    try:
        texts = json.loads((d / "source_texts.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        texts = None
    rec["violations"] = card_copy.validate_copy(copy, texts)
    if rec["violations"]:
        notes.append(f"文案仍有 {len(rec['violations'])} 处违规，已照渲染，请人工改")
    rec.update(render_project(d, copy, images, notes))
    rec.update(copy=copy, notes=notes, error=None)
    _write_json(d / "result.json", rec)
    write_report(d.name[:8])
    return {k: rec.get(k) for k in ("slug", "status", "mp4", "review", "duration", "violations", "notes")}


def run(n: int = 5, date: Optional[str] = None, workers: int = 3, dry_run: bool = False) -> dict:
    date = date or dt.date.today().strftime("%Y%m%d")
    if not re.fullmatch(r"\d{8}", date):
        raise ValueError(f"date 必须是 YYYYMMDD：{date}")
    if n < 1:
        raise ValueError(f"n 必须 ≥ 1：{n}")
    cands = card_topics.fetch_candidates()
    picks = card_topics.pick_topics(cands, n)
    _unique_slugs(picks, date)
    brief = [{"key": t.get("key"), "title": t.get("title"), "slug": t["slug"], "angle": t.get("angle"),
              "url": t.get("url"), "hot_rank": t.get("hot_rank")} for t in picks]
    if dry_run or not picks:
        return {"date": date, "dry_run": dry_run, "candidates": len(cands), "picks": brief}

    results: List[Optional[dict]] = [None] * len(picks)
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futs = {pool.submit(process_topic, t, date): i for i, t in enumerate(picks)}
        for fut in as_completed(futs):
            i = futs[fut]
            try:
                results[i] = fut.result()
            except Exception as e:  # noqa: BLE001 process_topic 已兜底，这里只防线程池自身出错
                results[i] = {"slug": picks[i]["slug"], "status": "failed", "error": f"{type(e).__name__}: {e}"}
            with _REPORT_LOCK:
                write_report(date)   # 每完成一条就刷新总表，中途被打断也有已完成的部分可审
    report = write_report(date)
    done = [r for r in results if r]
    return {"date": date, "picked": len(picks),
            "rendered": sum(1 for r in done if r["status"] == "rendered"),
            "failed": sum(1 for r in done if r["status"] != "rendered"),
            "report": report,
            "results": [{"slug": r["slug"], "status": r["status"], "dir": r.get("dir"), "mp4": r.get("mp4"),
                         "review": r.get("review"), "violations": r.get("violations"), "error": r.get("error")}
                        for r in done]}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python3 -m studio.card_batch")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="选题 → 素材 → 文案 → 渲染，批量出视频号资讯卡片")
    r.add_argument("--n", type=int, default=5, help="做几条（默认 5）")
    r.add_argument("--date", help="目录日期前缀 YYYYMMDD，缺省今天")
    r.add_argument("--workers", type=int, default=3, help="并行条数（默认 3）")
    r.add_argument("--dry-run", action="store_true", help="只抓候选并选题，打印后退出")
    rr = sub.add_parser("rerender", help="按目录里现成的 copy.json 和图重新渲染一条")
    rr.add_argument("project_dir", help="如 experiments/shipinhao-card/20260930-amd-buys-world-labs")
    args = ap.parse_args(argv)
    if args.cmd == "rerender":
        print(json.dumps(rerender(args.project_dir), ensure_ascii=False, indent=1))
        return 0
    if args.cmd == "run":
        out = run(args.n, args.date, args.workers, args.dry_run)
        print(json.dumps(out, ensure_ascii=False, indent=1))
        if out.get("picked") and not out.get("rendered"):
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
