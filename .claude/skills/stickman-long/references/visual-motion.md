# Image motion and transitions

`motion` describes movement inside an image shot; `transition_out` describes the boundary from that shot to the next. The accepted manifest values and render behavior live in `studio/manifest.py` and the shared rendering code. Check those sources before using or documenting an option; do not rely on a copied list of filter names.

Choose movement and transitions to clarify the narration. A still frame or direct cut is valid when it serves the point. Keep the subject visible after motion/cropping and leave room for the active subtitle style. Avoid applying a decorative transition to every cut by default.

After changing image motion, render the affected shots with `studio animate`, assemble with `studio stitch`, and rebuild the burn-in with `studio burn`. For a change to the source image, timing, or declared output dimensions, follow the full SR gate and QA order in [AGENT-ENTRY.md](../../../../AGENT-ENTRY.md). Check command help before using force or overwrite options.
