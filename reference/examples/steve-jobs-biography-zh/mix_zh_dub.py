#!/usr/bin/env python3
"""Assemble 48kHz Chinese VO track, ducked BGM/SFX bed, and untouched ACT7 archival finale into -14 LUFS master."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

import numpy as np
import soundfile as sf

BASE_DIR = Path(__file__).resolve().parent
EN_MP4 = Path(os.environ.get("EN_MASTER_MP4", str(BASE_DIR.parent / "steve-jobs-biography-en/steve_jobs_biography_en_1080p_youtube.mp4")))
WORK_DIR = BASE_DIR / "work"
MANIFEST_JSON = WORK_DIR / "tts_manifest.json"
ORIG_WAV = WORK_DIR / "orig_full_48k.wav"
BED_WAV = WORK_DIR / "bed_no_vocals_0_153.wav"

VO_FULL_WAV = WORK_DIR / "vo_zh_full_48k.wav"
OUT_MP4 = BASE_DIR / "steve_jobs_biography_zh_dub_demo.mp4"
OUT_MP3 = BASE_DIR / "steve_jobs_biography_zh_dub_audio.mp3"

SR = 48000
ACT7_START = 152.20
XFADE_DUR = 0.20


def run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, check=True)


def probe_duration(path: Path) -> float:
    out = run([
        "/opt/homebrew/bin/ffprobe", "-v", "error",
        "-show_entries", "format=duration", "-of", "csv=p=0", str(path),
    ]).stdout.strip()
    return float(out)


def measure_lufs(path: Path) -> float:
    p = run(["/opt/homebrew/bin/ffmpeg", "-i", str(path), "-af", "ebur128", "-f", "null", "-"])
    summary = p.stderr.split("Summary:")[-1]
    return float(re.search(r"I:\s*([-\d.]+)\s*LUFS", summary).group(1))


def build_vo_track(total_dur: float) -> None:
    manifest = json.loads(MANIFEST_JSON.read_text(encoding="utf-8"))
    n_samples = int(round(total_dur * SR))
    vo_buf = np.zeros((n_samples, 2), dtype=np.float32)

    prev_end_s = 0.0
    min_gap_s = 0.08
    for it in manifest:
        wav, sr = sf.read(it["fitted_wav"], dtype="float32")
        if sr != SR:
            raise ValueError(f"Expected {SR}Hz for {it['fitted_wav']}, got {sr}")
        if wav.ndim == 1:
            stereo = np.stack([wav, wav], axis=-1)
        else:
            stereo = wav[:, :2]

        place_s = max(float(it["start_s"]), prev_end_s + min_gap_s if prev_end_s > 0 else float(it["start_s"]))
        if place_s != float(it["start_s"]):
            print(f"[VO PLACE] Shifted {it['part_id']} start {it['start_s']:.3f}s -> {place_s:.3f}s (avoid overlap)")

        start_idx = int(round(place_s * SR))
        max_len = min(len(stereo), int(round(ACT7_START * SR)) - start_idx)
        if max_len <= 0:
            raise RuntimeError(f"Cannot place {it['part_id']} past ACT7_START={ACT7_START}")
        vo_buf[start_idx : start_idx + max_len] += stereo[:max_len]
        prev_end_s = place_s + (max_len / float(SR))

    peak = float(np.max(np.abs(vo_buf)))
    if peak > 0.98:
        vo_buf *= 0.98 / peak
    sf.write(str(VO_FULL_WAV), vo_buf, SR, subtype="PCM_16")
    print(f"Built {VO_FULL_WAV.name}: {total_dur:.3f}s, last VO end={prev_end_s:.3f}s")


def main() -> None:
    total_dur = probe_duration(EN_MP4)
    build_vo_track(total_dur)

    vo_seg = WORK_DIR / "_vo_0_153.wav"
    bed_seg = WORK_DIR / "_bed_0_153.wav"
    mix_pre = WORK_DIR / "_mix_0_153_pre.wav"
    mix_norm = WORK_DIR / "_mix_0_153_norm.wav"
    act7_orig = WORK_DIR / "_act7_orig.wav"
    final_wav = WORK_DIR / "final_dub_master_48k.wav"

    seg_len = ACT7_START + XFADE_DUR
    run([
        "/opt/homebrew/bin/ffmpeg", "-y", "-i", str(VO_FULL_WAV),
        "-af", f"atrim=0:{seg_len:.3f},asetpts=PTS-STARTPTS",
        "-ar", "48000", "-ac", "2", "-c:a", "pcm_s16le", str(vo_seg),
    ])
    run([
        "/opt/homebrew/bin/ffmpeg", "-y", "-i", str(BED_WAV),
        "-af", f"aresample=48000,atrim=0:{seg_len:.3f},asetpts=PTS-STARTPTS,apad=whole_dur={seg_len:.3f},atrim=0:{seg_len:.3f}",
        "-ar", "48000", "-ac", "2", "-c:a", "pcm_s16le", str(bed_seg),
    ])

    fc = (
        "[0:a]highpass=f=80,asplit=2[vo_main][vo_sc];"
        "[1:a]highpass=f=80,equalizer=f=2500:t=q:w=1.2:g=-2.5[bgm_eq];"
        "[bgm_eq][vo_sc]sidechaincompress=threshold=0.035:ratio=2.8:attack=80:release=320:makeup=1[bgm_duck];"
        "[vo_main][bgm_duck]amix=inputs=2:duration=first:weights=1 0.92:normalize=0[a_mix]"
    )
    run([
        "/opt/homebrew/bin/ffmpeg", "-y", "-i", str(vo_seg), "-i", str(bed_seg),
        "-filter_complex", fc, "-map", "[a_mix]",
        "-ar", "48000", "-ac", "2", "-c:a", "pcm_s24le", str(mix_pre),
    ])

    run([
        "/opt/homebrew/bin/ffmpeg", "-y", "-i", str(ORIG_WAV),
        "-af", f"atrim={ACT7_START:.3f}:{total_dur:.3f},asetpts=PTS-STARTPTS",
        "-ar", "48000", "-ac", "2", "-c:a", "pcm_s24le", str(act7_orig),
    ])

    act7_lufs = measure_lufs(act7_orig)
    pre_lufs = measure_lufs(mix_pre)
    target_seg_lufs = -14.0
    delta_db = target_seg_lufs - pre_lufs
    print(f"Loudness: act7={act7_lufs:.2f} LUFS, pre_mix={pre_lufs:.2f} LUFS -> gain {delta_db:+.2f} dB")

    run([
        "/opt/homebrew/bin/ffmpeg", "-y", "-i", str(mix_pre),
        "-af", f"volume={delta_db:.3f}dB,alimiter=limit=-1.5dB:attack=5:release=50",
        "-ar", "48000", "-ac", "2", "-c:a", "pcm_s24le", str(mix_norm),
    ])

    run([
        "/opt/homebrew/bin/ffmpeg", "-y", "-i", str(mix_norm), "-i", str(act7_orig),
        "-filter_complex",
        f"[0:a][1:a]acrossfade=d={XFADE_DUR:.2f}:c1=qsin:c2=qsin,apad=whole_dur={total_dur:.3f},atrim=0:{total_dur:.3f}[a_out]",
        "-map", "[a_out]", "-ar", "48000", "-ac", "2", "-c:a", "pcm_s24le", str(final_wav),
    ])

    run([
        "/opt/homebrew/bin/ffmpeg", "-y", "-i", str(EN_MP4), "-i", str(final_wav),
        "-map", "0:v", "-map", "1:a",
        "-c:v", "copy", "-c:a", "aac", "-b:a", "256k", "-ar", "48000", "-ac", "2",
        "-movflags", "+faststart", str(OUT_MP4),
    ])
    run([
        "/opt/homebrew/bin/ffmpeg", "-y", "-i", str(final_wav),
        "-c:a", "libmp3lame", "-q:a", "2", str(OUT_MP3),
    ])

    for tmp in (vo_seg, bed_seg, mix_pre, mix_norm, act7_orig):
        tmp.unlink(missing_ok=True)

    print(f"Done! Video: {OUT_MP4} | Audio: {OUT_MP3} | Master LUFS: {measure_lufs(OUT_MP4):.2f}")


if __name__ == "__main__":
    main()
