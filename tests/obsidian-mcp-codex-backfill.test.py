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
import unittest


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
        # Copy server/ into cls.bundle if not present, or rely on repo dist/stdio.mjs
        # Pack bundle already mirrors packages/client; copy dist/stdio.mjs into bundle/server for bundle-mode testing
        server_dir = self.bundle / "server"
        if not server_dir.exists():
            server_dir.mkdir(parents=True)
            shutil.copy2(ROOT / "dist" / "stdio.mjs", server_dir / "stdio.mjs")
            if (ROOT / "helpers").exists():
                shutil.copytree(ROOT / "helpers", server_dir / "helpers")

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
        res = {"protocolVersion": "2024-11-05", "capabilities": {}, "serverInfo": {"name": "fail", "version": "1"}}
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


if __name__ == "__main__":
    unittest.main()
