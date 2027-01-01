#!/usr/bin/env bash
# Container test: the gateway image, as built, starts as its non-root user
# (uid 10001) with a read-only root filesystem and no added capabilities, and
# runs a bundle-shaped code tree mounted read-only over the image's own copy.
#
# The image's own user: the image config (USER) names 10001, so an image that
# lost its USER line fails. The runs below still pass --user 10001, which
# mirrors how the chart runs the gateway.
#
# Layout: pep.py reads no path outside its own directory for its code (it
# imports its siblings and gateway/vendor), so the tree is laid out as
# /bundle/gateway and /bundle/policy, the same shape a chart mounts.
#
# Case 1: files 0644, dirs 0755, owned by the user running the test (not
#         10001): the gateway starts, listens, refuses an unauthenticated
#         request with its own 401, and logs no traceback or permission error.
# Case 2: the same tree with files 0600: uid 10001 cannot read pep.py and
#         python exits; this is what a bundle copied with tight modes hits.
#         Skipped when the test itself runs as uid 10001 (the image's user):
#         the files are then owned by that uid, the gateway can read them, and
#         the expectation does not hold. The last line then reads
#         "PASS (case 2 skipped: running as uid 10001)".
#         With GATEWAY_IMAGE_TEST_ALL_CASES=1 (CI sets it) a run that would
#         skip case 2 fails instead, before anything is built.
#
# GATEWAY_IMAGE_UNDER_TEST=<image ref>: test that image and do not build one.
# The caller owns it, so it is not removed on cleanup. An image that does not
# exist is "FAIL - image under test not found" (exit 1), never a skip. CI builds
# the image once and passes it here, so the image tested is the image published.
#
# Starts containers: run it under the test lock. Exit 2 "SKIP: no docker" if
# docker is absent.
set -u

if ! command -v docker >/dev/null 2>&1; then
  echo "SKIP: no docker"
  exit 2
fi
if [ "${GATEWAY_IMAGE_TEST_ALL_CASES:-0}" = 1 ] && [ "$(id -u)" = 10001 ]; then
  echo "FAIL - case 2 cannot run as uid 10001 and GATEWAY_IMAGE_TEST_ALL_CASES=1 asks for every case"
  exit 1
fi

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
# An empty Docker config: no stored registry login is read or used.
DOCKER_CONFIG="$(mktemp -d)"
export DOCKER_CONFIG
WORK="$(mktemp -d)"
chmod 0755 "$WORK"
SUFFIX="$$-$(date +%s)"
UNDER_TEST="${GATEWAY_IMAGE_UNDER_TEST:-}"
if [ -n "$UNDER_TEST" ]; then IMAGE="$UNDER_TEST"; else IMAGE="gateway-nonroot-test:$SUFFIX"; fi
C_OK="gateway-nonroot-ok-$SUFFIX"
C_TIGHT="gateway-nonroot-tight-$SUFFIX"

cleanup() {
  docker rm -f "$C_OK" "$C_TIGHT" >/dev/null 2>&1
  [ -n "$UNDER_TEST" ] || docker rmi -f "$IMAGE" >/dev/null 2>&1
  rm -rf "$WORK" "$DOCKER_CONFIG"
}
trap cleanup EXIT

fail=0
check() { # check <description> <command...>
  local d="$1"; shift
  if "$@"; then echo "ok   - $d"; else echo "FAIL - $d"; fail=1; fi
}

if [ -n "$UNDER_TEST" ]; then
  echo "== image under test (no build)"
  id_under_test="$(docker image inspect --format '{{.Id}}' "$IMAGE" 2>/dev/null)" \
    || { echo "FAIL - image under test not found: $IMAGE"; exit 1; }
  [ -n "$id_under_test" ] || { echo "FAIL - image under test not found: $IMAGE"; exit 1; }
  echo "image under test: $IMAGE id $id_under_test"
else
  echo "== build"
  docker build -q -f "$ROOT/gateway/Dockerfile" -t "$IMAGE" "$ROOT" >/dev/null || { echo "FAIL - build"; exit 1; }
fi

make_tree() { # make_tree <dir> <file mode>
  mkdir -p "$1/bundle"
  cp -r "$ROOT/gateway" "$ROOT/policy" "$1/bundle/"
  find "$1/bundle" -name __pycache__ -prune -exec rm -rf {} +
  find "$1/bundle" -type d -exec chmod 0755 {} +
  find "$1/bundle" -type f -exec chmod "$2" {} +
  chmod 0755 "$1" "$1/bundle"
}

run_gateway() { # run_gateway <name> <tree dir>
  docker run -d --name "$1" --user 10001 --read-only --cap-drop ALL \
    --security-opt no-new-privileges \
    -v "$2/bundle:/bundle:ro" \
    -e OPENDDIL_ELECTRIC_URL=http://electric.invalid:3000 \
    -e OPENDDIL_TOPAZ_URL=http://topaz.invalid:8282 \
    --entrypoint python "$IMAGE" -u /bundle/gateway/pep.py >/dev/null
}

# exec_py <container> <code>: run python inside the container.
exec_py() { docker exec "$1" python -c "$2"; }

img_user="$(docker image inspect -f '{{.Config.User}}' "$IMAGE" 2>/dev/null)"
check "the image's own user is 10001 ($img_user)" \
  bash -c '[ "$1" = 10001 ] || [ "$1" = 10001:10001 ]' _ "$img_user"

echo "== case 1: files 0644"
make_tree "$WORK/ok" 0644
run_gateway "$C_OK" "$WORK/ok" || { echo "FAIL - docker run"; exit 1; }

up=0
for _ in $(seq 1 60); do
  if exec_py "$C_OK" "import urllib.request as u; u.urlopen('http://127.0.0.1:8080/healthz', timeout=2)" >/dev/null 2>&1; then
    up=1; break
  fi
  [ "$(docker inspect -f '{{.State.Running}}' "$C_OK")" = "true" ] || break
  sleep 0.5
done
check "listening on 8080 (/healthz answers)" test "$up" = 1

uid_line="$(docker exec "$C_OK" sh -c 'grep ^Uid: /proc/1/status')"
check "pid 1 runs as uid 10001 ($uid_line)" test "$(echo "$uid_line" | awk '{print $2 "," $3}')" = "10001,10001"
check "the mounted pep.py is the one running" \
  test "$(docker exec "$C_OK" sh -c 'tr "\0" " " </proc/1/cmdline')" = "python -u /bundle/gateway/pep.py "
check "root filesystem is read-only" \
  test "$(docker inspect -f '{{.HostConfig.ReadonlyRootfs}}' "$C_OK")" = "true"
check "no capabilities added (all dropped)" \
  test "$(docker inspect -f '{{.HostConfig.CapAdd}} {{.HostConfig.CapDrop}}' "$C_OK")" = "[] [ALL]"

# No subject header, header mode: the gateway's own refusal.
resp="$(exec_py "$C_OK" "
import urllib.request as u, urllib.error as e
try:
    r = u.urlopen('http://127.0.0.1:8080/reports/mine', timeout=5); print(r.status, r.read().decode())
except e.HTTPError as x:
    import json; b = json.loads(x.read().decode())
    print(x.code, b.get('error'), '/', b.get('cause'))
" 2>&1)"
# (the body also carries a per-request reference, so error and cause are compared)
check "unauthenticated request: 401, TOPAZ AUTHZ DENIED / no authenticated subject (got: $resp)" \
  test "$resp" = "401 TOPAZ AUTHZ DENIED / no authenticated subject"

logs="$(docker logs "$C_OK" 2>&1)"
check "log has no traceback" bash -c '! grep -q "Traceback" <<<"$1"' _ "$logs"
check "log has no permission error" bash -c '! grep -qi "permission" <<<"$1"' _ "$logs"
docker rm -f "$C_OK" >/dev/null 2>&1

case2_skipped=0
if [ "$(id -u)" = 10001 ]; then
  case2_skipped=1
  echo "== case 2 skipped: running as uid 10001, so the 0600 files are readable by the gateway"
else
  echo "== case 2: files 0600 (a bundle copied with tight modes)"
  make_tree "$WORK/tight" 0600
  run_gateway "$C_TIGHT" "$WORK/tight" || { echo "FAIL - docker run"; exit 1; }
  code="$(docker wait "$C_TIGHT")"
  tlogs="$(docker logs "$C_TIGHT" 2>&1)"
  echo "observed: exit code $code; log: $(echo "$tlogs" | tail -n 2)"
  check "gateway cannot start: exits non-zero" test "$code" != "0"
  check "log says permission denied on pep.py" bash -c 'grep -q "Permission denied" <<<"$1"' _ "$tlogs"
fi

if [ "$fail" = 0 ]; then
  if [ "$case2_skipped" = 1 ]; then echo "PASS (case 2 skipped: running as uid 10001)"; else echo "PASS"; fi
else echo "FAILED"; fi
exit "$fail"
