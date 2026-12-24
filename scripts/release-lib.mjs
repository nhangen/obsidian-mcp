import { createHash } from "node:crypto";
import { readFile } from "node:fs/promises";
import { basename, join } from "node:path";

const commitPattern = /^[0-9a-f]{40}$/;
const digestPattern = /^[0-9a-f]{64}$/;

export function expectedReleaseTag(packageVersion) {
  if (typeof packageVersion !== "string" || packageVersion.length === 0) {
    throw new Error("package version must be a non-empty string");
  }
  return `mcp-v${packageVersion}`;
}

export function validateExactRevision(revision, packageVersion) {
  if (commitPattern.test(revision)) return;
  const expectedTag = expectedReleaseTag(packageVersion);
  if (revision !== expectedTag) {
    throw new Error(`revision must be a full commit SHA or ${expectedTag}`);
  }
}

export function releaseTagForRevision(revision, packageVersion) {
  return revision === expectedReleaseTag(packageVersion) ? revision : undefined;
}

export async function sha256File(path) {
  return createHash("sha256").update(await readFile(path)).digest("hex");
}

export async function createReleaseMetadata({
  artifactPath,
  extractedPackageRoot,
  npmVersion,
  nodeVersion,
  sourceCommit,
  releaseTag,
  licenses = [],
  platforms = [],
}) {
  if (!commitPattern.test(sourceCommit)) {
    throw new Error("source commit must be a full lowercase commit SHA");
  }

  const packageManifest = JSON.parse(await readFile(join(extractedPackageRoot, "package.json"), "utf8"));
  const contractSha256 = await sha256File(join(extractedPackageRoot, "contract.json"));
  const artifactSha256 = await sha256File(artifactPath);

  if (releaseTag !== undefined && releaseTag !== expectedReleaseTag(packageManifest.version)) {
    throw new Error(`release tag must be ${expectedReleaseTag(packageManifest.version)}`);
  }

  if (!digestPattern.test(contractSha256) || !digestPattern.test(artifactSha256)) {
    throw new Error("release hashes must be SHA-256 digests");
  }

  // Validate and deduplicate licenses by path
  const licensePaths = new Set();
  for (const entry of licenses) {
    if (typeof entry.path !== "string" || entry.path.length === 0) {
      throw new Error(`license entry must have a non-empty string path, got: ${JSON.stringify(entry)}`);
    }
    if (licensePaths.has(entry.path)) {
      throw new Error(`duplicate license path detected: ${entry.path}`);
    }
    licensePaths.add(entry.path);
  }

  // Validate and deduplicate platforms by path
  const platformPaths = new Set();
  for (const entry of platforms) {
    if (typeof entry.path !== "string" || entry.path.length === 0) {
      throw new Error(`platform entry must have a non-empty string path, got: ${JSON.stringify(entry)}`);
    }
    if (platformPaths.has(entry.path)) {
      throw new Error(`duplicate platform path detected: ${entry.path}`);
    }
    platformPaths.add(entry.path);
  }

  return {
    schema_version: 1,
    source_commit: sourceCommit,
    ...(releaseTag === undefined ? {} : { release_tag: releaseTag }),
    package: {
      name: packageManifest.name,
      version: packageManifest.version,
    },
    contract_sha256: contractSha256,
    artifact: {
      filename: basename(artifactPath),
      sha256: artifactSha256,
    },
    tools: {
      node: nodeVersion,
      npm: npmVersion,
    },
    licenses: licenses.length > 0 ? licenses : undefined,
    platforms: platforms.length > 0 ? platforms : undefined,
  };
}

export function serializeReleaseMetadata(metadata) {
  return `${JSON.stringify(metadata, null, 2)}\n`;
}

export function releaseMetadataFilename(artifactFilename) {
  if (typeof artifactFilename !== "string" || !artifactFilename.endsWith(".tgz")) {
    throw new Error("release artifact filename must end with .tgz");
  }
  return artifactFilename.replace(/\.tgz$/, ".release.json");
}
