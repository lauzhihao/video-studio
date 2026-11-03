#!/usr/bin/env python3
"""Explicit billed third-party image API helper.

Use gen-frame.py for session generation. This helper is only called when the API
backend or an API fallback has been explicitly selected. Subscription access does
not cover this provider's API charges; historical measured prices are not current
quotes. Reported task costs are recorded in ~/.video-studio-genimage.log.

Arguments: --prompt-file or --prompt, --out, repeatable --ref, --size, --model,
--ref-max and --timeout. CODEPROXY_API_KEY is required; CODEPROXY_BASE_URL selects
the endpoint. See --help and the implementation for the current request format.
"""
import argparse, base64, io, json, os, subprocess, sys, time, urllib.request, urllib.error, urllib.parse


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def ledger(model, task_id, cost, w, h, out):
    """钱账唯一落笔点。cost 列除了金额还可为 submitted/failed/timeout ——
    submitted 无终态行 = 悬账, 见文件头对账说明。"""
    with open(os.path.expanduser("~/.video-studio-genimage.log"), "a") as f:
        f.write("%s\t%s\t%s\t%s\t%dx%d\t%s\n" % (
            time.strftime("%Y-%m-%d %H:%M:%S"), model, task_id, cost, w, h,
            os.path.abspath(out)))


def system_proxy():
    """macOS: scutil --proxy 读 HTTPS 代理; 没有就返回 None。"""
    try:
        out = subprocess.check_output(["scutil", "--proxy"], text=True, timeout=5)
    except Exception:
        return None
    kv = {}
    for line in out.splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            kv[k.strip()] = v.strip()
    if kv.get("HTTPSEnable") == "1" and kv.get("HTTPSProxy"):
        return "http://%s:%s" % (kv["HTTPSProxy"], kv.get("HTTPSPort", "8080"))
    if kv.get("HTTPEnable") == "1" and kv.get("HTTPProxy"):
        return "http://%s:%s" % (kv["HTTPProxy"], kv.get("HTTPPort", "8080"))
    return None


def opener():
    proxy = os.environ.get("https_proxy") or os.environ.get("HTTPS_PROXY") or system_proxy()
    if proxy:
        h = urllib.request.ProxyHandler({"https": proxy, "http": proxy})
        return urllib.request.build_opener(h), proxy
    return urllib.request.build_opener(), None


def ref_to_data_url(path, ref_max):
    """参考图 -> data URL。

    带 alpha 的锚图发 PNG, 不透明的仍发 JPEG。
    JPEG 没有 alpha 通道: 透明锚图若走 convert("RGB") + JPEG, 透明区会塌成它底下存的 RGB
    (实测 husky 的 wok.png 底下是纯黑), 于是"无背景"的锚变成"纯黑背景"的锚。透明是有意的
    设计——背景为空就没有背景可抄——所以这里必须保住它。
    """
    from PIL import Image
    im = Image.open(path)
    has_alpha = im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info)
    im = im.convert("RGBA" if has_alpha else "RGB")
    w, h = im.size
    if max(w, h) > ref_max:
        s = ref_max / max(w, h)
        im = im.resize((max(1, int(w * s)), max(1, int(h * s))), Image.LANCZOS)
    buf = io.BytesIO()
    if has_alpha:
        im.save(buf, format="PNG", optimize=True)
        return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()
    im.save(buf, format="JPEG", quality=92)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()


def request(op, url, key, body=None, timeout=120):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method="POST" if data else "GET")
    req.add_header("Authorization", "Bearer " + key)
    req.add_header("Content-Type", "application/json")
    try:
        with op.open(req, timeout=timeout) as r:
            raw = r.read()
            return r.status, raw
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--prompt")
    ap.add_argument("--prompt-file")
    ap.add_argument("--out", required=True)
    ap.add_argument("--ref", action="append", default=[])
    ap.add_argument("--size", default="9:16")
    ap.add_argument("--model", default=os.environ.get("GEN_IMAGE_MODEL", "gpt-image-2"))
    ap.add_argument("--n", type=int, default=1)
    ap.add_argument("--ref-max", type=int, default=1024)
    ap.add_argument("--timeout", type=int, default=600)
    ap.add_argument("--poll", type=float, default=6.0)
    ap.add_argument("--debug", action="store_true")
    a = ap.parse_args()

    key = os.environ.get("CODEPROXY_API_KEY")
    if not key:
        sys.exit("缺 CODEPROXY_API_KEY(写在 ~/.zshrc; 新 shell 或 source ~/.zshrc)")
    base = os.environ.get("CODEPROXY_BASE_URL", "https://codeproxy.dev/v1").rstrip("/")
    if a.prompt_file:
        prompt = open(a.prompt_file, encoding="utf-8").read().strip()
    elif a.prompt:
        prompt = a.prompt
    else:
        sys.exit("要 --prompt 或 --prompt-file")
    if os.path.exists(a.out):
        try:
            from PIL import Image
            with Image.open(a.out) as existing:
                existing.verify()
        except Exception as error:
            sys.exit(f"Existing output is invalid; isolate it before explicitly retrying API generation: {error}")
        log("已存在且有效, 跳过: %s" % a.out)
        return

    op, proxy = opener()
    log("代理: %s" % (proxy or "无(直连)"))
    body = {"model": a.model, "prompt": prompt, "n": a.n, "size": a.size}
    if a.ref:
        body["images"] = [ref_to_data_url(p, a.ref_max) for p in a.ref]
    t0 = time.time()
    st, raw = request(op, base + "/images/generations", key, body, timeout=180)
    if a.debug:
        log("submit http=%d body=%s" % (st, raw[:600]))
    try:
        resp = json.loads(raw)
    except Exception:
        sys.exit("提交失败 http=%d 非 JSON: %s" % (st, raw[:300]))
    if st != 200:
        sys.exit("提交失败 http=%d: %s" % (st, json.dumps(resp, ensure_ascii=False)[:400]))

    # ---- 两种返回: 同步(data[].url / b64_json) 或 任务制(data[].task_id) ----
    items = resp.get("data") or []
    img_bytes, cost, task_id = None, None, None
    if items and items[0].get("task_id"):
        task_id = items[0]["task_id"]
        log("任务 %s 已提交, 轮询中" % task_id)
        ledger(a.model, task_id, "submitted", 0, 0, a.out)
        while time.time() - t0 < a.timeout:
            time.sleep(a.poll)
            st2, raw2 = request(op, base + "/tasks/" + task_id, key, None, timeout=60)
            try:
                t = json.loads(raw2).get("data") or {}
            except Exception:
                if a.debug:
                    log("poll http=%d %s" % (st2, raw2[:200]))
                continue
            status = t.get("status")
            if a.debug:
                log("poll %s progress=%s" % (status, t.get("progress")))
            if status == "completed":
                cost = t.get("cost")
                imgs = (t.get("result") or {}).get("images") or []
                if not imgs:
                    ledger(a.model, task_id, "failed-no-images", 0, 0, a.out)
                    sys.exit("完成但没有 images: %s" % json.dumps(t, ensure_ascii=False)[:400])
                first = imgs[0]
                url = first.get("url")
                if isinstance(url, list):
                    url = url[0]
                if first.get("b64_json"):
                    img_bytes = base64.b64decode(first["b64_json"])
                elif url:
                    with op.open(urllib.request.Request(url), timeout=180) as r:
                        img_bytes = r.read()
                break
            if status in ("failed", "error", "cancelled"):
                ledger(a.model, task_id, "failed", 0, 0, a.out)
                sys.exit("任务失败: %s" % json.dumps(t, ensure_ascii=False)[:400])
        else:
            ledger(a.model, task_id, "timeout", 0, 0, a.out)
            sys.exit("超时 %ds, 任务 %s 未完成(可稍后 GET %s/tasks/%s)" % (a.timeout, task_id, base, task_id))
    else:
        first = items[0] if items else {}
        if first.get("b64_json"):
            img_bytes = base64.b64decode(first["b64_json"])
        elif first.get("url"):
            url = first["url"][0] if isinstance(first["url"], list) else first["url"]
            with op.open(urllib.request.Request(url), timeout=180) as r:
                img_bytes = r.read()
        else:
            sys.exit("看不懂的返回(加 --debug 看原始): %s" % json.dumps(resp, ensure_ascii=False)[:400])

    os.makedirs(os.path.dirname(os.path.abspath(a.out)) or ".", exist_ok=True)
    if not img_bytes.startswith(b"\x89PNG"):
        from PIL import Image
        Image.open(io.BytesIO(img_bytes)).save(a.out, format="PNG")
    else:
        open(a.out, "wb").write(img_bytes)
    try:
        from PIL import Image
        with Image.open(a.out) as result:
            w, h = result.size
            result.verify()
    except Exception:
        w = h = 0
    ledger(a.model, task_id or "sync", cost if cost is not None else "?", w, h, a.out)
    if not w or not h:
        sys.exit("API returned an invalid image; charge recorded, output is not a successful artifact")
    log("-> %s  %dx%d  cost=$%s  %.0fs" % (a.out, w, h, cost if cost is not None else "?", time.time() - t0))


if __name__ == "__main__":
    main()
