"""
probe.py - YouTube search autocomplete harvester for evergreen 'How to...' problem-solving queries.
"""

import urllib.request
import urllib.parse
import json
import string
import time
from typing import List, Dict, Optional

# 1. 痛点解脱与心理破局种子词 (Pain & Dysfunction Relief)
PAIN_RELIEF_SEEDS = [
    "how to stop",
    "how to break the cycle of",
    "how to stop feeling",
    "how to stop wasting time",
    "how to overcome",
    "how to deal with",
    "how to fix your sleep",
    "how to reset your dopamine",
    "why do i feel"
]

# 2. 认知跃迁与能力进阶种子词 (Cognitive Mastery & High Performance)
OPTIMIZATION_SEEDS = [
    "how to focus better",
    "how to stay disciplined",
    "how to learn faster",
    "how to remember more",
    "how to read faster",
    "how to build self discipline",
    "how to master your mind",
    "how to improve focus",
    "how to make better decisions"
]

DEFAULT_SEEDS = PAIN_RELIEF_SEEDS + OPTIMIZATION_SEEDS

DEFAULT_NEGATIVE_WORDS = [
    # 电子游戏与外挂
    "fortnite", "roblox", "minecraft", "gta", "fifa", "siege", "clash royale", 
    "rocket league", "battlefield", "cod", "valorant", "apex", "pokemon", 
    "free robux", "mod", "cheat", "glitch", "hack", "tournament",
    # 体育竞技（避免动作类混淆）
    "soccer", "basketball", "football", "baseball", "golf", "tennis", "boxing",
    # 娱乐演艺
    "song", "lyrics", "dance", "tiktok", "anime",
    # 手工与玩具
    "slime", "squishy", "paper airplane", "knit", "crochet", "origami", "draw",
    # 纯生理病症与五金维修
    "hair loss", "dog", "puppy", "cat", "car", "engine", "printer", "leak", "sink", "toilet", 
    "zipper", "hole in the wall", "osmo", "camera"
]

try:
    from studio.suggest_egress import suggest_opener
except ImportError:
    from suggest_egress import suggest_opener


def query_youtube_suggest(query: str, timeout: int = 5, retries: int = 3) -> List[str]:
    url = f"https://suggestqueries.google.com/complete/search?client=firefox&ds=yt&q={urllib.parse.quote(query)}"
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"}
    )
    opener = suggest_opener()
    for attempt in range(1, retries + 1):
        try:
            with opener.open(req, timeout=timeout) as response:
                data = json.loads(response.read().decode('utf-8'))
                if len(data) >= 2 and isinstance(data[1], list):
                    return data[1]
                return []
        except urllib.error.HTTPError as e:
            if e.code == 429:
                # Rate limit encountered, back off exponentially
                wait_time = 1.0 * (2 ** (attempt - 1))
                time.sleep(wait_time)
            elif attempt == retries:
                return []
        except Exception:
            if attempt == retries:
                return []
            time.sleep(0.3 * attempt)
    return []

try:
    from studio.ledger import check_query_collision, load_ledger
except ImportError:
    try:
        from ledger import check_query_collision, load_ledger
    except ImportError:
        check_query_collision = lambda q, l: (False, None, "")
        load_ledger = lambda: []

def harvest_keywords(
    seeds: Optional[List[str]] = None,
    negative_words: Optional[List[str]] = None,
    probe_alphabet: bool = True,
    min_words: int = 4,
    delay: float = 0.15,
    exclude_published: bool = True
) -> List[str]:
    suggest_opener()  # 没配隔离出口就在开抓前拒绝
    seeds = seeds or DEFAULT_SEEDS
    negatives = [w.lower() for w in (negative_words or DEFAULT_NEGATIVE_WORDS)]
    results: Dict[str, dict] = {}
    ledger = load_ledger() if exclude_published else []

    print(f"==> Starting YouTube Autocomplete Harvest across {len(seeds)} seeds...")
    for seed in seeds:
        print(f"[*] Harvesting seed: '{seed}'...")
        base_res = query_youtube_suggest(seed)
        for r in base_res:
            results[r] = {"seed": seed, "query": r}

        if probe_alphabet:
            for char in string.ascii_lowercase:
                q = f"{seed} {char}"
                suggestions = query_youtube_suggest(q)
                for s in suggestions:
                    if s not in results:
                        results[s] = {"seed": seed, "query": s}
                time.sleep(delay)

    print(f"[+] Total unique suggestions harvested: {len(results)}")

    filtered: List[str] = []
    collision_count = 0
    for q in results.keys():
        q_lower = q.lower()
        if any(neg in q_lower for neg in negatives):
            continue
        words = q_lower.split()
        if len(words) < min_words:
            continue
        if exclude_published and ledger:
            is_col, _, _ = check_query_collision(q, ledger)
            if is_col:
                collision_count += 1
                continue
        filtered.append(q)

    if exclude_published and collision_count > 0:
        print(f"[!] Blocked {collision_count} queries colliding with already published assets in ledger.")
    print(f"[+] High-intent problem-solving queries retained: {len(filtered)}")
    return sorted(filtered)

