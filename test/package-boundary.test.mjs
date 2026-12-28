import assert from "node:assert/strict";
import { access, chmod, copyFile, cp, lstat, mkdir, mkdtemp, readFile, readdir, realpath, rm, stat, symlink, writeFile } from "node:fs/promises";
import { existsSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { execFileSync, spawn } from "node:child_process";
import { createHmac } from "node:crypto";
import { test } from "node:test";
import { closeWithin, stopChild } from "./helpers/child.mjs";

const packageRoot = resolve(dirname(new URL(import.meta.url).pathname), "..");
let repositoryRoot = packageRoot;
try {
  repositoryRoot = execFileSync("git", ["rev-parse", "--show-toplevel"], { cwd: packageRoot, encoding: "utf8" }).trim();
} catch {
  // Outside a git checkout (e.g. unpacked tarball), fall back to packageRoot.
}
const httpSecret = "0123456789abcdef0123456789abcdef";
const httpIssuer = "https://issuer.example";
const httpAudience = "claude-obsidian";

function httpToken() {
  const header = Buffer.from(JSON.stringify({ alg: "HS256", typ: "JWT" })).toString("base64url");
  const payload = Buffer.from(JSON.stringify({
    aud: httpAudience,
    exp: Math.floor(Date.now() / 1000) + 300,
    iss: httpIssuer,
    scope: "vault:read vault:write",
  })).toString("base64url");
  const signature = createHmac("sha256", httpSecret).update(`${header}.${payload}`).digest("base64url");
  return `${header}.${payload}.${signature}`;
}

function collectOutput(child) {
  let stdout = "";
  let stderr = "";
  let pendingStdout = "";
  const lines = [];
  const waiters = [];

  child.stdout.setEncoding("utf8");
  child.stderr.setEncoding("utf8");
  child.stdout.on("data", (chunk) => {
    stdout += chunk;
    pendingStdout += chunk;
    let newline = pendingStdout.indexOf("\n");
    while (newline >= 0) {
      const line = pendingStdout.slice(0, newline).replace(/\r$/, "");
      pendingStdout = pendingStdout.slice(newline + 1);
      const waiter = waiters.shift();
      if (waiter) waiter.resolve(line);
      else lines.push(line);
      newline = pendingStdout.indexOf("\n");
    }
  });
  child.stderr.on("data", (chunk) => { stderr += chunk; });

  const rejectWaiters = (error) => {
    for (const waiter of waiters.splice(0)) waiter.reject(error);
  };
  child.once("error", rejectWaiters);
  child.once("close", (code, signal) => {
    rejectWaiters(new Error(`stdio launcher exited before responding: ${code ?? signal}`));
  });

  return {
    nextLine() {
      if (lines.length > 0) return Promise.resolve(lines.shift());
      return new Promise((resolveLine, reject) => {
        waiters.push({ resolve: resolveLine, reject });
        setTimeout(() => reject(new Error(`stdio launcher sent no response within 60 s: ${stderr}`)), 60_000).unref();
      });
    },
    get stdout() { return stdout; },
    get stderr() { return stderr; },
  };
}

async function run(command, args, { limitMs = 120_000, ...options } = {}) {
  // Its own process group, so a timeout also reaches descendants such as the
  // test runner under `npm test`; survivors would keep our pipes, and this file, open.
  // It misses commands a nested copy of this suite starts, which get their own groups.
  const child = spawn(command, args, { ...options, detached: true, stdio: ["ignore", "pipe", "pipe"] });
  let stdout = "";
  let stderr = "";
  child.stdout.setEncoding("utf8");
  child.stderr.setEncoding("utf8");
  child.stdout.on("data", (chunk) => { stdout += chunk; });
  child.stderr.on("data", (chunk) => { stderr += chunk; });
  const label = `${command} ${args.join(" ")}`;
  let code;
  let signal;
  try {
    [code, signal] = await closeWithin(child, limitMs, label);
  } catch (error) {
    try {
      if (child.pid) process.kill(-child.pid, "SIGKILL");
    } catch {
      // The whole group is already gone.
    }
    error.message += `\nstdout: ${stdout.slice(-4000)}\nstderr: ${stderr.slice(-4000)}`;
    throw error;
  }
  if (code !== 0) {
    throw new Error(`${label} exited with ${code ?? signal}\nstdout: ${stdout.slice(-4000)}\nstderr: ${stderr.slice(-4000)}`);
  }
  return { stdout, stderr };
}

async function waitForPath(path) {
  const deadline = Date.now() + 5000;
  while (Date.now() < deadline) {
    try {
      await access(path);
      return;
    } catch {
      // Poll until the child creates the path or the deadline expires.
    }
    await new Promise((resolveWait) => setTimeout(resolveWait, 10));
  }
  throw new Error(`timed out waiting for ${path}`);
}

async function initialize(child, output, id = 1) {
  child.stdin.write(`${JSON.stringify({
    jsonrpc: "2.0",
    id,
    method: "initialize",
    params: {
      protocolVersion: "2025-11-25",
      capabilities: {},
      clientInfo: { name: "package-boundary-test", version: "1.0.0" },
    },
  })}\n`);
  const response = JSON.parse(await output.nextLine());
  assert.equal(response.jsonrpc, "2.0");
  assert.equal(response.id, id);
  assert.equal(response.result?.protocolVersion, "2025-11-25");
  child.stdin.write(`${JSON.stringify({ jsonrpc: "2.0", method: "notifications/initialized" })}\n`);
  return response;
}

async function close(child) {
  child.stdin.end();
  assert.deepEqual(await closeWithin(child, 2_000, "stdio launcher after stdin closed"), [0, null]);
}

async function closeHttp(child) {
  child.kill("SIGTERM");
  assert.deepEqual(await closeWithin(child, 5_000, "HTTP launcher after SIGTERM"), [0, null]);
}

async function stopAndRemove(children, fixture) {
  try {
    await Promise.all([...children].map((child) => stopChild(child, { graceful: (c) => c.kill("SIGTERM") })));
  } finally {
    await rm(fixture, { recursive: true, force: true });
  }
}

function httpReady(child) {
  return new Promise((resolveReady, rejectReady) => {
    let stderr = "";
    child.stderr.setEncoding("utf8");
    child.stderr.on("data", (chunk) => {
      stderr += chunk;
      const match = stderr.match(/mcp-http-listening (http:\/\/127\.0\.0\.1:\d+)/);
      if (match) resolveReady(match[1]);
    });
    child.once("error", rejectReady);
    child.once("close", (code, signal) => rejectReady(new Error(`HTTP launcher exited before ready (${code ?? signal}): ${stderr}`)));
    setTimeout(() => rejectReady(new Error(`HTTP launcher not listening after 30 s: ${stderr}`)), 30_000).unref();
  });
}

function assertMcpOutput(output) {
  for (const [index, line] of output.stdout.split(/\r?\n/).entries()) {
    if (line.trim() === "") continue;
    let message;
    try {
      message = JSON.parse(line);
    } catch {
      assert.fail(`stdout line ${index + 1} is not JSON-RPC: ${line}`);
    }
    const isRequest = typeof message.method === "string";
    const isResponse = Object.hasOwn(message, "id")
      && (Object.hasOwn(message, "result") !== Object.hasOwn(message, "error"));
    assert.equal(message.jsonrpc, "2.0", `stdout line ${index + 1} is not JSON-RPC 2.0`);
    assert.ok(isRequest || isResponse, `stdout line ${index + 1} is not an MCP message`);
  }
  assert.equal(output.stderr, "");
}

test("run reports both output tails when a command exits nonzero", async () => {
  const script = 'process.stdout.write("x".repeat(4001) + "not ok"); process.stderr.write("y".repeat(4001) + "notice"); process.exitCode = 7';
  await assert.rejects(run(process.execPath, ["-e", script]), /exited with 7\nstdout: x{3994}not ok\nstderr: y{3994}notice$/);
});

test("run kills the whole process group when its limit expires (#171)", { timeout: 30_000 }, async (t) => {
  const fixture = await mkdtemp(join(tmpdir(), "mcp-run-limit-"));
  t.after(() => rm(fixture, { recursive: true, force: true }));
  const pidFile = join(fixture, "pid");
  // The trailing `:` stops sh from exec'ing node, which would leave no grandchild.
  const script = `echo progress; echo problem >&2; "${process.execPath}" -e 'require("fs").writeFileSync(process.argv[1], String(process.pid)); setInterval(() => {}, 1000)' "${pidFile}"; :`;
  await assert.rejects(run("sh", ["-c", script], { limitMs: 5_000 }), /still running after 5000 ms\nstdout: progress\n\nstderr: problem\n$/);
  const pid = Number(await readFile(pidFile, "utf8"));
  assert.ok(pid > 0);
  const deadline = Date.now() + 5_000;
  let alive = true;
  while (alive && Date.now() < deadline) {
    try {
      process.kill(pid, 0);
      await new Promise((resolveWait) => setTimeout(resolveWait, 20));
    } catch {
      alive = false;
    }
  }
  if (alive) process.kill(pid, "SIGKILL");
  assert.equal(alive, false, "grandchild outlived the run() limit");
});

test("packed tarball installs its locked runtime dependencies with npm ci", { timeout: 60_000 }, async (t) => {
  // Below this test's own timeout, so a stuck command is stopped and named.
  const runDeadline = Date.now() + 55_000;
  const fixture = await mkdtemp(join(tmpdir(), "mcp-locked-install-"));
  const children = new Set();
  t.after(() => stopAndRemove(children, fixture));
  await run("npm", ["pack", "--silent", "--ignore-scripts", "--pack-destination", fixture], { cwd: packageRoot, limitMs: runDeadline - Date.now() });
  const tarball = join(fixture, (await readdir(fixture)).find((name) => name.endsWith(".tgz")));
  await run("tar", ["-xzf", tarball, "-C", fixture], { cwd: fixture, limitMs: runDeadline - Date.now() });
  const installedRoot = join(fixture, "package");
  const lockPath = join(installedRoot, "dist", "runtime-lock.json");
  const lock = JSON.parse(await readFile(lockPath, "utf8"));
  assert.deepEqual(lock, JSON.parse(await readFile(join(packageRoot, "package-lock.json"), "utf8")));
  const manifest = JSON.parse(await readFile(join(installedRoot, "package.json"), "utf8"));
  assert.equal(lock.version, manifest.version);
  assert.deepEqual(lock.packages[""].dependencies, manifest.dependencies);
  await copyFile(lockPath, join(installedRoot, "package-lock.json"));
  await run("npm", ["ci", "--omit=dev", "--ignore-scripts", "--no-audit", "--no-fund"], { cwd: installedRoot, limitMs: runDeadline - Date.now() });
  for (const [path, entry] of Object.entries(lock.packages)) {
    if (path === "" || entry.dev) continue;
    const dependency = JSON.parse(await readFile(join(installedRoot, path, "package.json"), "utf8"));
    assert.equal(dependency.version, entry.version, path);
  }
  await assert.rejects(stat(join(installedRoot, "node_modules", "typescript")), { code: "ENOENT" });
  const vault = join(fixture, "vault");
  const config = join(fixture, "obsidian.local.md");
  await mkdir(vault);
  await writeFile(config, `---\nvault_path: ${vault}\ndaily_path: Daily/\n---\n`);
  const child = spawn(process.execPath, [join(installedRoot, "dist", "stdio.mjs")], {
    cwd: fixture,
    env: { ...process.env, OBSIDIAN_LOCAL_MD: config, MCP_STDIO_PROFILE: "read" },
    stdio: ["pipe", "pipe", "pipe"],
  });
  children.add(child);
  const output = collectOutput(child);
  const initialized = await initialize(child, output);
  assert.equal(initialized.result.serverInfo.version, manifest.version);
  await close(child);
  assertMcpOutput(output);

  const http = spawn(process.execPath, [join(installedRoot, "dist", "http.mjs")], {
    cwd: fixture,
    env: {
      ...process.env, OBSIDIAN_LOCAL_MD: config,
      MCP_HTTP_BIND: "127.0.0.1", MCP_HTTP_PORT: "0",
      MCP_HTTP_JWT_SECRET: httpSecret, MCP_HTTP_JWT_ISSUER: httpIssuer,
      MCP_HTTP_JWT_AUDIENCE: httpAudience, MCP_HTTP_ALLOWED_HOSTS: "127.0.0.1",
      MCP_HTTP_ALLOWED_ORIGINS: "https://allowed.example",
    },
    stdio: ["ignore", "ignore", "pipe"],
  });
  children.add(http);
  const url = `${await httpReady(http)}/mcp`;
  const headers = {
    Accept: "application/json, text/event-stream", "Content-Type": "application/json",
    Authorization: `Bearer ${httpToken()}`, Origin: "https://allowed.example",
  };
  const response = await fetch(url, {
    method: "POST", headers,
    body: JSON.stringify({ jsonrpc: "2.0", id: 1, method: "initialize", params: {
      protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "locked-install", version: "1" },
    } }),
  });
  assert.equal(response.status, 200);
  assert.equal((await response.json()).result.serverInfo.version, manifest.version);
  const session = response.headers.get("mcp-session-id");
  assert.ok(session);
  const write = await fetch(url, {
    method: "POST",
    headers: { ...headers, "Mcp-Session-Id": session, "MCP-Protocol-Version": "2025-11-25" },
    body: JSON.stringify({ jsonrpc: "2.0", id: 2, method: "tools/call", params: {
      name: "obsidian_daily_append", arguments: {
        date: "2026-10-27", content: "Locked runtime installation", idempotency_key: "locked-install",
      },
    } }),
  });
  assert.equal(write.status, 200);
  assert.equal((await write.json()).result.structuredContent.status, "committed");
  assert.match(await readFile(join(vault, "Daily", "2026-10-27.md"), "utf8"), /Locked runtime installation/);
  await closeHttp(http);
});

test("packed package exposes a built stdio launcher that works outside the install directory", async (t) => {
  const packageManifest = JSON.parse(await readFile(join(packageRoot, "package.json"), "utf8"));
  assert.deepEqual(packageManifest.bin, {
    "obsidian-mcp": "dist/stdio.mjs",
    "claude-obsidian-mcp": "dist/stdio.mjs",
    "claude-obsidian-mcp-http": "dist/http.mjs",
    "obsidian-mcp-renew-token": "dist/renew-token.mjs",
  });

  const fixture = await mkdtemp(join(tmpdir(), "mcp-package-boundary-"));
  const children = new Set();
  t.after(() => stopAndRemove(children, fixture));
  const installRoot = join(fixture, "install");
  const externalCwd = join(fixture, "external");
  const vault = join(fixture, "vault");
  const config = join(fixture, "obsidian.local.md");
  await mkdir(installRoot);
  await mkdir(externalCwd);
  await mkdir(vault);
  await mkdir(join(vault, "Journal", "Days"), { recursive: true });
  await run("git", ["init", "--quiet"], { cwd: externalCwd });
  await writeFile(join(vault, "note.md"), "# note\n");
  await writeFile(config, `---\nvault_path: ${vault}\ndaily_path: Journal/Days/\nfrontmatter_required: tags type\nkeeper_host_priority: package-boundary-test\nkeeper_interval_secs: 900\n---\n`);

  await run("npm", ["pack", "--silent", "--ignore-scripts", "--pack-destination", fixture], { cwd: packageRoot });
  const tarball = join(fixture, (await readdir(fixture)).find((name) => name.endsWith(".tgz")));
  await run("npm", ["install", "--ignore-scripts", "--no-audit", "--no-fund", "--prefix", installRoot, tarball], { cwd: externalCwd });

  const installedPackage = join(installRoot, "node_modules", "@nhangen", "obsidian-mcp");
  const launcher = join(installRoot, "node_modules", ".bin", "claude-obsidian-mcp");
  const binLauncher = join(installRoot, "node_modules", ".bin", "obsidian-mcp");
  const httpLauncher = join(installRoot, "node_modules", ".bin", "claude-obsidian-mcp-http");
  const launcherStats = await stat(launcher);
  assert.ok((launcherStats.mode & 0o111) !== 0);
  assert.ok(((await stat(binLauncher)).mode & 0o111) !== 0);
  assert.ok(((await stat(httpLauncher)).mode & 0o111) !== 0);
  await stat(join(installedPackage, "dist", "stdio.mjs"));
  await stat(join(installedPackage, "dist", "helpers", "lib", "resolve-config.sh"));
  for (const packOnly of ["bundle", "stdio-build-provenance.json"]) {
    await assert.rejects(stat(join(installedPackage, "dist", packOnly)), { code: "ENOENT" }, `npm package ships dist/${packOnly}`);
  }
  await stat(join(installedPackage, "dist", "helpers", "commit-meta.sh"));

  const baseEnvironment = { ...process.env };
  delete baseEnvironment.MCP_REPOSITORY_ROOTS;
  const defaultChild = spawn(launcher, [], {
    cwd: externalCwd,
    env: { ...baseEnvironment, OBSIDIAN_LOCAL_MD: config },
    stdio: ["pipe", "pipe", "pipe"],
  });
  const explicitChild = spawn(launcher, [], {
    cwd: externalCwd,
    env: { ...baseEnvironment, OBSIDIAN_LOCAL_MD: config, MCP_REPOSITORY_ROOTS: repositoryRoot, MCP_STDIO_PROFILE: "write" },
    stdio: ["pipe", "pipe", "pipe"],
  });
  children.add(defaultChild).add(explicitChild);
  const defaultOutput = collectOutput(defaultChild);
  const explicitOutput = collectOutput(explicitChild);

  await initialize(defaultChild, defaultOutput);
  defaultChild.stdin.write(`${JSON.stringify({
    jsonrpc: "2.0",
    id: 2,
    method: "tools/call",
    params: { name: "obsidian_commit_meta", arguments: { repository: externalCwd } },
  })}\n`);
  const deniedMetadata = JSON.parse(await defaultOutput.nextLine());
  assert.equal(deniedMetadata.id, 2);
  assert.equal(deniedMetadata.result?.isError, true);
  assert.equal(JSON.parse(deniedMetadata.result.content[0].text).code, "PATH_INVALID");
  await close(defaultChild);
  assertMcpOutput(defaultOutput);

  await initialize(explicitChild, explicitOutput);
  explicitChild.stdin.write(`${JSON.stringify({
    jsonrpc: "2.0",
    id: 3,
    method: "tools/call",
    params: { name: "obsidian_commit_meta", arguments: { repository: repositoryRoot } },
  })}\n`);
  const metadata = JSON.parse(await explicitOutput.nextLine());
  assert.equal(metadata.id, 3);
  assert.equal(metadata.result?.isError, false);
  if (repositoryRoot !== packageRoot) {
    assert.equal(metadata.result?.structuredContent?.repository, "nhangen/claude-obsidian-plugin");
  } else {
    assert.equal(typeof metadata.result?.structuredContent?.repository, "string");
  }
  explicitChild.stdin.write(`${JSON.stringify({
    jsonrpc: "2.0",
    id: 4,
    method: "tools/call",
    params: { name: "obsidian_daily_append", arguments: { content: "Packaged stdio write", date: "2026-09-24", idempotency_key: "packaged-stdio-1" } },
  })}\n`);
  const stdioWrite = JSON.parse(await explicitOutput.nextLine());
  assert.equal(stdioWrite.result?.isError, false);
  assert.equal(stdioWrite.result?.structuredContent?.path, "Journal/Days/2026-09-24.md");
  assert.match(await readFile(join(vault, "Journal", "Days", "2026-09-24.md"), "utf8"), /Packaged stdio write/);
  await close(explicitChild);
  assertMcpOutput(explicitOutput);

  const httpChild = spawn(httpLauncher, [], {
    cwd: externalCwd,
    env: {
      ...baseEnvironment,
      OBSIDIAN_LOCAL_MD: config,
      MCP_HTTP_BIND: "127.0.0.1",
      MCP_HTTP_PORT: "0",
      MCP_HTTP_JWT_SECRET: httpSecret,
      MCP_HTTP_JWT_ISSUER: httpIssuer,
      MCP_HTTP_JWT_AUDIENCE: httpAudience,
      MCP_HTTP_ALLOWED_HOSTS: "127.0.0.1,localhost",
      MCP_HTTP_ALLOWED_ORIGINS: "https://allowed.example",
    },
    stdio: ["ignore", "pipe", "pipe"],
  });
  children.add(httpChild);
  const httpUrl = await httpReady(httpChild);
  const headers = {
    Accept: "application/json, text/event-stream",
    Authorization: `Bearer ${httpToken()}`,
    "Content-Type": "application/json",
    Host: "127.0.0.1",
    Origin: "https://allowed.example",
  };
  const initialized = await fetch(`${httpUrl}/mcp`, {
    method: "POST",
    headers,
    body: JSON.stringify({
      jsonrpc: "2.0", id: 10, method: "initialize",
      params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "package-boundary-test", version: "1" } },
    }),
  });
  const sessionId = initialized.headers.get("mcp-session-id");
  assert.equal(initialized.status, 200);
  const httpWrite = await fetch(`${httpUrl}/mcp`, {
    method: "POST",
    headers: { ...headers, "MCP-Protocol-Version": "2025-11-25", "Mcp-Session-Id": sessionId },
    body: JSON.stringify({
      jsonrpc: "2.0", id: 11, method: "tools/call",
      params: { name: "obsidian_daily_append", arguments: { content: "Packaged HTTP write", date: "2026-09-25", idempotency_key: "packaged-http-1" } },
    }),
  });
  assert.equal(httpWrite.status, 200);
  assert.equal((await httpWrite.json()).result?.structuredContent?.path, "Journal/Days/2026-09-25.md");
  assert.match(await readFile(join(vault, "Journal", "Days", "2026-09-25.md"), "utf8"), /Packaged HTTP write/);
  await closeHttp(httpChild);
});

test("packed stdio and HTTP entrypoints serialize contended keeper writes", async (t) => {
  const fixture = await mkdtemp(join(tmpdir(), "mcp-package-contention-"));
  const children = new Set();
  t.after(() => stopAndRemove(children, fixture));
  const installRoot = join(fixture, "install");
  const externalCwd = join(fixture, "external");
  const vault = join(fixture, "vault");
  const config = join(fixture, "obsidian.local.md");
  await mkdir(installRoot);
  await mkdir(externalCwd);
  await mkdir(join(vault, ".obsidian"), { recursive: true });
  await mkdir(join(vault, "Journal", "Days"), { recursive: true });
  await mkdir(join(vault, "Inbox"), { recursive: true });
  await writeFile(config, `---\nvault_path: ${vault}\ndaily_path: Journal/Days/\nfrontmatter_required: tags type\nkeeper_host_priority: package-boundary-test\nkeeper_interval_secs: 900\n---\n`);

  await run("npm", ["pack", "--silent", "--ignore-scripts", "--pack-destination", fixture], { cwd: packageRoot });
  const tarball = join(fixture, (await readdir(fixture)).find((name) => name.endsWith(".tgz")));
  await run("npm", ["install", "--ignore-scripts", "--no-audit", "--no-fund", "--prefix", installRoot, tarball], { cwd: externalCwd });

  const installedPackage = join(installRoot, "node_modules", "@nhangen", "obsidian-mcp");
  const launcher = join(installRoot, "node_modules", ".bin", "claude-obsidian-mcp");
  const httpLauncher = join(installRoot, "node_modules", ".bin", "claude-obsidian-mcp-http");
  const installedKeeper = join(installedPackage, "dist", "helpers", "keeper");
  assert.ok(((await stat(installedKeeper)).mode & 0o111) !== 0);

  const environment = { ...process.env, OBSIDIAN_LOCAL_MD: config, MCP_STDIO_PROFILE: "write" };
  delete environment.MCP_REPOSITORY_ROOTS;

  async function startStdio(overrides = {}) {
    const child = spawn(launcher, [], {
      cwd: externalCwd,
      env: { ...environment, ...overrides },
      stdio: ["pipe", "pipe", "pipe"],
    });
    children.add(child);
    const output = collectOutput(child);
    await initialize(child, output);
    return { child, output };
  }

  async function startHttp(id, overrides = {}) {
    const child = spawn(httpLauncher, [], {
      cwd: externalCwd,
      env: {
        ...environment,
        ...overrides,
        MCP_HTTP_BIND: "127.0.0.1",
        MCP_HTTP_PORT: "0",
        MCP_HTTP_JWT_SECRET: httpSecret,
        MCP_HTTP_JWT_ISSUER: httpIssuer,
        MCP_HTTP_JWT_AUDIENCE: httpAudience,
        MCP_HTTP_ALLOWED_HOSTS: "127.0.0.1,localhost",
        MCP_HTTP_ALLOWED_ORIGINS: "https://allowed.example",
      },
      stdio: ["ignore", "pipe", "pipe"],
    });
    children.add(child);
    const url = await httpReady(child);
    const headers = {
      Accept: "application/json, text/event-stream",
      Authorization: `Bearer ${httpToken()}`,
      "Content-Type": "application/json",
      Host: "127.0.0.1",
      Origin: "https://allowed.example",
    };
    const initialized = await fetch(`${url}/mcp`, {
      method: "POST",
      headers,
      body: JSON.stringify({
        jsonrpc: "2.0",
        id,
        method: "initialize",
        params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "package-contention-test", version: "1" } },
      }),
    });
    assert.equal(initialized.status, 200);
    const sessionId = initialized.headers.get("mcp-session-id");
    assert.ok(sessionId);
    return {
      child,
      url,
      headers: { ...headers, "MCP-Protocol-Version": "2025-11-25", "Mcp-Session-Id": sessionId },
    };
  }

  async function httpCall(server, id, name, args) {
    const response = await fetch(`${server.url}/mcp`, {
      method: "POST",
      headers: server.headers,
      body: JSON.stringify({ jsonrpc: "2.0", id, method: "tools/call", params: { name, arguments: args } }),
    });
    assert.equal(response.status, 200);
    return response.json();
  }

  async function stdioCalls(server, calls) {
    for (const { id, name, args } of calls) {
      server.child.stdin.write(`${JSON.stringify({
        jsonrpc: "2.0",
        id,
        method: "tools/call",
        params: { name, arguments: args },
      })}\n`);
    }
    const responses = await Promise.all(calls.map(async () => JSON.parse(await server.output.nextLine())));
    assert.deepEqual(
      new Set(responses.map((response) => response.id)),
      new Set(calls.map((call) => call.id)),
    );
    return responses;
  }

  async function stdioCall(server, id, name, args) {
    return (await stdioCalls(server, [{ id, name, args }]))[0];
  }

  function writeOutcome(response) {
    return response.result?.structuredContent
      ?? JSON.parse(response.result.content[0].text);
  }

  await t.test("eight concurrent appends in one stdio daemon commit once", async () => {
    const server = await startStdio();
    const section = "## a1b2c3d4 — packaged single-daemon contention";
    const args = {
      content: "single daemon body",
      section,
      date: "2026-09-27",
      skip_if_hash: "a1b2c3d4",
      idempotency_key: "single-daemon-append",
    };

    const responses = await stdioCalls(server, Array.from({ length: 8 }, (_, index) => ({
      id: 100 + index,
      name: "obsidian_daily_append",
      args: {
        ...args,
        request_id: `single-daemon-${index}`,
      },
    })));
    const statuses = responses.map(writeOutcome).map((outcome) => outcome.status);
    assert.equal(statuses.filter((status) => status === "committed").length, 1);
    assert.equal(statuses.filter((status) => status === "skipped").length, 7);
    assert.equal(statuses.length, 8);

    const note = await readFile(join(vault, "Journal", "Days", "2026-09-27.md"), "utf8");
    assert.equal(note.split(section).length - 1, 1);
    await close(server.child);
    assertMcpOutput(server.output);
  });

  await t.test("two stdio daemons commit one shared append", async () => {
    const servers = await Promise.all([startStdio(), startStdio()]);
    const section = "## b2c3d4e5 — packaged two-daemon contention";
    const args = {
      content: "two daemon body",
      section,
      date: "2026-09-28",
      skip_if_hash: "b2c3d4e5",
      idempotency_key: "two-daemon-append",
    };

    const responses = await Promise.all(servers.map((server, index) =>
      stdioCall(server, 200 + index, "obsidian_daily_append", {
        ...args,
        request_id: `two-daemon-${index}`,
      })));
    const statuses = responses.map(writeOutcome).map((outcome) => outcome.status).sort();
    assert.deepEqual(statuses, ["committed", "skipped"]);

    const note = await readFile(join(vault, "Journal", "Days", "2026-09-28.md"), "utf8");
    assert.equal(note.split(section).length - 1, 1);
    for (const server of servers) {
      await close(server.child);
      assertMcpOutput(server.output);
    }
  });

  await t.test("packaged stdio rejects legacy/full hash relations without writing", async () => {
    const server = await startStdio();
    const shortHash = "9876543210ab";
    const fullHash = "9876543210abcdef9876543210abcdef98765432";
    const target = "Journal/Days/2026-09-30.md";
    const first = await stdioCall(server, 250, "obsidian_daily_append", {
      content: "legacy packaged capture",
      section: `## ${shortHash} — legacy packaged capture`,
      date: "2026-09-30",
      skip_if_hash: shortHash,
    });
    assert.equal(writeOutcome(first).status, "committed");
    const before = await readFile(join(vault, target), "utf8");
    const idempotencyDirectory = join(vault, ".obsidian", "keeper-idempotency");
    const recordsBefore = await readdir(idempotencyDirectory).catch(() => []);

    const second = await stdioCall(server, 251, "obsidian_daily_append", {
      content: "portable packaged capture",
      section: `## ${fullHash} — portable packaged capture`,
      date: "2026-09-30",
      skip_if_hash: fullHash,
      idempotency_key: "packaged-prefix-conflict",
      request_id: "packaged-prefix-conflict-request",
    });
    const outcome = writeOutcome(second);
    assert.equal(second.result.isError, true);
    assert.equal(outcome.status, "conflict");
    assert.equal(outcome.error_code, "CONFLICT");
    assert.equal(outcome.path, target);
    assert.deepEqual(outcome.affected_paths, [target]);
    assert.ok(outcome.warnings.includes("verify the existing heading against the full commit before retrying"));
    assert.equal(await readFile(join(vault, target), "utf8"), before);
    assert.deepEqual(await readdir(idempotencyDirectory).catch(() => []), recordsBefore);
    await close(server.child);
    assertMcpOutput(server.output);
  });

  await t.test("stdio and HTTP expose one insert commit and one conflict", async () => {
    const stdio = await startStdio();
    const httpChild = spawn(httpLauncher, [], {
      cwd: externalCwd,
      env: {
        ...environment,
        MCP_HTTP_BIND: "127.0.0.1",
        MCP_HTTP_PORT: "0",
        MCP_HTTP_JWT_SECRET: httpSecret,
        MCP_HTTP_JWT_ISSUER: httpIssuer,
        MCP_HTTP_JWT_AUDIENCE: httpAudience,
        MCP_HTTP_ALLOWED_HOSTS: "127.0.0.1,localhost",
        MCP_HTTP_ALLOWED_ORIGINS: "https://allowed.example",
      },
      stdio: ["ignore", "pipe", "pipe"],
    });
    children.add(httpChild);
    const httpUrl = await httpReady(httpChild);
    const headers = {
      Accept: "application/json, text/event-stream",
      Authorization: `Bearer ${httpToken()}`,
      "Content-Type": "application/json",
      Host: "127.0.0.1",
      Origin: "https://allowed.example",
    };
    const initialized = await fetch(`${httpUrl}/mcp`, {
      method: "POST",
      headers,
      body: JSON.stringify({
        jsonrpc: "2.0",
        id: 300,
        method: "initialize",
        params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "package-contention-test", version: "1" } },
      }),
    });
    assert.equal(initialized.status, 200);
    const sessionId = initialized.headers.get("mcp-session-id");
    assert.ok(sessionId);
    const sessionHeaders = { ...headers, "MCP-Protocol-Version": "2025-11-25", "Mcp-Session-Id": sessionId };

    const shared = {
      title: "Contended Note",
      folder_hint: "Inbox",
      resolved: true,
      idempotency_key: "stdio-http-insert",
    };
    const [stdioResponse, httpResponse] = await Promise.all([
      stdioCall(stdio, 301, "obsidian_keeper_save", {
        ...shared,
        body: "body from stdio",
        request_id: "stdio-insert",
      }),
      fetch(`${httpUrl}/mcp`, {
        method: "POST",
        headers: sessionHeaders,
        body: JSON.stringify({
          jsonrpc: "2.0",
          id: 302,
          method: "tools/call",
          params: {
            name: "obsidian_keeper_save",
            arguments: { ...shared, body: "body from HTTP", resolved: true, folder_hint: "Inbox", request_id: "http-insert" },
          },
        }),
      }).then(async (response) => {
        assert.equal(response.status, 200);
        return response.json();
      }),
    ]);

    const outcomes = [writeOutcome(stdioResponse), writeOutcome(httpResponse)];
    assert.deepEqual(outcomes.map((outcome) => outcome.status).sort(), ["committed", "conflict"]);
    const conflict = outcomes.find((outcome) => outcome.status === "conflict");
    assert.equal(conflict.error_code, "IDEMPOTENCY_CONFLICT");
    assert.equal(conflict.retryable, false);

    const notes = (await readdir(join(vault, "Inbox"))).filter((name) => name.endsWith(".md") && name !== "INDEX.md");
    assert.deepEqual(notes, ["Contended Note.md"]);
    const index = await readFile(join(vault, "Inbox", "INDEX.md"), "utf8");
    assert.equal([...index.matchAll(/\[\[(?:Inbox\/)?Contended Note(?:[|#][^\]]*)?\]\]/g)].length, 1);

    await close(stdio.child);
    assertMcpOutput(stdio.output);
    await closeHttp(httpChild);
  });

  await t.test("stdio and packaged keeper writes wait for the watcher lock and commit once", async (subtest) => {
    const watcherScript = join(repositoryRoot, "scripts", "vaultkeeper-tick.sh");
    if (!existsSync(watcherScript)) {
      subtest.skip("vaultkeeper-tick.sh not available in standalone package");
      return;
    }
    const server = await startStdio();
    const pause = join(fixture, "watcher-pause");
    const bodyFile = join(fixture, "hook-body.md");
    const target = "Journal/Days/2026-09-29.md";
    const section = "## c3d4e5f6 — watcher hook contention";
    await mkdir(pause);
    await writeFile(bodyFile, "watcher and hook body");
    const watcher = run("bash", [join(repositoryRoot, "scripts", "vaultkeeper-tick.sh")], {
      cwd: externalCwd,
      env: {
        ...process.env,
        OBSIDIAN_LOCAL_MD: config,
        VAULTKEEPER_HOST: "package-boundary-test",
        XDG_CACHE_HOME: join(fixture, "watcher-cache"),
        KEEPER_TEST_PAUSE_POINT: "after_lock_owner",
        KEEPER_TEST_PAUSE_DIR: pause,
      },
    });
    await waitForPath(join(pause, "ready"));

    const args = {
      content: "watcher and hook body",
      section,
      date: "2026-09-29",
      skip_if_hash: "c3d4e5f6",
      idempotency_key: "watcher-hook-contention",
      request_id: "mcp-watcher-contention",
    };
    const mcpWrite = stdioCall(server, 400, "obsidian_daily_append", args);
    const hookWrite = run("bash", [
      installedKeeper,
      "append",
      "--vault", vault,
      "--target", target,
      "--section", section,
      "--body-file", bodyFile,
      "--skip-if-hash", "c3d4e5f6",
      "--request-id", "hook-watcher-contention",
      "--idempotency-key", "watcher-hook-contention",
      "--format", "json",
    ], { cwd: externalCwd, env: process.env });

    await new Promise((resolveWait) => setTimeout(resolveWait, 100));
    await assert.rejects(stat(join(vault, target)));
    await writeFile(join(pause, "continue"), "continue\n");
    const [mcpResponse, hookResult] = await Promise.all([mcpWrite, hookWrite]);
    await watcher;

    const statuses = [writeOutcome(mcpResponse).status, JSON.parse(hookResult.stdout).status].sort();
    assert.deepEqual(statuses, ["committed", "skipped"]);
    const note = await readFile(join(vault, target), "utf8");
    assert.equal(note.split(section).length - 1, 1);
    await close(server.child);
    assertMcpOutput(server.output);
  });

  await t.test("Streamable HTTP rejects symlinked parent and target paths without escaping the vault", async () => {
    const outside = join(fixture, "outside");
    await mkdir(outside);
    await symlink(outside, join(vault, "Escape"));
    await mkdir(join(vault, "Safe"));
    await symlink(join(outside, "final.md"), join(vault, "Safe", "final.md"));
    const server = await startHttp(500);

    const parentResponse = await httpCall(server, 501, "obsidian_keeper_save", {
      title: "parent",
      body: "must remain contained",
      resolved: true,
      folder_hint: "Escape",
      idempotency_key: "symlink-parent",
      request_id: "symlink-parent-request",
    });
    const targetResponse = await httpCall(server, 502, "obsidian_keeper_save", {
      title: "final",
      body: "must remain contained",
      resolved: true,
      folder_hint: "Safe",
      idempotency_key: "symlink-target",
      request_id: "symlink-target-request",
    });

    for (const response of [parentResponse, targetResponse]) {
      assert.equal(response.result?.isError, true);
      const outcome = writeOutcome(response);
      assert.equal(outcome.status, "failed");
      assert.equal(outcome.error_code, "PATH_INVALID");
      assert.equal(outcome.retryable, false);
    }
    assert.deepEqual(await readdir(outside), []);
    await closeHttp(server.child);
  });

  await t.test("cross-transport packaged recovery preserves keyed retry semantics", async () => {
    const title = "Packaged Crash Recovery";
    const args = {
      title,
      body: "written before packaged keeper death",
      folder_hint: "Inbox",
      resolved: true,
      idempotency_key: "packaged-crash-recovery",
      request_id: "packaged-crash-request",
    };
    const httpCrashServer = await startHttp(700, { KEEPER_FAULT_INJECT: "after_note", KEEPER_FAULT_MODE: "crash" });
    const crashed = await httpCall(httpCrashServer, 701, "obsidian_keeper_save", args);
    const crashedOutcome = writeOutcome(crashed);
    assert.equal(crashed.result?.isError, true);
    assert.equal(crashedOutcome.status, "partial");
    assert.equal(crashedOutcome.retryable, true);
    assert.equal(crashedOutcome.recovery.required, true);
    assert.match(await readFile(join(vault, "Inbox", `${title}.md`), "utf8"), /written before packaged keeper death/);

    await closeHttp(httpCrashServer.child);
    const recoveryServer = await startStdio();
    const recovered = await stdioCall(recoveryServer, 601, "obsidian_keeper_save", {
      ...args,
      request_id: "packaged-crash-retry",
    });
    assert.equal(recovered.result?.isError, false);
    assert.equal(recovered.result?.structuredContent?.status, "committed");
    assert.match(await readFile(join(vault, "Inbox", "INDEX.md"), "utf8"), /Packaged Crash Recovery/);
    await close(recoveryServer.child);
    assertMcpOutput(recoveryServer.output);
  });
});

test("source entrypoint uses canonical helpers before a build exists", async (t) => {
  const pluginManifest = join(repositoryRoot, ".claude-plugin", "plugin.json");
  if (!existsSync(pluginManifest)) {
    t.skip("Monorepo source entrypoint test not applicable in standalone package");
    return;
  }
  const fixture = await mkdtemp(join(tmpdir(), "mcp-source-entrypoint-"));
  const children = new Set();
  t.after(() => stopAndRemove(children, fixture));
  const sourceRoot = join(fixture, "checkout");
  const sourcePackage = join(sourceRoot, "packages", "mcp-server");
  const sourceDirectory = join(sourcePackage, "src");
  const packagedScriptLibrary = join(sourcePackage, "dist", "helpers", "lib");
  const scriptLibrary = join(sourceRoot, "scripts", "lib");
  const sourceKeeper = join(sourceRoot, "scripts", "keeper");
  const pluginDirectory = join(sourceRoot, ".claude-plugin");
  const vault = join(fixture, "vault");
  const config = join(fixture, "obsidian.local.md");
  await mkdir(sourceDirectory, { recursive: true });
  await mkdir(packagedScriptLibrary, { recursive: true });
  await mkdir(scriptLibrary, { recursive: true });
  await mkdir(pluginDirectory);
  await mkdir(vault);
  await copyFile(join(packageRoot, "src", "stdio.mjs"), join(sourceDirectory, "stdio.mjs"));
  await copyFile(join(packageRoot, "src", "version.mjs"), join(sourceDirectory, "version.mjs"));
  await copyFile(join(packageRoot, "src", "settings.mjs"), join(sourceDirectory, "settings.mjs"));
  await copyFile(join(packageRoot, "package.json"), join(sourcePackage, "package.json"));
  await copyFile(join(repositoryRoot, "scripts", "lib", "resolve-config.sh"), join(scriptLibrary, "resolve-config.sh"));
  await copyFile(join(repositoryRoot, "scripts", "lib", "commit-capture-parse.sh"), join(scriptLibrary, "commit-capture-parse.sh"));
  await copyFile(join(repositoryRoot, "scripts", "lib", "note-hash.sh"), join(scriptLibrary, "note-hash.sh"));
  await copyFile(join(repositoryRoot, "scripts", "lib", "vault-index.sh"), join(scriptLibrary, "vault-index.sh"));
  await copyFile(join(repositoryRoot, "scripts", "keeper"), sourceKeeper);
  await chmod(sourceKeeper, 0o755);
  await copyFile(join(repositoryRoot, "scripts", "commit-meta.sh"), join(sourceRoot, "scripts", "commit-meta.sh"));
  await copyFile(join(repositoryRoot, ".claude-plugin", "plugin.json"), join(pluginDirectory, "plugin.json"));
  await writeFile(join(packagedScriptLibrary, "resolve-config.sh"), "#!/usr/bin/env bash\nexit 91\n");
  await writeFile(join(sourcePackage, "dist", "helpers", "commit-meta.sh"), "#!/usr/bin/env bash\nexit 92\n");
  await symlink(join(packageRoot, "node_modules"), join(sourcePackage, "node_modules"), "dir");
  await writeFile(config, `---\nvault_path: ${vault}\n---\n`);
  await run("git", ["init", "--quiet"], { cwd: sourceRoot });
  await run("git", ["add", "."], { cwd: sourceRoot });
  await run("git", ["-c", "core.hooksPath=/dev/null", "commit", "--quiet", "-m", "source fixture"], {
    cwd: sourceRoot,
    env: {
      ...process.env,
      GIT_AUTHOR_NAME: "Package Boundary Test",
      GIT_AUTHOR_EMAIL: "package-boundary@example.invalid",
      GIT_COMMITTER_NAME: "Package Boundary Test",
      GIT_COMMITTER_EMAIL: "package-boundary@example.invalid",
    },
  });

  const environment = { ...process.env };
  delete environment.MCP_REPOSITORY_ROOTS;

  const child = spawn(process.execPath, [join(sourceDirectory, "stdio.mjs")], {
    cwd: fixture,
    env: { ...environment, OBSIDIAN_LOCAL_MD: config, MCP_STDIO_PROFILE: "write" },
    stdio: ["pipe", "pipe", "pipe"],
  });
  const output = collectOutput(child);
  children.add(child);

  await initialize(child, output);
  child.stdin.write(`${JSON.stringify({
    jsonrpc: "2.0",
    id: 2,
    method: "tools/call",
    params: { name: "obsidian_commit_meta", arguments: { repository: sourceRoot } },
  })}\n`);
  const metadata = JSON.parse(await output.nextLine());
  assert.equal(metadata.id, 2);
  assert.equal(metadata.result?.isError, false);
  assert.equal(metadata.result?.structuredContent?.repository, "local/checkout");
  assert.equal(metadata.result?.structuredContent?.subject, "source fixture");
  child.stdin.write(`${JSON.stringify({
    jsonrpc: "2.0",
    id: 3,
    method: "tools/call",
    params: {
      name: "obsidian_keeper_save",
      arguments: { title: "Source Keeper", body: "source keeper write", resolved: true, folder_hint: "Inbox", idempotency_key: "source-keeper-1" },
    },
  })}\n`);
  const write = JSON.parse(await output.nextLine());
  assert.equal(write.id, 3);
  assert.equal(write.result?.isError, false);
  assert.match(await readFile(join(vault, "Inbox", "Source Keeper.md"), "utf8"), /source keeper write/);
  await close(child);
  assertMcpOutput(output);
});

async function createStandaloneMarker(dependencyTarget) {
  assert.ok((await lstat(dependencyTarget)).isDirectory(), "first dependency copy must be a real directory before writing the marker");
  const marker = join(dependencyTarget, ".standalone-source");
  await writeFile(marker, "keep", { flag: "wx" });
  return marker;
}

test("standalone marker creation refuses an existing symlink without changing its target", async (t) => {
  const fixture = await mkdtemp(join(tmpdir(), "mcp-standalone-marker-"));
  t.after(() => rm(fixture, { recursive: true, force: true }));
  const dependencies = join(fixture, "dependencies");
  const sentinel = join(fixture, "sentinel");
  await mkdir(dependencies);
  await writeFile(sentinel, "original");
  await symlink(sentinel, join(dependencies, ".standalone-source"));

  await assert.rejects(createStandaloneMarker(dependencies), { code: "EEXIST" });
  assert.equal(await readFile(sentinel, "utf8"), "original");
});

test("extracted package builds, tests, and runs without sibling plugin or repo", { timeout: 600_000 }, async (t) => {
  if (process.env.OBSIDIAN_MCP_STANDALONE_FIXTURE) {
    t.skip("Skipping recursive standalone package extraction test inside standalone fixture");
    return;
  }

  // npm test and release.mjs each run a nested suite. This test's own timeout
  // would fail it but leave that suite running, so stop them just before it.
  const nestedDeadline = Date.now() + 570_000;
  const fixture = await mkdtemp(join(tmpdir(), "mcp-standalone-extracted-"));
  const children = new Set();
  t.after(() => stopAndRemove(children, fixture));
  const extractedRoot = join(fixture, "obsidian-mcp");
  const vault = join(fixture, "vault");
  const config = join(fixture, "obsidian.local.md");

  await mkdir(extractedRoot, { recursive: true });
  await mkdir(vault);

  await cp(join(packageRoot, "src"), join(extractedRoot, "src"), { recursive: true });
  await cp(join(packageRoot, "helpers"), join(extractedRoot, "helpers"), { recursive: true });
  await cp(join(packageRoot, "scripts"), join(extractedRoot, "scripts"), { recursive: true });
  await cp(join(packageRoot, "test"), join(extractedRoot, "test"), { recursive: true });
  await cp(join(packageRoot, "examples"), join(extractedRoot, "examples"), { recursive: true });
  await cp(join(packageRoot, ".github"), join(extractedRoot, ".github"), { recursive: true });

  const rootFiles = [
    "package.json",
    "package-lock.json",
    "tsconfig.json",
    "contract.json",
    "monitor.mjs",
    "README.md",
    "LICENSE",
    ".gitignore",
  ];
  for (const file of rootFiles) {
    const srcPath = join(packageRoot, file);
    if (existsSync(srcPath)) {
      await copyFile(srcPath, join(extractedRoot, file));
    }
  }

  for (const rel of ["keeper", "commit-meta.sh"]) {
    const p = join(extractedRoot, "helpers", rel);
    if (existsSync(p)) await chmod(p, 0o755);
  }

  await run("git", ["init", "--quiet", "--initial-branch=master"], { cwd: extractedRoot });
  await run("git", ["config", "user.name", "Standalone Test"], { cwd: extractedRoot });
  await run("git", ["config", "user.email", "standalone@example.invalid"], { cwd: extractedRoot });
  await run("git", ["add", "."], { cwd: extractedRoot });
  await run("git", ["-c", "core.hooksPath=/dev/null", "commit", "--quiet", "-m", "initial standalone commit"], {
    cwd: extractedRoot,
    env: {
      ...process.env,
      GIT_AUTHOR_NAME: "Standalone Test",
      GIT_AUTHOR_EMAIL: "standalone@example.invalid",
      GIT_COMMITTER_NAME: "Standalone Test",
      GIT_COMMITTER_EMAIL: "standalone@example.invalid",
    },
  });

  const checkoutDependencyLink = join(fixture, "checkout-node_modules");
  const dependencyTarget = join(fixture, "dependencies");
  const dependencyLink = join(fixture, "source-node_modules");
  const extractedDependencies = join(extractedRoot, "node_modules");
  await symlink(join(packageRoot, "node_modules"), checkoutDependencyLink, "dir");
  await cp(await realpath(checkoutDependencyLink), dependencyTarget, {
    recursive: true,
    verbatimSymlinks: true,
  });
  const marker = await createStandaloneMarker(dependencyTarget);
  await symlink(dependencyTarget, dependencyLink, "dir");
  await cp(await realpath(dependencyLink), extractedDependencies, { recursive: true, verbatimSymlinks: true });
  assert.ok((await lstat(extractedDependencies)).isDirectory(), "extracted dependencies must be a real directory");

  const { stdout: headSha } = await run("git", ["rev-parse", "HEAD"], { cwd: extractedRoot });
  const revision = headSha.trim();

  await run(process.execPath, ["scripts/build.mjs"], { cwd: extractedRoot });
  await stat(join(extractedRoot, "dist", "stdio.mjs"));
  await stat(join(extractedRoot, "dist", "helpers", "keeper"));
  await stat(join(extractedRoot, "dist", "helpers", "lib", "note-hash.sh"));

  const standaloneEnv = { ...process.env, OBSIDIAN_MCP_STANDALONE_FIXTURE: "1" };
  delete standaloneEnv.NODE_TEST_CONTEXT;

  const { stdout: testOutput } = await run("npm", ["test"], {
    cwd: extractedRoot,
    env: { ...standaloneEnv, NODE_OPTIONS: "--test-reporter=tap" },
    limitMs: nestedDeadline - Date.now(),
  });
  assert.match(testOutput, /^# tests [1-9]\d*$/m, "standalone npm test must report a non-zero test count");

  await run(process.execPath, ["scripts/release.mjs", "--revision", revision], {
    cwd: extractedRoot,
    env: standaloneEnv,
    limitMs: nestedDeadline - Date.now(),
  });

  assert.equal(await readFile(marker, "utf8"), "keep");
  const releaseEntries = await readdir(join(extractedRoot, "release"));
  const { version } = JSON.parse(await readFile(join(packageRoot, "package.json"), "utf8"));
  assert.deepEqual(releaseEntries.sort(), [
    `nhangen-obsidian-mcp-${version}.release.json`,
    `nhangen-obsidian-mcp-${version}.tgz`,
  ]);

  await writeFile(config, `---\nvault_path: ${vault}\n---\n`);
  const child = spawn(process.execPath, [join(extractedRoot, "dist", "stdio.mjs")], {
    cwd: fixture,
    env: { ...process.env, OBSIDIAN_LOCAL_MD: config, MCP_STDIO_PROFILE: "write" },
    stdio: ["pipe", "pipe", "pipe"],
  });
  const output = collectOutput(child);
  children.add(child);

  await initialize(child, output);
  child.stdin.write(`${JSON.stringify({
    jsonrpc: "2.0",
    id: 2,
    method: "tools/call",
    params: {
      name: "obsidian_keeper_save",
      arguments: { title: "Standalone Extracted", body: "standalone write success", resolved: true, folder_hint: "Inbox", idempotency_key: "standalone-1" },
    },
  })}\n`);
  const writeRes = JSON.parse(await output.nextLine());
  assert.equal(writeRes.id, 2);
  assert.equal(writeRes.result?.isError, false);
  assert.match(await readFile(join(vault, "Inbox", "Standalone Extracted.md"), "utf8"), /standalone write success/);
  await close(child);
  assertMcpOutput(output);
});
