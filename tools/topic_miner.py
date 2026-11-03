#!/usr/bin/env python3
"""
tools/topic_miner.py - Objective Search-Driven Topic Mining Engine.

Harvests real-time autocomplete queries from both Google Search and YouTube,
using wildcard patterns (how to ___ <niche>, why ___ <niche>),
deduplicates against registry/published_ledger.json, and outputs discovery candidates.
Current research uses tools/topic_research.py. This low-level helper is subject
to studio.suggest_egress restrictions; suggestions do not verify research claims.
"""

import argparse
import concurrent.futures
import difflib
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from typing import Dict, List, Optional, Set, Tuple

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from studio.suggest_egress import SuggestEgressError, suggest_opener  # noqa: E402

LEDGER_PATH = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "registry", "published_ledger.json")
)
CHANNELS_DIR = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "registry", "channels")
)

GLOBAL_NEGATIVES = {
    "fortnite", "roblox", "minecraft", "gta", "fifa", "cod", "valorant", "apex",
    "mod", "cheat", "hack", "song", "lyrics", "dance", "tiktok", "anime", "draw",
    "free robux", "quizlet", "reddit", "download", "pdf", "book summary pdf",
    "in hindi", "in tamil", "in telugu", "in urdu", "in spanish", "clean meme",
    "guitar", "piano", "tab", "chords"
}


def load_published_ledger() -> List[Dict]:
    if not os.path.exists(LEDGER_PATH):
        return []
    try:
        with open(LEDGER_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print(f"[!] Warning: Failed to load ledger: {e}", file=sys.stderr, flush=True)
        return []


def is_colliding_with_ledger(query: str, ledger: List[Dict], threshold: float = 0.80) -> Tuple[bool, str]:
    q_clean = query.strip().lower()
    for item in ledger:
        p_query = item.get("primary_query", "").strip().lower()
        if not p_query:
            continue
        if q_clean == p_query:
            return True, f"Exact match with primary: '{p_query}'"
        sim = difflib.SequenceMatcher(None, q_clean, p_query).ratio()
        if sim >= threshold:
            return True, f"Similar ({sim:.2f}) to primary: '{p_query}'"
        for sec in item.get("secondary_queries", []):
            s_clean = sec.strip().lower()
            if q_clean == s_clean or difflib.SequenceMatcher(None, q_clean, s_clean).ratio() >= threshold:
                return True, f"Collides with secondary: '{s_clean}'"
    return False, ""


class SuggestBlockedError(RuntimeError):
    """探测失败率过高（通常是出口 IP 被限流），结果不可信，必须中止。"""


_rate_lock = threading.Lock()
_last_request_at = [0.0]


def _rate_limit(min_interval: float) -> None:
    """全局限速：锁内 sleep，让整体 QPS 收敛到 1/min_interval。"""
    if min_interval <= 0:
        return
    with _rate_lock:
        wait = _last_request_at[0] + min_interval - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        _last_request_at[0] = time.monotonic()


def query_suggest(query: str, engine: str = "yt", timeout: int = 6) -> Tuple[List[str], Optional[str]]:
    """返回 (suggestions, error)。

    error 为 None 表示这次请求真的成功了（哪怕返回零条建议）；否则是失败原因。
    绝不把 403 / 超时静默折叠成"这个词没有建议"——那会产生假阴性并污染选题决策。
    """
    ds = "yt" if engine == "yt" else ""
    url = f"https://suggestqueries.google.com/complete/search?client=firefox&ds={ds}&q={urllib.parse.quote(query)}"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}
    )
    opener = suggest_opener()  # 没配隔离出口时在这里抛出，不能被下面的 except 吞掉
    try:
        with opener.open(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if len(data) >= 2 and isinstance(data[1], list):
                return data[1], None
            return [], None
    except urllib.error.HTTPError as e:
        return [], f"HTTP {e.code}"
    except Exception as e:
        return [], type(e).__name__


def get_channel_keywords(channel_profile: str) -> Tuple[List[str], str]:
    target_file = None
    if os.path.exists(channel_profile):
        target_file = channel_profile
    else:
        for fname in os.listdir(CHANNELS_DIR):
            if fname == channel_profile or fname == f"{channel_profile}.json":
                target_file = os.path.join(CHANNELS_DIR, fname)
                break

    if not target_file or not os.path.exists(target_file):
        raise FileNotFoundError(f"Cannot find channel config for '{channel_profile}' in {CHANNELS_DIR}")

    with open(target_file, "r", encoding="utf-8") as f:
        data = json.load(f)

    keywords = data.get("topic_keywords", [])
    if not keywords:
        positioning = data.get("positioning", "")
        raw_words = [w.strip() for w in re.split(r"[,&|;]+", positioning) if len(w.strip()) > 3]
        keywords = raw_words

    channel_name = data.get("channel_name", channel_profile)
    return keywords, channel_name


def mine_topics(
    niche_keywords: List[str],
    patterns: Optional[List[str]] = None,
    include_google: bool = True,
    include_youtube: bool = True,
    min_word_count: int = 4,
    alphabet_probe: bool = True,
    max_workers: int = 8,
    rate_per_sec: float = 6.0,
    fail_threshold: float = 0.25
) -> List[Dict]:
    if patterns is None:
        patterns = [
            "how to {kw}",
            "how to start {kw}",
            "how to stop {kw}",
            "why is {kw}",
            "why does {kw}",
            "why {kw} doesn't work",
            "why {kw} is a lie",
            "why {kw} fails",
            "the truth about {kw}"
        ]

    suggest_opener()  # 派发前先过出口闸门，别让线程池里每个任务各自报错
    ledger = load_published_ledger()
    raw_results: Dict[str, Dict] = {}

    engines = []
    if include_youtube:
        engines.append("yt")
    if include_google:
        engines.append("web")

    # Generate task queue
    tasks = []
    for kw in niche_keywords:
        kw = kw.strip().lower()
        if not kw:
            continue
        for pat in patterns:
            base_query = pat.replace("{kw}", kw)
            probe_list = [base_query]
            if alphabet_probe:
                for char in ["a", "b", "c", "m", "s", "w"]:
                    probe_list.append(f"{base_query} {char}")

            for q in probe_list:
                for eng in engines:
                    tasks.append((q, eng, kw, pat))

    min_interval = 1.0 / rate_per_sec if rate_per_sec > 0 else 0.0
    eta = len(tasks) * min_interval
    print(
        f"[*] Dispatching {len(tasks)} search probes across {engines} "
        f"with {max_workers} threads, capped at {rate_per_sec:g} req/s (ETA ~{eta / 60:.1f} min)...",
        flush=True,
    )

    failures: Dict[str, int] = defaultdict(int)
    ok_probes = 0

    def worker(task):
        q, eng, kw, pat = task
        _rate_limit(min_interval)
        suggs, err = query_suggest(q, engine=eng)
        return q, eng, kw, pat, suggs, err

    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
        for q, eng, kw, pat, suggs, err in executor.map(worker, tasks):
            if err:
                failures[err] += 1
                continue
            ok_probes += 1
            for s in suggs:
                s_norm = s.strip().lower()
                if s_norm not in raw_results:
                    raw_results[s_norm] = {
                        "query": s_norm,
                        "matched_keyword": kw,
                        "pattern": pat,
                        "engines": {eng},
                        "frequency": 1
                    }
                else:
                    raw_results[s_norm]["engines"].add(eng)
                    raw_results[s_norm]["frequency"] += 1

    failed_probes = sum(failures.values())
    fail_rate = failed_probes / len(tasks) if tasks else 0.0
    print(f"[+] Probe outcome: {ok_probes} ok / {failed_probes} failed ({fail_rate:.1%})", flush=True)
    for reason, n in sorted(failures.items(), key=lambda kv: -kv[1]):
        print(f"    - {reason}: {n}", flush=True)

    if fail_rate > fail_threshold:
        top_reason = max(failures.items(), key=lambda kv: kv[1])[0]
        hint = ""
        if top_reason.startswith("HTTP 4"):
            hint = (
                " HTTP 403/429 一般是出口 IP 被 Google 限流：换出口节点，"
                "或等冷却后用更低的 --rate 重试。"
            )
        raise SuggestBlockedError(
            f"探测失败率 {fail_rate:.1%} 超过阈值 {fail_threshold:.0%}"
            f"（{failed_probes}/{len(tasks)} 次失败，主因 {top_reason}）。"
            f"这批结果存在大量假阴性，已中止，不要拿它做选题决策。" + hint
        )

    print(f"[+] Total raw suggestions harvested: {len(raw_results)}", flush=True)

    # Filtering phase
    candidates = []
    dropped_negatives = 0
    dropped_short = 0
    dropped_collisions = 0

    for query, meta in raw_results.items():
        if any(neg in query for neg in GLOBAL_NEGATIVES):
            dropped_negatives += 1
            continue

        words = query.split()
        if len(words) < min_word_count:
            dropped_short += 1
            continue

        is_col, col_reason = is_colliding_with_ledger(query, ledger)
        if is_col:
            dropped_collisions += 1
            continue

        # Scoring
        score = meta["frequency"] * 8
        if len(meta["engines"]) > 1:
            score += 30  # Dual-platform verified

        for power_word in ["why", "doesn't work", "is a lie", "fails", "secret", "trap", "after", "mistake", "never", "ruining", "waste"]:
            if power_word in query:
                score += 15

        candidates.append({
            "query": query,
            "score": score,
            "keyword": meta["matched_keyword"],
            "engines": list(meta["engines"]),
            "cross_platform": len(meta["engines"]) > 1
        })

    print(f"[+] Filtering results:", flush=True)
    print(f"    - Dropped negatives: {dropped_negatives}", flush=True)
    print(f"    - Dropped too short: {dropped_short}", flush=True)
    print(f"    - Blocked published collisions: {dropped_collisions}", flush=True)
    print(f"    - Clean valid candidates: {len(candidates)}", flush=True)

    candidates.sort(key=lambda x: x["score"], reverse=True)
    return candidates


def main():
    parser = argparse.ArgumentParser(description="Objective Search-Driven Topic Miner for Video Studio.")
    parser.add_argument("--channel", type=str, help="Channel config file or profile name (e.g. channel-a)")
    parser.add_argument("--keywords", type=str, help="Comma-separated custom keywords")
    parser.add_argument("--top", type=int, default=15, help="Number of top topics to output")
    parser.add_argument("--json", action="store_true", help="Output raw JSON")
    parser.add_argument("--workers", type=int, default=8, help="Concurrent probe threads (default: 8)")
    parser.add_argument("--rate", type=float, default=6.0,
                        help="Global probe rate cap in requests/sec (default: 6.0; lower it if you hit 403)")
    parser.add_argument("--fail-threshold", type=float, default=0.25,
                        help="Abort if the share of failed probes exceeds this (default: 0.25)")
    args = parser.parse_args()

    keywords = []
    channel_name = "Custom Search"

    if args.channel:
        try:
            kw_list, ch_name = get_channel_keywords(args.channel)
            keywords.extend(kw_list)
            channel_name = ch_name
        except Exception as e:
            print(f"[!] Error loading channel: {e}", file=sys.stderr)
            sys.exit(1)

    if args.keywords:
        keywords = [k.strip() for k in args.keywords.split(",") if k.strip()]

    if not keywords:
        print("[!] Error: You must specify either --channel or --keywords.", file=sys.stderr)
        sys.exit(1)

    print(f"\n=======================================================")
    print(f"   Objective Topic Miner: {channel_name}")
    print(f"   Target Keywords: {keywords}")
    print(f"=======================================================\n", flush=True)

    try:
        results = mine_topics(
            niche_keywords=keywords,
            max_workers=args.workers,
            rate_per_sec=args.rate,
            fail_threshold=args.fail_threshold,
        )
    except SuggestBlockedError as e:
        print(f"\n[!] ABORTED: {e}", file=sys.stderr, flush=True)
        sys.exit(2)
    except SuggestEgressError as e:
        print(f"\n[!] {e}", file=sys.stderr, flush=True)
        sys.exit(3)

    top_results = results[:args.top]

    if args.json:
        print(json.dumps(top_results, indent=2, ensure_ascii=False))
        return

    print(f"\n=== Top {len(top_results)} Objective Search-Backed Topics ===\n", flush=True)
    for i, res in enumerate(top_results, 1):
        platforms = "+".join(sorted(res["engines"])).upper()
        cross_mark = "🔥 [DUAL-VERIFIED]" if res["cross_platform"] else "   [SINGLE-PLAT]"
        print(f"{i:2d}. {cross_mark} ({platforms}) [Score: {res['score']:2d}]")
        print(f"    Query:   \"{res['query']}\"")
        print(f"    Anchor:  {res['keyword']}")
        print()


if __name__ == "__main__":
    main()
