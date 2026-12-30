import assert from "node:assert/strict";
import { execFileSync, spawn } from "node:child_process";
import { createHmac } from "node:crypto";
import { copyFile, mkdir, mkdtemp, readFile, readdir, realpath, rm, symlink, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { test } from "node:test";
import { stopChild } from "./helpers/child.mjs";

const packageRoot = resolve(dirname(new URL(import.meta.url).pathname), "..");
const contract = JSON.parse(await readFile(join(packageRoot, "contract.json"), "utf8"));
const distRoot = join(packageRoot, "dist");
const secret = "0123456789abcdef0123456789abcdef";
const issuer = "https://issuer.example";
const audience = "claude-obsidian";

async function createIsolatedLayout() {
  const root = await mkdtemp(join(await realpath(tmpdir()), `mcp-no-helpers-${"x".repeat(190)}-`));
  const serverDir = join(root, "server");
  const vaultDir = join(root, "vault");
  const repoDir = join(root, "repo");
  await mkdir(serverDir, { recursive: true });
  await mkdir(vaultDir, { recursive: true });
  await mkdir(join(vaultDir, "Daily"), { recursive: true });
  await mkdir(repoDir, { recursive: true });
  for (const file of ["stdio.mjs", "http.mjs", "settings.mjs", "token.mjs", "tour.mjs", "version.mjs"]) {
    await copyFile(join(distRoot, file), join(serverDir, file));
  }
  await symlink(join(packageRoot, "node_modules"), join(root, "node_modules"));
  return {
    root,
    serverDir,
    vaultDir,
    repoDir,
    expectedHelper: (...segments) => join(root, "dist", "helpers", ...segments),
  };
}

async function installHelpers(layout, files) {
  for (const file of files) {
    const destination = layout.expectedHelper(file);
    await mkdir(dirname(destination), { recursive: true });
    await copyFile(join(distRoot, "helpers", file), destination);
  }
}

function startStdio(entrypoint, args, envOverrides = {}) {
  const env = { ...process.env, ...envOverrides };
  delete env.OBSIDIAN_LOCAL_MD;
  if (Object.hasOwn(envOverrides, "OBSIDIAN_LOCAL_MD") && envOverrides.OBSIDIAN_LOCAL_MD !== undefined) {
    env.OBSIDIAN_LOCAL_MD = envOverrides.OBSIDIAN_LOCAL_MD;
  }
  const child = spawn(process.execPath, [entrypoint, ...args], {
    cwd: tmpdir(),
    env,
    stdio: ["pipe", "pipe", "pipe"],
  });
  let stdout = "";
  let stderr = "";
  let childError;
  const messages = [];
  let waiter;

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
      messages.push(JSON.parse(line));
      waiter?.();
      waiter = undefined;
    }
  });
  child.stderr.on("data", (chunk) => {
    stderr += chunk;
  });
  child.on("error", (error) => {
    childError = error;
    waiter?.();
    waiter = undefined;
  });

  return {
    child,
    stderr: () => stderr,
    async request(message, id) {
      child.stdin.write(`${JSON.stringify(message)}\n`);
      for (;;) {
        if (childError) throw childError;
        const response = messages.find((candidate) => candidate.id === id);
        if (response) return response;
        await Promise.race([
          new Promise((resolveWait) => {
            waiter = resolveWait;
          }),
          new Promise((_, reject) => {
            setTimeout(() => reject(new Error(`timed out waiting for MCP response ${id}`)), 3000);
          }),
        ]);
      }
    },
    notification(message) {
      child.stdin.write(`${JSON.stringify(message)}\n`);
    },
  };
}

function initializeMessage(id = 1) {
  return {
    jsonrpc: "2.0",
    id,
    method: "initialize",
    params: {
      protocolVersion: "2025-11-25",
      capabilities: {},
      clientInfo: { name: "helper-resolution-test", version: "1.0.0" },
    },
  };
}

function bearerToken(scope = "vault:read repo:read") {
  const header = Buffer.from(JSON.stringify({ alg: "HS256", typ: "JWT" })).toString("base64url");
  const payload = Buffer.from(JSON.stringify({
    aud: audience,
    exp: Math.floor(Date.now() / 1000) + 300,
    iss: issuer,
    scope,
    sub: "helper-resolution-test",
  })).toString("base64url");
  const signature = createHmac("sha256", secret).update(`${header}.${payload}`).digest("base64url");
  return `${header}.${payload}.${signature}`;
}

function startHttp(entrypoint, startupTimeout = 5000, envOverrides = {}) {
  const env = {
    ...process.env,
    MCP_HTTP_BIND: "127.0.0.1",
    MCP_HTTP_PORT: "0",
    MCP_HTTP_JWT_SECRET: secret,
    MCP_HTTP_JWT_ISSUER: issuer,
    MCP_HTTP_JWT_AUDIENCE: audience,
    MCP_HTTP_ALLOWED_HOSTS: "127.0.0.1,localhost",
    MCP_HTTP_ALLOWED_ORIGINS: "https://allowed.example",
  };
  delete env.OBSIDIAN_LOCAL_MD;
  Object.assign(env, envOverrides);
  const child = spawn(process.execPath, [entrypoint], {
    cwd: tmpdir(),
    env,
    stdio: ["ignore", "pipe", "pipe"],
  });
  let stderr = "";
  let cleanup;
  const ready = new Promise((resolveReady, rejectReady) => {
    const timer = setTimeout(() => rejectReady(new Error("timed out waiting for HTTP readiness")), startupTimeout);
    child.stderr.setEncoding("utf8");
    child.stderr.on("data", (chunk) => {
      stderr += chunk;
    });
    const onStderr = () => {
      const match = stderr.match(/mcp-http-listening (http:\/\/[^\s]+)/);
      if (match) resolveReady(match[1]);
    };
    child.stderr.on("data", onStderr);
    child.once("error", rejectReady);
    child.once("exit", (code, signal) => {
      rejectReady(new Error(`HTTP server exited before listening: ${code ?? signal}`));
    });
    cleanup = () => {
      clearTimeout(timer);
      child.stderr.off("data", onStderr);
    };
  }).finally(() => cleanup());
  return { child, ready, stderr: () => stderr };
}

async function startHttpSession(t, layout, scope) {
  const config = join(layout.root, "obsidian.local.md");
  await writeFile(config, `---\nvault_path: ${layout.vaultDir}\ndaily_path: Daily/\n---\n`);
  const server = startHttp(join(layout.serverDir, "http.mjs"), 5000, {
    OBSIDIAN_LOCAL_MD: config,
    MCP_REPOSITORY_ROOTS: layout.repoDir,
  });
  t.after(() => stopChild(server.child, { graceful: (c) => c.kill("SIGTERM") }));
  const url = await server.ready;
  const token = bearerToken(scope);
  let sessionId;
  const post = async (message) => {
    const response = await fetch(`${url}/mcp`, {
      method: "POST",
      headers: {
        Accept: "application/json, text/event-stream",
        Authorization: `Bearer ${token}`,
        "Content-Type": "application/json",
        Origin: "https://allowed.example",
        ...(sessionId ? { "Mcp-Session-Id": sessionId, "MCP-Protocol-Version": "2025-11-25" } : {}),
      },
      body: JSON.stringify(message),
    });
    sessionId ??= response.headers.get("mcp-session-id");
    return { status: response.status, body: await response.text() };
  };
  const initialized = await post(initializeMessage(1));
  assert.equal(initialized.status, 200, initialized.body);
  await post({ jsonrpc: "2.0", method: "notifications/initialized" });
  return {
    async callTool(id, name, args) {
      const { status, body } = await post({ jsonrpc: "2.0", id, method: "tools/call", params: { name, arguments: args } });
      assert.equal(status, 200, body);
      const data = body.split(/\r?\n/).filter((line) => line.startsWith("data: {")).map((line) => JSON.parse(line.slice("data: ".length)));
      const message = data.find((candidate) => candidate.id === id) ?? JSON.parse(body);
      return { body, result: message.result };
    },
    async helperDiagnostics() {
      await stopChild(server.child, { graceful: (c) => c.kill("SIGTERM") });
      return server.stderr().split("\n")
        .filter((line) => line.startsWith("mcp-http-error "))
        .map((line) => JSON.parse(line.slice("mcp-http-error ".length)));
    },
  };
}

for (const [name, source, error] of [
  ["exits successfully", "process.exit(0);", /exited before listening: 0/],
  ["stalls", "setInterval(() => {}, 1000);", /timed out waiting for HTTP readiness/],
]) {
  test(`HTTP fixture rejects when its child ${name}`, { timeout: 2500 }, async (t) => {
    const root = await mkdtemp(join(tmpdir(), "mcp-http-readiness-"));
    t.after(() => rm(root, { recursive: true, force: true }));
    const entrypoint = join(root, "http.mjs");
    await writeFile(entrypoint, source);
    const server = startHttp(entrypoint, 500);
    t.after(() => stopChild(server.child, { graceful: (c) => c.kill("SIGTERM") }));
    await assert.rejects(server.ready, error);
  });
}

test("stdio initialize without --vault names missing resolve-config.sh", async (t) => {
  const layout = await createIsolatedLayout();
  t.after(async () => {
    await rm(layout.root, { recursive: true, force: true });
  });
  const server = startStdio(join(layout.serverDir, "stdio.mjs"), ["--stdio"]);
  t.after(() => stopChild(server.child));

  const response = await server.request(initializeMessage(1), 1);
  const expectedPath = layout.expectedHelper("lib", "resolve-config.sh");
  assert.equal(response.error?.code, -32603);
  assert.notEqual(response.error?.message, "Internal server error");
  assert.equal(response.error?.data?.code, "CONFIG_INVALID");
  assert.ok(response.error?.message?.includes(expectedPath), `expected ${expectedPath} in ${response.error?.message}`);
  assert.ok(response.error?.data?.detail?.includes(expectedPath), `expected ${expectedPath} in ${response.error?.data?.detail}`);
});

test("stdio uses the stable config when the literal override is missing", async (t) => {
  const layout = await createIsolatedLayout();
  t.after(() => rm(layout.root, { recursive: true, force: true }));
  await installHelpers(layout, ["lib/resolve-config.sh"]);

  const configHome = join(layout.root, "config");
  const stableConfig = join(configHome, "claude-obsidian", "obsidian.local.md");
  const alternateConfig = join(layout.root, "alternate.local.md");
  const alternateVault = join(layout.root, "alternate-vault");
  await mkdir(dirname(stableConfig), { recursive: true });
  await mkdir(join(alternateVault, "Daily"), { recursive: true });
  await writeFile(stableConfig, `---\nvault_path: ${layout.vaultDir}\ndaily_path: Daily/\n---\n`);
  await writeFile(alternateConfig, `---\nvault_path: ${alternateVault}\ndaily_path: Daily/\n---\n`);
  const note = "2026-12-18.md";
  await writeFile(join(layout.vaultDir, "Daily", note), "Stable vault note");
  await writeFile(join(alternateVault, "Daily", note), "Alternate vault note");

  const server = startStdio(join(layout.serverDir, "stdio.mjs"), ["--stdio"], {
    XDG_CONFIG_HOME: configHome,
    OBSIDIAN_LOCAL_MD: `${alternateConfig} `,
  });
  t.after(() => stopChild(server.child));
  const initialized = await server.request(initializeMessage(1), 1);
  assert.equal(initialized.result?.protocolVersion, "2025-11-25");
  server.notification({ jsonrpc: "2.0", method: "notifications/initialized" });

  const response = await server.request({
    jsonrpc: "2.0",
    id: 2,
    method: "resources/read",
    params: { uri: "obsidian://daily/2026-12-18" },
  }, 2);
  assert.equal(response.result?.contents[0]?.text, "Stable vault note");
});

test("HTTP initialize reports an unavailable helper and logs its full path to stderr", async (t) => {
  const layout = await createIsolatedLayout();
  t.after(async () => {
    await rm(layout.root, { recursive: true, force: true });
  });
  const server = startHttp(join(layout.serverDir, "http.mjs"));
  t.after(() => stopChild(server.child, { graceful: (c) => c.kill("SIGTERM") }));

  const url = await server.ready;
  const host = new URL(url).host;
  const response = await fetch(`${url}/mcp`, {
    method: "POST",
    headers: {
      Accept: "application/json, text/event-stream",
      Authorization: `Bearer ${bearerToken()}`,
      "Content-Type": "application/json",
      Host: host,
      Origin: "https://allowed.example",
    },
    body: JSON.stringify(initializeMessage(1)),
  });
  assert.equal(response.status, 500);
  const body = await response.json();
  const expectedPath = layout.expectedHelper("lib", "resolve-config.sh");
  assert.deepEqual(body.error, {
    code: -32603,
    message: "HELPER_UNAVAILABLE",
    data: { code: "CONFIG_INVALID", detail: "HELPER_UNAVAILABLE" },
  });
  await stopChild(server.child, { graceful: (c) => c.kill("SIGTERM") });
  const diagnostic = server.stderr().split("\n").find((line) => line.startsWith("mcp-http-error "));
  assert.ok(diagnostic, server.stderr());
  assert.deepEqual(JSON.parse(diagnostic.slice("mcp-http-error ".length)), {
    code: "CONFIG_INVALID",
    detail: `Required helper script is missing: ${expectedPath}`,
  });
});

for (const [condition, diagnostic] of [["directory", "is not a file"], ["symlink loop", "could not be inspected"]]) {
  test(`stdio initialize distinguishes a resolver ${condition}`, async (t) => {
    const layout = await createIsolatedLayout();
    t.after(() => rm(layout.root, { recursive: true, force: true }));
    const expectedPath = layout.expectedHelper("lib", "resolve-config.sh");
    if (condition === "directory") {
      await mkdir(expectedPath, { recursive: true });
    } else {
      await mkdir(dirname(expectedPath), { recursive: true });
      await symlink("resolve-config.sh", expectedPath);
    }
    const server = startStdio(join(layout.serverDir, "stdio.mjs"), ["--stdio"]);
    t.after(() => stopChild(server.child));
    const response = await server.request(initializeMessage(), 1);
    assert.equal(response.error?.data?.code, "CONFIG_INVALID");
    assert.ok(response.error?.message?.includes(diagnostic));
    assert.ok(response.error?.message?.includes(expectedPath));
    assert.doesNotMatch(response.error.message, /ELOOP|statSync/);
  });
}

for (const missing of ["commit-meta.sh", "lib/commit-capture-parse.sh"]) {
  test(`obsidian_commit_meta names missing ${missing}`, async (t) => {
    const layout = await createIsolatedLayout();
    t.after(async () => {
      await rm(layout.root, { recursive: true, force: true });
    });
    if (missing !== "commit-meta.sh") {
      await installHelpers(layout, ["commit-meta.sh"]);
      execFileSync("git", ["init", layout.repoDir], { stdio: "ignore" });
    }
    const server = startStdio(join(layout.serverDir, "stdio.mjs"), [
      "--stdio",
      "--vault",
      layout.vaultDir,
      "--repo-root",
      layout.repoDir,
    ]);
    t.after(() => stopChild(server.child));

    const initialized = await server.request(initializeMessage(1), 1);
    assert.equal(initialized.result?.protocolVersion, "2025-11-25");
    server.notification({ jsonrpc: "2.0", method: "notifications/initialized" });

    const response = await server.request({
      jsonrpc: "2.0",
      id: 2,
      method: "tools/call",
      params: {
        name: "obsidian_commit_meta",
        arguments: { repository: layout.repoDir },
      },
    }, 2);
    assert.equal(response.result?.isError, true);
    const payload = JSON.parse(response.result.content[0].text);
    const expectedPath = layout.expectedHelper(missing);
    assert.equal(payload.code, "CONFIG_INVALID");
    assert.ok(contract.tools.obsidian_commit_meta.errors.includes(payload.code), `${payload.code} is not declared in contract.json`);
    assert.ok(payload.detail?.includes(expectedPath), `expected ${expectedPath} in ${payload.detail}`);
  });
}

for (const missing of ["commit-meta.sh", "lib/commit-capture-parse.sh"]) {
  test(`HTTP obsidian_commit_meta hides the path of missing ${missing}`, async (t) => {
    const layout = await createIsolatedLayout();
    t.after(() => rm(layout.root, { recursive: true, force: true }));
    if (missing !== "commit-meta.sh") await installHelpers(layout, ["commit-meta.sh"]);
    const session = await startHttpSession(t, layout, "repo:read");

    const { body, result } = await session.callTool(2, "obsidian_commit_meta", { repository: layout.repoDir });
    assert.equal(result.isError, true);
    assert.deepEqual(JSON.parse(result.content[0].text), { code: "CONFIG_INVALID", detail: "HELPER_UNAVAILABLE" });
    assert.ok(!body.includes(layout.root), body);
    assert.deepEqual(await session.helperDiagnostics(), [
      { code: "CONFIG_INVALID", detail: `Required helper script is missing: ${layout.expectedHelper(missing)}` },
    ]);
  });
}

const keeperFiles = ["keeper", "lib/note-hash.sh", "lib/vault-index.sh", "lib/resolve-config.sh"];
for (const missing of keeperFiles) {
  test(`write tools name missing ${missing}`, async (t) => {
    const layout = await createIsolatedLayout();
    t.after(async () => {
      await rm(layout.root, { recursive: true, force: true });
    });
    if (missing !== "keeper") await installHelpers(layout, keeperFiles.filter((file) => file !== missing));
    const server = startStdio(join(layout.serverDir, "stdio.mjs"), [
      "--stdio",
      "--vault",
      layout.vaultDir,
      "--write",
    ]);
    t.after(() => stopChild(server.child));

    const initialized = await server.request(initializeMessage(1), 1);
    assert.equal(initialized.result?.protocolVersion, "2025-11-25");
    server.notification({ jsonrpc: "2.0", method: "notifications/initialized" });

    const expectedPath = layout.expectedHelper(missing);

    const saveResponse = await server.request({
      jsonrpc: "2.0",
      id: 2,
      method: "tools/call",
      params: {
        name: "obsidian_keeper_save",
        arguments: {
          title: "Missing Keeper Test",
          body: "Body text",
          folder_hint: "Inbox",
          resolved: true,
        },
      },
    }, 2);
    assert.equal(saveResponse.result?.isError, true);
    const savePayload = JSON.parse(saveResponse.result.content[0].text);
    assert.equal(savePayload.code, "CONFIG_INVALID");
    assert.equal(savePayload.error_code, "CONFIG_INVALID");
    assert.equal(saveResponse.result?.structuredContent?.error_code, "CONFIG_INVALID");
    assert.ok(savePayload.detail?.includes(expectedPath), `expected ${expectedPath} in ${savePayload.detail}`);
    assert.deepEqual(saveResponse.result.structuredContent.warnings, [`Required helper script is missing: ${expectedPath}`]);

    const appendResponse = await server.request({
      jsonrpc: "2.0",
      id: 3,
      method: "tools/call",
      params: {
        name: "obsidian_daily_append",
        arguments: { content: "Daily note entry" },
      },
    }, 3);
    assert.equal(appendResponse.result?.isError, true);
    const appendPayload = JSON.parse(appendResponse.result.content[0].text);
    assert.equal(appendPayload.code, "CONFIG_INVALID");
    assert.equal(appendPayload.error_code, "CONFIG_INVALID");
    assert.equal(appendResponse.result?.structuredContent?.error_code, "CONFIG_INVALID");
    assert.ok(appendPayload.detail?.includes(expectedPath), `expected ${expectedPath} in ${appendPayload.detail}`);
    assert.deepEqual(appendResponse.result.structuredContent.warnings, [`Required helper script is missing: ${expectedPath}`]);
    assert.deepEqual(await readdir(layout.vaultDir), ["Daily"]);
    assert.deepEqual(await readdir(join(layout.vaultDir, "Daily")), []);
  });
}

for (const missing of keeperFiles) {
  test(`HTTP write tools hide the path of missing ${missing}`, async (t) => {
    const layout = await createIsolatedLayout();
    t.after(() => rm(layout.root, { recursive: true, force: true }));
    if (missing !== "keeper") await installHelpers(layout, keeperFiles.filter((file) => file !== missing));
    const session = await startHttpSession(t, layout, "vault:write");

    for (const [id, name, args] of [
      [2, "obsidian_keeper_save", { title: "Missing Keeper Test", body: "Body text", folder_hint: "Inbox", resolved: true, idempotency_key: "save-key" }],
      [3, "obsidian_daily_append", { content: "Daily note entry", idempotency_key: "append-key" }],
    ]) {
      const { body, result } = await session.callTool(id, name, args);
      assert.equal(result.isError, true);
      const payload = JSON.parse(result.content[0].text);
      assert.equal(payload.code, "CONFIG_INVALID");
      assert.equal(payload.detail, "HELPER_UNAVAILABLE");
      assert.deepEqual(payload.warnings, ["HELPER_UNAVAILABLE"]);
      assert.equal(result.structuredContent.error_code, "CONFIG_INVALID");
      assert.deepEqual(result.structuredContent.warnings, ["HELPER_UNAVAILABLE"]);
      assert.ok(!body.includes(layout.root), body);
    }
    const diagnostic = { code: "CONFIG_INVALID", detail: `Required helper script is missing: ${layout.expectedHelper(missing)}` };
    assert.deepEqual(await session.helperDiagnostics(), [diagnostic, diagnostic]);
  });
}
