#!/usr/bin/env python3
"""Run OpenAI Whisper with word timestamps on the remote GPU box.

Supports two modes:
1. Per-clip project alignment (preferred whenever `manifest.json` + `out/tts_en/clipNN_raw.wav`
   exist for the target project):
   Uploads all dry `clipNN_raw.wav` files in one batch, loads Whisper once on the remote GPU,
   transcribes each clip individually with `initial_prompt=<clean vo_en>`, and outputs
   `grouped` per-clip word timings (`[{"clip_id": cid, "offset": ..., "words": [...]}]`).
   This eliminates cross-clip silence drift and prevents Whisper from stretching word onsets
   across the 0.4s shot lead-in or 1.2s tail padding.
2. Single-file transcription fallback (when pointed at a standalone WAV/MP3 without per-clip
   TTS files).
"""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

SSH_HOST = os.environ.get("WHISPER_HOST") or os.environ.get("VS_GPU_HOST", "user@gpu-host.example")
SSH_KEY = os.path.expanduser(os.environ.get("WHISPER_KEY") or os.environ.get("VS_GPU_SSH_KEY", "~/.ssh/id_ed25519"))
REMOTE_PYTHON = os.environ.get("WHISPER_PYTHON", "python3")


def _strip_tts_tags(text: str) -> str:
    t = re.sub(r"<[a-zA-Z][^>]*>", " ", str(text or ""))
    t = re.sub(r"\|[^|]+\|", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def _detect_project_dir(target: Path) -> Path | None:
    """If `target` is a project directory or a file inside one with `manifest.json` and
    `out/tts_en/clip*_raw.wav`, return the project root directory."""
    candidates = []
    if target.is_dir():
        candidates.append(target)
    else:
        candidates.extend([target.parent, target.parent.parent])
    for cand in candidates:
        manifest_file = cand / "manifest.json"
        tts_dir = cand / "out" / "tts_en"
        if manifest_file.is_file() and tts_dir.is_dir():
            if list(tts_dir.glob("clip*_raw.wav")):
                return cand
    return None


def transcribe_per_clip(project_dir: Path, output_path: Path, model_name: str = "medium", language: str = "en") -> None:
    manifest_path = project_dir / "manifest.json"
    with open(manifest_path, "r", encoding="utf-8") as f:
        manifest = json.load(f)

    clips = manifest.get("clips") or []
    is_image = manifest.get("asset_type") == "image" or any(c.get("asset_type") == "image" for c in clips)
    audio_cfg = manifest.get("audio") or {}
    default_lead = 0.0 if is_image else float(audio_cfg.get("tts_lead_sec", 0.4))

    tts_dir = project_dir / "out" / "tts_en"
    clip_jobs = []
    cum_start = 0.0
    for c in clips:
        cid = int(c.get("id") or c.get("clip"))
        dur = float(c.get("duration_sec") or c.get("duration") or 0.0)
        start_sec = float(c["start_sec"]) if c.get("start_sec") is not None else cum_start
        cum_start = start_sec + dur
        raw_wav = tts_dir / f"clip{cid:02d}_raw.wav"
        if not raw_wav.is_file():
            raise FileNotFoundError(f"Missing per-clip dry WAV: {raw_wav}")
        prompt_text = _strip_tts_tags(c.get("vo_en") or c.get("spoken_en") or "")
        clip_jobs.append({
            "clip_id": cid,
            "wav_name": raw_wav.name,
            "local_path": str(raw_wav),
            "shot_start_sec": round(start_sec, 3),
            "lead_sec": round(default_lead, 3),
            "offset": round(start_sec + default_lead, 3),
            "prompt": prompt_text,
        })

    h = hashlib.sha256(f"{project_dir.name}_{len(clip_jobs)}".encode()).hexdigest()[:12]
    remote_dir = f"/tmp/whisper_clips_{h}"
    remote_out = f"{remote_dir}/whisper_words.json"
    jobs_json_path = project_dir / "out" / "tts_en" / "_whisper_jobs.json"
    with open(jobs_json_path, "w", encoding="utf-8") as f:
        json.dump(clip_jobs, f, ensure_ascii=False, indent=2)

    print(f"[*] Uploading {len(clip_jobs)} dry TTS clips from {project_dir.name} to {SSH_HOST}:{remote_dir}...")
    subprocess.run(["ssh", "-i", SSH_KEY, SSH_HOST, f"mkdir -p {remote_dir}"], check=True)
    scp_files = [str(jobs_json_path)] + [j["local_path"] for j in clip_jobs]
    subprocess.run(["scp", "-q", "-i", SSH_KEY, *scp_files, f"{SSH_HOST}:{remote_dir}/"], check=True)
    try:
        jobs_json_path.unlink()
    except OSError:
        pass

    remote_code = f"""
import os, json, whisper, torch
os.environ["PATH"] = "/opt/homebrew/bin:" + os.environ.get("PATH", "")
device = "cuda" if torch.cuda.is_available() else "cpu"
print(f"[*] Loading Whisper model: {model_name} on {{device}}...")
try:
    model = whisper.load_model("{model_name}", device=device)
except Exception as e:
    print(f"[!] CUDA load failed ({{e}}); falling back to CPU...")
    device = "cpu"
    model = whisper.load_model("{model_name}", device=device)

with open("{remote_dir}/_whisper_jobs.json", "r", encoding="utf-8") as f:
    jobs = json.load(f)

grouped = []
for job in jobs:
    cid = job["clip_id"]
    wav_path = os.path.join("{remote_dir}", job["wav_name"])
    offset = float(job["offset"])
    prompt = job.get("prompt") or None
    res = model.transcribe(wav_path, language="{language}", word_timestamps=True)
    raw_words = [w for seg in res.get("segments", []) for w in (seg.get("words") or [])]
    words_out = []
    for w in raw_words:
        tok = str(w.get("word", "")).strip()
        if not tok:
            continue
        ls = round(float(w["start"]), 3)
        le = round(float(w["end"]), 3)
        words_out.append({{
            "word": tok,
            "local_start": ls,
            "local_end": le,
            "start": round(offset + ls, 3),
            "end": round(offset + le, 3),
        }})
    grouped.append({{
        "clip_id": cid,
        "offset": round(float(job["shot_start_sec"]), 3),
        "tts_lead_sec": round(float(job["lead_sec"]), 3),
        "words": words_out,
    }})
    print(f"  [Clip {{cid:02d}}] aligned {{len(words_out)}} words (offset={{offset:.2f}}s)")

with open("{remote_out}", "w", encoding="utf-8") as f:
    json.dump(grouped, f, ensure_ascii=False, indent=2)
print("[+] Per-clip Whisper alignment completed successfully.")
"""
    print("[*] Running per-clip Whisper alignment on remote host...")
    subprocess.run(["ssh", "-i", SSH_KEY, SSH_HOST, REMOTE_PYTHON, "-"], input=remote_code, text=True, check=True)

    output_path = output_path.resolve()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["scp", "-q", "-i", SSH_KEY, f"{SSH_HOST}:{remote_out}", str(output_path)], check=True)
    subprocess.run(["ssh", "-i", SSH_KEY, SSH_HOST, f"rm -rf {remote_dir}"], check=True)
    print(f"[+] Saved per-clip grouped Whisper timings to {output_path}")


def transcribe(audio_path: Path, output_path: Path, model_name: str = "medium", language: str = "en", force_flat: bool = False) -> None:
    audio_path = audio_path.resolve()
    output_path = output_path.resolve()

    if not force_flat:
        proj_dir = _detect_project_dir(audio_path)
        if proj_dir is not None:
            transcribe_per_clip(proj_dir, output_path, model_name=model_name, language=language)
            return

    if not audio_path.is_file():
        raise FileNotFoundError(f"Audio file not found: {audio_path}")

    h = hashlib.sha256(audio_path.name.encode() + str(audio_path.stat().st_size).encode()).hexdigest()[:12]
    remote_dir = f"/tmp/whisper_{h}"
    remote_audio = f"{remote_dir}/{audio_path.name}"
    remote_out = f"{remote_dir}/whisper_words.json"

    print(f"[*] Uploading {audio_path.name} to {SSH_HOST}:{remote_dir}...")
    subprocess.run(["ssh", "-i", SSH_KEY, SSH_HOST, f"mkdir -p {remote_dir}"], check=True)
    subprocess.run(["scp", "-q", "-i", SSH_KEY, str(audio_path), f"{SSH_HOST}:{remote_audio}"], check=True)

    remote_code = f"""
import os, json, whisper, torch
os.environ["PATH"] = "/opt/homebrew/bin:" + os.environ.get("PATH", "")
device = "cuda" if torch.cuda.is_available() else "cpu"
print(f"[*] Loading Whisper model: {model_name}...")
try:
    model = whisper.load_model("{model_name}", device=device)
except Exception as e:
    print(f"[!] CUDA load failed ({{e}}); falling back to CPU...")
    device = "cpu"
    model = whisper.load_model("{model_name}", device=device)
print(f"[*] Transcribing {remote_audio} with word timestamps on {{device}}...")
try:
    result = model.transcribe("{remote_audio}", language="{language}", word_timestamps=True)
except Exception as e:
    print(f"[!] CUDA transcribe failed ({{e}}); re-running on CPU...")
    model = whisper.load_model("{model_name}", device="cpu")
    result = model.transcribe("{remote_audio}", language="{language}", word_timestamps=True)
with open("{remote_out}", "w", encoding="utf-8") as f:
    json.dump(result, f, ensure_ascii=False, indent=2)
print("[+] Transcription completed successfully.")
"""
    print("[*] Running Whisper on remote host...")
    subprocess.run(["ssh", "-i", SSH_KEY, SSH_HOST, REMOTE_PYTHON, "-"], input=remote_code, text=True, check=True)

    print(f"[*] Downloading result to {output_path}...")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["scp", "-q", "-i", SSH_KEY, f"{SSH_HOST}:{remote_out}", str(output_path)], check=True)

    print("[*] Cleaning up remote scratch...")
    subprocess.run(["ssh", "-i", SSH_KEY, SSH_HOST, f"rm -rf {remote_dir}"], check=True)
    print(f"[+] Saved word-level Whisper timings to {output_path}")


def main():
    parser = argparse.ArgumentParser(description="Run Whisper with word timestamps on remote GPU")
    parser.add_argument("audio", help="Path to input audio file (WAV/MP3) or project directory")
    parser.add_argument("--out", required=True, help="Path to output JSON")
    parser.add_argument("--model", default="medium", help="Whisper model name")
    parser.add_argument("--language", default="en", help="Language code")
    parser.add_argument("--flat", action="store_true", help="Force single-file flat transcription even if per-clip WAVs exist")
    args = parser.parse_args()

    transcribe(Path(args.audio), Path(args.out), args.model, args.language, force_flat=args.flat)


if __name__ == "__main__":
    main()
