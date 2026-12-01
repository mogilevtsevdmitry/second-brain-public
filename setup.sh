#!/bin/sh
set -eu

if ! command -v uv >/dev/null 2>&1; then
    printf '%s\n' 'Установите uv по инструкции https://docs.astral.sh/uv/getting-started/installation/ и повторите ./setup.sh.' >&2
    exit 1
fi

root=$(CDPATH='' cd "$(dirname "$0")" && pwd)
cd "$root"
exec uv run --isolated --python 3.12 --frozen --no-dev python scripts/onboard.py "$@"
