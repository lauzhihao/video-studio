#!/usr/bin/env python3
"""Session image generation dispatcher with explicit billed-API opt-in.

--backend auto|codex|api: auto and codex try the session-authorized image tool;
api explicitly selects reference/gen-image.py. auto only falls back to that
billed service with --allow-api-fallback. GEN_FRAME_BACKEND can select a backend.
--codex-timeout bounds each session generation attempt (default 420 seconds).

Success prints BACKEND: codex|api. Local logs record the backend and provider
reported charges; historical price estimates are not current pricing guarantees.
Failed output is moved to rejected/ before retrying. Runtime overrides:
GEN_FRAME_CODEX_CMD and GEN_FRAME_API_CMD. An available API key does not imply spending authorization.
"""
import argparse, datetime, os, shlex, signal, subprocess, sys, tempfile, time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# 两腿同后端, 9:16 实测原生 941x1672 —— 宽度掉到阈值以下就是被缩略/压缩过的降质图,
# 按腿失败处理, 不许静默混进成品(codex 是自由发挥的 agent, cp 错缩略图是真实风险)。
MIN_W_916 = 900


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def ledger(backend, out, seconds, ok, dims=None):
    line = (f"{datetime.datetime.now().isoformat(timespec='seconds')} "
            f"backend={backend} ok={ok} {seconds:.0f}s "
            f"{dims[0]}x{dims[1]} {out}\n" if dims else
            f"{datetime.datetime.now().isoformat(timespec='seconds')} "
            f"backend={backend} ok={ok} {seconds:.0f}s -- {out}\n")
    with open(os.path.expanduser("~/.video-studio-genframe.log"), "a") as f:
        f.write(line)


def quarantine(out: Path) -> None:
    """腿失败后把它写出的 out 挪进 rejected/(挪不删) —— 保住兜底腿和 generate 补跑的通路,
    也保住"回头看看它到底生成了什么"的证据。"""
    if not out.is_file():
        return
    rej = out.parent / "rejected"
    rej.mkdir(parents=True, exist_ok=True)
    dst = rej / f"{out.stem}-{datetime.datetime.now().strftime('%H%M%S')}{out.suffix}"
    out.rename(dst)
    log(f"失败产物已隔离: {dst}")


def verify_output(out: Path, t0: float, size: str):
    """出图后的硬校验; 返回 (None|失败原因, (w,h)|None)。
    光看退出码会把「codex 说做完了但没落盘」当成功 —— 必须确认文件真的被新写入。"""
    if not out.is_file():
        return "输出文件不存在", None
    if out.stat().st_mtime < t0 - 1:
        return "输出文件不是本次写入的(mtime 早于启动时间)", None
    if out.stat().st_size == 0:
        return "输出文件为空", None
    try:
        from PIL import Image
        with Image.open(out) as im:
            w, h = im.size
            im.verify()
    except Exception as e:  # PIL 打不开 = 不是有效图片
        return f"文件不是有效图片: {e}", None
    if size == "9:16":
        if not h > w:
            return f"画幅不是竖屏({w}x{h})", (w, h)
        if w < MIN_W_916:
            return f"分辨率过低({w}x{h} < 宽 {MIN_W_916}), 疑似缩略/压缩图", (w, h)
    return None, (w, h)


def codex_instruction(prompt_text: str, out: Path, size: str, refs: list[str]) -> str:
    ref_note = ""
    if refs:
        ref_note = (f"The {len(refs)} attached image(s) are reference images, in order they are "
                    f"Image 1..Image {len(refs)} exactly as the prompt below refers to them.\n")
    return (
        f"Use your built-in image_gen tool (the session-authorized one) to "
        f"generate ONE image, aspect ratio {size}, from the prompt below. {ref_note}"
        f"After generation, copy the generated PNG at its ORIGINAL full resolution to exactly "
        f"this absolute path: {out} , verify it exists and is non-empty, then print the line "
        f"SAVED: {out}\n"
        f"HARD RULES: do NOT use scripts/image_gen.py, do NOT call gpt-image-2 or any HTTP "
        f"image API with an API key, do NOT install anything, do NOT edit any other file, "
        f"do NOT downscale or re-encode the image. "
        f"If the built-in image_gen tool is unavailable, print IMAGE_GEN_UNAVAILABLE and stop "
        f"— no fallback of your own.\n"
        f"--- PROMPT ---\n{prompt_text}\n"
    )


def _read_quiet(path: str) -> str:
    """last-message 文件可能含非 UTF-8 字节(codex 回显任意内容/超时截断) ——
    读不出来不能反过来把成功顶成崩溃(2026-08-30 复审实测)。"""
    try:
        return Path(path).read_bytes().decode("utf-8", errors="replace")
    except OSError:
        return ""


def try_codex(prompt_text, out: Path, size, refs, timeout) -> str | None:
    """跑 codex 腿; 返回 None=成功, 否则失败原因(交给兜底)。
    失败返回前一律隔离本次写出的 out(见 quarantine)。"""
    codex = os.environ.get("GEN_FRAME_CODEX_CMD", "codex")
    with tempfile.NamedTemporaryFile("r", suffix=".txt", delete=False) as lastf:
        last_path = lastf.name
    cmd = [codex, "exec",
           "-s", "workspace-write",           # 只许写工作根(出图目录); 读参考图不受限
           "-C", str(out.parent),
           "--skip-git-repo-check", "--ephemeral",
           "-o", last_path]
    for r in refs:
        cmd += ["-i", str(r)]
    cmd += ["-"]                              # 指令走 stdin, 避免超长参数

    def fail(why: str) -> str:
        quarantine(out)
        try:
            os.unlink(last_path)
        except OSError:
            pass
        return why

    t0 = time.time()
    try:
        # start_new_session: 超时要杀整个进程组 —— codex 沙箱里的孙进程(正在 cp 的那个)
        # 若被过继活下来, 会在兜底腿启动后才落盘, 造成来源错标/覆写(2026-08-30 复审实测)。
        p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, start_new_session=True)
    except OSError as e:                      # 不存在/无执行位/架构不符…全族都要落兜底
        return fail(f"codex 起不来({codex}): {e}")
    try:
        stdout, stderr = p.communicate(input=codex_instruction(prompt_text, out, size, refs),
                                       timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            p.kill()
        p.wait()
        return fail(f"codex 超时(>{timeout}s)")
    last = _read_quiet(last_path)
    try:
        os.unlink(last_path)
    except OSError:
        pass
    if "IMAGE_GEN_UNAVAILABLE" in (stdout + last):
        return fail("codex 报 image_gen 工具不可用")
    if p.returncode != 0:
        return fail(f"codex 退出码 {p.returncode}: {(stderr or stdout).strip()[-300:]}")
    why, _dims = verify_output(out, t0, size)
    if why:
        return fail(f"codex 声称完成但校验失败: {why}; 末消息: {last.strip()[-200:]}")
    return None


def run_api(args_ns) -> int:
    """兜底: 原样转发给 gen-image.py(它自己管代理/计费台账/轮询)。"""
    api = os.environ.get("GEN_FRAME_API_CMD", "")
    base = shlex.split(api) if api else [sys.executable, str(ROOT / "reference" / "gen-image.py")]
    cmd = list(base) + ["--out", str(args_ns.out), "--size", args_ns.size]
    if args_ns.prompt_file:
        cmd += ["--prompt-file", str(args_ns.prompt_file)]
    else:
        cmd += ["--prompt", args_ns.prompt]
    for r in args_ns.ref:
        cmd += ["--ref", str(r)]
    return subprocess.run(cmd).returncode


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--prompt-file", type=Path)
    ap.add_argument("--prompt", default="")
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--ref", action="append", default=[])
    ap.add_argument("--size", default="9:16")
    ap.add_argument("--backend", default=os.environ.get("GEN_FRAME_BACKEND", "auto"),
                    choices=["auto", "codex", "api"])
    ap.add_argument("--allow-api-fallback", action="store_true",
                    help="Explicitly allow billed API fallback after auto session generation fails")
    ap.add_argument("--codex-timeout", type=int, default=420)
    a = ap.parse_args()
    if not a.prompt_file and not a.prompt:
        sys.exit("--prompt-file 或 --prompt 必须给一个")
    if a.prompt_file and not a.prompt_file.is_file():
        sys.exit(f"prompt 文件不存在: {a.prompt_file}")
    if a.out.is_file():
        why, _dims = verify_output(a.out, 0, a.size)
        if why is None:
            log(f"已存在且有效, 跳过: {a.out}")
            return 0
        log(f"已存在图片无效: {why}")
        quarantine(a.out)
    a.out.parent.mkdir(parents=True, exist_ok=True)   # 目录归调度器建, 不依赖某条腿
    prompt_text = a.prompt_file.read_text(encoding="utf-8") if a.prompt_file else a.prompt

    if a.backend in ("auto", "codex"):
        t0 = time.time()
        why = try_codex(prompt_text, a.out, a.size, a.ref, a.codex_timeout)
        if why is None:
            _w, dims = verify_output(a.out, t0, a.size)
            ledger("codex", a.out, time.time() - t0, True, dims)
            print(f"BACKEND: codex")
            print(f"完成: {a.out}")
            return 0
        ledger("codex", a.out, time.time() - t0, False)
        log(f"codex 腿失败: {why}")
        if a.backend == "codex" or not a.allow_api_fallback:
            log("Billed API fallback disabled; select --backend api or --allow-api-fallback explicitly.")
            return 1

    t0 = time.time()
    rc = run_api(a)
    why, dims = verify_output(a.out, t0, a.size)
    ok = rc == 0 and why is None
    ledger("api", a.out, time.time() - t0, ok, dims)
    if ok:
        print(f"BACKEND: api")
        return 0
    if why and rc == 0:
        log(f"api 腿出图但校验失败: {why}")
    quarantine(a.out)                         # 计费腿的坏图同样不许挡住下一次补跑
    return rc or 1


if __name__ == "__main__":
    sys.exit(main())
