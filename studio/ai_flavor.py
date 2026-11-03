"""ai_flavor.py - topic-agnostic AI-flavor questionnaire, answered question by question by TypeSafe Jev.

    python3 -m studio.ai_flavor projects/<profile>/<slug>/script_en.txt --genre narration
    python3 -m studio.ai_flavor article_en.md --genre article --json
    python3 -m studio.ai_flavor script_en.txt --dry-run      # print the Jev payload, no API call

The questions live in studio/criteria_specs.py so the model that wrote a text cannot tune them:
AI_FLAVOR_PROBES are whole-text judgments (opening, ending, voice ...), AI_FLAVOR_CANDIDATE_CHECKS
are one atomic check per regex candidate (is this pair a real "X isn't Y. It's Z." reframe? is
this number sourced?). Jev reads English only (Rule 0) and cannot count (Rule 1), so this module
finds the candidates, lets Jev confirm or reject each one, counts the confirmed ones itself and
turns everything into a 0-100 index with the weights in AI_FLAVOR_SCORING (Rule 4).

Chinese text is refused: translate it to English upstream first, as studio/zh_slop.py does for
its Jev layer. The index is a style estimate, not evidence of authorship.
"""

from __future__ import annotations

import argparse
import copy
import json
import re
import statistics
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional

from studio.criteria_specs import AI_FLAVOR_CANDIDATE_CHECKS, AI_FLAVOR_PROBES, AI_FLAVOR_SCORING
from studio.sentences import split_sentences
from studio.typesafe import TypeSafeClient

WORD = re.compile(r"[A-Za-z]+(?:'[A-Za-z]+)?")
CJK = re.compile(r"[一-鿿]")
NEGATION = re.compile(r"\b(?:isn't|aren't|wasn't|weren't|don't|doesn't|didn't|can't|won't|not|never)\b", re.I)
RESTATEMENT = re.compile(r"^(?:It|It's|They|They're|You|You're|That|That's|This|Your|The|Instead|Rather|But)\b")
NOT_BUT = re.compile(
    r"\bnot (?:just |only |merely |simply )?[a-z ,']{1,40}\bbut\b"
    r"|\b(?:it|this|that)(?:'s| is) not (?:about )?[a-z ']{1,40}[,;] (?:it|this|that)(?:'s| is)\b"
    r"|\bisn't (?:just |about )?[a-z ']{1,30}[,;] (?:it|this)(?:'s| is)\b",
    re.I,
)
SUPERLATIVE = re.compile(
    r"\b(?:single most|most|sharpest|strongest|biggest|highest|deepest|fastest|greatest|largest|best|worst|ultimate)\b"
    r"|\b(?:ever|known in|in history|on earth|in the world|of all time|changes everything|revolutionary|game-changer)\b",
    re.I,
)
TRAILING = re.compile(
    r",\s+(?:highlighting|underscoring|emphasizing|showcasing|reflecting|illustrating|demonstrating|signaling|"
    r"signalling|revealing|ensuring|fostering|contributing|paving|making|creating|leaving|adding|allowing|"
    r"enabling|marking|reinforcing|serving)\b|[,—-]\s*a reminder (?:that|of)\b",
    re.I,
)
TRIAD = re.compile(r"\b[a-z]+(?: [a-z]+){0,2}, [a-z]+(?: [a-z]+){0,2},? (?:and|or) [a-z]+(?: [a-z]+){0,2}", re.I)
SECOND_PERSON = re.compile(r"\b(?:you|your|you're|yourself|you've|you'll|you'd)\b", re.I)
DIGIT = re.compile(r"\d")
INITIALS_END = re.compile(r"\b(?:[A-Z]\.){2,}$")

# Words the literature and corpora show models overuse (Kobak 2025, Liang 2024, Reinhart 2025,
# Wikipedia "Signs of AI writing"; HAP-E keyness 2026-09-26). Used only to find candidates.
LLM_WORDS = re.compile(
    r"\b(?:delv(?:e|es|ed|ing)|tapestry|testament|intricate|intricacies|meticulous(?:ly)?|commendable|"
    r"underscor(?:e|es|ed|ing)|showcas(?:e|es|ed|ing)|pivotal|realm|noteworthy|garner(?:s|ed|ing)?|"
    r"multifaceted|nuanced|foster(?:s|ed|ing)?|invaluable|unwavering|camaraderie|palpable|interplay|"
    r"resonat(?:e|es|ed|ing)|embark(?:s|ed|ing)?|bustling|vibrant|nestled|beacon|seamless(?:ly)?|holistic|"
    r"transformative|paramount|groundbreaking|ever-evolving|elevat(?:e|es|ed|ing)|captivat(?:e|es|ed|ing)|"
    r"indelible|kaleidoscope|labyrinth(?:ine)?|symphony|solace|amidst|bolster(?:s|ed|ing)?|"
    r"streamlin(?:e|es|ed|ing)|boasts|enduring|align(?:s)? with|unspoken|unyielding)\b",
    re.I,
)
STOP = set(
    "the a an of to and in on for with at by from is are was were be been it its this that these those your you "
    "they them their our we i he she his her as or but so if then than into over under about not no just can "
    "will would could should do does did has have had more most very".split()
)

# Human baselines measured on 2026-09-26 (see the AI-flavor scale page).
REFERENCE: Dict[str, Dict[str, Any]] = {
    "narration": {"source": "135 human-written SciShow Psych scripts (2017-2022), 280-word windows",
                  "second_person_per_1k": 16.8, "sentence_length_cv": 0.41},
    "article": {"source": "HAP-E human blog posts (1,526 texts, 500-word chunks)",
                "second_person_per_1k": 6.1, "sentence_length_cv": 0.58},
}
GENRE_TEXT = {"narration": "narration script written to be read aloud over a video", "article": "written article for readers"}

MAX_FULL_WORDS = 2500
MAX_SENTENCES = 90
CANDIDATE_CAPS = {"reframe": 10, "superlative": 8, "number": 12, "trailing": 8, "triad": 8, "llm_word": 8, "repeat": 6}


def _sentences(text: str) -> List[str]:
    out: List[str] = []
    for para in re.split(r"\n\s*\n|\n", text):
        para = " ".join(para.split())
        if not para:
            continue
        for s in (x.strip() for x in split_sentences(para)):
            # studio/sentences.py ends a sentence at "B.F." before a capital; rejoin "B.F. Skinner"
            if s and out and INITIALS_END.search(out[-1]) and s[:1].isupper():
                out[-1] = f"{out[-1]} {s}"
            elif s:
                out.append(s)
    return out


def _repeated_phrases(words: List[str]) -> Dict[str, int]:
    toks = [w.lower() for w in words]
    grams: Counter = Counter()
    for n in (2, 3):
        for i in range(len(toks) - n + 1):
            g = toks[i:i + n]
            if g[0] in STOP or g[-1] in STOP:
                continue
            grams[" ".join(g)] += 1
    rep = {g: c for g, c in grams.items() if c >= 3}
    # keep the longest phrase when a bigram only repeats inside a repeated trigram
    return {g: c for g, c in rep.items() if not any(g != h and g in h and rep[h] == c for h in rep)}


def find_candidates(text: str, sents: List[str], words: List[str]) -> Dict[str, List[str]]:
    """Regex pre-filter. Each candidate is later confirmed or rejected by Jev."""
    reframe = []
    for a, b in zip(sents, sents[1:]):
        if len(WORD.findall(a)) <= 12 and NEGATION.search(a) and not NEGATION.search(b) and RESTATEMENT.search(b):
            reframe.append(f"{a} {b}")
    reframe += [s for s in sents if NOT_BUT.search(s)]
    llm_word, seen = [], set()
    for s in sents:
        for m in LLM_WORDS.finditer(s):
            w = m.group(0).lower()
            if w not in seen:
                seen.add(w)
                llm_word.append(f"WORD: {m.group(0)} | SENTENCE: {s}")
    repeat = []
    for phrase, count in sorted(_repeated_phrases(words).items(), key=lambda kv: -kv[1]):
        hits = [s for s in sents if phrase in s.lower()][:3]
        repeat.append(f"PHRASE: '{phrase}' x{count} | SENTENCES: " + " / ".join(hits))
    found = {
        "reframe": reframe,
        "superlative": [s for s in sents if SUPERLATIVE.search(s)],
        "number": [s for s in sents if DIGIT.search(s)],
        "trailing": [s for s in sents if TRAILING.search(s)],
        "triad": [m.group(0) for m in TRIAD.finditer(text)],
        "llm_word": llm_word,
        "repeat": repeat,
    }
    return {k: v[:CANDIDATE_CAPS[k]] for k, v in found.items()}


def build_state(text: str, genre: str = "article") -> Dict[str, Any]:
    """Distill an English text into the Jev state: text, pre-computed metrics, reference and candidates."""
    if CJK.search(text):
        raise ValueError("Jev only reads English (Rule 0). Translate the text to English first.")
    text = text.replace("‘", "'").replace("’", "'").replace("“", '"').replace("”", '"')
    sents = _sentences(text)
    words = WORD.findall(text)
    n = len(words)
    if n < 120:
        raise ValueError(f"Only {n} words; the questionnaire needs at least 120 to be meaningful.")
    lens = [x for x in (len(WORD.findall(s)) for s in sents) if x > 0]
    cv = statistics.pstdev(lens) / statistics.mean(lens) if len(lens) >= 3 else None
    cands = find_candidates(text, sents, words)
    ref = REFERENCE[genre]
    return {
        "context": {"genre": GENRE_TEXT[genre], "truncated": n > MAX_FULL_WORDS},
        "text": {
            "full": text if n <= MAX_FULL_WORDS else " ".join(words[:MAX_FULL_WORDS]),
            "sentences": sents[:MAX_SENTENCES],
            "first_sentences": sents[:2],
            "last_sentences": sents[-2:],
        },
        "metrics": {
            "word_count": n,
            "sentence_count": len(sents),
            "sentence_length_words": lens[:MAX_SENTENCES],
            "sentence_length_cv": round(cv, 2) if cv is not None else None,
            "second_person_per_1k": round(len(SECOND_PERSON.findall(text)) * 1000.0 / n, 1),
        },
        "reference": {"source": ref["source"], "second_person_per_1k": ref["second_person_per_1k"],
                      "sentence_length_cv": ref["sentence_length_cv"]},
        "candidates": {f"{src}_{i}": c for src, lst in cands.items() for i, c in enumerate(lst)},
    }


def build_questions(state: Dict[str, Any]) -> Dict[str, Any]:
    """Whole-text probes plus one atomic check per candidate found in the state."""
    questions = copy.deepcopy(AI_FLAVOR_PROBES)
    for check, spec in AI_FLAVOR_CANDIDATE_CHECKS.items():
        for key in state["candidates"]:
            if key.rsplit("_", 1)[0] != spec["source"]:
                continue
            questions[f"{check}__{key}"] = {
                "type": spec["type"],
                "instructions": {"question": spec["question"].format(key=key),
                                 "inspect": f"`candidates.{key}` and `text.full`", "focus": spec["focus"]},
                "criteria": copy.deepcopy(spec["criteria"]),
            }
    return questions


def _weight(rule: Dict[str, Any], genre: str) -> float:
    return float(rule.get("weight_by_genre", {}).get(genre, rule["weight"]))


def _choice_value(ans: Dict[str, Any], values: Dict[str, Optional[float]]) -> Optional[float]:
    probs = ans.get("probabilities") or {}
    mass = sum(p for k, p in probs.items() if values.get(k) is not None)
    if mass < 0.5:  # mostly "unclear" or "not applicable"
        return None
    return sum(p * values[k] for k, p in probs.items() if values.get(k) is not None) / mass


def _score_value(ans: Dict[str, Any], levels: int) -> Optional[float]:
    probs = ans.get("probabilities")
    if isinstance(probs, dict) and probs:
        exp = sum(float(k) * float(p) for k, p in probs.items()) / max(sum(float(p) for p in probs.values()), 1e-9)
        return exp / (levels - 1)
    return None if ans.get("score") is None else float(ans["score"]) / (levels - 1)


def score_answers(answers: Dict[str, Any], state: Dict[str, Any], genre: str = "article") -> Dict[str, Any]:
    """Weighted AI-flavor index (0-100); per-question values run from 0 (human-like) to 1 (AI-like)."""
    words = state["metrics"]["word_count"]
    items: Dict[str, Any] = {}
    candidates: Dict[str, List[Dict[str, Any]]] = {}
    for qid, rule in AI_FLAVOR_SCORING.items():
        if qid in AI_FLAVOR_CANDIDATE_CHECKS:
            spec = AI_FLAVOR_CANDIDATE_CHECKS[qid]
            rows = []
            for key, text in state["candidates"].items():
                if key.rsplit("_", 1)[0] != spec["source"]:
                    continue
                ans = answers.get(f"{qid}__{key}") or {}
                if spec["type"] == "noul":
                    p = ans.get("noul")
                    rows.append({"text": text, "verdict": None if p is None else p >= 0.5, "p": p})
                else:
                    rows.append({"text": text, "verdict": ans.get("choice"), "p": ans.get("confidence")})
            candidates[qid] = rows
            if qid == "stat_grounding":
                measured = [r for r in rows if r["verdict"] in ("grounded_statistic", "ungrounded_statistic")]
                bad = sum(1 for r in measured if r["verdict"] == "ungrounded_statistic")
                value = bad / len(measured) if measured else None
                answer = f"{bad}/{len(measured)} 个效果数字无出处" if measured else "没有效果类数字"
            else:
                confirmed = sum(1 for r in rows if r["verdict"])
                rate = confirmed * 1000.0 / words
                value = min(1.0, rate / rule["saturation_per_1k"])
                answer = f"确认 {confirmed}/{len(rows)} 条（每千词 {rate:.1f}）"
            items[qid] = {"type": "candidates", "answer": answer, "confidence": None,
                          "value": None if value is None else round(value, 3), "weight": _weight(rule, genre)}
            continue
        ans = answers.get(qid) or {}
        qtype = AI_FLAVOR_PROBES[qid]["type"]
        if qtype == "choice":
            value, label = _choice_value(ans, rule["values"]), ans.get("choice")
        elif qtype == "score":
            levels = len(AI_FLAVOR_PROBES[qid]["criteria"])
            value = _score_value(ans, levels)
            label = None if value is None else f"第 {value * (levels - 1):.2f} 档（0–{levels - 1}）"
        else:
            value = ans.get("noul")
            label = None if value is None else f"是的概率 {value:.2f}"
        items[qid] = {"type": qtype, "answer": label, "confidence": ans.get("confidence"),
                      "value": None if value is None else round(float(value), 3), "weight": _weight(rule, genre)}
    num = sum(it["weight"] * it["value"] for it in items.values() if it["value"] is not None and it["weight"] > 0)
    den = sum(it["weight"] for it in items.values() if it["value"] is not None and it["weight"] > 0)
    fact = items.get("stat_grounding", {})
    return {"index": round(num / den * 100, 1) if den else None, "items": items, "candidates": candidates,
            "holistic_default_llm_prose": items.get("overall_default_llm_prose", {}).get("value"),
            "fact_risk": {"answer": fact.get("answer"), "value": fact.get("value")}}


def run(text: str, genre: str = "article", timeout: float = 30.0) -> Dict[str, Any]:
    state = build_state(text, genre)
    questions = build_questions(state)
    client = TypeSafeClient(timeout=timeout)
    if not client.is_available():
        raise RuntimeError("TypeSafe API key not found (env TYPESAFE_API_KEY or credentials/typesafe.json).")
    resp = client.evaluate(state=state, questions=questions)
    if not resp or "answers" not in resp:
        raise RuntimeError("Jev returned no answers (network error or timeout).")
    return {"model": resp.get("model"), "usage": resp.get("usage"), "metrics": state["metrics"],
            "question_count": len(questions), "raw_answers": resp["answers"], **score_answers(resp["answers"], state, genre)}


LABELS_ZH = {
    "opening_move": "开头方式",
    "closing_move": "结尾方式",
    "hedged_non_commitment": "端水、不下结论",
    "moralizing_reminders": "插入提醒和说教",
    "assistant_residue": "聊天助手残留",
    "stock_phrasing": "套话和现成意象",
    "detail_specificity": "细节具体还是泛泛",
    "authorial_voice": "有没有个人口吻",
    "tell_after_show": "替读者点明感受或意义",
    "beat_uniformity": "节拍套模板",
    "rhythm_variation": "句子节奏有没有变化",
    "reader_address_saturation": "“你”用得过多",
    "overall_default_llm_prose": "整体像不像模型默认文风（不计分）",
    "contrast_reframe": "“不是X，而是Y”式改口",
    "significance_inflation": "无依据的拔高和最高级",
    "stat_grounding": "效果类数字有没有出处",
    "trailing_commentary": "句尾挂评价",
    "reflexive_triads": "凑三连",
    "llm_vocabulary": "模型偏爱词（装饰性用法）",
    "phrase_recycling": "同一说法反复用",
}


def format_report(result: Dict[str, Any]) -> str:
    lines = [f"AI 味指数：{result['index']} / 100（0 = 像人写，100 = 像模型默认输出；只评文风，不鉴定作者）",
             f"整体印象（不计分）：{result['holistic_default_llm_prose']}",
             f"事实风险（不计分）：{result['fact_risk']['answer']}",
             f"共 {result['question_count']} 道题，一次调用 Jev（{result['model']}）", ""]
    for qid, it in result["items"].items():
        if qid in ("overall_default_llm_prose", "stat_grounding"):
            continue
        val = "不适用" if it["value"] is None else f"{it['value']:.2f}"
        conf = "" if it["confidence"] is None else f"，置信度 {it['confidence']:.2f}"
        w = "不计分" if it["weight"] == 0 else f"权重 {it['weight']}"
        lines.append(f"- {LABELS_ZH[qid]}：{it['answer']}{conf} → AI 味 {val}（{w}）")
    for qid, rows in result["candidates"].items():
        if not rows:
            continue
        lines += ["", f"{LABELS_ZH[qid]}，逐条判定："]
        for r in rows:
            mark = {True: "是", False: "否", None: "?"}.get(r["verdict"], r["verdict"])
            p = "" if r["p"] is None else f" ({r['p']:.2f})"
            lines.append(f"  [{mark}{p}] {r['text']}")
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Topic-agnostic AI-flavor questionnaire answered by TypeSafe Jev.")
    ap.add_argument("path", help="English text file, or '-' for stdin")
    ap.add_argument("--genre", choices=sorted(REFERENCE), default="article")
    ap.add_argument("--json", action="store_true", help="print the full result as JSON")
    ap.add_argument("--dry-run", action="store_true", help="print the Jev payload and stop")
    ap.add_argument("--timeout", type=float, default=30.0)
    args = ap.parse_args(argv)
    text = sys.stdin.read() if args.path == "-" else Path(args.path).read_text(encoding="utf-8")
    try:
        if args.dry_run:
            state = build_state(text, args.genre)
            print(json.dumps({"state": state, "questions": build_questions(state)}, ensure_ascii=False, indent=2))
            return 0
        result = run(text, args.genre, args.timeout)
    except (ValueError, RuntimeError) as e:
        sys.stderr.write(f"[ai-flavor] {e}\n")
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else format_report(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
