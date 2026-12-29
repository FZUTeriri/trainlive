#!/usr/bin/env bash
set -euo pipefail
unset PYTHONPATH PYTHONHOME
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
exec "${PYTHON:-python3}" ./install.py "$@"
