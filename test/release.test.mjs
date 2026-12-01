import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { spawnSync } from "node:child_process";
import { existsSync } from "node:fs";
import { chmod, copyFile, mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

import {
  createReleaseMetadata,
  expectedReleaseTag,
  releaseTagForRevision,
  serializeReleaseMetadata,
  validateExactRevision,
} from "../scripts/release-lib.mjs";

const packageRoot = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const repositoryRoot = resolve(packageRoot, "../..");

function sha256(value) {
  return createHash("sha256").update(value).digest("hex");
}

test("release revisions are exact commits or the package version tag", () => {
  assert.equal(expectedReleaseTag("0.1.0"), "mcp-v0.1.0");
  assert.doesNotThrow(() => validateExactRevision("a".repeat(40), "0.1.0"));
  assert.doesNotThrow(() => validateExactRevision("mcp-v0.1.0", "0.1.0"));
  assert.throws(() => validateExactRevision("master", "0.1.0"), /full commit SHA or mcp-v0\.1\.0/);
  assert.throws(() => validateExactRevision("mcp-v0.2.0", "0.1.0"), /full commit SHA or mcp-v0\.1\.0/);
  assert.equal(releaseTagForRevision("mcp-v0.1.0", "0.1.0"), "mcp-v0.1.0");
  assert.equal(releaseTagForRevision("a".repeat(40), "0.1.0"), undefined);
});

test("release runner stops before tests and packaging when the runtime dependency audit fails", async (t) => {
  const fixture = await mkdtemp(join(tmpdir(), "mcp-release-audit-"));
  t.after(() => rm(fixture, { recursive: true, force: true }));
  await mkdir(join(fixture, "scripts"));
  for (const relative of ["package.json", "scripts/release.mjs", "scripts/release-lib.mjs"]) {
    await copyFile(join(packageRoot, relative), join(fixture, relative));
  }
  const commands = join(fixture, "commands");
  const revision = "a".repeat(40);
  await writeFile(join(fixture, "git"), `#!/bin/sh
if [ "$2" = --show-toplevel ]; then pwd -P; elif [ "$1" = rev-parse ]; then printf '%s\\n' '${revision}'; fi
`);
  await writeFile(join(fixture, "npm"), `#!/bin/sh
printf '%s\\n' "$*" >> "$MCP_RELEASE_TEST_COMMANDS"
if [ "$1" = audit ]; then exit 42; fi
`);
  await chmod(join(fixture, "git"), 0o755);
  await chmod(join(fixture, "npm"), 0o755);
  const result = spawnSync(process.execPath, [join(fixture, "scripts/release.mjs"), "--revision", revision], {
    env: { ...process.env, PATH: `${fixture}:${process.env.PATH}`, MCP_RELEASE_TEST_COMMANDS: commands },
    encoding: "utf8",
  });
  assert.notEqual(result.status, 0);
  assert.match(result.stderr, /Command failed: npm audit --omit=dev --audit-level=high/);
  assert.deepEqual((await readFile(commands, "utf8")).trim().split("\n"), [
    "ci",
    "audit --omit=dev --audit-level=high",
  ]);
});

test("release metadata is derived from packed files and serializes deterministically", async (t) => {
  const fixture = await mkdtemp(join(tmpdir(), "mcp-release-metadata-"));
  const extractedPackageRoot = join(fixture, "package");
  const artifactPath = join(fixture, "claude-obsidian-mcp-server-0.1.0.tgz");
  const contract = "{\"contract_version\":\"1.0.0\"}\n";
  const artifact = Buffer.from("packed artifact bytes");
  await mkdir(extractedPackageRoot);
  await writeFile(join(extractedPackageRoot, "package.json"), JSON.stringify({
    name: "@claude-obsidian/mcp-server",
    version: "0.1.0",
  }));
  await writeFile(join(extractedPackageRoot, "contract.json"), contract);
  await writeFile(artifactPath, artifact);
  t.after(() => rm(fixture, { recursive: true, force: true }));

  const metadata = await createReleaseMetadata({
    artifactPath,
    extractedPackageRoot,
    npmVersion: "11.6.0",
    nodeVersion: "v24.9.0",
    sourceCommit: "b".repeat(40),
  });

  const expected = {
    schema_version: 1,
    source_commit: "b".repeat(40),
    package: {
      name: "@claude-obsidian/mcp-server",
      version: "0.1.0",
    },
    contract_sha256: sha256(contract),
    artifact: {
      filename: "claude-obsidian-mcp-server-0.1.0.tgz",
      sha256: sha256(artifact),
    },
    tools: {
      node: "v24.9.0",
      npm: "11.6.0",
    },
  };
  assert.deepEqual(metadata, expected);
  assert.equal(serializeReleaseMetadata(metadata), `${JSON.stringify(expected, null, 2)}\n`);
});

test("release metadata records an exact release tag", async (t) => {
  const fixture = await mkdtemp(join(tmpdir(), "mcp-release-tag-metadata-"));
  const extractedPackageRoot = join(fixture, "package");
  const artifactPath = join(fixture, "claude-obsidian-mcp-server-0.1.0.tgz");
  await mkdir(extractedPackageRoot);
  await writeFile(join(extractedPackageRoot, "package.json"), JSON.stringify({
    name: "@claude-obsidian/mcp-server",
    version: "0.1.0",
  }));
  await writeFile(join(extractedPackageRoot, "contract.json"), "{}\n");
  await writeFile(artifactPath, "artifact");
  t.after(() => rm(fixture, { recursive: true, force: true }));

  const metadata = await createReleaseMetadata({
    artifactPath,
    extractedPackageRoot,
    npmVersion: "11.6.0",
    nodeVersion: "v24.9.0",
    sourceCommit: "c".repeat(40),
    releaseTag: "mcp-v0.1.0",
  });

  assert.equal(metadata.release_tag, "mcp-v0.1.0");
  await assert.rejects(
    createReleaseMetadata({
      artifactPath,
      extractedPackageRoot,
      npmVersion: "11.6.0",
      nodeVersion: "v24.9.0",
      sourceCommit: "c".repeat(40),
      releaseTag: "mcp-v0.2.0",
    }),
    /release tag must be mcp-v0\.1\.0/,
  );
});

test("release workflow builds immutable revisions and only publishes pushed tags", async () => {
  const workflowPath = existsSync(join(packageRoot, ".github/workflows/mcp-release.yml"))
    ? join(packageRoot, ".github/workflows/mcp-release.yml")
    : join(repositoryRoot, ".github/workflows/mcp-release.yml");
  const workflow = await readFile(workflowPath, "utf8");
  const [qualityJob, afterQuality] = workflow.slice(workflow.indexOf("\n  quality:")).split("\n  bundle:");
  const [bundleJob, afterBundle] = afterQuality.split("\n  publish:");
  const [publishJob, npmJob] = afterBundle.split("\n  publish-npm:");

  assert.match(workflow, /pull_request:/);
  assert.match(qualityJob, /name: Lint\n\s+run: npm run lint/);
  assert.match(qualityJob, /run: npm run test:coverage/);
  assert.match(bundleJob, /needs: quality/);
  assert.match(bundleJob, /name: mcp-server-\$\{\{ steps\.source\.outputs\.commit \}\}/);
  assert.match(bundleJob, /npm pack --dry-run --ignore-scripts --json "\$1" \| node -e/);
  assert.match(bundleJob, /items\[0\]\.name !== "@nhangen\/obsidian-mcp"/);
  assert.match(bundleJob, /throw new Error\(`Missing \$\{required\} in release tarball`\)/);
  const requiredList = bundleJob.match(/for \(const required of (\[[^\]]+\])\)/);
  assert.ok(requiredList, "bundle job lists required tarball files");
  const requiredFiles = JSON.parse(requiredList[1]);
  const { files: shippedEntries } = JSON.parse(await readFile(join(packageRoot, "package.json"), "utf8"));
  for (const entry of shippedEntries.filter((item) => !item.endsWith("/"))) {
    assert.ok(requiredFiles.includes(entry), `release tarball check requires ${entry}`);
  }
  const buildScript = await readFile(join(packageRoot, "scripts", "build.mjs"), "utf8");
  const helperList = buildScript.match(/const helpers = \[([^\]]+)\]/);
  assert.ok(helperList, "build script lists bundled helpers");
  const bundledHelpers = [...helperList[1].matchAll(/"([^"]+)"/g)].map(([, path]) => `dist/helpers/${path}`);
  assert.ok(bundledHelpers.includes("dist/helpers/keeper"));
  for (const runtimeFile of ["package.json", "dist/stdio.mjs", "dist/http.mjs", "dist/runtime-lock.json", ...bundledHelpers]) {
    assert.ok(requiredFiles.includes(runtimeFile), `release tarball check requires ${runtimeFile}`);
  }
  assert.match(workflow, /inputs\.revision \|\| github\.sha/);
  assert.match(workflow, /inputs\.revision \|\| github\.event_name == 'push' && github\.ref_name \|\| github\.sha/);
  assert.match(workflow, /git merge-base --is-ancestor "\$GITHUB_SHA" origin\/master/);
  assert.match(publishJob, /if: github\.event_name == 'push' && startsWith\(github\.ref, 'refs\/tags\/mcp-v'\)/);
  assert.match(publishJob, /name: mcp-server-\$\{\{ needs\.bundle\.outputs\.source_commit \}\}/);
  assert.match(publishJob, /GitHub Release \$RELEASE_TAG already exists/);
  assert.doesNotMatch(publishJob, /gh release upload|--clobber/);
  assert.match(publishJob, /name: Note skipped npm publish\n\s+if: vars\.MCP_NPM_PUBLISH_ENABLED != 'true'\n\s+run: echo "::notice::/);
  assert.match(npmJob, /if: github\.event_name == 'push' && startsWith\(github\.ref, 'refs\/tags\/mcp-v'\) && vars\.MCP_NPM_PUBLISH_ENABLED == 'true'/);
  assert.match(npmJob, /needs: \[bundle, publish\]/);
  assert.match(npmJob, /environment: npm-release/);
  assert.match(npmJob, /id-token: write/);
  assert.match(npmJob, /name: mcp-server-\$\{\{ needs\.bundle\.outputs\.source_commit \}\}/);
  assert.match(npmJob, /npm publish --dry-run --ignore-scripts --access public "\$1"/);
  assert.match(npmJob, /npm publish --ignore-scripts --access public "\$1"/);
  assert.match(workflow, /# v8\.0\.1/);
});

test("release runner rechecks the worktree and rebuilds immediately before packing", async () => {
  const releaseScript = await readFile(join(packageRoot, "scripts/release.mjs"), "utf8");
  const testIndex = releaseScript.indexOf('run("npm", ["test"]);');
  const secondCleanIndex = releaseScript.indexOf("requireCleanWorktree();", testIndex);
  const buildIndex = releaseScript.indexOf('run("npm", ["run", "build"]);', secondCleanIndex);
  const packIndex = releaseScript.indexOf('run("npm", ["pack"', buildIndex);

  assert.ok(testIndex >= 0);
  assert.ok(secondCleanIndex > testIndex);
  assert.ok(buildIndex > secondCleanIndex);
  assert.ok(packIndex > buildIndex);
  assert.match(releaseScript, /releaseTag: releaseTagForRevision\(revision, sourceManifest\.version\)/);
});
