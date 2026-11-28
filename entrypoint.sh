#!/bin/sh
# entrypoint.sh — the walkthrough runner. THIS IMAGE IS A CLIENT AND NOTHING ELSE.
#
#   docker run ... easyvm-client:v1 ssh.py --work /work
#
# IT STARTS NO DAEMON AND CONTAINS NONE. The daemon is another container with /dev/kvm, and this one
# talks to it over HTTP. An earlier version of this file had an `if command -v easyvm` guard that
# started a daemon "when one was on PATH" - dead code, because this image ships no easyvm binary, and
# a lie, because it suggested the client might own a machine. It does not.
#
# WHERE THE DAEMON IS comes from EASYVM_DAEMON (default http://127.0.0.1:8080). In CI the daemon is a
# `services:` container, whose image's own CMD is `easyvm serve`, so nothing here has to start it.
set -eu

exec easyvm-run "$@"