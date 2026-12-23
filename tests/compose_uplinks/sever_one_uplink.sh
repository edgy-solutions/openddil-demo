#!/usr/bin/env bash
# Severing one edge uplink leaves the other two flowing. See README.md.
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
PROJECT="uplinks-sever-$$-$(date +%s)"
WAIT="${WAIT:-60}"            # seconds, for every "arrives" and "does not arrive" check
TMP="$(mktemp -d)"
RUN="$(date +%s)"
FAILS=0

cat > "$TMP/override.yml" <<'YML'
services:
  redpanda-edge-01:
    image: docker.redpanda.com/redpandadata/redpanda:latest
    ports: !reset []
  redpanda-edge-02:
    image: docker.redpanda.com/redpandadata/redpanda:latest
    ports: !reset []
  redpanda-edge-03:
    image: docker.redpanda.com/redpandadata/redpanda:latest
    ports: !reset []
  redpanda-hq:
    image: docker.redpanda.com/redpandadata/redpanda:latest
    ports: !reset []
  redpanda-init:
    image: docker.redpanda.com/redpandadata/redpanda:latest
  toxiproxy:
    image: ghcr.io/shopify/toxiproxy:2.12.0
    ports: !override
      - "127.0.0.1::8475"
  edge-hq-bridge-01:
    image: docker.redpanda.com/redpandadata/connect:4.91.0
    container_name: !reset null
  edge-hq-bridge-02:
    image: docker.redpanda.com/redpandadata/connect:4.91.0
    container_name: !reset null
  edge-hq-bridge-03:
    image: docker.redpanda.com/redpandadata/connect:4.91.0
    container_name: !reset null
YML

dc() { docker compose -p "$PROJECT" --project-directory "$REPO" \
         -f "$REPO/docker-compose.yml" -f "$TMP/override.yml" "$@"; }

cleanup() {
  dc down -v --remove-orphans >/dev/null 2>&1 || true
  rm -rf "$TMP"
}
trap cleanup EXIT

pass() { echo "PASS: $1"; }
fail() { echo "FAIL: $1"; FAILS=$((FAILS + 1)); }

# Poll until $1 (a command) succeeds, for at most $WAIT seconds.
wait_for() {
  local end=$((SECONDS + WAIT))
  while (( SECONDS < end )); do
    if "$@" >/dev/null 2>&1; then return 0; fi
    sleep 2
  done
  return 1
}

produce() {  # produce <edge 1-3> <marker>
  printf '%s\n' "$2" | dc exec -T "redpanda-edge-0$1" rpk topic produce tactical-events >/dev/null
}
hq_count() { # hq_count <marker>: how many copies of the record HQ holds
  dc exec -T redpanda-hq rpk topic consume tactical-events -o :end -f '%v\n' 2>/dev/null | grep -cx "$1" || true
}
hq_has() {   # hq_has <marker>
  [[ "$(hq_count "$1")" -ge 1 ]]
}
api() {      # api <path> [json body]
  if [[ $# -gt 1 ]]; then
    curl -fsS -X POST -d "$2" "http://127.0.0.1:$API_PORT$1"
  else
    curl -fsS "http://127.0.0.1:$API_PORT$1"
  fi
}

# What to look at when the baseline fails: where the records stopped.
diag() {
  for n in 1 2 3; do
    echo "--- edge-0$n tactical-events"
    dc exec -T "redpanda-edge-0$n" rpk topic describe tactical-events -p 2>&1 | tail -n 3 || true
    echo "--- bridge-0$n log"
    dc logs --no-log-prefix --tail 8 "edge-hq-bridge-0$n" 2>&1 | cut -c1-300 || true
  done
  echo "--- HQ tactical-events"
  dc exec -T redpanda-hq rpk topic describe tactical-events -p 2>&1 | tail -n 10 || true
}

echo "project $PROJECT"
dc up -d --pull never --wait \
  redpanda-hq redpanda-edge-01 redpanda-edge-02 redpanda-edge-03 toxiproxy \
  edge-hq-bridge-01 edge-hq-bridge-02 edge-hq-bridge-03 >/dev/null

API_PORT="$(dc port toxiproxy 8475 | awk -F: '{print $NF}')"
wait_for api /proxies || { echo "FAIL: toxiproxy admin did not answer"; exit 1; }

# Step 1: one marked record per edge, all three reach HQ.
for n in 1 2 3; do
  wait_for dc exec -T "redpanda-edge-0$n" rpk cluster health || { echo "FAIL: edge-0$n broker not ready"; exit 1; }
done
wait_for dc exec -T redpanda-hq rpk cluster health || { echo "FAIL: HQ broker not ready"; exit 1; }
for n in 1 2 3; do produce "$n" "first-$RUN-edge-0$n"; done
ALL=1
for n in 1 2 3; do
  wait_for hq_has "first-$RUN-edge-0$n" || ALL=0
done
if (( ALL )); then pass "baseline: HQ has the first record from all three edges"
else fail "baseline: HQ is missing a first record"; diag; echo "baseline failed; stopping"; exit 1; fi

# Step 2: sever edge-02's uplink.
api /proxies/uplink-edge-02 '{"enabled":false}' >/dev/null
echo "uplink-edge-02 disabled"

# Step 3: a second record on each edge.
for n in 1 2 3; do produce "$n" "second-$RUN-edge-0$n"; done

# Step 4: the other two arrive; edge-02's does not.
for n in 1 3; do
  if wait_for hq_has "second-$RUN-edge-0$n"; then pass "edge-0$n second record reached HQ with edge-02 severed"
  else fail "edge-0$n second record did not reach HQ with edge-02 severed"; fi
done
# Waits the full $WAIT: the record must stay absent, not merely be late.
if wait_for hq_has "second-$RUN-edge-02"; then fail "edge-02 second record reached HQ through a severed uplink"
else pass "edge-02 second record has not reached HQ after ${WAIT}s"; fi

# Step 5: restore. Reported, not asserted. In this output `max_retries: 0` means
# no limit on retries, not "do not retry": a write that fails is retried, and a
# batch that gives up is handed back to the input and sent again. So the record
# is expected to be held and delivered after the restore, and may be delivered
# more than once. The copy count is printed.
api /proxies/uplink-edge-02 '{"enabled":true}' >/dev/null
echo "uplink-edge-02 re-enabled"
if wait_for hq_has "second-$RUN-edge-02"; then
  echo "PASS: edge-02 second record arrived after the uplink was restored (copies at HQ: $(hq_count "second-$RUN-edge-02"))"
else
  echo "INFO: edge-02 second record did not arrive within ${WAIT}s of the restore (not delivered yet; the bridge log follows)"
  dc logs --no-log-prefix --tail 15 edge-hq-bridge-02 2>&1 | sed 's/^/  bridge-02: /' || true
fi

(( FAILS == 0 )) || { echo "$FAILS assertion(s) failed"; exit 1; }
echo "all assertions passed"
