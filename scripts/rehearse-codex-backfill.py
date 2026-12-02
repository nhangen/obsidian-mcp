#!/usr/bin/env python3
"""Run a disposable Mac/local rehearsal of Codex capture backfill without touching live profiles."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[1]


def tree_digest(root: Path) -> dict[str, tuple[int, str]] | None:
    if not root.exists():
        return None
    snap: dict[str, tuple[int, str]] = {}
    for current_root, dirs, files in os.walk(root, followlinks=False):
        current = Path(current_root)
        dirs.sort()
        for name in sorted(files):
            path = current / name
            if path.is_symlink():
                continue
            rel = str(path.relative_to(root))
            try:
                stat = path.lstat()
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
            except OSError:
                continue
            snap[rel] = (stat.st_mtime_ns, digest)
    return snap


def write_rollout(codex_home: Path, raw_id: str, cwd: Path, *, meaningful: bool = True) -> None:
    sessions_dir = codex_home / "sessions" / "2026" / "12" / "01"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    path = sessions_dir / f"rollout-2026-12-01T10-00-00-{raw_id}.jsonl"
    records = [
        {"type": "session_meta", "payload": {"id": raw_id, "cwd": str(cwd)}},
        {"type": "turn_context", "payload": {"turn_id": "turn-1", "cwd": str(cwd)}},
    ]
    if meaningful:
        records.extend(
            [
                {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": f"Rehearsal task {raw_id}"}],
                    },
                },
                {
                    "type": "response_item",
                    "payload": {"type": "function_call", "name": "run_command"},
                },
                {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": f"Completed {raw_id}."}],
                    },
                },
            ]
        )
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")


def run_rehearsal(live_profile: Path | None) -> dict:
    live_before = tree_digest(live_profile) if live_profile else None
    with tempfile.TemporaryDirectory(prefix="obsidian-backfill-rehearsal-") as tmp:
        base = Path(tmp).resolve()
        bundle = base / "client"
        subprocess.run(
            [
                sys.executable,
                str(ROOT / "scripts" / "pack-obsidian-mcp-client.py"),
                "--output",
                str(bundle),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        digest = hashlib.sha256((bundle / "release.json").read_bytes()).hexdigest()
        native_bin = bundle / "bin" / "obsidian-mcp-native"
        home = base / "attached-profile"
        codex_home = base / "codex-home"
        codex_home.mkdir()
        vault = base / "vault"
        (vault / "Sessions").mkdir(parents=True)
        (vault / "Journal").mkdir(parents=True)
        workspace = base / "workspace"
        workspace.mkdir()
        runtime_home = base / "runtime-home"
        runtime_home.mkdir()

        env = {
            **os.environ,
            "HOME": str(runtime_home),
            "CODEX_HOME": str(codex_home),
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        for kind in ("CONFIG", "DATA", "STATE", "CACHE"):
            env[f"XDG_{kind}_HOME"] = str(runtime_home / kind.lower())

        def cli(*args: str) -> dict:
            proc = subprocess.run(
                [sys.executable, str(native_bin), *args],
                env=env,
                check=True,
                capture_output=True,
                text=True,
            )
            return json.loads(proc.stdout)

        cli(
            "attach",
            "--host",
            "codex",
            "--scope",
            "user",
            "--home",
            str(home),
            "--folder",
            "Sessions",
            "--daily-folder",
            "Journal",
            "--release-sha256",
            digest,
        )

        for raw_id, create_rollout in (
            ("rehearsal-eligible-1", True),
            ("rehearsal-eligible-2", True),
            ("rehearsal-blocked-unmatched", False),
        ):
            event = {
                "hook_event_name": "UserPromptSubmit",
                "session_id": raw_id,
                "turn_id": "turn-1",
                "cwd": str(workspace),
                "prompt": f"Work on {raw_id}",
            }
            subprocess.run(
                [sys.executable, str(native_bin), "hook", "--home", str(home)],
                input=json.dumps(event),
                env=env,
                check=True,
                capture_output=True,
                text=True,
            )
            if create_rollout:
                write_rollout(codex_home, raw_id, workspace)

        home_before_dry = tree_digest(home)
        vault_before_dry = tree_digest(vault)
        dry = cli("backfill", "--home", str(home), "--codex-home", str(codex_home), "--dry-run")
        assert dry["status"] == "dry_run"
        assert dry["total_records"] == 3
        assert dry["eligible_count"] == 2
        assert dry["manual_review_count"] == 1
        assert tree_digest(home) == home_before_dry
        assert tree_digest(vault) == vault_before_dry

        applied = cli(
            "backfill",
            "--home",
            str(home),
            "--codex-home",
            str(codex_home),
            "--apply",
            "--limit",
            "2",
            "--vault",
            str(vault),
        )
        assert applied["status"] == "applied"
        assert applied["saved_count"] == 2
        assert applied["failed_count"] == 0

        vault_after_apply = tree_digest(vault)
        rerun = cli(
            "backfill",
            "--home",
            str(home),
            "--codex-home",
            str(codex_home),
            "--apply",
            "--sessions",
            applied["saved"][0]["session"],
            "--vault",
            str(vault),
        )
        assert rerun["attempted_count"] == 0
        assert rerun["skipped_existing_count"] == 1
        assert tree_digest(vault) == vault_after_apply

    if live_profile is not None:
        assert tree_digest(live_profile) == live_before, "Live profile was modified!"

    return {
        "status": "ok",
        "platform": platform.system(),
        "machine": platform.machine(),
        "live_profile_checked": str(live_profile) if live_profile else None,
        "live_profile_untouched": live_profile is not None,
        "dry_run_total": dry["total_records"],
        "applied_saved": applied["saved_count"],
        "rerun_skipped_existing": rerun["skipped_existing_count"],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live-profile", type=Path, default=None)
    args = parser.parse_args()
    result = run_rehearsal(args.live_profile)
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
