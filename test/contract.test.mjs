import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { test } from "node:test";
import { z } from "zod";

const contract = JSON.parse(await readFile(new URL("../contract.json", import.meta.url), "utf8"));
const fixtures = JSON.parse(await readFile(new URL("./fixtures/contract-fixtures.json", import.meta.url), "utf8"));
const packageManifest = JSON.parse(await readFile(new URL("../package.json", import.meta.url), "utf8"));

test("pins the MCP protocol and transport boundary", () => {
  assert.equal(contract.protocol.sdk, `@modelcontextprotocol/server@${packageManifest.dependencies["@modelcontextprotocol/server"]}`);
  assert.equal(contract.protocol.node, packageManifest.engines.node);
  assert.equal(contract.protocol.modernRevision, "2026-07-28");
  assert.deepEqual(contract.protocol.compatibilityRevisions, ["2025-11-25"]);
  assert.deepEqual(contract.protocol.transports.mvp, ["stdio", "streamable-http"]);
  assert.deepEqual(contract.protocol.transports.planned, []);
  assert.deepEqual(contract.protocol.transports.compatibilityOnly, ["http+sse"]);
  assert.deepEqual(contract.scopes.streamableHttp, ["vault:read", "repo:read", "vault:write"]);
  assert.deepEqual(contract.writeAuthorization, {
    mode: "host-policy",
    perWriteApproval: false,
    stdioProfile: "write",
    httpScope: "vault:write",
    routineTools: ["obsidian_keeper_save", "obsidian_daily_append"],
    outOfContract: "fail-closed",
  });
  assert.deepEqual(contract.protocol.clientMatrix, [
    { protocolRevision: "2026-07-28", transport: "stdio", status: "supported" },
    { protocolRevision: "2025-11-25", transport: "stdio", status: "compatibility" },
    { protocolRevision: "2026-07-28", transport: "streamable-http", status: "planned" },
    { protocolRevision: "2025-11-25", transport: "streamable-http", status: "compatibility" },
  ]);
  assert.equal(contract.http.defaultBind, "127.0.0.1");
  assert.equal(contract.http.authentication, "HS256 bearer JWT on every request");
  assert.equal(contract.http.queryCredentials, false);
  assert.deepEqual(fixtures.initialize, {
    modern: "2026-07-28",
    compatibility: "2025-11-25",
    transport: "stdio"
  });
});

test("pins tool surface including write tools", () => {
  assert.deepEqual(Object.keys(contract.tools), [
    "obsidian_find_notes",
    "obsidian_commit_meta",
    "obsidian_keeper_save",
    "obsidian_daily_append"
  ]);
  assert.equal(contract.tools.obsidian_find_notes.readOnly, true);
  assert.equal(contract.tools.obsidian_commit_meta.readOnly, true);
  assert.equal(contract.tools.obsidian_keeper_save.readOnly, false);
  assert.equal(contract.tools.obsidian_daily_append.readOnly, false);
  assert.equal(contract.tools.obsidian_find_notes.scope, "vault:read");
  assert.equal(contract.tools.obsidian_commit_meta.scope, "repo:read");
  assert.equal(contract.tools.obsidian_keeper_save.scope, "vault:write");
  assert.equal(contract.tools.obsidian_daily_append.scope, "vault:write");
  assert.deepEqual(contract.tools.obsidian_find_notes.annotations, {
    readOnlyHint: true,
    destructiveHint: false,
    idempotentHint: true,
    openWorldHint: false,
  });
  assert.deepEqual(contract.tools.obsidian_commit_meta.annotations, {
    readOnlyHint: true,
    destructiveHint: false,
    idempotentHint: true,
    openWorldHint: false,
  });
  assert.deepEqual(contract.tools.obsidian_keeper_save.annotations, {
    readOnlyHint: false,
    destructiveHint: false,
    idempotentHint: true,
    openWorldHint: false,
  });
  assert.deepEqual(contract.tools.obsidian_daily_append.annotations, {
    readOnlyHint: false,
    destructiveHint: false,
    idempotentHint: false,
    openWorldHint: false,
  });
  assert.deepEqual(contract.tools.obsidian_keeper_save.inputSchema.required, ["title", "body", "resolved"]);
  assert.deepEqual(contract.tools.obsidian_keeper_save.inputSchema.properties.resolved, { type: "boolean", const: true });
  assert.deepEqual(
    contract.tools.obsidian_keeper_save.inputSchema.properties.target,
    { ...contract.tools.obsidian_keeper_save.inputSchema.properties.folder_hint, description: "Alias for folder_hint: the caller-resolved vault-relative target folder." },
  );
  assert.ok(!contract.tools.obsidian_keeper_save.inputSchema.required.includes("idempotency_key"));
  assert.ok(!contract.tools.obsidian_daily_append.inputSchema.required.includes("idempotency_key"));
  assert.match(contract.tools.obsidian_keeper_save.idempotency, /required for Streamable HTTP writes/);
  assert.match(contract.tools.obsidian_daily_append.idempotency, /optional for local stdio compatibility/);
  assert.deepEqual(contract.tools.obsidian_keeper_save.resultSchema.required, [
    "status", "request_id", "idempotency_key", "path", "affected_paths", "warnings", "recovery", "error_code", "retryable"
  ]);
  assert.deepEqual(contract.tools.obsidian_daily_append.resultSchema.required, contract.tools.obsidian_keeper_save.resultSchema.required);
  const writeErrors = [
    "INVALID_INPUT", "PATH_INVALID", "CONFIG_INVALID", "IDEMPOTENCY_CONFLICT", "CONFLICT", "PARTIAL", "WRITE_FAILED",
    "KEEPER_PROTOCOL_ERROR", "SUBPROCESS_TIMEOUT", "SUBPROCESS_OUTPUT_LIMIT", "CANCELLED",
  ];
  // obsidian-mcp-capture-commit reads the daily-append list at runtime and drops
  // the recovery advice of any code missing from it, so the lists are exact.
  assert.deepEqual(Object.fromEntries(Object.entries(contract.tools).map(([name, { errors }]) => [name, errors])), {
    obsidian_find_notes: ["INVALID_INPUT", "PATH_INVALID", "READ_FAILED", "SCAN_LIMIT", "SUBPROCESS_OUTPUT_LIMIT", "CANCELLED"],
    obsidian_commit_meta: [
      "INVALID_INPUT", "PATH_INVALID", "CONFIG_INVALID", "METADATA_INCOMPLETE", "READ_FAILED",
      "SUBPROCESS_TIMEOUT", "SUBPROCESS_OUTPUT_LIMIT", "CANCELLED",
    ],
    obsidian_keeper_save: writeErrors,
    obsidian_daily_append: writeErrors,
  });
  assert.deepEqual(
    [...contract.errors.codes].sort(),
    [...new Set(Object.values(contract.tools).flatMap(({ errors }) => errors))].sort(),
    "contract.errors.codes must be exactly the codes the tools declare",
  );
  assert.equal(contract.tools.obsidian_daily_append.inputSchema.properties.skip_if_hash.minLength, 7);
  assert.deepEqual(fixtures.toolCalls.map(({ name }) => name), Object.keys(contract.tools));
});

function assertMatches(schema, value, label) {
  const result = z.fromJSONSchema(schema).safeParse(value);
  assert.ok(result.success, `${label}: ${JSON.stringify(result.error?.issues)}`);
}

test("validates contract fixtures against contract input, result and error schemas", () => {
  for (const { name, arguments: input, result } of fixtures.toolCalls) {
    assertMatches(contract.tools[name].inputSchema, input, `${name} arguments`);
    assertMatches(contract.tools[name].resultSchema, result, `${name} result`);
  }
  for (const { isError, ...payload } of fixtures.errors) {
    assert.equal(isError, true);
    assertMatches(contract.errors.schema, payload, `${payload.code} error`);
  }
  assert.deepEqual(fixtures.errors.map(({ code }) => code).sort(), [...contract.errors.codes].sort());
  const { request_id, idempotency_key } = contract.tools.obsidian_keeper_save.resultSchema.properties;
  assert.deepEqual(contract.errors.schema.properties.request_id, request_id);
  assert.deepEqual(contract.errors.schema.properties.idempotency_key, idempotency_key);
});

test("pins read prompts and released write status", () => {
  assert.deepEqual(contract.protocol.transports.compatibilityOnly, ["http+sse"]);
  assert.deepEqual(contract.protocol.transports.planned, []);
  assert.ok(Object.values(contract.resources).every((resource) => resource.status === "mvp"));
  assert.deepEqual(
    fixtures.resources.map(({ uri }) => uri),
    ["obsidian://taxonomy", "obsidian://daily/2026-09-20", "obsidian://librarian", "obsidian://pending"],
  );
  assert.deepEqual(Object.keys(contract.prompts), ["ask_vault_librarian", "summarize_session", "reorganize_vault"]);
  assert.equal(contract.prompts.ask_vault_librarian.status, "mvp");
  assert.equal(contract.prompts.ask_vault_librarian.serverModel, false);
  assert.equal(contract.prompts.ask_vault_librarian.scope, "vault:read");
  assert.equal(contract.prompts.summarize_session.status, "mvp");
  assert.equal(contract.prompts.summarize_session.scope, "vault:read");
  assert.equal(contract.prompts.reorganize_vault.status, "excluded-from-mcp-mvp");
  assert.equal(contract.prompts.reorganize_vault.scope, "vault:admin");
  assert.equal(contract.writes.status, "released");
  assert.equal(contract.writes.released, true);
  assert.equal(contract.writes.mvp, true);
  assert.deepEqual(contract.writes.statuses, fixtures.writeStatuses);
  assert.ok(contract.cancellation.handlerSignal.includes("mcpReq.signal"));
  assert.equal(contract.tools.obsidian_commit_meta.resultSchema.properties.repositoryPath, undefined);
  assert.equal(contract.limits.maxScanEntries, 50000);
  assert.equal(contract.limits.maxScanBytes, 268435456);
  assert.equal(contract.limits.httpRequestTimeoutMsDefault, 30000);
  assert.deepEqual(contract.errors.schema.required, ["code", "detail"]);
});

test("adapter contains no direct filesystem mutation path", async () => {
  const mutation = /\b(?:writeFile|writeFileSync|appendFile|appendFileSync|rename|renameSync|rm|rmSync|unlink|unlinkSync|mkdir|mkdirSync|mkdtemp|mkdtempSync)\b/;
  const stdioSource = await readFile(new URL("../src/stdio.mjs", import.meta.url), "utf8");
  // The sole exception: init_content is staged as a temp file for keeper's
  // --init-file, under the OS temp directory and never the vault (#184).
  const staging = stdioSource.match(/\nasync function withStagedInitFile\([\s\S]*?\n}\n/);
  assert.ok(staging, "withStagedInitFile must exist as a top-level function");
  assert.match(staging[0], /mkdtemp\(join\(tmpdir\(\), "obsidian-init-"\)\)/);
  assert.match(staging[0], /finally \{[\s\S]*\brm\(directory/);
  assert.equal((staging[0].match(/\bwriteFile\(/g) ?? []).length, 1, "withStagedInitFile may write exactly one file");
  assert.match(staging[0], /\bwriteFile\(initFile\b/);
  const pinnedImport = 'import { lstat, mkdtemp, open, readdir, rm, writeFile } from "node:fs/promises";';
  assert.ok(stdioSource.includes(pinnedImport), "the node:fs/promises import line is pinned");
  const body = stdioSource.replace(pinnedImport, "").replace(staging[0], "\n");
  const source = `${body}\n${await readFile(new URL("../src/http.mjs", import.meta.url), "utf8")}`;
  assert.doesNotMatch(source, mutation);
  assert.match(source, /spawn\("bash", \[keeperScript/);
});
