#!/usr/bin/env python3
from contextlib import contextmanager
import fcntl
import datetime
import hashlib
import io
import json
import os
import re
import runpy
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]


REPAIR_STATE_HINT = (
    "takeover --repair-state --session <session> "
    "--verification command-stopped-and-history-inspected"
)


WATCH_NOTICE = "Obsidian commit history check unavailable"


class NativeCaptureFixture(unittest.TestCase):
    expected_rewrite_decision = "allow"
    initialize_git = True

    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.root = Path(cls.temporary.name).resolve()
        cls.bundle = cls.root / "client"
        subprocess.run(
            [
                "python3",
                str(ROOT / "scripts/pack-obsidian-mcp-client.py"),
                "--output",
                str(cls.bundle),
            ],
            check=True,
            capture_output=True,
        )
        cls.digest = hashlib.sha256(
            (cls.bundle / "release.json").read_bytes()
        ).hexdigest()

    @classmethod
    def tearDownClass(cls):
        cls.temporary.cleanup()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=self.root)
        self.directory = Path(self.temp.name)
        self.project = self.directory / "project"
        self.project.mkdir()
        self.home = self.directory / "codex"
        self.environment = dict(
            os.environ,
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_AUTHOR_NAME="Fixture",
            GIT_AUTHOR_EMAIL="fixture@example.invalid",
            GIT_COMMITTER_NAME="Fixture",
            GIT_COMMITTER_EMAIL="fixture@example.invalid",
        )
        if self.initialize_git:
            self.git("init", "-b", "native-fixture")

    def tearDown(self):
        self.temp.cleanup()

    def git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.project), *args],
            env=self.environment,
            text=True,
            capture_output=True,
            check=True,
        )

    def cli(self, *args, payload=None, timeout=30):
        return subprocess.run(
            [str(self.bundle / "bin/obsidian-mcp-native"), *args],
            input=json.dumps(payload) if payload is not None else "",
            env=self.environment,
            text=True,
            capture_output=True,
            timeout=timeout,
        )

    def configure(self, **extra):
        result = self.cli(
            "create",
            "--home",
            str(self.home),
            "--project",
            str(self.project),
            "--folder",
            "Projects/Development/fixture/native",
            "--release-sha256",
            extra.get("digest", self.digest),
            *(["--project-mode", extra["mode"]] if "mode" in extra else []),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def event(self, name, **extra):
        return dict(
            session_id="session-1",
            turn_id="turn-1",
            cwd=str(self.project),
            hook_event_name=name,
            **extra,
        )

    def session_key(self, name):
        return hashlib.sha256(name.encode()).hexdigest()

    def state_paths(self):
        return [
            path
            for path in (self.home / "capture-state").glob("*.json")
            if path.name != "active.json"
        ]

    def hook(self, name, *, timeout=30, **extra):
        if extra.get("tool_name", "").startswith("mcp__"):
            extra.setdefault("tool_use_id", "fixture-mcp-call")
        result = self.cli(
            "hook",
            "--home",
            str(self.home),
            payload=self.event(name, **extra),
            timeout=timeout,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout or "{}")

    def interrupt_hook_after_watch_state(self, path, head, event, *, phase="position"):
        program = """
import json, os, sys, types
from pathlib import Path
script, target, head, phase, *args = sys.argv[1:]
sys.argv = [script, *args]
module = types.ModuleType("watch_fixture")
module.__file__ = script
exec(compile(Path(script).read_text(), script, "exec"), module.__dict__)
replace = os.replace
def interrupt(source, destination):
    if str(destination) != target:
        return replace(source, destination)
    state = json.loads(Path(source).read_bytes())
    matched = state.get("git_watch", {}).get("head") == head
    acknowledged = matched and "git_watch_unavailable" not in state
    if phase == "before-ack" and acknowledged:
        os._exit(73)
    replace(source, destination)
    if phase == "position" and matched:
        os._exit(73)
    if phase == "after-ack" and acknowledged:
        os._exit(73)
    if phase == "snapshot" and matched and state["snapshots"]:
        os._exit(73)
module.os.replace = interrupt
raise SystemExit(module.main())
"""
        result = subprocess.run(
            [
                sys.executable, "-c", program,
                str(self.bundle / "bin/obsidian-mcp-native"), str(path), head, phase,
                "hook", "--home", str(self.home),
            ],
            input=json.dumps(event), env=dict(self.environment, PYTHONUNBUFFERED="0"),
            text=True, capture_output=True, timeout=30,
        )
        self.assertEqual(result.returncode, 73, result.stderr)
        if phase in ("before-ack", "after-ack"):
            self.assertTrue(result.stdout, "warning was acknowledged before stdout was flushed")
            self.assertEqual(json.loads(result.stdout)["systemMessage"].count(WATCH_NOTICE), 1)
        else:
            self.assertEqual(result.stdout, "")

    def put_stale_watcher_snapshot(self, path):
        state = json.loads(path.read_text())
        state["snapshots"]["stale-watcher"] = dict(
            call="",
            command="",
            wrapped="",
            execution_started=True,
            exit_code=0,
            capture_error="COMMIT_AMBIGUOUS",
        )
        path.write_text(json.dumps(state))

    def assert_stale_watcher_miss_journaled(self, path):
        journal = path.parent.parent / "watch-resolutions.jsonl"
        [line] = journal.read_text().splitlines()
        record = json.loads(line)
        self.assertEqual(record["snapshot"], "stale-watcher")
        self.assertEqual(record["status"], "not_captured")

    def hold_gate(self, path):
        gate = path.with_name("active.json")
        gate.write_text(
            json.dumps(
                dict(
                    schemaVersion=1,
                    session=path.stem,
                    reason="commit_capture",
                    since=0,
                )
            )
        )
        gate.chmod(0o600)
        return gate

    def pending_commit(self):
        args = dict(
            tool_name="Bash",
            tool_use_id="commit-call",
            tool_input={"command": "git commit -m fixture"},
        )
        rewritten = self.hook("PreToolUse", **args)
        (self.project / "file.txt").write_text("fixture\n")
        self.git("add", "file.txt")
        executed = self.execute_rewritten(rewritten)
        self.assertEqual(executed.returncode, 0, executed.stderr)
        self.hook("PostToolUse", **args, tool_response=executed.stdout)
        path = next(iter(self.state_paths()))
        state = json.loads(path.read_text())
        return path, state, next(iter(state["commits"]))

    @contextmanager
    def lock_wait_override(self, seconds):
        old_wait = self.environment.get("OBSIDIAN_MCP_TEST_HOOK_LOCK_WAIT")
        self.environment["OBSIDIAN_MCP_TEST_HOOK_LOCK_WAIT"] = seconds
        try:
            yield
        finally:
            if old_wait is None:
                self.environment.pop("OBSIDIAN_MCP_TEST_HOOK_LOCK_WAIT", None)
            else:
                self.environment["OBSIDIAN_MCP_TEST_HOOK_LOCK_WAIT"] = old_wait

    def assert_busy_commit_guard(self, path, lockers):
        before = path.read_bytes()
        with self.lock_wait_override("0.05"):
            for label, acquire in lockers:
                with acquire():
                    for command in (
                        "git commit -m second",
                        "/usr/bin/git -C . commit -m second",
                        "rtk git commit -m second",
                        "rtk proxy git commit -m second",
                    ):
                        with self.subTest(lock=label, command=command):
                            denied = self.hook(
                                "PreToolUse",
                                tool_name="Bash",
                                tool_use_id="second-commit",
                                tool_input={"command": command},
                            )
                            self.assert_bash_advisory(denied)
                            self.assertIn("BlockingIOError", json.dumps(denied))
                    for command in ("pwd", "git status"):
                        advisory = self.hook(
                            "PreToolUse",
                            tool_name="Bash",
                            tool_use_id="ordinary",
                            tool_input={"command": command},
                        )
                        self.assertNotIn(
                            "permissionDecision", advisory.get("hookSpecificOutput", {})
                        )
            self.assertEqual(path.read_bytes(), before)

    @contextmanager
    def briefly_held(self, lock, seconds=0.4):
        holder = subprocess.Popen(
            [
                "python3",
                "-c",
                "import fcntl,os,sys,time\n"
                "fd=os.open(sys.argv[1],os.O_CREAT|os.O_RDWR)\n"
                "fcntl.flock(fd,fcntl.LOCK_EX)\n"
                "print('HELD',flush=True)\n"
                "time.sleep(float(sys.argv[2]))\n"
                "fcntl.flock(fd,fcntl.LOCK_UN)\n",
                str(lock),
                str(seconds),
            ],
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            self.assertEqual(holder.stdout.readline().strip(), "HELD")
            yield
        finally:
            holder.wait(timeout=10)
            holder.stdout.close()

    def execute_rewritten(self, rewritten):
        self.assertEqual(
            rewritten["hookSpecificOutput"].get("permissionDecision"),
            self.expected_rewrite_decision,
        )
        return subprocess.run(
            shlex.split(rewritten["hookSpecificOutput"]["updatedInput"]["command"]),
            env=self.environment,
            cwd=self.project,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def assert_bash_advisory(self, output):
        specific = output["hookSpecificOutput"]
        self.assertEqual(specific["hookEventName"], "PreToolUse")
        self.assertNotIn("permissionDecision", specific)
        self.assertNotIn("updatedInput", specific)
        self.assertNotIn("decision", output)
        self.assertTrue(specific["additionalContext"])
        return specific["additionalContext"]

    def assert_next_commit_preserves_pending_capture(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        path, state, commit = self.pending_commit()
        pending = state["commits"][commit]
        command = "git commit --allow-empty -m next"
        event = dict(
            tool_name="Bash",
            tool_use_id="next-commit",
            tool_input={"command": command},
        )
        self.assert_bash_advisory(self.hook("PreToolUse", **event))
        executed = subprocess.run(
            ["/bin/sh", "-c", command],
            cwd=self.project,
            env=self.environment,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(executed.returncode, 0, executed.stderr)
        self.assertNotEqual(
            self.git("rev-parse", "HEAD").stdout.strip(), pending["metadata"]["hash"]
        )
        self.assertEqual(self.git("rev-list", "--count", "HEAD").stdout.strip(), "2")
        self.hook("PostToolUse", **event, tool_response=executed.stdout)
        remaining = json.loads(path.read_bytes())
        self.assertEqual(remaining["commits"][commit], pending)
        self.assertEqual(pending["status"], "pending")
        self.assertNotEqual(remaining["disposition"], "saved")

    def assert_executor_capture_failure_preserves_git_result(
        self, *, persist_failure=False
    ):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        for status in (0, 1):
            with self.subTest(git_exit=status):
                if status:
                    self.tearDown()
                    self.setUp()
                    self.configure()
                    self.hook("UserPromptSubmit", prompt="work")
                command = (
                    "git commit --allow-empty -m first"
                    if status == 0
                    else "git commit -m empty"
                )
                event = dict(
                    tool_name="Bash",
                    tool_use_id="proof-failure",
                    tool_input={"command": command},
                )
                rewritten = self.hook("PreToolUse", **event)
                argv = shlex.split(
                    rewritten["hookSpecificOutput"]["updatedInput"]["command"]
                )
                program = """
import runpy, sys
script, failure, *arguments = sys.argv[1:]
namespace = runpy.run_path(script)
def unproven(*args, **kwargs):
    raise RuntimeError('fixture proof failure')
globals_ = namespace['execute_commit'].__globals__
if failure == 'persist':
    import json
    original = globals_['atomic_write']
    def write(path, contents):
        state = json.loads(contents)
        if any('exit_code' in item for item in state.get('snapshots', {}).values()):
            raise OSError('fixture post-Git persistence failure')
        return original(path, contents)
    globals_['atomic_write'] = write
else:
    globals_['producer_event'] = unproven
sys.argv = [script, *arguments]
try:
    raise SystemExit(namespace['main']())
except namespace['NativeError'] as error:
    print(str(error), file=sys.stderr)
    raise SystemExit(64)
"""
                executed = subprocess.run(
                    [
                        argv[0], "-B", "-c", program, argv[1],
                        "persist" if persist_failure else "proof", *argv[2:],
                    ],
                    cwd=self.project,
                    env=self.environment,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(executed.returncode, status, executed.stderr)
                self.assertIn("COMMIT_EVENT_UNPROVEN", executed.stderr)
                if persist_failure:
                    self.assertIn("state could not be updated", executed.stderr)
                path = next(iter(self.state_paths()))
                state = json.loads(path.read_bytes())
                (key, snapshot), = state["snapshots"].items()
                if persist_failure:
                    self.assertNotIn("exit_code", snapshot)
                    self.assertNotIn("capture_error", snapshot)
                else:
                    self.assertEqual(snapshot["exit_code"], status)
                    self.assertEqual(snapshot["capture_error"], "RuntimeError")
                self.assertTrue(snapshot["execution_started"])
                self.assertFalse(snapshot.get("effects_verified"))
                self.assertEqual(state["commits"], {})
                if status:
                    self.git("commit", "--allow-empty", "-m", "baseline")
                    (self.project / "retry.txt").write_text("must remain staged\n")
                    self.git("add", "retry.txt")
                else:
                    self.assertEqual(
                        self.git("log", "-1", "--format=%s").stdout.strip(), "first"
                    )
                self.assertEqual(
                    self.git("rev-list", "--count", "HEAD").stdout.strip(), "1"
                )
                head = self.git("rev-parse", "HEAD").stdout
                replay = self.execute_rewritten(rewritten)
                self.assertEqual(
                    replay.returncode, 64 if persist_failure else status, replay.stderr
                )
                self.assertIn(
                    "COMMIT_EXECUTION_UNRESOLVED" if persist_failure else "not rerun",
                    replay.stderr,
                )
                self.assertEqual(self.git("rev-parse", "HEAD").stdout, head)
                self.assertEqual(
                    json.loads(path.read_bytes())["snapshots"][key], snapshot
                )
                self.hook("PostToolUse", **event, tool_response=executed.stdout)
                next_command = "git commit --allow-empty -m next"
                next_event = dict(
                    tool_name="Bash", tool_use_id="next-call",
                    tool_input={"command": next_command},
                )
                self.assert_bash_advisory(self.hook("PreToolUse", **next_event))
                self.git("commit", "--allow-empty", "-m", "next")
                self.hook("PostToolUse", **next_event, tool_response={"exit_code": 0})
                remaining = json.loads(path.read_bytes())
                self.assertEqual(remaining["snapshots"][key], snapshot)
                self.assertEqual(remaining["commits"], {})
                self.assertNotEqual(self.git("rev-parse", "HEAD").stdout, head)

    def repair(self, session):
        return self.cli(
            "takeover",
            "--repair-state",
            "--home",
            str(self.home),
            "--session",
            session,
            "--verification",
            "command-stopped-and-history-inspected",
        )

    def load_native(self):
        script = self.bundle / "bin/obsidian-mcp-native"
        module = types.ModuleType("native_under_test")
        module.__file__ = str(script)
        exec(compile(script.read_text(), str(script), "exec"), module.__dict__)
        return module

    def assert_hook_exception_boundaries(self, target, code, *, binding=None):
        native = self.load_native()
        home, descriptor = native.load_profile(str(self.home))
        path = self.state_paths()[0]
        before = path.read_bytes()
        bound = binding.read_bytes() if binding else None
        events = [
            self.event(
                "PreToolUse",
                tool_name="Bash",
                tool_use_id="ordinary",
                tool_input={"command": "pwd"},
            ),
            *(
                self.event(
                    name,
                    tool_name="Bash",
                    tool_use_id="commit-error",
                    tool_input={"command": "git commit -m next"},
                )
                for name in ("PreToolUse", "PostToolUse", "PostToolUseFailure")
            ),
            *(
                self.event(
                    "PreToolUse", tool_name=tool, tool_use_id="write", tool_input={}
                )
                for tool in (
                    "mcp__obsidian-write__obsidian_keeper_save",
                    "mcp__obsidian-write__obsidian_daily_append",
                    "mcp__obsidian_write__obsidian_keeper_save",
                    "mcp__obsidian_write__obsidian_daily_append",
                )
            ),
            self.event("Stop", stop_hook_active=False),
            self.event("StopFailure", error="PRIVATE-EVENT-DETAIL"),
            self.event("UserPromptSubmit", prompt="more"),
        ]
        for error_type in (
            AttributeError,
            IndexError,
            Exception,
            native.NativeError,
        ):
            for event in events:
                with self.subTest(
                    target=target, error=error_type.__name__, event=event
                ):
                    if binding:
                        binding.write_bytes(bound)
                    controlled = error_type is native.NativeError
                    error = error_type(
                        "CONTROLLED_CODE" if controlled else "PRIVATE-ERROR-DETAIL"
                    )
                    with mock.patch.object(
                        native, target, side_effect=error
                    ), mock.patch("sys.stderr", new_callable=io.StringIO) as stderr:
                        output = native.hook(home, descriptor, event)
                    message = (
                        "CONTROLLED_CODE"
                        if controlled
                        else f"{code} ({error_type.__name__})"
                    )
                    name = event["hook_event_name"]
                    if name == "StopFailure":
                        self.assertEqual(output, {})
                        self.assertIn(message, stderr.getvalue())
                    elif name == "Stop":
                        self.assertEqual(set(output), {"systemMessage"})
                        self.assertIn(message, output["systemMessage"])
                    else:
                        envelope = output["hookSpecificOutput"]
                        self.assertEqual(envelope["hookEventName"], name)
                        if event.get("tool_name", "").startswith("mcp__"):
                            self.assertEqual(envelope["permissionDecision"], "deny")
                            self.assertIn(message, envelope["permissionDecisionReason"])
                        else:
                            self.assertNotIn("permissionDecision", envelope)
                            self.assertNotIn("updatedInput", envelope)
                            self.assertIn(message, envelope["additionalContext"])
                        self.assertNotIn("decision", output)
                    self.assertNotIn("PRIVATE-", json.dumps(output) + stderr.getvalue())
                    self.assertEqual(path.read_bytes(), before)
                    if (
                        binding
                        and target == "engine_hook"
                        and name == "UserPromptSubmit"
                    ):
                        self.assertTrue(json.loads(binding.read_bytes())["paused"])
        if binding:
            binding.write_bytes(bound)
        for error_type in (SystemExit, KeyboardInterrupt):
            with self.subTest(
                target=target, error=error_type.__name__
            ), mock.patch.object(
                native, target, side_effect=error_type("BASE_EXCEPTION_VISIBLE")
            ), self.assertRaises(
                error_type
            ):
                native.hook(home, descriptor, events[-1])
        self.assertEqual(path.read_bytes(), before)

    def prepare(self, path, commit, payload=None):
        return self.cli(
            "prepare",
            "--home",
            str(self.home),
            "--session",
            path.stem,
            "--commit",
            commit,
            payload=payload
            or {
                "context": [
                    "Implemented fixture change",
                    "Verified production entry point",
                ]
            },
        )

    def session_arguments(self, path):
        plan = json.loads(path.read_text())["session_save"]
        return dict(
            title=plan["title"],
            folder_hint=plan["folder"],
            body="Private session context",
            resolved=True,
            session_link_date=plan["date"],
            idempotency_key=plan["idempotency_key"],
        )

    def over_nested_receipts(self):
        # Unclosed on purpose: Python 3.14 decodes a balanced fixture that fits the input limit.
        nested = "[" * 200_000
        with self.assertRaises(RecursionError):
            json.loads(nested)
        return {
            "string": nested,
            "text block": {"content": [{"type": "text", "text": nested}]},
        }

    def assert_over_nested_commit_receipts_need_recovery(self, path, commit, event):
        self.assertEqual(self.hook("PreToolUse", **event), {})
        in_flight = path.read_bytes()
        for shape, response in self.over_nested_receipts().items():
            with self.subTest(shape=shape):
                path.write_bytes(in_flight)
                self.hook("PostToolUse", **event, tool_response=response)
                pending = json.loads(path.read_text())["commits"][commit]
                self.assertEqual(pending["status"], "pending")
                self.assertIs(pending["in_flight"], False)
                self.assertEqual(
                    pending["recovery"]["client_error"], "RECEIPT_INVALID"
                )
                denied = self.hook("PreToolUse", **event)
                self.assertEqual(
                    denied["hookSpecificOutput"]["permissionDecisionReason"],
                    "COMMIT_RECOVERY_REVIEW_REQUIRED",
                )

    def assert_over_nested_session_receipts_need_recovery(self, path, tool_name):
        event = dict(
            tool_name=tool_name,
            tool_use_id="over-nested-session",
            tool_input=self.session_arguments(path),
        )
        self.assertEqual(self.hook("PreToolUse", **event), {})
        in_flight = path.read_bytes()
        for shape, response in self.over_nested_receipts().items():
            with self.subTest(shape=shape):
                path.write_bytes(in_flight)
                self.hook("PostToolUse", **event, tool_response=response)
                state = json.loads(path.read_text())
                self.assertIs(state["session_in_flight"], False)
                self.assertIs(state["session_recovery"], True)
                self.assertEqual(state["session_outcome"]["status"], "unresolved")

    def append_event(
        self, arguments, status="committed", call="append-1", text_block=False
    ):
        target = arguments["target_path"]
        partial = status == "partial"
        receipt = dict(
            status=status,
            request_id="fixture-request",
            idempotency_key=arguments["idempotency_key"],
            path=target,
            affected_paths=[target],
            warnings=[],
            recovery={
                "required": partial,
                "action": "inspect fixture" if partial else "",
            },
            error_code="PARTIAL" if partial else None,
            retryable=partial,
        )
        event = dict(
            tool_name="mcp__obsidian_write__obsidian_daily_append",
            tool_use_id=call,
            tool_input=arguments,
        )
        before = self.hook("PreToolUse", **event)
        self.assertNotIn("permissionDecision", before.get("hookSpecificOutput", {}))
        return self.hook(
            "PostToolUse",
            **event,
            tool_response={"content": [{"type": "text", "text": json.dumps(receipt)}]}
            if text_block
            else {"structuredContent": receipt, "isError": partial},
        )


class NativeCaptureTest(NativeCaptureFixture):
    def test_codex_guidance_keeps_the_explicit_skip_command(self):
        self.configure()
        prompt = self.hook("UserPromptSubmit", prompt="work")
        text = prompt["hookSpecificOutput"]["additionalContext"]
        (path,) = self.state_paths()
        state = json.loads(path.read_text())
        self.assertNotIn("obsidian-capture-skip", text)
        self.assertIn(
            f"skip --home {shlex.quote(str(self.home))} --session {state['session']} "
            f"--turn {state['turn']} --reason no_meaningful_work",
            text,
        )
        self.assertIn("Planning/review can be meaningful without edits.", text)
        self.assertIn("Preserve this payload on retry; inspect partial/recovery/conflict outcomes.", text)

    def test_codex_direct_append_still_requires_cli_preparation(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        path, state, commit = self.pending_commit()
        consumer = runpy.run_path(str(self.bundle / "bin/obsidian-mcp-capture-commit"))
        _, arguments = consumer["capture_arguments"](
            state["commits"][commit]["metadata"], ["A fact"]
        )
        before = path.read_bytes()
        self.assertEqual(
            self.hook(
                "PreToolUse",
                tool_name="mcp__obsidian_write__obsidian_daily_append",
                tool_input=arguments,
            ),
            {},
        )
        self.assertEqual(path.read_bytes(), before)
        self.assertNotIn("native_arguments", json.loads(before)["commits"][commit])

    def assert_transient_history_retained(self, staged):
        self.git(
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "--allow-empty",
            "-m",
            "baseline",
        )
        self.configure()
        self.hook("UserPromptSubmit", prompt="Exercise no-op effect verification")
        path = next(iter(self.state_paths()))
        self.assertEqual(
            self.cli(
                "skip",
                "--home",
                str(self.home),
                "--session",
                path.stem,
                "--turn",
                json.loads(path.read_text())["turn"],
                "--reason",
                "user_requested_no_capture",
            ).returncode,
            0,
        )
        self.assertTrue(
            json.loads(self.cli("drain-status", "--home", str(self.home)).stdout)[
                "quiescent"
            ]
        )
        if staged:
            (self.project / "change.txt").write_text("staged for a dry run\n")
            self.git("add", "change.txt")
        event = dict(
            tool_name="Bash",
            tool_use_id="transient-history",
            tool_input={"command": "git commit --dry-run"},
        )
        rewritten = self.hook("PreToolUse", **event)
        self.git(
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "--allow-empty",
            "-m",
            "external transient",
        )
        self.git("reset", "--soft", "HEAD~")
        executed = self.execute_rewritten(rewritten)
        self.assertEqual(executed.returncode, 0 if staged else 1, executed.stderr)
        self.hook("PostToolUse", **event, tool_response=executed.stdout)
        state = json.loads(path.read_text())
        self.assertTrue(state["snapshots"])
        self.assertFalse(state["commits"])
        (snapshot,) = state["snapshots"].values()
        self.assertEqual(snapshot["exit_code"], 0 if staged else 1)
        self.assertIn("capture_error", snapshot)
        self.assertFalse(
            json.loads(self.cli("drain-status", "--home", str(self.home)).stdout)[
                "quiescent"
            ]
        )
        replay = self.execute_rewritten(rewritten)
        self.assertEqual(replay.returncode, 0 if staged else 1, replay.stderr)
        self.assertIn("not rerun", replay.stderr)

    def test_successful_dry_run_cannot_clear_transient_history(self):
        self.assert_transient_history_retained(staged=True)

    def test_failed_dry_run_cannot_clear_transient_history(self):
        self.assert_transient_history_retained(staged=False)

    def test_post_without_executor_cannot_discard_changed_git_effects(self):
        self.git(
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "--allow-empty",
            "-m",
            "baseline",
        )
        self.configure()
        self.hook("UserPromptSubmit", prompt="Observe an executor that did not run")
        path = next(iter(self.state_paths()))
        event = dict(
            tool_name="Bash",
            tool_use_id="unstarted-executor",
            tool_input={"command": "git commit --dry-run"},
        )
        self.hook("PreToolUse", **event)
        self.git(
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "--allow-empty",
            "-m",
            "outside executor",
        )
        output = self.hook("PostToolUse", **event, tool_response="not executor output")
        self.assertIn("unresolved", output["hookSpecificOutput"]["additionalContext"])
        self.assertTrue(json.loads(path.read_text())["snapshots"])
        self.assertFalse(json.loads(path.read_text())["commits"])

    def test_new_prompt_cannot_erase_uncaptured_resolution_evidence(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="Original work")
        path, snapshot = self.live_snapshot()
        resolved = self.cli(
            "resolve-snapshot",
            "--home",
            str(self.home),
            "--session",
            path.stem,
            "--snapshot",
            snapshot,
            "--verification",
            "command-stopped-and-history-inspected",
        )
        self.assertEqual(resolved.returncode, 0, resolved.stderr)
        skipped = self.cli(
            "skip",
            "--home",
            str(self.home),
            "--session",
            path.stem,
            "--turn",
            "turn-1",
            "--reason",
            "user_requested_no_capture",
        )
        self.assertEqual(skipped.returncode, 0, skipped.stderr)
        before = path.read_bytes()
        next_prompt = self.cli(
            "hook",
            "--home",
            str(self.home),
            payload=dict(
                self.event("UserPromptSubmit", prompt="Another task"), turn_id="turn-2"
            ),
        )
        self.assertEqual(next_prompt.returncode, 64)
        self.assertIn("PREVIOUS_CAPTURE_UNRESOLVED", next_prompt.stderr)
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse(
            json.loads(self.cli("drain-status", "--home", str(self.home)).stdout)[
                "quiescent"
            ]
        )

    def test_native_commit_preparation_receipt_replay_and_changed_payload(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        path, state, commit = self.pending_commit()
        prepared = self.prepare(path, commit)
        self.assertEqual(prepared.returncode, 0, prepared.stderr)
        arguments = json.loads(prepared.stdout)["arguments"]
        pending = state["commits"][commit]
        self.assertEqual(arguments["skip_if_hash"], pending["event"]["commit"])
        self.assertEqual(
            arguments["target_path"],
            "Projects/Development/local/project/" + pending["metadata"]["date"] + ".md",
        )
        self.append_event(arguments)
        self.assertEqual(
            json.loads(self.prepare(path, commit).stdout)["status"], "skipped"
        )
        changed = self.prepare(path, commit, {"context": ["Different payload"]})
        self.assertEqual(changed.returncode, 64)
        self.assertIn("COMMIT_PAYLOAD_CHANGED", changed.stderr)

    def test_run_rejects_config_project_and_profile_overrides(self):
        self.configure()
        for option in (
            "-cfeatures.hooks=false",
            "-C/private/tmp",
            "-pother",
            "--config=features.hooks=false",
            "--cd=/private/tmp",
            "--profile=other",
        ):
            with self.subTest(option=option):
                result = self.cli("run", "--home", str(self.home), option)
                self.assertEqual(result.returncode, 64)
                self.assertIn("PROFILE_OVERRIDE_REFUSED", result.stderr)

    def test_run_isolates_profile_home_xdg_cwd_and_forwards_arguments(self):
        self.configure()
        fake_bin = self.directory / "bin"
        fake_bin.mkdir()
        output = self.directory / "codex-observed.json"
        codex = fake_bin / "codex"
        codex.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "from pathlib import Path\n"
            "Path(os.environ['NATIVE_FIXTURE_OUTPUT']).write_text(json.dumps({"
            "'cwd': os.getcwd(), 'argv': sys.argv[1:], 'environment': {"
            "key: os.environ[key] for key in ('HOME', 'CODEX_HOME', "
            "'XDG_CONFIG_HOME', 'XDG_DATA_HOME', 'XDG_STATE_HOME', 'XDG_CACHE_HOME')}}))\n"
        )
        codex.chmod(0o700)
        self.environment.update(
            PATH=str(fake_bin) + os.pathsep + self.environment["PATH"],
            NATIVE_FIXTURE_OUTPUT=str(output),
        )
        result = self.cli(
            "run", "--home", str(self.home), "exec", "--json", "fixture prompt"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        observed = json.loads(output.read_text())
        self.assertEqual(observed["cwd"], str(self.project))
        self.assertEqual(observed["argv"], ["exec", "--json", "fixture prompt"])
        runtime = self.home / "runtime-home"
        self.assertEqual(
            observed["environment"],
            {
                "HOME": str(runtime),
                "CODEX_HOME": str(self.home),
                "XDG_CONFIG_HOME": str(runtime / ".config"),
                "XDG_DATA_HOME": str(runtime / ".local/share"),
                "XDG_STATE_HOME": str(runtime / ".local/state"),
                "XDG_CACHE_HOME": str(runtime / ".cache"),
            },
        )

    def test_native_trust_records_are_allowed_but_capture_config_drift_is_rejected(
        self,
    ):
        self.configure()
        config = self.home / "config.toml"
        original = config.read_text()
        config.write_text(
            original
            + '\n[tui]\nscreen_reader_detection_done = true\n[projects."/fixture"]\ntrust_level = "trusted"\n[hooks.state."fixture-hook"]\ntrusted_hash = "sha256:fixture"\n'
        )
        self.hook("UserPromptSubmit", prompt="work")
        config.write_text(config.read_text().replace("hooks = true", "hooks = false"))
        result = self.cli("status", "--home", str(self.home))
        self.assertEqual(result.returncode, 64)
        self.assertIn("PROFILE_DRIFT", result.stderr)

    def test_unreadable_contract_error_codes_leave_commit_recovery(self):
        native = self.load_native()
        bundle = Path(tempfile.mkdtemp(dir=self.directory))
        shutil.copytree(self.bundle / "bin", bundle / "bin")
        native.BUNDLE = bundle
        arguments = {"idempotency_key": "fixture-key"}
        valid_receipt = {
            "status": "committed",
            "request_id": "req-1",
            "idempotency_key": "fixture-key",
            "path": "Projects/note.md",
            "affected_paths": ["Projects/note.md"],
            "warnings": [],
            "recovery": {"required": False, "action": ""},
            "error_code": None,
            "retryable": False,
        }
        digit_limit = sys.int_info.default_max_str_digits
        self.addCleanup(sys.set_int_max_str_digits, sys.get_int_max_str_digits())
        sys.set_int_max_str_digits(digit_limit)
        oversized_integer = '{"limit": ' + "1" * (digit_limit + 1) + "}"
        nesting_depth = 10_000
        deeply_nested = '{"nested": ' + "[" * nesting_depth + "0" + "]" * nesting_depth + "}"
        with self.assertRaises(ValueError):
            json.loads(oversized_integer)
        load_json = json.loads

        def decode_contract(data, *args, **kwargs):
            value = load_json(data, *args, **kwargs)
            if data == deeply_nested.encode():
                raise RecursionError("fixture decoder nesting limit")
            return value

        broken_contracts = {
            "missing": None,
            "invalid JSON": "not-json",
            "array": "[]",
            "missing tool": '{"tools": {}}',
            "string error codes": json.dumps({"tools": {"obsidian_daily_append": {"errors": "RECEIPT_INVALID"}}}),
            "empty error codes": json.dumps({"tools": {"obsidian_daily_append": {"errors": []}}}),
            "non-string code": json.dumps({"tools": {"obsidian_daily_append": {"errors": [123]}}}),
            "invalid code": json.dumps({"tools": {"obsidian_daily_append": {"errors": ["not-upper"]}}}),
            "integer digit limit": oversized_integer,
            "decoder recursion limit": deeply_nested,
        }
        for name, contract in broken_contracts.items():
            with self.subTest(contract=name):
                contract_path = bundle / "contract.json"
                if contract is None:
                    contract_path.unlink(missing_ok=True)
                else:
                    contract_path.write_text(contract)
                pending = dict(
                    path="Projects/note.md",
                    native_arguments=arguments,
                    in_flight="call-1",
                    status="pending",
                )
                event = dict(
                    hook_event_name="PostToolUse",
                    tool_use_id="call-1",
                    tool_input=arguments,
                    tool_response={"structuredContent": valid_receipt, "isError": False},
                )
                with (
                    mock.patch.object(native, "matching_commits", return_value=[pending]),
                    mock.patch.object(json, "loads", side_effect=decode_contract),
                ):
                    native.observe_commit({}, event)
                self.assertEqual(pending["recovery"]["client_error"], "BUNDLE_INVALID")
                self.assertEqual(pending["status"], "pending")
                self.assertFalse(pending["in_flight"])

    def test_valid_contract_with_invalid_receipt_records_receipt_invalid(self):
        native = self.load_native()
        bundle = Path(tempfile.mkdtemp(dir=self.directory))
        shutil.copytree(self.bundle / "bin", bundle / "bin")
        shutil.copyfile(self.bundle / "contract.json", bundle / "contract.json")
        native.BUNDLE = bundle
        arguments = {"idempotency_key": "fixture-key"}
        pending = dict(
            path="Projects/note.md",
            native_arguments=arguments,
            in_flight="call-1",
            status="pending",
        )
        event = dict(
            hook_event_name="PostToolUse",
            tool_use_id="call-1",
            tool_input=arguments,
            tool_response={},
        )
        with mock.patch.object(native, "matching_commits", return_value=[pending]):
            native.observe_commit({}, event)
        self.assertEqual(pending["recovery"]["client_error"], "RECEIPT_INVALID")
        self.assertEqual(pending["status"], "pending")
        self.assertFalse(pending["in_flight"])

    def test_over_nested_commit_receipt_records_recovery(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        path, _state, commit = self.pending_commit()
        event = dict(
            tool_name="mcp__obsidian_write__obsidian_daily_append",
            tool_use_id="over-nested-commit",
            tool_input=json.loads(self.prepare(path, commit).stdout)["arguments"],
        )
        self.assert_over_nested_commit_receipts_need_recovery(path, commit, event)

    def test_over_nested_session_receipt_records_recovery(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        [path] = self.state_paths()
        self.assert_over_nested_session_receipts_need_recovery(
            path, "mcp__obsidian_write__obsidian_keeper_save"
        )

    def test_expired_token_is_found_in_an_error_result(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        [path] = self.state_paths()
        event = dict(
            tool_name="mcp__obsidian_write__obsidian_keeper_save",
            tool_input=self.session_arguments(path),
        )
        text = "Access token expired at 2026-12-28T19:20:20Z."
        result = {"isError": True, "content": [{"type": "text", "text": text}]}
        for response in (result, json.dumps(result)):
            with self.subTest(response=type(response).__name__):
                call = dict(event, tool_use_id="call-" + type(response).__name__)
                self.assertEqual(self.hook("PreToolUse", **call), {})
                self.hook("PostToolUse", **call, tool_response=response)
                state = json.loads(path.read_text())
                self.assertEqual(state["expired_token"], "2026-12-28T19:20:20Z")
                self.assertFalse(state["session_recovery"])

    def test_text_block_commit_receipt_settles_capture(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        path, _state, commit = self.pending_commit()
        arguments = json.loads(self.prepare(path, commit).stdout)["arguments"]
        self.append_event(arguments, text_block=True)
        pending = json.loads(path.read_text())["commits"][commit]
        self.assertEqual(pending["status"], "committed")
        self.assertIsNone(pending["recovery"])

    def test_partial_commit_outcome_stays_visible_and_blocks_automatic_retry(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        path, _state, commit = self.pending_commit()
        arguments = json.loads(self.prepare(path, commit).stdout)["arguments"]
        self.append_event(arguments, "partial")
        pending = json.loads(path.read_text())["commits"][commit]
        self.assertEqual(pending["status"], "pending")
        self.assertTrue(pending["recovery"]["recovery"]["required"])
        self.assertEqual(pending["recovery"]["error_code"], "PARTIAL")
        self.assertEqual(pending["recovery"]["client_error"], "WRITE_REJECTED")
        denied = self.hook(
            "PreToolUse",
            tool_name="mcp__obsidian_write__obsidian_daily_append",
            tool_use_id="unreviewed",
            tool_input=arguments,
        )
        self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(self.prepare(path, commit).returncode, 64)

    def test_reprepare_preserves_full_arguments_across_branch_identity_changes(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        path, _state, commit = self.pending_commit()
        before = json.loads(self.prepare(path, commit).stdout)
        self.git("branch", "-m", "renamed-fixture")
        self.git(
            "remote",
            "add",
            "origin",
            "git@github.com:different-owner/different-project.git",
        )
        after = json.loads(self.prepare(path, commit).stdout)
        self.assertEqual(before, after)

    def test_two_reflog_transitions_are_not_attributed_to_one_tool_call(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        args = dict(
            tool_name="Bash",
            tool_use_id="two-commits",
            tool_input={"command": "git commit -m fixture"},
        )
        rewritten = self.hook("PreToolUse", **args)
        for number in range(2):
            (self.project / "file.txt").write_text(str(number))
            self.git("add", "file.txt")
            if number == 0:
                self.git("commit", "-m", "fixture")
        executed = self.execute_rewritten(rewritten)
        self.assertEqual(executed.returncode, 0, executed.stderr)
        result = self.cli(
            "hook",
            "--home",
            str(self.home),
            payload=self.event("PostToolUse", **args, tool_response={"exit_code": 0}),
        )
        self.assertEqual(result.returncode, 0)
        state = json.loads(next(iter(self.state_paths())).read_text())
        self.assertEqual(state["commits"], {})

    def test_new_prompt_cannot_discard_unresolved_previous_turn(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        result = self.cli(
            "hook",
            "--home",
            str(self.home),
            payload=dict(
                self.event("UserPromptSubmit", prompt="next"), turn_id="turn-2"
            ),
        )
        self.assertEqual(result.returncode, 64)
        state = json.loads(next(iter(self.state_paths())).read_text())
        self.assertEqual(state["turn"], "turn-1")

    def test_save_after_policy_skip_keeps_inflight_and_partial_work_unresolved(self):
        for outcome in ("inflight", "partial"):
            with self.subTest(outcome=outcome):
                self.home = self.directory / outcome
                self.configure()
                self.hook("UserPromptSubmit", prompt="work")
                path = next(iter(self.state_paths()))
                state = json.loads(path.read_text())
                skipped = self.cli(
                    "skip",
                    "--home",
                    str(self.home),
                    "--session",
                    path.stem,
                    "--turn",
                    "turn-1",
                    "--reason",
                    "no_meaningful_work",
                )
                self.assertEqual(skipped.returncode, 0, skipped.stderr)
                plan = state["session_save"]
                arguments = dict(
                    title=plan["title"],
                    body="Later meaningful work",
                    folder_hint=plan["folder"],
                    session_link_date=plan["date"],
                    idempotency_key=plan["idempotency_key"],
                    resolved=True,
                )
                event = dict(
                    tool_name="mcp__obsidian_write__obsidian_keeper_save",
                    tool_input=arguments,
                    tool_use_id="later-save",
                )
                self.assertEqual(self.hook("PreToolUse", **event), {})
                if outcome == "partial":
                    self.hook(
                        "PostToolUse",
                        **event,
                        tool_response={
                            "structuredContent": {
                                "status": "partial",
                                "error_code": "PARTIAL",
                            }
                        },
                    )
                self.assertEqual(
                    self.hook("Stop", stop_hook_active=False)["decision"], "block"
                )
                next_turn = self.cli(
                    "hook",
                    "--home",
                    str(self.home),
                    payload=dict(
                        self.event("UserPromptSubmit", prompt="next"), turn_id="turn-2"
                    ),
                )
                self.assertEqual(next_turn.returncode, 64)
                self.assertIn("PREVIOUS_CAPTURE_UNRESOLVED", next_turn.stderr)
                remaining = json.loads(path.read_text())
                self.assertEqual(remaining["turn"], "turn-1")
                self.assertEqual(remaining["session_request"], arguments)
                self.assertEqual(remaining["disposition"], "pending")
                self.assertNotIn("skip_reason", remaining)

    def test_profile_trust_ownership_and_rollback(self):
        self.configure()
        config = (self.home / "config.toml").read_text()
        self.assertIn('default_tools_approval_mode = "auto"', config)
        self.assertNotIn("plugin", config)
        hooks = json.loads((self.home / "hooks.json").read_text())["hooks"]
        for event in ("PreToolUse", "PostToolUse"):
            for tool in ("obsidian_keeper_save", "obsidian_daily_append"):
                self.assertIsNotNone(
                    re.fullmatch(
                        hooks[event][0]["matcher"], "mcp__obsidian_write__" + tool
                    )
                )
        self.assertEqual(
            self.cli(
                "create",
                "--home",
                str(self.home),
                "--project",
                str(self.project),
                "--folder",
                "Projects/Development/fixture/native",
                "--release-sha256",
                self.digest,
            ).returncode,
            64,
        )
        (self.home / "auth.json").write_text("fixture credentials")
        result = self.cli("disable", "--home", str(self.home))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.home / "hooks.json").exists())
        self.assertEqual((self.home / "auth.json").read_text(), "fixture credentials")
        self.assertEqual(
            self.cli(
                "hook",
                "--home",
                str(self.home),
                payload=self.event("Stop", stop_hook_active=False),
            ).returncode,
            64,
        )

    def test_wrong_digest_and_inherited_capture_are_rejected_without_profile(self):
        result = self.cli(
            "create",
            "--home",
            str(self.home),
            "--project",
            str(self.project),
            "--folder",
            "Projects/Development/fixture/native",
            "--release-sha256",
            "0" * 64,
        )
        self.assertEqual(result.returncode, 64)
        self.assertFalse(self.home.exists())
        (self.project / ".codex").mkdir()
        result = self.cli(
            "create",
            "--home",
            str(self.home),
            "--project",
            str(self.project),
            "--folder",
            "Projects/Development/fixture/native",
            "--release-sha256",
            self.digest,
        )
        self.assertEqual(result.returncode, 64)
        self.assertFalse(self.home.exists())

    def test_managed_release_supports_native_create_and_verifies_installed_trust(self):
        prefix = self.directory / "managed-client"
        installed = subprocess.run(
            [
                str(self.bundle / "bin/obsidian-mcp-client-install"),
                "--prefix",
                str(prefix),
                "--bundle",
                str(self.bundle),
                "--release-sha256",
                self.digest,
            ],
            env=self.environment,
            capture_output=True,
            text=True,
        )
        self.assertEqual(installed.returncode, 0, installed.stderr)
        self.bundle = prefix / "current"
        wrong = self.cli(
            "create",
            "--home",
            str(self.home),
            "--project",
            str(self.project),
            "--folder",
            "Projects/fixture",
            "--release-sha256",
            "0" * 64,
        )
        self.assertEqual(wrong.returncode, 64)
        self.assertIn("BUNDLE_UNTRUSTED", wrong.stderr)
        self.assertFalse(self.home.exists())
        self.configure()
        self.hook("UserPromptSubmit", prompt="installed capture")
        installed_readme = self.bundle / "README.md"
        installed_readme.chmod(0o600)
        installed_readme.write_text(installed_readme.read_text() + "tampered")
        rejected = self.cli("status", "--home", str(self.home))
        self.assertEqual(rejected.returncode, 64)
        self.assertIn("BUNDLE_UNTRUSTED", rejected.stderr)

    def test_profile_drift_blocks_hook_and_disable(self):
        self.configure()
        hooks = self.home / "hooks.json"
        hooks.write_text(hooks.read_text() + " ")
        self.assertEqual(self.cli("disable", "--home", str(self.home)).returncode, 64)
        self.assertTrue(hooks.exists())
        self.assertEqual(
            self.cli(
                "hook",
                "--home",
                str(self.home),
                payload=self.event("UserPromptSubmit", prompt="work"),
            ).returncode,
            64,
        )

    def test_stop_requires_receipt_and_never_promotes_attempt_to_success(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="Review a design")
        first = self.hook("Stop", stop_hook_active=False)
        self.assertEqual(first["decision"], "block")
        second = self.hook("Stop", stop_hook_active=True)
        self.assertIn("unresolved", second["systemMessage"])
        self.assertNotIn("decision", second)

    def test_session_receipt_requires_matching_key_path_and_backlinks(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="Review a design")
        state = json.loads(next(iter(self.state_paths())).read_text())
        expected = state["session_save"]
        receipt = dict(
            status="committed",
            request_id="fixture-request",
            path=expected["path"],
            idempotency_key=expected["idempotency_key"],
            affected_paths=[expected["path"], expected["index"], expected["daily"]],
            recovery={"required": False, "action": ""},
            error_code=None,
            retryable=False,
            warnings=[],
        )
        args = dict(
            title=expected["title"],
            body="Meaningful planning",
            resolved=True,
            folder_hint=expected["folder"],
            session_link_date=expected["date"],
            idempotency_key=expected["idempotency_key"],
        )
        self.hook(
            "PreToolUse",
            tool_name="mcp__obsidian_write__obsidian_keeper_save",
            tool_input=args,
        )
        for patch in (
            {"idempotency_key": "wrong"},
            {"path": "Projects/wrong-note.md"},
            {"affected_paths": [expected["path"]]},
            {"recovery": {"required": True}},
            {"status": "conflict"},
        ):
            self.hook(
                "PostToolUse",
                tool_name="mcp__obsidian_write__obsidian_keeper_save",
                tool_input=args,
                tool_response={"structuredContent": dict(receipt, **patch)},
            )
            self.assertIn(
                "unresolved", self.hook("Stop", stop_hook_active=True)["systemMessage"]
            )
        self.hook(
            "PostToolUse",
            tool_name="mcp__obsidian_write__obsidian_keeper_save",
            tool_input=args,
            tool_response={"structuredContent": receipt, "isError": False},
        )
        self.assertEqual(self.hook("Stop", stop_hook_active=False), {})
        self.cli(
            "hook",
            "--home",
            str(self.home),
            payload=dict(
                self.event("UserPromptSubmit", prompt="More work"), turn_id="turn-2"
            ),
        )
        self.assertEqual(self.hook("Stop", stop_hook_active=False)["decision"], "block")

    def test_policy_skip_is_explicit_and_turn_bound(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="ok")
        state_file = next(iter(self.state_paths()))
        state = json.loads(state_file.read_text())
        key = state_file.stem
        wrong = self.cli(
            "skip",
            "--home",
            str(self.home),
            "--session",
            key,
            "--turn",
            "wrong",
            "--reason",
            "no_meaningful_work",
        )
        self.assertEqual(wrong.returncode, 64)
        result = self.cli(
            "skip",
            "--home",
            str(self.home),
            "--session",
            key,
            "--turn",
            state["turn"],
            "--reason",
            "no_meaningful_work",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            json.loads(state_file.read_text())["disposition"], "skipped_by_policy"
        )
        self.assertEqual(self.hook("Stop", stop_hook_active=False), {})

    def test_real_git_event_requires_matching_snapshot_and_single_commit_transition(
        self,
    ):
        self.configure()
        self.hook("UserPromptSubmit", prompt="Implement a change")
        command = shlex.join(
            ["git", "-C", str(self.project), "commit", "-m", "fixture commit"]
        )
        args = dict(
            tool_name="Bash", tool_use_id="commit-1", tool_input={"command": command}
        )
        rewritten = self.hook("PreToolUse", **args)
        (self.project / "file.txt").write_text("first\n")
        self.git("add", "file.txt")
        executed = self.execute_rewritten(rewritten)
        self.assertEqual(executed.returncode, 0, executed.stderr)
        result = self.hook("PostToolUse", **args, tool_response=executed.stdout)
        context = result["hookSpecificOutput"]["additionalContext"]
        self.assertIn("--commit", context)
        self.assertNotIn("captured successfully", context)
        state = json.loads(next(iter(self.state_paths())).read_text())
        self.assertEqual(len(state["commits"]), 1)
        pending = next(iter(state["commits"].values()))
        self.assertEqual(
            pending["event"]["commit"], self.git("rev-parse", "HEAD").stdout.strip()
        )
        self.assertEqual(pending["status"], "pending")
        replay = self.execute_rewritten(rewritten)
        self.assertEqual(replay.returncode, 64)
        self.hook("PostToolUse", **args, tool_response={"exit_code": 0})
        self.assertEqual(
            len(json.loads(next(iter(self.state_paths())).read_text())["commits"]),
            1,
        )

    def test_executor_failure_and_interrupted_execution_cannot_promote_raw_output(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        args = dict(
            tool_name="Bash",
            tool_use_id="no-changes",
            tool_input={"command": "git commit -m fixture"},
        )
        rewritten = self.hook("PreToolUse", **args)
        failed = self.execute_rewritten(rewritten)
        self.assertNotEqual(failed.returncode, 0)
        self.hook("PostToolUse", **args, tool_response="Process exited with code 0")
        path = next(iter(self.state_paths()))
        self.assertEqual(json.loads(path.read_text())["commits"], {})
        rewritten = self.hook("PreToolUse", **dict(args, tool_use_id="interrupted"))
        state = json.loads(path.read_text())
        snapshot = next(iter(state["snapshots"].values()))
        snapshot["execution_started"] = True
        path.write_text(json.dumps(state))
        refused = self.execute_rewritten(rewritten)
        self.assertEqual(refused.returncode, 64)
        self.assertIn("COMMIT_EXECUTION_UNRESOLVED", refused.stderr)
        result = self.hook(
            "PostToolUse",
            **dict(args, tool_use_id="interrupted"),
            tool_response="Process exited with code 0",
        )
        self.assertIn(
            "outcome unavailable", result["hookSpecificOutput"]["additionalContext"]
        )
        self.assertTrue(json.loads(path.read_text())["snapshots"])

    def test_hooks_and_executor_pin_the_creator_python_when_shell_path_differs(self):
        self.configure()
        bad_bin = self.directory / "bin"
        bad_bin.mkdir()
        python = bad_bin / "python3"
        python.write_text("#!/bin/sh\nexit 77\n")
        python.chmod(0o755)
        self.environment["PATH"] = str(bad_bin) + os.pathsep + os.environ["PATH"]
        hooks = json.loads((self.home / "hooks.json").read_text())["hooks"]
        started = subprocess.run(
            shlex.split(hooks["UserPromptSubmit"][0]["hooks"][0]["command"]),
            input=json.dumps(self.event("UserPromptSubmit", prompt="work")),
            env=self.environment,
            cwd=self.project,
            text=True,
            capture_output=True,
        )
        self.assertEqual(started.returncode, 0, started.stderr)
        args = dict(
            tool_name="Bash",
            tool_use_id="pinned-python",
            tool_input={"command": "git commit -m fixture"},
        )
        rewritten = json.loads(
            subprocess.check_output(
                shlex.split(hooks["PreToolUse"][0]["hooks"][0]["command"]),
                input=json.dumps(self.event("PreToolUse", **args)),
                env=self.environment,
                cwd=self.project,
                text=True,
            )
        )
        (self.project / "file.txt").write_text("fixture")
        self.git("add", "file.txt")
        executed = self.execute_rewritten(rewritten)
        self.assertEqual(executed.returncode, 0, executed.stderr)

    def test_failed_or_ambiguous_shell_never_infers_commit(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        for command in (
            "false && git commit -m nope",
            "git commit -m x; true",
        ):
            output = self.hook(
                "PreToolUse",
                tool_name="Bash",
                tool_use_id="unsupported",
                tool_input={"command": command},
            )
            self.assertIn(
                "unsupported", output["hookSpecificOutput"]["additionalContext"]
            )
        advisory = self.hook(
            "PreToolUse",
            tool_name="Bash",
            tool_use_id="unsupported",
            tool_input={"command": "git commit -m $(echo x)"},
        )
        self.assertNotIn(
            "permissionDecision", advisory["hookSpecificOutput"]
        )
        self.assertIn(
            "not wrapped", advisory["hookSpecificOutput"]["additionalContext"]
        )
        args = dict(
            tool_name="Bash",
            tool_use_id="failed",
            tool_input={"command": "git commit -m x"},
        )
        self.hook("PreToolUse", **args)
        self.hook("PostToolUse", **args, tool_response={"exit_code": 1})
        state = json.loads(next(iter(self.state_paths())).read_text())
        self.assertEqual(state["commits"], {})

    def test_stdout_cannot_capture_a_commit_without_matching_executor_evidence(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        args = dict(
            tool_name="Bash",
            tool_use_id="spoofed-exit",
            tool_input={"command": "git commit -m fixture"},
        )
        self.hook("PreToolUse", **args)
        (self.project / "file.txt").write_text("fixture")
        self.git("add", "file.txt")
        self.git("commit", "-m", "fixture")
        observed = self.hook(
            "PostToolUse",
            **args,
            tool_response={
                "output": "Process exited with code 1\nFinal output:\nProcess exited with code 0\n"
            },
        )
        state = json.loads(next(iter(self.state_paths())).read_text())
        self.assertEqual(state["commits"], {})
        self.assertIn(
            "executor did not run", observed["hookSpecificOutput"]["additionalContext"]
        )

    def test_pending_capture_allows_next_commit_without_promoting_old_evidence(self):
        self.assert_next_commit_preserves_pending_capture()

    def test_capture_proof_failure_preserves_git_exit_and_never_executes_twice(self):
        self.assert_executor_capture_failure_preserves_git_result()

    def test_post_git_persistence_failure_preserves_exit_and_refuses_reexecution(self):
        self.assert_executor_capture_failure_preserves_git_result(persist_failure=True)

    def test_git_environment_overrides_cannot_redirect_native_execution(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        other = self.directory / "other"
        other.mkdir()
        subprocess.run(
            ["git", "init", "-b", "other", str(other)],
            env=self.environment,
            check=True,
            capture_output=True,
        )
        (other / "other.txt").write_text("other repository")
        subprocess.run(
            ["git", "-C", str(other), "add", "other.txt"],
            env=self.environment,
            check=True,
        )
        (self.project / "file.txt").write_text("intended repository")
        self.git("add", "file.txt")
        self.environment.update(
            GIT_DIR=str(other / ".git"),
            GIT_WORK_TREE=str(other),
            GIT_INDEX_FILE=str(other / ".git/index"),
        )
        args = dict(
            tool_name="Bash",
            tool_use_id="isolated",
            tool_input={"command": "git commit -m fixture"},
        )
        rewritten = self.hook("PreToolUse", **args)
        executed = self.execute_rewritten(rewritten)
        self.assertEqual(executed.returncode, 0, executed.stderr)
        self.hook("PostToolUse", **args, tool_response=executed.stdout)
        for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
            self.environment.pop(key)
        self.assertEqual(
            self.git("show", "--format=", "--name-only", "HEAD").stdout.strip(),
            "file.txt",
        )
        untouched = subprocess.run(
            ["git", "-C", str(other), "rev-parse", "--verify", "HEAD"],
            env=self.environment,
            capture_output=True,
        )
        self.assertNotEqual(untouched.returncode, 0)
        state = json.loads(next(iter(self.state_paths())).read_text())
        self.assertEqual(len(state["commits"]), 1)
        self.assertEqual(state["snapshots"], {})

    def test_stale_event_is_rejected_without_synthesizing_history(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        path, _state, commit = self.pending_commit()
        (self.project / "file.txt").write_text("another commit")
        self.git("add", "file.txt")
        self.git("commit", "-m", "external fixture commit")
        failure = self.prepare(path, commit)
        self.assertEqual(failure.returncode, 64)
        self.assertIn("COMMIT_EVENT_REJECTED", failure.stderr)
        pending = json.loads(path.read_text())["commits"][commit]
        self.assertEqual(pending["status"], "pending")
        self.assertNotIn("native_arguments", pending)

    def test_sibling_commit_advisory_wraps_again_after_owner_resolves_capture(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="session A")
        path, _state, commit = self.pending_commit()
        second_prompt = dict(
            self.event("UserPromptSubmit", prompt="session B"), session_id="session-2"
        )
        second_key = self.session_key("session-2")
        started = self.cli("hook", "--home", str(self.home), payload=second_prompt)
        self.assertEqual(started.returncode, 0, started.stderr)
        commit_event = dict(
            self.event(
                "PreToolUse",
                tool_name="Bash",
                tool_use_id="second-commit",
                tool_input={"command": "git commit -m sibling"},
            ),
            session_id="session-2",
        )
        before = self.cli("hook", "--home", str(self.home), payload=commit_event)
        self.assertEqual(before.returncode, 0, before.stderr)
        guidance = self.assert_bash_advisory(json.loads(before.stdout))
        self.assertIn(path.stem, guidance)
        self.assertIn(second_key, guidance)
        status = self.cli("status", "--home", str(self.home), "--session", path.stem)
        self.assertEqual(json.loads(status.stdout)["gate"]["session"], path.stem)
        prepared = self.prepare(path, commit)
        self.assertEqual(prepared.returncode, 0, prepared.stderr)
        arguments = json.loads(prepared.stdout)["arguments"]
        self.append_event(arguments)
        released = self.cli("status", "--home", str(self.home), "--session", path.stem)
        self.assertIsNone(json.loads(released.stdout)["gate"])
        self.assertEqual(
            json.loads(path.read_text())["commits"][commit]["status"], "committed"
        )
        allowed = self.cli("hook", "--home", str(self.home), payload=commit_event)
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        self.assertIn("updatedInput", json.loads(allowed.stdout)["hookSpecificOutput"])
        (self.project / "sibling.txt").write_text("sibling session change\n")
        self.git("add", "sibling.txt")
        executed = self.execute_rewritten(json.loads(allowed.stdout))
        self.assertEqual(executed.returncode, 0, executed.stderr)
        after = self.cli(
            "hook",
            "--home",
            str(self.home),
            payload=dict(
                commit_event,
                hook_event_name="PostToolUse",
                tool_response=executed.stdout,
            ),
        )
        self.assertEqual(after.returncode, 0, after.stderr)
        second_path = next(p for p in self.state_paths() if p != path)
        second_commit = next(iter(json.loads(second_path.read_text())["commits"]))
        prepared_second = self.prepare(second_path, second_commit)
        self.assertEqual(prepared_second.returncode, 0, prepared_second.stderr)
        self.assertEqual(
            json.loads(prepared_second.stdout)["arguments"]["idempotency_key"],
            json.loads(second_path.read_text())["commits"][second_commit][
                "native_arguments"
            ]["idempotency_key"],
        )

    def test_takeover_marks_interrupted_owner_inspectable_and_recoverable(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="session A")
        path, _state, commit = self.pending_commit()
        head = self.git("rev-parse", "HEAD").stdout.strip()
        second_prompt = dict(
            self.event("UserPromptSubmit", prompt="session B"), session_id="session-2"
        )
        second_key = self.session_key("session-2")
        started = self.cli("hook", "--home", str(self.home), payload=second_prompt)
        self.assertEqual(started.returncode, 0, started.stderr)
        commit_event = dict(
            self.event(
                "PreToolUse",
                tool_name="Bash",
                tool_use_id="second-commit",
                tool_input={"command": "git commit -m sibling"},
            ),
            session_id="session-2",
        )
        denied = self.cli("hook", "--home", str(self.home), payload=commit_event)
        self.assert_bash_advisory(json.loads(denied.stdout))
        unsigned = self.cli(
            "takeover", "--home", str(self.home), "--session", second_key
        )
        self.assertEqual(unsigned.returncode, 64)
        self.assertIn("INTERRUPTED_VERIFICATION_REQUIRED", unsigned.stderr)
        recovered = self.cli(
            "takeover",
            "--home",
            str(self.home),
            "--session",
            second_key,
            "--verification",
            "command-stopped-and-history-inspected",
        )
        self.assertEqual(recovered.returncode, 0, recovered.stderr)
        self.assertEqual(json.loads(recovered.stdout)["owner"], path.stem)
        public = self.cli("status", "--home", str(self.home), "--session", path.stem)
        public_state = json.loads(public.stdout)
        self.assertIsNone(public_state["gate"])
        self.assertEqual(public_state["commits"][commit]["status"], "not_captured")
        self.assertEqual(public_state["commits"][commit]["event"]["commit"], head)
        resolution = public_state["snapshot_resolutions"][0]
        self.assertEqual(resolution["status"], "not_captured")
        self.assertEqual(resolution["taken_over_by"], second_key)
        self.assertEqual(resolution["commits"], [commit])
        blocked = self.cli(
            "takeover",
            "--home",
            str(self.home),
            "--session",
            second_key,
            "--verification",
            "command-stopped-and-history-inspected",
        )
        self.assertEqual(blocked.returncode, 64)
        self.assertIn("INTERRUPTED_OWNERSHIP_REQUIRED", blocked.stderr)
        allowed = self.cli("hook", "--home", str(self.home), payload=commit_event)
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        (self.project / "sibling.txt").write_text("rescued session change\n")
        self.git("add", "sibling.txt")
        executed = self.execute_rewritten(json.loads(allowed.stdout))
        self.assertEqual(executed.returncode, 0, executed.stderr)
        after = self.cli(
            "hook",
            "--home",
            str(self.home),
            payload=dict(
                commit_event,
                hook_event_name="PostToolUse",
                tool_response=executed.stdout,
            ),
        )
        self.assertEqual(after.returncode, 0, after.stderr)
        second_path = next(p for p in self.state_paths() if p != path)
        second_commit = next(iter(json.loads(second_path.read_text())["commits"]))
        prepared_second = self.prepare(second_path, second_commit)
        self.assertEqual(prepared_second.returncode, 0, prepared_second.stderr)
        stale_owner = self.prepare(path, commit)
        self.assertEqual(stale_owner.returncode, 0, stale_owner.stderr)
        self.assertEqual(
            json.loads(stale_owner.stdout), {"status": "skipped", "path": None}
        )

    def sibling_commit_event(self):
        started = self.cli(
            "hook",
            "--home",
            str(self.home),
            payload=dict(
                self.event("UserPromptSubmit", prompt="session B"),
                session_id="session-2",
            ),
        )
        self.assertEqual(started.returncode, 0, started.stderr)
        return dict(
            self.event(
                "PreToolUse",
                tool_name="Bash",
                tool_use_id="second-commit",
                tool_input={"command": "git commit -m sibling"},
            ),
            session_id="session-2",
        )

    def test_losing_second_claim_rolls_back_its_snapshot_and_advises(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="session A")
        path, _state, _commit = self.pending_commit()
        commit_event = self.sibling_commit_event()
        native = self.load_native()
        home, profile = native.load_profile(self.home)
        real = native.active_request
        calls = []

        def unowned_at_first_check(directory):
            calls.append(directory)
            return None if len(calls) == 1 else real(directory)

        with mock.patch.object(native, "active_request", unowned_at_first_check):
            decision = native.hook(home, profile, commit_event)
        self.assertIn(path.stem, self.assert_bash_advisory(decision))
        second_path = next(p for p in self.state_paths() if p != path)
        self.assertEqual(json.loads(second_path.read_text())["snapshots"], {})

    def test_disable_removes_the_gate_file(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        self.pending_commit()
        gate = self.home / "capture-state" / "active.json"
        self.assertTrue(gate.exists())
        self.assertEqual(self.cli("disable", "--home", str(self.home)).returncode, 0)
        self.assertFalse(gate.exists())

    def test_corrupt_gate_file_keeps_the_commit_event_and_takeover_clears_it(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        args = dict(
            tool_name="Bash",
            tool_use_id="commit-call",
            tool_input={"command": "git commit -m fixture"},
        )
        rewritten = self.hook("PreToolUse", **args)
        (self.project / "file.txt").write_text("fixture\n")
        self.git("add", "file.txt")
        executed = self.execute_rewritten(rewritten)
        self.assertEqual(executed.returncode, 0, executed.stderr)
        gate = self.home / "capture-state" / "active.json"
        gate.write_text("not json")
        after = self.cli(
            "hook",
            "--home",
            str(self.home),
            payload=self.event("PostToolUse", **args, tool_response=executed.stdout),
        )
        self.assertEqual(after.returncode, 0, after.stderr)
        self.assertIn("ACTIVE_STATE_INVALID", after.stdout)
        path = next(iter(self.state_paths()))
        state = json.loads(path.read_text())
        self.assertEqual(state["snapshots"], {})
        self.assertEqual([c["status"] for c in state["commits"].values()], ["pending"])
        unsigned = self.cli(
            "takeover", "--home", str(self.home), "--session", path.stem
        )
        self.assertEqual(unsigned.returncode, 64)
        self.assertTrue(gate.exists())
        cleared = self.cli(
            "takeover",
            "--home",
            str(self.home),
            "--session",
            path.stem,
            "--verification",
            "command-stopped-and-history-inspected",
        )
        self.assertEqual(cleared.returncode, 0, cleared.stderr)
        self.assertEqual(json.loads(cleared.stdout)["status"], "cleared_invalid_gate")
        self.assertFalse(gate.exists())

    def test_takeover_aborts_when_the_owner_releases_before_its_state_is_locked(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="session A")
        path, _state, commit = self.pending_commit()
        second_key = self.session_key("session-2")
        native = self.load_native()
        home, profile = native.load_profile(self.home)
        gate = self.home / "capture-state" / "active.json"
        real = native.state_lock

        @contextmanager
        def owner_releases(directory, key):
            gate.unlink()
            with real(directory, key) as held:
                yield held

        arguments = types.SimpleNamespace(
            verification="command-stopped-and-history-inspected", session=second_key
        )
        with mock.patch.object(native, "state_lock", owner_releases):
            with self.assertRaises(native.NativeError) as raised:
                native.takeover(home, profile, arguments)
        self.assertEqual(str(raised.exception), "INTERRUPTED_OWNERSHIP_CHANGED")
        self.assertEqual(
            json.loads(path.read_text())["commits"][commit]["status"], "pending"
        )

    def test_owner_reclaim_keeps_the_original_since(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        path, state, _commit = self.pending_commit()
        gate = self.home / "capture-state" / "active.json"
        record = json.loads(gate.read_text())
        record["since"] = 1
        gate.write_text(json.dumps(record))
        native = self.load_native()
        home, _profile = native.load_profile(self.home)
        self.assertIsNone(native.claim_gate(home, path.stem, state))
        self.assertEqual(json.loads(gate.read_text())["since"], 1)

    def test_partial_commit_can_retry_only_original_payload_after_explicit_inspection(
        self,
    ):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        path, _state, commit = self.pending_commit()
        marker = "PRIVATE-COMMIT-CONTEXT-6291"
        prepared = self.prepare(path, commit, {"context": [marker]})
        self.assertEqual(prepared.returncode, 0, prepared.stderr)
        arguments = json.loads(prepared.stdout)["arguments"]

        def assert_status_redacted():
            before = path.read_bytes()
            public = self.cli(
                "status", "--home", str(self.home), "--session", path.stem
            )
            self.assertEqual(public.returncode, 0, public.stderr)
            self.assertNotIn(marker, public.stdout)
            self.assertNotIn(
                "native_arguments", json.loads(public.stdout)["commits"][commit]
            )
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(
                json.loads(before)["commits"][commit]["native_arguments"], arguments
            )

        assert_status_redacted()
        self.append_event(arguments, "partial")
        assert_status_redacted()
        pending = json.loads(path.read_text())["commits"][commit]
        retry_args = (
            "retry",
            "--home",
            str(self.home),
            "--session",
            path.stem,
            "--commit",
            commit,
            "--payload-sha256",
            pending["payload_digest"],
        )
        self.assertEqual(self.cli(*retry_args).returncode, 64)
        result = self.cli(*retry_args, "--verification", "authoritative-path-inspected")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["arguments"], arguments)
        self.append_event(arguments, call="reviewed-append")
        assert_status_redacted()
        self.assertEqual(
            json.loads(path.read_text())["commits"][commit]["status"], "committed"
        )

    def test_session_partial_preserves_payload_and_blocks_changed_or_unreviewed_retry(
        self,
    ):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        path = next(iter(self.state_paths()))
        state = json.loads(path.read_text())
        plan = state["session_save"]
        args = dict(
            title=plan["title"],
            folder_hint=plan["folder"],
            body="Exact planning context",
            resolved=True,
            session_link_date=plan["date"],
            idempotency_key=plan["idempotency_key"],
        )
        event = dict(
            tool_name="mcp__obsidian_write__obsidian_keeper_save", tool_input=args
        )
        self.hook("PreToolUse", **event)
        self.hook(
            "PostToolUse",
            **event,
            tool_response={
                "isError": True,
                "structuredContent": {
                    "status": "partial",
                    "error_code": "PARTIAL",
                    "recovery": {"required": True},
                },
            },
        )
        state = json.loads(path.read_text())
        self.assertEqual(state["session_request"], args)
        self.assertEqual(state["session_outcome"]["status"], "partial")
        denied = self.hook("PreToolUse", **event)
        self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")
        result = self.cli(
            "retry",
            "--home",
            str(self.home),
            "--session",
            path.stem,
            "--payload-sha256",
            state["session_payload_digest"],
            "--verification",
            "authoritative-path-inspected",
        )
        self.assertEqual(json.loads(result.stdout), args)
        changed = self.hook(
            "PreToolUse",
            tool_name=event["tool_name"],
            tool_input=dict(args, body="Changed"),
        )
        self.assertEqual(changed["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(self.hook("PreToolUse", **event), {})
        public = self.cli("status", "--home", str(self.home), "--session", path.stem)
        self.assertNotIn("Exact planning context", public.stdout)
        skip = self.cli(
            "skip",
            "--home",
            str(self.home),
            "--session",
            path.stem,
            "--turn",
            state["turn"],
            "--reason",
            "no_meaningful_work",
        )
        self.assertEqual(skip.returncode, 64)
        next_prompt = self.cli(
            "hook",
            "--home",
            str(self.home),
            payload=dict(
                self.event("UserPromptSubmit", prompt="new"), turn_id="turn-2"
            ),
        )
        self.assertEqual(next_prompt.returncode, 64)
        self.assertEqual(json.loads(path.read_text())["session_request"], args)

    def test_interleaved_pre_events_advise_second_call_and_canceled_snapshot_is_resolvable(
        self,
    ):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        args = dict(
            tool_name="Bash",
            tool_use_id="first",
            tool_input={"command": "git commit -m first"},
        )
        rewritten = self.hook("PreToolUse", **args)
        self.assertIn("updatedInput", rewritten["hookSpecificOutput"])
        self.assertEqual(self.hook("PreToolUse", **args), rewritten)
        denied = self.hook(
            "PreToolUse",
            tool_name="Bash",
            tool_use_id="second",
            tool_input={"command": "git commit -m second"},
        )
        self.assert_bash_advisory(denied)
        path = next(iter(self.state_paths()))
        snapshot = next(iter(json.loads(path.read_text())["snapshots"]))
        result = self.cli(
            "resolve-snapshot",
            "--home",
            str(self.home),
            "--session",
            path.stem,
            "--snapshot",
            snapshot,
            "--verification",
            "command-stopped-and-history-inspected",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        state = json.loads(path.read_text())
        self.assertEqual(state["snapshot_resolutions"][0]["status"], "not_captured")
        self.assertEqual(state["snapshots"], {})
        self.assertIn(
            "updatedInput",
            self.hook("PreToolUse", **dict(args, tool_use_id="third"))[
                "hookSpecificOutput"
            ],
        )

    def commit_args(self, call):
        return dict(
            tool_name="Bash",
            tool_use_id=call,
            tool_input={"command": "git commit -m fixture"},
        )

    def live_snapshot(self, call="commit-call"):
        rewritten = self.hook("PreToolUse", **self.commit_args(call))
        self.assertIn("updatedInput", rewritten["hookSpecificOutput"])
        path = next(iter(self.state_paths()))
        return path, next(iter(json.loads(path.read_text())["snapshots"]))

    def test_state_file_stem_matches_derived_session_key(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        path, _snapshot = self.live_snapshot()
        self.assertEqual(path.stem, self.session_key("session-1"))

    def resolve(self, key, snapshot):
        return self.cli(
            "resolve-snapshot",
            "--home",
            str(self.home),
            "--session",
            key,
            "--snapshot",
            snapshot,
            "--verification",
            "command-stopped-and-history-inspected",
        )

    def test_resolve_snapshot_releases_the_gate(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        key = self.session_key("session-1")
        _path, snapshot = self.live_snapshot()
        self.assertTrue((self.home / "capture-state" / "active.json").exists())
        resolved = self.resolve(key, snapshot)
        self.assertEqual(resolved.returncode, 0, resolved.stderr)
        result = json.loads(resolved.stdout)
        self.assertEqual(result["status"], "not_captured")
        self.assertNotIn("note", result)
        public = json.loads(
            self.cli("status", "--home", str(self.home), "--session", key).stdout
        )
        self.assertIsNone(public["gate"])
        self.assertEqual(public["snapshots"], {})

    def test_resolve_snapshot_warns_instead_of_failing_on_invalid_gate(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        key = self.session_key("session-1")
        _path, snapshot = self.live_snapshot()
        (self.home / "capture-state" / "active.json").write_text("not json")
        resolved = self.resolve(key, snapshot)
        self.assertEqual(resolved.returncode, 0, resolved.stderr)
        result = json.loads(resolved.stdout)
        self.assertEqual(result["status"], "not_captured")
        self.assertIn("ACTIVE_STATE_INVALID", result["note"])

    def test_dormant_executor_pops_snapshot_and_releases_gate(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        first_key = self.session_key("session-1")
        path, _snapshot = self.live_snapshot()
        gate = self.home / "capture-state" / "active.json"
        self.assertTrue(gate.exists())
        after = self.hook("PostToolUse", **self.commit_args("commit-call"))
        self.assertIn(
            "Commit executor did not run",
            after["hookSpecificOutput"]["additionalContext"],
        )
        public = json.loads(
            self.cli("status", "--home", str(self.home), "--session", first_key).stdout
        )
        self.assertIsNone(public["gate"])
        self.assertEqual(public["snapshots"], {})
        self.assertEqual(json.loads(path.read_text())["snapshots"], {})

    def test_takeover_carries_live_snapshots(self):
        self.configure()
        self.git("commit", "--allow-empty", "-m", "base")
        self.hook("UserPromptSubmit", prompt="session A")
        path, snapshot = self.live_snapshot()
        head = self.git("rev-parse", "HEAD").stdout.strip()
        second_key = self.session_key("session-2")
        started = self.cli(
            "hook",
            "--home",
            str(self.home),
            payload=dict(
                self.event("UserPromptSubmit", prompt="session B"),
                session_id="session-2",
            ),
        )
        self.assertEqual(started.returncode, 0, started.stderr)
        recovered = self.cli(
            "takeover",
            "--home",
            str(self.home),
            "--session",
            second_key,
            "--verification",
            "command-stopped-and-history-inspected",
        )
        self.assertEqual(recovered.returncode, 0, recovered.stderr)
        result = json.loads(recovered.stdout)
        self.assertEqual(result["status"], "recovered")
        self.assertEqual(result["owner"], path.stem)
        self.assertEqual(result["snapshots"], [snapshot])
        self.assertEqual(result["observed_head"], head)
        self.assertFalse(result["head_unavailable"])
        public = json.loads(
            self.cli("status", "--home", str(self.home), "--session", path.stem).stdout
        )
        record = public["snapshot_resolutions"][0]
        self.assertEqual(list(record["snapshots"]), [snapshot])
        self.assertEqual(public["snapshots"], {})

    def test_takeover_of_owner_without_pending_work_is_distinct(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="session A")
        self.pending_commit()
        path = next(iter(self.state_paths()))
        owner_state = json.loads(path.read_text())
        owner_state["commits"] = {}
        owner_state["snapshots"] = {}
        path.write_text(json.dumps(owner_state))
        second_key = self.session_key("session-2")
        recovered = self.cli(
            "takeover",
            "--home",
            str(self.home),
            "--session",
            second_key,
            "--verification",
            "command-stopped-and-history-inspected",
        )
        self.assertEqual(recovered.returncode, 0, recovered.stderr)
        result = json.loads(recovered.stdout)
        self.assertEqual(result["status"], "recovered_no_pending")
        self.assertEqual(result["commits"], [])
        self.assertNotIn("snapshots", result)
        self.assertIsNone(
            json.loads(
                self.cli(
                    "status", "--home", str(self.home), "--session", second_key
                ).stdout
            )["gate"]
        )

    def test_gate_lock_blocks_across_processes(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        path, snapshot = self.live_snapshot()
        second_key = self.session_key("session-2")
        lock = self.home / "capture-state" / "active.lock"
        self.assertTrue(lock.exists())
        holder = subprocess.Popen(
            [
                "python3",
                "-c",
                "import fcntl,os,sys,time\n"
                "fd=os.open(sys.argv[1],os.O_CREAT|os.O_RDWR)\n"
                "fcntl.flock(fd,fcntl.LOCK_EX)\n"
                "print('HELD',flush=True)\n"
                "time.sleep(1.5)\n"
                "fcntl.flock(fd,fcntl.LOCK_UN)\n",
                str(lock),
            ],
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            line = holder.stdout.readline()
            self.assertEqual(line.strip(), "HELD")
            started = time.monotonic()
            takeover = self.cli(
                "takeover",
                "--home",
                str(self.home),
                "--session",
                second_key,
                "--verification",
                "command-stopped-and-history-inspected",
            )
            elapsed = time.monotonic() - started
            self.assertEqual(takeover.returncode, 0, takeover.stderr)
            result = json.loads(takeover.stdout)
            self.assertEqual(result["status"], "recovered")
            self.assertEqual(result["snapshots"], [snapshot])
            self.assertGreaterEqual(elapsed, 1.2)
            self.assertEqual(holder.wait(timeout=10), 0)
        finally:
            if holder.poll() is None:
                holder.kill()
                holder.wait()

    def test_daily_append_on_invalid_gate_warns_instead_of_failing(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        path, _state, commit = self.pending_commit()
        prepared = self.prepare(path, commit)
        self.assertEqual(prepared.returncode, 0, prepared.stderr)
        arguments = json.loads(prepared.stdout)["arguments"]
        gate = self.home / "capture-state" / "active.json"
        gate.write_text("not json")
        before = self.hook(
            "PreToolUse",
            tool_name="mcp__obsidian_write__obsidian_daily_append",
            tool_use_id="append-1",
            tool_input=arguments,
        )
        self.assertNotIn("permissionDecision", before.get("hookSpecificOutput", {}))
        after = self.hook(
            "PostToolUse",
            tool_name="mcp__obsidian_write__obsidian_daily_append",
            tool_use_id="append-1",
            tool_input=arguments,
            tool_response={
                "structuredContent": dict(
                    status="committed",
                    request_id="fixture-request",
                    idempotency_key=arguments["idempotency_key"],
                    path=arguments["target_path"],
                    affected_paths=[arguments["target_path"]],
                    warnings=[],
                    recovery={"required": False, "action": ""},
                    error_code=None,
                    retryable=False,
                ),
                "isError": False,
            },
        )
        self.assertIn(
            "ACTIVE_STATE_INVALID", after["hookSpecificOutput"]["additionalContext"]
        )
        state = json.loads(path.read_text())
        self.assertEqual(state["commits"][commit]["status"], "committed")

    def foreign_gate(self):
        gate = self.home / "capture-state" / "active.json"
        gate.write_text(
            json.dumps(
                dict(
                    schemaVersion=1,
                    session=self.session_key("session-2"),
                    reason="commit_capture",
                    since=1,
                )
            )
        )

    def test_hook_surfaces_foreign_gate_owner_note(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        path, _state, commit = self.pending_commit()
        arguments = json.loads(self.prepare(path, commit).stdout)["arguments"]
        self.foreign_gate()
        before = self.hook(
            "PreToolUse",
            tool_name="mcp__obsidian_write__obsidian_daily_append",
            tool_use_id="append-1",
            tool_input=arguments,
        )
        note = before["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Unexpected capture-gate owner", note)
        self.assertIn(self.session_key("session-2"), note)

    def test_gate_note_is_kept_when_the_receipt_does_not_match(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        path, _state, commit = self.pending_commit()
        arguments = json.loads(self.prepare(path, commit).stdout)["arguments"]
        append = dict(
            tool_name="mcp__obsidian_write__obsidian_daily_append",
            tool_input=arguments,
        )
        self.hook("PreToolUse", tool_use_id="append-1", **append)
        (self.home / "capture-state" / "active.json").write_text("not json")
        after = self.hook(
            "PostToolUse",
            tool_use_id="append-2",
            tool_response={"isError": True},
            **append,
        )
        text = after["hookSpecificOutput"]["additionalContext"]
        self.assertIn("did not match", text)
        self.assertIn("ACTIVE_STATE_INVALID", text)

    def test_takeover_without_a_head_records_null_and_marks_it_unavailable(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="session A")
        path, _snapshot = self.live_snapshot()
        second_key = self.session_key("session-2")
        recovered = self.cli(
            "takeover",
            "--home",
            str(self.home),
            "--session",
            second_key,
            "--verification",
            "command-stopped-and-history-inspected",
        )
        self.assertEqual(recovered.returncode, 0, recovered.stderr)
        result = json.loads(recovered.stdout)
        self.assertEqual(result["status"], "recovered")
        self.assertIsNone(result["observed_head"])
        self.assertTrue(result["head_unavailable"])
        record = json.loads(path.read_text())["snapshot_resolutions"][0]
        self.assertIsNone(record["observed_head"])

    def test_resolve_snapshot_without_a_head_records_null(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        path, snapshot = self.live_snapshot()
        resolved = self.cli(
            "resolve-snapshot",
            "--home",
            str(self.home),
            "--session",
            path.stem,
            "--snapshot",
            snapshot,
            "--verification",
            "command-stopped-and-history-inspected",
        )
        self.assertEqual(resolved.returncode, 0, resolved.stderr)
        record = json.loads(path.read_text())["snapshot_resolutions"][0]
        self.assertIsNone(record["observed_head"])

    def test_takeover_of_owner_with_missing_state_file_is_not_reported_clean(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="session A")
        path, _snapshot = self.live_snapshot()
        path.unlink()
        recovered = self.cli(
            "takeover",
            "--home",
            str(self.home),
            "--session",
            self.session_key("session-2"),
            "--verification",
            "command-stopped-and-history-inspected",
        )
        self.assertEqual(recovered.returncode, 0, recovered.stderr)
        result = json.loads(recovered.stdout)
        self.assertEqual(result["status"], "recovered_owner_state_missing")
        self.assertEqual(result["owner"], path.stem)

    def test_takeover_rejects_a_malformed_session_key(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="session A")
        self.live_snapshot()
        recovered = self.cli(
            "takeover",
            "--home",
            str(self.home),
            "--session",
            "not-hex",
            "--verification",
            "command-stopped-and-history-inspected",
        )
        self.assertNotEqual(recovered.returncode, 0)
        self.assertIn("SESSION_KEY_INVALID", recovered.stderr)

    def corrupt_file(self, path, body=b"not json"):
        ancestors = [path]
        while not ancestors[-1].parent.exists():
            ancestors.append(ancestors[-1].parent)
        for ancestor in reversed(ancestors[1:]):
            ancestor.mkdir(mode=0o700)
        path.write_bytes(body)
        path.chmod(0o600)
        return path

    def test_unparseable_persisted_state_reports_stable_codes(self):
        module = self.load_native()
        session = self.session_key("session-1")
        home = self.home
        home.mkdir(mode=0o700)
        self.corrupt_file(home / "bindings" / (session + ".json"))
        self.corrupt_file(home / "archive" / session / "index.json")
        self.corrupt_file(home / "archive" / session / (session + ".json"))
        self.corrupt_file(home / "retained-bindings" / (session + ".json"))
        self.corrupt_file(home / "retention-journal.json")
        self.corrupt_file(home / "capture-state" / (session + ".json"))
        self.corrupt_file(home / "capture-profile.json")
        for call, code in (
            (lambda: module.read_hot_binding(home, session), "SESSION_BINDING_INVALID"),
            (lambda: module.archive_index(home, session), "RETENTION_INDEX_INVALID"),
            (
                lambda: module.archived_record(
                    home, session, dict(generation=session, location="archive")
                ),
                "RETENTION_ARCHIVE_INVALID",
            ),
            (lambda: module.retained_locator(home, session, {}), "RETENTION_BINDING_INVALID"),
            (lambda: module.reconcile_retention(home), "RETENTION_JOURNAL_INVALID"),
            (lambda: module.load_profile(str(home)), "PROFILE_INACTIVE_OR_INVALID"),
        ):
            with self.subTest(code=code):
                with self.assertRaises(module.NativeError) as raised:
                    call()
                self.assertEqual(str(raised.exception), code)
        with self.assertRaises(module.NativeError) as raised:
            with module.state_lock(home, session):
                pass
        self.assertEqual(str(raised.exception), "STATE_INVALID")

    def test_unparseable_staged_publication_is_ambiguous(self):
        module = self.load_native()
        staged = self.corrupt_file(self.home / "staging" / ".capture-a")
        with self.assertRaises(module.NativeError) as raised:
            list(module.publication_candidates(staged.parent))
        self.assertEqual(str(raised.exception), "PUBLICATION_AMBIGUOUS")

    def test_unparseable_staged_child_profile_is_refused(self):
        module = self.load_native()
        home = self.home
        home.mkdir(mode=0o700)
        (home / "workspaces").mkdir(mode=0o700)
        stage = self.corrupt_file(
            home
            / "provisioning"
            / module.workspace_key(str(self.project), "git")
            / "capture-profile.json"
        )
        (stage.parent / "capture-state").mkdir(mode=0o700)
        with self.assertRaises(module.NativeError) as raised:
            module.provision_child(home, dict(host="codex"), str(self.project), "git")
        self.assertEqual(str(raised.exception), "CHILD_PROFILE_INVALID")

    def test_unparseable_enrollment_dates_are_publication_errors(self):
        self.configure()
        module = self.load_native()
        _, profile = module.load_profile(str(self.home))
        session = self.session_key("session-1")
        for date in ("not-a-date", "2026-13-45", 20261117):
            for call, code in (
                (
                    lambda: module.validate_initial_state(
                        profile,
                        session,
                        dict(turn="turn-1", session_save={"date": date}),
                    ),
                    "ENROLLMENT_PUBLICATION_INVALID",
                ),
                (
                    lambda: module.continuation_capture(
                        profile,
                        session,
                        dict(
                            turn="turn-1",
                            continuation_requested=True,
                            session_save={"date": date},
                        ),
                    ),
                    "CONTINUATION_PUBLICATION_INVALID",
                ),
            ):
                with self.subTest(code=code, date=date):
                    with self.assertRaises(module.NativeError) as raised:
                        call()
                    self.assertEqual(str(raised.exception), code)

    def test_undecodable_git_output_reports_git_failed(self):
        module = self.load_native()
        completed = subprocess.CompletedProcess([], 0)
        completed.stdout = b"\xff"
        completed.stderr = b""
        with mock.patch.object(module.subprocess, "run", return_value=completed):
            with self.assertRaises(module.NativeError) as raised:
                module.git(self.project, "rev-parse", "HEAD")
        self.assertEqual(str(raised.exception), "GIT_FAILED")

    def test_unreadable_commit_claim_transfers_to_the_calling_session(self):
        module = self.load_native()
        claims = self.home / "commit-claims"
        claims.mkdir(parents=True, mode=0o700)
        commit = "c" * 40
        (claims / commit).write_bytes(b"\xff")
        (claims / commit).chmod(0o600)
        self.assertTrue(module.claim_commit(self.home, "a" * 64, commit))
        self.assertEqual((claims / commit).read_text(), "a" * 64)

    def test_unparseable_config_toml_reports_profile_drift(self):
        self.configure()
        config = self.home / "config.toml"
        for body in (b"[[[ not toml", b"\xff"):
            with self.subTest(body=body):
                config.write_bytes(body)
                result = self.cli("status", "--home", str(self.home))
                self.assertEqual(result.returncode, 64)
                self.assertIn("PROFILE_DRIFT", result.stderr)

    def test_unparseable_staged_child_profile_fails_inspection_with_stable_code(self):
        module = self.load_native()
        home = self.home
        home.mkdir(mode=0o700)
        stage = self.corrupt_file(
            home / "provisioning" / ("b" * 64) / "capture-profile.json"
        )
        (stage.parent / "capture-state").mkdir(mode=0o700)
        with self.assertRaises(module.NativeError) as raised:
            module.inspect_provisioning(home, dict(host="codex"))
        self.assertEqual(str(raised.exception), "CHILD_PROFILE_INVALID")

    def test_unparseable_retained_first_generation_reports_archive_invalid(self):
        module = self.load_native()
        home = self.home
        home.mkdir(mode=0o700)
        session = self.session_key("session-1")
        first = "e" * 64
        locator = self.corrupt_file(
            home / "retained-bindings" / (session + ".json"),
            json.dumps(
                dict(session=session, workspace="a" * 64, firstGeneration=first)
            ).encode(),
        )
        self.corrupt_file(home / "archive" / session / (first + ".json"), b"{")
        envelope = dict(binding=dict(workspace="a" * 64), generation=first)
        with self.assertRaises(module.NativeError) as raised:
            module.retained_locator(home, session, envelope)
        self.assertEqual(str(raised.exception), "RETENTION_ARCHIVE_INVALID")
        self.assertTrue(locator.exists())

    def test_status_flags_only_an_existing_unparseable_state(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="original")
        unknown = self.session_key("never-started")
        for operation in ("profile-status", "status"):
            result = self.cli(operation, "--home", str(self.home), "--session", unknown)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("state_invalid", json.loads(result.stdout))

        self.state_paths()[0].write_bytes(b"not json")
        flagged = self.cli(
            "profile-status",
            "--home",
            str(self.home),
            "--session",
            self.session_key("session-1"),
        )
        self.assertEqual(flagged.returncode, 0, flagged.stderr)
        self.assertTrue(json.loads(flagged.stdout)["state_invalid"])

    def test_project_drain_status_fails_closed_on_a_corrupt_state(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="original")
        self.state_paths()[0].write_bytes(b"not json")

        result = self.cli(
            "drain-status",
            "--home",
            str(self.home),
            "--session",
            self.session_key("session-1"),
        )

        self.assertEqual(result.returncode, 64)
        self.assertIn("STATE_INVALID", result.stderr)

    def test_repair_state_flag_is_rejected_outside_takeover(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="original")

        result = self.cli(
            "status",
            "--repair-state",
            "--home",
            str(self.home),
            "--session",
            self.session_key("session-1"),
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ARGUMENTS_INVALID", result.stderr)

    def test_status_reports_an_unreadable_state_by_its_own_code(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="original")
        self.state_paths()[0].chmod(0o644)

        result = self.cli(
            "profile-status",
            "--home",
            str(self.home),
            "--session",
            self.session_key("session-1"),
        )

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("PRIVATE_FILE_INVALID", result.stderr)
        self.assertNotIn("repair-state", result.stdout)

    def test_repair_state_refuses_a_session_that_never_started(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="original")
        state = json.loads(self.state_paths()[0].read_text())
        skipped = self.cli(
            "skip",
            "--home",
            str(self.home),
            "--session",
            self.session_key("session-1"),
            "--turn",
            state["turn"],
            "--reason",
            "no_meaningful_work",
        )
        self.assertEqual(skipped.returncode, 0, skipped.stderr)
        unknown = self.session_key("never-started")
        status = self.cli("status", "--home", str(self.home), "--session", unknown)
        self.assertEqual(status.returncode, 0, status.stderr)

        # The status call and the first refusal both leave a lock file behind;
        # neither may make the never-started session repairable.
        for _ in range(2):
            refused = self.repair(unknown)
            self.assertNotEqual(refused.returncode, 0)
            self.assertIn("REPAIR_STATE_NOT_INVALID", refused.stderr)
        self.assertFalse((self.home / "capture-state" / (unknown + ".json")).exists())

    def test_repair_state_records_durable_outage_in_project_scope(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="original")
        path = self.state_paths()[0]
        session = path.stem
        self.corrupt_file(path, b"not json")
        repaired = self.repair(session)
        self.assertEqual(repaired.returncode, 0, repaired.stderr)
        outcome = json.loads(repaired.stdout)
        self.assertFalse(outcome["range_known"])
        self.assertIn("other repositories", outcome["note"])

        path.with_name(path.name + ".invalid").unlink()
        path.unlink()
        after = json.loads(self.cli("drain-status", "--home", str(self.home)).stdout)
        self.assertEqual(after["status"], "inspected")
        self.assertTrue(after["quiescent"])
        self.assertEqual(after["outages"], [{
            "schemaVersion": 1,
            "session": session,
            "project": str(self.project),
            "observed_head": None,
            "range_known": False,
            "verification": "command-stopped-and-history-inspected",
        }])
        self.assertFalse(after["outages_truncated"])

    def test_corrupt_outage_journal_fails_closed(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="original")
        path = self.state_paths()[0]
        self.corrupt_file(path)
        repaired = self.repair(path.stem)
        self.assertEqual(repaired.returncode, 0, repaired.stderr)
        entry, = (self.home / "outage-journal").glob("*.json")
        record = json.loads(entry.read_bytes())
        broken = [
            b"not json",
            b"{}",
            b"[" * 2000 + b"]" * 2000,
            *(json.dumps(dict(record, **change)).encode() for change in (
                {"schemaVersion": True},
                {"session": None},
                {"observed_head": 42},
                {"range_known": True},
            )),
        ]
        for payload in broken:
            with self.subTest(payload=payload[:80]):
                self.corrupt_file(entry, payload)
                drain = self.cli("drain-status", "--home", str(self.home))
                self.assertEqual(drain.returncode, 64)
                self.assertIn("OUTAGE_JOURNAL_INVALID", drain.stderr)
                self.assertEqual(drain.stdout, "")
                self.assertEqual(entry.read_bytes(), payload)

    def test_outage_history_limit_only_bounds_drain_output(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="original")
        path = self.state_paths()[0]
        journal = self.home / "outage-journal"
        older = json.dumps({
            "schemaVersion": 1,
            "session": "f" * 64,
            "project": str(self.project),
            "observed_head": None,
            "range_known": False,
            "verification": "command-stopped-and-history-inspected",
        }).encode()
        for index in range(256):
            entry = self.corrupt_file(journal / f"{index:064x}.json", older)
            os.utime(entry, (1, 1))
        self.corrupt_file(path)
        repaired = self.repair(path.stem)
        self.assertEqual(repaired.returncode, 0, repaired.stderr)
        drain = json.loads(self.cli("drain-status", "--home", str(self.home)).stdout)
        self.assertEqual(len(drain["outages"]), 256)
        self.assertTrue(drain["outages_truncated"])
        self.assertEqual(drain["outages"][0]["session"], path.stem)
        self.assertEqual(len(list(journal.glob("*.json"))), 257)
        self.assertEqual((journal / f"{0:064x}.json").read_bytes(), older)

    def test_repair_state_requires_explicit_verification(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="original")
        path = self.state_paths()[0]
        session = path.stem
        self.corrupt_file(path, b"not json")
        unsigned = self.cli(
            "takeover",
            "--repair-state",
            "--home",
            str(self.home),
            "--session",
            session,
        )
        self.assertEqual(unsigned.returncode, 64)
        self.assertIn("INTERRUPTED_VERIFICATION_REQUIRED", unsigned.stderr)
        self.assertEqual(path.read_bytes(), b"not json")
        self.assertFalse((path.parent / (session + ".json.invalid")).exists())
        self.assertEqual(list(self.home.glob("outage-journal/*.json")), [])

    def test_repair_state_rejects_a_malformed_session_key(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="original")
        refused = self.cli(
            "takeover",
            "--repair-state",
            "--home",
            str(self.home),
            "--session",
            "not-hex",
            "--verification",
            "command-stopped-and-history-inspected",
        )
        self.assertEqual(refused.returncode, 64)
        self.assertIn("SESSION_KEY_INVALID", refused.stderr)
        self.assertEqual(list(self.home.glob("outage-journal/*.json")), [])
        self.assertEqual(list((self.home / "capture-state").glob("*.invalid")), [])

    def test_repair_state_requires_the_session_to_own_the_gate(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="session A")
        self.live_snapshot()
        second_key = self.session_key("session-2")
        blocked = self.cli(
            "takeover",
            "--repair-state",
            "--home",
            str(self.home),
            "--session",
            second_key,
            "--verification",
            "command-stopped-and-history-inspected",
        )
        self.assertEqual(blocked.returncode, 64)
        self.assertIn("INTERRUPTED_OWNERSHIP_REQUIRED", blocked.stderr)
        self.assertEqual(list(self.home.glob("outage-journal/*.json")), [])
        self.assertEqual(list((self.home / "capture-state").glob("*.invalid")), [])

    def test_repair_state_clears_an_invalid_gate_without_repairing(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="original")
        path = self.state_paths()[0]
        session = path.stem
        self.corrupt_file(path, b"not json")
        gate = self.home / "capture-state" / "active.json"
        self.corrupt_file(gate, b"not json")
        cleared = self.cli(
            "takeover",
            "--repair-state",
            "--home",
            str(self.home),
            "--session",
            session,
            "--verification",
            "command-stopped-and-history-inspected",
        )
        self.assertEqual(cleared.returncode, 0, cleared.stderr)
        self.assertEqual(json.loads(cleared.stdout), {"status": "cleared_invalid_gate"})
        self.assertFalse(gate.exists())
        # The gate was cleared, but the state was not repaired.
        self.assertEqual(path.read_bytes(), b"not json")
        self.assertFalse((path.parent / (session + ".json.invalid")).exists())
        self.assertEqual(list(self.home.glob("outage-journal/*.json")), [])

    def test_repair_state_without_a_head_reports_head_unavailable(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="original")
        path = self.state_paths()[0]
        session = path.stem
        self.corrupt_file(path, b"not json")
        repaired = self.repair(session)
        self.assertEqual(repaired.returncode, 0, repaired.stderr)
        outcome = json.loads(repaired.stdout)
        self.assertEqual(outcome["status"], "repaired")
        self.assertIsNone(outcome["observed_head"])
        self.assertTrue(outcome["head_unavailable"])
        self.assertFalse(outcome["range_known"])
        entry, = (self.home / "outage-journal").glob("*.json")
        record = json.loads(entry.read_bytes())
        self.assertEqual(record["session"], session)
        self.assertIsNone(record["observed_head"])
        self.assertEqual(record["project"], str(self.project))
        self.assertEqual(record["range_known"], False)

    def test_repair_state_preserves_repeated_outages_with_identical_corruption(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="original")
        path = self.state_paths()[0]
        session = path.stem
        quarantined = path.with_suffix(".json.invalid")
        journal = self.home / "outage-journal"
        expected = set()
        for count, payload in enumerate((b"first", b"repeat", b"third", b"repeat"), 1):
            with self.subTest(outage=count):
                self.corrupt_file(path, payload)
                repaired = self.repair(session)
                self.assertEqual(repaired.returncode, 0, repaired.stderr)
                outcome = json.loads(repaired.stdout)
                self.assertEqual(outcome["status"], "repaired")
                self.assertFalse(outcome["range_known"])
                self.assertEqual(quarantined.read_bytes(), payload)
                entries = list(journal.glob("*.json"))
                self.assertEqual(len(entries), count)
                self.assertEqual(
                    {json.loads(entry.read_bytes())["session"] for entry in entries},
                    {session},
                )
                expected.add(payload)
                self.assertEqual(
                    {entry.read_bytes() for entry in path.parent.glob("*.json.invalid")},
                    expected,
                )

    def test_repair_state_preserves_quarantines_for_two_sessions(self):
        self.configure()
        for session_id, payload in (("session-1", b"first A"), ("session-2", b"first B")):
            started = self.cli(
                "hook",
                "--home",
                str(self.home),
                payload={
                    **self.event("UserPromptSubmit", prompt="original"),
                    "session_id": session_id,
                },
            )
            self.assertEqual(started.returncode, 0, started.stderr)
            session = self.session_key(session_id)
            path = self.home / "capture-state" / f"{session}.json"
            for corruption in (payload, b"common truncation"):
                self.corrupt_file(path, corruption)
                repaired = self.repair(session)
                self.assertEqual(repaired.returncode, 0, repaired.stderr)
            quarantine = path.with_suffix(".json.invalid")
            self.assertEqual(quarantine.read_bytes(), b"common truncation")
            retained, = path.parent.glob(f"{session}.*.json.invalid")
            self.assertEqual(retained.read_bytes(), payload)
            outage_id = retained.name.split(".")[1]
            record = self.home / "outage-journal" / f"{outage_id}.json"
            self.assertEqual(json.loads(record.read_bytes())["session"], session)

    def interrupt_second_repair(self, path, *, before):
        self.corrupt_file(path, b"first outage")
        first = self.repair(path.stem)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.git("commit", "--allow-empty", "-m", "before interruption")
        self.corrupt_file(path, b"second outage")

        native = self.load_native()
        atomic_write = native.atomic_write

        def interrupted_write(destination, *args, **kwargs):
            if destination == before:
                raise OSError("fixture repair interruption")
            return atomic_write(destination, *args, **kwargs)

        argv = [
            native.__file__, "takeover", "--repair-state", "--home", str(self.home),
            "--session", path.stem,
            "--verification", "command-stopped-and-history-inspected",
        ]
        with (
            mock.patch.object(native, "atomic_write", interrupted_write),
            mock.patch.object(sys, "argv", argv),
            self.assertRaisesRegex(OSError, "fixture repair interruption"),
        ):
            native.main()

        journal = self.home / "outage-journal"
        entries = {entry.name: entry.read_bytes() for entry in journal.glob("*.json")}
        self.assertEqual(len(entries), 2)
        return entries

    def test_repair_state_refuses_a_retained_entry_with_different_bytes(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="original")
        path = self.state_paths()[0]
        quarantined = path.with_suffix(".json.invalid")
        entries = self.interrupt_second_repair(path, before=quarantined)
        retained, = set(path.parent.glob("*.json.invalid")) - {quarantined}
        self.corrupt_file(retained, b"second outage")

        refused = self.repair(path.stem)
        self.assertEqual(refused.returncode, 64)
        self.assertIn("REPAIR_QUARANTINE_AMBIGUOUS", refused.stderr)
        self.assertEqual(quarantined.read_bytes(), b"first outage")
        self.assertEqual(retained.read_bytes(), b"second outage")
        self.assertEqual(path.read_bytes(), b"second outage")
        self.assertEqual(
            {entry.name: entry.read_bytes() for entry in
             (self.home / "outage-journal").glob("*.json")},
            entries,
        )

    def test_repair_state_resumes_interrupted_quarantine_rotation(self):
        for boundary in ("quarantine", "replacement"):
            with self.subTest(boundary=boundary), tempfile.TemporaryDirectory(
                dir=self.directory
            ) as fixture:
                self.home = Path(fixture) / "codex"
                self.configure()
                self.hook("UserPromptSubmit", prompt="original")
                path = self.state_paths()[0]
                quarantined = path.with_suffix(".json.invalid")
                entries = self.interrupt_second_repair(
                    path, before=quarantined if boundary == "quarantine" else path
                )
                retained, = set(path.parent.glob("*.json.invalid")) - {quarantined}
                self.assertEqual(retained.read_bytes(), b"first outage")
                expected_head = self.git("rev-parse", "HEAD").stdout.strip()
                self.git("commit", "--allow-empty", "-m", "before retry")

                repaired = self.repair(path.stem)
                self.assertEqual(repaired.returncode, 0, repaired.stderr)
                outcome = json.loads(repaired.stdout)
                self.assertEqual(outcome["status"], "repaired")
                self.assertEqual(outcome["observed_head"], expected_head)
                self.assertEqual(quarantined.read_bytes(), b"second outage")
                self.assertEqual(retained.read_bytes(), b"first outage")
                self.assertEqual(
                    {entry.name: entry.read_bytes() for entry in
                     (self.home / "outage-journal").glob("*.json")},
                    entries,
                )


class ClaudePluginCaptureTest(NativeCaptureFixture):
    expected_rewrite_decision = None

    test_pending_capture_allows_next_commit_without_promoting_old_evidence = (
        NativeCaptureTest.test_pending_capture_allows_next_commit_without_promoting_old_evidence
    )
    test_capture_proof_failure_preserves_git_exit_and_never_executes_twice = (
        NativeCaptureTest.test_capture_proof_failure_preserves_git_exit_and_never_executes_twice
    )
    test_post_git_persistence_failure_preserves_exit_and_refuses_reexecution = (
        NativeCaptureTest.test_post_git_persistence_failure_preserves_exit_and_refuses_reexecution
    )

    def test_project_scope_retires_stale_watcher_snapshot_on_next_prompt(self):
        # Project scope calls engine_hook directly, without user_hook's retire.
        path = self.start()
        self.save(path, bare=True)
        turn = json.loads(path.read_text())["turn"]
        self.put_stale_watcher_snapshot(path)
        self.transcript.write_text(
            self.transcript.read_text() + '{"type":"user","uuid":"next"}\n'
        )

        output = self.hook("UserPromptSubmit", prompt="next")

        self.assertNotIn("PREVIOUS_CAPTURE_UNRESOLVED", json.dumps(output))
        state = json.loads(path.read_text())
        self.assertNotEqual(state["turn"], turn)
        self.assertEqual(state["snapshots"], {})
        self.assert_stale_watcher_miss_journaled(path)

    def saved_session(self):
        self.configure()
        self.git("commit", "--allow-empty", "-m", "base")
        self.hook("UserPromptSubmit", prompt="work")
        [path] = self.state_paths()
        self.save(path, bare=True)
        return path

    def test_next_prompt_retries_own_idle_gate_release_after_busy_lock(self):
        path = self.saved_session()
        gate = self.hold_gate(path)
        self.put_stale_watcher_snapshot(path)

        with self.load_native().gate_lock(path.parent.parent):
            self.hook("UserPromptSubmit", prompt="busy")
            self.assertEqual(json.loads(path.read_text())["snapshots"], {})
            self.assertTrue(gate.exists())

        self.hook("UserPromptSubmit", prompt="retry")
        self.assertFalse(gate.exists())

    def test_busy_gate_lock_is_silent_without_an_own_gate(self):
        path = self.saved_session()

        with self.load_native().gate_lock(path.parent.parent):
            result = self.cli(
                "hook",
                "--home",
                str(self.home),
                payload=self.event("SessionStart", source="resume"),
            )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("could not be released", result.stderr)

    def test_busy_state_keeps_commit_gate_and_unrelated_shell_advisory(self):
        self.start()
        path, _, commit = self.pending_commit()
        native = self.load_native()
        self.assert_busy_commit_guard(
            path, (("state", lambda: native.state_lock(self.home, path.stem)),)
        )
        self.assertEqual(self.prepare(path, commit).returncode, 0)

    def setUp(self):
        super().setUp()
        self.transcript = self.directory / "conversation.jsonl"
        self.transcript.write_text('{"type":"system","uuid":"start"}\n')
        (self.project / ".claude").mkdir()
        (self.project / ".claude/settings.json").write_text(
            '{"hooks":{},"custom":true}\n'
        )
        (self.project / "CLAUDE.md").write_text("Keep project policy\n")

    def configure(self, **extra):
        return self.cli(
            "attach",
            "--host",
            "claude-plugin",
            "--home",
            str(self.home),
            "--project",
            str(self.project),
            "--folder",
            "Projects/Development/fixture/native",
            "--daily-folder",
            extra.get("daily", "Journal"),
            "--release-sha256",
            extra.get("digest", self.digest),
            *(["--project-mode", extra["mode"]] if "mode" in extra else []),
        )

    def event(self, name, **extra):
        return {
            **dict(
                session_id="session-1",
                cwd=str(self.project),
                transcript_path=str(self.transcript),
                hook_event_name=name,
            ),
            **extra,
        }

    def start(self):
        result = self.configure()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.hook("UserPromptSubmit", prompt="Implement the change")
        return next(iter(self.state_paths()))

    def commit_arguments(self, path, items=None, *, output=None):
        if output is None:
            output = self.hook("SessionStart", source="resume")
        guidance = output["hookSpecificOutput"]["additionalContext"]
        encoded = next(
            line.removeprefix("Commit capture arguments: ")
            for line in guidance.split("\n")
            if line.startswith("Commit capture arguments: ")
        )
        arguments = json.loads(encoded)
        self.assertNotIn("pipe JSON", guidance)
        if items is not None:
            branch = arguments["content"].split("\n")[0]
            arguments["content"] = "\n".join([branch, *("- " + x for x in items)])
        return arguments

    def commit_event(self, arguments, call="direct-commit-write"):
        return dict(
            tool_name="mcp__obsidian-write__obsidian_daily_append",
            tool_use_id=call,
            tool_input=arguments,
        )

    def commit_receipt(self, arguments):
        return dict(
            status="committed",
            request_id="direct-fixture",
            idempotency_key=arguments["idempotency_key"],
            path=arguments["target_path"],
            affected_paths=[arguments["target_path"]],
            warnings=[],
            recovery={"required": False, "action": ""},
            error_code=None,
            retryable=False,
        )

    def test_direct_commit_prepares_and_settles_without_shell_prepare(self):
        path = self.start()
        _, state, commit = self.pending_commit()
        items = ["Implemented fixture change", "Verified Git effects", "Kept MCP scope"]
        arguments = self.commit_arguments(path, items)
        metadata = state["commits"][commit]["metadata"]
        self.assertEqual(arguments["skip_if_hash"], metadata["hash"])
        self.assertEqual(
            arguments["section"], f"## {metadata['time']} - {metadata['hash']}"
        )
        self.assertEqual(
            arguments["target_path"],
            f"Projects/Development/local/project/{metadata['date']}.md",
        )
        expected_key = hashlib.sha256(
            ("local/project\0" + metadata["hash"]).encode()
        ).hexdigest()
        self.assertEqual(arguments["idempotency_key"], "commit-capture:" + expected_key)
        event = self.commit_event(arguments)
        self.assertEqual(self.hook("PreToolUse", **event), {})
        pending = json.loads(path.read_text())["commits"][commit]
        self.assertEqual(pending["native_arguments"], arguments)
        self.assertEqual(pending["request"], {"context": items})
        self.assertEqual(pending["in_flight"], event["tool_use_id"])
        self.assertEqual(pending["status"], "pending")
        before = path.read_bytes()
        self.assertEqual(self.hook("PreToolUse", **event), {})
        self.assertEqual(path.read_bytes(), before)
        self.hook(
            "PostToolUse",
            **event,
            tool_response=json.dumps(self.commit_receipt(arguments)),
        )
        self.assertEqual(
            json.loads(path.read_text())["commits"][commit]["status"], "committed"
        )
        self.save(path)
        self.assertEqual(self.hook("Stop", stop_hook_active=False), {})
        self.assertTrue(json.loads(self.drain().stdout)["quiescent"])

    def test_direct_commit_rejects_noncanonical_arguments_without_preparing(self):
        path = self.start()
        _, _, commit = self.pending_commit()
        arguments = self.commit_arguments(
            path, ["First fact", "Second fact", "Third fact"]
        )
        branch = arguments["content"].split("\n")[0]
        changes = [
            {"target_path": "Other/forged.md"},
            {"skip_if_hash": arguments["skip_if_hash"][:8]},
            {"section": "## forged"},
            {"init_content": "forged frontmatter"},
            {"date": "2026-01-01"},
            {"request_id": "extra-field"},
            {"content": '- Branch: "forged"\n- A fact'},
            {"content": branch + "\nnot a bullet"},
            {"content": branch + "\n- "},
            {"content": branch + "\n- fact\n"},
            {"content": branch + "\n- fact\r"},
            {"content": branch + "\n- fact\tmore"},
            {"content": branch + "\n- fact\x7f"},
            {"content": branch + "\n- \ud800"},
            {"content": branch + "\n- " + "é" * 2049},
            {"content": branch + "\n- fact" * 9},
            {"content": None},
            {"content": self.commit_arguments(path)["content"]},
        ]
        before = path.read_bytes()
        for change in changes:
            with self.subTest(
                fields=list(change), content=repr(change.get("content"))[:80]
            ):
                denied = self.hook(
                    "PreToolUse", **self.commit_event(dict(arguments, **change))
                )
                self.assertEqual(
                    denied["hookSpecificOutput"]["permissionDecision"], "deny"
                )
                self.assertEqual(path.read_bytes(), before)
        self.assertNotIn(
            "native_arguments", json.loads(path.read_text())["commits"][commit]
        )
        manual = dict(arguments, idempotency_key="manual-other-key")
        self.assertEqual(self.hook("PreToolUse", **self.commit_event(manual)), {})
        self.assertEqual(path.read_bytes(), before)

    def test_direct_commit_post_cannot_prepare_or_settle_without_matching_pre(self):
        path = self.start()
        _, _, commit = self.pending_commit()
        arguments = self.commit_arguments(path, ["A fact"])
        event = self.commit_event(arguments)
        before = path.read_bytes()
        self.hook("PostToolUse", **event, tool_response=self.commit_receipt(arguments))
        self.assertEqual(path.read_bytes(), before)
        self.hook("PreToolUse", **event)
        prepared = path.read_bytes()
        self.hook(
            "PostToolUse",
            **self.commit_event(arguments, "orphan"),
            tool_response=self.commit_receipt(arguments),
        )
        self.assertEqual(path.read_bytes(), prepared)
        self.assertEqual(
            json.loads(path.read_text())["commits"][commit]["status"], "pending"
        )

    def test_expired_token_leaves_a_save_ready_to_resend_after_renewal(self):
        path = self.start()
        _, _, commit = self.pending_commit()
        error = (
            "Error POSTing to endpoint: Access token expired at 2026-12-28T19:20:20Z. "
            "SECRET-PROVIDER-ERROR"
        )
        session_event = dict(
            tool_name="mcp__obsidian-write__obsidian_keeper_save",
            tool_use_id="expired-session",
            tool_input=self.session_arguments(path),
        )
        commit_event = self.commit_event(self.commit_arguments(path, ["A fact"]))
        for event in (session_event, commit_event):
            with self.subTest(tool=event["tool_name"]):
                self.assertEqual(self.hook("PreToolUse", **event), {})
                output = self.hook("PostToolUseFailure", **event, error=error)
                message = output["hookSpecificOutput"]["additionalContext"]
                self.assertIn("expired at 2026-12-28T19:20:20Z", message)
                self.assertIn("nothing was saved", message)
                self.assertNotIn(
                    "SECRET-PROVIDER-ERROR", path.read_text() + json.dumps(output)
                )
        state = json.loads(path.read_text())
        self.assertFalse(state.get("session_recovery"))
        self.assertFalse(state["session_in_flight"])
        self.assertEqual(state["disposition"], "pending")
        pending = state["commits"][commit]
        self.assertEqual(pending["status"], "pending")
        self.assertFalse(pending.get("recovery"))
        self.assertFalse(pending["in_flight"])
        stopped = self.hook("Stop", stop_hook_active=False)
        self.assertEqual(stopped["decision"], "block")
        self.assertIn("expired at 2026-12-28T19:20:20Z", stopped["reason"])
        self.assertIn("send none of the saves below", stopped["reason"])
        for event in (session_event, commit_event):
            self.assertEqual(
                self.hook("PreToolUse", **dict(event, tool_use_id="after-renewal")), {}
            )
        self.hook(
            "PostToolUse",
            **dict(commit_event, tool_use_id="after-renewal"),
            tool_response=self.commit_receipt(commit_event["tool_input"]),
        )
        state = json.loads(path.read_text())
        self.assertEqual(state["commits"][commit]["status"], "committed")
        self.assertNotIn("expired_token", state)

    def test_receipt_that_mentions_an_expired_token_still_needs_recovery(self):
        path = self.start()
        event = dict(
            tool_name="mcp__obsidian-write__obsidian_keeper_save",
            tool_use_id="partial",
            tool_input=self.session_arguments(path),
        )
        self.hook("PreToolUse", **event)
        receipt = dict(
            status="partial",
            idempotency_key=event["tool_input"]["idempotency_key"],
            warnings=["Access token expired at 2026-12-28T19:20:20Z"],
        )
        self.hook("PostToolUseFailure", **event, error=json.dumps(receipt))
        state = json.loads(path.read_text())
        self.assertTrue(state["session_recovery"])
        self.assertNotIn("expired_token", state)

    def test_direct_commit_retry_preserves_arguments_and_requires_recovery_review(self):
        path = self.start()
        _, _, commit = self.pending_commit()
        arguments = self.commit_arguments(path, ["Original fact"])
        event = self.commit_event(arguments)
        self.hook("PreToolUse", **event)
        self.git("branch", "-m", "renamed-after-preparation")
        self.git("remote", "add", "origin", "git@github.com:changed/identity.git")
        self.assertEqual(self.commit_arguments(path), arguments)
        for alternate in (
            dict(arguments, content=arguments["content"] + "\n- Changed"),
            arguments,
        ):
            denied = self.hook(
                "PreToolUse", **self.commit_event(alternate, "overlapping")
            )
            self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")
        self.hook("PostToolUseFailure", **event, error="fixture failure")
        before = path.read_bytes()
        self.assertEqual(self.commit_arguments(path), arguments)
        denied = self.hook("PreToolUse", **self.commit_event(arguments, "unreviewed"))
        self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(path.read_bytes(), before)
        pending = json.loads(before)["commits"][commit]
        retry = self.cli(
            "retry",
            "--home",
            str(self.home),
            "--session",
            path.stem,
            "--commit",
            commit,
            "--payload-sha256",
            pending["payload_digest"],
            "--verification",
            "authoritative-path-inspected",
        )
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertEqual(json.loads(retry.stdout)["arguments"], arguments)
        event = self.commit_event(arguments, "reviewed")
        self.assertEqual(self.hook("PreToolUse", **event), {})
        self.hook("PostToolUse", **event, tool_response=self.commit_receipt(arguments))
        self.assertEqual(
            json.loads(path.read_text())["commits"][commit]["status"], "committed"
        )

    def test_direct_commit_revalidates_head_before_preparation(self):
        path = self.start()
        self.pending_commit()
        arguments = self.commit_arguments(path, ["A fact"])
        self.git(
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "--allow-empty",
            "-m",
            "external",
        )
        before = path.read_bytes()
        denied = self.hook("PreToolUse", **self.commit_event(arguments))
        self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn(
            "COMMIT_EVENT_REJECTED",
            denied["hookSpecificOutput"]["permissionDecisionReason"],
        )
        self.assertEqual(path.read_bytes(), before)

    def test_direct_commit_accepts_existing_context_byte_and_item_limits(self):
        path = self.start()
        _, _, commit = self.pending_commit()
        items = ["é" * 2046 + "\u2028x"] + ["x" * 4096] * 7
        arguments = self.commit_arguments(path, items)
        self.assertEqual(self.hook("PreToolUse", **self.commit_event(arguments)), {})
        self.assertEqual(
            json.loads(path.read_text())["commits"][commit]["request"],
            {"context": items},
        )

    def test_direct_commit_ambiguous_identity_denies_without_preparation(self):
        path = self.start()
        _, state, commit = self.pending_commit()
        arguments = self.commit_arguments(path, ["A fact"])
        state["commits"]["0" * 64] = dict(state["commits"][commit])
        path.write_text(json.dumps(state))
        before = path.read_bytes()
        denied = self.hook("PreToolUse", **self.commit_event(arguments))
        self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn(
            "COMMIT_EVENT_AMBIGUOUS",
            denied["hookSpecificOutput"]["permissionDecisionReason"],
        )
        self.assertEqual(path.read_bytes(), before)

    def test_direct_commit_persistence_failure_denies_before_write(self):
        path = self.start()
        self.pending_commit()
        arguments = self.commit_arguments(path, ["A fact"])
        native = self.load_native()
        home, profile = native.load_profile(self.home)
        before = path.read_bytes()
        with mock.patch.object(
            native, "atomic_write", side_effect=OSError("fixture failure")
        ):
            denied = native.hook(
                home, profile, self.event("PreToolUse", **self.commit_event(arguments))
            )
        self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(self.hook("PreToolUse", **self.commit_event(arguments)), {})

    def test_direct_commit_guidance_preserves_tool_like_metadata_and_context(self):
        path = self.start()
        branch = "codex/mcp__obsidian_write__obsidian_keeper_save"
        self.git("branch", "-m", branch)
        self.pending_commit()
        arguments = self.commit_arguments(
            path, ["Used mcp__obsidian_write__obsidian_daily_append literally"]
        )
        self.assertEqual(
            arguments["content"].split("\n")[0], "- Branch: " + json.dumps(branch)
        )
        self.assertEqual(self.hook("PreToolUse", **self.commit_event(arguments)), {})
        self.assertEqual(self.commit_arguments(path), arguments)

    def test_direct_commit_producer_timeout_denies_without_preparing(self):
        path = self.start()
        self.pending_commit()
        arguments = self.commit_arguments(path, ["A fact"])
        native = self.load_native()
        home, profile = native.load_profile(self.home)
        consumer = runpy.run_path(str(self.bundle / "bin/obsidian-mcp-capture-commit"))
        run_path = native.runpy.run_path
        processes = []

        def load_runtime(script):
            return (
                consumer
                if Path(script).name == "obsidian-mcp-capture-commit"
                else run_path(script)
            )

        def stalled_producer(*args, **kwargs):
            process = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(30)"], **kwargs
            )
            processes.append(process)
            return process

        isolated_subprocess = types.SimpleNamespace(**vars(subprocess))
        isolated_subprocess.Popen = stalled_producer
        consumer["run_producer"].__globals__["subprocess"] = isolated_subprocess
        before = path.read_bytes()
        started = time.monotonic()
        try:
            with mock.patch.object(native.runpy, "run_path", side_effect=load_runtime):
                denied = native.hook(
                    home,
                    profile,
                    self.event("PreToolUse", **self.commit_event(arguments)),
                )
            self.assertLess(time.monotonic() - started, 7)
            self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")
            self.assertEqual(len(processes), 1)
            self.assertIsNotNone(processes[0].poll())
            self.assertEqual(path.read_bytes(), before)
        finally:
            for process in processes:
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=5)
        self.assertEqual(self.hook("PreToolUse", **self.commit_event(arguments)), {})

    def test_subdirectory_prompt_and_commit_preserve_relative_pathspec(self):
        child = self.project / "src"
        child.mkdir()
        for path in (self.project / "relative.txt", child / "relative.txt"):
            path.write_text("before\n")
        self.git("add", "relative.txt", "src/relative.txt")
        self.git("-c", "core.hooksPath=/dev/null", "commit", "-m", "initial fixture")
        attached = self.configure()
        self.assertEqual(attached.returncode, 0, attached.stderr)
        guidance = self.hook(
            "UserPromptSubmit", cwd=str(child), prompt="Capture work from src"
        )
        self.assertIn("obsidian_keeper_save", json.dumps(guidance))
        for path in (self.project / "relative.txt", child / "relative.txt"):
            path.write_text("after\n")
        self.git("add", "relative.txt", "src/relative.txt")
        event = dict(
            cwd=str(child),
            tool_name="Bash",
            tool_use_id="subdir-commit",
            tool_input={"command": "git commit -m fixture relative.txt"},
        )
        rewritten = self.hook("PreToolUse", **event)
        executed = self.execute_rewritten(rewritten)
        self.assertEqual(executed.returncode, 0, executed.stderr)
        self.hook("PostToolUse", **event, tool_response=executed.stdout)
        self.assertEqual(
            self.git("show", "--format=", "--name-only", "HEAD").stdout.strip(),
            "src/relative.txt",
        )
        self.assertEqual(
            self.git("diff", "--cached", "--name-only").stdout.strip(), "relative.txt"
        )
        path = next(iter(self.state_paths()))
        (pending,) = json.loads(path.read_text())["commits"].values()
        self.assertEqual(pending["metadata"]["files"], ["src/relative.txt"])

    def test_nested_foreign_repository_is_not_the_registered_project(self):
        self.configure()
        child = self.project / "nested"
        child.mkdir()
        self.git("-C", str(child), "init")
        output = self.hook(
            "UserPromptSubmit", cwd=str(child), prompt="Foreign nested repository"
        )
        self.assertNotIn("decision", output)
        self.assertIn("PROJECT_MISMATCH", json.dumps(output))
        self.assertFalse(self.state_paths())

    def test_failure_envelope_keeps_original_claude_event_name(self):
        path = self.start()
        arguments = self.session_arguments(path)
        event = dict(
            tool_name="mcp__obsidian-write__obsidian_keeper_save",
            tool_use_id="failure-envelope",
            tool_input=arguments,
        )
        self.hook("PreToolUse", **event)
        output = self.hook(
            "PostToolUseFailure",
            **dict(event, tool_use_id="orphan-failure"),
            error="Transport interrupted",
        )
        self.assertEqual(
            output["hookSpecificOutput"]["hookEventName"], "PostToolUseFailure"
        )
        self.assertEqual(
            json.loads(path.read_text())["session_in_flight"], "failure-envelope"
        )

    def save(
        self,
        path,
        call="session-write",
        status="committed",
        array=False,
        bare=False,
        receipt_changes=None,
    ):
        args = self.session_arguments(path)
        plan = json.loads(path.read_text())["session_save"]
        event = dict(
            tool_name="mcp__obsidian-write__obsidian_keeper_save",
            tool_use_id=call,
            tool_input=args,
        )
        self.assertEqual(self.hook("PreToolUse", **event), {})
        receipt = dict(
            status=status,
            request_id="fixture",
            idempotency_key=args["idempotency_key"],
            path=plan["path"],
            affected_paths=[plan["path"], plan["index"], plan["daily"]],
            warnings=[],
            recovery={"required": False, "action": ""},
            error_code=None,
            retryable=False,
        )
        receipt.update(receipt_changes or {})
        result = (
            [{"type": "text", "text": json.dumps(receipt)}]
            if array
            else {"structuredContent": receipt}
        )
        if bare:
            result = json.dumps(receipt)
        return self.hook("PostToolUse", **event, tool_response=result)

    def test_actual_claude_json_receipt_string_settles_capture_without_stop_loop(self):
        path = self.start()
        self.save(path, bare=True)
        state = json.loads(path.read_text())
        self.assertEqual(state["disposition"], "saved")
        self.assertFalse(state["session_recovery"])
        self.assertEqual(self.hook("Stop", stop_hook_active=False), {})
        self.assertTrue(json.loads(self.drain().stdout)["quiescent"])

    def test_bare_host_receipt_still_requires_exact_path_and_schema(self):
        path = self.start()
        self.save(path, bare=True, receipt_changes={"path": "Other/forged.md"})
        state = json.loads(path.read_text())
        self.assertEqual(state["disposition"], "pending")
        self.assertTrue(state["session_recovery"])
        self.assertFalse(json.loads(self.drain().stdout)["quiescent"])

    def test_actual_claude_bare_commit_receipt_uses_shared_strict_validator(self):
        path = self.start()
        _path, _state, commit = self.pending_commit()
        prepared = self.prepare(path, commit)
        self.assertEqual(prepared.returncode, 0, prepared.stderr)
        args = json.loads(prepared.stdout)["arguments"]
        event = dict(
            tool_name="mcp__obsidian-write__obsidian_daily_append",
            tool_use_id="bare-commit",
            tool_input=args,
        )
        self.hook("PreToolUse", **event)
        receipt = dict(
            status="committed",
            request_id="fixture-bare",
            idempotency_key=args["idempotency_key"],
            path=args["target_path"],
            affected_paths=[args["target_path"]],
            warnings=[],
            recovery={"required": False, "action": ""},
            error_code=None,
            retryable=False,
        )
        self.hook("PostToolUse", **event, tool_response=json.dumps(receipt))
        pending = json.loads(path.read_text())["commits"][commit]
        self.assertEqual(pending["status"], "committed")
        self.assertFalse(pending.get("recovery"))

    def test_over_nested_claude_commit_receipt_records_recovery(self):
        path = self.start()
        _path, _state, commit = self.pending_commit()
        arguments = json.loads(self.prepare(path, commit).stdout)["arguments"]
        self.assert_over_nested_commit_receipts_need_recovery(
            path, commit, self.commit_event(arguments)
        )

    def test_over_nested_claude_session_receipt_records_recovery(self):
        self.assert_over_nested_session_receipts_need_recovery(
            self.start(), "mcp__obsidian-write__obsidian_keeper_save"
        )

    def drain(self):
        return self.cli("drain-status", "--home", str(self.home))

    def test_capabilities_and_attach_preserve_host_files_and_verify_release(self):
        result = self.cli("capabilities", "--release-sha256", self.digest)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("claude-plugin", json.loads(result.stdout)["hosts"])
        self.assertEqual(json.loads(result.stdout)["apiVersion"], 1)
        self.assertEqual(
            json.loads(result.stdout)["projectModes"],
            {"claude-plugin": ["git", "directory"], "codex": ["git"]},
        )
        original = (self.project / ".claude/settings.json").read_bytes()
        result = self.configure(digest="0" * 64)
        self.assertEqual(result.returncode, 64)
        self.assertFalse(self.home.exists())
        self.assertEqual(self.configure().returncode, 0)
        self.assertEqual(
            (self.project / ".claude/settings.json").read_bytes(), original
        )
        self.assertEqual(
            (self.project / "CLAUDE.md").read_text(), "Keep project policy\n"
        )
        self.assertEqual(
            set(p.name for p in self.home.iterdir()),
            {"capture-profile.json", "capture-state"},
        )
        self.assertEqual(self.home.stat().st_mode & 0o777, 0o700)
        profile = self.cli("profile-status", "--home", str(self.home))
        self.assertEqual(profile.returncode, 0, profile.stderr)
        self.assertEqual(json.loads(profile.stdout)["daily_folder"], "Journal")
        self.assertEqual(json.loads(profile.stdout)["host"], "claude-plugin")
        self.assertEqual(self.configure().returncode, 64)

    def test_prompt_occurrence_duplicate_resume_and_repeated_text(self):
        path = self.start()
        before = path.read_bytes()
        self.hook("UserPromptSubmit", prompt="Implement the change")
        self.assertEqual(path.read_bytes(), before)
        resumed = self.hook("SessionStart", source="resume")
        self.assertIn("mcp__obsidian-write__obsidian_keeper_save", json.dumps(resumed))
        self.assertEqual(path.read_bytes(), before)
        self.save(path, array=True)
        saved = json.loads(path.read_text())
        self.assertEqual(saved["disposition"], "saved")
        self.assertTrue(saved["session_save"]["daily"].startswith("Journal/"))
        self.hook("UserPromptSubmit", prompt="Implement the change")
        self.assertEqual(json.loads(path.read_text())["disposition"], "saved")
        self.transcript.write_text(
            self.transcript.read_text() + '{"type":"user","uuid":"next"}\n'
        )
        self.hook("UserPromptSubmit", prompt="Implement the change")
        next_state = json.loads(path.read_text())
        self.assertNotEqual(next_state["turn"], saved["turn"])
        self.assertNotEqual(
            next_state["session_save"]["idempotency_key"],
            saved["session_save"]["idempotency_key"],
        )
        self.assertEqual(next_state["disposition"], "pending")
        self.assertNotIn("Implement the change", path.read_text())
        self.assertNotIn(str(self.transcript), path.read_text())

    def test_legacy_descriptor_without_project_mode_keeps_git_validation(self):
        self.assertEqual(self.configure().returncode, 0)
        path = self.home / "capture-profile.json"
        profile = json.loads(path.read_text())
        profile.pop("projectMode", None)
        path.write_text(json.dumps(profile))
        result = self.cli("profile-status", "--home", str(self.home))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["projectMode"], "git")
        nested = self.project / "nested"
        nested.mkdir()
        subprocess.run(
            ["git", "-C", str(nested), "init"],
            env=self.environment,
            check=True,
            capture_output=True,
        )
        result = self.hook("UserPromptSubmit", cwd=str(nested), prompt="Nested work")
        self.assertNotIn("decision", result)
        self.assertIn("PROJECT_MISMATCH", json.dumps(result))
        self.assertFalse(self.state_paths())

    def test_failed_write_is_unresolved_and_retry_retains_exact_payload(self):
        path = self.start()
        args = self.session_arguments(path)
        event = dict(
            tool_name="mcp__obsidian-write__obsidian_keeper_save",
            tool_use_id="write-failure",
            tool_input=args,
        )
        self.hook("PreToolUse", **event)
        output = self.hook(
            "PostToolUseFailure",
            **event,
            error="SECRET-PROVIDER-ERROR",
            is_interrupt=True,
        )
        state = json.loads(path.read_text())
        self.assertTrue(state["session_recovery"])
        self.assertEqual(state["disposition"], "pending")
        self.assertNotIn("SECRET-PROVIDER-ERROR", path.read_text() + json.dumps(output))
        self.assertEqual(
            self.hook("PreToolUse", **event)["hookSpecificOutput"][
                "permissionDecision"
            ],
            "deny",
        )
        self.assertFalse(json.loads(self.drain().stdout)["quiescent"])
        result = self.cli(
            "retry",
            "--home",
            str(self.home),
            "--session",
            path.stem,
            "--payload-sha256",
            state["session_payload_digest"],
            "--verification",
            "authoritative-path-inspected",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), args)
        changed = self.hook(
            "PreToolUse", **dict(event, tool_input=dict(args, body="Changed"))
        )
        self.assertEqual(changed["hookSpecificOutput"]["permissionDecision"], "deny")
        self.save(path, call="retry-write")
        self.assertTrue(json.loads(self.drain().stdout)["quiescent"])

    def test_compact_skip_runs_through_the_claude_hook(self):
        self.configure()
        prompt = self.hook("UserPromptSubmit", prompt="Fixture no-op")
        stop = self.hook("Stop", stop_hook_active=False)
        (path,) = self.state_paths()
        state = json.loads(path.read_text())
        marker = "OBSIDIAN_MCP_CONTINUE:" + state["turn"] + "\n"
        self.assertEqual(stop["decision"], "block")
        self.assertTrue(stop["reason"].startswith(marker))
        guidance = (prompt["hookSpecificOutput"]["additionalContext"],
                    stop["reason"][len(marker):])
        for text in guidance:
            for field in (state["python"], str(self.bundle), str(self.home),
                          state["session"], state["turn"], str(self.project),
                          "obsidian-mcp-native", "--home", "--session"):
                self.assertNotIn(field, text)
            self.assertLess(len(text), 760)
            self.assertIn("planning/review counts", text)
            self.assertIn("partial or conflict", text)
            self.assertIn("mcp__obsidian-write__obsidian_keeper_save", text)
            for field in ("title", "folder", "date", "idempotency_key"):
                self.assertIn(state["session_save"][field], text)
        pattern = r"false obsidian-capture-skip [a-f0-9]{64} no_meaningful_work"
        command = re.search(pattern, guidance[0]).group()
        self.assertEqual(re.search(pattern, guidance[1]).group(), command)
        literal = subprocess.run(shlex.split(command), capture_output=True, timeout=30)
        self.assertNotEqual(literal.returncode, 0)
        for bad in (command + " && true", command.replace("no_meaningful_work", "other"),
                    command + " ", "`" + command + "`", "cd /tmp && " + command):
            output = self.hook(
                "PreToolUse", tool_name="Bash", tool_use_id="bad-skip",
                tool_input={"command": bad},
            )["hookSpecificOutput"]
            self.assertNotIn("updatedInput", output)
            self.assertIn("SKIP_REQUEST_MALFORMED", output["additionalContext"])
        after = json.loads(path.read_text())
        for field in ("disposition", "session_save", "turn"):
            self.assertEqual(after[field], state[field])
        before = path.read_bytes()
        tool_input = {"command": command, "description": "Acknowledge no capture"}
        output = self.hook(
            "PreToolUse", tool_name="Bash", tool_use_id="skip",
            tool_input=tool_input,
        )["hookSpecificOutput"]
        self.assertNotIn("permissionDecision", output)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(output["updatedInput"]["description"], tool_input["description"])
        result = subprocess.run(
            shlex.split(output["updatedInput"]["command"]), env=self.environment,
            cwd=self.project, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {"status": "skipped_by_policy"})
        self.assertEqual(self.hook("Stop", stop_hook_active=True), {})
        prompt = self.hook("UserPromptSubmit", prompt="New turn")
        output = self.hook(
            "PreToolUse", tool_name="Bash", tool_use_id="stale-skip",
            tool_input=tool_input,
        )["hookSpecificOutput"]
        self.assertNotIn("updatedInput", output)
        self.assertIn("SKIP_RECEIPT_STALE", output["additionalContext"])
        self.assertIn("current Obsidian guidance", output["additionalContext"])
        declined = re.search(
            pattern, prompt["hookSpecificOutput"]["additionalContext"]
        ).group().replace("no_meaningful_work", "user_requested_no_capture")
        output = self.hook(
            "PreToolUse", tool_name="Bash", tool_use_id="declined-skip",
            tool_input={"command": declined},
        )["hookSpecificOutput"]
        result = subprocess.run(
            shlex.split(output["updatedInput"]["command"]), env=self.environment,
            cwd=self.project, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(path.read_text())["skip_reason"], "user_requested_no_capture")
        self.hook("UserPromptSubmit", prompt="Mention the token")
        for mention in ("grep -rn obsidian-capture-skip README.md",
                        "git commit -m 'Document false obsidian-capture-skip'"):
            output = self.hook(
                "PreToolUse", tool_name="Bash", tool_use_id="mention",
                tool_input={"command": mention},
            ).get("hookSpecificOutput", {})
            self.assertNotIn("SKIP_REQUEST_MALFORMED", output.get("additionalContext", ""))
        if self.initialize_git:
            self.assertIn("execute-commit", output["updatedInput"]["command"])

    def test_stop_is_bounded_and_orphan_hook_cannot_create_turn(self):
        self.assertEqual(self.configure().returncode, 0)
        orphan = self.hook(
            "PreToolUse",
            tool_name="Bash",
            tool_use_id="orphan",
            tool_input={"command": "git commit -m fixture"},
        )
        self.assert_bash_advisory(orphan)
        self.assertIn("PROMPT_EVENT_REQUIRED", json.dumps(orphan))
        self.assertFalse(self.state_paths())
        self.hook("UserPromptSubmit", prompt="Work")
        first = self.hook("Stop", stop_hook_active=False)
        self.assertEqual(first["decision"], "block")
        self.assertNotIn("decision", self.hook("Stop", stop_hook_active=True))
        self.assertNotIn("decision", self.hook("Stop", stop_hook_active=False))

    def test_generic_hook_errors_are_advisory_except_protected_mcp_writes(self):
        self.assertEqual(self.configure().returncode, 0)
        self.hook("UserPromptSubmit", prompt="Original work")
        path = self.state_paths()[0]
        before = path.read_bytes()
        prompt = self.hook("UserPromptSubmit", session_id="", prompt="New work")
        self.assertNotIn("decision", prompt)
        self.assertIn("EVENT_ID_INVALID", json.dumps(prompt))
        for active in (False, True):
            output = self.hook("Stop", session_id="", stop_hook_active=active)
            self.assertNotIn("decision", output)
            self.assertIn("EVENT_ID_INVALID", json.dumps(output))
        shell = self.hook(
            "PreToolUse", session_id="", tool_name="Bash", tool_input={"command": "pwd"}
        )
        self.assertNotIn("permissionDecision", shell.get("hookSpecificOutput", {}))
        for prefix in ("mcp__obsidian-write__", "mcp__obsidian_write__"):
            for tool in ("obsidian_keeper_save", "obsidian_daily_append"):
                output = self.hook(
                    "PreToolUse", session_id="", tool_name=prefix + tool, tool_input={}
                )
                self.assertEqual(
                    output["hookSpecificOutput"]["permissionDecision"], "deny"
                )
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(self.hook("Stop", stop_hook_active=False)["decision"], "block")
        self.assertNotIn("decision", self.hook("Stop", stop_hook_active=False))

    def test_commit_executor_and_failure_receipts_use_shared_canonical_plan(self):
        path = self.start()
        _path, _state, commit = self.pending_commit()
        prepared = self.prepare(path, commit)
        self.assertEqual(prepared.returncode, 0, prepared.stderr)
        args = json.loads(prepared.stdout)["arguments"]
        self.assertEqual(
            args["skip_if_hash"], self.git("rev-parse", "HEAD").stdout.strip()
        )
        self.assertTrue(args["target_path"].startswith("Projects/Development/"))
        event = dict(
            tool_name="mcp__obsidian-write__obsidian_daily_append",
            tool_use_id="append",
            tool_input=args,
        )
        self.hook("PreToolUse", **event)
        self.hook("PostToolUseFailure", **event, error="connection lost")
        pending = json.loads(path.read_text())["commits"][commit]
        self.assertTrue(pending["recovery"])
        self.assertEqual(pending["status"], "pending")
        retry = self.cli(
            "retry",
            "--home",
            str(self.home),
            "--session",
            path.stem,
            "--commit",
            commit,
            "--payload-sha256",
            pending["payload_digest"],
            "--verification",
            "authoritative-path-inspected",
        )
        self.assertEqual(json.loads(retry.stdout)["arguments"], args)

    def test_drain_checks_all_sessions_and_rejects_corruption_or_missing_owner(self):
        path = self.start()
        self.save(path)
        self.assertTrue(json.loads(self.drain().stdout)["quiescent"])
        self.hook("UserPromptSubmit", session_id="second", prompt="Other work")
        result = json.loads(self.drain().stdout)
        self.assertFalse(result["quiescent"])
        self.assertEqual(result["session_count"], 2)
        self.assertNotIn("Private session context", json.dumps(result))
        second = next(p for p in self.state_paths() if p != path)
        second.write_text("{}")
        self.assertEqual(self.drain().returncode, 64)
        second.unlink()
        gate = self.home / "capture-state/active.json"
        gate.write_text(
            json.dumps(
                dict(
                    schemaVersion=1, session="0" * 64, reason="commit_capture", since=1
                )
            )
        )
        gate.chmod(0o600)
        self.assertEqual(self.drain().returncode, 64)
        gate.write_text("invalid")
        self.assertEqual(self.drain().returncode, 64)

    def test_manual_writes_do_not_acknowledge_or_block_automatic_capture(self):
        path = self.start()
        before = path.read_bytes()
        for tool, args in (
            (
                "obsidian_keeper_save",
                dict(
                    title="Manual",
                    folder_hint="Notes",
                    body="Manual content",
                    resolved=True,
                    idempotency_key="manual-note",
                ),
            ),
            (
                "obsidian_daily_append",
                dict(
                    content="Manual daily entry",
                    date="2026-01-01",
                    idempotency_key="manual-daily",
                ),
            ),
        ):
            event = dict(
                tool_name="mcp__obsidian-write__" + tool,
                tool_use_id=tool,
                tool_input=args,
            )
            self.assertEqual(self.hook("PreToolUse", **event), {})
            self.assertEqual(
                self.hook(
                    "PostToolUse",
                    **event,
                    tool_response={"structuredContent": {"status": "committed"}},
                ),
                {},
            )
            self.assertEqual(path.read_bytes(), before)
        self.assertFalse(json.loads(self.drain().stdout)["quiescent"])

    def test_drain_rejects_busy_gate_and_state_without_deadlock(self):
        path = self.start()
        self.save(path)
        self.drain()
        for lock in (
            self.home / "capture-state/active.lock",
            path.with_suffix(".lock"),
        ):
            holder = subprocess.Popen(
                [
                    "python3",
                    "-c",
                    "import fcntl,sys; f=open(sys.argv[1],'r+'); fcntl.flock(f,fcntl.LOCK_EX); print('held',flush=True); sys.stdin.read(1)",
                    str(lock),
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                text=True,
            )
            try:
                self.assertEqual(holder.stdout.readline().strip(), "held")
                busy = self.drain()
                self.assertEqual(busy.returncode, 64, busy.stdout)
            finally:
                holder.communicate("x", timeout=10)
            self.assertTrue(json.loads(self.drain().stdout)["quiescent"])

    def test_drain_detects_snapshot_and_recovery_even_in_another_settled_session(self):
        path = self.start()
        self.save(path)
        before = path.read_bytes()
        state = json.loads(before)
        state["session_outcome"]["recovery"]["required"] = True
        path.write_text(json.dumps(state))
        self.assertEqual(self.drain().returncode, 64)
        state = json.loads(before)
        for flag in ("session_recovery", "session_in_flight"):
            state[flag] = True
            path.write_text(json.dumps(state))
            self.assertFalse(json.loads(self.drain().stdout)["quiescent"])
            state.pop(flag)
        path.write_bytes(before)
        event = dict(
            tool_name="Bash",
            tool_use_id="snapshot",
            tool_input={"command": "git commit -m fixture"},
        )
        self.hook("PreToolUse", **event)
        self.assertFalse(json.loads(self.drain().stdout)["quiescent"])

    def test_orphan_receipt_wrong_alias_and_unknown_prompt_cannot_promote_capture(self):
        path = self.start()
        args = self.session_arguments(path)
        event = dict(
            tool_name="mcp__obsidian-write__obsidian_keeper_save",
            tool_use_id="unpaired",
            tool_input=args,
        )
        self.hook(
            "PostToolUse",
            **event,
            tool_response={"structuredContent": {"status": "committed"}},
        )
        self.assertEqual(json.loads(path.read_text())["disposition"], "pending")
        wrong = self.hook(
            "PreToolUse",
            **dict(event, tool_name="mcp__obsidian_write__obsidian_keeper_save"),
        )
        self.assertEqual(wrong["hookSpecificOutput"]["permissionDecision"], "deny")
        self.transcript.write_text(
            self.transcript.read_text() + '{"type":"user","uuid":"new"}\n'
        )
        denied = self.hook("UserPromptSubmit", prompt="Another prompt")
        self.assertNotIn("decision", denied)
        self.assertIn("PREVIOUS_CAPTURE_UNRESOLVED", json.dumps(denied))
        self.assertEqual(
            json.loads(path.read_text())["session_save"]["idempotency_key"],
            args["idempotency_key"],
        )

    def test_first_prompt_without_transcript_and_resume_identity_change(self):
        self.transcript.unlink()
        path = self.start()
        self.transcript.write_text('{"type":"user","uuid":"first"}\n')
        self.hook("SessionStart", source="resume")
        before = path.read_bytes()
        other = self.directory / "other.jsonl"
        other.write_text("{}\n")
        output = self.hook("SessionStart", source="resume", transcript_path=str(other))
        self.assertIn("TRANSCRIPT_IDENTITY_CHANGED", json.dumps(output))
        self.assertEqual(path.read_bytes(), before)

    def test_host_commit_failure_preserves_executor_and_never_claims_capture(self):
        path = self.start()
        event = dict(
            tool_name="Bash",
            tool_use_id="commit-failure",
            tool_input={"command": "git commit -m fixture"},
        )
        rewritten = self.hook("PreToolUse", **event)
        (self.project / "file.txt").write_text("fixture\n")
        self.git("add", "file.txt")
        executed = self.execute_rewritten(rewritten)
        self.assertEqual(executed.returncode, 0, executed.stderr)
        self.hook(
            "PostToolUseFailure", **event, error="host interrupted", is_interrupt=True
        )
        state = json.loads(path.read_text())
        self.assertTrue(state["snapshots"])
        self.assertFalse(state["commits"])
        self.assertFalse(json.loads(self.drain().stdout)["quiescent"])

    def test_installed_release_verification_is_required_on_every_profile_load(self):
        prefix = self.directory / "managed-client"
        installed = subprocess.run(
            [
                str(self.bundle / "bin/obsidian-mcp-client-install"),
                "--prefix",
                str(prefix),
                "--bundle",
                str(self.bundle),
                "--release-sha256",
                self.digest,
            ],
            env=self.environment,
            capture_output=True,
            text=True,
        )
        self.assertEqual(installed.returncode, 0, installed.stderr)
        self.bundle = prefix / "current"
        self.start()
        self.assertEqual(
            self.cli("profile-status", "--home", str(self.home)).returncode, 0
        )
        installed_readme = self.bundle / "README.md"
        installed_readme.chmod(0o600)
        installed_readme.write_text("tampered")
        self.assertEqual(
            self.cli("profile-status", "--home", str(self.home)).returncode, 64
        )
        self.assertEqual(self.drain().returncode, 64)

    def test_daily_folder_validation_and_external_lifecycle(self):
        self.assertEqual(self.configure(daily="../Journal").returncode, 64)
        self.assertFalse(self.home.exists())
        self.assertEqual(self.configure(daily="Daily").returncode, 0)
        disabled = self.cli("disable", "--home", str(self.home))
        self.assertEqual(disabled.returncode, 64)
        self.assertEqual(self.cli("run", "--home", str(self.home)).returncode, 64)
        self.assertEqual(
            self.cli("profile-status", "--home", str(self.home)).returncode, 0
        )

    @unittest.skipUnless(
        os.environ.get("OBSIDIAN_MCP_TEST_PLUGIN_ROOT"),
        "optional public plugin checkout not supplied",
    )
    def test_plugin_handoff_delegates_and_observes_session_receipt(self):
        plugin = Path(os.environ["OBSIDIAN_MCP_TEST_PLUGIN_ROOT"]).resolve(strict=True)
        owner = plugin / "scripts/lib/capture-owner.py"
        dispatcher = plugin / "scripts/capture-hook.sh"
        self.assertTrue(owner.is_file())
        self.assertTrue(dispatcher.is_file())
        fixture_home = self.directory / "home"
        fixture_home.mkdir()
        self.environment.update(
            HOME=str(fixture_home),
            XDG_STATE_HOME=str(self.directory / "state"),
            XDG_CONFIG_HOME=str(self.directory / "config"),
            XDG_CACHE_HOME=str(self.directory / "cache"),
        )
        prefix = self.directory / "installed-client"
        installed = subprocess.run(
            [
                str(self.bundle / "bin/obsidian-mcp-client-install"),
                "--prefix",
                str(prefix),
                "--bundle",
                str(self.bundle),
                "--release-sha256",
                self.digest,
            ],
            env=self.environment,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(installed.returncode, 0, installed.stderr)
        self.bundle = prefix / "current"
        attached = self.configure()
        self.assertEqual(attached.returncode, 0, attached.stderr)

        def handoff(target):
            return subprocess.run(
                [
                    "python3",
                    str(owner),
                    "handoff",
                    "--owner",
                    target,
                    "--profile",
                    str(self.home),
                    "--project",
                    str(self.project),
                    "--verification",
                    "legacy-writers-stopped-and-history-inspected",
                ],
                env=self.environment,
                capture_output=True,
                text=True,
                timeout=30,
            )

        def dispatch(name, **extra):
            result = subprocess.run(
                ["bash", str(dispatcher), name],
                input=json.dumps(self.event(name, **extra)),
                env=self.environment,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)

        switched = handoff("mcp")
        self.assertEqual(switched.returncode, 0, switched.stderr)
        self.assertEqual(json.loads(switched.stdout)["owner"], "mcp")
        guidance = dispatch(
            "UserPromptSubmit", prompt="Capture a paired integration fixture"
        )
        self.assertIn("mcp__obsidian-write__obsidian_keeper_save", json.dumps(guidance))
        path = next(iter(self.state_paths()))
        self.assertFalse(json.loads(self.drain().stdout)["quiescent"])
        args = self.session_arguments(path)
        plan = json.loads(path.read_text())["session_save"]
        event = dict(
            tool_name="mcp__obsidian-write__obsidian_keeper_save",
            tool_use_id="paired-save",
            tool_input=args,
        )
        self.assertEqual(dispatch("PreToolUse", **event), {})
        receipt = dict(
            status="committed",
            request_id="paired-fixture",
            idempotency_key=args["idempotency_key"],
            path=plan["path"],
            affected_paths=[plan["path"], plan["index"], plan["daily"]],
            warnings=[],
            recovery={"required": False, "action": ""},
            error_code=None,
            retryable=False,
        )
        self.assertEqual(
            dispatch(
                "PostToolUse", **event, tool_response={"structuredContent": receipt}
            ),
            {},
        )
        self.assertEqual(json.loads(path.read_text())["disposition"], "saved")
        commit_call = dict(
            tool_name="Bash",
            tool_use_id="paired-commit",
            tool_input={"command": "git commit -m fixture"},
        )
        rewritten = dispatch("PreToolUse", **commit_call)
        (self.project / "file.txt").write_text("paired change\n")
        self.git("add", "file.txt")
        executed = self.execute_rewritten(rewritten)
        self.assertEqual(executed.returncode, 0, executed.stderr)
        guidance = dispatch("PostToolUse", **commit_call, tool_response=executed.stdout)
        commit_args = self.commit_arguments(
            path,
            ["Paired fixture commit", "Verified dispatcher", "Kept immutable request"],
            output=guidance,
        )
        commit_write = self.commit_event(commit_args, "paired-commit-write")
        self.assertEqual(dispatch("PreToolUse", **commit_write), {})
        (pending,) = json.loads(path.read_text())["commits"].values()
        self.assertEqual(pending["native_arguments"], commit_args)
        dispatch(
            "PostToolUse",
            **commit_write,
            tool_response=self.commit_receipt(commit_args),
        )
        (pending,) = json.loads(path.read_text())["commits"].values()
        self.assertEqual(pending["status"], "committed")
        self.assertEqual(dispatch("Stop", stop_hook_active=False), {})
        self.assertTrue(json.loads(self.drain().stdout)["quiescent"])
        descriptor = self.home / "capture-profile.json"
        original = descriptor.read_bytes()
        damaged = json.loads(original)
        damaged["releaseSha256"] = "0" * 64
        descriptor.write_text(json.dumps(damaged))
        try:
            denied = dispatch(
                "PreToolUse",
                tool_name="Bash",
                tool_use_id="bad-release",
                tool_input={"command": "git status"},
            )
            self.assertNotIn("permissionDecision", denied.get("hookSpecificOutput", {}))
            denied = dispatch(
                "PreToolUse",
                tool_name="mcp__obsidian-write__obsidian_keeper_save",
                tool_use_id="bad-release-write",
                tool_input=args,
            )
            self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")
            self.assertNotIn("decision", dispatch("Stop", stop_hook_active=False))
            self.assertNotIn("decision", dispatch("Stop", stop_hook_active=True))
        finally:
            descriptor.write_bytes(original)
        rolled_back = handoff("disabled")
        self.assertEqual(rolled_back.returncode, 0, rolled_back.stderr)
        self.assertEqual(json.loads(rolled_back.stdout)["owner"], "disabled")
        self.assertEqual(
            self.cli("profile-status", "--home", str(self.home)).returncode, 0
        )

    def test_default_daily_folder_and_empty_profile_drain(self):
        attached = self.cli(
            "attach",
            "--host",
            "claude-plugin",
            "--home",
            str(self.home),
            "--project",
            str(self.project),
            "--folder",
            "Notes",
            "--release-sha256",
            self.digest,
        )
        self.assertEqual(attached.returncode, 0, attached.stderr)
        self.assertTrue(json.loads(self.drain().stdout)["quiescent"])
        self.hook("UserPromptSubmit", prompt="Work")
        path = next(iter(self.state_paths()))
        self.assertTrue(
            json.loads(path.read_text())["session_save"]["daily"].startswith("Daily/")
        )

    def test_unexpected_plugin_hook_error_reports_its_class_and_stop_failure_is_silent(
        self,
    ):
        self.start()
        program = """
import json, sys, types
from pathlib import Path
script, profile, events = sys.argv[1:]
module = types.ModuleType("error_fixture")
module.__file__ = script
exec(compile(Path(script).read_text(), script, "exec"), module.__dict__)
def broken(*args, **kwargs):
    raise KeyError("PRIVATE-KEY-DETAIL")
module.engine_hook = broken
home, descriptor = module.load_profile(profile)
print(json.dumps([module.hook(home, descriptor, e) for e in json.loads(events)]))
"""
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                program,
                str(self.bundle / "bin/obsidian-mcp-native"),
                str(self.home),
                json.dumps(
                    [
                        self.event("UserPromptSubmit", prompt="more"),
                        self.event("StopFailure", error="rate_limit"),
                    ]
                ),
            ],
            env=self.environment,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        prompt, failure = json.loads(result.stdout)
        self.assertIn(
            "HOOK_STATE_OR_EVENT_INVALID (KeyError)",
            prompt["hookSpecificOutput"]["additionalContext"],
        )
        self.assertEqual(failure, {})
        self.assertIn("HOOK_STATE_OR_EVENT_INVALID (KeyError)", result.stderr)
        self.assertNotIn("PRIVATE-KEY-DETAIL", result.stdout + result.stderr)

    def test_plugin_hook_contains_all_exceptions_but_not_base_exceptions(self):
        self.start()
        self.assert_hook_exception_boundaries(
            "engine_hook", "HOOK_STATE_OR_EVENT_INVALID"
        )

    def test_stop_failure_and_continuation_never_invent_a_prompt_occurrence(self):
        path = self.start()
        before = path.read_bytes()
        failure = self.hook(
            "StopFailure", error="rate_limit", error_details="PRIVATE-DETAILS"
        )
        self.assertEqual(failure, {})
        self.assertEqual(path.read_bytes(), before)
        self.assertNotIn("PRIVATE-DETAILS", json.dumps(failure))
        stopped = self.hook("Stop", stop_hook_active=False)
        turn = json.loads(path.read_text())["turn"]
        self.transcript.write_text(
            self.transcript.read_text() + '{"type":"system","uuid":"continuation"}\n'
        )
        self.hook("UserPromptSubmit", prompt=stopped["reason"])
        self.assertEqual(json.loads(path.read_text())["turn"], turn)
        self.assertNotIn("decision", self.hook("Stop", stop_hook_active=False))

    def test_takeover_does_not_make_uncaptured_commit_losslessly_drained(self):
        path = self.start()
        self.pending_commit()
        self.save(path)
        self.hook("UserPromptSubmit", session_id="other", prompt="Other")
        other = next(p for p in self.state_paths() if p != path)
        taken = self.cli(
            "takeover",
            "--home",
            str(self.home),
            "--session",
            other.stem,
            "--verification",
            "command-stopped-and-history-inspected",
        )
        self.assertEqual(taken.returncode, 0, taken.stderr)
        self.assertEqual(json.loads(taken.stdout)["status"], "recovered")
        skipped = self.cli(
            "skip",
            "--home",
            str(self.home),
            "--session",
            other.stem,
            "--turn",
            json.loads(other.read_text())["turn"],
            "--reason",
            "no_meaningful_work",
        )
        self.assertEqual(skipped.returncode, 0, skipped.stderr)
        result = json.loads(self.drain().stdout)
        self.assertIsNone(result["active_request"])
        self.assertFalse(result["quiescent"])
        self.transcript.write_text(
            self.transcript.read_text() + '{"type":"user","uuid":"later"}\n'
        )
        output = self.hook("UserPromptSubmit", prompt="Later")
        self.assertNotIn("decision", output)
        self.assertIn("PREVIOUS_CAPTURE_UNRESOLVED", json.dumps(output))

    def test_failure_before_executor_start_preserves_snapshot(self):
        path = self.start()
        event = dict(
            tool_name="Bash",
            tool_use_id="failed-launch",
            tool_input={"command": "git commit -m fixture"},
        )
        self.hook("PreToolUse", **event)
        self.hook("PostToolUseFailure", **event, error="could not launch executor")
        self.assertTrue(json.loads(path.read_text())["snapshots"])
        self.assertFalse(json.loads(self.drain().stdout)["quiescent"])

    def test_rewritten_command_preserves_profile_path_and_permission_flow(self):
        self.home = self.directory / "mcp__obsidian_write__obsidian_keeper_save"
        self.start()
        self.pending_commit()

    def test_invalid_profile_and_noncanonical_daily_receipt_fail_closed(self):
        path = self.start()
        args = self.session_arguments(path)
        plan = json.loads(path.read_text())["session_save"]
        event = dict(
            tool_name="mcp__obsidian-write__obsidian_keeper_save",
            tool_use_id="bad-daily",
            tool_input=args,
        )
        self.hook("PreToolUse", **event)
        receipt = dict(
            status="committed",
            request_id="fixture",
            idempotency_key=args["idempotency_key"],
            path=plan["path"],
            affected_paths=[
                plan["path"],
                plan["index"],
                "Daily/" + plan["date"] + ".md",
            ],
            warnings=[],
            recovery={"required": False, "action": ""},
            error_code=None,
            retryable=False,
        )
        self.hook(
            "PostToolUse",
            **event,
            tool_response=json.dumps({"structuredContent": receipt}),
        )
        state = json.loads(path.read_text())
        self.assertEqual(state["disposition"], "pending")
        self.assertTrue(state["session_recovery"])
        (self.home / "capture-profile.json").write_text("[]")
        invalid = self.cli("profile-status", "--home", str(self.home))
        self.assertEqual(invalid.returncode, 64)
        self.assertNotIn("Traceback", invalid.stderr)

    def test_briefly_held_session_lock_waits_instead_of_denying_capture_tool(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        (lock,) = (
            path
            for path in (self.home / "capture-state").glob("*.lock")
            if path.name != "active.lock"
        )
        with self.briefly_held(lock):
            result = self.hook(
                "PreToolUse",
                tool_name="mcp__obsidian-write__obsidian_keeper_save",
                tool_use_id="contended-save",
                tool_input={},
            )
        self.assertNotIn("HOOK_STATE_OR_EVENT_INVALID", json.dumps(result))
        self.assertNotIn("permissionDecision", result.get("hookSpecificOutput", {}))

    def test_briefly_held_session_lock_waits_on_post_tool_use_and_stop(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        (lock,) = (
            path
            for path in (self.home / "capture-state").glob("*.lock")
            if path.name != "active.lock"
        )
        for name, extra in (
            (
                "PostToolUse",
                dict(
                    tool_name="Bash",
                    tool_use_id="contended-post",
                    tool_input={"command": "pwd"},
                    tool_response="",
                ),
            ),
            ("Stop", {}),
        ):
            with self.subTest(event=name), self.briefly_held(lock):
                result = self.hook(name, **extra)
                self.assertNotIn("HOOK_STATE_OR_EVENT_INVALID", json.dumps(result))

    def test_held_gate_lock_times_out_with_budget_on_commit(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        (self.project / "file.txt").write_text("content\n")
        self.git("add", "file.txt")
        native = self.load_native()
        start = time.monotonic()
        with self.lock_wait_override("0.05"), native.gate_lock(self.home):
            denied = self.hook(
                "PreToolUse",
                tool_name="Bash",
                tool_use_id="commit-call",
                tool_input={"command": "git commit -m test"},
                timeout=10,
            )
            self.assertIn("BlockingIOError", json.dumps(denied))
        self.assertLess(time.monotonic() - start, 5.0)

    def test_busy_gate_after_wrapped_commit_still_persists_pending_capture(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        args = dict(
            tool_name="Bash",
            tool_use_id="commit-call",
            tool_input={"command": "git commit -m fixture"},
        )
        rewritten = self.hook("PreToolUse", **args)
        (self.project / "file.txt").write_text("fixture\n")
        self.git("add", "file.txt")
        executed = self.execute_rewritten(rewritten)
        self.assertEqual(executed.returncode, 0, executed.stderr)
        native = self.load_native()
        with self.lock_wait_override("0.05"), native.gate_lock(self.home):
            result = self.hook("PostToolUse", **args, tool_response=executed.stdout)
        self.assertNotIn("HOOK_STATE_OR_EVENT_INVALID", json.dumps(result))
        self.assertIn("CAPTURE_GATE_BUSY", json.dumps(result))
        (path,) = self.state_paths()
        state = json.loads(path.read_text())
        self.assertEqual(
            [commit["status"] for commit in state["commits"].values()], ["pending"]
        )
        self.assertEqual(state["snapshots"], {})

    def test_invalid_hook_lock_wait_override_is_reported_not_crashed(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        for value in ("abc", "nan", "inf", "-1"):
            with self.subTest(value=value), self.lock_wait_override(value):
                result = self.hook(
                    "PreToolUse",
                    tool_name="mcp__obsidian-write__obsidian_keeper_save",
                    tool_use_id="invalid-wait",
                    tool_input={},
                )
                specific = result["hookSpecificOutput"]
                self.assertEqual(specific["permissionDecision"], "deny")
                self.assertIn("CONFIG_INVALID", specific["permissionDecisionReason"])

    def test_lock_after_expired_budget_gets_one_nonblocking_try(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        native = self.load_native()
        with native.gate_lock(self.home), native.lock_budget(0.05):
            time.sleep(0.1)
            start = time.monotonic()
            with self.assertRaises(BlockingIOError):
                with native.gate_lock(self.home):
                    pass
            self.assertLess(time.monotonic() - start, 0.05)

    def test_hook_lock_wait_override_shortens_state_lock_wait(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        (lock,) = (
            path
            for path in (self.home / "capture-state").glob("*.lock")
            if path.name != "active.lock"
        )
        native = self.load_native()
        start = time.monotonic()
        with self.lock_wait_override("0.05"), native.state_lock(self.home, lock.stem):
            result = self.hook(
                "PreToolUse",
                tool_name="mcp__obsidian-write__obsidian_keeper_save",
                tool_use_id="busy-save",
                tool_input={},
            )
            self.assertIn("BlockingIOError", json.dumps(result))
        elapsed = time.monotonic() - start
        self.assertLess(elapsed, 1.0)

    def remote_control_transcripts(self):
        main = self.directory / "session-1.jsonl"
        remote = self.directory / "session-1" / "remote-control" / main.name
        remote.parent.mkdir(parents=True)
        return main, remote

    def resume_transcript(self, transcript):
        self.transcript.rename(transcript)
        self.transcript = transcript
        output = self.hook("SessionStart", source="resume")
        self.assertIn(
            "persisted capture state retained",
            output["hookSpecificOutput"]["additionalContext"],
        )

    def test_remote_control_forward_rebind(self):
        main, remote = self.remote_control_transcripts()
        self.transcript.rename(main)
        self.transcript = main
        path = self.start()
        before = json.loads(path.read_bytes())

        self.resume_transcript(remote)
        after = json.loads(path.read_bytes())
        self.assertEqual(after["session_save"], before["session_save"])
        self.assertNotEqual(after["claude_transcript"], before["claude_transcript"])
        (entry,) = after["transcript_rebinds"]
        self.assertEqual(entry["source"], "remote-control-auto")
        self.assertEqual(entry["from_digest"], before["claude_transcript"])
        self.assertEqual(entry["to_digest"], after["claude_transcript"])
        timestamp = datetime.datetime.fromisoformat(entry["timestamp"])
        self.assertEqual(timestamp.utcoffset(), datetime.timedelta(0))

        inode = path.stat().st_ino
        self.hook("SessionStart", source="resume")
        self.assertEqual(path.stat().st_ino, inode)
        self.save(path, bare=True)
        self.assertEqual(json.loads(path.read_bytes())["disposition"], "saved")
        self.assertEqual(self.hook("Stop", stop_hook_active=False), {})

    def test_remote_control_reverse_rebind(self):
        main, remote = self.remote_control_transcripts()
        self.transcript.rename(remote)
        self.transcript = remote
        path = self.start()
        before = json.loads(path.read_bytes())

        self.resume_transcript(main)
        after = json.loads(path.read_bytes())
        self.assertNotEqual(after["claude_transcript"], before["claude_transcript"])
        (entry,) = after["transcript_rebinds"]
        self.assertEqual(entry["from_digest"], before["claude_transcript"])
        self.assertEqual(entry["to_digest"], after["claude_transcript"])

    def test_remote_control_rebind_requires_the_hook_session_stem(self):
        self.transcript = self.transcript.rename(self.directory / "other-session.jsonl")
        path = self.start()
        before = path.read_bytes()
        remote = self.directory / "other-session" / "remote-control" / self.transcript.name
        remote.parent.mkdir(parents=True)
        self.transcript.rename(remote)

        output = self.hook("SessionStart", source="resume", transcript_path=str(remote))
        self.assertIn("TRANSCRIPT_IDENTITY_CHANGED", json.dumps(output))
        self.assertEqual(path.read_bytes(), before)

    def test_remote_control_rebind_audit_cap(self):
        main, remote = self.remote_control_transcripts()
        self.transcript.rename(main)
        self.transcript = main
        path = self.start()
        expected = []
        for target in (remote, main) * 9:
            previous = json.loads(path.read_bytes())["claude_transcript"]
            self.resume_transcript(target)
            current = json.loads(path.read_bytes())["claude_transcript"]
            self.assertNotEqual(current, previous)
            expected.append((previous, current))

        entries = json.loads(path.read_bytes())["transcript_rebinds"]
        self.assertEqual(
            [(entry["from_digest"], entry["to_digest"]) for entry in entries],
            expected[-16:],
        )

    def test_rebind_transcript_cli_success(self):
        path = self.start()
        before = json.loads(path.read_bytes())
        new_transcript = self.transcript.rename(self.directory / "new-transcript.jsonl")
        advisory = self.hook(
            "SessionStart", source="resume", transcript_path=str(new_transcript)
        )
        guidance = advisory["hookSpecificOutput"]["additionalContext"]
        self.assertIn("TRANSCRIPT_IDENTITY_CHANGED", guidance)
        self.assertIn("rebind-transcript", guidance)
        self.assertIn("--session " + path.stem, guidance)

        result = self.cli(
            "rebind-transcript",
            "--home", str(self.home),
            "--session", path.stem,
            "--path", str(new_transcript),
            "--verification", "transcript-move-inspected",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        after = json.loads(path.read_bytes())
        self.assertEqual(
            json.loads(result.stdout),
            dict(
                status="rebound",
                previous_digest=before["claude_transcript"],
                new_digest=after["claude_transcript"],
            ),
        )
        (entry,) = after["transcript_rebinds"]
        self.assertEqual(entry["source"], "cli-rebind")
        self.assertEqual(after["session_save"], before["session_save"])
        self.transcript = new_transcript
        self.save(path, bare=True)
        self.assertEqual(json.loads(path.read_bytes())["disposition"], "saved")

    def test_rebind_transcript_cli_missing_verification(self):
        """Test rebind-transcript CLI rejects missing verification."""
        path = self.start()
        self.hook("UserPromptSubmit", prompt="Initial work")

        new_transcript = self.directory / "new-transcript.jsonl"
        new_transcript.write_text('{"type":"user","uuid":"new"}\n')

        session_key = path.stem

        # Run without verification
        result = self.cli(
            "rebind-transcript",
            "--home", str(self.home),
            "--session", session_key,
            "--path", str(new_transcript),
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("REBIND_TRANSCRIPT_VERIFICATION_REQUIRED", result.stderr)

    def test_rebind_transcript_cli_wrong_verification(self):
        """Test rebind-transcript CLI rejects wrong verification type."""
        path = self.start()
        self.hook("UserPromptSubmit", prompt="Initial work")

        new_transcript = self.directory / "new-transcript.jsonl"
        new_transcript.write_text('{"type":"user","uuid":"new"}\n')

        session_key = path.stem

        # Run with wrong verification
        result = self.cli(
            "rebind-transcript",
            "--home", str(self.home),
            "--session", session_key,
            "--path", str(new_transcript),
            "--verification", "authoritative-path-inspected"
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("REBIND_TRANSCRIPT_VERIFICATION_REQUIRED", result.stderr)

    def test_rebind_transcript_cli_missing_session_state(self):
        """Test rebind-transcript CLI with non-existent session."""
        self.start()

        new_transcript = self.directory / "new-transcript.jsonl"
        new_transcript.write_text('{"type":"user","uuid":"new"}\n')

        # Use a valid hex key that doesn't exist
        nonexistent = hashlib.sha256(b"nonexistent-session").hexdigest()

        # Try to rebind non-existent session
        result = self.cli(
            "rebind-transcript",
            "--home", str(self.home),
            "--session", nonexistent,
            "--path", str(new_transcript),
            "--verification", "transcript-move-inspected"
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("SESSION_STATE_MISSING", result.stderr)

    def test_rebind_transcript_cli_invalid_path(self):
        path = self.start()
        before = path.read_bytes()
        for target, code in (
            ("relative/path.jsonl", "TRANSCRIPT_PATH_INVALID"),
            (self.directory / "missing.jsonl", "TRANSCRIPT_FILE_INVALID"),
            (self.directory, "TRANSCRIPT_FILE_INVALID"),
        ):
            with self.subTest(target=target):
                result = self.cli(
                    "rebind-transcript",
                    "--home", str(self.home),
                    "--session", path.stem,
                    "--path", str(target),
                    "--verification", "transcript-move-inspected",
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(code, result.stderr)
                self.assertEqual(path.read_bytes(), before)

    def test_rebind_transcript_cli_no_change(self):
        """Test rebind-transcript CLI rejects rebind to same transcript."""
        path = self.start()
        self.hook("UserPromptSubmit", prompt="Initial work")

        session_key = path.stem

        # Try to rebind to the same transcript
        result = self.cli(
            "rebind-transcript",
            "--home", str(self.home),
            "--session", session_key,
            "--path", str(self.transcript),
            "--verification", "transcript-move-inspected"
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("REBIND_TRANSCRIPT_NO_CHANGE", result.stderr)

class DirectoryCaptureTest(NativeCaptureFixture):
    initialize_git = False
    session_arguments = ClaudePluginCaptureTest.session_arguments
    save = ClaudePluginCaptureTest.save
    drain = ClaudePluginCaptureTest.drain
    test_generic_hook_errors_are_advisory_except_protected_mcp_writes = (
        ClaudePluginCaptureTest.test_generic_hook_errors_are_advisory_except_protected_mcp_writes
    )
    test_compact_skip_runs_through_the_claude_hook = (
        ClaudePluginCaptureTest.test_compact_skip_runs_through_the_claude_hook
    )

    def setUp(self):
        super().setUp()
        self.transcript = self.directory / "conversation.jsonl"
        self.transcript.write_text('{"type":"system","uuid":"start"}\n')
        self.cwd = self.project
        self.session = "directory-session"
        self.git_log = self.directory / "unexpected-git"

    def configure(self, **extra):
        extra.setdefault("mode", "directory")
        return ClaudePluginCaptureTest.configure(self, **extra)

    def event(self, name, **extra):
        extra.setdefault("cwd", str(self.cwd))
        extra.setdefault("session_id", self.session)
        return ClaudePluginCaptureTest.event(self, name, **extra)

    def forbid_git(self):
        directory = self.directory / "no-git"
        directory.mkdir()
        binary = directory / "git"
        binary.write_text(
            '#!/bin/sh\nprintf attempted > "$FORBIDDEN_GIT_LOG"\nexit 97\n'
        )
        binary.chmod(0o700)
        self.environment.update(
            PATH=str(directory) + os.pathsep + self.environment["PATH"],
            FORBIDDEN_GIT_LOG=str(self.git_log),
        )

    def profile_snapshot(self):
        return {
            str(path.relative_to(self.home)): (
                path.read_bytes() if path.is_file() else None
            )
            for path in self.home.rglob("*")
        }

    def test_directory_session_and_nested_git_are_session_only_without_git_calls(self):
        subdirectory = self.project / "notes"
        nested = self.project / "repository"
        subdirectory.mkdir()
        nested.mkdir()
        subprocess.run(
            ["git", "-C", str(nested), "init"],
            env=self.environment,
            check=True,
            capture_output=True,
        )
        original = {
            str(path.relative_to(self.project)): path.read_bytes()
            for path in self.project.rglob("*")
            if path.is_file()
        }
        self.forbid_git()
        attached = self.configure()
        self.assertEqual(attached.returncode, 0, attached.stderr)
        profile = json.loads((self.home / "capture-profile.json").read_text())
        self.assertEqual(profile["projectMode"], "directory")
        self.assertEqual(profile["project"], str(self.project))
        status = self.cli("profile-status", "--home", str(self.home))
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertEqual(json.loads(status.stdout)["projectMode"], "directory")
        for index, cwd in enumerate((self.project, subdirectory, nested)):
            with self.subTest(cwd=cwd):
                self.cwd, self.session = cwd, "directory-" + str(index)
                self.hook("SessionStart", source="startup")
                self.hook(
                    "UserPromptSubmit", prompt="Capture meaningful directory work"
                )
                path = (
                    self.home
                    / "capture-state"
                    / (self.session_key(self.session) + ".json")
                )
                self.assertTrue(path.is_file())
                self.assertEqual(
                    self.hook(
                        "PreToolUse",
                        tool_name="Bash",
                        tool_use_id="read-only",
                        tool_input={"command": "git status"},
                    ),
                    {},
                )
                self.hook(
                    "PostToolUseFailure",
                    tool_name="Bash",
                    tool_use_id="read-only",
                    tool_input={"command": "git status"},
                    error="not a checkout",
                )
                self.assertEqual(
                    self.hook("Stop", stop_hook_active=False)["decision"], "block"
                )
                self.save(path, bare=True)
                self.hook("SessionStart", source="resume")
                self.hook("StopFailure")
                self.assertEqual(self.hook("Stop", stop_hook_active=False), {})
                state = json.loads(path.read_text())
                self.assertEqual(state["disposition"], "saved")
                self.assertEqual(state["commits"], {})
                self.assertEqual(state["snapshots"], {})
                self.assertNotIn("metadata", state)
        self.assertTrue(json.loads(self.drain().stdout)["quiescent"])
        self.assertFalse(self.git_log.exists())
        self.assertFalse((self.project / ".git").exists())
        self.assertEqual(
            {
                str(path.relative_to(self.project)): path.read_bytes()
                for path in self.project.rglob("*")
                if path.is_file()
            },
            original,
        )

    def test_directory_cwd_rejects_sibling_prefix_and_symlink_escape_before_state(self):
        outside = self.directory / "project-sibling"
        outside.mkdir()
        escape = self.project / "escape"
        escape.symlink_to(outside, target_is_directory=True)
        loop = self.project / "loop"
        loop.symlink_to(loop, target_is_directory=True)
        self.forbid_git()
        self.assertEqual(self.configure().returncode, 0)
        before = self.profile_snapshot()
        for cwd in (outside, escape, loop, self.project / "missing", Path("relative")):
            with self.subTest(cwd=cwd):
                result = self.hook(
                    "UserPromptSubmit", cwd=str(cwd), prompt="Outside work"
                )
                self.assertNotIn("decision", result)
                self.assertIn("PROJECT_MISMATCH", json.dumps(result))
                self.assertEqual(self.profile_snapshot(), before)
        refusal = self.hook(
            "PreToolUse",
            cwd=str(loop),
            tool_name="Bash",
            tool_input={"command": "printf fixture"},
        )
        self.assertNotIn("permissionDecision", refusal.get("hookSpecificOutput", {}))
        self.assertIn("PROJECT_MISMATCH", json.dumps(refusal))
        self.assertEqual(self.profile_snapshot(), before)
        self.assertFalse(self.git_log.exists())

    def test_looped_project_and_profile_paths_refuse_without_traceback_or_state(self):
        loop = self.project / "loop"
        loop.symlink_to(loop, target_is_directory=True)
        self.forbid_git()
        project = self.project
        self.project = loop
        refused = self.configure()
        self.assertEqual(refused.returncode, 64, refused.stderr)
        self.assertNotIn("Traceback", refused.stderr)
        self.assertFalse(self.home.exists())
        self.project = project
        self.assertEqual(self.configure().returncode, 0)
        descriptor = self.home / "capture-profile.json"
        profile = json.loads(descriptor.read_text())
        descriptor.write_text(json.dumps(dict(profile, project=str(loop))))
        before = self.profile_snapshot()
        for operation in ("profile-status", "hook", "drain-status"):
            with self.subTest(operation=operation):
                result = self.cli(
                    operation,
                    "--home",
                    str(self.home),
                    payload=self.event("UserPromptSubmit", prompt="Must refuse"),
                )
                self.assertEqual(result.returncode, 64, result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertEqual(self.profile_snapshot(), before)
        result = self.cli("profile-status", "--home", str(loop / "profile"))
        self.assertEqual(result.returncode, 64, result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(self.profile_snapshot(), before)
        descriptor.write_text(json.dumps(profile))
        self.hook("SessionStart", source="startup")
        before = self.profile_snapshot()
        result = self.hook(
            "UserPromptSubmit",
            transcript_path=str(loop / "transcript.jsonl"),
            prompt="Must refuse looped transcript",
        )
        self.assertNotIn("decision", result)
        self.assertEqual(self.profile_snapshot(), before)
        self.assertEqual(self.state_paths(), [])
        self.assertFalse(self.git_log.exists())

    def test_directory_partial_session_requires_review_and_reuses_the_original_request(
        self,
    ):
        self.forbid_git()
        self.assertEqual(self.configure().returncode, 0)
        self.hook("UserPromptSubmit", prompt="Retain failed session work")
        path = next(iter(self.state_paths()))
        self.save(
            path,
            status="partial",
            receipt_changes={
                "recovery": {"required": True, "action": "inspect"},
                "error_code": "PARTIAL",
                "retryable": True,
            },
        )
        state = json.loads(path.read_text())
        self.assertEqual(state["disposition"], "pending")
        self.assertTrue(state["session_recovery"])
        self.assertFalse(json.loads(self.drain().stdout)["quiescent"])
        original = state["session_request"]
        changed = dict(original, body="Changed payload")
        refusal = self.hook(
            "PreToolUse",
            tool_name="mcp__obsidian-write__obsidian_keeper_save",
            tool_use_id="changed",
            tool_input=changed,
        )
        self.assertEqual(refusal["hookSpecificOutput"]["permissionDecision"], "deny")
        retry = self.cli(
            "retry",
            "--home",
            str(self.home),
            "--session",
            path.stem,
            "--payload-sha256",
            state["session_payload_digest"],
            "--verification",
            "authoritative-path-inspected",
        )
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertEqual(json.loads(retry.stdout), original)
        self.save(path, call="reviewed-retry")
        self.assertEqual(json.loads(path.read_text())["session_request"], original)
        self.assertTrue(json.loads(self.drain().stdout)["quiescent"])
        self.assertFalse(self.git_log.exists())

    def test_directory_shell_events_pass_unchanged_without_commit_capture_or_git(self):
        self.forbid_git()
        self.assertEqual(self.configure().returncode, 0)
        self.hook("UserPromptSubmit", prompt="Review directory shell activity")
        before = self.profile_snapshot()
        for name in ("PreToolUse", "PostToolUse", "PostToolUseFailure"):
            for command in (
                "git log --grep commit",
                "grep commit git",
                'printf "%s\\n" git commit',
                "git commit -m fixture",
                "rtk git -C nested commit -m fixture",
                "env git commit -m fixture",
                "command git commit -m fixture",
                'bash -lc "git commit -m fixture"',
                "git commit; printf done",
                "python3 -c 'print(\"git commit\")'",
                "printf 'unterminated",
            ):
                with self.subTest(event=name, command=command):
                    result = self.cli(
                        "hook",
                        "--home",
                        str(self.home),
                        payload=self.event(
                            name,
                            tool_name="Bash",
                            tool_use_id="shell-command",
                            tool_input={"command": command},
                            tool_response="ignored",
                        ),
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(json.loads(result.stdout), {})
                    self.assertEqual(self.profile_snapshot(), before)
        state = json.loads(next(iter(self.state_paths())).read_text())
        self.assertEqual(state["commits"], {})
        self.assertEqual(state["snapshots"], {})
        self.assertNotIn("metadata", state)
        self.assertFalse(self.git_log.exists())

    def test_directory_commit_capture_cli_and_mcp_refuse_before_state_or_git(
        self,
    ):
        self.forbid_git()
        self.assertEqual(self.configure().returncode, 0)
        before = self.profile_snapshot()
        for name in ("PreToolUse", "PostToolUse", "PostToolUseFailure"):
            for tool in (
                "mcp__obsidian-write__obsidian_daily_append",
                "mcp__obsidian_write__obsidian_daily_append",
            ):
                for arguments in (
                    dict(skip_if_hash="a" * 40),
                    dict(idempotency_key="commit-capture:forged"),
                ):
                    with self.subTest(event=name, tool=tool, arguments=arguments):
                        result = self.hook(
                            name,
                            tool_name=tool,
                            tool_use_id="commit-append",
                            tool_input=arguments,
                            tool_response="ignored",
                        )
                        self.assertIn("DIRECTORY_SESSION_ONLY", json.dumps(result))
                        if name == "PreToolUse":
                            self.assertEqual(
                                result["hookSpecificOutput"]["permissionDecision"],
                                "deny",
                            )
                        self.assertEqual(self.profile_snapshot(), before)
        for operation, options in (
            ("execute-commit", ["--snapshot", "a" * 64]),
            ("prepare", ["--commit", "b" * 64]),
            ("retry", ["--commit", "b" * 64]),
            ("resolve-snapshot", ["--snapshot", "a" * 64]),
            ("takeover", []),
        ):
            with self.subTest(operation=operation):
                result = self.cli(
                    operation,
                    "--home",
                    str(self.home),
                    "--session",
                    "c" * 64,
                    *options,
                    payload={"context": ["must not be processed"]},
                )
                self.assertEqual(result.returncode, 64, result.stderr)
                self.assertIn("DIRECTORY_SESSION_ONLY", result.stderr)
                self.assertEqual(self.profile_snapshot(), before)
        self.assertFalse(self.git_log.exists())

    def test_malformed_modes_fail_closed_at_attach_and_load_without_git(self):
        self.forbid_git()
        for mode in ("", "Directory", "unknown"):
            with self.subTest(mode=mode):
                result = self.configure(mode=mode)
                self.assertEqual(result.returncode, 64, result.stderr)
                self.assertFalse(self.home.exists())
        self.assertEqual(self.configure().returncode, 0)
        path = self.home / "capture-profile.json"
        original = json.loads(path.read_text())
        for mode in (None, False, 1, [], {}, "", "unknown"):
            with self.subTest(mode=mode):
                path.write_text(json.dumps(dict(original, projectMode=mode)))
                before = self.profile_snapshot()
                for operation in ("profile-status", "hook", "drain-status"):
                    result = self.cli(
                        operation,
                        "--home",
                        str(self.home),
                        payload=self.event("UserPromptSubmit", prompt="Invalid mode"),
                    )
                    self.assertEqual(result.returncode, 64, result.stderr)
                    self.assertIn("PROJECT_MODE_INVALID", result.stderr)
                    self.assertEqual(self.profile_snapshot(), before)
        self.assertFalse(self.git_log.exists())

    def test_directory_mode_is_explicit_and_codex_create_refuses_before_changes(self):
        self.forbid_git()
        created = self.cli(
            "create",
            "--home",
            str(self.home),
            "--project",
            str(self.project),
            "--folder",
            "Projects/Fixture",
            "--release-sha256",
            self.digest,
            "--project-mode",
            "directory",
        )
        self.assertEqual(created.returncode, 64, created.stderr)
        self.assertIn("PROJECT_MODE_HOST_UNSUPPORTED", created.stderr)
        self.assertFalse(self.home.exists())
        self.assertFalse(self.git_log.exists())
        default = ClaudePluginCaptureTest.configure(self)
        self.assertEqual(default.returncode, 64, default.stderr)
        self.assertFalse(self.home.exists())


class UserCaptureTest(NativeCaptureFixture):
    expected_rewrite_decision = None
    test_pending_capture_allows_next_commit_without_promoting_old_evidence = (
        NativeCaptureTest.test_pending_capture_allows_next_commit_without_promoting_old_evidence
    )
    test_capture_proof_failure_preserves_git_exit_and_never_executes_twice = (
        NativeCaptureTest.test_capture_proof_failure_preserves_git_exit_and_never_executes_twice
    )
    test_post_git_persistence_failure_preserves_exit_and_refuses_reexecution = (
        NativeCaptureTest.test_post_git_persistence_failure_preserves_exit_and_refuses_reexecution
    )
    test_compact_skip_runs_through_the_claude_hook = (
        ClaudePluginCaptureTest.test_compact_skip_runs_through_the_claude_hook
    )
    test_next_prompt_retries_own_idle_gate_release_after_busy_lock = (
        ClaudePluginCaptureTest.test_next_prompt_retries_own_idle_gate_release_after_busy_lock
    )
    test_busy_gate_lock_is_silent_without_an_own_gate = (
        ClaudePluginCaptureTest.test_busy_gate_lock_is_silent_without_an_own_gate
    )
    saved_session = ClaudePluginCaptureTest.saved_session
    event = ClaudePluginCaptureTest.event
    session_arguments = ClaudePluginCaptureTest.session_arguments
    save = ClaudePluginCaptureTest.save

    def test_paused_binding_retires_stale_watcher_snapshot_on_stop(self):
        # A paused binding refuses Stop before engine_hook runs, so
        # engine_hook's own retire cannot mask user_hook's.
        self.configure()
        self.git("commit", "--allow-empty", "-m", "base")
        self.hook("UserPromptSubmit", prompt="work")
        [path] = self.state_paths()
        self.save(path, bare=True)
        self.put_stale_watcher_snapshot(path)
        binding = self.home / "bindings" / (self.session_key("session-1") + ".json")
        record = json.loads(binding.read_text())
        record["paused"] = True
        binding.write_text(json.dumps(record))

        output = self.hook("Stop", stop_hook_active=False)

        self.assertNotIn("PREVIOUS_CAPTURE_UNRESOLVED", json.dumps(output))
        state = json.loads(path.read_text())
        self.assertEqual(state["snapshots"], {})
        self.assert_stale_watcher_miss_journaled(path)
        self.assertFalse(json.loads(binding.read_text())["paused"])

    def test_remote_control_rebind_audit_survives_paused_turn_rollover(self):
        self.transcript = self.transcript.rename(self.directory / "session-1.jsonl")
        self.configure()
        self.hook("UserPromptSubmit", prompt="Original work")
        (path,) = self.state_paths()
        self.save(path, bare=True)
        before = json.loads(path.read_bytes())
        output = self.hook(
            "UserPromptSubmit",
            prompt="Changed path",
            transcript_path=str(self.directory / "unexpected.jsonl"),
        )
        self.assertIn("TRANSCRIPT_IDENTITY_CHANGED", json.dumps(output))
        binding = self.home / "bindings" / (path.stem + ".json")
        self.assertTrue(json.loads(binding.read_bytes())["paused"])

        remote = self.directory / "session-1" / "remote-control" / self.transcript.name
        remote.parent.mkdir(parents=True)
        self.transcript = self.transcript.rename(remote)
        output = self.hook("UserPromptSubmit", prompt="Work after the move")
        self.assertNotIn("ENROLLMENT_PUBLICATION_INVALID", json.dumps(output))
        self.assertFalse(json.loads(binding.read_bytes())["paused"])
        after = json.loads(path.read_bytes())
        self.assertNotEqual(after["turn"], before["turn"])
        (entry,) = after["transcript_rebinds"]
        self.assertEqual(entry["from_digest"], before["claude_transcript"])
        self.assertEqual(entry["to_digest"], after["claude_transcript"])
        self.save(path, bare=True, call="new-turn-save")
        self.assertEqual(json.loads(path.read_bytes())["disposition"], "saved")

    def continuation_fixture(self, *, commits=False):
        self.configure()
        self.hook("UserPromptSubmit", prompt="Original meaningful work")
        if commits:
            path, _, _ = self.pending_commit()
            self.save(path)
        else:
            (path,) = self.state_paths()
        self.hook("Stop", stop_hook_active=False)
        frozen = path.read_bytes()
        self.assertTrue(json.loads(frozen)["continuation_requested"])
        self.pause_next_prompt()
        self.assertEqual(path.read_bytes(), frozen)
        event = self.event(
            "UserPromptSubmit",
            prompt="OBSIDIAN_MCP_CONTINUE:"
            + json.loads(frozen)["turn"]
            + "\nContinue original capture",
        )
        return path, frozen, event

    def test_unparseable_continuation_date_reports_stable_code_at_the_hook(self):
        path, frozen, event = self.continuation_fixture()
        state = json.loads(frozen)
        state["session_save"]["date"] = "2026-13-45"
        path.write_text(json.dumps(state))
        output = self.hook("UserPromptSubmit", prompt=event["prompt"])
        self.assertIn("CONTINUATION_PUBLICATION_INVALID", json.dumps(output))
        self.assertNotIn("USER_CAPTURE_UNAVAILABLE", json.dumps(output))

    def interrupted_continuation(self, event):
        program = """
import json, os, sys, types
from pathlib import Path
script, home, event = sys.argv[1:]
module = types.ModuleType("continuation_fixture")
module.__file__ = script
exec(compile(Path(script).read_text(), script, "exec"), module.__dict__)
replace = module.os.replace
def crash(source, target):
    target = Path(target)
    if target.parent.name == "bindings" and json.loads(Path(source).read_bytes())["paused"] is False:
        os._exit(73)
    return replace(source, target)
module.os.replace = crash
profile_home, descriptor = module.load_profile(home)
print(json.dumps(module.hook(profile_home, descriptor, json.loads(event))))
"""
        return subprocess.run(
            [
                sys.executable,
                "-c",
                program,
                str(self.bundle / "bin/obsidian-mcp-native"),
                str(self.home),
                json.dumps(event),
            ],
            env=self.environment,
            capture_output=True,
            text=True,
            timeout=20,
        )

    def test_continuation_first_save_completes_original_turn_normally_and_after_marker_crash(
        self,
    ):
        for interrupted in (False, True):
            with self.subTest(interrupted=interrupted):
                self.home = self.directory / (
                    "interrupted" if interrupted else "normal"
                )
                path, frozen, event = self.continuation_fixture()
                original = json.loads(frozen)
                self.assertNotIn("session_request", original)
                if interrupted:
                    result = self.interrupted_continuation(event)
                    self.assertEqual(result.returncode, 73, result.stderr)
                    self.assertEqual(path.read_bytes(), frozen)
                    (candidate,) = self.home.rglob(".capture-*")
                    self.assertRegex(
                        json.loads(candidate.read_bytes())["continuationCapture"],
                        r"^[0-9a-f]{64}$",
                    )
                    self.hook("SessionStart", source="resume")
                else:
                    continued = self.hook("UserPromptSubmit", prompt=event["prompt"])
                    self.assertIn("obsidian_keeper_save", json.dumps(continued))
                self.assertEqual(path.read_bytes(), frozen)
                self.assertEqual(list(self.home.rglob(".capture-*")), [])
                self.save(path)
                saved = json.loads(path.read_bytes())
                self.assertEqual(saved["disposition"], "saved")
                self.assertEqual(saved["turn"], original["turn"])
                self.assertEqual(saved["session_save"], original["session_save"])
                self.assertEqual(
                    saved["session_request"]["idempotency_key"],
                    original["session_save"]["idempotency_key"],
                )
                self.assertTrue(self.drain()["quiescent"])

    def test_continuation_crash_recovery_does_not_strand_unrelated_root(self):
        path, frozen, event = self.continuation_fixture()
        result = self.interrupted_continuation(event)
        self.assertEqual(result.returncode, 73, result.stderr)
        other = self.directory / "independent-root"
        other.mkdir()
        admitted = self.hook(
            "UserPromptSubmit",
            session_id="independent",
            cwd=str(other),
            prompt="Independent meaningful work",
        )
        self.assertIn("obsidian_keeper_save", json.dumps(admitted))
        self.assertEqual(path.read_bytes(), frozen)
        self.assertEqual(list(self.home.rglob(".capture-*")), [])
        self.save(path)
        self.assertEqual(json.loads(path.read_bytes())["disposition"], "saved")
        self.assertFalse(self.drain()["quiescent"])

    def test_continuation_marker_accepts_same_turn_commit_progress_with_saved_session(
        self,
    ):
        path, frozen, event = self.continuation_fixture(commits=True)
        self.assertEqual(json.loads(frozen)["disposition"], "saved")
        result = self.interrupted_continuation(event)
        self.assertEqual(result.returncode, 73, result.stderr)
        (candidate,) = self.home.rglob(".capture-*")
        held = self.directory / "held-continuation-marker"
        candidate.rename(held)
        commit = next(iter(json.loads(frozen)["commits"]))
        prepared = self.prepare(path, commit)
        self.assertEqual(prepared.returncode, 0, prepared.stderr)
        changed = path.read_bytes()
        self.assertNotEqual(changed, frozen)
        held.rename(candidate)
        self.hook("SessionStart", source="resume")
        self.assertEqual(path.read_bytes(), changed)
        arguments = json.loads(prepared.stdout)["arguments"]
        call = dict(
            tool_name="mcp__obsidian-write__obsidian_daily_append",
            tool_use_id="continued-commit",
            tool_input=arguments,
        )
        self.assertEqual(self.hook("PreToolUse", **call), {})
        self.hook(
            "PostToolUse",
            **call,
            tool_response={
                "structuredContent": ClaudePluginCaptureTest.commit_receipt(
                    self, arguments
                )
            },
        )
        saved = json.loads(path.read_bytes())
        self.assertEqual(saved["commits"][commit]["status"], "committed")
        self.assertEqual(
            saved["commits"][commit]["payload_digest"],
            json.loads(changed)["commits"][commit]["payload_digest"],
        )
        self.assertTrue(self.drain()["quiescent"])

    def test_continuation_unpause_accepts_completed_same_turn_progress(self):
        for recover in (False, True):
            with self.subTest(recover=recover):
                self.home = self.directory / ("recover" if recover else "normal")
                self.project = self.directory / (
                    "recover-git" if recover else "normal-git"
                )
                self.project.mkdir()
                self.git("init", "-b", "native-fixture")
                path, frozen, event = self.continuation_fixture(commits=True)
                result = self.interrupted_continuation(event)
                self.assertEqual(result.returncode, 73, result.stderr)
                (candidate,) = self.home.rglob(".capture-*")
                held = self.directory / "terminal-continuation-marker"
                candidate.rename(held)
                commit = next(iter(json.loads(frozen)["commits"]))
                prepared = self.prepare(path, commit)
                self.assertEqual(prepared.returncode, 0, prepared.stderr)
                arguments = json.loads(prepared.stdout)["arguments"]
                call = dict(
                    tool_name="mcp__obsidian-write__obsidian_daily_append",
                    tool_use_id="late-commit",
                    tool_input=arguments,
                )
                self.assertEqual(self.hook("PreToolUse", **call), {})
                self.hook(
                    "PostToolUse",
                    **call,
                    tool_response={
                        "structuredContent": ClaudePluginCaptureTest.commit_receipt(
                            self, arguments
                        )
                    },
                )
                completed = path.read_bytes()
                state = json.loads(completed)
                self.assertEqual(state["disposition"], "saved")
                self.assertEqual(state["commits"][commit]["status"], "committed")
                self.assertTrue(state["continuation_requested"])
                binding = self.home / "bindings" / (path.stem + ".json")
                self.assertTrue(json.loads(binding.read_bytes())["paused"])
                if recover:
                    held.rename(candidate)
                    output = self.hook("SessionStart", source="resume")
                else:
                    output = self.hook("UserPromptSubmit", prompt=event["prompt"])
                self.assertNotIn("CONTINUATION_PUBLICATION_INVALID", json.dumps(output))
                self.assertFalse(json.loads(binding.read_bytes())["paused"])
                self.assertEqual(path.read_bytes(), completed)
                self.assertEqual(list(self.home.rglob(".capture-*")), [])
                self.assertTrue(self.drain()["quiescent"])

    def test_stale_continuation_marker_cannot_authorize_another_turn(self):
        path, frozen, event = self.continuation_fixture()
        result = self.interrupted_continuation(event)
        self.assertEqual(result.returncode, 73, result.stderr)
        (candidate,) = self.home.rglob(".capture-*")
        held = self.directory / "old-turn-marker"
        candidate.rename(held)
        self.hook("UserPromptSubmit", prompt=event["prompt"])
        self.save(path)
        self.transcript.write_text(
            self.transcript.read_text() + '{"type":"user","uuid":"meaningful-B"}\n'
        )
        self.hook("UserPromptSubmit", prompt="Different meaningful turn B")
        self.hook("Stop", stop_hook_active=False)
        self.pause_next_prompt()
        before = path.read_bytes()
        self.assertNotEqual(json.loads(before)["turn"], json.loads(frozen)["turn"])
        held.rename(candidate)
        binding = self.home / "bindings" / (path.stem + ".json")
        before_binding = binding.read_bytes()
        output = self.hook("SessionStart", source="resume")
        self.assertNotIn("obsidian_keeper_save", json.dumps(output))
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(binding.read_bytes(), before_binding)
        self.assertTrue(candidate.exists())

    def test_continuation_recovery_preserves_payload_retry_and_receipt_guards(self):
        for outcome in ("partial", "conflict", "mismatched"):
            with self.subTest(outcome=outcome):
                self.home = self.directory / outcome
                path, _, event = self.continuation_fixture()
                result = self.interrupted_continuation(event)
                self.assertEqual(result.returncode, 73, result.stderr)
                self.hook("SessionStart", source="resume")
                changes = (
                    {"path": "Other/forged.md"}
                    if outcome == "mismatched"
                    else {
                        "error_code": outcome.upper(),
                        "retryable": True,
                        "recovery": {"required": True, "action": "inspect"},
                    }
                )
                self.save(
                    path,
                    status="committed" if outcome == "mismatched" else outcome,
                    receipt_changes=changes,
                )
                pending = json.loads(path.read_bytes())
                self.assertEqual(pending["disposition"], "pending")
                self.assertTrue(pending["session_recovery"])
                frozen = path.read_bytes()
                arguments = self.session_arguments(path)
                for payload in (arguments, dict(arguments, body="Different work")):
                    denied = self.hook(
                        "PreToolUse",
                        tool_name="mcp__obsidian-write__obsidian_keeper_save",
                        tool_use_id="unreviewed",
                        tool_input=payload,
                    )
                    self.assertEqual(
                        denied["hookSpecificOutput"]["permissionDecision"], "deny"
                    )
                self.assertEqual(path.read_bytes(), frozen)
                retry = self.cli(
                    "retry",
                    "--home",
                    str(self.home),
                    "--session",
                    path.stem,
                    "--payload-sha256",
                    pending["session_payload_digest"],
                    "--verification",
                    "authoritative-path-inspected",
                )
                self.assertEqual(retry.returncode, 0, retry.stderr)
                self.assertEqual(json.loads(retry.stdout), arguments)
                self.save(path, call="reviewed")
                self.assertEqual(json.loads(path.read_bytes())["disposition"], "saved")
                self.assertTrue(self.drain()["quiescent"])

    def test_continuation_marker_rejects_changed_capture_scope_or_missing_witness(self):
        for damage in (
            "plan",
            "transcript",
            "session",
            "python",
            "commit_scope",
            "missing_witness",
        ):
            with self.subTest(damage=damage):
                self.home = self.directory / damage
                path, _, event = self.continuation_fixture(
                    commits=damage == "commit_scope"
                )
                result = self.interrupted_continuation(event)
                self.assertEqual(result.returncode, 73, result.stderr)
                (candidate,) = self.home.rglob(".capture-*")
                state = json.loads(path.read_bytes())
                if damage == "missing_witness":
                    record = json.loads(candidate.read_bytes())
                    record.pop("continuationCapture")
                    candidate.write_bytes(
                        json.dumps(
                            record, sort_keys=True, separators=(",", ":")
                        ).encode()
                    )
                else:
                    if damage == "plan":
                        state["session_save"]["folder"] = "Other"
                    elif damage == "transcript":
                        state["claude_transcript"] = "f" * 64
                    elif damage == "session":
                        state["session"] = "f" * 64
                    elif damage == "python":
                        state["python"] = "/untrusted/python"
                    else:
                        next(iter(state["commits"].values()))["event"]["repository"] = (
                            str(self.directory / "other")
                        )
                    path.write_bytes(
                        json.dumps(
                            state, sort_keys=True, separators=(",", ":")
                        ).encode()
                    )
                frozen = path.read_bytes()
                binding = self.home / "bindings" / (path.stem + ".json")
                before_binding = binding.read_bytes()
                output = self.hook("SessionStart", source="resume")
                self.assertNotIn("obsidian_keeper_save", json.dumps(output))
                self.assertEqual(path.read_bytes(), frozen)
                self.assertEqual(binding.read_bytes(), before_binding)
                self.assertTrue(candidate.exists())

    def unpublished_publication(self, phase):
        self.configure()
        if phase == "journal":
            original = self.terminal_session()
            frozen = json.loads(original.read_text())
            self.terminal_session("terminal-B")
            event = self.event("SessionStart", source="resume")
        elif phase == "paused":
            self.hook("UserPromptSubmit", prompt="Original pending work")
            original = self.state_paths()[0]
            frozen = json.loads(original.read_text())
            self.transcript.write_text(
                self.transcript.read_text() + '{"type":"user","uuid":"pause"}\n'
            )
            event = self.event("UserPromptSubmit", prompt="Next ordinary prompt")
        else:
            original = None
            frozen = None
            event = self.event("UserPromptSubmit", prompt="Original")
        program = """
import json, os, sys, types
from pathlib import Path
script, home, phase, event = sys.argv[1:]
module = types.ModuleType("unpublished_fixture")
module.__file__ = script
exec(compile(Path(script).read_text(), script, "exec"), module.__dict__)
original = module.os.replace
def crash(source, target):
    target = Path(target)
    wanted = (
        (phase == "journal" and target.name == "retention-journal.json")
        or (phase == "descriptor" and target.name == "capture-profile.json" and target.parent.parent.name == "provisioning")
        or (phase == "state" and target.parent.name == "capture-state" and target.suffix == ".json")
        or (phase in ("binding", "enrolled") and target.parent.name == "bindings" and json.loads(Path(source).read_bytes())["enrolled"] == (phase == "enrolled"))
        or (phase == "paused" and target.parent.name == "bindings" and json.loads(Path(source).read_bytes())["paused"] is True)
    )
    if wanted:
        os._exit(73)
    return original(source, target)
module.os.replace = crash
profile_home, descriptor = module.load_profile(home)
module.hook(profile_home, descriptor, json.loads(event))
"""
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                program,
                str(self.bundle / "bin/obsidian-mcp-native"),
                str(self.home),
                phase,
                json.dumps(event),
            ],
            env=self.environment,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(result.returncode, 73, result.stderr)
        (temporary,) = self.home.rglob(".capture-*")
        return temporary, original, frozen

    def test_unpublished_first_publications_recover_before_unrelated_transition(self):
        for phase in (
            "journal",
            "descriptor",
            "binding",
            "state",
            "enrolled",
            "paused",
        ):
            with self.subTest(phase=phase):
                self.home = self.directory / phase
                temporary, original, frozen = self.unpublished_publication(phase)
                before = {
                    str(p): p.read_bytes()
                    for p in self.home.rglob("*")
                    if p.is_file() and p.suffix != ".lock"
                }
                inspected = self.cli("drain-status", "--home", str(self.home))
                self.assertTrue(
                    inspected.returncode != 0
                    or not json.loads(inspected.stdout)["complete"],
                    inspected.stdout,
                )
                self.assertEqual(
                    {
                        str(p): p.read_bytes()
                        for p in self.home.rglob("*")
                        if p.is_file() and p.suffix != ".lock"
                    },
                    before,
                )
                output = self.hook(
                    "UserPromptSubmit",
                    session_id="new-C" if phase == "journal" else "session-1",
                    prompt="Original",
                )
                if phase == "paused":
                    self.assertIn("PREVIOUS_CAPTURE_UNRESOLVED", json.dumps(output))
                    self.assertEqual(json.loads(original.read_text()), frozen)
                    independent = self.directory / "after-paused"
                    independent.mkdir()
                    admitted = self.hook(
                        "UserPromptSubmit",
                        cwd=str(independent),
                        session_id="independent",
                        prompt="Other work",
                    )
                    self.assertIn("obsidian_keeper_save", json.dumps(admitted))
                else:
                    self.assertIn("obsidian_keeper_save", json.dumps(output))
                self.assertEqual(list(self.home.rglob(".capture-*")), [])
                if phase == "journal":
                    archive = self.home / "archive" / original.stem
                    generation = json.loads((archive / "index.json").read_text())[
                        "generation"
                    ]
                    self.assertEqual(
                        json.loads((archive / (generation + ".json")).read_text())[
                            "state"
                        ],
                        frozen,
                    )
                else:
                    (path,) = self.state_paths()
                    state = json.loads(path.read_text())
                    self.assertEqual(state["disposition"], "pending")
                    self.assertEqual(state["commits"], {})
                    binding = json.loads(
                        (self.home / "bindings" / (path.stem + ".json")).read_text()
                    )
                    self.assertTrue(binding["enrolled"])
                self.assertTrue(self.drain()["complete"])

    def test_unpublished_publication_unsafe_or_conflicting_bytes_remain_preserved(self):
        for phase in (
            "journal",
            "descriptor",
            "binding",
            "state",
            "enrolled",
            "paused",
        ):
            for damage in ("partial", "conflict", "symlink", "hardlink"):
                with self.subTest(phase=phase, damage=damage):
                    self.home = self.directory / (phase + "-" + damage)
                    temporary, _, _ = self.unpublished_publication(phase)
                    if damage == "partial":
                        temporary.write_bytes(b'{"schemaVersion":')
                    elif damage == "conflict":
                        value = json.loads(temporary.read_bytes())
                        if phase == "journal":
                            value["before"]["generation"] = "f" * 64
                        elif phase == "descriptor":
                            value["folder"] = "Conflicting"
                        elif phase in ("binding", "enrolled"):
                            value["paused"] = True
                        elif phase == "paused":
                            value["session"] = "f" * 64
                        else:
                            value["session_save"]["folder"] = "Conflicting"
                        temporary.write_bytes(
                            json.dumps(
                                value, sort_keys=True, separators=(",", ":")
                            ).encode()
                        )
                    else:
                        evidence = self.directory / (phase + "-" + damage + "-evidence")
                        temporary.rename(evidence)
                        if damage == "symlink":
                            temporary.symlink_to(evidence)
                        else:
                            os.link(evidence, temporary)
                    preserved = temporary.read_bytes()
                    output = self.hook(
                        "UserPromptSubmit",
                        session_id="new-C" if phase == "journal" else "session-1",
                        prompt="Original",
                    )
                    self.assertNotIn("obsidian_keeper_save", json.dumps(output))
                    self.assertEqual(temporary.read_bytes(), preserved)
                    inspected = self.cli("drain-status", "--home", str(self.home))
                    self.assertTrue(
                        inspected.returncode != 0
                        or not json.loads(inspected.stdout)["quiescent"]
                    )

    def test_recovered_initial_state_preserves_old_prompt_and_refuses_established_state_replacement(
        self,
    ):
        for established in (False, True):
            with self.subTest(established=established):
                self.home = self.directory / (
                    "established" if established else "pending"
                )
                temporary, _, _ = self.unpublished_publication("state")
                intended = json.loads(temporary.read_bytes())
                if established:
                    held = self.directory / "preserved-initial-intent"
                    temporary.rename(held)
                    self.hook("UserPromptSubmit", prompt="Established different work")
                    held.rename(temporary)
                (path,) = (
                    self.state_paths()
                    if established
                    else list((self.home / "workspaces").glob("*/capture-state/*.lock"))
                )
                path = path.with_suffix(".json")
                frozen = path.read_bytes() if established else None
                self.transcript.write_text(
                    self.transcript.read_text()
                    + '{"type":"user","uuid":"changed-prompt"}\n'
                )
                output = self.hook("UserPromptSubmit", prompt="New unrelated prompt")
                if established:
                    self.assertNotIn("obsidian_keeper_save", json.dumps(output))
                    self.assertEqual(path.read_bytes(), frozen)
                    self.assertTrue(temporary.exists())
                else:
                    self.assertIn("PREVIOUS_CAPTURE_UNRESOLVED", json.dumps(output))
                    self.assertEqual(json.loads(path.read_bytes()), intended)
                    self.assertFalse(temporary.exists())
                    plan = intended["session_save"]
                    arguments = dict(
                        title=plan["title"],
                        folder_hint=plan["folder"],
                        session_link_date=plan["date"],
                        idempotency_key=plan["idempotency_key"],
                    )
                    guidance = output["hookSpecificOutput"]["additionalContext"]
                    prefix = "mcp__obsidian-write__obsidian_keeper_save using "
                    guided, _ = json.JSONDecoder().raw_decode(
                        guidance.split(prefix, 1)[1]
                    )
                    self.assertEqual(guided, arguments)
                    self.assertIn("body may summarize work done since", guidance)
                    binding = json.loads(
                        (self.home / "bindings" / (path.stem + ".json")).read_bytes()
                    )
                    self.assertTrue(binding["enrolled"])
                    self.assertTrue(binding["paused"])
                    arguments.update(body="Private session context", resolved=True)
                    self.assertEqual(
                        self.hook(
                            "PreToolUse",
                            tool_name="mcp__obsidian-write__obsidian_keeper_save",
                            tool_use_id="retained-save",
                            tool_input=arguments,
                        ),
                        {},
                    )
                    prepared = json.loads(path.read_bytes())
                    self.assertEqual(prepared["session_request"], arguments)
                    self.assertEqual(prepared["turn"], intended["turn"])
                    self.assertEqual(prepared["session_save"], plan)
                    self.assertEqual(prepared["disposition"], "pending")
                    self.save(path, call="retained-save")
                    saved = json.loads(path.read_bytes())
                    self.assertEqual(saved["session_request"], arguments)
                    self.assertEqual(saved["turn"], intended["turn"])
                    self.assertEqual(saved["session_save"], plan)
                    self.assertEqual(saved["disposition"], "saved")
                    resumed = self.hook(
                        "UserPromptSubmit", prompt="New unrelated prompt"
                    )
                    self.assertIn("obsidian_keeper_save", json.dumps(resumed))
                    self.assertNotEqual(
                        json.loads(path.read_bytes())["turn"], intended["turn"]
                    )

    def test_binding_publication_cannot_bypass_missing_retained_ancestry(self):
        temporary, original, _ = self.unpublished_publication("paused")
        binding_path = self.home / "bindings" / (original.stem + ".json")
        before = json.loads(binding_path.read_bytes())
        before["archiveGeneration"] = "f" * 64
        candidate = json.loads(temporary.read_bytes())
        candidate["archiveGeneration"] = "f" * 64
        native = self.load_native()
        binding_path.write_bytes(native.encode(before))
        temporary.write_bytes(native.encode(candidate))
        output = self.hook("UserPromptSubmit", prompt="Next ordinary prompt")
        self.assertNotIn("obsidian_keeper_save", json.dumps(output))
        self.assertEqual(json.loads(binding_path.read_bytes()), before)
        self.assertTrue(temporary.exists())

    def test_busy_executor_does_not_block_other_workspace_commit_or_admission(self):
        self.configure()
        commands = []
        roots = [self.project, self.directory / "other-git"]
        for number, root in enumerate(roots):
            if number:
                root.mkdir()
                subprocess.run(
                    ["git", "-C", str(root), "init"],
                    env=self.environment,
                    check=True,
                    capture_output=True,
                )
            self.hook(
                "UserPromptSubmit",
                cwd=str(root),
                session_id=f"git-{number}",
                prompt="Work",
            )
            (root / "change").write_text("fixture")
            subprocess.run(
                ["git", "-C", str(root), "add", "change"],
                env=self.environment,
                check=True,
            )
            output = self.hook(
                "PreToolUse",
                cwd=str(root),
                session_id=f"git-{number}",
                tool_name="Bash",
                tool_use_id=f"commit-{number}",
                tool_input={"command": "git commit -m fixture"},
            )
            commands.append(
                shlex.split(output["hookSpecificOutput"]["updatedInput"]["command"])
            )
        entered, release = self.directory / "entered", self.directory / "release"
        hook = roots[0] / ".git/hooks/pre-commit"
        hook.write_text(
            f"#!{sys.executable}\nfrom pathlib import Path\nimport time\n"
            f"Path({str(entered)!r}).touch()\nend=time.monotonic()+15\n"
            f"while not Path({str(release)!r}).exists() and time.monotonic()<end: time.sleep(.02)\n"
        )
        hook.chmod(0o700)
        with subprocess.Popen(
            commands[0],
            cwd=roots[0],
            env=self.environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as first:
            try:
                deadline = time.monotonic() + 10
                while (
                    not entered.exists()
                    and first.poll() is None
                    and time.monotonic() < deadline
                ):
                    time.sleep(0.02)
                self.assertTrue(entered.exists(), "executor never entered Git hook")
                second = subprocess.run(
                    commands[1],
                    cwd=roots[1],
                    env=self.environment,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                fresh = self.directory / "fresh-directory"
                fresh.mkdir()
                replay = subprocess.run(
                    commands[0],
                    cwd=roots[0],
                    env=self.environment,
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                native = self.load_native()
                home, profile = native.load_profile(self.home)
                with mock.patch.object(native, "MAX_DRAIN_SESSIONS", 2):
                    at_capacity = native.hook(
                        home,
                        profile,
                        self.event(
                            "UserPromptSubmit",
                            cwd=str(fresh),
                            session_id="fresh",
                            prompt="Independent work",
                        ),
                    )
                self.assertIn("DRAIN_SESSION_LIMIT", json.dumps(at_capacity))
                admission = self.hook(
                    "UserPromptSubmit",
                    cwd=str(fresh),
                    session_id="fresh",
                    prompt="Independent work",
                )
                held = first.poll() is None
            finally:
                release.touch()
                stdout, stderr = first.communicate(timeout=15)
        self.assertTrue(held, "isolation checks did not overlap running Git")
        self.assertEqual(first.returncode, 0, stderr + stdout)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(replay.returncode, 64, replay.stdout)
        self.assertIn("obsidian_keeper_save", json.dumps(admission))

    def pause_next_prompt(self):
        self.transcript.write_text(
            self.transcript.read_text() + '{"type":"user","uuid":"next"}\n'
        )
        output = self.hook("UserPromptSubmit", prompt="Next ordinary prompt")
        self.assertNotIn("decision", output)
        self.assertIn("PREVIOUS_CAPTURE_UNRESOLVED", json.dumps(output))

    def test_paused_session_accepts_only_frozen_reviewed_retry_and_matching_receipt(
        self,
    ):
        self.configure()
        self.hook("UserPromptSubmit", prompt="Original")
        path = self.state_paths()[0]
        self.save(
            path,
            status="partial",
            receipt_changes={
                "recovery": {"required": True, "action": "inspect"},
                "error_code": "PARTIAL",
                "retryable": True,
            },
        )
        original = path.read_bytes()
        self.pause_next_prompt()
        self.assertEqual(path.read_bytes(), original)
        guidance = json.dumps(self.hook("UserPromptSubmit", prompt="Keep recovering"))
        self.assertIn("authoritative-path-inspected", guidance)
        self.assertNotIn("body may summarize work done since", guidance)
        skipped = self.cli(
            "skip",
            "--home",
            str(self.home),
            "--session",
            path.stem,
            "--turn",
            json.loads(original)["turn"],
            "--reason",
            "no_meaningful_work",
        )
        self.assertEqual(skipped.returncode, 64)
        self.assertEqual(path.read_bytes(), original)
        args = self.session_arguments(path)
        call = dict(
            tool_name="mcp__obsidian-write__obsidian_keeper_save",
            tool_use_id="reviewed",
            tool_input=args,
        )
        self.assertEqual(
            self.hook("PreToolUse", **call)["hookSpecificOutput"]["permissionDecision"],
            "deny",
        )
        state = json.loads(original)
        retry = self.cli(
            "retry",
            "--home",
            str(self.home),
            "--session",
            path.stem,
            "--payload-sha256",
            state["session_payload_digest"],
            "--verification",
            "authoritative-path-inspected",
        )
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertEqual(json.loads(retry.stdout), args)
        changed = self.hook(
            "PreToolUse", **dict(call, tool_input=dict(args, body="New work"))
        )
        self.assertEqual(changed["hookSpecificOutput"]["permissionDecision"], "deny")
        self.save(path, call="reviewed")
        self.assertEqual(json.loads(path.read_text())["disposition"], "saved")
        self.hook("UserPromptSubmit", prompt="Next ordinary prompt")
        self.assertNotEqual(json.loads(path.read_text())["turn"], state["turn"])

    def test_paused_session_observes_exact_late_receipt_without_new_capture(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="Original")
        path = self.state_paths()[0]
        args = self.session_arguments(path)
        plan = json.loads(path.read_text())["session_save"]
        call = dict(
            tool_name="mcp__obsidian-write__obsidian_keeper_save",
            tool_use_id="late",
            tool_input=args,
        )
        self.assertEqual(self.hook("PreToolUse", **call), {})
        self.pause_next_prompt()
        frozen = path.read_bytes()
        for name in ("PostToolUse", "PostToolUseFailure"):
            for invalid in (
                dict(call, tool_use_id="wrong-call"),
                dict(call, tool_input=dict(args, body="changed")),
            ):
                with self.subTest(event=name, invalid=invalid):
                    self.hook(name, **invalid, tool_response={"isError": True})
                    self.assertEqual(path.read_bytes(), frozen)
        receipt = dict(
            status="committed",
            request_id="late-fixture",
            idempotency_key=args["idempotency_key"],
            path=plan["path"],
            affected_paths=[plan["path"], plan["index"], plan["daily"]],
            warnings=[],
            recovery={"required": False, "action": ""},
            error_code=None,
            retryable=False,
        )
        self.hook("PostToolUse", **call, tool_response={"structuredContent": receipt})
        self.assertEqual(json.loads(path.read_text())["disposition"], "saved")

    def test_paused_commit_accepts_frozen_reviewed_retry_and_receipt(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="Original")
        path, _, commit = self.pending_commit()
        prepared = self.prepare(path, commit)
        self.assertEqual(prepared.returncode, 0, prepared.stderr)
        arguments = json.loads(prepared.stdout)["arguments"]
        call = dict(
            tool_name="mcp__obsidian-write__obsidian_daily_append",
            tool_use_id="original-write",
            tool_input=arguments,
        )
        self.assertEqual(self.hook("PreToolUse", **call), {})
        partial = ClaudePluginCaptureTest.commit_receipt(self, arguments)
        partial.update(
            status="partial",
            error_code="PARTIAL",
            recovery={"required": True, "action": "inspect"},
            retryable=True,
        )
        self.hook(
            "PostToolUse",
            **call,
            tool_response={"structuredContent": partial, "isError": True},
        )
        self.pause_next_prompt()
        state = json.loads(path.read_text())
        retried = self.cli(
            "retry",
            "--home",
            str(self.home),
            "--session",
            path.stem,
            "--commit",
            commit,
            "--payload-sha256",
            state["commits"][commit]["payload_digest"],
            "--verification",
            "authoritative-path-inspected",
        )
        self.assertEqual(retried.returncode, 0, retried.stderr)
        self.assertEqual(json.loads(retried.stdout)["arguments"], arguments)
        retry_call = dict(call, tool_use_id="reviewed-write")
        self.assertEqual(self.hook("PreToolUse", **retry_call), {})
        self.hook(
            "PostToolUse",
            **retry_call,
            tool_response={
                "structuredContent": ClaudePluginCaptureTest.commit_receipt(
                    self, arguments
                )
            },
        )
        self.assertEqual(
            json.loads(path.read_text())["commits"][commit]["status"], "committed"
        )

    def test_paused_commit_first_append_is_validated_frozen_and_recoverable(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="Original")
        path, _, commit = self.pending_commit()
        self.pause_next_prompt()
        output = self.hook("UserPromptSubmit", prompt="Recover the commit")
        arguments = ClaudePluginCaptureTest.commit_arguments(
            self,
            path,
            ["Implemented the retained change", "Verified local fixtures"],
            output=output,
        )
        call = dict(
            tool_name="mcp__obsidian-write__obsidian_daily_append",
            tool_use_id="first-append",
            tool_input=arguments,
        )
        before = path.read_bytes()
        for changes in (
            {"idempotency_key": "unrelated-key"},
            {"target_path": "Other/commit.md"},
            {"content": "invalid context"},
            {"content": "- Branch: changed\n- Valid factual context"},
        ):
            with self.subTest(changes=changes):
                denied = self.hook(
                    "PreToolUse", **dict(call, tool_input=dict(arguments, **changes))
                )
                self.assertEqual(
                    denied["hookSpecificOutput"]["permissionDecision"], "deny"
                )
                self.assertEqual(path.read_bytes(), before)
        denied = self.hook(
            "PreToolUse",
            **dict(call, tool_name="mcp__obsidian_write__obsidian_daily_append"),
        )
        self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(path.read_bytes(), before)
        self.hook("PostToolUse", **call, tool_response={"isError": True})
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(self.hook("PreToolUse", **call), {})
        prepared = json.loads(path.read_bytes())["commits"][commit]
        self.assertEqual(prepared["native_arguments"], arguments)
        frozen = path.read_bytes()
        changed = dict(
            call,
            tool_input=dict(arguments, content=arguments["content"] + "\n- Later work"),
        )
        denied = self.hook("PreToolUse", **changed)
        self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")
        for name in ("PostToolUse", "PostToolUseFailure"):
            for invalid in (dict(call, tool_use_id="orphan"), changed):
                with self.subTest(event=name, invalid=invalid):
                    self.hook(name, **invalid, tool_response={"isError": True})
                    self.assertEqual(path.read_bytes(), frozen)
        self.hook("PostToolUseFailure", **call, error="interrupted")
        state = json.loads(path.read_bytes())
        self.assertTrue(state["commits"][commit]["recovery"])
        guidance = json.dumps(self.hook("UserPromptSubmit", prompt="Inspect recovery"))
        self.assertIn("authoritative-path-inspected", guidance)
        self.assertEqual(
            self.hook("PreToolUse", **call)["hookSpecificOutput"]["permissionDecision"],
            "deny",
        )
        retry = self.cli(
            "retry",
            "--home",
            str(self.home),
            "--session",
            path.stem,
            "--commit",
            commit,
            "--payload-sha256",
            prepared["payload_digest"],
            "--verification",
            "authoritative-path-inspected",
        )
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertEqual(json.loads(retry.stdout)["arguments"], arguments)
        self.assertEqual(self.hook("PreToolUse", **call), {})
        self.hook(
            "PostToolUse",
            **call,
            tool_response={
                "structuredContent": ClaudePluginCaptureTest.commit_receipt(
                    self, arguments
                )
            },
        )
        state = json.loads(path.read_bytes())
        self.assertEqual(state["commits"][commit]["status"], "committed")
        self.assertEqual(state["session_save"], json.loads(before)["session_save"])

    def test_paused_bash_observes_new_commit_and_keeps_one_pending_turn(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="Original")
        path = self.state_paths()[0]
        original = json.loads(path.read_bytes())
        self.pause_next_prompt()
        self.assertEqual(
            self.hook(
                "PreToolUse",
                tool_name="Bash",
                tool_use_id="ordinary",
                tool_input={"command": "pwd"},
            ),
            {},
        )
        path, state, commit = self.pending_commit()
        self.assertEqual(state["turn"], original["turn"])
        self.assertEqual(state["session_save"], original["session_save"])
        self.assertEqual(len(self.state_paths()), 1)
        denied = self.hook(
            "PreToolUse",
            tool_name="Bash",
            tool_use_id="second",
            tool_input={"command": "git commit -m second"},
        )
        self.assert_bash_advisory(denied)
        output = self.hook("UserPromptSubmit", prompt="Capture continued work")
        arguments = ClaudePluginCaptureTest.commit_arguments(
            self, path, ["Recorded continued work"], output=output
        )
        call = dict(
            tool_name="mcp__obsidian-write__obsidian_daily_append",
            tool_use_id="append",
            tool_input=arguments,
        )
        self.assertEqual(self.hook("PreToolUse", **call), {})
        self.hook(
            "PostToolUse",
            **call,
            tool_response={
                "structuredContent": ClaudePluginCaptureTest.commit_receipt(
                    self, arguments
                )
            },
        )
        self.save(path)
        self.assertTrue(self.drain()["quiescent"])
        self.hook("UserPromptSubmit", prompt="A fresh turn")
        self.assertNotEqual(json.loads(path.read_bytes())["turn"], original["turn"])

    def test_paused_bash_failure_retains_executor_evidence_until_matching_post(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="Original")
        call = dict(
            tool_name="Bash",
            tool_use_id="commit",
            tool_input={"command": "git commit -m fixture"},
        )
        rewritten = self.hook("PreToolUse", **call)
        (self.project / "file.txt").write_text("fixture\n")
        self.git("add", "file.txt")
        executed = self.execute_rewritten(rewritten)
        self.assertEqual(executed.returncode, 0, executed.stderr)
        path = self.state_paths()[0]
        before = json.loads(path.read_bytes())
        self.pause_next_prompt()
        self.hook("PostToolUseFailure", **call, error="host interrupted")
        state = json.loads(path.read_bytes())
        (snapshot,) = state["snapshots"].values()
        self.assertTrue(snapshot["host_failure"])
        self.assertEqual(
            snapshot["captured"], next(iter(before["snapshots"].values()))["captured"]
        )
        self.assertFalse(state["commits"])
        denied = self.hook("PreToolUse", **dict(call, tool_use_id="second"))
        self.assert_bash_advisory(denied)
        self.hook("PostToolUse", **call, tool_response=executed.stdout)
        state = json.loads(path.read_bytes())
        self.assertFalse(state["snapshots"])
        self.assertEqual(len(state["commits"]), 1)
        self.assertEqual(state["turn"], before["turn"])

    def test_invalid_keeper_inputs_never_freeze_active_or_paused_requests(self):
        for paused in (False, True):
            self.home = self.directory / (
                "paused-inputs" if paused else "active-inputs"
            )
            self.configure()
            self.hook("UserPromptSubmit", prompt="Original")
            path = self.state_paths()[0]
            if paused:
                self.pause_next_prompt()
            arguments = self.session_arguments(path)
            before = path.read_bytes()
            invalid = (
                {"body": ""},
                {"body": "x" * 65537},
                {"body": "x" * 65536 + "\U0001f600"},
                {"resolved": 1},
                {"resolved": "true"},
                {"links": "not-an-array"},
                {"links": [1]},
                {"links": ["link"] * 21},
                {"links": ["x" * 2049]},
                {"links": ["\U0001f600" * 2049]},
                {"links": ["bad\nlink"]},
                {"type": None},
                {"type": "x" * 101},
                {"type": "\U0001f600" * 101},
                {"type": "bad\ntype"},
                {"request_id": "bad key"},
                {"unknown": True},
            )
            for changes in invalid:
                with self.subTest(paused=paused, fields=tuple(changes)):
                    denied = self.hook(
                        "PreToolUse",
                        tool_name="mcp__obsidian-write__obsidian_keeper_save",
                        tool_use_id="invalid-save",
                        tool_input=dict(arguments, **changes),
                    )
                    self.assertEqual(
                        denied["hookSpecificOutput"]["permissionDecision"], "deny"
                    )
                    self.assertEqual(path.read_bytes(), before)
            arguments.update(
                body="x" * 65535 + "\U0001f600",
                type="\U0001f600" * 100,
                links=["\U0001f600" * 2048],
                request_id="valid-id",
            )
            self.assertEqual(
                self.hook(
                    "PreToolUse",
                    tool_name="mcp__obsidian-write__obsidian_keeper_save",
                    tool_use_id="valid-save",
                    tool_input=arguments,
                ),
                {},
            )
            self.assertEqual(
                json.loads(path.read_bytes())["session_request"], arguments
            )

    def test_briefly_held_gate_lock_waits_instead_of_denying_capture_tool(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        with self.briefly_held(self.home / "capture-state" / "active.lock"):
            result = self.hook(
                "PreToolUse",
                tool_name="mcp__obsidian-write__obsidian_keeper_save",
                tool_use_id="contended-save",
                tool_input={},
            )
        self.assertNotIn("USER_CAPTURE_UNAVAILABLE", json.dumps(result))
        self.assertNotIn("permissionDecision", result.get("hookSpecificOutput", {}))

    def test_briefly_held_session_lock_waits_on_post_tool_use_and_stop(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        (lock,) = (
            path
            for path in self.home.glob("workspaces/*/capture-state/*.lock")
            if path.name != "active.lock"
        )
        for name, extra in (
            (
                "PostToolUse",
                dict(
                    tool_name="Bash",
                    tool_use_id="contended-post",
                    tool_input={"command": "pwd"},
                    tool_response="",
                ),
            ),
            ("Stop", {}),
        ):
            with self.subTest(event=name), self.briefly_held(lock):
                result = self.hook(name, **extra)
                self.assertNotIn("USER_CAPTURE_UNAVAILABLE", json.dumps(result))

    def test_briefly_held_gate_lock_waits_for_user_scope_cli(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        (session,) = (
            path.stem
            for path in self.home.glob("workspaces/*/capture-state/*.lock")
            if path.name != "active.lock"
        )
        with self.briefly_held(self.home / "capture-state" / "active.lock"):
            status = self.cli("status", "--home", str(self.home), "--session", session)
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertNotIn("BlockingIOError", status.stdout + status.stderr)

    def test_busy_parent_or_child_keeps_paused_commit_gate(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="Original")
        path, _, commit = self.pending_commit()
        self.pause_next_prompt()
        native = self.load_native()
        self.assert_busy_commit_guard(
            path,
            (
                ("parent", lambda: native.gate_lock(self.home)),
                ("child", lambda: native.state_lock(path.parents[1], path.stem)),
            ),
        )
        self.assertEqual(self.prepare(path, commit).returncode, 0)

    def test_paused_directory_can_make_its_first_retained_save(self):
        self.project = self.directory / "notes"
        self.project.mkdir()
        self.configure()
        self.hook("UserPromptSubmit", prompt="Review notes")
        path = self.state_paths()[0]
        self.pause_next_prompt()
        self.save(path)
        self.assertTrue(self.drain()["quiescent"])
        self.assertFalse(json.loads(path.read_bytes())["commits"])

    def test_removed_terminal_workspace_can_be_inspected_but_not_executed(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="Original")
        path = self.state_paths()[0]
        turn = json.loads(path.read_text())["turn"]
        skipped = self.cli(
            "skip",
            "--home",
            str(self.home),
            "--session",
            path.stem,
            "--turn",
            turn,
            "--reason",
            "no_meaningful_work",
        )
        self.assertEqual(skipped.returncode, 0, skipped.stderr)
        self.project.rename(self.directory / "retired-project")
        self.assertTrue(self.drain()["quiescent"])
        status = self.cli("status", "--home", str(self.home), "--session", path.stem)
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertEqual(json.loads(status.stdout)["disposition"], "skipped_by_policy")
        child_status = self.cli("profile-status", "--home", str(path.parents[1]))
        self.assertEqual(child_status.returncode, 0, child_status.stderr)
        execute = self.cli(
            "execute-commit",
            "--home",
            str(self.home),
            "--session",
            path.stem,
            "--snapshot",
            "0" * 64,
        )
        self.assertEqual(execute.returncode, 64)

    def test_interrupted_child_publication_recovers_without_partial_live_child(self):
        self.configure()
        native = self.load_native()
        home, profile = native.load_profile(self.home)
        original_write = native.atomic_write

        def fail_descriptor(path, value):
            if path.name == "capture-profile.json":
                raise OSError("fixture interrupted publication")
            return original_write(path, value)

        with mock.patch.object(native, "atomic_write", side_effect=fail_descriptor):
            output = native.hook(
                home, profile, self.event("UserPromptSubmit", prompt="Original")
            )
        self.assertNotIn("decision", output)
        self.assertEqual(list((self.home / "workspaces").iterdir()), [])
        self.hook("UserPromptSubmit", prompt="Original")
        self.assertEqual(len(self.state_paths()), 1)

    def test_child_rename_interruption_reopens_and_ambiguous_staging_is_retained(self):
        self.configure()
        native = self.load_native()
        home, profile = native.load_profile(self.home)
        real_rename = native.os.rename

        def fail_publication(source, target):
            if Path(source).parent.name == "provisioning":
                raise OSError("fixture interrupted rename")
            return real_rename(source, target)

        with mock.patch.object(native.os, "rename", side_effect=fail_publication):
            native.hook(
                home, profile, self.event("UserPromptSubmit", prompt="Original")
            )
        self.assertEqual(list((home / "workspaces").iterdir()), [])
        stage = next((home / "provisioning").iterdir())
        evidence = stage / "capture-state" / ("a" * 64 + ".json")
        evidence.write_text("preserved ambiguous fixture")
        evidence.chmod(0o600)
        denied = self.hook("UserPromptSubmit", prompt="Original")
        self.assertIn("CHILD_PROVISIONING_AMBIGUOUS", json.dumps(denied))
        self.assertEqual(evidence.read_text(), "preserved ambiguous fixture")
        self.assertEqual(self.cli("drain-status", "--home", str(home)).returncode, 64)
        evidence.rename(self.directory / "preserved-fixture-evidence")
        self.hook("UserPromptSubmit", prompt="Original")
        self.assertEqual(len(self.state_paths()), 1)

    def terminal_session(self, session="session-1"):
        self.hook("UserPromptSubmit", session_id=session, prompt="Original")
        path = next(
            (self.home / "workspaces").glob(
                "*/capture-state/" + self.session_key(session) + ".json"
            )
        )
        state = json.loads(path.read_text())
        result = self.cli(
            "skip",
            "--home",
            str(self.home),
            "--session",
            path.stem,
            "--turn",
            state["turn"],
            "--reason",
            "no_meaningful_work",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return path

    def test_missing_or_corrupt_intermediate_generation_refuses_every_retained_path(
        self,
    ):
        for damage in ("missing", "corrupt", "cross-session", "cycle"):
            with self.subTest(damage=damage):
                self.home = self.directory / damage
                self.configure()
                for number in range(3):
                    self.transcript.write_text(
                        self.transcript.read_text()
                        + json.dumps({"type": "user", "uuid": f"{damage}-{number}"})
                        + "\n"
                    )
                    path = self.terminal_session()
                    self.hook(
                        "UserPromptSubmit", session_id=f"other-{number}", prompt="Other"
                    )
                directory = self.home / "archive" / path.stem
                current = json.loads((directory / "index.json").read_text())[
                    "generation"
                ]
                latest = json.loads((directory / (current + ".json")).read_text())
                middle = directory / (latest["binding"]["archiveGeneration"] + ".json")
                if damage == "missing":
                    middle.unlink()
                elif damage == "corrupt":
                    middle.write_text("{")
                else:
                    record = json.loads(middle.read_text())
                    if damage == "cross-session":
                        record["binding"]["session"] = self.session_key(
                            "another-session"
                        )
                    else:
                        record["binding"]["archiveGeneration"] = middle.stem
                    middle.write_text(json.dumps(record))
                before = {str(p): p.read_bytes() for p in self.home.rglob("*.json")}
                for operation in ("status", "request", "drain-status"):
                    arguments = (
                        [] if operation == "drain-status" else ["--session", path.stem]
                    )
                    refused = self.cli(operation, "--home", str(self.home), *arguments)
                    self.assertEqual(refused.returncode, 64, operation + refused.stdout)
                resumed = self.hook("SessionStart", source="resume")
                self.assertNotIn("obsidian_keeper_save", json.dumps(resumed))
                self.assertFalse(path.exists())
                self.assertEqual(
                    {str(p): p.read_bytes() for p in self.home.rglob("*.json")}, before
                )

    def test_session_start_does_not_enroll_or_consume_admission(self):
        self.configure()
        for session in ("startup-one", "startup-two"):
            result = self.hook("SessionStart", session_id=session, source="startup")
            self.assertIn("UserPromptSubmit", json.dumps(result))
        self.assertEqual(list((self.home / "bindings").iterdir()), [])
        self.assertEqual(list((self.home / "workspaces").iterdir()), [])

    def test_near_limit_saved_payload_archives_and_restores_without_truncation(self):
        self.transcript = self.transcript.rename(self.directory / "session-1.jsonl")
        self.configure()
        self.hook("UserPromptSubmit", prompt="Work")
        path = self.state_paths()[0]
        self.save(path)
        native = self.load_native()
        baseline = json.loads(path.read_text())
        self.transcript.write_text(
            self.transcript.read_text() + '{"type":"user","uuid":"large"}\n'
        )
        self.hook("UserPromptSubmit", prompt="Large work")
        arguments = self.session_arguments(path)
        budget = (
            native.LIMIT - 64 - len(native.encode(baseline)) + len(arguments["body"])
        )
        arguments["body"] = "é" * (budget // 6)
        self.assertLessEqual(len(arguments["body"]), 65536)
        with mock.patch.object(self, "session_arguments", return_value=arguments):
            self.save(path)
        original = json.loads(path.read_text())
        self.assertEqual(original["disposition"], "saved")
        self.assertGreater(len(native.encode(original)), native.LIMIT - 256)
        self.assertLessEqual(len(path.read_bytes()), native.LIMIT)

        remote = self.directory / "session-1" / "remote-control" / self.transcript.name
        remote.parent.mkdir(parents=True)
        self.transcript = self.transcript.rename(remote)
        output = self.hook("SessionStart", source="resume")
        self.assertIn("persisted capture state retained", json.dumps(output))
        rebound = json.loads(path.read_bytes())
        self.assertGreater(len(path.read_bytes()), native.LIMIT)
        self.assertNotEqual(rebound["claude_transcript"], original["claude_transcript"])

        self.transcript = self.transcript.rename(self.directory / "inspected.jsonl")
        result = self.cli(
            "rebind-transcript",
            "--home", str(self.home),
            "--session", path.stem,
            "--path", str(self.transcript),
            "--verification", "transcript-move-inspected",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        expected = json.loads(path.read_bytes())
        self.assertEqual(len(expected["transcript_rebinds"]), 2)
        self.assertEqual(
            expected,
            dict(
                original,
                claude_transcript=expected["claude_transcript"],
                transcript_rebinds=expected["transcript_rebinds"],
            ),
        )

        fresh = self.directory / "independent"
        fresh.mkdir()
        admitted = self.hook(
            "UserPromptSubmit",
            cwd=str(fresh),
            session_id="independent",
            prompt="Other work",
        )
        self.assertIn("obsidian_keeper_save", json.dumps(admitted))
        self.assertFalse(path.exists())
        state = self.cli("status", "--home", str(self.home), "--session", path.stem)
        self.assertEqual(state.returncode, 0, state.stderr)
        self.assertEqual(json.loads(state.stdout)["disposition"], "saved")
        self.hook("SessionStart", source="resume")
        self.assertEqual(json.loads(path.read_text()), expected)

        quarantine = path.with_suffix(".json.invalid")
        prior = None
        for corrupted in (
            native.encode(dict(expected, session="1" * 64)),
            b"!" + native.encode(expected)[1:],
        ):
            self.assertGreater(len(corrupted), native.LIMIT)
            path.write_bytes(corrupted)
            inspected = self.cli(
                "profile-status", "--home", str(self.home), "--session", path.stem
            )
            self.assertEqual(inspected.returncode, 0, inspected.stderr)
            self.assertTrue(json.loads(inspected.stdout)["state_invalid"])
            repaired = self.repair(path.stem)
            self.assertEqual(repaired.returncode, 0, repaired.stderr)
            self.assertEqual(json.loads(repaired.stdout)["status"], "repaired")
            self.assertEqual(quarantine.read_bytes(), corrupted)
            if prior is not None:
                (retained,) = set(path.parent.glob("*.json.invalid")) - {quarantine}
                self.assertEqual(retained.read_bytes(), prior)
            prior = corrupted

    def test_retention_bound_covers_two_accepted_unicode_components_but_not_unbounded_data(
        self,
    ):
        native = self.load_native()
        component = self.directory / "accepted-component.json"
        raw = ('{"text":"' + "é" * 131000 + '"}').encode()
        native.atomic_write(component, raw)
        accepted = json.loads(native.private_read(component))
        journal = self.directory / "retention-envelope.json"
        body = native.encode(
            {
                "schemaVersion": 1,
                "record": {"binding": accepted, "state": accepted},
                "before": {"generation": "f" * 64, "location": "hot"},
                "operation": "archive",
            }
        )
        self.assertGreater(len(body), 2 * 262144)
        with self.assertRaisesRegex(native.NativeError, "STATE_TOO_LARGE"):
            native.atomic_write(journal, body)
        native.atomic_write(journal, body, limit=native.RETENTION_LIMIT)
        self.assertEqual(
            json.loads(native.private_read(journal, limit=native.RETENTION_LIMIT))[
                "record"
            ]["state"]["text"],
            "é" * 131000,
        )
        with self.assertRaisesRegex(native.NativeError, "STATE_TOO_LARGE"):
            native.private_read(journal)
        with self.assertRaisesRegex(native.NativeError, "STATE_TOO_LARGE"):
            native.atomic_write(
                journal,
                b"x" * (native.RETENTION_LIMIT + 1),
                limit=native.RETENTION_LIMIT,
            )

    def test_terminal_history_exceeds_256_and_exact_session_resumes(self):
        self.configure()
        native = self.load_native()
        home, profile = native.load_profile(self.home)
        for number in range(258):
            session = "history-" + str(number)
            result = native.hook(
                home,
                profile,
                self.event("UserPromptSubmit", session_id=session, prompt="History"),
            )
            self.assertIn("obsidian_keeper_save", json.dumps(result), (number, result))
            key = self.session_key(session)
            path = next((home / "workspaces").glob("*/capture-state/" + key + ".json"))
            state = json.loads(path.read_text())
            arguments = dict(
                title=state["session_save"]["title"],
                folder_hint=state["session_save"]["folder"],
                body="History fixture",
                resolved=True,
                session_link_date=state["session_save"]["date"],
                idempotency_key=state["session_save"]["idempotency_key"],
            )
            call = dict(
                tool_name="mcp__obsidian-write__obsidian_keeper_save",
                tool_use_id="save",
                tool_input=arguments,
            )
            self.assertEqual(
                native.hook(
                    home, profile, self.event("PreToolUse", session_id=session, **call)
                ),
                {},
            )
            plan = state["session_save"]
            receipt = dict(
                status="committed",
                request_id="history-fixture",
                idempotency_key=arguments["idempotency_key"],
                path=plan["path"],
                affected_paths=[plan["path"], plan["index"], plan["daily"]],
                warnings=[],
                recovery={"required": False, "action": ""},
                error_code=None,
                retryable=False,
            )
            native.hook(
                home,
                profile,
                self.event(
                    "PostToolUse",
                    session_id=session,
                    **call,
                    tool_response={"structuredContent": receipt},
                ),
            )
        drained = self.drain()
        self.assertTrue(drained["quiescent"])
        self.assertEqual(drained["session_count"], 258)
        self.assertGreaterEqual(drained["archived_session_count"], 257)
        self.assertTrue(drained["complete"])
        old = self.cli(
            "status", "--home", str(home), "--session", self.session_key("history-0")
        )
        self.assertEqual(old.returncode, 0, old.stderr)
        self.assertEqual(json.loads(old.stdout)["disposition"], "saved")
        self.transcript.write_text(
            self.transcript.read_text() + '{"type":"user","uuid":"resume"}\n'
        )
        resumed = self.hook(
            "UserPromptSubmit", session_id="history-0", prompt="Resumed work"
        )
        self.assertIn("obsidian_keeper_save", json.dumps(resumed))
        self.assertFalse(self.drain()["quiescent"])

    def test_archive_interruption_reopens_idempotently_without_unlinking_locks(self):
        self.configure()
        path = self.terminal_session()
        original = path.read_bytes()
        native = self.load_native()
        home, profile = native.load_profile(self.home)
        real_write = native.atomic_write

        def interrupt_index(target, body, **options):
            if target.name == "index.json":
                raise OSError("fixture interrupted archive")
            return real_write(target, body, **options)

        with mock.patch.object(native, "atomic_write", side_effect=interrupt_index):
            native.hook(
                home,
                profile,
                self.event("UserPromptSubmit", session_id="second", prompt="New work"),
            )
        self.assertTrue((home / "retention-journal.json").is_file())
        self.assertEqual(path.read_bytes(), original)
        self.assertTrue(path.with_suffix(".lock").exists())
        output = self.hook("UserPromptSubmit", session_id="second", prompt="New work")
        self.assertIn("obsidian_keeper_save", json.dumps(output))
        self.assertFalse(path.exists())
        self.assertTrue(path.with_suffix(".lock").exists())
        old = self.cli("status", "--home", str(home), "--session", path.stem)
        self.assertEqual(old.returncode, 0, old.stderr)
        self.assertEqual(json.loads(old.stdout)["turn"], json.loads(original)["turn"])

    def test_abrupt_retention_publication_exit_cleans_only_known_temporary_bytes(self):
        for phase in (
            "archive-record",
            "archive-index",
            "archive-locator",
            "restore-state",
            "restore-binding",
            "restore-index",
            "ambiguous",
        ):
            with self.subTest(phase=phase):
                self.home = self.directory / phase
                self.configure()
                path = self.terminal_session()
                original = path.read_bytes()
                restore = phase.startswith("restore")
                if restore:
                    self.hook("UserPromptSubmit", session_id="other", prompt="Other")
                target_session = "session-1" if restore else "other"
                program = """
import json, os, sys, types
from pathlib import Path
script, profile, phase, session, event = sys.argv[1:]
module = types.ModuleType("crash_fixture")
module.__file__ = script
exec(compile(Path(script).read_text(), script, "exec"), module.__dict__)
original = module.os.replace
def crash(source, target):
    target = Path(target)
    wanted = (
        (phase in ("archive-index", "restore-index", "ambiguous") and target.name == "index.json")
        or (phase == "archive-record" and target.parent.name == session and target.name != "index.json")
        or (phase == "archive-locator" and target.parent.name == "retained-bindings")
        or (phase == "restore-state" and target.parent.name == "capture-state" and target.stem == session)
        or (phase == "restore-binding" and target.parent.name == "bindings")
    )
    if wanted:
        os._exit(73)
    return original(source, target)
module.os.replace = crash
home, descriptor = module.load_profile(profile)
module.hook(home, descriptor, json.loads(event))
"""
                crashed = subprocess.run(
                    [
                        sys.executable,
                        "-c",
                        program,
                        str(self.bundle / "bin/obsidian-mcp-native"),
                        str(self.home),
                        phase,
                        path.stem,
                        json.dumps(
                            self.event(
                                "SessionStart" if restore else "UserPromptSubmit",
                                session_id=target_session,
                                prompt="Other",
                                source="resume",
                            )
                        ),
                    ],
                    env=self.environment,
                    capture_output=True,
                    text=True,
                    timeout=20,
                )
                self.assertEqual(crashed.returncode, 73, crashed.stderr)
                leftovers = list(self.home.rglob(".capture-*"))
                self.assertTrue(leftovers)
                self.assertTrue((self.home / "retention-journal.json").exists())
                if phase == "ambiguous":
                    leftovers[0].write_bytes(b"preserve ambiguous fixture")
                resumed = self.hook(
                    "SessionStart", session_id=target_session, source="resume"
                )
                if phase == "ambiguous":
                    self.assertEqual(
                        leftovers[0].read_bytes(), b"preserve ambiguous fixture"
                    )
                    self.assertTrue((self.home / "retention-journal.json").exists())
                    self.assertFalse(self.drain()["quiescent"])
                else:
                    self.assertEqual(
                        list(self.home.rglob(".capture-*")), [], json.dumps(resumed)
                    )
                    self.assertFalse((self.home / "retention-journal.json").exists())
                    inspected = self.cli(
                        "status", "--home", str(self.home), "--session", path.stem
                    )
                    self.assertEqual(inspected.returncode, 0, inspected.stderr)
                    self.assertEqual(
                        json.loads(inspected.stdout)["turn"],
                        json.loads(original)["turn"],
                    )
                    self.assertTrue(self.drain()["complete"])

    def test_archive_journal_conflict_and_missing_archive_never_fresh_enroll(self):
        self.configure()
        path = self.terminal_session()
        native = self.load_native()
        home, profile = native.load_profile(self.home)
        real_write = native.atomic_write

        def interrupt_index(target, body, **options):
            if target.name == "index.json":
                raise OSError("fixture interrupted archive")
            return real_write(target, body, **options)

        with mock.patch.object(native, "atomic_write", side_effect=interrupt_index):
            native.hook(
                home,
                profile,
                self.event("UserPromptSubmit", session_id="second", prompt="New work"),
            )
        changed = json.loads(path.read_text())
        changed["turn"] += "conflict"
        path.write_text(json.dumps(changed))
        output = self.hook("UserPromptSubmit", session_id="second", prompt="New work")
        self.assertNotIn("decision", output)
        self.assertIn("RETENTION_CONFLICT", json.dumps(output))
        self.assertEqual(json.loads(path.read_text()), changed)
        drain = self.cli("drain-status", "--home", str(home))
        self.assertTrue(
            drain.returncode != 0 or json.loads(drain.stdout)["quiescent"] is False
        )

    def setUp(self):
        super().setUp()
        self.transcript = self.directory / "conversation.jsonl"
        self.transcript.write_text('{"type":"system","uuid":"start"}\n')

    def test_archive_and_restore_interrupted_move_boundaries_reopen(self):
        for phase in (
            "archive-index",
            "archive-binding",
            "archive-state",
            "restore-state",
            "restore-binding",
            "restore-index",
        ):
            with self.subTest(phase=phase):
                self.home = self.directory / phase
                self.configure()
                path = self.terminal_session()
                original = json.loads(path.read_text())
                native = self.load_native()
                home, profile = native.load_profile(self.home)
                if phase.startswith("restore"):
                    self.hook(
                        "UserPromptSubmit", session_id="second", prompt="Other work"
                    )
                real_write, real_unlink = native.atomic_write, Path.unlink
                interrupted = []

                def write_boundary(target, body, **options):
                    real_write(target, body, **options)
                    wanted = (
                        (phase.endswith("index") and target.name == "index.json")
                        or (phase == "restore-state" and target == path)
                        or (
                            phase == "restore-binding"
                            and target == home / "bindings" / (path.stem + ".json")
                        )
                    )
                    if wanted and not interrupted:
                        interrupted.append(True)
                        raise OSError("fixture interrupted after publication")

                def unlink_boundary(target, *args, **kwargs):
                    real_unlink(target, *args, **kwargs)
                    wanted = (phase == "archive-state" and target == path) or (
                        phase == "archive-binding"
                        and target == home / "bindings" / (path.stem + ".json")
                    )
                    if wanted and not interrupted:
                        interrupted.append(True)
                        raise OSError("fixture interrupted after unlink")

                target_session = (
                    "session-1" if phase.startswith("restore") else "second"
                )
                with mock.patch.object(
                    native, "atomic_write", side_effect=write_boundary
                ), mock.patch.object(Path, "unlink", new=unlink_boundary):
                    native.hook(
                        home,
                        profile,
                        self.event(
                            "UserPromptSubmit",
                            session_id=target_session,
                            prompt="Resumed work",
                        ),
                    )
                self.assertTrue(interrupted)
                self.assertTrue((home / "retention-journal.json").exists())
                incomplete = self.drain()
                self.assertFalse(incomplete["quiescent"])
                self.assertFalse(incomplete["complete"])
                reopened = self.hook(
                    "UserPromptSubmit", session_id=target_session, prompt="Resumed work"
                )
                self.assertIn("obsidian_keeper_save", json.dumps(reopened))
                self.assertFalse((home / "retention-journal.json").exists())
                self.assertTrue(path.with_suffix(".lock").exists())
                snapshots = [
                    json.loads(p.read_text())["state"]
                    for p in (home / "archive" / path.stem).glob("*.json")
                    if p.name != "index.json"
                ]
                self.assertIn(original, snapshots)

    def test_unparseable_archive_generation_fails_drain_status_with_stable_code(self):
        self.configure()
        path = self.terminal_session()
        self.hook("UserPromptSubmit", session_id="second", prompt="Other work")
        stray = self.home / "archive" / path.stem / ("f" * 64 + ".json")
        stray.write_text("{")
        stray.chmod(0o600)
        result = self.cli("drain-status", "--home", str(self.home))
        self.assertEqual(result.returncode, 64)
        self.assertIn("RETENTION_ARCHIVE_INVALID", result.stderr)

    def test_archived_missing_evidence_and_conflicting_hot_copy_never_fall_back(self):
        for failure in ("missing-generation", "missing-directory", "conflicting-hot"):
            with self.subTest(failure=failure):
                self.home = self.directory / failure
                self.configure()
                path = self.terminal_session()
                self.hook("UserPromptSubmit", session_id="second", prompt="Other work")
                directory = self.home / "archive" / path.stem
                index = json.loads((directory / "index.json").read_text())
                generation = directory / (index["generation"] + ".json")
                if failure == "missing-generation":
                    generation.unlink()
                elif failure == "missing-directory":
                    directory.rename(self.home / "preserved-archive")
                else:
                    record = json.loads(generation.read_text())
                    binding = self.home / "bindings" / (path.stem + ".json")
                    binding.write_text(json.dumps(record["binding"]))
                    binding.chmod(0o600)
                output = self.hook("UserPromptSubmit", prompt="Resume old work")
                self.assertNotIn("decision", output)
                self.assertNotIn("obsidian_keeper_save", json.dumps(output))
                self.assertFalse(path.exists())
                self.assertEqual(
                    self.cli("drain-status", "--home", str(self.home)).returncode, 64
                )

    def test_historical_locks_are_not_admission_but_busy_locks_refuse_drain(self):
        self.configure()
        path = self.terminal_session()
        self.hook("UserPromptSubmit", session_id="second", prompt="Other work")
        child = path.parents[1]
        for number in range(270):
            lock = (
                child
                / "capture-state"
                / (self.session_key("unused-" + str(number)) + ".lock")
            )
            lock.touch(mode=0o600)
        self.assertFalse(self.drain()["quiescent"])
        native = self.load_native()
        with native.state_lock(child, path.stem):
            self.assertEqual(
                self.cli("drain-status", "--home", str(self.home)).returncode, 64
            )
        with native.gate_lock(child):
            self.assertEqual(
                self.cli("drain-status", "--home", str(self.home)).returncode, 64
            )
        self.assertTrue(path.with_suffix(".lock").exists())

    @contextmanager
    def counted_verifications(self, native):
        """Count loads of the installer, which happen once per bundle verification."""
        with mock.patch.object(
            native.runpy, "run_path", wraps=native.runpy.run_path
        ) as run_path:
            yield lambda: sum(
                str(call.args[0]).endswith("bin/obsidian-mcp-client-install")
                for call in run_path.call_args_list
            )

    def test_hook_over_many_sessions_verifies_the_bundle_once(self):
        self.configure()
        for number in range(4):
            self.hook(
                "UserPromptSubmit", session_id="live-" + str(number), prompt="Work"
            )
        native = self.load_native()
        with self.counted_verifications(native) as count:
            home, profile = native.load_profile(self.home)
            result = native.hook(
                home,
                profile,
                self.event("UserPromptSubmit", session_id="next", prompt="Work"),
            )
            self.assertIn("obsidian_keeper_save", json.dumps(result))
            self.assertEqual(count(), 1)

    def test_an_installed_release_is_verified_once_across_many_sessions(self):
        prefix = self.directory / "managed-client"
        installed = subprocess.run(
            [
                str(self.bundle / "bin/obsidian-mcp-client-install"),
                "--prefix",
                str(prefix),
                "--bundle",
                str(self.bundle),
                "--release-sha256",
                self.digest,
            ],
            env=self.environment,
            capture_output=True,
            text=True,
        )
        self.assertEqual(installed.returncode, 0, installed.stderr)
        self.bundle = prefix / "current"
        self.configure()
        for number in range(4):
            self.hook(
                "UserPromptSubmit", session_id="live-" + str(number), prompt="Work"
            )
        native = self.load_native()
        self.assertEqual(native.BUNDLE.parent.name, "releases")
        with self.counted_verifications(native) as count:
            home, profile = native.load_profile(self.home)
            result = native.hook(
                home,
                profile,
                self.event("UserPromptSubmit", session_id="next", prompt="Work"),
            )
            self.assertIn("obsidian_keeper_save", json.dumps(result))
            self.assertEqual(count(), 1)

    def test_a_release_digest_that_is_not_text_is_an_invalid_profile(self):
        self.configure()
        path = self.home / "capture-profile.json"
        original = json.loads(path.read_text())
        native = self.load_native()
        for value in (None, [], {}, 1):
            with self.subTest(value=value):
                path.write_text(json.dumps({**original, "releaseSha256": value}))
                with self.assertRaisesRegex(
                    native.NativeError, "PROFILE_INACTIVE_OR_INVALID"
                ):
                    native.load_profile(self.home)

    def test_a_verified_bundle_does_not_vouch_for_another_digest(self):
        self.configure()
        native = self.load_native()
        with self.counted_verifications(native) as count:
            first = native.trusted_bundle(self.digest)
            self.assertEqual(native.trusted_bundle(self.digest), first)
            self.assertEqual(count(), 1)
            for attempt in (2, 3):
                with self.assertRaisesRegex(native.NativeError, "BUNDLE_UNTRUSTED"):
                    native.trusted_bundle("0" * 64)
                self.assertEqual(count(), attempt)

    def begin_note_write(self, native, home, profile, session):
        key = self.session_key(session)
        [path] = (home / "workspaces").glob("*/capture-state/" + key + ".json")
        native.hook(
            home,
            profile,
            self.event(
                "PreToolUse",
                session_id=session,
                tool_name="mcp__obsidian-write__obsidian_keeper_save",
                tool_use_id="write-" + session,
                tool_input=self.session_arguments(path),
            ),
        )
        self.assertEqual(
            json.loads(path.read_bytes())["session_in_flight"], "write-" + session
        )

    def test_retired_workspaces_do_not_consume_active_admission(self):
        self.configure()
        native = self.load_native()
        home, profile = native.load_profile(self.home)
        with mock.patch.object(native, "MAX_DRAIN_SESSIONS", 2):
            for number in range(5):
                root = self.directory / ("workspace-" + str(number))
                root.mkdir()
                session = "workspace-session-" + str(number)
                result = native.hook(
                    home,
                    profile,
                    self.event(
                        "UserPromptSubmit",
                        cwd=str(root),
                        session_id=session,
                        prompt="Work",
                    ),
                )
                self.assertIn("obsidian_keeper_save", json.dumps(result))
                key = self.session_key(session)
                path = next(
                    (home / "workspaces").glob("*/capture-state/" + key + ".json")
                )
                state = json.loads(path.read_text())
                skipped = self.cli(
                    "skip",
                    "--home",
                    str(home),
                    "--session",
                    key,
                    "--turn",
                    state["turn"],
                    "--reason",
                    "no_meaningful_work",
                )
                self.assertEqual(skipped.returncode, 0, skipped.stderr)
                root.rename(root.with_name(root.name + "-retired"))
            drained = native.user_drain_status(home, profile)
            self.assertTrue(drained["quiescent"])
            self.assertTrue(drained["complete"])
            self.assertEqual(drained["workspace_count"], 5)
            self.assertEqual(drained["session_count"], 5)
            for number in range(3):
                result = native.hook(
                    home,
                    profile,
                    self.event(
                        "UserPromptSubmit",
                        session_id="active-" + str(number),
                        prompt="Active work",
                    ),
                )
                self.assertEqual(
                    "DRAIN_SESSION_LIMIT" in json.dumps(result), number == 2
                )
                if number < 2:
                    self.begin_note_write(native, home, profile, "active-" + str(number))
        self.assertFalse(self.drain()["quiescent"])

    @unittest.skipUnless(
        os.environ.get("OBSIDIAN_MCP_TEST_LONG_HISTORY"),
        "optional production-threshold CLI history acceptance",
    )
    def test_cli_accepts_257_retired_workspaces_without_new_parent(self):
        self.configure()
        for number in range(257):
            root = self.directory / ("workspace-" + str(number))
            root.mkdir()
            session = "workspace-session-" + str(number)
            output = self.hook(
                "UserPromptSubmit", cwd=str(root), session_id=session, prompt="Work"
            )
            self.assertIn("obsidian_keeper_save", json.dumps(output), number)
            key = self.session_key(session)
            path = next(
                (self.home / "workspaces").glob("*/capture-state/" + key + ".json")
            )
            state = json.loads(path.read_text())
            skipped = self.cli(
                "skip",
                "--home",
                str(self.home),
                "--session",
                key,
                "--turn",
                state["turn"],
                "--reason",
                "no_meaningful_work",
            )
            self.assertEqual(skipped.returncode, 0, skipped.stderr)
            root.rename(root.with_name(root.name + "-retired"))
        result = self.drain()
        self.assertTrue(result["complete"])
        self.assertTrue(result["quiescent"])
        self.assertEqual(result["workspace_count"], 257)
        self.assertEqual(result["session_count"], 257)

    def configure(self, *extra):
        result = self.cli(
            "attach",
            "--scope",
            "user",
            "--host",
            "claude-plugin",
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

    def drain(self):
        result = self.cli("drain-status", "--home", str(self.home))
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_user_attach_schema_capabilities_and_no_workspace_files(self):
        before = set(self.project.rglob("*"))
        self.configure()
        profile = json.loads((self.home / "capture-profile.json").read_text())
        self.assertEqual(profile["scope"], "user")
        self.assertNotIn("project", profile)
        self.assertNotIn("projectMode", profile)
        self.assertEqual(profile["files"], {})
        status = self.cli("profile-status", "--home", str(self.home))
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertEqual(json.loads(status.stdout)["scope"], "user")
        self.assertIsNone(json.loads(status.stdout).get("project"))
        self.assertNotIn("projectMode", json.loads(status.stdout))
        capabilities = self.cli("capabilities", "--release-sha256", self.digest)
        self.assertEqual(
            json.loads(capabilities.stdout)["captureScopes"],
            {
                "claude-plugin": ["project", "user"],
                "codex": ["project", "user"],
            },
        )
        self.assertTrue(self.drain()["quiescent"])
        self.hook("UserPromptSubmit", prompt="work")
        self.assertEqual(set(self.project.rglob("*")), before)
        for path in self.home.rglob("*"):
            self.assertEqual(
                path.stat().st_mode & 0o777, 0o700 if path.is_dir() else 0o600
            )
        self.assertFalse((self.home / "capture-state/active.json").exists())

    def test_new_workspaces_git_subdirectories_symlinks_and_nongit(self):
        self.configure()
        nested = self.project / "nested"
        nested.mkdir()
        alias = self.directory / "alias"
        alias.symlink_to(nested, target_is_directory=True)
        self.hook("UserPromptSubmit", cwd=str(alias), prompt="first")
        self.hook(
            "UserPromptSubmit",
            cwd=str(self.project),
            session_id="second",
            prompt="second",
        )
        plain = self.directory / "plain"
        plain.mkdir()
        output = self.hook(
            "UserPromptSubmit", cwd=str(plain), session_id="plain", prompt="third"
        )
        self.assertIn("session-only", json.dumps(output))
        children = list((self.home / "workspaces").iterdir())
        self.assertEqual(len(children), 2)
        profiles = [
            json.loads((p / "capture-profile.json").read_text()) for p in children
        ]
        self.assertEqual(
            {p["project"] for p in profiles}, {str(self.project), str(plain)}
        )
        self.assertEqual({p["projectMode"] for p in profiles}, {"git", "directory"})
        status = self.drain()
        self.assertFalse(status["quiescent"])
        self.assertEqual(status["session_count"], 3)
        self.assertEqual(status["workspace_count"], 2)
        self.assertFalse(list(plain.iterdir()))

    def test_session_binding_never_moves_pending_work_to_another_workspace(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="original")
        path = self.state_paths()[0]
        before = path.read_bytes()
        other = self.directory / "other"
        other.mkdir()
        advisory = self.hook("UserPromptSubmit", cwd=str(other), prompt="next")
        self.assertNotIn("decision", advisory)
        self.assertIn("SESSION_WORKSPACE_CHANGED", json.dumps(advisory))
        self.assertNotIn("path missing", json.dumps(advisory))
        self.assertEqual(path.read_bytes(), before)
        shell = self.hook(
            "PreToolUse",
            cwd=str(other),
            tool_name="Bash",
            tool_use_id="safe",
            tool_input={"command": "pwd"},
        )
        self.assertNotIn("permissionDecision", shell.get("hookSpecificOutput", {}))
        denied = self.hook(
            "PreToolUse",
            cwd=str(other),
            tool_name="mcp__obsidian-write__obsidian_keeper_save",
            tool_use_id="unsafe",
            tool_input={},
        )
        self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(len(list((self.home / "workspaces").iterdir())), 1)

    def workspace_key(self, project):
        return hashlib.sha256(
            json.dumps([str(project), "git"], sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()

    def session_state(self, child):
        return (
            child
            / "capture-state"
            / (self.session_key("session-1") + ".json")
        )

    def gate_owner(self, child):
        active = child / "capture-state" / "active.json"
        return json.loads(active.read_bytes())["session"] if active.exists() else None

    def binding(self):
        return json.loads(
            (
                self.home / "bindings" / (self.session_key("session-1") + ".json")
            ).read_bytes()
        )

    def add_worktree(self):
        worktree = self.directory / "managed-worktree"
        self.git("worktree", "add", str(worktree))
        return worktree.resolve()

    def test_managed_worktree_transition_rebinds_and_preserves_pending_capture(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="original")
        path, state, _ = self.pending_commit()
        original_key = self.workspace_key(self.project)
        original_child = self.home / "workspaces" / original_key
        session_key = self.session_key("session-1")
        frozen = json.loads(self.session_state(original_child).read_bytes())
        session = self.session_key("session-1")
        self.assertEqual(self.gate_owner(original_child), session)
        worktree = self.directory / "managed-worktree"
        self.git("worktree", "add", str(worktree))
        output = self.hook("UserPromptSubmit", cwd=str(worktree), prompt="next")
        self.assertNotIn("SESSION_WORKSPACE_CHANGED", json.dumps(output))
        self.assertIn("PREVIOUS_CAPTURE_UNRESOLVED", json.dumps(output))
        worktree_key = self.workspace_key(worktree)
        worktree_child = self.home / "workspaces" / worktree_key
        moved = self.session_state(worktree_child)
        self.assertTrue(moved.exists())
        self.assertFalse(self.session_state(original_child).exists())
        self.assertEqual(self.gate_owner(worktree_child), session)
        self.assertIsNone(self.gate_owner(original_child))
        self.assertFalse((self.home / "rebind-journal" / (session + ".json")).exists())
        record = json.loads(
            (self.home / "bindings" / (session_key + ".json")).read_bytes()
        )
        self.assertEqual(record["project"], str(worktree))
        self.assertEqual(record["workspace"], worktree_key)
        carried = json.loads(moved.read_bytes())
        self.assertEqual(
            carried["session_save"]["idempotency_key"],
            frozen["session_save"]["idempotency_key"],
        )
        self.assertEqual(
            set(carried["commits"]),
            set(frozen["commits"]),
        )
        output = self.hook("UserPromptSubmit", prompt="return")
        self.assertNotIn("SESSION_WORKSPACE_CHANGED", json.dumps(output))
        self.assertIn("PREVIOUS_CAPTURE_UNRESOLVED", json.dumps(output))
        self.assertTrue(self.session_state(original_child).exists())
        self.assertFalse(moved.exists())
        self.assertEqual(self.gate_owner(original_child), session)
        self.assertIsNone(self.gate_owner(worktree_child))
        record = json.loads(
            (self.home / "bindings" / (session_key + ".json")).read_bytes()
        )
        self.assertEqual(record["project"], str(self.project))
        self.assertEqual(record["workspace"], original_key)
        unrelated = self.directory / "unrelated-repository"
        unrelated.mkdir()
        subprocess.run(
            ["git", "-C", str(unrelated), "init"],
            env=self.environment,
            capture_output=True,
            check=True,
        )
        advisory = self.hook("UserPromptSubmit", cwd=str(unrelated), prompt="next")
        self.assertIn("SESSION_WORKSPACE_CHANGED", json.dumps(advisory))
        self.assertEqual(self.binding()["workspace"], original_key)

    def test_managed_worktree_transition_refuses_foreign_pending_evidence(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="original")
        original_key = self.workspace_key(self.project)
        original_child = self.home / "workspaces" / original_key
        session_key = self.session_key("session-1")
        state_path = self.session_state(original_child)
        forged = json.loads(state_path.read_bytes())
        forged["commits"]["f0" * 31 + "aa"] = dict(
            status="pending",
            event=dict(
                schemaVersion=1,
                event="git.commit",
                outcome="success",
                repository=str(self.directory / "unrelated"),
                commit="0" * 40,
            ),
            metadata={},
        )
        state_path.write_text(json.dumps(forged))
        worktree = self.directory / "managed-worktree"
        self.git("worktree", "add", str(worktree))
        advisory = self.hook("UserPromptSubmit", cwd=str(worktree), prompt="next")
        self.assertIn("SESSION_WORKSPACE_CHANGED", json.dumps(advisory))
        self.assertEqual(
            json.loads(state_path.read_bytes()),
            forged,
        )
        record = json.loads(
            (self.home / "bindings" / (session_key + ".json")).read_bytes()
        )
        self.assertEqual(record["project"], str(self.project))
        self.assertFalse(
            (self.home / "workspaces" / self.workspace_key(worktree)).exists()
        )

    def test_managed_worktree_transition_refuses_foreign_destination_gate(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="original")
        self.pending_commit()
        original_child = self.home / "workspaces" / self.workspace_key(self.project)
        before = self.session_state(original_child).read_bytes()
        worktree = self.add_worktree()
        self.hook(
            "UserPromptSubmit", cwd=str(worktree), session_id="session-2", prompt="other"
        )
        worktree_child = self.home / "workspaces" / self.workspace_key(worktree)
        foreign = dict(
            schemaVersion=1,
            session=self.session_key("session-2"),
            reason="commit_capture",
            since=1,
        )
        active = worktree_child / "capture-state" / "active.json"
        active.write_text(json.dumps(foreign))
        os.chmod(active, 0o600)
        advisory = self.hook("UserPromptSubmit", cwd=str(worktree), prompt="next")
        self.assertIn(
            "destination capture gate is held by another session", json.dumps(advisory)
        )
        self.assertEqual(json.loads(active.read_bytes()), foreign)
        self.assertEqual(self.session_state(original_child).read_bytes(), before)
        self.assertFalse(self.session_state(worktree_child).exists())
        self.assertEqual(self.binding()["project"], str(self.project))
        self.assertFalse(any((self.home / "rebind-journal").glob("*.json")))

    def test_retained_capture_moves_between_registered_siblings(self):
        self.configure()
        source = self.add_worktree()
        target = (self.directory / "target-worktree").resolve()
        self.git("worktree", "add", str(target))
        subprocess.run(
            ["git", "-C", str(target), "commit", "--allow-empty", "-m", "Previous work"],
            env=self.environment,
            capture_output=True,
            check=True,
        )
        self.hook("UserPromptSubmit", cwd=str(source), prompt="Work")
        old_child = self.home / "workspaces" / self.workspace_key(source)
        path = self.session_state(old_child)
        hook = self.hook
        with mock.patch.object(
            self, "hook", side_effect=lambda name, **kwargs: hook(name, cwd=str(source), **kwargs)
        ):
            self.save(path)
        self.hook("UserPromptSubmit", session_id="other", prompt="Other")
        index_path = self.home / "archive" / self.session_key("session-1") / "index.json"
        index = json.loads(index_path.read_text())
        self.assertEqual(index["location"], "archive")
        original = index_path.parent / (index["generation"] + ".json")
        frozen = original.read_bytes()
        envelope = json.loads(frozen)
        self.assertEqual(envelope["binding"]["project"], str(source))
        saved = envelope["state"]
        self.assertEqual(saved["disposition"], "saved")

        output = self.hook("SessionStart", cwd=str(target), source="resume")
        self.assertNotIn("SESSION_WORKSPACE_CHANGED", json.dumps(output))
        self.assertEqual(self.binding()["project"], str(target))
        target_child = self.home / "workspaces" / self.workspace_key(target)
        target_state = self.session_state(target_child)
        moved = json.loads(target_state.read_text())
        self.assertNotEqual(moved["git_watch"], saved["git_watch"])
        self.assertEqual(dict(moved, git_watch=saved["git_watch"]), saved)
        self.assertFalse(path.exists())
        report = self.cli("drain-status", "--home", str(self.home))
        self.assertEqual(report.returncode, 0, report.stderr)
        self.assertTrue(json.loads(report.stdout)["complete"])

        self.hook("UserPromptSubmit", session_id="next-other", prompt="Other")
        latest = json.loads(index_path.read_text())
        self.assertEqual(latest["location"], "archive")
        self.assertNotEqual(latest["generation"], index["generation"])
        self.assertEqual(original.read_bytes(), frozen)
        self.git("worktree", "remove", str(source))
        output = self.hook("SessionStart", cwd=str(target), source="resume")
        self.assertNotIn("RETENTION_", json.dumps(output))
        self.assertEqual(self.binding()["project"], str(target))
        self.assertNotIn("archiveWorkspace", self.binding())
        self.assertEqual(json.loads(target_state.read_text()), moved)
        self.transcript.write_text(
            self.transcript.read_text() + '{"type":"user","uuid":"next-sibling-turn"}\n'
        )
        self.hook("UserPromptSubmit", cwd=str(target), prompt="Next")
        new_state = json.loads(target_state.read_text())
        self.assertNotEqual(new_state["turn"], saved["turn"])
        self.assertEqual(new_state["commits"], {})
        self.assertEqual(new_state["snapshots"], {})

    def test_retained_capture_refuses_unrelated_checkout(self):
        self.configure()
        self.terminal_session()
        self.hook("UserPromptSubmit", session_id="other", prompt="Other")
        index_path = self.home / "archive" / self.session_key("session-1") / "index.json"
        frozen = index_path.read_bytes()
        unrelated = self.directory / "unrelated"
        unrelated.mkdir()
        subprocess.run(
            ["git", "-C", str(unrelated), "init"],
            env=self.environment,
            capture_output=True,
            check=True,
        )
        output = self.hook("SessionStart", cwd=str(unrelated), source="resume")
        self.assertIn("SESSION_WORKSPACE_CHANGED", json.dumps(output))
        self.assertEqual(index_path.read_bytes(), frozen)
        self.assertFalse(
            (self.home / "workspaces" / self.workspace_key(unrelated)).exists()
        )

    def test_worktree_move_preserves_unreviewed_source_history(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="Work")
        source_child = self.home / "workspaces" / self.workspace_key(self.project)
        source_state = self.session_state(source_child)
        frozen = source_state.read_bytes()
        worktree = self.add_worktree()
        self.git("commit", "--allow-empty", "-m", "Unreviewed source commit")

        output = self.hook("SessionStart", cwd=str(worktree), source="resume")
        self.assertIn("could not verify checkout history", json.dumps(output))
        self.assertEqual(source_state.read_bytes(), frozen)
        self.assertEqual(self.binding()["project"], str(self.project))
        self.assertFalse(
            (self.home / "workspaces" / self.workspace_key(worktree)).exists()
        )

    def move_after_failed_read(self):
        self.configure()
        self.git("commit", "--allow-empty", "-m", "base")
        log = self.project / ".git/logs/HEAD"
        saved = log.with_name("HEAD.saved")
        log.rename(saved)
        log.mkdir()
        prompt = self.hook("UserPromptSubmit", prompt="Work")
        log.rmdir()
        saved.rename(log)
        self.assertIn(WATCH_NOTICE, json.dumps(prompt))
        self.assertNotIn("ENROLLMENT_PUBLICATION_INVALID", json.dumps(prompt))
        self.assertTrue(self.binding()["enrolled"])
        worktree = self.add_worktree()
        self.git("commit", "--allow-empty", "-m", "out of band")

        moved = self.hook("SessionStart", cwd=str(worktree), source="resume")

        self.assertNotIn("SESSION_WORKSPACE_CHANGED", json.dumps(moved))
        path = self.session_state(
            self.home / "workspaces" / self.workspace_key(worktree)
        )
        return worktree, path

    def test_worktree_move_captures_commit_after_failed_read(self):
        worktree, path = self.move_after_failed_read()
        self.git("-C", str(worktree), "commit", "--allow-empty", "-m", "after move")
        head = self.git("-C", str(worktree), "rev-parse", "HEAD").stdout.strip()

        stopped = self.hook("Stop", cwd=str(worktree), stop_hook_active=True)

        self.assertEqual(json.dumps(stopped).count(WATCH_NOTICE), 1)
        state = json.loads(path.read_text())
        self.assertNotIn("git_watch_unavailable", state)
        self.assertEqual(
            [(item["status"], item["event"]["commit"]) for item in state["commits"].values()],
            [("pending", head)],
        )

    def stop_with_flush(self, native, worktree, flush):
        event = self.event("Stop", cwd=str(worktree), stop_hook_active=True)
        output = io.StringIO()
        argv = [native.__file__, "hook", "--home", str(self.home)]
        with (
            mock.patch.object(native, "input_json", return_value=event),
            mock.patch.object(sys, "argv", argv),
            mock.patch.object(sys, "stdout", output),
            mock.patch.object(output, "flush", flush),
        ):
            self.assertEqual(native.main(), 0)
        self.assertIn(WATCH_NOTICE, output.getvalue())

    def test_watch_ack_defers_while_parent_gate_is_busy(self):
        worktree, path = self.move_after_failed_read()
        native = self.load_native()
        with (self.home / "capture-state/active.lock").open("rb") as gate:
            self.stop_with_flush(
                native, worktree, lambda: fcntl.flock(gate, fcntl.LOCK_EX | fcntl.LOCK_NB)
            )
        self.assertIn("git_watch_unavailable", json.loads(path.read_text()))
        retry = self.hook("Stop", cwd=str(worktree), stop_hook_active=True)
        self.assertIn(WATCH_NOTICE, retry["systemMessage"])
        self.assertNotIn("git_watch_unavailable", json.loads(path.read_text()))

    def skip_for_retention(self, path):
        state = json.loads(path.read_text())
        skipped = self.cli(
            "skip", "--home", str(self.home), "--session", path.stem,
            "--turn", state["turn"], "--reason", "no_meaningful_work",
        )
        self.assertEqual(skipped.returncode, 0, skipped.stderr)
        return state

    def test_watch_ack_does_not_change_state_during_retention(self):
        worktree, path = self.move_after_failed_read()
        self.skip_for_retention(path)
        native = self.load_native()
        home, profile = native.load_profile(self.home)
        prompt = self.event("UserPromptSubmit", session_id="second", prompt="New work")
        write = native.atomic_write

        def interrupt_archive(target, body, **options):
            write(target, body, **options)
            if target.name == "retention-journal.json":
                raise OSError("interrupted after journal publication")

        def begin_retention():
            with mock.patch.object(native, "atomic_write", interrupt_archive):
                native.hook(home, profile, prompt)
            self.assertTrue((home / "retention-journal.json").is_file())

        self.stop_with_flush(native, worktree, begin_retention)
        resumed = self.hook("UserPromptSubmit", session_id="second", prompt="New work")
        self.assertIn("obsidian_keeper_save", json.dumps(resumed))
        self.assertFalse((home / "retention-journal.json").exists())
        self.assertFalse(path.exists())

    def interrupt_pending_warning_ack(self):
        worktree, path = self.move_after_failed_read()
        self.git("-C", str(worktree), "commit", "--allow-empty", "-m", "after move")
        head = self.git("-C", str(worktree), "rev-parse", "HEAD").stdout.strip()
        self.interrupt_hook_after_watch_state(
            path, head, self.event("Stop", cwd=str(worktree), stop_hook_active=True),
            phase="before-ack",
        )
        return worktree, path, head

    def test_rebind_retires_only_the_moved_sessions_warning_staging(self):
        _, path, _ = self.interrupt_pending_warning_ack()
        staged, = self.home.rglob(".watch-ack-*")
        other = staged.with_name(".watch-ack-" + self.session_key("another"))
        other.write_bytes(b"other session")
        queued = json.loads(path.read_text())["commits"]

        self.hook("SessionStart", source="resume")
        self.assertFalse(path.exists())
        self.assertFalse(staged.exists())
        self.assertEqual(other.read_bytes(), b"other session")
        retry = self.hook("Stop", stop_hook_active=True)
        self.assertIn(WATCH_NOTICE, retry["systemMessage"])
        moved, = self.state_paths()
        self.assertEqual(json.loads(moved.read_text())["commits"], queued)

    def test_archive_retires_interrupted_warning_staging(self):
        worktree, path = self.move_after_failed_read()
        state = self.skip_for_retention(path)
        self.interrupt_hook_after_watch_state(
            path, state["git_watch"]["head"],
            self.event("Stop", cwd=str(worktree), stop_hook_active=True), phase="before-ack",
        )
        staged, = self.home.rglob(".watch-ack-*")
        self.hook("UserPromptSubmit", session_id="second", prompt="New work")
        self.assertFalse(path.exists())
        self.assertFalse(staged.exists())
        archived = self.cli("status", "--home", str(self.home), "--session", path.stem)
        self.assertEqual(archived.returncode, 0, archived.stderr)
        self.assertEqual(json.loads(archived.stdout)["turn"], state["turn"])

    def test_interrupted_warning_ack_preserves_pending_commit_and_retry(self):
        worktree, path, head = self.interrupt_pending_warning_ack()
        stop = dict(cwd=str(worktree), stop_hook_active=True)
        queued = json.loads(path.read_text())["commits"]
        pending, = queued.values()
        self.assertEqual((pending["status"], pending["event"]["commit"]), ("pending", head))
        retry = self.hook("Stop", **stop)
        self.assertIn(WATCH_NOTICE, retry.get("systemMessage", ""))
        self.assertEqual(json.loads(path.read_text())["commits"], queued)
        self.assertNotIn(WATCH_NOTICE, json.dumps(self.hook("Stop", **stop)))
        self.assertTrue(self.drain()["complete"])
        self.assertFalse(list(self.home.rglob(".watch-ack-*")))

    def test_interrupted_watch_keeps_the_pending_commit_and_warning(self):
        worktree, path = self.move_after_failed_read()
        self.git("-C", str(worktree), "commit", "--allow-empty", "-m", "after move")
        head = self.git("-C", str(worktree), "rev-parse", "HEAD").stdout.strip()
        stop = dict(cwd=str(worktree), stop_hook_active=True)
        event = dict(self.event("Stop"), **stop)

        self.interrupt_hook_after_watch_state(path, head, event)

        queued = json.loads(path.read_text())["commits"]
        self.assertEqual(
            [(item["status"], item["event"]["commit"]) for item in queued.values()],
            [("pending", head)],
        )
        self.assertEqual(json.dumps(self.hook("Stop", **stop)).count(WATCH_NOTICE), 1)
        self.assertEqual(json.loads(path.read_text())["commits"], queued)
        self.assertNotIn(WATCH_NOTICE, json.dumps(self.hook("Stop", **stop)))

    def test_worktree_move_keeps_a_failed_read_until_it_is_reported(self):
        worktree, path = self.move_after_failed_read()
        stopped = self.hook("Stop", cwd=str(worktree), stop_hook_active=True)
        self.assertEqual(json.dumps(stopped).count(WATCH_NOTICE), 1)
        state = json.loads(path.read_text())
        self.assertIn("git_watch", state)
        self.assertNotIn("git_watch_unavailable", state)

    def test_worktree_move_reports_failed_read_with_retained_prompt_guidance(self):
        worktree, path = self.move_after_failed_read()
        skipped = self.cli(
            "skip",
            "--home",
            str(self.home),
            "--session",
            self.session_key("session-1"),
            "--turn",
            json.loads(path.read_text())["turn"],
            "--reason",
            "no_meaningful_work",
        )
        self.assertEqual(skipped.returncode, 0, skipped.stderr)
        self.git("-C", str(worktree), "commit", "--allow-empty", "-m", "after move")
        head = self.git("-C", str(worktree), "rev-parse", "HEAD").stdout.strip()
        with self.transcript.open("a") as transcript:
            transcript.write(json.dumps(dict(type="user", uuid="next")) + "\n")

        prompt = self.hook("UserPromptSubmit", cwd=str(worktree), prompt="Next")

        state = json.loads(path.read_text())
        [commit] = state["commits"].values()
        self.assertEqual((commit["status"], commit["event"]["commit"]), ("pending", head))
        guidance = prompt["hookSpecificOutput"]["additionalContext"]
        self.assertEqual(guidance.count(WATCH_NOTICE), 1)
        self.assertIn("retained turn unchanged", guidance)
        [arguments] = [
            json.loads(line.removeprefix("Commit capture arguments: "))
            for line in guidance.splitlines()
            if line.startswith("Commit capture arguments: ")
        ]
        self.assertEqual(arguments["skip_if_hash"], head)

    def test_restored_capture_moves_from_primary_to_registered_worktree(self):
        self.configure()
        self.terminal_session()
        self.hook("UserPromptSubmit", session_id="other", prompt="Other")
        self.hook("UserPromptSubmit", session_id="session-1", prompt="Resume in original")
        index_path = self.home / "archive" / self.session_key("session-1") / "index.json"
        self.assertEqual(json.loads(index_path.read_text())["location"], "hot")
        self.assertIn("archiveGeneration", self.binding())
        worktree = self.add_worktree()
        advisory = self.hook("UserPromptSubmit", cwd=str(worktree), prompt="next")
        self.assertNotIn("SESSION_WORKSPACE_CHANGED", json.dumps(advisory))
        self.assertEqual(self.binding()["project"], str(worktree))
        self.assertEqual(self.binding()["archiveWorkspace"], self.workspace_key(self.project))

    def missing_source_worktree(self, *, skip=True, archive=False):
        self.configure()
        worktree = self.add_worktree()
        self.hook("UserPromptSubmit", cwd=str(worktree), prompt="in worktree")
        worktree_key = self.workspace_key(worktree)
        worktree_child = self.home / "workspaces" / worktree_key
        if skip:
            state = json.loads(self.session_state(worktree_child).read_bytes())
            result = self.cli(
                "skip",
                "--home",
                str(self.home),
                "--session",
                self.session_key("session-1"),
                "--turn",
                state["turn"],
                "--reason",
                "no_meaningful_work",
            )
            self.assertEqual(result.returncode, 0, result.stderr)
        if archive:
            self.hook(
                "UserPromptSubmit", cwd=str(worktree), session_id="other", prompt="Other work"
            )
        shutil.rmtree(str(worktree))
        return worktree_key, worktree_child

    def assert_refusal_left_binding(self, worktree_key):
        session = self.session_key("session-1")
        if (self.home / "bindings" / (session + ".json")).exists():
            self.assertEqual(self.binding()["workspace"], worktree_key)
        else:
            index = self.home / "archive" / session / "index.json"
            self.assertEqual(json.loads(index.read_text())["location"], "archive")
        self.assertFalse(
            (self.home / "workspaces" / self.workspace_key(self.project)).exists()
        )

    def test_managed_worktree_transition_reports_missing_source_workspace(self):
        worktree_key, _ = self.missing_source_worktree()
        advisory = self.hook("UserPromptSubmit", cwd=str(self.project), prompt="next")
        self.assertIn(
            "SESSION_WORKSPACE_CHANGED; original workspace path missing",
            json.dumps(advisory),
        )
        self.assertNotIn("with pending evidence", json.dumps(advisory))
        self.assertNotIn("source state unreadable", json.dumps(advisory))
        self.assert_refusal_left_binding(worktree_key)

    def test_missing_source_workspace_reports_open_turn_as_pending(self):
        worktree_key, worktree_child = self.missing_source_worktree(skip=False)
        state_path = self.session_state(worktree_child)
        state = json.loads(state_path.read_bytes())
        state["disposition"] = "open"
        state_path.write_text(json.dumps(state))
        advisory = self.hook("UserPromptSubmit", cwd=str(self.project), prompt="next")
        self.assertIn(
            "SESSION_WORKSPACE_CHANGED; original workspace path missing with pending evidence",
            json.dumps(advisory),
        )
        self.assert_refusal_left_binding(worktree_key)

    def add_missing_source_pending_commit(self, worktree_child):
        state_path = self.session_state(worktree_child)
        state = json.loads(state_path.read_bytes())
        self.assertNotIn(state.get("disposition"), ("open", "pending"))
        state["commits"]["f0" * 31 + "aa"] = dict(
            status="pending",
            event=dict(
                schemaVersion=1,
                event="git.commit",
                outcome="success",
                repository=str(worktree_child),
                commit="0" * 40,
            ),
            metadata={},
        )
        state_path.write_text(json.dumps(state))

    def test_managed_worktree_transition_reports_missing_source_workspace_with_pending_evidence(self):
        worktree_key, worktree_child = self.missing_source_worktree()
        self.add_missing_source_pending_commit(worktree_child)
        advisory = self.hook("UserPromptSubmit", cwd=str(self.project), prompt="next")
        self.assertIn(
            "SESSION_WORKSPACE_CHANGED; original workspace path missing with pending evidence",
            json.dumps(advisory),
        )
        self.assert_refusal_left_binding(worktree_key)

    def test_missing_source_workspace_reports_publication_temporary_as_pending(self):
        worktree_key, worktree_child = self.missing_source_worktree()
        temporary = worktree_child / "capture-state" / ".capture-interrupted"
        temporary.write_text("{}")
        os.chmod(temporary, 0o600)
        advisory = self.hook("UserPromptSubmit", cwd=str(self.project), prompt="next")
        self.assertIn(
            "SESSION_WORKSPACE_CHANGED; original workspace path missing with pending evidence",
            json.dumps(advisory),
        )
        self.assert_refusal_left_binding(worktree_key)

    def test_missing_source_workspace_reports_busy_state_as_busy(self):
        worktree_key, worktree_child = self.missing_source_worktree()
        lock = worktree_child / "capture-state" / (self.session_key("session-1") + ".lock")
        descriptor = os.open(lock, os.O_RDWR)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            advisory = self.hook("UserPromptSubmit", cwd=str(self.project), prompt="next")
        finally:
            os.close(descriptor)
        self.assertIn(
            "SESSION_WORKSPACE_CHANGED; capture state is busy, retry the transition",
            json.dumps(advisory),
        )
        self.assertNotIn("pending evidence", json.dumps(advisory))
        self.assert_refusal_left_binding(worktree_key)

    def test_missing_source_workspace_pretooluse_reports_path_missing(self):
        worktree_key, _ = self.missing_source_worktree()
        advisory = self.hook(
            "PreToolUse",
            cwd=str(self.project),
            tool_name="mcp__obsidian-write__obsidian_keeper_save",
            tool_use_id="pretool-1",
            tool_input={},
        )["hookSpecificOutput"]
        self.assertEqual(advisory["permissionDecision"], "deny")
        self.assertIn(
            "SESSION_WORKSPACE_CHANGED; original workspace path missing",
            advisory["permissionDecisionReason"],
        )
        self.assertNotIn("with pending evidence", advisory["permissionDecisionReason"])
        self.assertNotIn("source state unreadable", advisory["permissionDecisionReason"])
        self.assert_refusal_left_binding(worktree_key)

    def test_missing_source_workspace_pretooluse_reports_open_turn_as_pending(self):
        worktree_key, worktree_child = self.missing_source_worktree(skip=False)
        state_path = self.session_state(worktree_child)
        state = json.loads(state_path.read_bytes())
        state["disposition"] = "open"
        state_path.write_text(json.dumps(state))
        advisory = self.hook(
            "PreToolUse",
            cwd=str(self.project),
            tool_name="mcp__obsidian-write__obsidian_keeper_save",
            tool_use_id="pretool-2",
            tool_input={},
        )["hookSpecificOutput"]
        self.assertEqual(advisory["permissionDecision"], "deny")
        self.assertIn(
            "SESSION_WORKSPACE_CHANGED; original workspace path missing with pending evidence",
            advisory["permissionDecisionReason"],
        )
        self.assert_refusal_left_binding(worktree_key)

    def test_missing_source_workspace_pretooluse_reports_pending_commit(self):
        worktree_key, worktree_child = self.missing_source_worktree()
        self.add_missing_source_pending_commit(worktree_child)
        state_path = self.session_state(worktree_child)
        pending_state = state_path.read_bytes()

        advisory = self.hook(
            "PreToolUse",
            cwd=str(self.project),
            tool_name="mcp__obsidian-write__obsidian_keeper_save",
            tool_use_id="pretool-pending-commit",
            tool_input={},
        )["hookSpecificOutput"]

        self.assertEqual(advisory["permissionDecision"], "deny")
        self.assertIn(
            "SESSION_WORKSPACE_CHANGED; original workspace path missing with pending evidence",
            advisory["permissionDecisionReason"],
        )
        self.assertEqual(state_path.read_bytes(), pending_state)
        self.assert_refusal_left_binding(worktree_key)

    def test_missing_source_workspace_pretooluse_refuses_archived_binding(self):
        worktree_key, worktree_child = self.missing_source_worktree(archive=True)
        session = self.session_key("session-1")
        binding_path = self.home / "bindings" / (session + ".json")
        index_path = self.home / "archive" / session / "index.json"
        index = index_path.read_bytes()
        self.assertEqual(json.loads(index)["location"], "archive")
        self.assertFalse(binding_path.exists())
        self.assertFalse(self.session_state(worktree_child).exists())

        advisory = self.hook(
            "PreToolUse",
            cwd=str(self.project),
            tool_name="mcp__obsidian-write__obsidian_keeper_save",
            tool_use_id="pretool-archived-binding",
            tool_input={},
        )["hookSpecificOutput"]

        self.assertEqual(advisory["permissionDecision"], "deny")
        self.assertIn(
            "SESSION_WORKSPACE_CHANGED; original workspace path missing",
            advisory["permissionDecisionReason"],
        )
        self.assertNotIn("with pending evidence", advisory["permissionDecisionReason"])
        self.assertNotIn("source state unreadable", advisory["permissionDecisionReason"])
        self.assertEqual(index_path.read_bytes(), index)
        self.assertFalse(binding_path.exists())
        self.assertFalse(self.session_state(worktree_child).exists())
        self.assert_refusal_left_binding(worktree_key)

    def test_missing_source_workspace_reports_projectless_binding_as_invalid(self):
        worktree_key, _ = self.missing_source_worktree()
        session = self.session_key("session-1")
        binding_path = self.home / "bindings" / (session + ".json")
        binding = json.loads(binding_path.read_bytes())
        del binding["project"]
        binding_path.write_text(json.dumps(binding))
        advisory = self.hook("UserPromptSubmit", cwd=str(self.project), prompt="next")
        self.assertIn("SESSION_BINDING_INVALID", json.dumps(advisory))
        self.assertNotIn("SESSION_WORKSPACE_CHANGED", json.dumps(advisory))
        self.assert_refusal_left_binding(worktree_key)

    def test_missing_source_workspace_pretooluse_reports_busy_state_as_unavailable(self):
        worktree_key, worktree_child = self.missing_source_worktree()
        lock = worktree_child / "capture-state" / (self.session_key("session-1") + ".lock")
        descriptor = os.open(lock, os.O_RDWR)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            advisory = self.hook(
                "PreToolUse",
                cwd=str(self.project),
                tool_name="Bash",
                tool_use_id="pretool-3",
                tool_input={"command": "echo"},
            )
        finally:
            os.close(descriptor)
        self.assertIn("USER_CAPTURE_UNAVAILABLE (BlockingIOError)", json.dumps(advisory))
        self.assertNotIn("pending evidence", json.dumps(advisory))
        self.assert_refusal_left_binding(worktree_key)

    def test_managed_worktree_transition_refuses_busy_session_state(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="original")
        original_child = self.home / "workspaces" / self.workspace_key(self.project)
        before = self.session_state(original_child).read_bytes()
        worktree = self.add_worktree()
        lock = original_child / "capture-state" / (self.session_key("session-1") + ".lock")
        descriptor = os.open(lock, os.O_RDWR)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            advisory = self.hook(
                "PostToolUse",
                cwd=str(worktree),
                tool_name="Bash",
                tool_use_id="ordinary",
                tool_input={"command": "pwd"},
                tool_response="",
            )
        finally:
            os.close(descriptor)
        self.assertIn("capture state is busy", json.dumps(advisory))
        self.assertEqual(self.session_state(original_child).read_bytes(), before)
        self.assertEqual(self.binding()["project"], str(self.project))

    def test_unregistered_gitfile_is_not_a_managed_worktree(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="original")
        original_child = self.home / "workspaces" / self.workspace_key(self.project)
        before = self.session_state(original_child).read_bytes()
        forged = self.directory / "forged"
        forged.mkdir()
        (forged / ".git").write_text("gitdir: " + str(self.project / ".git") + "\n")
        advisory = self.hook("UserPromptSubmit", cwd=str(forged), prompt="next")
        self.assertIn("SESSION_WORKSPACE_CHANGED", json.dumps(advisory))
        self.assertEqual(self.session_state(original_child).read_bytes(), before)
        self.assertEqual(self.binding()["project"], str(self.project))

    def test_managed_worktree_transition_refuses_carried_snapshots(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="original")
        original_child = self.home / "workspaces" / self.workspace_key(self.project)
        path = self.session_state(original_child)
        state = json.loads(path.read_bytes())
        state["snapshots"] = {"fixture-call": {}}
        path.write_text(json.dumps(state))
        before = path.read_bytes()
        worktree = self.add_worktree()
        advisory = self.hook(
            "PostToolUse",
            cwd=str(worktree),
            tool_name="Bash",
            tool_use_id="ordinary",
            tool_input={"command": "pwd"},
            tool_response="",
        )
        self.assertIn("resolve pending command snapshots", json.dumps(advisory))
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(self.binding()["project"], str(self.project))

    def test_managed_worktree_transition_fails_closed_on_invalid_source_state(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="original")
        original_child = self.home / "workspaces" / self.workspace_key(self.project)
        worktree = self.add_worktree()
        os.chmod(original_child / "capture-state", 0o755)
        try:
            advisory = self.hook(
                "PostToolUse",
                cwd=str(worktree),
                tool_name="Bash",
                tool_use_id="ordinary",
                tool_input={"command": "pwd"},
                tool_response="",
            )
        finally:
            os.chmod(original_child / "capture-state", 0o700)
        self.assertIn("STATE_DIRECTORY_INVALID", json.dumps(advisory))
        self.assertEqual(self.binding()["project"], str(self.project))
        self.assertTrue(self.session_state(original_child).exists())

    def interrupted_rebind(self, fail):
        self.configure()
        self.hook("UserPromptSubmit", prompt="original")
        self.pending_commit()
        worktree = self.add_worktree()
        native = self.load_native()
        home, profile = native.load_profile(self.home)
        targets = dict(
            binding=("atomic_write", lambda path, *a, **k: path.parent.name == "bindings"),
            state=("atomic_write", lambda path, *a, **k: path.parent.name == "capture-state" and "staging" in k),
            cleanup=("clear_session_files", lambda *a, **k: True),
        )
        name, matches = targets[fail]
        original = getattr(native, name)

        def crash(*args, **kwargs):
            if matches(*args, **kwargs):
                if staging := kwargs.get("staging"):
                    staging.touch(mode=0o600)
                    staging.write_bytes(args[1][:23])
                raise OSError("simulated crash")
            return original(*args, **kwargs)

        with mock.patch.object(native, name, crash):
            native.hook(
                home,
                profile,
                self.event("UserPromptSubmit", cwd=str(worktree), prompt="next"),
            )
        session = self.session_key("session-1")
        self.assertTrue((self.home / "rebind-journal" / (session + ".json")).exists())
        return worktree, session

    def test_interrupted_rebind_before_binding_rolls_back_on_next_event(self):
        worktree, session = self.interrupted_rebind("binding")
        original_child = self.home / "workspaces" / self.workspace_key(self.project)
        worktree_child = self.home / "workspaces" / self.workspace_key(worktree)
        self.assertEqual(self.binding()["project"], str(self.project))
        self.assertTrue(self.session_state(worktree_child).exists())
        staging = self.home / "bindings" / (".rebind-" + session)
        self.assertTrue(staging.exists())
        output = self.hook("UserPromptSubmit", prompt="stay")
        self.assertNotIn("USER_CAPTURE_UNAVAILABLE", json.dumps(output))
        self.assertFalse((self.home / "rebind-journal" / (session + ".json")).exists())
        self.assertFalse(self.session_state(worktree_child).exists())
        self.assertFalse(staging.exists())
        self.assertIsNone(self.gate_owner(worktree_child))
        self.assertTrue(self.session_state(original_child).exists())
        self.assertEqual(self.gate_owner(original_child), session)
        self.drain()

    def test_interrupted_rebind_during_state_write_clears_staging(self):
        worktree, session = self.interrupted_rebind("state")
        target_child = self.home / "workspaces" / self.workspace_key(worktree)
        staging = target_child / "capture-state" / (".rebind-" + session)
        self.assertTrue(staging.exists())
        output = self.hook("UserPromptSubmit", cwd=str(worktree), prompt="Retry")
        self.assertNotIn("USER_CAPTURE_UNAVAILABLE", json.dumps(output))
        self.assertEqual(self.binding()["project"], str(worktree))
        self.assertFalse(staging.exists())
        self.drain()

    def test_interrupted_rebind_after_binding_finishes_on_next_event(self):
        worktree, session = self.interrupted_rebind("cleanup")
        original_child = self.home / "workspaces" / self.workspace_key(self.project)
        worktree_child = self.home / "workspaces" / self.workspace_key(worktree)
        self.assertEqual(self.binding()["project"], str(worktree))
        self.assertTrue(self.session_state(original_child).exists())
        temporary = self.home / "rebind-journal" / ".capture-interrupted"
        temporary.touch(mode=0o600)
        status = self.cli("drain-status", "--home", str(self.home))
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertEqual(json.loads(status.stdout)["reason"], "REBIND_JOURNAL_PENDING")
        self.assertTrue(temporary.exists())
        output = self.hook("UserPromptSubmit", cwd=str(worktree), prompt="next")
        self.assertNotIn("USER_CAPTURE_UNAVAILABLE", json.dumps(output))
        self.assertFalse(temporary.exists())
        self.assertFalse((self.home / "rebind-journal" / (session + ".json")).exists())
        self.assertFalse(self.session_state(original_child).exists())
        self.assertIsNone(self.gate_owner(original_child))
        self.assertTrue(self.session_state(worktree_child).exists())
        self.assertEqual(self.gate_owner(worktree_child), session)
        self.drain()

    def test_rebind_gate_rechecked_at_write_time_refuses_foreign_gate(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="original")
        self.pending_commit()
        original_child = self.home / "workspaces" / self.workspace_key(self.project)
        before = self.session_state(original_child).read_bytes()
        worktree = self.add_worktree()
        worktree_child = self.home / "workspaces" / self.workspace_key(worktree)
        foreign = dict(
            schemaVersion=1,
            session=self.session_key("session-2"),
            reason="commit_capture",
            since=1,
        )
        native = self.load_native()
        original_write = native.atomic_write

        def racing_write(path, *args, **kwargs):
            if path.parent.name == "rebind-journal":
                with native.gate_lock(worktree_child) as gate:
                    original_write(gate / native.ACTIVE, json.dumps(foreign).encode())
            return original_write(path, *args, **kwargs)

        home, profile = native.load_profile(self.home)
        with mock.patch.object(native, "atomic_write", racing_write):
            output = native.hook(
                home,
                profile,
                self.event("UserPromptSubmit", cwd=str(worktree), prompt="next"),
            )
        active = worktree_child / "capture-state" / "active.json"
        self.assertIn(
            "destination capture gate is held by another session",
            json.dumps(output),
        )
        self.assertEqual(json.loads(active.read_bytes()), foreign)
        self.assertEqual(self.session_state(original_child).read_bytes(), before)
        self.assertFalse(self.session_state(worktree_child).exists())
        self.assertEqual(self.binding()["project"], str(self.project))
        self.assertFalse(any((self.home / "rebind-journal").glob("*.json")))

    def test_rebind_refuses_when_commit_capture_is_in_flight(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="original")
        path, _, commit = self.pending_commit()
        prepared = self.prepare(path, commit)
        self.assertEqual(prepared.returncode, 0, prepared.stderr)
        arguments = json.loads(prepared.stdout)["arguments"]
        call = ClaudePluginCaptureTest.commit_event(self, arguments, "in-flight-append")
        self.assertEqual(self.hook("PreToolUse", **call), {})
        before = path.read_bytes()
        self.assertEqual(
            json.loads(before)["commits"][commit]["in_flight"], "in-flight-append"
        )
        worktree = self.add_worktree()
        output = self.hook("UserPromptSubmit", cwd=str(worktree), prompt="next")
        self.assertIn(
            "resolve in-flight commit capture before a workspace transition",
            json.dumps(output),
        )
        self.assertEqual(self.binding()["project"], str(self.project))
        self.assertEqual(path.read_bytes(), before)
        worktree_child = self.home / "workspaces" / self.workspace_key(worktree)
        self.assertFalse(self.session_state(worktree_child).exists())

    def test_rebind_refuses_when_commit_capture_is_recovery(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="original")
        path, _, commit = self.pending_commit()
        prepared = self.prepare(path, commit)
        self.assertEqual(prepared.returncode, 0, prepared.stderr)
        arguments = json.loads(prepared.stdout)["arguments"]
        call = ClaudePluginCaptureTest.commit_event(self, arguments, "recovery-append")
        self.assertEqual(self.hook("PreToolUse", **call), {})
        partial = ClaudePluginCaptureTest.commit_receipt(self, arguments)
        partial.update(
            status="partial",
            error_code="PARTIAL",
            recovery={"required": True, "action": "inspect"},
            retryable=True,
        )
        self.hook(
            "PostToolUse",
            **call,
            tool_response={"structuredContent": partial, "isError": True},
        )
        before = path.read_bytes()
        self.assertTrue(
            json.loads(before)["commits"][commit]["recovery"]["recovery"]["required"]
        )
        worktree = self.add_worktree()
        output = self.hook("UserPromptSubmit", cwd=str(worktree), prompt="next")
        self.assertIn(
            "resolve in-flight commit capture before a workspace transition",
            json.dumps(output),
        )
        self.assertEqual(self.binding()["project"], str(self.project))
        self.assertEqual(path.read_bytes(), before)
        worktree_child = self.home / "workspaces" / self.workspace_key(worktree)
        self.assertFalse(self.session_state(worktree_child).exists())

    def test_managed_worktree_transition_refuses_foreign_not_captured_evidence(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="original")
        original_key = self.workspace_key(self.project)
        original_child = self.home / "workspaces" / original_key
        session_key = self.session_key("session-1")
        state_path = self.session_state(original_child)
        forged = json.loads(state_path.read_bytes())
        forged["commits"]["f0" * 31 + "aa"] = dict(
            status="not_captured",
            event=dict(
                schemaVersion=1,
                event="git.commit",
                outcome="success",
                repository=str(self.directory / "unrelated"),
                commit="0" * 40,
            ),
            metadata={},
        )
        state_path.write_text(json.dumps(forged))
        worktree = self.add_worktree()
        advisory = self.hook("UserPromptSubmit", cwd=str(worktree), prompt="next")
        self.assertIn("SESSION_WORKSPACE_CHANGED", json.dumps(advisory))
        self.assertIn("pending evidence belongs to another repository", json.dumps(advisory))
        self.assertEqual(json.loads(state_path.read_bytes()), forged)
        record = json.loads(
            (self.home / "bindings" / (session_key + ".json")).read_bytes()
        )
        self.assertEqual(record["project"], str(self.project))
        self.assertFalse(
            (self.home / "workspaces" / self.workspace_key(worktree)).exists()
        )

    def test_rebind_refuses_when_destination_already_holds_session_state(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="original")
        session_key = self.session_key("session-1")
        worktree = self.add_worktree()
        worktree_key = self.workspace_key(worktree)
        native = self.load_native()
        home, profile = native.load_profile(self.home)
        child = native.provision_child(home, profile, str(worktree), "git")
        orphan = child / "capture-state" / (session_key + ".json")
        (source_state,) = self.state_paths()
        before = source_state.read_bytes()
        orphan.write_bytes(before)
        orphan.chmod(0o600)
        output = self.hook("UserPromptSubmit", cwd=str(worktree), prompt="next")
        self.assertIn("SESSION_WORKSPACE_CHANGED", json.dumps(output))
        self.assertIn(
            "destination already holds state for this session",
            json.dumps(output),
        )
        advisory = output["hookSpecificOutput"]["additionalContext"]
        self.assertIn(f"inspect and back up '{orphan}'", advisory)
        self.assertEqual(orphan.read_bytes(), before)
        self.assertEqual(source_state.read_bytes(), before)
        self.assertEqual(self.binding()["project"], str(self.project))
        orphan.rename(self.directory / "saved-orphan.json")
        output2 = self.hook("UserPromptSubmit", cwd=str(worktree), prompt="next")
        self.assertNotIn("SESSION_WORKSPACE_CHANGED", json.dumps(output2))
        self.assertEqual(self.binding()["project"], str(worktree))
        self.assertEqual(self.binding()["workspace"], worktree_key)
        self.drain()

    def test_invalid_rebind_journal_names_entry_in_hook_and_drain(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="original")
        (state_path,) = self.state_paths()
        before = state_path.read_bytes()
        journal_dir = self.home / "rebind-journal"
        journal_dir.mkdir(mode=0o700, exist_ok=True)
        canonical = self.session_key("session-1") + ".json"
        for filename, contents, mode, expected_name in (
            ("stray\nentry.txt", b"stray", 0o600, r"stray\nentry.txt"),
            (canonical, b"{", 0o600, canonical),
            (canonical, b"{}", 0o644, canonical),
            (".capture-unexpected", None, 0o700, ".capture-unexpected"),
        ):
            with self.subTest(filename=filename, mode=mode):
                entry = journal_dir / filename
                if contents is None:
                    entry.mkdir(mode=mode)
                else:
                    entry.write_bytes(contents)
                    entry.chmod(mode)
                try:
                    status = self.cli("drain-status", "--home", str(self.home))
                    self.assertEqual(status.returncode, 0, status.stderr)
                    data = json.loads(status.stdout)
                    self.assertFalse(data["quiescent"])
                    self.assertFalse(data["complete"])
                    self.assertIn("REBIND_JOURNAL_INVALID", data["reason"])
                    self.assertIn(expected_name, data["reason"])
                    self.assertNotIn("\n", data["reason"])
                    output = self.hook("UserPromptSubmit", prompt="another")
                    advisory = output["hookSpecificOutput"]["additionalContext"]
                    self.assertIn(data["reason"], advisory)
                    self.assertEqual(state_path.read_bytes(), before)
                    if contents is not None:
                        self.assertEqual(entry.read_bytes(), contents)
                finally:
                    if contents is None:
                        entry.rmdir()
                    else:
                        entry.unlink()
        output = self.hook("UserPromptSubmit", prompt="recovered")
        self.assertNotIn("REBIND_JOURNAL_INVALID", json.dumps(output))
        self.drain()

    def test_unresolved_previous_turn_is_retained_and_next_prompt_is_advisory(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="original")
        path = self.state_paths()[0]
        before = path.read_bytes()
        self.transcript.write_text(
            self.transcript.read_text() + '{"type":"user","uuid":"next"}\n'
        )
        output = self.hook("UserPromptSubmit", prompt="new ordinary prompt")
        self.assertNotIn("decision", output)
        self.assertIn("PREVIOUS_CAPTURE_UNRESOLVED", json.dumps(output))
        self.assertEqual(path.read_bytes(), before)
        old = json.loads(before)
        guidance = output["hookSpecificOutput"]["additionalContext"]
        self.assertIn(old["session_save"]["idempotency_key"], guidance)
        self.assertIn("body may summarize work done since", guidance)
        binding = self.home / "bindings" / (path.stem + ".json")
        self.assertTrue(json.loads(binding.read_bytes())["paused"])
        for prompt in ("More meaningful work", "More meaningful work"):
            self.hook("UserPromptSubmit", prompt=prompt)
            self.assertEqual(path.read_bytes(), before)
            self.assertTrue(json.loads(binding.read_bytes())["paused"])
        arguments = self.session_arguments(path)
        call = dict(
            tool_name="mcp__obsidian-write__obsidian_keeper_save",
            tool_use_id="save",
            tool_input=arguments,
        )
        for changes in (
            {"idempotency_key": "other-turn"},
            {"title": "Changed"},
            {"folder_hint": "Other"},
            {"session_link_date": "2000-01-01"},
            {"resolved": False},
            {"body": ""},
        ):
            with self.subTest(changes=changes):
                denied = self.hook(
                    "PreToolUse", **dict(call, tool_input=dict(arguments, **changes))
                )
                self.assertEqual(
                    denied["hookSpecificOutput"]["permissionDecision"], "deny"
                )
                self.assertEqual(path.read_bytes(), before)
        denied = self.hook(
            "PreToolUse",
            **dict(call, tool_name="mcp__obsidian_write__obsidian_keeper_save"),
        )
        self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")
        self.hook("PostToolUse", **call, tool_response={"isError": True})
        self.assertEqual(path.read_bytes(), before)
        for active in (False, True):
            stopped = self.hook("Stop", stop_hook_active=active)
            self.assertEqual(set(stopped), {"systemMessage"})
            self.assertIn("PREVIOUS_CAPTURE_UNRESOLVED", stopped["systemMessage"])
        self.assertFalse(self.drain()["quiescent"])
        self.save(path, call="save")
        saved = json.loads(path.read_bytes())
        self.assertEqual(saved["session_request"], arguments)
        self.assertEqual(saved["turn"], old["turn"])
        self.assertEqual(saved["session_save"], old["session_save"])
        self.assertTrue(self.drain()["quiescent"])
        self.hook("UserPromptSubmit", prompt="new ordinary prompt")
        self.assertNotEqual(json.loads(path.read_text())["turn"], old["turn"])

    def test_children_reuse_commit_engine_and_parent_cli_routes_bound_session(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        path, state, commit = self.pending_commit()
        self.assertEqual(state["commits"][commit]["status"], "pending")
        self.assertEqual(self.prepare(path, commit).returncode, 0)
        status = self.cli("status", "--home", str(self.home), "--session", path.stem)
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertEqual(json.loads(status.stdout)["gate"]["session"], path.stem)
        self.assertFalse((self.home / "capture-state/active.json").exists())
        self.assertFalse(self.drain()["quiescent"])

    def test_tampered_child_or_binding_fails_closed_and_drain_refuses(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        child = self.state_paths()[0].parents[1]
        descriptor = child / "capture-profile.json"
        original = descriptor.read_bytes()
        profile = json.loads(original)
        profile["folder"] = "Other"
        descriptor.write_text(json.dumps(profile))
        result = self.cli("drain-status", "--home", str(self.home))
        self.assertEqual(result.returncode, 64)
        direct = self.cli("profile-status", "--home", str(child))
        self.assertEqual(direct.returncode, 64)
        profile = json.loads(original)
        profile.pop("parentHome")
        descriptor.write_text(json.dumps(profile))
        self.assertEqual(
            self.cli("profile-status", "--home", str(child)).returncode, 64
        )
        descriptor.write_bytes(original)
        binding = self.home / "bindings" / (self.session_key("session-1") + ".json")
        record = json.loads(binding.read_text())
        record["workspace"] = "0" * 64
        binding.write_text(json.dumps(record))
        self.assertEqual(
            self.cli("drain-status", "--home", str(self.home)).returncode, 64
        )
        denied = self.hook(
            "PreToolUse",
            tool_name="mcp__obsidian-write__obsidian_keeper_save",
            tool_use_id="bad",
            tool_input={},
        )
        self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_primitive_tool_input_denies_protected_writes_without_blocking_bash(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        before = self.state_paths()[0].read_bytes()
        for malformed in (None, [], 1, "bad"):
            with self.subTest(malformed=malformed):
                denied = self.hook(
                    "PreToolUse",
                    tool_name="mcp__obsidian-write__obsidian_keeper_save",
                    tool_use_id="bad",
                    tool_input=malformed,
                )
                self.assertEqual(
                    denied["hookSpecificOutput"]["permissionDecision"], "deny"
                )
                shell = self.hook(
                    "PreToolUse",
                    tool_name="Bash",
                    tool_use_id="bad",
                    tool_input=malformed,
                )
                self.assertNotIn(
                    "permissionDecision", shell.get("hookSpecificOutput", {})
                )
        self.assertEqual(self.state_paths()[0].read_bytes(), before)

    def test_user_scope_rejects_project_arguments_and_isolated_create_and_limits_active_work(
        self,
    ):
        rejected = self.cli(
            "attach",
            "--host",
            "claude-plugin",
            "--scope",
            "user",
            "--home",
            str(self.home),
            "--project",
            str(self.project),
            "--folder",
            "Sessions",
            "--release-sha256",
            self.digest,
        )
        self.assertEqual(rejected.returncode, 64)
        self.assertFalse(self.home.exists())
        rejected = self.cli(
            "create",
            "--scope",
            "user",
            "--home",
            str(self.home),
            "--folder",
            "Sessions",
            "--release-sha256",
            self.digest,
        )
        self.assertEqual(rejected.returncode, 64)
        self.assertFalse(self.home.exists())
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        native = self.load_native()
        home, profile = native.load_profile(self.home)
        idle = self.state_paths()[0]
        pending_bytes = idle.read_bytes()
        self.assertEqual(json.loads(pending_bytes)["disposition"], "pending")
        with mock.patch.object(native, "MAX_DRAIN_SESSIONS", 1):
            admitted = native.hook(
                home,
                profile,
                self.event("UserPromptSubmit", session_id="after-idle", prompt="work"),
            )
            self.assertIn("obsidian_keeper_save", json.dumps(admitted))
            self.assertEqual(idle.read_bytes(), pending_bytes)
            self.assertFalse(self.drain()["quiescent"])
            self.begin_note_write(native, home, profile, "after-idle")
            output = native.hook(
                home,
                profile,
                self.event("UserPromptSubmit", session_id="extra", prompt="work"),
            )
        self.assertNotIn("decision", output)
        self.assertIn("DRAIN_SESSION_LIMIT", json.dumps(output))
        self.assertEqual(len(list((self.home / "bindings").iterdir())), 2)

    def test_unresolved_work_without_a_started_write_still_uses_the_budget(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        native = self.load_native()
        home, profile = native.load_profile(self.home)
        [path] = self.state_paths()
        idle = json.loads(path.read_bytes())
        self.assertNotIn("session_in_flight", idle)
        unresolved = {
            "commit snapshot": {
                "snapshots": {"0" * 64: {"call": "commit", "command": "git commit"}}
            },
            "save request": {"session_request": self.session_arguments(path)},
            "outside commit": {
                "outside_commits": {
                    "1" * 64: {"status": "pending", "event": {}, "metadata": {}}
                }
            },
        }
        for name, fields in unresolved.items():
            with self.subTest(name):
                path.write_bytes(json.dumps(dict(idle, **fields)).encode())
                for limit, refused in ((1, True), (2, False)):
                    with mock.patch.object(native, "MAX_DRAIN_SESSIONS", limit):
                        output = native.hook(
                            home,
                            profile,
                            self.event(
                                "UserPromptSubmit",
                                session_id=name.replace(" ", "-"),
                                prompt="work",
                            ),
                        )
                    self.assertEqual(
                        "DRAIN_SESSION_LIMIT" in json.dumps(output), refused
                    )
                    self.assertEqual(
                        "obsidian_keeper_save" in json.dumps(output), not refused
                    )

    def test_missing_enrolled_state_or_unknown_parent_state_is_not_drained(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        path = self.state_paths()[0]
        original = path.read_bytes()
        path.unlink()
        self.assertEqual(
            self.cli("drain-status", "--home", str(self.home)).returncode, 64
        )
        path.write_bytes(original)
        path.chmod(0o600)
        unexpected = self.home / "capture-state" / "unknown.json"
        unexpected.write_text("{}")
        unexpected.chmod(0o600)
        self.assertEqual(
            self.cli("drain-status", "--home", str(self.home)).returncode, 64
        )

    def test_missing_git_uses_session_only_and_commit_writes_refuse(self):
        self.configure()
        native = self.load_native()
        home, profile = native.load_profile(self.home)
        with mock.patch.object(native, "git", side_effect=FileNotFoundError):
            output = native.hook(
                home, profile, self.event("UserPromptSubmit", prompt="work")
            )
            shell = native.hook(
                home,
                profile,
                self.event(
                    "PreToolUse",
                    tool_name="Bash",
                    tool_use_id="ordinary",
                    tool_input={"command": "pwd"},
                ),
            )
            denied = native.hook(
                home,
                profile,
                self.event(
                    "PreToolUse",
                    tool_name="mcp__obsidian-write__obsidian_daily_append",
                    tool_use_id="fake",
                    tool_input={
                        "skip_if_hash": "a" * 40,
                        "idempotency_key": "commit-capture:fake",
                    },
                ),
            )
        self.assertIn("session-only", json.dumps(output))
        path = self.state_paths()[0]
        self.assertEqual(json.loads(path.read_text())["commits"], {})
        self.assertNotIn("permissionDecision", shell.get("hookSpecificOutput", {}))
        self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("DIRECTORY_SESSION_ONLY", json.dumps(denied))

    def test_two_git_workspaces_have_independent_pending_commit_gates(self):
        self.configure()
        other = self.directory / "other-git"
        other.mkdir()
        initialized = subprocess.run(
            ["git", "-C", str(other), "init"],
            env=self.environment,
            text=True,
            capture_output=True,
        )
        self.assertEqual(initialized.returncode, 0, initialized.stderr)
        for session, cwd in (("first", self.project), ("second", other)):
            self.hook(
                "UserPromptSubmit", session_id=session, cwd=str(cwd), prompt="work"
            )
            rewritten = self.hook(
                "PreToolUse",
                session_id=session,
                cwd=str(cwd),
                tool_name="Bash",
                tool_use_id="commit",
                tool_input={"command": "git commit -m fixture"},
            )
            self.assertIn("updatedInput", rewritten["hookSpecificOutput"])
        gates = list((self.home / "workspaces").glob("*/capture-state/active.json"))
        self.assertEqual(len(gates), 2)
        self.assertEqual(
            {json.loads(p.read_text())["session"] for p in gates},
            {self.session_key("first"), self.session_key("second")},
        )
        self.assertFalse((self.home / "capture-state/active.json").exists())
        self.assertFalse(self.drain()["quiescent"])

    def test_unexpected_hook_error_reports_its_class_without_its_text(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        program = """
import json, sys, types
from pathlib import Path
script, profile, event = sys.argv[1:]
module = types.ModuleType("error_fixture")
module.__file__ = script
exec(compile(Path(script).read_text(), script, "exec"), module.__dict__)
def broken(*args, **kwargs):
    raise KeyError("PRIVATE-KEY-DETAIL")
module.engine_hook = broken
home, descriptor = module.load_profile(profile)
print(json.dumps(module.hook(home, descriptor, json.loads(event))))
"""
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                program,
                str(self.bundle / "bin/obsidian-mcp-native"),
                str(self.home),
                json.dumps(self.event("Stop", stop_hook_active=False)),
            ],
            env=self.environment,
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        output = json.loads(result.stdout)
        self.assertEqual(set(output), {"systemMessage"})
        self.assertIn("USER_CAPTURE_UNAVAILABLE (KeyError)", output["systemMessage"])
        self.assertNotIn("PRIVATE-KEY-DETAIL", result.stdout + result.stderr)

    def test_user_engine_errors_pause_prompts_and_preserve_capture_evidence(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        binding = self.home / "bindings" / (self.session_key("session-1") + ".json")
        self.assert_hook_exception_boundaries(
            "engine_hook", "USER_CAPTURE_UNAVAILABLE", binding=binding
        )

    def test_user_hook_contains_early_errors_but_not_base_exceptions(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        self.assert_hook_exception_boundaries(
            "check_user_state", "USER_CAPTURE_UNAVAILABLE"
        )

    def test_corrupt_persisted_state_reports_stable_codes_not_value_error(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        session = self.session_key("session-1")
        command = "git commit -m next"
        for target, code in (
            (self.state_paths()[0], "STATE_INVALID"),
            (self.home / "bindings" / (session + ".json"), "SESSION_BINDING_INVALID"),
        ):
            original = target.read_bytes()
            target.write_bytes(b"not json")
            try:
                denied = self.hook(
                    "PreToolUse",
                    tool_name="Bash",
                    tool_use_id="corrupt-call",
                    tool_input={"command": command},
                )
            finally:
                target.write_bytes(original)
            guidance = self.assert_bash_advisory(denied)
            self.assertEqual(
                guidance,
                "Obsidian capture advisory: "
                + code
                + "; pending state retained, no new capture.\n"
                "The original command may proceed unchanged. "
                "Capture remains unresolved; retained evidence is not a successful capture.",
                repr(target),
            )
            self.assertNotIn("USER_CAPTURE_UNAVAILABLE", json.dumps(denied))
        archive = self.home / "archive"
        archive.mkdir(mode=0o700)
        index = archive / session / "index.json"
        index.parent.mkdir(mode=0o700)
        index.write_text("not json")
        index.chmod(0o600)
        denied = self.hook(
            "PreToolUse",
            tool_name="Bash",
            tool_use_id="corrupt-call",
            tool_input={"command": command},
        )
        guidance = self.assert_bash_advisory(denied)
        self.assertEqual(
            guidance,
            "Obsidian capture advisory: "
            "RETENTION_INDEX_INVALID; pending state retained, no new capture.\n"
            "The original command may proceed unchanged. "
            "Capture remains unresolved; retained evidence is not a successful capture.",
        )
        self.assertNotIn("USER_CAPTURE_UNAVAILABLE", json.dumps(denied))
        shutil.rmtree(archive)
        self.assertEqual(
            self.hook(
                "PreToolUse",
                tool_name="Bash",
                tool_use_id="recover-call",
                tool_input={"command": command},
            )["hookSpecificOutput"].get("permissionDecision", "allow"),
            "allow",
        )

    def test_bound_and_unbound_busy_hooks_do_not_block_prompts_or_unrelated_bash(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        native = self.load_native()
        with native.gate_lock(self.home):
            prompt = self.hook("UserPromptSubmit", prompt="more work")
            self.assertNotIn("decision", prompt)
            shell = self.hook(
                "PreToolUse",
                tool_name="Bash",
                tool_use_id="pwd",
                tool_input={"command": "pwd"},
            )
            self.assertNotIn("permissionDecision", shell.get("hookSpecificOutput", {}))
            self.assertEqual(
                self.cli("drain-status", "--home", str(self.home)).returncode, 64
            )
        (self.home / "bindings" / (self.session_key("session-1") + ".json")).unlink()
        for active in (False, True):
            output = self.hook("Stop", session_id="unbound", stop_hook_active=active)
            self.assertEqual(set(output), {"systemMessage"})
        failure = self.cli(
            "hook",
            "--home",
            str(self.home),
            payload=self.event("StopFailure", session_id="unbound"),
        )
        self.assertEqual(failure.returncode, 0, failure.stderr)
        self.assertEqual(json.loads(failure.stdout or "{}"), {})
        self.assertIn("PROMPT_EVENT_REQUIRED", failure.stderr)
        self.assertEqual(
            self.cli("drain-status", "--home", str(self.home)).returncode, 64
        )

    def test_symlinked_child_and_binding_and_unknown_scopes_refuse(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        binding = self.home / "bindings" / (self.session_key("session-1") + ".json")
        real = self.home / "real-binding"
        binding.rename(real)
        binding.symlink_to(real)
        self.assertEqual(
            self.cli("drain-status", "--home", str(self.home)).returncode, 64
        )
        binding.unlink()
        real.rename(binding)
        child = self.state_paths()[0].parents[1]
        backup = self.home / "real-child"
        child.rename(backup)
        child.symlink_to(backup, target_is_directory=True)
        self.assertEqual(
            self.cli("drain-status", "--home", str(self.home)).returncode, 64
        )
        child.unlink()
        backup.rename(child)
        descriptor = self.home / "capture-profile.json"
        profile = json.loads(descriptor.read_text())
        profile["scope"] = "typo"
        descriptor.write_text(json.dumps(profile))
        self.assertEqual(
            self.cli("profile-status", "--home", str(self.home)).returncode, 64
        )

    @unittest.skipUnless(
        os.environ.get("OBSIDIAN_MCP_TEST_PLUGIN_ROOT"),
        "optional public plugin checkout not supplied",
    )
    def test_user_plugin_handoff_enrolls_new_git_and_nongit_and_drains_receipts(self):
        plugin = Path(os.environ["OBSIDIAN_MCP_TEST_PLUGIN_ROOT"]).resolve(strict=True)
        fixture_home = self.directory / "home"
        fixture_home.mkdir()
        self.environment.update(
            HOME=str(fixture_home),
            XDG_STATE_HOME=str(self.directory / "state"),
            XDG_CONFIG_HOME=str(self.directory / "config"),
            XDG_CACHE_HOME=str(self.directory / "cache"),
        )
        prefix = self.directory / "installed-client"
        installed = subprocess.run(
            [
                str(self.bundle / "bin/obsidian-mcp-client-install"),
                "--prefix",
                str(prefix),
                "--bundle",
                str(self.bundle),
                "--release-sha256",
                self.digest,
            ],
            env=self.environment,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(installed.returncode, 0, installed.stderr)
        self.bundle = prefix / "current"
        self.configure()
        ownership_path = (
            Path(self.environment["XDG_STATE_HOME"])
            / "claude-obsidian/capture-ownership/owner.json"
        )
        self.assertFalse(ownership_path.exists())
        switched = subprocess.run(
            [
                "python3",
                str(plugin / "scripts/lib/capture-owner.py"),
                "handoff",
                "--owner",
                "mcp",
                "--scope",
                "user",
                "--profile",
                str(self.home),
                "--verification",
                "legacy-writers-stopped-and-history-inspected",
            ],
            env=self.environment,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(switched.returncode, 0, switched.stderr)
        ownership = json.loads(ownership_path.read_text())
        self.assertEqual(ownership["default_profile"], str(self.home))
        self.assertEqual(ownership["profiles"], {})
        plain = self.directory / "unregistered-notes"
        plain.mkdir()
        for session, cwd in (
            ("new-git-session", self.project),
            ("new-directory-session", plain),
        ):

            def dispatch(name, **extra):
                result = subprocess.run(
                    ["bash", str(plugin / "scripts/capture-hook.sh"), name],
                    input=json.dumps(
                        self.event(name, session_id=session, cwd=str(cwd), **extra)
                    ),
                    env=self.environment,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                return json.loads(result.stdout or "{}")

            before = set(cwd.rglob("*"))
            prompt = dispatch(
                "UserPromptSubmit", prompt="Capture newly opened workspace"
            )
            self.assertIn(
                "mcp__obsidian-write__obsidian_keeper_save", json.dumps(prompt)
            )
            paths = list(
                (self.home / "workspaces").glob(
                    "*/capture-state/" + self.session_key(session) + ".json"
                )
            )
            self.assertEqual(len(paths), 1)
            path = paths[0]
            self.assertFalse(self.drain()["quiescent"])
            args = self.session_arguments(path)
            plan = json.loads(path.read_text())["session_save"]
            call = dict(
                tool_name="mcp__obsidian-write__obsidian_keeper_save",
                tool_use_id="paired-save",
                tool_input=args,
            )
            self.assertEqual(dispatch("PreToolUse", **call), {})
            receipt = dict(
                status="committed",
                request_id="paired-user-fixture",
                idempotency_key=args["idempotency_key"],
                path=plan["path"],
                affected_paths=[plan["path"], plan["index"], plan["daily"]],
                warnings=[],
                recovery={"required": False, "action": ""},
                error_code=None,
                retryable=False,
            )
            self.assertEqual(
                dispatch("PostToolUse", **call, tool_response=json.dumps(receipt)), {}
            )
            self.assertEqual(json.loads(path.read_text())["disposition"], "saved")
            self.assertEqual(dispatch("Stop", stop_hook_active=False), {})
            self.assertEqual(set(cwd.rglob("*")), before)
        drained = self.drain()
        self.assertTrue(drained["quiescent"])
        self.assertEqual(drained["workspace_count"], 2)
        self.assertEqual(drained["session_count"], 2)
        self.assertEqual(json.loads(ownership_path.read_text()), ownership)

    def corrupt_file(self, path, body=b"not json"):
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        path.write_bytes(body)
        path.chmod(0o600)
        return path

    def test_state_invalid_outage_commit_recovers_through_repair_state(self):
        """A commit made while the state file is unparseable survives the
        supported repair path: the outage window is recorded as an explicit
        not_captured resolution with the observed HEAD, the state is valid
        again, and the HEAD reflog watch resumes from the fresh baseline.
        """
        self.configure()
        self.git("commit", "--allow-empty", "-m", "base")
        self.terminal_session()
        path = next(
            (self.home / "workspaces").glob(
                "*/capture-state/" + self.session_key("session-1") + ".json"
            )
        )
        base_head = self.git("rev-parse", "HEAD").stdout.strip()
        self.corrupt_file(path, b"not json")

        # Drain must name the at-risk window instead of raising.
        at_risk = self.drain()
        self.assertEqual(at_risk["status"], "incomplete")
        self.assertFalse(at_risk["quiescent"])
        self.assertTrue(at_risk["drain_at_risk"])
        self.assertEqual(at_risk["reason"], "STATE_INVALID_AT_RISK")
        self.assertEqual(
            at_risk["at_risk"][0]["session"], self.session_key("session-1")
        )

        # A commit lands during the outage; the state file stays corrupt.
        (self.project / "outage.txt").write_text("outage\n")
        self.git("add", "outage.txt")
        self.git("commit", "--allow-empty", "-m", "outage")
        outage_head = self.git("rev-parse", "HEAD").stdout.strip()
        self.assertNotEqual(outage_head, base_head)

        # The supported repair path rebuilds a minimal valid state and names
        # the outage window as not_captured with the observed HEAD.
        repaired = self.cli(
            "takeover",
            "--repair-state",
            "--home",
            str(self.home),
            "--session",
            self.session_key("session-1"),
            "--verification",
            "command-stopped-and-history-inspected",
        )
        self.assertEqual(repaired.returncode, 0, repaired.stderr)
        outcome = json.loads(repaired.stdout)
        self.assertEqual(outcome["status"], "repaired")
        self.assertEqual(outcome["session"], self.session_key("session-1"))
        self.assertEqual(outcome["observed_head"], outage_head)
        self.assertFalse(outcome["head_unavailable"])
        self.assertFalse(outcome["watch_unavailable"])
        self.assertFalse(outcome["range_known"])
        quarantined = Path(outcome["quarantine"])
        self.assertEqual(quarantined.read_bytes(), b"not json")
        self.assertTrue(path.exists())

        state = json.loads(
            next(
                (self.home / "workspaces").glob(
                    "*/capture-state/" + self.session_key("session-1") + ".json"
                )
            ).read_text()
        )
        self.assertEqual(state["schemaVersion"], 1)
        self.assertEqual(state["session"], self.session_key("session-1"))
        self.assertEqual(state["disposition"], "pending")
        resolutions = state["snapshot_resolutions"]
        self.assertEqual(len(resolutions), 1)
        self.assertEqual(resolutions[0]["status"], "not_captured")
        self.assertEqual(resolutions[0]["observed_head"], outage_head)
        self.assertFalse(resolutions[0]["range_known"])
        self.assertEqual(
            resolutions[0]["verification"], "command-stopped-and-history-inspected"
        )
        self.assertEqual(
            state["git_watch"]["head"], self.git("rev-parse", "HEAD").stdout.strip()
        )
        after = self.drain()
        record, = after["outages"]
        self.assertEqual(record["schemaVersion"], 1)
        self.assertEqual(record["session"], self.session_key("session-1"))
        self.assertEqual(record["project"], str(self.project))
        self.assertEqual(record["observed_head"], outage_head)
        self.assertFalse(record["range_known"])
        self.assertEqual(
            record["verification"], "command-stopped-and-history-inspected"
        )

        # The outage resolution is not drain evidence: only the repaired
        # session's pending turn remains, and the at-risk window is gone.
        self.assertEqual(after["status"], "inspected")
        self.assertFalse(after["quiescent"])
        self.assertNotIn("drain_at_risk", after)
        self.assertNotIn(
            "uncaptured_snapshot_evidence",
            [reason for session in after["sessions"] for reason in session.get("unresolved", [])],
        )

        # A later commit is captured by the resumed watch.
        (self.project / "after.txt").write_text("after\n")
        self.git("add", "after.txt")
        self.git("commit", "--allow-empty", "-m", "after")
        self.hook("UserPromptSubmit", session_id="session-1", prompt="after outage")
        captured = json.loads(
            next(
                (self.home / "workspaces").glob(
                    "*/capture-state/" + self.session_key("session-1") + ".json"
                )
            ).read_text()
        )
        self.assertIn(
            self.git("rev-parse", "HEAD").stdout.strip(),
            [pending["event"].get("commit") for pending in captured["commits"].values()],
        )
        self.assertEqual(quarantined.read_bytes(), b"not json")
        self.assertEqual(self.drain()["outages"], [record])

    def test_repair_state_appends_one_record_per_repair(self):
        self.configure()
        self.git("commit", "--allow-empty", "-m", "base")
        self.terminal_session()
        path = next(
            (self.home / "workspaces").glob(
                "*/capture-state/" + self.session_key("session-1") + ".json"
            )
        )
        self.corrupt_file(path, b"not json")
        self.assertEqual(self.repair(self.session_key("session-1")).returncode, 0)
        path.with_name(path.name + ".invalid").unlink()
        self.corrupt_file(path, b"still not json")
        self.assertEqual(self.repair(self.session_key("session-1")).returncode, 0)

        records = self.drain()["outages"]
        self.assertEqual(len(records), 2)
        self.assertEqual(
            records[1]["observed_head"], self.git("rev-parse", "HEAD").stdout.strip()
        )
        self.assertTrue(all(not record["range_known"] for record in records))

    def test_outage_journal_survives_the_next_prompt_state_reset(self):
        self.configure()
        self.terminal_session()
        path = self.state_paths()[0]
        self.corrupt_file(path)
        repaired = self.repair(path.stem)
        self.assertEqual(repaired.returncode, 0, repaired.stderr)
        self.assertIn("snapshot_resolutions", json.loads(path.read_bytes()))
        path.with_suffix(".json.invalid").unlink()
        records = self.drain()["outages"]
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["session"], path.stem)
        self.assertFalse(records[0]["range_known"])

        self.hook("UserPromptSubmit", session_id="session-1", prompt="next prompt")
        self.assertNotIn("snapshot_resolutions", json.loads(path.read_bytes()))
        self.assertEqual(self.drain()["outages"], records)

    def test_outage_repair_retries_after_interrupted_publication(self):
        self.configure()
        self.git("commit", "--allow-empty", "-m", "base")
        self.terminal_session()
        session = self.session_key("session-1")
        path = next(
            (self.home / "workspaces").glob(
                "*/capture-state/" + session + ".json"
            )
        )
        quarantine = path.with_suffix(".json.invalid")
        gate = path.with_name("active.json")
        program = """
import os, sys, types
from pathlib import Path
script, target, *args = sys.argv[1:]
sys.argv = [script, *args]
module = types.ModuleType("repair_fixture")
module.__file__ = script
exec(compile(Path(script).read_text(), script, "exec"), module.__dict__)
replace = os.replace
def interrupt(source, destination):
    path = Path(destination)
    if str(path) == target or path.parent.name == target:
        os._exit(73)
    if target == "retained-quarantine" and path.name.count(".") == 3 and path.suffix == ".invalid":
        os._exit(73)
    return replace(source, destination)
module.os.replace = interrupt
raise SystemExit(module.main())
"""
        targets = ("outage-journal", "retained-quarantine", str(quarantine), str(path))
        for index, target in enumerate(targets, start=1):
            with self.subTest(publication=Path(target).name):
                payload = f"corrupt state {index}".encode()
                self.corrupt_file(path, payload)
                self.corrupt_file(gate, json.dumps({
                    "schemaVersion": 1,
                    "session": session,
                    "reason": "commit_capture",
                    "since": 1,
                }).encode())
                observed = self.git("rev-parse", "HEAD").stdout.strip()
                interrupted = subprocess.run(
                    [
                        sys.executable, "-c", program,
                        str(self.bundle / "bin/obsidian-mcp-native"), target,
                        "takeover", "--repair-state", "--home", str(self.home),
                        "--session", session, "--verification",
                        "command-stopped-and-history-inspected",
                    ],
                    env=self.environment,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(interrupted.returncode, 73, interrupted.stderr)
                self.assertEqual(path.read_bytes(), payload)
                self.assertEqual(self.drain()["reason"], "STATE_INVALID_AT_RISK")
                self.assertEqual(gate.exists(), target != str(path))
                self.git("commit", "--allow-empty", "-m", f"after interruption {index}")
                if target == "outage-journal":
                    observed = self.git("rev-parse", "HEAD").stdout.strip()
                repaired = self.repair(session)
                self.assertEqual(repaired.returncode, 0, repaired.stderr)
                self.assertEqual(json.loads(repaired.stdout)["observed_head"], observed)
                self.assertEqual(quarantine.read_bytes(), payload)
                self.assertEqual(json.loads(path.read_bytes())["session"], session)
                self.assertFalse(gate.exists())
                records = self.drain()["outages"]
                self.assertEqual(len(records), index)
                self.assertEqual(records[0]["observed_head"], observed)
                self.assertEqual(list(self.home.rglob(".repair-*")), [])
                self.assertEqual(
                    {entry.read_bytes() for entry in path.parent.glob("*.json.invalid")},
                    {f"corrupt state {previous}".encode() for previous in range(1, index + 1)},
                )

    def test_repair_state_refuses_a_valid_state(self):
        self.configure()
        self.git("commit", "--allow-empty", "-m", "base")
        self.terminal_session()
        path = next(
            (self.home / "workspaces").glob(
                "*/capture-state/" + self.session_key("session-1") + ".json"
            )
        )
        before = path.read_bytes()

        refused = self.repair(self.session_key("session-1"))

        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("REPAIR_STATE_NOT_INVALID", refused.stderr)
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse(path.with_name(path.name + ".invalid").exists())

    def test_repaired_state_still_gates_on_a_later_unresolved_recovery(self):
        self.configure()
        self.git("commit", "--allow-empty", "-m", "base")
        self.terminal_session()
        session = self.session_key("session-1")
        path = next(
            (self.home / "workspaces").glob("*/capture-state/" + session + ".json")
        )
        self.corrupt_file(path, b"not json")
        repaired = self.repair(session)
        self.assertEqual(repaired.returncode, 0, repaired.stderr)
        state = json.loads(path.read_text())
        state["session_recovery"] = True
        path.write_text(json.dumps(state))

        output = self.hook("UserPromptSubmit", session_id="session-1", prompt="next")

        self.assertIn("PREVIOUS_CAPTURE_UNRESOLVED", json.dumps(output))
        self.assertTrue(json.loads(path.read_text())["session_recovery"])

    def test_reconcile_enrollment_only_skips_a_corrupt_state(self):
        self.configure()
        self.terminal_session()
        session = self.session_key("session-1")
        binding = self.home / "bindings" / (session + ".json")
        record = json.loads(binding.read_text())
        binding.write_text(json.dumps(dict(record, enrolled=False)))
        native = self.load_native()
        _, profile = native.load_profile(self.home)

        def conflict(*args, **kwargs):
            raise native.NativeError("PUBLICATION_CONFLICT")

        native.validate_initial_state = conflict
        with self.assertRaisesRegex(native.NativeError, "PUBLICATION_CONFLICT"):
            native.reconcile_enrollment(self.home, profile)

        def corrupt(*args, **kwargs):
            raise native.NativeError("STATE_INVALID")

        native.validate_initial_state = corrupt
        native.reconcile_enrollment(self.home, profile)
        self.assertFalse(json.loads(binding.read_text())["enrolled"])

    def test_outage_resolution_alone_does_not_refuse_a_workspace_transition(self):
        native = self.load_native()
        outage = dict(status="not_captured", reason="state_invalid", observed_head=None)
        other = dict(status="not_captured", reason="snapshot_lost")

        self.assertIsNone(
            native.carried_evidence_refusal(
                dict(snapshots={}, commits={}, snapshot_resolutions=[outage]), ()
            )
        )
        self.assertIsNotNone(
            native.carried_evidence_refusal(
                dict(snapshots={}, commits={}, snapshot_resolutions=[outage, other]),
                (),
            )
        )

    def test_missing_enrolled_state_reports_stable_code(self):
        self.configure()
        self.terminal_session()
        path = next(
            (self.home / "workspaces").glob(
                "*/capture-state/" + self.session_key("session-1") + ".json"
            )
        )
        path.unlink()

        # Hooks report the stable code instead of FileNotFoundError or USER_CAPTURE_UNAVAILABLE.
        denied = self.hook("PreToolUse", tool_name="Bash", tool_input={"command": "git status"})
        self.assertIn("ENROLLED_STATE_MISSING", json.dumps(denied))
        self.assertNotIn("USER_CAPTURE_UNAVAILABLE", json.dumps(denied))

        # Drain status reports the stable error code and fails closed.
        drain = self.cli("drain-status", "--home", str(self.home))
        self.assertEqual(drain.returncode, 64)
        self.assertIn("ENROLLED_STATE_MISSING", drain.stderr)

    def test_profile_status_and_status_surface_state_invalid(self):
        self.configure()
        self.terminal_session()
        session_key = self.session_key("session-1")
        path = next(
            (self.home / "workspaces").glob(
                "*/capture-state/" + session_key + ".json"
            )
        )
        self.corrupt_file(path, b"not json")

        # status surfaces state_invalid and the supported repair command
        st = self.cli("status", "--home", str(self.home), "--session", session_key)
        self.assertEqual(st.returncode, 0, st.stderr)
        st_data = json.loads(st.stdout)
        self.assertTrue(st_data.get("state_invalid"))
        self.assertEqual(st_data.get("state_invalid_repair"), REPAIR_STATE_HINT)

        # profile-status surfaces state_invalid
        prof = self.cli("profile-status", "--home", str(self.home))
        self.assertEqual(prof.returncode, 0, prof.stderr)
        prof_data = json.loads(prof.stdout)
        self.assertTrue(prof_data.get("state_invalid"))
        self.assertEqual(prof_data.get("state_invalid_repair"), REPAIR_STATE_HINT)
        self.assertIn(session_key, prof_data.get("at_risk", []))


class CommitRoutesTest(NativeCaptureFixture):
    expected_rewrite_decision = None
    configure = UserCaptureTest.configure
    commit_arguments = ClaudePluginCaptureTest.commit_arguments
    commit_event = ClaudePluginCaptureTest.commit_event
    commit_receipt = ClaudePluginCaptureTest.commit_receipt

    def event(self, name, **extra):
        return ClaudePluginCaptureTest.event(
            self,
            name,
            **dict(session_id=getattr(self, "current_session", "session-1"), **extra),
        )

    def state_paths(self):
        key = self.session_key(getattr(self, "current_session", "session-1"))
        return list((self.home / "workspaces").glob("*/capture-state/" + key + ".json"))

    def setUp(self):
        super().setUp()
        self.transcript = self.directory / "conversation.jsonl"
        self.transcript.write_text('{"type":"system","uuid":"start"}\n')
        self.routes = {
            "business/engine": "Business/engine/commits/{date}-engine.md",
            "business/other": "Business/other/{date}.md",
        }
        self.policy = self.directory / "routes.json"
        self.policy.write_text(json.dumps(self.routes))
        self.policy.chmod(0o600)

    def start(self, routed=True):
        self.git("remote", "add", "origin", "git@github.com:business/engine.git")
        self.configure(*(["--commit-routes", str(self.policy)] if routed else []))
        self.hook("UserPromptSubmit", prompt="work")
        return self.pending_commit()

    def change_snapshot(self, routes):
        paths = [self.home / "capture-profile.json"]
        paths.extend((self.home / "workspaces").glob("*/capture-profile.json"))
        for path in paths:
            profile = json.loads(path.read_text())
            profile["commitRoutes"] = routes
            path.write_text(json.dumps(profile))

    def test_tampered_route_consumer_never_executes_before_bundle_rejection(self):
        self.bundle = Path(shutil.copytree(self.bundle, self.directory / "client"))
        self.policy.write_text("{}")
        self.configure("--commit-routes", str(self.policy))
        valid = self.cli("profile-status", "--home", str(self.home))
        self.assertEqual(valid.returncode, 0, valid.stderr)
        consumer = self.bundle / "bin/obsidian-mcp-capture-commit"
        marker = self.directory / "consumer-executed"
        consumer.write_text(
            consumer.read_text() + f"\nPath({str(marker)!r}).write_text('executed')\n"
        )
        capabilities = self.cli("capabilities", "--release-sha256", self.digest)
        self.assertEqual(capabilities.returncode, 64)
        self.assertIn("BUNDLE_UNTRUSTED", capabilities.stderr)
        self.assertFalse(marker.exists())
        for operation in ("profile-status", "hook"):
            with self.subTest(operation=operation):
                marker.unlink(missing_ok=True)
                rejected = self.cli(
                    operation,
                    "--home",
                    str(self.home),
                    payload=self.event("UserPromptSubmit", prompt="work"),
                )
                self.assertEqual(rejected.returncode, 64)
                self.assertIn("BUNDLE_UNTRUSTED", rejected.stderr)
                self.assertFalse(
                    marker.exists(), operation + " executed tampered consumer"
                )
        marker.unlink(missing_ok=True)
        native = self.load_native()
        profile = json.loads((self.home / "capture-profile.json").read_text())
        with self.assertRaisesRegex(native.NativeError, "BUNDLE_UNTRUSTED"):
            native.commit_routes(profile)
        self.assertFalse(marker.exists())

    def test_tampered_producer_never_executes_during_profile_load(self):
        source = self.bundle
        for host, scope in (
            ("claude-plugin", "project"),
            ("claude-plugin", "user"),
            ("codex", "project"),
        ):
            with self.subTest(host=host, scope=scope):
                directory = self.directory / (host + "-" + scope)
                directory.mkdir()
                self.bundle = Path(shutil.copytree(source, directory / "client"))
                home = directory / "profile"
                configured = self.cli(
                    "create" if host == "codex" else "attach",
                    "--host",
                    host,
                    "--scope",
                    scope,
                    "--home",
                    str(home),
                    "--folder",
                    "Sessions",
                    "--release-sha256",
                    self.digest,
                    *(["--project", str(self.project)] if scope == "project" else []),
                )
                self.assertEqual(configured.returncode, 0, configured.stderr)
                valid = self.cli("profile-status", "--home", str(home))
                self.assertEqual(valid.returncode, 0, valid.stderr)
                producer = self.bundle / "bin/obsidian-mcp-commit-event"
                marker = directory / "producer-executed"
                producer.write_text(
                    producer.read_text()
                    + f"\nPath({str(marker)!r}).write_text('executed')\n"
                )
                rejected = self.cli(
                    "hook",
                    "--home",
                    str(home),
                    payload=self.event(
                        "UserPromptSubmit", prompt="work", turn_id="turn-1"
                    ),
                )
                self.assertEqual(rejected.returncode, 64)
                self.assertIn("BUNDLE_UNTRUSTED", rejected.stderr)
                self.assertFalse(
                    marker.exists(), host + "/" + scope + " executed tampered producer"
                )

    def test_shared_selection_exact_routes_nonmatch_and_canonical_compatibility(self):
        consumer = runpy.run_path(str(self.bundle / "bin/obsidian-mcp-capture-commit"))
        metadata = dict(
            org_repo="business/engine",
            date="2026-10-29",
            hash="a" * 40,
            branch="fixture",
            time="10:30",
        )
        canonical, original = consumer["capture_arguments"](metadata, ["fact"])
        self.assertEqual(
            canonical, "Projects/Development/business/engine/2026-10-29.md"
        )
        self.assertEqual(consumer["capture_target"](metadata, {}), canonical)
        for repo, expected in (
            ("business/engine", "Business/engine/commits/2026-10-29-engine.md"),
            ("business/other", "Business/other/2026-10-29.md"),
            (
                "business/engine-extra",
                "Projects/Development/business/engine-extra/2026-10-29.md",
            ),
        ):
            with self.subTest(repo=repo):
                selected = consumer["capture_target"](
                    dict(metadata, org_repo=repo), self.routes
                )
                self.assertEqual(selected, expected)
        target, routed = consumer["capture_arguments"](
            metadata, ["fact"], routes=self.routes
        )
        self.assertEqual(target, "Business/engine/commits/2026-10-29-engine.md")
        self.assertEqual(routed, dict(original, target_path=target))

    def test_attach_snapshots_once_and_new_roots_inherit_without_enrollment(self):
        self.configure("--commit-routes", str(self.policy))
        self.policy.write_text("invalid changed external policy")
        for name, prefix, suffix in (
            ("engine", "Business/engine/commits/", "-engine.md"),
            ("other", "Business/other/", ".md"),
            ("engine-extra", "Projects/Development/business/engine-extra/", ".md"),
        ):
            self.project = self.directory / name
            self.project.mkdir()
            self.current_session = name
            self.git("init", "-b", "native-fixture")
            self.git(
                "remote", "add", "origin", "git@github.com:business/" + name + ".git"
            )
            self.hook("UserPromptSubmit", prompt="work")
            path, state, commit = self.pending_commit()
            expected = prefix + state["commits"][commit]["metadata"]["date"] + suffix
            prepared = self.prepare(path, commit)
            self.assertEqual(prepared.returncode, 0, prepared.stderr)
            self.assertEqual(
                json.loads(prepared.stdout)["arguments"]["target_path"], expected
            )
        profiles = [
            json.loads(p.read_text())
            for p in (self.home / "workspaces").glob("*/capture-profile.json")
        ]
        self.assertEqual(len(profiles), 3)
        self.assertTrue(all(p["commitRoutes"] == self.routes for p in profiles))
        self.assertNotIn(
            str(self.policy), (self.home / "capture-profile.json").read_text()
        )

    def test_empty_map_readonly_file_preserves_canonical_target(self):
        self.policy.write_text("{}")
        self.policy.chmod(0o400)
        path, state, commit = self.start()
        expected = (
            "Projects/Development/business/engine/"
            + state["commits"][commit]["metadata"]["date"]
            + ".md"
        )
        self.assertEqual(state["commits"][commit]["capture_path"], expected)
        prepared = self.prepare(path, commit)
        self.assertEqual(prepared.returncode, 0, prepared.stderr)
        self.assertEqual(
            json.loads(prepared.stdout)["arguments"]["target_path"], expected
        )

    def test_observation_freezes_before_context_and_retry_preserves_same_key_body(self):
        path, state, commit = self.start()
        pending = state["commits"][commit]
        expected = (
            "Business/engine/commits/" + pending["metadata"]["date"] + "-engine.md"
        )
        self.assertEqual(pending["capture_path"], expected)
        self.assertNotIn("native_arguments", pending)
        self.change_snapshot({"business/engine": "Changed/{date}.md"})
        arguments = self.commit_arguments(path, ["Original fact"])
        self.assertEqual(arguments["target_path"], expected)
        event = self.commit_event(arguments)
        self.assertEqual(self.hook("PreToolUse", **event), {})
        denied = self.hook(
            "PreToolUse",
            **self.commit_event(
                dict(arguments, content=arguments["content"] + "\n- Changed fact")
            ),
        )
        self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")
        self.hook("PostToolUseFailure", **event, error="fixture failure")
        pending = json.loads(path.read_text())["commits"][commit]
        retry = self.cli(
            "retry",
            "--home",
            str(self.home),
            "--session",
            path.stem,
            "--commit",
            commit,
            "--payload-sha256",
            pending["payload_digest"],
            "--verification",
            "authoritative-path-inspected",
        )
        self.assertEqual(retry.returncode, 0, retry.stderr)
        self.assertEqual(json.loads(retry.stdout)["arguments"], arguments)
        event = self.commit_event(arguments, "reviewed")
        self.assertEqual(self.hook("PreToolUse", **event), {})
        self.hook("PostToolUse", **event, tool_response=self.commit_receipt(arguments))
        self.assertEqual(
            json.loads(path.read_text())["commits"][commit]["status"], "committed"
        )

    def test_executor_observation_survives_policy_change_before_post_hook(self):
        self.git("remote", "add", "origin", "git@github.com:business/engine.git")
        self.configure("--commit-routes", str(self.policy))
        self.hook("UserPromptSubmit", prompt="work")
        args = dict(
            tool_name="Bash",
            tool_use_id="commit-call",
            tool_input={"command": "git commit -m fixture"},
        )
        rewritten = self.hook("PreToolUse", **args)
        (self.project / "file.txt").write_text("fixture\n")
        self.git("add", "file.txt")
        executed = self.execute_rewritten(rewritten)
        self.assertEqual(executed.returncode, 0, executed.stderr)
        self.change_snapshot({"business/engine": "Changed/{date}.md"})
        self.hook("PostToolUse", **args, tool_response=executed.stdout)
        path = self.state_paths()[0]
        pending = next(iter(json.loads(path.read_text())["commits"].values()))
        self.assertEqual(
            pending["capture_path"],
            "Business/engine/commits/" + pending["metadata"]["date"] + "-engine.md",
        )

    def test_legacy_unprepared_conflicting_policy_requires_reconciliation(self):
        path, state, commit = self.start(routed=False)
        state["commits"][commit].pop("capture_path", None)
        path.write_text(json.dumps(state))
        self.change_snapshot(self.routes)
        before = path.read_bytes()
        result = self.prepare(path, commit)
        self.assertEqual(result.returncode, 64)
        self.assertIn("COMMIT_ROUTE_RECONCILIATION_REQUIRED", result.stderr)
        self.assertEqual(path.read_bytes(), before)
        advisory = self.hook("SessionStart", source="resume")
        self.assertIn("COMMIT_ROUTE_RECONCILIATION_REQUIRED", json.dumps(advisory))
        self.assertNotIn("Commit capture arguments:", json.dumps(advisory))
        self.change_snapshot({})
        prepared = self.prepare(path, commit)
        self.assertEqual(prepared.returncode, 0, prepared.stderr)
        self.assertTrue(
            json.loads(prepared.stdout)["arguments"]["target_path"].startswith(
                "Projects/Development/business/engine/"
            )
        )

    def test_legacy_prepared_exact_arguments_survive_changed_policy(self):
        path, state, commit = self.start(routed=False)
        first = self.prepare(path, commit)
        self.assertEqual(first.returncode, 0, first.stderr)
        original = json.loads(first.stdout)
        state = json.loads(path.read_text())
        state["commits"][commit]["path"] = "Historical/exact.md"
        state["commits"][commit]["native_arguments"][
            "target_path"
        ] = "Historical/exact.md"
        path.write_text(json.dumps(state))
        self.change_snapshot(self.routes)
        again = self.prepare(path, commit)
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(
            json.loads(again.stdout),
            dict(
                original,
                arguments=dict(
                    original["arguments"], target_path="Historical/exact.md"
                ),
            ),
        )

    def test_invalid_policy_fails_before_any_attach_mutation(self):
        cases = [
            "[]",
            "null",
            "",
            '{"business/engine":"A/{date}.md","business/engine":"B/{date}.md"}',
            '{"business/engine":1}',
            '{"business/*":"A/{date}.md"}',
            '{"business//engine":"A/{date}.md"}',
            '{"business/engine":"../{date}.md"}',
            '{"business/engine":"/A/{date}.md"}',
            '{"business/engine":"A//{date}.md"}',
            '{"business/engine":"A/{repo}.md"}',
            '{"business/engine":"A/{date.__class__}.md"}',
            '{"business/engine":"A/{date:10}.md"}',
            '{"business/engine":"C:/{date}.md"}',
            '{"business/engine":" A/{date}.md"}',
            '{"business/engine":"A/./{date}.md"}',
            '{"business/engine":"A/{date}.txt"}',
            '{"business/engine":"A/.md"}',
            '{"business/engine":"A/\\u0000{date}.md"}',
            '{"business/engine":"A/\\\\{date}.md"}',
            '{"business/engine":"A/\\ud800{date}.md"}',
            " " * 65537,
            "{bad json",
            json.dumps({"business/engine": "a" * 1024 + ".md"}),
            json.dumps({"business/repo" + str(i): "A/{date}.md" for i in range(129)}),
        ]
        for raw in cases:
            with self.subTest(raw=raw[:90]):
                self.policy.write_text(raw)
                self.assert_attach_rejected(self.policy)
        self.policy.write_text(json.dumps(self.routes))
        for mode in (0o644, 0o660):
            self.policy.chmod(mode)
            self.assert_attach_rejected(self.policy)
        self.policy.chmod(0o600)
        alias = self.directory / "alias.json"
        alias.symlink_to(self.policy)
        self.assert_attach_rejected(alias)
        alias.unlink()
        os.link(self.policy, alias)
        self.assert_attach_rejected(self.policy)
        alias.unlink()
        self.assert_attach_rejected(self.directory)
        self.assert_attach_rejected(self.directory / "missing.json")
        parent_alias = self.directory / "linked-parent"
        parent_alias.symlink_to(self.directory, target_is_directory=True)
        self.assert_attach_rejected(parent_alias / "routes.json")
        fifo = self.directory / "routes.fifo"
        os.mkfifo(fifo, 0o600)
        self.assert_attach_rejected(fifo)

    def test_route_file_requires_invoking_owner(self):
        consumer = runpy.run_path(str(self.bundle / "bin/obsidian-mcp-capture-commit"))
        with mock.patch.object(consumer["os"], "getuid", return_value=os.getuid() + 1):
            with self.assertRaises(consumer["CaptureError"]):
                consumer["read_commit_routes"](str(self.policy))

    def assert_attach_rejected(self, policy):
        result = self.cli(
            "attach",
            "--scope",
            "user",
            "--host",
            "claude-plugin",
            "--home",
            str(self.home),
            "--folder",
            "Sessions",
            "--release-sha256",
            self.digest,
            "--commit-routes",
            str(policy),
        )
        self.assertEqual(result.returncode, 64, result.stdout)
        self.assertFalse(self.home.exists())

    def test_route_flag_rejected_for_unsupported_operations(self):
        for operation in ("create", "capabilities", "run", "profile-status"):
            result = self.cli(
                operation,
                "--commit-routes",
                str(self.policy),
                "--home",
                str(self.home),
                "--project",
                str(self.project),
                "--folder",
                "Sessions",
                "--release-sha256",
                self.digest,
            )
            self.assertEqual(result.returncode, 64)
            self.assertFalse(self.home.exists())


class CaptureShellParserTest(NativeCaptureFixture):
    def native(self):
        if not hasattr(self, "native_module"):
            self.native_module = self.load_native()
        return self.native_module

    def analyze(self, command):
        return self.native().analyze_shell_command(command)

    def assert_rejected(self, command, fragment):
        reply = self.native().helper_parse(command)
        self.assertIn(reply["status"], ("deny", "unsupported"), repr(command))
        self.assertEqual(reply["reason_code"], fragment, repr(command))

    def stub_helper(self, body):
        path = Path(tempfile.mkdtemp(dir=self.temp.name)) / "stub-helper"
        path.write_text("#!/bin/sh\n" + body + "\n")
        path.chmod(0o755)
        module = self.native()
        original = module.helper_path_override
        module.helper_path_override = str(path)
        self.addCleanup(setattr, module, "helper_path_override", original)

    def test_heredoc_variants_analyze_without_commits(self):
        for command in (
            "cat <<'EOF'\nit's fine\nEOF\n",
            "cat <<EOF\nplain body\nEOF\n",
            "cat <<E\"F\"OO\nhello\nEFOO\necho z",
            "cat <<-BEGIN\n\t\tdata\n\tBEGIN\necho done",
            "cat <<A <<B\none\nA\ntwo\nB\necho next",
            "# git commit\necho hi\n",
        ):
            self.assertEqual(self.analyze(command)["kind"], None, repr(command))
        self.assertEqual(self.parse_shell_words("cat <<'EOF'\nit's fine\nEOF\n"), [])

    def test_backslash_delimiter_fails_closed_under_the_pinned_parser(self):
        self.assert_rejected("cat <<E\\\\OO\nhello\nEOO\necho z", "PARSE_INVALID")

    def parse_shell_words(self, command):
        return self.native().parse_shell_script(command)

    def test_substitution_interiors_are_swept_consistently(self):
        for command in (
            "echo \"$(git commit -m x)\"",
            "cat <<EOF\n$(git commit -m x)\nEOF\n",
            "echo `git commit -m x`",
        ):
            analysis = self.analyze(command)
            self.assertEqual(analysis["kind"], "detected", repr(command))
        analysis = self.analyze("'git' commit -m x")
        self.assertEqual(analysis["kind"], "simple")
        self.assertEqual(analysis["words"], ["git", "commit", "-m", "x"])
        analysis = self.analyze("cat <<'EOF'\n$(git commit -m x)\nEOF\n")
        self.assertEqual(analysis["kind"], None)

    def test_unknown_or_ambiguous_syntax_fails_closed(self):
        for command, fragment in (
            ("cat <<'EOF'\nmissing\n", "PARSE_INVALID"),
            ("cat <<EOF\nmissing final line", "PARSE_INVALID"),
            ("cat <<EOF", "PARSE_INVALID"),
            ("cat <<E$X\nbody\nEOF\n", "PARSE_INVALID"),
            ("cat <<'EOF", "PARSE_INVALID"),
            ("echo 'open", "PARSE_INVALID"),
            ("echo \"open", "PARSE_INVALID"),
            ("x=$(( git ))", "ARITHMETIC_UNSUPPORTED"),
            ("git commit -m $\'x\'", "QUOTING_UNSUPPORTED"),
            ("g?t commit -m x", "DYNAMIC_COMMAND_NAME"),
            ("git \"${verb}\" -m x", "GIT_DYNAMIC_INVOCATION"),
        ):
            self.assert_rejected(command, fragment)

    def test_rejected_commit_text_is_denied_and_other_rejections_allowed(self):
        module = self.native()
        for command in (
            "git commit -m $\'x\'",
            "git commit -m {a,b}",
            "g\"i\"t c\\ommit -m $\'x\'",
            "git com\\\nmit -m {a,b}",
            "command git commit -m x",
            "bash -c \'git commit -m x\'",
            "cat <<\'EOF\ngit commit\n",
        ):
            with self.assertRaises(module.ShellParseError):
                self.analyze(command)
        for command in (
            "echo $\'digit committed\'",
            "cat <<\'EOF\nbody\n",
            "bash scripts/test.sh",
            "bash .git/hooks/pre-commit",
            "sh scripts/git-commit-check.sh",
            "git log --grep=commit -n $((1+1))",
        ):
            self.assertEqual(self.analyze(command)["kind"], None, repr(command))

    def test_dynamic_and_commented_commits_are_detected_not_simple(self):
        for command in (
            "git commit -m \"$MSG\"",
            "git commit -m \"$(cat <<\'EOF\'\nit\'s fine\nEOF\n)\"",
            "git commit -F - <<\'EOF\'\nit\'s fine\nEOF\n",
            "git commit -m *",
            "git -C ~/repo commit -m x",
            "git commit -m x # --amend",
            "git commit -m x # it\'s",
            "git commit -m a[\"b\"]",
            "git commit -m a=~/x",
        ):
            self.assertEqual(self.analyze(command)["kind"], "detected", repr(command))
        analysis = self.analyze("git commit -m \"fix #12\"")
        self.assertEqual(analysis["kind"], "simple")
        self.assertEqual(analysis["words"], ["git", "commit", "-m", "fix #12"])

    def test_simple_shape_cross_check_rejects_a_split_subcommand(self):
        with self.assertRaises(self.native().ShellParseError) as raised:
            self.analyze("git com\\\nmit -m x")
        self.assertIn("helper shape", str(raised.exception))

    def test_invalid_helper_outcomes_fail_closed_only_for_commit_text(self):
        schema = "{\"schema\":\"shell-capture-parser@1\""
        module = self.native()
        for body, fragment in (
            ("exit 3", "helper failed"),
            ("head -c 5000 /dev/zero", "helper failed"),
            ("echo not-json", "protocol invalid"),
            ("echo null", "protocol invalid"),
            ("echo \'[]\'", "protocol invalid"),
            ("echo \'\"x\"\'", "protocol invalid"),
            ("echo \'{\"schema\":\"other\",\"status\":\"analyze\"}\'", "protocol invalid"),
            (f"echo \'{schema},\"status\":\"maybe\"}}\'", "protocol invalid"),
            (
                f"echo \'{schema},\"status\":\"analyze\",\"flags\":\"GIT_COMMIT_SIMPLE\"}}\'",
                "protocol invalid",
            ),
        ):
            self.stub_helper(body)
            with self.assertRaises(module.ShellParseError) as raised:
                self.analyze("git commit -m x")
            self.assertIn(fragment, str(raised.exception), body)
            self.assertEqual(self.analyze("pwd")["kind"], None, body)

    def test_helper_timeout_fails_closed_only_for_commit_text(self):
        module = self.native()
        self.stub_helper("exec sleep 30")
        with mock.patch.object(module, "HELPER_TIMEOUT_SECONDS", 0.2):
            with self.assertRaises(module.ShellParseError) as raised:
                self.analyze("git commit -m x")
            self.assertIn("timed out", str(raised.exception))
            self.assertEqual(self.analyze("pwd")["kind"], None)

    def test_helper_artifact_requires_a_matching_inventory_entry(self):
        module = self.native()
        original_bundle = module.BUNDLE
        self.addCleanup(setattr, module, "BUNDLE", original_bundle)
        bundle = Path(tempfile.mkdtemp(dir=self.temp.name)).resolve()
        module.BUNDLE = bundle
        system = module.platformlib.system().lower()
        machine = module.platformlib.machine().lower()
        machine = {"x86_64": "amd64", "aarch64": "arm64"}.get(machine, machine)
        relative = f"vendor/shell-capture-parser/shell-capture-parser-{system}-{machine}"
        artifact = bundle / relative
        artifact.parent.mkdir(parents=True)
        contents = b"#!/bin/sh\nexit 3\n"
        artifact.write_bytes(contents)
        artifact.chmod(0o755)
        good = dict(
            path=relative,
            mode=0o755,
            size=len(contents),
            sha256=hashlib.sha256(contents).hexdigest(),
        )

        def inventory(*entries):
            (bundle / "release.json").write_text(json.dumps({"files": list(entries)}))

        inventory(good)
        self.assertEqual(module.helper_artifact_path(), artifact)
        for entries, fragment in (
            ((), "missing from release inventory"),
            (
                ({key: value for key, value in good.items() if key != "mode"},),
                "inventory entry missing mode",
            ),
            (({**good, "mode": 0o700},), "private plain file"),
            (({**good, "size": 1},), "size does not match"),
            (({**good, "sha256": "0" * 64},), "sha256 does not match"),
        ):
            inventory(*entries)
            with self.assertRaises(module.ShellParseError) as raised:
                module.helper_artifact_path()
            self.assertIn(fragment, str(raised.exception))
        inventory(good)
        link = artifact.with_name("second-link")
        link.hardlink_to(artifact)
        with self.assertRaises(module.ShellParseError) as raised:
            module.helper_artifact_path()
        self.assertIn("private plain file", str(raised.exception))
        link.unlink()
        (bundle / "release.json").write_text("not json")
        with self.assertRaises(module.ShellParseError) as raised:
            module.helper_parse("git commit -m x")
        self.assertIn("helper unavailable", str(raised.exception))
        (bundle / "release.json").unlink()
        with self.assertRaises(module.ShellParseError) as raised:
            module.helper_parse("git commit -m x")
        self.assertIn("helper unavailable", str(raised.exception))

    def test_deep_nesting_is_bounded(self):
        deep = "echo " + "$(" * 40 + "hi" + ")" * 40
        self.assert_rejected(deep, "AST_LIMIT_EXCEEDED")

    def test_shell_commit_revalidation_paths(self):
        module = self.native()
        self.assertEqual(
            module.shell_commit("cat <<'EOF'\nit's\nEOF\n", self.project, self.project),
            None,
        )
        self.assertEqual(
            module.shell_commit(
                "git commit -m \"it's fine\"", str(self.project), self.project
            ),
            self.project.resolve(),
        )
        with self.assertRaises(module.ShellParseError) as raised:
            module.shell_commit(
                "cat <<'EOF'\ngit commit\n", self.project, self.project
            )
        self.assertIn("PARSE_INVALID", str(raised.exception))
        for command in (
            "git commit -m msg <<'EOF'\nx\nEOF\n",
            "cat <<EOF\n$(git commit -m x)\nEOF\n",
            "echo \"$(git commit -m x)\"",
        ):
            with self.assertRaises(module.NativeError) as raised:
                module.shell_commit(command, self.project, self.project)
            self.assertIn(
                "unsupported commit command", str(raised.exception), repr(command)
            )
        for command in (
            "git commit -m \"foo\x00bar\"",
            "git commit -m \"foo\x01bar\"",
            "git commit -m \"foo\tbar\"",
            "git commit -m \"foo\x1fbar\"",
            "git commit -m \"foo\x7fbar\"",
        ):
            with self.assertRaises(module.NativeError) as raised:
                module.shell_commit(command, self.project, self.project)
            self.assertEqual(
                str(raised.exception),
                "unsupported commit command; contains control characters",
                repr(command),
            )

    def test_needs_validation_matches_helper_outcome(self):
        module = self.native()
        for command, validated in (
            ("pwd", False),
            ("cat <<'EOF'\nit's fine\nEOF\n", False),
            ("git commit -m x", True),
            ("''git commit -m x", True),
            ("cat <<'EOF'\nx\n", False),
            ("cat <<EOF\nmissing\n", False),
            ("cat <<'EOF'\ngit commit\n", True),
            ("bash scripts/test.sh", False),
            ("git show HEAD@{1}", False),
            ("cat <<EOF\n$(git commit -m x)\nEOF\n", True),
            ("cat <<'EOF'\n$(git commit -m x)\nEOF\n", False),
        ):
            self.assertEqual(
                module.capture_pretool_needs_validation(
                    dict(
                        hook_event_name="PreToolUse",
                        tool_name="Bash",
                        tool_input={"command": command},
                    )
                ),
                validated,
                repr(command),
            )

    def test_helper_failure_fails_closed_before_validation(self):
        module = self.native()
        original = module.helper_path_override
        module.helper_path_override = "/nonexistent/shell-capture-parser"
        try:
            with self.assertRaises(module.ShellParseError) as raised:
                self.analyze("git commit -m x")
            self.assertIn("helper unavailable", str(raised.exception))
            self.assertTrue(
                module.capture_pretool_needs_validation(
                    dict(
                        hook_event_name="PreToolUse",
                        tool_name="Bash",
                        tool_input={"command": "git commit -m x"},
                    )
                )
            )
            self.assertEqual(self.analyze("ls")["kind"], None)
            self.assertFalse(
                module.capture_pretool_needs_validation(
                    dict(
                        hook_event_name="PreToolUse",
                        tool_name="Bash",
                        tool_input={"command": "ls"},
                    )
                )
            )
        finally:
            module.helper_path_override = original

    def test_hook_allows_ordinary_commands_the_helper_rejects(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        for command in (
            "bash scripts/test.sh",
            "source venv/bin/activate && pytest",
            "command -v jq",
            "env FOO=1 node x.js",
            "[ -f x ] && echo y",
            "echo {a,b}",
            "for i in {1..3}; do echo $i; done",
            "find . -name x -exec ls {} \\;",
            "git show HEAD@{1}",
            "git stash apply stash@{0}",
            "gh api repos/{owner}/{repo}/pulls",
            "npm test &>/dev/null",
            "cat <<< hi",
            "x=$((1+1))",
            "echo $'a'",
            "arr=(a b)",
            "foo() { ls; }; foo",
            "git diff \"$BASE\"",
            "git add *.py",
            "git -C ~/repo status",
            "echo 'open",
            " && ".join(["true"] * 40),
        ):
            result = self.hook(
                "PreToolUse",
                tool_name="Bash",
                tool_use_id="ordinary-call",
                tool_input={"command": command},
            )
            self.assertEqual(result, {}, repr(command))

    def test_hook_runs_unwrapped_commit_forms_under_reflog_capture(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        for command in (
            "git commit -m \"$MSG\"",
            "git commit -m \"$(cat <<'EOF'\nit's fine\nEOF\n)\"",
            "git commit -F - <<'EOF'\nit's fine\nEOF\n",
            "git commit -m x # --amend",
            "git commit -m x # it's",
        ):
            result = self.hook(
                "PreToolUse",
                tool_name="Bash",
                tool_use_id="unwrapped-call",
                tool_input={"command": command},
            )
            specific = result["hookSpecificOutput"]
            self.assertNotIn("permissionDecision", specific, repr(command))
            self.assertNotIn("updatedInput", specific, repr(command))
            self.assertIn("HEAD reflog", specific["additionalContext"], repr(command))

    def watched_bash(self, command, change=None):
        args = dict(
            tool_name="Bash",
            tool_use_id="watched-call",
            tool_input={"command": command},
        )
        before = self.hook("PreToolUse", **args)
        if change is not None:
            change()
        after = self.hook("PostToolUse", **args, tool_response={"exit_code": 0})
        return before, after

    def watched_state(self):
        return json.loads(next(iter(self.state_paths())).read_text())

    def empty_commit(self, message="watched"):
        self.git("commit", "--allow-empty", "-m", message)

    def head(self):
        return self.git("rev-parse", "HEAD").stdout.strip()

    def test_reflog_watch_captures_commits_the_parser_cannot_see(self):
        self.configure()
        self.empty_commit("base")
        self.hook("UserPromptSubmit", prompt="work")
        seen = []
        for command in (
            'eval "$X"',
            'bash -c "$CMD"',
            "sh script.sh",
            "source x",
            '"$TOOL" go',
            "timeout 5 sh -c 'run it'",
            "python3 -c 'run()'",
            "make release",
        ):
            before, after = self.watched_bash(command, self.empty_commit)
            self.assertNotIn("permissionDecision", before.get("hookSpecificOutput", {}))
            self.assertIn(
                "Prepare the pending capture:",
                after["hookSpecificOutput"]["additionalContext"],
                repr(command),
            )
            seen.append(self.head())
        state = self.watched_state()
        self.assertEqual(
            sorted(p["event"]["commit"] for p in state["commits"].values()),
            sorted(seen),
        )
        self.assertTrue(all(p["status"] == "pending" for p in state["commits"].values()))
        self.assertEqual(state["snapshots"], {})

    def test_reflog_watch_captures_dynamic_commit_message(self):
        self.configure()
        self.empty_commit("base")
        self.hook("UserPromptSubmit", prompt="work")
        self.watched_bash('git commit -m "$MSG"', self.empty_commit)
        state = self.watched_state()
        self.assertEqual(
            [p["event"]["commit"] for p in state["commits"].values()], [self.head()]
        )
        denied = self.hook(
            "PreToolUse",
            tool_name="Bash",
            tool_use_id="second-call",
            tool_input={"command": 'git commit -m "$MSG"'},
        )
        self.assert_bash_advisory(denied)

    def test_reflog_watch_ignores_head_movement_without_a_commit(self):
        self.configure()
        self.empty_commit("base")
        self.empty_commit("second")
        self.hook("UserPromptSubmit", prompt="work")
        self.watched_bash("git switch -c other", lambda: self.git("switch", "-c", "other"))
        self.watched_bash("git reset HEAD~1", lambda: self.git("reset", "HEAD~1"))
        state = self.watched_state()
        self.assertEqual(state["commits"], {})
        self.assertEqual(state["snapshots"], {})

    def test_reflog_watch_journals_commits_it_cannot_prove(self):
        def two_commits():
            self.empty_commit("one")
            self.empty_commit("two")

        def commit_then_leave():
            self.empty_commit("one")
            self.git("reset", "--hard", "HEAD~1")

        def rewritten_log():
            self.empty_commit("one")
            log = self.project / ".git/logs/HEAD"
            log.write_bytes(b"")

        for change in (two_commits, commit_then_leave, rewritten_log):
            with self.subTest(change.__name__):
                self.tearDown()
                self.setUp()
                self.configure()
                self.empty_commit("base")
                self.hook("UserPromptSubmit", prompt="work")
                _, after = self.watched_bash("make release", change)
                self.assertIn("COMMIT_AMBIGUOUS", json.dumps(after))
                state = self.watched_state()
                self.assertEqual(state["commits"], {})
                self.assertEqual(state["snapshots"], {})
                self.assertFalse((self.home / "capture-state/active.json").exists())
                [line] = (self.home / "watch-resolutions.jsonl").read_text().splitlines()
                record = json.loads(line)
                self.assertEqual(record["status"], "not_captured")
                self.assertEqual(record["source"], "watcher")
                self.assertEqual(record["before"]["capture_error"], "COMMIT_AMBIGUOUS")
                [kept] = state["watch_misses"]
                self.assertEqual(kept["snapshot"], record["snapshot"])
                self.assertTrue(kept["journaled"])

    def test_reflog_watch_sees_a_commit_at_stop(self):
        self.configure()
        self.empty_commit("base")
        self.hook("UserPromptSubmit", prompt="work")
        self.watched_bash("long-task &")
        self.empty_commit()
        stopped = self.hook("Stop", stop_hook_active=False)
        self.assertEqual(stopped["decision"], "block")
        self.assertIn("Prepare the pending capture:", stopped["reason"])
        state = self.watched_state()
        self.assertEqual(
            [p["event"]["commit"] for p in state["commits"].values()], [self.head()]
        )

    def test_watcher_pending_write_failure_does_not_record_a_miss(self):
        self.configure()
        self.empty_commit("base")
        self.hook("UserPromptSubmit", prompt="work")
        state = self.watched_state()
        state.update(disposition="skipped_by_policy", skip_reason="no_meaningful_work")
        self.state_paths()[0].write_text(json.dumps(state))
        self.hook("Stop", stop_hook_active=True)
        self.assertTrue(self.watched_state()["stop_watched"])
        self.empty_commit("proven commit")

        native = self.load_native()
        home, profile = native.load_profile(self.home)
        real_write = native.atomic_write

        def fail_pending_write(path, content):
            if json.loads(content).get("commits"):
                raise OSError("fixture write failure")
            return real_write(path, content)

        with mock.patch.object(native, "atomic_write", side_effect=fail_pending_write):
            output = native.hook(home, profile, self.event("Stop", stop_hook_active=True))

        self.assertIn("history check unavailable", output["systemMessage"])
        self.assertEqual(self.watched_state()["commits"], {})
        self.assertNotIn("stop_watched", self.watched_state())
        self.assertFalse((self.home / "watch-resolutions.jsonl").exists())
        self.next_turn()
        [pending] = self.watched_state()["commits"].values()
        self.assertEqual(pending["event"]["commit"], self.head())
        self.assertTrue((self.home / "capture-state/active.json").exists())

    def producer_fault(self, kind):
        """Fail the real producer below run_producer, as the host would."""
        consumer = runpy.run_path(str(self.bundle / "bin/obsidian-mcp-capture-commit"))
        isolated = types.SimpleNamespace(**vars(subprocess))
        consumer["run_producer"].__globals__["subprocess"] = isolated
        if kind == "spawn":
            isolated.Popen = mock.Mock(side_effect=BlockingIOError("fork failed"))
        elif kind in ("git_timeout", "git_unavailable"):
            shim = self.root / kind
            shim.mkdir()
            path = str(shim)
            if kind == "git_timeout":
                (shim / "git").write_text("#!/bin/sh\nexec sleep 30\n")
                (shim / "git").chmod(0o755)
                path += os.pathsep + os.environ["PATH"]
            env = dict(os.environ, PATH=path)
            isolated.Popen = lambda *args, **kwargs: subprocess.Popen(
                *args, env=env, **kwargs
            )
        elif kind == "input_timeout":
            script = "import sys; sys.stdin.read(); sys.exit('error:INPUT_TIMEOUT')"
            isolated.Popen = lambda *args, **kwargs: subprocess.Popen(
                [sys.executable, "-c", script], **kwargs
            )
        elif kind == "producer_timeout":
            consumer["run_producer"].__kwdefaults__["timeout"] = 0.2
            isolated.Popen = lambda *args, **kwargs: subprocess.Popen(
                ["sleep", "30"], **kwargs
            )
        return consumer

    def hook_with_consumer(self, native, consumer, event):
        home, profile = native.load_profile(self.home)
        real_run_path = native.runpy.run_path

        def fake_run_path(script_path, *args, **kwargs):
            if Path(script_path).name == "obsidian-mcp-capture-commit":
                if isinstance(consumer, Exception):
                    raise consumer
                return consumer
            return real_run_path(script_path, *args, **kwargs)

        with mock.patch.object(native.runpy, "run_path", side_effect=fake_run_path):
            return native.hook(home, profile, event)

    def test_watcher_retries_proven_commit_after_transient_producer_error(self):
        native = self.load_native()
        tool = dict(
            tool_name="Bash", tool_use_id="retry-call", tool_input={"command": "ls"}
        )
        stop = ("Stop", dict(stop_hook_active=True))
        for kind, (name, extra) in (
            ("spawn", stop),
            ("spawn", ("PreToolUse", tool)),
            ("git_timeout", stop),
            ("git_unavailable", stop),
            ("input_timeout", stop),
            ("producer_timeout", stop),
            ("load_error", stop),
        ):
            with self.subTest(kind=kind, hook=name):
                self.tearDown()
                self.setUp()
                self.configure()
                self.empty_commit("base")
                self.hook("UserPromptSubmit", prompt="work")
                before = self.watched_state()["git_watch"]
                self.empty_commit("proven commit")
                current = native.git_position(self.project)
                consumer = (
                    OSError("bundle unreadable")
                    if kind == "load_error"
                    else self.producer_fault(kind)
                )

                output = self.hook_with_consumer(
                    native, consumer, self.event(name, **extra)
                )

                if name == "Stop":
                    self.assertIn("history check unavailable", output["systemMessage"])
                failed_state = self.watched_state()
                self.assertEqual(failed_state["git_watch"], before)
                self.assertNotIn("watch_misses", failed_state)
                self.assertFalse((self.home / "watch-resolutions.jsonl").exists())
                self.assertEqual(failed_state["commits"], {})

                self.hook(name, **extra)
                recovered = self.watched_state()
                [pending] = recovered["commits"].values()
                self.assertEqual(pending["event"]["commit"], self.head())
                self.assertEqual(pending["status"], "pending")
                self.assertEqual(recovered["git_watch"], current)

    def test_transient_producer_error_at_the_next_prompt_keeps_the_commit(self):
        native = self.load_native()
        self.configure()
        self.empty_commit("base")
        self.hook("UserPromptSubmit", prompt="work")
        before = self.watched_state()["git_watch"]
        self.empty_commit("already captured")
        captured = self.head()
        self.hook("Stop", stop_hook_active=True)
        state = self.watched_state()
        [entry] = state["commits"].values()
        entry["status"] = "committed"
        state.update(
            disposition="skipped_by_policy",
            skip_reason="no_meaningful_work",
            git_watch=before,
        )
        state.pop("stop_watched", None)
        self.state_paths()[0].write_text(json.dumps(state))
        self.empty_commit("proven commit")

        for turn in ("turn-2", "turn-3"):
            output = self.hook_with_consumer(
                native,
                self.producer_fault("spawn"),
                dict(self.event("UserPromptSubmit", prompt="more"), turn_id=turn),
            )
            self.assertIn("history check unavailable", json.dumps(output))
            state = self.watched_state()
            self.assertEqual(state["turn"], turn)
            self.assertEqual(state["commits"], {})
            self.assertEqual(state["git_watch"]["head"], before["head"])
            self.assertEqual(state["git_watch"]["accounted"], [captured])
            state.update(
                disposition="skipped_by_policy", skip_reason="no_meaningful_work"
            )
            self.state_paths()[0].write_text(json.dumps(state))

        self.hook("Stop", stop_hook_active=True)
        state = self.watched_state()
        [pending] = state["commits"].values()
        self.assertEqual(pending["event"]["commit"], self.head())
        self.assertNotIn("accounted", state["git_watch"])
        self.assertFalse((self.home / "watch-resolutions.jsonl").exists())

    def test_watcher_records_truncated_error_message_on_non_transient_producer_failure(
        self,
    ):
        native = self.load_native()
        real_consumer = runpy.run_path(
            str(native.BUNDLE / "bin/obsidian-mcp-capture-commit")
        )
        CaptureError = real_consumer["CaptureError"]
        long_message = "producer failed\non second\x7fline\t" + "x" * 240
        cases = (
            (
                "long_runtime_error",
                RuntimeError(long_message),
                "RuntimeError: producer failed on second line ",
                "missed: RuntimeError",
            ),
            (
                "event_rejected",
                CaptureError("EVENT_REJECTED", cause="COMMIT_STALE"),
                "CaptureError: EVENT_REJECTED: COMMIT_STALE",
                "missed: CaptureError: EVENT_REJECTED: COMMIT_STALE",
            ),
        )
        for label, error, expected_prefix, notice in cases:
            with self.subTest(case=label):
                self.tearDown()
                self.setUp()
                self.configure()
                self.empty_commit("base")
                self.hook("UserPromptSubmit", prompt="work")
                self.empty_commit("non-transient failure commit")
                current = native.git_position(self.project)

                output = self.hook_with_consumer(
                    native,
                    dict(real_consumer, run_producer=mock.Mock(side_effect=error)),
                    self.event("Stop", stop_hook_active=True),
                )

                state = self.watched_state()
                self.assertEqual(state["git_watch"], current)
                self.assertEqual(state["commits"], {})
                [miss] = state["watch_misses"]
                [line] = (
                    (self.home / "watch-resolutions.jsonl").read_text().splitlines()
                )
                record = json.loads(line)
                self.assertEqual(miss["snapshot"], record["snapshot"])
                self.assertTrue(miss["journaled"])
                capture_error = miss["before"]["capture_error"]
                self.assertEqual(record["before"]["capture_error"], capture_error)
                self.assertTrue(
                    capture_error.startswith(expected_prefix), capture_error
                )
                self.assertLessEqual(len(capture_error), 200)
                self.assertFalse(
                    any(ord(c) < 32 or ord(c) == 127 for c in capture_error),
                    repr(capture_error),
                )
                if label == "long_runtime_error":
                    self.assertTrue(capture_error.endswith("..."), capture_error)
                    self.assertEqual(len(capture_error), 200)
                self.assertTrue(
                    output["systemMessage"].endswith(notice), output["systemMessage"]
                )

    def test_reflog_watch_does_not_recapture_a_wrapped_commit(self):
        self.configure()
        self.empty_commit("base")
        self.hook("UserPromptSubmit", prompt="work")
        self.watched_bash("ls")
        baseline = self.watched_state()["git_watch"]
        path, state, key = self.pending_commit()
        state["commits"][key]["status"] = "committed"
        path.write_text(json.dumps(state))
        self.watched_bash("ls")
        after = self.watched_state()
        self.assertEqual(list(after["commits"]), [key])
        self.assertEqual(after["commits"][key]["status"], "committed")
        self.assertEqual(after["snapshots"], {})

        after["commits"] = {}
        after["git_watch"] = baseline
        after["snapshot_resolutions"] = [dict(observed_head=self.head())]
        path.write_text(json.dumps(after))
        self.watched_bash("ls")
        self.assertEqual(self.watched_state()["commits"], {})

    def test_reflog_watch_captures_a_commit_with_no_bash_call_in_the_turn(self):
        self.configure()
        self.empty_commit("base")
        self.hook("UserPromptSubmit", prompt="work")
        self.empty_commit("from a subagent script")
        stopped = self.hook("Stop", stop_hook_active=False)
        self.assertEqual(stopped["decision"], "block")
        self.assertEqual(
            [p["event"]["commit"] for p in self.watched_state()["commits"].values()],
            [self.head()],
        )

    def test_reflog_watch_ignores_commits_before_the_turn(self):
        self.configure()
        self.empty_commit("base")
        self.empty_commit("terminal")
        self.hook("UserPromptSubmit", prompt="work")
        self.watched_bash("ls")
        self.assertEqual(self.watched_state()["commits"], {})

    def test_reflog_watch_journals_unknown_reflog_reasons(self):
        def custom_reason():
            subprocess.run(
                ["git", "-C", str(self.project), "commit", "--allow-empty", "-m", "x"],
                env=dict(self.environment, GIT_REFLOG_ACTION="custom"),
                check=True,
                capture_output=True,
            )

        def plumbing():
            tree = self.git("rev-parse", "HEAD^{tree}").stdout.strip()
            made = self.git("commit-tree", tree, "-p", "HEAD", "-m", "x").stdout.strip()
            self.git("update-ref", "HEAD", made)

        def unchanged_head_rewritten_log():
            self.empty_commit("one")
            self.git("reset", "--hard", "HEAD~1")
            (self.project / ".git/logs/HEAD").write_bytes(b"")

        for change in (custom_reason, plumbing, unchanged_head_rewritten_log):
            with self.subTest(change.__name__):
                self.tearDown()
                self.setUp()
                self.configure()
                self.empty_commit("base")
                self.hook("UserPromptSubmit", prompt="work")
                self.watched_bash("make release", change)
                state = self.watched_state()
                self.assertEqual(state["commits"], {})
                self.assertEqual(state["snapshots"], {})
                [line] = (self.home / "watch-resolutions.jsonl").read_text().splitlines()
                self.assertEqual(json.loads(line)["before"]["capture_error"], "COMMIT_AMBIGUOUS")

    def test_reflog_watch_captures_a_commit_after_a_miss(self):
        self.configure()
        self.empty_commit("base")
        self.hook("UserPromptSubmit", prompt="work")

        def two_commits():
            self.empty_commit("one")
            self.empty_commit("two")

        self.watched_bash("make release", two_commits)
        self.watched_bash("make more", lambda: self.empty_commit("three"))
        state = self.watched_state()
        self.assertEqual(
            [p["event"]["commit"] for p in state["commits"].values()], [self.head()]
        )

    def test_watcher_miss_does_not_block_the_next_turn(self):
        self.configure()
        self.empty_commit("base")
        self.hook("UserPromptSubmit", prompt="work")

        def two_commits():
            self.empty_commit("one")
            self.empty_commit("two")

        self.watched_bash("make release", two_commits)
        path = next(iter(self.state_paths()))
        state = self.watched_state()
        state["disposition"] = "saved"
        path.write_text(json.dumps(state))
        next_turn = self.next_turn()
        self.assertEqual(next_turn.returncode, 0, next_turn.stderr)
        self.assertEqual(self.watched_state()["turn"], "turn-2")
        [record] = (
            (self.home / "watch-resolutions.jsonl").read_text().splitlines()
        )
        self.assertEqual(json.loads(record)["status"], "not_captured")

    def test_reflog_watch_gives_a_commit_one_owning_session(self):
        self.configure()
        self.empty_commit("base")

        def session_hook(session, name, **extra):
            result = self.cli(
                "hook",
                "--home",
                str(self.home),
                payload=dict(self.event(name, **extra), session_id=session),
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout or "{}")

        session_hook("session-1", "UserPromptSubmit", prompt="work")
        session_hook("session-2", "UserPromptSubmit", prompt="work")
        self.empty_commit("one")
        args = dict(
            tool_name="Bash", tool_use_id="owner-call", tool_input={"command": "ls"}
        )
        session_hook("session-1", "PreToolUse", **args)
        output = session_hook("session-2", "PreToolUse", **args)
        self.assertEqual(output, {})
        posted = session_hook(
            "session-2", "PostToolUse", **args, tool_response={"exit_code": 0}
        )
        self.assertNotIn("takeover", json.dumps(posted))
        pending = [
            state["commits"]
            for state in (json.loads(p.read_text()) for p in self.state_paths())
        ]
        self.assertEqual(sorted(len(commits) for commits in pending), [0, 1])

    def test_reflog_watch_keeps_takeover_text_from_a_second_session(self):
        self.configure()
        self.empty_commit("base")

        def session_hook(session, name, **extra):
            result = self.cli(
                "hook",
                "--home",
                str(self.home),
                payload=dict(self.event(name, **extra), session_id=session),
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout or "{}")

        args = dict(
            tool_name="Bash", tool_use_id="gate-call", tool_input={"command": "ls"}
        )
        session_hook("session-1", "UserPromptSubmit", prompt="work")
        session_hook("session-2", "UserPromptSubmit", prompt="work")
        self.empty_commit("first")
        session_hook("session-1", "PreToolUse", **args)
        session_hook("session-2", "PreToolUse", **args)
        self.empty_commit("second")
        posted = session_hook(
            "session-2", "PostToolUse", **args, tool_response={"exit_code": 0}
        )
        self.assertIn(
            "Prepare the pending capture:",
            posted["hookSpecificOutput"]["additionalContext"],
        )
        self.assertNotIn("takeover", json.dumps(posted))

    def test_reflog_watch_failure_leaves_ordinary_bash_and_stop_working(self):
        self.configure()
        self.empty_commit("base")
        self.hook("UserPromptSubmit", prompt="work")
        (self.project / ".git/logs/HEAD").unlink()
        (self.project / ".git/logs/HEAD").mkdir()
        before, after = self.watched_bash("ls")
        self.assertEqual(before, {})
        self.assertIn(
            "history check unavailable",
            after["hookSpecificOutput"]["additionalContext"],
        )
        stopped = self.hook("Stop", stop_hook_active=False)
        self.assertEqual(stopped["decision"], "block")
        self.assertIn("obsidian_keeper_save", stopped["reason"])
        self.assertIn("history check unavailable", stopped["reason"])

    def test_reflog_watch_transfers_an_orphaned_or_empty_claim(self):
        for owner in ("0" * 64, ""):
            with self.subTest(owner=owner):
                self.tearDown()
                self.setUp()
                self.configure()
                self.empty_commit("base")
                self.hook("UserPromptSubmit", prompt="work")
                self.empty_commit("one")
                claims = self.home / "commit-claims"
                claims.mkdir(mode=0o700)
                (claims / self.head()).write_text(owner)
                self.watched_bash("ls")
                state = self.watched_state()
                self.assertEqual(
                    [p["event"]["commit"] for p in state["commits"].values()],
                    [self.head()],
                )
                self.assertEqual((claims / self.head()).read_text(), state["session"])

    def test_reflog_watch_accepts_a_branch_rename(self):
        self.configure()
        self.empty_commit("base")
        self.hook("UserPromptSubmit", prompt="work")
        self.watched_bash(
            "git branch -m renamed", lambda: self.git("branch", "-m", "renamed")
        )
        state = self.watched_state()
        self.assertEqual(state["commits"], {})
        self.assertEqual(state["snapshots"], {})

    def next_turn(self):
        return self.cli(
            "hook",
            "--home",
            str(self.home),
            payload=dict(
                self.event("UserPromptSubmit", prompt="more"), turn_id="turn-2"
            ),
        )

    def test_turn_without_a_completed_stop_reconciles_the_reflog(self):
        self.configure()
        self.empty_commit("base")
        self.hook("UserPromptSubmit", prompt="work")
        path = next(iter(self.state_paths()))
        state = self.watched_state()
        state["disposition"] = "skipped_by_policy"
        state["skip_reason"] = "no_meaningful_work"
        path.write_text(json.dumps(state))
        self.empty_commit("no stop ran")
        self.next_turn()
        state = self.watched_state()
        self.assertEqual(state["turn"], "turn-1")
        self.assertEqual(
            [p["event"]["commit"] for p in state["commits"].values()], [self.head()]
        )

    def test_terminal_commit_after_a_completed_stop_is_not_captured(self):
        self.configure()
        self.empty_commit("base")
        self.hook("UserPromptSubmit", prompt="work")
        path = next(iter(self.state_paths()))
        state = self.watched_state()
        state["disposition"] = "skipped_by_policy"
        state["skip_reason"] = "no_meaningful_work"
        path.write_text(json.dumps(state))
        self.assertEqual(self.hook("Stop", stop_hook_active=False), {})
        self.empty_commit("terminal between turns")
        self.next_turn()
        state = self.watched_state()
        self.assertEqual(state["turn"], "turn-2")
        self.assertEqual(state["commits"], {})

    def test_failed_turn_reconcile_is_reported_at_the_prompt(self):
        self.configure()
        self.empty_commit("base")
        self.hook("UserPromptSubmit", prompt="work")
        path = next(iter(self.state_paths()))
        state = self.watched_state()
        state["disposition"] = "skipped_by_policy"
        state["skip_reason"] = "no_meaningful_work"
        path.write_text(json.dumps(state))
        (self.project / ".git/logs/HEAD").unlink()
        (self.project / ".git/logs/HEAD").mkdir()
        output = json.loads(self.next_turn().stdout)
        self.assertIn(
            "history check unavailable",
            output["hookSpecificOutput"]["additionalContext"],
        )

    def test_failed_git_position_at_new_turn_reports_advisory(self):
        self.configure()
        self.empty_commit("base")
        self.hook("UserPromptSubmit", prompt="work")
        path = next(iter(self.state_paths()))
        state = self.watched_state()
        state["disposition"] = "skipped_by_policy"
        state["skip_reason"] = "no_meaningful_work"
        path.write_text(json.dumps(state))
        self.hook("Stop", stop_hook_active=False)
        self.assertTrue(self.watched_state().get("stop_watched"))
        (self.project / ".git/logs/HEAD").unlink()
        (self.project / ".git/logs/HEAD").mkdir()
        output = json.loads(self.next_turn().stdout)
        self.assertIn(
            "history check unavailable",
            output["hookSpecificOutput"]["additionalContext"],
        )
        self.assertNotIn("git_watch", self.watched_state())

    def test_failed_git_position_at_first_turn_reports_advisory(self):
        self.configure()
        self.empty_commit("base")
        (self.project / ".git/logs/HEAD").unlink()
        (self.project / ".git/logs/HEAD").mkdir()
        output = self.hook("UserPromptSubmit", prompt="work")
        self.assertIn(
            "history check unavailable",
            output["hookSpecificOutput"]["additionalContext"],
        )
        self.assertNotIn("git_watch", self.watched_state())

    def test_held_position_without_a_new_commit_is_not_a_miss(self):
        self.configure()
        self.git("config", "core.logAllRefUpdates", "false")
        self.empty_commit("base")
        log = self.project / ".git/logs/HEAD"
        log.unlink(missing_ok=True)
        self.hook("UserPromptSubmit", prompt="work")
        state = self.watched_state()
        state.update(disposition="skipped_by_policy", skip_reason="no_meaningful_work")
        self.state_paths()[0].write_text(json.dumps(state))
        log.mkdir(parents=True)
        self.next_turn()
        self.assertIn("accounted", self.watched_state()["git_watch"])
        log.rmdir()

        output = self.hook("Stop", stop_hook_active=True)

        self.assertNotIn("missed", output["systemMessage"])
        self.assertNotIn("watch_misses", self.watched_state())
        self.assertFalse((self.home / "watch-resolutions.jsonl").exists())

    def test_agent_commit_after_failed_git_position_is_captured(self):
        self.configure()
        self.empty_commit("base")
        (self.project / ".git/logs/HEAD").unlink()
        (self.project / ".git/logs/HEAD").mkdir()
        self.hook("UserPromptSubmit", prompt="work")
        self.assertNotIn("git_watch", self.watched_state())
        (self.project / ".git/logs/HEAD").rmdir()
        self.watched_bash('eval "$X"', self.empty_commit)
        state = self.watched_state()
        self.assertEqual(
            [p["event"]["commit"] for p in state["commits"].values()], [self.head()]
        )
        self.assertEqual(
            [p["status"] for p in state["commits"].values()], ["pending"]
        )

    def break_head_log(self):
        log = self.project / ".git/logs/HEAD"
        log.rename(log.with_name("HEAD.saved"))
        log.mkdir()

    def restore_head_log(self):
        log = self.project / ".git/logs/HEAD"
        log.rmdir()
        log.with_name("HEAD.saved").rename(log)

    def start_turn_with_failed_read(self):
        """Start a turn whose read fails, then commit outside the agent."""
        self.configure()
        self.empty_commit("base")
        self.break_head_log()
        self.hook("UserPromptSubmit", prompt="work")
        self.restore_head_log()
        self.assertNotIn("git_watch", self.watched_state())
        self.empty_commit("out of band")

    def assert_baseline_written(self):
        state = self.watched_state()
        self.assertEqual(state["git_watch"]["head"], self.head())
        self.assertNotIn("git_watch_unavailable", state)
        self.assertEqual(state["commits"], {})

    def test_stop_reports_a_baseline_adopted_after_a_failed_read_once(self):
        self.start_turn_with_failed_read()

        output = self.hook("Stop", stop_hook_active=True)

        self.assertEqual(output["systemMessage"].count(WATCH_NOTICE), 1)
        self.assert_baseline_written()
        self.assertNotIn(WATCH_NOTICE, json.dumps(self.watched_bash("ls")))
        self.assertNotIn(
            WATCH_NOTICE, json.dumps(self.hook("Stop", stop_hook_active=True))
        )

    def test_wrapped_retry_reports_recovered_history_without_replacing_snapshot(self):
        self.start_turn_with_failed_read()
        tool = dict(
            tool_name="Bash", tool_use_id="wrapped-retry",
            tool_input={"command": "git commit -m wrapped"},
        )
        self.interrupt_hook_after_watch_state(
            self.state_paths()[0], self.head(), self.event("PreToolUse", **tool),
            phase="snapshot",
        )
        snapshots = self.watched_state()["snapshots"]
        snapshot, = snapshots.values()
        retry = self.hook("PreToolUse", **tool)["hookSpecificOutput"]
        self.assertEqual(retry["updatedInput"]["command"], snapshot["wrapped"])
        self.assertEqual(retry.get("additionalContext", "").count(WATCH_NOTICE), 1)
        self.assertEqual(self.watched_state()["snapshots"], snapshots)
        self.assertNotIn(WATCH_NOTICE, json.dumps(self.hook("PreToolUse", **tool)))

    def test_warning_is_flushed_before_acknowledgment(self):
        self.start_turn_with_failed_read()
        self.interrupt_hook_after_watch_state(
            self.state_paths()[0], self.head(), self.event("Stop", stop_hook_active=True),
            phase="after-ack",
        )
        self.assert_baseline_written()
        self.assertNotIn(WATCH_NOTICE, json.dumps(self.hook("Stop", stop_hook_active=True)))

    def test_interrupted_baseline_recovery_keeps_the_warning(self):
        self.start_turn_with_failed_read()
        path = self.state_paths()[0]
        head = self.head()

        self.interrupt_hook_after_watch_state(
            path, head, self.event("Stop", stop_hook_active=True)
        )

        self.assertEqual(self.watched_state()["git_watch"]["head"], head)
        retry = self.hook("Stop", stop_hook_active=True)
        self.assertEqual(json.dumps(retry).count(WATCH_NOTICE), 1)
        self.assert_baseline_written()
        self.assertNotIn(WATCH_NOTICE, json.dumps(self.hook("Stop", stop_hook_active=True)))

    def test_tool_call_reports_a_baseline_adopted_after_a_failed_read_once(self):
        for command, original in (
            ("ls", ""),
            ("git commit -m wrapped", ""),
            ('git commit -m "$MSG"', "HEAD reflog"),
            ("git commit -m 'x", "could not analyze"),
        ):
            with self.subTest(command=command):
                self.tearDown()
                self.setUp()
                self.start_turn_with_failed_read()
                before = self.hook(
                    "PreToolUse",
                    tool_name="Bash",
                    tool_use_id="watched-call",
                    tool_input={"command": command},
                )
                specific = before["hookSpecificOutput"]
                self.assertEqual(specific["hookEventName"], "PreToolUse")
                self.assertIn(original, specific["additionalContext"])
                self.assertEqual(json.dumps(before).count(WATCH_NOTICE), 1)
                self.assertEqual(
                    "updatedInput" in specific, command == "git commit -m wrapped"
                )
                self.assert_baseline_written()
                after = self.hook("Stop", stop_hook_active=True)
                self.assertNotIn(WATCH_NOTICE, json.dumps(after))

    def test_late_tool_result_reports_a_baseline_adopted_after_a_failed_read(self):
        for command in ("ls", "git commit -m 'x"):
            with self.subTest(command=command):
                self.tearDown()
                self.setUp()
                self.start_turn_with_failed_read()
                output = self.hook(
                    "PostToolUse",
                    tool_name="Bash",
                    tool_use_id="watched-call",
                    tool_input={"command": command},
                    tool_response={"exit_code": 0},
                )
                self.assertEqual(
                    output["hookSpecificOutput"]["hookEventName"], "PostToolUse"
                )
                self.assertEqual(json.dumps(output).count(WATCH_NOTICE), 1)
                self.assert_baseline_written()

    def test_failing_tool_call_still_reports_an_adopted_baseline_once(self):
        @contextmanager
        def invalid_gate():
            gate = self.home / "capture-state/active.json"
            gate.write_text("not json")
            gate.chmod(0o600)
            yield
            gate.unlink()

        @contextmanager
        def busy_gate():
            with (
                self.lock_wait_override("0.05"),
                self.load_native().gate_lock(self.home),
            ):
                yield

        for failure, code in (
            (invalid_gate, "ACTIVE_STATE_INVALID"),
            (busy_gate, "BlockingIOError"),
        ):
            with self.subTest(code=code):
                self.tearDown()
                self.setUp()
                self.start_turn_with_failed_read()
                with failure():
                    output = self.hook(
                        "PreToolUse",
                        tool_name="Bash",
                        tool_use_id="watched-call",
                        tool_input={"command": "git commit -m wrapped"},
                    )
                text = output["hookSpecificOutput"]["additionalContext"]
                self.assertIn(code, text)
                self.assertEqual(text.count(WATCH_NOTICE), 1)
                self.assert_baseline_written()
                stopped = self.hook("Stop", stop_hook_active=True)
                self.assertNotIn(WATCH_NOTICE, json.dumps(stopped))

    def test_next_prompt_reports_a_baseline_adopted_after_a_failed_read(self):
        self.start_turn_with_failed_read()
        state = self.watched_state()
        state.update(disposition="skipped_by_policy", skip_reason="no_meaningful_work")
        self.state_paths()[0].write_text(json.dumps(state))

        output = json.loads(self.next_turn().stdout)

        self.assertEqual(json.dumps(output).count(WATCH_NOTICE), 1)
        self.assertEqual(self.watched_state()["turn"], "turn-2")
        self.assert_baseline_written()

    def test_repair_reports_a_baseline_adopted_after_a_failed_read(self):
        for hook in ("UserPromptSubmit", "Stop"):
            with self.subTest(hook=hook):
                self.tearDown()
                self.setUp()
                self.configure()
                self.empty_commit("base")
                self.hook("UserPromptSubmit", prompt="work")
                path = self.state_paths()[0]
                path.write_text("not json")
                self.break_head_log()
                repaired = self.repair(path.stem)
                self.restore_head_log()
                self.assertEqual(repaired.returncode, 0, repaired.stderr)
                self.assertTrue(json.loads(repaired.stdout)["watch_unavailable"])
                self.assertNotIn("git_watch", self.watched_state())
                self.empty_commit("out of band")

                extra = (
                    dict(prompt="more")
                    if hook == "UserPromptSubmit"
                    else dict(stop_hook_active=True)
                )
                output = self.hook(hook, **extra)

                self.assertEqual(json.dumps(output).count(WATCH_NOTICE), 1)
                self.assert_baseline_written()

    def test_turn_without_a_failed_read_gives_no_history_notice(self):
        self.configure()
        self.empty_commit("base")
        outputs = [self.hook("UserPromptSubmit", prompt="work")]
        self.assertNotIn("git_watch_unavailable", self.watched_state())
        outputs.extend(self.watched_bash("ls"))
        outputs.append(self.hook("Stop", stop_hook_active=True))
        self.assertNotIn(WATCH_NOTICE, json.dumps(outputs))

    def test_state_without_a_position_or_flag_adopts_a_baseline_quietly(self):
        self.configure()
        self.empty_commit("base")
        self.hook("UserPromptSubmit", prompt="work")
        state = self.watched_state()
        del state["git_watch"]
        self.state_paths()[0].write_text(json.dumps(state))
        output = self.hook("Stop", stop_hook_active=True)
        self.assertNotIn(WATCH_NOTICE, json.dumps(output))
        self.assert_baseline_written()

    def test_bash_after_stop_rearms_reconciliation(self):
        self.configure()
        self.empty_commit("base")
        self.hook("UserPromptSubmit", prompt="work")
        path = next(iter(self.state_paths()))
        state = self.watched_state()
        state["disposition"] = "skipped_by_policy"
        state["skip_reason"] = "no_meaningful_work"
        path.write_text(json.dumps(state))
        self.hook("Stop", stop_hook_active=False)
        self.watched_bash("ls")
        self.assertNotIn("stop_watched", self.watched_state())

    def test_reflog_watch_failure_at_stop_is_reported_when_nothing_else_is(self):
        self.configure()
        self.empty_commit("base")
        self.hook("UserPromptSubmit", prompt="work")
        path = next(iter(self.state_paths()))
        state = self.watched_state()
        state["disposition"] = "skipped_by_policy"
        state["skip_reason"] = "no_meaningful_work"
        path.write_text(json.dumps(state))
        (self.project / ".git/logs/HEAD").unlink()
        (self.project / ".git/logs/HEAD").mkdir()
        stopped = self.hook("Stop", stop_hook_active=False)
        self.assertIn("history check unavailable", stopped["systemMessage"])

    def test_hook_advises_for_commit_text_the_helper_rejects(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        denied = self.hook(
            "PreToolUse",
            tool_name="Bash",
            tool_use_id="deny-call",
            tool_input={"command": "git commit -m {a,b}"},
        )
        guidance = self.assert_bash_advisory(denied)
        self.assertTrue(
            guidance.startswith(
                "Obsidian capture advisory: could not analyze"
            ),
            guidance,
        )
        self.assertEqual(guidance.count("Obsidian capture advisory: "), 1)
        self.assertIn("BRACE_EXPANSION_UNSUPPORTED", guidance)
        self.assertIn("plain git commit", guidance)

    def test_hook_preserves_apostrophe_heredoc_commands(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        command = "cat <<'EOF'\nit's fine\nEOF\n"
        for name in ("PreToolUse", "PostToolUse"):
            result = self.hook(
                name,
                tool_name="Bash",
                tool_use_id="reuse-call",
                tool_input={"command": command},
            )
            self.assertEqual(result, {})
            self.assertNotIn(
                "USER_CAPTURE_UNAVAILABLE", json.dumps(result)
            )

    def test_helper_down_rejects_innocent_commit_text_for_capture_only(self):
        module = self.native()
        original = module.helper_path_override
        module.helper_path_override = "/nonexistent/shell-capture-parser"
        try:
            for command in (
                "grep 'git commit' notes.md",
                "echo git commit",
                "echo 'git commit' fixture",
            ):
                with self.assertRaises(module.ShellParseError) as raised:
                    module.analyze_shell_command(command)
                self.assertIn("helper unavailable", str(raised.exception), command)
                self.assertTrue(module.has_commit_evidence(command), command)
        finally:
            module.helper_path_override = original
        allowed = (self.bundle / "bin/obsidian-mcp-native")
        self.assertTrue(allowed.is_file())

    def test_hook_advises_for_ambiguous_heredoc_commands(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        for command in ("cat <<'EOF\ngit commit\n", "cat <<EOF\ngit commit\n"):
            denied = self.hook(
                "PreToolUse",
                tool_name="Bash",
                tool_use_id="deny-call",
                tool_input={"command": command},
            )
            guidance = self.assert_bash_advisory(denied)
            self.assertNotIn(
                "USER_CAPTURE_UNAVAILABLE",
                guidance,
            )

    def test_oversized_command_fails_closed_only_with_commit_evidence(self):
        module = self.native()
        huge = "echo " + "x" * 300000
        self.assertGreater(len(json.dumps(huge)), module.HELPER_INPUT_BYTES)
        with self.assertRaises(module.ShellParseError) as raised:
            module.analyze_shell_command(huge + " && git commit -m y")
        self.assertIn("INPUT_TOO_LARGE", str(raised.exception))
        with self.assertRaises(module.ShellParseError):
            module.analyze_shell_command("git commit -m " + "x" * 300000)
        self.assertEqual(
            module.analyze_shell_command(huge)["kind"],
            None,
            "innocent oversized text stays allowed; the gate is not an allowlist",
        )
        self.assertTrue(
            module.capture_pretool_needs_validation(
                dict(
                    hook_event_name="PreToolUse",
                    tool_name="Bash",
                    tool_input={"command": "git commit -m " + "x" * 300000},
                )
            )
        )
        self.assertFalse(
            module.capture_pretool_needs_validation(
                dict(
                    hook_event_name="PreToolUse",
                    tool_name="Bash",
                    tool_input={"command": huge},
                )
            )
        )

    def test_production_timeout_constant_is_pinned(self):
        self.assertEqual(
            self.native().HELPER_TIMEOUT_SECONDS,
            5,
            "the shipped helper budget must not silently widen",
        )

    def test_simple_shape_cross_check_pins_each_branch(self):
        shape = self.native().simple_git_shape
        for words, expected in (
            (["git", "commit", "-m", "x"], True),
            (["/usr/bin/git", "commit", "-m", "x"], True),
            (["'git'", "commit", "-m", "x"], False),
            (["rtk", "git", "commit", "-m", "x"], True),
            (["/weird/dir/rtk", "git", "commit", "-m", "x"], True),
            (["rtk", "proxy", "git", "commit", "-m", "x"], True),
            (["proxy", "git", "commit", "-m", "x"], False),
            (["rtk", "list"], False),
            (["rtk", "proxy", "extra", "git", "commit", "-m", "x"], False),
            (["git", "-C", "root", "commit", "-m", "x"], True),
            (["git", "-C", "a", "-C", "b", "commit", "-m", "x"], False),
            (["git", "log", "--grep", "commit"], False),
            (["git"], False),
        ):
            self.assertEqual(shape(words), expected, repr(words))

    def test_rtk_prefixed_commits_still_wrap_for_capture(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        for index, command in enumerate(
            ("rtk git commit -m first", "rtk proxy git commit -m second")
        ):
            args = dict(
                tool_name="Bash",
                tool_use_id=f"rtk-{index}",
                tool_input={"command": command},
            )
            rewritten = self.hook("PreToolUse", **args)
            self.assertEqual(
                rewritten["hookSpecificOutput"]["permissionDecision"],
                self.expected_rewrite_decision,
                command,
            )
            self.assertIn(
                "execute-commit",
                rewritten["hookSpecificOutput"]["updatedInput"]["command"],
            )
            (self.project / "file.txt").write_text(f"fixture {index}\n")
            self.git("add", "file.txt")
            executed = self.execute_rewritten(rewritten)
            self.assertEqual(executed.returncode, 0, executed.stderr)
            self.hook("PostToolUse", **args, tool_response=executed.stdout)
            path = next(iter(self.state_paths()))
            commits = json.loads(path.read_text())["commits"]
            pending = [
                key
                for key, entry in commits.items()
                if entry.get("status") == "pending"
            ]
            self.assertEqual(len(pending), 1, json.dumps(commits)[:400])
            prepared = self.prepare(path, pending[0])
            self.assertEqual(prepared.returncode, 0, prepared.stderr)
            self.append_event(json.loads(prepared.stdout)["arguments"])

    def test_unicode_message_classifies_for_capture(self):
        module = self.native()
        command = 'git commit -m "café café"'
        analysis = module.analyze_shell_command(command)
        self.assertEqual(analysis["kind"], "simple")
        self.assertEqual(
            module.parse_shell_script(command),
            shlex.split(command),
        )

    def test_active_assembly_helper_timeout_text_uses_fixed_code(self):
        module = self.native()
        self.assertEqual(module.HELPER_TIMEOUT_CODE, "HELPER_TIMEOUT")
        self.assertEqual(module.HELPER_UNAVAILABLE_CODE, "HELPER_UNAVAILABLE")
        self.assertEqual(module.HELPER_FAILED_CODE, "HELPER_FAILED")
        self.assertEqual(
            module.HELPER_PROTOCOL_CODE, "HELPER_PROTOCOL_INVALID"
        )

    def test_hook_still_wraps_ordinary_commits(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        args = dict(
            tool_name="Bash",
            tool_use_id="commit-call",
            tool_input={"command": "git commit -m fixture"},
        )
        rewritten = self.hook("PreToolUse", **args)
        self.assertEqual(
            rewritten["hookSpecificOutput"]["permissionDecision"],
            self.expected_rewrite_decision,
        )
        self.assertIn(
            "execute-commit",
            rewritten["hookSpecificOutput"]["updatedInput"]["command"],
        )
        self.assertEqual(
            self.parse_shell_words("git commit -m fixture"),
            ["git", "commit", "-m", "fixture"],
        )

    def test_wrapped_commit_honors_the_same_git_config_files_as_a_direct_one(self):
        cases = (
            ("installed system file", True, {}, 1),
            ("system file opted out", True, {"GIT_CONFIG_NOSYSTEM": "1"}, 0),
            ("system file variable", False, {"GIT_CONFIG_SYSTEM": "{config}"}, 1),
            ("global file variable", False, {"GIT_CONFIG_GLOBAL": "{config}"}, 1),
        )
        for index, (label, installed, variables, status) in enumerate(cases):
            if index:
                self.tearDown()
                self.setUp()
            with self.subTest(label):
                hooks = self.directory / "machine-hooks"
                hooks.mkdir()
                hook = hooks / "pre-commit"
                hook.write_text("#!/bin/sh\necho machine hook ran >&2\nexit 1\n")
                hook.chmod(0o755)
                config = self.directory / "machine-gitconfig"
                config.write_text(f"[core]\n\thooksPath = {hooks}\n")
                self.configure()
                self.hook("UserPromptSubmit", prompt="work")
                rewritten = self.hook(
                    "PreToolUse",
                    tool_name="Bash",
                    tool_use_id="config-call",
                    tool_input={"command": "git commit --allow-empty -m fixture"},
                )
                del self.environment["GIT_CONFIG_NOSYSTEM"]
                if installed:
                    # Stands in for /etc/gitconfig, which a test must not edit.
                    shim = self.directory / "shim"
                    shim.mkdir()
                    (shim / "git").write_text(
                        f"#!/bin/sh\nGIT_CONFIG_SYSTEM={shlex.quote(str(config))}"
                        f' exec {shlex.quote(shutil.which("git"))} "$@"\n'
                    )
                    (shim / "git").chmod(0o755)
                    self.environment["PATH"] = (
                        f"{shim}{os.pathsep}{self.environment['PATH']}"
                    )
                for key, value in variables.items():
                    self.environment[key] = value.format(config=config)
                direct = subprocess.run(
                    ["git", "config", "--get", "core.hooksPath"],
                    cwd=self.project,
                    env=self.environment,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(direct.stdout.strip() == str(hooks), bool(status))
                executed = self.execute_rewritten(rewritten)
                self.assertEqual(executed.returncode, status, executed.stderr)
                self.assertEqual("machine hook ran" in executed.stderr, bool(status))

    def test_add_commit_chain_runs_and_is_captured_by_the_reflog_watch(self):
        self.configure()
        self.git("commit", "--allow-empty", "-m", "base")
        self.hook("UserPromptSubmit", prompt="work")
        command = "git add file.txt && git commit -m chained"
        (self.project / "file.txt").write_text("chained\n")
        before = self.hook(
            "PreToolUse",
            tool_name="Bash",
            tool_use_id="chain-call",
            tool_input={"command": command},
        )
        guidance = self.assert_bash_advisory(before)
        self.assertIn("unsupported commit command", guidance)
        self.assertIn("HEAD reflog", guidance)
        executed = subprocess.run(
            ["/bin/sh", "-c", command],
            cwd=self.project,
            env=self.environment,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(executed.returncode, 0, executed.stderr)
        after = self.hook(
            "PostToolUse",
            tool_name="Bash",
            tool_use_id="chain-call",
            tool_input={"command": command},
            tool_response=executed.stdout,
        )
        self.assertIn(
            "Prepare the pending capture:",
            after["hookSpecificOutput"]["additionalContext"],
        )
        state = json.loads(next(iter(self.state_paths())).read_text())
        self.assertEqual(
            [p["event"]["commit"] for p in state["commits"].values()],
            [self.git("rev-parse", "HEAD").stdout.strip()],
        )
        self.assertTrue(
            all(p["status"] == "pending" for p in state["commits"].values())
        )

    def test_pretool_command_with_nul_is_not_wrapped(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="work")
        cmd = "git commit -m 'hello\x00world'"
        result = self.hook(
            "PreToolUse",
            tool_name="Bash",
            tool_use_id="nul-call",
            tool_input={"command": cmd},
        )
        guidance = self.assert_bash_advisory(result)
        self.assertIn("unsupported commit command", guidance)
        self.assertIn("HEAD reflog", guidance)

    def test_helper_parse_runs_helper_with_minimal_environment(self):
        seen = Path(self.temp.name) / "helper-env"
        self.stub_helper(
            f'printf "%s|%s|%s" "${{GOTRACEBACK-unset}}" "$PATH" "$LC_ALL" > {seen}\n'
            "exit 1"
        )
        with mock.patch.dict(os.environ, {"GOTRACEBACK": "crash"}):
            with self.assertRaises(self.native().ShellParseError):
                self.native().helper_parse("git status")
        self.assertEqual(seen.read_text(), "unset|/usr/bin:/bin|C.UTF-8")

    def stop_watched_then_two_commits(self):
        self.configure()
        self.empty_commit("base")
        self.hook("UserPromptSubmit", prompt="work")
        path = next(iter(self.state_paths()))
        state = self.watched_state()
        state["disposition"] = "skipped_by_policy"
        state["skip_reason"] = "no_meaningful_work"
        path.write_text(json.dumps(state))
        self.assertEqual(self.hook("Stop", stop_hook_active=False), {})
        self.assertTrue(self.watched_state().get("stop_watched"))
        self.hook("UserPromptSubmit", prompt="work")
        self.assertTrue(self.watched_state().get("stop_watched"))
        self.empty_commit("one")
        self.empty_commit("two")
        return path

    def stop_with_failing_journal(self, **extra):
        program = """
import runpy, sys
script, *arguments = sys.argv[1:]
namespace = runpy.run_path(script)
globals_ = namespace['engine_hook'].__globals__
def write(home, record):
    raise OSError('fixture journal write failure')
globals_['append_watch_resolution'] = write
sys.argv = [script, *arguments]
raise SystemExit(namespace['main']())
"""
        result = subprocess.run(
            [
                sys.executable, "-B", "-c", program,
                str(self.bundle / "bin/obsidian-mcp-native"),
                "hook", "--home", str(self.home),
            ],
            input=json.dumps(self.event("Stop", **extra)),
            env=self.environment,
            text=True,
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("miss journal unavailable", result.stderr)
        return json.loads(result.stdout or "{}")

    def test_watcher_journal_failure_does_not_block_stop_or_retain_snapshot(self):
        self.stop_watched_then_two_commits()
        result = self.stop_with_failing_journal(stop_hook_active=True)
        self.assertEqual(
            result, {"systemMessage": "Obsidian commit capture missed: COMMIT_AMBIGUOUS"}
        )
        state = self.watched_state()
        self.assertTrue(state["stop_watched"])
        self.assertEqual(state["snapshots"], {})
        [miss] = state["watch_misses"]
        self.assertFalse(miss["journaled"])
        self.assertEqual(miss["before"]["capture_error"], "COMMIT_AMBIGUOUS")
        self.watched_bash("make more", lambda: self.empty_commit("three"))
        self.assertEqual(
            [entry["event"]["commit"] for entry in self.watched_state()["commits"].values()],
            [self.head()],
        )

    def test_unjournaled_watch_miss_survives_project_turn_rollover(self):
        path = self.stop_watched_then_two_commits()
        journal = self.home / "watch-resolutions.jsonl"
        journal.touch(mode=0o644)
        journal.chmod(0o644)
        self.hook("Stop", stop_hook_active=True)
        [miss] = self.watched_state()["watch_misses"]
        self.assertIs(miss["journaled"], False)

        result = self.cli(
            "hook", "--home", str(self.home),
            payload=dict(self.event("UserPromptSubmit", prompt="Next work"), turn_id="turn-2"),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        state = json.loads(path.read_bytes())
        self.assertEqual(state["turn"], "turn-2")
        self.assertEqual(state.get("watch_misses"), [miss])
        self.assertTrue(self.load_native().has_commit_or_snapshot_evidence(state))
        self.assertEqual(journal.read_text(), "")

    def test_stop_watch_miss_write_failure_preserves_state_and_retries(self):
        self.stop_watched_then_two_commits()
        before = self.watched_state()["git_watch"]
        self.assertNotEqual(before["head"], self.head())

        native = self.load_native()
        home, profile = native.load_profile(self.home)
        with mock.patch.object(
            native, "atomic_write", side_effect=OSError("fixture write failure")
        ):
            output = native.hook(
                home, profile, self.event("Stop", stop_hook_active=True)
            )

        self.assertEqual(output, {"systemMessage": native.WATCH_UNAVAILABLE})
        state = self.watched_state()
        self.assertEqual(state["git_watch"], before)
        self.assertNotIn("watch_misses", state)
        self.assertEqual(state["snapshots"], {})
        self.assertEqual(state["commits"], {})
        self.assertTrue(state["stop_watched"])

        [line] = (self.home / "watch-resolutions.jsonl").read_text().splitlines()
        first_record = json.loads(line)
        self.assertEqual(first_record["status"], "not_captured")
        self.assertEqual(first_record["source"], "watcher")
        self.assertEqual(first_record["before"]["capture_error"], "COMMIT_AMBIGUOUS")
        self.assertEqual(first_record["observed_head"], self.head())

        retry = self.hook("Stop", stop_hook_active=True)
        self.assertEqual(
            retry, {"systemMessage": native.WATCH_MISSED + "COMMIT_AMBIGUOUS"}
        )
        after = self.watched_state()
        self.assertEqual(after["git_watch"]["head"], self.head())
        self.assertTrue(after["stop_watched"])
        [miss] = after["watch_misses"]
        self.assertEqual(miss["snapshot"], first_record["snapshot"])
        self.assertTrue(miss["journaled"])
        self.assertEqual(miss["before"]["capture_error"], "COMMIT_AMBIGUOUS")

        lines = (self.home / "watch-resolutions.jsonl").read_text().splitlines()
        self.assertEqual(len(lines), 2)
        second_record = json.loads(lines[1])
        self.assertEqual(second_record["snapshot"], first_record["snapshot"])
        self.assertEqual(second_record["status"], "not_captured")

        self.watched_bash("make more", lambda: self.empty_commit("three"))
        self.assertEqual(
            [entry["event"]["commit"] for entry in self.watched_state()["commits"].values()],
            [self.head()],
        )

    def test_stop_watch_miss_transient_write_failure_clears_stop_watched_without_advancing(
        self,
    ):
        path = self.stop_watched_then_two_commits()
        prior_miss = {
            "snapshot": "prior-miss",
            "status": "not_captured",
            "source": "watcher",
            "journaled": True,
        }
        seeded = self.watched_state()
        seeded["watch_misses"] = [prior_miss]
        path.write_text(json.dumps(seeded))
        before = seeded["git_watch"]

        native = self.load_native()
        home, profile = native.load_profile(self.home)
        real_write = native.atomic_write
        remaining = 1

        def fail_first_write(target, content, *args, **kwargs):
            nonlocal remaining
            if remaining > 0:
                remaining -= 1
                raise OSError("fixture transient write failure")
            return real_write(target, content, *args, **kwargs)

        with mock.patch.object(native, "atomic_write", side_effect=fail_first_write):
            output = native.hook(
                home, profile, self.event("Stop", stop_hook_active=True)
            )

        self.assertEqual(remaining, 0)
        self.assertEqual(output, {"systemMessage": native.WATCH_UNAVAILABLE})
        state = self.watched_state()
        self.assertNotIn("stop_watched", state)
        self.assertEqual(state["git_watch"], before)
        self.assertEqual(state["watch_misses"], [prior_miss])
        self.assertEqual(state["snapshots"], {})
        self.assertEqual(state["commits"], {})

        [line] = (self.home / "watch-resolutions.jsonl").read_text().splitlines()
        first_record = json.loads(line)
        self.assertEqual(first_record["before"]["capture_error"], "COMMIT_AMBIGUOUS")

        retry = self.hook("Stop", stop_hook_active=True)
        self.assertEqual(
            retry, {"systemMessage": native.WATCH_MISSED + "COMMIT_AMBIGUOUS"}
        )
        after = self.watched_state()
        self.assertEqual(after["git_watch"]["head"], self.head())
        self.assertTrue(after["stop_watched"])
        self.assertEqual(len(after["watch_misses"]), 2)
        self.assertEqual(after["watch_misses"][0], prior_miss)
        self.assertEqual(
            after["watch_misses"][1]["snapshot"], first_record["snapshot"]
        )
        self.assertTrue(after["watch_misses"][1]["journaled"])

        lines = (self.home / "watch-resolutions.jsonl").read_text().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertEqual(json.loads(lines[1])["snapshot"], first_record["snapshot"])

        self.watched_bash("make more", lambda: self.empty_commit("three"))
        self.assertEqual(
            [entry["event"]["commit"] for entry in self.watched_state()["commits"].values()],
            [self.head()],
        )

    def test_post_tool_watch_miss_write_failure_preserves_state_and_retries(self):
        self.configure()
        self.empty_commit("base")
        self.hook("UserPromptSubmit", prompt="work")
        before = self.watched_state()["git_watch"]
        args = dict(
            tool_name="Bash",
            tool_use_id="watched-call",
            tool_input={"command": "make release"},
        )
        self.hook("PreToolUse", **args)
        self.empty_commit("one")
        self.empty_commit("two")

        native = self.load_native()
        home, profile = native.load_profile(self.home)
        with mock.patch.object(
            native, "atomic_write", side_effect=OSError("fixture write failure")
        ):
            after = native.hook(
                home,
                profile,
                self.event("PostToolUse", **args, tool_response={"exit_code": 0}),
            )

        self.assertEqual(
            after["hookSpecificOutput"]["additionalContext"], native.WATCH_UNAVAILABLE
        )
        state = self.watched_state()
        self.assertEqual(state["git_watch"], before)
        self.assertNotIn("watch_misses", state)
        self.assertEqual(state["snapshots"], {})
        self.assertEqual(state["commits"], {})

        [line] = (self.home / "watch-resolutions.jsonl").read_text().splitlines()
        first_record = json.loads(line)
        self.assertEqual(first_record["before"]["capture_error"], "COMMIT_AMBIGUOUS")

        retry_after = self.hook(
            "PostToolUse",
            tool_name="Bash",
            tool_use_id="retry-call",
            tool_input={"command": "ls"},
            tool_response={"exit_code": 0},
        )
        self.assertIn(
            native.WATCH_MISSED + "COMMIT_AMBIGUOUS",
            retry_after["hookSpecificOutput"]["additionalContext"],
        )
        recovered = self.watched_state()
        self.assertEqual(recovered["git_watch"]["head"], self.head())
        [miss] = recovered["watch_misses"]
        self.assertEqual(miss["snapshot"], first_record["snapshot"])
        self.assertTrue(miss["journaled"])

        lines = (self.home / "watch-resolutions.jsonl").read_text().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertEqual(json.loads(lines[1])["snapshot"], first_record["snapshot"])


class OutsideCommitTest(NativeCaptureFixture):
    expected_rewrite_decision = None
    event = ClaudePluginCaptureTest.event
    session_arguments = ClaudePluginCaptureTest.session_arguments
    save = ClaudePluginCaptureTest.save
    commit_receipt = ClaudePluginCaptureTest.commit_receipt
    configure = UserCaptureTest.configure
    state_paths = UserCaptureTest.state_paths
    drain = UserCaptureTest.drain
    terminal_session = UserCaptureTest.terminal_session
    workspace_key = UserCaptureTest.workspace_key
    session_state = UserCaptureTest.session_state
    add_worktree = UserCaptureTest.add_worktree

    def setUp(self):
        super().setUp()
        self.transcript = self.directory / "conversation.jsonl"
        self.transcript.write_text('{"type":"system","uuid":"start"}\n')

    def start(self):
        self.configure()
        self.hook("UserPromptSubmit", prompt="Work")
        return self.state_paths()[0]

    def next_prompt(self, **extra):
        count = len(self.transcript.read_text().splitlines())
        self.transcript.write_text(
            self.transcript.read_text()
            + json.dumps(dict(type="user", uuid=f"prompt-{count}"))
            + "\n"
        )
        return self.hook("UserPromptSubmit", prompt="Next", **extra)

    def outside_entry(self, commit="a" * 40, status="pending", **extra):
        return dict(
            event=dict(
                schemaVersion=1,
                event="git.commit",
                outcome="success",
                repository=str(self.directory / "elsewhere"),
                commit=commit,
                registration="agent",
            ),
            metadata=dict(
                schemaVersion=1,
                hash=commit,
                branch="",
                files=["a.txt"],
                org_repo="fixture/other",
                repo_name="other",
                ticket="",
                date="2026-11-01",
                time="09:00",
            ),
            status=status,
            capture_path="Projects/Development/fixture/other/2026-11-01.md",
            **extra,
        )

    def put_outside(self, path, entry=None, key="1" * 64):
        state = json.loads(path.read_text())
        state.setdefault("outside_commits", {})[key] = entry or self.outside_entry()
        path.write_text(json.dumps(state))
        return key

    def saved_with_outside(self, entry=None):
        path = self.start()
        self.save(path)
        self.put_outside(path, entry)
        return path

    def test_expired_token_is_still_named_after_a_new_prompt(self):
        path = self.saved_with_outside()
        state = json.loads(path.read_text())
        state["expired_token"] = "2026-12-28T19:20:20Z"
        path.write_text(json.dumps(state))
        prompted = self.next_prompt()
        self.assertIn("expired at 2026-12-28T19:20:20Z", json.dumps(prompted))
        stopped = self.hook("Stop", stop_hook_active=False)
        self.assertIn("expired at 2026-12-28T19:20:20Z", stopped["reason"])

    def test_expired_token_is_named_when_a_paused_session_resumes(self):
        path = self.start()
        _, _, arguments = self.add_other(path)
        self.next_prompt()
        binding = self.home / "bindings" / (path.stem + ".json")
        self.assertTrue(json.loads(binding.read_bytes())["paused"])
        self.save(path)
        call = self.append_call(arguments)
        self.assertEqual(self.hook("PreToolUse", **call), {})
        self.hook(
            "PostToolUseFailure",
            **call,
            error="Access token expired at 2026-12-28T19:20:20Z.",
        )
        prompted = self.next_prompt()
        self.assertIn("expired at 2026-12-28T19:20:20Z", json.dumps(prompted))
        self.assertFalse(json.loads(binding.read_bytes())["paused"])
        stopped = self.hook("Stop", stop_hook_active=False)
        self.assertEqual(stopped["decision"], "block")
        self.assertIn("expired at 2026-12-28T19:20:20Z", stopped["reason"])

    def test_enrollment_check_accepts_only_a_carried_expiry_time(self):
        self.configure()
        native = self.load_native()
        _, profile = native.load_profile(str(self.home))
        session = self.session_key("session-1")

        def validate(expired, **carried):
            state = native.initial_session_state(
                profile, session, "c" * 64, "d" * 64, date="2026-11-01"
            )
            native.validate_initial_state(
                profile, session, dict(state, expired_token=expired, **carried)
            )

        outside = {"1" * 64: self.outside_entry()}
        validate("2026-12-28T19:20:20Z", outside_commits=outside)
        for expired, carried in (
            ("2026-12-28T19:20:20Z", {}),
            ("soon", dict(outside_commits=outside)),
            ("2026-12-28T19:20:20Z\n", dict(outside_commits=outside)),
            (True, dict(outside_commits=outside)),
        ):
            with self.subTest(expired=expired, carried=bool(carried)):
                with self.assertRaisesRegex(
                    native.NativeError, "ENROLLMENT_PUBLICATION_INVALID"
                ):
                    validate(expired, **carried)

    def test_open_outside_entry_blocks_drain(self):
        path = self.saved_with_outside()
        result = self.drain()
        self.assertFalse(result["quiescent"])
        self.assertEqual(
            [s["unresolved"] for s in result["sessions"]],
            [["outside_commit_pending"]],
        )
        state = json.loads(path.read_text())
        state["outside_commits"]["1" * 64]["status"] = "committed"
        path.write_text(json.dumps(state))
        self.assertTrue(self.drain()["quiescent"])

    def test_open_outside_entry_blocks_project_scope_drain(self):
        attached = ClaudePluginCaptureTest.configure(self)
        self.assertEqual(attached.returncode, 0, attached.stderr)
        self.hook("UserPromptSubmit", prompt="Work")
        (path,) = NativeCaptureFixture.state_paths(self)
        self.save(path)
        self.put_outside(path)
        result = self.drain()
        self.assertFalse(result["quiescent"])
        self.assertEqual(
            result["sessions"],
            [dict(session=path.stem, unresolved=["outside_commit_pending"])],
        )

    def test_open_outside_entry_blocks_no_new_turn(self):
        path = self.saved_with_outside()
        before = json.loads(path.read_text())
        output = self.next_prompt()
        self.assertNotIn("PREVIOUS_CAPTURE_UNRESOLVED", json.dumps(output))
        after = json.loads(path.read_text())
        self.assertNotEqual(after["turn"], before["turn"])
        self.assertEqual(after["outside_commits"], before["outside_commits"])

    def test_new_turn_drops_finished_outside_entries(self):
        path = self.saved_with_outside(self.outside_entry(status="committed"))
        self.put_outside(path, self.outside_entry("b" * 40, "skipped"), key="2" * 64)
        self.next_prompt()
        self.assertNotIn("outside_commits", json.loads(path.read_text()))

    def test_enrollment_check_accepts_carried_outside_entries(self):
        self.configure()
        native = self.load_native()
        _, profile = native.load_profile(str(self.home))
        session = self.session_key("session-1")

        def admitted(outside):
            state = native.initial_session_state(
                profile, session, "c" * 64, "d" * 64, date="2026-11-01"
            )
            state["outside_commits"] = outside
            return state

        native.validate_initial_state(
            profile, session, admitted({"1" * 64: self.outside_entry()})
        )
        for outside in (
            {},
            [],
            {"1" * 64: self.outside_entry(status="committed")},
            {"1" * 64: dict(status="pending")},
        ):
            with self.subTest(outside=outside):
                with self.assertRaisesRegex(
                    native.NativeError, "ENROLLMENT_PUBLICATION_INVALID"
                ):
                    native.validate_initial_state(profile, session, admitted(outside))

    def test_session_with_open_outside_entry_is_not_archived(self):
        self.configure()
        path = self.terminal_session()
        self.put_outside(path)
        before = path.read_bytes()
        self.hook("UserPromptSubmit", session_id="second", prompt="Other")
        self.assertEqual(path.read_bytes(), before)

    def test_session_with_finished_outside_entries_archives_and_restores(self):
        self.configure()
        path = self.terminal_session()
        self.put_outside(path, self.outside_entry(status="committed"))
        original = json.loads(path.read_text())
        self.hook("UserPromptSubmit", session_id="second", prompt="Other")
        self.assertFalse(path.exists())
        self.assertTrue(self.drain()["complete"])
        self.hook("SessionStart", source="resume")
        self.assertEqual(json.loads(path.read_text()), original)

    def test_workspace_rebind_carries_pending_outside_entry(self):
        path = self.saved_with_outside()
        carried = json.loads(path.read_text())["outside_commits"]
        worktree = self.add_worktree()
        output = self.next_prompt(cwd=str(worktree))
        self.assertNotIn("SESSION_WORKSPACE_CHANGED", json.dumps(output))
        self.assertNotIn("PREVIOUS_CAPTURE_UNRESOLVED", json.dumps(output))
        moved = self.session_state(
            self.home / "workspaces" / self.workspace_key(worktree)
        )
        self.assertEqual(json.loads(moved.read_text())["outside_commits"], carried)

    def test_workspace_rebind_refuses_in_flight_outside_entry(self):
        path = self.saved_with_outside(self.outside_entry(in_flight="write-1"))
        before = path.read_bytes()
        output = self.next_prompt(cwd=str(self.add_worktree()))
        self.assertIn("SESSION_WORKSPACE_CHANGED", json.dumps(output))
        self.assertIn("in-flight", json.dumps(output))
        self.assertEqual(path.read_bytes(), before)

    def test_workspace_rebind_refuses_outside_entry_in_recovery(self):
        path = self.saved_with_outside(self.outside_entry(recovery=True))
        before = path.read_bytes()
        output = self.next_prompt(cwd=str(self.add_worktree()))
        self.assertIn("SESSION_WORKSPACE_CHANGED", json.dumps(output))
        self.assertIn("in-flight", json.dumps(output))
        self.assertEqual(path.read_bytes(), before)

    def test_malformed_outside_entry_is_invalid_drain_state(self):
        path = self.start()
        original = json.loads(path.read_text())
        for outside in (
            [],
            {"1" * 64: []},
            {"1" * 64: self.outside_entry(status="unknown")},
        ):
            with self.subTest(outside=outside):
                path.write_text(json.dumps(dict(original, outside_commits=outside)))
                result = self.cli("drain-status", "--home", str(self.home))
                self.assertEqual(result.returncode, 64, result.stdout)
                self.assertIn("DRAIN_STATE_INVALID", result.stderr)

    def test_status_shows_outside_commits_without_request_or_arguments(self):
        path = self.start()
        self.put_outside(
            path,
            self.outside_entry(
                request=dict(context=["private"]), native_arguments=dict(a=1)
            ),
        )
        child = path.parents[1]
        result = self.cli("status", "--home", str(child), "--session", path.stem)
        self.assertEqual(result.returncode, 0, result.stderr)
        (entry,) = json.loads(result.stdout)["outside_commits"].values()
        self.assertEqual(entry["status"], "pending")
        self.assertNotIn("request", entry)
        self.assertNotIn("native_arguments", entry)

    def test_watcher_skips_a_commit_already_in_outside_entries(self):
        path = self.start()
        (self.project / "file.txt").write_text("fixture\n")
        self.git("add", "file.txt")
        self.git("commit", "-m", "fixture")
        head = self.git("rev-parse", "HEAD").stdout.strip()
        self.put_outside(path, self.outside_entry(head))
        self.hook("Stop", stop_hook_active=False)
        self.assertEqual(json.loads(path.read_text())["commits"], {})


    def repository_git(self, root, *args):
        return subprocess.run(
            ["git", "-C", str(root), *args],
            env=dict(
                self.environment,
                GIT_AUTHOR_DATE="2026-11-03T10:15:00-04:00",
                GIT_COMMITTER_DATE="2026-11-03T10:15:00-04:00",
            ),
            text=True,
            capture_output=True,
            check=True,
        ).stdout.strip()

    def commit_in(self, root, name="note.txt"):
        (root / name).write_text(name + "\n")
        self.repository_git(root, "add", "--", name)
        self.repository_git(root, "commit", "-m", "private subject " + name)
        return self.repository_git(root, "rev-parse", "HEAD")

    def other_repo(self, name="other"):
        root = self.directory / name
        root.mkdir()
        self.repository_git(root, "init", "-b", "other-branch")
        self.repository_git(
            root, "remote", "add", "origin", f"git@github.com:fixture/{name}.git"
        )
        return root, self.commit_in(root)

    def add(self, path, repo, commit, *extra, lease=True, home=None):
        command = [
            str(self.bundle / "bin/obsidian-mcp-native"),
            "add-commit",
            "--home",
            str(home or path.parents[1]),
            "--session",
            path.stem,
            "--repo",
            str(repo),
            "--commit",
            commit,
            *extra,
        ]
        with open(self.directory / "lease", "w") as stream:
            environment = dict(self.environment)
            if lease is True:
                environment["OBSIDIAN_CAPTURE_LEASE_FD"] = str(stream.fileno())
            elif lease:
                environment["OBSIDIAN_CAPTURE_LEASE_FD"] = lease
            return subprocess.run(
                command,
                env=environment,
                pass_fds=(stream.fileno(),),
                text=True,
                capture_output=True,
                timeout=60,
            )

    def added(self, path, repo, commit, *extra):
        result = self.add(path, repo, commit, *extra)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def assert_refused(self, path, result, code, commit):
        before = self.frozen
        self.assertEqual(result.returncode, 64, result.stdout)
        self.assertIn(code, result.stderr)
        self.assertEqual(path.read_bytes(), before)
        self.assertFalse((path.parents[1] / "commit-claims" / commit).exists())

    def freeze(self, path):
        self.frozen = path.read_bytes()

    def test_add_commit_creates_one_pending_entry_from_git_data(self):
        path = self.start()
        root, commit = self.other_repo()
        result = self.added(path, root, commit)
        self.assertEqual(result["status"], "pending")
        state = json.loads(path.read_text())
        self.assertEqual(state["commits"], {})
        ((key, entry),) = state["outside_commits"].items()
        self.assertEqual(result["commit_id"], key)
        self.assertEqual(entry["status"], "pending")
        self.assertEqual(entry["event"]["registration"], "agent")
        self.assertEqual(entry["event"]["repository"], str(root))
        self.assertEqual(entry["metadata"]["org_repo"], "fixture/other")
        self.assertEqual(entry["metadata"]["files"], ["note.txt"])
        target = "Projects/Development/fixture/other/2026-11-03.md"
        self.assertEqual(entry["capture_path"], target)
        self.assertEqual(result["arguments"]["target_path"], target)
        self.assertEqual(result["arguments"]["skip_if_hash"], commit)
        self.assertTrue((path.parents[1] / "commit-claims" / commit).is_file())

    def test_add_commit_twice_returns_already_pending(self):
        path = self.start()
        root, commit = self.other_repo()
        first = self.added(path, root, commit)
        before = path.read_bytes()
        self.assertEqual(
            self.added(path, root, commit),
            dict(
                status="already_pending",
                commit_id=first["commit_id"],
                entry_status="pending",
                capture_path="Projects/Development/fixture/other/2026-11-03.md",
            ),
        )
        self.assertEqual(
            self.added(path, root, commit, "--path", "CEO/x.md")["commit_id"],
            first["commit_id"],
        )
        self.assertEqual(path.read_bytes(), before)
        state = json.loads(before)
        state["outside_commits"][first["commit_id"]]["status"] = "committed"
        path.write_text(json.dumps(state))
        self.assertEqual(
            self.added(path, root, commit)["entry_status"], "committed"
        )

    def test_add_commit_same_hash_in_another_repository_is_not_a_duplicate(self):
        path = self.start()
        root, commit = self.other_repo()
        entry = self.outside_entry(commit)
        entry["metadata"]["org_repo"] = "fixture/else"
        self.put_outside(path, entry)
        self.assertEqual(self.added(path, root, commit)["status"], "pending")

    def test_add_commit_refuses_malformed_outside_state(self):
        path = self.start()
        root, commit = self.other_repo()
        self.put_outside(path, dict(status="pending"))
        self.freeze(path)
        self.assert_refused(
            path, self.add(path, root, commit), "DRAIN_STATE_INVALID", commit
        )

    def test_add_commit_of_a_watched_project_commit_is_already_pending(self):
        path = self.start()
        commit = self.commit_in(self.project)
        self.hook("Stop", stop_hook_active=False)
        ((key, watched),) = json.loads(path.read_text())["commits"].items()
        self.assertEqual(
            self.added(path, self.project, commit),
            dict(
                status="already_pending",
                commit_id=key,
                entry_status="pending",
                capture_path=watched["capture_path"],
            ),
        )
        self.assertNotIn("outside_commits", json.loads(path.read_text()))

    def test_add_commit_of_an_unseen_project_commit_leaves_it_to_the_watcher(self):
        path = self.start()
        commit = self.commit_in(self.project)
        self.freeze(path)
        self.assert_refused(
            path,
            self.add(path, self.project, commit),
            "PROJECT_REPOSITORY_WATCHED",
            commit,
        )
        self.hook("Stop", stop_hook_active=False)
        state = json.loads(path.read_text())
        self.assertEqual(
            [p["event"]["commit"] for p in state["commits"].values()], [commit]
        )

    def test_add_commit_claimed_by_another_session(self):
        path = self.start()
        self.hook("UserPromptSubmit", session_id="session-2", prompt="Other")
        second = path.with_name(self.session_key("session-2") + ".json")
        root, commit = self.other_repo()
        self.added(path, root, commit)
        before = second.read_bytes()
        self.assertEqual(
            self.added(second, root, commit),
            dict(
                status="already_claimed",
                note="another session holds this commit; nothing to save here",
            ),
        )
        self.assertEqual(second.read_bytes(), before)

    def test_add_commit_requires_the_lease(self):
        path = self.start()
        root, commit = self.other_repo()
        self.freeze(path)
        for lease in (False, "987", "not-a-number"):
            with self.subTest(lease=lease):
                self.assert_refused(
                    path,
                    self.add(path, root, commit, lease=lease),
                    "LEASE_REQUIRED",
                    commit,
                )

    def test_add_commit_refuses_subdirectory_relative_and_short_hash(self):
        path = self.start()
        root, commit = self.other_repo()
        (root / "nested").mkdir()
        self.freeze(path)
        self.assert_refused(
            path,
            self.add(path, "other", commit),
            "REPOSITORY_NOT_ABSOLUTE",
            commit,
        )
        for repo, value in (
            (root / "nested", commit),
            (root, commit[:12]),
            (self.directory / "missing", commit),
        ):
            with self.subTest(repo=str(repo), commit=value):
                self.assert_refused(
                    path,
                    self.add(path, repo, value),
                    "COMMIT_EVENT_REJECTED",
                    commit,
                )

    def test_add_commit_refuses_directory_mode_codex_and_unknown_session(self):
        self.configure()
        root, commit = self.other_repo()
        plain = self.directory / "plain"
        plain.mkdir()
        self.hook("UserPromptSubmit", cwd=str(plain), prompt="Work")
        (path,) = self.state_paths()
        self.freeze(path)
        self.assert_refused(
            path, self.add(path, root, commit), "DIRECTORY_SESSION_ONLY", commit
        )
        unknown = path.with_name(self.session_key("nobody") + ".json")
        result = self.add(unknown, root, commit)
        self.assertEqual(result.returncode, 64)
        self.assertIn("SESSION_BINDING_REQUIRED", result.stderr)
        self.home = self.directory / "codex-profile"
        NativeCaptureFixture.configure(self)
        result = self.add(path, root, commit, home=self.home)
        self.assertEqual(result.returncode, 64)
        self.assertIn("ADD_COMMIT_HOST_UNSUPPORTED", result.stderr)

    def test_add_commit_destination_rules(self):
        routes = self.directory / "routes.json"
        routes.write_text(
            json.dumps(
                {
                    "fixture/routed": "Notes/Routed/{date}.md",
                    "fixture/diary": "Daily/Routed/{date}.md",
                }
            )
        )
        routes.chmod(0o600)
        self.configure("--commit-routes", str(routes))
        self.hook("UserPromptSubmit", prompt="Work")
        (path,) = self.state_paths()
        root, commit = self.other_repo()
        self.freeze(path)
        for target in (
            "Daily/x.md",
            "daily/x.md",
            "Journal/x.md",
            "journal/x.md",
            "Profile/x.md",
            "CEO/x.md",
            "ceo/x.md",
            "Projects/Development/../CEO/x.md",
            "Inbox/x.md",
            "Daily/Routed/x.md",
            "/Projects/Development/x.md",
            "Projects/Development/x.txt",
        ):
            with self.subTest(target=target):
                self.assert_refused(
                    path,
                    self.add(path, root, commit, "--path", target),
                    "DESTINATION_NOT_ALLOWED",
                    commit,
                )
        diary, diary_commit = self.other_repo("diary")
        self.assert_refused(
            path,
            self.add(path, diary, diary_commit),
            "DESTINATION_NOT_ALLOWED",
            diary_commit,
        )
        routed, routed_commit = self.other_repo("routed")
        self.assertEqual(
            self.added(path, routed, routed_commit)["arguments"]["target_path"],
            "Notes/Routed/2026-11-03.md",
        )
        for index, target in enumerate(
            ("Projects/Development/fixture/chosen.md", "Notes/Routed/chosen.md")
        ):
            with self.subTest(target=target):
                chosen = self.commit_in(root, f"chosen-{index}.txt")
                self.assertEqual(
                    self.added(path, root, chosen, "--path", target)["arguments"][
                        "target_path"
                    ],
                    target,
                )

    def test_add_commit_refuses_the_configured_daily_folder_even_when_routed(self):
        routes = self.directory / "routes.json"
        routes.write_text(json.dumps({"fixture/diary": "Log/Routed/{date}.md"}))
        routes.chmod(0o600)
        self.configure("--daily-folder", "Log", "--commit-routes", str(routes))
        self.hook("UserPromptSubmit", prompt="Work")
        (path,) = self.state_paths()
        root, commit = self.other_repo()
        self.freeze(path)
        for target in ("Log/Routed/x.md", "log/Routed/x.md"):
            with self.subTest(target=target):
                self.assert_refused(
                    path,
                    self.add(path, root, commit, "--path", target),
                    "DESTINATION_NOT_ALLOWED",
                    commit,
                )

    def test_add_commit_limit_counts_only_open_entries(self):
        path = self.start()
        root, commit = self.other_repo()
        for index in range(16):
            self.put_outside(
                path, self.outside_entry(f"{index:040x}"), key=f"{index:064x}"
            )
        self.freeze(path)
        self.assert_refused(
            path, self.add(path, root, commit), "OUTSIDE_LIMIT", commit
        )
        state = json.loads(path.read_text())
        state["outside_commits"][f"{0:064x}"]["status"] = "committed"
        path.write_text(json.dumps(state))
        self.assertEqual(self.added(path, root, commit)["status"], "pending")


    def add_other(self, path):
        root, commit = self.other_repo()
        result = self.added(path, root, commit)
        arguments = dict(result["arguments"])
        arguments["content"] += "\n- Changed the other project\n- Ran its checks"
        return root, result["commit_id"], arguments

    def append_call(self, arguments, call="outside-write"):
        return dict(
            tool_name="mcp__obsidian-write__obsidian_daily_append",
            tool_use_id=call,
            tool_input=arguments,
        )

    def append_receipt(self, call, **changes):
        receipt = dict(self.commit_receipt(call["tool_input"]), **changes)
        return self.hook("PostToolUse", **call, tool_response=json.dumps(receipt))

    def entry(self, path, key):
        return json.loads(path.read_text())["outside_commits"][key]

    def skip_commit(self, path, key):
        return self.cli(
            "skip",
            "--home",
            str(path.parents[1]),
            "--session",
            path.stem,
            "--commit",
            key,
            "--reason",
            "no_meaningful_work",
        )

    def assert_denied(self, output, code):
        specific = output.get("hookSpecificOutput", {})
        self.assertEqual(specific.get("permissionDecision"), "deny", output)
        self.assertIn(code, specific["permissionDecisionReason"])

    def test_outside_save_flow_ends_committed(self):
        path = self.start()
        self.save(path)
        _, key, arguments = self.add_other(path)
        call = self.append_call(arguments)
        self.assertEqual(self.hook("PreToolUse", **call), {})
        self.assertEqual(self.entry(path, key)["in_flight"], "outside-write")
        self.append_receipt(call)
        self.assertEqual(self.entry(path, key)["status"], "committed")
        self.assertTrue(self.drain()["quiescent"])

    def test_outside_save_after_new_commits_in_that_repo(self):
        path = self.start()
        root, key, arguments = self.add_other(path)
        self.commit_in(root, "later.txt")
        call = self.append_call(arguments)
        self.assertEqual(self.hook("PreToolUse", **call), {})
        self.append_receipt(call)
        self.assertEqual(self.entry(path, key)["status"], "committed")

    def test_outside_changed_arguments_are_denied(self):
        path = self.start()
        _, key, arguments = self.add_other(path)
        forged = dict(arguments, target_path="Projects/Development/forged.md")
        self.assert_denied(
            self.hook("PreToolUse", **self.append_call(forged)),
            "COMMIT_PAYLOAD_CHANGED",
        )
        self.assertNotIn("native_arguments", self.entry(path, key))
        self.assertEqual(self.hook("PreToolUse", **self.append_call(arguments)), {})
        changed = dict(arguments, content=arguments["content"] + "\n- Another")
        self.assert_denied(
            self.hook("PreToolUse", **self.append_call(changed)),
            "COMMIT_PAYLOAD_CHANGED",
        )

    def test_outside_bad_receipt_keeps_recovery_and_retry_reopens_it(self):
        path = self.start()
        self.save(path)
        _, key, arguments = self.add_other(path)
        call = self.append_call(arguments)
        self.hook("PreToolUse", **call)
        self.append_receipt(call, path="Other/forged.md")
        self.assertEqual(self.entry(path, key)["status"], "pending")
        self.assertTrue(self.entry(path, key)["recovery"])
        self.assertFalse(self.drain()["quiescent"])
        retried = self.cli(
            "retry",
            "--home",
            str(path.parents[1]),
            "--session",
            path.stem,
            "--commit",
            key,
            "--payload-sha256",
            self.entry(path, key)["payload_digest"],
            "--verification",
            "authoritative-path-inspected",
        )
        self.assertEqual(retried.returncode, 0, retried.stderr)
        self.assertEqual(json.loads(retried.stdout)["arguments"], arguments)
        again = self.append_call(arguments, "reviewed-write")
        self.assertEqual(self.hook("PreToolUse", **again), {})
        self.append_receipt(again)
        self.assertEqual(self.entry(path, key)["status"], "committed")

    def test_outside_save_when_the_repository_is_gone_stays_skippable(self):
        path = self.start()
        root, key, arguments = self.add_other(path)
        shutil.rmtree(root)
        self.assert_denied(
            self.hook("PreToolUse", **self.append_call(arguments)),
            "COMMIT_EVENT_REJECTED",
        )
        self.assertIn(
            "skip the entry if it is gone",
            json.dumps(
                self.hook("PreToolUse", **self.append_call(arguments, "again"))
            ),
        )
        entry = self.entry(path, key)
        self.assertEqual(entry["status"], "pending")
        self.assertNotIn("in_flight", entry)
        skipped = self.skip_commit(path, key)
        self.assertEqual(skipped.returncode, 0, skipped.stderr)
        self.assertEqual(self.entry(path, key)["status"], "skipped")

    def test_outside_save_from_another_cwd_leaves_the_entry_pending(self):
        path = self.start()
        root, key, arguments = self.add_other(path)
        before = path.read_bytes()
        output = self.hook(
            "PreToolUse", cwd=str(root), **self.append_call(arguments)
        )
        self.assert_denied(output, "SESSION_WORKSPACE_CHANGED")
        self.assertEqual(path.read_bytes(), before)

    def test_skip_commit_leaves_the_session_disposition(self):
        path = self.start()
        _, key, _ = self.add_other(path)
        before = json.loads(path.read_text())
        skipped = self.skip_commit(path, key)
        self.assertEqual(skipped.returncode, 0, skipped.stderr)
        after = json.loads(path.read_text())
        self.assertEqual(after["disposition"], before["disposition"])
        self.assertNotIn("skip_reason", after)
        self.assertEqual(self.entry(path, key)["status"], "skipped")
        self.assertEqual(self.entry(path, key)["skip_reason"], "no_meaningful_work")
        for refused, code in (
            (key, "TURN_OR_REASON_INVALID"),
            ("f" * 64, "COMMIT_EVENT_UNAVAILABLE"),
        ):
            with self.subTest(commit=refused):
                result = self.skip_commit(path, refused)
                self.assertEqual(result.returncode, 64, result.stdout)
                self.assertIn(code, result.stderr)

    def test_skip_commit_refuses_a_project_commit(self):
        path = self.start()
        self.commit_in(self.project)
        self.hook("Stop", stop_hook_active=False)
        ((key, _),) = json.loads(path.read_text())["commits"].items()
        before = path.read_bytes()
        result = self.skip_commit(path, key)
        self.assertEqual(result.returncode, 64, result.stdout)
        self.assertIn("TURN_OR_REASON_INVALID", result.stderr)
        self.assertEqual(path.read_bytes(), before)

    def test_skip_commit_refuses_an_attempted_write(self):
        path = self.start()
        _, key, arguments = self.add_other(path)
        call = self.append_call(arguments)
        self.hook("PreToolUse", **call)
        for state in ("in flight", "recovery"):
            with self.subTest(state=state):
                before = path.read_bytes()
                result = self.skip_commit(path, key)
                self.assertEqual(result.returncode, 64, result.stdout)
                self.assertIn(
                    "ATTEMPTED_WRITE_CANNOT_BE_POLICY_SKIPPED", result.stderr
                )
                self.assertEqual(path.read_bytes(), before)
            if state == "in flight":
                self.append_receipt(call, path="Other/forged.md")


    ADD_COMMIT = ["/usr/bin/python3", "/fixture dir/capture-owner.py", "add-commit"]

    def offer_command(self, path):
        return shlex.join(
            [
                *self.ADD_COMMIT,
                "--home",
                str(path.parents[1]),
                "--session",
                path.stem,
            ]
        )

    def additional(self, output):
        return output.get("hookSpecificOutput", {}).get("additionalContext", "")

    def bash(self, command, call="shell-call"):
        return self.hook(
            "PreToolUse",
            tool_name="Bash",
            tool_use_id=call,
            tool_input={"command": command},
        )

    def assert_runs_unchanged(self, output):
        specific = output.get("hookSpecificOutput", {})
        self.assertNotIn("permissionDecision", specific, output)
        self.assertNotIn("updatedInput", specific, output)

    def pending_project_commit(self):
        path = self.start()
        self.commit_in(self.project)
        self.hook("Stop", stop_hook_active=False)
        self.assertEqual(len(json.loads(path.read_text())["commits"]), 1)
        return path

    def test_prompt_guidance_offers_add_commit_with_session_filled_in(self):
        self.environment["OBSIDIAN_CAPTURE_ADD_COMMIT"] = json.dumps(self.ADD_COMMIT)
        self.configure()
        prompted = self.additional(self.hook("UserPromptSubmit", prompt="Work"))
        (path,) = self.state_paths()
        expected = self.offer_command(path) + " --repo "
        self.assertIn(expected, prompted)
        self.assertIn("Subagents report", prompted)
        self.assertIn(
            expected, self.additional(self.hook("SessionStart", source="resume"))
        )

    def test_no_offer_without_the_plugin_prefix_or_for_directory_or_codex(self):
        self.configure()
        for value in (
            None,
            "not json",
            "[]",
            json.dumps("add-commit"),
            json.dumps(["relative", "/x", "add-commit"]),
            json.dumps(["/x", "relative", "add-commit"]),
            json.dumps(["/x", "/y", 3]),
        ):
            with self.subTest(prefix=value):
                if value is None:
                    self.environment.pop("OBSIDIAN_CAPTURE_ADD_COMMIT", None)
                else:
                    self.environment["OBSIDIAN_CAPTURE_ADD_COMMIT"] = value
                output = self.hook(
                    "UserPromptSubmit", session_id=f"s-{value}", prompt="Work"
                )
                self.assertIn("obsidian_keeper_save", self.additional(output))
                self.assertNotIn("add-commit", self.additional(output))
                self.assertEqual(
                    "OBSIDIAN_CAPTURE_ADD_COMMIT is set but invalid"
                    in self.additional(output),
                    value is not None,
                )
        self.environment["OBSIDIAN_CAPTURE_ADD_COMMIT"] = json.dumps(self.ADD_COMMIT)
        plain = self.directory / "plain"
        plain.mkdir()
        output = self.hook(
            "UserPromptSubmit", cwd=str(plain), session_id="plain", prompt="Work"
        )
        self.assertNotIn("add-commit", self.additional(output))
        self.home = self.directory / "codex-profile"
        NativeCaptureFixture.configure(self)
        output = self.cli(
            "hook",
            "--home",
            str(self.home),
            payload=NativeCaptureFixture.event(self, "UserPromptSubmit", prompt="x"),
        )
        self.assertIn("obsidian_keeper_save", output.stdout)
        self.assertNotIn("add-commit", output.stdout)

    def test_retained_guidance_in_a_directory_session_has_no_offer(self):
        self.environment["OBSIDIAN_CAPTURE_ADD_COMMIT"] = json.dumps(self.ADD_COMMIT)
        self.configure()
        plain = self.directory / "plain"
        plain.mkdir()
        self.hook("UserPromptSubmit", cwd=str(plain), prompt="Work")
        retained = self.additional(self.next_prompt(cwd=str(plain)))
        self.assertIn("PREVIOUS_CAPTURE_UNRESOLVED", retained)
        self.assertNotIn("add-commit", retained)

    def test_own_project_commit_named_with_dash_c_is_not_another_repository(self):
        self.environment["OBSIDIAN_CAPTURE_ADD_COMMIT"] = json.dumps(self.ADD_COMMIT)
        self.pending_project_commit()
        (self.project / "nested").mkdir()
        for target in (self.project, self.project / "nested"):
            with self.subTest(target=target.name):
                output = self.bash(f"git -C {shlex.quote(str(target))} commit -m x")
                self.assertNotIn("another repository", json.dumps(output))

    def test_other_repository_note_reports_an_invalid_wrapper_variable(self):
        self.environment["OBSIDIAN_CAPTURE_ADD_COMMIT"] = "not json"
        self.pending_project_commit()
        root, _ = self.other_repo()
        output = self.bash(f"git -C {shlex.quote(str(root))} commit -m x")
        self.assert_runs_unchanged(output)
        self.assertIn(
            "OBSIDIAN_CAPTURE_ADD_COMMIT is set but invalid", self.additional(output)
        )

    def test_stop_with_nothing_pending_is_not_blocked_by_the_offer(self):
        self.environment["OBSIDIAN_CAPTURE_ADD_COMMIT"] = json.dumps(self.ADD_COMMIT)
        path = self.start()
        self.save(path)
        self.assertEqual(self.hook("Stop", stop_hook_active=False), {})

    def test_stop_lists_an_open_outside_entry_in_each_new_turn(self):
        path = self.start()
        _, key, arguments = self.add_other(path)
        for turn in ("first", "second"):
            with self.subTest(turn=turn):
                self.save(path, call=f"save-{turn}")
                output = self.hook("Stop", stop_hook_active=False)
                self.assertEqual(output.get("decision"), "block", output)
                self.assertIn(arguments["skip_if_hash"], output["reason"])
                self.assertIn(f"--commit {key} --reason", output["reason"])
                self.assertIn("project root", output["reason"])
                self.next_prompt()

    def test_in_flight_outside_guidance_gives_retry_and_no_skip(self):
        path = self.start()
        self.save(path)
        _, key, arguments = self.add_other(path)
        self.hook("PreToolUse", **self.append_call(arguments))
        output = self.hook("Stop", stop_hook_active=False)
        self.assertIn("authoritative-path-inspected", output["reason"])
        self.assertNotIn(f"--commit {key} --reason", output["reason"])

    def test_other_repository_commit_is_not_denied_while_a_project_commit_is_pending(
        self,
    ):
        self.environment["OBSIDIAN_CAPTURE_ADD_COMMIT"] = json.dumps(self.ADD_COMMIT)
        path = self.pending_project_commit()
        root, _ = self.other_repo()
        before = json.loads(path.read_text())["snapshots"]
        for message in ('plain', '"a; b & c $ d | e"', '"first line\nsecond"'):
            with self.subTest(message=message):
                output = self.bash(
                    f"git -C {shlex.quote(str(root))} commit -m {message}"
                )
                self.assert_runs_unchanged(output)
                self.assertIn("add-commit", self.additional(output))
                self.assertNotIn("prevents capture wrapping", self.additional(output))
        self.assertEqual(json.loads(path.read_text())["snapshots"], before)

    def test_chained_and_substituted_commits_stay_denied_while_pending(self):
        self.pending_project_commit()
        root, _ = self.other_repo()
        quoted = shlex.quote(str(root))
        for command in (
            f"git -C {quoted} commit -m a && git commit -m b",
            f'git -C {quoted} commit -m "$(git commit -m b)"',
            f"git -C {quoted} -c user.name=x commit -m a",
            "git commit -m b",
        ):
            with self.subTest(command=command):
                warning = self.assert_bash_advisory(self.bash(command))
                self.assertIn("prevents capture wrapping", warning)
                self.assertIn("Save or skip the pending capture first", warning)

    def test_printed_add_commit_command_passes_pretooluse_unchanged(self):
        self.environment["OBSIDIAN_CAPTURE_ADD_COMMIT"] = json.dumps(self.ADD_COMMIT)
        path = self.pending_project_commit()
        root, commit = self.other_repo()
        command = shlex.join(
            [*shlex.split(self.offer_command(path)), "--repo", str(root), "--commit", commit]
        )
        self.assert_runs_unchanged(self.bash(command, "pending-call"))
        retained = self.additional(self.next_prompt())
        self.assertIn("PREVIOUS_CAPTURE_UNRESOLVED", retained)
        self.assertIn(self.offer_command(path) + " --repo ", retained)
        self.assert_runs_unchanged(self.bash(command, "paused-call"))


if __name__ == "__main__":
    unittest.main()
