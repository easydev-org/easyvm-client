#!/bin/sh
# entrypoint.sh — what the walkthrough container runs.
#
#   docker run ... easyvm-client:v1 ssh.py --work /work
#
# THE DAEMON IS STARTED THE SAME WAY THE CI STARTS IT TODAY: as a background process in the same
# container, so `127.0.0.1:8080` is the daemon with no service discovery, no pod network and no
# second container to configure. A `services:` container was measured and rejected for this: it
# cannot be given /dev/kvm, and it cannot be given a command (`options:` is docker flags, so
# `-c` was read as `--cpu-shares`).
set -eu

# THE DAEMON BINARY COMES FROM THE IMAGE THE CI ALREADY USES, mounted or baked. When the caller
# starts the daemon itself (the CI does) EASYVM_SKIP_DAEMON makes this a plain runner.
if [ -z "${EASYVM_SKIP_DAEMON:-}" ] && command -v easyvm >/dev/null 2>&1; then
    echo "starting the daemon on :8080 with work=${EASYVM_WORK:-/work}"
    easyvm serve --work "${EASYVM_WORK:-/work}" --http :8080 &
    daemon=$!
    trap 'kill $daemon 2>/dev/null || true' EXIT
fi

exec easyvm-run "$@"
