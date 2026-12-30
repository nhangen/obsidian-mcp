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

python3 - "$PACK" "$ROOT/src/stdio.mjs" "$ROOT/dist/stdio.mjs" "$ROOT/dist/bundle/stdio.mjs" <<'PY'
import importlib.util
import pathlib
import sys

spec = importlib.util.spec_from_file_location("pack", sys.argv[1])
pack = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pack)
for unbundled in sys.argv[2:4]:
    try:
        pack.bundled_server_bytes(pathlib.Path(unbundled))
    except ValueError as error:
        assert "not a self-contained bundle" in str(error), error
    else:
        raise AssertionError(f"pack accepted an unbundled server script: {unbundled}")
assert pack.bundled_server_bytes(pathlib.Path(sys.argv[4]))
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
mkdir -p "$orphan" "$tmp/dist/bundle"
printf '' > "$tmp/dist/bundle/stdio.mjs"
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
readme = pathlib.Path(sys.argv[3]).read_text()
documented_release = re.search(
    r"^The standalone server release is \[([^\]]+)\]\(https://github\.com/nhangen/obsidian-mcp/releases/tag/\1\)",
    readme, re.MULTILINE,
)
assert documented_release, "standalone server release missing from the root README"
assert manifest["pinnedServer"]["release"] == documented_release.group(1), "default capture pin differs from the documented server"
releases = r"https://github\.com/nhangen/obsidian-mcp/releases"
client_link = re.search(rf"\[client release\]\({releases}/tag/(client-v[\d.]+)\)", readme)
client_url = re.search(rf"^release={releases}/download/(client-v[\d.]+)$", readme, re.MULTILINE)
assert client_link and client_url, "client release link or download URL missing from the quickstart"
assert client_link.group(1) == client_url.group(1), "quickstart client release link and download URL differ"
assert manifest["pinnedServer"]["contractVersion"] == "0.1.6"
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

assert module.server_reference(catalog, contract_bytes)["release"] == catalog["release"]["tag"]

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
for field, entry_of in (
    ("url", lambda c: c["release"]),
    ("asset.url", lambda c: c["release"]["asset"]),
    ("metadata.url", lambda c: c["release"]["metadata"]),
):
    for label, old, new in (
        ("host", "https://github.com/", "https://example.invalid/"),
        ("repository", "/nhangen/obsidian-mcp/", "/nhangen/other/"),
    ):
        def point_elsewhere(c, entry_of=entry_of, old=old, new=new):
            entry = entry_of(c)
            assert old in entry["url"]
            entry["url"] = entry["url"].replace(old, new)

        expect_error(point_elsewhere, f"release.{field}", f"release.{field} on another {label}")
expect_error(
    lambda c: c["release"].update({"tag": c["release"]["tag"].removeprefix("mcp-v")}),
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

# Launches use a restricted PATH, so hand them the suite's interpreter. A wrapper, unlike
# a symlink, lets a virtualenv or relocated Python still find its own prefix.
selected_python="$(python3 -c 'import sys; print(sys.executable)')"
# A virtualenv shares its base interpreter's version, so compare the executable and prefix too.
python3 -c 'import sys; print([sys.version, sys.executable, sys.prefix])' >"$tmp/python-identity"
{
  # %q can emit $'...', which only Bash reads back.
  printf '#!/bin/bash\nexec %q "$@"\n' "$selected_python"
} >"$fake_bin/python3"
chmod +x "$fake_bin/python3"

# The verifier records its own interpreter as it starts validating, so neither another
# Python process nor a verifier that stops earlier can satisfy the identity checks.
stamp_verifier() {
  python3 - "$1/lib/verify-read-bridge.py" <<'PY'
import pathlib
import sys

path = pathlib.Path(sys.argv[1])
text = path.read_text()
main = "def main() -> int:\n"
call = '    verified_files(root, manifest.get("readBridge"))\n'
assert text.count(main) == 1, "verifier entry point moved"
assert text.count(call) == 1, "verifier validation call moved"
entry = (
    "    import os\n"
    '    output = Path(os.environ["OBSIDIAN_MCP_TEST_DIR"])\n'
    '    (output / "verifier-started").touch()\n'
)
stamp = (
    '    (output / "python-identity").write_text(\n'
    '        f"{[sys.version, sys.executable, sys.prefix]}\\n"\n'
    "    )\n"
)
path.write_text(text.replace(main, main + entry).replace(call, stamp + call))
PY
}
stamped_bundle="$tmp/stamped-client"
python3 "$PACK" --output "$stamped_bundle" >/dev/null
stamp_verifier "$stamped_bundle"

# Refused configurations must stop before the verifier, not fail in or after it.
assert_refused_early() {
  local status="$1" output="$2" scenario="$3"
  test "$status" -eq 64 || fail "$scenario returned $status instead of 64"
  test -d "$output" || fail "$scenario had no output directory"
  printf '%s\n' 'obsidian-mcp-client: invalid configuration' | cmp -s - "$output.err" ||
    fail "$scenario did not report a configuration refusal"
  test ! -e "$output/verifier-started" || fail "$scenario reached the bridge verifier"
  test ! -e "$output/bridge-started" || fail "$scenario started the bridge"
}

cat >"$fake_bin/npx" <<'SH'
#!/bin/sh
: >"$OBSIDIAN_MCP_TEST_DIR/bridge-started" || exit 1
if ! cmp -s "$OBSIDIAN_MCP_TEST_DIR/python-identity" "${0%/*}/../python-identity"; then
  echo 'launcher did not verify the bridge with the selected Python' >&2
  exit 1
fi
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
  "$stamped_bundle/bin/obsidian-mcp-$profile" >"$output/stdout" 2>"$output/stderr"; then
    cat "$output/stderr" >&2
    fail "$profile launcher rejected valid isolated configuration"
  fi
  return 0
}

read_output="$tmp/read"
write_output="$tmp/write"
run_profile read TEST_READ_TOKEN read-secret "$read_output"
run_profile write TEST_WRITE_TOKEN write-secret "$write_output"

read_entry="$(python3 -c 'import pathlib,sys; print(pathlib.Path(sys.argv[1]).resolve())' "$stamped_bundle/vendor/mcp-remote-read/mcp-remote-read.mjs")"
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

for scenario in missing_endpoint bad_userinfo empty_token http_without_optin tailnet_without_optin tailnet_ip_without_optin unknown_provider crlf_token del_token invalid_env_name invalid_opposite_env_name; do
  case "$scenario" in
    missing_endpoint) env_args=(env -u OBSIDIAN_MCP_READ_ENDPOINT) ;;
    bad_userinfo) env_args=(env OBSIDIAN_MCP_READ_ENDPOINT='https://user@example.invalid/mcp') ;;
    empty_token) env_args=(env TEST_READ_TOKEN=) ;;
    http_without_optin) env_args=(env -u OBSIDIAN_MCP_ALLOW_HTTP) ;;
    tailnet_without_optin) env_args=(env -u OBSIDIAN_MCP_ALLOW_TAILNET_HTTP OBSIDIAN_MCP_READ_ENDPOINT='http://mcp.example.ts.net/mcp') ;;
    tailnet_ip_without_optin) env_args=(env -u OBSIDIAN_MCP_ALLOW_TAILNET_HTTP OBSIDIAN_MCP_READ_ENDPOINT='http://100.64.0.1:3010/mcp') ;;
    unknown_provider) env_args=(env OBSIDIAN_MCP_READ_CREDENTIAL_PROVIDER=unknown) ;;
    crlf_token) env_args=(env $'TEST_READ_TOKEN=bad\rvalue') ;;
    del_token) env_args=(env $'TEST_READ_TOKEN=bad\177value') ;;
    invalid_env_name) env_args=(env OBSIDIAN_MCP_READ_TOKEN_ENV='BAD-NAME') ;;
    invalid_opposite_env_name) env_args=(env OBSIDIAN_MCP_WRITE_CREDENTIAL_PROVIDER=env OBSIDIAN_MCP_WRITE_TOKEN_ENV='BAD-NAME') ;;
  esac
  mkdir -p "$tmp/$scenario"
  if HOME="$fake_home" PATH="$fake_bin:/usr/bin:/bin" OBSIDIAN_MCP_TEST_DIR="$tmp/$scenario" OBSIDIAN_MCP_NPX="$fake_bin/npx" OBSIDIAN_MCP_ALLOW_HTTP=1 OBSIDIAN_MCP_READ_ENDPOINT='http://127.0.0.1:3010/mcp' OBSIDIAN_MCP_READ_CREDENTIAL_PROVIDER=env OBSIDIAN_MCP_READ_TOKEN_ENV=TEST_READ_TOKEN TEST_READ_TOKEN=read-secret "${env_args[@]}" "$stamped_bundle/bin/obsidian-mcp-read" >"$tmp/$scenario.out" 2>"$tmp/$scenario.err"; then
    fail "$scenario was accepted"
  else
    assert_refused_early "$?" "$tmp/$scenario" "$scenario"
  fi
  ! grep -Fq 'read-secret' "$tmp/$scenario.out" "$tmp/$scenario.err" || fail "$scenario printed a secret"
done

tailnet_output="$tmp/tailnet"
mkdir -p "$tailnet_output"
HOME="$fake_home" PATH="$fake_bin:/usr/bin:/bin" OBSIDIAN_MCP_TEST_DIR="$tailnet_output" OBSIDIAN_MCP_NPX="$fake_bin/npx" OBSIDIAN_MCP_ALLOW_HTTP=1 OBSIDIAN_MCP_ALLOW_TAILNET_HTTP=1 OBSIDIAN_MCP_READ_ENDPOINT='http://mcp.example.ts.net/mcp' OBSIDIAN_MCP_READ_CREDENTIAL_PROVIDER=env OBSIDIAN_MCP_READ_TOKEN_ENV=TEST_READ_TOKEN TEST_READ_TOKEN=read-secret "$stamped_bundle/bin/obsidian-mcp-read"
grep -qx -- '--allow-http' "$tailnet_output/argv" || fail "trusted tailnet HTTP did not opt into bridge"

tailnet_ip_output="$tmp/tailnet-ip"
mkdir -p "$tailnet_ip_output"
HOME="$fake_home" PATH="$fake_bin:/usr/bin:/bin" OBSIDIAN_MCP_TEST_DIR="$tailnet_ip_output" OBSIDIAN_MCP_NPX="$fake_bin/npx" OBSIDIAN_MCP_ALLOW_HTTP=1 OBSIDIAN_MCP_ALLOW_TAILNET_HTTP=1 OBSIDIAN_MCP_READ_ENDPOINT='http://100.64.0.1:3010/mcp' OBSIDIAN_MCP_READ_CREDENTIAL_PROVIDER=env OBSIDIAN_MCP_READ_TOKEN_ENV=TEST_READ_TOKEN TEST_READ_TOKEN=read-secret "$stamped_bundle/bin/obsidian-mcp-read"
grep -qx 'http://100.64.0.1:3010/mcp' "$tailnet_ip_output/argv" || fail "trusted tailnet IP HTTP was rejected"

mkdir -p "$tmp/extra"
if HOME="$fake_home" PATH="$fake_bin:/usr/bin:/bin" OBSIDIAN_MCP_TEST_DIR="$tmp/extra" OBSIDIAN_MCP_NPX="$fake_bin/npx" OBSIDIAN_MCP_READ_ENDPOINT='https://mcp.example.invalid/mcp' OBSIDIAN_MCP_READ_CREDENTIAL_PROVIDER=env OBSIDIAN_MCP_READ_TOKEN_ENV=TEST_READ_TOKEN TEST_READ_TOKEN=read-secret "$stamped_bundle/bin/obsidian-mcp-read" --header 'Authorization:override' >"$tmp/extra.out" 2>"$tmp/extra.err"; then
  fail "extra bridge arguments were accepted"
else
  assert_refused_early "$?" "$tmp/extra" "extra bridge arguments"
fi

file_token="$tmp/file-token"
printf '%s' file-secret >"$file_token"
chmod 644 "$file_token"
mkdir -p "$tmp/file-insecure"
if HOME="$fake_home" PATH="$fake_bin:/usr/bin:/bin" OBSIDIAN_MCP_TEST_DIR="$tmp/file-insecure" OBSIDIAN_MCP_NPX="$fake_bin/npx" OBSIDIAN_MCP_READ_ENDPOINT='https://mcp.example.invalid/mcp' OBSIDIAN_MCP_READ_CREDENTIAL_PROVIDER=file OBSIDIAN_MCP_READ_TOKEN_FILE="$file_token" "$stamped_bundle/bin/obsidian-mcp-read" >"$tmp/file-insecure.out" 2>"$tmp/file-insecure.err"; then
  fail "world-readable file token was accepted"
else
  assert_refused_early "$?" "$tmp/file-insecure" "world-readable file token"
fi
chmod 600 "$file_token"

legacy_bundle="$tmp/legacy-packed-client"
python3 "$PACK" --output "$legacy_bundle" >/dev/null
stamp_verifier "$legacy_bundle"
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
mkdir -p "$tmp/legacy-gnu-stat"
if HOME="$fake_home" PATH="$gnu_stat_bin:$fake_bin:/usr/bin:/bin" OBSIDIAN_MCP_TEST_DIR="$tmp/legacy-gnu-stat" OBSIDIAN_MCP_NPX="$fake_bin/npx" OBSIDIAN_MCP_READ_ENDPOINT='https://mcp.example.invalid/mcp' OBSIDIAN_MCP_READ_CREDENTIAL_PROVIDER=file OBSIDIAN_MCP_READ_TOKEN_FILE="$file_token" "$legacy_bundle/bin/obsidian-mcp-read" >"$tmp/legacy-gnu-stat.out" 2>"$tmp/legacy-gnu-stat.err"; then
  fail "legacy mixed-output stat fallback was accepted"
else
  assert_refused_early "$?" "$tmp/legacy-gnu-stat" "legacy mixed-output stat fallback"
fi

file_output="$tmp/file"
mkdir -p "$file_output"
HOME="$fake_home" PATH="$fake_bin:/usr/bin:/bin" OBSIDIAN_MCP_TEST_DIR="$file_output" OBSIDIAN_MCP_NPX="$fake_bin/npx" OBSIDIAN_MCP_READ_ENDPOINT='https://mcp.example.invalid/mcp' OBSIDIAN_MCP_READ_CREDENTIAL_PROVIDER=file OBSIDIAN_MCP_READ_TOKEN_FILE="$file_token" "$stamped_bundle/bin/obsidian-mcp-read"
grep -qx 'OBSIDIAN_MCP_READ_AUTHORIZATION=Bearer file-secret' "$file_output/env" || fail "file provider did not create selected authorization"
! grep -Fq 'file-secret' "$file_output/argv" || fail "file token reached argv"

gnu_stat_output="$tmp/gnu-stat"
mkdir -p "$gnu_stat_output"
HOME="$fake_home" PATH="$gnu_stat_bin:$fake_bin:/usr/bin:/bin" OBSIDIAN_MCP_TEST_DIR="$gnu_stat_output" OBSIDIAN_MCP_NPX="$fake_bin/npx" OBSIDIAN_MCP_READ_ENDPOINT='https://mcp.example.invalid/mcp' OBSIDIAN_MCP_READ_CREDENTIAL_PROVIDER=file OBSIDIAN_MCP_READ_TOKEN_FILE="$file_token" "$stamped_bundle/bin/obsidian-mcp-read"
grep -qx 'OBSIDIAN_MCP_READ_AUTHORIZATION=Bearer file-secret' "$gnu_stat_output/env" || fail "GNU stat fallback did not accept a private file token"

crlf_file="$tmp/crlf-token"
printf 'bad\rvalue' >"$crlf_file"
chmod 600 "$crlf_file"
mkdir -p "$tmp/crlf-file"
if HOME="$fake_home" PATH="$fake_bin:/usr/bin:/bin" OBSIDIAN_MCP_TEST_DIR="$tmp/crlf-file" OBSIDIAN_MCP_NPX="$fake_bin/npx" OBSIDIAN_MCP_READ_ENDPOINT='https://mcp.example.invalid/mcp' OBSIDIAN_MCP_READ_CREDENTIAL_PROVIDER=file OBSIDIAN_MCP_READ_TOKEN_FILE="$crlf_file" "$stamped_bundle/bin/obsidian-mcp-read" >"$tmp/crlf-file.out" 2>"$tmp/crlf-file.err"; then
  fail "CRLF file token was accepted"
else
  assert_refused_early "$?" "$tmp/crlf-file" "CRLF file token"
fi

keychain_output="$tmp/keychain"
mkdir -p "$keychain_output"
HOME="$fake_home" PATH="$fake_bin:/usr/bin:/bin" OBSIDIAN_MCP_TEST_DIR="$keychain_output" OBSIDIAN_MCP_NPX="$fake_bin/npx" OBSIDIAN_MCP_WRITE_ENDPOINT='https://mcp.example.invalid/mcp' OBSIDIAN_MCP_WRITE_CREDENTIAL_PROVIDER=keychain OBSIDIAN_MCP_WRITE_KEYCHAIN_SERVICE=example-service OBSIDIAN_MCP_WRITE_KEYCHAIN_ACCOUNT=example-account "$stamped_bundle/bin/obsidian-mcp-write"
grep -qx 'OBSIDIAN_MCP_WRITE_AUTHORIZATION=Bearer keychain-secret' "$keychain_output/env" || fail "keychain provider did not create selected authorization"
grep -qx -- '-a' "$keychain_output/security-argv" || fail "keychain account argument missing"
! grep -Fq 'keychain-secret' "$keychain_output/argv" || fail "keychain token reached argv"

for scenario in missing_bridge changed_bridge changed_provenance nonexecutable_helper symlinked_vendor unexpected_symlink; do
  broken="$tmp/$scenario-bundle"
  python3 "$PACK" --output "$broken" >/dev/null
  stamp_verifier "$broken"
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
  cmp -s "$output/python-identity" "$tmp/python-identity" || fail "$scenario was not checked with the selected Python"
  grep -Fq 'invalid read bridge' "$output/stderr" || fail "$scenario was not rejected by the bridge verifier"
  test ! -e "$output/bridge-started" || fail "$scenario reached a bridge process"
  ! grep -Fq 'read-secret' "$output/stdout" "$output/stderr" || fail "$scenario printed a credential"

  write_fail_output="$tmp/$scenario-write-launch"
  mkdir -p "$write_fail_output"
  if HOME="$fake_home" PATH="$fake_bin:/usr/bin:/bin" OBSIDIAN_MCP_TEST_DIR="$write_fail_output" OBSIDIAN_MCP_NPX="$fake_bin/npx" OBSIDIAN_MCP_WRITE_ENDPOINT='https://mcp.example.invalid/mcp' OBSIDIAN_MCP_WRITE_CREDENTIAL_PROVIDER=env OBSIDIAN_MCP_WRITE_TOKEN_ENV=TEST_WRITE_TOKEN TEST_WRITE_TOKEN=write-secret "$broken/bin/obsidian-mcp-write" >"$write_fail_output/stdout" 2>"$write_fail_output/stderr"; then
    fail "$scenario executed an unverified bridge on write"
  fi
  cmp -s "$write_fail_output/python-identity" "$tmp/python-identity" || fail "$scenario was not checked with the selected Python on write"
  grep -Fq 'invalid read bridge' "$write_fail_output/stderr" || fail "$scenario was not rejected by the bridge verifier on write"
  test ! -e "$write_fail_output/bridge-started" || fail "$scenario reached a bridge process on write"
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

python3 - "$ROOT" "$bundle" "$fake_bin" "$fake_home" "$stamped_bundle" <<'PY'
import json
import os
import re
import subprocess
import sys
import tempfile
import textwrap
import tomllib
from pathlib import Path

root = Path(sys.argv[1]).resolve()
bundle = Path(sys.argv[2]).resolve()
fake_bin = Path(sys.argv[3]).resolve()
fake_home = Path(sys.argv[4]).resolve()
stamped_bundle = Path(sys.argv[5]).resolve()


def extract_fenced_blocks(markdown, *languages):
    target_langs = {lang.lower() for lang in languages}
    blocks = []
    in_fence = False
    fence_char = ""
    fence_len = 0
    fence_lang = ""
    buf = []
    for line in markdown.splitlines():
        if not in_fence:
            m = re.match(r"^\s*(`{3,}|~{3,})([^\n]*)$", line)
            if not m:
                continue
            marker, info = m.group(1), m.group(2)
            if marker[0] == "`" and "`" in info:
                continue
            lang = info.strip().split()[0].lower() if info.strip() else ""
            in_fence = True
            fence_char = marker[0]
            fence_len = len(marker)
            fence_lang = lang
            buf = []
        else:
            m = re.match(r"^\s*(`{3,}|~{3,})\s*$", line)
            if m and m.group(1)[0] == fence_char and len(m.group(1)) >= fence_len:
                in_fence = False
                if not target_langs or fence_lang in target_langs:
                    blocks.append(textwrap.dedent("\n".join(buf)))
            else:
                buf.append(line)
    if in_fence:
        raise AssertionError(f"unclosed fenced code block ({fence_lang or 'plain'})")
    return blocks


def _is_str_dict(value):
    return isinstance(value, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in value.items())


def _select_http_config(markdown, lang, label, parser, validator):
    matches = []
    for block in extract_fenced_blocks(markdown, lang):
        try:
            data = parser(block)
        except Exception as exc:
            if "OBSIDIAN_MCP_READ_ENDPOINT" in block or "OBSIDIAN_MCP_WRITE_ENDPOINT" in block:
                raise AssertionError(f"malformed {label} config: {exc}") from exc
            continue
        if isinstance(data, dict) and validator(data):
            matches.append(data)
    if not matches:
        raise AssertionError(f"{label} config not found")
    if len(matches) != 1:
        raise AssertionError(f"expected 1 {label} config, found {len(matches)}")
    return matches[0]


def select_codex_http_config(markdown):
    def validate(data):
        servers = data.get("mcp_servers")
        if not isinstance(servers, dict):
            return False
        read_srv = servers.get("obsidian")
        write_srv = servers.get("obsidian-write")
        read_env = read_srv.get("env") if isinstance(read_srv, dict) else None
        write_env = write_srv.get("env") if isinstance(write_srv, dict) else None
        has_read = isinstance(read_env, dict) and "OBSIDIAN_MCP_READ_ENDPOINT" in read_env
        has_write = isinstance(write_env, dict) and "OBSIDIAN_MCP_WRITE_ENDPOINT" in write_env
        if not (has_read or has_write):
            return False
        if not (has_read and has_write and _is_str_dict(read_env) and _is_str_dict(write_env)):
            raise AssertionError("malformed codex streamable http toml config: missing obsidian or obsidian-write env endpoints")
        return True

    return _select_http_config(markdown, "toml", "codex streamable http toml", tomllib.loads, validate)


def select_claude_http_config(markdown):
    def validate(data):
        servers = data.get("mcpServers")
        if not isinstance(servers, dict):
            return False
        read_srv = servers.get("obsidian")
        write_srv = servers.get("obsidian-write")
        read_env = read_srv.get("env") if isinstance(read_srv, dict) else None
        write_env = write_srv.get("env") if isinstance(write_srv, dict) else None
        has_read = isinstance(read_env, dict) and "OBSIDIAN_MCP_READ_ENDPOINT" in read_env
        has_write = isinstance(write_env, dict) and "OBSIDIAN_MCP_WRITE_ENDPOINT" in write_env
        if not (has_read or has_write):
            return False
        if not (has_read and has_write and _is_str_dict(read_env) and _is_str_dict(write_env)):
            raise AssertionError("malformed claude streamable http json config: missing obsidian or obsidian-write env endpoints")
        return True

    return _select_http_config(markdown, "json", "claude streamable http json", json.loads, validate)


def select_opencode_http_config(markdown):
    def parse_jsonc(block):
        cleaned = re.sub(r"(?<!:)//.*$", "", block, flags=re.MULTILINE)
        return json.loads(cleaned)

    def validate(data):
        mcp = data.get("mcp")
        if not isinstance(mcp, dict):
            return False
        read_srv = mcp.get("obsidian")
        write_srv = mcp.get("obsidian-write")
        read_env = read_srv.get("environment") if isinstance(read_srv, dict) else None
        write_env = write_srv.get("environment") if isinstance(write_srv, dict) else None
        has_read = isinstance(read_env, dict) and "OBSIDIAN_MCP_READ_ENDPOINT" in read_env
        has_write = isinstance(write_env, dict) and "OBSIDIAN_MCP_WRITE_ENDPOINT" in write_env
        if not (has_read or has_write):
            return False
        if data.get("$schema") != "https://opencode.ai/config.json":
            raise AssertionError("malformed opencode streamable http jsonc config: invalid $schema")
        for profile, name in (("read", "obsidian"), ("write", "obsidian-write")):
            server = mcp.get(name)
            if not isinstance(server, dict):
                raise AssertionError(f"malformed opencode streamable http jsonc config: missing {name} server")
            if server.get("type") != "local":
                raise AssertionError(f"malformed opencode streamable http jsonc config: OpenCode {name} must declare a local server")
            if server.get("command") != [f"/prefix/current/bin/obsidian-mcp-{profile}"]:
                raise AssertionError(f"malformed opencode streamable http jsonc config: invalid OpenCode {name} command")
            if set(server) != {"type", "command", "environment"}:
                raise AssertionError(f"malformed opencode streamable http jsonc config: unsupported OpenCode {name} fields")
            if not _is_str_dict(server.get("environment")):
                raise AssertionError(f"malformed opencode streamable http jsonc config: invalid {name} environment")
            if f"OBSIDIAN_MCP_{profile.upper()}_ENDPOINT" not in server["environment"]:
                raise AssertionError(f"malformed opencode streamable http jsonc config: missing endpoint in {name}")
        return True

    return _select_http_config(markdown, "jsonc", "opencode streamable http jsonc", parse_jsonc, validate)


# 1. Extract configs from documentation
configs = {}

# Codex TOML
codex_md = (root / "integrations/codex/README.md").read_text()
codex_cfg = select_codex_http_config(codex_md)
configs["codex"] = {
    "read": codex_cfg["mcp_servers"]["obsidian"]["env"],
    "write": codex_cfg["mcp_servers"]["obsidian-write"]["env"],
}

# Claude JSON
claude_md = (root / "integrations/claude/README.md").read_text()
claude_http_cfg = select_claude_http_config(claude_md)
configs["claude"] = {
    "read": claude_http_cfg["mcpServers"]["obsidian"]["env"],
    "write": claude_http_cfg["mcpServers"]["obsidian-write"]["env"],
}

# OpenCode JSONC
opencode_md = (root / "integrations/opencode/README.md").read_text()
opencode_cfg = select_opencode_http_config(opencode_md)
configs["opencode"] = {
    "read": opencode_cfg["mcp"]["obsidian"]["environment"],
    "write": opencode_cfg["mcp"]["obsidian-write"]["environment"],
}

# Self-test content-based selection: earlier unrelated blocks must not break selection,
# and missing or malformed matching blocks must fail clearly.
assert select_codex_http_config(
    '```toml\n[mcp_servers.obsidian]\ncommand = "npx"\nargs = ["-y", "@nhangen/obsidian-mcp", "--vault", "/vault", "--read"]\n```\n\n'
    + codex_md
) == codex_cfg
assert select_claude_http_config(
    '```json\n{"mcpServers": {"obsidian": {"command": "npx", "args": ["-y", "@nhangen/obsidian-mcp", "--vault", "/vault", "--read"]}}}\n```\n\n'
    + claude_md
) == claude_http_cfg
assert select_opencode_http_config(
    '```jsonc\n{\n  // local stdio config\n  "mcp": {"obsidian": {"type": "local", "command": ["npx", "-y", "@nhangen/obsidian-mcp", "--vault", "/vault", "--read"]}}\n}\n```\n\n'
    + opencode_md
) == opencode_cfg

for selector, sample, expected_err in [
    (select_codex_http_config, '```toml\n[mcp_servers.obsidian]\ncommand = "npx"\n```\n', "not found"),
    (select_claude_http_config, '```json\n{"mcpServers": {"obsidian": {"command": "npx"}}}\n```\n', "not found"),
    (select_opencode_http_config, '```jsonc\n{"mcp": {"obsidian": {"type": "local", "command": ["npx"]}}}\n```\n', "not found"),
    (select_codex_http_config, '```toml\n[mcp_servers.obsidian.env\nOBSIDIAN_MCP_READ_ENDPOINT = "https://mcp.example/mcp"\n```\n', "malformed"),
    (select_claude_http_config, '```json\n{"mcpServers": {"obsidian": {"env": {"OBSIDIAN_MCP_READ_ENDPOINT": "https://mcp.example/mcp",}}}}\n```\n', "malformed"),
    (select_opencode_http_config, '```jsonc\n{"mcp": {"obsidian": {"environment": {"OBSIDIAN_MCP_READ_ENDPOINT": "https://mcp.example/mcp",}}}}\n```\n', "malformed"),
    (select_codex_http_config, '```toml\n[mcp_servers.obsidian.env]\nOBSIDIAN_MCP_READ_ENDPOINT = "https://mcp.example/mcp"\n```\n', "malformed"),
    (select_claude_http_config, '```json\n{"mcpServers": {"obsidian": {"env": {"OBSIDIAN_MCP_READ_ENDPOINT": "https://mcp.example/mcp"}}}}\n```\n', "malformed"),
    (select_opencode_http_config, '```jsonc\n{"$schema": "https://opencode.ai/config.json", "mcp": {"obsidian": {"type": "local", "command": ["/prefix/current/bin/obsidian-mcp-read"], "environment": {"OBSIDIAN_MCP_READ_ENDPOINT": "https://mcp.example/mcp"}}}}\n```\n', "malformed"),
]:
    try:
        selector(sample)
    except AssertionError as exc:
        assert expected_err in str(exc), f"unexpected error for {selector.__name__}: {exc}"
    else:
        raise AssertionError(f"{selector.__name__} unexpectedly accepted {sample!r}")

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

            launcher = stamped_bundle / f"bin/obsidian-mcp-{profile}"
            command = [str(launcher)]
            if host == "opencode":
                name = "obsidian" if profile == "read" else "obsidian-write"
                command = [part.replace("/prefix/current/", f"{stamped_bundle}/", 1) for part in opencode_cfg["mcp"][name]["command"]]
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

# 3b. Extract npm stdio commands/flags from docs by content and exercise the real stdio arg parser
python3 - "$ROOT" <<'PY'
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import textwrap
import tomllib
from pathlib import Path

root = Path(sys.argv[1]).resolve()
stdio_module = root / "dist/stdio.mjs"
assert stdio_module.is_file(), f"built stdio entrypoint missing: {stdio_module}"


def extract_fenced_blocks_with_lang(markdown):
    blocks = []
    in_fence = False
    fence_char = ""
    fence_len = 0
    fence_lang = ""
    buf = []
    for line in markdown.splitlines():
        if not in_fence:
            m = re.match(r"^\s*(`{3,}|~{3,})([^\n]*)$", line)
            if not m:
                continue
            marker, info = m.group(1), m.group(2)
            if marker[0] == "`" and "`" in info:
                continue
            lang = info.strip().split()[0].lower() if info.strip() else ""
            in_fence = True
            fence_char = marker[0]
            fence_len = len(marker)
            fence_lang = lang
            buf = []
        else:
            m = re.match(r"^\s*(`{3,}|~{3,})\s*$", line)
            if m and m.group(1)[0] == fence_char and len(m.group(1)) >= fence_len:
                in_fence = False
                blocks.append((fence_lang, textwrap.dedent("\n".join(buf))))
            else:
                buf.append(line)
    if in_fence:
        raise AssertionError(f"unclosed fenced code block ({fence_lang or 'plain'})")
    return blocks


def strip_fenced_blocks(markdown):
    kept = []
    in_fence = False
    fence_char = ""
    fence_len = 0
    for line in markdown.splitlines():
        if not in_fence:
            m = re.match(r"^\s*(`{3,}|~{3,})([^\n]*)$", line)
            if m and not (m.group(1)[0] == "`" and "`" in m.group(2)):
                in_fence = True
                fence_char = m.group(1)[0]
                fence_len = len(m.group(1))
                continue
            kept.append(line)
        else:
            m = re.match(r"^\s*(`{3,}|~{3,})\s*$", line)
            if m and m.group(1)[0] == fence_char and len(m.group(1)) >= fence_len:
                in_fence = False
    return "\n".join(kept)


def extract_section(markdown, heading_pattern):
    lines = markdown.splitlines()
    in_fence = False
    fence_char = ""
    fence_len = 0
    start_idx = None
    start_level = 0
    for idx, line in enumerate(lines):
        if not in_fence:
            fm = re.match(r"^\s*(`{3,}|~{3,})([^\n]*)$", line)
            if fm and not (fm.group(1)[0] == "`" and "`" in fm.group(2)):
                in_fence = True
                fence_char = fm.group(1)[0]
                fence_len = len(fm.group(1))
                continue
            if start_idx is None:
                hm = re.match(heading_pattern, line)
                if hm:
                    start_idx = idx + 1
                    start_level = len(hm.group(1))
            else:
                hm = re.match(r"^(#{1,6})\s+", line)
                if hm and len(hm.group(1)) <= start_level:
                    return "\n".join(lines[start_idx:idx])
        else:
            fm = re.match(r"^\s*(`{3,}|~{3,})\s*$", line)
            if fm and fm.group(1)[0] == fence_char and len(fm.group(1)) >= fence_len:
                in_fence = False
    if start_idx is None:
        raise AssertionError(f"section not found: {heading_pattern}")
    return "\n".join(lines[start_idx:])


def extract_stdio_args_from_command(tokens, default_host=None):
    if not tokens:
        return None
    head = tokens[0]
    if head in {"claude", "codex"} and len(tokens) >= 4 and tokens[1:3] == ["mcp", "add"] and "--" in tokens:
        sep = tokens.index("--")
        nested = extract_stdio_args_from_command(tokens[sep + 1:], default_host=head)
        if nested is not None:
            return nested[0], head
        return None
    if head == "npx":
        idx = 1
        while idx < len(tokens) and tokens[idx] in {"-y", "--yes", "-q", "--quiet"}:
            idx += 1
        if idx < len(tokens) and re.fullmatch(r"(@nhangen/obsidian-mcp(?:@.+)?|obsidian-mcp|claude-obsidian-mcp)", tokens[idx]):
            return tokens[idx + 1:], default_host
        return None
    if os.path.basename(head) == "node":
        if len(tokens) >= 2 and not tokens[1].startswith("-") and os.path.basename(tokens[1]) in {"obsidian-mcp", "claude-obsidian-mcp", "stdio.mjs"}:
            return tokens[2:], default_host
        return None
    if head == "$server_bin" or os.path.basename(head) in {"obsidian-mcp", "claude-obsidian-mcp"}:
        return tokens[1:], default_host
    return None


def is_stdio_config_candidate(lang, block):
    section = r"\[\s*mcp_servers\s*\." if lang == "toml" else r'"(?:mcpServers|mcp)"\s*:'
    if not re.search(section, block):
        return False
    field_pattern = r'''(?:"(command|args)"\s*:|\b(command|args)\s*=)\s*(\[[^\]}]*|"[^"\n]*"|'[^'\n]*')'''
    separator = r"(?m)^\s*\[" if lang == "toml" else r"}"
    fields = {}
    end = 0
    for assignment in re.finditer(field_pattern, block):
        if re.search(separator, block[end:assignment.start()]):
            fields.clear()
        name = assignment[1] or assignment[2]
        fields[name] = re.findall(r'''["']([^"'\n]*)["']''', assignment[3])
        command = fields.get("command")
        if command and extract_stdio_args_from_command(command + fields.get("args", [])) is not None:
            return True
        end = assignment.end()
    return False


def extract_fenced_stdio_snippets(markdown, source, default_host=None, default_setup=""):
    snippets = []
    default_blocks = set(extract_fenced_blocks_with_lang(default_setup))
    for lang, block in extract_fenced_blocks_with_lang(markdown):
        in_default_setup = (lang, block) in default_blocks
        if lang in {"bash", "sh"}:
            joined = re.sub(r"\\\n\s*", " ", block)
            for line in joined.splitlines():
                stripped = line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                lexer = shlex.shlex(stripped, posix=True)
                lexer.whitespace_split = True
                tokens = []
                try:
                    tokens.extend(lexer)
                except ValueError as exc:
                    if extract_stdio_args_from_command(tokens) is not None:
                        raise AssertionError(f"malformed fenced-{lang} stdio snippet in {source}: {exc}") from None
                    continue
                parsed = extract_stdio_args_from_command(tokens, default_host=default_host)
                if parsed is not None:
                    args, host = parsed
                    snippets.append({
                        "source": source,
                        "kind": "fenced-bash",
                        "host": host,
                        "args": args,
                        "expect_read_only": (
                            in_default_setup
                            and tokens[:3] in (["claude", "mcp", "add"], ["codex", "mcp", "add"])
                            and tokens[tokens.index("--") - 1] == "obsidian"
                        ),
                        "expect_tour": (tokens == ["obsidian-mcp"] or "--tour" in args),
                    })
        elif lang in {"json", "jsonc"}:
            cleaned = block
            if lang == "jsonc":
                cleaned = re.sub(
                    r'"(?:[^"\\]|\\.)*"|//[^\n]*|/\*[\s\S]*?\*/',
                    lambda match: re.sub(r"[^\n]", " ", match[0]) if match[0].startswith("/") else match[0],
                    block,
                )
            try:
                data = json.loads(cleaned)
            except json.JSONDecodeError as exc:
                if is_stdio_config_candidate(lang, cleaned):
                    raise AssertionError(f"malformed fenced-{lang} stdio snippet in {source}: {exc}") from None
                continue
            if not isinstance(data, dict):
                continue
            mcp_servers = data.get("mcpServers")
            if isinstance(mcp_servers, dict):
                for name, srv in mcp_servers.items():
                    if isinstance(srv, dict) and isinstance(srv.get("command"), str) and isinstance(srv.get("args", []), list):
                        cmd = [srv["command"], *[str(a) for a in srv.get("args", [])]]
                        parsed = extract_stdio_args_from_command(cmd, default_host=default_host)
                        if parsed is not None:
                            args, host = parsed
                            snippets.append({
                                "source": source,
                                "kind": f"fenced-{lang}",
                                "host": host,
                                "args": args,
                                "expect_read_only": in_default_setup and name == "obsidian",
                                "expect_tour": False,
                            })
            mcp = data.get("mcp")
            if isinstance(mcp, dict):
                for name, srv in mcp.items():
                    if isinstance(srv, dict) and isinstance(srv.get("command"), list):
                        cmd = [str(a) for a in srv["command"]]
                        parsed = extract_stdio_args_from_command(cmd, default_host="opencode")
                        if parsed is not None:
                            args, host = parsed
                            snippets.append({
                                "source": source,
                                "kind": f"fenced-{lang}",
                                "host": host or "opencode",
                                "args": args,
                                "expect_read_only": in_default_setup and name == "obsidian",
                                "expect_tour": False,
                            })
        elif lang == "toml":
            try:
                data = tomllib.loads(block)
            except tomllib.TOMLDecodeError as exc:
                if is_stdio_config_candidate(lang, block):
                    raise AssertionError(f"malformed fenced-{lang} stdio snippet in {source}: {exc}") from None
                continue
            mcp_servers = data.get("mcp_servers")
            if isinstance(mcp_servers, dict):
                for name, srv in mcp_servers.items():
                    if isinstance(srv, dict) and isinstance(srv.get("command"), str) and isinstance(srv.get("args", []), list):
                        cmd = [srv["command"], *[str(a) for a in srv.get("args", [])]]
                        parsed = extract_stdio_args_from_command(cmd, default_host="codex")
                        if parsed is not None:
                            args, host = parsed
                            snippets.append({
                                "source": source,
                                "kind": "fenced-toml",
                                "host": host or "codex",
                                "args": args,
                                "expect_read_only": in_default_setup and name == "obsidian",
                                "expect_tour": False,
                            })
    return snippets


def extract_inline_stdio_snippets(section_md, source, host=None, allow_flag_only=True):
    snippets = []
    prose = strip_fenced_blocks(section_md)
    for raw in re.findall(r"`([^`\n]+)`", prose):
        normalized = re.sub(r"<[^>]+>", "/absolute/path/to/placeholder", raw.strip())
        if normalized.startswith('"') and '", "' in normalized:
            try:
                arr = json.loads(f"[{normalized}]")
            except json.JSONDecodeError:
                arr = None
            if isinstance(arr, list) and arr and all(isinstance(x, str) for x in arr) and arr[0].startswith("-"):
                snippets.append({
                    "source": source,
                    "kind": "inline-json-args",
                    "host": host,
                    "args": arr,
                    "expect_tour": False,
                })
                continue
        try:
            tokens = shlex.split(normalized)
        except ValueError:
            continue
        if not tokens:
            continue
        parsed = extract_stdio_args_from_command(tokens, default_host=host)
        if parsed is not None:
            args, detected_host = parsed
            snippets.append({
                "source": source,
                "kind": "inline-cmd",
                "host": detected_host,
                "args": args,
                "expect_tour": (tokens == ["obsidian-mcp"] or "--tour" in args),
            })
        elif allow_flag_only and tokens[0].startswith("-") and not any(tok.endswith(",") for tok in tokens):
            snippets.append({
                "source": source,
                "kind": "inline-flags",
                "host": host,
                "args": tokens,
                "expect_tour": False,
            })
    return snippets


def resolve_arg_placeholders(args, vault_dir, repo_dir):
    resolved = []
    prev_flag = None
    for arg in args:
        val = arg
        if prev_flag in {"--vault", "-v"} and arg in {"/absolute/path/to/vault", "/path/to/vault", "/absolute/path/to/placeholder"}:
            val = str(vault_dir)
        elif prev_flag == "--repo-root" and arg in {"/absolute/path/to/placeholder", "/absolute/path/to/repository", "/path/to/repo"}:
            val = str(repo_dir)
        resolved.append(val)
        prev_flag = arg if arg.startswith("-") and "=" not in arg else None
    return resolved


def parse_args_batch(cases):
    node_script = """
import { readFileSync } from "node:fs";
import { pathToFileURL } from "node:url";

const mod = await import(pathToFileURL(process.env.STDIO_MODULE).href);
const cases = JSON.parse(readFileSync(0, "utf8"));
const results = cases.map(({ args, vaultDir }) => {
  try {
    const cli = mod.parseCliArgs(args);
    if (cli.help) {
      return { ok: true, cli, tour: false, validatedDailyPath: null };
    }
    const tour = mod.shouldLaunchTour({ cli, env: {}, isTTY: true });
    const validatedDailyPath = cli.dailyPath !== undefined ? mod.validateDailyPath(cli.dailyPath, vaultDir) : null;
    return { ok: true, cli, tour, validatedDailyPath };
  } catch (error) {
    return { ok: false, error: error instanceof Error ? error.message : String(error) };
  }
});
process.stdout.write(JSON.stringify(results));
"""
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", node_script],
        input=json.dumps(cases),
        env={**os.environ, "STDIO_MODULE": str(stdio_module)},
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, f"stdio parser runner failed ({proc.returncode}): {proc.stderr}"
    return json.loads(proc.stdout)


root_readme = (root / "README.md").read_text()
claude_readme = (root / "integrations/claude/README.md").read_text()
codex_readme = (root / "integrations/codex/README.md").read_text()
opencode_readme = (root / "integrations/opencode/README.md").read_text()

install_npm_section = extract_section(root_readme, r"^(##)\s+Install from npm\b")
install_npm_pre_update = re.split(r"^###\s+Update\b", install_npm_section, maxsplit=1, flags=re.MULTILINE)[0]
build_cfg_section = extract_section(root_readme, r"^(##)\s+Build and configure\b")
claude_stdio_section = extract_section(claude_readme, r"^(###)\s+1\.\s+Stdio\b")
codex_stdio_section = extract_section(codex_readme, r"^(##)\s+Local stdio server\b")
opencode_stdio_section = extract_section(opencode_readme, r"^(###)\s+Local stdio server\b")
opencode_auth_section = extract_section(opencode_readme, r"^(##)\s+Scoped Host Authorization\b")

snippets = []
snippets.extend(extract_fenced_stdio_snippets(root_readme, "README.md", default_setup=install_npm_pre_update))
snippets.extend(extract_inline_stdio_snippets(install_npm_pre_update, "README.md", allow_flag_only=True))
snippets.extend(extract_inline_stdio_snippets(build_cfg_section, "README.md", allow_flag_only=False))

claude_fenced = extract_fenced_stdio_snippets(
    claude_readme, "integrations/claude/README.md", default_host="claude", default_setup=claude_stdio_section,
)
claude_inline = extract_inline_stdio_snippets(claude_stdio_section, "integrations/claude/README.md", host="claude", allow_flag_only=True)
snippets.extend(claude_fenced)
snippets.extend(claude_inline)

codex_fenced = extract_fenced_stdio_snippets(
    codex_readme, "integrations/codex/README.md", default_host="codex", default_setup=codex_stdio_section,
)
codex_inline = extract_inline_stdio_snippets(codex_stdio_section, "integrations/codex/README.md", host="codex", allow_flag_only=True)
snippets.extend(codex_fenced)
snippets.extend(codex_inline)

opencode_fenced = extract_fenced_stdio_snippets(
    opencode_readme, "integrations/opencode/README.md", default_host="opencode", default_setup=opencode_stdio_section,
)
opencode_inline = (
    extract_inline_stdio_snippets(opencode_stdio_section, "integrations/opencode/README.md", host="opencode", allow_flag_only=True)
    + extract_inline_stdio_snippets(opencode_auth_section, "integrations/opencode/README.md", host="opencode", allow_flag_only=True)
)
snippets.extend(opencode_fenced)
snippets.extend(opencode_inline)

# Ensure all three host guides and the root README contribute stdio commands/flags.
hosts_with_fenced = {s["host"] for s in snippets if s["host"] and s["kind"].startswith("fenced-")}
assert {"claude", "codex", "opencode"} <= hosts_with_fenced, f"missing fenced stdio commands for host(s): {hosts_with_fenced}"
assert claude_fenced or "../../README.md#install-from-npm" in claude_stdio_section, "claude guide missing stdio snippet or root link"
assert codex_fenced or "../../README.md#install-from-npm" in codex_stdio_section, "codex guide missing stdio snippet or root link"
assert opencode_fenced, "opencode guide missing fenced stdio command"

sources_present = {s["source"] for s in snippets}
for required_source in (
    "README.md",
    "integrations/claude/README.md",
    "integrations/codex/README.md",
    "integrations/opencode/README.md",
):
    assert required_source in sources_present, f"no stdio snippets extracted from {required_source}"

all_tokens = {tok for s in snippets for tok in s["args"]}
for required_flag in ("--help", "--tour", "--vault", "--read", "--write", "--daily-path", "--repo-root"):
    assert required_flag in all_tokens, f"expected documented flag {required_flag} was not extracted"

with tempfile.TemporaryDirectory() as td:
    tpath = Path(td).resolve()
    vault_dir = tpath / "vault"
    (vault_dir / "Daily").mkdir(parents=True)
    repo_dir = tpath / "repo"
    repo_dir.mkdir()

    cases = [
        {"args": resolve_arg_placeholders(s["args"], vault_dir, repo_dir), "vaultDir": str(vault_dir)}
        for s in snippets
    ]
    results = parse_args_batch(cases)
    for snippet, case, res in zip(snippets, cases, results):
        args = case["args"]
        assert res["ok"], f"stdio doc snippet failed in {snippet['source']} ({snippet['kind']}): {args!r} -> {res.get('error')}"
        cli = res["cli"]
        if snippet.get("expect_read_only"):
            assert cli["read"] and not cli["write"], f"expected read-only default stdio snippet in {snippet['source']} ({snippet['kind']}): {args!r}"
        expect_help = ("--help" in args or "-h" in args)
        assert cli["help"] is expect_help, f"help mismatch for {args!r}: {cli}"
        if expect_help:
            continue
        assert cli["read"] is ("--read" in args), f"read mismatch for {args!r}: {cli}"
        assert cli["write"] is ("--write" in args), f"write mismatch for {args!r}: {cli}"
        assert cli["tour"] is ("--tour" in args), f"tour mismatch for {args!r}: {cli}"
        assert cli["serve"] is ("--serve" in args or "--stdio" in args), f"serve mismatch for {args!r}: {cli}"
        if "--vault" in args or "-v" in args:
            assert cli.get("vault") == str(vault_dir), f"vault mismatch for {args!r}: {cli}"
        if "--daily-path" in args:
            assert res["validatedDailyPath"] == "Daily/", f"dailyPath mismatch for {args!r}: {res}"
        if "--repo-root" in args:
            assert cli.get("repoRoots") == [str(repo_dir)], f"repoRoots mismatch for {args!r}: {cli}"
        if snippet["expect_tour"]:
            assert res["tour"] is True, f"expected tour launch for {args!r}: {res}"
        elif cli["read"] or cli["write"] or cli.get("vault") or cli.get("dailyPath") or cli.get("repoRoots"):
            assert res["tour"] is False, f"expected headless launch for {args!r}: {res}"

    # Self-test: npx bash, TOML, and JSONC stdio blocks parse cleanly, and unknown/renamed flags fail.
    positive_samples = [
        extract_fenced_stdio_snippets(
            "```bash\nclaude mcp add -s user obsidian -- npx -y @nhangen/obsidian-mcp --vault /path/to/vault --daily-path Daily/ --write --repo-root /path/to/repo\n```\n",
            "synthetic-claude",
            default_host="claude",
        ),
        extract_fenced_stdio_snippets(
            '```toml\n[mcp_servers.obsidian]\ncommand = "npx"\nargs = ["-y", "@nhangen/obsidian-mcp", "--vault", "/path/to/vault", "--read"]\n```\n',
            "synthetic-codex",
            default_host="codex",
        ),
        extract_fenced_stdio_snippets(
            '```jsonc\n{\n  // stdio entry\n  "mcp": {"obsidian": {"type": "local", "command": ["npx", "-y", "@nhangen/obsidian-mcp", "--vault", "/path/to/vault", "--read"]}}\n}\n```\n',
            "synthetic-opencode",
            default_host="opencode",
        ),
    ]
    for group in positive_samples:
        assert len(group) == 1, f"expected 1 synthetic positive snippet, got {group}"
    pos_flat = [group[0] for group in positive_samples]
    pos_cases = [{"args": resolve_arg_placeholders(s["args"], vault_dir, repo_dir), "vaultDir": str(vault_dir)} for s in pos_flat]
    pos_results = parse_args_batch(pos_cases)
    assert pos_results[0]["ok"] and pos_results[0]["cli"]["write"] is True and pos_results[0]["validatedDailyPath"] == "Daily/"
    assert pos_results[0]["cli"]["repoRoots"] == [str(repo_dir)] and pos_results[0]["cli"]["vault"] == str(vault_dir)
    assert pos_results[1]["ok"] and pos_results[1]["cli"]["read"] is True and pos_results[1]["cli"]["vault"] == str(vault_dir)
    assert pos_results[2]["ok"] and pos_results[2]["cli"]["read"] is True and pos_results[2]["cli"]["vault"] == str(vault_dir)

    negative_samples = [
        extract_fenced_stdio_snippets(
            "```bash\nnpx -y @nhangen/obsidian-mcp --vault /path/to/vault --read-only\n```\n",
            "synthetic-bad-bash",
        ),
        extract_fenced_stdio_snippets(
            '```json\n{"mcpServers": {"obsidian": {"command": "npx", "args": ["-y", "@nhangen/obsidian-mcp", "--vault-dir", "/path/to/vault"]}}}\n```\n',
            "synthetic-bad-json",
        ),
        extract_inline_stdio_snippets(
            "Add `--repo-dir <absolute path>` to the server command.\n",
            "synthetic-bad-inline",
            allow_flag_only=True,
        ),
    ]
    for group in negative_samples:
        assert len(group) == 1, f"expected 1 synthetic negative snippet, got {group}"
    neg_cases = [{"args": resolve_arg_placeholders(group[0]["args"], vault_dir, repo_dir), "vaultDir": str(vault_dir)} for group in negative_samples]
    neg_results = parse_args_batch(neg_cases)
    for group, res in zip(negative_samples, neg_results):
        assert not res["ok"], f"unknown/renamed flag unexpectedly succeeded for {group[0]}: {res}"
        assert "unrecognized argument:" in res["error"], f"unexpected error for {group[0]}: {res}"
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
