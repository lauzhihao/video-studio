"""
seo.py - YouTube SEO Description, Key Moments (Chapters), and Search Tag Generator.
Formatted specifically to trigger Google SERP Key Moments video snippets and high click-through rates.

Reads the unified manifest (manifest.json, or a legacy plan.json / storyboard.json
through studio.manifest) so chapters come from each shot's ``start_sec`` instead
of a running sum of declared durations. Everything lands in ``publish/``:
``publish/description_en.txt`` and ``publish/tiktok_caption.txt``.
Copy written here never carries an em dash or an en dash (humanizer rule).
"""

import os
import re
from typing import Any, Dict, List, Optional, Union

from studio.manifest import Manifest, load_manifest

PUBLISH_DIR = "publish"
DESCRIPTION_FILE = "description_en.txt"
TIKTOK_FILE = "tiktok_caption.txt"

_EM_DASH_LINE_START_RE = re.compile("(^|\\n)[ \\t]*[\u2014\u2015][ \\t]*")
_EM_DASH_RE = re.compile("[ \\t]*[\u2014\u2015][ \\t]*")
_EN_DASH_RE = re.compile("\u2013")

ManifestSource = Union[Manifest, str]


def format_chapter_time(seconds: float) -> str:
    """00:00 style (two-digit minutes); hours are prefixed when present."""
    total = max(0, int(seconds))
    hours, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def clean_copy(text: Optional[str]) -> str:
    """Publish copy without em/en dashes: em dash -> ', ' (dropped when it opens a line), en dash -> '-'."""
    if not text:
        return ""
    out = _EM_DASH_LINE_START_RE.sub(lambda m: m.group(1), str(text))
    out = _EM_DASH_RE.sub(", ", out)
    out = _EN_DASH_RE.sub("-", out)
    out = re.sub(r",(\s*,)+", ",", out)
    out = re.sub(r"[ \t]+([,.;:!?])", r"\1", out)
    return out


def _humanize_slug(slug: str) -> str:
    """'20260914-why-brain-forces-you-to-throw-up-carsick' -> 'Why Brain Forces You To Throw Up Carsick'."""
    parts = [p for p in re.split(r"[-_]+", slug or "") if p]
    if parts and parts[0].isdigit():
        parts = parts[1:]
    return " ".join(w.capitalize() for w in parts)


def project_title(manifest: Manifest) -> str:
    return clean_copy(manifest.title or _humanize_slug(manifest.project_slug) or "How-To Guide").strip()


def _as_manifest(source: ManifestSource) -> Manifest:
    if isinstance(source, Manifest):
        return source
    return load_manifest(source)


def _project_dir(manifest: Manifest) -> str:
    if manifest.source_file:
        return os.path.dirname(os.path.abspath(manifest.source_file))
    return os.getcwd()


def _default_out(manifest: Manifest, filename: str) -> str:
    return os.path.join(_project_dir(manifest), PUBLISH_DIR, filename)


def _write(path: str, content: str) -> str:
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    return path


def build_chapters(manifest: Manifest) -> List[str]:
    """``MM:SS Title`` lines, the same chapter list ``studio publish`` writes.

    Delegates to ``studio.publish.default_chapters``: shots that share a title fold
    into one chapter and no chapter is shorter than ``publish.MIN_CHAPTER_SEC``
    (YouTube drops the whole key-moment list otherwise). First line is 00:00."""
    from studio.publish import default_chapters  # lazy: publish imports this module

    lines: List[str] = []
    for chapter in default_chapters(manifest):
        label = clean_copy(chapter.get("label")).strip() or f"Part {len(lines) + 1}"
        lines.append(f"{format_chapter_time(float(chapter.get('start_sec') or 0.0))} {label}")
    if lines and not lines[0].startswith("00:00 "):
        lines[0] = "00:00 " + lines[0].split(" ", 1)[1]
    return lines


def _missing_keys(seo_meta: Dict[str, Any], keys: List[str]) -> List[str]:
    return [k for k in keys if not seo_meta.get(k)]


def _warn_missing(seo_meta: Dict[str, Any], keys: List[str], what: str) -> None:
    missing = _missing_keys(seo_meta, keys)
    if missing:
        print(f"[!] seo_metadata has no {', '.join(missing)}; the {what} leaves those parts out. "
              f"Fill them in manifest.json before publishing.")


def _duration_phrase(total_sec: float) -> str:
    """'explained in about a minute' / 'explained in 10 minutes' from the manifest timeline."""
    if total_sec <= 0:
        return ""
    if total_sec < 75:
        return "explained in about a minute"
    minutes = max(1, int(round(total_sec / 60.0)))
    return f"explained in {minutes} minute{'s' if minutes != 1 else ''}"


def generate_youtube_description(plan_or_manifest_path: ManifestSource, out_path: Optional[str] = None) -> str:
    """Write the YouTube description (default ``<project>/publish/description_en.txt``) and return its text.

    ``plan_or_manifest_path`` is a project directory, a manifest.json / plan.json /
    storyboard.json file, or a loaded ``Manifest``."""
    manifest = _as_manifest(plan_or_manifest_path)
    title = project_title(manifest)
    seo_meta: Dict[str, Any] = manifest.seo_metadata or {}

    # Nothing is invented for a project that has not written its own copy: a section
    # appears only when seo_metadata supplies it (the old how-to filler read wrong on
    # every long-form film) and the missing keys are reported instead.
    hook = str(seo_meta.get("hook") or "").strip()
    summary_bullets = list(seo_meta.get("summary_bullets") or [])
    keywords = list(seo_meta.get("keywords") or [])
    hashtags = list(seo_meta.get("hashtags") or [])
    science_note = str(seo_meta.get("science_note") or "").strip()
    _warn_missing(seo_meta, ["hook", "summary_bullets", "science_note", "keywords", "hashtags"],
                  "YouTube description")

    lines: List[str] = [title, ""]
    if hook:
        lines.extend([hook, ""])
    lines.append("⏱️ CHAPTERS / KEY MOMENTS:")
    lines.extend(build_chapters(manifest))
    lines.append("")

    if summary_bullets:
        lines.append("📋 QUICK ACTION PROTOCOL:")
        for b in summary_bullets:
            lines.append(f"• {b}")
        lines.append("")

    if science_note:
        lines.append("🔬 THE SCIENCE BEHIND THIS:")
        lines.append(science_note)
        lines.append("")

    lines.append("💬 JOIN THE CONVERSATION:")
    lines.append("Did any part of this match your own experience? Leave a comment below.")
    lines.append("")

    if keywords:
        lines.append("🔍 SEARCH KEYWORDS:")
        lines.append(", ".join(str(k) for k in keywords))
        lines.append("")

    if hashtags:
        lines.append(" ".join(str(h) for h in hashtags))
    while lines and lines[-1] == "":
        lines.pop()

    content = clean_copy("\n".join(lines))
    if out_path is None:
        out_path = _default_out(manifest, DESCRIPTION_FILE)
    _write(out_path, content)
    print(f"[+] YouTube SEO Description generated: {out_path}")
    return content


def _tiktok_hook(manifest: Manifest, seo_meta: Dict[str, Any]) -> str:
    """Declarative pain-point hook. No question, no 'X isn't broken, you are Y' template."""
    for key in ("tiktok_hook", "declarative_hook"):
        if seo_meta.get(key):
            return str(seo_meta[key])
    if seo_meta.get("hook"):
        return str(seo_meta["hook"])
    topic = project_title(manifest).rstrip(".").lower() or "this"
    phrase = _duration_phrase(manifest.total_duration())
    return f"The science behind {topic}, {phrase}." if phrase else f"The science behind {topic}."


def generate_tiktok_caption(plan_or_manifest_path: ManifestSource, out_path: Optional[str] = None) -> str:
    """Write the TikTok / Shorts caption (default ``<project>/publish/tiktok_caption.txt``) and return its text."""
    manifest = _as_manifest(plan_or_manifest_path)
    seo_meta: Dict[str, Any] = manifest.seo_metadata or {}

    hook = _tiktok_hook(manifest, seo_meta)
    # No stock bullets or hashtag sets: only what seo_metadata supplies is written.
    hashtags = list(seo_meta.get("tiktok_hashtags") or seo_meta.get("hashtags") or [])
    bullets = list(seo_meta.get("summary_bullets") or [])[:2]
    missing = [k for k, ok in (("hook", bool(seo_meta.get("tiktok_hook") or seo_meta.get("hook"))),
                               ("summary_bullets", bool(bullets)),
                               ("hashtags", bool(hashtags))) if not ok]
    if missing:
        print(f"[!] seo_metadata has no {', '.join(missing)}; the TikTok caption leaves those parts out. "
              f"Fill them in manifest.json before publishing.")
    chapters = build_chapters(manifest)[:5]

    lines = [str(hook), ""]
    if bullets:
        lines.extend(["Quick Breakdown:", " • " + "\n • ".join(str(b) for b in bullets), ""])
    lines.extend(["Timestamps:", " | ".join(chapters), ""])
    if hashtags:
        lines.append(" ".join(str(h) for h in hashtags))
    while lines and lines[-1] == "":
        lines.pop()
    content = clean_copy("\n".join(lines))
    if out_path is None:
        out_path = _default_out(manifest, TIKTOK_FILE)
    _write(out_path, content)
    print(f"[+] TikTok Publish Caption generated: {out_path}")
    return content


def generate_all_metadata(plan_or_manifest_path: ManifestSource, out_dir: Optional[str] = None) -> Dict[str, str]:
    """Write both files into ``publish/`` (or ``out_dir``) and return their paths."""
    manifest = _as_manifest(plan_or_manifest_path)
    target_dir = os.path.abspath(out_dir) if out_dir else os.path.join(_project_dir(manifest), PUBLISH_DIR)
    yt_path = os.path.join(target_dir, DESCRIPTION_FILE)
    tk_path = os.path.join(target_dir, TIKTOK_FILE)
    generate_youtube_description(manifest, out_path=yt_path)
    generate_tiktok_caption(manifest, out_path=tk_path)
    return {"youtube": yt_path, "tiktok": tk_path}


__all__ = [
    "PUBLISH_DIR", "DESCRIPTION_FILE", "TIKTOK_FILE",
    "format_chapter_time", "clean_copy", "project_title", "build_chapters",
    "generate_youtube_description", "generate_tiktok_caption", "generate_all_metadata",
]
