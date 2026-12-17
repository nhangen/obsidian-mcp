#!/bin/bash
# TEST-TYPE: regression

set -euo pipefail
export PYTHONDONTWRITEBYTECODE=1

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PACK="$ROOT/scripts/pack-obsidian-mcp-client.py"

fail() { printf 'FAIL: %s\n' "$*" >&2; exit 1; }

tmp="$(mktemp -d)" || fail "mktemp -d failed"
trap 'rm -rf "$tmp"' EXIT

bundle="$tmp/packed-client"
python3 "$PACK" --output "$bundle"
python3 "$PACK" --output "$bundle"

python3 - "$PACK" "$ROOT/src/stdio.mjs" "$ROOT/dist/stdio.mjs" <<'PY'
import importlib.util
import pathlib
import sys

spec = importlib.util.spec_from_file_location("pack", sys.argv[1])
pack = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pack)
try:
    pack.bundled_server_bytes(pathlib.Path(sys.argv[2]))
except ValueError as error:
    assert "not a self-contained bundle" in str(error), error
else:
    raise AssertionError("pack accepted an unbundled server script")
assert pack.bundled_server_bytes(pathlib.Path(sys.argv[3]))
PY

python3 - "$ROOT/scripts/build.mjs" "$bundle/server/helpers" <<'PY'
import pathlib
import re
import sys

build = pathlib.Path(sys.argv[1]).read_text()
start = build.index("const helpers = [")
listed = set(re.findall(r'"([^"]+)"', build[start:build.index("];", start)]))
packed = {
    str(path.relative_to(sys.argv[2]))
    for path in pathlib.Path(sys.argv[2]).rglob("*") if path.is_file()
}
assert packed == listed, f"packed server helpers drifted from build.mjs: {sorted(packed ^ listed)}"
PY

test -x "$bundle/bin/obsidian-mcp-read" || fail "read launcher missing"
test -x "$bundle/bin/obsidian-mcp-write" || fail "write launcher missing"
test -x "$bundle/bin/obsidian-mcp-server" || fail "server launcher missing"
test -x "$bundle/bin/obsidian-mcp-commit-event" || fail "commit-event producer missing"
test -x "$bundle/bin/obsidian-mcp-capture-commit" || fail "commit capture consumer missing"
test -x "$bundle/bin/obsidian-mcp-client-install" || fail "client lifecycle installer missing"
test -x "$bundle/server/stdio.mjs" || fail "bundled server script missing"
test -x "$bundle/server/helpers/keeper" || fail "server helper keeper missing"
test -x "$bundle/server/helpers/commit-meta.sh" || fail "server helper commit-meta.sh missing"
test -f "$bundle/server/helpers/lib/resolve-config.sh" || fail "server helper resolve-config.sh missing"
test -f "$bundle/manifest.json" || fail "manifest missing"
orphan="$tmp/orphan-launcher/bin"
mkdir -p "$orphan" "$tmp/dist"
printf '' > "$tmp/dist/stdio.mjs"
cp "$bundle/bin/obsidian-mcp-server" "$orphan/"
if orphan_err="$("$orphan/obsidian-mcp-server" 2>&1)"; then fail "launcher ran without a bundled server"; fi
[[ "$orphan_err" == *"server script not found"* ]] || fail "unexpected launcher error: $orphan_err"
test -f "$bundle/contract.json" || fail "pinned contract missing"
test -f "$bundle/release.json" || fail "release metadata missing"
test -f "$bundle/README.md" || fail "README missing"
test -f "$bundle/LICENSE" || fail "project license missing"
cmp "$ROOT/LICENSE" "$bundle/LICENSE" || fail "project license does not match source"
test -x "$bundle/vendor/mcp-remote-read/xdg-open" || fail "Linux browser helper lost executable permission"

python3 - "$bundle/manifest.json" "$bundle/contract.json" "$ROOT/README.md" <<'PY'
import hashlib
import json
import pathlib
import re
import sys

manifest = json.loads(pathlib.Path(sys.argv[1]).read_text())
contract_bytes = pathlib.Path(sys.argv[2]).read_bytes()
assert manifest["bundleVersion"] == 1
assert manifest["mcpRemotePackage"] == "mcp-remote@0.14.3"
documented_release = re.search(
    r"^The standalone server release is \[([^\]]+)\]\(https://github\.com/nhangen/obsidian-mcp/releases/tag/\1\)",
    pathlib.Path(sys.argv[3]).read_text(), re.MULTILINE,
)
assert documented_release, "standalone server release missing from the root README"
assert manifest["pinnedServer"]["release"] == documented_release.group(1), "default capture pin differs from the documented server"
assert manifest["pinnedServer"]["contractVersion"] == "0.1.3"
assert len(manifest["pinnedServer"]["contractSha256"]) == 64
assert hashlib.sha256(contract_bytes).hexdigest() == manifest["pinnedServer"]["contractSha256"]
daily_properties = json.loads(contract_bytes)["tools"]["obsidian_daily_append"]["inputSchema"]["properties"]
assert {"target_path", "skip_if_hash", "init_content"} <= set(daily_properties)
assert set(manifest["profiles"]) == {"read", "write"}
assert manifest["profiles"]["read"]["requiredScopes"] == ["vault:read", "repo:read"]
assert manifest["profiles"]["write"]["requiredScopes"] == ["vault:write"]
assert manifest["commitEvent"] == {
    "producer": "bin/obsidian-mcp-commit-event",
    "schemaVersion": 1,
    "requiresSuccessfulEvent": True,
    "writesVault": False,
}
assert manifest["commitCapture"] == {
    "consumer": "bin/obsidian-mcp-capture-commit",
    "eventProducer": "bin/obsidian-mcp-commit-event",
    "writeLauncher": "bin/obsidian-mcp-write",
    "contract": "contract.json",
    "inputSchemaVersion": 1,
    "writesVault": True,
    "defaultActivated": False,
    "legacyHashInteroperability": "unproven",
    "automaticHistoricalBackfill": False,
}
PY

python3 - "$bundle" <<'PY'
import hashlib
import json
import pathlib
import stat
import sys

root = pathlib.Path(sys.argv[1])
metadata_bytes = (root / "release.json").read_bytes()
metadata = json.loads(metadata_bytes)
inventory = sorted(metadata["files"], key=lambda item: item["path"])
canonical = json.dumps(inventory, sort_keys=True, separators=(",", ":")).encode()
assert metadata["formatVersion"] == 1
assert metadata["releaseId"] == hashlib.sha256(canonical).hexdigest()
assert metadata["inventorySha256"] == metadata["releaseId"]
assert "release.json" not in {entry["path"] for entry in inventory}
assert metadata["captureDefaults"] == {
    "automaticHistoricalBackfill": False,
    "defaultActivated": False,
}
for entry in inventory:
    path = root / entry["path"]
    assert hashlib.sha256(path.read_bytes()).hexdigest() == entry["sha256"]
    assert path.stat().st_size == entry["size"]
    assert stat.S_IMODE(path.stat().st_mode) == entry["mode"]
PY

if "$bundle/bin/obsidian-mcp-commit-event" </dev/null >"$tmp/no-event.out" 2>"$tmp/no-event.err"; then
  fail "packed commit-event producer inferred a commit without an event"
fi
test ! -s "$tmp/no-event.out" || fail "missing event produced metadata"

provenance="$tmp/provenance"
mkdir -p "$provenance"
cp "$ROOT/packages/client/catalog.json" "$provenance/catalog.json"
cp "$ROOT/contract.json" "$provenance/contract.json"
if ! python3 "$PACK" --catalog "$provenance/catalog.json" --contract "$provenance/contract.json" --output "$tmp/provenance-good" >/dev/null; then
  fail "valid catalog and contract fixture was rejected"
fi
python3 - "$provenance/contract.json" <<'PY'
import pathlib
import sys

path = pathlib.Path(sys.argv[1])
path.write_bytes(path.read_bytes() + b"\n")
PY
if python3 "$PACK" --catalog "$provenance/catalog.json" --contract "$provenance/contract.json" --output "$tmp/provenance-bad-contract" >"$tmp/provenance-contract.out" 2>"$tmp/provenance-contract.err"; then
  fail "contract bytes that drift from catalog hash were accepted"
fi
cp "$ROOT/contract.json" "$provenance/contract.json"
python3 - "$provenance/catalog.json" <<'PY'
import json
import pathlib
import sys

path = pathlib.Path(sys.argv[1])
catalog = json.loads(path.read_text())
catalog["contract"]["contractVersion"] = "unexpected"
path.write_text(json.dumps(catalog) + "\n")
PY
if python3 "$PACK" --catalog "$provenance/catalog.json" --contract "$provenance/contract.json" --output "$tmp/provenance-bad-catalog" >"$tmp/provenance-catalog.out" 2>"$tmp/provenance-catalog.err"; then
  fail "catalog contract version drift was accepted"
fi

python3 - "$provenance/catalog-array.json" <<'PY'
import pathlib
import sys

path = pathlib.Path(sys.argv[1])
path.write_text("[]\n")
PY
set +e
python3 "$PACK" --catalog "$provenance/catalog-array.json" --contract "$provenance/contract.json" --output "$tmp/provenance-array-catalog" >"$tmp/provenance-catalog-array.out" 2>"$tmp/provenance-catalog-array.err"
code=$?
set -e
test "$code" -eq 64 || fail "catalog JSON array exited $code; expected 64"
grep -q "obsidian-mcp-client: catalog input must be a JSON object" "$tmp/provenance-catalog-array.err" || fail "missing catalog array diagnostic"
grep -q "Traceback" "$tmp/provenance-catalog-array.err" && fail "catalog array failure leaked traceback"
test ! -e "$tmp/provenance-array-catalog" || fail "catalog array failure created output directory"

python3 - "$provenance/contract-array.json" <<'PY'
import pathlib
import sys

path = pathlib.Path(sys.argv[1])
path.write_text("[]\n")
PY
set +e
python3 "$PACK" --catalog "$provenance/catalog.json" --contract "$provenance/contract-array.json" --output "$tmp/provenance-array-contract" >"$tmp/provenance-contract-array.out" 2>"$tmp/provenance-contract-array.err"
code=$?
set -e
test "$code" -eq 64 || fail "contract JSON array exited $code; expected 64"
grep -q "obsidian-mcp-client: contract input must be a JSON object" "$tmp/provenance-contract-array.err" || fail "missing contract array diagnostic"
grep -q "Traceback" "$tmp/provenance-contract-array.err" && fail "contract array failure leaked traceback"
test ! -e "$tmp/provenance-array-contract" || fail "contract array failure created output directory"

python3 - "$PACK" "$ROOT/packages/client/catalog.json" "$ROOT/contract.json" <<'PY'
import hashlib
import importlib.util
import json
import pathlib
import sys
import tempfile

pack_path = pathlib.Path(sys.argv[1])
catalog_path = pathlib.Path(sys.argv[2])
source_contract = pathlib.Path(sys.argv[3])
spec = importlib.util.spec_from_file_location("obsidian_mcp_client_pack", pack_path)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)

with tempfile.TemporaryDirectory() as directory:
    contract_path = pathlib.Path(directory) / "contract.json"
    original = source_contract.read_bytes()
    mutated = original + b"\n"
    contract_path.write_bytes(original)
    original_read_bytes = pathlib.Path.read_bytes
    contract_reads = [0]

    def read_bytes_once(path):
        if path == contract_path:
            contract_reads[0] += 1
        contents = original_read_bytes(path)
        if path == contract_path and contract_reads[0] == 1:
            contract_path.write_bytes(mutated)
        return contents

    pathlib.Path.read_bytes = read_bytes_once
    try:
        files = module.source_files(catalog_path, contract_path)
    finally:
        pathlib.Path.read_bytes = original_read_bytes

    assert contract_reads[0] == 1, contract_reads[0]
    assert files["contract.json"] == original
    manifest = json.loads(files["manifest.json"])
    assert manifest["pinnedServer"]["contractSha256"] == hashlib.sha256(original).hexdigest()
PY

python3 - "$PACK" "$ROOT/packages/client/catalog.json" "$ROOT/contract.json" <<'PY'
import importlib.util
import json
import pathlib
import sys
import tempfile

spec = importlib.util.spec_from_file_location("catalog_snapshot_pack", sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
original = pathlib.Path(sys.argv[2]).read_bytes()
catalog = json.loads(original)
with tempfile.TemporaryDirectory() as directory:
    catalog_path = pathlib.Path(directory) / "catalog.json"
    catalog_path.write_bytes(original)
    changed = json.loads(original)
    changed["release"]["sourceCommit"] = "0" * 40
    changed["contract"]["commit"] = "0" * 40
    read_bytes = pathlib.Path.read_bytes
    reads = []

    def replace_after_snapshot(path):
        value = read_bytes(path)
        if path == catalog_path:
            reads.append(path)
            catalog_path.write_text(json.dumps(changed))
        return value

    pathlib.Path.read_bytes = replace_after_snapshot
    try:
        files = module.source_files(catalog_path, pathlib.Path(sys.argv[3]))
    finally:
        pathlib.Path.read_bytes = read_bytes
    manifest = json.loads(files["manifest.json"])
    assert len(reads) == 1, reads
    assert manifest["pinnedServer"]["sourceCommit"] == catalog["release"]["sourceCommit"]
    assert manifest["readBridge"] == catalog["server"]["readHttpBridge"]
PY

python3 - "$PACK" "$ROOT/packages/client/catalog.json" "$ROOT/contract.json" <<'PY'
import copy
import importlib.util
import json
import pathlib
import sys

spec = importlib.util.spec_from_file_location("catalog_release_consistency", sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)

catalog = json.loads(pathlib.Path(sys.argv[2]).read_text())
contract_bytes = pathlib.Path(sys.argv[3]).read_bytes()

release = catalog["release"]
tag = release["tag"]
assert tag.startswith("mcp-v"), tag
version = tag.removeprefix("mcp-v")
assert version, tag
assert tag in release["url"] and release["url"].endswith(f"/releases/tag/{tag}"), release["url"]
for field in ("asset", "metadata"):
    entry = release[field]
    assert version in entry["name"], (field, entry["name"], version)
    assert tag in entry["url"] and entry["url"].endswith(f"/releases/download/{tag}/{entry['name']}"), (
        field,
        entry["url"],
        tag,
        entry["name"],
    )
assert module.server_reference(catalog, contract_bytes)["release"] == tag

def expect_error(mutate, expected_fragment, label):
    mutated = copy.deepcopy(catalog)
    mutate(mutated)
    try:
        module.server_reference(mutated, contract_bytes)
    except ValueError as error:
        assert expected_fragment in str(error), (label, str(error))
    else:
        raise AssertionError(f"server_reference accepted {label}")

expect_error(
    lambda c: c["release"].update({"url": "https://github.com/nhangen/obsidian-mcp/releases/tag/mcp-v0.0.0"}),
    "release.url",
    "stale release.url",
)
expect_error(
    lambda c: c["release"]["asset"].update({"name": "nhangen-obsidian-mcp-0.0.0.tgz"}),
    "release.asset.name",
    "stale asset.name",
)
expect_error(
    lambda c: c["release"]["asset"].update({
        "url": f"https://github.com/nhangen/obsidian-mcp/releases/download/mcp-v0.0.0/{c['release']['asset']['name']}"
    }),
    "release.asset.url",
    "stale asset.url",
)
expect_error(
    lambda c: c["release"]["metadata"].update({"name": "nhangen-obsidian-mcp-0.0.0.release.json"}),
    "release.metadata.name",
    "stale metadata.name",
)
expect_error(
    lambda c: c["release"]["metadata"].update({
        "url": f"https://github.com/nhangen/obsidian-mcp/releases/download/mcp-v0.0.0/{c['release']['metadata']['name']}"
    }),
    "release.metadata.url",
    "stale metadata.url",
)
expect_error(
    lambda c: c["release"].update({"tag": version}),
    "must start with 'mcp-v'",
    "non-mcp-v tag",
)
expect_error(
    lambda c: c["release"].update({"tag": "mcp-v"}),
    "missing a version suffix",
    "empty version suffix in release.tag",
)
PY

fake_bin="$tmp/bin"
fake_home="$tmp/home"
mkdir -p "$fake_bin" "$fake_home"

cat >"$fake_bin/npx" <<'SH'
#!/bin/sh
printf '%s\n' "$@" >"$OBSIDIAN_MCP_TEST_DIR/argv"
env | LC_ALL=C sort >"$OBSIDIAN_MCP_TEST_DIR/env"
SH
chmod +x "$fake_bin/npx"
cp "$fake_bin/npx" "$fake_bin/node"

cat >"$fake_bin/security" <<'SH'
#!/bin/sh
printf '%s\n' "$@" >"$OBSIDIAN_MCP_TEST_DIR/security-argv"
printf '%s' keychain-secret
SH
chmod +x "$fake_bin/security"

gnu_stat_bin="$tmp/gnu-stat-bin"
mkdir -p "$gnu_stat_bin"
cat >"$gnu_stat_bin/stat" <<'SH'
#!/bin/sh
if [ "$1" = '-f' ]; then
  printf '%s' ignored-garbage
  exit 1
fi
if [ "$1" = '-c' ] && [ "$2" = '%a' ]; then
  printf '%s' 600
  exit 0
fi
exit 64
SH
chmod +x "$gnu_stat_bin/stat"

run_profile() {
  local profile="$1" token_var="$2" token_value="$3" output="$4"
  mkdir -p "$output"
  if ! HOME="$fake_home" \
  PATH="$fake_bin:/usr/bin:/bin" \
  OBSIDIAN_MCP_TEST_DIR="$output" \
  OBSIDIAN_MCP_NPX="$fake_bin/npx" \
  OBSIDIAN_MCP_ALLOW_HTTP=1 \
  OBSIDIAN_MCP_READ_ENDPOINT='http://127.0.0.1:3010/mcp' \
  OBSIDIAN_MCP_WRITE_ENDPOINT='https://mcp.example.invalid/mcp' \
  OBSIDIAN_MCP_READ_CREDENTIAL_PROVIDER=env \
  OBSIDIAN_MCP_WRITE_CREDENTIAL_PROVIDER=env \
  OBSIDIAN_MCP_READ_TOKEN_ENV=TEST_READ_TOKEN \
  OBSIDIAN_MCP_WRITE_TOKEN_ENV=TEST_WRITE_TOKEN \
  OBSIDIAN_MCP_READ_AUTHORIZATION='Bearer stale-read' \
  OBSIDIAN_MCP_WRITE_AUTHORIZATION='Bearer stale-write' \
  TEST_READ_TOKEN='read-secret' \
  TEST_WRITE_TOKEN='write-secret' \
  "$bundle/bin/obsidian-mcp-$profile" >"$output/stdout" 2>"$output/stderr"; then
    fail "$profile launcher rejected valid isolated configuration"
  fi
  return 0
}

read_output="$tmp/read"
write_output="$tmp/write"
run_profile read TEST_READ_TOKEN read-secret "$read_output"
run_profile write TEST_WRITE_TOKEN write-secret "$write_output"

read_entry="$(python3 -c 'import pathlib,sys; print(pathlib.Path(sys.argv[1]).resolve())' "$bundle/vendor/mcp-remote-read/mcp-remote-read.mjs")"
grep -qx "$read_entry" "$read_output/argv" || fail "read launcher bypassed the verified local bridge"
! grep -qx 'mcp-remote@0.14.3' "$read_output/argv" || fail "read launcher fell back to npx"
! grep -qx 'mcp-remote@0.14.3' "$write_output/argv" || fail "write launcher fell back to npx"
grep -qx "$read_entry" "$write_output/argv" || fail "write launcher bypassed the verified local bridge"
grep -qx 'http://127.0.0.1:3010/mcp' "$read_output/argv" || fail "read endpoint missing"
grep -qx -- '--allow-http' "$read_output/argv" || fail "explicit local HTTP was not passed through"
grep -qx -- '--preauthenticated-http' "$read_output/argv" || fail "read launcher did not select preauthenticated HTTP mode"
grep -qx -- '--preauthenticated-http' "$write_output/argv" || fail "write launcher did not select preauthenticated HTTP mode"
grep -qx 'https://mcp.example.invalid/mcp' "$write_output/argv" || fail "write endpoint missing"
! grep -qx -- '--allow-http' "$write_output/argv" || fail "HTTPS launcher enabled HTTP bridge"
grep -qx 'OBSIDIAN_MCP_READ_AUTHORIZATION=Bearer read-secret' "$read_output/env" || fail "read authorization was not profile-scoped"
grep -qx 'OBSIDIAN_MCP_WRITE_AUTHORIZATION=Bearer write-secret' "$write_output/env" || fail "write authorization was not profile-scoped"
! grep -Fq 'write-secret' "$read_output/env" || fail "write token reached read child environment"
! grep -Fq 'read-secret' "$write_output/env" || fail "read token reached write child environment"
! grep -q '^TEST_READ_TOKEN=' "$read_output/env" || fail "read raw token variable reached child"
! grep -q '^TEST_WRITE_TOKEN=' "$write_output/env" || fail "write raw token variable reached child"
! grep -q '^OBSIDIAN_MCP_WRITE_AUTHORIZATION=' "$read_output/env" || fail "write authorization reached read child"
! grep -q '^OBSIDIAN_MCP_READ_AUTHORIZATION=' "$write_output/env" || fail "read authorization reached write child"
! grep -Fq 'write-secret' "$read_output/argv" || fail "write token reached read argv"
! grep -Fq 'read-secret' "$read_output/argv" || fail "read token reached argv"
! grep -Fq 'write-secret' "$write_output/argv" || fail "write token reached argv"
! grep -Fq 'read-secret' "$write_output/argv" || fail "read token reached write argv"
test ! -s "$read_output/stdout" || fail "read launcher printed output"
test ! -s "$read_output/stderr" || fail "read launcher printed output"

for scenario in missing_endpoint bad_userinfo empty_token tailnet_without_optin unknown_provider crlf_token del_token invalid_env_name invalid_opposite_env_name; do
  case "$scenario" in
    missing_endpoint) env_args=(env -u OBSIDIAN_MCP_READ_ENDPOINT) ;;
    bad_userinfo) env_args=(env OBSIDIAN_MCP_READ_ENDPOINT='https://user@example.invalid/mcp') ;;
    empty_token) mkdir -p "$tmp/$scenario"; env_args=(env TEST_READ_TOKEN=) ;;
    tailnet_without_optin) env_args=(env -u OBSIDIAN_MCP_ALLOW_HTTP OBSIDIAN_MCP_READ_ENDPOINT='http://mcp.example.ts.net/mcp') ;;
    unknown_provider) env_args=(env OBSIDIAN_MCP_READ_CREDENTIAL_PROVIDER=unknown) ;;
    crlf_token) env_args=(env $'TEST_READ_TOKEN=bad\rvalue') ;;
    del_token) env_args=(env $'TEST_READ_TOKEN=bad\177value') ;;
    invalid_env_name) env_args=(env OBSIDIAN_MCP_READ_TOKEN_ENV='BAD-NAME') ;;
    invalid_opposite_env_name) env_args=(env OBSIDIAN_MCP_WRITE_TOKEN_ENV='BAD-NAME') ;;
  esac
  if HOME="$fake_home" PATH="$fake_bin:/usr/bin:/bin" OBSIDIAN_MCP_TEST_DIR="$tmp/$scenario" OBSIDIAN_MCP_NPX="$fake_bin/npx" OBSIDIAN_MCP_ALLOW_HTTP=1 OBSIDIAN_MCP_READ_ENDPOINT='http://127.0.0.1:3010/mcp' OBSIDIAN_MCP_READ_CREDENTIAL_PROVIDER=env OBSIDIAN_MCP_READ_TOKEN_ENV=TEST_READ_TOKEN TEST_READ_TOKEN=read-secret "${env_args[@]}" "$bundle/bin/obsidian-mcp-read" >"$tmp/$scenario.out" 2>"$tmp/$scenario.err"; then
    fail "$scenario was accepted"
  fi
  ! grep -Fq 'read-secret' "$tmp/$scenario.out" "$tmp/$scenario.err" || fail "$scenario printed a secret"
  if [ "$scenario" = empty_token ]; then
    test ! -e "$tmp/$scenario/argv" || fail "empty credential started the read runtime"
  fi
done

tailnet_output="$tmp/tailnet"
mkdir -p "$tailnet_output"
HOME="$fake_home" PATH="$fake_bin:/usr/bin:/bin" OBSIDIAN_MCP_TEST_DIR="$tailnet_output" OBSIDIAN_MCP_NPX="$fake_bin/npx" OBSIDIAN_MCP_ALLOW_HTTP=1 OBSIDIAN_MCP_ALLOW_TAILNET_HTTP=1 OBSIDIAN_MCP_READ_ENDPOINT='http://mcp.example.ts.net/mcp' OBSIDIAN_MCP_READ_CREDENTIAL_PROVIDER=env OBSIDIAN_MCP_READ_TOKEN_ENV=TEST_READ_TOKEN TEST_READ_TOKEN=read-secret "$bundle/bin/obsidian-mcp-read"
grep -qx -- '--allow-http' "$tailnet_output/argv" || fail "trusted tailnet HTTP did not opt into bridge"

tailnet_ip_output="$tmp/tailnet-ip"
mkdir -p "$tailnet_ip_output"
HOME="$fake_home" PATH="$fake_bin:/usr/bin:/bin" OBSIDIAN_MCP_TEST_DIR="$tailnet_ip_output" OBSIDIAN_MCP_NPX="$fake_bin/npx" OBSIDIAN_MCP_ALLOW_HTTP=1 OBSIDIAN_MCP_ALLOW_TAILNET_HTTP=1 OBSIDIAN_MCP_READ_ENDPOINT='http://100.64.0.1:3010/mcp' OBSIDIAN_MCP_READ_CREDENTIAL_PROVIDER=env OBSIDIAN_MCP_READ_TOKEN_ENV=TEST_READ_TOKEN TEST_READ_TOKEN=read-secret "$bundle/bin/obsidian-mcp-read"
grep -qx 'http://100.64.0.1:3010/mcp' "$tailnet_ip_output/argv" || fail "trusted tailnet IP HTTP was rejected"

if HOME="$fake_home" PATH="$fake_bin:/usr/bin:/bin" OBSIDIAN_MCP_TEST_DIR="$tmp/extra" OBSIDIAN_MCP_NPX="$fake_bin/npx" OBSIDIAN_MCP_READ_ENDPOINT='https://mcp.example.invalid/mcp' OBSIDIAN_MCP_READ_CREDENTIAL_PROVIDER=env OBSIDIAN_MCP_READ_TOKEN_ENV=TEST_READ_TOKEN TEST_READ_TOKEN=read-secret "$bundle/bin/obsidian-mcp-read" --header 'Authorization:override' >"$tmp/extra.out" 2>"$tmp/extra.err"; then
  fail "extra bridge arguments were accepted"
fi

file_token="$tmp/file-token"
printf '%s' file-secret >"$file_token"
if HOME="$fake_home" PATH="$fake_bin:/usr/bin:/bin" OBSIDIAN_MCP_TEST_DIR="$tmp/file-insecure" OBSIDIAN_MCP_NPX="$fake_bin/npx" OBSIDIAN_MCP_READ_ENDPOINT='https://mcp.example.invalid/mcp' OBSIDIAN_MCP_READ_CREDENTIAL_PROVIDER=file OBSIDIAN_MCP_READ_TOKEN_FILE="$file_token" "$bundle/bin/obsidian-mcp-read" >"$tmp/file-insecure.out" 2>"$tmp/file-insecure.err"; then
  fail "world-readable file token was accepted"
fi
chmod 600 "$file_token"

legacy_bundle="$tmp/legacy-packed-client"
python3 "$PACK" --output "$legacy_bundle" >/dev/null
python3 - "$legacy_bundle/lib/launch-profile.sh" <<'PY'
import pathlib
import sys

path = pathlib.Path(sys.argv[1])
text = path.read_text()
current = '''  if mode="$(stat -f '%Lp' "$token_file" 2>/dev/null)"; then
    :
  elif mode="$(stat -c '%a' "$token_file" 2>/dev/null)"; then
    :
  else
    client_error
  fi
'''
legacy = '''  mode="$(stat -f '%Lp' "$token_file" 2>/dev/null || stat -c '%a' "$token_file" 2>/dev/null)" || client_error
'''
assert current in text
path.write_text(text.replace(current, legacy))
PY
if HOME="$fake_home" PATH="$gnu_stat_bin:$fake_bin:/usr/bin:/bin" OBSIDIAN_MCP_TEST_DIR="$tmp/legacy-gnu-stat" OBSIDIAN_MCP_NPX="$fake_bin/npx" OBSIDIAN_MCP_READ_ENDPOINT='https://mcp.example.invalid/mcp' OBSIDIAN_MCP_READ_CREDENTIAL_PROVIDER=file OBSIDIAN_MCP_READ_TOKEN_FILE="$file_token" "$legacy_bundle/bin/obsidian-mcp-read" >"$tmp/legacy-gnu-stat.out" 2>"$tmp/legacy-gnu-stat.err"; then
  fail "legacy mixed-output stat fallback was accepted"
fi

file_output="$tmp/file"
mkdir -p "$file_output"
HOME="$fake_home" PATH="$fake_bin:/usr/bin:/bin" OBSIDIAN_MCP_TEST_DIR="$file_output" OBSIDIAN_MCP_NPX="$fake_bin/npx" OBSIDIAN_MCP_READ_ENDPOINT='https://mcp.example.invalid/mcp' OBSIDIAN_MCP_READ_CREDENTIAL_PROVIDER=file OBSIDIAN_MCP_READ_TOKEN_FILE="$file_token" "$bundle/bin/obsidian-mcp-read"
grep -qx 'OBSIDIAN_MCP_READ_AUTHORIZATION=Bearer file-secret' "$file_output/env" || fail "file provider did not create selected authorization"
! grep -Fq 'file-secret' "$file_output/argv" || fail "file token reached argv"

gnu_stat_output="$tmp/gnu-stat"
mkdir -p "$gnu_stat_output"
HOME="$fake_home" PATH="$gnu_stat_bin:$fake_bin:/usr/bin:/bin" OBSIDIAN_MCP_TEST_DIR="$gnu_stat_output" OBSIDIAN_MCP_NPX="$fake_bin/npx" OBSIDIAN_MCP_READ_ENDPOINT='https://mcp.example.invalid/mcp' OBSIDIAN_MCP_READ_CREDENTIAL_PROVIDER=file OBSIDIAN_MCP_READ_TOKEN_FILE="$file_token" "$bundle/bin/obsidian-mcp-read"
grep -qx 'OBSIDIAN_MCP_READ_AUTHORIZATION=Bearer file-secret' "$gnu_stat_output/env" || fail "GNU stat fallback did not accept a private file token"

crlf_file="$tmp/crlf-token"
printf 'bad\rvalue' >"$crlf_file"
if HOME="$fake_home" PATH="$fake_bin:/usr/bin:/bin" OBSIDIAN_MCP_TEST_DIR="$tmp/crlf-file" OBSIDIAN_MCP_NPX="$fake_bin/npx" OBSIDIAN_MCP_READ_ENDPOINT='https://mcp.example.invalid/mcp' OBSIDIAN_MCP_READ_CREDENTIAL_PROVIDER=file OBSIDIAN_MCP_READ_TOKEN_FILE="$crlf_file" "$bundle/bin/obsidian-mcp-read" >"$tmp/crlf-file.out" 2>"$tmp/crlf-file.err"; then
  fail "CRLF file token was accepted"
fi

keychain_output="$tmp/keychain"
mkdir -p "$keychain_output"
HOME="$fake_home" PATH="$fake_bin:/usr/bin:/bin" OBSIDIAN_MCP_TEST_DIR="$keychain_output" OBSIDIAN_MCP_NPX="$fake_bin/npx" OBSIDIAN_MCP_WRITE_ENDPOINT='https://mcp.example.invalid/mcp' OBSIDIAN_MCP_WRITE_CREDENTIAL_PROVIDER=keychain OBSIDIAN_MCP_WRITE_KEYCHAIN_SERVICE=example-service OBSIDIAN_MCP_WRITE_KEYCHAIN_ACCOUNT=example-account "$bundle/bin/obsidian-mcp-write"
grep -qx 'OBSIDIAN_MCP_WRITE_AUTHORIZATION=Bearer keychain-secret' "$keychain_output/env" || fail "keychain provider did not create selected authorization"
grep -qx -- '-a' "$keychain_output/security-argv" || fail "keychain account argument missing"
! grep -Fq 'keychain-secret' "$keychain_output/argv" || fail "keychain token reached argv"

for scenario in missing_bridge changed_bridge changed_provenance nonexecutable_helper symlinked_vendor unexpected_symlink; do
  broken="$tmp/$scenario-bundle"
  python3 "$PACK" --output "$broken" >/dev/null
  case "$scenario" in
    missing_bridge) mv "$broken/vendor/mcp-remote-read/mcp-remote-read.mjs" "$broken/vendor/mcp-remote-read/mcp-remote-read.mjs.saved" ;;
    changed_bridge) printf '\n' >> "$broken/vendor/mcp-remote-read/mcp-remote-read.mjs" ;;
    changed_provenance) printf '\n' >> "$broken/vendor/mcp-remote-read/provenance.json" ;;
    nonexecutable_helper) chmod 644 "$broken/vendor/mcp-remote-read/xdg-open" ;;
    symlinked_vendor) mv "$broken/vendor" "$broken/vendor-real"; ln -s vendor-real "$broken/vendor" ;;
    unexpected_symlink) ln -s . "$broken/vendor/mcp-remote-read/extra-directory" ;;
  esac
  output="$tmp/$scenario-launch"
  mkdir -p "$output"
  if HOME="$fake_home" PATH="$fake_bin:/usr/bin:/bin" OBSIDIAN_MCP_TEST_DIR="$output" OBSIDIAN_MCP_NPX="$fake_bin/npx" OBSIDIAN_MCP_READ_ENDPOINT='https://mcp.example.invalid/mcp' OBSIDIAN_MCP_READ_CREDENTIAL_PROVIDER=env OBSIDIAN_MCP_READ_TOKEN_ENV=TEST_READ_TOKEN TEST_READ_TOKEN=read-secret "$broken/bin/obsidian-mcp-read" >"$output/stdout" 2>"$output/stderr"; then
    fail "$scenario executed an unverified bridge"
  fi
  test ! -e "$output/argv" || fail "$scenario reached a bridge process"
  ! grep -Fq 'read-secret' "$output/stdout" "$output/stderr" || fail "$scenario printed a credential"

  write_fail_output="$tmp/$scenario-write-launch"
  mkdir -p "$write_fail_output"
  if HOME="$fake_home" PATH="$fake_bin:/usr/bin:/bin" OBSIDIAN_MCP_TEST_DIR="$write_fail_output" OBSIDIAN_MCP_NPX="$fake_bin/npx" OBSIDIAN_MCP_WRITE_ENDPOINT='https://mcp.example.invalid/mcp' OBSIDIAN_MCP_WRITE_CREDENTIAL_PROVIDER=env OBSIDIAN_MCP_WRITE_TOKEN_ENV=TEST_WRITE_TOKEN TEST_WRITE_TOKEN=write-secret "$broken/bin/obsidian-mcp-write" >"$write_fail_output/stdout" 2>"$write_fail_output/stderr"; then
    fail "$scenario executed an unverified bridge on write"
  fi
  test ! -e "$write_fail_output/argv" || fail "$scenario reached a bridge process on write"
  ! grep -Fq 'write-secret' "$write_fail_output/stdout" "$write_fail_output/stderr" || fail "$scenario printed a write credential"
done

extra_bundle="$tmp/unexpected-output-symlink"
python3 "$PACK" --output "$extra_bundle" >/dev/null
ln -s vendor "$extra_bundle/extra-directory"
if python3 "$PACK" --output "$extra_bundle" >"$tmp/extra-directory.out" 2>"$tmp/extra-directory.err"; then
  fail "existing bundle accepted an unallowlisted symlink directory"
fi

hardlinked_output="$tmp/hardlinked-output"
python3 "$PACK" --output "$hardlinked_output" >/dev/null
mv "$hardlinked_output/README.md" "$tmp/hardlinked-output-readme"
ln "$tmp/hardlinked-output-readme" "$hardlinked_output/README.md"
if python3 "$PACK" --output "$hardlinked_output" >"$tmp/hardlinked-output.out" 2>"$tmp/hardlinked-output.err"; then
  fail "existing bundle accepted a hard-linked file"
fi

python3 - "$PACK" "$ROOT/packages/client" <<'PY'
import importlib.util
import os
import pathlib
import shutil
import sys
import tempfile

spec = importlib.util.spec_from_file_location("hardlink_source_pack", sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
with tempfile.TemporaryDirectory() as directory:
    source = pathlib.Path(directory) / "client"
    shutil.copytree(sys.argv[2], source)
    readme = source / "README.md"
    saved = pathlib.Path(directory) / "README.saved"
    readme.rename(saved)
    os.link(saved, readme)
    module.SOURCE = source
    try:
        module.source_files(module.CATALOG, module.CONTRACT)
    except ValueError as error:
        assert "private regular file" in str(error), error
    else:
        raise AssertionError("packer accepted a hard-linked source file")
PY

python3 - "$PACK" "$ROOT/packages/client" <<'PY'
import importlib.util
import json
import pathlib
import shutil
import sys
import tempfile

spec = importlib.util.spec_from_file_location("capture_defaults_pack", sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
with tempfile.TemporaryDirectory() as directory:
    for name, value in (("true", True), ("zero", 0), ("null", None), ("omitted", "omitted")):
        source = pathlib.Path(directory) / name
        shutil.copytree(sys.argv[2], source)
        manifest_path = source / "manifest.json"
        manifest = json.loads(manifest_path.read_text())
        if value == "omitted":
            del manifest["commitCapture"]["defaultActivated"]
        else:
            manifest["commitCapture"]["defaultActivated"] = value
        manifest_path.write_text(json.dumps(manifest) + "\n")
        module.SOURCE = source
        files = module.source_files(module.CATALOG, module.CONTRACT)
        try:
            module.release_metadata(files)
        except ValueError as error:
            assert "literal false" in str(error), error
        else:
            raise AssertionError(f"release metadata accepted {name} capture default")
PY

python3 - "$PACK" "$bundle" <<'PY'
import importlib.util
import pathlib
import sys
import tempfile

spec = importlib.util.spec_from_file_location("read_bridge_pack", sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
with tempfile.TemporaryDirectory() as directory:
    module.SOURCE = pathlib.Path(sys.argv[2])
    path = module.SOURCE / "vendor/mcp-remote-read/mcp-remote-read.mjs"
    original = path.read_bytes()
    path.write_bytes(original + b"\n")
    try:
        try:
            module.source_files(module.CATALOG, module.CONTRACT)
        except ValueError:
            pass
        else:
            raise AssertionError("packer accepted changed runtime bytes")
    finally:
        path.write_bytes(original)
PY

grep -Fq 'plugin-free' "$bundle/README.md" || fail "README does not state client boundary"
pinned_release=$(python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["pinnedServer"]["release"])' "$bundle/manifest.json")
grep -Fq "The default pin is \`$pinned_release\`" "$bundle/README.md" || fail "README does not name the pinned release"
grep -Fq "pins the independently published server \`$pinned_release\`" "$bundle/README.md" || fail "README introduction does not name the pinned release"
grep -Fq "\`$pinned_release\` provides exact-target append" "$bundle/README.md" || fail "README capability wording does not match the pinned release"
grep -Fq 'checks that the live server offers a compatible tool schema' "$bundle/README.md" || fail "README does not preserve the live capability gate"
! grep -R -E '/Users/|100\.[0-9]+\.|obsidian-mcp-read-token' "$bundle" >/dev/null || fail "packed bundle contains a personal path, endpoint, or credential service"

OBSIDIAN_MCP_TEST_READ_LAUNCHER="$bundle/bin/obsidian-mcp-read" \
  node "$ROOT/tests/obsidian-mcp-read-bridge.test.mjs"

for mutation in captured-session read-allowlist legacy-read-allowlist method-allowlist retry-bound singleflight clear-session preauthenticated-http unresolved-bearer unresolved-header unresolved-header-nonpreauth first-authorization-only unresolved-client-info; do
  mutation_args=()
  case "$mutation" in
    captured-session) expected='late old-session 404 triggered an extra reinitialization' ;;
    read-allowlist) expected='nonallowlisted write was replayed' ;;
    legacy-read-allowlist) expected='safe read recovery failed'; mutation_args=(--recovery-only) ;;
    method-allowlist) expected='resources/list: recovery initialization bound changed'; mutation_args=(--recovery-only) ;;
    retry-bound) expected='tools/list: recovery initialization bound changed'; mutation_args=(--recovery-only) ;;
    singleflight) expected='recovery initialization bound changed'; mutation_args=(--recovery-only) ;;
    clear-session) expected='pre-header recovery failed' ;;
    preauthenticated-http) expected='preauthenticated startup probed OAuth metadata|rejected credential triggered metadata discovery' ;;
    unresolved-bearer) expected='invalid preauthenticated startup succeeded' ;;
    unresolved-header) expected='invalid preauthenticated startup succeeded' ;;
    unresolved-header-nonpreauth) expected='invalid non-preauthenticated startup succeeded' ;;
    first-authorization-only) expected='invalid preauthenticated startup succeeded' ;;
    unresolved-client-info) expected='invalid non-preauthenticated startup (succeeded|reached the network)' ;;
  esac
  if node "$ROOT/tests/obsidian-mcp-read-bridge.test.mjs" "$mutation" ${mutation_args[@]+"${mutation_args[@]}"} >"$tmp/$mutation.out" 2>&1; then
    grep -E '^(recovery-overlap:|obsidian-mcp-read-bridge: PASS mutation=)' "$tmp/$mutation.out" >&2 || true
    fail "$mutation regression survived"
  fi
  if ! grep -Eq "$expected" "$tmp/$mutation.out"; then
    grep -m 1 -E '^(AssertionError|Error:)' "$tmp/$mutation.out" | cut -c 1-500 >&2 || true
    fail "$mutation failed outside its regression assertion"
  fi
done

python3 - "$ROOT" "$bundle" "$fake_bin" "$fake_home" <<'PY'
import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

root = Path(sys.argv[1]).resolve()
bundle = Path(sys.argv[2]).resolve()
fake_bin = Path(sys.argv[3]).resolve()
fake_home = Path(sys.argv[4]).resolve()

# 1. Extract configs from documentation
configs = {}

# Codex TOML
codex_md = (root / "integrations/codex/README.md").read_text()
toml_match = re.search(r"```toml\n(.*?)\n```", codex_md, re.DOTALL)
assert toml_match, "codex toml not found"
codex_cfg = tomllib.loads(toml_match.group(1))
configs["codex"] = {
    "read": codex_cfg["mcp_servers"]["obsidian"]["env"],
    "write": codex_cfg["mcp_servers"]["obsidian-write"]["env"],
}

# Claude JSON
claude_md = (root / "integrations/claude/README.md").read_text()
json_matches = re.findall(r"```json\n(.*?)\n```", claude_md, re.DOTALL)
claude_http_cfg = None
for m in json_matches:
    try:
        data = json.loads(m)
        servers = data.get("mcpServers", {})
        if "obsidian" in servers and "OBSIDIAN_MCP_READ_ENDPOINT" in servers["obsidian"].get("env", {}):
            claude_http_cfg = data
            break
    except Exception:
        pass
assert claude_http_cfg, "claude streamable http json config not found"
configs["claude"] = {
    "read": claude_http_cfg["mcpServers"]["obsidian"]["env"],
    "write": claude_http_cfg["mcpServers"]["obsidian-write"]["env"],
}

# OpenCode JSONC
opencode_md = (root / "integrations/opencode/README.md").read_text()
jsonc_match = re.search(r"```jsonc\n(.*?)\n```", opencode_md, re.DOTALL)
assert jsonc_match, "opencode jsonc not found"
cleaned = re.sub(r"(?<!:)//.*$", "", jsonc_match.group(1), flags=re.MULTILINE)
opencode_cfg = json.loads(cleaned)
assert opencode_cfg["$schema"] == "https://opencode.ai/config.json"
for profile, name in (("read", "obsidian"), ("write", "obsidian-write")):
    server = opencode_cfg["mcp"][name]
    assert server["type"] == "local", f"OpenCode {name} must declare a local server"
    assert server["command"] == [f"/prefix/current/bin/obsidian-mcp-{profile}"], f"invalid OpenCode {name} command"
    assert set(server) == {"type", "command", "environment"}, f"unsupported OpenCode {name} fields"
    assert isinstance(server["environment"], dict)
    assert all(isinstance(key, str) and isinstance(value, str) for key, value in server["environment"].items())
configs["opencode"] = {
    "read": opencode_cfg["mcp"]["obsidian"]["environment"],
    "write": opencode_cfg["mcp"]["obsidian-write"]["environment"],
}

# 2. Execute each extracted config with the launcher
base_env = dict(os.environ)
base_env["PATH"] = f"{fake_bin}:/usr/bin:/bin"
base_env["HOME"] = str(fake_home)

with tempfile.TemporaryDirectory() as td:
    tpath = Path(td)
    for host, env_pair in configs.items():
        for profile in ("read", "write"):
            host_env = dict(base_env)
            host_env.update(env_pair[profile])
            test_dir = tpath / f"{host}-{profile}"
            test_dir.mkdir()
            host_env["OBSIDIAN_MCP_TEST_DIR"] = str(test_dir)

            launcher = bundle / f"bin/obsidian-mcp-{profile}"
            command = [str(launcher)]
            if host == "opencode":
                name = "obsidian" if profile == "read" else "obsidian-write"
                command = [part.replace("/prefix/current/", f"{bundle}/", 1) for part in opencode_cfg["mcp"][name]["command"]]
            proc = subprocess.run(command, env=host_env, capture_output=True, text=True)
            if proc.returncode != 0:
                print(f"FAILED {host} {profile} with returncode {proc.returncode}")
                print("stdout:", proc.stdout)
                print("stderr:", proc.stderr)
                sys.exit(1)

            # Verify child process received Bearer auth header
            env_file = test_dir / "env"
            assert env_file.is_file(), f"missing env file for {host} {profile}"
            upper = profile.upper()
            assert f"OBSIDIAN_MCP_{upper}_AUTHORIZATION=Bearer " in env_file.read_text(), f"missing authorization in {host} {profile}"

# 3. Native create and run walkthrough
with tempfile.TemporaryDirectory() as td:
    tpath = Path(td).resolve()
    repo = tpath / "walkthrough-repo"
    repo.mkdir()
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    git_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Nathan Hangen",
        "GIT_AUTHOR_EMAIL": "nhangen@gmail.com",
        "GIT_COMMITTER_NAME": "Nathan Hangen",
        "GIT_COMMITTER_EMAIL": "nhangen@gmail.com",
    }
    (repo / "README.md").write_text("# Test Walkthrough\n")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], env=git_env, check=True, capture_output=True)

    release_json = bundle / "release.json"
    import hashlib
    release_sha = hashlib.sha256(release_json.read_bytes()).hexdigest()

    profile_home = tpath / "walkthrough-profile"
    native_bin = bundle / "bin/obsidian-mcp-native"
    create_proc = subprocess.run([
        sys.executable, str(native_bin), "create",
        "--home", str(profile_home),
        "--project", str(repo),
        "--folder", "Sessions/Projects",
        "--release-sha256", release_sha
    ], capture_output=True, text=True)
    assert create_proc.returncode == 0, f"create failed: {create_proc.stderr}"
    created = json.loads(create_proc.stdout)
    assert created.get("status") == "created"
    launch_command = created.get("launch_command")
    assert launch_command, "missing launch_command in create output"

    mock_codex = fake_bin / "codex"
    mock_codex.write_text("#!/bin/sh\nprintf '%s\\n' \"$PWD\" >\"$CODEX_HOME/codex-pwd\"\nenv | LC_ALL=C sort >\"$CODEX_HOME/codex-env\"\nexit 0\n")
    mock_codex.chmod(0o755)

    import shlex
    cmd_args = shlex.split(launch_command)
    run_proc = subprocess.run(cmd_args, env=base_env, capture_output=True, text=True)
    assert run_proc.returncode == 0, f"run failed: {run_proc.stderr}"
    assert (profile_home / "codex-pwd").read_text().strip() == str(repo), "codex did not run in project repo"
    codex_env = (profile_home / "codex-env").read_text()
    assert f"CODEX_HOME={profile_home}" in codex_env, "CODEX_HOME not set to profile"
    assert f"HOME={profile_home}/runtime-home" in codex_env, "HOME not isolated to runtime-home"

    test_session = hashlib.sha256(b"walkthrough-session").hexdigest()
    diag_proc = subprocess.run([
        sys.executable, str(native_bin), "request",
        "--home", str(profile_home),
        "--session", test_session
    ], capture_output=True, text=True)
    assert diag_proc.returncode == 0, f"diag request failed: {diag_proc.stderr}"
    diag_data = json.loads(diag_proc.stdout)
    assert diag_data.get("status") == "request_unavailable"
PY

# 4. Install bundle and verify bundled stdio server runs and discovers tools
python3 - "$bundle" <<'PY'
import hashlib
import json
import os
import pathlib
import subprocess
import sys
import tempfile

bundle = pathlib.Path(sys.argv[1]).resolve()
digest = hashlib.sha256((bundle / "release.json").read_bytes()).hexdigest()

with tempfile.TemporaryDirectory() as td:
    tpath = pathlib.Path(td).resolve()
    vault = tpath / "vault"
    vault.mkdir()
    (vault / "note.md").write_text("# Test Note\ncontent\n")

    repo = tpath / "repo"
    repo.mkdir()
    git_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
        "GIT_COMMITTER_NAME": "Fixture", "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
        "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
    }
    subprocess.run(["git", "init", "-q", str(repo)], check=True, env=git_env)
    (repo / "file.txt").write_text("x\n")
    subprocess.run(["git", "-C", str(repo), "add", "file.txt"], check=True, env=git_env)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "fixture"], check=True, env=git_env)

    prefix = tpath / "client-install"
    install_proc = subprocess.run([
        sys.executable, str(bundle / "bin/obsidian-mcp-client-install"),
        "--prefix", str(prefix),
        "--bundle", str(bundle),
        "--release-sha256", digest
    ], capture_output=True, text=True)
    assert install_proc.returncode == 0, f"install failed: {install_proc.stderr}"

    server_bin = prefix / "current/bin/obsidian-mcp-server"
    assert server_bin.is_file(), f"missing server launcher: {server_bin}"
    assert os.access(server_bin, os.X_OK), f"server launcher not executable: {server_bin}"

    proc = subprocess.Popen(
        [str(server_bin), "--vault", str(vault)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={**os.environ, "MCP_REPOSITORY_ROOTS": str(tpath)},
    )
    try:
        init_req = json.dumps({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "test-client", "version": "1.0"},
            },
        }) + "\n"
        proc.stdin.write(init_req)
        proc.stdin.flush()
        init_res = json.loads(proc.stdout.readline())
        assert init_res.get("id") == 1, init_res
        assert init_res["result"]["protocolVersion"] == "2025-11-25"
        assert init_res["result"]["serverInfo"]["name"] == "claude-obsidian-mcp"

        notif = json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n"
        proc.stdin.write(notif)
        proc.stdin.flush()

        tools_req = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}) + "\n"
        proc.stdin.write(tools_req)
        proc.stdin.flush()
        tools_res = json.loads(proc.stdout.readline())
        assert tools_res.get("id") == 2, tools_res
        tools = [t["name"] for t in tools_res["result"]["tools"]]
        assert "obsidian_find_notes" in tools, tools
        assert "obsidian_commit_meta" in tools, tools

        meta_req = json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
            "name": "obsidian_commit_meta", "arguments": {"repository": str(repo)}}}) + "\n"
        proc.stdin.write(meta_req)
        proc.stdin.flush()
        meta_res = json.loads(proc.stdout.readline())
        assert meta_res.get("id") == 3, meta_res
        assert "error" not in meta_res, f"bundled commit-meta helper failed: {meta_res}"
        assert meta_res["result"].get("isError") is False, meta_res

        find_req = json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {
            "name": "obsidian_find_notes", "arguments": {"query": "Test Note"}}}) + "\n"
        proc.stdin.write(find_req)
        proc.stdin.flush()
        find_res = json.loads(proc.stdout.readline())
        assert find_res.get("id") == 4, find_res
        assert "error" not in find_res, f"bundled find_notes failed: {find_res}"
        assert find_res["result"].get("isError") is False, find_res
        assert "note.md" in json.dumps(find_res["result"]["structuredContent"]), find_res

        proc.stdin.close()
        proc.wait(timeout=5)
        assert proc.returncode == 0, f"server exited with {proc.returncode}"
    finally:
        if proc.poll() is None:
            proc.kill()
PY

printf 'PASS obsidian MCP client bundle\n'
