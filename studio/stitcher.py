"""
stitcher.py - FFmpeg concatenation and bounded-memory image/video transitions.

The shot list comes from the project's manifest (manifest.json > plan.json >
storyboard.json); every shot's rendered file is located with
``studio.manifest.find_clip_video`` (clip1.mp4 / clip01.mp4 / clip_01.mp4).
The return path stays ``out/final_stitched.mp4``. Video transition rendering
also publishes ``out/final_1080p_raw.mp4`` after SR.

An authored ``Shot.transition_out`` belongs to the boundary after that shot.
It is rendered at the beginning of the following shot: the previous shot's
last frame is held for the quantised transition duration and xfade starts at
offset zero against the following shot. Each emitted segment keeps exactly the
shot's cumulative-boundary frame budget, so the narration timeline is unchanged.
Image transitions operate on rendered clips. Video transitions operate after
the verified 1080p SR hard-cut base is available, then copy that base's whole
audio stream into the final raw output.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from typing import Any, Dict, List, Optional, Sequence, Tuple

from studio.manifest import (
    Manifest,
    ManifestError,
    find_clip_video,
    find_manifest_path,
    load_manifest,
)


STITCHED_NAME = "final_stitched.mp4"
CONCAT_LIST_NAME = ".concat_list.txt"
TRANSITION_PLAN_NAME = "transition_plan.json"
TRANSITION_PLAN_SCHEMA = "stickman.transition_plan.v2"
TRANSITION_SYNTHESIZER_REVISION = "transition-stitcher-v3"
VIDEO_SR_NATIVE_REL = os.path.join("out", "sr", "stitched_native.mp4")
VIDEO_SR_BASE_REL = os.path.join("out", "sr", "upscaled_hardcut.mp4")
VIDEO_TRANSITION_OUTPUT_REL = os.path.join("out", "final_1080p_raw.mp4")
FRAME_TOLERANCE = 1
DEFAULT_CRF = 18
DEFAULT_PRESET = "veryfast"
FILTER_THREADS = 1
FILTER_COMPLEX_THREADS = 1
ENCODER_THREADS = 2


def file_sha256(path: str) -> str:
    """Content identity independent of copied/preserved filesystem timestamps."""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def run_ffprobe(video_path: str) -> dict:
    """Compatibility probe used by older callers."""
    cmd = [
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration,size,bit_rate:stream=width,height,r_frame_rate,codec_name",
        "-of", "json", video_path,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        return {}
    try:
        return json.loads(res.stdout)
    except Exception:
        return {}


def _parse_rate(value: Any) -> float:
    text = str(value or "")
    if not text or text in ("0/0", "N/A"):
        return 0.0
    if "/" in text:
        numerator, denominator = text.split("/", 1)
        try:
            denominator_float = float(denominator)
            return float(numerator) / denominator_float if denominator_float else 0.0
        except (TypeError, ValueError):
            return 0.0
    try:
        return float(text)
    except (TypeError, ValueError):
        return 0.0


def _probe_clip_stats(path: str) -> Dict[str, Any]:
    """Return stable video stats used for validation, the plan, and signatures."""
    cmd = [
        "ffprobe", "-v", "error", "-select_streams", "v:0", "-count_packets",
        "-show_entries",
        "stream=width,height,r_frame_rate,avg_frame_rate,nb_frames,nb_read_packets,codec_name,pix_fmt,time_base",
        "-show_entries", "format=duration,size,bit_rate",
        "-of", "json", path,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"ffprobe failed for {path}: {res.stderr.strip()[-400:]}")
    try:
        data = json.loads(res.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"ffprobe returned invalid JSON for {path}: {exc}") from exc
    stream = (data.get("streams") or [{}])[0]
    fmt = data.get("format") or {}
    raw_frames = stream.get("nb_read_packets") or stream.get("nb_frames") or 0
    try:
        frames = int(raw_frames)
    except (TypeError, ValueError):
        frames = 0
    try:
        duration = float(fmt.get("duration") or 0.0)
    except (TypeError, ValueError):
        duration = 0.0
    try:
        size = int(fmt.get("size") or os.path.getsize(path))
    except (TypeError, ValueError, OSError):
        size = 0
    try:
        mtime_ns = int(os.stat(path).st_mtime_ns)
    except OSError:
        mtime_ns = 0
    fps = _parse_rate(stream.get("avg_frame_rate")) or _parse_rate(stream.get("r_frame_rate"))
    return {
        "width": int(stream.get("width") or 0),
        "height": int(stream.get("height") or 0),
        "fps": round(fps, 6),
        "frames": frames,
        "duration_sec": round(duration, 6),
        "codec_name": str(stream.get("codec_name") or ""),
        "pix_fmt": str(stream.get("pix_fmt") or ""),
        "time_base": str(stream.get("time_base") or ""),
        "size_bytes": size,
        "mtime_ns": mtime_ns,
        "sha256": file_sha256(path),
    }


def _probe_audio_stats(path: str) -> Dict[str, Any]:
    """Probe the first audio stream without decoding it.

    The late video-transition compositor carries this stream from the verified
    SR hard-cut base with ``-c:a copy``.  Keeping the probe separate from the
    video-only clip stats avoids changing the image transition signature while
    still allowing the output verifier to reject a dropped or altered track.
    """
    command = [
        "ffprobe", "-v", "error", "-select_streams", "a:0",
        "-show_entries",
        "stream=codec_name,codec_long_name,sample_rate,channels,time_base:format=duration",
        "-of", "json", path,
    ]
    result = subprocess.run(command, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"ffprobe audio probe failed for {path}: {result.stderr.strip()[-400:]}")
    try:
        payload = json.loads(result.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"ffprobe returned invalid audio JSON for {path}: {exc}") from exc
    streams = payload.get("streams") or []
    if not streams:
        return {"has_audio": False}
    stream = streams[0]
    fmt = payload.get("format") or {}
    try:
        duration = float(fmt.get("duration") or 0.0)
    except (TypeError, ValueError):
        duration = 0.0
    try:
        sample_rate = int(stream.get("sample_rate") or 0)
    except (TypeError, ValueError):
        sample_rate = 0
    try:
        channels = int(stream.get("channels") or 0)
    except (TypeError, ValueError):
        channels = 0
    return {
        "has_audio": True,
        "codec_name": str(stream.get("codec_name") or ""),
        "codec_long_name": str(stream.get("codec_long_name") or ""),
        "sample_rate": sample_rate,
        "channels": channels,
        "time_base": str(stream.get("time_base") or ""),
        "duration_sec": round(duration, 6),
    }


def _concat_entry(path: str) -> str:
    # concat demuxer quoting: single quotes inside the path become '\''
    return "file '" + path.replace("'", "'\\''") + "'\n"


def _scan_clip_ids(clips_dir: str) -> List[int]:
    ids: List[int] = []
    if not os.path.isdir(clips_dir):
        return ids
    for name in os.listdir(clips_dir):
        if not (name.startswith("clip") and name.endswith(".mp4")):
            continue
        digits = "".join(ch for ch in name[4:-4] if ch.isdigit())
        if digits:
            ids.append(int(digits))
    return sorted(set(ids))


def collect_clip_paths(project_dir: str, manifest: Optional[Manifest] = None,
                       num_clips: Optional[int] = None) -> List[str]:
    """Ordered clip files for the project. Raises FileNotFoundError listing the missing shots."""
    project_dir = os.path.abspath(project_dir)
    clips_dir = os.path.join(project_dir, "clips")

    if num_clips is not None:
        shot_ids = list(range(1, int(num_clips) + 1))
        hints = {}
    elif manifest is not None:
        shot_ids = [s.id for s in manifest.clips]
        hints = {s.id: s.asset_type for s in manifest.clips}
    else:
        shot_ids = _scan_clip_ids(clips_dir)
        hints = {}

    if not shot_ids:
        raise FileNotFoundError(f"No shots to stitch: no manifest shots and no clip*.mp4 in {clips_dir}")

    missing: List[str] = []
    clip_paths: List[str] = []
    for sid in shot_ids:
        path = find_clip_video(project_dir, sid)
        if path is None:
            missing.append(f"clip{sid}.mp4")
        else:
            clip_paths.append(path)

    if missing:
        kinds = {hints.get(sid, "") for sid in shot_ids}
        hint = ""
        if kinds == {"image"}:
            hint = " (image shots: run `studio animate` first)"
        elif kinds == {"video"}:
            hint = " (video shots: run `studio generate` first)"
        raise FileNotFoundError(f"Missing {len(missing)} clips: {', '.join(missing)}{hint}")
    return clip_paths


def _round_frame_boundary(seconds: float, fps: int) -> int:
    return int(round(float(seconds) * int(fps)))


def _timeline_rows(
    manifest: Manifest,
    clip_stats: Sequence[Dict[str, Any]],
    *,
    strict_clip_frames: bool = True,
    require_contiguous: bool = True,
) -> List[Dict[str, Any]]:
    """Build frame boundaries from cumulative timeline times without drift."""
    manifest.recompute_timeline()
    fps = int(manifest.fps)
    if fps <= 0:
        raise ManifestError(f"fps must be positive when stitching, got {manifest.fps!r}")
    if len(clip_stats) != len(manifest.clips):
        raise RuntimeError("internal transition error: clip stats and manifest shot counts differ")
    rows: List[Dict[str, Any]] = []
    previous_end_frame = 0
    for index, (shot, stats) in enumerate(zip(manifest.clips, clip_stats)):
        start_sec = float(shot.start_sec if shot.start_sec is not None else 0.0)
        end_sec = float(shot.end_sec if shot.end_sec is not None else start_sec + float(shot.duration_sec))
        start_frame = _round_frame_boundary(start_sec, fps)
        end_frame = _round_frame_boundary(end_sec, fps)
        target_frames = end_frame - start_frame
        if target_frames <= 0:
            raise ManifestError(
                f"shot {shot.id}: timeline duration rounds to {target_frames} frames at {fps}fps; "
                "duration_sec must be positive"
            )
        if require_contiguous and index == 0 and start_frame != 0:
            raise ManifestError(f"shot {shot.id}: timeline must start at 0 seconds for stitching")
        if require_contiguous and index and start_frame != previous_end_frame:
            raise ManifestError(
                f"shot {shot.id}: timeline boundary is not contiguous after frame {previous_end_frame}; "
                f"got start frame {start_frame} (start_sec={start_sec})"
            )
        actual_frames = int(stats.get("frames") or 0)
        if actual_frames <= 0:
            raise RuntimeError(f"shot {shot.id}: clip has no readable video frames: {stats}")
        shortfall = target_frames - actual_frames
        if strict_clip_frames and shortfall > FRAME_TOLERANCE:
            raise RuntimeError(
                f"shot {shot.id}: rendered clip is short by {shortfall} frame(s) "
                f"({actual_frames} present, {target_frames} required at {fps}fps)"
            )
        transition = shot.transition_out or {"type": "none", "duration_sec": 0.0}
        transition_type = str(transition.get("type") or "none").lower()
        requested = 0.0 if transition_type == "none" else float(transition.get("duration_sec", 0.4))
        duration_frames = 0 if transition_type == "none" else max(1, int(round(requested * fps)))
        actual_transition = duration_frames / fps if duration_frames else 0.0
        rows.append({
            "index": index,
            "shot_id": shot.id,
            "start_sec": round(start_sec, 6),
            "end_sec": round(end_sec, 6),
            "duration_sec": round(float(shot.duration_sec), 6),
            "start_frame": start_frame,
            "end_frame": end_frame,
            "target_frames": target_frames,
            "actual_frames": actual_frames,
            "shortfall_frames": max(0, shortfall),
            "transition_type": transition_type,
            "requested_transition_sec": round(requested, 6),
            "transition_frames": duration_frames,
            "transition_sec": round(actual_transition, 6),
            "transition_recommended": True,
        })
        previous_end_frame = end_frame
    expected_total = _round_frame_boundary(manifest.total_duration(), fps)
    if require_contiguous and previous_end_frame != expected_total:
        raise ManifestError(
            f"manifest timeline ends at frame {previous_end_frame}, expected {expected_total}; "
            "transition stitching requires contiguous shot boundaries"
        )
    for index, row in enumerate(rows[:-1]):
        if row["transition_type"] != "none":
            next_frames = rows[index + 1]["target_frames"]
            if row["transition_frames"] >= next_frames:
                raise ManifestError(
                    f"shot {row['shot_id']}: transition occupies all {next_frames} frames "
                    f"of next shot {rows[index + 1]['shot_id']}; shorten duration_sec"
                )
            if row["transition_frames"] * 2 > min(row["target_frames"], next_frames):
                raise ManifestError(
                    f"shot {row['shot_id']}: transition duration {row['transition_sec']:.6f}s "
                    f"must be at most half of the shorter adjacent shot "
                    f"({min(row['target_frames'], next_frames) / fps:.6f}s)"
                )
            row["transition_recommended"] = True
    return rows


def _signature_payload(
    manifest: Manifest,
    clip_paths: Sequence[str],
    clip_stats: Sequence[Dict[str, Any]],
    rows: Sequence[Dict[str, Any]],
) -> Dict[str, Any]:
    return {
        "revision": TRANSITION_SYNTHESIZER_REVISION,
        "manifest": {
            "project_slug": manifest.project_slug,
            "asset_type": manifest.asset_type,
            "fps": int(manifest.fps),
            "resolution": [int(manifest.resolution[0]), int(manifest.resolution[1])],
            "total_duration_sec": round(manifest.total_duration(), 6),
        },
        "shots": [
            {
                "shot_id": row["shot_id"],
                "start_sec": row["start_sec"],
                "end_sec": row["end_sec"],
                "duration_sec": row["duration_sec"],
                "target_frames": row["target_frames"],
                "transition": {
                    "type": row["transition_type"],
                    "duration_sec": row["requested_transition_sec"],
                    "frames": row["transition_frames"],
                    "actual_duration_sec": row["transition_sec"],
                },
            }
            for row in rows
        ],
        "clips": [
            {
                "shot_id": manifest.clips[index].id,
                "name": os.path.basename(path),
                "stat": dict(stats),
            }
            for index, (path, stats) in enumerate(zip(clip_paths, clip_stats))
        ],
    }


def transition_signature(manifest: Manifest, project_dir: str) -> str:
    """Return the input/config fingerprint for a stitch operation.

    The signature covers every shot's transition (including ``none``), source
    clip probe stats, frame geometry/rate, and timeline boundaries. A burn step
    can compare it with ``out/transition_plan.json`` before trusting the
    stitched asset.
    """
    manifest._ensure_transition_context()
    clip_paths = collect_clip_paths(project_dir, manifest)
    stats = [_probe_clip_stats(path) for path in clip_paths]
    rows = _timeline_rows(manifest, stats, strict_clip_frames=False, require_contiguous=False)
    payload = _signature_payload(manifest, clip_paths, stats, rows)
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _source_digest(paths: Sequence[str]) -> str:
    """Fingerprint an ordered set of source files for a transition plan."""
    records = []
    for path in paths:
        stats = _probe_clip_stats(path)
        records.append({
            "path": os.path.abspath(path),
            "sha256": stats["sha256"],
            "size_bytes": stats["size_bytes"],
        })
    encoded = json.dumps(records, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _video_transition_signature(
    manifest: Manifest,
    project_dir: str,
    source_video: str,
    source_stats: Optional[Dict[str, Any]] = None,
) -> str:
    """Include both the authored clip transition config and the SR base identity."""
    source_stats = source_stats or _probe_clip_stats(source_video)
    payload = {
        "mode": "video_post_sr",
        "transition_signature": transition_signature(manifest, project_dir),
        "source": {
            "path": os.path.abspath(source_video),
            "sha256": source_stats["sha256"],
            "stat": dict(source_stats),
        },
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _run_ffmpeg(command: Sequence[str], action: str) -> None:
    res = subprocess.run(list(command), capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"{action} failed: {res.stderr.strip()[-800:]}")


def _normalise_clip(
    source: str,
    destination: str,
    target_frames: int,
    actual_frames: int,
    width: int,
    height: int,
    fps: int,
) -> None:
    shortfall = target_frames - actual_frames
    if shortfall > FRAME_TOLERANCE:
        raise RuntimeError(
            f"clip {source} is short by {shortfall} frame(s); refusing to pad a damaged render"
        )
    scale = (
        f"scale={width}:{height}:force_original_aspect_ratio=decrease:flags=lanczos,"
        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=black"
    )
    filters = [f"fps={fps}", scale, "format=yuv420p", "setsar=1"]
    if shortfall == 1:
        filters.append("tpad=stop_mode=clone:stop=1")
    filters.extend([f"trim=end_frame={target_frames}", "setpts=PTS-STARTPTS", f"settb=1/{fps}"])
    command = [
        "ffmpeg", "-y", "-hide_banner", "-nostdin",
        "-filter_threads", str(FILTER_THREADS),
        "-filter_complex_threads", str(FILTER_COMPLEX_THREADS),
        "-i", source,
        "-map", "0:v:0", "-vf", ",".join(filters),
        "-an", "-frames:v", str(target_frames),
        "-c:v", "libx264", "-preset", DEFAULT_PRESET, "-crf", str(DEFAULT_CRF),
        "-pix_fmt", "yuv420p", "-r", str(fps), "-threads", str(ENCODER_THREADS),
        "-video_track_timescale", str(fps), destination,
    ]
    _run_ffmpeg(command, f"normalising {source}")
    info = _probe_clip_stats(destination)
    if (info["width"], info["height"], info["frames"]) != (width, height, target_frames):
        raise RuntimeError(
            f"normalised clip verification failed for {source}: "
            f"got {info['width']}x{info['height']} {info['frames']} frames, "
            f"expected {width}x{height} {target_frames} frames"
        )
    if info["fps"] and abs(float(info["fps"]) - fps) > 0.01:
        raise RuntimeError(f"normalised clip verification failed for {source}: fps {info['fps']} != {fps}")


def _extract_last_frame(source: str, destination: str, frame_index: int) -> None:
    # select retains one frame and no whole source clip is held in memory.
    select = f"select=eq(n\\,{int(frame_index)}),format=rgb24"
    command = [
        "ffmpeg", "-y", "-hide_banner", "-nostdin",
        "-filter_threads", str(FILTER_THREADS), "-i", source,
        "-vf", select, "-frames:v", "1", "-fps_mode", "vfr", destination,
    ]
    _run_ffmpeg(command, f"extracting the last frame from {source}")
    if not os.path.isfile(destination) or os.path.getsize(destination) <= 0:
        raise RuntimeError(f"last-frame extraction produced no image for {source}")


def _apply_transition(
    current_base: str,
    frame_image: str,
    destination: str,
    transition_type: str,
    transition_frames: int,
    target_frames: int,
    width: int,
    height: int,
    fps: int,
) -> None:
    duration = transition_frames / fps
    graph = (
        f"[0:v]trim=end_frame={transition_frames},setpts=PTS-STARTPTS,settb=1/{fps},"
        f"scale={width}:{height},format=yuv420p,setsar=1[hold];"
        f"[1:v]trim=end_frame={target_frames},setpts=PTS-STARTPTS,settb=1/{fps},"
        f"scale={width}:{height},format=yuv420p,setsar=1[current];"
        f"[hold][current]xfade=transition={transition_type}:duration={duration:.9f}:offset=0,"
        f"trim=end_frame={target_frames},setpts=PTS-STARTPTS,format=yuv420p,setsar=1[outv]"
    )
    command = [
        "ffmpeg", "-y", "-hide_banner", "-nostdin",
        "-filter_threads", str(FILTER_THREADS),
        "-filter_complex_threads", str(FILTER_COMPLEX_THREADS),
        "-loop", "1", "-framerate", str(fps), "-i", frame_image,
        "-i", current_base,
        "-filter_complex", graph, "-map", "[outv]", "-an",
        "-frames:v", str(target_frames),
        "-c:v", "libx264", "-preset", DEFAULT_PRESET, "-crf", str(DEFAULT_CRF),
        "-pix_fmt", "yuv420p", "-r", str(fps), "-threads", str(ENCODER_THREADS),
        "-video_track_timescale", str(fps), destination,
    ]
    _run_ffmpeg(command, f"applying {transition_type} transition")
    info = _probe_clip_stats(destination)
    if (info["width"], info["height"], info["frames"]) != (width, height, target_frames):
        raise RuntimeError(
            f"transition verification failed for {transition_type}: got "
            f"{info['width']}x{info['height']} {info['frames']} frames, "
            f"expected {width}x{height} {target_frames} frames"
        )


def _write_concat_list(path: str, entries: Sequence[str]) -> None:
    with open(path, "w", encoding="utf-8") as handle:
        for entry in entries:
            handle.write(_concat_entry(entry))


def _concat_to_path(list_file: str, destination: str, *, reencode: bool = False,
                    width: Optional[int] = None, height: Optional[int] = None,
                    fps: Optional[int] = None) -> None:
    if not reencode:
        command = [
            "ffmpeg", "-y", "-hide_banner", "-nostdin", "-f", "concat", "-safe", "0",
            "-i", list_file, "-c", "copy", destination,
        ]
    elif width and height and fps:
        command = [
            "ffmpeg", "-y", "-hide_banner", "-nostdin",
            "-filter_threads", str(FILTER_THREADS), "-filter_complex_threads", str(FILTER_COMPLEX_THREADS),
            "-f", "concat", "-safe", "0", "-i", list_file, "-map", "0:v:0", "-an",
            "-c:v", "libx264", "-preset", DEFAULT_PRESET, "-crf", str(DEFAULT_CRF),
            "-pix_fmt", "yuv420p", "-r", str(fps), "-threads", str(ENCODER_THREADS), destination,
        ]
    else:
        # Keep the existing video's audio behaviour for the legacy path.
        command = [
            "ffmpeg", "-y", "-hide_banner", "-nostdin", "-f", "concat", "-safe", "0",
            "-i", list_file,
            "-c:v", "libx264", "-preset", "fast", "-crf", "18", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "192k", destination,
        ]
    _run_ffmpeg(command, "FFmpeg concat")


def _atomic_copy(source: str, destination: str) -> None:
    """Copy one already-verified media file without exposing a partial output."""
    directory = os.path.dirname(os.path.abspath(destination))
    os.makedirs(directory, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(prefix=f".{os.path.basename(destination)}.", suffix=".part", dir=directory)
    os.close(fd)
    try:
        shutil.copyfile(source, temp_path)
        os.replace(temp_path, destination)
    except Exception:
        try:
            os.remove(temp_path)
        except OSError:
            pass
        raise


def _verify_video_shape(
    stats: Dict[str, Any],
    *,
    width: int,
    height: int,
    fps: int,
    frames: int,
    label: str,
) -> None:
    """Reject a base/output that would require implicit scaling or retiming."""
    if (stats.get("width"), stats.get("height")) != (int(width), int(height)):
        raise RuntimeError(
            f"{label} geometry {stats.get('width')}x{stats.get('height')} != {int(width)}x{int(height)}"
        )
    actual_fps = float(stats.get("fps") or 0.0)
    if not actual_fps or abs(actual_fps - int(fps)) > 0.01:
        raise RuntimeError(f"{label} fps {actual_fps:g} != manifest {int(fps)}")
    if int(stats.get("frames") or 0) != int(frames):
        raise RuntimeError(
            f"{label} has {int(stats.get('frames') or 0)} frames; manifest requires {int(frames)}"
        )


def _extract_video_segment(
    source: str,
    destination: str,
    *,
    start_frame: int,
    target_frames: int,
    width: int,
    height: int,
    fps: int,
    lossless: bool = False,
) -> None:
    """Extract one exact source timeline interval for bounded transition work."""
    graph = (
        f"trim=end_frame={int(target_frames)},"
        f"setpts=PTS-STARTPTS,format=yuv420p,setsar=1"
    )
    command = [
        "ffmpeg", "-y", "-hide_banner", "-nostdin",
        "-filter_threads", str(FILTER_THREADS),
        "-ss", f"{int(start_frame) / int(fps):.9f}",
        "-i", source,
        "-map", "0:v:0", "-vf", graph, "-an", "-frames:v", str(int(target_frames)),
        "-c:v", "libx264", "-preset", DEFAULT_PRESET, "-crf", str(0 if lossless else DEFAULT_CRF),
        "-pix_fmt", "yuv420p", "-r", str(int(fps)), "-fps_mode", "cfr",
        "-threads", str(ENCODER_THREADS), "-video_track_timescale", str(int(fps)), destination,
    ]
    end_frame = int(start_frame) + int(target_frames)
    _run_ffmpeg(command, f"extracting video frames {start_frame}:{end_frame}")
    stats = _probe_clip_stats(destination)
    _verify_video_shape(stats, width=width, height=height, fps=fps, frames=target_frames,
                        label=f"extracted segment {start_frame}:{end_frame}")


def _mux_audio_from_base(video_only: str, source_base: str, destination: str) -> None:
    """Attach the SR base's complete audio stream without re-encoding it."""
    source_audio = _probe_audio_stats(source_base)
    command = [
        "ffmpeg", "-y", "-hide_banner", "-nostdin",
        "-i", video_only, "-i", source_base,
        "-map", "0:v:0", "-map", "1:a:0?",
        "-c:v", "copy", "-c:a", "copy", "-map_metadata", "1",
        "-movflags", "+faststart", destination,
    ]
    _run_ffmpeg(command, "muxing the verified SR-base audio")
    output_audio = _probe_audio_stats(destination)
    _verify_audio_equivalence(source_audio, output_audio, label="transition output")


def _verify_audio_equivalence(
    source_audio: Dict[str, Any],
    output_audio: Dict[str, Any],
    *,
    label: str,
) -> None:
    """Check audio identity fields while allowing container time-base rewrites."""
    if bool(source_audio.get("has_audio")) != bool(output_audio.get("has_audio")):
        raise RuntimeError(
            f"transition output audio presence differs from SR base: "
            f"source={source_audio.get('has_audio')} output={output_audio.get('has_audio')}"
        )
    if source_audio.get("has_audio"):
        for key in ("codec_name", "sample_rate", "channels"):
            if output_audio.get(key) != source_audio.get(key):
                raise RuntimeError(
                    f"transition output audio {key}={output_audio.get(key)!r} "
                    f"does not match SR base {source_audio.get(key)!r}"
                )
        source_duration = float(source_audio.get("duration_sec") or 0.0)
        output_duration = float(output_audio.get("duration_sec") or 0.0)
        if source_duration and abs(output_duration - source_duration) > 0.1:
            raise RuntimeError(
                f"{label} audio duration {output_duration:.6f}s "
                f"does not match SR base {source_duration:.6f}s"
            )


def _atomic_plan_write(path: str, payload: Dict[str, Any]) -> None:
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(prefix=".transition_plan.", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.replace(temp_path, path)
    except Exception:
        try:
            os.remove(temp_path)
        except OSError:
            pass
        raise


def _plan_payload(
    manifest: Manifest,
    clip_paths: Sequence[str],
    clip_stats: Sequence[Dict[str, Any]],
    rows: Sequence[Dict[str, Any]],
    signature: str,
    output_stats: Dict[str, Any],
    *,
    mode: str = "image_stitch",
    source_payload: Optional[Dict[str, Any]] = None,
    output_path: Optional[str] = None,
) -> Dict[str, Any]:
    transitions = []
    for index, row in enumerate(rows):
        next_row = rows[index + 1] if index + 1 < len(rows) else None
        transitions.append({
            "shot_id": row["shot_id"],
            "type": row["transition_type"],
            "original_start_sec": row["start_sec"],
            "original_boundary_sec": next_row["start_sec"] if next_row else None,
            "applied_at_frame": next_row["start_frame"] if next_row else None,
            "applied_at_sec": round(next_row["start_frame"] / int(manifest.fps), 6) if next_row else None,
            "requested_duration_sec": row["requested_transition_sec"],
            "duration_frames": row["transition_frames"],
            "actual_duration_sec": row["transition_sec"],
            "target_frames": row["target_frames"],
            "recommended": row["transition_recommended"],
        })
    source_payload = source_payload or {
        "paths": [os.path.basename(path) for path in clip_paths],
        "sha256": _source_digest(clip_paths),
        "stats": [dict(stats) for stats in clip_stats],
    }
    output_rel = output_path or STITCHED_NAME
    return {
        "schema": TRANSITION_PLAN_SCHEMA,
        "mode": mode,
        "synthesizer_revision": TRANSITION_SYNTHESIZER_REVISION,
        "signature": signature,
        "fps": int(manifest.fps),
        "resolution": [int(manifest.resolution[0]), int(manifest.resolution[1])],
        "expected_total_frames": _round_frame_boundary(manifest.total_duration(), int(manifest.fps)),
        "total_frames": int(output_stats.get("frames") or 0),
        "transitions": transitions,
        "clip_stats": [
            {
                "shot_id": manifest.clips[index].id,
                "path": os.path.basename(path),
                **dict(stats),
                "expected_frames": rows[index]["target_frames"],
            }
            for index, (path, stats) in enumerate(zip(clip_paths, clip_stats))
        ],
        "output_stats": dict(output_stats),
        "source": source_payload,
        "output": {
            "path": output_rel,
            "sha256": output_stats.get("sha256"),
            "stat": dict(output_stats),
        },
        "output_path": output_rel,
    }


def _stitch_with_transitions(
    project_dir: str,
    manifest: Manifest,
    clip_paths: Sequence[str],
    output_file: str,
) -> str:
    manifest._ensure_transition_context()
    width, height = int(manifest.resolution[0]), int(manifest.resolution[1])
    fps = int(manifest.fps)
    clip_stats = [_probe_clip_stats(path) for path in clip_paths]
    rows = _timeline_rows(manifest, clip_stats)
    signature_payload = _signature_payload(manifest, clip_paths, clip_stats, rows)
    signature_bytes = json.dumps(
        signature_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    signature = hashlib.sha256(signature_bytes).hexdigest()
    out_dir = os.path.dirname(output_file)
    os.makedirs(out_dir, exist_ok=True)
    output_stats: Dict[str, Any]
    with tempfile.TemporaryDirectory(prefix=".transition-stitch-", dir=out_dir) as temp_dir:
        segments: List[str] = []
        for index, (path, row) in enumerate(zip(clip_paths, rows)):
            base = os.path.join(temp_dir, f"base-{index:04d}.mp4")
            _normalise_clip(path, base, row["target_frames"], row["actual_frames"], width, height, fps)
            if index == 0 or rows[index - 1]["transition_type"] == "none":
                segment = base
            else:
                frame_image = os.path.join(temp_dir, f"hold-{index:04d}.png")
                _extract_last_frame(segments[index - 1], frame_image, rows[index - 1]["target_frames"] - 1)
                segment = os.path.join(temp_dir, f"segment-{index:04d}.mp4")
                _apply_transition(
                    base, frame_image, segment,
                    rows[index - 1]["transition_type"], rows[index - 1]["transition_frames"],
                    row["target_frames"], width, height, fps,
                )
            segments.append(segment)

        list_file = os.path.join(temp_dir, "segments.txt")
        _write_concat_list(list_file, segments)
        assembled = os.path.join(temp_dir, "assembled.mp4")
        try:
            _concat_to_path(list_file, assembled)
        except RuntimeError:
            _concat_to_path(list_file, assembled, reencode=True, width=width, height=height, fps=fps)
        output_stats = _probe_clip_stats(assembled)
        expected_total = _round_frame_boundary(manifest.total_duration(), fps)
        if output_stats["frames"] <= 0:
            raise RuntimeError("stitched transition output has no video frames")
        if abs(int(output_stats["frames"]) - expected_total) > FRAME_TOLERANCE:
            raise RuntimeError(
                f"stitched transition output has {output_stats['frames']} frames; "
                f"manifest requires {expected_total} (tolerance {FRAME_TOLERANCE})"
            )
        if (output_stats["width"], output_stats["height"]) != (width, height):
            raise RuntimeError(
                f"stitched transition output geometry {output_stats['width']}x{output_stats['height']} "
                f"!= manifest {width}x{height}"
            )
        if output_stats["fps"] and abs(float(output_stats["fps"]) - fps) > 0.01:
            raise RuntimeError(f"stitched transition output fps {output_stats['fps']} != manifest {fps}")
        os.replace(assembled, output_file)
    output_rel = os.path.relpath(output_file, project_dir)
    plan = _plan_payload(
        manifest, clip_paths, clip_stats, rows, signature, output_stats,
        mode="image_stitch",
        output_path=output_rel,
    )
    _atomic_plan_write(os.path.join(project_dir, "out", TRANSITION_PLAN_NAME), plan)
    duration = float(output_stats.get("duration_sec") or 0.0)
    print(f"[+] Transition stitch complete! Output: {output_file} (Duration: {duration:.2f}s)")
    return output_file


def _late_verify_video_sr_base(manifest: Manifest, project_dir: str) -> str:
    """Import the SR gate only when a video transition run actually needs it."""
    try:
        from studio.super_resolution import verify_video_sr_base
    except (ImportError, AttributeError) as exc:
        raise RuntimeError(
            "video transitions require studio.super_resolution.verify_video_sr_base; "
            "run the SR pipeline update before stitching"
        ) from exc
    try:
        verified = verify_video_sr_base(manifest, project_dir)
    except Exception as exc:
        raise RuntimeError(f"verified SR hard-cut base is not ready: {exc}") from exc
    if not verified:
        raise RuntimeError("verify_video_sr_base returned no upscaled hard-cut path")
    expected = os.path.abspath(os.path.join(project_dir, VIDEO_SR_BASE_REL))
    actual = os.path.abspath(os.fspath(verified))
    if actual != expected:
        raise RuntimeError(
            f"verify_video_sr_base returned {actual}, expected the fixed path {expected}"
        )
    if not os.path.isfile(actual):
        raise RuntimeError(f"verified SR hard-cut base is missing: {actual}")
    return actual


def _plan_stat_matches(current: Dict[str, Any], expected: Dict[str, Any], *, label: str) -> None:
    """Compare the identity fields recorded in a transition plan."""
    required = ("sha256", "size_bytes", "mtime_ns", "width", "height", "frames", "fps")
    missing = [key for key in required if key not in expected]
    if missing:
        raise RuntimeError(f"{label} plan stat is incomplete ({', '.join(missing)}); rerun `studio stitch`")
    for key in ("sha256", "size_bytes", "mtime_ns", "width", "height", "frames"):
        if current.get(key) != expected.get(key):
            raise RuntimeError(
                f"{label} {key} changed: plan={expected.get(key)!r}, current={current.get(key)!r}"
            )
    expected_fps = float(expected.get("fps") or 0.0)
    current_fps = float(current.get("fps") or 0.0)
    if abs(current_fps - expected_fps) > 0.01:
        raise RuntimeError(f"{label} fps changed: plan={expected_fps:g}, current={current_fps:g}")


def _plan_path(project_dir: str, relative_path: str, *, label: str) -> str:
    if not isinstance(relative_path, str) or not relative_path:
        raise RuntimeError(f"transition plan has no {label} path")
    candidate = os.path.abspath(os.path.join(project_dir, relative_path))
    root = os.path.abspath(project_dir)
    try:
        inside = os.path.commonpath((root, candidate)) == root
    except ValueError:
        inside = False
    if not inside:
        raise RuntimeError(f"transition plan {label} path escapes the project: {relative_path!r}")
    return candidate


def composite_video_transitions(
    manifest: Manifest,
    project_dir: str,
    source_video: str,
    output: Optional[str] = None,
) -> str:
    """Apply authored transitions to a verified 1080p SR hard-cut base.

    ``source_video`` is supplied by ``verify_video_sr_base`` in the normal
    pipeline.  The function intentionally processes one cumulative timeline
    segment at a time, so the full video is never expanded into one large
    filter graph.  Video is assembled without audio and then the source
    base's complete audio stream is muxed with ``-c:a copy``.
    """
    project_dir = os.path.abspath(project_dir)
    manifest._ensure_transition_context()
    if manifest.asset_type != "video" or any(shot.asset_type != "video" for shot in manifest.clips):
        raise ManifestError("video post-SR transitions require a pure video manifest")
    if not any(shot.transition_out for shot in manifest.clips):
        raise ManifestError("composite_video_transitions requires at least one transition_out")
    source_video = os.path.abspath(os.fspath(source_video))
    if not os.path.isfile(source_video):
        raise FileNotFoundError(f"video transition source does not exist: {source_video}")

    width, height = int(manifest.resolution[0]), int(manifest.resolution[1])
    fps = int(manifest.fps)
    expected_total = _round_frame_boundary(manifest.total_duration(), fps)
    source_stats = _probe_clip_stats(source_video)
    _verify_video_shape(
        source_stats, width=width, height=height, fps=fps, frames=expected_total,
        label="verified SR hard-cut base",
    )
    source_audio = _probe_audio_stats(source_video)

    clip_paths = collect_clip_paths(project_dir, manifest)
    clip_stats = [_probe_clip_stats(path) for path in clip_paths]
    rows = _timeline_rows(manifest, clip_stats, strict_clip_frames=False, require_contiguous=True)
    if sum(int(row["target_frames"]) for row in rows) != expected_total:
        raise ManifestError("video transition boundaries do not sum to the manifest frame budget")
    signature = _video_transition_signature(manifest, project_dir, source_video, source_stats)
    output_file = os.path.abspath(output) if output else os.path.join(project_dir, VIDEO_TRANSITION_OUTPUT_REL)
    out_dir = os.path.dirname(output_file)
    os.makedirs(out_dir, exist_ok=True)

    output_stats: Dict[str, Any]
    with tempfile.TemporaryDirectory(prefix=".video-transition-", dir=out_dir) as temp_dir:
        segments: List[str] = []
        for index, row in enumerate(rows):
            base = os.path.join(temp_dir, f"base-{index:04d}.mp4")
            _extract_video_segment(
                source_video,
                base,
                start_frame=int(row["start_frame"]),
                target_frames=int(row["target_frames"]),
                width=width,
                height=height,
                fps=fps,
                lossless=index > 0 and rows[index - 1]["transition_type"] != "none",
            )
            if index == 0 or rows[index - 1]["transition_type"] == "none":
                segment = base
            else:
                frame_image = os.path.join(temp_dir, f"hold-{index:04d}.png")
                _extract_last_frame(segments[index - 1], frame_image, int(rows[index - 1]["target_frames"]) - 1)
                segment = os.path.join(temp_dir, f"segment-{index:04d}.mp4")
                _apply_transition(
                    base,
                    frame_image,
                    segment,
                    rows[index - 1]["transition_type"],
                    int(rows[index - 1]["transition_frames"]),
                    int(row["target_frames"]),
                    width,
                    height,
                    fps,
                )
            segments.append(segment)

        list_file = os.path.join(temp_dir, "segments.txt")
        _write_concat_list(list_file, segments)
        assembled = os.path.join(temp_dir, "assembled-video.mp4")
        # Every segment was encoded with the same geometry, rate, codec and
        # time base.  A stream-copy failure is therefore a hard error: falling
        # back to a hidden re-encode could alter the authored frame budget.
        _concat_to_path(list_file, assembled)
        assembled_stats = _probe_clip_stats(assembled)
        _verify_video_shape(
            assembled_stats, width=width, height=height, fps=fps, frames=expected_total,
            label="assembled transition video",
        )

        muxed = os.path.join(temp_dir, "muxed.mp4")
        _mux_audio_from_base(assembled, source_video, muxed)
        output_stats = _probe_clip_stats(muxed)
        _verify_video_shape(
            output_stats, width=width, height=height, fps=fps, frames=expected_total,
            label="video transition output",
        )
        os.replace(muxed, output_file)

    source_rel = os.path.relpath(source_video, project_dir)
    source_payload = {
        "path": source_rel if not source_rel.startswith("..") else source_video,
        "sha256": source_stats["sha256"],
        "stat": dict(source_stats),
        "audio": dict(source_audio),
    }
    native_path = os.path.join(project_dir, VIDEO_SR_NATIVE_REL)
    if os.path.isfile(native_path):
        native_stats = _probe_clip_stats(native_path)
        source_payload["native"] = {
            "path": os.path.relpath(native_path, project_dir),
            "sha256": native_stats["sha256"],
            "stat": native_stats,
        }
    output_rel = os.path.relpath(output_file, project_dir)
    plan = _plan_payload(
        manifest,
        clip_paths,
        clip_stats,
        rows,
        signature,
        output_stats,
        mode="video_post_sr",
        source_payload=source_payload,
        output_path=output_rel,
    )
    _atomic_plan_write(os.path.join(project_dir, "out", TRANSITION_PLAN_NAME), plan)
    duration = float(output_stats.get("duration_sec") or 0.0)
    print(f"[+] Video transition composite complete! Output: {output_file} (Duration: {duration:.2f}s)")
    return output_file


def verify_transition_output(manifest: Manifest, project_dir: str) -> str:
    """Strictly verify the current transition plan and return its trusted output."""
    project_dir = os.path.abspath(project_dir)
    manifest._ensure_transition_context()
    if not any(shot.transition_out for shot in manifest.clips):
        raise ManifestError("verify_transition_output requires at least one transition_out")
    plan_path = os.path.join(project_dir, "out", TRANSITION_PLAN_NAME)
    if not os.path.isfile(plan_path):
        raise RuntimeError(f"missing {TRANSITION_PLAN_NAME}; rerun `studio stitch`")
    try:
        with open(plan_path, "r", encoding="utf-8") as handle:
            plan = json.load(handle)
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"cannot read {TRANSITION_PLAN_NAME}: {exc}") from exc
    if not isinstance(plan, dict):
        raise RuntimeError(f"{TRANSITION_PLAN_NAME} must contain a JSON object; rerun `studio stitch`")
    if plan.get("schema") != TRANSITION_PLAN_SCHEMA:
        raise RuntimeError(
            f"stale {TRANSITION_PLAN_NAME} schema {plan.get('schema')!r}; rerun `studio stitch`"
        )

    expected_mode = "image_stitch" if manifest.asset_type == "image" else "video_post_sr"
    if plan.get("mode") != expected_mode:
        raise RuntimeError(
            f"{TRANSITION_PLAN_NAME} mode {plan.get('mode')!r} does not match {expected_mode!r}; "
            "rerun `studio stitch`"
        )
    source = plan.get("source")
    output = plan.get("output")
    if not isinstance(source, dict) or not isinstance(output, dict):
        raise RuntimeError(f"{TRANSITION_PLAN_NAME} has incomplete source/output identity; rerun `studio stitch`")

    if expected_mode == "image_stitch":
        clip_paths = collect_clip_paths(project_dir, manifest)
        current_source_digest = _source_digest(clip_paths)
        if source.get("sha256") != current_source_digest:
            raise RuntimeError("transition source clips changed; rerun `studio stitch`")
        current_signature = transition_signature(manifest, project_dir)
        output_file = _plan_path(project_dir, output.get("path"), label="output")
        expected_output = os.path.join(project_dir, "out", STITCHED_NAME)
        if output_file != os.path.abspath(expected_output):
            raise RuntimeError("image transition output must be out/final_stitched.mp4; rerun `studio stitch`")
        if plan.get("signature") != current_signature:
            raise RuntimeError("image transition configuration or source changed; rerun `studio stitch`")
        if not os.path.isfile(output_file):
            raise RuntimeError("image transition output is missing; rerun `studio stitch`")
        current_stats = _probe_clip_stats(output_file)
        _plan_stat_matches(current_stats, output.get("stat") or {}, label="image transition output")
        return output_file

    if manifest.asset_type != "video":
        raise ManifestError("video transition plan requires a video manifest")
    source_file = _late_verify_video_sr_base(manifest, project_dir)
    source_stats = _probe_clip_stats(source_file)
    source_path = source.get("path")
    if source_path != VIDEO_SR_BASE_REL:
        raise RuntimeError("transition source is not the fixed verified SR base; rerun `studio stitch`")
    if source.get("sha256") != source_stats.get("sha256"):
        raise RuntimeError("verified SR hard-cut base changed; rerun `studio stitch`")
    _plan_stat_matches(source_stats, source.get("stat") or {}, label="verified SR hard-cut base")
    current_signature = _video_transition_signature(manifest, project_dir, source_file, source_stats)
    if plan.get("signature") != current_signature:
        raise RuntimeError("video transition configuration, clips, or SR base changed; rerun `studio stitch`")
    output_file = _plan_path(project_dir, output.get("path"), label="output")
    expected_output = os.path.abspath(os.path.join(project_dir, VIDEO_TRANSITION_OUTPUT_REL))
    if output_file != expected_output:
        raise RuntimeError("video transition output must be out/final_1080p_raw.mp4; rerun `studio stitch`")
    if not os.path.isfile(output_file):
        raise RuntimeError("video transition output is missing; rerun `studio stitch`")
    current_stats = _probe_clip_stats(output_file)
    _verify_video_shape(
        current_stats,
        width=int(manifest.resolution[0]),
        height=int(manifest.resolution[1]),
        fps=int(manifest.fps),
        frames=_round_frame_boundary(manifest.total_duration(), int(manifest.fps)),
        label="video transition output",
    )
    _plan_stat_matches(current_stats, output.get("stat") or {}, label="video transition output")
    current_audio = _probe_audio_stats(output_file)
    source_audio = _probe_audio_stats(source_file)
    _verify_audio_equivalence(source_audio, current_audio, label="video transition output")
    return output_file


def stitch_project(project_dir: str, num_clips: Optional[int] = None, output: Optional[str] = None) -> str:
    """Stitch clips, using bounded-memory xfade segments when transitions are enabled."""
    project_dir = os.path.abspath(project_dir)
    clips_dir = os.path.join(project_dir, "clips")
    out_dir = os.path.join(project_dir, "out")
    os.makedirs(out_dir, exist_ok=True)
    output_file = os.path.abspath(output) if output else os.path.join(out_dir, STITCHED_NAME)
    os.makedirs(os.path.dirname(output_file), exist_ok=True)

    manifest: Optional[Manifest] = None
    if find_manifest_path(project_dir):
        # An invalid manifest must stop the run; falling back to clip-directory
        # scanning here would silently turn a requested transition into a cut.
        manifest = load_manifest(project_dir)
        if num_clips is not None and any(shot.transition_out for shot in manifest.clips):
            raise ManifestError(
                "--clips cannot be used when the manifest enables transitions; "
                "remove --clips so the manifest shot order and transition contract are authoritative"
            )

    expected = num_clips if num_clips is not None else (len(manifest.clips) if manifest else "clips dir scan")
    print(f"[*] Verifying clips in {clips_dir} (expected {expected})...")
    clip_paths = collect_clip_paths(project_dir, manifest, num_clips)

    if manifest is not None and any(shot.transition_out for shot in manifest.clips):
        if manifest.asset_type == "image":
            try:
                cached = verify_transition_output(manifest, project_dir)
            except (ManifestError, RuntimeError, OSError, ValueError):
                cached = ""
            if cached:
                print(f"[*] image transition output is current; reusing {cached}")
                return output_file
            return _stitch_with_transitions(project_dir, manifest, clip_paths, output_file)
        if manifest.asset_type != "video":
            raise ManifestError(f"unsupported transition asset_type {manifest.asset_type!r}")

        # The SR worker owns the authoritative native hard-cut and 1080p
        # upscaled hard-cut pair.  Verify both before exposing the native file
        # at the compatibility path, then composite transitions on the
        # already-upscaled base.  This avoids a second SR pass and keeps Foley
        # on the exact native timeline that the SR provenance authenticated.
        verified_base = _late_verify_video_sr_base(manifest, project_dir)
        native_path = os.path.join(project_dir, VIDEO_SR_NATIVE_REL)
        if not os.path.isfile(native_path):
            raise RuntimeError(f"verified native SR hard-cut source is missing: {native_path}")
        native_sha = file_sha256(native_path)
        if not os.path.isfile(output_file) or file_sha256(output_file) != native_sha:
            _atomic_copy(native_path, output_file)
        else:
            print(f"[*] native hard-cut compatibility output is current: {output_file}")
        try:
            cached = verify_transition_output(manifest, project_dir)
        except (ManifestError, RuntimeError, OSError, ValueError):
            cached = ""
        if cached:
            print(f"[*] video transition output is current; reusing {cached}")
            return output_file
        composite_video_transitions(
            manifest,
            project_dir,
            verified_base,
            output=os.path.join(project_dir, VIDEO_TRANSITION_OUTPUT_REL),
        )
        return output_file

    # A current SR run owns the frame-normalised native Foley timeline even
    # when every cut is hard. Keep standalone legacy stitching available only
    # when no SR receipt exists yet; a stale receipt requires an SR refresh.
    if (manifest is not None and manifest.asset_type == "video"
            and not manifest.image_shots() and num_clips is None
            and os.path.isfile(os.path.join(project_dir, "out", "sr", "sr_provenance.json"))):
        _late_verify_video_sr_base(manifest, project_dir)
        _atomic_copy(os.path.join(project_dir, VIDEO_SR_NATIVE_REL), output_file)
        try:
            os.remove(os.path.join(out_dir, TRANSITION_PLAN_NAME))
        except FileNotFoundError:
            pass
        print(f"[+] Verified native Foley timeline copied -> {output_file}")
        return output_file

    # Preserve the old concat path in the no-transition case, while writing to
    # a temporary output so a failed run cannot clobber a good stitched file.
    list_file = os.path.join(out_dir, CONCAT_LIST_NAME)
    _write_concat_list(list_file, clip_paths)
    temp_output = os.path.join(out_dir, f".{os.path.basename(output_file)}.part.mp4")
    try:
        _concat_to_path(list_file, temp_output)
    except RuntimeError:
        print("[!] Stream copy concat encountered issues. Retrying with safe re-encode...")
        _concat_to_path(list_file, temp_output, reencode=True)
    output_stats = _probe_clip_stats(temp_output)
    if output_stats["frames"] <= 0:
        try:
            os.remove(temp_output)
        except OSError:
            pass
        raise RuntimeError("FFmpeg concat produced no video frames")
    os.replace(temp_output, output_file)
    if manifest is not None:
        stale_plan = os.path.join(out_dir, TRANSITION_PLAN_NAME)
        try:
            os.remove(stale_plan)
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise RuntimeError(f"stitched output is ready but stale {TRANSITION_PLAN_NAME} could not be removed: {exc}") from exc
        declared = manifest.total_duration()
        dur = float(output_stats.get("duration_sec") or 0.0)
        if declared and abs(dur - declared) > 0.5:
            print(f"[!] stitched duration {dur:.2f}s differs from the manifest timeline {declared:.2f}s "
                  f"(run `studio timing --validate-clips`)")
    duration = float(output_stats.get("duration_sec") or 0.0)
    print(f"[+] Concatenation complete! Output: {output_file} (Duration: {duration:.2f}s)")
    return output_file


__all__ = [
    "STITCHED_NAME", "CONCAT_LIST_NAME", "TRANSITION_PLAN_NAME", "TRANSITION_PLAN_SCHEMA",
    "TRANSITION_SYNTHESIZER_REVISION", "VIDEO_SR_NATIVE_REL", "VIDEO_SR_BASE_REL",
    "VIDEO_TRANSITION_OUTPUT_REL", "run_ffprobe", "collect_clip_paths", "transition_signature",
    "composite_video_transitions", "verify_transition_output", "stitch_project", "file_sha256",
]
