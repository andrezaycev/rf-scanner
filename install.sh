#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
export PATH="/opt/homebrew/bin:$PATH"

if [[ "$(uname -s)" != Darwin || "$(uname -m)" != arm64 ]]; then
    echo "Требуется macOS на Apple Silicon с нативным arm64-терминалом." >&2
    exit 1
fi

if ! command -v brew >/dev/null; then
    echo "Установите Homebrew с https://brew.sh и повторите ./install.sh." >&2
    exit 1
fi
if ! command -v rtl_power >/dev/null || ! command -v rtl_test >/dev/null; then
    brew install librtlsdr
fi
if ! command -v python3 >/dev/null || ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
    brew install python
fi

python3 -m venv .venv
.venv/bin/python -m pip --disable-pip-version-check install -r requirements.txt
.venv/bin/python -m pip check
echo "Готово. Запуск: ./start.sh"
