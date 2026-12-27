#!/usr/bin/env python3
import hashlib
import json
import os
from pathlib import Path
import runpy
import shlex
import subprocess
import sys
import unittest
from unittest import mock


fixture = runpy.run_path(str(Path(__file__).with_name("obsidian-mcp-native.test.py")))
NativeCaptureFixture = fixture["NativeCaptureFixture"]


class CodexUserCaptureTest(NativeCaptureFixture):
    test_pending_capture_allows_next_commit_without_promoting_old_evidence = (
        fixture["NativeCaptureTest"].test_pending_capture_allows_next_commit_without_promoting_old_evidence
    )
    test_capture_proof_failure_preserves_git_exit_and_never_executes_twice = (
        fixture["NativeCaptureTest"].test_capture_proof_failure_preserves_git_exit_and_never_executes_twice
    )
    test_post_git_persistence_failure_preserves_exit_and_refuses_reexecution = (
        fixture["NativeCaptureTest"].test_post_git_persistence_failure_preserves_exit_and_refuses_reexecution
    )

    def event(self, name, **extra):
        return {**super().event(name), **extra}

    def setUp(self):
        super().setUp()
        runtime = self.directory / "runtime-home"
        runtime.mkdir()
        self.environment.update(HOME=str(runtime), PYTHONDONTWRITEBYTECODE="1")
        for kind in ("CONFIG", "DATA", "STATE", "CACHE"):
            self.environment["XDG_" + kind + "_HOME"] = str(runtime / kind.lower())

    def configure(self, *extra):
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
            *extra,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def state_paths(self):
        return list(
            (self.home / "workspaces").glob(
                "*/capture-state/" + self.session_key("session-1") + ".json"
            )
        )

    def start(self, **extra):
        self.configure()
        self.hook("UserPromptSubmit", prompt="Meaningful Codex work", **extra)
        paths = self.state_paths()
        self.assertEqual(len(paths), 1)
        return paths[0]

    def session_arguments(self, path):
        plan = json.loads(path.read_bytes())["session_save"]
        return dict(
            title=plan["title"],
            folder_hint=plan["folder"],
            body="Fixture facts",
            resolved=True,
            session_link_date=plan["date"],
            idempotency_key=plan["idempotency_key"],
        )

    def receipt(self, path):
        plan = json.loads(path.read_bytes())["session_save"]
        return dict(
            status="committed",
            request_id="fixture",
            idempotency_key=plan["idempotency_key"],
            path=plan["path"],
            affected_paths=[plan["path"], plan["index"], plan["daily"]],
            warnings=[],
            recovery={"required": False, "action": ""},
            error_code=None,
            retryable=False,
        )

    def save(self, path, **extra):
        event = dict(
            tool_name="mcp__obsidian_write__obsidian_keeper_save",
            tool_use_id="session-write",
            tool_input=self.session_arguments(path),
            **extra,
        )
        self.assertEqual(self.hook("PreToolUse", **event), {})
        self.hook(
            "PostToolUse",
            **event,
            tool_response={"structuredContent": self.receipt(path)},
        )
        self.assertEqual(json.loads(path.read_bytes())["disposition"], "saved")

    def drain(self):
        result = self.cli("drain-status", "--home", str(self.home))
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_idle_codex_backlog_preserves_evidence_without_blocking_admission(self):
        legacy_path = self.start()
        legacy = json.loads(legacy_path.read_bytes())
        legacy["disposition"] = "pending"
        legacy_bytes = json.dumps(legacy).encode()
        legacy_path.write_bytes(legacy_bytes)
        native = self.load_native()
        home, profile = native.load_profile(self.home)

        def prompt(session, turn="turn-1"):
            event = self.event("UserPromptSubmit", prompt="Meaningful work")
            event.update(session_id=session, turn_id=turn)
            return json.dumps(native.hook(home, profile, event))

        with mock.patch.object(native, "MAX_DRAIN_SESSIONS", 1):
            self.assertIn("obsidian_keeper_save", prompt("idle"))
            self.assertIn("obsidian_keeper_save", prompt("new"))
            self.assertIn("PREVIOUS_CAPTURE_UNRESOLVED", prompt("session-1", "turn-next"))
            self.assertEqual(legacy_path.read_bytes(), legacy_bytes)
            self.assertFalse(self.drain()["quiescent"])

            self.assertEqual(
                self.hook(
                    "PreToolUse",
                    tool_name="mcp__obsidian_write__obsidian_keeper_save",
                    tool_use_id="writing",
                    tool_input=self.session_arguments(legacy_path),
                ),
                {},
            )
            self.assertIn("DRAIN_SESSION_LIMIT", prompt("capacity-full"))
            self.assertEqual(json.loads(legacy_path.read_bytes())["session_in_flight"], "writing")

    def seed_legacy_watcher_miss(self):
        old_state_path = self.start()
        old_state = json.loads(old_state_path.read_bytes())
        previous_position = old_state["git_watch"]
        snapshot_key = "a" * 64
        old_state["snapshots"][snapshot_key] = dict(
            call="",
            command="",
            wrapped="",
            head=previous_position["head"],
            log=previous_position["log"],
            execution_started=True,
            exit_code=0,
            capture_error="COMMIT_AMBIGUOUS",
        )
        old_state_path.write_text(json.dumps(old_state))
        active = old_state_path.with_name("active.json")
        active.write_text(
            json.dumps(dict(schemaVersion=1, session=old_state_path.stem, reason="commit_capture", since=0))
        )
        active.chmod(0o600)
        return old_state_path, active, snapshot_key

    def test_legacy_watcher_miss_cannot_block_a_new_note_write(self):
        old_state_path, active, snapshot_key = self.seed_legacy_watcher_miss()
        native = self.load_native()
        home, profile = native.load_profile(self.home)
        new_session = "fresh"
        with mock.patch.object(native, "MAX_DRAIN_SESSIONS", 1):
            event = self.event("UserPromptSubmit", prompt="Save fresh work", session_id=new_session)
            self.assertIn("obsidian_keeper_save", json.dumps(native.hook(home, profile, event)))

        child = old_state_path.parent.parent
        fresh_path = old_state_path.with_name(self.session_key(new_session) + ".json")
        self.save(fresh_path, session_id=new_session)
        self.assertEqual(json.loads(fresh_path.read_bytes())["disposition"], "saved")
        self.assertFalse(active.exists())
        [line] = (child / "watch-resolutions.jsonl").read_text().splitlines()
        record = json.loads(line)
        self.assertEqual(record["snapshot"], snapshot_key)
        self.assertEqual(record["status"], "not_captured")
        [kept] = json.loads(old_state_path.read_bytes())["watch_misses"]
        self.assertEqual(kept["snapshot"], snapshot_key)
        self.assertTrue(kept["journaled"])

    def test_unavailable_miss_journal_cannot_block_keeper_write(self):
        old_state_path, active, snapshot_key = self.seed_legacy_watcher_miss()
        journal = old_state_path.parent.parent / "watch-resolutions.jsonl"
        os.mkfifo(journal, mode=0o600)
        self.save(old_state_path)
        state = json.loads(old_state_path.read_bytes())
        self.assertEqual(state["disposition"], "saved")
        self.assertFalse(active.exists())
        self.assertEqual(state["snapshots"], {})
        [kept] = state["watch_misses"]
        self.assertEqual(kept["snapshot"], snapshot_key)
        self.assertFalse(kept["journaled"])
        self.assertTrue(self.load_native().has_commit_or_snapshot_evidence(state))

    def test_unjournaled_watch_miss_survives_user_turn_rollovers(self):
        path, _, _ = self.seed_legacy_watcher_miss()
        self.save(path)
        state = json.loads(path.read_bytes())
        [journaled] = state["watch_misses"]
        self.assertIs(journaled["journaled"], True)
        snapshot_key = "b" * 64
        state["snapshots"][snapshot_key] = journaled["before"]
        path.write_text(json.dumps(state))
        journal = path.parent.parent / "watch-resolutions.jsonl"
        journal_before = journal.read_bytes()
        journal.chmod(0o644)
        self.hook("Stop", stop_hook_active=False)
        _, unjournaled = json.loads(path.read_bytes())["watch_misses"]
        self.assertEqual(unjournaled["snapshot"], snapshot_key)
        self.assertIs(unjournaled["journaled"], False)

        binding_path = self.home / "bindings" / path.name
        for turn, paused in (("turn-2", False), ("turn-3", True)):
            with self.subTest(paused=paused):
                binding = json.loads(binding_path.read_bytes())
                binding["paused"] = paused
                binding_path.write_text(json.dumps(binding))
                output = self.hook("UserPromptSubmit", turn_id=turn, prompt="Next work")
                self.assertIn("obsidian_keeper_save", json.dumps(output))
                self.assertFalse(json.loads(binding_path.read_bytes())["paused"])
                state = json.loads(path.read_bytes())
                self.assertEqual(state["turn"], turn)
                self.assertEqual(state.get("watch_misses"), [unjournaled])
                self.assertTrue(self.load_native().has_commit_or_snapshot_evidence(state))
                self.save(path, turn_id=turn)
        self.assertEqual(journal.read_bytes(), journal_before)

    def test_paused_user_turn_skips_malformed_unjournaled_watch_miss(self):
        path, _, _ = self.seed_legacy_watcher_miss()
        journal = path.parent.parent / "watch-resolutions.jsonl"
        journal.touch(mode=0o644)
        journal.chmod(0o644)
        self.save(path)
        state = json.loads(path.read_bytes())
        [valid] = state["watch_misses"]
        self.assertIs(valid["journaled"], False)
        state["watch_misses"].append(dict(valid, observed_head="invalid"))
        path.write_text(json.dumps(state))
        binding_path = self.home / "bindings" / path.name
        binding = json.loads(binding_path.read_bytes())
        binding["paused"] = True
        binding_path.write_text(json.dumps(binding))

        result = self.cli(
            "hook", "--home", str(self.home),
            payload=dict(self.event("UserPromptSubmit", prompt="Next work"), turn_id="turn-2"),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("obsidian_keeper_save", result.stdout)
        self.assertIn("Discarded 1 malformed unjournaled watcher miss", result.stderr)
        self.assertFalse(json.loads(binding_path.read_bytes())["paused"])
        state = json.loads(path.read_bytes())
        self.assertEqual(state["turn"], "turn-2")
        self.assertEqual(state["watch_misses"], [valid])
        self.assertTrue(self.load_native().has_commit_or_snapshot_evidence(state))

    def test_legacy_watcher_miss_cannot_block_keeper_write_after_worktree_switch(self):
        self.git("commit", "--allow-empty", "-m", "base")
        old_state_path, active, _ = self.seed_legacy_watcher_miss()
        sibling = self.directory / "sibling"
        self.git("worktree", "add", "--detach", str(sibling))
        binding_path = self.home / "bindings" / old_state_path.name
        binding = json.loads(binding_path.read_bytes())
        binding["paused"] = True
        binding_path.write_text(json.dumps(binding))

        save_event = dict(
            cwd=str(sibling),
            tool_name="mcp__obsidian_write__obsidian_keeper_save",
            tool_use_id="after-worktree-switch",
            tool_input=self.session_arguments(old_state_path),
        )
        receipt = self.receipt(old_state_path)
        self.assertEqual(self.hook("PreToolUse", **save_event), {})
        self.hook("PostToolUse", **save_event, tool_response={"structuredContent": receipt})
        [rebound] = self.state_paths()
        self.assertNotEqual(rebound, old_state_path)
        self.assertEqual(json.loads(rebound.read_bytes())["disposition"], "saved")
        self.assertFalse(active.exists())
        self.assertFalse(json.loads(binding_path.read_bytes())["paused"])

    def test_watch_misses_keep_only_the_newest_entries(self):
        native = self.load_native()
        state = {"watch_misses": "corrupt"}
        keys = [f"{index:064x}" for index in range(native.MAX_PENDING + 1)]
        with mock.patch.object(native, "append_watch_resolution"):
            for key in keys:
                native.record_watch_miss(self.home, state, key, {}, None)
        self.assertEqual([miss["snapshot"] for miss in state["watch_misses"]], keys[1:])
        self.assertTrue(all(miss["journaled"] for miss in state["watch_misses"]))

    def gates(self):
        return {
            path: json.loads(path.read_bytes())["session"]
            for path in self.home.glob("workspaces/*/capture-state/active.json")
        }

    def hold_gate(self, state_path, session_key):
        active = state_path.with_name("active.json")
        active.write_text(
            json.dumps(dict(schemaVersion=1, session=session_key, reason="commit_capture", since=0))
        )
        active.chmod(0o600)
        return active

    def move_to_sibling(self, session):
        sibling = self.directory / "sibling"
        self.git("worktree", "add", "--detach", str(sibling))
        self.hook(
            "PreToolUse",
            session_id=session,
            cwd=str(sibling),
            tool_name="Bash",
            tool_use_id="after-move",
            tool_input={"command": "pwd"},
        )

    def test_worktree_move_releases_the_movers_idle_gate(self):
        self.git("commit", "--allow-empty", "-m", "base")
        path = self.start()
        self.hold_gate(path, path.stem)
        self.move_to_sibling("session-1")
        [rebound] = self.state_paths()
        self.assertNotEqual(rebound, path)
        self.assertEqual(self.gates(), {})

    def test_idle_session_move_cannot_release_another_sessions_gate(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        owner_path, owner_state, _ = self.pending_commit()
        self.assertTrue(self.load_native().has_pending_capture(owner_state))
        active = self.hold_gate(owner_path, owner_path.stem)
        self.hook("UserPromptSubmit", prompt="other work", session_id="idle")
        self.move_to_sibling("idle")
        self.assertEqual(self.gates(), {active: owner_path.stem})

    def test_new_prompt_releases_another_sessions_idle_gate(self):
        path = self.start()
        self.save(path)
        active = self.hold_gate(path, path.stem)
        self.hook("UserPromptSubmit", prompt="other work", session_id="other")
        self.assertFalse(active.exists())
        self.assertTrue(path.exists())

    def test_saved_session_with_watcher_miss_is_not_archived_by_admission(self):
        path = self.start()
        self.save(path)
        state = json.loads(path.read_bytes())
        snapshot_key = "a" * 64
        state["snapshots"][snapshot_key] = dict(
            call="",
            command="",
            wrapped="",
            head=state["git_watch"]["head"],
            log=state["git_watch"]["log"],
            execution_started=True,
            exit_code=0,
            capture_error="COMMIT_AMBIGUOUS",
        )
        path.write_text(json.dumps(state))
        self.assertEqual(self.gates(), {})
        native = self.load_native()
        home, profile = native.load_profile(self.home)
        event = self.event("UserPromptSubmit", prompt="other work", session_id="other")
        with mock.patch.object(native, "MAX_DRAIN_SESSIONS", 1):
            self.assertIn("obsidian_keeper_save", json.dumps(native.hook(home, profile, event)))
        self.assertIn(snapshot_key, json.loads(path.read_bytes())["snapshots"])
        self.assertTrue((self.home / "bindings" / path.name).exists())

    def test_gate_owner_with_malformed_commit_entry_still_counts_and_keeps_gate(self):
        path = self.start()
        state = json.loads(path.read_bytes())
        state["commits"]["b" * 40] = {"status": "committed"}
        path.write_text(json.dumps(state))
        active = self.hold_gate(path, path.stem)
        native = self.load_native()
        home, profile = native.load_profile(self.home)
        event = self.event("UserPromptSubmit", prompt="other work", session_id="other")
        with mock.patch.object(native, "MAX_DRAIN_SESSIONS", 1):
            self.assertIn("DRAIN_SESSION_LIMIT", json.dumps(native.hook(home, profile, event)))
        with mock.patch.object(native, "MAX_DRAIN_SESSIONS", 2):
            self.assertIn("obsidian_keeper_save", json.dumps(native.hook(home, profile, event)))
        self.assertEqual(self.gates(), {active: path.stem})

    def resolve_watcher_snapshot(self, path, snapshot_key):
        return self.cli(
            "resolve-snapshot",
            "--home",
            str(self.home),
            "--session",
            path.stem,
            "--snapshot",
            snapshot_key,
            "--verification",
            "command-stopped-and-history-inspected",
        )

    def test_resolving_watcher_snapshot_journals_the_miss(self):
        path, _, snapshot_key = self.seed_legacy_watcher_miss()
        resolved = self.resolve_watcher_snapshot(path, snapshot_key)
        self.assertEqual(resolved.returncode, 0, resolved.stderr)
        state = json.loads(path.read_bytes())
        self.assertEqual(state["snapshots"], {})
        [kept] = state["watch_resolutions"]
        self.assertEqual(kept["snapshot"], snapshot_key)
        [line] = (path.parent.parent / "watch-resolutions.jsonl").read_text().splitlines()
        self.assertEqual(json.loads(line), kept)

    def test_resolving_watcher_snapshot_refuses_an_unsafe_journal(self):
        for variant in ("mode", "hardlink"):
            with self.subTest(variant=variant):
                if variant != "mode":
                    self.tearDown()
                    self.setUp()
                path, _, snapshot_key = self.seed_legacy_watcher_miss()
                journal = path.parent.parent / "watch-resolutions.jsonl"
                journal.write_text("")
                if variant == "mode":
                    journal.chmod(0o644)
                else:
                    journal.chmod(0o600)
                    os.link(journal, self.directory / "journal-alias")
                before = path.read_bytes()
                resolved = self.resolve_watcher_snapshot(path, snapshot_key)
                self.assertNotEqual(resolved.returncode, 0)
                self.assertIn("PRIVATE_FILE_INVALID", resolved.stdout + resolved.stderr)
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual(journal.read_text(), "")

    def test_idle_codex_record_with_invalid_evidence_still_counts(self):
        path = self.start()
        state = json.loads(path.read_bytes())
        state["snapshots"] = []
        original = json.dumps(state).encode()
        path.write_bytes(original)
        native = self.load_native()
        home, profile = native.load_profile(self.home)
        event = self.event("UserPromptSubmit", prompt="Work in another session")
        event["session_id"] = "unrelated"

        with mock.patch.object(native, "MAX_DRAIN_SESSIONS", 1):
            self.assertIn("DRAIN_SESSION_LIMIT", json.dumps(native.hook(home, profile, event)))
        with mock.patch.object(native, "MAX_DRAIN_SESSIONS", 2):
            self.assertIn("obsidian_keeper_save", json.dumps(native.hook(home, profile, event)))
        self.assertEqual(path.read_bytes(), original)

    def crash_publication(self, phase, event):
        program = """
import os, json, runpy, sys
from pathlib import Path
script, home, phase = sys.argv[1:]
replace = os.replace
def interrupted(source, target):
    target = Path(target)
    wanted = (
        (phase == 'descriptor' and target.name == 'capture-profile.json' and target.parent.parent.name == 'provisioning')
        or (phase == 'state' and target.parent.name == 'capture-state' and target.suffix == '.json')
        or (phase in ('binding', 'enrolled') and target.parent.name == 'bindings'
            and json.loads(Path(source).read_bytes())['enrolled'] == (phase == 'enrolled'))
        or (phase == 'continuation' and target.parent.name == 'bindings'
            and 'continuationCapture' in json.loads(Path(source).read_bytes()))
    )
    if wanted:
        os._exit(73)
    return replace(source, target)
os.replace = interrupted
sys.argv = [script, 'hook', '--home', home]
runpy.run_path(script, run_name='__main__')
"""
        result = subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                program,
                str(self.bundle / "bin/obsidian-mcp-native"),
                str(self.home),
                phase,
            ],
            input=json.dumps(event),
            env=self.environment,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 73, result.stderr + result.stdout)

    def test_native_turns_duplicates_and_matching_receipts(self):
        for turn in ("turn-1", "bcefc5b2-19b6-4436-a477-14141b178ddb"):
            with self.subTest(turn=turn):
                self.home = self.directory / turn
                path = self.start(turn_id=turn)
                original = path.read_bytes()
                self.assertEqual(json.loads(original)["turn"], turn)
                self.assertNotIn("claude_transcript", json.loads(original))
                self.hook(
                    "UserPromptSubmit", turn_id=turn, prompt="Meaningful Codex work"
                )
                self.assertEqual(path.read_bytes(), original)
                self.hook("SessionStart", turn_id=None)
                self.assertEqual(path.read_bytes(), original)
                self.save(path, turn_id=turn)
                saved = path.read_bytes()
                self.hook(
                    "UserPromptSubmit", turn_id=turn, prompt="Meaningful Codex work"
                )
                self.assertEqual(path.read_bytes(), saved)
                self.assertTrue(self.drain()["quiescent"])
                self.hook("UserPromptSubmit", turn_id="turn-next", prompt="Next work")
                self.assertEqual(json.loads(path.read_bytes())["turn"], "turn-next")
                self.assertEqual(
                    json.loads(path.read_bytes())["disposition"], "open"
                )

    def test_pending_new_prompt_retains_payload_and_allows_original_receipt(self):
        path = self.start()
        event = dict(
            tool_name="mcp__obsidian_write__obsidian_keeper_save",
            tool_use_id="inflight",
            tool_input=self.session_arguments(path),
        )
        self.hook("PreToolUse", **event)
        original = path.read_bytes()
        output = self.hook("UserPromptSubmit", turn_id="turn-2", prompt="Next work")
        self.assertNotIn("decision", output)
        self.assertIn("PREVIOUS_CAPTURE_UNRESOLVED", json.dumps(output))
        self.assertEqual(path.read_bytes(), original)
        self.hook(
            "PostToolUse",
            **event,
            tool_response={"structuredContent": self.receipt(path)},
        )
        self.assertEqual(json.loads(path.read_bytes())["disposition"], "saved")
        self.assertTrue(self.drain()["quiescent"])

    def test_alias_call_payload_and_receipt_mismatches_never_acknowledge_success(self):
        path = self.start()
        arguments = self.session_arguments(path)
        event = dict(
            tool_name="mcp__obsidian_write__obsidian_keeper_save",
            tool_use_id="write",
            tool_input=arguments,
        )
        for tool in (
            "mcp__obsidian-write__obsidian_keeper_save",
            "obsidian_keeper_save",
        ):
            before = path.read_bytes()
            self.hook(
                "PostToolUse",
                **dict(event, tool_name=tool),
                tool_response={"structuredContent": self.receipt(path)},
            )
            self.assertEqual(path.read_bytes(), before)
        self.hook("PreToolUse", **event)
        before = path.read_bytes()
        self.hook(
            "PostToolUse",
            **dict(event, tool_use_id="wrong-call"),
            tool_response={"structuredContent": self.receipt(path)},
        )
        self.assertEqual(path.read_bytes(), before)
        self.hook(
            "PostToolUse",
            **dict(event, tool_input=dict(arguments, body="Changed")),
            tool_response={"structuredContent": self.receipt(path)},
        )
        self.assertEqual(json.loads(path.read_bytes())["disposition"], "pending")
        for receipt in (
            {"structuredContent": dict(self.receipt(path), path="Other.md")},
            self.receipt(path),
            [{"type": "text", "text": json.dumps(self.receipt(path))}],
            {"structuredContent": self.receipt(path), "isError": True},
        ):
            self.hook("PostToolUse", **event, tool_response=receipt)
            state = json.loads(path.read_bytes())
            self.assertEqual(state["disposition"], "pending")
            self.assertTrue(state["session_recovery"])
        self.assertFalse(self.drain()["quiescent"])

    def test_reconcile_in_flight_session_strictly_checks_vault(self):
        path = self.start()
        plan = json.loads(path.read_bytes())["session_save"]
        event = dict(
            tool_name="mcp__obsidian_write__obsidian_keeper_save",
            tool_use_id="write-reconcile",
            tool_input=self.session_arguments(path),
        )
        self.hook("PreToolUse", **event)
        state = json.loads(path.read_bytes())
        self.assertEqual(state["session_in_flight"], "write-reconcile")
        self.assertEqual(state["disposition"], "pending")

        # An unrelated file in project or cwd does NOT reconcile the session
        (self.project / plan["path"]).parent.mkdir(parents=True, exist_ok=True)
        (self.project / plan["path"]).write_text("Fixture facts")
        drain = self.drain()
        self.assertFalse(drain["quiescent"])
        state = json.loads(path.read_bytes())
        self.assertEqual(state["disposition"], "pending")

        # Set vault path
        vault = self.directory / "test-vault"
        vault.mkdir()
        self.environment["OBSIDIAN_VAULT_PATH"] = str(vault)

        # Still not reconciled until idempotency record or note in vault
        drain = self.drain()
        self.assertFalse(drain["quiescent"])

        # Create committed keeper idempotency record in vault
        idem_key = plan["idempotency_key"]
        stream = f"{len(idem_key)}:{idem_key}\n"
        kh = hashlib.sha256(stream.encode("utf-8")).hexdigest()
        rec_dir = vault / ".obsidian" / "keeper-idempotency"
        rec_dir.mkdir(parents=True, exist_ok=True)
        (rec_dir / kh).write_text("payload_hash\ncommitted\n")

        # Drain status or next hook reconciles the in-flight session
        drain = self.drain()
        self.assertTrue(drain["quiescent"])
        state = json.loads(path.read_bytes())
        self.assertEqual(state["disposition"], "saved")
        self.assertFalse(state.get("session_in_flight"))

        # Note content containing idempotency key does NOT reconcile (no substring matching)
        self.hook("UserPromptSubmit", turn_id="turn-id-2", prompt="Second turn")
        path2 = self.state_paths()[0]
        plan2 = json.loads(path2.read_bytes())["session_save"]
        event2 = dict(
            tool_name="mcp__obsidian_write__obsidian_keeper_save",
            tool_use_id="write-reconcile-2",
            tool_input=self.session_arguments(path2),
        )
        self.hook("PreToolUse", **event2)
        state2 = json.loads(path2.read_bytes())
        self.assertEqual(state2["session_in_flight"], "write-reconcile-2")
        (vault / plan2["path"]).parent.mkdir(parents=True, exist_ok=True)
        (vault / plan2["path"]).write_text(f"# Note\n{plan2['idempotency_key']}\n")
        drain = self.drain()
        self.assertFalse(drain["quiescent"])

        # Uncommitted record in keeper does NOT reconcile
        idem_key2 = plan2["idempotency_key"]
        stream2 = f"{len(idem_key2)}:{idem_key2}\n"
        kh2 = hashlib.sha256(stream2.encode("utf-8")).hexdigest()
        (rec_dir / kh2).write_text("payload_hash\npending\n")
        drain = self.drain()
        self.assertFalse(drain["quiescent"])

        # Once committed, keeper record reconciles
        (rec_dir / kh2).write_text("payload_hash\ncommitted\n")
        drain = self.drain()
        self.assertTrue(drain["quiescent"])
        state2 = json.loads(path2.read_bytes())
        self.assertEqual(state2["disposition"], "saved")
        self.assertFalse(state2.get("session_in_flight"))

    def test_paused_workspace_pretool_suppression(self):
        path = self.start()
        binding_file = self.home / "bindings" / (path.stem + ".json")
        binding = json.loads(binding_file.read_bytes())
        binding["paused"] = True
        binding_file.write_text(json.dumps(binding))

        # Non-commit command on paused workspace returns empty dict (suppresses advisory)
        non_commit = dict(
            tool_name="Bash",
            tool_use_id="bash-ls",
            tool_input=dict(command="ls -la"),
        )
        res = self.hook("PreToolUse", **non_commit)
        self.assertEqual(res, {})

        # Commit command on paused workspace still triggers validation and execute-commit wrapping
        commit_cmd = dict(
            tool_name="Bash",
            tool_use_id="bash-commit",
            tool_input=dict(command="git commit -m 'test'"),
        )
        res_commit = self.hook("PreToolUse", **commit_cmd)
        self.assertIn("execute-commit", json.dumps(res_commit))

    def test_binding_auto_unpause_on_reconciliation(self):
        path = self.start()
        binding_file = self.home / "bindings" / (path.stem + ".json")
        binding = json.loads(binding_file.read_bytes())
        binding["paused"] = True
        binding_file.write_text(json.dumps(binding))

        # Set vault path
        vault = self.directory / "test-vault"
        vault.mkdir(exist_ok=True)
        self.environment["OBSIDIAN_VAULT_PATH"] = str(vault)

        # Start in-flight save tool call
        plan = json.loads(path.read_bytes())["session_save"]
        event = dict(
            tool_name="mcp__obsidian_write__obsidian_keeper_save",
            tool_use_id="write-reconcile-unpause",
            tool_input=self.session_arguments(path),
        )
        self.hook("PreToolUse", **event)

        # Negative control: with no committed record in vault, binding remains paused
        non_commit = dict(
            tool_name="Bash",
            tool_use_id="bash-check",
            tool_input=dict(command="pwd"),
        )
        self.hook("PreToolUse", **non_commit)
        binding_mid = json.loads(binding_file.read_bytes())
        self.assertTrue(binding_mid["paused"])

        # Create committed keeper record in vault
        idem_key = plan["idempotency_key"]
        stream = f"{len(idem_key)}:{idem_key}\n"
        kh = hashlib.sha256(stream.encode("utf-8")).hexdigest()
        rec_dir = vault / ".obsidian" / "keeper-idempotency"
        rec_dir.mkdir(parents=True, exist_ok=True)
        (rec_dir / kh).write_text("payload_hash\ncommitted\n")

        # Non-commit command triggers reconciliation in user_hook and unpauses binding
        self.hook("PreToolUse", **non_commit)
        binding_after = json.loads(binding_file.read_bytes())
        self.assertFalse(binding_after["paused"])

    def test_stop_on_unconfirmed_in_flight_sets_session_recovery(self):
        path = self.start()
        event = dict(
            tool_name="mcp__obsidian_write__obsidian_keeper_save",
            tool_use_id="unconfirmed-inflight",
            tool_input=self.session_arguments(path),
        )
        self.hook("PreToolUse", **event)
        state_before = json.loads(path.read_bytes())
        self.assertEqual(state_before["session_in_flight"], "unconfirmed-inflight")

        # Stop without vault confirmation clears in_flight but sets session_recovery
        self.hook("Stop", stop_hook_active=True)
        state_after = json.loads(path.read_bytes())
        self.assertFalse(state_after.get("session_in_flight"))
        self.assertTrue(state_after.get("session_recovery"))

    def test_workspace_binding_git_subdirectories_and_directory_session_only(self):
        nested = self.project / "nested"
        nested.mkdir()
        alias = self.directory / "alias"
        alias.symlink_to(nested, target_is_directory=True)
        path = self.start(cwd=str(alias))
        first = path.read_bytes()
        self.hook(
            "UserPromptSubmit", cwd=str(self.project), prompt="Meaningful Codex work"
        )
        self.assertEqual(path.read_bytes(), first)
        other = self.directory / "other"
        other.mkdir()
        subprocess.run(
            ["git", "-C", str(other), "init"],
            env=self.environment,
            capture_output=True,
            check=True,
        )
        refused = self.hook(
            "UserPromptSubmit", cwd=str(other), turn_id="turn-2", prompt="Move"
        )
        self.assertIn("SESSION_WORKSPACE_CHANGED", json.dumps(refused))
        self.assertEqual(path.read_bytes(), first)
        self.hook(
            "UserPromptSubmit",
            cwd=str(other),
            session_id="independent",
            prompt="Other work",
        )
        plain = self.directory / "plain"
        plain.mkdir()
        output = self.hook(
            "UserPromptSubmit",
            cwd=str(plain),
            session_id="plain",
            prompt="Session work",
        )
        self.assertIn("session-only", json.dumps(output))
        profiles = [
            json.loads(p.read_bytes())
            for p in (self.home / "workspaces").glob("*/capture-profile.json")
        ]
        self.assertEqual(
            {p["project"] for p in profiles},
            {str(self.project), str(other), str(plain)},
        )
        self.assertEqual(len(profiles), 3)
        plain_path = next(
            (self.home / "workspaces").glob(
                "*/capture-state/" + self.session_key("plain") + ".json"
            )
        )
        self.save(plain_path, session_id="plain", cwd=str(plain))
        before = plain_path.read_bytes()
        denied = self.hook(
            "PreToolUse",
            cwd=str(plain),
            session_id="plain",
            tool_name="mcp__obsidian_write__obsidian_daily_append",
            tool_input={"skip_if_hash": "f" * 40},
        )
        self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")
        rejected = self.cli(
            "prepare",
            "--home",
            str(self.home),
            "--session",
            plain_path.stem,
            "--commit",
            "f" * 64,
            payload={"context": ["No Git"]},
        )
        self.assertIn("DIRECTORY_SESSION_ONLY", rejected.stderr)
        self.assertEqual(plain_path.read_bytes(), before)

    def test_interrupted_enrollment_reconciles_native_turn_without_transcript(self):
        for phase in ("descriptor", "binding", "state", "enrolled"):
            with self.subTest(phase=phase):
                self.home = self.directory / phase
                self.configure()
                event = self.event(
                    "UserPromptSubmit",
                    prompt="Recover original",
                    turn_id="native-turn-uuid",
                )
                self.crash_publication(phase, event)
                self.assertTrue(list(self.home.rglob(".capture-*")))
                self.assertFalse(self.drain()["complete"])
                self.hook(
                    "UserPromptSubmit",
                    prompt="Recover original",
                    turn_id="native-turn-uuid",
                )
                (path,) = self.state_paths()
                self.assertEqual(
                    json.loads(path.read_bytes())["turn"], "native-turn-uuid"
                )
                self.assertEqual(list(self.home.rglob(".capture-*")), [])
                self.save(path, turn_id="native-turn-uuid")
                self.assertTrue(self.drain()["quiescent"])

    def test_enrollment_recovery_refuses_malformed_unjournaled_watch_miss(self):
        self.configure()
        event = self.event("UserPromptSubmit", prompt="Recover original")
        self.crash_publication("enrolled", event)
        (path,) = self.state_paths()
        binding = self.home / "bindings" / path.name
        unpublished = binding.read_bytes()
        self.assertFalse(json.loads(unpublished)["enrolled"])
        (candidate,) = binding.parent.glob(".capture-*")
        self.assertTrue(json.loads(candidate.read_bytes())["enrolled"])

        state = json.loads(path.read_bytes())
        state["watch_misses"] = [
            dict(
                snapshot="b" * 64,
                before={},
                observed_head="invalid",
                source="watcher",
                status="not_captured",
                journaled=False,
            )
        ]
        path.write_text(json.dumps(state))

        output = self.hook("SessionStart", turn_id=None)

        self.assertIn("ENROLLMENT_PUBLICATION_INVALID", json.dumps(output))
        self.assertEqual(binding.read_bytes(), unpublished)
        self.assertTrue(candidate.exists())

    def continuation_fixture(self):
        path = self.start()
        stopped = self.hook("Stop", stop_hook_active=False)
        self.assertEqual(stopped["decision"], "block")
        frozen = path.read_bytes()
        self.hook("UserPromptSubmit", turn_id="turn-new", prompt="New work")
        self.assertEqual(path.read_bytes(), frozen)
        event = self.event(
            "UserPromptSubmit",
            turn_id="continuation-turn",
            prompt="OBSIDIAN_MCP_CONTINUE:turn-1\nComplete original capture",
        )
        return path, frozen, event

    def test_interrupted_continuation_retains_original_native_identity(self):
        path, frozen, event = self.continuation_fixture()
        self.crash_publication("continuation", event)
        self.hook("SessionStart", turn_id=None)
        self.assertEqual(path.read_bytes(), frozen)
        self.assertEqual(list(self.home.rglob(".capture-*")), [])
        binding = json.loads(
            (self.home / "bindings" / (path.stem + ".json")).read_bytes()
        )
        self.assertFalse(binding["paused"])
        self.assertRegex(binding["continuationCapture"], "^[0-9a-f]{64}$")
        self.save(path, turn_id="continuation-turn")
        self.assertTrue(self.drain()["quiescent"])

    def test_tampered_continuation_state_or_binding_keeps_evidence_and_refuses_recovery(
        self,
    ):
        for damage in ("turn", "transcript", "plan", "session", "python", "binding"):
            with self.subTest(damage=damage):
                self.home = self.directory / damage
                path, _, event = self.continuation_fixture()
                self.crash_publication("continuation", event)
                (candidate,) = self.home.rglob(".capture-*")
                state = json.loads(path.read_bytes())
                if damage == "binding":
                    value = json.loads(candidate.read_bytes())
                    value["project"] = str(self.directory / "other")
                    candidate.write_text(json.dumps(value))
                else:
                    if damage == "plan":
                        state["session_save"]["folder"] = "Other"
                    elif damage == "transcript":
                        state["claude_transcript"] = "f" * 64
                    else:
                        state[damage] = "tampered"
                    path.write_text(json.dumps(state))
                frozen = path.read_bytes()
                binding = self.home / "bindings" / (path.stem + ".json")
                before_binding = binding.read_bytes()
                output = self.hook("SessionStart", turn_id=None)
                self.assertNotIn("obsidian_keeper_save", json.dumps(output))
                self.assertEqual(path.read_bytes(), frozen)
                self.assertEqual(binding.read_bytes(), before_binding)
                self.assertTrue(candidate.exists())

    def test_subdirectory_commit_execution_preserves_prepare_requirement_and_codex_output(
        self,
    ):
        nested = self.project / "nested"
        nested.mkdir()
        path = self.start(cwd=str(nested))
        (nested / "file.txt").write_text("fixture\n")
        self.git("add", "nested/file.txt")
        hooks = self.directory / "empty-hooks"
        hooks.mkdir()
        self.git("config", "core.hooksPath", str(hooks))
        event = dict(
            cwd=str(nested),
            tool_name="Bash",
            tool_use_id="commit-call",
            tool_input={"command": "git commit -m fixture -- file.txt"},
        )
        rewritten = self.hook("PreToolUse", **event)
        self.assertEqual(rewritten["hookSpecificOutput"]["permissionDecision"], "allow")
        command = rewritten["hookSpecificOutput"]["updatedInput"]["command"]
        executed = subprocess.run(
            shlex.split(command),
            env=self.environment,
            cwd=nested,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(executed.returncode, 0, executed.stderr)
        self.hook("PostToolUse", **event, tool_response=executed.stdout)
        state = json.loads(path.read_bytes())
        (commit,) = state["commits"]
        self.assertEqual(
            state["commits"][commit]["metadata"]["hash"],
            self.git("rev-parse", "HEAD").stdout.strip(),
        )
        consumer = runpy.run_path(str(self.bundle / "bin/obsidian-mcp-capture-commit"))
        _, arguments = consumer["capture_arguments"](
            state["commits"][commit]["metadata"], ["Fixture fact"]
        )
        frozen = path.read_bytes()
        advisory = self.hook("UserPromptSubmit", turn_id="next-turn", prompt="New work")
        self.assertIn("PREVIOUS_CAPTURE_UNRESOLVED", json.dumps(advisory))
        self.assertEqual(path.read_bytes(), frozen)
        self.hook(
            "PreToolUse",
            tool_name="mcp__obsidian_write__obsidian_daily_append",
            tool_input=arguments,
        )
        self.assertEqual(path.read_bytes(), frozen)
        prepared = self.prepare(path, commit)
        self.assertEqual(prepared.returncode, 0, prepared.stderr)
        arguments = json.loads(prepared.stdout)["arguments"]
        self.append_event(arguments)
        self.assertEqual(
            json.loads(path.read_bytes())["commits"][commit]["status"], "committed"
        )
        self.save(path)
        self.assertTrue(self.drain()["quiescent"])

    def test_prepare_settles_proven_commit_after_head_moves(self):
        self.git("commit", "--allow-empty", "-m", "initial")
        self.git("branch", "other")
        self.start()
        path, state, commit = self.pending_commit()
        self.save(path)
        pending = state["commits"][commit]
        self.git("switch", "other")
        self.assertIn(
            "PREVIOUS_CAPTURE_UNRESOLVED",
            json.dumps(self.hook("UserPromptSubmit", turn_id="next", prompt="New work")),
        )

        context = ["Implemented fixture change", "Verified production entry point"]
        prepared = self.prepare(path, commit, {"context": context})
        self.assertEqual(prepared.returncode, 0, prepared.stderr)
        arguments = json.loads(prepared.stdout)["arguments"]
        self.assertEqual(arguments["target_path"], pending["capture_path"])
        self.assertEqual(arguments["skip_if_hash"], pending["metadata"]["hash"])
        self.assertEqual(
            arguments["content"],
            '- Branch: "native-fixture"\n- Implemented fixture change\n- Verified production entry point',
        )
        replay = self.prepare(path, commit, {"context": context})
        self.assertEqual(replay.returncode, 0, replay.stderr)
        self.assertEqual(json.loads(replay.stdout), json.loads(prepared.stdout))
        self.append_event(arguments)
        self.assertEqual(
            json.loads(path.read_bytes())["commits"][commit]["status"], "committed"
        )
        self.assertIn(
            "obsidian_keeper_save",
            json.dumps(self.hook("UserPromptSubmit", turn_id="next", prompt="New work")),
        )
        self.save(path, turn_id="next")

    def test_prepare_settles_proven_commit_on_unborn_branch(self):
        self.start()
        path, state, commit = self.pending_commit()
        self.save(path)
        original_hash = state["commits"][commit]["metadata"]["hash"]
        self.git("switch", "--orphan", "new-root")
        self.assertEqual(self.git("cat-file", "-t", original_hash).stdout.strip(), "commit")
        prepared = self.prepare(path, commit)
        self.assertEqual(prepared.returncode, 0, prepared.stderr)
        arguments = json.loads(prepared.stdout)["arguments"]
        self.assertEqual(arguments["skip_if_hash"], original_hash)
        self.append_event(arguments)
        self.assertEqual(
            json.loads(path.read_bytes())["commits"][commit]["status"], "committed"
        )
        self.assertIn(
            "obsidian_keeper_save",
            json.dumps(self.hook("UserPromptSubmit", turn_id="next", prompt="New work")),
        )

    def test_prepare_preserves_verified_source_commit_after_managed_rebind(self):
        self.start()
        _, state, commit = self.pending_commit()
        self.move_to_sibling("session-1")
        (rebound,) = self.state_paths()
        prepared = self.prepare(rebound, commit)
        self.assertEqual(prepared.returncode, 0, prepared.stderr)
        arguments = json.loads(prepared.stdout)["arguments"]
        self.assertEqual(
            arguments["skip_if_hash"], state["commits"][commit]["metadata"]["hash"]
        )
        hook = self.hook
        with mock.patch.object(
            self, "hook", side_effect=lambda name, **kwargs: hook(
                name, cwd=str(self.directory / "sibling"), **kwargs
            )
        ):
            self.append_event(arguments)
        self.assertEqual(
            json.loads(rebound.read_bytes())["commits"][commit]["status"], "committed"
        )

    def test_prepare_rejects_malformed_retained_event_without_writing_state(self):
        self.start()
        path, state, commit = self.pending_commit()
        state["commits"][commit]["event"] = None
        before = json.dumps(state).encode()
        path.write_bytes(before)
        rejected = self.prepare(path, commit)
        self.assertEqual(rejected.returncode, 64)
        self.assertIn("COMMIT_EVENT_REJECTED", rejected.stderr)
        self.assertNotIn("Traceback", rejected.stderr)
        self.assertEqual(path.read_bytes(), before)

    def test_prepare_preserves_pending_commit_if_repository_identity_changes(self):
        self.git("remote", "add", "origin", "https://github.com/fixture/original")
        self.start()
        path, _, commit = self.pending_commit()
        self.git("commit", "--allow-empty", "-m", "later")
        self.git("remote", "set-url", "origin", "https://github.com/fixture/different")
        before = path.read_bytes()
        rejected = self.prepare(path, commit)
        self.assertEqual(rejected.returncode, 64)
        self.assertIn("COMMIT_EVENT_REJECTED", rejected.stderr)
        self.assertEqual(path.read_bytes(), before)

    def test_tampered_archived_capture_refuses_restore_and_fresh_enrollment(self):
        path = self.start()
        self.save(path)
        self.hook("UserPromptSubmit", session_id="other-session", prompt="Other work")
        directory = self.home / "archive" / path.stem
        index = json.loads((directory / "index.json").read_bytes())
        archive = directory / (index["generation"] + ".json")
        archived = json.loads(archive.read_bytes())
        self.assertEqual(archived["state"]["turn"], "turn-1")
        archived["state"]["turn"] = "tampered"
        archive.write_text(json.dumps(archived))
        frozen = archive.read_bytes()
        output = self.hook("UserPromptSubmit", turn_id="new-turn", prompt="Resume")
        self.assertIn("RETENTION_ARCHIVE_INVALID", json.dumps(output))
        self.assertEqual(archive.read_bytes(), frozen)
        self.assertFalse(path.exists())
        self.assertEqual(
            self.cli("drain-status", "--home", str(self.home)).returncode, 64
        )

    def test_codex_project_attach_and_isolated_user_or_directory_create_remain_unsupported(
        self,
    ):
        for operation, options in (
            ("attach", ["--scope", "project", "--project", str(self.project)]),
            ("create", ["--scope", "user"]),
            ("create", ["--project-mode", "directory", "--project", str(self.project)]),
        ):
            with self.subTest(operation=operation, options=options):
                result = self.cli(
                    operation,
                    "--host",
                    "codex",
                    "--home",
                    str(self.home),
                    "--folder",
                    "Sessions",
                    "--release-sha256",
                    self.digest,
                    *options,
                )
                self.assertEqual(result.returncode, 64)
                self.assertFalse(self.home.exists())

    def test_attached_discriminator_and_child_ownership_cannot_be_reinterpreted_as_isolated(
        self,
    ):
        path = self.start()
        descriptor = self.home / "capture-profile.json"
        before = descriptor.read_bytes()
        for changes in (
            {"profileMode": "isolated"},
            {"files": {"AGENTS.md": "f" * 64}},
            {"config": {}},
            {"scope": "project"},
        ):
            value = dict(json.loads(before), **changes)
            descriptor.write_text(json.dumps(value))
            result = self.cli("profile-status", "--home", str(self.home))
            self.assertEqual(result.returncode, 64)
        descriptor.write_bytes(before)
        child = path.parent.parent
        for operation in ("run", "disable"):
            result = self.cli(operation, "--home", str(child))
            self.assertEqual(result.returncode, 64)
            self.assertIn(
                "ATTACHED_PROFILE_" + operation.upper() + "_UNSUPPORTED", result.stderr
            )

    def test_attached_user_capabilities_and_lifecycle_leave_host_files_unchanged(self):
        ordinary = self.directory / "ordinary-codex"
        ordinary.mkdir()
        (ordinary / "config.toml").write_text('model = "fixture"\n')
        (ordinary / "hooks.json").write_text('{"hooks":{}}\n')
        (ordinary / "AGENTS.md").write_text("Ordinary instructions\n")
        (self.project / "AGENTS.md").write_text("Workspace instructions\n")
        self.environment["CODEX_HOME"] = str(ordinary)
        before = {
            p: p.read_bytes() for p in (*ordinary.iterdir(), self.project / "AGENTS.md")
        }
        capabilities = self.cli("capabilities", "--release-sha256", self.digest)
        self.assertEqual(capabilities.returncode, 0, capabilities.stderr)
        result = json.loads(capabilities.stdout)
        self.assertEqual(result["captureScopes"]["codex"], ["project", "user"])
        self.assertEqual(result["projectModes"]["codex"], ["git"])
        self.assertEqual(result["attachedCaptureScopes"]["codex"], ["user"])
        self.assertEqual(result["userWorkspaceModes"]["codex"], ["git", "directory"])
        self.assertEqual(result["promptIdentities"]["codex"], "native-turn-id")
        self.configure()
        descriptor = json.loads((self.home / "capture-profile.json").read_bytes())
        self.assertEqual(descriptor["profileMode"], "attached")
        self.assertEqual(descriptor["files"], {})
        self.assertEqual(descriptor["host"], "codex")
        self.assertNotIn("config", descriptor)
        self.assertNotIn("project", descriptor)
        status = self.cli("profile-status", "--home", str(self.home))
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertEqual(json.loads(status.stdout)["profileMode"], "attached")
        for operation, error in (
            ("run", "ATTACHED_PROFILE_RUN_UNSUPPORTED"),
            ("disable", "ATTACHED_PROFILE_DISABLE_UNSUPPORTED"),
        ):
            refused = self.cli(operation, "--home", str(self.home))
            self.assertEqual(refused.returncode, 64, refused.stderr)
            self.assertIn(error, refused.stderr)
        self.assertEqual(before, {p: p.read_bytes() for p in before})
        self.assertEqual(
            set(p.name for p in self.home.iterdir()),
            {"capture-profile.json", "capture-state", "workspaces", "bindings"},
        )
        self.hook("UserPromptSubmit", prompt="Capture with existing host configuration")
        (path,) = self.state_paths()
        self.save(path)
        self.assertEqual(before, {p: p.read_bytes() for p in before})


if __name__ == "__main__":
    unittest.main()
