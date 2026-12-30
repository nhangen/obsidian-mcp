import assert from "node:assert/strict";
import { spawn, spawnSync } from "node:child_process";
import { access, chmod, mkdir, mkdtemp, readFile, readdir, rename, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { once } from "node:events";
import { setTimeout as delay } from "node:timers/promises";
import { dirname, join, resolve } from "node:path";
import { test } from "node:test";
import { pathToFileURL } from "node:url";
import { keeperDiagnostics, keeperProgress, keeperSave, noteWrittenStopOutcome, writeOutput } from "../src/stdio.mjs";

import { stopChild } from "./helpers/child.mjs";

const packageRoot = resolve(dirname(new URL(import.meta.url).pathname), "..");
const contract = JSON.parse(await readFile(join(packageRoot, "contract.json"), "utf8"));

const keyed = Object.freeze({
  status: "failed",
  request_id: "req-1",
  idempotency_key: "key-1",
  path: "Inbox/Note.md",
  affected_paths: ["Inbox/Note.md", "Inbox/INDEX.md"],
  warnings: [],
  recovery: { required: false, action: "" },
  error_code: null,
  retryable: false,
});
const keyless = Object.freeze({ ...keyed, idempotency_key: "" });

function assertContract(outcome) {
  const result = writeOutput.safeParse(outcome);
  assert.ok(result.success, `${JSON.stringify(result.error?.issues)} ${JSON.stringify(outcome)}`);
}

test("subprocess caps default to 25 s for keeper saves, 10 s for daily appends, 5 s for commit metadata", { timeout: 30_000 }, () => {
  // A clean environment: none of the cap settings inherited from the runner.
  const env = Object.fromEntries(Object.entries(process.env).filter(([key]) => !/_TIMEOUT_MS$/.test(key)));
  const result = spawnSync(process.execPath, ["--input-type=module", "-e",
    `const m = await import(${JSON.stringify(pathToFileURL(join(packageRoot, "src", "stdio.mjs")).href)});
     process.stdout.write(JSON.stringify(m.subprocessTimeouts));`], { env, encoding: "utf8", timeout: 20_000 });
  assert.equal(result.status, 0, result.stderr);
  const defaults = JSON.parse(result.stdout);
  assert.deepEqual(defaults, { commitMeta: 5_000, keeperSave: 25_000, dailyAppend: 10_000 });
  assert.deepEqual({
    commitMeta: contract.limits.commitMetaTimeoutMsDefault,
    keeperSave: contract.limits.keeperSaveTimeoutMsDefault,
    dailyAppend: contract.limits.dailyAppendTimeoutMsDefault,
  }, defaults);
  assert.equal(contract.limits.subprocessTimeoutMs, undefined, "no single cap applies to every subprocess");
});

test("the real keeper emits every progress marker the parser knows", { timeout: 30_000 }, async (t) => {
  const vault = await mkdtemp(join(tmpdir(), "keeper-markers-"));
  t.after(() => rm(vault, { recursive: true, force: true }));
  await mkdir(join(vault, "Inbox"));
  await mkdir(join(vault, "Daily"));
  const result = spawnSync("bash", [
    join(packageRoot, "helpers", "keeper"), "insert", "--vault", vault, "--target", "Inbox/Markers.md", "--title", "Markers",
    "--request-id", "markers", "--idempotency-key", "markers-1", "--session-link-date", "2026-12-29", "--daily-path", "Daily", "--format", "json",
  ], { env: { ...process.env, KEEPER_PROGRESS_TOKEN: "tok" }, input: "Body", encoding: "utf8", timeout: 25_000 });
  assert.equal(result.status, 0, result.stderr);
  const markers = result.stderr.split("\n").filter((line) => line.startsWith("keeper-progress "));
  assert.deepEqual(markers, [
    "keeper-progress tok: note-written pending=index,daily-link,idempotency",
    "keeper-progress tok: index-written",
    "keeper-progress tok: daily-link-written",
    "keeper-progress tok: idempotency-written",
  ]);
  const steps = ["INDEX", "daily Session Link", "idempotency record (retry with the same idempotency_key)"];
  for (let count = 1; count <= markers.length; count++) {
    assert.deepEqual(keeperProgress(markers.slice(0, count).join("\n"), "tok"), { noteWritten: true, unfinished: steps.slice(count - 1) });
  }
});

test("progress parser accepts only this run's token and the pinned events", { timeout: 10_000 }, () => {
  const stderr = [
    "keeper-progress other: index-written",                  // another run's token
    "keeper-progress: note-written pending=index",           // untagged
    "vault_index_plan: skipping TSV-incompatible filename: x\\nkeeper-progress tok: index-written",
    "keeper-progress tok: note-written pending=index,future-step,idempotency",
    "keeper-progress tok: index-written trailing",           // not an exact event
    "keeper-progress tok: future-step-written",              // unknown event: ignored
  ].join("\n");
  assert.deepEqual(keeperProgress(stderr, "tok"), {
    noteWritten: true,
    unfinished: ["INDEX", "future-step", "idempotency record (retry with the same idempotency_key)"],
  });
  assert.deepEqual(keeperProgress(`${stderr}\nkeeper-progress tok: index-written\nkeeper-progress tok: idempotency-written`, "tok"),
    { noteWritten: true, unfinished: ["future-step"] });
  assert.deepEqual(keeperProgress("keeper-progress tok: index-written", "tok"), { noteWritten: false, unfinished: [] });
});

test("keeper diagnostics drop progress markers and keep everything else", { timeout: 10_000 }, () => {
  const stderr = "keeper: partial — Inbox/Note.md was written\nkeeper-progress tok: note-written pending=index\nkeeper-progress tok: index-written\nkeeper: detail";
  assert.equal(keeperDiagnostics(stderr), "keeper: partial — Inbox/Note.md was written\nkeeper: detail");
  assert.doesNotMatch(keeperDiagnostics(stderr), /keeper-progress/);
});

test("a keeper save with session_link_date reports the daily link as unfinished after a stop", () => {
  const stderr = "keeper-progress tok: note-written pending=index,daily-link\nkeeper-progress tok: index-written";
  assert.deepEqual(keeperProgress(stderr, "tok"), { noteWritten: true, unfinished: ["daily Session Link"] });
  const stopped = noteWrittenStopOutcome(keyed, "SUBPROCESS_TIMEOUT", ["daily Session Link"], "MCP_KEEPER_SAVE_TIMEOUT_MS");
  assertContract(stopped);
  assert.match(stopped.recovery.action, /daily Session Link/);
});

test("a stop after the note is written is worded by its cause and keeps the write contract", { timeout: 10_000 }, () => {
  const timeout = noteWrittenStopOutcome(keyed, "SUBPROCESS_TIMEOUT", ["INDEX"], "MCP_KEEPER_SAVE_TIMEOUT_MS");
  assertContract(timeout);
  assert.equal(timeout.status, "partial");
  assert.equal(timeout.retryable, true);
  assert.equal(timeout.recovery.action, "do not rewrite the note; raise MCP_KEEPER_SAVE_TIMEOUT_MS, then retry with the same idempotency_key to finish INDEX");
  assert.ok(timeout.warnings.includes("raise MCP_KEEPER_SAVE_TIMEOUT_MS before retrying; the same cap would stop the retry at the same step"));

  const cancelled = noteWrittenStopOutcome(keyed, "CANCELLED", ["INDEX"], "MCP_KEEPER_SAVE_TIMEOUT_MS");
  assertContract(cancelled);
  assert.equal(cancelled.retryable, true);
  assert.equal(cancelled.recovery.action, "do not rewrite the note; retry with the same idempotency_key to finish INDEX");
  assert.deepEqual(cancelled.warnings, ["keeper write was cancelled after the note was written to Inbox/Note.md; unfinished: INDEX"]);
  assert.doesNotMatch(JSON.stringify(cancelled), /raise|more time|MCP_KEEPER_SAVE_TIMEOUT_MS/);

  const limited = noteWrittenStopOutcome(keyed, "SUBPROCESS_OUTPUT_LIMIT", [], "MCP_KEEPER_SAVE_TIMEOUT_MS");
  assertContract(limited);
  assert.equal(limited.recovery.action, "do not rewrite the note; retry with the same idempotency_key to confirm the write");
  assert.deepEqual(limited.warnings, ["keeper write exceeded its output limit after the note was written to Inbox/Note.md; nothing known unfinished"]);

  const exited = noteWrittenStopOutcome(keyless, "KEEPER_PROTOCOL_ERROR", ["INDEX"], "MCP_KEEPER_SAVE_TIMEOUT_MS");
  assertContract(exited);
  assert.equal(exited.status, "failed");
  assert.equal(exited.retryable, false);
  assert.equal(exited.recovery.action, "do not rewrite the note; finish INDEX for Inbox/Note.md manually");
  assert.equal(exited.warnings[0], "keeper write exited without a result after the note was written to Inbox/Note.md; unfinished: INDEX");
});

test("a stop after the note is written carries the keeper's stderr warnings", () => {
  const stderr = [
    "keeper: warning: tags ignored: the note body already sets tags",
    "keeper-progress tok: note-written pending=index",
    "keeper: injected fault at after_note",
    "not a warning",
  ].join("\n");
  const downgraded = noteWrittenStopOutcome(keyless, "KEEPER_PROTOCOL_ERROR", ["INDEX"], "MCP_KEEPER_SAVE_TIMEOUT_MS", stderr);
  assertContract(downgraded);
  assert.deepEqual(downgraded.warnings, [
    "keeper write exited without a result after the note was written to Inbox/Note.md; unfinished: INDEX",
    "tags ignored: the note body already sets tags",
    "partial write has no idempotency key; verify affected_paths before manual recovery",
  ]);

  const keyedStop = noteWrittenStopOutcome(keyed, "CANCELLED", ["INDEX"], "MCP_KEEPER_SAVE_TIMEOUT_MS", stderr);
  assertContract(keyedStop);
  assert.deepEqual(keyedStop.warnings, [
    "keeper write was cancelled after the note was written to Inbox/Note.md; unfinished: INDEX",
    "tags ignored: the note body already sets tags",
  ]);

  // Keeper writes start with no fallback warnings today; one that had them must not repeat.
  const deduped = noteWrittenStopOutcome(
    { ...keyed, warnings: ["tags ignored: the note body already sets tags"] },
    "SUBPROCESS_TIMEOUT",
    ["INDEX"],
    "MCP_KEEPER_SAVE_TIMEOUT_MS",
    stderr,
  );
  assertContract(deduped);
  assert.deepEqual(deduped.warnings, [
    "tags ignored: the note body already sets tags",
    "keeper write timed out after the note was written to Inbox/Note.md; unfinished: INDEX",
    "raise MCP_KEEPER_SAVE_TIMEOUT_MS before retrying; the same cap would stop the retry at the same step",
  ]);
});

test("a keeper that fails after writing the note reports its diagnostics without progress markers", { timeout: 30_000 }, async (t) => {
  const root = await mkdtemp(join(tmpdir(), "mcp-keeper-detail-"));
  const vault = join(root, "vault");
  await mkdir(join(vault, "Inbox"), { recursive: true });
  // The real keeper: the fault prints its own diagnostic, after the
  // note-written marker, and the keeper exits with a partial outcome.
  process.env.KEEPER_FAULT_INJECT = "after_note";
  t.after(async () => {
    delete process.env.KEEPER_FAULT_INJECT;
    await rm(root, { recursive: true, force: true });
  });
  const error = await keeperSave({ title: "Detail", body: "Detail body", folder_hint: "Inbox", idempotency_key: "detail-1", request_id: "detail" }, vault)
    .then(() => assert.fail("keeper save succeeded despite the injected fault"), (rejection) => rejection);
  assert.equal(error.outcome?.status, "partial", error.message);
  assert.match(error.message, /injected fault at after_note/);
  assert.doesNotMatch(error.message, /keeper-progress/);
});

// A keyless save the real keeper commits and then dies on before it prints its
// JSON outcome. The body sets tags and date itself, so the keeper warns twice.
async function crashedKeylessSave(t, env = {}) {
  const root = await mkdtemp(join(tmpdir(), "mcp-keeper-crash-"));
  const vault = join(root, "vault");
  await mkdir(join(vault, "Inbox"), { recursive: true });
  const faults = { KEEPER_FAULT_INJECT: "after_note", KEEPER_FAULT_MODE: "crash", ...env };
  Object.assign(process.env, faults);
  t.after(async () => {
    for (const name of Object.keys(faults)) delete process.env[name];
    await rm(root, { recursive: true, force: true });
  });
  const input = {
    title: "Crashed", folder_hint: "Inbox", tags: ["ignored"], date: "2026-01-02",
    body: "---\ntags: [own]\ndate: 2026-01-01\n---\n\nBody",
  };
  const error = await keeperSave(input, vault)
    .then(() => assert.fail("keeper save succeeded despite the injected crash"), (rejection) => rejection);
  assert.equal(error.outcome?.error_code, "KEEPER_PROTOCOL_ERROR", error.message);
  assertContract(error.outcome);
  return error.outcome;
}

test("a keyless save that crashes after the note is written returns the keeper's warnings", { timeout: 30_000 }, async (t) => {
  const outcome = await crashedKeylessSave(t);
  assert.deepEqual(outcome.warnings, [
    "keeper write exited without a result after the note was written to Inbox/Crashed.md; unfinished: INDEX",
    "tags ignored: the note body already sets tags",
    "date ignored: the note body already sets date",
    "partial write has no idempotency key; verify affected_paths before manual recovery",
  ]);
});

test("a keyless save that crashes after a failed lock release returns the manual cleanup warning", { timeout: 30_000 }, async (t) => {
  const outcome = await crashedKeylessSave(t, { KEEPER_TEST_LOCK_RELEASE_FAIL: "1" });
  assert.ok(outcome.warnings.includes("local write lock release failed; manual cleanup may be required"), JSON.stringify(outcome.warnings));
});

test("retrying a refused keyed insert preserves the note, index and daily links", async (t) => {
  const vault = await mkdtemp(join(tmpdir(), "keeper-conflict-"));
  t.after(() => rm(vault, { recursive: true, force: true }));
  await mkdir(join(vault, "Inbox"));
  await mkdir(join(vault, "Daily"));
  const notes = [
    ["Inbox/Existing.md", "Already here"],
    ["Inbox/INDEX.md", "# Index\n"],
    ["Daily/2026-11-22.md", "# Daily\n"],
  ];
  for (const [path, contents] of notes) await writeFile(join(vault, path), contents);
  const input = {
    title: "Existing", folder_hint: "Inbox", body: "Already here",
    session_link_date: "2026-11-22", idempotency_key: "existing-note",
  };
  for (let attempt = 0; attempt < 2; attempt++) {
    await assert.rejects(keeperSave(input, vault, undefined, "Daily"), (error) => {
      assert.equal(error.outcome?.status, "conflict", error.message);
      assert.equal(error.outcome.error_code, "CONFLICT");
      assert.equal(error.outcome.recovery.required, false);
      return true;
    });
    for (const [path, contents] of notes) assert.equal(await readFile(join(vault, path), "utf8"), contents);
  }
});

test("legacy append records report ambiguity without changing notes or recovery evidence", async (t) => {
  const root = await mkdtemp(join(tmpdir(), "keeper-legacy-append-"));
  t.after(() => rm(root, { recursive: true, force: true }));
  // Captured from the pre-seed keeper for Note.md, section Log, body "body".
  const recordName = "27778783c3ce5761e437589ae620eb5cd3952fe4a65de5b4870c6f3530681847";
  const legacyPayload = "d990bfee5405df53a74acbcf4865d86ccea4876a87f473338c8e9a97ab22178b";
  const pending = "pending\nappend\nabsent\nsha256:1ead7e898831ba11e65ea89c3774379179d30820857b476aa4b3eb8f83f32809";
  const seededNote = "seed\n## Log\n\nbody\n";
  const seed = join(root, "seed");
  await writeFile(seed, "seed");

  for (const [name, state, contents] of [
    ["seeded-committed", "committed", seededNote],
    ["seedless-committed", "committed", "\n## Log\n\nbody\n"],
    ["before-append", pending, null],
    ["after-append", pending, seededNote],
  ]) {
    await t.test(name, async () => {
      const vault = join(root, name);
      const recordDir = join(vault, ".obsidian", "keeper-idempotency");
      const record = join(recordDir, recordName);
      const note = join(vault, "Note.md");
      const evidence = `${legacyPayload}\n${state}\n`;
      await mkdir(recordDir, { recursive: true });
      await writeFile(record, evidence);
      if (contents !== null) await writeFile(note, contents);

      for (const seedArgs of [[], ["--init-file", seed]]) {
        const reply = spawnSync("bash", [
          join(packageRoot, "helpers", "keeper"), "append", "--vault", vault,
          "--target", "Note.md", "--section", "Log", "--idempotency-key", "legacy-fixture",
          "--request-id", "legacy-request", "--format", "json", ...seedArgs,
        ], { encoding: "utf8", input: "body", timeout: 10_000 });
        assert.equal(reply.status, 3, reply.stderr);
        const outcome = JSON.parse(reply.stdout);
        assertContract(outcome);
        assert.equal(outcome.error_code, "IDEMPOTENCY_CONFLICT");
        assert.match(outcome.warnings.join(" "), /does not record seed content/);
        assert.equal(outcome.recovery.required, state === pending);
        if (state === pending) assert.match(outcome.recovery.action, /reconcile.*do not reuse/i);
        assert.equal(await readFile(record, "utf8"), evidence);
        if (contents === null) await assert.rejects(readFile(note), { code: "ENOENT" });
        else assert.equal(await readFile(note, "utf8"), contents);
      }
    });
  }
});

test("a keyed append writes the same seed it recorded, even if the input file is replaced", { timeout: 15_000 }, async (t) => {
  const root = await mkdtemp(join(tmpdir(), "keeper-seed-snapshot-"));
  const vault = join(root, "vault");
  const seed = join(root, "seed");
  const pause = join(root, "pause");
  const staging = join(root, "tmp");
  await mkdir(vault);
  await mkdir(staging);
  await writeFile(seed, "seed A");
  const args = [
    join(packageRoot, "helpers", "keeper"), "append", "--vault", vault,
    "--target", "Note.md", "--section", "Log", "--idempotency-key", "seed-fixture",
    "--request-id", "seed-request", "--format", "json", "--init-file", seed,
  ];
  const env = { ...process.env, TMPDIR: staging };
  const child = spawn("bash", args, {
    env: { ...env, KEEPER_TEST_PAUSE_DIR: pause, KEEPER_TEST_PAUSE_POINT: "after_target_prepare" },
    stdio: ["pipe", "pipe", "pipe"],
  });
  t.after(async () => {
    await stopChild(child);
    await rm(root, { recursive: true, force: true });
  });
  const closed = once(child, "close");
  let stdout = "";
  child.stdout.setEncoding("utf8");
  child.stdout.on("data", (chunk) => { stdout += chunk; });
  child.stdin.end("body");
  let ready = false;
  for (let attempt = 0; attempt < 200 && !ready; attempt++) {
    ready = await access(join(pause, "ready")).then(() => true, () => false);
    if (!ready) await delay(20);
  }
  assert.ok(ready, "keeper reached the append fixture pause");
  const replacement = join(root, "replacement");
  await writeFile(replacement, "seed B");
  await rename(replacement, seed);
  await writeFile(join(pause, "continue"), "");
  assert.deepEqual(await closed, [0, null]);
  assert.equal(JSON.parse(stdout).status, "committed");
  const note = join(vault, "Note.md");
  assert.equal(await readFile(note, "utf8"), "seed A\n## Log\n\nbody\n");

  const retry = () => spawnSync("bash", args, { env, encoding: "utf8", input: "body", timeout: 10_000 });
  assert.equal(JSON.parse(retry().stdout).error_code, "IDEMPOTENCY_CONFLICT");
  await writeFile(seed, "seed A");
  assert.equal(JSON.parse(retry().stdout).status, "skipped");
  if (process.getuid() !== 0) {
    await chmod(seed, 0);
    const failed = retry();
    assert.equal(failed.status, 1);
    assert.match(failed.stderr, /could not read init file/);
    assert.doesNotMatch(failed.stderr, /no sha256 tool/);
  }
  assert.deepEqual(await readdir(staging), []);
  assert.equal(await readFile(note, "utf8"), "seed A\n## Log\n\nbody\n");
});

test("a keyed append reads a literal dash seed independently of stdin", async (t) => {
  const vault = await mkdtemp(join(tmpdir(), "keeper-dash-seed-"));
  t.after(() => rm(vault, { recursive: true, force: true }));
  await writeFile(join(vault, "-"), "seed");
  const reply = spawnSync("bash", [
    join(packageRoot, "helpers", "keeper"), "append", "--vault", vault,
    "--target", "Note.md", "--section", "Log", "--idempotency-key", "dash-seed",
    "--request-id", "dash-seed-request", "--format", "json", "--init-file", "-",
  ], { cwd: vault, encoding: "utf8", input: "body", timeout: 10_000 });
  assert.equal(reply.status, 0, reply.stderr);
  assert.equal(JSON.parse(reply.stdout).status, "committed");
  assert.equal(await readFile(join(vault, "Note.md"), "utf8"), "seed\n## Log\n\nbody\n");
});
