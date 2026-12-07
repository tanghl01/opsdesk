#!/bin/sh
set -eu

CDPATH='' cd -- "$(dirname -- "$0")"
export PYTHONUTF8=1

if [ ! -f requirements.lock.txt ]; then
    printf '%s\n' '请解压与当前平台匹配的 OpsDesk 发布包后运行本脚本。' >&2
    exit 1
fi

"${OPSDESK_PYTHON:-python3}" triage/release_bootstrap.py
if [ "$#" -eq 0 ]; then
    set -- serve --port 9417
elif [ "$1" = setup ] && [ "$#" -eq 1 ]; then
    exit 0
fi
exec .venv/bin/python -m triage "$@"
