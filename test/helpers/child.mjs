import assert from "node:assert/strict";

/**
 * End a child process and wait for it to close, escalating to SIGKILL if it
 * does not exit within `waitMs`, and rejecting if `close` still does not fire
 * within `killWaitMs` after SIGKILL (for instance, when a grandchild keeps a
 * stdio pipe open).
 *
 * Writes a forced-kill notice to `process.stderr` when the `waitMs` grace
 * timer expires and escalates to `SIGKILL`. Intentional `SIGKILL` teardowns
 * are detected automatically by observing `child.kill("SIGKILL" | 9)` during
 * `graceful(child)` (and `child.signalCode === "SIGKILL"` if `waitMs` fires):
 * when `graceful` already sends `SIGKILL`, the grace wait and forced-kill
 * stderr notice are skipped and `killWaitMs` starts immediately.
 */
export async function stopChild(
  child,
  { graceful = (c) => c.stdin?.end(), waitMs = 5_000, killWaitMs = 5_000 } = {},
) {
  if (child.exitCode !== null || child.signalCode !== null) return;

  await new Promise((resolve, reject) => {
    let graceTimer;
    let killTimer;
    let settled = false;

    const cleanup = () => {
      clearTimeout(graceTimer);
      clearTimeout(killTimer);
      child.off("close", onClose);
      child.off("error", onError);
    };

    const onClose = () => {
      if (settled) return;
      settled = true;
      cleanup();
      resolve();
    };

    const onError = () => {
      if (settled) return;
      settled = true;
      cleanup();
      resolve();
    };

    const startKillWait = () => {
      killTimer = setTimeout(() => {
        if (settled) return;
        settled = true;
        cleanup();
        reject(new Error(`stopChild: pid ${child.pid ?? "unknown"} did not close within ${killWaitMs} ms after SIGKILL`));
      }, killWaitMs);
    };

    child.once("close", onClose);
    child.once("error", onError);

    let gracefulSentSigkill = false;
    const hasOwnKill = Object.prototype.hasOwnProperty.call(child, "kill");
    const originalKill = child.kill;
    child.kill = function trackedKill(signal, ...rest) {
      if (signal === "SIGKILL" || signal === 9) gracefulSentSigkill = true;
      return originalKill.call(this, signal, ...rest);
    };
    try {
      graceful(child);
    } catch (error) {
      settled = true;
      cleanup();
      reject(error);
      return;
    } finally {
      if (hasOwnKill) child.kill = originalKill;
      else delete child.kill;
    }

    if (settled) return;
    if (gracefulSentSigkill) {
      startKillWait();
      return;
    }

    graceTimer = setTimeout(() => {
      if (settled) return;
      if (child.signalCode !== "SIGKILL") {
        process.stderr.write(
          `stopChild: pid ${child.pid ?? "unknown"} did not close within ${waitMs} ms; sending SIGKILL\n`,
        );
      }
      child.kill("SIGKILL");
      startKillWait();
    }, waitMs);
  });
}

/**
 * Wait for a child process that is expected to close on its own, failing the
 * test (and killing the child) if it is still running after `waitMs`.
 * Returns `[exitCode, signalCode]` immediately if the child has already exited.
 */
export async function closeWithin(child, waitMs, label) {
  if (child.exitCode !== null || child.signalCode !== null) {
    return [child.exitCode, child.signalCode];
  }

  return await new Promise((resolve, reject) => {
    let timer;
    let settled = false;

    const cleanup = () => {
      clearTimeout(timer);
      child.off("close", onClose);
      child.off("error", onError);
    };

    const onClose = (code, signal) => {
      if (settled) return;
      settled = true;
      cleanup();
      resolve([code, signal]);
    };

    const onError = (error) => {
      if (settled) return;
      settled = true;
      cleanup();
      reject(error);
    };

    child.once("close", onClose);
    child.once("error", onError);

    timer = setTimeout(() => {
      if (settled) return;
      settled = true;
      cleanup();
      child.kill("SIGKILL");
      try {
        assert.fail(`${label}: still running after ${waitMs} ms`);
      } catch (error) {
        reject(error);
      }
    }, waitMs);
  });
}
