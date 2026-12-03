#!/usr/bin/env python3
"""Package clean un-subtitled C01-C10 + ACT7 footage with Chinese overlays, subtitles, black cards, and Chinese VO mix."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
EN_SEGMENTS_JSON = Path(os.environ.get("EN_SEGMENTS_JSON", str(BASE_DIR.parent / "steve-jobs-biography-en/segments_en.json")))
TIMELINE_JSON = BASE_DIR / "dubbing_timeline_zh.json"
WORK_DIR = BASE_DIR / "work"
EXACT_TIMINGS_JSON = WORK_DIR / "exact_video_timings.json"
MANIFEST_JSON = WORK_DIR / "tts_manifest.json"
AUDIO_MASTER_WAV = WORK_DIR / "final_dub_master_48k.wav"
CLIPS_DIR = BASE_DIR / "clips"

OVERLAYS_DIR = WORK_DIR / "overlays_zh"
PARTS_CLEAN_DIR = WORK_DIR / "parts_clean"
PARTS_FINAL_DIR = WORK_DIR / "parts_final"
RENDER_SWIFT = BASE_DIR / "render_overlays_zh.swift"

CLEAN_OUT = BASE_DIR / "steve_jobs_biography_zh_1080p_clean.mp4"
FINAL_OUT = BASE_DIR / "steve_jobs_biography_zh_1080p_final.mp4"
SRT_OUT = BASE_DIR / "steve_jobs_biography_zh.srt"

FPS = 30
MIN_GAP_S = 0.08


def run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, check=True)


def fmt_srt_time(sec: float) -> str:
    ms = int(round(max(0.0, sec) * 1000))
    h = ms // 3600000
    ms %= 3600000
    m = ms // 60000
    ms %= 60000
    s = ms // 1000
    ms %= 1000
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def clean_sub_text(part_id: str, text: str) -> str:
    if part_id == "L22_p1":
        text = "2011年10月5日，乔布斯辞世，享年五十六岁"
    return text.rstrip("。，、")


def compute_placed_subtitles(manifest: list[dict], seg_map: dict[str, dict]) -> tuple[dict[str, list[tuple[str, str, float, float]]], list[tuple[float, float, str]]]:
    """Replicate mix_zh_dub.py non-overlap VO placement so subtitles match spoken Chinese audio exactly."""
    by_seg: dict[str, list[tuple[str, str, float, float]]] = {}
    srt_entries: list[tuple[float, float, str]] = []
    prev_end_s = 0.0
    act7_start = seg_map["ACT7"]["start_s"]

    for it in manifest:
        pid = it["part_id"]
        seg_id = it["segment"]
        seg_info = seg_map[seg_id]
        fitted_dur = float(it["fitted_dur"])

        place_s = max(float(it["start_s"]), prev_end_s + MIN_GAP_S if prev_end_s > 0 else float(it["start_s"]))
        end_s = min(place_s + fitted_dur, act7_start)
        prev_end_s = end_s

        txt = clean_sub_text(pid, it["text"])
        srt_entries.append((place_s, end_s, txt))

        loc_s = max(0.0, place_s - seg_info["start_s"])
        loc_e = min(seg_info["duration_s"], end_s - seg_info["start_s"])
        if loc_e > loc_s + 0.05:
            by_seg.setdefault(seg_id, []).append((pid, txt, loc_s, loc_e))

    return by_seg, srt_entries


def render_clip_mkv(
    src_mp4: Path,
    n_frames: int,
    overlays: list[tuple[Path, float, float]],
    out_mkv: Path,
    fade_in: float = 0.0,
    fade_out: float = 0.0,
    is_archival: bool = False,
) -> None:
    exact_dur = n_frames / float(FPS)
    inputs = ["-i", str(src_mp4)]
    for png, _, _ in overlays:
        inputs.extend(["-loop", "1", "-t", f"{exact_dur + 0.2:.3f}", "-i", str(png)])

    if is_archival:
        v_chain = (
            "[0:v]fps=30,scale=1920:1080,setsar=1,"
            "tpad=stop_mode=clone:stop_duration=0.15,"
            f"trim=duration={exact_dur:.6f},setpts=PTS-STARTPTS,format=yuv420p"
        )
    else:
        v_chain = (
            "[0:v]scale=1920:1080:flags=lanczos,unsharp=5:5:0.45:3:3:0.0,"
            f"fps=30,setsar=1,trim=duration={exact_dur:.6f},setpts=PTS-STARTPTS,format=yuv420p"
        )

    if fade_in > 0:
        v_chain += f",fade=t=in:st=0:d={fade_in:.2f}"
    if fade_out > 0:
        v_chain += f",fade=t=out:st={max(0.0, exact_dur - fade_out):.6f}:d={fade_out:.2f}"
    v_chain += "[base]"

    filters = [v_chain]
    prev = "[base]"
    for idx, (_, t0, t1) in enumerate(overlays, start=1):
        t0_c = max(0.0, min(exact_dur - 0.06, t0))
        t1_c = max(t0_c + 0.06, min(exact_dur, t1))
        out_tag = f"[v{idx}]"
        filters.append(f"{prev}[{idx}:v]overlay=0:0:enable='between(t,{t0_c:.3f},{t1_c:.3f})'{out_tag}")
        prev = out_tag

    run([
        "/opt/homebrew/bin/ffmpeg", "-y", *inputs,
        "-filter_complex", ";".join(filters),
        "-map", prev, "-an",
        "-frames:v", str(n_frames),
        "-c:v", "libx264", "-crf", "16", "-preset", "medium",
        str(out_mkv),
    ])


def render_card_mkv(png_path: Path, n_frames: int, out_mkv: Path) -> None:
    exact_dur = n_frames / float(FPS)
    run([
        "/opt/homebrew/bin/ffmpeg", "-y",
        "-loop", "1", "-t", f"{exact_dur + 0.2:.3f}", "-i", str(png_path),
        "-vf", (
            f"fps=30,scale=1920:1080,trim=duration={exact_dur:.6f},setpts=PTS-STARTPTS,"
            f"fade=t=in:st=0:d=0.12,fade=t=out:st={max(0.0, exact_dur - 0.18):.6f}:d=0.18,format=yuv420p"
        ),
        "-an", "-frames:v", str(n_frames),
        "-c:v", "libx264", "-crf", "16", "-preset", "medium",
        str(out_mkv),
    ])


def main() -> None:
    OVERLAYS_DIR.mkdir(parents=True, exist_ok=True)
    PARTS_CLEAN_DIR.mkdir(parents=True, exist_ok=True)
    PARTS_FINAL_DIR.mkdir(parents=True, exist_ok=True)

    exact = json.loads(EXACT_TIMINGS_JSON.read_text(encoding="utf-8"))
    seg_map = {it["id"]: it for it in exact["items"]}
    en_spec = json.loads(EN_SEGMENTS_JSON.read_text(encoding="utf-8"))
    zh_timeline = json.loads(TIMELINE_JSON.read_text(encoding="utf-8"))
    manifest = json.loads(MANIFEST_JSON.read_text(encoding="utf-8"))

    by_seg_subs, srt_entries = compute_placed_subtitles(manifest, seg_map)

    # Map Chinese overlays_zh onto exact local start/end times from segments_en.json
    en_ov_by_seg = {s["id"]: s.get("overlays", []) for s in en_spec["segments"]}
    zh_ov_by_seg: dict[str, list[dict]] = {}
    for ov in zh_timeline["overlays_zh"]:
        zh_ov_by_seg.setdefault(ov["segment"], []).append(ov)

    overlay_jobs: list[dict] = []
    seg_overlays_final: dict[str, list[tuple[Path, float, float]]] = {}

    for seg_id in [f"C{i:02d}" for i in range(1, 11)]:
        ov_list: list[tuple[Path, float, float]] = []
        en_ovs = en_ov_by_seg.get(seg_id, [])
        zh_ovs = zh_ov_by_seg.get(seg_id, [])
        assert len(en_ovs) == len(zh_ovs), f"Overlay count mismatch in {seg_id}"
        for j, (e_ov, z_ov) in enumerate(zip(en_ovs, zh_ovs), start=1):
            png = OVERLAYS_DIR / f"{seg_id}_ov_{j:02d}.png"
            overlay_jobs.append({
                "outputPath": str(png),
                "mode": z_ov["mode"],
                "primary": z_ov["primary"],
                "secondary": z_ov.get("secondary"),
                "footer": None,
                "position": z_ov.get("position", "center"),
            })
            ov_list.append((png, float(e_ov["start"]), float(e_ov["end"])))

        for pid, txt, t0, t1 in by_seg_subs.get(seg_id, []):
            png = OVERLAYS_DIR / f"sub_{pid}.png"
            overlay_jobs.append({
                "outputPath": str(png),
                "mode": "subtitle",
                "primary": txt,
                "secondary": None,
                "footer": None,
                "position": "bottom",
            })
            ov_list.append((png, t0, t1))
        seg_overlays_final[seg_id] = ov_list

    # 3 Chinese transition black cards
    card_pngs: dict[str, Path] = {}
    for card in zh_timeline["transition_cards_zh"]:
        cid = card["id"]
        png = OVERLAYS_DIR / f"{cid}.png"
        primary = "非同凡响" if cid == "TC_1997" else card["primary"]
        mode = "memorial_card" if cid == "TC_2011_MEMORIAL" else "year_card"
        footer = "Steve Jobs · 1955 — 2011" if cid == "TC_2011_MEMORIAL" else card.get("footer")
        overlay_jobs.append({
            "outputPath": str(png),
            "mode": mode,
            "primary": primary,
            "secondary": card.get("secondary"),
            "footer": footer,
            "position": "center",
        })
        card_pngs[cid] = png

    # 3 ACT7 Chinese epilogue lines
    act7_info = seg_map["ACT7"]
    ep_windows = [(0.8, 7.8), (8.4, 15.8), (16.4, 24.8)]
    ep_lines = [ep["zh_text"] for ep in zh_timeline["archival_act7"]["epilogue_subtitles"]]
    ep_overlays: list[tuple[Path, float, float]] = []
    for idx, (line, (t0, t1)) in enumerate(zip(ep_lines, ep_windows), start=1):
        png = OVERLAYS_DIR / f"EPILOGUE_{idx:02d}.png"
        overlay_jobs.append({
            "outputPath": str(png),
            "mode": "epilogue",
            "primary": line,
            "secondary": None,
            "footer": None,
            "position": "bottom",
        })
        ep_overlays.append((png, t0, t1))
        srt_entries.append((act7_info["start_s"] + t0, act7_info["start_s"] + t1, line))

    jobs_json = WORK_DIR / "overlay_jobs_zh.json"
    jobs_json.write_text(json.dumps(overlay_jobs, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Rendering {len(overlay_jobs)} Chinese PNG overlays via Swift...")
    run(["swift", str(RENDER_SWIFT), str(jobs_json)])

    # Render video-only clean & final segments (reuse existing clean/card/ACT7 MKVs when duration matches)
    def has_frames(p: Path, expected_nf: int) -> bool:
        if not p.is_file():
            return False
        out = run([
            "/opt/homebrew/bin/ffprobe", "-v", "error",
            "-show_entries", "format=duration", "-of", "csv=p=0", str(p),
        ]).stdout.strip()
        try:
            return abs(float(out) - (expected_nf / float(FPS))) < 0.025
        except ValueError:
            return False

    clean_seq: list[Path] = []
    final_seq: list[Path] = []
    for it in exact["items"]:
        iid = it["id"]
        nf = int(it["frames"])
        if iid.startswith("TC_"):
            tc_mkv = WORK_DIR / f"{iid}.mkv"
            if not has_frames(tc_mkv, nf):
                print(f"Rendering card {iid} ({nf}f)...")
                render_card_mkv(card_pngs[iid], nf, tc_mkv)
            else:
                print(f"Reusing card {iid} ({nf}f)...")
            clean_seq.append(tc_mkv)
            final_seq.append(tc_mkv)
        elif iid == "ACT7":
            act7_src = CLIPS_DIR / "act7_clean.mp4"
            c_clean = PARTS_CLEAN_DIR / "ACT7.mkv"
            c_final = PARTS_FINAL_DIR / "ACT7.mkv"
            if not has_frames(c_clean, nf):
                print(f"Rendering ACT7 clean ({nf}f)...")
                render_clip_mkv(act7_src, nf, [], c_clean, fade_in=0.35, fade_out=1.2, is_archival=True)
            else:
                print(f"Reusing ACT7 clean ({nf}f)...")
            if not has_frames(c_final, nf):
                print(f"Rendering ACT7 final ({nf}f)...")
                render_clip_mkv(act7_src, nf, ep_overlays, c_final, fade_in=0.35, fade_out=1.2, is_archival=True)
            else:
                print(f"Reusing ACT7 final ({nf}f)...")
            clean_seq.append(c_clean)
            final_seq.append(c_final)
        else:
            src = CLIPS_DIR / f"{iid}.mp4"
            c_clean = PARTS_CLEAN_DIR / f"{iid}.mkv"
            c_final = PARTS_FINAL_DIR / f"{iid}.mkv"
            fade_in = 0.25 if iid == "C01" else 0.0
            if not has_frames(c_clean, nf):
                print(f"Rendering {iid} clean ({nf}f)...")
                render_clip_mkv(src, nf, [], c_clean, fade_in=fade_in)
            else:
                print(f"Reusing {iid} clean ({nf}f)...")
            print(f"Rendering {iid} final ({nf}f, {len(seg_overlays_final[iid])} overlays)...")
            render_clip_mkv(src, nf, seg_overlays_final[iid], c_final, fade_in=fade_in)
            clean_seq.append(c_clean)
            final_seq.append(c_final)

    for label, seq, out_mp4 in [
        ("clean", clean_seq, CLEAN_OUT),
        ("final", final_seq, FINAL_OUT),
    ]:
        concat_txt = WORK_DIR / f"concat_v_{label}.txt"
        concat_txt.write_text("\n".join(f"file '{p}'" for p in seq) + "\n", encoding="utf-8")
        joined_v = WORK_DIR / f"joined_v_{label}.mkv"
        run([
            "/opt/homebrew/bin/ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_txt),
            "-c:v", "copy", str(joined_v),
        ])
        run([
            "/opt/homebrew/bin/ffmpeg", "-y", "-i", str(joined_v), "-i", str(AUDIO_MASTER_WAV),
            "-map", "0:v:0", "-map", "1:a:0",
            "-c:v", "copy", "-c:a", "aac", "-b:a", "256k", "-ar", "48000", "-ac", "2",
            "-movflags", "+faststart", str(out_mp4),
        ])
        print(f"Packaged {out_mp4.name}")

    srt_lines = [
        f"{idx}\n{fmt_srt_time(s)} --> {fmt_srt_time(e)}\n{txt}\n"
        for idx, (s, e, txt) in enumerate(srt_entries, start=1)
    ]
    SRT_OUT.write_text("\n".join(srt_lines), encoding="utf-8")
    print(f"Updated {SRT_OUT.name} ({len(srt_entries)} entries)")


if __name__ == "__main__":
    main()
