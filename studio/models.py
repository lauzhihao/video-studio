"""
models.py - LEGACY data structures for the original short-form ``plan.json``.

The production pipeline now runs on ``studio.manifest`` (``manifest.json``,
schema ``stickman.manifest.v1``), which reads plan.json and storyboard.json
through adapters. ``ProjectPlan`` / ``Clip`` / ``SubtitleItem`` are kept only
because older project scripts still load plan.json with them. New code should
call ``studio.manifest.load_manifest`` instead.
"""

from dataclasses import dataclass, field
from typing import Any, Dict, List
import json


@dataclass
class SubtitleItem:
    start: float
    end: float
    zh: List[str]
    en: List[str]

    def to_dict(self):
        return {
            "start": self.start,
            "end": self.end,
            "zh": self.zh,
            "en": self.en
        }

    @classmethod
    def from_dict(cls, data: dict) -> "SubtitleItem":
        return cls(
            start=float(data.get("start", 0.0)),
            end=float(data.get("end", 0.0)),
            zh=data.get("zh", []),
            en=data.get("en", [])
        )


@dataclass
class Clip:
    id: int
    title: str
    duration_sec: float
    prompt: str
    first_frame_guide: str
    ending_frame_state: str
    vo_en: str
    subtitles: SubtitleItem

    def to_dict(self):
        return {
            "id": self.id,
            "title": self.title,
            "duration_sec": self.duration_sec,
            "prompt": self.prompt,
            "first_frame_guide": self.first_frame_guide,
            "ending_frame_state": self.ending_frame_state,
            "vo_en": self.vo_en,
            "subtitles": self.subtitles.to_dict()
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Clip":
        return cls(
            id=int(data["id"]),
            title=data.get("title", f"Clip {data['id']}"),
            duration_sec=float(data.get("duration_sec", 10.0)),
            prompt=data.get("prompt", ""),
            first_frame_guide=data.get("first_frame_guide", ""),
            ending_frame_state=data.get("ending_frame_state", ""),
            vo_en=data.get("vo_en", ""),
            subtitles=SubtitleItem.from_dict(data.get("subtitles", {}))
        )


@dataclass
class ProjectPlan:
    project_slug: str
    title: str
    aspect_ratio: str  # "16:9" or "9:16"
    resolution: List[int]  # [width, height] e.g. [1280, 720]
    fps: int
    theme: str
    narrator: str
    palette: Dict[str, str]
    clips: List[Clip]
    stitching_guide: List[Dict[str, str]] = field(default_factory=list)
    seo_metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self):
        return {
            "project_slug": self.project_slug,
            "title": self.title,
            "aspect_ratio": self.aspect_ratio,
            "resolution": self.resolution,
            "fps": self.fps,
            "theme": self.theme,
            "narrator": self.narrator,
            "palette": self.palette,
            "clips": [c.to_dict() for c in self.clips],
            "stitching_guide": self.stitching_guide,
            "seo_metadata": self.seo_metadata
        }

    def save_json(self, path: str):
        with open(path, "w", encoding="utf-8") as f:
            json.dump(self.to_dict(), f, ensure_ascii=False, indent=2)

    @classmethod
    def load_json(cls, path: str) -> "ProjectPlan":
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        clips = [Clip.from_dict(c) for c in data.get("clips", [])]
        return cls(
            project_slug=data["project_slug"],
            title=data["title"],
            aspect_ratio=data.get("aspect_ratio", "16:9"),
            resolution=data.get("resolution", [1280, 720]),
            fps=data.get("fps", 24),
            theme=data.get("theme", "Solid Pitch-Black Canvas, Crisp White Line Art"),
            narrator=data.get("narrator", "Warm, empathetic adult female voice in American English"),
            palette=data.get("palette", {}),
            clips=clips,
            stitching_guide=data.get("stitching_guide", []),
            seo_metadata=data.get("seo_metadata", {})
        )
