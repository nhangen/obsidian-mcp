#!/usr/bin/env node

import { expiryText, issuedClaims, loadTokenConfiguration, signToken } from "./token.mjs";

const usage = "usage: obsidian-mcp-renew-token [--days 1-365] < current-token > new-token";
const maximumInputBytes = 64 * 1024;

function fail(message, code = 1) {
  process.stderr.write(`obsidian-mcp-renew-token: ${message}\n`);
  process.exit(code);
}

function parseDays(args) {
  if (args.length === 0) return 30;
  const days = args.length === 2 && args[0] === "--days" && /^\d{1,3}$/.test(args[1]) ? Number(args[1]) : 0;
  if (days < 1 || days > 365) fail(usage, 64);
  return days;
}

async function readToken() {
  let input = "";
  for await (const chunk of process.stdin.setEncoding("utf8")) {
    input += chunk;
    if (input.length > maximumInputBytes) fail("the token on standard input is too large");
  }
  return input.trim();
}

const days = parseDays(process.argv.slice(2));
if (process.stdin.isTTY || process.stdout.isTTY) {
  fail(`refusing to read or show a token on a terminal; redirect both\n${usage}`, 64);
}

let configuration;
try {
  configuration = loadTokenConfiguration();
} catch (error) {
  fail(error.message);
}

const token = await readToken();
if (!token) fail("no token on standard input");
let claims;
try {
  claims = issuedClaims(token, configuration);
} catch {
  fail("the token on standard input was not issued by this server; check the token and the MCP_HTTP_JWT_* settings");
}

const iat = Math.floor(Date.now() / 1000);
const started = claims.nbf === undefined || (Number.isSafeInteger(claims.nbf) && claims.nbf <= iat);
if (!Number.isSafeInteger(claims.exp) || !started) {
  fail("the token on standard input has never been usable, so renewing it would grant new access");
}
const renewed = { ...claims, iat, exp: iat + days * 24 * 60 * 60 };
delete renewed.nbf;
process.stdout.on("error", () => fail("could not write the new token"));
process.stdout.write(`${signToken(renewed, configuration.jwtSecret)}\n`, (error) => {
  if (!error) process.stderr.write(`obsidian-mcp-renew-token: renewed with the same access; expires at ${expiryText(renewed.exp)}\n`);
});
