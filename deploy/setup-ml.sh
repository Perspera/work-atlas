#!/usr/bin/env bash
# 在服务器上创建独立 ML venv，不改变 Web 进程依赖。
set -euo pipefail
APP_DIR="${1:-/opt/work-atlas}"
PY="${PYTHON:-python3.11}"
VENV="$APP_DIR/ml-venv"
if [ ! -x "$PY" ]; then
  echo "python not found: $PY" >&2
  exit 1
fi
"$PY" -m venv "$VENV"
"$VENV/bin/pip" install --upgrade pip
"$VENV/bin/pip" install -r "$APP_DIR/current/requirements-ml.txt"
echo "ML venv ready: $VENV"
echo "set config.json: ml_enabled=true, ml_python=$VENV/bin/python"
