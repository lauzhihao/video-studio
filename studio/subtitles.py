"""
subtitles.py - SRT export and subtitle burn-in shared by /stickman (video shots)
and /stickman-long (image shots).

Subtitle rendering: the private Pillow pill renderer that used to live here is gone.
Every burned frame now comes from ``tools.subtitle_styles`` (the CapCut style
presets: karaoke_mint, karaoke_amber, bold_yellow_banner, neon_cyber_stroke,
frosted_minimal), so a project can never drift from the shared look again.

Card format (``out/subtitle_cards.json``, see SPEC section 2)::

    {"id": 1, "clip_id": 3, "text": "you are sitting in the backseat of a car,",
     "start": 1.09, "end": 2.84,
     "words": [{"word": "you", "start": 1.14, "end": 1.26}, ...]}

Invariant: ``" ".join(w["word"] for w in words) == text``. The renderer only
looks at ``words``; the legacy ``words_data`` key and the legacy per-shot
``{"en": [...], "zh": [...], "words": [...]}`` items are converted by
``cards_from_legacy`` (the zh line is no longer burned, it only goes to SRT).
Every English line goes through ``studio.subtitle_cards.sanitize_display_text``
first (em/en dashes become commas: the repo forbids the em dash in anything
written into a master or an SRT), and word timings are clamped inside the card.

Public API
----------
    format_timestamp_srt(seconds) -> "HH:MM:SS,mmm"
    generate_srt_files(subtitles, out_dir, prefix="subtitles") -> {"en", "zh", "bilingual"}
    cards_from_legacy(subtitles) -> List[dict]          # idempotent on unified cards
    load_cards(path) -> List[dict]
    cards_to_srt(cards, path) -> path
    probe_video(path) -> (width, height, fps, duration)
    probe_media(path) -> dict                            # + fps_str, nb_frames, audio_codec, has_audio
    burn_subtitles_to_video(video_in, video_out, cards, *, style="karaoke_mint", audio_path=None,
                            width=None, height=None, crf=18, preset="fast", progress_every=240) -> str
    burn_project(project_dir, *, video_in=None, video_out=None, cards=None, style=..., audio="auto",
                 crf=18, preset="fast", srt=True, width=None, height=None, allow_published=False) -> dict

The burn encodes to ``<out>.partial.mp4`` and swaps it in only after it reads back, and it
refuses to overwrite a master the ledger lists as published or scheduled.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from PIL import Image

from tools.subtitle_styles import (
    DEFAULT_STYLE_ID,
    PRESETS,
    SubtitleStyle,
    get_style,
    render_card_overlays,
)
from studio.ledger import locked_entry_for
from studio.manifest import Manifest, find_clip_video, preroll_sec, load_manifest, resolve_asset_path, shots_to_legacy_subtitles
from studio.subtitle_cards import sanitize_display_text
from studio.stitcher import TRANSITION_PLAN_NAME, file_sha256, verify_transition_output
from studio.super_resolution import verify_video_sr_base

FFMPEG = os.environ.get("STUDIO_FFMPEG", "ffmpeg")
FFPROBE = os.environ.get("STUDIO_FFPROBE", "ffprobe")

DEFAULT_CARDS_FILE = os.path.join("out", "subtitle_cards.json")
DEFAULT_BURN_OUTPUT = os.path.join("out", "final_1080p_en.mp4")
DEFAULT_MASTER_AUDIO = os.path.join("out", "master_audio.wav")
DEFAULT_SRT_OUTPUT = os.path.join("out", "subtitles_en.srt")
# Candidates for the shared selector; transition cuts must use their verified stitch.
BURN_INPUT_CANDIDATES = (
    os.path.join("out", "final_1080p_raw.mp4"),
    os.path.join("out", "final_stitched.mp4"),
)
# Audio codecs an .mp4/.mov container accepts with ``-c:a copy``.
_MP4_COPYABLE_AUDIO = {"aac", "mp3", "ac3", "eac3", "alac", "opus"}
_MP4_LIKE_EXT = {".mp4", ".m4v", ".mov"}
_PIPE_BUFFER = 10 ** 8

CardsInput = Union[str, Sequence[Dict[str, Any]]]


class PublishedMasterError(RuntimeError):
    """The burn target is a master the ledger lists as published or scheduled."""


def choose_burn_input(manifest: Manifest, project_dir: str, stitched_file: Optional[str] = None) -> str:
    """Choose a verified transition output or the current video SR master."""
    project_dir = os.path.abspath(project_dir)
    stitched = stitched_file or os.path.join(project_dir, BURN_INPUT_CANDIDATES[1])
    has_transitions = any(shot.transition_out for shot in manifest.clips)
    plan_path = os.path.join(project_dir, "out", TRANSITION_PLAN_NAME)
    if has_transitions or os.path.isfile(plan_path):
        output = verify_transition_output(manifest, project_dir)
        print(f"[*] burn input: verified transition output {output}")
        return output

    if manifest.asset_type == "video" and not manifest.image_shots():
        base = verify_video_sr_base(manifest, project_dir)
        raw = os.path.join(project_dir, BURN_INPUT_CANDIDATES[0])
        if not os.path.isfile(raw) or file_sha256(raw) != file_sha256(base):
            raise RuntimeError("video raw master is missing or stale; run `studio sr` before `studio burn`")
        return raw

    raw = os.path.join(project_dir, BURN_INPUT_CANDIDATES[0])
    if os.path.isfile(raw):
        newest_clip = max(
            (os.path.getmtime(path) for shot in manifest.clips
             if (path := find_clip_video(project_dir, shot.id))), default=0.0
        )
        info = probe_media(raw)
        duration = float(info.get("duration") or 0.0)
        if os.path.getmtime(raw) >= newest_clip and abs(duration - manifest.total_duration()) <= 0.5:
            return raw
        print("[!] stale raw master skipped; using the stitched cut (re-run `studio sr` to refresh video SR)")
    if os.path.isfile(stitched):
        return stitched
    raise FileNotFoundError(f"no current burn input in {project_dir}; run `studio stitch` / `studio sr`")


# ---------------------------------------------------------------------------
# SRT
# ---------------------------------------------------------------------------

def format_timestamp_srt(seconds: float) -> str:
    """``HH:MM:SS,mmm`` with proper millisecond carry (1.9996 -> 00:00:02,000)."""
    total_ms = max(0, int(round(float(seconds) * 1000)))
    hrs, rem = divmod(total_ms, 3_600_000)
    mins, rem = divmod(rem, 60_000)
    secs, millis = divmod(rem, 1000)
    return f"{hrs:02d}:{mins:02d}:{secs:02d},{millis:03d}"


def _join_lines(value: Any, sep: str) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return sep.join(str(v) for v in value if v is not None)
    return str(value)


def _en_text_of(item: Dict[str, Any]) -> str:
    """English line of a unified card (``text``) or a legacy item (``en`` list),
    sanitised for display: em/en dashes become ", " (never burned or written to
    an SRT), whitespace collapsed. Same rule as the M2 adapter, so a manifest
    ``vo_en`` with a dash renders identically on the Whisper and legacy paths."""
    if item.get("text") is not None:
        return sanitize_display_text(str(item["text"]))
    return sanitize_display_text(_join_lines(item.get("en"), " "))


def _zh_text_of(item: Dict[str, Any]) -> str:
    return _join_lines(item.get("zh"), "").strip()


def generate_srt_files(subtitles: List[dict], out_dir: str, prefix: str = "subtitles") -> Dict[str, str]:
    """Write ``<prefix>_en.srt``, ``<prefix>_zh.srt`` and ``<prefix>_bilingual.srt``.
    Accepts legacy per-shot items (``en``/``zh`` lists) and unified cards (``text``)."""
    os.makedirs(out_dir, exist_ok=True)
    en_path = os.path.join(out_dir, f"{prefix}_en.srt")
    zh_path = os.path.join(out_dir, f"{prefix}_zh.srt")
    bi_path = os.path.join(out_dir, f"{prefix}_bilingual.srt")

    with open(en_path, "w", encoding="utf-8") as f_en, \
         open(zh_path, "w", encoding="utf-8") as f_zh, \
         open(bi_path, "w", encoding="utf-8") as f_bi:
        idx = 1
        for sub in subtitles:
            t_start = format_timestamp_srt(float(sub.get("start", 0.0)))
            t_end = format_timestamp_srt(float(sub.get("end", 0.0)))
            en_text = _en_text_of(sub)
            zh_text = _zh_text_of(sub)
            f_en.write(f"{idx}\n{t_start} --> {t_end}\n{en_text}\n\n")
            f_zh.write(f"{idx}\n{t_start} --> {t_end}\n{zh_text}\n\n")
            f_bi.write(f"{idx}\n{t_start} --> {t_end}\n{zh_text}\n{en_text}\n\n")
            idx += 1

    print(f"[+] Exported SRT files:\n  - {en_path}\n  - {zh_path}\n  - {bi_path}")
    return {"en": en_path, "zh": zh_path, "bilingual": bi_path}


def cards_to_srt(cards: CardsInput, path: str) -> str:
    """Unified cards (or legacy items) -> one monolingual SRT at ``path``."""
    normalized = cards_from_legacy(_coerce_cards(cards))
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        for idx, card in enumerate(normalized, 1):
            f.write(f"{idx}\n{format_timestamp_srt(card['start'])} --> {format_timestamp_srt(card['end'])}\n"
                    f"{card['text']}\n\n")
    print(f"[+] SRT: {len(normalized)} cues -> {path}")
    return path


# ---------------------------------------------------------------------------
# Card normalisation
# ---------------------------------------------------------------------------

def _coerce_cards(cards: CardsInput) -> List[Dict[str, Any]]:
    if isinstance(cards, str):
        return load_cards(cards)
    return [c for c in cards if isinstance(c, dict)]


def load_cards(path: str) -> List[Dict[str, Any]]:
    """Read a cards JSON file (array, or an object with a ``cards`` array) and normalise it."""
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if isinstance(data, dict):
        data = data.get("cards") or data.get("subtitles") or []
    if not isinstance(data, list):
        raise ValueError(f"{path}: expected a JSON array of subtitle cards")
    return cards_from_legacy([c for c in data if isinstance(c, dict)])


def _normalize_words(raw: Any) -> List[Dict[str, Any]]:
    """``[{word,start,end}]`` with floats; anything malformed yields an empty list."""
    if not isinstance(raw, (list, tuple)):
        return []
    out: List[Dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict) or item.get("word") is None:
            return []
        try:
            start = float(item.get("start", 0.0))
            end = float(item.get("end", start))
        except (TypeError, ValueError):
            return []
        out.append({"word": str(item["word"]).strip(), "start": round(start, 3), "end": round(max(end, start), 3)})
    return out


def cards_from_legacy(subtitles: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Convert any of the three shapes the repo has produced into unified cards.

    * unified card             ``{id, clip_id, text, start, end, words}``
    * discipline card          ``{clip_id, text, start, end, words_data, card_id}``
    * legacy per-shot subtitle ``{start, end, en: [...], zh: [...], words | words_data}``

    The display text is the source of truth: when the word count matches, word
    spellings are replaced by the text tokens so ``" ".join(words) == text``;
    when it does not match, ``words`` is dropped and the renderer falls back to
    proportional timing. Word timings are clamped into ``[start, end]`` (same as
    ``subtitle_cards.time_groups``) so a card never paints outside its own window.
    ``zh`` is carried along for SRT export only. Items with no English text are
    skipped. Idempotent on already unified cards.
    """
    cards: List[Dict[str, Any]] = []
    for idx, sub in enumerate(subtitles, 1):
        if not isinstance(sub, dict):
            continue
        text = _en_text_of(sub)
        words = _normalize_words(sub.get("words") if sub.get("words") is not None else sub.get("words_data"))
        if not text and words:
            text = " ".join(w["word"] for w in words)
            text = " ".join(text.split())
        tokens = text.split()
        if not tokens:
            print(f"[!] subtitle item {idx} has no English text, skipped")
            continue
        if words and len(words) == len(tokens):
            words = [{"word": tok, "start": w["start"], "end": w["end"]} for tok, w in zip(tokens, words)]
        elif words:
            print(f"[!] subtitle item {idx}: {len(words)} word timings vs {len(tokens)} tokens, "
                  f"falling back to proportional karaoke timing")
            words = []

        try:
            start = float(sub.get("start", words[0]["start"] if words else 0.0))
        except (TypeError, ValueError):
            start = words[0]["start"] if words else 0.0
        try:
            end = float(sub.get("end", words[-1]["end"] if words else start))
        except (TypeError, ValueError):
            end = words[-1]["end"] if words else start
        start = max(0.0, start)
        end = max(end, start)
        if words:
            clamped: List[Dict[str, Any]] = []
            for w in words:
                w_start = min(max(w["start"], start), end)
                w_end = min(max(w["end"], w_start), end)
                clamped.append({"word": w["word"], "start": round(w_start, 3), "end": round(w_end, 3)})
            words = clamped

        card: Dict[str, Any] = {
            "id": int(sub["id"]) if isinstance(sub.get("id"), (int, float)) else len(cards) + 1,
            "text": text,
            "start": round(start, 3),
            "end": round(end, 3),
        }
        if sub.get("clip_id") is not None:
            try:
                card["clip_id"] = int(sub["clip_id"])
            except (TypeError, ValueError):
                pass
        if words:
            card["words"] = words
        zh = _zh_text_of(sub)
        if zh:
            card["zh"] = zh
        for extra_k in ("speaker", "style", "style_name"):
            if sub.get(extra_k):
                card[extra_k] = sub[extra_k]
        cards.append(card)
    return cards


# ---------------------------------------------------------------------------
# Probing
# ---------------------------------------------------------------------------

def _run_ffprobe(args: List[str]) -> Optional[Dict[str, Any]]:
    try:
        res = subprocess.run([FFPROBE, "-v", "error", "-of", "json", *args], capture_output=True, text=True)
    except FileNotFoundError:
        print(f"[!] {FFPROBE} not found on PATH")
        return None
    if res.returncode != 0:
        return None
    try:
        return json.loads(res.stdout or "{}")
    except json.JSONDecodeError:
        return None


def _parse_rate(value: Any) -> float:
    try:
        num, _, den = str(value or "").partition("/")
        num_f = float(num)
        den_f = float(den) if den else 1.0
        return num_f / den_f if den_f > 0 else 0.0
    except (TypeError, ValueError):
        return 0.0


def probe_media(path: str) -> Dict[str, Any]:
    """Video geometry, frame rate, duration and audio codec via ffprobe.

    Keys: ``width, height, fps, fps_str, duration, nb_frames, has_video, has_audio, audio_codec``.
    ``fps_str`` is the exact rational (``"24000/1001"``) to hand back to ffmpeg ``-r``.
    Missing values degrade to 0 / None, never raise."""
    info: Dict[str, Any] = {
        "width": 0, "height": 0, "fps": 0.0, "fps_str": "", "duration": 0.0, "nb_frames": 0,
        "has_video": False, "has_audio": False, "audio_codec": None, "audio_channels": 0,
    }
    data = _run_ffprobe(["-show_entries",
                         "stream=index,codec_type,codec_name,width,height,r_frame_rate,avg_frame_rate,"
                         "duration,nb_frames,channels:format=duration", path])
    if not data:
        return info
    fmt_duration = 0.0
    try:
        fmt_duration = float((data.get("format") or {}).get("duration") or 0.0)
    except (TypeError, ValueError):
        pass
    video_seen = audio_seen = False
    for st in data.get("streams") or []:
        ctype = st.get("codec_type")
        if ctype == "video" and not video_seen:
            video_seen = True
            info["has_video"] = True
            info["width"] = int(st.get("width") or 0)
            info["height"] = int(st.get("height") or 0)
            r_rate = str(st.get("r_frame_rate") or "")
            a_rate = str(st.get("avg_frame_rate") or "")
            fps = _parse_rate(r_rate)
            fps_str = r_rate
            if fps <= 0 or fps > 240:
                fps, fps_str = _parse_rate(a_rate), a_rate
            info["fps"], info["fps_str"] = fps, fps_str
            try:
                info["duration"] = float(st.get("duration") or 0.0)
            except (TypeError, ValueError):
                info["duration"] = 0.0
            try:
                info["nb_frames"] = int(st.get("nb_frames") or 0)
            except (TypeError, ValueError):
                info["nb_frames"] = 0
        elif ctype == "audio" and not audio_seen:
            audio_seen = True
            info["has_audio"] = True
            info["audio_codec"] = st.get("codec_name")
            try:
                info["audio_channels"] = int(st.get("channels") or 0)
            except (TypeError, ValueError):
                info["audio_channels"] = 0
    if info["duration"] <= 0:
        info["duration"] = fmt_duration
    return info


def probe_video(video_path: str) -> Tuple[int, int, float, float]:
    """Backwards compatible ``(width, height, fps, duration)`` with 1280x720@24 defaults."""
    info = probe_media(video_path)
    w = info["width"] or 1280
    h = info["height"] or 720
    fps = info["fps"] or 24.0
    return (w, h, fps, float(info["duration"] or 0.0))


# ---------------------------------------------------------------------------
# Burn-in
# ---------------------------------------------------------------------------

def _card_span(card: Dict[str, Any]) -> Tuple[float, float]:
    """Time window a card paints: exactly its own start/end. ``cards_from_legacy``
    clamps word timings inside it, so a stray word end never bleeds into the next
    card's window (the source renderers bounded display by card start/end too)."""
    return float(card["start"]), float(card["end"])


def _render_states(card: Dict[str, Any], style: SubtitleStyle, width: int, height: int) -> List[Dict[str, Any]]:
    """``render_card_overlays`` for one card, each state cropped to the row band it
    actually paints (full width, rows y0..y1) so per-frame compositing touches a
    strip instead of the whole 1080p frame. Distinct overlay objects are cropped once."""
    states: List[Dict[str, Any]] = []
    crop_cache: Dict[int, Tuple[Optional[Image.Image], int, int]] = {}
    for ov in render_card_overlays(card, style, width, height):
        overlay = ov["overlay"]
        key = id(overlay)
        if key not in crop_cache:
            bbox = overlay.getbbox()
            if bbox is None:
                crop_cache[key] = (None, 0, 0)
            else:
                y0 = max(0, int(bbox[1]))
                y1 = min(height, int(bbox[3]))
                band = overlay.crop((0, y0, width, y1)) if y1 > y0 else None
                crop_cache[key] = (band, y0, y1)
        band, y0, y1 = crop_cache[key]
        states.append({"start": float(ov["start"]), "end": float(ov["end"]), "band": band, "y0": y0, "y1": y1})
    states.sort(key=lambda s: (s["start"], s["end"]))
    return states


def _partial_path(path: str) -> str:
    """Write intermediate encode to /tmp to avoid macOS provenance and download locks."""
    import tempfile
    ext = os.path.splitext(path)[1]
    fd, tmp_path = tempfile.mkstemp(prefix="studio_burn_", suffix=ext, dir="/tmp")
    os.close(fd)
    return tmp_path


def _remove_quietly(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


def _tail(handle) -> str:
    try:
        handle.seek(0)
        data = handle.read()
    except (OSError, ValueError):
        return ""
    return data[-2000:].decode("utf-8", "replace").strip()


def _audio_args(video_in: str, audio_path: Optional[str], video_out: str,
                src_info: Dict[str, Any]) -> Tuple[List[str], List[str], str]:
    """(extra inputs, map/codec args, human summary) for the encoder command."""
    out_ext = os.path.splitext(video_out)[1].lower()
    if audio_path:
        if not os.path.isfile(audio_path):
            raise FileNotFoundError(f"audio_path not found: {audio_path}")
        a_info = probe_media(audio_path)
        if not a_info["has_audio"]:
            raise ValueError(f"audio_path has no audio stream: {audio_path}")
        return (["-i", audio_path],
                ["-map", "1:a:0", "-c:a", "aac", "-b:a", "320k", "-ar", "48000"],
                f"replaced by {os.path.basename(audio_path)} ({a_info['audio_codec']}) -> aac 320k 48k")
    if src_info["has_audio"]:
        codec = str(src_info.get("audio_codec") or "")
        if out_ext in _MP4_LIKE_EXT and codec not in _MP4_COPYABLE_AUDIO:
            print(f"[!] source audio codec {codec!r} cannot be copied into {out_ext}, re-encoding to aac")
            return (["-i", video_in],
                    ["-map", "1:a:0", "-c:a", "aac", "-b:a", "320k", "-ar", "48000"],
                    f"source {codec} -> aac 320k 48k")
        return ["-i", video_in], ["-map", "1:a:0", "-c:a", "copy"], f"source {codec} copied"
    return [], ["-an"], "no audio track (-an)"


def burn_subtitles_to_video(
    video_in: str,
    video_out: str,
    cards: CardsInput,
    *,
    style: str = DEFAULT_STYLE_ID,
    audio_path: Optional[str] = None,
    width: Optional[int] = None,
    height: Optional[int] = None,
    crf: int = 18,
    preset: str = "fast",
    progress_every: int = 240,
    preroll_sec: float = 0.0,
) -> str:
    """Composite subtitle cards onto ``video_in`` and encode ``video_out``.

    * Overlays come from ``tools.subtitle_styles.render_card_overlays`` with the
      preset named by ``style``; nothing is drawn here.
    * Frames stream through two ffmpeg processes as rgb24 rawvideo. Cards are
      sorted once; a single forward pointer picks the active card and, inside it,
      the active karaoke state. Between two word states (a pause inside the
      card) the previous state is held, so the pill never blinks out
      mid-sentence. A card's states are rendered when the stream reaches it and
      released when it ends, so memory stays at one card's worth of overlays
      even for a 15 minute long-form master.
    * ``cards`` may be unified cards, legacy items, or a path to a cards JSON.
    * ``audio_path`` set: ``-map 1:a -c:a aac -b:a 320k -ar 48000`` from that file.
      Otherwise the source track is copied (re-encoded to aac only when the codec
      cannot live in .mp4); a silent source gets ``-an``.
    * ``preroll_sec`` holds the first frame for that long before the video starts
      (``tpad``), so the mastered audio's silent head has a picture. Cards must already
      carry the same offset (``studio cards`` applies it from ``audio.preroll_sec``).
    * Output length follows the video (``-t <video duration>``, else ``-shortest``).
    Raises RuntimeError when either ffmpeg process exits non-zero.
    """
    if not os.path.isfile(video_in):
        raise FileNotFoundError(f"video_in not found: {video_in}")
    style_obj = get_style(style)
    src = probe_media(video_in)
    if not src["has_video"] or src["width"] <= 0 or src["height"] <= 0:
        raise RuntimeError(f"ffprobe found no video stream in {video_in}")
    fps = float(src["fps"]) if src["fps"] > 0 else 24.0
    fps_str = src["fps_str"] or f"{fps:g}"
    duration = float(src["duration"] or 0.0)

    w = int(width or src["width"])
    h = int(height or src["height"])
    if w % 2 or h % 2:
        w, h = w - (w % 2), h - (h % 2)
        print(f"[!] odd frame size, encoding at {w}x{h} (yuv420p needs even dimensions)")
    scale_filter = None
    if (w, h) != (src["width"], src["height"]):
        scale_filter = f"scale={w}:{h}:flags=lanczos"
        print(f"[*] scaling {src['width']}x{src['height']} -> {w}x{h} before compositing")

    normalized = cards_from_legacy(_coerce_cards(cards))
    spans: List[Tuple[float, float, Dict[str, Any]]] = []
    for card in normalized:
        s0, e0 = _card_span(card)
        if e0 <= s0:
            continue
        if duration > 0 and s0 >= duration:
            continue
        spans.append((s0, e0, card))
    spans.sort(key=lambda item: (item[0], item[1]))
    if not spans:
        print("[!] no subtitle cards fall inside the video, output will be a plain transcode")

    extra_inputs, audio_map, audio_summary = _audio_args(video_in, audio_path, video_out, src)
    total_frames = int(round(duration * fps)) if duration > 0 else (src["nb_frames"] or 0)
    print(f"[*] Burning {len(spans)} cards with style '{style_obj.id}' ({style_obj.display_name}) "
          f"onto {os.path.basename(video_in)}: {w}x{h} @ {fps:.3f}fps, {duration:.2f}s, audio {audio_summary}")

    os.makedirs(os.path.dirname(os.path.abspath(video_out)) or ".", exist_ok=True)
    out_ext = os.path.splitext(video_out)[1].lower()

    head = max(0.0, float(preroll_sec))
    if head > 0:
        duration += head
        total_frames = int(round(duration * fps))
        print(f"[*] preroll {head:.2f}s: holding the first frame before the cut starts")
    cmd_in = [FFMPEG, "-v", "error", "-nostdin", "-i", video_in, "-map", "0:v:0", "-an", "-sn", "-dn"]
    vf = ([f"tpad=start_duration={head:.3f}:start_mode=clone"] if head > 0 else []) + \
         ([scale_filter] if scale_filter else [])
    if vf:
        cmd_in += ["-vf", ",".join(vf)]
    cmd_in += ["-f", "rawvideo", "-pix_fmt", "rgb24", "-"]

    cmd_out = [FFMPEG, "-y", "-v", "error",
               "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{w}x{h}", "-r", fps_str, "-i", "-"]
    cmd_out += extra_inputs
    cmd_out += ["-map", "0:v:0"] + audio_map
    cmd_out += ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", str(preset), "-crf", str(int(crf))]
    if out_ext in _MP4_LIKE_EXT:
        cmd_out += ["-movflags", "+faststart"]
    cmd_out += (["-t", f"{duration:.3f}"] if duration > 0 else ["-shortest"])
    # Encode next to the target and swap it in only once it reads back: +faststart
    # writes the moov atom last, so a run that dies half way must never own the
    # real file name (2026-09-17 that left a shipped master unreadable).
    partial = _partial_path(video_out)
    cmd_out += [partial]

    frame_size = w * h * 3
    row_bytes = w * 3
    frame_idx = 0
    n_spans = len(spans)
    card_ptr = 0
    states: Optional[List[Dict[str, Any]]] = None
    state_ptr = 0

    err_in = tempfile.TemporaryFile(mode="w+b")
    err_out = tempfile.TemporaryFile(mode="w+b")
    proc_in = proc_out = None
    pipe_broken = False  # encoder died under us (EPIPE on its stdin)
    rc_in = rc_out = None
    try:
        try:
            proc_in = subprocess.Popen(cmd_in, stdout=subprocess.PIPE, stderr=err_in, bufsize=_PIPE_BUFFER)
            proc_out = subprocess.Popen(cmd_out, stdin=subprocess.PIPE, stderr=err_out, bufsize=_PIPE_BUFFER)
        except FileNotFoundError as exc:
            raise RuntimeError(f"{FFMPEG} not found on PATH") from exc
        assert proc_in.stdout is not None and proc_out.stdin is not None
        reader = proc_in.stdout
        writer = proc_out.stdin

        try:
            while True:
                raw = reader.read(frame_size)
                if not raw or len(raw) < frame_size:
                    break
                t = frame_idx / fps

                while card_ptr < n_spans and spans[card_ptr][1] <= t:
                    card_ptr += 1
                    states = None
                active: Optional[Dict[str, Any]] = None
                if card_ptr < n_spans and spans[card_ptr][0] <= t:
                    if states is None:
                        current_card = spans[card_ptr][2]
                        card_style_name = current_card.get("style") or current_card.get("style_name")
                        if not card_style_name:
                            spk = str(current_card.get("speaker", "")).upper()
                            if spk in ("MAN", "ME", "我", "PROTAGONIST", "POV"):
                                card_style_name = "karaoke_cyan"
                            elif spk in ("DOG", "HUSKY", "狗"):
                                card_style_name = "karaoke_amber"
                        c_style_obj = get_style(card_style_name) if card_style_name else style_obj
                        states = _render_states(current_card, c_style_obj, w, h)
                        state_ptr = 0
                    while state_ptr < len(states) and states[state_ptr]["end"] <= t:
                        state_ptr += 1
                    if state_ptr < len(states) and states[state_ptr]["start"] <= t:
                        active = states[state_ptr]
                    elif state_ptr > 0:
                        # intra-card word gap (or the tail): hold the last state instead of blanking
                        active = states[state_ptr - 1]
                    elif states:
                        active = states[0]

                if active is not None and active["band"] is not None:
                    y0, y1 = active["y0"], active["y1"]
                    off0, off1 = y0 * row_bytes, y1 * row_bytes
                    strip = Image.frombytes("RGB", (w, y1 - y0), raw[off0:off1]).convert("RGBA")
                    strip = Image.alpha_composite(strip, active["band"]).convert("RGB")
                    view = memoryview(raw)
                    writer.write(view[:off0])
                    writer.write(strip.tobytes())
                    writer.write(view[off1:])
                else:
                    writer.write(raw)

                frame_idx += 1
                if progress_every > 0 and frame_idx % progress_every == 0:
                    pct = (frame_idx / total_frames * 100.0) if total_frames > 0 else 0.0
                    print(f"[*] burn: {frame_idx}/{total_frames or '?'} frames ({t:.1f}s, {pct:.0f}%)", flush=True)
            writer.close()
        except BrokenPipeError:
            pipe_broken = True
            proc_in.kill()  # the decoder is still streaming into a dead pipe; stop it
            try:
                writer.close()
            except (BrokenPipeError, OSError):
                pass
        reader.close()
        rc_in = proc_in.wait()
        rc_out = proc_out.wait()
    except BaseException:
        _remove_quietly(partial)
        raise
    finally:
        for proc in (proc_in, proc_out):
            if proc is not None and proc.poll() is None:
                proc.kill()
                proc.wait()
        tail_in, tail_out = _tail(err_in), _tail(err_out)
        err_in.close()
        err_out.close()

    try:
        if rc_out != 0 or pipe_broken:
            raise RuntimeError(f"ffmpeg encoder exited {rc_out} for {video_out}: {tail_out}")
        if rc_in != 0:
            raise RuntimeError(f"ffmpeg decoder exited {rc_in} for {video_in}: {tail_in}")
        if frame_idx == 0:
            raise RuntimeError(f"decoder produced no frames from {video_in}: {tail_in}")
        if not os.path.isfile(partial) or os.path.getsize(partial) == 0:
            raise RuntimeError(f"encoder wrote nothing to {partial}: {tail_out}")
        written = probe_media(partial)
        if not written["has_video"] or written["duration"] <= 0:
            raise RuntimeError(f"encoder output does not read back as a video: {partial}")
    except BaseException:
        _remove_quietly(partial)
        raise
    import shutil
    shutil.move(partial, video_out)
    if total_frames and abs(frame_idx - total_frames) > 2:
        print(f"[!] composited {frame_idx} frames, expected about {total_frames}")

    size_mb = os.path.getsize(video_out) / 1048576.0
    print(f"[+] Burned {len(spans)} cards over {frame_idx} frames -> {video_out} ({size_mb:.1f} MB)")
    return video_out


# ---------------------------------------------------------------------------
# Project level entry (what the CLI calls)
# ---------------------------------------------------------------------------

def _resolve_project_path(project_dir: str, value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    if os.path.isabs(value):
        return value
    return resolve_asset_path(project_dir, value)


def burn_project(
    project_dir: str,
    *,
    video_in: Optional[str] = None,
    video_out: Optional[str] = None,
    cards: Optional[CardsInput] = None,
    style: str = DEFAULT_STYLE_ID,
    audio: Optional[str] = "auto",
    crf: int = 18,
    preset: str = "fast",
    srt: bool = True,
    width: Optional[int] = None,
    height: Optional[int] = None,
    allow_published: bool = False,
) -> Dict[str, Any]:
    """Resolve a project's burn inputs and run ``burn_subtitles_to_video``.

    video_in   default: verified transition stitch, else a current raw master or stitch
    video_out  default: out/final_1080p_en.mp4; refused when the ledger lists it as a
               published / scheduled master (write a new cut to a new file instead)
               unless ``allow_published``
    cards      path or list; default out/subtitle_cards.json, else one legacy card
               per shot from the manifest (``shots_to_legacy_subtitles``)
    audio      "auto" (out/master_audio.wav when present, else keep the source track),
               "none" (keep the source track), or a path to the mastered audio
    srt        also write out/subtitles_en.srt from the same cards
    Returns ``{video_in, video_out, cards_source, n_cards, audio, srt, style}``.
    """
    project_dir = os.path.abspath(project_dir)
    manifest = load_manifest(project_dir)

    out_path = _resolve_project_path(project_dir, video_out) or os.path.join(project_dir, DEFAULT_BURN_OUTPUT)
    locked = None if allow_published else locked_entry_for(out_path)
    if locked:
        raise PublishedMasterError(
            f"{out_path} is the {locked.get('status', '').lower()} master of '{locked.get('title')}' "
            f"({locked.get('youtube_video_id') or locked.get('project_slug')}); it is not overwritten. "
            f"Burn a new cut to a new file (--out out/final_1080p_en.v2.mp4) and upload it as a new video.")

    in_path = _resolve_project_path(project_dir, video_in)
    transition_plan = os.path.join(project_dir, "out", TRANSITION_PLAN_NAME)
    if any(shot.transition_out for shot in manifest.clips) or os.path.isfile(transition_plan):
        verified = choose_burn_input(manifest, project_dir)
        if in_path and os.path.realpath(in_path) != os.path.realpath(verified):
            raise RuntimeError(
                f"transition projects must burn the verified output {verified}; "
                "remove the explicit video input and run `studio stitch` first"
            )
        in_path = verified
    elif not in_path:
        in_path = choose_burn_input(manifest, project_dir)
    if not in_path or not os.path.isfile(in_path):
        raise FileNotFoundError(
            f"no burn input in {project_dir} (tried {', '.join(BURN_INPUT_CANDIDATES)}); pass video_in")

    cards_source: str
    if cards is None:
        default_cards = os.path.join(project_dir, DEFAULT_CARDS_FILE)
        if os.path.isfile(default_cards):
            card_list = load_cards(default_cards)
            cards_source = default_cards
        else:
            card_list = cards_from_legacy(shots_to_legacy_subtitles(manifest))
            cards_source = f"{manifest.source_file} (one legacy card per shot)"
            print(f"[!] {DEFAULT_CARDS_FILE} not found, burning one card per shot from the manifest; "
                  f"run `studio cards` for Whisper-aligned karaoke")
    elif isinstance(cards, str):
        cards_path = _resolve_project_path(project_dir, cards) or cards
        card_list = load_cards(cards_path)
        cards_source = cards_path
    else:
        card_list = cards_from_legacy(cards)
        cards_source = "<in-memory>"

    audio_path: Optional[str] = None
    audio_mode = (audio or "none").strip()
    if audio_mode.lower() == "auto":
        candidate = os.path.join(project_dir, DEFAULT_MASTER_AUDIO)
        if os.path.isfile(candidate):
            audio_path = candidate
        else:
            print(f"[*] audio=auto: {DEFAULT_MASTER_AUDIO} not found, keeping the source audio track")
    elif audio_mode.lower() != "none":
        audio_path = _resolve_project_path(project_dir, audio_mode)

    print(f"[*] Project {manifest.project_slug}: {len(card_list)} cards from {cards_source}")
    burn_subtitles_to_video(in_path, out_path, card_list, style=style, audio_path=audio_path,
                            width=width, height=height, crf=crf, preset=preset,
                            preroll_sec=preroll_sec(manifest))

    srt_path: Optional[str] = None
    if srt:
        srt_path = cards_to_srt(card_list, os.path.join(project_dir, DEFAULT_SRT_OUTPUT))

    return {
        "video_in": in_path,
        "video_out": out_path,
        "cards_source": cards_source,
        "n_cards": len(card_list),
        "audio": audio_path,
        "srt": srt_path,
        "style": get_style(style).id,
    }


__all__ = [
    "DEFAULT_STYLE_ID", "PRESETS",
    "DEFAULT_CARDS_FILE", "DEFAULT_BURN_OUTPUT", "DEFAULT_MASTER_AUDIO", "DEFAULT_SRT_OUTPUT",
    "BURN_INPUT_CANDIDATES",
    "format_timestamp_srt", "generate_srt_files", "cards_to_srt",
    "cards_from_legacy", "load_cards",
    "probe_video", "probe_media",
    "burn_subtitles_to_video", "burn_project", "PublishedMasterError", "choose_burn_input",
]
