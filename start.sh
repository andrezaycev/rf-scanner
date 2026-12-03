#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
export PATH="/opt/homebrew/bin:$PATH"

if [[ ! -x .venv/bin/python ]] || ! .venv/bin/python -c 'import fastapi, plotly, uvicorn' 2>/dev/null; then
    echo "Сначала выполните ./install.sh." >&2
    exit 1
fi

exec .venv/bin/python -m uvicorn rfscanner.app:app --host 127.0.0.1 --port "${RFSCANNER_PORT:-8765}" --no-access-log
