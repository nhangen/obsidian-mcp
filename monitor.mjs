#!/usr/bin/env node

import { createHmac } from "node:crypto";
import { execFile } from "node:child_process";
import { mkdir, rename, writeFile } from "node:fs/promises";
import { homedir } from "node:os";
import { basename, dirname } from "node:path";
import { promisify } from "node:util";

const execFileAsync = promisify(execFile);

function required(name) {
  const value = process.env[name]?.trim();
  if (!value) throw new Error(`${name} is required`);
  return value;
}

function base64url(value) {
  return Buffer.from(value).toString("base64url");
}

function issueToken({ secret, issuer, audience, subject = "mcp-monitor" }) {
  const header = base64url(JSON.stringify({ alg: "HS256", typ: "JWT" }));
  const payload = base64url(JSON.stringify({
    aud: audience,
    exp: Math.floor(Date.now() / 1000) + 60,
    iss: issuer,
    scope: "vault:read repo:read",
    sub: subject,
  }));
  const signature = createHmac("sha256", secret).update(`${header}.${payload}`).digest("base64url");
  return `${header}.${payload}.${signature}`;
}

const MAX_RESPONSE_BYTES = 64 * 1024;

function isPlainObject(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

class ResponseTooLargeError extends Error {}

// Server capability fields the MCP SDK defines. Keys it does not define pass unchecked.
const CAPABILITY_FLAGS = {
  tools: ["listChanged"],
  resources: ["subscribe", "listChanged"],
  prompts: ["listChanged"],
  logging: [],
  completions: [],
  tasks: [],
  experimental: [],
  extensions: [],
};
// The SDK types these as maps whose every value is an object.
const CAPABILITY_MAPS = ["experimental", "extensions"];
// Nested fields the SDK types as objects when present, keyed by capability.
const CAPABILITY_OBJECT_PATHS = {
  tasks: [["list"], ["cancel"], ["requests"], ["requests", "tools"], ["requests", "tools", "call"]],
};

function validateCapabilities(capabilities) {
  for (const [field, flags] of Object.entries(CAPABILITY_FLAGS)) {
    const value = capabilities[field];
    if (value === undefined) continue;
    if (!isPlainObject(value)) throw new Error(`health response capabilities.${field} must be an object`);
    for (const flag of flags) {
      if (value[flag] !== undefined && typeof value[flag] !== "boolean") {
        throw new Error(`health response capabilities.${field}.${flag} must be a boolean`);
      }
    }
    for (const path of CAPABILITY_OBJECT_PATHS[field] ?? []) {
      const parent = path.slice(0, -1).reduce((node, part) => node?.[part], value);
      const nested = parent?.[path.at(-1)];
      if (nested !== undefined && !isPlainObject(nested)) {
        throw new Error(`health response capabilities.${field}.${path.join(".")} must be an object`);
      }
    }
    if (CAPABILITY_MAPS.includes(field)) {
      for (const entry of Object.values(value)) {
        if (!isPlainObject(entry)) throw new Error(`health response capabilities.${field} entries must be objects`);
      }
    }
  }
}

async function readBoundedBody(response, label, limit = MAX_RESPONSE_BYTES) {
  if (!response.body) {
    const body = await response.text();
    if (Buffer.byteLength(body, "utf8") > limit) throw new ResponseTooLargeError(`${label} response too large`);
    return body;
  }
  const reader = response.body.getReader();
  const chunks = [];
  let size = 0;
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      size += value.byteLength;
      if (size > limit) {
        // Stop consuming at the limit so an oversized or unbounded stream
        // cannot keep the server busy, then report the budget violation.
        await reader.cancel().catch(() => {});
        throw new ResponseTooLargeError(`${label} response too large`);
      }
      chunks.push(Buffer.from(value.buffer, value.byteOffset, value.byteLength));
    }
  } catch (error) {
    // Release the lock on every exit so an oversized or interrupted body
    // cannot hold the connection open.
    await reader.cancel().catch(() => {});
    throw error;
  } finally {
    reader.releaseLock();
  }
  return new TextDecoder().decode(Buffer.concat(chunks));
}

async function discardBody(response, limit = MAX_RESPONSE_BYTES) {
  if (!response.body) return;
  const reader = response.body.getReader();
  let size = 0;
  try {
    for (;;) {
      const { done, value } = await reader.read();
      if (done) break;
      size += value.byteLength;
      if (size > limit) {
        // Nothing downstream consumes a cleanup body, so stop draining it and
        // drop the connection instead of buffering the full payload.
        await reader.cancel();
        return;
      }
    }
  } finally {
    reader.releaseLock();
  }
}

function initializeRequest() {
  return {
    jsonrpc: "2.0",
    id: 1,
    method: "initialize",
    params: {
      protocolVersion: "2025-11-25",
      capabilities: {},
      clientInfo: { name: "claude-obsidian-mcp-monitor", version: "1.0.0" },
    },
  };
}

async function checkHealth() {
  const endpoint = process.env.MCP_MONITOR_URL?.trim() || "http://127.0.0.1:3000/mcp";
  const parsed = new URL(endpoint);
  const allowedOrigin = process.env.MCP_MONITOR_ORIGIN?.trim()
    || process.env.MCP_HTTP_ALLOWED_ORIGINS?.split(",")[0]?.trim()
    || `${parsed.protocol}//${parsed.host}`;
  const token = issueToken({
    secret: required("MCP_HTTP_JWT_SECRET"),
    issuer: required("MCP_HTTP_JWT_ISSUER"),
    audience: required("MCP_HTTP_JWT_AUDIENCE"),
  });
  const request = initializeRequest();
  let response;
  let sessionId;
  for (let attempt = 0; attempt < 3; attempt += 1) {
    try {
      response = await fetch(endpoint, {
        method: "POST",
        headers: {
          Accept: "application/json, text/event-stream",
          Authorization: `Bearer ${token}`,
          "Content-Type": "application/json",
          Host: process.env.MCP_MONITOR_HOST?.trim() || parsed.host,
          Origin: allowedOrigin,
        },
        body: JSON.stringify(request),
        signal: AbortSignal.timeout(5_000),
      });
      sessionId = response.headers.get("mcp-session-id");
      break;
    } catch (error) {
      if (attempt === 2) throw new Error("health fetch failed after 3 attempts", { cause: error });
      await new Promise((resolve) => setTimeout(resolve, 250 * (attempt + 1)));
    }
  }
  let primaryError;
  try {
    let body;
    try {
      body = await readBoundedBody(response, "health");
    } catch (error) {
      if (error instanceof ResponseTooLargeError) throw error;
      if (response.ok) throw new Error("health response body could not be read", { cause: error });
      throw new Error(`health HTTP ${response.status}`, { cause: error });
    }
    if (!response.ok) throw new Error(`health HTTP ${response.status}`);
    let parsedBody;
    try {
      parsedBody = JSON.parse(body);
    } catch {
      throw new Error("health response was not JSON");
    }
    if (!isPlainObject(parsedBody)) {
      throw new Error("health response must be a JSON object");
    }
    if (parsedBody.jsonrpc !== "2.0" || parsedBody.id !== request.id) {
      throw new Error("health response had invalid JSON-RPC envelope");
    }
    if (parsedBody.error !== undefined) {
      throw new Error("health response returned JSON-RPC error");
    }
    const result = parsedBody.result;
    if (!isPlainObject(result)) {
      throw new Error("health response missing result object");
    }
    if (typeof result.protocolVersion !== "string") {
      throw new Error("health response protocolVersion must be a string");
    }
    if (result.protocolVersion !== request.params.protocolVersion) {
      throw new Error(`health response protocolVersion does not match requested version ${request.params.protocolVersion}`);
    }
    if (!isPlainObject(result.capabilities)) {
      throw new Error("health response had invalid capabilities");
    }
    validateCapabilities(result.capabilities);
    const serverInfo = result.serverInfo;
    if (!isPlainObject(serverInfo) || serverInfo.name !== "claude-obsidian-mcp" || typeof serverInfo.version !== "string" || !serverInfo.version.trim()) {
      throw new Error("health response missing server identity");
    }
    const expectedVersion = process.env.MCP_MONITOR_EXPECTED_VERSION?.trim();
    if (expectedVersion && serverInfo.version !== expectedVersion) {
      throw new Error(`health response serverInfo.version does not match MCP_MONITOR_EXPECTED_VERSION (expected ${expectedVersion})`);
    }
    return { version: serverInfo.version, protocol_version: result.protocolVersion };
  } catch (error) {
    primaryError = error;
    throw error;
  } finally {
    if (sessionId) {
      try {
        let closed;
        try {
          closed = await fetch(endpoint, {
            method: "DELETE",
            headers: {
              Accept: "application/json, text/event-stream",
              Authorization: `Bearer ${token}`,
              Host: process.env.MCP_MONITOR_HOST?.trim() || parsed.host,
              Origin: allowedOrigin,
              "Mcp-Session-Id": sessionId,
            },
            signal: AbortSignal.timeout(5_000),
          });
        } catch (error) {
          throw new Error("health session cleanup request failed", { cause: error });
        }
        try {
          await discardBody(closed);
        } catch (error) {
          if (closed.ok) throw new Error("health session cleanup response could not be read", { cause: error });
        }
        if (!closed.ok) throw new Error(`health session cleanup HTTP ${closed.status}`);
      } catch (cleanupError) {
        if (!primaryError) throw cleanupError;
        const primaryMessage = primaryError instanceof Error ? primaryError.message : "health check failed";
        const cause = primaryError.cause ?? cleanupError.cause;
        throw new AggregateError([primaryError, cleanupError], `${primaryMessage}. ${cleanupError.message}`, { cause });
      }
    }
  }
}

function aggregateUsage(output) {
  const events = output.split("\n").flatMap((line) => {
    if (!line.startsWith("mcp-http-request ")) return [];
    try {
      const event = JSON.parse(line.slice("mcp-http-request ".length));
      return event && typeof event === "object" ? [event] : [];
    } catch {
      return [];
    }
  });
  const durations = events
    .filter((event) => event.method !== "GET")
    .map((event) => event.duration_ms)
    .filter((value) => Number.isInteger(value) && value >= 0)
    .sort((left, right) => left - right);
  const p95Index = Math.max(0, Math.ceil(durations.length * 0.95) - 1);
  return {
    requests: events.length,
    successful_requests: events.filter((event) => event.status >= 200 && event.status < 400).length,
    failed_requests: events.filter((event) => event.status < 200 || event.status >= 400).length,
    tool_calls: events.filter((event) => typeof event.tool === "string").length,
    stream_requests: events.filter((event) => event.method === "GET").length,
    clients: [...new Set(events.map((event) => event.client_id).filter((value) => typeof value === "string"))].sort(),
    p95_duration_ms: durations.length ? durations[p95Index] : null,
    rejection_reasons: Object.fromEntries(
      [...new Set(events.map((event) => event.rejection_reason).filter((value) => typeof value === "string"))]
        .sort()
        .map((reason) => [reason, events.filter((event) => event.rejection_reason === reason).length]),
    ),
  };
}

function aggregateSessionTelemetry(output) {
  const events = output.split("\n").flatMap((line) => {
    if (!line.startsWith("mcp-http-session ")) return [];
    try {
      const event = JSON.parse(line.slice("mcp-http-session ".length));
      return event && typeof event === "object" ? [event] : [];
    } catch {
      return [];
    }
  });
  const counts = Object.fromEntries(["created", "initialized", "touched", "closed", "transport-disconnect", "capacity-rejected"].map((action) => [action, 0]));
  let maxActiveSessions = 0;
  let currentActiveSessions = null;
  const closeReasons = {};
  for (const event of events) {
    if (typeof event.action === "string" && event.action in counts) counts[event.action] += 1;
    if (event.action === "closed" && typeof event.reason === "string") {
      closeReasons[event.reason] = (closeReasons[event.reason] ?? 0) + 1;
    }
    if (Number.isInteger(event.active_sessions) && event.active_sessions >= 0) {
      maxActiveSessions = Math.max(maxActiveSessions, event.active_sessions);
      currentActiveSessions = event.active_sessions;
    }
  }
  return {
    events: events.length,
    ...counts,
    max_active_sessions: maxActiveSessions,
    current_active_sessions: currentActiveSessions,
    close_reasons: closeReasons,
  };
}

async function readUsage() {
  const service = process.env.MCP_MONITOR_SERVICE?.trim() || "claude-obsidian-mcp.service";
  const windowMinutes = Number(process.env.MCP_MONITOR_WINDOW_MINUTES || 15);
  if (!Number.isInteger(windowMinutes) || windowMinutes < 1 || windowMinutes > 1_440) {
    throw new Error("MCP_MONITOR_WINDOW_MINUTES must be 1-1440");
  }
  const { stdout } = await execFileAsync("journalctl", [
    "--user",
    "--unit",
    service,
    "--since",
    `${windowMinutes} minutes ago`,
    "--no-pager",
    "--output",
    "cat",
  ], { maxBuffer: 4 * 1024 * 1024 });
  return { window_minutes: windowMinutes, ...aggregateUsage(stdout), sessions: aggregateSessionTelemetry(stdout) };
}

async function writeState(state) {
  const target = process.env.MCP_MONITOR_STATE_PATH?.trim()
    || `${homedir()}/.local/state/claude-obsidian-mcp/monitor.json`;
  const temporary = `${target}.tmp-${process.pid}`;
  await mkdir(dirname(target), { recursive: true, mode: 0o700 });
  await writeFile(temporary, `${JSON.stringify(state)}\n`, { mode: 0o600 });
  await rename(temporary, target);
}

function safeCauseMessage(failure) {
  const message = failure instanceof Error ? failure.cause?.message : undefined;
  if (typeof message !== "string") return undefined;
  // Fetch errors can quote credentials and header values in their messages.
  if (message.startsWith("Request cannot be constructed from a URL that includes credentials:")) {
    return "request URL includes credentials";
  }
  if (message.startsWith("Headers.append:") || message.startsWith("Cannot convert argument to a ByteString")) {
    return "request header is invalid";
  }
  switch (message) {
    case "fetch failed":
    case "terminated":
    case "The operation was aborted due to timeout":
    case "This operation was aborted":
      return message;
    default:
      return "underlying error details withheld";
  }
}

async function collectState({ healthCheck = checkHealth, usageReader = readUsage } = {}) {
  let health;
  let usage;
  let failure;
  try {
    health = await healthCheck();
  } catch (error) {
    failure = error;
  }
  try {
    usage = await usageReader();
  } catch (error) {
    failure ??= error;
  }
  const causeMessage = safeCauseMessage(failure);
  return {
    status: failure ? "failed" : "ok",
    ...(health ?? {}),
    ...(usage ?? {}),
    ...(failure ? { error: failure instanceof Error ? failure.message : "monitor failed" } : {}),
    ...(typeof causeMessage === "string" ? { cause: causeMessage } : {}),
  };
}

export { aggregateSessionTelemetry, aggregateUsage, checkHealth, collectState, issueToken, readUsage, writeState };

if (basename(process.argv[1] ?? "") === "monitor.mjs") {
  const checkedAt = new Date().toISOString();
  try {
    const state = { checked_at: checkedAt, ...(await collectState()) };
    await writeState(state);
    const stream = state.status === "ok" ? process.stdout : process.stderr;
    stream.write(`mcp-monitor ${JSON.stringify(state)}\n`);
    if (state.status !== "ok") process.exitCode = 1;
  } catch (error) {
    const state = {
      status: "failed",
      checked_at: checkedAt,
      error: error instanceof Error ? error.message : "monitor failed",
    };
    await writeState(state).catch(() => {});
    process.stderr.write(`mcp-monitor ${JSON.stringify(state)}\n`);
    process.exitCode = 1;
  }
}
