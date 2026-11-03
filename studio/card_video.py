"""视频号资讯卡片短视频渲染器（竖屏 1080x1920，5–13 秒）。

版式按 @CrazyKaomei「邪修起号 Vol.02」演示样片里的「stan的AI日报」面板逐像素量出
（参考帧：references/x-posts/2026-08-25-crazykaomei-shipinhao-card-vol02）：
上方两行大标题（第二行关键词高亮）+ 短分隔线 + 副标题，中部 16:9 满宽图片轮播，
下方粉色三角要点逐字打出，背景左上紫红光晕、右下蓝色光晕。

字一律由本模块用代码画（生图模型写中文会错字），生图只负责无字底图和中部配图。

用法：
    python3 -m studio.card_video render <spec.json> [--out out.mp4] [--stills 0.3,4,10]

spec.json 字段（路径相对 spec 所在目录）：
    title      两行标题，行内用 [..] 包住要高亮的词，例如 "模型学会了[撒谎]？"
    subtitle   可选，副标题一行
    bullets    正文要点列表，每条一个字符串
    images     中部轮播列表：图片（建议 1080x608 的 16:9 白底截图）或视频片段（.mp4/.mov，
               Flow 镜头或真实片段，自动裁满 16:9）；项可写成 {"path": "...", "dur": 3} 指定时长
    layout     可选，fill（默认：标题放大、正文字号按内容撑满）或 ref（参考样片原尺寸）
    template   可选，外部底图（如 codex 生成的无字底板），缺省用代码画的紫/藏青渐变
    title_fx   可选，shadow（默认，同参考样片）或 glow（描边 + 洋红外发光的艺术字）
    duration   可选，总时长秒数；缺省按打字时长自动算，夹在 5–13 秒
    chars_per_sec  可选，打字速度，默认 14 字/秒；总时长封顶 13 秒放不下时自动提速
    tail_hold  可选，打完字、光标消失之后画面静止多少秒，默认 2.2（读得完再收；实测帧差静止段 ≥2 秒）
    bgm        可选 {"path": "...", "start": 0, "volume_db": 0}；缺省输出静音音轨
    out        可选，默认 out/card.mp4
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

from PIL import Image, ImageDraw, ImageFilter, ImageFont

W, H = 1080, 1920
FPS = 30

FONT_DIRS = [os.path.expanduser("~/Library/Fonts"), "/Library/Fonts", "/System/Library/Fonts"]
FONT_HEAVY = ["SourceHanSansCN-Heavy.otf", "Hiragino Sans GB.ttc", "STHeiti Medium.ttc"]
FONT_BOLD = ["SourceHanSansCN-Bold.otf", "Hiragino Sans GB.ttc", "STHeiti Medium.ttc"]

TITLE_MAX_W = 1000
TITLE_COLOR = (255, 246, 255)
HILITE_COLOR = (233, 53, 188)
DIVIDER_COLOR = (205, 95, 180)
SUB_MAX_W = 980
SUB_COLOR = (229, 217, 253)
IMG_BOX = (0, 392, W, 1000)
IMG_PLACEHOLDER = (2, 15, 38)
BODY_TOP = 1008
BODY_RIGHT = 1021
BODY_FIRST_Y = 1080
BODY_BOTTOM = 1800          # fill 版式正文排到这里为止
BODY_SCROLL_LIMIT = 1830    # 光标行越过这里就整体上滚
BODY_COLOR = (255, 255, 255)
MARKER_COLOR = (205, 90, 170)
MARKER_X = 63

DEFAULT_CPS = 14.0     # 打字速度（字/秒）
TAIL_HOLD = 2.2        # 打完字、光标消失之后画面完全静止的秒数
CURSOR_LINGER = 0.3    # 最后一个字打完后光标再闪多久
MAX_SLOT = 3.5         # 中部每张图最多停留几秒；图不够撑满时按顺序循环
MIN_SLOT = 1.5         # 循环时每张图至少停留几秒
ORPHAN_MIN = 3         # 折行后最后一行至少几个字符（含标点），少于它就收窄行宽重排，免得出现单字孤行

CLOSE_PUNCT = set("，。！？、；：”’）》」』】…—,.!?;:)%")
OPEN_PUNCT = set("“‘（《「『【(")


@dataclass
class Metrics:
    title_size: int
    title_y: Tuple[int, int]
    divider_box: Tuple[int, int, int, int]
    sub_size: int
    sub_y: int
    body_size: int
    line_h: int
    gap: int
    x_first: int
    x_cont: int
    marker_h: int
    marker_w: int


# 参考样片原尺寸：面板 552px 宽，×1.9565 换算到 1080
REF = Metrics(title_size=80, title_y=(103, 196), divider_box=(498, 263, 582, 267), sub_size=54, sub_y=325,
              body_size=41, line_h=66, gap=8, x_first=88, x_cont=115, marker_h=18, marker_w=11)


def _fill_metrics(bullets: List[str]) -> Metrics:
    """标题放大到 96；正文从 60 往下试，取排得进 BODY_BOTTOM 的最大字号，行距/段距按字号等比，折行与首行对齐。"""
    for size in range(60, 40, -1):
        m = Metrics(title_size=96, title_y=(112, 226), divider_box=(498, 304, 582, 308), sub_size=54, sub_y=354,
                    body_size=size, line_h=round(size * 1.6), gap=round(size * 0.55),
                    x_first=MARKER_X + round(size * 0.78), x_cont=MARKER_X + round(size * 0.78),
                    marker_h=round(size * 0.62), marker_w=round(size * 0.42))
        font = _font(FONT_BOLD, size)
        lays = [_layout_bullet(t, font, m) for t in bullets]
        bottom = BODY_FIRST_Y + sum(l.n_lines * m.line_h for l in lays) + m.gap * (len(lays) - 1) - m.line_h
        if bottom <= BODY_BOTTOM:
            return m
    return REF


def _font(candidates: List[str], size: int) -> ImageFont.FreeTypeFont:
    for name in candidates:
        for d in FONT_DIRS:
            p = os.path.join(d, name)
            if os.path.exists(p):
                return ImageFont.truetype(p, size)
    raise FileNotFoundError(f"none of the fonts found: {candidates}")


def _lerp(a: Tuple[int, ...], b: Tuple[int, ...], t: float) -> Tuple[int, ...]:
    return tuple(int(round(x + (y - x) * t)) for x, y in zip(a, b))


def _background() -> Image.Image:
    """上半紫：左侧光晕随 y 增强；下半深藏青：右下蓝光晕。按参考帧取样拟合。"""
    small_w, small_h = W // 4, H // 4
    img = Image.new("RGB", (small_w, small_h))
    px = img.load()
    top_h = IMG_BOX[1] / 4
    for y in range(small_h):
        for x in range(small_w):
            fx = x / small_w
            if y < top_h:
                fy = y / top_h
                base = _lerp((14, 0, 40), (8, 0, 26), fx)
                g = math.exp(-((fx - 0.15) / 0.26) ** 2) * (0.42 + 0.58 * fy)
                c = (base[0] + 80 * g, base[1] + 16 * g, base[2] + 60 * g)
            else:
                yy = y * 4
                base = (3, 0, 16)
                dx = (x * 4 - 864) / 330.0
                dy = (yy - 1480) / 360.0
                g = math.exp(-(dx * dx + dy * dy))
                c = (base[0] + 21 * g, base[1] + 50 * g, base[2] + 64 * g)
            px[x, y] = tuple(int(min(255, v)) for v in c)
    return img.resize((W, H), Image.BICUBIC).filter(ImageFilter.GaussianBlur(3))


def _load_template(path: str) -> Image.Image:
    """外部底图（如 codex 生成的无字底板）：居中裁成 9:16 再缩放到 1080x1920。"""
    im = Image.open(path).convert("RGB")
    ar = W / H
    if im.width / im.height > ar:
        nw = int(im.height * ar)
        im = im.crop(((im.width - nw) // 2, 0, (im.width - nw) // 2 + nw, im.height))
    else:
        nh = int(im.width / ar)
        im = im.crop((0, (im.height - nh) // 2, im.width, (im.height - nh) // 2 + nh))
    return im.resize((W, H), Image.LANCZOS)


def _parse_hilite(line: str) -> List[Tuple[str, bool]]:
    segs, pos = [], 0
    for m in re.finditer(r"\[([^\]]+)\]", line):
        if m.start() > pos:
            segs.append((line[pos:m.start()], False))
        segs.append((m.group(1), True))
        pos = m.end()
    if pos < len(line):
        segs.append((line[pos:], False))
    return segs


def _fit_font(candidates, size, text, max_w) -> ImageFont.FreeTypeFont:
    f = _font(candidates, size)
    while f.getlength(text) > max_w and size > 20:
        size -= 2
        f = _font(candidates, size)
    return f


def _draw_title(canvas: Image.Image, lines: List[str], m: Metrics, fx: str = "shadow") -> None:
    """fx: shadow=参考样片的白字投影；glow=艺术字（深色描边 + 洋红外发光），压得住花底图。"""
    shadow = Image.new("L", canvas.size, 0)
    glow = Image.new("L", canvas.size, 0)
    sd, gd = ImageDraw.Draw(shadow), ImageDraw.Draw(glow)
    layers = []
    for line, cy in zip(lines, m.title_y):
        segs = _parse_hilite(line)
        plain = "".join(s for s, _ in segs)
        f = _fit_font(FONT_HEAVY, m.title_size, plain, TITLE_MAX_W)
        x = (W - f.getlength(plain)) / 2
        for text, hl in segs:
            layers.append((x, cy, text, f, HILITE_COLOR if hl else TITLE_COLOR))
            sd.text((x, cy + 4), text, font=f, fill=150, anchor="lm")
            gd.text((x, cy), text, font=f, fill=255, anchor="lm", stroke_width=10)
            x += f.getlength(text)
    if fx == "glow":
        halo = glow.filter(ImageFilter.GaussianBlur(18)).point(lambda v: int(v * 0.55))
        canvas.paste(HILITE_COLOR, (0, 0), halo)
    shadow = shadow.filter(ImageFilter.GaussianBlur(6))
    canvas.paste((0, 0, 0), (0, 0), shadow)
    d = ImageDraw.Draw(canvas)
    stroke = 3 if fx == "glow" else 0
    for x, cy, text, f, color in layers:
        d.text((x, cy), text, font=f, fill=color, anchor="lm",
               stroke_width=stroke, stroke_fill=(30, 0, 40))


def _draw_subtitle(canvas: Image.Image, text: Optional[str], m: Metrics) -> None:
    d = ImageDraw.Draw(canvas)
    d.rectangle(m.divider_box, fill=DIVIDER_COLOR)
    if not text:
        return
    f = _fit_font(FONT_BOLD, m.sub_size, text, SUB_MAX_W)
    d.text((W / 2, m.sub_y), text, font=f, fill=SUB_COLOR, anchor="mm")


def _fit_image(path: str) -> Image.Image:
    box_w, box_h = IMG_BOX[2] - IMG_BOX[0], IMG_BOX[3] - IMG_BOX[1]
    src = Image.open(path)
    if src.mode in ("RGBA", "LA", "P"):
        # 透明底（codex 常出透明 PNG）铺白底，跟参考的白底截图一致
        src = src.convert("RGBA")
        im = Image.new("RGB", src.size, (255, 255, 255))
        im.paste(src, (0, 0), src)
    else:
        im = src.convert("RGB")
    ar, box_ar = im.width / im.height, box_w / box_h
    if abs(ar / box_ar - 1) <= 0.12:
        # 接近 16:9：居中裁满
        if ar > box_ar:
            nw = int(im.height * box_ar)
            im = im.crop(((im.width - nw) // 2, 0, (im.width - nw) // 2 + nw, im.height))
        else:
            nh = int(im.width / box_ar)
            im = im.crop((0, (im.height - nh) // 2, im.width, (im.height - nh) // 2 + nh))
        return im.resize((box_w, box_h), Image.LANCZOS)
    # 比例差得多：白底居中放入（参考图都是白底截图）
    scale = min(box_w / im.width, box_h / im.height)
    im = im.resize((max(1, int(im.width * scale)), max(1, int(im.height * scale))), Image.LANCZOS)
    out = Image.new("RGB", (box_w, box_h), (255, 255, 255))
    out.paste(im, ((box_w - im.width) // 2, (box_h - im.height) // 2))
    return out


VIDEO_EXT = (".mp4", ".mov", ".m4v", ".webm")


class _Clip:
    """中部区域的视频片段（Flow 镜头、真实片段）：裁满 16:9，按 FPS 顺序读帧，片段放完停在末帧。"""

    def __init__(self, path: str):
        self.path = path
        self.size = (IMG_BOX[2] - IMG_BOX[0], IMG_BOX[3] - IMG_BOX[1])
        self.proc = None
        self.n = 0
        self.last: Optional[Image.Image] = None

    def frame(self, idx: int) -> Image.Image:
        w, h = self.size
        if self.proc is None:
            vf = f"scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h},fps={FPS}"
            self.proc = subprocess.Popen(["ffmpeg", "-v", "error", "-i", self.path, "-vf", vf, "-an",
                                          "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                                         stdout=subprocess.PIPE)
        while self.n <= idx:
            buf = self.proc.stdout.read(w * h * 3)
            if len(buf) < w * h * 3:
                break
            self.last = Image.frombytes("RGB", self.size, buf)
            self.n += 1
        return self.last or Image.new("RGB", self.size, IMG_PLACEHOLDER)

    def close(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait()


def _load_media(item, spec_dir: str):
    path = os.path.join(spec_dir, item["path"] if isinstance(item, dict) else item)
    if path.lower().endswith(VIDEO_EXT):
        return _Clip(path)
    return _fit_image(path)


def _media_frame(m, local: float) -> Image.Image:
    return m.frame(int(local * FPS)) if isinstance(m, _Clip) else m


def _media_last(m) -> Image.Image:
    return (m.last or Image.new("RGB", m.size, IMG_PLACEHOLDER)) if isinstance(m, _Clip) else m


def _is_video(item) -> bool:
    return str(item["path"] if isinstance(item, dict) else item).lower().endswith(VIDEO_EXT)


def _slot_plan(items: list, total: float, min_last: float = 0.0) -> List[Tuple[int, float]]:
    """轮播时间表 [(素材序号, 时长)]。写了 dur 的照写；其余平分剩余时间。

    每张图最多停 MAX_SLOT 秒：图太少撑不满时按顺序循环（尽量凑成整轮，且每张不少于 MIN_SLOT 秒）。
    有 dur 或含视频片段时不循环，由 spec 作者自己控制。
    min_last：最后一张至少停这么久（从别的张匀出来），保证结尾静止段里画面不再切图。"""
    if not items:
        return []
    fixed = [float(it["dur"]) if isinstance(it, dict) and it.get("dur") else None for it in items]
    n_free = sum(1 for d in fixed if d is None)
    rest = total - sum(d for d in fixed if d)
    each = max(0.5, rest / n_free) if n_free else 0
    if n_free == len(items) and not any(_is_video(it) for it in items) and each > MAX_SLOT:
        n = math.ceil(rest / MAX_SLOT - 1e-9)
        whole = math.ceil(n / len(items)) * len(items)
        if rest / whole >= MIN_SLOT:
            n = whole
        return [(k % len(items), d) for k, d in enumerate(_reserve_last([rest / n] * n, min_last))]
    plan = [(i, d if d else each) for i, d in enumerate(fixed)]
    if n_free == len(items):
        plan = [(i, d) for (i, _), d in zip(plan, _reserve_last([d for _, d in plan], min_last))]
    return plan


def _reserve_last(slots: List[float], min_last: float) -> List[float]:
    """最后一张不足 min_last 就从前面几张匀（前面每张不低于 1 秒）；匀不出来就不动。"""
    if len(slots) < 2 or slots[-1] >= min_last:
        return slots
    extra = min_last - slots[-1]
    head = [d - extra / (len(slots) - 1) for d in slots[:-1]]
    return head + [min_last] if min(head) >= 1.0 else slots


@dataclass
class Glyph:
    ch: str
    x: float
    line: int


@dataclass
class BulletLayout:
    glyphs: List[Glyph] = field(default_factory=list)
    n_lines: int = 0


def _units(text: str) -> List[str]:
    return re.findall(r"[A-Za-z0-9][A-Za-z0-9.\-+%_/']*|\s+|.", text)


def _layout_bullet_at(text: str, font: ImageFont.FreeTypeFont, m: Metrics, right: int) -> BulletLayout:
    """逐字排版：英文词不拆，行尾标点可悬挂，开引号不落行尾；首行从 x_first 起，折行从 x_cont 起；行宽到 right 为止。"""
    lay = BulletLayout()
    line, x = 0, 0.0
    units = _units(text)
    for i, u in enumerate(units):
        w = font.getlength(u)
        if u.isspace() and x == 0:
            continue
        max_w = right - (m.x_first if line == 0 else m.x_cont)
        overflow = x + w > max_w
        if overflow and x > 0 and not (len(u) == 1 and u in CLOSE_PUNCT):
            line, x = line + 1, 0.0
            if u.isspace():
                continue
        elif not overflow and x > 0 and len(u) == 1 and u in OPEN_PUNCT:
            nxt = units[i + 1] if i + 1 < len(units) else ""
            if x + w + font.getlength(nxt) > max_w:
                line, x = line + 1, 0.0
        for ch in u:
            lay.glyphs.append(Glyph(ch, x, line))
            x += font.getlength(ch)
    lay.n_lines = line + 1
    return lay


def _has_orphan(lay: BulletLayout) -> bool:
    """折成 2 行以上、且最后一行少于 ORPHAN_MIN 个字符（如「东。」）。"""
    if lay.n_lines < 2:
        return False
    tail = [g for g in lay.glyphs if g.line == lay.n_lines - 1 and not g.ch.isspace()]
    return len(tail) < ORPHAN_MIN


def _layout_bullet(text: str, font: ImageFont.FreeTypeFont, m: Metrics) -> BulletLayout:
    """排版一条要点，并避免单字/双字孤行：末行太短时逐步收窄行宽重排（不多出新行才采用），
    收窄后把上面几行的字挤到末行去；收不出合格排法就用满宽的原排法。"""
    full = _layout_bullet_at(text, font, m, BODY_RIGHT)
    if not _has_orphan(full):
        return full
    for shrink in range(8, 161, 8):
        lay = _layout_bullet_at(text, font, m, BODY_RIGHT - shrink)
        if lay.n_lines <= full.n_lines and not _has_orphan(lay):
            return lay
    return full


def _plan_timing(bullets: List[BulletLayout], spec: dict) -> Tuple[float, float, float, float]:
    """返回 (duration, type_start, cps, gap)。"""
    n_chars = sum(len(b.glyphs) for b in bullets)
    type_start, gap = 0.5, 0.25
    tail = float(spec.get("tail_hold", TAIL_HOLD)) + CURSOR_LINGER
    cps = float(spec.get("chars_per_sec", DEFAULT_CPS))
    pauses = gap * max(0, len(bullets) - 1)
    duration = spec.get("duration")
    if duration is None:
        duration = min(13.0, max(5.0, type_start + n_chars / cps + pauses + tail))
    duration = float(duration)
    budget = duration - type_start - pauses - tail
    if budget > 0 and n_chars / cps > budget:
        cps = n_chars / budget
    return duration, type_start, cps, gap


def _metrics(spec: dict) -> Metrics:
    return REF if spec.get("layout") == "ref" else _fill_metrics(spec["bullets"])


def _render_frames(spec: dict, spec_dir: str):
    m = _metrics(spec)
    body_font = _font(FONT_BOLD, m.body_size)
    bullets = [_layout_bullet(t, body_font, m) for t in spec["bullets"]]
    duration, type_start, cps, gap = _plan_timing(bullets, spec)

    static = _load_template(os.path.join(spec_dir, spec["template"])) if spec.get("template") else _background()
    _draw_title(static, spec["title"], m, spec.get("title_fx", "shadow"))
    _draw_subtitle(static, spec.get("subtitle"), m)
    body_bg = static.crop((0, BODY_TOP, W, H))

    items = spec.get("images", [])
    images = [_load_media(it, spec_dir) for it in items]
    fade = 0.2
    img_start = 0.0   # 第 0 帧就是完整的第一张图：视频号默认拿首帧当封面，不能是空白淡入
    # 最后一张至少停「静止尾巴 + 淡入」这么久：结尾静止段（字打完、光标消失之后）里画面不再切图
    plan = _slot_plan(items, duration - img_start, min_last=float(spec.get("tail_hold", TAIL_HOLD)) + fade)
    slot_media = [k for k, _ in plan]
    slot_len = [d for _, d in plan]
    slot_start = [img_start + sum(slot_len[:i]) for i in range(len(slot_len))]

    # 每条要点的开始打字时间与首行 y（未滚动）
    starts, t = [], type_start
    for b in bullets:
        starts.append(t)
        t += len(b.glyphs) / cps + gap
    line_y, y = [], BODY_FIRST_Y
    for b in bullets:
        line_y.append(y)
        y += b.n_lines * m.line_h + m.gap

    n_frames = int(round(duration * FPS))
    for fi in range(n_frames):
        ts = fi / FPS
        frame = static.copy()

        # 中部轮播
        zone = None
        if images and ts >= img_start:
            k = max(i for i in range(len(plan)) if slot_start[i] <= ts)
            local = ts - slot_start[k]
            cur = _media_frame(images[slot_media[k]], local)
            if k > 0 and local < fade:
                zone = Image.blend(_media_last(images[slot_media[k - 1]]), cur, local / fade)
            else:
                zone = cur
        if zone is None:
            zone = Image.new("RGB", (IMG_BOX[2] - IMG_BOX[0], IMG_BOX[3] - IMG_BOX[1]), IMG_PLACEHOLDER)
        frame.paste(zone, IMG_BOX[:2])

        # 正文逐字
        body = body_bg.copy()
        bd = ImageDraw.Draw(body)
        cursor = None
        visible = []
        for bi, b in enumerate(bullets):
            if ts < starts[bi]:
                break
            n_show = min(len(b.glyphs), int((ts - starts[bi]) * cps))
            visible.append((bi, n_show))
            typing = n_show < len(b.glyphs)
            just_done = bi == len(bullets) - 1 and ts < starts[bi] + len(b.glyphs) / cps + CURSOR_LINGER
            if typing or just_done:
                last = b.glyphs[n_show - 1] if n_show else None
                x0 = m.x_first if (last is None or last.line == 0) else m.x_cont
                cx = x0 + (last.x + body_font.getlength(last.ch) if last else 0) + 4
                cursor = (cx, line_y[bi] + (last.line if last else 0) * m.line_h)
        # 滚动：光标行越过下限时整体上移
        scroll = 0
        if cursor and cursor[1] > BODY_SCROLL_LIMIT:
            scroll = cursor[1] - BODY_SCROLL_LIMIT
        elif not cursor and visible:
            bi, _ = visible[-1]
            end_y = line_y[bi] + (bullets[bi].n_lines - 1) * m.line_h
            scroll = max(0, end_y - BODY_SCROLL_LIMIT)
        for bi, n_show in visible:
            b = bullets[bi]
            y0 = line_y[bi] - scroll - BODY_TOP
            bd.polygon([(MARKER_X, y0 - m.marker_h / 2), (MARKER_X, y0 + m.marker_h / 2),
                        (MARKER_X + m.marker_w, y0)], fill=MARKER_COLOR)
            for g in b.glyphs[:n_show]:
                x0 = m.x_first if g.line == 0 else m.x_cont
                bd.text((x0 + g.x, y0 + g.line * m.line_h), g.ch, font=body_font, fill=BODY_COLOR, anchor="lm")
        if cursor and int(ts * 2.5) % 2 == 0:
            cx, cy = cursor[0], cursor[1] - scroll - BODY_TOP
            half = round(m.body_size * 0.55)
            bd.rectangle((cx, cy - half, cx + 3, cy + half), fill=(235, 235, 245))
        frame.paste(body, (0, BODY_TOP))
        yield fi, ts, frame
    for md in images:
        if isinstance(md, _Clip):
            md.close()


def render(spec_path: str, out: Optional[str] = None, stills: Optional[List[float]] = None) -> dict:
    spec_path = os.path.abspath(spec_path)
    spec_dir = os.path.dirname(spec_path)
    with open(spec_path, encoding="utf-8") as fh:
        spec = json.load(fh)
    out = os.path.abspath(out or os.path.join(spec_dir, spec.get("out", "out/card.mp4")))
    os.makedirs(os.path.dirname(out), exist_ok=True)

    m = _metrics(spec)
    body_font = _font(FONT_BOLD, m.body_size)
    duration, _, cps, _ = _plan_timing([_layout_bullet(t, body_font, m) for t in spec["bullets"]], spec)

    cmd = ["ffmpeg", "-v", "error", "-y",
           "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", str(FPS), "-i", "-"]
    bgm = spec.get("bgm")
    if bgm and bgm.get("path"):
        bgm_path = os.path.join(spec_dir, bgm["path"])
        cmd += ["-ss", str(float(bgm.get("start", 0))), "-t", f"{duration:.3f}", "-i", bgm_path]
        vol = float(bgm.get("volume_db", 0))
        afilter = (f"volume={vol}dB,afade=t=in:d=0.2,afade=t=out:st={max(0.0, duration - 0.8):.3f}:d=0.8,"
                   "loudnorm=I=-16:TP=-1.5:LRA=11,aresample=48000")
    else:
        cmd += ["-f", "lavfi", "-t", f"{duration:.3f}", "-i", "anullsrc=r=48000:cl=stereo"]
        afilter = "anull"
    cmd += ["-map", "0:v", "-map", "1:a", "-af", afilter,
            "-c:v", "libx264", "-preset", "medium", "-crf", "18", "-profile:v", "high",
            "-pix_fmt", "yuv420p", "-maxrate", "8M", "-bufsize", "16M",
            "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-shortest", "-movflags", "+faststart", out]

    still_set = {int(round(s * FPS)): s for s in (stills or [])}
    still_paths = []
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    try:
        for fi, ts, frame in _render_frames(spec, spec_dir):
            proc.stdin.write(frame.tobytes())
            if fi in still_set:
                p = os.path.join(os.path.dirname(out), f"still_{still_set[fi]:05.2f}.png")
                frame.save(p)
                still_paths.append(p)
    finally:
        proc.stdin.close()
        rc = proc.wait()
    if rc != 0:
        raise RuntimeError(f"ffmpeg exited {rc}")
    return {"out": out, "duration": round(duration, 3), "chars_per_sec": round(cps, 2),
            "body_size": m.body_size, "stills": still_paths}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python3 -m studio.card_video")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("render", help="spec.json → 1080x1920 mp4")
    r.add_argument("spec")
    r.add_argument("--out")
    r.add_argument("--stills", help="逗号分隔的秒数，顺便导出这些时刻的帧 PNG")
    args = ap.parse_args(argv)
    if args.cmd == "render":
        stills = [float(s) for s in args.stills.split(",")] if args.stills else None
        print(json.dumps(render(args.spec, args.out, stills), ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
