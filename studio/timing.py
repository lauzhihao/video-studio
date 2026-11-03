"""
timing.py - Voiceover-first duration engine (SPEC M1, FIX 2.2).

The narration owns the clock. Every shot that names a cue range
(``cue_start`` .. ``cue_end``, 1-based indices into the voiceover SRT/VTT)
gets its timing from the recorded voiceover instead of from a number a
human typed into the plan:

* image shots (long-form Ken Burns, no ``snap_palette``): ``start_sec`` /
  ``end_sec`` are the cue boundaries and ``duration_sec`` is their difference.
  This is byte-for-byte what the old ``build_storyboard.py`` produced.
* video shots (short-form, ``snap_palette`` such as ``[4, 6, 8, 10]``): the
  generator only renders fixed lengths, so ``duration_sec`` becomes the
  smallest palette entry that still holds ``speech + head + tail``; the
  timeline is then rebuilt cumulatively. ``shot.extra["speech_sec"]`` keeps
  the measured speech length so the trailing silence can be audited.

Nothing here prints except ``run_timing`` (the CLI entry); the pure
functions return warning strings for the caller to surface.
"""

from __future__ import annotations

import html
import os
import re
import subprocess
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from studio.manifest import (
    DEFAULT_PREROLL_SEC,
    PREROLL_KEY,
    REPO_ROOT,
    Manifest,
    Shot,
    find_clip_video,
    load_manifest,
    resolve_asset_path,
    save_manifest,
)

DEFAULT_SNAP_PALETTE: List[float] = [4.0, 6.0, 8.0, 10.0]
SNAP_AUTO = "auto"  # run_timing: palette for video projects, raw cue spans for image projects

# SKILL rule: a video shot should leave 0.8 to 1.5 s of air after the last word.
TAIL_MIN_SEC = 0.8
TAIL_MAX_SEC = 2.0
CLIP_TOLERANCE_SEC = 0.45

_BLOCK_SPLIT_RE = re.compile(r"\n[ \t]*\n+")
# Spaces around the arrow are optional (build_storyboard.py accepted ``\s*-->\s*``);
# the lazy first group still splits ``00:00:00,100-->00:00:04,864`` and
# parse_timestamp validates both tokens.
_TIMING_LINE_RE = re.compile(r"^\s*(\S+?)\s*-->\s*(\S+)(?:\s+(.*))?$")
_TIMESTAMP_RE = re.compile(r"^\s*(?:(\d+):)?(\d{1,2}):(\d{1,2})(?:[,.](\d{1,3}))?\s*$")
# Any markup tag (<v Name>, <b>, <font color=...>, </c.yellow>), inline WebVTT
# timestamps (<00:01.000>) and ASS-style overrides ({\an8}). A bare "<" or ">"
# used as a comparison sign inside narration is left alone.
_TAG_RE = re.compile(r"</?[A-Za-z][^<>]*>|<\d{1,2}:\d{2}(?::\d{2})?[.,]\d{1,3}>|\{\\[^{}]*\}")
_SKIP_BLOCK_RE = re.compile(r"^(?:WEBVTT|NOTE|STYLE|REGION)(?:\s|$)", re.IGNORECASE)
_VTT_META_LINE_RE = re.compile(r"^[A-Za-z][\w-]*:\s")  # header metadata such as "Kind: captions"
_WS_RE = re.compile(r"\s+")


class TimingError(ValueError):
    """Raised for unreadable cue files, bad timestamps or a missing ffprobe."""


@dataclass
class Cue:
    index: int
    start: float
    end: float
    text: str
    label: str = ""  # raw identifier line when the file had one (numeric or WebVTT id)

    @property
    def duration(self) -> float:
        return self.end - self.start


# ---------------------------------------------------------------------------
# Cue file parsing (SRT and WebVTT)
# ---------------------------------------------------------------------------

def parse_timestamp(text: str) -> float:
    """``HH:MM:SS,mmm`` / ``HH:MM:SS.mmm`` / ``MM:SS.mmm`` -> seconds (float)."""
    m = _TIMESTAMP_RE.match(text or "")
    if not m:
        raise TimingError(f"bad timestamp: {text!r}")
    hours = int(m.group(1) or 0)
    minutes = int(m.group(2))
    seconds = int(m.group(3))
    frac = (m.group(4) or "0").ljust(3, "0")
    return hours * 3600 + minutes * 60 + seconds + int(frac) / 1000.0


def _clean_cue_text(raw: str) -> str:
    """Drop markup and decode entities so the text can become ``vo_en`` verbatim."""
    text = _TAG_RE.sub("", raw)
    text = html.unescape(text)
    return _WS_RE.sub(" ", text).strip()


def _looks_like_cue_id(line: str) -> bool:
    """A cue identifier line (``1``, ``id-x``) as opposed to header metadata (``Language: en``)."""
    line = line.strip()
    return bool(line) and "-->" not in line and not _VTT_META_LINE_RE.match(line)


def parse_cues(path: str) -> List[Cue]:
    """Read an SRT or WebVTT file into cues.

    Accepts: optional ``WEBVTT`` header (with or without BOM), ``NOTE`` /
    ``STYLE`` / ``REGION`` blocks, numeric or free-text cue identifiers, both
    ``,`` and ``.`` millisecond separators, ``MM:SS`` timestamps without an
    hour field, CRLF line endings and multi-line cue text (merged into one
    line). Numeric identifiers are kept as ``Cue.index``; cues without one
    are numbered sequentially from 1 in file order.
    """
    if not path or not os.path.isfile(path):
        raise TimingError(f"cue file not found: {path}")
    with open(path, "r", encoding="utf-8") as f:
        content = f.read()
    content = content.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")

    cues: List[Cue] = []
    for block in _BLOCK_SPLIT_RE.split(content.strip("\n")):
        lines = [ln.rstrip() for ln in block.split("\n") if ln.strip()]
        if not lines:
            continue
        timing_at = next((i for i, ln in enumerate(lines) if "-->" in ln), None)
        if timing_at is None:
            continue  # WEBVTT header, NOTE / STYLE / REGION block or stray text: not a cue
        if _SKIP_BLOCK_RE.match(lines[0].strip()):
            # A header block glued to the first cue (no blank line in between): keep
            # the cue and drop only the header lines. A bare identifier right before
            # the timing line survives; a "Key: value" metadata line does not.
            keep_from = timing_at - 1 if timing_at >= 2 and _looks_like_cue_id(lines[timing_at - 1]) else timing_at
            lines = lines[keep_from:]
            timing_at -= keep_from
        m = _TIMING_LINE_RE.match(lines[timing_at])
        if not m:
            raise TimingError(f"{path}: malformed timing line {lines[timing_at]!r}")
        start = parse_timestamp(m.group(1))
        end = parse_timestamp(m.group(2))
        if end < start:
            raise TimingError(f"{path}: cue ends before it starts: {lines[timing_at]!r}")
        label = lines[timing_at - 1].strip() if timing_at >= 1 else ""
        index = int(label) if label.isdigit() else len(cues) + 1
        text = _clean_cue_text(" ".join(ln.strip() for ln in lines[timing_at + 1:]))
        cues.append(Cue(index=index, start=start, end=end, text=text, label=label))

    if not cues:
        raise TimingError(f"{path}: no cues found (expected SRT or WebVTT blocks)")
    return cues


def cues_by_index(cues: Sequence[Cue]) -> Dict[int, Cue]:
    """First cue wins on a duplicate index; the caller may warn via ``duplicate_cue_indices``."""
    table: Dict[int, Cue] = {}
    for cue in cues:
        table.setdefault(cue.index, cue)
    return table


def duplicate_cue_indices(cues: Sequence[Cue]) -> List[int]:
    seen: set[int] = set()
    dupes: List[int] = []
    for cue in cues:
        if cue.index in seen and cue.index not in dupes:
            dupes.append(cue.index)
        seen.add(cue.index)
    return dupes


# ---------------------------------------------------------------------------
# Timing assignment
# ---------------------------------------------------------------------------

def parse_snap_palette(text: Optional[str]) -> Union[List[float], str, None]:
    """CLI helper: ``"4,6,8,10"`` -> ``[4.0, 6.0, 8.0, 10.0]``; ``"none"`` /
    ``""`` -> ``None`` (raw cue spans); ``"auto"`` -> ``SNAP_AUTO`` sentinel."""
    if text is None:
        return None
    value = text.strip().lower()
    if value in ("", "none", "off", "raw"):
        return None
    if value == SNAP_AUTO:
        return SNAP_AUTO
    try:
        palette = sorted({float(p) for p in value.replace(";", ",").split(",") if p.strip()})
    except ValueError as exc:
        raise TimingError(f"bad snap palette {text!r}: expected comma separated seconds like 4,6,8,10") from exc
    if not palette or any(p <= 0 for p in palette):
        raise TimingError(f"bad snap palette {text!r}: entries must be positive seconds")
    return palette


def snap_duration(need_sec: float, palette: Sequence[float]) -> tuple[float, bool]:
    """Smallest palette entry >= ``need_sec``. Returns ``(duration, clamped)``;
    ``clamped`` is True when even the largest entry is too short."""
    if not palette:
        raise TimingError("snap palette is empty")
    ordered = sorted(float(p) for p in palette)
    for p in ordered:
        if p + 1e-9 >= need_sec:
            return p, False
    return ordered[-1], True


def humanize_dashes(text: str) -> str:
    """Em dashes never reach a subtitle: ``then—without warning—it`` -> ``then, without warning, it``."""
    if "—" not in text:
        return text
    out = re.sub(r"\s*—\s*", ", ", text)
    out = re.sub(r",\s*([,.!?;:])", r"\1", out)  # ", ." -> "."
    out = re.sub(r"^,\s*", "", out)
    out = re.sub(r",\s*$", ".", out)
    return _WS_RE.sub(" ", out).strip()


def cues_for_shot(shot: Shot, table: Dict[int, Cue]) -> List[Cue]:
    """Cues whose index lies in ``[cue_start, cue_end]``, in index order."""
    if shot.cue_start is None or shot.cue_end is None:
        return []
    lo, hi = sorted((int(shot.cue_start), int(shot.cue_end)))
    return [table[i] for i in range(lo, hi + 1) if i in table]


def auto_assign_cue_ranges(manifest: Manifest, cues: Sequence[Cue]) -> Tuple[bool, str]:
    """Map shot i -> cue i when the manifest carries no cue ranges at all.

    This is the short-form (/stickman) entry point: a plan-era video project has
    no ``cue_start`` / ``cue_end``, but a per-clip TTS pass naturally yields one
    cue per shot (voiceover.vtt with as many cues as shots). Only fires when
    *no* shot has a cue range and the counts match exactly; otherwise nothing is
    touched and the reason is returned so the caller can print it.
    Returns ``(assigned, message)``.
    """
    if not manifest.clips or not cues:
        return False, "auto cue mapping skipped: empty manifest or cue list"
    if any(s.cue_start is not None or s.cue_end is not None for s in manifest.clips):
        return False, "auto cue mapping skipped: manifest already carries cue ranges"
    if len(cues) != len(manifest.clips):
        return False, (
            f"auto cue mapping skipped: {len(cues)} cues vs {len(manifest.clips)} shots; "
            f"write cue_start/cue_end into the manifest to map them explicitly"
        )
    ordered = sorted(cues, key=lambda c: (c.start, c.index))
    for shot, cue in zip(manifest.clips, ordered):
        shot.cue_start = cue.index
        shot.cue_end = cue.index
    return True, f"auto cue mapping: {len(cues)} cues mapped 1:1 onto {len(manifest.clips)} shots (shot i <- cue i)"


def assign_timing_from_cues(
    manifest: Manifest,
    cues: Sequence[Cue],
    *,
    snap_palette: Optional[Sequence[float]] = None,
    head_sec: float = 0.0,
    tail_sec: float = 0.0,
    min_sec: Optional[float] = None,
    fill_narration: bool = True,
    stats: Optional[Dict[str, Any]] = None,
) -> List[str]:
    """Re-time every shot that carries ``cue_start`` / ``cue_end`` from the cues.

    Without ``snap_palette`` the shot takes the raw cue span (image shots).
    With a palette a video shot's duration snaps up to the smallest entry that
    holds ``speech + head_sec + tail_sec`` (and ``min_sec`` when given), an
    image shot in the same manifest still takes its raw speech length, the
    timeline is rebuilt cumulatively, and ``shot.extra["speech_sec"]`` records
    the measured speech. A shot skipped in this run (no cue fields, or a range
    that matches no cue) keeps its declared duration and loses any stale
    ``speech_sec`` from an earlier run. Returns human-readable warnings; never
    raises for a shot that simply has no cue range.
    ``stats`` (optional dict) receives ``retimed_ids`` / ``skipped_ids`` /
    ``clamped_ids`` for this run so callers do not have to infer them from ``extra``.
    Sets ``manifest.timing_source = "voiceover"`` when at least one shot was re-timed.
    """
    warnings: List[str] = []
    if stats is None:
        stats = {}
    stats.update(retimed_ids=[], skipped_ids=[], clamped_ids=[])
    if not cues:
        warnings.append("no cues supplied; nothing re-timed (timing_source unchanged)")
        return warnings

    table = cues_by_index(cues)
    dupes = duplicate_cue_indices(cues)
    if dupes:
        warnings.append(f"duplicate cue indices in cue file (first occurrence used): {dupes[:10]}")

    palette = sorted(float(p) for p in snap_palette) if snap_palette else None
    if palette is None and (head_sec or tail_sec or min_sec):
        warnings.append("head/tail/min_sec are only applied when snapping; raw cue spans keep absolute cue boundaries")

    max_index = max(table)
    missing_cue_field: List[int] = []
    for shot in manifest.clips:
        if shot.cue_start is None or shot.cue_end is None:
            missing_cue_field.append(shot.id)
            shot.extra.pop("speech_sec", None)  # stale value from an earlier run
            stats["skipped_ids"].append(shot.id)
            continue
        span = cues_for_shot(shot, table)
        if not span:
            warnings.append(
                f"shot {shot.id}: cue range {shot.cue_start}..{shot.cue_end} matches no cue "
                f"(file has indices 1..{max_index}); declared duration {shot.duration_sec:.3f}s kept"
            )
            shot.extra.pop("speech_sec", None)
            stats["skipped_ids"].append(shot.id)
            continue
        lo, hi = sorted((int(shot.cue_start), int(shot.cue_end)))
        expected = hi - lo + 1
        if len(span) != expected:
            found = {c.index for c in span}
            gaps = [i for i in range(lo, hi + 1) if i not in found]
            warnings.append(f"shot {shot.id}: cue indices {gaps} missing from cue file; using the {len(span)} found")

        speech = span[-1].end - span[0].start
        shot.extra["speech_sec"] = round(speech, 3)

        if palette is None or shot.is_image:
            # Raw cue span. An image shot keeps its speech length even when the
            # manifest is a video project with a palette (mixed manifest).
            shot.start_sec = round(span[0].start, 3)
            shot.end_sec = round(span[-1].end, 3)
            shot.duration_sec = round(span[-1].end - span[0].start, 3)
        else:
            need = speech + float(head_sec) + float(tail_sec)
            if min_sec is not None:
                need = max(need, float(min_sec))
            duration, clamped = snap_duration(need, palette)
            if clamped:
                stats["clamped_ids"].append(shot.id)
                if speech > palette[-1] + 1e-9:
                    warnings.append(
                        f"shot {shot.id}: speech {speech:.2f}s alone exceeds the largest palette entry "
                        f"{palette[-1]:g}s; clamped, narration will overflow by {speech - palette[-1]:.2f}s "
                        f"(split the shot or shorten the line)"
                    )
                else:
                    warnings.append(
                        f"shot {shot.id}: speech {speech:.2f}s + head {head_sec:g} + tail {tail_sec:g} = {need:.2f}s "
                        f"exceeds the largest palette entry {palette[-1]:g}s; clamped, trailing air is only "
                        f"{palette[-1] - speech:.2f}s"
                    )
            shot.duration_sec = float(duration)

        if fill_narration and not shot.vo_en:
            text = " ".join(c.text for c in span if c.text).strip()
            if text:
                shot.vo_en = humanize_dashes(text)
            else:
                warnings.append(f"shot {shot.id}: cue range has no text, vo_en left empty")
        stats["retimed_ids"].append(shot.id)

    if missing_cue_field:
        ids = ", ".join(str(i) for i in missing_cue_field[:20])
        more = "" if len(missing_cue_field) <= 20 else f" (+{len(missing_cue_field) - 20} more)"
        warnings.append(
            f"{len(missing_cue_field)}/{len(manifest.clips)} shots have no cue_start/cue_end "
            f"(ids {ids}{more}); they keep their declared duration_sec. Add cue indices to the manifest "
            f"to let the voiceover own their timing."
        )

    if not stats["retimed_ids"]:
        warnings.append("no shot carried a usable cue range; manifest timing_source unchanged")
        return warnings

    if palette is not None:
        manifest.recompute_timeline(force=True)
    else:
        _check_raw_timeline(manifest, warnings)
    manifest.timing_source = "voiceover"
    return warnings


def _check_raw_timeline(
    manifest: Manifest,
    warnings: List[str],
    max_overlap: float = 0.1,
    max_gap: float = 0.5,
    max_drift: float = 0.05,
) -> None:
    """Raw cue spans are absolute; flag neighbours that overlap or leave a hole,
    a first shot that starts late, and the accumulated drift between the
    voiceover clock (last ``end_sec``) and what concatenating the clips will
    actually produce (sum of ``duration_sec``). Nothing is absorbed or moved:
    the spans stay byte-equivalent to build_storyboard.py."""
    first = next((s for s in manifest.clips if s.start_sec is not None), None)
    if first is not None and first.start_sec > max_drift:
        warnings.append(
            f"shot {first.id} starts at {first.start_sec:.3f}s (first cue) but the concatenated clips start at 0.000s"
        )
    prev: Optional[Shot] = None
    for shot in manifest.clips:
        if prev is not None and prev.end_sec is not None and shot.start_sec is not None:
            delta = shot.start_sec - prev.end_sec
            if delta < -max_overlap:
                warnings.append(f"shot {prev.id} -> {shot.id}: cue spans overlap by {-delta:.3f}s")
            elif delta > max_gap:
                warnings.append(f"shot {prev.id} -> {shot.id}: {delta:.3f}s of timeline has no shot")
        prev = shot
    if manifest.clips and all(s.end_sec is not None for s in manifest.clips):
        voiced = manifest.total_duration()
        concat = round(sum(float(s.duration_sec) for s in manifest.clips), 3)
        drift = round(voiced - concat, 3)
        if abs(drift) > max_drift:
            side = "shorter" if drift > 0 else "longer"
            warnings.append(
                f"concat timeline ({concat:.3f}s) is {abs(drift):.3f}s {side} than the voiceover end ({voiced:.3f}s): "
                f"lead-in, gaps and overlaps between cue spans add up; subtitles and the voiceover use absolute times, "
                f"so pad or trim the clips before stitching if the drift matters"
            )


# ---------------------------------------------------------------------------
# Reports
# ---------------------------------------------------------------------------

def tail_report(manifest: Manifest, *, min_tail: float = TAIL_MIN_SEC, max_tail: float = TAIL_MAX_SEC) -> List[Dict[str, Any]]:
    """Per shot: ``{id, duration_sec, speech_sec, tail_sec, flag}``.

    ``flag`` is ``"short"`` (tail < min_tail), ``"long"`` (tail > max_tail),
    ``"unknown"`` (no ``speech_sec`` recorded, run assign_timing_from_cues first),
    ``"raw"`` for image shots (their duration is the cue span by construction,
    the trailing-air window is a video-shot rule) or ``""`` when the trailing
    air is inside the SKILL window.
    """
    rows: List[Dict[str, Any]] = []
    for shot in manifest.clips:
        speech = shot.extra.get("speech_sec")
        if speech is None:
            rows.append({"id": shot.id, "duration_sec": round(shot.duration_sec, 3), "speech_sec": None,
                         "tail_sec": None, "flag": "unknown"})
            continue
        tail = round(shot.duration_sec - float(speech), 3)
        flag = ""
        if shot.is_image:
            flag = "raw"
        elif tail < min_tail:
            flag = "short"
        elif tail > max_tail:
            flag = "long"
        rows.append({"id": shot.id, "duration_sec": round(shot.duration_sec, 3), "speech_sec": round(float(speech), 3),
                     "tail_sec": tail, "flag": flag})
    return rows


def probe_duration(path: str) -> float:
    """``ffprobe`` container duration in seconds. Raises TimingError on any failure."""
    if not path or not os.path.isfile(path):
        raise TimingError(f"file not found: {path}")
    cmd = ["ffprobe", "-v", "error", "-show_entries", "format=duration",
           "-of", "default=noprint_wrappers=1:nokey=1", path]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True)
    except FileNotFoundError as exc:
        raise TimingError("ffprobe not found on PATH") from exc
    if res.returncode != 0:
        raise TimingError(f"ffprobe failed for {path}: {res.stderr.strip()[:200]}")
    try:
        return float(res.stdout.strip().splitlines()[0])
    except (IndexError, ValueError) as exc:
        raise TimingError(f"ffprobe returned no duration for {path}: {res.stdout!r}") from exc


def validate_clip_durations(manifest: Manifest, project_dir: str, tolerance: float = CLIP_TOLERANCE_SEC) -> List[Dict[str, Any]]:
    """Compare each shot's declared duration with its rendered clip (``find_clip_video``).
    Rows: ``{id, path, declared, actual, delta, ok, msg}``; a missing file or a
    failed probe is reported as ``ok=False`` instead of raising."""
    rows: List[Dict[str, Any]] = []
    for shot in manifest.clips:
        declared = round(float(shot.duration_sec), 3)
        path = find_clip_video(project_dir, shot.id)
        if not path:
            rows.append({"id": shot.id, "path": None, "declared": declared, "actual": None,
                         "delta": None, "ok": False, "msg": "clip file missing"})
            continue
        try:
            actual = round(probe_duration(path), 3)
        except TimingError as exc:
            rows.append({"id": shot.id, "path": path, "declared": declared, "actual": None,
                         "delta": None, "ok": False, "msg": str(exc)})
            continue
        delta = round(actual - declared, 3)
        ok = abs(delta) <= tolerance
        rows.append({"id": shot.id, "path": path, "declared": declared, "actual": actual,
                     "delta": delta, "ok": ok, "msg": "" if ok else f"|delta| {abs(delta):.3f}s > {tolerance:g}s"})
    return rows


# ---------------------------------------------------------------------------
# CLI entry
# ---------------------------------------------------------------------------

def _report_clip_validation(manifest: Manifest, project_dir: str, tolerance: float, result: Dict[str, Any]) -> bool:
    """Run ``validate_clip_durations``, print the table, store the rows; True when every clip matches."""
    vrows = validate_clip_durations(manifest, project_dir, tolerance=tolerance)
    result["clip_validation"] = vrows
    bad = [r for r in vrows if not r["ok"]]
    for r in vrows:
        actual = "missing" if r["actual"] is None else f"{r['actual']:.3f}"
        status = "ok " if r["ok"] else "BAD"
        print(f"    [{status}] shot {r['id']:>3}: declared {r['declared']:.3f}  actual {actual}  {r['msg']}")
    if bad:
        print(f"[!] {len(bad)}/{len(vrows)} clips differ from the manifest by more than {tolerance:g}s (or are missing)")
    else:
        print(f"[+] all {len(vrows)} clips match the manifest within {tolerance:g}s")
    return not bad


def _manifest_relative(project_dir: str, path: str) -> str:
    """Spell a path the way ``manifest.audio`` stores it: project-relative when it
    lies inside the project, repo-root relative when inside the repo, absolute otherwise."""
    path = os.path.abspath(path)
    for base in (os.path.abspath(project_dir), REPO_ROOT):
        try:
            rel = os.path.relpath(path, base)
        except ValueError:
            continue
        if rel != os.pardir and not rel.startswith(os.pardir + os.sep):
            return rel.replace(os.sep, "/")
    return path


def run_timing(
    project_dir: str,
    *,
    cues_path: Optional[str] = None,
    snap_palette: Union[Sequence[float], str, None] = SNAP_AUTO,
    head_sec: float = 0.0,
    tail_sec: float = 0.0,
    min_sec: Optional[float] = None,
    fill_narration: bool = True,
    validate_clips: bool = False,
    tolerance: float = CLIP_TOLERANCE_SEC,
    dry_run: bool = False,
    auto_cues: bool = True,
    preroll: Optional[float] = None,
) -> Dict[str, Any]:
    """``studio timing`` body: load manifest, parse cues, assign, report, write manifest.json.

    ``snap_palette=SNAP_AUTO`` picks ``DEFAULT_SNAP_PALETTE`` for video projects
    and raw cue spans for image projects. A legacy plan.json / storyboard.json
    source is never rewritten; the result goes to a new manifest.json.
    ``auto_cues`` (default on) maps cue i onto shot i when the manifest has no
    cue ranges and the cue count equals the shot count (one cue per clip, the
    short-form per-clip TTS layout); pass ``False`` to require explicit ranges.
    ``--validate-clips`` does not need cues: with no cue file configured it runs
    on the declared timing alone and ``ok`` follows the validation. When cues
    are present but no shot could be re-timed, nothing is written and ``ok`` is
    False. A clip validation failure keeps the manifest write but sets ``ok`` False.
    Returns ``{"ok", "manifest_path", "written", "warnings", "tail_report",
    "clip_validation", "retimed_ids", "total_duration"}``.
    """
    project_dir = os.path.abspath(project_dir)
    result: Dict[str, Any] = {"ok": False, "manifest_path": None, "written": False, "warnings": [],
                              "tail_report": [], "clip_validation": [], "retimed_ids": [], "total_duration": None}

    manifest = load_manifest(project_dir)
    # Every episode opens on the accent: a manifest without a preroll gets the standard
    # one here, ``--preroll 0`` turns it off, and an existing value is left alone.
    if preroll is None and (manifest.audio or {}).get(PREROLL_KEY) is None:
        preroll = DEFAULT_PREROLL_SEC
    preroll_changed = False
    if preroll is not None:
        # a silent head before the narration; shot times stay on the narration's clock
        manifest.audio = dict(manifest.audio or {})
        before = manifest.audio.get(PREROLL_KEY)
        manifest.audio[PREROLL_KEY] = round(max(0.0, float(preroll)), 3)
        preroll_changed = before != manifest.audio[PREROLL_KEY]
        print(f"[*] preroll: audio.{PREROLL_KEY} = {manifest.audio[PREROLL_KEY]}s "
              f"(master, cards, chapters and the burned video shift by it)")
    legacy_source = manifest.source_format != "manifest"
    result["manifest_path"] = manifest.source_file
    print(f"[*] manifest: {manifest.source_file} ({manifest.source_format}, {manifest.asset_type}, {len(manifest.clips)} shots)")

    # An explicit --cues path is taken as given (cwd-relative or absolute) when it
    # exists; otherwise it, or manifest.audio.voiceover_cues, resolves project-relative
    # first and repo-root relative second.
    if cues_path and os.path.isfile(cues_path):
        cue_file = os.path.abspath(cues_path)
    else:
        rel = cues_path or manifest.audio.get("voiceover_cues") or ""
        cue_file = resolve_asset_path(project_dir, rel) if rel else ""
    cue_problem = ""
    if not cue_file:
        cue_problem = "no cue file: pass --cues or set manifest.audio.voiceover_cues"
    elif not os.path.isfile(cue_file):
        cue_problem = f"cue file not found: {cue_file}"
    if cue_problem:
        print(f"[!] {cue_problem}")
        result["warnings"].append(cue_problem)
        if not validate_clips:
            if preroll_changed and not dry_run:
                path = save_manifest(manifest, project_dir)
                print(f"[+] wrote {path} (preroll only; the cues are still missing)")
                result.update(manifest_path=path, written=True)
            return result
        print("[*] clip validation does not need cues; checking clips against the declared timing")
        validation_ok = _report_clip_validation(manifest, project_dir, tolerance, result)
        result["total_duration"] = manifest.total_duration()
        # No cue file configured at all is fine for a validation-only run; a configured
        # or explicitly passed file that is missing stays an error.
        result["ok"] = validation_ok and not cue_file
        return result
    cues = parse_cues(cue_file)
    print(f"[*] cues: {len(cues)} from {cue_file} (indices {cues[0].index}..{cues[-1].index}, last end {cues[-1].end:.3f}s)")

    if isinstance(snap_palette, str):
        if snap_palette != SNAP_AUTO:
            snap_palette = parse_snap_palette(snap_palette)
        else:
            snap_palette = list(DEFAULT_SNAP_PALETTE) if manifest.asset_type == "video" else None
    if snap_palette:
        print(f"[*] mode: snap video shots to palette {[float(p) for p in snap_palette]} (head {head_sec:g}s, tail {tail_sec:g}s"
              + (f", min {min_sec:g}s)" if min_sec is not None else ")"))
    else:
        print("[*] mode: raw cue spans (start/end = cue boundaries)")

    if auto_cues:
        assigned, note = auto_assign_cue_ranges(manifest, cues)
        if assigned:
            print(f"[*] {note}")
        elif "already carries" not in note:
            print(f"[!] {note}")

    stats: Dict[str, Any] = {}
    warnings = assign_timing_from_cues(
        manifest, cues, snap_palette=snap_palette, head_sec=head_sec, tail_sec=tail_sec,
        min_sec=min_sec, fill_narration=fill_narration, stats=stats,
    )
    for w in warnings:
        print(f"[!] {w}")
    result["warnings"] = warnings

    retimed = list(stats.get("retimed_ids") or [])
    result["retimed_ids"] = retimed
    total = manifest.total_duration()
    result["total_duration"] = total
    print(f"[*] re-timed {len(retimed)}/{len(manifest.clips)} shots; timeline total {total:.3f}s; timing_source={manifest.timing_source}")

    rows = tail_report(manifest)
    result["tail_report"] = rows
    if snap_palette and retimed:
        flagged = [r for r in rows if r["flag"] in ("short", "long")]
        for r in rows:
            mark = f"  <- {r['flag']}" if r["flag"] in ("short", "long") else ("  (raw span)" if r["flag"] == "raw" else "")
            speech = "n/a" if r["speech_sec"] is None else f"{r['speech_sec']:.2f}"
            tail = "n/a" if r["tail_sec"] is None else f"{r['tail_sec']:.2f}"
            print(f"    shot {r['id']:>3}: {r['duration_sec']:>5.1f}s  speech {speech:>6}  tail {tail:>5}{mark}")
        if flagged:
            print(f"[!] {len(flagged)} shot(s) outside the {TAIL_MIN_SEC:g}..{TAIL_MAX_SEC:g}s trailing-air window")

    validation_ok = True
    if validate_clips:
        validation_ok = _report_clip_validation(manifest, project_dir, tolerance, result)

    overflows = [r for r in rows if r.get("tail_sec") is not None and r["tail_sec"] < 0]
    if overflows:
        print(f"[!] FATAL: {len(overflows)} shot(s) have speech longer than shot duration (tail < 0s); timing failed!")
        for of in overflows:
            print(f"    shot {of['id']}: speech {of['speech_sec']}s exceeds duration {of['duration_sec']}s (overflow {abs(of['tail_sec']):.2f}s)")
        result["ok"] = False
        return result

    if not retimed and not preroll_changed:
        print("[!] nothing re-timed; manifest not written")
        return result
    if not retimed:
        print("[*] nothing re-timed; writing the manifest for the preroll alone")

    if retimed and not manifest.audio.get("voiceover_cues"):
        manifest.audio["voiceover_cues"] = _manifest_relative(project_dir, cue_file)
        print(f"[*] manifest.audio.voiceover_cues set to {manifest.audio['voiceover_cues']} so later runs find the cues")

    if dry_run:
        print("[*] dry run: manifest not written")
        result["ok"] = validation_ok
        return result

    path = save_manifest(manifest, project_dir)
    if legacy_source:
        print(f"[+] wrote {path} (legacy source left untouched; later commands read manifest.json first)")
    else:
        print(f"[+] wrote {path}")
    if not validation_ok:
        print("[!] manifest written, but the clip validation above failed")
    result.update(ok=validation_ok, manifest_path=path, written=True)
    return result


__all__ = [
    "Cue", "TimingError", "DEFAULT_SNAP_PALETTE", "SNAP_AUTO", "TAIL_MIN_SEC", "TAIL_MAX_SEC", "CLIP_TOLERANCE_SEC",
    "parse_timestamp", "parse_cues", "cues_by_index", "duplicate_cue_indices", "cues_for_shot",
    "parse_snap_palette", "snap_duration", "humanize_dashes", "auto_assign_cue_ranges", "assign_timing_from_cues",
    "tail_report", "probe_duration", "validate_clip_durations", "run_timing",
]
