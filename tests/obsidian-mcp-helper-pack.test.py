"""Pack verification for the shell-capture-parser helper vendor.

Build artifacts are produced into temporary isolated directories for the
determinism checks and into the explicit vendor path for the packable
state. No release is installed and no packaging writes inside the
repository output tree.
"""

import hashlib
import json
from pathlib import Path
import platform
import shutil
import stat
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
CLIENT = ROOT / "packages/client"
VENDOR = CLIENT / "vendor/shell-capture-parser"
BUILDER = ROOT / "scripts/build-shell-capture-parser.py"
PACKER = ROOT / "scripts/pack-obsidian-mcp-client.py"
ARTIFACTS = (
    "shell-capture-parser-darwin-amd64",
    "shell-capture-parser-darwin-arm64",
    "shell-capture-parser-linux-amd64",
    "shell-capture-parser-linux-arm64",
)


def load_module(source: Path, name: str) -> types.ModuleType:
    module = types.ModuleType(name)
    module.__file__ = str(source)
    exec(compile(source.read_bytes(), str(source), "exec"), module.__dict__)
    return module


def build_to(path: Path) -> None:
    result = subprocess.run(
        [sys.executable, str(BUILDER), "--output", str(path)],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise AssertionError(
            f"builder failed: {result.returncode} {result.stdout} {result.stderr}"
        )


class HelperVendorStateTest(unittest.TestCase):
    def test_vendor_artifacts_and_provenance_exist(self):
        provenance = json.loads((VENDOR / "BUILD-PROVENANCE.json").read_bytes())
        self.assertEqual(provenance["formatVersion"], 1)
        self.assertEqual(provenance["module"]["version"], "v3.11.0")
        self.assertEqual(
            {entry["path"] for entry in provenance["build"]["platforms"]},
            set(ARTIFACTS),
        )
        for artifact in ARTIFACTS:
            contents = (VENDOR / artifact).read_bytes()
            pinned = next(
                entry
                for entry in provenance["build"]["platforms"]
                if entry["path"] == artifact
            )
            self.assertEqual(hashlib.sha256(contents).hexdigest(), pinned["sha256"])
            self.assertEqual(len(contents), pinned["size"])

    def test_local_artifact_classifies_the_reference_command(self):
        command = json.dumps(
            {"schema": "shell-capture-parser@1", "command": "git commit -m x"}
        )
        system = platform.system().lower()
        machine = platform.machine().lower()
        machine = {"x86_64": "amd64", "aarch64": "arm64"}.get(machine, machine)
        native = subprocess.run(
            [str(VENDOR / f"shell-capture-parser-{system}-{machine}")],
            input=command,
            capture_output=True,
            text=True,
        )
        self.assertEqual(native.returncode, 0, native.stderr)
        self.assertEqual(
            json.loads(native.stdout),
            {
                "schema": "shell-capture-parser@1",
                "status": "analyze",
                "flags": ["GIT_COMMIT_SIMPLE"],
            },
        )


class HelperBuildDeterminismTest(unittest.TestCase):
    def test_rebuilds_are_byte_identical(self):
        with tempfile.TemporaryDirectory(prefix="helper-build-first-") as first_dir:
            with tempfile.TemporaryDirectory(
                prefix="helper-build-second-"
            ) as second_dir:
                first = Path(first_dir)
                second = Path(second_dir)
                build_to(first / "out")
                build_to(second / "out")
                self.assertEqual(
                    (first / "out" / "BUILD-PROVENANCE.json").read_bytes(),
                    (second / "out" / "BUILD-PROVENANCE.json").read_bytes(),
                )
                for artifact in ARTIFACTS:
                    self.assertEqual(
                        (first / "out" / artifact).read_bytes(),
                        (second / "out" / artifact).read_bytes(),
                        artifact,
                    )
                    self.assertEqual(
                        (first / "out" / artifact).read_bytes(),
                        (VENDOR / artifact).read_bytes(),
                        f"vendored {artifact} is not the source's rebuild",
                    )
                    self.assertTrue(stat.S_IMODE(
                        (first / "out" / artifact).stat().st_mode
                    ) == 0o755)

    def test_built_artifact_licenses_are_present(self):
        with tempfile.TemporaryDirectory(prefix="helper-build-license-") as license_dir:
            directory = Path(license_dir)
            build_to(directory / "out")
            for license_name in ("LICENSE-mvdan-sh.txt", "LICENSE-go-runtime.txt"):
                contents = (directory / "out" / license_name).read_bytes()
                self.assertGreater(len(contents), 0, license_name)

    def test_builder_toolchain_license_url_formatting(self):
        builder = load_module(BUILDER, "builder_under_test")
        with mock.patch.object(builder, "go_setting", return_value="/nonexistent"):
            with self.assertRaises(ValueError) as ctx:
                builder.toolchain_license_bytes("go1.27.3")
            self.assertIn(
                "https://raw.githubusercontent.com/golang/go/go1.27.3/LICENSE",
                str(ctx.exception),
            )
            self.assertNotIn("gogo1.27.3", str(ctx.exception))

    def test_builder_does_not_create_output_dir_on_version_mismatch(self):
        builder = load_module(BUILDER, "builder_under_test")
        with tempfile.TemporaryDirectory(prefix="builder-test-") as temp_dir:
            out_dir = Path(temp_dir) / "staging"
            with mock.patch.object(builder, "go_setting", return_value="go9.99.9"):
                with mock.patch(
                    "sys.argv",
                    ["build-shell-capture-parser.py", "--output", str(out_dir)],
                ):
                    with self.assertRaises(ValueError) as ctx:
                        builder.main()
                    self.assertIn("unexpected Go toolchain version", str(ctx.exception))
                    self.assertFalse(
                        out_dir.exists(),
                        "output directory should not be created if version check fails",
                    )

    def test_builder_does_not_create_output_dir_on_dependency_failure(self):
        builder = load_module(BUILDER, "builder_under_test")
        with tempfile.TemporaryDirectory(prefix="builder-test-") as temp_dir:
            out_dir = Path(temp_dir) / "staging"
            module_cache = Path(temp_dir).resolve() / "modcache"
            (module_cache / f"{builder.MODULE}@{builder.MODULE_VERSION}").parent.mkdir(
                parents=True
            )
            settings = {
                "GOVERSION": builder.EXPECTED_GOVERSION,
                "GOMODCACHE": str(module_cache),
            }
            with mock.patch.object(
                builder, "go_setting", side_effect=settings.__getitem__
            ), mock.patch.object(
                builder,
                "verify_dependency_checksums",
                side_effect=ValueError("fixture dependency failure"),
            ), mock.patch(
                "sys.argv",
                ["build-shell-capture-parser.py", "--output", str(out_dir)],
            ):
                with self.assertRaises(ValueError) as ctx:
                    builder.main()
            self.assertIn("fixture dependency failure", str(ctx.exception))
            self.assertFalse(out_dir.exists())


class PackerHelperValidationTest(unittest.TestCase):
    def load_packer(self):
        return load_module(PACKER, "packer_under_test")

    def files_from_vendor(self, packer):
        files = {}
        for relative in packer.FILES:
            path = CLIENT / relative
            files[relative] = path.read_bytes()
        return files

    def test_helper_vendor_entries_allowlisted_as_executables(self):
        packer = self.load_packer()
        for artifact in ARTIFACTS:
            vendor = f"vendor/shell-capture-parser/{artifact}"
            self.assertIn(vendor, packer.FILES)
            self.assertIn(vendor, packer.EXECUTABLES)
        for license_name in ("LICENSE-go-runtime.txt", "LICENSE-mvdan-sh.txt"):
            self.assertIn(f"vendor/shell-capture-parser/{license_name}", packer.FILES)
            self.assertNotIn(
                f"vendor/shell-capture-parser/{license_name}",
                packer.EXECUTABLES,
            )

    def test_validation_accepts_the_built_vendor(self):
        packer = self.load_packer()
        files = self.files_from_vendor(packer)
        packer.validate_helper_vendor(files)

    def test_rejects_stale_helper_source(self):
        packer = self.load_packer()
        files = self.files_from_vendor(packer)
        provenance = json.loads(files["vendor/shell-capture-parser/BUILD-PROVENANCE.json"])
        provenance["source"]["main.go"] = "0" * 64
        files["vendor/shell-capture-parser/BUILD-PROVENANCE.json"] = (
            json.dumps(provenance, indent=2, sort_keys=True) + "\n"
        ).encode()
        with self.assertRaisesRegex(ValueError, "stale|changed"):
            packer.validate_helper_vendor(files)

    def test_rejects_missing_artifact(self):
        packer = self.load_packer()
        files = self.files_from_vendor(packer)
        del files["vendor/shell-capture-parser/shell-capture-parser-linux-arm64"]
        with self.assertRaisesRegex(ValueError, "missing helper artifact"):
            packer.validate_helper_vendor(files)

    def test_rejects_artifact_mismatch(self):
        packer = self.load_packer()
        files = self.files_from_vendor(packer)
        path = "vendor/shell-capture-parser/shell-capture-parser-darwin-amd64"
        contents = bytearray(files[path])
        contents[20] ^= 0xFF
        files[path] = bytes(contents)
        with self.assertRaisesRegex(ValueError, "does not match its provenance"):
            packer.validate_helper_vendor(files)

    def test_rejects_platform_magic_mismatch(self):
        packer = self.load_packer()
        files = self.files_from_vendor(packer)
        path = "vendor/shell-capture-parser/shell-capture-parser-linux-amd64"
        contents = packer.MACHO_MAGIC + files[path][len(packer.ELF_MAGIC):]
        files[path] = contents
        provenance = json.loads(files["vendor/shell-capture-parser/BUILD-PROVENANCE.json"])
        for entry in provenance["build"]["platforms"]:
            if entry["path"] == "shell-capture-parser-linux-amd64":
                entry["sha256"] = hashlib.sha256(contents).hexdigest()
                entry["size"] = len(contents)
        files["vendor/shell-capture-parser/BUILD-PROVENANCE.json"] = (
            json.dumps(provenance, indent=2, sort_keys=True) + "\n"
        ).encode()
        with self.assertRaisesRegex(ValueError, "binary magic"):
            packer.validate_helper_vendor(files)

    def forged_provenance(self, files, change):
        key = "vendor/shell-capture-parser/BUILD-PROVENANCE.json"
        provenance = json.loads(files[key])
        change(provenance)
        files[key] = (json.dumps(provenance, indent=2, sort_keys=True) + "\n").encode()

    def test_rejects_wrong_architecture_in_a_platform_slot(self):
        packer = self.load_packer()
        files = self.files_from_vendor(packer)
        path = "vendor/shell-capture-parser/shell-capture-parser-linux-arm64"
        contents = files["vendor/shell-capture-parser/shell-capture-parser-linux-amd64"]
        files[path] = contents

        def change(provenance):
            for entry in provenance["build"]["platforms"]:
                if entry["path"] == "shell-capture-parser-linux-arm64":
                    entry["sha256"] = hashlib.sha256(contents).hexdigest()
                    entry["size"] = len(contents)

        self.forged_provenance(files, change)
        with self.assertRaisesRegex(ValueError, "wrong CPU type"):
            packer.validate_helper_vendor(files)

    def test_rejects_mislabeled_platform_entry(self):
        packer = self.load_packer()
        files = self.files_from_vendor(packer)

        def change(provenance):
            provenance["build"]["platforms"][0]["goarch"] = "arm64"

        self.forged_provenance(files, change)
        with self.assertRaisesRegex(ValueError, "mislabels platform"):
            packer.validate_helper_vendor(files)

    def test_rejects_repeated_platform_path_valid_then_forged(self):
        packer = self.load_packer()
        files = self.files_from_vendor(packer)

        def change(provenance):
            platforms = provenance["build"]["platforms"]
            platforms.append(dict(platforms[0], sha256="0" * 64))

        self.forged_provenance(files, change)
        with self.assertRaisesRegex(ValueError, "repeated platform path"):
            packer.validate_helper_vendor(files)

    def test_rejects_repeated_platform_path_forged_then_valid(self):
        packer = self.load_packer()
        files = self.files_from_vendor(packer)

        def change(provenance):
            platforms = provenance["build"]["platforms"]
            platforms.insert(0, dict(platforms[-1], sha256="0" * 64))

        self.forged_provenance(files, change)
        with self.assertRaisesRegex(ValueError, "repeated platform path"):
            packer.validate_helper_vendor(files)

    def test_rejects_repeated_license_path_valid_then_forged(self):
        packer = self.load_packer()
        files = self.files_from_vendor(packer)

        def change(provenance):
            licenses = provenance["licenses"]
            licenses.append(dict(licenses[0], sha256="0" * 64))

        self.forged_provenance(files, change)
        with self.assertRaisesRegex(ValueError, "repeated license path"):
            packer.validate_helper_vendor(files)

    def test_rejects_repeated_license_path_forged_then_valid(self):
        packer = self.load_packer()
        files = self.files_from_vendor(packer)

        def change(provenance):
            licenses = provenance["licenses"]
            licenses.insert(0, dict(licenses[-1], sha256="0" * 64))

        self.forged_provenance(files, change)
        with self.assertRaisesRegex(ValueError, "repeated license path"):
            packer.validate_helper_vendor(files)

    def test_rejects_forged_toolchain_and_go_sum(self):
        packer = self.load_packer()
        for field, value, message in (
            ("toolchain", {"goVersion": "go1.26.0"}, "does not pin go"),
            (
                "module",
                {
                    "name": packer.HELPER_MODULE,
                    "version": packer.HELPER_MODULE_VERSION,
                    "goSum": "forged",
                },
                "goSum does not match",
            ),
        ):
            files = self.files_from_vendor(packer)
            self.forged_provenance(files, lambda doc: doc.update({field: value}))
            with self.assertRaisesRegex(ValueError, message):
                packer.validate_helper_vendor(files)

    def test_rejects_symlink_sources(self):
        packer = self.load_packer()
        with tempfile.TemporaryDirectory(prefix="helper-pack-symlink-") as directory:
            target = Path(directory) / "target.txt"
            target.write_bytes(b"fixture")
            link = Path(directory) / "link.txt"
            link.symlink_to(target)
            with self.assertRaisesRegex(ValueError, "regular file"):
                packer.regular_file_bytes(link, "fixture link")

    def test_release_inventory_carries_helper_files_with_modes(self):
        packer = self.load_packer()
        files = self.files_from_vendor(packer)
        manifest = json.loads((CLIENT / "manifest.json").read_bytes())
        manifest["pinnedServer"] = {
            "release": "fixture",
            "contractVersion": 1,
            "contractSha256": "0" * 64,
            "sourceCommit": "f" * 40,
        }
        manifest["bundledServer"] = {
            "sha256": "a" * 64,
            "sourceCommit": "f" * 40,
            "sourceTreeDirty": False,
        }
        files["manifest.json"] = (json.dumps(manifest, indent=2) + "\n").encode()
        files["release.json"] = packer.release_metadata(files)
        inventory = json.loads(files["release.json"])["files"]
        entries = {item["path"]: item for item in inventory}
        for artifact in ARTIFACTS:
            vendor = f"vendor/shell-capture-parser/{artifact}"
            self.assertEqual(entries[vendor]["mode"], 0o755)
            self.assertEqual(entries[vendor]["sha256"], hashlib.sha256(files[vendor]).hexdigest())
        self.assertEqual(entries["vendor/shell-capture-parser/BUILD-PROVENANCE.json"]["mode"], 0o644)

    def test_cli_refuses_malformed_pack_metadata(self):
        with tempfile.TemporaryDirectory(prefix="helper-pack-metadata-") as directory:
            root = Path(directory)
            fixture = root / "repo"
            (fixture / "scripts").mkdir(parents=True)
            shutil.copy2(PACKER, fixture / "scripts")
            client = fixture / "packages/client"
            shutil.copytree(CLIENT, client)
            shutil.copytree(ROOT / "helpers", fixture / "helpers")
            for name in ("contract.json", "LICENSE"):
                shutil.copy2(ROOT / name, fixture)
            dist = fixture / "dist"
            (dist / "bundle").mkdir(parents=True)
            stdio = b"export {};\n"
            (dist / "bundle/stdio.mjs").write_bytes(stdio)
            (dist / "stdio-build-provenance.json").write_text(
                json.dumps({
                    "sha256": hashlib.sha256(stdio).hexdigest(),
                    "sourceCommit": "f" * 40,
                    "sourceTreeDirty": False,
                }),
                encoding="utf-8",
            )

            def pack(output):
                return subprocess.run(
                    [sys.executable, str(fixture / "scripts" / PACKER.name), "--output", str(output)],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )

            baseline = root / "baseline"
            result = pack(baseline)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((baseline / "release.json").is_file())

            manifest = client / "manifest.json"
            provenance = client / "vendor/shell-capture-parser/BUILD-PROVENANCE.json"
            cases = (
                (manifest, None, [], "manifest.json must be a JSON object"),
                (manifest, "readBridge", [], "manifest.json must carry a readBridge object"),
                (manifest, "commitCapture", [], "manifest.json must carry a commitCapture object"),
                (provenance, None, [], "BUILD-PROVENANCE.json must be a JSON object"),
                (provenance, "module", [], "BUILD-PROVENANCE.json must carry a module object"),
                (provenance, "toolchain", [], "BUILD-PROVENANCE.json must carry a toolchain object"),
                (provenance, "build", [], "BUILD-PROVENANCE.json must carry a build object"),
                (provenance, "licenses", [None], "BUILD-PROVENANCE.json must carry a licenses array of objects"),
                (provenance, "licenses", [{"path": []}], "BUILD-PROVENANCE.json must carry a licenses array of objects"),
            )
            output = root / "rejected-bundle"
            for path, field, value, diagnostic in cases:
                with self.subTest(file=path.name, field=field, value=value):
                    original = path.read_bytes()
                    document = json.loads(original)
                    if field is None:
                        document = value
                    else:
                        document[field] = value
                    try:
                        path.write_text(json.dumps(document), encoding="utf-8")
                        result = pack(output)
                    finally:
                        path.write_bytes(original)
                    self.assertEqual(result.returncode, 64, result.stderr)
                    self.assertIn(diagnostic, result.stderr)
                    self.assertNotIn("Traceback", result.stderr)
                    self.assertFalse(output.exists())

    def test_cli_refuses_repeated_keys_and_paths_and_writes_no_release_metadata(self):
        with tempfile.TemporaryDirectory(prefix="helper-pack-repeated-") as directory:
            root = Path(directory)
            fixture = root / "repo"
            (fixture / "scripts").mkdir(parents=True)
            shutil.copy2(PACKER, fixture / "scripts")
            client = fixture / "packages/client"
            shutil.copytree(CLIENT, client)
            shutil.copytree(ROOT / "helpers", fixture / "helpers")
            for name in ("contract.json", "LICENSE"):
                shutil.copy2(ROOT / name, fixture)
            dist = fixture / "dist"
            (dist / "bundle").mkdir(parents=True)
            stdio = b"export {};\n"
            (dist / "bundle/stdio.mjs").write_bytes(stdio)
            (dist / "stdio-build-provenance.json").write_text(
                json.dumps({
                    "sha256": hashlib.sha256(stdio).hexdigest(),
                    "sourceCommit": "f" * 40,
                    "sourceTreeDirty": False,
                }),
                encoding="utf-8",
            )

            def pack(output):
                return subprocess.run(
                    [sys.executable, str(fixture / "scripts" / PACKER.name), "--output", str(output)],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )

            baseline = root / "baseline"
            result = pack(baseline)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((baseline / "release.json").is_file())

            provenance = client / "vendor/shell-capture-parser/BUILD-PROVENANCE.json"
            original = provenance.read_bytes()
            document = json.loads(original)
            document["build"]["platforms"].append(dict(document["build"]["platforms"][0]))
            provenance.write_text(json.dumps(document), encoding="utf-8")
            try:
                output = root / "rejected-bundle"
                result = pack(output)
            finally:
                provenance.write_bytes(original)
            self.assertEqual(result.returncode, 64, result.stderr)
            self.assertIn("repeated platform path", result.stderr)
            self.assertNotIn("Traceback", result.stderr)
            self.assertFalse(output.exists())

            document = json.loads(original)
            document["licenses"].append(dict(document["licenses"][0]))
            provenance.write_text(json.dumps(document), encoding="utf-8")
            try:
                output = root / "rejected-bundle-licenses"
                result = pack(output)
            finally:
                provenance.write_bytes(original)
            self.assertEqual(result.returncode, 64, result.stderr)
            self.assertIn("repeated license path", result.stderr)
            self.assertNotIn("Traceback", result.stderr)
            self.assertFalse(output.exists())

            output = root / "rejected-bundle-keys"
            provenance.write_bytes(original.replace(b'{', b'{"licenses": [{"path": "evil"}],', 1))
            result = pack(output)
            self.assertEqual(result.returncode, 64, result.stderr)
            self.assertIn(
                "BUILD-PROVENANCE.json is not valid JSON: repeated JSON key", result.stderr
            )
            self.assertNotIn("Traceback", result.stderr)
            self.assertFalse(output.exists())
            provenance.write_bytes(original)

            output = root / "rejected-bundle-bridge-keys"
            bridge = client / "vendor/mcp-remote-read/provenance.json"
            original = bridge.read_bytes()
            changed = original.replace(b'{', b'{"package": "evil",', 1)
            bridge.write_bytes(changed)
            old_pin, new_pin = (hashlib.sha256(data).hexdigest() for data in (original, changed))
            for name in ("manifest.json", "catalog.json"):
                text = (client / name).read_text(encoding="utf-8")
                self.assertIn(old_pin, text)
                (client / name).write_text(text.replace(old_pin, new_pin), encoding="utf-8")
            result = pack(output)
            self.assertEqual(result.returncode, 64, result.stderr)
            self.assertIn(
                "mcp-remote-read/provenance.json is not valid JSON: repeated JSON key",
                result.stderr,
            )
            self.assertNotIn("Traceback", result.stderr)
            self.assertFalse(output.exists())

    def test_read_json_object_validates_mapping_shape(self):
        packer = self.load_packer()
        self.assertEqual(
            packer.read_json_object(b'{"key": "value"}', "test"),
            {"key": "value"},
        )
        with self.assertRaisesRegex(ValueError, "test must be a JSON object"):
            packer.read_json_object(b"[]", "test")
        with self.assertRaisesRegex(ValueError, "test must be a JSON object"):
            packer.read_json_object(b'"string"', "test")
        with self.assertRaisesRegex(ValueError, "test is not valid JSON"):
            packer.read_json_object(b"not json", "test")
        with self.assertRaisesRegex(ValueError, "repeated JSON key"):
            packer.read_json_object(b'{"a": {"b": 1, "b": 2}}', "test")

    def test_server_reference_rejects_non_mapping_inputs(self):
        packer = self.load_packer()
        with self.assertRaisesRegex(
            ValueError, "catalog input must be a JSON object"
        ):
            packer.server_reference([], b"{}")
        with self.assertRaisesRegex(
            ValueError, "contract input must be a JSON object"
        ):
            packer.server_reference({}, b"[]")
        with self.assertRaisesRegex(
            ValueError, "contract input is not valid JSON"
        ):
            packer.server_reference({}, b"not json")

    def server_reference_inputs(self, contract: bytes) -> dict:
        return {
            "contract": {
                "repository": "nhangen/obsidian-mcp",
                "sha256": hashlib.sha256(contract).hexdigest(),
                "contractVersion": 1,
                "commit": "abc",
            },
            "release": {
                "tag": "mcp-v1.0.0",
                "url": "https://github.com/nhangen/obsidian-mcp/releases/tag/mcp-v1.0.0",
                "sourceCommit": "abc",
                "asset": {
                    "name": "nhangen-obsidian-mcp-1.0.0.tgz",
                    "url": "https://github.com/nhangen/obsidian-mcp/releases/download/mcp-v1.0.0/nhangen-obsidian-mcp-1.0.0.tgz",
                },
                "metadata": {
                    "name": "nhangen-obsidian-mcp-1.0.0.release.json",
                    "url": "https://github.com/nhangen/obsidian-mcp/releases/download/mcp-v1.0.0/nhangen-obsidian-mcp-1.0.0.release.json",
                },
            },
        }

    def test_server_reference_accepts_the_live_catalog(self):
        # CI downloads the release by these names before the client suite runs.
        packer = self.load_packer()
        catalog = json.loads(packer.CATALOG.read_text())
        contract = (ROOT / "contract.json").read_bytes()
        self.assertEqual(
            packer.server_reference(catalog, contract)["release"],
            catalog["release"]["tag"],
        )

    def test_server_reference_rejects_nested_non_mapping_shapes(self):
        packer = self.load_packer()
        contract = b'{"contractVersion": 1}'
        valid = self.server_reference_inputs(contract)
        self.assertEqual(
            packer.server_reference(valid, contract)["release"], "mcp-v1.0.0"
        )
        for key, value in (
            ("contract", []),
            ("contract", "x"),
            ("release", []),
            ("release", "x"),
        ):
            with self.subTest(key=key, value=value):
                catalog = self.server_reference_inputs(contract)
                catalog[key] = value
                with self.assertRaises(ValueError):
                    packer.server_reference(catalog, contract)

    def test_server_reference_names_missing_tag_and_urls(self):
        packer = self.load_packer()
        contract = b'{"contractVersion": 1}'
        for path, message in (
            (("tag",), "release tag is missing"),
            (("url",), "release.url does not match"),
            (("asset", "url"), "release.asset.url does not match"),
            (("metadata", "url"), "release.metadata.url does not match"),
        ):
            with self.subTest(path=path):
                catalog = self.server_reference_inputs(contract)
                parent = catalog["release"]
                for key in path[:-1]:
                    parent = parent[key]
                del parent[path[-1]]
                with self.assertRaisesRegex(ValueError, message):
                    packer.server_reference(catalog, contract)

    def test_server_reference_requires_exact_release_names(self):
        packer = self.load_packer()
        contract = b'{"contractVersion": 1}'
        base = "https://github.com/nhangen/obsidian-mcp/releases/download/mcp-v1.0.0"
        for field, name in (
            ("asset", "nhangen-obsidian-mcp-1.0.00.tgz"),
            ("asset", "nhangen-obsidian-mcp-11.0.0.tgz"),
            ("asset", "nhangen-obsidian-mcp-1.0.0.release.json"),
            ("metadata", "nhangen-obsidian-mcp-1.0.0-rc.1.release.json"),
            ("metadata", "nhangen-obsidian-mcp-1.0.0.tgz"),
        ):
            with self.subTest(field=field, name=name):
                catalog = self.server_reference_inputs(contract)
                catalog["release"][field] = {"name": name, "url": f"{base}/{name}"}
                with self.assertRaisesRegex(
                    ValueError, f"release.{field}.name does not match"
                ):
                    packer.server_reference(catalog, contract)

    def test_server_reference_rejects_non_mapping_release_entries(self):
        packer = self.load_packer()
        contract = b'{"contractVersion": 1}'
        for field in ("asset", "metadata"):
            for value in ([], None):
                with self.subTest(field=field, value=value):
                    catalog = self.server_reference_inputs(contract)
                    catalog["release"][field] = value
                    with self.assertRaisesRegex(
                        ValueError, f"release.{field} must be a JSON object"
                    ):
                        packer.server_reference(catalog, contract)

    def test_server_reference_rejects_hash_matched_non_mapping_contract(self):
        packer = self.load_packer()
        contract = b"[]"
        catalog = self.server_reference_inputs(contract)
        with self.assertRaisesRegex(
            ValueError, "contract input must be a JSON object"
        ):
            packer.server_reference(catalog, contract)

    def test_server_reference_reports_missing_pin_fields(self):
        packer = self.load_packer()
        contract = b"{}"
        catalog = self.server_reference_inputs(contract)
        del catalog["contract"]["contractVersion"]
        with self.assertRaisesRegex(
            ValueError, "catalog contract version is missing"
        ):
            packer.server_reference(catalog, contract)

        catalog = self.server_reference_inputs(contract)
        catalog["contract"]["contractVersion"] = None
        del catalog["contract"]["commit"]
        del catalog["release"]["sourceCommit"]
        with self.assertRaisesRegex(
            ValueError, "catalog contract commit is missing"
        ):
            packer.server_reference(catalog, contract)

    def test_read_json_object_rejects_non_utf8_bytes(self):
        packer = self.load_packer()
        with self.assertRaisesRegex(ValueError, "test is not valid JSON"):
            packer.read_json_object(b"\x80abc", "test")

    def test_read_json_object_rejects_unparseable_extremes(self):
        packer = self.load_packer()
        for data in (b"[" * 200000 + b"]" * 200000, b"9" * 5000):
            with self.subTest(size=len(data)):
                with self.assertRaisesRegex(ValueError, "test is not valid JSON"):
                    packer.read_json_object(data, "test")


if __name__ == "__main__":
    unittest.main()
