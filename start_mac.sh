#!/bin/sh
# Run this checkout locally without writing to the shared watchlist.
set -eu
case "$0" in
    */*) cd -- "${0%/*}" ;;
esac
export WATCHLIST_SYNC_DISABLED=1
if [ ! -x .venv/bin/python ]; then
    interpreter=""
    for py in python3.12 python3.11 python3.13 python3; do
        if command -v "$py" >/dev/null 2>&1 && "$py" -c 'import sys; sys.exit(sys.version_info < (3, 10))'; then
            interpreter="$py"
            break
        fi
    done
    if [ -z "$interpreter" ]; then
        echo '请先安装 Python 3.12，再运行本脚本。' >&2
        exit 1
    fi
    "$interpreter" -m venv .venv
fi
.venv/bin/python -m pip install -r requirements.txt
echo '本机页面 http://127.0.0.1:8501 ，结束时按 Ctrl+C。'
exec .venv/bin/python -m streamlit run app.py --server.address 127.0.0.1 --server.headless false
