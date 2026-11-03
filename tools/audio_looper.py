#!/usr/bin/env python3
"""
audio_looper.py
Industrial-Grade Seamless BGM Loop & Equal-Power Crossfade Engine:
- Solves audio discontinuity and abrupt musical cuts at BGM loop seams.
- Prevents multi-track collision ("2首BGM同时播放") through mathematical crossfading.
- Uses quarter-sine equal-power crossfade curves (c1=qsin:c2=qsin):
  cos^2(pi/2 * t/D) + sin^2(pi/2 * t/D) == 1.0 (constant acoustic power, zero dip/spike).
- Provides both Python API and CLI interface.
"""

import os
import sys
import math
import argparse
import subprocess
from pathlib import Path

def get_audio_duration(file_path: str) -> float:
    """Probes the exact duration of an audio file in seconds via ffprobe."""
    cmd = [
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        file_path
    ]
    try:
        res = subprocess.check_output(cmd, text=True).strip()
        return float(res)
    except Exception as e:
        raise RuntimeError(f"Failed to probe audio duration for {file_path}: {e}")

def prepare_seamless_bgm_track(
    bgm_path: str,
    target_duration: float,
    crossfade_duration: float = 6.0,
    output_path: str = None
) -> str:
    """
    Creates a seamlessly looped BGM track where every loop boundary has an
    equal-power crossfade (c1=qsin:c2=qsin) overlap.

    Guarantees:
    - Outgoing BGM fades out smoothly
    - Incoming BGM fades in smoothly
    - Strict acoustic power conservation (no volume dip, no volume spike)
    - Zero simultaneous double-BGM clashing
    - Smooth continuity across extended playback

    Returns the absolute path to the generated or existing audio file.
    """
    bgm_path = os.path.abspath(bgm_path)
    if not os.path.isfile(bgm_path):
        raise FileNotFoundError(f"BGM file not found: {bgm_path}")

    bgm_duration = get_audio_duration(bgm_path)

    # If target duration fits within single playback, no loop needed
    if target_duration <= bgm_duration:
        return bgm_path

    if not output_path:
        base_dir = os.path.dirname(bgm_path)
        output_path = os.path.join(base_dir, "bgm_seamless_loop.wav")
    output_path = os.path.abspath(output_path)

    effective_per_loop = bgm_duration - crossfade_duration
    if effective_per_loop <= 0:
        raise ValueError(
            f"Crossfade duration ({crossfade_duration}s) must be shorter than BGM length ({bgm_duration:.2f}s)"
        )

    needed_loops = max(2, int(math.ceil((target_duration + crossfade_duration) / effective_per_loop)))

    inputs = []
    for _ in range(needed_loops):
        inputs.extend(["-i", bgm_path])

    filter_parts = []
    last_pad = "[0:a]"
    for i in range(1, needed_loops):
        next_pad = f"[bgm_{i}]" if i < needed_loops - 1 else "[bgm_out]"
        filter_parts.append(
            f"{last_pad}[{i}:a]acrossfade=d={crossfade_duration:.1f}:c1=qsin:c2=qsin{next_pad}"
        )
        last_pad = next_pad

    filter_str = ";".join(filter_parts)
    cmd_render = [
        "ffmpeg", "-y",
        *inputs,
        "-filter_complex", filter_str,
        "-map", "[bgm_out]",
        "-t", f"{target_duration + 5.0:.2f}",
        "-c:a", "pcm_s16le", "-ar", "48000",
        output_path
    ]

    subprocess.run(
        cmd_render,
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL
    )
    return output_path

def main():
    parser = argparse.ArgumentParser(description="Seamless BGM Looper with Equal-Power Crossfade")
    parser.add_argument("--bgm", required=True, help="Path to input BGM audio file")
    parser.add_argument("--duration", type=float, required=True, help="Target total video duration in seconds")
    parser.add_argument("--crossfade", type=float, default=6.0, help="Crossfade overlap duration in seconds (default: 6.0)")
    parser.add_argument("--out", default=None, help="Output audio file path (default: bgm_seamless_loop.wav)")
    args = parser.parse_args()

    out = prepare_seamless_bgm_track(
        bgm_path=args.bgm,
        target_duration=args.duration,
        crossfade_duration=args.crossfade,
        output_path=args.out
    )
    dur = get_audio_duration(out)
    print(f"[✓] Seamless BGM ready: {out}")
    print(f"    Target: {args.duration:.2f}s | Result: {dur:.2f}s | Crossfade: {args.crossfade:.1f}s")

if __name__ == "__main__":
    main()
