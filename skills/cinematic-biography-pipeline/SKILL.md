---
name: cinematic-biography-pipeline
description: >-
  End-to-end production workflow for ~3-minute 16:9 cinematic biographical tribute
  films and 9:16 YouTube Shorts funnel cuts using multi-character AI theatre
  scripting, 35mm visual motif storytelling, MiniMax H3 (Toonflow), Demucs
  vocal separation, multi-movement BGM mixing, archival finale splicing, and
  Swift CoreGraphics overlays. Use when creating multi-act biographical
  tributes, historical mini-documentaries, 9:16 Shorts funnel teasers, or
  localizing an AI theatrical film into English or Chinese for YouTube and
  Douyin.
---

# Cinematic Biography Production Pipeline

Reproducible biographical film workflow moving from **AI theatrical drama**
through **graphic transition cards** to **real archival finale** when available.

> **Design Boundary**: Creative choices (structure, act count, dialogue rhythm,
> opening style, and emotional arc) stay **flexible** to fit each subject's real
> story. Engineering, audio mixing, overlay rendering, safe-zone geometry, and
> QA rules remain **strict**.

---

## 1. Creative Principles (Flexible — Adapt to the Subject)

- **Dramatic Scenes Over Encyclopedia Narration**: Tell the story primarily
  through lived multi-character scenes; use narrator bridges sparingly only
  where big leaps in time need compression, and close by transitioning from AI
  drama to real archival footage when footage exists and fits. Never write a
  flat single-voice Wikipedia monologue, and do not force a fixed clip count,
  fixed act count, or fixed narrator slot numbers.
- **Immediate Entry & Organic Rhythm**: Start straight in a compelling moment
  with zero intro bumpers or greetings. Vary pacing to match emotion—fast
  exchanges for conflict or momentum, lingering shots or silent visual breath
  for reflection and grief—never force every clip into an identical mechanical
  beat sheet.
- **Elevate Through Third-Party Perspective**: Let skeptics, peers, rivals,
  mentors, or ordinary observers convey stakes and awe rather than having the
  protagonist praise themselves.
- **Visual Cohesion & Personal Motifs**: Standardize on `Kodak Vision3 35mm film grain`,
  `16:9` widescreen, natural chiaroscuro lighting, and `"zero subtitles or on-screen text overlays"`
  in every image/video generation prompt. Generate multi-age portrait anchors
  plus per-clip opening keyframes (`<Picture 1>` = `Cxx_key`, `<Picture 2/3>` =
  `char_refs`) so faces hold across decades. Let era color temperature evolve
  naturally with the story, and weave 2–4 concrete personal objects or places as
  visual callbacks across early and late scenes.
- **Music Tracks Emotional Temperature**: Transition BGM across distinct
  emotional movements (for example: momentum -> tension -> stripped-down
  stillness -> instrumental theme under spoken narration -> vocal chorus rising
  only *after* final archival speech ends), avoiding vocals competing with
  dialogue.
- **Fact-First Research**: Verify real dates, signature quotes, and current
  biographical facts before scripting `script_and_storyboard.md` and
  `segments.json`.

---

## 2. 2-Wave Bilingual Narrator Voice-Lock

Never feed a Mandarin `<Audio 1>` reference clip into English generation (causes
accent drift or garbled phonetics). Lock narration per target language:

1. **Wave 1 (Dialogue clips + one clean Narrator Anchor clip)**: Generate without
   `<Audio 1>`, explicitly describing the desired timbre in the narrator section
   of the anchor prompt (e.g., *"warm, resonant middle-aged American male
   documentary narrator, General American baritone"*).
2. **Isolate & Trim Anchor**: Run `demucs` on the Wave 1 anchor clip, inspect
   exact narrator timestamps with `faster-whisper`, trim the pure narrator span
   (`6–8s`, loudnormed to `-16 LUFS`, mono 24 kHz WAV), listen via `read_file`,
   then upload and bind as `<Audio 1>`.
3. **Wave 2 (Remaining narration-heavy clips)**: Connect `<Audio 1>` and
   generate narration-bearing chapters using the locked voice timbre.

### Chinese Classic Translated-Film Dubbing & Localization
Follow [references/zh-translated-dubbing-localization.md](./references/zh-translated-dubbing-localization.md) for the full 9-archetype voice bank, script grammar, and post-dubbing pipeline:
- **Pure-Chinese Reference Rule (Zero EN→ZH & Zero Muffled Optical Rips)**: Never feed muffled 1950s–80s optical movie rips into `<Audio 1–3>`, and never feed English character voices (`*_en_*`) into IndexTTS2 for Chinese lines (produces flat, foreign-accented cadence). Drive dialogue via studio-clear or Demucs-cleaned pure-Chinese anchors (`classic-dubbing-zh` + theatrical `zh_th_*` prompts at `24 kHz` mono `-16 LUFS`). Empirical H3 rule: pure text prompts only sound classic on `zh_dub_09_narrator`; dialogue roles (`#1–#8`) require `<Audio>` anchors.
- **Post-Production Chinese Route (No H3 Regen)**: Re-package from text-free `clips/` (`C01..Cxx`) + untouched archival finale (e.g., `ACT7`), synthesizing lines via remote GPU IndexTTS2 (`$INDEXTTS2_URL`), localizing **all** Swift overlays (subtitles, `.srt`, badges, era tags, black cards, epilogue), and checking `.mkv` cache validity with `format=duration` (not `stream=nb_frames`, which returns `N/A` in MKV headers).

---

## 3. Demucs Vocal Separation & 3-Layer Broadcast Mix

MiniMax H3 clips embed short music cues that cut abruptly at boundaries and
clash if overlaid directly with continuous BGM. Always separate vocals first:

```bash
# Separate stems for AI clips (do NOT run Demucs on real live archival finale!)
uv run --with demucs --with soundfile python3 -m demucs -n htdemucs --two-stems=vocals -o master_work/vocals master_work/vocals/raw/*.wav

# Keep 100% vocals + 8% high-passed (>420 Hz) room/foley ambience at 48 kHz
ffmpeg -y -i vocals.wav -i no_vocals.wav \
  -filter_complex "[1:a]highpass=f=420,volume=0.08[bg];[0:a][bg]amix=inputs=2:duration=first:normalize=0,aresample=48000[out]" \
  -map "[out]" Cxx_clean_vo.wav
```

### Frame-Exact PCM Sync Standard (Zero Cumulative Drift)
- **Frame & Sample Quantization**: Quantize every video clip and black transition
  card to exact 30fps integer frames (`n_frames`) and exact 48 kHz sample count
  (`n_samples = n_frames * 1600`).
- **PCM `.mkv` Intermediates (Never Intermediate `.mp4` / AAC)**: Render all
  intermediate segments (`parts_clean`, `parts_final`, transition cards, Short
  parts, `joined_*.mkv`, `pre_norm_*.mkv`) as `.mkv` with uncompressed
  `pcm_s16le` / `pcm_s24le` audio. Avoid intermediate `.mp4` (AAC adds ~21.3 ms
  priming per splice, accumulating A/V drift).
- **Audio Pad & Hard Sample Trim**: Pair `-frames:v {n_frames}` with
  `aresample=48000:async=1:first_pts=0,aformat=sample_fmts=fltp:channel_layouts=stereo,apad,atrim=end_sample={n_samples},asetpts=PTS-STARTPTS`
  so short SFX on longer black cards (e.g., a 1.2s hit on a 1.4s card) or
  30fps rounding never leave PTS holes.
- **Keep `async=1:first_pts=0` During BGM Mixing**: In final mixing, always
  begin the concatenated dialogue track `[0:a]` with
  `aresample=48000:async=1:first_pts=0` (bare `aresample=48000` collapses PTS
  gaps and causes cumulative drift).

### Audio Mixing Rules
- **Vocal Clarity Carve**: Apply `highpass=f=80,equalizer=f=2500:t=q:w=1.2:g=-2.5`
  on the continuous BGM bus before sidechain ducking (`threshold=0.032:ratio=3.2:attack=100:release=380`).
- **Archival Finale Applause Sidechain Trap**: Roaring crowd applause after live
  archival speech will falsely trigger `sidechaincompress` and crush the closing
  music chorus. Split the sidechain detector (`vo_sc`) and attenuate it once
  speech ends: `volume=enable='gte(t,T_CHORUS - 0.3)':volume=0.14[vo_sc]`.
- **Platform Loudness Targets**:
  - **YouTube (16:9 & 9:16)**: `loudnorm=I=-14.0:TP=-1.5:LRA=7.0` for 16:9;
    use `TP=-2.0` (`loudnorm=I=-14.0:TP=-2.0:LRA=7.0`) for 9:16 Shorts or
    whenever post-AAC `ebur128=peak=true` overshoots `-1.0 dBFS`.
  - **Douyin / Chinese Platforms**: `loudnorm=I=-12.0:TP=-1.0:LRA=7.5`.

---

## 4. Swift CoreGraphics Overlay & macOS Toolchain Workarounds

- **Black Card Stroke Bug**: In `NSAttributedString`, negative `strokeWidth` (e.g.
  `-5.5`) eats inward into serif/thin strokes on `#000000` black cards. Always use
  `strokeWidth: 0` on `year_card` and `memorial_card`; use `-2.8` to `-3.2` only
  on video-overlaid subtitles and corner tags.
- **Vertical CJK `char_badge` Clipping**: Remove spaces before `\n` character
  stacking (`replacingOccurrences(of: " ", with: "")`) and measure exact
  `boundingRect` height so vertical badges anchor **top-down**
  (`y = topAnchorY - ceil(bounds.height)`), preventing 6–7 character names from
  clipping off the top 1080p edge.
- **English Nameplates**: Use horizontal Netflix/HBO-style corner badges (`5px`
  gold vertical bar + uppercase gold role + bold white name) in `top_left` /
  `top_right`.
### Word-Synced, Punctuation-Free, Green Active-Word Subtitles ("说到哪出到哪")
For **English** dialogue/narration, never dump whole future sentences onto the
screen at once; sync subtitles to exact spoken word flow *(for **Chinese**
translated-film dubs, render full localized sentence bars via
`compute_placed_subtitles()` matching the audio non-overlap shifts in
[references/zh-translated-dubbing-localization.md](./references/zh-translated-dubbing-localization.md))*:
- **Clean-Vocal Word Alignment**: Run `faster-whisper` (`small`,
  `word_timestamps=True`, `local_files_only=True` when cached) directly on
  Demucs-isolated `Cxx_clean_vo.wav` (not the raw clip with BGM). Reconcile
  recognized tokens against canonical `segments.json` `dialogue_lines` via
  `difflib.SequenceMatcher` (expanding informal ASR merges like `gonna` ->
  `going to` and normalizing number words) so proper nouns and digits stay
  100% accurate.
- **10 ms RMS Vocal-Onset Clamping**: Scan 10 ms RMS energy on `Cxx_clean_vo.wav`
  to snap orphan sentence-initial words pulled backward across silent shot cuts
  and trim greedy leading-silence stretches on long words (`> 0.45s`), while
  checking local peak energy so genuine dramatic pauses are never displaced.
- **Punctuation-Free Short Phrases**: Strip all sentence/clause punctuation
  (`.,!?;:—–-"“”()[]`) from displayed subtitles and `.srt`, preserving only
  internal contraction apostrophes (`you're`, `don't`, `nobody's`, `Let's`).
  Never cross speaker turns, sentence boundaries, or silence gaps `> 0.30s`
  (hide subtitles completely during silent shots); cap phrases at **max 5
  words / 28 chars** for 16:9 (9:16 limits defined in
  [references/youtube-shorts-funnel.md](./references/youtube-shorts-funnel.md))
  with anti-orphan rebalancing. Keep closing archival tribute epilogue lines in
  dignified static `Georgia-Bold`.
- **Zero-Jitter Emerald Green Highlight & Strip Compositing (16:9)**: Render
  `1920×180` RGBA PNG strips (`overlay=0:900:eof_action=pass`) via Swift
  `NSMutableAttributedString`. Keep font (`HelveticaNeue-Bold` `48pt`), stroke
  (`-3.0` black), and drop shadow identical across the phrase, overriding only
  `.foregroundColor` on the active word's UTF-16 `NSRange` to emerald green
  `#4ADE80` (`calibratedRed: 0.29, green: 0.87, blue: 0.50`) while inactive words
  stay warm white `#FCFAF5` (`0.99, 0.98, 0.96`) -> `0.0 px` layout jitter. Snap
  word-state intervals to 30fps integer frames and composite with ONE run-length
  `ffconcat` stream per clip (`fps=30,trim=duration=...,setpts=PTS-STARTPTS,format=rgba`).

- **`faster-whisper` on macOS (`av==19.0.2` & SOCKS proxy fix)**: Decode audio via
  `ffmpeg -f s16le -acodec pcm_s16le -ac 1 -ar 16000 pipe:1 -> np.float32 / 32768.0`,
  load cached models with `local_files_only=True` to bypass offline `httpx`
  SOCKS errors, or run via `uv run --with faster-whisper --with socksio`.
- **Media Downloads**: Always invoke `uvx yt-dlp` instead of assuming global `yt-dlp`.

---

## 5. Mandatory Pre-Mix & Final QA Gates

1. **Audition Every Clip (`read_file`)**: Inspect multi-frame contact sheets AND
   listen to every generated clip's MP3 extract before mastering. Sync
   `segments.json` `dialogue_lines` verbatim to any slight 1–2 word natural
   phrasing variations so subtitles never contradict spoken words.
   *(For IndexTTS2 post-dubbing, run a ~10-line casting pilot across distinct age/emotion roles and verify zero same-scene voice collisions via `read_file` before synthesizing all lines.)*
2. **Isolated Single-Word Stutter Splice**: If a close-up shot with stationary head
   framing repeats one word (e.g. `"conscience, conscience"`), check boundary
   frames first; when framing matches, trim the duplicate span with `xfade`
   (`0.12s`) + `acrossfade` (`0.08s`) on both raw video and Demucs clean vocals
   and verify via `read_file`.
3. **Progressive Subtitle Visual QA (`read_file`)**: Inspect a multi-frame
   contact sheet sampling consecutive word-highlight frames (`~0.2–0.3s` apart
   inside one phrase) plus silent shots to verify short 1–5 word chunks, zero
   punctuation, crisp `#4ADE80` highlighting with `0.0 px` layout jitter, and
   clean silent shots.
4. **FFT Cross-Correlation A/V Sync QA**: Verify waveform cross-correlation lag
   between both final masters (`16:9` & `9:16`) and source `Cxx_clean_vo.wav` /
   `act7_archival.mp4` stays within **`|lag| <= 5 ms`** across start, mid, late,
   and archival checkpoints.
5. **Final Mix Audit (`read_file`)**: Always verify `ffprobe` + `ebur128=peak=true`
   (`~-14` to `-15 LUFS`, `True Peak <= -1.0 dBFS`) plus 3 mix extracts (early
   ducking, key transition/memorial cue, finale chorus entry).

---

## 6. 9:16 YouTube Shorts Funnel Cut

Build 40–50s vertical Shorts solely by re-editing existing `16:9` master assets
(`clips/`, `*_clean_vo.wav`, archival finale, BGM stems)—**zero new AI video
generation**. Read [references/youtube-shorts-funnel.md](./references/youtube-shorts-funnel.md)
before authoring Short overlays or builds:
- **Never Center-Crop 16:9 Close-Ups**: Preserve full horizontal framing inside
  the `1080×1920` 3-tier letterbox geometry (`1080×608` centered at `y = 656`,
  top safe header, lower black subtitle/CTA band clear of bottom ~400px UI chrome).
- **Audio, QA & Funnel Gate**: Target `loudnorm=I=-14.0:TP=-2.0:LRA=7.0`
  pre-AAC (`vo_sc=0.14` post-speech), verify progressive vertical contact sheet +
  FFT A/V sync (`|lag| <= 5 ms`) + full MP3 extract via `read_file`, and link
  the full 16:9 video via YouTube Studio's **Related video** field (`youtube_metadata.md`).

---

## 7. Post-Acceptance Intermediate Asset Cleanup (Strict Gate)

After delivering the final masters, **always wait for explicit user feedback
confirming acceptance** before removing any files. Never auto-delete raw or
intermediate assets prior to user sign-off.

Once accepted, delete heavy intermediates (`master_work/`, raw `clips/`, `qa/`,
and redundant textless `*1080p_clean.mp4` unless requested) and retain release
masters (`*1080p_youtube.mp4` / `*1080p_final.mp4`, `*1080x1920_youtube.mp4`),
thumbnails, `.srt`, `youtube_metadata.md`, scripts/configs, and compact `refs/`.
Report freed disk space and retained deliverable paths.
