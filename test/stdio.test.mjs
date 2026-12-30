import assert from "node:assert/strict";
import { chmod, mkdtemp, mkdir, readFile, readdir, writeFile, rm, symlink } from "node:fs/promises";
import { readFileSync, realpathSync } from "node:fs";
import { tmpdir } from "node:os";
import { delimiter, dirname, join, resolve } from "node:path";
import { pathToFileURL } from "node:url";
import { execFileSync, spawn } from "node:child_process";
import { test } from "node:test";
import { createServer } from "../src/stdio.mjs";
import { closeWithin, stopChild } from "./helpers/child.mjs";

const packageRoot = resolve(dirname(new URL(import.meta.url).pathname), "..");
const entrypoint = join(packageRoot, "src", "stdio.mjs");
let repositoryRoot = packageRoot;
try {
  repositoryRoot = execFileSync("git", ["rev-parse", "--show-toplevel"], { cwd: packageRoot, encoding: "utf8" }).trim();
} catch {
  // Outside a git checkout (e.g. unpacked tarball), fall back to packageRoot.
}
const packageManifest = JSON.parse(readFileSync(join(packageRoot, "package.json"), "utf8"));
const contract = JSON.parse(await readFile(join(packageRoot, "contract.json"), "utf8"));

function startServer(configPath, extraEnv = {}) {
  const child = spawn(process.execPath, [entrypoint], {
    cwd: tmpdir(),
    env: { ...process.env, OBSIDIAN_LOCAL_MD: configPath, MCP_REPOSITORY_ROOTS: repositoryRoot, ...extraEnv },
    stdio: ["pipe", "pipe", "pipe"],
  });
  let stdout = "";
  let stderr = "";
  let childError;
  const messages = [];
  let messageWaiter;

  child.stdout.setEncoding("utf8");
  child.stderr.setEncoding("utf8");
  child.stdout.on("data", (chunk) => {
    stdout += chunk;
    for (;;) {
      const newline = stdout.indexOf("\n");
      if (newline < 0) break;
      const line = stdout.slice(0, newline).trim();
      stdout = stdout.slice(newline + 1);
      if (!line) continue;
      let message;
      try {
        message = JSON.parse(line);
      } catch (error) {
        message = { parseFailure: error.message, line };
      }
      messages.push(message);
      messageWaiter?.();
      messageWaiter = undefined;
    }
  });
  child.stderr.on("data", (chunk) => {
    stderr += chunk;
  });
  child.on("error", (error) => {
    childError = error;
    messageWaiter?.();
    messageWaiter = undefined;
  });

  return {
    child,
    stderr: () => stderr,
    trailing: () => stdout,
    async request(message, id) {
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
            setTimeout(() => reject(new Error(`timed out waiting for MCP response ${id}`)), 2000);
          }),
        ]);
      }
    },
    notification(message) {
      child.stdin.write(`${JSON.stringify(message)}\n`);
    },
    messages,
  };
}

function delay(milliseconds) {
  return new Promise((resolveDelay) => setTimeout(resolveDelay, milliseconds));
}

async function waitForFile(path, predicate, timeoutMs = 2_000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      const contents = await readFile(path, "utf8");
      if (predicate(contents)) return contents;
    } catch {
      // The marker is created by the child process under test.
    }
    await delay(25);
  }
  throw new Error(`timed out waiting for ${path}`);
}

test("stdio server exposes read-only tools with clean MCP framing", async (t) => {
  const fixture = await mkdtemp(join(tmpdir(), "mcp-stdio-"));
  const vault = join(fixture, "vault");
  const config = join(fixture, "obsidian.local.md");
  await mkdir(vault);
  await writeFile(join(vault, "mcp-note.md"), "# MCP note\nThis fixture is searchable.\n");
  await writeFile(join(vault, "other.md"), "# Other note\n");
  await mkdir(join(vault, "Daily"));
  await writeFile(join(vault, "Daily", "2026-09-20.md"), "# Daily\nA daily resource.\n");
  await writeFile(join(vault, "Librarian.md"), "# Librarian\nAn index resource.\n");
  await writeFile(join(vault, "Pending.md"), "# Pending\n- [ ] A pending item\n");
  await writeFile(config, `---\nvault_path: "${vault}" # quoted config\ndaily_path: Daily/\napi_token: top-secret\n---\n\n# Obsidian Plugin Config\n\nVault is at \`${vault}\`.\n\n## Project Taxonomy\n\n| Domain | Vault path | Precedence | Notes |\n|--------|------------|------------|-------|\n| Development | Projects/Development/ | 10 | Code |\n\n| Desk | Color |\n|---|---|\n| Window seat | Green |\n`);

  const server = startServer(config);
  t.after(async () => {
    await stopChild(server.child);
    await rm(fixture, { recursive: true, force: true });
  });

  const initialized = await server.request(
    {
      jsonrpc: "2.0",
      id: 1,
      method: "initialize",
      params: {
        protocolVersion: "2025-11-25",
        capabilities: {},
        clientInfo: { name: "stdio-contract-test", version: "1.0.0" },
      },
    },
    1,
  );
  assert.equal(initialized.jsonrpc, "2.0");
  assert.equal(initialized.id, 1);
  assert.equal(typeof initialized.result?.serverInfo?.name, "string");
  assert.equal(initialized.result?.serverInfo?.version, packageManifest.version);
  assert.equal(initialized.result?.protocolVersion, "2025-11-25");
  server.notification({ jsonrpc: "2.0", method: "notifications/initialized" });

  const tools = await server.request(
    { jsonrpc: "2.0", id: 2, method: "tools/list", params: {} },
    2,
  );
  const toolNames = tools.result.tools.map((tool) => tool.name);
  assert.deepEqual(toolNames.sort(), ["obsidian_commit_meta", "obsidian_find_notes"]);
  const searchTool = tools.result.tools.find((tool) => tool.name === "obsidian_find_notes");
  const metadataTool = tools.result.tools.find((tool) => tool.name === "obsidian_commit_meta");
  for (const tool of tools.result.tools) {
    const { $schema, ...advertisedInputSchema } = tool.inputSchema;
    assert.deepEqual(advertisedInputSchema, contract.tools[tool.name].inputSchema);
    const { $schema: _outSchema, ...advertisedOutputSchema } = tool.outputSchema;
    assert.deepEqual(advertisedOutputSchema, contract.tools[tool.name].resultSchema);
    assert.deepEqual(tool.annotations, contract.tools[tool.name].annotations);
  }
  assert.equal(searchTool.inputSchema.type, "object");
  assert.equal(searchTool.inputSchema.additionalProperties, false);
  assert.deepEqual(searchTool.inputSchema.required, ["query"]);
  assert.equal(searchTool.inputSchema.properties.query.minLength, 1);
  assert.equal(searchTool.inputSchema.properties.query.maxLength, 240);
  assert.deepEqual(searchTool.annotations, {
    readOnlyHint: true,
    destructiveHint: false,
    idempotentHint: true,
    openWorldHint: false,
  });
  assert.equal(metadataTool.inputSchema.type, "object");
  assert.equal(metadataTool.inputSchema.additionalProperties, false);
  assert.deepEqual(metadataTool.inputSchema.required, ["repository"]);
  assert.equal(metadataTool.inputSchema.properties.repository.maxLength, 4096);
  assert.deepEqual(metadataTool.annotations, {
    readOnlyHint: true,
    destructiveHint: false,
    idempotentHint: true,
    openWorldHint: false,
  });
  assert.equal(searchTool.outputSchema.properties.matches.type, "array");
  assert.equal(metadataTool.outputSchema.properties.commit.type, "string");

  const resources = await server.request(
    { jsonrpc: "2.0", id: 3, method: "resources/list", params: {} },
    3,
  );
  assert.deepEqual(
    resources.result.resources.map((resource) => resource.uri).sort(),
    ["obsidian://librarian", "obsidian://pending", "obsidian://taxonomy"],
  );

  const resourceTemplates = await server.request(
    { jsonrpc: "2.0", id: 4, method: "resources/templates/list", params: {} },
    4,
  );
  assert.deepEqual(resourceTemplates.result.resourceTemplates.map((resource) => resource.uriTemplate), ["obsidian://daily/{date}"]);

  const taxonomy = await server.request(
    { jsonrpc: "2.0", id: 5, method: "resources/read", params: { uri: "obsidian://taxonomy" } },
    5,
  );
  assert.equal(taxonomy.result.contents[0].mimeType, "text/plain");
  assert.doesNotMatch(taxonomy.result.contents[0].text, new RegExp(vault.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")));
  assert.doesNotMatch(taxonomy.result.contents[0].text, /top-secret/);
  assert.match(taxonomy.result.contents[0].text, /\| Development \| Projects\/Development\//);
  assert.doesNotMatch(taxonomy.result.contents[0].text, /Window seat/);

  const librarian = await server.request(
    { jsonrpc: "2.0", id: 51, method: "resources/read", params: { uri: "obsidian://librarian" } },
    51,
  );
  assert.match(librarian.result.contents[0].text, /An index resource/);

  const pending = await server.request(
    { jsonrpc: "2.0", id: 52, method: "resources/read", params: { uri: "obsidian://pending" } },
    52,
  );
  assert.match(pending.result.contents[0].text, /A pending item/);

  const daily = await server.request(
    { jsonrpc: "2.0", id: 6, method: "resources/read", params: { uri: "obsidian://daily/2026-09-20" } },
    6,
  );
  assert.match(daily.result.contents[0].text, /A daily resource/);

  const search = await server.request(
    {
      jsonrpc: "2.0",
      id: 7,
      method: "tools/call",
      params: { name: "obsidian_find_notes", arguments: { query: "MCP" } },
    },
    7,
  );
  assert.equal(search.result?.isError, false);
  assert.equal(search.result?.structuredContent?.matches[0]?.path, "mcp-note.md");
  assert.match(search.result?.content?.[0]?.text ?? "", /mcp-note\.md/);

  const metadata = await server.request(
    {
      jsonrpc: "2.0",
      id: 8,
      method: "tools/call",
      params: {
        name: "obsidian_commit_meta",
        arguments: { repository: repositoryRoot },
      },
    },
    8,
  );
  assert.equal(metadata.result?.isError, false);
  if (repositoryRoot !== packageRoot) {
    assert.equal(metadata.result?.structuredContent?.repository, "nhangen/claude-obsidian-plugin");
  } else {
    assert.equal(typeof metadata.result?.structuredContent?.repository, "string");
  }
  assert.equal(typeof metadata.result?.structuredContent?.commit, "string");
  assert.equal(typeof metadata.result?.structuredContent?.subject, "string");
  assert.doesNotMatch(metadata.result?.content?.[0]?.text ?? "", /vault_path=/);

  const beforeMutationAttempt = await readFile(join(vault, "mcp-note.md"), "utf8");
  const unavailableMutation = await server.request(
    {
      jsonrpc: "2.0",
      id: 80,
      method: "tools/call",
      params: { name: "obsidian_insert_note", arguments: { target: "mcp-note.md", body: "changed" } },
    },
    80,
  );
  assert.ok(unavailableMutation.error);
  assert.equal(await readFile(join(vault, "mcp-note.md"), "utf8"), beforeMutationAttempt);

  const outOfScope = await server.request(
    {
      jsonrpc: "2.0",
      id: 81,
      method: "tools/call",
      params: { name: "obsidian_commit_meta", arguments: { repository: tmpdir() } },
    },
    81,
  );
  assert.equal(outOfScope.result?.isError, true);
  const outOfScopePayload = JSON.parse(outOfScope.result.content[0].text);
  assert.equal(outOfScopePayload.code, "PATH_INVALID");
  assert.match(outOfScopePayload.detail, /outside the approved repository roots/);
  assert.ok(!outOfScopePayload.detail.includes(tmpdir()));

  const missingRepository = join(repositoryRoot, "obsidian-mcp-missing-checkout");
  const missing = await server.request(
    {
      jsonrpc: "2.0",
      id: 82,
      method: "tools/call",
      params: { name: "obsidian_commit_meta", arguments: { repository: missingRepository } },
    },
    82,
  );
  assert.equal(missing.result?.isError, true);
  const missingPayload = JSON.parse(missing.result.content[0].text);
  assert.equal(missingPayload.code, "PATH_INVALID");
  assert.match(missingPayload.detail, /machine that owns the checkout/);
  assert.ok(!missingPayload.detail.includes(missingRepository));

  const missingOutside = join(tmpdir(), "obsidian-mcp-missing-checkout");
  const probe = await server.request(
    {
      jsonrpc: "2.0",
      id: 84,
      method: "tools/call",
      params: { name: "obsidian_commit_meta", arguments: { repository: missingOutside } },
    },
    84,
  );
  const probePayload = JSON.parse(probe.result.content[0].text);
  assert.equal(probePayload.detail, outOfScopePayload.detail);

  const fileRepository = join(repositoryRoot, "package.json");
  const notDirectory = await server.request(
    {
      jsonrpc: "2.0",
      id: 83,
      method: "tools/call",
      params: { name: "obsidian_commit_meta", arguments: { repository: fileRepository } },
    },
    83,
  );
  const notDirectoryPayload = JSON.parse(notDirectory.result.content[0].text);
  assert.equal(notDirectoryPayload.code, "PATH_INVALID");
  assert.match(notDirectoryPayload.detail, /not a readable directory on this host/);
  assert.ok(!notDirectoryPayload.detail.includes(fileRepository));

  const invalid = await server.request(
    {
      jsonrpc: "2.0",
      id: 9,
      method: "tools/call",
      params: { name: "obsidian_find_notes", arguments: { query: "x".repeat(241) } },
    },
    9,
  );
  assert.equal(invalid.result?.isError, true);
  const invalidPayload = JSON.parse(invalid.result.content[0].text);
  assert.equal(invalidPayload.code, "INVALID_INPUT");
  assert.equal(typeof invalidPayload.detail, "string");
  assert.ok(invalidPayload.detail.length <= 240);

  server.notification({
    jsonrpc: "2.0",
    method: "notifications/cancelled",
    params: { requestId: 999, reason: "contract test" },
  });
  const afterCancellation = await server.request(
    { jsonrpc: "2.0", id: 10, method: "tools/list", params: {} },
    10,
  );
  assert.equal(afterCancellation.id, 10);

  const unknownMethod = await server.request(
    { jsonrpc: "2.0", id: 11, method: "not-a-real-method", params: {} },
    11,
  );
  assert.equal(unknownMethod.error?.code, -32601);
  assert.equal(server.child.exitCode, null);
  assert.equal(server.messages.some((message) => message.parseFailure), false);

  server.child.stdin.end();
  assert.deepEqual(await closeWithin(server.child, 5_000, "stdio server after EOF"), [0, null]);
  assert.equal(server.messages.some((message) => message.parseFailure), false);
  assert.equal(server.trailing(), "");
  assert.doesNotMatch(server.stderr(), /stdout|MCP message/i);
});

test("stdio read profile rejects a direct write tool call without changing the vault", async (t) => {
  const fixture = await mkdtemp(join(tmpdir(), "mcp-stdio-read-profile-"));
  const vault = join(fixture, "vault");
  const config = join(fixture, "obsidian.local.md");
  await mkdir(vault);
  await writeFile(config, `---\nvault_path: ${vault}\n---\n`);

  const server = startServer(config, { MCP_STDIO_PROFILE: "read" });
  t.after(async () => {
    await stopChild(server.child);
    await rm(fixture, { recursive: true, force: true });
  });

  await server.request({
    jsonrpc: "2.0", id: 1, method: "initialize",
    params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "read-profile-test", version: "1" } },
  }, 1);
  server.notification({ jsonrpc: "2.0", method: "notifications/initialized" });
  const result = await server.request({
    jsonrpc: "2.0", id: 2, method: "tools/call",
    params: {
      name: "obsidian_keeper_save",
      arguments: { title: "Must not save", body: "Read-only boundary", resolved: true, folder_hint: "Inbox" },
    },
  }, 2);

  assert.equal(result.error?.code, -32602);
  assert.match(result.error?.message ?? "", /Tool obsidian_keeper_save (?:not found|disabled)/);

  const dailyResult = await server.request({
    jsonrpc: "2.0", id: 3, method: "tools/call",
    params: {
      name: "obsidian_daily_append",
      arguments: { content: "Must not append", section: "## Log", date: "2026-09-23" },
    },
  }, 3);

  assert.equal(dailyResult.error?.code, -32602);
  assert.match(dailyResult.error?.message ?? "", /Tool obsidian_daily_append (?:not found|disabled)/);
  assert.deepEqual(await readdir(vault), []);
});

test("stdio write profile exposes write tools only when explicitly enabled", async (t) => {
  const fixture = await mkdtemp(join(tmpdir(), "mcp-stdio-write-profile-"));
  const vault = join(fixture, "vault");
  const config = join(fixture, "obsidian.local.md");
  await mkdir(vault);
  await mkdir(join(vault, "Daily"));
  await writeFile(config, `---\nvault_path: ${vault}\ndaily_path: Daily/\n---\n`);

  const server = startServer(config, { MCP_STDIO_PROFILE: "write" });
  t.after(async () => {
    await stopChild(server.child);
    await rm(fixture, { recursive: true, force: true });
  });

  await server.request({
    jsonrpc: "2.0", id: 1, method: "initialize",
    params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "write-profile-test", version: "1" } },
  }, 1);
  server.notification({ jsonrpc: "2.0", method: "notifications/initialized" });
  const tools = await server.request({ jsonrpc: "2.0", id: 2, method: "tools/list", params: {} }, 2);
  assert.deepEqual(
    tools.result.tools.map((tool) => tool.name).sort(),
    ["obsidian_commit_meta", "obsidian_daily_append", "obsidian_find_notes", "obsidian_keeper_save"],
  );
  for (const tool of tools.result.tools) {
    const { $schema, ...advertisedInputSchema } = tool.inputSchema;
    assert.deepEqual(advertisedInputSchema, contract.tools[tool.name].inputSchema);
    const { $schema: _outSchema, ...advertisedOutputSchema } = tool.outputSchema;
    assert.deepEqual(advertisedOutputSchema, contract.tools[tool.name].resultSchema);
    assert.deepEqual(tool.annotations, contract.tools[tool.name].annotations);
  }
});

test("obsidian_keeper_save target alias preserves fallback path and affected_paths on failure", async (t) => {
  const fixture = await mkdtemp(join(tmpdir(), "mcp-target-alias-fallback-"));
  const vault = join(fixture, "vault");
  const config = join(fixture, "obsidian.local.md");
  await mkdir(vault);
  // Without daily_path, session_link_date fails before the save runs, so the
  // paths in the result come from writeRequestFallback.
  await writeFile(config, `---\nvault_path: ${vault}\n---\n`);

  const server = startServer(config, { MCP_STDIO_PROFILE: "write" });
  t.after(async () => {
    await stopChild(server.child);
    await rm(fixture, { recursive: true, force: true });
  });

  await server.request({
    jsonrpc: "2.0", id: 1, method: "initialize",
    params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "alias-fallback-test", version: "1" } },
  }, 1);
  server.notification({ jsonrpc: "2.0", method: "notifications/initialized" });

  const withFolderHint = await server.request({
    jsonrpc: "2.0", id: 2, method: "tools/call",
    params: {
      name: "obsidian_keeper_save",
      arguments: { title: "AliasTest", body: "hello", resolved: true, folder_hint: "Inbox", session_link_date: "2026-12-29" },
    },
  }, 2);
  const withTarget = await server.request({
    jsonrpc: "2.0", id: 3, method: "tools/call",
    params: {
      name: "obsidian_keeper_save",
      arguments: { title: "AliasTest", body: "hello", resolved: true, target: "Inbox", session_link_date: "2026-12-29" },
    },
  }, 3);

  assert.equal(withFolderHint.result.isError, true);
  assert.equal(withTarget.result.isError, true);
  assert.equal(withFolderHint.result.structuredContent.error_code, "CONFIG_INVALID");
  assert.equal(withTarget.result.structuredContent.error_code, "CONFIG_INVALID");
  assert.equal(withTarget.result.structuredContent.path, "Inbox/AliasTest.md");
  assert.equal(withTarget.result.structuredContent.path, withFolderHint.result.structuredContent.path);
  assert.deepEqual(withTarget.result.structuredContent.affected_paths, ["Inbox/AliasTest.md", "Inbox/INDEX.md"]);
  assert.deepEqual(withTarget.result.structuredContent.affected_paths, withFolderHint.result.structuredContent.affected_paths);

  const withBoth = await server.request({
    jsonrpc: "2.0", id: 4, method: "tools/call",
    params: {
      name: "obsidian_keeper_save",
      arguments: { title: "AliasTest", body: "hello", resolved: true, folder_hint: "Inbox", target: "Other", session_link_date: "2026-12-29" },
    },
  }, 4);
  assert.equal(withBoth.result.structuredContent.error_code, "CONFIG_INVALID");
  assert.equal(withBoth.result.structuredContent.path, "Inbox/AliasTest.md", "folder_hint wins, as it does in the save itself");
});

test("createServer defaults to read scopes for direct callers", async (t) => {
  const fixture = await mkdtemp(join(tmpdir(), "mcp-create-server-default-"));
  const vault = join(fixture, "vault");
  const config = join(fixture, "obsidian.local.md");
  await mkdir(vault);
  await mkdir(join(vault, "Daily"));
  await writeFile(config, `---\nvault_path: ${vault}\ndaily_path: Daily/\n---\n`);

  const previousConfig = process.env.OBSIDIAN_LOCAL_MD;
  const previousRoots = process.env.MCP_REPOSITORY_ROOTS;
  const previousProfile = process.env.MCP_STDIO_PROFILE;
  t.after(async () => {
    if (previousConfig === undefined) delete process.env.OBSIDIAN_LOCAL_MD;
    else process.env.OBSIDIAN_LOCAL_MD = previousConfig;
    if (previousRoots === undefined) delete process.env.MCP_REPOSITORY_ROOTS;
    else process.env.MCP_REPOSITORY_ROOTS = previousRoots;
    if (previousProfile === undefined) delete process.env.MCP_STDIO_PROFILE;
    else process.env.MCP_STDIO_PROFILE = previousProfile;
    await rm(fixture, { recursive: true, force: true });
  });

  process.env.OBSIDIAN_LOCAL_MD = config;
  delete process.env.MCP_REPOSITORY_ROOTS;
  delete process.env.MCP_STDIO_PROFILE;
  const server = createServer();
  assert.deepEqual(Object.keys(server._registeredTools).sort(), ["obsidian_commit_meta", "obsidian_find_notes"]);
});

test("cancellation stops active child work and shutdown reaps it", async (t) => {
  const fixture = await mkdtemp(join(tmpdir(), "mcp-cancel-"));
  const vault = join(fixture, "vault");
  const config = join(fixture, "obsidian.local.md");
  const bin = join(fixture, "bin");
  const marker = join(fixture, "git-marker");
  await mkdir(vault);
  await mkdir(bin);
  await writeFile(join(bin, "git"), "#!/bin/sh\nprintf '%s\\n' \"$$\" > \"$MCP_GIT_MARKER\"\nsleep 4\nexit 0\n");
  await chmod(join(bin, "git"), 0o755);
  await writeFile(config, `---\nvault_path: ${vault}\n---\n`);

  const server = startServer(config, { PATH: `${bin}:${process.env.PATH}`, MCP_GIT_MARKER: marker });
  t.after(async () => {
    await stopChild(server.child, { graceful: (c) => c.kill("SIGKILL"), waitMs: 500 });
    await rm(fixture, { recursive: true, force: true });
  });

  await server.request(
    {
      jsonrpc: "2.0",
      id: 1,
      method: "initialize",
      params: {
        protocolVersion: "2025-11-25",
        capabilities: {},
        clientInfo: { name: "cancellation-test", version: "1.0.0" },
      },
    },
    1,
  );
  server.notification({ jsonrpc: "2.0", method: "notifications/initialized" });

  const pending = server.request(
    {
      jsonrpc: "2.0",
      id: 2,
      method: "tools/call",
      params: { name: "obsidian_commit_meta", arguments: { repository: repositoryRoot } },
    },
    2,
  );
  const pendingHandled = pending.catch(() => {});
  const pidText = (await waitForFile(marker, (contents) => contents.trim().length > 0)).trim();
  await delay(100);
  server.notification({
    jsonrpc: "2.0",
    method: "notifications/cancelled",
    params: { requestId: 2, reason: "test cancellation" },
  });
  await delay(100);
  assert.equal(server.messages.some((message) => message.id === 2), false);
  // Termination is SIGTERM to the process group, then SIGKILL; on a loaded
  // machine that can take well over a second, so poll to a deadline rather
  // than a fixed number of short attempts.
  const deadline = Date.now() + 10_000;
  while (Date.now() < deadline) {
    try {
      process.kill(Number(pidText), 0);
    } catch {
      break;
    }
    await delay(25);
  }
  assert.throws(() => process.kill(Number(pidText), 0));
  assert.equal(server.child.exitCode, null);
  server.child.stdin.end();
  assert.deepEqual(await closeWithin(server.child, 5_000, "cancelled-request server after EOF"), [0, null]);
  await pendingHandled;
});

test("commit metadata never reports filesystem detail for paths that resolve outside the roots", async (t) => {
  const fixture = realpathSync(await mkdtemp(join(tmpdir(), "mcp-meta-roots-")));
  const vault = join(fixture, "vault");
  const root = join(fixture, "root");
  const outside = join(fixture, "outside");
  const config = join(fixture, "obsidian.local.md");
  await mkdir(vault);
  await mkdir(root);
  await mkdir(outside);
  await writeFile(join(outside, "secret.txt"), "x");
  await symlink(outside, join(root, "escape"));
  await writeFile(config, `---\nvault_path: ${vault}\n---\n`);
  const server = startServer(config, { MCP_REPOSITORY_ROOTS: root });
  t.after(async () => {
    await stopChild(server.child, { graceful: (c) => c.kill("SIGKILL"), waitMs: 500 });
    await rm(fixture, { recursive: true, force: true });
  });
  await server.request({
    jsonrpc: "2.0", id: 1, method: "initialize",
    params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "meta-roots-test", version: "1.0.0" } },
  }, 1);
  server.notification({ jsonrpc: "2.0", method: "notifications/initialized" });
  const detail = async (id, repository) => {
    const response = await server.request({
      jsonrpc: "2.0", id, method: "tools/call",
      params: { name: "obsidian_commit_meta", arguments: { repository } },
    }, id);
    const payload = JSON.parse(response.result.content[0].text);
    assert.equal(payload.code, "PATH_INVALID");
    assert.ok(!payload.detail.includes(fixture));
    return payload.detail;
  };
  const outsideDetail = await detail(2, join(outside, "missing"));
  assert.match(outsideDetail, /outside the approved repository roots/);
  assert.equal(await detail(3, join(root, "escape", "missing")), outsideDetail);
  assert.equal(await detail(4, join(root, "escape", "secret.txt")), outsideDetail);
  for (const [id, repository] of [[5, `${root}/../outside/missing`], [7, `${root}/escape/../missing`], [8, `${root}/./missing`]]) {
    assert.match(await detail(id, repository), /must not contain \. or \.\. segments/);
  }
  assert.match(await detail(6, join(root, "missing")), /machine that owns the checkout/);
});

test("commit metadata requires the whole checkout to be inside an approved root", async (t) => {
  const fixture = realpathSync(await mkdtemp(join(tmpdir(), "mcp-meta-checkout-")));
  const vault = join(fixture, "vault");
  const parent = join(fixture, "parent");
  const approved = join(parent, "approved");
  const nested = join(approved, "nested");
  const linked = join(approved, "linked");
  const bare = join(approved, "bare.git");
  const bareParent = join(fixture, "store.git");
  const config = join(fixture, "obsidian.local.md");
  for (const directory of [vault, join(approved, "inner"), join(nested, "inner")]) await mkdir(directory, { recursive: true });
  await writeFile(config, `---\nvault_path: ${vault}\n---\n`);
  const env = Object.fromEntries(Object.entries(process.env).filter(([key]) => !key.startsWith("GIT_")));
  Object.assign(env, {
    GIT_CONFIG_NOSYSTEM: "1", GIT_CONFIG_GLOBAL: "/dev/null",
    GIT_AUTHOR_NAME: "Fixture", GIT_AUTHOR_EMAIL: "fixture@example.invalid",
    GIT_COMMITTER_NAME: "Fixture", GIT_COMMITTER_EMAIL: "fixture@example.invalid",
  });
  const git = (cwd, ...args) => execFileSync("git", args, { cwd, env, stdio: "ignore" });
  for (const [directory, subject] of [[parent, "parent subject"], [nested, "nested subject"]]) {
    git(directory, "init", "--quiet", "--initial-branch=trunk");
    git(directory, "commit", "--quiet", "--allow-empty", "-m", subject);
  }
  git(parent, "worktree", "add", "--quiet", "-b", "linked", linked);
  git(fixture, "clone", "--quiet", "--bare", nested, bare);
  git(fixture, "clone", "--quiet", "--bare", parent, bareParent);

  const servers = [];
  t.after(async () => {
    for (const server of servers) await stopChild(server.child, { graceful: (c) => c.kill("SIGKILL"), waitMs: 500 });
    await rm(fixture, { recursive: true, force: true });
  });
  const connect = async (roots) => {
    const server = startServer(config, { MCP_REPOSITORY_ROOTS: roots.join(delimiter) });
    servers.push(server);
    await server.request({
      jsonrpc: "2.0", id: 1, method: "initialize",
      params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "meta-checkout-test", version: "1.0.0" } },
    }, 1);
    server.notification({ jsonrpc: "2.0", method: "notifications/initialized" });
    let id = 1;
    return async (repository) => {
      id += 1;
      const response = await server.request({
        jsonrpc: "2.0", id, method: "tools/call",
        params: { name: "obsidian_commit_meta", arguments: { repository } },
      }, id);
      return { isError: response.result.isError === true, payload: JSON.parse(response.result.content[0].text) };
    };
  };

  const scoped = await connect([approved, join(bareParent, "refs")]);
  const outside = await scoped(parent);
  assert.equal(outside.payload.code, "PATH_INVALID");
  for (const repository of [approved, join(approved, "inner"), join(bareParent, "refs")]) {
    assert.deepEqual(await scoped(repository), outside, repository);
  }
  for (const [repository, subject] of [
    [nested, "nested subject"], [join(nested, "inner"), "nested subject"],
    [linked, "parent subject"], [bare, "nested subject"],
  ]) {
    const result = await scoped(repository);
    assert.equal(result.isError, false, JSON.stringify(result));
    assert.equal(result.payload.subject, subject);
  }

  const wide = await connect([approved, parent]);
  assert.equal((await wide(approved)).payload.subject, "parent subject");

  const alias = join(fixture, "alias");
  await symlink(nested, alias);
  const helper = join(repositoryRoot, "helpers", "commit-meta.sh");
  const record = execFileSync("bash", [helper, "-C", nested, "--within", alias], {
    env: { ...env, OBSIDIAN_LOCAL_MD: config }, encoding: "utf8",
  });
  assert.match(record, /nested subject/);
});

test("MCP_COMMIT_META_TIMEOUT_MS caps commit metadata independently of the keeper caps", { timeout: 30_000 }, async (t) => {
  const fixture = await mkdtemp(join(tmpdir(), "mcp-meta-timeout-"));
  const vault = join(fixture, "vault");
  const config = join(fixture, "obsidian.local.md");
  const bin = join(fixture, "bin");
  await mkdir(vault);
  await mkdir(bin);
  await writeFile(join(bin, "git"), "#!/bin/sh\nsleep 4\nexit 0\n");
  await chmod(join(bin, "git"), 0o755);
  await writeFile(config, `---\nvault_path: ${vault}\n---\n`);

  const server = startServer(config, {
    PATH: `${bin}:${process.env.PATH}`,
    MCP_COMMIT_META_TIMEOUT_MS: "300",
    // Both keeper caps are far out of reach: only the commit-metadata cap can
    // end the call before the fake git's 4 s sleep does.
    MCP_KEEPER_SAVE_TIMEOUT_MS: "60000",
    MCP_DAILY_APPEND_TIMEOUT_MS: "60000",
  });
  t.after(async () => {
    await stopChild(server.child, { graceful: (c) => c.kill("SIGKILL"), waitMs: 500 });
    await rm(fixture, { recursive: true, force: true });
  });

  await server.request({
    jsonrpc: "2.0", id: 1, method: "initialize",
    params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "meta-timeout-test", version: "1.0.0" } },
  }, 1);
  server.notification({ jsonrpc: "2.0", method: "notifications/initialized" });
  const started = Date.now();
  const response = await server.request({
    jsonrpc: "2.0", id: 2, method: "tools/call",
    params: { name: "obsidian_commit_meta", arguments: { repository: repositoryRoot } },
  }, 2);
  assert.equal(response.result.isError, true);
  assert.equal(JSON.parse(response.result.content[0].text).code, "SUBPROCESS_TIMEOUT");
  // Well short of the fake git's 4 s sleep: the 300 ms cap, not a keeper cap, applied.
  assert.ok(Date.now() - started < 3_500, `commit metadata took ${Date.now() - started} ms`);
});

test("shutdown waits for cancellation to kill a process group after its leader exits", {
  skip: process.platform === "win32",
}, (t) => checkShutdownDuringCancellation(t, {}));

test("shutdown waits for cancellation when the descendant redirects both pipes", {
  skip: process.platform === "win32",
}, (t) => checkShutdownDuringCancellation(t, { redirect: true }));

test("shutdown waits for cancellation after the keeper closes its pipes", {
  skip: process.platform === "win32",
}, (t) => checkShutdownDuringCancellation(t, { redirect: true, keeper: true }));

test("shutdown waits for cancellation through repeated SIGTERM", {
  skip: process.platform === "win32",
}, (t) => checkShutdownDuringCancellation(t, { repeat: true }));

test("shutdown stops accepting keeper requests before waiting for cancellation", {
  skip: process.platform === "win32",
}, (t) => checkShutdownDuringCancellation(t, { redirect: true, keeper: true, lateRequest: true }));

test("shutdown stops accepting helper requests before waiting for cancellation", {
  skip: process.platform === "win32",
}, (t) => checkShutdownDuringCancellation(t, { redirect: true, lateRequest: true }));

test("shutdown reports a denied group kill after the leader exits", {
  skip: process.platform === "win32",
}, (t) => checkShutdownDuringCancellation(t, { denyKill: true }));

test("shutdown escalates despite a disconnected diagnostic stream", {
  skip: process.platform === "win32",
}, (t) => checkShutdownDuringCancellation(t, { closedStderr: true }));

test("shutdown skips escalation after the helper group exits", {
  skip: process.platform === "win32",
}, (t) => checkShutdownDuringCancellation(t, { ordinary: true }));

async function checkShutdownDuringCancellation(t, {
  redirect = false, keeper = false, ordinary = false, repeat = false, lateRequest = false, denyKill = false, closedStderr = false,
}) {
  const fixture = await mkdtemp(join(tmpdir(), "mcp-shutdown-cancel-"));
  const vault = join(fixture, "vault");
  const config = join(fixture, "obsidian.local.md");
  const bin = join(fixture, "bin");
  const marker = join(bin, "bash.ready");
  const trace = join(fixture, "group-signals");
  const preload = join(fixture, "shutdown-on-exit.mjs");
  await mkdir(vault);
  await mkdir(bin);
  await writeFile(config, `---\nvault_path: ${vault}\n---\n`);
  await writeFile(join(bin, "bash"), `#!/bin/sh
case "$1" in
  */${keeper ? "keeper" : "commit-meta.sh"}) ;;
  *) exit 2 ;;
esac
if [ -e "$0.ready" ]; then
  printf 'late\\n' > "$0.ready"
  exit 2
fi
if [ "${ordinary}" = true ]; then
  printf 'ready\\n' > "$0.ready"
  exec sleep 15
fi
(
  trap '' TERM
  printf 'ready\\n' > "$0.ready"
  exec sleep 15${redirect ? " >/dev/null 2>&1" : ""}
) &
wait
`, { mode: 0o755 });
  const lateCall = JSON.stringify({
    jsonrpc: "2.0", id: 3, method: "tools/call",
    params: keeper
      ? { name: "obsidian_keeper_save", arguments: { title: "Late", body: "test", resolved: true, folder_hint: "Inbox", idempotency_key: "late" } }
      : { name: "obsidian_commit_meta", arguments: { repository: repositoryRoot } },
  });
  // Keeper removes the child from activeChildren on close, before shutdown can see it.
  await writeFile(preload, `
import { ChildProcess } from "node:child_process";
import { appendFileSync, writeSync } from "node:fs";

const kill = process.kill;
process.kill = function (pid, signal) {
  if (${ordinary} && signal === "SIGKILL") writeSync(2, "attempted SIGKILL\\n");
  if (${closedStderr} && pid < 0 && signal === "SIGTERM") {
    appendFileSync(${JSON.stringify(trace)}, "group " + -pid + " denied\\n");
    throw Object.assign(new Error(), { code: "EPERM" });
  }
  if (${denyKill} && pid < 0 && signal === "SIGKILL") {
    throw Object.assign(new Error("private fixture detail"), { code: "EPERM" });
  }
  const result = kill.call(this, pid, signal);
  if (${closedStderr} && pid < 0 && signal === "SIGKILL") {
    appendFileSync(${JSON.stringify(trace)}, "group " + -pid + " SIGKILL\\n");
  } else if (pid < 0 && signal !== 0) writeSync(2, \`group \${-pid} \${signal}\\n\`);
  return result;
};

const emit = ChildProcess.prototype.emit;
ChildProcess.prototype.emit = function (event, ...args) {
  const result = emit.call(this, event, ...args);
  if (event === "${keeper ? "close" : "exit"}" && this.signalCode === "SIGTERM") {
    if (${repeat}) {
      process.kill(process.pid, "SIGTERM");
      setTimeout(() => process.kill(process.pid, "SIGTERM"), 50);
    } else {
      process.emit("SIGTERM");
      if (${lateRequest}) setImmediate(() => process.stdin.push(${JSON.stringify(lateCall + "\n")}));
    }
  }
  return result;
};
`);

  const server = startServer(config, {
    PATH: `${bin}${delimiter}${process.env.PATH}`,
    MCP_STDIO_PROFILE: keeper ? "write" : "read",
    NODE_OPTIONS: `--import=${pathToFileURL(preload).href}`,
  });
  t.after(async () => {
    await stopChild(server.child, { graceful: (c) => c.kill("SIGKILL"), waitMs: 500 });
    const signals = closedStderr ? await readFile(trace, "utf8").catch(() => "") : server.stderr();
    const group = signals.match(/group (\d+) (?:SIGTERM|denied)/)?.[1];
    if (group && !signals.includes(`group ${group} SIGKILL`)) {
      try {
        process.kill(-Number(group), "SIGKILL");
      } catch (error) {
        if (error.code !== "ESRCH") throw error;
      }
    }
    await rm(fixture, { recursive: true, force: true });
  });

  await server.request({
    jsonrpc: "2.0",
    id: 1,
    method: "initialize",
    params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "shutdown-test", version: "1.0.0" } },
  }, 1);
  server.notification({ jsonrpc: "2.0", method: "notifications/initialized" });
  server.notification({
    jsonrpc: "2.0",
    id: 2,
    method: "tools/call",
    params: keeper
      ? { name: "obsidian_keeper_save", arguments: { title: "Shutdown", body: "test", resolved: true, folder_hint: "Inbox", idempotency_key: "shutdown" } }
      : { name: "obsidian_commit_meta", arguments: { repository: repositoryRoot } },
  });
  await waitForFile(marker, (contents) => contents === "ready\n");
  if (closedStderr) server.child.stderr.destroy();
  server.notification({ jsonrpc: "2.0", method: "notifications/cancelled", params: { requestId: 2 } });

  assert.deepEqual(await closeWithin(server.child, 5_000, "stdio server after helper exit"), [0, null]);
  if (lateRequest) assert.equal(await readFile(marker, "utf8"), "ready\n");
  if (closedStderr) {
    assert.match(await readFile(trace, "utf8"), /group (\d+) denied\ngroup \1 SIGKILL\n/);
    return;
  }
  if (denyKill) {
    assert.match(server.stderr(), /group \d+ SIGTERM/);
    assert.match(server.stderr(), /helper group SIGKILL failed \(EPERM\).*direct child not signaled/);
    assert.doesNotMatch(server.stderr(), /private fixture detail/);
    return;
  }
  if (ordinary) {
    assert.match(server.stderr(), /group \d+ SIGTERM/);
    assert.doesNotMatch(server.stderr(), /SIGKILL/);
    return;
  }
  assert.match(server.stderr(), /group (\d+) SIGTERM\ngroup \1 SIGKILL\n/);
}

test("modern discovery and SIGTERM shutdown are covered separately", (t) => checkModernShutdown(t, false));

test("SIGTERM still stops helpers when subscription completion cannot drain", {
  skip: process.platform === "win32",
}, (t) => checkModernShutdown(t, true));

async function checkModernShutdown(t, blockDrain) {
  const fixture = await mkdtemp(join(tmpdir(), "mcp-signal-"));
  const vault = join(fixture, "vault");
  const config = join(fixture, "obsidian.local.md");
  const bin = join(fixture, "bin");
  const marker = join(fixture, "git-marker");
  await mkdir(vault);
  await mkdir(bin);
  await writeFile(join(bin, "git"), "#!/bin/sh\nprintf '%s\\n' \"$$\" > \"$MCP_GIT_MARKER\"\nsleep 4\nexit 0\n");
  await chmod(join(bin, "git"), 0o755);
  await writeFile(config, `---\nvault_path: ${vault}\n---\n`);

  const env = { PATH: `${bin}:${process.env.PATH}`, MCP_GIT_MARKER: marker };
  if (blockDrain) {
    env.MCP_STDIO_PROFILE = "write";
    const preload = join(fixture, "backpressure.mjs");
    await writeFile(preload, `
import { appendFileSync, writeSync } from "node:fs";
import fs from "node:fs/promises";
import { syncBuiltinESMExports } from "node:module";
import { ChildProcess } from "node:child_process";
let release;
const blocked = new Promise(resolve => { release = resolve; });
const lstat = fs.lstat;
fs.lstat = async (path, ...args) => {
  if (String(path).endsWith("/Queued")) {
    appendFileSync(${JSON.stringify(marker + ".pending")}, "pending\\n");
    await blocked;
  }
  return lstat(path, ...args);
};
const mkdtemp = fs.mkdtemp;
fs.mkdtemp = (prefix, ...args) => {
  if (prefix.endsWith("/obsidian-init-")) writeSync(2, "late staging\\n");
  return mkdtemp(prefix, ...args);
};
syncBuiltinESMExports();
const spawn = ChildProcess.prototype.spawn;
ChildProcess.prototype.spawn = function (options) {
  if (options.args.some(arg => arg.endsWith("/keeper"))) {
    writeSync(2, "late keeper\\n");
    throw new Error("unexpected keeper launch");
  }
  return spawn.call(this, options);
};
const write = process.stdout.write.bind(process.stdout);
process.stdout.write = (chunk, ...args) => {
  const message = JSON.parse(chunk);
  if (message.id === 1 && message.result?.resultType === "complete") {
    release();
    setImmediate(() => writeSync(2, "drain still blocked\\n"));
    writeSync(2, "blocked completion\\n");
    return false;
  }
  return write(chunk, ...args);
};
const kill = process.kill;
process.kill = (pid, signal) => {
  const sent = kill(pid, signal);
  if (pid < 0 && signal === "SIGTERM") writeSync(2, "group terminated\\n");
  return sent;
};
`);
    env.NODE_OPTIONS = `--import=${pathToFileURL(preload).href}`;
  }
  const server = startServer(config, env);
  t.after(async () => {
    await stopChild(server.child, { graceful: (c) => c.kill("SIGKILL"), waitMs: 500 });
    await rm(fixture, { recursive: true, force: true });
  });

  const discovery = await server.request(
    {
      jsonrpc: "2.0",
      id: 0,
      method: "server/discover",
      params: {
        _meta: {
          "io.modelcontextprotocol/protocolVersion": "2026-07-28",
          "io.modelcontextprotocol/clientCapabilities": {},
        },
      },
    },
    0,
  );
  assert.ok(discovery.result, JSON.stringify(discovery));
  assert.ok(discovery.result.supportedVersions.includes("2026-07-28"));

  if (blockDrain) {
    server.notification({
      jsonrpc: "2.0", id: 1, method: "subscriptions/listen",
      params: {
        notifications: { toolsListChanged: true },
        _meta: {
          "io.modelcontextprotocol/protocolVersion": "2026-07-28",
          "io.modelcontextprotocol/clientCapabilities": {},
        },
      },
    });
  }
  server.request(
    {
      jsonrpc: "2.0",
      id: 2,
      method: "tools/call",
      params: {
        _meta: {
          "io.modelcontextprotocol/protocolVersion": "2026-07-28",
          "io.modelcontextprotocol/clientCapabilities": {},
        },
        name: "obsidian_commit_meta",
        arguments: { repository: repositoryRoot },
      },
    },
    2,
  ).catch(() => {});
  await waitForFile(marker, (contents) => contents.trim().length > 0);
  if (blockDrain) {
    for (const id of [3, 4]) {
      server.notification({
        jsonrpc: "2.0", id, method: "tools/call",
        params: {
          _meta: {
            "io.modelcontextprotocol/protocolVersion": "2026-07-28",
            "io.modelcontextprotocol/clientCapabilities": {},
          },
          name: "obsidian_daily_append",
          arguments: {
            content: "test", target_path: `Queued/${id}.md`, idempotency_key: `queued-${id}`,
            ...(id === 4 ? { init_content: "seed" } : {}),
          },
        },
      });
    }
    await waitForFile(marker + ".pending", (contents) => contents === "pending\npending\n");
  }
  server.child.kill("SIGTERM");
  assert.deepEqual(await closeWithin(server.child, 5_000, "stdio server after SIGTERM"), [0, null]);
  if (blockDrain) {
    assert.match(server.stderr(), /blocked completion/);
    assert.match(server.stderr(), /group terminated[\s\S]*drain still blocked/);
    assert.doesNotMatch(server.stderr(), /late keeper|late staging/);
  }
}
