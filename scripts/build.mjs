import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import { existsSync } from "node:fs";
import { chmod, copyFile, mkdir, readFile, rm, writeFile } from "node:fs/promises";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { build } from "esbuild";

const packageRoot = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const outputRoot = join(packageRoot, "dist");
const packageManifest = JSON.parse(await readFile(join(packageRoot, "package.json"), "utf8"));
const helperSourceRoot = join(packageRoot, "helpers");
const helpers = [
  "lib/resolve-config.sh",
  "lib/commit-capture-parse.sh",
  "commit-meta.sh",
  "keeper",
  "lib/note-hash.sh",
  "lib/vault-index.sh",
  "lib/allowlist-validate.sh",
  "lib/dedup-scan.sh",
];

function git(...args) {
  return execFileSync("git", args, {
    cwd: packageRoot,
    encoding: "utf8",
    stdio: ["ignore", "pipe", "inherit"],
  }).trim();
}

function stdioSourceTreeDirty() {
  return git("status", "--porcelain", "--untracked-files=all", "--",
    "src", "scripts/build.mjs", "tsconfig.json", "package.json", "package-lock.json") !== "";
}

const sourceCommit = existsSync(join(packageRoot, ".git")) ? git("rev-parse", "HEAD") : null;
const sourceTreeWasDirty = sourceCommit !== null && stdioSourceTreeDirty();

await rm(outputRoot, { recursive: true, force: true });
execFileSync(process.execPath, [join(packageRoot, "node_modules", "typescript", "bin", "tsc"), "-p", join(packageRoot, "tsconfig.json")], {
  cwd: packageRoot,
  stdio: "inherit",
});

for (const relativePath of helpers) {
  const source = join(helperSourceRoot, relativePath);
  const destination = join(outputRoot, "helpers", relativePath);
  await mkdir(dirname(destination), { recursive: true });
  await copyFile(source, destination);
  await chmod(destination, (relativePath.endsWith("commit-meta.sh") || relativePath.endsWith("keeper")) ? 0o755 : 0o644);
}

await copyFile(join(packageRoot, "package-lock.json"), join(outputRoot, "runtime-lock.json"));
await writeFile(join(outputRoot, "version.mjs"), `export const packageVersion = ${JSON.stringify(packageManifest.version)};\n`);

const bundleRoot = join(outputRoot, "bundle");
await mkdir(bundleRoot, { recursive: true });
const { outputFiles: [stdio] } = await build({
  entryPoints: [join(outputRoot, "stdio.mjs")],
  outfile: join(bundleRoot, "stdio.mjs"),
  bundle: true,
  format: "esm",
  platform: "node",
  target: "node22",
  write: false,
});

await writeFile(stdio.path, stdio.contents);
await chmod(stdio.path, 0o755);
await chmod(join(outputRoot, "stdio.mjs"), 0o755);
await chmod(join(outputRoot, "http.mjs"), 0o755);
await chmod(join(outputRoot, "renew-token.mjs"), 0o755);

if (sourceCommit !== null) {
  if (git("rev-parse", "HEAD") !== sourceCommit) {
    throw new Error("Git HEAD changed during the stdio build");
  }
  const provenance = {
    sha256: createHash("sha256").update(stdio.contents).digest("hex"),
    sourceCommit,
    sourceTreeDirty: sourceTreeWasDirty || stdioSourceTreeDirty(),
  };
  await writeFile(join(outputRoot, "stdio-build-provenance.json"), JSON.stringify(provenance) + "\n");
}
