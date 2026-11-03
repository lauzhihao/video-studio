"""
generator.py - Python controller for 3-tier storyboard video generation.

Tier 1 (Primary): Google Vids AI Video Clip (Gemini Omni 1.1 Flash) via native CDP (studio/vids_driver.js)
Tier 2 (Fallback 1): Google Flow web page via native CDP (studio/flow_driver.js), using the single configured account (VS_ACCOUNT)
Tier 3 (explicit opt-in only): Vertex AI API (tools/omni_generator.py)

Hands the project's real manifest file (manifest.json, or a legacy plan.json)
to studio/vids_driver.js / studio/flow_driver.js, which read ``clips[].id/prompt/duration_sec``.
Only video shots are generated here; image shots are rendered by ``studio animate``.
"""

from __future__ import annotations

import json
import os
import math
from pathlib import Path
import subprocess
import shutil
import urllib.request
from typing import List, Optional, Tuple

from studio.single_account import (
    get_active_vids_accounts,
    canonical_account,
    port_allows_service,
    get_ranked_flow_accounts,
    probe_vids_status,
)
from studio.manifest import clip_video_path, find_manifest_path, load_manifest
from studio.timing import CLIP_TOLERANCE_SEC

VIDS_DRIVER_JS_PATH = os.path.join(os.path.dirname(__file__), "vids_driver.js")
FLOW_DRIVER_JS_PATH = os.path.join(os.path.dirname(__file__), "flow_driver.js")
DRIVER_JS_PATH = FLOW_DRIVER_JS_PATH  # Legacy alias preserved for backward compatibility

RISK_CONTROL_KEYWORDS = [
    "unusual activity",
    "actividad inusual",
    "violate our policies",
    "violates our policies",
    "policy violation",
    "recaptcha",
    "captcha",
    "rate limit",
    "account blocked",
    "temporarily blocked",
    "suspicious activity",
]

INSUFFICIENT_CREDITS_KEYWORDS = [
    "insufficient credits",
    "prompt-warning-button",
    "warning button detected",
    "credits warning",
    "créditos insuficientes",
    "达到上限",
    "配额",
    "quota",
]


def check_vids_cdp_available(port: int) -> bool:
    """Return True if the CDP port is reachable and can host Google Vids."""
    return probe_vids_status(port) is not None


def check_cdp_available(port: int) -> bool:
    """Return True if an active Google Flow tab is open on the CDP port."""
    url = f"http://127.0.0.1:{port}/json"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=2) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return any("flow.google.com" in item.get("url", "") for item in data if isinstance(item, dict))
    except Exception:
        return False


def resolve_manifest_file(manifest_path: str) -> str:
    """Accept a manifest/plan file or a project directory; return the file to hand to the driver."""
    target = os.path.abspath(manifest_path)
    if os.path.isdir(target):
        found = find_manifest_path(target)
        if not found:
            raise FileNotFoundError(f"No manifest.json / plan.json in {target}; run `studio init` first")
        return found
    if not os.path.isfile(target):
        raise FileNotFoundError(f"Manifest file not found: {target}")
    return target


def valid_generated_clip(project_dir: str, clip_id: int, expected_duration: float) -> bool:
    """Decode/probe the actual video, not merely its file size or container header."""
    output = Path(clip_video_path(project_dir, clip_id))
    try:
        if not output.is_file() or output.is_symlink():
            return False
        output.resolve().relative_to(Path(project_dir).resolve())
        result = subprocess.run([
            "ffprobe", "-v", "error", "-count_frames", "-select_streams", "v:0",
            "-show_entries", "format=duration:stream=width,height,r_frame_rate,nb_read_frames",
            "-of", "json", str(output),
        ], capture_output=True, text=True, timeout=45, check=False)
        if result.returncode != 0 or result.stderr.strip():
            return False
        probe = json.loads(result.stdout)
        stream = probe["streams"][0]
        duration = float(probe["format"]["duration"])
        numerator, denominator = str(stream["r_frame_rate"]).split("/", 1)
        fps = float(numerator) / float(denominator)
        frames = int(stream["nb_read_frames"])
        return (int(stream["width"]) > 0 and int(stream["height"]) > 0 and frames > 0
                and math.isfinite(duration) and math.isfinite(fps) and fps > 0
                and abs(duration - expected_duration) <= CLIP_TOLERANCE_SEC
                and abs(frames / fps - expected_duration) <= CLIP_TOLERANCE_SEC)
    except (OSError, ValueError, KeyError, IndexError, TypeError, ZeroDivisionError, subprocess.SubprocessError):
        return False


def run_api_generation(manifest_file: str, clips: Optional[List[int]] = None) -> bool:
    """Explicit API engine; force only invalid target files and verify every output."""
    manifest = load_manifest(manifest_file)
    project_dir = os.path.dirname(os.path.abspath(manifest_file)) if os.path.isfile(manifest_file) else os.path.abspath(manifest_file)
    wanted = set(clips) if clips is not None else {shot.id for shot in manifest.video_shots()}
    shots = [shot for shot in manifest.video_shots() if shot.id in wanted]
    if not shots or wanted - {shot.id for shot in shots}:
        print("[!] API target list contains no video shots or unknown shot ids.")
        return False
    if not shutil.which("ffprobe"):
        print("[!] ffprobe is required before any paid generation request; no API call was made.")
        return False
    print(f"[*] Explicit API generation: {project_dir}, target clips {sorted(wanted)}")
    try:
        from tools.omni_generator import generate_project
        for shot in shots:
            if valid_generated_clip(project_dir, shot.id, shot.duration_sec):
                print(f"[*] Clip {shot.id} is already decoded and verified; skipping API request.")
                continue
            output = Path(clip_video_path(project_dir, shot.id))
            if output.is_symlink():
                raise ValueError(f"Refusing to replace a symlink output: {output}")
            output.resolve().relative_to(Path(project_dir).resolve())
            generate_project(project_dir=project_dir, clip_filter=shot.id, force=output.exists())
        invalid = [shot.id for shot in shots
                   if not valid_generated_clip(project_dir, shot.id, shot.duration_sec)]
        if invalid:
            print(f"[!] API finished without valid target clips: {invalid}")
            return False
        return True
    except Exception as error:
        print(f"[!] API generation did not complete: {error}")
        return False


def execute_vids_driver(
    manifest_file: str,
    clips: List[int],
    port: int,
    resolution: str = "1080p",
) -> Tuple[int, bool, bool]:
    """Execute vids_driver.js (Tier 1 primary engine) for the specified clips.

    Returns:
        (exit_code, is_risk_error, is_quota_error)
    """
    cmd = [
        "node",
        VIDS_DRIVER_JS_PATH,
        "--plan",
        manifest_file,
        "--port",
        str(port),
        "--resolution",
        resolution,
    ]
    if clips:
        cmd.extend(["--clips", ",".join(str(c) for c in clips)])

    print(f"[*] [Tier 1: Google Vids Omni] Launching driver on port {port}: {' '.join(cmd)}")
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )

    captured: List[str] = []
    if proc.stdout:
        for line in proc.stdout:
            print(line, end="", flush=True)
            captured.append(line)
    proc.wait()

    full_output = "".join(captured).lower()
    is_risk = any(k in full_output for k in RISK_CONTROL_KEYWORDS)
    is_quota = any(k in full_output for k in INSUFFICIENT_CREDITS_KEYWORDS)

    return proc.returncode, is_risk, is_quota


def execute_flow_driver(
    manifest_file: str,
    clips: List[int],
    port: int,
    native_360p: bool = False,
) -> Tuple[int, bool, bool]:
    """Execute flow_driver.js (Tier 2 fallback engine) for the specified clips.

    Returns:
        (exit_code, is_risk_error, is_credit_error)
    """
    cmd = ["node", FLOW_DRIVER_JS_PATH, "--plan", manifest_file, "--port", str(port)]
    if native_360p:
        cmd.extend(["--resolution", "360p"])
    if clips:
        cmd.extend(["--clips", ",".join(str(c) for c in clips)])

    print(f"[*] [Tier 2: Google Flow] Launching driver on port {port}: {' '.join(cmd)}")
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
    )

    captured: List[str] = []
    if proc.stdout:
        for line in proc.stdout:
            print(line, end="", flush=True)
            captured.append(line)
    proc.wait()

    full_output = "".join(captured).lower()
    is_risk = any(k in full_output for k in RISK_CONTROL_KEYWORDS)
    is_credit = any(k in full_output for k in INSUFFICIENT_CREDITS_KEYWORDS)

    return proc.returncode, is_risk, is_credit


def run_generation(
    manifest_path: str,
    clips: Optional[List[int]] = None,
    port: Optional[int] = None,
    engine: str = "auto",
) -> bool:
    """Generate the video shots of a project through the 3-tier waterfall:
    Tier 1 (Primary): Google Vids Omni (studio/vids_driver.js)
    Tier 2 (Fallback 1): Google Flow web page (studio/flow_driver.js)
    Tier 3 (Fallback 2): Vertex AI Omni Flash API (tools/omni_generator.py)
    """
    if not shutil.which("ffprobe"):
        print("[!] ffprobe is required before browser/API generation; no generation was started.")
        return False
    manifest_file = resolve_manifest_file(manifest_path)
    manifest = load_manifest(manifest_file)
    project_dir = os.path.dirname(manifest_file) if os.path.isfile(manifest_file) else manifest_file
    from studio.channel_config import get_channel_config
    publish_cfg = manifest.publish or {}
    channel_cfg = get_channel_config(str(publish_cfg.get("profile") or "")) or {}
    requested_profile = canonical_account(str(
        publish_cfg.get("generation_profile") or channel_cfg.get("donut_generation_profile") or ""
    ))
    if requested_profile:
        print(f"[*] Generation resource is restricted to {requested_profile}; no account rotation.")
    video_shots = manifest.video_shots()
    image_shots = manifest.image_shots()

    if not video_shots:
        print(f"[!] {os.path.basename(manifest_file)} has no video shots "
              f"({len(image_shots)} image shot(s)); nothing for video generator to render.")
        print("[!] Image shots are rendered locally: run `python3 -m studio animate <project>`.")
        return False

    video_ids = [s.id for s in video_shots]
    target_clips = list(video_ids)
    if clips:
        wanted = [int(c) for c in clips]
        image_ids = {s.id for s in image_shots}
        skipped = [c for c in wanted if c in image_ids]
        unknown = [c for c in wanted if c not in video_ids and c not in image_ids]
        if skipped:
            print(f"[!] shot(s) {skipped} are image shots; use `studio animate --clips` for them")
        if unknown:
            print(f"[!] shot(s) {unknown} do not exist in the manifest")
        target_clips = [c for c in wanted if c in video_ids]
        if not target_clips:
            print("[!] no video shots left to generate after filtering")
            return False
    elif image_shots:
        print(f"[*] {len(image_shots)} image shot(s) skipped; generating {len(video_ids)} video shot(s)")

    is_360p = bool(
        manifest.native_resolution
        and len(manifest.native_resolution) >= 2
        and min(int(manifest.native_resolution[0]), int(manifest.native_resolution[1])) == 360
    )
    is_vertical = str(getattr(manifest, "aspect_ratio", getattr(manifest, "aspect", ""))).strip() in ("9:16", "portrait", "vertical")
    vids_resolution = "720p" if is_vertical else "1080p"

    durations = {shot.id: shot.duration_sec for shot in video_shots}

    def get_missing_clips(needed: List[int]) -> List[int]:
        return [cid for cid in needed
                if not valid_generated_clip(project_dir, cid, durations[cid])]

    missing_clips = get_missing_clips(target_clips)
    if not missing_clips:
        print(f"[*] All {len(target_clips)} requested video clip(s) already exist on disk.")
        return True

    engine_mode = (engine or "auto").strip().lower()
    if engine_mode not in ("auto", "vids", "flow", "api"):
        raise ValueError(f"Unsupported generation engine: {engine!r}")
    if engine_mode == "api":
        return run_api_generation(manifest_file, clips=missing_clips)

    # =========================================================================
    # Case A: User explicitly provided a CDP port (--port N)
    # =========================================================================
    if port is not None:
        if engine_mode in ("auto", "vids"):
            print("\n" + "=" * 65)
            print(f"   [TIER 1: PRIMARY] GOOGLE VIDS OMNI ON EXPLICIT PORT {port}")
            print("=" * 65)
            if port_allows_service(port, "vids", requested_profile) and check_vids_cdp_available(port):
                exit_code, is_risk, is_quota = execute_vids_driver(
                    manifest_file, missing_clips, port, resolution=vids_resolution
                )
                missing_clips = get_missing_clips(target_clips)
                if not missing_clips:
                    print("\n[*] All video clips completed successfully via Tier 1 (Google Vids Omni)!")
                    return True
                print(f"[!] Tier 1 (Google Vids Omni) on port {port} left {len(missing_clips)} clip(s) unrendered (exit={exit_code}, risk={is_risk}, quota={is_quota}).")
            else:
                print(f"[!] CDP port {port} has no verified identity/capability for Tier 1 (Google Vids Omni).")

            if engine_mode == "vids":
                return len(get_missing_clips(target_clips)) == 0

        if engine_mode in ("auto", "flow"):
            missing_clips = get_missing_clips(target_clips)
            print("\n" + "=" * 65)
            print(f"   [TIER 2: FALLBACK 1] GOOGLE FLOW ON PORT {port}")
            print("=" * 65)
            if port_allows_service(port, "flow", requested_profile) and check_cdp_available(port):
                exit_code, is_risk, is_credit = execute_flow_driver(
                    manifest_file, missing_clips, port, native_360p=is_360p
                )
                missing_clips = get_missing_clips(target_clips)
                if not missing_clips:
                    print("\n[*] All video clips completed successfully via Tier 2 (Google Flow)!")
                    return True
                print(f"[!] Tier 2 (Google Flow) on port {port} left {len(missing_clips)} clip(s) unrendered (exit={exit_code}, risk={is_risk}, credit={is_credit}).")
            else:
                print(f"[!] No permitted Google Flow resource/tab detected on 127.0.0.1:{port}.")

            if engine_mode == "flow":
                return len(get_missing_clips(target_clips)) == 0

        missing_clips = get_missing_clips(target_clips)
        if not missing_clips:
            return True
        if os.environ.get("ALLOW_OMNI_API_FALLBACK") == "1":
            print(f"[*] Proceeding to Tier 3 (Vertex AI Omni Flash API) for remaining {len(missing_clips)} clip(s)...")
            return run_api_generation(manifest_file, clips=missing_clips)
        print(f"[!] Browser tiers incomplete on port {port} ({len(missing_clips)} clip(s) remain: {missing_clips}). Tier 3 API fallback is disabled by default (use --engine api or ALLOW_OMNI_API_FALLBACK=1 if authorized).")
        return False

    # =========================================================================
    # Case B: Automatic 3-Tier Waterfall (single account)
    # =========================================================================

    # -------------------------------------------------------------------------
    # TIER 1 (PRIMARY): Google Vids Omni
    # -------------------------------------------------------------------------
    if engine_mode in ("auto", "vids"):
        print("\n" + "=" * 65)
        print("   [TIER 1: PRIMARY] GOOGLE VIDS OMNI")
        print("=" * 65)
        vids_candidates = get_active_vids_accounts(verbose=True, requested_account=requested_profile)
        if vids_candidates:
            print("\n=== GOOGLE VIDS ACCOUNT ===")
            for idx, acc in enumerate(vids_candidates, 1):
                print(f"  {idx}. {acc['account']} (port {acc['port']}, status={acc['status']})")
            print("=" * 65 + "\n")

            for candidate in vids_candidates:
                missing_clips = get_missing_clips(target_clips)
                if not missing_clips:
                    print("\n[*] All video clips successfully generated via Tier 1 (Google Vids Omni)!")
                    return True

                acc_name = candidate["account"]
                acc_port = candidate["port"]
                print(f"\n>>> [Tier 1: Vids Omni] Dispatching {len(missing_clips)} clip(s) {missing_clips} to: {acc_name} (port {acc_port})")
                exit_code, is_risk, is_quota = execute_vids_driver(
                    manifest_file, missing_clips, acc_port, resolution=vids_resolution
                )

                missing_clips = get_missing_clips(target_clips)
                if not missing_clips:
                    print(f"\n[*] All video clips successfully generated via Tier 1 (Google Vids Omni) using {acc_name}!")
                    return True

                if is_quota:
                    print(f"\n[!] Vids account {acc_name} reported quota/limit notice. Stopping this tier.")
                    continue
                if is_risk:
                    print(f"\n[!] Risk/policy notice on Vids account {acc_name}. Falling back...")
                    continue

                print(f"[!] Vids account {acc_name} exited (code {exit_code}) with {len(missing_clips)} clip(s) remaining.")
        else:
            print("[!] No active Donut CDP ports available for Tier 1 (Google Vids Omni).")

        if engine_mode == "vids":
            return len(get_missing_clips(target_clips)) == 0

    # -------------------------------------------------------------------------
    # TIER 2 (FALLBACK 1): Google Flow
    # -------------------------------------------------------------------------
    missing_clips = get_missing_clips(target_clips)
    if not missing_clips:
        return True

    if engine_mode in ("auto", "flow"):
        print("\n" + "=" * 65)
        print("   [TIER 2: FALLBACK 1] GOOGLE FLOW")
        print("=" * 65)
        ranked = get_ranked_flow_accounts(verbose=True, requested_account=requested_profile)

        print("\n=== FLOW ACCOUNT ===")
        for idx, acc in enumerate(ranked, 1):
            print(f"  {idx}. {acc['account']}: {acc['credits']} credits (port {acc['port']}, status={acc['status']})")
        print("=" * 65 + "\n")

        candidates = [a for a in ranked if a.get("port") and a.get("status") == "active" and (a.get("credits") or 0) > 0]

        if not candidates:
            print("[!] No Google Flow accounts have positive credits or an active Flow tab.")
        else:
            for candidate in candidates:
                missing_clips = get_missing_clips(target_clips)
                if not missing_clips:
                    print("\n[*] All video clips successfully generated!")
                    return True

                acc_name = candidate["account"]
                acc_port = candidate["port"]
                acc_credits = candidate["credits"]
                print(f"\n>>> [Tier 2: Flow] Dispatching {len(missing_clips)} clip(s) {missing_clips} to: {acc_name} ({acc_credits} credits, port {acc_port})")

                exit_code, is_risk, is_credit = execute_flow_driver(manifest_file, missing_clips, acc_port, native_360p=is_360p)

                if is_risk:
                    print(f"\n[!] CRITICAL: Risk control / policy error detected on Flow account {acc_name}!")
                    print("[!] Halting browser Flow automation to protect account standing.")
                    break

                if is_credit:
                    print(f"\n[!] Flow account {acc_name} reported insufficient / exhausted credits.")
                    print("[*] No other account is configured; stopping this tier.")
                    continue

                missing_clips = get_missing_clips(target_clips)
                if not missing_clips:
                    print(f"\n[*] All video clips successfully generated using Flow account {acc_name}!")
                    return True

                print(f"[!] Flow account {acc_name} finished attempt (exit code {exit_code}); {len(missing_clips)} clip(s) still remaining.")

        if engine_mode == "flow":
            return len(get_missing_clips(target_clips)) == 0

    # -------------------------------------------------------------------------
    # TIER 3 (FALLBACK 2): Vertex AI Omni Flash API (Requires Explicit Opt-In)
    # -------------------------------------------------------------------------
    missing_clips = get_missing_clips(target_clips)
    if not missing_clips:
        return True

    if os.environ.get("ALLOW_OMNI_API_FALLBACK") == "1":
        print(f"\n[!] Browser tiers incomplete ({len(missing_clips)} clip(s) remain: {missing_clips}).")
        print("[*] Switching to Tier 3 (Vertex AI Omni Flash API) to complete project generation...")
        return run_api_generation(manifest_file, clips=missing_clips)

    print(f"\n[!] Browser tiers incomplete ({len(missing_clips)} clip(s) remain: {missing_clips}).")
    print("[!] Tier 3 Vertex AI API fallback is locked by default (re-run `studio generate --engine api` or set ALLOW_OMNI_API_FALLBACK=1 if authorized).")
    return False
