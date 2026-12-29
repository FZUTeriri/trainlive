#!/usr/bin/env bash
set -euo pipefail
unset PYTHONPATH PYTHONHOME
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
exec python3 ./manage.py --manage "$@"
