#!/usr/bin/env python3
"""Copy the allowlisted portable Obsidian MCP client bundle."""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import re
import stat
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "packages/client"
CATALOG = ROOT / "packages/client/catalog.json"
CONTRACT = ROOT / "contract.json"
EXIT_FAILURE = 64
FILES = (
    "README.md",
    "manifest.json",
    "bin/obsidian-mcp-read",
    "bin/obsidian-mcp-write",
    "bin/obsidian-mcp-server",
    "bin/obsidian-mcp-commit-event",
    "bin/obsidian-mcp-capture-commit",
    "bin/obsidian-mcp-client-install",
    "bin/obsidian-mcp-native",
    "bin/obsidian-mcp-managed-export",
    "hosts/codex-capture.md",
    "lib/launch-profile.sh",
    "lib/verify-read-bridge.py",
    "examples/profiles.env.example",
    "vendor/shell-capture-parser/BUILD-PROVENANCE.json",
    "vendor/shell-capture-parser/LICENSE-go-runtime.txt",
    "vendor/shell-capture-parser/LICENSE-mvdan-sh.txt",
    "vendor/shell-capture-parser/shell-capture-parser-darwin-amd64",
    "vendor/shell-capture-parser/shell-capture-parser-darwin-arm64",
    "vendor/shell-capture-parser/shell-capture-parser-linux-amd64",
    "vendor/shell-capture-parser/shell-capture-parser-linux-arm64",
)
EXECUTABLES = {
    "bin/obsidian-mcp-read",
    "bin/obsidian-mcp-write",
    "bin/obsidian-mcp-server",
    "bin/obsidian-mcp-commit-event",
    "bin/obsidian-mcp-capture-commit",
    "bin/obsidian-mcp-client-install",
    "bin/obsidian-mcp-native",
    "bin/obsidian-mcp-managed-export",
    "lib/launch-profile.sh",
    "vendor/mcp-remote-read/xdg-open",
    "vendor/mcp-remote-read/mcp-remote-read.mjs",
    "vendor/shell-capture-parser/shell-capture-parser-darwin-amd64",
    "vendor/shell-capture-parser/shell-capture-parser-darwin-arm64",
    "vendor/shell-capture-parser/shell-capture-parser-linux-amd64",
    "vendor/shell-capture-parser/shell-capture-parser-linux-arm64",
    "server/stdio.mjs",
    "server/helpers/keeper",
    "server/helpers/commit-meta.sh",
}
HELPER_VENDOR = "vendor/shell-capture-parser"
HELPER_SOURCE = ROOT / "helpers/shell-capture-parser"
HELPER_PROVENANCE = f"{HELPER_VENDOR}/BUILD-PROVENANCE.json"
HELPER_MODULE = "mvdan.cc/sh/v3"
HELPER_MODULE_VERSION = "v3.11.0"
HELPER_SOURCE_FILES = ("main.go", "main_test.go", "go.mod", "go.sum")
HELPER_PLATFORMS = (
    ("darwin", "amd64"),
    ("darwin", "arm64"),
    ("linux", "amd64"),
    ("linux", "arm64"),
)
MACHO_MAGIC = b"\xcf\xfa\xed\xfe"
ELF_MAGIC = b"\x7fELF"
HELPER_GO_VERSION = "go1.27.3"
HELPER_CPU_FIELDS = {
    ("darwin", "amd64"): (4, 4, 0x01000007),
    ("darwin", "arm64"): (4, 4, 0x0100000C),
    ("linux", "amd64"): (18, 2, 62),
    ("linux", "arm64"): (18, 2, 183),
}


def fail(message: str) -> None:
    raise ValueError(message)


class ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        self.print_usage(sys.stderr)
        fail(message)


def regular_file_bytes(path: Path, label: str) -> bytes:
    try:
        item = path.lstat()
    except OSError as error:
        fail(f"cannot inspect {label}: {error.strerror}")
    if not stat.S_ISREG(item.st_mode) or item.st_nlink != 1:
        fail(f"{label} is not a private regular file")
    return path.read_bytes()


SERVER_HELPERS = (
    "keeper",
    "commit-meta.sh",
    "lib/allowlist-validate.sh",
    "lib/commit-capture-parse.sh",
    "lib/dedup-scan.sh",
    "lib/note-hash.sh",
    "lib/resolve-config.sh",
    "lib/vault-index.sh",
)


UNBUNDLED_IMPORT = re.compile(
    rb"""^\s*(?:import|export)\b[^;]*?\bfrom\s*["'](?!node:)|^\s*import\s*["'](?!node:)""",
    re.MULTILINE,
)


def bundled_server_bytes(
    path: Path,
    *,
    source_dir: Path | None = None,
    unbundled_path: Path | None = None,
) -> bytes:
    contents = regular_file_bytes(path, "bundled server")
    if UNBUNDLED_IMPORT.search(contents):
        fail(f"{path} is not a self-contained bundle; run npm run build")
    bundle_mtime = path.lstat().st_mtime_ns
    candidates: list[Path] = []
    if unbundled_path is not None and unbundled_path.exists():
        candidates.append(unbundled_path)
    if source_dir is not None and source_dir.is_dir():
        candidates.extend(sorted(source_dir.glob("*.mjs")))
    for candidate in candidates:
        try:
            candidate_stat = candidate.lstat()
        except OSError:
            continue
        if candidate_stat.st_mtime_ns > bundle_mtime:
            fail(f"{path} is stale relative to {candidate}; run npm run build")
    return contents


def read_json_object(data: bytes, label: str) -> dict:
    try:
        value = json.loads(data)
    except (ValueError, RecursionError):
        fail(f"{label} is not valid JSON")
    if not isinstance(value, dict):
        fail(f"{label} must be a JSON object")
    return value


def bundled_server_provenance(contents: bytes) -> dict:
    path = ROOT / "dist/stdio-build-provenance.json"
    label = "bundled server build provenance"
    provenance = read_json_object(regular_file_bytes(path, label), label)
    commit = provenance.get("sourceCommit")
    if (
        set(provenance) != {"sha256", "sourceCommit", "sourceTreeDirty"}
        or not isinstance(commit, str)
        or not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", commit)
        or not isinstance(provenance.get("sourceTreeDirty"), bool)
    ):
        fail(f"{label} is invalid")
    if provenance.get("sha256") != hashlib.sha256(contents).hexdigest():
        fail("bundled server does not match build provenance; run npm run build")
    return provenance


def server_reference(catalog: dict, contract_bytes: bytes) -> dict[str, str]:
    if not isinstance(catalog, dict):
        fail("catalog input must be a JSON object")
    contract = read_json_object(contract_bytes, "contract input")
    contract_pin = (
        catalog.get("contract")
        if isinstance(catalog.get("contract"), dict)
        else {}
    )
    release = (
        catalog.get("release")
        if isinstance(catalog.get("release"), dict)
        else {}
    )
    actual_sha256 = hashlib.sha256(contract_bytes).hexdigest()
    if contract_pin.get("sha256") != actual_sha256:
        fail("catalog contract hash does not match contract bytes")
    if "contractVersion" not in contract_pin:
        fail("catalog contract version is missing")
    if "commit" not in contract_pin:
        fail("catalog contract commit is missing")
    if contract_pin.get("contractVersion") != contract.get("contractVersion"):
        fail("catalog contract version does not match contract")
    if release.get("sourceCommit") != contract_pin.get("commit"):
        fail("catalog release source commit does not match contract pin")
    tag = release.get("tag")
    if not isinstance(tag, str) or not tag:
        fail("catalog release tag is missing")
    if not tag.startswith("mcp-v"):
        fail(f"catalog release.tag must start with 'mcp-v': {tag!r}")
    version = tag.removeprefix("mcp-v")
    if not version:
        fail(f"catalog release.tag is missing a version suffix: {tag!r}")
    release_url = release.get("url")
    if not isinstance(release_url, str) or not release_url.endswith(
        f"/releases/tag/{tag}"
    ):
        fail(
            f"catalog release.url does not match release.tag {tag!r}: "
            f"{release_url!r}"
        )
    for field, suffix in (("asset", "tgz"), ("metadata", "release.json")):
        entry = release.get(field)
        if not isinstance(entry, dict):
            fail(f"catalog release.{field} must be a JSON object")
        name = entry.get("name")
        expected_name = f"nhangen-obsidian-mcp-{version}.{suffix}"
        if name != expected_name:
            fail(
                f"catalog release.{field}.name does not match release.tag "
                f"{tag!r}: expected {expected_name!r}, got {name!r}"
            )
        url = entry.get("url")
        if not isinstance(url, str) or not url.endswith(
            f"/releases/download/{tag}/{name}"
        ):
            fail(
                f"catalog release.{field}.url does not match release.tag "
                f"{tag!r} and {field}.name {name!r}: {url!r}"
            )
    return {
        "release": tag,
        "contractVersion": contract_pin["contractVersion"],
        "contractSha256": actual_sha256,
        "sourceCommit": contract_pin["commit"],
    }


def validate_helper_vendor(files: dict[str, bytes]) -> dict:
    """Validate vendored shell-capture-parser artifacts against live helper
    sources before packing, rejecting stale sources, missing artifacts,
    symlinks (by refusal of non-regular-nlink-1 bytes), and mismatches."""
    if HELPER_PROVENANCE not in files:
        fail(f"bundle is missing {HELPER_PROVENANCE}")
    provenance = read_json_object(files[HELPER_PROVENANCE], HELPER_PROVENANCE)
    if provenance.get("formatVersion") != 1:
        fail("helper provenance formatVersion is missing")
    if provenance.get("helper") != "shell-capture-parser":
        fail("helper provenance names a different helper")
    module = provenance.get("module", {})
    if not isinstance(module, dict):
        fail(f"{HELPER_PROVENANCE} must carry a module object")
    if (
        module.get("name") != HELPER_MODULE
        or module.get("version") != HELPER_MODULE_VERSION
    ):
        fail(
            f"helper provenance does not pin {HELPER_MODULE} "
            f"{HELPER_MODULE_VERSION}"
        )
    toolchain = provenance.get("toolchain", {})
    if not isinstance(toolchain, dict):
        fail(f"{HELPER_PROVENANCE} must carry a toolchain object")
    if toolchain.get("goVersion") != HELPER_GO_VERSION:
        fail(f"helper provenance does not pin {HELPER_GO_VERSION}")
    go_sum = regular_file_bytes(HELPER_SOURCE / "go.sum", "helper go.sum")
    if module.get("goSum") not in go_sum.decode().splitlines():
        fail("helper provenance goSum does not match go.sum")
    source = provenance.get("source")
    if not isinstance(source, dict) or set(source) != set(HELPER_SOURCE_FILES):
        fail("helper provenance does not carry the pinned helper sources")
    for relative, expected in sorted(source.items()):
        helper_file = HELPER_SOURCE / relative
        for parent in helper_file.absolute().parents:
            if ROOT not in parent.absolute().parents and parent.absolute() != ROOT.absolute():
                continue
            parent_item = parent.lstat()
            if stat.S_ISLNK(parent_item.st_mode):
                fail(f"helper source traverses a symbolic-link ancestor: {parent}")
            if not stat.S_ISDIR(parent_item.st_mode):
                fail(f"helper source traverses a non-directory ancestor: {parent}")
        actual = hashlib.sha256(
            regular_file_bytes(helper_file, f"helper source {relative}")
        ).hexdigest()
        if actual != expected:
            fail(
                f"helper source has changed since the pinned build: "
                f"{relative}; rebuild the helper before packing"
            )
    build = provenance.get("build", {})
    if not isinstance(build, dict):
        fail(f"{HELPER_PROVENANCE} must carry a build object")
    artifacts = build.get("platforms")
    if not isinstance(artifacts, list):
        fail("helper provenance does not list build platforms")
    listed = {}
    for artifact in artifacts:
        if (
            not isinstance(artifact, dict)
            or not isinstance(artifact.get("path"), str)
            or not isinstance(artifact.get("goos"), str)
            or not isinstance(artifact.get("goarch"), str)
        ):
            fail("helper provenance carries a malformed platform entry")
        if artifact["path"] != (
            f"shell-capture-parser-{artifact['goos']}-{artifact['goarch']}"
        ):
            fail(f"helper provenance mislabels platform: {artifact['path']}")
        listed[f"{HELPER_VENDOR}/{artifact['path']}"] = artifact
    expected_paths = {
        f"{HELPER_VENDOR}/shell-capture-parser-{goos}-{goarch}"
        for goos, goarch in HELPER_PLATFORMS
    }
    if set(listed) != expected_paths:
        fail("helper provenance platform artifacts do not match the allowlist")
    for platform_path, artifact in sorted(listed.items()):
        contents = files.get(platform_path)
        if contents is None:
            fail(f"bundle is missing helper artifact {platform_path}")
        if hashlib.sha256(contents).hexdigest() != artifact.get("sha256"):
            fail(f"helper artifact does not match its provenance: {platform_path}")
        if len(contents) != artifact.get("size"):
            fail(f"helper artifact size does not match provenance: {platform_path}")
        expected_magic = ELF_MAGIC if artifact["goos"] == "linux" else MACHO_MAGIC
        if not contents.startswith(expected_magic):
            fail(
                f"helper artifact does not carry the "
                f"{artifact['goos']} binary magic: {platform_path}"
            )
        offset, width, cpu = HELPER_CPU_FIELDS[
            (artifact["goos"], artifact["goarch"])
        ]
        if int.from_bytes(contents[offset : offset + width], "little") != cpu:
            fail(f"helper artifact has the wrong CPU type: {platform_path}")
    license_items = provenance.get("licenses", [])
    if (
        not isinstance(license_items, list)
        or not all(isinstance(item, dict) and isinstance(item.get("path"), str)
                   for item in license_items)
    ):
        fail(f"{HELPER_PROVENANCE} must carry a licenses array of objects")
    licenses = {
        f"{HELPER_VENDOR}/{item['path']}": item
        for item in license_items
    }
    expected_licenses = {
        f"{HELPER_VENDOR}/LICENSE-go-runtime.txt",
        f"{HELPER_VENDOR}/LICENSE-mvdan-sh.txt",
    }
    if set(licenses) != expected_licenses:
        fail("helper provenance does not list exactly the bundled licenses")
    for relative in sorted(expected_licenses):
        contents = files.get(relative)
        if contents is None:
            fail(f"bundle is missing helper license {relative}")
        if hashlib.sha256(contents).hexdigest() != licenses[relative].get("sha256"):
            fail(f"helper license does not match provenance: {relative}")
    return provenance


def source_files(catalog_path: Path, contract_path: Path) -> dict[str, bytes]:
    contract_bytes = regular_file_bytes(contract_path, "contract input")
    catalog = read_json_object(
        regular_file_bytes(catalog_path, "catalog input"), "catalog input"
    )
    files: dict[str, bytes] = {}
    for relative in FILES:
        path = SOURCE / relative
        files[relative] = regular_file_bytes(path, f"bundle source {relative}")
    manifest = read_json_object(files["manifest.json"], "manifest.json")
    verifier_path = SOURCE / "lib/verify-read-bridge.py"
    spec = importlib.util.spec_from_file_location("obsidian_read_bridge", verifier_path)
    verifier = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(verifier)
    bridge_pin = manifest.get("readBridge")
    if not isinstance(bridge_pin, dict):
        fail("manifest.json must carry a readBridge object")
    server = catalog.get("server")
    server_bridge = (
        server.get("readHttpBridge") if isinstance(server, dict) else None
    )
    if bridge_pin != server_bridge:
        fail("catalog read bridge pin does not match bundle")
    verified_vendor = verifier.verified_files(SOURCE, bridge_pin)
    for relative, contents in verified_vendor.items():
        if (
            regular_file_bytes(SOURCE / relative, f"bundle source {relative}")
            != contents
        ):
            fail(f"bundle source changed during verification: {relative}")
    files.update(verified_vendor)
    manifest["pinnedServer"] = server_reference(catalog, contract_bytes)
    files["contract.json"] = contract_bytes
    files["LICENSE"] = regular_file_bytes(ROOT / "LICENSE", "project license input")
    files["server/stdio.mjs"] = bundled_server_bytes(
        ROOT / "dist/bundle/stdio.mjs",
        source_dir=ROOT / "src",
        unbundled_path=ROOT / "dist/stdio.mjs",
    )
    manifest["bundledServer"] = bundled_server_provenance(files["server/stdio.mjs"])
    files["manifest.json"] = (json.dumps(manifest, indent=2) + "\n").encode()
    for relative in SERVER_HELPERS:
        files[f"server/helpers/{relative}"] = regular_file_bytes(
            ROOT / "helpers" / relative, f"server helper {relative}"
        )
    validate_helper_vendor(files)
    return files


def release_metadata(files: dict[str, bytes]) -> bytes:
    inventory = [
        {
            "mode": 0o755 if relative in EXECUTABLES else 0o644,
            "path": relative,
            "sha256": hashlib.sha256(contents).hexdigest(),
            "size": len(contents),
        }
        for relative, contents in sorted(files.items())
    ]
    inventory_bytes = json.dumps(
        inventory, sort_keys=True, separators=(",", ":")
    ).encode()
    release_id = hashlib.sha256(inventory_bytes).hexdigest()
    manifest = read_json_object(files["manifest.json"], "manifest.json")
    capture = manifest.get("commitCapture", {})
    if not isinstance(capture, dict):
        fail("manifest.json must carry a commitCapture object")
    read_bridge = manifest.get("readBridge")
    if not isinstance(read_bridge, dict):
        fail("manifest.json must carry a readBridge object")
    capture_defaults = {
        "automaticHistoricalBackfill": capture.get("automaticHistoricalBackfill"),
        "defaultActivated": capture.get("defaultActivated"),
    }
    if any(value is not False for value in capture_defaults.values()):
        fail("manifest commit capture defaults must be literal false")
    metadata = {
        "formatVersion": 1,
        "releaseId": release_id,
        "inventorySha256": release_id,
        "files": inventory,
        "pinnedServer": manifest["pinnedServer"],
        "bundledServer": manifest["bundledServer"],
        "readBridge": {
            "provenanceSha256": read_bridge["provenanceSha256"],
        },
        "captureDefaults": capture_defaults,
    }
    return (json.dumps(metadata, indent=2, sort_keys=True) + "\n").encode()


def validate_destination(output: Path) -> Path:
    resolved = output.expanduser().resolve()
    if resolved == ROOT or ROOT in resolved.parents:
        fail("output must be outside the repository")
    return resolved


def existing_bundle_matches(output: Path, files: dict[str, bytes]) -> bool:
    if not output.exists():
        return False
    if not output.is_dir() or output.is_symlink():
        fail("output exists but is not a directory")
    if stat.S_IMODE(output.stat().st_mode) != 0o755:
        fail("output exists but has incorrect directory permissions")
    for relative, contents in files.items():
        path = output / relative
        try:
            item = path.lstat()
        except OSError:
            fail("output exists but differs from this bundle")
        if (
            not stat.S_ISREG(item.st_mode)
            or item.st_nlink != 1
            or path.read_bytes() != contents
        ):
            fail("output exists but differs from this bundle")
        expected_mode = 0o755 if relative in EXECUTABLES else 0o644
        if stat.S_IMODE(path.stat().st_mode) != expected_mode:
            fail("output exists but has incorrect permissions")
    expected_entries = set(files)
    for relative in files:
        expected_entries.update(
            parent.as_posix()
            for parent in Path(relative).parents
            if parent != Path(".")
        )
    actual = set()
    for path in output.rglob("*"):
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            fail("output exists but contains unsafe entries")
        if path.is_dir() and stat.S_IMODE(path.stat().st_mode) != 0o755:
            fail("output exists but has incorrect directory permissions")
        actual.add(path.relative_to(output).as_posix())
    if actual != expected_entries:
        fail("output exists but contains unallowlisted files")
    return True


def write_bundle(output: Path, files: dict[str, bytes]) -> None:
    output.mkdir(parents=True, exist_ok=False)
    try:
        output.chmod(0o755)
        for relative, contents in files.items():
            path = output / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(contents)
            path.chmod(0o755 if relative in EXECUTABLES else 0o644)
        for path in output.rglob("*"):
            if path.is_dir():
                path.chmod(0o755)
    except OSError as error:
        fail(
            f"could not finish bundle at {output}: {error}; "
            f"incomplete bundle retained; remove {output} before retrying"
        )


def main() -> int:
    parser = ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--catalog", type=Path, default=CATALOG)
    parser.add_argument("--contract", type=Path, default=CONTRACT)
    args = parser.parse_args()
    files = source_files(args.catalog.resolve(), args.contract.resolve())
    files["release.json"] = release_metadata(files)
    release_sha256 = hashlib.sha256(files["release.json"]).hexdigest()
    output = validate_destination(args.output)
    if existing_bundle_matches(output, files):
        print(f"obsidian-mcp-client: up to date at {output}")
        print(f"obsidian-mcp-client: release.json sha256 {release_sha256}")
        return 0
    write_bundle(output, files)
    print(f"obsidian-mcp-client: packed {len(files)} files at {output}")
    print(f"obsidian-mcp-client: release.json sha256 {release_sha256}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (ValueError, OSError) as error:
        print(f"obsidian-mcp-client: {error}", file=sys.stderr)
        raise SystemExit(EXIT_FAILURE)
