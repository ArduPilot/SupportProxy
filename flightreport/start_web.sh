#!/bin/bash
# Start the flight report admin UI. Run from the proxy's working
# directory (the one holding keys.tdb and logs/).
set -e
REPO=$(cd "$(dirname "$0")/.." && pwd)
export PYTHONPATH="$REPO"
export PATH="$HOME/.local/bin:$PATH"
if [ -f "$REPO/venv/bin/activate" ]; then
    # shellcheck disable=SC1091
    source "$REPO/venv/bin/activate"
fi
listen=$(python3 -c '
from flightreport import config
c = config.Config()
print("%s:%u" % (c["listen_host"], c["listen_port"]))')
# one worker: the login throttle is kept in memory
exec gunicorn -w 1 -k gthread --threads 8 --timeout 60 -b "$listen" \
    flightreport.web.wsgi:application
