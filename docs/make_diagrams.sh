#!/usr/bin/env bash
# Regenerate architecture/methodology diagrams and copy them to the report and UI.
set -e
cd "$(dirname "${BASH_SOURCE[0]}")/.."
if command -v dot >/dev/null 2>&1; then
  dot -Tpng -Gdpi=150 docs/architecture.dot -o docs/architecture.png
  dot -Tpng -Gdpi=150 docs/methodology.dot -o docs/methodology.png
else
  PY=.venv/bin/python; [ -x "$PY" ] || PY=.venv/Scripts/python.exe; [ -x "$PY" ] || PY=python3
  "$PY" docs/render_diagrams.py
fi
cp docs/architecture.png server/static/images/
cp docs/methodology.png server/static/images/
cp docs/architecture.png report/figures/
cp docs/methodology.png report/figures/
echo "Diagrams generated successfully."
