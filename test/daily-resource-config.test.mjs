import assert from "node:assert/strict";
import { mkdtemp, mkdir, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { spawn } from "node:child_process";
import { test } from "node:test";
import { stopChild } from "./helpers/child.mjs";

const entrypoint = join(import.meta.dirname, "..", "src", "stdio.mjs");

function startServer(configPath) {
  const child = spawn(process.execPath, [entrypoint], {
    cwd: tmpdir(),
    env: { ...process.env, OBSIDIAN_LOCAL_MD: configPath },
    stdio: ["pipe", "pipe", "pipe"],
  });
  let stdout = "";
  let childError;
  let framingError;
  let exitDiagnostic;
  let wroteStderr = false;
  const messages = [];
  let messageWaiter;

  function wakeWaiter() {
    messageWaiter?.();
    messageWaiter = undefined;
  }

  child.stderr.on("data", () => {
    wroteStderr = true;
  });
  child.stdout.setEncoding("utf8");
  child.stdout.on("data", (chunk) => {
    stdout += chunk;
    for (;;) {
      const newline = stdout.indexOf("\n");
      if (newline < 0) break;
      const line = stdout.slice(0, newline).trim();
      stdout = stdout.slice(newline + 1);
      if (!line) continue;
      try {
        messages.push(JSON.parse(line));
      } catch {
        framingError ??= new Error("MCP server wrote malformed JSON to stdout");
      }
      wakeWaiter();
    }
  });
  child.on("error", (error) => {
    childError = error;
    wakeWaiter();
  });
  child.stdin.on("error", (error) => {
    if (error.code === "EPIPE") return;
    childError ??= new Error("could not write MCP request");
    wakeWaiter();
  });
  child.on("close", (code, signal) => {
    const reason = signal ? "signal " + signal : "exit code " + code;
    exitDiagnostic = reason + (wroteStderr ? ", stderr present" : "");
    wakeWaiter();
  });

  return {
    child,
    async request(message, id) {
      const closed = () => new Error("MCP server closed before response " + id + " (" + exitDiagnostic + ")");
      if (childError) throw childError;
      if (exitDiagnostic) throw closed();
      child.stdin.write(`${JSON.stringify(message)}\n`);
      const deadline = performance.now() + 2000;
      const timedOut = () => new Error("timed out waiting for MCP response " + id);
      for (;;) {
        if (framingError) throw framingError;
        if (childError) throw childError;
        const response = messages.find((candidate) => candidate?.id === id);
        if (response) return response;
        if (exitDiagnostic) throw closed();
        const remaining = deadline - performance.now();
        if (remaining <= 0) throw timedOut();
        await new Promise((resolveWait, reject) => {
          const timer = setTimeout(() => {
            messageWaiter = undefined;
            reject(timedOut());
          }, remaining);
          messageWaiter = () => {
            clearTimeout(timer);
            resolveWait();
          };
        });
      }
    },
    assertCleanFraming() {
      assert.ifError(framingError);
      assert.equal(stdout.trim().length, 0, "MCP server left a partial stdout frame");
    },
    notification(message) {
      child.stdin.write(`${JSON.stringify(message)}\n`);
    },
  };
}

async function createDailyFixture(t, dailyPathLine) {
  const fixture = await mkdtemp(join(tmpdir(), "mcp-daily-resource-"));
  const vault = join(fixture, "vault");
  const config = join(fixture, "obsidian.local.md");
  await mkdir(vault);
  await mkdir(join(vault, "Daily"));
  await writeFile(join(vault, "2026-09-22.md"), "# Root Note\nMust not be read as daily.\n");
  await writeFile(join(vault, "Daily", "2026-09-22.md"), "# Daily Note\nExpected daily resource.\n");
  await writeFile(join(vault, "Librarian.md"), "# Librarian\nAn index resource.\n");
  await writeFile(join(vault, "Pending.md"), "# Pending\n- [ ] A pending item\n");
  const dailyEntry = dailyPathLine === undefined ? "" : `daily_path: ${dailyPathLine}\n`;
  await writeFile(
    config,
    `---\nvault_path: "${vault}"\n${dailyEntry}---\n\n## Project Taxonomy\n\n| Domain | Vault path | Precedence | Notes |\n|--------|------------|------------|-------|\n| Development | Projects/Development/ | 10 | Code |\n`,
  );

  const server = startServer(config);
  t.after(async () => {
    try {
      await stopChild(server.child);
      server.assertCleanFraming();
    } finally {
      await rm(fixture, { recursive: true, force: true });
    }
  });

  const initialized = await server.request(
    {
      jsonrpc: "2.0",
      id: 1,
      method: "initialize",
      params: {
        protocolVersion: "2025-11-25",
        capabilities: {},
        clientInfo: { name: "daily-resource-config-test", version: "1.0.0" },
      },
    },
    1,
  );
  assert.equal(initialized.jsonrpc, "2.0");
  server.notification({ jsonrpc: "2.0", method: "notifications/initialized" });
  return server;
}

async function assertStaticResources(server) {
  const taxonomy = await server.request(
    { jsonrpc: "2.0", id: 3, method: "resources/read", params: { uri: "obsidian://taxonomy" } },
    3,
  );
  assert.match(taxonomy.result.contents[0].text, /\| Development \| Projects\/Development\//);

  const librarian = await server.request(
    { jsonrpc: "2.0", id: 4, method: "resources/read", params: { uri: "obsidian://librarian" } },
    4,
  );
  assert.match(librarian.result.contents[0].text, /An index resource/);

  const pending = await server.request(
    { jsonrpc: "2.0", id: 5, method: "resources/read", params: { uri: "obsidian://pending" } },
    5,
  );
  assert.match(pending.result.contents[0].text, /A pending item/);
}

test("missing daily_path rejects obsidian://daily/{date} while other resources succeed", async (t) => {
  const server = await createDailyFixture(t, undefined);

  const daily = await server.request(
    { jsonrpc: "2.0", id: 2, method: "resources/read", params: { uri: "obsidian://daily/2026-09-22" } },
    2,
  );
  assert.ok(daily.error, "expected JSON-RPC error when daily_path is missing");
  assert.equal(daily.result, undefined);
  assert.match(daily.error.message, /daily_path is missing/i);

  await assertStaticResources(server);
});

test("invalid daily_path values reject obsidian://daily/{date} instead of reading vault root", async (t) => {
  for (const [label, dailyPathLine, expectedPattern] of [
    ["escaping vault", "../outside", /within the configured vault/i],
    ["slash only", '"/"', /within the configured vault/i],
  ]) {
    await t.test(label, async (sub) => {
      const server = await createDailyFixture(sub, dailyPathLine);
      const daily = await server.request(
        { jsonrpc: "2.0", id: 2, method: "resources/read", params: { uri: "obsidian://daily/2026-09-22" } },
        2,
      );
      assert.ok(daily.error, `expected JSON-RPC error for ${label}`);
      assert.equal(daily.result, undefined);
      assert.match(daily.error.message, expectedPattern);
      await assertStaticResources(server);
    });
  }
});

test("valid daily_path reads the daily directory note instead of a same-date root note", async (t) => {
  const server = await createDailyFixture(t, "Daily");

  const daily = await server.request(
    { jsonrpc: "2.0", id: 2, method: "resources/read", params: { uri: "obsidian://daily/2026-09-22" } },
    2,
  );
  assert.equal(daily.error, undefined);
  assert.match(daily.result.contents[0].text, /Expected daily resource/);
  assert.doesNotMatch(daily.result.contents[0].text, /Must not be read as daily/);
});
