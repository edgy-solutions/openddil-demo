#!/usr/bin/env bash
# Evaluate policy/releasability.rego with the OPA binary, laid out as Topaz
# mounts it. Usage: run-opa.sh <opa-binary> <expected-version>
# Fails if the binary is missing, is not the expected version, if the policy
# does not compile, or if any test fails or none ran.
set -euo pipefail
OPA=${1:?opa binary}
WANT=${2:?expected version}
HERE=$(cd "$(dirname "$0")" && pwd)
POLICY=$(cd "$HERE/.." && pwd)

if [ ! -x "$OPA" ] && ! command -v "$OPA" >/dev/null 2>&1; then
  echo "FAIL: opa binary missing: $OPA" >&2
  exit 1
fi
GOT=$("$OPA" version | sed -n 's/^Version: //p')
if [ "$GOT" != "$WANT" ]; then
  echo "FAIL: opa version '$GOT', want '$WANT'" >&2
  exit 1
fi

for corpus in users.yaml users-promoted.yaml; do
  B=$(mktemp -d)
  cp "$POLICY/.manifest" "$B/.manifest"
  cp "$POLICY/releasability.rego" "$B/releasability.rego"
  mkdir -p "$B/openddil/destinations" "$B/tests"
  cp "$POLICY/$corpus" "$B/openddil/data.yaml"
  cp "$POLICY/destinations.yaml" "$B/openddil/destinations/data.yaml"
  cp "$HERE/releasability_test.rego" "$B/tests/releasability_test.rego"

  echo "== $corpus: compile as a bundle"
  # opa build writes its errors to stdout; let them show.
  "$OPA" build --bundle "$B" -o "$B.tar.gz"

  echo "== $corpus: decision for an unknown subject"
  out=$("$OPA" eval --bundle "$B" --format raw \
    --stdin-input 'json.marshal(object.keys(data.openddil.releasability.decision))' \
    <<< '{"subject": "nobody"}')
  echo "$out"
  case "$out" in *'"holds"'*) ;; *) echo "FAIL: decision has no holds" >&2; exit 1;; esac

  echo "== $corpus: tests"
  # opa test exits non-zero on a failure; read its report either way so the
  # failing names are printed, then fail on either signal.
  rc=0
  "$OPA" test --bundle "$B" --format json > "$B.json" || rc=$?
  python3 - "$B.json" <<'PY'
import json, sys
rows = json.load(open(sys.argv[1]))
failed = [r["name"] for r in rows if r.get("fail") or r.get("error")]
print("passed", len(rows) - len(failed), "failed", len(failed))
if failed or not rows:
    print("FAIL:", failed or "no tests ran", file=sys.stderr)
    sys.exit(1)
PY
  if [ "$rc" -ne 0 ]; then echo "FAIL: opa test exited $rc" >&2; exit 1; fi
  rm -rf "$B" "$B.tar.gz" "$B.json"
done
