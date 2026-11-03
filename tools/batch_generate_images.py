#!/usr/bin/env python3
"""Batch generator for long-form scene images using reference/gen-frame.py (Codex image_gen)."""

import argparse
import concurrent.futures
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from PIL import Image

def verify_image(path: Path) -> bool:
    if not path.is_file() or path.stat().st_size < 10000:
        return False
    try:
        with Image.open(path) as im:
            w, h = im.size
            im.verify()
            return w > 500 and h > 300
    except Exception:
        return False

def main():
    parser = argparse.ArgumentParser(description="Batch generate scene images for a project")
    parser.add_argument("--project", required=True, help="Path to project directory")
    parser.add_argument("--start", type=int, default=1, help="Start clip id")
    parser.add_argument("--end", type=int, default=999, help="End clip id")
    parser.add_argument("--workers", type=int, default=1,
                        help="Parallel gen-frame lanes (default 1 = serial)")
    parser.add_argument("--backend", choices=("auto", "codex", "api"), default="auto",
                        help="gen-frame backend: auto/codex (session tool only), api (explicit billed API)")
    parser.add_argument("--allow-api-fallback", action="store_true",
                        help="Explicitly allow billed API fallback for auto backend")
    args = parser.parse_args()

    proj_dir = Path(args.project).resolve()
    manifest_file = proj_dir / "manifest.json"
    if not manifest_file.is_file():
        sys.exit(f"Error: manifest not found at {manifest_file}")

    with open(manifest_file, "r", encoding="utf-8") as f:
        manifest = json.load(f)

    clips = manifest.get("clips", [])
    print(f"[*] Loaded manifest with {len(clips)} clips from {proj_dir.name}")

    root_dir = Path(__file__).resolve().parent.parent
    gen_script = root_dir / "reference" / "gen-frame.py"

    todo = []
    skipped_count = 0
    for clip in clips:
        cid = clip.get("id")
        if cid < args.start or cid > args.end:
            continue
        if isinstance(clip.get("code_scene"), dict):
            print(f"[Clip {cid:02d}] Code scene: drawn by `studio animate`, no image to generate. Skipping.")
            continue
        rel_img = clip.get("source_image_file") or clip.get("image_file") or f"assets/scene_{cid:02d}.jpg"
        if verify_image(proj_dir / rel_img):
            print(f"[Clip {cid:02d}] Already exists and valid: {rel_img}. Skipping.")
            skipped_count += 1
            continue
        todo.append(clip)

    print(f"[*] {len(todo)} to generate, {skipped_count} already valid, "
          f"{args.workers} lane(s), backend={args.backend}")

    lock = threading.Lock()
    results = {}

    def render(clip):
        cid = clip.get("id")
        prompt = clip.get("prompt")
        rel_img = clip.get("source_image_file") or clip.get("image_file") or f"assets/scene_{cid:02d}.jpg"
        img_path = proj_dir / rel_img
        img_path.parent.mkdir(parents=True, exist_ok=True)

        ar = manifest.get("aspect_ratio", "16:9")
        cmd = [
            sys.executable,
            str(gen_script),
            "--prompt", prompt,
            "--out", str(img_path),
            "--size", str(ar),
            "--backend", args.backend,
        ]
        if args.allow_api_fallback:
            cmd.append("--allow-api-fallback")
        t0 = time.time()
        res = subprocess.run(cmd, capture_output=True, text=True)
        elapsed = time.time() - t0
        ok = res.returncode == 0 and verify_image(img_path)
        # gen-frame prints `BACKEND: codex|api` on success -- keep it auditable per image
        leg = ""
        for line in (res.stdout or "").splitlines():
            if line.startswith("BACKEND:"):
                leg = line.split(":", 1)[1].strip()
        with lock:
            if ok:
                print(f"[Clip {cid:02d}] SUCCESS in {elapsed:.1f}s via {leg or '?'} -> {rel_img}",
                      flush=True)
            else:
                print(f"[Clip {cid:02d}] FAILED in {elapsed:.1f}s!", flush=True)
                print(f"Stdout: {(res.stdout or '').strip()}", flush=True)
                print(f"Stderr: {(res.stderr or '').strip()}", flush=True)
            results[cid] = (ok, leg)
        return ok

    if args.workers <= 1:
        for clip in todo:
            render(clip)
            time.sleep(1)
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
            list(pool.map(render, todo))

    success_count = sum(1 for ok, _ in results.values() if ok)
    failed = sorted(cid for cid, (ok, _) in results.items() if not ok)
    billed = sorted(cid for cid, (ok, leg) in results.items() if ok and leg == "api")
    if billed:
        print(f"[!] {len(billed)} image(s) came from the BILLED api leg: {billed}")
    if failed:
        print(f"[!] {len(failed)} clip(s) FAILED: {failed}")
    print(f"\n[*] Batch generation finished: {success_count} generated, {skipped_count} skipped.")
    return 1 if failed else 0

if __name__ == "__main__":
    sys.exit(main())
