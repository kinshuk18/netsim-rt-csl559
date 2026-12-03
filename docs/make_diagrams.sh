#!/usr/bin/env bash
set -e

dot -Tpng -Gdpi=150 docs/architecture.dot -o docs/architecture.png
dot -Tpng -Gdpi=150 docs/methodology.dot -o docs/methodology.png
cp docs/architecture.png server/static/images/
cp docs/methodology.png server/static/images/
cp docs/architecture.png report/figures/
cp docs/methodology.png report/figures/
echo "Diagrams generated successfully."
