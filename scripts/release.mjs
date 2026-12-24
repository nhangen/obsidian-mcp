import { execFileSync } from "node:child_process";
import { mkdtemp, mkdir, readFile, readdir, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { dirname, join, relative, resolve } from "node:path";
import { fileURLToPath } from "node:url";

import {
  createReleaseMetadata,
  releaseMetadataFilename,
  releaseTagForRevision,
  serializeReleaseMetadata,
  validateExactRevision,
} from "./release-lib.mjs";

const packageRoot = resolve(dirname(fileURLToPath(import.meta.url)), "..");
let repositoryRoot;
try {
  repositoryRoot = execFileSync("git", ["rev-parse", "--show-toplevel"], { cwd: packageRoot, encoding: "utf8", stdio: ["ignore", "pipe", "inherit"] }).trim();
} catch {
  repositoryRoot = resolve(packageRoot, "../..");
}
const outputRoot = join(packageRoot, "release");

function run(command, args, options = {}) {
  return execFileSync(command, args, {
    cwd: options.cwd ?? packageRoot,
    encoding: options.encoding ?? "utf8",
    stdio: options.stdio ?? "inherit",
  });
}

function readRevisionArgument(argv) {
  const revisionIndex = argv.indexOf("--revision");
  if (revisionIndex < 0 || !argv[revisionIndex + 1] || revisionIndex + 2 !== argv.length) {
    throw new Error("usage: npm run release:bundle -- --revision <full-commit-sha|mcp-vVERSION>");
  }
  return argv[revisionIndex + 1];
}

const revision = readRevisionArgument(process.argv.slice(2));
const sourceManifest = JSON.parse(await readFile(join(packageRoot, "package.json"), "utf8"));
validateExactRevision(revision, sourceManifest.version);

const sourceCommit = run("git", ["rev-parse", "HEAD"], { cwd: repositoryRoot, stdio: ["ignore", "pipe", "inherit"] }).trim();
const revisionCommit = run("git", ["rev-parse", `${revision}^{commit}`], { cwd: repositoryRoot, stdio: ["ignore", "pipe", "inherit"] }).trim();
if (sourceCommit !== revisionCommit) {
  throw new Error(`checked out commit ${sourceCommit} does not match revision ${revision} (${revisionCommit})`);
}
function requireCleanWorktree() {
  const isMonorepo = repositoryRoot !== packageRoot;
  const statusArgs = ["status", "--porcelain", "--untracked-files=all"];
  if (isMonorepo) {
    const relPackage = relative(repositoryRoot, packageRoot);
    statusArgs.push("--", relPackage);
  }
  const worktreeStatus = run("git", statusArgs, {
    cwd: repositoryRoot,
    stdio: ["ignore", "pipe", "inherit"],
  }).trim();
  if (worktreeStatus !== "") {
    throw new Error("release bundles require a clean worktree");
  }
}

requireCleanWorktree();
run("npm", ["ci"]);
run("npm", ["audit", "--omit=dev", "--audit-level=high"]);
run("npm", ["test"]);
requireCleanWorktree();

await rm(outputRoot, { recursive: true, force: true });
await mkdir(outputRoot);
run("npm", ["run", "build"]);
const packOutput = JSON.parse(run("npm", ["pack", "--json", "--ignore-scripts", "--pack-destination", outputRoot], {
  stdio: ["ignore", "pipe", "inherit"],
}));
const packItems = Array.isArray(packOutput) ? packOutput : Object.values(packOutput);
if (!Array.isArray(packItems) || packItems.length !== 1 || typeof packItems[0]?.filename !== "string") {
  throw new Error("npm pack did not return exactly one artifact");
}

const artifactPath = join(outputRoot, packItems[0].filename);
const extractionRoot = await mkdtemp(join(tmpdir(), "mcp-release-"));
try {
  run("tar", ["-xzf", artifactPath, "-C", extractionRoot]);
  const extractedPackageRoot = join(extractionRoot, "package");
  const packedManifest = JSON.parse(await readFile(join(extractedPackageRoot, "package.json"), "utf8"));
  if (packedManifest.version !== sourceManifest.version || packedManifest.name !== sourceManifest.name) {
    throw new Error("packed package identity does not match the source manifest");
  }

  const npmVersion = run("npm", ["--version"], { stdio: ["ignore", "pipe", "inherit"] }).trim();

  async function collectLicensePaths() {
    const licenseRoot = join(extractedPackageRoot, "package");
    const paths = new Set();

    // Collect from package.json license field
    try {
      const manifest = JSON.parse(await readFile(join(extractedPackageRoot, "package.json"), "utf8"));
      if (manifest.license && typeof manifest.license === "string") {
        paths.add(join(licenseRoot, manifest.license));
      }
    } catch {
      // package.json doesn't exist or can't be read
    }

    // Check for common license filenames
    const licenseFilenames = ["LICENSE", "license", "LICENSE.md", "license.md", "COPYING", "copying", "PATENTS"];
    for (const fname of licenseFilenames) {
      try {
        await readFile(join(extractedPackageRoot, fname), "utf8");
        paths.add(join(extractedPackageRoot, fname));
      } catch {
        // File doesn't exist or can't be read
      }
    }

    return Array.from(paths).sort();
  }

  async function collectPlatformPaths() {
    const paths = new Set();
    const platformFilenames = [".gitattributes", "MANIFEST", ".npmignore"];

    for (const fname of platformFilenames) {
      try {
        await readFile(join(extractedPackageRoot, fname), "utf8");
        paths.add(join(extractedPackageRoot, fname));
      } catch {
        // File doesn't exist or can't be read
      }
    }

    return Array.from(paths).sort();
  }

  const licensePaths = await collectLicensePaths();
  const platformPaths = await collectPlatformPaths();

  const metadata = await createReleaseMetadata({
    artifactPath,
    extractedPackageRoot,
    npmVersion,
    nodeVersion: process.version,
    sourceCommit,
    releaseTag: releaseTagForRevision(revision, sourceManifest.version),
    licenses: licensePaths,
    platforms: platformPaths,
  });
  const metadataName = releaseMetadataFilename(packItems[0].filename);
  await writeFile(join(outputRoot, metadataName), serializeReleaseMetadata(metadata));

  const files = (await readdir(outputRoot)).sort();
  process.stdout.write(`Release bundle:\n${files.map((name) => `  ${join(outputRoot, name)}`).join("\n")}\n`);
} finally {
  await rm(extractionRoot, { recursive: true, force: true });
}
