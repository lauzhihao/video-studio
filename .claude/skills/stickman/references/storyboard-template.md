# Video-shot proposal and storyboard guide

Use this guide to prepare the Phase 2 proposal. Shared review and authorization rules are in [AGENT-ENTRY.md](../../../../AGENT-ENTRY.md). The proposal should make the planned work reviewable without pretending that placeholder timings or settings are final.

## Proposal

State the topic and intended viewer takeaway, source and evidence boundary, chosen format/aspect ratio, narrative approach, voice direction (see [voice-continuity.md](voice-continuity.md)), visual style (see [style-catalog.md](style-catalog.md)), and likely runtime. Choose a narrative pattern that fits the research and audience; do not force every topic into a four-act or neuro-mechanism template.

- For **Style 3 (Prehistoric Dark Comedy)**, follow [prehistoric-dark-comedy.md](prehistoric-dark-comedy.md) for variable casting, crude hand-drawn grammar, reaction beats, and satirical story arcs.
- For **Style 4 (Cozy Storytelling)**, follow [cozy-storytelling.md](cozy-storytelling.md) for full-color cartoon environments, new location per segment, and 4-tier scope separation (static design, movable props, first frame/timed transfers, final state).

Describe each scene's distinct job, visible physical action, composition/motion, English narration, and any planned text or sound that matters. Keep visual details observable and make the image explain the spoken idea. Don't invent a study, quotation, sample size, causal result, or product behavior to make the scene more dramatic.

Wait for `GO` before compiling final generation prompts unless the current user explicitly authorized unattended progression. If the user requests a material change after approval, show the revised proposal before proceeding.

## Script and evidence

Keep narration conversational and understandable aloud. Use the dossier to check every factual statement, number, name, and causal claim. Distinguish experiments from observational evidence, self-experiments, anecdotes, and hypotheses. Avoid turning an example's wording or a visual metaphor into a scientific explanation.

The English narration is the voiceover source of truth. Preserve its wording between `vo_en`, `spoken_en`, TTS input, and subtitle alignment where the manifest expects those fields. Use digits, symbols, contractions, punctuation, and line breaks that the narrator can say naturally; don't apply blanket substitutions after recording. `studio lint` and the current manifest schema define machine-checked requirements.

## Scene timing

Plan scene boundaries around the narration's meaning. Synthesize the per-shot narration first, then run `studio timing` using the generated cues and inspect actual speech duration and tails. Update each prompt to match the final declared duration. The video provider may expose duration choices; the timing CLI and media probe determine the actual production contract. Do not use a trilingual maximum-duration equation or assume a scene duration before TTS.

A storyboard row may include:

| Scene | Narrative job | Visible action and composition | English narration | Sound/text notes |
|---|---|---|---|---|

Choose a different narrative job for each scene. A scene can hold on an image when stillness serves the meaning; it does not need a fixed number of effects, camera moves, or beats per second.

## Prompt handoff

After `GO` and final timing, create one self-contained prompt per video shot from its manifest fields. State the aspect ratio, subject and style continuity, opening composition, concrete motion, any required negative constraints, and the ending composition. Keep generated on-screen text out unless the user explicitly wants it and the model reliably renders it. Keep narration in the audio/subtitle pipeline, not inside the visual prompt.

For visual prompt ideas, see [omni-flash-prompt-contract.md](omni-flash-prompt-contract.md). It is creative guidance only; the runtime provider, settings, account access, generated dimensions, and supported prompt fields are determined by the current CLI and the live generation result.
