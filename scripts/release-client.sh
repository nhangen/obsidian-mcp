#!/usr/bin/env bash
set -euo pipefail

# Usage: npm run release:client
# Installs the portable client with its local stdio build and catalog server pin.

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORK_DIR=$(mktemp -d "${TMPDIR:-/tmp}/obsidian-mcp-client.XXXXXX")
trap 'rm -rf "${WORK_DIR}"' EXIT
# The packer refuses a pre-created directory with mktemp's mode, so let it create this one.
OUTPUT_DIR="${WORK_DIR}/bundle"

echo "==> Verifying pinned server contract"
CATALOG="${WORK_DIR}/catalog.json"
cp "${REPO_ROOT}/packages/client/catalog.json" "${CATALOG}"
ASSET_URL=$(jq -er '.release.asset.url' "${CATALOG}")
METADATA_URL=$(jq -er '.release.metadata.url' "${CATALOG}")
curl --fail --silent --show-error --location -- "${ASSET_URL}" > "${WORK_DIR}/server.tgz"
curl --fail --silent --show-error --location -- "${METADATA_URL}" > "${WORK_DIR}/server.json"
python3 - "${CATALOG}" "${WORK_DIR}" <<'PY'
import hashlib
import json
from pathlib import Path
import sys

catalog, work_dir = map(Path, sys.argv[1:])
release = json.loads(catalog.read_text())["release"]
for field, filename in (("asset", "server.tgz"), ("metadata", "server.json")):
    digest = hashlib.sha256((work_dir / filename).read_bytes()).hexdigest()
    if digest != release[field]["sha256"]:
        sys.exit(f"ERROR: pinned server {field} digest does not match the catalog")

metadata = json.loads((work_dir / "server.json").read_bytes())
for field, actual, expected in (
    ("release_tag", metadata["release_tag"], release["tag"]),
    ("source_commit", metadata["source_commit"], release["sourceCommit"]),
    ("artifact.sha256", metadata["artifact"]["sha256"], release["asset"]["sha256"]),
):
    if actual != expected:
        sys.exit(f"ERROR: pinned server metadata {field} does not match the catalog")
PY
tar -xOzf "${WORK_DIR}/server.tgz" package/contract.json > "${WORK_DIR}/contract.json"
bash "${REPO_ROOT}/scripts/check-released-contract.sh" --require-exact \
  "${CATALOG}" "${WORK_DIR}/server.json" "${WORK_DIR}/contract.json"

echo "==> Packing client bundle to ${OUTPUT_DIR}"
PACK_OUTPUT=$(python3 "${REPO_ROOT}/scripts/pack-obsidian-mcp-client.py" --output "${OUTPUT_DIR}" --catalog "${CATALOG}")
echo "${PACK_OUTPUT}"

RELEASE_SHA256=$(echo "${PACK_OUTPUT}" | sed -n 's/^obsidian-mcp-client: release\.json sha256 \([0-9a-f]\{64\}\)$/\1/p')
if [ -z "${RELEASE_SHA256}" ]; then
  echo "ERROR: could not extract release sha256 from pack output" >&2
  exit 1
fi

echo "==> Installing client (release-sha256: ${RELEASE_SHA256})"
python3 "${OUTPUT_DIR}/bin/obsidian-mcp-client-install" \
  --bundle "${OUTPUT_DIR}" \
  --release-sha256 "${RELEASE_SHA256}"

INSTALLED_MANIFEST="$HOME/.local/share/obsidian-mcp-client/current/manifest.json"
echo "==> Verifying installed pinnedServer"
python3 - "${OUTPUT_DIR}/manifest.json" "${INSTALLED_MANIFEST}" <<'PY'
import json
import sys

packed, installed = (json.load(open(path)).get("pinnedServer") for path in sys.argv[1:])
if not packed or packed != installed:
    sys.exit(f"ERROR: installed pinnedServer {installed} does not match packed {packed}")
print(json.dumps(installed, indent=2))
PY

echo "==> Done."
