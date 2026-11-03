"""
image_animator.py - Ken Burns engine for image shots (the /stickman-long leg).

Turns every ``asset_type == "image"`` shot of a manifest into a silent
``clips/clip{id}.mp4`` (same canonical name ``studio.stitcher`` consumes for
video shots), rendered with ffmpeg ``zoompan`` at the manifest resolution/fps.

The motions use the same ``scale=3840:-1`` pre-scale as the original
``render_video.py::render_single_clip`` (carsick project), then ``zoompan``
emits ``frames`` output frames at ``s=WxH:fps=F`` with a normalized eased
trajectory.

Public API
    build_zoompan_filter(motion, frames, width, height, fps) -> str
    render_image_shot(image_path, out_path, duration_sec, motion, *, width, height, fps, crf, preset, force) -> str
    animate_project(manifest, project_dir, *, workers=4, force=False, only_ids=None) -> List[dict]
    check_image_resolution(image_path, min_w=1920, min_h=1080) -> (w, h, ok)
    ensure_readable_image(image_path) -> (w, h)   # raises OSError; run before ffmpeg -loop 1 (it hangs on bad stills)
    probe_clip(path) -> dict(width, height, fps, frames, duration)
"""

from __future__ import annotations

import json
import hashlib
import os
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, Iterable, List, Optional, Tuple

from studio.manifest import MOTIONS, Manifest, Shot, clip_video_path, resolve_asset_path

# Keep legacy constants available; default zooms now make their main move early
# and continue with a small drift, while *_slow retains the original trajectory.
PRESCALE_WIDTH = 3840
ZOOM_STEP = 0.0006
ZOOM_MAX = 1.24
ZOOM_SLOW_MAX = 1.14
ZOOM_LEAD_SEC = 2.5
ZOOM_LEAD_SHARE = 0.82
PAN_ZOOM = 1.12
MIN_FRAMES = 12          # render_video.py clamps d= to at least 12 frames
DEFAULT_MOTION = "zoom_in"
MIN_CLIP_BYTES = 10000   # below this a file is treated as a broken partial render
FRAME_TOLERANCE = 1
RENDER_VERSION = "image-animator-v3"
CACHE_SIDECAR_SUFFIX = ".json"
# Wall-clock cap for one ffmpeg render: at least the floor, otherwise PER_SEC x clip
# duration (a 33 s carsick shot renders in ~9 s here, so 20x is a generous ceiling).
# ``ffmpeg -loop 1`` never exits on an undecodable still, hence the cap.
RENDER_TIMEOUT_FLOOR_SEC = 120.0
RENDER_TIMEOUT_PER_SEC = 20.0


# ---------------------------------------------------------------------------
# Filter graph
# ---------------------------------------------------------------------------

def build_zoompan_filter(motion: str, frames: int, width: int, height: int, fps: int) -> str:
    """Return the ``-vf`` string for one motion.

    ``frames`` is the ``d=`` parameter of zoompan (how many output frames the
    trajectory spans); the caller decides how many of them are actually kept
    with ``-t``. Default zooms complete 82% of their travel in the first 2.5s
    using quadratic ease-out, then drift through the remaining 18%. Shorter
    shots use ease-out across their full duration. Slow zooms and pans retain
    full-shot smoothstep, so every moving preset spans the entire shot.
    """
    motion = (motion or DEFAULT_MOTION).strip().lower()
    if motion not in MOTIONS:
        raise ValueError(f"unknown motion {motion!r}; expected one of {MOTIONS}")
    frames = int(frames)
    if frames < 1:
        raise ValueError(f"frames must be >= 1, got {frames}")
    tail = f":d={frames}:s={int(width)}x{int(height)}:fps={int(fps)}"
    centre = "x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'"
    progress = f"clip(on/{max(1, frames - 1)},0,1)"
    smooth = f"(({progress})*({progress})*(3-2*({progress})))"
    lead_frames = max(1, int(round(ZOOM_LEAD_SEC * fps)))
    if frames - 1 <= lead_frames:
        zoom_progress = f"(1-pow(1-({progress}),2))"
    else:
        lead = f"clip(on/{lead_frames},0,1)"
        drift = f"clip((on-{lead_frames})/{frames - 1 - lead_frames},0,1)"
        zoom_progress = (
            f"({ZOOM_LEAD_SHARE}*(1-pow(1-({lead}),2))"
            f"+(1-{ZOOM_LEAD_SHARE})*({drift})*({drift})*(3-2*({drift})))"
        )
    if motion == "zoom_in":
        zp = f"zoompan=z='1+({ZOOM_MAX}-1)*{zoom_progress}':{centre}"
    elif motion == "zoom_out":
        zp = f"zoompan=z='{ZOOM_MAX}-({ZOOM_MAX}-1)*{zoom_progress}':{centre}"
    elif motion == "zoom_in_slow":
        zp = f"zoompan=z='1+({ZOOM_SLOW_MAX}-1)*{smooth}':{centre}"
    elif motion == "zoom_out_slow":
        zp = f"zoompan=z='{ZOOM_SLOW_MAX}-({ZOOM_SLOW_MAX}-1)*{smooth}':{centre}"
    elif motion == "pan_left":
        zp = f"zoompan=z={PAN_ZOOM}:x='(1-{smooth})*(iw-iw/zoom)':y='(ih-ih/zoom)/2'"
    elif motion == "pan_right":
        zp = f"zoompan=z={PAN_ZOOM}:x='{smooth}*(iw-iw/zoom)':y='(ih-ih/zoom)/2'"
    else:  # static
        zp = f"zoompan=z=1.0:{centre}"
    return f"scale={PRESCALE_WIDTH}:-1,{zp}{tail}"


# ---------------------------------------------------------------------------
# Probes
# ---------------------------------------------------------------------------

def check_image_resolution(image_path: str, min_w: int = 1920, min_h: int = 1080) -> Tuple[int, int, bool]:
    """(width, height, ok) where ok means both dimensions reach the minimum.
    Pillow first; ffprobe as a fallback so a missing PIL never blocks a render."""
    w = h = 0
    try:
        from PIL import Image  # local import: Pillow is optional for the probe
        with Image.open(image_path) as im:
            w, h = im.size
    except ImportError:
        w, h = _ffprobe_image_size(image_path)
    except OSError as exc:
        raise OSError(f"cannot read image {image_path}: {exc}") from exc
    return int(w), int(h), (w >= min_w and h >= min_h)


def _ffprobe_image_size(path: str) -> Tuple[int, int]:
    cmd = ["ffprobe", "-v", "error", "-select_streams", "v:0",
           "-show_entries", "stream=width,height", "-of", "json", path]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise OSError(f"ffprobe failed on {path}: {res.stderr.strip()[-200:]}")
    streams = json.loads(res.stdout or "{}").get("streams") or [{}]
    return int(streams[0].get("width") or 0), int(streams[0].get("height") or 0)


def ensure_readable_image(image_path: str) -> Tuple[int, int]:
    """Return (w, h) or raise OSError when the still cannot be decoded.

    Must run before ``ffmpeg -loop 1`` is started: on an undecodable file (an
    HTML error page saved as .png, a truncated header, text renamed .jpg) that
    command loops forever instead of failing. Pillow decides first; when Pillow
    is missing or rejects the file, ffprobe gets the final say, and a probe that
    exits 0 but reports 0x0 (what ffprobe does on all three hanging cases) is
    still treated as unreadable.
    """
    try:
        w, h, _ = check_image_resolution(image_path, 1, 1)
    except OSError as pil_exc:
        reason = str(pil_exc.__cause__ or pil_exc)   # the raw Pillow message, without the wrapper prefix
        try:
            w, h = _ffprobe_image_size(image_path)
        except OSError as probe_exc:
            raise OSError(f"unreadable image {image_path}: {reason}; {probe_exc}") from probe_exc
        if w <= 0 or h <= 0:
            raise OSError(f"unreadable image {image_path}: {reason}; ffprobe reports {w}x{h}") from pil_exc
        return int(w), int(h)
    if w <= 0 or h <= 0:
        raise OSError(f"unreadable image {image_path}: probe reports {w}x{h}")
    return int(w), int(h)


def _render_timeout(duration_sec: float) -> float:
    return max(float(RENDER_TIMEOUT_FLOOR_SEC), float(RENDER_TIMEOUT_PER_SEC) * float(duration_sec))


def _parse_rate(text: str) -> float:
    if not text or text in ("0/0", "N/A"):
        return 0.0
    if "/" in text:
        num, den = text.split("/", 1)
        try:
            return float(num) / float(den) if float(den) else 0.0
        except ValueError:
            return 0.0
    try:
        return float(text)
    except ValueError:
        return 0.0


def probe_clip(path: str) -> Dict[str, Any]:
    """ffprobe a rendered clip: {width, height, fps, frames, duration}.
    Frame count comes from packet counting (no decode); nb_frames is the fallback."""
    cmd = ["ffprobe", "-v", "error", "-select_streams", "v:0", "-count_packets",
           "-show_entries", "stream=width,height,r_frame_rate,avg_frame_rate,nb_frames,nb_read_packets",
           "-show_entries", "format=duration", "-of", "json", path]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"ffprobe failed on {path}: {res.stderr.strip()[-200:]}")
    data = json.loads(res.stdout or "{}")
    stream = (data.get("streams") or [{}])[0]
    fmt = data.get("format") or {}
    frames = stream.get("nb_read_packets") or stream.get("nb_frames") or 0
    try:
        frames = int(frames)
    except (TypeError, ValueError):
        frames = 0
    fps = _parse_rate(str(stream.get("r_frame_rate") or "")) or _parse_rate(str(stream.get("avg_frame_rate") or ""))
    try:
        duration = float(fmt.get("duration") or 0.0)
    except (TypeError, ValueError):
        duration = 0.0
    return {
        "width": int(stream.get("width") or 0),
        "height": int(stream.get("height") or 0),
        "fps": round(fps, 3),
        "frames": frames,
        "duration": round(duration, 3),
    }


def expected_frames(duration_sec: float, fps: int) -> int:
    return int(round(float(duration_sec) * int(fps)))


def _cache_sidecar_path(out_path: str) -> str:
    return f"{out_path}{CACHE_SIDECAR_SUFFIX}"


def _file_identity(path: str) -> Dict[str, Any]:
    """Return a content and stat identity for a still or rendered clip.

    The digest catches replacements that preserve timestamps; stat fields make
    the cache record useful for inspection and quickly distinguish ordinary
    source edits before the digest is compared.
    """
    stat = os.stat(path)
    digest = hashlib.sha256()
    with open(path, "rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return {
        "path": os.path.abspath(path),
        "size": int(stat.st_size),
        "mtime_ns": int(stat.st_mtime_ns),
        "sha256": digest.hexdigest(),
    }


def _cache_payload(
    image_path: str,
    duration_sec: float,
    motion: str,
    width: int,
    height: int,
    fps: int,
    crf: int,
    preset: str,
) -> Dict[str, Any]:
    motion = (motion or DEFAULT_MOTION).strip().lower()
    frames = max(MIN_FRAMES, expected_frames(duration_sec, fps))
    return {
        "render_version": RENDER_VERSION,
        "source": _file_identity(image_path),
        "motion": motion,
        "geometry": {"width": int(width), "height": int(height), "fps": int(fps)},
        "duration_sec": round(float(duration_sec), 9),
        "frames": int(frames),
        "crf": int(crf),
        "preset": str(preset),
        "filter": build_zoompan_filter(motion, frames, width, height, fps),
    }


def _cache_record(payload: Dict[str, Any]) -> Dict[str, Any]:
    encoded = json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return {"render_version": RENDER_VERSION, "signature": hashlib.sha256(encoded).hexdigest(), "payload": payload}


def _read_cache_record(sidecar_path: str) -> Optional[Dict[str, Any]]:
    """Read a cache record; malformed or unreadable metadata is a cache miss."""
    try:
        with open(sidecar_path, "r", encoding="utf-8") as sidecar:
            record = json.load(sidecar)
    except (OSError, ValueError, TypeError):
        return None
    return record if isinstance(record, dict) else None


def _cache_matches(out_path: str, record: Dict[str, Any]) -> bool:
    cached = _read_cache_record(_cache_sidecar_path(out_path))
    if not cached:
        return False
    matching_input = (
        cached.get("render_version") == record.get("render_version") == RENDER_VERSION
        and cached.get("signature") == record.get("signature")
    )
    if not matching_input:
        return False
    try:
        return cached.get("output") == _file_identity(out_path)
    except OSError:
        return False


def _atomic_write_json(path: str, payload: Dict[str, Any]) -> None:
    """Write metadata through a sibling temp file and atomic replace."""
    tmp_path = f"{path}.part.{os.getpid()}.{time.time_ns()}"
    try:
        with open(tmp_path, "w", encoding="utf-8") as metadata:
            json.dump(payload, metadata, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
            metadata.flush()
            os.fsync(metadata.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        _remove_quietly(tmp_path)
        raise


def _clip_matches(path: str, duration_sec: float, width: int, height: int, fps: int) -> Tuple[bool, Dict[str, Any], str]:
    """Probe ``path`` and compare against the declared shot geometry."""
    try:
        info = probe_clip(path)
    except RuntimeError as exc:
        return False, {}, str(exc)
    want = expected_frames(duration_sec, fps)
    problems: List[str] = []
    if (info["width"], info["height"]) != (int(width), int(height)):
        problems.append(f"size {info['width']}x{info['height']} != {width}x{height}")
    if abs(info["frames"] - want) > FRAME_TOLERANCE:
        problems.append(f"frames {info['frames']} != {want}")
    if info["fps"] and abs(info["fps"] - float(fps)) > 0.01:
        problems.append(f"fps {info['fps']} != {fps}")
    return (not problems), info, "; ".join(problems)


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

def render_image_shot(
    image_path: str,
    out_path: str,
    duration_sec: float,
    motion: str,
    *,
    width: int = 1920,
    height: int = 1080,
    fps: int = 24,
    crf: int = 18,
    preset: str = "veryfast",
    force: bool = False,
) -> str:
    """Render one still image into a silent Ken Burns clip at ``out_path``.

    Skips work when a matching clip already exists (same size, fps and frame
    count within +-1) unless ``force``. Writes to a sibling temp file and
    renames on success so an interrupted render never looks like a cached clip.

    Raises FileNotFoundError (missing image), OSError (image cannot be decoded,
    checked before ffmpeg starts), ValueError (bad duration) or RuntimeError
    (ffmpeg failed or exceeded the wall-clock cap, see ``_render_timeout``).
    """
    if not os.path.isfile(image_path):
        raise FileNotFoundError(f"image not found: {image_path}")
    duration_sec = float(duration_sec)
    if duration_sec <= 0:
        raise ValueError(f"duration_sec must be positive, got {duration_sec}")

    out_path = os.path.abspath(out_path)
    cache_record = _cache_record(_cache_payload(
        image_path, duration_sec, motion, width, height, fps, crf, preset,
    ))
    if not force and os.path.isfile(out_path) and os.path.getsize(out_path) > MIN_CLIP_BYTES:
        ok, _, _ = _clip_matches(out_path, duration_sec, width, height, fps)
        if ok and _cache_matches(out_path, cache_record):
            return out_path

    ensure_readable_image(image_path)   # raises OSError; ffmpeg -loop 1 would hang instead
    frames = max(MIN_FRAMES, expected_frames(duration_sec, fps))
    vf = build_zoompan_filter(motion, frames, width, height, fps)
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    tmp_path = os.path.join(os.path.dirname(out_path), f".{os.path.basename(out_path)}.part.mp4")
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-nostdin",
        "-loop", "1",
        "-i", image_path,
        "-vf", vf,
        "-c:v", "libx264",
        "-preset", str(preset),
        "-crf", str(int(crf)),
        "-pix_fmt", "yuv420p",
        "-t", f"{duration_sec:.3f}",
        tmp_path,
    ]
    timeout = _render_timeout(duration_sec)
    try:
        res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:   # subprocess.run has already killed ffmpeg
        _remove_quietly(tmp_path)
        raise RuntimeError(f"ffmpeg timed out after {timeout:.0f}s for {image_path} "
                           f"(duration {duration_sec:.3f}s); the source image is probably undecodable") from exc
    if res.returncode != 0:
        _remove_quietly(tmp_path)
        raise RuntimeError(f"ffmpeg failed for {image_path}: {res.stderr.strip()[-400:]}")
    os.replace(tmp_path, out_path)
    try:
        cache_record["output"] = _file_identity(out_path)
        _atomic_write_json(_cache_sidecar_path(out_path), cache_record)
    except OSError as exc:
        raise RuntimeError(f"rendered clip but failed to write cache metadata for {out_path}: {exc}") from exc
    return out_path


def _remove_quietly(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


def _new_result(shot: Shot, project_dir: str, fps: int) -> Dict[str, Any]:
    return {
        "id": shot.id, "path": clip_video_path(project_dir, shot.id), "frames": 0, "ok": False, "msg": "",
        "expected_frames": expected_frames(shot.duration_sec, fps), "cached": False,
    }


def _render_one(shot: Shot, project_dir: str, width: int, height: int, fps: int, force: bool,
                manifest: Optional[Manifest] = None) -> Dict[str, Any]:
    if shot.is_code and manifest is not None:
        from studio.code_scene import render_code_shot   # imports this module; keep it lazy
        return render_code_shot(manifest, project_dir, shot, force=force)
    result = _new_result(shot, project_dir, fps)
    out_path = result["path"]
    image_path = resolve_asset_path(project_dir, shot.image_file)
    if not shot.image_file or not os.path.isfile(image_path):
        result["msg"] = f"missing image {shot.image_file or '(empty image_file)'}"
        return result
    if shot.duration_sec <= 0:
        result["msg"] = f"duration_sec {shot.duration_sec} is not positive"
        return result

    try:
        cache_record = _cache_record(_cache_payload(
            image_path, shot.duration_sec, shot.motion or DEFAULT_MOTION,
            width, height, fps, 18, "veryfast",
        ))
    except (OSError, ValueError) as exc:
        result["msg"] = str(exc)
        return result

    # One probe decides "cached"; render_image_shot is then told force=True so
    # it does not probe the same file a second time.
    if not force and os.path.isfile(out_path) and os.path.getsize(out_path) > MIN_CLIP_BYTES:
        ok, info, _ = _clip_matches(out_path, shot.duration_sec, width, height, fps)
        if ok and _cache_matches(out_path, cache_record):
            result.update({
                "frames": info["frames"], "ok": True, "cached": True, "msg": "cached",
                "width": info["width"], "height": info["height"],
            })
            return result

    t0 = time.time()
    try:
        render_image_shot(
            image_path, out_path, shot.duration_sec, shot.motion or DEFAULT_MOTION,
            width=width, height=height, fps=fps, force=True,
        )
    except (RuntimeError, ValueError, FileNotFoundError, OSError) as exc:
        result["msg"] = str(exc)
        return result
    elapsed = time.time() - t0

    ok, info, problem = _clip_matches(out_path, shot.duration_sec, width, height, fps)
    result.update({
        "frames": info.get("frames", 0), "ok": ok,
        "width": info.get("width", 0), "height": info.get("height", 0),
    })
    result["msg"] = f"rendered in {elapsed:.2f}s" if ok else f"verification failed: {problem}"
    return result


def animate_project(
    manifest: Manifest,
    project_dir: str,
    *,
    workers: int = 4,
    force: bool = False,
    only_ids: Optional[Iterable[int]] = None,
) -> List[Dict[str, Any]]:
    """Render every image shot (optionally only ``only_ids``) to clips/clip{id}.mp4.

    Returns one dict per processed shot, ordered by shot id:
    ``{id, path, frames, ok, msg, expected_frames, cached, width, height}``.
    Nothing is raised for a failed shot; ``ok`` is False and ``msg`` says why.
    """
    project_dir = os.path.abspath(project_dir)
    width, height = int(manifest.resolution[0]), int(manifest.resolution[1])
    fps = int(manifest.fps)
    manifest.recompute_timeline()

    shots = manifest.image_shots()
    if only_ids is not None:
        wanted = {int(i) for i in only_ids}
        found = {s.id for s in shots}
        for missing in sorted(wanted - found):
            other = manifest.shot_by_id(missing)
            if other is None:
                print(f"[!] shot {missing} does not exist in the manifest; skipped")
            else:
                print(f"[!] shot {missing} is a {other.asset_type} shot, not an image shot; skipped")
        shots = [s for s in shots if s.id in wanted]
    if not shots:
        print("[!] no image shots to animate")
        return []

    low_res = 0
    unreadable: Dict[int, str] = {}   # shot id -> reason; these never reach ffmpeg (it would hang)
    for shot in shots:
        if shot.is_code:
            continue   # drawn by studio/code_scene.py, no still to check
        image_path = resolve_asset_path(project_dir, shot.image_file)
        if shot.image_file and os.path.isfile(image_path):
            try:
                w, h = ensure_readable_image(image_path)
            except OSError as exc:
                unreadable[shot.id] = str(exc)
                print(f"[!] shot {shot.id}: {exc}")
                continue
            ok = w >= width and h >= height
            if not ok:
                low_res += 1
                print(f"[!] shot {shot.id}: {os.path.basename(image_path)} is {w}x{h}, below {width}x{height} "
                      f"(zoompan upsamples it; run `studio sr` for a real upscale)")

    os.makedirs(os.path.join(project_dir, "clips"), exist_ok=True)
    workers = max(1, int(workers))
    n_code = sum(1 for s in shots if s.is_code)
    print(f"[*] Animating {len(shots)} image shot(s) at {width}x{height} {fps}fps with {workers} worker(s)"
          f"{f', {n_code} of them code scenes' if n_code else ''}{' (force)' if force else ''}...")
    t0 = time.time()
    results: Dict[int, Dict[str, Any]] = {}
    for shot in shots:
        if shot.id in unreadable:
            res = _new_result(shot, project_dir, fps)
            res["msg"] = unreadable[shot.id]
            results[shot.id] = res
            print(f"[!] clip{res['id']}: {res['msg']} ({res['frames']}/{res['expected_frames']} frames)")
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(_render_one, s, project_dir, width, height, fps, force, manifest): s.id
                   for s in shots if s.id not in unreadable}
        for future in as_completed(futures):
            res = future.result()
            results[res["id"]] = res
            tag = "+" if res["ok"] else "!"
            print(f"[{tag}] clip{res['id']}: {res['msg']} ({res['frames']}/{res['expected_frames']} frames)")

    ordered = [results[s.id] for s in shots]
    failed = [r for r in ordered if not r["ok"]]
    cached = sum(1 for r in ordered if r.get("cached"))
    print(f"[{'+' if not failed else '!'}] {len(ordered) - len(failed)}/{len(ordered)} clips ok "
          f"({cached} cached, {low_res} low-res source(s)) in {time.time() - t0:.1f}s")
    for r in failed:
        print(f"[!]   clip{r['id']}: {r['msg']}")
    return ordered


__all__ = [
    "PRESCALE_WIDTH", "ZOOM_STEP", "ZOOM_MAX", "PAN_ZOOM", "MIN_FRAMES", "DEFAULT_MOTION",
    "RENDER_TIMEOUT_FLOOR_SEC", "RENDER_TIMEOUT_PER_SEC",
    "build_zoompan_filter", "check_image_resolution", "ensure_readable_image", "probe_clip", "expected_frames",
    "render_image_shot", "animate_project",
]
