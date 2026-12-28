#!/usr/bin/env python3
import base64
import hashlib
import hmac
import json
import os
import runpy
import select
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
IDENTITY = {
    "GIT_AUTHOR_NAME": "Test Author",
    "GIT_AUTHOR_EMAIL": "author@example.invalid",
    "GIT_COMMITTER_NAME": "Test Committer",
    "GIT_COMMITTER_EMAIL": "committer@example.invalid",
}


FAKE_BRIDGE = r"""#!/usr/bin/env python3
import json
import os
import subprocess
import sys
import time
from pathlib import Path

scenario = os.environ.get("FAKE_SCENARIO", "committed")
Path(os.environ["FAKE_STARTED"]).write_text("started")
Path(os.environ["FAKE_BRIDGE_PID"]).write_text(str(os.getpid()))

if scenario in ("exit-at-start", "exit-on-initialize", "killed-on-initialize"):
    sys.stderr.write(os.environ["FAKE_SECRET"])
    sys.stderr.flush()
    if scenario != "exit-at-start":
        sys.stdin.readline()
    if scenario == "killed-on-initialize":
        os.kill(os.getpid(), 9)
    sys.exit(64)

def send(value):
    sys.stdout.write(json.dumps(value, separators=(",", ":")) + "\n")
    sys.stdout.flush()

for line in sys.stdin:
    request = json.loads(line)
    with Path(os.environ["FAKE_REQUESTS"]).open("a") as handle:
        handle.write(request.get("method", "") + "\n")
    if request.get("method") == "initialize":
        if scenario.startswith("rejected-"):
            expired = "Access token expired at 2026-12-28T19:20:20Z. Retrying will not help. "
            message = {"rejected-expired": expired, "rejected-other": "Unauthorized ", "rejected-nontext": None}[scenario]
            if message is not None:
                body = {"jsonrpc":"2.0","id":None,"error":{"code":-32001,"message":message + os.environ["FAKE_SECRET"]}}
                message = "mcp-remote: Error POSTing to endpoint: " + json.dumps(body)
            send({"jsonrpc":"2.0","id":request["id"],"error":{"code":-32001,"message":message}})
            continue
        Path(os.environ["FAKE_INITIALIZE_PROTOCOL"]).write_text(request["params"]["protocolVersion"])
        result = {"protocolVersion":"2025-11-25","capabilities":{"tools":{}},"serverInfo":{"name":"claude-obsidian-mcp","version":os.environ["FAKE_VERSION"]}}
        if scenario == "protocol-mismatch":
            result["protocolVersion"] = "2026-07-28"
        elif scenario == "protocol-missing":
            result.pop("protocolVersion")
        elif scenario == "numeric-version":
            result["serverInfo"]["version"] = 9
        elif scenario == "tools-capability-missing":
            result["capabilities"] = {}
        elif scenario == "tools-capability-malformed":
            result["capabilities"]["tools"] = []
        if scenario == "no-server-info":
            result.pop("serverInfo")
        if scenario == "stdin-closed-after-initialize":
            os.close(0)
        send({"jsonrpc":"2.0","id":request["id"],"result":result})
        if scenario == "stdin-closed-after-initialize":
            os._exit(64)
    elif request.get("method") == "notifications/initialized":
        continue
    elif request.get("method") == "tools/list":
        if scenario == "exit-on-tools-list":
            sys.exit(64)
        if scenario == "stdin-closed-after-tools-list":
            os.close(0)
        if scenario == "stdout-closed-on-tools-list":
            os.close(1)
            time.sleep(60)
        properties = {name:{"type":"string"} for name in ("content","section","target_path","skip_if_hash","idempotency_key")}
        if scenario.startswith("without-"):
            properties.pop(scenario.removeprefix("without-"))
        if scenario == "incompatible-schema":
            properties["skip_if_hash"] = {"type":"integer"}
        tool = {"name":"obsidian_daily_append","inputSchema":{"type":"object","properties":properties}}
        required = {"requires-unsent": ["content", "workspace_id"], "requires-sent": ["content"], "required-malformed": "content", "required-nonstring": ["content", 5], "required-multiline": ["content", "a\nerror:FAKE"]}.get(scenario)
        if required is not None:
            tool["inputSchema"]["required"] = required
        if scenario == "extra-optional":
            properties["tags"] = {"type":"array"}
        if scenario == "unreadable-schema":
            tool["inputSchema"] = {"type":"object"}
        tools = {"no-tool": [], "duplicate-tool": [tool, tool], "tools-not-list": {}}.get(scenario, [tool])
        send({"jsonrpc":"2.0","id":request["id"],"result":{"tools":tools}})
        if scenario == "stdin-closed-after-tools-list":
            os._exit(64)
    elif request.get("method") == "tools/call":
        if scenario == "expired-at-append":
            message = "Access token expired at 2026-12-28T19:20:20Z. " + os.environ["FAKE_SECRET"]
            send({"jsonrpc":"2.0","id":request["id"],"error":{"code":-32001,"message":message}})
            continue
        arguments = request["params"]["arguments"]
        with Path(os.environ["FAKE_CALLS"]).open("a") as handle:
            handle.write(json.dumps(arguments, separators=(",", ":")) + "\n")
        target = arguments["target_path"]
        key = arguments["idempotency_key"]
        outcome = {"status":"committed","request_id":"fake-request","idempotency_key":key,"path":target,"affected_paths":[target],"warnings":[],"recovery":{"required":False,"action":""},"error_code":None,"retryable":False}
        is_error = False
        exit_after_send = False
        if scenario == "skipped":
            outcome["status"] = "skipped"
        elif scenario == "conflict":
            outcome.update(status="conflict", error_code="IDEMPOTENCY_CONFLICT")
            is_error = True
        elif scenario == "heading-conflict":
            outcome.update(status="conflict", error_code="CONFLICT", recovery={"required":True,"action":"untrusted-action-text"})
            is_error = True
        elif scenario == "partial":
            outcome.update(status="partial", error_code="PARTIAL", retryable=True, recovery={"required":True,"action":"untrusted-action-text"})
            is_error = True
        elif scenario == "failed":
            outcome.update(status="failed", error_code="WRITE_FAILED")
            is_error = True
        elif scenario == "contradictory":
            outcome["error_code"] = "WRITE_FAILED"
        elif scenario == "unexpected-outcome-field":
            outcome["detail"] = "uncontracted success detail"
        elif scenario == "unexpected-path":
            outcome["path"] = "Other/Note.md"
            outcome["affected_paths"] = ["Other/Note.md"]
        elif scenario == "unknown-error-code":
            outcome.update(status="failed", error_code="UNTRUSTED_CODE")
            is_error = True
        elif scenario == "invalid-unicode":
            outcome["request_id"] = "\ud800"
        elif scenario == "timeout-leader-exit":
            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
            Path(os.environ["FAKE_CHILD_PID"]).write_text(str(child.pid))
            sys.exit(0)
        elif scenario == "leader-exit-success-with-child":
            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
            Path(os.environ["FAKE_CHILD_PID"]).write_text(str(child.pid))
            exit_after_send = True
        elif scenario == "exit-after-dispatch":
            sys.exit(64)
        elif scenario == "malformed":
            sys.stderr.write(os.environ["FAKE_SECRET"])
            sys.stderr.flush()
            sys.stdout.write("not-json\n")
            sys.stdout.flush()
            continue
        elif scenario == "delayed-success":
            time.sleep(11)
        elif scenario == "permanent-stall":
            time.sleep(60)
        send({"jsonrpc":"2.0","id":request["id"],"result":{"content":[],"isError":is_error,"structuredContent":outcome}})
        if exit_after_send:
            sys.exit(0)
"""


class CaptureCommitTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        test_root = Path(os.environ["OBSIDIAN_MCP_CAPTURE_TEST_ROOT"])
        cls.default_bundle = test_root / "default-client"
        manifest = json.loads((cls.default_bundle / "manifest.json").read_text())
        pinned_release = manifest["pinnedServer"]["release"]
        assert pinned_release.startswith("mcp-v"), pinned_release
        cls.pinned_version = pinned_release.removeprefix("mcp-v")

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "-b", "codex/939-mcp-capture")
        (self.repo / "change.txt").write_text("change\n")
        self.git("add", "change.txt")
        env = self.environment(
            GIT_AUTHOR_DATE="2026-10-09T12:34:00-04:00",
            GIT_COMMITTER_DATE="2026-10-09T12:34:00-04:00",
        )
        self.git("commit", "-m", "fixture", env=env)
        self.commit = self.git("rev-parse", "HEAD").stdout.strip()
        self.git(
            "remote", "add", "origin", "git@github.com:example-owner/example-repo.git"
        )
        self.calls = self.root / "calls.jsonl"
        self.requests = self.root / "requests.txt"
        self.initialize_protocol_path = self.root / "initialize-protocol.txt"
        self.started = self.root / "started"
        self.child_pid = self.root / "child.pid"
        self.bridge_pid = self.root / "bridge.pid"
        self.bundle_counter = 0

    def tearDown(self):
        self.temp.cleanup()

    def environment(self, **updates):
        env = os.environ.copy()
        env.pop("OBSIDIAN_MCP_CAPTURE_BRIDGE_TIMEOUT_SECONDS", None)
        # The write launcher exits 64 on a malformed read profile before checking its endpoint.
        env.pop("OBSIDIAN_MCP_READ_CREDENTIAL_PROVIDER", None)
        env.update(IDENTITY)
        env.update(
            {"HOME": str(self.home), "GIT_CONFIG_NOSYSTEM": "1", "LC_ALL": "C.UTF-8"}
        )
        env.update(updates)
        return env

    def git(self, *arguments, env=None):
        return subprocess.run(
            ["git", "-C", str(self.repo), *arguments],
            env=env or self.environment(),
            check=True,
            capture_output=True,
            text=True,
        )

    def event(self, context=None, **updates):
        payload = {
            "schemaVersion": 1,
            "event": "git.commit",
            "outcome": "success",
            "repository": str(self.repo),
            "commit": self.commit,
            "context": context
            or [
                "Implemented the bounded capture consumer.",
                "Verified the packed production entry point.",
            ],
        }
        payload.update(updates)
        return payload

    def bundle(self):
        self.bundle_counter += 1
        destination = self.root / f"bundle-{self.bundle_counter}"
        shutil.copytree(self.default_bundle, destination)
        bridge = destination / "bin/obsidian-mcp-write"
        bridge.write_text(FAKE_BRIDGE)
        bridge.chmod(0o755)
        return destination

    def run_capture(
        self,
        payload=None,
        *,
        raw=None,
        scenario="committed",
        version=None,
        timeout=20,
        secret="",
        bridge_timeout=None,
        oversized_producer_output=False,
        contract_mutator=None,
    ):
        bundle = self.bundle()
        if contract_mutator is not None:
            contract_path = bundle / "contract.json"
            contract = json.loads(contract_path.read_text())
            contract_mutator(contract)
            contract_bytes = (json.dumps(contract, indent=2) + "\n").encode()
            contract_path.write_bytes(contract_bytes)
            manifest_path = bundle / "manifest.json"
            manifest = json.loads(manifest_path.read_text())
            manifest["pinnedServer"]["contractSha256"] = hashlib.sha256(
                contract_bytes
            ).hexdigest()
            manifest_path.write_text(json.dumps(manifest, indent=2) + "\n")
        if oversized_producer_output:
            producer = bundle / "bin/obsidian-mcp-commit-event"
            producer.write_text(
                "#!/usr/bin/env python3\nimport os\nos.write(1, b'x' * 131072)\n"
            )
            producer.chmod(0o755)
        env = self.environment(
            FAKE_SCENARIO=scenario,
            FAKE_STARTED=str(self.started),
            FAKE_CALLS=str(self.calls),
            FAKE_REQUESTS=str(self.requests),
            FAKE_INITIALIZE_PROTOCOL=str(self.initialize_protocol_path),
            FAKE_CHILD_PID=str(self.child_pid),
            FAKE_BRIDGE_PID=str(self.bridge_pid),
            FAKE_SECRET=secret,
        )
        env["FAKE_VERSION"] = version if version is not None else self.pinned_version
        if bridge_timeout is not None:
            env["OBSIDIAN_MCP_CAPTURE_BRIDGE_TIMEOUT_SECONDS"] = bridge_timeout
        input_text = (
            raw
            if raw is not None
            else json.dumps(payload if payload is not None else self.event())
        )
        return subprocess.run(
            [str(bundle / "bin/obsidian-mcp-capture-commit")],
            input=input_text,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )

    def assert_error(self, result, code, detail=None):
        self.assertEqual(result.returncode, 64, result.stderr)
        self.assertEqual(result.stdout, "")
        explanation = f"{detail}\n" if detail else ""
        self.assertEqual(result.stderr, f"error:{code}\n{explanation}")

    def failure_envelope(self, result):
        self.assertEqual(result.returncode, 64, result.stderr)
        self.assertEqual(result.stdout, "")
        return json.loads(result.stderr)

    def call_records(self):
        if not self.calls.exists():
            return []
        return [json.loads(line) for line in self.calls.read_text().splitlines()]

    def request_methods(self):
        if not self.requests.exists():
            return []
        return self.requests.read_text().splitlines()

    def initialize_protocol(self):
        if not self.initialize_protocol_path.exists():
            return None
        return self.initialize_protocol_path.read_text()

    def test_success_uses_canonical_target_and_stable_request(self):
        result = self.run_capture(self.event())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.initialize_protocol(), "2025-11-25")
        self.assertEqual(
            json.loads(result.stdout),
            {
                "status": "committed",
                "path": "Projects/Development/example-owner/example-repo/2026-10-09.md",
            },
        )
        call = self.call_records()[0]
        self.assertEqual(
            call["target_path"],
            "Projects/Development/example-owner/example-repo/2026-10-09.md",
        )
        self.assertEqual(call["section"], f"## 12:34 - {self.commit}")
        self.assertEqual(call["skip_if_hash"], self.commit)
        self.assertNotEqual(call["skip_if_hash"], self.commit[:8])
        self.assertIn('Branch: "codex/939-mcp-capture"', call["content"])
        self.assertIn("Implemented the bounded capture consumer.", call["content"])

    @unittest.skipUnless(os.environ.get("OBSIDIAN_MCP_TEST_RELEASE_SERVER"),
                         "requires the installed catalog-pinned server")
    def test_packed_capture_commits_to_the_published_server(self):
        vault = self.root / "vault"
        vault.mkdir()
        config = self.root / "obsidian.local.md"
        config.write_text(f"---\nvault_path: {vault}\ndaily_path: Daily/\n---\n")
        secret = os.urandom(32).hex()
        server_env = self.environment(
            OBSIDIAN_LOCAL_MD=str(config), MCP_HTTP_BIND="127.0.0.1", MCP_HTTP_PORT="0",
            MCP_HTTP_JWT_SECRET=secret, MCP_HTTP_JWT_ISSUER="pairing",
            MCP_HTTP_JWT_AUDIENCE="test", MCP_HTTP_ALLOWED_HOSTS="127.0.0.1",
            MCP_HTTP_ALLOWED_ORIGINS="https://capture.example",
        )
        server = subprocess.Popen(
            ["node", os.environ["OBSIDIAN_MCP_TEST_RELEASE_SERVER"]], env=server_env,
            cwd=self.root, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        try:
            ready, _, _ = select.select([server.stderr], [], [], 10)
            self.assertTrue(ready, "release server startup timed out")
            line = server.stderr.readline().decode().strip()
            self.assertRegex(line, r"^mcp-http-listening http://127\.0\.0\.1:\d+$")
            endpoint = line.split()[1] + "/mcp"

            def segment(data):
                return base64.urlsafe_b64encode(data).rstrip(b"=")

            header = segment(b'{"alg":"HS256","typ":"JWT"}')
            claims = segment(json.dumps(dict(iss="pairing", aud="test", sub="fixture",
                                             scope="vault:write", exp=int(time.time()) + 60)).encode())
            signed = header + b"." + claims
            signature = segment(hmac.digest(secret.encode(), signed, "sha256"))
            env = self.environment(
                OBSIDIAN_MCP_ALLOW_HTTP="1", OBSIDIAN_MCP_WRITE_ENDPOINT=endpoint,
                OBSIDIAN_MCP_WRITE_ORIGIN="https://capture.example",
                OBSIDIAN_MCP_WRITE_CREDENTIAL_PROVIDER="env",
                OBSIDIAN_MCP_WRITE_TOKEN_ENV="PAIRING_TOKEN",
                PAIRING_TOKEN=(signed + b"." + signature).decode(),
            )
            result = subprocess.run([str(self.default_bundle / "bin/obsidian-mcp-capture-commit")],
                                    input=json.dumps(self.event()), env=env, capture_output=True,
                                    text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            target = "Projects/Development/example-owner/example-repo/2026-10-09.md"
            self.assertEqual(json.loads(result.stdout), {"status": "committed", "path": target})
            note = (vault / target).read_text()
            self.assertIn(self.commit, note)
            self.assertIn("Verified the packed production entry point.", note)
        finally:
            server.kill()
            server.wait(timeout=5)
            server.stderr.close()

    def test_exact_replay_skip_is_reported_separately(self):
        result = self.run_capture(self.event(), scenario="skipped")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["status"], "skipped")

    def test_bundle_keeps_legacy_hash_interoperability_unproven(self):
        manifest = json.loads((self.default_bundle / "manifest.json").read_text())
        capture = manifest["commitCapture"]
        self.assertIs(capture["defaultActivated"], False)
        self.assertEqual(capture["legacyHashInteroperability"], "unproven")
        self.assertIs(capture["automaticHistoricalBackfill"], False)

    def test_changed_context_keeps_key_and_conflict_is_not_success(self):
        first = self.run_capture(self.event(["first context"]))
        self.assertEqual(first.returncode, 0, first.stderr)
        first_call = self.call_records()[-1]
        second = self.run_capture(self.event(["changed context"]), scenario="conflict")
        second_call = self.call_records()[-1]
        envelope = self.failure_envelope(second)
        self.assertEqual(envelope["status"], "conflict")
        self.assertEqual(envelope["error_code"], "IDEMPOTENCY_CONFLICT")
        self.assertTrue(envelope["manual_verification_required"])
        self.assertEqual(
            envelope["recovery"]["guidance"],
            "verify_existing_idempotency_record",
        )
        self.assertEqual(first_call["idempotency_key"], second_call["idempotency_key"])
        self.assertEqual(envelope["idempotency_key"], second_call["idempotency_key"])
        self.assertNotEqual(first_call["content"], second_call["content"])

    def test_heading_conflict_requires_note_identity_verification_not_an_idempotency_record(
        self,
    ):
        result = self.run_capture(self.event(), scenario="heading-conflict")
        envelope = self.failure_envelope(result)
        self.assertEqual(envelope["status"], "conflict")
        self.assertEqual(envelope["error_code"], "CONFLICT")
        self.assertEqual(envelope["path"], self.call_records()[0]["target_path"])
        self.assertEqual(envelope["affected_paths"], [envelope["path"]])
        self.assertFalse(envelope["retryable"])
        self.assertTrue(envelope["manual_verification_required"])
        self.assertEqual(
            envelope["recovery"],
            {
                "required": True,
                "guidance": "verify_existing_note_commit_identity",
            },
        )
        self.assertNotIn("untrusted-action-text", result.stderr + result.stdout)

    def test_repository_name_does_not_select_an_employer_specific_vault_path(self):
        self.git(
            "remote", "set-url", "origin", "git@github.com:altamira2/mtf-builder.git"
        )
        result = self.run_capture(self.event())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self.call_records()[0]["target_path"],
            "Projects/Development/altamira2/mtf-builder/2026-10-09.md",
        )

    def test_missing_failed_and_malformed_events_do_not_start_bridge(self):
        for raw in ("", "not-json", json.dumps(self.event(outcome="failure"))):
            with self.subTest(raw=raw[:20]):
                if self.started.exists():
                    self.started.unlink()
                result = self.run_capture(raw=raw)
                self.assertEqual(result.returncode, 64, result.stderr)
                self.assertFalse(self.started.exists())

    def test_producer_failure_cause_is_a_bounded_code(self):
        consumer = runpy.run_path(str(ROOT / "packages/client/bin/obsidian-mcp-capture-commit"))
        bundle = self.root / "cause-bundle"
        (bundle / "bin").mkdir(parents=True)
        producer = bundle / "bin/obsidian-mcp-commit-event"

        def failure(python=sys.executable):
            with self.assertRaises(consumer["CaptureError"]) as raised:
                consumer["run_producer"](bundle, {}, python)
            self.assertEqual(raised.exception.code, "EVENT_REJECTED")
            self.assertIsNone(raised.exception.detail)
            return raised.exception.cause

        for stderr, cause in (
            ("error:GIT_TIMEOUT\n", "GIT_TIMEOUT"),
            ("error:GIT_TIMEOUT", None),
            ("error:private text\n", None),
            ("error:" + "A" * 65 + "\n", None),
            ("", None),
        ):
            with self.subTest(stderr=stderr):
                producer.write_text(
                    f"import sys\nsys.stdin.read()\nsys.stderr.write({stderr!r})\nsys.exit(64)\n"
                )
                self.assertEqual(failure(), cause)
        self.assertEqual(failure(str(self.root / "missing-python")), "SPAWN_FAILED")

    def test_oversized_producer_output_is_bounded_before_bridge(self):
        result = self.run_capture(self.event(), oversized_producer_output=True)
        self.assert_error(result, "EVENT_REJECTED")
        self.assertFalse(self.started.exists())

    def test_missing_tool_is_refused_with_a_reason_before_write(self):
        result = self.run_capture(self.event(), scenario="no-tool")
        self.assertEqual(result.returncode, 64, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertEqual(
            result.stderr,
            "error:CAPABILITY_UNAVAILABLE\n"
            "The server must offer exactly one obsidian_daily_append tool.\n",
        )
        self.assertEqual(self.call_records(), [])

    def test_optional_extras_and_required_sent_fields_are_accepted(self):
        for scenario in ("extra-optional", "requires-sent"):
            with self.subTest(scenario=scenario):
                result = self.run_capture(self.event(), scenario=scenario)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout)["status"], "committed")

    def test_server_requiring_an_unsent_field_is_refused_before_write(self):
        for scenario, detail in (
            ("requires-unsent", "The server's obsidian_daily_append requires fields this client does not send: \"workspace_id\"."),
            ("required-multiline", "The server's obsidian_daily_append requires fields this client does not send: \"a\\nerror:FAKE\"."),
            ("required-nonstring", "The server has no readable obsidian_daily_append input schema."),
            ("required-malformed", "The server has no readable obsidian_daily_append input schema."),
        ):
            with self.subTest(scenario=scenario):
                self.calls.unlink(missing_ok=True)
                result = self.run_capture(self.event(), scenario=scenario)
                self.assertEqual(result.returncode, 64, result.stderr)
                self.assertEqual(result.stderr, f"error:CAPABILITY_UNAVAILABLE\n{detail}\n")
                self.assertEqual(self.call_records(), [])

    def test_every_sent_field_is_required_and_each_refusal_says_why(self):
        cases = [
            (f"without-{field}", f"The server's obsidian_daily_append must accept a string field named {field}.")
            for field in ("content", "target_path", "skip_if_hash", "section", "idempotency_key")
        ] + [
            ("unreadable-schema", "The server has no readable obsidian_daily_append input schema."),
            ("duplicate-tool", "The server must offer exactly one obsidian_daily_append tool."),
            ("tools-not-list", "The server did not return a list of tools."),
        ]
        for scenario, detail in cases:
            with self.subTest(scenario=scenario):
                result = self.run_capture(self.event(), scenario=scenario)
                self.assertEqual(result.returncode, 64, result.stderr)
                self.assertEqual(result.stderr, f"error:CAPABILITY_UNAVAILABLE\n{detail}\n")
                self.assertEqual(self.call_records(), [])

    def test_bundled_contract_fault_does_not_blame_the_server(self):
        result = self.run_capture(
            self.event(),
            contract_mutator=lambda contract: contract["tools"]["obsidian_daily_append"]
            ["inputSchema"]["properties"].pop("content"),
        )
        self.assertEqual(
            result.stderr,
            "error:CAPABILITY_UNAVAILABLE\n"
            "The bundled contract's obsidian_daily_append must accept a string field named content.\n",
        )

    def test_bundled_contract_without_the_tool_says_so(self):
        result = self.run_capture(
            self.event(),
            contract_mutator=lambda contract: contract["tools"].pop("obsidian_daily_append"),
        )
        self.assert_error(
            result,
            "CAPABILITY_UNAVAILABLE",
            "The bundled contract does not describe obsidian_daily_append.",
        )
        self.assertFalse(self.started.exists())

    def test_missing_server_info_is_accepted(self):
        result = self.run_capture(self.event(), scenario="no-server-info")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.call_records()), 1)

    def test_server_version_never_decides_acceptance(self):
        for version in ("0.0.1", "0.1.15", self.pinned_version, "99.0.0", "9.9.9-rc.1", "dev", ""):
            with self.subTest(version=version):
                self.calls.unlink(missing_ok=True)
                result = self.run_capture(self.event(), version=version)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(len(self.call_records()), 1)
        self.calls.unlink(missing_ok=True)
        result = self.run_capture(self.event(), scenario="numeric-version")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.call_records()), 1)

    def test_incompatible_tool_schema_names_the_missing_field(self):
        result = self.run_capture(self.event(), scenario="incompatible-schema")
        self.assertEqual(result.returncode, 64, result.stderr)
        self.assertEqual(
            result.stderr,
            "error:CAPABILITY_UNAVAILABLE\n"
            "The server's obsidian_daily_append must accept a string field named skip_if_hash.\n",
        )
        self.assertEqual(self.call_records(), [])

    def test_mismatched_initialize_protocol_stops_before_initialized_notification(self):
        result = self.run_capture(self.event(), scenario="protocol-mismatch")
        self.assert_error(
            result,
            "PROTOCOL_VERSION_MISMATCH",
            "The server did not accept MCP protocol 2025-11-25.",
        )
        self.assertEqual(self.request_methods(), ["initialize"])
        self.assertEqual(self.call_records(), [])

    def test_absent_initialize_protocol_stops_before_initialized_notification(self):
        result = self.run_capture(self.event(), scenario="protocol-missing")
        self.assert_error(
            result,
            "PROTOCOL_VERSION_MISMATCH",
            "The server did not accept MCP protocol 2025-11-25.",
        )
        self.assertEqual(self.request_methods(), ["initialize"])
        self.assertEqual(self.call_records(), [])

    def test_missing_tools_capability_stops_before_initialized_notification(self):
        result = self.run_capture(self.event(), scenario="tools-capability-missing")
        self.assert_error(result, "CAPABILITY_UNAVAILABLE", "The server does not offer tools.")
        self.assertEqual(self.request_methods(), ["initialize"])
        self.assertEqual(self.call_records(), [])

    def test_malformed_tools_capability_stops_before_initialized_notification(self):
        result = self.run_capture(self.event(), scenario="tools-capability-malformed")
        self.assert_error(result, "CAPABILITY_UNAVAILABLE", "The server does not offer tools.")
        self.assertEqual(self.request_methods(), ["initialize"])
        self.assertEqual(self.call_records(), [])

    def test_missing_or_malformed_http_matrix_stops_before_bridge(self):
        def missing_matrix(contract):
            contract["protocol"].pop("clientMatrix")

        def malformed_matrix(contract):
            contract["protocol"]["clientMatrix"] = [
                {
                    "protocolRevision": "2025-11-25",
                    "transport": "streamable-http",
                }
            ]

        for mutator in (missing_matrix, malformed_matrix):
            with self.subTest(mutator=mutator.__name__):
                result = self.run_capture(self.event(), contract_mutator=mutator)
                self.assert_error(result, "BUNDLE_INVALID")
                self.assertFalse(self.started.exists())
                self.assertEqual(self.request_methods(), [])

    def test_planned_or_unapproved_http_revision_stops_before_bridge(self):
        def planned_http(contract):
            for entry in contract["protocol"]["clientMatrix"]:
                if (
                    entry["protocolRevision"] == "2025-11-25"
                    and entry["transport"] == "streamable-http"
                ):
                    entry["status"] = "planned"

        def planned_stdio(contract):
            for entry in contract["protocol"]["clientMatrix"]:
                if (
                    entry["protocolRevision"] == "2025-11-25"
                    and entry["transport"] == "stdio"
                ):
                    entry["status"] = "planned"

        def missing_http_leg(contract):
            contract["protocol"]["clientMatrix"] = [
                entry
                for entry in contract["protocol"]["clientMatrix"]
                if not (
                    entry["protocolRevision"] == "2025-11-25"
                    and entry["transport"] == "streamable-http"
                )
            ]

        def missing_stdio_leg(contract):
            contract["protocol"]["clientMatrix"] = [
                entry
                for entry in contract["protocol"]["clientMatrix"]
                if not (
                    entry["protocolRevision"] == "2025-11-25"
                    and entry["transport"] == "stdio"
                )
            ]

        def absent_from_compatibility_revisions(contract):
            contract["protocol"]["compatibilityRevisions"] = []

        for mutator in (
            planned_http,
            planned_stdio,
            missing_http_leg,
            missing_stdio_leg,
            absent_from_compatibility_revisions,
        ):
            with self.subTest(mutator=mutator.__name__):
                result = self.run_capture(self.event(), contract_mutator=mutator)
                self.assert_error(
                    result,
                    "CAPABILITY_UNAVAILABLE",
                    "The bundled contract approves no protocol revision this client implements.",
                )
                self.assertFalse(self.started.exists())
                self.assertEqual(self.request_methods(), [])

    def test_partial_and_failed_outcomes_preserve_safe_recovery_evidence(self):
        partial = self.failure_envelope(
            self.run_capture(self.event(), scenario="partial")
        )
        call = self.call_records()[-1]
        self.assertEqual(partial["status"], "partial")
        self.assertEqual(partial["error_code"], "PARTIAL")
        self.assertTrue(partial["retryable"])
        self.assertTrue(partial["recovery"]["required"])
        self.assertTrue(partial["manual_verification_required"])
        self.assertEqual(partial["affected_paths"], [call["target_path"]])
        self.assertEqual(partial["idempotency_key"], call["idempotency_key"])
        self.assertEqual(
            partial["recovery"]["guidance"],
            "verify_authoritative_path_then_retry_same_key",
        )
        self.assertEqual(set(partial["recovery"]), {"required", "guidance"})
        self.assertNotIn("untrusted-action-text", json.dumps(partial))

        failed = self.failure_envelope(
            self.run_capture(self.event(), scenario="failed")
        )
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["error_code"], "WRITE_FAILED")
        self.assertFalse(failed["retryable"])
        self.assertEqual(failed["recovery"]["guidance"], "inspect_failure_before_retry")

    def test_invalid_post_dispatch_outcomes_are_ambiguous_not_success(self):
        for scenario in (
            "contradictory",
            "unexpected-outcome-field",
            "unexpected-path",
            "unknown-error-code",
            "invalid-unicode",
        ):
            with self.subTest(scenario=scenario):
                result = self.run_capture(self.event(), scenario=scenario)
                envelope = self.failure_envelope(result)
                call = self.call_records()[-1]
                self.assertEqual(envelope["status"], "ambiguous")
                self.assertEqual(envelope["error_code"], "OUTCOME_UNKNOWN")
                self.assertTrue(envelope["manual_verification_required"])
                self.assertEqual(envelope["idempotency_key"], call["idempotency_key"])
                self.assertEqual(envelope["path"], call["target_path"])
                self.assertEqual(
                    envelope["recovery"]["guidance"],
                    "verify_authoritative_path_then_retry_same_key",
                )

    def test_production_default_allows_write_longer_than_old_deadline(self):
        started = time.monotonic()
        result = self.run_capture(self.event(), scenario="delayed-success", timeout=20)
        elapsed = time.monotonic() - started
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertGreaterEqual(elapsed, 10.5)
        self.assertEqual(json.loads(result.stdout)["status"], "committed")

    def test_timeout_override_is_strictly_bounded(self):
        for value in ("0", "301", "1.5", "slow"):
            with self.subTest(value=value):
                if self.started.exists():
                    self.started.unlink()
                result = self.run_capture(self.event(), bridge_timeout=value)
                self.assert_error(result, "CONFIG_INVALID")
                self.assertFalse(self.started.exists())

    def test_timeout_kills_descendant_after_bridge_leader_exits(self):
        result = self.run_capture(
            self.event(),
            scenario="timeout-leader-exit",
            bridge_timeout="1",
            timeout=10,
        )
        envelope = self.failure_envelope(result)
        self.assertEqual(envelope["status"], "ambiguous")
        self.assertEqual(envelope["client_error"], "BRIDGE_TIMEOUT")
        self.assertFalse(envelope["retryable"])
        self.assertTrue(envelope["manual_verification_required"])
        call = self.call_records()[-1]
        self.assertEqual(envelope["idempotency_key"], call["idempotency_key"])
        self.assertEqual(envelope["path"], call["target_path"])
        self.assertEqual(
            envelope["recovery"]["guidance"],
            "verify_authoritative_path_then_retry_same_key",
        )
        child_pid = self.child_pid.read_text()
        status = subprocess.run(
            ["ps", "-o", "stat=", "-p", child_pid],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertTrue(
            not status.stdout.strip() or status.stdout.strip().startswith("Z"),
            status.stdout,
        )

    def test_permanent_bridge_stall_is_finite_and_clean(self):
        started = time.monotonic()
        result = self.run_capture(
            self.event(),
            scenario="permanent-stall",
            bridge_timeout="1",
            timeout=10,
        )
        elapsed = time.monotonic() - started
        envelope = self.failure_envelope(result)
        self.assertEqual(envelope["status"], "ambiguous")
        self.assertEqual(envelope["client_error"], "BRIDGE_TIMEOUT")
        self.assertLess(elapsed, 5)
        bridge_pid = self.bridge_pid.read_text()
        status = subprocess.run(
            ["ps", "-o", "stat=", "-p", bridge_pid],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertTrue(
            not status.stdout.strip() or status.stdout.strip().startswith("Z"),
            status.stdout,
        )

    def test_successful_leader_exit_reaps_descendant_after_grace(self):
        result = self.run_capture(
            self.event(), scenario="leader-exit-success-with-child", timeout=10
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        child_pid = self.child_pid.read_text()
        status = subprocess.run(
            ["ps", "-o", "stat=", "-p", child_pid],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertTrue(
            not status.stdout.strip() or status.stdout.strip().startswith("Z"),
            status.stdout,
        )

    def test_launcher_exit_before_dispatch_reports_its_status_without_its_stderr(self):
        secret = "do-not-print-this-secret"
        for scenario, reason in (
            ("exit-at-start", "exited with status 64"),
            ("exit-on-initialize", "exited with status 64"),
            ("killed-on-initialize", "was killed by signal 9"),
            ("stdin-closed-after-initialize", "exited with status 64"),
            ("exit-on-tools-list", "exited with status 64"),
        ):
            with self.subTest(scenario=scenario):
                result = self.run_capture(
                    self.event(), scenario=scenario, secret=secret
                )
                self.assert_error(
                    result,
                    "BRIDGE_PROTOCOL",
                    f"The write launcher {reason} before the append was sent.",
                )
                self.assertFalse(self.calls.exists())

    def test_real_write_launcher_refusing_a_url_reports_status_without_the_url(self):
        node = self.root / "node"
        node.write_text("#!/bin/sh\nexit 99\n")
        node.chmod(0o755)
        env = self.environment(
            PATH=f"{self.root}{os.pathsep}{os.environ['PATH']}",
            OBSIDIAN_MCP_WRITE_ENDPOINT="ftp://fixture:fake-password@example.invalid/mcp",
            OBSIDIAN_MCP_WRITE_ORIGIN="https://capture.example",
            OBSIDIAN_MCP_WRITE_CREDENTIAL_PROVIDER="env",
            OBSIDIAN_MCP_WRITE_TOKEN_ENV="FIXTURE_TOKEN",
            FIXTURE_TOKEN="fake-token",
        )
        result = subprocess.run(
            [str(self.default_bundle / "bin/obsidian-mcp-capture-commit")],
            input=json.dumps(self.event()),
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assert_error(
            result,
            "BRIDGE_PROTOCOL",
            "The write launcher exited with status 64 before the append was sent.",
        )

    def test_expired_token_is_named_without_echoing_the_bridge_error(self):
        secret = "do-not-print-this-secret"
        for scenario, code, detail in (
            (
                "rejected-expired",
                "TOKEN_EXPIRED",
                "The access token expired at 2026-12-28T19:20:20Z. Renew it before retrying.",
            ),
            (
                "expired-at-append",
                "TOKEN_EXPIRED",
                "The access token expired at 2026-12-28T19:20:20Z. Renew it before retrying.",
            ),
            ("rejected-other", "BRIDGE_PROTOCOL", None),
            ("rejected-nontext", "BRIDGE_PROTOCOL", None),
        ):
            with self.subTest(scenario=scenario):
                result = self.run_capture(
                    self.event(), scenario=scenario, secret=secret
                )
                self.assert_error(result, code, detail)
                self.assertNotIn(secret, result.stdout + result.stderr)
                self.assertFalse(self.calls.exists())

    def test_launcher_that_hangs_up_but_keeps_running_reports_no_status(self):
        result = self.run_capture(self.event(), scenario="stdout-closed-on-tools-list")
        self.assert_error(result, "BRIDGE_PROTOCOL")
        self.assertFalse(self.calls.exists())

    def test_launcher_exit_after_dispatch_stays_ambiguous(self):
        for scenario in ("exit-after-dispatch", "stdin-closed-after-tools-list"):
            with self.subTest(scenario=scenario):
                result = self.run_capture(self.event(), scenario=scenario)
                envelope = self.failure_envelope(result)
                self.assertEqual(envelope["status"], "ambiguous")
                self.assertEqual(envelope["client_error"], "BRIDGE_PROTOCOL")
                self.assertNotIn("detail", envelope)

    def test_diagnostics_never_echo_bridge_or_context_secrets(self):
        secret = "do-not-print-this-secret"
        result = self.run_capture(
            self.event([secret]), scenario="malformed", secret=secret
        )
        envelope = self.failure_envelope(result)
        self.assertEqual(envelope["status"], "ambiguous")
        self.assertEqual(envelope["client_error"], "BRIDGE_PROTOCOL")
        self.assertNotIn(secret, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
