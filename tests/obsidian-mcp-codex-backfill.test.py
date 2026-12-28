#!/usr/bin/env python3
import hashlib
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
fixture = runpy.run_path(str(ROOT / "tests/obsidian-mcp-native.test.py"))
NativeCaptureFixture = fixture["NativeCaptureFixture"]


def tree_snapshot(root: Path):
    snap = {}
    if not root.exists():
        return snap
    for current_root, dirs, files in os.walk(root, followlinks=False):
        current = Path(current_root)
        dirs.sort()
        for name in sorted(files):
            path = current / name
            rel = str(path.relative_to(root))
            stat = path.lstat()
            snap[rel] = (
                stat.st_mtime_ns,
                hashlib.sha256(path.read_bytes()).hexdigest(),
            )
    return snap


def write_codex_rollout(
    codex_home: Path,
    raw_session_id: str,
    cwd: str,
    *,
    user_text: str = "Implement feature X",
    assistant_text: str = "Implemented feature X and verified tests.",
    tool_name: str = "run_command",
    meaningful: bool = True,
    filename_suffix: str = "",
):
    sessions_dir = codex_home / "sessions" / "2026" / "12" / "01"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    path = sessions_dir / f"rollout-2026-12-01T10-00-00-{raw_session_id}{filename_suffix}.jsonl"
    lines = [
        {
            "timestamp": "2026-12-01T10:00:00Z",
            "type": "session_meta",
            "payload": {
                "id": raw_session_id,
                "cwd": cwd,
            },
        },
        {
            "timestamp": "2026-12-01T10:00:01Z",
            "type": "turn_context",
            "payload": {"turn_id": "turn-1", "cwd": cwd},
        },
    ]
    if meaningful:
        lines.extend(
            [
                {
                    "timestamp": "2026-12-01T10:00:02Z",
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": user_text}],
                    },
                },
                {
                    "timestamp": "2026-12-01T10:00:03Z",
                    "type": "response_item",
                    "payload": {
                        "type": "function_call",
                        "name": tool_name,
                    },
                },
                {
                    "timestamp": "2026-12-01T10:00:04Z",
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": assistant_text}],
                    },
                },
            ]
        )
    path.write_text("".join(json.dumps(item) + "\n" for item in lines), encoding="utf-8")
    return path


class CodexBackfillTest(NativeCaptureFixture):
    def event(self, name, **extra):
        return {**super().event(name), **extra}

    def setUp(self):
        super().setUp()
        self.runtime = self.directory / "runtime-home"
        self.runtime.mkdir()
        self.codex_home = self.directory / "codex-home"
        self.codex_home.mkdir()
        self.vault = self.directory / "vault"
        self.vault.mkdir()
        (self.vault / "Sessions").mkdir()
        (self.vault / "Journal").mkdir()
        self.environment.update(
            HOME=str(self.runtime),
            CODEX_HOME=str(self.codex_home),
            PYTHONDONTWRITEBYTECODE="1",
            OBSIDIAN_MCP_TEST_HOOK_LOCK_WAIT="30",
        )
        for kind in ("CONFIG", "DATA", "STATE", "CACHE"):
            self.environment["XDG_" + kind + "_HOME"] = str(
                self.runtime / kind.lower()
            )
        # Copy server/ into cls.bundle if not present, or rely on repo dist/bundle/stdio.mjs
        # Pack bundle already mirrors packages/client; copy dist/bundle/stdio.mjs into bundle/server for bundle-mode testing
        server_dir = self.bundle / "server"
        if not server_dir.exists():
            server_dir.mkdir(parents=True)
            shutil.copy2(ROOT / "dist" / "bundle" / "stdio.mjs", server_dir / "stdio.mjs")
            if (ROOT / "helpers").exists():
                shutil.copytree(ROOT / "helpers", server_dir / "helpers")

    def test_server_command_falls_back_to_the_checkout_bundle(self):
        native = runpy.run_path(str(ROOT / "packages/client/bin/obsidian-mcp-native"))
        resolve = native["resolve_backfill_server_command"]
        root = self.directory / "checkout"
        client = root / "packages/client"
        client.mkdir(parents=True)
        bundle = root / "dist/bundle/stdio.mjs"
        bundle.parent.mkdir(parents=True)
        (root / "dist/stdio.mjs").write_text("unbundled")
        args = types.SimpleNamespace(mcp_command=None, vault=str(self.vault))
        with mock.patch.dict(resolve.__globals__, BUNDLE=client):
            with self.assertRaises(native["NativeError"]) as missing:
                resolve({}, args)
            self.assertIn("BACKFILL_SERVER_MISSING", str(missing.exception))
            bundle.write_text("bundled")
            self.assertEqual(resolve({}, args)[:2], ["node", str(bundle)])

    def attach_user_profile(self):
        result = self.cli(
            "attach",
            "--host",
            "codex",
            "--scope",
            "user",
            "--home",
            str(self.home),
            "--folder",
            "Sessions",
            "--daily-folder",
            "Journal",
            "--release-sha256",
            self.digest,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def enroll_record(
        self,
        raw_session_id: str,
        workspace: Path,
        *,
        disposition: str = "open",
        create_rollout: bool = True,
        rollout_cwd: str | None = None,
        meaningful: bool = True,
        secret_marker: str = "",
    ):
        native = self.load_native()
        home, profile = native.load_profile(self.home)
        event = {
            "hook_event_name": "UserPromptSubmit",
            "session_id": raw_session_id,
            "turn_id": "turn-1",
            "cwd": str(workspace),
            "prompt": f"Work on {raw_session_id}",
        }
        prior_wait = os.environ.get("OBSIDIAN_MCP_TEST_HOOK_LOCK_WAIT")
        os.environ["OBSIDIAN_MCP_TEST_HOOK_LOCK_WAIT"] = "30"
        try:
            hook_out = native.hook(home, profile, event)
        finally:
            if prior_wait is None:
                os.environ.pop("OBSIDIAN_MCP_TEST_HOOK_LOCK_WAIT", None)
            else:
                os.environ["OBSIDIAN_MCP_TEST_HOOK_LOCK_WAIT"] = prior_wait
        session_hash = self.session_key(raw_session_id)
        binding_path = self.home / "bindings" / f"{session_hash}.json"
        self.assertTrue(binding_path.exists(), f"hook failed for {raw_session_id}: {hook_out}")
        binding = json.loads(binding_path.read_bytes())
        state_path = (
            self.home
            / "workspaces"
            / binding["workspace"]
            / "capture-state"
            / f"{session_hash}.json"
        )
        if disposition != "open":
            state = json.loads(state_path.read_bytes())
            state["disposition"] = disposition
            state_path.write_bytes(json.dumps(state).encode())
        if create_rollout:
            write_codex_rollout(
                self.codex_home,
                raw_session_id,
                rollout_cwd or str(workspace),
                user_text=f"User prompt for {raw_session_id} {secret_marker}".strip(),
                assistant_text=f"Assistant reply for {raw_session_id} {secret_marker}".strip(),
                meaningful=meaningful,
            )
        return session_hash, binding_path, state_path

    def test_256_record_profile_dry_run_batch_apply_reruns_and_recovery(self):
        self.attach_user_profile()
        dir_workspace = self.directory / "dir-workspace"
        dir_workspace.mkdir()
        git_subdir = self.project / "sub"
        git_subdir.mkdir()

        # 1. Seed 242 eligible open/pending records (including git root, git subdir, and directory mode)
        eligible_sessions = []
        secret_excerpt = "PRIVATE_TRANSCRIPT_EXCERPT_DO_NOT_LEAK"
        for idx in range(242):
            raw_id = f"codex-eligible-{idx:03d}"
            if idx % 3 == 0:
                ws = dir_workspace
                rcwd = str(dir_workspace)
            elif idx % 3 == 1:
                ws = self.project
                rcwd = str(git_subdir)
            else:
                ws = self.project
                rcwd = str(self.project)
            session_hash, _, state_path = self.enroll_record(
                raw_id,
                ws,
                disposition="pending" if idx % 2 == 1 else "open",
                rollout_cwd=rcwd,
                secret_marker=secret_excerpt,
            )
            eligible_sessions.append((raw_id, session_hash, state_path))

        # 2. Seed 1 authorized prepared_retry record (total eligible = 243)
        retry_raw = "codex-prepared-retry"
        retry_hash, _, retry_state_path = self.enroll_record(
            retry_raw, self.project, secret_marker=secret_excerpt
        )
        retry_state = json.loads(retry_state_path.read_bytes())
        plan = retry_state["session_save"]
        exact_body = "EXACT_PREPARED_BODY_MUST_BE_PRESERVED"
        exact_req = {
            "title": plan["title"],
            "folder_hint": plan["folder"],
            "body": exact_body,
            "resolved": True,
            "session_link_date": plan["date"],
            "idempotency_key": plan["idempotency_key"],
        }
        self.assertEqual(
            self.hook(
                "PreToolUse",
                session_id=retry_raw,
                turn_id="turn-1",
                cwd=str(self.project),
                tool_name="mcp__obsidian_write__obsidian_keeper_save",
                tool_use_id="call-retry-1",
                tool_input=exact_req,
            ),
            {},
        )
        self.hook(
            "PostToolUse",
            session_id=retry_raw,
            turn_id="turn-1",
            cwd=str(self.project),
            tool_name="mcp__obsidian_write__obsidian_keeper_save",
            tool_use_id="call-retry-1",
            tool_input=exact_req,
            tool_response={"isError": True},
        )
        retry_digest = json.loads(retry_state_path.read_bytes())["session_payload_digest"]
        retry_cmd = self.cli(
            "retry",
            "--home",
            str(self.home),
            "--session",
            retry_hash,
            "--payload-sha256",
            retry_digest,
            "--verification",
            "authoritative-path-inspected",
        )
        self.assertEqual(retry_cmd.returncode, 0, retry_cmd.stderr)

        # 3. Seed 3 existing_receipts (2 saved, 1 skipped_by_policy)
        def mark_saved(raw_id: str, state_path: Path, call_id: str):
            st = json.loads(state_path.read_bytes())
            st_plan = st["session_save"]
            req = {
                "title": st_plan["title"],
                "folder_hint": st_plan["folder"],
                "body": f"Already saved {raw_id}",
                "resolved": True,
                "session_link_date": st_plan["date"],
                "idempotency_key": st_plan["idempotency_key"],
            }
            self.assertEqual(
                self.hook(
                    "PreToolUse",
                    session_id=raw_id,
                    turn_id="turn-1",
                    cwd=str(self.project),
                    tool_name="mcp__obsidian_write__obsidian_keeper_save",
                    tool_use_id=call_id,
                    tool_input=req,
                ),
                {},
            )
            self.hook(
                "PostToolUse",
                session_id=raw_id,
                turn_id="turn-1",
                cwd=str(self.project),
                tool_name="mcp__obsidian_write__obsidian_keeper_save",
                tool_use_id=call_id,
                tool_input=req,
                tool_response={
                    "structuredContent": {
                        "status": "committed",
                        "request_id": f"req-{call_id}",
                        "idempotency_key": st_plan["idempotency_key"],
                        "path": st_plan["path"],
                        "affected_paths": [
                            st_plan["path"],
                            st_plan["index"],
                            st_plan["daily"],
                        ],
                        "warnings": [],
                        "recovery": {"required": False, "action": ""},
                        "error_code": None,
                        "retryable": False,
                    }
                },
            )

        saved_hash, _, saved_state_path = self.enroll_record("codex-already-saved", self.project)
        mark_saved("codex-already-saved", saved_state_path, "call-saved-1")
        saved2_hash, _, saved2_state_path = self.enroll_record("codex-already-saved-2", self.project)
        mark_saved("codex-already-saved-2", saved2_state_path, "call-saved-2")

        skipped_hash, _, _ = self.enroll_record("codex-already-skipped", self.project)
        skip_res = self.cli(
            "skip",
            "--home",
            str(self.home),
            "--session",
            skipped_hash,
            "--turn",
            "turn-1",
            "--reason",
            "no_meaningful_work",
        )
        self.assertEqual(skip_res.returncode, 0, skip_res.stderr)

        # 4. Seed 10 blocked records (total = 243 + 3 + 10 = 256)
        unmatched_hash, _, _ = self.enroll_record(
            "codex-unmatched", self.project, create_rollout=False
        )
        ambig_hash, _, _ = self.enroll_record("codex-ambig-chat", self.project)
        write_codex_rollout(
            self.codex_home, "codex-ambig-chat", str(self.project), filename_suffix="-dup"
        )
        missing_ws = self.directory / "deleted-workspace"
        missing_ws.mkdir()
        missing_ws_hash, _, _ = self.enroll_record("codex-missing-ws", missing_ws)
        shutil.rmtree(missing_ws)

        other_ws = self.directory / "other-workspace"
        other_ws.mkdir()
        mismatch_ws_hash, _, _ = self.enroll_record(
            "codex-mismatch-ws", self.project, rollout_cwd=str(other_ws)
        )

        ambig_receipt_hash, _, ambig_receipt_state_path = self.enroll_record(
            "codex-ambig-receipt", self.project
        )
        ar = json.loads(ambig_receipt_state_path.read_bytes())
        ar["session_recovery"] = True
        ar["session_outcome"] = {"status": "unresolved"}
        ambig_receipt_state_path.write_bytes(json.dumps(ar).encode())

        inflight_hash, _, inflight_state_path = self.enroll_record(
            "codex-inflight", self.project
        )
        inf = json.loads(inflight_state_path.read_bytes())
        inf["session_in_flight"] = "call-inflight"
        inflight_state_path.write_bytes(json.dumps(inf).encode())

        commit_ev_hash, _, commit_ev_state_path = self.enroll_record(
            "codex-commit-ev", self.project
        )
        ce = json.loads(commit_ev_state_path.read_bytes())
        ce["commits"]["c1"] = {
            "event": {"commit": "a" * 40, "repository": str(self.project)},
            "metadata": {"org_repo": "fixture/repo", "commit": "a" * 40},
            "status": "pending",
        }
        commit_ev_state_path.write_bytes(json.dumps(ce).encode())

        snap_ev_hash, _, snap_ev_state_path = self.enroll_record(
            "codex-snap-ev", self.project
        )
        se = json.loads(snap_ev_state_path.read_bytes())
        se["snapshots"]["s1"] = {"call": "c1", "command": "git commit -m x"}
        snap_ev_state_path.write_bytes(json.dumps(se).encode())

        empty_hash, _, _ = self.enroll_record(
            "codex-no-work", self.project, meaningful=False
        )
        corrupt_hash, _, corrupt_state_path = self.enroll_record(
            "codex-corrupt", self.project
        )
        corrupt_state_path.write_bytes(b"{not-json")

        # --- Verify Dry-Run ---
        home_before = tree_snapshot(self.home)
        vault_before = tree_snapshot(self.vault)

        dry = self.cli(
            "backfill",
            "--home",
            str(self.home),
            "--codex-home",
            str(self.codex_home),
            "--dry-run",
        )
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertNotIn(secret_excerpt, dry.stdout)
        self.assertNotIn(exact_body, dry.stdout)
        dry_report = json.loads(dry.stdout)
        self.assertEqual(dry_report["status"], "dry_run")
        self.assertEqual(dry_report["total_records"], 256)
        self.assertEqual(dry_report["eligible_count"], 243)
        self.assertEqual(dry_report["existing_receipt_count"], 3)
        self.assertEqual(dry_report["manual_review_count"], 10)

        # Dry run must leave capture and vault state completely unchanged
        self.assertEqual(tree_snapshot(self.home), home_before)
        self.assertEqual(tree_snapshot(self.vault), vault_before)

        review_by_session = {
            item["session"]: item["blockers"] for item in dry_report["manual_review"]
        }
        self.assertIn("CODEX_SESSION_UNMATCHED", review_by_session[unmatched_hash])
        self.assertIn("AMBIGUOUS_CODEX_SESSION", review_by_session[ambig_hash])
        self.assertIn("WORKSPACE_MISSING", review_by_session[missing_ws_hash])
        self.assertIn("CODEX_WORKSPACE_MISMATCH", review_by_session[mismatch_ws_hash])
        self.assertIn("AMBIGUOUS_RECEIPT", review_by_session[ambig_receipt_hash])
        self.assertIn("IN_FLIGHT_WRITE", review_by_session[inflight_hash])
        self.assertIn("COMMIT_OR_SNAPSHOT_EVIDENCE", review_by_session[commit_ev_hash])
        self.assertIn("COMMIT_OR_SNAPSHOT_EVIDENCE", review_by_session[snap_ev_hash])
        self.assertIn("NO_MEANINGFUL_WORK", review_by_session[empty_hash])
        self.assertIn("STATE_INVALID", review_by_session[corrupt_hash])

        # --- Selected Batch Apply (limit 5) ---
        apply1 = self.cli(
            "backfill",
            "--home",
            str(self.home),
            "--codex-home",
            str(self.codex_home),
            "--apply",
            "--limit",
            "5",
            "--vault",
            str(self.vault),
        )
        self.assertEqual(apply1.returncode, 0, apply1.stderr)
        self.assertNotIn(secret_excerpt, apply1.stdout)
        apply1_report = json.loads(apply1.stdout)
        self.assertEqual(apply1_report["status"], "applied")
        self.assertEqual(apply1_report["attempted_count"], 5)
        self.assertEqual(apply1_report["saved_count"], 5)
        self.assertEqual(apply1_report["failed_count"], 0)
        self.assertEqual(apply1_report["remaining_eligible_count"], 238)

        for item in apply1_report["saved"]:
            self.assertTrue((self.vault / item["path"]).is_file())
            self.assertTrue((self.vault / item["daily"]).is_file())

        # --- Explicit Batch: Prepared Retry + Blocked Record ---
        apply2 = self.cli(
            "backfill",
            "--home",
            str(self.home),
            "--codex-home",
            str(self.codex_home),
            "--apply",
            "--sessions",
            f"{retry_raw},{unmatched_hash}",
            "--vault",
            str(self.vault),
        )
        self.assertEqual(apply2.returncode, 0, apply2.stderr)
        self.assertNotIn(exact_body, apply2.stdout)
        apply2_report = json.loads(apply2.stdout)
        self.assertEqual(apply2_report["saved_count"], 1)
        self.assertEqual(apply2_report["skipped_blocked_count"], 1)
        self.assertEqual(apply2_report["saved"][0]["session"], retry_hash)
        note_text = (self.vault / apply2_report["saved"][0]["path"]).read_text(
            encoding="utf-8"
        )
        self.assertIn(exact_body, note_text)

        # --- Rerun Idempotency (no duplicate notes or daily links) ---
        vault_after_retry = tree_snapshot(self.vault)
        rerun = self.cli(
            "backfill",
            "--home",
            str(self.home),
            "--codex-home",
            str(self.codex_home),
            "--apply",
            "--sessions",
            retry_hash,
            "--vault",
            str(self.vault),
        )
        self.assertEqual(rerun.returncode, 0, rerun.stderr)
        rerun_report = json.loads(rerun.stdout)
        self.assertEqual(rerun_report["attempted_count"], 0)
        self.assertEqual(rerun_report["skipped_existing_count"], 1)
        self.assertEqual(tree_snapshot(self.vault), vault_after_retry)

        # --- Resumable Next Batch ---
        apply3 = self.cli(
            "backfill",
            "--home",
            str(self.home),
            "--codex-home",
            str(self.codex_home),
            "--apply",
            "--limit",
            "5",
            "--vault",
            str(self.vault),
        )
        self.assertEqual(apply3.returncode, 0, apply3.stderr)
        apply3_report = json.loads(apply3.stdout)
        self.assertEqual(apply3_report["saved_count"], 5)
        self.assertEqual(apply3_report["remaining_eligible_count"], 232)

        # --- Blocked Records Remain Recoverable ---
        resolve_snap = self.cli(
            "resolve-snapshot",
            "--home",
            str(self.home),
            "--session",
            snap_ev_hash,
            "--snapshot",
            "s1",
            "--verification",
            "command-stopped-and-history-inspected",
        )
        self.assertEqual(resolve_snap.returncode, 0, resolve_snap.stderr)
        snap_after = json.loads(snap_ev_state_path.read_bytes())
        self.assertEqual(snap_after["snapshots"], {})
        self.assertEqual(snap_after["snapshot_resolutions"][0]["status"], "not_captured")

    def test_failed_mcp_write_is_not_reported_saved_and_moves_to_manual_review(self):
        self.attach_user_profile()
        raw_id = "codex-mcp-fail"
        session_hash, _, state_path = self.enroll_record(raw_id, self.project)

        failing_mcp = self.directory / "failing-mcp.py"
        failing_mcp.write_text(
            """#!/usr/bin/env python3
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    if "id" not in msg:
        continue
    if msg["method"] == "initialize":
        res = {"protocolVersion": "2025-11-25", "capabilities": {}, "serverInfo": {"name": "fail", "version": "1"}}
    else:
        res = {"isError": True, "content": [{"type": "text", "text": "simulated write failure"}]}
    print(json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": res}), flush=True)
""",
            encoding="utf-8",
        )
        res = self.cli(
            "backfill",
            "--home",
            str(self.home),
            "--codex-home",
            str(self.codex_home),
            "--apply",
            "--sessions",
            session_hash,
            "--mcp-command",
            json.dumps([sys.executable, str(failing_mcp)]),
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        report = json.loads(res.stdout)
        self.assertEqual(report["status"], "partial")
        self.assertEqual(report["saved_count"], 0)
        self.assertEqual(report["failed_count"], 1)
        state = json.loads(state_path.read_bytes())
        self.assertIs(state["session_in_flight"], False)
        self.assertTrue(state["session_recovery"])
        self.assertNotEqual(state["disposition"], "saved")

        review = self.backfill("--dry-run")
        self.assertEqual(review.returncode, 0, review.stderr)
        blockers = {
            item["session"]: item["blockers"]
            for item in json.loads(review.stdout)["manual_review"]
        }
        self.assertIn("AMBIGUOUS_RECEIPT", blockers[session_hash])
        again = self.backfill(
            "--apply",
            "--sessions",
            session_hash,
            "--mcp-command",
            json.dumps([sys.executable, str(failing_mcp)]),
        )
        self.assertEqual(again.returncode, 0, again.stderr)
        again_report = json.loads(again.stdout)
        self.assertEqual(again_report["attempted_count"], 0)
        self.assertEqual(again_report["skipped_blocked_count"], 1)

    def backfill(self, *args):
        return self.cli(
            "backfill",
            "--home",
            str(self.home),
            "--codex-home",
            str(self.codex_home),
            *args,
        )

    def fake_mcp(self, on_call, *, protocol="2025-11-25", initialize_error=None):
        path = self.directory / f"fake-mcp-{len(list(self.directory.glob('fake-mcp-*')))}.py"
        path.write_text(
            "import fcntl, json, os, sys\n"
            f"LOCK = {str(self.home / 'capture-state' / 'active.lock')!r}\n"
            "held = []\n"
            "for line in sys.stdin:\n"
            "    msg = json.loads(line)\n"
            "    if 'id' not in msg:\n"
            "        continue\n"
            "    if msg['method'] == 'initialize':\n"
            f"        res = {{'protocolVersion': {protocol!r}, 'capabilities': {{}}, 'serverInfo': {{'name': 'fake', 'version': '1'}}}}\n"
            f"        error = {initialize_error!r}\n"
            "        answer = {'error': {'code': -32001, 'message': error}} if error else {'result': res}\n"
            "        print(json.dumps({'jsonrpc': '2.0', 'id': msg['id'], **answer}), flush=True)\n"
            "        continue\n"
            + "".join("    " + line + "\n" for line in on_call.splitlines()),
            encoding="utf-8",
        )
        return json.dumps([sys.executable, str(path)])

    def prepared_retry_record(self, raw_id):
        session_hash, _, state_path = self.enroll_record(raw_id, self.project)
        plan = json.loads(state_path.read_bytes())["session_save"]
        request = {
            "title": plan["title"],
            "folder_hint": plan["folder"],
            "body": f"Prepared body for {raw_id}",
            "resolved": True,
            "session_link_date": plan["date"],
            "idempotency_key": plan["idempotency_key"],
        }
        common = dict(
            session_id=raw_id,
            turn_id="turn-1",
            cwd=str(self.project),
            tool_name="mcp__obsidian_write__obsidian_keeper_save",
            tool_use_id=f"call-{raw_id}",
            tool_input=request,
        )
        self.assertEqual(self.hook("PreToolUse", **common), {})
        self.hook("PostToolUse", **common, tool_response={"isError": True})
        payload = json.loads(state_path.read_bytes())["session_payload_digest"]
        authorized = self.cli(
            "retry",
            "--home",
            str(self.home),
            "--session",
            session_hash,
            "--payload-sha256",
            payload,
            "--verification",
            "authoritative-path-inspected",
        )
        self.assertEqual(authorized.returncode, 0, authorized.stderr)
        return session_hash, state_path

    def manual_review_blockers(self):
        result = self.backfill("--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        return report, {item["session"]: item["blockers"] for item in report["manual_review"]}

    def test_replay_gate_rejects_unreviewed_or_mismatched_prepared_requests(self):
        self.attach_user_profile()
        authorized, _ = self.prepared_retry_record("codex-retry-authorized")
        unreviewed, unreviewed_path = self.prepared_retry_record("codex-retry-unreviewed")
        wrong_digest, wrong_digest_path = self.prepared_retry_record("codex-retry-digest")
        wrong_review, wrong_review_path = self.prepared_retry_record("codex-retry-review")
        wrong_check, wrong_check_path = self.prepared_retry_record("codex-retry-verification")

        def edit(path, change):
            state = json.loads(path.read_bytes())
            change(state)
            path.write_bytes(json.dumps(state).encode())

        edit(unreviewed_path, lambda s: s.update(recovery_reviews=[]))
        edit(
            wrong_digest_path,
            lambda s: s["session_request"].update(body="Tampered prepared body"),
        )
        edit(
            wrong_review_path,
            lambda s: s["recovery_reviews"][-1].update(payload_sha256="0" * 64),
        )
        edit(
            wrong_check_path,
            lambda s: s["recovery_reviews"][-1].update(verification="not-inspected"),
        )

        report, blockers = self.manual_review_blockers()
        prepared = {
            item["session"]: item["prepared_retry"] for item in report["candidates"]
        }
        self.assertIs(prepared[authorized], True)
        for session in (unreviewed, wrong_digest, wrong_review, wrong_check):
            self.assertNotIn(session, prepared)
            self.assertIn("AMBIGUOUS_RECEIPT", blockers[session])

    def test_apply_requires_bounded_unambiguous_selection(self):
        self.attach_user_profile()
        session_hash, _, _ = self.enroll_record("codex-guarded", self.project)
        vault = ("--vault", str(self.vault))
        cases = (
            (("--apply", *vault), "BACKFILL_BATCH_SELECTION_REQUIRED"),
            (("--apply", "--limit", "0", *vault), "ARGUMENTS_INVALID"),
            (("--apply", "--dry-run", "--limit", "1", *vault), "ARGUMENTS_INVALID"),
            (
                ("--apply", "--limit", "1", *vault, "--mcp-command", self.fake_mcp("pass")),
                "BACKFILL_TARGET_CONFLICT",
            ),
        )
        vault_before = tree_snapshot(self.vault)
        for args, code in cases:
            with self.subTest(args=args):
                result = self.backfill(*args)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(code, result.stderr)
        self.assertEqual(tree_snapshot(self.vault), vault_before)

        unknown = self.backfill(
            "--apply", "--sessions", f"{session_hash},codex-not-a-session", *vault
        )
        self.assertEqual(unknown.returncode, 0, unknown.stderr)
        report = json.loads(unknown.stdout)
        self.assertEqual(report["status"], "partial")
        self.assertEqual(report["unmatched_selection_count"], 1)
        self.assertEqual(report["saved_count"], 1)

    def test_reports_never_carry_raw_codex_session_ids(self):
        self.attach_user_profile()
        other = self.directory / "elsewhere"
        other.mkdir()
        self.enroll_record("codex-raw-eligible", self.project)
        self.enroll_record("codex-raw-mismatch", self.project, rollout_cwd=str(other))
        dry = self.backfill("--dry-run")
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertNotIn("codex-raw-", dry.stdout)
        applied = self.backfill(
            "--apply",
            "--limit",
            "5",
            "--sessions",
            ",".join(
                (self.session_key("codex-raw-eligible"), self.session_key("codex-raw-mismatch"))
            ),
            "--vault",
            str(self.vault),
        )
        self.assertEqual(applied.returncode, 0, applied.stderr)
        self.assertNotIn("codex-raw-", applied.stdout)

    def test_unreadable_rollout_is_not_treated_as_absent(self):
        self.attach_user_profile()
        dup_hash, _, _ = self.enroll_record("codex-unreadable-dup", self.project)
        sessions = self.codex_home / "sessions" / "2026" / "12" / "01"
        (sessions / "rollout-2026-12-01T11-00-00-codex-unreadable-dup-copy.jsonl").write_text(
            "{not-json\n", encoding="utf-8"
        )
        only_hash, _, _ = self.enroll_record(
            "codex-unreadable-only", self.project, create_rollout=False
        )
        (sessions / "rollout-2026-12-01T11-00-00-codex-unreadable-only.jsonl").write_text(
            "{not-json\n", encoding="utf-8"
        )
        report, blockers = self.manual_review_blockers()
        self.assertIn("AMBIGUOUS_CODEX_SESSION", blockers[dup_hash])
        self.assertIn("CODEX_SESSION_INVALID", blockers[only_hash])
        self.assertNotIn("CODEX_SESSION_UNMATCHED", blockers[only_hash])

    def assert_unknown_outcome_recorded(self, result, state_path):
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["status"], "partial")
        self.assertEqual(report["saved_count"], 0)
        self.assertTrue(report["failed"][0]["write_attempted"])
        state = json.loads(state_path.read_bytes())
        self.assertIs(state["session_in_flight"], False)
        self.assertTrue(state["session_recovery"])

    def test_malformed_server_output_still_records_the_attempted_write(self):
        self.attach_user_profile()
        for name, output in (
            ("garbage", "'not json'"),
            ("array", "'[1]'"),
            ("over-nested", "'[' * 200_000"),
        ):
            with self.subTest(output=name):
                session_hash, _, state_path = self.enroll_record(
                    f"codex-bad-{name}", self.project
                )
                server = self.fake_mcp(f"print({output}, flush=True)\nbreak")
                result = self.backfill(
                    "--apply", "--sessions", session_hash, "--mcp-command", server
                )
                self.assert_unknown_outcome_recorded(result, state_path)

    def test_hung_server_times_out_and_records_the_attempted_write(self):
        self.attach_user_profile()
        session_hash, _, state_path = self.enroll_record("codex-hung", self.project)
        self.environment["OBSIDIAN_MCP_TEST_BACKFILL_MCP_TIMEOUT"] = "1"
        result = self.backfill(
            "--apply", "--sessions", session_hash, "--mcp-command", self.fake_mcp("pass")
        )
        self.assert_unknown_outcome_recorded(result, state_path)

    def test_unsupported_protocol_version_is_refused_before_any_write(self):
        self.attach_user_profile()
        session_hash, _, state_path = self.enroll_record("codex-old-protocol", self.project)
        before = state_path.read_bytes()
        result = self.backfill(
            "--apply",
            "--sessions",
            session_hash,
            "--mcp-command",
            self.fake_mcp("pass", protocol="2024-11-05"),
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("BACKFILL_MCP_INIT_FAILED", result.stderr)
        self.assertEqual(state_path.read_bytes(), before)

    def apply_and_read_note(self, raw_id, marker):
        session_hash, _, _ = self.enroll_record(raw_id, self.project, secret_marker=marker)
        result = self.backfill(
            "--apply", "--sessions", session_hash, "--vault", str(self.vault)
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        return (self.vault / report["saved"][0]["path"]).read_text(encoding="utf-8")

    def test_apply_note_labels_excerpts_and_scrubs_credentials(self):
        self.attach_user_profile()
        cases = [
            (
                'api_key=sk-live-abcdefghijklmnopqrstuvwx {"db_password": "hunter2hunter2"}'
                ' password: "correct horse battery"',
                ["sk-live-abcdefghijklmnopqrstuvwx", "hunter2hunter2", "horse battery"],
            ),
            (
                "Authorization: Bearer ghx9AbCdEfGhIjKlMnOp"
                " curl -H 'Authorization: Basic dXNlcjpwYXNzd29yZA=='"
                " Authorization: Negotiate YIIGhgYGKwYBBQUCoIIGejCCBnag",
                ["ghx9AbCdEfGhIjKlMnOp", "dXNlcjpwYXNzd29yZA", "YIIGhgYGKwYB"],
            ),
            (
                "GOOGLE_APPLICATION_SERVICE_ACCOUNT_PRIVATE_password=hunter3xyz"
                " aws_secret_key=wJalrXUtnFEMIK7MDENG"
                " password_for_the_production_db=prodleak123",
                ["hunter3xyz", "wJalrXUtnFEMIK7MDENG", "prodleak123"],
            ),
            (
                "passphrase=phraseleak9 private_key=pkleak9876 pwd=pwdleak555"
                " -----BEGIN RSA PRIVATE KEY----- MIIEowIBAAKCAQEA",
                ["phraseleak9", "pkleak9876", "pwdleak555", "MIIEowIBAAKCAQEA"],
            ),
            (
                "postgres://app:dbleak111@db.example/app redis://:dbleak222@cache.example"
                " https://urlleak333@git.example/x.git",
                ["dbleak111", "dbleak222", "urlleak333"],
            ),
            (
                "mongodb+srv://app:at@dbleak444@db.example"
                " mysql://app:sl/dbleak555@db.example"
                " token_url=postgres://app:co,dbleak666@db.example",
                ["dbleak444", "dbleak555", "dbleak666"],
            ),
            (
                "https://files.example/a?sv=1&sig=urlleak777&x=1"
                " https://maps.example/js?key=urlleak888"
                " https://s3.example/o?X-Amz-Signature=urlleak999",
                ["urlleak777", "urlleak888", "urlleak999"],
            ),
            (
                '{"url":"postgres://db:5432/app","password":"p@mixleak1"}'
                ' {"url":"http://localhost:3000","password":"p@ss mixleak2"}',
                ["mixleak1", "mixleak2"],
            ),
            (
                "http://localhost:8080/login?password=p@mixleak3"
                " postgres://db:5432/app;password=p@mixleak4"
                " https://h.example/?auth=Bearer mixleak5abcdefghijklmnop",
                ["mixleak3", "mixleak4", "mixleak5"],
            ),
            (
                'http://u:token=x@h.example?password="a mixleak6"'
                ' https://h.example/a?key=https://u:pa"mixleak7@h.example',
                ["mixleak6", "mixleak7"],
            ),
            (
                r'{"dsn":"postgres:\/\/app:formleak1@db.example"}'
                " https://h.example/cb#code=formleak2&sig=formleak3"
                " https://h.example/?pw=formleak4&otp=formleak5",
                ["formleak1", "formleak2", "formleak3", "formleak4", "formleak5"],
            ),
            (
                "https://h.example/?x-credential=nameleak1&auth=nameleak2&pass=nameleak3"
                "&passwd=nameleak4&jwt=nameleak5&code=nameleak6&signature=nameleak7",
                [f"nameleak{number}" for number in range(1, 8)],
            ),
        ]
        for index, (marker, secrets) in enumerate(cases):
            self.assertLess(len(marker), 200)
            note = self.apply_and_read_note(f"codex-secret-prompt-{index}", marker)
            for secret in secrets:
                self.assertNotIn(secret, note)
        self.assertIn("First user message (excerpt):", note)
        self.assertIn("Last assistant message (excerpt):", note)
        self.assertNotIn("Final outcome summary", note)

    def test_secret_past_the_excerpt_cut_is_still_scrubbed(self):
        self.attach_user_profile()
        session_hash, _, _ = self.enroll_record(
            "codex-long-prompt",
            self.project,
            secret_marker="x" * 200 + " sk-abcdefghijklmnopqrstuvwxyz",
        )
        result = self.backfill("--apply", "--sessions", session_hash, "--vault", str(self.vault))
        self.assertEqual(result.returncode, 0, result.stderr)
        note = (self.vault / json.loads(result.stdout)["saved"][0]["path"]).read_text(
            encoding="utf-8"
        )
        self.assertNotIn("sk-ab", note)

    def test_address_credentials_cut_by_the_scan_are_scrubbed(self):
        self.attach_user_profile()
        opening = "-----BEGIN PRIVATE KEY-----"
        closing = "-----END PRIVATE KEY----- "
        address = "postgres://app:cutleak"
        prefix = "User prompt for codex-cut-address "
        filler = "k" * (4096 - len(prefix + opening + closing + address))
        note = self.apply_and_read_note(
            "codex-cut-address", opening + filler + closing + address + "123@db.example"
        )
        self.assertNotIn("cutleak", note)

    def test_ordinary_addresses_stay_in_excerpts(self):
        self.attach_user_profile()
        text = "Ask me@example.com or see http://localhost:3000 and https://example.com/a?page=2#top"
        self.assertIn(text, self.apply_and_read_note("codex-plain-address", text))

    def test_unexpected_error_keeps_the_batch_report(self):
        self.attach_user_profile()
        session_hash, _, state_path = self.enroll_record("codex-unreadable-state", self.project)
        server = self.fake_mcp(
            f"os.chmod({str(state_path)!r}, 0)\n"
            "res = {'isError': True}\n"
            "print(json.dumps({'jsonrpc': '2.0', 'id': msg['id'], 'result': res}), flush=True)"
        )
        try:
            result = self.backfill("--apply", "--sessions", session_hash, "--mcp-command", server)
        finally:
            state_path.chmod(0o600)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["status"], "partial")
        self.assertIsNotNone(report["inventory_error"])
        self.assertIsNone(report["remaining_eligible_count"])
        failure = report["failed"][0]
        self.assertEqual(failure["reason"], "BACKFILL_UNEXPECTED_ERROR")
        self.assertTrue(failure["write_attempted"])

    def test_busy_gate_keeps_the_batch_report(self):
        self.attach_user_profile()
        first, _, _ = self.enroll_record("codex-busy-1", self.project)
        second, _, _ = self.enroll_record("codex-busy-2", self.project)
        server = self.fake_mcp(
            "held.append(os.open(LOCK, os.O_RDWR))\n"
            "fcntl.flock(held[-1], fcntl.LOCK_EX)\n"
            "res = {'isError': True}\n"
            "print(json.dumps({'jsonrpc': '2.0', 'id': msg['id'], 'result': res}), flush=True)"
        )
        self.environment["OBSIDIAN_MCP_TEST_HOOK_LOCK_WAIT"] = "0.5"
        result = self.backfill(
            "--apply", "--sessions", f"{first},{second}", "--mcp-command", server
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["status"], "partial")
        self.assertEqual({item["session"] for item in report["failed"]}, {first, second})
        self.assertEqual({item["reason"] for item in report["failed"]}, {"CAPTURE_GATE_BUSY"})
        attempted = [item["session"] for item in report["failed"] if item["write_attempted"]]
        self.assertEqual(len(attempted), 1)
        _, blockers = self.manual_review_blockers()
        self.assertIn("IN_FLIGHT_WRITE", blockers[attempted[0]])

    def test_expired_token_at_startup_is_named_before_any_write(self):
        self.attach_user_profile()
        session_hash, _, state_path = self.enroll_record("codex-expired-start", self.project)
        before = state_path.read_bytes()
        server = self.fake_mcp(
            "pass", initialize_error="Access token expired at 2026-12-28T19:20:20Z."
        )
        result = self.backfill(
            "--apply", "--sessions", session_hash, "--mcp-command", server
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("TOKEN_EXPIRED", result.stderr)
        self.assertEqual(state_path.read_bytes(), before)

    def test_expired_token_stops_the_batch_and_leaves_sessions_eligible(self):
        self.attach_user_profile()
        first, _, _ = self.enroll_record("codex-expired-1", self.project)
        second, _, _ = self.enroll_record("codex-expired-2", self.project)
        calls = self.directory / "expired-calls"
        server = self.fake_mcp(
            f"open({str(calls)!r}, 'a').write('call\\n')\n"
            "error = {'code': -32001, 'message': 'Access token expired at 2026-12-28T19:20:20Z.'}\n"
            "print(json.dumps({'jsonrpc': '2.0', 'id': msg['id'], 'error': error}), flush=True)"
        )
        result = self.backfill(
            "--apply", "--sessions", f"{first},{second}", "--mcp-command", server
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual({item["session"] for item in report["failed"]}, {first, second})
        self.assertEqual({item["reason"] for item in report["failed"]}, {"TOKEN_EXPIRED"})
        self.assertEqual(calls.read_text(), "call\n")
        self.assertEqual(report["remaining_eligible_count"], 2)
        self.assertEqual(report["manual_review_count"], 0)


if __name__ == "__main__":
    unittest.main()
