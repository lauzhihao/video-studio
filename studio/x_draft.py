"""Prepare, relay and explicitly publish an X Article from a YouTube project.

prepare/validate work on local context and assets; push delivers a draft to the
Kaitox relay; publish drives the registered live Donut profile over background
CDP. Publication requires human authorization for X in the current scope. That
authorization remains valid for the approved task; YouTube approval, channel
configuration, relay acceptance and self-review cannot authorize X publishing.

The state file records real delivery/publication observations, not permission.
An uncertain external attempt is left for inspection instead of automatically
creating another draft. Ports are discovered at invocation time; no browser is
started or activated by this module.
"""

from __future__ import annotations

import contextlib
import datetime as _dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple, Union


TARGET_HANDLE = os.environ.get("X_TARGET_HANDLE", "@your_x_handle")
TARGET_DONUT_PROFILE = os.environ.get("X_TARGET_PROFILE", "channel-a")
TARGET_URL = "https://x.com/" + TARGET_HANDLE.lstrip("@")


def _target_email() -> str:
    from studio.single_account import account_email
    return account_email(TARGET_DONUT_PROFILE)
DEFAULT_RELAY_PORT = 8765
DEFAULT_RELAY_KIND = "x-article"
DEFAULT_PUSH_TIMEOUT = 120.0
DEFAULT_READ_TIMEOUT = 15.0

IMAGE_EXTENSIONS = {
    "JPEG": ".jpg",
    "JPG": ".jpg",
    "PNG": ".png",
    "WEBP": ".webp",
    "GIF": ".gif",
    "BMP": ".bmp",
    "TIFF": ".tif",
}
_YOUTUBE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{3,}$")
_UUID_RE = re.compile(
    r"(?i)\b[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\b"
)
_ID_AFTER_LABEL_RE = re.compile(r"(?i)\b(?:id|draft(?:\s+id)?)\s*[:=]\s*([A-Za-z0-9_-]+)")
_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\(([^)\s]+)(?:\s+['\"][^'\"]*['\"])?\)")
_REFERENCE_IMAGE_RE = re.compile(r"!\[[^\]]*\]\s*\[[^\]]*\]")
_HTML_IMAGE_RE = re.compile(r"<(?:img|picture|source)\b", re.IGNORECASE)
_YOUTUBE_SHORT_RE = re.compile(r"^https://youtu\.be/([A-Za-z0-9_-]+)$")
_YOUTUBE_SHORT_MD_RE = re.compile(
    r"^\[[^\]]*\]\(https://youtu\.be/([A-Za-z0-9_-]+)\)$"
)


class XDraftError(RuntimeError):
    """A deterministic preparation, validation, or delivery failure."""


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")


def _read_json(path: Path) -> Dict[str, Any]:
    try:
        with path.open("r", encoding="utf-8") as handle:
            value = json.load(handle)
    except FileNotFoundError as exc:
        raise XDraftError(f"missing JSON file: {path}") from exc
    except (OSError, ValueError) as exc:
        raise XDraftError(f"invalid JSON file {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise XDraftError(f"JSON file must contain an object: {path}")
    return value


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        raise XDraftError(f"cannot read {path}: {exc}") from exc


def _atomic_write(path: Path, data: bytes) -> None:
    """Write beside ``path`` and replace it atomically."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(temp_name)
        raise


def _atomic_write_json(path: Path, value: Mapping[str, Any]) -> None:
    _atomic_write(
        path,
        (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode(
            "utf-8"
        ),
    )


_HELD_PROJECT_LOCKS: Dict[Path, Tuple[int, Any]] = {}


@contextlib.contextmanager
def _project_lock(project_dir: Path) -> Iterator[None]:
    """Serialize prepare/push/state updates for one project (reentrant within process)."""
    lock_path = (project_dir / "publish" / "x" / ".lock").resolve()
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if lock_path in _HELD_PROJECT_LOCKS:
        depth, handle = _HELD_PROJECT_LOCKS[lock_path]
        _HELD_PROJECT_LOCKS[lock_path] = (depth + 1, handle)
        try:
            yield
        finally:
            cur_depth, cur_handle = _HELD_PROJECT_LOCKS[lock_path]
            if cur_depth > 1:
                _HELD_PROJECT_LOCKS[lock_path] = (cur_depth - 1, cur_handle)
            else:
                try:
                    import fcntl
                    fcntl.flock(cur_handle.fileno(), fcntl.LOCK_UN)
                finally:
                    cur_handle.close()
                    _HELD_PROJECT_LOCKS.pop(lock_path, None)
        return

    handle = lock_path.open("a+")
    try:
        try:
            import fcntl  # Unix hosts are the supported local environment.
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        except (ImportError, OSError) as exc:
            raise XDraftError(f"cannot acquire project X-draft lock {lock_path}: {exc}") from exc
        _HELD_PROJECT_LOCKS[lock_path] = (1, handle)
        try:
            yield
        finally:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            finally:
                _HELD_PROJECT_LOCKS.pop(lock_path, None)
    finally:
        handle.close()


def _project_dir(value: Union[os.PathLike, str]) -> Path:
    path = Path(value).expanduser().resolve()
    if not path.is_dir():
        raise XDraftError(f"project directory does not exist: {path}")
    return path


def _repo_root(project_dir: Path) -> Path:
    """Find the repository containing ``projects/<profile>/<slug>``.

    A project can live in a separate checkout. Falling back to the module's
    parent keeps the command useful for a directly supplied project path while
    still making all registry paths explicit and local.
    """
    for candidate in (project_dir, *project_dir.parents):
        if (candidate / "registry" / "channels").is_dir():
            return candidate
    return Path(__file__).resolve().parents[1]


def _distribution_path(project_dir: Path) -> Path:
    return _repo_root(project_dir) / "registry" / "x_distribution.json"


def _load_distribution(project_dir: Path) -> Dict[str, Any]:
    path = _distribution_path(project_dir)
    if not path.is_file():
        raise XDraftError(f"missing X distribution config: {path}")
    config = _read_json(path)
    target = config.get("target")
    if not isinstance(target, dict):
        raise XDraftError(f"{path} has no target object")
    if target.get("handle") != TARGET_HANDLE:
        raise XDraftError(f"X target handle must be {TARGET_HANDLE}; check {path}")
    if target.get("donut_profile") != TARGET_DONUT_PROFILE:
        raise XDraftError(
            f"X target Donut profile must be {TARGET_DONUT_PROFILE}; check {path}"
        )
    profiles = config.get("source_profiles")
    if not isinstance(profiles, list) or not all(isinstance(item, str) for item in profiles):
        raise XDraftError(f"{path} source_profiles must be a list of registry filenames")
    return config


def _source_profile(project_dir: Path, manifest: Mapping[str, Any]) -> str:
    publish = manifest.get("publish")
    configured = publish.get("profile") if isinstance(publish, dict) else ""
    if configured:
        return str(configured)
    parent = project_dir.parent.name
    from studio.channel_config import is_channel_key
    return parent if is_channel_key(parent) else ""


def _profile_values(value: Any) -> List[str]:
    """Return explicitly supplied publish/profile values from one record."""
    if not isinstance(value, dict):
        return []
    values: List[str] = []
    for key in ("publish_profile", "profile"):
        candidate = str(value.get(key) or "").strip()
        if candidate:
            values.append(candidate)
    return values


def _validate_profile_consistency(
    manifest: Mapping[str, Any], publication: Mapping[str, Any], channel: Mapping[str, Any], profile: str
) -> None:
    expected = str(profile or "").strip()
    if not expected:
        raise XDraftError("manifest has no publish profile and project folder has no channel profile")
    manifest_publish = manifest.get("publish")
    manifest_values = _profile_values(manifest_publish)
    if any(value != expected for value in manifest_values):
        raise XDraftError("manifest publish profile does not match the resolved source profile")
    supplied = _profile_values(publication)
    supplied.extend(_profile_values(publication.get("channel")))
    supplied.extend(_profile_values(channel))
    if any(value != expected for value in supplied):
        raise XDraftError("publication/channel profile does not match the manifest publish profile")


def _source_config(project_dir: Path, profile: str) -> Tuple[str, Dict[str, Any]]:
    config = _load_distribution(project_dir)
    allowed = list(config.get("source_profiles") or [])
    filename = f"{profile}.json" if not profile.endswith(".json") else profile
    if filename not in allowed:
        raise XDraftError(
            f"source profile {profile!r} is not in X distribution allowlist"
        )
    path = _repo_root(project_dir) / "registry" / "channels" / filename
    if not path.is_file():
        raise XDraftError(f"source channel registry file is missing: {path}")
    data = _read_json(path)
    return filename, data


def _publication(project_dir: Path, *, allow_scheduled: bool = False) -> Dict[str, Any]:
    """Read publication.json, refusing anything that is not live.

    ``allow_scheduled`` lets ``prepare`` and ``validate`` run against a
    SCHEDULED episode so the draft can be written the day before it airs, which
    is how the operator actually works. ``push`` never passes it: handing a
    draft to the relay for a video nobody can open yet is the thing this check
    exists to prevent.
    """
    path = project_dir / "publish" / "publication.json"
    publication = _read_json(path)
    publication_status = str(
        publication.get("status") or publication.get("publication_status") or ""
    ).upper()
    allowed = {"PUBLISHED", "SCHEDULED"} if allow_scheduled else {"PUBLISHED"}
    if publication_status not in allowed:
        raise XDraftError(
            "X draft requires publish/publication.json status="
            + " or ".join(sorted(allowed))
            + f" (found {publication_status or 'none'})"
        )
    privacy = publication.get("privacy")
    if publication_status == "PUBLISHED" and privacy is not None and str(privacy).lower() != "public":
        raise XDraftError("X draft requires a public YouTube publication")
    video_id = str(publication.get("video_id") or "").strip()
    if not video_id or not _YOUTUBE_ID_RE.fullmatch(video_id):
        raise XDraftError("publication.json has no valid video_id")
    url = str(publication.get("video_url") or "").strip()
    parsed = urllib.parse.urlparse(url)
    url_id = ""
    if parsed.hostname and parsed.hostname.lower() in {"youtu.be", "www.youtu.be"}:
        url_id = parsed.path.strip("/").split("/", 1)[0]
    elif parsed.hostname and parsed.hostname.lower() in {
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
    }:
        url_id = urllib.parse.parse_qs(parsed.query).get("v", [""])[0]
        if not url_id and parsed.path.startswith("/shorts/"):
            url_id = parsed.path.split("/", 2)[2]
    if url_id != video_id:
        raise XDraftError(
            f"publication video_url does not match video_id ({video_id!r} vs {url!r})"
        )
    publication["youtube_short_url"] = f"https://youtu.be/{video_id}"
    return publication


def _manifest(project_dir: Path) -> Dict[str, Any]:
    path = project_dir / "manifest.json"
    return _read_json(path)


def _clip_map(manifest: Mapping[str, Any]) -> Dict[str, Mapping[str, Any]]:
    clips = manifest.get("clips")
    if not isinstance(clips, list):
        raise XDraftError("manifest.json has no clips list")
    result: Dict[str, Mapping[str, Any]] = {}
    for clip in clips:
        if not isinstance(clip, dict) or clip.get("id") is None:
            continue
        result[str(clip["id"])] = clip
    if not result:
        raise XDraftError("manifest.json contains no usable clips")
    return result


def _safe_relative(project_dir: Path, raw: str, *, label: str) -> Tuple[Path, str]:
    value = str(raw or "").strip()
    if not value:
        raise XDraftError(f"{label} is empty")
    candidate = Path(value).expanduser()
    if candidate.is_absolute():
        resolved = candidate.resolve()
    else:
        resolved = (project_dir / candidate).resolve()
    try:
        relative = resolved.relative_to(project_dir)
    except ValueError as exc:
        raise XDraftError(f"{label} escapes the project directory: {value}") from exc
    return resolved, relative.as_posix()


def _image_info(path: Path) -> Tuple[str, str, int, int]:
    """Return (format, extension, width, height), validating image bytes."""
    try:
        from PIL import Image
    except ImportError as exc:  # Pillow is part of the workspace runtime.
        raise XDraftError("Pillow is required to validate X-draft images") from exc
    try:
        with Image.open(path) as image:
            image.verify()
            fmt = str(image.format or "").upper()
        with Image.open(path) as image:
            width, height = image.size
    except Exception as exc:
        raise XDraftError(f"image is not decodable: {path}: {exc}") from exc
    ext = IMAGE_EXTENSIONS.get(fmt)
    if not ext:
        raise XDraftError(f"unsupported image format {fmt!r}: {path}")
    return fmt, ext, int(width), int(height)


def _clip_asset_source(project_dir: Path, clip: Mapping[str, Any]) -> Tuple[Optional[Path], str]:
    extra = clip.get("extra") if isinstance(clip.get("extra"), dict) else {}
    candidates = [
        ("source_image_file", clip.get("source_image_file") or extra.get("source_image_file")),
        ("image_file", clip.get("image_file") or extra.get("image_file")),
    ]
    for label, raw in candidates:
        if not raw:
            continue
        path, relative = _safe_relative(project_dir, str(raw), label=label)
        if path.is_file():
            return path, relative
    return None, ""


def _video_candidates(project_dir: Path, scene_id: str) -> Iterable[Path]:
    try:
        number = int(scene_id)
    except ValueError:
        number = None
    names = [f"clip{scene_id}.mp4", f"clip_{scene_id}.mp4"]
    if number is not None:
        names.extend([f"clip{number:02d}.mp4", f"clip_{number:02d}.mp4"])
    for name in dict.fromkeys(names):
        yield project_dir / "clips" / name


def _thumb_candidates(project_dir: Path, scene_id: str) -> Iterable[Path]:
    try:
        number = int(scene_id)
    except ValueError:
        number = None
    names = [
        f"clip{scene_id}_thumb.png",
        f"clip_{scene_id}_thumb.png",
        f"clip{scene_id}_thumb.jpg",
    ]
    if number is not None:
        names.extend([
            f"clip{number:02d}_thumb.png",
            f"clip_{number:02d}_thumb.png",
            f"clip{number:02d}_thumb.jpg",
        ])
    for name in dict.fromkeys(names):
        yield project_dir / "out" / name


def _extract_frame(project_dir: Path, scene_id: str, output: Path) -> str:
    source = next((path for path in _video_candidates(project_dir, scene_id) if path.is_file()), None)
    if source is None:
        thumb = next((path for path in _thumb_candidates(project_dir, scene_id) if path.is_file()), None)
        if thumb is not None:
            output.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(thumb, output)
            return str(thumb.relative_to(project_dir).as_posix())
        raise XDraftError(f"scene {scene_id}: no image source and no clips/clipN.mp4")
    output.parent.mkdir(parents=True, exist_ok=True)
    command = [
        os.environ.get("STUDIO_FFMPEG", "ffmpeg"),
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(source),
        "-frames:v",
        "1",
        str(output),
    ]
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=float(os.environ.get("X_DRAFT_FFMPEG_TIMEOUT", "60")),
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise XDraftError(f"scene {scene_id}: ffmpeg frame extraction failed: {exc}") from exc
    if result.returncode != 0:
        detail = (result.stderr or "").strip()[-400:]
        raise XDraftError(f"scene {scene_id}: ffmpeg frame extraction failed: {detail}")
    if not output.is_file():
        raise XDraftError(f"scene {scene_id}: ffmpeg produced no frame")
    return str(source.relative_to(project_dir).as_posix())


def _research_documents(project_dir: Path) -> List[Dict[str, str]]:
    documents: List[Dict[str, str]] = []
    for name in ("research_dossier.md", "sources.json", "fact_map.json"):
        path = project_dir / name
        if not path.is_file():
            continue
        rel = path.relative_to(project_dir).as_posix()
        documents.append({"path": rel, "content": _read_text(path)})
    return documents


def _title(manifest: Mapping[str, Any], publication: Mapping[str, Any]) -> str:
    return str(
        publication.get("title")
        or manifest.get("title")
        or publication.get("video_id")
        or "YouTube production retrospective"
    ).strip()


def prepare_project(project: Union[os.PathLike, str], scenes: Optional[Sequence[str]] = None) -> Dict[str, Any]:
    """Create ``publish/x/context.json`` and copied scene/cover assets.

    ``scenes`` is a sequence of manifest clip ids.  The normal workflow passes
    four to six ids explicitly.  For a manual convenience invocation with no
    selection, the first five clips are used and recorded as a default choice.
    """
    project_dir = _project_dir(project)
    with _project_lock(project_dir):
        publication = _publication(project_dir, allow_scheduled=True)
        manifest = _manifest(project_dir)
        clips = _clip_map(manifest)
        profile = _source_profile(project_dir, manifest)
        filename, channel = _source_config(project_dir, profile)
        _validate_profile_consistency(manifest, publication, channel, profile)
        selected = [str(item).strip() for item in (scenes or []) if str(item).strip()]
        if not selected:
            selected = list(clips.keys())[:5]
        # Treat ``08`` and ``8`` as the same manifest clip id while preserving
        # the user's order in the generated context.
        selected = [
            (str(int(scene_id)) if scene_id.isdigit() and str(int(scene_id)) in clips else scene_id)
            for scene_id in selected
        ]
        if len(selected) < 4 or len(selected) > 6:
            raise XDraftError("prepare requires 4 to 6 scene ids")
        if len(set(selected)) != len(selected):
            raise XDraftError("prepare scene ids must be unique")
        unknown = [scene_id for scene_id in selected if scene_id not in clips]
        if unknown:
            raise XDraftError(f"manifest has no selected scene(s): {', '.join(unknown)}")

        x_dir = project_dir / "publish" / "x"
        assets_dir = x_dir / "assets"
        assets_dir.mkdir(parents=True, exist_ok=True)
        scene_context: List[Dict[str, Any]] = []
        for scene_id in selected:
            clip = clips[scene_id]
            source, source_rel = _clip_asset_source(project_dir, clip)
            extracted = False
            if source is None:
                # Use a deterministic temporary path, then rename based on the
                # actual image format after decode.  This keeps original bytes.
                temp_frame = assets_dir / f".scene_{int(scene_id) if scene_id.isdigit() else scene_id}.frame.png"
                source_rel = _extract_frame(project_dir, scene_id, temp_frame)
                source = temp_frame
                extracted = True
            fmt, ext, width, height = _image_info(source)
            asset_name = f"scene_{int(scene_id):02d}{ext}" if scene_id.isdigit() else f"scene_{scene_id}{ext}"
            asset_path = assets_dir / asset_name
            if source.resolve() != asset_path.resolve():
                shutil.copyfile(source, asset_path)
            if extracted:
                with contextlib.suppress(OSError):
                    source.unlink()
            asset_rel = asset_path.relative_to(x_dir).as_posix()
            scene_context.append(
                {
                    "scene_id": int(scene_id) if scene_id.isdigit() else scene_id,
                    "prompt": str(clip.get("prompt") or ""),
                    "asset_source": source_rel,
                    "asset_file": asset_rel,
                    "asset_format": fmt,
                    "width": width,
                    "height": height,
                    "source_channel": {
                        "profile": profile,
                        "registry_file": filename,
                        "name": channel.get("channel_name") or channel.get("name") or profile,
                        "handle": channel.get("handle") or "",
                    },
                    "public_url": publication["youtube_short_url"],
                }
            )

        cover_context: Optional[Dict[str, Any]] = None
        thumbnail_raw = publication.get("thumbnail") or "publish/thumbnail.jpg"
        thumbnail, thumbnail_rel = _safe_relative(project_dir, str(thumbnail_raw), label="thumbnail")
        if thumbnail.is_file():
            fmt, ext, width, height = _image_info(thumbnail)
            cover_path = assets_dir / f"cover{ext}"
            shutil.copyfile(thumbnail, cover_path)
            cover_context = {
                "asset_file": cover_path.relative_to(x_dir).as_posix(),
                "asset_source": thumbnail_rel,
                "asset_format": fmt,
                "width": width,
                "height": height,
            }

        context = {
            "schema": "video-studio.x-distribution.v1",
            "created_at": _now(),
            "target": {
                "platform": "x",
                "handle": TARGET_HANDLE,
                "url": TARGET_URL,
                "donut_profile": TARGET_DONUT_PROFILE,
            },
            "project": {
                "slug": project_dir.name,
                "title": _title(manifest, publication),
                "source_profile": profile,
                "source_registry_file": filename,
            },
            "publication": {
                "status": publication.get("status") or publication.get("publication_status"),
                "privacy": publication.get("privacy"),
                "video_id": publication["video_id"],
                "video_url": publication.get("video_url"),
                "youtube_short_url": publication["youtube_short_url"],
            },
            "youtube_short_url": publication["youtube_short_url"],
            "scenes": scene_context,
            "cover": cover_context,
            "research_documents": _research_documents(project_dir),
            "article_path": "publish/x/article.md",
            "asset_directory": "publish/x/assets",
            "scene_selection": "explicit" if scenes else "default_first_five",
        }
        _atomic_write_json(x_dir / "context.json", context)
        return context


def _context(project_dir: Path) -> Dict[str, Any]:
    return _read_json(project_dir / "publish" / "x" / "context.json")


def _article_path(project_dir: Path) -> Path:
    return project_dir / "publish" / "x" / "article.md"


def _image_refs(markdown: str) -> List[str]:
    return [match.group(1).strip() for match in _MD_IMAGE_RE.finditer(markdown)]


def _has_frontmatter(markdown: str) -> bool:
    lines = markdown.lstrip("\ufeff").splitlines()
    if not lines or lines[0].strip() != "---":
        return False
    return any(line.strip() in {"---", "..."} for line in lines[1:])


def _article_title(markdown: str, fallback: str) -> str:
    """Use the article's first H1 so the X title matches the authored draft."""
    for line in markdown.splitlines():
        match = re.match(r"^#\s+(.+?)\s*$", line)
        if match:
            return match.group(1).strip()
    return fallback.strip()


def _resolve_article_image(x_dir: Path, src: str) -> Tuple[Path, str]:
    if not src or src.startswith(("http://", "https://", "file://", "/")):
        raise XDraftError(f"article image must be a local asset path: {src!r}")
    decoded = urllib.parse.unquote(src)
    candidate = (x_dir / decoded).resolve()
    assets_dir = (x_dir / "assets").resolve()
    try:
        relative = candidate.relative_to(assets_dir)
    except ValueError as exc:
        raise XDraftError(f"article image is outside publish/x/assets: {src!r}") from exc
    if not candidate.is_file():
        raise XDraftError(f"article image is missing: {src!r}")
    return candidate, relative.as_posix()


def _expected_youtube_line(short_url: str, line: str) -> bool:
    naked = _YOUTUBE_SHORT_RE.fullmatch(line.strip())
    linked = _YOUTUBE_SHORT_MD_RE.fullmatch(line.strip())
    if naked:
        return naked.group(0) == short_url
    if linked:
        return linked.group(1) == short_url.rsplit("/", 1)[-1]
    return False


def validate_project(project: Union[os.PathLike, str]) -> Dict[str, Any]:
    """Validate article structure, asset containment/readability, and URL."""
    project_dir = _project_dir(project)
    publication = _publication(project_dir, allow_scheduled=True)
    manifest = _manifest(project_dir)
    profile = _source_profile(project_dir, manifest)
    _, channel = _source_config(project_dir, profile)
    _validate_profile_consistency(manifest, publication, channel, profile)
    context = _context(project_dir)
    article = _article_path(project_dir)
    if not article.is_file():
        raise XDraftError(f"missing article draft: {article}")
    markdown = _read_text(article)
    valid_action_sections = ("防御协议", "破局协议", "实操清单", "避坑指南", "落地清单", "实操复盘", "复盘与边界", "制作复盘")
    if not any(s in markdown for s in valid_action_sections):
        raise XDraftError(
            "article.md must include an action/protocol section (e.g. "
            + " / ".join(valid_action_sections)
            + ")"
        )
    valid_source_sections = ("数据信源", "核心信源", "事实出处", "参考资料")
    if not any(s in markdown for s in valid_source_sections):
        raise XDraftError(
            "article.md must include a sources section (e.g. "
            + " / ".join(valid_source_sections)
            + ")"
        )
    if _has_frontmatter(markdown):
        raise XDraftError("article.md frontmatter is unsupported; keep metadata in context.json")

    # AI 腔硬闸。slop-guard 对中文无效（按空格分词），所以走 studio.zh_slop。
    # 拦的是没有正当用途的硬缺陷与高风险分，方向性问题（写成作品赏析而非流程复盘）
    # 规则检不出来，那由 reference/x-drafts.md 的写作约束负责。
    from studio.zh_slop import analyze as _zh_analyze, evaluate_jev_ai_taste as _jev_ai_taste

    tone = _zh_analyze(markdown)
    if tone["hard_failures"]:
        raise XDraftError(
            "article.md AI 腔硬缺陷：" + "；".join(tone["hard_failures"])
            + "（详见 python3 -m studio zh-slop <article.md>）"
        )
    if tone["score"] >= 40:
        top = "；".join(f"{x['name']} {x['note']}" for x in tone["signals"][:2])
        raise XDraftError(
            f"article.md AI 腔风险 {tone['score']}/100 [{tone['verdict']}]，需低于 40。最强信号：{top}"
        )
    jev_state_path = project_dir / "publish" / "x" / "jev_state.json"
    if jev_state_path.is_file():
        jev_res = _jev_ai_taste(_read_json(jev_state_path))
        if jev_res.get("status") == "FAIL":
            raise XDraftError(
                "article.md Jev Layer 2 AI 味门禁未通过：" + "；".join(jev_res.get("failures") or [])
            )
    if _REFERENCE_IMAGE_RE.search(markdown):
        raise XDraftError("article.md only supports inline Markdown images, not reference-style images")
    if _HTML_IMAGE_RE.search(markdown):
        raise XDraftError("article.md only supports inline Markdown images, not HTML images")
    refs = _image_refs(markdown)
    if len(refs) < 4 or len(refs) > 6:
        raise XDraftError(f"article.md must contain 4 to 6 local images (found {len(refs)})")
    image_paths: List[Path] = []
    image_relatives: List[str] = []
    for src in refs:
        path, relative = _resolve_article_image(article.parent, src)
        _image_info(path)
        image_paths.append(path)
        image_relatives.append(f"assets/{relative}" if not relative.startswith("assets/") else relative)
    if len({path.resolve() for path in image_paths}) != len(image_paths):
        raise XDraftError("article.md must reference each resolved scene image only once")
    expected_assets = {
        str(item.get("asset_file"))
        for item in (context.get("scenes") or [])
        if isinstance(item, dict) and item.get("asset_file")
    }
    if expected_assets and not set(image_relatives).issubset(expected_assets):
        raise XDraftError("article.md references an image that was not selected by prepare")
    last_line = next((line.strip() for line in reversed(markdown.splitlines()) if line.strip()), "")
    short_url = str(context.get("youtube_short_url") or publication.get("youtube_short_url") or "")
    if not _expected_youtube_line(short_url, last_line):
        raise XDraftError(
            "article.md last non-empty line must be the exact YouTube short URL "
            "or a Markdown link to it"
        )
    if short_url != publication["youtube_short_url"]:
        raise XDraftError("context YouTube URL does not match publication.json")
    # Context entries are consumed by the parent article-writing workflow.  A
    # malformed context should fail before a relay request rather than silently
    # creating a draft with a different source video.
    context_target = context.get("target")
    if not isinstance(context_target, dict) or context_target.get("handle") != TARGET_HANDLE:
        raise XDraftError("context target handle is not the configured X account")
    context_project = context.get("project")
    if not isinstance(context_project, dict) or context_project.get("source_profile") != profile:
        raise XDraftError("context source profile does not match the manifest publish profile")
    _cover_path(project_dir, context)
    return {
        "project_dir": str(project_dir),
        "article": article,
        "markdown": markdown,
        "title": _article_title(
            markdown,
            str(context.get("project", {}).get("title") or _title({}, publication)),
        ),
        "youtube_short_url": short_url,
        "video_id": publication["video_id"],
        "image_paths": image_paths,
        "image_relatives": image_relatives,
    }


def _cover_path(project_dir: Path, context: Mapping[str, Any]) -> Optional[Path]:
    cover = context.get("cover")
    if not isinstance(cover, dict) or not cover.get("asset_file"):
        return None
    raw = str(cover["asset_file"])
    if Path(raw).is_absolute():
        raise XDraftError("context cover path must be project-relative")
    x_dir = project_dir / "publish" / "x"
    assets_dir = (x_dir / "assets").resolve()
    candidate = (x_dir / raw).resolve()
    try:
        candidate.relative_to(assets_dir)
    except ValueError as exc:
        raise XDraftError("context cover must be inside publish/x/assets") from exc
    if not candidate.is_file():
        raise XDraftError(f"context cover is missing: {raw}")
    _image_info(candidate)
    return candidate


def _hash_delivery_inputs(info: Mapping[str, Any], cover: Optional[Path]) -> str:
    digest = hashlib.sha256()
    digest.update(b"video-studio.x-draft.v1\0")
    for key in ("video_id", "youtube_short_url", "title"):
        digest.update(str(info.get(key) or "").encode("utf-8"))
        digest.update(b"\0")
    digest.update(TARGET_HANDLE.encode("utf-8"))
    digest.update(b"\0" + TARGET_DONUT_PROFILE.encode("utf-8") + b"\0")
    digest.update(str(info["markdown"]).encode("utf-8"))
    digest.update(b"\0")
    for path in info["image_paths"]:
        digest.update(Path(path).name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(Path(path).read_bytes())
        digest.update(b"\0")
    if cover is not None:
        digest.update(b"cover\0")
        digest.update(cover.name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(cover.read_bytes())
    return digest.hexdigest()


def _state_path(project_dir: Path) -> Path:
    return project_dir / "publish" / "x" / "state.json"


def _load_state(project_dir: Path) -> Dict[str, Any]:
    path = _state_path(project_dir)
    if not path.is_file():
        return {}
    return _read_json(path)


def _relay_settings() -> Tuple[str, Optional[str]]:
    raw_port = os.environ.get("KAITOX_RELAY_PORT", str(DEFAULT_RELAY_PORT))
    try:
        port = int(raw_port)
    except ValueError as exc:
        raise XDraftError("KAITOX_RELAY_PORT must be an integer") from exc
    if port <= 0 or port > 65535:
        raise XDraftError("KAITOX_RELAY_PORT is outside 1..65535")
    home = Path(os.environ.get("KAITOX_HOME", str(Path.home() / ".kaitox"))).expanduser()
    token: Optional[str] = None
    config_path = home / "config.json"
    if config_path.is_file():
        try:
            config = json.loads(config_path.read_text(encoding="utf-8"))
            if isinstance(config, dict) and isinstance(config.get("token"), str):
                token = config["token"]
        except (OSError, ValueError):
            # The relay itself treats an unreadable config as no token.  Do the
            # same without leaking its contents into stdout/stderr.
            token = None
    return f"http://127.0.0.1:{port}", token


def _relay_get(draft_id: str) -> Dict[str, Any]:
    """Read one relay draft through the configured local relay."""
    base, token = _relay_settings()
    url = f"{base}/{DEFAULT_RELAY_KIND}/drafts/{urllib.parse.quote(str(draft_id), safe='')}"
    request = urllib.request.Request(url, headers={"x-kaitox-token": token} if token else {})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=DEFAULT_READ_TIMEOUT) as response:
            body = response.read().decode("utf-8")
            value = json.loads(body or "{}")
    except (OSError, urllib.error.URLError, ValueError) as exc:
        raise XDraftError(f"relay readback failed: {exc}") from exc
    if not isinstance(value, dict):
        raise XDraftError("relay readback was not a JSON object")
    return value


def _parse_draft_id(stdout: str, stderr: str) -> Optional[str]:
    combined = f"{stdout}\n{stderr}"
    match = _UUID_RE.search(combined)
    if match:
        return match.group(0)
    match = _ID_AFTER_LABEL_RE.search(combined)
    return match.group(1) if match else None


def _push_command(article: Path, title: str, cover: Optional[Path]) -> List[str]:
    command = [os.environ.get("KAITOX_BIN", "kaitox"), "x", "push", str(article)]
    if cover is not None:
        command.extend(["--cover", str(cover)])
    if title:
        command.extend(["--title", title])
    return command


def _check_relay_readback(relay: Mapping[str, Any], draft_id: str, markdown: str) -> None:
    """Reject a readback that clearly belongs to another or altered draft."""
    returned_id = relay.get("id")
    if returned_id is not None and str(returned_id) != str(draft_id):
        raise XDraftError(
            f"relay returned a different draft id ({returned_id!r}, expected {draft_id!r})"
        )
    returned_markdown = relay.get("markdown")
    if returned_markdown is not None and str(returned_markdown) != markdown:
        raise XDraftError("relay draft Markdown differs from the validated article")


def _real_published_article_url(value: Any) -> bool:
    """Require the observed public URL for the configured X handle."""
    if not isinstance(value, str):
        return False
    parsed = urllib.parse.urlparse(value)
    expected = TARGET_HANDLE.removeprefix("@")
    return (parsed.scheme == "https" and parsed.netloc.lower() == "x.com"
            and re.fullmatch(rf"/{re.escape(expected)}/status/[0-9]+/?", parsed.path, re.IGNORECASE) is not None)


def _refuse_uncertain_publication(state: Mapping[str, Any]) -> None:
    if state.get("x_public_status") in {"publishing", "publish_unknown"}:
        raise XDraftError("previous X publication is uncertain; inspect the real article and publish/x/state.json before retrying")


def push_project(project: Union[os.PathLike, str]) -> Dict[str, Any]:
    """Validate, idempotently queue, and read back a Kaitox relay draft."""
    project_dir = _project_dir(project)
    with _project_lock(project_dir):
        _refuse_uncertain_publication(_load_state(project_dir))
        info = validate_project(project_dir)
        cover = _cover_path(project_dir, _context(project_dir))
        content_hash = _hash_delivery_inputs(info, cover)
        previous = _load_state(project_dir)
        if str(previous.get("delivery_status") or "") in {"starting", "delivery_unknown"}:
            raise XDraftError(
                "previous Kaitox delivery is uncertain; inspect publish/x/state.json "
                "before preparing any new push"
            )
        if previous.get("content_hash") == content_hash:
            prior_delivery = str(previous.get("delivery_status") or "")
            relay_status = str(previous.get("relay_status") or "")
            if previous.get("draft_id") and prior_delivery == "accepted" and relay_status in {
                "pending",
                "uploading",
                "done",
            }:
                state = dict(previous)
                state.update({"relay_status": relay_status, "updated_at": _now(), "reused": True})
                _atomic_write_json(_state_path(project_dir), state)
                return state
            raise XDraftError(
                "same article hash already has a non-retryable Kaitox attempt "
                f"({previous.get('delivery_status') or relay_status or 'unknown'}); "
                "inspect publish/x/state.json and relay before retrying"
            )

        state: Dict[str, Any] = {
            "schema": "video-studio.x-draft-state.v1",
            "project_slug": project_dir.name,
            "target": {"handle": TARGET_HANDLE, "donut_profile": TARGET_DONUT_PROFILE},
            "video_id": info["video_id"],
            "youtube_short_url": info["youtube_short_url"],
            "article": "publish/x/article.md",
            "content_hash": content_hash,
            "created_at": _now(),
            "delivery_status": "starting",
            "x_public_status": "not_checked",
        }
        if previous.get("draft_id"):
            state["supersedes"] = previous["draft_id"]
        _atomic_write_json(_state_path(project_dir), state)
        command = _push_command(info["article"], info["title"], cover)
        try:
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
                timeout=float(os.environ.get("X_DRAFT_PUSH_TIMEOUT", str(DEFAULT_PUSH_TIMEOUT))),
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            message = f"kaitox timed out after {exc.timeout}s; delivery_status=delivery_unknown"
            state.update(
                {
                    "delivery_status": "delivery_unknown",
                    "error": message,
                    "updated_at": _now(),
                }
            )
            _atomic_write_json(_state_path(project_dir), state)
            raise XDraftError(message) from exc
        except OSError as exc:
            state.update(
                {
                    "delivery_status": "delivery_unknown",
                    "error": f"kaitox invocation failed; delivery_status=delivery_unknown: {exc}",
                    "updated_at": _now(),
                }
            )
            _atomic_write_json(_state_path(project_dir), state)
            raise XDraftError(state["error"]) from exc

        draft_id = _parse_draft_id(result.stdout or "", result.stderr or "")
        if result.returncode != 0 or not draft_id:
            delivery_status = "delivery_unknown"
            state.update(
                {
                    "delivery_status": delivery_status,
                    "error": (result.stderr or result.stdout or "kaitox returned no draft id").strip()[-1000:],
                    "returncode": result.returncode,
                    "updated_at": _now(),
                }
            )
            _atomic_write_json(_state_path(project_dir), state)
            raise XDraftError(
                "kaitox did not provide a confirmed relay draft id; "
                f"delivery_status={delivery_status}"
            )

        state.update({"draft_id": draft_id})
        try:
            relay = _relay_get(draft_id)
            _check_relay_readback(relay, draft_id, info["markdown"])
        except XDraftError as exc:
            state.update({"delivery_status": "delivery_unknown", "relay_error": str(exc), "updated_at": _now()})
            _atomic_write_json(_state_path(project_dir), state)
            raise
        relay_status = str(relay.get("status") or "")
        state.update({"relay_status": relay_status, "updated_at": _now()})
        if relay_status not in {"pending", "uploading", "done"}:
            state["delivery_status"] = "delivery_unknown"
            state["error"] = f"relay returned unexpected status {relay_status!r}"
            _atomic_write_json(_state_path(project_dir), state)
            raise XDraftError(state["error"])
        state["delivery_status"] = "accepted"
        _atomic_write_json(_state_path(project_dir), state)
        return state


def publish_project(
    project: Union[os.PathLike, str],
    timeout: float = 120.0,
    cdp_port: Optional[int] = None,
) -> Dict[str, Any]:
    """Publish the explicitly human-authorized X task through background CDP.

    The caller must hold current, scoped human authorization; recorded YouTube
    publication is source validation, not X permission.
    """
    from studio.cdp_discovery import DiscoveryError, discover_endpoints, find_port_for_channel

    project_dir = _project_dir(project)
    with _project_lock(project_dir):
        previous = _load_state(project_dir)
        _refuse_uncertain_publication(previous)
        if previous.get("x_public_status") == "published" and _real_published_article_url(previous.get("article_url")):
            return previous
        # 2. Resolve CDP port for TARGET_DONUT_PROFILE (env X_TARGET_PROFILE)
        if cdp_port is None:
            try:
                resolved_port = find_port_for_channel(profile_email=TARGET_DONUT_PROFILE, auto_launch=False)
            except DiscoveryError as exc:
                raise XDraftError(
                    f"cannot publish: failed to locate live Donut profile for {TARGET_DONUT_PROFILE}: {exc}"
                ) from exc
        else:
            resolved_port = int(cdp_port)
            if not 0 < resolved_port <= 65535:
                raise XDraftError("CDP port must be between 1 and 65535")
            endpoint = next((ep for ep in discover_endpoints()
                             if ep.reachable and ep.port == resolved_port), None)
            if endpoint is None or _target_email() not in [email.lower() for email in endpoint.emails]:
                raise XDraftError(f"explicit port does not match live Donut profile {TARGET_DONUT_PROFILE}")

        # 1. Ensure project is validated and pushed to local Kaitox relay
        push_state = push_project(project_dir)
        draft_id = push_state.get("draft_id")
        if not draft_id:
            raise XDraftError("cannot publish: relay push state missing draft_id")

        if push_state.get("x_public_status") == "published" and push_state.get("article_url"):
            return push_state

        driver_script = _repo_root(project_dir) / "tools" / "x_publish_cdp.mjs"
        if not driver_script.is_file():
            raise XDraftError(f"CDP publish driver script missing: {driver_script}")

        shot_path = project_dir / "publish" / "x" / "published.png"
        command = [
            "node",
            str(driver_script),
            "--port",
            str(resolved_port),
            "--draft-id",
            str(draft_id),
            "--out-shot",
            str(shot_path),
            "--timeout",
            str(timeout),
        ]

        state = _load_state(project_dir)
        state.update({
            "x_public_status": "publishing",
            "published_at": None,
            "updated_at": _now(),
        })
        _atomic_write_json(_state_path(project_dir), state)

        try:
            print(f"[*] launching browser publish driver on port {resolved_port} (draft {draft_id})...", flush=True)
            proc = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=timeout + 30.0,
                check=False,
            )
            if proc.stderr:
                print(proc.stderr, end="", file=sys.stderr, flush=True)
        except subprocess.TimeoutExpired as exc:
            state.update({
                "x_public_status": "publish_unknown",
                "publish_error": f"browser publish timed out after {exc.timeout}s",
                "updated_at": _now(),
            })
            _atomic_write_json(_state_path(project_dir), state)
            raise XDraftError(state["publish_error"]) from exc
        except OSError as exc:
            state.update({
                "x_public_status": "publish_failed",
                "publish_error": f"invoking publish driver failed: {exc}",
                "updated_at": _now(),
            })
            _atomic_write_json(_state_path(project_dir), state)
            raise XDraftError(state["publish_error"]) from exc

        try:
            data = json.loads((proc.stdout or "").strip())
        except (ValueError, TypeError):
            data = None
        actual_url = data.get("article_url") if isinstance(data, dict) else None
        observed_success = (
            proc.returncode == 0 and isinstance(data, dict) and data.get("ok") is True
            and data.get("status") == "published" and _real_published_article_url(actual_url)
            and data.get("final_url") == actual_url and shot_path.is_file()
        )
        if not observed_success:
            message = (data.get("error") if isinstance(data, dict) else None) or "driver did not return verified real X status navigation and screenshot"
            state.update({
                "x_public_status": "publish_unknown",
                "publish_error": str(message)[-1000:],
                "returncode": proc.returncode,
                "updated_at": _now(),
            })
            _atomic_write_json(_state_path(project_dir), state)
            raise XDraftError(f"X publication is uncertain: {message}; automatic retry is blocked")

        state.update({
            "x_public_status": "published",
            "published_at": data.get("published_at") or _now(),
            "rest_id": data.get("rest_id"),
            "article_url": data.get("article_url"),
            "evidence_screenshot": "publish/x/published.png" if shot_path.is_file() else None,
            "updated_at": _now(),
        })
        _atomic_write_json(_state_path(project_dir), state)
        return state


def status_project(project: Union[os.PathLike, str]) -> Dict[str, Any]:
    """Read local state and, when a draft id exists, the relay status."""
    project_dir = _project_dir(project)
    state = _load_state(project_dir)
    if not state:
        context_path = project_dir / "publish" / "x" / "context.json"
        return {
            "project_slug": project_dir.name,
            "local_status": "prepared" if context_path.is_file() else "unprepared",
            "x_public_status": "not_checked",
        }
    result = dict(state)
    draft_id = result.get("draft_id")
    if draft_id:
        try:
            relay = _relay_get(str(draft_id))
            result["relay"] = {
                "id": str(relay.get("id") or draft_id),
                "status": relay.get("status"),
            }
            result["relay_status"] = relay.get("status")
        except XDraftError as exc:
            result["relay_error"] = str(exc)
    result.setdefault("x_public_status", "not_checked")
    return result


__all__ = [
    "TARGET_HANDLE",
    "TARGET_DONUT_PROFILE",
    "XDraftError",
    "prepare_project",
    "validate_project",
    "push_project",
    "publish_project",
    "status_project",
]

