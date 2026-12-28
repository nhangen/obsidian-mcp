import assert from "node:assert/strict";
import { access, chmod, mkdtemp, readdir, readFile, rm, symlink, writeFile, mkdir, open } from "node:fs/promises";
import { existsSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { execFileSync, spawn } from "node:child_process";
import { once } from "node:events";
import { test } from "node:test";
import { createHmac } from "node:crypto";
import { writeOutput } from "../src/stdio.mjs";
import { closeWithin, stopChild } from "./helpers/child.mjs";

const packageRoot = resolve(dirname(new URL(import.meta.url).pathname), "..");
const stdioEntrypoint = join(packageRoot, "src", "stdio.mjs");
const httpEntrypoint = join(packageRoot, "src", "http.mjs");
let repositoryRoot = packageRoot;
try {
  repositoryRoot = execFileSync("git", ["rev-parse", "--show-toplevel"], { cwd: packageRoot, encoding: "utf8" }).trim();
} catch {
  // Outside a git checkout (e.g. unpacked tarball), fall back to packageRoot.
}
const secret = "0123456789abcdef0123456789abcdef";
const issuer = "https://issuer.example";
const audience = "claude-obsidian";

function base64url(value) {
  return Buffer.from(value).toString("base64url");
}

function jwtToken({ scope = "vault:read repo:read", exp = Math.floor(Date.now() / 1000) + 300, aud = audience, iss = issuer } = {}) {
  const header = base64url(JSON.stringify({ alg: "HS256", typ: "JWT" }));
  const payload = base64url(JSON.stringify({ aud, exp, iss, scope }));
  const signature = createHmac("sha256", secret).update(`${header}.${payload}`).digest("base64url");
  return `${header}.${payload}.${signature}`;
}

const writeTools = new Set(["obsidian_keeper_save", "obsidian_daily_append"]);

// Every write outcome the adapter returns must satisfy its own output schema,
// refinements included, so contract drift fails the test that produced it.
function assertWriteContract(message, response) {
  if (message.method !== "tools/call" || !writeTools.has(message.params?.name)) return;
  const outcome = response.result?.structuredContent;
  if (!outcome) return;
  const result = writeOutput.safeParse(outcome);
  assert.ok(result.success, `write outcome breaks its contract: ${JSON.stringify(result.error?.issues)} ${JSON.stringify(outcome)}`);
}

function startStdioServer(configPath, extraEnv = {}) {
  const child = spawn(process.execPath, [stdioEntrypoint], {
    cwd: tmpdir(),
    env: { ...process.env, OBSIDIAN_LOCAL_MD: configPath, MCP_REPOSITORY_ROOTS: repositoryRoot, MCP_STDIO_PROFILE: "write", ...extraEnv },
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
    async request(message, id, waitMs = 8000) {
      child.stdin.write(`${JSON.stringify(message)}\n`);
      for (;;) {
        if (childError) throw childError;
        const response = messages.find((candidate) => candidate.id === id);
        if (response) {
          assertWriteContract(message, response);
          return response;
        }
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

function startHttpServer(configPath, extraEnv = {}) {
  const child = spawn(process.execPath, [httpEntrypoint], {
    cwd: tmpdir(),
    env: {
      ...process.env,
      ...extraEnv,
      OBSIDIAN_LOCAL_MD: configPath,
      MCP_HTTP_BIND: "127.0.0.1",
      MCP_HTTP_PORT: "0",
      MCP_HTTP_JWT_SECRET: secret,
      MCP_HTTP_JWT_ISSUER: issuer,
      MCP_HTTP_JWT_AUDIENCE: audience,
      MCP_HTTP_ALLOWED_HOSTS: "127.0.0.1,localhost",
      MCP_HTTP_ALLOWED_ORIGINS: "https://allowed.example",
    },
    stdio: ["ignore", "pipe", "pipe"],
  });
  let stderr = "";
  let readyResolve;
  let readyReject;
  const ready = new Promise((resolveReady, rejectReady) => {
    readyResolve = resolveReady;
    readyReject = rejectReady;
  });

  child.stderr.setEncoding("utf8");
  child.stderr.on("data", (chunk) => {
    stderr += chunk;
    const match = stderr.match(/mcp-http-listening (http:\/\/127\.0\.0\.1:\d+)/);
    if (match) readyResolve(match[1]);
  });
  child.on("error", (error) => readyReject(error));
  child.on("close", (code) => {
    if (code !== 0) readyReject(new Error(`HTTP server exited with ${code}: ${stderr}`));
  });

  return { child, ready, stderr: () => stderr };
}

async function createFixtureVault(dailyPath = "Daily") {
  const root = await mkdtemp(join(tmpdir(), "mcp-write-test-"));
  const vaultPath = join(root, "vault");
  const configDir = join(root, "config");
  await mkdir(vaultPath, { recursive: true });
  await mkdir(join(vaultPath, dailyPath), { recursive: true });
  await mkdir(join(vaultPath, "Inbox"), { recursive: true });
  await mkdir(join(vaultPath, "Projects"), { recursive: true });
  await mkdir(configDir, { recursive: true });

  const configPath = join(configDir, "obsidian.local.md");
  const configContent = `---
vault_path: ${vaultPath}
daily_path: ${dailyPath}/
---

## Project Taxonomy
| Domain | Path | Keywords |
|---|---|---|
| Development | Projects/Development/ | dev, code |
`;
  await writeFile(configPath, configContent, "utf8");
  return { root, vaultPath, configPath };
}

function assertFailedWriteEnvelope(outcome, errorCode) {
  assert.equal(outcome.status, "failed");
  assert.equal(typeof outcome.request_id, "string");
  assert.equal(typeof outcome.idempotency_key, "string");
  assert.equal(typeof outcome.path, "string");
  assert.ok(Array.isArray(outcome.affected_paths));
  assert.ok(Array.isArray(outcome.warnings));
  assert.equal(typeof outcome.recovery?.required, "boolean");
  assert.equal(typeof outcome.recovery?.action, "string");
  assert.equal(outcome.error_code, errorCode);
  assert.equal(typeof outcome.retryable, "boolean");
}

async function waitForPath(path) {
  const deadline = Date.now() + 3000;
  while (Date.now() < deadline) {
    try {
      await access(path);
      return;
    } catch {
      // Poll until the child creates the path or the deadline expires.
    }
    await new Promise((resolveWait) => setTimeout(resolveWait, 20));
  }
  throw new Error(`timed out waiting for ${path}`);
}

async function holdKeeperLock(vaultPath, root, label) {
  const pauseDir = join(root, `pause-${label}`);
  await mkdir(pauseDir);
  const keeperPath = existsSync(join(packageRoot, "helpers", "keeper"))
    ? join(packageRoot, "helpers", "keeper")
    : join(repositoryRoot, "scripts", "keeper");
  const child = spawn("bash", [keeperPath, "append", "--vault", vaultPath, "--target", `Hold/${label}.md`], {
    env: { ...process.env, KEEPER_TEST_PAUSE_POINT: "after_lock_owner", KEEPER_TEST_PAUSE_DIR: pauseDir },
    stdio: ["pipe", "ignore", "pipe"],
  });
  child.stdin.end("lock holder\n");
  await waitForPath(join(pauseDir, "ready"));
  return {
    child,
    async release() {
      await writeFile(join(pauseDir, "continue"), "continue\n");
      await once(child, "close");
    },
  };
}

test("stdio server executes obsidian_keeper_save tool call", async (t) => {
  const { root, vaultPath, configPath } = await createFixtureVault();
  const server = startStdioServer(configPath);

  t.after(async () => {
    await stopChild(server.child);
    await rm(root, { recursive: true, force: true });
  });

  await server.request({
    jsonrpc: "2.0",
    id: 1,
    method: "initialize",
    params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "test", version: "1.0" } },
  }, 1);
  server.notification({ jsonrpc: "2.0", method: "notifications/initialized" });

  const saveResponse = await server.request({
    jsonrpc: "2.0",
    id: 2,
    method: "tools/call",
    params: {
      name: "obsidian_keeper_save",
      arguments: { title: "Test Note", body: "Sample body content", resolved: true, folder_hint: "Inbox", idempotency_key: "save-1", request_id: "request-save-1" },
    },
  }, 2);

  assert.equal(saveResponse.jsonrpc, "2.0");
  assert.equal(saveResponse.id, 2);
  assert.equal(saveResponse.result.isError, false);
  const data = JSON.parse(saveResponse.result.content[0].text);
  assert.equal(data.status, "committed");
  assert.equal(data.path, "Inbox/Test Note.md");
  assert.equal(data.request_id, "request-save-1");
  assert.equal(data.idempotency_key, "save-1");
  assert.deepEqual(data.affected_paths, ["Inbox/Test Note.md", "Inbox/INDEX.md"]);

  const replay = await server.request({
    jsonrpc: "2.0",
    id: 3,
    method: "tools/call",
    params: {
      name: "obsidian_keeper_save",
      arguments: { title: "Test Note", body: "Sample body content", resolved: true, folder_hint: "Inbox", idempotency_key: "save-1", request_id: "request-save-2" },
    },
  }, 3);
  assert.equal(replay.result.isError, false);
  assert.equal(replay.result.structuredContent.status, "skipped");
  assert.equal(replay.result.structuredContent.request_id, "request-save-2");

  const conflict = await server.request({
    jsonrpc: "2.0",
    id: 4,
    method: "tools/call",
    params: {
      name: "obsidian_keeper_save",
      arguments: { title: "Test Note", body: "Different content", resolved: true, folder_hint: "Inbox", idempotency_key: "save-1" },
    },
  }, 4);
  assert.equal(conflict.result.isError, true);
  const conflictData = JSON.parse(conflict.result.content[0].text);
  assert.equal(conflictData.status, "conflict");
  assert.equal(conflictData.code, "IDEMPOTENCY_CONFLICT");

  const localWithoutKey = await server.request({
    jsonrpc: "2.0",
    id: 5,
    method: "tools/call",
    params: { name: "obsidian_keeper_save", arguments: { title: "No Key", body: "Rejected", resolved: true, folder_hint: "Inbox" } },
  }, 5);
  assert.equal(localWithoutKey.result.isError, false);
  assert.equal(localWithoutKey.result.structuredContent.status, "committed");
  assert.equal(localWithoutKey.result.structuredContent.idempotency_key, "");
});

test("stdio server passes obsidian_keeper_save date and tags to the keeper", async (t) => {
  const { root, vaultPath, configPath } = await createFixtureVault();
  const server = startStdioServer(configPath, { XDG_CONFIG_HOME: join(root, "xdg"), XDG_STATE_HOME: join(root, "state") });

  t.after(async () => {
    if (!server.child.killed) server.child.stdin.end();
    await once(server.child, "close").catch(() => {});
    await rm(root, { recursive: true, force: true });
  });

  await server.request({
    jsonrpc: "2.0",
    id: 1,
    method: "initialize",
    params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "test", version: "1.0" } },
  }, 1);
  server.notification({ jsonrpc: "2.0", method: "notifications/initialized" });

  const saved = await server.request({
    jsonrpc: "2.0",
    id: 2,
    method: "tools/call",
    params: {
      name: "obsidian_keeper_save",
      arguments: {
        title: "Tagged Note", body: "Sample body content", resolved: true, folder_hint: "Inbox",
        date: "2026-03-15", tags: ["alpha", "beta two"], idempotency_key: "save-tags-1", request_id: "request-save-tags-1",
      },
    },
  }, 2);
  assert.equal(saved.result.isError, false);
  assert.equal(saved.result.structuredContent.status, "committed");
  const note = await readFile(join(vaultPath, "Inbox", "Tagged Note.md"), "utf8");
  assert.match(note, /^---\n(?:.*\n)*?tags: \[alpha, beta-two\]\n(?:.*\n)*?---/);
  assert.match(note, /^---\n(?:.*\n)*?date: 2026-03-15\n(?:.*\n)*?---/);

  const punctuated = await server.request({
    jsonrpc: "2.0",
    id: 4,
    method: "tools/call",
    params: {
      name: "obsidian_keeper_save",
      arguments: {
        title: "Punctuated Tags", body: "Sample body content", resolved: true, folder_hint: "Inbox",
        tags: ["my_tag", "a@b", "c^d"], idempotency_key: "save-tags-2", request_id: "request-save-tags-2",
      },
    },
  }, 4);
  assert.equal(punctuated.result.isError, false, JSON.stringify(punctuated.result.structuredContent));
  assert.match(await readFile(join(vaultPath, "Inbox", "Punctuated Tags.md"), "utf8"), /^---\n(?:.*\n)*?tags: \[my-tag, ab, cd\]\n(?:.*\n)*?---/);

  const invalidTags = [
    ["comma", "a,b"],
    ["open-bracket", "a["],
    ["close-bracket", "a]"],
    ["nul", "a\u0000b"],
    ["newline", "a\nb"],
    ["tab", "a\tb"],
    ["unit-separator", "a\u001fb"],
    ["delete", "a\u007fb"],
    ["blank", ""],
    ["only-punctuation", "!!!"],
    ["usable-then-unusable", ["ok", "!!!"]],
    ["too-many", Array(21).fill("a"), /^tags: Too big/],
    ["too-long", "a".repeat(101), /^tags: Too big/],
    // The length limit does not stop the pattern from running, so it must stay linear.
    ["oversized-then-comma", `${"a".repeat(200000)},`, /^tags: Too big/],
  ];
  const inbox = join(vaultPath, "Inbox");
  for (const [index, [label, tag, detail = /^tags: Invalid string/]] of invalidTags.entries()) {
    await t.test(`rejects tags: ${label}`, { timeout: 5000 }, async () => {
      const inboxBefore = (await readdir(inbox)).sort();
      const id = index + 10;
      const requestId = `request-bad-${label}`;
      const idempotencyKey = `save-bad-${label}`;
      const rejected = await server.request({
        jsonrpc: "2.0",
        id,
        method: "tools/call",
        params: {
          name: "obsidian_keeper_save",
          arguments: {
            title: `Bad ${label}`, body: "Rejected", resolved: true, folder_hint: "Inbox",
            tags: [].concat(tag), idempotency_key: idempotencyKey, request_id: requestId,
          },
        },
      }, id);
      assert.equal(rejected.result.isError, true);
      const outcome = rejected.result.structuredContent;
      assert.equal(outcome.request_id, requestId);
      assert.equal(outcome.idempotency_key, idempotencyKey);
      assert.equal(outcome.status, "failed");
      assert.equal(outcome.error_code, "INVALID_INPUT");
      assert.match(JSON.parse(rejected.result.content[0].text).detail, detail);
      assert.deepEqual((await readdir(inbox)).sort(), inboxBefore);
    });
  }

  const badDate = await server.request({
    jsonrpc: "2.0",
    id: 3,
    method: "tools/call",
    params: {
      name: "obsidian_keeper_save",
      arguments: { title: "Bad Date", body: "Rejected", resolved: true, folder_hint: "Inbox", date: "2026-02-30", idempotency_key: "save-bad-date", request_id: "request-bad-date" },
    },
  }, 3);
  assert.equal(badDate.result.isError, true);
  assert.equal(badDate.result.structuredContent.request_id, "request-bad-date");
  assert.equal(badDate.result.structuredContent.error_code, "INVALID_INPUT");
  assert.match(JSON.parse(badDate.result.content[0].text).detail, /^date: date must be a valid calendar date$/);
  await assert.rejects(access(join(inbox, "Bad Date.md")), { code: "ENOENT" });
});

test("stdio keeper save merges date and tags with frontmatter the note already has", async (t) => {
  const { root, vaultPath, configPath } = await createFixtureVault();
  const scratch = join(root, "tmp");
  await mkdir(scratch);
  const server = startStdioServer(configPath, { XDG_CONFIG_HOME: join(root, "xdg"), XDG_STATE_HOME: join(root, "state"), TMPDIR: scratch });
  t.after(async () => {
    await stopChild(server.child);
    await rm(root, { recursive: true, force: true });
  });
  await server.request({
    jsonrpc: "2.0", id: 1, method: "initialize",
    params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "test", version: "1.0" } },
  }, 1);
  server.notification({ jsonrpc: "2.0", method: "notifications/initialized" });

  const closed = "---\ntags: [mine]\nowner: me\n---\n\nBody\n---\ntail";
  const cases = [
    ["Plain", { body: "Body" }, "Body", []],
    ["Plain Empty Tags", { body: "Body", tags: [] }, "Body", []],
    ["Own Frontmatter Untouched", { body: closed }, closed, []],
    ["Date Only", { body: "Body", date: "2026-03-15" }, "---\ndate: 2026-03-15\n---\n\nBody", []],
    ["Tags Only", { body: "Body", tags: ["A b"] }, "---\ntags: [a-b]\n---\n\nBody", []],
    ["With Type", { body: "Body", type: "note", tags: ["a"] }, "---\ntype: \"note\"\ntags: [a]\n---\n\nBody", []],
    ["Own Tags Win", { body: closed, tags: ["other"], date: "2026-03-15" },
      "---\ntags: [mine]\nowner: me\ndate: 2026-03-15\n---\n\nBody\n---\ntail", [/^tags ignored: .* already sets tags$/]],
    ["Own Date Wins", { body: "---\ndate: 2020-01-01\n---\nBody", date: "2026-03-15" },
      "---\ndate: 2020-01-01\n---\nBody", [/^date ignored: .* already sets date$/]],
    ["Mixed Case Tags Win", { body: "---\nTags: [mine]\n---\nBody", tags: ["other"], date: "2026-03-15" },
      "---\nTags: [mine]\ndate: 2026-03-15\n---\nBody", [/^tags ignored: .* already sets tags$/]],
    ["Mixed Case Date Wins", { body: "---\nDATE: 2020-01-01\n---\nBody", date: "2026-03-15" },
      "---\nDATE: 2020-01-01\n---\nBody", [/^date ignored: .* already sets date$/]],
    ["Similar Keys", { body: "---\nmyTags: [mine]\nDATE_extra: 2020-01-01\n---\nBody", tags: ["other"], date: "2026-03-15" },
      "---\nmyTags: [mine]\nDATE_extra: 2020-01-01\ntags: [other]\ndate: 2026-03-15\n---\nBody", []],
    ["Unclosed", { body: "---\nowner: me\nBody", tags: ["a"] }, "---\nowner: me\nBody", [/unclosed frontmatter$/]],
    ["Not Bare Opener", { body: "---\r\nowner: me\r\n---\r\nBody", tags: ["a"] }, "---\r\nowner: me\r\n---\r\nBody", [/not a bare --- line$/]],
    ["Byte Order Mark", { body: "\uFEFF---\ntags: [mine]\n---\nBody", tags: ["a"] }, "\uFEFF---\ntags: [mine]\n---\nBody", [/not a bare --- line$/]],
    ["Nested Values", { body: "---\nowner: me\naliases:\n  - one\n- two\n# note\n\n---\nBody", tags: ["a"] },
      "---\nowner: me\naliases:\n  - one\n- two\n# note\n\ntags: [a]\n---\nBody", []],
    ["Dash Trim", { body: "Body", tags: ["_draft_"] }, "---\ntags: [draft]\n---\n\nBody", []],
    ...[
      ["Spaced Closer", "---\nowner: me\n--- \nIntro\n\n---\nAfter"],
      ["Return Closer", "---\nowner: me\n---\r\nIntro\n\n---\nAfter"],
      ["Dots Closer", "---\nowner: me\n...\nIntro\n\n---\nAfter"],
    ].map(([title, body]) => [title, { body, tags: ["a"], date: "2026-03-15" }, body, [/does not end with a bare --- line$/]]),
    ...[
      ["Quoted Key", "---\n\"tags\": [mine]\n---\nBody"],
      ["Spaced Key", "---\ntags : [mine]\n---\nBody"],
      ["Flow Mapping", "---\n{tags: [mine]}\n---\nBody"],
      ["Indented Block", "---\n  tags: [mine]\n---\nBody"],
      ["Rule Opener", "---\nIntro prose\n\n---\nBody"],
    ].map(([title, body]) => [title, { body, tags: ["a"] }, body, [/is not plain key: value lines; add them there$/]]),
    ...[
      ["Type Own Tags", { type: "note" }, "type: \"note\""],
      ["Links Own Tags", { links: ["[[A]]"] }, "links: \"[[A]]\""],
    ].map(([title, extra, header]) => [title, { ...extra, body: closed, tags: ["other"], date: "2026-03-15" },
      `---\n${header}\n---\n\n${closed}`, [/below the type and links block; add them there$/]]),
  ];
  for (const [index, [title, extra, expected, warnings]] of cases.entries()) {
    await t.test(title, async () => {
      const response = await server.request({
        jsonrpc: "2.0", id: index + 2, method: "tools/call",
        params: { name: "obsidian_keeper_save", arguments: { title, resolved: true, folder_hint: "Inbox", idempotency_key: `merge-${index}`, ...extra } },
      }, index + 2);
      const outcome = response.result.structuredContent;
      assert.equal(outcome.status, "committed", JSON.stringify(outcome));
      assert.equal(await readFile(join(vaultPath, "Inbox", `${title}.md`), "utf8"), expected);
      assert.equal(outcome.warnings.length, warnings.length, JSON.stringify(outcome.warnings));
      warnings.forEach((pattern, at) => assert.match(outcome.warnings[at], pattern));
    });
  }
  assert.deepEqual((await readdir(scratch)).filter((name) => name.startsWith("keeper-fm-")), []);
});

test("keeper insert preserves early mixed-case keys in large frontmatter", async (t) => {
  const { root, vaultPath } = await createFixtureVault();
  t.after(() => rm(root, { recursive: true, force: true }));
  const properties = Array.from({ length: 22_000 }, (_, i) => `property_${i}: x\n`).join("");
  const body = `---\nTags: [mine]\nDATE: 2001-01-01\n${properties}---\nBody`;
  const bodyFile = join(root, "body.md");
  await writeFile(bodyFile, body);
  const outcome = JSON.parse(execFileSync("bash", [
    join(packageRoot, "helpers", "keeper"), "insert", "--vault", vaultPath, "--body-file", bodyFile,
    "--target", "Inbox/Large.md", "--tags", "other", "--date", "2026-03-15", "--format", "json",
  ], { encoding: "utf8", stdio: ["ignore", "pipe", "pipe"] }));
  assert.equal(outcome.status, "committed");
  assert.deepEqual(outcome.warnings, [
    "tags ignored: the note body already sets tags",
    "date ignored: the note body already sets date",
  ]);
  assert.equal(await readFile(join(vaultPath, "Inbox/Large.md"), "utf8"), body);
});

test("keeper insert rejects bad --date and --tags values the server schema would stop first", async (t) => {
  const { root, vaultPath } = await createFixtureVault();
  t.after(() => rm(root, { recursive: true, force: true }));
  const bodyFile = join(root, "body.md");
  await writeFile(bodyFile, "Body");
  const keeper = (args) => {
    try {
      return JSON.parse(execFileSync("bash", [join(packageRoot, "helpers", "keeper"), "insert", "--vault", vaultPath, "--body-file", bodyFile, ...args], { encoding: "utf8", stdio: ["ignore", "pipe", "pipe"] }));
    } catch (error) {
      return JSON.parse(error.stdout);
    }
  };
  for (const [label, args] of [
    ["impossible date", ["--date", "2026-02-30"]],
    ["century leap day", ["--date", "1900-02-29"]],
    ["no usable tag", ["--tags", "!!!"]],
  ]) {
    const outcome = keeper(["--target", `Inbox/${label}.md`, ...args, "--format", "json"]);
    assert.equal(outcome.error_code, "INVALID_INPUT", label);
    await assert.rejects(access(join(vaultPath, "Inbox", `${label}.md`)), { code: "ENOENT" });
  }
  assert.equal(keeper(["--target", "Inbox/Leap.md", "--date", "2000-02-29", "--format", "json"]).status, "committed");
  // A byte that is not UTF-8 must not stop the frontmatter scan under a UTF-8 locale.
  const latin1 = join(root, "latin1.md");
  await writeFile(latin1, Buffer.from("---\ntitle: caf\xe9\n---\nBody", "latin1"));
  const env = { ...process.env, LANG: "en_US.UTF-8" };
  delete env.LC_ALL;
  const merged = JSON.parse(execFileSync("bash", [join(packageRoot, "helpers", "keeper"), "insert", "--vault", vaultPath, "--body-file", latin1,
    "--target", "Inbox/Latin1.md", "--tags", "a", "--format", "json"], { encoding: "utf8", env, stdio: ["ignore", "pipe", "pipe"] }));
  assert.deepEqual([merged.status, merged.warnings], ["committed", []]);
  assert.deepEqual(await readFile(join(vaultPath, "Inbox", "Latin1.md")), Buffer.from("---\ntitle: caf\xe9\ntags: [a]\n---\nBody", "latin1"));
  // The format scan must skip a --tags value, even one that reads as a flag.
  assert.equal(keeper(["--target", "Inbox/Flag Tag.md", "--tags", "--format", "--format", "json"]).status, "committed");
  assert.equal(await readFile(join(vaultPath, "Inbox", "Flag Tag.md"), "utf8"), "---\ntags: [format]\n---\n\nBody");
});

test("an untagged keyed save records the payload hash earlier keepers wrote", async (t) => {
  const { root, vaultPath, configPath } = await createFixtureVault();
  const server = startStdioServer(configPath, { XDG_CONFIG_HOME: join(root, "xdg"), XDG_STATE_HOME: join(root, "state") });
  t.after(async () => {
    await stopChild(server.child);
    await rm(root, { recursive: true, force: true });
  });
  await server.request({
    jsonrpc: "2.0", id: 1, method: "initialize",
    params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "test", version: "1.0" } },
  }, 1);
  server.notification({ jsonrpc: "2.0", method: "notifications/initialized" });
  const saved = await server.request({
    jsonrpc: "2.0", id: 2, method: "tools/call",
    params: { name: "obsidian_keeper_save", arguments: { title: "Legacy", body: "Body", resolved: true, folder_hint: "Inbox", idempotency_key: "legacy-0.2.5" } },
  }, 2);
  assert.equal(saved.result.structuredContent.status, "committed");
  const records = join(vaultPath, ".obsidian", "keeper-idempotency");
  const [record] = await readdir(records);
  // Written by the mcp-v0.2.5 keeper for this same save; a pending 0.2.5 save
  // only recovers if the current keeper computes the same value.
  assert.equal((await readFile(join(records, record), "utf8")).split("\n")[0], "e3bbc28b970df06a743ce4db0bd3b23ffb5f9a99443f984d3828e00bd62624ee");
});

test("stdio recovers a tagged insert and treats changed tags or date as another save", async (t) => {
  const { root, vaultPath, configPath } = await createFixtureVault();
  const crashServer = startStdioServer(configPath, { KEEPER_FAULT_INJECT: "after_note", KEEPER_FAULT_MODE: "crash" });
  const recoveryServer = startStdioServer(configPath);
  t.after(async () => {
    await Promise.all([crashServer, recoveryServer].map((server) => stopChild(server.child)));
    await rm(root, { recursive: true, force: true });
  });
  const base = { title: "Tagged Recovery", body: "Body", resolved: true, folder_hint: "Inbox", idempotency_key: "tagged-crash-1", tags: ["one"], date: "2026-03-15" };
  const save = (server, id, extra = {}) => server.request({
    jsonrpc: "2.0", id, method: "tools/call", params: { name: "obsidian_keeper_save", arguments: { ...base, ...extra } },
  }, id);
  for (const server of [crashServer, recoveryServer]) {
    await server.request({
      jsonrpc: "2.0", id: 1, method: "initialize",
      params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "test", version: "1.0" } },
    }, 1);
    server.notification({ jsonrpc: "2.0", method: "notifications/initialized" });
  }
  assert.equal(JSON.parse((await save(crashServer, 2)).result.content[0].text).status, "partial");
  assert.equal((await save(recoveryServer, 2)).result.structuredContent.status, "committed");
  assert.equal(await readFile(join(vaultPath, "Inbox", "Tagged Recovery.md"), "utf8"), "---\ntags: [one]\ndate: 2026-03-15\n---\n\nBody");
  for (const [id, extra] of [[3, { tags: ["two"] }], [4, { date: "2026-03-16" }], [5, { tags: undefined, date: undefined }]]) {
    assert.equal((await save(recoveryServer, id, extra)).result.structuredContent.error_code, "IDEMPOTENCY_CONFLICT", JSON.stringify(extra));
  }
});

test("stdio keeper save enforces resolved target semantics and input limits", async (t) => {
  const { root, vaultPath, configPath } = await createFixtureVault();
  const server = startStdioServer(configPath);

  t.after(async () => {
    await stopChild(server.child);
    await rm(root, { recursive: true, force: true });
  });

  await server.request({
    jsonrpc: "2.0", id: 1, method: "initialize",
    params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "test", version: "1.0" } },
  }, 1);
  server.notification({ jsonrpc: "2.0", method: "notifications/initialized" });

  const missingResolved = await server.request({
    jsonrpc: "2.0", id: 2, method: "tools/call",
    params: { name: "obsidian_keeper_save", arguments: { title: "Missing Resolved", body: "must be rejected", resolved: false, folder_hint: "Inbox" } },
  }, 2);
  const missingResolvedOutcome = JSON.parse(missingResolved.result.content[0].text);
  assert.equal(missingResolved.result.isError, true);
  assert.equal(missingResolvedOutcome.code, "INVALID_INPUT");
  await assert.rejects(access(join(vaultPath, "Inbox", "Missing Resolved.md")));

  const omittedResolved = await server.request({
    jsonrpc: "2.0", id: 7, method: "tools/call",
    params: { name: "obsidian_keeper_save", arguments: { title: "Omitted Resolved", body: "must be rejected", folder_hint: "Inbox" } },
  }, 7);
  const omittedResolvedOutcome = JSON.parse(omittedResolved.result.content[0].text);
  assert.equal(omittedResolved.result.isError, true);
  assert.equal(omittedResolvedOutcome.code, "INVALID_INPUT");
  await assert.rejects(access(join(vaultPath, "Inbox", "Omitted Resolved.md")));

  const exactBody = await server.request({
    jsonrpc: "2.0", id: 3, method: "tools/call",
    params: { name: "obsidian_keeper_save", arguments: { title: "Exact Body", body: "x".repeat(65536), resolved: true, folder_hint: "Inbox", idempotency_key: "exact-body" } },
  }, 3);
  assert.equal(exactBody.result.isError, false);

  const excessiveBody = await server.request({
    jsonrpc: "2.0", id: 4, method: "tools/call",
    params: { name: "obsidian_keeper_save", arguments: { title: "Excessive Body", body: "x".repeat(65537), resolved: true, folder_hint: "Inbox", idempotency_key: "excessive-body" } },
  }, 4);
  const excessiveBodyOutcome = JSON.parse(excessiveBody.result.content[0].text);
  assert.equal(excessiveBody.result.isError, true);
  assert.equal(excessiveBodyOutcome.code, "INVALID_INPUT");
  await assert.rejects(access(join(vaultPath, "Inbox", "Excessive Body.md")));

  const exactLinks = await server.request({
    jsonrpc: "2.0", id: 5, method: "tools/call",
    params: { name: "obsidian_keeper_save", arguments: { title: "Exact Links", body: "links", resolved: true, folder_hint: "Inbox", links: Array.from({ length: 20 }, (_, index) => `[[Link ${index}]]`), idempotency_key: "exact-links" } },
  }, 5);
  assert.equal(exactLinks.result.isError, false);

  const excessiveLinks = await server.request({
    jsonrpc: "2.0", id: 6, method: "tools/call",
    params: { name: "obsidian_keeper_save", arguments: { title: "Excessive Links", body: "links", resolved: true, folder_hint: "Inbox", links: Array.from({ length: 21 }, (_, index) => `[[Link ${index}]]`), idempotency_key: "excessive-links" } },
  }, 6);
  const excessiveLinksOutcome = JSON.parse(excessiveLinks.result.content[0].text);
  assert.equal(excessiveLinks.result.isError, true);
  assert.equal(excessiveLinksOutcome.code, "INVALID_INPUT");
  await assert.rejects(access(join(vaultPath, "Inbox", "Excessive Links.md")));
});

test("stdio keeper save preserves committed status while surfacing lock release warnings", async (t) => {
  const { root, vaultPath, configPath } = await createFixtureVault();
  const server = startStdioServer(configPath, { KEEPER_TEST_LOCK_RELEASE_FAIL: "1" });

  t.after(async () => {
    await stopChild(server.child);
    await rm(root, { recursive: true, force: true });
  });

  await server.request({
    jsonrpc: "2.0", id: 1, method: "initialize",
    params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "test", version: "1.0" } },
  }, 1);
  server.notification({ jsonrpc: "2.0", method: "notifications/initialized" });
  const response = await server.request({
    jsonrpc: "2.0", id: 2, method: "tools/call",
    params: { name: "obsidian_keeper_save", arguments: { title: "Release Warning", body: "saved", resolved: true, folder_hint: "Inbox", idempotency_key: "release-warning" } },
  }, 2);
  assert.equal(response.result.isError, false);
  assert.equal(response.result.structuredContent.status, "committed");
  assert.match(response.result.structuredContent.warnings.join(" "), /lock release failed/);
  assert.match(await readFile(join(vaultPath, "Inbox", "Release Warning.md"), "utf8"), /saved/);
});

test("stdio keeper save does not require daily_path", async (t) => {
  const { root, vaultPath, configPath } = await createFixtureVault();
  const config = await readFile(configPath, "utf8");
  await writeFile(configPath, config.replace(/^daily_path:.*\n/m, ""), "utf8");
  const server = startStdioServer(configPath);

  t.after(async () => {
    await stopChild(server.child);
    await rm(root, { recursive: true, force: true });
  });

  await server.request({
    jsonrpc: "2.0", id: 1, method: "initialize",
    params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "test", version: "1.0" } },
  }, 1);
  server.notification({ jsonrpc: "2.0", method: "notifications/initialized" });
  const response = await server.request({
    jsonrpc: "2.0", id: 2, method: "tools/call",
    params: {
      name: "obsidian_keeper_save",
      arguments: {
        title: "No Daily Path",
        body: "Independent keeper save",
        resolved: true,
        folder_hint: "Inbox",
        type: 'note: "quoted"',
        links: ["[[Daily: 2026-09-22]]", "tag: value"],
        idempotency_key: "save-without-daily-path",
      },
    },
  }, 2);

  assert.equal(response.result.isError, false);
  assert.equal(response.result.structuredContent.status, "committed");
  assert.equal(response.result.structuredContent.path, "Inbox/No Daily Path.md");
  const savedNote = await readFile(join(vaultPath, "Inbox", "No Daily Path.md"), "utf8");
  assert.ok(savedNote.includes('type: "note: \\"quoted\\""'));
  assert.ok(savedNote.includes('links: "[[Daily: 2026-09-22]], tag: value"'));
  assert.match(savedNote, /Independent keeper save/);
});

test("stdio server executes obsidian_daily_append with skip_if_hash idempotency", async (t) => {
  const { root, vaultPath, configPath } = await createFixtureVault();
  const server = startStdioServer(configPath);

  t.after(async () => {
    await stopChild(server.child);
    await rm(root, { recursive: true, force: true });
  });

  await server.request({
    jsonrpc: "2.0",
    id: 1,
    method: "initialize",
    params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "test", version: "1.0" } },
  }, 1);
  server.notification({ jsonrpc: "2.0", method: "notifications/initialized" });

  const sha = "0123456789abcdef";
  const first = await server.request({
    jsonrpc: "2.0",
    id: 2,
    method: "tools/call",
    params: {
      name: "obsidian_daily_append",
      arguments: { content: "First commit log entry", section: `## ${sha} — msg`, date: "2026-09-22", skip_if_hash: sha, idempotency_key: "daily-1" },
    },
  }, 2);
  assert.equal(first.result.isError, false);
  assert.equal(JSON.parse(first.result.content[0].text).status, "committed");

  const second = await server.request({
    jsonrpc: "2.0",
    id: 3,
    method: "tools/call",
    params: {
      name: "obsidian_daily_append",
      arguments: { content: "First commit log entry", section: `## ${sha} — msg`, date: "2026-09-22", skip_if_hash: sha, idempotency_key: "daily-1" },
    },
  }, 3);
  assert.equal(second.result.isError, false);
  assert.equal(JSON.parse(second.result.content[0].text).status, "skipped");

  const conflict = await server.request({
    jsonrpc: "2.0",
    id: 4,
    method: "tools/call",
    params: {
      name: "obsidian_daily_append",
      arguments: { content: "Different entry", section: `## ${sha} — msg`, date: "2026-09-22", skip_if_hash: sha, idempotency_key: "daily-1" },
    },
  }, 4);
  assert.equal(conflict.result.isError, true);
  assert.equal(JSON.parse(conflict.result.content[0].text).code, "IDEMPOTENCY_CONFLICT");
});

test("stdio daily append rejects abbreviation relations without writing or claiming a skip", async (t) => {
  const { root, vaultPath, configPath } = await createFixtureVault();
  const server = startStdioServer(configPath);
  t.after(async () => {
    await stopChild(server.child);
    await rm(root, { recursive: true, force: true });
  });

  await server.request({
    jsonrpc: "2.0", id: 1, method: "initialize",
    params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "test", version: "1.0" } },
  }, 1);
  server.notification({ jsonrpc: "2.0", method: "notifications/initialized" });

  const shortHash = "abcdef123456";
  const fullHash = "abcdef1234567890abcdef1234567890abcdef12";
  const target = "Daily/2026-09-23.md";
  const first = await server.request({
    jsonrpc: "2.0", id: 2, method: "tools/call",
    params: { name: "obsidian_daily_append", arguments: {
      content: "legacy capture", section: `## ${shortHash} — legacy`, date: "2026-09-23", skip_if_hash: shortHash,
    } },
  }, 2);
  assert.equal(first.result.isError, false);
  const before = await readFile(join(vaultPath, target), "utf8");
  const idempotencyDirectory = join(vaultPath, ".obsidian", "keeper-idempotency");
  const recordsBefore = await readdir(idempotencyDirectory).catch(() => []);

  const second = await server.request({
    jsonrpc: "2.0", id: 3, method: "tools/call",
    params: { name: "obsidian_daily_append", arguments: {
      content: "portable capture", section: `## ${fullHash} — portable`, date: "2026-09-23", skip_if_hash: fullHash,
      idempotency_key: "prefix-conflict-key", request_id: "prefix-conflict-request",
    } },
  }, 3);
  assert.equal(second.result.isError, true);
  const outcome = second.result.structuredContent;
  assert.equal(outcome.status, "conflict");
  assert.equal(outcome.error_code, "CONFLICT");
  assert.equal(outcome.path, target);
  assert.deepEqual(outcome.affected_paths, [target]);
  assert.deepEqual(outcome.recovery, { required: false, action: "" });
  assert.equal(outcome.retryable, false);
  assert.ok(outcome.warnings.includes("verify the existing heading against the full commit before retrying"));
  assert.equal(await readFile(join(vaultPath, target), "utf8"), before);
  assert.deepEqual(await readdir(idempotencyDirectory).catch(() => []), recordsBefore);
});

test("stdio prefix conflict preserves existing pending recovery evidence", async (t) => {
  const { root, vaultPath, configPath } = await createFixtureVault();
  const faultServer = startStdioServer(configPath, { KEEPER_FAULT_INJECT: "before_append" });
  let recoveryServer;
  t.after(async () => {
    for (const server of [faultServer, recoveryServer]) {
      if (server) await stopChild(server.child);
    }
    await rm(root, { recursive: true, force: true });
  });

  await faultServer.request({
    jsonrpc: "2.0", id: 1, method: "initialize",
    params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "test", version: "1.0" } },
  }, 1);
  faultServer.notification({ jsonrpc: "2.0", method: "notifications/initialized" });

  const fullHash = "bcdefab1234567890bcdefab1234567890bcdefab";
  const target = "Daily/2026-09-24.md";
  const requestArguments = {
    content: "portable capture",
    section: `## ${fullHash} — portable`,
    date: "2026-09-24",
    skip_if_hash: fullHash,
    idempotency_key: "pending-prefix-key",
  };
  const first = await faultServer.request({
    jsonrpc: "2.0", id: 2, method: "tools/call",
    params: { name: "obsidian_daily_append", arguments: { ...requestArguments, request_id: "pending-prefix-first" } },
  }, 2);
  assert.equal(first.result.isError, true);
  assert.equal(first.result.structuredContent.status, "partial");
  faultServer.child.stdin.end();
  assert.deepEqual(await closeWithin(faultServer.child, 5_000, "fault server after EOF"), [0, null]);

  const idempotencyDirectory = join(vaultPath, ".obsidian", "keeper-idempotency");
  const records = await readdir(idempotencyDirectory);
  assert.equal(records.length, 1);
  const recordPath = join(idempotencyDirectory, records[0]);
  const recordBefore = await readFile(recordPath, "utf8");
  const notePath = join(vaultPath, target);
  await writeFile(notePath, "## bcdefab — legacy capture\n\nlegacy body\n");
  const noteBefore = await readFile(notePath, "utf8");

  recoveryServer = startStdioServer(configPath);
  await recoveryServer.request({
    jsonrpc: "2.0", id: 3, method: "initialize",
    params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "test", version: "1.0" } },
  }, 3);
  recoveryServer.notification({ jsonrpc: "2.0", method: "notifications/initialized" });
  const second = await recoveryServer.request({
    jsonrpc: "2.0", id: 4, method: "tools/call",
    params: { name: "obsidian_daily_append", arguments: { ...requestArguments, request_id: "pending-prefix-retry" } },
  }, 4);
  assert.equal(second.result.isError, true);
  const outcome = second.result.structuredContent;
  assert.equal(outcome.status, "conflict");
  assert.equal(outcome.error_code, "CONFLICT");
  assert.equal(outcome.recovery.required, true);
  assert.match(outcome.recovery.action, /verify the existing heading against the full commit, then recover with the same idempotency_key/);
  assert.equal(outcome.retryable, false);
  assert.equal(await readFile(recordPath, "utf8"), recordBefore);
  assert.equal(await readFile(notePath, "utf8"), noteBefore);
});

test("stdio write validation rejects unsafe replay guards and calendar dates before a vault write", async (t) => {
  const { root, vaultPath, configPath } = await createFixtureVault();
  const server = startStdioServer(configPath);
  t.after(async () => {
    await stopChild(server.child);
    await rm(root, { recursive: true, force: true });
  });
  await server.request({
    jsonrpc: "2.0", id: 1, method: "initialize",
    params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "test", version: "1.0" } },
  }, 1);
  server.notification({ jsonrpc: "2.0", method: "notifications/initialized" });
  const call = (id, name, args) => server.request({ jsonrpc: "2.0", id, method: "tools/call", params: { name, arguments: args } }, id);
  const assertZeroFootprint = (response, requestId, idempotencyKey) => {
    const outcome = response.result.structuredContent;
    assert.equal(outcome.request_id, requestId);
    assert.equal(outcome.idempotency_key, idempotencyKey);
    assert.deepEqual(outcome.affected_paths, []);
    assert.equal(outcome.path, "");
    assert.deepEqual(outcome.warnings, []);
    assert.deepEqual(outcome.recovery, { required: false, action: "" });
    assert.equal(outcome.retryable, false);
    assert.doesNotMatch(JSON.stringify(outcome), /may have committed/);
  };

  const hash = "0123456789abcdef";
  const rejectedGuard = await call(2, "obsidian_daily_append", {
    content: "must not append", section: "## another commit", date: "2026-09-22", skip_if_hash: hash,
    request_id: "invalid-daily-request", idempotency_key: "invalid-daily-key",
  });
  const guardPayload = JSON.parse(rejectedGuard.result.content[0].text);
  assert.equal(rejectedGuard.result.isError, true);
  assert.equal(guardPayload.code, "INVALID_INPUT");
  assert.match(guardPayload.detail, /skip_if_hash requires section to contain the same hash/);
  assert.doesNotMatch(guardPayload.detail, /another commit|0123456789abcdef/);
  assertZeroFootprint(rejectedGuard, "invalid-daily-request", "invalid-daily-key");
  await assert.rejects(access(join(vaultPath, "Daily", "2026-09-22.md")));

  const leapDate = await call(3, "obsidian_daily_append", {
    content: "valid leap day", date: "0004-02-29",
  });
  assert.equal(leapDate.result.isError, false);
  assert.match(await readFile(join(vaultPath, "Daily", "0004-02-29.md"), "utf8"), /valid leap day/);

  const badDate = await call(4, "obsidian_daily_append", {
    content: "must not append", date: "2026-02-29",
  });
  const badDatePayload = JSON.parse(badDate.result.content[0].text);
  assert.equal(badDate.result.isError, true);
  assert.equal(badDatePayload.code, "INVALID_INPUT");
  assert.match(badDatePayload.detail, /date must be a valid calendar date/);
  assert.equal(badDatePayload.path, "");
  await assert.rejects(access(join(vaultPath, "Daily", "2026-02-29.md")));

  const badLinkDate = await call(5, "obsidian_keeper_save", {
    title: "Invalid linked date", body: "must not save", resolved: true, folder_hint: "Inbox", session_link_date: "2026-02-30",
    request_id: "invalid-keeper-request", idempotency_key: "invalid-keeper-key",
  });
  const badLinkPayload = JSON.parse(badLinkDate.result.content[0].text);
  assert.equal(badLinkDate.result.isError, true);
  assert.equal(badLinkPayload.code, "INVALID_INPUT");
  assert.match(badLinkPayload.detail, /session_link_date must be a valid calendar date/);
  assertZeroFootprint(badLinkDate, "invalid-keeper-request", "invalid-keeper-key");
  await assert.rejects(access(join(vaultPath, "Inbox", "Invalid linked date.md")));

  const mutuallyExclusive = await call(6, "obsidian_daily_append", {
    content: "must not append", target_path: "Projects/diagnostic.md", date: "2026-09-22",
  });
  const mutuallyExclusivePayload = JSON.parse(mutuallyExclusive.result.content[0].text);
  assert.equal(mutuallyExclusive.result.isError, true);
  assert.match(mutuallyExclusivePayload.detail, /target_path and date are mutually exclusive/);
  assert.doesNotMatch(mutuallyExclusivePayload.detail, /Projects\/diagnostic\.md|2026-09-22/);
  await assert.rejects(access(join(vaultPath, "Projects", "diagnostic.md")));

  for (const [id, section, requestId, idempotencyKey] of [
    [7, "## abc12345 commit", "partial-hash-request", "partial-hash-key"],
    [8, "## commit\nabc1234", "non-heading-hash-request", "non-heading-hash-key"],
  ]) {
    const rejected = await call(id, "obsidian_daily_append", {
      content: "must not append", section, date: "2026-09-24", skip_if_hash: "abc1234", request_id: requestId, idempotency_key: idempotencyKey,
    });
    const payload = JSON.parse(rejected.result.content[0].text);
    assert.equal(rejected.result.isError, true);
    assert.equal(payload.code, "INVALID_INPUT");
    assert.match(payload.detail, /skip_if_hash requires section to contain the same hash/);
    assertZeroFootprint(rejected, requestId, idempotencyKey);
  }
  await assert.rejects(access(join(vaultPath, "Daily", "2026-09-24.md")));

  const caseInsensitiveHash = "ABCDEF12";
  const firstCaseEquivalent = await call(9, "obsidian_daily_append", {
    content: "Case-equivalent commit", section: "## abcdef12 commit", date: "2026-09-25", skip_if_hash: caseInsensitiveHash,
  });
  assert.equal(firstCaseEquivalent.result.isError, false);
  assert.equal(firstCaseEquivalent.result.structuredContent.status, "committed");
  const secondCaseEquivalent = await call(10, "obsidian_daily_append", {
    content: "Case-equivalent commit", section: "## abcdef12 commit", date: "2026-09-25", skip_if_hash: caseInsensitiveHash,
  });
  assert.equal(secondCaseEquivalent.result.isError, false);
  assert.equal(secondCaseEquivalent.result.structuredContent.status, "skipped");
  const caseEquivalentNote = await readFile(join(vaultPath, "Daily", "2026-09-25.md"), "utf8");
  assert.equal(caseEquivalentNote.match(/^## abcdef12 commit$/gm)?.length, 1);
});

test("stdio daily append refuses target paths through a symlinked vault component", async (t) => {
  const { root, vaultPath, configPath } = await createFixtureVault();
  const outside = join(root, "outside");
  await mkdir(outside);
  await symlink(outside, join(vaultPath, "Linked"), "dir");
  const server = startStdioServer(configPath);
  t.after(async () => {
    await stopChild(server.child);
    await rm(root, { recursive: true, force: true });
  });
  await server.request({
    jsonrpc: "2.0", id: 1, method: "initialize",
    params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "test", version: "1.0" } },
  }, 1);
  server.notification({ jsonrpc: "2.0", method: "notifications/initialized" });
  const response = await server.request({
    jsonrpc: "2.0", id: 2, method: "tools/call",
    params: { name: "obsidian_daily_append", arguments: { content: "must not escape", target_path: "Linked/escape.md" } },
  }, 2);
  assert.equal(response.result.isError, true);
  assert.equal(response.result.structuredContent.error_code, "PATH_INVALID");
  await assert.rejects(access(join(outside, "escape.md")));
});

test("stdio daily append warns only when an explicit target parent was absent before a committed write", async (t) => {
  const { root, vaultPath, configPath } = await createFixtureVault();
  const server = startStdioServer(configPath);
  t.after(async () => {
    await stopChild(server.child);
    await rm(root, { recursive: true, force: true });
  });
  await mkdir(join(vaultPath, "Projects", "Existing"));
  await server.request({
    jsonrpc: "2.0", id: 1, method: "initialize",
    params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "test", version: "1.0" } },
  }, 1);
  server.notification({ jsonrpc: "2.0", method: "notifications/initialized" });
  const call = (id, targetPath) => server.request({
    jsonrpc: "2.0", id, method: "tools/call",
    params: { name: "obsidian_daily_append", arguments: { content: "entry", target_path: targetPath } },
  }, id);

  const createdParent = await call(2, "Projects/New/note.md");
  assert.equal(createdParent.result.isError, false);
  assert.equal(createdParent.result.structuredContent.status, "committed");
  assert.ok(createdParent.result.structuredContent.warnings.includes("Target parent directory did not exist before this request"));

  const existingParent = await call(3, "Projects/Existing/note.md");
  assert.equal(existingParent.result.isError, false);
  assert.equal(existingParent.result.structuredContent.status, "committed");
  assert.doesNotMatch(existingParent.result.structuredContent.warnings.join(" "), /Target parent directory did not exist before this request/);
});

test("stdio daily append uses configured daily_path and reports the written path", async (t) => {
  const { root, vaultPath, configPath } = await createFixtureVault("Journal/Days");
  const server = startStdioServer(configPath);
  t.after(async () => {
    await stopChild(server.child);
    await rm(root, { recursive: true, force: true });
  });

  await server.request({
    jsonrpc: "2.0", id: 1, method: "initialize",
    params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "test", version: "1.0" } },
  }, 1);
  server.notification({ jsonrpc: "2.0", method: "notifications/initialized" });
  const response = await server.request({
    jsonrpc: "2.0", id: 2, method: "tools/call",
    params: { name: "obsidian_daily_append", arguments: { content: "Configured path", date: "2026-09-23", idempotency_key: "configured-daily-1" } },
  }, 2);
  assert.equal(response.result.isError, false);
  assert.equal(response.result.structuredContent.path, "Journal/Days/2026-09-23.md");
  assert.match(await readFile(join(vaultPath, "Journal", "Days", "2026-09-23.md"), "utf8"), /Configured path/);
  await assert.rejects(readFile(join(vaultPath, "Daily", "2026-09-23.md"), "utf8"));
});

test("stdio daily append takes an exact target_path with a hash gate, and keeper save links the daily note (#162)", async (t) => {
  const { root, vaultPath, configPath } = await createFixtureVault();
  const server = startStdioServer(configPath);
  t.after(async () => {
    await stopChild(server.child);
    await rm(root, { recursive: true, force: true });
  });
  await server.request({
    jsonrpc: "2.0", id: 1, method: "initialize",
    params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "test", version: "1.0" } },
  }, 1);
  server.notification({ jsonrpc: "2.0", method: "notifications/initialized" });
  const call = (id, name, args) => server.request({ jsonrpc: "2.0", id, method: "tools/call", params: { name, arguments: args } }, id);

  const target = "Projects/Development/nhangen/demo/2026-10-08.md";
  const first = await call(2, "obsidian_daily_append", { content: "- first commit", section: "abc1234 first commit", target_path: target, skip_if_hash: "abc1234" });
  assert.equal(first.result.isError, false);
  assert.equal(first.result.structuredContent.path, target);
  const second = await call(3, "obsidian_daily_append", { content: "- first commit", section: "abc1234 first commit", target_path: target, skip_if_hash: "abc1234" });
  assert.equal(second.result.isError, false);
  assert.doesNotMatch(second.result.structuredContent.warnings.join(" "), /Target parent directory did not exist before this request/);
  const written = await readFile(join(vaultPath, target), "utf8");
  assert.equal(written.split("abc1234 first commit").length - 1, 1, "hash gate must not append the same commit twice");
  await assert.rejects(readFile(join(vaultPath, "Daily", "2026-10-08.md"), "utf8"));

  // Invalid input never advertises a vault path before a write starts.
  for (const [id, bad, expectedPath] of [
    [4, { target_path: "../escape.md" }, ""],
    [5, { target_path: "Projects/note.txt" }, ""],
    [6, { target_path: target, date: "2026-10-08" }, ""],
  ]) {
    const rejected = await call(id, "obsidian_daily_append", { content: "x", ...bad });
    assert.equal(rejected.result.isError, true, JSON.stringify(bad));
    assert.equal(rejected.result.structuredContent.error_code, "INVALID_INPUT", JSON.stringify(bad));
    assert.equal(rejected.result.structuredContent.path, expectedPath, JSON.stringify(bad));
  }

  const saved = await call(7, "obsidian_keeper_save", {
    title: "Linked session", body: "Body", resolved: true, folder_hint: "Inbox", session_link_date: "2026-10-08",
  });
  assert.equal(saved.result.isError, false);
  assert.match(await readFile(join(vaultPath, "Daily", "2026-10-08.md"), "utf8"), /Linked session/);
  assert.ok(saved.result.structuredContent.affected_paths.includes("Daily/2026-10-08.md"));

  // Input rejection has no write footprint, even when the raw arguments name one.
  const invalid = await call(8, "obsidian_keeper_save", {
    title: "Linked session", body: "", resolved: true, folder_hint: "Inbox", session_link_date: "2026-10-08",
  });
  assert.equal(invalid.result.isError, true);
  assert.deepEqual(invalid.result.structuredContent.affected_paths, []);
});

test("daily append init_content seeds an absent note, leaves an existing one alone, and cleans up its temp file (#184)", async (t) => {
  const { root, vaultPath, configPath } = await createFixtureVault();
  const stagingRoot = join(root, "tmp");
  await mkdir(stagingRoot);
  const server = startStdioServer(configPath, { TMPDIR: stagingRoot });
  t.after(async () => {
    await stopChild(server.child);
    await rm(root, { recursive: true, force: true });
  });
  await server.request({
    jsonrpc: "2.0", id: 1, method: "initialize",
    params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "test", version: "1.0" } },
  }, 1);
  server.notification({ jsonrpc: "2.0", method: "notifications/initialized" });
  const call = (id, name, args) => server.request({ jsonrpc: "2.0", id, method: "tools/call", params: { name, arguments: args } }, id);
  const stagedInitDirs = async () => (await readdir(stagingRoot)).filter((name) => name.startsWith("obsidian-init-"));

  const target = "Projects/Development/nhangen/demo/2026-10-09.md";
  const init = "---\ntype: commit-log\nrepo: nhangen/demo\n---\n\n# demo commits 2026-10-09\n";
  const first = await call(2, "obsidian_daily_append", {
    content: "- first commit", section: "abc1234 first commit", target_path: target, skip_if_hash: "abc1234", init_content: init,
  });
  assert.equal(first.result.isError, false, JSON.stringify(first.result.structuredContent));
  assert.equal(first.result.structuredContent.status, "committed");
  const created = await readFile(join(vaultPath, target), "utf8");
  assert.ok(created.startsWith(init), "a missing target starts with init_content");
  assert.match(created, /\n## abc1234 first commit\n\n- first commit\n$/);
  assert.deepEqual(await stagedInitDirs(), [], "temp init file is removed after a write");

  const second = await call(3, "obsidian_daily_append", {
    content: "- second commit", section: "def5678 second commit", target_path: target, skip_if_hash: "def5678",
    init_content: "---\ntype: replaced\n---\n",
  });
  assert.equal(second.result.isError, false, JSON.stringify(second.result.structuredContent));
  const appended = await readFile(join(vaultPath, target), "utf8");
  assert.equal(appended, `${created}\n## def5678 second commit\n\n- second commit\n`, "an existing target is not re-initialised");
  assert.doesNotMatch(appended, /type: replaced/);
  assert.deepEqual(await stagedInitDirs(), []);

  // A keeper failure still removes the staged file.
  await mkdir(join(vaultPath, "Projects", "occupied.md"));
  const failed = await call(4, "obsidian_daily_append", { content: "x", target_path: "Projects/occupied.md", init_content: init });
  assert.equal(failed.result.isError, true);
  assert.deepEqual(await stagedInitDirs(), [], "temp init file is removed after a failed write");

  for (const [id, bad] of [[5, 42], [6, ["---"]], [7, ""], [8, "x".repeat(65537)]]) {
    const rejected = await call(id, "obsidian_daily_append", { content: "x", target_path: "Projects/rejected.md", init_content: bad });
    assert.equal(rejected.result.isError, true, `init_content ${JSON.stringify(bad).slice(0, 20)}`);
    assert.equal(rejected.result.structuredContent.error_code, "INVALID_INPUT");
    assert.equal(rejected.result.structuredContent.path, "");
  }
  await assert.rejects(access(join(vaultPath, "Projects", "rejected.md")));
  assert.deepEqual(await stagedInitDirs(), []);
});

test("target_path ignores a bad daily_path but session_link_date requires a valid one (#162)", async (t) => {
  const { root, vaultPath, configPath } = await createFixtureVault();
  await writeFile(configPath, (await readFile(configPath, "utf8")).replace(/^daily_path:.*$/m, "daily_path: ../escape/"), "utf8");
  const server = startStdioServer(configPath);
  t.after(async () => {
    await stopChild(server.child);
    await rm(root, { recursive: true, force: true });
  });
  await server.request({
    jsonrpc: "2.0", id: 1, method: "initialize",
    params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "test", version: "1.0" } },
  }, 1);
  server.notification({ jsonrpc: "2.0", method: "notifications/initialized" });
  const call = (id, name, args) => server.request({ jsonrpc: "2.0", id, method: "tools/call", params: { name, arguments: args } }, id);
  const ok = await call(2, "obsidian_daily_append", { content: "x", target_path: "Projects/a.md" });
  assert.equal(ok.result.isError, false);
  assert.equal(ok.result.structuredContent.path, "Projects/a.md");
  const bad = await call(3, "obsidian_keeper_save", { title: "T", body: "b", resolved: true, folder_hint: "Inbox", session_link_date: "2026-10-08" });
  assert.equal(bad.result.isError, true);
  assert.equal(bad.result.structuredContent.error_code, "CONFIG_INVALID");
  const abs = await call(4, "obsidian_daily_append", { content: "x", target_path: "/etc/x.md" });
  assert.equal(abs.result.isError, true);
  assert.equal(abs.result.structuredContent.error_code, "INVALID_INPUT");
  assert.equal(abs.result.structuredContent.path, "");
});

test("find_notes matches every term of a multi-word query, not the whole phrase (#162)", async (t) => {
  const { root, vaultPath, configPath } = await createFixtureVault();
  const server = startStdioServer(configPath);
  t.after(async () => {
    await stopChild(server.child);
    await rm(root, { recursive: true, force: true });
  });
  await writeFile(join(vaultPath, "Projects", "TypeSafe outage.md"), "The obsidian mcp skill was down.\n", "utf8");
  await writeFile(join(vaultPath, "Projects", "Other.md"), "typesafe only here\n", "utf8");
  await writeFile(join(vaultPath, "Projects", "Strong.md"), "alpha alpha alpha alpha alpha beta\n", "utf8");
  await writeFile(join(vaultPath, "Projects", "Weak.md"), "beta first line\nalpha beta second line\n", "utf8");
  await server.request({
    jsonrpc: "2.0", id: 1, method: "initialize",
    params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "test", version: "1.0" } },
  }, 1);
  server.notification({ jsonrpc: "2.0", method: "notifications/initialized" });
  const found = await server.request({
    jsonrpc: "2.0", id: 2, method: "tools/call",
    params: { name: "obsidian_find_notes", arguments: { query: "typesafe skill obsidian mcp outage" } },
  }, 2);
  assert.deepEqual(found.result.structuredContent.matches.map((match) => match.path), ["Projects/TypeSafe outage.md"]);

  // Per-term scores add up (Strong 5+1 occurrences beats Weak 1+2), and the preview
  // is the first line that holds any term, not only the first term.
  const ranked = await server.request({
    jsonrpc: "2.0", id: 3, method: "tools/call",
    params: { name: "obsidian_find_notes", arguments: { query: "alpha beta alpha" } },
  }, 3);
  const matches = ranked.result.structuredContent.matches;
  assert.deepEqual(matches.map((match) => match.path), ["Projects/Strong.md", "Projects/Weak.md"]);
  assert.equal(matches[1].preview, "beta first line");
});

test("find_notes ignores hidden and build directories and non-markdown entries (#59)", async (t) => {
  const { root, vaultPath, configPath } = await createFixtureVault();
  const server = startStdioServer(configPath);
  t.after(async () => {
    await stopChild(server.child);
    await rm(root, { recursive: true, force: true });
  });

  await writeFile(join(vaultPath, "Inbox", "Legitimate.md"), "unique_search_token in legitimate note\n", "utf8");
  await writeFile(join(vaultPath, "Inbox", ".note.md"), "unique_search_token in dot note\n", "utf8");

  await mkdir(join(vaultPath, "node_modules", "pkg"), { recursive: true });
  await writeFile(join(vaultPath, "node_modules", "pkg", "README.md"), "unique_search_token in dependency\n", "utf8");

  await mkdir(join(vaultPath, "target", "debug"), { recursive: true });
  await writeFile(join(vaultPath, "target", "debug", "build.md"), "unique_search_token in build output\n", "utf8");

  await mkdir(join(vaultPath, ".git", "hooks"), { recursive: true });
  await writeFile(join(vaultPath, ".git", "hooks", "hook.md"), "unique_search_token in vcs\n", "utf8");

  await mkdir(join(vaultPath, ".trash"), { recursive: true });
  await writeFile(join(vaultPath, ".trash", "Deleted.md"), "unique_search_token in trash\n", "utf8");

  await mkdir(join(vaultPath, "Assets"), { recursive: true });
  await writeFile(join(vaultPath, "Assets", "image.png"), "not a markdown file", "utf8");
  await writeFile(join(vaultPath, "Assets", "data.json"), "{}", "utf8");

  await server.request({
    jsonrpc: "2.0", id: 1, method: "initialize",
    params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "test", version: "1.0" } },
  }, 1);
  server.notification({ jsonrpc: "2.0", method: "notifications/initialized" });

  const result = await server.request({
    jsonrpc: "2.0", id: 2, method: "tools/call",
    params: { name: "obsidian_find_notes", arguments: { query: "unique_search_token" } },
  }, 2);
  assert.equal(result.result.isError, false);
  const paths = result.result.structuredContent.matches.map((m) => m.path);
  assert.deepEqual(paths.sort(), ["Inbox/.note.md", "Inbox/Legitimate.md"]);
});

test("find_notes scans notes successfully when non-markdown asset count exceeds maxScanEntries (#59)", async (t) => {
  const { root, vaultPath, configPath } = await createFixtureVault();
  const server = startStdioServer(configPath, { MCP_MAX_SCAN_ENTRIES: "50" });
  t.after(async () => {
    await stopChild(server.child);
    await rm(root, { recursive: true, force: true });
  });

  await writeFile(join(vaultPath, "Inbox", "Note.md"), "budget_search_token in note\n", "utf8");

  await mkdir(join(vaultPath, "Assets"), { recursive: true });
  const assetWrites = [];
  for (let i = 0; i < 100; i++) {
    assetWrites.push(writeFile(join(vaultPath, "Assets", `asset_${i}.png`), ""));
  }
  await Promise.all(assetWrites);

  await server.request({
    jsonrpc: "2.0", id: 1, method: "initialize",
    params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "test", version: "1.0" } },
  }, 1);
  server.notification({ jsonrpc: "2.0", method: "notifications/initialized" });

  const result = await server.request({
    jsonrpc: "2.0", id: 2, method: "tools/call",
    params: { name: "obsidian_find_notes", arguments: { query: "budget_search_token" } },
  }, 2);
  assert.equal(result.result.isError, false);
  const paths = result.result.structuredContent.matches.map((m) => m.path);
  assert.deepEqual(paths, ["Inbox/Note.md"]);
});

test("find_notes reports SCAN_LIMIT when vault markdown size exceeds maxScanBytes (#59)", async (t) => {
  const { root, vaultPath, configPath } = await createFixtureVault();
  const server = startStdioServer(configPath);
  t.after(async () => {
    await stopChild(server.child);
    await rm(root, { recursive: true, force: true });
  });

  const hugeNote = join(vaultPath, "Projects", "Huge.md");
  const handle = await open(hugeNote, "w");
  await handle.truncate(257 * 1024 * 1024);
  await handle.close();

  await server.request({
    jsonrpc: "2.0", id: 1, method: "initialize",
    params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "test", version: "1.0" } },
  }, 1);
  server.notification({ jsonrpc: "2.0", method: "notifications/initialized" });

  const result = await server.request({
    jsonrpc: "2.0", id: 2, method: "tools/call",
    params: { name: "obsidian_find_notes", arguments: { query: "anything" } },
  }, 2);
  assert.equal(result.result.isError, true);
  const payload = JSON.parse(result.result.content[0].text);
  assert.equal(payload.code, "SCAN_LIMIT");
  assert.match(payload.detail, /exceeds 268435456 bytes of notes; .*MCP_MAX_SCAN_BYTES/);
});

// The standalone package test runs this suite twice more under one time limit, so
// tests that write a lot of data run only in the main suite.
const skipInStandaloneRun = Boolean(process.env.OBSIDIAN_MCP_STANDALONE_FIXTURE) && "too slow for the standalone package run";

async function findNotesIn(t, extraEnv = {}) {
  const fixture = await createFixtureVault();
  const server = startStdioServer(fixture.configPath, extraEnv);
  t.after(async () => {
    await stopChild(server.child);
    await rm(fixture.root, { recursive: true, force: true });
  });
  await server.request({
    jsonrpc: "2.0", id: 1, method: "initialize",
    params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "test", version: "1.0" } },
  }, 1);
  server.notification({ jsonrpc: "2.0", method: "notifications/initialized" });
  let id = 1;
  const find = async (args) => {
    id += 1;
    const { result } = await server.request({
      jsonrpc: "2.0", id, method: "tools/call", params: { name: "obsidian_find_notes", arguments: args },
    }, id);
    return result.isError
      ? { error: JSON.parse(result.content[0].text) }
      : { paths: result.structuredContent.matches.map((match) => match.path).sort() };
  };
  return { ...fixture, find };
}

async function writeNotes(vaultPath, folder, count, contents) {
  await mkdir(join(vaultPath, folder), { recursive: true });
  await Promise.all(Array.from({ length: count }, (_, i) => writeFile(join(vaultPath, folder, `note_${i}.md`), contents, "utf8")));
}

test("find_notes names the entry limit and searches a folder that fits inside it", async (t) => {
  const { vaultPath, find } = await findNotesIn(t, { MCP_MAX_SCAN_ENTRIES: "40" });
  await writeNotes(vaultPath, "Bulk", 60, "bulk\n");
  await writeNotes(vaultPath, "Small/Nested", 1, "limit_token\n");

  const { error } = await find({ query: "limit_token" });
  assert.equal(error.code, "SCAN_LIMIT");
  assert.match(error.detail, /more than 40 folders and notes; pass a smaller folder, or raise MCP_MAX_SCAN_ENTRIES/);
  assert.deepEqual(await find({ query: "limit_token", folder: "Small" }), { paths: ["Small/Nested/note_0.md"] });
});

test("find_notes default entry limit covers a vault above the old 10,000 limit", { timeout: 60_000, skip: skipInStandaloneRun }, async (t) => {
  const { vaultPath, find } = await findNotesIn(t);
  for (let i = 0; i < 11; i += 1) await writeNotes(vaultPath, `Bulk${i}`, 1000, "bulk\n");
  await writeNotes(vaultPath, "Small", 1, "limit_token\n");

  assert.deepEqual(await find({ query: "limit_token" }), { paths: ["Small/note_0.md"] });
});

test("find_notes counts folders and notes, and allows exactly the entry limit", async (t) => {
  const { vaultPath, find } = await findNotesIn(t, { MCP_MAX_SCAN_ENTRIES: "3" });
  await writeNotes(vaultPath, "Edge/One", 2, "limit_token\n");
  assert.equal((await find({ query: "limit_token", folder: "Edge" })).paths?.length, 2);

  await mkdir(join(vaultPath, "Edge", "Empty"));
  assert.equal((await find({ query: "limit_token", folder: "Edge" })).error?.code, "SCAN_LIMIT");
});

test("find_notes allows exactly the byte limit", async (t) => {
  const { vaultPath, find } = await findNotesIn(t, { MCP_MAX_SCAN_BYTES: "24" });
  await writeNotes(vaultPath, "Edge", 2, "limit_token\n");
  assert.equal((await find({ query: "limit_token", folder: "Edge" })).paths?.length, 2);

  await writeFile(join(vaultPath, "Edge", "extra.md"), "x", "utf8");
  assert.equal((await find({ query: "limit_token", folder: "Edge" })).error?.code, "SCAN_LIMIT");
});

test("find_notes does not hold every matching note in memory", { timeout: 60_000, skip: skipInStandaloneRun }, async (t) => {
  const { vaultPath, find } = await findNotesIn(t, { NODE_OPTIONS: "--max-old-space-size=100" });
  await writeNotes(vaultPath, "Large", 200, `heap_token ${"x".repeat(1024 * 1024)}`);

  assert.equal((await find({ query: "heap_token" })).paths?.length, 5);
});

test("find_notes says a folder could not be read", { skip: process.getuid?.() === 0 && "root ignores folder permissions" }, async (t) => {
  const { vaultPath, find } = await findNotesIn(t);
  await writeNotes(vaultPath, "Locked/Sub", 1, "limit_token\n");
  const locked = join(vaultPath, "Locked");
  await chmod(locked, 0o000);

  try {
    for (const args of [{}, { folder: "Locked" }, { folder: "Locked/Sub" }]) {
      assert.deepEqual((await find({ query: "limit_token", ...args })).error, {
        code: "READ_FAILED", detail: "a vault folder in this search could not be read",
      }, JSON.stringify(args));
    }
  } finally {
    await chmod(locked, 0o755);
  }
});

test("find_notes says a note could not be inspected or read", { skip: process.getuid?.() === 0 && "root ignores file permissions" }, async (t) => {
  const { vaultPath, find } = await findNotesIn(t);
  await writeNotes(vaultPath, "Locked", 1, "limit_token\n");
  const folder = join(vaultPath, "Locked");
  const note = join(folder, "note_0.md");
  for (const [path, mode, restored, detail] of [
    [folder, 0o444, 0o755, "a note in this search could not be inspected"],
    [note, 0o000, 0o644, "a note in this search could not be read"],
  ]) {
    await chmod(path, mode);
    try {
      assert.deepEqual((await find({ query: "limit_token" })).error, { code: "READ_FAILED", detail });
    } finally {
      await chmod(path, restored);
    }
  }
});

test("find_notes applies MCP_MAX_SCAN_BYTES to the total size of many notes", async (t) => {
  const { vaultPath, find } = await findNotesIn(t, { MCP_MAX_SCAN_BYTES: "20000" });
  await writeNotes(vaultPath, "Bulk", 40, "x".repeat(1000));
  await writeNotes(vaultPath, "Small", 1, "limit_token\n");

  const { error } = await find({ query: "limit_token" });
  assert.equal(error.code, "SCAN_LIMIT");
  assert.match(error.detail, /exceeds 20000 bytes of notes; .*MCP_MAX_SCAN_BYTES/);
  assert.deepEqual(await find({ query: "limit_token", folder: "Small" }), { paths: ["Small/note_0.md"] });
});

test("find_notes folder excludes sibling folders, including ones sharing its prefix", async (t) => {
  const { vaultPath, find } = await findNotesIn(t);
  for (const folder of ["Scope", "Scope/Deep", "Scope Other", "Elsewhere"]) await writeNotes(vaultPath, folder, 1, "scope_token\n");

  assert.equal((await find({ query: "scope_token" })).paths.length, 4);
  assert.deepEqual(await find({ query: "scope_token", folder: "Scope" }), { paths: ["Scope/Deep/note_0.md", "Scope/note_0.md"] });
  assert.deepEqual(await find({ query: "scope_token", folder: "Scope/Deep" }), { paths: ["Scope/Deep/note_0.md"] });
});

test("find_notes folder cannot leave the vault or reach folders the search skips", async (t) => {
  const { root, vaultPath, find } = await findNotesIn(t);
  await writeNotes(root, "outside", 1, "secret_token\n");
  await writeNotes(vaultPath, ".trash", 1, "secret_token\n");
  await writeNotes(vaultPath, "Code/node_modules/pkg", 1, "secret_token\n");
  await writeNotes(vaultPath, "Real/Deep", 1, "secret_token\n");
  await symlink(join(root, "outside"), join(vaultPath, "Escape"));
  await symlink(join(vaultPath, "Real"), join(vaultPath, "Alias"));
  await writeFile(join(vaultPath, "Plain.md"), "secret_token\n", "utf8");

  for (const folder of ["..", "../outside", "Real/../../outside", join(root, "outside"), "Real\\Deep", " "]) {
    assert.equal((await find({ query: "secret_token", folder })).error?.code, "INVALID_INPUT", folder);
  }
  for (const [reason, folders] of [
    ["folder is not a regular vault folder", ["Escape", "Alias", "Alias/Deep", "Plain.md"]],
    ["folder is one that search always skips", [".trash", "Code/node_modules", "Code/node_modules/pkg"]],
    ["folder does not exist in the vault", ["Missing", "Real/Missing"]],
  ]) {
    for (const folder of folders) {
      const { error } = await find({ query: "secret_token", folder });
      assert.deepEqual(error, { code: "PATH_INVALID", detail: reason }, folder);
    }
  }
});

test("stdio rejects malformed and out-of-range scan limits", { timeout: 60_000 }, async (t) => {
  const { root, configPath } = await createFixtureVault();
  const children = [];
  t.after(async () => {
    for (const child of children) await stopChild(child);
    await rm(root, { recursive: true, force: true });
  });
  for (const [name, tooLarge] of [["MCP_MAX_SCAN_ENTRIES", "1000001"], ["MCP_MAX_SCAN_BYTES", "4294967297"]]) {
    for (const [value, message] of [["10k", "must be an integer"], ["0", "is outside its allowed range"], [tooLarge, "is outside its allowed range"]]) {
      const server = startStdioServer(configPath, { [name]: value });
      children.push(server.child);
      const [code] = await closeWithin(server.child, 5_000, `${name}=${value}`);
      assert.notEqual(code, 0, `${name}=${value}`);
      assert.match(server.stderr(), new RegExp(`${name} ${message}`), `${name}=${value}`);
    }
  }
});

test("stdio writes fail with a structured configuration error when daily_path is missing or invalid", async (t) => {
  for (const scenario of [
    { name: "missing", replace: "", requestId: "missing-daily-path" },
    { name: "invalid", replace: "daily_path: ../Outside/\n", requestId: "invalid-daily-path" },
  ]) {
    await t.test(scenario.name, async () => {
      const { root, vaultPath, configPath } = await createFixtureVault();
      const config = await readFile(configPath, "utf8");
      await writeFile(configPath, config.replace(/^daily_path:.*\n/m, scenario.replace), "utf8");
      const server = startStdioServer(configPath);
      try {
        await server.request({
          jsonrpc: "2.0", id: 1, method: "initialize",
          params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "test", version: "1.0" } },
        }, 1);
        server.notification({ jsonrpc: "2.0", method: "notifications/initialized" });
        const response = await server.request({
          jsonrpc: "2.0", id: 2, method: "tools/call",
          params: {
            name: "obsidian_daily_append",
            arguments: {
              content: "Must not use a fallback",
              date: "2026-09-26",
              request_id: scenario.requestId,
              idempotency_key: `${scenario.name}-daily-key`,
            },
          },
        }, 2);

        assert.equal(response.result.isError, true);
        const outcome = JSON.parse(response.result.content[0].text);
        assert.equal(outcome.code, "CONFIG_INVALID");
        assertFailedWriteEnvelope(outcome, "CONFIG_INVALID");
        assert.equal(outcome.request_id, scenario.requestId);
        assert.equal(outcome.idempotency_key, `${scenario.name}-daily-key`);
        assert.equal(outcome.path, "");
        assert.deepEqual(outcome.affected_paths, []);
        await assert.rejects(readFile(join(vaultPath, "Daily", "2026-09-26.md"), "utf8"));
      } finally {
        await stopChild(server.child);
        await rm(root, { recursive: true, force: true });
      }
    });
  }
});

test("stdio server rejects path traversal escape attempts", async (t) => {
  const { root, vaultPath, configPath } = await createFixtureVault();
  const server = startStdioServer(configPath);

  t.after(async () => {
    await stopChild(server.child);
    await rm(root, { recursive: true, force: true });
  });

  await server.request({
    jsonrpc: "2.0",
    id: 1,
    method: "initialize",
    params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "test", version: "1.0" } },
  }, 1);
  server.notification({ jsonrpc: "2.0", method: "notifications/initialized" });

  const missingFolderResponse = await server.request({
    jsonrpc: "2.0", id: 2, method: "tools/call",
    params: {
      name: "obsidian_keeper_save",
      arguments: { title: "Missing Folder", body: "must be rejected", resolved: true, idempotency_key: "missing-folder" },
    },
  }, 2);
  const missingFolderError = JSON.parse(missingFolderResponse.result.content[0].text);
  assert.equal(missingFolderError.code, "INVALID_INPUT");

  const absoluteFolderResponse = await server.request({
    jsonrpc: "2.0", id: 3, method: "tools/call",
    params: {
      name: "obsidian_keeper_save",
      arguments: { title: "Absolute Folder", body: "must be rejected", resolved: true, folder_hint: "/Inbox", idempotency_key: "absolute-folder" },
    },
  }, 3);
  const absoluteFolderError = JSON.parse(absoluteFolderResponse.result.content[0].text);
  assert.equal(absoluteFolderError.code, "PATH_INVALID");

  const traversalResponse = await server.request({
    jsonrpc: "2.0",
    id: 4,
    method: "tools/call",
    params: {
      name: "obsidian_keeper_save",
      arguments: { title: "Bad Note", body: "Escaping", resolved: true, folder_hint: "../../outside", idempotency_key: "traversal-1" },
    },
  }, 4);

  assert.equal(traversalResponse.result.isError, true);
  const error = JSON.parse(traversalResponse.result.content[0].text);
  assert.equal(error.code, "PATH_INVALID");
  assertFailedWriteEnvelope(error, "PATH_INVALID");
  assert.equal(error.idempotency_key, "traversal-1");
});

test("stdio keeper save exposes the folder field in its advertised surface and accepts a target alias", async (t) => {
  const { root, vaultPath, configPath } = await createFixtureVault();
  const server = startStdioServer(configPath);

  t.after(async () => {
    await stopChild(server.child);
    await rm(root, { recursive: true, force: true });
  });

  await server.request({
    jsonrpc: "2.0", id: 1, method: "initialize",
    params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "test", version: "1.0" } },
  }, 1);
  server.notification({ jsonrpc: "2.0", method: "notifications/initialized" });

  const tools = await server.request({ jsonrpc: "2.0", id: 2, method: "tools/list", params: {} }, 2);
  const keeperTool = tools.result.tools.find((tool) => tool.name === "obsidian_keeper_save");
  assert.match(keeperTool.description, /folder_hint/);
  assert.match(keeperTool.description, /`target` is an accepted alias/);
  assert.match(keeperTool.description, /`title`, `body`, `folder_hint`, `resolved=true`/);
  assert.ok(keeperTool.inputSchema.properties.folder_hint, "folder_hint must stay in the advertised schema");
  assert.ok(keeperTool.inputSchema.properties.target, "target alias must be in the advertised schema");

  const aliasSave = await server.request({
    jsonrpc: "2.0", id: 3, method: "tools/call",
    params: { name: "obsidian_keeper_save", arguments: { title: "Alias Save", body: "via target", resolved: true, target: "Inbox", idempotency_key: "target-alias" } },
  }, 3);
  assert.equal(aliasSave.result.isError, false);
  assert.equal(aliasSave.result.structuredContent.status, "committed");
  assert.match(await readFile(join(vaultPath, "Inbox", "Alias Save.md"), "utf8"), /via target/);

  const explicitFalse = await server.request({
    jsonrpc: "2.0", id: 4, method: "tools/call",
    params: { name: "obsidian_keeper_save", arguments: { title: "Explicit False", body: "must be rejected", resolved: false, folder_hint: "Inbox" } },
  }, 4);
  const explicitFalseOutcome = JSON.parse(explicitFalse.result.content[0].text);
  assert.equal(explicitFalse.result.isError, true);
  assert.equal(explicitFalseOutcome.code, "INVALID_INPUT");
  assert.match(explicitFalseOutcome.detail, /resolved.*must be exactly true/);
  await assert.rejects(access(join(vaultPath, "Inbox", "Explicit False.md")));

  const missingFolder = await server.request({
    jsonrpc: "2.0", id: 5, method: "tools/call",
    params: { name: "obsidian_keeper_save", arguments: { title: "Missing Folder Field", body: "must be rejected", resolved: true, idempotency_key: "missing-folder-field" } },
  }, 5);
  const missingFolderOutcome = JSON.parse(missingFolder.result.content[0].text);
  assert.equal(missingFolder.result.isError, true);
  assert.equal(missingFolderOutcome.code, "INVALID_INPUT");
  assert.match(missingFolderOutcome.detail, /folder_hint/);
  await assert.rejects(access(join(vaultPath, "Inbox", "Missing Folder Field.md")));
});

test("stdio preserves recoverable partial keeper outcomes", async (t) => {
  const { root, vaultPath, configPath } = await createFixtureVault();
  await mkdir(join(vaultPath, "Blocked", "INDEX.md"), { recursive: true });
  const server = startStdioServer(configPath);
  t.after(async () => {
    await stopChild(server.child);
    await rm(root, { recursive: true, force: true });
  });

  await server.request({
    jsonrpc: "2.0", id: 1, method: "initialize",
    params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "test", version: "1.0" } },
  }, 1);
  server.notification({ jsonrpc: "2.0", method: "notifications/initialized" });
  const response = await server.request({
    jsonrpc: "2.0", id: 2, method: "tools/call",
    params: {
      name: "obsidian_keeper_save",
      arguments: { title: "Needs Recovery", body: "Written before INDEX failure", resolved: true, folder_hint: "Blocked", idempotency_key: "partial-1" },
    },
  }, 2);
  assert.equal(response.result.isError, true);
  const outcome = JSON.parse(response.result.content[0].text);
  assert.equal(outcome.status, "partial");
  assert.equal(outcome.code, "PARTIAL");
  assert.equal(outcome.recovery.required, true);
  assert.equal(outcome.retryable, true);
  assert.deepEqual(outcome.affected_paths, ["Blocked/Needs Recovery.md", "Blocked/INDEX.md"]);
  assert.match(await readFile(join(vaultPath, "Blocked", "Needs Recovery.md"), "utf8"), /Written before INDEX failure/);
});

test("stdio recovers an insert when the keeper dies after writing the note", async (t) => {
  const { root, vaultPath, configPath } = await createFixtureVault();
  const crashServer = startStdioServer(configPath, { KEEPER_FAULT_INJECT: "after_note", KEEPER_FAULT_MODE: "crash" });
  let recoveryServer;
  t.after(async () => {
    for (const server of [crashServer, recoveryServer]) {
      if (server) await stopChild(server.child);
    }
    await rm(root, { recursive: true, force: true });
  });

  await crashServer.request({
    jsonrpc: "2.0", id: 1, method: "initialize",
    params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "test", version: "1.0" } },
  }, 1);
  crashServer.notification({ jsonrpc: "2.0", method: "notifications/initialized" });
  const crashed = await crashServer.request({
    jsonrpc: "2.0", id: 2, method: "tools/call",
    params: {
      name: "obsidian_keeper_save",
      arguments: { title: "Crash Recovery", body: "Written before keeper death", resolved: true, folder_hint: "Inbox", idempotency_key: "crash-insert-1", request_id: "crash-insert-request" },
    },
  }, 2);
  const crashedOutcome = JSON.parse(crashed.result.content[0].text);
  assert.equal(crashed.result.isError, true);
  assert.equal(crashedOutcome.code, "KEEPER_PROTOCOL_ERROR");
  assert.equal(crashedOutcome.status, "partial");
  assert.equal(crashedOutcome.recovery.required, true);
  assert.equal(crashedOutcome.retryable, true);
  // The keeper died after the note: its progress markers still name what is left.
  assert.match(crashedOutcome.warnings.join(" "), /exited without a result after the note was written to Inbox\/Crash Recovery\.md; unfinished: INDEX and idempotency record/);
  assert.match(crashedOutcome.recovery.action, /^do not rewrite the note; retry with the same idempotency_key to finish INDEX/);
  assert.match(await readFile(join(vaultPath, "Inbox", "Crash Recovery.md"), "utf8"), /Written before keeper death/);

  crashServer.child.stdin.end();
  assert.deepEqual(await closeWithin(crashServer.child, 5_000, "crashed-keeper server after EOF"), [0, null]);
  recoveryServer = startStdioServer(configPath);
  await recoveryServer.request({
    jsonrpc: "2.0", id: 3, method: "initialize",
    params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "test", version: "1.0" } },
  }, 3);
  recoveryServer.notification({ jsonrpc: "2.0", method: "notifications/initialized" });
  const recovered = await recoveryServer.request({
    jsonrpc: "2.0", id: 4, method: "tools/call",
    params: {
      name: "obsidian_keeper_save",
      arguments: { title: "Crash Recovery", body: "Written before keeper death", resolved: true, folder_hint: "Inbox", idempotency_key: "crash-insert-1", request_id: "crash-insert-retry" },
    },
  }, 4);
  assert.equal(recovered.result.isError, false);
  assert.equal(recovered.result.structuredContent.status, "committed");
  assert.match(await readFile(join(vaultPath, "Inbox", "INDEX.md"), "utf8"), /Crash Recovery/);
});

test("stdio recovers an append when the keeper dies after writing the section", async (t) => {
  const { root, vaultPath, configPath } = await createFixtureVault();
  const crashServer = startStdioServer(configPath, { KEEPER_FAULT_INJECT: "after_append", KEEPER_FAULT_MODE: "crash" });
  let recoveryServer;
  t.after(async () => {
    for (const server of [crashServer, recoveryServer]) {
      if (server) await stopChild(server.child);
    }
    await rm(root, { recursive: true, force: true });
  });

  await crashServer.request({
    jsonrpc: "2.0", id: 1, method: "initialize",
    params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "test", version: "1.0" } },
  }, 1);
  crashServer.notification({ jsonrpc: "2.0", method: "notifications/initialized" });
  const crashed = await crashServer.request({
    jsonrpc: "2.0", id: 2, method: "tools/call",
    params: {
      name: "obsidian_daily_append",
      arguments: { content: "Append written before keeper death", section: "## Crash Append", date: "2026-09-23", idempotency_key: "crash-append-1", request_id: "crash-append-request" },
    },
  }, 2);
  const crashedOutcome = JSON.parse(crashed.result.content[0].text);
  assert.equal(crashed.result.isError, true);
  assert.equal(crashedOutcome.code, "KEEPER_PROTOCOL_ERROR");
  assert.equal(crashedOutcome.status, "partial");
  assert.equal(crashedOutcome.recovery.required, true);
  assert.equal(crashedOutcome.retryable, true);

  crashServer.child.stdin.end();
  assert.deepEqual(await closeWithin(crashServer.child, 5_000, "crashed-keeper server after EOF"), [0, null]);
  recoveryServer = startStdioServer(configPath);
  await recoveryServer.request({
    jsonrpc: "2.0", id: 3, method: "initialize",
    params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "test", version: "1.0" } },
  }, 3);
  recoveryServer.notification({ jsonrpc: "2.0", method: "notifications/initialized" });
  const recovered = await recoveryServer.request({
    jsonrpc: "2.0", id: 4, method: "tools/call",
    params: {
      name: "obsidian_daily_append",
      arguments: { content: "Append written before keeper death", section: "## Crash Append", date: "2026-09-23", idempotency_key: "crash-append-1", request_id: "crash-append-retry" },
    },
  }, 4);
  assert.equal(recovered.result.isError, false);
  assert.equal(recovered.result.structuredContent.status, "skipped");
  const note = await readFile(join(vaultPath, "Daily", "2026-09-23.md"), "utf8");
  assert.equal(note.match(/^## Crash Append$/gm)?.length, 1);
});

test("stdio does not skip a pending append that matches content from another key", async (t) => {
  const { root, vaultPath, configPath } = await createFixtureVault();
  const firstServer = startStdioServer(configPath);
  let crashServer;
  let recoveryServer;
  t.after(async () => {
    for (const server of [firstServer, crashServer, recoveryServer]) {
      if (server) await stopChild(server.child);
    }
    await rm(root, { recursive: true, force: true });
  });

  await firstServer.request({
    jsonrpc: "2.0", id: 1, method: "initialize",
    params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "test", version: "1.0" } },
  }, 1);
  firstServer.notification({ jsonrpc: "2.0", method: "notifications/initialized" });
  const first = await firstServer.request({
    jsonrpc: "2.0", id: 2, method: "tools/call",
    params: {
      name: "obsidian_daily_append",
      arguments: { content: "Same content", section: "## Same Section", date: "2026-09-23", idempotency_key: "other-key", request_id: "other-request" },
    },
  }, 2);
  assert.equal(first.result.isError, false);
  assert.equal(first.result.structuredContent.status, "committed");
  firstServer.child.stdin.end();
  assert.deepEqual(await closeWithin(firstServer.child, 5_000, "first server after EOF"), [0, null]);

  crashServer = startStdioServer(configPath, { KEEPER_FAULT_INJECT: "before_append", KEEPER_FAULT_MODE: "crash" });
  await crashServer.request({
    jsonrpc: "2.0", id: 3, method: "initialize",
    params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "test", version: "1.0" } },
  }, 3);
  crashServer.notification({ jsonrpc: "2.0", method: "notifications/initialized" });
  const crashed = await crashServer.request({
    jsonrpc: "2.0", id: 4, method: "tools/call",
    params: {
      name: "obsidian_daily_append",
      arguments: { content: "Same content", section: "## Same Section", date: "2026-09-23", idempotency_key: "new-key", request_id: "new-request" },
    },
  }, 4);
  assert.equal(crashed.result.isError, true);
  assert.equal(JSON.parse(crashed.result.content[0].text).status, "partial");
  crashServer.child.stdin.end();
  assert.deepEqual(await closeWithin(crashServer.child, 5_000, "crashed-keeper server after EOF"), [0, null]);

  recoveryServer = startStdioServer(configPath);
  await recoveryServer.request({
    jsonrpc: "2.0", id: 5, method: "initialize",
    params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "test", version: "1.0" } },
  }, 5);
  recoveryServer.notification({ jsonrpc: "2.0", method: "notifications/initialized" });
  const recovered = await recoveryServer.request({
    jsonrpc: "2.0", id: 6, method: "tools/call",
    params: {
      name: "obsidian_daily_append",
      arguments: { content: "Same content", section: "## Same Section", date: "2026-09-23", idempotency_key: "new-key", request_id: "new-retry" },
    },
  }, 6);
  assert.equal(recovered.result.isError, false);
  assert.equal(recovered.result.structuredContent.status, "committed");
  const note = await readFile(join(vaultPath, "Daily", "2026-09-23.md"), "utf8");
  assert.equal(note.match(/^## Same Section$/gm)?.length, 2);
});

test("stdio timeout and cancellation never report false write success and keep same-key retry safe", async (t) => {
  const { root, vaultPath, configPath } = await createFixtureVault();
  const server = startStdioServer(configPath, { MCP_KEEPER_SAVE_TIMEOUT_MS: "1000" });
  const retryServer = startStdioServer(configPath, { MCP_KEEPER_SAVE_TIMEOUT_MS: "5000" });
  let holder;
  t.after(async () => {
    if (holder) await stopChild(holder.child, { graceful: (c) => c.kill("SIGKILL"), waitMs: 500 });
    await Promise.all([stopChild(server.child), stopChild(retryServer.child)]);
    await rm(root, { recursive: true, force: true });
  });

  for (const client of [server, retryServer]) {
    await client.request({
      jsonrpc: "2.0", id: 1, method: "initialize",
      params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "test", version: "1.0" } },
    }, 1);
    client.notification({ jsonrpc: "2.0", method: "notifications/initialized" });
  }

  holder = await holdKeeperLock(vaultPath, root, "timeout");
  const timedOut = await server.request({
    jsonrpc: "2.0", id: 2, method: "tools/call",
    params: {
      name: "obsidian_keeper_save",
      arguments: { title: "Timed Out", body: "Timeout body", resolved: true, folder_hint: "Inbox", idempotency_key: "timeout-1", request_id: "timeout-request" },
    },
  }, 2);
  assert.equal(timedOut.result.isError, true);
  const timeoutOutcome = JSON.parse(timedOut.result.content[0].text);
  assert.equal(timeoutOutcome.code, "SUBPROCESS_TIMEOUT");
  assert.equal(timeoutOutcome.status, "partial");
  assert.equal(timeoutOutcome.recovery.required, true);
  assert.equal(timeoutOutcome.retryable, true);
  assert.deepEqual(timeoutOutcome.affected_paths, ["Inbox/Timed Out.md", "Inbox/INDEX.md"]);
  await holder.release();

  const timeoutRetry = await retryServer.request({
    jsonrpc: "2.0", id: 5, method: "tools/call",
    params: {
      name: "obsidian_keeper_save",
      arguments: { title: "Timed Out", body: "Timeout body", resolved: true, folder_hint: "Inbox", idempotency_key: "timeout-1", request_id: "timeout-retry" },
    },
  }, 5);
  assert.equal(timeoutRetry.result.isError, false, JSON.stringify(timeoutRetry.result.structuredContent));
  assert.equal(timeoutRetry.result.structuredContent.status, "committed");

  holder = await holdKeeperLock(vaultPath, root, "timeout-keyless");
  const keylessTimedOut = await server.request({
    jsonrpc: "2.0", id: 6, method: "tools/call",
    params: {
      name: "obsidian_keeper_save",
      arguments: { title: "Keyless Timeout", body: "Keyless timeout body", resolved: true, folder_hint: "Inbox", request_id: "keyless-timeout" },
    },
  }, 6);
  assert.equal(keylessTimedOut.result.isError, true);
  const keylessTimeoutOutcome = JSON.parse(keylessTimedOut.result.content[0].text);
  assert.equal(keylessTimeoutOutcome.code, "SUBPROCESS_TIMEOUT");
  assert.equal(keylessTimeoutOutcome.retryable, false);
  assert.equal(keylessTimeoutOutcome.recovery.required, false);
  assert.equal(keylessTimeoutOutcome.recovery.action, "");
  assert.match(keylessTimeoutOutcome.warnings.join(" "), /may have committed/);
  await holder.release();

  holder = await holdKeeperLock(vaultPath, root, "cancel");
  const cancelled = server.request({
    jsonrpc: "2.0", id: 3, method: "tools/call",
    params: {
      name: "obsidian_keeper_save",
      arguments: { title: "Cancelled", body: "Cancellation body", resolved: true, folder_hint: "Inbox", idempotency_key: "cancel-1", request_id: "cancel-request" },
    },
  }, 3);
  const cancelledHandled = cancelled.catch(() => {});
  await new Promise((resolveWait) => setTimeout(resolveWait, 100));
  server.notification({ jsonrpc: "2.0", method: "notifications/cancelled", params: { requestId: 3, reason: "test" } });
  await new Promise((resolveWait) => setTimeout(resolveWait, 150));
  await holder.release();
  await assert.rejects(access(join(vaultPath, "Inbox", "Cancelled.md")));

  const retried = await retryServer.request({
    jsonrpc: "2.0", id: 4, method: "tools/call",
    params: {
      name: "obsidian_keeper_save",
      arguments: { title: "Cancelled", body: "Cancellation body", resolved: true, folder_hint: "Inbox", idempotency_key: "cancel-1", request_id: "cancel-retry" },
    },
  }, 4);
  assert.equal(retried.result.isError, false, JSON.stringify(retried.result.structuredContent));
  assert.equal(retried.result.structuredContent.status, "committed");
  assert.match(await readFile(join(vaultPath, "Inbox", "Cancelled.md"), "utf8"), /Cancellation body/);
  await cancelledHandled;

  holder = await holdKeeperLock(vaultPath, root, "cancel-timeout");
  const timedOutAgain = await server.request({
    jsonrpc: "2.0", id: 7, method: "tools/call",
    params: {
      name: "obsidian_keeper_save",
      arguments: { title: "Timed Out Again", body: "Timeout body", resolved: true, folder_hint: "Inbox", idempotency_key: "timeout-2", request_id: "timeout-request-2" },
    },
  }, 7);
  assert.equal(timedOutAgain.result.isError, true);
  assert.equal(JSON.parse(timedOutAgain.result.content[0].text).code, "SUBPROCESS_TIMEOUT");
  await holder.release();
  const timeoutRetryAgain = await retryServer.request({
    jsonrpc: "2.0", id: 8, method: "tools/call",
    params: {
      name: "obsidian_keeper_save",
      arguments: { title: "Timed Out Again", body: "Timeout body", resolved: true, folder_hint: "Inbox", idempotency_key: "timeout-2", request_id: "timeout-retry-2" },
    },
  }, 8);
  assert.equal(timeoutRetryAgain.result.isError, false, JSON.stringify(timeoutRetryAgain.result.structuredContent));
  assert.equal(timeoutRetryAgain.result.structuredContent.status, "committed");

  const sameProcessRecovery = await server.request({
    jsonrpc: "2.0", id: 9, method: "tools/call",
    params: {
      name: "obsidian_find_notes",
      arguments: { query: "Timed Out" },
    },
  }, 9);
  assert.equal(sameProcessRecovery.result.isError, false, JSON.stringify(sameProcessRecovery.result.structuredContent));
  assert.match(sameProcessRecovery.result.content[0].text, /Timed Out\.md/);
});

// A keeper hung inside its lock leaves that vault's lock to the stale reaper
// (two seconds), so each hung-keeper case gets a vault of its own, and the
// caps leave room for a loaded machine to reach the step under test.
async function hungKeeperSave(t, { fault, title, idempotencyKey, env = {}, waitMs = 30_000, extraArgs = {} }) {
  const fixture = await createFixtureVault();
  const server = startStdioServer(fixture.configPath, { KEEPER_FAULT_INJECT: fault, KEEPER_FAULT_MODE: "hang", MCP_KEEPER_SAVE_TIMEOUT_MS: "4000", ...env });
  t.after(async () => {
    await stopChild(server.child);
    await rm(fixture.root, { recursive: true, force: true });
  });
  await server.request({
    jsonrpc: "2.0", id: 1, method: "initialize",
    params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "test", version: "1.0" } },
  }, 1);
  server.notification({ jsonrpc: "2.0", method: "notifications/initialized" });
  const started = Date.now();
  const response = await server.request({
    jsonrpc: "2.0", id: 2, method: "tools/call",
    params: {
      name: "obsidian_keeper_save",
      arguments: { title, body: `${title} body`, resolved: true, folder_hint: "Inbox", request_id: `${title.replace(/ /g, "-")}-request`, ...(idempotencyKey ? { idempotency_key: idempotencyKey } : {}), ...extraArgs },
    },
  }, 2, waitMs);
  const elapsed = Date.now() - started;
  assert.equal(response.result.isError, true);
  return { fixture, server, response, elapsed, outcome: JSON.parse(response.result.content[0].text) };
}

test("a timed-out keeper save with session_link_date still names the daily note in affected_paths (#162)", { timeout: 60_000 }, async (t) => {
  const { outcome } = await hungKeeperSave(t, {
    fault: "after_note", title: "Linked Hang", idempotencyKey: "linked-hang-1", extraArgs: { session_link_date: "2026-10-08" },
  });
  assert.ok(outcome.affected_paths.includes("Daily/2026-10-08.md"), JSON.stringify(outcome.affected_paths));
});

test("a keyless keeper save that times out after the note is written returns the keeper's warnings", { timeout: 60_000 }, async (t) => {
  const { outcome } = await hungKeeperSave(t, {
    fault: "after_note", title: "Tagged Hang", extraArgs: { tags: ["ignored"], body: "---\ntags: [own]\n---\n\nBody" },
  });
  assert.equal(outcome.code, "SUBPROCESS_TIMEOUT");
  assert.ok(outcome.warnings.includes("tags ignored: the note body already sets tags"), JSON.stringify(outcome.warnings));
});

test("a daily append that crashes after a failed lock release returns the manual cleanup warning", { timeout: 30_000 }, async (t) => {
  const { root, vaultPath, configPath } = await createFixtureVault();
  const server = startStdioServer(configPath, { KEEPER_FAULT_INJECT: "after_append", KEEPER_FAULT_MODE: "crash", KEEPER_TEST_LOCK_RELEASE_FAIL: "1" });
  t.after(async () => {
    await stopChild(server.child);
    await rm(root, { recursive: true, force: true });
  });
  await server.request({
    jsonrpc: "2.0", id: 1, method: "initialize",
    params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "test", version: "1.0" } },
  }, 1);
  server.notification({ jsonrpc: "2.0", method: "notifications/initialized" });
  const response = await server.request({
    jsonrpc: "2.0", id: 2, method: "tools/call",
    params: { name: "obsidian_daily_append", arguments: { content: "crashed append", section: "Log", date: "2026-01-02" } },
  }, 2);
  assert.equal(response.result.isError, true);
  assert.match(await readFile(join(vaultPath, "Daily", "2026-01-02.md"), "utf8"), /crashed append/);
  assert.deepEqual(JSON.parse(response.result.content[0].text).warnings, [
    "local write lock release failed; manual cleanup may be required",
    "keeper result was missing or invalid",
    "write may have committed; verify affected_paths before any manual retry",
  ]);
});

test("MCP_KEEPER_SAVE_TIMEOUT_MS is the cap a keeper save runs under", { timeout: 30_000 }, async (t) => {
  // The other two caps are far out of reach: a save that used either one
  // would outlast the 10 s wait and fail here.
  const { outcome, elapsed } = await hungKeeperSave(t, {
    fault: "after_note", title: "Capped Save", idempotencyKey: "capped-1", waitMs: 10_000,
    env: { MCP_KEEPER_SAVE_TIMEOUT_MS: "1500", MCP_DAILY_APPEND_TIMEOUT_MS: "60000", MCP_COMMIT_META_TIMEOUT_MS: "60000" },
  });
  assert.equal(outcome.code, "SUBPROCESS_TIMEOUT");
  assert.ok(elapsed >= 1_200 && elapsed <= 6_000, `keeper save stopped after ${elapsed} ms, not near its 1500 ms cap`);
});

test("stdio keeper save that times out after the note is written names the unfinished steps and the cap to raise", { timeout: 60_000 }, async (t) => {
  const { fixture, response, outcome } = await hungKeeperSave(t, { fault: "after_note", title: "Slow Index", idempotencyKey: "slow-index-1" });
  assert.equal(outcome.code, "SUBPROCESS_TIMEOUT");
  assert.equal(outcome.status, "partial");
  assert.equal(outcome.error_code, "SUBPROCESS_TIMEOUT");
  // Keyed: the same key recovers the written note, so the outcome stays
  // retryable, but only after the cap is raised.
  assert.equal(outcome.retryable, true);
  assert.equal(outcome.recovery.required, true);
  assert.equal(outcome.recovery.action, "do not rewrite the note; raise MCP_KEEPER_SAVE_TIMEOUT_MS, then retry with the same idempotency_key to finish INDEX and idempotency record (retry with the same idempotency_key)");
  assert.ok(outcome.warnings.includes("keeper write timed out after the note was written to Inbox/Slow Index.md; unfinished: INDEX and idempotency record (retry with the same idempotency_key)"), outcome.warnings.join(" | "));
  assert.ok(outcome.warnings.includes("raise MCP_KEEPER_SAVE_TIMEOUT_MS before retrying; the same cap would stop the retry at the same step"));
  assert.doesNotMatch(outcome.warnings.join(" "), /Session Link/);
  assert.deepEqual(outcome.affected_paths, ["Inbox/Slow Index.md", "Inbox/INDEX.md"]);
  assert.deepEqual(response.result.structuredContent, Object.fromEntries(Object.entries(outcome).filter(([key]) => !["code", "detail"].includes(key))));
  assert.match(await readFile(join(fixture.vaultPath, "Inbox", "Slow Index.md"), "utf8"), /Slow Index body/);

  // With the cap lifted, the same key finishes the INDEX step without a second note.
  const healthy = startStdioServer(fixture.configPath, { MCP_KEEPER_SAVE_TIMEOUT_MS: "25000" });
  t.after(() => stopChild(healthy.child));
  await healthy.request({
    jsonrpc: "2.0", id: 1, method: "initialize",
    params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "test", version: "1.0" } },
  }, 1);
  healthy.notification({ jsonrpc: "2.0", method: "notifications/initialized" });
  const finished = await healthy.request({
    jsonrpc: "2.0", id: 2, method: "tools/call",
    params: {
      name: "obsidian_keeper_save",
      arguments: { title: "Slow Index", body: "Slow Index body", resolved: true, folder_hint: "Inbox", idempotency_key: "slow-index-1", request_id: "slow-index-retry" },
    },
  }, 2, 30_000);
  assert.equal(finished.result.isError, false, finished.result.content[0].text);
  assert.equal(finished.result.structuredContent.status, "committed");
  assert.match(await readFile(join(fixture.vaultPath, "Inbox", "INDEX.md"), "utf8"), /\[\[(?:Inbox\/)?Slow Index\]\]/);
});

test("stdio keyless keeper save that times out after the note is written fails without advertising a retry", { timeout: 60_000 }, async (t) => {
  const { outcome } = await hungKeeperSave(t, { fault: "after_note", title: "Slow Keyless" });
  assert.equal(outcome.code, "SUBPROCESS_TIMEOUT");
  assert.equal(outcome.status, "failed");
  assert.equal(outcome.retryable, false);
  assert.equal(outcome.recovery.required, true);
  assert.equal(outcome.recovery.action, "do not rewrite the note; finish INDEX for Inbox/Slow Keyless.md manually");
  // Keyless: the idempotency record is a no-op, so it is not a pending step.
  assert.ok(outcome.warnings.includes("keeper write timed out after the note was written to Inbox/Slow Keyless.md; unfinished: INDEX"), outcome.warnings.join(" | "));
  assert.match(outcome.warnings.join(" "), /no idempotency key/);
});

test("stdio keyless keeper save stopped after INDEX says nothing known is unfinished", { timeout: 60_000 }, async (t) => {
  const { outcome } = await hungKeeperSave(t, { fault: "after_index", title: "Slow Keyless Index" });
  assert.equal(outcome.status, "failed");
  assert.equal(outcome.retryable, false);
  assert.equal(outcome.recovery.action, "do not rewrite the note; nothing known unfinished; verify Inbox/Slow Keyless Index.md and INDEX");
  assert.ok(outcome.warnings.includes("keeper write timed out after the note was written to Inbox/Slow Keyless Index.md; nothing known unfinished"), outcome.warnings.join(" | "));
});

test("stdio keeper save that times out after INDEX names the idempotency record as unfinished", { timeout: 60_000 }, async (t) => {
  const { fixture, outcome } = await hungKeeperSave(t, { fault: "after_index", title: "Slow Record", idempotencyKey: "slow-record-1" });
  assert.equal(outcome.code, "SUBPROCESS_TIMEOUT");
  assert.equal(outcome.status, "partial");
  assert.equal(outcome.retryable, true);
  assert.ok(outcome.warnings.includes("keeper write timed out after the note was written to Inbox/Slow Record.md; unfinished: idempotency record (retry with the same idempotency_key)"), outcome.warnings.join(" | "));
  assert.equal(outcome.recovery.action, "do not rewrite the note; raise MCP_KEEPER_SAVE_TIMEOUT_MS, then retry with the same idempotency_key to finish idempotency record (retry with the same idempotency_key)");
  assert.match(await readFile(join(fixture.vaultPath, "Inbox", "INDEX.md"), "utf8"), /\[\[(?:Inbox\/)?Slow Record\]\]/);
});

test("a keeper save cancelled after its note is written leaves one note that the same key completes", { timeout: 60_000 }, async (t) => {
  const fixture = await createFixtureVault();
  const hung = startStdioServer(fixture.configPath, { KEEPER_FAULT_INJECT: "after_note", KEEPER_FAULT_MODE: "hang", MCP_KEEPER_SAVE_TIMEOUT_MS: "60000" });
  t.after(async () => {
    await stopChild(hung.child);
    await rm(fixture.root, { recursive: true, force: true });
  });
  await hung.request({
    jsonrpc: "2.0", id: 1, method: "initialize",
    params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "test", version: "1.0" } },
  }, 1);
  hung.notification({ jsonrpc: "2.0", method: "notifications/initialized" });
  const pending = hung.request({
    jsonrpc: "2.0", id: 2, method: "tools/call",
    params: { name: "obsidian_keeper_save", arguments: { title: "Cancelled Late", body: "Cancelled late body", resolved: true, folder_hint: "Inbox", idempotency_key: "cancel-late-1", request_id: "cancel-late" } },
  }, 2, 60_000);
  pending.catch(() => {});
  // Wait until the note is on disk, then cancel while the keeper hangs before INDEX.
  await waitForPath(join(fixture.vaultPath, "Inbox", "Cancelled Late.md"));
  hung.notification({ jsonrpc: "2.0", method: "notifications/cancelled", params: { requestId: 2, reason: "test" } });
  hung.child.stdin.end();
  assert.deepEqual(await closeWithin(hung.child, 5_000, "cancelled-save server after EOF"), [0, null]);

  // MCP sends no response to a cancelled request, so the outcome is checked
  // through what a same-key retry finds: one note, completed, linked once.
  const retry = startStdioServer(fixture.configPath, { MCP_KEEPER_SAVE_TIMEOUT_MS: "25000" });
  t.after(() => stopChild(retry.child));
  await retry.request({
    jsonrpc: "2.0", id: 1, method: "initialize",
    params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "test", version: "1.0" } },
  }, 1);
  retry.notification({ jsonrpc: "2.0", method: "notifications/initialized" });
  const retried = await retry.request({
    jsonrpc: "2.0", id: 2, method: "tools/call",
    params: { name: "obsidian_keeper_save", arguments: { title: "Cancelled Late", body: "Cancelled late body", resolved: true, folder_hint: "Inbox", idempotency_key: "cancel-late-1", request_id: "cancel-late-retry" } },
  }, 2, 30_000);
  assert.equal(retried.result.isError, false, retried.result.content[0].text);
  assert.equal(retried.result.structuredContent.status, "committed");
  const inbox = (await readdir(join(fixture.vaultPath, "Inbox"))).filter((name) => name.startsWith("Cancelled Late"));
  assert.deepEqual(inbox, ["Cancelled Late.md"]);
  const index = await readFile(join(fixture.vaultPath, "Inbox", "INDEX.md"), "utf8");
  assert.equal(index.match(/Cancelled Late\]\]/g)?.length, 1, index);
});

test("stdio rejects malformed and out-of-range subprocess timeout settings", { timeout: 60_000 }, async (t) => {
  const { root, configPath } = await createFixtureVault();
  const children = [];
  t.after(async () => {
    for (const child of children) await stopChild(child);
    await rm(root, { recursive: true, force: true });
  });
  for (const name of ["MCP_KEEPER_SAVE_TIMEOUT_MS", "MCP_DAILY_APPEND_TIMEOUT_MS", "MCP_COMMIT_META_TIMEOUT_MS"]) {
    for (const [value, message] of [["5s", "must be an integer"], ["-1", "must be an integer"], ["99", "is outside its allowed range"], ["600001", "is outside its allowed range"]]) {
      const server = startStdioServer(configPath, { [name]: value });
      children.push(server.child);
      // An accepted value would leave the server waiting on stdin: fail, not hang.
      const [code] = await closeWithin(server.child, 5_000, `${name}=${value}`);
      assert.notEqual(code, 0, `${name}=${value}`);
      assert.match(server.stderr(), new RegExp(`${name} ${message}`), `${name}=${value}`);
    }
    for (const value of ["100", "600000"]) {
      const server = startStdioServer(configPath, { [name]: value });
      children.push(server.child);
      const response = await server.request({
        jsonrpc: "2.0", id: 1, method: "initialize",
        params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "test", version: "1.0" } },
      }, 1);
      assert.ok(response.result, `${name}=${value}`);
      server.child.stdin.end();
      assert.deepEqual(await closeWithin(server.child, 5_000, `${name}=${value} after EOF`), [0, null]);
    }
  }
});

test("MCP_DAILY_APPEND_TIMEOUT_MS caps daily appends independently of the other caps", { timeout: 60_000 }, async (t) => {
  const { root, vaultPath, configPath } = await createFixtureVault();
  // The other caps are far out of reach, so only the daily cap can end the append.
  const server = startStdioServer(configPath, { MCP_DAILY_APPEND_TIMEOUT_MS: "500", MCP_KEEPER_SAVE_TIMEOUT_MS: "60000", MCP_COMMIT_META_TIMEOUT_MS: "60000" });
  let holder;
  t.after(async () => {
    if (holder) await stopChild(holder.child, { graceful: (c) => c.kill("SIGKILL"), waitMs: 500 });
    await stopChild(server.child);
    await rm(root, { recursive: true, force: true });
  });
  await server.request({
    jsonrpc: "2.0", id: 1, method: "initialize",
    params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "test", version: "1.0" } },
  }, 1);
  server.notification({ jsonrpc: "2.0", method: "notifications/initialized" });

  holder = await holdKeeperLock(vaultPath, root, "daily-cap");
  const started = Date.now();
  const daily = await server.request({
    jsonrpc: "2.0", id: 2, method: "tools/call",
    params: { name: "obsidian_daily_append", arguments: { content: "Capped", date: "2026-09-24", idempotency_key: "daily-cap-1", request_id: "daily-cap" } },
  }, 2);
  assert.equal(JSON.parse(daily.result.content[0].text).code, "SUBPROCESS_TIMEOUT");
  assert.ok(Date.now() - started < 3_000, `daily append took ${Date.now() - started} ms, not near its 500 ms cap`);

  // The keeper-save cap is separate: a save started under the same held lock
  // waits it out and commits once the lock is released.
  const save = server.request({
    jsonrpc: "2.0", id: 3, method: "tools/call",
    params: { name: "obsidian_keeper_save", arguments: { title: "Waited", body: "Waited body", resolved: true, folder_hint: "Inbox", idempotency_key: "waited-1", request_id: "waited" } },
  }, 3, 30_000);
  await new Promise((resolveWait) => setTimeout(resolveWait, 1_000));
  await holder.release();
  const saved = await save;
  assert.equal(saved.result.isError, false, saved.result.content[0].text);
  assert.equal(saved.result.structuredContent.status, "committed");
});

test("HTTP warns at startup when any subprocess cap is not below the request timeout", { timeout: 60_000 }, async (t) => {
  const { root, configPath } = await createFixtureVault();
  const children = [];
  t.after(async () => {
    for (const child of children) await stopChild(child, { graceful: (c) => c.kill("SIGTERM") });
    await rm(root, { recursive: true, force: true });
  });
  // Every cap is checked, not only the keeper save.
  {
    const server = startHttpServer(configPath, { MCP_HTTP_REQUEST_TIMEOUT_MS: "8000" });
    children.push(server.child);
    await server.ready;
    assert.match(server.stderr(), /mcp-http-warning MCP_KEEPER_SAVE_TIMEOUT_MS \(25000\)/);
    assert.match(server.stderr(), /mcp-http-warning MCP_DAILY_APPEND_TIMEOUT_MS \(10000\)/);
    assert.doesNotMatch(server.stderr(), /mcp-http-warning MCP_COMMIT_META_TIMEOUT_MS/);
    server.child.kill("SIGTERM");
    assert.deepEqual(await closeWithin(server.child, 5_000, "http warning server after SIGTERM"), [0, null]);
  }
  for (const [env, warned] of [
    [{ MCP_HTTP_REQUEST_TIMEOUT_MS: "1000" }, true],
    // The termination grace counts: 29600 ms + 500 ms reaches a 30000 ms request.
    [{ MCP_HTTP_REQUEST_TIMEOUT_MS: "30000", MCP_KEEPER_SAVE_TIMEOUT_MS: "29600" }, true],
    [{ MCP_HTTP_REQUEST_TIMEOUT_MS: "30000", MCP_KEEPER_SAVE_TIMEOUT_MS: "29400" }, false],
    [{}, false],
  ]) {
    const server = startHttpServer(configPath, env);
    children.push(server.child);
    await server.ready;
    const warning = /mcp-http-warning MCP_KEEPER_SAVE_TIMEOUT_MS \(\d+\) plus the 500 ms termination grace is not below MCP_HTTP_REQUEST_TIMEOUT_MS/;
    if (warned) assert.match(server.stderr(), warning, JSON.stringify(env));
    else assert.doesNotMatch(server.stderr(), /mcp-http-warning/);
    server.child.kill("SIGTERM");
    assert.deepEqual(await closeWithin(server.child, 5_000, `http warning server (${JSON.stringify(env)}) after SIGTERM`), [0, null]);
  }
});

test("Streamable HTTP transport enforces scope gating on write tools", async (t) => {
  const { root, vaultPath, configPath } = await createFixtureVault();
  const server = startHttpServer(configPath);
  const url = await server.ready;

  t.after(async () => {
    await stopChild(server.child, { graceful: (c) => c.kill("SIGTERM") });
    await rm(root, { recursive: true, force: true });
  });

  const readOnlyToken = jwtToken({ scope: "vault:read repo:read" });
  const writeToken = jwtToken({ scope: "vault:read vault:write" });

  function headers(tokenStr, extra = {}) {
    return {
      Accept: "application/json, text/event-stream",
      Host: "127.0.0.1",
      Origin: "https://allowed.example",
      Authorization: `Bearer ${tokenStr}`,
      "Content-Type": "application/json",
      ...extra,
    };
  }

  const initRead = await fetch(`${url}/mcp`, {
    method: "POST",
    headers: headers(readOnlyToken),
    body: JSON.stringify({
      jsonrpc: "2.0",
      id: 1,
      method: "initialize",
      params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "test", version: "1.0" } },
    }),
  });
  assert.equal(initRead.status, 200);
  const readSessionId = initRead.headers.get("mcp-session-id");

  const listedReadTools = await fetch(`${url}/mcp`, {
    method: "POST",
    headers: headers(readOnlyToken, { "MCP-Protocol-Version": "2025-11-25", "Mcp-Session-Id": readSessionId }),
    body: JSON.stringify({ jsonrpc: "2.0", id: 10, method: "tools/list", params: {} }),
  });
  const readToolNames = (await listedReadTools.json()).result.tools.map((tool) => tool.name).sort();
  assert.deepEqual(readToolNames, ["obsidian_commit_meta", "obsidian_find_notes"]);

  const writeAttemptForbidden = await fetch(`${url}/mcp`, {
    method: "POST",
    headers: headers(readOnlyToken, { "MCP-Protocol-Version": "2025-11-25", "Mcp-Session-Id": readSessionId }),
    body: JSON.stringify({
      jsonrpc: "2.0",
      id: 2,
      method: "tools/call",
      params: { name: "obsidian_daily_append", arguments: { content: "Forbidden write", idempotency_key: "forbidden-1" } },
    }),
  });
  assert.equal(writeAttemptForbidden.status, 403);

  const initWrite = await fetch(`${url}/mcp`, {
    method: "POST",
    headers: headers(writeToken),
    body: JSON.stringify({
      jsonrpc: "2.0",
      id: 1,
      method: "initialize",
      params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "test", version: "1.0" } },
    }),
  });
  assert.equal(initWrite.status, 200);
  const writeSessionId = initWrite.headers.get("mcp-session-id");

  const listedWriteTools = await fetch(`${url}/mcp`, {
    method: "POST",
    headers: headers(writeToken, { "MCP-Protocol-Version": "2025-11-25", "Mcp-Session-Id": writeSessionId }),
    body: JSON.stringify({ jsonrpc: "2.0", id: 11, method: "tools/list", params: {} }),
  });
  const writeToolNames = (await listedWriteTools.json()).result.tools.map((tool) => tool.name).sort();
  assert.deepEqual(writeToolNames, ["obsidian_daily_append", "obsidian_find_notes", "obsidian_keeper_save"]);

  const missingRemoteKey = await fetch(`${url}/mcp`, {
    method: "POST",
    headers: headers(writeToken, { "MCP-Protocol-Version": "2025-11-25", "Mcp-Session-Id": writeSessionId }),
    body: JSON.stringify({
      jsonrpc: "2.0", id: 12, method: "tools/call",
      params: { name: "obsidian_daily_append", arguments: { content: "Missing key" } },
    }),
  });
  const missingRemoteResult = await missingRemoteKey.json();
  assert.equal(missingRemoteResult.result.isError, true);
  const missingRemoteOutcome = JSON.parse(missingRemoteResult.result.content[0].text);
  assert.equal(missingRemoteOutcome.code, "INVALID_INPUT");
  assertFailedWriteEnvelope(missingRemoteOutcome, "INVALID_INPUT");
  assert.equal(missingRemoteOutcome.idempotency_key, "");
  assert.equal(missingRemoteOutcome.path, "");
  assert.deepEqual(missingRemoteOutcome.affected_paths, []);
  assert.deepEqual(missingRemoteOutcome.warnings, []);
  assert.deepEqual(missingRemoteOutcome.recovery, { required: false, action: "" });
  assert.equal(missingRemoteOutcome.retryable, false);

  const writeAllowed = await fetch(`${url}/mcp`, {
    method: "POST",
    headers: headers(writeToken, { "MCP-Protocol-Version": "2025-11-25", "Mcp-Session-Id": writeSessionId }),
    body: JSON.stringify({
      jsonrpc: "2.0",
      id: 2,
      method: "tools/call",
      params: { name: "obsidian_daily_append", arguments: { content: "Authorized HTTP entry", date: "2026-09-22", idempotency_key: "http-daily-1" } },
    }),
  });
  assert.equal(writeAllowed.status, 200);
  const writeResult = await writeAllowed.json();
  assert.equal(writeResult.result.isError, false);
  assert.equal(JSON.parse(writeResult.result.content[0].text).status, "committed");
});

// UTC-12 and UTC+14: at any instant at least one is on a different date than UTC.
for (const [zone, offsetHours] of [["Etc/GMT+12", -12], ["Pacific/Kiritimati", 14]]) {
  test(`a dateless daily append uses the server's local date in ${zone}`, async (t) => {
    const { root, vaultPath, configPath } = await createFixtureVault();
    const servers = [
      startStdioServer(configPath, { TZ: zone }),
      // An unusable TMPDIR fails init_content staging, which reports the fallback path.
      startStdioServer(configPath, { TZ: zone, TMPDIR: join(root, "missing-tmp") }),
    ];
    t.after(async () => {
      for (const server of servers) {
        await stopChild(server.child);
      }
      await rm(root, { recursive: true, force: true });
    });
    const localDate = () => new Date(Date.now() + offsetHours * 3_600_000).toISOString().slice(0, 10);
    const append = async (server, args) => {
      await server.request({ jsonrpc: "2.0", id: 1, method: "initialize", params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "test", version: "1.0" } } }, 1);
      server.notification({ jsonrpc: "2.0", method: "notifications/initialized" });
      const response = await server.request({ jsonrpc: "2.0", id: 2, method: "tools/call", params: { name: "obsidian_daily_append", arguments: args } }, 2);
      return response.result.structuredContent;
    };

    const before = localDate();
    const written = await append(servers[0], { content: "- local date", idempotency_key: "local-date-1" });
    const failed = await append(servers[1], { content: "- local date", init_content: "# seed\n", idempotency_key: "local-date-2" });
    const expected = [before, localDate()].map((date) => `Daily/${date}.md`);

    assert.equal(written.status, "committed");
    assert.ok(expected.includes(written.path), `${written.path} is not in ${expected}`);
    assert.match(await readFile(join(vaultPath, written.path), "utf8"), /- local date/);
    assert.equal(failed.status, "failed");
    assert.ok(expected.includes(failed.path), `${failed.path} is not in ${expected}`);
  });
}

test("keyed daily append distinguishes changed, removed, and newly supplied seeds", async (t) => {
  const { root, vaultPath, configPath } = await createFixtureVault();
  const server = startStdioServer(configPath);
  t.after(async () => {
    await stopChild(server.child);
    await rm(root, { recursive: true, force: true });
  });
  await server.request({
    jsonrpc: "2.0", id: 1, method: "initialize",
    params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "test", version: "1.0" } },
  }, 1);
  server.notification({ jsonrpc: "2.0", method: "notifications/initialized" });

  for (const [index, initial, changes] of [
    [0, { init_content: "seed A" }, [{ init_content: "seed B" }, {}]],
    [1, {}, [{ init_content: "seed A" }]],
  ]) {
    const target = `Seed-${index}.md`;
    const append = (id, seed) => server.request({
      jsonrpc: "2.0", id, method: "tools/call",
      params: {
        name: "obsidian_daily_append",
        arguments: {
          content: "body", section: "Log", target_path: target,
          idempotency_key: `seed-${index}`, ...seed,
        },
      },
    }, id);
    const id = 10 + index * 10;
    assert.equal((await append(id, initial)).result.structuredContent.status, "committed");
    const note = join(vaultPath, target);
    const contents = await readFile(note, "utf8");
    assert.equal(contents, `${initial.init_content ?? ""}\n## Log\n\nbody\n`);
    assert.equal((await append(id + 1, initial)).result.structuredContent.status, "skipped");
    for (const [offset, change] of changes.entries()) {
      const conflict = (await append(id + 2 + offset, change)).result.structuredContent;
      assert.equal(conflict.status, "conflict");
      assert.equal(conflict.error_code, "IDEMPOTENCY_CONFLICT");
      assert.equal(await readFile(note, "utf8"), contents);
    }
  }
});
