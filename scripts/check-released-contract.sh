#!/usr/bin/env bash
# Usage: check-released-contract.sh [--require-exact] <catalog.json> <release metadata.json> <released contract.json>
#
# The catalog's contract pin must match the pinned server release. A contract
# change lands before the release that ships it, so a pin with a strictly higher
# contractVersion also passes by default, with a notice, until the catalog moves to that release.
set -euo pipefail
require_exact=false
if [ "${1:-}" = "--require-exact" ]; then
  require_exact=true
  shift
fi
[ "$#" -eq 3 ] || { echo "usage: $0 [--require-exact] <catalog.json> <release metadata.json> <released contract.json>" >&2; exit 64; }

pinned_sha=$(jq -er '.contract.sha256' "$1")
pinned_version=$(jq -er '.contract.contractVersion' "$1")
metadata_sha=$(jq -er '.contract_sha256' "$2")
released_version=$(jq -er '.contractVersion' "$3")
released_sha=$(python3 -c 'import hashlib, sys; print(hashlib.sha256(open(sys.argv[1], "rb").read()).hexdigest())' "$3")

[ "$released_sha" = "$metadata_sha" ] || { echo "released contract does not match its release metadata" >&2; exit 1; }
if [ "$require_exact" = true ]; then
  if [ "$pinned_sha" = "$released_sha" ] && [ "$pinned_version" = "$released_version" ]; then
    exit 0
  fi
  echo "catalog contract $pinned_version does not match released contract $released_version; release the server, then update the catalog pin." >&2
  exit 1
fi
[ "$pinned_sha" != "$released_sha" ] || exit 0

python3 - "$pinned_version" "$released_version" <<'PY' || exit 1
import re
import sys

pinned, released = sys.argv[1:]
for version in (pinned, released):
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        sys.exit(f"contractVersion is not X.Y.Z: {version!r}")
if tuple(map(int, pinned.split("."))) <= tuple(map(int, released.split("."))):
    sys.exit(f"catalog contract {pinned} differs from the released contract {released} without a higher contractVersion")
print(f"::notice::Contract {pinned} is newer than released contract {released}; release the server, then update the catalog pin.")
PY
