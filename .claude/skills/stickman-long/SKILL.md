---
name: stickman-long
description: Create a long-form, image-shot Video Studio project with narration, Ken Burns motion, optional code-rendered scenes, subtitles, and delivery. Use /stickman-long for a long project.
---

# /stickman-long — image-shot workflow

Shared authorization, review, account, browser, media-validation, assembly, publication, and cleanup rules live in [AGENT-ENTRY.md](../../../AGENT-ENTRY.md). Follow that document; this skill covers long-form image and code-scene decisions.

## Project and editorial shape

Read the target channel's current `format` and project `asset_type`; do not infer format from an account's past projects. `studio/editorial.py` defines the active long-form duration, script, and scene bounds. Choose a narrative shape that fits the evidence and topic. The four-act motion-sickness outline and the examples in this skill tree are historical examples, not a required structure or a factual source.

Research enough primary evidence to support the selected scope and duration. Preserve study design, result, limitations, and evidence boundaries in `research_dossier.md`. Read [research-protocol.md](../stickman/references/research-protocol.md) for the shared research method and [longform-storyboard-template.md](references/longform-storyboard-template.md) for the flexible long-form planning template.

Present the Phase 2 proposal and wait for `GO` unless the user has already explicitly authorized this run to proceed unattended. A skill, worker, or prompt cannot waive this review.

## Voiceover-first timing and image production

Write the narration and map its lines to manifest shots. Run `python3 -m studio lint <project-or-file> --preset long` and address reported issues. Synthesize with `python3 tools/synth_manifest_tts.py --project <project-dir>` and confirm the actual selected voice and valid audio metadata. Reuse only cache artifacts whose text, voice, style, engine, and WAV all match.

Derive shot cue ranges and durations from the finished narration using `python3 -m studio timing <project-dir>`. Image shots use their cue span without the video-shot duration palette unless the current CLI/help or project contract says otherwise. Do not render image or code shots against placeholder timing.

For ordinary image shots, image generation is strictly forced to go through Codex. Orchestration agents (Grok, AGY, Claude, etc.) must NEVER use their own built-in or native image-generation tools to generate scene art directly. All image shots must be produced through `reference/gen-frame.py` or `tools/batch_generate_images.py` (which strictly delegates to `codex exec` via the session-authorized route). Inspect `reference/gen-frame.py --help` before running it. `--backend auto` and `--backend codex` use the Codex session route only. A billed API requires explicit authorization and either `--backend api` or `--allow-api-fallback` when using `auto`. Direct `reference/gen-image.py` invocation is itself the billed helper and also requires authorization. A Google AI Pro subscription or an image tool's availability is not evidence of API credits or permission to incur charges.

For quantitative relationships that are better drawn precisely than illustrated, use manifest `code_scene` and the shared renderer. Read [code-scenes.md](references/code-scenes.md), run `python3 -m studio code-scene <project-dir>`, and resolve errors before rendering. Code scenes are rendered by `studio animate`; the image-generation script skips them.

Inspect generated images and rendered clips at their actual size. Run the `studio sr` gate before Ken Burns motion when source images need scaling; the gate chooses from measured dimensions. Never assume source art is 360p, 720p, 1080p, or a fixed 3x operation. Use `studio animate` to render the images and `studio stitch` to assemble them. For transition choices, read [visual-motion.md](references/visual-motion.md). For audio-master details, use [longform-audio-mastering.md](references/longform-audio-mastering.md) and the shared mastering CLI; do not duplicate project-level mastering scripts.

## Review and delivery

For complete production, queue the configured companion Short through `/stickman` as part of the same disclosed delivery scope. Honor a main-only or stage-limited request and preserve approvals only for the scope they actually cover.

Run the shared caption, master, burn, and QA sequence in AGENT-ENTRY. At Phase 7, provide the finished preview and QA result and wait for `OK` unless the user explicitly authorized unattended completion. Proceed to YouTube only when publication was requested and the applicable review/authorization is satisfied. Use live channel link settings; do not assume a Related video is allowed.

After the platform confirms publication, record the video ID and URL with the supported `studio publish --record` command and follow the shared local cleanup policy. X publication is separate and requires its own authorization.
