#!/bin/bash
# Set up a GPU server account to run splat jobs for the flight report
# service. Run as the account that will run the jobs, with agent.py
# beside this script:
#
#   setup_gpu_host.sh 'ssh-ed25519 AAAA... flightreport'
#
# The argument is the service's public key (flightreport/ssh/id_ed25519.pub
# on the proxy server). The key is installed so that it can run the job
# agent and nothing else.
set -euo pipefail

if [ $# -ne 1 ]; then
    echo "usage: $0 'PUBLIC KEY'" >&2
    exit 1
fi
KEY=$1
HERE=$(cd "$(dirname "$0")" && pwd)
REPO=${AP_CAMERAGIMBAL_DIR:-$HOME/AP_CameraGimbal}
SPLAT=$REPO/tools/GaussianSplat
AGENT_DIR=$HOME/flightreport-agent

if [ ! -d "$REPO/.git" ]; then
    git clone https://github.com/ArduPilot/AP_CameraGimbal.git "$REPO"
fi
[ -x "$SPLAT/.venv/bin/python" ] || "$SPLAT/setup_env.sh"
NODE=$(command -v node) || {
    echo "node is required on PATH" >&2
    exit 1
}
if [ ! -f "$SPLAT/viewer/dist/viewer.js" ]; then
    (cd "$SPLAT/viewer" && npm ci && npm run build)
fi
NODE_DIR=$(dirname "$NODE")

# the agent and its settings live outside the job directory
mkdir -p "$AGENT_DIR"
install -m 755 "$HERE/agent.py" "$AGENT_DIR/agent.py"
if [ ! -f "$HOME/flightreport-agent.json" ]; then
    cat > "$HOME/flightreport-agent.json" <<JSON
{
    "splat_dir": "$SPLAT",
    "jobs_dir": "$HOME/flightreport-jobs",
    "slots": [{"gpu": "0"}],
    "path": ["$NODE_DIR"]
}
JSON
    echo "wrote $HOME/flightreport-agent.json: edit slots for the GPUs to use"
fi

mkdir -p "$HOME/.ssh"
chmod 700 "$HOME/.ssh"
LINE="restrict,command=\"/usr/bin/python3 $AGENT_DIR/agent.py\" $KEY"
touch "$HOME/.ssh/authorized_keys"
chmod 600 "$HOME/.ssh/authorized_keys"
grep -qxF "$LINE" "$HOME/.ssh/authorized_keys" || echo "$LINE" >> "$HOME/.ssh/authorized_keys"

SSH_ORIGINAL_COMMAND=health python3 "$AGENT_DIR/agent.py"
