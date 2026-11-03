"""
script_linter.py - Automated quality, syntax, and pacing gate for 8-10 min video essays.
Computes Flesch-Kincaid Grade Level, sentence length distributions, AI vocabulary blacklist,
consecutive sentence starter repetitions, and pacing benchmarks.

Given a manifest (``context``), it also checks the episode against the published
ledger: the narrative type may not repeat the channel's previous episode, and the
first ~30 s may not reuse our own worn openings (studio/editorial.py).
"""

import re
import math
import sys
import os
import json
import time
from typing import Dict, List, Tuple, Any, Optional

try:
    from studio.sentences import split_sentences
    from studio import editorial
except ImportError:  # run as a plain script from studio/
    from sentences import split_sentences
    import editorial

AI_WORD_BLACKLIST = [
    "delve", "delving", "delves", "tapestry", "testament", "stark reminder",
    "paramount", "pivotal", "furthermore", "in conclusion", "beacon",
    "intricate", "nuanced", "moreover", "it is crucial", "it is worth noting",
    "multifaceted", "game-changer", "revolutionize", "poignant", "intertwined",
    "underscore", "showcase", "realm", "foster", "holistic", "transformative"
]

NEGATIVE_PARALLELISM_RE = re.compile(
    r"\b(?:it|this|that)(?:['\u2019]s|\s+is)\s+not\s+(?:about\s+|just\s+)?[^.?!:;]{1,45},\s*(?:it|this|that)(?:['\u2019]s|\s+is)\b"
    r"|\bnot\s+(?:because|just|only|merely|simply)\s+[^.?!:;]{1,45},\s*but\b"
    r"|\bisn['\u2019]t\s+(?:just\s+|about\s+)?[^.?!:;]{1,35},\s*(?:it|this)(?:['\u2019]s|\s+is)\b",
    re.IGNORECASE,
)

UNCONTRACTED_PATTERNS = [
    (r"\b(?:is|are)\s+not\b", "isn't / aren't"),
    (r"\b(?:do|does|did)\s+not\b", "don't / doesn't / didn't"),
    (r"\bcan(?:not|\s+not)\b", "can't"),
    (r"\b(?:could|would|should)\s+not\b", "couldn't / wouldn't / shouldn't"),
    (r"\bwill\s+not\b", "won't"),
    (r"\bit\s+is\b", "it's"),
    (r"\byou\s+are\b", "you're"),
    (r"\bthere\s+is\b", "there's"),
    (r"\bthat\s+is\b", "that's"),
    (r"\bwhat\s+is\b", "what's"),
    (r"\bwe\s+are\b", "we're"),
    (r"\bthey\s+are\b", "they're"),
    (r"\bhere\s+is\b", "here's"),
    (r"\blet\s+us\b", "let's"),
]

SPELLED_NUMERAL_PATTERNS = [
    (r"\bpercent\b", "%"),
    (r"\bpercentage\b", "% / ratio"),
    (r"\b(?:one|two|three|four)\s*-\s*thirds?\b", "1/3, 2/3"),
    (r"\b(?:one|three)\s*-\s*fourths?\b", "1/4, 3/4"),
    (r"\bone\s*-\s*half\b", "half (or 50%)"),
    (r"(?<![\w/])1/2(?![\w/])", "half (or 50%)"),
    (r"\b(?:hundred|thousand|million)\s+dollars\b", "$..."),
]

ACADEMIC_JARGON_PATTERNS = [
    (r"\bcaudate\b", "motivation center / drive circuits"),
    (r"\bputamen\b", "habit hub / reward path"),
    (r"\borbitofrontal\b", "front brain / mental brakes"),
    (r"\bstriat(?:um|al)\b", "reward center"),
    (r"\bmelanopsin\b", "light sensors / wake-up alarm"),
    (r"\bbiphasic\b", "two-stage / segmented"),
    (r"\bpositional\s+goods\b", "status symbols / keeping up appearances"),
    (r"\bexpenditure\s+cascades?\b", "spending pressure / lifestyle creep"),
    (r"\bdynamic\s+inconsistency\b", "spending impulses / future regret"),
    (r"\banhedonia\b", "emotional numbness / joy depletion"),
    (r"\bsub-baseline\b", "deep slump / below zero"),
    (r"\buninhibited\s+amygdala\b", "alarm bell without brakes"),
    (r"\bmelatonin\s+synthesis\b", "natural sleep signals"),
]


def count_syllables(word: str) -> int:
    word = word.lower()
    if len(word) <= 3:
        return 1
    word = re.sub(r'(?:[^laeiouy]|ed|es|e)$', '', word)
    word = re.sub(r'^y', '', word)
    syllables = len(re.findall(r'[aeiouy]{1,2}', word))
    return max(1, syllables)


def context_from_manifest(data: Dict[str, Any]) -> Dict[str, Any]:
    """Channel, narrative type and slug of a manifest, for the cross-episode gates."""
    channel = ((data.get("publish") or {}).get("profile") or "").strip()
    aspect = (data.get("aspect_ratio") or "16:9").strip()
    fmt = (data.get("format") or "").strip() or None
    if not fmt and aspect == "9:16":
        fmt = "short"
    if not fmt and channel:
        try:
            from studio.channel_config import get_channel_format
        except ImportError:
            from channel_config import get_channel_format
        fmt = get_channel_format(channel)
    related_vid = (
        data.get("related_video_id")
        or (data.get("publish") or {}).get("related_video_id")
        or (data.get("seo_metadata") or {}).get("related_video_id")
        or ""
    ).strip()
    parent_slug = (data.get("parent_project_slug") or "").strip()
    slug = data.get("project_slug") or ""
    if not parent_slug and slug.endswith("-short"):
        parent_slug = slug[:-6]
    companion_slug = (data.get("companion_project_slug") or "").strip()
    if not companion_slug and slug and not slug.endswith("-short"):
        companion_slug = f"{slug}-short"
    return {"channel_profile": channel, "format": fmt,
            "aspect_ratio": aspect,
            "related_video_id": related_vid,
            "parent_project_slug": parent_slug,
            "companion_project_slug": companion_slug,
            "narrative_type": (data.get("narrative_type") or "").strip() or None,
            "project_slug": slug or None,
            "clips": data.get("clips", [])}


def _strip_tts_tags(text: str) -> str:
    """Remove inline Gemini 3.8 TTS vocal tags (<short pause>, <breath>, etc.) and |backchannel| markers."""
    t = re.sub(r"<[a-zA-Z][^>]*>", " ", str(text or ""))
    t = re.sub(r"\|[^|]+\|", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def check_per_shot_budgets(clips: List[Dict[str, Any]], target_fmt: str = "standard") -> Tuple[bool, str, List[str]]:
    """
    Deterministic per-shot duration and word-budget gate (NO Jev / LLM needed).
    Enforces physical platform constraints (Google Flow <= 10s video shots)
    and conversational speaking rate budgets (max 18 words per 10s, 15 words per 8s).
    """
    failures: List[str] = []
    warnings: List[str] = []

    for c in clips:
        cid = c.get("id") or c.get("clip") or "?"
        dur = float(c.get("duration_sec") or c.get("duration") or 8.0)
        asset_type = c.get("asset_type") or ("video" if target_fmt in ("standard", "short") else "image")
        vo = _strip_tts_tags(c.get("spoken_en") or c.get("vo_en") or "")
        words = re.findall(r"\b[a-zA-Z0-9\'%-]+\b", vo)
        w_len = len(words)

        if asset_type == "video":
            # 1. Hard platform duration constraint: Flow clips can only be <= 10s
            if dur > 10.05:
                failures.append(f"Shot {cid} duration {dur:.1f}s > Google Flow 10s maximum")

            # 2. Hard word budget ceiling based on physical speech rate (2.2 words/sec absolute ceiling)
            max_words = 18 if dur >= 9.5 else (15 if dur >= 7.5 else (11 if dur >= 5.5 else 8))
            hard_ceiling = int(math.ceil(dur * 2.2))
            if w_len > hard_ceiling:
                failures.append(f"Shot {cid} ({dur:.1f}s, {w_len} words): exceeds hard ceiling {hard_ceiling} words (~{w_len/2.1:.1f}s speech > {dur:.1f}s)")
            elif w_len > max_words:
                warnings.append(f"Shot {cid} ({dur:.1f}s, {w_len} words): exceeds recommended budget {max_words} words")

        # 3. If measured speech_sec exists in metadata (checked for all asset types)
        speech = c.get("speech_sec")
        if speech is not None and float(speech) > dur:
            failures.append(f"Shot {cid}: speech {float(speech):.2f}s > duration {dur:.1f}s")

    passed = len(failures) == 0
    if failures:
        val_str = f"FAILED: {len(failures)} shot(s) violated ({failures[0]})"
    elif warnings:
        val_str = f"WARNING: {len(warnings)} shot(s) high word count ({warnings[0]})"
    else:
        val_str = f"PASSED ({len(clips)} shots checked)"

    return passed, val_str, failures


def check_tts_vocal_tags(raw_text: str, clips: List[Dict[str, Any]], target_fmt: str = "standard") -> Tuple[bool, str, List[str]]:
    """
    Enforces strict Gemini 3.8 Flash TTS inline vocal tag discipline:
    1. Blacklist all audible paralinguistic tags (<sigh>, <breath>, <laugh>, <chuckle>, <gasp>,
       <throat-clearing>, <tsk>, <whispers>, <long pause>, |backchannel|, etc.) that pollute
       Whisper DTW word onset timestamps and create theatrical AI acting.
    2. Whitelist ONLY `<short pause>`, and ONLY in `spoken_en` (never in display `vo_en`).
    3. Placement rule: `<short pause>` may ONLY appear between two complete sentences
       immediately after `.`, `?`, or `!` (never at shot start/end, never mid-clause or after `,`).
    4. Shot word budget: any video shot containing `<short pause>` must have <= 12 words
       so the ~0.6s pause never pushes the shot past Google Flow's 10s ceiling.
    5. Episode quota: max 2 `<short pause>` in a Short (or max 1 per 4 shots in long-form).
    """
    violations: List[str] = []
    short_pause_count = 0

    if clips:
        for c in clips:
            cid = c.get("id") or c.get("clip") or "?"
            vo_en = str(c.get("vo_en") or "").strip()
            spoken_en = str(c.get("spoken_en") or "").strip()
            asset_type = c.get("asset_type") or ("video" if target_fmt in ("standard", "short") else "image")

            if re.search(r"<[a-zA-Z][^>]*>|\|[^|]+\|", vo_en):
                violations.append(f"Shot {cid}: display field vo_en must not contain TTS tags (put <short pause> in spoken_en only)")

            check_str = spoken_en or vo_en
            pipes = re.findall(r"\|[^|]+\|", check_str)
            if pipes:
                violations.append(f"Shot {cid}: banned backchannel tag '{pipes[0]}' (pollutes Whisper alignment)")

            tags = re.findall(r"<([a-zA-Z][^>]*)>", check_str)
            for t in tags:
                t_norm = t.strip().lower()
                if t_norm != "short pause":
                    violations.append(
                        f"Shot {cid}: banned TTS tag '<{t}>' (only '<short pause>' is allowed; "
                        f"use channel style + punctuation instead of audible tags)"
                    )
                else:
                    short_pause_count += 1

            if "<short pause>" in check_str.lower():
                if re.match(r"^\s*<short pause>", check_str, flags=re.IGNORECASE):
                    violations.append(f"Shot {cid}: '<short pause>' is forbidden at shot start (0.4s head delay already exists)")
                if re.search(r"<short pause>\s*$", check_str, flags=re.IGNORECASE):
                    violations.append(f"Shot {cid}: '<short pause>' is forbidden at shot end (1.2s tail padding already exists)")
                # Every <short pause> must immediately follow sentence-ending punctuation (. ? !)
                for m in re.finditer(r"<short pause>", check_str, flags=re.IGNORECASE):
                    prefix = check_str[:m.start()].rstrip()
                    suffix = check_str[m.end():].lstrip()
                    if not prefix or not re.search(r"[.?!][\"'”’)\]]*$", prefix) or not suffix:
                        violations.append(
                            f"Shot {cid}: '<short pause>' must only appear after sentence-ending '.', '?', or '!' "
                            f"(never mid-clause or after a comma, which breaks 0.25s subtitle cards)"
                        )
                        break
                clean_words = re.findall(r"\b[a-zA-Z0-9\'%-]+\b", _strip_tts_tags(check_str))
                if asset_type == "video" and len(clean_words) > 12:
                    violations.append(
                        f"Shot {cid}: has '<short pause>' with {len(clean_words)} words (max 12 words allowed when using <short pause>)"
                    )
    else:
        for m in re.finditer(r"<([a-zA-Z][^>]*)>", raw_text):
            t_norm = m.group(1).strip().lower()
            if t_norm != "short pause":
                violations.append(f"Banned TTS tag '<{m.group(1)}>' (only '<short pause>' after '.'/'?' is allowed)")
            else:
                short_pause_count += 1
                prefix = raw_text[:m.start()].rstrip()
                if not prefix or not re.search(r"[.?!][\"'”’)\]]*$", prefix):
                    violations.append("'<short pause>' must immediately follow '.', '?', or '!'")

    max_allowed = 2 if target_fmt == "short" else max(2, len(clips) // 4 if clips else 4)
    if short_pause_count > max_allowed:
        violations.append(
            f"Too many '<short pause>' tags ({short_pause_count}x > max {max_allowed}x for {target_fmt}); "
            f"rely on punctuation ('.', ',') and short punchy sentences for natural prosody"
        )

    passed = len(violations) == 0
    val_str = f"Clean ({short_pause_count}x <short pause>)" if passed else f"FAILED: {violations[0]}"
    return passed, val_str, violations


def episode_gates(text: str, context: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Cross-episode gates against registry/published_ledger.json (all four channels)."""
    ledger = editorial.load_ledger()
    slug = context.get("project_slug")
    parent_slug = context.get("parent_project_slug")
    companion_slug = context.get("companion_project_slug")
    related_vid = context.get("related_video_id")
    exclude_slugs = {s for s in (slug, parent_slug, companion_slug) if s}
    if exclude_slugs or related_vid:
        ledger = [
            e for e in ledger
            if e.get("project_slug") not in exclude_slugs
            and e.get("parent_project_slug") not in exclude_slugs
            and (not related_vid or e.get("youtube_video_id") != related_vid)
        ]
    verdict = editorial.rotation_verdict(context["channel_profile"], context.get("narrative_type"),
                                         ledger, exclude_slug=slug)
    prev = "、".join(editorial.narrative_label(t) for t in verdict["previous"]) or "无"
    fails, warns = editorial.check_opening(text, ledger, exclude_slug=slug)
    menu = "/".join(editorial.NARRATIVE_TYPES)
    return {
        "narrative_rotation": {
            "val": f"{editorial.narrative_label(context.get('narrative_type'))}；本频道最近两期：{prev}"
                   + (f"；{'；'.join(verdict['reasons'])}" if verdict["reasons"] else ""),
            "target": f"manifest 顶层 narrative_type ∈ {menu}，且不同于本频道上一期",
            "passed": verdict["level"] != "FAIL",
        },
        "opening_blacklist": {
            "val": fails if fails else "None",
            "target": "前 30 秒不用 not lazy / not broken / not slow 这类用旧的开场",
            "passed": not fails,
        },
        "opening_repeats": {
            "val": (["警告，不拦截：" + "、".join(warns)] if warns else "None"),
            "target": "前 30 秒少用已在 2 期以上开场出现过的短语",
            "passed": True,
        },
    }


def typesafe_cognitive_gates(text: str) -> Dict[str, Dict[str, Any]]:
    """
    Layer 2 Cognitive Quality Gate: Evaluates spoken script using TypeSafe Jev System One.
    Checks audience comprehension grade (US 6-8), auditory load risk, metaphor grounding, and tone.
    Falls back gracefully to an informational skip if TypeSafe is unavailable or times out.
    """
    try:
        from studio.typesafe import get_client
        from studio.criteria_specs import VIDEO_SCRIPT_PROBES, VIDEO_SCRIPT_THRESHOLDS
    except ImportError:
        try:
            from typesafe import get_client
            from criteria_specs import VIDEO_SCRIPT_PROBES, VIDEO_SCRIPT_THRESHOLDS
        except ImportError:
            return {}

    client = get_client()
    if not client.is_available():
        return {}

    # Single-body batch evaluation via Jev
    eval_res = client.evaluate(
        state={"raw_script": text},
        questions=VIDEO_SCRIPT_PROBES
    )
    if not eval_res or "answers" not in eval_res:
        return {
            "typesafe_cognitive_eval": {
                "val": "SKIPPED (network timeout / fallback)",
                "target": "Jev System One (middle school accessible)",
                "passed": True
            }
        }

    answers = eval_res.get("answers", {})
    gates: Dict[str, Dict[str, Any]] = {}

    # 1. Comprehension Grade Level
    grade_ans = answers.get("comprehension_grade_level")
    if grade_ans and "probabilities" in grade_ans:
        ms_prob = grade_ans["probabilities"].get("middle_school_grade_6_to_8", 0.0)
        top_choice = grade_ans.get("choice", "")
        top_prob = grade_ans["probabilities"].get(top_choice, 0.0)
        passed = (top_choice == "middle_school_grade_6_to_8" or ms_prob >= 0.50)
        gates["typesafe_grade_level"] = {
            "val": (f"{top_choice} ({top_prob * 100:.1f}%; "
                    f"middle_school={ms_prob * 100:.1f}%)"),
            "target": "middle_school_grade_6_to_8 (US Grades 6-8)",
            "passed": passed
        }

    # 2. Auditory Cognitive Load Risk
    load_ans = answers.get("auditory_cognitive_load_risk")
    if load_ans and "noul" in load_ans:
        load_prob = load_ans["noul"]
        passed = load_prob <= VIDEO_SCRIPT_THRESHOLDS["max_auditory_load_prob"]
        gates["typesafe_auditory_load"] = {
            "val": f"{load_prob * 100:.1f}% risk",
            "target": f"<= {VIDEO_SCRIPT_THRESHOLDS['max_auditory_load_prob'] * 100:.1f}%",
            "passed": passed
        }

    # 3. Metaphor Grounding
    metaphor_ans = answers.get("metaphor_grounding_quality")
    if metaphor_ans and "choice" in metaphor_ans:
        choice = metaphor_ans["choice"]
        passed = (choice == VIDEO_SCRIPT_THRESHOLDS["required_metaphor_type"])
        gates["typesafe_metaphors"] = {
            "val": choice,
            "target": VIDEO_SCRIPT_THRESHOLDS["required_metaphor_type"],
            "passed": passed
        }

    # 4. Conversational Tone
    tone_ans = answers.get("conversational_tone")
    if tone_ans and "choice" in tone_ans:
        choice = tone_ans["choice"]
        passed = (choice == VIDEO_SCRIPT_THRESHOLDS["required_tone"])
        gates["typesafe_tone"] = {
            "val": choice,
            "target": VIDEO_SCRIPT_THRESHOLDS["required_tone"],
            "passed": passed
        }

    # 5. Ending Protocol Closure
    ending_ans = answers.get("ending_protocol_closure")
    if ending_ans and "choice" in ending_ans:
        choice = ending_ans["choice"]
        req_end = VIDEO_SCRIPT_THRESHOLDS.get("required_ending_closure", "concrete_protocol_closure")
        passed = (choice == req_end)
        gates["typesafe_ending_closure"] = {
            "val": choice,
            "target": req_end,
            "passed": passed
        }

    # 6. Readability Production Standard Pass
    readability_ans = answers.get("flesch_kincaid_readability_pass")
    if readability_ans and "noul" in readability_ans:
        pass_prob = readability_ans["noul"]
        passed = pass_prob >= VIDEO_SCRIPT_THRESHOLDS["min_readability_pass_prob"]
        gates["typesafe_readability"] = {
            "val": f"{pass_prob * 100:.1f}% confidence",
            "target": f">= {VIDEO_SCRIPT_THRESHOLDS['min_readability_pass_prob'] * 100:.1f}%",
            "passed": passed
        }

    return gates


def analyze_script(text: str, preset: str = "auto", target_wpm: int = 140,
                   context: Optional[Dict[str, Any]] = None,
                   check_typesafe: bool = True) -> Dict[str, Any]:
    raw_text = str(text or "")
    text = _strip_tts_tags(raw_text)
    words = re.findall(r'\b[a-zA-Z0-9\'%-]+\b', text)
    # "Dr. Susan" is one sentence, "forward. 2,000 years" is two (studio/sentences.py)
    sentences_raw = [s.strip() for s in split_sentences(text) if s.strip()]
    
    sentences = []
    sentence_lengths = []
    starters = []
    for s in sentences_raw:
        s_words = re.findall(r'\b[a-zA-Z0-9\'-]+\b', s)
        if s_words:
            sentences.append(s)
            sentence_lengths.append(len(s_words))
            starters.append(s_words[0].lower())
            
    total_words = len(words)
    total_sentences = len(sentences)
    
    if total_words == 0 or total_sentences == 0:
        return {"pass": False, "error": "Empty text"}
        
    total_syllables = sum(count_syllables(w) for w in words)
    
    # 1. Flesch-Kincaid Grade Level & Flesch Reading Ease (FRE)
    asl = total_words / total_sentences
    asw = total_syllables / total_words
    fkgl = 0.39 * asl + 11.8 * asw - 15.59
    fre = 206.835 - (1.015 * asl) - (84.6 * asw)

    complex_words = [w for w in words if count_syllables(w) >= 3]
    complex_ratio = len(complex_words) / total_words
    
    # 2. Sentence Length Variance & Coefficient of Variation (CV)
    mean_len = sum(sentence_lengths) / total_sentences
    variance = sum((l - mean_len) ** 2 for l in sentence_lengths) / total_sentences
    std_dev = math.sqrt(variance)
    cv = std_dev / mean_len if mean_len > 0 else 0.0
    
    short_sentences = sum(1 for l in sentence_lengths if l < 8)
    short_ratio = short_sentences / total_sentences
    
    long_sentences = sum(1 for l in sentence_lengths if l > 20)
    long_ratio = long_sentences / total_sentences
    
    # 3. Pacing & Estimated Duration
    est_duration_seconds = (total_words / target_wpm) * 60
    dur_min = int(est_duration_seconds // 60)
    dur_sec = int(est_duration_seconds % 60)
    
    # 4. AI Blacklist Check (including optional plural/3rd-person -s)
    text_lower = text.lower()
    ai_hits = []
    for bad in AI_WORD_BLACKLIST:
        matches = re.findall(r'\b' + re.escape(bad) + r's?\b', text_lower)
        if matches:
            ai_hits.append(f"{bad} ({len(matches)}x)")
            
    # 5. Consecutive Same Starters Check (max allowed is 2, >= 3 triggers mechanical fatigue failure)
    consecutive_starters = []
    curr_word = None
    curr_count = 0
    for w in starters:
        if w == curr_word:
            curr_count += 1
        else:
            if curr_count >= 3:
                consecutive_starters.append(f"{curr_word} ({curr_count}x in a row)")
            curr_word = w
            curr_count = 1
    if curr_count >= 3:
        consecutive_starters.append(f"{curr_word} ({curr_count}x in a row)")
            
    # 6. Uncontracted Spoken Forms Check (Mandatory Conversational Contractions)
    uncontracted_hits = []
    for pat, suggestion in UNCONTRACTED_PATTERNS:
        matches = re.findall(pat, text_lower)
        if matches:
            uncontracted_hits.append(f"'{matches[0]}' -> use '{suggestion}' ({len(matches)}x)")

    # 7. Spelled Numerals & Percentages Check (SSOT Symbol Gate)
    spelled_numeral_hits = []
    for pat, suggestion in SPELLED_NUMERAL_PATTERNS:
        matches = re.findall(pat, text_lower)
        if matches:
            spelled_numeral_hits.append(f"'{matches[0]}' -> use '{suggestion}' ({len(matches)}x)")

    # 8. Academic Jargon Overload Check
    jargon_hits = []
    for pat, suggestion in ACADEMIC_JARGON_PATTERNS:
        matches = re.findall(pat, text_lower)
        if matches:
            jargon_hits.append(f"'{matches[0]}' -> use '{suggestion}' ({len(matches)}x)")

    # 9. Spoken Punctuation Gate (Zero Em-Dashes & Zero Non-Time/Non-Ratio Colons)
    punct_hits = []
    clips_list = (context or {}).get("clips") or []
    dash_matches = re.findall(r"—|–|--", text)
    if dash_matches:
        punct_hits.append(f"dash '{dash_matches[0]}' -> use period '.' or comma ',' ({len(dash_matches)}x)")
    if clips_list:
        colon_clips = []
        for c in clips_list:
            cid = c.get("id") or c.get("clip") or "?"
            vo = (c.get("spoken_en") or c.get("vo_en") or "").strip()
            cm = re.findall(r"(?:\b\w+|[^\s\d]):(?!\d)|(?<!\d):\S+", vo)
            if cm:
                colon_clips.append(f"Clip {cid} ('{cm[0]}')")
        if colon_clips:
            punct_hits.append(f"colon in {', '.join(colon_clips)} -> split with '.'")
    else:
        colon_matches = re.findall(r"(?:\b\w+|[^\s\d]):(?!\d)|(?<!\d):\S+", text)
        if colon_matches:
            punct_hits.append(f"colon '{colon_matches[0]}' -> split into separate sentence with '.' ({len(colon_matches)}x)")

    # 10. Negative Parallelism Gate ("It's not X, it's Y" / "not because X, but because Y" <= 1)
    neg_parallel_hits = [m.group(0).strip() for m in NEGATIVE_PARALLELISM_RE.finditer(text)]

    # Auto detect preset: the channel's format when a manifest told us, else by length
    if preset == "auto":
        fmt = (context or {}).get("format")
        if fmt in editorial.FORMAT_SPECS:
            target_fmt = fmt
        elif (context or {}).get("aspect_ratio") == "9:16" or total_words <= 150:
            target_fmt = "short"
        else:
            is_long = total_words >= 600
            target_fmt = "long" if is_long else "standard"
    else:
        target_fmt = preset.lower() if preset.lower() in editorial.FORMAT_SPECS else ("long" if preset.lower() == "long" else "standard")

    # Word gates come from the measured effective speaking rate (studio/editorial.py)
    lo, hi = editorial.word_gate(target_fmt)
    word_target = f"{lo:,} - {hi:,} words"
    word_passed = lo <= total_words <= hi

    # Gates
    gates = {
        "fre_reading_ease": {
            "val": round(fre, 2),
            "target": ">= 65.0 (recommended: 68.0 - 75.0)",
            "passed": fre >= 65.0
        },
        "fkgl_grade_level": {
            "val": round(fkgl, 2),
            "target": "3.8 - 7.5",
            "passed": 3.8 <= fkgl <= 7.5
        },
        "complex_words_ratio": {
            "val": f"{round(complex_ratio * 100, 1)}%",
            "target": "<= 12.0%",
            "passed": complex_ratio <= 0.12
        },
        "academic_jargon_hits": {
            "val": jargon_hits if jargon_hits else "None",
            "target": "0 hits",
            "passed": len(jargon_hits) == 0
        },
        "uncontracted_forms": {
            "val": uncontracted_hits if uncontracted_hits else "None",
            "target": "0 uncontracted forms (100% conversational)",
            "passed": len(uncontracted_hits) == 0
        },
        "spelled_symbols_gate": {
            "val": spelled_numeral_hits if spelled_numeral_hits else "None",
            "target": "0 spelled symbols (100% %, $, fractions; use 'half' not '1/2')",
            "passed": len(spelled_numeral_hits) == 0
        },
        "spoken_punctuation": {
            "val": punct_hits if punct_hits else "None",
            "target": "0 em-dashes or non-time colons (split with '.')",
            "passed": len(punct_hits) == 0
        },
        "sentence_length_cv": {
            "val": round(cv, 2),
            "target": ">= 0.40 (mix 4-6 word punchy sentences with 14-18 word sentences)",
            "passed": cv >= 0.40
        },
        "negative_parallelism": {
            "val": f"{len(neg_parallel_hits)}x" + (f" ({neg_parallel_hits[0][:40]}...)" if neg_parallel_hits else ""),
            "target": "<= 1 occurrence of 'It's not X, it's Y' / 'not X, but Y'",
            "passed": len(neg_parallel_hits) <= 1
        },
        "ai_blacklist_hits": {
            "val": ai_hits if ai_hits else "None",
            "target": "0 hits",
            "passed": len(ai_hits) == 0
        },
        "consecutive_starters": {
            "val": consecutive_starters if consecutive_starters else "None",
            "target": "0 occurrences >= 3x",
            "passed": len(consecutive_starters) == 0
        },
        "word_count_gate": {
            "val": total_words,
            "target": word_target,
            "passed": word_passed
        }
    }

    if target_fmt == "long":
        opening_words = words[:75]
        opening_text = " ".join(opening_words).lower()
        has_hook = any(kw in opening_text for kw in [
            "why", "how", "when", "stop", "fail", "trap", "struggle", "freeze",
            "stuck", "dilemma", "paradox", "problem", "notice", "wonder", "can't",
            "couldn't", "ever", "feel", "try", "spent", "spend", "bought", "buy"
        ]) or "?" in text[:500]
        gates["retention_opening_hook"] = {
            "val": "Concrete dilemma / question posed" if has_hook else "Vague / delayed hook",
            "target": "First 30s (75 words) delivers immediate title dilemma / obstacle",
            "passed": has_hook
        }

    if context and context.get("channel_profile"):
        gates.update(episode_gates(text, context))

    per_shot_failures: List[str] = []
    if context and context.get("clips"):
        passed_b, val_b, per_shot_failures = check_per_shot_budgets(context["clips"], target_fmt)
        gates["per_shot_budget"] = {
            "val": val_b,
            "target": "Video shots <= 10s, <= 18 words (10s) / 15 words (8s)",
            "passed": passed_b
        }

    passed_tags, val_tags, tag_violations = check_tts_vocal_tags(
        raw_text, (context or {}).get("clips") or [], target_fmt
    )
    gates["tts_vocal_tags"] = {
        "val": val_tags,
        "target": "0 audible tags; <short pause> only after '.'/'?'/ '!' in spoken_en (<=12w shot)",
        "passed": passed_tags
    }

    if check_typesafe:
        ts_gates = typesafe_cognitive_gates(text)
        if ts_gates:
            gates.update(ts_gates)

    all_passed = all(g["passed"] for g in gates.values())

    return {
        "pass": all_passed,
        "metrics": {
            "total_words": total_words,
            "total_sentences": total_sentences,
            "est_duration": f"{dur_min}m {dur_sec:02d}s (@ {target_wpm} WPM)",
            "fre": round(fre, 2),
            "fkgl": round(fkgl, 2),
            "complex_ratio": f"{round(complex_ratio * 100, 1)}%",
            "asl": round(asl, 1),
            "asw": round(asw, 2),
            "std_dev": round(std_dev, 2),
            "cv": round(cv, 2),
            "short_ratio": f"{round(short_ratio * 100, 1)}%",
            "long_ratio": f"{round(long_ratio * 100, 1)}%"
        },
        "gates": gates,
        "details": {
            "uncontracted_hits": uncontracted_hits,
            "spelled_numeral_hits": spelled_numeral_hits,
            "punctuation_hits": punct_hits,
            "negative_parallelism_hits": neg_parallel_hits,
            "ai_hits": ai_hits,
            "jargon_hits": jargon_hits,
            "per_shot_failures": per_shot_failures
        }
    }


def harvest_anti_patterns(report: Dict[str, Any], text: str) -> List[Dict[str, Any]]:
    """Extract actionable anti-patterns from failing gates / Jev findings and register them."""
    import time
    new_patterns = []
    details = report.get("details", {})
    ai_hits = details.get("ai_hits", [])
    if ai_hits:
        sentences = split_sentences(text)
        for item in ai_hits[:2]:
            w = item.split()[0] if isinstance(item, str) else str(item)
            for s in sentences:
                if re.search(r'\b' + re.escape(w) + r'\b', s, re.IGNORECASE):
                    new_patterns.append({
                        "id": f"AP-HARVEST-{int(time.time())}-{len(new_patterns)+1}",
                        "category": "ai_vocabulary",
                        "title": f"Banned Synthetic Term '{w}'",
                        "rule": f"Never use the AI marker word '{w}' in conversational scripts.",
                        "bad_example": s.strip(),
                        "clean_alternative": f"[Rewritten without '{w}']",
                        "severity": "high",
                        "detected_by": "script_linter"
                    })
                    break

    jargon_hits = details.get("jargon_hits", [])
    if jargon_hits:
        sentences = split_sentences(text)
        for item in jargon_hits[:2]:
            m = re.match(r"'([^']+)' -> use '([^']+)'", str(item))
            term, repl = (m.group(1), m.group(2)) if m else (str(item), "tactile metaphor")
            for s in sentences:
                if re.search(r'\b' + re.escape(term) + r'\b', s, re.IGNORECASE):
                    new_patterns.append({
                        "id": f"AP-HARVEST-{int(time.time())}-{len(new_patterns)+1}",
                        "category": "academic_abstraction",
                        "title": f"Unanchored Term '{term}'",
                        "rule": f"Replace technical jargon '{term}' with tactile metaphor '{repl}'.",
                        "bad_example": s.strip(),
                        "clean_alternative": s.replace(term, repl).strip(),
                        "severity": "medium",
                        "detected_by": "script_linter"
                    })
                    break

    gates = report.get("gates", {})
    if "auditory_load" in gates and not gates["auditory_load"]["passed"]:
        sentences = split_sentences(text)
        long_ones = [s for s in sentences if len(s.split()) > 22]
        if long_ones:
            new_patterns.append({
                "id": f"AP-HARVEST-{int(time.time())}-{len(new_patterns)+1}",
                "category": "auditory_overload",
                "title": "High Spoken Cognitive Load / Run-on Syntax",
                "rule": "Keep conversational sentences under 20 words to prevent listener overload.",
                "bad_example": long_ones[0].strip(),
                "clean_alternative": "Split into two punchy sentences with active verbs.",
                "severity": "high",
                "detected_by": "typesafe_jev"
            })

    if new_patterns:
        repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        anti_path = os.path.join(repo_root, "references", "corpus", "anti_patterns.json")
        if os.path.isfile(anti_path):
            try:
                with open(anti_path, "r", encoding="utf-8") as f:
                    db = json.load(f)
                existing_rules = {ap["bad_example"] for ap in db.get("anti_patterns", [])}
                added_count = 0
                for np in new_patterns:
                    if np["bad_example"] not in existing_rules:
                        db.setdefault("anti_patterns", []).append(np)
                        existing_rules.add(np["bad_example"])
                        added_count += 1
                if added_count > 0:
                    db["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                    with open(anti_path, "w", encoding="utf-8") as f:
                        json.dump(db, f, indent=2, ensure_ascii=False)
                    print(f"[+] Harvested {added_count} new anti-pattern(s) into {anti_path}")
            except Exception as e:
                print(f"[!] Warning: Failed to write to anti_patterns.json: {e}")

    return new_patterns


if __name__ == "__main__":
    if len(sys.argv) < 2 or sys.argv[1] in ("-h", "--help"):
        print("Usage: python3 -m studio.script_linter <path_to_script_or_manifest> [--preset standard|long] [--skip-typesafe] [--harvest-feedback]")
        sys.exit(0 if len(sys.argv) >= 2 and sys.argv[1] in ("-h", "--help") else 1)

    path = sys.argv[1]
    preset = "auto"
    if "--preset" in sys.argv:
        idx = sys.argv.index("--preset")
        if idx + 1 < len(sys.argv):
            preset = sys.argv[idx + 1]

    skip_typesafe = "--skip-typesafe" in sys.argv
    do_harvest = "--harvest-feedback" in sys.argv

    if not os.path.exists(path):
        print(f"Error: Path not found: {path}")
        sys.exit(1)

    if os.path.isdir(path):
        manifest_candidate = os.path.join(path, "manifest.json")
        if os.path.isfile(manifest_candidate):
            path = manifest_candidate

    context = None
    if path.endswith(".json"):
        import json
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        clips = data.get("clips", [])
        text = "\n".join(c.get("spoken_en") or c.get("vo_en") or "" for c in clips)
        context = context_from_manifest(data)
    else:
        with open(path, "r", encoding="utf-8") as f:
            text = f.read()
        md_clips = []
        for block in re.split(r'(?=^###\s+Clip\s+\d+)', text, flags=re.MULTILINE | re.IGNORECASE):
            m_head = re.match(r'^###\s+Clip\s+(\d+)\s*(?:\((?:(\d+(?:\.\d+)?)\s*s)?\))?', block, flags=re.IGNORECASE)
            if not m_head:
                continue
            cid = int(m_head.group(1))
            dur_str = m_head.group(2)
            if not dur_str:
                m_dur = re.search(r'\*\*Time/Duration\*\*:\s*[^\n\r]*?\((\d+(?:\.\d+)?)\s*s\)', block, flags=re.IGNORECASE)
                dur_str = m_dur.group(1) if m_dur else "8"
            m_vo = re.search(
                r'[\*\-]\s*\*\*(?:VO\s*\((?:EN|English)\)|English|英文口播\s*\(VO\s*EN\))\*\*:\s*([^\n\r]+)',
                block,
                flags=re.IGNORECASE
            )
            if m_vo:
                md_clips.append({"id": cid, "duration_sec": float(dur_str), "vo_en": m_vo.group(1).strip(), "asset_type": "video"})
        if md_clips:
            text = " ".join(c["vo_en"] for c in md_clips)
            context = {"clips": md_clips, "format": preset if preset != "auto" else None}

    report = analyze_script(text, preset=preset, context=context, check_typesafe=not skip_typesafe)
    print(f"\n================ SCRIPT QUALITY CI REPORT ================")
    print(f"Overall Status: {'[PASS] 🟢' if report['pass'] else '[FAIL] 🔴'}")
    print(f"Estimated Duration: {report['metrics']['est_duration']}")
    print(f"Total Words: {report['metrics']['total_words']} | Sentences: {report['metrics']['total_sentences']}")
    print(f"----------------------------------------------------------")
    for name, g in report['gates'].items():
        mark = "✓" if g['passed'] else "✗"
        print(f"[{mark}] {name:<24}: {str(g['val']):<20} (Target: {g['target']})")
    print(f"==========================================================\n")

    if report.get("details", {}).get("per_shot_failures"):
        print("--- PER-SHOT BUDGET VIOLATIONS ---")
        for f in report["details"]["per_shot_failures"]:
            print(f"  [✗] {f}")
        print("----------------------------------\n")

    if do_harvest and not report['pass']:
        harvest_anti_patterns(report, text)

    if not report['pass']:
        sys.exit(1)

