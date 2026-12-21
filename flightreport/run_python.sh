#!/bin/bash
# Run a flight report process with the project venv when it exists.
set -e
REPO=$(cd "$(dirname "$0")/.." && pwd)
export PATH="$HOME/.local/bin:$PATH"
if [ -f "$REPO/venv/bin/activate" ]; then
    # shellcheck disable=SC1091
    source "$REPO/venv/bin/activate"
fi
exec python3 "$@"
