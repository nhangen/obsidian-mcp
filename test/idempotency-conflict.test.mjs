import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { createHash } from "node:crypto";
import { access, mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { test } from "node:test";
import { writeOutput } from "../src/stdio.mjs";
import { stopChild } from "./helpers/child.mjs";

const packageRoot = resolve(dirname(new URL(import.meta.url).pathname), "..");
const stdioEntrypoint = join(packageRoot, "src", "stdio.mjs");

function idempotencyRecordHash(key) {
  return createHash("sha256").update(`${key.length}:${key}\n`).digest("hex");
}

function assertBoundedConflictOutcome(response, expectedPath) {
  const outcome = response.result?.structuredContent;
  assert.ok(outcome, "conflict response must include structuredContent");
  const parsed = writeOutput.safeParse(outcome);
  assert.ok(parsed.success, `write outcome breaks its contract: ${JSON.stringify(parsed.error?.issues)} ${JSON.stringify(outcome)}`);
  assert.equal(response.result.isError, true);
  assert.equal(outcome.status, "conflict");
  assert.equal(outcome.error_code, "IDEMPOTENCY_CONFLICT");
  assert.equal(outcome.retryable, false);
  assert.equal(outcome.path, expectedPath);
  assert.equal(outcome.recovery.required, true);
  assert.ok(Buffer.byteLength(outcome.recovery.action, "utf8") <= 240, `recovery.action exceeds 240 bytes: ${outcome.recovery.action}`);
  for (const warning of outcome.warnings) {
    assert.ok(Buffer.byteLength(warning, "utf8") <= 240, `warning exceeds 240 bytes: ${warning}`);
  }
  const textPayload = JSON.parse(response.result.content[0].text);
  assert.equal(textPayload.code, "IDEMPOTENCY_CONFLICT");
  assert.equal(textPayload.status, "conflict");
  return { outcome, textPayload };
}

async function createFixtureVault() {
  const root = await mkdtemp(join(tmpdir(), "mcp-idem-conflict-"));
  const vaultPath = join(root, "vault");
  const configDir = join(root, "config");
  await mkdir(join(vaultPath, "Daily"), { recursive: true });
  await mkdir(join(vaultPath, "Inbox"), { recursive: true });
  await mkdir(configDir, { recursive: true });

  const configPath = join(configDir, "obsidian.local.md");
  await writeFile(configPath, `---\nvault_path: ${vaultPath}\ndaily_path: Daily/\n---\n`, "utf8");
  return { root, vaultPath, configPath };
}

function startStdioServer(configPath, extraEnv = {}) {
  const child = spawn(process.execPath, [stdioEntrypoint], {
    cwd: tmpdir(),
    env: { ...process.env, OBSIDIAN_LOCAL_MD: configPath, MCP_STDIO_PROFILE: "write", ...extraEnv },
    stdio: ["pipe", "pipe", "pipe"],
  });
  let stdout = "";
  let childError;
  const messages = [];
  let messageWaiter;

  child.stdout.setEncoding("utf8");
  child.stdout.on("data", (chunk) => {
    stdout += chunk;
    for (;;) {
      const newline = stdout.indexOf("\n");
      if (newline < 0) break;
      const line = stdout.slice(0, newline).trim();
      stdout = stdout.slice(newline + 1);
      if (!line) continue;
      messages.push(JSON.parse(line));
      messageWaiter?.();
      messageWaiter = undefined;
    }
  });
  child.on("error", (error) => {
    childError = error;
    messageWaiter?.();
    messageWaiter = undefined;
  });

  return {
    child,
    async request(message, id, waitMs = 8000) {
      child.stdin.write(`${JSON.stringify(message)}\n`);
      for (;;) {
        if (childError) throw childError;
        const response = messages.find((candidate) => candidate.id === id);
        if (response) return response;
        await Promise.race([
          new Promise((resolveWait) => {
            messageWaiter = resolveWait;
          }),
          new Promise((_, reject) => {
            setTimeout(() => reject(new Error(`timed out waiting for MCP response ${id}`)), waitMs);
          }),
        ]);
      }
    },
    notification(message) {
      child.stdin.write(`${JSON.stringify(message)}\n`);
    },
  };
}

async function initializeServer(server) {
  await server.request({
    jsonrpc: "2.0",
    id: 1,
    method: "initialize",
    params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "idempotency-conflict-test", version: "1.0" } },
  }, 1);
  server.notification({ jsonrpc: "2.0", method: "notifications/initialized" });
}

test("obsidian_keeper_save conflict identifies earlier note path, gives new-key recovery, and succeeds with a new key", async (t) => {
  const { root, vaultPath, configPath } = await createFixtureVault();
  const server = startStdioServer(configPath);
  t.after(async () => {
    await stopChild(server.child);
    await rm(root, { recursive: true, force: true });
  });

  await initializeServer(server);

  const first = await server.request({
    jsonrpc: "2.0",
    id: 2,
    method: "tools/call",
    params: {
      name: "obsidian_keeper_save",
      arguments: {
        title: "Release Followup",
        body: "First note body",
        resolved: true,
        folder_hint: "Inbox",
        idempotency_key: "release-followup-v1",
        request_id: "save-first",
      },
    },
  }, 2);
  assert.equal(first.result.isError, false);
  assert.equal(first.result.structuredContent.status, "committed");
  assert.equal(first.result.structuredContent.path, "Inbox/Release Followup.md");

  const second = await server.request({
    jsonrpc: "2.0",
    id: 3,
    method: "tools/call",
    params: {
      name: "obsidian_keeper_save",
      arguments: {
        title: "Second Followup",
        body: "Different note body",
        resolved: true,
        folder_hint: "Inbox",
        idempotency_key: "release-followup-v1",
        request_id: "save-conflict",
      },
    },
  }, 3);
  const { outcome, textPayload } = assertBoundedConflictOutcome(second, "Inbox/Second Followup.md");
  assert.match(outcome.recovery.action, /already belongs to another save \(Inbox\/Release Followup\.md\)/);
  assert.match(outcome.recovery.action, /send it again with a new idempotency_key/);
  assert.match(outcome.warnings[0], /already belongs to another save \(Inbox\/Release Followup\.md\)/);
  assert.match(outcome.warnings[0], /send it again with a new idempotency_key/);
  assert.match(textPayload.detail, /already belongs to another save \(Inbox\/Release Followup\.md\)/);
  assert.match(textPayload.detail, /send it again with a new idempotency_key/);
  await assert.rejects(access(join(vaultPath, "Inbox", "Second Followup.md")));
  assert.equal(await readFile(join(vaultPath, "Inbox", "Release Followup.md"), "utf8"), "First note body");

  const retried = await server.request({
    jsonrpc: "2.0",
    id: 4,
    method: "tools/call",
    params: {
      name: "obsidian_keeper_save",
      arguments: {
        title: "Second Followup",
        body: "Different note body",
        resolved: true,
        folder_hint: "Inbox",
        idempotency_key: "second-followup-9f3a",
        request_id: "save-new-key",
      },
    },
  }, 4);
  assert.equal(retried.result.isError, false);
  assert.equal(retried.result.structuredContent.status, "committed");
  assert.equal(retried.result.structuredContent.path, "Inbox/Second Followup.md");
  assert.equal(await readFile(join(vaultPath, "Inbox", "Release Followup.md"), "utf8"), "First note body");
  assert.equal(await readFile(join(vaultPath, "Inbox", "Second Followup.md"), "utf8"), "Different note body");
});

test("obsidian_daily_append conflict identifies earlier note path, gives new-key recovery, and succeeds with a new key", async (t) => {
  const { root, vaultPath, configPath } = await createFixtureVault();
  const server = startStdioServer(configPath);
  t.after(async () => {
    await stopChild(server.child);
    await rm(root, { recursive: true, force: true });
  });

  await initializeServer(server);

  const first = await server.request({
    jsonrpc: "2.0",
    id: 2,
    method: "tools/call",
    params: {
      name: "obsidian_daily_append",
      arguments: {
        content: "First daily item",
        section: "## Morning",
        date: "2026-10-01",
        idempotency_key: "daily-followup-v1",
        request_id: "append-first",
      },
    },
  }, 2);
  assert.equal(first.result.isError, false);
  assert.equal(first.result.structuredContent.status, "committed");
  assert.equal(first.result.structuredContent.path, "Daily/2026-10-01.md");

  const second = await server.request({
    jsonrpc: "2.0",
    id: 3,
    method: "tools/call",
    params: {
      name: "obsidian_daily_append",
      arguments: {
        content: "Second daily item",
        section: "## Afternoon",
        date: "2026-10-02",
        idempotency_key: "daily-followup-v1",
        request_id: "append-conflict",
      },
    },
  }, 3);
  const { outcome, textPayload } = assertBoundedConflictOutcome(second, "Daily/2026-10-02.md");
  assert.match(outcome.recovery.action, /already belongs to another save \(Daily\/2026-10-01\.md\)/);
  assert.match(outcome.recovery.action, /send it again with a new idempotency_key/);
  assert.match(outcome.warnings[0], /already belongs to another save \(Daily\/2026-10-01\.md\)/);
  assert.match(textPayload.detail, /already belongs to another save \(Daily\/2026-10-01\.md\)/);
  assert.match(textPayload.detail, /send it again with a new idempotency_key/);
  await assert.rejects(access(join(vaultPath, "Daily", "2026-10-02.md")));

  const retried = await server.request({
    jsonrpc: "2.0",
    id: 4,
    method: "tools/call",
    params: {
      name: "obsidian_daily_append",
      arguments: {
        content: "Second daily item",
        section: "## Afternoon",
        date: "2026-10-02",
        idempotency_key: "daily-followup-8c2d",
        request_id: "append-new-key",
      },
    },
  }, 4);
  assert.equal(retried.result.isError, false);
  assert.equal(retried.result.structuredContent.status, "committed");
  assert.equal(retried.result.structuredContent.path, "Daily/2026-10-02.md");
  assert.match(await readFile(join(vaultPath, "Daily", "2026-10-02.md"), "utf8"), /Second daily item/);
});

test("legacy idempotency records without a path and oversized stored paths return bounded actionable conflicts", async (t) => {
  const { root, vaultPath, configPath } = await createFixtureVault();
  const server = startStdioServer(configPath);
  t.after(async () => {
    await stopChild(server.child);
    await rm(root, { recursive: true, force: true });
  });

  const recordDir = join(vaultPath, ".obsidian", "keeper-idempotency");
  await mkdir(recordDir, { recursive: true });
  const legacyCommittedKey = "legacy-committed-key";
  const legacyPendingKey = "legacy-pending-key";
  const longPathKey = "long-path-key";
  const fakePayloadHash = "0".repeat(64);

  await writeFile(join(recordDir, idempotencyRecordHash(legacyCommittedKey)), `${fakePayloadHash}\ncommitted\n`, "utf8");
  await writeFile(
    join(recordDir, idempotencyRecordHash(legacyPendingKey)),
    `${fakePayloadHash}\npending\nappend\nabsent\nsha256:${"a".repeat(64)}\n`,
    "utf8",
  );
  await writeFile(
    join(recordDir, idempotencyRecordHash(longPathKey)),
    `${fakePayloadHash}\ncommitted\npath:Projects/${"very-long-segment-".repeat(10)}note.md\n`,
    "utf8",
  );

  await initializeServer(server);

  const legacyCommitted = await server.request({
    jsonrpc: "2.0",
    id: 2,
    method: "tools/call",
    params: {
      name: "obsidian_keeper_save",
      arguments: {
        title: "After Legacy",
        body: "Saved after legacy conflict",
        resolved: true,
        folder_hint: "Inbox",
        idempotency_key: legacyCommittedKey,
        request_id: "legacy-committed-req",
      },
    },
  }, 2);
  const legacyCommittedParsed = assertBoundedConflictOutcome(legacyCommitted, "Inbox/After Legacy.md");
  assert.doesNotMatch(legacyCommittedParsed.outcome.recovery.action, /\(\)/);
  assert.match(legacyCommittedParsed.outcome.recovery.action, /already belongs to another save; to save this content as new, send it again with a new idempotency_key/);
  assert.match(legacyCommittedParsed.textPayload.detail, /already belongs to another save; to save this content as new, send it again with a new idempotency_key/);

  const retried = await server.request({
    jsonrpc: "2.0",
    id: 3,
    method: "tools/call",
    params: {
      name: "obsidian_keeper_save",
      arguments: {
        title: "After Legacy",
        body: "Saved after legacy conflict",
        resolved: true,
        folder_hint: "Inbox",
        idempotency_key: "after-legacy-a1b2",
        request_id: "legacy-retried-req",
      },
    },
  }, 3);
  assert.equal(retried.result.isError, false);
  assert.equal(retried.result.structuredContent.status, "committed");

  const legacyPending = await server.request({
    jsonrpc: "2.0",
    id: 4,
    method: "tools/call",
    params: {
      name: "obsidian_daily_append",
      arguments: {
        content: "Different payload against 5-line pending record",
        date: "2026-10-03",
        idempotency_key: legacyPendingKey,
        request_id: "legacy-pending-req",
      },
    },
  }, 4);
  const legacyPendingParsed = assertBoundedConflictOutcome(legacyPending, "Daily/2026-10-03.md");
  assert.doesNotMatch(legacyPendingParsed.outcome.recovery.action, /\(append\)|\(absent\)|\(\)/);
  assert.match(legacyPendingParsed.outcome.recovery.action, /already belongs to another save, which is unfinished; if this is that save, resend it unchanged \(same date\); to save this content as new, send it again with a new idempotency_key/);

  const longPath = await server.request({
    jsonrpc: "2.0",
    id: 5,
    method: "tools/call",
    params: {
      name: "obsidian_keeper_save",
      arguments: {
        title: "Long Path Conflict",
        body: "Should fall back within 240 bytes",
        resolved: true,
        folder_hint: "Inbox",
        idempotency_key: longPathKey,
        request_id: "long-path-req",
      },
    },
  }, 5);
  const longPathParsed = assertBoundedConflictOutcome(longPath, "Inbox/Long Path Conflict.md");
  assert.match(longPathParsed.outcome.recovery.action, /already belongs to another save; to save this content as new, send it again with a new idempotency_key/);
});

test("6-line pending append record preserves recovery and reports earlier path on conflict", async (t) => {
  const { root, vaultPath, configPath } = await createFixtureVault();
  const faultServer = startStdioServer(configPath, { KEEPER_FAULT_INJECT: "before_append" });
  let recoveryServer;
  t.after(async () => {
    for (const server of [faultServer, recoveryServer]) {
      if (server) await stopChild(server.child);
    }
    await rm(root, { recursive: true, force: true });
  });

  await initializeServer(faultServer);
  const originalArgs = {
    content: "Pending append content",
    section: "## Pending",
    date: "2026-10-04",
    idempotency_key: "pending-6line-key",
  };
  const partial = await faultServer.request({
    jsonrpc: "2.0",
    id: 2,
    method: "tools/call",
    params: { name: "obsidian_daily_append", arguments: { ...originalArgs, request_id: "pending-6line-1" } },
  }, 2);
  assert.equal(partial.result.isError, true);
  assert.equal(partial.result.structuredContent.status, "partial");
  await stopChild(faultServer.child);

  const recordPath = join(vaultPath, ".obsidian", "keeper-idempotency", idempotencyRecordHash("pending-6line-key"));
  const lines = (await readFile(recordPath, "utf8")).trimEnd().split("\n");
  assert.equal(lines[1], "pending");
  assert.equal(lines[2], "append");
  assert.equal(lines[5], "path:Daily/2026-10-04.md");

  recoveryServer = startStdioServer(configPath);
  await initializeServer(recoveryServer);

  const conflict = await recoveryServer.request({
    jsonrpc: "2.0",
    id: 2,
    method: "tools/call",
    params: {
      name: "obsidian_daily_append",
      arguments: {
        content: "Different content on same key",
        section: "## Other",
        date: "2026-10-05",
        idempotency_key: "pending-6line-key",
        request_id: "pending-6line-conflict",
      },
    },
  }, 2);
  const conflictParsed = assertBoundedConflictOutcome(conflict, "Daily/2026-10-05.md");
  assert.match(conflictParsed.outcome.recovery.action, /already belongs to another save \(Daily\/2026-10-04\.md\)/);

  const recovered = await recoveryServer.request({
    jsonrpc: "2.0",
    id: 3,
    method: "tools/call",
    params: { name: "obsidian_daily_append", arguments: { ...originalArgs, request_id: "pending-6line-recover" } },
  }, 3);
  assert.equal(recovered.result.isError, false);
  assert.equal(recovered.result.structuredContent.status, "committed");
  assert.equal(recovered.result.structuredContent.path, "Daily/2026-10-04.md");
  assert.match(await readFile(join(vaultPath, "Daily", "2026-10-04.md"), "utf8"), /Pending append content/);
});

async function callTool(server, id, name, args) {
  return server.request({
    jsonrpc: "2.0",
    id,
    method: "tools/call",
    params: { name, arguments: { ...args, request_id: `request-${id}` } },
  }, id);
}

async function interruptedSave(t, fault, name, args) {
  const { root, vaultPath, configPath } = await createFixtureVault();
  const servers = [startStdioServer(configPath, { KEEPER_FAULT_INJECT: fault })];
  t.after(async () => {
    for (const server of servers) await stopChild(server.child);
    await rm(root, { recursive: true, force: true });
  });
  await initializeServer(servers[0]);
  const partial = await callTool(servers[0], 2, name, args);
  assert.equal(partial.result.structuredContent.status, "partial");
  await stopChild(servers[0].child);
  servers.push(startStdioServer(configPath));
  await initializeServer(servers[1]);
  return { vaultPath, server: servers[1] };
}

test("a conflict with an append that landed but never finished warns before advising a new key", async (t) => {
  const original = { content: "Landed item", section: "## Landed", date: "2026-10-06", idempotency_key: "landed-append-key" };
  const { vaultPath, server } = await interruptedSave(t, "after_append", "obsidian_daily_append", original);
  const notePath = join(vaultPath, "Daily", "2026-10-06.md");
  assert.match(await readFile(notePath, "utf8"), /Landed item/);

  const conflict = await callTool(server, 2, "obsidian_daily_append", { ...original, content: "Landed item." });
  const { outcome, textPayload } = assertBoundedConflictOutcome(conflict, "Daily/2026-10-06.md");
  const advice = /already belongs to another save \(Daily\/2026-10-06\.md\), which is unfinished; if this is that save, resend it unchanged \(same date\); to save this content as new, send it again with a new idempotency_key/;
  assert.match(outcome.recovery.action, advice);
  assert.match(outcome.warnings[0], advice);
  assert.match(textPayload.detail, advice);

  const recovered = await callTool(server, 3, "obsidian_daily_append", original);
  assert.equal(recovered.result.isError, false, JSON.stringify(recovered.result.structuredContent));
  assert.equal((await readFile(notePath, "utf8")).split("Landed item").length - 1, 1);
});

test("a conflict with a note save that stopped partway names the unfinished note", async (t) => {
  const original = { title: "Unfinished", body: "First body", resolved: true, folder_hint: "Inbox", idempotency_key: "partial-insert-key" };
  const { server } = await interruptedSave(t, "after_note", "obsidian_keeper_save", original);

  const conflict = await callTool(server, 2, "obsidian_keeper_save", { ...original, title: "Another", body: "Other body" });
  const { outcome } = assertBoundedConflictOutcome(conflict, "Inbox/Another.md");
  assert.match(outcome.recovery.action, /already belongs to another save \(Inbox\/Unfinished\.md\), which is unfinished;/);
});

test("stored paths are named only when they are safe and fit the 240-byte limit", async (t) => {
  const { root, vaultPath, configPath } = await createFixtureVault();
  const server = startStdioServer(configPath, { LC_ALL: "en_US.UTF-8" });
  t.after(async () => {
    await stopChild(server.child);
    await rm(root, { recursive: true, force: true });
  });
  const recordDir = join(vaultPath, ".obsidian", "keeper-idempotency");
  await mkdir(recordDir, { recursive: true });
  await initializeServer(server);

  const edgePath = `Inbox/${"a".repeat(110)}.md`;
  assert.equal(Buffer.byteLength(edgePath), 119);
  const cases = [
    { name: "absolute", path: "/etc/note.md", named: false },
    { name: "parent", path: "Inbox/../../note.md", named: false },
    { name: "carriage-return", path: "Inbox/a\rb.md", named: false },
    { name: "tab", path: "Inbox/a\tb.md", named: false },
    { name: "escape", path: "Inbox/a\u001bb.md", named: false },
    { name: "control", path: "Inbox/a\u0001b.md", named: false },
    { name: "unicode", path: "Inbox/Ünï—à日.md", named: true },
    { name: "at-limit", path: edgePath, named: true },
    { name: "over-limit", path: `a${edgePath}`, named: false },
    { name: "multibyte-at-limit", path: `a${"é".repeat(59)}`, named: true },
    { name: "multibyte-over-limit", path: "é".repeat(60), named: false },
  ];
  let id = 2;
  for (const { name, path, named } of cases) {
    const key = `stored-path-${name}`;
    await writeFile(join(recordDir, idempotencyRecordHash(key)), `${"0".repeat(64)}\ncommitted\npath:${path}\n`, "utf8");
    const response = await callTool(server, id++, "obsidian_keeper_save", { title: "Probe", body: "Probe", resolved: true, folder_hint: "Inbox", idempotency_key: key });
    const { outcome } = assertBoundedConflictOutcome(response, "Inbox/Probe.md");
    assert.equal(
      outcome.recovery.action,
      `idempotency_key already belongs to another save${named ? ` (${path})` : ""}; to save this content as new, send it again with a new idempotency_key`,
      name,
    );
  }

  const invalidKey = "stored-path-invalid-utf8";
  await writeFile(
    join(recordDir, idempotencyRecordHash(invalidKey)),
    Buffer.concat([Buffer.from(`${"0".repeat(64)}\ncommitted\npath:Inbox/a`), Buffer.alloc(45, 0xff), Buffer.from("b.md\n")]),
  );
  const invalid = await callTool(server, id, "obsidian_keeper_save", { title: "Probe", body: "Probe", resolved: true, folder_hint: "Inbox", idempotency_key: invalidKey });
  const { outcome } = assertBoundedConflictOutcome(invalid, "Inbox/Probe.md");
  assert.equal(outcome.recovery.action, "idempotency_key already belongs to another save; to save this content as new, send it again with a new idempotency_key");
});

test("tools/list descriptions steer clients toward unique per-save idempotency keys", async (t) => {
  const { root, configPath } = await createFixtureVault();
  const server = startStdioServer(configPath);
  t.after(async () => {
    await stopChild(server.child);
    await rm(root, { recursive: true, force: true });
  });

  await initializeServer(server);
  const tools = await server.request({ jsonrpc: "2.0", id: 2, method: "tools/list", params: {} }, 2);
  for (const name of ["obsidian_keeper_save", "obsidian_daily_append"]) {
    const tool = tools.result.tools.find((candidate) => candidate.name === name);
    assert.ok(tool, `${name} must be listed`);
    assert.match(tool.description, /idempotency_key.*identifies one save/i);
    assert.match(tool.description, /unique per save/i);
    assert.match(tool.description, /reuse it only when retrying that exact save/i);
  }
  const append = tools.result.tools.find((candidate) => candidate.name === "obsidian_daily_append");
  assert.match(append.description, /If `date` was omitted, a retry on a later day must pass the original date\./);
});
