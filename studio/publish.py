"""
publish.py - Unified YouTube publish package shared by /stickman (video shots)
and /stickman-long (image shots).  FIX 2.7.

Every project publishes from one directory layout::

    publish/
      youtube_metadata.json   machine-readable package (title, description_file, tags, ...)
      title.txt               the title alone, one line (fed to ``yt_cdp.mjs type``)
      description_en.txt      full description: hook, chapters, references, hashtags
      tags.txt                one tag per line (fed to ``yt_cdp.mjs typetags``)
      pinned_comment.txt      optional
      thumbnail.jpg           referenced by path only; this module never copies binaries
      publication.json        written by ``record_publish_result`` after the upload

Merge order for every field, highest priority first:

    explicit keyword argument
    > existing publish/youtube_metadata.json (+ its text files)      [skipped with overwrite=True]
    > legacy root publish_metadata.json (short-form projects, migrated in place)
    > manifest.seo_metadata / manifest.publish
    > registry/published_ledger.json entry for the slug (title, queries, tags, cluster, mechanism, paths)
    > generated (studio.seo.generate_youtube_description for the description,
                 shot titles + start_sec for chapters)

Chapters are the one exception: the timestamp block inside the package's
description_en.txt outranks the json ``chapters`` copy, because the text is what
``tools/yt_cdp.mjs`` types into Studio (a block the operator edited there wins).
Shot-derived chapters fold any chapter shorter than ``MIN_CHAPTER_SEC`` (10 s)
into its predecessor; pass ``min_chapter_sec=0`` for the pure title-change rule.

``schedule`` (``--schedule "2026-09-16 14:30"``, America/New_York unless a zone or
offset is given) stores the release instant with its UTC and Asia/Shanghai wall
clocks; the step list then fills Studio's schedule panel instead of publishing now,
converted to the Donut profile's zone (``STUDIO_UTC_OFFSET``), and
``record_publish_result`` records SCHEDULED at that instant.

Publication facts (video_id / video_url / published_at / publication_status) are
results, not inputs: they survive a rebuild even with ``overwrite=True``, and
``record_publish_result`` keeps the first published_at for the same video_id
when the caller does not pass one.

Every string that ends up in publish copy goes through ``strip_dashes`` (the
humanizer rule: no em or en dashes in anything the viewer reads).
"""

from __future__ import annotations

import copy
import glob
import hashlib
import json
import os
import re
import shlex
import subprocess
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from typing import Any, Dict, Iterable, List, Optional, Tuple

from studio import ledger as _ledger
from studio.channel_config import get_channel_config
from studio.manifest import Manifest, REPO_ROOT, preroll_sec, resolve_asset_path
from studio.seo import generate_youtube_description
from studio.tags_engine import build_tag_pyramid, calculate_tags_budget
from studio.thumbnail_check import inspect_thumbnail, fix_thumbnail as _fix_thumbnail


PUBLISH_DIR = "publish"
METADATA_FILE = "youtube_metadata.json"
TITLE_FILE = "title.txt"
DESCRIPTION_FILE = "description_en.txt"
DESCRIPTION_PREV_FILE = "description_en.prev.txt"  # the copy an overwrite=True rebuild replaced
TAGS_FILE = "tags.txt"
PINNED_FILE = "pinned_comment.txt"
THUMBNAIL_FILE = "thumbnail.jpg"
PUBLICATION_FILE = "publication.json"
LEGACY_METADATA_FILE = "publish_metadata.json"  # short-form projects kept it in the root

DEFAULT_LANGUAGE = "en-US"
DEFAULT_PRIVACY = "public"
DEFAULT_CATEGORY = "Education"
YT_CDP_SCRIPT = "tools/yt_cdp.mjs"  # repo-root relative (M7)

YT_TITLE_MAX = 100
YT_DESCRIPTION_MAX = 5000
YT_TAGS_TOTAL_MAX = 500
YT_MIN_CHAPTERS = 3
MIN_CHAPTER_SEC = 10.0  # YouTube ignores key moments when any chapter is shorter
DEFAULT_SCHEDULE_TZ = "America/New_York"
# Studio's schedule panel works in the Donut profile's own zone, not the package's.
# The profiles exit through a US-West proxy; on 2026-09-16 Studio showed that zone
# as GMT-0700. The proxy exit can move, so the printed steps read the zone back.
STUDIO_UTC_OFFSET = timedelta(hours=-7)
STUDIO_TZ_ITEMS = 84  # time zone list; item 0 is the profile's local zone
STUDIO_TIME_ITEMS = 96  # time list, 00:00 to 23:45 in 15-minute steps
STUDIO_CALENDAR_MONTHS = 3  # month blocks the date calendar renders when it opens, current month first
_SCHEDULE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})[ T](\d{1,2}:\d{2})(?:\s+(\S+))?$")

_MASTER_CANDIDATES = (
    "out/final_1080p_en.mp4",
    "out/final_burned_subtitles.mp4",
    "out/final_1080p_raw.mp4",
    "out/final_stitched.mp4",
)
# Fields copied through from an older package / legacy file when present.
_CARRY_KEYS = ("title_alternatives", "references", "scientific_mechanism", "cluster", "narrative_type", "notes")
_PRIVACY_RADIO = {"public": "PUBLIC", "unlisted": "UNLISTED", "private": "PRIVATE"}

_CHAPTER_LINE_RE = re.compile(r"^\s*((?:\d{1,2}:)?\d{1,2}:\d{2})\s+(\S.*?)\s*$")
_EM_DASH_LINE_START_RE = re.compile("(^|\\n)[ \\t]*[\u2014\u2015][ \\t]*")
_EM_DASH_RE = re.compile("[ \\t]*[\u2014\u2015][ \\t]*")
_EN_DASH_RE = re.compile("\u2013")


# ---------------------------------------------------------------------------
# Small io helpers
# ---------------------------------------------------------------------------

def _read_json(path: str) -> Any:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _write_json(path: str, data: Any) -> str:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    return path


def _read_text(path: str) -> str:
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


def _write_text(path: str, text: str) -> str:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
        if not text.endswith("\n"):
            f.write("\n")
    return path


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def parse_schedule(value: str, *, now: Optional[datetime] = None) -> Dict[str, Any]:
    """A release time for Studio's schedule panel.

    Accepts ``YYYY-MM-DD HH:MM`` (read in America/New_York), ``YYYY-MM-DD HH:MM <IANA zone>``
    or an ISO 8601 string with an offset. Raises ValueError for anything else or a time
    that is not in the future. Returns ``at`` (ISO, in the given zone), ``timezone``,
    ``local`` / ``utc`` / ``asia_shanghai`` wall clocks (``YYYY-MM-DD HH:MM``)."""
    text = str(value or "").strip()
    m = _SCHEDULE_RE.match(text)
    if m:
        zone_name = m.group(3) or DEFAULT_SCHEDULE_TZ
        try:
            zone = ZoneInfo(zone_name)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError(f"schedule {text!r}: unknown time zone {zone_name!r} (use an IANA name such as America/New_York)")
        at = datetime.strptime(f"{m.group(1)} {m.group(2)}", "%Y-%m-%d %H:%M").replace(tzinfo=zone)
        # a wall clock that does not exist (DST gap) does not survive the UTC round trip
        if at.astimezone(timezone.utc).astimezone(zone).replace(tzinfo=None) != at.replace(tzinfo=None):
            raise ValueError(f"schedule {text!r} does not exist in {zone_name} (daylight saving gap)")
    else:
        try:
            at = datetime.fromisoformat(text)
        except ValueError:
            raise ValueError(f"schedule {text!r}: expected 'YYYY-MM-DD HH:MM [Zone/Name]' or ISO 8601 with an offset")
        if at.tzinfo is None:
            raise ValueError(f"schedule {text!r}: an ISO time needs an offset, or use 'YYYY-MM-DD HH:MM [Zone/Name]'")
        zone_name = at.strftime("UTC%z")
    reference = now or datetime.now(timezone.utc)
    if at <= reference:
        raise ValueError(f"schedule {text!r} is not in the future (now {reference.astimezone(at.tzinfo).isoformat(timespec='minutes')})")
    fmt = "%Y-%m-%d %H:%M"
    return {
        "at": at.isoformat(timespec="minutes"),
        "timezone": zone_name,
        "local": at.strftime(fmt),
        "utc": at.astimezone(timezone.utc).strftime(fmt),
        "asia_shanghai": at.astimezone(ZoneInfo("Asia/Shanghai")).strftime(fmt),
    }


def _has_value(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple, dict)):
        return len(value) > 0
    return True


def _first(*pairs: Tuple[str, Any]) -> Tuple[Any, str]:
    """Return (value, source_name) for the first candidate that carries a value."""
    for name, value in pairs:
        if _has_value(value):
            return value, name
    return None, ""


def _first_bool(default: bool, *pairs: Tuple[str, Any]) -> Tuple[bool, str]:
    for name, value in pairs:
        if isinstance(value, bool):
            return value, name
    return default, "default"


# ---------------------------------------------------------------------------
# Copy hygiene
# ---------------------------------------------------------------------------

def strip_dashes(text: Optional[str]) -> Tuple[str, int]:
    """Remove em/en dashes from viewer-facing copy.

    ``a U+2014 b`` (with or without spaces) becomes ``a, b``; a dash that opens a
    line is dropped; an en dash U+2013 (page ranges such as 493 to 495) becomes a
    hyphen.  Returns the cleaned text and how many dashes were replaced.
    """
    if not text:
        return text or "", 0
    count = len(_EM_DASH_RE.findall(text)) + len(_EN_DASH_RE.findall(text))
    if not count:
        return text, 0
    out = _EM_DASH_LINE_START_RE.sub(r"\1", text)
    out = _EM_DASH_RE.sub(", ", out)
    out = _EN_DASH_RE.sub("-", out)
    return out, count


def _clean_list(items: Iterable[str]) -> Tuple[List[str], int]:
    cleaned: List[str] = []
    fixes = 0
    for item in items:
        text, n = strip_dashes(str(item))
        fixes += n
        cleaned.append(text)
    return cleaned, fixes


def _normalize_tags(raw: Any) -> List[str]:
    """Accept a list, a newline separated file body, or a comma separated string.
    Dedupes case-insensitively and keeps the first spelling."""
    if raw is None:
        return []
    if isinstance(raw, str):
        parts = raw.split("\n") if "\n" in raw else raw.split(",")
    else:
        parts = list(raw)
    seen = set()
    tags: List[str] = []
    for part in parts:
        tag = str(part).strip().strip(",").strip()
        if not tag or len(tag) > 35 or len(tag.split()) > 8:
            continue
        key = tag.lower()
        if key in seen:
            continue
        seen.add(key)
        tags.append(tag)
    return tags


def _normalize_queries(raw: Any) -> List[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        parts = raw.split("\n") if "\n" in raw else raw.split(",")
    else:
        parts = list(raw)
    out: List[str] = []
    for part in parts:
        q = str(part).strip()
        if q and q not in out:
            out.append(q)
    return out


def _tags_budget(tags: List[str]) -> int:
    """YouTube counts the comma separated list, quoting multi-word tags."""
    quoted = [f'"{t}"' if " " in t else t for t in tags]
    return len(", ".join(quoted))


def _normalize_language(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return DEFAULT_LANGUAGE
    if text.lower() == "en":
        return DEFAULT_LANGUAGE
    return text


def _humanize_slug(slug: str) -> str:
    words = [w for w in re.split(r"[-_]+", slug) if w]
    if words and re.fullmatch(r"\d{8}", words[0]):
        words = words[1:]
    if words and re.fullmatch(r"topic\d+", words[0], flags=re.I):
        words = words[1:]
    return " ".join(w.capitalize() for w in words) or slug


# ---------------------------------------------------------------------------
# Chapters
# ---------------------------------------------------------------------------

def format_chapter_time(seconds: float) -> str:
    """``0:00`` / ``1:06`` / ``1:02:03`` (YouTube key-moment spelling)."""
    total = int(max(0.0, float(seconds)) + 1e-6)
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def parse_chapter_time(text: str) -> float:
    parts = [p for p in str(text).strip().split(":") if p != ""]
    if not parts or len(parts) > 3:
        raise ValueError(f"bad chapter time: {text!r}")
    total = 0.0
    for part in parts:
        total = total * 60 + float(part)
    return total


def chapter_lines(chapters: List[Dict[str, Any]]) -> List[str]:
    return [f"{ch['t']} {ch['label']}" for ch in chapters]


def normalize_chapters(raw: Any) -> List[Dict[str, Any]]:
    """Accept ``[{"t","label"}]``, ``[{"start_sec","title"}]`` or ``["0:26 Label", ...]``
    and return ``[{"t", "start_sec", "label"}]`` sorted by time, first one at 0:00."""
    if not raw:
        return []
    chapters: List[Dict[str, Any]] = []
    for item in raw:
        if isinstance(item, str):
            m = _CHAPTER_LINE_RE.match(item)
            if not m:
                continue
            start = parse_chapter_time(m.group(1))
            label = m.group(2)
        elif isinstance(item, dict):
            label = str(item.get("label") or item.get("title") or "").strip()
            if item.get("start_sec") is not None:
                start = float(item["start_sec"])
            elif item.get("start") is not None and not isinstance(item.get("start"), str):
                start = float(item["start"])
            else:
                t = item.get("t") or item.get("time") or item.get("timestamp") or item.get("start")
                if t is None:
                    continue
                start = parse_chapter_time(str(t))
        else:
            continue
        if not label:
            continue
        chapters.append({"t": format_chapter_time(start), "start_sec": round(start, 3), "label": label})
    chapters.sort(key=lambda c: c["start_sec"])
    if chapters:
        chapters[0]["start_sec"] = 0.0
        chapters[0]["t"] = "0:00"
    return chapters


# ``studio init`` scaffolds every shot with a placeholder title ("Scene 7" / "Beat 7"),
# and that placeholder used to win over the text_stamp the author actually wrote --
# which is how published episodes ended up with "Scene N" / "Part N" key moments.
# A title that is still the scaffold's is treated as absent.
_PLACEHOLDER_TITLE_RE = re.compile(r"^(?:scene|beat|part)\s*0*(\d+)$", re.I)


def shot_chapter_label(shot) -> str:
    """The chapter label for one shot: a real title, else its text_stamp, else the placeholder."""
    title = (getattr(shot, "title", "") or "").strip()
    stamp = (getattr(shot, "text_stamp", "") or "").strip()
    m = _PLACEHOLDER_TITLE_RE.match(title)
    is_placeholder = bool(m) and str(m.group(1)) == str(getattr(shot, "id", ""))
    if title and not is_placeholder:
        return title
    return stamp or title or f"Part {getattr(shot, 'id', '')}"


def default_chapters(manifest: Manifest, *, min_chapter_sec: float = MIN_CHAPTER_SEC) -> List[Dict[str, Any]]:
    """Chapters from shot start_sec + shot title.

    Adjacent shots that share a title stay in one chapter; a shot that would open
    a chapter shorter than ``min_chapter_sec`` is folded into the previous one
    (YouTube drops the whole key-moment list when any chapter is too short).
    The first chapter is always 0:00."""
    if not manifest.clips:
        return []
    if any(s.start_sec is None for s in manifest.clips):
        manifest.recompute_timeline()
    head = preroll_sec(manifest)  # the silent head shifts every timestamp but 0:00
    total = manifest.total_duration() + head
    chapters: List[Dict[str, Any]] = []
    for shot in manifest.clips:
        label = shot_chapter_label(shot)
        start = float(shot.start_sec or 0.0) + head
        if chapters:
            prev = chapters[-1]
            if prev["label"] == label:
                continue
            if start - prev["start_sec"] < min_chapter_sec:
                continue
        chapters.append({"t": format_chapter_time(start), "start_sec": round(start, 3), "label": label})
    if chapters:
        chapters[0]["start_sec"] = 0.0
        chapters[0]["t"] = "0:00"
    # the closing chapter must also reach the minimum length
    while len(chapters) > 1 and total - chapters[-1]["start_sec"] < min_chapter_sec:
        chapters.pop()
    return chapters


def parse_chapters_from_text(text: str) -> List[Dict[str, Any]]:
    """Pull the timestamp block out of a description.  Only a contiguous block that
    opens with ``0:00`` counts; returns [] when there are fewer than two lines."""
    if not text:
        return []
    lines = text.splitlines()
    for i, line in enumerate(lines):
        m = _CHAPTER_LINE_RE.match(line)
        if not m or parse_chapter_time(m.group(1)) != 0.0:
            continue
        block: List[Dict[str, Any]] = []
        for candidate in lines[i:]:
            mm = _CHAPTER_LINE_RE.match(candidate)
            if not mm:
                break
            start = parse_chapter_time(mm.group(1))
            block.append({"t": format_chapter_time(start), "start_sec": round(start, 3), "label": mm.group(2)})
        if len(block) >= 2:
            return block
    return []


def _replace_chapter_block(text: str, chapters: List[Dict[str, Any]]) -> str:
    """Swap the timestamp lines that follow a ``CHAPTERS`` heading for ``chapters``."""
    if not chapters:
        return text
    lines = text.split("\n")
    for i, line in enumerate(lines):
        if "CHAPTERS" not in line.upper():
            continue
        j = i + 1
        while j < len(lines) and _CHAPTER_LINE_RE.match(lines[j]):
            j += 1
        if j == i + 1:
            continue
        return "\n".join(lines[: i + 1] + chapter_lines(chapters) + lines[j:])
    return text


# ---------------------------------------------------------------------------
# Paths, probes, sources
# ---------------------------------------------------------------------------

def _project_relative(project_dir: str, path: Optional[str]) -> str:
    """Turn an absolute path inside the project, or a repo-root relative path that
    points into the project, into a project relative one.  Anything else is kept."""
    if not path:
        return ""
    project_dir = os.path.abspath(project_dir)
    if os.path.isabs(path):
        rel = os.path.relpath(path, project_dir)
        return path if rel.startswith("..") else rel
    try:
        repo_prefix = os.path.relpath(project_dir, REPO_ROOT)
    except ValueError:  # different drive on Windows
        repo_prefix = ".."
    if not repo_prefix.startswith("..") and path.startswith(repo_prefix + "/"):
        return path[len(repo_prefix) + 1:]
    # ledger paths written when the project lived elsewhere (projects/<slug>/... or a
    # different profile folder): anything after "/<slug>/" is project relative
    marker = "/" + os.path.basename(project_dir) + "/"
    if marker in "/" + path:
        return ("/" + path).split(marker, 1)[1]
    return path


def _pick_existing(project_dir: str, *pairs: Tuple[str, Any]) -> Tuple[str, str]:
    """Like ``_first`` for file references: prefer the first candidate that exists
    on disk, otherwise the first non-empty one (so the warning names it)."""
    first_named: Tuple[str, str] = ("", "")
    for name, value in pairs:
        if not _has_value(value):
            continue
        rel = _project_relative(project_dir, str(value).strip())
        if not first_named[0]:
            first_named = (rel, name)
        if os.path.isfile(resolve_asset_path(project_dir, rel)):
            return rel, name
    return first_named


def _repo_relative(project_dir: str, rel_or_abs: str) -> str:
    """Ledger convention: paths relative to the repo root when the file lives inside it."""
    if not rel_or_abs:
        return ""
    absolute = resolve_asset_path(project_dir, rel_or_abs)
    rel = os.path.relpath(absolute, REPO_ROOT)
    return absolute if rel.startswith("..") else rel


def guess_master_video(project_dir: str) -> str:
    """Project relative path of the most likely master, or '' when none exists."""
    project_dir = os.path.abspath(project_dir)
    for rel in _MASTER_CANDIDATES:
        if os.path.isfile(os.path.join(project_dir, rel)):
            return rel
    candidates = []
    for path in glob.glob(os.path.join(project_dir, "out", "*.mp4")):
        name = os.path.basename(path).lower()
        if any(skip in name for skip in ("raw", "stitched", "pilot", "visual", "test", "preview")):
            continue
        if "master" in name or "final" in name:
            candidates.append(path)
    if not candidates:
        return ""
    candidates.sort(key=lambda p: os.path.getmtime(p), reverse=True)
    return os.path.relpath(candidates[0], project_dir)


def _probe_video(path: str) -> Dict[str, Any]:
    cmd = [
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=width,height:format=duration",
        "-of", "json", path,
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    except FileNotFoundError:
        print("[!] ffprobe not found; master duration/resolution left blank")
        return {}
    if res.returncode != 0:
        print(f"[!] ffprobe failed on {path}: {res.stderr.strip()[:200]}")
        return {}
    try:
        data = json.loads(res.stdout or "{}")
        stream = (data.get("streams") or [{}])[0]
        width = int(stream.get("width") or 0)
        height = int(stream.get("height") or 0)
        duration = float((data.get("format") or {}).get("duration") or 0.0)
    except (ValueError, TypeError, IndexError):
        return {}
    return {"duration_sec": round(duration, 2), "width": width, "height": height,
            "resolution": f"{width}x{height}" if width and height else ""}


def _sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _load_legacy_metadata(project_dir: str) -> Dict[str, Any]:
    path = os.path.join(project_dir, LEGACY_METADATA_FILE)
    if not os.path.isfile(path):
        return {}
    try:
        data = _read_json(path)
    except (OSError, ValueError) as exc:
        print(f"[!] legacy {LEGACY_METADATA_FILE} unreadable, ignored: {exc}")
        return {}
    return data if isinstance(data, dict) else {}


def _ledger_entry(project_slug: str, ledger_path: Optional[str] = None) -> Dict[str, Any]:
    if not project_slug:
        return {}
    entries = _ledger.load_ledger(ledger_path or _ledger.LEDGER_PATH)
    for entry in entries:
        if isinstance(entry, dict) and entry.get("project_slug") == project_slug:
            return entry
    return {}


def _profile_from_path(project_dir: str) -> str:
    """projects/<publish_profile>/<slug> is the repo convention."""
    parent = os.path.basename(os.path.dirname(os.path.abspath(project_dir)))
    from studio.channel_config import is_channel_key
    return parent if is_channel_key(parent) else ""


def _publication_state(project_dir: str) -> Dict[str, Any]:
    """video_id / video_url / published_at / status that an earlier publish recorded."""
    pub_dir = os.path.join(os.path.abspath(project_dir), PUBLISH_DIR)
    state: Dict[str, Any] = {}
    meta_path = os.path.join(pub_dir, METADATA_FILE)
    if os.path.isfile(meta_path):
        try:
            meta = _read_json(meta_path)
        except (OSError, ValueError):
            meta = {}
        if isinstance(meta, dict):
            for key in ("video_id", "video_url", "published_at"):
                if _has_value(meta.get(key)):
                    state[key] = meta[key]
            if _has_value(meta.get("publication_status")):
                state["status"] = meta["publication_status"]
    pub_path = os.path.join(pub_dir, PUBLICATION_FILE)
    if os.path.isfile(pub_path):
        try:
            pub = _read_json(pub_path)
        except (OSError, ValueError):
            pub = {}
        if isinstance(pub, dict):
            for key in ("video_id", "video_url", "published_at", "status"):
                if _has_value(pub.get(key)):
                    state[key] = pub[key]
    return state


def _generate_description(manifest: Manifest, project_dir: str, title: str, chapters: List[Dict[str, Any]]) -> str:
    """Fallback body from studio.seo, with its per-shot timestamp block replaced by
    the merged chapters (seo still counts clip durations one by one).

    seo writes straight to the real publish/description_en.txt (the path it prints
    therefore exists); build_publish_package rewrites that file right after with
    the merged chapter block and the dash cleanup."""
    draft = copy.deepcopy(manifest)
    draft.title = title
    out_path = os.path.join(os.path.abspath(project_dir), PUBLISH_DIR, DESCRIPTION_FILE)
    content = generate_youtube_description(draft, out_path=out_path)
    return _replace_chapter_block(content, chapters)


# ---------------------------------------------------------------------------
# Package
# ---------------------------------------------------------------------------

def _related_video_allowed(profile: str) -> bool:
    """A channel's explicit false policy cannot be overridden by package inputs."""
    configuration = get_channel_config(profile) if profile else None
    companion = (configuration or {}).get("companion_short")
    return not (isinstance(companion, dict) and companion.get("link_related_video") is False)


def load_publish_package(project_dir: str, *, strict: bool = True) -> Dict[str, Any]:
    """Read publish/youtube_metadata.json plus its text files.

    Adds in-memory keys ``description`` (text), ``pinned_comment`` (text),
    ``publication`` (publication.json) and ``_publish_dir``.  With ``strict``
    a missing package raises FileNotFoundError; otherwise {} comes back."""
    project_dir = os.path.abspath(project_dir)
    pub_dir = os.path.join(project_dir, PUBLISH_DIR)
    meta_path = os.path.join(pub_dir, METADATA_FILE)
    if not os.path.isfile(meta_path):
        if strict:
            raise FileNotFoundError(
                f"{meta_path} not found. Run `python3 -m studio publish {project_dir}` first."
            )
        return {}
    try:
        meta = _read_json(meta_path)
    except (OSError, ValueError) as exc:
        if strict:
            raise ValueError(f"{meta_path} is unreadable: {exc}") from exc
        print(f"[!] {meta_path} unreadable, rebuilding without it: {exc}")
        return {}
    if not isinstance(meta, dict):
        if strict:
            raise ValueError(f"{meta_path} must hold a JSON object")
        print(f"[!] {meta_path} does not hold a JSON object, rebuilding without it")
        return {}

    related_enabled = _related_video_allowed(str(meta.get("publish_profile") or ""))
    meta["related_video_enabled"] = related_enabled
    if not related_enabled:
        meta.pop("related_video_id", None)
        meta.pop("related_video_url", None)

    desc_rel = meta.get("description_file") or f"{PUBLISH_DIR}/{DESCRIPTION_FILE}"
    desc_path = resolve_asset_path(project_dir, desc_rel)
    if os.path.isfile(desc_path):
        meta["description"] = _read_text(desc_path)

    if not _has_value(meta.get("tags")):
        tags_path = os.path.join(pub_dir, TAGS_FILE)
        if os.path.isfile(tags_path):
            meta["tags"] = _normalize_tags(_read_text(tags_path))

    pinned_rel = meta.get("pinned_comment_file") or f"{PUBLISH_DIR}/{PINNED_FILE}"
    pinned_path = resolve_asset_path(project_dir, pinned_rel)
    if os.path.isfile(pinned_path):
        meta["pinned_comment"] = _read_text(pinned_path).rstrip("\n")

    pub_path = os.path.join(pub_dir, PUBLICATION_FILE)
    if os.path.isfile(pub_path):
        try:
            meta["publication"] = _read_json(pub_path)
            if not related_enabled and isinstance(meta["publication"], dict):
                meta["publication"].pop("related_video_id", None)
                meta["publication"].pop("related_video_url", None)
        except (OSError, ValueError) as exc:
            print(f"[!] {pub_path} unreadable: {exc}")
    meta["_publish_dir"] = pub_dir
    return meta


def _resolve_parent_video_id(project_dir: str, slug: str, m_extra: Dict[str, Any]) -> Tuple[str, str]:
    """Find the published YouTube video_id of a companion Short's parent long-form episode."""
    parent_slug = str(m_extra.get("parent_project_slug") or "").strip()
    if not parent_slug and slug.endswith("-short"):
        parent_slug = slug[:-6]
    if not parent_slug:
        return "", ""
    sibling_dir = os.path.join(os.path.dirname(os.path.abspath(project_dir)), parent_slug)
    for rel in (os.path.join(PUBLISH_DIR, PUBLICATION_FILE), os.path.join(PUBLISH_DIR, METADATA_FILE)):
        cand = os.path.join(sibling_dir, rel)
        if os.path.isfile(cand):
            try:
                data = _read_json(cand)
                vid = str(data.get("video_id") or data.get("youtube_video_id") or "").strip()
                if vid:
                    return vid, f"parent_project:{parent_slug}"
            except Exception:
                pass
    entry = _ledger_entry(parent_slug)
    vid = str(entry.get("youtube_video_id") or entry.get("video_id") or "").strip()
    if not vid:
        # Older rows carry only the watch URL (public_url / url), no bare id.
        for key in ("public_url", "url"):
            vid = _video_id_from_url(str(entry.get(key) or ""))
            if vid:
                break
    if vid:
        return vid, f"ledger:{parent_slug}"
    return "", ""


def build_publish_package(
    manifest: Manifest,
    project_dir: str,
    *,
    title: Optional[str] = None,
    description: Optional[str] = None,
    tags: Optional[Any] = None,
    chapters: Optional[Any] = None,
    thumbnail: Optional[str] = None,
    profile: Optional[str] = None,
    primary_query: Optional[str] = None,
    secondary_queries: Optional[Any] = None,
    pinned_comment: Optional[str] = None,
    schedule: Optional[str] = None,
    related_video: Optional[str] = None,
    overwrite: bool = False,
    min_chapter_sec: float = MIN_CHAPTER_SEC,
    auto_expand_tags: bool = True,
    fix_thumbnail: bool = False,
) -> Dict[str, Any]:
    """Write publish/{youtube_metadata.json, title.txt, description_en.txt, tags.txt[, pinned_comment.txt]}.

    ``schedule``: a release time for ``parse_schedule``, ``"none"`` to drop the one on file;
    None keeps the existing package's schedule.
    ``min_chapter_sec`` only shapes the shot-derived fallback chapters (see
    ``default_chapters``); 0 keeps every title change.  With ``overwrite=True``
    the description the rebuild replaces is kept as description_en.prev.txt and
    every field that fell back to a generated default is listed as a warning.

    Returns the metadata dict; the extra key ``_build`` holds ``files``,
    ``sources`` (where each field came from), ``warnings`` and ``dash_fixes``."""
    project_dir = os.path.abspath(project_dir)
    pub_dir = os.path.join(project_dir, PUBLISH_DIR)
    os.makedirs(pub_dir, exist_ok=True)
    slug = manifest.project_slug or os.path.basename(project_dir)
    print(f"[*] Building publish package for {slug} -> {pub_dir}")

    existing: Dict[str, Any] = {}
    previous_desc = ""
    if overwrite:
        if os.path.isfile(os.path.join(pub_dir, METADATA_FILE)):
            print("[!] overwrite=True: the existing publish package is not used as a source")
        desc_path = os.path.join(pub_dir, DESCRIPTION_FILE)
        if os.path.isfile(desc_path):
            try:
                previous_desc = _read_text(desc_path)
            except OSError as exc:
                print(f"[!] could not read the old {DESCRIPTION_FILE}: {exc}")
    else:
        existing = load_publish_package(project_dir, strict=False)
    state = _publication_state(project_dir)
    legacy = _load_legacy_metadata(project_dir)
    if legacy:
        print(f"[*] Found legacy {LEGACY_METADATA_FILE}, migrating its fields")
    seo = dict(manifest.seo_metadata or {})
    m_extra = dict(getattr(manifest, "extra", None) or {})
    pub_cfg = dict(manifest.publish or {})
    ledger_entry = _ledger_entry(slug)

    sources: Dict[str, str] = {}
    warnings: List[str] = []
    dash_fixes = 0

    # ---- title
    title_v, sources["title"] = _first(
        ("explicit", title), ("publish_json", existing.get("title")), ("legacy_json", legacy.get("title")),
        ("manifest.seo_metadata", seo.get("title")), ("manifest.title", manifest.title),
        ("ledger", ledger_entry.get("title")), ("project_slug", _humanize_slug(slug)),
    )
    title_v, n = strip_dashes(str(title_v).strip())
    dash_fixes += n

    # ---- queries / profile
    pq, sources["primary_query"] = _first(
        ("explicit", primary_query), ("publish_json", existing.get("primary_query")),
        ("legacy_json", legacy.get("primary_query")), ("manifest.seo_metadata", seo.get("primary_query")),
        ("manifest", m_extra.get("primary_query")), ("ledger", ledger_entry.get("primary_query")),
    )
    pq = str(pq or "").strip()
    sq_raw, sources["secondary_queries"] = _first(
        ("explicit", secondary_queries), ("publish_json", existing.get("secondary_queries")),
        ("legacy_json", legacy.get("secondary_queries")), ("manifest.seo_metadata", seo.get("secondary_queries")),
        ("manifest", m_extra.get("secondary_queries")), ("ledger", ledger_entry.get("secondary_queries")),
    )
    sq = _normalize_queries(sq_raw)
    profile_v, sources["publish_profile"] = _first(
        ("explicit", profile), ("publish_json", existing.get("publish_profile")),
        ("manifest.publish", pub_cfg.get("profile")), ("ledger", ledger_entry.get("channel_profile")),
        ("project_path", _profile_from_path(project_dir)),
    )
    profile_v = str(profile_v or "").strip()

    # ---- related video (for companion 9:16 Shorts linking to the main 16:9 long video)
    is_short = (
        getattr(manifest, "aspect_ratio", "16:9") == "9:16"
        or str(m_extra.get("format") or "").lower() == "short"
        or slug.endswith("-short")
    )
    related_enabled = _related_video_allowed(profile_v)
    related_vid = ""
    if not related_enabled:
        sources["related_video_id"] = "channel.companion_short.link_related_video=false"
        if _has_value(related_video) and str(related_video).strip().lower() not in ("none", "null"):
            warnings.append(f"--related-video is disabled for channel {profile_v}; the explicit value was not linked")
    else:
        rel_raw, rel_src = _first(
            ("explicit", related_video),
            ("publish_json", existing.get("related_video_id") or existing.get("related_video_url")),
            ("manifest.publish", pub_cfg.get("related_video_id") or pub_cfg.get("related_video")),
            ("manifest", m_extra.get("related_video_id") or m_extra.get("related_video")),
            ("manifest.seo_metadata", seo.get("related_video_id")),
            ("ledger", ledger_entry.get("related_video_id")),
        )
        if _has_value(rel_raw):
            rel_str = str(rel_raw).strip()
            if rel_str.lower() not in ("none", "null"):
                related_vid = _video_id_from_url(rel_str) or rel_str
                sources["related_video_id"] = rel_src
        elif is_short:
            auto_vid, auto_src = _resolve_parent_video_id(project_dir, slug, m_extra)
            if auto_vid:
                related_vid = auto_vid
                sources["related_video_id"] = auto_src

    # ---- tags
    tags_raw, sources["tags"] = _first(
        ("explicit", tags), ("publish_json", existing.get("tags")), ("legacy_json", legacy.get("tags")),
        ("manifest.seo_metadata", seo.get("keywords")), ("ledger", ledger_entry.get("tags")),
    )
    tags_v, n = _clean_list(_normalize_tags(tags_raw))
    dash_fixes += n

    if auto_expand_tags and _tags_budget(tags_v) < 380 and (pq or title_v):
        mech = str(getattr(manifest, "scientific_mechanism", "") or m_extra.get("scientific_mechanism") or seo.get("scientific_mechanism") or ledger_entry.get("scientific_mechanism") or "")
        cluster_v = str(getattr(manifest, "cluster", "") or m_extra.get("cluster") or seo.get("cluster") or ledger_entry.get("cluster") or "")
        cur_budget = _tags_budget(tags_v)
        pyramid_tags = build_tag_pyramid(
            primary_query=pq or title_v,
            secondary_queries=sq,
            scientific_mechanism=mech,
            existing_keywords=tags_v,
            cluster=cluster_v,
        )
        new_budget = calculate_tags_budget(pyramid_tags)
        if new_budget > cur_budget:
            print(f"[*] Tags expanded from {cur_budget} to {new_budget}/500 chars via 4-layer pyramid")
            tags_v = pyramid_tags
            sources["tags"] = f"{sources['tags']}+pyramid"


    # ---- chapters (explicit > block inside the package description > package json
    #      > legacy json > parsed from the description we will use > shots)
    desc_v, sources["description"] = _first(
        ("explicit", description), ("publish_json", existing.get("description")),
        ("legacy_json", legacy.get("description")), ("manifest.seo_metadata", seo.get("description")),
    )
    chapters_raw, sources["chapters"] = _first(("explicit", chapters))
    chapters_v = normalize_chapters(chapters_raw) if chapters_raw else []
    if not chapters_v and sources["description"] == "publish_json":
        # description_en.txt is what yt_cdp.mjs types into Studio: a block the operator
        # edited there is the truth, the json copy follows it
        chapters_v = parse_chapters_from_text(str(desc_v))
        if chapters_v:
            sources["chapters"] = "description_text"
            json_copy = normalize_chapters(existing.get("chapters")) if existing.get("chapters") else []
            if json_copy and [(c["t"], c["label"]) for c in json_copy] != [(c["t"], c["label"]) for c in chapters_v]:
                print(f"[*] chapters re-synced from {DESCRIPTION_FILE} (the json copy differed)")
    if not chapters_v:
        chapters_raw, sources["chapters"] = _first(
            ("publish_json", existing.get("chapters")), ("legacy_json", legacy.get("chapters")),
        )
        chapters_v = normalize_chapters(chapters_raw) if chapters_raw else []
    if not chapters_v and desc_v:
        chapters_v = parse_chapters_from_text(str(desc_v))
        if chapters_v:
            sources["chapters"] = "description_text"
    if not chapters_v:
        chapters_v = default_chapters(manifest, min_chapter_sec=min_chapter_sec)
        sources["chapters"] = "shots"
    for ch in chapters_v:
        ch["label"], n = strip_dashes(ch["label"])
        dash_fixes += n

    # ---- description
    if not desc_v:
        desc_v = _generate_description(manifest, project_dir, title_v, chapters_v)
        sources["description"] = "studio.seo"
    desc_v, n = strip_dashes(str(desc_v).rstrip("\n"))
    dash_fixes += n

    # ---- pinned comment
    pinned_v, sources["pinned_comment"] = _first(
        ("explicit", pinned_comment), ("publish_json", existing.get("pinned_comment")),
        ("legacy_json", legacy.get("pinned_comment")),
    )
    if pinned_v:
        pinned_v, n = strip_dashes(str(pinned_v).rstrip("\n"))
        dash_fixes += n

    # ---- thumbnail / master
    default_thumb = f"{PUBLISH_DIR}/{THUMBNAIL_FILE}"
    if _has_value(thumbnail):
        thumb_v, sources["thumbnail"] = _project_relative(project_dir, str(thumbnail).strip()), "explicit"
    else:
        thumb_v, sources["thumbnail"] = _pick_existing(
            project_dir,
            ("publish_json", existing.get("thumbnail")), ("legacy_json", legacy.get("cover_file")),
            ("ledger", ledger_entry.get("cover_file")),
            ("publish_dir", default_thumb if os.path.isfile(os.path.join(pub_dir, THUMBNAIL_FILE)) else ""),
        )
    master_v, sources["master_video"] = _pick_existing(
        project_dir,
        ("publish_json", existing.get("master_video")), ("ledger", ledger_entry.get("video_master")),
        ("out_dir", guess_master_video(project_dir)),
    )

    # ---- flags
    language = _normalize_language(_first(("publish_json", existing.get("language")), ("legacy_json", legacy.get("language")))[0])
    privacy = str(_first(("publish_json", existing.get("privacy")), ("legacy_json", legacy.get("privacy")))[0] or DEFAULT_PRIVACY).lower()
    if privacy not in _PRIVACY_RADIO:
        warnings.append(f"privacy {privacy!r} is not public/unlisted/private; using {DEFAULT_PRIVACY}")
        privacy = DEFAULT_PRIVACY
    category = str(_first(("publish_json", existing.get("category")), ("legacy_json", legacy.get("category")))[0] or DEFAULT_CATEGORY)
    made_for_kids, _ = _first_bool(False, ("publish_json", existing.get("made_for_kids")), ("legacy_json", legacy.get("made_for_kids")))
    # Policy (2026-10-23): stickman non-fiction channels do not declare altered/synthetic AI content.
    # Do not inherit stale true from older publish packages; only an explicit False/True bool in
    # a freshly written package would apply if we later add a CLI override.
    ai_disclosure, _ = _first_bool(False)
    schedule_v: Optional[Dict[str, Any]] = None
    if schedule is not None:
        if str(schedule).strip().lower() not in ("", "none"):
            schedule_v = parse_schedule(str(schedule))
        sources["schedule"] = "explicit"
    elif isinstance(existing.get("schedule"), dict) and existing["schedule"].get("at"):
        schedule_v = dict(existing["schedule"])
        sources["schedule"] = "publish_json"

    # ---- warnings (YouTube hard limits and obvious gaps)
    if len(title_v) > YT_TITLE_MAX:
        warnings.append(f"title is {len(title_v)} chars, YouTube caps it at {YT_TITLE_MAX}")
    if len(desc_v) > YT_DESCRIPTION_MAX:
        warnings.append(f"description is {len(desc_v)} chars, YouTube caps it at {YT_DESCRIPTION_MAX}")
    budget = _tags_budget(tags_v)
    if budget > YT_TAGS_TOTAL_MAX:
        warnings.append(f"tags need {budget} chars, YouTube caps the list at {YT_TAGS_TOTAL_MAX}")
    if not tags_v:
        warnings.append("no tags")
    if not is_short and len(chapters_v) < YT_MIN_CHAPTERS:
        warnings.append(f"only {len(chapters_v)} chapters; YouTube needs at least {YT_MIN_CHAPTERS} for key moments")
    if is_short and related_enabled and not related_vid:
        warnings.append("companion Short has no related_video_id and no parent could be resolved "
                        "(slug / manifest parent_project_slug / ledger); pass --related-video "
                        "<LONG_VIDEO_ID_OR_URL> after the main long video is uploaded -- not guessed")
    if not pq:
        warnings.append("primary_query is empty (ledger collision check will be blind)")
    if not profile_v:
        warnings.append("publish_profile is empty; pass --profile")
    if not thumb_v and not is_short:
        warnings.append(f"no thumbnail; drop one at {default_thumb} or pass --thumbnail")
    elif thumb_v and not os.path.isfile(resolve_asset_path(project_dir, thumb_v)):
        warnings.append(f"thumbnail {thumb_v} does not exist on disk")
    elif thumb_v:
        thumb_disk = resolve_asset_path(project_dir, thumb_v)
        t_qa = inspect_thumbnail(thumb_disk)
        if not t_qa.passed and fix_thumbnail:
            _, fixes = _fix_thumbnail(thumb_disk)
            print(f"[*] Thumbnail auto-fixed: {', '.join(fixes)}")
            t_qa = inspect_thumbnail(thumb_disk)
        if not t_qa.passed:
            for err in t_qa.errors:
                warnings.append(f"thumbnail QA error: {err}")
        for w in t_qa.warnings:
            warnings.append(f"thumbnail QA warning: {w}")

    if not master_v:
        warnings.append("no master video found under out/")
    elif not os.path.isfile(resolve_asset_path(project_dir, master_v)):
        warnings.append(f"master video {master_v} does not exist on disk")
    if schedule_v and datetime.fromisoformat(schedule_v["at"]) <= datetime.now(timezone.utc):
        warnings.append(f"schedule {schedule_v['at']} is in the past; pass --schedule again or --schedule none")
    if dash_fixes:
        warnings.append(f"replaced {dash_fixes} em/en dashes in publish copy")

    # ---- Triple Match check (Title, Description, Tags)
    if pq:
        pq_norm = pq.strip().lower()
        title_norm = title_v.lower()
        desc_start = desc_v[:300].lower()
        top_tags = [t.lower() for t in tags_v[:3]]
        in_title = pq_norm in title_norm
        in_desc = pq_norm in desc_start
        in_tags = any(pq_norm == t for t in top_tags)
        if not (in_title and in_desc and in_tags):
            missing_parts = []
            if not in_title:
                missing_parts.append("Title")
            if not in_desc:
                missing_parts.append("Description (first 300 chars)")
            if not in_tags:
                missing_parts.append("Tags (top 3)")
            warnings.append(f"Triple Match incomplete: primary_query '{pq}' missing from {', '.join(missing_parts)}")

    if overwrite:
        generated = [k for k, v in sources.items() if v in ("studio.seo", "shots", "project_slug")]
        if generated:
            warnings.append(
                "overwrite=True rebuilt " + ", ".join(f"{k} from {sources[k]}" for k in generated)
                + "; hand-written copy in the old package was not reused"
            )

    # ---- assemble
    meta: Dict[str, Any] = {
        "project_slug": slug,
        "title": title_v,
        "description_file": f"{PUBLISH_DIR}/{DESCRIPTION_FILE}",
        "tags": tags_v,
        "language": language,
        "privacy": privacy,
        "made_for_kids": made_for_kids,
        "category": category,
        "publish_profile": profile_v,
        "thumbnail": thumb_v,
        "master_video": master_v,
        "primary_query": pq,
        "secondary_queries": sq,
        "chapters": [{"t": ch["t"], "label": ch["label"]} for ch in chapters_v],
        "ai_content_disclosure": ai_disclosure,
        "related_video_enabled": related_enabled,
        "publication_status": str(state.get("status") or "DRAFT"),
    }
    if related_vid:
        meta["related_video_id"] = related_vid
        meta["related_video_url"] = f"https://youtu.be/{related_vid}"
    if pinned_v:
        meta["pinned_comment_file"] = f"{PUBLISH_DIR}/{PINNED_FILE}"
    if schedule_v:
        meta["schedule"] = schedule_v
    for key in _CARRY_KEYS:
        value, _ = _first(
            ("publish_json", existing.get(key)),
            ("legacy_json", legacy.get(key)),
            ("manifest", m_extra.get(key)),
            ("manifest.seo_metadata", seo.get(key)),
            ("ledger", ledger_entry.get(key)),
        )
        if _has_value(value):
            meta[key] = value
    for key in ("video_id", "video_url", "published_at"):
        if _has_value(state.get(key)):
            meta[key] = state[key]
    meta["updated_at"] = _now_iso()

    # ---- write
    if overwrite and previous_desc and previous_desc.rstrip("\n") != desc_v:
        prev_path = _write_text(os.path.join(pub_dir, DESCRIPTION_PREV_FILE), previous_desc.rstrip("\n"))
        print(f"[*] previous description kept at {prev_path}")
    files = {
        "metadata": _write_json(os.path.join(pub_dir, METADATA_FILE), meta),
        "title": _write_text(os.path.join(pub_dir, TITLE_FILE), title_v),
        "description": _write_text(os.path.join(pub_dir, DESCRIPTION_FILE), desc_v),
        "tags": _write_text(os.path.join(pub_dir, TAGS_FILE), "\n".join(tags_v)),
    }
    if pinned_v:
        files["pinned_comment"] = _write_text(os.path.join(pub_dir, PINNED_FILE), pinned_v)
    else:
        stale = os.path.join(pub_dir, PINNED_FILE)
        if os.path.isfile(stale) and overwrite:
            os.remove(stale)
            print(f"[*] removed stale {stale}")

    for name, path in files.items():
        print(f"[+] {name}: {path}")
    print(f"[*] sources: " + ", ".join(f"{k}={v}" for k, v in sources.items() if v))
    for warning in warnings:
        print(f"[!] {warning}")

    meta["_build"] = {
        "publish_dir": pub_dir,
        "files": files,
        "sources": sources,
        "warnings": warnings,
        "dash_fixes": dash_fixes,
        "description": desc_v,
        "pinned_comment": pinned_v or "",
    }
    return meta


# ---------------------------------------------------------------------------
# Publication result
# ---------------------------------------------------------------------------

def _video_id_from_url(url: str) -> str:
    m = re.search(r"(?:youtu\.be/|[?&]v=|/shorts/|/live/)([A-Za-z0-9_-]{6,})", url or "")
    return m.group(1) if m else ""


def _resolve_channel(channel: Optional[Dict[str, Any]], profile: str) -> Dict[str, str]:
    """Merge the caller's channel facts over registry/channels/<profile>.json."""
    info = {"id": "", "name": "", "handle": "", "profile": profile or ""}
    cfg = get_channel_config(profile) if profile else None
    if cfg:
        cid = str(cfg.get("channel_id") or "")
        if not cid.startswith("UC"):
            cid = str(cfg.get("youtube_channel_id") or "")
        info["id"] = cid if cid.startswith("UC") else ""
        info["name"] = str(cfg.get("channel_name") or "")
        handle = str(cfg.get("handle") or "")
        if not handle:
            m = re.search(r"/(@[^/?#]+)", str(cfg.get("channel_url") or ""))
            handle = m.group(1) if m else ""
        info["handle"] = handle
    channel = channel or {}
    for target, keys in (
        ("id", ("id", "channel_id", "youtube_channel_id")),
        ("name", ("name", "channel_name", "youtube_channel_name")),
        ("handle", ("handle", "channel_handle", "youtube_channel_handle")),
        ("profile", ("profile", "publish_profile", "channel_profile")),
    ):
        for key in keys:
            if _has_value(channel.get(key)):
                info[target] = str(channel[key]).strip()
                break
    if info["handle"] and not info["handle"].startswith("@"):
        info["handle"] = "@" + info["handle"]
    return info


def record_publish_result(
    project_dir: str,
    *,
    video_id: str,
    video_url: str,
    channel: Optional[Dict[str, Any]],
    published_at: Optional[str] = None,
    status: str = "PUBLISHED",
    notes: Optional[str] = None,
    ledger_path: Optional[str] = None,
    auto_backup: bool = False,
    purge_videos: bool = True,
) -> Dict[str, Any]:
    """Persist the upload result: publish/publication.json, the status fields in
    youtube_metadata.json, and the registry ledger entry (via ledger.record_publication).

    ``channel`` may carry id / name / handle (any of the ledger spellings); gaps
    are filled from registry/channels/<publish_profile>.json.  ``ledger_path``
    redirects the ledger write (smoke runs must not touch the real registry).

    Without ``published_at`` the timestamp already on file for the same
    ``video_id`` (publication.json / youtube_metadata.json, then the ledger row)
    is kept, so re-recording a typo fix does not move the publish time; only a
    first record, or a new video_id, is stamped with now.

    Upload facts are recorded before cleanup. Local audio/video (including the
    master) is removed by default after a PUBLISHED/SCHEDULED result reaches the
    ledger. Cloud backup is a separate explicitly requested ``studio backup``
    operation; the retired ``auto_backup=True`` option is rejected before writes.
    """
    if auto_backup:
        raise ValueError("Publishing no longer runs cloud backup; use the independent `python3 -m studio backup PROJECT` command when explicitly requested")
    project_dir = os.path.abspath(project_dir)
    meta = load_publish_package(project_dir)
    pub_dir = meta["_publish_dir"]

    video_id = (video_id or "").strip() or _video_id_from_url(video_url)
    video_url = (video_url or "").strip() or (f"https://youtu.be/{video_id}" if video_id else "")
    if not video_id:
        raise ValueError("record_publish_result needs a video_id or a YouTube URL that contains one")
    schedule = meta.get("schedule") if isinstance(meta.get("schedule"), dict) else None
    if schedule and status == "PUBLISHED":
        # a scheduled upload goes public at the scheduled instant, not when it was recorded
        status = "SCHEDULED"
        published_at = published_at or schedule.get("at")
    slug = str(meta.get("project_slug") or os.path.basename(project_dir))
    ledger_file = ledger_path or _ledger.LEDGER_PATH
    previous = _ledger_entry(slug, ledger_file)
    if not published_at:
        state = _publication_state(project_dir)
        if state.get("video_id") == video_id and _has_value(state.get("published_at")):
            published_at = str(state["published_at"])
        elif video_id in (previous.get("youtube_video_id"), previous.get("video_id")) and _has_value(previous.get("published_at")):
            published_at = str(previous["published_at"])
        if published_at:
            print(f"[*] published_at kept from the earlier record of {video_id}: {published_at}")
    published_at = published_at or _now_iso()
    profile = str(meta.get("publish_profile") or "")
    channel_info = _resolve_channel(channel, profile)

    master_rel = str(meta.get("master_video") or "")
    master_abs = resolve_asset_path(project_dir, master_rel) if master_rel else ""
    old_pub = meta.get("publication") if isinstance(meta.get("publication"), dict) else {}
    probe: Dict[str, Any] = {}
    sha = ""
    if master_abs and os.path.isfile(master_abs):
        probe = _probe_video(master_abs)
        print(f"[*] hashing master {master_abs}")
        sha = _sha256(master_abs)
    elif master_rel:
        sha = str(old_pub.get("video_sha256") or previous.get("video_sha256") or "")
        dur = old_pub.get("duration_sec") if old_pub.get("duration_sec") is not None else previous.get("duration_sec")
        res = str(old_pub.get("resolution") or previous.get("resolution") or "")
        if dur is not None or res:
            probe = {"duration_sec": dur, "resolution": res}
        if sha or dur:
            print(f"[*] master video {master_rel} already purged locally; preserved sha256/duration from prior record")
        else:
            print(f"[!] master video {master_rel} not on disk; duration/sha256 left blank")

    publication = {
        "video_id": video_id,
        "video_url": video_url,
        "status": status,
        "published_at": published_at,
        "channel": channel_info,
        "title": meta.get("title", ""),
        "publish_profile": profile,
        "privacy": meta.get("privacy", DEFAULT_PRIVACY),
        "master_video": master_rel,
        "video_sha256": sha,
        "duration_sec": probe.get("duration_sec"),
        "resolution": probe.get("resolution", ""),
        "thumbnail": meta.get("thumbnail", ""),
        "recorded_at": _now_iso(),
    }
    if meta.get("related_video_id"):
        publication["related_video_id"] = meta["related_video_id"]
        publication["related_video_url"] = f"https://youtu.be/{meta['related_video_id']}"
    if old_pub.get("backup"):
        publication["backup"] = old_pub["backup"]
    if notes:
        publication["notes"] = notes
    pub_path = _write_json(os.path.join(pub_dir, PUBLICATION_FILE), publication)
    print(f"[+] publication: {pub_path}")

    # status fields in the package itself (re-read the raw file so text-only keys stay out)
    meta_path = os.path.join(pub_dir, METADATA_FILE)
    raw = _read_json(meta_path)
    raw["related_video_enabled"] = meta["related_video_enabled"]
    if not meta["related_video_enabled"]:
        raw.pop("related_video_id", None)
        raw.pop("related_video_url", None)
    raw.update({
        "publication_status": status,
        "video_id": video_id,
        "video_url": video_url,
        "published_at": published_at,
        "updated_at": _now_iso(),
    })
    if notes:
        raw["notes"] = notes
    _write_json(meta_path, raw)
    print(f"[+] metadata: {meta_path} (publication_status={status})")

    # ledger
    manifest_theme = ""
    m_extra: Dict[str, Any] = {}
    m_seo: Dict[str, Any] = {}
    try:
        from studio.manifest import load_manifest
        m_obj = load_manifest(project_dir)
        manifest_theme = m_obj.theme
        m_extra = dict(getattr(m_obj, "extra", None) or {})
        m_seo = dict(getattr(m_obj, "seo_metadata", None) or {})
    except Exception as exc:  # the ledger entry is still worth writing without it
        print(f"[!] manifest unreadable while recording ({exc}); theme left blank")

    sci_mech = str(
        meta.get("scientific_mechanism")
        or m_extra.get("scientific_mechanism")
        or m_seo.get("scientific_mechanism")
        or previous.get("scientific_mechanism")
        or ""
    ).strip()
    cluster_val = str(
        meta.get("cluster")
        or m_extra.get("cluster")
        or m_seo.get("cluster")
        or previous.get("cluster")
        or "general"
    ).strip()
    narrative_type_val = str(
        meta.get("narrative_type")
        or m_extra.get("narrative_type")
        or m_seo.get("narrative_type")
        or previous.get("narrative_type")
        or ""
    ).strip()

    extra: Dict[str, Any] = {
        "published_at": published_at,
        "status": status,
        "public_url": video_url,
        "youtube_video_id": video_id,
        "youtube_channel_id": channel_info["id"],
        "youtube_channel_name": channel_info["name"],
        "youtube_channel_handle": channel_info["handle"],
        "generation_profile": previous.get("generation_profile") or profile,
        "video_master": _repo_relative(project_dir, master_rel) if master_rel else "",
        "video_sha256": sha,
        "cover_file": _repo_relative(project_dir, str(meta.get("thumbnail") or "")) if meta.get("thumbnail") else "",
        "duration_sec": probe.get("duration_sec"),
        "resolution": probe.get("resolution", ""),
        # the ledger row is the curated record; the manifest theme (an adapter constant
        # for storyboard projects) only fills a first publication
        "theme": previous.get("theme") or manifest_theme,
        "tags": list(meta.get("tags") or []),
        "language": meta.get("language", DEFAULT_LANGUAGE),
        "privacy": meta.get("privacy", DEFAULT_PRIVACY),
        "made_for_kids": bool(meta.get("made_for_kids", False)),
        "category": meta.get("category", DEFAULT_CATEGORY),
        "ai_content_disclosure": bool(meta.get("ai_content_disclosure", False)),
        "narrative_type": narrative_type_val,
        "related_video_id": str(meta.get("related_video_id") or ""),
    }
    # rows written by older tooling spell these url / video_id; ledger.record_publication
    # never drops keys, so keep the old spellings pointing at the same upload
    if "url" in previous:
        extra["url"] = video_url
    if "video_id" in previous:
        extra["video_id"] = video_id
    extra = {k: v for k, v in extra.items() if v not in (None, "")}
    # record_publication updates existing rows rather than deleting absent keys.
    # Explicit empty values prevent a forbidden or removed parent link resurfacing.
    related_id = str(meta.get("related_video_id") or "")
    extra["related_video_id"] = related_id
    extra["related_video_url"] = f"https://youtu.be/{related_id}" if related_id else ""
    _ledger.record_publication(
        slug,
        str(meta.get("title") or ""),
        str(meta.get("primary_query") or ""),
        list(meta.get("secondary_queries") or []),
        sci_mech,
        profile or str(previous.get("channel_profile") or ""),
        cluster=cluster_val,
        notes=str(notes or meta.get("notes") or previous.get("notes") or ""),
        path=ledger_file,
        extra=extra,
    )
    publication["ledger_path"] = ledger_file

    if purge_videos and str(status).upper() in ("PUBLISHED", "SCHEDULED"):
        from studio.cleanup import cleanup_project_media
        cleanup = cleanup_project_media(project_dir)
        publication["purge"] = {
            "purged_files": [item["path"] for item in cleanup["purged_files"]],
            "freed_bytes": cleanup["freed_bytes"],
            "failed_files": cleanup["failed_files"],
            "skipped_symlinks": cleanup["skipped_symlinks"],
            "thumbnails_created": cleanup["thumbnails_created"],
            "thumbnail_errors": cleanup["thumbnail_errors"],
        }
        print(f"[+] Reclaimed {cleanup['freed_bytes'] / (1024 * 1024):.1f} MB local SSD space "
              f"({len(cleanup['purged_files'])} project media files removed).")
    _write_json(os.path.join(pub_dir, PUBLICATION_FILE), publication)

    return publication


# ---------------------------------------------------------------------------
# YouTube Studio CDP steps
# ---------------------------------------------------------------------------

def studio_upload_url(channel_id: str = "") -> str:
    if channel_id and channel_id.startswith("UC"):
        return f"https://studio.youtube.com/channel/{channel_id}/videos/upload?d=ud"
    return "https://studio.youtube.com/"


def _utc_offset_label(offset: timedelta) -> str:
    """``-0700`` / ``+0530``: how Studio spells the profile's zone."""
    minutes = int(offset.total_seconds()) // 60
    hours, mins = divmod(abs(minutes), 60)
    return f"{'-' if minutes < 0 else '+'}{hours:02d}{mins:02d}"


def studio_schedule_slot(at: str, offset: timedelta = STUDIO_UTC_OFFSET) -> Dict[str, Any]:
    """Where the release instant ``at`` (ISO 8601 with an offset, as in the package's
    ``schedule.at``) lands in Studio's schedule panel for a profile ``offset`` from UTC.

    ``date`` / ``month`` are spelled the way the zh UI prints them (``2026年9月16日``
    in ``#datepicker-trigger``, ``2026年9月`` on a calendar block), ``time`` the way
    the time list does (``16:00``). ``time_index`` is that item's position in the
    list (hour*4 + minute/15), or None when the minute is not a quarter hour."""
    moment = datetime.fromisoformat(str(at))
    if moment.tzinfo is None:
        raise ValueError(f"{at!r} has no UTC offset")
    wall = moment.astimezone(timezone(offset))
    return {
        "wall": wall,
        "offset": _utc_offset_label(offset),
        "date": f"{wall.year}年{wall.month}月{wall.day}日",
        "month": f"{wall.year}年{wall.month}月",
        "time": wall.strftime("%H:%M"),
        "time_index": wall.hour * 4 + wall.minute // 15 if wall.minute % 15 == 0 else None,
    }


def _schedule_panel_steps(schedule: Dict[str, Any], page, pub_dir: str, reprint: str,
                          offset: timedelta, now: datetime) -> List[str]:
    """Step 7 for a scheduled package: the 安排时间 (Schedule) card on the Visibility
    page, as driven on 2026-09-16. Each click is preceded by a read of its target."""
    try:
        slot = studio_schedule_slot(schedule.get("at"), offset)
    except (TypeError, ValueError) as exc:
        return [f"# [!] schedule.at is unusable ({exc}); rebuild the package with --schedule before uploading"]
    wall, date, time, index = slot["wall"], slot["date"], slot["time"], slot["time_index"]
    zone = f"GMT{slot['offset']}"
    today = now.astimezone(wall.tzinfo).date()
    days_out = (wall.date() - today).days
    months_out = (wall.year - today.year) * 12 + wall.month - today.month
    steps = [
        f"#    Studio schedules in the Donut profile's own zone, taken as {zone}: pick {date} {time}.",
        f"#    [!] The proxy exit can change. The item 0 read in 7a and yt_step3a_schedule_zone.png must show {slot['offset']};",
        "#    any other offset makes every date, time and index below wrong. Re-print them for the offset shown:",
        f"#    {reprint}",
    ]
    if wall <= now:
        steps.append(f"#    [!] {date} {time} {zone} is already past, so 预定 stays disabled. Rebuild the package with --schedule first.")
    steps.append(page("click", "#second-container-expand-button"))

    steps.append(f"# 7a. Time zone: keep item 0 of {STUDIO_TZ_ITEMS}, the profile's local zone, which reads"
                 f" （格林尼治标准时间 {slot['offset']}）当地时间. Picking it closes the list and takes its items off the page.")
    steps.append(page("click", "#timezone-select-button"))
    steps.append(page("text", "tp-yt-paper-item", "0"))
    steps.append(page("shot", os.path.join(pub_dir, "yt_step3a_schedule_zone.png")))
    steps.append(page("click", "tp-yt-paper-item", "0"))

    steps.append(f"# 7b. Date {date}. The field opens on tomorrow ({zone}); read it:")
    steps.append(page("text", "#datepicker-trigger"))
    if days_out == 1:
        steps.append(f"#     {date} is tomorrow as of printing, so the read must already say it; nothing to click."
                     " Anything else means the day turned since printing: re-print the steps.")
    elif days_out >= 0:
        if days_out == 0:
            steps.append(f"#     {date} is today as of printing: open the calendar; today's cell must read {wall.day}")
            steps.append(page("click", "#datepicker-trigger"))
            steps.append(page("text", "ytcp-date-picker span.calendar-day.today"))
            steps.append(page("click", "ytcp-date-picker span.calendar-day.today"))
        elif months_out < STUDIO_CALENDAR_MONTHS:
            block = f"ytcp-date-picker div.calendar-month:nth-of-type({months_out + 1})"
            cell = f"{block} span.calendar-day:not(.invisible)"
            steps.append(f"#     {date} is {days_out} days out: open the calendar. Month block {months_out + 1} must read {slot['month']}"
                         f" and its day cell {wall.day - 1} (padding cells skipped) must read {wall.day}. Only today's cell has"
                         " been clicked so far; these selectors come from the calendar DOM read on 2026-09-16.")
            steps.append(page("click", "#datepicker-trigger"))
            steps.append(page("text", f"{block} .calendar-month-label"))
            steps.append(page("text", cell, str(wall.day - 1)))
            steps.append(page("click", cell, str(wall.day - 1)))
        else:
            steps.append(f"#     [!] {slot['month']} is beyond the {STUDIO_CALENDAR_MONTHS} months the calendar renders when it opens:"
                         " open it, scroll with #next-month and pick the day from a screenshot")
            steps.append(page("click", "#datepicker-trigger"))
        steps.append(page("text", "#datepicker-trigger"))
        steps.append(f"#     must read {date}")

    if index is None:
        steps.append(f"# 7c. [!] {time} is not in the time list ({STUDIO_TIME_ITEMS} items, 15 minutes apart) and the field ignores"
                     " typing. Rebuild the package with --schedule on a quarter hour before uploading.")
    else:
        steps.append(f"# 7c. Time {time} is item {index} of {STUDIO_TIME_ITEMS} (hour*4 + minute/15). With the zone list still open"
                     f" it would be item {index + STUDIO_TZ_ITEMS}, so the read must say {time} before the click.")
        steps.append(page("click", "#time-of-day-container input"))
        steps.append(page("text", "tp-yt-paper-item", str(index)))
        steps.append(page("click", "tp-yt-paper-item", str(index)))

    steps.append('# 7d. 预定 (Schedule): find must show aria-disabled="false". "true" means the chosen time is past,'
                 " and the panel says 请选择一个未来的时间.")
    steps.append(page("find", "#done-button", "300"))
    steps.append(page("shot", os.path.join(pub_dir, "yt_step3b_schedule_set.png")))
    steps.append(f"#     the screenshot must show {time}; the date and zone fields are cut off there, so the reads above check those")
    steps.append(page("click", "#done-button"))
    steps.append(page("shot", os.path.join(pub_dir, "yt_step4_scheduled.png")))
    steps.append(f"# 7e. The 已安排好视频发布时间 dialog in the screenshot must say: 视频将于 {date} {time} 设为公开")
    return steps


def yt_cdp_steps(project_dir: str, port: Optional[int] = None, *,
                 studio_offset: timedelta = STUDIO_UTC_OFFSET) -> List[str]:
    """Shell lines (comments start with #) that drive YouTube Studio through
    ``tools/yt_cdp.mjs`` for this project's package.  Run them from the repo root
    with the Donut profile for this channel already running.

    ``studio_offset`` is the UTC offset of the zone Studio's schedule panel works
    in (the Donut profile's local time); a scheduled package's date, time and
    time-list index are computed for it.

    ``port`` defaults to whichever live profile is actually signed into this
    project's channel, looked up at call time (read-only: ``auto_launch=False``,
    so printing steps never starts a browser). A fixed default used to be baked
    in here, which printed one port for every channel -- on 2026-09-16 that was
    one channel's port while the episode belonged to another channel, so following
    the steps would have uploaded into the wrong channel. If no live profile
    matches, DiscoveryError propagates; start the channel's Donut profile first.
    Pass ``port`` explicitly only to override the lookup."""
    project_dir = os.path.abspath(project_dir)
    meta = load_publish_package(project_dir)
    pub_dir = meta["_publish_dir"]
    profile = str(meta.get("publish_profile") or "")
    channel_info = _resolve_channel(None, profile)
    if port is None:
        from studio.cdp_discovery import find_port_for_channel
        # Let DiscoveryError propagate: refusing to print steps is the safe
        # outcome, since any guessed port is a live upload into some other channel.
        # Never auto-launch here: printing steps must not spawn a browser.
        port = find_port_for_channel(channel_id=channel_info.get("id") or "",
                                     profile_email=profile, auto_launch=False)
    q = shlex.quote
    node = f"node {YT_CDP_SCRIPT} --port {int(port)}"

    def page(*args: str) -> str:
        return f'{node} "$TARGET" ' + " ".join(q(a) for a in args)

    title_path = os.path.join(pub_dir, TITLE_FILE)
    desc_path = resolve_asset_path(project_dir, meta.get("description_file") or f"{PUBLISH_DIR}/{DESCRIPTION_FILE}")
    tags_path = os.path.join(pub_dir, TAGS_FILE)
    thumb_rel = str(meta.get("thumbnail") or "")
    thumb_path = resolve_asset_path(project_dir, thumb_rel) if thumb_rel else ""
    master_rel = str(meta.get("master_video") or "")
    master_path = resolve_asset_path(project_dir, master_rel) if master_rel else ""
    privacy = str(meta.get("privacy") or DEFAULT_PRIVACY).lower()
    privacy_radio = _PRIVACY_RADIO.get(privacy, "PUBLIC")
    kids_radio = "VIDEO_MADE_FOR_KIDS_MFK" if meta.get("made_for_kids") else "VIDEO_MADE_FOR_KIDS_NOT_MFK"
    channel_label = " / ".join(x for x in (channel_info["name"], channel_info["handle"], channel_info["id"]) if x)

    steps: List[str] = []
    steps.append(f"# YouTube Studio upload for {meta.get('project_slug') or os.path.basename(project_dir)}")
    steps.append(f"# profile {profile or '(unset)'}  channel {channel_label or '(unknown, set registry/channels/<profile>.json)'}  CDP port {int(port)}")
    steps.append("# Native CDP only (DOM/Page/Input/Network), zero Runtime.evaluate. Run from the repo root.")
    steps.append(f"# The Donut profile must already be running with --remote-debugging-port={int(port)}.")
    steps.append(f"cd {q(REPO_ROOT)}")
    steps.append("")
    steps.append("# 0. Silently wake up the existing Wayfern profile without stealing macOS focus")
    steps.append(f"{node} wake")
    steps.append(f"{node} list")
    if not os.path.isfile(title_path):
        steps.append(f"printf '%s\\n' {q(str(meta.get('title') or ''))} > {q(title_path)}")
    steps.append("")
    steps.append("# 1. Upload dialog in a background tab; keep the target id in $TARGET (never activate the browser)")
    steps.append(f"TARGET=$({node} new-window {q(studio_upload_url(channel_info['id']))})")
    if not channel_info["id"]:
        steps.append("# no UC channel id on file: click the direct Upload videos shortcut (#upload-icon)")
        steps.append(page("click", "#upload-icon"))
        steps.append(f"# fallback via Create menu: {page('click', 'button[aria-label=\"创建\"]')} && {page('click', '#text-item-0')}")
    if master_path:
        steps.append(page("choosefile", "#select-files-button", master_path))
        steps.append(f"# fallback if no chooser opens: {page('setfile', 'input[type=\"file\"]', master_path)}")
    else:
        steps.append("# [!] no master_video in the package; add it to publish/youtube_metadata.json before choosefile")
    steps.append(page("shot", os.path.join(pub_dir, "yt_step1_upload.png")))
    steps.append("")
    steps.append("# 2. Details: title, description (type = focus, select all, delete, insert file contents)")
    steps.append(page("type", "#title-textarea #textbox", title_path))
    steps.append(page("type", "#description-textarea #textbox", desc_path))
    if thumb_path:
        steps.append("# 3. Thumbnail (setfile on the uploader input; if Studio ignores it, choosefile on the same node)")
        steps.append(page("setfile", "ytcp-thumbnail-uploader #file-loader", thumb_path))
        steps.append(f"# fallback: {page('choosefile', 'ytcp-thumbnail-uploader #file-loader', thumb_path)}")
    else:
        steps.append("# 3. No thumbnail in the package; Shorts can use a video frame. For a regular video, add the approved cover before upload.")
    steps.append(f"# 4. Audience: {'made for kids' if meta.get('made_for_kids') else 'not made for kids'}")
    steps.append(page("click", f'tp-yt-paper-radio-button[name="{kids_radio}"]'))
    steps.append("# 5. Show more: altered / synthetic content disclosure, then tags (one per line, Enter after each)")
    steps.append(page("click", "#toggle-button"))
    if meta.get("ai_content_disclosure", False):
        steps.append(page("click", 'tp-yt-paper-radio-button[name="VIDEO_HAS_ALTERED_CONTENT_YES"]'))
    else:
        steps.append(page("click", 'tp-yt-paper-radio-button[name="VIDEO_HAS_ALTERED_CONTENT_NO"]'))
    steps.append(page("typetags", "#tags-container input#text-input", tags_path))
    steps.append('# tags selector seen on the carsick run (zh UI) was input#text-input[aria-label="标签"]; English UI uses aria-label="Tags". Use `find` when it misses:')
    steps.append(f"# {page('find', 'input#text-input', '200')}")
    steps.append(page("shot", os.path.join(pub_dir, "yt_step2_details.png")))
    steps.append("")
    steps.append("# 6. Next x3: Video elements -> Checks -> Visibility (wait for the copyright check to finish before the last Next)")
    steps.append(page("click", "#next-button"))
    related_vid = str(meta.get("related_video_id") or "").strip() if meta["related_video_enabled"] else ""
    if related_vid:
        steps.append(f"# 6a. [Companion Short Funnel] Link Related Video -> {related_vid} (https://youtu.be/{related_vid})")
        steps.append("#     In Video elements (or Details sidepanel), click Related video (#related-video / #add-related-video-button) and pick the parent long video:")
        steps.append(f"#     {page('click', '#related-video, ytcp-video-metadata-editor-sidepanel #related-video, #add-related-video-button')}")
        steps.append(f"#     {page('find', 'ytcp-video-pick-dialog input, #search-yours-input', '200')}")
        steps.append(f"#     Select the parent long video ({related_vid}) in the picker dialog and screenshot:")
        steps.append(f"#     {page('shot', os.path.join(pub_dir, 'yt_step2b_related_video.png'))}")
    steps.append(page("click", "#next-button"))
    steps.append(page("click", "#next-button"))
    schedule = meta.get("schedule") if isinstance(meta.get("schedule"), dict) else None
    if schedule:
        steps.append(f"# 7. Visibility: SCHEDULE, not publish now. Release {schedule.get('local')} {schedule.get('timezone')}"
                     f" = {schedule.get('utc')} UTC = {schedule.get('asia_shanghai')} Asia/Shanghai")
        reprint = "python3 -c " + q(
            "import datetime, studio.publish as p; print(chr(10).join(p.yt_cdp_steps("
            f"{json.dumps(project_dir)}, port={int(port)}, studio_offset=datetime.timedelta(hours=-8))))"
        ) + "  (-8 stands for the offset Studio shows)"
        steps.extend(_schedule_panel_steps(schedule, page, pub_dir, reprint, studio_offset, datetime.now(timezone.utc)))
    else:
        steps.append(f"# 7. Visibility {privacy_radio}, screenshot, then publish")
        steps.append(page("click", f'tp-yt-paper-radio-button[name="{privacy_radio}"]'))
        steps.append(page("shot", os.path.join(pub_dir, "yt_step3_pre_publish.png")))
        steps.append(page("click", "#done-button"))
        steps.append(page("shot", os.path.join(pub_dir, "yt_step4_published.png")))
    steps.append("# 8. Verify the completed upload, then record the share link (writes publication.json + ledger; deletes all local audio/video including the master)")
    steps.append(page("find", 'a[href*="youtu.be"]', "160"))
    steps.append(f"python3 -m studio publish {q(project_dir)} --record VIDEO_ID https://youtu.be/VIDEO_ID")
    pinned = meta.get("pinned_comment")
    if pinned:
        steps.append(f"# 9. Pinned comment lives in {q(os.path.join(pub_dir, PINNED_FILE))}; post and pin it on the watch page after the video is live")
    return steps
