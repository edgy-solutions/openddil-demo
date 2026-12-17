#!/usr/bin/env bash
# Golden-file (characterisation) runner for dynamic-mappings/sim-dis-mapping.yaml.
#
#   ./run.sh                       verify every case against its golden (Connect 4.91.0)
#   ./run.sh --bless               regenerate goldens (Connect only; REVIEW the diff)
#   ./run.sh --case NAME           run one case
#   ./run.sh --bin PATH [--flavour connect|bento]
#                                  use a local binary instead of the pinned download
#   env: GOLDEN_BIN, GOLDEN_FLAVOUR do the same as the flags.
#
# Layout: cases/<name>/{input.json, expected.json, README} plus optional
#   meta.json   string->string map set as message metadata before the mapping
#   mask-now    dotted paths (under "doc") that this input makes now()-valued
#   ontology/   files here replace the frozen ones for this case only (used to
#               exercise a releasability default the frozen file leaves unset)
#   drops       the case expects NO output message (golden is {"dropped": true})
# Modelled on the example bundle's tests/bloblang/run.sh. Differences, each
# explained where it happens: output metadata is captured, the nondeterministic
# fields are masked, /ontology is frozen, and the binary can be Connect or Bento.
set -uo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"
MAPPING_SRC="$REPO/dynamic-mappings/sim-dis-mapping.yaml"
FIXTURES="$HERE/ontology"
TOOL="$HERE/golden_tool.py"
BIN_DIR="$HERE/.bin"
VERSION="${CONNECT_VERSION:-4.91.0}"   # pinned; matches the chart's connect image

BIN="${GOLDEN_BIN:-}"
FLAVOUR="${GOLDEN_FLAVOUR:-}"
BLESS=0
ONLY=""
while [ $# -gt 0 ]; do
  case "$1" in
    --bless)   BLESS=1 ;;
    --bin)     BIN="${2:?--bin needs a path}"; shift ;;
    --flavour) FLAVOUR="${2:?--flavour needs connect|bento}"; shift ;;
    --case)    ONLY="${2:?--case needs a name}"; shift ;;
    *) echo "unknown flag: $1" >&2; exit 2 ;;
  esac
  shift
done
if [ -z "$FLAVOUR" ]; then
  case "$(basename "${BIN:-redpanda-connect}")" in *bento*) FLAVOUR=bento ;; *) FLAVOUR=connect ;; esac
fi
case "$FLAVOUR" in connect|bento) ;; *) echo "flavour must be connect or bento" >&2; exit 2 ;; esac
if [ "$BLESS" -eq 1 ] && [ "$FLAVOUR" != connect ]; then
  echo "goldens are blessed with Connect only; Bento is checked against them" >&2; exit 2
fi

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

# The tarball is downloaded to a file, checked against a pinned sha256, and only
# then extracted. Any other version, os or arch fails closed: there is no hash
# to check it against. Hashes are those of the v4.91.0 release assets (the
# release's per-asset .sha256 files and the GitHub API digests agree).
fetch_binary() {
  local dest="$BIN_DIR/redpanda-connect"
  if [ -x "$dest" ]; then BIN="$dest"; return 0; fi
  local os arch want url tgz
  os="$(uname -s | tr '[:upper:]' '[:lower:]')"
  case "$(uname -m)" in
    x86_64|amd64) arch=amd64 ;;
    aarch64|arm64) arch=arm64 ;;
    *) echo "unsupported arch: $(uname -m)" >&2; return 1 ;;
  esac
  [ "$VERSION" = "4.91.0" ] || { echo "no pinned sha256 for version $VERSION" >&2; return 1; }
  case "${os}_${arch}" in
    linux_amd64)  want=fafd3262fe52848cf7da415ddc891f7abb1ad73f6c929ea28696efaf7c0da2cf ;;
    linux_arm64)  want=6fc2e2e1b78f4a09629cd33564e5179ccfacc3584b98cfe1f524e328d900dafb ;;
    darwin_amd64) want=9f75b77e85fdf58d3f0fb22aaf3771f83921d2f7c414d5c15d56af29dc46b82e ;;
    darwin_arm64) want=fbde99b7252893fb15067f5a755653beec19c9f31b9b893c76c60f17b8ea92ee ;;
    *) echo "no pinned sha256 for ${os}/${arch}" >&2; return 1 ;;
  esac
  mkdir -p "$BIN_DIR"
  tgz="$WORK/redpanda-connect.tar.gz"
  url="https://github.com/redpanda-data/connect/releases/download/v${VERSION}/redpanda-connect_${VERSION}_${os}_${arch}.tar.gz"
  echo "fetching redpanda-connect ${VERSION} (${os}/${arch})"
  curl -fsSL -o "$tgz" "$url" || { echo "fetch failed: $url" >&2; return 1; }
  echo "$want  $tgz" | sha256sum -c - >/dev/null 2>&1 || \
    echo "$want  $tgz" | shasum -a 256 -c - >/dev/null 2>&1 || {
      echo "sha256 mismatch for $url (want $want); refusing to extract" >&2; return 1; }
  tar -xzf "$tgz" -C "$BIN_DIR" redpanda-connect || return 1
  chmod +x "$dest"; BIN="$dest"
}

if [ -z "$BIN" ]; then
  [ "$FLAVOUR" = connect ] || { echo "--flavour bento needs --bin PATH" >&2; exit 2; }
  fetch_binary || exit 1
fi
[ -x "$BIN" ] || { echo "not executable: $BIN" >&2; exit 1; }
echo "binary:  $BIN ($FLAVOUR) $("$BIN" --version 2>&1 | head -1)"

# ---------------------------------------------------------------------------
# /ontology is frozen
# ---------------------------------------------------------------------------
# The mapping reads /ontology/releasability.yaml and
# /ontology/dis_entity_types.yaml by ABSOLUTE path, the way the container
# mounts them. These goldens test the MAPPING, not the shipped ontology, so
# they read copies frozen in tests/bloblang-golden/ontology/ (sources and
# hashes in README.md): editing the real ontology must not move a golden. A
# temp copy of the mapping gets `/ontology/` rewritten to a fixture dir; the
# mapping file itself is never changed. A case with its own ontology/ dir gets
# the frozen files overlaid by its own, in a per-case temp dir. The count check
# stops the rewrite silently matching nothing.
make_mapping() {   # $1 = case dir, $2 = output file
  local fx="$FIXTURES"
  if [ -d "$1/ontology" ]; then
    fx="$WORK/ont-$(basename "$1")"
    mkdir -p "$fx"; cp "$FIXTURES"/*.yaml "$fx/"; cp "$1/ontology"/*.yaml "$fx/"
  fi
  python3 - "$MAPPING_SRC" "$2" "$fx/" <<'PY' || return 1
import sys
src, dst, fx = sys.argv[1:4]
t = open(src).read()
n = t.count("/ontology/")
if n < 2:
    sys.exit("expected at least 2 /ontology/ paths in the mapping, found %d" % n)
open(dst, "w").write(t.replace("/ontology/", fx))
PY
}

# CLI differs between the two. Connect: `run -r MAPPING HARNESS`. Bento: -r is
# a GLOBAL flag, so it goes before the config flag: `bento -r MAPPING -c HARNESS`.
# Checked against Bento 1.23.0: `bento -r MAPPING run HARNESS` silently drops
# the resources (the harness then fails with "processor resource ... was not
# found"), while `bento run -r MAPPING HARNESS` also works. (Bento's `test` has
# no --verbose; this runner does not use `test` on either.) Only stdout carries
# the message; lifecycle and error logs go to stderr and are dropped.
run_case() {
  if [ "$FLAVOUR" = bento ]; then
    "$BIN" -r "$MAPPING" -c "$HERE/harness.yaml" 2>/dev/null
  else
    "$BIN" run -r "$MAPPING" "$HERE/harness.yaml" 2>/dev/null
  fi
}

pass=0; fail=0; blessed=0
for dir in "$HERE"/cases/*/; do
  [ -d "$dir" ] || continue
  dir="${dir%/}"
  name="$(basename "$dir")"
  [ -z "$ONLY" ] || [ "$ONLY" = "$name" ] || continue
  [ -f "$dir/input.json" ] || { echo "  SKIP $name (no input.json)"; continue; }
  golden="$dir/expected.json"

  MAPPING="$WORK/mapping-$name.yaml"
  make_mapping "$dir" "$MAPPING" || { echo "  FAIL $name — cannot prepare mapping"; fail=$((fail+1)); continue; }
  python3 "$TOOL" envelope "$dir" > "$WORK/in.json" || { echo "  FAIL $name — bad input/meta"; fail=$((fail+1)); continue; }
  run_case < "$WORK/in.json" | head -1 > "$WORK/out.json"

  if [ ! -s "$WORK/out.json" ]; then
    if [ -f "$dir/drops" ]; then
      norm_actual='{
  "dropped": true
}'
    else
      echo "  FAIL $name — no output message (add a 'drops' file if that is intended)"
      fail=$((fail+1)); continue
    fi
  else
    norm_actual="$(python3 "$TOOL" normalise "$dir" < "$WORK/out.json" 2> "$WORK/err.txt")" || {
      echo "  FAIL $name — $(head -3 "$WORK/err.txt")"; fail=$((fail+1)); continue; }
  fi

  if [ "$BLESS" -eq 1 ]; then
    printf '%s\n' "$norm_actual" > "$golden"
    echo "  BLESS $name"; blessed=$((blessed+1)); continue
  fi
  if [ ! -f "$golden" ]; then
    echo "  FAIL $name — no expected.json (run --bless, then REVIEW it)"
    fail=$((fail+1)); continue
  fi
  norm_golden="$(python3 -c 'import json,sys; print(json.dumps(json.load(open(sys.argv[1])), sort_keys=True, indent=2))' "$golden")"
  if [ "$norm_actual" = "$norm_golden" ]; then
    echo "  ok   $name"; pass=$((pass+1))
  else
    echo "  FAIL $name"
    diff <(printf '%s\n' "$norm_golden") <(printf '%s\n' "$norm_actual") \
      | sed 's/^/        /' | head -20
    fail=$((fail+1))
  fi
done

echo
if [ "$BLESS" -eq 1 ]; then
  echo "blessed $blessed case(s) — REVIEW the diff before committing."
  exit 0
fi
echo "goldens ($FLAVOUR): $pass passed, $fail failed"
[ "$fail" -eq 0 ] && [ "$pass" -gt 0 ]
