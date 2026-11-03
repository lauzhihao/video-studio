#!/usr/bin/env python3
"""火山方舟（豆包）Seedance 视频生成 API 客户端。stdlib-only。

这是独立、显式调用的 API 工具，不属于 /sm 默认生成路由。调用可能产生单独 API 费用。
鉴权：环境变量 ARK_API_KEY（先 source ~/.zshenv）。

单条（提交→轮询→下载，一步到位）：
  python3 reference/seedance.py run \
      --model doubao-seedance-2-0-mini-260615 \
      --frame frames/b01.png --prompt-file prompts/video-b01.txt \
      --out clips/b01.mp4 \
      --duration 4 --resolution 720p --ratio 9:16 --watermark false

批量（并发提交全部任务，服务端并行生成，逐个落盘）：
  python3 reference/seedance.py batch --manifest jobs.json \
      --model doubao-seedance-2-0-mini-260615 \
      --duration 4 --resolution 720p --ratio 9:16 --watermark false \
      --backup-dir retired/old-clips

manifest 为 JSON 数组：[{"id": "b01", "frame": "...png", "prompt_file": "...txt", "out": "...mp4"}, ...]
路径相对 manifest 所在目录解析。

提示词文件里以 # 开头的行视为注释剔除。--backup-dir：覆盖已存在的 out 前先移走旧文件。
下载原子化（先写 .part 再 rename）。任务查询接口按 Ark v3 contents/generations/tasks。
"""

import argparse
import base64
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request

BASE = os.environ.get("ARK_BASE_URL", "https://ark.cn-beijing.volces.com/api/v3")

# 提交阶段可重试的错误码/HTTP 状态（限流、内部错误）
RETRYABLE_HTTP = {429, 500, 502, 503, 504}


def log(msg):
    print(msg, flush=True)


def api_key():
    key = os.environ.get("ARK_API_KEY", "")
    if not key:
        sys.exit("ARK_API_KEY 未设置；先 source ~/.zshenv")
    return key


def request(method, url, body=None, timeout=60):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key()}",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        raw = e.read().decode(errors="replace")
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, {"error": {"code": "NonJSON", "message": raw[:500]}}


def frame_data_uri(path):
    ext = os.path.splitext(path)[1].lower()
    mime = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}.get(ext)
    if not mime:
        sys.exit(f"不支持的首帧格式: {path}")
    with open(path, "rb") as f:
        return f"data:{mime};base64," + base64.b64encode(f.read()).decode()


def read_prompt(path):
    with open(path, encoding="utf-8") as f:
        lines = [ln for ln in f.read().splitlines() if not ln.lstrip().startswith("#")]
    text = "\n".join(lines).strip()
    if not text:
        sys.exit(f"提示词为空: {path}")
    return text


def create_task(args, prompt, frame_path):
    body = {
        "model": args.model,
        "content": [
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": frame_data_uri(frame_path)}, "role": "first_frame"},
        ],
        "resolution": args.resolution,
        "ratio": args.ratio,
        "duration": args.duration,
        "watermark": args.watermark == "true",
    }
    if args.seed is not None:
        body["seed"] = args.seed
    for attempt in range(1, 6):
        status, resp = request("POST", f"{BASE}/contents/generations/tasks", body)
        if status == 200 and resp.get("id"):
            return resp["id"]
        err = resp.get("error", {})
        if status in RETRYABLE_HTTP or err.get("code") in ("QuotaExceeded", "RateLimitExceeded", "ServerOverloaded"):
            wait = min(15 * attempt, 60)
            log(f"  提交被限流/内部错误（{status} {err.get('code')}），{wait}s 后重试 {attempt}/5")
            time.sleep(wait)
            continue
        sys.exit(f"创建任务失败 HTTP {status}: {json.dumps(resp, ensure_ascii=False)}")
    sys.exit("创建任务重试 5 次仍失败")


def get_task(task_id):
    status, resp = request("GET", f"{BASE}/contents/generations/tasks/{task_id}")
    if status != 200:
        log(f"  查询 {task_id} HTTP {status}: {json.dumps(resp, ensure_ascii=False)[:300]}")
    return resp


def download(url, out):
    part = out + ".part"
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    with urllib.request.urlopen(url, timeout=300) as r, open(part, "wb") as f:
        shutil.copyfileobj(r, f)
    os.replace(part, out)


def backup_existing(out, backup_dir):
    if not (backup_dir and os.path.exists(out)):
        return
    os.makedirs(backup_dir, exist_ok=True)
    dst = os.path.join(backup_dir, os.path.basename(out))
    n = 1
    while os.path.exists(dst):
        root, ext = os.path.splitext(os.path.join(backup_dir, os.path.basename(out)))
        dst = f"{root}.{n}{ext}"
        n += 1
    shutil.move(out, dst)
    log(f"  旧文件已移至 {dst}")


def probe(path):
    if not shutil.which("ffprobe"):
        return "(无 ffprobe)"
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=width,height:format=duration", "-of", "csv=p=0", path],
            capture_output=True, text=True, timeout=30,
        ).stdout.split()
        wh = out[0] if out else "?"
        dur = out[1] if len(out) > 1 else "?"
        return f"{wh} dur={dur}s"
    except Exception as e:  # 机检失败不阻塞下载结果
        return f"(probe失败: {e})"


class Job:
    def __init__(self, jid, frame, prompt_file, out):
        self.id, self.frame, self.prompt_file, self.out = jid, frame, prompt_file, out
        self.task_id = None
        self.status = "pending"
        self.detail = ""


def run_jobs(jobs, args):
    """提交全部任务，轮询直到全部终态，成功即下载。返回失败数。"""
    for j in jobs:
        prompt = read_prompt(j.prompt_file)
        j.task_id = create_task(args, prompt, j.frame)
        j.status = "submitted"
        log(f"[{j.id}] 已提交 task={j.task_id}")
        time.sleep(1)

    deadline = time.time() + args.timeout
    pending = {j.id: j for j in jobs}
    while pending and time.time() < deadline:
        time.sleep(args.poll_interval)
        for jid in list(pending):
            j = pending[jid]
            resp = get_task(j.task_id)
            st = resp.get("status", "")
            if st in ("queued", "running", ""):
                continue
            if st == "succeeded":
                url = (resp.get("content") or {}).get("video_url", "")
                if not url:
                    j.status, j.detail = "failed", "succeeded 但无 video_url: " + json.dumps(resp, ensure_ascii=False)[:300]
                else:
                    backup_existing(j.out, args.backup_dir)
                    download(url, j.out)
                    j.status = "downloaded"
                    j.detail = probe(j.out)
                    usage = resp.get("usage") or {}
                    log(f"[{j.id}] ✅ {j.out}  {j.detail}  tokens={usage.get('total_tokens', '?')}")
            else:  # failed / cancelled / expired
                j.status = "failed"
                j.detail = json.dumps(resp.get("error") or resp.get("failure_reason") or resp, ensure_ascii=False)[:300]
                log(f"[{j.id}] ❌ {st}: {j.detail}")
            del pending[jid]
    for j in pending.values():
        j.status, j.detail = "timeout", f"task={j.task_id} 超时未终态（任务仍在服务端，可用 wait 子命令续接）"
        log(f"[{j.id}] ⏰ {j.detail}")

    log("\n==== 汇总 ====")
    fails = 0
    for j in jobs:
        ok = j.status == "downloaded"
        fails += 0 if ok else 1
        log(f"{'PASS' if ok else 'FAIL'}  {j.id:<6} {j.status:<10} {j.detail}")
    return fails


def cmd_run(args):
    jobs = [Job(os.path.splitext(os.path.basename(args.out))[0], args.frame, args.prompt_file, args.out)]
    sys.exit(1 if run_jobs(jobs, args) else 0)


def cmd_batch(args):
    base = os.path.dirname(os.path.abspath(args.manifest))
    with open(args.manifest, encoding="utf-8") as f:
        spec = json.load(f)
    jobs = [
        Job(
            item["id"],
            os.path.join(base, item["frame"]),
            os.path.join(base, item["prompt_file"]),
            os.path.join(base, item["out"]),
        )
        for item in spec
    ]
    if args.backup_dir and not os.path.isabs(args.backup_dir):
        args.backup_dir = os.path.join(base, args.backup_dir)
    log(f"共 {len(jobs)} 条任务，模型 {args.model}，{args.resolution}/{args.ratio}/{args.duration}s，watermark={args.watermark}")
    sys.exit(1 if run_jobs(jobs, args) else 0)


def cmd_submit(args):
    task_id = create_task(args, read_prompt(args.prompt_file), args.frame)
    log(task_id)


def cmd_wait(args):
    deadline = time.time() + args.timeout
    while time.time() < deadline:
        resp = get_task(args.task_id)
        st = resp.get("status", "")
        if st == "succeeded":
            url = (resp.get("content") or {}).get("video_url", "")
            if args.out and url:
                backup_existing(args.out, args.backup_dir)
                download(url, args.out)
                log(f"✅ {args.out}  {probe(args.out)}")
            else:
                log(json.dumps(resp, ensure_ascii=False))
            return
        if st in ("failed", "cancelled", "expired"):
            sys.exit(f"❌ {json.dumps(resp, ensure_ascii=False)}")
        time.sleep(args.poll_interval)
    sys.exit("⏰ 等待超时")


def add_gen_args(p, need_frame=True):
    p.add_argument("--model", required=True)
    if need_frame:
        p.add_argument("--frame", required=True, help="首帧图片路径")
        p.add_argument("--prompt-file", required=True)
    p.add_argument("--duration", type=int, default=4)
    p.add_argument("--resolution", default="720p")
    p.add_argument("--ratio", default="9:16")
    p.add_argument("--watermark", choices=["true", "false"], default="false")
    p.add_argument("--seed", type=int, default=None)


def add_wait_args(p):
    p.add_argument("--poll-interval", type=int, default=10)
    p.add_argument("--timeout", type=int, default=1800)
    p.add_argument("--backup-dir", default=None)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("run", help="单条：提交+轮询+下载")
    add_gen_args(p)
    add_wait_args(p)
    p.add_argument("--out", required=True)
    p.set_defaults(fn=cmd_run)

    p = sub.add_parser("batch", help="批量：manifest 全部提交后并行等待")
    add_gen_args(p, need_frame=False)
    add_wait_args(p)
    p.add_argument("--manifest", required=True)
    p.set_defaults(fn=cmd_batch)

    p = sub.add_parser("submit", help="仅提交，打印 task_id")
    add_gen_args(p)
    p.set_defaults(fn=cmd_submit)

    p = sub.add_parser("wait", help="按 task_id 等待并下载")
    add_wait_args(p)
    p.add_argument("--task-id", required=True)
    p.add_argument("--out", default=None)
    p.set_defaults(fn=cmd_wait)

    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
