import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { spawnSync } from "node:child_process";
import { mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import test from "node:test";

const script = resolve(import.meta.dirname, "../scripts/check-released-contract.sh");
const sha256 = (text) => createHash("sha256").update(text).digest("hex");
const released = JSON.stringify({ contractVersion: "0.1.9" });

const cases = [
  ["the released contract", { version: "0.1.9", sha: sha256(released) }, 0, /^$/],
  ["a newer contract awaiting release", { version: "0.1.10" }, 0, /::notice::Contract 0\.1\.10 is newer/],
  ["the released contract in strict mode", { version: "0.1.9", sha: sha256(released), strict: true }, 0, /^$/],
  ["a version mismatch with matching bytes in strict mode", { version: "0.1.10", sha: sha256(released), strict: true }, 1, /catalog contract 0\.1\.10 does not match released contract 0\.1\.9/],
  ["a digest mismatch with a matching version in strict mode", { version: "0.1.9", strict: true }, 1, /catalog contract 0\.1\.9 does not match released contract 0\.1\.9/],
  ["changed bytes under the released version", { version: "0.1.9" }, 1, /without a higher contractVersion/],
  ["an older version", { version: "0.1.8" }, 1, /without a higher contractVersion/],
  ["a malformed version", { version: "next" }, 1, /not X\.Y\.Z/],
  ["metadata for another contract", { version: "0.1.10", metadataSha: "0".repeat(64) }, 1, /does not match its release metadata/],
];

for (const [label, { version, sha = "f".repeat(64), metadataSha = sha256(released), strict = false }, status, output] of cases) {
  test(`released contract check: ${label}`, async (t) => {
    const root = await mkdtemp(join(tmpdir(), "released-contract-"));
    t.after(() => rm(root, { recursive: true, force: true }));
    const paths = ["catalog.json", "metadata.json", "contract.json"].map((name) => join(root, name));
    await writeFile(paths[0], JSON.stringify({ contract: { contractVersion: version, sha256: sha } }));
    await writeFile(paths[1], JSON.stringify({ contract_sha256: metadataSha }));
    await writeFile(paths[2], released);
    const args = strict ? ["--require-exact", ...paths] : paths;
    const result = spawnSync("bash", [script, ...args], { encoding: "utf8" });
    assert.equal(result.status, status, result.stderr);
    assert.match(result.stdout + result.stderr, output);
  });
}

test("client CI keeps a bundle only when the pinned server ships its contract", async (t) => {
  const workflow = await readFile(resolve(import.meta.dirname, "../.github/workflows/client.yml"), "utf8");
  const steps = workflow.split(/\n(?= {6}- )/);
  const pinStep = steps.find((step) => /^ {8}id: pin$/m.test(step));
  assert.ok(pinStep, "a step has the id pin");
  const upload = steps.filter((step) => step.includes("uses: actions/upload-artifact@"));
  assert.equal(upload.length, 1);
  assert.match(upload[0], /^ {8}if: steps\.pin\.outputs\.exact == 'true'$/m);
  const decision = pinStep.match(/^ {10}if bash scripts\/check-released-contract\.sh --require-exact [\s\S]*?^ {10}fi$/m);
  assert.ok(decision, "the pin step runs the strict check without failing the job");

  for (const [label, sha, expected] of [
    ["exact pin", sha256(released), "exact=true\n"],
    ["contract awaiting its server release", "f".repeat(64), ""],
  ]) {
    const root = await mkdtemp(join(tmpdir(), "client-pin-"));
    t.after(() => rm(root, { recursive: true, force: true }));
    await mkdir(join(root, "package"));
    await writeFile(join(root, "catalog.json"), JSON.stringify({ contract: { contractVersion: "0.1.9", sha256: sha } }));
    await writeFile(join(root, "metadata.json"), JSON.stringify({ contract_sha256: sha256(released) }));
    await writeFile(join(root, "package", "contract.json"), released);
    await writeFile(join(root, "output"), "");
    const result = spawnSync("bash", ["-e", "-c", decision[0]], {
      cwd: resolve(import.meta.dirname, ".."),
      encoding: "utf8",
      env: { ...process.env, catalog: join(root, "catalog.json"), server: root, metadata: "metadata.json", GITHUB_OUTPUT: join(root, "output") },
    });
    assert.equal(result.status, 0, `${label}: ${result.stderr}`);
    assert.equal(await readFile(join(root, "output"), "utf8"), expected, label);
  }
});
