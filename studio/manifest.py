"""
manifest.py - Unified production manifest shared by /stickman (video shots) and
/stickman-long (image shots + Ken Burns).

One file, one schema: ``manifest.json`` (schema ``stickman.manifest.v1``).

    {
      "schema": "stickman.manifest.v1",
      "project_slug": "...", "title": "...",
      "asset_type": "video" | "image",          # default engine for every shot
      "timing_source": "declared" | "voiceover", # who owns shot durations
      "aspect_ratio": "16:9", "resolution": [1920, 1080], "native_resolution": [640, 360],
      "fps": 24, "theme": "...", "narrator": "...", "palette": {...},
      "audio":   {"voiceover": "...", "voiceover_cues": "...", "bgm": "...", "whisper_words": "..."},
      "publish": {"profile": "...", "generation_profile": "..."},
      "clips":   [ {shot}, ... ],                # key stays "clips" on purpose (see below)
      "seo_metadata": {...}
    }

The shot list keeps the key ``clips`` and every shot keeps ``id`` / ``prompt`` /
``duration_sec`` so the two existing generators (``studio/flow_driver.js`` and
``tools/omni_generator.py``) read a manifest.json exactly like a plan.json.

Legacy files are still readable, never silently rewritten:
  * ``plan.json``        -> asset_type "video", timing_source "declared"
  * ``storyboard.json``  -> asset_type "image", timing_source "voiceover"
                            (top-level array of scenes; ``storyboard_zh.json`` merged if present)
``studio migrate <project>`` converts either legacy file into ``manifest.json``.
"""

from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Tuple

SCHEMA = "stickman.manifest.v1"
MANIFEST_FILE = "manifest.json"
LEGACY_PLAN_FILE = "plan.json"
LEGACY_STORYBOARD_FILE = "storyboard.json"
LEGACY_STORYBOARD_ZH_FILE = "storyboard_zh.json"
MANIFEST_CANDIDATES = (MANIFEST_FILE, LEGACY_PLAN_FILE, LEGACY_STORYBOARD_FILE)

ASSET_TYPES = ("video", "image")
TIMING_SOURCES = ("declared", "voiceover")
MOTIONS = ("zoom_in", "zoom_out", "zoom_in_slow", "zoom_out_slow", "pan_left", "pan_right", "static")
TRANSITION_TYPES = (
    # All 58 built-in xfade presets in FFmpeg 9.0.1. `custom` needs an expr
    # and is not a fixed preset; `none` is our hard-cut option.
    "none", "fade", "smoothleft", "smoothright", "wipeleft", "wiperight", "zoomin", "hblur",
    "slideleft", "slideright", "slideup", "slidedown",
    "wipeup", "wipedown", "smoothup", "smoothdown",
    "circleopen", "circleclose", "rectcrop", "radial", "pixelize", "dissolve",
    "diagtl", "diagtr", "diagbl", "diagbr", "squeezeh", "squeezev",
    "coverleft", "coverright", "revealleft", "revealright",
    "circlecrop", "distance", "fadeblack", "fadewhite", "fadegrays", "fadefast", "fadeslow",
    "vertopen", "vertclose", "horzopen", "horzclose",
    "hlslice", "hrslice", "vuslice", "vdslice",
    "wipetl", "wipetr", "wipebl", "wipebr",
    "hlwind", "hrwind", "vuwind", "vdwind",
    "coverup", "coverdown", "revealup", "revealdown",
)
TRANSITION_MIN_SEC = 0.125
TRANSITION_MAX_SEC = 1.0
TRANSITION_DEFAULT_SEC = 0.4

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
DEFAULT_BGM = "studio/assets/audio/Night_Snow_Asher_Fulero.mp3"  # repo-root relative
DEFAULT_MASTER_RESOLUTION = [1920, 1080]
DEFAULT_NATIVE_VIDEO_RESOLUTION = [640, 360]
DEFAULT_FPS = 24
DEFAULT_THEME = "Solid Pitch-Black Canvas, Crisp White Line Art"
DEFAULT_NARRATOR = "Warm, empathetic adult female voice in American English"
DEFAULT_PALETTE = {
    "electric_purple": "Mental exhaustion, screen stimulation, battery depletion",
    "crimson_red": "Nervous system alarm, functional freeze cage, stress trap",
    "mint_green": "Micro-movement release, vagal reset, safety, calm recovery",
}
IMAGE_THEME = "Black ink doodle stickman on cream textured paper, minimal, humorous"

# Keys that are aliases of a canonical shot field. They are consumed by the
# adapters and never copied into ``Shot.extra``.
_SHOT_ALIAS_KEYS = {
    "clip", "scene_id", "duration", "shot_sec", "visual_prompt", "start_time", "end_time", "narration",
}
_SHOT_FIELD_ORDER = (
    "id", "title", "asset_type", "duration_sec", "start_sec", "end_sec", "prompt",
    "vo_en", "spoken_en", "text_stamp", "motion", "image_file", "first_frame_guide",
    "ending_frame_state", "cue_start", "cue_end", "subtitles", "transition_out",
)
_MANIFEST_KNOWN_KEYS = {
    "schema", "project_slug", "title", "asset_type", "timing_source", "aspect_ratio",
    "resolution", "native_resolution", "fps", "theme", "narrator", "palette", "audio",
    "publish", "clips", "seo_metadata", "stitching_guide",
}


class ManifestError(ValueError):
    """Raised when a project has no readable manifest or an invalid one."""


def _round3(value: Optional[float]) -> Optional[float]:
    if value is None:
        return None
    return round(float(value), 3)


def _as_int(value: Any, default: Optional[int] = None) -> Optional[int]:
    if value is None or value == "":
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_float(value: Any, label: str) -> float:
    """Strict numeric parse that turns a bad value into a ManifestError instead of a bare ValueError."""
    try:
        result = float(value)
    except (TypeError, ValueError):
        raise ManifestError(f"{label} must be a number, got {value!r}") from None
    if result != result or result in (float("inf"), float("-inf")):
        raise ManifestError(f"{label} must be finite, got {value!r}")
    return result


def _parse_transition_out(value: Any, shot_id: Any) -> Optional[Dict[str, Any]]:
    """Parse one shot's transition contract without silently disabling it.

    ``None`` is the canonical representation for an omitted/``none`` transition.
    Enabled transitions are normalised to exactly ``{"type": ..., "duration_sec": ...}``
    so callers can safely hash the specification and quantise it against the
    manifest frame rate later.  The duration bounds are deliberately checked on
    the authored value; frame quantisation belongs to the stitcher.
    """
    if value is None:
        return None
    label = f"shot {shot_id}: transition_out"
    if not isinstance(value, dict):
        raise ManifestError(f"{label} must be an object with type and optional duration_sec, got {value!r}")
    if "type" not in value:
        raise ManifestError(f"{label}.type is required; expected one of {TRANSITION_TYPES}")
    transition_type = value.get("type")
    if not isinstance(transition_type, str):
        raise ManifestError(f"{label}.type must be a string, got {transition_type!r}")
    transition_type = transition_type.strip().lower()
    if transition_type not in TRANSITION_TYPES:
        raise ManifestError(
            f"{label}.type must be one of {TRANSITION_TYPES}, got {transition_type!r}"
        )

    if transition_type == "none":
        if "duration_sec" in value and value.get("duration_sec") not in (None, ""):
            raise ManifestError(f"{label}.duration_sec must be omitted for type 'none'")
        return None

    raw_duration = value.get("duration_sec", TRANSITION_DEFAULT_SEC)
    if isinstance(raw_duration, bool):
        raise ManifestError(f"{label}.duration_sec must be a finite number, got {raw_duration!r}")
    try:
        duration = float(raw_duration)
    except (TypeError, ValueError):
        raise ManifestError(f"{label}.duration_sec must be a finite number, got {raw_duration!r}") from None
    if not math.isfinite(duration):
        raise ManifestError(f"{label}.duration_sec must be finite, got {raw_duration!r}")
    if not (TRANSITION_MIN_SEC <= duration <= TRANSITION_MAX_SEC):
        raise ManifestError(
            f"{label}.duration_sec must be within [{TRANSITION_MIN_SEC}, {TRANSITION_MAX_SEC}] seconds, "
            f"got {raw_duration!r}"
        )
    return {"type": transition_type, "duration_sec": _round3(duration)}


def _as_resolution(value: Any, label: str, default: List[int]) -> List[int]:
    """Resolution must be a [width, height] pair of positive integers."""
    if value is None or value == "":
        return list(default)
    if isinstance(value, str):
        parts = [p for p in value.lower().replace("x", " ").replace(",", " ").split() if p]
        value = parts
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        raise ManifestError(f"{label} must be [width, height], got {value!r}")
    try:
        w, h = int(value[0]), int(value[1])
    except (TypeError, ValueError):
        raise ManifestError(f"{label} must be [width, height] integers, got {value!r}") from None
    if w <= 0 or h <= 0:
        raise ManifestError(f"{label} must be positive, got {value!r}")
    return [w, h]


def master_resolution_for(aspect_ratio: str) -> List[int]:
    """1080p master size for the aspect ratio (portrait projects master at 1080x1920)."""
    return [1080, 1920] if str(aspect_ratio).strip() == "9:16" else list(DEFAULT_MASTER_RESOLUTION)


def shot_id_of(data: Dict[str, Any]) -> Optional[int]:
    """Return the shot id from any of the legacy spellings (id / clip / scene_id)."""
    for key in ("id", "clip", "scene_id"):
        if data.get(key) is not None:
            return _as_int(data.get(key))
    return None


@dataclass
class Shot:
    id: int
    title: str = ""
    asset_type: str = "video"
    duration_sec: float = 0.0
    start_sec: Optional[float] = None
    end_sec: Optional[float] = None
    prompt: str = ""
    vo_en: str = ""
    spoken_en: str = ""
    text_stamp: str = ""
    motion: str = ""
    image_file: str = ""
    first_frame_guide: str = ""
    ending_frame_state: str = ""
    cue_start: Optional[int] = None
    cue_end: Optional[int] = None
    subtitles: Dict[str, Any] = field(default_factory=dict)
    extra: Dict[str, Any] = field(default_factory=dict)
    # Transition into the next shot.  ``None`` means the legacy hard cut.
    transition_out: Optional[Dict[str, Any]] = None

    # ------------------------------------------------------------------ io
    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {}
        for key in _SHOT_FIELD_ORDER:
            value = getattr(self, key)
            if value is None or value == "" or value == {}:
                continue
            if key in ("duration_sec", "start_sec", "end_sec"):
                value = _round3(value)
            out[key] = value
        for key, value in self.extra.items():
            if key not in out and key not in _SHOT_ALIAS_KEYS:
                out[key] = value
        return out

    @classmethod
    def from_dict(cls, data: Dict[str, Any], default_asset_type: str = "video") -> "Shot":
        """Read a shot written by this module or by hand in manifest.json.
        Legacy aliases are accepted here too so a hand-edited manifest never breaks."""
        sid = shot_id_of(data)
        if sid is None:
            raise ManifestError(f"shot without id/clip/scene_id: {data!r}")
        asset_type = str(data.get("asset_type") or default_asset_type).lower()
        if asset_type not in ASSET_TYPES:
            raise ManifestError(f"shot {sid}: asset_type must be one of {ASSET_TYPES}, got {asset_type!r}")
        duration = data.get("duration_sec", data.get("duration", data.get("shot_sec")))
        motion = str(data.get("motion") or "")
        if motion and motion not in MOTIONS:
            raise ManifestError(f"shot {sid}: motion must be one of {MOTIONS}, got {motion!r}")
        known = set(_SHOT_FIELD_ORDER) | _SHOT_ALIAS_KEYS | {"extra"}
        extra = {k: v for k, v in data.items() if k not in known}
        extra.update(data.get("extra") or {})
        start_raw = data.get("start_sec", data.get("start_time"))
        end_raw = data.get("end_sec", data.get("end_time"))
        return cls(
            id=sid,
            title=str(data.get("title") or ""),
            asset_type=asset_type,
            duration_sec=_as_float(duration, f"shot {sid}: duration_sec") if duration not in (None, "") else 0.0,
            start_sec=_round3(_as_float(start_raw, f"shot {sid}: start_sec")) if start_raw not in (None, "") else None,
            end_sec=_round3(_as_float(end_raw, f"shot {sid}: end_sec")) if end_raw not in (None, "") else None,
            prompt=str(data.get("prompt") or data.get("visual_prompt") or ""),
            vo_en=str(data.get("vo_en") or data.get("narration") or ""),
            spoken_en=str(data.get("spoken_en") or ""),
            text_stamp=str(data.get("text_stamp") or ""),
            motion=motion,
            image_file=str(data.get("image_file") or ""),
            first_frame_guide=str(data.get("first_frame_guide") or ""),
            ending_frame_state=str(data.get("ending_frame_state") or ""),
            cue_start=_as_int(data.get("cue_start")),
            cue_end=_as_int(data.get("cue_end")),
            subtitles=dict(data.get("subtitles") or {}),
            transition_out=_parse_transition_out(data.get("transition_out"), sid),
            extra=extra,
        )

    @classmethod
    def from_plan_clip(cls, data: Dict[str, Any]) -> "Shot":
        """Adapter for a legacy plan.json ``clips[]`` item (short-form video shot)."""
        shot = cls.from_dict(data, default_asset_type="video")
        if not shot.title:
            shot.title = f"Clip {shot.id}"
        if shot.duration_sec <= 0:
            shot.duration_sec = 10.0
        return shot

    @classmethod
    def from_storyboard_scene(cls, data: Dict[str, Any], zh: Optional[Dict[str, Any]] = None) -> "Shot":
        """Adapter for a legacy storyboard.json scene (long-form image shot)."""
        shot = cls.from_dict(data, default_asset_type="image")
        if not shot.title:
            shot.title = shot.text_stamp or f"Scene {shot.id}"
        if not shot.motion:
            shot.motion = "zoom_in"
        if not shot.image_file:
            shot.image_file = f"assets/scene_{shot.id:02d}.jpg"
        if zh:
            for key in ("narration_zh", "text_stamp_zh"):
                if zh.get(key) and key not in shot.extra:
                    shot.extra[key] = zh[key]
        return shot

    # ------------------------------------------------------------- helpers
    @property
    def is_image(self) -> bool:
        return self.asset_type == "image"

    @property
    def is_code(self) -> bool:
        """An image shot drawn by code (``code_scene``, see studio/code_scene.py) instead of
        a generated still: animate renders it, image generation and SR skip it."""
        return self.is_image and isinstance(self.extra.get("code_scene"), dict)

    @property
    def speech_text(self) -> str:
        """Text to feed TTS: spoken_en (numbers spelled out) wins over vo_en."""
        return self.spoken_en or self.vo_en

    def validate(self) -> List[str]:
        problems: List[str] = []
        if self.id <= 0:
            problems.append(f"shot {self.id}: id must be positive")
        if self.duration_sec <= 0:
            problems.append(f"shot {self.id}: duration_sec must be positive")
        if self.is_image and not self.image_file and not self.is_code:
            problems.append(f"shot {self.id}: image shot needs image_file")
        if not self.is_image and not self.prompt:
            problems.append(f"shot {self.id}: video shot needs prompt")
        if not self.is_image:
            if self.duration_sec > 10.05:
                problems.append(f"shot {self.id}: video duration {self.duration_sec:.1f}s exceeds Google Flow 10.0s max platform limit")
            speech = self.extra.get("speech_sec")
            if speech is not None and float(speech) > self.duration_sec:
                problems.append(f"shot {self.id}: speech {float(speech):.2f}s exceeds clip duration {self.duration_sec:.1f}s")
        if self.start_sec is not None and self.end_sec is not None and self.end_sec < self.start_sec:
            problems.append(f"shot {self.id}: end_sec < start_sec")
        return problems


@dataclass
class Manifest:
    project_slug: str
    title: str = ""
    asset_type: str = "video"
    timing_source: str = "declared"
    aspect_ratio: str = "16:9"
    resolution: List[int] = field(default_factory=lambda: list(DEFAULT_MASTER_RESOLUTION))
    native_resolution: Optional[List[int]] = None
    fps: int = DEFAULT_FPS
    theme: str = DEFAULT_THEME
    narrator: str = DEFAULT_NARRATOR
    palette: Dict[str, str] = field(default_factory=dict)
    audio: Dict[str, Any] = field(default_factory=dict)
    publish: Dict[str, Any] = field(default_factory=dict)
    clips: List[Shot] = field(default_factory=list)
    seo_metadata: Dict[str, Any] = field(default_factory=dict)
    stitching_guide: List[Dict[str, Any]] = field(default_factory=list)
    extra: Dict[str, Any] = field(default_factory=dict)
    # provenance, not serialised
    source_file: str = ""
    source_format: str = "manifest"  # manifest | plan | storyboard

    # ------------------------------------------------------------- queries
    @property
    def shots(self) -> List[Shot]:
        return self.clips

    def shot_by_id(self, shot_id: int) -> Optional[Shot]:
        for shot in self.clips:
            if shot.id == shot_id:
                return shot
        return None

    def video_shots(self) -> List[Shot]:
        return [s for s in self.clips if not s.is_image]

    def image_shots(self) -> List[Shot]:
        return [s for s in self.clips if s.is_image]

    def total_duration(self) -> float:
        """Timeline length. With a voiceover timeline the last end_sec wins,
        otherwise the declared durations are summed."""
        if self.clips and all(s.end_sec is not None for s in self.clips):
            return round(max(s.end_sec for s in self.clips), 3)
        return round(sum(s.duration_sec for s in self.clips), 3)

    def _transition_problems(self) -> List[str]:
        """Return manifest-level transition errors without changing legacy validation."""
        enabled = [s for s in self.clips if s.transition_out]
        if not enabled:
            return []
        problems: List[str] = []
        # A transition run needs one media family from end to end.  Image and
        # video projects use different late-stage inputs (rendered image clips
        # versus the verified SR hard-cut base), so silently accepting a mixed
        # list would produce a plan whose source cannot be authenticated.
        shot_kinds = {shot.asset_type for shot in self.clips}
        if len(shot_kinds) != 1:
            problems.append(
                "transitions require all shots to use one asset_type; mixed image/video shot lists are unsupported"
            )
        elif self.asset_type not in shot_kinds:
            problems.append(
                f"manifest asset_type {self.asset_type!r} does not match its transition shot asset_type "
                f"{next(iter(shot_kinds))!r}"
            )
        if self.fps <= 0:
            problems.append(f"fps must be positive when transitions are enabled, got {self.fps!r}")
        for index, shot in enumerate(self.clips):
            if not shot.transition_out:
                continue
            if index == len(self.clips) - 1:
                problems.append(f"shot {shot.id}: the last shot cannot have a transition_out")
                continue
            next_shot = self.clips[index + 1]
            if next_shot.duration_sec <= 0:
                problems.append(
                    f"shot {shot.id}: transition_out targets shot {next_shot.id} with non-positive duration_sec"
                )
            elif float(shot.transition_out.get("duration_sec", 0.0)) >= float(next_shot.duration_sec):
                problems.append(
                    f"shot {shot.id}: transition duration must be shorter than next shot {next_shot.id}"
                )
        return problems

    def _ensure_transition_context(self) -> None:
        problems = self._transition_problems()
        if problems:
            raise ManifestError("; ".join(problems))

    def recompute_timeline(self, force: Optional[bool] = None) -> None:
        """Fill start_sec/end_sec cumulatively from duration_sec.

        ``force=None`` (default) follows the timing contract: a ``declared``
        timeline is owned by ``duration_sec`` and is always rebuilt (so an edited
        duration refreshes start/end/total on the next load); a ``voiceover``
        timeline keeps its cue-derived start/end and only fills gaps.
        """
        if force is None:
            force = self.timing_source == "declared"
        t = 0.0
        for shot in self.clips:
            if force or shot.start_sec is None or shot.end_sec is None:
                shot.start_sec = _round3(t)
                shot.end_sec = _round3(t + shot.duration_sec)
                t += shot.duration_sec
            else:
                t = shot.end_sec

    def validate(self) -> List[str]:
        problems: List[str] = []
        if self.asset_type not in ASSET_TYPES:
            problems.append(f"asset_type must be one of {ASSET_TYPES}")
        if self.timing_source not in TIMING_SOURCES:
            problems.append(f"timing_source must be one of {TIMING_SOURCES}")
        if not self.clips:
            problems.append("manifest has no clips")
        seen = set()
        for shot in self.clips:
            if shot.id in seen:
                problems.append(f"duplicate shot id {shot.id}")
            seen.add(shot.id)
            problems.extend(shot.validate())
        problems.extend(self._transition_problems())
        return problems

    # ------------------------------------------------------------------ io
    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "schema": SCHEMA,
            "project_slug": self.project_slug,
            "title": self.title,
            "asset_type": self.asset_type,
            "timing_source": self.timing_source,
            "aspect_ratio": self.aspect_ratio,
            "resolution": list(self.resolution),
        }
        if self.native_resolution:
            out["native_resolution"] = list(self.native_resolution)
        out.update({
            "fps": self.fps,
            "theme": self.theme,
            "narrator": self.narrator,
            "palette": dict(self.palette),
            "audio": dict(self.audio),
            "publish": dict(self.publish),
            "clips": [s.to_dict() for s in self.clips],
            "seo_metadata": dict(self.seo_metadata),
        })
        if self.stitching_guide:
            out["stitching_guide"] = list(self.stitching_guide)
        for key, value in self.extra.items():
            if key not in out:
                out[key] = value
        return out

    def save(self, path: str) -> str:
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(self.to_dict(), f, ensure_ascii=False, indent=2)
            f.write("\n")
        return path

    @classmethod
    def from_dict(cls, data: Dict[str, Any], project_slug: str = "") -> "Manifest":
        asset_type = str(data.get("asset_type") or "video").lower()
        if asset_type not in ASSET_TYPES:
            raise ManifestError(f"asset_type must be one of {ASSET_TYPES}, got {asset_type!r}")
        timing_source = str(data.get("timing_source") or "declared").lower()
        if timing_source not in TIMING_SOURCES:
            raise ManifestError(f"timing_source must be one of {TIMING_SOURCES}, got {timing_source!r}")
        clips = [Shot.from_dict(c, default_asset_type=asset_type) for c in data.get("clips", [])]
        extra = {k: v for k, v in data.items() if k not in _MANIFEST_KNOWN_KEYS}
        aspect_ratio = str(data.get("aspect_ratio") or "16:9")
        native = data.get("native_resolution")
        try:
            fps = int(data.get("fps") or DEFAULT_FPS)
        except (TypeError, ValueError):
            raise ManifestError(f"fps must be an integer, got {data.get('fps')!r}") from None
        manifest = cls(
            project_slug=str(data.get("project_slug") or project_slug),
            title=str(data.get("title") or ""),
            asset_type=asset_type,
            timing_source=timing_source,
            aspect_ratio=aspect_ratio,
            resolution=_as_resolution(data.get("resolution"), "resolution", master_resolution_for(aspect_ratio)),
            native_resolution=_as_resolution(native, "native_resolution", []) if native else None,
            fps=fps,
            theme=str(data.get("theme") or DEFAULT_THEME),
            narrator=str(data.get("narrator") or DEFAULT_NARRATOR),
            palette=dict(data.get("palette") or {}),
            audio=dict(data.get("audio") or {}),
            publish=dict(data.get("publish") or {}),
            clips=clips,
            seo_metadata=dict(data.get("seo_metadata") or {}),
            stitching_guide=list(data.get("stitching_guide") or []),
            extra=extra,
        )
        manifest._ensure_transition_context()
        return manifest

    @classmethod
    def from_plan(cls, data: Dict[str, Any], project_slug: str = "") -> "Manifest":
        """Adapter for a legacy plan.json (short-form)."""
        manifest = cls.from_dict(data, project_slug=project_slug)
        manifest.asset_type = "video"
        manifest.timing_source = str(data.get("timing_source") or "declared")
        manifest.clips = [Shot.from_plan_clip(c) for c in data.get("clips", [])]
        # Legacy plans stored the *generation* size (1280x720 / 640x360 / 360x640);
        # the master is always 1080p in the plan's own orientation.
        master = master_resolution_for(manifest.aspect_ratio)
        res = list(manifest.resolution)
        if res != master and min(res) < min(master):
            manifest.native_resolution = manifest.native_resolution or res
            manifest.resolution = master
        # Top-level profile keys of old plans belong in manifest.publish.
        for legacy_key, target_key in (("publish_profile", "profile"), ("generation_profile", "generation_profile")):
            value = manifest.extra.pop(legacy_key, None)
            if value and not manifest.publish.get(target_key):
                manifest.publish[target_key] = value
        manifest._ensure_transition_context()
        manifest.source_format = "plan"
        manifest.recompute_timeline(force=True)
        return manifest

    @classmethod
    def from_storyboard(
        cls,
        scenes: List[Dict[str, Any]],
        project_slug: str,
        zh_scenes: Optional[List[Dict[str, Any]]] = None,
        title: str = "",
    ) -> "Manifest":
        """Adapter for a legacy storyboard.json (long-form, top-level scene array)."""
        zh_by_id: Dict[int, Dict[str, Any]] = {}
        for z in zh_scenes or []:
            zid = shot_id_of(z)
            if zid is not None:
                zh_by_id[zid] = z
        shots = [Shot.from_storyboard_scene(s, zh_by_id.get(shot_id_of(s) or -1)) for s in scenes]
        manifest = cls(
            project_slug=project_slug,
            title=title,
            asset_type="image",
            timing_source="voiceover",
            theme=IMAGE_THEME,
            audio={"voiceover": "voiceover.mp3", "voiceover_cues": "voiceover.vtt",
                   "bgm": "assets/bgm.mp3", "whisper_words": "whisper_words.json"},
            clips=shots,
        )
        manifest._ensure_transition_context()
        manifest.source_format = "storyboard"
        manifest.recompute_timeline()
        return manifest


# ---------------------------------------------------------------------------
# Loading / saving
# ---------------------------------------------------------------------------

def find_manifest_path(project_dir: str) -> Optional[str]:
    """First existing file among manifest.json > plan.json > storyboard.json."""
    project_dir = os.path.abspath(project_dir)
    for name in MANIFEST_CANDIDATES:
        candidate = os.path.join(project_dir, name)
        if os.path.isfile(candidate):
            return candidate
    return None


def _read_json(path: str) -> Any:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def load_manifest(project_dir_or_file: str) -> Manifest:
    """Load a project's manifest from a directory (auto-detect) or an explicit file."""
    target = os.path.abspath(project_dir_or_file)
    if os.path.isdir(target):
        path = find_manifest_path(target)
        if not path:
            raise ManifestError(
                f"No manifest found in {target} (tried {', '.join(MANIFEST_CANDIDATES)}). "
                f"Run `python3 -m studio init {target}` first."
            )
        project_dir = target
    else:
        path = target
        project_dir = os.path.dirname(target)
        if not os.path.isfile(path):
            raise ManifestError(f"Manifest file not found: {path}")

    data = _read_json(path)
    slug = os.path.basename(project_dir.rstrip(os.sep))
    name = os.path.basename(path)

    schema = data.get("schema") if isinstance(data, dict) else None
    is_manifest_schema = isinstance(schema, str) and schema.startswith("stickman.manifest.")

    if isinstance(data, list):
        zh_path = os.path.join(project_dir, LEGACY_STORYBOARD_ZH_FILE)
        zh = _read_json(zh_path) if os.path.isfile(zh_path) else None
        manifest = Manifest.from_storyboard(data, slug, zh_scenes=zh if isinstance(zh, list) else None)
    elif isinstance(data, dict) and is_manifest_schema:
        if schema != SCHEMA:
            print(f"[!] {path}: schema {schema!r} differs from {SCHEMA!r}; reading with the current loader")
        manifest = Manifest.from_dict(data, project_slug=slug)
        manifest.source_format = "manifest"
        manifest.recompute_timeline()
    elif isinstance(data, dict) and name == MANIFEST_FILE:
        # A manifest.json must declare its schema; never fall back to the plan.json
        # adapter here (it would silently turn an image project into a video one).
        raise ManifestError(
            f"{path} has no 'schema' key (expected {SCHEMA!r}). Add it, or rebuild the file with "
            f"`python3 -m studio migrate {project_dir} --force`."
        )
    elif isinstance(data, dict) and "clips" in data:
        manifest = Manifest.from_plan(data, project_slug=slug)
    else:
        raise ManifestError(f"{path} is neither a manifest, a plan.json nor a storyboard.json")

    manifest.source_file = path
    if name == MANIFEST_FILE:
        manifest.source_format = "manifest"
    return manifest


def save_manifest(manifest: Manifest, project_dir: str, filename: str = MANIFEST_FILE) -> str:
    path = os.path.join(os.path.abspath(project_dir), filename)
    manifest.save(path)
    manifest.source_file = path
    manifest.source_format = "manifest"
    return path


def migrate_project(project_dir: str, write: bool = True, force: bool = False) -> Tuple[Manifest, Optional[str]]:
    """Convert plan.json / storyboard.json into manifest.json (legacy file is left in place)."""
    project_dir = os.path.abspath(project_dir)
    target = os.path.join(project_dir, MANIFEST_FILE)
    if os.path.isfile(target) and not force:
        manifest = load_manifest(target)
        return manifest, target
    # ``force`` must rebuild from the legacy file even when manifest.json exists,
    # so pick the legacy source explicitly instead of the directory auto-detect
    # (which prefers manifest.json).
    legacy = None
    for name in (LEGACY_PLAN_FILE, LEGACY_STORYBOARD_FILE):
        candidate = os.path.join(project_dir, name)
        if os.path.isfile(candidate):
            legacy = candidate
            break
    source = legacy or (target if os.path.isfile(target) else None)
    if source is None:
        raise ManifestError(
            f"No manifest found in {project_dir} (tried {', '.join(MANIFEST_CANDIDATES)})."
        )
    manifest = load_manifest(source)
    if not write:
        return manifest, None
    return manifest, save_manifest(manifest, project_dir)


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

def resolve_asset_path(project_dir: str, rel_or_abs: str) -> str:
    """Resolve a manifest path: absolute stays; otherwise project-relative first,
    then repo-root relative (for shared assets such as the default BGM)."""
    if not rel_or_abs:
        return ""
    if os.path.isabs(rel_or_abs):
        return rel_or_abs
    project_candidate = os.path.join(os.path.abspath(project_dir), rel_or_abs)
    if os.path.exists(project_candidate):
        return project_candidate
    repo_candidate = os.path.join(REPO_ROOT, rel_or_abs)
    if os.path.exists(repo_candidate):
        return repo_candidate
    return project_candidate


PREROLL_KEY = "preroll_sec"
# Standard cold open: the opening accent rings alone before the first word.
DEFAULT_PREROLL_SEC = 1.0


def preroll_sec(manifest: "Manifest") -> float:
    """``audio.preroll_sec``: silent head before the narration, where the opening accent
    rings alone. The shot timeline is unchanged; master, cards, chapters and the burned
    video are all shifted by it."""
    try:
        return max(0.0, float((manifest.audio or {}).get(PREROLL_KEY) or 0.0))
    except (TypeError, ValueError):
        return 0.0


def default_bgm_path() -> str:
    return os.path.join(REPO_ROOT, DEFAULT_BGM)


def clip_video_path(project_dir: str, shot_id: int) -> str:
    """Canonical rendered/generated clip location shared by both pipelines."""
    return os.path.join(os.path.abspath(project_dir), "clips", f"clip{shot_id}.mp4")


def find_clip_video(project_dir: str, shot_id: int) -> Optional[str]:
    """Accept the canonical name plus the zero-padded spellings older scripts wrote."""
    clips_dir = os.path.join(os.path.abspath(project_dir), "clips")
    for name in (f"clip{shot_id}.mp4", f"clip{shot_id:02d}.mp4", f"clip_{shot_id:02d}.mp4", f"clip{shot_id:03d}.mp4"):
        candidate = os.path.join(clips_dir, name)
        if os.path.isfile(candidate):
            return candidate
    return None


# ---------------------------------------------------------------------------
# Scaffolding
# ---------------------------------------------------------------------------

def new_manifest(
    project_slug: str,
    title: str,
    asset_type: str = "video",
    aspect_ratio: str = "16:9",
    num_clips: int = 15,
    default_shot_sec: float = 8.0,
    publish_profile: str = "",
    generation_profile: str = "",
    related_video_id: str = "",
    parent_project_slug: str = "",
) -> Manifest:
    """Scaffold a manifest for ``studio init`` using placeholder native dimensions.
    Generation validates actual provider output; image projects use voiceover timing."""
    if asset_type not in ASSET_TYPES:
        raise ManifestError(f"asset_type must be one of {ASSET_TYPES}")
    is_image = asset_type == "image"
    landscape = aspect_ratio != "9:16"
    master = master_resolution_for(aspect_ratio)
    native = None if is_image else (list(DEFAULT_NATIVE_VIDEO_RESOLUTION) if landscape else [360, 640])

    shots: List[Shot] = []
    for i in range(1, max(0, num_clips) + 1):
        if is_image:
            shots.append(Shot(
                id=i, title=f"Scene {i}", asset_type="image", duration_sec=default_shot_sec,
                prompt="", vo_en="", text_stamp="", motion="zoom_in",
                image_file=f"assets/scene_{i:02d}.jpg", cue_start=None, cue_end=None,
                transition_out=(
                    {"type": "fade", "duration_sec": TRANSITION_DEFAULT_SEC}
                    if (i < num_clips and round(float(default_shot_sec) * DEFAULT_FPS)
                        >= 2 * round(TRANSITION_DEFAULT_SEC * DEFAULT_FPS)) else None
                ),
            ))
        else:
            shots.append(Shot(
                id=i, title=f"Beat {i}", asset_type="video", duration_sec=default_shot_sec,
                prompt=f"Approximately {int(default_shot_sec)}-second video clip, {aspect_ratio} aspect ratio...",
                vo_en="", first_frame_guide="", ending_frame_state="",
            ))

    audio = {
        "voiceover": "voiceover.mp3" if is_image else "out/narration_master_en.wav",
        "voiceover_cues": "voiceover.vtt" if is_image else "",
        "whisper_words": "whisper_words.json" if is_image else "out/whisper_words.json",
        "bgm": DEFAULT_BGM,
        PREROLL_KEY: DEFAULT_PREROLL_SEC,
    }
    pub_dict: Dict[str, Any] = {"profile": publish_profile, "generation_profile": generation_profile}
    extra_dict: Dict[str, Any] = {}
    if not landscape:
        extra_dict["format"] = "short"
    if related_video_id:
        pub_dict["related_video_id"] = related_video_id
        extra_dict["related_video_id"] = related_video_id
    if parent_project_slug:
        extra_dict["parent_project_slug"] = parent_project_slug
    manifest = Manifest(
        project_slug=project_slug,
        title=title or "How-To Video Guide",
        asset_type=asset_type,
        timing_source="voiceover" if is_image else "declared",
        aspect_ratio=aspect_ratio,
        resolution=master,
        native_resolution=native,
        fps=DEFAULT_FPS,
        theme=IMAGE_THEME if is_image else DEFAULT_THEME,
        narrator=DEFAULT_NARRATOR,
        palette={} if is_image else dict(DEFAULT_PALETTE),
        audio=audio,
        publish=pub_dict,
        clips=shots,
        seo_metadata={
            "hook": f"Here is how to solve {title or 'this problem'} with a science-backed protocol.",
            "summary_bullets": [],
            "keywords": [],
            "hashtags": ["#Shorts", "#HowTo", "#Psychology"] if not landscape else ["#HowTo", "#Psychology", "#Neuroscience"],
            "primary_query": "",
            "secondary_queries": [],
        },
        extra=extra_dict,
    )
    manifest.recompute_timeline()
    return manifest


def shots_to_legacy_subtitles(manifest: Manifest) -> List[Dict[str, Any]]:
    """Legacy subtitle cards (one per shot) for SRT export when no Whisper cards exist."""
    manifest.recompute_timeline()
    subs: List[Dict[str, Any]] = []
    for shot in manifest.clips:
        info = shot.subtitles or {}
        en = info.get("en") or ([shot.vo_en] if shot.vo_en else [])
        zh = info.get("zh") or ([shot.extra["narration_zh"]] if shot.extra.get("narration_zh") else [])
        # The shot timeline is authoritative (it follows duration edits and `studio timing`);
        # the plan-era subtitles.start/end block is only a fallback when a shot has no times.
        start = shot.start_sec if shot.start_sec is not None else info.get("start", 0.0)
        end = shot.end_sec if shot.end_sec is not None else info.get("end", 0.0)
        subs.append({
            "start": float(start),
            "end": float(end),
            "zh": zh,
            "en": en,
            "words": info.get("words", info.get("words_data", [])),
        })
    return subs


__all__ = [
    "SCHEMA", "MANIFEST_FILE", "LEGACY_PLAN_FILE", "LEGACY_STORYBOARD_FILE", "MANIFEST_CANDIDATES",
    "ASSET_TYPES", "TIMING_SOURCES", "MOTIONS", "TRANSITION_TYPES", "TRANSITION_MIN_SEC",
    "TRANSITION_MAX_SEC", "TRANSITION_DEFAULT_SEC", "REPO_ROOT", "DEFAULT_BGM",
    "ManifestError", "Shot", "Manifest", "shot_id_of", "master_resolution_for",
    "find_manifest_path", "load_manifest", "save_manifest", "migrate_project",
    "resolve_asset_path", "default_bgm_path", "clip_video_path", "find_clip_video",
    "new_manifest", "shots_to_legacy_subtitles",
]
