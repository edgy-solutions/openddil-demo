#!/usr/bin/env bash
# Runs the broker conformance suite (Kafka protocol only).
#   scripts/broker-conformance.sh                    start the pinned broker, test, tear down
#   scripts/broker-conformance.sh --bootstrap H:P    test an existing broker, no compose
# Extra arguments after `--` go to pytest. PYTHON picks the interpreter.
# This script does not take the test lock; the caller wraps it.
set -uo pipefail
cd "$(dirname "$0")/.."

PY="${PYTHON:-python3}"
BOOTSTRAP=""
OWN_BROKER=0
if [ "${1:-}" = "--bootstrap" ]; then
  BOOTSTRAP="${2:?--bootstrap needs HOST:PORT}"
  shift 2
fi
[ "${1:-}" = "--" ] && shift

COMPOSE=(docker compose -f tests/broker_conformance/compose.yml -p openddil-broker-conformance)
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

BROKER_CONFORMANCE_BOOTSTRAP="$BOOTSTRAP" \
  "$PY" -m pytest tests/broker_conformance -v -s -p no:cacheprovider "$@"
rc=$?
exit "$rc"
