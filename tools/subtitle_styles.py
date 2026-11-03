#!/usr/bin/env python3
"""
subtitle_styles.py
Modular, Extensible Subtitle Styling System (CapCut/剪映-Style Preset Library):
- Supports multiple distinct subtitle aesthetics via --style CLI parameter
- Extends existing styles without breaking backwards compatibility (frosted_minimal preserved)
- Supports heavy Gothic/Black fonts (Arial Black, Helvetica Neue Bold)
- Supports enlarged font sizes (34pt - 38pt)
- Exact mathematical vertical centering inside pill background (top margin == bottom margin == pad_v)
- Supports frame-accurate neural word timestamps from OpenAI Whisper (eliminates voice lag completely)
- Dynamic word-by-word Karaoke highlighting (Mint Green, Amber Gold, Cyber Cyan, Crimson)
- Pixel-perfect prefix kerning calculations
- Automatic width clamping & safe-area font scaling (never wraps, single-line guaranteed)
"""

import os
import re
from dataclasses import dataclass, field
from typing import List, Tuple, Optional, Dict
from PIL import Image, ImageDraw, ImageFont

@dataclass
class SubtitleStyle:
    id: str
    display_name: str
    description: str
    font_candidates: List[Tuple[str, int]]
    font_size: int = 36
    is_uppercase: bool = True
    mode: str = "karaoke"             # "karaoke" or "static"
    vertical_align: str = "center"    # "center" (strictly symmetric inside pill)
    pill_type: str = "glass"          # "glass", "solid", "banner", "none"
    pill_bg: Optional[Tuple[int, int, int, int]] = (15, 23, 42, 238)
    pill_border: Optional[Tuple[int, int, int, int]] = (255, 255, 255, 40)
    pill_border_width: int = 2
    pill_radius: int = 18
    pill_pad_h: int = 34
    pill_pad_v: int = 14
    margin_bottom: int = 60
    text_color: Tuple[int, int, int, int] = (255, 255, 255, 255)
    highlight_color: Tuple[int, int, int, int] = (74, 222, 128, 255)  # Mint green
    stroke_width: int = 0
    stroke_color: Tuple[int, int, int, int] = (0, 0, 0, 255)
    shadow: bool = True
    shadow_offset: Tuple[int, int] = (2, 3)
    shadow_color: Tuple[int, int, int, int] = (0, 0, 0, 110)

# ==============================================================================
# PRESET LIBRARY (CAPCUT / 剪映 STYLE SELECTOR)
# ==============================================================================

PRESETS: Dict[str, SubtitleStyle] = {
    # 1. 剪映顶流：黑体卡拉OK薄荷绿 (默认推荐)
    "karaoke_mint": SubtitleStyle(
        id="karaoke_mint",
        display_name="剪映顶流·黑体卡拉OK薄荷绿",
        description="36pt Arial Black粗黑体，胶囊背景垂直精准居中，逐字唱词高亮为高饱和度薄荷绿(#4ADE80)，极佳阅读抓地力",
        font_candidates=[
            ('/System/Library/Fonts/Supplemental/Arial Black.ttf', 0),
            ('/System/Library/Fonts/HelveticaNeue.ttc', 1),
            ('/System/Library/Fonts/Avenir Next.ttc', 2)
        ],
        font_size=36,
        is_uppercase=True,
        mode="karaoke",
        vertical_align="center",
        pill_type="glass",
        pill_bg=(15, 23, 42, 238),        # Slate 900 dark glass
        pill_border=(255, 255, 255, 42),
        pill_border_width=2,
        pill_radius=18,
        pill_pad_h=34,
        pill_pad_v=14,
        margin_bottom=60,
        text_color=(255, 255, 255, 255),      # Pure white
        highlight_color=(74, 222, 128, 255),  # Electric Mint Green (#4ADE80)
        shadow=True,
        shadow_offset=(2, 3),
        shadow_color=(0, 0, 0, 110)
    ),

    # 2. 纪录片沉浸：黑体卡拉OK琥珀金
    "karaoke_amber": SubtitleStyle(
        id="karaoke_amber",
        display_name="认知纪录片·黑体卡拉OK琥珀金",
        description="36pt Arial Black粗黑体，暗夜黑底金微光边缘，垂直精准居中，当前诵读词高亮为沉稳琥珀金(#FBBF24)",
        font_candidates=[
            ('/System/Library/Fonts/Supplemental/Arial Black.ttf', 0),
            ('/System/Library/Fonts/HelveticaNeue.ttc', 1),
            ('/System/Library/Fonts/Avenir Next.ttc', 2)
        ],
        font_size=36,
        is_uppercase=True,
        mode="karaoke",
        vertical_align="center",
        pill_type="glass",
        pill_bg=(17, 24, 39, 240),        # Deep obsidian
        pill_border=(245, 158, 11, 55),   # Subtle amber edge
        pill_border_width=2,
        pill_radius=18,
        pill_pad_h=34,
        pill_pad_v=14,
        margin_bottom=60,
        text_color=(226, 232, 240, 255),      # Slate silver
        highlight_color=(251, 191, 36, 255),  # Amber Gold (#FBBF24)
        shadow=True,
        shadow_offset=(2, 3),
        shadow_color=(0, 0, 0, 115)
    ),

    # 2b. 认知纪录片·第一人称/主角青蓝 (用于【我】/POV对白区分)
    "karaoke_cyan": SubtitleStyle(
        id="karaoke_cyan",
        display_name="认知纪录片·第一人称天青蓝",
        description="36pt Arial Black粗黑体，深曜黑底青微光边缘，垂直居中，诵读词高亮为电光天青蓝(#38BDF8)",
        font_candidates=[
            ('/System/Library/Fonts/Supplemental/Arial Black.ttf', 0),
            ('/System/Library/Fonts/HelveticaNeue.ttc', 1),
            ('/System/Library/Fonts/Avenir Next.ttc', 2)
        ],
        font_size=36,
        is_uppercase=True,
        mode="karaoke",
        vertical_align="center",
        pill_type="glass",
        pill_bg=(15, 23, 42, 240),        # Deep cool slate
        pill_border=(56, 189, 248, 80),   # Subtle cyan edge
        pill_border_width=2,
        pill_radius=18,
        pill_pad_h=34,
        pill_pad_v=14,
        margin_bottom=60,
        text_color=(226, 232, 240, 255),      # Slate silver
        highlight_color=(56, 189, 248, 255),  # Glacier Sky Blue (#38BDF8)
        shadow=True,
        shadow_offset=(2, 3),
        shadow_color=(0, 0, 0, 115)
    ),

    # 3. 剪映爆款吸睛：高对比亮黄黑字条幅
    "bold_yellow_banner": SubtitleStyle(
        id="bold_yellow_banner",
        display_name="剪映爆款·高反差亮黄黑字条幅",
        description="34pt Arial Black，全屏高反差极速抓眼亮黄底框(#FACC15)，纯黑加粗字符垂直精准居中，唱词高亮为深绯红(#DC2626)",
        font_candidates=[
            ('/System/Library/Fonts/Supplemental/Arial Black.ttf', 0),
            ('/System/Library/Fonts/HelveticaNeue.ttc', 1),
            ('/System/Library/Fonts/Avenir Next.ttc', 2)
        ],
        font_size=34,
        is_uppercase=True,
        mode="karaoke",
        vertical_align="center",
        pill_type="banner",
        pill_bg=(250, 204, 21, 248),      # Cyber Yellow (#FACC15)
        pill_border=(0, 0, 0, 160),       # Dark edge
        pill_border_width=2,
        pill_radius=14,
        pill_pad_h=32,
        pill_pad_v=12,
        margin_bottom=60,
        text_color=(18, 18, 18, 255),         # Solid pitch black
        highlight_color=(220, 38, 38, 255),   # Crimson pop (#DC2626)
        shadow=True,
        shadow_offset=(2, 3),
        shadow_color=(0, 0, 0, 125)
    ),

    # 4. 赛博现代：无底框黑体霓虹描边
    "neon_cyber_stroke": SubtitleStyle(
        id="neon_cyber_stroke",
        display_name="赛博现代·无底框黑体霓虹描边",
        description="38pt Helvetica Neue Bold / Arial Black，无背景底框，5px重黑描边与环境投影，逐字高亮为赛博电光青蓝(#38BDF8)",
        font_candidates=[
            ('/System/Library/Fonts/HelveticaNeue.ttc', 1),
            ('/System/Library/Fonts/Supplemental/Arial Black.ttf', 0),
            ('/System/Library/Fonts/Supplemental/Futura.ttc', 0)
        ],
        font_size=38,
        is_uppercase=True,
        mode="karaoke",
        vertical_align="center",
        pill_type="none",
        pill_bg=None,
        pill_border=None,
        pill_border_width=0,
        pill_radius=0,
        pill_pad_h=0,
        pill_pad_v=0,
        margin_bottom=66,
        text_color=(255, 255, 255, 255),      # Crisp white
        highlight_color=(56, 189, 248, 255),  # Electric Cyan (#38BDF8)
        stroke_width=5,
        stroke_color=(0, 0, 0, 255),
        shadow=True,
        shadow_offset=(3, 4),
        shadow_color=(0, 0, 0, 180)
    ),

    # 5. 原始经典：极简磨砂暗透 (100% 完全保留原有风格，完全向后兼容)
    "frosted_minimal": SubtitleStyle(
        id="frosted_minimal",
        display_name="原始经典·极简磨砂暗透 (Backward Compatible)",
        description="29pt Avenir Next Demi Bold经典磨砂暗透玻璃条，全句同色，100%保持原有无损样式",
        font_candidates=[
            ('/System/Library/Fonts/Avenir Next.ttc', 2),
            ('/System/Library/Fonts/Supplemental/Arial Bold.ttf', 0),
            ('/System/Library/Fonts/HelveticaNeue.ttc', 1)
        ],
        font_size=29,
        is_uppercase=True,
        mode="static",
        vertical_align="center",
        pill_type="glass",
        pill_bg=(16, 20, 26, 235),
        pill_border=(255, 255, 255, 45),
        pill_border_width=2,
        pill_radius=14,
        pill_pad_h=30,
        pill_pad_v=10,
        margin_bottom=54,
        text_color=(255, 255, 255, 255),
        highlight_color=(255, 255, 255, 255),
        shadow=True,
        shadow_offset=(2, 3),
        shadow_color=(0, 0, 0, 95)
    )
}

# Default recommended preset
DEFAULT_STYLE_ID = "karaoke_mint"

_FONT_CACHE: Dict[Tuple[str, int, int], ImageFont.FreeTypeFont] = {}

def load_font(style: SubtitleStyle, size: int) -> ImageFont.FreeTypeFont:
    """Loads and caches font with graceful fallback."""
    for path, idx in style.font_candidates:
        key = (path, idx, size)
        if key in _FONT_CACHE:
            return _FONT_CACHE[key]
        if os.path.exists(path):
            try:
                f = ImageFont.truetype(path, size, index=idx)
                _FONT_CACHE[key] = f
                return f
            except Exception:
                continue
    return ImageFont.load_default()

def get_style(style_id: Optional[str]) -> SubtitleStyle:
    """Returns the SubtitleStyle instance by ID, falling back to default."""
    if not style_id:
        return PRESETS[DEFAULT_STYLE_ID]
    style_id_clean = style_id.strip().lower()
    if style_id_clean in PRESETS:
        return PRESETS[style_id_clean]
    print(f"[!] Warning: Unknown subtitle style '{style_id}'. Falling back to '{DEFAULT_STYLE_ID}'.")
    return PRESETS[DEFAULT_STYLE_ID]

def list_available_styles():
    """Prints a user-friendly overview of all available styles."""
    print("\n================ AVAILABLE SUBTITLE STYLES (剪映样式库) ================")
    for k, s in PRESETS.items():
        is_default = " (DEFAULT)" if k == DEFAULT_STYLE_ID else ""
        print(f"  • {k:<20}{is_default}")
        print(f"    名称: {s.display_name}")
        print(f"    描述: {s.description}")
        print(f"    参数: 字号 {s.font_size}pt | 对齐: {s.vertical_align} | 模式: {s.mode} | 底框: {s.pill_type}")
    print("=======================================================================\n")

def calculate_word_timings_fallback(card: dict, words: List[str]) -> List[Tuple[float, float]]:
    """Calculates speech-proportional time spans when neural word timestamps are absent."""
    start = card["start"]
    end = card["end"]
    duration = end - start
    if len(words) <= 1 or duration <= 0:
        return [(start, end)]

    weights = [max(1, len(re.sub(r'[^A-Za-z0-9]', '', w))) for w in words]
    total_weight = sum(weights)

    spans = []
    t_curr = start
    for i, w_weight in enumerate(weights):
        w_dur = duration * (w_weight / total_weight)
        t_next = end if i == len(weights) - 1 else t_curr + w_dur
        spans.append((round(t_curr, 3), round(t_next, 3)))
        t_curr = t_next
    return spans

def render_card_overlays(
    card: dict,
    style: SubtitleStyle,
    width: int = 1920,
    height: int = 1080
) -> List[dict]:
    """
    Renders time-bounded RGBA overlay frames for a subtitle card according to the selected style.
    Guarantees:
    - Zero wrapping (single line only)
    - Perfectly symmetric vertical centering (top margin == bottom margin == pill_pad_v)
    - Millisecond-accurate neural Whisper word timestamps (zero speech lag)
    - Subpixel kerning consistency using cumulative prefix measurements
    """
    raw_text = card["text"].strip()
    text = raw_text.upper() if style.is_uppercase else raw_text
    words = text.split()
    if not words:
        return []

    # Safe boundary check
    max_text_width = width - (style.pill_pad_h * 2 + 160)
    current_size = style.font_size
    font = load_font(style, current_size)

    temp_im = Image.new('RGBA', (10, 10))
    d_temp = ImageDraw.Draw(temp_im)

    # Auto-fit scale check
    bbox = d_temp.textbbox((0, 0), text, font=font)
    text_w = bbox[2] - bbox[0]
    while text_w > max_text_width and current_size > 22:
        current_size -= 2
        font = load_font(style, current_size)
        bbox = d_temp.textbbox((0, 0), text, font=font)
        text_w = bbox[2] - bbox[0]

    # Vertical metrics: use clean alphanumeric text to prevent punctuation descenders (e.g. comma, semicolon)
    # from artificially expanding the bounding box and shifting uppercase letters upward.
    clean_v_text = re.sub(r'[,.;:!?\'"“”‘’—–-]', '', text) or "A"
    bbox_v = d_temp.textbbox((0, 0), clean_v_text, font=font)
    text_h = bbox_v[3] - bbox_v[1]
    text_center_offset = (bbox_v[1] + bbox_v[3]) / 2.0

    # Calculate word X offsets with exact font kerning
    word_x_offsets = []
    for i in range(len(words)):
        if i == 0:
            word_x_offsets.append(0)
        else:
            prefix = ' '.join(words[:i]) + ' '
            pref_bbox = d_temp.textbbox((0, 0), prefix, font=font)
            word_x_offsets.append(pref_bbox[2] - pref_bbox[0])

    # Compute Pill and Symmetric Vertical Coordinates
    # For 9:16 vertical Shorts (height > width), lift the pill above YouTube Shorts' bottom UI & Related video link (~24% from bottom)
    effective_margin_bottom = max(style.margin_bottom, int(round(height * 0.24))) if height > width else style.margin_bottom
    if style.pill_type in ["glass", "solid", "banner"]:
        pill_w = text_w + style.pill_pad_h * 2
        pill_h = text_h + style.pill_pad_v * 2
        pill_x0 = (width - pill_w) / 2
        pill_y0 = height - effective_margin_bottom - pill_h
        pill_x1 = pill_x0 + pill_w
        pill_y1 = pill_y0 + pill_h

        text_base_x = pill_x0 + style.pill_pad_h

        # MATHEMATICALLY SYMMETRIC VERTICAL CENTERING:
        # Align center of clean text glyph bounding box to center of pill
        pill_center_y = pill_y0 + pill_h / 2.0
        text_center_offset = (bbox_v[1] + bbox_v[3]) / 2.0
        text_base_y = pill_center_y - text_center_offset
    else: # "none"
        pill_w = text_w
        pill_h = text_h
        pill_x0 = (width - pill_w) / 2
        pill_y0 = height - effective_margin_bottom - pill_h
        pill_x1 = pill_x0 + pill_w
        pill_y1 = pill_y0 + pill_h

        text_base_x = pill_x0
        pill_center_y = pill_y0 + pill_h / 2.0
        text_center_offset = (bbox_v[1] + bbox_v[3]) / 2.0
        text_base_y = pill_center_y - text_center_offset

    def draw_base_decorations(d: ImageDraw.Draw):
        if style.pill_type in ["glass", "solid", "banner"]:
            if style.shadow and style.shadow_color:
                sx, sy = style.shadow_offset
                d.rounded_rectangle(
                    [pill_x0 + sx, pill_y0 + sy, pill_x1 + sx, pill_y1 + sy],
                    radius=style.pill_radius,
                    fill=style.shadow_color
                )
            if style.pill_bg:
                outline_kw = {}
                if style.pill_border and style.pill_border_width > 0:
                    outline_kw['outline'] = style.pill_border
                    outline_kw['width'] = style.pill_border_width
                d.rounded_rectangle(
                    [pill_x0, pill_y0, pill_x1, pill_y1],
                    radius=style.pill_radius,
                    fill=style.pill_bg,
                    **outline_kw
                )

    # Mode: STATIC (Single overlay for full card duration)
    if style.mode == "static":
        overlay = Image.new('RGBA', (width, height), (0, 0, 0, 0))
        d = ImageDraw.Draw(overlay)
        draw_base_decorations(d)

        draw_kw = {'font': font, 'fill': style.text_color}
        if style.stroke_width > 0:
            draw_kw['stroke_width'] = style.stroke_width
            draw_kw['stroke_fill'] = style.stroke_color

        d.text((text_base_x, text_base_y), text, **draw_kw)
        return [{
            "start": card["start"],
            "end": card["end"],
            "overlay": overlay
        }]

    # Mode: KARAOKE
    # Use neural Whisper word timestamps if available in card
    has_neural_words = ("words" in card and len(card["words"]) == len(words))
    if has_neural_words:
        word_timings = [(w["start"], w["end"]) for w in card["words"]]
    else:
        word_timings = calculate_word_timings_fallback(card, words)

    # Build sequence of states:
    # State -1: Pre-speech envelope [card['start'], first_word['start']] -> All words normal text_color
    # State i: Spoken word i [word_timings[i][0], word_timings[i][1]] -> Word i highlighted
    # State N-1: Post-speech hold [last_word['end'], card['end']] -> Last word highlighted
    timed_states = []
    card_start = card["start"]
    card_end = card["end"]

    first_word_start = word_timings[0][0]
    if card_start < first_word_start:
        timed_states.append((-1, card_start, first_word_start))

    for idx, (w_start, w_end) in enumerate(word_timings):
        timed_states.append((idx, w_start, w_end))

    last_word_end = word_timings[-1][1]
    if last_word_end < card_end:
        timed_states.append((len(words) - 1, last_word_end, card_end))

    # Pre-render each distinct active state
    cached_overlays = {}
    overlays = []

    for active_idx, t_start, t_end in timed_states:
        if active_idx in cached_overlays:
            overlay = cached_overlays[active_idx]
        else:
            overlay = Image.new('RGBA', (width, height), (0, 0, 0, 0))
            d = ImageDraw.Draw(overlay)
            draw_base_decorations(d)

            for i, word in enumerate(words):
                word_x = text_base_x + word_x_offsets[i]
                is_active = (i == active_idx)
                color = style.highlight_color if is_active else style.text_color

                draw_kw = {'font': font, 'fill': color}
                if style.stroke_width > 0:
                    draw_kw['stroke_width'] = style.stroke_width
                    draw_kw['stroke_fill'] = style.stroke_color

                if style.pill_type == "none" and style.shadow:
                    sx, sy = style.shadow_offset
                    d.text((word_x + sx, text_base_y + sy), word, font=font, fill=style.shadow_color)

                d.text((word_x, text_base_y), word, **draw_kw)

            cached_overlays[active_idx] = overlay

        overlays.append({
            "start": t_start,
            "end": t_end,
            "overlay": overlay
        })

    return overlays

if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Subtitle Styles & Preset Engine")
    parser.add_argument("--list", action="store_true", help="List all available subtitle presets")
    parser.add_argument("--test", action="store_true", help="Render test frames for all presets")
    parser.add_argument("--out-dir", default="test_subtitles", help="Output directory for test frames")
    args = parser.parse_args()

    if args.list:
        list_available_styles()
    elif args.test:
        os.makedirs(args.out_dir, exist_ok=True)
        sample_card = {
            "text": "Your brain genuinely believes you have just been poisoned.",
            "start": 0.0,
            "end": 3.5,
            "words": [
                {"word": "Your", "start": 0.0, "end": 0.3},
                {"word": "brain", "start": 0.3, "end": 0.7},
                {"word": "genuinely", "start": 0.7, "end": 1.2},
                {"word": "believes", "start": 1.2, "end": 1.7},
                {"word": "you", "start": 1.7, "end": 2.0},
                {"word": "have", "start": 2.0, "end": 2.2},
                {"word": "just", "start": 2.2, "end": 2.5},
                {"word": "been", "start": 2.5, "end": 2.8},
                {"word": "poisoned.", "start": 2.8, "end": 3.5}
            ]
        }
        for style_id in PRESETS:
            style = get_style(style_id)
            overlays = render_card_overlays(sample_card, style, 1920, 1080)
            if overlays:
                target_idx = min(2, len(overlays) - 1)
                active_frame = overlays[target_idx]["overlay"]
                out_path = os.path.join(args.out_dir, f"style_{style_id}.png")
                active_frame.save(out_path)
                print(f"[✓] Saved test frame for {style_id:20s} -> {out_path}")
        print(f"\nAll style test frames saved in {args.out_dir}/")
    else:
        list_available_styles()

