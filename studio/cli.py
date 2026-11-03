"""
cli.py - Command Line Interface for video-studio (``python3 -m studio``).

Every project command resolves the project through ``studio.manifest.load_manifest``
(manifest.json > plan.json > storyboard.json). Command bodies only call the public
API of the studio modules; the flow per engine is

  video (/stickman):      init -> lint -> TTS -> timing -> generate -> pipeline
  image (/stickman-long): init -> lint -> TTS -> timing -> image assets -> pipeline
  pipeline = image animate (when needed) -> clip validation -> video SR -> stitch/transitions
             -> cards -> master -> burn -> QA -> publish package (no upload)
  after explicit approval: upload -> publish --record -> local audio/video cleanup
"""

import argparse
import json
import os
import shlex
import subprocess
import sys

from studio.probe import harvest_keywords
from studio.suggest_egress import SuggestEgressError
from studio.manifest import (
    ASSET_TYPES,
    ManifestError,
    REPO_ROOT,
    find_manifest_path,
    load_manifest,
    new_manifest,
    save_manifest,
)
from studio.generator import run_generation
from studio.stitcher import stitch_project
from studio.timing import TimingError, parse_snap_palette, run_timing
from studio.subtitle_cards import DEFAULT_CARDS_FILE, resolve_whisper_path
from studio.subtitles import DEFAULT_STYLE_ID, PRESETS as SUBTITLE_PRESETS, burn_project
from studio.image_animator import animate_project
from studio.super_resolution import SRConfig, SuperResolutionError, run_super_resolution
from studio.mastering import PRESETS as MASTER_PRESETS, master_project
from studio.seo import generate_all_metadata
from studio.publish import build_publish_package, record_publish_result, yt_cdp_steps
from studio.pipeline import build_subtitle_cards, run_project_pipeline
from studio.channel_config import get_channel_config, save_channel_config, list_channel_configs

YT_CDP_SCRIPT = os.path.join(REPO_ROOT, "tools", "yt_cdp.mjs")
DEFAULT_CLIPS = {"video": 16, "image": 40}
DEFAULT_SHOT_SEC = {"video": 8.0, "image": 15.0}


class _RetiredPublishBackupOption(argparse.Action):
    def __call__(self, parser, namespace, values, option_string=None):
        parser.error(
            f"{option_string} is retired: publishing has no cloud-backup step. "
            "Use the independent `python3 -m studio backup PROJECT` command only for an explicitly requested backup."
        )


def _ids(text):
    return [int(c.strip()) for c in text.split(",") if c.strip()] if text else None


def _cwd_path(value):
    """An existing cwd-relative path becomes absolute so the module does not re-root it
    into the project (mirrors run_timing's --cues handling); anything else is passed through
    and resolves project-relative, then repo-root relative, inside the module."""
    if value and not os.path.isabs(value) and os.path.exists(value):
        return os.path.abspath(value)
    return value


# ---------------------------------------------------------------------------
# probe / init / migrate
# ---------------------------------------------------------------------------

def cmd_probe(args):
    seeds = [s.strip() for s in args.seeds.split(",")] if args.seeds else None
    try:
        results = harvest_keywords(seeds=seeds, min_words=args.min_words)
    except SuggestEgressError as e:
        print(f"[!] {e}", file=sys.stderr)
        sys.exit(3)
    out_file = args.out or "harvested_keywords.json"
    parent_dir = os.path.dirname(os.path.abspath(out_file))
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)
    with open(out_file, "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False, indent=2)
    print(f"[+] Keywords saved to {out_file} (Total: {len(results)})")


def cmd_init(args):
    project_dir = os.path.abspath(args.project_dir)
    asset_type = args.asset_type
    if not asset_type:
        if args.aspect == "9:16":
            asset_type = "video"
        elif args.publish_profile:
            from studio.channel_config import get_channel_format
            fmt = get_channel_format(args.publish_profile)
            asset_type = "image" if fmt == "long" else "video"
        else:
            asset_type = "video"
    manifest_path = os.path.join(project_dir, "manifest.json")
    if os.path.exists(manifest_path) and not args.force:
        print(f"[!] manifest.json already exists at {manifest_path}. Use --force to overwrite.")
        sys.exit(1)
    legacy = find_manifest_path(project_dir)
    if legacy and not args.force:
        print(f"[!] {os.path.basename(legacy)} already exists in {project_dir}; "
              f"run `python3 -m studio migrate {project_dir}` to convert it, or pass --force to scaffold anew.")
        sys.exit(1)

    default_clips = 7 if (asset_type == "video" and args.aspect == "9:16") else DEFAULT_CLIPS[asset_type]
    num_clips = args.clips if args.clips is not None else default_clips
    shot_sec = args.shot_sec if args.shot_sec is not None else DEFAULT_SHOT_SEC[asset_type]
    manifest = new_manifest(
        project_slug=os.path.basename(project_dir.rstrip(os.sep)),
        title=args.topic or "",
        asset_type=asset_type,
        aspect_ratio=args.aspect,
        num_clips=num_clips,
        default_shot_sec=shot_sec,
        publish_profile=args.publish_profile or "",
        generation_profile=args.generation_profile or "",
        related_video_id=getattr(args, "related_video", "") or "",
        parent_project_slug=getattr(args, "parent_slug", "") or "",
    )
    for sub in ("clips", "out", "publish") + (("assets",) if asset_type == "image" else ()):
        os.makedirs(os.path.join(project_dir, sub), exist_ok=True)
    path = save_manifest(manifest, project_dir)

    print(f"[+] Initialized project scaffolding at {project_dir}")
    print(f"  - {os.path.basename(path)}: {num_clips} {asset_type} shots ({args.aspect}, "
          f"{manifest.resolution[0]}x{manifest.resolution[1]} master, preroll={manifest.audio.get('preroll_sec', 1.0)}s ding, "
          f"timing_source={manifest.timing_source})")
    if args.publish_profile:
        print(f"  - publish profile: {args.publish_profile}")
    if getattr(args, "related_video", None):
        print(f"  - related long video: {args.related_video}")
    if asset_type == "image":
        print("  - next: write vo_en per shot, drop assets/scene_NN.jpg, then `studio timing` with voiceover.vtt")
    else:
        print("  - next: fill prompts/vo_en, then `studio generate` (Flow) or tools/omni_generator.py")


def cmd_migrate(args):
    project_dir = os.path.abspath(args.project_dir)
    existing = os.path.join(project_dir, "manifest.json")
    if os.path.isfile(existing) and not args.force:
        manifest = load_manifest(existing)
        print(f"[*] manifest.json already exists: {existing} ({manifest.asset_type}, {len(manifest.clips)} shots); "
              f"use --force to rebuild it from the legacy file")
        return
    source = find_manifest_path(project_dir)
    if not source:
        raise ManifestError(f"No manifest.json / plan.json / storyboard.json in {project_dir}")
    if os.path.basename(source) == "manifest.json" and args.force:
        # --force on a project that already has manifest.json: rebuild from the legacy file if one exists
        for legacy_name in ("plan.json", "storyboard.json"):
            candidate = os.path.join(project_dir, legacy_name)
            if os.path.isfile(candidate):
                source = candidate
                break
    manifest = load_manifest(source)
    source_format = manifest.source_format
    problems = manifest.validate()
    written = None
    if not args.dry_run:
        written = save_manifest(manifest, project_dir)
    print(f"[*] source: {source} ({source_format}) -> asset_type={manifest.asset_type}, "
          f"timing_source={manifest.timing_source}, {len(manifest.clips)} shots, "
          f"timeline {manifest.total_duration():.3f}s")
    for p in problems[:20]:
        print(f"[!] {p}")
    if args.dry_run:
        print("[*] dry run: manifest.json not written")
        return
    print(f"[+] wrote {written} (legacy file left in place; later commands read manifest.json first)")


# ---------------------------------------------------------------------------
# generate / animate / stitch / timing / sr
# ---------------------------------------------------------------------------

def cmd_generate(args):
    project_dir = os.path.abspath(args.project_dir)
    manifest = load_manifest(project_dir)
    ok = run_generation(
        manifest.source_file,
        clips=_ids(args.clips),
        port=args.port,
        engine=getattr(args, "engine", "auto") or "auto",
    )
    if not ok:
        sys.exit(1)


def cmd_animate(args):
    project_dir = os.path.abspath(args.project_dir)
    manifest = load_manifest(project_dir)
    results = animate_project(manifest, project_dir, workers=args.workers, force=args.force, only_ids=_ids(args.clips))
    failed = [r for r in results if not r["ok"]]
    if failed:
        sys.exit(1)


def cmd_code_scene(args):
    """Check the project's code-scene shots: parameters, the time each `at` phrase is spoken,
    numbers the narration never says; --stills renders a contact sheet per shot for review."""
    from studio.code_scene import (CodeSceneError, TEMPLATE_DOCS, code_shots, render_stills,
                                   resolve_beats, validate_code_scene)
    if args.templates:
        for name, doc in TEMPLATE_DOCS.items():
            print(f"{name:12s} {doc}")
        return
    project_dir = os.path.abspath(args.project_dir)
    manifest = load_manifest(project_dir)
    manifest.recompute_timeline()
    shots = code_shots(manifest)
    wanted = _ids(args.clips)
    if wanted:
        shots = [s for s in shots if s.id in set(wanted)]
    if not shots:
        print("[*] no code-scene shots" + (f" among {wanted}" if wanted else " in this manifest"))
        return
    script = " ".join(s.vo_en for s in manifest.clips)
    failed = []
    for shot in shots:
        spec = shot.extra["code_scene"]
        errors, warnings = validate_code_scene(shot, script)
        beats = resolve_beats(manifest, project_dir, shot) if not errors else None
        if beats:
            errors += beats.errors
            warnings += beats.warnings
        print(f"\nshot {shot.id}  {spec.get('template')}  {shot.duration_sec:.2f}s"
              f"  beats: {beats.source if beats else '-'}  [{shot.text_stamp}]")
        for path, t in sorted((beats.times if beats else {}).items(), key=lambda kv: kv[1]):
            print(f"    {t:6.2f}s  {path}")
        for w in warnings:
            print(f"  [!] {w}")
        for e in errors:
            print(f"  [x] {e}")
        if errors:
            failed.append(shot.id)
            continue
        if args.stills:
            try:
                print(f"  [+] {render_stills(manifest, project_dir, shot)}")
            except CodeSceneError as exc:
                failed.append(shot.id)
                print(f"  [x] {exc}")
    print(f"\n[{'!' if failed else '+'}] {len(shots) - len(failed)}/{len(shots)} code-scene shot(s) ok"
          + (f"; fix {failed}" if failed else ""))
    if failed:
        sys.exit(1)


def cmd_stitch(args):
    project_dir = os.path.abspath(args.project_dir)
    stitch_project(project_dir, num_clips=args.clips)


def cmd_timing(args):
    project_dir = os.path.abspath(args.project_dir)
    result = run_timing(
        project_dir,
        cues_path=args.cues,
        snap_palette=parse_snap_palette(args.snap),
        head_sec=args.head,
        tail_sec=args.tail,
        min_sec=args.min_sec,
        fill_narration=not args.no_fill,
        validate_clips=args.validate_clips,
        tolerance=args.tolerance,
        dry_run=args.dry_run,
        auto_cues=not args.no_auto_cues,
        preroll=args.preroll,
    )
    if not result.get("ok"):
        sys.exit(1)


def cmd_sr(args):
    project_dir = os.path.abspath(args.project_dir)
    manifest = load_manifest(project_dir)
    cfg = SRConfig(engine=args.engine)
    if args.remote_host:
        cfg.remote_host = args.remote_host
    if args.ssh_key:
        cfg.ssh_key = args.ssh_key
    if args.model:
        cfg.model = args.model
    if args.jobs:
        cfg.jobs = args.jobs
    if args.scale:
        cfg.scale = args.scale
        cfg.auto_scale = False
    try:
        result = run_super_resolution(manifest, project_dir, cfg, force=args.force, dry_run=args.dry_run)
    except SuperResolutionError as exc:
        print(f"[!] super-resolution failed: {exc}")
        sys.exit(2)
    if result["result"] and isinstance(result["result"], str):
        print(f"[+] super-resolved master: {result['result']}")


# ---------------------------------------------------------------------------
# cards / subtitle / master / burn
# ---------------------------------------------------------------------------

def cmd_cards(args):
    project_dir = os.path.abspath(args.project_dir)
    manifest = load_manifest(project_dir)
    whisper_path = resolve_whisper_path(manifest, project_dir, _cwd_path(args.whisper))  # FileNotFoundError -> [!] exit 1
    info = build_subtitle_cards(
        manifest, project_dir,
        whisper=whisper_path,
        use_script=not args.no_script,
        style=args.style,
        lead_in_sec=args.lead_in,
        out_path=args.out,
        srt=args.srt,
        pause_split_sec=args.pause,
        max_chars=args.max_chars,
        max_punct=args.max_punct,
        merge_lead_chars=args.merge_lead,
    )
    if info["problems"]:
        print(f"[!] {len(info['problems'])} card invariant problem(s); first: {info['problems'][0]}")
        sys.exit(1)


def cmd_subtitle(args):
    """Compatibility alias: cards when Whisper timings exist, legacy SRT otherwise, then burn."""
    project_dir = os.path.abspath(args.project_dir)
    manifest = load_manifest(project_dir)
    info = build_subtitle_cards(manifest, project_dir, whisper=_cwd_path(args.whisper), use_script=not args.no_script,
                                style=args.style, srt=True)
    if args.srt_only:
        return
    cards = info["cards"] if info["mode"] == "whisper" else info["legacy_subtitles"]
    audio = args.audio if (args.audio or "").lower() in ("auto", "none") else _cwd_path(args.audio)
    result = burn_project(project_dir, cards=cards, style=args.style, audio=audio, srt=False)
    print(f"[+] burn done: {result['video_out']} ({result['n_cards']} cards, style={result['style']}, "
          f"mode={info['mode']}, audio={result['audio'] or 'source track'})")


def cmd_master(args):
    project_dir = os.path.abspath(args.project_dir)
    if args.bgm is None:
        try:
            from studio.bgm import recommend_bgm, apply_bgm_to_manifest
            rec = recommend_bgm(project_dir)
            cur = rec.get("current_bgm") or ""
            if not rec.get("is_compliant"):
                print(f"[!] Warning: Current project BGM '{cur}' is uncertified or banned.")
                print(f"[*] Automatically enforcing official copyright-safe BGM: {rec['recommended_name']} ({rec['recommended_file']})")
                apply_bgm_to_manifest(project_dir)
        except Exception:
            pass

    result = master_project(
        project_dir,
        vo=args.vo,
        bgm=args.bgm,
        sfx=args.sfx,
        accents=args.accents,
        preset=args.preset,
        duration=args.duration,
        out=args.out,
        strict=args.strict,
        bgm_delay=getattr(args, "bgm_delay", None),
        bgm_fade_in=getattr(args, "bgm_fade_in", None),
        bgm_gain=getattr(args, "bgm_gain", None),
    )
    v = result["verify"]
    print(f"[+] Master WAV: {result['out']}  preset={result['preset_name']}  "
          f"I={v['integrated_lufs']} LUFS  TP={v['true_peak_dbtp']} dBTP  within_target={v.get('within_target')}")


def cmd_bgm(args):
    from studio.bgm import recommend_bgm, format_decision_matrix, apply_bgm_to_manifest
    project_dir = os.path.abspath(args.project_dir)
    if getattr(args, "set", None):
        applied = apply_bgm_to_manifest(project_dir, args.set)
        print(f"[+] Applied official BGM '{applied}' to {project_dir}/manifest.json\n")
    elif args.apply or not recommend_bgm(project_dir).get("is_compliant"):
        applied = apply_bgm_to_manifest(project_dir)
        print(f"[+] Enforced official copyright-safe BGM '{applied}' in {project_dir}/manifest.json\n")
    rec = recommend_bgm(project_dir)
    print(format_decision_matrix(rec))




def cmd_sfx(args):
    from studio.sfx_engine import build_project_accents, format_plan
    data = build_project_accents(os.path.abspath(args.project_dir), events_path=_cwd_path(args.events),
                                 write=not args.dry_run)
    print(format_plan(data))
    if not args.dry_run:
        print(f"[+] events: {data.get('events_file')}  accent layer: {data.get('wav') or '(nothing to mix)'}")


def cmd_burn(args):
    audio = args.audio if (args.audio or "").lower() in ("auto", "none") else _cwd_path(args.audio)
    result = burn_project(
        os.path.abspath(args.project_dir),
        video_in=_cwd_path(args.video_in),
        video_out=args.video_out,
        cards=_cwd_path(args.cards),
        style=args.style,
        audio=audio,
        crf=args.crf,
        preset=args.preset,
        srt=not args.no_srt,
        width=args.width,
        height=args.height,
        allow_published=getattr(args, "allow_published", False),
    )
    print(f"[+] burn done: {result['video_out']} ({result['n_cards']} cards, style={result['style']}, "
          f"audio={result['audio'] or 'source track'}, srt={result['srt']})")


def cmd_qa(args):
    """Machine QA; exit 0 = pass (warnings allowed), 1 = needs the Operator."""
    from studio.qa import run_qa
    res = run_qa(os.path.abspath(args.project_dir), video=_cwd_path(args.video), autofix=not args.no_fix)
    for c in res.checks:
        print(f"[{ {'PASS': '✓', 'WARN': '!', 'FAIL': '✗'}[c.level] }] {c.id:<10} {c.detail}")
    print(res.summary)
    sys.exit(1 if res.level == "FAIL" else 0)


# ---------------------------------------------------------------------------
# seo / publish / pipeline / channel / ytcdp
# ---------------------------------------------------------------------------

def cmd_seo(args):
    project_dir = os.path.abspath(args.project_dir)
    paths = generate_all_metadata(project_dir)
    print(f"[+] publish copy: {paths['youtube']} | {paths['tiktok']}")


def cmd_thumb_check(args):
    target = os.path.abspath(args.project_dir)
    from studio.thumbnail_check import inspect_thumbnail, fix_thumbnail

    thumb_path = args.thumbnail
    if not thumb_path:
        if os.path.isfile(target):
            thumb_path = target
        else:
            candidates = [
                os.path.join(target, "publish", "thumbnail.jpg"),
                os.path.join(target, "covers", "cover_final.jpg"),
                os.path.join(target, "covers", "cover_A.jpg"),
                os.path.join(target, "assets", "covers", "cover_final.jpg"),
            ]
            for c in candidates:
                if os.path.isfile(c):
                    thumb_path = c
                    break
    if not thumb_path or not os.path.isfile(thumb_path):
        print(f"[!] No thumbnail found in {target}. Pass --thumbnail <path>", file=sys.stderr)
        sys.exit(1)

    result = inspect_thumbnail(thumb_path)
    print(f"[*] Thumbnail QA Inspection: {thumb_path}")
    m = result.metrics
    print(f"    Resolution: {m.get('width')}x{m.get('height')} (Aspect: {m.get('aspect_ratio')}:1)")
    print(f"    Size: {m.get('file_size_mb')}MB ({m.get('file_bytes')} bytes)")
    print(f"    Encoding: {m.get('format')} ({m.get('mode')})")
    print(f"    Badge Zone Edge Energy: {m.get('badge_zone_edge_energy')} (threshold <= 16.0)")
    print(f"    RMS Contrast: {m.get('rms_contrast')}, Dynamic Range: {m.get('dynamic_range')}/255")

    if result.errors:
        print("[!] ERRORS:")
        for e in result.errors:
            print(f"    - {e}")
    if result.warnings:
        print("[!] WARNINGS:")
        for w in result.warnings:
            print(f"    - {w}")

    if result.passed and not result.warnings:
        print("[+] Thumbnail QA: PASS (All checks clean)")
    elif result.passed:
        print("[*] Thumbnail QA: PASS with warnings")
    else:
        print("[!] Thumbnail QA: FAIL")

    if args.fix and (not result.passed or result.warnings):
        out_target = args.out or thumb_path
        fixed_path, fixes = fix_thumbnail(thumb_path, out_path=out_target)
        print(f"[+] Fixed and saved to: {fixed_path}")
        for fix in fixes:
            print(f"    - {fix}")

    if args.strict and not result.passed:
        sys.exit(1)


def cmd_publish(args):
    project_dir = os.path.abspath(args.project_dir)
    if args.record:
        video_id, video_url = args.record
        purge_videos = not getattr(args, "keep_videos", False)
        record_publish_result(
            project_dir,
            video_id=video_id,
            video_url=video_url,
            channel={},
            notes=args.notes,
            purge_videos=purge_videos,
        )
        return
    manifest = load_manifest(project_dir)
    kwargs = dict(
        title=args.title,
        thumbnail=args.thumbnail,
        profile=args.profile,
        primary_query=args.primary_query,
        secondary_queries=args.secondary_queries,
        schedule=args.schedule,
        related_video=getattr(args, "related_video", None),
        overwrite=args.overwrite,
        fix_thumbnail=getattr(args, "fix_thumbnail", False),
        auto_expand_tags=not getattr(args, "no_expand_tags", False),
    )

    if args.print_steps:
        # Keep stdout clean for the step list (it is meant to be piped into a
        # shell or a file); the package build log goes to stderr.
        import contextlib
        with contextlib.redirect_stdout(sys.stderr):
            build_publish_package(manifest, project_dir, **kwargs)
        for line in yt_cdp_steps(project_dir, port=args.port):
            print(line)
    else:
        build_publish_package(manifest, project_dir, **kwargs)


def cmd_backup(args):
    project_dir = os.path.abspath(args.project_dir)
    from studio.backup import backup_and_cleanup_project
    res = backup_and_cleanup_project(
        project_dir,
        purge_videos=not getattr(args, "keep_videos", False),
        remote=getattr(args, "remote", "gdrive"),
        dry_run=getattr(args, "dry_run", False),
    )
    print("\n[+] Backup summary:")
    print(json.dumps(res, ensure_ascii=False, indent=2))


def cmd_pipeline(args):
    run_project_pipeline(
        os.path.abspath(args.project_dir),
        burn_subs=not args.no_burn,
        style=args.style,
        master=not args.no_master,
        sfx=args.sfx,
        whisper=args.whisper,
        use_script=not args.no_script,
        animate=not args.no_animate,
        workers=args.workers,
        publish_profile=args.profile,
        thumbnail=args.thumbnail,
        generate_seo=not args.no_publish,
    )


def cmd_sfx_register(args):
    from studio.sfx_engine import register_sound
    from studio.sfx_engine import OPERATOR_ORIGINAL
    entry = register_sound(args.name, args.file, source_url=args.source_url,
                           license=OPERATOR_ORIGINAL if args.own else args.license, author=args.author)
    print(json.dumps({args.name: entry}, ensure_ascii=False, indent=2))


def cmd_daily(args):
    from studio.daily_status import daily_status, format_daily
    board = daily_status(args.date)
    print(json.dumps(board, ensure_ascii=False, indent=2) if args.json else format_daily(board))


def cmd_x_draft(args):
    """X Article draft for a published project (reference/x-drafts.md).

    The module stops at the Kaitox relay on purpose: it never opens a browser,
    touches the extension, or publishes. A ``pending`` state means the draft was
    handed over locally, not that anything reached X.
    """
    from studio.x_draft import (
        XDraftError,
        prepare_project,
        push_project,
        status_project,
        validate_project,
    )

    scenes = None
    raw = getattr(args, "scenes", None)
    if raw:
        scenes = [s.strip() for s in raw.replace(";", ",").split(",") if s.strip()]

    try:
        if args.action == "prepare":
            result = prepare_project(args.project_dir, scenes)
        elif args.action == "validate":
            result = validate_project(args.project_dir)
        elif args.action == "push":
            result = push_project(args.project_dir)
        elif args.action == "publish":
            from studio.x_draft import publish_project
            result = publish_project(
                args.project_dir,
                timeout=getattr(args, "timeout", 120.0),
                cdp_port=getattr(args, "port", None),
            )
        else:
            result = status_project(args.project_dir)
    except XDraftError as exc:
        print(f"[!] x-draft {args.action}: {exc}", file=sys.stderr)
        sys.exit(1)

    if getattr(args, "json", False):
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return

    # x_draft.py prints nothing itself, so a readable summary belongs here.
    if args.action == "prepare":
        picked = result.get("scenes") or []
        print(f"[+] x-draft prepare: {len(picked)} scene(s) -> publish/x/assets/")
        for sc in picked:
            print(f"    scene {sc.get('scene_id')}: {sc.get('asset_file')}"
                  f"  ({sc.get('width')}x{sc.get('height')} from {sc.get('asset_source')})")
        print("    write publish/x/article.md next; prepare does not author copy")
    elif args.action == "validate":
        print(f"[+] x-draft validate: {result.get('title')}")
        print(f"    images {len(result.get('image_relatives') or [])}"
              f"  youtube {result.get('youtube_short_url')}")
    elif args.action == "push":
        tgt = result.get("target") or {}
        print(f"[+] x-draft push: draft_id={result.get('draft_id')}")
        print(f"    delivery={result.get('delivery_status')} relay={result.get('relay_status')}")
        print(f"    target {tgt.get('handle')} (donut profile {tgt.get('donut_profile')})")
        print("    a pending relay means handed over locally, not published to X")
    elif args.action == "publish":
        print(f"[+] x-draft publish: rest_id={result.get('rest_id')}")
        print(f"    status={result.get('x_public_status')} url={result.get('article_url')}")
        if result.get("evidence_screenshot"):
            print(f"    screenshot: {result.get('evidence_screenshot')}")
    else:
        tgt = result.get("target") or {}
        print(f"[*] x-draft status: draft_id={result.get('draft_id')}")
        print(f"    delivery={result.get('delivery_status')} relay={result.get('relay_status')}"
              f" x_public={result.get('x_public_status')}")
        print(f"    target {tgt.get('handle')}  youtube {result.get('youtube_short_url')}")



def cmd_zh_slop(args):
    """AI 腔风险检查（中文），见 studio/zh_slop.py。

    只用于 X Article 正文。规约文档里用句中加粗标注硬性要求是正当用法，
    拿这把尺子去量文档会得到无意义的高分。
    """
    from studio.zh_slop import analyze_path

    result = analyze_path(args.path)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"{result['score']}/100 [{result['verdict']}]  {result['cjk_chars']} 中文字"
              f"  {result['conclusion']}")
        for sig in result["signals"][:4]:
            print(f"  {sig['name']:<22} {sig['value']:.2f} x {sig['weight']:.2f}  {sig['note']}")
        for h in result["hard_failures"]:
            print(f"  [硬缺陷] {h}")
    if args.strict and (result["hard_failures"] or result["score"] >= args.max_score):
        sys.exit(1)


def cmd_channel(args):
    if args.list:
        configs = list_channel_configs()
        print(f"[+] Found {len(configs)} registered channel configurations:")
        for c in configs:
            donut_str = c.get('donut_publish_profile') or '(Not set)'
            fmt_str = str(c.get('format') or 'standard').upper()
            print(f"  - [{c.get('_source_file')}] id={c.get('channel_id')} {c.get('channel_name')} | "
                  f"Format: {fmt_str:8s} | Preset: {c.get('style_preset')} | Donut: {donut_str} | URL: {c.get('channel_url') or '(Not set)'}")
        return
    if args.get:
        cfg = get_channel_config(args.get)
        if cfg:
            print(json.dumps(cfg, ensure_ascii=False, indent=2))
        else:
            print(f"[!] Channel '{args.get}' not found in registry/channels/.")
        return
    if getattr(args, "set_format", None) is not None:
        target_ch = args.channel
        if not target_ch:
            print("[!] Please specify --channel <email or channel key>.")
            sys.exit(2)
        fmt = args.set_format.strip().lower()
        if fmt not in ("standard", "long"):
            print("[!] --set-format must be 'standard' (16:9, body 140-180 s) or 'long' (500-900 s image essay).")
            sys.exit(2)
        cfg = get_channel_config(target_ch) or {"channel_id": target_ch}
        cfg["format"] = fmt
        path = save_channel_config(cfg, channel_key=None if cfg.get("_source_file") else target_ch)
        print(f"[+] Updated format for {target_ch} -> {fmt} ({path})")
        return
    if getattr(args, "set_topic_keywords", None) is not None:
        target_ch = args.channel
        if not target_ch:
            print("[!] Please specify --channel <email or channel key>.")
            sys.exit(2)
        kws = [k.strip() for k in args.set_topic_keywords.split(",") if k.strip()]
        if not kws:
            print("[!] --set-topic-keywords needs at least one comma-separated keyword.")
            sys.exit(2)
        cfg = get_channel_config(target_ch) or {"channel_id": target_ch}
        cfg["topic_keywords"] = kws
        path = save_channel_config(cfg, channel_key=None if cfg.get("_source_file") else target_ch)
        print(f"[+] Updated topic_keywords for {target_ch} -> {kws} ({path})")
        return
    if args.set_url is not None:
        target_ch = args.channel
        if not target_ch:
            print("[!] Please specify --channel <email or channel key>.")
            sys.exit(2)
        cfg = get_channel_config(target_ch) or {"channel_id": target_ch}
        cfg["channel_url"] = args.set_url.strip()
        path = save_channel_config(cfg, channel_key=None if cfg.get("_source_file") else target_ch)
        print(f"[+] Updated channel_url for {target_ch} -> {args.set_url} ({path})")
        return
    print("[!] nothing to do: pass --list, --get <key>, --channel <key> --set-format <standard|long>, "
          "--channel <key> --set-topic-keywords <kw1,kw2,...>, or --channel <key> --set-url <url>")


def cmd_ytcdp(args):
    """Passthrough to the shared YouTube Studio native CDP driver (tools/yt_cdp.mjs)."""
    cmd = ["node", YT_CDP_SCRIPT]
    rest = list(args.cdp_args)
    if rest and rest[0] == "--":
        rest = rest[1:]
    # argparse.REMAINDER swallows a `--port N` that follows the first positional;
    # the driver only accepts it in the global (first) position, so hoist it.
    port = args.port
    hoisted: list = []
    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok == "--port" and i + 1 < len(rest):
            port = rest[i + 1]
            i += 2
            continue
        if tok.startswith("--port="):
            port = tok.split("=", 1)[1]
            i += 1
            continue
        hoisted.append(tok)
        i += 1
    rest = hoisted
    if port:
        cmd += ["--port", str(port)]
    if not rest:
        rest = ["--help"]
    cmd += rest
    print("[*] " + shlex.join(cmd), flush=True)
    proc = subprocess.run(cmd)
    if proc.returncode != 0:
        print(f"[!] yt_cdp.mjs exited with {proc.returncode}")
    sys.exit(proc.returncode)


def cmd_lint(args):
    """Static CI quality & plain language gate for script or manifest."""
    from studio.script_linter import analyze_script, context_from_manifest
    target = args.path
    if not os.path.exists(target):
        print(f"Error: Path not found: {target}")
        sys.exit(1)
    if os.path.isdir(target):
        m_path = os.path.join(target, "manifest.json")
        s_path = os.path.join(target, "script_en.txt")
        if os.path.exists(m_path):
            target = m_path
        elif os.path.exists(s_path):
            target = s_path
        else:
            print(f"Error: Neither manifest.json nor script_en.txt found in {target}")
            sys.exit(1)

    context = None
    if target.endswith(".json"):
        with open(target, "r", encoding="utf-8") as f:
            data = json.load(f)
        clips = data.get("clips", [])
        text = " ".join(c.get("spoken_en") or c.get("vo_en") or "" for c in clips)
        context = context_from_manifest(data)
    else:
        with open(target, "r", encoding="utf-8") as f:
            text = f.read()

    report = analyze_script(text, preset=args.preset, context=context)
    print(f"\n================ SCRIPT QUALITY CI REPORT ================")
    print(f"Target: {target}")
    print(f"Overall Status: {'[PASS] 🟢' if report['pass'] else '[FAIL] 🔴'}")
    print(f"Estimated Duration: {report['metrics']['est_duration']}")
    print(f"Total Words: {report['metrics']['total_words']} | Sentences: {report['metrics']['total_sentences']}")
    print(f"----------------------------------------------------------")
    for name, g in report['gates'].items():
        mark = "✓" if g['passed'] else "✗"
        print(f"[{mark}] {name:<24}: {str(g['val']):<20} (Target: {g['target']})")
    print(f"==========================================================\n")
    if not report['pass']:
        sys.exit(1)


def cmd_refactor(args):
    """Refactor script to verified plain English and plain Chinese."""
    from studio.script_refactor import refactor_project
    ret = refactor_project(
        project_dir=args.project_dir,
        dry_run=args.dry_run,
        auto_tts=args.tts
    )
    if ret != 0:
        sys.exit(ret)


# ---------------------------------------------------------------------------
# argparse
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m studio",
        description="video-studio CLI: video and image pipelines on one manifest; publishing requires approved uploads.",
    )
    subparsers = parser.add_subparsers(dest="subcommand", help="Available subcommands")

    # probe
    p_probe = subparsers.add_parser("probe", help="Harvest YouTube autocomplete queries")
    p_probe.add_argument("--seeds", help="Comma-separated seed keywords", default="")
    p_probe.add_argument("--min-words", type=int, default=4, help="Minimum words in query")
    p_probe.add_argument("--out", help="Output JSON path")
    p_probe.set_defaults(func=cmd_probe)

    # lint
    p_lint = subparsers.add_parser("lint", help="Static CI quality & plain language gate for script/manifest")
    p_lint.add_argument("path", help="Path to manifest.json, script_en.txt, or project directory")
    p_lint.add_argument("--preset", default="auto", choices=["auto", "short", "standard", "long"], help="Preset for word count / duration gates")
    p_lint.set_defaults(func=cmd_lint)

    # refactor
    p_refactor = subparsers.add_parser("refactor", help="Plain English & Chinese refactoring and quality verification")
    p_refactor.add_argument("project_dir", help="Project directory containing manifest.json")
    p_refactor.add_argument("--dry-run", action="store_true", help="Report without modifying files")
    p_refactor.add_argument("--tts", action="store_true", help="Automatically resynthesize Orin TTS and re-time")
    p_refactor.set_defaults(func=cmd_refactor)

    # init
    p_init = subparsers.add_parser("init", help="Scaffold a project: manifest.json + clips/ out/ publish/")
    p_init.add_argument("project_dir", help="Target project directory path")
    p_init.add_argument("--asset-type", dest="asset_type", choices=list(ASSET_TYPES), default=None,
                        help="video = generated stickman shots (/stickman); image = stills + Ken Burns (/stickman-long). Defaults to 'video' for 9:16 Shorts, else channel format.")
    p_init.add_argument("--topic", help="Video topic/title", default="")
    p_init.add_argument("--aspect", choices=["16:9", "9:16"], default="16:9", help="Aspect ratio (16:9 long-form or 9:16 companion Short)")
    p_init.add_argument("--clips", type=int, default=None, help="Number of shots to plan (default: 9:16 short 7, 16:9 video 16, image 40)")
    p_init.add_argument("--shot-sec", dest="shot_sec", type=float, default=None,
                        help="Placeholder duration per shot (default: video 8, image 15; voiceover timing overrides later)")
    p_init.add_argument("--publish-profile", dest="publish_profile", default="", help="Donut publish profile (channel email)")
    p_init.add_argument("--generation-profile", dest="generation_profile", default="", help="Explicit Donut generation profile for permitted Vids/Flow resources (not the publish profile)")
    p_init.add_argument("--related-video", dest="related_video", default="", help="Parent long-form YouTube video ID or URL for a companion Short")
    p_init.add_argument("--parent-slug", dest="parent_slug", default="", help="Parent long-form project slug (default: inferred from <slug>-short)")
    p_init.add_argument("--force", action="store_true", help="Overwrite an existing manifest.json")
    p_init.set_defaults(func=cmd_init)

    # migrate
    p_mig = subparsers.add_parser("migrate", help="Convert legacy plan.json / storyboard.json into manifest.json")
    p_mig.add_argument("project_dir", help="Project directory")
    p_mig.add_argument("--force", action="store_true", help="Rebuild manifest.json even if it exists")
    p_mig.add_argument("--dry-run", action="store_true", help="Report only; do not write manifest.json")
    p_mig.set_defaults(func=cmd_migrate)

    # generate
    p_gen = subparsers.add_parser(
        "generate",
        help="Generate video shots using the permitted profile: Vids CDP -> Flow CDP; API only with explicit --engine api",
    )
    p_gen.add_argument("project_dir", help="Project directory (manifest.json / plan.json)")
    p_gen.add_argument("--clips", help="Comma-separated shot ids to generate, e.g. 1,2,3")
    p_gen.add_argument("--port", type=int, default=None, help="Live CDP port (default: dynamic discovery); identity and capability must match manifest generation_profile")
    p_gen.add_argument(
        "--engine",
        choices=["auto", "vids", "flow", "api"],
        default="auto",
        help="auto (default): permitted profile Vids -> Flow; vids/flow select native services, api explicitly enables paid API generation",
    )
    p_gen.set_defaults(func=cmd_generate)

    # animate
    p_anim = subparsers.add_parser("animate", help="Render image shots into Ken Burns clips (clips/clip{id}.mp4)")
    p_anim.add_argument("project_dir", help="Project directory containing manifest.json / storyboard.json")
    p_anim.add_argument("--workers", type=int, default=4, help="Parallel ffmpeg renders (default 4)")
    p_anim.add_argument("--force", action="store_true", help="Re-render even if a matching clip already exists")
    p_anim.add_argument("--clips", help="Comma-separated shot ids to render, e.g. 1,2")
    p_anim.set_defaults(func=cmd_animate)

    # code-scene
    p_cs = subparsers.add_parser(
        "code-scene",
        help="Check code-rendered shots (code_scene): parameters, when each number is spoken; --stills for a review sheet",
    )
    p_cs.add_argument("project_dir", nargs="?", default=".", help="Project directory")
    p_cs.add_argument("--clips", help="Comma-separated shot ids (default: every code-scene shot)")
    p_cs.add_argument("--stills", action="store_true",
                      help="Render out/code_scenes/scene_XX_sheet.jpg (opening, each beat, end) for review")
    p_cs.add_argument("--templates", action="store_true", help="Print the templates and their parameters")
    p_cs.set_defaults(func=cmd_code_scene)

    # stitch
    p_stitch = subparsers.add_parser("stitch", help="Concatenate the manifest's clips into out/final_stitched.mp4")
    p_stitch.add_argument("project_dir", help="Project directory")
    p_stitch.add_argument("--clips", type=int, default=None, help="Force the shot count instead of reading the manifest")
    p_stitch.set_defaults(func=cmd_stitch)

    # timing
    p_timing = subparsers.add_parser("timing", help="Voiceover-first shot timing from SRT/VTT cues (video shots snap to 4/6/8/10 s)")
    p_timing.add_argument("project_dir", help="Project directory (manifest.json / plan.json / storyboard.json)")
    p_timing.add_argument("--cues", default=None, help="SRT or WebVTT cue file (default: manifest.audio.voiceover_cues)")
    p_timing.add_argument("--snap", default="auto",
                          help="Duration palette for snapping, e.g. 4,6,8,10; 'none' keeps raw cue spans; "
                               "'auto' = palette for video projects, raw spans for image projects")
    p_timing.add_argument("--head", type=float, default=0.0, help="Lead-in seconds added before speech when snapping")
    p_timing.add_argument("--tail", type=float, default=0.0, help="Trailing seconds added after speech when snapping")
    p_timing.add_argument("--min-sec", dest="min_sec", type=float, default=None, help="Floor for a snapped shot duration")
    p_timing.add_argument("--no-fill", action="store_true", help="Do not fill empty vo_en from cue text")
    p_timing.add_argument("--validate-clips", action="store_true", help="ffprobe clips/ and compare against declared durations")
    p_timing.add_argument("--tolerance", type=float, default=0.45, help="Allowed |actual - declared| seconds for --validate-clips")
    p_timing.add_argument("--preroll", type=float, default=None,
                          help="Silent head before the narration in seconds (audio.preroll_sec): the opening "
                               "accent rings there, the first frame is held, cards and chapters shift with it")
    p_timing.add_argument("--dry-run", action="store_true", help="Report only; do not write manifest.json")
    p_timing.add_argument("--no-auto-cues", dest="no_auto_cues", action="store_true",
                          help="Do not map cue i onto shot i when the manifest has no cue ranges and the counts match "
                               "(the short-form one-cue-per-clip layout); require explicit cue_start/cue_end")
    p_timing.set_defaults(func=cmd_timing)

    # sr
    p_sr = subparsers.add_parser("sr", help="Super-resolution gate + Real-ESRGAN (video: out/final_1080p_raw.mp4; image: assets/sr/)")
    p_sr.add_argument("project_dir", help="Project directory (manifest.json / plan.json / storyboard.json)")
    p_sr.add_argument("--engine", choices=["auto", "remote", "local"], default="auto",
                      help="auto = remote RTX 5060 if reachable, else local tools/realesrgan")
    p_sr.add_argument("--force", action="store_true", help="Rebuild even if out/final_1080p_raw.mp4 or assets/sr/*.png exist")
    p_sr.add_argument("--dry-run", action="store_true", help="Only print the gate plan; no ssh/scp/ffmpeg encode")
    p_sr.add_argument("--remote-host", default="", help="ssh target (default $VS_GPU_HOST)")
    p_sr.add_argument("--ssh-key", default="", help="ssh identity file (default $VS_GPU_SSH_KEY)")
    p_sr.add_argument("--model", default="", help="Real-ESRGAN model name (default realesr-animevideov3)")
    p_sr.add_argument("--scale", type=int, choices=[2, 3, 4], default=0, help="Force a scale instead of the smallest one that reaches the target")
    p_sr.add_argument("--jobs", default="", help="ncnn load:proc:save threads (default 2:4:2)")
    p_sr.set_defaults(func=cmd_sr)

    # cards
    p_cards = subparsers.add_parser("cards", help="Build word-level subtitle cards from Whisper timings (out/subtitle_cards.json)")
    p_cards.add_argument("project_dir", help="Project directory (manifest.json / plan.json / storyboard.json)")
    p_cards.add_argument("--whisper", default=None,
                         help="Whisper json: flat list, OpenAI dict, per-clip groups, or a directory of clipNN.json; "
                              "project-relative (an existing cwd-relative path works too); default manifest.audio.whisper_words")
    p_cards.add_argument("--no-script", action="store_true", dest="no_script",
                         help="Show Whisper spelling instead of aligning the manifest vo_en script")
    p_cards.add_argument("--style", default=DEFAULT_STYLE_ID, help="tools.subtitle_styles preset used to measure card width")
    p_cards.add_argument("--out", default=DEFAULT_CARDS_FILE, help="Output path, project-relative (default out/subtitle_cards.json)")
    p_cards.add_argument("--srt", action="store_true", help="Also write out/subtitles_en.srt from the cards")
    p_cards.add_argument("--lead-in", type=float, default=None, dest="lead_in",
                         help="Per-clip Whisper only: a clip's first word starts no earlier than shot start + this (discipline TTS adelay: 0.4)")
    p_cards.add_argument("--pause", type=float, default=0.25, help="Word gap in seconds that closes a card")
    p_cards.add_argument("--max-chars", type=int, default=60, dest="max_chars", help="Max characters per card")
    p_cards.add_argument("--max-punct", type=int, default=1, dest="max_punct",
                         help="Clause punctuation marks (, ; :) allowed per card; 0 disables the rule")
    p_cards.add_argument("--merge-lead", type=int, default=0, dest="merge_lead",
                         help="Re-attach a comma lead-in of at most N chars to the next card (discipline used 18)")
    p_cards.set_defaults(func=cmd_cards)

    # subtitle (compat alias)
    p_sub = subparsers.add_parser("subtitle", help="Alias: cards (Whisper) or legacy SRT, then burn (= cards + burn)")
    p_sub.add_argument("project_dir", help="Project directory")
    p_sub.add_argument("--srt-only", action="store_true", help="Only write cards/SRT files without burning")
    p_sub.add_argument("--whisper", default=None, help="Whisper word timings (default manifest.audio.whisper_words)")
    p_sub.add_argument("--no-script", action="store_true", dest="no_script", help="Use Whisper spelling instead of vo_en")
    p_sub.add_argument("--style", default=DEFAULT_STYLE_ID, choices=sorted(SUBTITLE_PRESETS.keys()),
                       help="Subtitle preset from tools/subtitle_styles.py")
    p_sub.add_argument("--audio", default="auto",
                       help="'auto' (out/master_audio.wav if present), 'none', or a path (project-relative; an existing cwd-relative path works too)")
    p_sub.set_defaults(func=cmd_subtitle)

    # master
    p_master = subparsers.add_parser("master", help="Mix VO + native Foley + ducked seamless BGM and normalise to -14 LUFS / -1 dBTP (master WAV)")
    p_master.add_argument("project_dir", help="Project directory (manifest.json / plan.json / storyboard.json)")
    p_master.add_argument("--vo", default=None, help="Voiceover file (default: manifest.audio.voiceover)")
    p_master.add_argument("--bgm", default=None, help="BGM file (default: manifest.audio.bgm, else the repo default BGM)")
    p_master.add_argument("--sfx", default="auto",
                          help="Native Foley source: auto (video projects: out/final_stitched.mp4), none, or a path (an mp4 audio track is fine)")
    p_master.add_argument("--accents", default="auto",
                          help="Accent SFX layer: auto (default: plan out/sfx_events.json from the sounds "
                               "registered in assets/sfx/sources.json, reuse it when locked), none, "
                               "a sfx_events.json to render, or a WAV")
    p_master.add_argument("--preset", choices=sorted(MASTER_PRESETS), default=None,
                          help="short (video) or long (image); default follows manifest.asset_type")
    p_master.add_argument("--duration", type=float, default=None, help="Timeline length in seconds (default: manifest total duration)")
    p_master.add_argument("--out", default=None, help="Output WAV path (default: out/master_audio.wav)")
    p_master.add_argument("--strict", action="store_true", help="Fail when the master misses the -14 LUFS +-1 / -1 dBTP window")
    p_master.add_argument("--bgm-delay", type=float, default=None,
                          help="Seconds to hold off the BGM bed before it starts playing (e.g. after first word/hook)")
    p_master.add_argument("--bgm-fade-in", type=float, default=None,
                          help="Seconds for BGM intro fade-in (default 0.8s)")
    p_master.add_argument("--bgm-gain", type=float, default=None,
                          help="Override BGM gain multiplier (e.g. 0.10 for gentle background)")
    p_master.set_defaults(func=cmd_master)

    # bgm
    p_bgm = subparsers.add_parser("bgm", help="Inspect, select, and enforce official copyright-safe BGM (YouTube Audio Library)")
    p_bgm.add_argument("project_dir", help="Project directory (manifest.json / plan.json / storyboard.json)")
    p_bgm.add_argument("--apply", action="store_true", help="Enforce channel-dedicated official BGM to manifest.json")
    p_bgm.add_argument("--set", choices=["space_walk", "night_snow", "angels_dream", "a_caring_friend"], help="Select specific official BGM")
    p_bgm.set_defaults(func=cmd_bgm)


    # daily
    p_daily = subparsers.add_parser("daily", help="Read-only board of one production day: every channel's projects and their stage")
    p_daily.add_argument("--date", default=None, help="YYYYMMDD (default: today)")
    p_daily.add_argument("--json", action="store_true", help="Print the board as JSON")
    p_daily.set_defaults(func=cmd_daily)

    # sfx
    p_sfx = subparsers.add_parser("sfx", help="Plan the accent SFX (opening ding + key beats) into out/sfx_events.json and render out/sfx_accents.wav")
    p_sfx.add_argument("project_dir", help="Project directory (manifest.json / plan.json / storyboard.json)")
    p_sfx.add_argument("--dry-run", action="store_true", help="Print the plan, write nothing")
    p_sfx.add_argument("--events", default=None, help="Render this sfx_events.json as-is instead of planning")
    p_sfx.set_defaults(func=cmd_sfx)

    # sfx-register
    p_sreg = subparsers.add_parser("sfx-register", help="Pin an operator-confirmed CC0 recording in assets/sfx/sources.json (sha256, gain, lead)")
    p_sreg.add_argument("name", choices=["ding", "pop", "snap", "whoosh", "drop"])
    p_sreg.add_argument("file", help="The recording, inside the repo (assets/sfx/cc0/...)")
    p_sreg.add_argument("--source-url", default="", help="Page the file was downloaded from (required for a CC0 download)")
    p_sreg.add_argument("--license", default="", help="License as stated on that page (must be CC0)")
    p_sreg.add_argument("--own", action="store_true", help="A sound the operator made themselves (no source URL, license recorded as operator-original)")
    p_sreg.add_argument("--author", default="", help="Author / uploader")
    p_sreg.set_defaults(func=cmd_sfx_register)

    # burn
    p_burn = subparsers.add_parser("burn", help="Burn subtitle cards into the stitched/SR master with a tools.subtitle_styles preset")
    p_burn.add_argument("project_dir", help="Project directory (manifest.json / plan.json / storyboard.json)")
    p_burn.add_argument("--in", dest="video_in", default=None,
                        help="Input video, project-relative or an existing cwd-relative path "
                             "(default: verified transition output or verified video SR master; image projects use their stitched cut)")
    p_burn.add_argument("--out", dest="video_out", default=None,
                        help="Output video, project-relative unless absolute (default: out/final_1080p_en.mp4)")
    p_burn.add_argument("--cards", default=None,
                        help="Cards JSON, project-relative or an existing cwd-relative path "
                             "(default: out/subtitle_cards.json, else one legacy card per shot from the manifest)")
    p_burn.add_argument("--style", default=DEFAULT_STYLE_ID, choices=sorted(SUBTITLE_PRESETS.keys()),
                        help="Subtitle preset from tools/subtitle_styles.py")
    p_burn.add_argument("--audio", default="auto",
                        help="'auto' (out/master_audio.wav if present, else keep source track), 'none' (keep source track), "
                             "or a path (project-relative; an existing cwd-relative path works too)")
    p_burn.add_argument("--crf", type=int, default=18)
    p_burn.add_argument("--preset", default="fast", help="libx264 preset")
    p_burn.add_argument("--width", type=int, default=None, help="Force output width (scales before compositing)")
    p_burn.add_argument("--height", type=int, default=None, help="Force output height")
    p_burn.add_argument("--no-srt", action="store_true", help="Do not write out/subtitles_en.srt next to the video")
    p_burn.add_argument("--force", action="store_true", dest="allow_published",
                        help="Allow overwriting an already published master in local preview/burn")
    p_burn.set_defaults(func=cmd_burn)

    # qa
    p_qa = subparsers.add_parser(
        "qa", help="Machine QA of out/final_1080p_en.mp4 (streams, decode, black, silence, timeline, "
                   "format, loudness, subtitles, ledger); re-runs master/burn once on a fixable failure")
    p_qa.add_argument("project_dir", help="Project directory (manifest.json)")
    p_qa.add_argument("--video", default=None, help="Check another file instead of out/final_1080p_en.mp4 (never auto-fixed)")
    p_qa.add_argument("--no-fix", action="store_true", help="Only check; never re-run a step")
    p_qa.set_defaults(func=cmd_qa)

    # seo
    p_seo = subparsers.add_parser("seo", help="Write publish/description_en.txt (chapters from start_sec) and publish/tiktok_caption.txt")
    p_seo.add_argument("project_dir", help="Project directory")
    p_seo.set_defaults(func=cmd_seo)

    # publish
    p_pub = subparsers.add_parser("publish", help="Build publish/ (YouTube metadata, description, tags, pinned comment), print tools/yt_cdp.mjs steps, record the upload result")
    p_pub.add_argument("project_dir", help="Project directory (manifest.json / plan.json / storyboard.json)")
    p_pub.add_argument("--profile", help="Publish profile (Donut account email); default manifest.publish.profile, ledger, or the projects/<profile>/ folder")
    p_pub.add_argument("--thumbnail", help="Thumbnail path (project relative or absolute); stored as a reference, not copied")
    p_pub.add_argument("--title", help="Override the title")
    p_pub.add_argument("--primary-query", dest="primary_query", help="Override the primary search query")
    p_pub.add_argument("--secondary-queries", dest="secondary_queries", help="Comma separated secondary queries")
    p_pub.add_argument("--schedule", default=None,
                       help="Release time instead of publishing now: 'YYYY-MM-DD HH:MM' (America/New_York), "
                            "'YYYY-MM-DD HH:MM Zone/Name' or ISO 8601 with offset; 'none' drops the one on file")
    p_pub.add_argument("--related-video", dest="related_video", default=None,
                       help="Related video ID/URL, or none; parent auto-resolves for Shorts only when channel companion_short.link_related_video permits it; false disables even explicit values")
    p_pub.add_argument("--overwrite", action="store_true", help="Ignore the existing publish/ package as a source and rebuild (video_id / publication_status are kept)")
    p_pub.add_argument("--record", nargs=2, metavar=("VIDEO_ID", "URL"), help="Record a verified completed upload, then delete all project-local audio/video including the final master (no cloud backup)")
    p_pub.add_argument("--notes", default=None, help="Notes stored with --record (publication.json + ledger)")
    p_pub.add_argument("--print-steps", action="store_true", help="Print the tools/yt_cdp.mjs step list for YouTube Studio")
    p_pub.add_argument("--port", type=int, default=None,
                       help="CDP port of the Donut profile. Default: detect, at publish time, "
                            "which live profile is signed into this project's channel. Donut "
                            "reassigns ports per launch, so a fixed port silently uploads into "
                            "whichever channel happens to own it.")
    p_pub.add_argument("--fix-thumbnail", action="store_true", help="Automatically normalize thumbnail to 1920x1080 JPEG <= 2MB if checks fail")
    p_pub.add_argument("--backup", "--no-backup", action=_RetiredPublishBackupOption, nargs=0, help=argparse.SUPPRESS)
    p_pub.add_argument("--keep-videos", action="store_true", help="Explicit exception for --record: keep project-local audio/video instead of the default cleanup")
    p_pub.set_defaults(func=cmd_publish)

    # backup
    p_backup = subparsers.add_parser("backup", help="Independent, explicitly requested cloud backup via rclone; not a production/publishing step")
    p_backup.add_argument("project_dir", help="Project directory")
    p_backup.add_argument("--keep-videos", action="store_true", help="Keep local audio/video after this explicitly requested backup")
    p_backup.add_argument("--remote", default="gdrive", help="rclone remote name (default: gdrive)")
    p_backup.add_argument("--dry-run", action="store_true", help="Read-only deliverable/cleanup plan: no cloud calls, thumbnail extraction or file writes")
    p_backup.set_defaults(func=cmd_backup)

    # thumb-check
    p_thumb = subparsers.add_parser("thumb-check", help="Inspect thumbnail for 1920x1080 geometry, <=2MB size, YouTube badge occlusion, and contrast")
    p_thumb.add_argument("project_dir", help="Project directory or direct path to image")
    p_thumb.add_argument("--thumbnail", help="Specific thumbnail path (defaults to publish/thumbnail.jpg or covers/)")
    p_thumb.add_argument("--fix", action="store_true", help="Auto-fix thumbnail to 1920x1080 standard JPEG <= 2MB")
    p_thumb.add_argument("--out", default=None, help="Output path when --fix is used (defaults to overwrite source)")
    p_thumb.add_argument("--strict", action="store_true", help="Exit with code 1 on any check failure")
    p_thumb.set_defaults(func=cmd_thumb_check)


    # pipeline
    p_pipe = subparsers.add_parser("pipeline", help="Assemble: image animation when needed, clip validation, video SR, stitch, cards, master, burn, QA, publish package; no upload")
    p_pipe.add_argument("project_dir", help="Project directory")
    p_pipe.add_argument("--no-burn", action="store_true", help="Render intermediate material only: skip burn/QA/publish package; not ready for review or upload")
    p_pipe.add_argument("--no-master", action="store_true", help="Skip the audio master (burn keeps the source track)")
    p_pipe.add_argument("--no-publish", action="store_true", help="Skip the publish package")
    p_pipe.add_argument("--no-animate", action="store_true", help="Do not render missing image-shot clips before stitching")
    p_pipe.add_argument("--style", default=DEFAULT_STYLE_ID, choices=sorted(SUBTITLE_PRESETS.keys()),
                        help="Subtitle preset from tools/subtitle_styles.py")
    p_pipe.add_argument("--sfx", default="auto", help="Master Foley source: auto, none, or a path")
    p_pipe.add_argument("--whisper", default=None, help="Whisper word timings (default manifest.audio.whisper_words)")
    p_pipe.add_argument("--no-script", action="store_true", dest="no_script", help="Use Whisper spelling instead of vo_en")
    p_pipe.add_argument("--workers", type=int, default=4, help="Parallel Ken Burns renders for missing image clips")
    p_pipe.add_argument("--profile", default=None, help="Publish profile for the publish package")
    p_pipe.add_argument("--thumbnail", default=None, help="Thumbnail reference for the publish package")
    p_pipe.set_defaults(func=cmd_pipeline)

    # channel
    p_chan = subparsers.add_parser("channel", help="Manage multi-channel profiles and YouTube homepage URLs")
    p_chan.add_argument("--list", action="store_true", help="List all registered channels")
    p_chan.add_argument("--get", help="Get channel JSON config by email / alias / UC id")
    p_chan.add_argument("--channel", help="Channel key (email) to modify")
    p_chan.add_argument("--set-format", choices=["standard", "long"], help="Set channel video format: 'standard' (body 140-180 s) or 'long' (500-900 s)")
    p_chan.add_argument("--set-topic-keywords", dest="set_topic_keywords",
                        help="Set tools/topic_miner.py seed anchors: comma-separated CONCRETE noun phrases "
                             "(e.g. 'yawning,hiccups,brain freeze'), not academic field names. Without this, "
                             "the miner falls back to splitting `positioning` and mines textbook-intro queries.")
    p_chan.add_argument("--set-url", help="Set YouTube channel homepage URL / handle")
    p_chan.set_defaults(func=cmd_channel)

    # zh-slop (Chinese AI-tone risk check for X article copy)
    p_zs = subparsers.add_parser("zh-slop", help="AI 腔风险检查（中文 X Article 正文；slop-guard 对中文无效）")
    p_zs.add_argument("path", help="Markdown/text file to analyse")
    p_zs.add_argument("--json", action="store_true", help="Print the raw result dict as JSON")
    p_zs.add_argument("--strict", action="store_true", help="Exit 1 on any hard failure or score >= --max-score")
    p_zs.add_argument("--max-score", type=int, default=40,
                      help="Score at or above which --strict fails (default: 40)")
    p_zs.set_defaults(func=cmd_zh_slop)

    # x-draft (X Article draft for a published project: prepare, validate, push, publish, status)
    p_xd = subparsers.add_parser("x-draft", help="Prepare / validate / push / publish an X Article draft for a published project")
    p_xd.add_argument("action", choices=["prepare", "validate", "push", "publish", "status"],
                      help="prepare = copy scene assets + context.json; validate = check article and assets; "
                           "push = hand the draft to the Kaitox relay; publish = upload via Kaitox & publish on X; status = read local state and relay status")
    p_xd.add_argument("project_dir", help="Project directory (must already be published: publish/publication.json)")
    p_xd.add_argument("--scenes", default=None,
                      help="prepare only: comma separated manifest clip ids, normally 4-6 (e.g. 1,6,9,14,16)")
    p_xd.add_argument("--port", type=int, default=None,
                      help="publish only: DevTools CDP port of the publishing profile (default: auto-discover)")
    p_xd.add_argument("--timeout", type=float, default=120.0,
                      help="publish only: timeout in seconds for browser upload and publish flow")
    p_xd.add_argument("--json", action="store_true", help="Print the raw result dict as JSON")
    p_xd.set_defaults(func=cmd_x_draft)

    # x-publish (convenience alias for `x-draft publish`)
    p_xp = subparsers.add_parser("x-publish", help="Publish a prepared and validated X Article draft to X via Donut CDP")
    p_xp.add_argument("project_dir", help="Project directory (must already be published: publish/publication.json)")
    p_xp.add_argument("--port", type=int, default=None,
                      help="DevTools CDP port of the publishing profile (default: auto-discover)")
    p_xp.add_argument("--timeout", type=float, default=120.0,
                      help="Timeout in seconds for browser upload and publish flow")
    p_xp.add_argument("--json", action="store_true", help="Print the raw result dict as JSON")
    p_xp.set_defaults(func=lambda args: setattr(args, "action", "publish") or cmd_x_draft(args))

    # ytcdp (passthrough to tools/yt_cdp.mjs)
    p_yt = subparsers.add_parser(
        "ytcdp",
        help="Drive YouTube Studio via the shared native CDP driver tools/yt_cdp.mjs (DOM/Page/Input/Network only)",
        description=(
            "Passthrough: everything after the subcommand is handed to `node tools/yt_cdp.mjs`. "
            "Network commands require an explicit live --port or CDP_PORT; no profile is guessed. "
            "Examples: `studio ytcdp --port N list studio`, `studio ytcdp --port N new-window https://studio.youtube.com/`, "
            "`studio ytcdp --port N url:studio.youtube.com shot out/studio.png`, `studio ytcdp -- --help` for offline usage. "
            "new-window opens a background tab; browser/system activation is forbidden."
        ),
    )
    p_yt.add_argument("--port", type=int, default=None, help="Verified live Donut CDP port; alternatively CDP_PORT env (no fixed default)")
    p_yt.add_argument("cdp_args", nargs=argparse.REMAINDER,
                      help="yt_cdp.mjs command and arguments: list | new-window <url> | <target> <shot|find|box|raw|text|click|clickxy|scrollto|focus|type|typetags|setfile|choosefile|key|navigate> ...")
    p_yt.set_defaults(func=cmd_ytcdp)

    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if not hasattr(args, "func"):
        parser.print_help()
        sys.exit(1)
    try:
        args.func(args)
    except (ManifestError, TimingError, OSError, ValueError, RuntimeError) as exc:
        if os.environ.get("STUDIO_DEBUG"):
            raise
        print(f"[!] {exc}")
        sys.exit(1)


if __name__ == "__main__":
    main()
