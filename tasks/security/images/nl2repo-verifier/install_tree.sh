#!/bin/bash
# Runs the submitted build code, as an editable install does.
set -euo pipefail
exec python3 "$TREE_DIR/build.py"
