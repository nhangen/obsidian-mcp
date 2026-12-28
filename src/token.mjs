import { createHmac, timingSafeEqual } from "node:crypto";

export function requiredSetting(name) {
  const value = process.env[name]?.trim();
  if (!value) throw new Error(`${name} is required`);
  return value;
}

function validateJwtSecret(secret) {
  if (Buffer.byteLength(secret, "utf8") < 32) {
    throw new Error("MCP_HTTP_JWT_SECRET must be at least 32 bytes");
  }
  const placeholderSecrets = new Set([
    "<generate-secret-using-openssl-rand-hex-32>",
    "your-32-byte-secret-here-0123456789",
    "change-me-please-secret-0123456789",
    "example-secret-key-32-bytes-long",
    "placeholder-secret-key-value-here",
  ]);
  if (placeholderSecrets.has(secret.toLowerCase())) {
    throw new Error("MCP_HTTP_JWT_SECRET must not use an example or placeholder secret; generate a cryptographically secure secret (e.g. openssl rand -hex 32)");
  }
  return secret;
}

export function loadTokenConfiguration() {
  return {
    jwtSecret: validateJwtSecret(requiredSetting("MCP_HTTP_JWT_SECRET")),
    jwtIssuer: requiredSetting("MCP_HTTP_JWT_ISSUER"),
    jwtAudience: requiredSetting("MCP_HTTP_JWT_AUDIENCE"),
  };
}

function decodeBase64url(segment) {
  if (!/^[A-Za-z0-9_-]+$/.test(segment)) throw new Error("invalid token");
  const bytes = Buffer.from(segment, "base64url");
  if (bytes.toString("base64url") !== segment) throw new Error("invalid token");
  return bytes;
}

function decodeJwtSegment(segment) {
  return JSON.parse(decodeBase64url(segment).toString("utf8"));
}

function signature(message, secret) {
  return createHmac("sha256", secret).update(message).digest();
}

// Proves this server issued the token. Expiry, not-before, and scope are the caller's to check.
export function issuedClaims(token, { jwtSecret, jwtIssuer, jwtAudience }) {
  const parts = token.split(".");
  if (parts.length !== 3) throw new Error("invalid token");
  const header = decodeJwtSegment(parts[0]);
  const claims = decodeJwtSegment(parts[1]);
  if (header?.alg !== "HS256" || (header.typ !== undefined && header.typ !== "JWT")) throw new Error("invalid token");
  const expected = signature(`${parts[0]}.${parts[1]}`, jwtSecret);
  const actual = decodeBase64url(parts[2]);
  if (actual.length !== expected.length || !timingSafeEqual(actual, expected)) throw new Error("invalid token");
  if (claims?.iss !== jwtIssuer || claims?.aud !== jwtAudience) throw new Error("invalid token");
  return claims;
}

export function signToken(claims, secret) {
  const encode = (value) => Buffer.from(JSON.stringify(value)).toString("base64url");
  const message = `${encode({ alg: "HS256", typ: "JWT" })}.${encode(claims)}`;
  return `${message}.${signature(message, secret).toString("base64url")}`;
}

export function expiryText(seconds) {
  const date = new Date(seconds * 1000);
  return Number.isNaN(date.getTime()) ? undefined : date.toISOString().replace(".000Z", "Z");
}
