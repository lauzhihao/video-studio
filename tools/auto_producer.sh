#!/usr/bin/env bash
# tools/auto_producer.sh — 调度 CLI 包装（默认 review；按原样转发显式参数）

set -euo pipefail

# 项目根目录
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

# 补充 macOS launchd 守护进程可能缺失的 PATH
export PATH="${HOME}/.local/bin:/opt/homebrew/bin:/opt/homebrew/sbin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:${PATH:-}"

# 切换工作目录至项目根目录
cd "${REPO_ROOT}"

# 调用核心 Python 调度引擎
exec /opt/homebrew/bin/python3 "${REPO_ROOT}/tools/auto_producer.py" "$@"
