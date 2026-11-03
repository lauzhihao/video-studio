"""
pipeline.py - End-to-end assembly on the unified manifest (both engines).

    sr      -> image source size/SR gate (pure image projects)
    animate -> fresh image clips, validate every clip
    sr      -> verified video SR base (pure video projects)
    stitch  -> out/final_stitched.mp4          (image shots are re-rendered first when a clip is missing or
                                                no longer matches the manifest; every clip is probed for drift)
    cards   -> out/subtitle_cards.json + SRT    (when Whisper word timings exist; else one legacy card per shot)
    master  -> out/master_audio.wav             (when the manifest voiceover exists)
    burn    -> out/final_1080p_en.mp4           (input: verified transition output, or verified video SR master; cards and audio come from
                                                this run, never from leftover files)
    qa      -> out/qa_report.json               (studio/qa.py; a fixable failure re-runs this run's master and
                                                burn once, anything else stops before the publish package)
    publish -> publish/ package + tiktok caption

Every step reads the project through studio.manifest.load_manifest; nothing here
opens plan.json or storyboard.json directly. --no-burn returns an intermediate
render only, skips final QA and does not build a publish package.
"""

import os
from typing import Any, Dict, List, Optional

from studio.manifest import (
    Manifest,
    load_manifest,
    find_clip_video,
    resolve_asset_path,
    shots_to_legacy_subtitles,
)
from studio.stitcher import stitch_project
from studio.super_resolution import SRConfig, probe_video, run_super_resolution
from studio.subtitle_cards import (
    DEFAULT_CARDS_FILE,
    build_cards,
    card_stats,
    card_warnings,
    resolve_whisper_path,
    save_cards,
    validate_cards,
)
from studio.subtitles import (
    DEFAULT_MASTER_AUDIO,
    DEFAULT_SRT_OUTPUT,
    DEFAULT_STYLE_ID,
    burn_project,
    cards_to_srt,
    generate_srt_files,
    probe_media,
    choose_burn_input,
)
from studio.mastering import master_project
from studio.timing import CLIP_TOLERANCE_SEC, validate_clip_durations
from studio.image_animator import animate_project
from studio.publish import PUBLISH_DIR, build_publish_package
from studio.qa import run_qa
from studio.seo import TIKTOK_FILE, generate_tiktok_caption


def build_subtitle_cards(
    manifest: Manifest,
    project_dir: str,
    *,
    whisper: Optional[str] = None,
    use_script: bool = True,
    style: str = DEFAULT_STYLE_ID,
    lead_in_sec: Optional[float] = None,
    out_path: Optional[str] = None,
    srt: bool = True,
    **split_kwargs: Any,
) -> Dict[str, Any]:
    """Whisper cards when word timings exist, legacy one-card-per-shot SRT otherwise.

    Returns ``{"mode": "whisper"|"legacy", "cards": path|None, "srt": path|None,
    "n_cards": int, "problems": [..], "warnings": [..], "srt_files": {...}|None,
    "legacy_subtitles": [..]|None}`` (the per-shot items of legacy mode, so a
    caller can burn exactly what was exported)."""
    project_dir = os.path.abspath(project_dir)
    out_dir = os.path.join(project_dir, "out")
    os.makedirs(out_dir, exist_ok=True)
    result: Dict[str, Any] = {"mode": "legacy", "cards": None, "srt": None, "n_cards": 0,
                              "problems": [], "srt_files": None, "legacy_subtitles": None}

    try:
        whisper_path = resolve_whisper_path(manifest, project_dir, whisper)
    except FileNotFoundError as exc:
        whisper_path = None
        if whisper:
            raise
        print(f"[!] {exc}")

    if whisper_path:
        cards = build_cards(manifest, project_dir, whisper_path=whisper_path, use_script=use_script,
                            style_id=style, lead_in_sec=lead_in_sec, **split_kwargs)
        cards_path = out_path if out_path and os.path.isabs(out_path) else os.path.join(project_dir, out_path or DEFAULT_CARDS_FILE)
        save_cards(cards, cards_path)
        stats = card_stats(cards) if cards else {}
        if stats:
            print(f"[*] cards: {stats.get('count')} cards, max {stats.get('chars_max')} chars, "
                  f"{stats.get('single_word_cards')} single-word, {stats.get('ghost_cards')} ghost, "
                  f"span {stats.get('first_start')}..{stats.get('last_end')}s")
        problems = validate_cards(cards)
        for p in problems[:5]:
            print(f"[!] {p}")
        warnings = card_warnings(cards)
        for w in warnings[:5]:
            print(f"[!] warning: {w}")
        result.update(mode="whisper", cards=cards_path, n_cards=len(cards), problems=problems, warnings=warnings)
        if srt:
            result["srt"] = cards_to_srt(cards, os.path.join(project_dir, DEFAULT_SRT_OUTPUT))
        return result

    print("[*] no Whisper word timings; exporting one legacy subtitle card per shot")
    subs = shots_to_legacy_subtitles(manifest)
    files = generate_srt_files(subs, out_dir)
    result.update(mode="legacy", n_cards=len(subs), srt=files.get("en"), srt_files=files,
                  legacy_subtitles=subs)
    return result


def _check_clip_drift(manifest: Manifest, project_dir: str) -> List[Dict[str, Any]]:
    """ffprobe every shot's clip against its declared duration (``timing.validate_clip_durations``).

    Missing clips are left to the stitcher, which names them with an engine hint.
    A clip whose length differs from the manifest aborts the run: the total can
    still add up while narration, cards and SRT land on the wrong picture."""
    rows = validate_clip_durations(manifest, project_dir)
    drifted = [r for r in rows if r["actual"] is not None and not r["ok"]]
    for r in drifted:
        print(f"[!] shot {r['id']}: clip is {r['actual']:.3f}s, manifest says {r['declared']:.3f}s ({r['msg']})")
    if drifted:
        ids = [r["id"] for r in drifted]
        kinds = {s.asset_type for s in manifest.clips if s.id in set(ids)}
        if kinds == {"image"}:
            hint = "run `studio animate` (or drop --no-animate) so the clips follow the manifest"
        else:
            hint = "re-time with `studio timing --validate-clips` or regenerate those shots"
        raise RuntimeError(f"{len(drifted)} clip(s) no longer match the manifest timeline: {ids}; {hint}")
    return rows


def _choose_burn_input(manifest: Manifest, project_dir: str, stitched_file: str) -> str:
    """Share freshness and transition provenance checks with standalone burn."""
    return choose_burn_input(manifest, project_dir, stitched_file)


def _check_native_mixed_inputs(manifest: Manifest, project_dir: str) -> Dict[str, Any]:
    """Read-only native-size gate for existing, no-transition mixed projects.

    This path performs no automatic mixed-media SR and never interpolates a
    deficient source into an apparently compliant final canvas.
    """
    from PIL import Image

    if any(shot.transition_out for shot in manifest.clips):
        raise RuntimeError("mixed image/video projects cannot use transitions")
    target = tuple(int(value) for value in manifest.resolution)
    rows: List[Dict[str, Any]] = []
    for shot in manifest.clips:
        if shot.is_image:
            if shot.is_code:
                rows.append({"id": shot.id, "kind": "image", "native_code_render": True})
                continue
            path = resolve_asset_path(project_dir, shot.image_file)
            try:
                with Image.open(path) as image:
                    image.load()
                    size = image.size
            except (OSError, ValueError) as error:
                raise RuntimeError(f"mixed shot {shot.id}: image source is missing/invalid; prepare the source manually") from error
            if size[0] < target[0] or size[1] < target[1]:
                raise RuntimeError(f"mixed shot {shot.id}: image {size} is below target {target}; prepare it manually before pipeline")
            rows.append({"id": shot.id, "kind": "image", "width": size[0], "height": size[1]})
        else:
            path = find_clip_video(project_dir, shot.id)
            if not path:
                raise RuntimeError(f"mixed shot {shot.id}: video clip missing; prepare it manually before pipeline")
            info = probe_video(path, count_frames=True)
            if ((info["w"], info["h"]) != target or info["fps"] <= 0
                    or abs(info["fps"] - manifest.fps) > 0.001 or info["frames"] <= 0
                    or abs(info["frames"] / info["fps"] - shot.duration_sec) > CLIP_TOLERANCE_SEC):
                raise RuntimeError(f"mixed shot {shot.id}: video must already match target size/fps and duration; prepare it manually before pipeline")
            rows.append({"id": shot.id, "kind": "video", "width": info["w"], "height": info["h"], "fps": info["fps"]})
    return {"status": "native_mixed_gate_passed", "upscale_needed": False, "shots": rows}


def run_project_pipeline(
    project_dir: str,
    *,
    burn_subs: bool = True,
    generate_srt: bool = True,
    generate_seo: bool = True,
    style: str = DEFAULT_STYLE_ID,
    master: bool = True,
    sfx: Optional[str] = "auto",
    whisper: Optional[str] = None,
    use_script: bool = True,
    animate: bool = True,
    workers: int = 4,
    publish_profile: Optional[str] = None,
    thumbnail: Optional[str] = None,
) -> Dict[str, Any]:
    """Image SR -> animate / validate clips -> video SR -> stitch -> cards -> master -> burn -> QA -> publish package; no-burn stops at intermediate output."""
    project_dir = os.path.abspath(project_dir)
    manifest = load_manifest(project_dir)
    out_dir = os.path.join(project_dir, "out")
    os.makedirs(out_dir, exist_ok=True)

    print("\n=======================================================")
    print(f"[*] Starting Studio Pipeline for: {manifest.title or manifest.project_slug}")
    print(f"[*] Manifest: {manifest.source_file} ({manifest.source_format}, {manifest.asset_type}, "
          f"{len(manifest.clips)} shots, timing={manifest.timing_source})")
    print(f"[*] Directory: {project_dir}")
    print("=======================================================\n")

    problems = manifest.validate()
    for p in problems[:10]:
        print(f"[!] manifest: {p}")

    results: Dict[str, Any] = {"manifest": manifest.source_file, "final_video": None, "ready_for_review": False}
    total_steps = 6

    # 1. Source image SR precedes animation; the gate repoints image_file in the
    #    saved manifest, so reload before animating or exporting subtitles.
    if manifest.image_shots() and manifest.video_shots():
        results["native_mixed_gate"] = _check_native_mixed_inputs(manifest, project_dir)
        print("[*] Native mixed gate passed; no upscale needed or performed.")
    elif manifest.asset_type == "image" and not manifest.video_shots():
        results["super_resolution"] = run_super_resolution(manifest, project_dir, SRConfig())["result"]
        manifest = load_manifest(project_dir)

    # 1. Stitch. Image shots pass through the animator after the image size gate: a clip that is missing or
    #    that no longer matches the manifest (duration after `studio timing`, size, fps)
    #    is rendered again, a matching one is kept (one ffprobe per clip). Every clip is
    #    then checked for drift against its declared duration before the concat.
    print(f"[1/{total_steps}] Stitching shots...")
    if animate and manifest.image_shots():
        rendered = animate_project(manifest, project_dir, workers=workers)
        failed = [r["id"] for r in rendered if not r["ok"]]
        if failed:
            raise RuntimeError(f"image shots failed to render: {failed}")
        refreshed = [r["path"] for r in rendered if not r.get("cached")]
        results["animated"] = refreshed
        if refreshed:
            print(f"[*] {len(refreshed)} image clip(s) rendered or refreshed, "
                  f"{len(rendered) - len(refreshed)} already matched the manifest")
    results["clip_validation"] = _check_clip_drift(manifest, project_dir)
    if manifest.asset_type == "video" and not manifest.image_shots():
        results["super_resolution"] = run_super_resolution(manifest, project_dir, SRConfig())["result"]
    stitched_file = stitch_project(project_dir)
    results["stitched_video"] = stitched_file

    # 2. Subtitle cards / SRT
    print(f"\n[2/{total_steps}] Subtitle cards...")
    cards_info = build_subtitle_cards(manifest, project_dir, whisper=whisper, use_script=use_script,
                                      style=style, srt=generate_srt)
    results["cards"] = cards_info.get("cards")
    results["srt"] = cards_info.get("srt")
    results["subtitle_mode"] = cards_info.get("mode")

    # 3. Master audio
    print(f"\n[3/{total_steps}] Audio master...")
    vo_rel = str((manifest.audio or {}).get("voiceover") or "")
    vo_path = resolve_asset_path(project_dir, vo_rel) if vo_rel else ""
    if master and vo_path and os.path.isfile(vo_path):
        mastered = master_project(project_dir, sfx=sfx)
        results["master_audio"] = mastered["out"]
        results["master_verify"] = mastered.get("verify")
    elif master:
        print(f"[!] voiceover not found (manifest.audio.voiceover={vo_rel!r}); skipping the master, "
              f"the burn keeps the source audio track")
    else:
        print("[*] master disabled")

    # 4. Burn: the cards this run produced (a leftover out/subtitle_cards.json is never
    #    picked up by discovery), the master this run wrote (else the source track, as
    #    --no-master promises), onto an input that matches the manifest timeline.
    print(f"\n[4/{total_steps}] Burning subtitles...")
    burn_in = _choose_burn_input(manifest, project_dir, stitched_file)
    results["burn_input"] = burn_in
    if burn_subs:
        burn_cards: Any
        if cards_info.get("mode") == "whisper":
            burn_cards = cards_info["cards"]
        else:
            burn_cards = cards_info.get("legacy_subtitles") or shots_to_legacy_subtitles(manifest)
        burn_audio = results.get("master_audio") or "none"
        if burn_audio == "none" and not probe_media(burn_in).get("has_audio"):
            print(f"[!] {os.path.relpath(burn_in, project_dir)} has no audio track and no master was produced "
                  f"this run; the final video will be silent (drop --no-master, or run `studio master` first)")
        burned = burn_project(project_dir, video_in=burn_in, cards=burn_cards, style=style,
                              audio=burn_audio, srt=False)
        results["final_video"] = burned["video_out"]
    else:
        print("[*] burn skipped (--no-burn)")
        results["intermediate_video"] = burn_in

    # 5. Machine QA (studio/qa.py). A fixable failure re-runs this run's master and burn
    #    once, with the same inputs; anything else stops before the publish package.
    print(f"\n[5/{total_steps}] Machine QA...")
    if burn_subs:
        def refix(step: str):
            if step == "master":
                if not (master and vo_path and os.path.isfile(vo_path)):
                    return False, "no voiceover to master"
                results["master_audio"] = master_project(project_dir, sfx=sfx)["out"]
            elif step == "burn":
                burn_project(project_dir, video_in=burn_in, cards=burn_cards, style=style,
                             audio=results.get("master_audio") or "none", srt=False)
            return True, "ok"
        qa = run_qa(project_dir, fixer=refix)
        results["qa"] = qa.summary
        results["qa_level"] = qa.level
        print(f"[qa] {qa.summary}")
        if qa.level == "FAIL":
            raise RuntimeError(qa.summary)
        results["ready_for_review"] = True
    else:
        results["qa"] = "SKIPPED (--no-burn: no final video produced)"
        results["qa_level"] = "SKIPPED"
        print("[*] Final QA skipped (--no-burn); intermediate output requires burn and QA before review.")

    # 6. Publish package
    print(f"\n[6/{total_steps}] Publish package...")
    if generate_seo and burn_subs:
        meta = build_publish_package(manifest, project_dir, profile=publish_profile, thumbnail=thumbnail)
        build = meta.get("_build", {})
        results["publish_dir"] = build.get("publish_dir", os.path.join(project_dir, PUBLISH_DIR))
        results["metadata"] = build.get("files", {}).get("metadata")
        results["description_youtube"] = build.get("files", {}).get("description")
        results["caption_tiktok"] = os.path.join(project_dir, PUBLISH_DIR, TIKTOK_FILE)
        generate_tiktok_caption(manifest, out_path=results["caption_tiktok"])
    else:
        print("[*] publish package skipped" + (" (--no-burn: intermediate output only)" if not burn_subs else ""))

    print("\n=======================================================")
    if burn_subs:
        print("[+] Assembly and final QA complete; ready for human review.")
        print(f"  - Final video: {results.get('final_video')}")
    else:
        print("[+] Intermediate assembly complete; final burn, QA and approval remain.")
        print(f"  - Intermediate video: {results.get('intermediate_video')}")
    if results.get("master_audio"):
        print(f"  - Master audio: {results['master_audio']}")
    print(f"  - Subtitle cards: {results.get('cards') or '(legacy SRT only)'}  SRT: {results.get('srt')}")
    print(f"  - Publish package: {results.get('publish_dir')}")
    print(f"  - TikTok caption: {results.get('caption_tiktok')}")
    print("=======================================================\n")
    return results


__all__ = ["build_subtitle_cards", "run_project_pipeline", "DEFAULT_MASTER_AUDIO"]
