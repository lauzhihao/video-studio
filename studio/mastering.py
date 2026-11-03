"""
mastering.py - Broadcast audio mastering engine shared by /stickman (short form,
video shots with native Foley) and /stickman-long (long form, image shots, no Foley).

One filtergraph, two presets (studio.mastering presets):

    VO   : volume -> highpass 80 Hz -> aresample 48k async -> stereo -> atrim/apad to T -> asplit
    SFX  : volume -> aresample 48k async -> stereo -> atrim/apad to T            (short preset only)
    ACC  : volume -> aresample 48k async -> stereo -> atrim/apad to T            (accent layer, studio.sfx_engine)
    BGM  : volume -> highpass 80 Hz -> 2.5 kHz notch -> atrim/apad to T -> fade out -> aresample
           -> sidechaincompress keyed by the VO (ducking)
    MIX  : amix inputs=2..4 duration=first normalize=0 -> loudnorm (EBU R128) -> aresample 48k

The accent layer (opening ding + sparse hits on key beats, ``out/sfx_accents.wav``) is its
own input with ``accent_gain``, so adding it never changes the approved VO / Foley / BGM
balance; per-hit levels live in ``out/sfx_events.json``.

Loudness is normalised in two passes: pass 1 measures the mix with
``loudnorm=print_format=json``, pass 2 re-runs the same graph with the measured
values and ``linear=true`` (the discipline / focused project scripts' recipe).
``verify_loudness`` re-measures the finished WAV with ``ebur128=peak=true``.

The BGM bed is never looped with ``-stream_loop -1`` (banned); it goes through
``tools.audio_looper.prepare_seamless_bgm_track`` (equal power crossfade loop).
The rendered loop is cached at ``work_dir/bgm_seamless_loop.wav`` next to a
``bgm_seamless_loop.json`` sidecar that records the source (abspath, size, mtime)
and the crossfade; the cache is reused only when all of those match and the loop
is long enough, so switching BGM never mixes the previous track's loop in.

Balance note (vs the long-form render_video.py source): every branch is forced to
the master layout with a unity-gain ``pan`` for mono sources, whereas
render_video.py let amix negotiate mono and shipped a mono master. Measured on the
carsick voiceover + bgm (ebur128, VO-only / BGM-only through both chains), this
puts the VO +2.6 dB hotter against the bed than the released carsick master at
the old ``bgm_gain=0.15``. The ``long`` preset therefore carries ``bgm_gain=0.20``
(0.15 * 10^(2.6/20) = 0.202), which restores the approved balance while keeping
the stereo master.

Public API
----------
    MasterSpec, PRESETS
    prepare_bgm(bgm_path, total_duration, work_dir, spec) -> str
    build_filtergraph(spec, total_duration, *, vo_index, bgm_index, sfx_index=None, accent_index=None, measured=None, ...) -> str
    measure_loudness_pass1(cmd_inputs, graph) -> dict
    master_audio(vo_path, bgm_path, out_wav, total_duration, *, sfx_path=None, accent_path=None, spec=PRESETS["short"], work_dir=None) -> dict
    verify_loudness(path, *, target_i=None, target_tp=None, tolerance_lu=1.0) -> dict
    predict_loudnorm_mode(pass1, spec) -> (mode, reason)   # "linear" | "dynamic", ffmpeg's own gate
    master_project(project_dir, *, vo=None, bgm=None, sfx="auto", accents="auto", preset=None, duration=None, out=None) -> dict
    preset_for_manifest(manifest) -> str;  default_sfx_path(manifest, project_dir) -> Optional[str]
"""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
from dataclasses import asdict, dataclass, replace
from typing import Any, Dict, List, Optional

from tools.audio_looper import get_audio_duration, prepare_seamless_bgm_track
from studio.manifest import (
    REPO_ROOT,
    Manifest,
    default_bgm_path,
    load_manifest,
    preroll_sec,
    resolve_asset_path,
)

FFMPEG = os.environ.get("STUDIO_FFMPEG", "ffmpeg")
FFPROBE = os.environ.get("STUDIO_FFPROBE", "ffprobe")

DEFAULT_MASTER_WAV = os.path.join("out", "master_audio.wav")
BGM_LOOP_FILENAME = "bgm_seamless_loop.wav"
# Sidecar that pins the cached loop to the source it was rendered from.
BGM_LOOP_SIDECAR_FILENAME = "bgm_seamless_loop.json"
# Native Foley sources for ``sfx="auto"`` on video projects, first hit wins.
AUTO_SFX_CANDIDATES = (
    os.path.join("out", "final_stitched.mp4"),
    os.path.join("out", "final_1080p_raw.mp4"),
)
# Input side ``-t`` margin: filters get a little more than T, atrim/apad do the exact cut.
_INPUT_READ_MARGIN_SEC = 1.0


# ---------------------------------------------------------------------------
# Spec / presets
# ---------------------------------------------------------------------------

@dataclass
class MasterSpec:
    """All tunables of the 3-layer bus. Gains are linear amplitude multipliers."""
    vo_gain: float = 1.4
    sfx_gain: float = 0.35
    # Accent layer (studio.sfx_engine). Per-hit levels are baked into the layer, so unity here.
    accent_gain: float = 1.0
    bgm_gain: float = 0.18
    highpass_hz: float = 80.0
    lowpass_hz: float = 0.0
    notch_hz: float = 2500.0
    notch_q: float = 1.2
    notch_gain_db: float = -2.5
    duck_threshold: float = 0.08
    duck_ratio: float = 2.5
    duck_attack_ms: float = 120.0
    duck_release_ms: float = 350.0
    target_i: float = -14.0
    target_tp: float = -1.0
    target_lra: float = 7.0
    fade_out_sec: float = 2.5
    sample_rate: int = 48000
    channels: int = 2
    bgm_crossfade_sec: float = 6.0
    bgm_delay_sec: float = 0.0
    bgm_fade_in_sec: float = 0.8
    two_pass: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @property
    def channel_layout(self) -> str:
        return "mono" if int(self.channels) == 1 else "stereo"


PRESETS: Dict[str, MasterSpec] = {
    # /stickman: VO x1.4, native Foley x0.35, BGM x0.18 with a 2.5 dB notch.
    "short": MasterSpec(),
    # /stickman-long: no Foley layer, gentler VO, deeper notch, warm 4.5kHz lowpass to eliminate shrill highs.
    "long": MasterSpec(vo_gain=1.2, bgm_gain=0.18, notch_gain_db=-3.0, sfx_gain=0.0, lowpass_hz=4500.0),
}


def get_preset(name: str, **overrides: Any) -> MasterSpec:
    """Copy of a preset, optionally with field overrides (unknown keys raise)."""
    if name not in PRESETS:
        raise KeyError(f"unknown master preset {name!r}; choose from {sorted(PRESETS)}")
    return replace(PRESETS[name], **overrides) if overrides else replace(PRESETS[name])


def preset_for_manifest(manifest: Manifest) -> str:
    """video projects carry native Foley -> short; image projects -> long."""
    return "long" if manifest.asset_type == "image" else "short"


# ---------------------------------------------------------------------------
# Probing helpers
# ---------------------------------------------------------------------------

def _run(cmd: List[str], *, what: str) -> subprocess.CompletedProcess:
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        tail = (proc.stderr or "")[-2500:]
        raise RuntimeError(f"{what} failed (exit {proc.returncode}):\n{tail}")
    return proc


def probe_audio_stream(path: str) -> Optional[Dict[str, Any]]:
    """First audio stream of any container (wav/mp3/mp4), or None when there is none."""
    cmd = [
        FFPROBE, "-v", "error", "-select_streams", "a:0",
        "-show_entries", "stream=index,codec_name,sample_rate,channels,duration",
        "-of", "json", path,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"ffprobe failed on {path}: {(proc.stderr or '')[-800:]}")
    try:
        streams = json.loads(proc.stdout or "{}").get("streams") or []
    except json.JSONDecodeError:
        streams = []
    if not streams:
        return None
    s = streams[0]
    return {
        "index": int(s.get("index", 0)),
        "codec": s.get("codec_name", ""),
        "sample_rate": int(s["sample_rate"]) if str(s.get("sample_rate", "")).isdigit() else None,
        "channels": int(s["channels"]) if s.get("channels") is not None else None,
        "duration": float(s["duration"]) if s.get("duration") not in (None, "", "N/A") else None,
    }


def probe_duration(path: str) -> float:
    """Container duration in seconds (format=duration)."""
    return get_audio_duration(path)


def _require_audio(path: str, role: str) -> Dict[str, Any]:
    if not path or not os.path.isfile(path):
        raise FileNotFoundError(f"{role} file not found: {path}")
    info = probe_audio_stream(path)
    if info is None:
        raise RuntimeError(f"{role} has no audio stream: {path}")
    return info


# ---------------------------------------------------------------------------
# BGM bed
# ---------------------------------------------------------------------------

def _bgm_loop_identity(bgm_path: str, spec: MasterSpec) -> Dict[str, Any]:
    """What a cached loop must have been rendered from to be reusable."""
    st = os.stat(bgm_path)
    return {
        "source": os.path.abspath(bgm_path),
        "size": int(st.st_size),
        "mtime": round(float(st.st_mtime), 6),
        "crossfade_sec": round(float(spec.bgm_crossfade_sec), 6),
    }


def _read_loop_sidecar(sidecar_path: str) -> Optional[Dict[str, Any]]:
    try:
        with open(sidecar_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_loop_sidecar(sidecar_path: str, payload: Dict[str, Any]) -> None:
    tmp = sidecar_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2, sort_keys=True)
    os.replace(tmp, sidecar_path)


def prepare_bgm(bgm_path: str, total_duration: float, work_dir: str, spec: MasterSpec = PRESETS["short"]) -> str:
    """Seamless BGM bed of at least ``total_duration`` seconds.

    Delegates to ``tools.audio_looper.prepare_seamless_bgm_track`` (equal power
    quarter sine crossfade at every loop seam). When the track is already long
    enough the original file path comes back untouched. The rendered loop lives at
    ``work_dir/bgm_seamless_loop.wav`` with a ``bgm_seamless_loop.json`` sidecar
    (source abspath / size / mtime / crossfade). It is reused only when the sidecar
    matches the requested source and crossfade and the loop is long enough; a loop
    without a sidecar, or one built from another track, is re-rendered.
    """
    bgm_path = os.path.abspath(bgm_path)
    if not os.path.isfile(bgm_path):
        raise FileNotFoundError(f"BGM file not found: {bgm_path}")
    if total_duration <= 0:
        raise ValueError(f"total_duration must be positive, got {total_duration}")
    os.makedirs(work_dir, exist_ok=True)
    work_dir = os.path.abspath(work_dir)
    loop_path = os.path.join(work_dir, BGM_LOOP_FILENAME)
    sidecar_path = os.path.join(work_dir, BGM_LOOP_SIDECAR_FILENAME)

    bgm_len = get_audio_duration(bgm_path)
    if total_duration <= bgm_len:
        print(f"[*] BGM {os.path.basename(bgm_path)} is {bgm_len:.1f}s >= {total_duration:.1f}s, no loop needed")
        return bgm_path

    identity = _bgm_loop_identity(bgm_path, spec)
    if os.path.isfile(loop_path):
        sidecar = _read_loop_sidecar(sidecar_path)
        if sidecar and all(sidecar.get(k) == v for k, v in identity.items()):
            try:
                loop_len = get_audio_duration(loop_path)
            except RuntimeError:
                loop_len = 0.0
            if loop_len >= total_duration:
                print(f"[*] Reusing seamless BGM loop {loop_path} ({loop_len:.1f}s, "
                      f"source {os.path.basename(bgm_path)})")
                return loop_path
            print(f"[*] Cached BGM loop is {loop_len:.1f}s < {total_duration:.1f}s, re-rendering")
        else:
            cached_src = os.path.basename(str(sidecar.get("source", ""))) if sidecar else "unknown source"
            print(f"[*] Cached BGM loop {loop_path} was built from {cached_src} "
                  f"(need {os.path.basename(bgm_path)}, crossfade {spec.bgm_crossfade_sec:.1f}s), re-rendering")

    # Never leave a sidecar that describes a loop we are about to overwrite.
    if os.path.exists(sidecar_path):
        os.remove(sidecar_path)
    print(f"[*] Rendering seamless BGM loop: {bgm_len:.1f}s track -> {total_duration:.1f}s "
          f"(crossfade {spec.bgm_crossfade_sec:.1f}s)")
    out = prepare_seamless_bgm_track(
        bgm_path, total_duration,
        crossfade_duration=spec.bgm_crossfade_sec,
        output_path=loop_path,
    )
    out_len = get_audio_duration(out)
    _write_loop_sidecar(sidecar_path, {
        **identity,
        "source_duration_sec": round(bgm_len, 3),
        "target_duration_sec": round(float(total_duration), 3),
        "loop_duration_sec": round(out_len, 3),
        "loop": os.path.abspath(out),
    })
    print(f"[+] Seamless BGM loop ready: {out} ({out_len:.1f}s, source {os.path.basename(bgm_path)})")
    return out


# ---------------------------------------------------------------------------
# Filtergraph
# ---------------------------------------------------------------------------

def _layout_stage(spec: MasterSpec, channels: Optional[int]) -> str:
    """Force every branch to the master layout so amix never negotiates mono.

    A mono source going through ``aformat`` is upmixed at -3 dB per side; the
    explicit ``pan`` keeps unity gain so the preset gains mean what they say.
    (The long-form render_video.py left this to amix negotiation and shipped a
    mono master; against that release the mono VO would sit +2.6 dB hotter over
    the stereo bed at the old gains, which is why the ``long`` preset uses
    bgm_gain 0.20, see the module docstring.)
    """
    if spec.channel_layout == "mono":
        return "aformat=channel_layouts=mono"
    if channels == 1:
        return "pan=stereo|c0=c0|c1=c0"
    return "aformat=channel_layouts=stereo"


def _fmt(value: float) -> str:
    return f"{float(value):.6g}"


def _loudnorm_targets(spec: MasterSpec) -> str:
    return f"loudnorm=I={spec.target_i:.2f}:TP={spec.target_tp:.2f}:LRA={spec.target_lra:.2f}"


def _measured_float(measured: Dict[str, Any], key: str) -> float:
    if key not in measured:
        raise KeyError(f"measured loudness dict lacks {key!r} (pass-1 loudnorm JSON keys expected)")
    value = float(measured[key])
    if not math.isfinite(value):
        raise ValueError(f"measured {key} is not finite ({measured[key]!r}); the pass-1 mix was silent?")
    return value


def build_filtergraph(
    spec: MasterSpec,
    total_duration: float,
    *,
    vo_index: int,
    bgm_index: int,
    sfx_index: Optional[int] = None,
    accent_index: Optional[int] = None,
    measured: Optional[Dict[str, Any]] = None,
    vo_channels: Optional[int] = None,
    bgm_channels: Optional[int] = None,
    sfx_channels: Optional[int] = None,
    accent_channels: Optional[int] = None,
    preroll: float = 0.0,
) -> str:
    """The complete ``-filter_complex`` string, output pad ``[aout]``.

    ``*_index`` are ffmpeg input positions (``-i`` order, 0-based); the caller owns
    the mapping and must keep it identical between pass 1 and pass 2.
    ``measured=None``  -> pass-1 graph: ``loudnorm ...:print_format=json``
                          (also the single-pass dynamic graph when spec.two_pass is off)
    ``measured=dict``  -> pass-2 graph: ``loudnorm ...:measured_*:offset:linear=true``
    ``*_channels`` (probed by master_audio) pick a unity-gain mono upmix; None falls
    back to ``aformat`` (which upmixes mono at -3 dB).
    """
    if total_duration <= 0:
        raise ValueError(f"total_duration must be positive, got {total_duration}")
    indices = [vo_index, bgm_index] + [i for i in (sfx_index, accent_index) if i is not None]
    if any((not isinstance(i, int)) or i < 0 for i in indices):
        raise ValueError(f"input indices must be non-negative ints, got {indices}")
    if len(set(indices)) != len(indices):
        raise ValueError(f"input indices must be distinct, got vo={vo_index} bgm={bgm_index} "
                         f"sfx={sfx_index} accent={accent_index}")

    T = float(total_duration)
    sr = int(spec.sample_rate)
    fade_d = min(float(spec.fade_out_sec), T)
    fade_st = max(0.0, T - fade_d)
    trim = f"atrim=0:{T:.3f},apad=whole_dur={T:.3f}"

    parts: List[str] = []
    # Voice: gain, rumble cut, resample, layout, exact length, split for the sidechain key.
    # preroll: the narration (and with it the ducking key) starts after the silent head
    vo_delay = f"adelay=delays={int(round(float(preroll) * 1000))}:all=1," if preroll > 0 else ""
    parts.append(
        f"[{vo_index}:a:0]volume={_fmt(spec.vo_gain)},highpass=f={_fmt(spec.highpass_hz)},"
        f"aresample={sr}:async=1,{_layout_stage(spec, vo_channels)},{vo_delay}{trim},asplit=2[vo1][vo2]"
    )
    # Native Foley (short preset only).
    if sfx_index is not None:
        parts.append(
            f"[{sfx_index}:a:0]volume={_fmt(spec.sfx_gain)},aresample={sr}:async=1,"
            f"{_layout_stage(spec, sfx_channels)},{trim}[sfx]"
        )
    # Accent hits (not ducked: they sit on purpose at the word they mark).
    if accent_index is not None:
        parts.append(
            f"[{accent_index}:a:0]volume={_fmt(spec.accent_gain)},aresample={sr}:async=1,"
            f"{_layout_stage(spec, accent_channels)},{trim}[acc]"
        )
    # Music bed: gain, rumble cut, presence notch out of the voice band, exact length, outro fade.
    bgm_filters = [
        f"volume={_fmt(spec.bgm_gain)}",
        f"highpass=f={_fmt(spec.highpass_hz)}",
        f"equalizer=f={_fmt(spec.notch_hz)}:t=q:w={_fmt(spec.notch_q)}:g={_fmt(spec.notch_gain_db)}",
    ]
    if spec.lowpass_hz > 0:
        bgm_filters.append(f"lowpass=f={_fmt(spec.lowpass_hz)}")
    bgm_filters.extend([
        f"aresample={sr}:async=1",
        _layout_stage(spec, bgm_channels),
    ])
    bgm_delay = float(spec.bgm_delay_sec)
    if bgm_delay > 0:
        if spec.bgm_fade_in_sec > 0:
            bgm_filters.append(f"afade=t=in:st=0:d={float(spec.bgm_fade_in_sec):.3f}")
        bgm_del_ms = int(round(bgm_delay * 1000))
        bgm_filters.append(f"adelay=delays={bgm_del_ms}:all=1")
    bgm_filters.append(trim)
    bgm_filters.append(f"afade=t=out:st={fade_st:.3f}:d={fade_d:.3f}")
    parts.append(f"[{bgm_index}:a:0]{','.join(bgm_filters)}[bgm_eq]")
    # Duck the bed under the voice.
    parts.append(
        f"[bgm_eq][vo1]sidechaincompress=threshold={_fmt(spec.duck_threshold)}:ratio={_fmt(spec.duck_ratio)}:"
        f"attack={_fmt(spec.duck_attack_ms)}:release={_fmt(spec.duck_release_ms)}[bgm_ducked]"
    )
    # Sum. duration=first pins the mix to the (padded) voice length == T.
    pads = ["[vo2]"] + (["[sfx]"] if sfx_index is not None else []) + (["[acc]"] if accent_index is not None else []) + ["[bgm_ducked]"]
    parts.append(f"{''.join(pads)}amix=inputs={len(pads)}:duration=first:weights={' '.join('1' * len(pads))}:normalize=0[mixed]")

    # Loudness. loudnorm runs at 192 kHz internally, so resample back afterwards.
    ln = _loudnorm_targets(spec)
    if measured is None:
        ln += ":print_format=json"
    else:
        ln += (
            f":measured_I={_measured_float(measured, 'input_i'):.2f}"
            f":measured_TP={_measured_float(measured, 'input_tp'):.2f}"
            f":measured_LRA={_measured_float(measured, 'input_lra'):.2f}"
            f":measured_thresh={_measured_float(measured, 'input_thresh'):.2f}"
            f":offset={_measured_float(measured, 'target_offset'):.2f}"
            f":linear=true:print_format=json"
        )
    parts.append(f"[mixed]{ln},aresample={sr}[aout]")
    return ";".join(parts)


# ---------------------------------------------------------------------------
# loudnorm / ebur128 parsing
# ---------------------------------------------------------------------------

_LOUDNORM_KEYS = (
    "input_i", "input_tp", "input_lra", "input_thresh",
    "output_i", "output_tp", "output_lra", "output_thresh", "target_offset",
)


def parse_loudnorm_json(stderr: str) -> Optional[Dict[str, Any]]:
    """The last ``{...}`` block loudnorm printed; numeric strings become floats."""
    if not stderr:
        return None
    end = stderr.rfind("}")
    start = stderr.rfind("{", 0, end if end >= 0 else None)
    if start < 0 or end <= start:
        return None
    try:
        raw = json.loads(stderr[start:end + 1])
    except json.JSONDecodeError:
        return None
    if "input_i" not in raw:
        return None
    out: Dict[str, Any] = {}
    for key, value in raw.items():
        if key in _LOUDNORM_KEYS:
            try:
                out[key] = float(value)
            except (TypeError, ValueError):
                out[key] = value
        else:
            out[key] = value
    return out


def measure_loudness_pass1(cmd_inputs: List[str], graph: str) -> Dict[str, Any]:
    """Run the pass-1 graph to the null muxer and return loudnorm's JSON stats.

    ``cmd_inputs`` is the exact list of ffmpeg input arguments (``-t .. -i path`` ...)
    that pass 2 will reuse, so the ``[N:a:0]`` pads in ``graph`` line up.
    """
    if "print_format=json" not in graph:
        raise ValueError("pass-1 graph must end in loudnorm ...:print_format=json (measured=None)")
    cmd = [FFMPEG, "-hide_banner", "-nostats", "-y", *cmd_inputs,
           "-filter_complex", graph, "-map", "[aout]", "-f", "null", "-"]
    proc = _run(cmd, what="pass-1 loudness measurement")
    stats = parse_loudnorm_json(proc.stderr)
    if stats is None:
        raise RuntimeError("pass-1 loudnorm JSON missing from ffmpeg output:\n" + (proc.stderr or "")[-1500:])
    for key in ("input_i", "input_tp", "input_lra", "input_thresh", "target_offset"):
        _measured_float(stats, key)
    return stats


def predict_loudnorm_mode(pass1: Dict[str, Any], spec: MasterSpec) -> tuple[str, str]:
    """Which mode ``loudnorm ... linear=true`` will actually pick for pass 2.

    Mirrors the gate in libavfilter/af_loudnorm.c ``init()``: linear only when
    ``measured_TP + (I - measured_I) <= TP`` and ``measured_LRA <= LRA`` (and the
    measured values are not the option defaults). Returns ``(mode, reason)`` with
    ``mode`` "linear" or "dynamic" and ``reason`` empty for linear.
    """
    input_i = _measured_float(pass1, "input_i")
    input_tp = _measured_float(pass1, "input_tp")
    input_lra = _measured_float(pass1, "input_lra")
    input_thresh = _measured_float(pass1, "input_thresh")
    offset_tp = input_tp + (float(spec.target_i) - input_i)
    reasons: List[str] = []
    if offset_tp > float(spec.target_tp):
        reasons.append(f"offset_tp={offset_tp:+.2f} > {float(spec.target_tp):+.2f} dBTP")
    if input_lra > float(spec.target_lra):
        reasons.append(f"LRA {input_lra:.2f} > {float(spec.target_lra):.2f} LU")
    if input_tp == 99 or input_thresh == -70 or input_lra == 0 or input_i == 0:
        reasons.append("measured values equal loudnorm's option defaults")
    if reasons:
        return "dynamic", "; ".join(reasons)
    return "linear", ""


_EBUR_PATTERNS = {
    "integrated_lufs": re.compile(r"^\s*I:\s+(-?inf|nan|-?[0-9.]+)\s+LUFS", re.I),
    "threshold_lufs": re.compile(r"^\s*Threshold:\s+(-?inf|nan|-?[0-9.]+)\s+LUFS", re.I),
    "lra_lu": re.compile(r"^\s*LRA:\s+(-?inf|nan|-?[0-9.]+)\s+LU", re.I),
    "lra_low_lufs": re.compile(r"^\s*LRA low:\s+(-?inf|nan|-?[0-9.]+)\s+LUFS", re.I),
    "lra_high_lufs": re.compile(r"^\s*LRA high:\s+(-?inf|nan|-?[0-9.]+)\s+LUFS", re.I),
    "true_peak_dbtp": re.compile(r"^\s*Peak:\s+(-?inf|nan|-?[0-9.]+)\s+dBFS", re.I),
}


def verify_loudness(
    path: str,
    *,
    target_i: Optional[float] = None,
    target_tp: Optional[float] = None,
    tolerance_lu: float = 1.0,
) -> Dict[str, Any]:
    """Measure a finished file with ``ebur128=peak=true``.

    Returns integrated_lufs / lra_lu / true_peak_dbtp / threshold_lufs / duration_sec.
    With ``target_i`` / ``target_tp`` given, also ``within_target`` (integrated within
    +-tolerance_lu of target_i AND true peak <= target_tp).
    """
    if not os.path.isfile(path):
        raise FileNotFoundError(f"cannot verify loudness, file missing: {path}")
    cmd = [FFMPEG, "-hide_banner", "-nostats", "-i", path, "-af", "ebur128=peak=true", "-f", "null", "-"]
    proc = _run(cmd, what="ebur128 verification")
    stderr = proc.stderr or ""
    summary = stderr[stderr.rfind("Summary:"):] if "Summary:" in stderr else ""
    report: Dict[str, Any] = {"file": path}
    for key, pattern in _EBUR_PATTERNS.items():
        report[key] = None
        for line in summary.splitlines():
            m = pattern.match(line)
            if m:
                report[key] = float(m.group(1))
                break
    # Threshold appears twice (integrated block, then LRA block); the first one is the gate.
    try:
        report["duration_sec"] = round(get_audio_duration(path), 3)
    except RuntimeError:
        report["duration_sec"] = None
    if target_i is not None or target_tp is not None:
        ok = True
        if target_i is not None:
            li = report.get("integrated_lufs")
            ok = ok and li is not None and math.isfinite(li) and abs(li - target_i) <= tolerance_lu
        if target_tp is not None:
            tp = report.get("true_peak_dbtp")
            ok = ok and tp is not None and math.isfinite(tp) and tp <= target_tp + 1e-9
        report["target_i"] = target_i
        report["target_tp"] = target_tp
        report["tolerance_lu"] = tolerance_lu
        report["within_target"] = bool(ok)
    return report


# ---------------------------------------------------------------------------
# Master
# ---------------------------------------------------------------------------

def master_audio(
    vo_path: str,
    bgm_path: str,
    out_wav: str,
    total_duration: float,
    *,
    sfx_path: Optional[str] = None,
    accent_path: Optional[str] = None,
    preroll: float = 0.0,
    spec: MasterSpec = PRESETS["short"],
    work_dir: Optional[str] = None,
    strict: bool = False,
) -> Dict[str, Any]:
    """Mix VO (+ optional native Foley, + optional accent layer) over a ducked seamless
    BGM bed and write a loudness-normalised PCM WAV of exactly ``total_duration`` seconds.

    ``sfx_path`` may be any container with an audio stream (an mp4 works: only its
    first audio stream is read). It is skipped with a notice when the preset has
    ``sfx_gain <= 0`` (the long preset). ``accent_path`` (studio.sfx_engine output) is
    mixed with ``accent_gain`` in both presets.
    Returns {"out", "bgm_used", "sfx_used", "duration", "preset", "pass1", "pass2",
             "verify", "filtergraph", "inputs"}.
    ``strict=True`` raises RuntimeError when ``verify`` misses the target window.
    """
    if total_duration <= 0:
        raise ValueError(f"total_duration must be positive, got {total_duration}")
    vo_path = os.path.abspath(vo_path)
    bgm_path = os.path.abspath(bgm_path)
    out_wav = os.path.abspath(out_wav)
    work_dir = os.path.abspath(work_dir) if work_dir else os.path.dirname(out_wav)
    os.makedirs(work_dir, exist_ok=True)
    os.makedirs(os.path.dirname(out_wav), exist_ok=True)
    T = float(total_duration)

    vo_info = _require_audio(vo_path, "voiceover")
    _require_audio(bgm_path, "bgm")
    sfx_used: Optional[str] = None
    sfx_info: Optional[Dict[str, Any]] = None
    if sfx_path:
        if spec.sfx_gain <= 0:
            print(f"[!] preset has sfx_gain={spec.sfx_gain}, ignoring sfx source {sfx_path}")
        else:
            sfx_used = os.path.abspath(sfx_path)
            sfx_info = _require_audio(sfx_used, "sfx")
    accent_used: Optional[str] = None
    accent_info: Optional[Dict[str, Any]] = None
    if accent_path:
        if spec.accent_gain <= 0:
            print(f"[!] preset has accent_gain={spec.accent_gain}, ignoring accent layer {accent_path}")
        else:
            accent_used = os.path.abspath(accent_path)
            accent_info = _require_audio(accent_used, "accents")

    print(f"[*] Mastering {T:.2f}s  VO={os.path.basename(vo_path)} "
          f"({vo_info['sample_rate']} Hz, {vo_info['channels']} ch)  "
          f"BGM={os.path.basename(bgm_path)}  SFX={os.path.basename(sfx_used) if sfx_used else 'none'}  "
          f"ACCENTS={os.path.basename(accent_used) if accent_used else 'none'}")
    vo_dur = vo_info.get("duration")
    if not vo_dur:
        try:
            vo_dur = probe_duration(vo_path)
        except RuntimeError:
            vo_dur = None
    if vo_dur and vo_dur < T - 0.5:
        print(f"[!] voiceover is {vo_dur:.2f}s, shorter than the {T:.2f}s timeline; "
              f"the tail is padded with silence")
    elif vo_dur and vo_dur > T + 0.5:
        msg = (f"voiceover is {vo_dur:.2f}s, longer than the {T:.2f}s timeline; "
               f"the last {vo_dur - T:.2f}s of narration are cut")
        if strict:
            raise RuntimeError(msg + " (strict)")
        print(f"[!] {msg}")

    bgm_used = prepare_bgm(bgm_path, T, work_dir, spec)
    bgm_info = _require_audio(bgm_used, "bgm bed")

    # Input order is the contract between the command line and the graph pads.
    read_t = f"{T + _INPUT_READ_MARGIN_SEC:.3f}"
    inputs: List[str] = [vo_path, bgm_used]
    cmd_inputs: List[str] = ["-t", read_t, "-i", vo_path, "-t", read_t, "-i", bgm_used]
    vo_index, bgm_index, sfx_index, accent_index = 0, 1, None, None
    if sfx_used:
        sfx_index = len(inputs)
        inputs.append(sfx_used)
        cmd_inputs += ["-t", read_t, "-i", sfx_used]
    if accent_used:
        accent_index = len(inputs)
        inputs.append(accent_used)
        cmd_inputs += ["-t", read_t, "-i", accent_used]

    graph_kwargs = dict(
        preroll=float(preroll),
        vo_index=vo_index, bgm_index=bgm_index, sfx_index=sfx_index, accent_index=accent_index,
        vo_channels=vo_info.get("channels"), bgm_channels=bgm_info.get("channels"),
        sfx_channels=sfx_info.get("channels") if sfx_info else None,
        accent_channels=accent_info.get("channels") if accent_info else None,
    )

    pass1: Optional[Dict[str, Any]] = None
    predicted_mode: Optional[str] = None
    if spec.two_pass:
        print("[*] Pass 1: EBU R128 measurement of the mix")
        pass1 = measure_loudness_pass1(cmd_inputs, build_filtergraph(spec, T, measured=None, **graph_kwargs))
        print(f"    I={pass1['input_i']:.2f} LUFS  TP={pass1['input_tp']:.2f} dBTP  "
              f"LRA={pass1['input_lra']:.2f} LU  thresh={pass1['input_thresh']:.2f}  offset={pass1['target_offset']:.2f}")
        predicted_mode, why = predict_loudnorm_mode(pass1, spec)
        if predicted_mode != "linear":
            print(f"[!] linear mode impossible ({why}): loudnorm will run in dynamic mode for pass 2")
        graph = build_filtergraph(spec, T, measured=pass1, **graph_kwargs)
        print(f"[*] Pass 2: {predicted_mode} loudness normalisation -> WAV")
    else:
        graph = build_filtergraph(spec, T, measured=None, **graph_kwargs)
        print("[*] Single pass: dynamic loudnorm -> WAV")

    cmd = [
        FFMPEG, "-hide_banner", "-nostats", "-y", *cmd_inputs,
        "-filter_complex", graph, "-map", "[aout]",
        "-t", f"{T:.3f}",
        "-c:a", "pcm_s24le", "-ar", str(int(spec.sample_rate)), "-ac", str(int(spec.channels)),
        out_wav,
    ]
    proc = _run(cmd, what="master render")
    pass2 = parse_loudnorm_json(proc.stderr)
    if pass2 and "normalization_type" in pass2:
        print(f"    loudnorm mode={pass2['normalization_type']}  output_i={pass2.get('output_i')}  "
              f"output_tp={pass2.get('output_tp')}")
        actual_mode = str(pass2["normalization_type"]).lower()
        if predicted_mode and actual_mode != predicted_mode:
            print(f"[!] predicted loudnorm mode {predicted_mode} but ffmpeg ran {actual_mode}")

    verify = verify_loudness(out_wav, target_i=spec.target_i, target_tp=spec.target_tp)
    status = "[+]" if verify.get("within_target") else "[!]"
    print(f"{status} {out_wav}: I={verify['integrated_lufs']} LUFS  TP={verify['true_peak_dbtp']} dBTP  "
          f"LRA={verify['lra_lu']} LU  dur={verify['duration_sec']}s  "
          f"(target {spec.target_i:+.1f} LUFS / {spec.target_tp:+.1f} dBTP)")
    verify = trim_true_peak(out_wav, verify, spec)

    if strict and not verify.get("within_target"):
        raise RuntimeError(f"master outside the loudness window: {verify}")

    return {
        "out": out_wav,
        "bgm_used": bgm_used,
        "sfx_used": sfx_used,
        "accent_used": accent_used,
        "preroll": float(preroll),
        "duration": T,
        "preset": spec.to_dict(),
        "pass1": pass1,
        "pass2": pass2,
        "verify": verify,
        "filtergraph": graph,
        "inputs": inputs,
    }


# ---------------------------------------------------------------------------
# Project level (what the CLI calls)
# ---------------------------------------------------------------------------

def default_sfx_path(manifest: Manifest, project_dir: str) -> Optional[str]:
    """``sfx=auto``: video projects use the native Foley of the stitched cut."""
    if manifest.asset_type != "video":
        return None
    project_dir = os.path.abspath(project_dir)
    for rel in AUTO_SFX_CANDIDATES:
        candidate = os.path.join(project_dir, rel)
        if os.path.isfile(candidate):
            try:
                if probe_audio_stream(candidate) is not None:
                    return candidate
            except RuntimeError:
                continue
    return None


def _resolve_optional(project_dir: str, rel: str) -> Optional[str]:
    if not rel:
        return None
    path = resolve_asset_path(project_dir, rel)
    return path if path and os.path.isfile(path) else None


def _resolve_explicit(project_dir: str, value: str, flag: str) -> str:
    """An explicit ``--vo/--bgm/--sfx`` value: absolute as given; a relative path is
    tried against the project, then the repo root, then the CWD. Raises
    FileNotFoundError naming the flag, the value and every path tried."""
    value = str(value)
    if os.path.isabs(value):
        candidates = [value]
    else:
        candidates = [
            os.path.join(os.path.abspath(project_dir), value),
            os.path.join(REPO_ROOT, value),
            os.path.abspath(value),
        ]
    tried: List[str] = list(dict.fromkeys(candidates))
    for candidate in tried:
        if os.path.isfile(candidate):
            return candidate
    raise FileNotFoundError(f"{flag} {value!r} not found (tried {', '.join(tried)})")



# loudnorm falls back to dynamic mode whenever the mix peaks too hot for linear
# (offset_tp > target_tp), and dynamic mode lands the true peak only approximately --
# 2026-09-16 a long-form master came out at -0.9 dBTP against a -1.0 ceiling. A pure
# linear gain is exact for peak and moves the integrated loudness by the same amount,
# so the ducking / EQ / bus balance that was signed off stays untouched.
TRIM_MAX_DB = 3.0


def trim_true_peak(out_wav, verify, spec):
    """Pull an over-ceiling master down by exactly the overshoot, then re-verify.

    Returns the (possibly re-measured) verify dict. A no-op when the peak is already
    under ``spec.target_tp``, unmeasurable, or over by more than ``TRIM_MAX_DB`` --
    a big overshoot means something upstream is wrong and must stay visible."""
    tp = verify.get("true_peak_dbtp")
    if tp is None or not math.isfinite(float(tp)):
        return verify
    over = float(tp) - float(spec.target_tp)
    if over <= 0 and float(tp) <= -2.5:
        return verify
    if over > TRIM_MAX_DB:
        print(f"[!] true peak is {over:.2f} dB over the ceiling: too far to trim, leaving it for inspection")
        return verify

    tmp = out_wav + ".trim.wav"
    limit_amp = min(0.70, math.pow(10.0, float(spec.target_tp) / 20.0))
    vol_adj = f"volume={-over:.2f}dB," if over > 0 else ""
    af_chain = f"{vol_adj}alimiter=limit={limit_amp:.2f}:level=0:asc=1"
    print(f"[*] Peak trim: {tp:+.1f} -> {spec.target_tp:+.1f} dBTP (linear {-over if over > 0 else 0:.2f} dB + alimiter {limit_amp:.2f}, mix balance unchanged)")
    _run([FFMPEG, "-hide_banner", "-nostats", "-y", "-i", out_wav,
          "-af", af_chain,
          "-c:a", "pcm_s24le", "-ar", str(int(spec.sample_rate)), "-ac", str(int(spec.channels)),
          tmp], what="peak trim")
    os.replace(tmp, out_wav)

    verify = verify_loudness(out_wav, target_i=spec.target_i, target_tp=spec.target_tp)
    status = "[+]" if verify.get("within_target") else "[!]"
    print(f"{status} {out_wav}: I={verify['integrated_lufs']} LUFS  TP={verify['true_peak_dbtp']} dBTP  "
          f"LRA={verify['lra_lu']} LU  dur={verify['duration_sec']}s  (after peak trim)")
    return verify

def master_project(
    project_dir: str,
    *,
    vo: Optional[str] = None,
    bgm: Optional[str] = None,
    sfx: Optional[str] = "auto",
    accents: Optional[str] = "auto",
    preset: Optional[str] = None,
    duration: Optional[float] = None,
    out: Optional[str] = None,
    strict: bool = False,
    bgm_delay: Optional[float] = None,
    bgm_fade_in: Optional[float] = None,
    bgm_gain: Optional[float] = None,
) -> Dict[str, Any]:
    """Resolve defaults from the project's manifest and run ``master_audio``.

    vo      default manifest.audio["voiceover"]
    bgm     default manifest.audio["bgm"], else the repo default BGM
    sfx     "auto" (video: out/final_stitched.mp4 native Foley), "none", or a path
    accents "auto" (default: studio.sfx_engine plans out/sfx_events.json, or reuses it when
            locked, and renders out/sfx_accents.wav from the sounds registered in
            assets/sfx/sources.json), "none", a sfx_events.json to render, or a WAV
    preset  default by asset_type (video -> short, image -> long)
    duration default manifest.total_duration(), else the voiceover length
    out     default <project>/out/master_audio.wav
    """
    project_dir = os.path.abspath(project_dir)
    manifest = load_manifest(project_dir)
    audio = manifest.audio or {}

    # Voiceover: explicit flag (project / repo / CWD relative) or the manifest entry.
    if vo:
        vo_path = _resolve_explicit(project_dir, vo, "--vo")
    else:
        vo_rel = str(audio.get("voiceover") or "")
        if not vo_rel:
            raise FileNotFoundError("manifest.audio.voiceover is not set; pass --vo")
        vo_path = _resolve_optional(project_dir, vo_rel)
        if not vo_path:
            raise FileNotFoundError(
                f"voiceover not found (manifest.audio.voiceover={vo_rel!r}, "
                f"tried {resolve_asset_path(project_dir, vo_rel)}); pass --vo")

    # BGM: explicit flag > manifest entry > repo default. A manifest entry whose
    # file is missing is a broken manifest, not an unset one: warn (raise if strict).
    if bgm:
        bgm_path = _resolve_explicit(project_dir, bgm, "--bgm")
    else:
        bgm_rel = str(audio.get("bgm") or "")
        if bgm_rel:
            bgm_path = _resolve_optional(project_dir, bgm_rel)
            if not bgm_path:
                msg = (f"manifest.audio.bgm={bgm_rel!r} not found "
                       f"(tried {resolve_asset_path(project_dir, bgm_rel)})")
                if strict:
                    raise FileNotFoundError(msg + "; fix the manifest or pass --bgm (strict)")
                bgm_path = default_bgm_path()
                print(f"[!] {msg}, falling back to repo default {bgm_path}")
        else:
            bgm_path = default_bgm_path()
            print(f"[*] No project BGM configured, using repo default {bgm_path}")

    preset_name = preset or preset_for_manifest(manifest)
    spec = get_preset(preset_name)

    # Per-project loudness targets override the preset. The manifest already
    # declares these keys (audio.target_lufs / audio.true_peak_dbtp); ignoring
    # them made a project unable to request extra AAC headroom after a QC
    # true-peak overshoot.
    manifest_target_i = audio.get("target_lufs")
    if manifest_target_i is not None:
        spec = replace(spec, target_i=float(manifest_target_i))
        print(f"[*] Integrated target from manifest: {spec.target_i:.2f} LUFS")
    manifest_target_tp = audio.get("true_peak_dbtp")
    if manifest_target_tp is not None:
        spec = replace(spec, target_tp=float(manifest_target_tp))
        print(f"[*] True-peak target from manifest: {spec.target_tp:.2f} dBTP")

    try:
        from studio.bgm import get_tuning_for_bgm
        bgm_tuning = get_tuning_for_bgm(bgm_path, preset_name)
        if bgm_tuning:
            spec = replace(spec, **{k: v for k, v in bgm_tuning.items() if hasattr(spec, k)})
            print(f"[*] BGM acoustic auto-calibration applied ({os.path.basename(bgm_path)}): "
                  f"bgm_gain={spec.bgm_gain:.2f}, notch_gain_db={spec.notch_gain_db:.1f}dB, highpass_hz={spec.highpass_hz:.0f}Hz")
    except Exception as exc:
        print(f"[!] Warning: BGM auto-tuning lookup error: {exc}")

    manifest_bgm_gain = audio.get("bgm_gain")
    if bgm_gain is not None:
        spec = replace(spec, bgm_gain=float(bgm_gain))
        print(f"[*] BGM gain override: {spec.bgm_gain:.2f}")
    elif manifest_bgm_gain is not None:
        spec = replace(spec, bgm_gain=float(manifest_bgm_gain))
        print(f"[*] BGM gain from manifest: {spec.bgm_gain:.2f}")

    manifest_bgm_delay = audio.get("bgm_delay_sec")
    if bgm_delay is not None:
        spec = replace(spec, bgm_delay_sec=float(bgm_delay))
        print(f"[*] BGM delay set: {spec.bgm_delay_sec:.2f}s")
    elif manifest_bgm_delay is not None:
        spec = replace(spec, bgm_delay_sec=float(manifest_bgm_delay))
        print(f"[*] BGM delay from manifest: {spec.bgm_delay_sec:.2f}s")

    manifest_bgm_fade_in = audio.get("bgm_fade_in_sec")
    if bgm_fade_in is not None:
        spec = replace(spec, bgm_fade_in_sec=float(bgm_fade_in))
    elif manifest_bgm_fade_in is not None:
        spec = replace(spec, bgm_fade_in_sec=float(manifest_bgm_fade_in))

    sfx_path: Optional[str]
    if sfx is None or str(sfx).lower() == "none":
        sfx_path = None
    elif str(sfx).lower() == "auto":
        sfx_path = default_sfx_path(manifest, project_dir)
        if manifest.asset_type == "video" and not sfx_path and spec.sfx_gain > 0:
            print(f"[!] sfx=auto found no {', '.join(AUTO_SFX_CANDIDATES)} with audio; mastering without Foley")
    else:
        sfx_path = _resolve_explicit(project_dir, str(sfx), "--sfx")

    head = preroll_sec(manifest)
    total = float(duration) if duration else manifest.total_duration() + head
    if head > 0 and not duration:
        print(f"[*] preroll {head:.2f}s: the narration starts after it, BGM and the opening accent at 0")
    if total <= 0:
        total = probe_duration(vo_path)
        print(f"[!] manifest has no timeline, using voiceover length {total:.2f}s")

    accent_path: Optional[str] = None
    accent_plan: Optional[Dict[str, Any]] = None
    accents_value = "none" if accents is None else str(accents)
    if accents_value.lower() == "none":
        pass
    elif accents_value.lower().endswith(".wav"):
        accent_path = _resolve_explicit(project_dir, accents_value, "--accents")
    else:
        from studio.sfx_engine import build_project_accents, format_plan  # decodes Whisper words, import late
        events_path = None if accents_value.lower() == "auto" else _resolve_explicit(project_dir, accents_value, "--accents")
        try:
            accent_plan = build_project_accents(project_dir, events_path=events_path)
        except FileNotFoundError as exc:
            if events_path or strict:
                raise
            print(f"[!] accents=auto skipped: {exc}")
        else:
            print(format_plan(accent_plan))
            accent_path = accent_plan.get("wav")

    out_wav = os.path.abspath(out) if out else os.path.join(project_dir, DEFAULT_MASTER_WAV)
    print(f"[*] Project {manifest.project_slug}: preset={preset_name} asset_type={manifest.asset_type} "
          f"duration={total:.2f}s -> {out_wav}")
    result = master_audio(vo_path, bgm_path, out_wav, total, sfx_path=sfx_path, accent_path=accent_path,
                          preroll=head, spec=spec, strict=strict)
    result["accent_plan"] = accent_plan
    result["preset_name"] = preset_name
    result["project_dir"] = project_dir
    return result


__all__ = [
    "MasterSpec", "PRESETS", "DEFAULT_MASTER_WAV", "BGM_LOOP_FILENAME", "BGM_LOOP_SIDECAR_FILENAME",
    "AUTO_SFX_CANDIDATES",
    "get_preset", "preset_for_manifest",
    "probe_audio_stream", "probe_duration",
    "prepare_bgm", "build_filtergraph", "parse_loudnorm_json", "measure_loudness_pass1",
    "predict_loudnorm_mode", "verify_loudness", "master_audio",
    "default_sfx_path", "master_project",
]
