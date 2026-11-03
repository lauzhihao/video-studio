#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
blink_transition.py — 神犬漫剧统一「眨眼转场」

原理：POV 眨眼 = 上下两条黑条（眼皮）向画面中央闭合 → 全黑 → 再张开。
切点藏在全黑正中，场景切换在视觉上被"一次眨眼"吃掉。
纯 ffmpeg 实现，不需要任何生成素材，风格永远统一。

用法：
    python3 blink_transition.py <已组装好的成片> --cuts 15.0,36.0,51.0 -o <输出>

    --cuts   转场时间点（秒，逗号分隔），即两镜交界处。
             必须是组装后时间轴上的真实时间码——Flow 实际渲染时长可能与
             分镜表标称时长有出入，务必以实际组装为准。
    -o       输出文件
    --close  闭眼时长（默认 0.12s）
    --hold   全黑保持（默认 0.06s）
    --open   睁眼时长（默认 0.12s）
    --dry-run 只打印 ffmpeg 命令，不执行

要求：ffmpeg / ffprobe 在 PATH 中。

EP2 标称时间码（第 3→4、7→8、10→11 镜交界，供参考，实测为准）：
    --cuts 12.0,30.0,44.0
"""

import argparse
import json
import shutil
import subprocess
import sys


def probe_duration(path):
    p = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "json", path],
        capture_output=True, text=True)
    if p.returncode != 0:
        sys.exit(f"ffprobe 失败：{p.stderr.strip()}")
    try:
        return float(json.loads(p.stdout)["format"]["duration"])
    except (KeyError, ValueError):
        sys.exit("读不到视频时长")


def eased(p):
    # smoothstep，p 为 0..1 的表达式，眼皮动作更 organic
    return f"({p})*({p})*(3-2*({p}))"


def blink_shape(t_cut, close, hold, open_):
    # 时间戳用 geq 的 T（秒）。注意：本版 ffmpeg 中 drawbox 几何表达式
    # 里的 t 不可用（疑似被 thickness 选项污染），故眼皮动画统一用 geq 实现。
    pre = close + hold / 2
    post = hold / 2 + open_
    t0, t1 = t_cut - pre, t_cut - hold / 2
    t2, t3 = t_cut + hold / 2, t_cut + post
    close_p = f"(T-{t0:.6f})/{close:.6f}"
    open_p = f"1-(T-{t2:.6f})/{open_:.6f}"
    return (
        f"between(T,{t0:.6f},{t1:.6f})*{eased(close_p)}"
        f"+between(T,{t1:.6f},{t2:.6f})"
        f"+between(T,{t2:.6f},{t3:.6f})*{eased(open_p)}"
    )


def build_filter(cuts, close, hold, open_):
    shapes = "+".join(f"({blink_shape(c, close, hold, open_)})" for c in cuts)
    bar = f"(min(1,{shapes}))*H/2"        # 眼皮半高：0..H/2
    mask = f"(lt(Y,{bar})+gt(Y,H-{bar}))"  # 上下眼皮区域内为 1
    ch = lambda v: f"{v}(X,Y)*(1-{mask})"  # 眼皮内压黑，其余保留
    pre = close + hold / 2
    post = hold / 2 + open_
    enables = "+".join(f"between(t,{c - pre:.6f},{c + post:.6f})" for c in cuts)
    return f"geq=r='{ch('r')}':g='{ch('g')}':b='{ch('b')}':enable='{enables}'"


def main():
    ap = argparse.ArgumentParser(description="神犬漫剧统一眨眼转场")
    ap.add_argument("input", help="已组装好的成片")
    ap.add_argument("--cuts", required=True,
                    help="转场时间点（秒），逗号分隔，如 15.0,36.0,51.0")
    ap.add_argument("-o", "--output", required=True, help="输出文件")
    ap.add_argument("--close", type=float, default=0.12, help="闭眼时长（秒）")
    ap.add_argument("--hold", type=float, default=0.06, help="全黑保持（秒）")
    ap.add_argument("--open", type=float, default=0.12, help="睁眼时长（秒）")
    ap.add_argument("--dry-run", action="store_true",
                    help="只打印 ffmpeg 命令，不执行")
    a = ap.parse_args()

    for bin_ in ("ffmpeg", "ffprobe"):
        if shutil.which(bin_) is None:
            sys.exit(f"找不到 {bin_}，请先安装 ffmpeg")

    try:
        cuts = sorted(float(x) for x in a.cuts.split(",") if x.strip())
    except ValueError:
        sys.exit("--cuts 必须是数字，逗号分隔")
    if not cuts:
        sys.exit("--cuts 不能为空")

    dur = probe_duration(a.input)
    span = a.close + a.hold / 2  # 切点前后各占时长
    for c in cuts:
        if c < span + 0.05 or c > dur - span - 0.05:
            sys.exit(f"切点 {c}s 太靠近片头/片尾（片长 {dur:.2f}s）")
    for x, y in zip(cuts, cuts[1:]):
        if y - x < 2 * span + 0.1:
            sys.exit(f"切点 {x}s 与 {y}s 太近，转场会重叠")

    vf = build_filter(cuts, a.close, a.hold, a.open)
    cmd = ["ffmpeg", "-y", "-i", a.input,
           "-vf", vf,
           "-c:v", "libx264", "-preset", "fast", "-crf", "18",
           "-pix_fmt", "yuv420p", "-c:a", "copy",
           "-movflags", "+faststart", a.output]
    print("转场点：" + ", ".join(f"{c:.2f}s" for c in cuts))
    if a.dry_run:
        print(" ".join(cmd))
        return
    p = subprocess.run(cmd)
    if p.returncode != 0:
        sys.exit("ffmpeg 执行失败")
    print(f"完成：{a.output}")


if __name__ == "__main__":
    main()
