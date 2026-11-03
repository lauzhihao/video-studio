#!/usr/bin/env python3
"""Classify a media track as flat background audio or useful transient audio.

The detector intentionally makes one decision for the whole source track.  It is
not a noise gate: flat hum/noise is muted in the edit, while a track containing
at least one credible short-lived peak is kept intact.
"""
from __future__ import annotations

import argparse
from array import array
import json
import math
from pathlib import Path
import statistics
import subprocess
import sys
from typing import Any


SAMPLE_RATE = 16_000
WINDOW_MS = 50
HOP_MS = 25
EDGE_IGNORE_MS = 150
SIDE_MS = 200
GUARD_MS = 100
MIN_PROMINENCE_DB = 8.0
MIN_EVENT_RMS_DBFS = -50.0
MIN_EVENT_WINDOWS = 3
DIGITAL_SILENCE_DBFS = -90.0


class AudioAnalysisError(RuntimeError):
    pass


def _run(command: list[str]) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(command, capture_output=True, check=False)
    except OSError as exc:
        raise AudioAnalysisError(f"cannot run {command[0]}: {exc}") from exc


def _has_audio(path: Path) -> bool:
    result = _run([
        "ffprobe", "-v", "error", "-select_streams", "a:0",
        "-show_entries", "stream=index", "-of", "json", str(path),
    ])
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise AudioAnalysisError(f"ffprobe failed for {path}: {detail or 'unknown error'}")
    try:
        payload = json.loads(result.stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AudioAnalysisError(f"ffprobe returned invalid JSON for {path}") from exc
    return bool(payload.get("streams"))


def _decode_mono_s16(path: Path) -> array[int]:
    result = _run([
        "ffmpeg", "-v", "error", "-i", str(path), "-map", "0:a:0",
        "-vn", "-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "s16le", "-",
    ])
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise AudioAnalysisError(f"ffmpeg audio decode failed for {path}: {detail or 'unknown error'}")
    samples: array[int] = array("h")
    samples.frombytes(result.stdout)
    return samples


def _rms_envelope(samples: array[int]) -> list[float]:
    window = SAMPLE_RATE * WINDOW_MS // 1000
    hop = SAMPLE_RATE * HOP_MS // 1000
    envelope: list[float] = []
    for start in range(0, len(samples) - window + 1, hop):
        chunk = samples[start:start + window]
        mean_square = sum(value * value for value in chunk) / len(chunk)
        rms = math.sqrt(mean_square) / 32768.0
        envelope.append(20.0 * math.log10(max(rms, 1e-12)))
    return envelope


def _round(value: float | None) -> float | None:
    return None if value is None else round(value, 2)


def analyze(path: Path) -> dict[str, Any]:
    path = path.resolve()
    if not path.is_file():
        raise AudioAnalysisError(f"media file does not exist: {path}")

    common: dict[str, Any] = {
        "file": str(path),
        "thresholds": {
            "window_ms": WINDOW_MS,
            "hop_ms": HOP_MS,
            "edge_ignore_ms": EDGE_IGNORE_MS,
            "min_prominence_db": MIN_PROMINENCE_DB,
            "min_event_rms_dbfs": MIN_EVENT_RMS_DBFS,
            "min_event_windows": MIN_EVENT_WINDOWS,
        },
    }
    if not _has_audio(path):
        return {
            **common,
            "decision": "mute",
            "reason": "no_track",
            "metrics": {
                "peak_events": 0,
                "max_prominence_db": None,
                "max_event_rms_dbfs": None,
                "max_rms_dbfs": None,
            },
        }

    samples = _decode_mono_s16(path)
    envelope = _rms_envelope(samples)
    max_rms = max(envelope, default=-240.0)
    if not samples or max_rms <= DIGITAL_SILENCE_DBFS:
        return {
            **common,
            "decision": "mute",
            "reason": "digital_silence",
            "metrics": {
                "peak_events": 0,
                "max_prominence_db": None,
                "max_event_rms_dbfs": None,
                "max_rms_dbfs": _round(max_rms),
            },
        }

    edge = EDGE_IGNORE_MS // HOP_MS
    side = SIDE_MS // HOP_MS
    guard = GUARD_MS // HOP_MS
    first = max(edge, side + guard)
    last = min(len(envelope) - edge, len(envelope) - side - guard)
    candidates: list[tuple[int, bool, float, float]] = []
    for index in range(first, last):
        left = envelope[index - guard - side:index - guard]
        right = envelope[index + guard + 1:index + guard + 1 + side]
        if not left or not right:
            continue
        # Taking the louder side prevents the onset of a sustained hum from
        # masquerading as a transient merely because the track began quietly.
        baseline = max(statistics.median(left), statistics.median(right))
        prominence = envelope[index] - baseline
        credible = (
            prominence >= MIN_PROMINENCE_DB
            and envelope[index] >= MIN_EVENT_RMS_DBFS
        )
        candidates.append((index, credible, envelope[index], prominence))

    events: list[list[tuple[int, bool, float, float]]] = []
    run: list[tuple[int, bool, float, float]] = []
    for row in candidates:
        if row[1]:
            if run and row[0] != run[-1][0] + 1:
                if len(run) >= MIN_EVENT_WINDOWS:
                    events.append(run)
                run = []
            run.append(row)
        elif run:
            if len(run) >= MIN_EVENT_WINDOWS:
                events.append(run)
            run = []
    if len(run) >= MIN_EVENT_WINDOWS:
        events.append(run)

    event_rows = [row for event in events for row in event]
    max_prominence = max((row[3] for row in candidates), default=None)
    max_event_rms = max((row[2] for row in event_rows), default=None)
    decision = "keep" if events else "mute"
    return {
        **common,
        "decision": decision,
        "reason": "transient" if events else "flat",
        "metrics": {
            "peak_events": len(events),
            "max_prominence_db": _round(max_prominence),
            "max_event_rms_dbfs": _round(max_event_rms),
            "max_rms_dbfs": _round(max_rms),
        },
    }


def _tsv(result: dict[str, Any]) -> str:
    metrics = result["metrics"]
    values = [
        result["decision"],
        result["reason"],
        metrics["peak_events"],
        metrics["max_prominence_db"],
        metrics["max_event_rms_dbfs"],
    ]
    return "\t".join("—" if value is None else str(value) for value in values)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Mute flat hum/noise; keep a whole track only when credible transient peaks exist."
    )
    parser.add_argument("media", type=Path)
    parser.add_argument("--format", choices=("json", "tsv"), default="json")
    args = parser.parse_args()
    try:
        result = analyze(args.media)
    except AudioAnalysisError as exc:
        print(f"audio analysis failed: {exc}", file=sys.stderr)
        return 2
    if args.format == "tsv":
        print(_tsv(result))
    else:
        print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
