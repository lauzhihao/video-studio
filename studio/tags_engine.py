"""
tags_engine.py - Four-Layer Tags Pyramid Expansion Engine for YouTube SEO.

Transforms sparse keywords (often only 100-200 chars) into a structured 420~480
character tag portfolio without generic clickbait fluff (e.g. 'tips', 'viral', 'tutorial').

Architecture:
  Layer 1: Exact Primary Search Query & Core Noun Phrase (guarantees Title-Tag Triple Match);
  Layer 2: Synonyms & Lexical Action Variants (e.g. stop -> avoid/prevent/overcome);
  Layer 3: Cognitive / Neuroscience Academic Mechanism Entities;
  Layer 4: Problem-Action Long-Tail Intent & Secondary Search Queries;
  Layer 5: Typo / Punctuation-normalized Variants (YouTube's official inverted index use case).

Hard Budget: Capped strictly at <= 495 characters (YouTube absolute limit is 500).
"""

from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Optional, Set

YT_TAGS_BUDGET_MAX = 500
TARGET_BUDGET_MIN = 400
TARGET_BUDGET_MAX = 475

_STRIP_PUNCT_RE = re.compile(r"[,:!?;\"'(){}\[\]]")
_SPACE_NORM_RE = re.compile(r"\s+")


def calculate_tags_budget(tags: Iterable[str]) -> int:
    """YouTube measures character budget as the comma-separated string length,

    quoting multi-word tags (e.g. 5 multi-word tags with 87 letters + 10 quote chars + 4 commas = 101/500).
    """
    clean = [t.strip() for t in tags if t and t.strip()]
    if not clean:
        return 0
    quoted = [f'"{t}"' if " " in t else t for t in clean]
    return sum(len(t) for t in quoted) + (len(quoted) - 1)



def _clean_tag(tag: str) -> str:
    """Normalize whitespace and strip harmful punctuation from a tag."""
    t = _STRIP_PUNCT_RE.sub("", tag or "").strip().lower()
    t = _SPACE_NORM_RE.sub(" ", t)
    return t


def _extract_noun_from_how_to(query: str) -> List[str]:
    """Extract semantic nouns and variants from common how-to / why patterns.

    e.g. 'how to stop lifestyle inflation' -> ['lifestyle inflation', 'how to avoid lifestyle inflation', 'preventing lifestyle inflation']
    """
    q = _clean_tag(query)
    variants: List[str] = []

    m_stop = re.search(r"\bhow to (?:stop|quit|break)\s+(.+)", q)
    if m_stop:
        target = m_stop.group(1).strip()
        variants.extend([
            target,
            f"how to avoid {target}",
            f"how to prevent {target}",
            f"preventing {target}",
            f"avoiding {target}",
            f"how to overcome {target}",
        ])

    m_build = re.search(r"\bhow to (?:build|develop|create|start)\s+(.+)", q)
    if m_build:
        target = m_build.group(1).strip()
        variants.extend([
            target,
            f"building {target}",
            f"how to maintain {target}",
            f"how to improve {target}",
        ])

    m_increase = re.search(r"\bhow to (?:increase|boost|raise|improve)\s+(.+)", q)
    if m_increase:
        target = m_increase.group(1).strip()
        variants.extend([
            target,
            f"increasing {target}",
            f"how to boost {target}",
            f"how to optimize {target}",
        ])

    m_stay = re.search(r"\bhow to (?:stay|remain|keep)\s+(.+)", q)
    if m_stay:
        target = m_stay.group(1).strip()
        variants.extend([
            target,
            f"staying {target}",
            f"how to maintain {target}",
        ])

    m_overcome = re.search(r"\bhow to (?:overcome|beat|cure|fix|handle)\s+(.+)", q)
    if m_overcome:
        target = m_overcome.group(1).strip()
        variants.extend([
            target,
            f"how to stop {target}",
            f"how to manage {target}",
            f"overcoming {target}",
        ])

    m_why = re.search(r"\bwhy (?:do|does|is|are)\s+(.+)", q)
    if m_why:
        target = m_why.group(1).strip()
        variants.extend([
            target,
            f"the science behind {target}",
            f"why {target}",
            f"how {target} works",
        ])

    return variants



def _parse_mechanism_tokens(mechanism: str) -> List[str]:
    """Extract clean entity concepts from academic mechanism strings.

    e.g. 'The 20-Second Rule (Shawn Achor, The Happiness Advantage)'
    -> ['20 second rule', 'shawn achor', 'the happiness advantage']
    """
    if not mechanism:
        return []

    # Strip citations like '(2009)' or '(Leroy 2009)'
    clean = re.sub(r"\([^\)]*\d{4}[^\)]*\)", "", mechanism)
    parts = re.split(r"[,;:\(\)]+", clean)
    results: List[str] = []
    for p in parts:
        t = _clean_tag(p)
        # Drop meaningless short noise, book metadata words, or multi-clause long sentences
        if 4 <= len(t) <= 35 and len(t.split()) <= 5 and not re.search(r"\b(?:et al|journal|vol|pp|isbn)\b", t):
            results.append(t)
            if "-" in t:
                results.append(t.replace("-", " "))
    return results


def build_tag_pyramid(
    primary_query: str,
    secondary_queries: Optional[List[str]] = None,
    scientific_mechanism: Optional[str] = None,
    existing_keywords: Optional[List[str]] = None,
    cluster: Optional[str] = None,
    max_chars: int = TARGET_BUDGET_MAX,
) -> List[str]:
    """Construct a high-density 420~480 character tag portfolio using the 4-layer pyramid.

    Zero generic fluff. Guarantees primary_query is tag[0] for 100% Triple Match.
    """
    seen: Set[str] = set()
    selected_tags: List[str] = []
    current_chars = 0

    def try_add(tag_candidate: str) -> bool:
        nonlocal current_chars
        clean = _clean_tag(tag_candidate)
        if not clean or len(clean) < 3 or len(clean) > 60 or len(clean.split()) > 8:
            return False
        if clean in seen:
            return False

        quoted_len = (len(clean) + 2) if " " in clean else len(clean)
        cost = quoted_len + (1 if selected_tags else 0)
        if current_chars + cost > max_chars:
            return False

        seen.add(clean)
        selected_tags.append(clean)
        current_chars += cost
        return True

    # -------------------------------------------------------------
    # Layer 1: Exact Primary Query & Direct Topic Noun (Mandatory)
    # -------------------------------------------------------------
    norm_primary = _clean_tag(primary_query or "")
    if norm_primary:
        try_add(norm_primary)

    topic_variants = _extract_noun_from_how_to(norm_primary)
    if topic_variants:
        try_add(topic_variants[0])  # primary noun phrase

    # -------------------------------------------------------------
    # Layer 2: Secondary Search Queries (Direct user intent from research)
    # -------------------------------------------------------------
    for sec in secondary_queries or []:
        clean_sec = _clean_tag(sec)
        try_add(clean_sec)
        for sub_var in _extract_noun_from_how_to(clean_sec):
            try_add(sub_var)

    # -------------------------------------------------------------
    # Layer 3: Scientific Mechanism & Academic Concepts
    # -------------------------------------------------------------
    mech_tokens = _parse_mechanism_tokens(scientific_mechanism or "")
    for m in mech_tokens:
        try_add(m)

    # -------------------------------------------------------------
    # Layer 4: Existing Curated Keywords & Topic Cluster
    # -------------------------------------------------------------
    for kw in existing_keywords or []:
        try_add(kw)

    if cluster:
        clean_cluster = _clean_tag(cluster.replace("_", " "))
        try_add(clean_cluster)

    # -------------------------------------------------------------
    # Layer 5: Semantic Action & Linguistic Variations
    # -------------------------------------------------------------
    for v in topic_variants[1:]:
        try_add(v)

    # Hyphen variations for existing tags (e.g. '20-second rule' -> '20 second rule')
    for t in list(selected_tags):
        if "-" in t:
            try_add(t.replace("-", " "))

    return selected_tags
