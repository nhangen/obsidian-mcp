import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
import { test } from "node:test";
import { closeWithin, stopChild } from "./helpers/child.mjs";

async function withCapturedStderr(fn) {
  const originalWrite = process.stderr.write.bind(process.stderr);
  let output = "";
  process.stderr.write = (chunk, encoding, callback) => {
    const enc = typeof encoding === "string" ? encoding : "utf8";
    output += typeof chunk === "string" ? chunk : Buffer.from(chunk).toString(enc);
    const cb = typeof encoding === "function" ? encoding : callback;
    if (typeof cb === "function") cb();
    return true;
  };
  try {
    return await fn(() => output);
  } finally {
    process.stderr.write = originalWrite;
  }
}

function readFirstLine(stream, timeoutMs = 5_000) {
  return new Promise((resolve, reject) => {
    let buffer = "";
    let settled = false;
    let timer;

    const cleanup = () => {
      clearTimeout(timer);
      stream.off("data", onData);
      stream.off("error", onError);
      stream.off("end", onEnd);
    };

    const onData = (chunk) => {
      buffer += chunk.toString("utf8");
      const newline = buffer.indexOf("\n");
      if (newline === -1) return;
      settled = true;
      cleanup();
      resolve(buffer.slice(0, newline).trim());
    };

    const onError = (error) => {
      if (settled) return;
      settled = true;
      cleanup();
      reject(error);
    };

    const onEnd = () => {
      if (settled) return;
      settled = true;
      cleanup();
      reject(new Error("stream ended before a line was read"));
    };

    stream.on("data", onData);
    stream.once("error", onError);
    stream.once("end", onEnd);

    timer = setTimeout(() => {
      if (settled) return;
      settled = true;
      cleanup();
      reject(new Error(`timed out reading line after ${timeoutMs} ms`));
    }, timeoutMs);
  });
}

function childEnvWithoutCoverage() {
  const env = { ...process.env };
  delete env.NODE_V8_COVERAGE;
  return env;
}

function spawnChildWithStderrGrandchild(grandchildCode) {
  const childScript = `
    const { spawn } = require("node:child_process");
    const env = { ...process.env };
    delete env.NODE_V8_COVERAGE;
    const grand = spawn(process.execPath, ["-e", ${JSON.stringify(grandchildCode)}], {
      env,
      stdio: ["ignore", "pipe", "inherit"],
    });
    let buf = "";
    grand.stdout.on("data", (chunk) => {
      buf += chunk.toString("utf8");
      if (buf.includes("ready\\n")) {
        process.stdout.write(String(grand.pid) + "\\n");
      }
    });
    setInterval(() => {}, 10_000);
  `;
  return spawn(process.execPath, ["-e", childScript], {
    env: childEnvWithoutCoverage(),
    stdio: ["pipe", "pipe", "pipe"],
  });
}

test("stopChild escalates to SIGKILL and writes a forced-kill notice to stderr when stdin EOF is ignored", { timeout: 15_000 }, async (t) => {
  const child = spawn(
    process.execPath,
    ["-e", "process.stdout.write('ready\\n'); setInterval(() => {}, 10_000);"],
    { env: childEnvWithoutCoverage(), stdio: ["pipe", "pipe", "pipe"] },
  );
  t.after(() => {
    try {
      if (child.exitCode === null && child.signalCode === null) child.kill("SIGKILL");
    } catch {
      // Child already exited.
    }
  });

  assert.equal(await readFirstLine(child.stdout), "ready");

  const stderr = await withCapturedStderr(async (getStderr) => {
    await stopChild(child, { waitMs: 50, killWaitMs: 2_000 });
    return getStderr();
  });

  assert.equal(child.signalCode, "SIGKILL");
  assert.match(stderr, /stopChild:.*SIGKILL/);
  assert.ok(stderr.includes(String(child.pid)), stderr);
});

test("stopChild skips the forced-kill stderr warning when the graceful step already sends SIGKILL", async (t) => {
  // Hold inherited stderr open for 300 ms in a grandchild so close is delayed past waitMs (50 ms).
  const child = spawnChildWithStderrGrandchild(
    "process.stdout.write('ready\\n'); setTimeout(() => {}, 300);",
  );
  let grandPid;
  t.after(async () => {
    if (grandPid) {
      try {
        process.kill(grandPid, "SIGKILL");
      } catch {
        // Grandchild already exited.
      }
    }
    try {
      if (child.exitCode === null && child.signalCode === null) child.kill("SIGKILL");
    } catch {
      // Child already exited.
    }
  });

  grandPid = Number(await readFirstLine(child.stdout));
  assert.ok(Number.isInteger(grandPid) && grandPid > 0);

  const stderr = await withCapturedStderr(async (getStderr) => {
    await stopChild(child, {
      graceful: (c) => c.kill("SIGKILL"),
      waitMs: 50,
      killWaitMs: 5_000,
    });
    return getStderr();
  });

  assert.equal(child.signalCode, "SIGKILL");
  assert.equal(stderr, "");
});

test("stopChild rejects when a grandchild keeps stderr open past killWaitMs", { timeout: 15_000 }, async (t) => {
  const child = spawnChildWithStderrGrandchild(
    "process.stdout.write('ready\\n'); setInterval(() => {}, 10_000);",
  );
  let grandPid;
  t.after(async () => {
    if (grandPid) {
      try {
        process.kill(grandPid, "SIGKILL");
      } catch {
        // Grandchild already exited.
      }
    }
    try {
      if (child.exitCode === null && child.signalCode === null) child.kill("SIGKILL");
    } catch {
      // Child already exited.
    }
    if (child.exitCode === null && child.signalCode === null) {
      await once(child, "close").catch(() => {});
    }
  });

  grandPid = Number(await readFirstLine(child.stdout));
  assert.ok(Number.isInteger(grandPid) && grandPid > 0);

  const stderr = await withCapturedStderr(async (getStderr) => {
    await assert.rejects(
      () => stopChild(child, { waitMs: 50, killWaitMs: 150 }),
      /did not close within 150 ms after SIGKILL/,
    );
    return getStderr();
  });

  assert.equal(child.signalCode, "SIGKILL");
  assert.match(stderr, /stopChild:.*SIGKILL/);

  const closed = once(child, "close");
  process.kill(grandPid, "SIGKILL");
  await closed;
});

test("stopChild and closeWithin return immediately when the child has already exited", async () => {
  const exitedChild = spawn(process.execPath, ["-e", "process.exit(7)"], {
    env: childEnvWithoutCoverage(),
    stdio: ["ignore", "ignore", "ignore"],
  });
  await once(exitedChild, "close");

  await stopChild(exitedChild, {
    graceful: () => {
      throw new Error("graceful should not run on an already-exited child");
    },
    waitMs: 5_000,
    killWaitMs: 5_000,
  });
  assert.deepEqual(await closeWithin(exitedChild, 5_000, "already exited"), [7, null]);

  const signaledChild = spawn(
    process.execPath,
    ["-e", "process.stdout.write('ready\\n'); setInterval(() => {}, 10_000);"],
    { env: childEnvWithoutCoverage(), stdio: ["pipe", "pipe", "pipe"] },
  );
  assert.equal(await readFirstLine(signaledChild.stdout), "ready");
  const closed = once(signaledChild, "close");
  signaledChild.kill("SIGKILL");
  await closed;

  await stopChild(signaledChild, {
    graceful: () => {
      throw new Error("graceful should not run on a signaled child");
    },
    waitMs: 5_000,
    killWaitMs: 5_000,
  });
  assert.deepEqual(await closeWithin(signaledChild, 5_000, "already signaled"), [null, "SIGKILL"]);
});

test("closeWithin rejects with a descriptive error and kills a child that stays alive", { timeout: 15_000 }, async (t) => {
  const child = spawn(
    process.execPath,
    ["-e", "process.stdout.write('ready\\n'); setInterval(() => {}, 10_000);"],
    { env: childEnvWithoutCoverage(), stdio: ["pipe", "pipe", "pipe"] },
  );
  t.after(() => stopChild(child, { graceful: (c) => c.kill("SIGKILL"), waitMs: 500 }));

  assert.equal(await readFirstLine(child.stdout), "ready");

  const closed = once(child, "close");
  await assert.rejects(
    () => closeWithin(child, 100, "hung test child"),
    /hung test child: still running after 100 ms/,
  );
  await closed;
  assert.equal(child.signalCode, "SIGKILL");
});

function spawnChildThatExitsOnEofWithStderrGrandchild() {
  const childScript = `
    const { spawn } = require("node:child_process");
    const env = { ...process.env };
    delete env.NODE_V8_COVERAGE;
    const grand = spawn(process.execPath, ["-e", "process.stdout.write('ready\\\\n'); setInterval(() => {}, 10_000);"], {
      env,
      stdio: ["ignore", "pipe", "inherit"],
    });
    let buf = "";
    grand.stdout.on("data", (chunk) => {
      buf += chunk.toString("utf8");
      if (buf.includes("ready\\n")) process.stdout.write(String(grand.pid) + "\\n");
    });
    process.stdin.on("end", () => process.exit(0));
    process.stdin.resume();
  `;
  return spawn(process.execPath, ["-e", childScript], {
    env: childEnvWithoutCoverage(),
    stdio: ["pipe", "pipe", "pipe"],
  });
}

async function startExitingChildWithHeldStderr(t) {
  const child = spawnChildThatExitsOnEofWithStderrGrandchild();
  const state = { child, grandPid: undefined };
  t.after(async () => {
    if (state.grandPid) {
      try {
        process.kill(state.grandPid, "SIGKILL");
      } catch {
        // Grandchild already exited.
      }
    }
    try {
      if (child.exitCode === null && child.signalCode === null) child.kill("SIGKILL");
    } catch {
      // Child already exited.
    }
  });
  state.grandPid = Number(await readFirstLine(child.stdout));
  assert.ok(Number.isInteger(state.grandPid) && state.grandPid > 0);
  return state;
}

test("closeWithin waits for close when the child has exited but a grandchild still holds stderr", { timeout: 15_000 }, async (t) => {
  const { child } = await startExitingChildWithHeldStderr(t);
  child.stdin.end();
  await once(child, "exit");

  await assert.rejects(
    () => closeWithin(child, 150, "exited child"),
    /exited child: exited \(code 0, signal null\) but stdio still open after 150 ms/,
  );
});

test("stopChild rejects without a forced-kill notice when the child has exited but stdio stays open", { timeout: 15_000 }, async (t) => {
  const { child } = await startExitingChildWithHeldStderr(t);
  child.stdin.end();
  await once(child, "exit");

  const stderr = await withCapturedStderr(async (getStderr) => {
    await assert.rejects(
      () => stopChild(child, { waitMs: 100, killWaitMs: 100 }),
      /stopChild: pid \d+ exited \(code 0, signal null\) but stdio still open after 100 ms/,
    );
    return getStderr();
  });
  assert.equal(stderr, "");
});

test("stopChild names an exit on EOF rather than SIGKILL when a grandchild keeps stdio open", { timeout: 15_000 }, async (t) => {
  const { child } = await startExitingChildWithHeldStderr(t);

  const stderr = await withCapturedStderr(async (getStderr) => {
    await assert.rejects(
      () => stopChild(child, { waitMs: 200, killWaitMs: 200 }),
      /stopChild: pid \d+ exited \(code 0, signal null\) but stdio still open after 200 ms/,
    );
    return getStderr();
  });
  assert.equal(stderr, "");
  assert.equal(child.exitCode, 0);
});
