#!/usr/bin/env bash
set -euo pipefail
task_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
for task_python in "$task_root/.venv/bin/python" "$task_root/build/management-venv/bin/python"; do
    if [[ -x "$task_python" ]] && "$task_python" -c 'import serial, cryptography' 2>/dev/null; then
        exec "$task_python" "$task_root/tools/flash_app.py" "$@"
    fi
done
echo 'Przygotuj Python: python3 -m venv .venv' >&2
echo '.venv/bin/python -m pip install -r tools/requirements-management.txt' >&2
exit 1
