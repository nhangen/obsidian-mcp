#!/usr/bin/env bash
# TEST-TYPE: regression
set -euo pipefail
export PYTHONDONTWRITEBYTECODE=1

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
tmp="$(mktemp -d)" || exit 1
test -n "$tmp" && test -d "$tmp" || exit 1
trap 'rm -rf "$tmp"' EXIT

fail() { echo "FAIL: $1" >&2; exit 1; }

mkdir -p "$tmp/repo/scripts" "$tmp/repo/packages/client" "$tmp/home" "$tmp/work" "$tmp/bin" "$tmp/package"
cp "$ROOT/scripts/"{release-client,check-released-contract}.sh "$tmp/repo/scripts/"
catalog="$tmp/repo/packages/client/catalog.json"
printf '%s\n' '{"contractVersion":"0.1.9"}' > "$tmp/package/contract.json"
contract_sha=$(shasum -a 256 < "$tmp/package/contract.json" | cut -d ' ' -f1)
tar -czf "$tmp/server.tgz" -C "$tmp" package
asset_sha=$(shasum -a 256 < "$tmp/server.tgz" | cut -d ' ' -f1)
jq -n --arg sha "$contract_sha" --arg asset "$asset_sha" '{
  contract_sha256: $sha, release_tag: "mcp-v9.9.9", source_commit: ("a" * 40), artifact: {sha256: $asset}
}' > "$tmp/server.json"
metadata_sha=$(shasum -a 256 < "$tmp/server.json" | cut -d ' ' -f1)
jq -n --arg contract "$contract_sha" --arg asset "$asset_sha" --arg metadata "$metadata_sha" '{
  contract: {contractVersion: "0.1.9", sha256: $contract},
  release: {
    tag: "mcp-v9.9.9", sourceCommit: ("a" * 40),
    asset: {url: "https://example.invalid/server.tgz", sha256: $asset},
    metadata: {url: "https://example.invalid/server.json", sha256: $metadata}
  }
}' > "$catalog"
cat > "$tmp/bin/curl" <<'SH'
#!/usr/bin/env bash
set -euo pipefail
case "${!#}" in
  https://example.invalid/server.tgz) cat "$RELEASE_FIXTURES/server.tgz" ;;
  https://example.invalid/server.json) cat "$RELEASE_FIXTURES/server.json" ;;
  *) exit 1 ;;
esac
SH
chmod +x "$tmp/bin/curl"
cat > "$tmp/repo/scripts/pack-obsidian-mcp-client.py" <<'PY'
import json, os, sys
from pathlib import Path
import argparse

parser = argparse.ArgumentParser()
parser.add_argument("--output", required=True, type=Path)
checkout_catalog = Path(__file__).resolve().parents[1] / "packages/client/catalog.json"
parser.add_argument("--catalog", type=Path, default=checkout_catalog)
args = parser.parse_args()
if os.environ.get("FAKE_REPIN") == "1":
    catalog = json.loads(checkout_catalog.read_text())
    catalog["release"]["tag"] = "mcp-v0.0.1"
    checkout_catalog.write_text(json.dumps(catalog))
release = json.loads(args.catalog.read_text())["release"]["tag"]
output = args.output
if output.exists():
    sys.exit("output exists but has incorrect directory permissions")
(output / "bin").mkdir(parents=True)
pinned = {} if os.environ.get("FAKE_NO_PIN") == "1" else {"pinnedServer": {"release": release}}
(output / "manifest.json").write_text(json.dumps(pinned))
(output / "bin/obsidian-mcp-client-install").write_text('''
import json, os, sys
from pathlib import Path
assert sys.argv[1::2] == ["--bundle", "--release-sha256"], sys.argv
assert sys.argv[4] == "a" * 64, sys.argv
current = Path(os.environ["HOME"]) / ".local/share/obsidian-mcp-client/current"
current.mkdir(parents=True, exist_ok=True)
release = os.environ.get("FAKE_INSTALLED_RELEASE", "mcp-v9.9.9")
(current / "manifest.json").write_text(json.dumps({"pinnedServer": {"release": release}} if release else {}))
''')
print("unrelated digest " + "b" * 64)
if os.environ.get("FAKE_NO_SHA") != "1":
    print("obsidian-mcp-client: release.json sha256 " + "a" * 64)
    print("unrelated digest " + "c" * 64)
PY

run() {
  env HOME="$tmp/home" TMPDIR="$tmp/work" PATH="$tmp/bin:$PATH" RELEASE_FIXTURES="$tmp" \
    "$@" bash "$tmp/repo/scripts/release-client.sh"
}
no_leftovers() { [ -z "$(ls -A "$tmp/work")" ] || fail "$1 left a temp directory"; }

run FAKE_UNUSED=1 > "$tmp/out" 2>&1 || fail "matching install should succeed: $(cat "$tmp/out")"
no_leftovers "success"

cp "$catalog" "$tmp/verified-catalog.json"
run FAKE_REPIN=1 > "$tmp/out" 2>&1 ||
  fail "packing should keep the verified pin: $(cat "$tmp/out")"
no_leftovers "catalog changed after validation"
mv "$tmp/verified-catalog.json" "$catalog"

for installed in mcp-v0.0.1 ""; do
  if run FAKE_INSTALLED_RELEASE="$installed" > "$tmp/out" 2>&1; then
    fail "installed pinnedServer '$installed' should fail verification"
  fi
  grep -q 'does not match' "$tmp/out" || fail "mismatch reason missing: $(cat "$tmp/out")"
  no_leftovers "mismatch"
done

if run FAKE_NO_PIN=1 FAKE_INSTALLED_RELEASE= > "$tmp/out" 2>&1; then
  fail "a bundle without pinnedServer should fail verification"
fi
grep -q 'does not match' "$tmp/out" || fail "missing-pin reason missing: $(cat "$tmp/out")"
no_leftovers "missing pin"

if run FAKE_NO_SHA=1 > "$tmp/out" 2>&1; then fail "missing sha line should fail"; fi
grep -q 'could not extract release sha256' "$tmp/out" || fail "sha reason missing: $(cat "$tmp/out")"
no_leftovers "missing sha"

reject_before_pack() {
  local diagnostic=$1
  if run > "$tmp/out" 2>&1; then fail "expected release failure: $diagnostic"; fi
  grep -Fq "$diagnostic" "$tmp/out" || fail "missing diagnostic: $(cat "$tmp/out")"
  if grep -q 'Packing client bundle' "$tmp/out"; then fail "validation failure reached the packer"; fi
  no_leftovers "$diagnostic"
}

cp "$catalog" "$tmp/original-catalog.json"
cp "$tmp/server.json" "$tmp/original-metadata.json"
jq '.release.metadata.sha256 = ("f" * 64)' "$tmp/original-catalog.json" > "$catalog"
reject_before_pack 'pinned server metadata digest does not match the catalog'

for field in release_tag source_commit artifact.sha256; do
  jq --arg field "$field" 'setpath($field | split("."); "mismatch")' "$tmp/original-metadata.json" > "$tmp/server.json"
  wrong_identity_sha=$(shasum -a 256 < "$tmp/server.json" | cut -d ' ' -f1)
  jq --arg sha "$wrong_identity_sha" '.release.metadata.sha256 = $sha' "$tmp/original-catalog.json" > "$catalog"
  reject_before_pack "pinned server metadata $field does not match the catalog"
done
mv "$tmp/original-catalog.json" "$catalog"
mv "$tmp/original-metadata.json" "$tmp/server.json"

jq '.release.asset.sha256 = null' "$catalog" > "$tmp/new-catalog.json"
mv "$tmp/new-catalog.json" "$catalog"
if run > "$tmp/out" 2>&1; then fail "invalid asset digest should fail release"; fi
grep -q 'pinned server asset digest does not match the catalog' "$tmp/out" ||
  fail "asset digest reason missing: $(cat "$tmp/out")"
no_leftovers "invalid asset digest"

jq --arg asset "$asset_sha" '
  .release.asset.sha256 = $asset | .contract = {contractVersion: "0.1.10", sha256: ("f" * 64)}
' "$catalog" > "$tmp/new-catalog.json"
mv "$tmp/new-catalog.json" "$catalog"
if run > "$tmp/out" 2>&1; then fail "newer catalog contract should fail release"; fi
grep -q 'catalog contract 0.1.10 does not match released contract 0.1.9' "$tmp/out" ||
  fail "contract mismatch reason missing: $(cat "$tmp/out")"
if grep -q 'Packing client bundle' "$tmp/out"; then fail "contract mismatch reached the packer"; fi
no_leftovers "contract mismatch"

echo "PASS"
