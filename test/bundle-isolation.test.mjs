import assert from "node:assert/strict";
import { execFileSync, spawn } from "node:child_process";
import { cp, mkdir, mkdtemp, readFile, rm, stat, utimes, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { test } from "node:test";
import { McpServer } from "@modelcontextprotocol/server";
import { createServer } from "../dist/stdio.mjs";

const packageRoot = resolve(dirname(new URL(import.meta.url).pathname), "..");

function collectLines(child) {
  let pending = "";
  let stderr = "";
  const lines = [];
  const waiters = [];

  child.stdout.setEncoding("utf8");
  child.stderr.setEncoding("utf8");
  child.stdout.on("data", (chunk) => {
    pending += chunk;
    let newline = pending.indexOf("\n");
    while (newline >= 0) {
      const line = pending.slice(0, newline).replace(/\r$/, "");
      pending = pending.slice(newline + 1);
      const waiter = waiters.shift();
      if (waiter) waiter.resolve(line);
      else lines.push(line);
      newline = pending.indexOf("\n");
    }
  });
  child.stderr.on("data", (chunk) => { stderr += chunk; });

  const rejectWaiters = (error) => {
    for (const waiter of waiters.splice(0)) waiter.reject(error);
  };
  child.once("error", rejectWaiters);
  const closed = new Promise((resolveClose) => {
    child.once("close", (code, signal) => {
      rejectWaiters(new Error(`child exited before responding (${code ?? signal}): ${stderr}`));
      resolveClose({ code, signal });
    });
  });

  return {
    closed,
    nextLine() {
      if (lines.length > 0) return Promise.resolve(lines.shift());
      return new Promise((resolveLine, reject) => waiters.push({ resolve: resolveLine, reject }));
    },
    get stderr() { return stderr; },
  };
}

test("dist/stdio.mjs stays unbundled and shares a single SDK instance with dist/http.mjs", async (t) => {
  const stdioSource = await readFile(join(packageRoot, "dist", "stdio.mjs"), "utf8");
  const httpSource = await readFile(join(packageRoot, "dist", "http.mjs"), "utf8");

  assert.match(stdioSource, /from\s+["']@modelcontextprotocol\/server["']/);
  assert.match(stdioSource, /from\s+["']zod["']/);
  assert.match(httpSource, /from\s+["']\.\/stdio\.mjs["']/);
  assert.match(httpSource, /from\s+["']@modelcontextprotocol\/server["']/);

  const fixture = await mkdtemp(join(tmpdir(), "mcp-sdk-instance-"));
  const vault = join(fixture, "vault");
  const config = join(fixture, "obsidian.local.md");
  t.after(async () => {
    await rm(fixture, { recursive: true, force: true });
  });
  await mkdir(vault, { recursive: true });
  await writeFile(config, `---\nvault_path: ${vault}\ndaily_path: Daily/\n---\n`);

  const previousConfig = process.env.OBSIDIAN_LOCAL_MD;
  process.env.OBSIDIAN_LOCAL_MD = config;
  try {
    const server = createServer();
    assert.equal(server instanceof McpServer, true);
  } finally {
    if (previousConfig === undefined) delete process.env.OBSIDIAN_LOCAL_MD;
    else process.env.OBSIDIAN_LOCAL_MD = previousConfig;
  }
});

test("dist/bundle/stdio.mjs is self-contained and serves initialize + tools/list without node_modules", async (t) => {
  const bundlePath = join(packageRoot, "dist", "bundle", "stdio.mjs");
  const bundleStats = await stat(bundlePath);
  assert.ok((bundleStats.mode & 0o111) !== 0, "dist/bundle/stdio.mjs must be executable");

  const bundleSource = await readFile(bundlePath, "utf8");
  assert.doesNotMatch(bundleSource, /^\s*(?:import|export)\b[^;]*?\bfrom\s*["'](?!node:)/m);
  assert.doesNotMatch(bundleSource, /^\s*import\s*["'](?!node:)/m);

  const fixture = await mkdtemp(join(tmpdir(), "mcp-bundle-standalone-"));
  const serverDir = join(fixture, "server");
  const vault = join(fixture, "vault");
  const config = join(fixture, "obsidian.local.md");
  t.after(async () => {
    await rm(fixture, { recursive: true, force: true });
  });

  await mkdir(serverDir, { recursive: true });
  await mkdir(vault, { recursive: true });
  await cp(bundlePath, join(serverDir, "stdio.mjs"));
  await cp(join(packageRoot, "dist", "helpers"), join(serverDir, "helpers"), { recursive: true });
  await writeFile(config, `---\nvault_path: ${vault}\ndaily_path: Daily/\n---\n`);

  const child = spawn(process.execPath, [join(serverDir, "stdio.mjs")], {
    cwd: fixture,
    env: { ...process.env, OBSIDIAN_LOCAL_MD: config, MCP_STDIO_PROFILE: "read" },
    stdio: ["pipe", "pipe", "pipe"],
  });
  const output = collectLines(child);
  t.after(async () => {
    if (child.exitCode === null) child.kill("SIGKILL");
    await output.closed.catch(() => {});
  });

  child.stdin.write(`${JSON.stringify({
    jsonrpc: "2.0",
    id: 1,
    method: "initialize",
    params: {
      protocolVersion: "2025-11-25",
      capabilities: {},
      clientInfo: { name: "bundle-isolation-test", version: "1" },
    },
  })}\n`);
  const initResponse = JSON.parse(await output.nextLine());
  assert.equal(initResponse.id, 1);
  assert.ok(initResponse.result?.serverInfo?.version);

  child.stdin.write(`${JSON.stringify({ jsonrpc: "2.0", method: "notifications/initialized" })}\n`);
  child.stdin.write(`${JSON.stringify({ jsonrpc: "2.0", id: 2, method: "tools/list", params: {} })}\n`);
  const listResponse = JSON.parse(await output.nextLine());
  assert.equal(listResponse.id, 2);
  const toolNames = listResponse.result?.tools?.map((tool) => tool.name) ?? [];
  assert.ok(toolNames.includes("obsidian_find_notes"), `expected obsidian_find_notes in ${JSON.stringify(toolNames)}`);
  assert.ok(toolNames.includes("obsidian_commit_meta"), `expected obsidian_commit_meta in ${JSON.stringify(toolNames)}`);

  child.stdin.end();
  const { code } = await output.closed;
  assert.equal(code, 0, output.stderr);
});

test("pack-obsidian-mcp-client.py packs dist/bundle/stdio.mjs and rejects missing or stale bundles", async (t) => {
  const fixture = await mkdtemp(join(tmpdir(), "mcp-pack-bundle-check-"));
  const packed = join(fixture, "packed-client");
  t.after(async () => {
    await rm(fixture, { recursive: true, force: true });
  });

  execFileSync("python3", [join(packageRoot, "scripts", "pack-obsidian-mcp-client.py"), "--output", packed], {
    cwd: packageRoot,
    encoding: "utf8",
  });

  const expectedBytes = await readFile(join(packageRoot, "dist", "bundle", "stdio.mjs"));
  const packedBytes = await readFile(join(packed, "server", "stdio.mjs"));
  assert.equal(Buffer.compare(packedBytes, expectedBytes), 0);

  const probeDir = join(fixture, "probe");
  const probeSrc = join(probeDir, "src");
  const probeBundle = join(probeDir, "dist", "bundle", "stdio.mjs");
  const probeUnbundled = join(probeDir, "dist", "stdio.mjs");
  await mkdir(probeSrc, { recursive: true });
  await mkdir(dirname(probeBundle), { recursive: true });
  await writeFile(join(probeSrc, "stdio.mjs"), "// source\n");
  await writeFile(probeUnbundled, "// unbundled\n");

  const packScript = join(packageRoot, "scripts", "pack-obsidian-mcp-client.py");
  const checkPython = `
import importlib.util
import pathlib
import sys

spec = importlib.util.spec_from_file_location("pack", sys.argv[1])
pack = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pack)
pack.bundled_server_bytes(
    pathlib.Path(sys.argv[2]),
    source_dir=pathlib.Path(sys.argv[3]),
    unbundled_path=pathlib.Path(sys.argv[4]),
)
`;

  assert.throws(() => {
    execFileSync("python3", ["-c", checkPython, packScript, probeBundle, probeSrc, probeUnbundled], {
      encoding: "utf8",
      stdio: ["ignore", "pipe", "pipe"],
    });
  }, /cannot inspect bundled server/);

  await cp(join(packageRoot, "dist", "bundle", "stdio.mjs"), probeBundle);
  const oldTime = new Date(Date.now() - 60_000);
  const newTime = new Date(Date.now());
  await utimes(probeBundle, oldTime, oldTime);
  await utimes(join(probeSrc, "stdio.mjs"), newTime, newTime);

  assert.throws(() => {
    execFileSync("python3", ["-c", checkPython, packScript, probeBundle, probeSrc, probeUnbundled], {
      encoding: "utf8",
      stdio: ["ignore", "pipe", "pipe"],
    });
  }, /stale relative to/);
});
