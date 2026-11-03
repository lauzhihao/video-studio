#!/usr/bin/env python3
"""
transcribe_engine.py - 3-tier speech & subtitle transcription engine for video-studio.
Tier 1: Native YouTube VTT subtitle extraction via yt-dlp (Zero cost, instant, official text).
Tier 2: Remote GPU Whisper over SSH (VS_GPU_HOST) with word-level timestamps.
Tier 3: Optional self-hosted ASR gateway (ASR_GATEWAY_HOSTS, comma-separated) adapter interface.
"""

import os
import re
import sys
import json
import glob
import time
import socket
import hashlib
import argparse
import subprocess
from pathlib import Path

# Hardware / Network Endpoints
REMOTE_GPU_HOST = os.environ.get("VS_GPU_HOST", "user@gpu-host.example")
REMOTE_GPU_KEY = os.path.expanduser(os.environ.get("VS_GPU_SSH_KEY", "~/.ssh/id_ed25519"))
ORIN_HOSTS = [h.strip() for h in os.environ.get("ASR_GATEWAY_HOSTS", "").split(",") if h.strip()]
ORIN_PORT = 7862
YT_DLP_BIN = "/opt/homebrew/bin/yt-dlp" if os.path.exists("/opt/homebrew/bin/yt-dlp") else "yt-dlp"


def clean_vtt(vtt_path: str) -> str:
    """Parse VTT subtitle file, deduplicate rolling/karaoke captions, and output clean text."""
    if not os.path.isfile(vtt_path):
        return ""
    with open(vtt_path, "r", encoding="utf-8") as f:
        content = f.read()

    lines = content.splitlines()
    cleaned_cues = []
    seen = set()

    for line in lines:
        line = line.strip()
        if not line or line.startswith("WEBVTT") or line.startswith("Kind:") or line.startswith("Language:") or "-->" in line:
            continue
        clean_text = re.sub(r"<[^>]+>", "", line).strip()
        if not clean_text:
            continue
        
        # Deduplicate rolling VTT captions
        if clean_text in seen:
            continue
            
        if cleaned_cues and (clean_text in cleaned_cues[-1] or cleaned_cues[-1] in clean_text):
            if len(clean_text) > len(cleaned_cues[-1]):
                cleaned_cues[-1] = clean_text
        else:
            cleaned_cues.append(clean_text)
            seen.add(clean_text)

    return " ".join(cleaned_cues)


def fetch_youtube_subtitles(url: str, output_prefix: str, lang: str = "en", profile: str = "Profile 1") -> str:
    """Tier 1: Fetch English subtitles from YouTube via yt-dlp."""
    cmd = [
        YT_DLP_BIN,
        "--cookies-from-browser", f"chrome:{profile}",
        "--write-auto-sub",
        "--write-sub",
        "--sub-lang", lang,
        "--skip-download",
        "--sub-format", "vtt",
        "-o", f"{output_prefix}.%(ext)s",
        url
    ]
    try:
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=60)
        matching_files = glob.glob(f"{output_prefix}*.vtt")
        if matching_files:
            # Sort to prefer human subs over auto subs if both exist
            vtt_file = sorted(matching_files, key=lambda x: "auto" in x)[0]
            cleaned = clean_vtt(vtt_file)
            if len(cleaned.split()) >= 30:
                return cleaned
    except Exception as e:
        print(f"[!] Tier 1 yt-dlp failed: {e}")
    return ""


def transcribe_remote_whisper(audio_path: Path, output_json_path: Path = None, model_name: str = "medium", language: str = "en") -> dict:
    """Tier 2: Transcribe audio using OpenAI Whisper on remote GPU (RTX 5060)."""
    audio_path = Path(audio_path).resolve()
    if not audio_path.is_file():
        raise FileNotFoundError(f"Audio file not found: {audio_path}")

    h = hashlib.sha256(audio_path.name.encode() + str(audio_path.stat().st_size).encode()).hexdigest()[:12]
    remote_dir = f"/root/whisper_{h}"
    remote_audio = f"{remote_dir}/{audio_path.name}"
    remote_out = f"{remote_dir}/whisper_words.json"

    print(f"[*] Uploading {audio_path.name} to {REMOTE_GPU_HOST}:{remote_dir}...")
    subprocess.run(["ssh", "-i", REMOTE_GPU_KEY, REMOTE_GPU_HOST, f"mkdir -p {remote_dir}"], check=True)
    subprocess.run(["scp", "-q", "-i", REMOTE_GPU_KEY, str(audio_path), f"{REMOTE_GPU_HOST}:{remote_audio}"], check=True)

    remote_code = f"""
import json, whisper, torch
device = "cuda" if torch.cuda.is_available() else "cpu"
print(f"[*] Loading Whisper model: {model_name}...")
try:
    model = whisper.load_model("{model_name}", device=device)
except Exception as e:
    print(f"[!] CUDA load failed ({{e}}); falling back to CPU...")
    device = "cpu"
    model = whisper.load_model("{model_name}", device=device)
print(f"[*] Transcribing {remote_audio} on {{device}}...")
try:
    result = model.transcribe("{remote_audio}", language="{language}", word_timestamps=True)
except Exception as e:
    print(f"[!] Transcribe error ({{e}})...")
    raise
with open("{remote_out}", "w", encoding="utf-8") as f:
    json.dump(result, f, ensure_ascii=False, indent=2)
print("[+] Transcription done.")
"""
    print("[*] Running Whisper on remote host...")
    subprocess.run(["ssh", "-i", REMOTE_GPU_KEY, REMOTE_GPU_HOST, "python3", "-"], input=remote_code, text=True, check=True)

    local_temp = output_json_path or Path(f"/tmp/whisper_{h}.json")
    local_temp.parent.mkdir(parents=True, exist_ok=True)
    print(f"[*] Downloading result to {local_temp}...")
    subprocess.run(["scp", "-q", "-i", REMOTE_GPU_KEY, f"{REMOTE_GPU_HOST}:{remote_out}", str(local_temp)], check=True)
    subprocess.run(["ssh", "-i", REMOTE_GPU_KEY, REMOTE_GPU_HOST, f"rm -rf {remote_dir}"], check=True)

    with open(local_temp, "r", encoding="utf-8") as f:
        data = json.load(f)
    return data


def check_port_open(host: str, port: int, timeout_sec: float = 1.0) -> bool:
    """Check if TCP port is accessible."""
    try:
        with socket.create_connection((host, port), timeout=timeout_sec):
            return True
    except (socket.timeout, ConnectionRefusedError, OSError):
        return False


def probe_hardware_status() -> dict:
    """Check connectivity and operational readiness of all transcription backends."""
    status = {
        "tier1_yt_dlp": os.path.exists(YT_DLP_BIN) or subprocess.run(["which", "yt-dlp"], capture_output=True).returncode == 0,
        "tier2_gpu_whisper": False,
        "tier2_gpu_info": None,
        "tier3_orin_endpoints": {}
    }
    
    # Check GPU server
    try:
        res = subprocess.run(
            ["ssh", "-o", "ConnectTimeout=3", "-i", REMOTE_GPU_KEY, REMOTE_GPU_HOST, "nvidia-smi --query-gpu=name,memory.total --format=csv,noheader"],
            capture_output=True, text=True, timeout=5
        )
        if res.returncode == 0 and res.stdout.strip():
            status["tier2_gpu_whisper"] = True
            status["tier2_gpu_info"] = res.stdout.strip()
    except Exception as e:
        status["tier2_gpu_error"] = str(e)
        
    # Check Orin hosts
    for h in ORIN_HOSTS:
        is_open = check_port_open(h, ORIN_PORT, timeout_sec=0.8)
        status["tier3_orin_endpoints"][f"{h}:{ORIN_PORT}"] = "ONLINE" if is_open else "UNREACHABLE"

    return status


def main():
    parser = argparse.ArgumentParser(description="Multi-tier speech & subtitle transcription engine")
    parser.add_argument("--test-check", action="store_true", help="Probe and report health of all transcription tiers")
    parser.add_argument("--url", help="YouTube URL to transcribe")
    parser.add_argument("--audio", help="Local audio file to transcribe via Whisper")
    parser.add_argument("--out", help="Output destination for transcript or JSON")
    args = parser.parse_args()

    if args.test_check:
        print("=" * 60)
        print("Transcription Engine Multi-Tier Health Check")
        print("=" * 60)
        st = probe_hardware_status()
        print(f"Tier 1 (yt-dlp subtitle engine) : {'[OK] Available' if st['tier1_yt_dlp'] else '[FAIL] Missing'}")
        if st["tier2_gpu_whisper"]:
            print(f"Tier 2 (Remote RTX GPU Whisper) : [OK] Online ({st['tier2_gpu_info']})")
        else:
            print(f"Tier 2 (Remote RTX GPU Whisper) : [FAIL] Unreachable")
        print("Tier 3 (Orin ASR Services):")
        for ep, state in st["tier3_orin_endpoints"].items():
            print(f"  - {ep:<25}: {state}")
        print("=" * 60)
        return

    if args.url:
        out_prefix = args.out or "/tmp/yt_sample"
        text = fetch_youtube_subtitles(args.url, out_prefix)
        if text:
            print(f"[+] Subtitles retrieved ({len(text.split())} words):")
            print(text[:300] + "...")
        else:
            print("[-] Could not retrieve native subtitles from YouTube.")

    elif args.audio:
        out_p = Path(args.out) if args.out else Path("/tmp/audio_whisper.json")
        res = transcribe_remote_whisper(Path(args.audio), out_p)
        print(f"[+] Transcribed {len(res.get('text', '').split())} words to {out_p}")


if __name__ == "__main__":
    main()
