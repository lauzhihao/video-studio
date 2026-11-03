# Subtitle styling notes

Subtitles are built from the project's Whisper word timings and English narration using the shared `studio cards` and `studio burn` commands. Check each command's `--help` and `tools/subtitle_styles.py` for supported style IDs, fonts, dimensions, width rules, and defaults. This file intentionally does not keep a second style inventory or screen geometry table.

```bash
python3 -m studio cards projects/<profile>/<project-slug>
python3 -m studio burn projects/<profile>/<project-slug>
```

Inspect the full video at normal playback size. Confirm that words align with speech, the cards remain inside the current safe area, and the visual treatment suits the video. If the style or layout changes, rerun the relevant shared command and QA; do not edit subtitle timing by evenly distributing text over the clip.
