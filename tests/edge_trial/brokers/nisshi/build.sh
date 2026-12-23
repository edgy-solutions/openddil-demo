#!/usr/bin/env bash
# Builds Nisshi 0.9.0 from source into the local image yardstick/nisshi:0.9.0-19770b5.
# NEVER PUSHES: this script runs no `docker push` and no `docker login`, and the image is tagged for local use only.
# Usage: build.sh [WORKDIR]   WORKDIR must not exist yet (default: a new mktemp directory).
set -euo pipefail
TAG=v0.9.0
WANT_SHA=19770b5281865571a7dca376a8cc78156a4c8879
LICENSE_SHA_PREFIX=cfc7749b96f63bd3
IMAGE=yardstick/nisshi:0.9.0-19770b5
HERE="$(cd "$(dirname "$0")" && pwd)"

WORK="${1:-$(mktemp -d)/nisshi-src}"
[ ! -e "$WORK" ] || { echo "$WORK exists; give a fresh path" >&2; exit 2; }
git clone --quiet --depth 1 --branch "$TAG" https://github.com/nisshi-io/nisshi "$WORK"
GOT="$(git -C "$WORK" rev-parse HEAD)"
if [ "$GOT" != "$WANT_SHA" ]; then
  echo "tag $TAG is at $GOT, not $WANT_SHA; stopping" >&2
  exit 1
fi
LIC="$(sha256sum "$WORK/LICENSE" | cut -c1-16)"
if [ "$LIC" != "$LICENSE_SHA_PREFIX" ]; then
  echo "LICENSE sha256 starts $LIC, not $LICENSE_SHA_PREFIX; stopping" >&2
  exit 1
fi
docker build -f "$HERE/Dockerfile" -t "$IMAGE" "$WORK"
# The SBOM is written beside the image: copied out of it, not out of the clone.
cid="$(docker create "$IMAGE")"
docker cp "$cid:/usr/share/nisshi/nisshi-0.9.0.cdx.json" "$HERE/nisshi-0.9.0.cdx.json"
docker rm "$cid" >/dev/null
echo "built $IMAGE at $GOT; SBOM at $HERE/nisshi-0.9.0.cdx.json"
