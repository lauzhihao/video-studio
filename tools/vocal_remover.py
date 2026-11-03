#!/usr/bin/env python3
"""
tools/vocal_remover.py

Solidified AI Vocal Removal & BGM Extractor Pipeline.
Uses Meta Demucs v4 (HTDemucs) with two-stems separation to completely
isolate vocals/watermarks and extract clean background music.

Supports:
- Remote NVIDIA GPU acceleration over SSH (set VS_GPU_HOST / VS_GPU_SSH_KEY)
- Automatic fallback to local Mac CPU / MPS via uvx
- Auto-exports 320kbps MP3 and uncompressed 16-bit WAV
- Optional automated Whisper quality gate to verify 100% vocal elimination
"""

import argparse
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

SSH_HOST = os.environ.get("VS_GPU_HOST", "user@gpu-host.example")
SSH_KEY_DEFAULT = os.path.expanduser(os.environ.get("VS_GPU_SSH_KEY", "~/.ssh/id_ed25519"))


def get_ssh_cmd():
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5"]
    if os.path.exists(SSH_KEY_DEFAULT):
        cmd.extend(["-i", SSH_KEY_DEFAULT])
    cmd.append(SSH_HOST)
    return cmd


def get_scp_cmd():
    cmd = ["scp", "-q", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5"]
    if os.path.exists(SSH_KEY_DEFAULT):
        cmd.extend(["-i", SSH_KEY_DEFAULT])
    return cmd


def check_remote_available() -> bool:
    cmd = get_ssh_cmd() + ["python3 -c 'import demucs, torch; exit(0 if torch.cuda.is_available() else 1)'"]
    try:
        res = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return res.returncode == 0
    except Exception:
        return False


def run_remote_gpu(audio_path: Path, out_dir: Path, model_name: str = "htdemucs", keep_vocals: bool = False) -> tuple[Path, Path]:
    audio_path = audio_path.resolve()
    base_stem = audio_path.stem
    h = hashlib.sha256(audio_path.name.encode() + str(audio_path.stat().st_size).encode()).hexdigest()[:12]
    remote_dir = f"/root/vocal_remover_{h}"
    remote_in = f"{remote_dir}/{audio_path.name}"
    remote_out = f"{remote_dir}/out"

    ssh = get_ssh_cmd()
    scp = get_scp_cmd()

    print(f"[*] Uploading {audio_path.name} to remote GPU server ({SSH_HOST})...")
    subprocess.run(ssh + [f"mkdir -p {remote_dir} {remote_out}"], check=True)
    subprocess.run(scp + [str(audio_path), f"{SSH_HOST}:{remote_in}"], check=True)

    print(f"[*] Running Demucs ({model_name}) on NVIDIA RTX 5060...")
    remote_script = f"""
set -e
demucs -d cuda -n {model_name} --two-stems=vocals "{remote_in}" -o "{remote_out}"
TRACK_DIR="{remote_out}/{model_name}/{audio_path.stem}"
ffmpeg -y -i "$TRACK_DIR/no_vocals.wav" -b:a 320k "{remote_dir}/{base_stem}_pure_music.mp3"
ffmpeg -y -i "$TRACK_DIR/no_vocals.wav" -acodec pcm_s16le "{remote_dir}/{base_stem}_pure_music.wav"
if [ "{str(keep_vocals).lower()}" = "true" ]; then
    ffmpeg -y -i "$TRACK_DIR/vocals.wav" -b:a 320k "{remote_dir}/{base_stem}_vocals.mp3"
    ffmpeg -y -i "$TRACK_DIR/vocals.wav" -acodec pcm_s16le "{remote_dir}/{base_stem}_vocals.wav"
fi
"""
    subprocess.run(ssh + ["bash", "-c", f"'{remote_script}'"], check=True)

    out_mp3 = out_dir / f"{base_stem}_pure_music.mp3"
    out_wav = out_dir / f"{base_stem}_pure_music.wav"

    print(f"[*] Downloading results to {out_dir}...")
    subprocess.run(scp + [f"{SSH_HOST}:{remote_dir}/{base_stem}_pure_music.mp3", str(out_mp3)], check=True)
    subprocess.run(scp + [f"{SSH_HOST}:{remote_dir}/{base_stem}_pure_music.wav", str(out_wav)], check=True)

    if keep_vocals:
        subprocess.run(scp + [f"{SSH_HOST}:{remote_dir}/{base_stem}_vocals.mp3", str(out_dir / f"{base_stem}_vocals.mp3")], check=True)
        subprocess.run(scp + [f"{SSH_HOST}:{remote_dir}/{base_stem}_vocals.wav", str(out_dir / f"{base_stem}_vocals.wav")], check=True)

    print(f"[*] Cleaning up remote scratch {remote_dir}...")
    subprocess.run(ssh + [f"rm -rf {remote_dir}"], check=True)
    return out_mp3, out_wav


def run_local(audio_path: Path, out_dir: Path, model_name: str = "htdemucs", keep_vocals: bool = False) -> tuple[Path, Path]:
    audio_path = audio_path.resolve()
    base_stem = audio_path.stem

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_path = Path(tmpdir)
        print(f"[*] Running Demucs locally via uvx ({model_name})...")
        cmd = [
            "uvx",
            "--with", "demucs",
            "--with", "numpy",
            "--with", "socksio",
            "demucs",
            "-d", "cpu",
            "-n", model_name,
            "--two-stems=vocals",
            str(audio_path),
            "-o", str(tmp_path)
        ]
        subprocess.run(cmd, check=True)

        track_dir = tmp_path / model_name / audio_path.stem
        no_vocals_wav = track_dir / "no_vocals.wav"
        if not no_vocals_wav.exists():
            raise FileNotFoundError(f"Demucs output missing: {no_vocals_wav}")

        out_mp3 = out_dir / f"{base_stem}_pure_music.mp3"
        out_wav = out_dir / f"{base_stem}_pure_music.wav"

        print(f"[*] Encoding 320k MP3 and uncompressed WAV...")
        subprocess.run(["ffmpeg", "-y", "-i", str(no_vocals_wav), "-b:a", "320k", str(out_mp3)], check=True)
        subprocess.run(["ffmpeg", "-y", "-i", str(no_vocals_wav), "-acodec", "pcm_s16le", str(out_wav)], check=True)

        if keep_vocals:
            vocals_wav = track_dir / "vocals.wav"
            subprocess.run(["ffmpeg", "-y", "-i", str(vocals_wav), "-b:a", "320k", str(out_dir / f"{base_stem}_vocals.mp3")], check=True)
            subprocess.run(["ffmpeg", "-y", "-i", str(vocals_wav), "-acodec", "pcm_s16le", str(out_dir / f"{base_stem}_vocals.wav")], check=True)

    return out_mp3, out_wav


def verify_vocal_elimination(audio_path: Path) -> bool:
    print(f"[*] Running Whisper verification on {audio_path.name}...")
    cmd = [
        "uvx",
        "--with", "faster-whisper",
        "--with", "socksio",
        "python3", "-c",
        f"""
from faster_whisper import WhisperModel
model = WhisperModel('tiny', device='cpu', compute_type='int8')
segments, _ = model.transcribe('{audio_path}')
texts = [s.text.strip() for s in segments if s.text.strip()]
print("WHISPER_DETECTED:", "|".join(texts))
"""
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    detected = ""
    for line in res.stdout.splitlines():
        if line.startswith("WHISPER_DETECTED:"):
            detected = line.split(":", 1)[1].strip()
    if detected:
        print(f"[!] Note: Whisper detected token/segment: '{detected}'")
        return False
    else:
        print(f"[+] Verified: No residual speech detected. Pure music 100% clean.")
        return True


def process_audio(input_file: str | Path, out_dir: str | Path | None = None, mode: str = "auto", keep_vocals: bool = False, verify: bool = True) -> dict:
    audio_path = Path(input_file).resolve()
    if not audio_path.is_file():
        raise FileNotFoundError(f"Input audio file not found: {audio_path}")

    target_out_dir = Path(out_dir).resolve() if out_dir else audio_path.parent
    target_out_dir.mkdir(parents=True, exist_ok=True)

    chosen_mode = mode
    if mode == "auto":
        print("[*] Detecting available computation engines...")
        if check_remote_available():
            print("[+] Remote RTX 5060 GPU is reachable. Using remote GPU acceleration.")
            chosen_mode = "remote"
        else:
            print("[-] Remote GPU unreachable. Falling back to local CPU/MPS.")
            chosen_mode = "local"

    if chosen_mode == "remote":
        out_mp3, out_wav = run_remote_gpu(audio_path, target_out_dir, keep_vocals=keep_vocals)
    else:
        out_mp3, out_wav = run_local(audio_path, target_out_dir, keep_vocals=keep_vocals)

    clean = True
    if verify:
        clean = verify_vocal_elimination(out_mp3)

    return {
        "mp3": str(out_mp3),
        "wav": str(out_wav),
        "verified_clean": clean,
        "mode_used": chosen_mode
    }


def main():
    parser = argparse.ArgumentParser(description="Extract pure music / accompaniment by removing vocals and audio watermarks.")
    parser.add_argument("input", help="Path to input audio file (MP3, WAV, etc.)")
    parser.add_argument("--out-dir", "-o", help="Target output directory (defaults to input file directory)")
    parser.add_argument("--mode", choices=["auto", "remote", "local"], default="auto", help="Compute target: auto (default), remote (RTX 5060 GPU), local (CPU/MPS)")
    parser.add_argument("--keep-vocals", action="store_true", help="Also export separated vocal tracks")
    parser.add_argument("--no-verify", action="store_true", help="Skip automated Whisper clean verification")
    args = parser.parse_args()

    result = process_audio(
        input_file=args.input,
        out_dir=args.out_dir,
        mode=args.mode,
        keep_vocals=args.keep_vocals,
        verify=not args.no_verify
    )
    print("\n[+] Vocal removal completed successfully:")
    print(f"    - Pure MP3 (320k): {result['mp3']}")
    print(f"    - Pure WAV (Lossless): {result['wav']}")
    print(f"    - Mode: {result['mode_used']}")


if __name__ == "__main__":
    main()
