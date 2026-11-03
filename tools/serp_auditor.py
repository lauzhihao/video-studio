#!/usr/bin/env python3
"""
tools/serp_auditor.py - Automated YouTube SERP Competition & Intent Auditor via ego-browser.

Analyzes YouTube search results page (SERP) in real-time to audit:
1. Duration Fit: Verifies whether the search intent aligns with 'short' (body 140-180 s) or 'long' (500-900 s) pipelines (studio/editorial.py).
2. Freshness & Content Gap: Detects outdated incumbent videos ripe for overtaking.
3. Competition & Monopoly: Assesses channel authority and view distribution.
4. Final Recommendation: Emits GREEN PASS, YELLOW CAUTION, or RED REJECT verdict.
"""

import argparse
import json
import os
import re
import subprocess
import sys
from typing import Any, Dict, List, Optional, Tuple


def run_ego_browser_extraction(query: str, top_n: int = 6) -> List[Dict[str, Any]]:
    """Invokes ego-browser via CLI heredoc to extract top SERP videos."""
    js_script = f"""
const task = await useOrCreateTaskSpace('serp-audit');
try {{
  // 1. Enable network-level ad blocking to accelerate load time and eliminate ads
  try {{
    await cdp('Network.enable');
    await cdp('Network.setBlockedURLs', {{
      urls: [
        '*googleads*',
        '*doubleclick.net*',
        '*adservice.google.*',
        '*youtube.com/pagead/*',
        '*youtube.com/api/stats/ads*',
        '*play.google.com/log*'
      ]
    }});
  }} catch (e) {{
    // Ignore if CDP network already enabled
  }}

  await openOrReuseTab('https://www.youtube.com/results?search_query=' + encodeURIComponent({json.dumps(query)}), {{ wait: true, timeout: 20 }});
  await wait(2.5);

  const data = await js(String.raw`(() => {{
    const items = Array.from(document.querySelectorAll('ytd-video-renderer'));
    return items.slice(0, {top_n}).map(el => {{
      const titleEl = el.querySelector('#video-title');
      const title = titleEl ? titleEl.innerText.trim() : '';
      const url = titleEl ? titleEl.href : '';

      const durationEl = el.querySelector('ytd-thumbnail-overlay-time-status-renderer span#text, span.ytd-thumbnail-overlay-time-status-renderer, badge-shape-wiz__text');
      const duration = durationEl ? durationEl.innerText.trim() : '';

      const channelEl = el.querySelector('#channel-name a, .ytd-channel-name a');
      const channel = channelEl ? channelEl.innerText.trim() : '';
      const channelUrl = channelEl ? channelEl.href : '';

      const badgeEl = el.querySelector('ytd-badge-supported-renderer, .badge-style-type-verified');
      const isVerified = Boolean(badgeEl && badgeEl.innerText.trim());

      const metaSpans = Array.from(el.querySelectorAll('#metadata-line span, #metadata-line span.inline-metadata-item'));
      const metaTexts = metaSpans.map(s => s.innerText.trim()).filter(Boolean);

      return {{ title, url, duration, channel, channelUrl, isVerified, metaTexts }};
    }});
  }})()`);

  cliLog(JSON.stringify(data));
}} finally {{
  await completeTaskSpace(task.id, {{ keep: false }});
}}
"""

    cmd = ["ego-browser", "nodejs"]
    try:
        proc = subprocess.run(
            cmd,
            input=js_script,
            text=True,
            capture_output=True,
            timeout=45
        )
        if proc.returncode != 0:
            print(f"[!] ego-browser returned code {proc.returncode}: {proc.stderr}", file=sys.stderr)
        # Find the JSON line in combined stdout and stderr
        combined_output = (proc.stdout + "\n" + proc.stderr).strip()
        lines = combined_output.splitlines()
        for line in reversed(lines):
            line = line.strip()
            if line.startswith("[") and line.endswith("]"):
                try:
                    data = json.loads(line)
                    if isinstance(data, list):
                        return data
                except Exception:
                    continue
        return []
    except subprocess.TimeoutExpired:
        print("[!] ego-browser timed out while extracting SERP.", file=sys.stderr)
        return []
    except Exception as e:
        print(f"[!] Failed to run ego-browser: {e}", file=sys.stderr)
        return []


def parse_duration_seconds(duration_str: str) -> int:
    """Converts 'MM:SS' or 'HH:MM:SS' or localized string to seconds."""
    if not duration_str:
        return 0
    parts = re.findall(r"\d+", duration_str)
    if not parts:
        return 0
    if len(parts) == 1:
        return int(parts[0])
    if len(parts) == 2:
        return int(parts[0]) * 60 + int(parts[1])
    if len(parts) >= 3:
        return int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2])
    return 0


def parse_views_number(meta_texts: List[str]) -> Optional[int]:
    """Parses views count from metadata strings (English or Chinese)."""
    for text in meta_texts:
        if "无人观看" in text:
            return 0
        m_cn = re.search(r"([\d\.]+)\s*(万|亿)?次观看", text)
        if m_cn:
            val = float(m_cn.group(1))
            unit = m_cn.group(2)
            if unit == "万":
                return int(val * 10000)
            if unit == "亿":
                return int(val * 100000000)
            return int(val)

        if "no views" in text.lower():
            return 0
        m_en = re.search(r"([\d\.]+)\s*([KMBkmb])?\s*views?", text, re.IGNORECASE)
        if m_en:
            val = float(m_en.group(1))
            unit = (m_en.group(2) or "").upper()
            if unit == "K":
                return int(val * 1000)
            if unit == "M":
                return int(val * 1000000)
            if unit == "B":
                return int(val * 1000000000)
            return int(val)

    return None


def parse_age_years(meta_texts: List[str]) -> Optional[float]:
    """Parses publication age in years from metadata strings."""
    for text in meta_texts:
        m_yr_cn = re.search(r"(\d+)\s*年前", text)
        if m_yr_cn:
            return float(m_yr_cn.group(1))
        m_mo_cn = re.search(r"(\d+)\s*个月前", text)
        if m_mo_cn:
            return float(m_mo_cn.group(1)) / 12.0
        if any(w in text for w in ["天前", "小时前", "分钟前", "刚刚"]):
            return 0.05

        m_yr_en = re.search(r"(\d+)\s*years?\s*ago", text, re.IGNORECASE)
        if m_yr_en:
            return float(m_yr_en.group(1))
        m_mo_en = re.search(r"(\d+)\s*months?\s*ago", text, re.IGNORECASE)
        if m_mo_en:
            return float(m_mo_en.group(1)) / 12.0
        if any(w in text.lower() for w in ["days ago", "hours ago", "minutes ago", "just now", "day ago"]):
            return 0.05

    return None


def evaluate_serp(
    query: str,
    videos: List[Dict[str, Any]],
    mode: str = "long"
) -> Dict[str, Any]:
    """Evaluates SERP videos against mode requirements (short vs long)."""
    if not videos:
        return {
            "query": query,
            "mode": mode,
            "verdict": "UNKNOWN",
            "score": 0,
            "reason": "No SERP video data extracted.",
            "videos": []
        }

    parsed_videos = []
    durations = []
    ages = []
    views_list = []

    for v in videos:
        dur_sec = parse_duration_seconds(v.get("duration", ""))
        views = parse_views_number(v.get("metaTexts", []))
        age_yr = parse_age_years(v.get("metaTexts", []))

        durations.append(dur_sec)
        if age_yr is not None:
            ages.append(age_yr)
        if views is not None:
            views_list.append(views)

        parsed_videos.append({
            "title": v.get("title", ""),
            "duration_str": v.get("duration", ""),
            "duration_sec": dur_sec,
            "channel": v.get("channel", ""),
            "views": views,
            "age_years": age_yr,
            "meta_texts": v.get("metaTexts", []),
            "url": v.get("url", "")
        })

    total_valid = len(parsed_videos)

    # 1. Duration Fit Audit
    if mode == "long":
        acceptable_count = sum(1 for d in durations if 300 <= d <= 1800)
        shorts_count = sum(1 for d in durations if 0 < d <= 120)
        duration_ratio = acceptable_count / max(total_valid, 1)

        if shorts_count >= 3:
            duration_status = "FAIL (Dominated by Shorts/Short-form)"
            duration_score = 10
        elif duration_ratio >= 0.5:
            duration_status = "PASS (Strong long-form audience habit)"
            duration_score = 90
        elif duration_ratio >= 0.3:
            duration_status = "MARGINAL (Mixed duration landscape)"
            duration_score = 60
        else:
            duration_status = "FAIL (Audience expects quick answers)"
            duration_score = 30
    else:  # mode == "short"
        acceptable_count = sum(1 for d in durations if 90 <= d <= 480)
        super_long_count = sum(1 for d in durations if d > 1200)
        duration_ratio = acceptable_count / max(total_valid, 1)

        if super_long_count >= 3:
            duration_status = "FAIL (Dominated by hour-long lectures/podcasts)"
            duration_score = 20
        elif duration_ratio >= 0.5:
            duration_status = "PASS (Ideal 2~5 min quick solution habit)"
            duration_score = 90
        elif duration_ratio >= 0.3:
            duration_status = "MARGINAL (Mixed duration)"
            duration_score = 60
        else:
            duration_status = "FAIL (Duration mismatch)"
            duration_score = 30

    # 2. Freshness / Content Gap Audit
    old_count = sum(1 for a in ages if a >= 2.0)
    old_ratio = old_count / max(len(ages), 1)

    if old_ratio >= 0.4:
        freshness_status = f"HIGH GAP ({old_count}/{len(ages)} videos are >2 years old, outdated vacuum)"
        freshness_score = 95
    elif old_ratio >= 0.2:
        freshness_status = f"MODERATE GAP ({old_count}/{len(ages)} older videos present)"
        freshness_score = 70
    else:
        freshness_status = "LOW GAP (Recent active updates by competitors)"
        freshness_score = 45

    # 3. Competition & Monopoly Audit
    mega_views_count = sum(1 for vw in views_list if vw >= 1000000)
    low_views_count = sum(1 for vw in views_list if vw < 50000)

    if mega_views_count >= 3:
        competition_status = f"HIGH (Dominated by {mega_views_count} videos with >1M views)"
        competition_score = 35
    elif low_views_count >= 2:
        competition_status = f"LOW/FAVORABLE (Includes small/recent videos ranking on SERP)"
        competition_score = 85
    else:
        competition_status = "MODERATE (Standard competitive landscape)"
        competition_score = 65

    # Composite Score (0~100)
    composite_score = int(duration_score * 0.45 + freshness_score * 0.30 + competition_score * 0.25)

    if composite_score >= 70 and duration_score >= 60:
        verdict = "GREEN PASS"
        action = "Prime target! High alignment with pipeline, proceed to Phase 1."
    elif composite_score >= 50 and duration_score >= 40:
        verdict = "YELLOW CAUTION"
        action = "Viable but competitive or mixed duration. Operator review recommended."
    else:
        verdict = "RED REJECT"
        action = "High risk of zero traffic or severe duration mismatch. Seek alternatives."

    return {
        "query": query,
        "mode": mode,
        "verdict": verdict,
        "score": composite_score,
        "action": action,
        "metrics": {
            "duration_fit": {
                "status": duration_status,
                "score": duration_score,
                "avg_duration_min": round((sum(durations) / max(total_valid, 1)) / 60, 1)
            },
            "content_gap": {
                "status": freshness_status,
                "score": freshness_score,
                "old_videos_count": old_count
            },
            "competition": {
                "status": competition_status,
                "score": competition_score,
                "mega_views_count": mega_views_count,
                "low_views_count": low_views_count
            }
        },
        "videos": parsed_videos
    }


def print_audit_report(result: Dict[str, Any]):
    verdict = result["verdict"]
    color_mark = {
        "GREEN PASS": "🔥 [GREEN PASS - APPROVED]",
        "YELLOW CAUTION": "⚠️  [YELLOW CAUTION - REVIEW]",
        "RED REJECT": "❌ [RED REJECT - DISCOURAGED]"
    }.get(verdict, f"[{verdict}]")

    print("\n=======================================================")
    print(f"   YouTube SERP Auditor: {color_mark}")
    print(f"   Query: \"{result['query']}\"  |  Pipeline: {result['mode'].upper()}")
    print(f"   Composite Opportunity Score: {result['score']}/100")
    print("=======================================================\n")

    m = result["metrics"]
    print("📊 Core Diagnostic Dimensions:")
    print(f"  • Duration Fit:  {m['duration_fit']['status']} (Avg: {m['duration_fit']['avg_duration_min']}m)")
    print(f"  • Content Gap:   {m['content_gap']['status']}")
    print(f"  • Competition:   {m['competition']['status']}\n")

    print(f"🎯 Actionable Recommendation: {result['action']}\n")

    print("Top SERP Videos Inspected:")
    for i, v in enumerate(result["videos"], 1):
        dur = v["duration_str"] or "N/A"
        meta_str = " • ".join(v["meta_texts"]) if v["meta_texts"] else "No meta"
        print(f"  [{i}] [{dur:>6}] \"{v['title'][:65]}\"")
        print(f"      Channel: {v['channel']} | {meta_str}")

    print("\n" + "=" * 55 + "\n")


def main():
    parser = argparse.ArgumentParser(description="YouTube SERP Competition & Intent Auditor via ego-browser.")
    parser.add_argument("--query", "-q", required=True, help="Topic query string to audit (e.g. 'why your brain makes you carsick')")
    parser.add_argument("--mode", "-m", choices=["short", "long"], default="long", help="Pipeline mode: 'short' (body 140-180 s) or 'long' (500-900 s)")
    parser.add_argument("--top", "-n", type=int, default=5, help="Number of top SERP videos to inspect (default 5)")
    parser.add_argument("--json", action="store_true", help="Output raw JSON for pipeline automation")
    args = parser.parse_args()

    videos = run_ego_browser_extraction(args.query, top_n=args.top)
    report = evaluate_serp(args.query, videos, mode=args.mode)

    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print_audit_report(report)

    if report["verdict"] == "GREEN PASS":
        sys.exit(0)
    elif report["verdict"] == "YELLOW CAUTION":
        sys.exit(1)
    else:
        sys.exit(2)


if __name__ == "__main__":
    main()
