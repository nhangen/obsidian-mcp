import assert from "node:assert/strict";
import { once } from "node:events";
import { createServer } from "node:http";
import test from "node:test";

import { checkHealth, collectState } from "../monitor.mjs";

const MONITOR_ENV_KEYS = [
  "MCP_MONITOR_URL",
  "MCP_MONITOR_HOST",
  "MCP_MONITOR_ORIGIN",
  "MCP_MONITOR_EXPECTED_VERSION",
  "MCP_HTTP_JWT_SECRET",
  "MCP_HTTP_JWT_ISSUER",
  "MCP_HTTP_JWT_AUDIENCE",
];

async function startFixtureServer(t, handler, { sessionId = "fixture-session-1", cleanupStatus = 200, interruptCleanup = false } = {}) {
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
      const headers = { "Content-Type": "application/json" };
      if (interruptCleanup) Object.assign(headers, { "Content-Length": "12", Connection: "close" });
      res.writeHead(cleanupStatus, headers);
      if (interruptCleanup) res.write("{");
      res.end();
      return;
    }
    const payload = typeof handler === "function" ? handler(req, body) : handler;
    const headers = { "Content-Type": "application/json" };
    if (sessionId) headers["Mcp-Session-Id"] = sessionId;
    res.writeHead(200, headers);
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

  return { requests, sessionId };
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
  assert.equal(state.protocol_version, undefined);
  assert.equal(requests.length, 4);
  assert.equal(requests[3].method, "DELETE");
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
      pattern: /server version 0\.2\.5 != 9\.9\.9/,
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
