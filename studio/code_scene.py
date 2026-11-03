"""
code_scene.py - code-rendered shots for /stickman-long: quantities drawn to scale, each
number appearing on the word that says it.

A shot keeps ``asset_type: "image"`` and gains a ``code_scene`` object. ``studio animate``
renders it in headless Chrome (``studio/code_scene_render.mjs`` + ``studio/assets/code_scenes/``)
instead of Ken Burns, into the same ``clips/clip{id}.mp4`` at the manifest size and fps, so
stitch / transitions / master / burn / qa need no change. Image generation (tools/batch_generate_images.py)
and ``studio sr`` skip these shots.

    "code_scene": {
      "template": "compare",
      "title": "Drive 15 minutes to save $10?",
      "items": [
        {"label": "on a $25 toaster",   "value": 68, "display": "68%", "tone": "good", "at": "68%"},
        {"label": "on a $1,000 laptop", "value": 29, "display": "29%", "tone": "bad",  "at": "29%"}
      ]
    }

``at`` (and ``label_at`` on growth points) is a phrase copied from this shot's ``vo_en``, the
same convention as ``clips[].sfx``. It resolves to the moment the phrase is spoken: the shot's
``vo_en`` aligned to Whisper word times (``studio.subtitle_cards.align_script_to_words``) when
``whisper_words.json`` exists, else a letter-weighted estimate over the shot's speech window
(reported as ``estimate``). "start", a number of seconds from the shot start, and "phrase#2"
(second occurrence) also work. ``display`` strings are what the screen shows; they have to
be written exactly as the narration says them (``$20,000``, ``68%``), and a display that the
narration never says is reported.

Templates (``studio/assets/code_scenes/templates/*.js``; parameters in ``TEMPLATE_DOCS``):
    compare       2-4 bars side by side
    proportion    a share of a group: big number + 20 figures (5% each) or 100 dots
    growth        a quantity over time: bars (optionally stacked growth) or a curve
    number_line   anchors and estimates on a scale

Public API
    code_scene_of(shot) -> Optional[dict];  is_code_shot(shot) -> bool;  code_shots(manifest)
    validate_code_scene(shot, script_text="") -> (errors, warnings)
    resolve_beats(manifest, project_dir, shot) -> BeatReport
    build_payload(manifest, project_dir, shot) -> (payload, BeatReport)
    render_code_shot(manifest, project_dir, shot, *, force=False) -> dict   # studio animate result shape
    render_stills(manifest, project_dir, shot, out_dir, times=None) -> str  # contact sheet path
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

from studio.image_animator import (
    MIN_CLIP_BYTES,
    _atomic_write_json,
    _cache_sidecar_path,
    _clip_matches,
    _file_identity,
    _read_cache_record,
    _remove_quietly,
    expected_frames,
)
from studio.manifest import REPO_ROOT, Manifest, Shot, clip_video_path, resolve_asset_path

CODE_SCENE_KEY = "code_scene"
RENDER_VERSION = "code-scene-v1"
ASSET_DIR = os.path.join(REPO_ROOT, "studio", "assets", "code_scenes")
RENDERER = os.path.join(REPO_ROOT, "studio", "code_scene_render.mjs")
FONT_FILE = "PatrickHand-Regular.ttf"
POSTER_DIR = os.path.join("assets", "code")
STILLS_DIR = os.path.join("out", "code_scenes")
NODE = os.environ.get("STUDIO_NODE", "node")
MIN_NODE_MAJOR = 22   # the renderer uses Node's built-in WebSocket

TEMPLATES = ("compare", "proportion", "growth", "number_line")
TONES = ("ink", "good", "bad", "warn")
DEFAULT_STYLE: Dict[str, Any] = {
    "paper": "#F6EFDD", "ink": "#1d1b19", "grey": "#8a857c",
    "good": "#34c77b", "goodText": "#0e7a45",
    "bad": "#e0483e", "badText": "#b3261e",
    "warn": "#e8a33a", "warnText": "#a4660a",
    "grain": 9, "boil": 1.0,
}
# The burned karaoke pill sits at rows 932-1023 of a 1080p master (measured on
# 20260925-why-compound-interest, 2026-09-28); code scenes draw nothing below this.
SUBTITLE_BAND_TOP_RATIO = 915 / 1080

TEMPLATE_DOCS = {
    "compare": "title?, items[2-4]{label, value>=0, display, tone?, at?}, scale_max?, delta?{from, to, label, at?}",
    "proportion": "title?, icon?(person|dot), groups[1-2]{value 0-100, display, label, tone?, at?}",
    "growth": ("title?, style?(bars|line), stack?(bars, values never decrease), curve?(exponential|linear), "
               "points[2-8]{x (increasing), value>=0, display, label?, at?, label_at?}, "
               "baseline?{label, points[{x, value}], at?}, note?{text, at?, target?}, y_max?, y_ticks?[{value, display}], tone?"),
    "number_line": ("title?, min, max, min_display?, max_display?, rows?[1-2]{label, at?}, "
                    "markers[1-6]{row?, value, display, kind(anchor|estimate|mark), label?, at?}"),
}


class CodeSceneError(ValueError):
    """A code_scene that cannot be rendered as written."""


# ---------------------------------------------------------------------------
# Queries
# ---------------------------------------------------------------------------

def code_scene_of(shot: Shot) -> Optional[Dict[str, Any]]:
    spec = shot.extra.get(CODE_SCENE_KEY)
    return spec if isinstance(spec, dict) else None


def is_code_shot(shot: Shot) -> bool:
    return shot.is_image and code_scene_of(shot) is not None


def code_shots(manifest: Manifest) -> List[Shot]:
    return [s for s in manifest.clips if is_code_shot(s)]


def poster_rel(shot: Shot) -> str:
    """Where the rendered still of a code shot goes (x-draft and reviews read it)."""
    return os.path.join(POSTER_DIR, f"scene_{shot.id:02d}.png")


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

def _num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and abs(v) != float("inf")


def _str(v: Any) -> bool:
    return isinstance(v, str) and bool(v.strip())


def _norm_text(text: str) -> str:
    """Lowercase, straight quotes, collapse whitespace, drop trailing sentence punctuation per token."""
    t = str(text or "").replace("’", "'").replace("‘", "'").lower()
    return " ".join(tok.strip(".,;:!?\"()") for tok in t.split())


def _said(display: str, script: str) -> bool:
    return _norm_text(display) in _norm_text(script) if display.strip() else True


def _check_at(label: str, obj: Dict[str, Any], key: str, errors: List[str]) -> None:
    v = obj.get(key)
    if v is None:
        return
    if _num(v):
        if v < 0:
            errors.append(f"{label}.{key} must be >= 0 seconds, got {v!r}")
    elif not _str(v):
        errors.append(f"{label}.{key} must be a phrase of this shot's vo_en, \"start\" or seconds, got {v!r}")


def validate_code_scene(shot: Shot, script_text: str = "") -> Tuple[List[str], List[str]]:
    """(errors, warnings) for one shot's code_scene. Errors stop the render; warnings are
    printed (a display the narration never says, a phrase that only an estimate can time)."""
    spec = code_scene_of(shot)
    sid = shot.id
    errors: List[str] = []
    warnings: List[str] = []
    if spec is None:
        return [f"shot {sid}: code_scene must be an object"], []
    template = spec.get("template")
    if template not in TEMPLATES:
        return [f"shot {sid}: code_scene.template must be one of {TEMPLATES}, got {template!r}"], []
    if not shot.is_image:
        errors.append(f"shot {sid}: code_scene needs an image shot (asset_type \"image\")")
    if "title" in spec and not isinstance(spec.get("title"), str):
        errors.append(f"shot {sid}: code_scene.title must be a string")
    if "presenter" in spec and not isinstance(spec.get("presenter"), bool):
        errors.append(f"shot {sid}: code_scene.presenter must be true or false")
    script = script_text or shot.vo_en
    displays: List[Tuple[str, str]] = []
    L = f"shot {sid}: code_scene"

    def need_list(key: str, lo: int, hi: int) -> List[Dict[str, Any]]:
        v = spec.get(key)
        if not isinstance(v, list) or not (lo <= len(v) <= hi) or not all(isinstance(x, dict) for x in v):
            errors.append(f"{L}.{key} must be a list of {lo}-{hi} objects")
            return []
        return v

    def tone(obj: Dict[str, Any], label: str) -> None:
        if "tone" in obj and obj["tone"] not in TONES:
            errors.append(f"{label}.tone must be one of {TONES}, got {obj['tone']!r}")

    if template == "compare":
        items = need_list("items", 2, 4)
        for i, it in enumerate(items):
            lab = f"{L}.items[{i}]"
            if not _str(it.get("label")):
                errors.append(f"{lab}.label is required")
            if not _num(it.get("value")) or it.get("value") < 0:
                errors.append(f"{lab}.value must be a number >= 0")
            if not _str(it.get("display")):
                errors.append(f"{lab}.display is required")
            else:
                displays.append((lab, it["display"]))
            tone(it, lab)
            _check_at(lab, it, "at", errors)
        if "scale_max" in spec and (not _num(spec["scale_max"]) or spec["scale_max"] <= 0):
            errors.append(f"{L}.scale_max must be a positive number")
        elif "scale_max" in spec and items and all(_num(it.get("value")) for it in items) \
                and max(it["value"] for it in items) > spec["scale_max"]:
            errors.append(f"{L}.scale_max is below the largest value")
        d = spec.get("delta")
        if d is not None:
            if not isinstance(d, dict):
                errors.append(f"{L}.delta must be an object")
            else:
                n = len(items)
                if not (isinstance(d.get("from"), int) and isinstance(d.get("to"), int)
                        and 0 <= d["from"] < n and 0 <= d["to"] < n and d["from"] != d["to"]):
                    errors.append(f"{L}.delta.from/to must be two different item indexes (0..{n - 1})")
                if not _str(d.get("label")):
                    errors.append(f"{L}.delta.label is required")
                _check_at(f"{L}.delta", d, "at", errors)

    elif template == "proportion":
        groups = need_list("groups", 1, 2)
        if spec.get("icon", "person") not in ("person", "dot"):
            errors.append(f"{L}.icon must be \"person\" or \"dot\"")
        for i, g in enumerate(groups):
            lab = f"{L}.groups[{i}]"
            if not _num(g.get("value")) or not (0 <= g["value"] <= 100):
                errors.append(f"{lab}.value must be a percentage 0-100")
            if not _str(g.get("display")):
                errors.append(f"{lab}.display is required")
            else:
                displays.append((lab, g["display"]))
            if not _str(g.get("label")):
                errors.append(f"{lab}.label is required")
            tone(g, lab)
            _check_at(lab, g, "at", errors)
        if spec.get("icon", "person") == "person":
            for i, g in enumerate(groups):
                if _num(g.get("value")) and abs(g["value"] / 5.0 - round(g["value"] / 5.0)) > 1e-9:
                    warnings.append(f"{L}.groups[{i}]: {g['value']}% is drawn as {int(round(g['value'] / 5.0)) * 5}% "
                                    f"(one figure = 5%); use \"icon\": \"dot\" for exact shares")

    elif template == "growth":
        pts = need_list("points", 2, 8)
        style = spec.get("style", "bars")
        if style not in ("bars", "line"):
            errors.append(f"{L}.style must be \"bars\" or \"line\"")
        if spec.get("curve", "exponential") not in ("exponential", "linear"):
            errors.append(f"{L}.curve must be \"exponential\" or \"linear\"")
        xs, vals = [], []
        for i, p in enumerate(pts):
            lab = f"{L}.points[{i}]"
            if not _num(p.get("x")):
                errors.append(f"{lab}.x must be a number")
            else:
                xs.append(p["x"])
            if not _num(p.get("value")) or p["value"] < 0:
                errors.append(f"{lab}.value must be a number >= 0")
            else:
                vals.append(p["value"])
            if not _str(p.get("display")):
                errors.append(f"{lab}.display is required")
            else:
                displays.append((lab, p["display"]))
            if "label" in p and not isinstance(p["label"], str):
                errors.append(f"{lab}.label must be a string")
            _check_at(lab, p, "at", errors)
            _check_at(lab, p, "label_at", errors)
        if len(xs) == len(pts) and any(b <= a for a, b in zip(xs, xs[1:])):
            errors.append(f"{L}.points x must strictly increase")
        if spec.get("stack"):
            if style != "bars":
                errors.append(f"{L}.stack only works with style \"bars\"")
            if len(vals) == len(pts) and any(b < a for a, b in zip(vals, vals[1:])):
                errors.append(f"{L}.stack needs values that never decrease")
        if spec.get("curve") == "exponential" and style == "line" and any(v <= 0 for v in vals):
            errors.append(f"{L}.curve \"exponential\" needs every value > 0")
        b = spec.get("baseline")
        if b is not None:
            bp = b.get("points") if isinstance(b, dict) else None
            if not isinstance(b, dict) or not _str(b.get("label")) or not isinstance(bp, list) or len(bp) < 2 \
                    or not all(isinstance(q, dict) and _num(q.get("x")) and _num(q.get("value")) for q in bp):
                errors.append(f"{L}.baseline needs a label and 2+ points {{x, value}}")
            else:
                _check_at(f"{L}.baseline", b, "at", errors)
        note = spec.get("note")
        if note is not None:
            if not isinstance(note, dict) or not _str(note.get("text")):
                errors.append(f"{L}.note needs text")
            else:
                tgt = note.get("target")
                if tgt is not None and not (isinstance(tgt, int) and 0 <= tgt < len(pts)):
                    errors.append(f"{L}.note.target must be a point index (0..{len(pts) - 1})")
                _check_at(f"{L}.note", note, "at", errors)
        if "y_max" in spec and (not _num(spec["y_max"]) or (vals and spec["y_max"] < max(vals))):
            errors.append(f"{L}.y_max must be a number >= the largest value")
        ticks = spec.get("y_ticks")
        if ticks is not None and (not isinstance(ticks, list)
                                  or not all(isinstance(q, dict) and _num(q.get("value")) and _str(q.get("display")) for q in ticks)):
            errors.append(f"{L}.y_ticks must be a list of {{value, display}}")
        tone(spec, L)

    elif template == "number_line":
        lo, hi = spec.get("min"), spec.get("max")
        if not (_num(lo) and _num(hi) and lo < hi):
            errors.append(f"{L}.min and max must be numbers with min < max")
        rows = spec.get("rows")
        nrows = 1
        if rows is not None:
            if not isinstance(rows, list) or not (1 <= len(rows) <= 2) or not all(isinstance(r, dict) for r in rows):
                errors.append(f"{L}.rows must be a list of 1-2 objects")
            else:
                nrows = len(rows)
                for i, r in enumerate(rows):
                    if "label" in r and not isinstance(r["label"], str):
                        errors.append(f"{L}.rows[{i}].label must be a string")
                    _check_at(f"{L}.rows[{i}]", r, "at", errors)
        for i, m in enumerate(need_list("markers", 1, 6)):
            lab = f"{L}.markers[{i}]"
            if m.get("kind") not in ("anchor", "estimate", "mark"):
                errors.append(f"{lab}.kind must be anchor, estimate or mark")
            if not _num(m.get("value")):
                errors.append(f"{lab}.value must be a number")
            elif _num(lo) and _num(hi) and not (lo <= m["value"] <= hi):
                errors.append(f"{lab}.value {m['value']} is outside min..max ({lo}..{hi})")
            if not _str(m.get("display")):
                errors.append(f"{lab}.display is required")
            else:
                displays.append((lab, m["display"]))
            row = m.get("row", 0)
            if not (isinstance(row, int) and 0 <= row < nrows):
                errors.append(f"{lab}.row must be 0..{nrows - 1}")
            _check_at(lab, m, "at", errors)

    for lab, disp in displays:
        if any(ch.isdigit() for ch in disp) and not _said(disp, script):
            warnings.append(f"{lab}.display {disp!r} is not in the narration; screen and voice should show the same number")
    return errors, warnings


# ---------------------------------------------------------------------------
# Beat timing
# ---------------------------------------------------------------------------

@dataclass
class BeatReport:
    source: str = "none"                         # whisper | estimate | none
    times: Dict[str, float] = field(default_factory=dict)   # "items[1].at" -> seconds from shot start
    errors: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)


def _aligned_words(manifest: Manifest, project_dir: str, shot: Shot) -> Tuple[List[Any], str]:
    """This shot's vo_en tokens with times: Whisper-aligned when available, else estimated."""
    from studio import subtitle_cards as sc   # PIL-heavy, import late
    start = float(shot.start_sec or 0.0)
    end = float(shot.end_sec) if shot.end_sec is not None else start + float(shot.duration_sec)
    try:
        path = sc.resolve_whisper_path(manifest, project_dir)
        words = sc.load_whisper_words(path, clip_offsets={s.id: float(s.start_sec) for s in manifest.clips
                                                          if s.start_sec is not None})
        if any(w.clip_id is not None for w in words):
            window = [w for w in words if w.clip_id == shot.id]
        else:
            window = [w for w in words if start - 1.0 <= w.start <= end + 1.0]
        if window and shot.vo_en.strip():
            return sc.align_script_to_words(shot.vo_en, window), "whisper"
    except (FileNotFoundError, ValueError, OSError):
        pass
    return sc._fallback_words(shot, 0.0), "estimate"


def _find_phrase(tokens: Sequence[str], phrase: str) -> Optional[int]:
    from studio.subtitle_cards import norm_token, sanitize_display_text
    occurrence = 1
    m = re.match(r"^(.*)#(\d+)$", phrase.strip())
    if m:
        phrase, occurrence = m.group(1), int(m.group(2))
    target = [norm_token(t) for t in sanitize_display_text(phrase).split()]
    target = [t for t in target if t]
    if not target:
        return None
    norms = [norm_token(t) for t in tokens]
    seen = 0
    for i in range(len(norms) - len(target) + 1):
        if norms[i:i + len(target)] == target:
            seen += 1
            if seen == occurrence:
                return i
    return None


def _walk_at(obj: Any, path: str = ""):
    """Yield (path, container, key) for every at / label_at in the params tree."""
    if isinstance(obj, dict):
        for key in ("at", "label_at"):
            if key in obj:
                yield f"{path}.{key}" if path else key, obj, key
        for k, v in obj.items():
            if isinstance(v, (dict, list)):
                yield from _walk_at(v, f"{path}.{k}" if path else k)
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from _walk_at(v, f"{path}[{i}]")


def resolve_beats(manifest: Manifest, project_dir: str, shot: Shot, spec: Optional[Dict[str, Any]] = None) -> BeatReport:
    """Seconds from the shot start for every ``at`` / ``label_at`` in the shot's code_scene."""
    spec = spec if spec is not None else (code_scene_of(shot) or {})
    report = BeatReport()
    duration = float(shot.duration_sec)
    phrases = [(p, c, k) for p, c, k in _walk_at(spec) if isinstance(c.get(k), str) and c[k].strip().lower() != "start"]
    words: List[Any] = []
    if phrases:
        words, report.source = _aligned_words(manifest, project_dir, shot)
        if report.source == "estimate":
            report.warnings.append(f"shot {shot.id}: no Whisper words for this shot, beat times are estimated "
                                   f"from letter counts; run tools/remote_whisper.py before `studio animate`")
    start = float(shot.start_sec or 0.0)
    tokens = [w.word for w in words]
    for path, container, key in _walk_at(spec):
        v = container.get(key)
        if _num(v):
            t = float(v)
        elif isinstance(v, str) and v.strip().lower() == "start":
            t = 0.0
        elif isinstance(v, str):
            i = _find_phrase(tokens, v)
            if i is None:
                report.errors.append(f"shot {shot.id}: {path} {v!r} is not in this shot's vo_en")
                continue
            t = float(words[i].start) - start
        else:
            continue
        report.times[path] = round(min(max(0.0, t), max(0.0, duration - 0.25)), 3)
    return report


# ---------------------------------------------------------------------------
# Style
# ---------------------------------------------------------------------------

_PAPER_CACHE: Dict[str, Optional[str]] = {}


def _image_paper(path: str) -> Optional[str]:
    """Median colour of the bright, low-saturation pixels of a still (the paper)."""
    if path in _PAPER_CACHE:
        return _PAPER_CACHE[path]
    colour = None
    try:
        from PIL import Image
        with Image.open(path) as im:
            px = list(im.convert("RGB").resize((192, 108)).getdata())
        paper = [p for p in px if max(p) - min(p) < 48 and sum(p) / 3 > 170]
        if len(paper) >= len(px) * 0.2:
            med = [sorted(c[i] for c in paper)[len(paper) // 2] for i in range(3)]
            colour = "#{:02X}{:02X}{:02X}".format(*med)
    except Exception:
        colour = None
    _PAPER_CACHE[path] = colour
    return colour


def _neighbour_paper(manifest: Manifest, project_dir: str, shot: Shot) -> Optional[str]:
    """Paper tone of the nearest image shots before and after (so a cut does not flash)."""
    idx = manifest.clips.index(shot)
    found: List[str] = []
    for step in (-1, 1):
        j = idx + step
        while 0 <= j < len(manifest.clips):
            other = manifest.clips[j]
            if other.is_image and not is_code_shot(other):
                for rel in (other.image_file, str(other.extra.get("source_image_file") or "")):
                    p = resolve_asset_path(project_dir, rel) if rel else ""
                    if p and os.path.isfile(p):
                        c = _image_paper(p)
                        if c:
                            found.append(c)
                        break
                break
            j += step
    if not found:
        return None
    rgb = [[int(c[i:i + 2], 16) for i in (1, 3, 5)] for c in found]
    return "#{:02X}{:02X}{:02X}".format(*[round(sum(v[i] for v in rgb) / len(rgb)) for i in range(3)])


def scene_style(manifest: Manifest, project_dir: str, shot: Shot) -> Dict[str, Any]:
    style = dict(DEFAULT_STYLE)
    override = manifest.extra.get("code_style")
    if isinstance(override, dict):
        style.update({k: v for k, v in override.items() if k in DEFAULT_STYLE})
    if not (isinstance(override, dict) and "paper" in override):
        style["paper"] = _neighbour_paper(manifest, project_dir, shot) or style["paper"]
    style["font_file"] = FONT_FILE
    style["font"] = "sans-serif"
    return style


# ---------------------------------------------------------------------------
# Payload
# ---------------------------------------------------------------------------

def build_payload(manifest: Manifest, project_dir: str, shot: Shot) -> Tuple[Dict[str, Any], BeatReport]:
    spec = copy.deepcopy(code_scene_of(shot) or {})
    report = resolve_beats(manifest, project_dir, shot, spec)
    for path, container, key in list(_walk_at(spec)):
        container.pop(key, None)
        if path in report.times:
            container["t" if key == "at" else "label_t"] = report.times[path]
    template = spec.pop("template", "")
    presenter = spec.pop("presenter", True)
    width, height = int(manifest.resolution[0]), int(manifest.resolution[1])
    margin_x = round(width * 0.057)
    payload = {
        "version": RENDER_VERSION,
        "template": template,
        "width": width, "height": height, "fps": int(manifest.fps),
        "duration": round(float(shot.duration_sec), 3),
        "style": scene_style(manifest, project_dir, shot),
        "safe": {"left": margin_x, "top": round(height * 0.056), "right": width - margin_x,
                 "bottom": round(height * SUBTITLE_BAND_TOP_RATIO)},
        "presenter": bool(presenter),
        "presenterX": width - round(width * 0.12),
        "presenterScale": 1.25 * height / 1080.0,
        "push": 0.02,
        "focus": [round(width * 0.45), round(height * 0.48)],
        "params": spec,
    }
    return payload, report


def _asset_digest() -> str:
    h = hashlib.sha256()
    files = [RENDERER, os.path.join(ASSET_DIR, "scene.html"), os.path.join(ASSET_DIR, "runtime.js"),
             os.path.join(ASSET_DIR, "fonts", FONT_FILE)]
    files += [os.path.join(ASSET_DIR, "templates", f"{t}.js") for t in TEMPLATES]
    for p in files:
        with open(p, "rb") as f:
            h.update(os.path.basename(p).encode() + b"\0" + f.read())
    return h.hexdigest()


def _cache_record(payload: Dict[str, Any], frames: int) -> Dict[str, Any]:
    body = {"render_version": RENDER_VERSION, "assets": _asset_digest(), "frames": int(frames), "payload": payload}
    encoded = json.dumps(body, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return {"render_version": RENDER_VERSION, "signature": hashlib.sha256(encoded).hexdigest(), "payload": body}


def _cache_hit(out_path: str, record: Dict[str, Any]) -> bool:
    cached = _read_cache_record(_cache_sidecar_path(out_path))
    if not cached or cached.get("signature") != record.get("signature"):
        return False
    try:
        return cached.get("output") == _file_identity(out_path)
    except OSError:
        return False


def _node_ok() -> Optional[str]:
    """None when node >= MIN_NODE_MAJOR is on PATH, else the reason."""
    if not shutil.which(NODE):
        return f"node not found (need Node >= {MIN_NODE_MAJOR} for code scenes; set STUDIO_NODE)"
    try:
        out = subprocess.run([NODE, "--version"], capture_output=True, text=True, timeout=10).stdout.strip()
        major = int(out.lstrip("v").split(".")[0])
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return f"cannot read `{NODE} --version`"
    if major < MIN_NODE_MAJOR:
        return f"node {out} is too old; code scenes need Node >= {MIN_NODE_MAJOR} (built-in WebSocket)"
    return None


def _run_renderer(args: List[str], timeout: float) -> subprocess.CompletedProcess:
    return subprocess.run([NODE, RENDERER] + args, capture_output=True, text=True, timeout=timeout, cwd=REPO_ROOT)


def _last_beat(payload: Dict[str, Any]) -> float:
    ts: List[float] = []

    def walk(o: Any) -> None:
        if isinstance(o, dict):
            for k, v in o.items():
                if k in ("t", "label_t") and _num(v):
                    ts.append(float(v))
                elif isinstance(v, (dict, list)):
                    walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    walk(payload.get("params"))
    return max(ts) if ts else 0.0


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

def _result(shot: Shot, project_dir: str, fps: int) -> Dict[str, Any]:
    return {"id": shot.id, "path": clip_video_path(project_dir, shot.id), "frames": 0, "ok": False, "msg": "",
            "expected_frames": expected_frames(shot.duration_sec, fps), "cached": False, "code_scene": True}


def render_code_shot(manifest: Manifest, project_dir: str, shot: Shot, *, force: bool = False) -> Dict[str, Any]:
    """Render one code shot to clips/clip{id}.mp4 (+ its still at assets/code/scene_XX.png).
    Returns the same result dict as ``studio.image_animator`` so ``animate_project`` treats it
    like any other clip; nothing is raised for a failed shot (``ok`` False, ``msg`` says why)."""
    project_dir = os.path.abspath(project_dir)
    width, height, fps = int(manifest.resolution[0]), int(manifest.resolution[1]), int(manifest.fps)
    res = _result(shot, project_dir, fps)
    out_path = res["path"]
    if shot.duration_sec <= 0:
        res["msg"] = f"duration_sec {shot.duration_sec} is not positive"
        return res
    errors, warnings = validate_code_scene(shot, " ".join(s.vo_en for s in manifest.clips))
    if errors:
        res["msg"] = "; ".join(errors)
        return res
    try:
        payload, beats = build_payload(manifest, project_dir, shot)
    except OSError as exc:
        res["msg"] = f"cannot build the scene: {exc}"
        return res
    if beats.errors:
        res["msg"] = "; ".join(beats.errors)
        return res
    for w in warnings + beats.warnings:
        print(f"[!] {w}")
    frames = expected_frames(shot.duration_sec, fps)
    record = _cache_record(payload, frames)
    res["timing"] = beats.source
    if not force and os.path.isfile(out_path) and os.path.getsize(out_path) > MIN_CLIP_BYTES:
        ok, info, _ = _clip_matches(out_path, shot.duration_sec, width, height, fps)
        if ok and _cache_hit(out_path, record):
            res.update({"frames": info["frames"], "ok": True, "cached": True, "msg": "cached",
                        "width": info["width"], "height": info["height"]})
            return res
    problem = _node_ok()
    if problem:
        res["msg"] = problem
        return res

    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    tmp_clip = os.path.join(os.path.dirname(out_path), f".{os.path.basename(out_path)}.part.mp4")
    poster = os.path.join(project_dir, poster_rel(shot))
    poster_t = min(float(shot.duration_sec) - 0.3, _last_beat(payload) + 1.2)
    fd, payload_path = tempfile.mkstemp(prefix=f"code-scene-{shot.id}-", suffix=".json")
    t0 = time.time()
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        timeout = max(180.0, frames * 1.5)
        try:
            run = _run_renderer(["--payload", payload_path, "--out", tmp_clip, "--frames", str(frames),
                                 "--poster", poster, "--poster-t", f"{max(0.0, poster_t):.3f}"], timeout)
        except subprocess.TimeoutExpired:
            res["msg"] = f"code scene render timed out after {timeout:.0f}s"
            return res
        if run.returncode != 0:
            res["msg"] = "code scene render failed: " + (run.stderr.strip().splitlines() or ["(no output)"])[-1][:400]
            return res
        ok, info, why = _clip_matches(tmp_clip, shot.duration_sec, width, height, fps)
        if not ok:
            res["msg"] = f"verification failed: {why}"
            return res
        os.replace(tmp_clip, out_path)
        record["output"] = _file_identity(out_path)
        _atomic_write_json(_cache_sidecar_path(out_path), record)
    finally:
        _remove_quietly(payload_path)
        _remove_quietly(tmp_clip)
    res.update({"frames": info["frames"], "ok": True, "width": info["width"], "height": info["height"],
                "msg": f"code scene ({payload['template']}, beats: {beats.source}) rendered in {time.time() - t0:.1f}s"})
    return res


def render_stills(manifest: Manifest, project_dir: str, shot: Shot, out_dir: Optional[str] = None,
                  times: Optional[Sequence[float]] = None) -> str:
    """Render review stills of one code shot and tile them into a contact sheet
    (``out/code_scenes/scene_XX_sheet.jpg``): the frame after every beat plus the opening
    and the end, each labelled with its time. Returns the sheet path; raises CodeSceneError."""
    project_dir = os.path.abspath(project_dir)
    errors, warnings = validate_code_scene(shot, " ".join(s.vo_en for s in manifest.clips))
    if errors:
        raise CodeSceneError("; ".join(errors))
    payload, beats = build_payload(manifest, project_dir, shot)
    if beats.errors:
        raise CodeSceneError("; ".join(beats.errors))
    problem = _node_ok()
    if problem:
        raise CodeSceneError(problem)
    dur = float(shot.duration_sec)
    if times is None:
        beat_ts = sorted(set(round(min(dur - 0.05, t + 0.6), 2) for t in beats.times.values()))
        times = sorted(set([0.3] + beat_ts + [round(dur - 0.1, 2)]))
    out_dir = out_dir or os.path.join(project_dir, STILLS_DIR)
    frames_dir = os.path.join(out_dir, f"scene_{shot.id:02d}")
    shutil.rmtree(frames_dir, ignore_errors=True)
    fd, payload_path = tempfile.mkstemp(prefix=f"code-scene-{shot.id}-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        run = _run_renderer(["--payload", payload_path, "--stills", frames_dir,
                             "--times", ",".join(f"{t:.2f}" for t in times)], 300)
    finally:
        _remove_quietly(payload_path)
    if run.returncode != 0:
        raise CodeSceneError("stills failed: " + (run.stderr.strip().splitlines() or ["(no output)"])[-1][:400])
    stills = [line.strip() for line in run.stdout.splitlines() if line.strip().endswith(".png")]
    from PIL import Image, ImageDraw, ImageFont
    tile_w, tile_h, cols = 640, 360, 3
    rows = (len(stills) + cols - 1) // cols
    sheet = Image.new("RGB", (cols * tile_w + (cols + 1) * 6, rows * (tile_h + 34) + 6), (40, 40, 40))
    draw = ImageDraw.Draw(sheet)
    try:
        font = ImageFont.truetype(os.path.join(ASSET_DIR, "fonts", FONT_FILE), 26)
    except OSError:
        font = ImageFont.load_default()
    for i, (path, t) in enumerate(zip(stills, times)):
        with Image.open(path) as im:
            tile = im.convert("RGB").resize((tile_w, tile_h))
        x, y = 6 + (i % cols) * (tile_w + 6), 6 + (i // cols) * (tile_h + 34)
        sheet.paste(tile, (x, y + 30))
        draw.text((x + 4, y + 2), f"shot {shot.id}  t={t:.2f}s", fill=(230, 230, 230), font=font)
    sheet_path = os.path.join(out_dir, f"scene_{shot.id:02d}_sheet.jpg")
    sheet.save(sheet_path, quality=88)
    return sheet_path


__all__ = [
    "CODE_SCENE_KEY", "TEMPLATES", "TEMPLATE_DOCS", "RENDER_VERSION", "CodeSceneError", "BeatReport",
    "code_scene_of", "is_code_shot", "code_shots", "poster_rel", "validate_code_scene", "resolve_beats",
    "scene_style", "build_payload", "render_code_shot", "render_stills",
]
