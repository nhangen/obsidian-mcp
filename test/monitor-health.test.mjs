import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { once } from "node:events";
import { mkdtemp, readFile, rm } from "node:fs/promises";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";

import { checkHealth, collectState, writeState } from "../monitor.mjs";

const execFileAsync = promisify(execFile);

const MONITOR_ENV_KEYS = [
  "MCP_MONITOR_URL",
  "MCP_MONITOR_HOST",
  "MCP_MONITOR_ORIGIN",
  "MCP_MONITOR_EXPECTED_VERSION",
  "MCP_HTTP_JWT_SECRET",
  "MCP_HTTP_JWT_ISSUER",
  "MCP_HTTP_JWT_AUDIENCE",
];

const MAX_RESPONSE_BYTES = 64 * 1024;
const CHUNK_SIZE = 16 * 1024;
const SMALL_CHUNK_SIZE = 4096;

function chunkedChunks(totalBytes, size = CHUNK_SIZE, filler = "a".repeat(1)) {
  const chunks = [];
  for (let offset = 0; offset < totalBytes; offset += size) {
    chunks.push(Buffer.from(filler.repeat(Math.min(size, totalBytes - offset)).slice(0, Math.min(size, totalBytes - offset))));
  }
  return chunks;
}

function chunkedPayloadChunks(payload, size = SMALL_CHUNK_SIZE) {
  const chunks = [];
  for (let offset = 0; offset < Buffer.byteLength(payload); offset += size) {
    chunks.push(payload.slice(offset, offset + size));
  }
  return chunks;
}

function streamChunks(res, chunks) {
  return new Promise((resolve) => {
    const writeChunk = () => {
      if (res.destroyed || res.writableEnded) {
        resolve();
        return;
      }
      const chunk = chunks.shift();
      if (!chunk) {
        res.end();
        resolve();
        return;
      }
      res.write(chunk, () => setTimeout(writeChunk, 5));
    };
    writeChunk();
  });
}

async function startFixtureServer(t, handler, { sessionId = "fixture-session-1", cleanupStatus = 200, interruptCleanup = false, status = 200, respond, respondCleanup } = {}) {
  const requests = [];
  const server = createServer(async (req, res) => {
    const chunks = [];
    for await (const chunk of req) chunks.push(chunk);
    const body = Buffer.concat(chunks).toString("utf8");
    requests.push({
      method: req.method,
      url: req.url,
      headers: req.headers,
      body,
    });
    if (req.method === "DELETE") {
      if (respondCleanup) return respondCleanup(res);
      const headers = { "Content-Type": "application/json" };
      if (interruptCleanup) Object.assign(headers, { "Content-Length": "12", Connection: "close" });
      res.writeHead(cleanupStatus, headers);
      if (interruptCleanup) res.write("{");
      res.end();
      return;
    }
    if (respond) {
      await respond(req, res);
      return;
    }
    const payload = typeof handler === "function" ? handler(req, body) : handler;
    const headers = { "Content-Type": "application/json" };
    if (sessionId) headers["Mcp-Session-Id"] = sessionId;
    res.writeHead(status, headers);
    res.end(JSON.stringify(payload));
  });

  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  const address = server.address();
  const baseUrl = `http://127.0.0.1:${address.port}/mcp`;

  const previous = new Map();
  for (const key of MONITOR_ENV_KEYS) {
    previous.set(key, process.env[key]);
  }

  Object.assign(process.env, {
    MCP_MONITOR_URL: baseUrl,
    MCP_MONITOR_HOST: `127.0.0.1:${address.port}`,
    MCP_MONITOR_ORIGIN: `http://127.0.0.1:${address.port}`,
    MCP_HTTP_JWT_SECRET: "0123456789abcdef0123456789abcdef",
    MCP_HTTP_JWT_ISSUER: "https://issuer.example",
    MCP_HTTP_JWT_AUDIENCE: "claude-obsidian",
  });
  delete process.env.MCP_MONITOR_EXPECTED_VERSION;

  t.after(async () => {
    for (const [key, value] of previous) {
      if (value === undefined) delete process.env[key];
      else process.env[key] = value;
    }
    await new Promise((resolve) => server.close(resolve));
  });

  return { requests, sessionId, baseUrl };
}

function validResponse(overrides = {}) {
  return {
    jsonrpc: "2.0",
    id: 1,
    result: {
      protocolVersion: "2025-11-25",
      capabilities: { tools: {} },
      serverInfo: { name: "claude-obsidian-mcp", version: "0.2.5" },
    },
    ...overrides,
  };
}

test("monitor health check accepts valid initialize response and cleans up session", async (t) => {
  const payload = validResponse();
  payload.result.capabilities = {};
  const { requests, sessionId } = await startFixtureServer(t, payload);
  const health = await checkHealth();
  assert.deepEqual(health, { version: "0.2.5", protocol_version: "2025-11-25" });

  assert.equal(requests.length, 2);
  assert.equal(requests[0].method, "POST");
  assert.equal(requests[1].method, "DELETE");
  assert.equal(requests[1].headers["mcp-session-id"], sessionId);

  const state = await collectState({
    usageReader: async () => ({ window_minutes: 15 }),
  });
  assert.equal(state.status, "ok");
  assert.equal(state.version, "0.2.5");
  assert.equal(state.protocol_version, "2025-11-25");
  assert.equal(requests.length, 4);
  assert.equal(requests[3].method, "DELETE");
  assert.equal(requests[3].headers["mcp-session-id"], sessionId);
});

test("monitor health check rejects incomplete initialize response and cleans up session", async (t) => {
  const { requests, sessionId } = await startFixtureServer(t, {
    result: { serverInfo: { name: "claude-obsidian-mcp", version: "0.2.5" } },
  });

  await assert.rejects(() => checkHealth(), /invalid JSON-RPC envelope/);
  assert.equal(requests.length, 2);
  assert.equal(requests[1].method, "DELETE");
  assert.equal(requests[1].headers["mcp-session-id"], sessionId);

  const state = await collectState({
    usageReader: async () => ({ window_minutes: 15 }),
  });
  assert.equal(state.status, "failed");
  assert.match(state.error, /invalid JSON-RPC envelope/);
  assert.equal(Object.hasOwn(state, "cause"), false);
  assert.equal(state.protocol_version, undefined);
  assert.equal(requests.length, 4);
  assert.equal(requests[3].method, "DELETE");
});

async function readSavedState(t, state) {
  const directory = await mkdtemp(join(tmpdir(), "monitor-state-"));
  const path = join(directory, "monitor.json");
  const previousPath = process.env.MCP_MONITOR_STATE_PATH;
  process.env.MCP_MONITOR_STATE_PATH = path;
  t.after(async () => {
    if (previousPath === undefined) delete process.env.MCP_MONITOR_STATE_PATH;
    else process.env.MCP_MONITOR_STATE_PATH = previousPath;
    await rm(directory, { recursive: true, force: true });
  });
  await writeState(state);
  return JSON.parse(await readFile(path, "utf8"));
}

test("monitor saves only the immediate health failure cause message", async (t) => {
  const cause = new Error("terminated", { cause: new Error("nested detail") });
  cause.headers = { "x-fixture": "header value" };
  cause.body = "response body";
  const state = await collectState({
    healthCheck: async () => {
      throw new Error("health response body could not be read", { cause });
    },
    usageReader: async () => ({ window_minutes: 15 }),
  });
  assert.deepEqual(await readSavedState(t, state), {
    status: "failed",
    window_minutes: 15,
    error: "health response body could not be read",
    cause: "terminated",
  });
});

test("monitor CLI keeps request configuration values out of state and stderr", async (t) => {
  const { baseUrl } = await startFixtureServer(t, validResponse());
  const credentialedUrl = new URL(baseUrl);
  credentialedUrl.username = "fixture-user";
  credentialedUrl.password = "fixture-password";
  const cases = [
    {
      name: "invalid header",
      env: { MCP_MONITOR_ORIGIN: "https://fixture-origin.example\nfixture-header-value" },
      cause: "request header is invalid",
    },
    {
      name: "credentialed URL",
      env: { MCP_MONITOR_URL: credentialedUrl.href },
      cause: "request URL includes credentials",
    },
  ];
  const directory = await mkdtemp(join(tmpdir(), "monitor-cli-state-"));
  t.after(() => rm(directory, { recursive: true, force: true }));
  const monitor = fileURLToPath(new URL("../monitor.mjs", import.meta.url));
  for (const fixture of cases) {
    await t.test(fixture.name, async () => {
      const path = join(directory, `${fixture.name}.json`);
      const result = await execFileAsync(process.execPath, [monitor], {
        env: { ...process.env, ...fixture.env, PATH: directory, MCP_MONITOR_STATE_PATH: path },
      }).then(() => assert.fail("expected monitor to exit with failure"), (error) => error);
      assert.equal(result.code, 1);
      const saved = JSON.parse(await readFile(path, "utf8"));
      assert.equal(saved.error, "health fetch failed after 3 attempts");
      assert.ok(saved.cause === fixture.cause, "expected the fixed request diagnostic");
      assert.ok(result.stderr === `mcp-monitor ${JSON.stringify(saved)}\n`, "stderr should match the safe saved state");
    });
  }
});

test("monitor health check rejects mismatched JSON-RPC envelopes and cleans up session", async (t) => {
  const cases = [
    {
      name: "non-object array payload",
      payload: [validResponse()],
      pattern: /must be a JSON object/,
    },
    {
      name: "wrong jsonrpc version",
      payload: validResponse({ jsonrpc: "1.0" }),
      pattern: /invalid JSON-RPC envelope/,
    },
    {
      name: "mismatched id",
      payload: validResponse({ id: 2 }),
      pattern: /invalid JSON-RPC envelope/,
    },
    {
      name: "error field present alongside result",
      payload: validResponse({ error: { code: -32603, message: "boom" } }),
      pattern: /JSON-RPC error/,
    },
    {
      name: "null error field alongside result",
      payload: validResponse({ error: null }),
      pattern: /JSON-RPC error/,
    },
    {
      name: "missing result object",
      payload: { jsonrpc: "2.0", id: 1, result: null },
      pattern: /missing result object/,
    },
  ];

  for (const testCase of cases) {
    await t.test(testCase.name, async (subtest) => {
      const { requests, sessionId } = await startFixtureServer(subtest, testCase.payload);
      await assert.rejects(() => checkHealth(), testCase.pattern);
      assert.equal(requests.length, 2);
      assert.equal(requests[1].method, "DELETE");
      assert.equal(requests[1].headers["mcp-session-id"], sessionId);
    });
  }
});

test("monitor health check rejects missing or mismatched protocolVersion and cleans up session", async (t) => {
  const cases = [
    ["old version", "2024-11-05", /protocolVersion does not match/],
    ["blank version", "", /protocolVersion does not match/],
    ["missing version", undefined, /protocolVersion must be a string/],
    ["array containing the expected version", ["2025-11-25"], /protocolVersion must be a string/],
    ["object with a non-callable toString", { toString: null }, /protocolVersion must be a string/],
  ];
  for (const [name, protocolVersion, pattern] of cases) {
    await t.test(name, async (subtest) => {
      const result = {
        capabilities: { tools: {} },
        serverInfo: { name: "claude-obsidian-mcp", version: "0.2.5" },
      };
      if (protocolVersion !== undefined) result.protocolVersion = protocolVersion;
      const { requests, sessionId } = await startFixtureServer(subtest, {
        jsonrpc: "2.0",
        id: 1,
        result,
      });
      const state = await collectState({ usageReader: async () => ({ window_minutes: 15 }) });
      assert.equal(state.status, "failed");
      assert.match(state.error, pattern);
      assert.equal(requests.length, 2);
      assert.equal(requests[1].method, "DELETE");
      assert.equal(requests[1].headers["mcp-session-id"], sessionId);
    });
  }
});

test("monitor health check rejects invalid serverInfo or mismatched expected version and cleans up session", async (t) => {
  const cases = [
    {
      name: "mismatched serverInfo.name",
      payload: {
        jsonrpc: "2.0",
        id: 1,
        result: {
          protocolVersion: "2025-11-25",
          capabilities: {},
          serverInfo: { name: "other-server", version: "0.2.5" },
        },
      },
      pattern: /missing server identity/,
    },
    {
      name: "missing serverInfo.version",
      payload: {
        jsonrpc: "2.0",
        id: 1,
        result: {
          protocolVersion: "2025-11-25",
          capabilities: {},
          serverInfo: { name: "claude-obsidian-mcp" },
        },
      },
      pattern: /missing server identity/,
    },
    {
      name: "empty serverInfo.version",
      payload: {
        jsonrpc: "2.0",
        id: 1,
        result: {
          protocolVersion: "2025-11-25",
          capabilities: {},
          serverInfo: { name: "claude-obsidian-mcp", version: "   " },
        },
      },
      pattern: /missing server identity/,
    },
    {
      name: "mismatched MCP_MONITOR_EXPECTED_VERSION",
      payload: validResponse(),
      expectedVersion: "9.9.9",
      pattern: /health response serverInfo\.version does not match MCP_MONITOR_EXPECTED_VERSION \(expected 9\.9\.9\)$/,
    },
  ];

  for (const testCase of cases) {
    await t.test(testCase.name, async (subtest) => {
      const { requests, sessionId } = await startFixtureServer(subtest, testCase.payload);
      if (testCase.expectedVersion) {
        process.env.MCP_MONITOR_EXPECTED_VERSION = testCase.expectedVersion;
      }
      await assert.rejects(() => checkHealth(), testCase.pattern);
      assert.equal(requests.length, 2);
      assert.equal(requests[1].method, "DELETE");
      assert.equal(requests[1].headers["mcp-session-id"], sessionId);
    });
  }
});

test("monitor preserves validation and cleanup failures", async (t) => {
  const cases = [
    { name: "cleanup failure alone", response: validResponse(), code: 500, pattern: /^health session cleanup HTTP 500$/ },
    { name: "validation and cleanup fail", response: validResponse({ id: 2 }), code: 500, pattern: /^health response had invalid JSON-RPC envelope.*health session cleanup HTTP 500$/ },
    { name: "interrupted cleanup retains HTTP status", response: validResponse(), code: 503, interruptCleanup: true, pattern: /^health session cleanup HTTP 503$/ },
    { name: "interrupted cleanup and validation fail", response: validResponse({ id: 2 }), code: 503, interruptCleanup: true, pattern: /^health response had invalid JSON-RPC envelope.*health session cleanup HTTP 503$/ },
    { name: "interrupted successful cleanup response", response: validResponse(), code: 200, interruptCleanup: true, pattern: /^health session cleanup response could not be read$/ },
  ];
  for (const { name, response, code, interruptCleanup, pattern } of cases) {
    await t.test(name, async (subtest) => {
      const { requests, sessionId } = await startFixtureServer(subtest, response, { cleanupStatus: code, interruptCleanup });
      const state = await collectState({ usageReader: async () => ({ window_minutes: 15 }) });
      assert.equal(state.status, "failed");
      assert.match(state.error, pattern);
      assert.deepEqual(requests.map(({ method }) => method), ["POST", "DELETE"]);
      assert.equal(requests[1].headers["mcp-session-id"], sessionId);
    });
  }
});

test("monitor saves the cleanup cause when initialization also fails", async (t) => {
  const { requests } = await startFixtureServer(t, validResponse({ id: 2 }), { interruptCleanup: true });
  const state = await collectState({ usageReader: async () => ({ window_minutes: 15 }) });
  assert.deepEqual(await readSavedState(t, state), {
    status: "failed",
    window_minutes: 15,
    error: "health response had invalid JSON-RPC envelope. health session cleanup response could not be read",
    cause: "terminated",
  });
  assert.deepEqual(requests.map(({ method }) => method), ["POST", "DELETE"]);
});

test("monitor health check reassembles chunked initialize responses", async (t) => {
  // Pad the response past one chunk so the reader has to concatenate several
  // reads before the payload is complete.
  const padding = "x".repeat(MAX_RESPONSE_BYTES - 2048);
  const payload = JSON.stringify(validResponse({ result: { protocolVersion: "2025-11-25", capabilities: { tools: {}, padding }, serverInfo: { name: "claude-obsidian-mcp", version: "0.2.5" } } }));
  const chunks = chunkedPayloadChunks(payload);
  assert.ok(chunks.length > 2, "fixture must stream more than one chunk");

  const { requests, sessionId } = await startFixtureServer(t, validResponse(), {
    async respond(req, res) {
      const headers = { "Content-Type": "application/json" };
      if (sessionId) headers["Mcp-Session-Id"] = sessionId;
      res.writeHead(200, headers);
      await streamChunks(res, chunks);
    },
  });

  const health = await checkHealth();
  assert.deepEqual(health, { version: "0.2.5", protocol_version: "2025-11-25" });
  assert.deepEqual(requests.map(({ method }) => method), ["POST", "DELETE"]);
});

test("monitor accepts initialize JSON with a split UTF-8 BOM", async (t) => {
  const payload = JSON.stringify(validResponse());
  const chunks = [Buffer.from([0xef]), Buffer.from([0xbb]), Buffer.concat([Buffer.from([0xbf]), Buffer.from(payload)])];
  const { sessionId } = await startFixtureServer(t, validResponse(), {
    async respond(req, res) {
      res.writeHead(200, { "Content-Type": "application/json", "Mcp-Session-Id": sessionId });
      await streamChunks(res, chunks);
    },
  });

  assert.deepEqual(await checkHealth(), { version: "0.2.5", protocol_version: "2025-11-25" });
});

test("monitor health check rejects responses that exceed the byte budget while streaming", async (t) => {
  const cases = [
    { name: "streamed body over the limit", status: 200, totalBytes: MAX_RESPONSE_BYTES + SMALL_CHUNK_SIZE },
    { name: "error status with oversized body", status: 503, totalBytes: MAX_RESPONSE_BYTES + SMALL_CHUNK_SIZE },
  ];
  for (const { name, status, totalBytes } of cases) {
    await t.test(name, async (subtest) => {
      const chunks = chunkedChunks(totalBytes, SMALL_CHUNK_SIZE);
      const { requests, sessionId } = await startFixtureServer(subtest, validResponse(), {
        status,
        async respond(req, res) {
          const headers = { "Content-Type": "application/json" };
          if (sessionId) headers["Mcp-Session-Id"] = sessionId;
          res.writeHead(status, headers);
          await streamChunks(res, chunks);
        },
      });
      await assert.rejects(() => checkHealth(), /health response too large/);
      // Cleanup still runs even though the body was abandoned mid-stream.
      assert.deepEqual(requests.map(({ method }) => method), ["POST", "DELETE"]);
    });
  }
});

test("monitor accepts the exact initialize byte limit and rejects one extra byte", async (t) => {
  for (const overflow of [0, 1]) {
    await t.test(`${MAX_RESPONSE_BYTES + overflow} bytes`, async (subtest) => {
      const json = JSON.stringify(validResponse());
      const payload = json.padEnd(MAX_RESPONSE_BYTES + overflow, " ");
      const chunks = chunkedPayloadChunks(payload);
      const { sessionId } = await startFixtureServer(subtest, validResponse(), {
        async respond(req, res) {
          res.writeHead(200, { "Content-Type": "application/json", "Mcp-Session-Id": sessionId });
          await streamChunks(res, chunks);
        },
      });

      if (overflow === 0) {
        assert.equal((await checkHealth()).version, "0.2.5");
      } else {
        await assert.rejects(() => checkHealth(), { message: "health response too large" });
      }
    });
  }
});

test("monitor reports the HTTP status of an initialize error within the byte limit", async (t) => {
  const { requests } = await startFixtureServer(t, {}, { status: 503 });
  await assert.rejects(() => checkHealth(), { message: "health HTTP 503" });
  assert.deepEqual(requests.map(({ method }) => method), ["POST", "DELETE"]);
});

test("monitor cancels an oversized POST independently of cleanup", async (t) => {
  const chunks = chunkedChunks(MAX_RESPONSE_BYTES * 2, SMALL_CHUNK_SIZE);
  let closed;
  const { requests, sessionId } = await startFixtureServer(t, validResponse(), {
    async respond(req, res) {
      closed = once(res, "close").then(() => res.writableEnded);
      res.writeHead(200, { "Content-Type": "application/json", "Mcp-Session-Id": sessionId });
      await streamChunks(res, chunks);
    },
  });

  await assert.rejects(() => checkHealth(), { message: "health response too large" });
  assert.equal(await closed, false);
  assert.ok(chunks.length > 0, "POST must stop before the complete body is written");
  assert.deepEqual(requests.map(({ method }) => method), ["POST", "DELETE"]);
});

test("monitor cancels streamed cleanup after the cumulative byte budget", async (t) => {
  for (const status of [200, 503]) {
    await t.test(`DELETE HTTP ${status}`, async (subtest) => {
      const chunks = chunkedChunks(MAX_RESPONSE_BYTES * 2, SMALL_CHUNK_SIZE);
      let closed;
      const { requests } = await startFixtureServer(subtest, validResponse(), {
        async respondCleanup(res) {
          closed = once(res, "close").then(() => res.writableEnded);
          res.writeHead(status, { "Content-Type": "application/json" });
          await streamChunks(res, chunks);
        },
      });

      if (status === 200) {
        assert.equal((await checkHealth()).version, "0.2.5");
      } else {
        await assert.rejects(() => checkHealth(), { message: "health session cleanup HTTP 503" });
      }
      assert.equal(await closed, false, "DELETE must disconnect before the fixture ends");
      assert.ok(chunks.length > 0, "DELETE must stop before the complete body is written");
      assert.deepEqual(requests.map(({ method }) => method), ["POST", "DELETE"]);
    });
  }
});

test("monitor reports cleanup cancellation rejection without losing HTTP status", async (t) => {
  for (const status of [200, 503]) {
    await t.test(`DELETE HTTP ${status}`, async (subtest) => {
      await startFixtureServer(subtest, validResponse());
      const fetch = globalThis.fetch;
      let cancellations = 0;
      subtest.mock.method(globalThis, "fetch", async (url, options) => {
        if (options.method !== "DELETE") return fetch(url, options);
        const body = new ReadableStream({
          start(controller) {
            controller.enqueue(new Uint8Array(MAX_RESPONSE_BYTES + 1));
          },
          cancel() {
            cancellations++;
            throw new Error("fixture cancellation failed");
          },
        });
        return new Response(body, { status });
      });

      const message = status === 200
        ? "health session cleanup response could not be read"
        : "health session cleanup HTTP 503";
      await assert.rejects(() => checkHealth(), { message });
      assert.equal(cancellations, 1);
    });
  }
});

test("monitor requires an object-valued capabilities field", async (t) => {
  for (const [name, capabilities] of [["omitted", undefined], ["array", []]]) {
    await t.test(name, async (subtest) => {
      const payload = validResponse();
      payload.result.capabilities = capabilities;
      const { requests, sessionId } = await startFixtureServer(subtest, payload);
      const state = await collectState({ usageReader: async () => ({ window_minutes: 15 }) });
      assert.equal(state.status, "failed");
      assert.match(state.error, /invalid capabilities/);
      assert.deepEqual(requests.map(({ method }) => method), ["POST", "DELETE"]);
      assert.equal(requests[1].headers["mcp-session-id"], sessionId);
    });
  }
});

test("monitor omits the server-supplied version from a version mismatch error", async (t) => {
  const payload = validResponse();
  payload.result.serverInfo.version = "0.2.5-untrusted\u001b[31m";
  await startFixtureServer(t, payload);
  process.env.MCP_MONITOR_EXPECTED_VERSION = "9.9.9";
  const error = await checkHealth().then(() => assert.fail("expected rejection"), (rejection) => rejection);
  assert.equal(error.message, "health response serverInfo.version does not match MCP_MONITOR_EXPECTED_VERSION (expected 9.9.9)");
});

test("monitor validates known capability fields and keeps extension capabilities", async (t) => {
  const rejected = [
    ["tools is not an object", { tools: true }, "health response capabilities.tools must be an object"],
    ["tools.listChanged is not a boolean", { tools: { listChanged: "yes" } }, "health response capabilities.tools.listChanged must be a boolean"],
    ["resources is an array", { resources: [] }, "health response capabilities.resources must be an object"],
    ["resources.subscribe is not a boolean", { resources: { subscribe: 1 } }, "health response capabilities.resources.subscribe must be a boolean"],
    ["resources.listChanged is not a boolean", { resources: { listChanged: null } }, "health response capabilities.resources.listChanged must be a boolean"],
    ["prompts.listChanged is not a boolean", { prompts: { listChanged: "false" } }, "health response capabilities.prompts.listChanged must be a boolean"],
    ["logging is not an object", { logging: "on" }, "health response capabilities.logging must be an object"],
    ["completions is not an object", { completions: 1 }, "health response capabilities.completions must be an object"],
    ["experimental is not an object", { experimental: [] }, "health response capabilities.experimental must be an object"],
    ["tasks is not an object", { tasks: "on" }, "health response capabilities.tasks must be an object"],
    ["extensions is not an object", { extensions: 1 }, "health response capabilities.extensions must be an object"],
    ["an experimental entry is not an object", { experimental: { vendor: 1 } }, "health response capabilities.experimental entries must be objects"],
    ["an extensions entry is not an object", { extensions: { "io.example/feature": [] } }, "health response capabilities.extensions entries must be objects"],
    ["tasks.list is not an object", { tasks: { list: 1 } }, "health response capabilities.tasks.list must be an object"],
    ["tasks.cancel is not an object", { tasks: { cancel: true } }, "health response capabilities.tasks.cancel must be an object"],
    ["tasks.requests is not an object", { tasks: { requests: 1 } }, "health response capabilities.tasks.requests must be an object"],
    ["tasks.requests.tools is not an object", { tasks: { requests: { tools: [] } } }, "health response capabilities.tasks.requests.tools must be an object"],
    ["tasks.requests.tools.call is not an object", { tasks: { requests: { tools: { call: "yes" } } } }, "health response capabilities.tasks.requests.tools.call must be an object"],
  ];
  for (const [name, capabilities, message] of rejected) {
    await t.test(name, async (subtest) => {
      const payload = validResponse();
      payload.result.capabilities = capabilities;
      const { requests } = await startFixtureServer(subtest, payload);
      await assert.rejects(() => checkHealth(), { message });
      assert.deepEqual(requests.map(({ method }) => method), ["POST", "DELETE"]);
    });
  }
  await t.test("valid known fields and an unknown extension", async (subtest) => {
    const payload = validResponse();
    payload.result.capabilities = {
      tools: { listChanged: true },
      resources: { subscribe: false, listChanged: false },
      prompts: { listChanged: false },
      logging: {},
      completions: {},
      experimental: { vendor: { anything: 1 } },
      tasks: { list: {}, cancel: {}, requests: { tools: { call: {} } }, vendorTask: 1 },
      extensions: { "io.example/feature": { enabled: true } },
      vendorExtension: "kept",
    };
    await startFixtureServer(subtest, payload);
    assert.deepEqual(await checkHealth(), { version: "0.2.5", protocol_version: "2025-11-25" });
  });
});

test("monitor keeps the HTTP status when a non-success initialize body is interrupted", async (t) => {
  const { requests } = await startFixtureServer(t, null, {
    respond: async (_req, res) => {
      res.writeHead(503, { "Content-Type": "application/json", "Content-Length": "100", "Mcp-Session-Id": "fixture-session-1", Connection: "close" });
      res.write("{\"jsonrpc\"", () => setTimeout(() => res.destroy(), 20));
    },
  });
  const error = await checkHealth().then(() => assert.fail("expected rejection"), (rejection) => rejection);
  assert.equal(error.message, "health HTTP 503");
  assert.ok(error.cause instanceof Error, "the read failure is kept as the cause");
  assert.deepEqual(requests.map(({ method }) => method), ["POST", "DELETE"]);
});

test("monitor reports an interrupted successful initialize body as a read failure", async (t) => {
  const { requests } = await startFixtureServer(t, null, {
    respond: async (_req, res) => {
      res.writeHead(200, { "Content-Type": "application/json", "Content-Length": "100", "Mcp-Session-Id": "fixture-session-1", Connection: "close" });
      res.write("{\"jsonrpc\"", () => setTimeout(() => res.destroy(), 20));
    },
  });
  const error = await checkHealth().then(() => assert.fail("expected rejection"), (rejection) => rejection);
  assert.equal(error.message, "health response body could not be read");
  assert.ok(error.cause instanceof Error, "the read failure is kept as the cause");
  assert.deepEqual(requests.map(({ method }) => method), ["POST", "DELETE"]);
});

test("monitor keeps server-chosen capability keys out of error messages", async (t) => {
  const payload = validResponse();
  const key = `x-${"\u001b[31m".repeat(4)}${"k".repeat(2048)}`;
  payload.result.capabilities = { experimental: { [key]: 1 } };
  await startFixtureServer(t, payload);
  const error = await checkHealth().then(() => assert.fail("expected rejection"), (rejection) => rejection);
  assert.equal(error.message, "health response capabilities.experimental entries must be objects");
});
