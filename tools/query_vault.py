#!/usr/bin/env python3
"""
query_vault.py - Query the 4-Archetype Cognitive & Behavioral Corpus Vault.
Supports categories A, B, C, D and injects active anti-patterns from anti_patterns.json.
Provides --format-prompt for zero-friction few-shot grounding during script drafting.
"""

import os
import re
import sys
import json
import argparse

CORPUS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "references", "corpus"))
VAULT_DIR = os.path.join(CORPUS_DIR, "vault")
ANTI_PATTERNS_PATH = os.path.join(CORPUS_DIR, "anti_patterns.json")

CAT_MAP = {
    "A": ("category_a_deshaming.md", "散文去羞耻与存在主义认知 (Existential De-shaming)"),
    "B": ("category_b_habits.md", "物理微习惯与环境阻力 (Clinical Habit Protocols)"),
    "C": ("category_c_neuro.md", "生理脑神经与代谢机制 (Physiological & Neurobiology)"),
    "D": ("category_d_evolution.md", "演化失配与反直觉侦探解密 (Evolutionary Mismatch & Forensic Mystery)"),
}


def load_vault(cat_code: str = None) -> list:
    items = []
    files_to_read = [CAT_MAP[cat_code.upper()][0]] if cat_code and cat_code.upper() in CAT_MAP else [v[0] for v in CAT_MAP.values()]
    
    for fname in files_to_read:
        fpath = os.path.join(VAULT_DIR, fname)
        if not os.path.isfile(fpath):
            continue
        with open(fpath, "r", encoding="utf-8") as f:
            content = f.read()
        
        # Parse blocks
        blocks = re.split(r'\n---\n', content)
        for b in blocks:
            b = b.strip()
            if not b or b.startswith("# Category"):
                continue
            title_m = re.search(r'### \[\d+\] (.*?)\n', b)
            topic_m = re.search(r'- \*\*Topic\*\*: (.*?)\n', b)
            score_m = re.search(r'- \*\*Slop-Guard Score\*\*: `(\d+)/100` \((\d+) words\)', b)
            text_m = re.search(r'> (.*?)$', b, re.DOTALL)
            
            if title_m and text_m:
                items.append({
                    "title": title_m.group(1).strip(),
                    "topic": topic_m.group(1).strip() if topic_m else "",
                    "score": int(score_m.group(1)) if score_m else 80,
                    "word_count": int(score_m.group(2)) if score_m else len(text_m.group(1).split()),
                    "text": text_m.group(1).strip(),
                    "source_file": fname
                })
    return items


def load_anti_patterns() -> list:
    if os.path.isfile(ANTI_PATTERNS_PATH):
        try:
            with open(ANTI_PATTERNS_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data.get("anti_patterns", [])
        except Exception:
            pass
    return []


def format_prompt_block(exemplars: list, archetype_code: str = None) -> str:
    """Format positive exemplars, negative anti-patterns, and 5-question structure card into a prompt block."""
    archetype_title = CAT_MAP.get(archetype_code.upper(), ("", "General Cognitive Essay"))[1] if archetype_code else "Cognitive Video Essay"
    anti_patterns = load_anti_patterns()
    
    out = []
    out.append(f"### [EXEMPLAR GROUNDING: {archetype_title}]")
    out.append("Study the cadence, sentence length variation, and grounded sensory metaphors of these verified masterwork paragraphs:")
    out.append("")
    
    for i, ex in enumerate(exemplars, 1):
        out.append(f"#### Gold Benchmark #{i}: {ex['title']} (Topic: {ex['topic']})")
        out.append(f"> \"{ex['text']}\"")
        out.append("")

    out.append("### [RETENTION ARCHITECTURE: 5-Question Structure Card]")
    out.append("Before drafting each narrative section, ensure it answers these 5 questions:")
    out.append("1. What question is the viewer asking at this exact moment?")
    out.append("2. What new retellable piece of information does this section deliver?")
    out.append("3. What is the factual or experimental source, and what is its operational boundary?")
    out.append("4. Having learned this, what next puzzle naturally emerges?")
    out.append("5. What causal, spatial, or quantitative relationship does the visual frame explain?")
    out.append("> Rule: If deleting a section leaves the argument intact, it is padding. Never loop metaphors without advancing facts.")
    out.append("")

    out.append("### [600-SECOND RETENTION PACING ARC]")
    out.append("- 0:00–0:30: State title obstacle; deliver immediate first-layer takeaway (value even if viewer leaves now).")
    out.append("- 0:30–1:30: First explanation + reveal an unresolved anomaly/contradiction that pulls viewer forward.")
    out.append("- 1:30–3:00: Case study, experiment, or control data (concrete evidence, not duplicate metaphors).")
    out.append("- 3:00–6:00: Step-by-step physiological/behavioral mechanism or competing explanations.")
    out.append("- 6:00–7:30: Test understanding with a fresh counter-intuitive scenario.")
    out.append("- 7:30–9:20: Practical boundaries, edge cases, and misapplications to avoid.")
    out.append("- 9:20–10:00: Revisit opening scenario with complete resolution.")
    out.append("")
        
    if anti_patterns:
        out.append("### [NEGATIVE GROUNDING: Strictly Blacklisted Anti-Patterns]")
        out.append("Do NOT produce any of the following cognitive traps or synthetic AI patterns:")
        for ap in anti_patterns[:5]:
            out.append(f"- **[{ap['category'].upper()}] {ap['title']}**: {ap['rule']}")
            out.append(f"  - ❌ *Violating*: \"{ap['bad_example']}\"")
            out.append(f"  - ✅ *Ground Truth*: \"{ap['clean_alternative']}\"")
        out.append("")
        
    return "\n".join(out)


def main():
    parser = argparse.ArgumentParser(description="Query the 4-Archetype Cognitive & Behavioral Corpus Vault")
    parser.add_argument("-c", "--category", choices=["A", "B", "C", "D", "a", "b", "c", "d"], help="Filter by Category: A (De-shaming), B (Habits), C (Neuro), D (Evolution/Mystery)")
    parser.add_argument("-q", "--query", help="Keyword or semantic search across topic and text")
    parser.add_argument("-n", "--limit", type=int, default=3, help="Max number of exemplars to return (default: 3)")
    parser.add_argument("-j", "--json", action="store_true", help="Output results as JSON")
    parser.add_argument("-s", "--stats", action="store_true", help="Show vault statistics and exit")
    parser.add_argument("--format-prompt", action="store_true", help="Format output as a ready-to-inject Markdown Few-Shot prompt block")
    parser.add_argument("--anti-patterns", action="store_true", help="Display all registered anti-patterns from the knowledge base")
    
    args = parser.parse_args()
    
    if getattr(args, "anti_patterns", False):
        aps = load_anti_patterns()
        print(f"Registered Anti-Patterns ({len(aps)} rules in {ANTI_PATTERNS_PATH}):\n")
        for ap in aps:
            print(f"[{ap['id']}] {ap['title']} ({ap['category']}, Severity: {ap['severity']})")
            print(f"  Rule: {ap['rule']}")
            print(f"  Bad:  \"{ap['bad_example']}\"")
            print(f"  Good: \"{ap['clean_alternative']}\"\n")
        return

    items = load_vault(args.category)
    
    if args.stats:
        print(f"Total items in vault: {len(items)}")
        for k, (fn, desc) in CAT_MAP.items():
            cat_items = load_vault(k)
            print(f"  Category {k} ({desc}): {len(cat_items)} clean exemplars ({fn})")
        return
        
    if args.query:
        q_terms = [t.lower() for t in args.query.split()]
        scored_items = []
        for it in items:
            searchable = (it["title"] + " " + it["topic"] + " " + it["text"]).lower()
            hit_count = sum(1 for t in q_terms if t in searchable)
            if hit_count > 0:
                scored_items.append((hit_count, it))
        scored_items.sort(key=lambda x: (x[0], x[1]["score"]), reverse=True)
        results = [x[1] for x in scored_items[:args.limit]]
    else:
        results = items[:args.limit]
        
    if args.format_prompt:
        print(format_prompt_block(results, args.category))
    elif args.json:
        print(json.dumps(results, indent=2, ensure_ascii=False))
    else:
        print(f"Found {len(results)} matching exemplar(s):\n")
        for i, r in enumerate(results, 1):
            print(f"[{i}] {r['title']} (Topic: {r['topic']}, Score: {r['score']}/100, Words: {r['word_count']})")
            print(f"    Source: {r['source_file']}")
            print(f"    Text: {r['text']}\n")


if __name__ == "__main__":
    main()
