"""zh_slop.py - AI 腔风险检查器（中文）。

为什么不用现成的：`tools/slop-guard` 和 GitHub 上的同类工具都按空格分词，
中文整段会被切成极少数 token。2026-09-16 实测：138 字符的中文 AI 套话被 slop-guard
切成 5 个 word 并拿到 100/100 clean，同样五句英文是 0/100 saturated。
`lynote-ai/ai-text-detector` 的分词做了 CJK，但它的 `_AI_MARKERS` / `_TRANSITIONS`
词表是纯英文的，实测对三份 AI 味强弱不同的中文稿给出 30/30/33，零区分度。

本模块借用它的信号加权骨架（Signal(value, weight) 归一后加权平均，输出可解释信号
而非黑盒分数，短样本拒绝下结论），把信号全部换成对中文成立的。

信号分两类：

* **硬缺陷**（无自然正当用途，目标为零）：句中加粗、套话词、正文引用块、
  中文破折号密度、金句式段落收尾。这类不需要「人写的样本」做参照，
  因为它们本身就是缺陷。
* **分布特征**（多少算正常没有绝对答案）：句长 burstiness、段落长度变异系数。
  这类只做弱权重提示，不单独构成判定依据。

分数是风险估计，不是作者身份的证据。
"""

from __future__ import annotations

import json
import re
import statistics
from dataclasses import asdict, dataclass
from typing import Any, Dict, List

MIN_CHARS = 200  # 低于此长度不下结论：样本太短，任何统计都是噪声
RECAP_MIN_CHARS = 1200  # 负面发现密度只对完整复盘生效，短文本不该被这条要求

# 删掉不损失任何信息的词。不含"然而/因此"这类正常关联词，那些靠密度判断。
FILLER_PATTERNS = [
    (r"不仅仅?[^，。！？]{0,14}(?:更|而)是", "空转对比（不仅…更是）"),
    (r"值得(?:注意|一提)的是", "万能开场（值得注意的是）"),
    (r"毫无疑问|不言而喻|显而易见", "万能断言（毫无疑问）"),
    (r"前所未有|划时代|里程碑式", "空洞拔高（前所未有）"),
    (r"深入(?:探讨|剖析|解读)", "学术腔（深入探讨）"),
    (r"底层逻辑|第一性原理(?!的具体)", "黑话（底层逻辑）"),
    (r"赋能|抓手|打法|心智|颗粒度", "商业黑话（赋能/抓手）"),
    (r"重新定义|范式(?:革命|转移|升级)", "空洞拔高（重新定义/范式）"),
    (r"综上所述|总而言之|归根结底", "八股收尾（综上所述）"),
    (r"让我们(?:一起)?(?:来)?(?:深入)?(?:探讨|看看|了解|走进)", "召唤式（让我们…）"),
    (r"在这个[^，。]{0,10}的时代", "空洞背景（在这个…时代）"),
    (r"不难(?:发现|看出)|众所周知", "预设共识（众所周知）"),
]

# 失败、排除、否决、返工。一篇复盘的信息量几乎全部来自这类材料。
# 2026-09-16 用七个版本标定：这是唯一能干净分开「被打回」与「被接受」的指标。
# 用本词表实测，打回组 4.1 / 6.5 每千字，被接受组 7.2 ~ 14.5，两组不重叠。
# 数字密度反而是被打回那两版最高，所以堆数字救不了一篇讲「我做了什么」的稿子。
# 注意 v2 以 6.5 落在打回组，但它被打回的原因是方向（仍以作品为主体），
# 不是密度不足；方向性问题规则检不出来，靠 reference/x-drafts.md 的约束。
NEGATIVE_FINDINGS = [
    # 失败与故障
    "失败", "没做成", "出错", "报错", "崩溃", "超时", "卡住", "丢了", "漏掉",
    "没进去", "静默", "缺陷", "故障", "异常", "超标", "翻车", "失效", "无效",
    "没生效", "不生效", "假阴性", "误报", "漏报", "对不齐", "失步",
    # 排除与否决
    "砍掉", "排除", "否决", "否掉", "被否", "作废", "放弃", "拒绝", "不能用",
    "没用上", "不采用", "未采用", "剔除", "删掉", "去掉", "不提", "没提",
    # 返工与改道
    "返工", "重跑", "推翻", "回炉", "改道", "换掉", "替换", "降级", "退回",
    "绕过", "绕开", "规避", "兜底", "重写",
    # 判断与纠错
    "不对", "错的", "坑", "问题在", "没法", "无法核实", "不该",
    # 证伪与反驳。打哈欠那集几乎全部否证都用动词短语表达，最初一条都没算进来。
    "证伪", "推翻", "反驳", "拆掉", "杀死", "站不住", "不成立", "证不了",
    "分不清", "查不到", "查不实", "没有答案", "不确定", "存疑", "利益冲突",
    "自评", "未复制", "复制失败", "被否定", "不支持", "相反",
]

# 正常关联词。单个无罪，密度过高才是 AI 腔。
CONNECTIVES = [
    "然而", "因此", "此外", "并且", "同时", "首先", "其次", "再次", "最后",
    "总之", "另外", "从而", "进而", "于是", "由此可见", "换句话说", "换言之",
    "与此同时", "更重要的是", "事实上",
]

SENT_SPLIT = re.compile(r"[。！？；!?;]+")
CJK = re.compile(r"[一-鿿]")
CODE_BLOCK = re.compile(r"```.*?```", re.S)
INLINE_CODE = re.compile(r"`[^`\n]+`")
MD_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
MD_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")
URL = re.compile(r"https?://\S+")
HEADING = re.compile(r"(?m)^#{1,6}\s+.*$")
BOLD = re.compile(r"\*\*([^*\n]{1,40})\*\*")
BLOCKQUOTE = re.compile(r"(?m)^\s*>")
LIST_LINE = re.compile(r"(?m)^\s*(?:[-*•]|\d+[.)])\s+")
# 「不是 X，而是 Y」/「并非 X，而是 Y」/「不在于 X，而在于 Y」
NEG_PARALLEL = re.compile(r"(?:并?不是|并非|(?:恰恰)?不在于)[^，。！？]{2,30}[，,]\s*(?:而是|而在于|是)")


@dataclass(frozen=True)
class Signal:
    name: str
    value: float          # 0~1，越高越像 AI 腔
    weight: float
    note: str


def _clamp01(x: float) -> float:
    return max(0.0, min(1.0, x))


def _strip_markup(text: str) -> str:
    """去掉代码块、图片、链接地址、标题标记，只留作者的散文。

    提示词与日志是原样引用的素材，不该计入作者文风。
    """
    t = CODE_BLOCK.sub(" ", text)
    t = MD_IMAGE.sub(" ", t)
    t = MD_LINK.sub(r"\1", t)
    t = URL.sub(" ", t)
    t = INLINE_CODE.sub(" ", t)
    t = HEADING.sub(" ", t)
    return t


def _prose_paragraphs(body: str) -> List[str]:
    out = []
    for p in body.split("\n\n"):
        p = p.strip()
        if not p or LIST_LINE.match(p) or BLOCKQUOTE.match(p):
            continue
        if len(CJK.findall(p)) < 10:
            continue
        out.append(p)
    return out


def analyze(text: str) -> Dict[str, Any]:
    raw = text
    body = _strip_markup(raw)
    cjk_chars = len(CJK.findall(body))

    if cjk_chars < MIN_CHARS:
        return {
            "score": 0,
            "verdict": "insufficient",
            "cjk_chars": cjk_chars,
            "conclusion": f"中文正文仅 {cjk_chars} 字，低于 {MIN_CHARS} 字不下结论。",
            "signals": [],
            "hard_failures": [],
            "caveats": ["样本过短，任何统计信号都是噪声。"],
        }

    per_k = cjk_chars / 1000.0

    # 允许对数字、百分比、指标等硬核数据进行加粗强调（如 **100倍 vs 1000倍**）；
    # 仅拦截纯抽象词/套话词的 AI 腔句中加粗（如 **非常重要**、**值得注意**）
    bold_hits = [b for b in BOLD.findall(body) if not re.search(r"[\dA-Za-z%倍万亿秒分元刀步项]", b)]
    filler_hits = []
    for pat, label in FILLER_PATTERNS:
        n = len(re.findall(pat, body))
        if n:
            filler_hits.append((label, n))
    dash_n = body.count("——")
    quote_lines = len(BLOCKQUOTE.findall(raw))
    neg_par = len(NEG_PARALLEL.findall(body))

    paras = _prose_paragraphs(body)
    aphorism = 0
    for p in paras:
        last = [s.strip() for s in SENT_SPLIT.split(p) if s.strip()]
        if not last:
            continue
        tail = last[-1]
        n_cjk = len(CJK.findall(tail))
        # 含数字、英文标识符或技术名词的短句是结论，不是金句。
        # 「搜索量和意图适配是两回事」这类判断曾被误判，导致拆短句反而扣分。
        technical = re.search(r"[\dA-Za-z]", tail) or any(
            w in tail for w in ("档位", "帧", "镜", "字幕", "母带", "超分", "锁", "闸",
                                "接口", "脚本", "工具", "流程", "日志", "参数", "证据")
        )
        if 0 < n_cjk <= 18 and not technical and len(last) >= 2:
            aphorism += 1
    aphorism_ratio = aphorism / len(paras) if paras else 0.0

    # --- 分布特征 ---
    sents = [s.strip() for s in SENT_SPLIT.split(body) if len(CJK.findall(s)) >= 4]
    lens = [len(CJK.findall(s)) for s in sents] or [1]
    mean_len = statistics.mean(lens)
    burst = (statistics.pstdev(lens) / mean_len) if len(lens) > 1 and mean_len else 0.0
    plens = [len(CJK.findall(p)) for p in paras] or [1]
    pmean = statistics.mean(plens)
    para_cv = (statistics.pstdev(plens) / pmean) if len(plens) > 1 and pmean else 0.0

    conn_hits = sum(body.count(c) for c in CONNECTIVES)
    conn_density = conn_hits / per_k if per_k else 0.0

    neg_hits = sum(body.count(w) for w in NEGATIVE_FINDINGS)
    neg_density = neg_hits / per_k if per_k else 0.0
    is_recap = cjk_chars >= RECAP_MIN_CHARS

    signals = [
        Signal("intrasentence_bold", _clamp01(len(bold_hits) / 6), 0.22,
               f"句中加粗 {len(bold_hits)} 处" + (f"，如 {bold_hits[0][:16]}" if bold_hits else "")),
        Signal("filler_phrases", _clamp01(len(filler_hits) / 4), 0.22,
               "套话 " + ("；".join(f"{l}×{n}" for l, n in filler_hits[:3]) if filler_hits else "无")),
        Signal("em_dash_density", _clamp01((dash_n / per_k) / 6) if per_k else 0.0, 0.10,
               f"中文破折号 {dash_n} 处，{dash_n / per_k:.1f}/千字" if per_k else "n/a"),
        Signal("blockquote_in_prose", _clamp01(quote_lines / 10), 0.10,
               f"正文引用块 {quote_lines} 行（提示词应使用代码块）"),
        Signal("aphorism_ending", _clamp01((aphorism_ratio - 0.15) / 0.45), 0.14,
               f"金句式收尾段落 {aphorism}/{len(paras)}（{aphorism_ratio:.0%}）"),
        Signal("negative_parallelism", _clamp01((neg_par / per_k) / 3) if per_k else 0.0, 0.08,
               f"「不是/并非/不在于X而是Y」{neg_par} 处"),
        Signal("low_burstiness", _clamp01((0.55 - burst) / 0.45), 0.08,
               f"句长变异 {burst:.2f}（低=节奏单调）"),
        Signal("connective_density", _clamp01((conn_density - 6) / 14), 0.06,
               f"关联词 {conn_hits} 次，{conn_density:.1f}/千字"),
    ]
    score = round(sum(s.value * s.weight for s in signals) / sum(s.weight for s in signals) * 100)

    # 硬缺陷单独列出：它们没有正当用途，不靠总分掩盖
    hard: List[str] = []
    if bold_hits:
        hard.append(f"句中加粗 {len(bold_hits)} 处，应为 0")
    if filler_hits:
        hard.append("套话词：" + "；".join(f"{l}×{n}" for l, n in filler_hits))
    if quote_lines:
        hard.append(f"正文引用块 {quote_lines} 行，提示词/日志应改代码块")
    if per_k and dash_n / per_k > 6:
        hard.append(f"中文破折号 {dash_n / per_k:.1f}/千字，超过 6/千字")

    verdict = "clean" if score < 25 and not hard else ("moderate" if score < 50 else "heavy")

    return {
        "score": score,
        "verdict": verdict,
        "cjk_chars": cjk_chars,
        "conclusion": {
            "clean": "未见明显 AI 腔信号。",
            "moderate": "存在一些 AI 腔信号，建议按最强信号逐条核对。",
            "heavy": "AI 腔信号明显，建议重写。",
        }[verdict],
        "signals": [asdict(s) for s in sorted(signals, key=lambda s: s.value * s.weight, reverse=True)],
        "hard_failures": hard,
        "caveats": [
            "分数是风格风险估计，不是作者身份的证据。",
            "代码块、提示词原文、链接与图片已排除在统计之外。",
        ],
    }


def analyze_path(path: str) -> Dict[str, Any]:
    with open(path, "r", encoding="utf-8") as f:
        return analyze(f.read())


def evaluate_jev_ai_taste(en_distilled_state: Dict[str, Any]) -> Dict[str, Any]:
    """Layer 2 semantic AI-taste gate via TypeSafe Jev System One.

    Requires `en_distilled_state` translated into English per Jev Rule 0:
      - article.paragraphs_en: List[str]
      - article.paragraph_closers_en: List[str]
      - article.retrospective_en: str
      - article.references_en: List[str]
      - metrics: Dict[str, Any]
    """
    from studio.criteria_specs import X_ARTICLE_AI_TASTE_PROBES, X_ARTICLE_AI_TASTE_THRESHOLDS
    from studio.typesafe import get_client

    client = get_client()
    if not client.is_available():
        return {"status": "SKIPPED", "reason": "No TypeSafe API key configured"}

    response = client.evaluate(state=en_distilled_state, questions=X_ARTICLE_AI_TASTE_PROBES)
    if not response or "answers" not in response:
        return {"status": "SKIPPED", "reason": "Jev API unreachable or timed out"}

    ans = response["answers"]
    failures: List[str] = []

    c_score = ans.get("contrastive_staging_reliance", {}).get("score", 0.0)
    if c_score > X_ARTICLE_AI_TASTE_THRESHOLDS["max_contrastive_staging_score"]:
        failures.append(
            f"contrastive_staging_reliance score={c_score:.2f} > {X_ARTICLE_AI_TASTE_THRESHOLDS['max_contrastive_staging_score']} "
            "(heavy reliance on 'not X, but Y' / strawman refutation)"
        )

    closer = ans.get("paragraph_closer_style", {}).get("choice", "")
    if closer != X_ARTICLE_AI_TASTE_THRESHOLDS["required_closer_style"]:
        failures.append(
            f"paragraph_closer_style='{closer}' (expected '{X_ARTICLE_AI_TASTE_THRESHOLDS['required_closer_style']}')"
        )

    cadence = ans.get("section_cadence_symmetry", {}).get("choice", "")
    if cadence != X_ARTICLE_AI_TASTE_THRESHOLDS["required_section_cadence"]:
        failures.append(
            f"section_cadence_symmetry='{cadence}' (expected '{X_ARTICLE_AI_TASTE_THRESHOLDS['required_section_cadence']}')"
        )

    m_score = ans.get("dramatic_modifier_inflation", {}).get("score", 0.0)
    if m_score > X_ARTICLE_AI_TASTE_THRESHOLDS["max_dramatic_modifier_score"]:
        failures.append(
            f"dramatic_modifier_inflation score={m_score:.2f} > {X_ARTICLE_AI_TASTE_THRESHOLDS['max_dramatic_modifier_score']}"
        )

    retro = ans.get("retrospective_and_epistemic_authenticity", {}).get("choice", "")
    if retro != X_ARTICLE_AI_TASTE_THRESHOLDS["required_retrospective_style"]:
        failures.append(
            f"retrospective_and_epistemic_authenticity='{retro}' "
            f"(expected '{X_ARTICLE_AI_TASTE_THRESHOLDS['required_retrospective_style']}')"
        )

    overall_noul = ans.get("overall_ai_essay_cadence_risk", {}).get("noul", 0.0)
    if overall_noul > X_ARTICLE_AI_TASTE_THRESHOLDS["max_overall_ai_cadence_prob"]:
        failures.append(
            f"overall_ai_essay_cadence_risk noul={overall_noul:.2f} > {X_ARTICLE_AI_TASTE_THRESHOLDS['max_overall_ai_cadence_prob']}"
        )

    return {
        "status": "FAIL" if failures else "PASS",
        "failures": failures,
        "answers": ans,
        "model": response.get("model"),
        "usage": response.get("usage"),
    }


if __name__ == "__main__":
    import sys

    if len(sys.argv) < 2:
        print("usage: python3 -m studio.zh_slop <file.md> [--json]")
        raise SystemExit(1)
    result = analyze_path(sys.argv[1])
    if "--json" in sys.argv:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"{result['score']}/100 [{result['verdict']}] {result['cjk_chars']} 中文字")
        for s in result["signals"][:4]:
            print(f"  {s['name']:<22} {s['value']:.2f}×{s['weight']:.2f}  {s['note']}")
        for h in result["hard_failures"]:
            print(f"  [硬缺陷] {h}")
