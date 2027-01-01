#!/usr/bin/env bash
# test_image_nonroot.sh skips its second case when it runs as uid 10001. With
# GATEWAY_IMAGE_TEST_ALL_CASES=1 that skip must be a failure, reported before
# docker is called at all. This test stands in for uid 10001 with a stub `id`
# and counts docker calls with a stub `docker`: no container, no port.
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
T="$(mktemp -d)"; trap 'rm -rf "$T"' EXIT
mkdir "$T/bin"
cat > "$T/bin/id" <<'STUB'
#!/usr/bin/env bash
if [ "${1:-}" = "-u" ]; then echo 10001; else exec /usr/bin/id "$@"; fi
STUB
cat > "$T/bin/docker" <<STUB
#!/usr/bin/env bash
echo "\$*" >> "$T/docker.calls"
exit 1
STUB
chmod +x "$T/bin/id" "$T/bin/docker"
: > "$T/docker.calls"
fail=0
check() { if "${@:2}"; then echo "PASS - $1"; else echo "FAIL - $1"; fail=1; fi; }

out="$(PATH="$T/bin:$PATH" GATEWAY_IMAGE_TEST_ALL_CASES=1 bash "$HERE/test_image_nonroot.sh" 2>&1)"; rc=$?
check "every case asked for, uid 10001: exit 1" test "$rc" = 1
check "the message names case 2 and the uid" bash -c 'grep -q "FAIL - case 2 cannot run as uid 10001" <<<"$1"' _ "$out"
check "docker was not called" test ! -s "$T/docker.calls"

# Without the setting the old behaviour stays: the run goes on to docker (the
# stub refuses the build, so it stops there and not at the new check).
: > "$T/docker.calls"
out="$(PATH="$T/bin:$PATH" bash "$HERE/test_image_nonroot.sh" 2>&1)"; rc=$?
check "setting absent: the run reaches docker" test -s "$T/docker.calls"
check "setting absent: no all-cases message" bash -c '! grep -q "asks for every case" <<<"$1"' _ "$out"

# GATEWAY_IMAGE_UNDER_TEST: no build; a missing image is exit 1, not a skip.
# SCRIPT_UNDER_TEST lets a control run point at another copy of the script.
S="${SCRIPT_UNDER_TEST:-$HERE/test_image_nonroot.sh}"
: > "$T/docker.calls"
out="$(PATH="$T/bin:$PATH" GATEWAY_IMAGE_UNDER_TEST=example/none:1 bash "$S" 2>&1)"; rc=$?
check "image under test set: docker build is not called" bash -c '! grep -q "^build" "$1"' _ "$T/docker.calls"
check "image under test missing: exit 1, not 2" test "$rc" = 1
check "image under test missing: message" bash -c 'grep -q "FAIL - image under test not found" <<<"$1"' _ "$out"

[ "$fail" = 0 ] && echo "ALL PASS" || echo "FAILED"
exit "$fail"
