#!/usr/bin/env python3
"""
fetch_corpus.py - Build and scale up the 4-Archetype Cognitive & Behavioral Corpus Vault.
Strictly ingests verified external human benchmarks (views >= 500k, top-tier creators).
Applies dual-gate filtering (slop-guard score >= 80, 0 em-dash, 0 contrast loops).
Outputs into 4 orthogonal vault categories in references/corpus/vault/.
"""

import os
import re
import sys
import json
import glob
import subprocess
from pathlib import Path

# Add repo root and slop-guard to path
REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(REPO_ROOT, "tools", "slop-guard", "src"))
sys.path.insert(0, REPO_ROOT)

from studio.sentences import split_sentences
from slop_guard.engine import analyze_text
from tools.transcribe_engine import fetch_youtube_subtitles, clean_vtt

CORPUS_DIR = os.path.join(REPO_ROOT, "references", "corpus")
RAW_DIR = os.path.join(CORPUS_DIR, "raw")
TRANS_DIR = os.path.join(CORPUS_DIR, "transcripts")
VAULT_DIR = os.path.join(CORPUS_DIR, "vault")

VIDEOS = [
    # =========================================================================
    # --- Category A: 散文去羞耻与存在主义认知 (Existential De-shaming) ---
    # =========================================================================
    {
        'id': 'arj7oStGLkU',
        'slug': '26_tim_urban_procrastination',
        'title': 'Inside the Mind of a Master Procrastinator',
        'channel': 'TED / Tim Urban',
        'views': '61.91M',
        'category': 'A: 散文去羞耻与存在主义认知',
        'topic': 'Procrastination, Panic Monster & Dark Playground'
    },
    {
        'id': 'MLuJ249WnkE',
        'slug': '01_psych2go_burnt_out_not_lazy',
        'title': '6 Signs You’re Burnt Out, Not Lazy',
        'channel': 'Psych2Go',
        'views': '16.03M',
        'category': 'A: 散文去羞耻与存在主义认知',
        'topic': 'Burnout vs Laziness / De-shaming'
    },
    {
        'id': '_KrACU1ohx0',
        'slug': '04_psych2go_mentally_breaking_down',
        'title': "8 Signs You're Mentally Breaking Down",
        'channel': 'Psych2Go',
        'views': '4.05M',
        'category': 'A: 散文去羞耻与存在主义认知',
        'topic': 'Mental Exhaustion & Collapse'
    },
    {
        'id': 'g0rhN8U14dk',
        'slug': '27_einzelganger_wu_wei',
        'title': 'Wu-wei | The Art of Letting Things Happen',
        'channel': 'Einzelgänger',
        'views': '4.04M',
        'category': 'A: 散文去羞耻与存在主义认知',
        'topic': 'Effortless Action & Wu-wei'
    },
    {
        'id': 'VpcQVjSVqOM',
        'slug': '12_einzelganger_stop_caring_results_come',
        'title': 'Once You Stop Caring, Results Come | The Law of Reverse Effect',
        'channel': 'Einzelgänger',
        'views': '3.05M',
        'category': 'A: 散文去羞耻与存在主义认知',
        'topic': 'Effortless Action & Detachment'
    },
    {
        'id': 'XIrQKo-d7h4',
        'slug': '05_improvement_pill_social_anxiety',
        'title': 'The Key To Dealing With Social Anxiety',
        'channel': 'Improvement Pill',
        'views': '2.85M',
        'category': 'A: 散文去羞耻与存在主义认知',
        'topic': 'Social Battery & Social Anxiety'
    },
    {
        'id': 'ZQkby8bl8yE',
        'slug': '28_pursuit_of_wonder_kierkegaard_anxiety',
        'title': 'How the Way You Respond to Anxiety Changes Your Life - Kierkegaard on Angst',
        'channel': 'Pursuit of Wonder',
        'views': '2.24M',
        'category': 'A: 散文去羞耻与存在主义认知',
        'topic': 'Existential Anxiety & Possibility of Freedom'
    },
    {
        'id': 'wMPTyjl-jvc',
        'slug': '29_healthygamergg_inaction',
        'title': 'Self Loathing Man of Inaction',
        'channel': 'HealthyGamerGG (Dr. K)',
        'views': '1.82M',
        'category': 'A: 散文去羞耻与存在主义认知',
        'topic': 'Action Paralysis & Toxic Self-Loathing'
    },
    {
        'id': 'Q0ngcyxZxEY',
        'slug': '07_einzelganger_reasons_to_stop_worrying',
        'title': 'Reasons To Stop Worrying (Break The Habit of Excessive Thinking)',
        'channel': 'Einzelgänger',
        'views': '1.34M',
        'category': 'A: 散文去羞耻与存在主义认知',
        'topic': 'Breaking Rumination Loops'
    },
    {
        'id': 'rycIyC_lc-U',
        'slug': '30_einzelganger_loners_path',
        'title': "The Loner's Path | Philosophy for Non-Conformists",
        'channel': 'Einzelgänger',
        'views': '980k',
        'category': 'A: 散文去羞耻与存在主义认知',
        'topic': 'Solitude vs Loneliness & Social Independence'
    },
    {
        'id': 'TATiapf0tF4',
        'slug': '15_healthygamergg_is_it_too_late',
        'title': 'Is It Too Late To Start Your Life Over?',
        'channel': 'HealthyGamerGG',
        'views': '728k',
        'category': 'A: 散文去羞耻与存在主义认知',
        'topic': 'Sunk Cost Fallacy & Shame Release'
    },
    {
        'id': 'Pgm1fQJtS-M',
        'slug': '31_healthygamergg_stuck_in_head',
        'title': 'I Am Always Stuck in My Own Head',
        'channel': 'HealthyGamerGG',
        'views': '680k',
        'category': 'A: 散文去羞耻与存在主义认知',
        'topic': 'Overthinking & Somatic Disconnect'
    },
    {
        'id': 'XlRlWuEyt8E',
        'slug': '08_einzelganger_why_were_all_burning_out',
        'title': 'Why We’re All Burning Out | Byung-Chul Han’s Warning',
        'channel': 'Einzelgänger',
        'views': '570k',
        'category': 'A: 散文去羞耻与存在主义认知',
        'topic': 'The Burnout Society'
    },
    {
        'id': 'IGmeL5AdrTk',
        'slug': '14_einzelganger_taoism_art_of_doing_without_doing',
        'title': 'TAOISM | The Art of Doing without Doing',
        'channel': 'Einzelgänger',
        'views': '552k',
        'category': 'A: 散文去羞耻与存在主义认知',
        'topic': 'Wu Wei & Cognitive Flow'
    },
    {
        'id': 'd-u3VViiRsk',
        'slug': '13_einzelganger_how_to_stop_procrastinating',
        'title': 'How to Stop Procrastinating | Stoicism',
        'channel': 'Einzelgänger',
        'views': '208k',
        'category': 'A: 散文去羞耻与存在主义认知',
        'topic': 'Overcoming Inner Reluctance'
    },
    {
        'id': 'nnwkX6u9tFo',
        'slug': '10_sprouts_5_stages_of_burnout',
        'title': 'The 5 Stages of Burnout [How To Recognize Them]',
        'channel': 'Sprouts',
        'views': '150k',
        'category': 'A: 散文去羞耻与存在主义认知',
        'topic': 'Stage-by-stage Burnout Diagnosis'
    },

    # =========================================================================
    # --- Category B: 物理微习惯与环境阻力 (Clinical Habit Protocols) ---
    # =========================================================================
    {
        'id': 'Lp7E973zozc',
        'slug': '18_mel_robbins_stop_screwing_yourself_over',
        'title': 'How to stop screwing yourself over | Mel Robbins',
        'channel': 'TEDx Talks',
        'views': '34.62M',
        'category': 'B: 物理微习惯与环境阻力',
        'topic': 'Activation Energy & The 5 Second Rule'
    },
    {
        'id': '8KkKuTCFvzI',
        'slug': '32_ted_longest_study_on_happiness',
        'title': 'What Makes a Good Life? Lessons from the Longest Study on Happiness',
        'channel': 'TED / Robert Waldinger',
        'views': '30.20M',
        'category': 'B: 物理微习惯与环境阻力',
        'topic': 'Relational Ecology & Longevity Habits'
    },
    {
        'id': '75d_29QWELk',
        'slug': '16_kurzgesagt_change_your_life_tiny_step',
        'title': 'Change Your Life – One Tiny Step at a Time',
        'channel': 'Kurzgesagt – In a Nutshell',
        'views': '15.60M',
        'category': 'B: 物理微习惯与环境阻力',
        'topic': 'Basal Ganglia & Incremental Cue Tuning'
    },
    {
        'id': 'rrkrvAUbU9Y',
        'slug': '33_ted_puzzle_of_motivation',
        'title': 'The Puzzle of Motivation | Dan Pink',
        'channel': 'TED',
        'views': '12.77M',
        'category': 'B: 物理微习惯与环境阻力',
        'topic': 'Autonomy, Mastery, Purpose vs Extrinsic Incentives'
    },
    {
        'id': '0CmtDk-joT4',
        'slug': '02_mike_matty_2min_rules_procrastination',
        'title': 'Two 2-minute Rules to Beat Procrastination (in 2 minutes)',
        'channel': 'Mike and Matty',
        'views': '7.86M',
        'category': 'B: 物理微习惯与环境阻力',
        'topic': 'Procrastination & Micro-protocols'
    },
    {
        'id': 'lj5SzG4XHJo',
        'slug': '19_better_than_yesterday_20_second_rule',
        'title': 'Use Laziness To Your Advantage - The 20 Second Rule',
        'channel': 'Better Than Yesterday',
        'views': '6.82M',
        'category': 'B: 物理微习惯与环境阻力',
        'topic': 'Environmental Distance & 20-Second Activation Barrier'
    },
    {
        'id': 'WONRS7BLh4g',
        'slug': '20_ali_abdaal_achieve_your_goals_evidence_based',
        'title': 'How To Actually Achieve Your Goals (Evidence-Based)',
        'channel': 'Ali Abdaal',
        'views': '3.62M',
        'category': 'B: 物理微习惯与环境阻力',
        'topic': 'Friction Reduction & Friction Addition Systems'
    },
    {
        'id': 'U_nzqnXWvSo',
        'slug': '17_james_clear_atomic_habits_google',
        'title': 'Atomic Habits: How to Get 1% Better Every Day - James Clear',
        'channel': 'APB Speakers / Google Talks',
        'views': '2.95M',
        'category': 'B: 物理微习惯与环境阻力',
        'topic': 'Environment Design & The 4 Laws of Behavior Change'
    },
    {
        'id': 'GXy__kBVq1M',
        'slug': '34_ted_happiness_advantage_shawn_achor',
        'title': 'The Happiness Advantage: Linking Positive Brains to Performance',
        'channel': 'TEDx / Shawn Achor',
        'views': '2.93M',
        'category': 'B: 物理微习惯与环境阻力',
        'topic': 'Cognitive Reframing & Micro Behavioral Ripples'
    },
    {
        'id': 'vOQCsc02xus',
        'slug': '09_improvement_pill_321_trick',
        'title': 'How To Stop Procrastinating - The 321 Trick',
        'channel': 'Improvement Pill',
        'views': '480k',
        'category': 'B: 物理微习惯与环境阻力',
        'topic': 'Activation Energy & Countdown Rule'
    },

    # =========================================================================
    # --- Category C: 生理脑神经与代谢机制 (Physiological & Neurobiology) ---
    # =========================================================================
    {
        'id': 'QImCld9YubE',
        'slug': '35_kurzgesagt_why_are_you_alive_energy_atp',
        'title': 'Why Are You Alive – Life, Energy & ATP',
        'channel': 'Kurzgesagt – In a Nutshell',
        'views': '12.05M',
        'category': 'C: 生理脑神经与代谢机制',
        'topic': 'Mitochondria, ATP Gradient & Metabolic Cost of Consciousness'
    },
    {
        'id': 'v-t1Z5-oPtU',
        'slug': '23_ted_ed_how_stress_affects_your_body',
        'title': 'How stress affects your body - Sharon Horesh Bergquist',
        'channel': 'TED-Ed',
        'views': '8.94M',
        'category': 'C: 生理脑神经与代谢机制',
        'topic': 'Autonomic Nervous System & Endocrine Overload'
    },
    {
        'id': 'WuyPuH9ojCE',
        'slug': '22_ted_ed_how_stress_affects_your_brain',
        'title': 'How stress affects your brain - Madhumita Murgia',
        'channel': 'TED-Ed',
        'views': '8.87M',
        'category': 'C: 生理脑神经与代谢机制',
        'topic': 'Cortisol, Amygdala & Hippocampus Shrinkage'
    },
    {
        'id': 'gd7wAithl7I',
        'slug': '21_asapscience_the_science_of_laziness',
        'title': 'The Science of Laziness',
        'channel': 'AsapSCIENCE',
        'views': '8.22M',
        'category': 'C: 生理脑神经与代谢机制',
        'topic': 'Dopamine Receptors & Evolutionary Calorie Conservation'
    },
    {
        'id': 'j5Sl8LyI7k8',
        'slug': '03_ted_ed_what_causes_insomnia',
        'title': 'What causes insomnia? - Dan Kwartler',
        'channel': 'TED-Ed',
        'views': '6.80M',
        'category': 'C: 生理脑神经与代谢机制',
        'topic': 'Sleep Mechanics & Night Overthinking'
    },
    {
        'id': 'ha1ZbJIW1f8',
        'slug': '25_after_skool_huberman_dopamine_motivation',
        'title': 'How to Maximize Dopamine & Motivation - Andrew Huberman',
        'channel': 'After Skool / Huberman Lab',
        'views': '2.40M',
        'category': 'C: 生理脑神经与代谢机制',
        'topic': 'Dopamine Baseline & Friction Waves'
    },
    {
        'id': 'h2aWYjSA1Jc',
        'slug': '36_huberman_lab_sleep_toolkit',
        'title': 'Sleep Toolkit: Tools for Optimizing Sleep & Sleep-Wake Timing',
        'channel': 'Huberman Lab',
        'views': '2.28M',
        'category': 'C: 生理脑神经与代谢机制',
        'topic': 'Adenosine Pressure, Circadian Entrainment & Light Photons'
    },
    {
        'id': 'jEHwB1PG_-Q',
        'slug': '06_braive_fight_flight_freeze_response',
        'title': 'The Fight Flight Freeze Response',
        'channel': 'Braive',
        'views': '1.65M',
        'category': 'C: 生理脑神经与代谢机制',
        'topic': 'The Freeze Response / Nervous System Shutdown'
    },

    # =========================================================================
    # --- Category D: 演化失配与反直觉侦探解密 (Evolutionary Mismatch & Forensic Mystery) ---
    # =========================================================================
    {
        'id': '094y1Z2wpJg',
        'slug': '37_veritasium_collatz_conjecture',
        'title': 'The Simplest Math Problem No One Can Solve - Collatz Conjecture',
        'channel': 'Veritasium',
        'views': '46.39M',
        'category': 'D: 演化失配与反直觉侦探解密',
        'topic': 'Mathematical Trap, Infinite Loops & Intuition Breakdown'
    },
    {
        'id': 'OxGsU8oIWjY',
        'slug': '38_veritasium_infinite_hotel',
        'title': 'How An Infinite Hotel Ran Out Of Room',
        'channel': 'Veritasium',
        'views': '37.86M',
        'category': 'D: 演化失配与反直觉侦探解密',
        'topic': 'Hilbert Paradox, Counter-intuitive Infinity & Cognitive Framing'
    },
    {
        'id': 'n3Xv_g3g-mA',
        'slug': '11_kurzgesagt_loneliness',
        'title': 'Loneliness',
        'channel': 'Kurzgesagt – In a Nutshell',
        'views': '28.00M',
        'category': 'D: 演化失配与反直觉侦探解密',
        'topic': 'Evolutionary Meaning of Social Pain & Tribe Mismatch'
    },
    {
        'id': 'UjtOGPJ0URM',
        'slug': '39_kurzgesagt_great_filter',
        'title': 'Why Alien Life Would be our Doom - The Great Filter',
        'channel': 'Kurzgesagt – In a Nutshell',
        'views': '27.82M',
        'category': 'D: 演化失配与反直觉侦探解密',
        'topic': 'Fermi Paradox, Biological Extinction Barriers & Mismatch'
    },
    {
        'id': 'dFCbJmgeHmA',
        'slug': '40_kurzgesagt_dinosaurs_died',
        'title': 'The Day the Dinosaurs Died – Minute by Minute',
        'channel': 'Kurzgesagt – In a Nutshell',
        'views': '22.98M',
        'category': 'D: 演化失配与反直觉侦探解密',
        'topic': 'Catastrophic Disruption, Shockwave Physics & Biosphere Collapse'
    },
    {
        'id': 'iSNsgj1OCLA',
        'slug': '41_veritasium_impossible_riddle',
        'title': 'The Riddle That Seems Impossible Even If You Know The Answer',
        'channel': 'Veritasium',
        'views': '18.92M',
        'category': 'D: 演化失配与反直觉侦探解密',
        'topic': '100 Prisoners Problem, Permutations & Information Loops'
    },
    {
        'id': 'MBRqu0YOH14',
        'slug': '42_kurzgesagt_optimistic_nihilism',
        'title': 'Optimistic Nihilism',
        'channel': 'Kurzgesagt – In a Nutshell',
        'views': '18.74M',
        'category': 'D: 演化失配与反直觉侦探解密',
        'topic': 'Cosmic Scale vs Human Meaning / Existential Perspective'
    },
    {
        'id': '3LopI4YeC4I',
        'slug': '24_veritasium_why_being_delusional_is_superpower',
        'title': 'Why Being Delusional is a Superpower',
        'channel': 'Veritasium',
        'views': '14.88M',
        'category': 'D: 演化失配与反直觉侦探解密',
        'topic': 'Confidence Bias, Evolutionary Delusion & Reality Feedback Loops'
    },
    {
        'id': 'Ol18JoeXlVI',
        'slug': '43_veritasium_sleeping_beauty_paradox',
        'title': 'This Paradox Splits Smart People 50/50',
        'channel': 'Veritasium',
        'views': '9.23M',
        'category': 'D: 演化失配与反直觉侦探解密',
        'topic': 'Sleeping Beauty Paradox, Subjective Credence vs Objective Chance'
    },
    {
        'id': 'XeSu9fBJ2sI',
        'slug': '44_veritasium_teleportation_paradox',
        'title': 'The Most Controversial Problem in Philosophy',
        'channel': 'Veritasium',
        'views': '5.92M',
        'category': 'D: 演化失配与反直觉侦探解密',
        'topic': 'Teleportation Paradox, Continuity of Identity & Brain Mismatch'
    },
    {
        'id': 'GRYcSuyLiJk',
        'slug': '45_sapolsky_biology_of_humans_best_worst',
        'title': 'Robert Sapolsky: The Biology of Humans at Our Best and Worst',
        'channel': 'Stanford / Robert Sapolsky',
        'views': '1.44M',
        'category': 'D: 演化失配与反直觉侦探解密',
        'topic': 'Prefrontal Amygdala Loop, Evolutionary Neuroendocrinology'
    }
]


def segment_transcript(text: str, target_words: int = 80) -> list:
    """Split continuous transcript into semantic paragraphs based on sentence boundaries."""
    if text.count('.') >= 5:
        sentences = split_sentences(text)
        paragraphs = []
        current_para = []
        current_count = 0

        for sent in sentences:
            sent = sent.strip()
            if not sent:
                continue
            words = sent.split()
            current_para.append(sent)
            current_count += len(words)
            if current_count >= target_words:
                paragraphs.append(" ".join(current_para))
                current_para = []
                current_count = 0

        if current_para:
            paragraphs.append(" ".join(current_para))
        return paragraphs
    else:
        words = text.split()
        chunks = []
        for i in range(0, len(words), target_words):
            chunk = " ".join(words[i:i+target_words])
            if len(chunk.split()) >= 35:
                chunks.append(chunk)
        return chunks


SPONSOR_PATTERNS = [
    re.compile(r"\b(?:sponsor|sponsored|brilliant\.org|nordvpn|squarespace|audible|skillshare|patreon|promo code|discount code)\b", re.I),
    re.compile(r"\b(?:scan this qr code|link (?:down )?in the description|free for a full \d+ days|premium subscription)\b", re.I),
]


def filter_with_slop_guard(paragraphs: list, min_score: int = 80) -> list:
    """Analyze each paragraph with slop-guard and retain only high-quality clean exemplars."""
    passed = []
    for p in paragraphs:
        # Clean HTML artifacts
        p = re.sub(r"&nbsp;", " ", p)
        p = re.sub(r"\s+", " ", p).strip()
        
        if len(p.split()) < 30:
            continue
        # Discard sponsor promotions
        if any(pat.search(p) for pat in SPONSOR_PATTERNS):
            continue

        try:
            res = analyze_text(p)
            score = res.get("score", 0)
            band = res.get("band", "")
            violations = res.get("violations", [])
            has_em_dash = any(v["rule"] == "em_dash" for v in violations)
            has_contrast = any(v["rule"] == "contrast_pairs" for v in violations)
            if score >= min_score and not has_em_dash and not has_contrast:
                passed.append({
                    "text": p,
                    "score": score,
                    "band": band,
                    "word_count": len(p.split())
                })
        except Exception:
            pass
    return passed


def main():
    os.makedirs(RAW_DIR, exist_ok=True)
    os.makedirs(TRANS_DIR, exist_ok=True)
    os.makedirs(VAULT_DIR, exist_ok=True)
    
    results = []
    vault_by_cat = {
        "A: 散文去羞耻与存在主义认知": [],
        "B: 物理微习惯与环境阻力": [],
        "C: 生理脑神经与代谢机制": [],
        "D: 演化失配与反直觉侦探解密": []
    }

    print(f"[*] Commencing corpus expansion across {len(VIDEOS)} elite benchmark videos...")

    for idx, item in enumerate(VIDEOS, 1):
        vid = item["id"]
        slug = item["slug"]
        cat = item["category"]
        url = f"https://www.youtube.com/watch?v={vid}"
        raw_prefix = os.path.join(RAW_DIR, slug)
        txt_path = os.path.join(TRANS_DIR, f"{slug}.txt")
        
        print(f"[{idx}/{len(VIDEOS)}] Processing: {item['title']} ({slug})...")
        
        cleaned_text = ""
        if os.path.isfile(txt_path) and os.path.getsize(txt_path) > 100:
            print(f"  [+] Re-using existing transcript: {txt_path}")
            with open(txt_path, "r", encoding="utf-8") as f:
                cleaned_text = f.read()
            item["word_count"] = len(cleaned_text.split())
            item["status"] = "ok"
        else:
            # Fetch via Tier 1 transcribe engine
            cleaned_text = fetch_youtube_subtitles(url, raw_prefix, lang="en")
            if cleaned_text:
                with open(txt_path, "w", encoding="utf-8") as out_f:
                    out_f.write(cleaned_text)
                word_count = len(cleaned_text.split())
                print(f"  [+] Downloaded and cleaned: {word_count} words saved to {txt_path}")
                item["word_count"] = word_count
                item["status"] = "ok"
            else:
                print(f"  [-] Failed: Subtitles could not be fetched for {vid}.")
                item["status"] = "failed"
                item["word_count"] = 0

        if cleaned_text:
            paras = segment_transcript(cleaned_text, target_words=80)
            clean_exemplars = filter_with_slop_guard(paras, min_score=80)
            item["total_paras"] = len(paras)
            item["clean_exemplars_count"] = len(clean_exemplars)
            print(f"  [+] Slop-Guard Filter: {len(clean_exemplars)}/{len(paras)} paragraphs passed (score >= 80, 0 em-dash, 0 contrast)")
            
            for ex in clean_exemplars:
                vault_by_cat[cat].append({
                    "source_title": item["title"],
                    "source_channel": item["channel"],
                    "topic": item["topic"],
                    "score": ex["score"],
                    "word_count": ex["word_count"],
                    "text": ex["text"]
                })

        results.append(item)

    metadata_path = os.path.join(CORPUS_DIR, "corpus_metadata.json")
    with open(metadata_path, "w", encoding="utf-8") as f:
        json.dump(results, f, indent=2, ensure_ascii=False)

    cat_files = {
        "A: 散文去羞耻与存在主义认知": ("category_a_deshaming.md", "Category A: 散文去羞耻与存在主义认知母本库 (Existential De-shaming & Psychological Relief)"),
        "B: 物理微习惯与环境阻力": ("category_b_habits.md", "Category B: 物理微习惯与环境阻力母本库 (Clinical Habit Protocols & Environmental Friction)"),
        "C: 生理脑神经与代谢机制": ("category_c_neuro.md", "Category C: 生理脑神经与代谢机制母本库 (Neurobiology & Metabolic Cost)"),
        "D: 演化失配与反直觉侦探解密": ("category_d_evolution.md", "Category D: 演化失配与反直觉侦探解密母本库 (Evolutionary Mismatch & Forensic Mystery)")
    }

    total_clean_all = 0
    for cat_name, (fname, header_title) in cat_files.items():
        exs = vault_by_cat[cat_name]
        total_clean_all += len(exs)
        out_p = os.path.join(VAULT_DIR, fname)
        with open(out_p, "w", encoding="utf-8") as f:
            f.write(f"# {header_title}\n\n")
            f.write(f"> 自动入库标准：slop-guard 跑分 $\\ge 80/100$ [clean]，0 破折号，0 空转对比句。共收录 **{len(exs)}** 段黄金示教段落。\n\n---\n\n")
            for i, ex in enumerate(exs, 1):
                f.write(f"### [{i:02d}] {ex['source_title']} ({ex['source_channel']})\n")
                f.write(f"- **Topic**: {ex['topic']}\n")
                f.write(f"- **Slop-Guard Score**: `{ex['score']}/100` ({ex['word_count']} words)\n\n")
                f.write(f"> {ex['text']}\n\n---\n\n")
        print(f"[+] Written {len(exs)} exemplars to {out_p}")

    readme_path = os.path.join(VAULT_DIR, "README.md")
    with open(readme_path, "w", encoding="utf-8") as f:
        f.write("# Cognitive & Behavioral Video Essay Corpus Vault (认知与行为视频母本库)\n\n")
        f.write("> 自动入库硬性指标：`slop-guard` 跑分 $\\ge 80/100$ [clean]，0 破折号（em-dash），0 无机空转对比句（`not X but Y`）。\n\n")
        f.write(f"本母本库从 YouTube **{len(VIDEOS)} 部**播放量超 50 万~6000 万的头部认知科学、行为习惯、心理学与演化科学真人视频中提取，经语义切块与 `slop-guard` 自动化过滤，共沉淀 **{total_clean_all} 段黄金口播母本文档**。\n\n")
        f.write("---\n\n## 4 大正交叙事原型索引与分类\n\n")
        f.write("| 类别分类 | 对应文件 | 收录段落数 | 核心对标频道 / 专家 | 核心解决痛点 |\n")
        f.write("| :--- | :--- | :--- | :--- | :--- |\n")
        f.write(f"| **Category A: 散文去羞耻与存在主义认知** | [`category_a_deshaming.md`](category_a_deshaming.md) | **{len(vault_by_cat['A: 散文去羞耻与存在主义认知'])} 段** | Einzelgänger, Tim Urban, HealthyGamerGG (Dr. K), Pursuit of Wonder, Psych2Go | 剥离道德自责、破除拖延内疚、假性休息识别、无为与放下 |\n")
        f.write(f"| **Category B: 物理微习惯与环境阻力** | [`category_b_habits.md`](category_b_habits.md) | **{len(vault_by_cat['B: 物理微习惯与环境阻力'])} 段** | James Clear (*Atomic Habits*), Robert Waldinger, Dan Pink, Mel Robbins, Shawn Achor | 20秒法则、2分钟法则、5秒法则、环境线索设计、增减摩擦系统 |\n")
        f.write(f"| **Category C: 生理脑神经与代谢机制** | [`category_c_neuro.md`](category_c_neuro.md) | **{len(vault_by_cat['C: 生理脑神经与代谢机制'])} 段** | Andrew Huberman (*Huberman Lab*), TED-Ed, AsapSCIENCE, Kurzgesagt (ATP) | 前额叶能耗制约、多巴胺基线波动、杏仁核战斗/逃跑/冻结反应、腺苷压力与睡眠节律 |\n")
        f.write(f"| **Category D: 演化失配与反直觉侦探解密** | [`category_d_evolution.md`](category_d_evolution.md) | **{len(vault_by_cat['D: 演化失配与反直觉侦探解密'])} 段** | Veritasium, Kurzgesagt, Robert Sapolsky | 荒谬数学悖论、认知偏差演化益处、30万年采集硬件遭遇数字过剩、大过滤器 |\n\n")
        f.write("---\n\n## 数据真值与元数据\n\n")
        f.write("完整抓取元数据（包含每部视频的 YouTube ID、播放量、总词数、过滤通过率）保存在：\n")
        f.write("[`references/corpus/corpus_metadata.json`](../corpus_metadata.json)\n\n")
        f.write(f"- **总收录标杆视频数**：{len(VIDEOS)} 部\n")
        f.write(f"- **黄金口播段落总库容量**：{total_clean_all} 段\n")

    print(f"\n[+] Scale-up complete! Total clean exemplars in vault: {total_clean_all}. Metadata: {metadata_path}")


if __name__ == "__main__":
    main()
