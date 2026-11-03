"""视频号资讯卡片的发布文案：素材原文 -> 标题/副标题/要点/简介/标签/短标题/插画提示词。

文字模型一律走 agy（studio.card_llm.agy_json），codex 只负责出图（Operator 2026-09-30 定）。
提示词以原帖的 Prompt 为核心，再追加事实、原话、数字、字数上的硬约束；返回后由 validate_copy
逐条机检，有违规就把违规列表喂回去重写 1 次，仍违规则原样返回并带 "violations"，交给人工。

两类检查：
* 格式与文风（不需要素材）：标题行数/字数/高亮、副标题、要点条数与总字数、简介、标签、
  短标题、插画提示词的无字条款、zh_slop.FILLER_PATTERNS 套话、模糊来源、中文数字、破折号。
* 事实落地（传了 source_texts 才查）：文案里的数字必须能在素材原文里对上（支持
  万/亿/million/billion 换算），引号里的内容必须是素材原文里逐字出现的原话且写明是谁说的；
  素材没有的评价性形容词、把一家公司的动作泛化成「行业趋势」、把「授权/计划」写成已发生，都算违规。
* 简介必须补 bullets 里没有的信息，与 bullets 大段重复算违规。

用法：
    python3 -m studio.card_copy write <topic.json> <source_texts.json> [--out copy.json]
    python3 -m studio.card_copy validate <copy.json> [source_texts.json]

source_texts.json 是 card_materials.gather 返回的 source_texts：[{"url":..., "text":...}]。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from typing import Any, Dict, List, Optional, Tuple

from studio.card_llm import LLMError, agy_json
from studio.zh_slop import FILLER_PATTERNS

TITLE_LINE_MAX = 10          # 标题每行最多 10 字（ASCII 字符按 0.5 字计）
HILITE_LEN = (2, 5)          # 高亮词 2–5 字
SUBTITLE_MAX = 22
BULLET_COUNT = 3
BULLETS_TOTAL = (60, 110)   # 视频约 10 秒，打字读得完的量；原帖是「约 60～100 字」
DESC_MAX = 120
TAG_COUNT = 5
SHORT_TITLE_LEN = (6, 16)
SRC_PER_TEXT = 4000          # 每份素材喂给模型的字数上限
SRC_TOTAL = 12000            # 全部素材合计上限
SRC_MIN_USABLE = 300         # 素材合计不足这个数，退回选题摘要当依据
STATS_COUNT = (2, 3)         # 数据卡的数字条数（可选字段 stats）
STAT_VALUE_MAX, STAT_LABEL_MAX = 12, 10
DESC_BULLET_OVERLAP = 0.25   # 简介的 4 字片段里与 bullets 重复的比例上限

ILLUS_GUARD = "画面里不要出现任何文字、字母、数字、logo、水印；不画真实人物的脸，不仿冒任何名人。"
ILLUS_TOKENS = ("不要出现任何文字", "logo", "水印", "真实人物")

VAGUE_SOURCE = re.compile(r"据悉|网传|据传|据说|传闻|传言|有消息称|坊间")
EM_DASH = re.compile(r"[—―]")
# 中文数字当数量用（二个/三十/十亿/百分之…）；「一个」「第二」「十分」这类不算
CN_QTY = re.compile(
    r"百分之"
    r"|(?<![第唯统])[二两三四五六七八九十百千]+(?:个|条|家|名|位|款|次|倍|成|万|亿|元|年|月|天|人|项|轮|种|台|岁)"
    r"|(?<![第])一(?:万|亿|千|百|十)"
)
SHORT_TITLE_BAD = re.compile(r"[，。！、；,.!;]")
# 素材原文没有的评价性形容词不许自己加；「行业趋势」式泛化同理
EMPHASIS = re.compile(r"坚定|持续兑现|强势|重磅|震撼|炸裂|疯狂|惊人|史诗|王炸|颠覆|碾压|狂飙|暴涨|暴跌")
GENERALIZE = re.compile(
    r"纷纷|集体|整个行业|行业正在|行业趋势|各大[一-鿿]{1,4}(?:公司|厂商|巨头)|(?:芯片|科技|互联网|AI)(?:厂商|巨头|大厂)"
)
HEDGE = re.compile(r"授权|额度|计划|预计|拟")
ATTRIBUTION = re.compile(
    r"说|称|表示|写道|发文|回应|指出|透露|宣布|承认|告诉|强调|认为|回复|喊话|警告|呼吁|评价|坦言|直言|表态|发帖|发推|帖文|推文"
)
QUOTE = re.compile(r"“([^”]{2,})”|「([^」]{2,})」|『([^』]{2,})』|\"([^\"]{2,})\"")
HILITE = re.compile(r"\[([^\[\]]*)\]")

_COPY_NUM = re.compile(r"(?<![A-Za-z0-9.])(\d[\d,]*(?:\.\d+)?)\s?(万亿|亿|万|千|%|％|倍)?")
_SRC_NUM = re.compile(
    r"(?<![A-Za-z0-9.])(\d[\d,]*(?:\.\d+)?)"
    r"(?:\s*(trillion|billion|million|thousand|万亿|百万|亿|万|千)|(tn|bn|mn|[kmbt])(?![A-Za-z]))?",
    re.I,
)
_MAG = {"万亿": 1e12, "亿": 1e8, "万": 1e4, "千": 1e3, "百万": 1e6,
        "trillion": 1e12, "tn": 1e12, "t": 1e12, "billion": 1e9, "bn": 1e9, "b": 1e9,
        "million": 1e6, "mn": 1e6, "m": 1e6, "thousand": 1e3, "k": 1e3}
_EN_WORD_NUM = {"ten": 10, "eleven": 11, "twelve": 12, "twenty": 20, "thirty": 30, "forty": 40,
                "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90, "hundred": 100}
_KEYS = ("title", "subtitle", "bullets", "description", "tags", "short_title", "illustration_prompt")

ORIGINAL_PROMPT = (
    "你是一个顶级视频号爆款资讯创作者。请根据我提供的原素材/截图，按以下格式提炼为新闻资讯类短视频的发布文案：\n"
    "1.【标题】：严格2行。第1行极简定调（10字内），第2行强情绪/强反差/设问刺穿痛点（10字内）。\n"
    "2.【正文】：3行文字，约60～100字，讲清楚事件背景与核心事实，讲透背后的深层逻辑、行业启示或反常识认知。\n"
    "3.【视频简介】：提供与正文互补的宏观行业洞察，附带5个热门搜索标签。"
)


# ---------------------------------------------------------------- 度量

def _plain(line: str) -> str:
    """去掉标题里的高亮方括号。"""
    return line.replace("[", "").replace("]", "")


def _visual_width(s: str) -> float:
    """按版面宽度数字数：汉字/全角符号 1 字，ASCII 字符 0.5 字（英文词在大标题里明显更窄）。"""
    return sum(0.5 if ord(ch) < 128 else 1.0 for ch in s)


def _nchars(s: str) -> int:
    """去掉空白后的字符数。"""
    return len(re.sub(r"\s+", "", s))


def _norm(s: str) -> str:
    """比对用：小写并去掉空白与标点，只留文字和数字。"""
    return re.sub(r"[\s\W_]+", "", s.casefold())


def _fmt(x: float) -> str:
    return ("%g" % x)


# ---------------------------------------------------------------- 机检

def _text_fields(c: dict) -> List[Tuple[str, str]]:
    """文案里所有面向观众的文字：(字段名, 文本)。标签和插画提示词不算。"""
    out: List[Tuple[str, str]] = []
    title = c.get("title")
    if isinstance(title, list):
        out += [(f"title 第 {i} 行", _plain(t)) for i, t in enumerate(title, 1) if isinstance(t, str)]
    if isinstance(c.get("subtitle"), str):
        out.append(("subtitle", c["subtitle"]))
    if isinstance(c.get("bullets"), list):
        out += [(f"bullets 第 {i} 条", b) for i, b in enumerate(c["bullets"], 1) if isinstance(b, str)]
    if isinstance(c.get("description"), str):
        out.append(("description", c["description"]))
    if isinstance(c.get("short_title"), str):
        out.append(("short_title", c["short_title"]))
    return out


def _check_title(c: dict, v: List[str]) -> None:
    title = c.get("title")
    if not (isinstance(title, list) and len(title) == 2 and all(isinstance(t, str) and t.strip() for t in title)):
        v.append("title 必须是恰好 2 行的字符串列表")
        return
    for i, line in enumerate(title, 1):
        w = _visual_width(_plain(line))
        if w > TITLE_LINE_MAX:
            v.append(f"title 第 {i} 行 {_fmt(w)} 字，超过 {TITLE_LINE_MAX} 字（ASCII 字符按 0.5 字计）")
    if HILITE.search(title[0]):
        v.append("title 第 1 行不该有高亮，高亮只放第 2 行")
    hl = HILITE.findall(title[1])
    if len(hl) != 1:
        v.append(f"title 第 2 行必须恰好有 1 个用 [..] 包住的高亮词，现有 {len(hl)} 个")
    elif not HILITE_LEN[0] <= len(hl[0]) <= HILITE_LEN[1]:
        v.append(f"title 高亮词「{hl[0]}」{len(hl[0])} 字，要 {HILITE_LEN[0]}–{HILITE_LEN[1]} 字")
    if re.search(r"[\[\]]", HILITE.sub("", title[0] + title[1])):
        v.append("title 里有多余或没配对的方括号")


def _check_subtitle(c: dict, v: List[str]) -> None:
    s = c.get("subtitle")
    if not isinstance(s, str) or not s.strip():
        v.append("subtitle 不能为空")
    elif _visual_width(s) > SUBTITLE_MAX:
        v.append(f"subtitle {_fmt(_visual_width(s))} 字，超过 {SUBTITLE_MAX} 字")


def _check_bullets(c: dict, v: List[str]) -> None:
    b = c.get("bullets")
    if not (isinstance(b, list) and all(isinstance(x, str) and x.strip() for x in b)):
        v.append("bullets 必须是非空字符串列表")
        return
    if len(b) != BULLET_COUNT:
        v.append(f"bullets 有 {len(b)} 条，要恰好 {BULLET_COUNT} 条")
    total = sum(_nchars(x) for x in b)
    if not BULLETS_TOTAL[0] <= total <= BULLETS_TOTAL[1]:
        v.append(f"bullets 合计 {total} 字，要 {BULLETS_TOTAL[0]}–{BULLETS_TOTAL[1]} 字")


def _check_description(c: dict, v: List[str]) -> None:
    d = c.get("description")
    if not isinstance(d, str) or not d.strip():
        v.append("description 不能为空")
    elif _nchars(d) > DESC_MAX:
        v.append(f"description {_nchars(d)} 字，超过 {DESC_MAX} 字")
    elif "#" in d:
        v.append("description 里不要带 # 标签，标签单独放 tags")


def _shingles(s: str, n: int = 4) -> set:
    t = _norm(s)
    return {t[i:i + n] for i in range(len(t) - n + 1)}


def _check_description_overlap(c: dict, v: List[str]) -> None:
    """简介要补 bullets 里没有的信息：4 字片段大比例与 bullets 重复就是在复述。"""
    d, b = c.get("description"), c.get("bullets")
    if not (isinstance(d, str) and isinstance(b, list)):
        return
    ds = _shingles(d)
    if not ds:
        return
    bs = set().union(*[_shingles(x) for x in b if isinstance(x, str)])
    ratio = len(ds & bs) / len(ds)
    if ratio >= DESC_BULLET_OVERLAP:
        v.append(f"description 有 {ratio:.0%} 的片段与 bullets 重复，要补 bullets 里没有的信息"
                 "（素材里的对照、时间节点、口径说明），不要复述")


def _check_stats(c: dict, v: List[str]) -> None:
    """stats 是可选字段（数据卡用）：有就要 2–3 项，每项 value（数字+单位或期限）和 label（短说明）。"""
    st = c.get("stats")
    if st is None:
        return
    if not (isinstance(st, list) and STATS_COUNT[0] <= len(st) <= STATS_COUNT[1]
            and all(isinstance(x, dict) and isinstance(x.get("value"), str) and isinstance(x.get("label"), str)
                    and x["value"].strip() and x["label"].strip() for x in st)):
        v.append(f"stats 要是 {STATS_COUNT[0]}–{STATS_COUNT[1]} 项 {{value,label}} 的列表，或者整个不写")
        return
    for i, x in enumerate(st, 1):
        if len(x["value"].strip()) > STAT_VALUE_MAX or len(x["label"].strip()) > STAT_LABEL_MAX:
            v.append(f"stats 第 {i} 项太长：value ≤ {STAT_VALUE_MAX} 字、label ≤ {STAT_LABEL_MAX} 字")
        if not re.search(r"\d", x["value"]):
            v.append(f"stats 第 {i} 项 value「{x['value']}」里没有数字")


def _check_tags(c: dict, v: List[str]) -> None:
    t = c.get("tags")
    if not (isinstance(t, list) and all(isinstance(x, str) for x in t)):
        v.append("tags 必须是字符串列表")
        return
    if len(t) != TAG_COUNT:
        v.append(f"tags 有 {len(t)} 个，要恰好 {TAG_COUNT} 个")
    bad = [x for x in t if not re.fullmatch(r"#[^\s#]{2,}", x)]
    if bad:
        v.append(f"tags 格式不对（要 # 开头、无空格、至少 2 字）：{bad}")
    if len({x.casefold() for x in t}) != len(t):
        v.append("tags 有重复")


def _check_short_title(c: dict, v: List[str]) -> None:
    s = c.get("short_title")
    if not isinstance(s, str) or not s.strip():
        v.append("short_title 不能为空")
        return
    if not SHORT_TITLE_LEN[0] <= _nchars(s) <= SHORT_TITLE_LEN[1]:
        v.append(f"short_title {_nchars(s)} 字，要 {SHORT_TITLE_LEN[0]}–{SHORT_TITLE_LEN[1]} 字")
    if SHORT_TITLE_BAD.search(s):
        v.append("short_title 不要用逗号、句号、感叹号、顿号、分号")


def _check_illustration(c: dict, v: List[str]) -> None:
    p = c.get("illustration_prompt")
    if not isinstance(p, str) or _nchars(p) < 20:
        v.append("illustration_prompt 缺失或太短")
    elif not all(tok in p.replace("LOGO", "logo").replace("Logo", "logo") for tok in ILLUS_TOKENS):
        v.append("illustration_prompt 必须写明「画面里不要出现任何文字、字母、数字、logo、水印」和不画真实人物的脸")


def _check_style(c: dict, v: List[str]) -> None:
    for name, text in _text_fields(c):
        for pat, label in FILLER_PATTERNS:
            m = re.search(pat, text)
            if m:
                v.append(f"{name} 命中套话「{m.group(0)}」：{label}")
        m = VAGUE_SOURCE.search(text)
        if m:
            v.append(f"{name} 用了模糊来源「{m.group(0)}」，要写明具体是谁说的、哪家报道的，或直接陈述事实")
        if EM_DASH.search(text):
            v.append(f"{name} 含破折号，改成逗号或拆句")
        m = CN_QTY.search(text)
        if m:
            v.append(f"{name} 用了中文数字「{m.group(0)}」，数量一律写阿拉伯数字")


def _source_values(text: str) -> List[float]:
    """素材里出现过的全部数值：原样值、按 万/亿/million/billion 换算后的值、英文小数词。"""
    vals: List[float] = []
    for m in _SRC_NUM.finditer(text):
        try:
            x = float(m.group(1).replace(",", ""))
        except ValueError:
            continue
        vals.append(x)
        unit = (m.group(2) or m.group(3) or "").lower()
        if unit in _MAG:
            vals.append(x * _MAG[unit])
    for w in re.findall(r"\b[a-z]+\b", text.lower()):
        if w in _EN_WORD_NUM:
            vals.append(float(_EN_WORD_NUM[w]))
    return vals


def _num_grounded(x: float, mult: float, src: List[float]) -> bool:
    """文案数值能否在素材数值里对上：原样值要一致；带 万/亿 换算的允许 3% 的四舍五入误差。"""
    for cand in {x, x * mult}:
        for s in src:
            if abs(cand - s) <= 1e-6 * max(abs(s), 1.0):
                return True
            if mult > 1 and s and abs(cand - s) / abs(s) <= 0.03:
                return True
    return False


def _check_numbers(fields: List[Tuple[str, str]], src_text: str, v: List[str]) -> None:
    src = _source_values(src_text)
    for name, text in fields:
        for m in _COPY_NUM.finditer(text):
            try:
                x = float(m.group(1).replace(",", ""))
            except ValueError:
                continue
            unit = m.group(2) or ""
            tail = text[m.end():m.end() + 1]
            if tail in ("月", "日", "号", "点"):
                continue                                   # 日期/钟点不查
            if tail == "年" and 1900 <= x <= 2100 and float(x).is_integer():
                continue                                   # 年份不查
            if x < 10 and float(x).is_integer() and not unit:
                continue                                   # 个位整数（3 条、5 个）多是数量词，不查
            if not _num_grounded(x, _MAG.get(unit, 1.0), src):
                v.append(f"{name} 里的数字「{m.group(0).strip()}」在素材原文里对不上，素材没写的数字不许写")


def _check_quotes(fields: List[Tuple[str, str]], src_text: str, v: List[str]) -> None:
    src = _norm(src_text)
    for name, text in fields:
        for m in QUOTE.finditer(text):
            seg = next(g for g in m.groups() if g)
            if _norm(seg) not in src:
                v.append(f"{name} 的引号内容「{seg}」不是素材原文里逐字出现的原话；去掉引号改用转述"
                         "（英文素材的译文也不能加引号）")
            elif not ATTRIBUTION.search(text):
                v.append(f"{name} 引用了原话「{seg}」但没写明是谁说的")


def _check_wording(fields: List[Tuple[str, str]], src_text: str, v: List[str]) -> None:
    """素材没有的评价词、「行业趋势」式泛化，以及把「授权」写成已发生的回购。"""
    src = _norm(src_text)
    for name, text in fields:
        for rx, what in ((EMPHASIS, "素材里没有的评价性说法"), (GENERALIZE, "把个案泛化成行业趋势")):
            for m in rx.finditer(text):
                if _norm(m.group(0)) not in src:
                    v.append(f"{name} 里的「{m.group(0)}」是{what}，素材原文没这么说，删掉或改成素材里的事实")
    if "授权" in src_text and "回购" in src_text:
        for name, text in fields:
            if "回购" in text and not HEDGE.search(text):
                v.append(f"{name} 提到「回购」但没带「授权/额度/计划」口径，素材说的是授权，不能写成已发生的回购")


def _stat_fields(c: dict) -> List[Tuple[str, str]]:
    return [(f"stats 第 {i} 项", str(x.get("value") or ""))
            for i, x in enumerate(c.get("stats") or [], 1) if isinstance(x, dict)]


def validate_stats(c: dict, source_texts: Optional[List[dict]] = None) -> List[str]:
    """只查 stats（数据卡用）：格式，以及数字能否在素材原文里对上。没有 stats 返回「没有 stats」。"""
    if not c.get("stats"):
        return ["没有 stats"]
    v: List[str] = []
    _check_stats(c, v)
    if source_texts:
        _check_numbers(_stat_fields(c), "\n".join(str(t.get("text") or "") for t in source_texts), v)
    return v


def _check_grounding(c: dict, source_texts: List[dict], v: List[str]) -> None:
    src_text = "\n".join(str(t.get("text") or "") for t in source_texts)
    fields = _text_fields(c)
    _check_numbers(fields, src_text, v)
    _check_quotes(fields, src_text, v)
    _check_wording(fields, src_text, v)
    _check_numbers(_stat_fields(c), src_text, v)


def validate_copy(c: dict, source_texts: Optional[List[dict]] = None) -> List[str]:
    """返回违规列表，空列表表示通过。

    不带 source_texts 只查格式与文风；带上（[{"url","text"}]）再查数字和引号能否在素材原文里对上。
    """
    v: List[str] = []
    if not isinstance(c, dict):
        return ["文案不是 JSON 对象"]
    missing = [k for k in _KEYS if k not in c]
    if missing:
        v.append(f"缺少字段：{missing}")
    _check_title(c, v)
    _check_subtitle(c, v)
    _check_bullets(c, v)
    _check_description(c, v)
    _check_description_overlap(c, v)
    _check_stats(c, v)
    _check_tags(c, v)
    _check_short_title(c, v)
    _check_illustration(c, v)
    _check_style(c, v)
    if source_texts:
        _check_grounding(c, source_texts, v)
    return v


# ---------------------------------------------------------------- 提示词

def _prepare_sources(topic: dict, source_texts: List[dict]) -> Tuple[List[dict], List[str]]:
    """截断到提示词预算内；素材太少就退回选题摘要当依据，并记一条备注。"""
    shown: List[dict] = []
    used = 0
    for t in source_texts or []:
        text = str(t.get("text") or "").strip()
        if not text:
            continue
        room = min(SRC_PER_TEXT, SRC_TOTAL - used)
        if room <= 0:
            break
        text = text[:room]
        shown.append({"url": t.get("url") or "", "text": text})
        used += len(text)
    notes: List[str] = []
    if used < SRC_MIN_USABLE:
        summary = "。".join(x for x in (topic.get("title"), topic.get("original_title"), topic.get("summary")) if x)
        if summary and summary not in {s["text"] for s in shown}:
            shown.append({"url": topic.get("url") or "", "text": summary[:SRC_PER_TEXT]})
        notes.append("素材原文过短，文案只能依据 AIHOT 聚合摘要，发布前请对照原链接核实事实")
    return shown, notes


def _build_prompt(topic: dict, sources: List[dict]) -> str:
    labels = "、".join(label for _, label in FILLER_PATTERNS)
    material = "\n\n".join(
        f"【素材 {i}】来源：{s['url'] or '（无链接）'}\n{s['text']}" for i, s in enumerate(sources, 1))
    meta = [f"选题（只用来定方向，不当事实来源）：{topic.get('title', '')}"]
    if topic.get("angle"):
        meta.append(f"选题角度：{topic['angle']}")
    if topic.get("source_name"):
        meta.append(f"素材来源：{topic['source_name']}")
    if topic.get("published_at"):
        meta.append(f"发布时间：{topic['published_at']}")
    return f"""{ORIGINAL_PROMPT}

在此基础上，本次必须同时遵守以下硬约束：

一、事实
1. 事实只能来自下面的「素材原文」。素材没写的数字、日期、人名、公司、因果一律不许写，不许凭记忆补充、推测或类比。
2. 素材里带不确定口径的说法（计划、可能、报道称、据某人说）要保留这个口径，不能升级成确定事实；强情绪、强反差只能靠角度和措辞，不能靠夸大事实。
3. 数量、金额、比例一律用阿拉伯数字（写 2 万亿美元，不写「两万亿美元」；写 70%，不写「百分之七十」）。数字必须与素材原文一致，单位换算要算对（1 billion = 10 亿）。
4. 人物原话：只有素材里确有这句原话，才可以加引号，并在同一句里写明是谁说的；引号里必须是素材里逐字出现的原文（英文素材就保留英文原句，不要自己翻译后再加引号）。否则一律转述、不加引号。不要用引号做强调或标注术语。
5. 不写「据悉、网传、据传、据说、有消息称」这类模糊来源；要写具体是谁发的、哪家媒体报道的，素材没写来源就直接陈述素材里的事实。
6. 素材是网页抓取的，末尾可能混进「相关文章、推荐阅读、热门榜单、订阅、版权页脚」等与本条事件无关的标题或文字：这些不是本条事件的事实，一律不许引用；只写围绕选题事件本身的内容。
7. 口径别升级：授权、额度、计划、预计、拟、可能，都不是已经发生的事。「回购授权」不能写成「回购」，「授权总额」不能写成「已回购金额」，「剩余计划」不能写成「全部」。标题、副标题、要点、简介每一处都要守。
8. 不要把一家公司的动作、说法、动机推广成「行业趋势」「芯片厂商都在……」「各大公司纷纷……」。别的公司的事件只能当并列事实陈述（时间、金额），不写它的动机或因果，除非素材原文明确写了。
9. 不加素材里没有的评价性形容词（坚定、强势、重磅、震撼、疯狂、持续兑现、史诗级）；力度靠事实和角度，不靠形容词。

二、格式（字数按汉字算，英文字母、数字按半个字算标题宽度）
- title：恰好 2 个字符串。第 1 行极简定调，不超过 10 字；第 2 行强情绪、强反差或设问，不超过 10 字。第 2 行里必须有且只有一个用英文方括号 [ ] 包住的高亮词（2–5 个字，括号不计字数），第 1 行不要方括号。
- subtitle：不超过 22 字，提取本条最核心的一个数字或一个价值点。
- bullets：恰好 3 条，合计 85–105 字（视频只有 10 秒左右，观众读得完才算数；每条不超过 40 字）。第 1 条讲事件背景与核心事实，第 2 条讲最关键的细节或数字，第 3 条讲背后的深层逻辑、行业启示或反常识认知。三条不重复；不要编号，不要项目符号。
- description：不超过 120 字，与 bullets 互补，必须给出 bullets 里没有的一条信息：素材里的对照、时间节点、前因后果，或口径说明（这是授权/计划/预计而不是已发生的结果，信息来自公司公告或某家媒体）。不复述 bullets 的句子和数字，不带 # 标签。素材里找不到可补充的对照信息，就老实写口径说明，不许编造行业结论。
- stats：2–3 项，用来画一张数据卡。每项 {{"value": 素材里出现的数字加单位或期限（如 1500 亿美元、2028 财年，不超过 12 字）, "label": 用素材里的原词说明这个数字是什么（不超过 8 字）}}。只挑素材里明确写出的数字，不许自己换算、推算。
- tags：恰好 5 个，每个以 # 开头、不含空格和标点，是中国用户会搜的热门词（公司名、产品名、领域词混搭）。
- short_title：视频号短标题，6–16 字，直接写事件本身，不用逗号、句号、感叹号、顿号，不用 emoji。
- illustration_prompt：给 AI 生图模型的中文提示词，描述一幅能隐喻本条新闻的横版 16:9 插画：具体的视觉隐喻（象征物、场景、构图）、白色或浅色干净背景、扁平插画风。人物只用剪影、背影、抽象小人或卡通角色，不出现真实人物的脸和名字。结尾必须原样写上「{ILLUS_GUARD}」

三、文风
- 全部文字不使用破折号（——），不使用感叹号堆叠。
- 避免这些套话与黑话：{labels}。
- 口语、短句、有信息量，像一个懂行的朋友在群里讲这件事；不要空泛拔高。

{chr(10).join(meta)}

素材原文：
{material}

只输出一个 JSON 对象，键名固定为 title、subtitle、bullets、description、tags、short_title、illustration_prompt、stats，
类型分别是 字符串数组(2 个)、字符串、字符串数组(3 个)、字符串、字符串数组(5 个)、字符串、字符串、对象数组(2–3 个)。
字符串内部不要使用英文半角双引号，需要引号时用中文引号“ ”。"""


def _rewrite_prompt(base: str, prev: dict, violations: List[str]) -> str:
    listing = "\n".join(f"- {x}" for x in violations)
    return (f"{base}\n\n---\n下面是你上一版的输出，机检发现这些违规：\n{listing}\n\n"
            f"上一版：\n{json.dumps(prev, ensure_ascii=False, indent=1)}\n\n"
            "请逐条修正上面的违规，没有违规的部分尽量保持不变，重新输出完整的 JSON 对象（键名与类型不变）。")


# ---------------------------------------------------------------- 归一化

def _as_list(x: Any) -> List[str]:
    if isinstance(x, str):
        x = [p for p in re.split(r"[\n\r]+", x) if p.strip()]
    return [str(p).strip() for p in x] if isinstance(x, list) else []


def _normalize(raw: Any) -> Dict[str, Any]:
    """把模型输出整理成规定类型：只做无损的格式归一，内容问题留给 validate_copy 报。"""
    if isinstance(raw, list) and len(raw) == 1 and isinstance(raw[0], dict):
        raw = raw[0]
    if not isinstance(raw, dict):
        raise LLMError(f"文案不是 JSON 对象：{str(raw)[:200]!r}")
    title = [re.sub(r"[［【]", "[", re.sub(r"[］】]", "]", t)) for t in _as_list(raw.get("title"))]
    bullets = [re.sub(r"^\s*(?:\d+[.、)）]|[•·▶▸*-])\s*", "", b) for b in _as_list(raw.get("bullets"))]
    tags = raw.get("tags")
    if isinstance(tags, str):
        tags = re.split(r"[\s,，、]+", tags.strip())
    tags = [("#" + str(t).lstrip("#＃").strip()) for t in (tags or []) if str(t).strip("#＃ ")]
    out: Dict[str, Any] = {
        "title": title,
        "subtitle": str(raw.get("subtitle") or "").strip(),
        "bullets": bullets,
        "description": str(raw.get("description") or "").strip(),
        "tags": tags,
        "short_title": str(raw.get("short_title") or "").strip(),
        "illustration_prompt": str(raw.get("illustration_prompt") or "").strip(),
    }
    stats = raw.get("stats")
    if isinstance(stats, list):
        out["stats"] = [{"value": str(x.get("value") or "").strip(), "label": str(x.get("label") or "").strip()}
                        for x in stats if isinstance(x, dict)]
    prompt = out["illustration_prompt"]
    if prompt and not all(tok in prompt.replace("LOGO", "logo").replace("Logo", "logo") for tok in ILLUS_TOKENS):
        out["illustration_prompt"] = prompt.rstrip("。 \n") + "。" + ILLUS_GUARD
    return out


# ---------------------------------------------------------------- 对外入口

def write_copy(topic: dict, source_texts: List[dict], model: Optional[str] = None) -> dict:
    """写一条卡片的全套文案（走 agy）。首轮 agy 调用失败会抛 LLMError。

    返回 {title, subtitle, bullets, description, tags, short_title, illustration_prompt, stats}；
    重写一次后仍有违规就多带 "violations": [...]；素材不足等情况带 "notes": [...]。
    """
    sources, notes = _prepare_sources(topic, source_texts)
    prompt = _build_prompt(topic, sources)
    best = _normalize(agy_json(prompt, model=model))
    best_v = validate_copy(best, sources)
    if best_v:
        try:
            second = _normalize(agy_json(_rewrite_prompt(prompt, best, best_v), model=model))
            second_v = validate_copy(second, sources)
            if len(second_v) <= len(best_v):
                best, best_v = second, second_v
        except LLMError as e:
            notes.append(f"重写失败，保留首版：{e}")
    if best_v:
        best["violations"] = best_v
    if notes:
        best["notes"] = notes
    return best


# ---------------------------------------------------------------- CLI

def _load_json(path: str) -> Any:
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python3 -m studio.card_copy", description="视频号资讯卡片文案")
    sub = ap.add_subparsers(dest="cmd", required=True)
    w = sub.add_parser("write", help="按选题和素材原文写文案")
    w.add_argument("topic")
    w.add_argument("source_texts")
    w.add_argument("--model", default=None)
    w.add_argument("--out", default=None, help="同时把结果写进这个 json 文件")
    c = sub.add_parser("validate", help="机检一份已有文案")
    c.add_argument("copy")
    c.add_argument("source_texts", nargs="?", default=None)
    a = ap.parse_args(argv)

    if a.cmd == "write":
        res = write_copy(_load_json(a.topic), _load_json(a.source_texts), model=a.model)
        text = json.dumps(res, ensure_ascii=False, indent=1)
        if a.out:
            with open(a.out, "w", encoding="utf-8") as fh:
                fh.write(text + "\n")
        print(text)
        return 1 if res.get("violations") else 0
    copy = _load_json(a.copy)
    v = validate_copy(copy, _load_json(a.source_texts) if a.source_texts else None)
    print(json.dumps(v, ensure_ascii=False, indent=1) if v else "OK")
    return 1 if v else 0


if __name__ == "__main__":
    sys.exit(main())
