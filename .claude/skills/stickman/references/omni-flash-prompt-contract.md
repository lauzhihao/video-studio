# Video-shot prompt notes

This reference gives visual-writing guidance for video shots generated through the current provider route. It is not an API specification. Model names, duration controls, resolution choices, audio behavior, and prompt fields must be verified from current code and the actual provider UI.

## Write one shot at a time

- Describe one scene and the concrete change that carries its idea. If a continuous shot is important, say so explicitly; use a montage only when the story needs multiple cuts.
- State the selected aspect ratio and place important actions where the final crop and subtitle safe area leave them visible.
- Define recurring character shape, line weight, background, and color meaning consistently using [style-catalog.md](style-catalog.md). Use ordinary color descriptions rather than technical color values that a video model might render as text.
- Give the opening state, visible action, camera move when useful, and ending state. Keep duration references aligned with the shot's final manifest duration.
- Keep visual prompts self-contained. Do not assume a previous prompt or model conversation will carry character details forward.
- Keep scientific narration, citations, and subtitle copy out of the visual prompt. Ask for no extra writing or interface labels when clean artwork is desired.
- Sound instructions are optional and provider-dependent. The post-production sound and voice pipeline (`tools/synth_manifest_tts.py` and `studio pipeline`) remains authoritative. When generating native video-model audio, include the verbatim voice block from [voice-continuity.md](voice-continuity.md).

## Style-specific prompt guidelines

Read [style-catalog.md](style-catalog.md) for full anchors, formulas, and negative constraints:

- **Style 1 (Classic Minimalist)**:
  - Enforce the **current-pose rule**: each limb appears only in its current pose; raising or lowering a limb replaces that limb's previous line, never leaving a ghost or resting limb behind (eliminates multi-arm diffusion artifacts).
  - Keep the figure monochrome line art (black on white for Light, white on black for Dark); accent colors apply only to props and graphic effects.
- **Style 2A (Modern Studio Tech)**:
  - Pure white studio space, subtle light-gray perspective grid, glowing cyan/blue glass holographic UI.
  - Mandatory negative clause: `strictly minimalist studio aesthetic, no circuit board textures, no sci-fi wall panels, no spaceship corridors, no cracked concrete, no grunge textures, no photorealistic human skin, no speech bubbles, no dialogue text boxes`.
- **Style 2B (Cinematic Story)**:
  - Full-color cinematic environments (warm room, dusk, highway, summit) with volumetric lighting, while preserving 2D stick figure character DNA (red beanie, yellow shirt).
- **Style 3 (Prehistoric Dark Comedy)**:
  - Follow [prehistoric-dark-comedy.md](prehistoric-dark-comedy.md). Variable casting cards, crude hand-drawn black outlines, animal hide, earthy palette, fire accents. Reserve 0.5–2.0s for deadpan reaction beats.
- **Style 4 (Cozy Storytelling)**:
  - Follow [cozy-storytelling.md](cozy-storytelling.md). Full-color 2D cartoon environments, new location per segment, white filled round head and slim torso. Separate static design, movable props, first frame/timed transfers, and final states.

## Motion dynamics (anti-stutter & anti-lag)

- Avoid abstract liquid or object shape morphing (e.g., stairs melting into a clock), as these cause diffusion latent jitter and frame drops.
- Drive motion with concrete character actions (leaping, touching glass, drawing luminous lines, opening heavy doors).
- Maintain continuous engagement: divide 10-second clips into `[0–3s]` setup/entry, `[3–7s]` escalation/action, and `[7–10s]` climax/handover. Never leave the character standing idle.

## Continuity

Describe the pose, object, direction, or shape that carries from the prior shot when continuity matters. The next prompt should state its own starting composition. Inspect generated clips and correct continuity failures rather than assuming that a prompt guarantees them. Style 4 uses motivated location changes across segments rather than repeating the same room.

## Safe composition

Keep the figure and key objects inside the visible crop. Leave the configured subtitle/UI area clear according to the current subtitle style and aspect ratio. Don't hard-code a percentage or assume a YouTube Related video card will appear; channel configuration controls that feature.

## Example structure

```text
[aspect ratio and visual style anchor from style-catalog.md]. One continuous shot.
The figure starts [position and pose].
[Concrete action with timed beats: 0-3s, 3-7s, 7-10s].
End with [composition that can hand off or hold].
Audio: voiceover only, strictly no speech bubbles, no dialogue boxes.
[Verbatim voice continuity block if native audio requested].
Negative constraints: [style-specific negative constraints].
Do not render captions, labels, or extra text.
```

Treat all old examples and prompt exemplars in this skill tree as craft references only. Their scene counts, durations, factual claims, model labels, and resolution descriptions are not active production settings.
