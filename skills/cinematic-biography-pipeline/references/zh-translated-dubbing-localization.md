# Chinese Translated-Film Dubbing & Localization Guide

Reference manual for both **native H3 Mandarin generation** and **IndexTTS2 post-dubbing localization** (上译厂 / CCTV-6 戏剧化译制腔).

---

## A. Translated-Film Script Grammar (译制体台词规范)

- Open emotional beats with classic dubbing exclamations and vocatives:
  *哦不，…… / 瞧瞧…… / 听着，我的老伙计 / 看在上帝的份上 / 孩子，记住我的话 / 亲爱的*。
- Use heightened dramatic phrasing instead of flat casual/internet slang:
  *你这是个愚蠢的决定！ / 这简直不可理喻！ / 我发誓…… / 绝不为此买单*。

---

## B. 9-Archetype Studio Voice Bank & H3 Prompt Matrix

Use the verified, copyright-clean `24 kHz` mono anchor library in `<VIDEO_STUDIO_ROOT>/references/classic-dubbing-zh/` (bind up to 3 recurring roles per clip via `<Audio 1–3>` in H3, and steer other roles via matching prompt descriptors):

1. `zh_dub_01_child.wav` — **儿童（8–12岁）**: *"crystal-clear, articulate classic Chinese translated-film child dubbing voice (stage-clear diction, never mumbled)"*
2. `zh_dub_02_teen_boy.wav` — **少年（14–18岁）**: *"bright, youthful, expressive classic Chinese translated-film teenage dubbing voice"*
3. `zh_dub_03_young_male.wav` — **青年男（20–35岁）**: *"bright, aristocratic, soaring classic Chinese translated-film leading-man dubbing voice"*
4. `zh_dub_04_young_female.wav` — **青年女（20–35岁）**: *"warm, melodious, graceful classic Chinese translated-film young-woman dubbing voice"*
5. `zh_dub_05_mid_male_drama.wav` — **中年男（35–55岁）**: *"crisp, resonant chest voice with classic 1980s Chinese translated-film dramatic confrontation cadence"*
6. `zh_dub_06_mid_female.wav` — **中年女（35–55岁）**: *"sharp, poised, authoritative classic Chinese translated-film mature-woman dubbing voice"*
7. `zh_dub_07_elder_male.wav` — **老年男（60+岁）**: *"deep, gravelly, authoritative classic Chinese translated-film elderly-man dubbing voice"*
8. `zh_dub_08_elder_female.wav` — **老年女（60+岁）**: *"steady, tender, dignified classic Chinese translated-film elderly-woman dubbing voice"*
9. `zh_dub_09_narrator.wav` — **译制片旁白**: *"studio-clean, rich broadcast baritone classic Chinese translated-film documentary narrator"*

---

## C. Post-Production IndexTTS2 Localization SOP (No H3 Regen)

Use this workflow when dubbing and fully localizing an already-mastered English `cinematic-biography-pipeline` film into Chinese dramatic translated-film style **without regenerating H3 video**.

### 1. Casting & Pure-Chinese Theatrical Voice Anchors

1. **Zero Cross-Lingual EN→ZH Cloning**:
   - Do **not** clone English character stems into Chinese; IndexTTS2 carries English stress timing and vowel flattening into Mandarin ("外国人说中文"生涩感).
2. **Anchor Preparation (`24 kHz` mono, `-16.0 LUFS`)**:
   - Combine verified clean anchors in `<VIDEO_STUDIO_ROOT>/references/classic-dubbing-zh/` with Demucs-separated (`htdemucs --two-stems=vocals`) classic pure-Chinese stage/translated-film excerpts (`zh_th_*`).
   - Reject muffled early optical rips (bandwidth loss degrades TTS cloning); audition every cleaned prompt via `read_file` and upload to `$VS_GPU_HOST:/opt/index-tts/prompts/`.
3. **Zero Same-Scene Collision & Pilot Gate**:
   - Map `C01..Cxx` roles in `dubbing_timeline_zh.json` so speakers sharing a scene or adjacent cut never share the same `voice_ref`.
   - Synthesize a representative ~10-part pilot first (`$INDEXTTS2_URL`, `{"model": "indextts2", "input": ..., "voice": ...}`) and confirm timbre, dramatic lift, and character separation via `read_file` before running `--force` on all cues.

### 2. Per-Cue Synthesis, Silence Trim & Time-Fit

Follow the pattern in `synth_dub_indextts2.py`:
- **Silence Trim**: Scan 10 ms RMS energy; trim leading/trailing dead air at `-40 dB` below peak RMS with `20 ms` padding.
- **Tempo & Loudness Fit**:
  - Compute `allowed_dur = min(end_s + 0.25, next_start - 0.10) - start_s` (bounded cleanly before the archival finale `ACT7_START`).
  - Speed up with `atempo` only when needed and **cap at `1.28x`** to preserve theatrical phrasing without chipmunk distortion.
  - Apply `highpass=f=80`, normalize each part to **`-16.0 LUFS`**, and limit peaks at `-1.5 dB`.

### 3. Non-Overlap VO Assembly & Archival Finale Crossfade

Follow `mix_zh_dub.py`:
- **Non-Overlap Placement**: Place each 48 kHz fitted cue sequentially with `place_s = max(start_s, prev_end_s + 0.08)` so fast multi-part exchanges never collide; verify the last Chinese cue ends cleanly before `ACT7_START`.
- **BGM/SFX Bed & Ducking**: Run Demucs non-vocal stem (`bed_no_vocals`) under `highpass=f=80,equalizer=f=2500:t=q:w=1.2:g=-2.5` and `sidechaincompress=threshold=0.035:ratio=2.8:attack=80:release=320:makeup=1`.
- **Untouched Archival Finale**: Normalize the dubbed body to `-14.0 LUFS` (`alimiter=-1.5dB`), then splice into the untouched original `ACT7` archival track using `acrossfade=d=0.20:c1=qsin:c2=qsin`.

### 4. Full Visual Localization & Verification

Follow `master_steve_jobs_zh.py` + `render_overlays_zh.swift`:
- **Text-Free Base Clips**: Always composite onto clean un-subtitled `clips/Cxx` + untouched archival `ACT7` (never onto already burned English masters).
- **Subtitle Sync Parity**: Replicate the exact `MIN_GAP_S = 0.08` non-overlap shift (`compute_placed_subtitles()`) when scheduling both burned Chinese subtitle PNGs and external `.srt` cues so visuals match shifted spoken timing.
- **Localized Overlays**: Regenerate all `char_badge`, `era_tag`, `chapter_title`, `year_card` / `memorial_card`, and `epilogue` overlays in Chinese.
- **MKV Cache Validator**: Check `ffprobe -show_entries format=duration` against `expected_nf / 30.0` (`< 0.025s` delta) rather than `stream=nb_frames` (which returns `N/A` in MKV headers).
- **Mandatory Dual QA (`read_file`)**:
  1. Audition 3 mixed audio extracts (early dialogue + BGM ducking, mid climax/card, transition into untouched `ACT7`).
  2. Inspect a 12-frame `3x4` final QA contact sheet verifying all Chinese overlays/subtitles and zero leftover English text, plus `ffprobe` + `ebur128` metrics (`1920x1080`, `30/1 fps`, integrated `~-13 to -14 LUFS`).
