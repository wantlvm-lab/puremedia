#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MODE="${PUREMEDIA_MODE:-local}"
PORT="${PORT:-8765}"
if [[ "$MODE" == "public" ]]; then
  HOST="${HOST:-0.0.0.0}"
else
  HOST="${HOST:-127.0.0.1}"
fi

if [[ ! -x "$ROOT_DIR/.venv/bin/python" ]]; then
  echo "正在初始化 Python 虚拟环境..."
  if command -v uv >/dev/null 2>&1; then
    uv venv --python python3 "$ROOT_DIR/.venv"
    uv pip install --python "$ROOT_DIR/.venv/bin/python" -e "$ROOT_DIR"
  else
    python3 -m venv "$ROOT_DIR/.venv"
    "$ROOT_DIR/.venv/bin/python" -m pip install --upgrade pip
    "$ROOT_DIR/.venv/bin/pip" install -e "$ROOT_DIR"
  fi
fi

if ! command -v ffmpeg >/dev/null 2>&1; then
  echo "⚠️  未检测到 FFmpeg：YouTube 1080p/4K 音视频合并与 X 真 GIF 转换需要 FFmpeg。"
  echo "   macOS: brew install ffmpeg | Ubuntu/Debian: sudo apt install ffmpeg"
fi

echo "🚀 PureMedia 已启动 (${MODE} 模式): http://${HOST}:${PORT}"
if [[ "$MODE" == "public" ]]; then
  exec "$ROOT_DIR/.venv/bin/uvicorn" backend.main:app --host "$HOST" --port "$PORT"
else
  exec "$ROOT_DIR/.venv/bin/uvicorn" backend.main:app --host "$HOST" --port "$PORT" --reload
fi
