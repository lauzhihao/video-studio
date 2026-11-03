"""卡片批量流水线的文字模型调用：一律走 agy（Antigravity CLI），codex 只负责出图（Operator 2026-09-30 定）。

agy 用法要点（实测）：
- `--output-format json` 时 stdout 是 {"status","response",...}，response 是模型的最终文本；
- 不要用 `--json-schema`：它约束的是 agy 追加的任务总结对象，不是模型写的内容；
  所以在提示词里写死键名，这里从 response 里抠第一个 JSON 值再由调用方校验；
- `--sandbox` 且不给 --dangerously-skip-permissions：模型若想调工具会被自动拒绝，正好当护栏；
- 单次 30–50 秒；同一进程内串行调用（锁），避免并发打满同一账号。
"""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
from typing import Any, Optional

AGY_BIN = (
    os.environ.get("SAGY_BIN")
    or os.environ.get("AGY_BIN")
    or (os.path.expanduser("~/.local/bin/sagy") if os.path.exists(os.path.expanduser("~/.local/bin/sagy")) else os.path.expanduser("~/.local/bin/agy"))
)
DEFAULT_MODEL = os.environ.get("CARD_LLM_MODEL", "gemini-3.8-flash-high")
_LOCK = threading.Lock()


class LLMError(RuntimeError):
    pass


def _first_json(text: str) -> Any:
    """从模型文本里取第一个完整 JSON 值（对象或数组），容忍 ```json 围栏和前后说明。"""
    dec = json.JSONDecoder()
    for i, ch in enumerate(text):
        if ch in "{[":
            try:
                val, _ = dec.raw_decode(text[i:])
                return val
            except ValueError:
                continue
    raise LLMError(f"sagy/agy 回复里没有可解析的 JSON：{text[:200]!r}")


def agy_json(prompt: str, model: Optional[str] = None, timeout: int = 300, retries: int = 1) -> Any:
    """跑一次 sagy/agy 打印模式，返回模型回复里的第一个 JSON 值；失败重试 retries 次。"""
    if not os.path.exists(AGY_BIN):
        raise LLMError(f"找不到 sagy/agy：{AGY_BIN}（可用环境变量 SAGY_BIN 或 AGY_BIN 指定）")
    if os.path.basename(AGY_BIN).startswith("sagy"):
        cmd = [AGY_BIN, "auto", "--model", model or DEFAULT_MODEL, "--sandbox", "--disable-slash-commands",
               "--output-format", "json", "--print-timeout", f"{timeout}s",
               "-p", prompt + "\n\n不要调用任何工具，直接输出 JSON。"]
    else:
        cmd = [AGY_BIN, "--model", model or DEFAULT_MODEL, "--sandbox", "--disable-slash-commands",
               "--output-format", "json", "--print-timeout", f"{timeout}s",
               "-p", prompt + "\n\n不要调用任何工具，直接输出 JSON。"]
    last_err = None
    for _ in range(retries + 1):
        with _LOCK, tempfile.TemporaryDirectory(prefix="card_llm_") as cwd:
            try:
                p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout + 30)
            except subprocess.TimeoutExpired:
                last_err = f"agy 超时（>{timeout}s）"
                continue
        if p.returncode != 0:
            last_err = f"agy 退出码 {p.returncode}：{(p.stderr or p.stdout).strip()[-300:]}"
            continue
        try:
            envelope = json.loads(p.stdout)
        except ValueError:
            last_err = f"agy stdout 不是 JSON：{p.stdout[:200]!r}"
            continue
        if envelope.get("status") != "SUCCESS":
            last_err = f"agy 状态 {envelope.get('status')}：{str(envelope)[:300]}"
            continue
        try:
            return _first_json(envelope.get("response") or "")
        except LLMError as e:
            last_err = str(e)
    raise LLMError(last_err or "sagy/agy 调用失败")


sagy_json = agy_json


if __name__ == "__main__":
    import sys
    print(json.dumps(agy_json(sys.argv[1] if len(sys.argv) > 1 else '输出 {"ok": true}'),
                     ensure_ascii=False, indent=1))
