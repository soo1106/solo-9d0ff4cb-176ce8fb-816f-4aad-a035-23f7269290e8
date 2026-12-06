#!/bin/sh
set -eu
PYTHON_BIN="${PYTHON_BIN:-python}"
if ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
    PYTHON_BIN=python3
fi
"$PYTHON_BIN" scripts/seed_active.py
exec "$PYTHON_BIN" -m addressbook.web
