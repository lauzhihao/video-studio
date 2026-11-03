---
name: stickman
description: Create a video-shot Video Studio project, including standard landscape videos or configured vertical Shorts. Use /stickman for video generation, narration, editing, and delivery.
---

# /stickman — video-shot workflow

Shared authorization, review, account, background-browser, media-validation, assembly, publishing, and cleanup rules live in [AGENT-ENTRY.md](../../../AGENT-ENTRY.md). Follow that document; this skill covers decisions specific to video-shot projects.

## Select the project contract

Use the user's requested format and channel profile. For a main video, read `format` from `registry/channels/<publish-profile>.json`; a Short uses the channel's current `companion_short` configuration and follows the complete production scope in AGENT-ENTRY; honor explicit main-only or stage-limited requests. Read duration, words, scene counts, and narrative rules from `studio/editorial.py`; do not copy a second numeric spec into this skill. Use `manifest.json` as the project record and `python3 -m studio init --help` for current initialization options.

Research claims before scripting. Put sources, study design, sample, result, limitations, and the evidence boundary in `research_dossier.md`. Do not treat model output, an example script, or a search result snippet as source verification. For research procedure, read [research-protocol.md](references/research-protocol.md). For visual style selection and character formulas (Style 1 Classic, Style 2A Tech, Style 2B Cinematic, Style 3 Prehistoric Dark Comedy, Style 4 Cozy Storytelling), read [style-catalog.md](references/style-catalog.md). For prose and storyboard craft, read [storyboard-template.md](references/storyboard-template.md) and, when useful, [sergio-anti-slop-absorb.md](references/sergio-anti-slop-absorb.md). For Style 3 specific variable casting and comic pacing, consult [prehistoric-dark-comedy.md](references/prehistoric-dark-comedy.md); for Style 4 multi-location cartoon storytelling, consult [cozy-storytelling.md](references/cozy-storytelling.md).

Present the Phase 2 proposal and wait for `GO` unless the user has already explicitly authorized this run to proceed unattended. A skill, worker, or prompt cannot waive this review.

## Narration, timing, and video shots

Draft the English narration and per-shot `vo_en`/`spoken_en` from the verified dossier. Run `python3 -m studio lint <project-or-file> --preset <short|standard>` and resolve all failures before continuing.

Synthesize per-shot narration with `python3 tools/synth_manifest_tts.py --project <project-dir>`. Read its `--help` before using non-default options. Resolve the TTS account from the channel profile unless the user supplied an explicit `--profile` override; treat that as a hard account constraint. Fallback defaults to `none`; use `--fallback-engine none|gemini_api|orin` or explicit `--engine gemini_api|orin` only when the user authorized that route. A stored API key is not authorization. If the required Donut profile is not running, auto-launch it in the background via `donut-profile-manager` (`node tools/donut_launcher.mjs <profile>`); never refuse or fail due to a closed profile. Confirm each produced WAV and metadata report the requested and actual voice. A cache hit is valid only when its text, requested voice, actual voice, style, engine, and valid audio artifact match. If actual voice selection or output verification fails, stop and resolve it; do not accept an arbitrary fallback voice.

Run `python3 -m studio timing <project-dir>` with the current cue file and inspect its report. Timing is derived from the synthesized narration. Finish timing and update each shot's prompt for its declared duration before generating any shots. Do not generate against placeholder durations.

Use the requested `generation_profile` as a hard account constraint. The supported video route prefers Vids and can use Flow only when the selected profile is enabled for Flow; a disabled Flow profile must fail closed. Both use the same generation lock and must run serially. Never infer account identity from a remembered port: use profile discovery and dynamically identified CDP port. If the Donut profile is not running, launch it in the background via `donut-profile-manager` (`node tools/donut_launcher.mjs <profile>`); never refuse work due to a closed profile. Operate in the background without activating a window or taking system focus.

An API video engine is separately billed. Use `--engine api` only when the user explicitly authorized that route, or enable the documented fallback with `ALLOW_OMNI_API_FALLBACK=1` only under that same authorization. A credential or Google AI Pro web access alone is not authorization or API credit. Browser failures do not automatically authorize paid fallback.

After each video shot is generated, inspect the actual media with `ffprobe` for duration, frame rate, and resolution. Do not infer output dimensions from the requested settings or a provider tier. Follow the `studio sr` gate for the measured source and target dimensions; do not prescribe a fixed scale factor. Then follow the shared assembly order in AGENT-ENTRY for stitching, audio master, captions, burn-in, and QA.

For prompt structure and composition, read [omni-flash-prompt-contract.md](references/omni-flash-prompt-contract.md) as visual guidance, not an API contract. Enforce the universal voice continuity contract in [voice-continuity.md](references/voice-continuity.md) whenever in-prompt dialogue is requested. Existing examples under `references/` illustrate craft only; verify their facts independently and do not copy their scene counts, timings, claims, or channel assumptions.

## Review and delivery

At the Phase 7 review, provide the finished local preview and the QA result, then wait for `OK` unless the user explicitly authorized unattended completion. If a publish profile and publish request were supplied, proceed only within that authorization and follow the live channel settings, including `companion_short.link_related_video`. A false link flag disables Related video even if a parent ID was supplied. If publication was not requested, stop at the requested delivery stage.

A successful public upload must be confirmed from YouTube Studio, recorded with `python3 -m studio publish <project-dir> --record <VIDEO_ID> <URL>`, and followed by the project cleanup policy in AGENT-ENTRY. X publication is a separate workflow and needs its own user authorization.
