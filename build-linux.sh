#!/usr/bin/env bash
set -euo pipefail
cd -- "$(dirname -- "$0")"
python3 -m venv .build-venv
PYTHON=.build-venv/bin/python
"$PYTHON" -m pip install -r requirements.txt pyinstaller
"$PYTHON" prepare_licenses.py "$@"
"$PYTHON" -m PyInstaller --noconfirm --clean --onefile --windowed --copy-metadata pyte --copy-metadata wcwidth --name terminal-log-replayer putty_replay.py
printf '\nReady: dist/terminal-log-replayer\n'
