#!/bin/sh
# End-to-end tests in a real Blender window, with its own settings. Build first: scripts/build.py
cd "$(dirname "$0")/.." && exec uv run --no-project --with pytest --with aioquic python -m pytest -x -q -s tests "$@"
