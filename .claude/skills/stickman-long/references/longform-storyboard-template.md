# Long-form storyboard guide

Use this guide with `/stickman-long`. Shared project, review, and media rules are in [AGENT-ENTRY.md](../../../../AGENT-ENTRY.md). Duration, word, and shot-count limits come from `studio/editorial.py` and the current project's format.

## Choose a narrative shape from the evidence

Begin with a concrete question or event, then develop the explanation in the order that best fits the topic. Possible shapes include a mechanism chain, experiment reconstruction, comparison, disputed explanation, myth check, evolutionary account, or practical protocol. A four-act arc is one option for material that supports it; the motion-sickness outline formerly shown in this file is an example, not a reusable factual template.

For each section, identify what the viewer should understand, the evidence that supports it, the limits of that evidence, and the next question that follows. Remove a section when it adds no new information. Do not pad a script to meet a time target or force facts into a predetermined scientific theory.

## Script and scene map

Write a continuous English narration grounded in `research_dossier.md`. Then map its cue ranges to manifest scenes. Each scene should have a clear narrative purpose, one visual relationship or action, and a prompt that can be rendered as a still image. Prefer simple diagrams or comparisons where precise quantities matter; use `code_scene` where code-rendered geometry communicates the relationship more accurately.

Keep the narration and manifest fields consistent. Check the evidence for each name, number, causal statement, quotation, and historical claim. Put uncertainty and scope in the script instead of hiding it behind confident visual metaphors.

## Timing and handoff

Synthesize per-shot voiceover and use `studio timing` to set cue boundaries before rendering. Image-shot timing follows its cue spans; don't impose the video provider's duration palette. Check the resulting manifest and actual media as described in [AGENT-ENTRY.md](../../../../AGENT-ENTRY.md).

For implementation of quantitative scenes, read [code-scenes.md](code-scenes.md). For motion and transition choices, read [visual-motion.md](visual-motion.md). Those references describe production options; the CLI and manifest implementation define what the current build accepts.
