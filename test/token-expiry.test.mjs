import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { createHmac } from "node:crypto";
import { chmod, mkdir, mkdtemp, readFile, readdir, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { createInterface } from "node:readline";
import { test } from "node:test";
import { stopChild } from "./helpers/child.mjs";

const packageRoot = resolve(import.meta.dirname, "..");
const secret = "0123456789abcdef0123456789abcdef";
const environment = {
  MCP_HTTP_JWT_SECRET: secret,
  MCP_HTTP_JWT_ISSUER: "https://issuer.example",
  MCP_HTTP_JWT_AUDIENCE: "claude-obsidian",
};
const day = 24 * 60 * 60;
const now = () => Math.floor(Date.now() / 1000);
const isoSeconds = (seconds) => new Date(seconds * 1000).toISOString().replace(".000Z", "Z");

function token(claims = {}, signingSecret = secret) {
  const encode = (value) => Buffer.from(JSON.stringify(value)).toString("base64url");
  const message = `${encode({ alg: "HS256", typ: "JWT" })}.${encode({
    iss: environment.MCP_HTTP_JWT_ISSUER, aud: environment.MCP_HTTP_JWT_AUDIENCE,
    sub: "expiry-test", scope: "vault:read", exp: now() + 30 * day, ...claims,
  })}`;
  return `${message}.${createHmac("sha256", signingSecret).update(message).digest("base64url")}`;
}

function claimsOf(value) {
  return JSON.parse(Buffer.from(value.split(".")[1], "base64url").toString("utf8"));
}

async function startServer(t) {
  const fixture = await mkdtemp(join(tmpdir(), "mcp-token-expiry-"));
  await mkdir(join(fixture, "vault"));
  const config = join(fixture, "obsidian.local.md");
  await writeFile(config, `---\nvault_path: ${join(fixture, "vault")}\n---\n`);
  const child = spawn(process.execPath, [join(packageRoot, "src", "http.mjs")], {
    cwd: fixture,
    env: {
      ...process.env, ...environment, OBSIDIAN_LOCAL_MD: config, MCP_HTTP_BIND: "127.0.0.1", MCP_HTTP_PORT: "0",
      MCP_HTTP_ALLOWED_HOSTS: "127.0.0.1", MCP_HTTP_ALLOWED_ORIGINS: "https://allowed.example",
    },
    stdio: ["ignore", "ignore", "pipe"],
  });
  t.after(async () => {
    await stopChild(child, { graceful: (c) => c.kill("SIGTERM") });
    await rm(fixture, { recursive: true, force: true });
  });
  let stderr = "";
  const url = await new Promise((resolveReady, rejectReady) => {
    setTimeout(() => rejectReady(new Error(`server not listening: ${stderr}`)), 30_000).unref();
    child.once("exit", () => rejectReady(new Error(`server exited: ${stderr}`)));
    child.stderr.on("data", (chunk) => {
      stderr += chunk;
      const match = stderr.match(/mcp-http-listening (\S+)/);
      if (match) resolveReady(match[1]);
    });
  });
  const post = (bearer, { path = "/mcp", body, headers = {} } = {}) => fetch(`${url}${path}`, {
    method: "POST",
    headers: {
      Accept: "application/json, text/event-stream", Authorization: `Bearer ${bearer}`,
      "Content-Type": "application/json", Origin: "https://allowed.example", ...headers,
    },
    body: JSON.stringify(body ?? {
      jsonrpc: "2.0", id: 1, method: "initialize",
      params: { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "expiry-test", version: "1" } },
    }),
  });
  return { url, post, stderr: () => stderr };
}

function renew(input, { args = [], env = environment } = {}) {
  return new Promise((resolveRun, rejectRun) => {
    const child = spawn(process.execPath, [join(packageRoot, "src", "renew-token.mjs"), ...args], {
      env: { PATH: process.env.PATH, ...env }, stdio: ["pipe", "pipe", "pipe"],
    });
    let stdout = "";
    let stderr = "";
    child.stdout.on("data", (chunk) => { stdout += chunk; });
    child.stderr.on("data", (chunk) => { stderr += chunk; });
    child.once("error", rejectRun);
    child.once("close", (code) => resolveRun({ code, stdout, stderr }));
    child.stdin.on("error", () => {});
    child.stdin.end(input);
  });
}

test("an expired token is reported as expired only when the server really issued it", async (t) => {
  const server = await startServer(t);
  const exp = now() - 60;
  const expired = await server.post(token({ exp }));
  assert.equal(expired.status, 401);
  assert.equal((await expired.json()).error.message,
    `Access token expired at ${isoSeconds(exp)}. Retrying will not help: renew the token, then reconnect this MCP client.`);

  for (const rejected of [
    token({ exp }, "another-secret-another-secret-another"),
    token({ exp, aud: "someone-else" }),
    token({ exp, iss: "https://other.example" }),
    token({ exp: "soon" }),
    token({ exp: 1e15 - 1, nbf: now() + day }),
  ]) {
    const response = await server.post(rejected);
    assert.equal(response.status, 401);
    assert.equal((await response.json()).error.message, "Unauthorized");
  }
  const huge = await server.post(token({ exp: -Number.MAX_SAFE_INTEGER }));
  assert.equal(huge.status, 401);
  assert.equal((await huge.json()).error.message, "Unauthorized");
  assert.match(server.stderr(), /"status":401.*"rejection_reason":"token-expired"/);
});

test("an open session gets the expiry message once its token runs out", async (t) => {
  const server = await startServer(t);
  const bearer = token({ exp: now() + 2 });
  const opened = await server.post(bearer);
  assert.equal(opened.status, 200);
  await new Promise((resolveWait) => setTimeout(resolveWait, 2_500));
  const late = await server.post(bearer, {
    headers: { "Mcp-Session-Id": opened.headers.get("mcp-session-id") },
    body: { jsonrpc: "2.0", id: 2, method: "tools/list", params: {} },
  });
  assert.equal(late.status, 401);
  assert.match((await late.json()).error.message, /^Access token expired at /);
});

test("the server warns through its instructions in the last week of a token", async (t) => {
  const server = await startServer(t);
  const exp = now() + 3 * day;
  const soon = await (await server.post(token({ exp }))).json();
  assert.match(soon.result.instructions, new RegExp(`expires at ${isoSeconds(exp)}`));
  assert.match(soon.result.instructions, /[Tt]ell the user/);
  const insideWeek = await (await server.post(token({ exp: now() + 7 * day - 60 }))).json();
  assert.match(insideWeek.result.instructions, /expires at/);
  const later = await (await server.post(token({ exp: now() + 7 * day + 60 }))).json();
  assert.equal(later.result.instructions, undefined);
  const farFuture = await server.post(token({ exp: Number.MAX_SAFE_INTEGER }));
  assert.equal(farFuture.status, 200);
});

test("an OAuth registration attempt names an expired token, or says this server uses fixed tokens", async (t) => {
  const server = await startServer(t);
  const exp = now() - 60;
  const register = async (bearer) => {
    const response = await server.post(bearer, { path: "/register", body: {} });
    assert.equal(response.status, 404);
    return (await response.json()).error.message;
  };
  assert.match(await register(token({ exp })), new RegExp(`^Access token expired at ${isoSeconds(exp)}\\.`));
  for (const other of ["", "not-a-token", token(), token({ exp }, "another-secret-another-secret-another"), token({ exp, aud: "someone-else" })]) {
    const message = await register(other);
    assert.match(message, /fixed access tokens, not OAuth sign-in/);
    assert.doesNotMatch(message, /expired/);
  }
  const other = await server.post(token(), { path: "/elsewhere", body: {} });
  assert.equal(other.status, 404);
  assert.equal((await other.json()).error.message, "Not found");
});

test("renewing keeps every access claim, accepts an expired token, and works on the server", async (t) => {
  const before = claimsOf(token({ exp: now() - day, iat: now() - 31 * day, nbf: now() - 31 * day, team: "x", scope: "vault:read vault:write" }));
  const result = await renew(`${token(before)}\n`);
  assert.equal(result.code, 0, result.stderr);
  const renewed = result.stdout.trim();
  const { iat, exp, ...access } = claimsOf(renewed);
  const { iat: _iat, exp: _exp, nbf: _nbf, ...expected } = before;
  assert.deepEqual(access, expected);
  assert.ok(Math.abs(iat - now()) < 30);
  assert.equal(exp - iat, 30 * day);
  assert.ok(result.stderr.includes(isoSeconds(exp)));
  for (const part of renewed.split(".")) assert.ok(!result.stderr.includes(part));

  const server = await startServer(t);
  assert.equal((await server.post(renewed)).status, 200);
  const short = await renew(token(), { args: ["--days", "7"] });
  const shortClaims = claimsOf(short.stdout.trim());
  assert.equal(shortClaims.exp - shortClaims.iat, 7 * day);
});

test("renewing refuses tokens this server did not issue and never echoes them", async () => {
  for (const input of [
    token({}, "another-secret-another-secret-another"), token({ aud: "someone-else" }),
    token({ iss: "https://other.example" }), "not-a-token", "", "a.b.c", "x".repeat(70_000),
  ]) {
    const result = await renew(input);
    assert.equal(result.code, 1);
    assert.equal(result.stdout, "");
    assert.match(result.stderr, /^obsidian-mcp-renew-token: /);
    if (input) assert.ok(!result.stderr.includes(input));
  }
  assert.match((await renew("")).stderr, /no token on standard input/);
  assert.match((await renew("x".repeat(70_000))).stderr, /too large/);
  assert.match((await renew(token(), { env: { ...environment, MCP_HTTP_JWT_ISSUER: "https://typo.example" } })).stderr, /MCP_HTTP_JWT_/);
  for (const claims of [{ exp: undefined }, { exp: "soon" }, { nbf: now() + day }, { nbf: "soon" }]) {
    const result = await renew(token(claims));
    assert.equal(result.code, 1);
    assert.equal(result.stdout, "");
    assert.match(result.stderr, /never been usable/);
  }
  for (const args of [["--days", "0"], ["--days", "366"], ["--days", "1.5"], ["--days"], ["extra"]]) {
    const result = await renew(token(), { args });
    assert.equal(result.code, 64);
    assert.equal(result.stdout, "");
  }
  const noSecret = await renew(token(), { env: { ...environment, MCP_HTTP_JWT_SECRET: "" } });
  assert.equal(noSecret.code, 1);
  assert.match(noSecret.stderr, /MCP_HTTP_JWT_SECRET is required/);
});

test("renewing refuses a terminal on either side", async () => {
  const script = `
import os, pty, subprocess, sys
terminal, side = pty.openpty()
streams = {"stdin": subprocess.PIPE, "stdout": subprocess.PIPE, sys.argv[1]: side}
child = subprocess.Popen(sys.argv[2:], stderr=subprocess.PIPE, **streams)
_, error = child.communicate(os.environ["TOKEN"].encode() if sys.argv[1] == "stdout" else None, timeout=20)
sys.stderr.buffer.write(error)
sys.exit(child.returncode)
`;
  for (const side of ["stdin", "stdout"]) {
    const child = spawn("python3", ["-c", script, side, process.execPath, join(packageRoot, "src", "renew-token.mjs")], {
      env: { ...process.env, ...environment, TOKEN: token() }, stdio: ["ignore", "ignore", "pipe"],
    });
    let stderr = "";
    child.stderr.on("data", (chunk) => { stderr += chunk; });
    const code = await new Promise((resolveExit) => child.once("close", resolveExit));
    assert.equal(code, 64, stderr);
    assert.match(stderr, /refusing to read or show a token on a terminal/);
  }
});

test("renewing reports a new token it could not write, and does not claim success", async () => {
  const child = spawn(process.execPath, [join(packageRoot, "src", "renew-token.mjs")], {
    env: { PATH: process.env.PATH, ...environment }, stdio: ["pipe", "pipe", "pipe"],
  });
  child.stdout.destroy();
  let stderr = "";
  child.stderr.on("data", (chunk) => { stderr += chunk; });
  await new Promise((resolveWait) => setTimeout(resolveWait, 100));
  child.stdin.end(token());
  const code = await new Promise((resolveExit) => child.once("close", resolveExit));
  assert.equal(code, 1);
  assert.equal(stderr, "obsidian-mcp-renew-token: could not write the new token\n");
});

async function readmeRenewal(t, { url, banner = false, logout = false, output }) {
  const directory = await mkdtemp(join(tmpdir(), "mcp-readme-renewal-"));
  t.after(() => rm(directory, { recursive: true, force: true }));
  const readme = await readFile(join(packageRoot, "README.md"), "utf8");
  const block = readme.split("### Renew an access token")[1].match(/```bash\n([\s\S]*?)```/)[1];
  const file = join(directory, "read.jwt");
  const original = token({ exp: now() - 60 });
  await writeFile(file, `${original}\n`, { mode: 0o600 });
  await writeFile(join(directory, "ssh"), `#!/bin/sh
${banner ? "echo Welcome to host" : ":"}
${output === undefined ? `"${process.execPath}" "${join(packageRoot, "src", "renew-token.mjs")}"` : `cat >/dev/null; ${output}`}
${logout ? "echo Goodbye" : ""}
`);
  await chmod(join(directory, "ssh"), 0o755);
  const script = block.replace("/absolute/private/path/read.jwt", file)
    .replace("https://mcp.example.com/mcp", `${url}/mcp`).replace("https://mcp.example.com", "https://allowed.example");
  assert.ok(script.includes(file) && script.includes(url) && script.includes("https://allowed.example"));
  // Not a PATH lookup: macOS keeps Bash 3.2 here, where set -e ignores a failed [[ ]].
  const child = spawn("/bin/bash", ["-c", script], {
    env: { ...process.env, ...environment, PATH: `${directory}:${process.env.PATH}` }, stdio: ["ignore", "pipe", "pipe"],
  });
  let printed = "";
  for (const stream of [child.stdout, child.stderr]) stream.on("data", (chunk) => { printed += chunk; });
  const code = await new Promise((resolveExit) => child.once("close", resolveExit));
  return { code, printed, original, saved: (await readFile(file, "utf8")).trim(), files: await readdir(directory) };
}

test("the README renewal steps replace the token only with one the server accepts", async (t) => {
  const server = await startServer(t);
  const renewed = await readmeRenewal(t, server);
  assert.equal(renewed.code, 0, renewed.printed);
  assert.notEqual(renewed.saved, renewed.original);
  assert.equal((await server.post(renewed.saved)).status, 200);
  for (const failure of [
    { banner: true }, { logout: true }, { output: "exit 1" }, { output: ":" },
    { output: `echo ${token({}, "another-secret-another-secret-another")}` },
  ]) {
    const result = await readmeRenewal(t, { ...server, ...failure });
    assert.notEqual(result.code, 0);
    assert.equal(result.saved, result.original);
    assert.deepEqual(result.files.sort(), ["read.jwt", "ssh"]);
    assert.ok(!result.printed.includes(result.original));
  }
});

async function packagedBridge(t, url, bearer) {
  const child = spawn(process.execPath, [
    join(packageRoot, "packages/client/vendor/mcp-remote-read/mcp-remote-read.mjs"), `${url}/mcp`, "--allow-http",
    "--preauthenticated-http", "--header", "Authorization:${TEST_AUTHORIZATION}", "--header", "Origin:https://allowed.example", "--silent",
  ], { env: { ...process.env, TEST_AUTHORIZATION: `Bearer ${bearer}` }, stdio: ["pipe", "pipe", "ignore"] });
  t.after(() => stopChild(child, { graceful: (c) => c.kill("SIGTERM") }));
  const lines = createInterface({ input: child.stdout })[Symbol.asyncIterator]();
  const send = (message) => child.stdin.write(`${JSON.stringify({ jsonrpc: "2.0", ...message })}\n`);
  return {
    send,
    request: async (id, method, params) => {
      send({ id, method, params });
      for (;;) {
        const { value, done } = await lines.next();
        assert.ok(!done, "the bridge closed before answering");
        const message = JSON.parse(value);
        if (message.id === id) return message;
      }
    },
  };
}

test("the packaged bridge carries the expiry message to the client, which recognizes it", {
  timeout: 60_000, skip: Boolean(process.env.OBSIDIAN_MCP_STANDALONE_FIXTURE) && "the client is not part of the standalone package",
}, async (t) => {
  const server = await startServer(t);
  const initialize = { protocolVersion: "2025-11-25", capabilities: {}, clientInfo: { name: "expiry-test", version: "1" } };
  const atStartup = await (await packagedBridge(t, server.url, token({ exp: now() - 60 }))).request(1, "initialize", initialize);
  const bridge = await packagedBridge(t, server.url, token({ exp: now() + 4 }));
  assert.ok((await bridge.request(1, "initialize", initialize)).result);
  bridge.send({ method: "notifications/initialized" });
  await new Promise((resolveWait) => setTimeout(resolveWait, 4_500));
  const midSession = await bridge.request(2, "tools/list", {});
  const script = `
import json, runpy, sys
client = runpy.run_path(sys.argv[1])
print(client["rejection_error"](json.loads(sys.argv[2])).code)
`;
  for (const { error } of [atStartup, midSession]) {
    assert.match(error.message, /Access token expired at .*renew the token, then reconnect/);
    const child = spawn("python3", ["-c", script, join(packageRoot, "packages/client/bin/obsidian-mcp-capture-commit"), JSON.stringify(error)], { stdio: ["ignore", "pipe", "inherit"] });
    let code = "";
    child.stdout.on("data", (chunk) => { code += chunk; });
    await new Promise((resolveExit) => child.once("close", resolveExit));
    assert.equal(code.trim(), "TOKEN_EXPIRED");
  }
});
