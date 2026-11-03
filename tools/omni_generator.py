#!/usr/bin/env python3
"""
Google Vertex AI Omni Flash Video Generator (explicit API engine).

Usage:
    # 1. Single clip generation:
    python3 tools/omni_generator.py --prompt "White stickman waving hand" --output output.mp4
    python3 tools/omni_generator.py --prompt "..." --resolution 360p --duration 4s --aspect-ratio 16:9

    # 2. Batch project generation from the project manifest (manifest.json > plan.json):
    python3 tools/omni_generator.py --project projects/20260912-topic4-twenty-second-rule-16x9
    python3 tools/omni_generator.py --project projects/20260912-topic4-twenty-second-rule-16x9 --clip 1

    # 3. View ledger summary:
    python3 tools/omni_generator.py --ledger

Features:
- Connects directly to Vertex AI Interactions API via system Application Default Credentials (ADC).
- Defaults to 360p 16:9; API billing is separate from browser subscription benefits.
- Automatically records usage and token costs to registry/omni_usage_ledger.json.
- Full batch mode support: reads the unified manifest via studio.manifest.load_manifest
  (manifest.json, legacy plan.json or storyboard.json), generates only video shots,
  saves to clips/clip{N}.mp4 (studio.manifest.clip_video_path).
"""

import argparse
import base64
import datetime
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from studio.manifest import clip_video_path, load_manifest  # noqa: E402

PROJECT_ID = "project-ace1e159-181e-4adf-af2"
LOCATION = "global"
DEFAULT_MODEL = "gemini-omni-1.1-flash-preview"
COST_PER_MILLION_OUTPUT_TOKENS = 17.50  # USD on-demand rate
USD_TO_GBP = 0.77


def get_access_token() -> str:
    """Retrieve OAuth2 access token from local gcloud ADC."""
    cmd = "export CLOUDSDK_PYTHON=/opt/homebrew/opt/python@3.13/bin/python3.13; gcloud auth application-default print-access-token"
    res = subprocess.run(["zsh", "-c", cmd], capture_output=True, text=True)
    token = res.stdout.strip()
    if not token or not token.startswith("ya29."):
        raise RuntimeError(
            f"Failed to obtain OAuth2 token from ADC. Ensure `gcloud auth application-default login` was run. Error: {res.stderr}"
        )
    return token


def get_ledger_path() -> str:
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "registry", "omni_usage_ledger.json")


def record_usage(entry: dict):
    """Append usage transaction to local ledger."""
    ledger_path = get_ledger_path()
    os.makedirs(os.path.dirname(ledger_path), exist_ok=True)
    
    records = []
    if os.path.exists(ledger_path):
        try:
            with open(ledger_path, "r", encoding="utf-8") as f:
                records = json.load(f)
        except Exception:
            records = []
            
    records.append(entry)
    with open(ledger_path, "w", encoding="utf-8") as f:
        json.dump(records, f, ensure_ascii=False, indent=2)


def print_ledger_summary():
    """Print total usage and estimated costs recorded in the ledger."""
    ledger_path = get_ledger_path()
    if not os.path.exists(ledger_path):
        print(f"No ledger records found at: {ledger_path}")
        return

    with open(ledger_path, "r", encoding="utf-8") as f:
        records = json.load(f)

    total_calls = len(records)
    total_tokens = sum(r.get("output_tokens", 0) for r in records)
    total_usd = sum(r.get("cost_usd", 0.0) for r in records)
    total_gbp = sum(r.get("cost_gbp", 0.0) for r in records)

    print("\n" + "=" * 65)
    print("           VERTEX AI OMNI FLASH USAGE LEDGER SUMMARY")
    print("=" * 65)
    print(f"Total API Calls:         {total_calls}")
    print(f"Total Video Tokens:      {total_tokens:,}")
    print(f"Total Estimated Cost:    ${total_usd:.4f} USD  /  £{total_gbp:.4f} GBP")
    print("-" * 65)
    print("Recent Transactions:")
    for idx, r in enumerate(records[-5:], 1):
        ts = r.get("timestamp", "N/A")[:19]
        res = r.get("resolution", "360p")
        dur = r.get("duration", "4s")
        usd = r.get("cost_usd", 0.0)
        gbp = r.get("cost_gbp", 0.0)
        clip_name = os.path.basename(r.get("output_file", "unknown"))
        print(f"  [{idx}] {ts} | {clip_name} ({res}, {dur}) -> ${usd:.4f} / £{gbp:.4f}")
    print("=" * 65 + "\n")


def generate_video(
    prompt: str,
    output_path: str,
    resolution: str = "360p",
    duration: str = "4s",
    aspect_ratio: str = "16:9",
    model: str = DEFAULT_MODEL,
) -> str:
    token = get_access_token()
    url = f"https://aiplatform.googleapis.com/v1beta1/projects/{PROJECT_ID}/locations/{LOCATION}/interactions"

    # Normalize duration string
    if isinstance(duration, (int, float)):
        duration = f"{int(duration)}s"
    elif not duration.endswith("s"):
        duration = f"{duration}s"

    payload = {
        "model": model,
        "input": [{"type": "text", "text": prompt}],
        "response_format": [
            {
                "type": "video",
                "aspect_ratio": aspect_ratio,
                "resolution": resolution,
                "duration": duration,
            }
        ],
        "generation_config": {
            "video_config": {
                "task": "text_to_video"
            }
        },
    }

    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=utf-8",
        },
    )

    print(f"[Omni Generator] Submitting video task ({resolution}, {aspect_ratio}, {duration}) to {model}...")
    start_time = datetime.datetime.now(datetime.timezone.utc)
    
    res_json = None
    max_retries = 5
    for attempt in range(max_retries):
        try:
            with urllib.request.urlopen(req, timeout=180) as resp:
                raw = resp.read().decode("utf-8")
                res_json = json.loads(raw)
            break
        except urllib.error.HTTPError as e:
            err = e.read().decode("utf-8", errors="replace")
            if e.code == 429 and attempt < max_retries - 1:
                wait_time = 25 * (attempt + 1)
                print(f"[!] Rate limited (429). Retrying in {wait_time}s (attempt {attempt + 1}/{max_retries})...")
                time.sleep(wait_time)
                continue
            raise RuntimeError(f"Vertex AI Interactions API HTTP {e.code}: {err}")

    # Extract usage
    usage = res_json.get("usage", {})
    output_tokens = usage.get("total_output_tokens", 0)
    input_tokens = usage.get("total_input_tokens", 0)
    thought_tokens = usage.get("total_thought_tokens", 0)
    interaction_id = res_json.get("id", "unknown")

    cost_usd = output_tokens * (COST_PER_MILLION_OUTPUT_TOKENS / 1_000_000.0)
    cost_gbp = cost_usd * USD_TO_GBP

    # Find video base64
    video_bytes = None
    for step in res_json.get("steps", []):
        for content in step.get("content", []):
            if content.get("type") == "video":
                b64 = content.get("data") or content.get("video_bytes")
                if b64:
                    video_bytes = base64.b64decode(b64)
                    break

    if not video_bytes:
        outputs = res_json.get("outputs", [])
        for out in outputs:
            if out.get("type") == "video" and "data" in out:
                video_bytes = base64.b64decode(out["data"])
                break

    if not video_bytes:
        # Recursive fallback
        def find_b64(obj):
            if isinstance(obj, dict):
                for k, v in obj.items():
                    if k in ["data", "video_bytes", "bytes"] and isinstance(v, str) and len(v) > 1000:
                        return base64.b64decode(v)
                    res = find_b64(v)
                    if res: return res
            elif isinstance(obj, list):
                for item in obj:
                    res = find_b64(item)
                    if res: return res
            return None
        video_bytes = find_b64(res_json)

    if not video_bytes:
        raise ValueError("API responded with success, but no video payload could be extracted.")

    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
    with open(output_path, "wb") as f:
        f.write(video_bytes)

    # Record ledger entry
    ledger_entry = {
        "timestamp": start_time.isoformat(),
        "interaction_id": interaction_id,
        "model": model,
        "prompt": prompt,
        "resolution": resolution,
        "duration": duration,
        "output_tokens": output_tokens,
        "input_tokens": input_tokens,
        "thought_tokens": thought_tokens,
        "cost_usd": round(cost_usd, 4),
        "cost_gbp": round(cost_gbp, 4),
        "output_file": os.path.abspath(output_path),
        "file_size_bytes": len(video_bytes),
    }
    record_usage(ledger_entry)

    print("\n" + "=" * 58)
    print("           OMNI REAL-TIME BILLING SUMMARY")
    print("=" * 58)
    print(f"Interaction ID:      {interaction_id}")
    print(f"Video Output Tokens: {output_tokens:,}")
    print(f"Prompt Tokens:       {input_tokens:,}")
    print(f"Thinking Tokens:     {thought_tokens:,}")
    print("-" * 58)
    print(f"Estimated Cost USD:  ${cost_usd:.4f}")
    print(f"Estimated Cost GBP:  £{cost_gbp:.4f}")
    print(f"Saved Video Path:    {output_path} ({len(video_bytes)/1024:.1f} KB)")
    print(f"Ledger Updated:      registry/omni_usage_ledger.json")
    print("=" * 58 + "\n")

    return output_path


def generate_project(
    project_dir: str,
    clip_filter: int = None,
    force: bool = False,
    resolution: str = "360p",
    model: str = DEFAULT_MODEL,
):
    """Generate every video shot of a project (manifest.json > plan.json > storyboard.json)."""
    project_dir = os.path.abspath(project_dir)
    manifest = load_manifest(project_dir)

    video_shots = manifest.video_shots()
    image_shots = manifest.image_shots()
    if not manifest.clips:
        raise ValueError(f"No clips defined in {manifest.source_file}")
    if not video_shots:
        raise ValueError(
            f"{os.path.basename(manifest.source_file)} has only image shots ({len(image_shots)}); "
            f"render them with `python3 -m studio animate {project_dir}` instead."
        )

    os.makedirs(os.path.join(project_dir, "clips"), exist_ok=True)
    aspect_ratio = manifest.aspect_ratio or "16:9"

    print(f"\n[Omni Project Batch] Processing {len(video_shots)} video shots for project: {project_dir}")
    if image_shots:
        print(f"[Omni Project Batch] {len(image_shots)} image shot(s) skipped (studio animate renders those).")
    print(f"[Omni Project Batch] Manifest: {manifest.source_file}")
    print(f"[Omni Project Batch] Model: {model}, Resolution: {resolution}, Aspect: {aspect_ratio}\n")

    generated_count = 0
    skipped_count = 0

    if clip_filter is not None and clip_filter not in {s.id for s in video_shots}:
        if manifest.shot_by_id(clip_filter) is not None:
            print(f"[Clip {clip_filter}] is an image shot; use `studio animate --clips {clip_filter}`.")
        else:
            print(f"[Clip {clip_filter}] not found in the manifest.")

    for shot in video_shots:
        clip_num = shot.id
        if clip_filter is not None and clip_num != clip_filter:
            continue

        out_path = clip_video_path(project_dir, clip_num)
        if os.path.exists(out_path) and not force:
            print(f"[Clip {clip_num}] File already exists ({out_path}), skipping (use --force to overwrite).")
            skipped_count += 1
            continue

        prompt = shot.prompt
        if not prompt:
            raise ValueError(f"Clip {clip_num} has no prompt in {manifest.source_file}")
        duration = int(round(shot.duration_sec)) if shot.duration_sec else 4
        print(f"\n>>> Generating Clip {clip_num} ({duration}s)...")
        try:
            generate_video(
                prompt=prompt,
                output_path=out_path,
                resolution=resolution,
                duration=f"{duration}s",
                aspect_ratio=aspect_ratio,
                model=model,
            )
            generated_count += 1
            thumb_dir = os.path.join(project_dir, "out")
            os.makedirs(thumb_dir, exist_ok=True)
            thumb_path = os.path.join(thumb_dir, f"clip{clip_num}_thumb.png")
            try:
                subprocess.run(
                    ["ffmpeg", "-y", "-ss", "00:00:03", "-i", out_path, "-frames:v", "1", thumb_path],
                    capture_output=True,
                    check=False,
                )
                print(f"[Omni Project Batch] Thumbnail saved: {thumb_path}")
            except Exception:
                pass
        except Exception as e:
            print(f"Error generating clip {clip_num}: {e}")
            raise e

    print(f"\n[Omni Project Batch] Finished! Generated: {generated_count}, Skipped: {skipped_count}.")


def main():
    parser = argparse.ArgumentParser(description="Generate video via Google Vertex AI Omni Flash (Backup/Direct Engine)")
    parser.add_argument("--prompt", help="Text description for video generation")
    parser.add_argument("--output", default="output_omni/generated_clip.mp4", help="Output MP4 file path")
    parser.add_argument("--project", help="Project directory (manifest.json / plan.json / storyboard.json), batch mode")
    parser.add_argument("--clip", type=int, help="Optional clip number to generate when using --project")
    parser.add_argument("--force", action="store_true", help="Force regenerate clips even if they exist")
    parser.add_argument("--resolution", default="360p", choices=["360p", "720p", "1080p"], help="Output resolution (default: 360p)")
    parser.add_argument("--duration", default="4s", help="Clip duration (e.g. 4s, 6s, 8s, 10s)")
    parser.add_argument("--aspect-ratio", default="16:9", choices=["16:9", "9:16"], help="Aspect ratio (default: 16:9)")
    parser.add_argument("--model", default=DEFAULT_MODEL, help="Model ID on Vertex AI")
    parser.add_argument("--ledger", action="store_true", help="Display Omni API usage ledger summary and exit")

    args = parser.parse_args()

    if args.ledger:
        print_ledger_summary()
        return

    if args.project:
        generate_project(
            project_dir=args.project,
            clip_filter=args.clip,
            force=args.force,
            resolution=args.resolution,
            model=args.model,
        )
        return

    if args.prompt:
        generate_video(
            prompt=args.prompt,
            output_path=args.output,
            resolution=args.resolution,
            duration=args.duration,
            aspect_ratio=args.aspect_ratio,
            model=args.model,
        )
        return

    parser.print_help()


if __name__ == "__main__":
    main()
