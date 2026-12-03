#!/usr/bin/env python3
"""Synthesize Chinese dubbing cues via IndexTTS2 ($INDEXTTS2_URL), trim silence, time-fit, and normalize to -16 LUFS."""

from __future__ import annotations

import argparse
import json
import math
import re
import subprocess
import os
import urllib.request
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
TIMELINE_JSON = BASE_DIR / "dubbing_timeline_zh.json"
WORK_DIR = BASE_DIR / "work"
RAW_DIR = WORK_DIR / "tts_raw"
FITTED_DIR = WORK_DIR / "tts_fitted"
MANIFEST_JSON = WORK_DIR / "tts_manifest.json"

TTS_URL = os.environ.get("INDEXTTS2_URL", "http://localhost:7861/v1/audio/speech")
WHOLE_CUE_IDS = {"L01", "L02", "L09", "L14", "L16", "L17", "L19", "L20", "L21"}


def run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, check=True)


def probe_duration(path: Path) -> float:
    out = run([
        "/opt/homebrew/bin/ffprobe", "-v", "error",
        "-show_entries", "format=duration", "-of", "csv=p=0", str(path),
    ]).stdout.strip()
    return float(out)


def build_synthesis_items(timeline: dict) -> list[dict]:
    items: list[dict] = []
    for cue in timeline["cues"]:
        cid = cue["id"]
        voice_stem = Path(cue["voice_ref"]).stem
        if cid in WHOLE_CUE_IDS:
            items.append({
                "part_id": cid,
                "cue_id": cid,
                "segment": cue["segment"],
                "speaker_zh": cue["speaker_zh"],
                "voice": voice_stem,
                "text": cue["zh_text"],
                "start_s": float(cue["start_s"]),
                "end_s": float(cue["end_s"]),
            })
        elif cid == "L18":
            items.append({
                "part_id": "L18_p1",
                "cue_id": cid,
                "segment": cue["segment"],
                "speaker_zh": cue["speaker_zh"],
                "voice": voice_stem,
                "text": "一台iPod，一部手机，一台互联网通讯器。",
                "start_s": 95.933,
                "end_s": 100.433,
            })
            items.append({
                "part_id": "L18_p2",
                "cue_id": cid,
                "segment": cue["segment"],
                "speaker_zh": cue["speaker_zh"],
                "voice": voice_stem,
                "text": "今天，苹果将重新发明手机。",
                "start_s": 100.733,
                "end_s": 104.400,
            })
        else:
            for idx, sp in enumerate(cue["sub_parts"], 1):
                txt = sp["text"]
                if cid == "L15" and idx == 1:
                    txt = "停！"
                elif cid == "L22" and idx == 1:
                    txt = "二零一一年十月五日，乔布斯辞世，享年五十六岁。"
                items.append({
                    "part_id": f"{cid}_p{idx}",
                    "cue_id": cid,
                    "segment": cue["segment"],
                    "speaker_zh": cue["speaker_zh"],
                    "voice": voice_stem,
                    "text": txt,
                    "start_s": float(sp["start_s"]),
                    "end_s": float(sp["end_s"]),
                })

    act7_start = float(timeline["archival_act7"]["start_s"])
    for idx, it in enumerate(items):
        slot_dur = it["end_s"] - it["start_s"]
        next_start = items[idx + 1]["start_s"] if idx + 1 < len(items) else act7_start
        max_end = min(it["end_s"] + 0.25, next_start - 0.10)
        if it["cue_id"] == "L24" and idx == len(items) - 1:
            max_end = min(max_end, 152.35)
        allowed_dur = max(0.35, max_end - it["start_s"])
        it["slot_dur"] = round(slot_dur, 3)
        it["allowed_dur"] = round(allowed_dur, 3)
    return items


def synthesize_tts(text: str, voice: str, out_wav: Path) -> None:
    payload = json.dumps({
        "model": "indextts2",
        "input": text,
        "voice": voice,
    }, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        TTS_URL,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=180) as resp:
        if resp.status != 200:
            raise RuntimeError(f"HTTP {resp.status} for {voice}: {text}")
        audio_bytes = resp.read()
    out_wav.write_bytes(audio_bytes)


def find_trim_bounds(wav_path: Path, threshold_db: float = -40.0, pad_s: float = 0.020) -> tuple[float, float]:
    """Detect active speech bounds at threshold_db below peak RMS using 10ms frames."""
    import wave, struct

    with wave.open(str(wav_path), "rb") as w:
        sr = w.getframerate()
        nch = w.getnchannels()
        raw = w.readframes(w.getnframes())
    samples = struct.unpack(f"<{len(raw) // 2}h", raw)
    if nch > 1:
        mono = [sum(samples[i : i + nch]) / (nch * 32768.0) for i in range(0, len(samples), nch)]
    else:
        mono = [s / 32768.0 for s in samples]

    total_dur = len(mono) / float(sr)
    win = max(1, int(0.010 * sr))
    rms_list: list[float] = []
    for i in range(0, len(mono), win):
        chunk = mono[i : i + win]
        rms_list.append(math.sqrt(sum(s * s for s in chunk) / max(1, len(chunk))) + 1e-12)
    peak_rms = max(rms_list) if rms_list else 1.0
    thr = peak_rms * (10.0 ** (threshold_db / 20.0))
    active = [idx for idx, r in enumerate(rms_list) if r >= thr]
    if not active:
        return 0.0, total_dur
    t0 = max(0.0, (active[0] * win) / float(sr) - pad_s)
    t1 = min(total_dur, ((active[-1] + 1) * win) / float(sr) + pad_s)
    if t1 <= t0 + 0.05:
        return 0.0, total_dur
    return t0, t1


def fit_and_normalize(raw_wav: Path, out_wav: Path, allowed_dur: float) -> tuple[float, float, float]:
    t0, t1 = find_trim_bounds(raw_wav, threshold_db=-40.0, pad_s=0.020)
    trimmed_dur = t1 - t0
    tempo = 1.0
    if trimmed_dur > allowed_dur:
        tempo = min(1.28, trimmed_dur / allowed_dur)

    est_dur = trimmed_dur / tempo
    fade_out_st = max(0.0, est_dur - 0.010)
    af_parts = ["highpass=f=80"]
    if tempo > 1.001:
        af_parts.append(f"atempo={tempo:.4f}")
    af_parts.append(f"afade=t=in:st=0:d=0.010,afade=t=out:st={fade_out_st:.3f}:d=0.010")
    af_pre = ",".join(af_parts)

    tmp_wav = out_wav.with_suffix(".pre.wav")
    run([
        "/opt/homebrew/bin/ffmpeg", "-y",
        "-ss", f"{t0:.4f}", "-to", f"{t1:.4f}", "-i", str(raw_wav),
        "-af", af_pre, "-ac", "1", "-ar", "48000", "-c:a", "pcm_s16le", str(tmp_wav),
    ])

    ebur = subprocess.run(
        ["/opt/homebrew/bin/ffmpeg", "-i", str(tmp_wav), "-af", "ebur128", "-f", "null", "-"],
        capture_output=True, text=True, check=True,
    )
    summary = ebur.stderr.split("Summary:")[-1]
    cur_i = float(re.search(r"I:\s*([-\d.]+)\s*LUFS", summary).group(1))
    delta = -16.0 - cur_i

    fitted_dur = probe_duration(tmp_wav)
    fo_st = max(0.0, fitted_dur - 0.010)
    run([
        "/opt/homebrew/bin/ffmpeg", "-y", "-i", str(tmp_wav),
        "-af", f"volume={delta:.3f}dB,alimiter=limit=-1.5dB:attack=5:release=50,afade=t=in:st=0:d=0.010,afade=t=out:st={fo_st:.3f}:d=0.010",
        "-ac", "1", "-ar", "48000", "-c:a", "pcm_s16le", str(out_wav),
    ])
    tmp_wav.unlink(missing_ok=True)
    final_dur = probe_duration(out_wav)
    return round(trimmed_dur, 3), round(final_dur, 3), round(tempo, 3)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--force", action="store_true", help="Re-synthesize all parts even if raw exists")
    parser.add_argument("--only", nargs="*", help="Only re-synthesize specific part_ids")
    args = parser.parse_args()

    RAW_DIR.mkdir(parents=True, exist_ok=True)
    FITTED_DIR.mkdir(parents=True, exist_ok=True)

    timeline = json.loads(TIMELINE_JSON.read_text(encoding="utf-8"))
    items = build_synthesis_items(timeline)
    only_set = set(args.only) if args.only else None

    print(f"{'Part':<10} {'Voice':<22} {'RawTrim':>8} {'Slot':>6} {'Allow':>6} {'Tempo':>6} {'Fitted':>7}  Text")
    print("-" * 105)
    for it in items:
        pid = it["part_id"]
        raw_wav = RAW_DIR / f"{pid}.wav"
        fitted_wav = FITTED_DIR / f"{pid}.wav"
        should_synth = args.force or (only_set is not None and pid in only_set) or (not raw_wav.exists())
        if should_synth:
            synthesize_tts(it["text"], it["voice"], raw_wav)
        if should_synth or not fitted_wav.exists():
            raw_dur, fit_dur, tempo = fit_and_normalize(raw_wav, fitted_wav, it["allowed_dur"])
        else:
            t0, t1 = find_trim_bounds(raw_wav)
            raw_dur = round(t1 - t0, 3)
            fit_dur = round(probe_duration(fitted_wav), 3)
            tempo = round(raw_dur / fit_dur, 3) if fit_dur > 0 else 1.0

        it["raw_wav"] = str(raw_wav)
        it["fitted_wav"] = str(fitted_wav)
        it["raw_trimmed_dur"] = raw_dur
        it["fitted_dur"] = fit_dur
        it["tempo"] = tempo
        print(f"{pid:<10} {it['voice']:<22} {raw_dur:8.3f} {it['slot_dur']:6.3f} {it['allowed_dur']:6.3f} {tempo:6.3f} {fit_dur:7.3f}  {it['text']}")

    MANIFEST_JSON.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nSaved manifest: {MANIFEST_JSON} ({len(items)} parts)")


if __name__ == "__main__":
    main()
