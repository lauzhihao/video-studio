"""
super_resolution.py - Super-resolution gate + Real-ESRGAN runner shared by both pipelines.

Golden rule: no Lanczos / bicubic *up*-sampling anywhere. Anything below the
master resolution goes through ``realesrgan-ncnn-vulkan`` (model
``realesr-animevideov3``), either on the remote RTX 5060 box or on the local
binary in ``tools/realesrgan/`` (works on macOS through MoltenVK).

Two entry points, picked by ``manifest.asset_type``:

* video projects (/stickman): clips/clip{id}.mp4 are normalised to cumulative
  frame boundaries with 48 kHz PCM intermediate audio. The whole native cut
  encodes AAC once into ``out/sr/stitched_native.mp4`` and passes the SR gate
  into ``out/sr/upscaled_hardcut.mp4``. The verified base is copied to
  ``out/final_1080p_raw.mp4`` for hard cuts; authored transitions are applied
  afterwards by ``studio stitch``. Native Foley is retained on the same timeline.
* image projects (/stickman-long): every ``shot.image_file`` below the target is
  upscaled to ``assets/sr/scene_XX.png`` and the manifest is re-pointed to it.

``plan_project`` only probes and decides; it never runs ssh, scp or ffmpeg
encoders, so ``studio sr --dry-run`` is safe to run anywhere.
"""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
import shlex
import shutil
import subprocess
import tempfile
import time
from dataclasses import asdict, dataclass, field
from fractions import Fraction
from typing import Any, Dict, List, Optional, Sequence, Tuple

from studio.manifest import (
    Manifest,
    REPO_ROOT,
    Shot,
    find_clip_video,
    resolve_asset_path,
    save_manifest,
)

DEFAULT_LOCAL_BINARY = os.path.join(REPO_ROOT, "tools", "realesrgan", "realesrgan-ncnn-vulkan")
DEFAULT_REMOTE_BINARY = "/root/tools/realesrgan/realesrgan-ncnn-vulkan"
DEFAULT_MODEL = "realesr-animevideov3"
ALLOWED_SCALES = (2, 3, 4)
ENGINES = ("auto", "remote", "local")
FRAME_PATTERN = "frame_%06d.png"
SR_SUBDIR = os.path.join("out", "sr")
STITCHED_NATIVE_NAME = "stitched_native.mp4"
UPGRADED_BASE_NAME = "upscaled_hardcut.mp4"
UPGRADED_BASE_REL = os.path.join(SR_SUBDIR, UPGRADED_BASE_NAME)
FINAL_RAW_REL = os.path.join("out", "final_1080p_raw.mp4")
IMAGE_SR_SUBDIR = os.path.join("assets", "sr")
PROVENANCE_NAME = "sr_provenance.json"
PROVENANCE_SCHEMA = "stickman.sr-provenance.v3"
SR_BASE_REVISION = "sr-hardcut-base-v2"
IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp")


class SuperResolutionError(RuntimeError):
    """User-facing failure: bad input, unreachable engine, failed validation."""


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

@dataclass
class SRConfig:
    remote_host: str = field(default_factory=lambda: os.environ.get("VS_GPU_HOST", "user@gpu-host.example"))
    ssh_key: str = field(default_factory=lambda: os.environ.get("VS_GPU_SSH_KEY", "~/.ssh/id_ed25519"))
    remote_binary: str = DEFAULT_REMOTE_BINARY
    remote_workdir: str = "/root"               # remote scratch root: /root/sr_<slug>_<sha8>/
    local_binary: str = DEFAULT_LOCAL_BINARY
    model: str = DEFAULT_MODEL
    scale: int = 3                              # used only when auto_scale is False
    auto_scale: bool = True                     # pick the smallest scale that reaches target
    jobs: str = "2:4:2"                         # ncnn load:proc:save threads
    tile: int = 0                               # 0 = auto tile size
    gpu_id: str = "0"
    target: Tuple[int, int] = (1920, 1080)
    use_manifest_resolution: bool = True        # manifest.resolution overrides target when set
    engine: str = "auto"                        # auto | remote | local
    connect_timeout: int = 15
    ffmpeg: str = "ffmpeg"
    ffprobe: str = "ffprobe"
    crf: int = 17
    preset: str = "fast"
    work_dir: str = ""                          # local scratch for frames; "" = system temp

    # ------------------------------------------------------------ helpers
    def resolved_ssh_key(self) -> str:
        key = os.path.expanduser(self.ssh_key) if self.ssh_key else ""
        return key if key and os.path.isfile(key) else ""

    def ssh_options(self) -> List[str]:
        opts = [
            "-o", "BatchMode=yes",
            "-o", "StrictHostKeyChecking=no",
            "-o", "LogLevel=ERROR",
            "-o", f"ConnectTimeout={int(self.connect_timeout)}",
            "-o", "ServerAliveInterval=15",
            "-o", "ServerAliveCountMax=120",
            "-o", "TCPKeepAlive=yes",
        ]
        key = self.resolved_ssh_key()
        if key:
            opts = ["-i", key] + opts
        return opts

    def ssh_base(self) -> List[str]:
        return ["ssh"] + self.ssh_options() + [self.remote_host]

    def scp_base(self) -> List[str]:
        return ["scp", "-q"] + self.ssh_options()

    def remote_models_dir(self) -> str:
        return posixpath.join(posixpath.dirname(self.remote_binary), "models")

    def local_models_dir(self) -> str:
        return os.path.join(os.path.dirname(os.path.abspath(self.local_binary)), "models")

    def effective_target(self, manifest: Optional[Manifest] = None) -> Tuple[int, int]:
        if manifest is not None and self.use_manifest_resolution:
            res = list(manifest.resolution or [])
            if len(res) == 2 and int(res[0]) > 0 and int(res[1]) > 0:
                return (int(res[0]), int(res[1]))
        return (int(self.target[0]), int(self.target[1]))

    def allowed_scales(self, engine: Optional[str] = None) -> Tuple[int, ...]:
        """Scales this model can run. Fixed models carry the factor in their name
        (realesrgan-x4plus / realesrgan-x4plus-anime -> (4,)); realesr-animevideov3 ships
        x2/x3/x4. For the local engine the answer is narrowed to the param files present."""
        if engine == "local":
            on_disk = model_scales_in_dir(self.local_models_dir(), self.model)
            if on_disk:
                return on_disk
        return model_scales_from_name(self.model)

    def validate(self) -> None:
        if self.engine not in ENGINES:
            raise SuperResolutionError(f"engine must be one of {ENGINES}, got {self.engine!r}")
        if not re.fullmatch(r"\d+:\d+:\d+", self.jobs):
            raise SuperResolutionError(f"jobs must look like load:proc:save (e.g. 2:4:2), got {self.jobs!r}")
        if int(self.scale) not in ALLOWED_SCALES:
            raise SuperResolutionError(f"scale must be one of {ALLOWED_SCALES}, got {self.scale!r}")
        if not self.auto_scale:
            allowed = self.allowed_scales("local" if self.engine == "local" else None)
            if int(self.scale) not in allowed:
                raise SuperResolutionError(f"model {self.model} cannot run x{self.scale} (it supports {allowed})")


# ---------------------------------------------------------------------------
# Small utilities
# ---------------------------------------------------------------------------

def _fmt_cmd(cmd: Sequence[str]) -> str:
    return shlex.join([str(c) for c in cmd])


def _run(cmd: Sequence[str], *, check: bool = True, quiet: bool = False,
         timeout: Optional[float] = None) -> subprocess.CompletedProcess:
    """Run a local command (list form, never a shell). Output is captured so a
    failure message can carry the tail of stderr."""
    cmd = [str(c) for c in cmd]
    if not quiet:
        print(f"[*] run: {_fmt_cmd(cmd)}", flush=True)
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError as exc:
        raise SuperResolutionError(f"executable not found: {cmd[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise SuperResolutionError(f"command timed out after {timeout}s: {_fmt_cmd(cmd)}") from exc
    if check and res.returncode != 0:
        tail = "\n".join((res.stderr or res.stdout or "").strip().splitlines()[-12:])
        raise SuperResolutionError(
            f"command failed (exit {res.returncode}): {_fmt_cmd(cmd)}" + (f"\n{tail}" if tail else "")
        )
    return res


def _parse_rate(value: Any) -> float:
    text = str(value or "").strip()
    if not text or text in ("N/A", "0/0"):
        return 0.0
    try:
        return float(Fraction(text))
    except (ValueError, ZeroDivisionError):
        try:
            return float(text)
        except ValueError:
            return 0.0


def _sha256_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _safe_slug(value: str) -> str:
    token = re.sub(r"[^A-Za-z0-9_.-]+", "_", value or "")
    return token.strip("_.")[:48] or "project"


def _count_files(directory: str, suffix: str = ".png") -> int:
    try:
        return sum(1 for n in os.listdir(directory) if n.lower().endswith(suffix))
    except FileNotFoundError:
        return 0


def _utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


_FPS_PASSTHROUGH_CACHE: Dict[str, List[str]] = {}


def _fps_passthrough_args(ffmpeg: str) -> List[str]:
    """ffmpeg >= 5.1 spells it ``-fps_mode passthrough``; ffmpeg 9 dropped ``-vsync``."""
    if ffmpeg in _FPS_PASSTHROUGH_CACHE:
        return _FPS_PASSTHROUGH_CACHE[ffmpeg]
    res = _run([ffmpeg, "-hide_banner", "-h", "full"], check=False, quiet=True)
    args = ["-fps_mode", "passthrough"] if "-fps_mode" in (res.stdout or "") else ["-vsync", "0"]
    _FPS_PASSTHROUGH_CACHE[ffmpeg] = args
    return args


# ---------------------------------------------------------------------------
# Probes
# ---------------------------------------------------------------------------

def probe_video(path: str, *, count_frames: bool = False, ffprobe: str = "ffprobe") -> Dict[str, Any]:
    """Return {w, h, fps, fps_str, frames, duration, codec, has_audio, path}.
    ``count_frames=True`` decodes the stream so ``frames`` is exact (slower)."""
    if not os.path.isfile(path):
        raise SuperResolutionError(f"video not found: {path}")
    cmd = [ffprobe, "-v", "error"]
    if count_frames:
        cmd.append("-count_frames")
    cmd += [
        "-show_entries",
        "stream=index,codec_type,codec_name,width,height,r_frame_rate,avg_frame_rate,nb_frames,nb_read_frames,duration",
        "-show_entries", "format=duration",
        "-of", "json", path,
    ]
    res = _run(cmd, quiet=True)
    try:
        data = json.loads(res.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise SuperResolutionError(f"ffprobe returned invalid JSON for {path}") from exc
    streams = data.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    if video is None:
        raise SuperResolutionError(f"no video stream in {path}")
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    has_audio = audio is not None
    fps_str = str(video.get("avg_frame_rate") or "")
    fps = _parse_rate(fps_str)
    if fps <= 0:
        fps_str = str(video.get("r_frame_rate") or "")
        fps = _parse_rate(fps_str)
    duration = video.get("duration")
    if duration in (None, "N/A"):
        duration = (data.get("format") or {}).get("duration")
    duration = float(duration) if duration not in (None, "N/A") else 0.0
    frames_raw = video.get("nb_read_frames") if count_frames else None
    if frames_raw in (None, "N/A"):
        frames_raw = video.get("nb_frames")
    try:
        frames = int(frames_raw)
    except (TypeError, ValueError):
        frames = int(round(duration * fps)) if fps > 0 else 0
    audio_duration = 0.0
    if audio is not None:
        raw_audio_duration = audio.get("duration")
        try:
            audio_duration = float(raw_audio_duration) if raw_audio_duration not in (None, "N/A") else 0.0
        except (TypeError, ValueError):
            audio_duration = 0.0
    return {
        "path": path,
        "w": int(video.get("width") or 0),
        "h": int(video.get("height") or 0),
        "fps": fps,
        "fps_str": fps_str or f"{fps:g}",
        "frames": frames,
        "duration": duration,
        "codec": video.get("codec_name"),
        "has_audio": has_audio,
        "audio_duration": audio_duration,
    }


def probe_image(path: str, *, ffprobe: str = "ffprobe") -> Tuple[int, int]:
    """(width, height) via Pillow, falling back to ffprobe."""
    if not os.path.isfile(path):
        raise SuperResolutionError(f"image not found: {path}")
    try:
        from PIL import Image  # type: ignore
        with Image.open(path) as im:
            return int(im.size[0]), int(im.size[1])
    except ImportError:
        pass
    except Exception as exc:  # corrupt file, unsupported format
        raise SuperResolutionError(f"cannot read image {path}: {exc}") from exc
    res = _run([ffprobe, "-v", "error", "-select_streams", "v:0",
                "-show_entries", "stream=width,height", "-of", "csv=p=0", path], quiet=True)
    parts = (res.stdout or "").strip().split(",")
    if len(parts) < 2:
        raise SuperResolutionError(f"ffprobe could not read image size of {path}")
    return int(parts[0]), int(parts[1])


# ---------------------------------------------------------------------------
# Gate
# ---------------------------------------------------------------------------

def needs_super_resolution(w: int, h: int, target: Tuple[int, int]) -> bool:
    """True when either dimension is below the target."""
    return int(w) < int(target[0]) or int(h) < int(target[1])


def choose_scale(w: int, h: int, target: Tuple[int, int], allowed: Sequence[int] = ALLOWED_SCALES) -> int:
    """Smallest allowed scale with w*s >= tw and h*s >= th; the largest one if none reaches."""
    tw, th = int(target[0]), int(target[1])
    for s in sorted(int(a) for a in allowed):
        if int(w) * s >= tw and int(h) * s >= th:
            return s
    return max(int(a) for a in allowed)


_MODEL_SCALE_RE = re.compile(r"(?:^|[-_])x(\d)(?=$|[^0-9])")


def model_scales_from_name(model: str) -> Tuple[int, ...]:
    """Fixed-scale models carry their factor in the name (realesrgan-x4plus -> (4,));
    anything else (realesr-animevideov3) is assumed to ship the full x2/x3/x4 set."""
    m = _MODEL_SCALE_RE.search(model or "")
    return (int(m.group(1)),) if m else ALLOWED_SCALES


def model_scales_in_dir(models_dir: str, model: str) -> Tuple[int, ...]:
    """Scales with a param file on disk: <model>-x<N>.param -> N; <model>.param -> name-based."""
    try:
        names = os.listdir(models_dir)
    except OSError:
        return ()
    scales: set = set()
    for n in names:
        if n == f"{model}.param":
            scales.update(model_scales_from_name(model))
        m = re.fullmatch(re.escape(model) + r"-x(\d)\.param", n)
        if m:
            scales.add(int(m.group(1)))
    return tuple(sorted(scales))


def _plan_item(shot: Shot, kind: str, path: str, w: int, h: int, target: Tuple[int, int],
               cfg: SRConfig, extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    need = needs_super_resolution(w, h, target)
    scale = (choose_scale(w, h, target, cfg.allowed_scales()) if cfg.auto_scale else int(cfg.scale)) if need else None
    item: Dict[str, Any] = {
        "id": shot.id, "kind": kind, "path": path, "w": w, "h": h,
        "needs_sr": need, "scale": scale, "missing": False, "msg": "",
    }
    if need and scale is not None:
        item["sr_size"] = [w * scale, h * scale]
        if w * scale < target[0] or h * scale < target[1]:
            item["msg"] = f"even x{scale} gives {w * scale}x{h * scale}, below target"
    item.update(extra or {})
    return item


def plan_project(manifest: Manifest, project_dir: str, cfg: SRConfig) -> Dict[str, Any]:
    """Gate only: probe every asset and say what SR would do. Runs no ssh/scp/encoder."""
    cfg.validate()
    project_dir = os.path.abspath(project_dir)
    target = cfg.effective_target(manifest)
    items: List[Dict[str, Any]] = []
    warnings: List[str] = []
    for shot in manifest.clips:
        if shot.is_code:
            continue   # drawn at the master size by `studio animate` (studio/code_scene.py); nothing to upscale
        # In a video project an image shot is stitched through its rendered clip
        # (clips/clip{id}.mp4 from `studio animate`), so gate on that clip when it exists.
        rendered = find_clip_video(project_dir, shot.id) if (shot.is_image and manifest.asset_type == "video") else None
        if shot.is_image and not rendered:
            rel = shot.image_file or f"assets/scene_{shot.id:02d}.jpg"
            source_rel = str(shot.extra.get("source_image_file") or "")
            if source_rel and os.path.isfile(resolve_asset_path(project_dir, source_rel)):
                rel = source_rel  # image_file already points at an SR output; the gate looks at the original
            path = resolve_asset_path(project_dir, rel)
            if not os.path.isfile(path):
                items.append({"id": shot.id, "kind": "image", "path": path, "w": 0, "h": 0,
                              "needs_sr": False, "scale": None, "missing": True, "msg": "file missing"})
                continue
            w, h = probe_image(path, ffprobe=cfg.ffprobe)
            item = _plan_item(shot, "image", path, w, h, target, cfg)
            sr_out = os.path.join(project_dir, IMAGE_SR_SUBDIR, f"scene_{shot.id:02d}.png")
            if item["needs_sr"] and os.path.isfile(sr_out):
                item["existing_sr"] = sr_out
            if manifest.asset_type == "video":
                note = f"no rendered clip for this image shot yet; run `studio animate` before `studio sr`"
                item["msg"] = f"{item['msg']}; {note}" if item["msg"] else note
            items.append(item)
        else:
            path = rendered or find_clip_video(project_dir, shot.id)
            if not path:
                items.append({"id": shot.id, "kind": "video", "path": os.path.join(project_dir, "clips", f"clip{shot.id}.mp4"),
                              "w": 0, "h": 0, "needs_sr": False, "scale": None, "missing": True, "msg": "file missing"})
                continue
            info = probe_video(path, ffprobe=cfg.ffprobe)
            extra = {
                "fps": round(info["fps"], 3), "duration": round(info["duration"], 3),
                "declared": round(shot.duration_sec, 3), "has_audio": info["has_audio"],
            }
            if rendered:
                extra["rendered_from"] = shot.image_file
            items.append(_plan_item(shot, "video", path, info["w"], info["h"], target, cfg, extra))

    needing = [it for it in items if it["needs_sr"]]
    missing = [it["id"] for it in items if it["missing"]]
    video_items = [it for it in items if it["kind"] == "video" and not it["missing"]]
    if video_items:
        sizes = {(it["w"], it["h"]) for it in video_items}
        if len(sizes) > 1:
            warnings.append("video clips have mixed sizes " + ", ".join(f"{w}x{h}" for w, h in sorted(sizes))
                            + "; lossless concat will not work")
        fpss = {it["fps"] for it in video_items}
        if len(fpss) > 1:
            warnings.append("video clips have mixed frame rates " + ", ".join(f"{f:g}" for f in sorted(fpss)))
    for it in items:
        if it.get("msg") and not it["missing"]:
            warnings.append(f"shot {it['id']}: {it['msg']}")
    if missing:
        warnings.append(f"{len(missing)} asset(s) missing: {missing}")

    final_raw = os.path.join(project_dir, FINAL_RAW_REL)
    plan: Dict[str, Any] = {
        "project_dir": project_dir,
        "asset_type": manifest.asset_type,
        "engine": cfg.engine,
        "model": cfg.model,
        "target": [target[0], target[1]],
        "items": items,
        "count_total": len(items),
        "count_needing": len(needing),
        "needs_sr": bool(needing),
        "scale": max((it["scale"] for it in needing), default=None),
        "missing": missing,
        "warnings": warnings,
        "declared_total_sec": round(manifest.total_duration(), 3),
        "existing_final_raw": final_raw if os.path.isfile(final_raw) else None,
        "existing_stitched_native": (os.path.join(project_dir, SR_SUBDIR, STITCHED_NATIVE_NAME)
                                     if os.path.isfile(os.path.join(project_dir, SR_SUBDIR, STITCHED_NATIVE_NAME)) else None),
    }
    return plan


def format_plan(plan: Dict[str, Any]) -> str:
    tw, th = plan["target"]
    lines = [f"[*] SR gate: asset_type={plan['asset_type']} target={tw}x{th} engine={plan['engine']} model={plan['model']}"]
    for it in plan["items"]:
        rel = os.path.relpath(it["path"], plan["project_dir"]) if it["path"].startswith(plan["project_dir"]) else it["path"]
        if it["missing"]:
            lines.append(f"    #{it['id']:02d} {it['kind']:5s} MISSING  {rel}")
        elif it["needs_sr"]:
            sw, sh = it.get("sr_size", [0, 0])
            note = "  (SR output exists; reused unless force)" if it.get("existing_sr") else ""
            lines.append(f"    #{it['id']:02d} {it['kind']:5s} {it['w']}x{it['h']}  -> SR x{it['scale']} = {sw}x{sh}  {rel}{note}")
        else:
            lines.append(f"    #{it['id']:02d} {it['kind']:5s} {it['w']}x{it['h']}  ok (at or above target)  {rel}")
    for w in plan["warnings"]:
        lines.append(f"[!] {w}")
    if plan["needs_sr"]:
        lines.append(f"[+] {plan['count_needing']}/{plan['count_total']} asset(s) below target; "
                     f"super-resolution needed, scale x{plan['scale']}")
    else:
        lines.append(f"[+] 0/{plan['count_total']} asset(s) below target; super-resolution will be skipped")
    if plan.get("existing_final_raw"):
        lines.append(f"[*] existing output: {plan['existing_final_raw']} (use force to rebuild)")
    return "\n".join(lines)


def print_plan(plan: Dict[str, Any]) -> None:
    print(format_plan(plan), flush=True)


# ---------------------------------------------------------------------------
# Engine availability
# ---------------------------------------------------------------------------

def local_binary_available(cfg: SRConfig) -> Tuple[bool, str]:
    binary = os.path.abspath(cfg.local_binary)
    if not os.path.isfile(binary):
        return False, f"local binary not found: {binary}"
    if not os.access(binary, os.X_OK):
        return False, f"local binary is not executable (chmod u+x): {binary}"
    models = cfg.local_models_dir()
    if not os.path.isdir(models):
        return False, f"local models dir not found: {models}"
    if not model_scales_in_dir(models, cfg.model):
        return False, f"no {cfg.model}.param or {cfg.model}-x*.param under {models}"
    return True, ""


def check_remote(cfg: SRConfig, *, timeout: Optional[float] = None) -> Tuple[bool, str]:
    """One ssh round trip: binary executable + models dir present. Never raises."""
    script = (
        f"test -x {shlex.quote(cfg.remote_binary)} && test -d {shlex.quote(cfg.remote_models_dir())}"
        f" && command -v ffmpeg >/dev/null && echo SR_REMOTE_OK"
    )
    cmd = cfg.ssh_base() + [script]
    budget = timeout if timeout is not None else cfg.connect_timeout + 20
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=budget)
    except FileNotFoundError:
        return False, "ssh client not found on this machine"
    except subprocess.TimeoutExpired:
        return False, f"ssh to {cfg.remote_host} timed out after {budget:.0f}s"
    if res.returncode == 0 and "SR_REMOTE_OK" in (res.stdout or ""):
        return True, ""
    err = " ".join((res.stderr or "").strip().splitlines()[-3:]) or (res.stdout or "").strip()
    if res.returncode == 255:
        return False, f"cannot reach {cfg.remote_host} (ssh exit 255): {err or 'connection failed'}"
    return False, (f"{cfg.remote_host} reachable but realesrgan/ffmpeg check failed "
                   f"(exit {res.returncode}): {err or 'binary, models dir or ffmpeg missing'}")


def resolve_engine(cfg: SRConfig) -> str:
    """auto -> remote if reachable else local; remote/local are strict."""
    cfg.validate()
    if cfg.engine in ("auto", "remote"):
        print(f"[*] checking remote SR host {cfg.remote_host} ...", flush=True)
        ok, why = check_remote(cfg)
        if ok:
            print(f"[+] remote engine ready: {cfg.remote_host}:{cfg.remote_binary}", flush=True)
            return "remote"
        if cfg.engine == "remote":
            raise SuperResolutionError(f"remote engine unavailable: {why}")
        print(f"[!] remote engine unavailable ({why}); trying local binary", flush=True)
    ok, why = local_binary_available(cfg)
    if ok:
        print(f"[+] local engine ready: {cfg.local_binary}", flush=True)
        return "local"
    if cfg.engine == "local":
        raise SuperResolutionError(f"local engine unavailable: {why}")
    raise SuperResolutionError(
        f"no super-resolution engine available. remote: {cfg.remote_host} unreachable; local: {why}"
    )


# ---------------------------------------------------------------------------
# Real-ESRGAN invocations (frame dirs in, frame dirs out)
# ---------------------------------------------------------------------------

def _realesrgan_args(binary: str, models_dir: str, in_dir: str, out_dir: str, scale: int,
                     cfg: SRConfig, fmt: str = "png") -> List[str]:
    args = [binary, "-i", in_dir, "-o", out_dir, "-m", models_dir, "-n", cfg.model,
            "-s", str(int(scale)), "-j", cfg.jobs, "-g", str(cfg.gpu_id), "-f", fmt]
    if int(cfg.tile) > 0:
        args += ["-t", str(int(cfg.tile))]
    return args


def _run_local_realesrgan(in_dir: str, out_dir: str, scale: int, cfg: SRConfig, expected: int) -> None:
    os.makedirs(out_dir, exist_ok=True)
    cmd = _realesrgan_args(os.path.abspath(cfg.local_binary), cfg.local_models_dir(), in_dir, out_dir, scale, cfg)
    t0 = time.time()
    _run(cmd)
    got = _count_files(out_dir)
    if got != expected:
        raise SuperResolutionError(f"local realesrgan wrote {got} frames, expected {expected} ({out_dir})")
    print(f"[+] local Real-ESRGAN x{scale}: {got} frames in {time.time() - t0:.1f}s", flush=True)


def _remote_root(cfg: SRConfig, slug: str, sha8: str) -> str:
    return posixpath.join(cfg.remote_workdir, f"sr_{_safe_slug(slug)}_{sha8}")


def _ssh_script(cfg: SRConfig, script: str, label: str) -> subprocess.CompletedProcess:
    print(f"[*] ssh {cfg.remote_host}: {label}", flush=True)
    for line in script.strip().splitlines():
        print(f"      {line}", flush=True)
    # Run the script under bash explicitly. A bare `ssh host <script>` hands the text
    # to the account's LOGIN shell; on some hosts that is zsh, which does not
    # word-split unquoted parameters, so sh-style scripts silently break there.
    cmd = cfg.ssh_base() + ["bash -c " + shlex.quote(script)]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True)
    except FileNotFoundError as exc:
        raise SuperResolutionError("ssh client not found on this machine") from exc
    if res.stdout.strip():
        for line in res.stdout.strip().splitlines()[-40:]:
            print(f"      | {line}", flush=True)
    if res.returncode == 255:
        raise SuperResolutionError(f"ssh to {cfg.remote_host} failed during '{label}': "
                                   + (res.stderr.strip().splitlines() or ["connection lost"])[-1])
    if res.returncode != 0:
        tail = "\n".join((res.stderr or res.stdout or "").strip().splitlines()[-12:])
        raise SuperResolutionError(f"remote step '{label}' failed (exit {res.returncode}) on {cfg.remote_host}\n{tail}")
    return res


def _scp(cfg: SRConfig, src: str, dst: str, *, recursive: bool = False, label: str = "") -> None:
    cmd = cfg.scp_base() + (["-r"] if recursive else []) + [src, dst]
    print(f"[*] scp {label or ''}: {_fmt_cmd(cmd)}", flush=True)
    try:
        res = subprocess.run(cmd, capture_output=True, text=True)
    except FileNotFoundError as exc:
        raise SuperResolutionError("scp client not found on this machine") from exc
    if res.returncode != 0:
        err = (res.stderr.strip().splitlines() or ["transfer failed"])[-1]
        raise SuperResolutionError(f"scp failed ({label or 'transfer'}) with {cfg.remote_host}: {err}")


def _remote_cleanup(cfg: SRConfig, remote_root: str) -> None:
    if not remote_root.startswith(cfg.remote_workdir.rstrip("/") + "/sr_"):
        return  # never rm -rf anything we did not name ourselves
    script = f"set -eu; rm -rf -- {shlex.quote(remote_root)}"
    cmd = cfg.ssh_base() + [script]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True)
    except FileNotFoundError:
        return
    if res.returncode != 0:
        print(f"[!] remote cleanup of {remote_root} failed (exit {res.returncode}); remove it by hand", flush=True)
    else:
        print(f"[+] remote scratch removed: {remote_root}", flush=True)


# ---------------------------------------------------------------------------
# Video: single file
# ---------------------------------------------------------------------------

def _downscale_filter(sr_w: int, sr_h: int, target: Tuple[int, int]) -> Optional[str]:
    """Only a *reduction* is ever applied after Real-ESRGAN (never an upsample)."""
    tw, th = target
    if (sr_w, sr_h) == (tw, th):
        return None
    if sr_w < tw or sr_h < th:
        raise SuperResolutionError(f"super-resolved size {sr_w}x{sr_h} is still below target {tw}x{th}")
    return f"scale={tw}:{th}:force_original_aspect_ratio=increase:flags=lanczos,crop={tw}:{th}"


def _encode_args(cfg: SRConfig, frames: int, vf: Optional[str]) -> List[str]:
    # The input image sequence is already finite and its frame count is checked
    # before this command.  ``-frames:v`` here would terminate the output muxer
    # before the final AAC packets are copied from the native source.
    args: List[str] = []
    if vf:
        args += ["-vf", vf]
    args += ["-c:v", "libx264", "-preset", cfg.preset, "-crf", str(int(cfg.crf)), "-pix_fmt", "yuv420p",
             "-c:a", "copy", "-movflags", "+faststart"]
    return args


def _sr_video_local(src: str, dst: str, scale: int, info: Dict[str, Any], vf: Optional[str], cfg: SRConfig) -> None:
    parent = cfg.work_dir or None
    if parent:
        os.makedirs(parent, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="studio_sr_", dir=parent) as work:
        frames_in = os.path.join(work, "frames_in")
        frames_out = os.path.join(work, "frames_out")
        os.makedirs(frames_in)
        print(f"[*] extracting {info['frames']} frames to {frames_in}", flush=True)
        _run([cfg.ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", src, "-map", "0:v:0", "-an"]
             + _fps_passthrough_args(cfg.ffmpeg)
             + ["-start_number", "1", os.path.join(frames_in, FRAME_PATTERN)])
        got = _count_files(frames_in)
        if got != info["frames"]:
            raise SuperResolutionError(f"extracted {got} frames from {src}, ffprobe counted {info['frames']}")
        _run_local_realesrgan(frames_in, frames_out, scale, cfg, info["frames"])
        tmp_out = dst + ".part.mp4"
        print(f"[*] encoding 1080p master (crf {cfg.crf}, {cfg.preset}) with native audio copy", flush=True)
        _run([cfg.ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
              "-framerate", info["fps_str"], "-start_number", "1", "-i", os.path.join(frames_out, FRAME_PATTERN),
              "-i", src, "-map", "0:v:0", "-map", "1:a:0?"]
             + _encode_args(cfg, info["frames"], vf) + [tmp_out])
        os.replace(tmp_out, dst)


def build_remote_video_script(cfg: SRConfig, root: str, scale: int, info: Dict[str, Any], vf: Optional[str]) -> str:
    """The ``set -eu`` script run on the GPU host for one video (every path shlex-quoted)."""
    q = shlex.quote
    r_src = posixpath.join(root, "source.mp4")
    r_in = posixpath.join(root, "frames_in")
    r_out = posixpath.join(root, "frames_out")
    r_dst = posixpath.join(root, "sr_out.mp4")
    esr = " ".join(q(a) for a in _realesrgan_args(cfg.remote_binary, cfg.remote_models_dir(), r_in, r_out, scale, cfg))
    enc = " ".join(q(a) for a in _encode_args(cfg, info["frames"], vf))
    return "\n".join([
        "set -eu",
        f"mkdir -p {q(r_in)} {q(r_out)}",
        # Positional parameters instead of an unquoted $VAR: identical under bash, sh and
        # zsh (zsh does not word-split "$FPS_OPT", which broke the first real remote run).
        "if ffmpeg -hide_banner -h full 2>/dev/null | grep -q -- '-fps_mode'; then set -- -fps_mode passthrough; else set -- -vsync 0; fi",
        f"echo '[*] remote: extracting frames'",
        f"ffmpeg -hide_banner -loglevel error -y -i {q(r_src)} -map 0:v:0 -an \"$@\" -start_number 1 {q(posixpath.join(r_in, FRAME_PATTERN))}",
        f"n_in=$(find {q(r_in)} -maxdepth 1 -type f -name '*.png' | wc -l)",
        'echo "[*] remote: extracted $n_in frames"',
        f"test \"$n_in\" -eq {int(info['frames'])}",
        f"echo '[*] remote: realesrgan {cfg.model} x{scale}'",
        f"test -x {q(cfg.remote_binary)}",
        esr,
        f"n_out=$(find {q(r_out)} -maxdepth 1 -type f -name '*.png' | wc -l)",
        'echo "[*] remote: upscaled $n_out frames"',
        f"test \"$n_out\" -eq {int(info['frames'])}",
        f"echo '[*] remote: encoding'",
        f"ffmpeg -hide_banner -loglevel error -y -framerate {q(info['fps_str'])} -start_number 1 -i {q(posixpath.join(r_out, FRAME_PATTERN))} "
        f"-i {q(r_src)} -map 0:v:0 -map '1:a:0?' {enc} {q(r_dst)}",
        f"ffprobe -v error -select_streams v:0 -show_entries stream=width,height,r_frame_rate,nb_frames -of csv=p=0 {q(r_dst)}",
        f"rm -rf -- {q(r_in)} {q(r_out)} 2>/dev/null || true",
    ])


def _sr_video_remote(src: str, dst: str, scale: int, info: Dict[str, Any], vf: Optional[str], cfg: SRConfig,
                     slug: str) -> str:
    root = _remote_root(cfg, slug, _sha256_file(src)[:8])
    q = shlex.quote
    r_src = posixpath.join(root, "source.mp4")
    r_dst = posixpath.join(root, "sr_out.mp4")
    script = build_remote_video_script(cfg, root, scale, info, vf)
    t0 = time.time()
    created = False
    try:
        _ssh_script(cfg, f"set -eu; mkdir -p {q(root)}", "prepare scratch dir")
        created = True
        _scp(cfg, src, f"{cfg.remote_host}:{r_src}", label="upload native stitched")
        _ssh_script(cfg, script, f"super-resolve x{scale} on GPU")
        tmp_out = dst + ".part.mp4"
        _scp(cfg, f"{cfg.remote_host}:{r_dst}", tmp_out, label="download 1080p master")
        os.replace(tmp_out, dst)
    finally:
        if created:
            _remote_cleanup(cfg, root)
    print(f"[+] remote pipeline finished in {time.time() - t0:.1f}s", flush=True)
    return root


def super_resolve_video_file(src: str, dst: str, cfg: SRConfig, *, scale: Optional[int] = None,
                             engine: Optional[str] = None, target: Optional[Tuple[int, int]] = None,
                             slug: str = "video") -> Dict[str, Any]:
    """Super-resolve one video file to exactly ``target``. Returns a provenance dict."""
    cfg.validate()
    target = target or cfg.effective_target(None)
    info = probe_video(src, count_frames=True, ffprobe=cfg.ffprobe)
    if info["frames"] <= 0 or info["fps"] <= 0:
        raise SuperResolutionError(f"{src}: unreadable frame count / fps ({info['frames']} @ {info['fps']})")
    if not needs_super_resolution(info["w"], info["h"], target) and scale is None:
        t0 = time.time()
        print(
            f"[+] SR file gate: {info['w']}x{info['h']} already at/above target {target[0]}x{target[1]}; "
            f"passing through directly -> {dst}",
            flush=True,
        )
        os.makedirs(os.path.dirname(os.path.abspath(dst)), exist_ok=True)
        _reduce_video_to_target(src, dst, info, target, cfg)
        out = probe_video(dst, count_frames=True, ffprobe=cfg.ffprobe)
        return {
            "engine": "passthrough",
            "remote_host": None,
            "remote_root": None,
            "binary": None,
            "model": cfg.model,
            "scale": 1,
            "jobs": cfg.jobs,
            "tile": int(cfg.tile),
            "post_reduce_filter": _downscale_filter(int(info["w"]), int(info["h"]), target),
            "encode": {"codec": "copy", "audio": "copy"},
            "source": {k: info[k] for k in ("path", "w", "h", "fps", "frames", "duration", "codec", "has_audio")},
            "source_sha256": _sha256_file(src),
            "output": {k: out[k] for k in ("path", "w", "h", "fps", "frames", "duration", "codec", "has_audio")},
            "output_sha256": _sha256_file(dst),
            "elapsed_sec": round(time.time() - t0, 1),
        }
    allowed = cfg.allowed_scales(engine)
    if scale is None:
        scale = choose_scale(info["w"], info["h"], target, allowed) if cfg.auto_scale else int(cfg.scale)
    if int(scale) not in allowed:
        raise SuperResolutionError(f"scale x{scale} not supported by {cfg.model} (allowed {allowed})")
    sr_w, sr_h = info["w"] * scale, info["h"] * scale
    vf = _downscale_filter(sr_w, sr_h, target)
    if vf:
        print(f"[!] x{scale} gives {sr_w}x{sr_h}; reducing to {target[0]}x{target[1]} after SR "
              f"(reduction only, no upsampling interpolation)", flush=True)
    engine = engine or resolve_engine(cfg)
    allowed = cfg.allowed_scales(engine)
    if int(scale) not in allowed:
        raise SuperResolutionError(f"scale x{scale} not available for {cfg.model} on the {engine} engine (allowed {allowed})")
    print(f"[*] SR input: {info['w']}x{info['h']} {info['fps']:g}fps {info['frames']} frames "
          f"{info['duration']:.3f}s audio={'yes' if info['has_audio'] else 'no'}; engine={engine} x{scale}", flush=True)
    os.makedirs(os.path.dirname(os.path.abspath(dst)), exist_ok=True)
    t0 = time.time()
    remote_root = None
    if engine == "remote":
        remote_root = _sr_video_remote(src, dst, scale, info, vf, cfg, slug)
    elif engine == "local":
        _sr_video_local(src, dst, scale, info, vf, cfg)
    else:
        raise SuperResolutionError(f"unknown engine {engine!r}")

    out = probe_video(dst, count_frames=True, ffprobe=cfg.ffprobe)
    problems = []
    if (out["w"], out["h"]) != (target[0], target[1]):
        problems.append(f"resolution {out['w']}x{out['h']} != {target[0]}x{target[1]}")
    if out["frames"] != info["frames"]:
        problems.append(f"frame count {out['frames']} != source {info['frames']}")
    tol = max(0.12, 2.0 / info["fps"])
    if abs(out["duration"] - info["duration"]) > tol:
        problems.append(f"duration {out['duration']:.3f}s vs source {info['duration']:.3f}s (tol {tol:.3f}s)")
    if problems:
        raise SuperResolutionError(f"super-resolved output failed validation: {'; '.join(problems)} ({dst})")
    print(f"[+] SR verified: {out['w']}x{out['h']} {out['frames']} frames {out['duration']:.3f}s -> {dst}", flush=True)
    return {
        "engine": engine,
        "remote_host": cfg.remote_host if engine == "remote" else None,
        "remote_root": remote_root,
        "binary": cfg.remote_binary if engine == "remote" else os.path.abspath(cfg.local_binary),
        "model": cfg.model,
        "scale": int(scale),
        "jobs": cfg.jobs,
        "tile": int(cfg.tile),
        "post_reduce_filter": vf,
        "encode": {"codec": "libx264", "preset": cfg.preset, "crf": int(cfg.crf), "pix_fmt": "yuv420p", "audio": "copy"},
        "source": {k: info[k] for k in ("path", "w", "h", "fps", "frames", "duration", "codec", "has_audio")},
        "source_sha256": _sha256_file(src),
        "output": {k: out[k] for k in ("path", "w", "h", "fps", "frames", "duration", "codec", "has_audio")},
        "output_sha256": _sha256_file(dst),
        "elapsed_sec": round(time.time() - t0, 1),
    }


# ---------------------------------------------------------------------------
# Video: whole project (normalise -> concat -> gate -> SR)
# ---------------------------------------------------------------------------

def _has_video_transitions(manifest: Manifest) -> bool:
    """Return whether the manifest requests any boundary transition.

    The transition validator deliberately belongs to ``manifest``/``stitcher``.
    The SR gate only needs to know whether its downstream consumer will read the
    hard-cut base, so this helper does not validate or hash transition settings.
    """
    return any(bool(getattr(shot, "transition_out", None)) for shot in manifest.clips)


def _frame_boundary(value: float, fps: int) -> int:
    return int(round(float(value) * int(fps)))


def _video_timeline_context(manifest: Manifest, project_dir: str, *, ffprobe: str) -> Dict[str, Any]:
    """Probe current source clips and build the transition-independent frame budget.

    The returned rows intentionally contain no ``transition_out`` data.  SR is a
    hard-cut operation and must stay reusable when only the visual transition
    configuration changes later in the pipeline.
    """
    project_dir = os.path.abspath(project_dir)
    if not manifest.clips:
        raise SuperResolutionError("manifest has no shots; run `studio sr` after adding video clips")
    fps = int(manifest.fps or 0)
    if fps <= 0:
        raise SuperResolutionError(f"manifest fps must be positive for SR timeline; run `studio sr` after fixing fps ({fps})")
    manifest.recompute_timeline()
    sources: List[Dict[str, Any]] = []
    rows: List[Dict[str, Any]] = []
    previous_end = 0
    any_audio = False
    for index, shot in enumerate(manifest.clips):
        path = find_clip_video(project_dir, shot.id)
        if not path:
            raise SuperResolutionError(
                f"missing clip{shot.id}.mp4 under {os.path.join(project_dir, 'clips')}; "
                "run `studio animate`/`studio generate`, then `studio sr`"
            )
        info = probe_video(path, count_frames=True, ffprobe=ffprobe)
        if info["frames"] <= 0 or info["fps"] <= 0:
            raise SuperResolutionError(
                f"clip {shot.id} has unreadable frame count/fps ({info['frames']} @ {info['fps']}); "
                "run `studio sr` after regenerating the clip"
            )
        if abs(float(info["fps"]) - float(fps)) > 0.001:
            raise SuperResolutionError(
                f"clip {shot.id} is {info['fps']:g}fps but manifest is {fps}fps; "
                "regenerate the clip at the manifest fps, then run `studio sr`"
            )
        start_sec = float(shot.start_sec if shot.start_sec is not None else 0.0)
        end_sec = float(shot.end_sec if shot.end_sec is not None else start_sec + float(shot.duration_sec))
        start_frame = _frame_boundary(start_sec, fps)
        end_frame = _frame_boundary(end_sec, fps)
        target_frames = end_frame - start_frame
        if target_frames <= 0:
            raise SuperResolutionError(
                f"shot {shot.id} timeline rounds to {target_frames} frames at {fps}fps; "
                "run `studio sr` after fixing duration_sec"
            )
        if index == 0 and start_frame != 0:
            raise SuperResolutionError(
                f"shot {shot.id} timeline starts at frame {start_frame}, not 0; run `studio sr` after fixing timing"
            )
        if index and start_frame != previous_end:
            raise SuperResolutionError(
                f"shot {shot.id} timeline has a gap/overlap at frame {start_frame} (expected {previous_end}); "
                "run `studio sr` after fixing timing"
            )
        shortfall = target_frames - int(info["frames"])
        if shortfall > 1:
            raise SuperResolutionError(
                f"shot {shot.id} is short by {shortfall} frame(s): {info['frames']} present, "
                f"{target_frames} required at {fps}fps; regenerate the clip, then run `studio sr`"
            )
        source = {
            "shot_id": int(shot.id),
            "path": path,
            "path_rel": os.path.relpath(path, project_dir),
            "sha256": _sha256_file(path),
            "w": int(info["w"]),
            "h": int(info["h"]),
            "fps": float(info["fps"]),
            "fps_str": str(info["fps_str"]),
            "frames": int(info["frames"]),
            "duration": float(info["duration"]),
            "audio_duration": float(info.get("audio_duration", 0.0)),
            "codec": info.get("codec"),
            "has_audio": bool(info["has_audio"]),
            "target_frames": int(target_frames),
            "shortfall_frames": max(0, int(shortfall)),
        }
        sources.append(source)
        rows.append({
            "shot_id": int(shot.id),
            "index": index,
            "start_sec": round(start_sec, 6),
            "end_sec": round(end_sec, 6),
            "start_frame": int(start_frame),
            "end_frame": int(end_frame),
            "target_frames": int(target_frames),
            "actual_frames": int(info["frames"]),
            "shortfall_frames": max(0, int(shortfall)),
        })
        previous_end = end_frame
        any_audio = any_audio or bool(info["has_audio"])
    expected_total = _frame_boundary(manifest.total_duration(), fps)
    if previous_end != expected_total:
        raise SuperResolutionError(
            f"manifest timeline ends at frame {previous_end}, expected {expected_total}; "
            "run `studio sr` after fixing timing"
        )
    sizes = {(int(item["w"]), int(item["h"])) for item in sources}
    if len(sizes) > 1:
        detail = ", ".join(f"{w}x{h}" for w, h in sorted(sizes))
        raise SuperResolutionError(
            f"video clips have mixed native sizes ({detail}); regenerate them at one size, then run `studio sr`"
        )
    return {
        "fps": fps,
        "manifest_resolution": [int(manifest.resolution[0]), int(manifest.resolution[1])],
        "sources": sources,
        "rows": rows,
        "total_frames": expected_total,
        "declared_total_sec": float(manifest.total_duration()),
        "any_audio": any_audio,
        "width": int(sources[0]["w"]),
        "height": int(sources[0]["h"]),
    }


def _source_signature(context: Dict[str, Any]) -> str:
    payload = {
        "revision": SR_BASE_REVISION,
        "fps": int(context["fps"]),
        "manifest_resolution": list(context["manifest_resolution"]),
        "total_frames": int(context["total_frames"]),
        "rows": context["rows"],
        "sources": [
            {
                "shot_id": item["shot_id"],
                "path_rel": item["path_rel"],
                "sha256": item["sha256"],
                "w": item["w"],
                "h": item["h"],
                "fps": item["fps"],
                "frames": item["frames"],
                "target_frames": item["target_frames"],
                "shortfall_frames": item["shortfall_frames"],
                "has_audio": item["has_audio"],
                "audio_duration": item["audio_duration"],
            }
            for item in context["sources"]
        ],
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _sr_config_payload(manifest: Manifest, cfg: SRConfig) -> Dict[str, Any]:
    """Return only SR inputs; transition settings are deliberately absent."""
    # Connection details, executable paths and the requested engine are
    # deployment choices.  They must not invalidate identical pixels when a
    # caller switches from ``auto`` to an explicitly reachable remote engine.
    data = {
        "target": list(cfg.effective_target(manifest)),
        "model": cfg.model,
        "scale": int(cfg.scale),
        "auto_scale": bool(cfg.auto_scale),
        "jobs": cfg.jobs,
        "tile": int(cfg.tile),
        "gpu_id": str(cfg.gpu_id),
        "crf": int(cfg.crf),
        "preset": cfg.preset,
    }
    return {
        "revision": SR_BASE_REVISION,
        "asset_type": manifest.asset_type,
        "manifest_fps": int(manifest.fps),
        "config": data,
    }


def _sr_config_signature(manifest: Manifest, cfg: SRConfig) -> str:
    payload = _sr_config_payload(manifest, cfg)
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _media_record(path: str, *, ffprobe: str) -> Dict[str, Any]:
    info = probe_video(path, count_frames=True, ffprobe=ffprobe)
    return {
        "path": os.path.abspath(path),
        "sha256": _sha256_file(path),
        "w": int(info["w"]),
        "h": int(info["h"]),
        "fps": float(info["fps"]),
        "fps_str": str(info["fps_str"]),
        "frames": int(info["frames"]),
        "duration": float(info["duration"]),
        "audio_duration": float(info.get("audio_duration", 0.0)),
        "codec": info.get("codec"),
        "has_audio": bool(info["has_audio"]),
    }


def _read_provenance(path: str) -> Dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError as exc:
        raise SuperResolutionError(
            f"SR provenance is missing at {path}; run `studio sr` before burning subtitles"
        ) from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise SuperResolutionError(
            f"SR provenance cannot be read at {path}; run `studio sr` before burning subtitles"
        ) from exc
    if not isinstance(data, dict):
        raise SuperResolutionError(f"SR provenance at {path} is not an object; run `studio sr`")
    return data


def _media_matches(actual: Dict[str, Any], expected: Dict[str, Any], label: str) -> None:
    for key in ("sha256", "w", "h", "frames"):
        if str(actual.get(key)) != str(expected.get(key)):
            raise SuperResolutionError(
                f"SR {label} cache mismatch for {key}: {actual.get(key)!r} != {expected.get(key)!r}; "
                "run `studio sr`"
            )
    if abs(float(actual.get("fps", 0.0)) - float(expected.get("fps", 0.0))) > 0.001:
        raise SuperResolutionError(
            f"SR {label} cache mismatch for fps: {actual.get('fps')!r} != {expected.get('fps')!r}; "
            "run `studio sr`"
        )
    if abs(float(actual.get("duration", 0.0)) - float(expected.get("duration", 0.0))) > max(
        0.12, 2.0 / max(float(actual.get("fps", 1.0)), 1.0)
    ):
        raise SuperResolutionError(
            f"SR {label} cache mismatch for duration; run `studio sr`"
        )
    if bool(actual.get("has_audio")) != bool(expected.get("has_audio")):
        raise SuperResolutionError(f"SR {label} cache mismatch for audio stream; run `studio sr`")
    if bool(expected.get("has_audio")) and abs(
        float(actual.get("audio_duration", 0.0)) - float(expected.get("audio_duration", 0.0))
    ) > max(0.12, 2.0 / max(float(actual.get("fps", 1.0)), 1.0)):
        raise SuperResolutionError(f"SR {label} cache mismatch for audio duration; run `studio sr`")


def _normalize_clip(
    src: str,
    dst: str,
    duration: float,
    *,
    has_audio: bool,
    add_silence: bool,
    cfg: SRConfig,
    target_frames: Optional[int] = None,
    fps: Optional[int] = None,
    source_fps: Optional[float] = None,
    source_frames: Optional[int] = None,
    target_samples: Optional[int] = None,
) -> None:
    """Lock one clip to exact video frames and PCM audio samples.

    The video is always re-encoded after ``trim``/``setpts`` so the concat
    demuxer receives the exact per-shot frame budget.  A one-frame shortfall
    is repaired with ``tpad``; a larger shortfall is rejected by
    ``_video_timeline_context`` before this function is called.
    """
    cmd = [cfg.ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", src]
    if add_silence and not has_audio:
        cmd += ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
    cmd += ["-map", "0:v:0"]
    if has_audio:
        cmd += ["-map", "0:a:0"]
    elif add_silence:
        cmd += ["-map", "1:a:0"]

    if target_frames is None or fps is None:
        raise SuperResolutionError("internal SR error: exact target_frames/fps are required; run `studio sr`")
    requested_frames = int(target_frames)
    actual_frames = int(source_frames or requested_frames)
    shortfall = requested_frames - actual_frames
    filters = [f"trim=end_frame={requested_frames}", "setpts=PTS-STARTPTS"]
    if shortfall > 0:
        filters.append(f"tpad=stop_mode=clone:stop={shortfall}")
    cmd += ["-vf", ",".join(filters)]
    cmd += ["-r", str(int(fps)), "-c:v", "libx264", "-preset", cfg.preset, "-crf", str(int(cfg.crf)), "-pix_fmt", "yuv420p"]
    if has_audio or add_silence:
        samples = int(target_samples if target_samples is not None else round(int(target_frames) * 48000 / float(fps)))
        # Reset source timestamps before padding/trimming.  Intermediate PCM
        # avoids one AAC encoder delay per shot; the final concat is encoded to
        # AAC exactly once.
        audio_filter = (
            f"aresample=48000:async=1,asetpts=PTS-STARTPTS,apad,"
            f"atrim=end_sample={samples},asetpts=PTS-STARTPTS"
        )
        cmd += ["-af", audio_filter, "-c:a", "pcm_s16le", "-ar", "48000", "-ac", "2"]
    else:
        cmd += ["-an"]
    cmd += ["-t", f"{int(target_frames) / float(fps):.6f}", dst]
    _run(cmd, quiet=True)


def normalize_and_concat(manifest: Manifest, project_dir: str, cfg: SRConfig, *, out_path: Optional[str] = None) -> str:
    """Build ``out/sr/stitched_native.mp4`` from clips/clip{id}.mp4 for every shot
    (image shots must already be rendered to their clip by ``studio animate``)."""
    project_dir = os.path.abspath(project_dir)
    context = _video_timeline_context(manifest, project_dir, ffprobe=cfg.ffprobe)
    sr_dir = os.path.join(project_dir, SR_SUBDIR)
    os.makedirs(sr_dir, exist_ok=True)
    out_path = out_path or os.path.join(sr_dir, STITCHED_NATIVE_NAME)

    sources = context["sources"]
    rows = context["rows"]
    fps = int(context["fps"])
    any_audio = bool(context["any_audio"])
    print(f"[*] normalising {len(sources)} clips to exact cumulative frame boundaries ({fps}fps, PCM audio) ...", flush=True)
    with tempfile.TemporaryDirectory(prefix="studio_sr_norm_") as norm_dir:
        norm_files: List[str] = []
        for source, row in zip(sources, rows):
            dst = os.path.join(norm_dir, f"clip{source['shot_id']:03d}_norm.mov")
            target_samples = (
                round(int(row["end_frame"]) * 48000 / float(fps))
                - round(int(row["start_frame"]) * 48000 / float(fps))
            )
            _normalize_clip(
                source["path"], dst, row["target_frames"] / float(fps),
                has_audio=source["has_audio"], add_silence=any_audio and not source["has_audio"], cfg=cfg,
                target_frames=row["target_frames"], fps=fps, source_fps=source["fps"],
                source_frames=source["frames"], target_samples=target_samples,
            )
            norm_files.append(dst)
            print(
                f"    clip {source['shot_id']:02d}: locked to {row['target_frames']} frames "
                f"({row['target_frames'] / float(fps):.3f}s; {source['w']}x{source['h']} {source['fps']:g}fps)",
                flush=True,
            )
        concat_txt = os.path.join(norm_dir, "concat.txt")
        with open(concat_txt, "w", encoding="utf-8") as f:
            for nf in norm_files:
                f.write("file " + shlex.quote(nf) + "\n")
        pcm_concat = os.path.join(norm_dir, "concat_pcm.mov")
        print("[*] concatenating exact-frame/PCM intermediates ...", flush=True)
        _run([cfg.ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-f", "concat", "-safe", "0",
              "-i", concat_txt, "-c", "copy", pcm_concat], quiet=True)
        print(f"[*] encoding one final AAC track -> {out_path}", flush=True)
        tmp = out_path + ".part.mp4"
        _run([cfg.ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", pcm_concat,
              "-map", "0:v:0", "-map", "0:a:0?", "-c:v", "copy", "-c:a", "aac", "-b:a", "320k",
              "-ar", "48000", "-ac", "2", "-movflags", "+faststart", tmp], quiet=True)
        os.replace(tmp, out_path)
    info = probe_video(out_path, count_frames=True, ffprobe=cfg.ffprobe)
    frame_delta = int(info["frames"]) - int(context["total_frames"])
    if abs(frame_delta) > 1:
        raise SuperResolutionError(
            f"native stitched frame timeline is off by {frame_delta} frame(s): got {info['frames']}, "
            f"expected {context['total_frames']}; regenerate clips, then run `studio sr`"
        )
    if abs(float(info["fps"]) - float(fps)) > 0.001:
        raise SuperResolutionError(
            f"native stitched fps {info['fps']} != manifest {fps}; run `studio sr` after regenerating clips"
        )
    print(f"[+] native stitched: {info['w']}x{info['h']} {info['fps']:g}fps {info['frames']} frames "
          f"{info['duration']:.3f}s (declared {manifest.total_duration():.3f}s)", flush=True)
    return out_path


def _write_provenance(path: str, payload: Dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".part.json"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def verify_video_sr_base(manifest: Manifest, project_dir: str, *, ffprobe: Optional[str] = None) -> str:
    """Strictly verify the reusable hard-cut SR base and return its path.

    This function is intentionally read-only.  It validates current source clip
    content, the exact cumulative frame timeline, ``stitched_native.mp4`` and
    ``upscaled_hardcut.mp4`` against ``sr_provenance.json``.  Any stale or
    incomplete cache raises a user-facing error that points to ``studio sr``.
    """
    project_dir = os.path.abspath(project_dir)
    ffprobe = ffprobe or "ffprobe"
    base_path = os.path.join(project_dir, UPGRADED_BASE_REL)
    native_path = os.path.join(project_dir, SR_SUBDIR, STITCHED_NATIVE_NAME)
    provenance_path = os.path.join(project_dir, SR_SUBDIR, PROVENANCE_NAME)
    if not os.path.isfile(base_path):
        raise SuperResolutionError(f"SR base is missing at {base_path}; run `studio sr`")
    if not os.path.isfile(native_path):
        raise SuperResolutionError(f"SR native base is missing at {native_path}; run `studio sr`")
    provenance = _read_provenance(provenance_path)
    if provenance.get("schema") != PROVENANCE_SCHEMA:
        raise SuperResolutionError(
            f"SR provenance schema is stale at {provenance_path}; run `studio sr`"
        )

    context = _video_timeline_context(manifest, project_dir, ffprobe=ffprobe)
    raw_manifest_target = list(manifest.resolution or [])
    try:
        manifest_target = tuple(int(value) for value in raw_manifest_target)
    except (TypeError, ValueError) as exc:
        raise SuperResolutionError("manifest.resolution is invalid; run `studio sr` after fixing the manifest") from exc
    if len(manifest_target) != 2 or manifest_target[0] <= 0 or manifest_target[1] <= 0:
        raise SuperResolutionError("manifest.resolution is invalid; run `studio sr` after fixing the manifest")
    if list(manifest_target) != list(provenance.get("target") or []):
        raise SuperResolutionError(
            f"SR target {provenance.get('target')!r} does not match current manifest.resolution "
            f"{list(manifest_target)!r}; run `studio sr`"
        )
    expected_source_signature = _source_signature(context)
    if provenance.get("source_signature") != expected_source_signature:
        raise SuperResolutionError(
            "SR source clips or cumulative frame timeline changed; run `studio sr`"
        )
    timeline = provenance.get("timeline")
    if not isinstance(timeline, dict):
        raise SuperResolutionError("SR provenance has no timeline; run `studio sr`")
    if int(timeline.get("fps", 0)) != int(context["fps"]):
        raise SuperResolutionError("SR timeline fps is stale; run `studio sr`")
    if int(timeline.get("total_frames", -1)) != int(context["total_frames"]):
        raise SuperResolutionError("SR timeline frame count is stale; run `studio sr`")
    if timeline.get("rows") != context["rows"]:
        raise SuperResolutionError("SR cumulative frame boundaries are stale; run `studio sr`")

    recorded_sources = provenance.get("source_clips")
    if not isinstance(recorded_sources, list) or len(recorded_sources) != len(context["sources"]):
        raise SuperResolutionError("SR source clip ledger is stale; run `studio sr`")
    for current, recorded in zip(context["sources"], recorded_sources):
        if not isinstance(recorded, dict):
            raise SuperResolutionError("SR source clip ledger is malformed; run `studio sr`")
        for key in ("shot_id", "path_rel", "sha256", "w", "h", "frames", "target_frames", "shortfall_frames"):
            if str(current.get(key)) != str(recorded.get(key)):
                raise SuperResolutionError(
                    f"SR source clip ledger mismatch for shot {current['shot_id']} ({key}); run `studio sr`"
                )

    native_expected = provenance.get("stitched_native")
    if not isinstance(native_expected, dict):
        raise SuperResolutionError("SR provenance has no stitched native record; run `studio sr`")
    native_actual = _media_record(native_path, ffprobe=ffprobe)
    _media_matches(native_actual, native_expected, "stitched_native")
    if int(native_actual["frames"]) != int(context["total_frames"]):
        raise SuperResolutionError("SR stitched native frame count is stale; run `studio sr`")
    if abs(float(native_actual["fps"]) - float(context["fps"])) > 0.001:
        raise SuperResolutionError("SR stitched native fps is stale; run `studio sr`")

    base_expected = provenance.get("base")
    if not isinstance(base_expected, dict):
        raise SuperResolutionError("SR provenance has no hard-cut base record; run `studio sr`")
    base_actual = _media_record(base_path, ffprobe=ffprobe)
    _media_matches(base_actual, base_expected, "hard-cut base")
    target = provenance.get("target")
    if not isinstance(target, list) or len(target) != 2:
        raise SuperResolutionError("SR provenance target is malformed; run `studio sr`")
    try:
        target_size = (int(target[0]), int(target[1]))
    except (TypeError, ValueError) as exc:
        raise SuperResolutionError("SR provenance target is malformed; run `studio sr`") from exc
    if (int(base_actual["w"]), int(base_actual["h"])) != target_size:
        raise SuperResolutionError(
            f"SR hard-cut base is {base_actual['w']}x{base_actual['h']}, expected {target_size[0]}x{target_size[1]}; "
            "run `studio sr`"
        )
    if int(base_actual["frames"]) != int(context["total_frames"]):
        raise SuperResolutionError("SR hard-cut base frame count is stale; run `studio sr`")
    if abs(float(base_actual["fps"]) - float(context["fps"])) > 0.001:
        raise SuperResolutionError("SR hard-cut base fps is stale; run `studio sr`")
    print(
        f"[+] verified SR hard-cut base: {base_actual['w']}x{base_actual['h']} "
        f"{base_actual['fps']:g}fps {base_actual['frames']} frames -> {base_path}",
        flush=True,
    )
    return base_path


def _copy_atomic(src: str, dst: str) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(dst)), exist_ok=True)
    tmp = dst + ".part.mp4"
    shutil.copy2(src, tmp)
    os.replace(tmp, dst)


def _reduce_video_to_target(src: str, dst: str, info: Dict[str, Any], target: Tuple[int, int], cfg: SRConfig) -> None:
    vf = _downscale_filter(int(info["w"]), int(info["h"]), target)
    if not vf:
        _copy_atomic(src, dst)
        return
    tmp = dst + ".part.mp4"
    _run(
        [cfg.ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-i", src,
         "-map", "0:v:0", "-map", "0:a:0?", "-vf", vf,
         "-c:v", "libx264", "-preset", cfg.preset,
         "-crf", str(int(cfg.crf)), "-pix_fmt", "yuv420p", "-c:a", "copy", "-movflags", "+faststart", tmp],
        quiet=True,
    )
    os.replace(tmp, dst)


def _invalidate_video_downstream(project_dir: str) -> None:
    for rel in (FINAL_RAW_REL, os.path.join("out", "transition_plan.json")):
        path = os.path.join(project_dir, rel)
        try:
            os.unlink(path)
            print(f"[*] invalidated stale downstream artifact: {path}", flush=True)
        except FileNotFoundError:
            pass


def _harmonize_mixed_video_clips(
    manifest: Manifest,
    project_dir: str,
    target: Tuple[int, int],
    cfg: SRConfig,
) -> None:
    """When a project mixes Tier-1 Vids clips (1080p) and Tier-2/3 fallback clips (360p),
    super-resolve only the sub-target fallback clips to ``target`` in-place so the timeline
    has uniform native resolution before ``normalize_and_concat``.
    """
    clip_infos: List[Tuple[Any, str, Dict[str, Any]]] = []
    sizes = set()
    for shot in manifest.clips:
        path = find_clip_video(project_dir, shot.id)
        if not path:
            return
        info = probe_video(path, count_frames=False, ffprobe=cfg.ffprobe)
        w, h = int(info["w"]), int(info["h"])
        if w <= 0 or h <= 0:
            return
        sizes.add((w, h))
        clip_infos.append((shot, path, info))

    if len(sizes) <= 1:
        return

    detail = ", ".join(f"{w}x{h}" for w, h in sorted(sizes))
    print(
        f"[*] mixed native clip sizes detected ({detail}); harmonizing sub-target clips to "
        f"{target[0]}x{target[1]} before timeline assembly",
        flush=True,
    )
    backup_dir = os.path.join(project_dir, "clips", ".raw_subtarget")
    os.makedirs(backup_dir, exist_ok=True)
    slug_base = manifest.project_slug or os.path.basename(project_dir)

    for shot, path, info in clip_infos:
        w, h = int(info["w"]), int(info["h"])
        if (w, h) == (target[0], target[1]):
            continue
        backup_path = os.path.join(backup_dir, f"clip{shot.id}_{w}x{h}.mp4")
        if not os.path.exists(backup_path):
            shutil.copy2(path, backup_path)
        if needs_super_resolution(w, h, target):
            tmp_dst = path + ".sr_harmonize.mp4"
            print(
                f"[*] harmonizing clip{shot.id}.mp4 ({w}x{h} -> {target[0]}x{target[1]}) via Real-ESRGAN",
                flush=True,
            )
            super_resolve_video_file(
                path,
                tmp_dst,
                cfg,
                target=target,
                slug=f"{slug_base}-clip{shot.id}",
            )
            os.replace(tmp_dst, path)
        else:
            print(
                f"[*] harmonizing clip{shot.id}.mp4 ({w}x{h} -> {target[0]}x{target[1]}) via reduction",
                flush=True,
            )
            _reduce_video_to_target(path, path, info, target, cfg)


def super_resolve_video_project(manifest: Manifest, project_dir: str, cfg: SRConfig, *, force: bool = False) -> str:
    """Build/reuse the whole-video SR hard-cut base.

    Transition synthesis consumes ``out/sr/upscaled_hardcut.mp4`` afterwards.
    A no-transition project receives an atomic copy at ``out/final_1080p_raw.mp4``
    for the legacy master/burn path.
    """
    cfg.validate()
    project_dir = os.path.abspath(project_dir)
    target = cfg.effective_target(manifest)
    if list(target) != [int(manifest.resolution[0]), int(manifest.resolution[1])]:
        raise SuperResolutionError(
            f"video SR target {list(target)!r} must equal manifest.resolution {list(manifest.resolution)!r}; "
            "run `studio sr` after fixing the configuration"
        )
    _harmonize_mixed_video_clips(manifest, project_dir, target, cfg)
    base_path = os.path.join(project_dir, UPGRADED_BASE_REL)
    final_raw = os.path.join(project_dir, FINAL_RAW_REL)
    provenance_path = os.path.join(project_dir, SR_SUBDIR, PROVENANCE_NAME)
    transitions = _has_video_transitions(manifest)
    config_signature = _sr_config_signature(manifest, cfg)

    if not force:
        try:
            verified_base = verify_video_sr_base(manifest, project_dir, ffprobe=cfg.ffprobe)
            provenance = _read_provenance(provenance_path)
            if provenance.get("sr_config_signature") == config_signature:
                if transitions:
                    print(f"[*] verified SR base cache hit; transition synthesis may consume {verified_base}", flush=True)
                    return verified_base
                if os.path.isfile(final_raw) and _sha256_file(final_raw) == _sha256_file(verified_base):
                    print(f"[*] verified no-transition raw cache hit: {final_raw}", flush=True)
                    return final_raw
                _copy_atomic(verified_base, final_raw)
                try:
                    os.unlink(os.path.join(project_dir, "out", "transition_plan.json"))
                except FileNotFoundError:
                    pass
                print(f"[+] copied verified SR base atomically -> {final_raw}", flush=True)
                return final_raw
            print("[!] SR config signature changed; rebuilding hard-cut base via `studio sr`", flush=True)
        except SuperResolutionError as exc:
            print(f"[!] SR cache not reusable: {exc}", flush=True)

    t0 = time.time()
    stitched = normalize_and_concat(manifest, project_dir, cfg)
    context = _video_timeline_context(manifest, project_dir, ffprobe=cfg.ffprobe)
    info = probe_video(stitched, count_frames=True, ffprobe=cfg.ffprobe)
    if int(info["frames"]) != int(context["total_frames"]):
        raise SuperResolutionError(
            f"native stitched has {info['frames']} frames, expected {context['total_frames']}; run `studio sr` after regenerating clips"
        )
    declared = manifest.total_duration()
    os.makedirs(os.path.dirname(base_path), exist_ok=True)
    base_tmp = base_path + ".part.mp4"
    engine: Optional[str] = None
    reason = "source already at target"
    record: Dict[str, Any] = {}
    if needs_super_resolution(info["w"], info["h"], target):
        pre_scale = choose_scale(info["w"], info["h"], target, cfg.allowed_scales()) if cfg.auto_scale else int(cfg.scale)
        if info["w"] * pre_scale < target[0] or info["h"] * pre_scale < target[1]:
            raise SuperResolutionError(
                f"stitched native is {info['w']}x{info['h']}; x{pre_scale} remains below target "
                f"{target[0]}x{target[1]}; regenerate clips at a larger native size, then run `studio sr`"
            )
        engine = resolve_engine(cfg)
        scale = choose_scale(info["w"], info["h"], target, cfg.allowed_scales(engine)) if cfg.auto_scale else int(cfg.scale)
        print(f"[*] gate: {info['w']}x{info['h']} below {target[0]}x{target[1]}; Real-ESRGAN x{scale} required", flush=True)
        record = super_resolve_video_file(
            stitched, base_tmp, cfg, scale=scale, engine=engine, target=target,
            slug=manifest.project_slug or os.path.basename(project_dir),
        )
        reason = "realesrgan"
    else:
        print(f"[+] gate: {info['w']}x{info['h']} already at/above {target[0]}x{target[1]}; "
              "copying/reducing native master without upsampling", flush=True)
        _reduce_video_to_target(stitched, base_tmp, info, target, cfg)
    os.replace(base_tmp, base_path)

    native_record = _media_record(stitched, ffprobe=cfg.ffprobe)
    base_record = _media_record(base_path, ffprobe=cfg.ffprobe)
    if base_record["frames"] != context["total_frames"]:
        raise SuperResolutionError(
            f"SR hard-cut base has {base_record['frames']} frames, expected {context['total_frames']}; run `studio sr`"
        )
    payload: Dict[str, Any] = {
        "schema": PROVENANCE_SCHEMA,
        "revision": SR_BASE_REVISION,
        "created_at": _utc_now(),
        "project_dir": project_dir,
        "engine": engine or "none",
        "reason": reason,
        "target": list(target),
        "declared_total_sec": declared,
        "clip_count": len(manifest.clips),
        "source_signature": _source_signature(context),
        "source_clips": context["sources"],
        "timeline": {
            "fps": int(context["fps"]),
            "rows": context["rows"],
            "total_frames": int(context["total_frames"]),
            "duration_sec": float(context["declared_total_sec"]),
        },
        "sr_config": _sr_config_payload(manifest, cfg),
        "sr_config_signature": config_signature,
        "stitched_native": native_record,
        "base": base_record,
        # Keep the old top-level names available to consumers that only need
        # the output receipt while the new base/native records stay explicit.
        "source": context["sources"],
        "output": base_record,
        "stitched_native_file": stitched,
        "output_file": base_path,
        "total_elapsed_sec": round(time.time() - t0, 1),
    }
    if record:
        payload["sr_engine_receipt"] = record
    _write_provenance(provenance_path, payload)
    _invalidate_video_downstream(project_dir)
    print(f"[+] provenance: {provenance_path}", flush=True)

    if transitions:
        print(f"[+] hard-cut SR base ready for transition synthesis -> {base_path}", flush=True)
        return base_path
    _copy_atomic(base_path, final_raw)
    print(f"[+] no-transition raw master -> {final_raw}", flush=True)
    print(f"[+] done in {time.time() - t0:.1f}s", flush=True)
    return final_raw


# ---------------------------------------------------------------------------
# Images
# ---------------------------------------------------------------------------

def build_remote_image_script(cfg: SRConfig, root: str, scale: int, count: int) -> str:
    """The ``set -eu`` script run on the GPU host for one image batch (in/ -> out/)."""
    q = shlex.quote
    r_in, r_out = posixpath.join(root, "in"), posixpath.join(root, "out")
    esr = " ".join(q(a) for a in _realesrgan_args(cfg.remote_binary, cfg.remote_models_dir(), r_in, r_out, scale, cfg))
    return "\n".join([
        "set -eu",
        f"mkdir -p {q(r_out)}",
        f"test -x {q(cfg.remote_binary)}",
        esr,
        f"n_out=$(find {q(r_out)} -maxdepth 1 -type f -name '*.png' | wc -l)",
        'echo "[*] remote: upscaled $n_out image(s)"',
        f"test \"$n_out\" -eq {int(count)}",
    ])


def super_resolve_image_files(src_paths: Sequence[str], out_dir: str, scale: int, cfg: SRConfig, *,
                              engine: Optional[str] = None, names: Optional[Sequence[str]] = None,
                              slug: str = "images") -> List[str]:
    """Upscale a batch of images at one scale. Output is ``out_dir/<name>.png`` per input
    (name defaults to the source basename without extension). Returns output paths in order."""
    cfg.validate()
    if int(scale) not in cfg.allowed_scales(engine):
        raise SuperResolutionError(f"scale x{scale} not supported by {cfg.model} (allowed {cfg.allowed_scales(engine)})")
    if not src_paths:
        return []
    names = list(names) if names else [os.path.splitext(os.path.basename(p))[0] for p in src_paths]
    if len(names) != len(src_paths) or len(set(names)) != len(names):
        raise SuperResolutionError("names must be unique and match src_paths one to one")
    for p in src_paths:
        if not os.path.isfile(p):
            raise SuperResolutionError(f"image not found: {p}")
    engine = engine or resolve_engine(cfg)
    if int(scale) not in cfg.allowed_scales(engine):
        raise SuperResolutionError(f"scale x{scale} not available for {cfg.model} on the {engine} engine "
                                   f"(allowed {cfg.allowed_scales(engine)})")
    os.makedirs(out_dir, exist_ok=True)
    outputs = [os.path.join(out_dir, f"{n}.png") for n in names]
    t0 = time.time()
    parent = cfg.work_dir or None
    if parent:
        os.makedirs(parent, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="studio_sr_img_", dir=parent) as work:
        in_dir = os.path.join(work, "in")
        res_dir = os.path.join(work, "out")
        os.makedirs(in_dir)
        os.makedirs(res_dir)
        for p, n in zip(src_paths, names):
            ext = os.path.splitext(p)[1].lower()
            if ext not in IMAGE_EXTS:
                raise SuperResolutionError(f"{p}: realesrgan-ncnn-vulkan reads jpg/png/webp only")
            shutil.copy2(p, os.path.join(in_dir, f"{n}{ext}"))
        print(f"[*] super-resolving {len(src_paths)} image(s) x{scale} via {engine}", flush=True)
        if engine == "local":
            _run_local_realesrgan(in_dir, res_dir, scale, cfg, len(src_paths))
        elif engine == "remote":
            sha8 = hashlib.sha256("|".join(sorted(names)).encode("utf-8")).hexdigest()[:8]
            root = _remote_root(cfg, slug, sha8)
            q = shlex.quote
            r_in, r_out = posixpath.join(root, "in"), posixpath.join(root, "out")
            script = build_remote_image_script(cfg, root, scale, len(src_paths))
            created = False
            try:
                _ssh_script(cfg, f"set -eu; rm -rf -- {q(root)}; mkdir -p {q(root)}", "prepare scratch dir")
                created = True
                _scp(cfg, in_dir, f"{cfg.remote_host}:{r_in}", recursive=True, label="upload images")
                _ssh_script(cfg, script, f"super-resolve images x{scale}")
                _scp(cfg, f"{cfg.remote_host}:{r_out}/.", res_dir, recursive=True, label="download images")
            finally:
                if created:
                    _remote_cleanup(cfg, root)
        else:
            raise SuperResolutionError(f"unknown engine {engine!r}")
        for n, out in zip(names, outputs):
            produced = os.path.join(res_dir, f"{n}.png")
            if not os.path.isfile(produced):
                raise SuperResolutionError(f"realesrgan produced no output for {n}")
            tmp = out + ".part.png"
            shutil.move(produced, tmp)
            os.replace(tmp, out)
    print(f"[+] {len(outputs)} image(s) written to {out_dir} in {time.time() - t0:.1f}s", flush=True)
    return outputs


def super_resolve_images(manifest: Manifest, project_dir: str, cfg: SRConfig, *, force: bool = False) -> List[Dict[str, Any]]:
    """/stickman-long flow: every image shot below target -> assets/sr/scene_XX.png,
    manifest re-pointed and saved as manifest.json. Returns one record per image shot.
    The original path is kept in ``shot.extra["source_image_file"]`` so ``force`` (or a
    source newer than its SR output) rebuilds from the original, not from the SR png.
    Raises SuperResolutionError when any shot failed (the shots that succeeded are already
    saved; the records are attached to the exception as ``exc.records``)."""
    cfg.validate()
    project_dir = os.path.abspath(project_dir)
    target = cfg.effective_target(manifest)
    out_dir = os.path.join(project_dir, IMAGE_SR_SUBDIR)
    records: List[Dict[str, Any]] = []
    todo: Dict[int, List[Tuple[Shot, str, str, Dict[str, Any]]]] = {}

    def _repoint(shot: Shot, source_rel: str, out_rel: str) -> None:
        out_rel = out_rel.replace(os.sep, "/")
        if source_rel.replace(os.sep, "/") != out_rel and not shot.extra.get("source_image_file"):
            shot.extra["source_image_file"] = source_rel
        shot.image_file = out_rel

    code_skipped = [s.id for s in manifest.image_shots() if s.is_code]
    if code_skipped:
        print(f"[*] image gate: {len(code_skipped)} code-scene shot(s) skipped (rendered natively at "
              f"{target[0]}x{target[1]} by `studio animate`): {code_skipped}", flush=True)
    for shot in manifest.image_shots():
        if shot.is_code:
            continue
        rel = shot.image_file or f"assets/scene_{shot.id:02d}.jpg"
        source_rel = str(shot.extra.get("source_image_file") or "")
        if source_rel and os.path.isfile(resolve_asset_path(project_dir, source_rel)):
            rel = source_rel  # image_file already points at an SR output; gate on the original
        src = resolve_asset_path(project_dir, rel)
        out_rel = os.path.join(IMAGE_SR_SUBDIR, f"scene_{shot.id:02d}.png")
        out_abs = os.path.join(project_dir, out_rel)
        rec: Dict[str, Any] = {"id": shot.id, "src": src, "src_rel": rel, "w": 0, "h": 0, "needs_sr": False, "scale": None,
                               "out": None, "out_w": None, "out_h": None, "ok": False, "status": "", "msg": ""}
        records.append(rec)
        if not os.path.isfile(src):
            rec.update(status="failed", msg=f"image missing: {src}")
            print(f"[!] scene {shot.id:02d}: {rec['msg']}", flush=True)
            continue
        w, h = probe_image(src, ffprobe=cfg.ffprobe)
        rec.update(w=w, h=h)
        if not needs_super_resolution(w, h, target):
            rec.update(ok=True, status="skipped", msg=f"{w}x{h} at/above target")
            continue
        scale = choose_scale(w, h, target, cfg.allowed_scales()) if cfg.auto_scale else int(cfg.scale)
        rec.update(needs_sr=True, scale=scale, out=out_abs)
        if w * scale < target[0] or h * scale < target[1]:
            rec.update(status="failed", msg=f"{w}x{h} x{scale} = {w * scale}x{h * scale}, still below target; regenerate the image")
            print(f"[!] scene {shot.id:02d}: {rec['msg']}", flush=True)
            continue
        if os.path.isfile(out_abs) and not force and os.path.abspath(src) != os.path.abspath(out_abs):
            ow, oh = probe_image(out_abs, ffprobe=cfg.ffprobe)
            stale = os.path.getmtime(src) > os.path.getmtime(out_abs)
            if not needs_super_resolution(ow, oh, target) and not stale:
                rec.update(ok=True, status="reused", out_w=ow, out_h=oh, msg="existing SR output kept",
                           repointed=(shot.image_file != out_rel))
                _repoint(shot, rel, out_rel)
                continue
            if stale:
                print(f"[*] scene {shot.id:02d}: source is newer than {out_rel}; rebuilding", flush=True)
        todo.setdefault(scale, []).append((shot, src, out_rel, rec))

    n_todo = sum(len(v) for v in todo.values())
    print(f"[*] image gate: {len(records)} image shot(s), {n_todo} need super-resolution, "
          f"{sum(1 for r in records if r['status'] == 'reused')} reused, "
          f"{sum(1 for r in records if r['status'] == 'skipped')} already at target {target[0]}x{target[1]}", flush=True)
    # Only a reuse that actually re-pointed image_file dirties the manifest; a plain
    # rerun over already re-pointed shots must not rewrite manifest.json.
    changed = any(r.get("repointed") for r in records)
    if todo:
        engine = resolve_engine(cfg)
        for scale in sorted(todo):
            group = todo[scale]
            try:
                super_resolve_image_files(
                    [src for _, src, _, _ in group], out_dir, scale, cfg, engine=engine,
                    names=[f"scene_{shot.id:02d}" for shot, _, _, _ in group],
                    slug=manifest.project_slug or os.path.basename(project_dir),
                )
            except SuperResolutionError as exc:
                for _, _, _, rec in group:
                    rec.update(status="failed", msg=str(exc))
                print(f"[!] x{scale} batch failed: {exc}", flush=True)
                continue
            for shot, _, out_rel, rec in group:
                out_abs = os.path.join(project_dir, out_rel)
                ow, oh = probe_image(out_abs, ffprobe=cfg.ffprobe)
                if needs_super_resolution(ow, oh, target):
                    rec.update(status="failed", out_w=ow, out_h=oh, msg=f"output {ow}x{oh} still below target")
                    print(f"[!] scene {shot.id:02d}: {rec['msg']}", flush=True)
                    continue
                rec.update(ok=True, status="generated", out_w=ow, out_h=oh, msg=f"{rec['w']}x{rec['h']} -> {ow}x{oh}")
                _repoint(shot, rec["src_rel"], out_rel)
                changed = True
                print(f"[+] scene {shot.id:02d}: {rec['msg']} -> {out_rel}", flush=True)
    if changed:
        path = save_manifest(manifest, project_dir)
        print(f"[+] manifest re-pointed to SR images and saved: {path}", flush=True)
    failed = [r["id"] for r in records if r["status"] == "failed"]
    if failed:
        print(f"[!] {len(failed)} image shot(s) failed: {failed}", flush=True)
        exc = SuperResolutionError(
            f"{len(failed)} image shot(s) failed super-resolution: {failed}; the manifest still points "
            f"at sub-target images for them, so `studio animate` would upsample. Fix and rerun `studio sr`.")
        exc.records = records  # type: ignore[attr-defined]
        raise exc
    return records


# ---------------------------------------------------------------------------
# One entry point for the CLI
# ---------------------------------------------------------------------------

def run_super_resolution(manifest: Manifest, project_dir: str, cfg: SRConfig, *, force: bool = False,
                         dry_run: bool = False) -> Dict[str, Any]:
    """Gate, print the plan, then dispatch by manifest.asset_type unless dry_run.
    Returns {"plan": ..., "result": path | records | None}."""
    plan = plan_project(manifest, project_dir, cfg)
    print_plan(plan)
    if dry_run:
        print("[*] dry run: nothing executed (no ssh/scp/ffmpeg encode)", flush=True)
        return {"plan": plan, "result": None}
    if plan["missing"]:
        raise SuperResolutionError(f"cannot run super-resolution with missing assets: {plan['missing']}")
    if manifest.asset_type == "image":
        return {"plan": plan, "result": super_resolve_images(manifest, project_dir, cfg, force=force)}
    return {"plan": plan, "result": super_resolve_video_project(manifest, project_dir, cfg, force=force)}


def config_to_dict(cfg: SRConfig) -> Dict[str, Any]:
    data = asdict(cfg)
    data["target"] = list(cfg.target)
    return data


__all__ = [
    "SRConfig", "SuperResolutionError", "ALLOWED_SCALES", "ENGINES", "DEFAULT_LOCAL_BINARY", "DEFAULT_MODEL",
    "needs_super_resolution", "choose_scale", "model_scales_from_name", "model_scales_in_dir", "probe_video", "probe_image",
    "plan_project", "format_plan", "print_plan",
    "local_binary_available", "check_remote", "resolve_engine",
    "normalize_and_concat", "verify_video_sr_base", "super_resolve_video_file", "super_resolve_video_project",
    "build_remote_video_script", "build_remote_image_script",
    "super_resolve_image_files", "super_resolve_images", "run_super_resolution", "config_to_dict",
]
