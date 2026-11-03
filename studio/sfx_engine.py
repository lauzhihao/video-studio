"""
sfx_engine.py - sparse accent SFX ("叮~" at the open, a hit on the key beats) placed on
the voiceover's word timings, never on top of native Flow/Omni Foley.

Output is a separate accent layer; ``studio.mastering`` mixes it as a 4th input with
``MasterSpec.accent_gain`` so the approved VO / Foley / BGM balance is not touched.

Where an accent can come from (highest priority first):
    opening    one ``ding`` at t=0 (always, unless the manifest says ``"sfx": "none"`` on shot 1).
               A ``ding`` cue less than MIN_SPACING_SEC after it is the same ding asked for
               twice: it is folded into the opening (its gain_db wins) and listed as rejected.
    cue        ``shot.sfx`` in manifest.json, written at script time by the agent that
               knows where the reveal is: ``[{"type": "pop", "at": "16%"}, {"type": "whoosh",
               "at": "start"}]`` (``at`` = a phrase of that shot's narration, or "start";
               optional ``gain_db``). ``"sfx": "none"`` keeps heuristics off that shot.
    heuristic  structural beats read from the Whisper words (not from image prompts):
               reveal_dark  "Here's the catch:", "The problem is", "That's the dopamine trap."  -> drop
               reveal_bright "Here's the truth:", "The good news is", "It turns out"           -> snap
               list_beat    "First:", "Second:", "Step 1:"                                     -> pop
               stat         a percentage / multiplier token ("16%", "3x")                      -> pop
               section      image projects only: a cut inside a >= 0.6 s narration pause     -> whoosh

Every candidate then has to pass, in score order:
    native Foley   video projects: skipped when the stitched cut's own audio is already
                   louder than FOLEY_ACTIVE_DBFS around the hit (Flow/Omni already sound there)
    spacing        >= MIN_SPACING_SEC from every accepted accent
    budget         at most ``accent_budget(duration)`` accents after the opening ding
    tail           not inside the last TAIL_GUARD_SEC (master fade-out)

Sounds: only recordings registered in ``assets/sfx/sources.json`` are used (operator-confirmed
CC0 files, pinned by sha256, with a measured gain and lead). Nothing is synthesised: a sound
type with no registered file drops its events, and with an empty registry the accent layer is
empty and the master is exactly the Foley/VO/BGM master. Register with
``python3 -m studio sfx-register <type> <file> --source-url URL --license CC0 [--author NAME]``.

Files (project dir):
    out/sfx_events.json   the plan: accepted events + rejected candidates with the reason.
                          Set ``"locked": true`` after hand-editing and ``sfx=auto`` reuses it.
    out/sfx_accents.wav   the rendered accent layer (48 kHz stereo, exactly the timeline length)

Public API
----------
    plan_accents(manifest, project_dir) -> dict           # the sfx_events.json payload
    render_accents(events, total_duration, out_wav) -> Optional[str]
    build_project_accents(project_dir, *, events_path=None, write=True) -> dict
    registered_sound(name) -> Optional[dict];  register_sound(name, file, ...) -> dict
"""

from __future__ import annotations

import array
import hashlib
import json
import math
import os
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence, Tuple

from studio.manifest import REPO_ROOT, Manifest, Shot, load_manifest, preroll_sec

FFMPEG = os.environ.get("STUDIO_FFMPEG", "ffmpeg")

SCHEMA = "studio.sfx_events.v1"
EVENTS_FILE = os.path.join("out", "sfx_events.json")
ACCENTS_WAV = os.path.join("out", "sfx_accents.wav")
SOURCES_SCHEMA = "studio.sfx_sources.v1"
SOURCES_FILE = os.path.join(REPO_ROOT, "assets", "sfx", "sources.json")

SFX_TYPES = ("ding", "pop", "snap", "whoosh", "drop")
# register_sound sets gain_db so the sound's momentary-max loudness sits TARGET_LU below
# speech. SPEECH_REF_LUFS = mean integrated loudness of the four 2026-09-15 voiceovers after
# vo_gain (-16.4 / -18.0 / -16.5 / -18.2, measured with ebur128).
SPEECH_REF_LUFS = -17.3
# A sound the operator made themselves; the only non-CC0 provenance the registry accepts.
OPERATOR_ORIGINAL = "operator-original"
TARGET_LU = {"ding": -9.0, "pop": -13.0, "snap": -12.0, "whoosh": -12.0, "drop": -10.0}

SCORE = {"opening": 100.0, "cue": 10.0, "reveal_dark": 6.0, "reveal_bright": 6.0,
         "list_beat": 5.0, "stat": 4.0, "section": 2.0}
KIND_SFX = {"reveal_dark": "drop", "reveal_bright": "snap", "list_beat": "pop", "stat": "pop", "section": "whoosh"}

MIN_SPACING_SEC = 5.0
SECONDS_PER_ACCENT = 25.0
TAIL_GUARD_SEC = 2.5
FOLEY_ACTIVE_DBFS = -40.0
FOLEY_WINDOW = (-0.1, 0.5)
SECTION_MIN_PAUSE_SEC = 0.6
ENVELOPE_HOP_SEC = 0.05

_APOS = str.maketrans({"’": "'", "‘": "'"})
# Patterns run on the normalised sentence head. Whisper often expands contractions
# ("That's" -> "that is") and spells small numbers ("rule one"), so both forms are listed.
_LEAD_BUT = r"^(?:but |and |so )?"
_IS = r"(?:'s| is)"
REVEAL_DARK = re.compile(
    _LEAD_BUT + r"(?:(?:here's|here is) the (?:catch|problem|trap|twist|kicker|bad news)\b"
    r"|the (?:catch|problem|trap|bad news|cost|price|result) is\b"
    rf"|that{_IS} (?:the|how|why) (?:\w+ ){{0,3}}(?:trap|paradox|loop|catch|problem)\b"
    rf"|it{_IS} (?:a|an|the) (?:\w+ ){{0,3}}(?:trap|paradox|loop)\b)")
REVEAL_BRIGHT = re.compile(
    _LEAD_BUT + r"(?:(?:here's|here is) the (?:truth|thing|secret|good news|fix|answer|trick|key|real reason)\b"
    r"|the (?:good news|truth|secret|answer|real reason|fix) is\b"
    r"|(?:it )?turns out\b"
    r"|(?:you|your (?:brain|body|mind)) (?:aren't|are not|isn't|is not) (?:lazy|broken|weak|crazy|alone|the problem)\b"
    r"|to (?:break|fix|stop|beat|escape|reset) (?:the|this|that|your)\b)")
LIST_ORDINAL = re.compile(r"^(?:first|second|third|fourth|fifth|finally)$")
LIST_NUMBERED = re.compile(r"^(?:step|rule) (?:\d+|one|two|three|four|five)$")
STAT_TOKEN = re.compile(r"^\$?\d[\d,]*(?:\.\d+)?(?:%|x)$")
# Heuristic accents leave the opening ding alone for this long.
OPENING_CLEAR_SEC = 8.0
# Two accents of the same family need this much room (list beats are rhythmic on purpose).
KIND_FAMILY = {"stat": "stat", "section": "section", "reveal_dark": "reveal", "reveal_bright": "reveal"}
FAMILY_SPACING_SEC = {"stat": 30.0, "section": 30.0, "reveal": 15.0}


@dataclass
class VoWord:
    text: str       # as transcribed, punctuation kept
    norm: str       # lowercase, straight apostrophes, outer punctuation stripped ("16%" keeps %)
    start: float
    end: float


def _norm_token(tok: str) -> str:
    t = tok.translate(_APOS).lower().strip()
    return t.strip("\"()[]{}.,;:!?“”")


def load_vo_words(manifest: Manifest, project_dir: str) -> List[VoWord]:
    from studio.subtitle_cards import load_whisper_words, resolve_whisper_path  # PIL-heavy module, import late
    try:
        wpath = resolve_whisper_path(manifest, project_dir)
    except FileNotFoundError:
        return []
    words = load_whisper_words(wpath)
    out = [VoWord(w.word, _norm_token(w.word), float(w.start), float(w.end)) for w in words if w.word.strip()]
    out.sort(key=lambda w: w.start)
    return out


def _sentence_starts(words: Sequence[VoWord]) -> List[int]:
    starts = [0] if words else []
    for i in range(1, len(words)):
        if re.search(r"[.?!:]['\"”)]*$", words[i - 1].text.strip()):
            starts.append(i)
    return starts


def _head(words: Sequence[VoWord], i: int, n: int = 8) -> str:
    return " ".join(w.norm for w in words[i:i + n] if w.norm)


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def load_sources(path: str = SOURCES_FILE) -> Dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return {"schema": SOURCES_SCHEMA, "sounds": {}}
    if data.get("schema") != SOURCES_SCHEMA or not isinstance(data.get("sounds"), dict):
        raise ValueError(f"{path} is not a {SOURCES_SCHEMA} file")
    return data


def sound_problem(name: str, sources: Optional[Dict[str, Any]] = None) -> str:
    """Why ``name`` cannot be used ("" when it can)."""
    if name not in SFX_TYPES:
        return f"unknown sfx {name!r}"
    entry = (sources or load_sources())["sounds"].get(name)
    if not entry:
        return f"no registered CC0 recording for {name}"
    path = os.path.join(REPO_ROOT, entry.get("file", ""))
    if not os.path.isfile(path):
        return f"{name}: registered file {entry.get('file')} is missing (re-download from {entry.get('source_url')})"
    if _sha256(path) != entry.get("sha256"):
        return f"{name}: {entry.get('file')} does not match its registered sha256"
    if not _license_ok(str(entry.get("license", ""))):
        return f"{name}: registered license {entry.get('license')!r} is neither CC0 nor operator-original"
    return ""


def registered_sound(name: str, sources: Optional[Dict[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """The usable registry entry (with an absolute ``path``) or None."""
    sources = sources or load_sources()
    if sound_problem(name, sources):
        return None
    entry = dict(sources["sounds"][name])
    entry["path"] = os.path.join(REPO_ROOT, entry["file"])
    return entry


def _momentary_max_lufs(path: str) -> float:
    proc = subprocess.run([FFMPEG, "-hide_banner", "-nostats", "-v", "verbose", "-i", path,
                           "-af", "apad=pad_dur=0.5,ebur128=framelog=verbose", "-f", "null", "-"],
                          capture_output=True, text=True)
    values = [float(x) for x in re.findall(r"\bM:\s*(-?[\d.]+)", proc.stderr or "")]
    if proc.returncode != 0 or not values:
        raise RuntimeError(f"cannot measure loudness of {path}: {(proc.stderr or '')[-400:]}")
    return max(values)


def _license_ok(license: str) -> bool:
    """CC0, or a sound the operator made themselves. Nothing else: a file of unknown
    provenance must not end up in a monetised upload."""
    text = license.strip().upper()
    return "CC0" in text or text.startswith(OPERATOR_ORIGINAL.upper())


def register_sound(name: str, file_path: str, *, source_url: str = "", license: str = "", author: str = "",
                   sources_path: str = SOURCES_FILE) -> Dict[str, Any]:
    """Pin an operator-confirmed sound as the ``name`` sound: sha256, momentary-max
    loudness, gain_db (TARGET_LU below speech) and lead_sec (time of the loudest 5 ms, so the
    peak lands on the anchor word). The file must live inside the repo (assets/sfx/cc0/).

    ``license`` must be CC0 (then ``source_url`` is required, so the file can be re-downloaded
    and the licence re-checked) or OPERATOR_ORIGINAL for a sound the operator made."""
    if name not in SFX_TYPES:
        raise ValueError(f"unknown sfx {name!r}, expected one of {SFX_TYPES}")
    if not _license_ok(license):
        raise ValueError(f"license {license!r} is neither CC0 nor {OPERATOR_ORIGINAL!r}; "
                         f"a sound of unknown provenance must not go into an upload")
    if "CC0" in license.upper() and not source_url:
        raise ValueError("source_url is required for a CC0 download (it is how the licence stays checkable)")
    path = os.path.abspath(file_path)
    rel = os.path.relpath(path, REPO_ROOT)
    if rel.startswith(".."):
        raise ValueError(f"{path} is outside the repo; put it under assets/sfx/cc0/")
    loud = _momentary_max_lufs(path)
    env = audio_envelope_dbfs(path, hop_sec=0.005)
    peak_i = max(range(len(env)), key=env.__getitem__) if env else 0
    duration = len(env) * 0.005
    entry = {
        "file": rel,
        "sha256": _sha256(path),
        "source_url": source_url,
        "license": license,
        "author": author,
        "duration_sec": round(duration, 3),
        "momentary_max_lufs": round(loud, 2),
        "gain_db": round(SPEECH_REF_LUFS + TARGET_LU[name] - loud, 2),
        "lead_sec": 0.0 if name == "ding" else round(peak_i * 0.005, 3),
        "registered_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    data = load_sources(sources_path)
    data["sounds"][name] = entry
    os.makedirs(os.path.dirname(sources_path), exist_ok=True)
    with open(sources_path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    return entry


# ---------------------------------------------------------------------------
# Native Foley envelope
# ---------------------------------------------------------------------------

def native_foley_source(manifest: Manifest, project_dir: str) -> Optional[str]:
    """The stitched cut whose audio master_project would use as Foley (video projects)."""
    if manifest.asset_type != "video":
        return None
    from studio.mastering import AUTO_SFX_CANDIDATES, probe_audio_stream
    for rel in AUTO_SFX_CANDIDATES:
        path = os.path.join(os.path.abspath(project_dir), rel)
        if os.path.isfile(path):
            try:
                if probe_audio_stream(path) is not None:
                    return path
            except RuntimeError:
                continue
    return None


def audio_envelope_dbfs(path: str, hop_sec: float = ENVELOPE_HOP_SEC, sample_rate: int = 8000) -> List[float]:
    """Mono RMS level per ``hop_sec`` frame, in dBFS (-120 for digital silence)."""
    proc = subprocess.run(
        [FFMPEG, "-v", "error", "-i", path, "-map", "0:a:0", "-ac", "1", "-ar", str(sample_rate), "-f", "s16le", "-"],
        capture_output=True)
    if proc.returncode != 0:
        raise RuntimeError(f"cannot decode audio of {path}: {proc.stderr.decode(errors='replace')[-400:]}")
    pcm = array.array("h")
    pcm.frombytes(proc.stdout[: len(proc.stdout) // 2 * 2])
    hop = max(1, int(round(hop_sec * sample_rate)))
    env: List[float] = []
    for i in range(0, len(pcm), hop):
        frame = pcm[i:i + hop]
        ms = sum(x * x for x in frame) / len(frame)
        env.append(10 * math.log10(ms / 32768.0 ** 2) if ms > 0 else -120.0)
    return env


def _foley_peak_dbfs(env: Sequence[float], t: float, hop_sec: float = ENVELOPE_HOP_SEC) -> float:
    i0 = max(0, int((t + FOLEY_WINDOW[0]) / hop_sec))
    i1 = min(len(env), int(math.ceil((t + FOLEY_WINDOW[1]) / hop_sec)))
    return max(env[i0:i1], default=-120.0)


# ---------------------------------------------------------------------------
# Candidates
# ---------------------------------------------------------------------------

def accent_budget(duration: float) -> int:
    return max(2, int(duration // SECONDS_PER_ACCENT))


def _event(kind: str, sfx: str, anchor_t: float, anchor: str, shot_id: Optional[int],
           source: str, gain_db: Optional[float] = None, sources: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    sound = registered_sound(sfx, sources)
    lead = float(sound["lead_sec"]) if sound else 0.0
    if gain_db is None and sound:
        gain_db = float(sound["gain_db"])
    return {
        "time_sec": round(max(0.0, anchor_t - lead), 3),
        "sfx": sfx,
        "gain_db": None if gain_db is None else float(gain_db),
        "kind": kind,
        "source": source,
        "anchor": anchor,
        "anchor_sec": round(anchor_t, 3),
        "shot_id": shot_id,
        "score": SCORE.get(kind if source != "cue" else "cue", 0.0),
    }


def _shot_at(shots: Sequence[Shot], t: float) -> Optional[Shot]:
    for s in shots:
        if s.start_sec is not None and s.end_sec is not None and s.start_sec <= t < s.end_sec:
            return s
    return None


def _match_phrase(words: Sequence[VoWord], phrase: str, lo: float, hi: float) -> Optional[VoWord]:
    target = [_norm_token(t) for t in phrase.split() if _norm_token(t)]
    if not target:
        return None
    for i, w in enumerate(words):
        if w.start < lo or w.start > hi:
            continue
        if [x.norm for x in words[i:i + len(target)]] == target:
            return w
    return None


def _says_none(spec: Any) -> bool:
    return isinstance(spec, str) and spec.lower() == "none"


def _cue_candidates(manifest: Manifest, words: Sequence[VoWord], warnings: List[str]) -> Tuple[List[Dict[str, Any]], set]:
    events: List[Dict[str, Any]] = []
    muted: set = set()
    for shot in manifest.shots:
        spec = shot.extra.get("sfx")
        if spec is None:
            continue
        if _says_none(spec):
            muted.add(shot.id)
            continue
        if isinstance(spec, dict):
            spec = [spec]
        if not isinstance(spec, list):
            warnings.append(f"shot {shot.id}: sfx must be a list, a dict or \"none\", got {spec!r}")
            continue
        muted.add(shot.id)  # explicit cues replace heuristics for this shot
        for cue in spec:
            sfx = str((cue or {}).get("type") or "").lower()
            if sfx not in SFX_TYPES:
                warnings.append(f"shot {shot.id}: sfx cue type {sfx!r} not in {SFX_TYPES}")
                continue
            at = str(cue.get("at") or "start")
            start = shot.start_sec or 0.0
            end = shot.end_sec if shot.end_sec is not None else start + (shot.duration_sec or 0.0)
            if at.lower() == "start":
                anchor_t, anchor = start, "start"
            else:
                w = _match_phrase(words, at, start - 0.5, end + 0.5)
                if w is None:
                    warnings.append(f"shot {shot.id}: sfx cue at {at!r} not found in the narration of that shot")
                    continue
                anchor_t, anchor = w.start, at
            gain = cue.get("gain_db")
            events.append(_event("cue", sfx, anchor_t, anchor, shot.id, "cue",
                                 float(gain) if gain is not None else None))
    return events, muted


def _heuristic_candidates(manifest: Manifest, words: Sequence[VoWord]) -> List[Dict[str, Any]]:
    shots = manifest.shots
    events: List[Dict[str, Any]] = []

    def add(kind: str, i: int, anchor: str) -> None:
        shot = _shot_at(shots, words[i].start)
        events.append(_event(kind, KIND_SFX[kind], words[i].start, anchor, shot.id if shot else None, "heuristic"))

    starts = _sentence_starts(words)
    for i in starts:
        head = _head(words, i)
        if REVEAL_DARK.match(head):
            add("reveal_dark", i, _head(words, i, 5))
        elif REVEAL_BRIGHT.match(head):
            add("reveal_bright", i, _head(words, i, 5))
        else:
            first = words[i].norm
            two = f"{first} {words[i + 1].norm}" if i + 1 < len(words) else first
            if LIST_ORDINAL.match(first) and re.search(r"[:,.]$", words[i].text.strip()):
                add("list_beat", i, words[i].text.strip())
            elif LIST_NUMBERED.match(two):
                add("list_beat", i, two)
    for i, w in enumerate(words):
        if STAT_TOKEN.match(w.norm):
            add("stat", i, w.text.strip())

    if manifest.asset_type == "image":
        for shot in shots[1:]:
            cut = shot.start_sec
            if cut is None:
                continue
            before = [w for w in words if w.end <= cut + 0.05]
            after = [w for w in words if w.start >= cut - 0.05]
            if not before or not after:
                continue
            pause_lo, pause_hi = before[-1].end, after[0].start
            if pause_hi - pause_lo >= SECTION_MIN_PAUSE_SEC and pause_lo <= cut - 0.25 and pause_hi >= cut + 0.1:
                ev = _event("section", "whoosh", cut, f"cut into shot {shot.id}", shot.id, "heuristic")
                ev["score"] += min(1.0, pause_hi - pause_lo - SECTION_MIN_PAUSE_SEC)
                events.append(ev)
    return events


# ---------------------------------------------------------------------------
# Plan
# ---------------------------------------------------------------------------

def plan_accents(manifest: Manifest, project_dir: str) -> Dict[str, Any]:
    project_dir = os.path.abspath(project_dir)
    total = float(manifest.total_duration()) + preroll_sec(manifest)
    warnings: List[str] = []
    sources = load_sources()
    missing = {n: sound_problem(n, sources) for n in SFX_TYPES}
    missing = {n: why for n, why in missing.items() if why}
    if len(missing) == len(SFX_TYPES):
        warnings.append(f"no usable sound in {os.path.relpath(SOURCES_FILE, REPO_ROOT)}: the accent layer stays empty")
    words = load_vo_words(manifest, project_dir)
    if total <= 0 and words:
        total = words[-1].end
    cues, muted = _cue_candidates(manifest, words, warnings)
    heur = [e for e in _heuristic_candidates(manifest, words) if e["shot_id"] not in muted]
    head = preroll_sec(manifest)

    rejected: List[Dict[str, Any]] = []
    opening: List[Dict[str, Any]] = []
    # Explicit cues on shot 1 replace its heuristics, not the opening: only "none" turns it off.
    if manifest.shots and not _says_none(manifest.shots[0].extra.get("sfx")):
        ev = _event("opening", "ding", 0.0, "open", manifest.shots[0].id, "opening")
        # A ding cue this close to t=0 is the opening asked for twice. The preroll would put it
        # `head` seconds after the opening, heard as a second ding, so it is folded in instead.
        dupes = sorted((c for c in cues if c["sfx"] == "ding" and c["anchor_sec"] + head < MIN_SPACING_SEC),
                       key=lambda c: c["anchor_sec"])
        if dupes and dupes[0]["gain_db"] is not None:
            ev["gain_db"] = dupes[0]["gain_db"]
        for cue in dupes:
            cues.remove(cue)
            rejected.append({**cue, "reason": "same ding as the opening at 0 s: folded into it"})
            warnings.append(f"shot {cue['shot_id']}: ding cue at {cue['anchor']!r} repeats the automatic "
                            f"opening ding; drop it from manifest.json")
        opening.append(ev)

    foley_src = native_foley_source(manifest, project_dir)
    env = audio_envelope_dbfs(foley_src) if foley_src else []

    # candidates are still on the narration's clock here: so is the outro guard
    narration_end = total - head
    budget = accent_budget(total)
    accepted: List[Dict[str, Any]] = []
    n_body = 0
    for ev in sorted(opening + cues + heur, key=lambda e: (-e["score"], e["time_sec"])):
        reason = ""
        t = ev["anchor_sec"]
        # the opening ding and an explicit cue are placed on purpose: only a missing
        # sound (or the outro fade) can drop them
        asked_for = ev["source"] in ("opening", "cue")
        if ev["sfx"] in missing:
            reason = missing[ev["sfx"]]
        elif ev["time_sec"] >= narration_end - TAIL_GUARD_SEC:
            reason = "inside the outro fade"
        elif env and not asked_for and _foley_peak_dbfs(env, t) > FOLEY_ACTIVE_DBFS:
            reason = f"native Foley already active ({_foley_peak_dbfs(env, t):.1f} dBFS)"
        elif not asked_for and t < OPENING_CLEAR_SEC:
            reason = f"first {OPENING_CLEAR_SEC:.0f}s belong to the opening ding"
        elif any(abs(a["anchor_sec"] - t) < MIN_SPACING_SEC for a in accepted if a["source"] != "opening"):
            reason = f"within {MIN_SPACING_SEC:.0f}s of another accent"
        elif ev["kind"] in KIND_FAMILY and any(
                KIND_FAMILY.get(a["kind"]) == KIND_FAMILY[ev["kind"]]
                and abs(a["anchor_sec"] - t) < FAMILY_SPACING_SEC[KIND_FAMILY[ev["kind"]]] for a in accepted):
            reason = f"within {FAMILY_SPACING_SEC[KIND_FAMILY[ev['kind']]]:.0f}s of another {KIND_FAMILY[ev['kind']]}"
        elif not asked_for and n_body >= budget:
            reason = f"budget {budget} reached"
        if reason:
            rejected.append({**ev, "reason": reason})
            continue
        accepted.append(ev)
        n_body += ev["source"] != "opening"
    if head > 0:
        # word timings (and the shot clock) are the narration's; only the opening ding
        # belongs to the silent head itself
        for ev in accepted + rejected:
            if ev["source"] == "opening":
                continue
            ev["time_sec"] = round(ev["time_sec"] + head, 3)
            ev["anchor_sec"] = round(ev["anchor_sec"] + head, 3)
    accepted.sort(key=lambda e: e["time_sec"])
    rejected.sort(key=lambda e: e["time_sec"])
    return {
        "schema": SCHEMA,
        "preroll_sec": head,
        "project_slug": manifest.project_slug,
        "asset_type": manifest.asset_type,
        "duration": round(total, 3),
        "budget": budget,
        "native_foley": os.path.relpath(foley_src, project_dir) if foley_src else None,
        "locked": False,
        "events": accepted,
        "rejected": rejected,
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# Render
# ---------------------------------------------------------------------------

def render_accents(events: Sequence[Dict[str, Any]], total_duration: float, out_wav: str,
                   *, preroll_sec: float = 0.0) -> Optional[str]:
    """Mix the events into one 48 kHz stereo WAV of exactly ``total_duration``; None when empty."""
    sources = load_sources()
    usable = []
    for e in events:
        if not 0.0 <= float(e["time_sec"]) < total_duration:
            continue
        why = sound_problem(str(e["sfx"]), sources)
        if why:
            print(f"[!] sfx: skipping event at {e['time_sec']}s: {why}")
            continue
        usable.append(e)
    events = usable
    if not events:
        return None
    out_wav = os.path.abspath(out_wav)
    os.makedirs(os.path.dirname(out_wav), exist_ok=True)
    T = f"{float(total_duration):.3f}"
    cmd = [FFMPEG, "-hide_banner", "-nostats", "-y", "-f", "lavfi", "-t", T, "-i", "anullsrc=r=48000:cl=stereo"]
    parts: List[str] = []
    pads = ["[0:a]"]
    for k, ev in enumerate(events, start=1):
        cmd += ["-i", os.path.join(REPO_ROOT, sources["sounds"][ev["sfx"]]["file"])]
        ms = int(round(float(ev["time_sec"]) * 1000))
        filter_parts = [
            "aresample=48000",
            "aformat=channel_layouts=stereo",
            f"volume={float(ev['gain_db']):.2f}dB",
        ]
        if ev.get("source") == "opening" and preroll_sec > 0.6:
            fade_dur = min(0.45, preroll_sec * 0.3)
            fade_st = max(0.2, preroll_sec - fade_dur - 0.05)
            trim_end = preroll_sec - 0.05
            filter_parts.append(f"afade=t=out:st={fade_st:.3f}:d={fade_dur:.3f}")
            filter_parts.append(f"atrim=0:{trim_end:.3f}")
        filter_parts.append(f"adelay=delays={ms}:all=1")
        parts.append(f"[{k}:a]{','.join(filter_parts)}[e{k}]")
        pads.append(f"[e{k}]")
    parts.append(f"{''.join(pads)}amix=inputs={len(pads)}:duration=first:normalize=0,"
                 f"atrim=0:{T},apad=whole_dur={T}[out]")
    tmp = out_wav + ".tmp.wav"
    cmd += ["-filter_complex", ";".join(parts), "-map", "[out]", "-t", T, "-c:a", "pcm_s16le", tmp]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"accent render failed:\n{proc.stderr[-1500:]}")
    os.replace(tmp, out_wav)
    return out_wav


def _read_events(path: str) -> Dict[str, Any]:
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    if data.get("schema") != SCHEMA or not isinstance(data.get("events"), list):
        raise ValueError(f"{path} is not a {SCHEMA} file")
    for ev in data["events"]:
        if ev.get("sfx") not in SFX_TYPES:
            raise ValueError(f"{path}: event {ev!r} has an unknown sfx")
        if ev.get("gain_db") is None:
            sound = registered_sound(ev["sfx"])
            ev["gain_db"] = float(sound["gain_db"]) if sound else None
    return data


def build_project_accents(project_dir: str, *, events_path: Optional[str] = None, write: bool = True,
                          out_wav: Optional[str] = None) -> Dict[str, Any]:
    """Plan (or reuse) and render the accent layer of a project.

    events_path  an explicit sfx_events.json to render as-is; otherwise out/sfx_events.json is
                 reused when it carries ``"locked": true``, else a fresh plan replaces it.
    write        False = plan only (dry run): nothing is written.
    Returns the events payload plus ``"events_file"`` and ``"wav"`` (None when nothing to mix).
    """
    project_dir = os.path.abspath(project_dir)
    manifest = load_manifest(project_dir)
    default_events = os.path.join(project_dir, EVENTS_FILE)
    if events_path:
        if not os.path.isabs(events_path) and not os.path.exists(events_path):
            events_path = os.path.join(project_dir, events_path)
        data, events_file = _read_events(events_path), os.path.abspath(events_path)
    elif os.path.isfile(default_events) and _read_events(default_events).get("locked"):
        data, events_file = _read_events(default_events), default_events
        print(f"[*] sfx: reusing locked {EVENTS_FILE}")
    else:
        data, events_file = plan_accents(manifest, project_dir), default_events
        if write:
            with open(default_events, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=2)
    total = float(data.get("duration") or manifest.total_duration())
    head = float(data.get("preroll_sec") or preroll_sec(manifest))
    wav = None
    if write:
        wav = render_accents(data["events"], total, out_wav or os.path.join(project_dir, ACCENTS_WAV),
                             preroll_sec=head)
    return {**data, "events_file": events_file if write or events_path else None, "wav": wav}


def format_plan(data: Dict[str, Any]) -> str:
    lines = [f"[*] sfx plan {data.get('project_slug')}: {len(data['events'])} events "
             f"(budget {data.get('budget')} + opening), {len(data.get('rejected', []))} rejected, "
             f"native Foley: {data.get('native_foley') or 'none'}"]
    for ev in data["events"]:
        lines.append(f"    {ev['time_sec']:7.2f}s  {ev['sfx']:<6} {ev['gain_db']:+5.1f} dB  "
                     f"{ev['kind']:<13} shot {ev.get('shot_id')}  {ev.get('anchor', '')!r}")
    for ev in data.get("rejected", []):
        lines.append(f"  x {ev['time_sec']:7.2f}s  {ev['sfx']:<6} {ev['kind']:<13} {ev.get('anchor', '')!r}: {ev['reason']}")
    for w in data.get("warnings", []):
        lines.append(f"[!] {w}")
    return "\n".join(lines)


__all__ = [
    "SFX_TYPES", "SOURCES_FILE", "TARGET_LU", "EVENTS_FILE", "ACCENTS_WAV",
    "OPERATOR_ORIGINAL", "accent_budget", "audio_envelope_dbfs", "build_project_accents", "format_plan", "load_sources",
    "load_vo_words", "native_foley_source", "plan_accents", "register_sound", "registered_sound",
    "render_accents", "sound_problem",
]
