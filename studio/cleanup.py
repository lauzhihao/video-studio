"""Shared, project-confined cleanup after an upload has been recorded.

Cloud backup is an independent operation. This module never uploads anything;
dry runs only read the project and return the deletion plan.
"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Tuple, Union


VIDEO_EXTENSIONS = frozenset({
    ".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v", ".wmv", ".flv",
    ".mpeg", ".mpg", ".m2v", ".mts", ".m2ts", ".ts", ".3gp", ".3g2",
    ".vob", ".ogv", ".f4v", ".mxf", ".h264", ".hevc",
})
AUDIO_EXTENSIONS = frozenset({
    ".wav", ".mp3", ".m4a", ".aac", ".flac", ".ogg", ".oga", ".opus",
    ".aif", ".aiff", ".wma", ".mka", ".caf", ".pcm", ".mp2", ".mpga",
    ".ac3", ".weba",
})
_PROJECT_MARKERS = ("manifest.json", "plan.json", "storyboard.json")


def _project_root(project_dir: Union[str, Path]) -> Path:
    requested = Path(project_dir).expanduser().absolute()
    if requested.is_symlink():
        raise ValueError(f"Cleanup does not follow a project-directory symlink: {requested}")
    root = requested.resolve(strict=True)
    if not root.is_dir():
        raise NotADirectoryError(f"Project directory not found: {project_dir}")
    # A repository, channel folder or home directory is not a single project.
    if not any((root / name).is_file() and not (root / name).is_symlink()
               for name in _PROJECT_MARKERS):
        raise ValueError(f"Cleanup requires a project manifest, plan or storyboard in {root}")
    return root


def _is_media_candidate(relative: Path) -> bool:
    extension = relative.suffix.lower()
    return (
        extension in VIDEO_EXTENSIONS
        or extension in AUDIO_EXTENSIONS
        or (relative.parts[:2] == ("assets", "sr") and extension == ".png")
    )


def _plan_media(root: Path) -> Tuple[List[Tuple[Path, int]], List[str], List[Dict[str, str]]]:
    files: List[Tuple[Path, int]] = []
    skipped: List[str] = []
    failures: List[Dict[str, str]] = []

    def walk_error(error: OSError) -> None:
        failures.append({"path": str(error.filename or root), "error": str(error)})
        print(f"  [!] Cannot inspect project media: {error}", file=sys.stderr)

    for current, directories, names in os.walk(root, followlinks=False, onerror=walk_error):
        current_path = Path(current)
        # Do not walk symlinked directories, even when they point inside the project.
        for name in list(directories):
            directory = current_path / name
            if directory.is_symlink():
                directories.remove(name)
                skipped.append(str(directory.relative_to(root)))
        for name in sorted(names):
            path = current_path / name
            relative = path.relative_to(root)
            if not _is_media_candidate(relative):
                continue
            try:
                info = path.lstat()
            except OSError as error:
                failures.append({"path": str(relative), "error": str(error)})
                print(f"  [!] Cannot inspect {relative}: {error}", file=sys.stderr)
                continue
            if stat.S_ISLNK(info.st_mode):
                skipped.append(str(relative))
            elif stat.S_ISREG(info.st_mode):
                files.append((relative, info.st_size))
    return files, skipped, failures


def _safe_regular_file(path: Path, root: Path) -> bool:
    try:
        relative = path.relative_to(root)
        parent = root
        for component in relative.parts[:-1]:
            parent /= component
            if parent.is_symlink() or not parent.is_dir():
                return False
        return not path.is_symlink() and stat.S_ISREG(path.lstat().st_mode)
    except (OSError, ValueError):
        return False


def _ensure_clip_thumbnails_before_purge(root: Path) -> Tuple[List[str], List[Dict[str, str]]]:
    """Keep small scene frames for post-publish X drafts before deleting clips."""
    created: List[str] = []
    failures: List[Dict[str, str]] = []
    clips = root / "clips"
    out = root / "out"
    if clips.is_symlink() or not clips.is_dir():
        return created, failures
    sources = [path for path in sorted(clips.glob("clip*.mp4"))
               if _safe_regular_file(path, root)]
    if not sources:
        return created, failures
    if out.is_symlink() or (out.exists() and not out.is_dir()):
        error = "out/ is not a regular project directory; thumbnail extraction skipped"
        failures.append({"path": "out", "error": error})
        print(f"  [!] {error}", file=sys.stderr)
        return created, failures
    out.mkdir(exist_ok=True)
    ffmpeg = os.environ.get("STUDIO_FFMPEG", "ffmpeg")
    for source in sources:
        thumbnail = out / f"{source.stem}_thumb.png"
        relative = str(thumbnail.relative_to(root))
        if _safe_regular_file(thumbnail, root) and thumbnail.stat().st_size:
            continue
        temporary: Path | None = None
        try:
            if thumbnail.is_symlink():
                raise ValueError("thumbnail path is a symlink")
            with tempfile.NamedTemporaryFile(dir=out, prefix=".clip-thumb-", suffix=".png", delete=False) as handle:
                temporary = Path(handle.name)
            result = subprocess.run(
                [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-i", str(source),
                 "-vf", "scale=512:512:force_original_aspect_ratio=decrease", "-frames:v", "1", str(temporary)],
                capture_output=True, text=True, timeout=30, check=False,
            )
            if result.returncode or not temporary.stat().st_size:
                raise RuntimeError(result.stderr.strip()[:500] or "ffmpeg produced no thumbnail")
            if out.is_symlink() or out.resolve() != root / "out":
                raise ValueError("out/ changed during thumbnail extraction")
            temporary.replace(thumbnail)
            created.append(relative)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            failures.append({"path": relative, "error": str(error)})
            print(f"  [!] Cannot retain {relative}: {error}", file=sys.stderr)
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError as error:
                    print(f"  [!] Cannot remove temporary thumbnail {temporary}: {error}", file=sys.stderr)
    return created, failures


def _unlink_confined(root: Path, relative: Path) -> int:
    """Delete through directory descriptors, without following a swapped symlink."""
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError(f"Not a project-relative path: {relative}")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    descriptor = os.open(root, flags)
    try:
        for component in relative.parts[:-1]:
            child = os.open(component, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        info = os.stat(relative.name, dir_fd=descriptor, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("media candidate is no longer a regular file")
        os.unlink(relative.name, dir_fd=descriptor)
        return info.st_size
    finally:
        os.close(descriptor)


def cleanup_project_media(project_dir: Union[str, Path], dry_run: bool = False) -> Dict[str, Any]:
    """Plan or remove all project-local audio/video and intermediate SR bitmaps.

    Metadata, scripts, subtitles, covers, original scene images and small clip
    thumbnails stay on disk. Failed deletions are reported separately and never
    contribute to reclaimed bytes. A dry run never extracts thumbnails or writes.
    """
    root = _project_root(project_dir)
    planned, skipped, failures = _plan_media(root)
    report: Dict[str, Any] = {
        "project_dir": str(root),
        "dry_run": dry_run,
        "planned_files": [{"path": str(path), "bytes": size} for path, size in planned],
        "planned_bytes": sum(size for _, size in planned),
        "purged_files": [],
        "freed_bytes": 0,
        "failed_files": failures,
        "skipped_symlinks": skipped,
        "thumbnails_created": [],
        "thumbnail_errors": [],
    }
    if dry_run:
        for relative, size in planned:
            print(f"  [DRY RUN] Would purge project media: {relative} ({size / (1024 * 1024):.1f} MB)")
        return report

    created, thumbnail_errors = _ensure_clip_thumbnails_before_purge(root)
    report["thumbnails_created"] = created
    report["thumbnail_errors"] = thumbnail_errors
    for relative, _ in planned:
        try:
            size = _unlink_confined(root, relative)
        except (OSError, ValueError) as error:
            report["failed_files"].append({"path": str(relative), "error": str(error)})
            print(f"  [!] Failed to purge {relative}: {error}", file=sys.stderr)
            continue
        report["purged_files"].append({"path": str(relative), "bytes": size})
        report["freed_bytes"] += size
        print(f"  [-] Purged project media: {relative} ({size / (1024 * 1024):.1f} MB)")
    return report


def purge_project_video_files(project_dir: Path, dry_run: bool = False) -> List[Tuple[Path, int]]:
    """Compatibility API: actual deletions, or the read-only plan for dry runs."""
    report = cleanup_project_media(project_dir, dry_run=dry_run)
    root = Path(report["project_dir"])
    records = report["planned_files"] if dry_run else report["purged_files"]
    return [(root / item["path"], item["bytes"]) for item in records]
