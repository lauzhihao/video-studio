# 9:16 YouTube Shorts Funnel Cut (Geometry, Overlays & QA)

Build high-retention 40–50s vertical Shorts purely by re-editing existing 16:9 master assets—no new AI video generation required.

## 1. Asset Reuse & Editorial Framing (Flexible)

- **Zero-Regeneration Source Pool**: Reuse `clips/`, Demucs-isolated `master_work/vocals/*_clean_vo.wav`, archival finale video, transition SFX, and BGM stems.
- **Editorial Angles (Pick Whatever Fits the Subject Best)**: Choose the strongest 40–50s narrative slice rather than forcing one fixed formula—for example:
  - *Time-Span / Legacy Arc*: opening hook -> bold full-screen black time-jump card -> late-life turn -> archival climax with post-speech `vo_sc` attenuation (`0.14`) so the closing music blooms underneath the CTA.
  - *Crisis / Debate Climax*: sharpest conflict beat -> black pivot card -> signature payoff quote.
  - *Origin / Prodigy Hook*: fast chain of early standout scenes ending on a cliffhanger toward the full film.

## 2. 3-Tier Cinematic Letterbox Geometry (`1080×1920`, 30fps — Strict)

Never center-crop 16:9 theatrical close-ups into 9:16; preserve full frame width:
- **Middle Widescreen Window**:
  `scale=1080:608:flags=lanczos,unsharp=5:5:0.4:3:3:0.0,fps=30,setsar=1,pad=1080:1920:0:656:black`
  (centers the 16:9 image at `y = 656..1264` in both top-down ffmpeg and bottom-up AppKit coordinates, zero edge or face cropping).
- **Cinema Hairlines**: `2px` warm-gold horizontal bars (`#F5C747@0.55`, `x = 72..1008`) at AppKit `y = 1265` and `y = 653`.
- **Top Safe Header (`short_header.png`, hidden on black cards)**: AppKit `y = 1352..1555` (`top-down y = 365..568`, clear of the Shorts status bar): gold tracked eyebrow (`28pt`) + `Georgia-Bold` hero title (`74pt`) + `Georgia-Italic` subtitle (`30pt`).
- **Bottom Subtitle & CTA Safe Zone**: Keep text above the bottom ~380–420px Shorts UI chrome and inside `maxWidth: 880–900` to clear right-side buttons:
  - **Dynamic Word-Highlighted Subtitles**: `1080×200` `short_sub_strip` PNGs composited at `overlay=0:1280:eof_action=pass` (`topY = 165` inside strip, matching AppKit `topY = 605` / `top-down ~1315–1460`), `HelveticaNeue-Bold` `44pt`, max 4 words / 23 chars, punctuation-free, warm white `#FCFAF5` (`0.99, 0.98, 0.96`) with active spoken word highlighted in emerald green `#4ADE80` (`0.29, 0.87, 0.50`) and `-2.6` black stroke via run-length `ffconcat` (`fps=30,trim=duration=...,setpts=PTS-STARTPTS,format=rgba`).
  - **Closing CTA**: e.g. `"Watch the full 3-minute tribute ↓"` (`30pt` gold) at AppKit `y = 412` (`top-down ~1475`), pointing toward Shorts' native **Related video** pill.
- **Reference Implementation Patterns**: Follow the Swift CoreGraphics + ffmpeg overlay/mix structure established in `render_short_overlays.swift` and `build_short_jobs.py` / `build_short_a.py`.

## 3. Loudness, QA & Related-Video Funnel

- **Audio Target**: `loudnorm=I=-14.0:TP=-2.0:LRA=7.0` pre-AAC (`ebur128=peak=true` verified integrated ~`-14` to `-15 LUFS`, `True Peak <= -1.0 dBFS`).
- **Mandatory Short QA (`read_file`)**: Inspect a progressive vertical contact sheet (verifying top header clearance, word-by-word green highlight inside the lower black band above Shorts bottom UI, centered black cards if used, and CTA arrow alignment), verify FFT A/V sync (`|lag| <= 5 ms`), and audition a full MP3 audio extract.
- **Related-Video Funnel Checklist**: Document title, description, hashtags, and funnel steps in `youtube_metadata.md` for manual upload (do not auto-publish unless explicitly asked): publish the full 16:9 video first -> upload the 9:16 Short -> link the full video via YouTube Studio's **Related video** field.
