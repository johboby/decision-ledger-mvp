#!/usr/bin/env bash
# 决策例外台账 MVP 启动脚本（零依赖，Python 3.9+ 即可）
cd "$(dirname "$0")" || exit 1
PORT="${1:-8765}"
echo "启动决策例外台账 → http://127.0.0.1:${PORT}"
python3 app.py --port "$PORT"
