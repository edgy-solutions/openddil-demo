#!/usr/bin/env bash
# Runs the edge trial harness (draft).
#   scripts/edge-trial.sh [run arguments]                    start the pinned broker, run, tear down
#   scripts/edge-trial.sh --bootstrap H:P [run arguments]    use an existing broker, no compose
# PYTHON picks the interpreter. This script does not take the test lock; the caller wraps it.
set -uo pipefail
cd "$(dirname "$0")/.."

PY="${PYTHON:-python3}"
BOOTSTRAP=""
OWN_BROKER=0
if [ "${1:-}" = "--bootstrap" ]; then
  BOOTSTRAP="${2:?--bootstrap needs HOST:PORT}"
  shift 2
fi

COMPOSE=(docker compose -f tests/broker_conformance/compose.yml -p openddil-edge-trial)
cleanup() {
  if [ "$OWN_BROKER" = 1 ]; then
    "${COMPOSE[@]}" down -v --remove-orphans >/dev/null 2>&1
  fi
}
trap cleanup EXIT
trap 'exit 130' INT TERM

if [ -z "$BOOTSTRAP" ]; then
  OWN_BROKER=1
  "${COMPOSE[@]}" up -d --wait || exit 1
  BOOTSTRAP="127.0.0.1:29092"
fi

"$PY" tests/edge_trial/edge_trial.py run --bootstrap "$BOOTSTRAP" "$@"
exit $?
