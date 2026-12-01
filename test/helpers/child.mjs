import { once } from "node:events";

/**
 * End a child process and wait for it, killing it if it does not exit in time,
 * so a failed assertion never leaves a child that keeps the test run alive.
 */
export async function stopChild(child, { graceful = (c) => c.stdin?.end(), waitMs = 5_000 } = {}) {
  if (child.exitCode !== null || child.signalCode !== null) return;
  const closed = once(child, "close").catch(() => {});
  graceful(child);
  const timer = setTimeout(() => child.kill("SIGKILL"), waitMs);
  await closed;
  clearTimeout(timer);
}
